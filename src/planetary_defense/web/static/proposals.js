// The Watchlist Analyst's inbox (ADR 0004), wired to /watchlist-proposals.
//
// The analyst only proposes: "Analyze" writes pending proposals, and nothing reaches the watchlist
// until the operator approves one here. Approval uses one Idempotency-Key per attempt, reused by the
// automatic retries after a network failure or a 503, so a retry can never add a second entry.

import { api } from "./api.js";
import { $, LOCALE, badge, clear, el, ld, metres, relativeDays, timeAgo } from "./dom.js";

const PAGE = 12;
const PRIORITIES = ["low", "medium", "high", "critical"];
const FIELDS = ["priority", "alert_threshold_ld", "note", "tags"];
const RETRY_DELAYS_MS = [800, 2000];
const TRIGGERS = {
  close_pass: ["Close pass", "trig-close"],
  hazardous_close_pass: ["Hazardous · close", "trig-hazard"],
  fast_close_pass: ["Fast · close", "trig-fast"],
  large_object: ["Large object", "trig-large"],
  inside_alert_threshold: ["Inside your alert", "trig-close"],
  priority_escalation: ["More urgent", "trig-hazard"],
};
const TABS = [["pending", "Pending"], ["approved", "Approved"], ["rejected", "Rejected"], ["dismissed", "Dismissed"]];

const HORIZON_KEY = "astraea.analyst.horizonDays";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
// A per-browser convenience: storage can be blocked (private windows), so failures are ignored.
const readSetting = (key) => { try { return localStorage.getItem(key); } catch { return null; } };
const writeSetting = (key, value) => { try { localStorage.setItem(key, value); } catch { /* not remembered */ } };
const newKey = () => (crypto.randomUUID ? crypto.randomUUID() : `k-${Date.now()}-${Math.random().toString(36).slice(2)}`);

const TOOL_LABELS = {
  get_object: "Read the object", upcoming_passes: "Checked predicted passes", past_decisions: "Read your past decisions",
  propose: "Proposed", skip: "Skipped",
};

function sourceBadge(p) {
  if (p.source === "agent") {
    return el("span", { class: "src src-agent", title: `Investigated and proposed by the agent on ${p.provider} (${p.model}); the rules made the shortlist` },
      "✦ agent · ", p.provider);
  }
  if (p.source === "llm") {
    return el("span", { class: "src src-llm", title: `Reason written by ${p.provider} (${p.model}); the rules chose the object` },
      "✦ ", p.provider);
  }
  return el("span", { class: "src src-rules", title: "Chosen and explained by the deterministic rules" }, "rules");
}

function suggestion(p) {
  if (!p.suggested_priority) return null;
  const who = p.source === "agent" ? "Agent suggests " : "Rules suggest ";
  if (p.kind === "update" && p.current) {  // ADR 0008: show the change to the watched entry
    const ld = p.suggested_alert_threshold_ld;
    const thresholdChange = ld !== null && ld !== p.current.alert_threshold_ld
      ? ` · alert ${p.current.alert_threshold_ld ?? "none"} → ${ld} LD` : "";
    return el("div", { class: "suggests" }, el("span", { class: "muted" }, who),
      el("span", { class: `prio prio-${p.current.priority}` }, p.current.priority), el("span", { class: "arrow" }, "→"),
      el("span", { class: `prio prio-${p.suggested_priority}` }, p.suggested_priority),
      thresholdChange ? el("span", { class: "muted" }, thresholdChange) : null);
  }
  return el("div", { class: "suggests" }, el("span", { class: "muted" }, who),
    el("span", { class: `prio prio-${p.suggested_priority}` }, p.suggested_priority),
    p.suggested_alert_threshold_ld !== null ? el("span", { class: "muted" }, ` · alert ≤ ${p.suggested_alert_threshold_ld} LD`) : null);
}

