"""The operator login (ADR 0007): hashing, signed sessions, and a private app behind them."""

from __future__ import annotations

import json
import shutil
import subprocess
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from planetary_defense.api import auth as sessions
from planetary_defense.api.app import STATIC, create_app
from planetary_defense.api.errors import RateLimiter
from planetary_defense.config import AuthConfig, Settings
from planetary_defense.domain.errors import ConfigError

from .conftest import TODAY
from contract import ContractClient

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
PASSWORD = "correct horse battery staple"
HASH = sessions.hash_password(PASSWORD, salt=b"0123456789abcdef")
SECRET = "s" * 48
CONFIG = AuthConfig("operator", HASH, SECRET, session_hours=12, cookie_secure=False)  # TestClient speaks http


# --------------------------------------------------------------------------- hashing and tokens


def test_passwords_are_stored_as_scrypt_hashes():
    assert HASH.startswith("scrypt:16384:8:1:") and "$" not in HASH and PASSWORD not in HASH
    assert sessions.verify_password(PASSWORD, HASH)
    assert not sessions.verify_password("wrong", HASH)
    assert sessions.hash_password(PASSWORD) != sessions.hash_password(PASSWORD)  # a new salt each time
    for broken in ("", "scrypt:1:2", "bcrypt:a:b:c:d:e", "scrypt:x:8:1:AAAA:AAAA", "scrypt$16384$8$1$a$b"):
        assert not sessions.verify_password(PASSWORD, broken)


def test_a_wrong_username_fails_like_a_wrong_password():
    assert sessions.check_credentials(CONFIG, "operator", PASSWORD)
    assert not sessions.check_credentials(CONFIG, "admin", PASSWORD)
    assert not sessions.check_credentials(CONFIG, "operator", "nope")


def test_session_tokens_are_signed_and_expire():
    token, session = sessions.issue(CONFIG, NOW)
    assert session.expires_at == NOW + timedelta(hours=12)
    assert sessions.read(CONFIG, token, NOW + timedelta(hours=11)) == session
    assert sessions.read(CONFIG, token, NOW + timedelta(hours=12)) is None  # expired
    payload, signature = token.split(".")
    forged = sessions._b64(b"operator|9999999999")
    for bad in (None, "", "garbage", f"{forged}.{signature}", f"{payload}.{signature[:-2]}AA", token + ".x"):
        assert sessions.read(CONFIG, bad, NOW) is None, bad
    other_secret = AuthConfig("operator", HASH, "t" * 48)
    assert sessions.read(other_secret, token, NOW) is None  # rotating the secret signs everyone out
    renamed = AuthConfig("someone", HASH, SECRET)
    assert sessions.read(renamed, token, NOW) is None


# --------------------------------------------------------------------------- settings


def test_without_a_password_hash_there_is_no_login():
    assert Settings({}).auth() is None


def test_auth_required_fails_closed():
    with pytest.raises(ConfigError, match="AUTH_PASSWORD_HASH is not set"):
        Settings({"AUTH_REQUIRED": "true"}).auth()


@pytest.mark.parametrize(("env", "match"), [
    ({"AUTH_PASSWORD_HASH": "plain-text-password"}, "not a hash"),
    ({"AUTH_PASSWORD_HASH": HASH}, "AUTH_SESSION_SECRET must be at least 32"),
    ({"AUTH_PASSWORD_HASH": HASH, "AUTH_SESSION_SECRET": SECRET, "AUTH_SESSION_HOURS": "0"}, "AUTH_SESSION_HOURS"),
    ({"AUTH_PASSWORD_HASH": HASH, "AUTH_SESSION_SECRET": SECRET, "AUTH_COOKIE_SECURE": "maybe"}, "AUTH_COOKIE_SECURE"),
])
def test_bad_login_settings_are_config_errors(env, match):
    with pytest.raises(ConfigError, match=match):
        Settings(env).auth()


def test_login_settings_defaults_and_secrets_stay_out_of_repr():
    config = Settings({"AUTH_PASSWORD_HASH": HASH, "AUTH_SESSION_SECRET": SECRET}).auth()
    assert config is not None
    assert (config.username, config.session_hours, config.cookie_secure) == ("operator", 12.0, True)
    assert HASH not in repr(config) and SECRET not in repr(config)


# --------------------------------------------------------------------------- the private app


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


def private_app(conn, clock: Clock, config: AuthConfig = CONFIG, logins: RateLimiter | None = None):
    return create_app(lambda: nullcontext(conn), today=lambda: TODAY, auth=config, clock=clock,
                      read_limiter=RateLimiter(10_000, 1_000), write_limiter=RateLimiter(10_000, 1_000),
                      login_limiter=logins or RateLimiter(10_000, 1_000))


@pytest.fixture
def private(seeded, clock) -> ContractClient:
    return ContractClient(TestClient(private_app(seeded, clock), raise_server_exceptions=False,
                                     follow_redirects=False))


def sign_in(api: ContractClient, password: str = PASSWORD, username: str = "operator"):
    return api.post("/auth/login", json={"username": username, "password": password})


def test_the_api_needs_a_session(private):
    r = private.get("/objects")
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"
    assert r.headers["X-Request-ID"] == r.json()["request_id"]  # the 401 is a full ErrorResponse
    assert private.get("/auth/session").status_code == 401


