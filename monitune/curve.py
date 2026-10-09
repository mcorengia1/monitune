"""Automatic mode target brightness, derived from solar time."""

from __future__ import annotations

from datetime import datetime

from .solar import events_around

# Floor for the transition half-width. Below this the change reads as a jump
# and stops being meaningfully a transition.
MIN_TRANSITION_MINUTES = 1


def smoothstep(x: float) -> float:
    """Smooth 3x^2-2x^3 interpolation, clamped to [0, 1].

    Used instead of linear interpolation because its derivative is zero at both
    ends, so there is no visible kink entering or leaving the ramp.
    """
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    return x * x * (3.0 - 2.0 * x)


def target_brightness(
    now: datetime,
    lat: float,
    lon: float,
    tz,
    lo: int,
    hi: int,
    transition_minutes: int,
) -> int:
    """Target brightness (integer 0-100) for the instant `now`.

    `lo` is the night brightness and `hi` the daytime one. The transition lasts
    `transition_minutes` on each side of every solar event.
    """
    lo, hi = min(lo, hi), max(lo, hi)
    half_width = max(MIN_TRANSITION_MINUTES, transition_minutes) * 60.0

    events = events_around(now, lat, lon, tz)
    if not events:
        # Polar latitude: no events, so the sun's position decides.
        from .solar import solar_day

        day = solar_day(now.astimezone(tz).date(), lat, lon, tz)
        return hi if day.always_day else lo

    # Nearest event: if we are inside its window, its ramp wins.
    nearest = min(events, key=lambda e: abs((e.time - now).total_seconds()))
    delta = (now - nearest.time).total_seconds()

    if abs(delta) <= half_width:
        # progress from 0 (start of the ramp) to 1 (end)
        progress = smoothstep((delta + half_width) / (2.0 * half_width))
        if nearest.kind == "sunrise":
            value = lo + (hi - lo) * progress
        else:
            value = hi - (hi - lo) * progress
        return int(round(value))

    # Outside every ramp: plateau. The last event that happened decides day or night.
    past = [e for e in events if e.time <= now]
    if past:
        is_day = past[-1].kind == "sunrise"
    else:
        # `now` precedes every event in the window: the first one coming tells
        # us what we were in (if sunrise is next, it is night).
        is_day = events[0].kind == "sunset"
    return hi if is_day else lo
