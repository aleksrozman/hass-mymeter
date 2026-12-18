"""Tests for the MyMeter config flow, account selection, reauth, and options flow."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import PORTAL_URL, TEST_PASSWORD, TEST_TZ, TEST_USER, ensure_ha_stubs

ensure_ha_stubs()

from homeassistant.config_entries import AbortFlow, ConfigEntry  # noqa: E402
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402

from custom_components.mymeter.api import meter_selection_id  # noqa: E402
from custom_components.mymeter.config_flow import (  # noqa: E402
    MyMeterConfigFlow,
    MyMeterOptionsFlowHandler,
)
from custom_components.mymeter.const import (  # noqa: E402
    CONF_PORTAL_URL,
    CONF_SELECTED_METERS,
    CONF_TIMEZONE,
    CONF_UTILITY_NAME,
    CONF_WATER_COST,
)
from custom_components.mymeter.exceptions import (  # noqa: E402
    AuthChallengeRequired,
    CannotConnect,
    InvalidAuth,
    PasswordExpired,
)
from custom_components.mymeter.models import MeasurementUnit, MeterInfo, ServiceType  # noqa: E402


def _sample_meters() -> list[MeterInfo]:
    return [
        MeterInfo(
            meter_id="50001",
            meter_number="10020030",
            label="Meter #10020030",
            property_id="1001",
            property_name="Maple Residence",
            service_type=ServiceType.WATER,
            service_type_value="2",
            unit=MeasurementUnit.GALLONS,
            account_id="9990001-000123456",
            account_display_id="3456",
        ),
        MeterInfo(
            meter_id="50002",
            meter_number="20030040",
            label="Meter #20030040",
            property_id="1002",
            property_name="Oak Cottage",
            service_type=ServiceType.WATER,
            service_type_value="2",
            unit=MeasurementUnit.GALLONS,
            account_id="9990002-000654321",
            account_display_id="4321",
        ),
    ]


class TestConfigFlow:
    """Tests for user setup, account selection, validation errors, duplicate detection, and reauth."""

    async def test_two_step_user_and_account_selection_uses_friendly_utility_name(self) -> None:
        flow = MyMeterConfigFlow()
        flow.hass = HomeAssistant(time_zone=TEST_TZ)
        meters = _sample_meters()

        with patch(
            "custom_components.mymeter.config_flow._async_validate_credentials",
            new=AsyncMock(return_value=(PORTAL_URL, "Example Public Works", meters)),
        ):
            step1 = await flow.async_step_user(
                {
                    CONF_PORTAL_URL: f"{PORTAL_URL}/",
                    CONF_USERNAME: TEST_USER,
                    CONF_PASSWORD: TEST_PASSWORD,
                    CONF_TIMEZONE: TEST_TZ,
                }
            )

        assert step1["type"] == "form"
        assert step1["step_id"] == "select_accounts"
        assert step1["description_placeholders"]["utility_name"] == "Example Public Works"

        # Empty selection should show a validation error
        empty_res = await flow.async_step_select_accounts({CONF_SELECTED_METERS: []})
        assert empty_res["type"] == "form"
        assert empty_res["errors"][CONF_SELECTED_METERS] == "no_meters_selected"

        # Select only the first meter/account
        chosen_id = meter_selection_id(meters[0])
        created = await flow.async_step_select_accounts({CONF_SELECTED_METERS: [chosen_id]})
        assert created["type"] == "create_entry"
        assert created["title"] == f"Example Public Works ({TEST_USER})"
        assert created["data"][CONF_PORTAL_URL] == PORTAL_URL
        assert created["data"][CONF_UTILITY_NAME] == "Example Public Works"
        assert created["data"][CONF_SELECTED_METERS] == [chosen_id]

    async def test_user_flow_shows_error_when_no_meters_found(self) -> None:
        flow = MyMeterConfigFlow()
        flow.hass = HomeAssistant(time_zone=TEST_TZ)

        with patch(
            "custom_components.mymeter.config_flow._async_validate_credentials",
            new=AsyncMock(return_value=(PORTAL_URL, "Example Public Works", [])),
        ):
            result = await flow.async_step_user(
                {
                    CONF_PORTAL_URL: PORTAL_URL,
                    CONF_USERNAME: TEST_USER,
                    CONF_PASSWORD: TEST_PASSWORD,
                    CONF_TIMEZONE: TEST_TZ,
                }
            )

        assert result["type"] == "form"
        assert result["errors"]["base"] == "no_meters_found"

    async def test_user_flow_rejects_http_url_and_bad_timezone(self) -> None:
        flow = MyMeterConfigFlow()
        flow.hass = HomeAssistant(time_zone=TEST_TZ)

        res_url = await flow.async_step_user(
            {
                CONF_PORTAL_URL: "http://insecure.example.gov",
                CONF_USERNAME: TEST_USER,
                CONF_PASSWORD: TEST_PASSWORD,
                CONF_TIMEZONE: TEST_TZ,
            }
        )
        assert res_url["type"] == "form"
        assert res_url["errors"][CONF_PORTAL_URL] == "invalid_url"

        res_tz = await flow.async_step_user(
            {
                CONF_PORTAL_URL: PORTAL_URL,
                CONF_USERNAME: TEST_USER,
                CONF_PASSWORD: TEST_PASSWORD,
                CONF_TIMEZONE: "Not/A_Real_Zone",
            }
        )
        assert res_tz["type"] == "form"
        assert res_tz["errors"][CONF_TIMEZONE] == "invalid_timezone"

    @pytest.mark.parametrize(
        ("exc", "expected_error"),
        [
            (InvalidAuth("bad"), "invalid_auth"),
            (PasswordExpired("exp"), "password_expired"),
            (AuthChallengeRequired("mfa"), "auth_challenge"),
            (CannotConnect("down"), "cannot_connect"),
        ],
    )
    async def test_user_flow_maps_client_errors(self, exc: Exception, expected_error: str) -> None:
        flow = MyMeterConfigFlow()
        flow.hass = HomeAssistant(time_zone=TEST_TZ)

        with patch(
            "custom_components.mymeter.config_flow.MyMeterClient.async_login",
            new=AsyncMock(side_effect=exc),
        ):
            result = await flow.async_step_user(
                {
                    CONF_PORTAL_URL: PORTAL_URL,
                    CONF_USERNAME: TEST_USER,
                    CONF_PASSWORD: TEST_PASSWORD,
                    CONF_TIMEZONE: TEST_TZ,
                }
            )

        assert result["type"] == "form"
        assert result["errors"]["base"] == expected_error

    async def test_user_flow_aborts_on_duplicate(self) -> None:
        flow = MyMeterConfigFlow()
        flow.hass = HomeAssistant(time_zone=TEST_TZ)
        flow._existing_unique_ids = {f"{PORTAL_URL}|{TEST_USER.lower()}"}

        with (
            patch(
                "custom_components.mymeter.config_flow._async_validate_credentials",
                new=AsyncMock(return_value=(PORTAL_URL, "Example Public Works", _sample_meters())),
            ),
            pytest.raises(AbortFlow, match="already_configured"),
        ):
            await flow.async_step_user(
                {
                    CONF_PORTAL_URL: PORTAL_URL,
                    CONF_USERNAME: TEST_USER,
                    CONF_PASSWORD: TEST_PASSWORD,
                    CONF_TIMEZONE: TEST_TZ,
                }
            )

    async def test_reauth_flow_updates_credentials(self) -> None:
        entry = ConfigEntry(
            entry_id="entry_1",
            data={
                CONF_PORTAL_URL: PORTAL_URL,
                CONF_USERNAME: TEST_USER,
                CONF_PASSWORD: "old-password",
                CONF_TIMEZONE: TEST_TZ,
                CONF_UTILITY_NAME: "Example Public Works",
            },
        )
        hass = HomeAssistant(time_zone=TEST_TZ)
        hass.config_entries.async_get_entry = lambda eid: entry if eid == "entry_1" else None

        flow = MyMeterConfigFlow()
        flow.hass = hass
        flow.context = {"entry_id": "entry_1"}

        form = await flow.async_step_reauth(entry.data)
        assert form["type"] == "form"
        assert form["step_id"] == "reauth_confirm"
        assert form["description_placeholders"]["portal_url"] == "Example Public Works"

        with patch(
            "custom_components.mymeter.config_flow._async_validate_credentials",
            new=AsyncMock(return_value=(PORTAL_URL, "Example Public Works", [])),
        ):
            result = await flow.async_step_reauth_confirm(
                {CONF_USERNAME: TEST_USER, CONF_PASSWORD: "new-password"}
            )

        assert result["type"] == "abort"
        assert result["reason"] == "reauth_successful"
        assert entry.data[CONF_PASSWORD] == "new-password"

    async def test_options_flow_updates_water_cost(self) -> None:
        entry = ConfigEntry(options={})
        handler = MyMeterOptionsFlowHandler()
        handler.config_entry = entry

        form = await handler.async_step_init()
        assert form["type"] == "form"

        created = await handler.async_step_init({CONF_WATER_COST: 8.25})
        assert created["type"] == "create_entry"
        assert created["data"] == {CONF_WATER_COST: 8.25}