/** The agent's steps, oldest first: what it read, and what it decided with which evidence. */
function traceView(p) {
  if (!p.trace.length) return null;
  const steps = p.trace.map((s) => {
    const evidence = s.tool === "propose" && Array.isArray(s.arguments.evidence) ? s.arguments.evidence : [];
    const args = s.tool === "upcoming_passes" && s.arguments.years ? ` (${s.arguments.years} y)` : "";
    return el("li", { class: ["step", `step-${s.tool}`, s.result.startsWith("error:") ? "step-error" : null] },
      el("b", {}, (TOOL_LABELS[s.tool] ?? s.tool) + args), " ", el("span", { class: "muted" }, s.result),
      evidence.length ? el("ul", { class: "evidence" }, evidence.map((e) => el("li", {}, e))) : null);
  });
  return el("details", { class: "trace" }, el("summary", {}, `How it decided · ${p.trace.length} step${p.trace.length === 1 ? "" : "s"}`),
    el("ol", {}, steps));
}

export class ProposalsPanel {
  /** onApproved(entry) refreshes the rest of the dashboard; onOpen(id) / onView(id) open the drawer / 3D view. */
  constructor({ root, dialog, toast, onApproved, onOpen, onView }) {
    Object.assign(this, { root, dialog, toast, onApproved, onOpen, onView });
    this.status = "pending";
    this.limit = PAGE;
    this.list = $("#proposals", root);
    // "Show more" sits under the grid, not in it: a full-width item would keep empty columns open beside 3 cards.
    this.more = $("#proposals-more", root);
    this.result = $("#analysis-result", root);
    this.count = $("#proposals-count", root);
    this.analyzeBtn = $("#analyze", root);
    this.useLlm = $("#use-llm", root);
    this.analyzeBtn.addEventListener("click", () => this.analyze());
    this.horizon = $("#horizon", root);
    const remembered = readSetting(HORIZON_KEY);
    const pick = remembered && this.horizon?.querySelector(`input[value="${remembered}"]`);
    if (pick) pick.checked = true;
    this.horizon?.addEventListener("change", (e) => writeSetting(HORIZON_KEY, e.target.value));
    const tabs = $("#proposal-tabs", root);
    clear(tabs, TABS.map(([value, label]) => el("label", {},
      el("input", { type: "radio", name: "proposal-tab", value, checked: value === this.status,
        onchange: () => { this.status = value; this.limit = PAGE; this.load({ keep: false }); } }),
      label, el("span", { class: "tab-count", dataset: { tab: value } }))));
  }

  // ------------------------------------------------------------------ listing

  /** Only the latest load renders: switching tabs quickly never shows an older tab's answer. */
  async load({ keep = true } = {}) {
    const seq = (this.seq = (this.seq ?? 0) + 1);
    this.list.setAttribute("aria-busy", "true");
    if (!keep || !this.list.childElementCount) {
      clear(this.list, [0, 1, 2].map(() => el("div", { class: ["prop-card", "skeleton"] })));
    }
    try {
      const [{ data }] = await Promise.all([api.proposals({ status: this.status, limit: this.limit }), this.loadCounts()]);
      if (seq !== this.seq) return;
      this.list.removeAttribute("aria-busy");
      this.render(data);
    } catch (err) {
      if (seq !== this.seq) return;
      this.list.removeAttribute("aria-busy");
      clear(this.list, el("div", { class: ["state", "error", "wide"] }, el("div", { class: "icon" }, "⚠"), err.message,
        err.requestId ? el("div", { class: "rid" }, `request ${err.requestId}`) : null,
        el("button", { class: "btn", type: "button", onclick: () => this.load() }, "Retry")));
    }
  }

  async loadCounts() {
    const totals = await Promise.all(TABS.map(([s]) => api.proposals({ status: s, limit: 1 })
      .then(({ data }) => data.pagination.total).catch(() => null)));
    TABS.forEach(([s], i) => {
      const n = totals[i];
      const span = this.root.querySelector(`.tab-count[data-tab=${s}]`);
      if (span) span.textContent = n ? String(n) : "";
    });
    const pending = totals[0];
    this.count.textContent = pending === null ? "" : pending ? `${pending} awaiting your decision` : "inbox clear";
  }

