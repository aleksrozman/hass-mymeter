"""Config flow and options flow for the MyMeter integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .api import MyMeterClient, meter_selection_id, normalize_portal_url
from .const import (
    CONF_PORTAL_URL,
    CONF_SELECTED_METERS,
    CONF_TIMEZONE,
    CONF_UTILITY_NAME,
    CONF_WATER_COST,
    DEFAULT_WATER_COST,
    DOMAIN,
)
from .exceptions import (
    AuthChallengeRequired,
    CannotConnect,
    InvalidAuth,
    PasswordExpired,
)
from .models import MeterInfo

_LOGGER = logging.getLogger(__name__)


def _format_meter_option_label(meter: MeterInfo) -> str:
    """Build a friendly human-readable label for account/meter selection."""
    parts: list[str] = []
    if meter.property_name and meter.property_name != "Default":
        parts.append(meter.property_name)
    parts.append(f"{meter.service_type.title()} Meter #{meter.meter_number}")
    if meter.account_display_id:
        parts.append(f"(Acct …{meter.account_display_id})")
    return " — ".join(parts[:2]) + (f" {parts[2]}" if len(parts) > 2 else "")


async def _async_validate_credentials(
    hass: HomeAssistant,
    *,
    portal_url: str,
    username: str,
    password: str,
    tz_name: str,
    discover: bool = False,
) -> tuple[str, str, list[MeterInfo]]:
    """Validate URL, timezone, and MyMeter login credentials.

    Returns `(normalized_url, utility_name, discovered_meters)`.
    """
    normalized_url = normalize_portal_url(portal_url)
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as err:
        raise ValueError("invalid_timezone") from err

    session = async_create_clientsession(hass)
    client = MyMeterClient(
        session=session,
        portal_url=normalized_url,
        username=username,
        password=password,
        tz_name=tz_name,
    )
    # Skip LoginActions sync during validation to keep setup fast.
    await client.async_login(run_sync_actions=False)
    meters = await client.async_discover_meters() if discover else []

    host = urlparse(normalized_url).hostname or normalized_url
    utility_name = client.utility_name or host
    return normalized_url, utility_name, meters


class MyMeterOptionsFlowHandler(OptionsFlow):
    """Handle MyMeter options."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage MyMeter options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_cost = self.config_entry.options.get(CONF_WATER_COST, DEFAULT_WATER_COST)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_WATER_COST,
                        default=current_cost,
                    ): vol.All(vol.Coerce(float), vol.Range(min=0.0, min_included=True)),
                }
            ),
        )


class MyMeterConfigFlow(ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow for MyMeter."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        super().__init__()
        self._reauth_entry: ConfigEntry | None = None
        self._pending_data: dict[str, Any] = {}
        self._discovered_meters: list[MeterInfo] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> MyMeterOptionsFlowHandler:
        """Get the options flow handler."""
        return MyMeterOptionsFlowHandler()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial credentials and portal URL step."""
        errors: dict[str, str] = {}
        default_tz = self.hass.config.time_zone or "UTC"

        if user_input is not None:
            portal_url = user_input[CONF_PORTAL_URL]
            username = user_input[CONF_USERNAME].strip()
            password = user_input[CONF_PASSWORD]
            tz_name = user_input.get(CONF_TIMEZONE, default_tz).strip()

            try:
                normalized_url, utility_name, meters = await _async_validate_credentials(
                    self.hass,
                    portal_url=portal_url,
                    username=username,
                    password=password,
                    tz_name=tz_name,
                    discover=True,
                )
            except ValueError as err:
                if "timezone" in str(err).lower():
                    errors[CONF_TIMEZONE] = "invalid_timezone"
                else:
                    errors[CONF_PORTAL_URL] = "invalid_url"
            except PasswordExpired:
                errors["base"] = "password_expired"
            except AuthChallengeRequired:
                errors["base"] = "auth_challenge"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected exception validating MyMeter config")
                errors["base"] = "unknown"
            else:
                if not meters:
                    errors["base"] = "no_meters_found"
                else:
                    unique_id = f"{normalized_url}|{username.lower()}"
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()

                    self._pending_data = {
                        CONF_PORTAL_URL: normalized_url,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                        CONF_TIMEZONE: tz_name,
                        CONF_UTILITY_NAME: utility_name,
                    }
                    self._discovered_meters = meters
                    return await self.async_step_select_accounts()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_PORTAL_URL,
                    default=(user_input or {}).get(CONF_PORTAL_URL, ""),
                ): str,
                vol.Required(
                    CONF_USERNAME,
                    default=(user_input or {}).get(CONF_USERNAME, ""),
                ): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Required(
                    CONF_TIMEZONE,
                    default=(user_input or {}).get(CONF_TIMEZONE, default_tz),
                ): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "example_url": "https://mymeter.example-utility.gov",
            },
        )

    async def async_step_select_accounts(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose which discovered accounts/meters to add."""
        errors: dict[str, str] = {}
        options = [
            SelectOptionDict(
                value=meter_selection_id(meter),
                label=_format_meter_option_label(meter),
            )
            for meter in self._discovered_meters
        ]
        all_values = [opt["value"] for opt in options]

        if user_input is not None:
            selected = list(user_input.get(CONF_SELECTED_METERS) or [])
            if not selected:
                errors[CONF_SELECTED_METERS] = "no_meters_selected"
            else:
                utility_name = self._pending_data[CONF_UTILITY_NAME]
                username = self._pending_data[CONF_USERNAME]
                return self.async_create_entry(
                    title=f"{utility_name} ({username})",
                    data={
                        **self._pending_data,
                        CONF_SELECTED_METERS: selected,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SELECTED_METERS,
                    default=(user_input or {}).get(CONF_SELECTED_METERS, all_values),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="select_accounts",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "utility_name": self._pending_data.get(CONF_UTILITY_NAME, "MyMeter"),
            },
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Handle reauthentication when credentials expire or become invalid."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm updated credentials during reauthentication."""
        assert self._reauth_entry is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            portal_url = self._reauth_entry.data[CONF_PORTAL_URL]
            tz_name = self._reauth_entry.data.get(
                CONF_TIMEZONE, self.hass.config.time_zone or "UTC"
            )
            username = user_input[CONF_USERNAME].strip()
            password = user_input[CONF_PASSWORD]

            try:
                _, utility_name, _ = await _async_validate_credentials(
                    self.hass,
                    portal_url=portal_url,
                    username=username,
                    password=password,
                    tz_name=tz_name,
                    discover=False,
                )
            except PasswordExpired:
                errors["base"] = "password_expired"
            except AuthChallengeRequired:
                errors["base"] = "auth_challenge"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected exception during MyMeter reauth")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    self._reauth_entry,
                    data_updates={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                        CONF_UTILITY_NAME: utility_name,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME,
                    default=self._reauth_entry.data.get(CONF_USERNAME, ""),
                ): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
        utility_label = (
            self._reauth_entry.data.get(CONF_UTILITY_NAME)
            or self._reauth_entry.data[CONF_PORTAL_URL]
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "portal_url": utility_label,
            },
        )
