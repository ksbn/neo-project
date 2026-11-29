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
    assert fetching == {"api.js", "viewport-boot.js"}, fetching  # no other side doors


def test_the_viewport_page_boots_the_shared_scene(api):
    page = api.client.get("/viewport.html?id=2524522")
    assert page.status_code == 200 and 'import "./viewport-boot.js";' in page.text
    assert "three@0.170.0" in page.text and "__" not in page.text.split("<body>")[1]  # every placeholder filled
    scene = api.client.get("/viewport-scene.js")
    assert scene.status_code == 200 and scene.headers["content-type"].startswith("text/javascript")
    assert "__TEXTURE_BASE__" not in scene.text and "function buildEarthView" in scene.text


def test_api_text_never_goes_into_innerHTML():
    for name, src in SOURCES.items():
        assert not re.search(r"\.(inner|outer)HTML\s*[+]?=|insertAdjacentHTML\(|document\.write\(", src), name


def test_static_files_ship_with_the_package():
    pyproject = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text()
    assert '"planetary_defense.web" = ["static/*"]' in pyproject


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
