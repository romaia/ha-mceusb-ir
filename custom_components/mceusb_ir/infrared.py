"""Native infrared receiver entity for the MCEUSB IR Receiver integration."""

from __future__ import annotations

from homeassistant.components.infrared import (
    InfraredReceivedSignal,
    InfraredReceiverEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import build_device_info
from .hub import MCEUSBHub, ReceivedFrame

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the infrared receiver entity."""
    hub: MCEUSBHub = entry.runtime_data.hub
    async_add_entities([MceusbInfraredReceiverEntity(entry, hub)])


class MceusbInfraredReceiverEntity(InfraredReceiverEntity):
    """Home Assistant infrared receiver backed by the SRM5100 USB dongle."""

    _attr_has_entity_name = True
    _attr_name = "Infrared receiver"
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, hub: MCEUSBHub) -> None:
        self._hub = hub
        self._attr_unique_id = f"{entry.entry_id}_infrared_receiver"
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
        """Forward one received frame to Home Assistant's infrared domain."""
        self._handle_received_signal(InfraredReceivedSignal(timings=frame.timings))

    @callback
    def _handle_availability(self, available: bool) -> None:
        self._attr_available = available
        self.async_write_ha_state()
