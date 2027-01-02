"""Catalog extension operation discovery and trusted invocation over captures."""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

import anyio

from pydantic import Field, JsonValue, ValidationError, model_validator

from ..audit import AuditLogger
from ..captures import InputCapture, InputPolicyError
from ..contracts import (
    ExtensionNarrowing,
    ExtensionPolicyConfig,
    FileRef,
    Nonempty,
    Page,
    PageResult,
    SchemaRef,
    ToolEnvelope,
    WireModel,
)
from ..errors import ToolError
from ..pagination import PageTokens
from ..pipeline_contracts import CatalogOverrides, CatalogRefId
from ..workers import capture_to_wire

if TYPE_CHECKING:
    from pyxsd.catalog.registry import Catalog
    from pyxsd.extension_policy import ExtensionPolicy

    from ..execution import ExtensionOperationRequest
    from ..inputs import SessionInputs
    from ..output_store import OutputStore
    from ..pipeline_service import PipelineService

__all__ = [
    "CallOperationRequest",
    "DescribeOperationsRequest",
    "OperationsService",
    "collection_decisions",
    "execute_validation_request",
    "narrow_extension_policy",
    "resolve_catalog_target",
]

_POINTERS = Annotated[tuple[str, ...], Field(strict=False, max_length=1024)]
_SELECT = Annotated[Nonempty, Field(max_length=4096)]


class _OperationRequest(ExtensionNarrowing):
    workspace_id: Nonempty | None = None
    target: CatalogRefId | None = None
    schema_ref: SchemaRef | None = None
    document: FileRef | None = None
    select: _SELECT | None = None
    pointers: _POINTERS = ()
    catalog_manifests: Annotated[tuple[FileRef, ...], Field(max_length=32)] = ()
    catalog_overrides: CatalogOverrides = ()
    page: Page = Field(default_factory=Page)

    @model_validator(mode="after")
    def request_shape(self) -> _OperationRequest:
        if self.target is None and self.schema_ref is None:
            raise ValueError("target or schema_ref is required")
        if self.target is not None and self.schema_ref is not None:
            raise ValueError("target and schema_ref are mutually exclusive")
        if self.select is not None and self.pointers:
            raise ValueError("select and pointers are mutually exclusive")
        if self.document is None and (self.select is not None or self.pointers):
            raise ValueError("select and pointers require a document")
        if self.catalog_manifests and self.workspace_id is None:
            raise ValueError("catalog_manifests require workspace_id")
        return self


class DescribeOperationsRequest(_OperationRequest):
    """Describe catalog operations on a target or captured document selection."""

    @model_validator(mode="after")
    def describe_shape(self) -> DescribeOperationsRequest:
        if self.document is not None and self.workspace_id is None:
            raise ValueError("document descriptions require workspace_id")
        return self


class CallOperationRequest(_OperationRequest):
    """Invoke one published operation on selected captured occurrences."""

    operation_id: Nonempty
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    many: bool = False

    @model_validator(mode="after")
    def call_shape(self) -> CallOperationRequest:
        if self.document is None or self.workspace_id is None:
            raise ValueError("operation calls require workspace_id and document")
        if self.select is None and not self.pointers:
            raise ValueError("operation calls require select or at least one pointer")
        return self


def narrow_extension_policy(
    host: ExtensionPolicy, fields: ExtensionNarrowing
) -> ExtensionPolicy | None:
    """Return a request policy narrowed within *host* or ``None`` if unchanged.

    Explicit request values replace the corresponding launch settings. The
    result is checked with :func:`pyxsd.extension_policy._constrain` so a
    request can never grant permissions or relax a host requirement.

    :raises ToolError: For invalid or widening request policy values.
    """
    from pyxsd.extension_policy import ExtensionPolicy, _constrain

    supplied = {
        name: getattr(fields, name)
        for name in (
            "operations",
            "extension_validation",
            "collections",
            "operation_ids",
            "rule_ids",
            "exclude",
        )
        if getattr(fields, name) is not None
    }
    if not supplied:
        return None
    try:
        candidate = ExtensionPolicy(
            supplied.get("operations", host.operations),
            supplied.get("extension_validation", host.extension_validation),
            supplied.get("collections", host.collections),
            operation_ids=supplied.get("operation_ids", host.operation_ids),
            rule_ids=supplied.get("rule_ids", host.rule_ids),
            exclude=supplied.get("exclude", host.exclude),
        )
        return _constrain(candidate, host)
    except (TypeError, ValueError) as exc:
        raise ToolError("invalid_argument", f"extension policy: {exc}") from exc


def resolve_catalog_target(
    catalog: Catalog,
    target: str | None,
    schema_ref: SchemaRef | None,
    capture: InputCapture | None = None,
    *,
    noun: str = "operation",
) -> Any:
    """Resolve a catalog schema or format record from ``target`` or ``schema_ref``.

    A ``schema_ref`` must match exactly one catalog schema by verified capture
    digest when captured, or exact resource path otherwise. Never imports a
    supplier or acquires resources.

    :raises ToolError: ``invalid_argument`` when the target is absent, of the
        wrong record kind, or matches zero or multiple catalog schemas.
    """
    from pyxsd.catalog.errors import CatalogError
    from pyxsd.catalog.records import FormatRecord, ResourceRecord, SchemaRecord

    if target is not None:
        try:
            record = catalog.resolve(target)
        except (KeyError, CatalogError) as exc:
            raise ToolError("invalid_argument", f"{noun} target {target!r} does not exist") from exc
        if not isinstance(record, (SchemaRecord, FormatRecord)):
            raise ToolError(
                "invalid_argument",
                f"{noun} target {record.id} must be a schema or format record",
            )
        return record
    assert schema_ref is not None
    languages = ("xsd",) if schema_ref.format == "xsd" else ("rng", "rnc")
    source_path = schema_ref.source.path
    entries = {} if capture is None else {item.path: item for item in capture.files}
    captured = entries.get(source_path)
    found: dict[str, Any] = {}
    for record in catalog.records.values():
        if not isinstance(record, SchemaRecord) or record.language not in languages:
            continue
        resource = cast(ResourceRecord, catalog._resolve_ref(record.resource))
        matched = (
            resource.sha256 == captured.digest
            if captured is not None
            else resource.path == source_path
        )
        if matched:
            found[str(record.id)] = record
    matches = [found[key] for key in sorted(found)]
    if len(matches) != 1:
        details: dict[str, JsonValue] = (
            {"candidates": [str(record.id) for record in matches]} if matches else {}
        )
        raise ToolError(
            "invalid_argument",
            "schema_ref does not match exactly one catalog schema target",
            details=details,
        )
    return matches[0]


