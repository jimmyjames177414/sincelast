"""Installation and proof. Nothing here writes a settings file, and nothing here trusts one.

Hook failure is silent in at least four distinct ways, all observed on a real machine:

1. **An untrusted directory runs no hooks at all** -- and the trust dialog is skipped
   entirely under ``claude -p``, so a headless-first setup never gets asked and never runs a
   hook.
2. **A settings file that fails validation is ignored without an error.** One stray comma
   disables every hook in it, quietly.
3. **A tool-matching hook registered with ``matcher: "*"`` produced nothing** across hundreds
   of tool calls in a live session, while ``PreToolUse`` and ``UserPromptSubmit`` hooks in
   the same file fired normally.
4. **Malformed hook output no-ops.**

Every one of those leaves a settings file that reads correctly. So ``verify_hooks`` does not
grade config text: it asks whether an event has actually been *observed*, and reads settings
only to tell "not installed" apart from "installed and not firing". A coherence tool that is
silently not running is worse than none, because the user believes they are covered.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Config
from ..events import Event, EventKind
from ..identity import path_key
from ..version import __version__
from .claude import registrations
from .hookspec import HookRegistration

__all__ = [
    "SILENT_FAILURE_MODES",
    "evidence_path",
    "install_plan",
    "read_evidence",
    "record_hook_fired",
    "settings_files",
    "summarise_events",
    "verify_hooks",
]

MARKER = "sincelast"
"""How a registration is recognised as ours. The command is ``sincelast hook``."""

TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolBatch")

SILENT_FAILURE_MODES = (
    "an untrusted directory runs no hooks at all, and `claude -p` skips the trust dialog "
    "entirely -- so a project only ever opened headlessly has never been asked",
    "a settings file that fails validation is ignored with no error, which disables every "
    "hook in it at once",
    'a tool-matching hook registered with matcher "*" was observed producing nothing across '
    "hundreds of tool calls while other hooks in the same file fired normally",
    "malformed hook output no-ops rather than complaining",
)


# --------------------------------------------------------------------------- evidence


def evidence_path(config: Config, project_dir: str) -> Path:
    """Where proof-of-firing for one project is kept. Keyed on the canonical project path so
    two agents in the same tree write the same file and two trees never collide."""
    digest = hashlib.sha256(path_key(project_dir).encode("utf-8")).hexdigest()[:16]
    return Path(config.state_dir) / "hooks" / f"{digest}.json"


def read_evidence(config: Config, project_dir: str) -> dict[str, Any] | None:
    """The recorded proof, or None when no hook has ever fired for this project."""
    path = evidence_path(config, project_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def summarise_events(events: Sequence[Event]) -> dict[str, int]:
    """Count what one hook invocation actually produced, for the evidence file.

    ``observe_incomplete`` is counted separately because it is the difference between a read
    that became a dependency and one that only looks like it did. Without that number,
    ``doctor`` cannot tell "reads are being captured" from "reads are arriving and the store
    is refusing every one of them", and those render identically to the user: a check that
    reports COHERENT because it has no dependencies to test.
    """
    counts: dict[str, int] = {}
    for event in events:
        counts[event.kind.value] = counts.get(event.kind.value, 0) + 1
        if event.kind is EventKind.OBSERVE and event.payload.get("incomplete"):
            counts["observe_incomplete"] = counts.get("observe_incomplete", 0) + 1
    return counts


def record_hook_fired(
    config: Config,
    project_dir: str,
    event_name: str,
    *,
    at: datetime | None = None,
    produced: Mapping[str, int] | None = None,
) -> Path:
    """Record that a hook really ran. **The CLI's hook entry point must call this.**

    This is the only evidence ``verify_hooks`` will accept, and it is the whole reason
    ``doctor`` can distinguish "installed" from "working". If the entry point stops calling
    it, ``doctor`` reports not-firing -- which is the safe direction to fail in.

    Concurrent hook processes read-modify-write this file, so a simultaneous pair can lose an
    increment. That is accepted: this is a heartbeat with a counter attached, not a ledger.
    The event log itself is the store's problem and it has real ordering.
    """
    moment = at or datetime.now(timezone.utc)
    path = evidence_path(config, project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)

    current = read_evidence(config, project_dir) or {}
    events = current.get("events")
    counts: dict[str, int] = dict(events) if isinstance(events, dict) else {}
    counts[event_name] = int(counts.get(event_name, 0)) + 1

    prior = current.get("produced")
    totals: dict[str, int] = dict(prior) if isinstance(prior, dict) else {}
    for kind, n in (produced or {}).items():
        totals[kind] = int(totals.get(kind, 0)) + int(n)

    payload = {
        "schema": "sincelast/0.1",
        "version": __version__,
        "project_dir": path_key(project_dir),
        "first_seen": current.get("first_seen") or moment.isoformat(),
        "last_seen": moment.isoformat(),
        "last_event": event_name,
        "count": int(current.get("count", 0)) + 1,
        "events": counts,
        "produced": totals,
        "reports_produced": bool(produced is not None or totals),
    }

    handle, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".evidence-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
        _replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def _replace(source: str, target: Path) -> None:
    """``os.replace``, with a little patience: Windows refuses while another hook process still
    has the target open to read it."""
    for _ in range(5):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            time.sleep(0.02)
    os.replace(source, target)


# --------------------------------------------------------------------------- settings


def settings_files(project_dir: str) -> list[Path]:
    """Every settings file Claude Code reads, project scope first."""
    project = Path(project_dir)
    home = Path.home()
    return [
        project / ".claude" / "settings.json",
        project / ".claude" / "settings.local.json",
        home / ".claude" / "settings.json",
        home / ".claude" / "settings.local.json",
    ]


@dataclasses.dataclass(frozen=True)
class _Registered:
    path: Path
    event: str
    matcher: str | None
    command: str


def _scan_settings(project_dir: str) -> tuple[list[_Registered], list[str]]:
    found: list[_Registered] = []
    problems: list[str] = []
    for path in settings_files(project_dir):
        if not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            problems.append(
                f"{path} is not valid JSON ({exc.msg} at line {exc.lineno}). Claude Code "
                "ignores a settings file it cannot parse and reports nothing, so every hook "
                "in this file is silently disabled."
            )
            continue
        except OSError as exc:
            problems.append(f"{path} could not be read: {exc}")
            continue
        hooks = raw.get("hooks") if isinstance(raw, dict) else None
        if not isinstance(hooks, dict):
            continue
        for event, groups in hooks.items():
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                matcher = group.get("matcher")
                for entry in group.get("hooks", []) or []:
                    command = entry.get("command") if isinstance(entry, dict) else None
                    if not isinstance(command, str) or MARKER not in command:
                        continue
                    found.append(
                        _Registered(
                            path=path,
                            event=str(event),
                            matcher=matcher if isinstance(matcher, str) else None,
                            command=command,
                        )
                    )
                    if isinstance(matcher, str) and matcher.strip() in {"*", ".*", "**"}:
                        problems.append(
                            f'{path}: {event} is registered with matcher "{matcher}". A '
                            "wildcard tool matcher was observed producing no events at all "
                            "in a live session. Replace it with an explicit alternation "
                            "such as Read|Grep|Glob."
                        )
    return found, problems


# --------------------------------------------------------------------------- install


def install_plan(config: Config, project_dir: str) -> list[str]:
    """The steps a human performs to install hooks. This function writes nothing.

    Settings are the user's file and a coordination tool that edits it behind their back has
    already broken the promise it is selling. So the plan prints exactly what to add, where,
    and what will still be untrue afterwards until the directory is trusted interactively.
    """
    project = Path(project_dir)
    target = project / ".claude" / "settings.json"
    default = registrations(config)
    optional = tuple(r for r in registrations(config, include_optional=True) if r.optional)

    steps: list[str] = [
        f"sincelast {__version__} install plan for {path_key(project_dir)}",
        "NOTHING BELOW IS WRITTEN FOR YOU. This command only prints; your settings file is "
        "yours, and a tool that edits it silently has already broken the promise it sells.",
        "",
        f"1. Open or create {target}",
        "2. Merge the settings printed above into it (keep any hooks you already have -- entries "
        "are a list per event).",
        "",
        "3. Trust the directory ONCE, interactively:",
        f"     cd {project} && claude",
        "   and accept the trust prompt. Hooks do not run in an untrusted directory, and "
        "`claude -p` skips the trust dialog entirely -- so a project you have only ever used "
        "headlessly will run no hooks and tell you nothing.",
        "",
        "4. Prove it works, rather than assuming it:",
        "     sincelast doctor",
        "   Ask the agent to read any file in the project first; doctor reports what has "
        "actually fired, not what the config says.",
        "",
        "Why each hook is asked for:",
    ]
    steps.extend(_describe(reg) for reg in default)
    steps.extend(
        [
            "",
            "Not installed by default:",
            *[f"  {_describe(reg).strip()} (optional)" for reg in optional],
            "",
            "Every tool matcher above is an explicit alternation. Never register one with "
            'matcher "*": it was observed producing nothing across hundreds of tool calls in '
            "a live session while other hooks in the same file fired normally.",
            "",
            "Hook failure is silent in at least four ways:",
            *[f"  - {mode}" for mode in SILENT_FAILURE_MODES],
            "",
            "Nothing here is sent anywhere. The event log is local, under "
            f"{Path(config.state_dir)}, and `sincelast reset` deletes it.",
        ]
    )
    return steps


def _describe(reg: HookRegistration) -> str:
    scope = f" [{reg.matcher}]" if reg.matcher else ""
    return f"  {reg.event}{scope}: {reg.why}"


# --------------------------------------------------------------------------- verify


def _age(then: datetime, now: datetime) -> str:
    seconds = max(0.0, (now - then).total_seconds())
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m ago"
    if seconds < 172800:
        return f"{seconds / 3600:.0f}h ago"
    return f"{seconds / 86400:.0f}d ago"


def verify_hooks(config: Config, project_dir: str) -> tuple[bool, list[str]]:
    """Prove hooks fire by observing a real event. Three outcomes, never two.

    ``not installed`` -- no sincelast command in any settings file Claude Code reads.
    ``installed but not firing`` -- registered, and no event has ever arrived; or the config
    changed after the last one did, which makes the old proof stale rather than valid.
    ``firing`` -- an event was actually observed, with when and how many.

    The middle state is the one that matters. It is the state a config-reading check reports
    as healthy, and it is the state every one of the four silent failure modes produces.
    """
    now = datetime.now(timezone.utc)
    found, problems = _scan_settings(project_dir)
    evidence = read_evidence(config, project_dir)
    notes: list[str] = []

    if not found:
        if evidence:
            notes.append(
                "REGRESSED: hooks fired for this project before (last "
                f"{evidence.get('last_seen')}) but no sincelast hook is registered in any "
                "settings file Claude Code reads now."
            )
        else:
            notes.append(
                "NOT INSTALLED: no sincelast hook found in "
                + ", ".join(str(p) for p in settings_files(project_dir))
            )
        notes.extend(problems)
        notes.append("Run `sincelast install` for the steps.")
        return False, notes

    where = ", ".join(sorted({str(reg.path) for reg in found}))
    events_registered = sorted({reg.event for reg in found})
    notes.append(f"INSTALLED: {len(found)} hook(s) in {where} for {', '.join(events_registered)}")
    notes.extend(problems)

    missing = _missing_from(found, config)
    if missing:
        notes.append(
            f"OUT OF DATE: these hooks are from an older version and do not cover "
            f"{'; '.join(missing)}. Without that, check can hold an agent's own edits against it "
            "and cannot name who wrote a file. Run `sincelast install` and replace the old "
            "sincelast entries with the block it prints."
        )
        return False, notes

    if not evidence:
        notes.append(
            "NOT FIRING: no hook has ever been observed for this project. Registration is "
            "not evidence -- hook failure is silent in at least four ways:"
        )
        notes.extend(f"  - {mode}" for mode in SILENT_FAILURE_MODES)
        notes.append(
            "Ask an agent in this directory to read one file, then run doctor again. If it "
            "still reports nothing, the directory has almost certainly never been trusted "
            "interactively."
        )
        return False, notes

    last_seen = evidence.get("last_seen")
    parsed = None
    if isinstance(last_seen, str):
        try:
            parsed = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
    if parsed is None:
        notes.append(
            f"UNPROVEN: evidence file at {evidence_path(config, project_dir)} is unreadable."
        )
        return False, notes
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    newest_config = max(
        (reg.path.stat().st_mtime for reg in found if reg.path.exists()),
        default=0.0,
    )
    if newest_config and datetime.fromtimestamp(newest_config, tz=timezone.utc) > parsed:
        notes.append(
            "UNPROVEN: the hook configuration changed after the last observed event "
            f"({_age(parsed, now)}), so that event proves nothing about the config running "
            "now. Trigger one tool call and re-run."
        )
        return False, notes

    seen = evidence.get("events")
    seen_map: dict[str, int] = dict(seen) if isinstance(seen, dict) else {}
    notes.append(
        f"FIRING: {evidence.get('count', 0)} event(s) observed, last "
        f"{evidence.get('last_event')} {_age(parsed, now)} ({parsed.isoformat()})"
    )
    if seen_map:
        notes.append("  by event: " + ", ".join(f"{k}={v}" for k, v in sorted(seen_map.items())))

    silent_tools = [
        event for event in events_registered if event in TOOL_EVENTS and not seen_map.get(event)
    ]
    if silent_tools and seen_map:
        notes.append(
            "NOT FIRING (partial): "
            + ", ".join(silent_tools)
            + " is registered and has never been observed, while other events in the same "
            "configuration have. That is the exact shape of the wildcard-matcher failure. "
            "If the agent has genuinely not used those tools yet, this clears itself on the "
            "next one."
        )
        return False, notes

    return _verify_read_capture(evidence, seen_map, notes)


def _missing_from(found: Sequence[_Registered], config: Config) -> list[str]:
    """The tool calls this version needs to see and the installed hooks let pass.

    Only calls that carry a tool are compared. The other events make an answer richer, not
    truer, and a user may have left them out on purpose.
    """
    missing: list[str] = []
    for needed in registrations(config):
        if needed.matcher is None:
            continue
        installed = [reg.matcher for reg in found if reg.event == needed.event]
        tools = [
            tool
            for tool in needed.matcher.split("|")
            if not any(_matches(matcher, tool) for matcher in installed)
        ]
        if tools:
            missing.append(f"{needed.event} for {', '.join(tools)}")
    return missing


def _matches(matcher: str | None, tool: str) -> bool:
    """Whether a registered matcher covers a tool. A wildcard does on paper; that it may still
    produce nothing is reported on its own, and the observed events decide."""
    if matcher is None or matcher.strip() in {"", "*", "**"}:
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except re.error:
        return False


def _verify_read_capture(
    evidence: dict[str, Any], seen_map: dict[str, int], notes: list[str]
) -> tuple[bool, list[str]]:
    """A fifth silent failure: hooks fire perfectly and no read is captured.

    Reads are the product. If none is being recorded, the coherence check has no dependencies
    to test and reports COHERENT with an empty ``degraded`` list -- a confident all-clear from
    a system that cannot see, which the thesis names as the worst output available. Every
    check above this one passes in that state, so it is checked separately.
    """
    produced = evidence.get("produced")
    counts: dict[str, int] = dict(produced) if isinstance(produced, dict) else {}

    if not evidence.get("reports_produced"):
        notes.append(
            "UNVERIFIED (reads): the hook entry point does not report what it produced, so "
            "this cannot confirm any read was captured. Pass "
            "`produced=summarise_events(events)` to record_hook_fired."
        )
        return True, notes

    incomplete = int(counts.get("observe_incomplete", 0))
    observes = int(counts.get("observe", 0))

    if observes and incomplete >= observes:
        notes.append(
            f"NOT CAPTURING READS: all {observes} observation(s) arrived without a revision, "
            "so the store refuses every one and none becomes a dependency. The check will "
            "report COHERENT because it has nothing to test. Call enrich_payload before "
            "translate_hook."
        )
        return False, notes

    if not observes and seen_map.get("PostToolUse"):
        notes.append(
            "NOT CAPTURING READS: PostToolUse has fired "
            f"{seen_map['PostToolUse']} time(s) and produced no observation. Reads are the "
            "one signal that exists nowhere else, and without them a check has no "
            "dependencies to test and reports COHERENT regardless."
        )
        return False, notes

    if observes:
        notes.append(f"CAPTURING READS: {observes} observation(s) recorded")
        if incomplete:
            notes.append(
                f"  WARNING: {incomplete} of them carried no revision and were refused by "
                "the store. enrich_payload is not being called on every payload."
            )
    return True, notes
