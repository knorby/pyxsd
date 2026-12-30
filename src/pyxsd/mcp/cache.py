"""Bounded live schemas for clean workers, never the coordinator or user code.

Acquisition is synchronous: the worker dispatcher owns its thread and holds the
cache entry for the complete parse/query/projection operation. Capture manifests
are immutable inputs; changed bytes under an old manifest fail closed and cause
recompilation against the current capture.
"""

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic import JsonValue
from pyxsd import Schema
from pyxsd import relaxng as relaxng_compiler
from pyxsd.binding import ParseModes
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.schema_context import last_components, remember_components

from .captures import InputCapture, InputPolicyError, InputResourcePolicy
from .config import Limits, relaxng_limits_for_mcp
from .contracts import CompileOptions, SchemaRef
from .errors import ToolError
from .safe_io import validate_paths

if TYPE_CHECKING:
    from pyxsd.extension_policy import ExtensionPolicy
    from pyxsd.extensions import Extensions

    from .worker_protocol import XsltPreviewOperation

CompiledSchema = Schema | RelaxNGSchema


def _closure_policy(schema: CompiledSchema) -> InputResourcePolicy:
    """Return the worker policy that owns a leased schema's closure."""
    policy = schema.resource_policy if isinstance(schema, Schema) else schema._resource_policy
    assert isinstance(policy, InputResourcePolicy)
    return policy


def require_complete_schema(schema: CompiledSchema) -> None:
    """Fail closed when a leased schema's closure or report is unusable.

    A dependency recorded without a digest means the compiled closure is
    incomplete (for example an unresolved include); schema report errors mean
    the compiled schema itself is invalid. Warnings alone never fail here.
    Introspection-only callers may skip this check to diagnose broken schemas.
    """
    policy = _closure_policy(schema)
    missing = [dep.path for dep in policy.dependencies if dep.digest is None]
    if missing:
        raise ToolError(
            "schema_incomplete",
            "Schema closure is missing required files",
            details={"missing": [str(path) for path in missing], "path": missing[0]},
        )
    if schema.report.has_errors:
        raise ToolError(
            "invalid_schema",
            "Schema reported compilation errors",
            details={"errors": schema.report.error_count},
        )


def require_xsd_schema(schema: CompiledSchema) -> Schema:
    """Narrow a leased schema for a path that still has XSD-only behavior.

    Phase 7 tasks replace these narrow call sites one at a time. Until then a
    RELAX NG schema is an explicit unsupported capability, never an internal
    failure or an XSD reinterpretation.
    """
    if isinstance(schema, Schema):
        return schema
    raise ToolError(
        "unsupported_capability",
        "This operation requires an XSD schema",
        details={"format": "relax-ng"},
    )


@dataclass(frozen=True)
class CompileRequest:
    capture: InputCapture
    schema_ref: SchemaRef
    hints: tuple[tuple[str | None, str], ...]
    processor_version: str

    def __post_init__(self) -> None:
        # Frozen wire models still contain mutable mappings. Own a private copy.
        object.__setattr__(self, "schema_ref", self.schema_ref.model_copy(deep=True))


def _reject_relaxng_xsd_options(request: CompileRequest) -> None:
    """Keep XSD-only compile inputs out of RELAX NG before any read."""
    options = request.schema_ref.options
    defaults = CompileOptions()
    rejected: list[JsonValue] = []
    if options.binding != defaults.binding:
        rejected.append("binding")
    if options.namespaces != defaults.namespaces:
        rejected.append("namespaces")
    if options.xsd_version != defaults.xsd_version:
        rejected.append("xsd_version")
    if options.namespace_schemas != defaults.namespace_schemas:
        rejected.append("namespace_schemas")
    if request.hints:
        rejected.append("hints")
    if rejected:
        raise ToolError(
            "invalid_argument",
            "RELAX NG schemas accept only default XSD compile options",
            details={"format": "relax-ng", "rejected": rejected},
        )