  render(data) {
    clear(this.more);
    if (!data.items.length) {
      const empty = {
        pending: ["✦", "No pending proposals.", "Press Analyze: the rules scan recent and predicted passes for objects worth watching."],
        approved: ["★", "Nothing approved yet.", "Approved proposals land on the watchlist."],
        rejected: ["✕", "Nothing rejected.", "A rejected pass is never proposed again."],
        dismissed: ["◌", "The agent hasn't dismissed anything.", "Objects the agent decides aren't worth watching land here; you can still approve them."],
      }[this.status];
      clear(this.list, el("div", { class: ["state", "wide"] }, el("div", { class: "icon" }, empty[0]), empty[1],
        el("div", { class: "muted" }, empty[2])));
      return;
    }
    const more = data.pagination.total - data.items.length;
    clear(this.list, data.items.map((p) => this.card(p)));
    clear(this.more, more > 0 ? el("button", { class: ["btn", "small"], type: "button",
        onclick: () => { this.limit += PAGE; this.load(); } }, more > PAGE ? `Show ${PAGE} more (${more} left)` : `Show ${more} more`) : null);
  }

  card(p) {
    const m = p.metrics_snapshot;
    const verb = m.approach_kind === "recorded" ? "passed" : "predicted";
    const error = el("div", { class: "card-error", role: "alert" });
    const actions = el("div", { class: "card-actions" });
    const node = el("article", { class: ["prop-card", `status-${p.status}`], dataset: { id: p.id }, "aria-label": `Proposal: ${p.name}` },
      p.kind === "update" ? el("div", { class: "kind-update", title: "Already on your watchlist: a change to how it is watched" },
        "↑ Update · watched") : null,
      el("header", {},
        el("button", { class: "prop-name", type: "button", title: "Open the detail drawer", onclick: () => this.onOpen(p.neo_reference_id) }, p.name),
        sourceBadge(p)),
      el("div", { class: "trig-row" },
        m.triggers.map((t) => el("span", { class: ["trig", TRIGGERS[t]?.[1]] }, TRIGGERS[t]?.[0] ?? t)),
        m.is_potentially_hazardous ? el("span", { class: "pha-tag" }, "PHA") : null,
        m.alert_level ? badge(m.alert_level) : null),
      el("dl", { class: "prop-metrics" },
        el("div", {}, el("dt", {}, "Miss"), el("dd", {}, ld(m.miss_distance_ld))),
        el("div", {}, el("dt", {}, "Speed"), el("dd", {}, `${m.relative_velocity_km_s.toLocaleString(LOCALE, { maximumFractionDigits: 1 })} km/s`)),
        el("div", {}, el("dt", {}, "Size"), el("dd", {}, metres(m.estimated_diameter_max_m))),
        el("div", {}, el("dt", {}, verb), el("dd", { title: m.approach_date }, relativeDays(m.approach_date)))),
      el("p", { class: "prop-reason" }, p.reason),
      suggestion(p),
      traceView(p),
      el("footer", {}, el("span", { class: "muted" }, this.stamp(p)), actions),
      error);
    this.drawActions(p, actions, error);
    return node;
  }

  stamp(p) {
    if (p.status === "approved") return `★ approved ${timeAgo(p.decided_at)}`;
    if (p.status === "rejected") return `rejected ${timeAgo(p.decided_at)}`;
    if (p.status === "dismissed") return `dismissed by the agent ${timeAgo(p.decided_at)}`;
    return p.updated_at !== p.created_at ? `updated ${timeAgo(p.updated_at)}` : `proposed ${timeAgo(p.created_at)}`;
  }

