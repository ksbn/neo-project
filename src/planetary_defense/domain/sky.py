"""Where the Sun and the Moon are, and how Earth is turned, for lighting the Earth-centred view. Pure ``math``.

Low-precision formulas, good to a fraction of a degree, which is far below what a picture can show:

* the Sun's direction comes from Earth's orbit (:func:`orbital_math.earth_position`);
* the Moon's position uses the low-precision series of the *Astronomical Almanac* (about 0.3 degrees in
  longitude, 0.2 degrees in latitude, 0.2 % in distance), as given in Meeus, *Astronomical Algorithms*;
* Earth's rotation is Greenwich mean sidereal time (Meeus, eq. 12.4); the pole is J2000's, so precession
  (0.4 degrees by 2026) and nutation are left out.

All vectors are in the J2000 ecliptic frame, like the rest of the geometry.
"""

from __future__ import annotations

import math
from typing import Final

from planetary_defense.domain.models import Vec3
from planetary_defense.domain.orbital_math import J2000, earth_position
from planetary_defense.domain.units import LUNAR_DISTANCE_KM

#: The obliquity of the ecliptic at J2000, degrees.
OBLIQUITY_DEG: Final = 23.4392911
#: Equatorial radius of Earth used by the Moon's parallax series, km.
_EARTH_EQUATORIAL_KM: Final = 6378.14
#: General precession in longitude, degrees per Julian century.
_PRECESSION_DEG: Final = 1.396971


def _unit(v: Vec3) -> Vec3:
    n = math.sqrt(v.x * v.x + v.y * v.y + v.z * v.z)
    return Vec3(v.x / n, v.y / n, v.z / n)


def _centuries(jd: float) -> float:
    return (jd - J2000) / 36525


def sun_direction(jd: float) -> Vec3:
    """Unit vector from Earth towards the Sun at ``jd``."""
    earth = earth_position(jd)
    return _unit(Vec3(-earth.x, -earth.y, -earth.z))


def _sin(deg: float) -> float:
    return math.sin(math.radians(deg))


def _cos(deg: float) -> float:
    return math.cos(math.radians(deg))


def moon_ecliptic_of_date(jd: float) -> tuple[float, float, float]:
    """The Moon's ecliptic longitude and latitude (degrees, equinox of date) and distance (km) at ``jd``."""
    t = _centuries(jd)
    longitude = (218.32 + 481267.881 * t
                 + 6.29 * _sin(135.0 + 477198.87 * t) - 1.27 * _sin(259.3 - 413335.36 * t)
                 + 0.66 * _sin(235.7 + 890534.22 * t) + 0.21 * _sin(269.9 + 954397.74 * t)
                 - 0.19 * _sin(357.5 + 35999.05 * t) - 0.11 * _sin(186.5 + 966404.03 * t))
    latitude = (5.13 * _sin(93.3 + 483202.02 * t) + 0.28 * _sin(228.0 + 960400.89 * t)
                - 0.28 * _sin(318.3 + 6003.15 * t) - 0.17 * _sin(217.6 - 407332.21 * t))
    parallax = (0.9508 + 0.0518 * _cos(135.0 + 477198.87 * t) + 0.0095 * _cos(259.3 - 413335.36 * t)
                + 0.0078 * _cos(235.7 + 890534.22 * t) + 0.0028 * _cos(269.9 + 954397.74 * t))
    return longitude % 360, latitude, _EARTH_EQUATORIAL_KM / _sin(parallax)


def moon_position_ld(jd: float) -> Vec3:
    """The Moon's geocentric position at ``jd`` in lunar distances (J2000 ecliptic frame)."""
    longitude, latitude, km = moon_ecliptic_of_date(jd)
    longitude -= _PRECESSION_DEG * _centuries(jd)  # equinox of date -> J2000
    r = km / LUNAR_DISTANCE_KM
    return Vec3(r * _cos(latitude) * _cos(longitude), r * _cos(latitude) * _sin(longitude), r * _sin(latitude))


def greenwich_sidereal_deg(jd: float) -> float:
    """Greenwich mean sidereal time at ``jd`` (UT), in degrees: how far Earth has turned from the equinox."""
    t = _centuries(jd)
    theta = 280.46061837 + 360.98564736629 * (jd - J2000) + 0.000387933 * t * t - t**3 / 38710000
    return theta % 360


def earth_axes(jd: float) -> tuple[Vec3, Vec3]:
    """Earth's north pole and the direction of the Greenwich meridian on the equator at ``jd`` (unit vectors).

    Together they fix how Earth is turned: the viewport wraps its map so that longitude 0 points along the
    second vector and the North Pole along the first.
    """
    eps = OBLIQUITY_DEG
    theta = greenwich_sidereal_deg(jd)
    north = Vec3(0.0, _sin(eps), _cos(eps))
    greenwich = Vec3(_cos(theta), _sin(theta) * _cos(eps), -_sin(theta) * _sin(eps))
    return north, greenwich


__all__ = ["OBLIQUITY_DEG", "earth_axes", "greenwich_sidereal_deg", "moon_ecliptic_of_date", "moon_position_ld",
           "sun_direction"]
