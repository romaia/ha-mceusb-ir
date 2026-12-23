"""Generic 'IR signal' event entity for the MCEUSB IR Receiver integration."""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import build_device_info
from .hub import MCEUSBHub, ReceivedFrame, event_attributes

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the generic IR signal event entity."""
    hub: MCEUSBHub = entry.runtime_data.hub
    async_add_entities([MceusbIrSignalEvent(entry, hub)])


class MceusbIrSignalEvent(EventEntity):
    """Fires a 'signal' event for every received IR frame.

    The native infrared receiver entity only updates when an infrared consumer
    integration subscribes to it.  This event entity makes received frames
    directly usable in automations (attributes: timings, edges, duration_ms).
    """

    _attr_has_entity_name = True
    _attr_name = "IR signal"
    _attr_event_types = ["signal"]
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, hub: MCEUSBHub) -> None:
        self._hub = hub
        self._attr_unique_id = f"{entry.entry_id}_ir_signal"
        self._attr_device_info = build_device_info()
        self._attr_available = False

    async def async_added_to_hass(self) -> None:
        """Register with the reader hub once the entity is added."""
        await super().async_added_to_hass()
        self._attr_available = self._hub.available
        self.async_on_remove(self._hub.add_frame_listener(self._handle_frame))
        self.async_on_remove(
            self._hub.add_availability_listener(self._handle_availability)
        )

    @callback
    def _handle_frame(self, frame: ReceivedFrame) -> None:
        """Fire a 'signal' event with the received frame attributes."""
        self._trigger_event("signal", event_attributes(frame))
        self.async_write_ha_state()

    @callback
    def _handle_availability(self, available: bool) -> None:
        self._attr_available = available
        self.async_write_ha_state()
