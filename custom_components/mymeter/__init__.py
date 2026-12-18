"""The MyMeter integration.

Top-level Home Assistant imports are deferred under `TYPE_CHECKING` / function
scope so the pure-Python `api`, `models`, `exceptions`, and `statistics`
submodules can be imported and tested locally without Home Assistant installed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .coordinator import MyMeterCoordinator

    type MyMeterConfigEntry = ConfigEntry[MyMeterCoordinator]


async def _async_update_listener(hass: HomeAssistant, entry: MyMeterConfigEntry) -> None:
    """Reload the config entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: MyMeterConfigEntry) -> bool:
    """Set up MyMeter from a config entry."""
    from homeassistant.const import Platform

    from .coordinator import MyMeterCoordinator

    coordinator = MyMeterCoordinator(hass, entry=entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MyMeterConfigEntry) -> bool:
    """Unload a MyMeter config entry."""
    from homeassistant.const import Platform

    return await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
