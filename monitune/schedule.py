"""Hour-by-hour brightness schedules, for dynamic profiles.

A schedule is a handful of points — "at 07:00 be at 85%" — and the brightness
between them is interpolated. Three ideas hold it together:

1. **The day is a circle.** The segment between the last point and the first one
   crosses midnight. With `23:00 → 20%` and `07:00 → 85%`, the ramp runs through
   the night instead of jumping at 00:00.

2. **The ramp is smooth**, reusing `curve.smoothstep`: the same no-visible-kink
   interpolation the solar mode uses, for the same reason.

3. **Points are few by choice.** Four points describe a usable day; anyone who
   wants control hour by hour just adds twenty-four of them.

This module knows nothing about monitors, GTK or the sun, so it is testable on
its own.
"""

from __future__ import annotations

import logging

from .curve import smoothstep

log = logging.getLogger(__name__)

MINUTES_PER_DAY = 24 * 60

# The grid the editor moves a point on: dragging and the arrow keys both
# work in five-minute steps, fine enough to place a ramp and coarse enough
# that a point lands where it looked like it would.
MINUTE_STEP = 5

PROFILE_STATIC = "static"
PROFILE_DYNAMIC = "dynamic"


def parse_time(text: str) -> int:
    """"HH:MM" to minutes since midnight. Raises ValueError if it is not one."""
    parts = str(text).strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"{text!r} is not a time of day in HH:MM form")
    try:
        hours, minutes = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValueError(f"{text!r} is not a time of day in HH:MM form") from None
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise ValueError(f"{text!r} is not a valid time of day")
    return hours * 60 + minutes


def format_time(minute: int) -> str:
    """Minutes since midnight back to "HH:MM"."""
    minute = int(minute) % MINUTES_PER_DAY
    return f"{minute // 60:02d}:{minute % 60:02d}"


def minute_of_day(moment) -> int:
    """The minute of the day of a datetime, seconds included as a fraction.

    Returned as an int because the schedule has minute resolution; the seconds
    only matter for deciding which minute we are in.
    """
    return moment.hour * 60 + moment.minute


def normalize_points(points) -> list[tuple[int, int]]:
    """Cleans up stored points into a sorted list of (minute, brightness).

    Sorts them, drops duplicate times (the later entry wins), clamps the
    brightness to 0-100 and skips anything malformed, because this runs on data
    read from a file the user can edit by hand.
    """
    collected: dict[int, int] = {}
    for point in points or []:
        try:
            if isinstance(point, dict):
                minute = parse_time(point["at"])
                value = int(point["value"])
            else:  # a (minute, value) pair, as the tests and the UI use
                minute, value = int(point[0]), int(point[1])
                if not 0 <= minute < MINUTES_PER_DAY:
                    raise ValueError(f"{minute} is not a minute of the day")
        except (KeyError, TypeError, IndexError, ValueError) as exc:
            log.warning("Ignoring the malformed schedule point %r: %s", point, exc)
            continue
        collected[minute] = max(0, min(100, value))

    return sorted(collected.items())


def to_stored(points: list[tuple[int, int]]) -> list[dict]:
    """The config representation: a list of {"at": "HH:MM", "value": N}."""
    return [{"at": format_time(minute), "value": value} for minute, value in points]


def value_at(points, minute: int) -> int | None:
    """Brightness for a given minute of the day, or None with no points.

    `points` may be raw (as stored) or already normalized.
    """
    normalized = normalize_points(points)
    if not normalized:
        return None
    if len(normalized) == 1:
        return normalized[0][1]

    minute = int(minute) % MINUTES_PER_DAY
    first_minute, first_value = normalized[0]
    last_minute, last_value = normalized[-1]

    if minute < first_minute or minute >= last_minute:
        # The segment that wraps around midnight: from the last point of the
        # day to the first one of the next.
        start, start_value = last_minute, last_value
        end, end_value = first_minute + MINUTES_PER_DAY, first_value
        position = minute + MINUTES_PER_DAY if minute < first_minute else minute
    else:
        for index in range(len(normalized) - 1):
            if normalized[index][0] <= minute < normalized[index + 1][0]:
                (start, start_value) = normalized[index]
                (end, end_value) = normalized[index + 1]
                position = minute
                break

    span = end - start
    if span <= 0:  # only reachable with a single distinct time
        return start_value
    progress = smoothstep((position - start) / span)
    return int(round(start_value + (end_value - start_value) * progress))


def snap_minute(minute: int, step: int = MINUTE_STEP) -> int:
    """Rounds a minute of the day to the nearest step of the editing grid."""
    minute = max(0, min(MINUTES_PER_DAY - 1, int(minute)))
    snapped = int(round(minute / step)) * step
    return max(0, min(MINUTES_PER_DAY - 1, snapped))


def point_window(points, index: int) -> tuple[int, int]:
    """The minutes point `index` may move to without passing its neighbours.

    Keeping the points in order is what makes the editor simple: two points can
    never land on the same minute, so there is no duplicate time to detect, no
    collision to report and no stale identity to guard against. A point's
    position in the list is its identity for as long as it exists.

    The first and last points are free down to 00:00 and up to 23:59, which is
    what lets a schedule cover the whole day.
    """
    points = list(points)
    if not 0 <= index < len(points):
        raise IndexError(f"no point at position {index}")

    low = 0 if index == 0 else points[index - 1][0] + 1
    high = (
        MINUTES_PER_DAY - 1
        if index == len(points) - 1
        else points[index + 1][0] - 1
    )
    if low > high:  # wedged between two adjacent points: it cannot move
        return points[index][0], points[index][0]
    return low, high
