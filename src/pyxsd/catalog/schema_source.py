"""Immutable declarative schema sources over verified catalog resources."""

from __future__ import annotations

import copy
import os
import posixpath
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Literal, cast
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import Element

from pyxsd.binding import ParseModes
from pyxsd.catalog.cache import ResourceCache, ResourceLimits, resolve_cache_root
from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    ResourceUnavailable,
)
from pyxsd.catalog.extension_resolution import ResolvedExtensions
from pyxsd.catalog.ids import CatalogRef
from pyxsd.catalog.oasis import XmlCatalog, XmlCatalogResolver
from pyxsd.catalog.policy import CatalogResourcePolicy, _LocationResolver
from pyxsd.catalog.records import (
    NativeValue,
    ResourceRecord,
    SchemaAcquisition,
    SchemaBinding,
    SchemaRecord,
    SchemaResolver,
)
from pyxsd.catalog.registry import Catalog, _schema_resources
from pyxsd.catalog.resources import (
    ResolvedResource,
    VerifiedResourceStore,
    _package_path,
    _package_source,
)
from pyxsd.catalog.settings import FetchMode
from pyxsd.dtd.limits import DTDLimits
from pyxsd.dtd.schema import DTDSchema
from pyxsd.extension_policy import ExtensionPolicy
from pyxsd.extensions import Extensions
from pyxsd.namespaces import NamespaceContext
from pyxsd.pipeline.errors import Remediation
from pyxsd.relaxng import RelaxNGLimits, RelaxNGSchema
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePurpose
from pyxsd.resource_refs import classify_resource, resolve_reference
from pyxsd.schema import Schema

__all__ = ["SchemaSource"]

