"""/livez and /readyz: what Cloud Run probes and the CI image check ask (not part of openapi.yaml)."""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext

import psycopg
import pytest
from fastapi.testclient import TestClient

from planetary_defense.api import auth as sessions
from planetary_defense.api.app import create_app
from planetary_defense.config import AuthConfig
from planetary_defense.domain.errors import StorageError

LOGIN = AuthConfig("operator", sessions.hash_password("pw", salt=b"0123456789abcdef"), "s" * 48,
                   session_hours=12, cookie_secure=False)


def no_database() -> AbstractContextManager[psycopg.Connection]:
    raise StorageError("Could not connect to PostgreSQL")


def client(open_connection, auth: AuthConfig | None = LOGIN) -> TestClient:
    return TestClient(create_app(open_connection, auth=auth), raise_server_exceptions=False,
                      follow_redirects=False)


@pytest.mark.parametrize("auth", [LOGIN, None])
def test_live_needs_neither_a_session_nor_the_database(auth):
    response = client(no_database, auth).get("/livez")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["Cache-Control"] == "no-store"


def test_ready_checks_the_database_without_a_session(conn):
    response = client(lambda: nullcontext(conn)).get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_not_ready_says_whether_not_why(caplog):
    response = client(no_database).get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}  # no hostnames or driver messages to the public
    assert "Readiness check failed: StorageError" in caplog.text


def test_health_routes_do_not_open_anything_else(conn):
    private = client(lambda: nullcontext(conn))

    assert private.get("/api/v1/summary").status_code == 401
    assert private.get("/").status_code == 303  # pages still redirect to the login
