"""State engine: decides and applies the brightness of every monitor.

Every call in this module is blocking (they talk to hardware over I2C, ~0.4s
each). The daemon runs them on a dedicated worker so the interface never
freezes, and serializes them because two simultaneous DDC/CI conversations on
the same bus step on each other.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import color, ddc
from .config import (
    MODE_AUTO,
    MODE_MANUAL,
    MODE_PROFILE,
    PROFILE_DYNAMIC,
    PROFILE_STATIC,
    REVERT_NEVER,
    REVERT_NEXT_TRANSITION,
    Config,
)
from .curve import target_brightness
from .solar import next_event, solar_day

log = logging.getLogger(__name__)

ALL = "all"  # special target: apply to every monitor


class Engine:
    """The state of every monitor, and the operations that change it."""

    def __init__(self, config: Config):
        self.config = config
        self._monitors: list[ddc.Monitor] = []
        self._by_key: dict[str, ddc.Monitor] = {}
        self.last_error: str | None = None
        # Set when a decision changed the stored state on its own (not because
        # the user asked). Whoever finishes the operation persists it.
        self._dirty = False
        self._last_verify = 0.0
        self._color_error: str | None = None

    # ------------------------------------------------------------- location

    @property
    def tz(self):
        """The configured timezone, falling back to UTC if it is invalid."""
        name = self.config["location"]["tz"]
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            log.error("Unknown timezone %r; using UTC", name)
            return timezone.utc

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def solar_minutes(self) -> tuple[int | None, int | None]:
        """Today's sunrise and sunset, as minutes since midnight.

        Either can be None at polar latitudes, where the sun may not rise or
        set at all. Used to show where the light changes on a schedule graph.
        """
        location = self.config["location"]
        day = solar_day(self.now().date(), location["lat"], location["lon"], self.tz)
        return (
            None if day.sunrise is None else day.sunrise.hour * 60 + day.sunrise.minute,
            None if day.sunset is None else day.sunset.hour * 60 + day.sunset.minute,
        )

    # ------------------------------------------------------------ detection

    @property
    def monitors(self) -> list[ddc.Monitor]:
        return list(self._monitors)

    def sync(self) -> list[ddc.Monitor]:
        """Rescans the connected monitors and updates the cached buses.

        This is the panel's "sync" action, and also the recovery plan when a
        write fails.
        """
        with self.config.lock:
            # A monitor that ever answered keeps its place: see `ddc.detect`.
            known = frozenset(
                key for key, entry in self.config.monitors.items()
                if entry.get("last_bus") is not None
            )
        detected = ddc.detect(known=known)
        with self.config.lock:
            unprobed = [
                m for m in detected
                if self.config.monitor(m.key, m.label).get("color_supported") is None
            ]
        # Probed once per monitor and remembered: four reads cost over a second,
        # and whether a monitor has RGB gains does not change from day to day.
        probed = {m.key: ddc.supports_color(m.bus) for m in unprobed}

        with self.config.lock:
            # Assigned as a whole so a reader on the other thread always sees a
            # complete list, never one being filled in.
            self._monitors = detected
            self._by_key = {m.key: m for m in detected}

            for monitor in detected:
                entry = self.config.monitor(monitor.key, monitor.label)
                if entry.get("last_bus") != monitor.bus:
                    # The bus changed (cable, port, dock or reboot): the EDID
                    # identity is the same, so the stored state is kept.
                    log.info(
                        "%s is now on bus %s (was %s)",
                        monitor.key, monitor.bus, entry.get("last_bus"),
                    )
                    entry["last_bus"] = monitor.bus
                    entry["last_applied"] = None  # the real brightness is unknown
                    entry["last_temp"] = None
                if monitor.key in probed:
                    entry["color_supported"] = probed[monitor.key]
            self._dirty = False
            self.config.save()
        return self.monitors

    def ensure_detected(self) -> None:
        """Detects if there are no monitors yet (first run, or after a failure)."""
        if not self._monitors:
            self.sync()

    def _bus_for(self, key: str) -> int | None:
        monitor = self._by_key.get(key)
        if monitor:
            return monitor.bus
        return self.config.monitor(key).get("last_bus")

    # ------------------------------------------------------------ computation

    def target_for(self, key: str) -> int | None:
        """The brightness a monitor should have, given its current mode."""
        entry = self.config.monitor(key)
        mode = entry.get("mode", MODE_AUTO)

        if mode == MODE_MANUAL:
            return int(entry.get("manual_value", 50))

        if mode == MODE_PROFILE:
            name = entry.get("profile")
            # A dynamic profile resolves against the clock, so this is not a
            # constant: it is what makes a schedule move on its own.
            value = self.config.profile_value(name, self.now())
            if value is None:
                # The profile was deleted: fall back to automatic instead of
                # failing. The change has to be persisted, or the warning comes
                # back on every tick.
                log.warning("Profile %r no longer exists; %s returns to automatic", name, key)
                entry["mode"] = MODE_AUTO
                self._dirty = True
                return self.target_for(key)
            return int(value)

        low, high = self.config.auto_range(key)
        location = self.config["location"]
        return target_brightness(
            self.now(),
            location["lat"],
            location["lon"],
            self.tz,
            low,
            high,
            int(self.config["transition_minutes"]),
        )

    def temperature_for(self, key: str) -> int | None:
        """The colour temperature a monitor should have, in kelvin.

        None when warming is off for this monitor or it has no colour control,
        which tells the caller to leave its colour alone.
        """
        entry = self.config.monitor(key)
        enabled, day, night = self.config.temperature_settings(key)
        if not enabled or entry.get("color_supported") is not True:
            return None
        if entry.get("temp_mode") == MODE_MANUAL:
            return color.quantize(entry.get("temp_manual", color.NEUTRAL_K))
        return self.auto_temperature(key)

    def auto_temperature(self, key: str) -> int:
        """What following daylight would give right now, whatever the mode."""
        _enabled, day, night = self.config.temperature_settings(key)
        location = self.config["location"]
        return color.target_kelvin(
            self.now(),
            location["lat"],
            location["lon"],
            self.tz,
            night,
            day,
            int(self.config["transition_minutes"]),
        )

    # ---------------------------------------------------------- application

    def apply(self, key: str, force: bool = False) -> int | None:
        """Brings a monitor to its due colour temperature and brightness.

        Returns the applied brightness. The colour goes first because some
        monitors (a BenQ GW2283, for one) keep a brightness per colour preset:
        switching preset changes the brightness too, so it is written again.
        """
        switched = self._apply_temperature(key, force)
        color_error = self._color_error
        value = self._apply_brightness(key, force or switched)
        if color_error:
            # A successful brightness write clears the error; the colour's
            # failure still has to reach the panel.
            self.last_error = color_error
        return value

    def _apply_brightness(self, key: str, force: bool = False) -> int | None:
        """Writes the due brightness over DDC. Returns the applied value.

        If it has not changed since the last write nothing is sent: the I2C bus
        is slow, and rewriting the same value only wears out the monitor's
        EEPROM with no visible effect.
        """
        # The lock is taken around the bookkeeping and dropped for the write
        # itself. A DDC operation takes about 0.4 seconds, and whoever holds
        # this lock blocks everyone waiting on it: holding it across the write
        # froze the Preferences window for as long as the write ran.
        with self.config.lock:
            entry = self.config.monitor(key)
            target = self.target_for(key)
            if target is None:
                return None
            if not force and entry.get("last_applied") == target:
                return target
            bus = self._bus_for(key)

        if bus is None:
            self.sync()
            with self.config.lock:
                bus = self._bus_for(key)
            if bus is None:
                log.warning("Monitor %s was not found", key)
                return None

        try:
            ddc.set_brightness(bus, target)
        except ddc.DDCError as exc:
            # A failure suggests the cached bus went stale: re-detect and retry
            # once. This is exactly the case the requirements call for.
            log.info("Writing to bus %s failed (%s); re-detecting", bus, exc)
            try:
                self.sync()
                with self.config.lock:
                    bus = self._bus_for(key)
                if bus is None:
                    raise ddc.DDCError(f"{key} is no longer connected")
                ddc.set_brightness(bus, target)
            except ddc.DDCError as retry_exc:
                self.last_error = str(retry_exc)
                log.error("Could not set the brightness of %s: %s", key, retry_exc)
                with self.config.lock:
                    entry["last_applied"] = None
                return None

        self.last_error = None
        with self.config.lock:
            entry["last_applied"] = target
        return target

    def _apply_temperature(self, key: str, force: bool = False) -> bool:
        """Writes the due colour temperature over DDC.

        Returns True if the colour preset was switched, which the brightness
        has to know about. The lock covers the bookkeeping only and an
        unchanged value is not written again. A failed write is left for the
        next tick rather than re-detected: a monitor failing a colour write is
        usually busy, not gone, and a scan in that moment is what used to drop
        it from the list.
        """
        self._color_error = None
        with self.config.lock:
            entry = self.config.monitor(key)
            target = self.temperature_for(key)
            baseline = entry.get("color_baseline")
            releasing = target is None
            if releasing:
                if baseline is None:
                    return False  # we never touched this monitor's colour
                # Warming was turned off after we changed the colour: hand the
                # monitor back the way we found it, and stop owning it.
                target = color.NEUTRAL_K
            elif not force and entry.get("last_temp") == target:
                return False
            if target >= color.NEUTRAL_K and baseline is None:
                # Never warmed, so the monitor already shows its own neutral.
                entry["last_temp"] = target
                return False
            # Only a monitor we left warm is known to sit on the User preset.
            warm = entry.get("last_temp")
            on_user = warm is not None and warm < color.NEUTRAL_K
            bus = self._bus_for(key)

        if bus is None:
            return False

        try:
            baseline, switched = self._write_color(key, bus, target, baseline, on_user)
        except ddc.DDCError as exc:
            self.last_error = self._color_error = str(exc)
            log.error("Could not set the colour temperature of %s: %s", key, exc)
            with self.config.lock:
                # Unknown now, including which preset it is on: the next
                # attempt reads it again, and the brightness is rewritten in
                # case a preset switch did go through.
                entry["last_temp"] = None
                entry["last_applied"] = None
            return True

        with self.config.lock:
            if releasing:
                entry["color_baseline"] = None
                entry["last_temp"] = None
            else:
                entry["color_baseline"] = baseline
                entry["last_temp"] = target
            # The baseline is the only record of the monitor's own neutral, so
            # it has to reach disk even when nobody asked for a save.
            self._dirty = True
        return switched

    def _write_color(
        self, key: str, bus: int, target: int, baseline: dict | None,
        on_user: bool = False,
    ) -> tuple[dict, bool]:
        """Calibrates if needed, then writes `target`.

        Returns the baseline and whether the colour preset was switched.

        The calibration is stored on the entry the moment it is read, before
        any write: if a write then fails halfway, the retry must not mistake
        the half-warmed monitor for its neutral.

        `on_user` says the monitor is known to be on the User preset already,
        which saves reading it on every step of the evening ramp. Otherwise
        the preset is read, never assumed: selecting a preset the monitor is
        already on, or passing through the User one on the way to neutral, is
        a visible flash of a different white.
        """
        current = ddc.PRESET_USER1 if on_user else None
        if baseline is None:
            current = ddc.get_color_preset(bus)
            red, green, blue = ddc.get_gains(bus)
            baseline = {"preset": current, "r": red, "g": green, "b": blue}
            log.info("%s: colour baseline is preset 0x%02x, gains %s/%s/%s",
                     key, current, red, green, blue)
            with self.config.lock:
                self.config.monitor(key)["color_baseline"] = baseline
        if current is None:
            current = ddc.get_color_preset(bus)

        if target < color.NEUTRAL_K:
            switched = current != ddc.PRESET_USER1
            if switched:
                ddc.set_color_preset(bus, ddc.PRESET_USER1)
            ddc.set_gains(bus, *color.gains_for(target, baseline))
            return baseline, switched

        if current != ddc.PRESET_USER1:
            # Already off the User preset: on its own neutral, or on one picked
            # from the monitor's menu. Either way there is nothing of ours to
            # undo.
            return baseline, False

        # Back to neutral. The User preset gets its own gains back first: the
        # monitors report those gains whichever preset is selected, so leaving
        # them warm would hand the next calibration a warm "neutral".
        ddc.set_gains(bus, baseline["r"], baseline["g"], baseline["b"])
        if baseline["preset"] == ddc.PRESET_USER1:
            return baseline, False
        ddc.set_color_preset(bus, baseline["preset"])
        return baseline, True

    def apply_all(self, force: bool = False) -> dict[str, int | None]:
        """Applies the brightness to every known monitor.

        Each monitor takes the lock for its own bookkeeping, so this does not
        hold it across the whole round of writes: with two monitors that was
        close to a second of everyone else being blocked.
        """
        self.ensure_detected()
        result = {m.key: self.apply(m.key, force) for m in self.monitors}
        with self.config.lock:
            self._save_if_dirty()
        return result

    def _save_if_dirty(self) -> None:
        """Persists state the engine changed by itself, if there is any."""
        if self._dirty:
            self._dirty = False
            self.config.save()

    # --------------------------------------------------------- verification

    def invalidate_applied(self) -> None:
        """Forgets what we believe the monitors are showing.

        Used when the brightness may have changed without us: after a resume,
        or when a monitor came back from standby. The next apply then writes
        unconditionally instead of short-circuiting on an equal target.
        """
        with self.config.lock:
            for entry in self.config.monitors.values():
                entry["last_applied"] = None
                entry["last_temp"] = None

    def verify(self) -> None:
        """Reads the real brightness back and corrects our belief of it.

        `apply` skips the write when the target equals `last_applied`, which is
        what keeps the I2C bus quiet. The cost is that any change made behind
        our back (the monitor's own buttons, another tool, a panel that reset
        itself on power loss) would never be corrected, because the stored
        value still looks right. This is the periodic reality check.
        """
        for monitor in self.monitors:
            entry = self.config.monitor(monitor.key, monitor.label)
            believed = entry.get("last_applied")
            if believed is None:
                continue  # nothing to contradict
            try:
                actual = ddc.get_brightness(monitor.bus)
            except ddc.DDCError as exc:
                log.debug("Could not read %s back: %s", monitor.key, exc)
                continue
            # ddcutil reports a raw value scaled to the monitor's own maximum,
            # so a rounding difference of one is noise, not a real change.
            if abs(actual - believed) > 1:
                log.info(
                    "%s is at %s%%, not the %s%% we set; correcting",
                    monitor.key, actual, believed,
                )
                entry["last_applied"] = None

    # ------------------------------------------------------------ UI changes

    def _resolve_keys(self, target: str) -> list[str]:
        """Expands 'all' into the real monitor list; otherwise it is one key."""
        if target == ALL:
            self.ensure_detected()
            return [m.key for m in self._monitors]
        return [target]

    def _schedule_revert(
        self, key: str, revert: str | None, field: str = "revert_at"
    ) -> None:
        """Decides whether the monitor returns to automatic on its own, and when.

        `field` is the deadline being set: "revert_at" for the brightness,
        "temp_revert_at" for the colour temperature.
        """
        entry = self.config.monitor(key)
        policy = revert or self.config.revert_policy(key)

        if field == "revert_at" and revert is None and entry.get("mode") == MODE_PROFILE:
            if self.config.profile_kind(entry.get("profile")) == PROFILE_DYNAMIC:
                # A dynamic profile already follows a schedule of its own.
                # Dropping it at the next sunrise would undo the very thing the
                # user asked for, so unless they said otherwise, it stays.
                policy = REVERT_NEVER

        if policy != REVERT_NEXT_TRANSITION:
            entry[field] = None
            return

        location = self.config["location"]
        event = next_event(self.now(), location["lat"], location["lon"], self.tz)
        # At polar latitudes there may be no next transition; the change then
        # stays put, which is the safe alternative.
        entry[field] = event.timestamp() if event else None

    def set_manual(self, target: str, value: int, revert: str | None = None) -> None:
        """Pins a one-off manual brightness."""
        value = max(0, min(100, int(value)))
        with self.config.lock:
            for key in self._resolve_keys(target):
                entry = self.config.monitor(key)
                entry["mode"] = MODE_MANUAL
                entry["manual_value"] = value
                self._schedule_revert(key, revert)
                self.apply(key)
            self._dirty = False
            self.config.save()

    def set_profile(self, target: str, name: str, revert: str | None = None) -> None:
        """Applies a saved profile."""
        if name not in self.config.profiles:
            raise KeyError(f"Profile {name!r} does not exist")
        with self.config.lock:
            for key in self._resolve_keys(target):
                entry = self.config.monitor(key)
                entry["mode"] = MODE_PROFILE
                entry["profile"] = name
                self._schedule_revert(key, revert)
                self.apply(key)
            self._dirty = False
            self.config.save()

    def set_auto(self, target: str) -> None:
        """Returns the monitor to automatic mode."""
        with self.config.lock:
            for key in self._resolve_keys(target):
                entry = self.config.monitor(key)
                entry["mode"] = MODE_AUTO
                entry["revert_at"] = None
                self.apply(key)
            self._dirty = False
            self.config.save()

    def set_temperature(self, target: str, kelvin: int, revert: str | None = None) -> None:
        """Pins a one-off colour temperature, honouring the revert policy."""
        kelvin = color.quantize(kelvin)
        with self.config.lock:
            for key in self._resolve_keys(target):
                entry = self.config.monitor(key)
                entry["temp_mode"] = MODE_MANUAL
                entry["temp_manual"] = kelvin
                self._schedule_revert(key, revert, "temp_revert_at")
                self.apply(key)
            self._dirty = False
            self.config.save()

    def set_temperature_auto(self, target: str) -> None:
        """Returns the colour temperature to following daylight."""
        with self.config.lock:
            for key in self._resolve_keys(target):
                entry = self.config.monitor(key)
                entry["temp_mode"] = MODE_AUTO
                entry["temp_revert_at"] = None
                self.apply(key)
            self._dirty = False
            self.config.save()

    def reset_color_calibration(self, key: str) -> None:
        """Forgets a monitor's colour baseline and probes it again.

        For when the colours were changed from the monitor's own menu: the
        stored neutral no longer matches, and warming from it would undo them.
        The monitor is put back on its old neutral first, so what gets read
        next time is not a colour we set.
        """
        with self.config.lock:
            entry = self.config.monitor(key)
            baseline = entry.get("color_baseline")
            bus = self._bus_for(key)
        if baseline is not None and bus is not None:
            try:
                self._write_color(key, bus, color.NEUTRAL_K, baseline)
            except ddc.DDCError as exc:
                log.warning("Could not restore the colour of %s: %s", key, exc)
        supported = ddc.supports_color(bus) if bus is not None else None
        with self.config.lock:
            entry["color_baseline"] = None
            entry["last_temp"] = None
            entry["color_supported"] = supported
            self._dirty = False
            self.config.save()
        self.apply(key, force=True)
        with self.config.lock:
            self._save_if_dirty()

    def adjust(self, target: str, delta: int, revert: str | None = None) -> int | None:
        """Raises or lowers the brightness relatively (scrolling over the icon).

        It counts as a manual change, so it honours the revert policy like any
        other one-off adjustment.
        """
        keys = self._resolve_keys(target)
        if not keys:
            return None
        # With several monitors the first one is the baseline, so they move
        # together instead of drifting apart with every scroll.
        base = self.current_value(keys[0])
        if base is None:
            base = self.target_for(keys[0]) or 50
        value = max(0, min(100, base + delta))
        self.set_manual(target, value, revert)
        return value

    def current_value(self, key: str) -> int | None:
        """The last applied brightness, if it is known."""
        return self.config.monitor(key).get("last_applied")

    # ------------------------------------------------------------- scheduler

    def tick(self) -> None:
        """Periodic step: processes pending reverts and refreshes automatic mode."""
        self.ensure_detected()
        now_ts = time.time()

        interval = int(self.config["verify_seconds"])
        if interval > 0 and now_ts - self._last_verify >= interval:
            self._last_verify = now_ts
            self.verify()

        with self.config.lock:
            for monitor in self.monitors:
                entry = self.config.monitor(monitor.key, monitor.label)
                revert_at = entry.get("revert_at")
                if revert_at and now_ts >= revert_at:
                    log.info("%s returns to automatic (solar transition)", monitor.key)
                    entry["mode"] = MODE_AUTO
                    entry["revert_at"] = None
                    self._dirty = True
                temp_revert_at = entry.get("temp_revert_at")
                if temp_revert_at and now_ts >= temp_revert_at:
                    log.info("%s's colour returns to automatic", monitor.key)
                    entry["temp_mode"] = MODE_AUTO
                    entry["temp_revert_at"] = None
                    self._dirty = True

        self.apply_all()  # persists anything the steps above changed

    # ----------------------------------------------------------------- state

    def describe(self, key: str) -> str:
        """Short description of a monitor's mode, for the header."""
        entry = self.config.monitor(key)
        mode = entry.get("mode", MODE_AUTO)
        value = self.current_value(key)
        suffix = f" · {value}%" if value is not None else ""
        warmth = entry.get("last_temp")
        if warmth is not None and warmth < color.NEUTRAL_K:
            suffix += f" · {warmth} K"
        if mode == MODE_AUTO:
            return f"Automatic{suffix}"
        if mode == MODE_PROFILE:
            name = entry.get("profile")
            if self.config.profile_kind(name) == PROFILE_DYNAMIC:
                return f"Profile {name} · scheduled{suffix}"
            return f"Profile {name}{suffix}"
        return f"Manual{suffix}"

    def profiles_snapshot(self) -> dict[str, dict]:
        """Every profile with the value it means right now.

        Resolved here, once, so the panel, the tray icon and the CLI all render
        the same number without each recomputing a schedule.
        """
        now = self.now()
        snapshot = {}
        for name in self.config.profiles:
            entry = self.config.profile(name) or {}
            snapshot[name] = {
                "kind": entry.get("kind", PROFILE_STATIC),
                "value": self.config.profile_value(name, now),
                "points": self.config.profile_points(name),
            }
        return snapshot

    def status(self) -> dict:
        """The full state, for the CLI and the interface.

        Called from the GTK thread while the worker may be replacing the monitor
        list, so it iterates the copy the property hands out.
        """
        monitors = []
        for monitor in self.monitors:
            entry = self.config.monitor(monitor.key, monitor.label)
            revert_at = entry.get("revert_at")
            monitors.append(
                {
                    "key": monitor.key,
                    "label": monitor.label,
                    "bus": monitor.bus,
                    "mode": entry.get("mode"),
                    "profile": entry.get("profile"),
                    "brightness": self.current_value(monitor.key),
                    "target": self.target_for(monitor.key),
                    "revert": self.config.revert_policy(monitor.key),
                    "revert_at": (
                        datetime.fromtimestamp(revert_at, self.tz).isoformat()
                        if revert_at
                        else None
                    ),
                    "description": self.describe(monitor.key),
                    "temp_enabled": self.config.temperature_settings(monitor.key)[0],
                    "temp_supported": entry.get("color_supported") is True,
                    "temp_mode": entry.get("temp_mode", MODE_AUTO),
                    "temperature": entry.get("last_temp"),
                    "temp_target": self.temperature_for(monitor.key),
                    "temp_auto": self.auto_temperature(monitor.key),
                }
            )

        location = self.config["location"]
        event = next_event(self.now(), location["lat"], location["lon"], self.tz)
        return {
            "monitors": monitors,
            "profiles": self.profiles_snapshot(),
            "location": dict(location),
            "next_event": event.isoformat() if event else None,
            "error": self.last_error,
        }
