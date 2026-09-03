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
