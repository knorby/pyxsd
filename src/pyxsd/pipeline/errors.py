"""Exceptions raised when defining or executing a processing plan."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, cast

# Resolve public annotations through the lazy package, without loading another
# pipeline submodule here.
import pyxsd.pipeline as _pipeline
from pyxsd.exceptions import PyXSDError

__all__ = [
    "AdapterExecutionError",
    "CapabilityUnavailable",
    "DestinationError",
    "PipelineExecutionError",
    "PlanDefinitionError",
    "Remediation",
    "ResourceFormatError",
    "ResourceLimitError",
    "ResourceUriError",
    "SelectionError",
]


def _required_text(value: str, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a non-empty string")
    text = str.__str__(value)
    if not text:
        raise TypeError(f"{name} must be a non-empty string")
    return text


def _optional_text(value: str | None, name: str) -> str | None:
    return None if value is None else _required_text(value, name)


def _plain_text(value: str, name: str) -> str:
    """Store an exact :class:`str` value, which may be empty."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    return str.__str__(value)


def _exception_text(exc: BaseException) -> str:
    """Format an exception without letting a failing ``__str__`` escape."""
    try:
        return str(exc)
    except Exception:
        return type(exc).__name__


def _text_tuple(values: Iterable[str], name: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, bytearray, Mapping)):
        raise TypeError(f"{name} must be an iterable of non-empty strings")
    try:
        entries = tuple(values)
    except TypeError as exc:
        raise TypeError(f"{name} must be an iterable of non-empty strings") from exc
    return tuple(_required_text(entry, name) for entry in entries)


@dataclass(frozen=True, slots=True, init=False)
class Remediation:
    """Display information for resolving a missing capability.

    The optional adapter ID identifies the provider. Capabilities, configuration
    keys, documentation links, and alternative IDs are copied into tuples.
    Empty or non-string entries and invalid field types raise :exc:`TypeError`.
    A remediation cannot install or configure anything.
    """

    summary: str
    adapter_id: str | None
    capabilities: tuple[str, ...]
    configuration_keys: tuple[str, ...]
    documentation_links: tuple[str, ...]
    alternatives: tuple[str, ...]

    def __init__(
        self,
        summary: str,
        *,
        adapter_id: str | None = None,
        capabilities: Iterable[str] = (),
        configuration_keys: Iterable[str] = (),
        documentation_links: Iterable[str] = (),
        alternatives: Iterable[str] = (),
    ) -> None:
        object.__setattr__(self, "summary", _required_text(summary, "summary"))
        object.__setattr__(self, "adapter_id", _optional_text(adapter_id, "adapter_id"))
        object.__setattr__(self, "capabilities", _text_tuple(capabilities, "capabilities"))
        object.__setattr__(
            self, "configuration_keys", _text_tuple(configuration_keys, "configuration_keys")
        )
        object.__setattr__(
            self, "documentation_links", _text_tuple(documentation_links, "documentation_links")
        )
        object.__setattr__(self, "alternatives", _text_tuple(alternatives, "alternatives"))


class CapabilityUnavailable(PyXSDError):
    """An action could not run because a declared capability was unavailable.

    ``codes`` contains the single stable ``code``. The summary, when given,
    is the exception message; otherwise the code is the message. A malformed
    field or non-exact :class:`Remediation` raises :exc:`TypeError`.
    """

    def __init__(
        self,
        code: str,
        summary: str | None = None,
        *,
        capabilities: Iterable[str] = (),
        adapter_id: str | None = None,
        remediation: Remediation | None = None,
    ) -> None:
        self.code = _required_text(code, "code")
        self.codes = (self.code,)
        self.capabilities = _text_tuple(capabilities, "capabilities")
        self.adapter_id = _optional_text(adapter_id, "adapter_id")
        if remediation is not None and type(remediation) is not Remediation:
            raise TypeError("remediation must be a Remediation or None")
        self.remediation = remediation
        super().__init__(_optional_text(summary, "summary") or self.code)


_AdapterReason = Literal["shape", "conversion", "view", "provenance", "document"]


