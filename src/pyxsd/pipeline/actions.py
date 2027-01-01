"""Compile trusted catalog actions and resolved document associations into D2 plans."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
from types import MappingProxyType
from typing import IO, TYPE_CHECKING, Any, ClassVar, Literal, Protocol, TypeVar, cast

from pyxsd.associations.compiler import _document_and_base
from pyxsd.associations.model import (
    AssociationProgram,
    AssociationValidation,
    StylesheetCandidate,
)
from pyxsd.associations.resolution import _document_base
from pyxsd.catalog.errors import CatalogError
from pyxsd.catalog.ids import CatalogId, CatalogRef
from pyxsd.catalog.overlays import ResolvedProfile
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import (
    ActionSpec,
    FormatRecord,
    NativeValue,
    ProviderRecord,
    ResourceRecord,
    SchemaRecord,
    TransformRecord,
)
from pyxsd.pipeline._association_resources import _read_association_resource
from pyxsd.pipeline.adapters import (
    AdapterContext,
    AdapterInput,
    TransformInput,
    ValidationOutcome,
    ValidationReport,
)
from pyxsd.pipeline.documents import OccurrenceSet, PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError, PlanDefinitionError
from pyxsd.pipeline.plans import (
    BindNode,
    GroupNode,
    ImportNode,
    PlanBuilder,
    ProcessingPlan,
    SinkNode,
    TransformNode,
    ValidateNode,
    _auto_actions,
    _check_ownership,
    _members_and_owners,
)
from pyxsd.pipeline.values import Validity
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    policy_compilation,
)

if TYPE_CHECKING:
    from pyxsd.catalog.extension_resolution import ResolvedExtensions
    from pyxsd.catalog.registry import Catalog
    from pyxsd.extension_policy import ExtensionPolicy, _PolicyInput
    from pyxsd.extensions import Extensions
    from pyxsd.pipeline.adapters import (
        BindingAdapter,
        ImportAdapter,
        SinkAdapter,
        TransformAdapter,
        ValidatorAdapter,
    )
    from pyxsd.pipeline.selectors import XPathSelector


class SchemaFactory(Protocol):
    """Compile one authorized schema. ``document`` supplies the NVDL dispatch input."""

    def __call__(
        self,
        *,
        resource: ResourceData,
        options: Mapping[str, NativeValue],
        resource_policy: ResourcePolicy,
        document: PipelineDocument,
        extensions: Extensions | None = None,
        extension_policy: ExtensionPolicy | None = None,
    ) -> ValidatorAdapter: ...


class ImportFactory(Protocol):
    """Construct an importer from its action and native ``options``."""

    def __call__(
        self,
        *,
        action: ActionSpec,
        extensions: Extensions | None = None,
        extension_policy: ExtensionPolicy | None = None,
    ) -> ImportAdapter: ...


class BindingFactory(Protocol):
    """Construct a binding adapter with its optional compiled selector."""

    def __call__(
        self,
        *,
        action: ActionSpec,
        selector: XPathSelector | None,
        extensions: Extensions | None = None,
        extension_policy: ExtensionPolicy | None = None,
    ) -> BindingAdapter: ...


class TransformFactory(Protocol):
    """Construct a transform adapter from resolved records and merged settings."""

    def __call__(
        self,
        *,
        action: ActionSpec,
        record: TransformRecord,
        provider: ProviderRecord,
        settings: Mapping[str, NativeValue],
        resource_policy: CatalogResourcePolicy,
    ) -> TransformAdapter: ...


class SinkFactory(Protocol):
    """Construct a sink for the source format with the authored overwrite permission."""

    def __call__(
        self, *, action: ActionSpec, format: FormatRecord, overwrite: bool
    ) -> SinkAdapter: ...


class ActionAdapterRegistry:
    """Snapshot explicit, trusted factory mappings without importing provider modules.

    Schema factories are keyed by language; importer and binding factories by
    authored IDs; transforms by the canonical provider record ID as text;
    sinks by the source format's representation. Custom schema factories can
    override the built-ins. No entry point is loaded from a manifest.
    """

    def __init__(
        self,
        *,
        schemas: Mapping[str, SchemaFactory] | None = None,
        importers: Mapping[str, ImportFactory] | None = None,
        bindings: Mapping[str, BindingFactory] | None = None,
        transforms: Mapping[str, TransformFactory] | None = None,
        sinks: Mapping[str, SinkFactory] | None = None,
    ) -> None:
        self.schemas = MappingProxyType({**_SCHEMAS, **(schemas or {})})
        self.importers = MappingProxyType(dict(importers or {}))
        self.bindings = MappingProxyType({**_BINDINGS, **(bindings or {})})
        self.transforms = MappingProxyType(dict(transforms or {}))
        self.sinks = MappingProxyType(dict(sinks or {}))


class _SchemaStream(BytesIO):
    """Supply verified root bytes without losing the base of relative dependencies."""

    def __init__(self, resource: ResourceData) -> None:
        super().__init__(resource.content)
        self.name = resource.source_id


def _options(
    options: Mapping[str, NativeValue],
    allowed: Mapping[str, type],
    language: str,
) -> None:
    for name, value in options.items():
        if name not in allowed or type(value) is not allowed[name]:
            raise PlanDefinitionError(f"{language}: unsupported or mistyped schema option {name!r}")


def _xsd(
    *,
    resource: ResourceData,
    options: Mapping[str, NativeValue],
    resource_policy: ResourcePolicy,
    document: PipelineDocument,
    extensions: Extensions | None = None,
    extension_policy: ExtensionPolicy | None = None,
) -> ValidatorAdapter:
    from pyxsd.pipeline.native import XsdValidator
    from pyxsd.schema import Schema

    _options(options, {"xsd_version": str}, "xsd")
    version = options.get("xsd_version", "1.1")
    if version not in ("1.0", "1.1"):
        raise PlanDefinitionError("xsd_version must be '1.0' or '1.1'")
    extra: dict[str, object] = {}
    if extensions is not None or extension_policy is not None:
        extra["extensions"] = extensions
        extra["extension_policy"] = extension_policy
    with _SchemaStream(resource) as stream:
        schema = Schema.compile(
            cast("IO[str]", stream),
            xsd_version=cast('Literal["1.0", "1.1"]', version),
            resource_policy=resource_policy,
            **extra,  # type: ignore[arg-type]
        )
    return XsdValidator(schema)


def _dtd(
    *,
    resource: ResourceData,
    options: Mapping[str, NativeValue],
    resource_policy: ResourcePolicy,
    document: PipelineDocument,
    extensions: Extensions | None = None,
    extension_policy: ExtensionPolicy | None = None,
) -> ValidatorAdapter:
    from pyxsd.dtd.schema import DTDSchema
    from pyxsd.pipeline.native import DTDValidator

    _options(options, {}, "dtd")
    if extensions is not None or extension_policy is not None:
        raise PlanDefinitionError("dtd: extensions are unsupported")
    with _SchemaStream(resource) as stream:
        return DTDValidator(DTDSchema.compile(stream, resource_policy=resource_policy))


def _relaxng(syntax: str) -> SchemaFactory:
    def compile_schema(
        *,
        resource: ResourceData,
        options: Mapping[str, NativeValue],
        resource_policy: ResourcePolicy,
        document: PipelineDocument,
        extensions: Extensions | None = None,
        extension_policy: ExtensionPolicy | None = None,
    ) -> ValidatorAdapter:
        from pyxsd.pipeline.native import RelaxNgValidator
        from pyxsd.relaxng import RelaxNGSchema
        from pyxsd.relaxng.schema import SchemaSyntax

        _options(options, {}, "relaxng")
        extra: dict[str, object] = {}
        if extensions is not None or extension_policy is not None:
            extra["extensions"] = extensions
            extra["extension_policy"] = extension_policy
        with _SchemaStream(resource) as stream:
            schema = RelaxNGSchema.compile(
                stream,
                syntax=cast("SchemaSyntax", syntax),
                resource_policy=resource_policy,
                **extra,  # type: ignore[arg-type]
            )
        return RelaxNgValidator(schema)

    return compile_schema


def _schematron_limits(value: object) -> object | None:
    """Parse a TOML ``limits`` table into SchematronValidationLimits.

    Only integer budgets are expressible in TOML; ``None`` (unlimited)
    therefore cannot be written: omitted budgets keep engine defaults,
    while an explicit ``None`` is rejected instead of silently disabling
    a cap. Anything malformed is a plan definition error, never a
    silently ignored budget.
    """
    from pyxsd.schematron.limits import SchematronValidationLimits
    from pyxsd.xslt.runtime.frames import ExecutionLimits

    if not isinstance(value, Mapping):
        raise PlanDefinitionError("schematron limits must be a table")
    unknown = set(value) - {"max_outcomes", "max_sequence_items", "execution"}
    if unknown:
        raise PlanDefinitionError(
            f"schematron limits: unknown budget(s) {', '.join(sorted(map(str, unknown)))}"
        )

    def budget(table: Mapping[str, object], name: str) -> int | None:
        if name not in table:
            return None
        raw = table[name]
        if type(raw) is not int or raw < 0:
            raise PlanDefinitionError(f"schematron limits.{name} must be a non-negative integer")
        return raw

    if "execution" not in value:
        execution = ExecutionLimits()
    else:
        execution_value = value["execution"]
        if not isinstance(execution_value, Mapping):
            raise PlanDefinitionError("schematron limits.execution must be a table")
        execution_fields = {
            "max_frames",
            "max_steps",
            "max_documents",
            "max_output_nodes",
            "max_output_bytes",
            "max_resource_bytes",
            "max_annotations",
        }
        unknown_execution = set(execution_value) - execution_fields
        if unknown_execution:
            raise PlanDefinitionError(
                "schematron limits.execution: unknown budget(s) "
                + ", ".join(sorted(map(str, unknown_execution)))
            )
        try:
            execution = ExecutionLimits(
                **{
                    name: budget(execution_value, name)
                    for name in execution_fields
                    if name in execution_value
                }
            )
        except (TypeError, ValueError) as error:
            raise PlanDefinitionError(f"schematron limits.execution: {error}") from error
    return SchematronValidationLimits(
        max_outcomes=budget(value, "max_outcomes"),
        max_sequence_items=budget(value, "max_sequence_items"),
        execution=execution,
    )


def _schematron(
    *,
    resource: ResourceData,
    options: Mapping[str, NativeValue],
    resource_policy: ResourcePolicy,
    document: PipelineDocument,
    extensions: Extensions | None = None,
    extension_policy: ExtensionPolicy | None = None,
) -> ValidatorAdapter:
    from pyxsd.pipeline.native import SchematronValidator
    from pyxsd.schematron import SchematronSchema

    if extensions is not None or extension_policy is not None:
        raise PlanDefinitionError("schematron does not support extension selections")
    remaining = dict(options)
    limits = _schematron_limits(remaining.pop("limits")) if "limits" in remaining else None
    _options(
        remaining,
        {"phase": str, "query_binding": str, "advisory_flags": bool},
        "schematron",
    )
    with _SchemaStream(resource) as stream:
        schema = SchematronSchema.compile(
            stream,
            query_binding=cast("str | None", remaining.get("query_binding")),
            resource_policy=resource_policy,
        )
    phase = remaining.get("phase")
    phase_options: dict[str, object] = {"phase": phase} if phase is not None else {}
    return SchematronValidator(
        schema,
        limits=limits,
        advisory_flags=bool(remaining.get("advisory_flags")),
        **phase_options,
    )


@dataclass(frozen=True, slots=True)
class _NvdlValidator:
    adapter_id: ClassVar[str] = "pyxsd.profile.nvdl"
    plan: ProcessingPlan
    document: PipelineDocument

    @property
    def config_digest(self) -> str:
        return self.plan.identity

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        from pyxsd.pipeline.executor import execute_plan

        if input.document is not self.document:
            raise AdapterExecutionError(
                "NVDL dispatch belongs to another document",
                adapter_id=self.adapter_id,
                reason="document",
            )
        result = execute_plan(self.plan, input.document, resource_policy=context.resource_policy)
        return ValidationOutcome(result.validity, result.report, native_report=result)


def _nvdl(
    *,
    resource: ResourceData,
    options: Mapping[str, NativeValue],
    resource_policy: ResourcePolicy,
    document: PipelineDocument,
    extensions: Extensions | None = None,
    extension_policy: ExtensionPolicy | None = None,
) -> ValidatorAdapter:
    from pyxsd.nvdl import compile as compile_nvdl

    if extensions is not None or extension_policy is not None:
        raise PlanDefinitionError("nvdl does not support extension selections")
    _options(options, {}, "nvdl")
    with _SchemaStream(resource) as stream:
        program = compile_nvdl(stream, resource_policy=resource_policy)
    return _NvdlValidator(program.compile_plan(document), document)


def _json_schema(
    *,
    resource: ResourceData,
    options: Mapping[str, NativeValue],
    resource_policy: ResourcePolicy,
    document: PipelineDocument,
    extensions: Extensions | None = None,
    extension_policy: ExtensionPolicy | None = None,
) -> ValidatorAdapter:
    from pyxsd.pipeline.native import JsonSchemaValidator

    _options(options, {"format_assertion": bool, "format_typing": bool}, "json-schema")
    extra: dict[str, object] = {}
    if extensions is not None or extension_policy is not None:
        extra["extensions"] = extensions
        extra["extension_policy"] = extension_policy
    return JsonSchemaValidator(
        resource.content.decode("utf-8-sig"),
        base_uri=resource.source_id,
        format_assertion=cast(bool, options.get("format_assertion", False)),
        format_typing=cast(bool, options.get("format_typing", False)),
        **extra,  # type: ignore[arg-type]
    )


def _native_binding(language: str) -> BindingFactory:
    def bind(
        *,
        action: ActionSpec,
        selector: XPathSelector | None,
        extensions: Extensions | None = None,
        extension_policy: ExtensionPolicy | None = None,
    ) -> BindingAdapter:
        from pyxsd.pipeline.native import RelaxNgBinding, XsdBinding

        if selector is not None:
            raise PlanDefinitionError(f"{action.id!r}: native binding does not accept select")
        return XsdBinding() if language == "xsd" else RelaxNgBinding()

    return bind


_SCHEMAS: Mapping[str, SchemaFactory] = {
    "dtd": _dtd,
    "xsd": _xsd,
    "rng": _relaxng("xml"),
    "rnc": _relaxng("compact"),
    "schematron": _schematron,
    "nvdl": _nvdl,
    "json-schema": _json_schema,
}
_BINDINGS = {
    "xsd": _native_binding("xsd"),
    "rng": _native_binding("rng"),
    "rnc": _native_binding("rng"),
}
_VIEW_LANGUAGES = frozenset(_BINDINGS)
_Factory = TypeVar("_Factory")
_Record = TypeVar(
    "_Record", FormatRecord, ProviderRecord, ResourceRecord, SchemaRecord, TransformRecord
)


def _factory(table: Mapping[str, _Factory], key: str, category: str, action_id: str) -> _Factory:
    try:
        return table[key]
    except KeyError:
        raise PlanDefinitionError(f"{action_id!r}: unknown {category} {key!r}") from None


def _call_factory(
    factory: object,
    action_id: str,
    category: str,
    kwargs: dict[str, object],
    *,
    extensions: object = None,
    extension_policy: object = None,
) -> object:
    """Call a trusted factory, requiring opt-in for an active selection."""
    if extensions is None and extension_policy is None:
        return factory(**kwargs)  # type: ignore[operator]
    try:
        signature = inspect.signature(factory)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise PlanDefinitionError(
            f"{action_id!r}: {category} factory cannot accept an extension selection"
        ) from None
    parameters = signature.parameters
    var_keyword = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )
    if not var_keyword and "extensions" not in parameters:
        raise PlanDefinitionError(
            f"{action_id!r}: {category} factory does not accept an extension selection"
        )
    if var_keyword:
        return factory(  # type: ignore[operator]
            **kwargs, extensions=extensions, extension_policy=extension_policy
        )
    kwargs["extensions"] = extensions
    if "extension_policy" in parameters:
        kwargs["extension_policy"] = extension_policy
    return factory(**kwargs)  # type: ignore[operator]


def _resolve_action_record(
    catalog: Catalog,
    ref: str | CatalogRef,
    kind: type[_Record],
    action_id: str,
    *,
    namespace: str | None = None,
) -> _Record:
    try:
        parsed = CatalogRef.parse(ref, namespace) if isinstance(ref, str) else ref
        record = catalog._resolve_ref(parsed)
    except (CatalogError, KeyError) as exc:
        raise PlanDefinitionError(f"{action_id!r}: cannot resolve {ref!s}") from exc
    if not isinstance(record, kind):
        raise PlanDefinitionError(f"{action_id!r}: {ref!s} is not a {kind.__name__}")
    return record


def _text(action: ActionSpec, field: str, default: str = "") -> str:
    return cast(str, action.values.get(field, default))


def _table(action: ActionSpec, field: str) -> Mapping[str, NativeValue]:
    return cast("Mapping[str, NativeValue]", action.values.get(field, {}))


def _children(action: ActionSpec) -> tuple[ActionSpec, ...]:
    return cast("tuple[ActionSpec, ...]", action.values["actions"])


def _flatten(actions: tuple[ActionSpec, ...]) -> dict[str, ActionSpec]:
    pending = list(reversed(actions))
    result: dict[str, ActionSpec] = {}
    while pending:
        action = pending.pop()
        result[action.id] = action
        if action.kind == "group":
            pending.extend(reversed(_children(action)))
    return result


def _names(value: object, label: str, *, empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, tuple) or not all(isinstance(name, str) and name for name in value):
        raise PlanDefinitionError(f"{label} must be a list of names")
    if not value and not empty:
        raise PlanDefinitionError(f"{label} must contain at least one name")
    return value


def _gate_requirements(gate: ActionSpec) -> tuple[tuple[str, str], ...]:
    required = _names(gate.values["require"], f"{gate.id!r}: gate require")
    return tuple(
        (gate.id if index == 1 else f"{gate.id}.{index}", target)
        for index, target in enumerate(required, start=1)
    )


def _selector(expression: str, *, required: bool = False) -> XPathSelector:
    from pyxsd.pipeline.selectors import XPathSelector

    return XPathSelector.compile(expression, on_empty="error" if required else "allow")


@dataclass(frozen=True, slots=True)
class _CompiledSchema:
    validator: ValidatorAdapter
    config_digest: str
    record_id: CatalogId | None
    resource_id: CatalogId | None
    resolved_uri: str
    content_sha256: str
    profile: ResolvedProfile | None = None
    action: ActionSpec | None = None
    association: AssociationValidation | None = None

    @property
    def adapter_id(self) -> str:
        return self.validator.adapter_id

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        return self.validator.validate(input, context)


@dataclass(frozen=True, slots=True)
class _NamedBindings:
    adapter: TransformAdapter
    names: tuple[tuple[str, str], ...]

    @property
    def adapter_id(self) -> str:
        return self.adapter.adapter_id

    @property
    def config_digest(self) -> str:
        return sha256(repr((self.adapter.config_digest, self.names)).encode()).hexdigest()

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        bindings = {name: replace(input.bindings[node], name=name) for name, node in self.names}
        return self.adapter.transform(
            TransformInput(input.document, bindings, input.validated_views, input.occurrences),
            context,
        )


class _EmptySelection:
    adapter_id = "pyxsd.profile.empty"

    def evaluate(self, document: PipelineDocument, *, action_id: str) -> OccurrenceSet:
        return OccurrenceSet(())


class _AfterTransform:
    adapter_id = "pyxsd.profile.after-transform"

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        return ValidationOutcome(Validity.VALID, ValidationReport())


class _DraftAdapter:
    adapter_id = "pyxsd.profile.draft"


@dataclass(frozen=True, slots=True)
class _ExtensionImportGuard:
    adapter: ImportAdapter
    extensions: object = None
    format: object = None

    @property
    def adapter_id(self) -> str:
        return self.adapter.adapter_id

    @property
    def config_digest(self) -> str | None:
        return self.adapter.config_digest

    def import_occurrence(self, occurrence: Any, context: AdapterContext) -> Any:
        from pyxsd.pipeline.adapters import ImportOutcome

        outcome = self.adapter.import_occurrence(occurrence, context)
        if type(outcome) is ImportOutcome:
            native = outcome.native
            if native is None:
                raise AdapterExecutionError(
                    "the selected native import did not retain a native document",
                    adapter_id=self.adapter_id,
                    reason="shape",
                )
            if self.extensions is not None:
                validation = getattr(native, "validation", None)
                expected = getattr(self.extensions, "extension_policy", None)
                if (
                    validation is None
                    or (expected is not None and validation.policy != expected)
                    or getattr(native, "_native_extensions", None) is None
                ):
                    raise AdapterExecutionError(
                        "the selected native import did not apply its extension selection",
                        adapter_id=self.adapter_id,
                        reason="shape",
                    )
            if self.format is not None:
                document_format = outcome.document.format
                expected_media = getattr(self.format, "media_type", None)
                expected_representation = getattr(self.format, "representation", None)
                if (
                    expected_media is not None and document_format.media_type != expected_media
                ) or (
                    document_format.representation is not None
                    and expected_representation != document_format.representation
                ):
                    raise AdapterExecutionError(
                        "the selected native import does not match the extension target format",
                        adapter_id=self.adapter_id,
                        reason="shape",
                    )
        return outcome


def _unique_id(used: set[str], name: str) -> str:
    while name in used:
        name = f"_{name}"
    used.add(name)
    return name


class _Graph(PlanBuilder):
    """Select a terminal using D2's existing graph and retain its checks."""

    def __init__(self, used: set[str]) -> None:
        super().__init__()
        self.used = used

    def automatic_gates(self, transform_id: str, source: str, optional: set[str]) -> None:
        owned = {member for member, _ in _members_and_owners(self._nodes)}
        for action_id in _auto_actions(source, self._nodes, owned):
            if action_id not in optional:
                self.gate(
                    _unique_id(self.used, f"{transform_id}.gate.{action_id}"),
                    action=action_id,
                    transform=transform_id,
                )

    def finish(self, *, has_appended_validations: bool) -> ProcessingPlan:
        _check_ownership(self._nodes, "")
        dependencies = {
            dep
            for node in self._nodes.values()
            if not isinstance(node, SinkNode)
            for dep in node.dependencies
        }
        dependencies.update(self._gate_targets)
        roots = [
            node.id
            for node in self._nodes.values()
            if node.id not in dependencies and not isinstance(node, SinkNode)
        ]
        if not roots and self._nodes:
            # A sink-only graph can terminate at a sink. Otherwise use an
            # authored ID so D2 diagnoses the dependency cycle.
            return self.build(next(iter(self._nodes)))
        return self.build(self.aggregate(roots, has_appended_validations=has_appended_validations))

    def aggregate(self, roots: list[str], *, has_appended_validations: bool = False) -> str:
        if not roots:
            terminal = _unique_id(self.used, "profile.empty")
            self.select(terminal, source="input", selector=_EmptySelection())
            return terminal
        if len(roots) == 1:
            return roots[0]
        # Completion is neutral in a transform-only plan. In a mixed plan, the
        # synthetic members must be the identity for the enclosing all group.
        completion_only = not has_appended_validations and all(
            isinstance(self._nodes[root], TransformNode) for root in roots
        )
        members = []
        for root in roots:
            node = self._nodes[root]
            if isinstance(node, TransformNode):
                member = _unique_id(self.used, f"{root}.completion")
                source = root
                if completion_only:
                    source = _unique_id(self.used, f"{root}.completion.select")
                    self.select(source, source=root, selector=_EmptySelection())
                self.validate(member, using=_AfterTransform(), source=source)
            elif isinstance(node, (ValidateNode, GroupNode, BindNode)):
                member = root
            else:
                raise PlanDefinitionError(
                    f"{root!r}: cannot combine this terminal with independent actions"
                )
            members.append(member)
        terminal = _unique_id(self.used, "profile.actions")
        self.all(terminal, children=members)
        return terminal


