"""PostgreSQL connections. The schema itself is managed by dbmate (``db/migrations``)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Final

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from planetary_defense.application import metrics as telemetry
from planetary_defense.config import DbConfig
from planetary_defense.domain.errors import StorageError

__all__ = ["connect", "open_pool", "pooled"]

logger = logging.getLogger(__name__)


def connect(
    config: DbConfig,
    *,
    connect_timeout: int = 10,
    application_name: str = "neo-pipeline",
    **kwargs: Any,
) -> psycopg.Connection:
    """Open a new connection (autocommit off). Use it as a context manager.

    Raises:
        StorageError: If the server cannot be reached or rejects the login.
    """
    logger.debug("Connecting to %s", config)
    # A span of its own (ADR 0009): opening a connection per request is a large share of a request's time,
    # and the psycopg instrumentation only traces queries.
    with telemetry.tracer.start_as_current_span(
            "db.connect", attributes={"db.system.name": "postgresql", "server.address": config.host,
                                      "server.port": config.port, "db.namespace": config.dbname}):
        return _connect(config, connect_timeout=connect_timeout, application_name=application_name, **kwargs)


def _connect(config: DbConfig, *, connect_timeout: int, application_name: str, **kwargs: Any) -> psycopg.Connection:
    try:
        return psycopg.connect(
            host=config.host,
            port=config.port,
            dbname=config.dbname,
            user=config.user,
            password=config.password,
            sslmode=config.sslmode,
            connect_timeout=connect_timeout,
            application_name=application_name,
            **kwargs,
        )
    except psycopg.Error as exc:
        raise StorageError(f"Could not connect to PostgreSQL at {config.host}:{config.port}: {exc}") from exc


#: A small pool for the long-running servers (neo-api, neo-mcp). It keeps no connection for long: Neon suspends
#: its compute when idle, and an idle open connection could keep it awake (and spend free-tier hours). So it
#: saves the connect time within a burst of calls (an agent's several tool calls, a dashboard loading) only.
POOL_MAX_SIZE: Final = 4
POOL_MAX_IDLE_S: Final = 60.0
POOL_WAIT_S: Final = 5.0


def open_pool(config: DbConfig, *, application_name: str, max_size: int = POOL_MAX_SIZE,
              max_idle: float = POOL_MAX_IDLE_S, wait: float = POOL_WAIT_S, connect_timeout: int = 5,
              **kwargs: Any) -> ConnectionPool:
    """A pool that opens connections on demand and closes them after ``max_idle`` seconds unused.

    Connections are checked before each use, so one dropped by the server (Neon suspending) is replaced.
    Close it with ``pool.close()`` when the process ends.
    """
    return ConnectionPool(
        kwargs={"host": config.host, "port": config.port, "dbname": config.dbname, "user": config.user,
                "password": config.password, "sslmode": config.sslmode, "connect_timeout": connect_timeout,
                "application_name": application_name, **kwargs},
        min_size=0, max_size=max_size, max_idle=max_idle, timeout=wait, check=ConnectionPool.check_connection,
        open=True, name=application_name)


@contextmanager
def pooled(pool: ConnectionPool) -> Iterator[psycopg.Connection]:
    """One connection from ``pool`` for one request or tool call; committed (or rolled back) and returned after.

    Raises:
        StorageError: No connection within the pool's wait time (the database is unreachable or overloaded).
    """
    try:
        with pool.connection() as conn:
            yield conn
    except PoolTimeout as exc:
        raise StorageError(f"No database connection available within {pool.timeout:g} s") from exc
