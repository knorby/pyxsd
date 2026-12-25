"""Immutable declarative schema sources over verified catalog resources."""

from __future__ import annotations

import copy
import os
import posixpath
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element

from pyxsd.binding import ParseModes
from pyxsd.catalog.cache import ResourceCache, ResourceLimits, resolve_cache_root
from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    ResourceUnavailable,
)
from pyxsd.catalog.ids import CatalogRef
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import (
    ResourceRecord,
    SchemaAcquisition,
    SchemaBinding,
    SchemaRecord,
    SchemaResolver,
)
from pyxsd.catalog.registry import Catalog
from pyxsd.catalog.resources import (
    ResolvedResource,
    VerifiedResourceStore,
    _package_path,
    _package_source,
)
from pyxsd.catalog.settings import FetchMode
from pyxsd.extension_policy import ExtensionPolicy
from pyxsd.extensions import Extensions
from pyxsd.namespaces import NamespaceContext
from pyxsd.pipeline.errors import Remediation
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePurpose
from pyxsd.resource_refs import classify_resource, resolve_reference
from pyxsd.schema import Schema

__all__ = ["SchemaSource"]

_Origin = tuple[str, str, int]


@dataclass(frozen=True, slots=True, init=False)
class SchemaSource:
    """Immutable declarative schema source obtained from a loaded catalog.

    Construction and attribute inspection perform no I/O, fetch, supplier
    import, or schema compilation. :meth:`fetch` explicitly acquires the
    declared closure from verified local, package, or cached remote bytes;
    :meth:`compile` compiles XSD offline under the declared binding and never
    degrades to the network.
    """

    _catalog: Catalog
    _record: SchemaRecord
    _cache_root: Path
    _remote_policy: RemoteResourcePolicy | None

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
        return tuple(
            cast(ResourceRecord, self._catalog.resolve(reference))
            for reference in cast(tuple[CatalogRef, ...], self._record.closure)
        )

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
    ) -> Schema | RelaxNGSchema:
        """Compile this schema offline from its verified declared closure.

        ``allow_network=True`` is the explicit convenience that fetches the
        closure first and then compiles offline; the default never attempts
        network access. ``fresh=True`` bypasses process caching (caching is
        added by the later schema-cache work). ``extensions`` accepts ``None``
        for grammar-only compilation, a caller-supplied ``Extensions`` builder,
        or ``"declared"`` for the catalog's declared default selection;
        ``extension_policy="off"`` selects grammar-only policy.

        Task 8 supports direct XSD compilation only; RELAX NG languages,
        declarative OASIS resolvers, and ``"declared"`` extension selection are
        rejected clearly until their owning work implements them.

        :raises TypeError: A flag, extension builder, or policy has an invalid
            type.
        :raises CatalogDefinitionError: The language, resolver, extension
            selection, binding, or a relative dependency is unsupported or
            undeclared.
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
        record = self._record
        if record.language != "xsd":
            raise CatalogDefinitionError(
                f"schema {record.id} language {record.language!r} is not supported "
                "for direct compilation; supported language is xsd"
            )
        if record.resolver is not None:
            raise CatalogDefinitionError(
                f"schema {record.id} declarative resolver {record.resolver.kind!r} "
                "is not supported for direct compilation"
            )
        if extensions == "declared":
            raise CatalogDefinitionError(
                f"schema {record.id} declared extension selection is not supported "
                "for direct compilation"
            )
        if allow_network:
            self.fetch()
        closure = self.closure
        effective, limits = self._effective_remote_policy(closure, require_acquisition=False)
        store = VerifiedResourceStore(ResourceCache(self._cache_root), limits)
        entry = cast(ResourceRecord, self._catalog.resolve(record.resource))
        policy = _SchemaResourcePolicy(
            self._catalog,
            effective,
            store=store,
            closure=closure,
            schema_id=record.id,
        )
        mode = record.binding.to_policy() if record.binding is not None else ParseModes.NAMESPACED
        return Schema.compile(
            str(entry.id),
            mode=mode,
            resource_policy=policy,
            extensions=extensions if isinstance(extensions, Extensions) else None,
            extension_policy=extension_policy,
        )

    def _effective_remote_policy(
        self,
        closure: tuple[ResourceRecord, ...],
        *,
        require_acquisition: bool,
    ) -> tuple[RemoteResourcePolicy, ResourceLimits]:
        remote_records = [record for record in closure if record.url is not None]
        if not remote_records:
            return RemoteResourcePolicy(), ResourceLimits()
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


def _new_schema_source(
    catalog: Catalog,
    record: SchemaRecord,
    *,
    cache_root: str | os.PathLike[str] | None,
    remote_policy: RemoteResourcePolicy | None,
) -> SchemaSource:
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
    ) -> None:
        super().__init__(
            catalog,
            policy,
            store=store,
            fetch_mode=FetchMode.OFFLINE,
        )
        package_records: dict[str, ResourceRecord] = {}
        local_records: dict[str, ResourceRecord] = {}
        for record in closure:
            if record.path is None or record.provenance is None:
                continue
            package = _package_path(record.path, record.provenance)
            if package is not None:
                package_records[_package_source(package, record.path)] = record
                continue
            local_records[store.local_path(record, provenance=record.provenance)] = record
        object.__setattr__(self, "_package_records", package_records)
        object.__setattr__(self, "_local_records", local_records)
        object.__setattr__(self, "_closure_records", closure)
        object.__setattr__(self, "_closure_ids", frozenset(str(record.id) for record in closure))
        local_capacity = ResourceLimits().source_bytes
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

    def _declared_record(self, location: str) -> ResourceRecord | None:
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
