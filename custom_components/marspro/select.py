"""Select platform: light operating mode (manual / timer_dimming / timer_ppfd)."""
from __future__ import annotations

import asyncio
import logging
from typing import ClassVar

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .actuators import async_set_config_field
from .climate_config import CONFIG_VERIFY_DELAY, WRITABLE_TYPES
from .const import DEVICE_CB43, DEVICE_IHUB10, DOMAIN, LIGHT_CHANNELS, SIGNAL_UPDATE_FMT
from .schedule_config import (
    LIGHT_CHANNEL_LABELS,
    LIGHT_MODES,
    apply_light_mode,
    light_config,
    light_mode,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Mars Pro light mode select entities."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities = [
        MarsProLightModeSelect(state, dev, channel)
        for dev in state["devices"]
        if dev["productType"] in (DEVICE_IHUB10, DEVICE_CB43)
        for channel in LIGHT_CHANNELS
    ]
    async_add_entities(entities)


class MarsProLightModeSelect(SelectEntity):
    """Operating mode of a controller light channel (``device.light*.modeType``)."""

    _attr_icon = "mdi:lightbulb-auto"
    _attr_options: ClassVar[list[str]] = list(LIGHT_MODES)
    _attr_translation_key = "light_mode"

    def __init__(self, state: dict, device_info: dict, channel: str) -> None:
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._channel = channel
        self._writable = device_info["productType"] in WRITABLE_TYPES
        label = LIGHT_CHANNEL_LABELS.get(channel, channel)
        self._attr_unique_id = f"marspro_{self._serial}_{channel}_mode"
        self._attr_name = f"{device_info['name']} {label} Mode"
        self._attr_entity_category = (
            EntityCategory.CONFIG if self._writable else EntityCategory.DIAGNOSTIC
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_UPDATE_FMT.format(serial=self._serial),
                self.async_write_ha_state,
            )
        )

    @property
    def current_option(self) -> str | None:
        return light_mode(self._state, self._serial, self._channel)

    @property
    def available(self) -> bool:
        return light_config(self._state, self._serial, self._channel) is not None

    async def async_select_option(self, option: str) -> None:
        if not self._writable:
            raise HomeAssistantError(
                f"Changing device.{self._channel}.modeType is only validated on "
                f"{', '.join(WRITABLE_TYPES)} so far (read-only here)."
            )
        sent = await async_set_config_field(
            self.hass,
            self._state,
            self._serial,
            self._model,
            ["device", self._channel],
            transform=lambda cur: apply_light_mode(cur, option),
            strict=True,
        )
        if not sent:
            raise HomeAssistantError(
                f"{self._serial} did not answer the configuration read; "
                f"{self._channel} mode was not changed."
            )
        await asyncio.sleep(CONFIG_VERIFY_DELAY)
        mqtt = self._state.get("mqtt")
        if mqtt is not None:
            await mqtt.request(
                self._serial, self._model, "getConfigFile", {"pid": self._serial}, timeout=6.0
            )
            await mqtt.request(
                self._serial, self._model, "getDevSta", {"pid": self._serial}, timeout=6.0
            )
        applied = self.current_option
        if applied != option:
            _LOGGER.warning(
                "Mars Pro: %s did not apply %s mode=%s (device reports %s)",
                self._serial,
                self._channel,
                option,
                applied,
            )
        self.async_write_ha_state()
