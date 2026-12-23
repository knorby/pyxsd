"""Immutable result values returned by deterministic plan execution."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum, auto
from types import MappingProxyType
from typing import TypeAlias, cast

import pyxsd as _pyxsd
import pyxsd.pipeline as _pipeline
from pyxsd.pipeline.adapters import BindingView, ValidationReport
from pyxsd.pipeline.documents import OccurrenceSet, PipelineDocument, ValidatedXdmView
from pyxsd.pipeline.values import FormatRef, Validity, _nonempty_string
from pyxsd.providers import base as _provider_base

__all__ = [
    "ActionResult",
    "ActionStatus",
    "FallbackAttempt",
    "OutputArtifact",
    "PipelineResult",
    "RunProvenance",
]

_EMPTY_REPORT = ValidationReport()
# Python 3.15 dataclasses inspect leading qualified names for ClassVar and
# InitVar. Keep the receipt reference lazy during that inspection.
_OptionalReceipt: TypeAlias = "_pipeline.SinkReceipt | None"
_OptionalExtensionValidation: TypeAlias = "_pyxsd.ExtensionValidation | None"


class ActionStatus(StrEnum):
    """How an action ended during one plan run.

    ``EXECUTED`` means the action completed. A leaf action with at least one
    input ran its adapter; a validation, import, or bind with zero occurrences,
    a group, and a fallback complete without an adapter call of their own.
    ``FAILED`` actions raised an operational failure. ``BLOCKED`` actions were
    prevented by a gate or a blocked upstream action. ``SKIPPED`` actions were short-circuited by a
    ``first_valid`` group without ever running in this run.
    """

    EXECUTED = auto()
    FAILED = auto()
    BLOCKED = auto()
    SKIPPED = auto()


def _name(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a non-empty string")
    return _nonempty_string(value, field)


def _items(value: object, field: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise TypeError(f"{field} must be an iterable of values")
    return tuple(value)


def _strings(value: object, field: str) -> tuple[str, ...]:
    return tuple(_name(entry, field) for entry in _items(value, field))


def _view_slots(value: object, field: str) -> tuple[ValidatedXdmView | None, ...]:
    entries = _items(value, field)
    for entry in entries:
        if entry is not None and type(entry) is not ValidatedXdmView:
            raise TypeError(f"{field} must contain ValidatedXdmView or None values")
    return cast(tuple[ValidatedXdmView | None, ...], entries)


def _binding_views(value: object, field: str) -> tuple[BindingView, ...]:
    entries = _items(value, field)
    for entry in entries:
        if type(entry) is not BindingView:
            raise TypeError(f"{field} must contain BindingView values")
    return cast(tuple[BindingView, ...], entries)


def _validation_slots(value: object, field: str) -> tuple[_OptionalExtensionValidation, ...]:
    entries = _items(value, field)
    if any(entry is not None for entry in entries):
        from pyxsd.extension_validation import ExtensionValidation

        for entry in entries:
            if entry is not None and type(entry) is not ExtensionValidation:
                raise TypeError(f"{field} must contain ExtensionValidation or None values")
    return cast(tuple[_OptionalExtensionValidation, ...], entries)


def _attempts(value: object, field: str) -> tuple[FallbackAttempt, ...]:
    entries = _items(value, field)
    for entry in entries:
        if type(entry) is not FallbackAttempt:
            raise TypeError(f"{field} must contain FallbackAttempt values")
    return cast(tuple[FallbackAttempt, ...], entries)


def _mapping(value: object, field: str) -> Mapping[object, object]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field} must be a mapping")
    return value


def _document(value: object, field: str) -> PipelineDocument:
    if type(value) is not PipelineDocument:
        raise TypeError(f"{field} must be a PipelineDocument")
    return value


def _formats(value: object) -> tuple[FormatRef, ...]:
    entries = _items(value, "intermediate_formats")
    for entry in entries:
        if type(entry) is not FormatRef:
            raise TypeError("intermediate_formats must contain FormatRef values")
    return cast("tuple[FormatRef, ...]", entries)


def _probes(value: object) -> tuple[_provider_base.ProviderProbe, ...]:
    entries = _items(value, "provider_probes")
    for entry in entries:
        if type(entry) is not _provider_base.ProviderProbe:
            raise TypeError("provider_probes must contain ProviderProbe values")
    return cast("tuple[_provider_base.ProviderProbe, ...]", entries)


def _resource_hashes(value: object) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for entry in _items(value, "resource_hashes"):
        pair = _items(entry, "resource_hashes entry")
        if len(pair) != 2:
            raise TypeError("resource_hashes must contain (uri, sha256) pairs")
        pairs.append(
            (
                _name(pair[0], "resource_hashes uri"),
                _name(pair[1], "resource_hashes digest"),
            )
        )
    return tuple(pairs)


@dataclass(frozen=True, slots=True)
class FallbackAttempt:
    """One capability fallback alternative invoked during a run.

    ``alternative_id`` names the tried alternative and ``codes`` is the
    stable code tuple of a matching capability exception. The selected
    alternative, the first that returned a result, records an empty tuple so
    the attempt sequence marks the alternative that produced the node's
    result.
    """

    alternative_id: str
    codes: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "alternative_id", _name(self.alternative_id, "alternative_id"))
        object.__setattr__(self, "codes", _strings(self.codes, "codes"))


@dataclass(frozen=True, slots=True)
class RunProvenance:
    """The structural facts observed while running one plan.

    ``plan_identity`` is the plan's structural SHA-256 identity; it does not
    identify compiled schemas. For this run, ``resource_hashes`` records
    ``(uri, sha256)`` pairs in resource-bag order, and ``adapter_ids`` lists
    each executed adapter once, in first-call order. ``diagnostics`` is empty
    for ordinary D2 execution and carries optional gate, sink, or explicit
    extension provenance reporting.
    A selected-route run additionally records its route ID, the ordered
    intermediate formats from source through target, and the provider probes
    observed while planning and executing. Observed provider versions are
    diagnostics only; they never enter a catalog lock.
    Formula routes also record the formula and implementation IDs, the
    concrete transform IDs, verified ``(name, resource ID, digest)`` entries,
    the selected transport when there is a single representative mode,
    and the transport of each step in chain order.
    """

    plan_identity: str
    resource_hashes: tuple[tuple[str, str], ...]
    adapter_ids: tuple[str, ...]
    diagnostics: tuple[str, ...]
    route_id: str | None = None
    intermediate_formats: tuple[FormatRef, ...] = ()
    provider_probes: tuple[_provider_base.ProviderProbe, ...] = ()
    formula_id: str | None = None
    implementation_id: str | None = None
    transform_ids: tuple[str, ...] = ()
    formula_resources: tuple[tuple[str, str, str], ...] = ()
    transport: str | None = None
    step_transports: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan_identity", _name(self.plan_identity, "plan_identity"))
        object.__setattr__(self, "resource_hashes", _resource_hashes(self.resource_hashes))
        object.__setattr__(self, "adapter_ids", _strings(self.adapter_ids, "adapter_ids"))
        object.__setattr__(self, "diagnostics", _strings(self.diagnostics, "diagnostics"))
        if self.route_id is not None:
            object.__setattr__(self, "route_id", _name(self.route_id, "route_id"))
        object.__setattr__(self, "intermediate_formats", _formats(self.intermediate_formats))
        object.__setattr__(self, "provider_probes", _probes(self.provider_probes))
        for name in ("formula_id", "implementation_id", "transport"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _name(value, name))
        object.__setattr__(self, "transform_ids", _strings(self.transform_ids, "transform_ids"))
        object.__setattr__(
            self, "step_transports", _strings(self.step_transports, "step_transports")
        )
        resources = []
        for entry in _items(self.formula_resources, "formula_resources"):
            parts = _strings(entry, "formula_resources entry")
            if len(parts) != 3:
                raise TypeError(
                    "formula_resources must contain (name, resource ID, digest) entries"
                )
            resources.append(parts)
        object.__setattr__(self, "formula_resources", tuple(resources))


@dataclass(frozen=True, slots=True, init=False)
class ActionResult:
    """One node's recorded outcome for one plan run.

    An ``EXECUTED`` action completed. A leaf action with at least one input ran
    its adapter; a validation, import, or bind with zero occurrences, a group,
    and a fallback complete without an adapter call of their own.

    ``report`` is the common projected report. ``native_reports``,
    ``views`` and ``validations`` keep one slot per fan-out outcome in order,
    with ``None`` for an outcome that produced no native report, view, or
    independent extension validation. ``binding`` is set only
    when exactly one binding was produced, while ``bindings`` keeps all of
    them. ``occurrences`` holds the set produced by a select or import action,
    or the occurrences forwarded by a validation action.
    ``attempts`` records every invoked capability-fallback alternative,
    including the selected alternative with an empty ``codes`` tuple.
    ``reason`` explains a skipped, blocked, or failed action, and ``cause``
    retains the exception of a failed action. ``document`` is set only for an
    executed transform and retains the freshly derived output snapshot.
    """

    node_id: str
    status: ActionStatus
    validity: Validity
    report: ValidationReport
    native_reports: tuple[object, ...]
    views: tuple[ValidatedXdmView | None, ...]
    validations: tuple[_OptionalExtensionValidation, ...]
    binding: BindingView | None
    bindings: tuple[BindingView, ...]
    occurrences: OccurrenceSet | None
    attempts: tuple[FallbackAttempt, ...]
    reason: str | None
    cause: BaseException | None
    document: PipelineDocument | None

    def __init__(
        self,
        node_id: str,
        status: ActionStatus,
        validity: Validity,
        *,
        report: ValidationReport = _EMPTY_REPORT,
        native_reports: Iterable[object] = (),
        views: Iterable[ValidatedXdmView | None] = (),
        validations: Iterable[_OptionalExtensionValidation] = (),
        binding: BindingView | None = None,
        bindings: Iterable[BindingView] = (),
        occurrences: OccurrenceSet | None = None,
        attempts: Iterable[FallbackAttempt] = (),
        reason: str | None = None,
        cause: BaseException | None = None,
        document: PipelineDocument | None = None,
    ) -> None:
        object.__setattr__(self, "node_id", _name(node_id, "node_id"))
        if type(status) is not ActionStatus:
            raise TypeError("status must be an ActionStatus")
        if type(validity) is not Validity:
            raise TypeError("validity must be a Validity")
        if type(report) is not ValidationReport:
            raise TypeError("report must be a ValidationReport")
        if binding is not None and type(binding) is not BindingView:
            raise TypeError("binding must be a BindingView or None")
        if occurrences is not None and type(occurrences) is not OccurrenceSet:
            raise TypeError("occurrences must be an OccurrenceSet or None")
        if reason is not None:
            reason = _name(reason, "reason")
        if cause is not None and not isinstance(cause, BaseException):
            raise TypeError("cause must be a BaseException or None")
        if document is not None and type(document) is not PipelineDocument:
            raise TypeError("document must be a PipelineDocument or None")
        copied_bindings = _binding_views(bindings, "bindings")
        expected_binding = copied_bindings[0] if len(copied_bindings) == 1 else None
        if binding is not expected_binding:
            raise ValueError("binding must be bindings[0] when exactly one binding was produced")
        if status is ActionStatus.EXECUTED:
            if reason is not None or cause is not None:
                raise ValueError("EXECUTED actions cannot have a reason or cause")
        elif status is ActionStatus.FAILED:
            if reason is None or cause is None:
                raise ValueError("FAILED actions require a reason and cause")
        elif reason is None or cause is not None:
            raise ValueError(f"{status.name} actions require a reason and cannot have a cause")
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "validity", validity)
        object.__setattr__(self, "report", report)
        object.__setattr__(self, "native_reports", _items(native_reports, "native_reports"))
        object.__setattr__(self, "views", _view_slots(views, "views"))
        object.__setattr__(self, "validations", _validation_slots(validations, "validations"))
        object.__setattr__(self, "binding", binding)
        object.__setattr__(self, "bindings", copied_bindings)
        object.__setattr__(self, "occurrences", occurrences)
        object.__setattr__(self, "attempts", _attempts(attempts, "attempts"))
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "cause", cause)
        object.__setattr__(self, "document", document)


@dataclass(frozen=True, slots=True, init=False)
class OutputArtifact:
    """A decided sink's status and optional receipt.

    Only an executed sink may carry a receipt. Other statuses require a
    reason and cannot carry a receipt. Invalid types raise :exc:`TypeError`;
    an inconsistent status, reason, or receipt raises :exc:`ValueError`.
    """

    sink_id: str
    destination_key: str
    status: ActionStatus
    receipt: _OptionalReceipt
    reason: str | None = None

    def __init__(
        self,
        sink_id: str,
        destination_key: str,
        status: ActionStatus,
        receipt: _OptionalReceipt,
        reason: str | None = None,
    ) -> None:
        sink_id = _name(sink_id, "sink_id")
        destination_key = _name(destination_key, "destination_key")
        if type(status) is not ActionStatus:
            raise TypeError("status must be an ActionStatus")
        if receipt is not None and type(receipt) is not _pipeline.SinkReceipt:
            raise TypeError("receipt must be a SinkReceipt or None")
        if reason is not None:
            reason = _name(reason, "reason")
        if status is ActionStatus.EXECUTED:
            if reason is not None:
                raise ValueError("executed output cannot have a reason")
        else:
            if reason is None:
                raise ValueError("non-executed output requires a reason")
            if receipt is not None:
                raise ValueError("non-executed output cannot have a receipt")
        object.__setattr__(self, "sink_id", sink_id)
        object.__setattr__(self, "destination_key", destination_key)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "receipt", receipt)
        object.__setattr__(self, "reason", reason)


@dataclass(frozen=True, slots=True, init=False)
class PipelineResult:
    """The complete or partial outcome of running one processing plan.

    ``original_document`` is the snapshot passed to the executor and
    ``final_document`` is the last successfully executed transform's
    document, or the original snapshot if no transform produced a document.

    Mappings are read-only snapshots. ``actions`` iterates in evaluation
    completion order, including blocked and skipped actions. Gate nodes
    have no record; they are evaluated at the transform and named in its
    reason if they block it. ``native_reports``, ``views`` and
    ``validations`` are keyed by every executed validation action; a
    validation executed with zero occurrences is keyed with an empty tuple,
    and ``validations`` keeps one optional T09 stage result per fan-out slot
    with ``None`` when an outcome carries no extension validation.
    ``bindings`` holds one binding per bind action that
    produced exactly one. ``outputs`` maps each decided sink's node ID to
    its :class:`OutputArtifact`, in ascending ID order.
    """

    validity: Validity
    original_document: PipelineDocument
    final_document: PipelineDocument
    actions: Mapping[str, ActionResult]
    execution_order: tuple[str, ...]
    report: ValidationReport
    native_reports: Mapping[str, tuple[object, ...]]
    views: Mapping[str, tuple[ValidatedXdmView | None, ...]]
    validations: Mapping[str, tuple[_OptionalExtensionValidation, ...]]
    bindings: Mapping[str, BindingView]
    outputs: Mapping[str, OutputArtifact]
    provenance: RunProvenance

    def __init__(
        self,
        validity: Validity,
        original_document: PipelineDocument,
        final_document: PipelineDocument,
        actions: Mapping[str, ActionResult],
        execution_order: Iterable[str],
        report: ValidationReport,
        native_reports: Mapping[str, Iterable[object]],
        views: Mapping[str, Iterable[ValidatedXdmView | None]],
        bindings: Mapping[str, BindingView],
        outputs: Mapping[str, OutputArtifact],
        provenance: RunProvenance,
        validations: Mapping[str, Iterable[_OptionalExtensionValidation]] | None = None,
    ) -> None:
        if type(validity) is not Validity:
            raise TypeError("validity must be a Validity")
        if type(report) is not ValidationReport:
            raise TypeError("report must be a ValidationReport")
        if type(provenance) is not RunProvenance:
            raise TypeError("provenance must be a RunProvenance")

        copied_actions: dict[str, ActionResult] = {}
        for key, action in _mapping(actions, "actions").items():
            name = _name(key, "actions key")
            if type(action) is not ActionResult:
                raise TypeError("actions must contain ActionResult values")
            copied_actions[name] = action

        copied_reports: dict[str, tuple[object, ...]] = {}
        for key, reports in _mapping(native_reports, "native_reports").items():
            copied_reports[_name(key, "native_reports key")] = _items(
                reports, "native_reports value"
            )

        copied_views: dict[str, tuple[ValidatedXdmView | None, ...]] = {}
        for key, entries in _mapping(views, "views").items():
            copied_views[_name(key, "views key")] = _view_slots(entries, "views value")

        copied_validations: dict[str, tuple[_OptionalExtensionValidation, ...]] = {}
        if validations is not None:
            for key, entries in _mapping(validations, "validations").items():
                copied_validations[_name(key, "validations key")] = _validation_slots(
                    entries, "validations value"
                )

        copied_bindings: dict[str, BindingView] = {}
        for key, binding in _mapping(bindings, "bindings").items():
            name = _name(key, "bindings key")
            if type(binding) is not BindingView:
                raise TypeError("bindings value must be a BindingView")
            copied_bindings[name] = binding

        copied_outputs: dict[str, OutputArtifact] = {}
        for key, output in _mapping(outputs, "outputs").items():
            if type(output) is not OutputArtifact:
                raise TypeError("outputs value must be an OutputArtifact")
            copied_outputs[_name(key, "outputs key")] = output

        object.__setattr__(self, "validity", validity)
        object.__setattr__(
            self, "original_document", _document(original_document, "original_document")
        )
        object.__setattr__(self, "final_document", _document(final_document, "final_document"))
        object.__setattr__(self, "actions", MappingProxyType(copied_actions))
        object.__setattr__(self, "execution_order", _strings(execution_order, "execution_order"))
        object.__setattr__(self, "report", report)
        object.__setattr__(self, "native_reports", MappingProxyType(copied_reports))
        object.__setattr__(self, "views", MappingProxyType(copied_views))
        object.__setattr__(self, "validations", MappingProxyType(copied_validations))
        object.__setattr__(self, "bindings", MappingProxyType(copied_bindings))
        object.__setattr__(self, "outputs", MappingProxyType(dict(sorted(copied_outputs.items()))))
        object.__setattr__(self, "provenance", provenance)
