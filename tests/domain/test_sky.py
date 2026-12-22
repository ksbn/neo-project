"""The Sun, the Moon and Earth's rotation, checked against Meeus's worked examples and against facts anyone
can check in the sky."""

import math
from datetime import UTC, datetime

import pytest

from planetary_defense.domain.models import Vec3
from planetary_defense.domain.orbital_math import julian_day
from planetary_defense.domain.sky import (
    OBLIQUITY_DEG,
    earth_axes,
    greenwich_sidereal_deg,
    moon_ecliptic_of_date,
    moon_position_ld,
    sun_direction,
)


def dot(a: Vec3, b: Vec3) -> float:
    return a.x * b.x + a.y * b.y + a.z * b.z


def norm(a: Vec3) -> float:
    return math.sqrt(dot(a, a))


def angle_deg(a: Vec3, b: Vec3) -> float:
    return math.degrees(math.acos(max(-1.0, min(1.0, dot(a, b) / (norm(a) * norm(b))))))


def jd(*args: int) -> float:
    return julian_day(datetime(*args, tzinfo=UTC))


def test_the_moon_matches_meeus_example_47a_within_the_series_accuracy():
    # 1992 April 12, 0h TD: longitude 133.162655, latitude -3.229126, distance 368409.7 km.
    longitude, latitude, km = moon_ecliptic_of_date(2448724.5)
    assert longitude == pytest.approx(133.163, abs=0.3)
    assert latitude == pytest.approx(-3.229, abs=0.2)
    assert km == pytest.approx(368409.7, rel=0.003)


def test_sidereal_time_matches_meeus_example_12b():
    # 1987 April 10, 19:21:00 UT.
    assert greenwich_sidereal_deg(2446896.30625) == pytest.approx(128.7378734, abs=1e-6)


def test_the_sun_is_at_the_equinox_on_the_march_equinox():
    # 20/03/2026 14:46 UTC: longitude 0 of date, which is about -0.37 degrees in the J2000 frame.
    s = sun_direction(jd(2026, 3, 20, 14, 46))
    assert norm(s) == pytest.approx(1.0)
    assert math.degrees(math.atan2(s.y, s.x)) == pytest.approx(-0.37, abs=0.05)
    assert abs(s.z) < 1e-3  # the Sun stays on the ecliptic


def test_the_moon_is_opposite_the_sun_at_full_moon_and_with_it_at_new_moon():
    full, new = jd(2026, 12, 24, 1, 28), jd(2026, 12, 9, 0, 52)
    assert angle_deg(moon_position_ld(full), sun_direction(full)) > 174
    assert angle_deg(moon_position_ld(new), sun_direction(new)) < 6


def test_the_moon_stays_between_perigee_and_apogee():
    for day in range(1, 31):
        assert 0.92 < norm(moon_position_ld(jd(2026, 12, day, 12))) < 1.07


def test_earths_axis_is_tilted_by_the_obliquity_and_greenwich_lies_on_the_equator():
    north, greenwich = earth_axes(jd(2026, 12, 4, 12))
    assert norm(north) == pytest.approx(1.0) and norm(greenwich) == pytest.approx(1.0)
    assert angle_deg(north, Vec3(0, 0, 1)) == pytest.approx(OBLIQUITY_DEG)
    assert dot(north, greenwich) == pytest.approx(0.0, abs=1e-12)


@pytest.mark.parametrize("month", range(1, 13))
def test_at_noon_utc_greenwich_faces_the_sun(month):
    # The Sun crosses the Greenwich meridian close to 12:00 UTC all year (the equation of time is at most
    # about 16 minutes, 4 degrees): Greenwich and the Sun point the same way around the axis.
    when = jd(2026, month, 15, 12)
    north, greenwich = earth_axes(when)
    sun = sun_direction(when)
    on_equator = Vec3(*(s - dot(sun, north) * n for s, n in zip((sun.x, sun.y, sun.z), (north.x, north.y, north.z),
                                                                 strict=True)))
    assert angle_deg(on_equator, greenwich) < 4.5


def test_the_sun_is_south_of_the_equator_in_december_and_north_in_june():
    north, _ = earth_axes(jd(2026, 12, 21, 12))
    assert 90 - angle_deg(sun_direction(jd(2026, 12, 21, 12)), north) == pytest.approx(-23.4, abs=0.1)
    assert 90 - angle_deg(sun_direction(jd(2026, 6, 21, 12)), north) == pytest.approx(23.4, abs=0.1)