def compile_schema_ref(
    request: CompileRequest,
    policy: InputResourcePolicy,
    *,
    extensions: "Extensions | None" = None,
    extension_policy: "ExtensionPolicy | None" = None,
) -> CompiledSchema:
    """Compile one cache request with the language it explicitly names.

    This is the only cached worker compiler dispatch. RELAX NG reads every
    resource through *policy* and receives the cache's fixed budgets; it never
    receives XML parser overrides, custom datatype factories, or the XSD
    compiler's options. ``extensions`` and ``extension_policy`` are accepted
    only for uncached trusted compilation; :class:`SchemaCache` never passes
    them, so cached entries remain standards-only.
    """
    if request.schema_ref.format == "relax-ng":
        _reject_relaxng_xsd_options(request)
        if extensions is None and extension_policy is None:
            return relaxng_compiler.compile(
                "/workspace/" + request.schema_ref.source.path,
                resource_policy=policy,
                limits=relaxng_limits_for_mcp(policy.limits),
            )
        return relaxng_compiler.compile(
            "/workspace/" + request.schema_ref.source.path,
            resource_policy=policy,
            limits=relaxng_limits_for_mcp(policy.limits),
            extensions=extensions,
            extension_policy=extension_policy,
        )
    options = request.schema_ref.options
    mode = ParseModes.LAX if options.binding == "lax" else ParseModes.STRICT
    if extensions is None and extension_policy is None:
        return Schema.compile(
            "/workspace/" + request.schema_ref.source.path,
            mode=mode.replace(namespaces=options.namespaces),
            xsd_version=options.xsd_version,
            namespace_schemas={
                k: "/workspace/" + v.path for k, v in options.namespace_schemas.items()
            },
            schema_location_pairs=[(ns, path) for ns, path in request.hints],
            resource_policy=policy,
        )
    return Schema.compile(
        "/workspace/" + request.schema_ref.source.path,
        mode=mode.replace(namespaces=options.namespaces),
        xsd_version=options.xsd_version,
        namespace_schemas={k: "/workspace/" + v.path for k, v in options.namespace_schemas.items()},
        schema_location_pairs=[(ns, path) for ns, path in request.hints],
        resource_policy=policy,
        extensions=extensions,
        extension_policy=extension_policy,
    )


@dataclass(frozen=True)
class CacheInfo:
    hits: int
    misses: int
    evictions: int
    bypasses: int
    stale: int
    entries: int
    active: int


@dataclass
class _Entry:
    schema: CompiledSchema
    policy: InputResourcePolicy
    last_used: float
    pins: int = 0
    owner: int | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


def _key(request: CompileRequest, limits: Limits) -> str:
    refs = [request.schema_ref.source, *request.schema_ref.options.namespace_schemas.values()]
    for ref in refs:
        validate_paths([ref.path])
    data = {
        "files": sorted((item.path, item.digest, item.size) for item in request.capture.files),
        "schema": request.schema_ref.model_dump(mode="json"),
        "hints": request.hints,
        "processor": request.processor_version,
        # Fixed per cache, but part of the identity a reused entry was built
        # under. A digest keeps the key bounded and comparable.
        "limits": hashlib.sha256(
            json.dumps(limits.model_dump(mode="json"), sort_keys=True).encode()
        ).hexdigest(),
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def xslt_capability_profile() -> dict[str, JsonValue]:
    """Return the clean worker's actual, non-extensible XSLT engine identity."""
    from pyxsd.xslt import XsltProcessor

    processor = XsltProcessor()
    return {
        "language": processor.language,
        "xpath": processor.xpath,
        "schema_aware": processor.schema_aware,
        "xsd_version": processor.xsd_version,
        "validation": processor.validation,
        "validation_type": processor.validation_type,
        "default_collation": processor.default_collation,
        "static_options": dict(processor.static_options),
    }


def xslt_preview_cache_key(
    operation: "XsltPreviewOperation",
    limits: Limits,
    *,
    workspace_id: str,
    profile: Mapping[str, JsonValue] | None = None,
) -> str:
    """Identify one clean XSLT execution from every input a cache would need.

    No preview result or compiled stylesheet is currently cached: the key is
    audit-facing identity, so a later cache cannot reuse an entry whose
    workspace, transform kind, retained bytes, schema, parameters, invocation
    options, engine profile or limits differ. Capture paths are logical and the
    host capture root is never part of the identity.
    """
    data: dict[str, JsonValue] = {
        "workspace": workspace_id,
        "operation": operation.kind,
        "role": operation.role,
        "transform": operation.transform.model_dump(mode="json"),
        "capture": [
            {"path": item.path, "digest": item.digest, "size": item.size}
            for item in sorted(operation.capture.files, key=lambda item: item.path)
        ],
        "document": None
        if operation.document is None
        else operation.document.model_dump(mode="json"),
        "source_schema": None
        if operation.source_schema is None
        else operation.source_schema.model_dump(mode="json"),
        "target_schema": None
        if operation.target_schema is None
        else operation.target_schema.model_dump(mode="json"),
        "profile": dict(xslt_capability_profile() if profile is None else profile),
        "limits": hashlib.sha256(
            json.dumps(limits.model_dump(mode="json"), sort_keys=True).encode()
        ).hexdigest(),
    }
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=True).encode("utf-8")
    ).hexdigest()


