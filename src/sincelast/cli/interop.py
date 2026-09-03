"""One-way, optional interoperability with `rollcall`.

`rollcall` ships an ``ActivityEvent`` type, a ``$defs.event`` schema, a ``snapshot.events``
field and a deserialiser for all of it -- and no collector ever populates the array. Its
docstring says "Reserved for v0.3". This fills that array.

The boundary is deliberately a *file format*, in one direction, with no package dependency
either way. `sincelast` never imports `rollcall`, never declares it in ``pyproject.toml``,
and works identically when it is not installed. `rollcall` requiring `sincelast` would be
worse still: its whole pitch is that it observes what is already there with no hooks and no
configuration, and depending on a hook-installing tool would destroy that.

Two shape rules come from `rollcall`'s own schema and are not negotiable here:

* exactly five keys -- ``at``, ``kind``, ``subject``, ``detail``, ``source`` -- because the
  schema sets ``additionalProperties: false`` and an extra key makes the whole snapshot
  fail validation on its side;
* every value a string, because its deserialiser calls ``str()`` on four of them and
  ``_dt()`` on ``at``.

``source`` follows `rollcall`'s own ``namespace:mechanism`` convention (``claude:agents-json``,
``os:process``, ``git``), so a reader can tell a hook-derived event from a git-derived one
without knowing anything about this project.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any

from ..events import Event, EventKind
from .demo import agent_from_json

__all__ = [
    "ROLLCALL_EVENT_KEYS",
    "export_rollcall_events",
    "labels_from_events",
    "rollcall_labels",
]

ROLLCALL_EVENT_KEYS = ("at", "kind", "subject", "detail", "source")

_DEFAULT_SOURCE = {
    EventKind.SESSION_START: "provider",
    EventKind.SESSION_END: "provider",
    EventKind.TASK: "hook",
    EventKind.OBSERVE: "hook",
    EventKind.CHANGE: "git",
    EventKind.WRITE_INTENT: "declared",
    EventKind.DECISION: "declared",
    EventKind.LEASE_ACQUIRE: "declared",
    EventKind.LEASE_RELEASE: "declared",
    EventKind.REFRESH: "hook",
    EventKind.NOTE: "inferred",
}


def _text(value: object, fallback: str = "") -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def _clip(value: object, limit: int = 160) -> str:
    text = " ".join(_text(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _short(revision: object) -> str:
    if not isinstance(revision, dict):
        return "unknown"
    _, _, digest = _text(revision.get("value")).partition(":")
    return (digest or _text(revision.get("value")))[:7] or "unknown"


def _path(resource: object) -> str:
    """A payload resource is ``Resource.to_json()``; a lease's is a bare name."""
    if isinstance(resource, dict):
        return _text(resource.get("path"))
    return _text(resource)


def _display(raw: object) -> str:
    """The provider's own name for an identity carried in a payload."""
    return agent_from_json(raw).display if isinstance(raw, dict) else ""


def _who(event: Event, labels: Mapping[str, str]) -> str:
    """Best available name for whoever the event is about.

    A caller-supplied label wins, then the identity in the payload -- ``agent``, ``author``
    or ``owner``, matching what the store looks for -- then the raw key.
    """
    payload = event.payload if isinstance(event.payload, dict) else {}
    carried = ""
    for field in ("agent", "author", "owner", "by"):
        carried = _display(payload.get(field))
        if carried:
            break
    return _text(
        labels.get(event.agent_key) or carried or payload.get("display") or event.agent_key,
        "unattributed",
    )