class _OffersSource:
    """Catalog source over already captured manifest bytes."""

    def __init__(self, offers: Iterable[Any], overrides: tuple[str, ...]) -> None:
        self._offers = tuple(offers)
        self.overrides = overrides

    def manifests(self) -> Iterable[Any]:
        return iter(self._offers)


def build_catalog_with_grants(
    sources: Iterable[Any],
    *,
    host_policy: ExtensionPolicy | None = None,
    grant_specs: Iterable[Any] = (),
) -> Catalog:
    """Build a catalog, revalidating launch grants against installed sources."""
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.settings import CatalogSettings, ExtensionGrant

    members = tuple(sources)
    specs = tuple(grant_specs)
    settings = CatalogSettings(extension_policy=host_policy) if host_policy is not None else None
    reviewed = Catalog.discover(sources=members, settings=settings)
    if not specs:
        return reviewed
    grants = []
    for spec in specs:
        if spec.collection not in reviewed.extension_index.collections:
            continue
        grants.append(ExtensionGrant(reviewed, spec.collection, entry_point_value=spec.entry_point))
    if not grants:
        return reviewed
    return Catalog.discover(sources=members, settings=settings, extension_grants=tuple(grants))


def _policy_dict(policy: ExtensionPolicy) -> dict[str, object]:
    from pyxsd.operations_cli import _policy_dict as serialize

    return serialize(policy)


def _catalog_error(exc: BaseException) -> ToolError:
    from pyxsd.catalog.errors import CatalogError

    if isinstance(exc, ToolError):
        return exc
    if isinstance(exc, CatalogError):
        message = str(exc)
        code = (
            "extension_blocked"
            if "blocked" in message or "cannot activate extension" in message
            else "invalid_argument"
        )
        return ToolError(code, message)
    return ToolError("operational-error", str(exc))


def _require_present(capture: InputCapture, paths: Iterable[str]) -> None:
    present = {item.path for item in capture.files}
    missing = sorted({path for path in paths if path not in present})
    if missing:
        raise ToolError(
            "not_found",
            "Required file is not present in the workspace inputs",
            details={"path": missing[0], "missing": cast(JsonValue, missing)},
        )


