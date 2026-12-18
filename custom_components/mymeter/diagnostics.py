"""Diagnostics support for the MyMeter integration."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import CONF_PORTAL_URL

if TYPE_CHECKING:
    from . import MyMeterConfigEntry

TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_PORTAL_URL,
    "account_id",
    "account_display_id",
    "address",
    "meter_number",
    "property_name",
    "label",
}


def _json_safe(obj: Any) -> Any:
    """Recursively convert date/datetime objects to ISO-8601 strings for JSON output."""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(item) for item in obj]
    return obj


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MyMeterConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a MyMeter config entry."""
    coordinator = entry.runtime_data
    meters_payload: dict[str, Any] = {}
    for key, meter_data in (coordinator.data or {}).items():
        meters_payload[key] = _json_safe(
            {
                "meter": asdict(meter_data.meter),
                "cumulative_usage": meter_data.cumulative_usage,
                "statistics": asdict(meter_data.statistics),
                "usage_since_last_bill": meter_data.usage_since_last_bill,
                "billing": asdict(meter_data.billing) if meter_data.billing else None,
                "latest_point_utc": meter_data.latest_point_utc,
                "points_count": meter_data.points_count,
            }
        )

    return async_redact_data(
        {
            "entry": {
                "title": entry.title,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            "coordinator": {
                "last_update_success": coordinator.last_update_success,
                "timezone": coordinator.tz_name,
                "water_cost": coordinator.water_cost,
                "meters_count": len(meters_payload),
            },
            "meters": meters_payload,
        },
        TO_REDACT,
    )
