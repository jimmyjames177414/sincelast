"""Separate processes, appending at once, to the same log.

Threads would not reproduce any of this. The failure mode is cross-process: two operating
system processes contending for SQLite's write lock, each with its own connection, its own
file descriptors and its own view of the WAL. A threaded test shares one connection and one
GIL and proves nothing about the case that actually happens -- several Claude hook processes
firing within the same millisecond.

Every child here is a real ``multiprocessing.Process``. Children signal failure through
their exit code and hand observations back through files, because a shared queue would be
one more piece of coordination to get wrong inside a test about coordination.
"""

from __future__ import annotations

import multiprocessing
import os
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from conftest import REPO, T0, make_agent, make_event, make_observation
from sincelast.config import Config
from sincelast.core.store import SqliteEventStore
from sincelast.events import Event, EventKind
from sincelast.model import Resource

WORKERS = 6
PER_WORKER = 25

CTX = multiprocessing.get_context(
    "fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn"
)


def _store(state_dir: str) -> SqliteEventStore:
    return SqliteEventStore(Config(state_dir=Path(state_dir)), clock=lambda: T0)


# ------------------------------------------------------------------ child processes


def append_worker(state_dir: str, prefix: str, count: int) -> None:
    """Append ``count`` uniquely-keyed events and exit 0, or exit non-zero on any failure."""
    code = 0
    try:
        store = _store(state_dir)
        for index in range(count):
            store.append([make_event(idempotency_key=f"{prefix}-{index}")])
        store.close()
    except BaseException:
        code = 1
    os._exit(code)


def duplicate_worker(state_dir: str, report_path: str) -> None:
    """Append the *same* event every other worker is appending, and report the seq it got."""
    code = 0
    try:
        store = _store(state_dir)
        (shared,) = store.append([make_event(idempotency_key="shared", payload={"n": 1})])
        store.append([make_event(idempotency_key=f"unique-{os.getpid()}")])
        Path(report_path).write_text(str(shared.seq))
        store.close()
    except BaseException:
        code = 1
    os._exit(code)


def repeat_read_worker(state_dir: str, session_id: str, count: int) -> None:
    """Append the same read over and over -- the hot path compaction exists to control."""
    code = 0
    try:
        agent = make_agent(session_id)
        store = _store(state_dir)
        for index in range(count):
            observation = make_observation(
                agent,
                Resource(repo_root=REPO, path="src/auth.ts"),
                at=T0 + timedelta(seconds=index),
            )
            store.append(
                [
                    Event(
                        kind=EventKind.OBSERVE,
                        at=T0 + timedelta(seconds=index),
                        agent_key=agent.key,
                        repo_root=REPO,
                        payload=observation.to_json(),
                        idempotency_key=f"{session_id}-{index}",
                    )
                ]
            )
            time.sleep(0.002)
        store.close()
    except BaseException:
        code = 1
    os._exit(code)


def token_worker(state_dir: str, report_path: str, barrier: Any, scope: str) -> None:
    """Allocate one fencing token, with every process held at the same instant.

    The barrier is what makes this a test rather than a coin toss. A read-modify-write
    allocator is racy only in the window between reading the highest token and writing the
    next one, and that window is narrow enough that eight processes racing normally will
    usually not hit it -- which is precisely what makes it dangerous. Holding them all at the
    window opens it as wide as it can go.
    """
    code = 0
    try:
        store = _store(state_dir)
        barrier.wait(30)
        Path(report_path).write_text(str(store.next_token(scope)))
        store.close()
    except BaseException:
        code = 1
    os._exit(code)


def _run_many(specs: list[tuple[object, tuple[object, ...]]]) -> list[int]:
    processes = [CTX.Process(target=target, args=args) for target, args in specs]
    for process in processes:
        process.start()
    for process in processes:
        process.join(60)
    return [process.exitcode if process.exitcode is not None else -1 for process in processes]


# ------------------------------------------------------------------ tests


def test_seq_is_unique_and_monotonic_under_concurrent_multiprocess_append(tmp_path: Path) -> None:
    """The whole reason ``seq`` is not the caller's to assign."""
    state = str(tmp_path / "state")
    _store(state).close()
    exits = _run_many(
        [(append_worker, (state, f"w{index}", PER_WORKER)) for index in range(WORKERS)]
    )
    assert exits == [0] * WORKERS

    store = _store(state)
    events = list(store.read_since(0))
    seqs = [event.seq for event in events]
    assert len(events) == WORKERS * PER_WORKER
    assert seqs == sorted(seqs), "read_since must yield seq in order"
    assert len(set(seqs)) == len(seqs), "no seq may be handed out twice"
    assert seqs == list(range(1, WORKERS * PER_WORKER + 1)), "and none may be skipped"
    assert {event.idempotency_key for event in events} == {
        f"w{worker}-{index}" for worker in range(WORKERS) for index in range(PER_WORKER)
    }
    store.close()


