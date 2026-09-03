"""Errors. Layers degrade rather than raise: a coherence daemon that dies takes the safety
property with it, so an unreachable store becomes a `degraded` reason on the check."""

from __future__ import annotations


class SincelastError(Exception):
    """Base for everything raised deliberately."""


class ContractError(SincelastError):
    """A layer produced something the shared model forbids. Always a bug here."""


class StoreUnavailable(SincelastError):
    """The event store cannot be reached. Surfaced as a degraded check, never a crash."""


class ProviderUnsupported(SincelastError):
    """A provider has no surface for what was asked. A declared capability of False."""


class GitUnavailable(SincelastError):
    """Git could not be read: not a repository, binary missing, or the time budget for a
    scan was exhausted.

    Raised rather than returning an empty change list, because "nothing changed" and "we
    could not look" must never be the same value. Callers turn this into a
    ``CoherenceCheck.degraded`` reason -- a confident COHERENT from a system that could not
    see is the worst output this project can produce.
    """


class GitWriteRefused(ContractError):
    """A git invocation that is not on the read-only allowlist was attempted.

    Always a bug here. It exists so a dynamically-built write command is stopped at runtime,
    which is the case a source-level grep cannot see.
    """
