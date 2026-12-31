"""Immutable records for CSS syntax inspection results."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CssIssue:
    """A recoverable CSS syntax diagnostic at a one-based position."""

    code: str
    message: str
    line: int
    column: int


@dataclass(frozen=True, slots=True)
class Declaration:
    """One parsed CSS declaration.

    ``name`` keeps its original spelling and case; ``value`` is the
    serialized component-value sequence without ``!important`` (which is
    reported separately in ``important``). ``line`` and ``column`` point to
    the start of the property name.
    """

    name: str
    value: str
    important: bool
    line: int
    column: int


@dataclass(frozen=True, slots=True)
class DeclarationList:
    """Result of inspecting a CSS declaration list.

    ``source`` is the exact input string, kept unmodified alongside parsed
    ``declarations`` (duplicates preserved, in order) and ``issues``.
    """

    source: str
    declarations: tuple[Declaration, ...]
    issues: tuple[CssIssue, ...]
