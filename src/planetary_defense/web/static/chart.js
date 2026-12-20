// Approach map: miss distance (log scale) against pass date, one dot per object.
// Shares the table's filters and highlight; dragging across the plot sets a date-range filter.

import { el, svg, clear } from "./dom.js";

// The glass palette (app.css :root): ice blue, warm yellow, amber, coral; quiet objects are white.
const COLORS = { info: "#8ec5ff", watch: "#ffd66b", warning: "#ffad5c", critical: "#ff6b7a" };
const QUIET = "#ffffff";
// Reference-line labels sit in a right margin, like a chart printed on glass.
const WIDE_PAD = { left: 14, right: 78, top: 16, bottom: 28 };
// On a narrow chart the margin would take a third of the plot: the labels move inside, over their lines.
const NARROW_PAD = { left: 18, right: 8, top: 16, bottom: 28 };
const NARROW = 480;
// A finger needs a bigger target than a 5px dot: an invisible ring around each one takes the tap.
const TOUCH = matchMedia("(pointer: coarse)");
const DAY = 86_400_000;
const MD = (t) => { const d = new Date(t); return `${String(d.getUTCMonth() + 1).padStart(2, "0")}-${String(d.getUTCDate()).padStart(2, "0")}`; };

export class ApproachMap {
  constructor(container, { onHover, onSelect, onBrush, story }) {
    this.container = container;
    this.story = story;
    this.handlers = { onHover, onSelect, onBrush };
    this.items = [];
    this.hotId = null;
    new ResizeObserver(() => this.render()).observe(container);
  }

  setItems(items) { this.items = items.filter((o) => o.latest_approach); this.render(); }

  /** Dim everything but the highlighted object, only if it is actually plotted. */
  dims() { return Boolean(this.hotId) && this.items.some((o) => o.neo_reference_id === this.hotId); }

  setHot(id) {
    this.hotId = id;
    this.container.classList.toggle("dimmed", this.dims());
    for (const dot of this.container.querySelectorAll(".dot")) dot.classList.toggle("hot", dot.dataset.id === id);
  }

  showState(node) { clear(this.container, node); }

