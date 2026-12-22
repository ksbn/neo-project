#!/usr/bin/env bash
# Print the database schema that db/migrations produce, in a stable form for db/schema.sql.
#
#   scripts/schema_dump.sh > db/schema.sql      # after adding a migration: commit the result with it
#   scripts/schema_dump.sh | diff -u db/schema.sql -   # what CI checks
#   scripts/schema_dump.sh --live | diff -u db/schema.sql -   # does a real database (Neon) still match?
#
# Without DATABASE_URL it starts a throwaway PostgreSQL 18 (the version Neon runs) on this machine, applies every
# migration with dbmate, dumps it and removes the container, so the local database is never touched. With
# DATABASE_URL (CI, after its migration step) it dumps that database instead. With --live it dumps the database
# named by DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD and DB_SSLMODE (the app's own settings), read-only: the
# weekly drift check (.github/workflows/schema-drift.yml) compares production with the migrations this way. The
# password goes to pg_dump as an environment variable, never on a command line.
#
# The committed file shows a reviewer the schema a migration really leads to, and CI fails when the two
# disagree, so the schema can't drift from the migrations unnoticed.
set -euo pipefail
cd "$(dirname "$0")/.."
# Same images as .github/workflows/ci.yml.
postgres_image="postgres:18@sha256:64c8b0d31e4ab6ea665e8426ea406a94bf52de3c05b3a4a8bf713704eefa9328"
dbmate_image="ghcr.io/amacneil/dbmate:2.37.0@sha256:0101fcc9999596f4a6930e5627296cd91f3bfa225e3e8c1699fc00881e439cc6"

# pg_dump's header, SET lines and the random \restrict key (pg_dump 18) change from run to run: drop them, and
# collapse the blank lines they leave.
normalize() {
    grep -v -E '^(--|\\restrict |\\unrestrict |SET |SELECT pg_catalog\.set_config)' | cat -s | sed -e '/./,$!d'
}

dump() {  # $1: connection URL reachable from the host network (Linux, e.g. CI)
    docker run --rm --network host "$postgres_image" \
        pg_dump --schema-only --no-owner --no-privileges --no-comments "$1" | normalize
}

if [ "${1:-}" = "--live" ]; then
    : "${DB_HOST:?--live needs DB_HOST}" "${DB_NAME:?--live needs DB_NAME}" "${DB_USER:?--live needs DB_USER}"
    PGHOST="$DB_HOST" PGPORT="${DB_PORT:-5432}" PGDATABASE="$DB_NAME" PGUSER="$DB_USER" \
        PGPASSWORD="${DB_PASSWORD:-}" PGSSLMODE="${DB_SSLMODE:-require}" PGOPTIONS="-c default_transaction_read_only=on" \
        docker run --rm -e PGHOST -e PGPORT -e PGDATABASE -e PGUSER -e PGPASSWORD -e PGSSLMODE -e PGOPTIONS \
        "$postgres_image" pg_dump --schema-only --no-owner --no-privileges --no-comments | normalize
    exit 0
fi

if [ -n "${DATABASE_URL:-}" ]; then
    dump "$DATABASE_URL"
    exit 0
fi

name="astraea-schema-$$"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run -d --name "$name" -e POSTGRES_PASSWORD=schema -e POSTGRES_DB=schema "$postgres_image" >/dev/null
# dbmate joins the throwaway server's network, so nothing is published on this machine's ports.
docker run --rm --network "container:$name" -v "$PWD/db/migrations:/db/migrations:ro" \
    -e DATABASE_URL="postgres://postgres:schema@127.0.0.1:5432/schema?sslmode=disable" "$dbmate_image" \
    --wait --no-dump-schema -d /db/migrations up --strict >&2
docker exec "$name" pg_dump --schema-only --no-owner --no-privileges --no-comments -U postgres schema | normalize
