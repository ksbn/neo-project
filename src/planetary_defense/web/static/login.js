// The login page (ADR 0007): POST /auth/login sets the session cookie, then back to where the operator was.

import { api } from "./api.js";
import { $, clear, el } from "./dom.js";
import { safeNext } from "./nav.js";

const form = $("#login");
const error = $("#login-error");
const next = safeNext(new URLSearchParams(location.search).get("next"));

api.session().then(({ data }) => { if (!data.auth_enabled || data.username) location.replace(next); }).catch(() => {});

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = form.querySelector("button");
  button.disabled = true;
  clear(error);
  try {
    await api.login({ username: $("#username").value, password: $("#password").value });
    location.replace(next);
  } catch (err) {
    const text = err.code === "INVALID_CREDENTIALS" ? "Wrong username or password."
      : err.code === "RATE_LIMITED" ? err.message : `Could not sign in: ${err.message}`;
    clear(error, el("div", { class: ["banner", "error"] }, text));
    $("#password").select();
  } finally {
    button.disabled = false;
  }
});
