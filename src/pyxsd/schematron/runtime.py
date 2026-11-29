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
instance.  Each outcome retains its evaluated message, subjects, diagnostics,
properties, flag tokens, and link metadata; message and subject expressions
run through the same session, focus, and rule variables as the check.

A pattern with ``@documents`` evaluates that query once at the supplied
original instance root, loads each allowed subordinate document through the
session's resource registry, and runs that pattern independently over the
original instance and every subordinate document.  Active patterns, fired
rules, and outcomes retain the identity of the document they describe and the
ordinal of the pattern that produced them, so a serializer pairs records by
pattern occurrence rather than by an optional authored identifier.

A dynamic evaluation error, an unusable subject or document value, and a
denied subordinate document abort validation as an operational error with the
producing schema occurrence and the original failure preserved; no report is
returned. A resource policy's refusal of a ``doc()``/``document()`` read is
such a denial wherever the expression runs: a variable, a rule context, a
check, a subject, the documents query, or a message. Only the admission of a
raw instance keeps the bare :class:`~pyxsd.resource_policy.ResourcePolicyError`.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import NoReturn, cast

from pyxsd.locations import IssueLocation
from pyxsd.resource_policy import ResourcePolicy, ResourcePolicyError
from pyxsd.schematron.errors import SchematronEvaluationError, SchematronLimitError
from pyxsd.schematron.ir import (
    CompiledCheck,
    CompiledLet,
    CompiledPattern,
    CompiledRule,
    CompiledSchema,
)
from pyxsd.schematron.limits import SchematronBudgetCounter, SchematronValidationLimits
from pyxsd.schematron.messages import (
    MessageExpansionError,
    evaluate_message,
    resolve_diagnostics,
    resolve_properties,
)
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
from pyxsd.xslt.errors import IMPLEMENTATION_BUDGET_CODE, XsltDynamicError, XsltError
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

    A pattern's ``documents`` query is evaluated at ``instance``, the supplied
    original instance root, with the pattern's variables; every relative
    reference resolves against the primary document's base URI.  The pattern is
    then executed over the original instance and each distinct subordinate
    document.

    ``resource_policy`` authorizes documents this validation loads; a schema's
    compile-time policy is never reused, so ``None`` reaches only local files.
    ``limits.max_outcomes`` bounds retained outcomes as they are produced, and
    ``limits.execution`` bounds the shared expression host's work.
    ``max_steps`` also charges this driver's candidate, rule, test, and
    variable work, and ``max_documents`` counts every admitted subordinate
    load. An exhausted execution budget raises
    :class:`~pyxsd.schematron.errors.SchematronLimitError` with the exhausted
    field; it is not an instance verdict.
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
        inherit_policy=False,
    )
    counter = SchematronBudgetCounter("validate", limits)
    try:
        return _validate(schema, instance, primary, session, counter, phase)
    except (SchematronEvaluationError, XsltDynamicError) as error:
        exhausted = session.budget_exhaustion()
        if _execution_alarm(error) is not None and exhausted is not None:
            field, configured, observed = exhausted
            raise SchematronLimitError("validate", field, configured, observed) from error
        raise


def _validate(
    schema: CompiledSchema,
    instance: XdmDocument | XdmNode,
    primary: XdmDocument,
    session: XsltExpressionSession,
    counter: SchematronBudgetCounter,
    phase: str | None,
) -> SchematronReport:
    """Run one validation over an open session and its shared budget."""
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
    ordinals = {id(pattern): ordinal for ordinal, pattern in enumerate(schema.patterns)}

    # Load every subordinate document before producing outcomes, so a denied
    # or unusable reference can never leave an earlier outcome as a verdict.
    documents_by_pattern = tuple(
        (pattern, _subordinate_documents(session, pattern, primary, instance, variables))
        for pattern in active
    )
    active_patterns_list: list[ActivePattern] = []
    for pattern, documents in documents_by_pattern:
        # The pattern runs over the original document and each subordinate one.
        applied = (document_uri, *(document.document_uri for document in documents))
        for applied_to in applied:
            active_patterns_list.append(
                ActivePattern(
                    pattern_id=pattern.id,
                    origin=pattern.origin,
                    document_uri=applied_to,
                    pattern_ordinal=ordinals[id(pattern)],
                )
            )
    active_patterns = tuple(active_patterns_list)

    fired_rules: list[FiredRule] = []
    outcomes: list[SchematronOutcome] = []
    for candidate in _candidates(instance):
        for pattern in active:
            _scan_candidate(
                schema,
                session,
                pattern,
                ordinals[id(pattern)],
                candidate,
                variables,
                document_uri,
                counter,
                fired_rules,
                outcomes,
            )

    for pattern, documents in documents_by_pattern:
        for document in documents:
            for candidate in _candidates(document):
                _scan_candidate(
                    schema,
                    session,
                    pattern,
                    ordinals[id(pattern)],
                    candidate,
                    variables,
                    document.document_uri,
                    counter,
                    fired_rules,
                    outcomes,
                )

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
        raise SchematronEvaluationError(f"unknown Schematron phase {phase!r}", stage="phase")
    return named.patterns, named.lets


