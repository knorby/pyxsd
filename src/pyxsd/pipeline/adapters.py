"""Immutable input, diagnostic, and result values for pipeline adapters."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import ClassVar, Protocol, TypeAlias, TypeVar, runtime_checkable

import pyxsd as _pyxsd
import pyxsd.pipeline as _pipeline
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import DataLocation
from pyxsd.pipeline.documents import Occurrence, PathStep, PipelineDocument, ValidatedXdmView
from pyxsd.pipeline.values import DocumentProvenance, Validity, _nonempty_string

__all__ = [
    "AdapterContext",
    "AdapterInput",
    "BindingAdapter",
    "BindingView",
    "CallableTransform",
    "ImportAdapter",
    "ImportOutcome",
    "ImportedOccurrence",
    "SinkAdapter",
    "TransformAdapter",
    "TransformInput",
    "ValidationIssue",
    "ValidationLocation",
    "ValidationOutcome",
    "ValidationReport",
    "ValidatorAdapter",
    "project_rule_diagnostics",
]

_EMPTY_BUDGETS: tuple[()] = ()
# Keep Python 3.15's dataclass inspection from triggering lazy imports.
_OptionalDocument: TypeAlias = "_pyxsd.Document | None"
_OptionalExtensionValidation: TypeAlias = "_pyxsd.ExtensionValidation | None"


def _freeze_extension_builder(extensions: object, extension_policy: object = None) -> object:
    """Return an owned, immutable-content selection carrying its effective policy."""
    if extensions is None and extension_policy is None:
        return None
    from pyxsd.extension_policy import _resolve_policy
    from pyxsd.extensions import Extensions

    if extensions is not None and not isinstance(extensions, Extensions):
        raise TypeError("extensions must be an Extensions value or None")
    policy = _resolve_policy(extension_policy, builder=extensions)  # type: ignore[arg-type]
    frozen = Extensions(extension_policy=policy)
    if extensions is not None:
        frozen.include(extensions)
    return frozen


def _extension_payload(value: object) -> object:
    if isinstance(value, tuple):
        return [_extension_payload(item) for item in value]
    return value


def _extension_choice_digest(extensions: object) -> str | None:
    """Hash a frozen selection's declarations and effective policy."""
    if extensions is None:
        return None
    from pyxsd.extensions import Extensions

    if not isinstance(extensions, Extensions):
        raise TypeError("extensions must be an Extensions value or None")
    inventory = extensions.describe().to_manifest()
    policy = extensions.extension_policy
    policy_data = None
    if policy is not None:
        policy_data = {
            item.name: _extension_payload(getattr(policy, item.name)) for item in fields(policy)
        }
    payload = json.dumps(
        {"inventory": inventory, "policy": policy_data},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True, init=False)
class AdapterContext:
    """Run context for one action.

    ``provenance`` identifies the document the step works on: the input
    document for validation, binding, or transformation; the occurrence's
    origin for import; and the artifact's document for sinks, including
    the document used to produce a binding artifact.
    ``destination_key`` is the sink's caller-supplied key and is ``None``
    outside sink steps. When supplied it must be a non-empty plain
    :class:`str`. A resource policy must expose callable ``read`` and
    ``parse`` methods; construction
    keeps the policy by identity without invoking it. On a policy refusal,
    XSD, RELAX NG, and JSON Schema propagate the policy error, while
    Schematron retains it as the cause of its evaluation error. Budget names
    must be non-empty strings; limits must be non-negative integers (excluding
    booleans and integer subclasses). The budget mapping is copied in name
    order. Invalid types raise :exc:`TypeError`; empty names and negative
    limits raise :exc:`ValueError`.
    """

    action_id: str
    # A structurally valid resource policy need not be hashable.
    resource_policy: _pyxsd.ResourcePolicy | None = field(hash=False)
    _budgets: tuple[tuple[str, int], ...]
    provenance: DocumentProvenance | None
    destination_key: str | None

    def __init__(
        self,
        action_id: str,
        *,
        resource_policy: _pyxsd.ResourcePolicy | None = None,
        budgets: Mapping[str, int] | tuple[()] = (),
        provenance: DocumentProvenance | None = None,
        destination_key: str | None = None,
    ) -> None:
        action_id = _nonempty_string(action_id, "action_id")
        if resource_policy is not None:
            for member in ("read", "parse"):
                if not callable(getattr(resource_policy, member, None)):
                    raise TypeError(f"resource_policy must expose a callable {member} method")
        limits: dict[str, int] = {}
        if budgets is not _EMPTY_BUDGETS:
            if not isinstance(budgets, Mapping):
                raise TypeError("budgets must be a mapping of names to limits")
            for name, limit in budgets.items():
                name = _nonempty_string(name, "budget name")
                if type(limit) is not int:
                    raise TypeError(f"budget {name!r} must be an integer")
                if limit < 0:
                    raise ValueError(f"budget {name!r} must be non-negative")
                limits[name] = limit
        if provenance is not None and type(provenance) is not DocumentProvenance:
            raise TypeError("provenance must be a DocumentProvenance or None")
        if destination_key is not None:
            if type(destination_key) is not str:
                raise TypeError("destination_key must be a string")
            destination_key = _nonempty_string(destination_key, "destination_key")
        object.__setattr__(self, "action_id", action_id)
        object.__setattr__(self, "resource_policy", resource_policy)
        object.__setattr__(self, "_budgets", tuple(sorted(limits.items())))
        object.__setattr__(self, "provenance", provenance)
        object.__setattr__(self, "destination_key", destination_key)

    @property
    def budgets(self) -> Mapping[str, int]:
        """A read-only mapping of budget limits in ascending name order."""
        return MappingProxyType(dict(self._budgets))


