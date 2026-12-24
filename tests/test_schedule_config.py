"""Unit tests for CB43 light schedule/mode config helpers and RMW writes."""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import sys
import types
from datetime import time as dt_time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "marspro"


def _load_pkg_module(name: str):
    """Load a pure-Python submodule of custom_components.marspro without HA installed."""
    pkg_name = "marspro_testpkg"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(PKG_DIR)]
        sys.modules[pkg_name] = pkg
    full = f"{pkg_name}.{name}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, PKG_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full] = mod
    spec.loader.exec_module(mod)
    return mod


const = _load_pkg_module("const")
climate_config = _load_pkg_module("climate_config")
actuators = _load_pkg_module("actuators")
sc = _load_pkg_module("schedule_config")


SAMPLE_LIGHT = {
    "mLevel": 10,
    "mOnOff": 1,
    "ppfdMaxBrightness": 100,
    "ppfdMinBrightness": 10,
    "ppfdPeriod": [
        {"brightness": 20, "enabled": 1, "endTime": 72000, "startTime": 28800, "weekmask": 127}
    ],
    "timePeriod": [
        {
            "brightness": 10,
            "enabled": 1,
            "endTime": 72000,
            "startTime": 28800,
            "weekmask": 127,
            "fadeTime": 900,
        },
        {"brightness": 50, "enabled": 0, "endTime": 79200, "startTime": 72000, "weekmask": 127},
    ],
}


def _state_with_config(cfg: dict, serial: str = "B8F86263C030") -> dict:
    return {
        "live_data": {
            serial: {
                "getConfigFile": {
                    "code": 200,
                    "data": {"configFile": cfg},
                }
            }
        }
    }


def test_seconds_to_time_and_roundtrip():
    assert sc.seconds_to_time(28800) == dt_time(8, 0, 0)
    assert sc.seconds_to_time(72000) == dt_time(20, 0, 0)
    assert sc.seconds_to_time(0) == dt_time(0, 0, 0)
    assert sc.seconds_to_time(86340) == dt_time(23, 59, 0)
    assert sc.seconds_to_time(86400) == dt_time(23, 59, 59)
    assert sc.seconds_to_time(None) is None
    assert sc.seconds_to_time(True) is None
    assert sc.seconds_to_time(-1) is None
    assert sc.seconds_to_time(90000) is None


def test_time_to_seconds_minute_alignment_and_clamp():
    assert sc.time_to_seconds(dt_time(7, 14, 37)) == 7 * 3600 + 15 * 60
    assert sc.time_to_seconds(dt_time(16, 24, 10)) == 16 * 3600 + 24 * 60
    assert sc.time_to_seconds("08:00") == 28800
    assert sc.time_to_seconds("20:00:00") == 72000
    # 23:59:59 rounds up to 86400, clamped to 86340 (23:59)
    assert sc.time_to_seconds(dt_time(23, 59, 59)) == 86340
    with pytest.raises(ValueError):
        sc.time_to_seconds("bad")


def test_light_mode_decoding():
    serial = "B8F86263C030"
    # Omitted modeType == manual
    state = _state_with_config({"device": {"light": {"mLevel": 10, "mOnOff": 1}}})
    assert sc.light_mode(state, serial, "light") == "manual"
    assert sc.light_mode(state, serial, "light2") is None

    # 1 == timer_dimming, 12 == timer_ppfd
    state = _state_with_config({"device": {"light": {"modeType": 1}, "light2": {"modeType": 12}}})
    assert sc.light_mode(state, serial, "light") == "timer_dimming"
    assert sc.light_mode(state, serial, "light2") == "timer_ppfd"

    # Unknown modeType returns None instead of lying
    state = _state_with_config({"device": {"light": {"modeType": 99}}})
    assert sc.light_mode(state, serial, "light") is None


def test_apply_light_mode_drop_field_semantics():
    # Manual -> timer_dimming sets modeType=1 and drops mOnOff
    original = dict(SAMPLE_LIGHT)
    updated = sc.apply_light_mode(original, "timer_dimming")
    assert updated["modeType"] == 1
    assert "mOnOff" not in updated
    assert updated["mLevel"] == 10
    assert updated["ppfdPeriod"] == SAMPLE_LIGHT["ppfdPeriod"]
    # Input not mutated
    assert original["mOnOff"] == 1
    assert "modeType" not in original

    # timer_dimming -> manual drops modeType completely (never writes 0)
    back = sc.apply_light_mode(updated, "manual")
    assert "modeType" not in back
    assert back["mLevel"] == 10

    with pytest.raises(ValueError):
        sc.apply_light_mode(original, "cycle")


