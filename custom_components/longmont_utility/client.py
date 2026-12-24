"""Async client for the City of Longmont Cayenta utility portal."""

from __future__ import annotations

import asyncio
import logging
import ssl
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import parse_qs, quote, urlparse
from zoneinfo import ZoneInfo

from aiohttp import ClientTimeout

from .const import PORTAL_TIME_ZONE

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
from .csv_parser import CsvValidationError, parse_smart_meter_csv
from .models import ParsedDay

LOGIN_PATH = "/app/login.jsp"
SMART_METER_PATH = (
    "/app/capricorn?para=smartMeterConsumV3&inquiryType=hydro&tab=SMCONSUM"
)
EXPORT_KEY_PATH = (
    "/app/capricorn?para=ajaxDownloadConsumptionData&type=smartmeterV3"
    "&inquiryType=hydro&isGenerationDataAvailable=false"
)
_LOGGER = logging.getLogger(__name__)

PORTAL_INTERMEDIATE_CA = Path(__file__).with_name(
    "sectigo_public_server_authentication_ca_dv_r36.pem"
)


def portal_ssl_context() -> ssl.SSLContext:
    """Return normal system trust plus the portal's omitted intermediate CA.

    Loading certificates reads files; call this from an executor (see
    ``async_portal_ssl_context``), never directly on the event loop.
    """

    context = ssl.create_default_context()
    context.load_verify_locations(cafile=PORTAL_INTERMEDIATE_CA)
    return context


async def async_portal_ssl_context(hass: HomeAssistant) -> ssl.SSLContext:
    """Build the portal SSL context off the event loop."""

    return await hass.async_add_executor_job(portal_ssl_context)


class PortalError(Exception):
    """Base class for redacted portal errors.

    Messages are fixed strings chosen by this module; they never contain
    credentials, account or meter references, export keys, or portal HTML.
    """

    category = "portal_error"


class InvalidAuth(PortalError):
    """The portal rejected the configured credentials."""

    category = "invalid_auth"


class PortalProtocolError(PortalError):
    """The portal response did not match the supported contract."""

    category = "protocol"


class PortalUnavailable(PortalError):
    """The portal could not complete a request."""

    category = "unavailable"


class NoAuthorizedAccounts(PortalProtocolError):
    """The login works but no utility account is authorized for it."""

    category = "no_accounts"


class AccountNotFound(PortalProtocolError):
    """The configured utility account is no longer authorized for the login."""

    category = "account_not_found"


class NoMetersFound(PortalProtocolError):
    """The selected utility account shows no smart electric meter."""

    category = "no_meters"


class MeterNotFound(PortalProtocolError):
    """The configured meter is no longer shown for its utility account."""

    category = "meter_not_found"


class SessionExpired(PortalProtocolError):
    """The portal ended the session in the middle of a refresh."""

    category = "session_expired"


class ExportFailed(PortalProtocolError):
    """The portal did not produce the smart-meter CSV export."""

    category = "export_failed"


class _Response(Protocol):
    status: int
    url: object
    headers: dict[str, str]

    async def text(self) -> str: ...

    async def read(self) -> bytes: ...

    async def __aenter__(self) -> _Response: ...

    async def __aexit__(self, *args: object) -> None: ...


@dataclass(frozen=True, slots=True)
class MeterInfo:
    """Opaque references for an electric meter authorized to the account."""

    account_ref: str
    meter_ref: str
    label: str


@dataclass(slots=True)
class _Form:
    action: str
    method: str
    fields: dict[str, str]


@dataclass(slots=True)
class _Option:
    value: str
    text: str = ""


METER_FIELD = "selectedMeterId"
MAX_LABEL_LENGTH = 80
MAX_EXPORT_KEY_LENGTH = 4096


