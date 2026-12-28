"""Coordinator service for D6 pipeline tools.

Catalog, provider, fetch, verify, and lock operations run in the
coordinator over immutable workspace captures. Inspection, routes,
compilation, and built-in runs are delegated to the clean worker through
``PipelineOperation`` — plans, programs, and adapters never cross into the
coordinator, and run outputs return only as verified ``OutputStore``
artifacts. Errors keep the Task 7 presentation codes and remediation.
"""

import hashlib
import json
import os
import secrets
import tempfile
import time
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Annotated, Any, Literal, cast

import anyio

from pydantic import Field, JsonValue, ValidationError, model_validator

from .captures import InputCapture
from .catalog_guard import check_workspace_catalog, is_installed_provider_record
from .contracts import (
    ArtifactRef,
    ExtensionNarrowing,
    ExtensionPolicyConfig,
    FileRef,
    Nonempty,
    Page,
    PageResult,
    ToolEnvelope,
    WireModel,
)
from .errors import ToolError
from .execution import ProviderEnvironmentSlice, TrustedLocalExecution, capture_pipeline_output
from .inputs import SessionInputs
from .output_store import OutputRef, OutputStore
from .pagination import PageTokens
from .pipeline_contracts import (
    CatalogOverrides,
    CatalogRefId,
    FormatCatalogId,
    FormulaCatalogId,
    OutputName,
    PipelineConfig,
    PipelineOutputRef,
    ProfileCatalogId,
    RouteId,
    TransformCatalogId,
)
from .safe_io import SafeDirectory
from .worker_protocol import CatalogCacheGrant, PipelineOperation
from .workers import WorkerPool, capture_to_wire

__all__ = [
    "CatalogFetchRequest",
    "CatalogLockRequest",
    "CatalogRecordsRequest",
    "CatalogRefId",
    "CatalogVerifyRequest",
    "FormulaCatalogId",
    "PipelineCompileRequest",
    "PipelineInspectRequest",
    "PipelineRoutesRequest",
    "PipelineRunRequest",
    "PipelineService",
    "ProviderCatalogId",
    "ProvidersRequest",
]

_TOKEN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_MAX_MANIFESTS = 32
_MAX_REFS = 32

ProviderCatalogId = Annotated[
    str,
    Field(
        pattern=rf"^catalog:{_TOKEN}/provider/{_TOKEN}@{_TOKEN}$",
        max_length=256,
    ),
]
HintModeValue = Literal["off", "inspect", "additive", "document"]
CatalogKindValue = Literal[
    "resource",
    "schema",
    "format",
    "profile",
    "transform",
    "provider",
    "formula",
    "requirement",
]


class _CatalogRequest(ExtensionNarrowing):
    workspace_id: Nonempty
    catalog_manifests: Annotated[tuple[FileRef, ...], Field(max_length=_MAX_MANIFESTS)] = ()
    catalog_overrides: CatalogOverrides = ()


class CatalogRecordsRequest(_CatalogRequest):
    """List catalog records, or show one record by canonical reference."""

    action: Literal["list", "show"] = "list"
    kind: CatalogKindValue | None = None
    ref: CatalogRefId | None = None
    page: Page = Field(default_factory=Page)


class ProvidersRequest(_CatalogRequest):
    """List provider probes, or show one provider by canonical reference."""

    action: Literal["list", "show"] = "list"
    ref: ProviderCatalogId | None = None
    page: Page = Field(default_factory=Page)


class CatalogFetchRequest(_CatalogRequest):
    """Fetch catalog resources into the verified session cache."""

    refs: Annotated[tuple[CatalogRefId, ...], Field(min_length=1, max_length=_MAX_REFS)]
    allow_network: bool = False


class CatalogVerifyRequest(_CatalogRequest):
    """Verify catalog resources offline against their recorded pins."""

    refs: Annotated[tuple[CatalogRefId, ...], Field(min_length=1, max_length=_MAX_REFS)]


class CatalogLockRequest(_CatalogRequest):
    """Create, verify, or update a catalog lock held as an MCP artifact."""

    action: Literal["create", "verify", "update"]
    profile: ProfileCatalogId | None = None
    formula: FormulaCatalogId | None = None
    transform_ids: Annotated[tuple[TransformCatalogId, ...], Field(max_length=32)] = ()
    refs: Annotated[tuple[CatalogRefId, ...], Field(max_length=_MAX_REFS)] = ()
    # The MCP SDK JSON-parses object-looking string arguments before tool
    # validation, so a lock document may arrive as text or as the parsed
    # JSON object; both forms are canonicalized by _lock_sync.
    lock_json: JsonValue = None

    @model_validator(mode="after")
    def check_selection(self) -> "CatalogLockRequest":
        if len(set(self.transform_ids)) != len(self.transform_ids):
            raise ValueError("transform_ids must not repeat a transform")
        if self.transform_ids and self.formula is None:
            raise ValueError("transform_ids require a formula selection")
        return self


class _PipelineRequest(ExtensionNarrowing):
    workspace_id: Nonempty
    document: FileRef
    catalog_manifests: Annotated[tuple[FileRef, ...], Field(max_length=_MAX_MANIFESTS)] = ()
    catalog_overrides: CatalogOverrides = ()
    source_format: FormatCatalogId | None = None
    hints: HintModeValue | None = None
    group: Annotated[str | None, Field(min_length=1, max_length=256)] = None
    allow_document_catalogs: bool = False
    document_base_uri: Annotated[str | None, Field(max_length=2048)] = None


class PipelineInspectRequest(_PipelineRequest):
    """Inspect one captured document without executing it."""