class _ProfileActions:
    """Build and check a profile graph before reading schema bytes or calling factories."""

    def __init__(
        self,
        *,
        profile: ResolvedProfile,
        resource_policy: CatalogResourcePolicy,
        actions: ActionAdapterRegistry,
        document: PipelineDocument,
        extensions: tuple[ResolvedExtensions, ...] = (),
        extension_policy: _PolicyInput = None,
    ) -> None:
        self.profile = profile
        self.policy = resource_policy
        self.actions = actions
        self.document = document
        self.extensions = tuple(extensions)
        self.extension_policy_input = extension_policy
        self.specs = _flatten(profile.actions)
        self.builder = _Graph(set(self.specs))
        self.materialize: dict[str, Callable[[], object]] = {}
        self.schemas: dict[str, SchemaRecord] = {}
        self.transforms: dict[str, TransformRecord] = {}
        self.ports: dict[str, str] = {}
        self.outputs: dict[str, str] = {}
        self.import_id = "input"
        self.pending_gates: list[ActionSpec] = []
        self.auto_gates: list[tuple[str, str]] = []
        self.draft = _DraftAdapter()
        self.validate_extensions: dict[str, ResolvedExtensions] = {}
        self.import_extensions: dict[str, ResolvedExtensions] = {}
        self.import_targets: dict[str, object] = {}
        self._extension_builders: dict[str, object] = {}

    def record(self, ref: str | CatalogRef, kind: type[_Record], action_id: str) -> _Record:
        return _resolve_action_record(
            self.policy.catalog, ref, kind, action_id, namespace=self.profile.base_id.namespace
        )

    def _bind_extension_rows(self) -> None:
        from pyxsd.catalog.extension_resolution import ResolvedExtensions

        aliases: dict[str, str] = {}
        for action in self.specs.values():
            if action.kind == "bind":
                source = _text(action, "from")
                aliases[action.id] = source
                name = _text(action, "name")
                if name:
                    aliases.setdefault(name, source)
        for row in self.extensions:
            if not isinstance(row, ResolvedExtensions):
                raise TypeError("extensions must contain ResolvedExtensions values")
            action_id = row.action
            if action_id is None:
                matches = [
                    action.id
                    for action in self.specs.values()
                    if action.kind == "validate"
                    and str(self.schemas[action.id].id) == str(row.target)
                ]
                if len(matches) != 1:
                    raise PlanDefinitionError(
                        f"extension selection for {row.target} does not identify one validation action"
                    )
                action_id = matches[0]
            else:
                if action_id not in self.specs:
                    action_id = aliases.get(action_id, action_id)
                if action_id not in self.specs:
                    raise PlanDefinitionError(f"unknown extension action {row.action!r}")
                if self.specs[action_id].kind == "bind":
                    source_id = _text(self.specs[action_id], "from")
                    if source_id not in self.specs:
                        raise PlanDefinitionError(f"binding {action_id!r} has no validate source")
                    action_id = source_id
            action = self.specs[action_id]
            if action.kind == "import":
                if row.binding is not None and row.binding not in ("json", "toml", "yaml"):
                    raise PlanDefinitionError(
                        f"{action_id!r}: import extension binding {row.binding!r} is not native"
                    )
                self.import_extensions[action_id] = row
                continue
            if action.kind != "validate":
                raise PlanDefinitionError(
                    f"{action_id!r}: extension selection requires a validation action"
                )
            schema = self.schemas[action_id]
            if row.target != schema.id:
                raise PlanDefinitionError(
                    f"{action_id!r}: extension selection targets {row.target}, not {schema.id}"
                )
            compatible = {
                "xsd": {"xsd", "xml"},
                "rng": {"rng", "xml"},
                "rnc": {"rng", "xml"},
                "json-schema": {"json"},
            }.get(schema.language)
            if compatible is None:
                raise PlanDefinitionError(
                    f"{action_id!r}: schema language {schema.language!r} does not support extension selections"
                )
            if row.binding is not None and row.binding not in compatible:
                raise PlanDefinitionError(
                    f"{action_id!r}: extension selection binding {row.binding!r} is incompatible with {schema.language!r}"
                )
            previous = self.validate_extensions.get(action_id)
            if previous is not None:
                if (previous.target, previous.binding, previous.policy) != (
                    row.target,
                    row.binding,
                    row.policy,
                ):
                    raise PlanDefinitionError(f"{action_id!r}: conflicting extension selections")
                continue
            self.validate_extensions[action_id] = row

    def _extension_builder(self, action_id: str) -> Extensions | None:
        if action_id in self._extension_builders:
            return cast("Extensions | None", self._extension_builders[action_id])
        row = self.validate_extensions.get(action_id)
        if row is None:
            return None
        catalog = self.policy.catalog
        if not row.owners:
            kwargs: dict[str, object] = {"extension_policy": row.policy}
            if row.binding is not None:
                kwargs["binding"] = row.binding
            builder = catalog.extensions_for(row.target, **kwargs)  # type: ignore[arg-type]
        else:
            from pyxsd.catalog.overlays import ExtensionScope

            profile_ref = self.profile if row.overlay_sha256 is not None else row.owners[0]
            builder = catalog.extensions_for(
                ExtensionScope(profile_ref, action_id),
                extension_policy=row.policy,
            )
        self._extension_builders[action_id] = builder
        return builder

    def _import_builder(self, action_id: str) -> Extensions | None:
        row = self.import_extensions.get(action_id)
        if row is None:
            return None
        from pyxsd.catalog.records import FormatRecord

        try:
            target = self.policy.catalog.get(row.target)
        except KeyError:
            raise PlanDefinitionError(
                f"{action_id!r}: unknown import extension target {row.target}"
            ) from None
        if not isinstance(target, FormatRecord):
            raise PlanDefinitionError(
                f"{action_id!r}: import extension target {row.target} is not a format"
            )
        self.import_targets[action_id] = target
        kwargs: dict[str, object] = {"extension_policy": row.policy}
        if row.binding is not None:
            kwargs["binding"] = row.binding
        builder = self.policy.catalog.extensions_for(row.target, **kwargs)  # type: ignore[arg-type]
        self._extension_builders[action_id] = builder
        return builder

    def _with_plan_extensions(self, plan: ProcessingPlan) -> ProcessingPlan:
        if not self.extensions or any(not row.owners for row in self.extensions):
            return plan
        return plan._with_extension_selection(
            self.policy.catalog, self.profile, self.extension_policy_input, self.extensions
        )

    def compile(
        self, *, has_appended_validations: bool = False, materialize: bool = True
    ) -> ProcessingPlan:
        source_format = self.record(self.profile.profile.source_format, FormatRecord, "input")
        format = self.document.format
        if (format.catalog_id is not None and format.catalog_id != str(source_format.id)) or (
            format.representation is not None
            and format.representation != source_format.representation
        ):
            raise PlanDefinitionError(
                f"document format does not match profile input {source_format.id}"
            )
        for action in self.specs.values():
            if action.kind == "validate":
                self.schemas[action.id] = self.record(
                    _text(action, "schema"), SchemaRecord, action.id
                )
            elif action.kind == "bind":
                name = _text(action, "name", action.id)
                if name in self.ports:
                    raise PlanDefinitionError(f"{action.id!r}: duplicate binding name {name!r}")
                self.ports[name] = action.id
            elif action.kind == "transform":
                self.transforms[action.id] = self.record(
                    _text(action, "transform"),
                    TransformRecord,
                    action.id,
                )
                if "output" in action.values:
                    output = _text(action, "output")
                    if output in self.specs or output in self.outputs or output == "input":
                        raise PlanDefinitionError(
                            f"{action.id!r}: duplicate output name {output!r}"
                        )
                    if self.profile.profile.outputs and output not in self.profile.profile.outputs:
                        raise PlanDefinitionError(f"{action.id!r}: undeclared output {output!r}")
                    self.outputs[output] = action.id
        for name in self.profile.profile.outputs:
            if name not in self.outputs:
                raise PlanDefinitionError(f"declared output {name!r} has no transform")
        for name in self.profile.profile.bindings:
            if name not in self.ports:
                raise PlanDefinitionError(f"declared binding {name!r} has no bind action")

        self._bind_extension_rows()
        for action in self.specs.values():
            self.add(action, source_format)
        optional = {
            action.id
            for action in self.specs.values()
            if action.kind == "validate" and action.values.get("required") is False
        }
        for transform_id, source in self.auto_gates:
            self.builder.automatic_gates(transform_id, source, optional)
        draft = self.builder.finish(has_appended_validations=has_appended_validations)
        if not materialize:
            # Planning inspects the graph without fetching schema resources or
            # invoking adapter factories; draft adapters mark unmaterialized nodes.
            return self._with_plan_extensions(draft)
        nodes = dict(draft.nodes)
        for action_id, factory in self.materialize.items():
            node = cast(
                "BindNode | ImportNode | SinkNode | TransformNode | ValidateNode", nodes[action_id]
            )
            nodes[action_id] = replace(node, adapter=factory())
        return self._with_plan_extensions(ProcessingPlan(nodes, draft.terminal))

    def add(self, action: ActionSpec, source_format: FormatRecord) -> None:
        action_id = action.id
        if action.kind == "validate":
            schema = self.schemas[action_id]
            source = self.import_id if schema.language == "json-schema" else "input"
            if "select" in action.values:
                if schema.language == "nvdl":
                    raise PlanDefinitionError(f"{action_id!r}: nvdl does not accept select")
                source = self.select(action, source="input")
            self.builder.validate(action_id, source=source, using=self.draft)
            self.materialize[action_id] = lambda: self.validator(action, schema)
        elif action.kind == "import":
            factory = _factory(
                self.actions.importers, _text(action, "importer"), "importer", action_id
            )
            source = self.select(action, source=self.source(action))
            self.builder.import_occurrences(action_id, source=source, using=self.draft)
            self.import_id = action_id
            builder = self._import_builder(action_id)

            def create_import(
                action: ActionSpec = action,
                factory: ImportFactory = factory,
                builder: Extensions | None = builder,
            ) -> ImportAdapter:
                adapter = _call_factory(
                    factory,
                    action.id,
                    "import",
                    {"action": action},
                    extensions=builder,
                    extension_policy=getattr(builder, "extension_policy", None),
                )
                if builder is not None:
                    return _ExtensionImportGuard(
                        cast("ImportAdapter", adapter),
                        builder,
                        self.import_targets.get(action.id),
                    )
                return cast("ImportAdapter", adapter)

            self.materialize[action_id] = create_import
        elif action.kind == "bind":
            source = _text(action, "from")
            self.builder.bind(action_id, source=source, using=self.draft)
            self.materialize[action_id] = lambda: self.binding(action, source)
        elif action.kind == "transform":
            self.transform(action, source_format)
        elif action.kind == "gate":
            self.pending_gates.append(action)
        elif action.kind == "group":
            self.group(action)
        else:  # D3 accepts exactly these seven kinds.
            source = self.source(action)
            if (
                source not in self.transforms
                and source != "input"
                and not (source in self.specs and self.specs[source].kind == "bind")
            ):
                raise PlanDefinitionError(f"{action_id!r}: sink cannot consume {source!r}")
            self.builder.sink(
                action_id,
                source=source,
                using=self.draft,
                destination=_text(action, "destination"),
            )
            self.materialize[action_id] = lambda: self.sink(action, source, source_format)

    def source(self, action: ActionSpec) -> str:
        name = _text(action, "input", "input")
        return self.outputs.get(name, name)

    def select(self, action: ActionSpec, *, source: str) -> str:
        selector_id = _unique_id(self.builder.used, f"{action.id}.select")
        selector = _selector(
            _text(action, "select", "."),
            required=action.kind == "validate" and action.values.get("required", True) is True,
        )
        self.builder.select(selector_id, source=source, selector=selector)
        return selector_id

    def validator(self, action: ActionSpec, schema: SchemaRecord) -> ValidatorAdapter:
        factory = _factory(self.actions.schemas, schema.language, "schema language", action.id)
        options = {**schema.engine_settings, **_table(action, "options")}
        extensions = self._extension_builder(action.id)
        if schema.language in ("xsd", "rng", "rnc", "dtd") and factory is _SCHEMAS[schema.language]:
            return self._declarative_xml_validator(action, schema, options, extensions)
        # Custom schema factories and non-XML profile languages keep their
        # explicit adapter boundary; declarative XSD/RNG/RNC profiles compile
        # through SchemaSource.
        record = self.record(schema.resource, ResourceRecord, action.id)
        with policy_compilation(self.policy, root_read=True):
            resource = self.policy.read(str(record.id), base=None, purpose="schema")
        return _compile_schema(
            factory,
            resource,
            options,
            self.policy,
            self.document,
            record_id=schema.id,
            resource_id=record.id,
            profile=self.profile,
            action=action,
            extensions=extensions,
            extension_policy=getattr(extensions, "extension_policy", None),
        )

    def _declarative_xml_validator(
        self,
        action: ActionSpec,
        schema: SchemaRecord,
        options: Mapping[str, NativeValue],
        extensions: Extensions | None,
    ) -> ValidatorAdapter:
        from pyxsd.dtd.schema import DTDSchema
        from pyxsd.pipeline.native import DTDValidator, RelaxNgValidator, XsdValidator
        from pyxsd.relaxng import RelaxNGSchema
        from pyxsd.schema import Schema

        if schema.language == "xsd":
            _options(options, {"xsd_version": str}, "xsd")
            if options.get("xsd_version", "1.1") not in ("1.0", "1.1"):
                raise PlanDefinitionError("xsd_version must be '1.0' or '1.1'")
        elif schema.language == "dtd":
            _options(options, {"root": str, "allow_external_subset_override": bool}, "dtd")
        else:
            _options(options, {}, "relaxng")
        source = self.policy.catalog.schema_source(schema.id, resource_policy=self.policy)
        compiled = source.compile(
            allow_network=False,
            extensions=extensions,
            extension_policy=getattr(extensions, "extension_policy", None),
            engine_settings={} if schema.language == "dtd" else dict(options),
        )
        adapter: ValidatorAdapter = (
            DTDValidator(
                compiled,
                cast(str | None, options.get("root")),
                cast(bool, options.get("allow_external_subset_override", False)),
            )
            if isinstance(compiled, DTDSchema)
            else XsdValidator(cast(Schema, compiled))
            if schema.language == "xsd"
            else RelaxNgValidator(cast(RelaxNGSchema, compiled))
        )
        entry = self.record(schema.resource, ResourceRecord, action.id)
        if entry.archive_entry is not None:
            from urllib.parse import urljoin

            from pyxsd.catalog.fetch import _resolve_record

            view = _resolve_record(
                self.policy,
                entry,
                base=None,
                purpose="schema",
                refresh=False,
                allow_network=False,
            )
            digest = view.digest
            uri = (
                f"{urljoin(entry.url, entry.archive_entry)}#{entry.id}"
                if entry.url is not None
                else view.source
            )
        else:
            digest = entry.sha256
            uri = (
                entry.url
                if entry.url is not None
                else entry.path
                if entry.path is not None
                else str(entry.id)
            )
        return _compiled_schema(
            adapter,
            options,
            record_id=schema.id,
            resource_id=entry.id,
            uri=uri,
            digest=digest,
            profile=self.profile,
            action=action,
            extensions=extensions,
        )

    def binding(self, action: ActionSpec, source: str) -> BindingAdapter:
        language = self.schemas[source].language
        factory = _factory(
            self.actions.bindings,
            _text(action, "adapter", language),
            "binding adapter",
            action.id,
        )
        selector = _selector(_text(action, "select")) if "select" in action.values else None
        extensions = self._extension_builder(source)
        return cast(
            "BindingAdapter",
            _call_factory(
                factory,
                action.id,
                "binding",
                {"action": action, "selector": selector},
                extensions=extensions,
                extension_policy=getattr(extensions, "extension_policy", None),
            ),
        )

    def transform(self, action: ActionSpec, source_format: FormatRecord) -> None:
        source = self.source(action)
        record = self.transforms[action.id]
        settings = MappingProxyType({**record.settings, **_table(action, "settings")})
        bindings = []
        for name in record.required_bindings:
            if name not in self.ports:
                raise PlanDefinitionError(f"{action.id!r}: missing required binding {name!r}")
            bindings.append((name, self.ports[name]))
        views = _names(
            settings.get("required_views", ()), f"{action.id!r}: required_views", empty=True
        )
        for name in views:
            if name not in self.schemas or self.schemas[name].language not in _VIEW_LANGUAGES:
                raise PlanDefinitionError(
                    f"{action.id!r}: missing required validated view {name!r}"
                )
        policy = action.values.get("require_valid", settings.get("require_valid", True))
        if type(policy) not in (bool, str) or policy == "auto":
            raise PlanDefinitionError(f"{action.id!r}: require_valid must be a bool or action ID")
        if policy is True:
            self.auto_gates.append((action.id, source))
        self.builder.transform(
            action.id,
            source=source,
            using=self.draft,
            require_valid=False,
            bindings=tuple(node for _, node in bindings),
            views=views,
        )
        if isinstance(policy, str):
            self.builder.gate(
                _unique_id(self.builder.used, f"{action.id}.gate.{policy}"),
                action=policy,
                transform=action.id,
            )
        for gate in self.pending_gates:
            for name, target in _gate_requirements(gate):
                gate_id = name if name == gate.id else _unique_id(self.builder.used, name)
                self.builder.gate(gate_id, action=target, transform=action.id)
        self.pending_gates.clear()

        def create() -> TransformAdapter:
            upstream = self.format_for(source, source_format)
            expected = self.record(record.input, FormatRecord, action.id)
            if upstream.id != expected.id:
                raise PlanDefinitionError(
                    f"{action.id!r}: input format {upstream.id} does not match {expected.id}",
                )
            provider = self.record(record.provider, ProviderRecord, action.id)
            factory = _factory(
                self.actions.transforms, str(provider.id), "transform provider", action.id
            )
            adapter = factory(
                action=action,
                record=record,
                provider=provider,
                settings=settings,
                resource_policy=self.policy,
            )
            return _NamedBindings(adapter, tuple(bindings)) if bindings else adapter

        self.materialize[action.id] = create

    def group(self, action: ActionSpec) -> None:
        children = tuple(child.id for child in _children(action))
        mode = _text(
            action,
            "mode",
            "capability_fallback" if "capability_fallback" in action.values else "all",
        )
        if mode == "capability_fallback":
            options = _table(action, "capability_fallback")
            if options.keys() != {"codes", "capabilities"}:
                raise PlanDefinitionError(
                    f"{action.id!r}: capability_fallback requires codes and capabilities"
                )
            self.builder.capability_fallback(
                action.id,
                alternatives=children,
                codes=_names(options["codes"], "capability_fallback.codes"),
                capabilities=_names(options["capabilities"], "capability_fallback.capabilities"),
            )
        else:
            modes = {
                "all": self.builder.all,
                "any": self.builder.any,
                "first_valid": self.builder.first_valid,
            }
            if mode not in modes or "capability_fallback" in action.values:
                raise PlanDefinitionError(
                    f"{action.id!r}: incompatible group mode {mode!r} and fallback declaration"
                )
            modes[mode](action.id, children=children)

    def format_for(self, source: str, source_format: FormatRecord) -> FormatRecord:
        if source in self.transforms:
            return self.record(self.transforms[source].output, FormatRecord, source)
        return source_format

    def sink(self, action: ActionSpec, source: str, source_format: FormatRecord) -> SinkAdapter:
        format = self.format_for(source, source_format)
        factory = _factory(self.actions.sinks, format.representation, "sink adapter", action.id)
        return factory(
            action=action, format=format, overwrite=action.values.get("overwrite") is True
        )