_Origin = tuple[str, str, int]
_CompiledSchema = Schema | RelaxNGSchema | DTDSchema
_COMPILE_CACHE: dict[tuple[object, ...], _CompiledSchema] = {}
_COMPILE_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True, init=False)
class SchemaSource:
    """Immutable declarative schema source obtained from a loaded catalog.

    Construction and attribute inspection perform no I/O, fetch, supplier
    import, or schema compilation. :meth:`fetch` explicitly acquires the
    declared closure from verified local, package, or cached remote bytes.

    :meth:`compile` compiles the declared grammar offline under its binding,
    engine settings, resolver, and extension policy, without degrading to the
    network. It supports DTD, XSD and RELAX NG XML or compact grammars, builds a
    declarative ``oasis-xml-catalog`` resolver from the closure resource URL or
    declared local ``base_uri``, defaults to grammar-only compilation, and
    accepts explicit ``extensions="declared"`` activation or
    ``extension_policy="off"`` grammar-only override. Successful compilations
    are cached per process by schema, closure, cache root, acquisition mode,
    binding, resolver, engine settings, RELAX NG limits, extension
    selection/policy, and remote-policy identity; ``fresh=True`` recompiles,
    and private caller extension builders or a host-authorized
    ``resource_policy`` bypass the shared cache.
    """

    _catalog: Catalog
    _record: SchemaRecord
    _cache_root: Path
    _remote_policy: RemoteResourcePolicy | None
    _resource_policy: CatalogResourcePolicy | None

    def __init__(self) -> None:
        raise TypeError("obtain a SchemaSource through Catalog.schema_source()")

    @property
    def record(self) -> SchemaRecord:
        """Return the selected schema catalog record."""
        return self._record

    @property
    def schema(self) -> SchemaRecord:
        """Return the selected schema record as a read-only schema view."""
        return self._record

    @property
    def closure(self) -> tuple[ResourceRecord, ...]:
        """Return the ordered closure as resolved resource records."""
        return _schema_resources(self._catalog, self._record)

    @property
    def binding(self) -> SchemaBinding:
        """Return the declared XSD binding recipe, or the namespaced default."""
        return self._record.binding or SchemaBinding()

    @property
    def acquisition(self) -> SchemaAcquisition | None:
        """Return the declared explicit-fetch acquisition policy, if any."""
        return self._record.acquisition

    @property
    def resolver(self) -> SchemaResolver | None:
        """Return the declared location resolver recipe, if any."""
        return self._record.resolver

    @property
    def extensions(self) -> str | None:
        """Return the declared extension-selection reference, if any."""
        return self._record.extensions

    def fetch(self, refresh: bool = False) -> tuple[ResolvedResource, ...]:
        """Explicitly acquire the declared resource closure in declared order.

        Local and package resources are verified directly. Remote resources
        require declared acquisition origins and a response-byte limit; a
        caller-supplied remote policy narrows those origins and limits further.
        Cached verified resources are reused unless *refresh* requests retrieval
        again. Explicit calls to this method and ``compile(allow_network=True)``
        (which fetches first) are the only source operations that may use the
        network.

        :raises TypeError: *refresh* is not an exact bool.
        :raises CatalogDefinitionError: A remote origin is not declared or is
            narrowed away, or a package/local dependency is invalid.
        :raises ResourceUnavailable: A remote acquisition policy is missing or
            a remote resource is not cached during an offline compile.
        :raises ResourceVerificationError: Bytes violate a pin or resource limit.
        """
        if type(refresh) is not bool:
            raise TypeError("refresh must be a bool")
        closure = self.closure
        if self._resource_policy is not None:
            return self._fetch_with_host_policy(closure, refresh=refresh)
        effective, limits = self._effective_remote_policy(closure, require_acquisition=True)
        store = VerifiedResourceStore(ResourceCache(self._cache_root), limits)
        policy = CatalogResourcePolicy(
            self._catalog,
            effective,
            store=store,
            fetch_mode=FetchMode.ON_DEMAND,
        )
        views = self._catalog.fetch(
            [record.id for record in closure], store, policy, refresh=refresh
        )
        for view in views:
            view.read_bytes()
        return views

    def compile(
        self,
        allow_network: bool = False,
        fresh: bool = False,
        extensions: Literal["declared"] | Extensions | None = None,
        extension_policy: ExtensionPolicy | Literal["off"] | None = None,
        relaxng_limits: RelaxNGLimits | None = None,
        engine_settings: Mapping[str, NativeValue] | None = None,
    ) -> Schema | RelaxNGSchema | DTDSchema:
        """Compile this schema offline from its verified declared closure.

        ``allow_network=True`` is the explicit convenience that fetches the
        closure first and then compiles offline; the default never attempts
        network access. ``fresh=True`` bypasses a cached process-local result
        and recompiles from verified bytes. ``extensions`` accepts ``None``
        for grammar-only compilation, a caller-supplied ``Extensions`` builder,
        or ``"declared"`` for the catalog's declared default selection;
        ``extension_policy="off"`` selects grammar-only policy and overrides a
        declared selection without importing a supplier. Private caller
        builders bypass shared process caching. Supported languages are XSD,
        DTD, RELAX NG XML, and compact RELAX NG. DTD compilation uses finite
        budgets constrained by host closure limits and rejects extension
        selections and language-specific overrides. A declared OASIS resolver is built
        from its pinned closure resource, using the resource URL or a declared
        local ``base_uri`` as the resolver base.

        ``relaxng_limits`` supplies optional work and retention budgets for
        RELAX NG compilation and every later instance parse; it is ignored for
        XSD schemas. ``engine_settings`` overrides the record's native engine
        settings for this compilation without changing the record.
        A source constructed with a host-authorized ``resource_policy`` uses
        that policy and verified store directly, validates any declared
        acquisition origins, and bypasses the shared compile cache.

        :raises TypeError: A flag, extension builder, policy, engine-settings
            mapping, or RELAX NG limits value has an invalid type.
        :raises CatalogDefinitionError: The language, resolver, extension
            selection, binding, engine settings, or a relative dependency is
            unsupported or undeclared.
        :raises ResourceUnavailable: A remote acquisition policy is missing or
            verified bytes are not cached offline.
        :raises ResourceVerificationError: Resource bytes violate a pin or limit.
        """
        if type(allow_network) is not bool:
            raise TypeError("allow_network must be a bool")
        if type(fresh) is not bool:
            raise TypeError("fresh must be a bool")
        if isinstance(extensions, str):
            if extensions != "declared":
                raise TypeError("extensions must be None, 'declared', or an Extensions builder")
        elif extensions is not None and not isinstance(extensions, Extensions):
            raise TypeError("extensions must be None, 'declared', or an Extensions builder")
        if extension_policy is not None:
            if isinstance(extension_policy, str):
                if extension_policy != "off":
                    raise TypeError("extension_policy must be an ExtensionPolicy, 'off', or None")
            elif not isinstance(extension_policy, ExtensionPolicy):
                raise TypeError("extension_policy must be an ExtensionPolicy, 'off', or None")
        if relaxng_limits is not None and not isinstance(relaxng_limits, RelaxNGLimits):
            raise TypeError("relaxng_limits must be a RelaxNGLimits value or None")
        if engine_settings is not None and not isinstance(engine_settings, Mapping):
            raise TypeError("engine_settings must be a mapping or None")
        record = self._record
        if record.language == "dtd" and (
            extensions is not None
            or isinstance(extension_policy, ExtensionPolicy)
            or relaxng_limits is not None
        ):
            raise CatalogDefinitionError("dtd: extensions and RELAX NG limits are unsupported")
        if record.language not in ("xsd", "rng", "rnc", "dtd"):
            raise CatalogDefinitionError(
                f"schema {record.id} language {record.language!r} is not supported "
                "for direct compilation; supported languages are xsd, rng, rnc, and dtd"
            )
        settings: object = (
            record.engine_settings if engine_settings is None else dict(engine_settings)
        )
        xsd_version = _xsd_version(record, cast(Mapping[str, NativeValue], settings))

        declared_override = extensions == "declared" and extension_policy == "off"
        selection = None
        if extensions == "declared" and not declared_override:
            if record.extensions != "declared":
                raise CatalogDefinitionError(
                    f"schema {record.id} does not declare extensions; "
                    "a declared extension selection requires extensions = 'declared' in the record"
                )
            selection = self._catalog.extension_selection(
                record.id, extension_policy=extension_policy
            )
            extension_key: tuple[object, ...] | None = (
                "declared",
                _extension_policy_key(extension_policy),
                _selection_key(self._catalog, selection),
            )
        elif isinstance(extensions, Extensions):
            extension_key = None
        elif declared_override:
            extension_key = ("declared-off", _extension_policy_key(extension_policy))
        else:
            extension_key = ("grammar", _extension_policy_key(extension_policy))

        if allow_network:
            self.fetch()
        closure = self.closure
        if self._resource_policy is not None:
            effective = self._effective_host_policy(closure)
            store = self._resource_policy.store
            limits = store.limits
        else:
            effective, limits = self._effective_remote_policy(closure, require_acquisition=False)
            store = _compile_store(self._cache_root, limits)
        entry = cast(ResourceRecord, self._catalog._resolve_ref(record.resource))
        resolver_info = self._resolver_info(record, closure)
        resolver = record.resolver
        budgets = None
        if record.language == "dtd":
            defaults = DTDLimits()
            # Local asset capacity may widen the transport policy. Keep the
            # original host ceiling for the cumulative DTD expansion budget.
            host = (
                cast(RemoteResourcePolicy, self._resource_policy.policy)
                if self._resource_policy is not None
                else self._remote_policy or effective
            )
            assert defaults.max_entity_depth is not None and defaults.max_expanded_bytes is not None
            budgets = replace(
                defaults,
                max_entity_depth=min(defaults.max_entity_depth, effective.limits.depth),
                max_expanded_bytes=min(
                    defaults.max_expanded_bytes,
                    effective.limits.closure_bytes,
                    host.limits.closure_bytes,
                ),
            )
        cache_key: tuple[object, ...] | None = None
        if extension_key is not None and self._resource_policy is None:
            cache_key = (
                "schema-source-v2",
                str(record.id),
                record.provenance,
                record.language,
                _native_key(settings),
                _binding_key(record.binding),
                tuple(_resource_key(item) for item in closure),
                str(self._cache_root),
                allow_network,
                resolver.kind if resolver is not None else None,
                _resolver_key(resolver_info),
                extension_key,
                _relaxng_limits_key(relaxng_limits) if record.language != "xsd" else None,
                _remote_policy_key(effective, limits),
                budgets,
            )
            if not fresh:
                with _COMPILE_CACHE_LOCK:
                    cached = _COMPILE_CACHE.get(cache_key)
                if cached is not None:
                    return cached

        base_policy = _SchemaResourcePolicy(
            self._catalog,
            effective,
            store=store,
            closure=closure,
            schema_id=record.id,
        )
        policy = base_policy
        location_resolver = None
        if resolver_info is not None:
            location_resolver = self._build_location_resolver(resolver_info, base_policy)
            policy = _SchemaResourcePolicy(
                self._catalog,
                effective,
                store=store,
                closure=closure,
                schema_id=record.id,
                location_resolver=location_resolver,
            )

        builder: Extensions | None
        effective_policy: ExtensionPolicy | Literal["off"] | None
        if isinstance(extensions, Extensions):
            builder = extensions
            effective_policy = extension_policy
        elif extensions == "declared":
            if declared_override:
                builder = None
                effective_policy = "off"
            else:
                builder = self._catalog.extensions_for(record.id, extension_policy=extension_policy)
                effective_policy = None
        else:
            builder = None
            effective_policy = extension_policy

        if record.language == "xsd":
            mode = (
                record.binding.to_policy() if record.binding is not None else ParseModes.NAMESPACED
            )
            compiled: _CompiledSchema = Schema.compile(
                str(entry.id),
                mode=mode,
                xsd_version=cast(Literal["1.0", "1.1"], xsd_version or "1.1"),
                resource_policy=policy,
                extensions=builder,
                extension_policy=effective_policy,
            )
        elif budgets is not None:
            compiled = DTDSchema.compile(
                str(entry.id),
                resource_policy=policy,
                uri_resolver=location_resolver,
                limits=budgets,
            )
        else:
            compiled = RelaxNGSchema.compile(
                str(entry.id),
                syntax="xml" if record.language == "rng" else "compact",
                resource_policy=policy,
                extensions=builder,
                extension_policy=effective_policy,
                limits=relaxng_limits,
            )
        if cache_key is not None:
            with _COMPILE_CACHE_LOCK:
                _COMPILE_CACHE[cache_key] = compiled
        return compiled

    def _fetch_with_host_policy(
        self, closure: tuple[ResourceRecord, ...], *, refresh: bool
    ) -> tuple[ResolvedResource, ...]:
        host = self._resource_policy
        assert host is not None
        effective = self._effective_host_policy(closure)
        fetch_policy = CatalogResourcePolicy(
            host.catalog,
            effective,
            store=host.store,
            fetch_mode=host.fetch_mode,
            location_resolver=host.location_resolver,
        )
        from pyxsd.catalog.fetch import _resolve_record

        allow_network = host.fetch_mode is FetchMode.ON_DEMAND
        views = tuple(
            _resolve_record(
                fetch_policy,
                record,
                base=None,
                purpose="schema",
                refresh=refresh,
                allow_network=allow_network,
            )
            for record in closure
        )
        for view in views:
            view.read_bytes()
        return views

    def _local_capacity_policy(
        self,
        host: RemoteResourcePolicy | None,
        closure: tuple[ResourceRecord, ...],
    ) -> tuple[RemoteResourcePolicy, ResourceLimits]:
        local_size = max((record.byte_size or 0 for record in closure), default=0)
        source_bytes = max(ResourceLimits().source_bytes, local_size)
        limits = ResourceLimits(source_bytes=source_bytes)
        if host is None:
            return RemoteResourcePolicy(), limits
        if host.limits.response_bytes >= source_bytes and host.limits.closure_bytes >= source_bytes:
            return host, limits
        local_limits = replace(
            host.limits,
            response_bytes=max(host.limits.response_bytes, source_bytes),
            closure_bytes=max(host.limits.closure_bytes, source_bytes),
        )
        effective = copy.copy(host)
        RemoteResourcePolicy.__init__(
            effective,
            allowed_origins=sorted(_origin_text(origin) for origin in host.allowed_origins),
            allow_remote_hints=host.allow_remote_hints,
            allow_local_remote=host.allow_local_remote,
            allow_private_addresses=host.allow_private_addresses,
            limits=local_limits,
            transport=host._transport,
            resolver=host._resolver,
        )
        return effective, limits

    def _effective_host_policy(self, closure: tuple[ResourceRecord, ...]) -> RemoteResourcePolicy:
        host_catalog_policy = self._resource_policy
        assert host_catalog_policy is not None
        host = cast(RemoteResourcePolicy, host_catalog_policy.policy)
        if not any(record.url is not None for record in closure):
            effective, _ = self._local_capacity_policy(host, closure)
            return effective
        acquisition = self._record.acquisition
        declared = (
            {_origin_key(origin) for origin in acquisition.origins}
            if acquisition is not None and acquisition.origins
            else None
        )
        remote_records = [record for record in closure if record.url is not None]
        for record in remote_records:
            assert record.url is not None
            origin = _origin_key(record.url)
            if declared is not None and origin not in declared:
                raise CatalogDefinitionError(
                    f"resource {record.id} origin {_origin_text(origin)} is not allowed "
                    f"by schema {self._record.id} acquisition origins",
                    path=("acquisition", "origins"),
                )
        host_origins = host.allowed_origins
        custom_authorizer = (
            type(host)._chain_authorizer is not RemoteResourcePolicy._chain_authorizer
        )
        if not custom_authorizer and declared is not None:
            for record in remote_records:
                assert record.url is not None
                origin = _origin_key(record.url)
                if origin not in host_origins:
                    raise CatalogDefinitionError(
                        f"resource {record.id} origin {_origin_text(origin)} is narrowed away "
                        f"by the host resource_policy for schema {self._record.id}",
                        path=("acquisition", "origins"),
                    )
        if custom_authorizer:
            effective_origins = host_origins
        elif declared is not None:
            effective_origins = host_origins & declared
        else:
            effective_origins = host_origins
        allowed = sorted(_origin_text(origin) for origin in effective_origins)
        declared_max = acquisition.max_response_bytes if acquisition is not None else None
        limits = host.limits
        if declared_max is not None:
            limits = replace(limits, response_bytes=min(limits.response_bytes, declared_max))
        if (
            allowed == sorted(_origin_text(origin) for origin in host_origins)
            and limits == host.limits
        ):
            return host
        effective = copy.copy(host)
        RemoteResourcePolicy.__init__(
            effective,
            allowed_origins=allowed,
            allow_remote_hints=host.allow_remote_hints,
            allow_local_remote=host.allow_local_remote,
            allow_private_addresses=host.allow_private_addresses,
            limits=limits,
            transport=host._transport,
            resolver=host._resolver,
        )
        return effective

    def _resolver_info(
        self, record: SchemaRecord, closure: tuple[ResourceRecord, ...]
    ) -> tuple[ResourceRecord, str] | None:
        resolver = record.resolver
        if resolver is None:
            return None
        resolved = cast(
            ResourceRecord, self._catalog._resolve_ref(cast(CatalogRef, resolver.resource))
        )
        if str(resolved.id) not in {str(item.id) for item in closure}:
            raise CatalogDefinitionError(
                f"resolver resource {resolved.id} is not declared in schema {record.id} closure",
                path=("resolver", "resource"),
            )
        if resolved.url is not None:
            if resolver.base_uri is not None:
                raise CatalogDefinitionError(
                    "resolver base_uri applies only to a local-path resolver resource",
                    path=("resolver", "base_uri"),
                )
            return resolved, resolved.url
        base_uri = resolver.base_uri
        if base_uri is None:
            raise CatalogDefinitionError(
                f"local resolver resource {resolved.id} requires an absolute declared base_uri",
                path=("resolver", "base_uri"),
            )
        try:
            absolute = bool(urlsplit(base_uri).scheme)
        except ValueError:
            absolute = False
        if not absolute:
            raise CatalogDefinitionError(
                "resolver base_uri must be an absolute URI", path=("resolver", "base_uri")
            )
        return resolved, base_uri

    def _build_location_resolver(
        self,
        resolver_info: tuple[ResourceRecord, str],
        base_policy: _SchemaResourcePolicy,
    ) -> XmlCatalogResolver:
        resolver_record, base_uri = resolver_info
        root_data = base_policy.read(str(resolver_record.id), base=None, purpose="schema")
        root_catalog = XmlCatalog.parse(root_data.content, uri=base_uri)

        def load(uri: str) -> bytes:
            return _resolver_child_bytes(base_policy, uri)

        return XmlCatalogResolver(root_catalog, loader=load)

    def _effective_remote_policy(
        self,
        closure: tuple[ResourceRecord, ...],
        *,
        require_acquisition: bool,
    ) -> tuple[RemoteResourcePolicy, ResourceLimits]:
        remote_records = [record for record in closure if record.url is not None]
        if not remote_records:
            return self._local_capacity_policy(self._remote_policy, closure)
        acquisition = self._record.acquisition
        if require_acquisition:
            missing = []
            if acquisition is None:
                missing.append(("acquisition", "acquisition"))
            else:
                if not acquisition.origins:
                    missing.append(("acquisition.origins", "acquisition origins"))
                if acquisition.max_response_bytes is None:
                    missing.append(("acquisition.max_response_bytes", "max_response_bytes"))
            if missing:
                keys = tuple(key for key, _ in missing)
                labels = ", ".join(label for _, label in missing)
                message = (
                    f"schema {self._record.id} has a remote closure but no declared "
                    f"{labels}; declare acquisition origins and max_response_bytes "
                    "in the manifest"
                )
                raise ResourceUnavailable(
                    message,
                    remediation=Remediation(message, configuration_keys=keys),
                )
        declared = (
            {_origin_key(origin) for origin in acquisition.origins}
            if acquisition is not None and acquisition.origins
            else None
        )
        host = self._remote_policy
        host_origins = host.allowed_origins if host is not None else frozenset()
        for record in remote_records:
            assert record.url is not None
            origin = _origin_key(record.url)
            if declared is not None and origin not in declared:
                raise CatalogDefinitionError(
                    f"resource {record.id} origin {_origin_text(origin)} is not allowed "
                    f"by schema {self._record.id} acquisition origins",
                    path=("acquisition", "origins"),
                )
            if host is not None and origin not in host_origins:
                raise CatalogDefinitionError(
                    f"resource {record.id} origin {_origin_text(origin)} is narrowed away "
                    f"by the host remote_policy for schema {self._record.id}",
                    path=("acquisition", "origins"),
                )
        declared_max = acquisition.max_response_bytes if acquisition is not None else None
        if host is None:
            effective_allowed = (
                sorted(_origin_text(origin) for origin in declared) if declared is not None else []
            )
            default_limits = RemoteLimits()
            if declared_max is not None:
                limits = replace(
                    default_limits,
                    response_bytes=declared_max,
                    closure_bytes=max(default_limits.closure_bytes, declared_max),
                )
            else:
                limits = default_limits
            effective = RemoteResourcePolicy(
                allowed_origins=effective_allowed,
                limits=limits,
            )
            response_limit = declared_max
        else:
            if declared_max is not None:
                response_limit = min(host.limits.response_bytes, declared_max)
                limits = replace(host.limits, response_bytes=response_limit)
            else:
                response_limit = host.limits.response_bytes
                limits = host.limits
            intersection = (
                host.allowed_origins if declared is None else declared & host.allowed_origins
            )
            allowed = sorted(_origin_text(origin) for origin in intersection)
            effective = copy.copy(host)
            RemoteResourcePolicy.__init__(
                effective,
                allowed_origins=allowed,
                allow_remote_hints=host.allow_remote_hints,
                allow_local_remote=host.allow_local_remote,
                allow_private_addresses=host.allow_private_addresses,
                limits=limits,
                transport=host._transport,
                resolver=host._resolver,
            )
        default_source_limit = ResourceLimits().source_bytes
        local_size = max(
            (record.byte_size or 0 for record in closure if record.url is None),
            default=0,
        )
        source_bytes = max(
            default_source_limit,
            local_size,
            response_limit if response_limit is not None else 0,
        )
        return effective, ResourceLimits(source_bytes=source_bytes)


