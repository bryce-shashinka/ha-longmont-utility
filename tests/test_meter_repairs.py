"""Coordinator repair issues and the reconfigure (switch meter) flow."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.longmont_utility.client import (
    AccountNotFound,
    ExportFailed,
    MeterInfo,
    MeterNotFound,
    NoAuthorizedAccounts,
    NoMetersFound,
)
from custom_components.longmont_utility.config_flow import (
    LongmontUtilityConfigFlow,
    opaque_meter_unique_id,
)

ENTRY_DATA = {
    "username": "person@example.invalid",
    "password": "not-a-secret",
    "account_ref": "acct-old-1108",
    "meter_ref": "meter-old-7108",
    "statistic_suffix": "suffix-test",
}


class _FailingClient:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def authenticate(self) -> None:
        return None

    async def download_usage(self, meter, start, end):
        raise self.error


def _coordinator(monkeypatch, error: Exception):
    import custom_components.longmont_utility.coordinator as module

    created: list[tuple[str, dict[str, Any]]] = []
    deleted: list[str] = []
    monkeypatch.setattr(
        module.ir,
        "async_create_issue",
        lambda hass, domain, issue_id, **kwargs: created.append((issue_id, kwargs)),
    )
    monkeypatch.setattr(
        module.ir,
        "async_delete_issue",
        lambda hass, domain, issue_id: deleted.append(issue_id),
    )
    monkeypatch.setattr(module, "_meter_problem_since", {})
    coordinator = module.LongmontDataUpdateCoordinator.__new__(
        module.LongmontDataUpdateCoordinator
    )
    coordinator.hass = None
    coordinator._entry = SimpleNamespace(
        entry_id="entry-test", title="Longmont electricity", data=ENTRY_DATA
    )
    coordinator._client = _FailingClient(error)
    coordinator._initial = False

    async def no_rate_change() -> bool:
        return False

    coordinator._async_check_rates = no_rate_change
    coordinator.deleted = deleted
    return coordinator, created


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (NoAuthorizedAccounts("x"), "no_accounts"),
        (AccountNotFound("x"), "account_not_found"),
        (NoMetersFound("x"), "no_meters"),
        (MeterNotFound("the configured electric meter is gone"), "meter_not_found"),
    ],
)
def test_meter_problems_raise_a_specific_repair(monkeypatch, error, key) -> None:
    import custom_components.longmont_utility.coordinator as module

    monkeypatch.setattr(module, "METER_ISSUE_AFTER", module.timedelta(0))
    coordinator, created = _coordinator(monkeypatch, error)

    with pytest.raises(UpdateFailed) as raised:
        asyncio.run(coordinator._async_update_data())

    assert str(raised.value).startswith("utility portal refresh failed: ")
    assert created[0][0] == "meter_unavailable_entry-test"
    assert created[0][1]["translation_key"] == key
    assert created[0][1]["translation_placeholders"] == {
        "title": "Longmont electricity"
    }


def test_transient_export_failures_name_the_cause_without_a_repair(
    monkeypatch,
) -> None:
    coordinator, created = _coordinator(
        monkeypatch, ExportFailed("utility export request failed (HTTP 500)")
    )

    with pytest.raises(UpdateFailed, match=r"export request failed \(HTTP 500\)"):
        asyncio.run(coordinator._async_update_data())
    assert created == []


def test_a_brief_meter_problem_does_not_raise_a_repair(monkeypatch) -> None:
    coordinator, created = _coordinator(monkeypatch, MeterNotFound("x"))

    with pytest.raises(UpdateFailed):
        asyncio.run(coordinator._async_update_data())
    assert created == []


def test_export_failure_after_the_meter_was_found_clears_the_meter_repair(
    monkeypatch,
) -> None:
    coordinator, _ = _coordinator(monkeypatch, ExportFailed("x"))
    coordinator._client.meter_verified = True

    with pytest.raises(UpdateFailed):
        asyncio.run(coordinator._async_update_data())
    assert coordinator.deleted == ["meter_unavailable_entry-test"]


def test_initial_export_failure_retries_the_routine_window(monkeypatch) -> None:
    from datetime import date

    calls: list[tuple[date, date]] = []

    class _Client:
        meter_verified = True

        async def authenticate(self) -> None:
            return None

        async def download_usage(self, meter, start, end):
            calls.append((start, end))
            raise ExportFailed("x")

    coordinator, _ = _coordinator(monkeypatch, ExportFailed("x"))
    coordinator._client = _Client()
    coordinator._initial = True

    with pytest.raises(UpdateFailed):
        asyncio.run(coordinator._async_update_data())
    assert [(end - start).days for start, end in calls] == [89, 6]


# Reconfigure ----------------------------------------------------------------

OLD = MeterInfo("acct-old-1108", "meter-old-7108", "Old unit")
NEW = MeterInfo("acct-new-2112", "meter-new-8112", "New unit")


def _flow(monkeypatch, others: list[str] | None = None):
    entry = SimpleNamespace(
        entry_id="entry-test",
        data=dict(ENTRY_DATA),
        unique_id=opaque_meter_unique_id(OLD.account_ref, OLD.meter_ref),
    )
    flow = LongmontUtilityConfigFlow()
    validated: list[tuple[str, str]] = []
    updates: list[dict[str, Any]] = []

    async def validate(username: str, password: str) -> None:
        validated.append((username, password))
        flow._meters = (OLD, NEW)

    monkeypatch.setattr(flow, "_async_validate", validate)
    monkeypatch.setattr(flow, "_get_reconfigure_entry", lambda: entry)
    monkeypatch.setattr(
        flow,
        "_async_current_entries",
        lambda include_ignore=True: [
            entry,
            *(
                SimpleNamespace(entry_id=f"other-{i}", unique_id=uid)
                for i, uid in enumerate(others or [])
            ),
        ],
    )

    def update(target, **kwargs):
        updates.append({"entry": target, **kwargs})
        return {"type": "abort", "reason": "reconfigure_successful"}

    monkeypatch.setattr(flow, "async_update_reload_and_abort", update)
    monkeypatch.setattr(
        flow,
        "async_show_form",
        lambda **kwargs: {"type": "form", **kwargs},
    )
    monkeypatch.setattr(
        flow, "async_abort", lambda reason: {"type": "abort", "reason": reason}
    )
    return flow, validated, updates


def test_reconfigure_with_blank_login_keeps_credentials_and_offers_all_meters(
    monkeypatch,
) -> None:
    flow, validated, _ = _flow(monkeypatch)

    result = asyncio.run(flow.async_step_reconfigure({}))

    assert validated == [("person@example.invalid", "not-a-secret")]
    assert result["step_id"] == "reconfigure_meter"
    choices = result["data_schema"].schema
    (key,) = choices
    assert set(choices[key].container) == {
        opaque_meter_unique_id(OLD.account_ref, OLD.meter_ref),
        opaque_meter_unique_id(NEW.account_ref, NEW.meter_ref),
    }


def test_switching_meters_keeps_the_statistic_and_updates_unique_id(
    monkeypatch,
) -> None:
    flow, _, updates = _flow(monkeypatch)
    asyncio.run(flow.async_step_reconfigure({}))
    selected = opaque_meter_unique_id(NEW.account_ref, NEW.meter_ref)

    result = asyncio.run(flow.async_step_reconfigure_meter({"meter_ref": selected}))

    assert result["reason"] == "reconfigure_successful"
    assert updates[0]["unique_id"] == selected
    data = updates[0]["data_updates"]
    assert data["account_ref"] == "acct-new-2112"
    assert data["meter_ref"] == "meter-new-8112"
    assert "statistic_suffix" not in data
    assert "meter_since" in data


def test_reselecting_the_same_meter_does_not_set_a_switch_date(monkeypatch) -> None:
    flow, _, updates = _flow(monkeypatch)
    asyncio.run(flow.async_step_reconfigure({}))
    same = opaque_meter_unique_id(OLD.account_ref, OLD.meter_ref)

    asyncio.run(flow.async_step_reconfigure_meter({"meter_ref": same}))

    assert "meter_since" not in updates[0]["data_updates"]


def test_a_new_email_needs_its_password(monkeypatch) -> None:
    flow, validated, _ = _flow(monkeypatch)

    result = asyncio.run(
        flow.async_step_reconfigure({"username": "other@example.invalid"})
    )

    assert result["errors"] == {"base": "password_required"}
    assert validated == []


def test_switching_to_a_meter_another_entry_owns_aborts(monkeypatch) -> None:
    selected = opaque_meter_unique_id(NEW.account_ref, NEW.meter_ref)
    flow, _, updates = _flow(monkeypatch, others=[selected])
    asyncio.run(flow.async_step_reconfigure({}))

    result = asyncio.run(flow.async_step_reconfigure_meter({"meter_ref": selected}))

    assert result == {"type": "abort", "reason": "already_configured"}
    assert updates == []


def test_reconfigure_reports_no_accounts(monkeypatch) -> None:
    flow, _, _ = _flow(monkeypatch)

    async def none(username: str, password: str) -> None:
        raise NoAuthorizedAccounts("x")

    monkeypatch.setattr(flow, "_async_validate", none)

    result = asyncio.run(flow.async_step_reconfigure({}))

    assert result["errors"] == {"base": "no_accounts"}