class AdapterExecutionError(PyXSDError):
    """An adapter could not process its input or produce the required result.

    ``adapter_id`` identifies the adapter kind. ``reason`` is ``"shape"`` for
    an incompatible shape, ``"conversion"`` for a failed conversion,
    ``"view"`` for a missing or incompatible view, ``"provenance"`` for an
    incorrectly derived document, or ``"document"`` when the executed input
    is not the document a plan was compiled for. Other reasons raise
    :exc:`ValueError`.
    A native failure is retained as ``__cause__`` when available.
    """

    reason: _AdapterReason

    def __init__(self, message: str, *, adapter_id: str, reason: _AdapterReason) -> None:
        from pyxsd.pipeline.values import _nonempty_string

        adapter_id = _nonempty_string(adapter_id, "adapter_id")
        checked_reason = str.__str__(reason) if isinstance(reason, str) else None
        if checked_reason not in ("shape", "conversion", "view", "provenance", "document"):
            raise ValueError(
                "reason must be 'shape', 'conversion', 'view', 'provenance', or 'document'"
            )
        super().__init__(message)
        self.adapter_id = adapter_id
        self.reason = cast(_AdapterReason, checked_reason)


class PipelineExecutionError(PyXSDError):
    """An action failed operationally after some actions completed.

    ``action_id`` names the failing action. ``partial_result`` is the result
    assembled from actions that completed or were recorded before the failure,
    ``cause`` is the original adapter exception, and ``remediation`` is the
    cause's remediation when the cause is a :class:`CapabilityUnavailable`
    carrying one. The message names both the action and the cause. A malformed
    field raises :exc:`TypeError`.
    """

    def __init__(
        self,
        action_id: str,
        partial_result: _pipeline.PipelineResult,
        cause: BaseException,
        remediation: Remediation | None = None,
    ) -> None:
        from pyxsd.pipeline.results import PipelineResult

        action_id = _required_text(action_id, "action_id")
        if type(partial_result) is not PipelineResult:
            raise TypeError("partial_result must be a PipelineResult")
        if not isinstance(cause, BaseException):
            raise TypeError("cause must be a BaseException")
        if remediation is not None and type(remediation) is not Remediation:
            raise TypeError("remediation must be a Remediation or None")
        super().__init__(f"action {action_id!r} failed: {_exception_text(cause)}")
        self.action_id = action_id
        self.partial_result = partial_result
        self.cause = cause
        self.remediation = remediation


class DestinationError(PipelineExecutionError):
    """Caller destinations do not match the plan's sink keys.

    Raised during preflight, before any action has run. The partial result
    contains the original document and no action records.
    """


class PlanDefinitionError(PyXSDError):
    """A processing plan violates a node or graph definition rule."""


class ResourceFormatError(PyXSDError):
    """A resource's format does not support the requested view."""


class ResourceLimitError(PyXSDError):
    """Admitting resources would exceed a resource bag limit."""


class ResourceUriError(PyXSDError):
    """A logical resource URI is invalid, duplicated, or collides with another URI."""


_SELECTION_REASONS = ("compile", "namespace", "empty", "cardinality")


class SelectionError(PyXSDError):
    """An XPath selector failed to compile or violated a selection contract.

    ``reason`` must be one of ``"compile"``, ``"namespace"``, ``"empty"``, or
    ``"cardinality"``; another value raises :exc:`ValueError`. ``expression``
    is the selector's source text as a plain :class:`str`; the empty string is
    accepted as the faithful record of a source that failed to compile, and a
    non-string value raises :exc:`TypeError`. ``action_id`` names the
    evaluation-time action (``None`` at compile time). ``expected`` is the
    cardinality literal and ``actual`` the selected item count when the
    cardinality rule failed; both optional fields are ``None`` or a
    non-empty string, and ``actual`` is ``None`` or an exact non-negative
    integer. Stored strings are plain :class:`str` values. A compile-time
    failure keeps the engine's exception as ``__cause__``.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        expression: str,
        action_id: str | None = None,
        expected: str | None = None,
        actual: int | None = None,
    ) -> None:
        super().__init__(message)
        checked_reason = str.__str__(reason) if isinstance(reason, str) else None
        if checked_reason not in _SELECTION_REASONS:
            choices = ", ".join(repr(choice) for choice in _SELECTION_REASONS)
            raise ValueError(f"reason must be one of {choices}; got {reason!r}")
        self.reason = checked_reason
        self.expression = _plain_text(expression, "expression")
        self.action_id = _optional_text(action_id, "action_id")
        self.expected = _optional_text(expected, "expected")
        if actual is None:
            self.actual = None
        elif type(actual) is not int:
            raise TypeError("actual must be a non-negative integer or None")
        elif actual < 0:
            raise ValueError("actual must be a non-negative integer or None")
        else:
            self.actual = int.__int__(actual)