def _compile_store(cache_root: Path, limits: ResourceLimits) -> VerifiedResourceStore:
    """Return a verified store for offline compile without creating cache dirs."""
    cache = object.__new__(ResourceCache)
    object.__setattr__(cache, "root", cache_root)
    return VerifiedResourceStore(cache, limits)


def _resolver_child_bytes(policy: _SchemaResourcePolicy, uri: str) -> bytes:
    record = policy._resolver_records.get(uri)
    if record is None:
        raise KeyError(uri)
    base = record.url if record.url is not None else None
    return policy.read(str(record.id), base=base, purpose="schema").content


def _xsd_version(record: SchemaRecord, settings: Mapping[str, NativeValue]) -> str | None:
    if record.language != "xsd":
        if settings:
            name = next(iter(settings))
            raise CatalogDefinitionError(
                f"{record.language}: unsupported schema option {name!r}",
                path=("engine_settings", name),
            )
        return None
    version = "1.1"
    for name, value in settings.items():
        if name != "xsd_version" or type(value) is not str:
            raise CatalogDefinitionError(
                f"xsd: unsupported or mistyped schema option {name!r}",
                path=("engine_settings", name),
            )
        if value not in ("1.0", "1.1"):
            raise CatalogDefinitionError(
                "xsd_version must be '1.0' or '1.1'", path=("engine_settings", name)
            )
        version = value
    return version


