// The login page (ADR 0014): one button to Google; the server checks the allow-list and comes back here with
// ?error=... when it says no. Already signed in (or no sign-in configured): straight on to where you were.

import { api } from "./api.js";
import { $, clear, el } from "./dom.js";
import { safeNext } from "./nav.js";

const params = new URLSearchParams(location.search);
const next = safeNext(params.get("next"));

// What the server's refusals mean (api/auth.py SIGNIN_ERRORS); anything else gets the generic line.
const ERRORS = {
  not_invited: "This Google account isn't on the ASTRAEA list. Ask an admin to add your email.",
  full: "ASTRAEA has no room for new accounts right now. Try again later.",
  full_today: "ASTRAEA has taken all the new accounts it can for today. Try again tomorrow.",
  inactive: "Your ASTRAEA access is paused. Ask an admin.",
  cancelled: "Sign-in was cancelled.",
  expired: "That sign-in took too long or was started elsewhere. Try again.",
  failed: "Google sign-in didn't work. Try again in a moment.",
  limited: "Too many sign-in attempts. Wait a minute and try again.",
};

$("#google").href = `/api/v1/auth/google?next=${encodeURIComponent(next)}`;
const error = params.get("error");
if (error) clear($("#login-error"), el("div", { class: ["banner", "error"] }, ERRORS[error] ?? ERRORS.failed));

api.session().then(({ data }) => { if (!data.auth_enabled || data.email) location.replace(next); }).catch(() => {});
