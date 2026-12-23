"""Deterministic sequential execution of checked processing plans."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Mapping
from typing import Any, cast

import pyxsd as _pyxsd
from pyxsd.pipeline.adapters import (
    AdapterContext,
    AdapterInput,
    BindingView,
    ImportedOccurrence,
    ImportOutcome,
    TransformInput,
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
    DestinationError,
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
    OutputArtifact,
    PipelineResult,
    RunProvenance,
)
from pyxsd.pipeline.sinks import Destination, SinkReceipt
from pyxsd.pipeline.values import DocumentProvenance, Validity, _nonempty_string

__all__ = ["execute_plan"]

_LeafNode = SelectNode | ImportNode | ValidateNode | BindNode | SinkNode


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


def _effective_outcome_validity(outcome: ValidationOutcome) -> Validity:
    """Combine the base stage with enforced additive rules for pipeline gates."""
    validity = outcome.validity
    validation = outcome.validation
    if validation is None:
        return validity
    if validity is Validity.INVALID or validation.base_valid is False:
        return Validity.INVALID
    if validation.policy.extension_validation == "enforce" and validation.violation_count:
        return Validity.INVALID
    if validation.status == "stale" or validation.required_incomplete:
        return Validity.NOT_EVALUATED
    return validity


def _failure_reason(cause: BaseException) -> str:
    message = _exception_text(cause)
    return f"{type(cause).__name__}: {message}" if message else type(cause).__name__


def _class_name(value: object) -> str:
    name = type(value).__name__
    if not issubclass(type(name), str):
        raise TypeError("received class __name__ must be a string")
    return str.__str__(name)


def _key_description(key: object) -> str:
    try:
        return str.__str__(repr(key))
    except Exception:
        try:
            return f"<{_class_name(key)} key>"
        except Exception:
            return "<unrepresentable key>"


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
    report: ValidationReport | None = None,
    native_reports: Iterable[object] = (),
    views: Iterable[ValidatedXdmView | None] = (),
    validations: Iterable[object] = (),
    occurrences: OccurrenceSet | None = None,
    bindings: Iterable[BindingView] = (),
) -> ActionResult:
    binding_list = tuple(bindings)
    return ActionResult(
        node_id,
        ActionStatus.FAILED,
        Validity.NOT_EVALUATED,
        report=ValidationReport() if report is None else report,
        native_reports=native_reports,
        views=views,
        validations=validations,  # type: ignore[arg-type]
        binding=binding_list[0] if len(binding_list) == 1 else None,
        bindings=binding_list,
        occurrences=occurrences,
        reason=_failure_reason(cause),
        cause=cause,
        attempts=attempts,
    )


def _failure_cause(error: Exception) -> Exception:
    return error.cause if isinstance(error, (_AdapterFailure, _NodeFailure)) else error


def _blocked(
    node_id: str, upstream_id: str, *, attempts: Iterable[FallbackAttempt] = ()
) -> ActionResult:
    return ActionResult(
        node_id,
        ActionStatus.BLOCKED,
        Validity.NOT_EVALUATED,
        reason=f"blocked by upstream action {upstream_id!r}",
        attempts=attempts,
    )


def _leaf_dependency(node: _LeafNode) -> str | None:
    if isinstance(node, (SelectNode, ValidateNode, SinkNode)):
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
        resource_policy: _pyxsd.ResourcePolicy | None,
    ) -> None:
        self.plan = plan
        self.document = document
        self.final_document = document
        self.resource_policy = resource_policy
        self.destinations: dict[str, Destination] = {}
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
        self._validations: dict[str, tuple[object, ...]] = {}
        self._binding_provenance: dict[str, DocumentProvenance] = {}
        self._receipts: dict[str, SinkReceipt] = {}
        self._post_action_ids = {
            post
            for node in plan.nodes.values()
            if isinstance(node, GroupNode)
            for post in node._post_actions
        }

    def preflight(self, destinations: Mapping[str, Destination] | None) -> None:
        if destinations is None:
            destinations = {}
        if not isinstance(destinations, Mapping):
            raise TypeError("destinations must be a mapping or None")

        sinks = [node for node in self.plan.nodes.values() if isinstance(node, SinkNode)]
        required = {sink.destination for sink in sinks}
        invalid_keys: set[str] = set()
        duplicates: set[str] = set()
        supplied: dict[str, Destination] = {}
        for raw_key, value in destinations.items():
            if not issubclass(type(raw_key), str):
                invalid_keys.add(_key_description(raw_key))
                continue
            key = str.__str__(raw_key)
            if key in supplied:
                duplicates.add(key)
            supplied[key] = value
        missing = required - supplied.keys()
        unexpected = supplied.keys() - required
        wrong_type = {key for key, value in supplied.items() if not isinstance(value, Destination)}
        affected = missing | duplicates | wrong_type
        offending = affected | unexpected | invalid_keys
        if offending:
            details = []
            for label, keys in (
                ("missing destination keys", missing),
                ("unexpected destination keys", unexpected),
                ("duplicate destination keys", duplicates),
                ("destination keys requiring Destination values", wrong_type),
                ("non-string destination keys", invalid_keys),
            ):
                if keys:
                    details.append(f"{label}: {', '.join(map(repr, sorted(keys)))}")
            cause = ValueError("; ".join(details))
            default = sinks[0].id if sinks else self.plan.terminal
            node_id = next((sink.id for sink in sinks if sink.destination in affected), default)
            remediation = Remediation(
                "Supply one Destination for each sink key.",
                configuration_keys=(f"destinations.{key}" for key in sorted(offending)),
            )
            raise DestinationError(node_id, self.result(), cause, remediation) from cause
        self.destinations = supplied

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
        outputs = {}
        for node_id, action in self._actions.items():
            node = self.plan.nodes[node_id]
            if isinstance(node, SinkNode):
                outputs[node_id] = OutputArtifact(
                    node_id,
                    node.destination,
                    action.status,
                    self._receipts.get(node_id),
                    action.reason,
                )
        return PipelineResult(
            _overall_validity(self.plan, self._actions),
            self.document,
            self.final_document,
            self._actions,
            self._execution_order,
            _aggregate_report(self.plan, self._execution_order, self._actions),
            self._native_reports,
            self._views,
            cast("Mapping[str, BindingView]", bindings),
            outputs,
            self._provenance(),
            validations=cast(Any, self._validations),
        )

    def _provenance(self) -> RunProvenance:
        resources = self.document.resources
        hashes: tuple[tuple[str, str], ...] = (
            ()
            if resources is None
            else tuple((resource.uri, resource.sha256) for resource in resources.resources)
        )
        diagnostics: list[str] = []
        for node_id, action in self._actions.items():
            node = self.plan.nodes.get(node_id)
            adapter = getattr(node, "adapter", None)
            namespace = getattr(adapter, "extension_namespace", None)
            if namespace is None:
                continue
            assert adapter is not None
            kind = adapter.extension_kind
            source = adapter.extension_source
            diagnostics.append(
                f"{namespace}: {kind} {node_id} from {source} [{action.status.value}]"
            )
        return RunProvenance(
            self.plan.identity,
            hashes,
            tuple(self._adapter_ids),
            tuple(diagnostics),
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

    def _node_failure(
        self,
        node_id: str,
        cause: Exception,
        attempts: Iterable[FallbackAttempt] = (),
    ) -> _NodeFailure:
        self._record(node_id, _failed(node_id, cause, attempts))
        failure = _NodeFailure(node_id, cause)
        self._failures[node_id] = failure
        return failure

    def _source_document(self, source: str) -> PipelineDocument:
        return self.document if source == "input" else self._documents[source]

    def _adapter_step(
        self,
        node_id: str,
        adapter: Any,
        method_name: str,
        expected_type: type,
        *args: object,
        use_context: bool = True,
        provenance: DocumentProvenance | None = None,
        destination_key: str | None = None,
        prepare: Callable[[str], tuple[object, ...]] | None = None,
        **kwargs: object,
    ) -> Any:
        # Context construction, attribute lookup, and the adapter ID lookup
        # are non-invocation failures: FAILED and never fallback-eligible.
        try:
            context = (
                AdapterContext(
                    node_id,
                    resource_policy=self.resource_policy,
                    provenance=provenance,
                    destination_key=destination_key,
                )
                if use_context
                else None
            )
            method = getattr(adapter, method_name)
            adapter_id = _nonempty_string(adapter.adapter_id, "adapter_id")
            if prepare is not None:
                args = prepare(adapter_id)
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
                    description = f"returned {_class_name(result)}"
                except Exception as exc:
                    inspection_error = exc
                    description = "returned a value whose class could not be described"
                raise AdapterExecutionError(
                    f"{method_name} {description}; expected {expected_type.__name__}",
                    adapter_id=adapter_id,
                    reason="shape" if expected_type is PipelineDocument else "conversion",
                ) from inspection_error
            if expected_type is PipelineDocument:
                self._check_transform_document(
                    cast(PipelineDocument, result),
                    cast(TransformInput, args[0]),
                    node_id,
                    adapter_id,
                )
            elif expected_type is SinkReceipt:
                self._check_sink_receipt(
                    cast(SinkReceipt, result), node_id, destination_key, adapter_id
                )
        except Exception as exc:
            raise self._node_failure(node_id, exc) from exc
        return result

    @staticmethod
    def _check_transform_document(
        returned: PipelineDocument, input: TransformInput, node_id: str, adapter_id: str
    ) -> None:
        document = input.document
        provenance = returned.provenance
        if (
            returned is document
            or provenance.action_id != node_id
            or not any(parent is document.provenance for parent in provenance.parents)
        ):
            raise AdapterExecutionError(
                "transform must return a fresh document derived from its input with this action ID",
                adapter_id=adapter_id,
                reason="provenance",
            )

    @staticmethod
    def _check_sink_receipt(
        receipt: SinkReceipt, node_id: str, destination_key: str | None, adapter_id: str
    ) -> None:
        for field, actual, expected in (
            ("sink_id", receipt.sink_id, node_id),
            ("destination_key", receipt.destination_key, destination_key),
        ):
            if actual != expected:
                raise AdapterExecutionError(
                    f"SinkReceipt.{field} must match the sink context",
                    adapter_id=adapter_id,
                    reason="conversion",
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
        self._record_order.setdefault(child_id, self._next_sequence())

    def _node_gen(self, node_id: str) -> Generator[str, Any, ActionResult]:
        memoized = self._memo.get(node_id)
        if memoized is not None:
            return memoized
        failure = self._failures.get(node_id)
        if failure is not None:
            raise failure
        node = self.plan.nodes[node_id]
        if isinstance(node, GateNode):
            return (yield node.action)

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
                for post_action in node._post_actions:  # noqa: UP028 - send() receives results
                    yield post_action
            except Exception as error:
                self._record(node.id, _failed(node.id, _failure_cause(error)))
                raise
            blocked = next(
                (result for result in results if result.status is ActionStatus.BLOCKED), None
            )
            final = (
                self._group_result(node, results)
                if blocked is None
                else _blocked(node.id, blocked.node_id)
            )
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
                if alternative_result.status is ActionStatus.BLOCKED:
                    final = _blocked(node.id, alternative, attempts=attempts)
                else:
                    attempts.append(FallbackAttempt(alternative, ()))
                    final = ActionResult(
                        node.id,
                        ActionStatus.EXECUTED,
                        alternative_result.validity,
                        report=alternative_result.report,
                        native_reports=alternative_result.native_reports,
                        views=alternative_result.views,
                        validations=alternative_result.validations,
                        attempts=attempts,
                    )
                self._memo[node.id] = final
                self._record(node.id, final)
                return final
            assert last is not None
            raise self._node_failure(node.id, last, attempts) from last
        elif isinstance(node, TransformNode):
            final = yield from self._transform_gen(node)
        else:
            dependency = _leaf_dependency(node)
            dependency_result = (yield dependency) if dependency is not None else None
            if dependency_result is not None and dependency_result.status is ActionStatus.BLOCKED:
                final = _blocked(node.id, dependency_result.node_id)
            else:
                if isinstance(node, BindNode) and node.gates:
                    blocked_upstream, blocking_gate, incomplete = yield from self._gate_check(
                        node.gates
                    )
                else:
                    blocked_upstream, blocking_gate, incomplete = None, None, None
                if blocked_upstream is not None:
                    final = _blocked(node.id, blocked_upstream)
                elif blocking_gate is not None:
                    final = ActionResult(
                        node.id,
                        ActionStatus.BLOCKED,
                        Validity.NOT_EVALUATED,
                        reason=f"blocked by gate {blocking_gate!r} ({Validity.INVALID})",
                    )
                elif incomplete is not None:
                    self._raise_incomplete(node.id, incomplete)
                else:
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
        if isinstance(node, SinkNode):
            return self._sink_result(node)
        return self._bind_result(node, dependency_result)

    def _select_result(self, node: SelectNode) -> ActionResult:
        document = self._source_document(node.source)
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
                    provenance=occurrence.origin,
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
        if node.source == "input" or isinstance(self.plan.nodes.get(node.source), TransformNode):
            document = self._source_document(node.source)
            self._validation_documents[node.id] = (document,)
            self._validation_occurrences[node.id] = (None,)
            return (AdapterInput(document),)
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
        validations: list[object] = []
        occurrences: list[Occurrence | None] = []
        try:
            for input_ in inputs:
                outcome = self._adapter_step(
                    node.id,
                    node.adapter,
                    "validate",
                    ValidationOutcome,
                    input_,
                    provenance=input_.document.provenance,
                )
                outcomes.append(outcome)
                native_reports.append(outcome.native_report)
                views.append(outcome.validated_view)
                validations.append(outcome.validation)
                occurrences.append(input_.occurrence)
        except (_AdapterFailure, _NodeFailure) as failure:
            forwarded = [occurrence for occurrence in occurrences if occurrence is not None]
            partial_occurrences = OccurrenceSet(forwarded) if has_occurrences else None
            self._validation_views[node.id] = tuple(views)
            self._validation_occurrences[node.id] = tuple(occurrences)
            self._native_reports[node.id] = tuple(native_reports)
            self._views[node.id] = tuple(views)
            self._validations[node.id] = tuple(validations)
            self._record(
                node.id,
                _failed(
                    node.id,
                    failure.cause,
                    report=_merge_reports(outcome.report for outcome in outcomes),
                    native_reports=native_reports,
                    views=views,
                    validations=validations,
                    occurrences=partial_occurrences,
                ),
            )
            raise
        if not outcomes:
            validity = Validity.NOT_EVALUATED
        else:
            effective = [_effective_outcome_validity(outcome) for outcome in outcomes]
            if any(item is Validity.INVALID for item in effective):
                validity = Validity.INVALID
            elif any(item is Validity.NOT_EVALUATED for item in effective):
                validity = Validity.NOT_EVALUATED
            else:
                validity = Validity.VALID
        reports = _merge_reports(outcome.report for outcome in outcomes)
        report_slots: tuple[object, ...] = tuple(native_reports)
        view_slots: tuple[ValidatedXdmView | None, ...] = tuple(views)
        validation_slots: tuple[object, ...] = tuple(validations)
        forwarded = [occurrence for occurrence in occurrences if occurrence is not None]
        action_occurrences = OccurrenceSet(forwarded) if has_occurrences else None
        self._validation_views[node.id] = view_slots
        self._validation_occurrences[node.id] = tuple(occurrences)
        self._native_reports[node.id] = report_slots
        self._views[node.id] = view_slots
        self._validations[node.id] = validation_slots
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            validity,
            report=reports,
            native_reports=report_slots,
            views=view_slots,
            validations=validation_slots,  # type: ignore[arg-type]
            occurrences=action_occurrences,
        )

    def _bind_result(self, node: BindNode, dependency_result: ActionResult | None) -> ActionResult:
        assert dependency_result is not None
        documents = self._validation_documents[node.source]
        views = self._validation_views[node.source]
        bindings: list[BindingView] = []

        def bind_document(document: PipelineDocument, view: ValidatedXdmView | None) -> None:
            bindings.append(
                self._adapter_step(
                    node.id,
                    node.adapter,
                    "bind",
                    BindingView,
                    AdapterInput(document, view=view),
                    provenance=document.provenance,
                )
            )
            # A sink may only consume a singleton, so only the most recent
            # binding's provenance is needed.
            self._binding_provenance[node.id] = document.provenance

        try:
            if views:
                if any(view is not None for view in views):
                    for document, view in zip(documents, views, strict=True):
                        if view is not None:
                            bind_document(document, view)
                else:
                    bind_document(documents[0], None)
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
        # A bind child reports NOT_EVALUATED itself; its verdict is the
        # validity of the validation it binds from. Count that source
        # validity (even when the source is not itself a group child, so
        # a failed validation reached through a bind cannot be hidden by
        # an unrelated passing sibling). When the source is also a group
        # child the duplicate contribution is harmless to the verdict.
        validities: list[Validity] = []
        for result, child in zip(results, node.children, strict=False):
            child_node = self.plan.nodes[child]
            if isinstance(child_node, BindNode):
                validities.append(self._actions[child_node.source].validity)
            else:
                validities.append(result.validity)
        validity = (
            _combine_all(validities) if node.mode is GroupMode.ALL else _combine_any(validities)
        )
        ordered = sorted(results, key=lambda result: self._record_order[result.node_id])
        return ActionResult(
            node.id,
            ActionStatus.EXECUTED,
            validity,
            report=_merge_reports(result.report for result in ordered),
            validations=tuple(
                validation for result in ordered for validation in result.validations
            ),
        )

    def _binding_port(self, port: str, adapter_id: str) -> BindingView:
        bindings = self._actions[port].bindings
        if len(bindings) != 1:
            raise AdapterExecutionError(
                f"binding port {port!r} requires exactly one BindingView",
                adapter_id=adapter_id,
                reason="view",
            )
        return bindings[0]

    def _view_port(self, port: str, adapter_id: str) -> ValidatedXdmView:
        views = self._actions[port].views
        if len(views) != 1 or (view := views[0]) is None:
            raise AdapterExecutionError(
                f"view port {port!r} requires exactly one ValidatedXdmView",
                adapter_id=adapter_id,
                reason="view",
            )
        return view

    @staticmethod
    def _incomplete_validation(action: ActionResult) -> object | None:
        for validation in action.validations:
            if validation is not None and (
                not validation.current
                or validation.status == "stale"
                or validation.required_incomplete
            ):
                return validation
        return None

    def _raise_incomplete(self, node_id: str, validation: object) -> None:
        from pyxsd.extension_validation import ExtensionValidationIncompleteError

        error = ExtensionValidationIncompleteError(
            "extension validation is incomplete",
            validation=validation,  # type: ignore[arg-type]
        )
        raise self._node_failure(node_id, error)

    def _gate_check(
        self, gates: tuple[str, ...]
    ) -> Generator[str, Any, tuple[str | None, str | None, object | None]]:
        blocked_upstream = None
        blocking_gate = None
        incomplete = None
        for gate_id in sorted(gates):
            action = yield gate_id
            if action.status is ActionStatus.BLOCKED and blocked_upstream is None:
                blocked_upstream = action.node_id
            if action.validity is Validity.INVALID and blocking_gate is None:
                blocking_gate = gate_id
            if incomplete is None:
                incomplete = self._incomplete_validation(action)
        return blocked_upstream, blocking_gate, incomplete

    def _transform_gen(self, node: TransformNode) -> Generator[str, Any, ActionResult]:
        blocked_dependencies = []
        for dependency in sorted(node.dependencies[len(node.gates) :]):
            action = yield dependency
            if action.status is ActionStatus.BLOCKED:
                blocked_dependencies.append(action.node_id)
        if blocked_dependencies:
            return _blocked(node.id, blocked_dependencies[0])

        blocked_upstream, blocking_gate, incomplete = yield from self._gate_check(node.gates)
        if blocked_upstream is not None:
            return _blocked(node.id, blocked_upstream)
        if blocking_gate is not None:
            return ActionResult(
                node.id,
                ActionStatus.BLOCKED,
                Validity.NOT_EVALUATED,
                reason=f"blocked by gate {blocking_gate!r} ({Validity.INVALID})",
            )
        if incomplete is not None:
            self._raise_incomplete(node.id, incomplete)

        if node.gates:
            for port in sorted(node.bindings):
                binding = self._actions[port].binding
                if binding is not None and binding.validity is Validity.INVALID:
                    return ActionResult(
                        node.id,
                        ActionStatus.BLOCKED,
                        Validity.NOT_EVALUATED,
                        reason=f"blocked by invalid binding {port!r}",
                    )
        document = self._source_document(node.source)

        def prepare(adapter_id: str) -> tuple[TransformInput]:
            bindings = {port: self._binding_port(port, adapter_id) for port in node.bindings}
            views = {port: self._view_port(port, adapter_id) for port in node.views}
            return (TransformInput(document, bindings, views),)

        derived = self._adapter_step(
            node.id,
            node.adapter,
            "transform",
            PipelineDocument,
            provenance=document.provenance,
            prepare=prepare,
        )
        self._documents[node.id] = derived
        if node.id not in self._post_action_ids:
            self.final_document = derived
        return ActionResult(
            node.id, ActionStatus.EXECUTED, Validity.NOT_EVALUATED, document=derived
        )

    def _sink_result(self, node: SinkNode) -> ActionResult:
        source = self.plan.nodes.get(node.source)
        if isinstance(source, BindNode):
            validation_action = self._actions[source.source]
            incomplete = self._incomplete_validation(validation_action)
            if incomplete is not None:
                self._raise_incomplete(node.id, incomplete)
            if validation_action.validity is Validity.INVALID:
                return ActionResult(
                    node.id,
                    ActionStatus.BLOCKED,
                    Validity.NOT_EVALUATED,
                    reason=f"blocked by validation {source.source!r} (invalid)",
                )
        document = None if isinstance(source, BindNode) else self._source_document(node.source)
        provenance = (
            self._binding_provenance.get(node.source) if document is None else document.provenance
        )

        def prepare(adapter_id: str) -> tuple[PipelineDocument | BindingView, Destination]:
            artifact = self._binding_port(node.source, adapter_id) if document is None else document
            return artifact, self.destinations[node.destination]

        self._receipts[node.id] = self._adapter_step(
            node.id,
            node.adapter,
            "write",
            SinkReceipt,
            provenance=provenance,
            destination_key=node.destination,
            prepare=prepare,
        )
        return ActionResult(node.id, ActionStatus.EXECUTED, Validity.NOT_EVALUATED)


def execute_plan(
    plan: ProcessingPlan,
    document: PipelineDocument,
    *,
    resource_policy: _pyxsd.ResourcePolicy | None = None,
    destinations: Mapping[str, Destination] | None = None,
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

    :raises TypeError: If the plan, document, or resource policy has the wrong
        shape, or if ``destinations`` is neither a mapping nor ``None``.
    :raises ~pyxsd.pipeline.errors.DestinationError: If destinations do not match the sinks.
    :raises ~pyxsd.pipeline.errors.PipelineExecutionError: If an adapter raises, including a policy
        refusal, a parse failure, or an exhausted capability fallback.
    """
    if type(plan) is not ProcessingPlan:
        raise TypeError("plan must be a ProcessingPlan")
    if type(document) is not PipelineDocument:
        raise TypeError("document must be a PipelineDocument")
    if resource_policy is not None:
        # Reuse the context's structural policy check before any adapter runs.
        AdapterContext(plan.terminal, resource_policy=resource_policy)
    run = _Run(plan, document, resource_policy)
    run.preflight(destinations)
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
