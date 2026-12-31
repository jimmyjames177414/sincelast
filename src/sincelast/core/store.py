"""The durable, ordered, idempotent event log.

This is the thing ``rollcall`` deliberately does not have. Coherence is a temporal
question -- *what did this agent observe, and when, and has it changed since* -- and a
stateless point-in-time collector cannot answer it by construction.

## Why there is no daemon

Hook processes open this file and write to it directly; the CLI opens it and reads. There is
no server in between, in v0.1 or in the plan. A daemon is one more thing that can be
silently dead, and a coherence tool that is silently not running is worse than none: the
user believes they are covered. SQLite with WAL already provides the multi-process ordering
a daemon would have been introduced to provide.

## What the caller may and may not decide

``seq`` is assigned here and nowhere else. Several hook processes append at the same
instant and only the store sees all of them, so a caller-supplied ``seq`` is overwritten
rather than honoured -- silently, because the alternative is raising inside a hook over a
field the caller had no way to choose correctly.

``idempotency_key`` is the caller's, and it is the caller's whole responsibility. A key
already in the log returns the stored event unchanged. Retries and duplicate deliveries are
normal here, not exceptional: Claude supplies ``tool_use_id``, hooks are re-run, and the
same payload arrives twice as a matter of course.

The key must be unique **per event**, not per tool call. One ``Edit`` produces a
``PreToolUse`` write intent and a ``PostToolUse`` change, and both carry the same
``tool_use_id``; a producer that uses it bare for both will find the second collapsed into
the first and silently lost. Namespace it -- ``toolu_x:intent``, ``toolu_x:change``.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Config
from ..errors import ContractError, StoreUnavailable
from ..events import Event, EventKind
from ..model import Decision, Lease, Observation, WriteIntent
from . import EventStore, schema
from .liveness import is_dead
from .state import (
    close_written,
    collapse_intents,
    collapse_reads,
    decode_decision,
    decode_lease,
    decode_observation,
    decode_write_intent,
    epoch_seconds,
    fold_decisions,
    fold_leases,
    parse_datetime,
)

_READ_KINDS_SQL = "('observe', 'refresh')"

_SUPERSEDED_UNREVISIONED_READS_SQL = f"""
SELECT seq FROM events AS e
WHERE e.kind IN {_READ_KINDS_SQL}
  AND e.resource_path IS NOT NULL
  AND e.revision IS NULL
  AND EXISTS (
      SELECT 1 FROM events AS newer
      WHERE newer.kind IN {_READ_KINDS_SQL}
        AND newer.revision IS NULL
        AND newer.agent_key = e.agent_key
        AND newer.resource_root = e.resource_root
        AND newer.resource_path = e.resource_path
        AND (newer.at_epoch > e.at_epoch
             OR (newer.at_epoch = e.at_epoch AND newer.seq > e.seq))
  )
"""
"""Reads that arrived with no revision, superseded by a later one of the same resource.

A read with no revision can never be a dependency -- there is nothing to compare a change
against -- so its only value is diagnostic: it is the evidence that reads are arriving
unenriched. One per resource carries that evidence; the rest are pure volume, and when
enrichment is misconfigured *every* read is one of these, at full read volume, which is
exactly the growth the revisioned rule exists to prevent.

Grouped without a revision, and deliberately not superseded by a revisioned read of the same
resource. Enrichment can fail intermittently, and erasing the marker as soon as one good read
lands would hide that.
"""

_SUPERSEDED_READS_SQL = f"""
SELECT seq FROM events AS e
WHERE e.kind IN {_READ_KINDS_SQL}
  AND e.resource_path IS NOT NULL
  AND e.revision IS NOT NULL
  AND EXISTS (
      SELECT 1 FROM events AS newer
      WHERE newer.kind IN {_READ_KINDS_SQL}
        AND newer.agent_key = e.agent_key
        AND newer.resource_root = e.resource_root
        AND newer.resource_path = e.resource_path
        AND newer.revision = e.revision
        AND (newer.at_epoch > e.at_epoch
             OR (newer.at_epoch = e.at_epoch AND newer.seq > e.seq))
  )
