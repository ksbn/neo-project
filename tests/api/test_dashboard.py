"""The dashboard (web/static) is served by the API and uses only the contract: no side doors."""

from __future__ import annotations

import re
from pathlib import Path

from planetary_defense.api.app import STATIC

from contract import operations

SOURCES = {p.name: p.read_text() for p in STATIC.glob("*.js")}


def test_the_dashboard_and_its_modules_are_served(api):
    page = api.client.get("/")
    assert page.status_code == 200 and '<script type="module" src="app.js">' in page.text
    imported = {m for src in SOURCES.values() for m in re.findall(r'from "\./([\w-]+\.js)"', src)}
    for name in imported | {"app.js", "app.css"}:
        assert api.client.get(f"/{name}").status_code == 200, name


def _template(path: str) -> str:
    """A path with its parameters blanked, so "${encodeURIComponent(id)}" matches "{proposal_id}"."""
    return re.sub(r"\$?\{[^}]+\}", "{}", path)


def test_the_ui_calls_only_operations_in_the_contract():
    """Every API path the UI requests, as a template, is an operation of openapi.yaml."""
    src = SOURCES["api.js"]
    calls = re.findall(r'request\(\s*[`"](/[^`"]*)[`"](?:,\s*\{[^}]*method:\s*"(\w+)")?', src)
    used = {((method or "GET"), _template(path)) for path, method in calls}
    boot = re.findall(r"fetch\(`/api/v1(/[^`?]*)", SOURCES["viewport-boot.js"])  # the 3D page's own GET
    used |= {("GET", _template(path)) for path in boot}
    contract = {(method, _template(path)) for method, path in operations()}
    assert ("GET", "/objects/{}/trajectory") in used
    assert {("POST", "/watchlist-proposals/analyze"), ("POST", "/watchlist-proposals/{}/approve"),
            ("POST", "/watchlist-proposals/{}/reject"), ("GET", "/watchlist-proposals")} <= used
    assert used <= contract, used - contract
    fetching = {n for n, s in SOURCES.items() if "fetch(" in s}
    assert fetching == {"api.js", "viewport-boot.js", "background.js"}, fetching  # no other side doors
    background = SOURCES["background.js"]  # only asks whether a media file exists, never the API
    assert "/api" not in background and re.findall(r'"(media/[^"]+)"', background) == [
        "media/space.webm", "media/space.mp4"]


def test_the_viewport_page_boots_the_shared_scene(api):
    page = api.client.get("/viewport.html?id=2524522")
    assert page.status_code == 200 and 'import "./viewport-boot.js";' in page.text
    assert '"three": "/vendor/three-0.170.0/three.module.min.js"' in page.text and "__" not in page.text
    scene = api.client.get("/viewport-scene.js")
    assert scene.status_code == 200 and scene.headers["content-type"].startswith("text/javascript")
    assert "__TEXTURE_BASE__" not in scene.text and "function buildEarthView" in scene.text
    assert '"/vendor/three-0.170.0/textures/"' in scene.text
    assert "jsdelivr" not in page.text + scene.text  # everything from this site (ADR 0018)


def test_the_viewport_allows_exactly_its_own_inline_scripts(api):
    from planetary_defense.api.edge import inline_script_hashes

    page = api.client.get("/viewport.html")
    policy = page.headers["Content-Security-Policy"]
    script_src = next(d for d in policy.split("; ") if d.startswith("script-src "))
    hashes = inline_script_hashes(page.text)
    assert len(hashes) == 2 and script_src == "script-src 'self' " + " ".join(hashes)  # the import map, the boot
    assert "unsafe-inline" not in script_src and "jsdelivr" not in policy


def test_three_js_and_its_textures_are_served_from_this_site_and_cached(api):
    for path, kind in (("three.module.min.js", "javascript"), ("addons/controls/OrbitControls.js", "javascript"),
                       ("textures/earth_atmos_2048.jpg", "image/jpeg"), ("textures/earth_clouds_1024.png", "image/png"),
                       ("textures/moon_1024.jpg", "image/jpeg")):
        r = api.client.get(f"/vendor/three-0.170.0/{path}")
        assert r.status_code == 200 and kind in r.headers["content-type"], path
        assert r.headers["Cache-Control"] == "public, max-age=31536000, immutable", path


def test_the_api_docs_load_redoc_only_with_its_integrity_hash(api):
    from planetary_defense.api.app import REDOC_SRI, REDOC_URL

    page = api.client.get("/api/docs")
    assert f'src="{REDOC_URL}" integrity="{REDOC_SRI}" crossorigin="anonymous"' in page.text
    policy = page.headers["Content-Security-Policy"]
    assert "script-src 'self' https://cdn.jsdelivr.net blob:" in policy and "unsafe" not in policy.split("style-src")[0]
    assert "img-src 'self' data: blob: https://cdn.redoc.ly" in policy


