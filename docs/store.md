# The event store

`sincelast`'s durable, ordered, append-only event log, and the two projections built on it.
Owned by `src/sincelast/core/`.

This is the piece `rollcall` deliberately does not have. `rollcall` is a stateless
point-in-time collector: it has a `Snapshot` with a `created_at` and no history, no
persistence, and an `ActivityEvent` type that no collector ever emits. Coherence is a
temporal question -- *what did this agent observe, and when, and has it changed since* -- and
that question cannot be answered from a point-in-time value. It is why the two projects
share a vocabulary and not a runtime.

## Shape

| Module | Holds |
|---|---|
| `schema.py` | The single table, the indexes, and how a connection is opened |
| `store.py` | `SqliteEventStore`: append, read, the two derived queries, compaction |
| `state.py` | Payload codecs and `project_state` -- a pure fold of the log into current state |
| `liveness.py` | Whether the process that made a claim is still running |
| `__init__.py` | The `EventStore` seam and `open_store` |

```python
from sincelast.config import Config
from sincelast.core import open_store

store = open_store(Config())
stored = store.append([event])  # seq assigned here, never by you
deps = store.observations(agent.key, repo_root=root, since_s=cfg.dependency_ttl_s)
intents = store.write_intents(repo_root=root)
```

## No daemon

Hook processes open the store and write to it directly; the CLI opens it and reads. There is
no server in between, in v0.1 or in the plan.

A daemon is one more thing that can be silently dead, and this project's founding
observation is that a coherence tool which is silently not running is worse than none --
the user believes they are covered. SQLite with WAL already provides the multi-process
ordering a daemon would have been introduced to provide, so the daemon would buy nothing and
add a failure mode.

## Storage location and permissions

`config.state_dir`, which is `$SINCELAST_HOME`, else `$XDG_STATE_HOME/sincelast`, else
`$LOCALAPPDATA/sincelast`, else `~/.local/state/sincelast`. The database is `events.db`
inside it, with the usual `-wal` and `-shm` sidecars.

The directory is created `0700` and the files `0600`. The store records repository paths,
branch names, resource paths and -- when `capture_task_text` is on -- the user's own prompt
text. On a filesystem with no POSIX modes (Windows, a Windows drive mounted under WSL) the
`chmod` is a no-op and is allowed to be one.

**It never stores file contents.** Revisions are hashes: a git blob oid for tracked content,
`sha256:...` for a dirty working tree. There is no column it could go in.

## Concurrency

The contended case is several Claude hook processes appending within the same millisecond,
each a separate operating system process with its own connection.

| Mechanism | Why |
|---|---|
| WAL journal mode | A reader takes a consistent snapshot without blocking the writer. The CLI reads on the agent's critical path, where the whole check has a 2 s budget. |
| `BEGIN IMMEDIATE` | Takes the write lock up front. A deferred transaction upgrades on first write, and two writers holding read locks cannot both upgrade -- one gets `SQLITE_BUSY` immediately, and `busy_timeout` does not apply to that case. |
| `busy_timeout` 10 s | Turns contention into a wait. Generous, because each append holds the lock for microseconds; a wait this long means something is genuinely wrong. |
| `synchronous = NORMAL` | The crash to survive is a killed process, not a power cut. FULL would buy an fsync per commit on the agent's critical path for a failure mode this tool does not have. |
| `AUTOINCREMENT` | A bare `INTEGER PRIMARY KEY` reuses the largest deleted rowid, and `compact()` deletes rows -- so without it a compacted store could reissue a `seq` and `read_since` would silently skip an event. |
| One transaction per append batch | All of a batch lands or none of it does. |

Each of these is covered by a test that fails when the mechanism is removed. Deferred
transactions produce `database is locked` under `test_compaction_is_safe_while_other_processes_append`;
a zero `busy_timeout` loses events under the monotonic-seq test; removing `AUTOINCREMENT`
reissues `seq` 1 after compaction; committing per insert leaves a partial batch behind a
killed writer.

## Ordering and idempotency

**`seq` is assigned by the store and nowhere else.** Several hook processes append at the
same instant and only the store sees all of them. A caller-supplied `seq` is overwritten
rather than rejected -- raising inside a hook over a field the caller had no way to choose
correctly would be worse than ignoring it.

**Ordering is by `seq`, never by `at`.** Hooks fire from separate processes and their
timestamps arrive out of order.

