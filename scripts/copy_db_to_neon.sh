#!/bin/bash
# Copy the local database (schema, data and dbmate's migration record) into an EMPTY Neon database.
#
#   NEON_URL='postgresql://neondb_owner:...@ep-....neon.tech/neondb?sslmode=require' scripts/copy_db_to_neon.sh
#
# Use Neon's *direct* (non-pooled) connection string for this. The URL is passed to the containers through
# the environment, so it is never printed or shown in the process list. pg_dump runs in the local
# neo_postgres container and psql in a postgres:17 container: nothing to install. Refuses to run if the
# target already has tables.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${NEON_URL:?Set NEON_URL to the direct connection string from the Neon console, see docs/deploy.md}"
set -a; source .env; set +a

neon_psql() {  # psql against Neon; arguments after the function name go to psql
    docker run --rm -i -e NEON_URL postgres:17 sh -c 'exec psql "$NEON_URL" "$@"' psql "$@"
}

existing=$(neon_psql -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")
if [ "$existing" != "0" ]; then
    echo "The Neon database already has $existing tables; copy only into an empty database." >&2
    exit 3
fi

echo "Copying $DB_NAME to Neon..."
docker exec neo_postgres pg_dump -U "$DB_USER" -d "$DB_NAME" --no-owner --no-privileges \
    | neon_psql --quiet --set ON_ERROR_STOP=1
echo "Neon now has $(neon_psql -tAc 'SELECT count(*) FROM asteroids') asteroids and" \
     "$(neon_psql -tAc 'SELECT count(*) FROM schema_migrations') migrations recorded."
