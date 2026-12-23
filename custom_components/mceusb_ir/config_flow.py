"""Config and options flow for the MCEUSB IR Receiver integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers.service_info.usb import UsbServiceInfo

from .const import (
    CONF_DEVICE,
    CONF_IDLE_GAP_MS,
    CONF_MIN_TIMINGS,
    DEFAULT_IDLE_GAP_MS,
    DEFAULT_MIN_TIMINGS,
    DEVICE_NAME,
    DOMAIN,
    TITLE,
    UNIQUE_ID,
)


class MceusbIrConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle discovery (USB) and manual setup of the IR receiver."""

    VERSION = 1

    def __init__(self) -> None:
        self._device_path: str | None = None

    async def async_step_usb(self, discovery_info: UsbServiceInfo) -> ConfigFlowResult:
        """Handle USB discovery (manifest matcher 0471:060D)."""
        self._device_path = discovery_info.device
        return await self._async_confirm_new()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual setup from the 'Add integration' dialog."""
        return await self._async_confirm_new()

    async def _async_confirm_new(self) -> ConfigFlowResult:
        await self.async_set_unique_id(UNIQUE_ID)
        self._abort_if_unique_id_configured()
        self.context["title_placeholders"] = {"name": TITLE}
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user to confirm adding the receiver."""
        if user_input is not None:
            return self.async_create_entry(
                title=TITLE,
                data={CONF_DEVICE: self._device_path or ""},
            )
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={"name": DEVICE_NAME},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "MceusbIrOptionsFlow":
        return MceusbIrOptionsFlow()


class MceusbIrOptionsFlow(config_entries.OptionsFlow):
    """Options for frame filtering / boundary detection."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_MIN_TIMINGS: int(user_input[CONF_MIN_TIMINGS]),
                    CONF_IDLE_GAP_MS: int(user_input[CONF_IDLE_GAP_MS]),
                }
            )

        current = self.config_entry.options
        data_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_MIN_TIMINGS,
                    default=int(current.get(CONF_MIN_TIMINGS, DEFAULT_MIN_TIMINGS)),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
                vol.Optional(
                    CONF_IDLE_GAP_MS,
                    default=int(current.get(CONF_IDLE_GAP_MS, DEFAULT_IDLE_GAP_MS)),
                ): vol.All(vol.Coerce(int), vol.Range(min=50, max=1000)),
            }
        )
        return self.async_show_form(step_id="init", data_schema=data_schema)
