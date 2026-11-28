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
from planetary_defense.agents.briefing import Briefing, BriefingError, Item, write_briefing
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
# Rendering, delivery and the command
# --------------------------------------------------------------------------- #


def test_markdown_and_json_are_written_per_day(tmp_path: Path):
    path = agent.save(GOOD, tmp_path, TODAY, NOW)
    assert path.name == "2026-11-22.md"
    text = path.read_text()
    assert text.startswith("# Quiet sky; Zoozve's 2034 pass flagged early") and "◐ Watch" in text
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


def run_main(conn, tmp_path, client: Any = None, env: dict | None = None, argv: list[str] | None = None):
    notified: list[Briefing] = []

    @contextmanager
    def open_data(settings, today, now):
        yield data_for(conn)

    code = agent.main(argv or ["--out", str(tmp_path)], settings=Settings(env or ENV), open_data=open_data,
                      make_client=lambda: cast(Any, client or FakeClient()), notifier=notified.append,
                      clock=lambda: NOW)
    return code, notified


def test_the_command_writes_and_notifies(conn, tmp_path):
    seed(conn)
    code, notified = run_main(conn, tmp_path)
    assert code == agent.ExitCode.OK and notified == [GOOD]
    assert (tmp_path / "2026-11-22.md").exists()


def test_the_daily_job_is_a_no_op_unless_enabled(tmp_path):
    def must_not_open(*args):
        raise AssertionError("disabled: the database must not be touched")

    code = agent.main(["--if-enabled", "--out", str(tmp_path)], settings=Settings(ENV), open_data=must_not_open)
    assert code == agent.ExitCode.OK and not any(tmp_path.iterdir())
    assert Settings({**ENV, "BRIEFING_ENABLED": "true"}).briefing_enabled()


def test_a_database_outage_spends_no_tokens(tmp_path):
    client = FakeClient()

    def down(*args):
        raise StorageError("connection refused")

    code = agent.main(["--out", str(tmp_path)], settings=Settings(ENV), open_data=down,
                      make_client=lambda: cast(Any, client))
    assert code == agent.ExitCode.DATABASE_ERROR and client.calls == []


def test_rejected_credentials_are_a_configuration_error(conn, tmp_path):
    seed(conn)

    class Rejecting(FakeClient):
        def tool_runner(self, **kwargs: Any) -> FakeRunner:
            response = httpx2.Response(401, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
            raise anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)

    code, notified = run_main(conn, tmp_path, client=Rejecting())
    assert code == agent.ExitCode.CONFIG_ERROR and notified == [] and not any(tmp_path.iterdir())


def test_no_briefing_exits_5_and_writes_nothing(conn, tmp_path):
    seed(conn)
    code, _ = run_main(conn, tmp_path, client=FakeClient(FakeMessage("refusal", None)))
    assert code == agent.ExitCode.NO_BRIEFING and not any(tmp_path.iterdir())



def test_missing_credentials_stop_before_the_database(tmp_path):
    def must_not_open(*args):
        raise AssertionError("no credentials: the database must not be touched")

    code = agent.main(["--out", str(tmp_path)], settings=Settings(ENV), open_data=must_not_open,
                      make_client=lambda: cast(Any, FakeClient(api_key=None)))
    assert code == agent.ExitCode.CONFIG_ERROR


def test_credentials_from_a_real_client_are_detected():
    assert agent.has_credentials(anthropic.Anthropic(api_key="sk-test"))
    assert not agent.has_credentials(FakeClient(api_key=None))
