"""The ``watchlist_proposals`` table and approval into ``watchlist`` (ADR 0004).

Satisfies :class:`application.ports.ProposalStore`. Analysis only inserts or refreshes ``pending`` rows;
:meth:`ProposalRepository.approve` is the only code here that writes ``watchlist``.

Every state change runs in one transaction with the proposal row locked (``FOR UPDATE``), so two
approvals or an approval and a rejection of the same proposal queue up instead of racing. The table's
constraints (one proposal per object and pass, one pending proposal per object) are the last line of
defence against concurrent analysis runs; a conflict means "already proposed", never an error.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any, Final

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from planetary_defense.application.ports import ApprovalOutcome
from planetary_defense.domain.catalog import IdempotencyClaim, WatchlistEntry
from planetary_defense.domain.errors import InvalidTransition, NotFound
from planetary_defense.domain.proposals import (
    ApprovalChoice,
    Candidate,
    ProposalStatus,
    Reason,
    WatchlistProposal,
)
from planetary_defense.infrastructure.catalog_repository import (
    ENTRY_COLUMNS,
    IDEMPOTENCY_TTL,
    entry_from_json,
    entry_from_row,
    entry_to_json,
    store_response,
    stored_response,
)
from planetary_defense.infrastructure.repository import _storage_error

# The watchlist entry of an approved proposal is found by object (one entry per object), so an entry
# that existed before the approval is reported too.
_COLUMNS: Final = """
    p.id::text, p.neo_reference_id, a.name, p.status, p.reason, p.metrics_snapshot, p.source, p.provider,
    p.model, p.suggested_priority, p.suggested_alert_threshold_ld, p.trace, p.created_at, p.updated_at, p.decided_at,
    CASE WHEN p.status = 'approved' THEN w.id::text END
"""
_FROM: Final = """
    FROM watchlist_proposals p
    JOIN asteroids a USING (neo_reference_id)
    LEFT JOIN watchlist w ON w.neo_reference_id = p.neo_reference_id