def test_apply_light_schedule_preserves_siblings_and_extra_periods():
    updated = sc.apply_light_schedule(
        SAMPLE_LIGHT,
        mode="timer_dimming",
        start_time=26100,  # 07:15
        end_time=59100,    # 16:25
        brightness=15,
        enabled=True,
    )
    assert updated["modeType"] == 1
    assert "mOnOff" not in updated
    assert updated["ppfdMaxBrightness"] == 100
    assert len(updated["timePeriod"]) == 2
    assert updated["timePeriod"][0] == {
        "brightness": 15,
        "enabled": 1,
        "startTime": 26100,
        "endTime": 59100,
        "weekmask": 127,
        "fadeTime": 900,
    }
    # Second period untouched
    assert updated["timePeriod"][1] == SAMPLE_LIGHT["timePeriod"][1]


def test_apply_light_schedule_missing_period_and_bounds():
    light2 = {"mLevel": 10}
    with pytest.raises(ValueError):
        sc.apply_light_schedule(light2, start_time=28800)

    created = sc.apply_light_schedule(
        light2,
        mode="timer_dimming",
        start_time=25200,
        end_time=61200,
        brightness=10,
        create_if_missing=True,
    )
    assert created["modeType"] == 1
    assert created["timePeriod"] == [
        {"enabled": 1, "startTime": 25200, "endTime": 61200, "weekmask": 127, "brightness": 10}
    ]

    with pytest.raises(ValueError):
        sc.apply_light_schedule(SAMPLE_LIGHT, brightness=5)
    with pytest.raises(ValueError):
        sc.apply_light_schedule(SAMPLE_LIGHT, weekmask=200)


def test_apply_day_time():
    cur = {"startTime": 28800, "endTime": 72000}
    updated = sc.apply_day_time(cur, start_time=26100, end_time=59100)
    assert updated == {"startTime": 26100, "endTime": 59100}
    assert cur == {"startTime": 28800, "endTime": 72000}


def test_async_set_config_field_with_transform_and_strict():
    published: list[tuple] = []

    class FakeMQTT:
        def __init__(self, reply):
            self._reply = reply

        async def request(self, serial, model, method, params, timeout=3.0):
            return self._reply

        def publish(self, serial, model, method, command):
            published.append((serial, model, method, command))

    class FakeHass:
        async def async_add_executor_job(self, func, *args):
            return func(*args)

    reply = {"code": 200, "data": {"configFile": {"device": {"light": SAMPLE_LIGHT}}}}
    state = {"mqtt": FakeMQTT(reply), "live_data": {}}

    ok = asyncio.run(
        actuators.async_set_config_field(
            FakeHass(),
            state,
            "B8F86263C030",
            "CB43",
            ["device", "light"],
            transform=lambda cur: sc.apply_light_schedule(
                cur, mode="timer_dimming", start_time=26100, end_time=59100, brightness=10
            ),
            strict=True,
        )
    )
    assert ok is True
    assert len(published) == 1
    serial, model, method, cmd = published[0]
    assert (serial, model, method) == ("B8F86263C030", "CB43", "setConfigField")
    assert cmd["keyPath"] == ["device", "light"]
    assert cmd["light"]["modeType"] == 1
    assert "mOnOff" not in cmd["light"]
    assert cmd["light"]["timePeriod"][0]["startTime"] == 26100
    assert cmd["light"]["timePeriod"][0]["endTime"] == 59100
    assert cmd["light"]["timePeriod"][0]["brightness"] == 10
    assert cmd["light"]["timePeriod"][0]["fadeTime"] == 900

    # Strict mode refuses to publish if getConfigFile times out
    published.clear()
    timeout_mqtt = FakeMQTT(None)
    timeout_mqtt.request = AsyncMock(return_value=None)
    state_timeout = {"mqtt": timeout_mqtt, "live_data": {}}
    ok_timeout = asyncio.run(
        actuators.async_set_config_field(
            FakeHass(),
            state_timeout,
            "B8F86263C030",
            "CB43",
            ["device", "light"],
            transform=lambda cur: sc.apply_light_mode(cur, "timer_dimming"),
            strict=True,
        )
    )
    assert ok_timeout is False
    assert published == []


def test_init_does_not_shadow_time_platform_module():
    """Guard against ``import time`` in __init__.py being shadowed by ``marspro.time``."""
    init_src = (PKG_DIR / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(init_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not (alias.name == "time" and alias.asname is None), (
                    "Bare `import time` in __init__.py is shadowed when HA imports "
                    "custom_components.marspro.time; use `from time import ...` or alias it."
                )
