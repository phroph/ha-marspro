"""Light schedule, operating mode, and day/night window helpers (`getConfigFile`).

Pure Python helpers (no Home Assistant runtime imports) so every wire mapping
and read-modify-write transform is directly unit-testable offline.

Protocol contract (verified on MH-CB43 firmware 4.4 and documented in
iClint/MarsHydroAPIDocs):

* ``configFile.device.light`` / ``configFile.device.light2``:
  - ``modeType``: omitted = Manual (never ``0``), ``1`` = Timer+Dimming,
    ``12`` = Timer+PPFD.
  - ``mOnOff``: present (``1``) only in Manual+on; dropped in auto modes and
    when off.
  - ``mLevel``: manual brightness % (10–100 on CB43).
  - ``timePeriod``: list of schedule blocks, e.g.::

      [{"enabled": 1, "startTime": 28800, "endTime": 72000,
        "weekmask": 127, "brightness": 10}]

    where ``startTime`` and ``endTime`` are seconds since midnight (minute-
    aligned multiples of 60) and ``weekmask`` is a 7-bit day mask (``127`` =
    every day).

* ``configFile.target.dayTime``:
  - ``{"startTime": 28800, "endTime": 72000}`` — day window used by the
    controller to switch between day and night climate targets.
"""
from __future__ import annotations

import copy
from datetime import time as dt_time
from typing import Any

from .climate_config import config_file

LIGHT_MODE_MANUAL = "manual"
LIGHT_MODE_TIMER_DIMMING = "timer_dimming"
LIGHT_MODE_TIMER_PPFD = "timer_ppfd"

LIGHT_MODES: tuple[str, ...] = (
    LIGHT_MODE_MANUAL,
    LIGHT_MODE_TIMER_DIMMING,
    LIGHT_MODE_TIMER_PPFD,
)

LIGHT_MODE_TO_TYPE: dict[str, int] = {
    LIGHT_MODE_TIMER_DIMMING: 1,
    LIGHT_MODE_TIMER_PPFD: 12,
}
LIGHT_TYPE_TO_MODE: dict[int, str] = {v: k for k, v in LIGHT_MODE_TO_TYPE.items()}

LIGHT_MIN_BRIGHTNESS = 10
LIGHT_MAX_BRIGHTNESS = 100
MAX_SCHEDULE_SECONDS = 23 * 3600 + 59 * 60  # 86340 (23:59)

DEFAULT_TIME_PERIOD: dict[str, int] = {
    "enabled": 1,
    "startTime": 28800,
    "endTime": 72000,
    "weekmask": 127,
    "brightness": LIGHT_MIN_BRIGHTNESS,
}

LIGHT_CHANNEL_LABELS: dict[str, str] = {
    "light": "Light",
    "light2": "Light 2",
}


def seconds_to_time(seconds: int | float | None) -> dt_time | None:
    """Convert seconds-since-midnight to ``datetime.time``, or None if invalid."""
    if seconds is None or isinstance(seconds, bool):
        return None
    if not isinstance(seconds, (int, float)):
        return None
    secs = int(seconds)
    if secs < 0 or secs > 86400:
        return None
    if secs == 86400:
        return dt_time(23, 59, 59)
    hours, rem = divmod(secs, 3600)
    minutes, sec = divmod(rem, 60)
    return dt_time(hours, minutes, sec)


def time_to_seconds(value: dt_time | str) -> int:
    """Convert ``datetime.time`` or ``HH:MM[:SS]`` to minute-aligned seconds.

    Mars Pro schedules store minute-aligned seconds since midnight (0..86340).
    Seconds are rounded to the nearest minute and clamped to 23:59 (86340) so
    we never emit 86400 or unaligned sub-minute values.
    """
    if isinstance(value, str):
        parts = value.strip().split(":")
        if len(parts) not in (2, 3):
            raise ValueError(f"Invalid time string: {value!r}")
        hours = int(parts[0])
        minutes = int(parts[1])
        secs = int(parts[2]) if len(parts) == 3 else 0
        parsed = dt_time(hours, minutes, secs)
    elif isinstance(value, dt_time):
        parsed = value
    else:
        raise ValueError(f"Expected datetime.time or HH:MM[:SS] string, got {type(value).__name__}")

    total = parsed.hour * 3600 + parsed.minute * 60 + parsed.second
    rounded_minutes = round(total / 60)
    clamped_seconds = min(MAX_SCHEDULE_SECONDS, max(0, rounded_minutes * 60))
    return clamped_seconds


def format_seconds_hhmm(seconds: int | float | None) -> str | None:
    """Format seconds-since-midnight as ``HH:MM`` for display attributes."""
    parsed = seconds_to_time(seconds)
    if parsed is None:
        return None
    return f"{parsed.hour:02d}:{parsed.minute:02d}"


def light_config(state: dict, serial: str, channel: str = "light") -> dict[str, Any] | None:
    """Return ``configFile.device.<channel>`` if present as a dict, else None."""
    device_cfg = config_file(state, serial).get("device")
    if not isinstance(device_cfg, dict):
        return None
    block = device_cfg.get(channel)
    return block if isinstance(block, dict) else None


