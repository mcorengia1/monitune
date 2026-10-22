"""Colour temperature: from a number of kelvin to the monitor's RGB gains.

Warming the screen happens in the monitor itself, like the brightness: its red,
green and blue gains (VCP 0x16, 0x18, 0x1A) are lowered from wherever they sat
before we touched them. Three ideas hold this module together:

1. **Neutral is the monitor's own white.** 6500 K means "the gains the monitor
   had", not some absolute value: one monitor ships at 100/100/100, another at
   50/50/50. Every warmer temperature is a fraction of that baseline.

2. **Only warmer, never cooler.** Red stays at its baseline and green and blue
   come down. Raising a gain past the baseline would clip on monitors already
   at their maximum, and the point of the feature is less blue light.

3. **Kelvin come in steps.** The automatic curve produces a new number every
   few minutes; rounding it to `K_STEP` keeps the I2C bus quiet between
   visible changes.

This module knows nothing about ddcutil or GTK, so it is testable on its own.
"""

from __future__ import annotations

import math
from datetime import datetime

from .curve import target_brightness

NEUTRAL_K = 6500
WARMEST_K = 2700
K_STEP = 100


def quantize(kelvin: int | float) -> int:
    """Rounds to the nearest step and clamps to the supported range."""
    stepped = int(round(float(kelvin) / K_STEP)) * K_STEP
    return max(WARMEST_K, min(NEUTRAL_K, stepped))


def _blackbody(kelvin: float) -> tuple[float, float, float]:
    """Approximate sRGB colour of a black body, each channel 0-255.

    Tanner Helland's fit to the CIE data. It is not colorimetry, but it is
    smooth and monotonic across the range used here, which is what matters
    when the result only scales a monitor's gains.
    """
    t = kelvin / 100.0
    if t <= 66:
        red = 255.0
        green = 99.4708025861 * math.log(t) - 161.1195681661
    else:
        red = 329.698727446 * (t - 60) ** -0.1332047592
        green = 288.1221695283 * (t - 60) ** -0.0755148492
    if t >= 66:
        blue = 255.0
    elif t <= 19:
        blue = 0.0
    else:
        blue = 138.5177312231 * math.log(t - 10) - 305.0447927307
    return red, green, blue


_NEUTRAL_RGB = _blackbody(NEUTRAL_K)


def kelvin_to_multipliers(kelvin: int | float) -> tuple[float, float, float]:
    """How much of each channel's baseline a temperature keeps, 0-1.

    Normalized so `NEUTRAL_K` is exactly (1, 1, 1): neutral has to mean the
    monitor untouched, not "almost".
    """
    kelvin = max(WARMEST_K, min(NEUTRAL_K, float(kelvin)))
    if kelvin >= NEUTRAL_K:
        return 1.0, 1.0, 1.0
    rgb = _blackbody(kelvin)
    return tuple(  # type: ignore[return-value]
        max(0.0, min(1.0, channel / neutral))
        for channel, neutral in zip(rgb, _NEUTRAL_RGB)
    )


def gains_for(kelvin: int | float, baseline: dict) -> tuple[int, int, int]:
    """The (red, green, blue) gains to write for `kelvin` on a monitor.

    `baseline` is the monitor's calibration: its neutral gains under "r", "g"
    and "b".
    """
    multipliers = kelvin_to_multipliers(kelvin)
    return tuple(  # type: ignore[return-value]
        max(0, int(round(int(baseline[channel]) * factor)))
        for channel, factor in zip(("r", "g", "b"), multipliers)
    )


def target_kelvin(
    now: datetime,
    lat: float,
    lon: float,
    tz,
    night_k: int,
    day_k: int,
    transition_minutes: int,
) -> int:
    """Automatic mode temperature for the instant `now`.

    The same curve as the brightness — `day_k` by day, `night_k` at night and a
    smooth ramp around sunrise and sunset — so the screen warms up and dims
    down together.
    """
    value = target_brightness(
        now, lat, lon, tz, int(night_k), int(day_k), int(transition_minutes)
    )
    return quantize(value)
