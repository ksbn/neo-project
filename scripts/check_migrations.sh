#!/usr/bin/env bash
# Checks a branch's migrations against the branch it merges into (CI runs it on every PR; it works locally too):
#
#   scripts/check_migrations.sh origin/main
#
# 1. Migrations that already exist on the base branch are never edited, renamed or deleted. Production records
#    only the version of each applied file (dbmate keeps no checksum), so an edit would never reach a database
#    that has already applied it, and that database would quietly differ from a fresh one. Add a new file instead.
# 2. New migrations avoid statements that break the version still running: production is migrated *before*
#    the new code takes traffic (ADR 0011), so for a few minutes the old code runs on the new schema. Split such
#    a change into expand (add, backfill) and, in a later release, contract (drop). When a statement is safe
#    anyway (a table nothing reads yet, a column the running code never uses), end its line with
#    "-- safe: <why>" so the reason is reviewed with the change.
#
# Only the "-- migrate:up" section is checked, and comment lines are ignored. Indexes are not flagged: each
# migration runs in one transaction, which rules out CREATE INDEX CONCURRENTLY, and these tables are small.
set -euo pipefail
base="${1:?usage: scripts/check_migrations.sh BASE_REF (e.g. origin/main)}"
dir=db/migrations
failed=0

changed="$(git diff --name-status --no-renames "$base"...HEAD -- "$dir" | grep -v '^A' || true)"
if [ -n "$changed" ]; then
    echo "These migrations already exist on $base and must not change (add a new migration instead):" >&2
    echo "$changed" >&2
    failed=1
fi

# One pattern per kind of change the running version can't cope with.
unsafe='drop[[:space:]]+(column|table)'
unsafe+='|rename[[:space:]]+(column|to)'
unsafe+='|alter[[:space:]]+column[[:space:]].*[[:space:]](type|set[[:space:]]+data[[:space:]]+type)[[:space:]]'
unsafe+='|set[[:space:]]+not[[:space:]]+null'
added="$(git diff --name-only --diff-filter=A "$base"...HEAD -- "$dir")"
for file in $added; do
    up="$(awk '/^-- migrate:down/ {exit} /^[[:space:]]*--/ {next} {print FNR": "$0}' "$file" | grep -v -- '-- safe:' || true)"
    # ADD COLUMN ... NOT NULL without a DEFAULT fails on a table with rows, and the old code would not fill it.
    hits="$( { echo "$up" | grep -iE "$unsafe"
               echo "$up" | grep -iE 'add[[:space:]]+column.*not[[:space:]]+null' | grep -viE 'default'
             } | sort -n -u || true)"
    if [ -n "$hits" ]; then
        echo "$file: unsafe while the previous version still runs (expand/contract, or '-- safe: <why>'):" >&2
        echo "$hits" | sed 's/^/  line /' >&2
        failed=1
    fi
done

if [ "$failed" = 0 ]; then
    echo "Migrations OK: $(echo "$added" | grep -c . || true) new, none of the existing ones changed."
fi
exit "$failed"