"""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SqliteEventStore(EventStore):
    """``EventStore`` over stdlib ``sqlite3``. Constructed through :func:`open_store`.

    Every public method turns a ``sqlite3.Error`` into :class:`StoreUnavailable`. That is
    the contract the rest of the system is built on: an unreachable or corrupt store becomes
    a ``degraded`` reason on the coherence check, never an exception escaping into a hook.
    A hook that dies can interfere with the agent it exists to protect, which would make
    this tool a hazard rather than a safeguard.
    """

    def __init__(
        self,
        config: Config,
        *,
        clock: Callable[[], datetime] | None = None,
        busy_timeout_ms: int = schema.BUSY_TIMEOUT_MS,
    ) -> None:
        self._config = config
        self._clock = clock or _utc_now
        self._busy_timeout_ms = busy_timeout_ms
        self._db_path = schema.prepare_state_dir(Path(config.state_dir))
        self._conn: sqlite3.Connection | None = schema.connect(
            self._db_path, busy_timeout_ms=busy_timeout_ms
        )
        self._owner_pid = os.getpid()
        try:
            schema.apply_schema(self._conn)
        except StoreUnavailable:
            self.close()
            raise
        schema.harden(self._db_path)

    # ------------------------------------------------------------------ plumbing

    @property
    def path(self) -> Path:
        """Where the log lives. ``doctor`` prints it; ``reset`` deletes it."""
        return self._db_path

    def _connection(self) -> sqlite3.Connection:
        """The connection, reopened if this process inherited it across a ``fork``.

        A forked child inherits the parent's file descriptors and SQLite's locking state
        along with them; two processes sharing one connection corrupt each other's
        transactions in ways that surface much later and somewhere else. Hooks are separate
        processes and normally open their own store, so this guard costs nothing and removes
        a whole class of bug from anything that does fork.
        """
        if self._conn is None:
            raise StoreUnavailable("event store is closed")
        if os.getpid() != self._owner_pid:
            self._conn = schema.connect(self._db_path, busy_timeout_ms=self._busy_timeout_ms)
            self._owner_pid = os.getpid()
        return self._conn

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One transaction, taken with the write lock held from the start.

        ``BEGIN IMMEDIATE`` rather than the default deferred begin: a deferred transaction
        acquires a read lock and upgrades on first write, and two writers that both hold
        read locks cannot both upgrade -- one gets ``SQLITE_BUSY`` immediately and
        ``busy_timeout`` does not apply to that case. Taking the write lock up front turns
        contention into a wait, which is what the timeout is for.
        """
        conn = self._connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot begin a write transaction: {exc}") from exc
        try:
            yield conn
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        try:
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise StoreUnavailable(f"cannot commit: {exc}") from exc

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(sqlite3.Error):
                self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------ append

    def append(self, events: Sequence[Event]) -> list[Event]:
        """Assign ``seq`` and persist, as one transaction.

        All of the batch lands or none of it does. A process killed part way through leaves
        nothing behind: the uncommitted WAL frames carry no commit record and the next
        reader steps over them.
        """
        if not events:
            return []
        rows = [self._to_row(event) for event in events]
        with self._write() as conn:
            for row in rows:
                conn.execute(
                    "INSERT INTO events (kind, at, at_epoch, agent_key, repo_root,"
                    " idempotency_key, schema_version, payload, resource_root, resource_path,"
                    " revision)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (idempotency_key) DO NOTHING",
                    row,
                )
            stored = self._fetch_by_keys(conn, [str(row[5]) for row in rows])
        result: list[Event] = []
        for row in rows:
            key = str(row[5])
            found = stored.get(key)
            if found is None:  # pragma: no cover - a row that was just written must exist
                raise StoreUnavailable(f"event {key} vanished immediately after being written")
            result.append(found)
        return result

    def _to_row(self, event: Event) -> tuple[Any, ...]:
        at = parse_datetime(event.at) or _utc_now()
        try:
            payload = json.dumps(event.payload, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ContractError(
                f"event {event.idempotency_key!r} has a payload that is not JSON: {exc}"
            ) from exc
        resource_root, resource_path, revision = _denormalise(event)
        return (
            event.kind.value,
            at.isoformat(),
            epoch_seconds(at),
            event.agent_key,
            event.repo_root,
            event.idempotency_key,
            event.schema,
            payload,
            resource_root,
            resource_path,
            revision,
        )

    @staticmethod
    def _fetch_by_keys(conn: sqlite3.Connection, keys: Sequence[str]) -> dict[str, Event]:
        found: dict[str, Event] = {}
        unique = list(dict.fromkeys(keys))
        for start in range(0, len(unique), 400):
            chunk = unique[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            cursor = conn.execute(
                f"SELECT {schema.EVENT_COLUMNS} FROM events"
                f" WHERE idempotency_key IN ({placeholders})",
                chunk,
            )
            for row in cursor.fetchall():
                event = _row_to_event(row)
                found[event.idempotency_key] = event
        return found

    # ------------------------------------------------------------------ read

    def read_since(self, seq: int, *, repo_root: str | None = None) -> Iterable[Event]:
        """Every event after ``seq``, in ``seq`` order, streamed.

        Ordered by ``seq`` and never by ``at``: hooks fire from several processes and their
        timestamps arrive out of order, so wall-clock time is not the log's ordering. The
        result is a lazy iterator over an open cursor -- the log outlives any one session and
        materialising it would defeat the point of having one.
        """
        conn = self._connection()
        sql = f"SELECT {schema.EVENT_COLUMNS} FROM events WHERE seq > ?"
        params: list[Any] = [int(seq)]
        if repo_root is not None:
            sql += " AND repo_root = ?"
            params.append(repo_root)
        sql += " ORDER BY seq"
        try:
            cursor = conn.execute(sql, params)
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot read the event log: {exc}") from exc
        return _stream(cursor)

    def observations(self, agent_key: str, *, repo_root: str, since_s: float) -> list[Observation]:
        """This agent's live read dependencies, most recent read of each resource+revision.

        ``since_s`` is the dependency TTL -- pass ``config.dependency_ttl_s``. An observation
        from four hours ago is history, not something the agent is still reasoning from, and
        treating it as live is how a tool starts warning about files nobody is thinking about
        any more.

        Rows whose payload does not match the contract in ``state.py`` are skipped rather
        than raised on. They stay in the log to be inspected; they simply are not
        dependencies.
        """
        cutoff = epoch_seconds(self._clock()) - float(since_s)
        conn = self._connection()
        try:
            cursor = conn.execute(
                f"SELECT {schema.EVENT_COLUMNS} FROM events"
                f" WHERE kind IN {_READ_KINDS_SQL}"
                "   AND agent_key = ? AND resource_root = ? AND at_epoch >= ?"
                "   AND resource_path IS NOT NULL AND revision IS NOT NULL"
                " ORDER BY seq",
                (agent_key, repo_root, cutoff),
            )
            rows = cursor.fetchall()
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot read observations: {exc}") from exc
        decoded = [
            observation
            for observation in (decode_observation(_row_to_event(row).payload) for row in rows)
            if observation is not None
        ]
        return collapse_reads(decoded)

    def write_intents(self, *, repo_root: str, live_only: bool = True) -> list[WriteIntent]:
        """Declared intentions to modify, one per agent per resource.

        With ``live_only``, an intent is dropped when its TTL has passed **or** when its
        owning process is provably gone. Scenario S5: a closed terminal must not hold a file
        against a live agent for the rest of the TTL. Provably is the operative word -- an
        intent whose liveness cannot be determined is kept, and the TTL remains its bound. An
        intent also ends when its own write has landed.
        """
        conn = self._connection()
        try:
            cursor = conn.execute(
                f"SELECT {schema.EVENT_COLUMNS} FROM events"
                " WHERE kind IN (?, ?) AND repo_root = ? ORDER BY seq",
                (EventKind.WRITE_INTENT.value, EventKind.CHANGE.value, repo_root),
            )
            events = [_row_to_event(row) for row in cursor.fetchall()]
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot read write intents: {exc}") from exc
        decoded = [
            intent
            for intent in (
                decode_write_intent(event.payload)
                for event in events
                if event.kind is EventKind.WRITE_INTENT
            )
            if intent is not None
        ]
        collapsed = collapse_intents(decoded)
        if not live_only:
            return collapsed
        now = self._clock()
        return [
            intent
            for intent in close_written(collapsed, events)
            if intent.is_live(now) and not is_dead(intent.agent.pid, intent.agent.create_time)
        ]

    # ------------------------------------------------------------------ tokens

    def next_token(self, scope: str) -> int:
        """Allocate the next fencing token for ``scope``. Strictly increasing, never reused.

        Here for the same reason ``seq`` is: several processes contend and only the store can
        order them. A caller that reads the highest existing token and writes ``max + 1`` has
        a read-modify-write race, and the consequence is not a merely weaker lease -- it is a
        lease that provides no protection at all. A fencing token's whole purpose is that a
        holder resuming after expiry can be rejected by comparing tokens; if two holders can
        carry the same one, the comparison proves nothing. Measured with eight processes
        synchronised across the read: all eight were told they held the lease with token 1.

        The counter lives in its own table rather than being derived from the log, because a
        derived one would be reset by ``compact()`` and start reissuing tokens it had already
        handed out. Scoped by name so a token means something to the resource it guards.
        """
        with self._write() as conn:
            try:
                conn.execute(
                    "INSERT INTO counters (scope, value) VALUES (?, 1)"
                    " ON CONFLICT (scope) DO UPDATE SET value = value + 1",
                    (scope,),
                )
                row = conn.execute(
                    "SELECT value FROM counters WHERE scope = ?", (scope,)
                ).fetchone()
            except sqlite3.Error as exc:
                raise StoreUnavailable(f"cannot allocate a fencing token: {exc}") from exc
        if row is None:  # pragma: no cover - the row was just written in this transaction
            raise StoreUnavailable(f"fencing token for {scope!r} vanished after being written")
        return int(row[0])

    # ------------------------------------------------------------------ ledgers

    def decisions(self, *, repo_root: str, active_only: bool = True) -> list[Decision]:
        """The decision ledger. Latest event per decision id wins.

        Here rather than in the caller so there is one decoder for a decision payload. Two
        would drift, and a ledger that disagrees with itself about which constraints are in
        force is worse than one nobody consults.
        """
        decoded = [
            decision
            for decision in (
                decode_decision(event.payload)
                for event in self._events_of_kind(EventKind.DECISION, repo_root)
            )
            if decision is not None
        ]
        return fold_decisions(decoded, active_only=active_only)

    def leases(self, *, repo_root: str, held_only: bool = True) -> list[Lease]:
        """Leases, most recent acquire or release per resource.

        A lease is held when its latest event was an acquire and its TTL has not run out.
        Liveness of the holder is deliberately *not* consulted: a lease is a time-bounded
        claim and its fencing token is what makes a late holder rejectable, so expiry is the
        mechanism. That is the opposite of a write intent, where a dead claimant must release
        its hold early -- see ``write_intents``.
        """
        pairs = [
            (lease, event.kind is EventKind.LEASE_RELEASE)
            for lease, event in (
                (decode_lease(event.payload), event) for event in self._lease_events(repo_root)
            )
            if lease is not None
        ]
        return fold_leases(pairs, now=self._clock(), held_only=held_only)

    def _events_of_kind(self, kind: EventKind, repo_root: str) -> list[Event]:
        conn = self._connection()
        try:
            rows = conn.execute(
                f"SELECT {schema.EVENT_COLUMNS} FROM events"
                " WHERE kind = ? AND repo_root = ? ORDER BY seq",
                (kind.value, repo_root),
            ).fetchall()
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot read {kind.value} events: {exc}") from exc
        return [_row_to_event(row) for row in rows]

    def _lease_events(self, repo_root: str) -> list[Event]:
        conn = self._connection()
        try:
            rows = conn.execute(
                f"SELECT {schema.EVENT_COLUMNS} FROM events"
                " WHERE kind IN (?, ?) AND repo_root = ? ORDER BY seq",
                (EventKind.LEASE_ACQUIRE.value, EventKind.LEASE_RELEASE.value, repo_root),
            ).fetchall()
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot read lease events: {exc}") from exc
        return [_row_to_event(row) for row in rows]

    # ------------------------------------------------------------------ compaction

    def compact(self, *, keep_s: float) -> int:
        """Drop superseded reads and everything past the horizon. Returns rows removed.

        Three rules, in this order. A read that a later read of the same resource at the same
        revision has superseded is dropped whatever its age -- that is the repeat-read
        collapse made permanent, and reads are the volume. A read that arrived with no
        revision is dropped on the same basis, grouped by resource alone, keeping the most
        recent as the marker that enrichment is not producing revisions. Then everything
        older than ``keep_s`` goes, of every kind.

        Safe to run while hooks are appending: it is one ``BEGIN IMMEDIATE`` transaction, so
        concurrent writers wait rather than fail, and readers on WAL keep their snapshot.
        ``seq`` is ``AUTOINCREMENT``, so a value freed here is never handed out again and
        ``read_since`` cannot be made to skip an event by compacting behind it.
        """
        cutoff = epoch_seconds(self._clock()) - float(keep_s)
        with self._write() as conn:
            try:
                superseded = [int(row[0]) for row in conn.execute(_SUPERSEDED_READS_SQL).fetchall()]
                superseded += [
                    int(row[0])
                    for row in conn.execute(_SUPERSEDED_UNREVISIONED_READS_SQL).fetchall()
                ]
                removed = _delete_seqs(conn, superseded)
                cursor = conn.execute("DELETE FROM events WHERE at_epoch < ?", (cutoff,))
                removed += max(cursor.rowcount, 0)
            except sqlite3.Error as exc:
                raise StoreUnavailable(f"cannot compact the event log: {exc}") from exc
        return removed


def _delete_seqs(conn: sqlite3.Connection, seqs: Sequence[int]) -> int:
    """Delete by explicit key, in chunks.

    The rows to delete are selected first and deleted second rather than being expressed as
    one ``DELETE ... WHERE EXISTS`` over the same table. A self-referencing delete has to
    reason about whether the subquery sees rows the statement has already removed; naming
    the keys removes the question.
    """
    removed = 0
    for start in range(0, len(seqs), 400):
        chunk = seqs[start : start + 400]
        placeholders = ",".join("?" * len(chunk))
        cursor = conn.execute(f"DELETE FROM events WHERE seq IN ({placeholders})", chunk)
        removed += max(cursor.rowcount, 0)
    return removed


def _stream(cursor: sqlite3.Cursor) -> Iterator[Event]:
    try:
        for row in cursor:
            yield _row_to_event(row)
    except sqlite3.Error as exc:
        raise StoreUnavailable(f"cannot read the event log: {exc}") from exc
    finally:
        with contextlib.suppress(sqlite3.Error):
            cursor.close()


def _row_to_event(row: sqlite3.Row) -> Event:
    payload = json.loads(str(row["payload"]))
    at = parse_datetime(str(row["at"])) or _utc_now()
    return Event(
        kind=EventKind(str(row["kind"])),
        at=at,
        agent_key=str(row["agent_key"]),
        repo_root=str(row["repo_root"]),
        payload=payload if isinstance(payload, dict) else {},
        idempotency_key=str(row["idempotency_key"]),
        seq=int(row["seq"]),
        schema=str(row["schema_version"]),
    )


def _denormalise(event: Event) -> tuple[str | None, str | None, str | None]:
    """Lift the queryable fields out of the payload into columns.

    Only these three, and only for the kinds that have them. Everything else stays in the
    JSON blob: the store must never hold file contents, and every column added here is one
    more place the payload contract can be violated silently.

    ``resource_root`` comes from the resource, not from ``Event.repo_root``, and the
    difference is load-bearing. A repository and a worktree of it share every repo-relative
    path, so ``src/auth.ts`` names two different files in two different trees. Scoping a
    dependency by the event's root would let a read in one tree answer a question about the
    other -- and, worse, let compaction treat the two as the same read and destroy one.
    """
    payload = event.payload
    resource = payload.get("resource") if isinstance(payload, dict) else None
    path = resource.get("path") if isinstance(resource, dict) else None
    resource_path = path if isinstance(path, str) else None
    root = resource.get("repo_root") if isinstance(resource, dict) else None
    resource_root = root if isinstance(root, str) else None
    revision_value: str | None = None
    if event.kind in (EventKind.OBSERVE, EventKind.REFRESH):
        revision = payload.get("revision") if isinstance(payload, dict) else None
        value = revision.get("value") if isinstance(revision, dict) else None
        revision_value = value if isinstance(value, str) else None
    return resource_root, resource_path, revision_value
