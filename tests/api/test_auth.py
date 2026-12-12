"""The operator login (ADR 0007): hashing, signed sessions, and a private app behind them."""

from __future__ import annotations

import json
import shutil
import subprocess
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from planetary_defense.api import auth as sessions
from planetary_defense.api.app import STATIC, create_app
from planetary_defense.api.errors import RateLimiter
from planetary_defense.config import AuthConfig, Settings
from planetary_defense.domain.errors import ConfigError

from .conftest import TODAY, ZOOZVE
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


# --------------------------------------------------------------------------- the shared demo account

DEMO_PASSWORD = "demo password for visitors"
DEMO_HASH = sessions.hash_password(DEMO_PASSWORD, salt=b"fedcba9876543210")
DEMO_LAST_DAY = date(2026, 11, 30)  # works until 01/12/2026 00:00 UTC; NOW is 29/11/2026 12:00
WITH_DEMO = AuthConfig("operator", HASH, SECRET, session_hours=12, cookie_secure=False, demo_username="demo",
                       demo_password_hash=DEMO_HASH, demo_until=DEMO_LAST_DAY)


def test_each_account_signs_in_only_with_its_own_password():
    assert sessions.check_credentials(WITH_DEMO, "operator", PASSWORD) == "operator"
    assert sessions.check_credentials(WITH_DEMO, "demo", DEMO_PASSWORD) == "demo"
    assert sessions.check_credentials(WITH_DEMO, "demo", PASSWORD) is None
    assert sessions.check_credentials(WITH_DEMO, "operator", DEMO_PASSWORD) is None
    assert sessions.check_credentials(CONFIG, "demo", DEMO_PASSWORD) is None  # no demo configured


def test_demo_sessions_never_outlive_the_last_day():
    token, session = sessions.issue(WITH_DEMO, NOW, "demo")
    assert session == sessions.Session("demo", NOW + timedelta(hours=12))  # the end is further away
    late = datetime(2026, 11, 30, 20, 0, tzinfo=UTC)
    late_token, late_session = sessions.issue(WITH_DEMO, late, "demo")
    assert late_session.expires_at == datetime(2026, 12, 1, tzinfo=UTC)  # cut at the end, not late + 12 h
    assert sessions.read(WITH_DEMO, late_token, late + timedelta(hours=3)) == late_session
    assert sessions.read(WITH_DEMO, late_token, late + timedelta(hours=4)) is None

    longer = AuthConfig("operator", HASH, SECRET, demo_username="demo", demo_password_hash=DEMO_HASH,
                        demo_until=date(2026, 12, 31))
    token, _ = sessions.issue(longer, late, "demo")  # issued while the demo ran until 31/12
    assert sessions.read(longer, token, late + timedelta(hours=5)) is not None
    assert sessions.read(WITH_DEMO, token, late + timedelta(hours=5)) is None  # shortening it ends sessions too
    assert sessions.read(CONFIG, token, late) is None  # and removing the demo signs it out


def test_the_operator_is_unaffected_by_the_demo_end_date():
    token, session = sessions.issue(WITH_DEMO, datetime(2026, 11, 30, 20, 0, tzinfo=UTC))
    assert session.username == "operator" and session.expires_at == datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    assert sessions.read(WITH_DEMO, token, datetime(2026, 12, 1, 7, 0, tzinfo=UTC)) == session


def test_the_demo_account_has_the_operators_rights(seeded, clock, caplog):
    api = ContractClient(TestClient(private_app(seeded, clock, WITH_DEMO), raise_server_exceptions=False))
    caplog.set_level("INFO")
    r = sign_in(api, DEMO_PASSWORD, "demo")
    assert r.status_code == 204 and "Max-Age=43200" in r.headers["set-cookie"]
    assert api.get("/auth/session").json()["username"] == "demo"
    assert api.get("/objects").status_code == 200
    assert api.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"}).status_code == 201
    assert "Demo account demo signed in" in caplog.text


def test_after_its_last_day_the_demo_login_says_so_only_to_who_knows_the_password(seeded, clock):
    api = ContractClient(TestClient(private_app(seeded, clock, WITH_DEMO), raise_server_exceptions=False))
    clock.now = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    r = sign_in(api, DEMO_PASSWORD, "demo")
    assert r.status_code == 401 and r.json()["code"] == "INVALID_CREDENTIALS"
    assert r.json()["message"] == "This demo access ended on 30/11/2026." and "set-cookie" not in r.headers
    assert sign_in(api, "a guess", "demo").json()["message"] == "Wrong username or password."
    assert sign_in(api).status_code == 204  # the operator still signs in