def _static_result_id(
    request: WireModel,
    capture: InputCapture | None,
    *,
    target: str,
    policy: ExtensionPolicy,
    fingerprint: str,
) -> str:
    data = {
        "request": request.model_dump(mode="json", exclude={"page"}),
        "generation": None if capture is None else capture.generation,
        "files": (
            []
            if capture is None
            else [(item.path, item.digest, item.size) for item in capture.files]
        ),
        "target": target,
        "policy": _policy_dict(policy),
        "catalog": fingerprint,
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _catalog_fingerprint(catalog: Catalog, record: Any, policy: ExtensionPolicy) -> str:
    from pyxsd.operations_cli import _inventory_dict

    inventory = catalog.methods_for(record.id, extension_policy=policy)
    methods = _inventory_dict(
        inventory,
        target=record.id,
        policy=policy,
        decisions=None,
    )
    payload = {
        "sources": list(catalog.sources),
        "overrides": dict(catalog.overrides),
        "methods": methods,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _load_extensions(
    catalog: Catalog, record: Any, policy: ExtensionPolicy | None, binding: str
) -> Any:
    if policy is not None and policy.operations == "off" and policy.extension_validation == "off":
        return None
    return catalog.extensions_for(record.id, extension_policy=policy, binding=binding)


def _load_capture_document(
    catalog: Catalog,
    catalog_policy: Any,
    record: Any,
    policy: ExtensionPolicy | None,
    capture_policy: Any,
    path: str,
    *,
    relaxng_limits: Any = None,
) -> tuple[Any, str]:
    from pyxsd.catalog.errors import CatalogDefinitionError
    from pyxsd.catalog.records import SchemaRecord
    from pyxsd.extension_policy import ExtensionPolicy
    from pyxsd.operations_cli import (
        _binding_for,
        _compile_catalog_schema,
        _json_schema_settings,
    )
    from pyxsd.pipeline.adapters import AdapterContext, AdapterInput
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.native import RelaxNgValidator, XsdValidator
    from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
    from pyxsd.resource_policy import ResourcePolicyError
    from pyxsd.schemaless import from_json, from_toml, from_yaml, parse_xml
    from pyxsd.schemaless.errors import SchemalessParseError
    from pyxsd.xdm.nodes import XdmDocument
    from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

    from ..worker_main import _raise_operational

    binding = _binding_for(
        record, catalog=catalog, policy=policy if policy is not None else ExtensionPolicy()
    )
    if binding == "xml":
        limits = capture_policy.limits
        message_bytes = limits.message_bytes
        try:
            data = capture_policy.read(path, base=None, purpose="instance").content
            builder = _load_extensions(catalog, record, policy, binding)
            xml_limits = XmlLimits(
                max_bytes=limits.xml_file_bytes,
                max_depth=limits.xml_depth,
                max_elements=limits.xml_elements,
            )
            if builder is None:
                xml_document = parse_xml(
                    data,
                    xml_policy=XmlParserPolicy.strict(),
                    xml_limits=xml_limits,
                    extension_policy="off",
                )
            else:
                xml_document = parse_xml(
                    data,
                    xml_policy=XmlParserPolicy.strict(),
                    xml_limits=xml_limits,
                    extensions=builder,
                )
        except InputPolicyError as exc:
            _raise_operational(exc, "invalid_xml", message_bytes)
        except SchemalessParseError as exc:
            _raise_operational(exc, "invalid_xml", message_bytes)
        except ResourcePolicyError as exc:
            _raise_operational(exc, "limit_exceeded", message_bytes)
        return xml_document, binding

    data = capture_policy.read(path, base=None, purpose="instance").content
    builder = _load_extensions(catalog, record, policy, binding)
    document: Any
    if isinstance(record, SchemaRecord) and record.language in ("xsd", "rng", "rnc"):
        source_uri = f"/workspace/{path}"
        tree = XdmDocument.parse(data, document_uri=source_uri, base_uri=source_uri)
        source = SourceRef(path, source_uri, hashlib.sha256(data).hexdigest())
        document = PipelineDocument(
            (tree,),
            FormatRef("application/xml", representation="xdm-document"),
            provenance=DocumentProvenance(source),
        )
        compiled = _compile_catalog_schema(
            catalog,
            record,
            builder=builder,
            extension_policy=getattr(builder, "extension_policy", None),
            resource_policy=catalog_policy,
            relaxng_limits=relaxng_limits,
            allow_network=False,
        )
        validator = (
            XsdValidator(compiled) if record.language == "xsd" else RelaxNgValidator(compiled)
        )
        outcome = validator.validate(
            AdapterInput(document),
            AdapterContext("validate", resource_policy=catalog_policy),
        )
        return outcome.native_document, binding
    if binding == "json":
        if isinstance(record, SchemaRecord):
            resource_record = catalog._resolve_ref(record.resource)
            resource = catalog_policy.read(str(resource_record.id), base=None, purpose="schema")
            format_assertion, format_typing = _json_schema_settings(record)
            if builder is None:
                document = from_json(
                    data,
                    json_schema=resource.content.decode("utf-8-sig"),
                    base_uri=resource.source_id,
                    resource_policy=catalog_policy,
                    format_assertion=format_assertion,
                    format_typing=format_typing,
                    extension_policy="off",
                )
            else:
                document = from_json(
                    data,
                    json_schema=resource.content.decode("utf-8-sig"),
                    base_uri=resource.source_id,
                    resource_policy=catalog_policy,
                    format_assertion=format_assertion,
                    format_typing=format_typing,
                    extensions=builder,
                )
        elif builder is None:
            document = from_json(data, resource_policy=catalog_policy, extension_policy="off")
        else:
            document = from_json(data, resource_policy=catalog_policy, extensions=builder)
        return document, binding
    if binding == "toml":
        if builder is None:
            return from_toml(data, extension_policy="off"), binding
        return from_toml(data, extensions=builder), binding
    if binding == "yaml":
        if builder is None:
            return from_yaml(data, extension_policy="off"), binding
        return from_yaml(data, extensions=builder), binding
    raise CatalogDefinitionError(f"format {record.id} unsupported reader {binding!r}")


def collection_decisions(
    catalog: Catalog,
    record: Any,
    policy_input: ExtensionPolicy | None,
    policy_display: ExtensionPolicy,
) -> dict[str, Any]:
    """Return claim decisions, with fallback reasons for blocked selections.

    Blocked optional selections describe their per-collection claims without
    importing suppliers. Invalid selections, such as a collection key that
    does not apply to the target, raise ``invalid_argument``.
    """
    from pyxsd.catalog.errors import CatalogDefinitionError

    try:
        resolved = catalog.extension_selection(record.id, extension_policy=policy_input)
        return {decision.collection.key: decision for decision in resolved.claims}
    except CatalogDefinitionError as exc:
        message = str(exc)
        if " blocked:" in message or "cannot activate extension" in message:
            return _decision_map_fallback(catalog, record, policy_display, message)
        raise ToolError("invalid_argument", message) from exc


def _capture_refs(
    request: _OperationRequest, *, include_document: bool
) -> tuple[FileRef | SchemaRef, ...]:
    refs: list[FileRef | SchemaRef] = []
    if include_document and request.document is not None:
        refs.append(request.document)
    if request.schema_ref is not None:
        refs.append(request.schema_ref)
    refs.extend(request.catalog_manifests)
    return tuple(refs)


def _selection_for(
    catalog: Catalog, record: Any, policy: ExtensionPolicy | None, binding: str
) -> Any:
    return catalog.extension_selection(record.id, extension_policy=policy, binding=binding)


def _blocked_fault(exc: BaseException) -> ToolError:
    message = str(exc)
    code = (
        "extension_blocked"
        if "blocked" in message or "cannot activate extension" in message
        else "invalid_argument"
    )
    return ToolError(code, message)


def _decision_map_fallback(
    catalog: Catalog, record: Any, policy: ExtensionPolicy | None, message: str
) -> dict[str, Any]:
    from pyxsd.catalog.extension_resolution import ExtensionDecision, _source_reason

    target, resource = catalog._extension_target(record.id)
    decisions: dict[str, Any] = {}
    inventory = catalog.methods_for(record.id, extension_policy=policy)
    for claim in inventory.claims:
        if not claim.selected:
            continue
        collection = catalog.extension_index.collections[claim.collection]
        reason = _source_reason(catalog, collection, target, resource)
        if reason is None:
            reason = message.removeprefix("extension ").split(": ", 1)[-1]
        decisions[claim.collection] = ExtensionDecision(
            collection,
            True,
            False,
            False,
            True,
            reason,
            "Verify the target and supplier, then configure an exact host grant.",
        )
    return decisions


def execute_operation_request(request: ExtensionOperationRequest) -> dict[str, JsonValue]:
    """Execute one validated operation frame in the trusted execution process.

    The worker rebuilds the catalog from the captured generation, reapplies
    only launch-configured grants and rechecks installed source identity and
    inventory before materializing or calling the selected definitions. T15
    performs the actual binding, winner resolution and operation dispatch.
    """
    from pyxsd.catalog.cache import ResourceCache
    from pyxsd.catalog.errors import CatalogError, ResourceUnavailable
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.records import FormatRecord, SchemaRecord
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.exceptions import PyXSDError
    from pyxsd.extension_policy import ExtensionPolicy
    from pyxsd.operation_service import call_operation, describe_operations
    from pyxsd.operations_cli import _binding_for, _inventory_dict, _item_dict

    from ..catalog_guard import check_workspace_catalog
    from ..execution import (
        OperationBatchMessage,
        OperationDescriptionMessage,
        OperationExecutionResult,
    )
    from ..pipeline_worker import _CapturePolicy, _GrantedPolicy
    from ..workers import capture_from_wire

    try:
        capture = capture_from_wire(request.capture)
        capture_policy = _CapturePolicy(capture, request.limits)
        from pyxsd.catalog.sources import ManifestOffer

        offers = []
        for ref in request.catalog_manifests:
            captured = capture_policy.read(ref.path, base=None, purpose="schema")
            offers.append(
                ManifestOffer(
                    captured.content,
                    ref.path,
                    base_directory=str((capture.root / ref.path).parent),
                )
            )
        source = _OffersSource(offers, request.catalog_overrides)
        host_policy: ExtensionPolicy | None = (
            request.host_extension_policy.to_policy()
            if request.host_extension_policy is not None
            else None
        )
        catalog = build_catalog_with_grants(
            [source],
            host_policy=host_policy,
            grant_specs=request.extension_grants,
        )
        check_workspace_catalog(catalog, [offer.source_id for offer in offers])
        record = catalog.resolve(request.target)
        if not isinstance(record, (SchemaRecord, FormatRecord)):
            raise ToolError(
                "invalid_argument", f"operation target {record.id} must be a schema or format"
            )
        policy: ExtensionPolicy | None = (
            request.extension_policy.to_policy() if request.extension_policy is not None else None
        )
        display_policy: ExtensionPolicy = (
            policy
            if policy is not None
            else (host_policy if host_policy is not None else ExtensionPolicy())
        )
        binding = _binding_for(record, catalog=catalog, policy=display_policy)
        xml_target = binding in ("xsd", "rng", "xml")
        if xml_target:
            if request.pointers:
                raise ToolError(
                    "invalid_argument", "pointers apply to native data; use select for XML"
                )
            selection: Any = request.select
        else:
            if request.select is not None:
                raise ToolError(
                    "invalid_argument",
                    "select applies to XML targets; use pointers for native data",
                )
            selection = tuple(request.pointers) if request.pointers else None
        if request.action == "call":
            assert request.operation_id is not None and selection is not None
            advertised = catalog.methods_for(record.id, extension_policy=display_policy)
            if not any(op.operation_id == request.operation_id for op in advertised.operations):
                raise ToolError(
                    "invalid_argument",
                    f"operation {request.operation_id!r} is not advertised by {record.id} under this policy",
                )
            try:
                resolved = _selection_for(catalog, record, policy, binding)
            except Exception as exc:
                raise _blocked_fault(exc) from exc
            effective = {op.operation_id for op in resolved.inventory.operations}
            if request.operation_id not in effective:
                collection_key = request.operation_id.partition("#")[0]
                decision = next(
                    (item for item in resolved.claims if item.collection.key == collection_key),
                    None,
                )
                reason = getattr(decision, "reason", "operation is not published")
                remediation = getattr(
                    decision,
                    "remediation",
                    "Select the operation's collection and authorize its supplier.",
                )
                raise ToolError(
                    "extension_blocked",
                    f"operation {request.operation_id!r} is blocked: {reason}. {remediation}",
                    details={
                        "collection": collection_key,
                        "reason": reason,
                        "remediation": remediation,
                    },
                )

        grant = request.catalog_grant
        cache = object.__new__(ResourceCache)
        if grant is None:
            object.__setattr__(cache, "root", capture.root / ".pyxsd-cache")
            origins: dict[str, frozenset[tuple[str, ...]]] = {}
        else:
            object.__setattr__(cache, "root", Path(grant.root))
            from ..pipeline_worker import _granted_origins

            origins = _granted_origins(grant, catalog, cache)
        store = VerifiedResourceStore(cache)
        catalog_policy = CatalogResourcePolicy(
            catalog,
            _GrantedPolicy(capture_policy, origins),
            store=store,
            fetch_mode=FetchMode.OFFLINE,
        )
        from ..config import relaxng_limits_for_mcp

        document, _binding = _load_capture_document(
            catalog,
            catalog_policy,
            record,
            display_policy,
            capture_policy,
            request.document.path,
            relaxng_limits=relaxng_limits_for_mcp(request.limits),
        )

        def wire(value: object) -> Any:
            return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))

        if request.action == "describe":
            inventory = (
                describe_operations(document)
                if selection is None
                else describe_operations(document, selection=selection)
            )
            payload = _inventory_dict(
                inventory,
                target=str(record.id),
                policy=display_policy,
            )
            description = OperationDescriptionMessage.model_validate(wire(payload))
            result = OperationExecutionResult(action="describe", description=description)
            return result.model_dump(mode="json")
        assert request.operation_id is not None and selection is not None
        batch = call_operation(
            document,
            request.operation_id,
            request.arguments,
            selection=selection,
            many=request.many,
        )
        payload = {
            "operation_id": batch.operation_id,
            "items": [_item_dict(item) for item in batch.items],
            "total": batch.total,
            "complete": batch.complete,
        }
        message = OperationBatchMessage.model_validate(wire(payload))
        result = OperationExecutionResult(action="call", batch=message)
        return result.model_dump(mode="json")
    except ToolError:
        raise
    except InputPolicyError as exc:
        raise ToolError(
            "source_changed" if exc.code == "source_changed" else "resource_denied",
            str(exc),
            details={"code": exc.code},
        ) from exc
    except ResourceUnavailable as exc:
        raise ToolError("resource_denied", str(exc)) from exc
    except CatalogError as exc:
        raise _catalog_error(exc) from exc
    except PyXSDError as exc:
        raise ToolError("stale_evidence", str(exc)) from exc
    except (TypeError, ValueError, KeyError) as exc:
        raise ToolError("invalid_argument", str(exc)) from exc


