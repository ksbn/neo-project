# ruff: noqa: E501  # SVG markup reads best one element per line
"""Draw the sign-in page's sky: web/static/deep-space.svg (no photo, so no licence or credit to carry).

A deep-space band across the middle: a blue cloud with light streaks on the left, violet clouds with dark dust
lanes, a pink-white glow at the centre, a glowing red arc on the right, a dense starfield and a small planet.
The clouds are ellipses with radial gradients, torn into wisps by SVG turbulence; the stars come from a fixed
seed, so the file is the same every time.

    python scripts/make_deep_space.py
"""

from __future__ import annotations

import math
import random
from pathlib import Path

W, H = 1600, 1000
OUT = Path(__file__).resolve().parents[1] / "src/planetary_defense/web/static/deep-space.svg"

# (cx, cy, rx, ry, colour, opacity, rotation): the clouds, back to front
CLOUDS = [
    (330, 520, 430, 170, "#1d3fd6", 0.85, -6),    # blue, left
    (180, 500, 230, 110, "#3a7bff", 0.75, -4),
    (640, 520, 420, 210, "#4a2bb8", 0.80, -8),    # violet, middle
    (820, 470, 380, 230, "#8a37c9", 0.75, -12),
    (960, 480, 330, 240, "#c04fd0", 0.70, -10),   # magenta into pink
    (1150, 500, 330, 220, "#d84a9c", 0.65, -6),
    (1360, 520, 250, 180, "#d8304e", 0.62, 8),    # red, right
    (1440, 560, 150, 120, "#ff4d4a", 0.40, 12),
    (900, 700, 300, 120, "#6c3fc4", 0.45, 6),     # a lower veil
]
# dark dust lanes drawn over the clouds
DUST = [
    (930, 360, 90, 60, -20, 0.85),
    (660, 690, 230, 55, -12, 0.80),
    (420, 430, 160, 40, -8, 0.45),
    (1180, 650, 140, 45, 10, 0.55),
]


def dust_patches(rng: random.Random) -> list[str]:
    """Small dark clumps scattered through the band, so it reads as dust and gas rather than a smooth glow."""
    out = []
    for _ in range(38):
        x = rng.uniform(80, 1520)
        y = rng.gauss(520 + 0.05 * (x - 800), 110)
        out.append(ellipse(round(x), round(y), round(rng.uniform(25, 90)), round(rng.uniform(10, 40)),
                           round(rng.uniform(-40, 40)), "url(#dust)", round(rng.uniform(0.35, 0.8), 2)))
    return out


def stars(rng: random.Random) -> list[str]:
    """Tiny stars everywhere, denser inside the band; a few bright ones with a glow."""
    out = []
    for i in range(2600):
        x = rng.uniform(0, W)
        # 60 % follow the band (a gaussian around its centre line), the rest anywhere
        y = rng.gauss(520 + 0.05 * (x - 800), 150) if i % 5 < 3 else rng.uniform(0, H)
        if not 0 <= y <= H:
            continue
        r = rng.choice((0.35, 0.45, 0.5, 0.6, 0.7, 0.8, 1.0))
        colour = rng.choice(("#ffffff", "#ffffff", "#ffffff", "#dbe6ff", "#ffd9f2", "#cfd8ff"))
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{colour}" opacity="{rng.uniform(0.35, 0.95):.2f}"/>')
    for x, y, r in ((850, 405, 2.4), (1320, 560, 2.0), (350, 815, 2.2), (95, 525, 1.8), (1210, 300, 1.6),
                    (520, 250, 1.5), (1480, 820, 1.6)):
        out.append(f'<circle cx="{x}" cy="{y}" r="{r * 4}" fill="url(#glow)"/>'
                   f'<circle cx="{x}" cy="{y}" r="{r}" fill="#fff"/>')
    return out


def ellipse(cx: float, cy: float, rx: float, ry: float, rot: float, fill: str, opacity: float) -> str:
    return (f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" transform="rotate({rot} {cx} {cy})" '
            f'fill="{fill}" opacity="{opacity}"/>')


def streaks(rng: random.Random) -> list[str]:
    """Soft, slightly curved light filaments in the blue cloud on the left (torn by the turbulence filter)."""
    out = []
    for _ in range(5):
        x, y = rng.uniform(20, 240), rng.uniform(480, 560)
        a = math.radians(rng.uniform(-25, 25))
        length = rng.uniform(60, 150)
        ex, ey = x + length * math.cos(a), y + length * math.sin(a)
        mx, my = (x + ex) / 2 + rng.uniform(-15, 15), (y + ey) / 2 + rng.uniform(-15, 15)
        out.append(f'<path d="M {x:.0f} {y:.0f} Q {mx:.0f} {my:.0f} {ex:.0f} {ey:.0f}" fill="none" stroke="#d6e4ff" '
                   f'stroke-width="{rng.uniform(1.0, 2.2):.1f}" opacity="{rng.uniform(0.25, 0.5):.2f}"/>')
    return out


