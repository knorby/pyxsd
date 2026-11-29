"""Native Schematron validation report and message value model.

The native model is the stable surface between the rule driver, the message
expander, and the serializers.  Validation returns one immutable
:class:`SchematronReport`.  Original-instance outcomes are produced in
candidate-major order: every active pattern attempts a candidate before the next
candidate, and each fired rule emits its checks in authored order.  Outcomes
from a pattern's subordinate documents follow that original traversal, grouped
by pattern and then by the documents query's order.  Active patterns and fired
rules are retained even when they produce no outcome, because a report describes
what the schema did, not only what failed.

The message classes are data containers.  The message stage fills them from a
check's compiled message, its diagnostics, and its properties; serializers read
the parts and their flattened text without reparsing anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pyxsd.locations import IssueLocation
from pyxsd.schematron.ir import CompiledSchema
from pyxsd.xdm.nodes import XdmNode

__all__ = [
    "ActivePattern",
    "DiagnosticMessage",
    "FiredRule",
    "MessagePart",
    "OutcomeKind",
    "PropertyMessage",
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
    literal text has no nodes or markup.  The rule driver's message expansion
    fills this model by evaluating compiled parts at the rule focus; serializers
    read the parts and never reparse or invent content.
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

    def __post_init__(self) -> None:
        object.__setattr__(self, "parts", tuple(self.parts))

    @property
    def text(self) -> str:
        """The flattened string value of every part, in authored order."""
        return "".join(part.text for part in self.parts)


@dataclass(frozen=True, slots=True)
class DiagnosticMessage:
    """One reusable diagnostic resolved for an outcome.

    ``id`` is the authored diagnostic identifier and ``message`` its evaluated
    parts.  ``origin`` is the diagnostic's schema occurrence; ``language`` and
    ``role`` are the diagnostic's own metadata, never the referencing check's.
    """

    id: str
    message: SchematronMessage
    origin: IssueLocation | None
    language: str | None
    role: str | None


@dataclass(frozen=True, slots=True)
class PropertyMessage:
    """One reusable property resolved for an outcome.

    A property carries a ``scheme`` in addition to the diagnostic metadata, and
    its message may name the context node.
    """

    id: str
    message: SchematronMessage
    origin: IssueLocation | None
    language: str | None
    role: str | None
    scheme: str | None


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
    is the compiled test's source text and ``context`` the rule's matched node.
    ``subjects`` holds the subject nodes in selection order: the rule context
    when neither the check nor the rule declares a subject, an empty tuple for
    an explicitly empty selection, and every selected node otherwise.
    ``primary_subject`` is the first selected subject, or the rule context when
    the selection is empty; serializers use it for the generic location without
    dropping the remaining subjects.

    ``message`` is the check's evaluated message, and ``diagnostics`` and
    ``properties`` are its referenced reusable messages in authored reference
    order.  ``flags`` is the check's flag token list, inherited from the rule
    when the check declares none.  ``language``, ``role``, ``see``, ``fpi``,
    and ``icon`` are retained verbatim; no severity is inferred from a flag.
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
    subjects: tuple[XdmNode, ...] = ()
    diagnostics: tuple[DiagnosticMessage, ...] = ()
    properties: tuple[PropertyMessage, ...] = ()
    flags: tuple[str, ...] = ()
    language: str | None = None
    role: str | None = None
    see: str | None = None
    fpi: str | None = None
    icon: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "subjects", tuple(self.subjects))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "properties", tuple(self.properties))
        object.__setattr__(self, "flags", tuple(self.flags))

    @property
    def primary_subject(self) -> XdmNode:
        """The first subject, or the rule context when none was selected."""
        return self.subjects[0] if self.subjects else self.context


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