class OperationsService:
    """Extension operation discovery, trusted calls and page identity."""

    def __init__(
        self,
        inputs: SessionInputs,
        pool: Any,
        *,
        outputs: OutputStore,
        pipeline: PipelineService,
        settings: Any,
        audit: AuditLogger | None = None,
    ) -> None:
        self.inputs, self.pool, self.outputs = inputs, pool, outputs
        self.pipeline, self.settings = pipeline, settings
        self.limits = inputs.limits
        self.tokens = PageTokens()
        self.audit = audit or AuditLogger()
        self.execution_backend = settings.execution_backend
        self.trusted_execution = pipeline.trusted_execution
        self.host_policy = settings.extension_policy()

    @asynccontextmanager
    async def _grant(self, catalog: Catalog) -> AsyncIterator[Any]:
        with tempfile.TemporaryDirectory(
            prefix="operation-grant-", dir=self.pipeline.grant_root
        ) as directory:
            root = Path(directory).resolve()
            grant = await anyio.to_thread.run_sync(self.pipeline._stage_grant, catalog, root)
            yield grant

    def _audit_event(
        self, operation: str, started: float, status: str, capture: InputCapture | None
    ) -> None:
        self.audit.emit(
            operation=operation,
            status=status,
            duration=time.monotonic() - started,
            workspace_id=None if capture is None else capture.workspace_id,
            generation=None if capture is None else capture.generation,
        )

    def _host_floor_config(self) -> ExtensionPolicyConfig | None:
        from pyxsd.extension_policy import ExtensionPolicy

        return (
            None
            if self.host_policy == ExtensionPolicy()
            else ExtensionPolicyConfig.from_policy(self.host_policy)
        )

    def _worker_policy_config(
        self, explicit: ExtensionPolicy | None
    ) -> ExtensionPolicyConfig | None:
        return None if explicit is None else ExtensionPolicyConfig.from_policy(explicit)

    def _position(self, page: Page, result_id: str) -> tuple[int, int | None]:
        budget = self.limits.page_items
        limit = page.limit if page.limit is not None else budget
        if limit is not None and budget is not None and limit > budget:
            raise ToolError("invalid_argument", "Page limit exceeds the operator budget")
        offset = 0 if page.cursor is None else self.tokens.decode_page(result_id, page.cursor)
        return offset, limit

    def _page_result(self, result_id: str, offset: int, returned: int, total: int) -> PageResult:
        truncated = offset + returned < total
        return PageResult(
            returned=returned,
            next_cursor=(
                self.tokens.encode_page(result_id, offset + returned) if truncated else None
            ),
            truncated=truncated,
            total=total,
        )

    def _resolve_target(
        self,
        catalog: Catalog,
        request: _OperationRequest,
        capture: InputCapture | None = None,
    ) -> Any:
        return resolve_catalog_target(catalog, request.target, request.schema_ref, capture)

    def _catalog_for(
        self,
        request: _OperationRequest,
        capture: InputCapture | None,
    ) -> Catalog:
        try:
            if capture is not None:
                return self.pipeline._build_catalog(
                    capture, request.catalog_manifests, request.catalog_overrides
                )
            from pyxsd.extension_policy import ExtensionPolicy

            host_floor = None if self.host_policy == ExtensionPolicy() else self.host_policy
            return build_catalog_with_grants(
                [],
                host_policy=host_floor,
                grant_specs=self.settings.extension_grant_specs(),
            )
        except BaseException as exc:
            raise _catalog_error(exc) from exc

    @staticmethod
    def _document_provenance(
        capture: InputCapture,
        request: _OperationRequest,
        *,
        target: str,
        policy: ExtensionPolicy,
        operation_id: str | None = None,
    ) -> dict[str, JsonValue]:
        assert request.document is not None
        entry = next(item for item in capture.files if item.path == request.document.path)
        provenance: dict[str, JsonValue] = {
            "workspace_id": capture.workspace_id,
            "generation": capture.generation,
            "document": {"path": entry.path, "digest": entry.digest, "size": entry.size},
            "target": target,
            "policy": cast(JsonValue, _policy_dict(policy)),
        }
        if operation_id is not None:
            provenance["operation_id"] = operation_id
        return provenance

    @staticmethod
    def _check_selection_shapes(request: _OperationRequest, binding: str) -> Any:
        xml_target = binding in ("xsd", "rng", "xml")
        if xml_target:
            if request.pointers:
                raise ToolError(
                    "invalid_argument", "pointers apply to native data; use select for XML"
                )
            return request.select
        if request.select is not None:
            raise ToolError(
                "invalid_argument",
                "select applies to XML targets; use pointers for native data",
            )
        return tuple(request.pointers) if request.pointers else None

    def _authorize_call(
        self,
        catalog: Catalog,
        record: Any,
        binding: str,
        policy_input: ExtensionPolicy | None,
        policy_display: ExtensionPolicy,
        operation_id: str,
    ) -> None:
        advertised = catalog.methods_for(record.id, extension_policy=policy_display)
        if not any(op.operation_id == operation_id for op in advertised.operations):
            raise ToolError(
                "invalid_argument",
                f"operation {operation_id!r} is not advertised by {record.id} under this policy",
            )
        try:
            resolved = _selection_for(catalog, record, policy_input, binding)
        except Exception as exc:
            raise _blocked_fault(exc) from exc
        effective = {op.operation_id for op in resolved.inventory.operations}
        if operation_id in effective:
            return
        collection_key = operation_id.partition("#")[0]
        decision = next(
            (item for item in resolved.claims if item.collection.key == collection_key),
            None,
        )
        reason = getattr(decision, "reason", "operation is not published")
        remediation = getattr(
            decision,
            "remediation",
            "Select the operation's collection and authorize its supplier.",
        )
        raise ToolError(
            "extension_blocked",
            f"operation {operation_id!r} is blocked: {reason}. {remediation}",
            details={
                "collection": collection_key,
                "reason": reason,
                "remediation": remediation,
            },
        )

    async def _describe_catalog(
        self,
        request: DescribeOperationsRequest,
        capture: InputCapture | None,
    ) -> ToolEnvelope:
        from pyxsd.operation_service import describe_operations
        from pyxsd.operations_cli import _inventory_dict

        catalog = self._catalog_for(request, capture)
        record = self._resolve_target(catalog, request, capture)
        explicit = narrow_extension_policy(self.host_policy, request)
        display = explicit if explicit is not None else self.host_policy
        inventory = describe_operations(catalog.methods_for(record.id, extension_policy=display))
        decisions = collection_decisions(catalog, record, explicit, display)
        payload = _inventory_dict(
            inventory,
            target=str(record.id),
            policy=display,
            decisions=decisions,
        )
        fingerprint = _catalog_fingerprint(catalog, record, display)
        result_id = _static_result_id(
            request, capture, target=str(record.id), policy=display, fingerprint=fingerprint
        )
        offset, limit = self._position(request.page, result_id)
        operations = cast(list[dict[str, JsonValue]], payload["operations"])
        total = len(operations)
        sliced = operations[offset:] if limit is None else operations[offset : offset + limit]
        payload = {**payload, "operations": cast(JsonValue, sliced)}
        page = self._page_result(result_id, offset, len(sliced), total)
        provenance: dict[str, JsonValue] = {
            "target": str(record.id),
            "execution_backend": self.execution_backend,
        }
        if capture is not None:
            provenance["workspace_id"] = capture.workspace_id
            provenance["generation"] = capture.generation
        return ToolEnvelope(
            data=cast(JsonValue, payload),
            provenance=provenance,
            page=page,
        )

    async def _document_operation(
        self,
        request: _OperationRequest,
        capture: InputCapture,
        *,
        action: Literal["describe", "call"],
    ) -> ToolEnvelope:
        from pyxsd.operations_cli import _binding_for

        from ..execution import ExtensionOperationRequest, OperationExecutionResult

        if self.execution_backend != "trusted-local" or self.trusted_execution is None:
            raise ToolError(
                "execution_unavailable",
                "Trusted-local execution is disabled",
                details={
                    "remediation": "Launch the server with --execution-backend trusted-local."
                },
            )
        assert request.document is not None
        _require_present(
            capture,
            [request.document.path, *(ref.path for ref in request.catalog_manifests)],
        )
        catalog = self._catalog_for(request, capture)
        record = self._resolve_target(catalog, request, capture)
        from pyxsd.catalog.errors import CatalogDefinitionError

        explicit = narrow_extension_policy(self.host_policy, request)
        display = explicit if explicit is not None else self.host_policy
        try:
            binding = _binding_for(record, catalog=catalog, policy=display)
        except CatalogDefinitionError as exc:
            raise ToolError("invalid_argument", str(exc)) from exc
        self._check_selection_shapes(request, binding)
        operation_id = getattr(request, "operation_id", None)
        if action == "call":
            assert isinstance(request, CallOperationRequest)
            assert operation_id is not None
            self._authorize_call(catalog, record, binding, explicit, display, operation_id)
        fingerprint = _catalog_fingerprint(catalog, record, display)
        result_id = _static_result_id(
            request, capture, target=str(record.id), policy=display, fingerprint=fingerprint
        )
        offset, limit = self._position(request.page, result_id)
        async with self._grant(catalog) as grant:
            wire_capture = capture_to_wire(capture).model_copy(
                update={"root": str(Path(capture.root).resolve())}
            )
            frame = ExtensionOperationRequest(
                request_id="execution",
                capture=wire_capture,
                limits=self.limits,
                action=action,
                target=str(record.id),
                document=request.document,
                catalog_manifests=request.catalog_manifests,
                catalog_overrides=request.catalog_overrides,
                catalog_grant=grant,
                extension_grants=self.settings.extension_grant_specs(),
                extension_policy=self._worker_policy_config(explicit),
                host_extension_policy=self._host_floor_config(),
                select=request.select,
                pointers=request.pointers,
                operation_id=operation_id,
                arguments=getattr(request, "arguments", {}),
                many=getattr(request, "many", False),
            )
            seconds = self.limits.transform_seconds
            deadline = None if seconds is None else time.monotonic() + seconds
            raw = await self.trusted_execution.run_operation(frame, deadline=deadline)
        try:
            result = OperationExecutionResult.model_validate(raw)
        except ValidationError as exc:
            raise ToolError("ipc_protocol", "Execution returned malformed operation data") from exc
        if result.action != action:
            raise ToolError("ipc_protocol", "Execution returned an unexpected operation result")
        provenance = self._document_provenance(
            capture,
            request,
            target=str(record.id),
            policy=display,
            operation_id=operation_id if action == "call" else None,
        )
        provenance["execution_backend"] = self.execution_backend
        if action == "describe":
            assert result.description is not None
            payload = cast(dict[str, JsonValue], result.description.model_dump(mode="json"))
            operations = cast(list[dict[str, JsonValue]], payload["operations"])
            total = len(operations)
            sliced = operations[offset:] if limit is None else operations[offset : offset + limit]
            payload = {**payload, "operations": cast(JsonValue, sliced)}
            page = self._page_result(result_id, offset, len(sliced), total)
            return ToolEnvelope(data=cast(JsonValue, payload), provenance=provenance, page=page)
        assert result.batch is not None
        payload = cast(dict[str, JsonValue], result.batch.model_dump(mode="json"))
        items = cast(list[dict[str, JsonValue]], payload["items"])
        total = result.batch.total
        sliced = items[offset:] if limit is None else items[offset : offset + limit]
        payload = {**payload, "items": cast(JsonValue, sliced)}
        page = self._page_result(result_id, offset, len(sliced), total)
        return ToolEnvelope(data=cast(JsonValue, payload), provenance=provenance, page=page)

    async def describe_operations(self, request: DescribeOperationsRequest) -> ToolEnvelope:
        """Describe published operations statically or on a captured selection.

        Static descriptions execute no supplier code. Document descriptions
        run in trusted-local execution on one verified input capture.
        """
        started, status, capture = time.monotonic(), "ok", None
        try:
            if request.document is None:
                if request.workspace_id is None:
                    return await self._describe_catalog(request, None)
                refs = _capture_refs(request, include_document=False)
                async with self.inputs.operation_capture(request.workspace_id, refs) as captured:
                    capture = captured
                    _require_present(capture, [ref.path for ref in request.catalog_manifests])
                    return await self._describe_catalog(request, capture)
            assert request.workspace_id is not None and request.document is not None
            refs = _capture_refs(request, include_document=True)
            async with self.inputs.operation_capture(request.workspace_id, refs) as captured:
                capture = captured
                return await self._document_operation(request, capture, action="describe")
        except BaseException:
            status = "error"
            raise
        finally:
            self._audit_event("describe_operations", started, status, capture)

    async def call_operation(self, request: CallOperationRequest) -> ToolEnvelope:
        """Call one published operation on a captured selection.

        The call requires launch-configured ``trusted-local`` execution and a
        host grant for the selected supplier. Results are bound to the capture
        generation, narrowed policy, arguments, operation and selection.
        """
        started, status, capture = time.monotonic(), "ok", None
        try:
            assert request.workspace_id is not None and request.document is not None
            refs = _capture_refs(request, include_document=True)
            async with self.inputs.operation_capture(request.workspace_id, refs) as captured:
                capture = captured
                return await self._document_operation(request, capture, action="call")
        except BaseException:
            status = "error"
            raise
        finally:
            self._audit_event("call_operation", started, status, capture)