  drawActions(p, box, error) {
    const view = el("button", { class: ["btn", "small", "ghost"], type: "button", title: "Show in the 3D viewport",
      onclick: () => this.onView(p.neo_reference_id) }, "3D");
    if (p.status !== "pending" && p.status !== "dismissed") { clear(box, view); return; }
    const dismissed = p.status === "dismissed";
    const reject = el("button", { class: ["btn", "small", "ghost"], type: "button", onclick: () => confirm(),
      title: dismissed ? "Agree with the agent: never propose this pass" : null }, "Reject");
    const approve = el("button", { class: ["btn", "small", dismissed ? "ghost" : "primary"], type: "button",
      title: dismissed ? "Overrule the agent and watch it" : null, onclick: () => this.openApproval(p) },
      p.kind === "update" ? (dismissed ? "↑ Apply anyway…" : "↑ Apply update…") : dismissed ? "★ Approve anyway…" : "★ Approve…");
    const confirm = () => clear(box, el("span", { class: "muted" }, "Reject this pass for good?"),
      el("button", { class: ["btn", "small", "danger"], type: "button", onclick: (e) => this.reject(p, e.target, error) }, "Reject"),
      el("button", { class: ["btn", "small", "ghost"], type: "button", onclick: () => this.drawActions(p, box, error) }, "Keep"));
    clear(box, view, reject, approve);
  }

  // ------------------------------------------------------------------ analysis

  async analyze() {
    const btn = this.analyzeBtn;
    btn.disabled = true;
    btn.textContent = "Analyzing…";
    clear(this.result, el("div", { class: ["banner", "info"] }, this.useLlm.checked
      ? "The rules are shortlisting passes; the agent, if a provider is configured, is investigating each one…"
      : "The rules are shortlisting passes…"));
    try {
      const horizonDays = Number(this.horizon?.querySelector("input:checked")?.value ?? 365);
      const { data } = await api.analyze({ use_llm: this.useLlm.checked, horizon_days: horizonDays });
      clear(this.result, this.summary(data));
      if (this.status !== "pending") $("input[value=pending]", this.root).click();
      else await this.load();
    } catch (err) {
      clear(this.result, el("div", { class: ["banner", "error"] }, err.message,
        err.retryAfter && !/try again/i.test(err.message) ? ` Wait ${err.retryAfter} s.` : "", err.requestId ? el("div", { class: "muted mono" }, `request ${err.requestId}`) : null));
    } finally {
      btn.disabled = false;
      btn.textContent = "✦ Analyze";
    }
  }

  summary(r) {
    const found = r.created + r.updated
      ? `${r.created} new, ${r.updated} updated` : "nothing new";
    const who = r.source === "agent"
      ? el("span", { class: ["src", "src-agent"], title: r.model }, "✦ agent · ", r.provider)
      : el("span", { class: ["src", "src-rules"] }, "rules");
    return el("div", { class: ["banner", r.fallback_used ? "warn" : "ok"] },
      el("b", {}, `${r.candidates} candidate${r.candidates === 1 ? "" : "s"}: ${found}`),
      r.unchanged ? el("span", { class: "muted" }, ` · ${r.unchanged} already proposed`) : null,
      el("span", { class: "muted" }, " · decided by "), who,
      r.agent_turns ? el("span", { class: "muted" }, ` in ${r.agent_turns} model call${r.agent_turns === 1 ? "" : "s"}`) : null,
      r.fallback_used ? el("div", { class: "fallback" }, "The rules stepped in: ", r.fallback_reason) : null,
      r.skipped.length ? el("details", { class: "skipped" },
        el("summary", {}, `The agent dismissed ${r.skipped.length}: kept under Dismissed, where you can still approve`),
        el("ul", {}, r.skipped.map((k) => el("li", {}, el("button", { class: "linkish", type: "button",
          onclick: () => this.onOpen(k.neo_reference_id) }, k.name), " ", el("span", { class: "muted" }, k.reason))))) : null);
  }

  // ------------------------------------------------------------------ rejection

  async reject(p, btn, error) {
    btn.disabled = true;
    clear(error);
    try {
      await api.reject(p.id);
      this.toast(`Rejected ${p.name}. This pass won't be proposed again.`);
      await this.load();
    } catch (err) {
      btn.disabled = false;
      clear(error, err.code === "INVALID_TRANSITION" ? `${err.message} ` : err.message,
        err.code === "INVALID_TRANSITION" || err.code === "NOT_FOUND"
          ? el("button", { class: "linkish", type: "button", onclick: () => this.load() }, "Refresh") : null);
    }
  }

  // ------------------------------------------------------------------ approval dialog

