"""Pure-logic tests, with neither pytest nor hardware.

Run with `python3 -m monitune.selftest`. Covers everything verifiable without
monitors attached: solar math, the brightness curve, parsing ddcutil's output
and configuration persistence.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .color import (
    NEUTRAL_K,
    WARMEST_K,
    gains_for,
    kelvin_to_multipliers,
    quantize,
    target_kelvin,
)
from .config import SCHEMA_VERSION, Config, _parse_iso6709, location_for_timezone
from .curve import smoothstep, target_brightness
from .ddc import PRESET_USER1, parse_detect, parse_vcp, parse_vcp_nc, _clean_stderr
from .engine import Engine
from .ipc import take_request
from .schedule import (
    MINUTE_STEP,
    MINUTES_PER_DAY,
    format_time,
    normalize_points,
    parse_time,
    point_window,
    snap_minute,
    to_stored,
    value_at,
)
from .solar import events_around, next_event, solar_day

BA = ZoneInfo("America/Argentina/Buenos_Aires")
BA_LAT, BA_LON = -34.6037, -58.3816

_failures: list[str] = []
_passed = 0


def check(condition: bool, description: str) -> None:
    global _passed
    if condition:
        _passed += 1
    else:
        _failures.append(description)


def check_close(actual: float, expected: float, tolerance: float, description: str) -> None:
    check(abs(actual - expected) <= tolerance, f"{description} (got {actual}, expected ~{expected})")


# --------------------------------------------------------------------- solar


def test_solar() -> None:
    # Almanac values for Buenos Aires, with a 2 minute tolerance.
    for day, sunrise_hm, sunset_hm in [
        (date(2026, 9, 11), (6, 58), (18, 41)),
        (date(2026, 12, 21), (5, 37), (20, 5)),  # southern summer solstice
        (date(2026, 6, 21), (8, 0), (17, 50)),  # southern winter solstice
    ]:
        result = solar_day(day, BA_LAT, BA_LON, BA)
        check(result.sunrise is not None, f"there is a sunrise on {day}")
        expected_rise = datetime(day.year, day.month, day.day, *sunrise_hm, tzinfo=BA)
        expected_set = datetime(day.year, day.month, day.day, *sunset_hm, tzinfo=BA)
        check_close(
            (result.sunrise - expected_rise).total_seconds() / 60, 0, 2,
            f"sunrise on {day}",
        )
        check_close(
            (result.sunset - expected_set).total_seconds() / 60, 0, 2,
            f"sunset on {day}",
        )

    # Sunrise always precedes sunset on the same day.
    result = solar_day(date(2026, 3, 15), BA_LAT, BA_LON, BA)
    check(result.sunrise < result.sunset, "sunrise precedes sunset")

    # Polar latitudes: midnight sun and polar night.
    polar = solar_day(date(2026, 6, 21), 78.22, 15.65, ZoneInfo("UTC"))
    check(polar.is_polar and polar.always_day, "midnight sun in June (78N)")
    polar = solar_day(date(2026, 12, 21), 78.22, 15.65, ZoneInfo("UTC"))
    check(polar.is_polar and not polar.always_day, "polar night in December (78N)")

    # The next event is always in the future and within 24 hours.
    now = datetime(2026, 9, 11, 14, 0, tzinfo=BA)
    event = next_event(now, BA_LAT, BA_LON, BA)
    check(event is not None and event > now, "the next event is in the future")
    check(event - now < timedelta(hours=24), "the next event falls within 24 h")

    # The window spans three days, so it must yield six ordered events.
    events = events_around(now, BA_LAT, BA_LON, BA)
    check(len(events) == 6, "the window yields 6 events")
    check(
        all(a.time <= b.time for a, b in zip(events, events[1:])),
        "the events come out ordered",
    )


# --------------------------------------------------------------------- curve


def test_curve() -> None:
    check(smoothstep(0) == 0.0, "smoothstep(0) = 0")
    check(smoothstep(1) == 1.0, "smoothstep(1) = 1")
    check_close(smoothstep(0.5), 0.5, 1e-9, "smoothstep(0.5) = 0.5")
    check(smoothstep(-5) == 0.0 and smoothstep(5) == 1.0, "smoothstep clamps")

    low, high, width = 20, 85, 60
    day = solar_day(date(2026, 9, 11), BA_LAT, BA_LON, BA)

    def value_at(moment: datetime) -> int:
        return target_brightness(moment, BA_LAT, BA_LON, BA, low, high, width)

    # Plateaus: midday at the maximum, midnight at the minimum.
    check(value_at(datetime(2026, 9, 11, 13, 0, tzinfo=BA)) == high, "midday at the maximum")
    check(value_at(datetime(2026, 9, 11, 2, 0, tzinfo=BA)) == low, "small hours at the minimum")
    check(value_at(datetime(2026, 9, 11, 23, 30, tzinfo=BA)) == low, "night at the minimum")

    # At the exact center of each transition we are halfway.
    middle = (low + high) / 2
    check_close(value_at(day.sunrise), middle, 1, "sunrise is halfway")
    check_close(value_at(day.sunset), middle, 1, "sunset is halfway")

    # Just before the ramp it is still night; just after, already day.
    check(value_at(day.sunrise - timedelta(minutes=width + 5)) == low, "before the ramp: minimum")
    check(value_at(day.sunrise + timedelta(minutes=width + 5)) == high, "after the ramp: maximum")

    # The sunrise ramp rises monotonically: it never goes back.
    samples = [
        value_at(day.sunrise - timedelta(minutes=width) + timedelta(minutes=step))
        for step in range(0, 2 * width + 1, 5)
    ]
    check(all(b >= a for a, b in zip(samples, samples[1:])), "the sunrise ramp is monotonic")
    check(samples[0] == low and samples[-1] == high, "the sunrise ramp goes minimum to maximum")

    # The sunset one falls monotonically.
    samples = [
        value_at(day.sunset - timedelta(minutes=width) + timedelta(minutes=step))
        for step in range(0, 2 * width + 1, 5)
    ]
    check(all(b <= a for a, b in zip(samples, samples[1:])), "the sunset ramp is monotonic")

    # Every value always stays inside the configured range.
    all_day = [value_at(datetime(2026, 9, 11, h, m, tzinfo=BA)) for h in range(24) for m in (0, 30)]
    check(all(low <= v <= high for v in all_day), "brightness never leaves the range")

    # With minimum and maximum swapped the range is still honoured.
    inverted = target_brightness(
        datetime(2026, 9, 11, 13, 0, tzinfo=BA), BA_LAT, BA_LON, BA, 85, 20, width
    )
    check(inverted == 85, "a swapped minimum and maximum get normalized")

    # A polar latitude does not break it: it returns a plateau.
    polar_value = target_brightness(
        datetime(2026, 6, 21, 12, 0, tzinfo=ZoneInfo("UTC")),
        78.22, 15.65, ZoneInfo("UTC"), low, high, width,
    )
    check(polar_value in (low, high), "a polar latitude returns a plateau")


# ----------------------------------------------------------------- ddcutil


DETECT_SAMPLE = """Display 1
   I2C bus:          /dev/i2c-4
   DRM connector:    card1-HDMI-A-1
   Monitor:          BNQ:BenQ GW2283:XAL01040019

