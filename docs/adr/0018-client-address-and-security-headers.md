# ADR 0018: The client's address and security headers

* Status: Accepted
* Date: 2026-12-22
* Contract change: none. Every response gets the security headers below; `FORWARDED_ALLOW_IPS` is replaced by
  `FORWARDED_HOPS`.

## Context

An audit on 22/12/2026 found two weaknesses at the edge of the app.

**The client's address could be chosen by the client.** The image set `FORWARDED_ALLOW_IPS=*`, so uvicorn
trusted every proxy and took the *leftmost* `X-Forwarded-For` entry as the client. Cloud Run keeps whatever list
the client sends and appends the address it saw at the right, so the leftmost entry is the client's own choice.
Sending a new made-up address with each request stepped around every per-client limit (reads, writes,
sign-ins). Each new address also added a rate-limit bucket that was never removed; on one instance with 512 MiB,
a flood of them could exhaust memory and take the app down.

**No security headers outside the agent consent page.** No HSTS, no `nosniff`, no framing rule, no
Content-Security-Policy.

## Decision

* **Count proxies from the right.** `FORWARDED_HOPS` says how many proxies append to `X-Forwarded-For` (1 on
  Cloud Run, set in the image; 0 by default, which ignores the header). `api/edge.py`'s `ForwardedFor` middleware
  takes the entry that many places from the right and rewrites the ASGI scope, so the rate limits, the access log
  and the traces all see the same address. uvicorn's own proxy handling is off. `X-Forwarded-Proto` is read the
  same way, so the app still knows a request came over https.
* **The rate limiter remembers at most 10,000 clients.** At the limit it forgets clients whose bucket has refilled
  (they would start full anyway), then, if needed, the half that was quiet longest, so new visitors still get in
  during a flood.
* **Security headers on every response** that doesn't set its own (the consent page keeps `DENY` and
  `frame-ancestors 'none'`): `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN` (the dashboard frames
  its own 3D view), `Referrer-Policy`, `Permissions-Policy`, HSTS over https (six months to start), and an enforced
  CSP with only what can't break a page (`frame-ancestors 'self'; base-uri 'self'; object-src 'none'`).
* **The full CSP is report-only for now.** The 3D view loads three.js from jsDelivr through an inline import map;
  once three.js is served from this site, the full policy is enforced.

## Consequences

* A made-up `X-Forwarded-For` no longer changes anything: the limit follows the real address.
* If another proxy is ever put in front of Cloud Run (a load balancer, a CDN), `FORWARDED_HOPS` must go up by one,
  or every visitor shares that proxy's address and one rate limit.
* Browsers log the report-only CSP's findings in their console; they list what the enforced policy will need.
