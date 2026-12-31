"""Immutable records for CSS syntax inspection results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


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
    ``declarations`` (duplicates preserved, in order) and ``issues`` sorted by
    source position. ``issues`` includes both unrecoverable list items and
    component-value token errors nested inside kept declarations' values.
    """

    source: str
    declarations: tuple[Declaration, ...]
    issues: tuple[CssIssue, ...]


@dataclass(frozen=True, slots=True)
class Rule:
    """One top-level CSS stylesheet rule.

    ``name`` is the lowercased at-rule keyword (without ``@``) for at-rules
    and ``None`` for qualified rules. ``prelude`` is the serialized prelude
    tokens. ``content`` is the serialized interior of the ``{}`` block, or
    ``None`` for an at-rule without a block; an empty block serializes to
    ``""``. ``line`` and ``column`` are one-based positions of the rule.
    """

    kind: Literal["qualified-rule", "at-rule"]
    name: str | None
    prelude: str
    content: str | None
    line: int
    column: int


@dataclass(frozen=True, slots=True)
class Reference:
    """A literal ``@import`` target or ``url(...)`` value in a stylesheet.

    ``href`` is the CSS-decoded value as written, without base-URL
    resolution. ``line`` and ``column`` point to the URL or string token.
    """

    kind: Literal["import", "url"]
    href: str
    line: int
    column: int


@dataclass(frozen=True, slots=True)
class Stylesheet:
    """Result of inspecting a CSS stylesheet.

    ``source`` is the exact input (text or bytes). ``encoding`` is the web
    encoding name chosen for byte input, or ``None`` for text input.
    ``references`` are reported in document order without deduplication;
    ``issues`` are reported in source-position order.
    """

    source: str | bytes
    encoding: str | None
    rules: tuple[Rule, ...]
    references: tuple[Reference, ...]
    issues: tuple[CssIssue, ...]