def test_duplicate_idempotency_key_across_processes_stores_once(tmp_path: Path) -> None:
    """A retried hook and a hook delivered twice are the same event, whoever delivered it."""
    state = str(tmp_path / "state")
    _store(state).close()
    reports = [str(tmp_path / f"report-{index}") for index in range(8)]
    exits = _run_many([(duplicate_worker, (state, report)) for report in reports])
    assert exits == [0] * 8

    store = _store(state)
    events = list(store.read_since(0))
    shared = [event for event in events if event.idempotency_key == "shared"]
    assert len(shared) == 1, "eight processes, one row"
    assert len(events) == 9, "and every process still wrote its own unique event"

    observed = {Path(report).read_text() for report in reports}
    assert observed == {str(shared[0].seq)}, "every caller is told the same stored seq"
    store.close()


def test_compaction_is_safe_while_other_processes_append(tmp_path: Path) -> None:
    """Compaction takes the write lock the appenders want. Contention must be a wait."""
    state = str(tmp_path / "state")
    _store(state).close()
    specs: list[tuple[object, tuple[object, ...]]] = [
        (repeat_read_worker, (state, f"sess-{index}", 40)) for index in range(3)
    ]
    processes = [CTX.Process(target=target, args=args) for target, args in specs]
    for process in processes:
        process.start()

    compactor = _store(state)
    passes = 0
    while any(process.is_alive() for process in processes):
        compactor.compact(keep_s=10**6)
        passes += 1
        time.sleep(0.01)
    for process in processes:
        process.join(60)
    assert [process.exitcode for process in processes] == [0, 0, 0]
    assert passes > 1, "the compactor must have run while the writers were live"

    compactor.compact(keep_s=10**6)
    events = list(compactor.read_since(0))
    assert len(events) == 3, "one surviving read per agent for that resource and revision"
    assert {event.agent_key for event in events} == {
        make_agent(f"sess-{index}").key for index in range(3)
    }
    seqs = [event.seq for event in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == 3
    compactor.close()


def test_a_reader_streams_while_a_writer_appends(tmp_path: Path) -> None:
    """WAL earns its place here: the CLI reads on the agent's critical path, and a read that
    blocked behind a hook's write would spend the check's whole 2 s budget waiting."""
    state = str(tmp_path / "state")
    seed = _store(state)
    seed.append([make_event(idempotency_key=f"seed-{index}") for index in range(20)])
    seed.close()

    reader = _store(state)
    stream = iter(reader.read_since(0))
    first = next(stream)

    writer = CTX.Process(target=append_worker, args=(state, "concurrent", 30))
    writer.start()
    drained = [first, *stream]
    writer.join(60)

    assert writer.exitcode == 0
    seqs = [event.seq for event in drained]
    assert seqs[:20] == list(range(1, 21))
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert len(list(reader.read_since(0))) == 50, "the writer's events are visible afterwards"
    reader.close()


def test_concurrent_processes_never_receive_the_same_fencing_token(tmp_path: Path) -> None:
    """A token two holders can carry is not a fencing token.

    Its entire purpose is that a holder resuming after expiry is rejected by comparing
    tokens. Duplicate one and the comparison proves nothing, which is worse than an absent
    feature because the field is there and looks like it works.
    """
    state = str(tmp_path / "state")
    _store(state).close()
    workers = 8
    barrier = CTX.Barrier(workers)
    reports = [str(tmp_path / f"token-{index}") for index in range(workers)]
    processes = [
        CTX.Process(target=token_worker, args=(state, report, barrier, "db-migration"))
        for report in reports
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(60)
    assert [process.exitcode for process in processes] == [0] * workers

    tokens = sorted(int(Path(report).read_text()) for report in reports)
    assert tokens == list(range(1, workers + 1)), "distinct, contiguous, and none reissued"


def test_token_scopes_are_independent_under_concurrency(tmp_path: Path) -> None:
    """A token means something to the resource it guards, so the counters do not interfere."""
    state = str(tmp_path / "state")
    _store(state).close()
    barrier = CTX.Barrier(6)
    specs: list[tuple[object, tuple[object, ...]]] = []
    reports: dict[str, list[str]] = {"db-migration": [], "deploy:prod": []}
    for index in range(6):
        scope = "db-migration" if index % 2 == 0 else "deploy:prod"
        report = str(tmp_path / f"scoped-{index}")
        reports[scope].append(report)
        specs.append((token_worker, (state, report, barrier, scope)))
    processes = [CTX.Process(target=target, args=args) for target, args in specs]
    for process in processes:
        process.start()
    for process in processes:
        process.join(60)
    assert [process.exitcode for process in processes] == [0] * 6

    for scope, paths in reports.items():
        got = sorted(int(Path(path).read_text()) for path in paths)
        assert got == [1, 2, 3], f"{scope} allocated independently, got {got}"
