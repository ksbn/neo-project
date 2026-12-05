#!/usr/bin/env bash
# Install exactly the versions uv.lock pins (every file hash-checked), then this package, into the active Python.
# CI and the scheduled job use it, so they run what was tested; the Dockerfile does the same in its own way.
#
#   scripts/install_locked.sh dev          # the test tools (includes telemetry)
#   scripts/install_locked.sh telemetry    # what the image ships
#
# Needs uv (`pip install uv`). After changing dependencies in pyproject.toml, run `uv lock` and commit uv.lock.
set -euo pipefail
cd "$(dirname "$0")/.."

extras=()
for extra in "$@"; do extras+=(--extra "$extra"); done
requirements="$(mktemp)"
trap 'rm -f "$requirements"' EXIT

uv export --frozen --quiet --no-emit-project --format requirements-txt ${extras[@]+"${extras[@]}"} -o "$requirements"
python -m pip install --require-hashes -r "$requirements"
python -m pip install --no-deps -e .
