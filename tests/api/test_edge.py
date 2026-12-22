"""The edge of the app: which client address it trusts, the rate limiter's memory, and the security headers."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient

from planetary_defense.api.edge import (
    CONTENT_SECURITY_POLICY,
    HSTS,
    SECURITY_HEADERS,
    ForwardedFor,
    forwarded_client,
    policy_for,
    security_headers,
)
from planetary_defense.api.errors import ApiError, RateLimiter
from planetary_defense.config import Settings
from planetary_defense.domain.errors import ConfigError

from .conftest import app_for

REAL = "203.0.113.7"  # what Cloud Run's front end appends: the address it saw


# --------------------------------------------------------------------------- the client's address


@pytest.mark.parametrize(("header", "hops", "client"), [
    (REAL, 1, REAL),
    (f"6.6.6.6, {REAL}", 1, REAL),                      # a client-chosen entry on the left is ignored
    (f"6.6.6.6, 7.7.7.7,{REAL}", 1, REAL),
    (f"6.6.6.6, {REAL}, 10.0.0.1", 2, REAL),            # two proxies: the second from the right
    (REAL, 2, None),                                     # fewer entries than proxies: not trusted
    ("", 1, None),
    (" , ", 1, None),
    (f"6.6.6.6, {REAL}", 0, None),                       # no proxies: the header means nothing
])
def test_the_client_is_counted_from_the_right(header, hops, client):
    assert forwarded_client(header, hops) == client


def run_through(hops: int, headers: dict[str, str], peer: tuple[str, int] = ("169.254.1.1", 5000)) -> dict:
    seen: dict[str, Any] = {}

    async def app(scope, receive, send):
        seen.update(client=scope["client"], scheme=scope["scheme"])

    scope = {"type": "http", "scheme": "http", "client": peer,
             "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
    asyncio.run(ForwardedFor(app, hops)(scope, None, None))
    return seen


def test_a_spoofed_forwarded_for_does_not_change_the_client():
    seen = run_through(1, {"X-Forwarded-For": f"6.6.6.6, {REAL}", "X-Forwarded-Proto": "https"})
    assert seen == {"client": (REAL, 5000), "scheme": "https"}


def test_without_proxies_the_headers_are_ignored():
    seen = run_through(0, {"X-Forwarded-For": "6.6.6.6", "X-Forwarded-Proto": "https"}, peer=("192.0.2.9", 1))
    assert seen == {"client": ("192.0.2.9", 1), "scheme": "http"}


def test_a_strange_forwarded_proto_is_ignored():
    assert run_through(1, {"X-Forwarded-For": REAL, "X-Forwarded-Proto": "gopher"})["scheme"] == "http"


def test_changing_the_forwarded_for_does_not_escape_the_rate_limit(seeded):
    app = ForwardedFor(app_for(seeded, reads=RateLimiter(2, 0.001)), hops=1)
    with TestClient(app, raise_server_exceptions=False) as http:
        statuses = [http.get("/api/v1/summary", headers={"X-Forwarded-For": f"10.9.8.{i}, {REAL}"}).status_code
                    for i in range(3)]
        assert statuses == [200, 200, 429]
        # Someone else, really elsewhere, still gets in.
        assert http.get("/api/v1/summary", headers={"X-Forwarded-For": "198.51.100.4"}).status_code == 200


@pytest.mark.parametrize(("raw", "hops"), [(None, 0), ("0", 0), ("1", 1), (" 2 ", 2)])
def test_forwarded_hops_setting(raw, hops):
    assert Settings({} if raw is None else {"FORWARDED_HOPS": raw}).forwarded_hops() == hops


@pytest.mark.parametrize("raw", ["-1", "6", "one", "1.5"])
def test_bad_forwarded_hops_is_a_config_error(raw):
    with pytest.raises(ConfigError, match="FORWARDED_HOPS"):
        Settings({"FORWARDED_HOPS": raw}).forwarded_hops()


# --------------------------------------------------------------------------- the rate limiter's memory


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_flood_of_new_clients_does_not_grow_the_limiter_without_end():
    clock = Clock()
    limiter = RateLimiter(5, 1.0, clock, max_clients=100)
    for i in range(10_000):
        clock.now += 0.001
        limiter.check(f"client-{i}")
    assert len(limiter._buckets) <= 100


def test_when_every_client_is_active_the_quietest_half_is_forgotten():
    clock = Clock()
    limiter = RateLimiter(2, 0.01, clock, max_clients=4)  # refills in 200 s: nobody refills here
    for name in ("a", "b", "c", "d"):
        clock.now += 1
        limiter.check(name)
    clock.now += 1
    limiter.check("e")  # full of active clients: a and b, quiet longest, make room
    assert set(limiter._buckets) == {"c", "d", "e"}
    limiter.check("d")
    with pytest.raises(ApiError) as exc:  # a client that is still remembered keeps its limit
        limiter.check("d")
    assert exc.value.status == 429


def test_clients_whose_bucket_refilled_are_forgotten_first():
    clock = Clock()
    limiter = RateLimiter(2, 1.0, clock, max_clients=3)  # refills in 2 s
    for name in ("old-a", "old-b"):
        limiter.check(name)
    clock.now = 10.0  # both have refilled: nothing left to remember about them
    limiter.check("fresh")
    limiter.check("newcomer")  # the limit is reached: the refilled ones go, the fresh one stays
    assert set(limiter._buckets) == {"fresh", "newcomer"}


# --------------------------------------------------------------------------- security headers


def test_every_response_gets_the_security_headers(api):
    for path in ("/login.html", "/", "/api/v1/summary", "/viewport.html", "/no-such-page"):
        headers = api.client.get(path).headers
        for name, value in SECURITY_HEADERS.items():
            assert headers[name] == value, (path, name)
        assert "Strict-Transport-Security" not in headers  # plain http here
        assert "Content-Security-Policy-Report-Only" not in headers
        if path != "/viewport.html":  # the viewport adds its inline scripts' hashes (test_dashboard.py)
            assert headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY, path


def test_the_policy_allows_scripts_from_this_site_only():
    directives = dict(d.split(" ", 1) for d in CONTENT_SECURITY_POLICY.split("; "))
    assert directives["script-src"] == "'self'" and directives["default-src"] == "'self'"
    assert directives["object-src"] == "'none'" and directives["frame-ancestors"] == "'self'"
    assert "jsdelivr" not in CONTENT_SECURITY_POLICY and "unsafe-eval" not in CONTENT_SECURITY_POLICY


def test_a_page_policy_allows_its_inline_scripts_by_hash_and_nothing_else():
    page = '<script type="importmap">{"imports": {}}</script><script type="application/json">{"x": 1}</script>'
    script_src = next(d for d in policy_for(page).split("; ") if d.startswith("script-src"))
    assert script_src.startswith("script-src 'self' 'sha256-") and script_src.count("sha256-") == 1  # not the JSON


def test_hsts_only_over_https(seeded):
    with TestClient(app_for(seeded), base_url="https://testserver") as http:
        assert http.get("/login.html").headers["Strict-Transport-Security"] == HSTS


def test_a_response_with_its_own_policy_keeps_it():
    headers = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}
    security_headers(headers, https=True)
    assert headers["X-Frame-Options"] == "DENY" and headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert "Content-Security-Policy-Report-Only" not in headers
    assert headers["X-Content-Type-Options"] == "nosniff" and headers["Strict-Transport-Security"] == HSTS
