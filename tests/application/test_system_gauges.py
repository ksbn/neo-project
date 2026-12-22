"""The system state gauges: what they read, how often they read it, and that a failed read never breaks an export."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import psycopg

from planetary_defense.application.metrics import SystemGauges, SystemState

LAST_OK = datetime(2026, 12, 22, 7, tzinfo=UTC)
STATE = SystemState(last_success_at=LAST_OK, active_users=3, inactive_users=1,
                    pending_proposals=2, watchlist_entries=5)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Reader:
    def __init__(self, *results: SystemState | Exception) -> None:
        self.results, self.calls = list(results), 0

    def __call__(self) -> SystemState:
        self.calls += 1
        result = self.results[min(self.calls, len(self.results)) - 1]
        if isinstance(result, Exception):
            raise result
        return result


def test_the_state_is_read_at_most_once_per_period():
    clock, read = Clock(), Reader(STATE)
    gauges = SystemGauges(read, ttl_s=300, clock=clock)
    assert gauges.state() == STATE
    clock.now += 299
    assert gauges.state() == STATE
    assert read.calls == 1
    clock.now += 1
    gauges.state()
    assert read.calls == 2


def test_an_idle_server_keeps_reporting_the_last_state_without_waking_the_database():
    clock, read = Clock(), Reader(STATE)
    gauges = SystemGauges(read, ttl_s=300, idle_aware=True, clock=clock)
    assert gauges.state() == STATE  # the first export reads: there is nothing to report yet
    clock.now += 3600
    assert gauges.state() == STATE
    assert read.calls == 1
    gauges.busy()
    gauges.state()
    assert read.calls == 2
    clock.now += 3600
    gauges.state()
    assert read.calls == 2  # busy() counts once


def test_a_failed_read_is_logged_keeps_the_last_state_and_waits_for_the_next_period(caplog):
    clock, read = Clock(), Reader(STATE, psycopg.OperationalError("server closed the connection"))
    gauges = SystemGauges(read, ttl_s=300, clock=clock)
    gauges.state()
    clock.now += 300
    with caplog.at_level(logging.WARNING):
        assert gauges.state() == STATE
    assert "Could not read the system state" in caplog.text
    clock.now += 10
    gauges.state()
    assert read.calls == 2


def test_nothing_is_reported_when_the_first_read_fails():
    gauges = SystemGauges(Reader(RuntimeError("no database")))
    assert gauges.state() is None
