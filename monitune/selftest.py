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

from .config import SCHEMA_VERSION, Config, _parse_iso6709, location_for_timezone
from .curve import smoothstep, target_brightness
from .ddc import parse_detect, parse_vcp, _clean_stderr
from .engine import Engine
from .ipc import take_request
from .schedule import (
    MINUTES_PER_DAY,
    format_time,
    normalize_points,
    parse_time,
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

    # The permission noise ddcutil always prints is not an error.
    noisy = (
        "Device /dev/i2c-6 is not readable and writable.  Error = EACCES(13)\n"
        "Devices possibly used for DDC/CI communication cannot be opened: /dev/i2c-6\n"
        "See https://www.ddcutil.com/i2c_permissions\n"
    )
    check(_clean_stderr(noisy) == "", "the permission noise is discarded")
    check(_clean_stderr(noisy + "Bus /dev/i2c-99 not found") == "Bus /dev/i2c-99 not found",
          "a real error survives the filter")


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


def test_schedule_editor() -> None:
    """Editing a schedule point, which fires its handler more than once.

    The time entry is connected to both "activate" and "focus-out-event", so
    one edit runs the handler twice, and a modal warning delivers a further
    focus-out while it is up. Both used to misfire: the second pass found the
    time it had just written and reported a collision with itself, and a real
    collision stacked dialogs without end.
    """
    if not os.environ.get("DISPLAY"):
        return

    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    from .ui.settings import SettingsWindow

    config = Config.load(Path(tempfile.mkdtemp()) / "c.json")
    config.set_profile_points("Desk", [(0, 50), (12 * 60, 50)])

    class _Engine:
        def now(self): return datetime(2026, 10, 9, 15, 30)

    class _Controller:
        def __init__(self):
            self.config, self.engine = config, _Engine()
        def status_snapshot(self):
            return {"monitors": [], "profiles": {}, "next_event": None}
        def save_config(self): pass
        def reapply(self): pass
        def refresh_ui(self): pass
        def profile_value(self, name): return 50

    window = SettingsWindow(_Controller())
    warnings: list[str] = []
    # A real dialog would block; what matters is how often it is raised, and
    # that the focus-out it causes does not raise another.
    window._warn = lambda message: (
        warnings.append(message),
        window._on_point_time(field, "Desk", 12 * 60),
    ) and None

    window._expanded.add("Desk")
    window.refresh()

    def find_entries(widget, found):
        if isinstance(widget, Gtk.Entry):
            found.append(widget)
        elif isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                find_entries(child, found)
        return found

    fields = [e for e in find_entries(window._profiles_page, []) if ":" in e.get_text()]
    check(len(fields) == 2, f"the schedule editor shows one row per point ({len(fields)})")
    field = fields[-1]  # the 12:00 row

    # Moving a point: the handler runs twice for the one edit.
    field.set_text("18:00")
    window._on_point_time(field, "Desk", 12 * 60)  # activate
    window._on_point_time(field, "Desk", 12 * 60)  # focus-out, same stale minute
    check(config.profile_points("Desk") == [(0, 50), (18 * 60, 50)],
          "a point moves to the time that was typed")
    check(not warnings, f"moving a point warns about nothing ({warnings})")

    # A genuine collision: one complaint, nothing changed, the old time back.
    field.set_text("00:00")
    window._on_point_time(field, "Desk", 18 * 60)
    check(len(warnings) == 1, f"a real collision warns exactly once ({len(warnings)})")
    check(config.profile_points("Desk") == [(0, 50), (18 * 60, 50)],
          "a rejected time leaves the schedule alone")
    check(field.get_text() == "18:00", "a rejected time is put back in the field")

    # An unparseable time is refused the same way.
    warnings.clear()
    field.set_text("25:99")
    window._on_point_time(field, "Desk", 18 * 60)
    check(len(warnings) == 1, f"an invalid time warns exactly once ({len(warnings)})")
    check(field.get_text() == "18:00", "an invalid time is put back too")

    # A row left over from an earlier layout must not resurrect its point.
    warnings.clear()
    window._on_point_time(field, "Desk", 7 * 60)  # no point at 07:00 any more
    check(not warnings and config.profile_points("Desk") == [(0, 50), (18 * 60, 50)],
          "a stale row does nothing at all")

    window.destroy()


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
        ("ipc", test_ipc_framing),
        ("ui", test_panel_focus_guard),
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
