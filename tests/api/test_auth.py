"""Sign-in with Google and the allow-list (ADR 0014): tokens, the OpenID Connect checks, a private app behind them,
and the admins' user management. Google itself is faked: :class:`FakeGoogle` plays its token endpoint."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from planetary_defense.api import auth as sessions
from planetary_defense.api.app import STATIC, create_app
from planetary_defense.api.errors import RateLimiter
from planetary_defense.config import AuthConfig, Settings
from planetary_defense.domain.errors import ConfigError, StorageError

from .conftest import TODAY, ZOOZVE
from contract import ContractClient

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SECRET = "s" * 48
CLIENT_ID = "test-client.apps.googleusercontent.com"
ADMIN = "admin@example.org"
BASE = "http://localhost"
CONFIG = AuthConfig(SECRET, CLIENT_ID, "google-client-secret", ADMIN, BASE, session_hours=12,
                    cookie_secure=False)  # TestClient speaks http
SETTINGS = {"AUTH_GOOGLE_CLIENT_ID": CLIENT_ID, "AUTH_GOOGLE_CLIENT_SECRET": "google-client-secret",
            "AUTH_ADMIN_EMAIL": "Admin@Example.org", "AUTH_PUBLIC_URL": "https://astraea.example.run.app/",
            "AUTH_SESSION_SECRET": SECRET}


def claims(nonce: str, *, sub: str = "g-admin", email: str = ADMIN, **extra: Any) -> dict[str, Any]:
    return {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "exp": NOW.timestamp() + 3600, "nonce": nonce,
            "sub": sub, "email": email, "email_verified": True, **extra}


# --------------------------------------------------------------------------- session tokens


def test_session_tokens_are_signed_and_expire():
    token, expires = sessions.issue(CONFIG, NOW, "8f6c2a3e-0000-4000-8000-000000000001")
    assert expires == NOW + timedelta(hours=12)
    assert sessions.read(CONFIG, token, NOW + timedelta(hours=11)) == ("8f6c2a3e-0000-4000-8000-000000000001", expires)
    assert sessions.read(CONFIG, token, NOW + timedelta(hours=12)) is None  # expired
    payload, signature = token.split(".")
    forged = sessions._b64(b'{"uid":"someone-else","exp":9999999999}')
    for bad in (None, "", "garbage", f"{forged}.{signature}", f"{payload}.{signature[:-2]}AA", token + ".x"):
        assert sessions.read(CONFIG, bad, NOW) is None, bad
    rotated = AuthConfig("t" * 48, CLIENT_ID, "x", ADMIN, BASE)
    assert sessions.read(rotated, token, NOW) is None  # rotating the secret signs everyone out


def test_a_sign_in_cookie_is_not_a_session():
    _, attempt = sessions.start(CONFIG, NOW, "/")
    assert sessions.read(CONFIG, attempt, NOW) is None  # each signed value has its own purpose


@pytest.mark.parametrize(("raw", "safe"), [
    ("/", "/"), ("/?q=zoozve", "/?q=zoozve"), ("//evil.example", "/"), ("/\\evil.example", "/"),
    ("https://evil.example", "/"), ("javascript:alert(1)", "/"), ("/login.html?next=/", "/"), ("/a\nb", "/"),
    ("", "/"), (None, "/"),
])
def test_only_paths_on_this_site_are_followed(raw, safe):
    assert sessions.safe_next(raw) == safe


# --------------------------------------------------------------------------- the OpenID Connect checks


def test_the_sign_in_link_asks_google_for_a_code_with_pkce():
    url, attempt = sessions.start(CONFIG, NOW, "/?q=zoozve")
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == sessions.GOOGLE_AUTHORIZE
    assert query["client_id"] == CLIENT_ID and query["redirect_uri"] == f"{BASE}/api/v1/auth/google/callback"
    assert (query["response_type"], query["scope"], query["code_challenge_method"]) == ("code", "openid email", "S256")
    begun = sessions.resume(CONFIG, attempt, query["state"], NOW + timedelta(minutes=9))
    assert begun is not None and begun.nonce == query["nonce"] and begun.next == "/?q=zoozve"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(begun.verifier.encode()).digest()).rstrip(b"=").decode()
    assert query["code_challenge"] == challenge
    assert begun.verifier not in url  # the verifier never leaves the server's cookie


def test_a_callback_must_belong_to_a_recent_attempt_from_this_browser():
    url, attempt = sessions.start(CONFIG, NOW, "/")
    state = parse_qs(urlsplit(url).query)["state"][0]
    assert sessions.resume(CONFIG, attempt, "another-state", NOW) is None
    assert sessions.resume(CONFIG, attempt, None, NOW) is None
    assert sessions.resume(CONFIG, None, state, NOW) is None
    assert sessions.resume(CONFIG, attempt[:-2] + "AA", state, NOW) is None
    assert sessions.resume(CONFIG, attempt, state, NOW + timedelta(minutes=10)) is None  # too old


def test_good_claims_name_the_account():
    assert sessions.identity(CONFIG, claims("n1", email=" Admin@Example.ORG "), "n1", NOW) == ("g-admin", ADMIN)
    assert sessions.identity(CONFIG, claims("n1", aud=[CLIENT_ID, "other"], iss="accounts.google.com"), "n1",
                             NOW)[0] == "g-admin"


@pytest.mark.parametrize("change", [
    {"iss": "https://evil.example"}, {"aud": "other.apps.googleusercontent.com"}, {"aud": ["other"]},
    {"exp": NOW.timestamp()}, {"exp": "soon"}, {"nonce": "replayed"}, {"email_verified": False},
    {"email_verified": "true"}, {"sub": ""}, {"email": "not-an-email"},
])
def test_bad_claims_are_refused(change):
    with pytest.raises(sessions.SignInFailed):
        sessions.identity(CONFIG, {**claims("n1"), **change}, "n1", NOW)


def test_id_tokens_are_read_from_their_middle_part():
    body = base64.urlsafe_b64encode(json.dumps({"sub": "g-1"}).encode()).rstrip(b"=").decode()
    assert sessions.id_token_claims(f"header.{body}.signature") == {"sub": "g-1"}
    for bad in ("", "a.b", "a.!!!.c", f"a.{base64.urlsafe_b64encode(b'[1]').decode()}.c"):
        with pytest.raises(sessions.SignInFailed):
            sessions.id_token_claims(bad)


# --------------------------------------------------------------------------- settings


def test_without_a_google_client_there_is_no_sign_in():
    assert Settings({}).auth() is None


def test_auth_required_fails_closed():
    with pytest.raises(ConfigError, match="AUTH_GOOGLE_CLIENT_ID is not set"):
        Settings({"AUTH_REQUIRED": "true", "AUTH_PASSWORD_HASH": "scrypt:old"}).auth()  # the old login is gone


@pytest.mark.parametrize(("change", "match"), [
    ({"AUTH_GOOGLE_CLIENT_ID": "1234"}, "apps.googleusercontent.com"),
    ({"AUTH_GOOGLE_CLIENT_SECRET": ""}, "AUTH_GOOGLE_CLIENT_SECRET"),
    ({"AUTH_ADMIN_EMAIL": ""}, "AUTH_ADMIN_EMAIL"),
    ({"AUTH_ADMIN_EMAIL": "admin"}, "AUTH_ADMIN_EMAIL"),
    ({"AUTH_PUBLIC_URL": ""}, "AUTH_PUBLIC_URL"),
    ({"AUTH_PUBLIC_URL": "http://astraea.example"}, "AUTH_PUBLIC_URL"),
    ({"AUTH_PUBLIC_URL": "https://astraea.example/app"}, "AUTH_PUBLIC_URL"),
    ({"AUTH_SESSION_SECRET": "short"}, "AUTH_SESSION_SECRET must be at least 32"),
    ({"AUTH_SESSION_HOURS": "0"}, "AUTH_SESSION_HOURS"),
    ({"AUTH_COOKIE_SECURE": "maybe"}, "AUTH_COOKIE_SECURE"),
    ({"AUTH_ANALYSES_PER_HOUR": "0"}, "AUTH_ANALYSES_PER_HOUR"),
    ({"AUTH_ANALYSES_PER_HOUR": "61"}, "AUTH_ANALYSES_PER_HOUR"),
    ({"AUTH_ANALYSES_PER_HOUR": "a few"}, "AUTH_ANALYSES_PER_HOUR"),
    ({"AUTH_OPEN_SIGNUP": "maybe"}, "AUTH_OPEN_SIGNUP"),
    ({"AUTH_MAX_USERS": "0"}, "AUTH_MAX_USERS"),
    ({"AUTH_MAX_USERS": "lots"}, "AUTH_MAX_USERS"),
    ({"AUTH_MAX_SIGNUPS_PER_DAY": "0"}, "AUTH_MAX_SIGNUPS_PER_DAY"),
    ({"AUTH_MAX_SIGNUPS_PER_DAY": "five"}, "AUTH_MAX_SIGNUPS_PER_DAY"),
])
def test_bad_sign_in_settings_are_config_errors(change, match):
    with pytest.raises(ConfigError, match=match):
        Settings({**SETTINGS, **change}).auth()


def test_sign_in_settings_defaults_and_secrets_stay_out_of_repr():
    config = Settings(SETTINGS).auth()
    assert config is not None
    assert (config.admin_email, config.public_url) == (ADMIN, "https://astraea.example.run.app")
    assert (config.session_hours, config.cookie_secure, config.analyses_per_hour) == (12.0, True, 3)
    assert (config.open_signup, config.max_users, config.max_signups_per_day) == (False, 25, 5)
    opened = Settings({**SETTINGS, "AUTH_OPEN_SIGNUP": "true", "AUTH_MAX_USERS": "40",
                       "AUTH_MAX_SIGNUPS_PER_DAY": "3"}).auth()
    assert opened is not None and (opened.open_signup, opened.max_users, opened.max_signups_per_day) == (True, 40, 3)
    assert SECRET not in repr(config) and "google-client-secret" not in repr(config)
    local = Settings({**SETTINGS, "AUTH_PUBLIC_URL": "http://localhost:8010"}).auth()
    assert local is not None and local.public_url == "http://localhost:8010"


# --------------------------------------------------------------------------- the private app


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class FakeGoogle:
    """Google's token endpoint: the code from :meth:`approve` comes back as that account's ID token claims, once,
    and only with the PKCE verifier whose challenge the browser was sent with."""

    def __init__(self) -> None:
        self.codes: dict[str, tuple[str, dict[str, Any]]] = {}
        self.fail = False

    def approve(self, google_url: str, **claim_overrides: Any) -> tuple[str, str]:
        query = {k: v[0] for k, v in parse_qs(urlsplit(google_url).query).items()}
        code = f"code-{len(self.codes)}"
        self.codes[code] = (query["code_challenge"], claims(query["nonce"], **claim_overrides))
        return code, query["state"]

    def __call__(self, config: AuthConfig, code: str, verifier: str) -> dict[str, Any]:
        if self.fail or code not in self.codes:
            raise sessions.SignInFailed("Google's token endpoint answered 400 invalid_grant")
        challenge, found = self.codes.pop(code)
        if base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() != challenge:
            raise sessions.SignInFailed("PKCE mismatch")
        return found


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


def private_app(conn, clock: Clock, google: FakeGoogle, config: AuthConfig = CONFIG,
                logins: RateLimiter | None = None, open_connection=None):
    return create_app(open_connection or (lambda: nullcontext(conn)), today=lambda: TODAY, auth=config, clock=clock,
                      read_limiter=RateLimiter(10_000, 1_000), write_limiter=RateLimiter(10_000, 1_000),
                      login_limiter=logins or RateLimiter(10_000, 1_000), google_tokens=google)


def client_for(app, base: str = BASE) -> ContractClient:
    return ContractClient(TestClient(app, base_url=base, raise_server_exceptions=False, follow_redirects=False))


@pytest.fixture
def private(seeded, clock, google) -> ContractClient:
    return client_for(private_app(seeded, clock, google))


def sign_in(api: ContractClient, google: FakeGoogle, email: str = ADMIN, sub: str | None = None,
            next_path: str = "/", **claim_overrides: Any):
    """The browser's whole trip: our sign-in link, Google (faked), our callback. Returns the callback's response."""
    start = api.client.get(sessions.SIGNIN_PATH, params={"next": next_path})
    assert start.status_code == 303, start.text
    code, state = google.approve(start.headers["location"], email=email, sub=sub or f"g-{email}", **claim_overrides)
    return api.client.get(sessions.CALLBACK_PATH, params={"code": code, "state": state})


def refusal(response) -> str | None:
    """The ``error`` a refused sign-in sends the browser back to the login page with."""
    assert response.status_code == 303 and "astraea_session=" not in response.headers.get("set-cookie", "")
    location = urlsplit(response.headers["location"])
    assert location.path == "/login.html"
    return parse_qs(location.query)["error"][0]


def add_user(admin: ContractClient, email: str, role: str = "user") -> dict:
    r = admin.post("/users", json={"email": email, "role": role})
    assert r.status_code == 201, r.text
    return r.json()


def test_the_api_needs_a_session(private):
    r = private.get("/objects")
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"
    assert r.headers["X-Request-ID"] == r.json()["request_id"]  # the 401 is a full ErrorResponse
    assert private.get("/auth/session").status_code == 401


def test_pages_redirect_to_the_login_and_keep_where_you_were(private):
    for path, target in (("/", "%2F"), ("/?q=zoozve", "%2F%3Fq%3Dzoozve"), ("/media/space.mp4", "%2Fmedia%2Fspace.mp4"),
                         ("/api/docs", "%2Fapi%2Fdocs"), ("/api/openapi.yaml", "%2Fapi%2Fopenapi.yaml"),
                         ("/viewport.html?id=1", "%2Fviewport.html%3Fid%3D1"), ("/admin.html", "%2Fadmin.html")):
        r = private.client.get(path)
        assert r.status_code == 303 and r.headers["location"] == f"/login.html?next={target}", path


def test_the_login_page_and_what_it_loads_are_open(private):
    for path in ("/login.html", "/login.js", "/nav.js", "/api.js", "/dom.js", "/app.css", "/deep-space.svg",
                 "/privacy.html"):  # the privacy policy is public: Google links to it from its sign-in screen
        assert private.client.get(path).status_code == 200, path
    for path in ("/app.js", "/admin.js"):
        assert private.client.get(path).status_code == 303, path  # the dashboard itself is not


def test_the_sign_in_link_goes_to_google_and_remembers_the_attempt(private):
    r = private.client.get(sessions.SIGNIN_PATH, params={"next": "/?q=zoozve"})
    assert r.status_code == 303 and r.headers["location"].startswith(sessions.GOOGLE_AUTHORIZE + "?")
    assert r.headers["Cache-Control"] == "no-store"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{sessions.SIGNIN_COOKIE}=")
    for attribute in ("HttpOnly", "Max-Age=600", f"Path={sessions.SIGNIN_PATH}", "SameSite=lax"):
        assert attribute in cookie, attribute


def test_the_first_admin_signs_in_without_an_invitation(private, google, caplog):
    caplog.set_level("INFO")
    r = sign_in(private, google, next_path="/?q=zoozve")
    assert r.status_code == 200 and 'content="0;url=/?q=zoozve"' in r.text  # moves on from this site
    assert r.headers["Referrer-Policy"] == "no-referrer"  # the code in this URL goes nowhere
    cookies = r.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith(f"{sessions.COOKIE}="))
    for attribute in ("HttpOnly", "Max-Age=43200", "Path=/", "SameSite=strict"):
        assert attribute in session, attribute
    assert any(c.startswith(f"{sessions.SIGNIN_COOKIE}=") and "Max-Age=0" in c for c in cookies)  # attempt done
    assert private.get("/objects").status_code == 200
    assert private.get("/auth/session").json() == {"auth_enabled": True, "email": ADMIN, "role": "admin",
                                                   "expires_at": "2026-11-30T00:00:00Z"}
    assert private.client.get("/").status_code == 200
    assert "signed in (admin)" in caplog.text and ADMIN not in caplog.text  # IDs in the log, not addresses


def test_the_deployed_cookies_are_secure(seeded, clock, google):
    secure = AuthConfig(SECRET, CLIENT_ID, "x", ADMIN, "https://testserver", cookie_secure=True)
    api = client_for(private_app(seeded, clock, google, secure), base="https://testserver")
    start = api.client.get(sessions.SIGNIN_PATH)
    assert "Secure" in start.headers["set-cookie"]
    code, state = google.approve(start.headers["location"], email=ADMIN, sub="g-admin")
    done = api.client.get(sessions.CALLBACK_PATH, params={"code": code, "state": state})
    assert all("Secure" in c for c in done.headers.get_list("set-cookie"))


def test_someone_not_on_the_list_is_refused(private, google, caplog):
    caplog.set_level("INFO")
    assert refusal(sign_in(private, google, "stranger@example.org")) == "not_invited"
    assert private.get("/objects").status_code == 401
    assert "stranger@example.org" not in caplog.text and "isn't on the list" in caplog.text


def open_app(seeded, clock, google, max_users: int = 25, per_day: int = 5):
    config = AuthConfig(SECRET, CLIENT_ID, "google-client-secret", ADMIN, BASE, cookie_secure=False,
                        open_signup=True, max_users=max_users, max_signups_per_day=per_day)
    return client_for(private_app(seeded, clock, google, config))


def test_with_open_sign_up_anyone_with_google_gets_in_as_a_user(seeded, clock, google):
    admin = open_app(seeded, clock, google)
    assert sign_in(admin, google).status_code == 200
    newcomer = open_app(seeded, clock, google)
    assert sign_in(newcomer, google, "newcomer@example.org", sub="g-new").status_code == 200
    assert newcomer.get("/auth/session").json()["role"] == "user"
    assert newcomer.get("/users").status_code == 403  # a newcomer is never an admin
    listed = {u["email"]: u for u in admin.get("/users").json()["items"]}
    assert listed["newcomer@example.org"]["signed_up"] and listed["newcomer@example.org"]["active"]
    # Signing in again finds the same account rather than adding another.
    assert sign_in(newcomer, google, "newcomer@example.org", sub="g-new").status_code == 200
    assert len(admin.get("/users").json()["items"]) == 2


def test_open_sign_up_stops_at_the_limit_and_keeps_paused_people_out(seeded, clock, google, caplog):
    admin = open_app(seeded, clock, google, max_users=2)
    sign_in(admin, google)
    first = open_app(seeded, clock, google, max_users=2)
    assert sign_in(first, google, "first@example.org", sub="g-first").status_code == 200
    caplog.set_level("INFO")
    late = open_app(seeded, clock, google, max_users=2)
    assert refusal(sign_in(late, google, "late@example.org", sub="g-late")) == "full"
    assert "late@example.org" not in caplog.text and "AUTH_MAX_USERS 2" in caplog.text
    # Accounts already on the list still get in at the limit; a paused one doesn't sign up again.
    assert sign_in(first, google, "first@example.org", sub="g-first").status_code == 200
    first_id = user_id(admin, "first@example.org")
    assert admin.patch("/users/{user_id}", path_params={"user_id": first_id}, json={"active": False}).status_code == 200
    assert refusal(sign_in(first, google, "first@example.org", sub="g-first")) == "inactive"


def test_open_sign_up_takes_only_a_few_new_accounts_a_day(seeded, clock, google, caplog):
    admin = open_app(seeded, clock, google, per_day=2)
    sign_in(admin, google)  # the first admin doesn't count: they didn't sign themselves up
    add_user(admin, "invited@example.org")  # nor does someone an admin invites
    invited = open_app(seeded, clock, google, per_day=2)
    assert sign_in(invited, google, "invited@example.org", sub="g-invited").status_code == 200
    for name in ("one", "two"):
        newcomer = open_app(seeded, clock, google, per_day=2)
        assert sign_in(newcomer, google, f"{name}@example.org", sub=f"g-{name}").status_code == 200
    caplog.set_level("WARNING")
    late = open_app(seeded, clock, google, per_day=2)
    assert refusal(sign_in(late, google, "three@example.org", sub="g-three")) == "full_today"
    assert "three@example.org" not in caplog.text and "AUTH_MAX_SIGNUPS_PER_DAY 2" in caplog.text
    # Those already in still sign in; a day later there is room again.
    assert sign_in(newcomer, google, "two@example.org", sub="g-two").status_code == 200
    clock.now += timedelta(days=1, minutes=1)
    fresh = (clock.now + timedelta(hours=1)).timestamp()  # the fake Google's tokens are dated from NOW
    assert sign_in(late, google, "three@example.org", sub="g-three", exp=fresh).status_code == 200


def test_open_sign_up_does_not_hand_over_an_address_on_the_list(seeded, clock, google):
    admin = open_app(seeded, clock, google)
    sign_in(admin, google)
    add_user(admin, "ada@example.org")
    ada = open_app(seeded, clock, google)
    assert sign_in(ada, google, "ada@example.org", sub="g-ada").status_code == 200
    impostor = open_app(seeded, clock, google)
    assert refusal(sign_in(impostor, google, "ada@example.org", sub="g-impostor")) == "not_invited"


def test_an_invited_user_signs_in_once_added(private, seeded, clock, google):
    sign_in(private, google)
    added = add_user(private, " Ada@Example.org ")
    assert (added["email"], added["role"], added["active"], added["signed_up"]) == ("ada@example.org", "user",
                                                                                    True, False)
    ada = client_for(private_app(seeded, clock, google))
    assert sign_in(ada, google, "ada@example.org", sub="g-ada").status_code == 200
    assert ada.get("/auth/session").json()["role"] == "user"
    listed = {u["email"]: u for u in private.get("/users").json()["items"]}
    assert listed["ada@example.org"]["signed_up"] and listed["ada@example.org"]["last_sign_in_at"] == \
        "2026-11-29T12:00:00Z"
    assert list(listed) == [ADMIN, "ada@example.org"]  # admins first

    # The invitation is now bound to Ada's Google account: another account with that address doesn't get in.
    other = client_for(private_app(seeded, clock, google))
    assert refusal(sign_in(other, google, "ada@example.org", sub="g-impostor")) == "not_invited"
    # Ada's account follows her if Google changes her address.
    assert sign_in(ada, google, "ada.lovelace@example.org", sub="g-ada").status_code == 200
    assert ada.get("/auth/session").json()["email"] == "ada.lovelace@example.org"


@pytest.mark.parametrize(("params", "reason"), [
    ({"error": "access_denied", "state": "x"}, "cancelled"),
    ({"error": "server_error"}, "failed"),
    ({"code": "code-0", "state": "not-the-state"}, "expired"),
    ({"state": "whatever"}, "expired"),
])
def test_unusable_callbacks_go_back_to_the_login(private, params, reason):
    private.client.get(sessions.SIGNIN_PATH)
    assert refusal(private.client.get(sessions.CALLBACK_PATH, params=params)) == reason


def test_a_callback_without_its_attempt_cookie_is_refused(private, google):
    start = private.client.get(sessions.SIGNIN_PATH)
    code, state = google.approve(start.headers["location"], email=ADMIN, sub="g-admin")
    private.client.cookies.clear()  # e.g. a link someone else started
    assert refusal(private.client.get(sessions.CALLBACK_PATH, params={"code": code, "state": state})) == "expired"


def test_googles_refusal_or_bad_claims_end_the_sign_in(private, google, caplog):
    google.fail = True
    assert refusal(sign_in(private, google)) == "failed"
    assert "invalid_grant" in caplog.text
    google.fail = False
    assert refusal(sign_in(private, google, email_verified=False)) == "failed"


def test_sign_in_attempts_are_rate_limited(seeded, clock, google):
    api = client_for(private_app(seeded, clock, google, logins=RateLimiter(2, 0.001)))
    assert refusal(sign_in(api, google, "stranger@example.org")) == "not_invited"
    assert refusal(sign_in(api, google, "stranger@example.org")) == "not_invited"
    assert refusal(sign_in(api, google)) == "limited"  # even the admin waits


def test_signing_out_clears_the_cookie(private, google):
    sign_in(private, google)
    r = private.post("/auth/logout")
    assert r.status_code == 204
    cleared = r.headers["set-cookie"]
    assert cleared.startswith(f"{sessions.COOKIE}=") and "Max-Age=0" in cleared
    assert private.get("/objects").status_code == 401


def test_an_expired_session_needs_a_new_sign_in(private, google, clock):
    sign_in(private, google)
    clock.now = NOW + timedelta(hours=12, seconds=1)
    assert private.get("/objects").json()["code"] == "UNAUTHENTICATED"


def test_a_tampered_cookie_is_rejected(private, google):
    sign_in(private, google)
    token = private.client.cookies[sessions.COOKIE]
    private.client.cookies.clear()
    private.client.cookies.set(sessions.COOKIE, token[:-3] + "AAA")
    assert private.get("/objects").status_code == 401


def test_without_the_database_a_session_check_says_so(seeded, clock, google):
    signed_in = client_for(private_app(seeded, clock, google))
    sign_in(signed_in, google)
    cookie = signed_in.client.cookies[sessions.COOKIE]

    def no_database():
        raise StorageError("Could not connect to PostgreSQL")

    down = client_for(private_app(seeded, clock, google, open_connection=no_database))
    down.client.cookies.set(sessions.COOKIE, cookie)
    r = down.get("/objects")
    assert r.status_code == 503 and r.json()["code"] == "STORAGE_UNAVAILABLE"


# --------------------------------------------------------------------------- who has access (admins)


@pytest.fixture
def admin(private, google) -> ContractClient:
    sign_in(private, google)
    return private


@pytest.fixture
def user(seeded, clock, google, admin) -> ContractClient:
    add_user(admin, "ada@example.org")
    ada = client_for(private_app(seeded, clock, google))
    sign_in(ada, google, "ada@example.org", sub="g-ada")
    return ada


def user_id(admin: ContractClient, email: str) -> str:
    return next(u["id"] for u in admin.get("/users").json()["items"] if u["email"] == email)


def test_only_admins_manage_users(user):
    for r in (user.get("/users"), user.post("/users", json={"email": "bob@example.org"})):
        assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    assert user.get("/objects").status_code == 200  # the rest of the app works


def test_only_admins_open_the_users_page(admin, user):
    r = user.client.get("/admin.html")
    assert r.status_code == 303 and r.headers["location"] == "/"  # a user lands on the dashboard, not on the form
    assert admin.client.get("/admin.html").status_code == 200


def test_pausing_or_removing_someone_signs_them_out_at_once(admin, user):
    ada = user_id(admin, "ada@example.org")
    paused = admin.patch("/users/{user_id}", path_params={"user_id": ada}, json={"active": False})
    assert paused.status_code == 200 and paused.json()["active"] is False
    assert user.get("/objects").status_code == 401
    assert admin.patch("/users/{user_id}", path_params={"user_id": ada}, json={"active": True}).json()["active"]
    assert user.get("/objects").status_code == 200  # the session is still valid once resumed
    assert admin.delete("/users/{user_id}", path_params={"user_id": ada}).status_code == 204
    assert user.get("/objects").status_code == 401
    assert "ada@example.org" not in [u["email"] for u in admin.get("/users").json()["items"]]


def test_a_paused_user_is_told_so_at_sign_in(admin, seeded, clock, google):
    ada = add_user(admin, "ada@example.org")
    admin.patch("/users/{user_id}", path_params={"user_id": ada["id"]}, json={"active": False})
    assert refusal(sign_in(client_for(private_app(seeded, clock, google)), google, "ada@example.org")) == "inactive"


def test_roles_can_change(admin, user):
    ada = user_id(admin, "ada@example.org")
    assert admin.patch("/users/{user_id}", path_params={"user_id": ada}, json={"role": "admin"}).json()["role"] == \
        "admin"
    assert user.get("/users").status_code == 200  # the role is read on every request


def test_the_admins_cannot_be_locked_out(admin, user):
    me = user_id(admin, ADMIN)
    for change in ({"active": False}, {"role": "user"}):
        r = admin.patch("/users/{user_id}", path_params={"user_id": me}, json=change)
        assert r.status_code == 409 and r.json()["code"] == "PROTECTED_USER"
        assert "AUTH_ADMIN_EMAIL" in r.json()["message"]
    assert admin.delete("/users/{user_id}", path_params={"user_id": me}).json()["code"] == "PROTECTED_USER"

    ada = user_id(admin, "ada@example.org")  # a second admin can't remove their own access either
    admin.patch("/users/{user_id}", path_params={"user_id": ada}, json={"role": "admin"})
    r = user.patch("/users/{user_id}", path_params={"user_id": ada}, json={"role": "user"})
    assert r.status_code == 409 and "own admin access" in r.json()["message"]
    assert user.delete("/users/{user_id}", path_params={"user_id": ada}).json()["message"] == \
        "You can't remove yourself; ask another admin."
    assert user.patch("/users/{user_id}", path_params={"user_id": ada}, json={"active": True}).status_code == 200


def test_the_first_admin_is_restored_at_sign_in(admin, private, seeded, google):
    seeded.execute("UPDATE users SET role = 'user', active = FALSE WHERE email = %s", (ADMIN,))  # by hand, in SQL
    assert private.get("/objects").status_code == 401
    sign_in(private, google)
    assert private.get("/auth/session").json()["role"] == "admin"


def test_adding_someone_twice_or_a_non_email_is_refused(admin):
    add_user(admin, "bob@example.org")
    r = admin.post("/users", json={"email": "BOB@example.org"})
    assert r.status_code == 409 and r.json()["code"] == "USER_EXISTS"
    assert r.json()["details"][0]["field"] == "body.email"
    r = admin.post("/users", json={"email": "bob at example"})
    assert r.status_code == 422 and r.json()["details"][0]["field"] == "body.email"


@pytest.mark.parametrize(("body", "status"), [
    (b"{not json", 400), (b'{"role": "user"}', 422), (b'{"email": "a@b.co", "role": "owner"}', 422),
    (b'{"email": "a@b.co", "extra": 1}', 422),
])
def test_bad_user_bodies(admin, body, status):
    r = admin.post("/users", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == status


def test_unknown_or_malformed_user_ids(admin):
    missing = "00000000-0000-4000-8000-000000000000"
    assert admin.patch("/users/{user_id}", path_params={"user_id": missing}, json={}).status_code == 404
    assert admin.delete("/users/{user_id}", path_params={"user_id": missing}).status_code == 404
    assert admin.client.delete("/api/v1/users/not-a-uuid").status_code == 400


def test_users_run_the_analyst_a_few_times_an_hour_and_admins_are_unlimited(seeded, clock, google):
    config = AuthConfig(SECRET, CLIENT_ID, "x", ADMIN, BASE, cookie_secure=False, analyses_per_hour=2)
    app = private_app(seeded, clock, google, config)
    boss, ada, bob = client_for(app), client_for(app), client_for(app)
    sign_in(boss, google)
    add_user(boss, "ada@example.org")
    add_user(boss, "bob@example.org")
    sign_in(ada, google, "ada@example.org")
    sign_in(bob, google, "bob@example.org")

    assert ada.post("/watchlist-proposals/analyze", json={}).status_code == 200
    assert ada.post("/watchlist-proposals/analyze", json={}).status_code == 200
    r = ada.post("/watchlist-proposals/analyze", json={})
    assert r.status_code == 429 and r.json()["code"] == "RATE_LIMITED"
    assert r.json()["message"] == "You can run the analysis 2 times an hour; try again in 30 minutes."
    assert r.headers["Retry-After"] == "1800"
    assert bob.post("/watchlist-proposals/analyze", json={}).status_code == 200  # each user has their own
    for _ in range(3):
        assert boss.post("/watchlist-proposals/analyze", json={}).status_code == 200
    assert ada.get("/watchlist-proposals").status_code == 200  # reading is never limited by it
    assert ada.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"}).status_code == 201


def test_without_sign_in_configured_everything_stays_open(api):
    assert api.get("/auth/session").json() == {"auth_enabled": False, "email": None, "role": None,
                                               "expires_at": None}
    assert api.get("/objects").status_code == 200
    assert api.client.get(sessions.SIGNIN_PATH, params={"next": "/?q=a"}, follow_redirects=False).headers[
        "location"] == "/?q=a"
    assert api.client.get(sessions.CALLBACK_PATH, follow_redirects=False).headers["location"] == "/"
    assert api.post("/users", json={"email": "local@example.org"}).status_code == 201  # local development
    assert [u["email"] for u in api.get("/users").json()["items"]] == ["local@example.org"]


# --------------------------------------------------------------------------- the browser side


def test_the_dashboard_signs_in_through_google_and_the_contract():
    api_js = (STATIC / "api.js").read_text()
    assert "/auth/login" not in api_js and 'request("/users", opts)' in api_js
    assert 'data?.code === "UNAUTHENTICATED"' in api_js and "toLogin()" in api_js
    login_js = (STATIC / "login.js").read_text()
    assert "fetch(" not in login_js and "safeNext(" in login_js and "/api/v1/auth/google?next=" in login_js
    for reason in sessions.SIGNIN_ERRORS:  # every refusal the server sends has its sentence on the page
        assert f"{reason}:" in login_js and sessions.SIGNIN_ERRORS[reason] in login_js
    index = (STATIC / "index.html").read_text()
    assert 'id="sign-out"' in index and 'id="admin-link"' in index
    assert "innerHTML" not in (STATIC / "admin.js").read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_after_signing_in_only_paths_on_this_site_are_followed_in_the_browser_too():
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
    assert all(sessions.safe_next(raw) == safe for raw, safe in cases.items())  # the server agrees


# --------------------------------------------------------------------------- Gmail addresses (dots don't count)


@pytest.mark.parametrize(("email", "key"), [
    ("jane.q.doe@gmail.com", "janeqdoe@gmail.com"), ("a.b.c@googlemail.com", "abc@gmail.com"),
    ("abc@gmail.com", "abc@gmail.com"), ("first.last@example.org", "first.last@example.org"),
])
def test_gmail_addresses_that_reach_one_inbox_share_a_key(email, key):
    from planetary_defense.domain.users import email_key

    assert email_key(email) == key


def test_the_key_in_python_and_in_postgres_agree(seeded):
    from planetary_defense.domain.users import email_key

    for email in ("jane.q.doe@gmail.com", "x.y@googlemail.com", "first.last@example.org"):
        row = seeded.execute("INSERT INTO users (email) VALUES (%s) RETURNING email_key", (email,)).fetchone()
        assert row is not None and row[0] == email_key(email)


def test_the_first_admin_matches_whatever_dots_google_returns(seeded, clock, google):
    config = AuthConfig(SECRET, CLIENT_ID, "x", "jane.q.doe@gmail.com", BASE, cookie_secure=False)
    api = client_for(private_app(seeded, clock, google, config))
    assert sign_in(api, google, "janeqdoe@gmail.com", sub="g-first").status_code == 200
    assert api.get("/auth/session").json()["role"] == "admin"
    me = user_id(api, "janeqdoe@gmail.com")
    r = api.patch("/users/{user_id}", path_params={"user_id": me}, json={"active": False})
    assert r.status_code == 409 and "AUTH_ADMIN_EMAIL" in r.json()["message"]  # still the protected first admin


def test_an_invited_gmail_address_matches_without_its_dots(admin, seeded, clock, google):
    add_user(admin, "Bob.Smith@gmail.com")
    r = admin.post("/users", json={"email": "bobsmith@googlemail.com"})  # the same inbox
    assert r.status_code == 409 and r.json()["code"] == "USER_EXISTS"
    bob = client_for(private_app(seeded, clock, google))
    assert sign_in(bob, google, "bobsmith@gmail.com", sub="g-bob").status_code == 200
    assert add_user(admin, "first.last@example.org")["email"] == "first.last@example.org"
    other = client_for(private_app(seeded, clock, google))  # outside Gmail, dots are part of the address
    assert refusal(sign_in(other, google, "firstlast@example.org")) == "not_invited"
