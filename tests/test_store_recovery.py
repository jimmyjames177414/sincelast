"""What happens when the store, or the process writing to it, does not survive.

The crash this must withstand is a killed process -- a closed terminal, a cancelled hook, a
session the user gave up on -- not a power cut, and the child below is killed exactly where
``append`` is most vulnerable: inside the transaction, between two inserts, with rows in the
WAL and no commit record.

The other half of the file is the contract that keeps a broken store from becoming a broken
agent. Every failure surfaces as ``StoreUnavailable``, which callers on the hook path turn
into a ``degraded`` reason. A hook that raises can interfere with the agent it exists to
protect, so a store that cannot be read must be a downgraded answer and never an exception
nobody caught.
"""

from __future__ import annotations

import io
import json
import multiprocessing
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from conftest import T0, make_agent, make_event, requires_git
from sincelast.config import Config
from sincelast.core import open_store
from sincelast.core.store import SqliteEventStore
from sincelast.errors import ContractError, StoreUnavailable

CTX = multiprocessing.get_context(
    "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"
)


def _store(state_dir: str) -> SqliteEventStore:
    return SqliteEventStore(Config(state_dir=Path(state_dir)), clock=lambda: T0)


def crash_mid_append_worker(state_dir: str) -> None:
    """Die inside ``append``, between the first and second insert of one batch.

    A trace callback fires as each statement reaches SQLite, so killing the process on the
    second ``INSERT`` puts the crash in the real code path rather than in a hand-rolled
    imitation of it: one row written, transaction open, nothing committed.
    """
    store = _store(state_dir)
    inserts = 0

    def trace(statement: str) -> None:
        nonlocal inserts
        if statement.lstrip().upper().startswith("INSERT INTO EVENTS"):
            inserts += 1
            if inserts == 2:
                os._exit(9)

    store._connection().set_trace_callback(trace)
    store.append([make_event(idempotency_key=f"partial-{index}") for index in range(4)])
    os._exit(0)


def test_a_process_killed_mid_append_leaves_no_partial_batch(tmp_path: Path) -> None:
    state = str(tmp_path / "state")
    _store(state).close()

    process = CTX.Process(target=crash_mid_append_worker, args=(state,))
    process.start()
    process.join(60)
    assert process.exitcode == 9, "the child must have died inside the transaction"

    store = _store(state)
    assert list(store.read_since(0)) == [], "a batch is all of it or none of it"
    store.close()


def test_the_store_is_usable_after_a_writer_crashed_inside_it(tmp_path: Path) -> None:
    state = str(tmp_path / "state")
    _store(state).close()
    process = CTX.Process(target=crash_mid_append_worker, args=(state,))
    process.start()
    process.join(60)

    store = _store(state)
    (recovered,) = store.append([make_event(idempotency_key="after-the-crash")])
    assert recovered.seq == 1, "the rolled-back inserts consumed no sequence numbers"
    assert [event.idempotency_key for event in store.read_since(0)] == ["after-the-crash"]
    store.close()


def test_a_batch_containing_an_unserialisable_payload_writes_none_of_it(tmp_path: Path) -> None:
    """No monkeypatching: the second event simply carries a payload that is not JSON.

    The batch is encoded in full before the transaction opens, so a bad event is rejected
    without a write ever being attempted. Same guarantee as the crash above -- all of the
    batch or none of it -- reached earlier and more cheaply.
    """
    store = _store(str(tmp_path / "state"))
    store.append([make_event(idempotency_key="before")])
    with pytest.raises(ContractError):
        store.append(
            [
                make_event(idempotency_key="one"),
                make_event(idempotency_key="two", payload={"bad": object()}),
                make_event(idempotency_key="three"),
            ]
        )
    assert [event.idempotency_key for event in store.read_since(0)] == ["before"]
    store.close()


def test_a_corrupt_database_file_raises_store_unavailable(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "events.db").write_bytes(b"this is not a database, it is a ransom note" * 40)
    with pytest.raises(StoreUnavailable):
        open_store(Config(state_dir=state))


