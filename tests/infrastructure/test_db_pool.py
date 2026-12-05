"""The connection pool for neo-api and neo-mcp (db.open_pool): reuse within a burst, nothing kept when idle."""

from __future__ import annotations

import time
from dataclasses import replace

import psycopg
import pytest

from planetary_defense.config import DbConfig
from planetary_defense.domain.errors import StorageError
from planetary_defense.infrastructure.db import open_pool, pooled


def backend_pid(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT pg_backend_pid()").fetchone()
    assert row is not None
    return row[0]


def test_a_burst_of_calls_reuses_one_connection(db_schema: tuple[DbConfig, str]):
    cfg, _ = db_schema
    pool = open_pool(cfg, application_name="pool-test")
    try:
        pids = []
        for _ in range(5):
            with pooled(pool) as conn:
                pids.append(backend_pid(conn))
        assert len(set(pids)) == 1 and pool.get_stats()["connections_num"] == 1
    finally:
        pool.close()


def test_a_failed_call_leaves_a_usable_connection(db_schema: tuple[DbConfig, str]):
    cfg, _ = db_schema
    pool = open_pool(cfg, application_name="pool-test")
    try:
        with pytest.raises(psycopg.errors.UndefinedTable), pooled(pool) as conn:
            conn.execute("SELECT * FROM no_such_table")
        with pooled(pool) as conn:  # rolled back on return, not left in a failed transaction
            assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        pool.close()


def test_idle_connections_are_closed_so_neon_can_sleep(db_schema: tuple[DbConfig, str]):
    cfg, _ = db_schema
    pool = open_pool(cfg, application_name="pool-test", max_idle=0.5)
    try:
        with pooled(pool):
            pass
        assert pool.get_stats()["pool_size"] == 1
        deadline = time.monotonic() + 10
        while pool.get_stats()["pool_size"] and time.monotonic() < deadline:
            time.sleep(0.2)
        assert pool.get_stats()["pool_size"] == 0  # min_size is 0: nothing held open while idle
    finally:
        pool.close()


def test_an_unreachable_database_is_a_storage_error_not_a_hang():
    unreachable = replace(DbConfig.from_mapping({"DB_NAME": "x", "DB_USER": "x", "DB_PASSWORD": "x"}),
                          host="127.0.0.1", port=1)
    pool = open_pool(unreachable, application_name="pool-test", wait=0.5, connect_timeout=1)
    try:
        started = time.monotonic()
        with pytest.raises(StorageError, match="No database connection"), pooled(pool):
            pass
        assert time.monotonic() - started < 5
    finally:
        pool.close()