  render() {
    const { container, items } = this;
    const width = container.clientWidth, height = container.clientHeight;
    if (!width || !height) return;
    if (!items.length) {
      if (this.story) this.story.textContent = "Nothing in view for these filters.";
      clear(container, el("div", { class: "state" }, "No passes to plot for these filters."));
      return;
    }
    const narrow = width < NARROW, PAD = narrow ? NARROW_PAD : WIDE_PAD;
    const label = (y, text, cls) => (narrow
      ? svg("text", { class: cls, x: width - PAD.right - 4, y: y - 5, "text-anchor": "end" }, text)
      : svg("text", { class: cls, x: width - PAD.right + 12, y: y + 3 }, text));
    const dates = items.map((o) => Date.parse(o.latest_approach.date));
    const lds = items.map((o) => o.latest_approach.miss_distance_ld);
    const x0 = Math.min(...dates) - DAY, x1 = Math.max(...dates) + DAY;
    const y0 = Math.log10(Math.max(0.05, Math.min(...lds) * 0.6)), y1 = Math.log10(Math.max(...lds) * 1.6);
    const sx = (t) => PAD.left + ((t - x0) / (x1 - x0)) * (width - PAD.left - PAD.right);
    const sy = (v) => height - PAD.bottom - ((Math.log10(v) - y0) / (y1 - y0)) * (height - PAD.top - PAD.bottom);
    const tx = (px) => x0 + ((px - PAD.left) / (width - PAD.left - PAD.right)) * (x1 - x0);

    const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img",
      "aria-label": `Approach map of ${items.length} objects` });
    const right = width - PAD.right, bottom = height - PAD.bottom;

    // The close zone glows: the nearer to Earth, the brighter (below 10 LD, or the lower third of the plot).
    const third = bottom - (bottom - PAD.top) * 0.38;
    const glowTop = 10 >= 10 ** y0 && 10 <= 10 ** y1 ? Math.min(sy(10), third) : third;
    root.append(svg("defs", {}, svg("linearGradient", { id: "close-glow", x1: 0, y1: 0, x2: 0, y2: 1 },
      svg("stop", { offset: "0%", "stop-color": "#5a78ff", "stop-opacity": 0 }),
      svg("stop", { offset: "100%", "stop-color": "#7d96ff", "stop-opacity": 0.42 }))),
      svg("rect", { class: "zone", x: PAD.left, y: glowTop, width: right - PAD.left, height: bottom - glowTop, rx: 14, fill: "url(#close-glow)" }));

    // dotted reference lines with their labels in the right margin
    const grid = svg("g", { class: "grid" }), axis = svg("g", { class: "axis" });
    for (let p = Math.ceil(y0); p <= Math.floor(y1); p++) {
      const v = 10 ** p, y = sy(v);
      if (v === 1) continue;  // the Moon's line is drawn below
      grid.append(svg("line", { x1: PAD.left, x2: right, y1: y, y2: y }));
      axis.append(label(y, `${v >= 1 ? v : v.toFixed(1)} LD`));
    }
    if (1 >= 10 ** y0 && 1 <= 10 ** y1) {  // the Moon's distance
      root.append(svg("line", { class: "ld1", x1: PAD.left, x2: right, y1: sy(1), y2: sy(1) }));
      axis.append(label(sy(1), "MOON 1 LD", "moon"));
    }
    const span = (x1 - x0) / DAY, perDay = (right - PAD.left) / span;  // a date label needs about 58px
    const stepDays = [1, 2, 4, 7, 10, 14, 30, 60].find((d) => d * perDay >= 58) ?? 90;
    for (let t = Math.ceil(x0 / DAY) * DAY; t <= x1 - DAY / 2; t += stepDays * DAY) {
      axis.append(svg("text", { x: sx(t), y: height - 8, "text-anchor": "middle" }, MD(t)));
    }
    root.append(grid, axis);

    // one stem per day, from its closest pass to its farthest (the dots sit on it)
    const byDay = new Map();
    for (const o of items) {
      const k = o.latest_approach.date, v = o.latest_approach.miss_distance_ld;
      const [lo, hi] = byDay.get(k) ?? [v, v];
      byDay.set(k, [Math.min(lo, v), Math.max(hi, v)]);
    }
    const stems = svg("g", { class: "stems" });
    for (const [day, [lo, hi]] of byDay) {
      const x = sx(Date.parse(day));
      if (hi > lo) stems.append(svg("line", { x1: x, x2: x, y1: sy(hi), y2: sy(lo) }));
    }
    root.append(stems);

    // brush layer (behind dots)
    const brush = svg("rect", { class: "brush", y: PAD.top, height: height - PAD.top - PAD.bottom, width: 0, visibility: "hidden" });
    const hit = svg("rect", { x: PAD.left, y: PAD.top, width: width - PAD.left - PAD.right,
      height: height - PAD.top - PAD.bottom, fill: "transparent", style: "cursor: crosshair" });
    root.append(hit, brush);
    let start = null;
    const localX = (e) => e.clientX - root.getBoundingClientRect().left;
    hit.addEventListener("pointerdown", (e) => {
      start = localX(e); hit.setPointerCapture(e.pointerId);
      brush.setAttribute("x", start); brush.setAttribute("width", 0); brush.setAttribute("visibility", "visible");
    });
    hit.addEventListener("pointermove", (e) => {
      if (start === null) return;
      const x = localX(e);
      brush.setAttribute("x", Math.min(start, x)); brush.setAttribute("width", Math.abs(x - start));
    });
    // The browser took the gesture over (a vertical scroll on a touch screen): drop the half-drawn brush.
    hit.addEventListener("pointercancel", () => { start = null; brush.setAttribute("visibility", "hidden"); });
    hit.addEventListener("pointerup", (e) => {
      if (start === null) return;
      const x = localX(e), a = Math.min(start, x), b = Math.max(start, x);
      start = null; brush.setAttribute("visibility", "hidden");
      if (b - a < 8) return;  // a tap, not a drag
      const iso = (t) => new Date(t).toISOString().slice(0, 10);
      this.handlers.onBrush?.(iso(tx(a)), iso(tx(b)));
    });

    // dots, largest first so small ones stay clickable
    const tooltip = el("div", { class: "tooltip", hidden: true });
    const rings = svg("g", { class: "dot-hits" });  // under every dot, so a ring never covers a neighbour
    root.append(rings);
    const sorted = [...items].sort((a, b) => (b.estimated_diameter_max_m ?? 0) - (a.estimated_diameter_max_m ?? 0));
    for (const o of sorted) {
      const a = o.latest_approach;
      const r = o.estimated_diameter_max_m ? Math.min(7, 2.6 + Math.sqrt(o.estimated_diameter_max_m) / 12) : 2.6;
      const dot = svg("circle", {
        class: ["dot", o.alert_level && "alerted", o.is_potentially_hazardous && "pha", o.neo_reference_id === this.hotId && "hot"],
        cx: sx(Date.parse(a.date)), cy: sy(a.miss_distance_ld), r,
        fill: COLORS[o.alert_level] ?? QUIET, color: COLORS[o.alert_level] ?? QUIET, dataset: { id: o.neo_reference_id },
        tabindex: 0, role: "button", "aria-label": `${o.name}, ${a.miss_distance_ld.toFixed(2)} lunar distances on ${a.date}`,
      });
      const show = () => {
        clear(tooltip, el("b", {}, o.name), el("br"), `${a.date} · ${a.miss_distance_ld.toFixed(2)} LD · ${a.relative_velocity_km_s.toFixed(1)} km/s`);
        tooltip.hidden = false;
        tooltip.style.left = `${dot.cx.baseVal.value / width * 100}%`;
        tooltip.style.top = `${dot.cy.baseVal.value}px`;
        this.handlers.onHover?.(o.neo_reference_id);
      };
      const hide = () => { tooltip.hidden = true; this.handlers.onHover?.(null); };
      dot.addEventListener("pointerenter", show);
      dot.addEventListener("focus", show);
      dot.addEventListener("pointerleave", hide);
      dot.addEventListener("blur", hide);
      dot.addEventListener("click", () => this.handlers.onSelect?.(o.neo_reference_id));
      dot.addEventListener("keydown", (e) => { if (e.key === "Enter") this.handlers.onSelect?.(o.neo_reference_id); });
      if (TOUCH.matches) {
        const ring = svg("circle", { class: "dot-hit", cx: dot.getAttribute("cx"), cy: dot.getAttribute("cy"), r: 14, fill: "transparent",
          "aria-hidden": "true" });
        ring.addEventListener("click", () => { show(); this.handlers.onSelect?.(o.neo_reference_id); });
        rings.append(ring);
      }
      root.append(dot);
    }
    clear(container, root, tooltip);
    if (this.story) {
      const near = items.reduce((a, b) => (b.latest_approach.miss_distance_ld < a.latest_approach.miss_distance_ld ? b : a));
      const n = near.latest_approach;
      this.story.textContent = `Closest in view: ${near.name}, ${n.miss_distance_ld.toFixed(2)} LD on ${n.date}.`;
    }
    this.container.classList.toggle("dimmed", this.dims());
  }
}