class _WorkspaceCatalogPolicy:
    """Route ``/workspace/`` reads to the verified capture and others to the catalog."""

    def __init__(self, capture_policy: Any, catalog_policy: Any) -> None:
        self._capture = capture_policy
        self._catalog = catalog_policy

    def read(self, source: str, *, base: str | None, purpose: Any) -> Any:
        policy = self._capture if source.startswith("/workspace/") else self._catalog
        return policy.read(source, base=base, purpose=purpose)

    def parse(self, data: Any, context: Any) -> Any:
        policy = self._capture if str(data.source_id).startswith("/workspace/") else self._catalog
        return policy.parse(data, context)


class _ValidationContext:
    def __init__(
        self,
        request: Any,
        capture: InputCapture,
        catalog: Any,
        catalog_policy: Any,
        capture_policy: Any,
        input_policy: Any,
    ) -> None:
        self.request = request
        self.capture = capture
        self.catalog = catalog
        self.catalog_policy = catalog_policy
        self.capture_policy = capture_policy
        self.input_policy = input_policy
        self.entries = {item.path: item for item in capture.files}
        self.host_policy = (
            None
            if request.host_extension_policy is None
            else request.host_extension_policy.to_policy()
        )


def _catalog_grammar_fingerprint(target: str, schema_sha: str) -> str:
    payload = json.dumps({"target": target, "schema_sha256": schema_sha}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resolved_grammar_digest(catalog_policy: Any, record: Any) -> str:
    from pyxsd.catalog.fetch import _resolve_record
    from pyxsd.catalog.records import ResourceRecord, SchemaRecord

    if not isinstance(record, SchemaRecord):
        return hashlib.sha256(str(record.id).encode("utf-8")).hexdigest()
    resource = cast(ResourceRecord, catalog_policy.catalog._resolve_ref(record.resource))
    view = _resolve_record(
        catalog_policy,
        resource,
        base=None,
        purpose="schema",
        refresh=False,
        allow_network=False,
    )
    return view.digest


def _safe_fault_message(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _validation_fault(exc: Exception, message_bytes: int | None) -> dict[str, JsonValue]:
    from pyxsd.catalog.errors import CatalogError, ResourceUnavailable
    from pyxsd.exceptions import PyXSDError

    from ..worker_main import _operational_fault

    fault: Any
    if isinstance(exc, ToolError):
        fault = exc.fault
    elif isinstance(exc, ResourceUnavailable):
        fault = ToolError("resource-denied", _safe_fault_message(exc)).fault
    elif isinstance(exc, CatalogError):
        fault = _catalog_error(exc).fault
    elif isinstance(exc, InputPolicyError):
        fault = _operational_fault(exc, "invalid_xml", message_bytes)
    elif isinstance(exc, FileNotFoundError):
        fault = ToolError("not_found", _safe_fault_message(exc)).fault
    elif isinstance(exc, PyXSDError):
        fault = _operational_fault(exc, "invalid_argument", message_bytes)
    elif isinstance(exc, (TypeError, ValueError, KeyError)):
        fault = ToolError("invalid_argument", _safe_fault_message(exc)).fault
    else:
        fault = ToolError("operational-error", _safe_fault_message(exc)).fault
    return cast(dict[str, JsonValue], fault.model_dump(mode="json"))


def _build_trusted_schema_from_catalog(
    context: _ValidationContext, record: Any, builder: Any, policy: Any
) -> tuple[Any, str]:
    from dataclasses import replace

    from pyxsd import Extensions, Schema
    from pyxsd.operations_cli import _compile_catalog_schema

    from ..config import relaxng_limits_for_mcp

    if builder is None:
        builder = Extensions()
    schema = _compile_catalog_schema(
        context.catalog,
        record,
        builder=builder,
        extension_policy=policy,
        resource_policy=context.catalog_policy,
        relaxng_limits=relaxng_limits_for_mcp(context.request.limits),
        allow_network=False,
    )
    if schema.report.has_errors:
        raise ToolError("invalid_schema", "Schema reported compilation errors")
    composite = _WorkspaceCatalogPolicy(context.input_policy, context.catalog_policy)
    if isinstance(schema, Schema):
        schema.resource_policy = composite
    else:
        schema = replace(schema, _resource_policy=composite)
    schema_sha = _resolved_grammar_digest(context.catalog_policy, record)
    return schema, schema_sha


def _validate_one_item(context: _ValidationContext, item: Any) -> dict[str, Any]:
    from pyxsd.catalog.errors import ResourceUnavailable
    from pyxsd.catalog.records import FormatRecord, SchemaRecord
    from pyxsd.exceptions import PyXSDError
    from pyxsd.extension_policy import _constrain
    from pyxsd.operations_cli import _binding_for, _claims_for, _policy_dict
    from pyxsd.relaxng import RelaxNGSchema

    from ..cache import CompileRequest, compile_schema_ref, require_complete_schema
    from ..worker_main import _raise_operational

    request = context.request
    catalog = context.catalog
    record = catalog.resolve(item.target)
    if not isinstance(record, (SchemaRecord, FormatRecord)):
        raise ToolError(
            "invalid_argument", f"validation target {record.id} must be a schema or format record"
        )
    policy = item.extension_policy.to_policy()
    if context.host_policy is not None:
        try:
            policy = _constrain(policy, context.host_policy)
        except ValueError as exc:
            raise ToolError("invalid_argument", f"extension policy: {exc}") from exc
    binding = _binding_for(record, catalog=catalog, policy=policy)

    entry = context.entries.get(item.document.path)
    if entry is None:
        raise ToolError(
            "not_found",
            "Required file is not present in the workspace inputs",
            details={
                "role": "document",
                "path": item.document.path,
                "missing": [item.document.path],
            },
        )

    xml_target = isinstance(record, SchemaRecord) and record.language in ("xsd", "rng", "rnc")
    schema_fingerprint: str
    root_present: bool | None
    base_report: dict[str, JsonValue] | None
    if xml_target:
        builder = (
            None
            if policy.extension_validation == "off"
            else catalog.extensions_for(record.id, extension_policy=policy, binding=binding)
        )
        try:
            if item.schema_ref is not None:
                schema = compile_schema_ref(
                    CompileRequest(
                        capture=context.capture,
                        schema_ref=item.schema_ref,
                        hints=(),
                        processor_version=_pyxsd_version(),
                    ),
                    context.input_policy,
                    extensions=builder,
                    extension_policy=policy,
                )
                require_complete_schema(schema)
                grammar_path = "/workspace/" + item.schema_ref.source.path
                grammar_bytes = context.input_policy.read(
                    grammar_path, base=None, purpose="schema"
                ).content
                schema_sha = hashlib.sha256(grammar_bytes).hexdigest()
                schema_fingerprint = _capture_schema_fingerprint(context.capture, item.schema_ref)
            else:
                schema, schema_sha = _build_trusted_schema_from_catalog(
                    context, record, builder, policy
                )
                schema_fingerprint = _catalog_grammar_fingerprint(str(record.id), schema_sha)
            path = "/workspace/" + item.document.path
            parsed = (
                schema.parse(path, typed=True)
                if isinstance(schema, RelaxNGSchema)
                else schema.parse(path)
            )
        except ResourceUnavailable:
            raise
        except (InputPolicyError, PyXSDError) as exc:
            _raise_operational(exc, "invalid_xml", request.limits.message_bytes)
        validation = parsed.validation
        base_report = cast(dict[str, JsonValue], parsed.report.to_dict())
        root_present = parsed.root is not None
    else:
        document, _native_binding = _load_capture_document(
            catalog,
            context.catalog_policy,
            record,
            policy,
            context.capture_policy,
            item.document.path,
        )
        validation = document.validation
        base_report = (
            None
            if validation.base_report is None
            else cast(dict[str, JsonValue], validation.base_report.to_dict())
        )
        schema_sha = _resolved_grammar_digest(context.catalog_policy, record)
        schema_fingerprint = _catalog_grammar_fingerprint(str(record.id), schema_sha)
        root_present = None

    rule_report = cast(dict[str, JsonValue], validation.report.to_dict())
    claims = cast(
        list[dict[str, JsonValue]],
        _claims_for(catalog, record, validation.policy, binding),
    )
    doc_info: dict[str, JsonValue] = {
        "path": item.document.path,
        "digest": entry.digest,
        "size": entry.size,
    }
    provenance: dict[str, JsonValue] = {
        "workspace_id": request.workspace_id,
        "generation": request.generation,
        "document": doc_info,
        "schema_fingerprint": schema_fingerprint,
        "schema_sha256": schema_sha,
        "root_present": root_present,
    }
    return {
        "target": str(record.id),
        "document": doc_info,
        "provenance": provenance,
        "base_valid": validation.base_valid,
        "rules_valid": validation.rules_valid,
        "effective_valid": validation.effective_valid,
        "status": validation.status,
        "complete": validation.complete,
        "required_incomplete": validation.required_incomplete,
        "violation_count": validation.violation_count,
        "matched_count": validation.matched_count,
        "evaluated_count": validation.evaluated_count,
        "policy": cast(dict[str, JsonValue], _json_safe(_policy_dict(validation.policy))),
        "claims": claims,
        "base_report": base_report,
        "report": rule_report,
    }


def _pyxsd_version() -> str:
    from pyxsd import __version__

    return __version__


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=True, allow_nan=False))


