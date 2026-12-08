"""Deterministic sequential execution of checked processing plans."""

from __future__ import annotations

from collections.abc import Generator, Iterable, Mapping
from typing import TYPE_CHECKING, Any, cast

from pyxsd.pipeline.adapters import (
    AdapterContext,
    AdapterInput,
    BindingView,
    ImportedOccurrence,
    ImportOutcome,
    ValidationIssue,
    ValidationOutcome,
    ValidationReport,
)
from pyxsd.pipeline.documents import (
    Occurrence,
    OccurrenceSet,
    PipelineDocument,
    ValidatedXdmView,
)
from pyxsd.pipeline.errors import (
    AdapterExecutionError,
    CapabilityUnavailable,
    PipelineExecutionError,
    Remediation,
    _exception_text,
)
from pyxsd.pipeline.plans import (
    BindNode,
    CapabilityFallbackNode,
    GateNode,
    GroupMode,
    GroupNode,
    ImportNode,
    ProcessingPlan,
    SelectNode,
    SinkNode,
    TransformNode,
    ValidateNode,
)
from pyxsd.pipeline.results import (
    ActionResult,
    ActionStatus,
    FallbackAttempt,
    PipelineResult,
    RunProvenance,
)
from pyxsd.pipeline.values import Validity, _nonempty_string

if TYPE_CHECKING:
    from pyxsd.resource_policy import ResourcePolicy

__all__ = ["execute_plan"]

_LeafNode = SelectNode | ImportNode | ValidateNode | BindNode


class _AdapterFailure(Exception):
    """An adapter invocation failed; the original exception is the cause."""

    def __init__(self, node_id: str, cause: Exception) -> None:
        super().__init__(node_id)
        self.node_id = node_id
        self.cause = cause


class _NodeFailure(Exception):
    """A node failed outside its adapter call; never fallback-matched."""

    def __init__(self, node_id: str, cause: Exception) -> None:
        super().__init__(node_id)
        self.node_id = node_id
        self.cause = cause


def _merge_reports(reports: Iterable[ValidationReport]) -> ValidationReport:
    return ValidationReport(issue for report in reports for issue in report.issues)


def _combine_all(validities: list[Validity]) -> Validity:
    if any(validity is Validity.INVALID for validity in validities):
        return Validity.INVALID
    if all(validity is Validity.VALID for validity in validities):
        return Validity.VALID
    return Validity.NOT_EVALUATED


def _combine_any(validities: list[Validity]) -> Validity:
    if any(validity is Validity.VALID for validity in validities):
        return Validity.VALID
    if any(validity is Validity.INVALID for validity in validities):
        return Validity.INVALID
    return Validity.NOT_EVALUATED


def _failure_reason(cause: BaseException) -> str:
    message = _exception_text(cause)
    return f"{type(cause).__name__}: {message}" if message else type(cause).__name__


def _failure_remediation(cause: BaseException) -> Remediation | None:
    return cause.remediation if isinstance(cause, CapabilityUnavailable) else None


def _matches(error: CapabilityUnavailable, node: CapabilityFallbackNode) -> bool:
    return bool(set(error.codes) & set(node.codes)) and bool(
        set(error.capabilities) & set(node.capabilities)
    )


def _failed(
    node_id: str,
    cause: BaseException,
    attempts: Iterable[FallbackAttempt] = (),
    *,
    native_reports: Iterable[object] = (),
    views: Iterable[ValidatedXdmView | None] = (),
    occurrences: OccurrenceSet | None = None,
    bindings: Iterable[BindingView] = (),
) -> ActionResult:
    binding_list = tuple(bindings)
    return ActionResult(
        node_id,
        ActionStatus.FAILED,
        Validity.NOT_EVALUATED,
        native_reports=native_reports,
        views=views,
        binding=binding_list[0] if len(binding_list) == 1 else None,
        bindings=binding_list,
        occurrences=occurrences,
        reason=_failure_reason(cause),
        cause=cause,
        attempts=attempts,
    )


def _failure_cause(error: Exception) -> Exception:
    return error.cause if isinstance(error, (_AdapterFailure, _NodeFailure)) else error


