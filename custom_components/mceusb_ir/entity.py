"""Shared entity helpers for the MCEUSB IR Receiver integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    DEVICE_IDENTIFIER,
    DEVICE_MANUFACTURER,
    DEVICE_MODEL,
    DEVICE_NAME,
    DOMAIN,
)


def build_device_info() -> DeviceInfo:
    """Return the DeviceInfo shared by all entities of the dongle."""
    return DeviceInfo(
        identifiers={(DOMAIN, DEVICE_IDENTIFIER)},
        name=DEVICE_NAME,
        manufacturer=DEVICE_MANUFACTURER,
        model=DEVICE_MODEL,
    )
