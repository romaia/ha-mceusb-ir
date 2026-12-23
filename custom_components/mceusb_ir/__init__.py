"""MCEUSB IR Receiver integration for Home Assistant."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import CONF_IDLE_GAP_MS, CONF_MIN_TIMINGS, DEFAULT_IDLE_GAP_MS, DEFAULT_MIN_TIMINGS
from .hub import MCEUSBHub

PLATFORMS: list[Platform] = [Platform.EVENT, Platform.INFRARED]


@dataclass
class MceusbIrRuntimeData:
    """Runtime data stored on the config entry."""

    hub: MCEUSBHub


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the IR receiver from a config entry."""
    hub = MCEUSBHub(
        min_timings=int(entry.options.get(CONF_MIN_TIMINGS, DEFAULT_MIN_TIMINGS)),
        idle_gap_ms=int(entry.options.get(CONF_IDLE_GAP_MS, DEFAULT_IDLE_GAP_MS)),
        call_soon=hass.loop.call_soon_threadsafe,
    )
    entry.runtime_data = MceusbIrRuntimeData(hub=hub)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    hub.start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the integration, stopping the USB reader thread first."""
    await hass.async_add_executor_job(entry.runtime_data.hub.stop)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