def _leaf_dependency(node: _LeafNode) -> str | None:
    if isinstance(node, (SelectNode, ValidateNode)):
        return None if node.source == "input" else node.source
    return node.source


def _owned_nodes(plan: ProcessingPlan) -> set[str]:
    owned: set[str] = set()
    for node in plan.nodes.values():
        if isinstance(node, (GroupNode, CapabilityFallbackNode)):
            owned.update(node.dependencies)
    return owned


def _overall_validity(plan: ProcessingPlan, actions: Mapping[str, ActionResult]) -> Validity:
    owned = _owned_nodes(plan)
    validities = [
        actions[node_id].validity
        for node_id, node in plan.nodes.items()
        if node_id not in owned
        and isinstance(node, (ValidateNode, GroupNode, CapabilityFallbackNode))
        and node_id in actions
    ]
    if any(validity is Validity.INVALID for validity in validities):
        return Validity.INVALID
    if any(validity is Validity.VALID for validity in validities):
        return Validity.VALID
    return Validity.NOT_EVALUATED


def _aggregate_report(
    plan: ProcessingPlan,
    execution_order: Iterable[str],
    actions: Mapping[str, ActionResult],
) -> ValidationReport:
    issues: list[ValidationIssue] = []
    for node_id in execution_order:
        action = actions.get(node_id)
        if action is not None and isinstance(plan.nodes[node_id], ValidateNode):
            issues.extend(action.report.issues)
    return ValidationReport(issues)