def light_mode(state: dict, serial: str, channel: str = "light") -> str | None:
    """Return the light channel's operating mode string, or None if unavailable/unknown."""
    block = light_config(state, serial, channel)
    if block is None:
        return None
    raw_mode = block.get("modeType")
    if raw_mode is None:
        return LIGHT_MODE_MANUAL
    if isinstance(raw_mode, bool) or not isinstance(raw_mode, int):
        return None
    return LIGHT_TYPE_TO_MODE.get(raw_mode)


def light_time_period(
    state: dict, serial: str, channel: str = "light", index: int = 0
) -> dict[str, Any] | None:
    """Return ``configFile.device.<channel>.timePeriod[index]`` if present."""
    block = light_config(state, serial, channel)
    if block is None:
        return None
    periods = block.get("timePeriod")
    if not isinstance(periods, list) or index < 0 or index >= len(periods):
        return None
    entry = periods[index]
    return entry if isinstance(entry, dict) else None


def day_time_config(state: dict, serial: str) -> dict[str, Any] | None:
    """Return ``configFile.target.dayTime`` if present as a dict, else None."""
    target_cfg = config_file(state, serial).get("target")
    if not isinstance(target_cfg, dict):
        return None
    window = target_cfg.get("dayTime")
    return window if isinstance(window, dict) else None


def apply_light_mode(current: dict[str, Any], mode: str) -> dict[str, Any]:
    """Return a copy of ``current`` switched to ``mode``.

    Follows the Mars Pro drop-field contract:
    * Manual omits ``modeType`` (never writes ``0``).
    * Auto modes set ``modeType`` and drop ``mOnOff``.
    """
    if mode not in LIGHT_MODES:
        raise ValueError(f"Unsupported light mode: {mode!r}")
    updated = copy.deepcopy(current)
    if mode == LIGHT_MODE_MANUAL:
        updated.pop("modeType", None)
    else:
        updated["modeType"] = LIGHT_MODE_TO_TYPE[mode]
        updated.pop("mOnOff", None)
    return updated


def apply_light_schedule(
    current: dict[str, Any],
    *,
    mode: str | None = None,
    start_time: int | None = None,
    end_time: int | None = None,
    brightness: int | None = None,
    enabled: bool | None = None,
    weekmask: int | None = None,
    create_if_missing: bool = False,
) -> dict[str, Any]:
    """Return a deep-copied light config with mode and/or ``timePeriod[0]`` updated.

    Preserves all unrelated keys (``ppfdPeriod``, ``darkTemp``, ``offTemp``,
    ``mLevel``, extra ``timePeriod[1:]`` entries, etc.).
    """
    updated = apply_light_mode(current, mode) if mode is not None else copy.deepcopy(current)

    has_period_changes = any(
        val is not None for val in (start_time, end_time, brightness, enabled, weekmask)
    )
    if not has_period_changes:
        return updated

    raw_periods = updated.get("timePeriod")
    if isinstance(raw_periods, list) and raw_periods and isinstance(raw_periods[0], dict):
        periods = [copy.deepcopy(p) for p in raw_periods]
    elif create_if_missing:
        periods = [dict(DEFAULT_TIME_PERIOD)]
    else:
        raise ValueError("Light channel has no timePeriod block to update")

    period = periods[0]
    if start_time is not None:
        if not 0 <= start_time <= MAX_SCHEDULE_SECONDS:
            raise ValueError(f"start_time out of range: {start_time}")
        period["startTime"] = int(start_time)
    if end_time is not None:
        if not 0 <= end_time <= MAX_SCHEDULE_SECONDS:
            raise ValueError(f"end_time out of range: {end_time}")
        period["endTime"] = int(end_time)
    if brightness is not None:
        if not LIGHT_MIN_BRIGHTNESS <= brightness <= LIGHT_MAX_BRIGHTNESS:
            raise ValueError(
                f"brightness must be between {LIGHT_MIN_BRIGHTNESS} and {LIGHT_MAX_BRIGHTNESS}, "
                f"got {brightness}"
            )
        period["brightness"] = int(brightness)
    if enabled is not None:
        period["enabled"] = 1 if enabled else 0
    if weekmask is not None:
        if not 0 <= weekmask <= 127:
            raise ValueError(f"weekmask must be between 0 and 127, got {weekmask}")
        period["weekmask"] = int(weekmask)

    updated["timePeriod"] = periods
    return updated


def apply_day_time(
    current: dict[str, Any],
    *,
    start_time: int | None = None,
    end_time: int | None = None,
) -> dict[str, Any]:
    """Return a copy of ``target.dayTime`` with updated start/end seconds."""
    updated = copy.deepcopy(current)
    if start_time is not None:
        if not 0 <= start_time <= MAX_SCHEDULE_SECONDS:
            raise ValueError(f"start_time out of range: {start_time}")
        updated["startTime"] = int(start_time)
    if end_time is not None:
        if not 0 <= end_time <= MAX_SCHEDULE_SECONDS:
            raise ValueError(f"end_time out of range: {end_time}")
        updated["endTime"] = int(end_time)
    return updated