class PipelineRoutesRequest(_PipelineRequest):
    """Enumerate typed routes from the source format to a target format."""

    target_format: FormatCatalogId
    profile: ProfileCatalogId | None = None
    formula: FormulaCatalogId | None = None


class PipelineCompileRequest(_PipelineRequest):
    """Compile one profile or association program into a bounded plan DTO."""

    profile: ProfileCatalogId | None = None


class PipelineRunRequest(_PipelineRequest):
    """Run exactly one selected route or one exact ordered transform chain."""

    target_format: FormatCatalogId | None = None
    profile: ProfileCatalogId | None = None
    formula: FormulaCatalogId | None = None
    route_id: RouteId | None = None
    transform_ids: Annotated[tuple[TransformCatalogId, ...], Field(max_length=32)] = ()
    outputs: Annotated[tuple[OutputName, ...], Field(min_length=1, max_length=8)]


def _invalid(exc: ValidationError) -> ToolError:
    issue = exc.errors(include_input=False, include_context=False, include_url=False)[0]
    return ToolError("invalid_argument", str(issue["msg"]))


def _jsonable(value: Any) -> JsonValue:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return cast(JsonValue, value)


def _fault(error: BaseException) -> ToolError:
    """Map a coordinator failure onto the shared presentation error DTO."""
    if isinstance(error, ToolError):
        return error
    if isinstance(error, FileNotFoundError):
        return ToolError(
            "not_found",
            str(error) or "resource not found",
            details={"code": "not_found"},
        )
    from pyxsd.pipeline.presentation import present_error

    dto = present_error(error)
    payload = asdict(dto)
    return ToolError(
        str(payload["code"] or "operational-error"),
        str(payload["message"] or payload["code"]),
        details={"error": _jsonable(payload)},
    )


def _artifact(reference: OutputRef) -> ArtifactRef:
    return ArtifactRef(
        id=reference.id,
        path=str(reference.path),
        media_type=reference.media_type,
        size=reference.size,
        digest=reference.digest,
        created_at=reference.created_at,
        kind=reference.kind,
    )


class _BytesSource:
    """Catalog source yielding exact manifest snapshots already verified."""

    def __init__(self, offers: Iterable[Any], overrides: tuple[str, ...]) -> None:
        self._offers = tuple(offers)
        self.overrides = overrides

    def manifests(self) -> Iterator[Any]:
        return iter(self._offers)


