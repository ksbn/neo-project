# three.js 0.170.0, served from this site

The 3D viewport loads these files from ASTRAEA itself instead of a CDN, so the Content-Security-Policy can allow
scripts from this site only (ADR 0018). They are unmodified copies; `tests/web/test_vendor.py` checks the SHA-256
of each one, so a changed byte fails CI.

| File | Source | SHA-256 |
|---|---|---|
| `three.module.min.js` | npm `three@0.170.0` (`build/`), tarball checked against npm's published sha512 | `08fd7545d13d2c7fb65ab691530a802dafefd638596501854f267d0fb13c39e7` |
| `addons/controls/OrbitControls.js` | npm `three@0.170.0` (`examples/jsm/controls/`) | `80efaadea4f8a636a65fb0bd08bfef62f3d93a0bb94e2e7500f23176c5c07f4e` |
| `textures/earth_atmos_2048.jpg` | github.com/mrdoob/three.js, tag `r170`, `examples/textures/planets/` | `2faa400d1eade3bc44caf6750d1b772bd9bbb6d87362c02bc7c3304e78fa0a9d` |
| `textures/earth_clouds_1024.png` | same | `7d3b82ef6b3feb506fc06f02a744aed3d864e23e7417075005f4082a7ff935a4` |
| `textures/moon_1024.jpg` | same | `fcb0f1f5548e6e18d40063dd55c6aacd3daedf2407b181dab85b61e22bf9fe57` |
| `textures/earth_lights_2048.png` | same (added 22/12/2026: city lights on the night side) | `3cc6972d1d5b6310f33ea6ef4cc14a38f1dd141a91d26888206889327d983d7b` |
| `textures/earth_specular_2048.jpg` | same (added 22/12/2026: where the oceans reflect sunlight) | `2df48906732d7a458b2d0a7cdec51a829262307c6bdee4cfdf079a4dd7c71c69` |
| `LICENSE` | npm `three@0.170.0` | MIT, © 2010-2024 three.js authors |

Each file was also compared with the copy jsDelivr served before (byte for byte the same).

To upgrade: download the new release the same way, check the npm tarball's integrity, replace the files and
the hashes here and in the test, and change `THREE_VERSION` in `web/viewport/bridge.py`.
