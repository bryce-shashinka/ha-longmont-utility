"""Multiple accounts/meters, moves, and the specific portal failures."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from custom_components.longmont_utility.client import (
    AccountNotFound,
    ExportFailed,
    LongmontPortalClient,
    MeterInfo,
    MeterNotFound,
    NoAuthorizedAccounts,
    NoMetersFound,
    PortalProtocolError,
    SessionExpired,
)
from tests.test_client import (
    ACCOUNT_HTML,
    METER_HTML,
    FakeResponse,
    FakeSession,
    synthetic_csv,
)

SMART_METER_PATH = (
    "/app/capricorn?para=smartMeterConsumV3&inquiryType=hydro&tab=SMCONSUM"
)

TWO_ACCOUNT_HTML = (
    '<a href="/app/capricorn?para=selectAccount&amp;userAction=refresh'
    '&amp;inAccountNumber=acct-old-1108&amp;inMeterID=">Refresh</a>'
    '<a href="/app/capricorn?para=selectAccount&amp;userAction=refresh'
    '&amp;inAccountNumber=acct-new-2112&amp;inMeterID=">Refresh</a>'
    # A duplicate link for the same account must not create a second account.
    '<a href="/app/capricorn?para=selectAccount&amp;userAction=refresh'
    '&amp;inAccountNumber=acct-new-2112&amp;inMeterID=">Again</a>'
)

NO_ACCOUNT_HTML = "<html><body>Welcome</body></html>"
NO_METER_HTML = '<form name="hydroInquiry"><input name="tab" value="x"></form>'

TWO_METER_SELECT_HTML = """
<form name="hydroInquiry">
  <select name="selectedMeterId">
    <option value="">Select a meter</option>
    <option value="meter-a-0001" selected>  100 Example St Unit A
      (meter-a-0001) </option>
    <option value="meter-b-0002">200 Example St Unit B</option>
  </select>