def _compiled_schema(
    adapter: ValidatorAdapter,
    options: Mapping[str, NativeValue],
    *,
    record_id: CatalogId | None = None,
    resource_id: CatalogId | None = None,
    uri: str,
    digest: str,
    profile: ResolvedProfile | None = None,
    action: ActionSpec | None = None,
    association: AssociationValidation | None = None,
    extensions: Extensions | None = None,
) -> _CompiledSchema:
    components: tuple[object, ...] = (
        str(record_id),
        str(resource_id),
        uri,
        digest,
        tuple(sorted(options.items())),
        adapter.config_digest,
        profile.overlay_sha256 if profile else None,
        association.namespace if association else None,
    )
    if extensions is not None:
        from pyxsd.pipeline.adapters import _extension_choice_digest

        components = (*components, _extension_choice_digest(extensions))
    config = sha256(repr(components).encode()).hexdigest()
    return _CompiledSchema(
        adapter, config, record_id, resource_id, uri, digest, profile, action, association
    )


def _compile_schema(
    factory: SchemaFactory,
    resource: ResourceData,
    options: Mapping[str, NativeValue],
    policy: ResourcePolicy,
    document: PipelineDocument,
    *,
    record_id: CatalogId | None = None,
    resource_id: CatalogId | None = None,
    profile: ResolvedProfile | None = None,
    action: ActionSpec | None = None,
    association: AssociationValidation | None = None,
    extensions: Extensions | None = None,
    extension_policy: ExtensionPolicy | None = None,
) -> _CompiledSchema:
    adapter = cast(
        "ValidatorAdapter",
        _call_factory(
            factory,
            action.id if action is not None else "schema",
            "schema",
            {
                "resource": resource,
                "options": MappingProxyType(dict(options)),
                "resource_policy": policy,
                "document": document,
            },
            extensions=extensions,
            extension_policy=extension_policy,
        ),
    )
    digest = sha256(resource.content).hexdigest()
    uri = resource.source_id if association is None else association.resolved_uri
    return _compiled_schema(
        adapter,
        options,
        record_id=record_id,
        resource_id=resource_id,
        uri=uri,
        digest=digest,
        profile=profile,
        action=action,
        association=association,
        extensions=extensions,
    )


