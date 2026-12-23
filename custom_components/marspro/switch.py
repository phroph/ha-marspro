"""Switch platform for Mars Pro integration."""
import asyncio
import logging
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from .climate_config import CONFIG_VERIFY_DELAY, WRITABLE_TYPES
from .const import (
    DOMAIN,
    ACTUATORS_IHUB10,
    ACTUATORS_CB43,
    DEVICE_IHUB10,
    DEVICE_CB43,
    LIGHT_CHANNELS,
    PS4_OUTPUTS,
    SIGNAL_UPDATE_FMT,
)
from .actuators import async_set_config_field, async_set_outlet
from .schedule_config import LIGHT_CHANNEL_LABELS, apply_light_schedule, light_time_period

_LOGGER = logging.getLogger(__name__)

ACTUATOR_SWITCHES = {**ACTUATORS_IHUB10, **ACTUATORS_CB43}

async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Mars Pro switches."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities = []

    for dev in state["devices"]:
        ptype = dev["productType"]
        if ptype not in (DEVICE_IHUB10, DEVICE_CB43):
            continue  # skip non-controller devices (lights, etc.)
        actuators = ACTUATORS_IHUB10 if ptype == DEVICE_IHUB10 else ACTUATORS_CB43
        for act_name, (domain, label) in actuators.items():
            if domain == "switch":
                entities.append(MarsProSwitch(state, dev, act_name, label))
        # Switch général (outlet.masterOn) — « réveille » l'iHub après coupure
        entities.append(MarsProMasterSwitch(state, dev))

        # The four switched outlets some CB43 units carry (device.ps4). Each
        # channel is its own switch, written on its own keyPath — see the note
        # on PS4_OUTPUTS in const.py.
        if ptype == DEVICE_CB43:
            for channel in PS4_OUTPUTS:
                entities.append(MarsProPs4Switch(state, dev, channel))

        for channel in LIGHT_CHANNELS:
            entities.append(MarsProLightScheduleEnabledSwitch(state, dev, channel))

    async_add_entities(entities)


class MarsProSwitch(SwitchEntity):
    """Switch for Mars Pro outlet."""

    def __init__(self, state: dict, device_info: dict, actuator: str, label: str):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._actuator = actuator
        self._attr_unique_id = f"marspro_{self._serial}_{actuator}_switch"
        self._attr_name = f"{device_info['name']} {label}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def is_on(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        act = devsta.get(self._actuator, {})
        return bool(act.get("on", 0))

    @property
    def available(self):
        return self._serial in self._state["live_data"]

    async def async_turn_on(self, **kwargs):
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator],
            {"mOnOff": 1},
        )

    async def async_turn_off(self, **kwargs):
        # "Off" means the mOnOff key is *absent* on this platform: writing a 0
        # is not the same thing, so the field is dropped instead.
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator],
            {"mLevel": 0},
            drop=("mOnOff",),
        )


class MarsProMasterSwitch(SwitchEntity):
    """Switch général de l'iHub (outlet.masterOn).

    Après une coupure de courant, l'iHub redémarre avec masterOn=0 et ignore
    toutes les commandes d'actuateurs tant qu'on ne l'a pas « réveillé ».
    Ce switch expose le masterOn : turn_on le réveille, turn_off coupe tout.
    """

    _attr_icon = "mdi:power"

    def __init__(self, state: dict, device_info: dict):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._attr_unique_id = f"marspro_{self._serial}_master_switch"
        self._attr_name = f"{device_info['name']} Master"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def is_on(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        outlet = devsta.get("outlet", {})
        return bool(outlet.get("masterOn", 0))

    @property
    def available(self):
        return self._serial in self._state["live_data"]

    async def async_turn_on(self, **kwargs):
        """Réveille l'iHub (outlet 0 -> on)."""
        user_off = self._state.get("_master_off_by_user")
        if user_off:
            user_off.discard(self._serial)
        await async_set_outlet(self.hass, self._state, self._serial, self._model, True)

    async def async_turn_off(self, **kwargs):
        """Coupe l'iHub globalement (outlet 0 -> off)."""
        # Remembered so that the automatic wake-up after a power outage does not
        # override a deliberate shutdown made from Home Assistant (see wake.py),
        # and exposed as an attribute so the `placard` package can tell a real
        # outage from a shutdown the user asked for.
        self._state.setdefault("_master_off_by_user", set()).add(self._serial)
        await async_set_outlet(self.hass, self._state, self._serial, self._model, False)

    @property
    def extra_state_attributes(self):
        return {
            "off_by_user": self._serial in self._state.get("_master_off_by_user", set()),
        }


class MarsProPs4Switch(SwitchEntity):
    """One of the four switched outlets a CB43 may carry (`device.ps4`).

    These channels are **not** siblings of the other actuators: each one is
    written on its own keyPath (`["device", "ps4", "O1"]`). Writing the parent
    (`["device", "ps4"]`) replaces the whole block and would wipe the settings
    of the neighbouring channels, so the write always goes one level deeper.
    """

    def __init__(self, state: dict, device_info: dict, channel: str):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._channel = channel
        self._attr_unique_id = f"marspro_{self._serial}_ps4_{channel}_switch"
        self._attr_name = f"{device_info['name']} Outlet {channel}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def is_on(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        return bool(devsta.get("ps4", {}).get(self._channel, {}).get("on", 0))

    @property
    def available(self):
        return self._serial in self._state["live_data"]

    async def async_turn_on(self, **kwargs):
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", "ps4", self._channel],
            {"mOnOff": 1},
        )

    async def async_turn_off(self, **kwargs):
        # Unlike the other actuators, switching one of these off is an explicit
        # `mOnOff: 0` — not the absence of the key. Verified on real hardware.
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", "ps4", self._channel],
            {"mOnOff": 0},
        )


class MarsProLightScheduleEnabledSwitch(SwitchEntity):
    """Enable/disable switch for ``configFile.device.<channel>.timePeriod[0].enabled``."""

    _attr_icon = "mdi:calendar-clock"

    def __init__(self, state: dict, device_info: dict, channel: str) -> None:
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._channel = channel
        self._writable = device_info["productType"] in WRITABLE_TYPES
        label = LIGHT_CHANNEL_LABELS.get(channel, channel)
        self._attr_unique_id = f"marspro_{self._serial}_{channel}_schedule_enabled"
        self._attr_name = f"{device_info['name']} {label} Schedule Enabled"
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
    def is_on(self) -> bool | None:
        period = light_time_period(self._state, self._serial, self._channel)
        if period is None or "enabled" not in period:
            return None
        return bool(period["enabled"])

    @property
    def available(self) -> bool:
        return self.is_on is not None

    async def _async_set_enabled(self, enabled: bool) -> None:
        if not self._writable:
            raise HomeAssistantError(
                f"Writing device.{self._channel}.timePeriod.enabled is only "
                f"validated on {', '.join(WRITABLE_TYPES)} so far (read-only here)."
            )
        sent = await async_set_config_field(
            self.hass,
            self._state,
            self._serial,
            self._model,
            ["device", self._channel],
            transform=lambda cur: apply_light_schedule(cur, enabled=enabled),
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
        if self.is_on != enabled:
            _LOGGER.warning(
                "Mars Pro: %s did not apply %s.timePeriod[0].enabled=%s (device reports %s)",
                self._serial,
                self._channel,
                enabled,
                self.is_on,
            )
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        await self._async_set_enabled(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_set_enabled(False)