@dataclass(frozen=True, slots=True)
class ImportOutcome:
    """An imported document and its optional native value, retained by identity.

    :raises TypeError: If ``document`` is not an exact :class:`PipelineDocument`.
    """

    document: PipelineDocument
    native: object | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.document) is not PipelineDocument:
            raise TypeError("document must be a PipelineDocument")


@dataclass(frozen=True, slots=True)
class ImportedOccurrence(Occurrence):
    """Source selection evidence paired with its imported document and native value.

    ``node_id``, ``path``, and ``ordinal`` locate the selection in the source
    document, whose provenance is ``origin``, and ``action_id`` names the
    import. The import node's ``source`` names the select action; that
    action's result retains the original occurrences with their select ID.

    A non-exact :class:`PipelineDocument` raises :exc:`TypeError`.
    """

    document: PipelineDocument
    native: object | None

    def __post_init__(self) -> None:
        Occurrence.__post_init__(self)
        if type(self.document) is not PipelineDocument:
            raise TypeError("document must be a PipelineDocument")

    @classmethod
    def from_occurrence(
        cls,
        occurrence: Occurrence,
        document: PipelineDocument,
        *,
        action_id: str,
        native: object | None = None,
    ) -> ImportedOccurrence:
        """Keep the selection's identity and location while naming the import action.

        :raises TypeError: If ``occurrence`` is not an exact :class:`Occurrence`
            or ``action_id`` is not a non-empty string.
        """
        if type(occurrence) is not Occurrence:
            raise TypeError("occurrence must be an Occurrence")
        try:
            action_id = _nonempty_string(action_id, "action_id")
        except ValueError as exc:
            raise TypeError(str(exc)) from exc
        return cls(
            occurrence.item,
            action_id,
            occurrence.origin,
            occurrence.ordinal,
            occurrence.node_id,
            occurrence.path,
            document,
            native,
        )


def _check_occurrence(occurrence: Occurrence | None) -> None:
    if occurrence is not None and type(occurrence) not in (Occurrence, ImportedOccurrence):
        raise TypeError("occurrence must be an Occurrence, ImportedOccurrence, or None")


def _check_view(view: ValidatedXdmView | None, name: str) -> None:
    if view is not None and type(view) is not ValidatedXdmView:
        raise TypeError(f"{name} must be a ValidatedXdmView or None")


@dataclass(frozen=True, slots=True)
class AdapterInput:
    """An input snapshot with optional selection and prior validation evidence.

    Whole-document calls omit ``occurrence``. A selection may be an exact
    :class:`Occurrence` or :class:`ImportedOccurrence`. The document,
    occurrence, and view are retained by identity; unsupported types raise
    :exc:`TypeError`.
    """

    document: PipelineDocument
    occurrence: Occurrence | None = field(default=None, kw_only=True)
    view: ValidatedXdmView | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.document) is not PipelineDocument:
            raise TypeError("document must be a PipelineDocument")
        _check_occurrence(self.occurrence)
        _check_view(self.view, "view")