def test_api_text_never_goes_into_innerHTML():
    for name, src in SOURCES.items():
        assert not re.search(r"\.(inner|outer)HTML\s*[+]?=|insertAdjacentHTML\(|document\.write\(", src), name


def test_browsers_recheck_the_dashboard_after_an_update(api):
    """Without Cache-Control browsers guess a lifetime and keep a stale app.css after a redesign."""
    for path in ("/", "/app.css", "/app.js", "/viewport.html?id=1", "/viewport-scene.js"):
        assert api.client.get(path).headers["Cache-Control"] == "no-cache", path
    assert api.client.get("/app.css").headers.get("ETag")  # so an unchanged file is a cheap 304


def test_the_proposals_inbox_is_on_the_page(api):
    """The Watchlist Analyst panel and its approval dialog (ADR 0004)."""
    page = api.client.get("/").text
    for marker in ('id="analyst"', 'id="analyze"', 'id="use-llm"', 'id="proposal-tabs"', 'id="proposals"',
                   'id="approve-dialog"'):
        assert marker in page, marker
    assert 'from "./proposals.js"' in SOURCES["app.js"]
    panel = SOURCES["proposals.js"]
    assert '"Idempotency-Key":' not in panel and "api.approve(" in panel  # the header is set in api.js only


# --------------------------------------------------------------------------- background video (media/README.md)


def test_the_page_has_an_optional_background_video():
    page = (STATIC / "index.html").read_text()
    for marker in ('id="bg-video"', "muted loop playsinline", 'preload="none"', 'poster="media/space-poster.jpg"'):
        assert marker in page, marker
    assert "<source" not in page  # chosen by background.js: a missing first <source> can stall the video
    assert '["media/space.webm", "video/webm"], ["media/space.mp4", "video/mp4"]' in SOURCES["background.js"]
    assert 'from "./background.js"' in SOURCES["app.js"] and "startBackground();" in SOURCES["app.js"]
    background = SOURCES["background.js"]
    assert "prefers-reduced-motion" in background and "saveData" in background and "visibilitychange" in background
    assert (STATIC / "media" / "README.md").is_file()


def test_the_poster_is_the_background_from_the_first_paint():
    """CSS shows the poster before any JavaScript runs; the CSS cosmos only if the poster fails to load."""
    css, page = (STATIC / "app.css").read_text(), (STATIC / "index.html").read_text()
    background = SOURCES["background.js"]
    assert '<html lang="en" class="with-backdrop">' in page
    assert 'url("media/space-poster.jpg")' in css and (STATIC / "media" / "space-poster.jpg").is_file()
    assert "html.with-backdrop:not(.no-backdrop) .cosmos { display: none; }" in css
    assert "html.no-backdrop .backdrop { display: none; }" in css
    assert 'still.onerror = () => root.classList.add("no-backdrop")' in background
    assert "has-poster" not in css + background  # no JavaScript step between the first paint and the poster


def test_static_files_and_media_ship_with_the_package():
    import fnmatch
    import tomllib

    root = Path(__file__).resolve().parents[2]
    patterns = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"][
        "planetary_defense.web"]
    web = root / "src/planetary_defense/web"
    shipped = [f.relative_to(web).as_posix() for f in (web / "static").rglob("*") if f.is_file()]
    missing = [f for f in shipped if "__pycache__" not in f
               and not any(fnmatch.fnmatchcase(f, p) and f.count("/") == p.count("/") for p in patterns)]
    assert not missing, missing  # every static file, vendor/ included, is in the package


def test_media_is_cached_for_a_day_and_streams_with_ranges(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from planetary_defense.api.app import RevalidatedStaticFiles

    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "space.mp4").write_bytes(bytes(range(256)) * 40)
    (tmp_path / "app.css").write_text("body{}")
    app = FastAPI()
    app.mount("/", RevalidatedStaticFiles(directory=tmp_path, html=True), name="static")
    client = TestClient(app)
    video = client.get("/media/space.mp4")
    assert video.status_code == 200 and video.headers["Cache-Control"] == "public, max-age=86400"
    part = client.get("/media/space.mp4", headers={"Range": "bytes=0-99"})  # what browsers send to stream video
    assert part.status_code == 206 and len(part.content) == 100
    assert client.get("/app.css").headers["Cache-Control"] == "no-cache"  # the app itself still revalidates
    assert client.get("/media/missing.mp4").status_code == 404


def test_the_analyst_panel_sends_the_chosen_horizon():
    page = (STATIC / "index.html").read_text()
    assert 'id="horizon"' in page and 'value="3653"' in page
    assert "horizon_days: horizonDays" in SOURCES["proposals.js"]


def test_update_proposals_read_as_changes_in_the_dashboard():
    """ADR 0008: an update shows the change and applies to the existing entry."""
    js = SOURCES["proposals.js"]
    for marker in ('p.kind === "update"', "↑ Update · watched", "↑ Apply update", "Apply update to the watched entry",
                   "Note (empty: keep the entry's note)", "inside_alert_threshold", "priority_escalation"):
        assert marker in js, marker
