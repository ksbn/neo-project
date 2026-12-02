"""The dbmate-compatible migrator used where dbmate can't connect (Neon), against an empty throwaway schema."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from planetary_defense.config import DbConfig, Settings
from planetary_defense.domain.errors import ConfigError, StorageError
from planetary_defense.infrastructure.db import connect
from planetary_defense.infrastructure.migrate import MIGRATIONS_DIR, Migration, MigrationError, apply, load


@pytest.fixture
def empty() -> Iterator[psycopg.Connection]:
    """A connection whose search_path is a new, empty schema (dropped afterwards). Commits are real."""
    try:
        cfg: DbConfig = Settings.load().db()
        admin = connect(cfg, connect_timeout=3, autocommit=True)
    except (ConfigError, StorageError) as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"migrate_{uuid.uuid4().hex[:8]}"
    with admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            with connect(cfg, connect_timeout=3, options=f"-c search_path={name}") as conn:
                yield conn
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


def versions(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    conn.commit()
    return [r[0] for r in rows]


def test_the_repository_migrations_load_in_version_order():
    migrations = load()
    assert len(migrations) == len(list(MIGRATIONS_DIR.glob("*.sql"))) >= 10
    assert [m.version for m in migrations] == sorted(m.version for m in migrations)
    assert all("-- migrate:down" not in m.up_sql and m.up_sql.strip() for m in migrations)


def test_all_migrations_apply_once_and_are_recorded_like_dbmate(empty):
    migrations = load()
    assert apply(empty, migrations) == [m.name for m in migrations]
    assert versions(empty) == [m.version for m in migrations]
    tables = {r[0] for r in empty.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()").fetchall()}
    assert {"asteroids", "watchlist", "watchlist_proposals", "schema_migrations"} <= tables
    assert apply(empty, migrations) == []  # nothing pending: safe to run on every schedule


def test_only_new_migrations_are_applied(empty):
    migrations = load()
    apply(empty, migrations[:-2])
    assert apply(empty, migrations) == [m.name for m in migrations[-2:]]


def test_an_older_pending_migration_is_refused_in_strict_mode(empty):
    first, second, third = (Migration(v, f"{v}_m.sql", f"CREATE TABLE t{v} (id int);") for v in ("1", "2", "3"))
    apply(empty, [first, third])
    with pytest.raises(MigrationError, match="older than the newest applied migration"):
        apply(empty, [first, second, third])
    assert versions(empty) == ["1", "3"]
    assert apply(empty, [first, second, third], strict=False) == ["2_m.sql"]


def test_a_failing_migration_is_rolled_back_and_not_recorded(empty):
    good = Migration("1", "1_good.sql", "CREATE TABLE good (id int);")
    bad = Migration("2", "2_bad.sql", "CREATE TABLE half (id int); SELECT no_such_column FROM good;")
    with pytest.raises(MigrationError, match="2_bad.sql failed and was rolled back"):
        apply(empty, [good, bad])
    assert versions(empty) == ["1"]
    assert empty.execute("SELECT to_regclass('half')").fetchone() == (None,)  # nothing half-applied


def test_files_without_an_up_section_or_version_are_rejected(tmp_path: Path):
    (tmp_path / "20260101000000_x.sql").write_text("-- just a comment\n")
    with pytest.raises(MigrationError, match="no '-- migrate:up' section"):
        load(tmp_path)
    (tmp_path / "20260101000000_x.sql").unlink()
    (tmp_path / "notes.sql").write_text("-- migrate:up\nSELECT 1;\n")
    with pytest.raises(MigrationError, match="must start with a version number"):
        load(tmp_path)
