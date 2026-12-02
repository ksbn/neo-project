"""Apply pending dbmate migrations with psycopg: for hosts dbmate itself can't reach (Neon).

dbmate's Postgres driver (Go ``lib/pq``) rejects SCRAM logins with a low iteration count (``i=1``), which is
what Neon uses for its generated passwords, so dbmate can't sign in to Neon at all. This module does what
``dbmate up --strict`` does, through libpq (the library the app and ``psql`` use), and stays compatible with
dbmate: the same ``db/migrations/*.sql`` files (their ``-- migrate:up`` section), the same
``schema_migrations`` table, one transaction per migration, and strict ordering (a pending migration older
than the newest applied one is an error, never silently applied out of order). Local development and CI keep
using dbmate.

    python -m planetary_defense.infrastructure.migrate            # DB_* settings from the environment / .env

Exit codes: 0 up to date, 1 configuration, 4 database unreachable, 6 a migration failed or is out of order.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, LiteralString, cast

import psycopg

logger = logging.getLogger(__name__)

MIGRATIONS_DIR: Final = Path(__file__).resolve().parents[3] / "db" / "migrations"
LOCK_KEY: Final = 5_524_522  # pg_advisory_lock key: two runs never apply migrations at the same time
_UP: Final = re.compile(r"^-- migrate:up[^\n]*\n(.*?)(?=^-- migrate:down|\Z)", re.S | re.M)
_VERSION: Final = re.compile(r"^(\d+)_")


class MigrationError(Exception):
    """A migration failed, or is out of order (strict mode)."""


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    up_sql: str


def load(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Every migration in version order, with its ``-- migrate:up`` section."""
    found = []
    for path in sorted(directory.glob("*.sql")):
        version = _VERSION.match(path.name)
        if version is None:
            raise MigrationError(f"{path.name}: the file name must start with a version number")
        if re.search(r"^-- migrate:up[^\n]*transaction:false", path.read_text(), re.M):
            raise MigrationError(f"{path.name}: 'transaction:false' migrations are not supported here")
        up = _UP.search(path.read_text())
        if up is None or not up.group(1).strip():
            raise MigrationError(f"{path.name} has no '-- migrate:up' section")
        found.append(Migration(version.group(1), path.name, up.group(1)))
    return found


def apply(conn: psycopg.Connection, migrations: Sequence[Migration], *, strict: bool = True) -> list[str]:
    """Apply the pending migrations; their file names, in order. Raises MigrationError."""
    with conn.transaction():
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(version varchar(128) PRIMARY KEY)")  # dbmate's own definition
    conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
    conn.commit()
    try:
        applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        conn.commit()
        pending = [m for m in migrations if m.version not in applied]
        if strict and pending and applied and min(m.version for m in pending) < max(applied):
            late = next(m for m in pending if m.version < max(applied))
            raise MigrationError(f"{late.name} is older than the newest applied migration ({max(applied)}); "
                                 "rename it to a new timestamp")
        done = []
        for m in pending:
            try:
                with conn.transaction():
                    conn.execute(cast(LiteralString, m.up_sql))  # trusted: files from db/migrations in this repo
                    conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (m.version,))
            except psycopg.Error as exc:
                raise MigrationError(f"{m.name} failed and was rolled back: {exc}") from exc
            logger.info("Applied: %s", m.name)
            done.append(m.name)
        return done
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        conn.commit()


def main(argv: Sequence[str] | None = None) -> int:  # pragma: no cover - wiring, tested through apply()
    from planetary_defense.config import Settings
    from planetary_defense.domain.errors import ConfigError, StorageError
    from planetary_defense.infrastructure.db import connect

    parser = argparse.ArgumentParser(description="Apply pending db/migrations with psycopg (dbmate-compatible).")
    parser.add_argument("--dir", type=Path, default=MIGRATIONS_DIR, help="Migrations folder (default: db/migrations).")
    args = parser.parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    try:
        migrations = load(args.dir)
        with connect(Settings.load().db(), connect_timeout=15, application_name="neo-migrate") as conn:
            done = apply(conn, migrations)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1
    except StorageError as exc:
        logger.error("%s", exc)
        return 4
    except MigrationError as exc:
        logger.error("%s", exc)
        return 6
    logger.info("Up to date: %d applied now, %d migrations in total", len(done), len(migrations))
    return 0


if __name__ == "__main__":
    sys.exit(main())