def test_a_truncated_database_raises_store_unavailable(tmp_path: Path) -> None:
    """Half a header is a different corruption from none, and must fail the same way."""
    state = tmp_path / "state"
    store = _store(str(state))
    store.append([make_event(idempotency_key="k")])
    store.close()
    database = state / "events.db"
    database.write_bytes(database.read_bytes()[:40])
    with pytest.raises(StoreUnavailable):
        opened = open_store(Config(state_dir=state))
        list(opened.read_since(0))


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_a_state_directory_that_cannot_be_written_raises_store_unavailable(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "readonly"
    parent.mkdir(mode=0o500)
    try:
        with pytest.raises(StoreUnavailable):
            open_store(Config(state_dir=parent / "state"))
    finally:
        parent.chmod(0o700)


def test_using_a_closed_store_raises_store_unavailable(tmp_path: Path) -> None:
    store = _store(str(tmp_path / "state"))
    store.close()
    with pytest.raises(StoreUnavailable):
        store.append([make_event(idempotency_key="k")])
    with pytest.raises(StoreUnavailable):
        list(store.read_since(0))


def test_close_is_idempotent(tmp_path: Path) -> None:
    store = _store(str(tmp_path / "state"))
    store.close()
    store.close()


def test_store_unavailable_is_catchable_without_knowing_sqlite(tmp_path: Path) -> None:
    """The point of the wrapper: a hook catches one project error, not a driver's taxonomy."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "events.db").write_bytes(b"corrupt")
    degraded: list[str] = []
    try:
        open_store(Config(state_dir=state))
    except StoreUnavailable as exc:
        degraded.append(f"event store unreadable: {exc}")
    assert degraded, "a hook must be able to degrade rather than die"


# ------------------------------------------------------- the same contract, one layer over

# The store is not the only thing that can fail to see. The git layer raises `GitUnavailable`
# rather than returning an empty change list, for exactly the reason this file wraps every
# `sqlite3.Error`: "nothing changed" and "we could not look" must never be the same value.
# The test below lives here because it asserts that contract end to end -- a real repository,
# a real budget exhaustion, no mock -- rather than because the store is what fails in it.


@requires_git
def test_a_git_failure_degrades_the_check_instead_of_emptying_it(
    tmp_path: Path, git_repo: Path
) -> None:
    """A check that could not look must not come back saying it looked and found nothing.

    ``timeout_s = 0`` exhausts the git layer's budget before its first command, which is how
    an unreadable repository presents on a real machine. The failure must arrive as a
    ``degraded`` reason on the check, never as an empty ``invalidations`` list and never as
    an exception out of the command.
    """
    from sincelast import gitscan
    from sincelast.cli.main import COMMANDS, build_parser
    from sincelast.events import EventKind
    from sincelast.identity import content_revision
    from sincelast.model import Observation, Resource, Revision

    root = gitscan.repo_root_for(str(git_repo)) or str(git_repo)
    with pytest.raises(gitscan.GitUnavailable):
        gitscan.changes_since(Config(state_dir=tmp_path / "s", timeout_s=0.0), root, {})

    config = Config(state_dir=tmp_path / "state", timeout_s=0.0)
    agent = make_agent()
    observation = Observation(
        agent=agent,
        resource=Resource(repo_root=root, path="src/auth.ts"),
        revision=Revision(value=content_revision(b"v1")),
        at=datetime.now(timezone.utc),
    )
    store = open_store(config)
    store.append(
        [
            make_event(
                EventKind.OBSERVE,
                at=observation.at,
                agent_key=agent.key,
                repo_root=root,
                payload=observation.to_json(),
                idempotency_key="seed",
            )
        ]
    )
    store.close()

    args = build_parser().parse_args(["check", "--repo", root, "--json"])
    out, err = io.StringIO(), io.StringIO()
    code = COMMANDS["check"](config, args, out, err)

    check = json.loads(out.getvalue())
    assert check["degraded"], "a check that could not see must say so"
    assert check["invalidations"] == []
    assert check["coherent"] is True, (
        "the honest empty answer still reads as coherent -- nothing was invalidated, because "
        "nothing could be tested -- so `degraded` and the exit code carry the whole warning"
    )
    from sincelast.cli.main import EXIT_OK, EXIT_UNVERIFIED

    assert code != EXIT_OK, "a check that could not see must not exit 0"
    assert code == EXIT_UNVERIFIED