`read_since` returns a lazy generator over a live cursor, so the log is never loaded whole.
One consequence is worth knowing: an append made *while* a stream is being consumed appears
in that stream, because the cursor and the write share a connection. A consumer that appends
inside a `read_since` loop will be handed its own event and go round again. Collect first,
then append.

**`idempotency_key` is unique, and it is the caller's responsibility.** A key already in the
log returns the stored event unchanged and does not duplicate. Retries and duplicate
deliveries are normal here: Claude supplies `tool_use_id`, hooks are re-run, and the same
payload arrives twice as a matter of course.

> **The key must be unique per *event*, not per *tool call*.** One `Edit` produces a
> `PreToolUse` write intent and a `PostToolUse` change, and both carry the same
> `tool_use_id`. A producer that uses it bare for both will find the second collapsed into
> the first and silently lost. Namespace it by kind.

**Kind is the floor, not the whole rule.** Any two events that can both legitimately exist
for one tool call need distinct keys, and kind is only the most obvious axis. The one found
in practice is *completeness*: a read captured without a revision and the same read captured
with one are two events describing one `tool_use_id`, so they key as `observe:toolu_x:norev`
and `observe:toolu_x`.

**The symptom is never "a duplicate".** This rule has been broken three times during the
build, on three different axes, and not once did the failure look like a collision:

| Colliding on | What it looked like |
|---|---|
| intent vs change (one `Edit`) | the second event was simply never there |
| complete vs incomplete observation | `append` returned **success carrying the wrong version** |
| one fencing token across eight holders | the log agreed with the wrong answer, having stored one acquisition out of eight |

A repo-relative path is a fourth axis: it is unique within one tree and not across a
repository's worktrees, so a key built from a path alone collides between them. `Resource.key`
includes `repo_root` for that reason and so must anything else naming a resource.

The practical test is not "is this key unique" -- it will look unique in every fixture that
does not happen to express the collision. It is: **what else can exist for this same
`tool_use_id`, and could it arrive first?**

That case is sharper than a plain loss, because **a duplicate key returns the first row
stored, not the last.** The incomplete capture arrives first, so under a shared key the
complete one is swallowed *and* `append` hands the caller a success carrying the incomplete
event. Ordering makes the wrong one win. Before reusing a key, ask whether the other event
could ever arrive first.

Within a *single* batch the same rule applies by **position**, not by `at`: inserts run in
batch order, so the collision is decided before the timestamps are ever compared. Every
caller still gets an answer -- `append` returns one event per input -- but two of them are
the same stored row. That is harmless when the duplicate describes the same read twice (a
search listing one file twice) and silently lossy when it does not.

**The kind goes in front:** `observe:toolu_x`, `write_intent:toolu_x`, `change:toolu_x`.
This layer never parses the key -- it is stored, compared for uniqueness and handed back
verbatim -- so the position carries no meaning to the store. The convention exists so that a
human reading `sincelast events` can sort and scan them, and prefix is what the CLI already
emits for the keys it synthesises itself (`decision:<digest>`, `lease:<sub>:<root>:...`).
One shape across every producer beats two.

**Unknown keys in a payload are ignored, permanently.** Every decoder reads the fields it
needs by name and ignores the rest, so a producer may carry whatever diagnostic context it
finds useful -- `tool_name`, `absolute_path`, a truncation flag -- alongside the entity keys.
This will not be tightened into strict-key validation: a store that rejected a payload for
carrying an extra field would fail a hook over something harmless, and there is a test that
fails if this stops being true.

## Payload contract

An event's payload is the `to_json()` of the model entity it carries.

| Event kind | Payload |
|---|---|
| `observe`, `refresh` | `Observation.to_json()`, or the same with `revision: null` for a read that could not be revisioned |
| `write_intent` | `WriteIntent.to_json()` |
| `decision` | `Decision.to_json()` |
| `lease_acquire`, `lease_release` | `Lease.to_json()` |
| `session_start`, `session_end` | `{"agent": AgentIdentity.to_json()}` |
| `change`, `task`, `note` | free, but a `resource` shaped like `Resource.to_json()` is indexed if present |

Free-form is stable for those three. Nothing in this layer decodes a `change` payload into a
`Change`: the store indexes `payload["resource"]["path"]` if it is there and treats the rest
as opaque, and `project_state` does not fold change events at all. `Change`'s "both `None` is
not a Change" is a docstring convention with no `__post_init__` behind it, so a hook-side
change event carrying `before=None, after=None` as pure attribution metadata passes through
this layer untouched. It would only matter to a future consumer that decoded one.