def _resource_key(record: ResourceRecord) -> tuple[object, ...]:
    return (
        str(record.id),
        record.sha256,
        record.byte_size,
        record.url,
        record.path,
        record.archive_entry,
        record.entry_sha256,
        record.media_type,
        record.provenance,
    )


def _resolver_key(
    info: tuple[ResourceRecord, str] | None,
) -> tuple[object, ...] | None:
    if info is None:
        return None
    record, base_uri = info
    return (base_uri, _resource_key(record))


def _binding_key(binding: SchemaBinding | None) -> tuple[object, ...] | None:
    if binding is None:
        return None
    return (binding.preset, tuple(sorted(binding.overrides.items())))


def _native_key(value: object) -> str:
    return repr(value)


def _extension_policy_key(
    policy: ExtensionPolicy | Literal["off"] | None,
) -> tuple[object, ...]:
    if policy is None:
        return ("none",)
    if isinstance(policy, str):
        return ("off",)
    return (
        "policy",
        policy.operations,
        policy.extension_validation,
        policy.collections if isinstance(policy.collections, str) else tuple(policy.collections),
        policy.operation_ids,
        policy.rule_ids,
        policy.exclude,
        policy._required_operations,
        policy._required_rule_selections,
    )


def _selection_key(catalog: Catalog, selection: ResolvedExtensions) -> tuple[object, ...]:
    resolved = selection
    return (
        str(resolved.target),
        resolved.binding,
        _extension_policy_key(resolved.policy),
        tuple(
            (
                collection.key,
                collection.implementation_revision,
                collection.supplier,
                collection.entry_point,
                collection.inventory_sha256,
                collection.provenance,
                catalog._extension_grants[collection.key].entry_point_value,
                id(catalog._extension_grants[collection.key].factory),
            )
            for collection in resolved.collections
        ),
        tuple(
            (
                claim.collection.key,
                claim.selected,
                claim.authorized,
                claim.effective,
                claim.blocked,
                claim.reason,
            )
            for claim in resolved.claims
        ),
        tuple(str(owner) for owner in resolved.owners),
        resolved.action,
        resolved.overlay_sha256,
    )


