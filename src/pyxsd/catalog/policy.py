"""Resource policy integration for the verified catalog store."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol, cast
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree.ElementTree import Element

from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    CatalogIdentityError,
    ResourceUnavailable,
)
from pyxsd.catalog.ids import CatalogId
from pyxsd.catalog.records import ResourceRecord
from pyxsd.catalog.registry import Catalog
from pyxsd.catalog.resources import ResolvedArchive, VerifiedResourceStore
from pyxsd.catalog.settings import FetchMode
from pyxsd.namespaces import NamespaceContext
from pyxsd.pipeline.errors import Remediation
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    ResourcePurpose,
    policy_compilation,
    validate_purpose,
)
from pyxsd.resource_refs import classify_resource, resolve_reference
from pyxsd.validation import ValidationReport

__all__ = ["CatalogResourcePolicy"]


class _LocationResolver(Protocol):
    def resolve_uri(self, uri: str) -> str | None: ...

    def resolve_system(self, system: str) -> str | None: ...


@dataclass(frozen=True, slots=True, init=False)
class CatalogResourcePolicy:
    """Read verified catalog resources under a configured resource policy.

    A cache hit re-authorizes its recorded URL evidence. Misses stay offline
    unless *fetch_mode* enables on-demand retrieval; by default this setting
    comes from the catalog. A location resolver may propose an alternate
    location for a remote reference.

    :raises TypeError: An argument does not provide the required type or methods.
    """

    catalog: Catalog
    policy: ResourcePolicy
    store: VerifiedResourceStore
    fetch_mode: FetchMode
    location_resolver: _LocationResolver | None

    def __init__(
        self,
        catalog: Catalog,
        policy: ResourcePolicy,
        *,
        store: VerifiedResourceStore,
        fetch_mode: FetchMode | None = None,
        location_resolver: _LocationResolver | None = None,
    ) -> None:
        if type(catalog) is not Catalog:
            raise TypeError("catalog must be a Catalog")
        if not callable(getattr(policy, "read", None)) or not callable(
            getattr(policy, "parse", None)
        ):
            raise TypeError("policy must provide callable read() and parse() methods")
        if type(store) is not VerifiedResourceStore:
            raise TypeError("store must be a VerifiedResourceStore")
        if fetch_mode is None:
            fetch_mode = catalog.settings.fetch_mode
        if not isinstance(fetch_mode, FetchMode):
            raise TypeError("fetch_mode must be a FetchMode or None")
        if location_resolver is not None and (
            not callable(getattr(location_resolver, "resolve_uri", None))
            or not callable(getattr(location_resolver, "resolve_system", None))
        ):
            raise TypeError(
                "location_resolver must provide callable resolve_uri() and resolve_system()"
            )
        object.__setattr__(self, "catalog", catalog)
        object.__setattr__(self, "policy", policy)
        object.__setattr__(self, "store", store)
        object.__setattr__(self, "fetch_mode", fetch_mode)
        object.__setattr__(self, "location_resolver", location_resolver)

    @contextmanager
    def _pyxsd_compilation_scope(self, *, root_read: bool) -> Iterator[None]:
        with policy_compilation(self.policy, root_read=root_read):
            yield

    def _archive_binding(self, base: str | None) -> ResourceRecord | None:
        """Return the archive record an including member's identity names.

        A member source identity is its archive-relative URL plus the
        archive record's canonical ID as fragment. Only that identity
        binds a relative sibling lookup to its archive; a bare candidate
        URL (which two archives can collide on) binds nothing.
        """
        if base is None:
            return None
        fragment = unquote(urlsplit(base).fragment)
        if not fragment.startswith("catalog:"):
            return None
        try:
            identity = CatalogId.parse(fragment)
        except CatalogIdentityError:
            return None
        record = self.catalog.records.get(identity)
        if (
            not isinstance(record, ResourceRecord)
            or record.url is None
            or record.archive_entry is None
        ):
            return None
        return record

    def _archive_member(
        self, location: str, *, base: str | None, purpose: ResourcePurpose, allow_network: bool
    ) -> ResourceData | None:
        """Return verified bytes for a sibling member in the bound archive.

        Resolution is bound exclusively to the archive named by the
        including member's identity (*base*): no other cached archive is
        opened, indexed, or authorized for this lookup. Authorization and
        accounting run through the bound record with the including member
        as base, preserving the real parent/member relationship.
        """
        from pyxsd.catalog.fetch import _resolve_record

        record = self._archive_binding(base)
        if record is None:
            return None
        assert record.url is not None and record.archive_entry is not None
        prefix = urljoin(record.url, ".")
        if not location.startswith(prefix):
            return None
        entry_name = location[len(prefix) :]
        try:
            view = _resolve_record(
                self,
                record,
                base=base,
                purpose=purpose,
                refresh=False,
                allow_network=allow_network,
            )
        except ResourceUnavailable:
            return None
        archive = cast(ResolvedArchive, view.archive)
        if entry_name not in archive.entries:
            return None
        return ResourceData(f"{location}#{record.id}", archive.read_member(entry_name).read_bytes())

    def _pyxsd_dependency_base(self, containing_id: str) -> str | None:
        """Return the archive-binding base for a dependency of *containing_id*.

        Private capability hook for RELAX NG's ``ResourceLoader``: only an
        archive member identity (a source ID fragment naming an archive
        resource record in this catalog with a URL and archive entry)
        supplies a base. Sibling and ``xml:base`` reads inside that archive's
        URL space stay bound to the same verified archive, while ``base=None``
        unbound URLs and non-archive resources keep the unbound read path.
        """
        if self._archive_binding(containing_id) is None:
            return None
        return containing_id

    def _candidate(self, location: str) -> str | None:
        resolver = self.location_resolver
        if resolver is None:
            return None
        candidate = resolver.resolve_uri(location)
        if candidate is None:
            candidate = resolver.resolve_system(location)
        if candidate is not None and not isinstance(candidate, str):
            raise TypeError("location_resolver must return a string or None")
        return candidate

    def _declared_record(self, location: str) -> ResourceRecord | None:
        return min(
            (
                record
                for record in self.catalog.records.values()
                if isinstance(record, ResourceRecord) and record.url == location
            ),
            key=lambda record: str(record.id),
            default=None,
        )

    def _source_record(self, source: str) -> ResourceRecord | None:
        if source.startswith("catalog:"):
            resolved = self.catalog.resolve(source)
            if not isinstance(resolved, ResourceRecord):
                raise CatalogDefinitionError(
                    f"policy reads require a resource record; {resolved.id} is a {resolved.id.kind.value}"
                )
            return resolved
        return self._declared_record(source)

    def _read_record(
        self,
        record: ResourceRecord,
        *,
        base: str | None,
        purpose: ResourcePurpose,
        allow_network: bool,
    ) -> ResourceData:
        from pyxsd.catalog.fetch import _resolve_record

        view = _resolve_record(
            self, record, base=base, purpose=purpose, refresh=False, allow_network=allow_network
        )
        if record.url is not None:
            if view.archive is not None and record.archive_entry is not None:
                # Name the selected member by its archive-relative URL
                # plus the archive record identity as fragment, so a
                # relative include resolves against this member and
                # _archive_member binds the lookup to this archive.
                source_id = f"{urljoin(record.url, record.archive_entry)}#{record.id}"
            else:
                final_url = view.final_url
                assert final_url is not None
                source_id = final_url
        else:
            source_id = view.source
        return ResourceData(source_id, view.read_bytes())

    @staticmethod
    def _resolve_candidate(candidate: str, location: str) -> str:
        if candidate.startswith("catalog:"):
            return candidate
        return resolve_reference(candidate, base=location, resolve_symlinks=False)

    def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
        """Read a catalog ID, declared URL, or reference handled by the underlying policy.

        A verified remote record reports its final URL as its source identity.
        A relative reference resolved against a remote base reads a declared
        resource whose URL matches the resolved location. An archive member
        reports its archive-relative member URL plus the archive record's ID as
        fragment; a reference resolved against that identity returns the named
        sibling member's verified bytes from the same archive, and nothing else
        is opened for the lookup. A location resolver candidate naming a
        catalog resource or declared URL is read through this policy, with a
        relative candidate resolved against the current location.
        Authorization and delegated read errors propagate.

        :raises ValueError: The purpose is unknown.
        :raises TypeError: A remote record lacks a compatible authorization policy,
            or a location resolver returned a value other than text or ``None``.
        :raises KeyError: The catalog reference is unknown.
        :raises CatalogIdentityError: The catalog reference is malformed.
        :raises CatalogDefinitionError: The reference does not name a resource.
        :raises ResourceUnavailable: A remote resource is not available offline.
        :raises ResourceVerificationError: The source fails a pin or resource limit.
        """
        validate_purpose(purpose)
        allow_network = self.fetch_mode is FetchMode.ON_DEMAND
        record = self._source_record(source)
        if record is not None:
            return self._read_record(
                record, base=base, purpose=purpose, allow_network=allow_network
            )

        location = source
        if base is not None and classify_resource(base).kind == "remote":
            location = resolve_reference(source, base=base, resolve_symlinks=False)
        if classify_resource(location).kind != "remote":
            return self.policy.read(source, base=base, purpose=purpose)
        member = self._archive_member(
            location, base=base, purpose=purpose, allow_network=allow_network
        )
        if member is not None:
            return member
        record = self._declared_record(location)
        if record is not None:
            return self._read_record(
                record, base=base, purpose=purpose, allow_network=allow_network
            )
        candidate = self._candidate(location)
        if candidate is not None:
            candidate_location = self._resolve_candidate(candidate, location)
            if candidate_location.startswith("catalog:"):
                record = self._source_record(candidate_location)
            else:
                record = self._declared_record(candidate_location)
            if record is not None:
                return self._read_record(
                    record, base=base, purpose=purpose, allow_network=allow_network
                )
            if allow_network:
                return self.policy.read(candidate_location, base=base, purpose=purpose)
        if not allow_network:
            summary = f"{location} is not a catalog resource; declare it in a manifest and run Catalog.fetch"
            raise ResourceUnavailable(summary, remediation=Remediation(summary))
        return self.policy.read(source, base=base, purpose=purpose)

    def parse(self, data: ResourceData, context: NamespaceContext) -> Element:
        """Delegate XML parsing and namespace evidence to the underlying policy."""
        return self.policy.parse(data, context)

    def new_report(self) -> ValidationReport:
        """Return a validation report from the wrapped policy's optional factory.

        A policy that defines ``new_report()`` contributes its configured
        diagnostic retention budget; otherwise an unbounded report is returned.
        """
        factory = getattr(self.policy, "new_report", None)
        return ValidationReport() if factory is None else factory()