@dataclass(frozen=True, slots=True)
class ValidationLocation:
    """The known parts of a diagnostic address.

    ``node_id`` identifies a node in the captured validated view for XSD
    and RELAX NG, or in the supplied tree for Schematron. For JSON Schema
    it is the source occurrence's node ID as text. ``path`` is a tuple of
    structured XML steps that can be compared across engines. ``pointer`` is
    a JSON Pointer (the empty string identifies the JSON root).
    ``native`` retains the original address when
    available. An invalid field type raises :exc:`TypeError`; an empty node
    ID or malformed pointer raises :exc:`ValueError`.
    """

    node_id: str | None = None
    path: tuple[PathStep, ...] | None = None
    pointer: str | None = None
    native: object | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.node_id is not None:
            object.__setattr__(self, "node_id", _nonempty_string(self.node_id, "node_id"))
        if self.path is not None:
            if not isinstance(self.path, tuple):
                raise TypeError("path must be a tuple of PathStep values or None")
            path = tuple(self.path)
            for step in path:
                if not isinstance(step, PathStep):
                    raise TypeError("path must contain PathStep values")
            object.__setattr__(self, "path", path)
        if self.pointer is not None:
            if not isinstance(self.pointer, str):
                raise TypeError("pointer must be a string or None")
            pointer = str.__str__(self.pointer)
            if re.fullmatch(r"(?:/(?:[^~]|~[01])*)?", pointer) is None:
                raise ValueError("pointer must be a JSON Pointer")
            object.__setattr__(self, "pointer", pointer)


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """One common diagnostic alongside its optional native evidence.

    Native adapters use ``xsd-invalid``, ``relaxng-invalid``,
    ``schematron-invalid``, and ``json-schema-invalid`` to identify the
    grammar. Native warnings and errors use the same code for a grammar;
    consult the native report for phase and severity.

    ``code`` is non-empty; ``location`` must be an exact
    :class:`ValidationLocation`, even when no address is known.
    For an additive rule, ``native`` retains the normalized finding with
    its precision, origin, annotations, and related source occurrences.
    """

    code: str
    message: str
    location: ValidationLocation = field(kw_only=True)
    native: object | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _nonempty_string(self.code, "code"))
        if not isinstance(self.message, str):
            raise TypeError("message must be a string")
        object.__setattr__(self, "message", str.__str__(self.message))
        if type(self.location) is not ValidationLocation:
            raise TypeError("location must be a ValidationLocation")


@dataclass(frozen=True, slots=True, init=False)
class ValidationReport:
    """The projected diagnostics in native report order.

    Issue codes identify the grammar that produced them. The native report
    keeps the phase and severity behind a projected warning or error.

    The issues are copied into an immutable tuple. A member other than an
    exact :class:`ValidationIssue` raises :exc:`TypeError`.
    """

    issues: tuple[ValidationIssue, ...]

    def __init__(self, issues: Iterable[ValidationIssue] = ()) -> None:
        collected = tuple(issues)
        for issue in collected:
            if type(issue) is not ValidationIssue:
                raise TypeError("issues must contain ValidationIssue values")
        object.__setattr__(self, "issues", collected)

    def __len__(self) -> int:
        return len(self.issues)

    def __iter__(self) -> Iterator[ValidationIssue]:
        return iter(self.issues)


def project_rule_diagnostics(validation: _pyxsd.ExtensionValidation) -> ValidationReport:
    """Project the normalized rule stage without modifying either native report.

    The phase, code, location, and evidence remain those of the rule, even
    when a report-only policy permits the pipeline to continue.

    :raises ~pyxsd.PyXSDError: If the findings describe a stale revision.
    """
    if not validation.current:
        raise PyXSDError("stale rule diagnostics; revalidate the document")
    issues = []
    for issue in validation.report.issues:
        source = issue.location
        location = ValidationLocation(
            path=None if source is None or isinstance(source, DataLocation) else source.path,
            pointer=source.pointer if isinstance(source, DataLocation) else None,
            native=source,
        )
        issues.append(ValidationIssue(issue.code, issue.message, location=location, native=issue))
    return ValidationReport(issues)


def _check_validity(validity: Validity) -> None:
    if type(validity) is not Validity:
        raise TypeError("validity must be a Validity")
    if validity is Validity.NOT_EVALUATED:
        raise ValueError("validity must be VALID or INVALID")