def _relaxng_limits_key(
    limits: RelaxNGLimits | None,
) -> tuple[tuple[str, int | None], ...] | None:
    if limits is None:
        return None
    return tuple((item.name, getattr(limits, item.name)) for item in dataclass_fields(limits))


def _remote_policy_key(
    effective: RemoteResourcePolicy, limits: ResourceLimits
) -> tuple[object, ...]:
    remote = effective.limits
    return (
        tuple(sorted(effective.allowed_origins)),
        effective.allow_remote_hints,
        effective.allow_local_remote,
        effective.allow_private_addresses,
        remote.response_bytes,
        remote.closure_bytes,
        remote.resources,
        remote.depth,
        remote.redirects,
        remote.connect_timeout,
        remote.read_timeout,
        remote.request_seconds,
        remote.xml_depth,
        remote.xml_elements,
        limits.source_bytes,
        limits.member_bytes,
        limits.max_entries,
        limits.total_bytes,
        limits.expansion_ratio,
        limits.max_materialized_files,
        limits.fetch_timeout,
    )


def _new_schema_source(
    catalog: Catalog,
    record: SchemaRecord,
    *,
    cache_root: str | os.PathLike[str] | None,
    remote_policy: RemoteResourcePolicy | None,
    resource_policy: CatalogResourcePolicy | None,
) -> SchemaSource:
    if resource_policy is not None:
        if not isinstance(resource_policy, CatalogResourcePolicy):
            raise TypeError("resource_policy must be a CatalogResourcePolicy or None")
        if resource_policy.catalog is not catalog:
            raise ValueError("resource_policy must belong to the same catalog")
        if cache_root is not None or remote_policy is not None:
            raise ValueError("resource_policy cannot be combined with cache_root or remote_policy")
        if not isinstance(resource_policy.policy, RemoteResourcePolicy):
            raise TypeError("resource_policy.policy must be a RemoteResourcePolicy")
        root = resource_policy.store.cache.root
    else:
        if cache_root is None:
            root = resolve_cache_root(catalog.settings)
        else:
            candidate = os.fspath(cache_root) if isinstance(cache_root, os.PathLike) else cache_root
            if not isinstance(candidate, str):
                raise TypeError("cache_root must be a path string or None")
            root = resolve_cache_root(catalog.settings, candidate)
        if remote_policy is not None and not isinstance(remote_policy, RemoteResourcePolicy):
            raise TypeError("remote_policy must be a RemoteResourcePolicy or None")
    source = object.__new__(SchemaSource)
    object.__setattr__(source, "_catalog", catalog)
    object.__setattr__(source, "_record", record)
    object.__setattr__(source, "_cache_root", root)
    object.__setattr__(source, "_remote_policy", remote_policy)
    object.__setattr__(source, "_resource_policy", resource_policy)
    return source