def main() -> None:
    rng = random.Random(1660)
    gradients = "".join(
        f'<radialGradient id="c{i}"><stop offset="0" stop-color="{c}" stop-opacity="1"/>'
        f'<stop offset="0.55" stop-color="{c}" stop-opacity="0.45"/><stop offset="1" stop-color="{c}" stop-opacity="0"/>'
        f'</radialGradient>' for i, (_, _, _, _, c, _, _) in enumerate(CLOUDS))
    clouds = "".join(ellipse(cx, cy, rx, ry, rot, f"url(#c{i})", op)
                     for i, (cx, cy, rx, ry, _, op, rot) in enumerate(CLOUDS))
    dust = "".join(ellipse(cx, cy, rx, ry, rot, "url(#dust)", op) for cx, cy, rx, ry, rot, op in DUST)
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" preserveAspectRatio="xMidYMid slice">
<defs>
<radialGradient id="space" cx="0.5" cy="0.52" r="0.75"><stop offset="0" stop-color="#0e0720"/><stop offset="0.6" stop-color="#060414"/><stop offset="1" stop-color="#020106"/></radialGradient>
{gradients}
<radialGradient id="dust"><stop offset="0" stop-color="#05030c" stop-opacity="1"/><stop offset="1" stop-color="#05030c" stop-opacity="0"/></radialGradient>
<radialGradient id="core"><stop offset="0" stop-color="#fff4fb"/><stop offset="0.18" stop-color="#ffc4ea" stop-opacity="0.85"/><stop offset="0.5" stop-color="#e070c8" stop-opacity="0.35"/><stop offset="1" stop-color="#b04ad0" stop-opacity="0"/></radialGradient>
<radialGradient id="knot"><stop offset="0" stop-color="#f2f6ff" stop-opacity="0.95"/><stop offset="0.25" stop-color="#9cc0ff" stop-opacity="0.6"/><stop offset="1" stop-color="#3a7bff" stop-opacity="0"/></radialGradient>
<radialGradient id="glow"><stop offset="0" stop-color="#fff" stop-opacity="0.9"/><stop offset="0.25" stop-color="#ffe6fa" stop-opacity="0.35"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></radialGradient>
<radialGradient id="planet" cx="0.32" cy="0.3"><stop offset="0" stop-color="#9a8fb8"/><stop offset="0.45" stop-color="#3c3552"/><stop offset="1" stop-color="#0b0912"/></radialGradient>
<filter id="wisps" x="-30%" y="-40%" width="160%" height="180%">
<feTurbulence type="fractalNoise" baseFrequency="0.006 0.011" numOctaves="5" seed="7" result="noise"/>
<feDisplacementMap in="SourceGraphic" in2="noise" scale="170" xChannelSelector="R" yChannelSelector="G" result="torn"/>
<feTurbulence type="fractalNoise" baseFrequency="0.02" numOctaves="4" seed="3" result="grain"/>
<feColorMatrix in="grain" type="matrix" values="0 0 0 0 1  0 0 0 0 1  0 0 0 0 1  0 0 0 2.2 -0.75" result="mask"/>
<feComposite in="torn" in2="mask" operator="in" result="textured"/>
<feGaussianBlur in="torn" stdDeviation="10" result="blurred"/>
<feComponentTransfer in="blurred" result="soft"><feFuncA type="linear" slope="0.5"/></feComponentTransfer>
<feMerge><feMergeNode in="soft"/><feMergeNode in="textured"/></feMerge>
</filter>
<filter id="tear" x="-60%" y="-60%" width="220%" height="220%">
<feTurbulence type="fractalNoise" baseFrequency="0.012" numOctaves="4" seed="11" result="n"/>
<feDisplacementMap in="SourceGraphic" in2="n" scale="90" xChannelSelector="R" yChannelSelector="G"/>
</filter>
<filter id="blur6" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="6"/></filter>
<filter id="blur18" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="18"/></filter>
<filter id="soft2" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="2"/></filter>
</defs>
<rect width="{W}" height="{H}" fill="url(#space)"/>
<g filter="url(#wisps)">{clouds}</g>
<g filter="url(#tear)">{dust}{''.join(dust_patches(rng))}</g>
<ellipse cx="870" cy="430" rx="190" ry="150" fill="url(#core)" filter="url(#tear)"/>
<path d="M 1330 410 C 1400 430, 1440 500, 1400 580 C 1380 620, 1330 640, 1300 620" fill="none" stroke="#ff5a6a" stroke-width="34" opacity="0.35" filter="url(#blur18)"/>
<path d="M 1330 410 C 1400 430, 1440 500, 1400 580 C 1380 620, 1330 640, 1300 620" fill="none" stroke="#ffb0a0" stroke-width="5" stroke-dasharray="60 14 30 22 80 18" opacity="0.6" filter="url(#blur6)"/>
<ellipse cx="110" cy="520" rx="120" ry="60" fill="url(#knot)" filter="url(#tear)"/>
<g filter="url(#soft2)" opacity="0.5">{''.join(streaks(rng))}</g>
<g>{''.join(stars(rng))}</g>
<circle cx="1108" cy="700" r="12" fill="url(#planet)"/>
<circle cx="1108" cy="700" r="12" fill="none" stroke="#d9c8ff" stroke-width="0.6" opacity="0.45"/>
</svg>
"""
    OUT.write_text(svg)
    print(f"{OUT.relative_to(OUT.parents[4])}: {len(svg) / 1024:.0f} KB")


if __name__ == "__main__":
    main()
