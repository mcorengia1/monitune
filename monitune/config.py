"""Persistent configuration: loading, defaults and atomic saving."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

CONFIG_DIR = Path(
    os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
) / "monitune"
CONFIG_PATH = CONFIG_DIR / "config.json"

ZONE_TAB = Path("/usr/share/zoneinfo/zone.tab")

# How long a manual or profile change lasts before automatic mode resumes.
REVERT_NEVER = "never"
REVERT_NEXT_TRANSITION = "next_transition"

MODE_AUTO = "auto"
MODE_MANUAL = "manual"
MODE_PROFILE = "profile"

DEFAULTS: dict[str, Any] = {
    "version": 1,
    "location": {"lat": -34.6037, "lon": -58.3816, "tz": "America/Argentina/Buenos_Aires"},
    "transition_minutes": 60,
    "poll_seconds": 300,
    # How often the real brightness is read back from the monitor to catch
    # changes made behind our back (physical buttons, another tool, a panel that
    # reset itself). Reading costs a DDC round trip, so it is not done often.
    "verify_seconds": 1800,
    "tray": {"enabled": True, "scroll_step": 5, "scroll_target": "all"},
    "profiles": {"DayLight": 85, "Night": 20, "Movie": 8, "Full": 100},
    "defaults": {
        "revert": REVERT_NEXT_TRANSITION,
        "auto": {"min": 20, "max": 85},
    },
    "monitors": {},
}

# Collections that belong to the user, not to the defaults. They are taken
# verbatim from the stored config instead of being merged key by key: otherwise
# anything the user deleted (a profile, a monitor) would come back on the next
# start, because the defaults sit underneath.
USER_OWNED = ("profiles", "monitors")

MONITOR_DEFAULTS: dict[str, Any] = {
    "label": "",
    "mode": MODE_AUTO,
    "manual_value": 50,
    "profile": None,
    "revert": None,  # None = inherit from defaults.revert
    "revert_at": None,
    "auto": None,  # None = inherit from defaults.auto
    "last_bus": None,
    "last_applied": None,
}

# ISO 6709 as it appears in zone.tab: +-DDMM+-DDDMM or +-DDMMSS+-DDDMMSS
_RE_ISO6709 = re.compile(r"^([+-])(\d{2})(\d{2})(\d{2})?([+-])(\d{3})(\d{2})(\d{2})?$")


def _read_umask() -> int:
    """The process umask, read once at import.

    Reading it means setting it, so this happens while the program is still
    single-threaded rather than on every save.
    """
    current = os.umask(0o022)
    os.umask(current)
    return current


_UMASK = _read_umask()


def _umask() -> int:
    return _UMASK


def system_timezone() -> str:
    """The system timezone, falling back to the default if it cannot be read."""
    for path in (Path("/etc/timezone"),):
        try:
            value = path.read_text().strip()
            if value:
                return value
        except OSError:
            pass
    try:
        link = Path("/etc/localtime").resolve()
        parts = link.parts
        if "zoneinfo" in parts:
            return "/".join(parts[parts.index("zoneinfo") + 1 :])
    except OSError:
        pass
    return DEFAULTS["location"]["tz"]


def _parse_iso6709(value: str) -> tuple[float, float] | None:
    """Converts a zone.tab coordinate into decimal (latitude, longitude)."""
    match = _RE_ISO6709.match(value.strip())
    if not match:
        return None
    lat_sign, lat_d, lat_m, lat_s, lon_sign, lon_d, lon_m, lon_s = match.groups()
    lat = int(lat_d) + int(lat_m) / 60.0 + int(lat_s or 0) / 3600.0
    lon = int(lon_d) + int(lon_m) / 60.0 + int(lon_s or 0) / 3600.0
    return (
        -lat if lat_sign == "-" else lat,
        -lon if lon_sign == "-" else lon,
    )


def location_for_timezone(tz_name: str) -> tuple[float, float] | None:
    """Approximate coordinates for a timezone, read from zone.tab.

    tzdata already ships the latitude and longitude of every zone, so any user
    gets a sensible location without configuring anything or hitting the
    network. The precision is that of the zone's reference city, which is more
    than enough to compute sunrise and sunset.
    """
    try:
        for line in ZONE_TAB.read_text().splitlines():
            if line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) >= 3 and fields[2].strip() == tz_name:
                return _parse_iso6709(fields[1])
    except OSError:
        pass
    return None


def detected_location() -> dict[str, Any]:
    """Location inferred from the system, with Buenos Aires as a last resort."""
    tz_name = system_timezone()
    coords = location_for_timezone(tz_name)
    if coords is None:
        log.warning("Could not infer a location from %s; using the default", tz_name)
        return dict(DEFAULTS["location"])
    return {"lat": round(coords[0], 4), "lon": round(coords[1], 4), "tz": tz_name}


def _deep_merge(base: dict, override: dict) -> dict:
    """Merges `override` onto `base` without losing new keys from the defaults.

    This keeps an older config valid as options get added. The exception is
    `USER_OWNED`: those collections are replaced whole, never merged, so a
    deleted entry stays deleted. When the key is absent from `override`
    altogether the defaults still seed it, which is what a brand new config
    needs.
    """
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in USER_OWNED and isinstance(value, dict):
            result[key] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _complete_monitors(monitors: dict) -> dict:
    """Fills every stored monitor with the keys it is missing.

    `monitors` is taken verbatim by the merge, so this is what keeps an older
    entry valid as fields get added to `MONITOR_DEFAULTS`.
    """
    for key, entry in monitors.items():
        if not isinstance(entry, dict):
            log.warning("Ignoring the malformed entry for monitor %r", key)
            monitors[key] = copy.deepcopy(MONITOR_DEFAULTS)
            continue
        for field, default in MONITOR_DEFAULTS.items():
            entry.setdefault(field, copy.deepcopy(default))
    return monitors


class Config:
    """In-memory configuration, backed by a single JSON file."""

    def __init__(self, data: dict[str, Any], path: Path = CONFIG_PATH):
        self.data = data
        self.path = path
        # The worker thread mutates this while the GTK thread reads it (to
        # refresh the UI) and writes it (from Preferences). Every mutate-then-
        # save sequence has to hold this lock to be atomic as a whole.
        self.lock = threading.RLock()

    # ----------------------------------------------------------------- load

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        """Loads the config, creating the defaults if it is missing or corrupt."""
        defaults = copy.deepcopy(DEFAULTS)
        defaults["location"] = detected_location()

        try:
            raw = json.loads(path.read_text())
            if not isinstance(raw, dict):
                raise ValueError("the config is not a JSON object")
            data = _deep_merge(defaults, raw)
            _complete_monitors(data["monitors"])
            return cls(data, path)
        except FileNotFoundError:
            log.info("No previous config; creating a new one at %s", path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            # An unreadable config must not stop the app from starting.
            log.error("Invalid config (%s); falling back to the defaults", exc)
            cls._backup_broken(path)
        return cls(defaults, path)

    @staticmethod
    def _backup_broken(path: Path) -> None:
        """Keeps a corrupt config instead of silently overwriting it."""
        try:
            if path.exists():
                path.rename(path.with_suffix(".json.broken"))
        except OSError:
            pass

    # ----------------------------------------------------------------- save

    def save(self) -> None:
        """Atomic write: written aside, then swapped in one step.

        The temporary file gets a unique name because there are two writers (the
        worker thread and the Preferences window): a fixed name would have them
        writing over each other's half-finished file.
        """
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd, tmp_name = tempfile.mkstemp(
                    dir=self.path.parent, prefix=".config-", suffix=".tmp"
                )
            except OSError as exc:
                log.error("Could not save the configuration: %s", exc)
                return

            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w") as handle:
                    json.dump(self.data, handle, indent=2, ensure_ascii=False)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                # mkstemp creates the file 0600; the config is not a secret and
                # should follow the user's umask like the rest of their dotfiles.
                os.chmod(tmp, 0o644 & ~_umask())
                os.replace(tmp, self.path)
            except OSError as exc:
                log.error("Could not save the configuration: %s", exc)
                tmp.unlink(missing_ok=True)

    # -------------------------------------------------------------- accessors

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.data[key] = value

    @property
    def profiles(self) -> dict[str, int]:
        return self.data["profiles"]

    @property
    def monitors(self) -> dict[str, dict]:
        return self.data["monitors"]

    @property
    def default_revert(self) -> str:
        return self.data["defaults"]["revert"]

    def monitor(self, key: str, label: str = "") -> dict:
        """Stored state of a monitor, created from the defaults if it is new."""
        entry = self.monitors.get(key)
        if entry is None:
            entry = copy.deepcopy(MONITOR_DEFAULTS)
            entry["label"] = label
            entry["auto"] = copy.deepcopy(self.data["defaults"]["auto"])
            self.monitors[key] = entry
        elif label and not entry.get("label"):
            entry["label"] = label
        return entry

    def auto_range(self, key: str) -> tuple[int, int]:
        """Automatic mode (minimum, maximum) range for a monitor."""
        entry = self.monitor(key)
        auto = entry.get("auto") or self.data["defaults"]["auto"]
        return int(auto["min"]), int(auto["max"])

    def revert_policy(self, key: str) -> str:
        """Effective revert policy, resolving inheritance from the default."""
        return self.monitor(key).get("revert") or self.default_revert
