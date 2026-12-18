"""Unit tests for the MyMeter async API client and HTML/CSV parsers."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

import pytest

from custom_components.mymeter.api import (
    MyMeterClient,
    extract_csrf_token,
    normalize_portal_url,
    parse_manage_accounts,
    parse_properties,
    parse_unit_header,
    parse_usage_csv,
    parse_utility_name,
    portal_slug,
)
from custom_components.mymeter.exceptions import (
    AuthChallengeRequired,
    CannotConnect,
    InvalidAuth,
    PasswordExpired,
)
from custom_components.mymeter.models import MeasurementUnit, MeterInfo, ServiceType
from tests.conftest import (
    DASHBOARD_MULTI_PROP_HTML,
    DASHBOARD_SINGLE_PROP_HTML,
    HOME_HTML,
    LOGIN_ACTIONS_COMPLETE_JSON,
    LOGIN_ACTIONS_HTML,
    LOGIN_INVALID_AUTH,
    LOGIN_PASSWORD_EXPIRED,
    LOGIN_SECRET_QUESTION,
    LOGIN_SUCCESS_DIRECT_DASHBOARD,
    LOGIN_SUCCESS_LOGIN_ACTIONS,
    MANAGE_ACCOUNTS_HTML,
    PORTAL_URL,
    TEST_PASSWORD,
    TEST_TZ,
    TEST_USER,
    TRANSACTIONS_JSON,
    WIDGET_OVERLAY_JSON,
    FakeSession,
    make_download_settings_json,
)


class TestUrlAndParsers:
    """Tests for URL normalization, slug generation, and pure HTML/CSV parsers."""

    def test_normalize_portal_url_https_and_subpath(self) -> None:
        assert normalize_portal_url("https://MyMeter.Example.Gov/") == "https://mymeter.example.gov"
        assert (
            normalize_portal_url("https://example.gov/portal/mymeter/")
            == "https://example.gov/portal/mymeter"
        )

    @pytest.mark.parametrize("bad_url", ["", "http://example.gov", "example.gov", "ftp://a.com"])
    def test_normalize_portal_url_rejects_non_https(self, bad_url: str) -> None:
        with pytest.raises(ValueError, match=r"(required|https://)"):
            normalize_portal_url(bad_url)

    def test_portal_slug(self) -> None:
        assert portal_slug("https://mymeter.example-utility.gov") == "mymeter_example_utility_gov"
        assert portal_slug("https://util.example.com/sub") == "util_example_com_sub"

    def test_extract_csrf_token_both_attribute_orders(self) -> None:
        assert (
            extract_csrf_token('<input name="__RequestVerificationToken" value="AAA" />') == "AAA"
        )
        assert (
            extract_csrf_token('<input value="BBB" name="__RequestVerificationToken" />') == "BBB"
        )

    def test_parse_utility_name_priority_and_fallbacks(self) -> None:
        assert parse_utility_name(HOME_HTML) == "Example Public Works"
        assert (
            parse_utility_name('<span class="utility">City Water Dept</span>') == "City Water Dept"
        )
        assert (
            parse_utility_name(
                '<a href="#">Contact Us</a><a href="#">Contact Metro Water District</a>'
            )
            == "Metro Water District"
        )
        assert parse_utility_name("<div>No partner info</div>") is None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("gal", MeasurementUnit.GALLONS),
            ("Gallons", MeasurementUnit.GALLONS),
            ("CCF", MeasurementUnit.CENTUM_CUBIC_FEET),
            ("ft3", MeasurementUnit.CUBIC_FEET),
            ("m³", MeasurementUnit.CUBIC_METERS),
            ("m3", MeasurementUnit.CUBIC_METERS),
            ("L", MeasurementUnit.LITERS),
            ("kWh", MeasurementUnit.KWH),
            ("Therms", MeasurementUnit.THERMS),
            ("unknown_col", MeasurementUnit.UNKNOWN),
        ],
    )
    def test_parse_unit_header(self, raw: str, expected: MeasurementUnit) -> None:
        assert parse_unit_header(raw) == expected

    def test_parse_properties(self) -> None:
        props = parse_properties(DASHBOARD_MULTI_PROP_HTML)
        assert len(props) == 2
        assert props[0].property_id == "1001"
        assert props[0].name == "Maple Residence"
        assert props[0].is_current is True
        assert props[1].property_id == "1002"
        assert props[1].name == "Oak Cottage"
        assert props[1].is_current is False

    def test_parse_manage_accounts(self) -> None:
        accts = parse_manage_accounts(MANAGE_ACCOUNTS_HTML)
        assert len(accts) == 1
        assert accts[0].account_id == "9990001-000123456"
        assert accts[0].account_display_id == "3456"
        assert accts[0].current_balance == 42.50
        assert accts[0].bill_due_date == date(2027, 1, 15)

    def test_parse_usage_csv_dst_fallback_disambiguation(self) -> None:
        """On Nov 1, 2026 in America/Chicago, 01:00 AM occurs twice (CDT then CST)."""
        csv_text = "\ufeffStart,Meter,gal\n" + "\n".join(
            [
                '"11/01/2026 12:00:00 AM","Meter #10020030","1.00"',
                '"11/01/2026 1:00:00 AM","Meter #10020030","2.50"',
                '"11/01/2026 1:00:00 AM","Meter #10020030","3.50"',
                '"11/01/2026 2:00:00 AM","Meter #10020030","4.00"',
            ]
        )
        unit, pts = parse_usage_csv(csv_text, TEST_TZ, expected_meter_number="10020030")
        assert unit == MeasurementUnit.GALLONS
        assert len(pts) == 4
        assert [p.timestamp_utc for p in pts] == [
            datetime(2026, 11, 1, 5, 0, tzinfo=UTC),  # 00:00 CDT (-5)
            datetime(2026, 11, 1, 6, 0, tzinfo=UTC),  # 01:00 CDT (-5, fold=0)
            datetime(2026, 11, 1, 7, 0, tzinfo=UTC),  # 01:00 CST (-6, fold=1)
            datetime(2026, 11, 1, 8, 0, tzinfo=UTC),  # 02:00 CST (-6)
        ]
        assert [p.usage for p in pts] == [1.0, 2.5, 3.5, 4.0]

    def test_parse_usage_csv_non_dst_duplicate_keeps_last_not_sum(self) -> None:
        """Duplicate timestamps outside DST must overwrite, never double-count."""
        csv_text = (
            "Start,Meter,CCF\n"
            '"12/10/2026 1:00:00 AM","Meter #10020030","1.50"\n'
            '"12/10/2026 1:00:00 AM","Meter #10020030","2.25"\n'
            '"12/10/2026 2:00:00 AM","Meter #99999999","99.00"\n'
        )
        unit, pts = parse_usage_csv(csv_text, TEST_TZ, expected_meter_number="10020030")
        assert unit == MeasurementUnit.CENTUM_CUBIC_FEET
        assert len(pts) == 1
        assert pts[0].usage == 2.25


class TestMyMeterClientHttp:
    """Async HTTP tests for login, discovery, chunked CSV download, and billing."""

    async def test_login_with_login_actions_sync(self) -> None:
        session = FakeSession()
        session.get(f"{PORTAL_URL}/", body=HOME_HTML)
        session.post(f"{PORTAL_URL}/Home/Login", body=LOGIN_SUCCESS_LOGIN_ACTIONS)
        session.get(f"{PORTAL_URL}/Integration/LoginActions", body=LOGIN_ACTIONS_HTML)
        session.post(f"{PORTAL_URL}/Integration/LoadIntegrationData", body="", repeat=True)
        session.get(
            f"{PORTAL_URL}/Integration/LoginActionsComplete",
            body=LOGIN_ACTIONS_COMPLETE_JSON,
        )

        client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        await client.async_login(run_sync_actions=True)
        assert client.utility_name == "Example Public Works"

        la_calls = [
            req
            for req in session.requests
            if req.method == "POST" and req.url.endswith("/Integration/LoadIntegrationData")
        ]
        assert len(la_calls) == 3

    async def test_login_skip_sync_actions(self) -> None:
        session = FakeSession()
        session.get(f"{PORTAL_URL}/", body=HOME_HTML)
        session.post(f"{PORTAL_URL}/Home/Login", body=LOGIN_SUCCESS_DIRECT_DASHBOARD)

        client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        await client.async_login(run_sync_actions=False)
        assert len(session.requests) == 2

    async def test_login_error_variants(self) -> None:
        cases = [
            (LOGIN_INVALID_AUTH, InvalidAuth),
            (LOGIN_SECRET_QUESTION, AuthChallengeRequired),
            (LOGIN_PASSWORD_EXPIRED, PasswordExpired),
        ]
        for body, exc_cls in cases:
            session = FakeSession()
            session.get(f"{PORTAL_URL}/", body=HOME_HTML)
            session.post(f"{PORTAL_URL}/Home/Login", body=body)
            client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
            with pytest.raises(exc_cls):
                await client.async_login()

    async def test_login_server_500_raises_cannot_connect(self) -> None:
        session = FakeSession()
        session.get(f"{PORTAL_URL}/", status=503, body="Service Unavailable")
        client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        with pytest.raises(CannotConnect):
            await client.async_login()

    async def test_discover_multi_property_meters(self) -> None:
        session = FakeSession()
        session.get(f"{PORTAL_URL}/Dashboard", body=DASHBOARD_MULTI_PROP_HTML)
        session.get(f"{PORTAL_URL}/ManageAccounts", body=MANAGE_ACCOUNTS_HTML)
        session.get(
            f"{PORTAL_URL}/Usage/InitializeDownloadSettings",
            body=make_download_settings_json(meters=[("50001", "Meter #10020030 (WK1)")]),
        )
        session.get(f"{PORTAL_URL}/Dashboard/SetMeterGroup?meterGroupId=1002", body="OK")
        session.get(
            f"{PORTAL_URL}/Usage/InitializeDownloadSettings",
            body=make_download_settings_json(
                meters=[("50002", "Meter #20030040 (WK2)")], unit="CCF"
            ),
        )

        client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        meters = await client.async_discover_meters()

        assert len(meters) == 2
        assert meters[0].meter_id == "50001"
        assert meters[0].meter_number == "10020030"
        assert meters[0].unit == MeasurementUnit.GALLONS
        assert meters[1].meter_id == "50002"
        assert meters[1].meter_number == "20030040"
        assert meters[1].unit == MeasurementUnit.CENTUM_CUBIC_FEET

    async def test_download_uses_contiguous_column_options_and_chunks_multiyear(self) -> None:
        meter = MeterInfo(
            meter_id="50001",
            meter_number="10020030",
            label="Meter #10020030",
            property_id="1001",
            property_name="Maple Residence",
            service_type=ServiceType.WATER,
            service_type_value="2",
            unit=MeasurementUnit.GALLONS,
        )
        csv_chunk_1 = 'Start,Meter,gal\n"01/05/2025 12:00:00 AM","Meter #10020030","10.50"\n'
        csv_chunk_2 = 'Start,Meter,gal\n"01/05/2026 12:00:00 AM","Meter #10020030","20.25"\n'

        session = FakeSession()
        session.get(f"{PORTAL_URL}/Dashboard/SetMeterGroup?meterGroupId=1001", body="OK")
        session.get(
            f"{PORTAL_URL}/Usage/InitializeDownloadSettings",
            body=make_download_settings_json(),
        )
        session.post(f"{PORTAL_URL}/Usage/Download", body=csv_chunk_1)
        session.post(f"{PORTAL_URL}/Usage/Download", body=csv_chunk_2)

        client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        unit, pts = await client.async_get_hourly_usage(meter, date(2025, 1, 1), date(2026, 2, 1))

        dl_calls = [
            req
            for req in session.requests
            if req.method == "POST" and req.url.endswith("/Usage/Download")
        ]
        assert len(dl_calls) == 2

        first_data = dict(dl_calls[0].data)
        assert first_data["ColumnOptions[0].Value"] == "ReadDate"
        assert first_data["ColumnOptions[1].Value"] == "Meter"
        assert first_data["ColumnOptions[2].Value"] == "Consumption"
        assert first_data["Start"] == "2024-12-31"  # padded -1 day

        assert unit == MeasurementUnit.GALLONS
        assert len(pts) == 2
        assert [p.usage for p in pts] == [10.5, 20.25]

    async def test_download_reauthenticates_once_on_session_expiry(self) -> None:
        meter = MeterInfo(
            meter_id="50001",
            meter_number="10020030",
            label="Meter #10020030",
            property_id="",
            property_name="Default",
            service_type=ServiceType.WATER,
            service_type_value="2",
        )
        csv_ok = 'Start,Meter,gal\n"12/15/2026 1:00:00 PM","Meter #10020030","5.50"\n'

        session = FakeSession()
        session.get(
            f"{PORTAL_URL}/Usage/InitializeDownloadSettings",
            body=make_download_settings_json(),
        )
        session.post(f"{PORTAL_URL}/Usage/Download", body=HOME_HTML)
        session.get(f"{PORTAL_URL}/", body=HOME_HTML)
        session.post(f"{PORTAL_URL}/Home/Login", body=LOGIN_SUCCESS_DIRECT_DASHBOARD)
        session.get(
            f"{PORTAL_URL}/Usage/InitializeDownloadSettings",
            body=make_download_settings_json(),
        )
        session.post(f"{PORTAL_URL}/Usage/Download", body=csv_ok)

        client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        _, pts = await client.async_get_hourly_usage(meter, date(2026, 12, 15), date(2026, 12, 15))

        assert len(pts) == 1
        assert pts[0].usage == 5.5

    async def test_billing_and_widget_enrichment_and_404_resilience(self) -> None:
        session = FakeSession()
        session.get(f"{PORTAL_URL}/ManageAccounts", body=MANAGE_ACCOUNTS_HTML)
        session.post(f"{PORTAL_URL}/ManageAccounts/Transactions", body=TRANSACTIONS_JSON)
        session.get(f"{PORTAL_URL}/Dashboard", body=DASHBOARD_SINGLE_PROP_HTML)
        session.post(f"{PORTAL_URL}/Dashboard/WidgetOverlay", body=WIDGET_OVERLAY_JSON)

        client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        billing = await client.async_get_billing()
        since_bill = await client.async_get_widget_usage_since_bill()

        acct = billing["9990001-000123456"]
        assert acct.current_balance == 42.50
        assert acct.bill_due_date == date(2027, 1, 15)
        assert acct.last_bill_usage == 4000.0
        assert acct.last_bill_amount == 42.50
        assert acct.last_bill_end_date == date(2026, 12, 15)
        assert since_bill == 125.5

        session_404 = FakeSession()
        session_404.get(f"{PORTAL_URL}/ManageAccounts", status=404, body="Not Found")
        client_404 = MyMeterClient(session_404, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        assert await client_404.async_get_billing() == {}

    async def test_missing_non_csv_elements_log_warnings_and_return_none(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        session = FakeSession()
        # ManageAccounts returns 200 HTML whose markup changed (no AccountBalanceContainer)
        session.get(f"{PORTAL_URL}/ManageAccounts", body="<div>Redesigned Page</div>")
        # WidgetOverlay returns 200 HTML missing 'Usage Since Last Bill'
        session.get(f"{PORTAL_URL}/Dashboard", body=DASHBOARD_SINGLE_PROP_HTML)
        session.post(f"{PORTAL_URL}/Dashboard/WidgetOverlay", body="<div>No widgets</div>")

        client = MyMeterClient(session, PORTAL_URL, TEST_USER, TEST_PASSWORD, TEST_TZ)  # type: ignore[arg-type]
        with caplog.at_level(logging.WARNING):
            billing = await client.async_get_billing()
            since_bill = await client.async_get_widget_usage_since_bill()

        assert billing == {}
        assert since_bill is None
        messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
        assert any("AccountBalanceContainer" in msg for msg in messages)
        assert any("Usage Since Last Bill" in msg for msg in messages)
