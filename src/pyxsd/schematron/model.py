"""Native Schematron validation report and message value model.

The native model is the stable surface between the rule driver, the message
expander, and the serializers.  Validation returns one immutable
:class:`SchematronReport` whose outcomes are produced in document, pattern,
rule, and check order.  Active patterns and fired rules are retained even when
they produce no outcome, because a report describes what the schema did, not
only what failed.

The message classes are data containers.  Task 7 only records the compiled
definition of a failed assertion or successful report; evaluating message,
diagnostic, and property content into these parts belongs to the later message
stage.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pyxsd.locations import IssueLocation
from pyxsd.schematron.ir import CompiledSchema
from pyxsd.xdm.nodes import XdmNode

__all__ = [
    "ActivePattern",
    "FiredRule",
    "MessagePart",
    "OutcomeKind",
    "SchematronMessage",
    "SchematronOutcome",
    "SchematronReport",
]

#: The two outcome kinds the base driver produces.
OutcomeKind = Literal["failed_assert", "successful_report"]


@dataclass(frozen=True, slots=True)
class MessagePart:
    """One evaluated component of a native Schematron message.

    ``text`` is the component's flattened string value.  ``nodes`` retains the
    XDM nodes a ``value-of`` or ``name`` selected, in selection order.
    ``name``, ``attributes``, and ``children`` describe one markup element;
    literal text has no nodes or markup.  A later message stage evaluates the
    compiled parts into this model; the rule driver never invents content.
    """

    text: str
    nodes: tuple[XdmNode, ...] = ()
    name: str | None = None
    attributes: tuple[tuple[str, str], ...] = ()
    children: tuple[MessagePart, ...] = ()


@dataclass(frozen=True, slots=True)
class SchematronMessage:
    """One check, diagnostic, or property message as native structured parts."""

    parts: tuple[MessagePart, ...]


@dataclass(frozen=True, slots=True)
class ActivePattern:
    """One pattern that was active for one document.

    ``pattern_id`` is ``None`` for an identifier-less pattern, which can only
    be active when no phase restricts the pattern set.  ``origin`` is the
    pattern's schema occurrence, and ``document_uri`` is the URI of the
    instance document the pattern applied to, when it has one.
    """

    pattern_id: str | None
    origin: IssueLocation | None
    document_uri: str | None


@dataclass(frozen=True, slots=True)
class FiredRule:
    """One rule that matched one context node in one pattern.

    A fired rule is retained even when every check passed or produced no
    report.  ``context`` is the matched instance node; node identity, not a
    path string, distinguishes repeated firings.
    """

    pattern_id: str | None
    rule_id: str | None
    context: XdmNode
    origin: IssueLocation | None
    document_uri: str | None


@dataclass(frozen=True, slots=True)
class SchematronOutcome:
    """One failed assertion or successful report.

    ``kind`` distinguishes an ``assert`` whose effective boolean value was
    false from a ``report`` whose effective boolean value was true.  ``test``
    is the compiled test's source text, ``context`` the rule's matched node,
    and the identifiers name the producing pattern, rule, and check.  ``origin``
    is the check's schema occurrence and ``document_uri`` the instance
    document's URI.  ``message`` is filled by the later message stage.
    """

    kind: OutcomeKind
    test: str
    context: XdmNode
    pattern_id: str | None
    rule_id: str | None
    check_id: str | None
    origin: IssueLocation | None
    document_uri: str | None
    message: SchematronMessage | None = None


@dataclass(frozen=True, slots=True)
class SchematronReport:
    """The immutable result of one native validation.

    ``schema`` and ``instance`` are the inputs the report describes; they are
    excluded from equality and repr so a report compares by its own findings.
    ``phase`` is the phase selector the caller supplied.  Outcomes retain
    production order.  ``is_valid`` is true exactly when no assertion failed:
    successful reports never invalidate an instance.
    """

    schema: CompiledSchema = field(repr=False, compare=False)
    instance: XdmNode = field(repr=False, compare=False)
    phase: str | None
    active_patterns: tuple[ActivePattern, ...]
    fired_rules: tuple[FiredRule, ...]
    outcomes: tuple[SchematronOutcome, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "active_patterns", tuple(self.active_patterns))
        object.__setattr__(self, "fired_rules", tuple(self.fired_rules))
        object.__setattr__(self, "outcomes", tuple(self.outcomes))

    @property
    def failed_assertions(self) -> tuple[SchematronOutcome, ...]:
        """Outcomes produced by assertions whose test was false."""
        return tuple(outcome for outcome in self.outcomes if outcome.kind == "failed_assert")

    @property
    def successful_reports(self) -> tuple[SchematronOutcome, ...]:
        """Outcomes produced by reports whose test was true."""
        return tuple(outcome for outcome in self.outcomes if outcome.kind == "successful_report")

    @property
    def is_valid(self) -> bool:
        """Whether the instance has no failed assertion."""
        return not self.failed_assertions
