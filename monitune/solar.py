"""Sunrise and sunset calculation, with no external dependencies.

Implements the NOAA solar algorithm. `astral` is deliberately avoided: staying
at zero dependencies means installing needs neither a venv nor pip, which
matters because the system `python3-gi` package is not visible from inside an
isolated venv.

Accuracy is on the order of a minute, far more than enough to adjust brightness.
"""

from __future__ import annotations

import math
from datetime import date as _date, datetime, timedelta, timezone
from typing import NamedTuple

# Zenith angle of the sun's center at official sunrise/sunset.
# 90° + 0.833° accounts for atmospheric refraction and the apparent disc radius.
ZENITH_OFFICIAL = 90.833


class SolarDay(NamedTuple):
    """Solar events for one day at a given location.

    `sunrise` and `sunset` are None at polar latitudes, where the sun may
    neither rise nor set. In that case `always_day` distinguishes the midnight
    sun (True) from polar night (False).
    """

    sunrise: datetime | None
    sunset: datetime | None
    always_day: bool

    @property
    def is_polar(self) -> bool:
        """True if the sun neither rose nor set that day."""
        return self.sunrise is None or self.sunset is None


def _julian_day(d: _date) -> float:
    """Julian day at 0h UT of the given date (Fliegel-Van Flandern algorithm)."""
    year, month, day = d.year, d.month, d.day
    if month <= 2:
        year -= 1
        month += 12
    a = year // 100
    b = 2 - a + a // 4
    return int(365.25 * (year + 4716)) + int(30.6001 * (month + 1)) + day + b - 1524.5


def _solar_params(jd: float) -> tuple[float, float]:
    """Solar declination (degrees) and equation of time (minutes) for a Julian day."""
    t = (jd - 2451545.0) / 36525.0  # Julian centuries since J2000.0

    # Sun's mean longitude and mean anomaly
    l0 = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360.0
    m = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    m_rad = math.radians(m)

    # Eccentricity of Earth's orbit
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)

    # Equation of the center: corrects the elliptical orbit against mean motion
    c = (
        math.sin(m_rad) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2 * m_rad) * (0.019993 - 0.000101 * t)
        + math.sin(3 * m_rad) * 0.000289
    )

    true_long = l0 + c
    omega = 125.04 - 1934.136 * t
    app_long = true_long - 0.00569 - 0.00478 * math.sin(math.radians(omega))

    # Obliquity of the ecliptic
    mean_obliq = 23.0 + (26.0 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60.0) / 60.0
    obliq_corr = mean_obliq + 0.00256 * math.cos(math.radians(omega))

    declination = math.degrees(
        math.asin(math.sin(math.radians(obliq_corr)) * math.sin(math.radians(app_long)))
    )

    # Equation of time: offset between true and mean solar noon
    vary = math.tan(math.radians(obliq_corr / 2.0)) ** 2
    l0_rad = math.radians(l0)
    eq_time = 4.0 * math.degrees(
        vary * math.sin(2 * l0_rad)
        - 2.0 * e * math.sin(m_rad)
        + 4.0 * e * vary * math.sin(m_rad) * math.cos(2 * l0_rad)
        - 0.5 * vary * vary * math.sin(4 * l0_rad)
        - 1.25 * e * e * math.sin(2 * m_rad)
    )
    return declination, eq_time


def solar_day(d: _date, lat: float, lon: float, tz) -> SolarDay:
    """Sunrise and sunset for date `d`, returned in timezone `tz`.

    `lon` is east-positive longitude (Buenos Aires ~ -58.38).
    """
    # Evaluated at noon so the approximation error is centered on the day.
    declination, eq_time = _solar_params(_julian_day(d) + 0.5)

    lat_rad = math.radians(lat)
    decl_rad = math.radians(declination)

    # Sunrise hour angle. Outside [-1, 1] there is no sunrise or sunset.
    cos_ha = math.cos(math.radians(ZENITH_OFFICIAL)) / (
        math.cos(lat_rad) * math.cos(decl_rad)
    ) - math.tan(lat_rad) * math.tan(decl_rad)

    if cos_ha > 1.0:
        return SolarDay(None, None, always_day=False)  # polar night
    if cos_ha < -1.0:
        return SolarDay(None, None, always_day=True)  # midnight sun

    ha = math.degrees(math.acos(cos_ha))

    # Minutes since UTC midnight
    solar_noon = 720.0 - 4.0 * lon - eq_time
    sunrise_utc = solar_noon - 4.0 * ha
    sunset_utc = solar_noon + 4.0 * ha

    midnight = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    sunrise = (midnight + timedelta(minutes=sunrise_utc)).astimezone(tz)
    sunset = (midnight + timedelta(minutes=sunset_utc)).astimezone(tz)
    return SolarDay(sunrise, sunset, always_day=False)


class SolarEvent(NamedTuple):
    """A specific sunrise or sunset. `kind` is 'sunrise' or 'sunset'."""

    time: datetime
    kind: str


def events_around(now: datetime, lat: float, lon: float, tz) -> list[SolarEvent]:
    """Solar events in a +/-1 day window around `now`, in chronological order.

    Three days are examined because the relevant sunrise or sunset can fall on
    the other side of local midnight depending on longitude and timezone.
    """
    local = now.astimezone(tz)
    events: list[SolarEvent] = []
    for offset in (-1, 0, 1):
        day = solar_day(local.date() + timedelta(days=offset), lat, lon, tz)
        if day.sunrise:
            events.append(SolarEvent(day.sunrise, "sunrise"))
        if day.sunset:
            events.append(SolarEvent(day.sunset, "sunset"))
    return sorted(events, key=lambda e: e.time)


def next_event(now: datetime, lat: float, lon: float, tz) -> datetime | None:
    """Next sunrise or sunset strictly after `now`.

    Returns None at polar latitudes where the window holds no event at all: in
    that case there is no "next transition" to revert at.
    """
    for event in events_around(now, lat, lon, tz):
        if event.time > now:
            return event.time
    return None
