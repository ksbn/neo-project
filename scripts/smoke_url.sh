#!/usr/bin/env bash
# Check a running ASTRAEA answers the way a deploy should: up, reaching its database, and private.
#
#   scripts/smoke_url.sh https://astraea-....run.app
#
# The deploy workflow runs it against the new revision's own URL before it gets any traffic; smoke_image.sh runs
# it against a local container. Exits non-zero at the first wrong answer.
set -euo pipefail
base="${1:?usage: scripts/smoke_url.sh BASE_URL}"
base="${base%/}"

status() { curl -s -o /dev/null -w '%{http_code}' --max-time 15 "${base}$1" || true; }

for _ in $(seq 30); do  # a new revision may still be starting (or Neon waking up)
    [ "$(status /livez)" = 200 ] && break
    sleep 2
done

check() {  # path, expected status, what it proves; three tries, for a cold start
    local got
    for _ in 1 2 3; do
        got="$(status "$1")"
        [ "$got" = "$2" ] && { echo "ok  $1 -> $2  $3"; return 0; }
        sleep 2
    done
    echo "FAIL: $1 answered $got, expected $2 ($3)" >&2
    return 1
}
check /livez 200 "the server is up"
check /readyz 200 "it reaches the database"
check /login.html 200 "the login page is served"
check /api/v1/summary 401 "the API needs a session"
check / 303 "pages redirect to the login"