class PipelineService:
    """Workspace captures, catalog operations, and clean-worker dispatch."""

    def __init__(
        self,
        inputs: SessionInputs,
        pool: WorkerPool,
        *,
        outputs: OutputStore,
        execution_backend: str = "disabled",
        provider_env: Mapping[str, Iterable[str]] | None = None,
        extension_policy: Any = None,
        extension_grants: Iterable[Any] = (),
    ) -> None:
        from pyxsd.extension_policy import ExtensionPolicy

        self.inputs, self.pool, self.outputs = inputs, pool, outputs
        self.limits = pool.limits
        self.tokens = PageTokens()
        self.staging = outputs.storage.scratch / "pipeline-staging"
        self.staging.mkdir(mode=0o700, exist_ok=True)
        self.execution_backend = execution_backend
        self.provider_env = {
            provider_id: tuple(env_names) for provider_id, env_names in (provider_env or {}).items()
        }
        self.host_extension_policy = (
            ExtensionPolicy() if extension_policy is None else extension_policy
        )
        self.extension_grants = tuple(extension_grants)
        # Trusted-local is the only path for external providers; the clean
        # worker alone serves built-in-only runs when this stays None.
        self.trusted_execution = (
            TrustedLocalExecution(self.staging / "trusted-exec", self.limits)
            if execution_backend == "trusted-local"
            else None
        )
        self.cache_root = self.staging / "catalog-cache"
        self.grant_root = self.staging / "catalog-grants"
        self.grant_root.mkdir(mode=0o700, exist_ok=True)
        # Transport/resolver seams for the explicit-fetch remote policy.
        # Tests substitute a fake transport; production uses the stdlib
        # HTTPS transport and system resolver.
        self.remote_transport: Any = None
        self.remote_resolver: Any = None

    @asynccontextmanager
    async def _capture(
        self, workspace_id: str, refs: tuple[FileRef, ...]
    ) -> AsyncIterator[InputCapture]:
        async with self.inputs.operation_capture(workspace_id, refs) as capture:
            present = {item.path for item in capture.files}
            missing = sorted({ref.path for ref in refs if ref.path not in present})
            if missing:
                raise ToolError(
                    "not_found",
                    "Required file is not present in the workspace inputs",
                    details={"path": missing[0], "missing": [str(path) for path in missing]},
                )
            yield capture

    @staticmethod
    def _workspace_provenance(capture: InputCapture) -> dict[str, JsonValue]:
        return {"workspace_id": capture.workspace_id, "generation": capture.generation}

    @staticmethod
    def _result_id(request: WireModel, capture: InputCapture) -> str:
        data = {
            "request": request.model_dump(mode="json", exclude={"page"}),
            "generation": capture.generation,
            "files": [(item.path, item.digest, item.size) for item in capture.files],
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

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

    def _build_catalog(
        self, capture: InputCapture, manifests: tuple[FileRef, ...], overrides: CatalogOverrides
    ) -> Any:
        from pyxsd.catalog.sources import ManifestOffer
        from pyxsd.extension_policy import ExtensionPolicy

        from .services.operations import build_catalog_with_grants

        offers = []
        with SafeDirectory(capture.root, self.limits) as directory:
            for ref in manifests:
                captured = directory.read(ref.path, max_bytes=self.limits.schema_file_bytes)
                offers.append(
                    ManifestOffer(
                        captured.content,
                        ref.path,
                        base_directory=str((capture.root / ref.path).parent),
                    )
                )
        host_floor = (
            None if self.host_extension_policy == ExtensionPolicy() else self.host_extension_policy
        )
        catalog = build_catalog_with_grants(
            [_BytesSource(offers, overrides)],
            host_policy=host_floor,
            grant_specs=self.extension_grants,
        )
        check_workspace_catalog(catalog, [offer.source_id for offer in offers])
        return catalog

    def _store(self) -> Any:
        from pyxsd.catalog.cache import ResourceCache
        from pyxsd.catalog.resources import VerifiedResourceStore

        cache = object.__new__(ResourceCache)
        object.__setattr__(cache, "root", self.cache_root)
        return VerifiedResourceStore(cache)

    def _ensure_cache_dirs(self) -> None:
        for directory in ("objects/sha256", "members", "metadata", "locks"):
            (self.cache_root / directory).mkdir(parents=True, exist_ok=True)

    def _catalog_policy(self, catalog: Any, store: Any, *, allow_network: bool) -> Any:
        from pyxsd.catalog.policy import CatalogResourcePolicy
        from pyxsd.catalog.settings import FetchMode
        from pyxsd.remote import RemoteResourcePolicy

        remote = RemoteResourcePolicy(
            allow_remote_hints=allow_network,
            allow_local_remote=allow_network,
            transport=self.remote_transport,
            resolver=self.remote_resolver,
        )
        return CatalogResourcePolicy(
            catalog,
            remote,
            store=store,
            fetch_mode=FetchMode.ON_DEMAND if allow_network else FetchMode.OFFLINE,
        )

    def _fetch_views(self, catalog: Any, refs: list[str], *, allow_network: bool) -> Any:
        from pyxsd.catalog.errors import ResourceUnavailable
        from pyxsd.catalog.records import ResourceRecord
        from pyxsd.pipeline.errors import Remediation

        store = self._store()
        if not allow_network:
            for ref in refs:
                record = catalog.resolve(ref)
                if isinstance(record, ResourceRecord) and record.url is not None:
                    object_path = self.cache_root / "objects" / "sha256" / record.sha256
                    if not object_path.exists():
                        summary = (
                            f"the catalog resource {record.url} is not in the verified "
                            "cache; run pyxsd_catalog_fetch with allow_network to "
                            "retrieve it deliberately"
                        )
                        raise ResourceUnavailable(summary, remediation=Remediation(summary))
        if allow_network:
            self._ensure_cache_dirs()
        policy = self._catalog_policy(catalog, store, allow_network=allow_network)
        views = catalog.fetch(list(refs), store, policy)
        for view in views:
            view.read_bytes()
        return views

    def _stage_grant(self, catalog: Any, root: Path) -> CatalogCacheGrant:
        from pyxsd.catalog.cache import ResourceCache
        from pyxsd.catalog.errors import CatalogError
        from pyxsd.catalog.fetch import _resolve_record
        from pyxsd.catalog.records import ResourceRecord
        from pyxsd.catalog.resources import VerifiedResourceStore
        from pyxsd.resource_policy import ResourcePolicyError

        from .worker_protocol import CatalogCacheEntry, CatalogCacheOrigin

        store = self._store()
        policy = self._catalog_policy(catalog, store, allow_network=False)
        staged: dict[str, bytes] = {}
        expected_origins: dict[str, set[tuple[tuple[str, ...], str | None]]] = {}
        candidates: list[CatalogCacheEntry] = []
        for record in sorted(catalog.records.values(), key=lambda item: str(item.id)):
            if not isinstance(record, ResourceRecord) or record.url is None:
                continue
            source_record = (
                record
                if record.archive_entry is None
                else replace(record, archive_entry=None, entry_sha256=None)
            )
            try:
                view = _resolve_record(
                    policy,
                    source_record,
                    base=None,
                    purpose="schema",
                    refresh=False,
                    allow_network=False,
                )
                content = view.read_bytes()
            except (CatalogError, ResourcePolicyError):
                continue
            origins = tuple((tuple(origin.chain), origin.source_id) for origin in view.origins)
            staged[record.sha256] = content
            expected_origins.setdefault(record.sha256, set()).update(origins)
            candidates.append(
                CatalogCacheEntry(
                    record_id=str(record.id),
                    source_digest=record.sha256,
                    origins=tuple(
                        CatalogCacheOrigin(chain=chain, source_id=source_id)
                        for chain, source_id in origins
                    ),
                    staged=f"objects/sha256/{record.sha256}",
                )
            )
        for directory in ("objects/sha256", "members", "metadata", "locks"):
            (root / directory).mkdir(mode=0o700, parents=True, exist_ok=True)
        for digest, content in staged.items():
            (root / "objects" / "sha256" / digest).write_bytes(content)
            sorted_origins = sorted(
                expected_origins[digest], key=lambda item: (item[1] or "", item[0])
            )
            encoded = {
                "format": 1,
                "origins": [
                    {"chain": list(chain), "source_id": source_id}
                    for chain, source_id in sorted_origins
                ],
                "entries": {},
            }
            (root / "metadata" / f"{digest}.json").write_text(
                json.dumps(encoded, sort_keys=True), encoding="utf-8"
            )
        cache = object.__new__(ResourceCache)
        object.__setattr__(cache, "root", root)
        staged_store = VerifiedResourceStore(cache)
        staged_policy = self._catalog_policy(catalog, staged_store, allow_network=False)
        verified: list[CatalogCacheEntry] = []
        for entry in candidates:
            record = catalog.resolve(entry.record_id)
            try:
                view = _resolve_record(
                    staged_policy,
                    record,
                    base=None,
                    purpose="schema",
                    refresh=False,
                    allow_network=False,
                )
                view.read_bytes()
            except (CatalogError, ResourcePolicyError):
                continue
            verified.append(entry)
        return CatalogCacheGrant(root=str(root), entries=tuple(verified))

    def _provider_environment_slices(self, catalog: Any) -> tuple[ProviderEnvironmentSlice, ...]:
        from pyxsd.catalog.ids import CatalogId

        if not self.provider_env:
            return ()
        slices: list[ProviderEnvironmentSlice] = []
        for provider_id in sorted(self.provider_env):
            env_names = self.provider_env[provider_id]
            record = catalog.records.get(CatalogId.parse(provider_id))
            if not is_installed_provider_record(record):
                continue
            granted = {name: os.environ[name] for name in env_names if name in os.environ}
            if not granted:
                continue
            slices.append(
                ProviderEnvironmentSlice(
                    provider_id=str(record.id),
                    distribution=record.distribution,
                    entry_point=record.entry_point,
                    environment=granted,
                )
            )
        return tuple(slices)

    @asynccontextmanager
    async def _operation_catalog(
        self, capture: InputCapture, config: PipelineConfig
    ) -> AsyncIterator[tuple[CatalogCacheGrant, tuple[ProviderEnvironmentSlice, ...]]]:
        try:
            catalog = await anyio.to_thread.run_sync(
                self._build_catalog, capture, config.catalog_manifests, config.catalog_overrides
            )
        except BaseException as exc:
            raise _fault(exc) from exc
        provider_environment = self._provider_environment_slices(catalog)
        with tempfile.TemporaryDirectory(prefix="catalog-grant-", dir=self.grant_root) as directory:
            root = Path(directory).resolve()
            grant = await anyio.to_thread.run_sync(self._stage_grant, catalog, root)
            yield grant, provider_environment

    @asynccontextmanager
    async def _catalog_grant(
        self, capture: InputCapture, config: PipelineConfig
    ) -> AsyncIterator[CatalogCacheGrant]:
        async with self._operation_catalog(capture, config) as (grant, _):
            yield grant

    def _narrowed_policy(self, request: ExtensionNarrowing) -> Any:
        from .services.operations import narrow_extension_policy

        return narrow_extension_policy(self.host_extension_policy, request)

    def _catalog_methods(
        self,
        catalog: Any,
        record: Any,
        request: ExtensionNarrowing,
    ) -> tuple[dict[str, JsonValue], dict[str, JsonValue]]:
        from pyxsd.operations_cli import _inventory_dict

        from .services.operations import collection_decisions

        explicit = self._narrowed_policy(request)
        display = explicit if explicit is not None else self.host_extension_policy
        inventory = catalog.methods_for(record.id, extension_policy=display)
        decisions = collection_decisions(catalog, record, explicit, display)
        methods = _inventory_dict(
            inventory,
            target=record.id,
            policy=display,
            decisions=decisions,
        )
        discovery = {
            "describe_operations": "pyxsd_describe_operations",
            "call_operation": "pyxsd_call_operation",
        }
        return cast(dict[str, JsonValue], methods), cast(dict[str, JsonValue], discovery)

    @staticmethod
    def _extension_collections(catalog: Any) -> list[JsonValue]:
        entries: list[JsonValue] = []
        for collection in sorted(
            catalog.extension_index.collections.values(), key=lambda item: item.key
        ):
            defaults = catalog.extension_index.defaults_for(collection.target)
            entries.append(
                cast(
                    JsonValue,
                    {
                        "key": collection.key,
                        "target": str(collection.target),
                        "binding": collection.binding,
                        "supplier": collection.supplier,
                        "implementation_revision": collection.implementation_revision,
                        "default": collection.key in defaults,
                        "requirements": [str(item) for item in collection.requirements],
                        "source_id": collection.provenance.source_id,
                    },
                )
            )
        return entries

    def _records_sync(
        self, capture: InputCapture, request: CatalogRecordsRequest
    ) -> tuple[dict[str, JsonValue], PageResult | None]:
        try:
            from pyxsd.catalog.records import FormatRecord, SchemaRecord
            from pyxsd.pipeline_cli import _record_dict

            catalog = self._build_catalog(
                capture, request.catalog_manifests, request.catalog_overrides
            )
            self._narrowed_policy(request)
            if request.action == "show":
                if request.ref is None:
                    raise ToolError("invalid_argument", "Showing a record requires ref")
                record = catalog.resolve(request.ref)
                data: dict[str, JsonValue] = {"record": _record_dict(record)}
                if isinstance(record, (SchemaRecord, FormatRecord)):
                    methods, discovery = self._catalog_methods(catalog, record, request)
                    data["methods"] = methods
                    data["discovery"] = discovery
                return data, None
            records = sorted(catalog.records.values(), key=lambda record: str(record.id))
            if request.kind is not None:
                records = [record for record in records if record.id.kind.value == request.kind]
            result_id = self._result_id(request, capture)
            offset, limit = self._position(request.page, result_id)
            total = len(records)
            sliced = records[offset:] if limit is None else records[offset : offset + limit]
            data = {
                "records": cast(JsonValue, [_record_dict(item) for item in sliced]),
                "total": total,
                "aliases": cast(JsonValue, dict(catalog.aliases)),
                "sources": cast(JsonValue, list(catalog.sources)),
                "extensions": cast(JsonValue, self._extension_collections(catalog)),
                "discovery": cast(
                    JsonValue,
                    {
                        "describe_operations": "pyxsd_describe_operations",
                        "call_operation": "pyxsd_call_operation",
                    },
                ),
            }
            return data, self._page_result(result_id, offset, len(sliced), total)
        except BaseException as exc:
            raise _fault(exc) from exc

    @staticmethod
    def _provider_registry(catalog: Any) -> Any:
        from pyxsd.pipeline.xslt import _register_builtin_xslt
        from pyxsd.providers.registry import ProviderRegistry

        registry = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
        _register_builtin_xslt(catalog, registry)
        return registry

    def _providers_sync(
        self, capture: InputCapture, request: ProvidersRequest
    ) -> tuple[dict[str, JsonValue], PageResult | None]:
        try:
            from pyxsd.catalog.records import ProviderRecord
            from pyxsd.pipeline_cli import _probe_dict, _record_dict

            catalog = self._build_catalog(
                capture, request.catalog_manifests, request.catalog_overrides
            )
            registry = self._provider_registry(catalog)
            if request.action == "show":
                if request.ref is None:
                    raise ToolError("invalid_argument", "Showing a provider requires ref")
                record = catalog.resolve(request.ref)
                data: dict[str, JsonValue] = {
                    "record": cast(JsonValue, _record_dict(record)),
                    "probe": _jsonable(_probe_dict(registry.probe(record))),
                }
                return data, None
            records = sorted(
                (
                    record
                    for record in catalog.records.values()
                    if isinstance(record, ProviderRecord)
                ),
                key=lambda record: str(record.id),
            )
            result_id = self._result_id(request, capture)
            offset, limit = self._position(request.page, result_id)
            total = len(records)
            sliced = records[offset:] if limit is None else records[offset : offset + limit]
            entries = [
                _jsonable(
                    {
                        "record": _record_dict(record),
                        "probe": _probe_dict(registry.probe(record)),
                    }
                )
                for record in sliced
            ]
            return (
                {"providers": cast(JsonValue, entries), "total": total},
                self._page_result(result_id, offset, len(sliced), total),
            )
        except BaseException as exc:
            raise _fault(exc) from exc

    def _fetch_sync(
        self, capture: InputCapture, request: CatalogFetchRequest
    ) -> dict[str, JsonValue]:
        try:
            catalog = self._build_catalog(
                capture, request.catalog_manifests, request.catalog_overrides
            )
            views = self._fetch_views(
                catalog, list(request.refs), allow_network=request.allow_network
            )
            fetched = [
                {
                    "id": str(view.record_id),
                    "sha256": view.source_digest,
                    "source": view.source,
                }
                for view in views
            ]
            return {"fetched": cast(JsonValue, fetched)}
        except BaseException as exc:
            raise _fault(exc) from exc

    def _verify_sync(
        self, capture: InputCapture, request: CatalogVerifyRequest
    ) -> dict[str, JsonValue]:
        try:
            from pyxsd.catalog.records import ResourceRecord, SchemaRecord

            catalog = self._build_catalog(
                capture, request.catalog_manifests, request.catalog_overrides
            )
            entries: list[dict[str, JsonValue]] = []
            for ref in request.refs:
                record = catalog.resolve(ref)
                if isinstance(record, ResourceRecord):
                    view = self._fetch_views(catalog, [str(record.id)], allow_network=False)[0]
                    entries.append(
                        {
                            "id": str(record.id),
                            "kind": "resource",
                            "sha256": view.source_digest,
                            "source": view.source,
                        }
                    )
                elif isinstance(record, SchemaRecord):
                    view = self._fetch_views(
                        catalog, [str(record.resource.to_id())], allow_network=False
                    )[0]
                    entries.append(
                        {
                            "id": str(record.id),
                            "kind": "schema",
                            "sha256": view.source_digest,
                            "source": view.source,
                        }
                    )
                else:
                    entries.append(
                        {
                            "id": str(record.id),
                            "kind": record.id.kind.value,
                            "sha256": None,
                            "source": None,
                        }
                    )
            return {"verified": cast(JsonValue, entries), "total": len(entries)}
        except BaseException as exc:
            raise _fault(exc) from exc

    @staticmethod
    def _change_dict(change: Any) -> dict[str, JsonValue]:
        return {
            "pointer": change.pointer,
            "kind": change.kind,
            "before": cast(JsonValue, change.before),
            "after": cast(JsonValue, change.after),
        }

    def _lock_transforms(
        self, catalog: Any, record: Any, selected: tuple[str, ...]
    ) -> tuple[Any, ...]:
        from pyxsd.catalog.errors import CatalogError
        from pyxsd.catalog.formulas import _route_transforms
        from pyxsd.catalog.preflight import FormulaPreflight

        try:
            if selected:
                chosen = [catalog.resolve(text) for text in selected]
            else:
                report = FormulaPreflight(
                    catalog, self._store(), providers=None, policy=None
                ).describe(record)
                sequences = {
                    tuple(step.transform_id for step in route.steps) for route in report.routes
                }
                if not sequences:
                    raise ToolError(
                        "invalid_argument",
                        f"no route is discovered for formula {record.id}",
                    )
                if len(sequences) > 1:
                    rendered = " ; ".join(" -> ".join(sequence) for sequence in sorted(sequences))
                    raise ToolError(
                        "invalid_argument",
                        f"formula {record.id} has multiple discovered routes ({rendered}); "
                        "pass transform_ids for the selected route",
                    )
                chosen = [catalog.resolve(ref) for ref in next(iter(sequences))]
            return _route_transforms(catalog, record, chosen)
        except (CatalogError, KeyError) as error:
            raise ToolError("invalid_argument", str(error)) from error

    def _lock_sync(
        self, capture: InputCapture, request: CatalogLockRequest
    ) -> tuple[dict[str, JsonValue], str | None]:
        try:
            from pyxsd.catalog.lock import CatalogLock, select_lock

            catalog = self._build_catalog(
                capture, request.catalog_manifests, request.catalog_overrides
            )
            extension_policy = self._narrowed_policy(request)
            if request.action == "create":
                formula = request.formula
                if request.profile is not None and formula is not None:
                    raise ToolError(
                        "invalid_argument",
                        "Creating a lock accepts a profile or a formula, not both",
                    )
                if request.profile is None and formula is None:
                    raise ToolError(
                        "invalid_argument", "Creating a lock requires a profile or a formula"
                    )
                record = catalog.resolve(formula if formula is not None else request.profile)
                transforms: tuple[Any, ...] = ()
                if formula is not None:
                    transforms = self._lock_transforms(catalog, record, request.transform_ids)
                try:
                    target = select_lock(catalog, record)
                except ValueError as error:
                    raise ToolError("invalid_argument", str(error)) from error
                views = (
                    self._fetch_views(catalog, list(request.refs), allow_network=False)
                    if request.refs
                    else ()
                )
                view_ids = {str(view.record_id) for view in views}
                aliases = [
                    key
                    for key, target in sorted(catalog.aliases.items())
                    if target == str(record.id) or target in view_ids
                ]
                selection_options: dict[str, Any] = {}
                if formula is not None:
                    selection_options = {
                        "providers": self._provider_registry(catalog),
                        "policy": self._catalog_policy(catalog, self._store(), allow_network=False),
                        "trusted": False,
                    }
                lock = CatalogLock._record_selection(
                    catalog,
                    target,
                    aliases,
                    None,
                    views,
                    extension_policy=extension_policy,
                    transforms=transforms,
                    **selection_options,
                )
                locked = sorted(json.loads(lock.to_json())["resources"])
                if formula is None:
                    selection: dict[str, JsonValue] = {"profile": str(record.id)}
                else:
                    selection = {
                        "formula": str(record.id),
                        "transforms": cast(JsonValue, [str(item.id) for item in transforms]),
                    }
                data = {
                    "action": "create",
                    **selection,
                    "resources": cast(JsonValue, locked),
                }
                return data, lock.to_json()
            if request.lock_json is None:
                raise ToolError(
                    "invalid_argument",
                    f"A lock {request.action} requires lock_json",
                )
            lock_text = (
                request.lock_json
                if isinstance(request.lock_json, str)
                else json.dumps(request.lock_json, ensure_ascii=False, separators=(",", ":"))
            )
            lock = CatalogLock.from_json(lock_text)
            if request.action == "verify":
                changes = lock.verify(catalog, extension_policy=extension_policy)
                policy = self._catalog_policy(catalog, self._store(), allow_network=False)
                lock.resolve(catalog, policy=policy, extension_policy=extension_policy)
                return (
                    {
                        "action": "verify",
                        "changes": cast(JsonValue, [self._change_dict(item) for item in changes]),
                    },
                    None,
                )
            if not request.refs and json.loads(lock.to_json())["resources"]:
                raise ToolError(
                    "invalid_argument", "Updating a lock requires at least one resource ref"
                )
            views = (
                self._fetch_views(catalog, list(request.refs), allow_network=False)
                if request.refs
                else ()
            )
            updated = lock.update(catalog, resources=views, extension_policy=extension_policy)
            return (
                {
                    "action": "update",
                    "changes": cast(
                        JsonValue,
                        [self._change_dict(item) for item in updated.changes],
                    ),
                },
                updated.lock.to_json(),
            )
        except BaseException as exc:
            raise _fault(exc) from exc

    async def catalog_records(self, request: CatalogRecordsRequest) -> ToolEnvelope:
        async with self._capture(request.workspace_id, request.catalog_manifests) as capture:
            data, page = await anyio.to_thread.run_sync(self._records_sync, capture, request)
            return ToolEnvelope(
                data=data, provenance=self._workspace_provenance(capture), page=page
            )

    async def providers(self, request: ProvidersRequest) -> ToolEnvelope:
        async with self._capture(request.workspace_id, request.catalog_manifests) as capture:
            data, page = await anyio.to_thread.run_sync(self._providers_sync, capture, request)
            return ToolEnvelope(
                data=data, provenance=self._workspace_provenance(capture), page=page
            )

    async def catalog_fetch(self, request: CatalogFetchRequest) -> ToolEnvelope:
        async with self._capture(request.workspace_id, request.catalog_manifests) as capture:
            data = await anyio.to_thread.run_sync(self._fetch_sync, capture, request)
            return ToolEnvelope(data=data, provenance=self._workspace_provenance(capture))

    async def catalog_verify(self, request: CatalogVerifyRequest) -> ToolEnvelope:
        async with self._capture(request.workspace_id, request.catalog_manifests) as capture:
            data = await anyio.to_thread.run_sync(self._verify_sync, capture, request)
            return ToolEnvelope(data=data, provenance=self._workspace_provenance(capture))

    async def catalog_lock(self, request: CatalogLockRequest) -> ToolEnvelope:
        async with self._capture(request.workspace_id, request.catalog_manifests) as capture:
            data, lock_text = await anyio.to_thread.run_sync(self._lock_sync, capture, request)
            artifacts: list[ArtifactRef] = []
            if lock_text is not None:
                reference = await self.outputs.put_bytes(
                    lock_text.encode("utf-8"),
                    name="catalog-lock.json",
                    media_type="application/json",
                    kind="catalog-lock",
                )
                artifacts.append(_artifact(reference))
                data = {**data, "lock_json": lock_text}
            return ToolEnvelope(
                data=data,
                provenance=self._workspace_provenance(capture),
                artifacts=artifacts,
            )

    @staticmethod
    def _pipeline_refs(request: _PipelineRequest) -> tuple[FileRef, ...]:
        return (request.document, *request.catalog_manifests)

    def _config(self, capture: InputCapture, request: _PipelineRequest) -> PipelineConfig:
        from pyxsd.extension_policy import ExtensionPolicy

        entries = {item.path: item for item in capture.files}
        explicit = self._narrowed_policy(request)
        host_floor = (
            None
            if self.host_extension_policy == ExtensionPolicy()
            else ExtensionPolicyConfig.from_policy(self.host_extension_policy)
        )
        try:
            return PipelineConfig(
                document=request.document,
                document_digest=entries[request.document.path].digest,
                catalog_manifests=request.catalog_manifests,
                catalog_overrides=request.catalog_overrides,
                document_base_uri=request.document_base_uri,
                source_format=request.source_format,
                target_format=getattr(request, "target_format", None),
                profile=getattr(request, "profile", None),
                formula=getattr(request, "formula", None),
                hints=request.hints,
                group=request.group,
                allow_document_catalogs=request.allow_document_catalogs,
                extension_policy=(
                    None if explicit is None else ExtensionPolicyConfig.from_policy(explicit)
                ),
                host_extension_policy=host_floor,
                extension_grants=self.extension_grants,
            )
        except ValidationError as exc:
            raise _invalid(exc) from exc

    def _pipeline_provenance(
        self, capture: InputCapture, request: _PipelineRequest
    ) -> dict[str, JsonValue]:
        entry = next(item for item in capture.files if item.path == request.document.path)
        return {
            "workspace_id": capture.workspace_id,
            "generation": capture.generation,
            "document": {"path": entry.path, "digest": entry.digest, "size": entry.size},
        }

    async def _worker(
        self,
        capture: InputCapture,
        config: PipelineConfig,
        action: Literal["inspect", "routes", "compile", "run"],
        provenance: dict[str, JsonValue],
        **fields: Any,
    ) -> dict[str, JsonValue]:
        # Coordinator captures live under tempfile roots whose spelling may
        # differ from the resolved paths catalog local reads produce (for
        # example /var vs /private/var on macOS); send the resolved root so
        # the worker's capture mapping recognizes manifest-anchored paths.
        wire = capture_to_wire(capture).model_copy(
            update={"root": str(Path(capture.root).resolve())}
        )
        try:
            operation = PipelineOperation(
                request_id=secrets.token_hex(16),
                capture=wire,
                config=config,
                action=action,
                **fields,
            )
        except ValidationError as exc:
            raise _invalid(exc) from exc
        seconds = (
            self.limits.transform_seconds if action == "run" else self.limits.compile_query_seconds
        )
        deadline = None if seconds is None else time.monotonic() + seconds
        reply = await self.pool.run(operation, deadline=deadline)
        if reply.status == "error":
            assert reply.fault is not None
            raise ToolError(
                reply.fault.code,
                reply.fault.message,
                retryable=reply.fault.retryable,
                details={**reply.fault.details, **provenance},
            )
        if not isinstance(reply.result, dict):
            raise ToolError("ipc_protocol", "Worker returned malformed pipeline data")
        return reply.result

    @staticmethod
    def _worker_data(result: dict[str, JsonValue], key: str) -> dict[str, JsonValue]:
        data = result.get(key)
        if not isinstance(data, dict):
            raise ToolError("ipc_protocol", "Worker returned malformed pipeline data")
        return data

    async def inspect(self, request: PipelineInspectRequest) -> ToolEnvelope:
        if self._narrowed_policy(request) is not None and request.hints in (
            "additive",
            "document",
        ):
            raise ToolError(
                "invalid_argument",
                "extension policy options cannot be combined with enabled association hints",
            )
        async with self._capture(request.workspace_id, self._pipeline_refs(request)) as capture:
            provenance = self._pipeline_provenance(capture, request)
            config = self._config(capture, request)
            async with self._catalog_grant(capture, config) as grant:
                result = await self._worker(
                    capture, config, "inspect", provenance, catalog_grant=grant
                )
            return ToolEnvelope(
                data={
                    "inspection": self._worker_data(result, "inspection"),
                    "discovery": cast(
                        JsonValue,
                        {
                            "describe_operations": "pyxsd_describe_operations",
                            "call_operation": "pyxsd_call_operation",
                        },
                    ),
                },
                provenance=provenance,
            )

    async def routes(self, request: PipelineRoutesRequest) -> ToolEnvelope:
        async with self._capture(request.workspace_id, self._pipeline_refs(request)) as capture:
            provenance = self._pipeline_provenance(capture, request)
            config = self._config(capture, request)
            async with self._catalog_grant(capture, config) as grant:
                result = await self._worker(
                    capture, config, "routes", provenance, catalog_grant=grant
                )
            data: dict[str, JsonValue] = {
                "routes": self._worker_data(result, "routes"),
                "discovery": cast(
                    JsonValue,
                    {
                        "describe_operations": "pyxsd_describe_operations",
                        "call_operation": "pyxsd_call_operation",
                    },
                ),
            }
            if "setup" in result:
                data["setup"] = self._worker_data(result, "setup")
            return ToolEnvelope(data=data, provenance=provenance)

    async def compile(self, request: PipelineCompileRequest) -> ToolEnvelope:
        explicit = self._narrowed_policy(request)
        if explicit is not None and request.hints in ("additive", "document"):
            raise ToolError(
                "invalid_argument",
                "extension policy options require a catalog profile compiled with --profile",
            )
        async with self._capture(request.workspace_id, self._pipeline_refs(request)) as capture:
            provenance = self._pipeline_provenance(capture, request)
            config = self._config(capture, request)
            async with self._catalog_grant(capture, config) as grant:
                result = await self._worker(
                    capture, config, "compile", provenance, catalog_grant=grant
                )
            return ToolEnvelope(
                data={
                    "plan": self._worker_data(result, "plan"),
                    "discovery": cast(
                        JsonValue,
                        {
                            "describe_operations": "pyxsd_describe_operations",
                            "call_operation": "pyxsd_call_operation",
                        },
                    ),
                },
                provenance=provenance,
            )

    def _read_outputs(self, root: Path, refs: list[PipelineOutputRef]) -> list[bytes]:
        """Capture each scoped output through its private single-link inode."""
        try:
            directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise ToolError(
                "source_changed",
                "Pipeline output changed after execution",
                retryable=True,
                details={"name": refs[0].name if refs else None},
            ) from exc
        try:
            return [
                capture_pipeline_output(directory_fd, ref, limit=self.pool.limits.output_bytes)
                for ref in refs
            ]
        finally:
            os.close(directory_fd)

    async def _run_envelope(
        self,
        result_data: dict[str, JsonValue],
        refs: list[PipelineOutputRef],
        payloads: list[bytes],
        provenance: dict[str, JsonValue],
    ) -> ToolEnvelope:
        artifacts: list[ArtifactRef] = []
        outputs_data: list[dict[str, JsonValue]] = []
        for ref, payload in zip(refs, payloads, strict=True):
            stored = await self.outputs.put_bytes(
                payload,
                name=ref.name,
                media_type=ref.media_type,
                kind="pipeline-output",
            )
            artifacts.append(_artifact(stored))
            outputs_data.append(
                {
                    "name": ref.name,
                    "media_type": ref.media_type,
                    "size": ref.size,
                    "digest": ref.digest,
                    "id": stored.id,
                }
            )
        return ToolEnvelope(
            data={
                "result": cast(JsonValue, result_data),
                "outputs": cast(JsonValue, outputs_data),
            },
            provenance=provenance,
            artifacts=artifacts,
        )

    async def run(self, request: PipelineRunRequest) -> ToolEnvelope:
        explicit = self._narrowed_policy(request)
        if explicit is not None and request.transform_ids:
            raise ToolError(
                "invalid_argument",
                "extension policy options cannot be combined with transform_ids",
            )
        async with self._capture(request.workspace_id, self._pipeline_refs(request)) as capture:
            provenance = self._pipeline_provenance(capture, request)
            config = self._config(capture, request)
            async with self._operation_catalog(capture, config) as (grant, provider_environment):
                try:
                    with tempfile.TemporaryDirectory(
                        prefix="pipeline-run-", dir=self.staging
                    ) as directory:
                        root = Path(directory)
                        result = await self._worker(
                            capture,
                            config,
                            "run",
                            provenance,
                            route_id=request.route_id,
                            transform_ids=request.transform_ids,
                            outputs=request.outputs,
                            output_directory=str(root),
                            catalog_grant=grant,
                        )
                        result_data = result.get("result")
                        outputs_raw = result.get("outputs")
                        if not isinstance(result_data, dict) or not isinstance(outputs_raw, list):
                            raise ToolError(
                                "ipc_protocol", "Worker returned malformed pipeline data"
                            )
                        try:
                            refs = [PipelineOutputRef.model_validate(item) for item in outputs_raw]
                        except ValidationError as exc:
                            raise ToolError(
                                "ipc_protocol", "Worker returned malformed pipeline output metadata"
                            ) from exc
                        payloads = await anyio.to_thread.run_sync(self._read_outputs, root, refs)
                        return await self._run_envelope(result_data, refs, payloads, provenance)
                except ToolError as exc:
                    from pyxsd.pipeline._formula_setup import _FORMULA_ROUTE_PREFIX

                    # A route blocked only because it needs an external provider
                    # reruns through trusted-local execution; every other fault
                    # (and a disabled backend) keeps the clean worker's verdict,
                    # including its route ID and remediation.
                    if (
                        exc.fault.code != "route-blocked"
                        or self.execution_backend != "trusted-local"
                        or self.trusted_execution is None
                        or (
                            request.route_id is not None
                            and request.route_id.startswith(_FORMULA_ROUTE_PREFIX)
                            and not (exc.fault.details or {}).get("requires_trusted")
                        )
                    ):
                        raise
                    seconds = self.limits.transform_seconds
                    deadline = None if seconds is None else time.monotonic() + seconds
                    captured = await self.trusted_execution.run_pipeline(
                        capture,
                        config,
                        route_id=request.route_id,
                        transform_ids=request.transform_ids,
                        outputs=request.outputs,
                        deadline=deadline,
                        catalog_grant=grant,
                        provider_environment=provider_environment,
                    )
                    return await self._run_envelope(
                        captured.result,
                        [item.ref for item in captured.outputs],
                        [item.content for item in captured.outputs],
                        provenance,
                    )