class SchemaCache:
    """Serialize each schema's leases, pin active entries and evict idle LRU entries.

    The count bound includes bypassed temporary compiles. Runtime memory limits
    remain mandatory: entry counts are not estimates of generated object sizes.
    No Document is retained. Derived registries owned by a schema die with it.
    """

    def __init__(
        self, limits: Limits, *, enabled: bool = True, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.limits, self.enabled, self.clock = limits, enabled, clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._temporary = 0
        self._closed = False
        self._hits = self._misses = self._evictions = self._bypasses = self._stale = 0

    def info(self) -> CacheInfo:
        with self._lock:
            return CacheInfo(
                self._hits,
                self._misses,
                self._evictions,
                self._bypasses,
                self._stale,
                len(self._entries),
                self._temporary + sum(e.pins for e in self._entries.values()),
            )

    def sweep(self) -> None:
        with self._lock:
            for key, entry in list(self._entries.items()):
                if (
                    not entry.pins
                    and self.limits.cache_idle_seconds is not None
                    and self.clock() - entry.last_used >= self.limits.cache_idle_seconds
                ):
                    del self._entries[key]
                    self._evictions += 1

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for key, entry in list(self._entries.items()):
                if not entry.pins:
                    del self._entries[key]

    def _compile(self, request: CompileRequest) -> _Entry:
        policy = InputResourcePolicy(request.capture, self.limits)
        return _Entry(compile_schema_ref(request, policy), policy, self.clock())

    @contextmanager
    def acquire(self, request: CompileRequest) -> Iterator[CompiledSchema]:
        previous = last_components()
        entry: _Entry | None = None
        pinned = False
        key = _key(request, self.limits)
        try:
            with self._lock:
                if self._closed:
                    raise ToolError("cache_closed", "Schema cache is closed")
                self.sweep()
                entry = self._entries.get(key) if self.enabled else None
                if entry is not None:
                    if entry.owner == threading.get_ident():
                        raise ToolError("cache_busy", "Schema leases are not reentrant")
                    # Verify every dependency against the current capture. A
                    # deleted/changed capture invalidates the entry, not the request.
                    policy = InputResourcePolicy(request.capture, self.limits)
                    try:
                        for dep in entry.policy.dependencies:
                            with suppress(FileNotFoundError):
                                policy.read(dep.path, base=None, purpose="schema")
                    except InputPolicyError as exc:
                        self._stale += 1
                        if exc.code != "source_changed":
                            raise
                        del self._entries[key]
                        entry = None
                    if entry is not None:
                        entry.policy.rebind(request.capture)
                        self._hits += 1
                        self._entries.move_to_end(key)
                if entry is None:
                    if (
                        self.limits.cache_entries is not None
                        and len(self._entries) + self._temporary >= self.limits.cache_entries
                    ):
                        idle = next((k for k, e in self._entries.items() if not e.pins), None)
                        if idle is None:
                            raise ToolError("cache_busy", "All schema cache entries are leased")
                        del self._entries[idle]
                        self._evictions += 1
                    entry = self._compile(request)
                    if self.enabled:
                        self._entries[key] = entry
                        self._misses += 1
                    else:
                        self._temporary += 1
                        self._bypasses += 1
                entry.pins += 1
                pinned = True
            with entry.lock:
                entry.owner = threading.get_ident()
                try:
                    yield entry.schema
                finally:
                    entry.owner = None
        finally:
            # Do not alter the library's legacy last-parser behavior globally.
            # Worker operations restore their thread's prior compatibility view.
            remember_components(previous)
            if entry is not None and pinned:
                with self._lock:
                    entry.pins -= 1
                    entry.last_used = self.clock()
                    if not self.enabled:
                        self._temporary -= 1
                    elif self._closed and not entry.pins:
                        self._entries.pop(key, None)
