"""The 3D viewport page (ADR 0003): its template, scene script and pinned three.js release.

:func:`build_payload` (``application/viewport.py``) builds the versioned JSON document the scene draws
(J2000 ecliptic frame: LD for the Earth view, AU for the Sun view). The REST API serves
``frontend/index.html`` and ``frontend/scene.js`` (``/viewport.html``, ``/viewport-scene.js``), and the
page loads its geometry from ``GET /objects/{id}/trajectory``; :func:`to_html` embeds a payload directly,
for a self-contained page. The browser only draws: every number is computed in Python.

The payload is embedded as JSON inside a ``<script>`` tag, so ``<``, ``>``, ``&``
and the JavaScript line separators are escaped: an asteroid name from NASA can
never close the tag or inject markup.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

# The geometry document lives in the application layer (shared with the REST API); re-exported here.
from planetary_defense.application.viewport import EARTH_RADIUS_KM, PAYLOAD_VERSION, build_payload

FRONTEND: Final = Path(__file__).parent / "frontend"
INDEX_HTML: Final = FRONTEND / "index.html"
SCENE_JS: Final = FRONTEND / "scene.js"

#: The pinned three.js release. The app serves its own copy (web/static/vendor/three-<version>/, see SOURCES.md
#: there), so the Content-Security-Policy allows scripts from the site only (ADR 0018).
THREE_VERSION: Final = "0.170.0"


@dataclass(frozen=True)
class ThreeSource:
    """Where the page loads three.js, its add-ons and the planet textures from."""

    module: str
    addons: str  # a prefix: three/addons/controls/OrbitControls.js -> {addons}controls/OrbitControls.js
    textures: str


#: The app's own copy, under the static files.
_VENDOR: Final = f"/vendor/three-{THREE_VERSION}"
LOCAL: Final = ThreeSource(f"{_VENDOR}/three.module.min.js", f"{_VENDOR}/addons/", f"{_VENDOR}/textures/")
#: For a standalone HTML file (to_html), which has no server: the same release from cdn.jsdelivr.net.
CDN: Final = ThreeSource(f"https://cdn.jsdelivr.net/npm/three@{THREE_VERSION}/build/three.module.min.js",
                         f"https://cdn.jsdelivr.net/npm/three@{THREE_VERSION}/examples/jsm/",
                         "https://cdn.jsdelivr.net/gh/mrdoob/three.js@r170/examples/textures/planets/")
TEXTURE_BASE: Final = LOCAL.textures


def page_template(source: ThreeSource = LOCAL) -> str:
    """index.html with the import map pointing at ``source``; ``__SCENE_JS__`` and ``__PAYLOAD__`` still to fill."""
    page = INDEX_HTML.read_text(encoding="utf-8")
    return page.replace("__THREE_MODULE__", source.module).replace("__THREE_ADDONS__", source.addons)


def scene_script(source: ThreeSource = LOCAL) -> str:
    """scene.js with its texture address filled in."""
    return SCENE_JS.read_text("utf-8").replace("__TEXTURE_BASE__", source.textures)


def _json_for_script_tag(obj: Any) -> str:
    text = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    for raw, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), (" ", "\\u2028"),
                         (" ", "\\u2029")):
        text = text.replace(raw, escaped)
    return text


def to_html(payload: dict[str, Any]) -> str:
    """A self-contained page: the template, three.js import map, scene script and payload. It has no server to
    load three.js from, so it uses the CDN."""
    page = page_template(CDN).replace("__SCENE_JS__", scene_script(CDN))
    return page.replace("__PAYLOAD__", _json_for_script_tag(payload))  # last: the payload is never re-scanned


__all__ = ["CDN", "EARTH_RADIUS_KM", "INDEX_HTML", "LOCAL", "PAYLOAD_VERSION", "SCENE_JS", "TEXTURE_BASE",
           "THREE_VERSION", "ThreeSource", "build_payload", "page_template", "scene_script", "to_html"]
