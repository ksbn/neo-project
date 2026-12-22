"""The third-party files the site serves itself (web/static/vendor): unchanged copies of what was checked."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

VENDOR = Path(__file__).resolve().parents[2] / "src/planetary_defense/web/static/vendor/three-0.170.0"

#: From SOURCES.md in that folder: three.js 0.170.0 from npm (tarball checked against npm's sha512) and the
#: planet textures from the r170 tag on GitHub, each also byte-for-byte equal to what jsDelivr served.
CHECKED = {
    "three.module.min.js": "08fd7545d13d2c7fb65ab691530a802dafefd638596501854f267d0fb13c39e7",
    "addons/controls/OrbitControls.js": "80efaadea4f8a636a65fb0bd08bfef62f3d93a0bb94e2e7500f23176c5c07f4e",
    "textures/earth_atmos_2048.jpg": "2faa400d1eade3bc44caf6750d1b772bd9bbb6d87362c02bc7c3304e78fa0a9d",
    "textures/earth_clouds_1024.png": "7d3b82ef6b3feb506fc06f02a744aed3d864e23e7417075005f4082a7ff935a4",
    "textures/moon_1024.jpg": "fcb0f1f5548e6e18d40063dd55c6aacd3daedf2407b181dab85b61e22bf9fe57",
    "textures/earth_lights_2048.png": "3cc6972d1d5b6310f33ea6ef4cc14a38f1dd141a91d26888206889327d983d7b",
    "textures/earth_specular_2048.jpg": "2df48906732d7a458b2d0a7cdec51a829262307c6bdee4cfdf079a4dd7c71c69",
}


@pytest.mark.parametrize(("name", "sha256"), CHECKED.items())
def test_vendored_files_are_the_checked_copies(name, sha256):
    assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == sha256


def test_nothing_else_is_vendored_unchecked():
    files = {f.relative_to(VENDOR).as_posix() for f in VENDOR.rglob("*") if f.is_file()}
    assert files == set(CHECKED) | {"LICENSE", "SOURCES.md"}
    assert "MIT License" in (VENDOR / "LICENSE").read_text()
    sources = (VENDOR / "SOURCES.md").read_text()
    assert all(sha in sources for sha in CHECKED.values())  # the record and the test agree