  openApproval(p) {
    this.proposal = p;
    this.key = newKey();
    this.tags = [];
    const field = (key, label, control, extra) => el("div", { class: "field", dataset: { field: key } },
      el("div", { class: "label" }, label), control, extra, el("p", { class: "field-error", id: `aerr-${key}`, hidden: true }));
    const isUpdate = p.kind === "update";
    const suggestedLd = p.suggested_alert_threshold_ld ?? (isUpdate ? p.current?.alert_threshold_ld ?? null : null);
    const thresholdOn = el("input", { type: "checkbox", checked: suggestedLd !== null, "aria-label": "Set an alert threshold" });
    const thresholdNum = el("input", { type: "number", step: "any", value: suggestedLd ?? 10, disabled: suggestedLd === null,
      "aria-label": "Alert threshold in lunar distances", "aria-describedby": "aerr-alert_threshold_ld" });
    thresholdOn.addEventListener("change", () => { thresholdNum.disabled = !thresholdOn.checked; });
    const note = el("textarea", { "aria-describedby": "aerr-note" });
    const overrule = p.status === "dismissed";  // the reason is why the agent skipped it: not a note to keep
    note.value = overrule || isUpdate ? "" : p.reason.slice(0, 500);  // an update keeps the entry's note unless typed
    const counter = el("div", { class: "counter" }, `${note.value.length} / 500`);
    note.addEventListener("input", () => {
      counter.textContent = `${note.value.length} / 500`;
      counter.style.color = note.value.length > 500 ? "var(--critical)" : "";
    });
    const tag = el("input", { type: "text", placeholder: "add a tag, press Enter", "aria-describedby": "aerr-tags" });
    this.tagBox = el("div", { class: "tags-input" }, tag);
    tag.addEventListener("keydown", (e) => {
      if ((e.key === "Enter" || e.key === ",") && tag.value.trim()) {
        e.preventDefault(); this.tags.push(tag.value.trim()); tag.value = ""; this.drawTags(tag);
      } else if (e.key === "Backspace" && !tag.value && this.tags.length) { this.tags.pop(); this.drawTags(tag); }
    });
    this.inputs = { thresholdOn, thresholdNum, note };
    this.banner = el("div", { role: "alert" });
    this.submitBtn = el("button", { class: ["btn", "primary"], type: "submit" }, isUpdate ? "↑ Apply update" : "★ Approve and watch");
    const suggested = p.suggested_priority ?? (p.metrics_snapshot.alert_level === "critical" ? "critical"
      : p.metrics_snapshot.triggers.includes("close_pass") ? "high" : "medium");
    const byAgent = p.suggested_priority
      ? el("span", { class: "muted" }, ` · suggested by the ${p.source === "agent" ? "agent" : "rules"}`) : null;
    const form = el("form", { class: "form", novalidate: true, onsubmit: (e) => { e.preventDefault(); this.approve(); } },
      el("div", { class: "approve-for" }, el("b", {}, p.name), " ", sourceBadge(p)),
      field("priority", el("span", {}, "Priority", byAgent), el("div", { class: "segmented", role: "radiogroup", "aria-describedby": "aerr-priority" },
        PRIORITIES.map((v) => el("label", {}, el("input", { type: "radio", name: "a-priority", value: v, checked: v === suggested }), v)))),
      field("alert_threshold_ld", "Flag passes closer than (lunar distances)", el("div", { class: "threshold compact" }, thresholdOn, thresholdNum)),
      field("note", isUpdate ? "Note (empty: keep the entry's note)" : overrule ? "Note (why you are watching it)"
        : "Note (starts as the analyst's reason)", note, counter),
      field("tags", isUpdate ? "Tags (empty: keep the entry's tags)" : "Tags (lower-case, up to 5)", this.tagBox),
      this.banner,
      el("div", { class: "actions" }, el("span", { class: "muted" },
        isUpdate ? `Currently ${p.current?.priority ?? "?"}; nothing changes until you apply.` : "Nothing is watched until you approve."),
        el("div", {}, el("button", { class: ["btn", "ghost"], type: "button", onclick: () => this.dialog.close() }, "Cancel"), " ", this.submitBtn)));
    const title = isUpdate ? (overrule ? "Apply anyway (overrule the agent)" : "Apply update to the watched entry")
      : overrule ? "Approve anyway (overrule the agent)" : "Approve proposal";
    clear(this.dialog, el("h2", { id: "approve-dialog-title" }, title),
      overrule ? el("p", { class: "muted" }, "The agent dismissed it: ", p.reason) : null, form);
    this.dialog.showModal();
    this.dialog.querySelector("input[name=a-priority]:checked")?.focus();
  }