class _Run:
    """One sequential pass over a plan with incremental, memoized records.

    Evaluation uses an explicit generator stack rather than Python recursion
    per plan level, so a long dependency chain is limited by memory rather
    than the interpreter recursion limit. Successful node results and adapter
    failures are memoized by node ID. Action records enter the result as soon
    as they are known, including a fallback's attempts and progress.
    """

    def __init__(
        self,
        plan: ProcessingPlan,
        document: PipelineDocument,
        resource_policy: ResourcePolicy | None,
    ) -> None:
        self.plan = plan
        self.document = document
        self.resource_policy = resource_policy
        self._actions: dict[str, ActionResult] = {}
        self._record_order: dict[str, int] = {}
        self._sequence = 0
        self._execution_order: list[str] = []
        self._adapter_ids: list[str] = []
        self._adapter_id_set: set[str] = set()
        self._called: set[str] = set()
        self._memo: dict[str, ActionResult] = {}
        self._failures: dict[str, _AdapterFailure | _NodeFailure] = {}
        self._documents: dict[str, PipelineDocument] = {}
        self._validation_documents: dict[str, tuple[PipelineDocument, ...]] = {}
        self._validation_views: dict[str, tuple[ValidatedXdmView | None, ...]] = {}
        self._validation_occurrences: dict[str, tuple[Occurrence | None, ...]] = {}
        self._native_reports: dict[str, tuple[object, ...]] = {}
        self._views: dict[str, tuple[ValidatedXdmView | None, ...]] = {}

    def run(self) -> None:
        roots = [self.plan.terminal]
        roots.extend(node.id for node in self.plan.nodes.values() if isinstance(node, SinkNode))
        for root in dict.fromkeys(roots):
            self.evaluate(root)

    def evaluate(self, node_id: str) -> ActionResult:
        stack: list[Generator[str, Any, ActionResult]] = [self._node_gen(node_id)]
        pending_value: ActionResult | None = None
        pending_error: BaseException | None = None
        while stack:
            generator = stack[-1]
            try:
                if pending_error is not None:
                    error, pending_error = pending_error, None
                    requested = generator.throw(error)
                else:
                    value, pending_value = pending_value, None
                    requested = generator.send(value)
            except StopIteration as stop:
                pending_value = stop.value
                stack.pop()
                continue
            except Exception as exc:
                pending_error = exc
                stack.pop()
                continue
            stack.append(self._node_gen(requested))
            pending_value = None
            pending_error = None
        if pending_error is not None:
            raise pending_error
        assert pending_value is not None
        return pending_value

    def result(self) -> PipelineResult:
        bindings = {
            node_id: action.binding
            for node_id, action in self._actions.items()
            if action.binding is not None
        }
        return PipelineResult(
            _overall_validity(self.plan, self._actions),
            self.document,
            self.document,
            self._actions,
            self._execution_order,
            _aggregate_report(self.plan, self._execution_order, self._actions),
            self._native_reports,
            self._views,
            cast("Mapping[str, BindingView]", bindings),
            {},
            self._provenance(),
        )

    def _provenance(self) -> RunProvenance:
        resources = self.document.resources
        hashes: tuple[tuple[str, str], ...] = (
            ()
            if resources is None
            else tuple((resource.uri, resource.sha256) for resource in resources.resources)
        )
        return RunProvenance(
            self.plan.identity,
            hashes,
            tuple(self._adapter_ids),
            (),
        )

    def _next_sequence(self) -> int:
        sequence = self._sequence
        self._sequence += 1
        return sequence

    def _record(self, node_id: str, action: ActionResult) -> None:
        if node_id not in self._actions:
            self._record_order[node_id] = self._next_sequence()
        self._actions[node_id] = action

    def _adapter_failure(self, node_id: str, cause: Exception) -> _AdapterFailure:
        self._record(node_id, _failed(node_id, cause))
        failure = _AdapterFailure(node_id, cause)
        self._failures[node_id] = failure
        return failure

    def _node_failure(self, node_id: str, cause: Exception) -> _NodeFailure:
        self._record(node_id, _failed(node_id, cause))
        failure = _NodeFailure(node_id, cause)
        self._failures[node_id] = failure
        return failure

    def _context(self, node_id: str) -> AdapterContext:
        return AdapterContext(
            node_id,
            resource_policy=self.resource_policy,
            provenance=self.document.provenance,
        )

    def _adapter_step(
        self,
        node_id: str,
        adapter: Any,
        method_name: str,
        expected_type: type,
        *args: object,
        use_context: bool = True,
        **kwargs: object,
    ) -> Any:
        # Context construction, attribute lookup, and the adapter ID lookup
        # are non-invocation failures: FAILED and never fallback-eligible.
        try:
            context = self._context(node_id) if use_context else None
            method = getattr(adapter, method_name)
            adapter_id = _nonempty_string(adapter.adapter_id, "adapter_id")
        except Exception as exc:
            raise self._node_failure(node_id, exc) from exc
        if node_id not in self._called:
            self._called.add(node_id)
            self._execution_order.append(node_id)
        if adapter_id not in self._adapter_id_set:
            self._adapter_id_set.add(adapter_id)
            self._adapter_ids.append(adapter_id)
        # Only the invocation itself is fallback-eligible.
        try:
            result = method(*args, context, **kwargs) if use_context else method(*args, **kwargs)
        except Exception as exc:
            raise self._adapter_failure(node_id, exc) from exc
        try:
            if type(result) is not expected_type:
                inspection_error = None
                try:
                    class_name = type(result).__name__
                    if not issubclass(type(class_name), str):
                        raise TypeError("received class __name__ must be a string")
                    description = f"returned {class_name}"
                except Exception as exc:
                    inspection_error = exc
                    description = "returned a value whose class could not be described"
                raise AdapterExecutionError(
                    f"{method_name} {description}; expected {expected_type.__name__}",
                    adapter_id=adapter_id,
                    reason="conversion",
                ) from inspection_error
        except Exception as exc:
            raise self._node_failure(node_id, exc) from exc
        return result

    def _skip(self, child_id: str, group: GroupNode) -> None:
        self._actions.setdefault(
            child_id,
            ActionResult(
                child_id,
                ActionStatus.SKIPPED,
                Validity.NOT_EVALUATED,
                reason=f"short-circuited after a valid child in first_valid group {group.id!r}",
            ),
        )
        self._record_order.setdefault(child_id, self._next_sequence())

    def _node_gen(self, node_id: str) -> Generator[str, Any, ActionResult]:
        memoized = self._memo.get(node_id)
        if memoized is not None:
            return memoized
        failure = self._failures.get(node_id)
        if failure is not None:
            raise failure
        node = self.plan.nodes[node_id]
        if isinstance(node, (TransformNode, GateNode, SinkNode)):
            raise NotImplementedError(
                f"{node.kind} node {node_id!r} execution arrives with transforms and sinks"
            )

        if isinstance(node, GroupNode):
            results: list[ActionResult] = []
            stopped = False
            try:
                for child in node.children:
                    if stopped:
                        self._skip(child, node)
                        continue
                    child_result = yield child
                    assert child_result is not None
                    results.append(child_result)
                    if (
                        node.mode is GroupMode.FIRST_VALID
                        and child_result.validity is Validity.VALID
                    ):
                        stopped = True
            except Exception as error:
                self._record(node.id, _failed(node.id, _failure_cause(error)))
                raise
            final = self._group_result(node, results)
        elif isinstance(node, CapabilityFallbackNode):
            attempts: list[FallbackAttempt] = []
            last: CapabilityUnavailable | None = None
            for alternative in node.alternatives:
                try:
                    alternative_result = yield alternative
                except _AdapterFailure as adapter_failure:
                    cause = adapter_failure.cause
                    if isinstance(cause, CapabilityUnavailable) and _matches(cause, node):
                        attempts.append(FallbackAttempt(alternative, cause.codes))
                        last = cause
                        continue
                    self._record(node.id, _failed(node.id, cause, attempts))
                    raise
                except Exception as error:
                    self._record(node.id, _failed(node.id, _failure_cause(error), attempts))
                    raise
                assert alternative_result is not None
                attempts.append(FallbackAttempt(alternative, ()))
                final = ActionResult(
                    node.id,
                    ActionStatus.EXECUTED,
                    alternative_result.validity,
                    report=alternative_result.report,
                    native_reports=alternative_result.native_reports,
                    views=alternative_result.views,
                    attempts=attempts,
                )
                self._memo[node.id] = final
                self._record(node.id, final)
                return final
            assert last is not None
            self._record(node.id, _failed(node.id, last, attempts))
            raise PipelineExecutionError(
                node.id,
                self.result(),
                last,
                last.remediation,
            ) from last
        else:
            dependency = _leaf_dependency(node)
            dependency_result = (yield dependency) if dependency is not None else None
            final = self._leaf_result(node, dependency_result)

        self._memo[node_id] = final
        self._record(node_id, final)
        return final

    def _leaf_result(self, node: _LeafNode, dependency_result: ActionResult | None) -> ActionResult:
        if isinstance(node, SelectNode):
            return self._select_result(node)
        if isinstance(node, ImportNode):
            return self._import_result(node, dependency_result)
        if isinstance(node, ValidateNode):
            return self._validate_result(node, dependency_result)
        return self._bind_result(node, dependency_result)

    def _select_result(self, node: SelectNode) -> ActionResult:
        document = self.document
        occurrences = self._adapter_step(
            node.id,
            node.selector,
            "evaluate",
            OccurrenceSet,
            document,
            use_context=False,
            action_id=node.id,
        )
        self._documents[node.id] = document
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            Validity.NOT_EVALUATED,
            occurrences=occurrences,
        )

    def _import_result(
        self, node: ImportNode, dependency_result: ActionResult | None
    ) -> ActionResult:
        assert dependency_result is not None
        occurrences = dependency_result.occurrences
        assert occurrences is not None
        imported: list[ImportedOccurrence] = []
        try:
            for occurrence in occurrences:
                outcome = self._adapter_step(
                    node.id,
                    node.adapter,
                    "import_occurrence",
                    ImportOutcome,
                    occurrence,
                )
                imported.append(
                    ImportedOccurrence.from_occurrence(
                        occurrence,
                        outcome.document,
                        action_id=node.id,
                        native=outcome.native,
                    )
                )
        except (_AdapterFailure, _NodeFailure) as failure:
            self._record(
                node.id,
                _failed(node.id, failure.cause, occurrences=OccurrenceSet(imported)),
            )
            raise
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            Validity.NOT_EVALUATED,
            occurrences=OccurrenceSet(imported),
        )

    def _validation_inputs(
        self, node: ValidateNode, dependency_result: ActionResult | None
    ) -> tuple[AdapterInput, ...]:
        if node.source == "input":
            self._validation_documents[node.id] = (self.document,)
            self._validation_occurrences[node.id] = (None,)
            return (AdapterInput(self.document),)
        assert dependency_result is not None
        source_node = self.plan.nodes[node.source]
        if isinstance(source_node, SelectNode):
            occurrences = dependency_result.occurrences
            assert occurrences is not None
            document = self._documents[node.source]
            self._validation_documents[node.id] = (document,) * len(occurrences)
            self._validation_occurrences[node.id] = tuple(occurrences)
            return tuple(
                AdapterInput(document, occurrence=occurrence) for occurrence in occurrences
            )
        if isinstance(source_node, ImportNode):
            occurrences = dependency_result.occurrences
            assert occurrences is not None
            imported = [cast(ImportedOccurrence, occurrence) for occurrence in occurrences]
            self._validation_documents[node.id] = tuple(
                occurrence.document for occurrence in imported
            )
            self._validation_occurrences[node.id] = tuple(imported)
            return tuple(
                AdapterInput(occurrence.document, occurrence=occurrence) for occurrence in imported
            )
        documents = self._validation_documents[node.source]
        views = self._validation_views[node.source]
        forwarded_occurrences = self._validation_occurrences[node.source]
        self._validation_documents[node.id] = documents
        self._validation_occurrences[node.id] = forwarded_occurrences
        return tuple(
            AdapterInput(document, occurrence=occurrence, view=view)
            for document, occurrence, view in zip(
                documents, forwarded_occurrences, views, strict=True
            )
        )

    def _validate_result(
        self, node: ValidateNode, dependency_result: ActionResult | None
    ) -> ActionResult:
        inputs = self._validation_inputs(node, dependency_result)
        # Direct fan-out carries an occurrence set even when no slot completes.
        has_occurrences = isinstance(
            self.plan.nodes.get(node.source), (SelectNode, ImportNode)
        ) or any(input_.occurrence is not None for input_ in inputs)
        outcomes: list[ValidationOutcome] = []
        native_reports: list[object] = []
        views: list[ValidatedXdmView | None] = []
        occurrences: list[Occurrence | None] = []
        try:
            for input_ in inputs:
                outcome = self._adapter_step(
                    node.id,
                    node.adapter,
                    "validate",
                    ValidationOutcome,
                    input_,
                )
                outcomes.append(outcome)
                native_reports.append(outcome.native_report)
                views.append(outcome.validated_view)
                occurrences.append(input_.occurrence)
        except (_AdapterFailure, _NodeFailure) as failure:
            forwarded = [occurrence for occurrence in occurrences if occurrence is not None]
            partial_occurrences = OccurrenceSet(forwarded) if has_occurrences else None
            self._validation_views[node.id] = tuple(views)
            self._validation_occurrences[node.id] = tuple(occurrences)
            self._native_reports[node.id] = tuple(native_reports)
            self._views[node.id] = tuple(views)
            self._record(
                node.id,
                _failed(
                    node.id,
                    failure.cause,
                    native_reports=native_reports,
                    views=views,
                    occurrences=partial_occurrences,
                ),
            )
            raise
        if not outcomes:
            validity = Validity.NOT_EVALUATED
        elif any(outcome.validity is Validity.INVALID for outcome in outcomes):
            validity = Validity.INVALID
        else:
            validity = Validity.VALID
        reports = _merge_reports(outcome.report for outcome in outcomes)
        report_slots: tuple[object, ...] = tuple(native_reports)
        view_slots: tuple[ValidatedXdmView | None, ...] = tuple(views)
        forwarded = [occurrence for occurrence in occurrences if occurrence is not None]
        action_occurrences = OccurrenceSet(forwarded) if has_occurrences else None
        self._validation_views[node.id] = view_slots
        self._validation_occurrences[node.id] = tuple(occurrences)
        self._native_reports[node.id] = report_slots
        self._views[node.id] = view_slots
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            validity,
            report=reports,
            native_reports=report_slots,
            views=view_slots,
            occurrences=action_occurrences,
        )

    def _bind_result(self, node: BindNode, dependency_result: ActionResult | None) -> ActionResult:
        assert dependency_result is not None
        documents = self._validation_documents[node.source]
        views = self._validation_views[node.source]
        bindings: list[BindingView] = []
        try:
            if views:
                if any(view is not None for view in views):
                    for document, view in zip(documents, views, strict=True):
                        if view is None:
                            continue
                        bindings.append(
                            self._adapter_step(
                                node.id,
                                node.adapter,
                                "bind",
                                BindingView,
                                AdapterInput(document, view=view),
                            )
                        )
                else:
                    bindings.append(
                        self._adapter_step(
                            node.id,
                            node.adapter,
                            "bind",
                            BindingView,
                            AdapterInput(documents[0], view=None),
                        )
                    )
        except (_AdapterFailure, _NodeFailure) as failure:
            self._record(node.id, _failed(node.id, failure.cause, bindings=bindings))
            raise
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            Validity.NOT_EVALUATED,
            binding=bindings[0] if len(bindings) == 1 else None,
            bindings=bindings,
        )

    def _group_result(self, node: GroupNode, results: list[ActionResult]) -> ActionResult:
        validities = [result.validity for result in results]
        validity = (
            _combine_all(validities) if node.mode is GroupMode.ALL else _combine_any(validities)
        )
        ordered = sorted(results, key=lambda result: self._record_order[result.node_id])
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            validity,
            report=_merge_reports(result.report for result in ordered),
        )


