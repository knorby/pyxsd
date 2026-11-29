"""Native Schematron rule driver over immutable compiled definitions.

One call opens one :class:`~pyxsd.xslt.expression_host.XsltExpressionSession`
on the compiled schema's host, so every matcher, ``current()`` focus, loaded
document, and execution budget belongs to that validation alone.  Variables
are evaluated in lexical order: schema-level declarations, then the selected
phase's declarations, then every pattern's declarations in schema order, then
the matched rule's declarations at the matched node.  Pattern variables are
global for reference compatibility, so even a pattern inactive under the
selected phase is evaluated.

Candidates are traversed explicitly rather than through an XPath query: the
supplied document or subtree node, every element, every attribute of those
elements, and every text, comment, and processing-instruction child.  An
attribute is a candidate of its own and is never treated as an element child.
For each pattern, the first matching rule in lexical order wins at a node;
different patterns fire independently at the same node.

A false assertion emits a ``failed_assert`` outcome and a true report emits a
``successful_report`` outcome.  Successful reports never invalidate an
instance.  A dynamic evaluation error aborts validation as a
:class:`~pyxsd.schematron.errors.SchematronEvaluationError` with the producing
schema occurrence, the instance occurrence, and the original error and code
preserved; no report is returned.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import NoReturn, cast

from pyxsd.locations import IssueLocation
from pyxsd.resource_policy import ResourcePolicy
from pyxsd.schematron.errors import SchematronEvaluationError
from pyxsd.schematron.ir import (
    CompiledCheck,
    CompiledLet,
    CompiledPattern,
    CompiledRule,
    CompiledSchema,
)
from pyxsd.schematron.limits import SchematronBudgetCounter, SchematronValidationLimits
from pyxsd.schematron.model import (
    ActivePattern,
    FiredRule,
    OutcomeKind,
    SchematronOutcome,
    SchematronReport,
)
from pyxsd.xdm import XdmSequence
from pyxsd.xdm.legacy import ResultTreeFragment
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xslt.errors import XsltError
from pyxsd.xslt.expression_host import XsltExpressionSession
from pyxsd.xslt.runtime.builder import build_result_tree

__all__ = ["validate_xdm"]


def validate_xdm(
    schema: CompiledSchema,
    instance: XdmDocument | XdmNode,
    *,
    phase: str | None = None,
    resource_policy: ResourcePolicy | None = None,
    limits: SchematronValidationLimits | None = None,
) -> SchematronReport:
    """Validate one XDM instance against a compiled Schematron schema.

    ``instance`` may be a document or any node inside one.  A document is
    traversed from its document node; a supplied node bounds traversal to that
    node's subtree, while rule contexts still see the node's original
    ancestry and tree.  Schema, phase, and pattern variables evaluate at
    ``instance`` itself, so they use the supplied root; rule variables evaluate
    at each matched node.

    ``phase`` selects the active patterns.  ``None`` and ``#DEFAULT`` use the
    schema's ``defaultPhase`` when one is declared and otherwise activate every
    pattern; ``#ALL`` activates every pattern; any other value names a declared
    phase and raises :class:`~pyxsd.schematron.errors.SchematronEvaluationError`
    when no such phase exists.  A selected phase contributes its own variables;
    ``#ALL`` and an unrestricted default contribute none.

    ``resource_policy`` authorizes documents this validation loads.
    ``limits.max_outcomes`` bounds retained outcomes as they are produced, and
    ``limits.execution`` bounds the expression host's work.  An exhausted
    ``max_outcomes`` raises
    :class:`~pyxsd.schematron.errors.SchematronLimitError`; it is not an
    instance verdict.
    """
    if not isinstance(schema, CompiledSchema):
        raise TypeError("schema must be a CompiledSchema")
    if not isinstance(instance, XdmNode):
        raise TypeError("instance must be an XdmDocument or XdmNode")
    if limits is None:
        limits = SchematronValidationLimits()
    elif not isinstance(limits, SchematronValidationLimits):
        raise TypeError("limits must be a SchematronValidationLimits value or None")
    primary = instance if isinstance(instance, XdmDocument) else instance.document
    session = schema.host.session(
        primary,
        resource_policy=resource_policy,
        limits=limits.execution,
    )
    counter = SchematronBudgetCounter("validate", limits)
    selected_patterns, phase_lets = _phase_selection(schema, phase)

    variables: dict[str, XdmSequence] = {}
    _evaluate_lets(schema, session, schema.root_lets, instance, variables)
    _evaluate_lets(schema, session, phase_lets, instance, variables)
    for pattern in schema.patterns:
        _evaluate_lets(schema, session, pattern.lets, instance, variables, pattern=pattern)

    if selected_patterns is None:
        active = schema.patterns
    else:
        wanted = set(selected_patterns)
        active = tuple(pattern for pattern in schema.patterns if pattern.id in wanted)
    document_uri = primary.document_uri
    active_patterns = tuple(
        ActivePattern(pattern_id=pattern.id, origin=pattern.origin, document_uri=document_uri)
        for pattern in active
    )

    fired_rules: list[FiredRule] = []
    outcomes: list[SchematronOutcome] = []
    for candidate in _candidates(instance):
        for pattern in active:
            rule = _matching_rule(session, pattern, candidate, variables)
            if rule is None:
                continue
            fired_rules.append(
                FiredRule(
                    pattern_id=pattern.id,
                    rule_id=rule.id,
                    context=candidate,
                    origin=rule.origin,
                    document_uri=document_uri,
                )
            )
            rule_variables = dict(variables)
            _evaluate_lets(
                schema,
                session,
                rule.lets,
                candidate,
                rule_variables,
                pattern=pattern,
                rule=rule,
            )
            for check in rule.checks:
                outcome = _check_outcome(
                    session,
                    check,
                    candidate,
                    rule_variables,
                    pattern,
                    rule,
                    document_uri,
                )
                if outcome is None:
                    continue
                counter.consume("max_outcomes")
                outcomes.append(outcome)

    return SchematronReport(
        schema=schema,
        instance=instance,
        phase=phase,
        active_patterns=active_patterns,
        fired_rules=tuple(fired_rules),
        outcomes=tuple(outcomes),
    )


def _phase_selection(
    schema: CompiledSchema, phase: str | None
) -> tuple[tuple[str, ...] | None, tuple[CompiledLet, ...]]:
    """Return the selected pattern identifiers and phase variables.

    ``None`` as the identifier table means every pattern is active.  A phase
    that is not selected contributes no variables; ``#ALL`` and a default with
    no ``defaultPhase`` therefore leave every phase variable unbound.
    """
    if phase is None or phase == "#DEFAULT":
        name = schema.default_phase
        if name is None:
            return None, ()
        selected = schema.phases[name]
        return selected.patterns, selected.lets
    if phase == "#ALL":
        return None, ()
    named = schema.phases.get(phase)
    if named is None:
        raise SchematronEvaluationError(f"unknown Schematron phase {phase!r}")
    return named.patterns, named.lets


def _evaluate_lets(
    schema: CompiledSchema,
    session: XsltExpressionSession,
    lets: tuple[CompiledLet, ...],
    context: XdmNode,
    variables: dict[str, XdmSequence],
    *,
    pattern: CompiledPattern | None = None,
    rule: CompiledRule | None = None,
) -> None:
    """Evaluate *lets* in order, extending *variables* with each value."""
    for let in lets:
        if let.value is not None:
            try:
                value = session.evaluate(let.value, context=context, variables=variables)
            except XsltError as error:
                _raise_evaluation(
                    "let",
                    context,
                    error,
                    origin=let.origin,
                    pattern=pattern,
                    rule=rule,
                )
        else:
            value = _content_value(schema, let)
        variables[let.name] = value


def _content_value(schema: CompiledSchema, let: CompiledLet) -> XdmSequence:
    """Build one element-content variable's value for this validation.

    XSLT 1.0 binds element content as a result tree fragment; XSLT 2.0 and 3.0
    bind a document node.  The declaration's children are copied into a new
    tree, so top-level text, elements, comments, and processing instructions
    all survive and evaluation never mutates the compiled schema or its source.
    """
    parent = cast(XdmNode, let.content[0].element.parent)
    document = build_result_tree(parent.children, base_uri=let.content[0].base_uri)
    if schema.xslt_version == "1.0":
        return (ResultTreeFragment(document),)
    return (document,)


def _candidates(node: XdmNode) -> Iterator[XdmNode]:
    """Yield *node* and every traversable candidate in document order.

    Attributes follow their element and precede its children.  Namespace nodes
    are not candidates, and an attribute is never yielded as an element child.
    """
    yield node
    if node.kind is NodeKind.ELEMENT:
        yield from node.attributes
    for child in node.children:
        yield from _candidates(child)


def _matching_rule(
    session: XsltExpressionSession,
    pattern: CompiledPattern,
    candidate: XdmNode,
    variables: dict[str, XdmSequence],
) -> CompiledRule | None:
    """Return the first rule in *pattern* that matches *candidate*.

    Rule contexts see global, phase, and pattern variables but not any rule's
    own variables.  Pattern matching follows XSLT's matching rule that a
    dynamic predicate error is a non-match; an unbound scope variable and an
    execution-budget alarm escape the matcher, so they are reported as
    operational validation failures with the rule's provenance.
    """
    for rule in pattern.rules:
        try:
            matched = session.matches(rule.context, candidate=candidate, variables=variables)
        except XsltError as error:
            _raise_evaluation(
                "context",
                candidate,
                error,
                origin=rule.origin,
                pattern=pattern,
                rule=rule,
            )
        if matched:
            return rule
    return None


def _check_outcome(
    session: XsltExpressionSession,
    check: CompiledCheck,
    context: XdmNode,
    variables: dict[str, XdmSequence],
    pattern: CompiledPattern,
    rule: CompiledRule,
    document_uri: str | None,
) -> SchematronOutcome | None:
    """Emit an outcome when *check* fails an assertion or succeeds a report."""
    try:
        holds = session.ebv(check.test, context=context, variables=variables)
    except XsltError as error:
        _raise_evaluation(
            "check", context, error, origin=check.origin, pattern=pattern, rule=rule, check=check
        )
    if check.kind == "assert":
        if holds:
            return None
        kind: OutcomeKind = "failed_assert"
    else:
        if not holds:
            return None
        kind = "successful_report"
    return SchematronOutcome(
        kind=kind,
        test=check.test.source,
        context=context,
        pattern_id=pattern.id,
        rule_id=rule.id,
        check_id=check.id,
        origin=check.origin,
        document_uri=document_uri,
    )


def _raise_evaluation(
    stage: str,
    context: XdmNode,
    error: XsltError,
    *,
    origin: IssueLocation | None,
    pattern: CompiledPattern | None = None,
    rule: CompiledRule | None = None,
    check: CompiledCheck | None = None,
) -> NoReturn:
    """Raise one operational validation error with full provenance."""
    pattern_id = None if pattern is None else pattern.id
    rule_id = None if rule is None else rule.id
    check_id = None if check is None else check.id
    location = context.source_location()
    message = (
        f"dynamic error during {stage} for pattern {pattern_id!r}, "
        f"rule {rule_id!r}, check {check_id!r} at {_describe_location(location)}: {error}"
    )
    raise SchematronEvaluationError(
        message,
        location=location,
        schema_location=origin,
        pattern_id=pattern_id,
        rule_id=rule_id,
        check_id=check_id,
        code=error.code,
        cause=error,
        stage=stage,
    ) from error


def _describe_location(location: IssueLocation | None) -> str:
    """Render one instance occurrence for an evaluation error message."""
    if location is None:
        return "the instance root"
    path = "/".join(f"{step.name}[{step.index}]" for step in location.path)
    attribute = "" if location.attribute is None else f"/@{location.attribute}"
    return f"{location.source}#{path}{attribute}"