@pytest.mark.parametrize("written", ["2026-11-30", "30/11/2026"])
def test_demo_settings(written):
    config = Settings({"AUTH_PASSWORD_HASH": HASH, "AUTH_SESSION_SECRET": SECRET,
                       "AUTH_DEMO_PASSWORD_HASH": DEMO_HASH, "AUTH_DEMO_UNTIL": written}).auth()
    assert config is not None
    assert (config.demo_username, config.demo_until) == ("demo", DEMO_LAST_DAY)
    assert DEMO_HASH not in repr(config)
    no_demo = Settings({"AUTH_PASSWORD_HASH": HASH, "AUTH_SESSION_SECRET": SECRET,
                        "AUTH_DEMO_USERNAME": "demo", "AUTH_DEMO_UNTIL": written}).auth()
    assert no_demo is not None and no_demo.accounts() == (("operator", HASH),)  # no hash, no demo account


@pytest.mark.parametrize(("extra", "match"), [
    ({"AUTH_DEMO_PASSWORD_HASH": "visitors"}, "AUTH_DEMO_PASSWORD_HASH is not a hash"),
    ({"AUTH_DEMO_PASSWORD_HASH": DEMO_HASH, "AUTH_DEMO_USERNAME": "operator"}, "must differ"),
    ({"AUTH_DEMO_PASSWORD_HASH": DEMO_HASH, "AUTH_DEMO_UNTIL": "next friday"}, "like 01/03/2027"),
    ({"AUTH_DEMO_PASSWORD_HASH": DEMO_HASH, "AUTH_DEMO_UNTIL": "11/30/2026"}, "like 01/03/2027"),
])
def test_bad_demo_settings_are_config_errors(extra, match):
    with pytest.raises(ConfigError, match=match):
        Settings({"AUTH_PASSWORD_HASH": HASH, "AUTH_SESSION_SECRET": SECRET, **extra}).auth()


def test_the_demo_runs_the_analyst_a_few_times_an_hour_and_the_operator_is_unlimited(seeded, clock):
    config = AuthConfig("operator", HASH, SECRET, cookie_secure=False, demo_username="demo",
                        demo_password_hash=DEMO_HASH, demo_until=DEMO_LAST_DAY, demo_analyses_per_hour=2)
    app = private_app(seeded, clock, config)
    visitor = ContractClient(TestClient(app, raise_server_exceptions=False))
    other_visitor = ContractClient(TestClient(app, raise_server_exceptions=False))
    operator = ContractClient(TestClient(app, raise_server_exceptions=False))
    sign_in(visitor, DEMO_PASSWORD, "demo")
    sign_in(other_visitor, DEMO_PASSWORD, "demo")
    sign_in(operator)

    assert visitor.post("/watchlist-proposals/analyze", json={}).status_code == 200
    assert visitor.post("/watchlist-proposals/analyze", json={}).status_code == 200
    r = other_visitor.post("/watchlist-proposals/analyze", json={})  # shared by every demo visitor
    assert r.status_code == 429 and r.json()["code"] == "RATE_LIMITED"
    assert r.json()["message"] == "The demo can run the analysis 2 times an hour; try again in 30 minutes."
    assert r.headers["Retry-After"] == "1800"
    for _ in range(3):
        assert operator.post("/watchlist-proposals/analyze", json={}).status_code == 200
    assert visitor.get("/watchlist-proposals").status_code == 200  # reading is never limited by it


@pytest.mark.parametrize("value", ["0", "61", "a few"])
def test_the_demo_analysis_limit_is_checked(value):
    env = {"AUTH_PASSWORD_HASH": HASH, "AUTH_SESSION_SECRET": SECRET, "AUTH_DEMO_PASSWORD_HASH": DEMO_HASH,
           "AUTH_DEMO_ANALYSES_PER_HOUR": value}
    with pytest.raises(ConfigError, match="AUTH_DEMO_ANALYSES_PER_HOUR"):
        Settings(env).auth()
