# ADR 0019: A realistic sky in the 3D viewport

* Status: Accepted
* Date: 2026-12-22
* Contract change: additive. `EarthView` gains `lighting_at`, `sun_direction`, `moon`, `earth_north` and
  `earth_greenwich`; `SunView` gains `planets`. Existing fields and the document's `version` (1) are unchanged.

## Context

The 3D viewport ([ADR 0003](0003-trajectory-endpoint-for-the-3d-viewport.md)) drew the geometry of a pass
correctly but staged everything around it:

* The Earth view was lit from the viewer's side, so the globe always looked like midday, and the Moon sat at a
  fixed decorative spot on its ring. Earth had no tilt and turned at an arbitrary rate.
* The Sun view was lit from "above" instead of from the Sun, and showed only Earth's orbit for scale.
* Every glow (tube halos, the atmosphere) used three.js's additive blending, which also adds to the canvas's
  alpha. The canvas is transparent so the dashboard's sky shows through, and the glows turned into dark veils
  over it.

## Decision

* **The sky is computed, like the rest of the geometry, in Python** (`domain/sky.py`, pure `math`), for
  12:00 UTC on the pass date, because NeoWs gives the day only:
  * the Sun's direction from Earth's orbit (the JPL elements already used for Earth);
  * the Moon's position from the *Astronomical Almanac*'s low-precision series (about 0.3 degrees), so its phase
    and side are right;
  * Earth's axis (23.44 degrees from the ecliptic pole) and the Greenwich meridian from mean sidereal time, so the
    day side, the night side and the terminator fall on the right countries.
  Tests check them against Meeus's worked examples and against facts anyone can check: the Sun crosses Greenwich
  near noon UTC every month, the Moon is opposite the Sun at full moon, the solstices.
* **The Sun view gets planets for scale**: Mercury, Venus and Mars, and Jupiter when the asteroid's orbit reaches
  past 3.5 AU, from the same JPL table, with their positions on the date.
* **The scene renders it**: an Earth shader with the day map in sunlight, city lights on the night side, the
  Sun's glint on the oceans and the atmosphere towards the edge; clouds, the Moon and the asteroids lit by the
  same Sun; a point light at the Sun in the Sun view; the asteroid's orbit dimmer below the plane of Earth's orbit;
  AU rings instead of a polar grid. Two textures are added to the vendored three.js r170 files (night lights,
  ocean mask), checked by SHA-256 like the others.
* **Glows add light to the colour only** (custom blending that leaves the alpha alone).

What stays illustrative: the Earth view's distances are still compressed on a log scale, and the Sun, the planets
and the asteroid are still enlarged; the legends say so. Precession and nutation are ignored (0.4 degrees by 2026).

## Consequences

* The pictures can be trusted for more than the pass: if the legend says 12:00 UTC on 4 December, the lit half of
  Earth, the Moon's phase and the planets' places are what they were then.
* Payloads grow by a few kilobytes (the planets' orbits, 121 points each). The page loads about 1 MB more of
  textures, once, and the browser caches them.
* Clients of `GET /objects/{id}/trajectory` see new fields; nothing they used changed.