def execute_plan(
    plan: ProcessingPlan,
    document: PipelineDocument,
    *,
    resource_policy: ResourcePolicy | None = None,
    destinations: Mapping[str, object] | None = None,
) -> PipelineResult:
    """Run a checked plan once over an immutable pipeline document.

    Nodes execute sequentially, dependencies first, with each successful node
    result computed once and reused. Evaluation uses an explicit worklist, so
    a plan's depth is not limited by the interpreter recursion limit. Groups
    evaluate their owned children in authored order and combine validity by
    mode; their common reports merge direct children in execution order. A
    child skipped by a ``first_valid`` group is never executed later in the
    same run: plan definition gives every group child one owner and forbids
    references into a group from outside. Capability fallback catches only a
    :class:`~pyxsd.pipeline.errors.CapabilityUnavailable` raised by an adapter
    invocation whose codes and capabilities both intersect the node's
    declarations.

    An adapter exception is an operational failure: the raised
    :class:`~pyxsd.pipeline.errors.PipelineExecutionError` carries the action
    ID, the failing adapter's original exception, and a partial
    :class:`~pyxsd.pipeline.results.PipelineResult`. Invalidity is a result,
    never an exception. Process-control exceptions propagate unchanged.

    D2 execution supports select, import, validate, bind, group, and capability
    fallback nodes. Transform, gate, and sink nodes raise
    :exc:`NotImplementedError`; destination preflight belongs to the sink task.

    :raises TypeError: If the plan, document, or resource policy has the wrong
        shape, or if ``destinations`` is not ``None``.
    :raises NotImplementedError: If a transform, gate, or sink node is reached.
    :raises PipelineExecutionError: If an adapter raises, including a policy
        refusal, a parse failure, or an exhausted capability fallback.
    """
    if type(plan) is not ProcessingPlan:
        raise TypeError("plan must be a ProcessingPlan")
    if type(document) is not PipelineDocument:
        raise TypeError("document must be a PipelineDocument")
    if destinations is not None:
        raise TypeError("destinations are not supported until transforms and sinks execute")
    if resource_policy is not None:
        # Reuse the context's structural policy check before any adapter runs.
        AdapterContext(plan.terminal, resource_policy=resource_policy)
    run = _Run(plan, document, resource_policy)
    try:
        run.run()
    except _AdapterFailure as failure:
        cause = failure.cause
        raise PipelineExecutionError(
            failure.node_id,
            run.result(),
            cause,
            _failure_remediation(cause),
        ) from cause
    except _NodeFailure as failure:
        cause = failure.cause
        raise PipelineExecutionError(
            failure.node_id,
            run.result(),
            cause,
            _failure_remediation(cause),
        ) from cause
    return run.result()