def _subject_and_detail(event: Event, labels: Mapping[str, str]) -> tuple[str, str]:
    payload: dict[str, Any] = event.payload if isinstance(event.payload, dict) else {}
    who = _who(event, labels)
    resource = _path(payload.get("resource"))

    if event.kind is EventKind.OBSERVE:
        return resource, f"{who} read {resource} at {_short(payload.get('revision'))}"
    if event.kind is EventKind.CHANGE:
        before, after = _short(payload.get("before")), _short(payload.get("after"))
        actor = _text(
            labels.get(event.agent_key) or _display(payload.get("by")), "an unattributed writer"
        )
        return resource, f"{actor} changed {resource} from {before} to {after}"
    if event.kind is EventKind.WRITE_INTENT:
        raw_ttl = payload.get("ttl_s")
        ttl = f"{raw_ttl:g}" if isinstance(raw_ttl, (int, float)) else _text(raw_ttl, "?")
        return resource, f"{who} intends to write {resource} (ttl {ttl}s)"
    if event.kind is EventKind.REFRESH:
        return resource, f"{who} re-read {resource}"
    if event.kind in (EventKind.LEASE_ACQUIRE, EventKind.LEASE_RELEASE):
        verb = "acquired" if event.kind is EventKind.LEASE_ACQUIRE else "released"
        name = _text(payload.get("resource"), "lease")
        return name, f"{who} {verb} the {name} lease"
    if event.kind is EventKind.DECISION:
        name = _text(payload.get("id"), "decision")
        scope = ", ".join(_text(s) for s in payload.get("scope") or ()) or "no scope"
        return name, _clip(f"{who} recorded {name} ({scope}): {_text(payload.get('text'))}")
    if event.kind is EventKind.TASK:
        return who, _clip(payload.get("text"))
    if event.kind in (EventKind.SESSION_START, EventKind.SESSION_END):
        verb = "started" if event.kind is EventKind.SESSION_START else "ended"
        return who, f"{who} {verb} in {_text(payload.get('cwd'), event.repo_root)}"
    return _text(who or event.repo_root, "sincelast"), _clip(payload.get("text"))


def labels_from_events(events: Sequence[Event]) -> dict[str, str]:
    """Peer names the log already knows, so the export reads well with no `rollcall` at all.

    ``session_start`` carries the provider's own display string; every later event from the
    same agent carries only the key. Recovering the name here means the optional
    ``rollcall --json`` enrichment adds polish rather than being the only way to get a name.
    """
    found: dict[str, str] = {}
    for event in events:
        if event.kind is not EventKind.SESSION_START or not isinstance(event.payload, dict):
            continue
        display = _text(event.payload.get("display"))
        if display and event.agent_key:
            found[event.agent_key] = display
    return found


def export_rollcall_events(
    events: Sequence[Event], *, labels: Mapping[str, str] | None = None
) -> list[dict[str, object]]:
    """Emit `rollcall`'s ``ActivityEvent`` shape. Never raises on an odd payload.

    An export that dies on one malformed record is worse than one that renders it plainly:
    these events come from concurrent hook processes and the payload contract is owned by
    another layer.
    """
    resolved = {**labels_from_events(events), **(labels or {})}
    out: list[dict[str, object]] = []
    for event in events:
        try:
            subject, detail = _subject_and_detail(event, resolved)
            source = "sincelast:" + _text(
                (event.payload or {}).get("source") if isinstance(event.payload, dict) else None,
                _DEFAULT_SOURCE.get(event.kind, "inferred"),
            )
            out.append(
                {
                    "at": event.at.isoformat(),
                    "kind": event.kind.value,
                    "subject": subject or "unknown",
                    "detail": detail,
                    "source": source,
                }
            )
        except Exception:  # a bad record must not lose the good ones
            continue
    return out


def rollcall_labels(*, timeout_s: float = 2.0) -> dict[str, str]:
    """Nicer peer names from ``rollcall --json``, if it happens to be installed.

    Strictly an enrichment. Absent, unreadable, slow or a different version: return nothing
    and lose labels, not correctness. This is the only place the two projects touch at
    runtime, and it is a subprocess, not an import.
    """
    exe = shutil.which("rollcall")
    if not exe:
        return {}
    try:
        completed = subprocess.run(  # fixed argv, resolved executable, no shell
            [exe, "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if completed.returncode != 0:
            return {}
        snapshot = json.loads(completed.stdout)
    except Exception:  # an optional enrichment may never break a command
        return {}

    labels: dict[str, str] = {}
    sessions = snapshot.get("sessions") if isinstance(snapshot, dict) else None
    for session in sessions or ():
        if not isinstance(session, dict):
            continue
        provider = _text(session.get("provider"))
        session_id = _text(session.get("session_id"))
        raw_name = session.get("name")
        name = _text(raw_name.get("value") if isinstance(raw_name, dict) else raw_name)
        if provider and session_id and name:
            labels[f"{provider}:{session_id}:-"] = f"{provider}/{name}"
    return labels
