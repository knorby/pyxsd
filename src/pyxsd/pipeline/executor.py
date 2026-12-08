"""Deterministic sequential execution of checked processing plans."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, cast

from pyxsd.pipeline.adapters import (
    AdapterContext,
    AdapterInput,
    ImportedOccurrence,
    ValidationIssue,
    ValidationReport,
)
from pyxsd.pipeline.documents import OccurrenceSet, PipelineDocument, ValidatedXdmView
from pyxsd.pipeline.errors import (
    CapabilityUnavailable,
    PipelineExecutionError,
    Remediation,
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
    from pyxsd.pipeline.adapters import BindingView
    from pyxsd.resource_policy import ResourcePolicy

__all__ = ["execute_plan"]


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
    message = str(cause)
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
) -> ActionResult:
    return ActionResult(
        node_id,
        ActionStatus.FAILED,
        Validity.NOT_EVALUATED,
        reason=_failure_reason(cause),
        cause=cause,
        attempts=attempts,
    )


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
    """One sequential pass over a plan with memoized successful node results."""

    def __init__(
        self,
        plan: ProcessingPlan,
        document: PipelineDocument,
        resource_policy: ResourcePolicy | None,
    ) -> None:
        self.plan = plan
        self.document = document
        self.resource_policy = resource_policy
        self.failure: tuple[str, BaseException] | None = None
        self._actions: dict[str, ActionResult] = {}
        self._execution_order: list[str] = []
        self._adapter_ids: list[str] = []
        self._adapter_id_set: set[str] = set()
        self._called: set[str] = set()
        self._memo: dict[str, ActionResult] = {}
        self._documents: dict[str, PipelineDocument] = {}
        self._validation_documents: dict[str, tuple[PipelineDocument, ...]] = {}
        self._validation_views: dict[str, tuple[ValidatedXdmView | None, ...]] = {}
        self._native_reports: dict[str, tuple[object, ...]] = {}
        self._views: dict[str, tuple[ValidatedXdmView, ...]] = {}

    def run(self) -> None:
        roots = [self.plan.terminal]
        roots.extend(node.id for node in self.plan.nodes.values() if isinstance(node, SinkNode))
        for root in dict.fromkeys(roots):
            self.evaluate(root)

    def evaluate(self, node_id: str) -> ActionResult:
        memoized = self._memo.get(node_id)
        if memoized is not None:
            return memoized
        node = self.plan.nodes[node_id]
        if isinstance(node, (TransformNode, GateNode, SinkNode)):
            raise NotImplementedError(
                f"{node.kind} node {node_id!r} execution arrives with transforms and sinks"
            )
        if isinstance(node, SelectNode):
            result = self._select(node)
        elif isinstance(node, ImportNode):
            result = self._import(node)
        elif isinstance(node, ValidateNode):
            result = self._validate(node)
        elif isinstance(node, BindNode):
            result = self._bind(node)
        elif isinstance(node, GroupNode):
            result = self._group(node)
        else:
            result = self._fallback(node)
        self._memo[node_id] = result
        self._actions[node_id] = result
        return result

    def result(self, actions: Mapping[str, ActionResult] | None = None) -> PipelineResult:
        current = self._actions if actions is None else actions
        bindings = {
            node_id: action.binding
            for node_id, action in current.items()
            if action.binding is not None
        }
        return PipelineResult(
            _overall_validity(self.plan, current),
            self.document,
            self.document,
            current,
            self._execution_order,
            _aggregate_report(self.plan, self._execution_order, current),
            self._native_reports,
            self._views,
            cast("Mapping[str, BindingView]", bindings),
            {},
            self._provenance(),
        )

    def partial(
        self,
        node_id: str,
        cause: BaseException,
        attempts: Iterable[FallbackAttempt] = (),
    ) -> PipelineResult:
        actions = dict(self._actions)
        actions[node_id] = _failed(node_id, cause, attempts)
        return self.result(actions)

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

    def _context(self, node_id: str) -> AdapterContext:
        return AdapterContext(
            node_id,
            resource_policy=self.resource_policy,
            provenance=self.document.provenance,
        )

    def _call(
        self,
        node_id: str,
        adapter: Any,
        method: Callable[..., Any],
        *args: object,
        **kwargs: object,
    ) -> Any:
        if node_id not in self._called:
            self._called.add(node_id)
            self._execution_order.append(node_id)
        adapter_id = _nonempty_string(adapter.adapter_id, "adapter_id")
        if adapter_id not in self._adapter_id_set:
            self._adapter_id_set.add(adapter_id)
            self._adapter_ids.append(adapter_id)
        self.failure = None
        try:
            return method(*args, **kwargs)
        except Exception as exc:
            self.failure = (node_id, exc)
            raise

    def _select(self, node: SelectNode) -> ActionResult:
        document = self.document
        if node.source != "input":
            # A select source is the original document or a transform; the
            # unsupported-kind arm raises while evaluating the transform.
            self.evaluate(node.source)
        occurrences = self._call(
            node.id,
            node.selector,
            cast(Any, node.selector).evaluate,
            document,
            action_id=node.id,
        )
        self._documents[node.id] = document
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            Validity.NOT_EVALUATED,
            occurrences=occurrences,
        )

    def _import(self, node: ImportNode) -> ActionResult:
        source = self.evaluate(node.source)
        occurrences = source.occurrences
        assert occurrences is not None
        context = self._context(node.id)
        adapter = cast(Any, node.adapter)
        imported = []
        for occurrence in occurrences:
            outcome = self._call(
                node.id,
                adapter,
                adapter.import_occurrence,
                occurrence,
                context,
            )
            imported.append(
                ImportedOccurrence.from_occurrence(
                    occurrence,
                    outcome.document,
                    action_id=node.id,
                    native=outcome.native,
                )
            )
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            Validity.NOT_EVALUATED,
            occurrences=OccurrenceSet(imported),
        )

    def _validation_inputs(self, node: ValidateNode) -> tuple[AdapterInput, ...]:
        if node.source == "input":
            self._validation_documents[node.id] = (self.document,)
            return (AdapterInput(self.document),)
        source_node = self.plan.nodes[node.source]
        source = self.evaluate(node.source)
        if isinstance(source_node, SelectNode):
            occurrences = source.occurrences
            assert occurrences is not None
            document = self._documents[node.source]
            self._validation_documents[node.id] = (document,) * len(occurrences)
            return tuple(
                AdapterInput(document, occurrence=occurrence) for occurrence in occurrences
            )
        if isinstance(source_node, ImportNode):
            occurrences = source.occurrences
            assert occurrences is not None
            imported = [cast(ImportedOccurrence, occurrence) for occurrence in occurrences]
            self._validation_documents[node.id] = tuple(
                occurrence.document for occurrence in imported
            )
            return tuple(
                AdapterInput(occurrence.document, occurrence=occurrence) for occurrence in imported
            )
        documents = self._validation_documents[node.source]
        views = self._validation_views[node.source]
        self._validation_documents[node.id] = documents
        return tuple(
            AdapterInput(document, view=view)
            for document, view in zip(documents, views, strict=True)
        )

    def _validate(self, node: ValidateNode) -> ActionResult:
        inputs = self._validation_inputs(node)
        context = self._context(node.id)
        adapter = cast(Any, node.adapter)
        outcomes = [
            self._call(
                node.id,
                adapter,
                adapter.validate,
                input_,
                context,
            )
            for input_ in inputs
        ]
        if not outcomes:
            validity = Validity.NOT_EVALUATED
        elif any(outcome.validity is Validity.INVALID for outcome in outcomes):
            validity = Validity.INVALID
        else:
            validity = Validity.VALID
        reports = _merge_reports(outcome.report for outcome in outcomes)
        native_reports = tuple(outcome.native_report for outcome in outcomes)
        outcome_views = tuple(outcome.validated_view for outcome in outcomes)
        views = tuple(view for view in outcome_views if view is not None)
        self._validation_views[node.id] = outcome_views
        self._native_reports[node.id] = native_reports
        self._views[node.id] = views
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            validity,
            report=reports,
            native_reports=native_reports,
            views=views,
        )

    def _bind(self, node: BindNode) -> ActionResult:
        self.evaluate(node.source)
        documents = self._validation_documents[node.source]
        views = self._validation_views[node.source]
        context = self._context(node.id)
        adapter = cast(Any, node.adapter)
        bindings = [
            self._call(
                node.id,
                adapter,
                adapter.bind,
                AdapterInput(document, view=view),
                context,
            )
            for document, view in zip(documents, views, strict=True)
        ]
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            Validity.NOT_EVALUATED,
            binding=bindings[0] if len(bindings) == 1 else None,
            bindings=bindings,
        )

    def _group(self, node: GroupNode) -> ActionResult:
        results: list[ActionResult] = []
        stopped = False
        for child in node.children:
            if stopped:
                self._skip(child, node)
                continue
            result = self.evaluate(child)
            results.append(result)
            if node.mode is GroupMode.FIRST_VALID and result.validity is Validity.VALID:
                stopped = True
        validities = [result.validity for result in results]
        validity = (
            _combine_all(validities) if node.mode is GroupMode.ALL else _combine_any(validities)
        )
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            validity,
            report=_merge_reports(result.report for result in results),
        )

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

    def _fallback(self, node: CapabilityFallbackNode) -> ActionResult:
        attempts: list[FallbackAttempt] = []
        last: CapabilityUnavailable | None = None
        for alternative in node.alternatives:
            try:
                result = self.evaluate(alternative)
            except CapabilityUnavailable as error:
                if not _matches(error, node):
                    raise
                attempts.append(FallbackAttempt(alternative, error.codes))
                last = error
                continue
            attempts.append(FallbackAttempt(alternative, ()))
            return ActionResult(
                node.id,
                ActionStatus.EXECUTED,
                result.validity,
                report=result.report,
                native_reports=result.native_reports,
                views=result.views,
                attempts=attempts,
            )
        assert last is not None
        raise PipelineExecutionError(
            node.id,
            self.partial(node.id, last, attempts),
            last,
            last.remediation,
        ) from last


def execute_plan(
    plan: ProcessingPlan,
    document: PipelineDocument,
    *,
    resource_policy: ResourcePolicy | None = None,
    destinations: Mapping[str, object] | None = None,
) -> PipelineResult:
    """Run a checked plan once over an immutable pipeline document.

    Nodes execute sequentially, dependencies first, with each successful node
    result computed once and reused. Groups evaluate their owned children in
    authored order and combine validity by mode. A child skipped by a
    ``first_valid`` group is never executed later in the same run: plan
    definition gives every group child one owner and forbids references into a
    group from outside. Capability fallback catches only a
    :class:`~pyxsd.pipeline.errors.CapabilityUnavailable` whose codes and
    capabilities both intersect the node's declarations.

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
    except Exception as exc:
        failure = run.failure
        if failure is not None and failure[1] is exc:
            action_id, cause = failure
            raise PipelineExecutionError(
                action_id,
                run.partial(action_id, cause),
                cause,
                _failure_remediation(cause),
            ) from cause
        raise
    return run.result()
