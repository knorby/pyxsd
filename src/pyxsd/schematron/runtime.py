"""Native Schematron rule driver over immutable compiled definitions.

One call opens one :class:`~pyxsd.xslt.expression_host.XsltExpressionSession`
on the compiled schema's host, so every matcher, ``current()`` focus, loaded
document, and execution budget belongs to that validation alone.  Schema
parameters bind first, then a 2025 ``#ANY`` selection evaluates each declared
phase ``@when`` at the original instance root with those parameters and every
schema-level root variable.  Only a selected phase contributes phase
declarations.  ``#ALL``, an unrestricted default, and an unmatched ``#ANY``
activate every pattern with no phase variables or ``from`` roots.  Variables
are then evaluated in lexical
order: schema-level declarations, then the selected phase's declarations, then
every pattern's declarations in schema order, then the matched rule's
declarations at the matched node.  Each variable is coerced by its
``sch:let/@as`` sequence type when one is declared.  A typed content
declaration binds detached literal-result elements and non-whitespace text, so
its items have no document parent and its sequence type applies without an
implicit document wrapper.  Pattern variables are global for reference
compatibility, so even a pattern inactive under the selected phase is
evaluated.  Rule declarations may shadow an outer variable without leaking
into another rule; root, phase, and pattern duplicates remain compile errors.

Candidates are traversed explicitly rather than through an XPath query: the
supplied document or subtree node, every element, every attribute of those
elements, and every text, comment, and processing-instruction child.  An
attribute is a candidate of its own and is never treated as an element child.
For each ordinary pattern, the first matching rule in lexical order wins at a
node; different patterns fire independently at the same node.  A 2025
independent rule group instead fires every matching rule in lexical order at
that node, so one node may produce several firings in one group, and a group
never shadows another group or an ordinary pattern.

A false assertion emits a ``failed_assert`` outcome and a true report emits a
``successful_report`` outcome.  Successful reports never invalidate an
instance.  Each outcome retains its evaluated message, subjects, diagnostics,
properties, flag tokens, and link metadata; message and subject expressions
run through the same session, focus, and rule variables as the check.

A 2025 ``rule/@visit-each`` is evaluated exactly once at the outer matched rule
context, after that rule's lets.  Every item of the returned XDM sequence, in
order and including duplicates, becomes the assertion focus for one pass over
the rule's checks: the test, message, explicit subjects, diagnostics,
properties, and check-level dynamic metadata all evaluate at that item, with
``current()`` tied to it.  Rule lets are not re-evaluated and rule-level
dynamic metadata stays at the outer context.  The fired record keeps the outer
context, the item count, and a bounded leading preview, and each outcome keeps
its item and zero-based ordinal, so the two identities never collapse and no
firing retains the whole sequence.  A visited node from
one of the validated instance documents (the primary document or an admitted
``pattern/@documents`` subordinate) is the default subject and keeps its true
path and span; an atomic item, a constructed temporary tree, a foreign
``doc()`` tree, or a detached synthetic node supplies no subject, so no path or
byte span is invented.  An empty sequence still records the firing and
produces no outcome.

A pattern with ``@documents`` evaluates that query once at the supplied
original instance root, loads each allowed subordinate document through the
session's resource registry, and runs that pattern independently over the
original instance and every subordinate document.  Active patterns, fired
rules, and outcomes retain the identity of the document they describe and the
ordinal of the pattern that produced them, so a serializer pairs records by
pattern occurrence rather than by an optional authored identifier.  Each
firing also receives a report-unique ``firing_id``, and the report retains the
instance documents it owned, primary first; identifier-less group firings at
one node and constructed temporary trees therefore stay distinguishable
without inspecting rendered text.  Every matched rule in each document
evaluates its own ``visit-each`` sequence.

A selected named or ``#DEFAULT`` phase with a 2025 ``@from`` applies that
root selection after every subordinate document is loaded.  The expression is
evaluated once at the supplied original instance root and only for that
original document; documents admitted through ``pattern/@documents`` remain
unrestricted.  Its nodes define candidate roots in the original document, and
overlapping roots are traversed once by node identity.  The result is
intersected with any supplied validation subtree: nodes inside the subtree are
kept, an ancestor is replaced by the supplied node, and unrelated nodes are
dropped.  A selected node from another document is a typed operational error.
``from`` bounds candidate traversal only; XPath navigation from inside rules
and variables may still reach the rest of the document.  An empty original
root set retains the active-pattern record and performs no original-document
work while subordinate documents still run.  The native active-pattern record
carries the effective original roots for later serialization.

A dynamic evaluation error, an unusable subject or document value, and a
denied subordinate document abort validation as an operational error with the
producing schema occurrence and the original failure preserved; no report is
returned. A resource policy's refusal of a ``doc()``/``document()`` read is
such a denial wherever the expression runs: a variable, a rule context, a
check, a subject, the documents query, or a message. Only the admission of a
raw instance keeps the bare :class:`~pyxsd.resource_policy.ResourcePolicyError`.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, NoReturn, cast

from pyxsd.locations import IssueLocation
from pyxsd.resource_policy import ResourcePolicy, ResourcePolicyError
from pyxsd.schematron.errors import SchematronEvaluationError, SchematronLimitError
from pyxsd.schematron.ir import (
    CompiledCheck,
    CompiledLet,
    CompiledMetadata,
    CompiledParameter,
    CompiledPattern,
    CompiledPhase,
    CompiledRule,
    CompiledSchema,
    SourceElement,
)
from pyxsd.schematron.limits import SchematronBudgetCounter, SchematronValidationLimits
from pyxsd.schematron.messages import (
    MessageExpansionError,
    evaluate_message,
    evaluate_metadata,
    resolve_diagnostics,
    resolve_properties,
)
from pyxsd.schematron.model import (
    VISITED_PREVIEW_LIMIT,
    ActivePattern,
    FiredRule,
    OutcomeKind,
    SchematronOutcome,
    SchematronReport,
    _node_issue_location,
    node_location_path,
)
from pyxsd.xdm import XdmItem, XdmSequence
from pyxsd.xdm.legacy import ResultTreeFragment
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xslt.errors import IMPLEMENTATION_BUDGET_CODE, XsltDynamicError, XsltError
from pyxsd.xslt.expression_host import (
    HostedNodeBuilder,
    HostedSequenceType,
    HostScope,
    XsltExpressionSession,
)

__all__ = ["validate_xdm"]


@dataclass(frozen=True, slots=True)
class _VisitedFocus:
    """One 2025 ``visit-each`` item and the outer rule context that selected it.

    ``outer`` remains the rule-selection identity carried by every native
    record.  ``item`` is the assertion focus for one iteration, and ``ordinal``
    is its zero-based position in the evaluated sequence.  ``documents`` is the
    exact set of instance documents this pattern and firing cover: the primary
    document plus every admitted ``pattern/@documents`` subordinate.  Only a
    node whose ``document`` is one of those objects is instance-addressable;
    a constructed temporary tree, a ``doc()`` foreign document, or any other
    tree keeps its native visited identity but no invented subject or location.
    """

    outer: XdmNode
    item: XdmItem
    ordinal: int
    documents: frozenset[XdmDocument]


@dataclass(frozen=True, slots=True)
class _PhaseSelection:
    """One validation's active phase selection.

    ``phase`` is the authored phase selected by name, ``#DEFAULT`` through
    ``defaultPhase``, or ``#ANY`` as its first true candidate.  It is ``None``
    for ``#ALL``, an unrestricted default, and an unmatched ``#ANY``.
    ``all_patterns`` is true in every no-phase case: all patterns activate
    with no phase variables or ``from`` roots.  An unmatched ``#ANY`` therefore
    falls back to the ISO all-patterns behavior, not an empty report.
    """

    phase: CompiledPhase | None
    all_patterns: bool


def validate_xdm(
    schema: CompiledSchema,
    instance: XdmDocument | XdmNode,
    *,
    phase: str | None = None,
    parameters: Mapping[str, Any] | None = None,
    stylesheet_parameters: Mapping[str, Any] | None = None,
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
    pattern; ``#ALL`` activates every pattern without a phase or its variables.
    ``#ANY`` evaluates only declared ``phase/@when`` conditions in document
    order at ``instance`` with every schema parameter and schema-level root
    variable, and selects the first true one.  A phase without ``@when`` is not
    a candidate.  When no condition is true, every pattern activates with no
    phase, matching the standard's all-active fallback; the caller's
    ``report.phase`` stays ``"#ANY"`` while ``report.resolved_phase`` is
    ``None``.  Any other value names a declared phase and raises
    :class:`~pyxsd.schematron.errors.SchematronEvaluationError` when no such
    phase exists.  A named phase ignores its own ``@when``.  A selected named or
    default phase contributes its own variables and its 2025 ``@from`` root
    selection, applied once to the original document and intersected with any
    supplied subtree.  Subordinate ``pattern/@documents`` documents remain
    unrestricted.  ``#ALL`` and an unrestricted default contribute neither.

    ``parameters`` supplies policy-free values for the schema's top-level
    ``sch:param`` declarations, pyxsd's implementation-defined override for the
    standard's optional user-supplied value.  A key must name a declared
    parameter; a value is a primitive, XDM item, or sequence of those, passed
    through the host's XDM conversion and the active profile's item-kind check.
    A ``dict``, set, ``None``, or other unsupported Python value raises
    :class:`~pyxsd.schematron.errors.SchematronEvaluationError` with
    ``stage="parameters"``.  Defaults are evaluated in lexical declaration
    order at ``instance`` before any schema, phase, pattern, or rule variable,
    and each override replaces its declaration's default in that order.

    ``stylesheet_parameters`` is the separate channel for top-level library
    ``xsl:param`` declarations.  A key is a Clark name, an EQName, or a lexical
    QName resolved by the library's namespaces; a value follows the host's
    conversion and the declaration's ``@as`` type.  A name that is undeclared,
    duplicated, static, or required and missing raises
    :class:`~pyxsd.schematron.errors.SchematronEvaluationError` with
    ``stage="parameters"`` and the host error as its cause; under XSLT 3.0 a
    typed parameter with no default is required, while XSLT 2.0 keeps it
    optional.  The two channels stay separate because a schema parameter name
    and an ``xsl:param`` expanded name can collide, and each has its own
    declaration and type.

    A rule's 2025 ``@visit-each`` expression evaluates once at the outer
    matched context after the rule's lets.  Every returned item then becomes
    the assertion focus, in sequence order and with duplicates preserved; an
    empty sequence still records the fired rule without any outcome.  Only a
    node whose document object is the primary document or one of this
    pattern's admitted subordinate documents is instance-addressable; a
    constructed or foreign node remains natively visited but supplies no
    default subject or instance location.

    A pattern's ``documents`` query is evaluated at ``instance``, the supplied
    original instance root, with the pattern's variables; every relative
    reference resolves against the primary document's base URI.  The pattern is
    then executed over the original instance and each distinct subordinate
    document.

    ``resource_policy`` authorizes documents this validation loads; a schema's
    compile-time policy is never reused, so ``None`` reaches only local files.
    ``limits.max_outcomes`` bounds retained outcomes as they are produced,
    ``limits.max_sequence_items`` bounds one ``visit-each`` or
    schema-parameter-default sequence before this driver traverses or retains
    it, and ``limits.execution`` bounds the shared expression host's work.
    ``max_steps`` also charges this driver's phase-condition, phase-root,
    candidate, rule, `visit-each` expression, visited-item, test, and variable
    work, and ``max_documents`` counts every admitted subordinate load.  The
    XPath engine materializes one dispatch's result before any driver charge,
    so ``max_steps`` alone is not a sequence-size bound. An exhausted execution
    budget raises :class:`~pyxsd.schematron.errors.SchematronLimitError` with
    the exhausted field; it is not an instance verdict.
    """
    if not isinstance(schema, CompiledSchema):
        raise TypeError("schema must be a CompiledSchema")
    if not isinstance(instance, XdmNode):
        raise TypeError("instance must be an XdmDocument or XdmNode")
    if limits is None:
        limits = SchematronValidationLimits()
    elif not isinstance(limits, SchematronValidationLimits):
        raise TypeError("limits must be a SchematronValidationLimits value or None")
    if parameters is not None and not isinstance(parameters, Mapping):
        raise TypeError("parameters must be a mapping or None")
    if stylesheet_parameters is not None and not isinstance(stylesheet_parameters, Mapping):
        raise TypeError("stylesheet_parameters must be a mapping or None")
    primary = instance if isinstance(instance, XdmDocument) else instance.document
    try:
        session = schema.host.session(
            primary,
            resource_policy=resource_policy,
            limits=limits.execution,
            inherit_policy=False,
            parameters=stylesheet_parameters,
        )
    except (XsltError, ValueError, TypeError) as error:
        raise SchematronEvaluationError(
            f"invalid or unsatisfied top-level XSLT parameters for this validation: {error}",
            document_uri=primary.document_uri,
            code=error.code if isinstance(error, XsltError) else None,
            cause=error,
            stage="parameters",
        ) from error
    counter = SchematronBudgetCounter("validate", limits)
    try:
        return _validate(schema, instance, primary, session, counter, phase, parameters)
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
    parameters: Mapping[str, Any] | None,
) -> SchematronReport:
    """Run one validation over an open session and its shared budget.

    Parameters and schema-level root variables bind first, then dynamic phase
    selection runs against the original instance root with those bindings.
    Only a selected phase contributes phase variables and a phase ``from``.
    An unmatched ``#ANY`` selects no phase and therefore activates every
    pattern, with every pattern's variables and document loads, exactly like
    ``#ALL`` or a default without ``defaultPhase``.
    """
    _validate_phase_selector(schema, phase)

    variables = _resolve_parameters(schema, session, instance, parameters, counter)
    _evaluate_lets(schema, session, schema.root_lets, instance, variables)
    selection = _phase_selection(schema, phase, session, instance, variables)
    if selection.phase is not None:
        _evaluate_lets(schema, session, selection.phase.lets, instance, variables)
    for pattern in schema.patterns:
        _evaluate_lets(schema, session, pattern.lets, instance, variables, pattern=pattern)

    if selection.all_patterns:
        active = schema.patterns
    else:
        assert selection.phase is not None
        wanted = set(selection.phase.patterns)
        active = tuple(pattern for pattern in schema.patterns if pattern.id in wanted)
    document_uri = primary.document_uri
    ordinals = {id(pattern): ordinal for ordinal, pattern in enumerate(schema.patterns)}

    # Load every subordinate document before producing outcomes, so a denied
    # or unusable reference can never leave an earlier outcome as a verdict.
    # A selected phase's @from applies after these loads and only to the
    # original document; pattern/@documents subordinate documents stay
    # unrestricted.
    documents_by_pattern = tuple(
        (pattern, _subordinate_documents(session, pattern, primary, instance, variables))
        for pattern in active
    )
    # A visited node is instance-addressable only when it belongs to one of the
    # documents this pattern and firing actually validate.  Constructed
    # temporary trees, foreign doc() trees, and top-level variables built from
    # them have their own documents and therefore stay non-addressable.
    instance_documents = {
        id(pattern): frozenset((primary, *documents)) for pattern, documents in documents_by_pattern
    }
    from_expression = None if selection.phase is None else selection.phase.from_
    primary_roots: tuple[XdmNode, ...] | None = None
    if from_expression is not None and active:
        assert selection.phase is not None
        primary_roots = _from_roots(selection.phase, session, instance, variables)

    active_patterns_list: list[ActivePattern] = []
    for pattern, documents in documents_by_pattern:
        pattern_role = _metadata_value(
            pattern.role,
            session,
            instance,
            variables,
            "role",
            pattern.origin,
            pattern,
        )
        if primary_roots is None:
            # The pattern runs over the original document and each subordinate.
            applied = (document_uri, *(document.document_uri for document in documents))
            for applied_to in applied:
                active_patterns_list.append(
                    ActivePattern(
                        pattern_id=pattern.id,
                        origin=pattern.origin,
                        document_uri=applied_to,
                        pattern_ordinal=ordinals[id(pattern)],
                        kind=pattern.kind,
                        title=pattern.title,
                        role=pattern_role,
                        documents_source=pattern.documents_source,
                    )
                )
            continue
        active_patterns_list.append(
            ActivePattern(
                pattern_id=pattern.id,
                origin=pattern.origin,
                document_uri=document_uri,
                pattern_ordinal=ordinals[id(pattern)],
                kind=pattern.kind,
                roots=primary_roots,
                title=pattern.title,
                role=pattern_role,
                documents_source=pattern.documents_source,
            )
        )
        for document in documents:
            active_patterns_list.append(
                ActivePattern(
                    pattern_id=pattern.id,
                    origin=pattern.origin,
                    document_uri=document.document_uri,
                    pattern_ordinal=ordinals[id(pattern)],
                    kind=pattern.kind,
                    title=pattern.title,
                    role=pattern_role,
                    documents_source=pattern.documents_source,
                )
            )
    active_patterns = tuple(active_patterns_list)

    validated_documents: list[XdmDocument] = [primary]
    owned = {id(primary)}
    for _, documents in documents_by_pattern:
        for document in documents:
            if id(document) not in owned:
                owned.add(id(document))
                validated_documents.append(document)

    fired_rules: list[FiredRule] = []
    outcomes: list[SchematronOutcome] = []
    if primary_roots is None:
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
                    instance_documents[id(pattern)],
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
                        instance_documents[id(pattern)],
                        counter,
                        fired_rules,
                        outcomes,
                    )
    else:
        _scan_bounded_documents(
            schema,
            session,
            primary,
            primary_roots,
            documents_by_pattern,
            instance_documents,
            variables,
            counter,
            fired_rules,
            outcomes,
            ordinals,
        )

    return SchematronReport(
        schema=schema,
        instance=instance,
        phase=phase,
        active_patterns=active_patterns,
        fired_rules=tuple(fired_rules),
        outcomes=tuple(outcomes),
        resolved_phase=None if selection.phase is None else selection.phase.id,
        documents=tuple(validated_documents),
    )


