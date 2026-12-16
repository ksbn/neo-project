#!/usr/bin/env bash
# Start a built image and check it answers the way a deploy should (scripts/smoke_url.sh), and not as root.
# CI runs it; it works locally too.
#
#   docker build -t astraea:ci . && scripts/smoke_image.sh astraea:ci
#
# The container reaches PostgreSQL on this machine (DB_PORT, DB_NAME, DB_USER, DB_PASSWORD from the environment,
# defaults: the local Docker database). Sign-in gets throwaway settings made here, never real ones (nobody signs in).
set -euo pipefail
image="${1:?usage: scripts/smoke_image.sh IMAGE}"
port="${SMOKE_PORT:-18080}"
base="http://127.0.0.1:${port}"
name="astraea-smoke-$$"

secret="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"

cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run -d --name "$name" -p "127.0.0.1:${port}:${port}" --add-host host.docker.internal:host-gateway \
    -e PORT="$port" -e AUTH_SESSION_SECRET="$secret" -e AUTH_GOOGLE_CLIENT_ID=smoke-test.apps.googleusercontent.com \
    -e AUTH_GOOGLE_CLIENT_SECRET=smoke-test-only -e AUTH_ADMIN_EMAIL=admin@example.org -e AUTH_PUBLIC_URL="$base" \
    -e DB_HOST=host.docker.internal -e DB_PORT="${DB_PORT:-5432}" -e DB_NAME="${DB_NAME:-neo_db}" \
    -e DB_USER="${DB_USER:-postgres}" -e DB_PASSWORD="${DB_PASSWORD:-}" -e DB_SSLMODE=disable \
    "$image" >/dev/null

fail() { echo "FAIL: $*" >&2; echo "--- container log" >&2; docker logs "$name" >&2 || true; exit 1; }

"$(dirname "$0")/smoke_url.sh" "$base" || fail "the container did not answer like a deploy should"
user="$(docker exec "$name" id -u)"
[ "$user" = 10001 ] || fail "runs as uid $user, expected the unprivileged 10001"
echo "ok  runs as uid 10001, not root"