class ProfileCompiler:
    """Compile a resolved profile through an explicitly authorized catalog policy."""

    def __init__(
        self,
        *,
        resource_policy: CatalogResourcePolicy,
        actions: ActionAdapterRegistry | None = None,
    ) -> None:
        self.resource_policy = resource_policy
        self.actions = ActionAdapterRegistry() if actions is None else actions

    def compile(
        self,
        profile: ResolvedProfile,
        *,
        document: PipelineDocument,
        materialize: bool = True,
        extensions: tuple[ResolvedExtensions, ...] = (),
        extension_policy: _PolicyInput = None,
    ) -> ProcessingPlan:
        """Build a checked plan. No adapter executes during compilation.

        With ``materialize=False`` the returned graph keeps draft adapters and
        no schema resource is read; route planning uses that form.
        ``extensions`` supplies frozen per-action catalog selections and
        ``extension_policy`` their originating choice for plan provenance.
        Gates with no following profile transform do not affect this plan.
        """
        return _ProfileActions(
            profile=profile,
            resource_policy=self.resource_policy,
            actions=self.actions,
            document=document,
            extensions=extensions,
            extension_policy=extension_policy,
        ).compile(materialize=materialize)


class AssociationPlanCompiler:
    """Translate one D5 program without rediscovery, resolution, or hint settings.

    Validation nodes retain D5 provenance; candidates remain outside the
    executable graph. A profile, when present, needs a composed catalog policy.
    """

    def __init__(
        self,
        *,
        resource_policy: ResourcePolicy,
        actions: ActionAdapterRegistry | None = None,
    ) -> None:
        self.resource_policy = resource_policy
        self.actions = ActionAdapterRegistry() if actions is None else actions

    def compile(
        self,
        program: AssociationProgram,
        *,
        document: PipelineDocument,
        extensions: tuple[ResolvedExtensions, ...] = (),
        extension_policy: _PolicyInput = None,
    ) -> ProcessingPlan:
        """Reauthorize enabled resources and append validations in program order.

        ``extensions`` supplies frozen per-action catalog selections for the
        program's profile. Without a profile, a non-empty selection is
        rejected.

        :raises PlanDefinitionError: An association ID collides with the profile.
        :raises pyxsd.associations.errors.AssociationResolutionError:
            A resource is denied, unavailable, or its identity changed.
        """
        profile = program.profile
        if profile is None and extensions:
            raise PlanDefinitionError("extension selections require a catalog profile")
        profile_ids = set(_flatten(profile.actions)) if profile is not None else set()
        ids = set(profile_ids)
        candidates: tuple[AssociationValidation | StylesheetCandidate, ...] = (
            *program.validations,
            *program.stylesheets,
        )
        for candidate in candidates:
            if candidate.id in ids:
                raise PlanDefinitionError(
                    f"association action ID {candidate.id!r} collides with the profile or program"
                )
            ids.add(candidate.id)

        graph = _Graph(ids)
        roots = []
        if profile is not None:
            if not isinstance(self.resource_policy, CatalogResourcePolicy):
                raise PlanDefinitionError(
                    "an authoritative profile requires a CatalogResourcePolicy"
                )
            plan = _ProfileActions(
                profile=profile,
                resource_policy=self.resource_policy,
                actions=self.actions,
                document=document,
                extensions=extensions,
                extension_policy=extension_policy,
            ).compile(has_appended_validations=bool(program.validations))
            if not program.validations:
                self._verify_stylesheets(program, document)
                return plan
            if profile.actions:
                for node in plan.nodes.values():
                    if node.id in ids and node.id not in profile_ids:
                        raise PlanDefinitionError(
                            f"association action ID {node.id!r} collides with a generated node"
                        )
                    graph._add(node)
                    ids.add(node.id)
                if not isinstance(plan.nodes[plan.terminal], SinkNode):
                    roots.append(plan.terminal)

        for validation in program.validations:
            factory = _factory(
                self.actions.schemas, validation.language, "schema language", validation.id
            )
            resource, resource_id = self._read(program, validation, document)
            options: dict[str, NativeValue] = dict(validation.options)
            if validation.language == "schematron" and validation.phase is not None:
                options["phase"] = validation.phase
            adapter = _compile_schema(
                factory,
                resource,
                options,
                self.resource_policy,
                document,
                resource_id=resource_id,
                association=validation,
            )
            graph.validate(validation.id, using=adapter, source="input")
            roots.append(validation.id)
        self._verify_stylesheets(program, document)
        result = graph.build(graph.aggregate(roots))
        if profile is not None and plan._extension_selection is not None:
            result = result._with_selection(plan._extension_selection)
        return result

    def _verify_stylesheets(self, program: AssociationProgram, document: PipelineDocument) -> None:
        for candidate in program.stylesheets:
            if candidate.enabled:
                self._read(program, candidate, document)

    def _read(
        self,
        program: AssociationProgram,
        item: AssociationValidation | StylesheetCandidate,
        document: PipelineDocument,
    ) -> tuple[ResourceData, CatalogId | None]:
        _, document_base = _document_and_base(document)
        return _read_association_resource(
            item,
            self.resource_policy,
            base=_document_base(program.report, document_base),
            program=program,
        )
