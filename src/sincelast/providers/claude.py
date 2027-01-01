"""Claude Code adapter. The only provider with a surface that exposes an agent's *reads*.

Everything in `translate_hook` follows from three findings, each of which cost someone real
debugging time:

**A subagent's payload repeats its parent's ``session_id``** (anthropics/claude-code#76727).
Identity therefore carries ``agent_id``, and a parent is never merged with its own children.

**29% of writes go into a different tree by absolute path.** A resource is resolved from the
write's *target path* against the known roots -- ``cwd`` is only ever one candidate among
them, and it wins solely because it contains the target, never because it is the cwd. A
target under no known root produces no event rather than a misattributed one.

**``PostToolUse`` cannot inject context and ``PreToolUse`` can.** So the write path is where
a warning can still be delivered, and the read path is capture only.

`translate_hook` is pure: no git, no network, no provider CLI, no ordering derived from the
clock. The one exception is documented on ``_at_of``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from typing import Any

from ..config import Config
from ..events import Event, EventKind
from ..identity import AgentIdentity, content_revision, path_key, resource_key
from ..model import ABSENT, ObservationKind, Source
from .hookspec import (
    READ_TOOLS,
    SHELL_TOOLS,
    WRITE_TOOLS,
    HookRegistration,
    hook_command,
    parse_timestamp,
    redact_secrets,
)
from .shellread import shell_reader

__all__ = [
    "PROVIDER",
    "discover_repo_root",
    "enrich_payload",
    "identity_from_payload",
    "registrations",
    "translate_hook",
]

PROVIDER = "claude"

SEARCH_TOOLS = ("Grep", "Glob")
POST_WRITE_TOOLS = WRITE_TOOLS
"""Tools whose ``PostToolUse`` is translated to a CHANGE. All of them: git is authoritative for
changes, but only this event can tell an agent's own write from a peer's."""

MAX_HASH_BYTES = 32 * 1024 * 1024
"""A file larger than this is not hashed. Source files are kilobytes; stalling a hook on a
32 MiB blob would spend the agent's whole timeout budget on something that is not a
coherence subject anyway."""

MAX_SEARCH_RESOURCES = 50
"""A Grep can match hundreds of files. Reads dominate volume by orders of magnitude and a
search is the weakest evidence there is, so the tail is counted rather than stored."""

_ROOT_KEYS = ("repo_roots", "repo_root")
_READ_PATH_KEYS = ("file_path", "notebook_path", "filePath", "notebookPath")
_SEARCH_SCOPE_KEYS = ("path", "search_path", "directory")
_TIME_KEYS = ("timestamp", "at", "time", "event_time")
_SEARCH_RESULT_KEYS = ("filenames", "files", "matches", "paths")

# Shell commands worth a record. Anything unmatched produces no event: a NOTE per `ls` would
# bury the handful of commands that actually move the working tree under every peer's feet.
_SHELL_ACTIONS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("commit", "", re.compile(r"(?i)(?<![\w-])git\s+(?:-\S+\s+)*commit(?![\w-])")),
    (
        "merge",
        "",
        re.compile(r"(?i)(?<![\w-])git\s+(?:-\S+\s+)*(?:merge|rebase|cherry-pick|pull)(?![\w-])"),
    ),
    (
        "other",
        "worktree-swap",
        re.compile(
            r"(?i)(?<![\w-])git\s+(?:-\S+\s+)*(?:checkout|switch|reset|restore|stash)(?![\w-])"
        ),
    ),
    (
        "deploy",
        "",
        re.compile(
            r"(?i)(?<![\w-])(?:terraform\s+(?:apply|destroy)|kubectl\s+apply|helm\s+(?:upgrade|install)"
            r"|serverless\s+deploy|npm\s+publish|docker\s+push)(?![\w-])"
        ),
    ),
    (
        "migrate",
        "",
        re.compile(
            r"(?i)(?<![\w-])(?:alembic\s+(?:upgrade|downgrade)|prisma\s+migrate|knex\s+migrate"
            r"|flyway\s+migrate|rails\s+db:migrate|(?:\S+\s+)?migrate\s+(?:up|down|deploy))(?![\w-])"
        ),
    ),
    (
        "delete",
        "",
        re.compile(r"(?i)(?<![\w-])(?:rm\s+-[a-z]*[rf][a-z]*\s|git\s+clean\s+-[a-z]*[fd])"),
    ),
)

SHELL_READ = "shell_read"
"""``action`` of the NOTE left when a shell command printed a file of the repository. It is not an observation:
the command says neither which bytes were shown nor reliably which file, so it can only tell
``check`` that this agent knows things sincelast never saw."""


# --------------------------------------------------------------------------- identity


def _opt_str(value: Any) -> str | None:
    """A payload field as a non-empty string, or None. Tolerant of ints because provider
    payloads are JSON and an id that looks numeric sometimes arrives as one."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def identity_from_payload(payload: dict[str, Any]) -> AgentIdentity | None:
    """Build an identity from a Claude hook payload, or None when it is unusable.

    ``agent_id`` is carried whenever the payload has one. Without it a parent and every
    subagent it spawns collapse into a single key -- and the parent is then told that its own
    subagent invalidated its reads, which is the exact bug #76727 warns about.

    ``pid`` and ``create_time`` are not in the hook payload; they are read here only when a
    caller has enriched it, because the function must stay pure. Liveness therefore degrades
    to "unknown" rather than lying.
    """
    if not isinstance(payload, dict):
        return None
    session_id = _opt_str(payload.get("session_id"))
    if session_id is None:
        return None
    pid = payload.get("pid")
    create_time = payload.get("create_time")
    return AgentIdentity(
        provider=PROVIDER,
        session_id=session_id,
        pid=pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
        create_time=float(create_time)
        if isinstance(create_time, (int, float)) and not isinstance(create_time, bool)
        else None,
        agent_id=_opt_str(payload.get("agent_id")),
        agent_type=_opt_str(payload.get("agent_type")),
        label=_opt_str(payload.get("label")),
    )