@dataclass(frozen=True, slots=True)
class ValidationOutcome:
    """The result of an executed validation, retaining native objects as supplied.

    ``validity`` must be :attr:`~pyxsd.pipeline.values.Validity.VALID` or
    :attr:`~pyxsd.pipeline.values.Validity.INVALID`.
    ``report`` and any ``validated_view`` must have their exact declared
    types. An occurrence may be an exact :class:`Occurrence` or
    :class:`ImportedOccurrence`. ``validation`` optionally retains the
    independent additive stage result attached to the native document.
    Its findings follow the base diagnostics in ``report``.
    Invalid types raise :exc:`TypeError`;
    :attr:`~pyxsd.pipeline.values.Validity.NOT_EVALUATED` raises :exc:`ValueError`.
    """

    validity: Validity
    report: ValidationReport
    native_report: object | None = field(default=None, kw_only=True)
    native_document: object | None = field(default=None, kw_only=True)
    validated_view: ValidatedXdmView | None = field(default=None, kw_only=True)
    binding: object | None = field(default=None, kw_only=True)
    occurrence: Occurrence | None = field(default=None, kw_only=True)
    validation: _OptionalExtensionValidation = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        _check_validity(self.validity)
        if type(self.report) is not ValidationReport:
            raise TypeError("report must be a ValidationReport")
        _check_view(self.validated_view, "validated_view")
        _check_occurrence(self.occurrence)
        if self.validation is not None:
            from pyxsd.extension_validation import ExtensionValidation

            if type(self.validation) is not ExtensionValidation:
                raise TypeError("validation must be an ExtensionValidation or None")
            if self.validation.policy.extension_validation != "off":
                projected = project_rule_diagnostics(self.validation)
                retained = {id(issue.native) for issue in self.report}
                additional = tuple(issue for issue in projected if id(issue.native) not in retained)
                if additional:
                    object.__setattr__(
                        self, "report", ValidationReport((*self.report, *additional))
                    )


@dataclass(frozen=True, slots=True)
class BindingView:
    """A named binding and the validation action from which it was produced.

    The binding value is retained untouched, including for an invalid result.
    ``bound_document`` optionally retains the checked native document whose
    root is ``value``. Names must be non-empty; the optional validated view
    must have the exact declared type. Invalid field types raise
    :exc:`TypeError`; an empty name, a mismatched root, or
    :attr:`~pyxsd.pipeline.values.Validity.NOT_EVALUATED` raises :exc:`ValueError`.
    """

    name: str
    value: object
    validity: Validity
    source_action: str
    validated_view: ValidatedXdmView | None = field(default=None, kw_only=True)
    bound_document: _OptionalDocument = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _nonempty_string(self.name, "name"))
        _check_validity(self.validity)
        object.__setattr__(
            self, "source_action", _nonempty_string(self.source_action, "source_action")
        )
        _check_view(self.validated_view, "validated_view")
        if self.bound_document is not None:
            from pyxsd.document import Document

            if not isinstance(self.bound_document, Document):
                raise TypeError("bound_document must be a Document or None")
            if self.value is not self.bound_document.root:
                raise ValueError("value must be bound_document.root")


@runtime_checkable
class ImportAdapter(Protocol):
    """Structural interface for importing one selected XDM occurrence.

    The adapter ID names the component kind; the optional digest identifies
    its canonical configuration. Both are stable across calls. The returned
    value must be an exact :class:`ImportOutcome`; a subclass instance is an
    operational failure of the import node.
    """

    @property
    def adapter_id(self) -> str: ...

    @property
    def config_digest(self) -> str | None: ...

    def import_occurrence(self, occurrence: Occurrence, context: AdapterContext) -> ImportOutcome:
        """Import the occurrence or raise on operational failure."""
        ...


@runtime_checkable
class ValidatorAdapter(Protocol):
    """Structural interface for validating an input snapshot or occurrence.

    The adapter ID names the component kind; the optional digest identifies
    its canonical configuration. Both are stable across calls. The returned
    value must be an exact :class:`ValidationOutcome`; a subclass instance is
    an operational failure of the validation node.
    """

    @property
    def adapter_id(self) -> str: ...

    @property
    def config_digest(self) -> str | None: ...

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        """Return validity evidence for this action, or raise on operational failure."""
        ...


@runtime_checkable
class BindingAdapter(Protocol):
    """Structural interface for exposing a native binding as a named view.

    The adapter ID names the component kind; the optional digest identifies
    its canonical configuration. Both are stable across calls. The returned
    value must be an exact :class:`BindingView`; a subclass instance is an
    operational failure of the bind node.
    """

    @property
    def adapter_id(self) -> str: ...

    @property
    def config_digest(self) -> str | None: ...

    def bind(self, input: AdapterInput, context: AdapterContext) -> BindingView:
        """Return the named native value, or raise on operational failure."""
        ...


