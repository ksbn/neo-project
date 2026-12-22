# ADR 0017: Open sign-up with a limit

* Status: Accepted
* Date: 2026-12-21
* Amends: [ADR 0014](0014-google-sign-in-with-an-allow-list.md) (who gets in)
* Contract change: none. The login page gets one more refusal, `/login.html?error=full`, outside the contract like
  the other browser redirects.

## Context

ADR 0014 lets in only the Google accounts an admin added on the Users page. Now that the app has its own domain
and a published Google sign-in, it is shown on a portfolio, and people who find it there can't try it without
first asking for an invitation.

Letting everyone in has costs: each account gets its own watchlist and a scheduled analyst run (ADR 0015) that can
use the Groq quota, and the app runs on free tiers (Cloud Run, Neon).

## Decision

* **`AUTH_OPEN_SIGNUP=true` lets any Google account in.** A Google account that isn't on the list is added at its
  first sign-in as a `user`, never an admin. Off by default: a deployment stays invite-only unless it opts in.
* **`AUTH_MAX_USERS` caps the list** (default 25, all accounts counted, admins and paused ones included). At the cap
  a new account is refused with `error=full` and a warning in the log (no email); accounts already on the list still
  sign in. Sign-ups take a transaction-scoped advisory lock, so two at once can't pass the cap.
* **Admins keep control.** Pausing someone keeps them out: a paused account is found by its Google ID and refused
  as before; it doesn't sign up again. An address already on the list, invited or taken, is never given to another
  Google account. Removing someone deletes their row, so with open sign-up they can come back as a new user: pause
  rather than remove to keep someone out.
* The login and privacy pages no longer say the app is invitation-only.

* **Update 22/12/2026: a daily cap too.** `AUTH_MAX_SIGNUPS_PER_DAY` (default 5) limits how many accounts may
  sign themselves up in any 24 hours, so the whole list can't be filled in one evening with throwaway Google
  accounts. A new column, `users.signed_up_at`, records when an account signed itself up; invited accounts and
  the first admin have none and don't count. Past the cap a newcomer sees `error=full_today` ("try again
  tomorrow"). The same day, agent registration (`/register`, ADR 0013) got a limit of 5 an hour per address, and
  registrations nobody approves are removed after an hour instead of a day.

## Consequences

* Strangers get a personal watchlist and analyst runs on the operator's quota, up to the cap. Raise the cap only
  after checking the Groq and Neon limits.
* Turning it off again (`AUTH_OPEN_SIGNUP=false`) keeps everyone who signed up; remove or pause them on the Users
  page.