def _scan_bounded_documents(
    schema: CompiledSchema,
    session: XsltExpressionSession,
    primary: XdmDocument,
    primary_roots: tuple[XdmNode, ...],
    documents_by_pattern: tuple[tuple[CompiledPattern, tuple[XdmDocument, ...]], ...],
    instance_documents: Mapping[int, frozenset[XdmDocument]],
    variables: dict[str, XdmSequence],
    counter: SchematronBudgetCounter,
    fired_rules: list[FiredRule],
    outcomes: list[SchematronOutcome],
    ordinals: Mapping[int, int],
) -> None:
    """Scan a bounded original document, then every subordinate whole.

    The original document's selected roots are traversed once, deduplicated by
    node identity.  Documents are then visited in first-seen order: the
    original first, then each admitted subordinate in pattern and
    documents-query order.  Every subordinate uses whole-document traversal
    because ``phase/@from`` never restricts a ``pattern/@documents`` document.
    For each candidate the applicable patterns run in native order, making
    this bounded mode document-major.  An empty original root set performs no
    original-document work but subordinate documents still run.
    """
    order: list[XdmDocument] = [primary]
    patterns_by_document: dict[int, list[CompiledPattern]] = {
        id(primary): [pattern for pattern, _documents in documents_by_pattern]
    }
    for pattern, documents in documents_by_pattern:
        for document in documents:
            key = id(document)
            if key not in patterns_by_document:
                order.append(document)
                patterns_by_document[key] = []
            patterns_by_document[key].append(pattern)

    for document in order:
        roots = primary_roots if document is primary else None
        if roots is not None and not roots:
            continue
        candidates = _candidates(document) if roots is None else _root_candidates(roots)
        for candidate in candidates:
            for pattern in patterns_by_document[id(document)]:
                _scan_candidate(
                    schema,
                    session,
                    pattern,
                    ordinals[id(pattern)],
                    candidate,
                    variables,
                    document.document_uri,
                    instance_documents[id(pattern)],
                    counter,
                    fired_rules,
                    outcomes,
                )