  drawTags(input) {
    clear(this.tagBox, this.tags.map((t, i) => el("span", { class: "chip" }, t,
      el("button", { type: "button", "aria-label": `Remove tag ${t}`, onclick: () => { this.tags.splice(i, 1); this.drawTags(input); } }, "×"))),
      input);
    input.focus();
  }

  /** Exactly what the operator entered; validation is the API's job. */
  body() {
    const { thresholdOn, thresholdNum, note } = this.inputs;
    const n = thresholdNum.value === "" ? NaN : Number(thresholdNum.value);
    return {
      priority: this.dialog.querySelector("input[name=a-priority]:checked")?.value,
      alert_threshold_ld: thresholdOn.checked ? (Number.isNaN(n) ? thresholdNum.value : n) : null,
      note: note.value.trim() === "" ? null : note.value,
      tags: [...this.tags],
    };
  }

  async send(body) {
    for (let attempt = 0; ; attempt++) {
      try {
        return await api.approve(this.proposal.id, body, this.key);
      } catch (err) {
        const transient = err.status === 0 || err.status === 503;
        if (!transient || attempt >= RETRY_DELAYS_MS.length) throw err;
        await sleep(RETRY_DELAYS_MS[attempt]);
      }
    }
  }

  async approve() {
    this.submitBtn.disabled = true;
    this.showErrors(null);
    clear(this.banner);
    try {
      const res = await this.send(this.body());
      const entry = res.data;
      const linked = res.status === 200;
      this.toast(this.proposal.kind === "update" ? `↑ Updated ${entry.name}: now ${entry.priority}`
        + (entry.alert_threshold_ld !== null ? `, alert ≤ ${entry.alert_threshold_ld} LD` : "") + "."
        : linked ? `★ ${entry.name} was already watched; the proposal is linked to that entry.`
        : `★ Now watching ${entry.name}${res.headers.get("Idempotent-Replayed") === "true" ? " (replayed, no duplicate)" : ""}.`);
      this.key = newKey();
      this.dialog.close();
      this.onApproved(entry);
      await this.load();
    } catch (err) {
      this.failed(err);
    } finally {
      this.submitBtn.disabled = false;
    }
  }

  showErrors(err) {
    const byField = err?.fieldErrors?.() ?? {};
    for (const name of FIELDS) {
      const box = this.dialog.querySelector(`[data-field=${name}]`), msg = this.dialog.querySelector(`#aerr-${name}`);
      if (!box || !msg) continue;
      const reasons = byField[name];
      box.classList.toggle("invalid", Boolean(reasons));
      msg.hidden = !reasons;
      msg.textContent = reasons ? reasons.join(" · ") : "";
    }
  }

  failed(err) {
    this.showErrors(err);
    const rid = err.requestId ? el("div", { class: "muted mono" }, `request ${err.requestId}`) : null;
    const banner = (...c) => clear(this.banner, el("div", { class: ["banner", "error"] }, ...c, rid));
    switch (err.code) {
      case "VALIDATION_FAILED":
        banner("Please fix the highlighted fields.");
        break;
      case "INVALID_TRANSITION":
      case "NOT_FOUND":
        banner(err.message, " ", el("button", { class: "linkish", type: "button",
          onclick: () => { this.dialog.close(); this.load(); } }, "Close and refresh"));
        break;
      case "IDEMPOTENCY_KEY_REUSED":
        this.key = newKey();
        banner("That retry key was already used for a different request; a new one was issued. Approve again.");
        break;
      default:
        banner(err.message, el("div", {}, "Nothing was saved. Approving again is safe: the retry uses the same key."));
    }
  }
}