def _execution_alarm(error: BaseException) -> XsltDynamicError | None:
    """Return the execution-budget alarm behind *error*, when one is present.

    A driver charge raises the alarm directly; engine work inside an
    expression or document load is first wrapped as an operational error with
    the alarm as its cause.
    """
    if isinstance(error, XsltDynamicError) and error.code == IMPLEMENTATION_BUDGET_CODE:
        return error
    cause = getattr(error, "cause", None)
    if isinstance(cause, XsltDynamicError) and cause.code == IMPLEMENTATION_BUDGET_CODE:
        return cause
    return None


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
        session.take_step()
        if let.value is not None:
            try:
                value = session.evaluate(let.value, context=context, variables=variables)
            except (XsltError, ResourcePolicyError) as error:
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


def _subordinate_documents(
    session: XsltExpressionSession,
    pattern: CompiledPattern,
    primary: XdmDocument,
    root: XdmNode,
    variables: dict[str, XdmSequence],
) -> tuple[XdmDocument, ...]:
    """Load the distinct subordinate documents of one pattern.

    The query runs at the supplied original instance root, not at the
    containing document, so a subtree's context attributes select the same
    documents its variables were evaluated against.  Relative references
    resolve against the primary document's base URI, and the primary document
    is never treated as its own subordinate.
    """
    expression = pattern.documents
    if expression is None:
        return ()
    try:
        references = session.evaluate(expression, context=root, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
        _raise_evaluation("documents", root, error, origin=pattern.origin, pattern=pattern)
    documents: list[XdmDocument] = []
    seen: set[int] = set()
    for item in references:
        uri = getattr(item, "string_value", None)
        if not isinstance(uri, str):
            _raise_operation(
                "documents",
                root,
                None,
                origin=pattern.origin,
                pattern=pattern,
                detail="a documents value must be an IRI",
            )
        try:
            document = session.load_document(uri, base_uri=primary.base_uri)
        except XsltError as error:
            _raise_evaluation("documents", root, error, origin=pattern.origin, pattern=pattern)
        except ResourcePolicyError as error:
            _raise_operation(
                "documents",
                root,
                error,
                origin=pattern.origin,
                pattern=pattern,
            )
        if document is primary or id(document) in seen:
            continue
        seen.add(id(document))
        documents.append(document)
    return tuple(documents)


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
    execution-budget alarm escape the matcher, and so does a resource policy's
    refusal of a document a predicate loads. Each is reported as an
    operational validation failure with the rule's provenance.
    """
    for rule in pattern.rules:
        session.take_step()
        try:
            matched = session.matches(rule.context, candidate=candidate, variables=variables)
        except (XsltError, ResourcePolicyError) as error:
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


def _scan_candidate(
    schema: CompiledSchema,
    session: XsltExpressionSession,
    pattern: CompiledPattern,
    ordinal: int,
    candidate: XdmNode,
    variables: dict[str, XdmSequence],
    document_uri: str | None,
    counter: SchematronBudgetCounter,
    fired_rules: list[FiredRule],
    outcomes: list[SchematronOutcome],
) -> None:
    """Fire *pattern*'s first matching rule at *candidate* and record outcomes.

    ``ordinal`` is the pattern's position in the compiled schema's pattern
    order; every record this firing produces carries it.
    """
    session.take_step()
    rule = _matching_rule(session, pattern, candidate, variables)
    if rule is None:
        return
    fired_rules.append(
        FiredRule(
            pattern_id=pattern.id,
            rule_id=rule.id,
            context=candidate,
            origin=rule.origin,
            document_uri=document_uri,
            pattern_ordinal=ordinal,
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
            schema,
            session,
            check,
            candidate,
            rule_variables,
            pattern,
            rule,
            document_uri,
            ordinal,
        )
        if outcome is None:
            continue
        counter.consume("max_outcomes")
        outcomes.append(outcome)


def _check_outcome(
    schema: CompiledSchema,
    session: XsltExpressionSession,
    check: CompiledCheck,
    context: XdmNode,
    variables: dict[str, XdmSequence],
    pattern: CompiledPattern,
    rule: CompiledRule,
    document_uri: str | None,
    ordinal: int,
) -> SchematronOutcome | None:
    """Emit an outcome when *check* fails an assertion or succeeds a report."""
    session.take_step()
    try:
        holds = session.ebv(check.test, context=context, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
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

    subjects = _subjects(session, check, rule, context, variables, pattern)
    try:
        message = evaluate_message(
            check.message,
            session=session,
            context=context,
            variables=variables,
            version=schema.xslt_version,
        )
    except MessageExpansionError as error:
        _raise_message_error("message", context, error, pattern, rule, check)
    try:
        diagnostics = resolve_diagnostics(
            schema,
            check.diagnostic_ids,
            session=session,
            context=context,
            variables=variables,
        )
    except MessageExpansionError as error:
        _raise_message_error("diagnostic", context, error, pattern, rule, check)
    try:
        properties = resolve_properties(
            schema,
            check.property_ids,
            session=session,
            context=context,
            variables=variables,
        )
    except MessageExpansionError as error:
        _raise_message_error("property", context, error, pattern, rule, check)

    flag = check.flag if check.flag is not None else rule.flag
    role = check.role if check.role is not None else rule.role
    return SchematronOutcome(
        kind=kind,
        test=check.test.source,
        context=context,
        pattern_id=pattern.id,
        rule_id=rule.id,
        check_id=check.id,
        origin=check.origin,
        document_uri=document_uri,
        message=message,
        subjects=subjects,
        diagnostics=diagnostics,
        properties=properties,
        flags=() if flag is None else tuple(flag.split()),
        language=check.language,
        role=role,
        see=check.see,
        fpi=check.fpi,
        icon=check.icon,
        pattern_ordinal=ordinal,
    )


def _subjects(
    session: XsltExpressionSession,
    check: CompiledCheck,
    rule: CompiledRule,
    context: XdmNode,
    variables: dict[str, XdmSequence],
    pattern: CompiledPattern,
) -> tuple[XdmNode, ...]:
    """Evaluate a check's or rule's subject to XDM nodes.

    No subject means the rule context.  An explicit empty selection stays
    empty.  An atomic item is not a node and is an operational error, never a
    silently discarded value.
    """
    subject = check.subject
    origin = check.origin
    if subject is None:
        subject = rule.subject
        origin = rule.origin
    if subject is None:
        return (context,)
    try:
        sequence = session.evaluate(subject, context=context, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
        _raise_evaluation(
            "subject",
            context,
            error,
            origin=origin,
            pattern=pattern,
            rule=rule,
            check=check,
        )
    subjects: list[XdmNode] = []
    for item in sequence:
        if not isinstance(item, XdmNode):
            _raise_operation(
                "subject",
                context,
                None,
                origin=origin,
                pattern=pattern,
                rule=rule,
                check=check,
                detail="a subject must select nodes",
            )
        subjects.append(item)
    return tuple(subjects)


def _raise_message_error(
    stage: str,
    context: XdmNode,
    error: MessageExpansionError,
    pattern: CompiledPattern,
    rule: CompiledRule,
    check: CompiledCheck,
) -> NoReturn:
    """Raise one message-stage operational error with its part's provenance."""
    _raise_operation(
        stage,
        context,
        error.cause,
        origin=error.origin if error.origin is not None else check.origin,
        pattern=pattern,
        rule=rule,
        check=check,
        detail=str(error),
    )


def _raise_evaluation(
    stage: str,
    context: XdmNode,
    error: XsltError | ResourcePolicyError,
    *,
    origin: IssueLocation | None,
    pattern: CompiledPattern | None = None,
    rule: CompiledRule | None = None,
    check: CompiledCheck | None = None,
) -> NoReturn:
    """Raise one evaluation error with full provenance.

    *error* is either an XSLT failure, whose code the result keeps, or a
    resource policy's refusal, which keeps its own message and identity as
    the cause and carries no XSLT code.
    """
    _raise_operation(
        stage,
        context,
        error,
        origin=origin,
        pattern=pattern,
        rule=rule,
        check=check,
    )


def _raise_operation(
    stage: str,
    context: XdmNode,
    error: BaseException | None,
    *,
    origin: IssueLocation | None,
    pattern: CompiledPattern | None = None,
    rule: CompiledRule | None = None,
    check: CompiledCheck | None = None,
    detail: str | None = None,
) -> NoReturn:
    """Raise one operational validation error with full provenance."""
    pattern_id = None if pattern is None else pattern.id
    rule_id = None if rule is None else rule.id
    check_id = None if check is None else check.id
    location = context.source_location()
    reason = detail if detail is not None else ("" if error is None else str(error))
    message = (
        f"operational error during {stage} for pattern {pattern_id!r}, "
        f"rule {rule_id!r}, check {check_id!r} at {_describe_location(location)}: {reason}"
    )
    raise SchematronEvaluationError(
        message,
        location=location,
        schema_location=origin,
        pattern_id=pattern_id,
        rule_id=rule_id,
        check_id=check_id,
        code=error.code if isinstance(error, XsltError) else None,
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