def _root_candidates(roots: tuple[XdmNode, ...]) -> Iterator[XdmNode]:
    """Yield the descendant-or-self of *roots* once, in document order.

    Selected roots arrive deduplicated and sorted, but one root may be an
    ancestor of another.  The identity set makes an overlapping candidate a
    single visit, so a node reached through several roots fires according to
    pattern or group shadowing instead of once per root.
    """
    seen: set[int] = set()
    for root in roots:
        for node in _candidates(root):
            key = id(node)
            if key in seen:
                continue
            seen.add(key)
            yield node


def _from_roots(
    phase: CompiledPhase,
    session: XsltExpressionSession,
    supplied: XdmNode,
    variables: dict[str, XdmSequence],
) -> tuple[XdmNode, ...]:
    """Evaluate one phase ``@from`` at the supplied instance and bound its roots.

    The expression runs once at *supplied*, the original validation root, and
    its nodes must belong to that document.  The result is then intersected
    with the supplied validation subtree: a selected node inside the subtree
    is kept, an ancestor of the supplied node is replaced by the supplied node,
    and an unrelated node is dropped.  This preserves the public subtree
    contract instead of letting ``from`` escape it.  A selected atomic item, a
    namespace node, or a node from a constructed, detached, or foreign tree is
    an operational error.  Repeated and overlapping roots collapse by node
    identity and sort into document order.
    """
    assert phase.from_ is not None
    document = supplied.document
    session.take_step()
    try:
        selection = session.evaluate(phase.from_, context=supplied, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
        _raise_operation("from", supplied, error, origin=phase.origin)
    roots: dict[int, XdmNode] = {}
    for item in selection:
        if not isinstance(item, XdmNode):
            _raise_operation(
                "from",
                supplied,
                None,
                origin=phase.origin,
                detail=f"a from value must select nodes, not {type(item).__name__}",
            )
        if item.kind is NodeKind.NAMESPACE:
            _raise_operation(
                "from",
                supplied,
                None,
                origin=phase.origin,
                detail="a from value cannot select a namespace node as a validation root",
            )
        if item.document is not document:
            _raise_operation(
                "from",
                supplied,
                None,
                origin=phase.origin,
                detail=(
                    f"a from node belongs to document {item.document.document_uri!r}, "
                    f"not the validated document {document.document_uri!r}"
                ),
            )
        if item is supplied or _is_descendant(item, supplied):
            roots[id(item)] = item
        elif _is_descendant(supplied, item):
            roots[id(supplied)] = supplied
    return tuple(sorted(roots.values(), key=lambda node: node.document_order))


def _is_descendant(node: XdmNode, ancestor: XdmNode) -> bool:
    """Whether *node* is a strict descendant of *ancestor*."""
    current = node.parent
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent
    return False


def _validate_phase_selector(schema: CompiledSchema, phase: str | None) -> None:
    """Reject an unknown authored phase before any parameter or variable runs.

    ``#ANY`` joins ``#DEFAULT`` and ``#ALL`` as an accepted selector token; it
    is resolved dynamically after root variables bind.  Every other value must
    name a declared phase, preserving the typed early selection failure.
    """
    if phase is None or phase in ("#DEFAULT", "#ALL", "#ANY"):
        return
    if phase not in schema.phases:
        raise SchematronEvaluationError(f"unknown Schematron phase {phase!r}", stage="phase")


def _phase_selection(
    schema: CompiledSchema,
    phase: str | None,
    session: XsltExpressionSession,
    instance: XdmNode,
    variables: dict[str, XdmSequence],
) -> _PhaseSelection:
    """Resolve the active phase after parameters and root variables bind.

    ``#ALL`` and a default with no ``defaultPhase`` activate every pattern
    without a phase or its variables.  ``#DEFAULT`` resolves only through the
    authored ``defaultPhase`` and never scans phase conditions.  A named phase
    ignores its ``@when`` guard.  ``#ANY`` scans only phases that declare
    ``@when``, in document order, and stops at the first true condition.  A
    phase without ``@when`` is not a candidate.  When no condition is true,
    every pattern activates with no phase, matching ISO Schematron's all-active
    fallback.
    """
    if phase is None or phase == "#DEFAULT":
        name = schema.default_phase
        if name is None:
            return _PhaseSelection(None, all_patterns=True)
        return _PhaseSelection(schema.phases[name], all_patterns=False)
    if phase == "#ALL":
        return _PhaseSelection(None, all_patterns=True)
    if phase == "#ANY":
        for candidate in schema.phases.values():
            if candidate.when is not None and _phase_condition(
                candidate, session, instance, variables
            ):
                return _PhaseSelection(candidate, all_patterns=False)
        return _PhaseSelection(None, all_patterns=True)
    return _PhaseSelection(schema.phases[phase], all_patterns=False)


def _phase_condition(
    phase: CompiledPhase,
    session: XsltExpressionSession,
    instance: XdmNode,
    variables: dict[str, XdmSequence],
) -> bool:
    """Evaluate one declared 2025 ``phase/@when`` at the original instance root.

    Only phases with a ``when`` reach this helper.  The expression sees every
    schema parameter and schema-level root variable but no phase, pattern, or
    rule variable.  Any dynamic failure propagates as an operational error
    located at the phase.
    """
    expression = phase.when
    assert expression is not None
    session.take_step()
    try:
        return session.ebv(expression, context=instance, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
        _raise_operation("when", instance, error, origin=phase.origin)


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


def _resolve_parameters(
    schema: CompiledSchema,
    session: XsltExpressionSession,
    context: XdmNode,
    supplied: Mapping[str, Any] | None,
    counter: SchematronBudgetCounter,
) -> dict[str, XdmSequence]:
    """Bind every schema parameter for this validation.

    Supplied overrides are checked against the compiled declarations before
    any default runs.  Parameters then bind in lexical order at *context*, so
    a default sees earlier parameters and an override replaces its own
    declaration's default at that same position.  Every value is validation
    local; nothing is retained on the compiled schema.  A default that
    materializes a large sequence is bounded by ``max_sequence_items`` before
    the value is stored for the rest of the validation.
    """
    overrides: dict[str, Any] = {}
    if supplied is not None:
        for name in supplied:
            if not isinstance(name, str):
                raise TypeError("schema parameter names must be strings")
            if name not in schema.parameters:
                raise SchematronEvaluationError(
                    f"the schema parameter {name!r} is not declared",
                    location=_instance_location(context),
                    document_uri=context.owner_document_uri,
                    stage="parameters",
                )
            overrides[name] = supplied[name]
    converted: dict[str, XdmSequence] = {}
    if overrides:
        item_type = schema.parameter_type
        if item_type is None:
            # Compatibility for a hand-built CompiledSchema: the compiler
            # caches this handle, so a normal schema never recompiles it here.
            item_type = schema.host.sequence_type(
                "item()*", scope=HostScope(namespaces=schema.namespaces)
            )
        converted = {
            name: _parameter_override(schema.parameters[name], value, session, item_type, context)
            for name, value in overrides.items()
        }
    values: dict[str, XdmSequence] = {}
    for definition in schema.parameters.values():
        session.take_step()
        if definition.name in converted:
            values[definition.name] = converted[definition.name]
            continue
        try:
            values[definition.name] = session.evaluate(
                definition.value, context=context, variables=values
            )
        except (XsltError, ResourcePolicyError) as error:
            _raise_operation("parameters", context, error, origin=definition.origin)
        counter.observe("max_sequence_items", len(values[definition.name]))
    return values


def _unsupported_parameter_value(value: Any) -> bool:
    """Whether a supplied parameter value uses an unsupported Python shape.

    Primitives, XDM items, and ``list``/``tuple`` sequences of those cross the
    seam through :func:`pyxsd.xdm.as_xdm`.  A mapping, set, or ``None`` has no
    unambiguous XDM value here, and a JSON/YAML object is never silently
    stringified, so each is rejected at any depth of a Python sequence.  An
    arbitrary iterable or generator is not a documented sequence shape and is
    rejected rather than partially consumed.

    The walk is iterative and tracks visited container identities, so a
    self-referential list or a nesting deeper than
    :data:`_PARAMETER_DEPTH_LIMIT` is an unsupported value with the caller's
    typed error instead of a ``RecursionError``.
    """
    stack: list[tuple[Any, int]] = [(value, 0)]
    seen: set[int] = set()
    while stack:
        item, depth = stack.pop()
        if isinstance(item, XdmItem):
            continue
        if item is None or isinstance(item, (Mapping, set, frozenset)):
            return True
        if isinstance(item, (str, bytes, bytearray, memoryview)):
            continue
        if isinstance(item, (list, tuple)):
            if depth >= _PARAMETER_DEPTH_LIMIT:
                return True
            identity = id(item)
            if identity in seen:
                return True
            seen.add(identity)
            stack.extend((child, depth + 1) for child in item)
            continue
        # Arbitrary iterables, generators included, are not a documented
        # sequence shape and could hide a mapping deeper than a one-pass check
        # can see.
        if isinstance(item, Iterable):
            return True
    return False


#: The deepest Python sequence a parameter value may nest.
_PARAMETER_DEPTH_LIMIT = 64


def _parameter_override(
    definition: CompiledParameter,
    value: Any,
    session: XsltExpressionSession,
    item_type: HostedSequenceType,
    context: XdmNode,
) -> XdmSequence:
    """Convert one supplied schema parameter through the host value contract."""
    if _unsupported_parameter_value(value):
        error = TypeError(
            f"the schema parameter {definition.name!r} value must be a primitive, "
            "an XDM item, or a sequence without mappings, sets, or None"
        )
        raise SchematronEvaluationError(
            f"invalid value for the schema parameter {definition.name!r}: {error}",
            location=_instance_location(context),
            document_uri=context.owner_document_uri,
            schema_location=definition.origin,
            cause=error,
            stage="parameters",
        ) from error
    try:
        return session.coerce(
            value,
            item_type,
            label=f"schema parameter {definition.name!r}",
            code="XTTE0590",
        )
    except (XsltError, TypeError, ValueError) as error:
        raise SchematronEvaluationError(
            f"invalid value for the schema parameter {definition.name!r}: {error}",
            location=_instance_location(context),
            document_uri=context.owner_document_uri,
            schema_location=definition.origin,
            code=error.code if isinstance(error, XsltError) else None,
            cause=error,
            stage="parameters",
        ) from error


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
        if let.as_type is not None:
            try:
                value = session.coerce(
                    value,
                    let.as_type,
                    label=f"variable {let.name!r}",
                    code="XTTE0570",
                    strict=True,
                )
            except (XsltError, ResourcePolicyError) as error:
                _raise_evaluation(
                    "let",
                    context,
                    error,
                    origin=let.origin,
                    pattern=pattern,
                    rule=rule,
                )
        variables[let.name] = value


def _content_value(schema: CompiledSchema, let: CompiledLet) -> XdmSequence:
    """Build one element-content variable's value for this validation.

    Untyped XSLT 1.0 content becomes a result tree fragment and untyped later
    content a document node.  A typed declaration binds the sequence
    constructor's own value items instead: detached literal-result elements and
    non-whitespace text, with stylesheet comments and processing instructions
    ignored as XSLT does.  The declaration's children are copied into a new
    tree, so evaluation never mutates the compiled schema or its source.
    """
    parent = cast(XdmNode, let.content_parent)
    if let.as_type is not None:
        return _typed_content_value(let, parent)
    document = HostedNodeBuilder.result_tree(parent.children, base_uri=parent.base_uri)
    if schema.xslt_version == "1.0":
        return (ResultTreeFragment(document),)
    return (document,)


#: The XML namespace's ``space`` attribute.
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def _typed_content_value(let: CompiledLet, parent: XdmNode) -> XdmSequence:
    """Build a typed content variable's sequence-constructor value.

    Direct stylesheet whitespace-only text, comments, and processing
    instructions are not value items.  Each foreign element is a detached
    literal-result element, so it has no document parent and ``root($item) is
    $item`` holds, matching the XSLT engine's typed ``xsl:variable`` path.
    """
    wrappers = {id(wrapper.element): wrapper for wrapper in let.content}
    preserve = _space_preserved(parent)
    items: list[XdmItem] = []
    for node in parent.children:
        if node.kind is NodeKind.TEXT:
            if preserve or node.string_value.strip():
                items.append(_detached_text(node.string_value, node.base_uri))
            continue
        if node.kind is not NodeKind.ELEMENT:
            continue
        items.append(_detached_element(wrappers[id(node)], preserve))
    return tuple(items)


def _space_preserved(node: XdmNode) -> bool:
    """Whether the nearest ``xml:space`` declaration preserves whitespace."""
    current: XdmNode | None = node
    while current is not None and current.kind is NodeKind.ELEMENT:
        setting = current.attribute(_XML_SPACE)
        if setting is not None:
            return setting.string_value.strip() == "preserve"
        current = current.parent
    return False


def _detached_text(value: str, base_uri: str | None) -> XdmNode:
    """Construct one parentless text value item."""
    return HostedNodeBuilder(base_uri=base_uri).text(value, base_uri=base_uri)


def _detached_element(wrapper: SourceElement, preserve: bool) -> XdmNode:
    """Construct one detached literal-result element and its value content."""
    builder = HostedNodeBuilder(base_uri=wrapper.base_uri)
    return _build_detached_element(builder, wrapper, preserve, root=True)


def _build_detached_element(
    builder: HostedNodeBuilder, wrapper: SourceElement, preserve: bool, *, root: bool
) -> XdmNode:
    """Build one literal element inside *builder*, finalizing only a root."""
    setting = wrapper.attribute(_XML_SPACE)
    element_preserve = preserve if setting is None else setting.strip() == "preserve"
    element = builder.element(
        cast(str, wrapper.element.name),
        attributes=_literal_attributes(wrapper),
        namespaces=dict(wrapper.namespaces),
        base_uri=wrapper.base_uri,
        prefix=wrapper.element.prefix or "",
    )
    wrappers = {id(child.element): child for child in wrapper.children}
    text: list[str] = []

    def flush_text() -> None:
        if text:
            node = builder.text("".join(text), base_uri=wrapper.base_uri)
            builder.append(element, node)
            text.clear()

    for node in wrapper.element.children:
        if node.kind is NodeKind.TEXT:
            if element_preserve or node.string_value.strip():
                text.append(node.string_value)
            continue
        if node.kind is not NodeKind.ELEMENT:
            continue
        flush_text()
        builder.append(
            element,
            _build_detached_element(builder, wrappers[id(node)], element_preserve, root=False),
        )
    flush_text()
    if root:
        builder.finish(element)
    return element


def _literal_attributes(wrapper: SourceElement) -> tuple[tuple[str, str, str], ...]:
    """Return one literal element's attributes with their lexical prefixes.

    Foreign let content is never an abstract-expansion target, so its own
    attribute nodes are the complete set and no overlay can change them.
    """
    return tuple(
        (
            cast(str, attribute.name),
            attribute.prefix or "",
            attribute.string_value,
        )
        for attribute in wrapper.element.attributes
    )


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


def _rule_matches(
    session: XsltExpressionSession,
    pattern: CompiledPattern,
    rule: CompiledRule,
    candidate: XdmNode,
    variables: dict[str, XdmSequence],
) -> bool:
    """Whether one rule's context matches *candidate*.

    Rule contexts see global, phase, and pattern variables but not any rule's
    own variables.  Pattern matching follows XSLT's matching rule that a
    dynamic predicate error is a non-match; an unbound scope variable and an
    execution-budget alarm escape the matcher, and so does a resource policy's
    refusal of a document a predicate loads. Each is reported as an
    operational validation failure with the rule's provenance.
    """
    session.take_step()
    try:
        return session.matches(rule.context, candidate=candidate, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
        _raise_evaluation(
            "context",
            candidate,
            error,
            origin=rule.origin,
            pattern=pattern,
            rule=rule,
        )


def _matching_rule(
    session: XsltExpressionSession,
    pattern: CompiledPattern,
    candidate: XdmNode,
    variables: dict[str, XdmSequence],
) -> CompiledRule | None:
    """Return the first rule in *pattern* that matches *candidate*."""
    for rule in pattern.rules:
        if _rule_matches(session, pattern, rule, candidate, variables):
            return rule
    return None


def _matching_rules(
    session: XsltExpressionSession,
    pattern: CompiledPattern,
    candidate: XdmNode,
    variables: dict[str, XdmSequence],
) -> Iterator[CompiledRule]:
    """Yield every rule in *pattern* that matches *candidate*, in lexical order."""
    for rule in pattern.rules:
        if _rule_matches(session, pattern, rule, candidate, variables):
            yield rule


def _scan_candidate(
    schema: CompiledSchema,
    session: XsltExpressionSession,
    pattern: CompiledPattern,
    ordinal: int,
    candidate: XdmNode,
    variables: dict[str, XdmSequence],
    document_uri: str | None,
    instance_documents: frozenset[XdmDocument],
    counter: SchematronBudgetCounter,
    fired_rules: list[FiredRule],
    outcomes: list[SchematronOutcome],
) -> None:
    """Fire the rules of *pattern* that match *candidate* and record outcomes.

    An ordinary pattern fires only its first matching rule.  A 2025 group
    fires every matching rule independently, in lexical rule order.
    ``ordinal`` is the container's position in the compiled schema's native
    order; every record a firing produces carries it.  ``instance_documents``
    is the exact document set this pattern validates, which decides whether a
    visited node is instance-addressable.
    """
    session.take_step()
    if pattern.kind == "group":
        rules: Iterable[CompiledRule] = _matching_rules(session, pattern, candidate, variables)
    else:
        rule = _matching_rule(session, pattern, candidate, variables)
        rules = () if rule is None else (rule,)
    for rule in rules:
        _fire_rule(
            schema,
            session,
            pattern,
            ordinal,
            rule,
            candidate,
            variables,
            document_uri,
            instance_documents,
            counter,
            fired_rules,
            outcomes,
        )


def _fire_rule(
    schema: CompiledSchema,
    session: XsltExpressionSession,
    pattern: CompiledPattern,
    ordinal: int,
    rule: CompiledRule,
    candidate: XdmNode,
    variables: dict[str, XdmSequence],
    document_uri: str | None,
    instance_documents: frozenset[XdmDocument],
    counter: SchematronBudgetCounter,
    fired_rules: list[FiredRule],
    outcomes: list[SchematronOutcome],
) -> None:
    """Record one matched rule and evaluate its lets, metadata, and checks.

    A 2025 ``@visit-each`` expression is evaluated exactly once at the outer
    matched context, after the rule's lets.  Every returned item then evaluates
    the authored checks in sequence order with that item as the assertion
    focus, while the fired record keeps the outer context, the item count, and
    a bounded leading preview.  An empty sequence still records the firing but
    produces no outcome.
    """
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
    rule_flag = _metadata_value(
        rule.flag,
        session,
        candidate,
        rule_variables,
        "flag",
        rule.origin,
        pattern,
        rule,
    )
    rule_role = _metadata_value(
        rule.role,
        session,
        candidate,
        rule_variables,
        "role",
        rule.origin,
        pattern,
        rule,
    )
    visited: XdmSequence | None = None
    if rule.visit_each is not None:
        session.take_step()
        try:
            visited = session.evaluate(rule.visit_each, context=candidate, variables=rule_variables)
        except (XsltError, ResourcePolicyError) as error:
            _raise_evaluation(
                "visit-each", candidate, error, origin=rule.origin, pattern=pattern, rule=rule
            )
        # Bound one dispatch's result before this driver charges per-item work
        # or retains a preview.  The engine has already produced its sequence,
        # so this is the sequence-size bound, not a mid-dispatch interruption.
        counter.observe("max_sequence_items", len(visited))
    firing_id = len(fired_rules)
    fired_rules.append(
        FiredRule(
            pattern_id=pattern.id,
            rule_id=rule.id,
            context=candidate,
            origin=rule.origin,
            document_uri=document_uri,
            pattern_ordinal=ordinal,
            visited_count=None if visited is None else len(visited),
            visited_preview=() if visited is None else visited[:VISITED_PREVIEW_LIMIT],
            firing_id=firing_id,
            visit_each_source=None if rule.visit_each is None else rule.visit_each.source,
            flag=() if rule_flag is None else tuple(rule_flag.split()),
            role=rule_role,
        )
    )
    if visited is None:
        _fire_checks(
            schema,
            session,
            rule,
            candidate,
            None,
            rule_variables,
            pattern,
            document_uri,
            ordinal,
            firing_id,
            rule_flag,
            rule_role,
            counter,
            outcomes,
        )
        return
    for visited_ordinal, item in enumerate(visited):
        session.take_step()
        _fire_checks(
            schema,
            session,
            rule,
            candidate,
            _VisitedFocus(
                outer=candidate,
                item=item,
                ordinal=visited_ordinal,
                documents=instance_documents,
            ),
            rule_variables,
            pattern,
            document_uri,
            ordinal,
            firing_id,
            rule_flag,
            rule_role,
            counter,
            outcomes,
        )


def _fire_checks(
    schema: CompiledSchema,
    session: XsltExpressionSession,
    rule: CompiledRule,
    context: XdmNode,
    focus: _VisitedFocus | None,
    variables: dict[str, XdmSequence],
    pattern: CompiledPattern,
    document_uri: str | None,
    ordinal: int,
    firing_id: int,
    rule_flag: str | None,
    rule_role: str | None,
    counter: SchematronBudgetCounter,
    outcomes: list[SchematronOutcome],
) -> None:
    """Evaluate one rule's checks once at *focus*, or at the classic context."""
    for check in rule.checks:
        outcome = _check_outcome(
            schema,
            session,
            check,
            context,
            focus,
            variables,
            pattern,
            rule,
            document_uri,
            ordinal,
            firing_id,
            rule_flag,
            rule_role,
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
    focus: _VisitedFocus | None,
    variables: dict[str, XdmSequence],
    pattern: CompiledPattern,
    rule: CompiledRule,
    document_uri: str | None,
    ordinal: int,
    firing_id: int,
    rule_flag: str | None,
    rule_role: str | None,
) -> SchematronOutcome | None:
    """Emit an outcome when *check* fails an assertion or succeeds a report.

    *context* stays the outer matched rule node for the native record.  When
    *focus* is present, the test, subjects, message, diagnostics, properties,
    and check-level metadata all evaluate at the visited item, whose sequence
    position becomes ``current()``.
    """
    evaluation = _evaluation_context(context, focus)
    session.take_step()
    try:
        holds = session.ebv(check.test, context=evaluation, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
        _raise_evaluation(
            "check",
            context,
            error,
            origin=check.origin,
            pattern=pattern,
            rule=rule,
            check=check,
            focus=focus,
        )
    if check.kind == "assert":
        if holds:
            return None
        kind: OutcomeKind = "failed_assert"
    else:
        if not holds:
            return None
        kind = "successful_report"

    subjects = _subjects(session, check, rule, context, focus, variables, pattern)
    try:
        message = evaluate_message(
            check.message,
            session=session,
            context=evaluation,
            variables=variables,
            version=schema.xslt_version,
        )
    except MessageExpansionError as error:
        _raise_message_error("message", context, error, pattern, rule, check, focus)
    try:
        diagnostics = resolve_diagnostics(
            schema,
            check.diagnostic_ids,
            session=session,
            context=evaluation,
            variables=variables,
        )
    except MessageExpansionError as error:
        _raise_message_error("diagnostic", context, error, pattern, rule, check, focus)
    try:
        properties = resolve_properties(
            schema,
            check.property_ids,
            session=session,
            context=evaluation,
            variables=variables,
        )
    except MessageExpansionError as error:
        _raise_message_error("property", context, error, pattern, rule, check, focus)

    flag = _metadata_value(
        check.flag,
        session,
        evaluation,
        variables,
        "flag",
        check.origin,
        pattern,
        rule,
        check,
        focus,
    )
    if flag is None:
        flag = rule_flag
    role = _metadata_value(
        check.role,
        session,
        evaluation,
        variables,
        "role",
        check.origin,
        pattern,
        rule,
        check,
        focus,
    )
    if role is None:
        role = rule_role
    severity = _metadata_value(
        check.severity,
        session,
        evaluation,
        variables,
        "severity",
        check.origin,
        pattern,
        rule,
        check,
        focus,
    )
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
        severity=severity,
        see=check.see,
        fpi=check.fpi,
        icon=check.icon,
        pattern_ordinal=ordinal,
        visited=None if focus is None else focus.item,
        visited_ordinal=None if focus is None else focus.ordinal,
        firing_id=firing_id,
    )


def _metadata_value(
    value: CompiledMetadata | None,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
    stage: str,
    origin: IssueLocation | None,
    pattern: CompiledPattern,
    rule: CompiledRule | None = None,
    check: CompiledCheck | None = None,
    focus: _VisitedFocus | None = None,
) -> str | None:
    """Resolve one compiled metadata value at the owning context.

    *context* is the outer matched node for rule metadata and the visited item
    for check metadata.  The messages layer evaluates every dynamic form
    through the same hosted attribute value template path and raises
    :class:`MessageExpansionError` with the owning declaration's occurrence.
    """
    try:
        return evaluate_metadata(
            value,
            session=session,
            context=context,
            variables=variables,
            origin=origin,
        )
    except MessageExpansionError as error:
        _raise_operation(
            stage,
            focus.outer if focus is not None else cast(XdmNode, context),
            error.cause,
            origin=error.origin if error.origin is not None else origin,
            pattern=pattern,
            rule=rule,
            check=check,
            detail=str(error),
            focus=focus,
        )


def _subjects(
    session: XsltExpressionSession,
    check: CompiledCheck,
    rule: CompiledRule,
    context: XdmNode,
    focus: _VisitedFocus | None,
    variables: dict[str, XdmSequence],
    pattern: CompiledPattern,
) -> tuple[XdmNode, ...]:
    """Evaluate a check's or rule's subject to XDM nodes.

    No subject means the classic rule context, or the visited node when
    ``visit-each`` is in force.  An explicit empty selection stays empty.  An
    atomic item is not a node and is an operational error, never a silently
    discarded value.  A visited atomic item or synthetic node supplies no
    default subject, so no path or byte span is invented for it.
    """
    subject = check.subject
    origin = check.origin
    if subject is None:
        subject = rule.subject
        origin = rule.origin
    if subject is None:
        if focus is None:
            return (context,)
        return _visited_default_subject(focus)
    try:
        sequence = session.evaluate(
            subject, context=_evaluation_context(context, focus), variables=variables
        )
    except (XsltError, ResourcePolicyError) as error:
        _raise_evaluation(
            "subject",
            context,
            error,
            origin=origin,
            pattern=pattern,
            rule=rule,
            check=check,
            focus=focus,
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
                focus=focus,
            )
        subjects.append(item)
    return tuple(subjects)


def _visited_default_subject(focus: _VisitedFocus) -> tuple[XdmNode, ...]:
    """Return the default subject of one visited item, without invention.

    Only a node that belongs to one of this pattern's actual instance
    documents keeps its identity and true span.  An atomic item cannot be a
    subject.  A constructed temporary tree, a foreign ``doc()`` tree, or any
    other node has no instance location, so each yields the empty selection
    rather than a fabricated path or span.  The native ``visited`` item still
    records it for serialization.
    """
    if isinstance(focus.item, XdmNode) and _is_addressable(focus.item, focus.documents):
        return (focus.item,)
    return ()


def _is_addressable(node: XdmNode, documents: frozenset[XdmDocument]) -> bool:
    """Whether *node* belongs to one of the validated instance documents.

    Document membership is object identity, not a source name or a tree-root
    shape: ``analyze-string``/``parse-xml`` temporary trees, foreign ``doc()``
    trees, and typed-let detached nodes each have their own documents and are
    not instance-addressable.
    """
    return node.document in documents


def _evaluation_context(context: XdmNode, focus: _VisitedFocus | None) -> XdmItem:
    """The context item an expression evaluates at for this check."""
    return context if focus is None else focus.item


def _failure_address(
    context: XdmNode, focus: _VisitedFocus | None
) -> tuple[IssueLocation, str | None]:
    """Return the structured occurrence and owning document for one failure.

    An addressable visited node supplies its own occurrence and document URI.
    Elements and attributes use their source location directly; a text,
    comment, processing-instruction, or document node has no
    ``source_location`` of its own, so its real instance path is rendered by
    the native issue-location helper.  Every non-addressable visited item,
    including a constructed temporary tree node, falls back to the outer rule
    context and that context's own document URI; the visited identity stays on
    the native error fields.
    """
    if (
        focus is not None
        and isinstance(focus.item, XdmNode)
        and _is_addressable(focus.item, focus.documents)
    ):
        return _instance_location(focus.item), focus.item.owner_document_uri
    return _instance_location(context), context.owner_document_uri


def _instance_location(node: XdmNode) -> IssueLocation:
    """Return a node's real occurrence, including non-element contexts.

    An element or attribute owns a source location.  A text, comment,
    processing-instruction, document, or namespace node does not, so the
    native issue-location helper renders its instance path instead of losing
    the address entirely.
    """
    location = node.source_location()
    return _node_issue_location(node) if location is None else location


def _raise_message_error(
    stage: str,
    context: XdmNode,
    error: MessageExpansionError,
    pattern: CompiledPattern,
    rule: CompiledRule,
    check: CompiledCheck,
    focus: _VisitedFocus | None,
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
        focus=focus,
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
    focus: _VisitedFocus | None = None,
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
        focus=focus,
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
    focus: _VisitedFocus | None = None,
) -> NoReturn:
    """Raise one operational validation error with full provenance.

    *context* is the outer matched rule node.  An addressable visited node
    supplies the reported instance location; for an atomic, constructed, or
    foreign item the outer context remains the location and the message names
    the visited ordinal and item.  The rule's schema occurrence and identifiers
    are always retained, and the original failure keeps its code and identity
    as the cause.
    """
    pattern_id = None if pattern is None else pattern.id
    rule_id = None if rule is None else rule.id
    check_id = None if check is None else check.id
    # Only the objects that exist are named; an absent one is never printed
    # as a literal ``None``.
    identified = [
        f"{label} {identifier!r}"
        for label, identifier in (
            ("pattern", pattern_id),
            ("rule", rule_id),
            ("check", check_id),
        )
        if identifier is not None
    ]
    scope = f" for {', '.join(identified)}" if identified else ""
    location, document_uri = _failure_address(context, focus)
    outer = context.source_location()
    reason = detail if detail is not None else ("" if error is None else str(error))
    visit = ""
    if focus is not None:
        visit = f" for visit-each item {focus.ordinal} ({_describe_item(focus)})"
        if (
            isinstance(focus.item, XdmNode)
            and _is_addressable(focus.item, focus.documents)
            and focus.item is not context
        ):
            visit += f"; rule context {_describe_location(_instance_location(context))}"
    message = (
        f"operational error during {stage}{scope} at {_describe_location(location)}"
        f"{visit}: {reason}"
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
        document_uri=document_uri,
        outer_context=outer,
        visited_ordinal=None if focus is None else focus.ordinal,
        visited_item=None if focus is None else _describe_item(focus),
    ) from error


#: The maximum displayed length of one atomic visited item in an error message.
_ITEM_DESCRIPTION_LIMIT = 80
_ITEM_DESCRIPTION_ELLIPSIS = "..."


def _describe_item(focus: _VisitedFocus) -> str:
    """Render one visited item, bounding unbounded atomic text."""
    item = focus.item
    if isinstance(item, XdmNode):
        if _is_addressable(item, focus.documents):
            return f"node {node_location_path(item)}"
        return "a synthetic node"
    value = getattr(item, "string_value", None)
    if isinstance(value, str):
        if len(value) > _ITEM_DESCRIPTION_LIMIT:
            value = (
                value[: _ITEM_DESCRIPTION_LIMIT - len(_ITEM_DESCRIPTION_ELLIPSIS)]
                + _ITEM_DESCRIPTION_ELLIPSIS
            )
        return f"{type(item).__name__} {value}"
    return type(item).__name__


def _describe_location(location: IssueLocation) -> str:
    """Render one instance occurrence for an evaluation error message."""
    path = "/".join(f"{step.name}[{step.index}]" for step in location.path)
    attribute = "" if location.attribute is None else f"/@{location.attribute}"
    return f"{location.source}#{path}{attribute}"