def _capture_schema_fingerprint(capture: InputCapture, schema_ref: SchemaRef) -> str:
    from .exploration import ExplorationService

    return ExplorationService._fingerprint(capture, schema_ref)


def execute_validation_request(request: Any) -> dict[str, JsonValue]:
    """Execute one validated extension validation frame in a trusted process.

    Rebuilds the offline catalog, reapplies only launch grants, verifies the
    narrowed policy against the host floor, and runs native parsing and
    additive rules on the exact captured bytes. Returns per-item native base
    and rule reports with provenance; expected per-item failures are typed
    item faults rather than frame failures.

    :raises ToolError: When catalog or grant setup itself fails.
    """
    from pyxsd.catalog.cache import ResourceCache
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.settings import FetchMode

    from ..captures import InputResourcePolicy
    from ..catalog_guard import check_workspace_catalog
    from ..execution import ExtensionValidationResult
    from ..pipeline_worker import _CapturePolicy, _granted_origins, _GrantedPolicy
    from ..workers import capture_from_wire

    capture = capture_from_wire(request.capture)
    capture_policy = _CapturePolicy(capture, request.limits)
    input_policy = InputResourcePolicy(capture, request.limits)
    from pyxsd.catalog.sources import ManifestOffer

    offers = []
    for ref in request.catalog_manifests:
        captured = capture_policy.read(ref.path, base=None, purpose="schema")
        offers.append(
            ManifestOffer(
                captured.content,
                ref.path,
                base_directory=str((capture.root / ref.path).parent),
            )
        )
    source = _OffersSource(offers, request.catalog_overrides)
    host_policy = (
        request.host_extension_policy.to_policy()
        if request.host_extension_policy is not None
        else None
    )
    catalog = build_catalog_with_grants(
        [source],
        host_policy=host_policy,
        grant_specs=request.extension_grants,
    )
    check_workspace_catalog(catalog, [offer.source_id for offer in offers])

    grant = request.catalog_grant
    cache = object.__new__(ResourceCache)
    if grant is None:
        object.__setattr__(cache, "root", capture.root / ".pyxsd-cache")
        origins: dict[str, frozenset[tuple[str, ...]]] = {}
    else:
        object.__setattr__(cache, "root", Path(grant.root))
        origins = _granted_origins(grant, catalog, cache)
    store = VerifiedResourceStore(cache)
    catalog_policy = CatalogResourcePolicy(
        catalog,
        _GrantedPolicy(capture_policy, origins),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    context = _ValidationContext(
        request, capture, catalog, catalog_policy, capture_policy, input_policy
    )
    items = []
    for item in request.items:
        try:
            items.append(_validate_one_item(context, item))
        except Exception as exc:
            items.append(
                {
                    "target": item.target,
                    "document": {"path": item.document.path},
                    "fault": _validation_fault(exc, request.limits.message_bytes),
                }
            )
    result = ExtensionValidationResult.model_validate({"items": items})
    return result.model_dump(mode="json")