# --------------------------------------------------------------------------- time


def _at_of(payload: dict[str, Any], now: datetime | None) -> datetime | None:
    """The event's time, or None when the payload does not carry one and none was supplied.

    Two branches and no third. There is no wall-clock fallback: a Claude hook payload carries
    no timestamp of its own, and a function whose tests treat it as pure must not quietly
    read the clock. ``enrich_payload`` stamps the receipt time and the hook entry point can
    pass ``now``; with neither, the payload simply is not interpretable, which is the same
    answer this module already gives to a payload with no ``session_id``.
    """
    if now is not None:
        return now
    for key in _TIME_KEYS:
        parsed = parse_timestamp(payload.get(key))
        if parsed is not None:
            return parsed
    return None


# --------------------------------------------------------------------------- addressing


def _candidate_roots(payload: dict[str, Any]) -> list[str]:
    """Every root this payload lets us know about, most specific first.

    ``cwd`` is in the list only while no known root holds it. An agent that works in a
    subfolder is in the same repository as its peers, and its files go by the same names.
    """
    roots: list[str] = []
    for key in _ROOT_KEYS:
        value = payload.get(key)
        if isinstance(value, str):
            if value.strip():
                roots.append(value)
        elif isinstance(value, (list, tuple)):
            roots.extend(item for item in value if isinstance(item, str) and item.strip())
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip() and not _inside(cwd, roots):
        roots.append(cwd)
    seen: set[str] = set()
    unique: list[str] = []
    for root in roots:
        canonical = path_key(root)
        if canonical in seen:
            continue
        seen.add(canonical)
        unique.append(root)
    return sorted(unique, key=lambda r: len(path_key(r)), reverse=True)


def _inside(path: str, roots: list[str]) -> bool:
    return any(resource_key(root, path) is not None for root in roots)