def test_pages_redirect_to_the_login_and_keep_where_you_were(private):
    for path, target in (("/", "%2F"), ("/?q=zoozve", "%2F%3Fq%3Dzoozve"), ("/media/space.mp4", "%2Fmedia%2Fspace.mp4"),
                         ("/api/docs", "%2Fapi%2Fdocs"), ("/api/openapi.yaml", "%2Fapi%2Fopenapi.yaml"),
                         ("/viewport.html?id=1", "%2Fviewport.html%3Fid%3D1")):
        r = private.client.get(path)
        assert r.status_code == 303 and r.headers["location"] == f"/login.html?next={target}", path


def test_the_login_page_and_what_it_loads_are_open(private):
    for path in ("/login.html", "/login.js", "/nav.js", "/api.js", "/dom.js", "/app.css"):
        assert private.client.get(path).status_code == 200, path
    assert private.client.get("/app.js").status_code == 303  # the dashboard itself is not


def test_signing_in_sets_a_strict_http_only_cookie(private):
    r = sign_in(private)
    assert r.status_code == 204
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{sessions.COOKIE}=")
    for attribute in ("HttpOnly", "Max-Age=43200", "Path=/", "SameSite=strict"):
        assert attribute in cookie, attribute
    assert private.get("/objects").status_code == 200
    session = private.get("/auth/session").json()
    assert session == {"auth_enabled": True, "username": "operator", "expires_at": "2026-11-30T00:00:00Z"}
    assert private.client.get("/").status_code == 200


def test_the_deployed_cookie_is_secure(seeded, clock):
    secure = AuthConfig("operator", HASH, SECRET, cookie_secure=True)
    api = ContractClient(TestClient(private_app(seeded, clock, secure), base_url="https://testserver"))
    assert "Secure" in sign_in(api).headers["set-cookie"]


@pytest.mark.parametrize(("username", "password"), [("operator", "wrong"), ("admin", PASSWORD)])
def test_wrong_credentials_get_one_answer(private, username, password):
    r = sign_in(private, password, username)
    assert r.status_code == 401 and r.json()["code"] == "INVALID_CREDENTIALS"
    assert r.json()["message"] == "Wrong username or password." and "set-cookie" not in r.headers


def test_signing_out_clears_the_cookie(private):
    sign_in(private)
    r = private.post("/auth/logout")
    assert r.status_code == 204
    cleared = r.headers["set-cookie"]
    assert cleared.startswith(f"{sessions.COOKIE}=") and "Max-Age=0" in cleared
    assert private.get("/objects").status_code == 401


def test_an_expired_session_needs_a_new_sign_in(private, clock):
    sign_in(private)
    clock.now = NOW + timedelta(hours=12, seconds=1)
    assert private.get("/objects").json()["code"] == "UNAUTHENTICATED"


def test_a_tampered_cookie_is_rejected(private):
    sign_in(private)
    token = private.client.cookies[sessions.COOKIE]
    private.client.cookies.clear()
    private.client.cookies.set(sessions.COOKIE, token[:-3] + "AAA")
    assert private.get("/objects").status_code == 401


def test_login_attempts_are_rate_limited(seeded, clock):
    api = ContractClient(TestClient(private_app(seeded, clock, logins=RateLimiter(2, 0.001)),
                                    raise_server_exceptions=False))
    assert [sign_in(api, "wrong").status_code for _ in range(3)] == [401, 401, 429]
    assert sign_in(api).status_code == 429  # even the right password waits


@pytest.mark.parametrize(("body", "status"), [
    (b"{not json", 400), (b'{"username": "operator"}', 422), (b'{"username": 1, "password": "x"}', 422),
    (b'{"username": "o", "password": "p", "role": "admin"}', 422),
])
def test_bad_login_bodies(private, body, status):
    r = private.post("/auth/login", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == status


def test_without_a_login_configured_everything_stays_open(api):
    assert api.get("/auth/session").json() == {"auth_enabled": False, "username": None, "expires_at": None}
    r = sign_in(api)
    assert r.status_code == 204 and "set-cookie" not in r.headers
    assert api.get("/objects").status_code == 200


# --------------------------------------------------------------------------- the browser side


def test_the_dashboard_signs_in_through_the_contract():
    api_js = (STATIC / "api.js").read_text()
    assert 'request("/auth/login", { ...opts, method: "POST", body })' in api_js
    assert 'data?.code === "UNAUTHENTICATED"' in api_js and "toLogin()" in api_js
    login_js = (STATIC / "login.js").read_text()
    assert "fetch(" not in login_js and 'from "./nav.js"' in login_js and "safeNext(" in login_js
    assert 'id="sign-out"' in (STATIC / "index.html").read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_after_signing_in_only_paths_on_this_site_are_followed():
    cases = {"/": "/", "/?q=zoozve": "/?q=zoozve", "//evil.example": "/", "/\\evil.example": "/",
             "https://evil.example": "/", "javascript:alert(1)": "/", "/login.html?next=/": "/", "/a\nb": "/",
             "": "/"}
    script = (f"import {{ safeNext }} from {json.dumps((STATIC / 'nav.js').as_uri())};"
              f"const cases = {json.dumps(list(cases))};"
              "console.log(JSON.stringify(cases.map(safeNext)));")
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30,
                         cwd=Path(__file__).parent)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == list(cases.values())