Every decoder returns `None` on a payload it cannot read rather than raising. A malformed
payload is a producer bug, but it reaches this code inside a hook process, and a hook that
dies can interfere with the agent it is meant to protect. The event stays in the log where it
can be inspected; it simply does not become a dependency. `project_state` reports the count
as `undecodable`, because silence and "nothing was wrong" must not look alike.

Naive timestamps are read as UTC rather than raising. Mixing naive and aware datetimes
raises `TypeError` on comparison, and the comparison in question is `WriteIntent.is_live(now)`
running inside a hook.

## Derived queries

### `observations(agent_key, *, repo_root, since_s)`

The agent's live read dependencies, as `status` lists them. `check`, `diff` and the hook ask
`state.project_knowledge` instead, which also follows the agent's own writes. `since_s` is the dependency TTL -- pass
`config.dependency_ttl_s`. An observation from four hours ago is history, not something the
agent is still reasoning from.

**`repo_root` here means the tree the *resource* is in, not the one the event names.** They
are usually the same and a worktree is where they part company: a worktree shares every
repo-relative path with the repository it was cut from, so `src/auth.ts` names two different
files. The store keeps them apart with a `resource_root` column denormalised from
`payload["resource"]["repo_root"]`, and both compaction rules group on it too. Grouping on
the event's root instead did two things, and the second is worse than the first: a read in
one tree answered a question about the other, and compaction treated the two as one read and
destroyed the older -- so an unrelated read in a worktree could delete a live dependency in
the primary tree.

A resource key alone is not unique across a repository's worktrees. `Resource.key` includes
`repo_root` for that reason, and so must anything else that identifies a resource --
including a producer's idempotency keys.

**Repeat reads of the same resource at the same revision collapse to the most recent.** This
is the main control on volume: reads outnumber every other event by orders of magnitude and
an agent re-reads one unchanged file many times in a turn.

**Two reads of one resource at two *different* revisions stay as two observations.** That is
deliberate and it matters to the consumer: the later one is a Refresh and closes an
invalidation the earlier one would raise. A consumer asking *is this agent's understanding
current* must take the latest observation per resource; this layer will not have made that
choice for it, because collapsing to latest-per-resource is lossy and cannot be undone.

A `refresh` event counts as a read and supersedes an earlier `observe` of the same revision.

### `write_intents(*, repo_root, live_only=True)`

One intent per agent per resource, the most recent -- an agent that declares twice on one
file has one intention, and returning both would let a collision detector report an agent as
colliding with itself.

With `live_only`, an intent is dropped when its TTL has passed **or** when its owning process
is *provably* gone. That is scenario S5: an agent declares a write intent, its terminal is
closed, and without a liveness check the claim blocks a live agent for the rest of the TTL.
Provably is the operative word -- an intent whose liveness cannot be determined is kept, and
the TTL remains its bound. An intent also ends when the hook has seen that agent's own write
land.

### `next_token(scope)`

Allocates a fencing token: strictly increasing within `scope`, never reused. **Here for the
same reason `seq` is** -- several processes contend and only the store can order them.

A caller that reads the highest existing token and writes `max + 1` has a read-modify-write
race, and the consequence is not a weaker lease but a lease with no protection at all. A
fencing token exists so that a holder resuming after expiry can be rejected by comparing
tokens; duplicate one and the comparison proves nothing. That is worse than an absent
feature, because the field is there and looks like it works.

Measured, with eight processes held at the window between the read and the write: **all eight
were told they held the lease with token 1**, and seven of the eight acquisitions never
reached the log at all, because the token is part of the idempotency key and a shared token
means a shared key.

The counter lives in its own `counters` table rather than being derived from the log. A
derived counter would be reset by `compact()` and start reissuing tokens it had already
handed out -- the same defect as duplicating one, arriving later.

### `decisions(*, repo_root, active_only=True)` and `leases(*, repo_root, held_only=True)`

The two ledgers, decoded here so there is exactly one decoder for each payload. A second one
in a caller would drift, and a ledger that disagrees with itself about which constraints are
in force is worse than one nobody consults.

`decisions` takes the latest event per decision id. A decision naming its successor is not
active even if its own status still says so.

`leases` takes the latest acquire or release per resource. Note what it deliberately does
*not* consult: **holder liveness**. A lease is a time-bounded claim whose fencing token makes
a late holder rejectable, so expiry is sufficient. A write intent is the opposite -- it has
no token, so a dead claimant must have its hold released early. Same-looking APIs, different
mechanisms, for a reason.