def _resolve(payload: dict[str, Any], absolute_path: str) -> tuple[str, str] | None:
    """``(repo_root, repo-relative path)`` for a target, or None when it is under no root.

    None is the right answer for a file outside every repository -- the agent's own config,
    ``/etc``, a scratch file. Those are not coherence-relevant and inventing a root for them
    would put noise into the log for ever.
    """
    for root in _candidate_roots(payload):
        relative = resource_key(root, absolute_path)
        if relative is not None and relative != ".":
            return path_key(root), relative
    return None


def _event_root(payload: dict[str, Any]) -> str | None:
    """Root for an event with no target of its own -- session start, prompt, stop."""
    roots = _candidate_roots(payload)
    return path_key(roots[0]) if roots else None


def _first_path(container: Any, keys: tuple[str, ...]) -> str | None:
    if not isinstance(container, dict):
        return None
    for key in keys:
        value = container.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def discover_repo_root(path: str) -> str | None:
    """Nearest ancestor of ``path`` containing ``.git``, or None.

    Touches the filesystem, so it lives outside ``translate_hook`` and is called only by
    ``enrich_payload``. It duplicates what ``gitscan.repo_root_for`` will do; the duplication
    is deliberate for now so that hook translation has no dependency on another layer being
    ready, and it is three stat calls rather than a git subprocess in the agent's critical
    path.
    """
    current = os.path.abspath(path)
    if os.path.isfile(current) or not os.path.isdir(current):
        current = os.path.dirname(current)
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return path_key(current)
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def revision_of(absolute_path: str) -> dict[str, str] | None:
    """Content revision of a file right now, or None when it cannot be read.

    Never a commit sha: the stale-context problem lives almost entirely in the working tree,
    and a dirty tree has no commit that describes it.
    """
    data = _read_bytes(absolute_path)
    return None if data is None else {"value": content_revision(data), "kind": "content"}


def _read_bytes(absolute_path: str) -> bytes | None:
    try:
        if os.path.getsize(absolute_path) > MAX_HASH_BYTES:
            return None
        with open(absolute_path, "rb") as handle:
            data = handle.read(MAX_HASH_BYTES + 1)
    except OSError:
        return None
    return data if len(data) <= MAX_HASH_BYTES else None


def _text_revision(text: str) -> str:
    """Revision of a text as Claude Code reports it: plain line ends, no byte order mark."""
    plain = text.removeprefix("\ufeff").replace("\r\n", "\n")
    return content_revision(plain.encode("utf-8", "surrogatepass"))


def _content_before(absolute_path: str) -> dict[str, Any]:
    """What a write is about to replace: the ``before`` fields of its intent.

    Empty when it cannot be read. "There is no file" is an answer and is recorded as one.
    """
    data = _read_bytes(absolute_path)
    if data is None:
        try:
            os.stat(absolute_path)
        except (FileNotFoundError, NotADirectoryError):
            return {"before": ABSENT.to_json()}
        except OSError:
            pass
        return {}
    found: dict[str, Any] = {"before": {"value": content_revision(data), "kind": "content"}}
    with contextlib.suppress(UnicodeDecodeError):  # only a text can be compared with a text
        found["before_text"] = _text_revision(data.decode("utf-8"))
    return found