def _origin_key(url: str) -> _Origin:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = cast(str, parsed.hostname).lower()
    port = parsed.port if parsed.port is not None else 443
    return scheme, host, port


def _origin_text(origin: _Origin) -> str:
    scheme, host, port = origin
    display = f"[{host}]" if ":" in host else host
    if port != 443:
        display = f"{display}:{port}"
    return f"{scheme}://{display}"


class _SchemaResourcePolicy(CatalogResourcePolicy):
    """Offline policy resolving relative local/package dependencies to closure records."""

    _package_records: dict[str, ResourceRecord]
    _local_records: dict[str, ResourceRecord]
    _resolver_records: dict[str, ResourceRecord]
    _closure_records: tuple[ResourceRecord, ...]
    _closure_ids: frozenset[str]
    _local_parse_policy: RemoteResourcePolicy
    _schema_id: object

    def __init__(
        self,
        catalog: Catalog,
        policy: RemoteResourcePolicy,
        *,
        store: VerifiedResourceStore,
        closure: tuple[ResourceRecord, ...],
        schema_id: object,
        location_resolver: _LocationResolver | None = None,
    ) -> None:
        super().__init__(
            catalog,
            policy,
            store=store,
            fetch_mode=FetchMode.OFFLINE,
            location_resolver=location_resolver,
        )
        package_records: dict[str, ResourceRecord] = {}
        local_records: dict[str, ResourceRecord] = {}
        resolver_records: dict[str, ResourceRecord] = {str(record.id): record for record in closure}
        for record in closure:
            if record.url is not None:
                resolver_records[record.url] = record
                continue
            assert record.path is not None and record.provenance is not None
            package = _package_path(record.path, record.provenance)
            if package is not None:
                source = _package_source(package, record.path)
                package_records[source] = record
                resolver_records[source] = record
                continue
            path = store.local_path(record, provenance=record.provenance)
            local_records[path] = record
            resolver_records[path] = record
            resolver_records[Path(path).as_uri()] = record
        object.__setattr__(self, "_package_records", package_records)
        object.__setattr__(self, "_local_records", local_records)
        object.__setattr__(self, "_resolver_records", resolver_records)
        object.__setattr__(self, "_closure_records", closure)
        object.__setattr__(self, "_closure_ids", frozenset(str(record.id) for record in closure))
        local_capacity = store.limits.source_bytes
        local_limits = replace(
            policy.limits,
            response_bytes=max(policy.limits.response_bytes, local_capacity),
            closure_bytes=max(policy.limits.closure_bytes, local_capacity),
        )
        object.__setattr__(
            self,
            "_local_parse_policy",
            RemoteResourcePolicy(limits=local_limits),
        )
        object.__setattr__(self, "_schema_id", schema_id)

    def _candidate(self, location: str) -> str | None:
        if location in self._resolver_records:
            return None
        return super()._candidate(location)

    def _pyxsd_dependency_base(self, containing_id: str) -> str | None:
        if containing_id.startswith("package:") or classify_resource(containing_id).kind == "local":
            return containing_id
        return super()._pyxsd_dependency_base(containing_id)

    def _declared_record(self, location: str) -> ResourceRecord | None:
        if location.startswith("file:"):
            location = str(Path(unquote(urlsplit(location).path)).resolve())
        local = self._local_records.get(location)
        if local is not None:
            return local
        matches = [record for record in self._closure_records if record.url == location]
        if matches:
            return min(matches, key=lambda record: str(record.id))
        candidate = super()._declared_record(location)
        if candidate is not None:
            raise CatalogDefinitionError(
                f"resource {candidate.id} at {location} is not declared in schema "
                f"{self._schema_id} closure"
            )
        return None

    def _source_record(self, source: str) -> ResourceRecord | None:
        record = super()._source_record(source)
        if record is not None and str(record.id) not in self._closure_ids:
            raise CatalogDefinitionError(
                f"resource {record.id} is not declared in schema {self._schema_id} closure"
            )
        return record

    def parse(self, data: ResourceData, context: NamespaceContext) -> Element:
        source_id = data.source_id
        if source_id.startswith("package:") or classify_resource(source_id).kind == "local":
            return self._local_parse_policy.parse(data, context)
        return super().parse(data, context)

    def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
        if base is not None:
            if base.startswith("package:") and classify_resource(source).kind == "local":
                return self._read_package(source, base, purpose)
            if (
                classify_resource(base).kind == "local"
                and classify_resource(source).kind == "local"
            ):
                return self._read_local(source, base, purpose)
        return super().read(source, base=base, purpose=purpose)

    def _read_package(self, source: str, base: str, purpose: ResourcePurpose) -> ResourceData:
        remainder = base[len("package:") :]
        anchor, separator, base_path = remainder.partition(":")
        if (
            not separator
            or not anchor
            or source.startswith("/")
            or "\\" in source
            or "\0" in source
        ):
            raise CatalogDefinitionError(
                f"relative schema reference {source!r} escapes package {anchor or '<unknown>'}"
            )
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(base_path), source))
        if joined == ".." or joined.startswith("../") or joined.startswith("/"):
            raise CatalogDefinitionError(
                f"relative schema reference {source!r} escapes package {anchor}"
            )
        canonical = f"package:{anchor}:{joined}"
        record = self._package_records.get(canonical)
        if record is None:
            raise CatalogDefinitionError(
                f"package resource {canonical} is not declared in schema {self._schema_id} closure"
            )
        return super().read(str(record.id), base=None, purpose=purpose)

    def _read_local(self, source: str, base: str, purpose: ResourcePurpose) -> ResourceData:
        location = resolve_reference(source, base=base, resolve_symlinks=True)
        record = self._local_records.get(location)
        if record is None:
            raise CatalogDefinitionError(
                f"local schema reference {source!r} is not declared in schema "
                f"{self._schema_id} closure"
            )
        return super().read(str(record.id), base=None, purpose=purpose)
