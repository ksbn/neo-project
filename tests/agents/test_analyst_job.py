"""``neo-analyst`` (ADR 0006): one analysis run, a report, a notification, and the daily job's gate."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest

from planetary_defense.agents import analyst as job
from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.application.ports import ChatClient
from planetary_defense.application.watchlist_analyst import WatchlistAnalyst
from planetary_defense.config import Settings
from planetary_defense.domain.anomaly_rules import default_rules
from planetary_defense.domain.errors import StorageError
from planetary_defense.domain.proposals import ProposalCriteria
from planetary_defense.infrastructure.catalog_repository import ObjectRepository, WatchlistRepository
from planetary_defense.infrastructure.llm import HttpLlmClient
from planetary_defense.infrastructure.proposal_repository import ProposalRepository
from planetary_defense.infrastructure.repository import AsteroidRepository, OrbitRepository

from ..api.conftest import KF54, NEAR, TODAY, ZOOZVE, seed
from ..api.test_analyst_agent import ScriptedChat, decide, item

ENABLED = Settings({"ANALYST_ENABLED": "true"})


def factory(conn: psycopg.Connection):
    @contextmanager
    def open_analyst(_settings: Settings, chat: ChatClient | None, missing: str,
                     owner: str | None = None) -> Iterator[WatchlistAnalyst]:
        objects, orbits = ObjectRepository(conn, owner=owner), OrbitRepository(conn)
        catalog = CatalogService(objects, AsteroidRepository(conn), orbits, WatchlistRepository(conn, owner=owner))
        yield WatchlistAnalyst(objects, orbits, ProposalRepository(conn, owner=owner), default_rules(),
                               ProposalCriteria(), inspect=catalog.get_object, chat=chat, chat_missing_reason=missing)

    return open_analyst


def agent_skipping_kf54(turn_no: int, ids: list[str], _m: list[dict[str, Any]]):
    if turn_no == 0:
        return [decide(item(NEAR, priority="critical", threshold=1.0), item(ZOOZVE, priority="high", threshold=11),
                       item(KF54, "skip", None, reason="18.8 LD and no closer pass predicted."))]
    return "done"


def run(conn: psycopg.Connection, argv: list[str], chat: ChatClient | None = None, missing: str = job.NO_PROVIDER,
        settings: Settings = ENABLED) -> tuple[int, list[job.Notice]]:
    shown: list[job.Notice] = []
    code = job.main(argv, settings=settings, make_chat=lambda _s: (chat, missing), open_analyst=factory(conn),
                    owners=lambda _s: [None], notifier=shown.append, today=lambda: TODAY)
    return code, shown


# --------------------------------------------------------------------------- runs


def test_the_agent_run_proposes_dismisses_and_notifies(conn, capsys):
    seed(conn)
    code, shown = run(conn, ["--print"], ScriptedChat(agent_skipping_kf54))
    assert code == job.ExitCode.OK
    assert shown == [job.Notice(
        title="ASTRAEA · 2 new proposals",
        subtitle="Decided by agent (groq llama-3.3-70b-versatile, 1 call)",
        message="(2026 WN1) (critical), 524522 Zoozve (2002 VE68) (high) · 1 dismissed by the agent")]
    printed = capsys.readouterr().out
    assert "3 candidate(s) · 2 new · 0 updated · 0 already decided · 1 dismissed" in printed
    assert "+ 524522 Zoozve (2002 VE68) (high, alert ≤ 11 LD):" in printed
    assert "- (2001 KF54) dismissed: 18.8 LD and no closer pass predicted." in printed
    assert conn.execute("SELECT count(*) FROM watchlist").fetchone() == (0,)  # proposes only


def test_a_second_run_on_the_same_data_is_quiet_and_free(conn):
    seed(conn)
    run(conn, [], ScriptedChat(agent_skipping_kf54))
    chat = ScriptedChat(agent_skipping_kf54)
    code, shown = run(conn, [], chat)
    assert (code, shown, chat.requests) == (job.ExitCode.OK, [], [])
    assert job.report(job_outcome_after_rerun(conn)).endswith("decided by nobody: nothing new, no model calls")


def job_outcome_after_rerun(conn: psycopg.Connection):
    with factory(conn)(ENABLED, None, job.NO_PROVIDER) as analyst:
        return analyst.analyze(TODAY)


def test_without_a_provider_the_rules_decide_and_the_notification_says_why(conn):
    seed(conn)
    code, shown = run(conn, [], None, "LLM_PROVIDER=groq but GROQ_API_KEY and GROQ_MODEL is not set")
    assert code == job.ExitCode.OK
    assert shown[0].title == "ASTRAEA · 3 new proposals"
    assert shown[0].subtitle == "Rules decided: LLM_PROVIDER=groq but GROQ_API_KEY and GROQ_MODEL is not set"
    assert shown[0].message == "(2026 WN1), 524522 Zoozve (2002 VE68), (2001 KF54)"


def test_rules_only_never_calls_the_model(conn):
    seed(conn)
    chat = ScriptedChat(agent_skipping_kf54)
    code, shown = run(conn, ["--rules-only", "--max-proposals", "1", "--no-notify"], chat)
    assert (code, shown, chat.requests) == (job.ExitCode.OK, [], [])
    assert conn.execute("SELECT count(*) FROM watchlist_proposals").fetchone() == (1,)


def test_the_daily_job_is_a_no_op_unless_enabled(conn):
    seed(conn)
    code, shown = run(conn, ["--if-enabled"], ScriptedChat(agent_skipping_kf54), settings=Settings({}))
    assert (code, shown) == (job.ExitCode.OK, [])
    assert conn.execute("SELECT count(*) FROM watchlist_proposals").fetchone() == (0,)


def test_a_database_outage_is_exit_4_and_no_notification():
    @contextmanager
    def broken(*_args: Any) -> Iterator[WatchlistAnalyst]:
        raise StorageError("Connecting to PostgreSQL failed")
        yield  # pragma: no cover

    shown: list[job.Notice] = []
    code = job.main([], settings=ENABLED, make_chat=lambda _s: (None, job.NO_PROVIDER), open_analyst=broken,
                    owners=lambda _s: [None], notifier=shown.append)
    assert (code, shown) == (job.ExitCode.DATABASE_ERROR, [])


def test_missing_database_settings_are_exit_1():
    assert job.main(["--no-notify"], settings=ENABLED) == job.ExitCode.CONFIG_ERROR


# --------------------------------------------------------------------------- pieces


def test_build_chat_turns_bad_llm_settings_into_a_reason_not_a_failure():
    assert job.build_chat(Settings({})) == (None, job.NO_PROVIDER)
    chat, _ = job.build_chat(Settings({"GROQ_API_KEY": "k", "GROQ_MODEL": "openai/gpt-oss-120b"}))
    assert isinstance(chat, HttpLlmClient) and (chat.provider, chat.model) == ("groq", "openai/gpt-oss-120b")
    none, why = job.build_chat(Settings({"LLM_PROVIDER": "groq"}))
    assert none is None and "GROQ_API_KEY" in why


def test_the_notification_passes_texts_as_arguments(monkeypatch):
    monkeypatch.setattr(job.sys, "platform", "darwin")
    calls: list[list[str]] = []
    job.notify(job.Notice('T "quoted"', "S", "M; do shell script"), run=lambda args, **_kw: calls.append(args))
    (args,) = calls
    assert args[0] == "osascript" and args[-4:] == ["--", 'T "quoted"', "S", "M; do shell script"]
    assert all('"quoted"' not in a for a in args[:-3])  # never inside the AppleScript itself


def test_more_than_three_new_proposals_are_summarised(conn):
    seed(conn)
    code, shown = run(conn, ["--max-proposals", "3"], None)
    assert code == job.ExitCode.OK and shown[0].message.count(",") == 2


def test_the_daily_job_runs_the_analyst_before_the_briefing_best_effort():
    script = (Path(__file__).resolve().parents[2] / "scripts" / "daily_pipeline.sh").read_text()
    analyst = script.index("planetary_defense.agents.analyst --if-enabled")
    briefing = script.index("planetary_defense.agents.briefing --if-enabled")
    assert analyst < briefing
    assert '|| log "Watchlist Analyst did not run' in script  # never changes the job's exit code


@pytest.mark.parametrize(("value", "enabled"), [("true", True), ("1", True), ("yes", True), ("", False), ("no", False)])
def test_analyst_enabled_setting(value, enabled):
    assert Settings({"ANALYST_ENABLED": value}).analyst_enabled() is enabled


@pytest.mark.parametrize(("env", "argv", "expected"), [
    ({}, [], 365),
    ({"ANALYST_HORIZON_DAYS": "3653"}, [], 3653),
    ({"ANALYST_HORIZON_DAYS": "3653"}, ["--horizon-days", "30"], 30),
])
def test_the_horizon_comes_from_the_flag_then_the_setting(env, argv, expected):
    seen: dict[str, Any] = {}

    class Spy:
        def analyze(self, _today: Any, **kw: Any) -> Any:
            seen.update(kw)
            raise StorageError("stop here")

    @contextmanager
    def open_spy(*_args: Any) -> Iterator[Any]:
        yield Spy()

    job.main(argv, settings=Settings({"ANALYST_ENABLED": "true", **env}), make_chat=lambda _s: (None, "x"),
             open_analyst=open_spy, owners=lambda _s: [None], notifier=lambda _n: None)
    assert seen["horizon_days"] == expected


def test_a_bad_horizon_setting_is_a_configuration_error():
    with pytest.raises(Exception, match="ANALYST_HORIZON_DAYS"):
        Settings({"ANALYST_HORIZON_DAYS": "forever"}).analyst_horizon_days()
    assert job.main([], settings=Settings({"ANALYST_HORIZON_DAYS": "0"}), make_chat=lambda _s: (None, "x"),
                    open_analyst=lambda *_a: (_ for _ in ()).throw(AssertionError("not reached")),
                    notifier=lambda _n: None) == job.ExitCode.CONFIG_ERROR



def test_updates_read_as_changes_in_the_report_and_the_notification(conn, capsys):
    from ..api.conftest import NEAR

    seed(conn)
    conn.execute("INSERT INTO watchlist (neo_reference_id, priority, alert_threshold_ld) VALUES (%s, 'low', 2)",
                 (NEAR,))
    code, shown = run(conn, ["--rules-only", "--print"])
    assert code == job.ExitCode.OK
    assert "  ~ (2026 WN1): low -> critical (update): " in capsys.readouterr().out
    assert shown[0].message.startswith("(2026 WN1) (update: critical)")


# --------------------------------------------------------------------------- one run per user (ADR 0015)


def test_each_signed_in_active_user_gets_their_own_analysis(conn, capsys):
    from planetary_defense.infrastructure.user_repository import UserRepository

    seed(conn)
    users = UserRepository(conn)
    ada, bob = users.add("ada@example.org", "user"), users.add("bob@example.org", "user")
    conn.execute("INSERT INTO watchlist (neo_reference_id, priority, user_id) VALUES (%s, 'high', %s)", (NEAR, ada.id))
    code = job.main(["--rules-only", "--no-notify", "--print"], settings=ENABLED, open_analyst=factory(conn),
                    owners=lambda _s: [ada.id, bob.id], today=lambda: TODAY)
    assert code == job.ExitCode.OK
    mine = dict(conn.execute("SELECT user_id::text, array_agg(neo_reference_id ORDER BY neo_reference_id) "
                             "FROM watchlist_proposals WHERE kind = 'watch' GROUP BY user_id").fetchall())
    assert NEAR not in mine[ada.id] and NEAR in mine[bob.id]  # Ada already watches it; Bob doesn't
    out = capsys.readouterr().out
    assert f"--- user {ada.id}" in out and f"--- user {bob.id}" in out


def test_who_is_analysed():
    from datetime import UTC, datetime

    from planetary_defense.domain.users import User

    def user(uid: str, *, active: bool = True, signed_up: bool = True) -> User:
        return User(uid, f"{uid}@example.org", "user", active, datetime(2026, 12, 1, tzinfo=UTC), None, signed_up)

    assert job.analysed_owners([]) == [None]  # no allow-list: the unowned list of local development
    assert job.analysed_owners([user("a"), user("b", active=False), user("c", signed_up=False)]) == ["a"]