Display 2
   I2C bus:          /dev/i2c-5
   DRM connector:    card1-DP-3
   Monitor:          ACR:KG271U N3:35110EAD23W01
"""


def test_ddc_parsing() -> None:
    monitors = parse_detect(DETECT_SAMPLE)
    check(len(monitors) == 2, "two monitors are detected")
    check(monitors[0].bus == 4 and monitors[1].bus == 5, "the buses are read correctly")
    check(monitors[0].key == "BNQ:BenQ GW2283:XAL01040019", "the key is the full EDID")
    check(monitors[0].label == "BenQ GW2283", "the label comes from the model")
    check(monitors[0].connector == "card1-HDMI-A-1", "the DRM connector is read")

    check(parse_detect("") == [], "empty output does not break")

    # A monitor with no serial (some EDIDs come incomplete).
    partial = parse_detect(
        "Display 1\n   I2C bus:          /dev/i2c-7\n   Monitor:          XXX:Generic:\n"
    )
    check(len(partial) == 1 and partial[0].bus == 7, "an incomplete EDID does not break")

    # An invalid entry must not invent a monitor.
    check(parse_detect("Invalid display\n   I2C bus:  /dev/i2c-9\n") == [],
          "an invalid display is ignored")

    check(parse_vcp("VCP 10 C 45 100") == (45, 100), "getvcp --brief is parsed")
    check(parse_vcp("VCP 10 C 0 100") == (0, 100), "a zero value is parsed")

    # A monitor that answered before is not dropped for failing one probe.
    from . import ddc as ddc_module

    original_run, original_get = ddc_module._run, ddc_module.get_brightness

    def busy(_bus):
        raise ddc_module.DDCError("busy")

    ddc_module._run = lambda args, timeout=0: DETECT_SAMPLE
    ddc_module.get_brightness = busy
    try:
        found = ddc_module.detect(known=frozenset({"BNQ:BenQ GW2283:XAL01040019"}))
        check([m.key for m in found] == ["BNQ:BenQ GW2283:XAL01040019"],
              "a known monitor survives a failed probe; an unknown one does not")
    finally:
        ddc_module._run, ddc_module.get_brightness = original_run, original_get

    # Both shapes real monitors answer the colour preset in.
    check(parse_vcp_nc("VCP 14 SNC x0b") == 0x0B, "a short colour preset answer is parsed")
    check(parse_vcp_nc("VCP 14 CNC x00 x0b x00 x05") == 0x05,
          "a long colour preset answer is read from its last byte")
    try:
        parse_vcp_nc("VCP 16 C 50 100")
        check(False, "a continuous answer is not mistaken for a preset")
    except Exception:
        check(True, "a continuous answer is not mistaken for a preset")

    # The permission noise ddcutil always prints is not an error.
    noisy = (
        "Device /dev/i2c-6 is not readable and writable.  Error = EACCES(13)\n"
        "Devices possibly used for DDC/CI communication cannot be opened: /dev/i2c-6\n"
        "See https://www.ddcutil.com/i2c_permissions\n"
    )
    check(_clean_stderr(noisy) == "", "the permission noise is discarded")
    check(_clean_stderr(noisy + "Bus /dev/i2c-99 not found") == "Bus /dev/i2c-99 not found",
          "a real error survives the filter")


# -------------------------------------------------------------------- colour


def test_color() -> None:
    check(kelvin_to_multipliers(NEUTRAL_K) == (1.0, 1.0, 1.0), "6500 K is exactly neutral")
    check(kelvin_to_multipliers(9000) == (1.0, 1.0, 1.0), "nothing goes cooler than neutral")

    previous = (1.0, 1.0, 1.0)
    monotonic = True
    for kelvin in range(NEUTRAL_K - 100, WARMEST_K - 1, -100):
        rgb = kelvin_to_multipliers(kelvin)
        if not (rgb[0] == 1.0 and rgb[1] <= previous[1] and rgb[2] < previous[2]):
            monotonic = False
        if any(not 0.0 <= channel <= 1.0 for channel in rgb):
            monotonic = False
        previous = rgb
    check(monotonic, "warmer keeps red and lowers green and blue, never past 0-1")
    check(previous[2] < previous[1] < 1.0, "blue drops faster than green")

    check(gains_for(NEUTRAL_K, {"r": 50, "g": 50, "b": 50}) == (50, 50, 50),
          "neutral writes the baseline back untouched")
    warm_100 = gains_for(3400, {"r": 100, "g": 100, "b": 100})
    warm_50 = gains_for(3400, {"r": 50, "g": 50, "b": 50})
    check(warm_100[0] == 100 and warm_100[2] < warm_100[1] < 100,
          f"a warm temperature lowers blue most ({warm_100})")
    check(all(abs(a / 2 - b) <= 1 for a, b in zip(warm_100, warm_50)),
          f"the gains scale with each monitor's own baseline ({warm_50})")

    check(quantize(4213) == 4200, "kelvin round to the step")
    check(quantize(1000) == WARMEST_K and quantize(9000) == NEUTRAL_K,
          "kelvin are clamped to the supported range")

    def at(hour: int, minute: int = 0) -> int:
        moment = datetime(2026, 10, 9, hour, minute, tzinfo=BA)
        return target_kelvin(moment, BA_LAT, BA_LON, BA, 3400, 6500, 60)

    check(at(13) == 6500, "automatic warmth is neutral at midday")
    check(at(1) == 3400, "and at its night temperature after midnight")
    sunset = solar_day(date(2026, 10, 9), BA_LAT, BA_LON, BA).sunset
    middle = at(sunset.hour, sunset.minute)
    check(3400 < middle < 6500 and middle % 100 == 0,
          f"and in between, in steps, around sunset ({middle})")


# ----------------------------------------------------------------- schedule


def test_schedule() -> None:
    """Dynamic profile curves: the hour-by-hour schedules."""
    check(parse_time("00:00") == 0, "midnight is minute zero")
    check(parse_time("07:30") == 450, "07:30 is minute 450")
    check(parse_time("23:59") == 1439, "the last minute of the day")
    for bad in ("24:00", "07:60", "7", "noon", "", "-1:00", "07:30:00"):
        try:
            parse_time(bad)
            check(False, f"{bad!r} is rejected")
        except ValueError:
            check(True, f"{bad!r} is rejected")

    check(format_time(450) == "07:30", "minutes format back to HH:MM")
    check(format_time(0) == "00:00", "minute zero formats as midnight")

    # No points at all: the caller has to fall back to something else.
    check(value_at([], 600) is None, "an empty schedule has no value")

    # A single point means that value all day: there is nothing to ramp to.
    single = [(9 * 60, 70)]
    check({value_at(single, m) for m in (0, 540, 1000, 1439)} == {70},
          "one point holds all day")

    # Two points: exact at the points, monotone in between, and the midpoint is
    # the average because smoothstep is symmetric.
    pair = [(6 * 60, 20), (18 * 60, 80)]
    check(value_at(pair, 6 * 60) == 20, "the first point is exact")
    check(value_at(pair, 18 * 60) == 80, "the second point is exact")
    check(value_at(pair, 12 * 60) == 50, "the midpoint is the average")
    rising = [value_at(pair, m) for m in range(6 * 60, 18 * 60 + 1, 30)]
    check(rising == sorted(rising), "the ramp between points is monotone")

    # The day is a circle: the segment from the last point to the first one
    # crosses midnight instead of jumping.
    night = [(23 * 60, 20), (7 * 60, 85)]
    check(value_at(night, 23 * 60) == 20, "the late point is exact")
    check(value_at(night, 7 * 60) == 85, "the early point is exact")
    check(20 < value_at(night, 3 * 60) < 85, "the value at 03:00 is between the two")
    crossing = [value_at(night, m % MINUTES_PER_DAY)
                for m in range(23 * 60, 23 * 60 + 8 * 60 + 1, 20)]
    check(crossing == sorted(crossing), "the curve is monotone across midnight")
    check(value_at(night, 15 * 60) < value_at(night, 7 * 60),
          "the afternoon is on the way down from the morning point")

    # Stored input is cleaned up: sorted, deduplicated, clamped.
    messy = [
        {"at": "18:00", "value": 150},
        {"at": "06:00", "value": -5},
        {"at": "18:00", "value": 60},
        {"at": "25:00", "value": 50},
        {"at": "12:00", "value": "nonsense"},
    ]
    normalized = normalize_points(messy)
    check(normalized == [(360, 0), (1080, 60)],
          f"malformed points are dropped, sorted and clamped ({normalized})")
    check(to_stored(normalized) == [{"at": "06:00", "value": 0},
                                    {"at": "18:00", "value": 60}],
          "normalized points round-trip to the stored form")

    # The editing grid: what dragging and the arrow keys move a point along.
    check(snap_minute(7 * 60 + 13) == 7 * 60 + 15, "a minute snaps to the grid")
    check(snap_minute(1439) == MINUTES_PER_DAY - 1,
          "the last minute of the day snaps to itself, not past midnight")
    check(snap_minute(-30) == 0 and snap_minute(99999) == MINUTES_PER_DAY - 1,
          "snapping clamps to the day")
    check(snap_minute(7 * 60 + 13) % MINUTE_STEP == 0, "the grid step is honoured")

    # Points keep their order, which is what makes two of them on the same
    # minute impossible instead of something to detect and report.
    day = [(0, 50), (420, 85), (720, 100)]
    windows = [point_window(day, index) for index in range(3)]
    check(windows == [(0, 419), (1, 719), (421, MINUTES_PER_DAY - 1)],
          f"a point may move up to, but not onto, its neighbours ({windows})")
    check(point_window([(100, 5)], 0) == (0, MINUTES_PER_DAY - 1),
          "a lone point owns the whole day")
    check(point_window([(100, 5), (101, 9)], 1) == (101, MINUTES_PER_DAY - 1),
          "a point wedged against its neighbour can still move outwards")
    check(point_window([(100, 5), (101, 9), (102, 1)], 1) == (101, 101),
          "a point with no room either side stays where it is")


def test_apply_releases_the_lock() -> None:
    """A DDC write must not block whoever else wants the configuration.

    Every DDC operation takes about 0.4 seconds. apply_all used to hold
    config.lock across the whole round of them, so a click in Preferences —
    which takes the same lock to save — sat there waiting, and a few quick
    clicks added up to the window not responding at all.
    """
    from . import ddc as ddc_module

    config = Config.load(Path(tempfile.mkdtemp()) / "c.json")
    config["monitors"] = {
        "MON6": {"bus": 6, "label": "Monitor", "mode": "manual",
                 "value": 50, "last_applied": None},
    }
    engine = Engine(config)
    engine.ensure_detected = lambda *a, **k: None
    engine._monitors = [
        ddc_module.Monitor(key="MON6", mfg="X", model="Y", serial="6", bus=6)
    ]
    engine._bus_for = lambda key: 6

    inside = threading.Event()
    finish = threading.Event()
    original = ddc_module.set_brightness

    def slow_write(bus, value):
        inside.set()
        finish.wait(2.0)  # stand in for the 0.4s the real write takes

    ddc_module.set_brightness = slow_write
    try:
        worker = threading.Thread(target=lambda: engine.apply_all(force=True))
        worker.start()
        check(inside.wait(2.0), "the write started")

        # What the Preferences window does on every edit.
        acquired = config.lock.acquire(timeout=1.0)
        if acquired:
            config.lock.release()
        check(acquired, "the config lock is free while a DDC write is in flight")

        finish.set()
        worker.join(2.0)
        check(not worker.is_alive(), "the write finished")
        check(config.monitor("MON6")["last_applied"] == 50,
              "and the applied value was still recorded")
    finally:
        ddc_module.set_brightness = original
        finish.set()


def test_temperature_engine() -> None:
    """How the engine warms a monitor, against a fake DDC layer."""
    from . import ddc as ddc_module

    config = Config.load(Path(tempfile.mkdtemp()) / "c.json")
    key = "ACR:KG271U N3:1"
    entry = config.monitor(key, "KG271U")
    engine = Engine(config)
    engine.ensure_detected = lambda *a, **k: None
    engine._monitors = [ddc_module.Monitor(key=key, mfg="ACR", model="KG271U", serial="1", bus=5)]
    engine._bus_for = lambda _key: 5
    engine.now = lambda: datetime(2026, 10, 9, 13, 0, tzinfo=BA)

    calls: list[tuple] = []
    state = {"preset": 0x05, "gains": (50, 50, 50), "fail": 0}
    lock_free_during_write: list[bool] = []

    def lock_is_free() -> bool:
        """What the Preferences window would see if it saved right now."""
        result: list[bool] = []

        def probe() -> None:
            acquired = config.lock.acquire(timeout=0.5)
            if acquired:
                config.lock.release()
            result.append(acquired)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()
        return bool(result and result[0])

    def get_color_preset(bus):
        calls.append(("get_preset", bus))
        return state["preset"]

    def get_gains(bus):
        calls.append(("get_gains", bus))
        return state["gains"]

    def set_gains(bus, r, g, b):
        if state["fail"]:
            state["fail"] -= 1
            raise ddc_module.DDCError("bus went away")
        lock_free_during_write.append(lock_is_free())
        calls.append(("set_gains", bus, r, g, b))
        state["preset"], state["gains"] = PRESET_USER1, (r, g, b)

    def set_color_preset(bus, preset):
        calls.append(("set_preset", bus, preset))
        state["preset"] = preset

    brightness_writes: list[int] = []
    detections: list[frozenset] = []

    def fake_detect(probe=True, known=frozenset()):
        detections.append(known)
        return list(engine._monitors)

    fakes = {
        "get_color_preset": get_color_preset,
        "get_gains": get_gains,
        "set_gains": set_gains,
        "set_color_preset": set_color_preset,
        "get_brightness": lambda bus: brightness_writes[-1] if brightness_writes else 50,
        "set_brightness": lambda bus, value: brightness_writes.append(value),
        "detect": fake_detect,
        "supports_color": lambda bus: True,
    }
    originals = {name: getattr(ddc_module, name) for name in fakes}
    for name, fake in fakes.items():
        setattr(ddc_module, name, fake)
    try:
        # Off by default: the colour is never touched.
        check(not config.temperature_settings(key)[0], "warming is off by default")
        engine.apply(key, force=True)
        check(calls == [], "with warming off the colour is left alone")
        check(engine.temperature_for(key) is None, "and there is no temperature to report")

        # On, but the monitor has no colour control.
        entry["temperature"] = {"enabled": True, "day": 6500, "night": 3400}
        entry["color_supported"] = False
        engine.apply(key, force=True)
        check(calls == [], "a monitor without colour control is left alone")

        # On and supported, at midday: neutral, and never warmed, so no write.
        entry["color_supported"] = True
        engine.apply(key, force=True)
        check(calls == [] and entry["last_temp"] == NEUTRAL_K,
              "neutral on an untouched monitor needs no write")

        # A warm temperature calibrates once, then writes the gains. Applied
        # the way the scheduler does it, which must not hold the lock.
        entry["temp_mode"], entry["temp_manual"] = "manual", 3400
        engine.apply(key)
        check(entry["color_baseline"] == {"preset": 0x05, "r": 50, "g": 50, "b": 50},
              "the baseline is read before anything is written")
        check([c[0] for c in calls] == ["get_preset", "get_gains", "set_preset", "set_gains"]
              and calls[2] == ("set_preset", 5, PRESET_USER1),
              f"the User preset is selected on its own before the gains ({calls})")
        writes = [c for c in calls if c[0] == "set_gains"]
        check(len(writes) == 1 and writes[0][2] == 50 and writes[0][4] < writes[0][3] < 50,
              f"the warm gains come from the baseline ({writes})")
        check(entry["last_temp"] == 3400, "the applied temperature is recorded")
        check(lock_free_during_write == [True], "the config lock is free during the colour write")
        engine._save_if_dirty()
        check(Config.load(config.path).monitor(key)["color_baseline"] is not None,
              "the baseline is persisted")

        # Unchanged: nothing is written. A different temperature reuses the baseline.
        calls.clear()
        engine.apply(key)
        check(calls == [], "an unchanged temperature is not written again")
        engine.set_temperature(key, 4000)
        check([c[0] for c in calls] == ["set_gains"],
              "calibration happens once, and a warm monitor stays on the User preset")

        # Neutral again: the original preset comes back.
        calls.clear()
        engine.set_temperature(key, NEUTRAL_K)
        check(calls == [("set_gains", 5, 50, 50, 50), ("set_preset", 5, 0x05)],
              "neutral puts the User gains back, then the monitor's own preset")

        # A forced reapply (any edit in Preferences) on a monitor already at
        # its neutral only reads the preset. Passing through the User preset
        # to get there flashed a different white on screen.
        calls.clear()
        engine.apply(key, force=True)
        check(calls == [("get_preset", 5)], f"a forced neutral reapply writes nothing ({calls})")

        # The same after a resume, when what the monitor shows is unknown.
        entry["last_temp"] = None
        calls.clear()
        engine.apply(key)
        check(calls == [("get_preset", 5)], "an unknown neutral is read, not rewritten")

        # A warm monitor already on the User preset is not switched to it again.
        engine.set_temperature(key, 3400, "never")
        entry["last_temp"] = None
        calls.clear()
        engine.apply(key)
        check([c[0] for c in calls] == ["get_preset", "set_gains"],
              f"an unknown warm monitor on the User preset only gets its gains ({calls})")
        engine.set_temperature(key, NEUTRAL_K, "never")

        # Switching presets rewrites the brightness: some monitors keep one
        # brightness per preset, so it changes along with the colour.
        brightness_writes.clear()
        engine.apply(key)
        check(brightness_writes == [], "an unchanged monitor gets no brightness write")
        engine.set_temperature(key, 3600)
        check(brightness_writes == [entry["last_applied"]] and brightness_writes[0] is not None,
              f"entering the User preset rewrites the brightness ({brightness_writes})")
        brightness_writes.clear()
        engine.set_temperature(key, 3300)
        check(brightness_writes == [], "a step that stays on the User preset does not")
        engine.set_temperature(key, NEUTRAL_K)
        check(len(brightness_writes) == 1, "leaving it for the monitor's own preset does")

        # A failed write does not re-detect: the monitor is busy, not gone, and
        # a scan in that moment used to drop it from the list.
        calls.clear()
        detections.clear()
        state["fail"] = 1
        engine.set_temperature(key, 3000, "never")
        check(detections == [], "a failed colour write does not trigger a scan")
        check(entry["last_temp"] is None and engine.last_error,
              "it is recorded as unknown, with the error shown")
        engine.tick()
        check(entry["last_temp"] == 3000, "and the next tick writes it")

        # The manual warmth honours the revert policy and returns to automatic.
        engine.set_temperature(key, 3000, "next_transition")
        check(entry["temp_revert_at"] is not None, "a pinned warmth schedules its revert")
        entry["temp_revert_at"] = 1.0  # long past
        engine.tick()
        check(entry["temp_mode"] == "auto" and entry["temp_revert_at"] is None,
              "the warmth returns to automatic when its revert is due")
        check(entry["last_temp"] == NEUTRAL_K, "and follows daylight again (neutral at midday)")

        # Turning warming off while warm hands the monitor back and lets go.
        engine.set_temperature(key, 3400, "never")
        check(engine.describe(key).endswith("3400 K"), "the description mentions the warmth")
        calls.clear()
        entry["temperature"]["enabled"] = False
        engine.apply(key)
        check(calls == [("set_gains", 5, 50, 50, 50), ("set_preset", 5, 0x05)],
              "turning warming off restores the gains and the preset")
        check(entry["color_baseline"] is None and entry["last_temp"] is None,
              "and the monitor's colour is no longer ours")
        calls.clear()
        engine.apply(key, force=True)
        check(calls == [], "after which the colour is left alone")

        # A neutral that was already the user preset gets its gains back.
        entry["temperature"]["enabled"] = True
        state["preset"], state["gains"] = PRESET_USER1, (90, 80, 70)
        engine.set_temperature(key, 3400)
        calls.clear()
        engine.set_temperature(key, NEUTRAL_K)
        check(calls == [("set_gains", 5, 90, 80, 70)],
              "a user-preset neutral is restored through its gains")

        # Resetting the calibration forgets the baseline and reads it again.
        engine.set_temperature(key, 3400)
        engine.reset_color_calibration(key)
        check(entry["color_baseline"] == {"preset": PRESET_USER1, "r": 90, "g": 80, "b": 70},
              "a reset recalibrates from the restored neutral")

        # status() exposes what the panel needs.
        info = engine.status()["monitors"][0]
        check(info["temp_enabled"] and info["temp_supported"] and info["temperature"] == 3400,
              "the status carries the colour temperature")
        check(info["temp_target"] == 3400 and info["temp_auto"] == engine.auto_temperature(key)
              and info["temp_auto"] != 3400,
              "the status also says where daylight would put a pinned temperature")
    finally:
        for name, original in originals.items():
            setattr(ddc_module, name, original)


# ------------------------------------------------------------------- config


def test_config() -> None:
    tmp = Path(tempfile.mkdtemp()) / "config.json"
    config = Config.load(tmp)
    config["transition_minutes"] = 45
    config.set_profile_static("Test", 33)
    entry = config.monitor("TST:Model:12345", "Model")
    entry["mode"] = "manual"
    entry["manual_value"] = 42
    config.save()

    reloaded = Config.load(tmp)
    check(reloaded["transition_minutes"] == 45, "the config survives a save")
    check(reloaded.profile_value("Test", datetime.now()) == 33, "profiles survive")
    check(reloaded.monitor("TST:Model:12345")["manual_value"] == 42,
          "the monitor state survives")
    check(reloaded.monitor("TST:Model:12345")["label"] == "Model", "the label survives")

    # An old config missing new keys gets completed from the defaults.
    tmp.write_text(json.dumps({"transition_minutes": 10}))
    partial = Config.load(tmp)
    check(partial["transition_minutes"] == 10, "the stored value is respected")
    check("DayLight" in partial.profiles, "missing keys take the default")
    check(partial["tray"]["scroll_step"] == 5, "new options take the default")

    # A deleted profile must not come back: the defaults sit underneath the
    # stored config, so merging them key by key used to resurrect it.
    tmp.write_text(json.dumps({"profiles": {"DayLight": 85, "Night": 20}}))
    pruned = Config.load(tmp)
    check("Movie" not in pruned.profiles, "a deleted profile stays deleted")
    check(sorted(pruned.profiles) == ["DayLight", "Night"],
          "only the profiles the user kept survive")

    # ...but a monitor stored before a field existed still gains it.
    tmp.write_text(json.dumps({"monitors": {"A:B:C": {"mode": "manual", "manual_value": 42}}}))
    old = Config.load(tmp).monitor("A:B:C")
    check(old["manual_value"] == 42, "the stored monitor value is respected")
    check("revert_at" in old and "last_bus" in old,
          "an old monitor entry gains the new fields")
    check(old["temp_mode"] == "auto" and old["color_baseline"] is None,
          "an old monitor entry gains the colour temperature fields")
    check(Config.load(tmp).temperature_settings("A:B:C") == (False, 6500, 3400),
          "and inherits the default warmth, which is off")

    # A corrupt config does not stop startup and is kept as .broken.
    tmp.write_text("{ this is not json")
    recovered = Config.load(tmp)
    check("DayLight" in recovered.profiles, "a corrupt config falls back to the defaults")
    check(tmp.with_suffix(".json.broken").exists(), "the corrupt config is preserved")

    # Automatic mode range and inheritance of the revert policy.
    config = Config.load(Path(tempfile.mkdtemp()) / "c.json")
    check(config.auto_range("X:Y:Z") == (20, 85), "the default automatic range is 20-85")
    check(config.revert_policy("X:Y:Z") == "next_transition", "the default policy is inherited")
    config.monitor("X:Y:Z")["revert"] = "never"
    check(config.revert_policy("X:Y:Z") == "never", "the monitor's own policy wins")

    # A version 1 config stored profiles as bare numbers; they come forward as
    # static profiles without the user doing anything.
    tmp.write_text(json.dumps({"version": 1, "profiles": {"Night": 20, "Movie": 8}}))
    migrated = Config.load(tmp)
    check(migrated["version"] == SCHEMA_VERSION, "the schema version is bumped")

    # The old five-minute default moves to the new one; a chosen value stays.
    tmp.write_text(json.dumps({"version": 2, "poll_seconds": 300}))
    check(Config.load(tmp)["poll_seconds"] == 600, "the old default interval moves to 10 minutes")
    tmp.write_text(json.dumps({"version": 3, "poll_seconds": 300}))
    check(Config.load(tmp)["poll_seconds"] == 300, "an interval chosen since then is kept")
    check(migrated.profile_kind("Night") == "static", "an old profile becomes static")
    check(migrated.profile_value("Night", datetime.now()) == 20,
          "the old profile keeps its value")
    check(migrated.profile("Movie") == {"kind": "static", "value": 8},
          "the migrated shape is the current one")

    # A dynamic profile survives a round trip through the file.
    migrated.set_profile_points("Desk", [(7 * 60, 85), (23 * 60, 20)])
    migrated.save()
    back = Config.load(tmp)
    check(back.profile_kind("Desk") == "dynamic", "a dynamic profile stays dynamic")
    check(back.profile_points("Desk") == [(420, 85), (1380, 20)],
          "its points survive the round trip")
    check(back.profile_value("Desk", datetime(2026, 10, 9, 7, 0)) == 85,
          "the schedule resolves against the clock")

    # A dynamic profile with nothing usable in it degrades instead of breaking.
    tmp.write_text(json.dumps({"profiles": {"Broken": {"kind": "dynamic", "points": []}}}))
    check(Config.load(tmp).profile_kind("Broken") == "static",
          "a dynamic profile with no points falls back to static")

    # Two threads saving at once: there are really two writers (the worker and
    # the Preferences window), and a shared temporary file name used to let one
    # overwrite the other's half-written file.
    shared = Path(tempfile.mkdtemp()) / "config.json"
    concurrent = Config.load(shared)
    corrupt: list[str] = []

    def hammer(value: int) -> None:
        for index in range(25):
            with concurrent.lock:
                concurrent["transition_minutes"] = value + index
            concurrent.save()
            try:
                json.loads(shared.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                corrupt.append(str(exc))

    threads = [threading.Thread(target=hammer, args=(offset,)) for offset in (1, 100)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    check(not corrupt, f"concurrent saves never leave invalid JSON ({corrupt[:1]})")
    leftovers = [p.name for p in shared.parent.iterdir() if p.name.endswith(".tmp")]
    check(not leftovers, f"concurrent saves leave no temporary files ({leftovers})")

    # Location derived from tzdata.
    check(_parse_iso6709("-3436-05827") == (-34.6, -58.45), "ISO 6709 is parsed")
    check(_parse_iso6709("not a coordinate") is None, "an invalid coordinate gives None")
    madrid = location_for_timezone("Europe/Madrid")
    check(madrid is not None and 40 < madrid[0] < 41, "Madrid's location is derived")
    check(location_for_timezone("Does/NotExist") is None, "a nonexistent zone gives None")


# -------------------------------------------------------------------- engine


def test_engine() -> None:
    """Engine decisions that do not depend on hardware."""
    config = Config.load(Path(tempfile.mkdtemp()) / "c.json")
    engine = Engine(config)
    key = "TST:Model:0001"

    # Manual mode honours the pinned value exactly.
    entry = config.monitor(key, "Model")
    entry["mode"] = "manual"
    entry["manual_value"] = 37
    check(engine.target_for(key) == 37, "manual mode returns the pinned value")

    # An existing profile returns its value.
    entry["mode"] = "profile"
    entry["profile"] = "Movie"
    check(engine.target_for(key) == 8, "the profile returns its value")

    # If the profile was deleted, the monitor falls back to automatic instead of breaking.
    entry["profile"] = "DeletedProfile"
    value = engine.target_for(key)
    check(entry["mode"] == "auto", "a missing profile returns the monitor to automatic")
    low, high = config.auto_range(key)
    check(low <= value <= high, "after the fallback the value is inside the automatic range")

    # That fallback changes the stored state, so it has to reach disk; otherwise
    # the warning repeats on every tick for the rest of the session.
    check(engine._dirty, "the fallback marks the configuration as dirty")
    engine._save_if_dirty()
    check(not engine._dirty, "saving clears the dirty flag")
    check(Config.load(config.path).monitor(key)["mode"] == "auto",
          "the fallback to automatic is persisted")

    # The automatic range is honoured at any time of day.
    entry["mode"] = "auto"
    entry["auto"] = {"min": 30, "max": 60}
    values = {engine.target_for(key) for _ in range(3)}
    check(all(30 <= v <= 60 for v in values), "the monitor's own range is honoured")

    # 'all' expands to the detected monitors; with no detection, to none.
    check(engine._resolve_keys(key) == [key], "a specific target resolves to one monitor")

    # A dynamic profile is not a constant: the same profile has to resolve to
    # different targets at different times of day.
    config.set_profile_points("Desk", [(7 * 60, 85), (19 * 60, 25)])
    entry["mode"] = "profile"
    entry["profile"] = "Desk"

    def at(hour: int, minute: int = 0) -> int:
        engine.now = lambda: datetime(2026, 10, 9, hour, minute, tzinfo=BA)
        return engine.target_for(key)

    check(at(7) == 85, "a schedule hits its morning point")
    check(at(19) == 25, "a schedule hits its evening point")
    check(at(13) == 55, "a schedule interpolates at midday")
    check(at(13) != at(17), "the same profile means different things through the day")

    # The value is read off the schedule, so it must stay inside its own range
    # at every hour, including across midnight.
    whole_day = [at(hour) for hour in range(24)]
    check(all(25 <= value <= 85 for value in whole_day),
          f"a schedule never leaves the range of its points ({min(whole_day)}-{max(whole_day)})")

    # Pinning a dynamic profile must not schedule a revert back to solar: the
    # schedule is the whole point of it.
    engine.now = lambda: datetime(2026, 10, 9, 13, 0, tzinfo=BA)
    engine._schedule_revert(key, None)
    check(entry["revert_at"] is None, "a dynamic profile is not reverted at sunrise")

    # A static profile still follows the default policy.
    entry["profile"] = "Night"
    engine._schedule_revert(key, None)
    check(entry["revert_at"] is not None, "a static profile still reverts")

    # And an explicit request still wins over that default.
    entry["profile"] = "Desk"
    engine._schedule_revert(key, "next_transition")
    check(entry["revert_at"] is not None,
          "asking for a revert explicitly overrides the dynamic default")


# ----------------------------------------------------------------------- ipc


def test_ipc_framing() -> None:
    """Request framing, which the daemon used to get wrong.

    It assumed a whole request always arrives in a single packet, and read it
    with a blocking call on the GTK thread.
    """
    request, rest = take_request(b'{"cmd": "ping"}\n')
    check(request == {"cmd": "ping"}, "a complete request is parsed")
    check(rest == b"", "nothing is left over")

    # Split mid-JSON, as a short write would deliver it.
    first, second = b'{"cmd": "se', b't", "value": 40}\n'
    request, buffer = take_request(first)
    check(request is None, "a partial request yields nothing yet")
    check(buffer == first, "the partial request is kept in the buffer")
    request, rest = take_request(buffer + second)
    check(request == {"cmd": "set", "value": 40}, "the reassembled request is parsed")

    # A client that connects and says nothing must never block the caller.
    check(take_request(b"") == (None, b""), "an empty buffer yields nothing")
    check(take_request(b"garbage with no newline")[0] is None,
          "an unterminated line yields nothing")

    # Trailing bytes belong to whatever comes next, not to this request.
    request, rest = take_request(b'{"cmd": "status"}\nextra')
    check(request == {"cmd": "status"} and rest == b"extra",
          "the remainder is handed back")

    # Malformed JSON has to raise, so the daemon can answer with an error
    # instead of treating it as an unfinished request.
    try:
        take_request(b"{not json}\n")
        check(False, "malformed JSON raises")
    except ValueError:
        check(True, "malformed JSON raises")


# ----------------------------------------------------------------------- ui


def test_panel_focus_guard() -> None:
    """The panel must not close while a dropdown is open.

    This is a concrete regression: the dropdown takes focus when it opens, which
    fires the same `focus-out` that serves to close on a click outside. It needs
    an X server, so it is skipped when there is no display.
    """
    if not os.environ.get("DISPLAY"):
        return

    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    from .engine import ALL
    from .ui.panel import Panel

    class _Controller:
        def refresh_ui(self): pass
        def profile_value(self, name): return 50
        def sync(self): pass
        def open_settings(self): pass
        def apply_change(self, **kwargs): pass

    status = {
        "monitors": [{
            "key": "A:B:C", "label": "Mon", "bus": 4, "mode": "manual",
            "profile": None, "brightness": 50, "target": 50, "revert": None,
            "revert_at": None, "description": "Manual · 50%",
        }],
        "profiles": {
            "Night": {"kind": "static", "value": 20, "points": []},
            "Desk": {
                "kind": "dynamic",
                "value": 62,
                "points": [(7 * 60, 85), (23 * 60, 20)],
            },
        },
        "error": None,
    }

    panel = Panel(_Controller())
    panel.rebuild(status)
    panel.show_all()
    while Gtk.events_pending():
        Gtk.main_iteration()

    # Both kinds of profile get a button, and a scheduled one is labelled as
    # such rather than looking like a fixed value.
    buttons = panel._tabs[ALL]._profile_buttons
    check(set(buttons) == {"Night", "Desk"}, "both kinds of profile get a button")
    labels = []

    def collect(widget):
        if isinstance(widget, Gtk.Label):
            labels.append(widget.get_text())
        elif isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                collect(child)

    collect(buttons["Desk"])
    check(any("62%" in text and "sched" in text for text in labels),
          f"a scheduled profile shows its current value ({labels})")

    combo = panel._tabs[ALL]._revert_combo
    # GTK warns that the popup does not come from a real event; that is expected
    # when triggering it from a test and would only clutter the output.
    with open(os.devnull, "w") as devnull:
        saved = os.dup(2)
        os.dup2(devnull.fileno(), 2)
        try:
            combo.popup()
            while Gtk.events_pending():
                Gtk.main_iteration()
        finally:
            os.dup2(saved, 2)
            os.close(saved)

    check(panel._ignore_focus_out, "an open dropdown blocks the focus-based close")
    panel._on_focus_out()
    check(panel.get_visible(), "the panel stays open while the dropdown is showing")

    panel._clear_ignore_focus_out()
    check(not panel._ignore_focus_out, "the guard is released when the dropdown closes")
    panel.destroy()


def test_curve_geometry() -> None:
    """The arithmetic the editable graph does, without needing a display.

    Every drag and click goes through these two mappings, so they are worth
    pinning down on their own: a point has to come back to the pixel it was
    drawn at, or dragging would creep.
    """
    from .ui.curveview import Plot

    plot = Plot(400, 170)
    for minute in (0, 5, 420, 719, MINUTES_PER_DAY - 1):
        back = plot.minute_for(plot.x_for(minute))
        check(abs(back - minute) <= 2,
              f"minute {minute} survives the round trip to a pixel ({back})")
    for value in (0, 1, 50, 99, 100):
        back = plot.value_for(plot.y_for(value))
        check(abs(back - value) <= 1,
              f"{value}% survives the round trip to a pixel ({back})")

    check(plot.minute_for(-1000) == 0 and plot.minute_for(99999) == MINUTES_PER_DAY - 1,
          "a pointer outside the graph still maps into the day")
    check(plot.value_for(-1000) == 100 and plot.value_for(99999) == 0,
          "a pointer above or below the graph clamps to the range")
    check(plot.y_for(100) < plot.y_for(0), "brighter is drawn higher up")

    # Hit testing: what decides whether a click grabs a point or adds one.
    points = [(0, 50), (420, 85), (720, 20)]
    for index, (minute, value) in enumerate(points):
        found = plot.hit(points, plot.x_for(minute), plot.y_for(value))
        check(found == index, f"a click on point {index} finds it ({found})")
    check(plot.hit(points, plot.x_for(600), plot.y_for(0)) is None,
          "a click on empty space finds no point, so it adds one")
    near = plot.hit(points, plot.x_for(430), plot.y_for(84))
    check(near == 1, f"a click close to a point still grabs it ({near})")
    check(plot.hit([], 10.0, 10.0) is None, "an empty schedule has nothing to hit")

    # The names of the vertical markers: sunrise, sunset and now. Two that
    # would overprint go on separate rows instead.
    from .ui.curveview import stack_labels

    check(stack_labels([(0, 30), (100, 30), (200, 30)]) == [0, 0, 0],
          "labels that clear each other share one row")
    rows = stack_labels([(0, 30), (20, 30), (40, 30)])
    check(rows == [0, 1, 0], f"a label that would overlap drops a row ({rows})")
    check(stack_labels([(100, 30), (0, 30), (50, 30)]) == [0, 0, 0],
          "labels are laid out left to right, whatever order they come in")
    check(stack_labels([]) == [], "no markers, no rows")


def test_schedule_editor() -> None:
    """The schedule editor: the rows, the graph and what gets saved.

    The design is what makes this testable in one pass: the rows *are* the
    schedule, read in order, and a point cannot cross its neighbours. So there
    is no stale row to guard against, no duplicate time to reject and no
    warning dialog in the path at all.
    """
    if not os.environ.get("DISPLAY"):
        return

    from .ui.settings import SettingsWindow

    config = Config.load(Path(tempfile.mkdtemp()) / "c.json")
    config.set_profile_points("Desk", [(0, 50), (12 * 60, 50)])

    class _Engine:
        def now(self): return datetime(2026, 10, 9, 15, 30)
        def solar_minutes(self): return 6 * 60 + 19, 19 * 60 + 2

    class _Controller:
        def __init__(self):
            self.config, self.engine = config, _Engine()
            self.saves = self.reapplies = 0
        def status_snapshot(self):
            return {"monitors": [], "profiles": {}, "next_event": None}
        def save_config(self): self.saves += 1
        def reapply(self): self.reapplies += 1
        def refresh_ui(self): pass
        def profile_value(self, name): return 50

    controller = _Controller()
    window = SettingsWindow(controller)
    warnings: list[str] = []
    window._warn = warnings.append  # a real dialog would block the test

    window._selected_profile = "Desk"
    window.refresh()

    check(len(window._point_rows) == 2,
          f"the editor shows one row per point ({len(window._point_rows)})")
    check("Desk" in window._curves, "the selected profile gets a graph")

    hour_spin, minute_spin, value_spin = window._point_rows[1]
    check((hour_spin.get_value(), minute_spin.get_value()) == (12, 0),
          "the row shows its point's time")
    check(hour_spin.get_editable() and hour_spin.get_numeric(),
          "the time is typed as plain numbers, so there is no format to parse")

    # Moving a point, twice in a row. The second edit used to be the broken
    # one: the row's identity went stale as soon as its time changed.
    hour_spin.set_value(18)
    check(config.profile_points("Desk") == [(0, 50), (18 * 60, 50)],
          "moving a point saves it")
    hour_spin.set_value(20)
    check(config.profile_points("Desk") == [(0, 50), (20 * 60, 50)],
          "the same row can be moved again")
    minute_spin.set_value(30)
    check(config.profile_points("Desk") == [(0, 50), (20 * 60 + 30, 50)],
          "and its minute moves on its own")
    value_spin.set_value(30)
    check(config.profile_points("Desk") == [(0, 50), (20 * 60 + 30, 30)],
          "changing a brightness saves it")
    check(not warnings, f"ordinary edits warn about nothing ({warnings})")

    # Those four edits saved four times but have not touched the monitors yet:
    # a DDC write per click is what made holding a spin button lock the window
    # up. They settle into a single trip once the clicking stops.
    check(controller.saves >= 4, "every edit is saved as it happens")
    check(controller.reapplies == 0,
          f"no edit goes to the monitors on its own ({controller.reapplies})")
    window._flush_reapply()
    check(controller.reapplies == 1,
          f"a burst of edits reaches the monitors once ({controller.reapplies})")

    # A collision cannot be expressed: a point is held short of its neighbour.
    first_hour = window._point_rows[0][0]
    first_hour.set_value(22)
    check(config.profile_points("Desk") == [(20 * 60 + 29, 50), (20 * 60 + 30, 30)],
          f"a point stops one minute short of its neighbour "
          f"({config.profile_points('Desk')})")
    check(not warnings, "a point that cannot move further says nothing")

    # The graph: dragging previews into the rows without saving, and releasing
    # saves. A drag cannot add or remove points, so the rows stay put.
    config.set_profile_points("Desk", [(0, 50), (12 * 60, 50)])
    window._build_detail()
    curve = window._curves["Desk"]
    hour_spin, minute_spin, value_spin = window._point_rows[1]

    curve.emit("point-preview", 1, 14 * 60 + 35, 70)
    check((hour_spin.get_value(), minute_spin.get_value(), value_spin.get_value())
          == (14, 35, 70),
          "a drag in progress shows up in the row")
    check(config.profile_points("Desk") == [(0, 50), (12 * 60, 50)],
          "a drag in progress saves nothing")

    curve.emit("points-changed", [(0, 50), (14 * 60, 70)])
    check(config.profile_points("Desk") == [(0, 50), (14 * 60, 70)],
          "releasing the point saves it")

    # Adding and removing points, which is the case that does rebuild the rows.
    before = len(window._point_rows)
    window._on_add_point(None, "Desk")
    window._on_detail_idle()  # the rebuild is deferred; run it now
    check(len(window._point_rows) == before + 1,
          f"adding a point adds a row ({len(window._point_rows)})")
    check(len(config.profile_points("Desk")) == 3, "adding a point saves it")

    window._on_delete_point(None, "Desk", 0)
    window._on_detail_idle()
    check(len(config.profile_points("Desk")) == 2, "removing a point saves that too")
    check(not warnings, f"adding and removing points warns about nothing ({warnings})")

    # The floor: a schedule with no points would mean nothing.
    config.set_profile_points("Desk", [(9 * 60, 40)])
    window._build_detail()
    window._on_delete_point(None, "Desk", 0)
    check(config.profile_points("Desk") == [(9 * 60, 40)],
          "the last point of a schedule cannot be removed")
    check(len(warnings) == 1, f"and that is explained once ({warnings})")
    curve = window._curves["Desk"]
    curve._points = [(9 * 60, 40)]
    curve._remove(0)
    check(config.profile_points("Desk") == [(9 * 60, 40)],
          "the graph refuses to remove it either")

    # Switching kinds keeps the brightness the profile means right now.
    window._selected_profile = "Desk"
    config.set_profile_points("Desk", [(0, 80), (12 * 60, 80)])
    window._build_detail()
    window._on_kind_changed(_FakeCombo(0), "Desk")  # back to fixed
    check(config.profile_kind("Desk") == "static", "the profile becomes fixed")
    check(config.profile_value("Desk", datetime(2026, 10, 9, 15, 30)) == 80,
          "and keeps the brightness the schedule meant")

    window.destroy()


class _FakeCombo:
    """Just enough of a Gtk.ComboBoxText for the kind handler."""

    def __init__(self, index: int):
        self._index = index

    def get_active(self) -> int:
        return self._index


# --------------------------------------------------------------------- main


def main() -> int:
    # The corrupt-config test triggers a log.error on purpose; silencing it
    # avoids mistaking that expected output for a real failure.
    logging.disable(logging.CRITICAL)

    for name, test in [
        ("solar", test_solar),
        ("curve", test_curve),
        ("schedule", test_schedule),
        ("ddcutil", test_ddc_parsing),
        ("config", test_config),
        ("engine", test_engine),
        ("locking", test_apply_releases_the_lock),
        ("colour", test_color),
        ("warmth", test_temperature_engine),
        ("ipc", test_ipc_framing),
        ("ui", test_panel_focus_guard),
        ("geometry", test_curve_geometry),
        ("editor", test_schedule_editor),
    ]:
        before = len(_failures)
        test()
        status = "FAILED" if len(_failures) > before else "ok"
        print(f"  {name:10} {status}")

    print()
    if _failures:
        print(f"{len(_failures)} failure(s) out of {_passed + len(_failures)} checks:")
        for failure in _failures:
            print(f"  - {failure}")
        return 1
    print(f"All good: {_passed} checks.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