class _PortalHtmlParser(HTMLParser):
    """Collect only the structural pieces of a portal page this client uses."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[_Form] = []
        self.refresh_hrefs: list[str] = []
        self.meter_inputs: list[str] = []
        self.meter_options: list[_Option] = []
        self._form: _Form | None = None
        self._in_meter_select = False
        self._option: _Option | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form":
            self._form = _Form(
                action=values.get("action") or "",
                method=(values.get("method") or "get").upper(),
                fields={},
            )
            self.forms.append(self._form)
        elif tag == "input":
            name = values.get("name")
            if name and self._form is not None:
                self._form.fields[name] = values.get("value") or ""
            if name == METER_FIELD and (values.get("value") or "").strip():
                self.meter_inputs.append((values.get("value") or "").strip())
        elif tag == "select":
            self._in_meter_select = METER_FIELD in (
                values.get("name"),
                values.get("id"),
            )
        elif tag == "option" and self._in_meter_select:
            value = (values.get("value") or "").strip()
            self._option = _Option(value) if value else None
            if self._option is not None:
                self.meter_options.append(self._option)
        elif tag == "a" and values.get("href"):
            href = values["href"]
            if href and "inAccountNumber=" in href:
                self.refresh_hrefs.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        elif tag == "select":
            self._in_meter_select = False
            self._option = None
        elif tag == "option":
            self._option = None

    def handle_data(self, data: str) -> None:
        if self._option is not None:
            self._option.text += data


def _parse_html(payload: str) -> _PortalHtmlParser:
    parser = _PortalHtmlParser()
    parser.feed(payload)
    parser.close()
    return parser


def _ending(reference: str) -> str:
    """Return at most the last four characters of an identifying reference."""

    return reference[-4:]


def _clean_label(text: str, reference: str) -> str:
    """Return a bounded, single-line label that never shows a full reference."""

    label = " ".join(text.split())
    if reference and reference in label:
        label = label.replace(reference, f"…{_ending(reference)}")
    return label[:MAX_LABEL_LENGTH]


@dataclass(frozen=True, slots=True)
class _Account:
    ref: str
    path: str | None


def _accounts(account_page: str) -> tuple[_Account, ...]:
    """Return authorized accounts, in page order, from the account page links."""

    found: dict[str, _Account] = {}
    for href in _parse_html(account_page).refresh_hrefs:
        parsed = urlparse(href)
        refs = parse_qs(parsed.query).get("inAccountNumber", [])
        if len(refs) != 1 or not refs[0].strip():
            continue
        ref = refs[0].strip()
        # Follow only same-origin portal application links.
        path: str | None = None
        if not parsed.scheme and not parsed.netloc:
            if parsed.path.startswith("/app/"):
                path = f"{parsed.path}?{parsed.query}"
            elif parsed.path in ("capricorn", "./capricorn"):
                path = f"/app/capricorn?{parsed.query}"
        found.setdefault(ref, _Account(ref, path))
    return tuple(found.values())


def _meters(meter_page: str) -> tuple[tuple[str, str], ...]:
    """Return (meter reference, page label) pairs shown on the smart-meter page."""

    parser = _parse_html(meter_page)
    found: dict[str, str] = {}
    for option in parser.meter_options:
        found.setdefault(option.value, _clean_label(option.text, option.value))
    for value in parser.meter_inputs:
        found.setdefault(value, "")
    return tuple(found.items())


def _is_session_expired(url: str) -> bool:
    return urlparse(url).path.endswith(("/sessionExpired.jsp", "/login.jsp"))


def _looks_like_export_key(payload: str) -> bool:
    return (
        0 < len(payload) <= MAX_EXPORT_KEY_LENGTH
        and "<" not in payload
        and not any(character.isspace() for character in payload)
    )


class LongmontPortalClient:
    """Operate one serialized authenticated Longmont portal session."""

    def __init__(
        self,
        session: Any,
        username: str,
        password: str,
        *,
        base_url: str = "",
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._base_url = base_url.rstrip("/")
        self._ssl_context = ssl_context or portal_ssl_context()
        self._lock = asyncio.Lock()
        self._account_page: str | None = None

    async def _text(self, method: str, path: str, **kwargs: Any) -> tuple[str, str]:
        kwargs.setdefault("timeout", ClientTimeout(total=30))
        kwargs.setdefault("ssl", self._ssl_context)
        step = urlparse(path).path
        for attempt in range(3):
            try:
                async with self._session.request(
                    method, f"{self._base_url}{path}", **kwargs
                ) as response:
                    _LOGGER.debug(
                        "Portal %s %s -> HTTP %s", method, step, response.status
                    )
                    if response.status == 429 or response.status >= 500:
                        if attempt < 2:
                            retry_after = response.headers.get("Retry-After", "0")
                            try:
                                delay = min(30.0, max(0.0, float(retry_after)))
                            except ValueError:
                                delay = 0.0
                            await asyncio.sleep(delay)
                            continue
                        raise PortalUnavailable("utility portal request failed")
                    if response.status >= 400:
                        raise PortalProtocolError(
                            f"utility portal rejected a request (HTTP "
                            f"{response.status})"
                        )
                    return await response.text(), str(response.url)
            except PortalError:
                raise
            except Exception as err:
                raise PortalUnavailable("utility portal request failed") from err
        raise PortalUnavailable("utility portal request failed")

    async def authenticate(self) -> None:
        """Establish a portal session using the discovered login form."""

        async with self._lock:
            login_html, _ = await self._text("GET", LOGIN_PATH)
            forms = _parse_html(login_html).forms
            form = next(
                (
                    candidate
                    for candidate in forms
                    if "accessCode" in candidate.fields
                    and "password" in candidate.fields
                ),
                None,
            )
            if (
                form is None
                or form.method != "POST"
                or not form.action.startswith("/app/")
            ):
                raise PortalProtocolError("utility portal login form changed")
            data = dict(form.fields)
            data["accessCode"] = self._username
            data["password"] = self._password
            account_html, final_url = await self._text("POST", form.action, data=data)
            if final_url.endswith("/app/login.jsp"):
                raise InvalidAuth("utility portal authentication failed")
            self._account_page = account_html

    def _authorized_accounts(self) -> tuple[_Account, ...]:
        if self._account_page is None:
            raise PortalProtocolError("utility portal session is not authenticated")
        accounts = _accounts(self._account_page)
        _LOGGER.debug("Portal lists %d authorized account(s)", len(accounts))
        if not accounts:
            raise NoAuthorizedAccounts(
                "the utility portal login has no authorized account; portal "
                "guest access may have expired or been revoked"
            )
        return accounts

    async def _select_account(
        self, account: _Account, accounts: tuple[_Account, ...]
    ) -> None:
        """Make ``account`` the session's current account when several exist."""

        if len(accounts) == 1:
            return
        if account.path is None:
            raise PortalProtocolError("utility portal account link changed")
        _, final_url = await self._text("GET", account.path)
        if _is_session_expired(final_url):
            raise SessionExpired("utility portal session expired")

    async def _meter_page_refs(self) -> tuple[tuple[str, str], ...]:
        meter_html, final_url = await self._text("GET", SMART_METER_PATH)
        if _is_session_expired(final_url):
            raise SessionExpired("utility portal session expired")
        meters = _meters(meter_html)
        _LOGGER.debug("Smart-meter page lists %d meter(s)", len(meters))
        return meters

    async def discover_meters(self) -> tuple[MeterInfo, ...]:
        """Discover every electric meter on every account authorized to the login."""

        async with self._lock:
            accounts = self._authorized_accounts()
            discovered: list[MeterInfo] = []
            for account in accounts:
                await self._select_account(account, accounts)
                for meter_ref, page_label in await self._meter_page_refs():
                    label = page_label or f"Electric meter ending {_ending(meter_ref)}"
                    if len(accounts) > 1:
                        label = f"{label} (account ending {_ending(account.ref)})"
                    discovered.append(
                        MeterInfo(
                            account_ref=account.ref,
                            meter_ref=meter_ref,
                            label=label,
                        )
                    )
            if not discovered:
                raise NoMetersFound(
                    "the utility portal shows no smart electric meter for this login"
                )
            return tuple(discovered)

    async def _prepare_meter(self, meter: MeterInfo) -> None:
        """Select the meter's account and confirm the portal still lists the meter."""

        accounts = self._authorized_accounts()
        account = next(
            (item for item in accounts if item.ref == meter.account_ref), None
        )
        if account is None:
            raise AccountNotFound(
                "the configured utility account is no longer authorized for this login"
            )
        await self._select_account(account, accounts)
        meters = await self._meter_page_refs()
        if not meters:
            raise NoMetersFound(
                "the utility portal shows no smart electric meter for the "
                "configured account"
            )
        if meter.meter_ref not in {meter_ref for meter_ref, _ in meters}:
            raise MeterNotFound(
                "the configured electric meter is no longer listed on the utility "
                "account"
            )

    async def download_usage(
        self,
        meter: MeterInfo,
        start: date,
        end: date,
    ) -> tuple[ParsedDay, ...]:
        """Download and normalize a daily export of quarter-hour readings."""

        if end < start or (end - start).days >= 90:
            raise PortalProtocolError("usage range must be between 1 and 90 days")
        async with self._lock:
            await self._prepare_meter(meter)
            _, final_url = await self._text(
                "POST",
                "/app/capricorn",
                data={
                    "para": "smartMeterConsumV3",
                    "userAction": "refreshChart",
                    "type": "daily",
                    "inquiryType": "hydro",
                    "dailyFromDate": start.isoformat(),
                    "dailyToDate": end.isoformat(),
                    "tab": "SMCONSUM",
                    METER_FIELD: meter.meter_ref,
                },
            )
            if _is_session_expired(final_url):
                raise SessionExpired("utility portal session expired")
            export_key, final_url = await self._text("GET", EXPORT_KEY_PATH)
            export_key = export_key.strip()
            if _is_session_expired(final_url):
                raise SessionExpired("utility portal session expired")
            if not export_key:
                raise ExportFailed("utility portal returned no export key")
            if not _looks_like_export_key(export_key):
                raise ExportFailed(
                    "utility portal returned a page instead of an export key"
                )
            path = f"/app/ExcelExport?key={quote(export_key, safe='')}"
            try:
                async with self._session.request(
                    "POST",
                    f"{self._base_url}{path}",
                    data=b"",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=ClientTimeout(total=30),
                    ssl=self._ssl_context,
                ) as response:
                    content_type = response.headers.get("Content-Type", "").lower()
                    _LOGGER.debug(
                        "Portal POST /app/ExcelExport -> HTTP %s (%s)",
                        response.status,
                        content_type.split(";")[0] or "no content type",
                    )
                    if response.status != 200:
                        raise ExportFailed(
                            f"utility export request failed (HTTP {response.status})"
                        )
                    content_disposition = response.headers.get(
                        "Content-Disposition", ""
                    ).lower()
                    is_csv_attachment = (
                        "attachment" in content_disposition
                        and ".csv" in content_disposition
                    )
                    if "csv" not in content_type and not is_csv_attachment:
                        raise ExportFailed("utility export was not CSV")
                    payload = (await response.read()).decode("utf-8-sig")
            except PortalError:
                raise
            except Exception as err:
                raise PortalUnavailable("utility export request failed") from err
            try:
                return parse_smart_meter_csv(payload, ZoneInfo(PORTAL_TIME_ZONE))
            except CsvValidationError as err:
                raise PortalProtocolError(
                    f"utility export could not be validated: {err}"
                ) from err