def enrich_payload(payload: dict[str, Any], *, at: datetime | None = None) -> dict[str, Any]:
    """Add what a pure translation cannot derive: receipt time, repo roots, and revisions.

    This is where the filesystem is allowed, and it is not optional. Without the roots, a
    write into a sibling worktree by absolute path resolves to no known root and is dropped
    -- correct, but it drops 29% of writes. Without the revisions, a read cannot be recorded
    at all: an observation with no revision cannot answer *has it changed since*, which is
    the only question this project asks, and the store's decoder rejects it outright.

    The hash is taken here rather than in ``translate_hook`` because reading a file is I/O
    and translation is pure. This is also the earliest honest moment for it: the hook process
    runs immediately after the tool call, so the bytes it sees are the closest available
    approximation of the bytes the agent saw.
    """
    enriched = dict(payload)
    enriched.setdefault("timestamp", (at or datetime.now(timezone.utc)).isoformat())

    known = _candidate_roots(payload)
    tool_input = payload.get("tool_input")
    target = _first_path(tool_input, _READ_PATH_KEYS) or _first_path(tool_input, _SEARCH_SCOPE_KEYS)
    if target is not None and not _inside(target, known):
        root = discover_repo_root(target)
        if root:
            known.append(root)
    cwd = _opt_str(payload.get("cwd"))
    home = discover_repo_root(cwd) if cwd else None
    if cwd and home:  # the repository, not the folder in it where the agent happens to stand
        known = [root for root in known if path_key(root) != path_key(cwd)]
        if home not in map(path_key, known):
            known.append(home)
    if known:
        enriched["repo_roots"] = known

    revisions: dict[str, dict[str, str]] = {}
    for candidate in _hashable_targets(payload):
        revision = revision_of(candidate)
        if revision is not None:
            revisions[candidate] = revision
    if revisions:
        enriched["revisions"] = revisions
    if payload.get("hook_event_name") == "PreToolUse" and payload.get("tool_name") in WRITE_TOOLS:
        written = _first_path(tool_input, _READ_PATH_KEYS)
        if written is not None:
            enriched["content_before"] = _content_before(written)
    if payload.get("tool_name") in SHELL_TOOLS and cwd:
        enriched["tree"] = home
    return enriched


def _hashable_targets(payload: dict[str, Any]) -> list[str]:
    """Files whose content this payload makes worth hashing, bounded.

    A Grep can match hundreds of files and this runs inside the agent's loop, so the same cap
    that bounds the emitted events bounds the hashing.
    """
    tool_input = payload.get("tool_input")
    single = _first_path(tool_input, _READ_PATH_KEYS)
    if single is not None:
        return [single]
    matched = _search_targets(payload.get("tool_response"))
    return matched[:MAX_SEARCH_RESOURCES]


# --------------------------------------------------------------------------- events


def _digest(material: list[Any]) -> str:
    blob = json.dumps(material, sort_keys=True, default=repr)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _key(kind: EventKind, tool_use_id: str | None, material: list[Any], scope: str = "") -> str:
    """Idempotency key.

    ``tool_use_id`` is the provider's own per-tool-call id and is exactly the right key: a
    retried hook collapses, two calls a millisecond apart do not. It is namespaced by event
    kind because one ``tool_use_id`` legitimately produces *two* events -- a WRITE_INTENT at
    ``PreToolUse`` and a CHANGE at ``PostToolUse`` -- and an un-namespaced key would let the
    store swallow the second as a duplicate of the first.

    With no id, the key is derived from content and never from a timestamp. The cost is
    stated rather than hidden: two byte-identical reads of an unchanged file collapse into
    one event, which is the repeat-read collapse the performance budget asks for anyway.
    """
    suffix = f":{scope}" if scope else ""
    if tool_use_id:
        return f"{kind.value}:{tool_use_id}{suffix}"
    return f"{kind.value}:sha256:{_digest([kind.value, *material, scope])}"


def _event(
    kind: EventKind,
    *,
    at: datetime,
    agent: AgentIdentity,
    repo_root: str,
    payload: dict[str, Any],
    idempotency_key: str,
) -> Event:
    return Event(
        kind=kind,
        at=at,
        agent_key=agent.key,
        repo_root=repo_root,
        payload=payload,
        idempotency_key=idempotency_key,
    )


def _resource_json(repo_root: str, relative: str) -> dict[str, str]:
    """``Resource.to_json()`` shape. The store decodes a resource from exactly these two
    keys and returns None on anything else, so a bare path string here would land an event
    that is never a dependency and never an error either."""
    return {"repo_root": repo_root, "path": relative}


def _revision_json(payload: dict[str, Any], absolute_path: str) -> dict[str, str] | None:
    """The revision ``enrich_payload`` captured for this file, or None.

    Never synthesised. A made-up revision would differ from every real one and so report
    STALE for ever -- one confident false alarm is what teaches agents to ignore this tool.
    """
    revisions = payload.get("revisions")
    if not isinstance(revisions, dict):
        return None
    found = revisions.get(absolute_path)
    if not isinstance(found, dict):
        return None
    value = found.get("value")
    if not isinstance(value, str) or not value:
        return None
    kind = found.get("kind")
    return {"value": value, "kind": kind if isinstance(kind, str) and kind else "content"}


