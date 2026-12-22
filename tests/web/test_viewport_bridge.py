"""The 3D viewport page (web/viewport/bridge.py): geometry -> JSON payload -> self-contained HTML."""

import json
import math
import re
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from planetary_defense.application.enrich_orbit import earth_view_from, sun_view_from
from planetary_defense.domain.models import OrbitLookup, OrbitOrigin
from planetary_defense.domain.units import LUNAR_DISTANCE_KM, km_to_ld
from planetary_defense.web.viewport.bridge import (
    PAYLOAD_VERSION,
    THREE_VERSION,
    build_payload,
    to_html,
)

from fakes import zoozve_orbit

LOOKUP = OrbitLookup(zoozve_orbit(), datetime(2026, 11, 20, tzinfo=UTC), OrbitOrigin.CACHE)
PASS = date(2026, 11, 2)
MISS_LD = km_to_ld(6_019_000)


def payload(*, with_pass: bool = True, name: str = "524522 Zoozve (2002 VE68)") -> dict:
    return build_payload(
        name=name,
        hazardous=True,
        provenance="Orbit from the local cache.",
        trajectory=earth_view_from(LOOKUP, PASS, MISS_LD).trajectory if with_pass else None,
        sun=sun_view_from(LOOKUP, PASS, samples=90),
    )


def test_earth_view_payload_keeps_nasas_distance_and_the_whole_path():
    p = payload()
    earth = p["earth"]
    assert p["version"] == PAYLOAD_VERSION and p["default_mode"] == "earth"
    assert earth["units"] == "LD" and earth["approach_date"] == "2026-11-02"
    assert math.dist(earth["closest"], (0, 0, 0)) == pytest.approx(MISS_LD, abs=1e-3)
    assert earth["miss_ld"] == pytest.approx(15.65, abs=0.01)
    assert earth["model_miss_ld"] == pytest.approx(15.67, abs=0.05)
    assert len(earth["path"]) == 145 and 0 <= earth["closest_index"] < 145
    assert earth["window_days"] == 3
    assert earth["earth_radius_ld"] == pytest.approx(6371 / LUNAR_DISTANCE_KM, abs=1e-6)  # rounded to 6 places


def test_sun_view_payload_has_both_orbits_and_positions_on_the_pass_date():
    sun = payload()["sun"]
    assert sun["units"] == "AU" and sun["date"] == "2026-11-02" and sun["orbit_class"] == "ATE"
    assert len(sun["asteroid_path"]) == len(sun["earth_path"]) == 91
    assert 0.98 < math.dist(sun["earth"], (0, 0, 0)) < 1.02
    # On the pass date the asteroid is ~15.65 LD from Earth: close together in AU terms.
    assert math.dist(sun["asteroid"], sun["earth"]) == pytest.approx(MISS_LD / 389, abs=0.002)


def test_the_earth_view_says_where_the_sun_and_moon_were_and_how_earth_was_turned_at_noon_on_the_pass_date():
    earth = payload()["earth"]
    assert earth["lighting_at"] == "2026-11-02T12:00:00Z"
    for key in ("sun_direction", "earth_north", "earth_greenwich"):
        assert math.dist(earth[key], (0, 0, 0)) == pytest.approx(1.0, abs=1e-4)
    assert 0.92 < math.dist(earth["moon"], (0, 0, 0)) < 1.07
    # In early November the Sun is in Libra, about 220 degrees along the ecliptic (J2000).
    sun = earth["sun_direction"]
    assert math.degrees(math.atan2(sun[1], sun[0])) % 360 == pytest.approx(220, abs=1.5)


def test_the_sun_view_has_the_inner_planets_and_jupiter_only_for_orbits_that_reach_it():
    planets = payload()["sun"]["planets"]
    assert [p["name"] for p in planets] == ["Mercury", "Venus", "Mars"]  # Zoozve stays inside 1 AU
    assert all(len(p["path"]) == 121 for p in planets)
    mars = planets[2]
    assert 1.38 < math.dist(mars["position"], (0, 0, 0)) < 1.67
    orbit = zoozve_orbit()
    stretched = replace(orbit, elements=replace(orbit.elements, semi_major_axis_au=2.6, eccentricity=0.5))  # Q 3.9 AU
    far = OrbitLookup(stretched, LOOKUP.fetched_at, OrbitOrigin.CACHE)
    sun = build_payload(name="far", hazardous=False, provenance="", trajectory=None, sun=sun_view_from(far, PASS))
    assert [p["name"] for p in sun["sun"]["planets"]][-1] == "Jupiter"


def test_without_a_recorded_pass_only_the_sun_view_is_offered():
    p = payload(with_pass=False)
    assert p["earth"] is None and p["default_mode"] == "sun"


def test_numbers_are_rounded_to_keep_the_page_small():
    text = json.dumps(payload())
    assert not re.search(r"\.\d{7,}", text)  # at most 6 decimals
    assert len(text) < 30_000


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #


def embedded_payload(html: str) -> dict:
    match = re.search(r'<script type="application/json" id="payload">(.*?)</script>', html, re.S)
    assert match, "payload script tag missing"
    return json.loads(match.group(1))


def test_html_embeds_the_payload_and_the_scene():
    p = payload()
    html = to_html(p)
    assert embedded_payload(html) == json.loads(json.dumps(p))
    assert "function buildEarthView" in html and "function buildSunView" in html


def test_three_js_is_pinned_to_an_exact_version():
    html = to_html(payload())
    assert THREE_VERSION.count(".") == 2
    assert f"three@{THREE_VERSION}/build/three.module.min.js" in html
    assert f"three@{THREE_VERSION}/examples/jsm/" in html
    assert "three@latest" not in html


def test_names_from_nasa_cannot_break_out_of_the_payload():
    hostile = '</script><script>alert("x")</script>'
    html = to_html(payload(name=hostile))
    assert hostile not in html
    assert html.count("</script>") == html.count("<script")  # no extra tag was closed or opened
    assert embedded_payload(html)["name"] == hostile  # yet the name survives intact


def test_the_scene_script_never_closes_its_own_tag():
    from planetary_defense.web.viewport.bridge import SCENE_JS

    assert "</script" not in SCENE_JS.read_text().lower()


# --------------------------------------------------------------------------- #
# The inspector's payload choice
# --------------------------------------------------------------------------- #


def test_approximate_payload_without_an_orbit():
    from planetary_defense.domain.orbital_math import straight_line_flyby

    p = build_payload(name="x", hazardous=False, provenance="NASA rate limit", sun=None, approximate=True,
                      trajectory=straight_line_flyby(PASS, 3.0, 12.0))
    assert p["approximate"] is True and p["sun"] is None and p["default_mode"] == "earth"
    assert p["earth"]["miss_ld"] == 3.0


def test_payload_needs_something_to_draw():
    with pytest.raises(ValueError):
        build_payload(name="x", hazardous=False, provenance="", trajectory=None, sun=None)