_PortValue = TypeVar("_PortValue", BindingView, ValidatedXdmView)


def _port_snapshot(
    values: Mapping[str, _PortValue], field_name: str, expected: type[_PortValue]
) -> Mapping[str, _PortValue]:
    if not isinstance(values, Mapping):
        raise TypeError(f"{field_name} must be a mapping")
    copied = {}
    for key, value in values.items():
        if not isinstance(key, str) or type(value) is not expected:
            raise TypeError(
                f"{field_name} requires string keys and exact {expected.__name__} values"
            )
        copied[str.__str__(key)] = value
    return MappingProxyType(dict(sorted(copied.items())))


@dataclass(frozen=True, slots=True, init=False)
class TransformInput:
    """A document snapshot and its named binding and validated XDM views.

    Both mappings are read-only copies in ascending key order. Views and
    occurrences are retained by identity. A document, view, or occurrence
    of a non-exact type, or an invalid mapping, raises :exc:`TypeError`.
    """

    document: PipelineDocument
    bindings: Mapping[str, BindingView]
    validated_views: Mapping[str, ValidatedXdmView]
    occurrences: tuple[Occurrence, ...]

    def __init__(
        self,
        document: PipelineDocument,
        bindings: Mapping[str, BindingView],
        validated_views: Mapping[str, ValidatedXdmView],
        occurrences: Iterable[Occurrence] = (),
    ) -> None:
        if type(document) is not PipelineDocument:
            raise TypeError("document must be a PipelineDocument")
        if not isinstance(occurrences, Iterable):
            raise TypeError("occurrences must be an iterable of Occurrence values")
        entries = tuple(occurrences)
        for occurrence in entries:
            if type(occurrence) is not Occurrence:
                raise TypeError("occurrences must contain exact Occurrence values")
        object.__setattr__(self, "document", document)
        object.__setattr__(self, "bindings", _port_snapshot(bindings, "bindings", BindingView))
        object.__setattr__(
            self,
            "validated_views",
            _port_snapshot(validated_views, "validated_views", ValidatedXdmView),
        )
        object.__setattr__(self, "occurrences", entries)


@runtime_checkable
class TransformAdapter(Protocol):
    """Structural interface for deriving a new document snapshot.

    The adapter must return an exact :class:`PipelineDocument` with the
    transform's action ID and the input's provenance as a direct parent.
    Use ``input.document.replace_xdm(xdm, action_id=context.action_id)``.
    """

    @property
    def adapter_id(self) -> str: ...

    @property
    def config_digest(self) -> str | None: ...

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Return a fresh document or raise on operational failure."""
        ...


@runtime_checkable
class SinkAdapter(Protocol):
    """Structural interface for delivering an artifact to a caller's destination.

    Return an exact :class:`~pyxsd.pipeline.sinks.SinkReceipt` whose sink ID
    and destination key match the action context.
    """

    @property
    def adapter_id(self) -> str: ...

    @property
    def config_digest(self) -> str | None: ...

    def write(
        self,
        artifact: PipelineDocument | BindingView,
        destination: _pipeline.Destination,
        context: AdapterContext,
    ) -> _pipeline.SinkReceipt:
        """Deliver the artifact and return its receipt, or raise on failure."""
        ...


@dataclass(frozen=True, slots=True, init=False)
class CallableTransform:
    """Adapt a trusted callable accepting one :class:`TransformInput`.

    The callable is identified by its adapter ID alone; ``config_digest`` is
    ``None`` because a configuration digest cannot describe the code. The
    executor checks the callable's result against the transform contract.

    :raises TypeError: If the function is not callable or the adapter ID is
        not a non-empty plain string.
    """

    function: Callable[[TransformInput], PipelineDocument]
    adapter_id: str
    config_digest: ClassVar[None] = None

    def __init__(
        self,
        function: Callable[[TransformInput], PipelineDocument],
        *,
        adapter_id: str = "pyxsd.callable",
    ) -> None:
        if not callable(function):
            raise TypeError("function must be callable")
        if type(adapter_id) is not str or not adapter_id:
            raise TypeError("adapter_id must be a non-empty plain string")
        object.__setattr__(self, "function", function)
        object.__setattr__(self, "adapter_id", adapter_id)

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Call the function with the input and return its result unchanged."""
        return self.function(input)
