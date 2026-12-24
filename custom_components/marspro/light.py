"""Light platform for Mars Pro integration."""
import logging
from homeassistant.components.light import LightEntity, ColorMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from .const import (
    DOMAIN,
    ACTUATORS_IHUB10,
    ACTUATORS_CB43,
    DEVICE_IHUB10,
    DEVICE_CB43,
    SIGNAL_UPDATE_FMT,
)
from .actuators import async_set_config_field
from .schedule_config import (
    LIGHT_MODE_MANUAL,
    format_seconds_hhmm,
    light_mode,
    light_time_period,
)

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Mars Pro lights."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities = []

    for dev in state["devices"]:
        ptype = dev["productType"]
        if ptype not in (DEVICE_IHUB10, DEVICE_CB43):
            continue
        actuators = ACTUATORS_IHUB10 if ptype == DEVICE_IHUB10 else ACTUATORS_CB43
        for act_name, (domain, label) in actuators.items():
            if domain == "light":
                entities.append(MarsProLight(state, dev, act_name, label))

    async_add_entities(entities)


class MarsProLight(LightEntity):
    """Dimmable light (RJ12 / 0-10V)."""

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    def __init__(self, state: dict, device_info: dict, actuator: str, label: str):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._ptype = device_info["productType"]
        self._actuator = actuator
        self._attr_unique_id = f"marspro_{self._serial}_{actuator}_light"
        self._attr_name = f"{device_info['name']} {label}"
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
    def extra_state_attributes(self):
        attrs = {}
        mode = light_mode(self._state, self._serial, self._actuator)
        if mode is not None:
            attrs["mode"] = mode
        period = light_time_period(self._state, self._serial, self._actuator)
        if period is not None:
            attrs["schedule_enabled"] = bool(period.get("enabled", 0))
            if start := format_seconds_hhmm(period.get("startTime")):
                attrs["schedule_start"] = start
            if end := format_seconds_hhmm(period.get("endTime")):
                attrs["schedule_end"] = end
            if isinstance(period.get("brightness"), (int, float)):
                attrs["schedule_brightness"] = int(period["brightness"])
            if isinstance(period.get("weekmask"), int):
                attrs["schedule_weekmask"] = period["weekmask"]
        return attrs

    @property
    def is_on(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        act = devsta.get(self._actuator, {})
        return bool(act.get("on", 0))

    @property
    def brightness(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        act = devsta.get(self._actuator, {})
        level = act.get("level", 0)
        return int(level * 255 / 100)  # 0-100 → 0-255

    @property
    def available(self):
        return self._serial in self._state["live_data"]

    async def async_turn_on(self, **kwargs):
        brightness = kwargs.get("brightness", 255)
        min_level = 10 if self._ptype == DEVICE_CB43 else 5
        new_level = int(brightness * 100 / 255)
        new_level = max(min_level, min(100, round(new_level / 5) * 5))

        # Hysteresis: skip only when already on in manual mode and change < 5%
        last_level = getattr(self, "_last_sent_level", None)
        current_mode = light_mode(self._state, self._serial, self._actuator)
        if (
            self.is_on
            and current_mode in (None, LIGHT_MODE_MANUAL)
            and last_level is not None
            and abs(new_level - last_level) < 5
        ):
            return

        # Cancel pending debounce, re-arm for 500ms
        if hasattr(self, "_debounce") and self._debounce:
            self._debounce.cancel()

        async def _do_send():
            self._last_sent_level = new_level
            # Manual control drops modeType so Timer/PPFD schedules do not
            # leave conflicting state or override manual power/dimming.
            await async_set_config_field(
                self.hass, self._state, self._serial, self._model,
                ["device", self._actuator],
                {"mOnOff": 1, "mLevel": new_level},
                drop=("modeType",),
            )

        self._debounce = self.hass.loop.call_later(0.5,
            lambda: self.hass.async_create_task(_do_send()))

    async def async_turn_off(self, **kwargs):
        if hasattr(self, "_debounce") and self._debounce:
            self._debounce.cancel()
        self._last_sent_level = None
        # Off is expressed by the *absence* of mOnOff on this platform, and
        # dropping modeType ensures turning off from Timer mode switches to
        # Manual off rather than being ignored by the active schedule.
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator],
            {"mLevel": 0},
            drop=("mOnOff", "modeType"),
        )
