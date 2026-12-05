#!/usr/bin/env bash
# Start a built image and check it answers the way a deploy should (CI runs it; it works locally too).
#
#   docker build -t astraea:ci . && scripts/smoke_image.sh astraea:ci
#
# The container reaches PostgreSQL on this machine (DB_PORT, DB_NAME, DB_USER, DB_PASSWORD from the environment,
# defaults: the local Docker database). It signs in with a throwaway password and secret made here, never real ones.
set -euo pipefail
image="${1:?usage: scripts/smoke_image.sh IMAGE}"
port="${SMOKE_PORT:-18080}"
base="http://127.0.0.1:${port}"
name="astraea-smoke-$$"

hash="$(docker run --rm "$image" python -c \
    'from planetary_defense.api.auth import hash_password; print(hash_password("smoke-test-only"))')"
secret="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"

cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run -d --name "$name" -p "127.0.0.1:${port}:${port}" --add-host host.docker.internal:host-gateway \
    -e PORT="$port" -e AUTH_PASSWORD_HASH="$hash" -e AUTH_SESSION_SECRET="$secret" \
    -e DB_HOST=host.docker.internal -e DB_PORT="${DB_PORT:-5432}" -e DB_NAME="${DB_NAME:-neo_db}" \
    -e DB_USER="${DB_USER:-postgres}" -e DB_PASSWORD="${DB_PASSWORD:-}" -e DB_SSLMODE=disable \
    "$image" >/dev/null

fail() { echo "FAIL: $*" >&2; echo "--- container log" >&2; docker logs "$name" >&2 || true; exit 1; }
status() { curl -s -o /dev/null -w '%{http_code}' --max-time 5 "${base}$1" || true; }

for _ in $(seq 30); do
    [ "$(status /livez)" = 200 ] && break
    [ "$(docker inspect -f '{{.State.Running}}' "$name")" = true ] || fail "the container exited"
    sleep 1
done

check() {  # path, expected status, what it proves
    local got; got="$(status "$1")"
    [ "$got" = "$2" ] || fail "$1 answered $got, expected $2 ($3)"
    echo "ok  $1 -> $2  $3"
}
check /livez 200 "the server is up"
check /readyz 200 "it reaches the database"
check /login.html 200 "the login page is served"
check /api/v1/summary 401 "the API needs a session"
check / 303 "pages redirect to the login"
user="$(docker exec "$name" id -u)"
[ "$user" = 10001 ] || fail "runs as uid $user, expected the unprivileged 10001"
echo "ok  runs as uid 10001, not root"