def _search_targets(tool_response: Any) -> list[str]:
    """Files a Grep/Glob reported as matching, when the response says. Never guessed."""
    if isinstance(tool_response, dict):
        for key in _SEARCH_RESULT_KEYS:
            value = tool_response.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, str) and item.strip()]
    if isinstance(tool_response, list):
        return [item for item in tool_response if isinstance(item, str) and item.strip()]
    return []


def _shell_action(command: str) -> tuple[str, str] | None:
    for action, detail, pattern in _SHELL_ACTIONS:
        if pattern.search(command):
            return action, detail
    return None


def _observe_events(
    config: Config,
    payload: dict[str, Any],
    agent: AgentIdentity,
    at: datetime,
    tool_name: str,
    tool_use_id: str | None,
) -> list[Event]:
    tool_input = payload.get("tool_input")
    is_search = tool_name in SEARCH_TOOLS
    kind = ObservationKind.SEARCH if is_search else ObservationKind.READ

    targets: list[str] = []
    truncated = 0
    if not is_search:
        single = _first_path(tool_input, _READ_PATH_KEYS)
        if single is not None:
            targets = [single]
    else:
        # Deduplicated before the cap, because a file listed twice is one observation. Two
        # events sharing a key in one batch is not a correctness problem -- the store keeps
        # the first and returns both -- but `summarise_events` would count an observation
        # that never landed, and that number is what tells doctor whether reads are being
        # captured at all.
        matched = list(dict.fromkeys(_search_targets(payload.get("tool_response"))))
        targets = matched[:MAX_SEARCH_RESOURCES]
        truncated = max(0, len(matched) - MAX_SEARCH_RESOURCES)

    events: list[Event] = []
    for target in targets:
        resolved = _resolve(payload, target)
        if resolved is None:
            continue
        revision = _revision_json(payload, target)
        root, relative = resolved
        body: dict[str, Any] = {
            "agent": agent.to_json(),
            "resource": _resource_json(root, relative),
            "revision": revision,
            "at": at.isoformat(),
            "kind": kind.value,
            "source": Source.HOOK.value,
            "tool_use_id": tool_use_id,
            "tool_name": tool_name,
            "absolute_path": target,
        }
        if revision is None:
            # No revision means the store cannot decode this into an Observation, so it will
            # never become a dependency. It is still emitted rather than dropped, because the
            # two failures are not equally recoverable: a dropped read leaves nothing at all,
            # while this sits in the log where a human can find it and `project_state` counts
            # it as undecodable. The alternative -- a synthesised hash -- would decode fine
            # and report STALE for ever, which is worse than either.
            body["incomplete"] = (
                "no revision captured; enrich_payload was not called, so this read cannot "
                "become a dependency"
            )
        if truncated:
            body["truncated"] = truncated

        # Two things go in the scope, both because sharing a key loses an event silently.
        #
        # The ROOT as well as the path: one Grep can match `src/auth.ts` in the primary
        # checkout and in a worktree, and those are two different resources. Keyed on the
        # repo-relative path alone they collide, and the store keeps whichever came first --
        # the lossy shape, in exactly the multi-worktree setup this project exists for.
        #
        # And `norev`, so an incomplete observation cannot swallow the complete version of
        # the same read. The one that matters is always the second.
        scope = ":".join(
            part
            for part in (f"{root}::{relative}" if is_search else "", "" if revision else "norev")
            if part
        )
        events.append(
            _event(
                EventKind.OBSERVE,
                at=at,
                agent=agent,
                repo_root=root,
                payload=body,
                idempotency_key=_key(
                    EventKind.OBSERVE,
                    tool_use_id,
                    [agent.key, root, relative, tool_name, revision["value"] if revision else None],
                    scope,
                ),
            )
        )
    return events


