// Who has access (ADR 0014): the allow-list of Google accounts, for admins. Everything goes through the API;
// the server enforces the rules (admins only, the first admin and yourself can't be locked out).

import { api } from "./api.js";
import { $, clear, el } from "./dom.js";

const body = $("#users");
const message = $("#message");

function say(text, kind = "ok") {
  clear(message, text ? el("div", { class: ["banner", kind] }, text) : null);
}

/** European date and time in UTC, e.g. 15/12/2026 14:05 UTC. */
function when(iso) {
  if (!iso) return "never";
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getUTCDate())}/${pad(d.getUTCMonth() + 1)}/${d.getUTCFullYear()} `
    + `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
}

/** Runs one change, says how it went, reloads the list; true if it worked. */
async function act(promise, done) {
  let ok = true;
  try {
    await promise;
    say(done);
  } catch (err) {
    ok = false;
    say(err.message, "error");
  }
  await load();
  return ok;
}

function row(user, me) {
  const status = !user.active ? "paused" : user.signed_up ? "active" : "invited";
  const actions = el("td", { class: "actions" },
    el("button", { class: ["btn", "small"], type: "button",
      onclick: () => act(api.changeUser(user.id, { role: user.role === "admin" ? "user" : "admin" }),
        `${user.email} is now ${user.role === "admin" ? "a user" : "an admin"}.`) },
    user.role === "admin" ? "Make user" : "Make admin"),
    el("button", { class: ["btn", "small"], type: "button",
      onclick: () => act(api.changeUser(user.id, { active: !user.active }),
        `${user.email} is ${user.active ? "paused" : "active again"}.`) },
    user.active ? "Pause" : "Resume"),
    el("button", { class: ["btn", "small", "danger"], type: "button",
      onclick: () => {
        if (confirm(`Remove ${user.email}? They can't sign in any more.`)) {
          act(api.removeUser(user.id), `${user.email} was removed.`);
        }
      } }, "Remove"));
  // data-label: on a phone each row becomes a card and the cells name themselves (app.css, table.users).
  return el("tr", {},
    el("td", { class: "lead" }, user.email, user.email === me ? el("span", { class: "muted" }, " (you)") : null),
    el("td", { dataset: { label: "Role" } }, user.role),
    el("td", { dataset: { label: "Status" } }, status),
    el("td", { dataset: { label: "Last sign-in" } }, when(user.last_sign_in_at)),
    actions);
}

let me = null;

/** Not an admin: no form, no empty table, only what this page is and the way back. */
function denied() {
  $("#add-user").hidden = true;
  $("#users-panel").hidden = true;
  say("Only an admin can manage who has access. Ask an admin if you need someone added.", "info");
}

async function load() {
  try {
    const { data } = await api.users();
    clear(body, data.items.map((u) => row(u, me)));
  } catch (err) {
    clear(body);
    if (err.code === "FORBIDDEN") denied();
    else say(err.message, "error");
  }
}

$("#add-user").addEventListener("submit", async (e) => {
  e.preventDefault();
  const email = $("#email").value.trim();
  if (!email) return;
  const button = e.target.querySelector("button");
  button.disabled = true;
  if (await act(api.addUser({ email, role: $("#role").value }), `${email} can now sign in.`)) $("#email").value = "";
  button.disabled = false;
});

// The server already sends non-admins to the dashboard (ADMIN_PAGES); this covers a role changed mid-visit.
api.session().then(({ data }) => {
  me = data.email;
  if (data.auth_enabled && data.role !== "admin") denied();
  else load();
}).catch(load);
