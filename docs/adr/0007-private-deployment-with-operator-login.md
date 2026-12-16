# ADR 0007: A private deployment with one operator login

* Status: Superseded by [ADR 0014](0014-google-sign-in-with-an-allow-list.md) (sign-in with Google for an allow-list)
* Date: 2026-11-29
* Contract change: adds `POST /auth/login`, `POST /auth/logout`, `GET /auth/session`, the `sessionCookie`
  security scheme (required by every other operation), the `Unauthorized` (401) response on every
  operation, the `LoginRequest` and `Session` schemas, and the `UNAUTHENTICATED` and
  `INVALID_CREDENTIALS` error codes.

## Context

The dashboard is being deployed (Google Cloud Run, Neon Postgres; see `docs/deploy.md`). It can start
analyses, approve proposals and edit the watchlist, and it calls a free LLM with the owner's key, so it
must not be public. The Streamlit Control Room is retired at the same time: one dashboard to protect.
There is one operator. No user management, no third-party identity provider, no extra runtime cost.

## Decision

* **One operator account from the environment.** `AUTH_USERNAME` and `AUTH_PASSWORD_HASH` (scrypt,
  made with `neo-api --hash-password`; the password itself is never stored), `AUTH_SESSION_SECRET`
  (at least 32 characters, signs the cookies).
* **A signed, stateless session cookie** `astraea_session`: username and expiry, HMAC-SHA256 signed;
  HttpOnly, Secure, SameSite=Strict, Path=/, 12 hours (`AUTH_SESSION_HOURS`). Rotating the secret signs
  everyone out. No server-side session table.
* **Everything is behind it when enabled:** `/api/v1/*` answers `401 UNAUTHENTICATED`; pages, scripts,
  the video and `/api/docs` redirect to `/login.html`. Open: the login page and its two scripts,
  `POST /auth/login`, `POST /auth/logout`.
* **Cross-site requests:** SameSite=Strict means a browser never sends the cookie on a request started
  by another site, so no CSRF token is needed; unsafe methods are only `POST`s with JSON bodies.
* **Brute force:** login is rate-limited per client (10 attempts, then one per 20 s); a wrong username
  and a wrong password get the same `401 INVALID_CREDENTIALS`, compared in constant time.
* **Fail closed:** `AUTH_REQUIRED=true` (set on the deployment) refuses to start without a complete
  configuration. Locally, without `AUTH_PASSWORD_HASH`, the API stays open as before, and
  `GET /auth/session` says `auth_enabled: false`.

## Consequences

* The contract's `security` is now the session cookie; local development and the tests run without it.
* Behind Cloud Run the client address comes from `X-Forwarded-For` (uvicorn `--proxy-headers`), so the
  login limit is per real client.
* Signing out on one browser does not end other sessions; rotating `AUTH_SESSION_SECRET` does.

## Update 2026-12-11: a shared demo login

For demos, an optional second account: `AUTH_DEMO_USERNAME` (default `demo`), `AUTH_DEMO_PASSWORD_HASH`
(`neo-api --hash-password --demo`) and `AUTH_DEMO_UNTIL`, its last day. It has the operator's rights, as
chosen for livelier demos (visitors act on the real data and the operator's LLM quota). Sessions name the account
and never outlive the last day; shortening or removing the demo signs it out, and the operator is unaffected.
Signing in after the last day with the right password says so; anything else gets the usual "Wrong username or
password". Every password is checked on each attempt, so the time taken reveals no account name. No contract
change: the session's `username` is `demo`. Alternatives considered: Google's Identity-Aware Proxy (each visitor
needs a Google account added in advance, and it would also block the deploy smoke test and `/mcp`), and personal
accounts (more to manage for a demo).


## Update 2026-12-12: the demo's analyst runs are capped

Each analysis may call the LLM on the operator's key, and the demo login is shared. So demo visitors together may
start the analyst `AUTH_DEMO_ANALYSES_PER_HOUR` times an hour (default 3; a token bucket keyed by the account, in
process, which is exact with `max-instances 1`). The next one gets `429 RATE_LIMITED` with when to try again; the
operator is never limited by it. Reading, watching and deciding stay unlimited beyond the usual per-client limits.