def _write_events(
    config: Config,
    payload: dict[str, Any],
    agent: AgentIdentity,
    at: datetime,
    tool_name: str,
    tool_use_id: str | None,
    kind: EventKind,
) -> list[Event]:
    target = _first_path(payload.get("tool_input"), _READ_PATH_KEYS)
    if target is None:
        return []
    resolved = _resolve(payload, target)
    if resolved is None:
        return []
    root, relative = resolved
    body: dict[str, Any] = {
        "agent": agent.to_json(),
        "resource": _resource_json(root, relative),
        "at": at.isoformat(),
        "tool_use_id": tool_use_id,
        "tool_name": tool_name,
        "absolute_path": target,
    }
    if kind is EventKind.WRITE_INTENT:
        body["source"] = Source.DECLARED.value
        body["ttl_s"] = config.write_intent_ttl_s
        body["note"] = f"{tool_name} declared at PreToolUse"
        before = payload.get("content_before")
        if isinstance(before, dict):
            body.update(before)
    else:
        # `change` payloads are free-form; this follows Change.to_json() so a reader needs no
        # second shape. `before` is unknowable after the fact and `after` only exists when the
        # payload was enriched -- git supplies both authoritatively. What the hook adds that
        # git cannot is `by`, which agent did it, and `replaced_text`, what it did it to.
        body["source"] = Source.HOOK.value
        body["by"] = agent.to_json()
        body["before"] = None
        body["after"] = _revision_json(payload, target)
        response = payload.get("tool_response")
        replaced = response.get("originalFile") if isinstance(response, dict) else None
        if isinstance(replaced, str):
            body["replaced_text"] = _text_revision(replaced)
    return [
        _event(
            kind,
            at=at,
            agent=agent,
            repo_root=root,
            payload=body,
            idempotency_key=_key(kind, tool_use_id, [agent.key, root, relative, tool_name]),
        )
    ]


def _shell_events(
    payload: dict[str, Any],
    agent: AgentIdentity,
    at: datetime,
    tool_use_id: str | None,
) -> list[Event]:
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return []
    root = _event_root(payload)
    if not root:
        return []
    events: list[Event] = []
    # Filed under the folder the agent is in, but the whole tree is what it may have read from.
    tree = _opt_str(payload.get("tree")) or root
    reader = shell_reader(command, _opt_str(payload.get("cwd")) or root, tree)
    if reader is not None:
        # The program's name only. The command itself adds nothing `check` can use.
        body = {
            "agent": agent.to_json(),
            "at": at.isoformat(),
            "tool_name": "Bash",
            "action": SHELL_READ,
            "detail": reader,
            "tool_use_id": tool_use_id,
            "source": Source.HOOK.value,
        }
        key = _key(EventKind.NOTE, tool_use_id, [agent.key, root, reader], SHELL_READ)
        events.append(
            _event(
                EventKind.NOTE,
                at=at,
                agent=agent,
                repo_root=root,
                payload=body,
                idempotency_key=key,
            )
        )
    classified = _shell_action(command)
    if classified is None:
        return events
    action, detail = classified
    safe = redact_secrets(command)
    return [
        *events,
        _event(
            EventKind.NOTE,
            at=at,
            agent=agent,
            repo_root=root,
            payload={
                "agent": agent.to_json(),
                "at": at.isoformat(),
                "tool_name": "Bash",
                "action": action,
                "detail": detail or None,
                "command": safe,
                "tool_use_id": tool_use_id,
                "source": Source.HOOK.value,
            },
            idempotency_key=_key(EventKind.NOTE, tool_use_id, [agent.key, root, safe, action]),
        ),
    ]


def _session_event(
    payload: dict[str, Any],
    agent: AgentIdentity,
    at: datetime,
    kind: EventKind,
    body: dict[str, Any],
    scope: str,
) -> list[Event]:
    root = _event_root(payload)
    if not root:
        return []
    return [
        _event(
            kind,
            at=at,
            agent=agent,
            repo_root=root,
            payload={"agent": agent.to_json(), "at": at.isoformat(), **body},
            idempotency_key=_key(kind, None, [agent.key, root, scope], scope),
        )
    ]


