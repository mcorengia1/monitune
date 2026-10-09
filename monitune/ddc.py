"""DDC/CI layer: wraps `ddcutil` to read and write brightness.

Two ideas hold this module together:

1. **A monitor's identity is its EDID** (manufacturer:model:serial), not its bus
   number. The bus changes when a cable moves, a port or dock changes, or even
   across reboots; the EDID string does not.

2. **The bus is cached anyway, for speed.** Operating with `--bus N` takes
   ~0.37s against ~0.92s for `--display N` or `--sn`, which force a full scan of
   every bus. The cached bus is used and, if it fails, detection runs again.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass

log = logging.getLogger(__name__)

DDCUTIL = "ddcutil"
VCP_BRIGHTNESS = "10"

# A sleeping or half-connected monitor may never answer; without this ceiling a
# single call would stall the whole queue.
CALL_TIMEOUT = 10

# Expected stderr noise from I2C buses without permissions (typically GPU buses
# with no monitor behind them). Not a real error.
_STDERR_NOISE = re.compile(
    r"not readable|cannot be opened|ddcutil\.com|^\s*$", re.IGNORECASE
)

_RE_BUS = re.compile(r"/dev/i2c-(\d+)")
_RE_MONITOR = re.compile(r"^\s*Monitor:\s*(.*?)\s*$")
_RE_CONNECTOR = re.compile(r"^\s*DRM connector:\s*(\S+)")
_RE_VCP = re.compile(r"^VCP\s+(\S+)\s+(\S+)\s+(\d+)\s+(\d+)")


class DDCError(Exception):
    """A DDC/CI operation failed."""


@dataclass(frozen=True)
class Monitor:
    """A detected monitor, identified by its EDID."""

    key: str  # "BNQ:BenQ GW2283:XAL01040019" — stable identity
    mfg: str
    model: str
    serial: str
    bus: int
    connector: str = ""

    @property
    def label(self) -> str:
        """Human-readable name for the interface."""
        return self.model or self.key


def _clean_stderr(text: str) -> str:
    """Drops the permission warnings ddcutil always emits."""
    return "\n".join(
        line for line in text.splitlines() if not _STDERR_NOISE.search(line)
    ).strip()


def _run(args: list[str], timeout: int = CALL_TIMEOUT) -> str:
    """Runs ddcutil and returns stdout, or raises DDCError."""
    try:
        proc = subprocess.run(
            [DDCUTIL, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise DDCError(
            "'ddcutil' was not found. Install it with: sudo apt install ddcutil"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DDCError(f"ddcutil did not answer within {timeout}s ({' '.join(args)})") from exc

    if proc.returncode != 0:
        detail = _clean_stderr(proc.stderr) or _clean_stderr(proc.stdout) or "unknown error"
        raise DDCError(detail)
    return proc.stdout


def is_available() -> bool:
    """True if the ddcutil binary is present."""
    try:
        _run(["--version"], timeout=5)
        return True
    except DDCError:
        return False


def parse_detect(output: str) -> list[Monitor]:
    """Turns the output of `ddcutil detect --brief` into Monitor objects.

    Kept separate from execution so it can be tested without hardware.
    """
    monitors: list[Monitor] = []
    bus: int | None = None
    connector = ""

    for line in output.splitlines():
        if line.startswith("Display") or line.startswith("Invalid"):
            bus, connector = None, ""
            continue

        if "I2C bus:" in line:
            match = _RE_BUS.search(line)
            if match:
                bus = int(match.group(1))
            continue

        match = _RE_CONNECTOR.match(line)
        if match:
            connector = match.group(1)
            continue

        match = _RE_MONITOR.match(line)
        if match and bus is not None:
            key = match.group(1)
            parts = key.split(":")
            # An EDID may carry empty fields; pad so nothing breaks.
            mfg, model, serial = (parts + ["", "", ""])[:3]
            monitors.append(
                Monitor(
                    key=key,
                    mfg=mfg,
                    model=model or f"Monitor {bus}",
                    serial=serial,
                    bus=bus,
                    connector=connector,
                )
            )
            bus, connector = None, ""

    return monitors


def detect(probe: bool = True) -> list[Monitor]:
    """Scans every I2C bus and returns the controllable monitors.

    With `probe=True` any monitor that does not answer VCP 0x10 is dropped: not
    every monitor supports brightness over DDC/CI, and probing it directly is
    faster and more reliable than reading its capabilities string.
    """
    monitors = parse_detect(_run(["detect", "--brief"], timeout=30))
    if not probe:
        return monitors

    usable = []
    for monitor in monitors:
        try:
            get_brightness(monitor.bus)
            usable.append(monitor)
        except DDCError as exc:
            log.warning("%s does not support brightness over DDC/CI: %s", monitor.key, exc)
    return usable


def parse_vcp(output: str) -> tuple[int, int]:
    """Extracts (current value, maximum value) from `getvcp --brief`.

    The format is `VCP 10 C 45 100`.
    """
    for line in output.splitlines():
        match = _RE_VCP.match(line.strip())
        if match:
            return int(match.group(3)), int(match.group(4))
    raise DDCError(f"Could not interpret ddcutil's answer: {output!r}")


def get_brightness(bus: int) -> int:
    """Current brightness of the monitor on `bus`, normalized to 0-100."""
    current, maximum = parse_vcp(
        _run(["--bus", str(bus), "getvcp", VCP_BRIGHTNESS, "--brief"])
    )
    if maximum <= 0:
        raise DDCError(f"The monitor on bus {bus} reported an invalid maximum")
    return round(current * 100 / maximum)


def set_brightness(bus: int, value: int) -> None:
    """Sets the brightness (0-100) of the monitor on `bus`.

    Uses `--noverify` to skip the confirmation read-back: it saves roughly 40%
    of the time, and the caller verifies for real when it matters.
    """
    value = max(0, min(100, int(value)))
    _run(["--bus", str(bus), "--noverify", "setvcp", VCP_BRIGHTNESS, str(value)])
