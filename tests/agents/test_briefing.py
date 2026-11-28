"""The briefing agent (agents/): tools over seeded data, the agent loop against a fake Claude, the CLI.

No test calls the Claude API: the loop is driven by a fake client that records what would be sent.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import anthropic
import httpx2
import pytest
from anthropic.lib.tools import ToolError

from api.conftest import NEAR, TODAY, ZOOZVE, seed
from planetary_defense.agents import briefing as agent
from planetary_defense.agents.briefing import BriefingError, write_briefing
from planetary_defense.agents.claude_code import WriterUnavailable, find_claude, write_with_claude_code
from planetary_defense.agents.facts import gather_facts, rule_briefing
from planetary_defense.agents.models import Briefing, Item
from planetary_defense.agents.tools import BriefingData, build_tools
from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.config import Settings
from planetary_defense.domain.anomaly_rules import default_rules
from planetary_defense.domain.errors import StorageError
from planetary_defense.domain.models import IngestionRun, RunStatus
from planetary_defense.infrastructure.catalog_repository import ObjectRepository, WatchlistRepository
from planetary_defense.infrastructure.repository import AsteroidRepository, IngestionRunRepository, OrbitRepository

from contract import schema_errors

NOW = datetime(2026, 11, 22, 9, 30, tzinfo=UTC)
ENV = {"DB_NAME": "neo", "DB_USER": "u", "DB_PASSWORD": "p"}


def data_for(conn) -> BriefingData:
    orbits = OrbitRepository(conn)
    catalog = CatalogService(ObjectRepository(conn), AsteroidRepository(conn), orbits, WatchlistRepository(conn))
    return BriefingData(catalog=catalog, runs=IngestionRunRepository(conn), upcoming=orbits,
                        rules=default_rules(), today=TODAY, now=NOW)


@pytest.fixture
def data(conn) -> BriefingData:
    seed(conn)
    return data_for(conn)


def call(data: BriefingData, name: str, **kwargs: Any) -> dict:
    tool = next(t for t in build_tools(data) if t.name == name)
    return json.loads(tool.call(kwargs))


# --------------------------------------------------------------------------- #
# Tools: the same shapes as the REST contract
# --------------------------------------------------------------------------- #


def test_the_agent_has_only_read_tools():
    names = {t.name for t in build_tools(BriefingData(None, None, None, (), TODAY, NOW))}  # type: ignore[arg-type]
    assert names == {"get_summary", "get_pipeline_status", "list_objects", "get_object", "list_upcoming_passes",
                     "list_watchlist"}


def test_summary_and_lists_follow_the_api_contract(data):
    assert not schema_errors("/components/schemas/Summary", call(data, "get_summary"))
    page = call(data, "list_objects", min_severity="critical")
    assert not schema_errors("/components/schemas/ObjectPage", page)
    assert [o["neo_reference_id"] for o in page["items"]] == [NEAR]
    assert not schema_errors("/components/schemas/WatchlistPage", call(data, "list_watchlist"))


def test_object_detail_follows_the_contract_with_a_short_history(data):
    detail = call(data, "get_object", neo_reference_id=ZOOZVE)
    assert not schema_errors("/components/schemas/ObjectDetail", detail)
    assert detail["next_predicted_approach"]["date"] == "2034-10-31"


def test_predicted_passes_carry_their_predicted_alert(data):
    soon = call(data, "list_upcoming_passes", within_days=30)
    assert soon["total"] == 0 and soon["covers"] == "objects with a cached orbit only"
    later = call(data, "list_upcoming_passes", within_days=3653, alerted_only=True)
    (zoozve,) = [p for p in later["items"] if p["neo_reference_id"] == ZOOZVE]
    assert zoozve["approach"]["date"] == "2034-10-31" and zoozve["days_from_today"] == 2900
    assert zoozve["predicted_alert"]["severity"] == "warning"  # hazardous and inside 20 LD


def test_pipeline_status_reports_the_last_run(data, conn):
    IngestionRunRepository(conn).record(IngestionRun(
        started_at=datetime(2026, 11, 22, 8, 0, tzinfo=UTC), finished_at=datetime(2026, 11, 22, 8, 1, tzinfo=UTC),
        start_date=date(2026, 11, 20), end_date=date(2026, 11, 22), status=RunStatus.SUCCESS, fetched=9))
    status = call(data, "get_pipeline_status")
    assert status["last_run"]["status"] == "success" and status["last_run"]["fetched"] == 9
    assert status["hours_since_success"] == 1.5


def test_limits_are_clamped(data):
    assert call(data, "list_objects", limit=500)["pagination"]["limit"] == 25


def test_errors_reach_the_model_as_short_safe_messages(data):
    with pytest.raises(ToolError, match="9999999"):
        call(data, "get_object", neo_reference_id="9999999")
    with pytest.raises(ToolError, match="Invalid arguments"):
        call(data, "list_objects", approach_from="2026-11-20", approach_to="2026-11-01")

    @dataclass
    class Broken:
        def summary(self, today: date) -> Any:
            raise StorageError("connection to 10.0.0.5 failed: password authentication failed for neo_user")

    broken = BriefingData(Broken(), None, None, (), TODAY, NOW)  # type: ignore[arg-type]
    with pytest.raises(ToolError) as exc:
        call(broken, "get_summary")
    assert "10.0.0.5" not in str(exc.value) and "neo_user" not in str(exc.value)


def test_invalid_tool_input_is_rejected_before_it_runs(data):
    with pytest.raises(Exception):  # noqa: B017 - the SDK's validation error; the runner reports it to Claude
        call(data, "list_objects", min_severity="severe")


# --------------------------------------------------------------------------- #
# The agent loop, against a fake Claude
# --------------------------------------------------------------------------- #

GOOD = Briefing(headline="Quiet sky; Zoozve's 2034 pass flagged early", level="watch",
                summary="Nothing passed close in the last day.", items=[
                    Item(neo_reference_id=ZOOZVE, name="524522 Zoozve (2002 VE68)", when="2034-10-31",
                         why="Hazardous, predicted inside 20 LD.")],
                data_health="Synced 1.5 hours ago.", suggested_actions=[])


@dataclass
class FakeMessage:
    stop_reason: str = "end_turn"
    parsed_output: Any = field(default_factory=lambda: GOOD)


@dataclass
class FakeRunner:
    message: FakeMessage

    def until_done(self) -> FakeMessage:
        return self.message


@dataclass
class FakeClient:
    message: FakeMessage = field(default_factory=FakeMessage)
    calls: list[dict] = field(default_factory=list)
    api_key: str | None = "sk-test"

    @property
    def beta(self) -> Any:
        return self

    @property
    def messages(self) -> Any:
        return self

    def tool_runner(self, **kwargs: Any) -> FakeRunner:
        self.calls.append(kwargs)
        return FakeRunner(self.message)


def test_the_agent_is_asked_for_a_structured_briefing_with_read_tools(data):
    client = FakeClient()
    assert write_briefing(client, data) == GOOD  # type: ignore[arg-type]
    (kwargs,) = client.calls
    assert kwargs["model"] == "claude-opus-5-5" and kwargs["output_format"] is Briefing
    assert kwargs["max_iterations"] == agent.MAX_ITERATIONS
    assert kwargs["fallbacks"] == "default" and kwargs["betas"] == ["server-side-fallback-2026-07-01"]
    assert {t.name for t in kwargs["tools"]} >= {"get_summary", "list_upcoming_passes"}
    assert "2026" not in kwargs["system"]  # the system prompt stays byte-stable, so it caches
    assert "Today is 2026-11-22" in kwargs["messages"][0]["content"]


@pytest.mark.parametrize(("message", "error"), [
    (FakeMessage(stop_reason="refusal", parsed_output=None), "declined"),
    (FakeMessage(stop_reason="tool_use", parsed_output=None), "did not finish"),
    (FakeMessage(stop_reason="max_tokens", parsed_output=None), "No structured briefing"),
])
def test_no_briefing_is_an_error_not_an_empty_file(data, message, error):
    with pytest.raises(BriefingError, match=error):
        write_briefing(FakeClient(message), data)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Facts and the free, rule-based briefing
# --------------------------------------------------------------------------- #


def test_facts_come_from_the_read_tools(data):
    facts = gather_facts(data)
    assert [o["neo_reference_id"] for o in facts.recent_alerts] == ["3999999", NEAR]  # last 3 days, watch+
    assert facts.closest_recent[0]["neo_reference_id"] == NEAR and facts.totals["total_objects"] == 5
    assert facts.upcoming_soon == [] and facts.watchlist == []
    assert {NEAR, ZOOZVE} <= facts.known_ids() | {ZOOZVE}


def test_the_rule_briefing_leads_with_the_most_urgent(data):
    b = rule_briefing(gather_facts(data))
    assert b.level == "critical" and b.headline.startswith("Data stale · Critical: (2026 WN1), 2026-11-20")
    assert [i.neo_reference_id for i in b.items] == [NEAR, "3999999"]
    assert "never synced" in b.data_health and any("pipeline log" in a for a in b.suggested_actions)


def test_watched_objects_inside_their_threshold_come_first(data, conn):
    from planetary_defense.domain.catalog import Priority, WatchRequest

    repo = WatchlistRepository(conn)
    repo.add(WatchRequest(NEAR, Priority.HIGH, alert_threshold_ld=1.0))     # 0.8 LD two days ago: flagged
    repo.add(WatchRequest(ZOOZVE, Priority.HIGH, alert_threshold_ld=20.0))  # 20 days ago and 2034: not news today
    facts = gather_facts(data)
    flags = {w["neo_reference_id"]: (w["recent_pass_inside_threshold"], w["pass_within_a_year_inside_threshold"])
             for w in facts.watchlist}
    assert flags == {NEAR: (True, False), ZOOZVE: (False, False)}
    b = rule_briefing(facts)
    assert b.items[0].neo_reference_id == NEAR and "inside your 1 LD threshold" in b.items[0].why


def test_the_facts_explain_their_own_fields(data):
    facts = gather_facts(data)
    assert "older passes are history" in facts.notes["watchlist.recent_pass_inside_threshold"]
    assert json.loads(facts.to_json())["notes"] == facts.notes


def test_a_quiet_day_says_so(conn):
    b = rule_briefing(gather_facts(data_for(conn)))  # empty database
    assert b.level == "quiet" and "Quiet sky" in b.headline and b.items == []


# --------------------------------------------------------------------------- #
# Claude Code on the subscription
# --------------------------------------------------------------------------- #


@dataclass
class Done:
    stdout: str
    returncode: int = 0
    stderr: str = ""


def reply(structured: Any, **extra: Any) -> str:
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "structured_output": structured,
                       **extra})


TODAYS = GOOD.model_copy(update={"items": [Item(neo_reference_id=NEAR, name="(2026 WN1)", when="2026-11-20",
                                                   why="Passed inside the Moon's orbit.")]})


def test_the_call_has_no_tools_and_no_api_key(data):
    facts, seen = gather_facts(data), {}

    def run(args, **kw):
        seen.update(args=args, env=kw["env"])
        return Done(reply(TODAYS.model_dump()))

    env = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-secret", "ANTHROPIC_AUTH_TOKEN": "t", "HOME": "/tmp"}
    written = write_with_claude_code(facts, rule_briefing(facts), claude="/bin/claude", run=run, env=env)
    args = seen["args"]
    assert args[:2] == ["/bin/claude", "-p"] and args[args.index("--tools") + 1] == ""
    assert "--bare" not in args  # --bare ignores the subscription login
    assert json.loads(args[args.index("--json-schema") + 1]) == Briefing.model_json_schema()
    assert "ANTHROPIC_API_KEY" not in seen["env"] and "ANTHROPIC_AUTH_TOKEN" not in seen["env"]
    assert seen["env"]["PATH"] == "/bin" and written == TODAYS


def test_invented_objects_are_dropped(data):
    facts = gather_facts(data)
    fake = Item(neo_reference_id="123", name="Fake", when="2030-01-01", why="Made up.")
    invented = TODAYS.model_copy(update={"items": [*TODAYS.items, fake]})
    written = write_with_claude_code(facts, rule_briefing(facts), claude="/bin/claude",
                                     run=lambda args, **kw: Done(reply(invented.model_dump())), env={})
    assert [i.neo_reference_id for i in written.items] == [NEAR]  # in today's facts; "123" is not


@pytest.mark.parametrize(("done", "message"), [
    (Done("", 1, "Not logged in. Run claude /login"), "Not logged in"),
    (Done(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True})), "reported an error"),
    (Done(reply({"headline": "x"})), "did not match"),
])
def test_claude_code_failures_are_writer_unavailable(data, done, message):
    facts = gather_facts(data)
    with pytest.raises(WriterUnavailable, match=message):
        write_with_claude_code(facts, rule_briefing(facts), claude="/bin/claude", run=lambda a, **k: done, env={})


def test_a_hung_claude_code_times_out(data):
    import subprocess

    def hang(args, **kw):
        raise subprocess.TimeoutExpired(args, kw["timeout"])

    facts = gather_facts(data)
    with pytest.raises(WriterUnavailable, match="did not answer"):
        write_with_claude_code(facts, rule_briefing(facts), claude="/bin/claude", run=hang, env={})


def test_finding_claude_prefers_claude_bin(tmp_path):
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    assert find_claude({"CLAUDE_BIN": str(binary)}) == str(binary)


# --------------------------------------------------------------------------- #
# Rendering, delivery and the command
# --------------------------------------------------------------------------- #


def test_markdown_and_json_are_written_per_day(tmp_path: Path):
    path = agent.save(GOOD, tmp_path, TODAY, NOW, "Claude (Claude Code subscription)")
    assert path.name == "2026-11-22.md"
    text = path.read_text()
    assert text.startswith("# Quiet sky; Zoozve's 2034 pass flagged early") and "◐ Watch" in text
    assert "written by Claude (Claude Code subscription)" in text
    assert "**524522 Zoozve (2002 VE68)** (`2524522`), 2034-10-31: Hazardous" in text
    assert Briefing.model_validate_json(path.with_suffix(".json").read_text()) == GOOD


def test_the_notification_passes_texts_as_arguments(monkeypatch):
    calls = []
    monkeypatch.setattr(agent.sys, "platform", "darwin")
    tricky = GOOD.model_copy(update={"headline": 'He said "end run" & quit'})
    agent.notify(tricky, run=lambda args, **kw: calls.append(args))
    (args,) = calls
    assert args[0] == "osascript" and args[-2:] == ['He said "end run" & quit', "◐ Watch"]
    assert not any("end run\"" in a for a in args[:-2])  # the text never becomes part of the script


def run_main(conn, tmp_path, *, writer: str = "rules", claude_code: Any = None, client: Any = None):
    notified: list[Briefing] = []

    @contextmanager
    def open_data(settings, today, now):
        yield data_for(conn)

    def no_claude_code(*args, **kwargs):
        raise AssertionError("the rules writer must not call Claude Code")

    code = agent.main(["--out", str(tmp_path), "--writer", writer], settings=Settings(ENV), open_data=open_data,
                      make_client=lambda: cast(Any, client or FakeClient()),
                      claude_code=claude_code or no_claude_code, notifier=notified.append, clock=lambda: NOW)
    text = (tmp_path / "2026-11-22.md").read_text() if (tmp_path / "2026-11-22.md").exists() else ""
    return code, notified, text


def test_rules_by_default_free_and_always_available(conn, tmp_path):
    seed(conn)
    code, notified, text = run_main(conn, tmp_path)
    assert code == agent.ExitCode.OK and notified[0].level == "critical" and "written by rules" in text


def test_claude_code_writes_it_when_asked(conn, tmp_path):
    seed(conn)
    code, notified, text = run_main(conn, tmp_path, writer="claude-code", claude_code=lambda facts, draft, model: GOOD)
    assert code == agent.ExitCode.OK and notified == [GOOD] and "written by Claude (Claude Code subscription)" in text


def test_claude_code_trouble_falls_back_to_the_rules(conn, tmp_path):
    seed(conn)

    def signed_out(facts, draft, model):
        raise WriterUnavailable("Claude Code failed (exit 1): Not logged in")

    code, notified, text = run_main(conn, tmp_path, writer="claude-code", claude_code=signed_out)
    assert code == agent.ExitCode.OK and notified[0].level == "critical"
    assert "written by rules (Claude unavailable: Claude Code failed (exit 1): Not logged in)" in text


def test_the_api_writer_without_credentials_falls_back(conn, tmp_path):
    seed(conn)
    code, _, text = run_main(conn, tmp_path, writer="api", client=FakeClient(api_key=None))
    assert code == agent.ExitCode.OK and "rules (Claude unavailable: no Claude API credentials" in text


def test_the_api_writer_with_rejected_credentials_falls_back(conn, tmp_path):
    seed(conn)

    class Rejecting(FakeClient):
        def tool_runner(self, **kwargs: Any) -> FakeRunner:
            response = httpx2.Response(401, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
            raise anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)

    code, _, text = run_main(conn, tmp_path, writer="api", client=Rejecting())
    assert code == agent.ExitCode.OK and "rules (Claude API error: AuthenticationError)" in text


def test_the_daily_job_is_a_no_op_unless_enabled(tmp_path):
    def must_not_open(*args):
        raise AssertionError("disabled: the database must not be touched")

    code = agent.main(["--if-enabled", "--out", str(tmp_path)], settings=Settings(ENV), open_data=must_not_open)
    assert code == agent.ExitCode.OK and not any(tmp_path.iterdir())
    assert Settings({**ENV, "BRIEFING_ENABLED": "true"}).briefing_enabled()


def test_a_database_outage_writes_nothing_and_calls_no_model(tmp_path):
    def down(*args):
        raise StorageError("connection refused")

    def no_model(*args, **kwargs):
        raise AssertionError("no model may run without data")

    code = agent.main(["--out", str(tmp_path), "--writer", "claude-code"], settings=Settings(ENV), open_data=down,
                      claude_code=no_model)
    assert code == agent.ExitCode.DATABASE_ERROR and not any(tmp_path.iterdir())


def test_an_unknown_writer_is_a_configuration_error(tmp_path):
    code = agent.main(["--out", str(tmp_path)], settings=Settings({**ENV, "BRIEFING_WRITER": "gpt"}))
    assert code == agent.ExitCode.CONFIG_ERROR