</form>
"""

TWO_METER_FORMS_HTML = """
<form name="m1"><input type="hidden" name="selectedMeterId" value="meter-a-0001">
</form>
<form name="m2"><input type="hidden" name="selectedMeterId" value="meter-b-0002">
</form>
"""


def _client(responses: list[FakeResponse], account_page: str) -> LongmontPortalClient:
    client = LongmontPortalClient(
        FakeSession(responses), "person@example.invalid", "not-a-secret"
    )
    client._account_page = account_page
    return client


def _export_ok() -> list[FakeResponse]:
    return [
        FakeResponse(text="ok"),
        FakeResponse(text="synthetic-export-key"),
        FakeResponse(body=synthetic_csv().encode(), content_type="text/csv"),
    ]


# Discovery: 0, 1, 2+ meters ------------------------------------------------


def test_zero_accounts_is_a_specific_error() -> None:
    client = _client([], NO_ACCOUNT_HTML)

    with pytest.raises(NoAuthorizedAccounts, match="guest access"):
        asyncio.run(client.discover_meters())


def test_zero_meters_is_a_specific_error() -> None:
    client = _client([FakeResponse(text=NO_METER_HTML)], ACCOUNT_HTML)

    with pytest.raises(NoMetersFound):
        asyncio.run(client.discover_meters())


def test_two_meters_in_a_select_are_both_offered_with_safe_labels() -> None:
    client = _client([FakeResponse(text=TWO_METER_SELECT_HTML)], ACCOUNT_HTML)

    meters = asyncio.run(client.discover_meters())

    assert [meter.meter_ref for meter in meters] == ["meter-a-0001", "meter-b-0002"]
    assert meters[0].label == "100 Example St Unit A (…0001)"
    assert meters[1].label == "200 Example St Unit B"
    assert all(meter.account_ref == "acct-test-1" for meter in meters)


def test_two_meters_in_separate_forms_are_both_offered() -> None:
    client = _client([FakeResponse(text=TWO_METER_FORMS_HTML)], ACCOUNT_HTML)

    meters = asyncio.run(client.discover_meters())

    assert [meter.label for meter in meters] == [
        "Electric meter ending 0001",
        "Electric meter ending 0002",
    ]


def test_every_authorized_account_is_searched_for_meters() -> None:
    session = FakeSession(
        [
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML.replace("meter-test-1", "meter-old-7108")),
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML.replace("meter-test-1", "meter-new-8112")),
        ]
    )
    client = LongmontPortalClient(session, "person@example.invalid", "not-a-secret")
    client._account_page = TWO_ACCOUNT_HTML

    meters = asyncio.run(client.discover_meters())

    assert [(m.account_ref, m.meter_ref) for m in meters] == [
        ("acct-old-1108", "meter-old-7108"),
        ("acct-new-2112", "meter-new-8112"),
    ]
    assert meters[1].label == "Electric meter ending 8112 (account ending 2112)"
    assert session.requests[2][:2] == (
        "GET",
        "/app/capricorn?para=selectAccount&userAction=refresh"
        "&inAccountNumber=acct-new-2112&inMeterID=",
    )


def test_cross_origin_account_links_are_never_followed() -> None:
    page = TWO_ACCOUNT_HTML.replace(
        "/app/capricorn?para=selectAccount", "https://example.invalid/x?para=s", 1
    )
    session = FakeSession(
        [
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML.replace("meter-test-1", "meter-new-8112")),
        ]
    )
    client = LongmontPortalClient(session, "person@example.invalid", "not-a-secret")
    client._account_page = page

    meters = asyncio.run(client.discover_meters())

    assert [m.meter_ref for m in meters] == ["meter-new-8112"]
    assert all("example.invalid" not in url for _, url, _ in session.requests)


def test_same_origin_absolute_account_links_are_followed() -> None:
    page = TWO_ACCOUNT_HTML.replace(
        "/app/capricorn?para=selectAccount",
        "https://portal.example.test/app/capricorn?para=selectAccount",
    )
    session = FakeSession(
        [
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML),
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML.replace("meter-test-1", "meter-new-8112")),
        ]
    )
    client = LongmontPortalClient(
        session,
        "person@example.invalid",
        "not-a-secret",
        base_url="https://portal.example.test",
    )
    client._account_page = page

    meters = asyncio.run(client.discover_meters())

    assert len(meters) == 2
    assert session.requests[0][1].startswith(
        "https://portal.example.test/app/capricorn?para=selectAccount"
    )


def test_javascript_links_are_not_accounts() -> None:
    page = ACCOUNT_HTML + (
        "<a href=\"javascript:go('capricorn?inAccountNumber=A2')\">x</a>"
    )
    client = _client([FakeResponse(text=METER_HTML)], page)

    meters = asyncio.run(client.discover_meters())

    assert [m.account_ref for m in meters] == ["acct-test-1"]


def test_one_broken_account_does_not_hide_the_others() -> None:
    session = FakeSession(
        [
            FakeResponse(status=404),
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML.replace("meter-test-1", "meter-new-8112")),
        ]
    )
    client = LongmontPortalClient(session, "person@example.invalid", "not-a-secret")
    client._account_page = TWO_ACCOUNT_HTML

    meters = asyncio.run(client.discover_meters())

    assert [m.account_ref for m in meters] == ["acct-new-2112"]


def test_the_same_meter_under_two_accounts_is_offered_once() -> None:
    session = FakeSession(
        [
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML),
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML),
        ]
    )
    client = LongmontPortalClient(session, "person@example.invalid", "not-a-secret")
    client._account_page = TWO_ACCOUNT_HTML

    assert len(asyncio.run(client.discover_meters())) == 1


def test_placeholder_and_disabled_options_are_not_meters() -> None:
    page = """
    <form name="hydroInquiry"><select id="selectedMeterId">
      <option value="0">-- Select --</option>
      <option value="-1" disabled>None</option>
      <option value="meter-a-0001">Acct acct-test-1 meter</option>
    </select></form>
    """
    client = _client([FakeResponse(text=page)], ACCOUNT_HTML)

    meters = asyncio.run(client.discover_meters())

    assert [m.meter_ref for m in meters] == ["meter-a-0001"]
    assert "acct-test-1" not in meters[0].label


def test_a_maintenance_page_is_not_reported_as_no_meters() -> None:
    client = _client(
        [FakeResponse(text="<html>Down for maintenance</html>")], ACCOUNT_HTML
    )

    with pytest.raises(PortalProtocolError) as raised:
        asyncio.run(client.discover_meters())
    assert not isinstance(raised.value, NoMetersFound)


def test_a_login_page_instead_of_an_export_key_is_session_expiry() -> None:
    login = (
        '<form method="post" action="/app/x"><input name="accessCode">'
        '<input name="password"></form>'
    )
    with pytest.raises(SessionExpired):
        _download(
            [
                FakeResponse(text=METER_HTML),
                FakeResponse(text="ok"),
                FakeResponse(text=login),
            ]
        )


# Refresh: stored account/meter after a move --------------------------------


def test_download_selects_the_configured_account_first() -> None:
    session = FakeSession(
        [
            FakeResponse(text="account selected"),
            FakeResponse(text=METER_HTML.replace("meter-test-1", "meter-new-8112")),
            *_export_ok(),
        ]
    )
    client = LongmontPortalClient(session, "person@example.invalid", "not-a-secret")
    client._account_page = TWO_ACCOUNT_HTML
    meter = MeterInfo("acct-new-2112", "meter-new-8112", "x")

    parsed = asyncio.run(
        client.download_usage(meter, date(2026, 8, 5), date(2026, 8, 5))
    )

    assert parsed[0].total_kwh == 12
    assert "inAccountNumber=acct-new-2112" in session.requests[0][1]
    assert session.requests[2][2]["data"]["selectedMeterId"] == "meter-new-8112"


def test_stored_account_missing_after_a_move_is_specific() -> None:
    client = _client([], TWO_ACCOUNT_HTML)
    meter = MeterInfo("acct-gone-9999", "meter-test-1", "x")

    with pytest.raises(AccountNotFound) as raised:
        asyncio.run(client.download_usage(meter, date(2026, 8, 5), date(2026, 8, 5)))
    assert "acct-gone-9999" not in str(raised.value)


def test_stored_meter_missing_is_specific_and_redacted() -> None:
    client = _client([FakeResponse(text=TWO_METER_SELECT_HTML)], ACCOUNT_HTML)
    meter = MeterInfo("acct-test-1", "meter-gone-9999", "x")

    with pytest.raises(MeterNotFound) as raised:
        asyncio.run(client.download_usage(meter, date(2026, 8, 5), date(2026, 8, 5)))
    assert "meter-gone-9999" not in str(raised.value)
    assert "acct-test-1" not in str(raised.value)


def test_no_accounts_at_refresh_is_specific() -> None:
    client = _client([], NO_ACCOUNT_HTML)
    meter = MeterInfo("acct-test-1", "meter-test-1", "x")

    with pytest.raises(NoAuthorizedAccounts):
        asyncio.run(client.download_usage(meter, date(2026, 8, 5), date(2026, 8, 5)))


# The observed live failure: ExcelExport returning a non-200 ----------------


def _download(responses: list[FakeResponse]) -> None:
    client = _client(responses, ACCOUNT_HTML)
    meter = MeterInfo("acct-test-1", "meter-test-1", "x")
    asyncio.run(client.download_usage(meter, date(2026, 8, 5), date(2026, 8, 5)))


def test_export_http_error_reports_the_status_code() -> None:
    with pytest.raises(ExportFailed, match=r"HTTP 500"):
        _download(
            [
                FakeResponse(text=METER_HTML),
                FakeResponse(text="ok"),
                FakeResponse(text="synthetic-export-key"),
                FakeResponse(status=500, text="<html>Error</html>"),
            ]
        )


def test_an_html_page_instead_of_an_export_key_is_caught_before_export() -> None:
    session_responses = [
        FakeResponse(text=METER_HTML),
        FakeResponse(text="ok"),
        FakeResponse(text="<html><body>An error occurred</body></html>"),
    ]
    with pytest.raises(ExportFailed, match="instead of an export key"):
        _download(session_responses)


def test_session_expiry_mid_refresh_is_specific() -> None:
    with pytest.raises(SessionExpired):
        _download(
            [
                FakeResponse(text=METER_HTML),
                FakeResponse(
                    text="expired",
                    url="https://myutilityaccount.longmontcolorado.gov/app/sessionExpired.jsp",
                ),
            ]
        )


def test_invalid_csv_becomes_a_portal_error_not_a_crash() -> None:
    with pytest.raises(PortalProtocolError, match="could not be validated"):
        _download(
            [
                FakeResponse(text=METER_HTML),
                FakeResponse(text="ok"),
                FakeResponse(text="synthetic-export-key"),
                FakeResponse(
                    body=b'"Reading Date"\r\n"2026-08-05",1\r\n',
                    content_type="text/csv",
                ),
            ]
        )


def test_export_is_submitted_like_the_browser_form() -> None:
    session = FakeSession([FakeResponse(text=METER_HTML), *_export_ok()])
    client = LongmontPortalClient(session, "person@example.invalid", "not-a-secret")
    client._account_page = ACCOUNT_HTML

    asyncio.run(
        client.download_usage(
            MeterInfo("acct-test-1", "meter-test-1", "x"),
            date(2026, 8, 5),
            date(2026, 8, 5),
        )
    )

    method, _, kwargs = session.requests[-1]
    assert method == "POST"
    assert kwargs["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}


def test_page_structure_summary_has_names_and_counts_but_no_values() -> None:
    from custom_components.longmont_utility.client import describe_page_structure

    page = """
    <html><head><title> Smart Meter 12345678 </title></head><body>
    <p>Service at 100 Example St Unit A, Jane Doe</p>
    <form name="hydroInquiry" action="/app/capricorn?inAccountNumber=acct-secret">
      <input type="hidden" name="meterNumber" value="meter-secret-0001">
      <input name="addr_98765432" value="100 Example St">
      <select id="usageMeter"><option value="m1">Unit A meter-secret-0001</option>
      <option value="m2">Unit B</option></select>
    </form><iframe src="/app/x?key=secret-key"></iframe></body></html>
    """

    summary = describe_page_structure(page)

    assert "input:meterNumber" in summary
    assert "select:usageMeter" in summary
    assert "usageMeter(2 options)" in summary
    assert "iframe=1" in summary
    assert "hydroInquiry" in summary
    assert "?(len=13)" in summary  # addr_98765432 has too many digits to log
    assert "Smart Meter ########" in summary
    for secret in (
        "meter-secret",
        "acct-secret",
        "secret-key",
        "Example St",
        "Jane",
        "Unit",
        "12345678",
        "98765432",
    ):
        assert secret not in summary


def test_page_structure_ignores_body_svg_and_unclosed_titles() -> None:
    from custom_components.longmont_utility.client import describe_page_structure

    svg = (
        "<html><head><title>Smart Meter</title></head><body>"
        "<svg><title>Jane Doe 100 Example St</title></svg></body></html>"
    )
    unclosed = "<html><head><title>Smart<body><p>Jane Doe, acct 12-345</p>"

    assert "title='Smart Meter'" in describe_page_structure(svg)
    assert "Jane" not in describe_page_structure(svg)
    leaked = describe_page_structure(unclosed)
    assert "Jane" not in leaked and "<unparsed" in leaked


def test_page_structure_masks_token_like_names_and_is_bounded() -> None:
    from custom_components.longmont_utility.client import describe_page_structure

    page = (
        '<form name="f"><input name="k_a3f9c2e1b7d4e5f6a7b8c9"><input name="x1"></form>'
    )
    summary = describe_page_structure(page)
    assert "a3f9" not in summary and "input:x#" in summary

    huge = "<form>" + "<input name='field'>" * 100_000 + "</form>"
    assert len(describe_page_structure(huge)) <= 2048
