// Your agents (ADR 0016): the MCP agents connected to your watchlist, and a way to disconnect each.

import { api } from "./api.js";
import { $, clear, el } from "./dom.js";

const body = $("#agents");
const message = $("#message");
const url = `${location.origin}/mcp`;

function say(text, kind = "ok") {
  clear(message, text ? el("div", { class: ["banner", kind] }, text) : null);
}

/** European date in UTC, e.g. 15/12/2026. */
function day(iso) {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getUTCDate())}/${pad(d.getUTCMonth() + 1)}/${d.getUTCFullYear()}`;
}

async function load() {
  try {
    const { data } = await api.agents();
    if (!data.items.length) {
      clear(body, el("tr", {}, el("td", { colspan: "4", class: "muted" }, "No agents are connected.")));
      return;
    }
    clear(body, data.items.map((agent) => el("tr", {},
      el("td", { class: "lead" }, agent.name ?? "An unnamed agent"),
      el("td", { dataset: { label: "Connected" } }, day(agent.connected_at)),
      el("td", { dataset: { label: "Ends unless used by" } }, day(agent.expires_at)),
      el("td", { class: "actions" }, el("button", { class: ["btn", "small", "danger"], type: "button",
        onclick: async () => {
          if (!confirm(`Disconnect ${agent.name ?? "this agent"}? It stops working with your watchlist at once.`)) return;
          try {
            await api.disconnectAgent(agent.id);
            say(`${agent.name ?? "The agent"} was disconnected.`);
          } catch (err) {
            say(err.message, "error");
          }
          await load();
        } }, "Disconnect")))));
  } catch (err) {
    say(err.message, "error");
  }
}

$("#mcp-url").textContent = url;
$("#copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(url);
    say("Copied.");
  } catch {
    say("Copy it by hand: select the address above.", "info");
  }
});
load();
