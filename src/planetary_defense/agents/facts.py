"""The day's facts and the free, rule-based briefing built from them.

:func:`gather_facts` reads everything a briefing needs through the agent's own read-only
tools (``agents/tools.py``), so every writer (these rules, Claude Code on the operator's
subscription, or the Claude API agent) works from the same checked numbers.
:func:`rule_briefing` turns the facts into a :class:`Briefing` with plain rules: no model,
no cost, always available, and the fallback whenever a model can't write one.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any, Final

from anthropic.lib.tools import ToolError

from planetary_defense.agents.models import Briefing, Item, Level
from planetary_defense.agents.tools import BriefingData, build_tools

RECENT_DAYS: Final = 3
SOON_DAYS: Final = 30
YEAR_DAYS: Final = 365
LEVELS: Final[tuple[Level, ...]] = ("quiet", "watch", "warning", "critical")
SEVERITY_TO_LEVEL: Final[dict[str, Level]] = {"info": "quiet", "watch": "watch", "warning": "warning",
                                              "critical": "critical"}


class FactsUnavailable(Exception):
    """The data could not be read, so no briefing can be written."""


NOTES: Final = {
    "recent_alerts": f"objects whose latest recorded pass was in the last {RECENT_DAYS} days and raised "
                     "a watch-or-worse alert",
    "closest_recent": f"the closest latest passes of the last {RECENT_DAYS} days",
    "upcoming_soon": f"NASA/JPL predicted Earth passes in the next {SOON_DAYS} days that raise an alert "
                     "(cached orbits only)",
    "upcoming_year": f"the same for the next {YEAR_DAYS} days",
    "watchlist.recent_pass_inside_threshold": f"the latest pass was inside the threshold AND in the last {RECENT_DAYS} "
                                              "days; older passes are history, not news",
    "watchlist.pass_within_a_year_inside_threshold": f"the next predicted pass is inside the threshold AND within "
                                                     f"{YEAR_DAYS} days",
    "distances": "lunar distances (LD); 1 LD is the Moon's distance",
}


@dataclass
class Facts:
    today: str
    now_utc: str
    totals: dict[str, Any]
    pipeline: dict[str, Any]
    recent_alerts: list[dict[str, Any]] = field(default_factory=list)      # latest passes, last 3 days, watch+
    closest_recent: list[dict[str, Any]] = field(default_factory=list)     # closest latest passes, last 3 days
    upcoming_soon: list[dict[str, Any]] = field(default_factory=list)      # predicted, next 30 days, alerted
    upcoming_year: list[dict[str, Any]] = field(default_factory=list)      # predicted, next 365 days, alerted
    watchlist: list[dict[str, Any]] = field(default_factory=list)          # with threshold checks
    notes: dict[str, str] = field(default_factory=lambda: dict(NOTES))     # what each field means

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=1)

    def known_ids(self) -> set[str]:
        ids: set[str] = set()
        for group in (self.recent_alerts, self.closest_recent, self.upcoming_soon, self.upcoming_year, self.watchlist):
            ids.update(str(o["neo_reference_id"]) for o in group)
        closest = self.totals.get("closest_approach")
        if closest:
            ids.add(str(closest["neo_reference_id"]))
        return ids


def gather_facts(data: BriefingData) -> Facts:
    """Read the day's facts. Raises FactsUnavailable when the data can't be read."""
    tools = {t.name: t for t in build_tools(data)}

    def call(name: str, **kwargs: Any) -> Any:
        try:
            return json.loads(tools[name].call(kwargs))
        except ToolError as exc:
            raise FactsUnavailable(f"{name}: {exc}") from exc

    since = (data.today - timedelta(days=RECENT_DAYS)).isoformat()
    year_end = (data.today + timedelta(days=YEAR_DAYS)).isoformat()
    recent = call("list_objects", min_severity="watch", approach_from=since, sort="-approach_date", limit=10)["items"]
    closest = call("list_objects", approach_from=since, sort="distance", limit=5)["items"]
    watch = []
    for entry in call("list_watchlist")["items"][:10]:
        detail = call("get_object", neo_reference_id=entry["neo_reference_id"])
        threshold = entry["alert_threshold_ld"]
        latest, upcoming = detail["latest_approach"], detail["next_predicted_approach"]
        watch.append({
            "neo_reference_id": entry["neo_reference_id"], "name": entry["name"], "priority": entry["priority"],
            "alert_threshold_ld": threshold, "note": entry["note"], "alert_level": detail["alert_level"],
            "latest_approach": latest, "next_predicted_approach": upcoming,
            # Only passes that matter now: a recent one, or one predicted within the year.
            "recent_pass_inside_threshold": bool(
                threshold and latest and latest["miss_distance_ld"] <= threshold and latest["date"] >= since),
            "pass_within_a_year_inside_threshold": bool(
                threshold and upcoming and upcoming["miss_distance_ld"] <= threshold and upcoming["date"] <= year_end),
        })
    return Facts(
        today=data.today.isoformat(), now_utc=data.now.isoformat(),
        totals=call("get_summary"), pipeline=call("get_pipeline_status"),
        recent_alerts=recent, closest_recent=closest,
        upcoming_soon=call("list_upcoming_passes", within_days=SOON_DAYS, alerted_only=True, limit=10)["items"],
        upcoming_year=call("list_upcoming_passes", within_days=YEAR_DAYS, alerted_only=True, limit=5)["items"],
        watchlist=watch,
    )


# --------------------------------------------------------------------------- #
# The rule-based briefing
# --------------------------------------------------------------------------- #


def _ld(value: float) -> str:
    return f"{value:.2f} LD" if value < 10 else f"{value:.1f} LD"


def _in_days(days: int) -> str:
    return "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"


def _max_level(*levels: Level) -> Level:
    return LEVELS[max((LEVELS.index(level) for level in levels), default=0)]


def data_health(f: Facts) -> tuple[str, bool]:
    """(one sentence, is the data stale or failing)."""
    p = f.pipeline
    hours, run = p.get("hours_since_success"), p.get("last_run")
    if hours is None:
        return "The pipeline has never synced successfully, so there is no fresh data.", True
    text = f"Last successful sync {hours:g} h ago"
    if run:
        text += f" (latest run {run['status']}, {run['fetched']} objects fetched"
        text += f", {run['invalid']} invalid)" if run.get("invalid") else ")"
        if run["status"] != "success" and run.get("error_category"):
            text += f"; it failed with {run['error_category']}"
    stale = hours > 30 or bool(run and run["status"] != "success")
    return text + ".", stale


def rule_briefing(f: Facts) -> Briefing:
    items: list[tuple[int, Item, Level]] = []  # (rank, item, level); lower rank first

    for w in f.watchlist:
        for key, label in (("latest_approach", "passed"), ("next_predicted_approach", "is predicted to pass")):
            flag = "recent_pass_inside_threshold" if key == "latest_approach" else "pass_within_a_year_inside_threshold"
            a = w[key]
            if w[flag] and a:
                items.append((0, Item(neo_reference_id=w["neo_reference_id"], name=w["name"], when=a["date"],
                                      why=f"On your watchlist and {label} {_ld(a['miss_distance_ld'])}, inside your "
                                          f"{w['alert_threshold_ld']:g} LD threshold."), "watch"))
    for p in f.upcoming_soon:
        alert = p["predicted_alert"]
        items.append((1 + 3 - LEVELS.index(SEVERITY_TO_LEVEL[alert["severity"]]),
                      Item(neo_reference_id=p["neo_reference_id"], name=p["name"], when=p["approach"]["date"],
                           why=f"Predicted {_in_days(p['days_from_today'])}: {alert['message']}."),
                      SEVERITY_TO_LEVEL[alert["severity"]]))
    for o in f.recent_alerts:
        level = SEVERITY_TO_LEVEL[o["alert_level"]]
        a = o["latest_approach"]
        items.append((5 + 3 - LEVELS.index(level),
                      Item(neo_reference_id=o["neo_reference_id"], name=o["name"], when=a["date"] if a else "ongoing",
                           why=f"Recorded {o['alert_level']} alert" + (f" for a pass at {_ld(a['miss_distance_ld'])}"
                                                                        if a else "") + "."), level))
    seen: set[tuple[str, str]] = set()
    unique = []
    for _rank, item, level in sorted(items, key=lambda t: (t[0], t[1].when)):
        if (item.neo_reference_id, item.when) not in seen:
            seen.add((item.neo_reference_id, item.when))
            unique.append((item, level))
    chosen = unique[:6]
    level = _max_level(*(lvl for _, lvl in chosen))

    health, stale = data_health(f)
    recent_count = sum(d["count"] for d in f.totals.get("approaches_per_day", [])[-(RECENT_DAYS + 1):])
    closest = f.closest_recent[0] if f.closest_recent else None
    if chosen:
        first = chosen[0][0]
        headline = f"{level.capitalize()}: {first.name}, {first.when}"
        if len(chosen) > 1:
            headline += f" (+{len(chosen) - 1} more)"
    else:
        headline = "Quiet sky: nothing close or alerted"
    if stale:
        headline = f"Data stale · {headline}"

    summary = [f"{recent_count} close approaches recorded in the last {RECENT_DAYS + 1} days"]
    if closest and closest["latest_approach"]:
        summary[0] += (f"; the closest was {closest['name']} at {_ld(closest['latest_approach']['miss_distance_ld'])}"
                       f" on {closest['latest_approach']['date']}")
    summary[0] += "."
    n_soon = len(f.upcoming_soon)
    summary.append(f"{n_soon} predicted pass{'es' if n_soon != 1 else ''} in the next {SOON_DAYS} days "
                   f"raise{'s' if n_soon == 1 else ''} an alert"
                   + ("." if n_soon else ", among objects with a cached orbit."))
    if f.watchlist:
        hits = sum(w["recent_pass_inside_threshold"] or w["pass_within_a_year_inside_threshold"] for w in f.watchlist)
        summary.append(f"{len(f.watchlist)} watched object{'s' if len(f.watchlist) != 1 else ''}, "
                       f"{hits} inside {'its' if len(f.watchlist) == 1 else 'their'} threshold.")

    actions = []
    if stale:
        actions.append("Check the pipeline log (~/Library/Logs/neo-pipeline.log) and re-run the missing days.")
    if chosen and level in ("warning", "critical"):
        actions.append(f"Open {chosen[0][0].name} in the dashboard and track it in 3D.")
    watched = {w["neo_reference_id"] for w in f.watchlist}
    candidate = next((p for p in f.upcoming_year
                      if p["potentially_hazardous"] and p["neo_reference_id"] not in watched), None)
    if candidate:
        pass_ = candidate["approach"]
        actions.append(f"Consider adding {candidate['name']} to the watchlist "
                       f"(predicted {_ld(pass_['miss_distance_ld'])} on {pass_['date']}).")

    return Briefing(headline=headline[:90], level=level, summary=" ".join(summary), items=[i for i, _ in chosen],
                    data_health=health, suggested_actions=actions[:3])
