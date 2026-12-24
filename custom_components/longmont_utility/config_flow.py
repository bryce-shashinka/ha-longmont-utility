"""Config flow for Longmont Utility."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from typing import Any, override
from uuid import uuid4
from zoneinfo import ZoneInfo

import probatio as vol
from aiohttp import CookieJar
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .client import (
    InvalidAuth,
    LongmontPortalClient,
    MeterInfo,
    NoAuthorizedAccounts,
    NoMetersFound,
    PortalError,
    async_portal_ssl_context,
)
from .const import (
    CONF_ACCOUNT_REF,
    CONF_BILLING_CYCLE_START_DAY,
    CONF_METER_REF,
    CONF_METER_SINCE,
    CONF_STATISTIC_SUFFIX,
    DEFAULT_BILLING_CYCLE_START_DAY,
    DOMAIN,
    PORTAL_BASE_URL,
    PORTAL_TIME_ZONE,
)


def opaque_meter_unique_id(account_ref: str, meter_ref: str) -> str:
    """Derive a stable identifier without exposing portal references."""

    return sha256(f"{account_ref}\0{meter_ref}".encode()).hexdigest()[:32]


class LongmontUtilityConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up and reauthenticate a Longmont electric meter."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the billing-cycle options flow."""

        return LongmontOptionsFlow()

    def __init__(self) -> None:
        self._credentials: dict[str, str] = {}
        self._meters: tuple[MeterInfo, ...] = ()

    async def _async_validate(self, username: str, password: str) -> None:
        session = async_create_clientsession(self.hass, cookie_jar=CookieJar())
        client = LongmontPortalClient(
            session,
            username,
            password,
            base_url=PORTAL_BASE_URL,
            ssl_context=await async_portal_ssl_context(self.hass),
        )
        await client.authenticate()
        self._meters = await client.discover_meters()

    async def _async_try_validate(
        self, username: str, password: str, errors: dict[str, str]
    ) -> bool:
        """Validate credentials and discover meters, recording a form error."""

        try:
            await self._async_validate(username, password)
        except InvalidAuth:
            errors["base"] = "invalid_auth"
        except NoAuthorizedAccounts:
            errors["base"] = "no_accounts"
        except NoMetersFound:
            errors["base"] = "no_meters"
        except PortalError:
            errors["base"] = "cannot_connect"
        else:
            return True
        return False

    def _meter_choices(self) -> dict[str, str]:
        return {
            opaque_meter_unique_id(meter.account_ref, meter.meter_ref): meter.label
            for meter in self._meters
        }

    def _selected_meter(self, selected: str) -> MeterInfo | None:
        return next(
            (
                item
                for item in self._meters
                if opaque_meter_unique_id(item.account_ref, item.meter_ref) == selected
            ),
            None,
        )

    def _meter_schema(self, default: str | None = None) -> vol.Schema:
        choices = self._meter_choices()
        if default not in choices:
            default = next(iter(choices)) if len(choices) == 1 else None
        key = (
            vol.Required(CONF_METER_REF, default=default)
            if default is not None
            else vol.Required(CONF_METER_REF)
        )
        return vol.Schema({key: vol.In(choices)})

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            username = str(user_input[CONF_USERNAME]).strip()
            password = str(user_input[CONF_PASSWORD])
            if await self._async_try_validate(username, password, errors):
                self._credentials = {
                    CONF_USERNAME: username,
                    CONF_PASSWORD: password,
                }
                return await self.async_step_meter()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_USERNAME): str,
                        vol.Required(CONF_PASSWORD): str,
                    }
                ),
                {CONF_USERNAME: user_input[CONF_USERNAME]} if user_input else None,
            ),
            errors=errors,
        )

    async def async_step_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select an authorized electric meter."""

        if user_input is not None:
            meter = self._selected_meter(str(user_input[CONF_METER_REF]))
            if meter is None:
                return self.async_abort(reason="meter_not_listed")
            await self.async_set_unique_id(
                opaque_meter_unique_id(meter.account_ref, meter.meter_ref)
            )
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="Longmont electricity",
                data={
                    **self._credentials,
                    CONF_ACCOUNT_REF: meter.account_ref,
                    CONF_METER_REF: meter.meter_ref,
                    CONF_STATISTIC_SUFFIX: uuid4().hex,
                },
            )
        return self.async_show_form(step_id="meter", data_schema=self._meter_schema())

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-check the login and choose which meter this entry follows.

        A blank password keeps the stored login, so switching meters after a
        move needs no password re-entry. A changed email needs its password.
        """

        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            username = (
                str(user_input.get(CONF_USERNAME) or "").strip()
                or entry.data[CONF_USERNAME]
            )
            password = str(user_input.get(CONF_PASSWORD) or "")
            if not password and username == entry.data[CONF_USERNAME]:
                password = entry.data[CONF_PASSWORD]
            if not password:
                errors["base"] = "password_required"
            elif await self._async_try_validate(username, password, errors):
                self._credentials = {
                    CONF_USERNAME: username,
                    CONF_PASSWORD: password,
                }
                return await self.async_step_reconfigure_meter()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Optional(CONF_USERNAME): str,
                        vol.Optional(CONF_PASSWORD): str,
                    }
                ),
                {CONF_USERNAME: entry.data[CONF_USERNAME]},
            ),
            errors=errors,
        )

    async def async_step_reconfigure_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Switch the entry to another meter while keeping its statistics."""

        entry = self._get_reconfigure_entry()
        if user_input is not None:
            meter = self._selected_meter(str(user_input[CONF_METER_REF]))
            if meter is None:
                return self.async_abort(reason="meter_not_listed")
            unique_id = opaque_meter_unique_id(meter.account_ref, meter.meter_ref)
            if any(
                other.unique_id == unique_id
                for other in self._async_current_entries(include_ignore=False)
                if other.entry_id != entry.entry_id
            ):
                return self.async_abort(reason="already_configured")
            updates: dict[str, Any] = {
                **self._credentials,
                CONF_ACCOUNT_REF: meter.account_ref,
                CONF_METER_REF: meter.meter_ref,
            }
            if unique_id != entry.unique_id:
                # Readings already archived before today came from the previous
                # meter; the new meter only fills gaps there.
                updates[CONF_METER_SINCE] = (
                    datetime.now(ZoneInfo(PORTAL_TIME_ZONE)).date().isoformat()
                )
            # CONF_STATISTIC_SUFFIX is deliberately untouched: the statistic IDs,
            # history, and Energy dashboard selection carry over to the new meter.
            return self.async_update_reload_and_abort(
                entry, unique_id=unique_id, data_updates=updates
            )
        current = opaque_meter_unique_id(
            entry.data[CONF_ACCOUNT_REF], entry.data[CONF_METER_REF]
        )
        return self.async_show_form(
            step_id="reconfigure_meter",
            data_schema=self._meter_schema(current),
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Start reauthentication for an existing entry."""

        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate replacement credentials and reload the entry."""

        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            username = str(user_input[CONF_USERNAME]).strip()
            password = str(user_input[CONF_PASSWORD])
            if await self._async_try_validate(username, password, errors):
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME,
                        default=entry.data[CONF_USERNAME],
                    ): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
        )


OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Required(
            CONF_BILLING_CYCLE_START_DAY,
            default=DEFAULT_BILLING_CYCLE_START_DAY,
        ): vol.All(vol.Coerce(int), vol.Range(min=1, max=28)),
    }
)


class LongmontOptionsFlow(OptionsFlow):
    """Configure the billing cycle used for tiered cost estimates."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the local day each billing cycle starts."""

        if user_input is not None:
            return self.async_create_entry(data=OPTIONS_SCHEMA(user_input))
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )
