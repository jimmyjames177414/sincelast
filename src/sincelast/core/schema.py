"""On-disk shape of the event log, and how a connection to it is opened.

One table. The log *is* the state; everything else in this layer is a projection of it,
which is why there is no second table to fall out of step with the first. A handful of
columns are denormalised out of the JSON payload (``resource_path``, ``revision``,
``at_epoch``) purely so the two hot queries -- live dependencies for an agent, and
compaction -- are index lookups rather than a full scan and a JSON parse per row.

Three choices here are load-bearing and none of them are taste:

**WAL.** Hook processes append concurrently and the CLI reads while they do. WAL lets a
reader take a consistent snapshot without blocking the writer, which matters because the
reader is on the agent's critical path and the thesis budgets 2 s for the whole check.

**``AUTOINCREMENT``.** A bare ``INTEGER PRIMARY KEY`` reuses the largest deleted rowid.
``compact()`` deletes rows, so without ``AUTOINCREMENT`` a compacted store could hand out a
``seq`` it has already used and ``read_since`` would silently skip events. The cost is one
extra row in ``sqlite_sequence``; the alternative is a correctness bug that only appears
after the store has been in use long enough to compact.

**``synchronous=NORMAL``.** The crash this store must survive is a killed *process* -- a
closed terminal, a cancelled hook -- not a power cut. NORMAL is atomic against that, and
FULL would pay an fsync per commit on the agent's critical path for a failure mode that
loses at most the last few observations.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from pathlib import Path

from ..errors import StoreUnavailable

SCHEMA_VERSION = 3
"""3 added ``counters``, which backs the fencing-token allocator.

2 split ``resource_root`` out of the event's own ``repo_root``.

They are not the same thing and a worktree is where they part company: a repository and a
worktree of it share every repo-relative path, so an event scoped to one tree can carry a
resource belonging to another. Keying a dependency on the event's root silently mixed the
two -- see ``store.observations``."""

DB_FILENAME = "events.db"

BUSY_TIMEOUT_MS = 10_000
"""How long a writer waits for the write lock before giving up.

Generous on purpose. The contended case is several hook processes appending at once, each
holding the lock for the microseconds an insert takes, so a wait this long means something
is genuinely wrong rather than merely busy -- and a hook that fails is worse than a hook
that waits, as long as it stays well inside the check's own timeout budget.
"""

DIR_MODE = 0o700
FILE_MODE = 0o600
"""The store records repository paths, branch names and -- when enabled -- the user's own
prompt text. It is readable by its owner and nobody else."""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind             TEXT    NOT NULL,
    at               TEXT    NOT NULL,
    at_epoch         REAL    NOT NULL,
    agent_key        TEXT    NOT NULL,
    repo_root        TEXT    NOT NULL,
    idempotency_key  TEXT    NOT NULL UNIQUE,
    schema_version   TEXT    NOT NULL,
    payload          TEXT    NOT NULL,
    resource_root    TEXT,
    resource_path    TEXT,
    revision         TEXT
);

CREATE INDEX IF NOT EXISTS ix_events_repo_seq
    ON events (repo_root, seq);

CREATE INDEX IF NOT EXISTS ix_events_observe
    ON events (kind, agent_key, resource_root, resource_path, revision, at_epoch, seq);

CREATE INDEX IF NOT EXISTS ix_events_kind_repo_at
    ON events (kind, repo_root, at_epoch);

CREATE INDEX IF NOT EXISTS ix_events_at_epoch
    ON events (at_epoch);

CREATE TABLE IF NOT EXISTS counters (
    scope TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

EVENT_COLUMNS = "seq, kind, at, agent_key, repo_root, idempotency_key, schema_version, payload"


def prepare_state_dir(state_dir: Path) -> Path:
    """Create the state directory 0700 and return the path of the database inside it.

    ``mkdir(mode=...)`` is masked by the umask and does nothing at all when the directory
    already exists, so the mode is set explicitly afterwards. On filesystems that do not
    carry POSIX modes -- Windows, a Windows drive mounted under WSL -- the ``chmod`` is a
    no-op and is allowed to be one; refusing to run there would be worse than the weaker
    permission it cannot enforce.
    """
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StoreUnavailable(f"cannot create state directory {state_dir}: {exc}") from exc
    _chmod(state_dir, DIR_MODE)
    return state_dir / DB_FILENAME


def _chmod(path: Path, mode: int) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def harden(db_path: Path) -> None:
    """Restrict the database and its sidecars. Best effort, for the reason above."""
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            _chmod(candidate, FILE_MODE)


def connect(db_path: Path, *, busy_timeout_ms: int = BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """Open a connection configured for concurrent multi-process use.

    ``isolation_level=None`` turns off the driver's implicit transaction handling so this
    layer can issue ``BEGIN IMMEDIATE`` itself. That matters: the driver's default takes a
    deferred lock that upgrades on first write, and an upgrade cannot wait on
    ``busy_timeout`` without risking a deadlock between two writers that both hold read
    locks. Taking the write lock up front makes contention a wait instead of an error.
    """
    try:
        conn = sqlite3.connect(str(db_path), timeout=busy_timeout_ms / 1000.0, isolation_level=None)
    except sqlite3.Error as exc:
        raise StoreUnavailable(f"cannot open event store at {db_path}: {exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        _enable_wal(conn)
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.Error as exc:
        conn.close()
        raise StoreUnavailable(f"event store at {db_path} is not usable: {exc}") from exc
    return conn


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL, but only when it is not already on.

    Setting the journal mode needs a brief exclusive lock, and several processes opening the
    store at the same instant would contend for it pointlessly. Reading the mode first turns
    the common case -- an existing store, already WAL, opened by the fifth hook this second
    -- into a lock-free read.
    """
    current = conn.execute("PRAGMA journal_mode").fetchone()
    if current is not None and str(current[0]).lower() == "wal":
        return
    conn.execute("PRAGMA journal_mode = WAL")


def apply_schema(conn: sqlite3.Connection) -> None:
    """Create the tables if they are missing. Safe to run concurrently from any number of
    processes: every statement is ``IF NOT EXISTS`` and the whole thing is one transaction."""
    try:
        conn.execute("BEGIN IMMEDIATE")
        for statement in _statements(SCHEMA_SQL):
            conn.execute(statement)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT (key) DO NOTHING",
            (str(SCHEMA_VERSION),),
        )
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise StoreUnavailable(f"cannot initialise event store: {exc}") from exc


def _statements(script: str) -> list[str]:
    """Split the DDL into single statements.

    ``executescript`` is not used because it commits any open transaction before it runs,
    which would silently end the ``BEGIN IMMEDIATE`` above and leave concurrent creators
    racing each other statement by statement.
    """
    return [chunk.strip() for chunk in script.split(";") if chunk.strip()]


def schema_version(conn: sqlite3.Connection) -> int | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.Error as exc:
        raise StoreUnavailable(f"cannot read schema version: {exc}") from exc
    return int(row[0]) if row is not None else None