"""


def _proposal(r: Sequence[Any]) -> WatchlistProposal:
    (pid, ref, name, status, reason, metrics, source, provider, model, priority, threshold, trace, created, updated,
     decided, entry_id) = r
    return WatchlistProposal(pid, ref, name, ProposalStatus(status), reason, metrics, source, provider, model,
                             priority, threshold, list(trace or []), created, updated, decided, entry_id)


def _reason_values(reason: Reason) -> tuple[Any, ...]:
    """The columns a Reason fills: reason, source, provider, model, suggestions, trace."""
    return (reason.text, reason.source, reason.provider, reason.model, reason.suggested_priority,
            reason.suggested_alert_threshold_ld, Jsonb([step.to_json() for step in reason.trace]))


class ProposalRepository:
    def __init__(self, conn: psycopg.Connection, *, ttl: timedelta = IDEMPOTENCY_TTL) -> None:
        self._conn = conn
        self._ttl = ttl

    # ------------------------------------------------------------------ analysis

    def watched_ids(self) -> set[str]:
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute("SELECT neo_reference_id FROM watchlist")
                return {r[0] for r in cur.fetchall()}
        except psycopg.Error as exc:
            raise _storage_error("Reading the watchlist", exc) from exc

    def proposed_passes(self, neo_reference_ids: Sequence[str]) -> dict[str, dict[date, ProposalStatus]]:
        if not neo_reference_ids:
            return {}
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute("SELECT neo_reference_id, basis_date, status FROM watchlist_proposals "
                            "WHERE neo_reference_id = ANY(%s)", (list(neo_reference_ids),))
                rows = cur.fetchall()
        except psycopg.Error as exc:
            raise _storage_error("Reading proposals", exc) from exc
        found: dict[str, dict[date, ProposalStatus]] = {}
        for ref, day, status in rows:
            found.setdefault(ref, {})[day] = ProposalStatus(status)
        return found

    def create(self, candidate: Candidate, reason: Reason,
               status: ProposalStatus = ProposalStatus.PENDING) -> WatchlistProposal | None:
        if status not in (ProposalStatus.PENDING, ProposalStatus.DISMISSED):
            raise ValueError("analysis only creates pending or dismissed proposals")
        query = """
            INSERT INTO watchlist_proposals (neo_reference_id, basis_date, metrics_snapshot, reason, source,
                                             provider, model, suggested_priority, suggested_alert_threshold_ld, trace,
                                             status, decided_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s = 'dismissed' THEN clock_timestamp() END)
            ON CONFLICT DO NOTHING
            RETURNING id::text
        """
        return self._write(query, (candidate.neo_reference_id, candidate.approach_date, Jsonb(candidate.metrics()),
                                   *_reason_values(reason), status.value, status.value))

    def refresh(self, candidate: Candidate, reason: Reason) -> WatchlistProposal | None:
        query = """
            UPDATE watchlist_proposals
            SET basis_date = %s, metrics_snapshot = %s, reason = %s, source = %s, provider = %s, model = %s,
                suggested_priority = %s, suggested_alert_threshold_ld = %s, trace = %s, updated_at = clock_timestamp()
            WHERE neo_reference_id = %s AND status = 'pending'
              AND NOT EXISTS (SELECT 1 FROM watchlist_proposals q
                              WHERE q.neo_reference_id = %s AND q.basis_date = %s)
            RETURNING id::text
        """
        ref = candidate.neo_reference_id
        return self._write(query, (candidate.approach_date, Jsonb(candidate.metrics()), *_reason_values(reason),
                                   ref, ref, candidate.approach_date))

    def _write(self, query: str, params: Sequence[Any]) -> WatchlistProposal | None:
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute(query, params)  # type: ignore[arg-type]  # fixed SQL from this module
                row = cur.fetchone()
                return self._get(cur, row[0]) if row is not None else None
        except psycopg.errors.UniqueViolation:
            return None  # a concurrent run proposed it first
        except psycopg.errors.ForeignKeyViolation:
            return None  # known only from a cached orbit, not stored as an asteroid: it can't be watched
        except psycopg.Error as exc:
            raise _storage_error("Saving a proposal", exc) from exc

    # ------------------------------------------------------------------ reading

    def proposals(self, status: ProposalStatus | None, limit: int, offset: int) -> tuple[list[WatchlistProposal], int]:
        where = sql.SQL("WHERE p.status = %s") if status else sql.SQL("")
        params: list[Any] = [status.value] if status else []
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute(sql.SQL("SELECT COUNT(*) FROM watchlist_proposals p {w}").format(w=where), params)
                total = cur.fetchone()
                cur.execute(sql.SQL("SELECT {c} {f} {w} ORDER BY p.created_at DESC, p.id LIMIT %s OFFSET %s").format(
                    c=sql.SQL(_COLUMNS), f=sql.SQL(_FROM), w=where), [*params, limit, offset])
                rows = cur.fetchall()
        except psycopg.Error as exc:
            raise _storage_error("Listing proposals", exc) from exc
        return [_proposal(r) for r in rows], int(total[0]) if total else 0

    def _get(self, cur: psycopg.Cursor[Any], proposal_id: str) -> WatchlistProposal:
        cur.execute(sql.SQL("SELECT {c} {f} WHERE p.id = %s").format(c=sql.SQL(_COLUMNS), f=sql.SQL(_FROM)),
                    (proposal_id,))
        row = cur.fetchone()
        if row is None:
            raise NotFound(f"No watchlist proposal with ID {proposal_id}.")
        return _proposal(row)

    def _lock(self, cur: psycopg.Cursor[Any], proposal_id: str) -> tuple[str, ProposalStatus, str]:
        """Lock the proposal row; (object id, status, reason)."""
        cur.execute("SELECT neo_reference_id, status, reason FROM watchlist_proposals WHERE id = %s FOR UPDATE",
                    (proposal_id,))
        row = cur.fetchone()
        if row is None:
            raise NotFound(f"No watchlist proposal with ID {proposal_id}.")
        return row[0], ProposalStatus(row[1]), row[2]

    def _entry_of(self, cur: psycopg.Cursor[Any], neo_reference_id: str, lock: bool = False) -> WatchlistEntry | None:
        suffix = " FOR UPDATE OF w" if lock else ""
        cur.execute(f"SELECT {ENTRY_COLUMNS} FROM watchlist w JOIN asteroids a USING (neo_reference_id) "  # type: ignore[arg-type]
                    f"WHERE w.neo_reference_id = %s{suffix}", (neo_reference_id,))
        row = cur.fetchone()
        return entry_from_row(row) if row is not None else None

    # ------------------------------------------------------------------ decisions

    def approve(self, proposal_id: str, choice: ApprovalChoice, claim: IdempotencyClaim | None) -> ApprovalOutcome:
        """pending or dismissed -> approved (adding or linking the watchlist entry); approved -> no-op;
        rejected -> 409."""
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                if claim is not None:
                    stored = stored_response(cur, claim)
                    if stored is not None:
                        status, body = stored
                        return ApprovalOutcome(entry_from_json(body), created=status == 201, replayed=True)
                ref, status, reason = self._lock(cur, proposal_id)
                if status is ProposalStatus.REJECTED:
                    raise InvalidTransition("The proposal was rejected, so it cannot be approved.")
                entry = self._entry_of(cur, ref, lock=True)
                created = False
                if status in (ProposalStatus.PENDING, ProposalStatus.DISMISSED):
                    if entry is None:
                        cur.execute(
                            f"WITH w AS (INSERT INTO watchlist (neo_reference_id, priority, alert_threshold_ld, "  # type: ignore[arg-type]
                            f"note, tags, proposal_id) VALUES (%s, %s, %s, %s, %s, %s) RETURNING *) "
                            f"SELECT {ENTRY_COLUMNS} FROM w JOIN asteroids a USING (neo_reference_id)",
                            (ref, choice.priority, choice.alert_threshold_ld, (choice.note or reason)[:500],
                             list(choice.tags), proposal_id))
                        row = cur.fetchone()
                        assert row is not None  # an INSERT ... RETURNING returns its row or raises
                        entry, created = entry_from_row(row), True
                    else:  # watched in the meantime: link it, never duplicate it
                        cur.execute("UPDATE watchlist SET proposal_id = %s WHERE id = %s AND proposal_id IS NULL",
                                    (proposal_id, entry.id))
                        entry = self._entry_of(cur, ref)
                    cur.execute("UPDATE watchlist_proposals SET status = 'approved', decided_at = clock_timestamp(), "
                                "updated_at = clock_timestamp() WHERE id = %s", (proposal_id,))
                if entry is None:  # approved earlier, but the entry has since been removed
                    raise InvalidTransition("The proposal was approved, but its watchlist entry no longer exists.")
                if claim is not None:
                    store_response(cur, claim, 201 if created else 200, entry_to_json(entry), self._ttl)
                return ApprovalOutcome(entry, created=created)
        except (NotFound, InvalidTransition):
            raise
        except psycopg.Error as exc:
            raise _storage_error("Approving a proposal", exc) from exc

    def reject(self, proposal_id: str) -> WatchlistProposal:
        """pending or dismissed -> rejected; rejected -> no-op; approved -> 409."""
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                _, status, _ = self._lock(cur, proposal_id)
                if status is ProposalStatus.APPROVED:
                    raise InvalidTransition("The proposal was approved; remove the watchlist entry instead.")
                if status in (ProposalStatus.PENDING, ProposalStatus.DISMISSED):
                    cur.execute("UPDATE watchlist_proposals SET status = 'rejected', decided_at = clock_timestamp(), "
                                "updated_at = clock_timestamp() WHERE id = %s", (proposal_id,))
                return self._get(cur, proposal_id)
        except (NotFound, InvalidTransition):
            raise
        except psycopg.Error as exc:
            raise _storage_error("Rejecting a proposal", exc) from exc
