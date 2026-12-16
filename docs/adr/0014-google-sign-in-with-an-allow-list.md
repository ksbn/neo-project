# ADR 0014: Sign-in with Google for an allow-list of users

* Status: Accepted
* Date: 2026-12-16
* Supersedes: the operator login and the shared demo login of [ADR 0007](0007-private-deployment-with-operator-login.md)
* Contract change: removes `POST /auth/login`, the `LoginRequest` schema and the `INVALID_CREDENTIALS` code.
  `Session` now has `email` and `role` instead of `username`. Adds `GET /users`, `POST /users`,
  `PATCH /users/{user_id}`, `DELETE /users/{user_id}` (admins only), the `User`, `UserCreate`, `UserPatch`,
  `UserList` and `Role` schemas, the `Forbidden` (403) and `UserConflict` (409) responses, and the `FORBIDDEN`,
  `USER_EXISTS` and `PROTECTED_USER` codes. The browser redirects `GET /api/v1/auth/google` and
  `/api/v1/auth/google/callback` are outside the contract (navigation, not API calls).

## Context

ADR 0007 made the deployment private with one operator password, and later a shared demo password with an end
date. That fits one person showing the app. It doesn't fit an app that several people use: everyone shares one
account, nobody can be told apart or removed alone, and a shared password leaks.

Personal accounts with passwords would mean storing a password hash per person, password resets by email, and
lockout handling. ASTRAEA would hold more personal data and more to get wrong.

## Decision

* **Google signs people in; ASTRAEA decides who gets in.** The browser goes through Google's OpenID Connect flow
  (authorization code with PKCE, `state` and `nonce`). The callback exchanges the code with Google's token
  endpoint directly, over TLS, with the client secret; the ID token from that answer names the account. Its
  claims are checked (issuer, audience, expiry, nonce, `email_verified`); its signature isn't, as OpenID Connect
  Core 3.1.3.7 allows for a token received this way. No new dependency.
* **An allow-list** (`users` table), kept by admins on the Users page or through `/users`. Strangers with a
  Google account are refused ("not on the list") and nothing about them is stored. An invitation is an email;
  the person's Google account ID is bound to it at the first sign-in, and later sign-ins match on that ID, so
  another account that later gets the same address doesn't inherit the access. Gmail addresses match whatever
  their dots and however `googlemail.com` is written, as Gmail does (`users.email_key`): Google returns the
  address as the account was created, which may differ from what an admin types.
* **Two roles.** `admin`: manages the list and approves agents (ADR 0013). `user`: uses the dashboard. The first
  admin is `AUTH_ADMIN_EMAIL`: their first sign-in creates their row, and each sign-in makes them an active admin
  again. Nobody can demote, pause or remove that admin or themselves, so the admins can't be locked out.
* **Sessions stay signed cookies** (HMAC-SHA256, `SameSite=Strict`, 12 hours), now carrying the user ID. The user
  is read on every request, so pausing or removing someone ends their access at once, and a role change applies
  at once. The callback answers with a page that moves on from this site, so the Strict cookie is sent on the
  next request (a redirect straight from Google's site would not send it).
* **Minimal data.** Per person: email, Google account ID, role, active, created and last sign-in times. No name,
  photo or password. Logs name users by ID, never by email; refused sign-ins log no address.
* **The analysis cap** of the demo becomes per user: each non-admin can run the analyst
  `AUTH_ANALYSES_PER_HOUR` times an hour (default 3); admins aren't limited.
* **Fail closed.** The image keeps `AUTH_REQUIRED=true`: without the Google settings it refuses to start, so a
  deploy with the old settings fails instead of opening the app. Old password and demo settings are ignored, and
  the deploy script no longer sends them to Cloud Run.

## Consequences

* New settings: `AUTH_GOOGLE_CLIENT_ID`, `AUTH_GOOGLE_CLIENT_SECRET` (a secret, in Secret Manager),
  `AUTH_ADMIN_EMAIL`, `AUTH_PUBLIC_URL`, `AUTH_ANALYSES_PER_HOUR`; `AUTH_SESSION_SECRET` stays. Removed:
  `AUTH_USERNAME`, `AUTH_PASSWORD_HASH`, `AUTH_DEMO_*`, and `neo-api --hash-password` (now
  `neo-api --new-session-secret`).
* Setting up needs a Google OAuth client ("Web application") with the redirect URI
  `{AUTH_PUBLIC_URL}/api/v1/auth/google/callback` (docs/deploy.md section 9). The `openid` and `email` scopes
  need no review by Google.
* Signing in depends on Google being reachable. Sessions already open keep working without it.
* The watchlist and proposals were still shared by everyone; [ADR 0015](0015-a-watchlist-per-user.md) gives each
  user their own. Only admins can connect agents; agents per user follow.