def translate_hook(
    config: Config, payload: dict[str, Any], *, now: datetime | None = None
) -> list[Event]:
    """Map one Claude hook payload to zero or more events.

    Zero is a normal answer: an untracked tool, a file outside every repository, a shell
    command that does nothing consequential, or a payload missing the fields that make it
    interpretable all produce no event rather than an error. A hook that raises is a hook
    that breaks the agent it is watching.

    **Call ``enrich_payload`` first, or pass ``now``.** Two things cannot be derived from a
    hook payload and neither is invented here. A revision needs the file read: without it the
    observation still lands, marked ``incomplete``, because the store will refuse it and
    leaving evidence beats leaving nothing. A time needs either that same stamp or an explicit
    ``now``; with neither, nothing is emitted at all rather than a clock reading smuggled into
    a function the tests treat as pure.
    """
    if not isinstance(payload, dict):
        return []
    agent = identity_from_payload(payload)
    if agent is None:
        return []
    event_name = _opt_str(payload.get("hook_event_name"))
    if event_name is None:
        return []
    at = _at_of(payload, now)
    if at is None:
        return []
    tool_name = _opt_str(payload.get("tool_name"))
    tool_use_id = _opt_str(payload.get("tool_use_id"))

    if event_name == "SessionStart":
        start_source = _opt_str(payload.get("source")) or "startup"
        return _session_event(
            payload,
            agent,
            at,
            EventKind.SESSION_START,
            {
                "cwd": _opt_str(payload.get("cwd")),
                "permission_mode": _opt_str(payload.get("permission_mode")),
                "transcript_path": _opt_str(payload.get("transcript_path")),
                "start_source": start_source,
                "source": Source.HOOK.value,
            },
            scope=start_source,
        )

    if event_name in ("Stop", "SubagentStop"):
        return _session_event(
            payload,
            agent,
            at,
            EventKind.SESSION_END,
            {"reason": event_name, "source": Source.HOOK.value},
            scope=event_name,
        )

    if event_name == "UserPromptSubmit":
        if not config.capture_task_text:
            return []
        prompt = _opt_str(payload.get("prompt")) or _opt_str(payload.get("user_prompt"))
        if prompt is None:
            return []
        safe = redact_secrets(prompt)
        return _session_event(
            payload,
            agent,
            at,
            EventKind.TASK,
            {"text": safe, "source": Source.HOOK.value},
            scope=_digest([safe]),
        )

    if event_name == "CwdChanged":
        # Payload shape unverified on a real machine; accepts several plausible keys and
        # emits nothing when none is present rather than guessing.
        moved = _first_path(payload, ("new_cwd", "cwd", "path"))
        if moved is None:
            return []
        return _session_event(
            payload,
            agent,
            at,
            EventKind.NOTE,
            {"event": "cwd_changed", "path": moved, "source": Source.HOOK.value},
            scope=f"cwd:{path_key(moved)}",
        )

    if event_name == "WorktreeCreate":
        created = _first_path(payload, ("worktree", "worktree_path", "path"))
        if created is None:
            return []
        return _session_event(
            payload,
            agent,
            at,
            EventKind.NOTE,
            {"event": "worktree_create", "path": created, "source": Source.HOOK.value},
            scope=f"worktree:{path_key(created)}",
        )

    if event_name == "FileChanged":
        changed = _first_path(payload, ("file_path", "path"))
        if changed is None:
            return []
        resolved = _resolve(payload, changed)
        if resolved is None:
            return []
        root, relative = resolved
        return [
            _event(
                EventKind.CHANGE,
                at=at,
                agent=agent,
                repo_root=root,
                payload={
                    "agent": agent.to_json(),
                    "resource": _resource_json(root, relative),
                    "at": at.isoformat(),
                    "absolute_path": changed,
                    "source": Source.PROVIDER.value,
                    "by": None,
                    "before": None,
                    "after": _revision_json(payload, changed),
                    "attributed": False,
                    "tool_use_id": None,
                },
                idempotency_key=_key(
                    EventKind.CHANGE, None, [agent.key, root, relative, "FileChanged"]
                ),
            )
        ]

    if tool_name is None:
        return []

    if event_name == "PreToolUse":
        if tool_name in WRITE_TOOLS:
            return _write_events(
                config, payload, agent, at, tool_name, tool_use_id, EventKind.WRITE_INTENT
            )
        if tool_name in SHELL_TOOLS:
            return _shell_events(payload, agent, at, tool_use_id)
        return []

    if event_name == "PostToolUse":
        if tool_name in READ_TOOLS:
            return _observe_events(config, payload, agent, at, tool_name, tool_use_id)
        if tool_name in POST_WRITE_TOOLS:
            return _write_events(
                config, payload, agent, at, tool_name, tool_use_id, EventKind.CHANGE
            )
        return []

    return []