### `compact(*, keep_s)`

Three rules, in order:

1. **Superseded reads** go whatever their age -- the repeat-read collapse made permanent.
2. **Reads that arrived with no revision** go on the same basis, grouped by resource alone,
   keeping the most recent. One of these can never be a dependency, so its only value is as
   evidence that reads are arriving unenriched; one per resource carries that, and the rest
   are pure volume. This matters because when enrichment is misconfigured *every* read is
   one of these, at full read volume, and rule 1 cannot touch them -- it groups on a
   revision they do not have. A revisioned read deliberately does **not** supersede the
   marker: enrichment can fail intermittently and erasing it would hide that.
3. **Everything older than `keep_s`**, of every kind.

Returns the number of rows removed. Safe to run while hooks are appending -- one
`BEGIN IMMEDIATE` transaction, so concurrent writers wait rather than fail, and readers on
WAL keep their snapshot.

### `project_state(events, *, now, ...)`

A pure fold of a list of events into current state: live agents and their dependencies, live
write intents, active decisions, held leases. No filesystem, no clock, no process probing, so
it is testable entirely from `tests/conftest.py` builders.

Process liveness is *injected* (`is_alive=...`) rather than imported, because anything that
touches the machine cannot be replayed. Without it, an agent is judged live by the log alone
-- not ended, and heard from inside `heartbeat_stale_s`.

## Liveness

`is_alive(pid, create_time)` answers *is this still the same process*, not *does a process
with this pid exist*. Pids are reused, so a pid alone is not an identity; the creation time
must match within about a second or the answer is False.

`psutil` is an optional extra (`pip install sincelast[liveness]`) and is imported lazily, on
first use, never at module scope -- this module is imported by every hook process and an
`ImportError` at import time would take the hook down with it.

| | `psutil` present | `psutil` absent |
|---|---|---|
| No such pid | `DEAD` | `DEAD` (`os.kill(pid, 0)` → `ProcessLookupError`); `UNKNOWN` on Windows, where that call sends Ctrl-C |
| Pid exists, creation time matches | `ALIVE` | `UNKNOWN` -- the stdlib check cannot read a creation time |
| Pid exists, creation time differs | `DEAD` (reused pid) | `UNKNOWN` |
| Pid exists, not readable | `UNKNOWN` | `UNKNOWN` |

Three answers rather than two, because `UNKNOWN` is not a soft `DEAD`. Discarding a live
agent's claim needs positive evidence that the claimant is gone; "we could not tell" leaves
the TTL in charge. `probe()` returns the three; `is_alive()` collapses them to *confirmed
alive*; `is_dead()` to *confirmed gone*, which is the safe test for discarding a claim.

`psutil_available()` reports which column applies. `doctor` prints it: a weaker check that
nobody knows is weaker is the exact failure this project exists to prevent.

## Failure

An unreachable, unwritable or corrupt store raises `StoreUnavailable`. Nothing else escapes:
every `sqlite3.Error` is wrapped, so a caller catches one project error rather than a
driver's taxonomy.

Callers on a hook path must catch it and turn it into a `degraded` reason on the coherence
check. **A hook must never die of this.** A confident `COHERENT` from a system that cannot
see is the worst possible output, and a hook that raises can interfere with the agent it
exists to protect.

## Tests

| File | Covers |
|---|---|
| `tests/test_store_append.py` | seq assignment, idempotency, round-trip, `read_since` streaming and filtering, out-of-order arrival, observation TTL and collapse, intent TTL and liveness, compaction, on-disk permissions |
| `tests/test_store_concurrency.py` | real `multiprocessing`: monotonic seq under concurrent append, duplicate keys across processes, compaction during append, reading while writing |
| `tests/test_store_recovery.py` | a writer killed mid-`append`, unserialisable payloads, corrupt and truncated databases, unwritable state directory, use after close |
| `tests/test_state_projection.py` | the pure fold: agents, dependencies, intents, decisions, leases, subagent separation, undecodable payloads |
| `tests/test_liveness.py` | pid reuse, tolerance, exited processes, and two subprocess tests that `psutil` is neither imported eagerly nor required |

Concurrency is tested with real processes, never threads. The failure mode is cross-process:
two processes contending for SQLite's write lock, each with its own connection and its own
view of the WAL. A threaded test shares one connection and proves nothing about the case that
actually happens.
