"""Time platform: light schedule start/end and climate day/night window."""
from __future__ import annotations

import asyncio
import logging
from datetime import time as dt_time

from homeassistant.components.time import TimeEntity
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
    apply_day_time,
    apply_light_schedule,
    day_time_config,
    light_time_period,
    seconds_to_time,
    time_to_seconds,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Mars Pro schedule and day/night time entities."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities: list[TimeEntity] = []
    for dev in state["devices"]:
        if dev["productType"] not in (DEVICE_IHUB10, DEVICE_CB43):
            continue
        for channel in LIGHT_CHANNELS:
            entities.append(MarsProLightScheduleTime(state, dev, channel, "startTime"))
            entities.append(MarsProLightScheduleTime(state, dev, channel, "endTime"))
        entities.append(MarsProDayTime(state, dev, "startTime"))
        entities.append(MarsProDayTime(state, dev, "endTime"))
    async_add_entities(entities)


class MarsProLightScheduleTime(TimeEntity):
    """Start or end time of ``configFile.device.<channel>.timePeriod[0]``."""

    def __init__(self, state: dict, device_info: dict, channel: str, field: str) -> None:
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._channel = channel
        self._field = field
        self._writable = device_info["productType"] in WRITABLE_TYPES
        is_start = field == "startTime"
        slug = "start" if is_start else "end"
        label = LIGHT_CHANNEL_LABELS.get(channel, channel)
        self._attr_unique_id = f"marspro_{self._serial}_{channel}_schedule_{slug}"
        self._attr_name = f"{device_info['name']} {label} Schedule {'Start' if is_start else 'End'}"
        self._attr_icon = "mdi:weather-sunset-up" if is_start else "mdi:weather-sunset-down"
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
    def native_value(self) -> dt_time | None:
        period = light_time_period(self._state, self._serial, self._channel)
        if period is None:
            return None
        return seconds_to_time(period.get(self._field))

    @property
    def available(self) -> bool:
        return self.native_value is not None

    async def async_set_value(self, value: dt_time) -> None:
        if not self._writable:
            raise HomeAssistantError(
                f"Writing device.{self._channel}.timePeriod.{self._field} is only "
                f"validated on {', '.join(WRITABLE_TYPES)} so far (read-only here)."
            )
        seconds = time_to_seconds(value)
        kw = {"start_time": seconds} if self._field == "startTime" else {"end_time": seconds}
        sent = await async_set_config_field(
            self.hass,
            self._state,
            self._serial,
            self._model,
            ["device", self._channel],
            transform=lambda cur: apply_light_schedule(cur, **kw),
            strict=True,
        )
        if not sent:
            raise HomeAssistantError(
                f"{self._serial} did not answer the configuration read; "
                f"{self._channel} schedule was not changed."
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
        expected = seconds_to_time(seconds)
        if self.native_value != expected:
            _LOGGER.warning(
                "Mars Pro: %s did not apply %s.timePeriod[0].%s=%s (device reports %s)",
                self._serial,
                self._channel,
                self._field,
                expected,
                self.native_value,
            )
        self.async_write_ha_state()


class MarsProDayTime(TimeEntity):
    """Start or end time of ``configFile.target.dayTime`` (day/night climate window)."""

    def __init__(self, state: dict, device_info: dict, field: str) -> None:
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._field = field
        self._writable = device_info["productType"] in WRITABLE_TYPES
        is_start = field == "startTime"
        slug = "start" if is_start else "end"
        self._attr_unique_id = f"marspro_{self._serial}_target_daytime_{slug}"
        self._attr_name = f"{device_info['name']} Climate Day {'Start' if is_start else 'End'}"
        self._attr_icon = "mdi:weather-sunny" if is_start else "mdi:weather-night"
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
    def native_value(self) -> dt_time | None:
        window = day_time_config(self._state, self._serial)
        if window is None:
            return None
        return seconds_to_time(window.get(self._field))

    @property
    def available(self) -> bool:
        return self.native_value is not None

    async def async_set_value(self, value: dt_time) -> None:
        if not self._writable:
            raise HomeAssistantError(
                f"Writing target.dayTime.{self._field} is only validated on "
                f"{', '.join(WRITABLE_TYPES)} so far (read-only here)."
            )
        seconds = time_to_seconds(value)
        kw = {"start_time": seconds} if self._field == "startTime" else {"end_time": seconds}
        sent = await async_set_config_field(
            self.hass,
            self._state,
            self._serial,
            self._model,
            ["target", "dayTime"],
            transform=lambda cur: apply_day_time(cur, **kw),
            strict=True,
        )
        if not sent:
            raise HomeAssistantError(
                f"{self._serial} did not answer the configuration read; "
                f"target.dayTime was not changed."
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
        expected = seconds_to_time(seconds)
        if self.native_value != expected:
            _LOGGER.warning(
                "Mars Pro: %s did not apply target.dayTime.%s=%s (device reports %s)",
                self._serial,
                self._field,
                expected,
                self.native_value,
            )
        self.async_write_ha_state()