# --------------------------------------------------------------------------- registration


def registrations(
    config: Config,
    *,
    executable: str = "sincelast",
    include_optional: bool = False,
) -> tuple[HookRegistration, ...]:
    """The hooks sincelast asks for. Every tool matcher is an explicit alternation.

    ``UserPromptSubmit`` appears only when ``config.capture_task_text`` is on: the prompt is
    the user's own words and an opt-out that still runs the hook would be a lie.
    """
    command = hook_command(executable)
    # The provider's clock also counts the start of Python, so it gets more than our own budget.
    timeout = max(1, round(config.timeout_s)) + 3
    default: list[HookRegistration] = [
        HookRegistration(
            event="SessionStart",
            command=command,
            timeout_s=timeout,
            why="Records that this agent exists, in this tree, from this moment.",
        ),
        HookRegistration(
            event="PreToolUse",
            command=command,
            matcher="|".join(sorted((*WRITE_TOOLS, *SHELL_TOOLS))),
            timeout_s=timeout,
            why=(
                "Write intent before the edit lands, and the only point at which a warning "
                "can still reach the agent (additionalContext)."
            ),
        ),
        HookRegistration(
            event="PostToolUse",
            command=command,
            matcher="|".join(sorted((*READ_TOOLS, *POST_WRITE_TOOLS))),
            timeout_s=timeout,
            why=(
                "Read capture, the one signal that exists nowhere else, and which agent finished "
                "which write. Cannot inject."
            ),
        ),
        HookRegistration(
            event="Stop",
            command=command,
            timeout_s=timeout,
            why="Closes the session so its intents and leases stop blocking live agents.",
        ),
        HookRegistration(
            event="SubagentStop",
            command=command,
            timeout_s=timeout,
            why="Same, for a subagent -- which shares its parent's session_id and is not it.",
        ),
    ]
    if config.capture_task_text:
        default.insert(
            1,
            HookRegistration(
                event="UserPromptSubmit",
                command=command,
                timeout_s=timeout,
                why="The task the agent is working on, which is what makes a change relevant.",
            ),
        )
    if not include_optional:
        return tuple(default)
    return (
        *default,
        HookRegistration(
            event="PostToolBatch",
            command=command,
            timeout_s=timeout,
            optional=True,
            why=(
                "The second injection point: fires after parallel tool calls and before the "
                "next model call. Reserved -- v0.1 surfaces at PreToolUse, so this would "
                "spawn a process per batch for nothing."
            ),
        ),
        HookRegistration(
            event="FileChanged",
            command=command,
            timeout_s=timeout,
            optional=True,
            why="Provider-detected external change. Payload shape unverified.",
        ),
        HookRegistration(
            event="CwdChanged",
            command=command,
            timeout_s=timeout,
            optional=True,
            why="The agent moved trees, so its coherence domain moved. Shape unverified.",
        ),
        HookRegistration(
            event="WorktreeCreate",
            command=command,
            timeout_s=timeout,
            optional=True,
            why="A new coherence domain appeared. Shape unverified.",
        ),
    )
