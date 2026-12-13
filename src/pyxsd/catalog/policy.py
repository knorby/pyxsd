"""Resource policy integration for the verified catalog store."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol, cast
from urllib.parse import urljoin
from xml.etree.ElementTree import Element

from pyxsd.catalog.errors import CatalogDefinitionError, ResourceUnavailable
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

    def _archive_member(
        self, location: str, *, purpose: ResourcePurpose, allow_network: bool
    ) -> ResourceData | None:
        """Return verified bytes for an archive member named by *location*.

        A member URL is the archive record's URL joined with the member
        path, matching the source identity reported for the selected
        member. Only archives already cached (or the archive whose
        selected member is *location*) are resolved, so an unrelated
        remote reference never triggers speculative retrieval.
        """
        from pyxsd.catalog.fetch import _resolve_record

        candidates: list[ResourceRecord] = []
        for item in self.catalog.records.values():
            if (
                isinstance(item, ResourceRecord)
                and item.url is not None
                and item.archive_entry is not None
            ):
                candidates.append(item)
        candidates.sort(key=lambda item: str(item.id))
        for record in candidates:
            assert record.url is not None and record.archive_entry is not None
            selected = urljoin(record.url, record.archive_entry) == location
            cached = self.store.contains(record)
            if not cached and not selected:
                continue
            entry_name = record.archive_entry
            if cached:
                # Index the verified cached archive without authorizing it:
                # authorization has compilation-closure side effects and
                # must run only for the archive that actually matches.
                indexed = self.store.cached(
                    record,
                    provenance=record.provenance,
                    authorize=lambda _record, _origins: None,
                )
                if indexed is None:
                    continue
                indexed_archive = cast(ResolvedArchive, indexed.archive)
                entry_name = next(
                    (
                        name
                        for name in indexed_archive.entry_names
                        if urljoin(record.url, name) == location
                    ),
                    None,
                )
                if entry_name is None:
                    continue
            try:
                view = _resolve_record(
                    self,
                    record,
                    base=location,
                    purpose=purpose,
                    refresh=False,
                    allow_network=allow_network,
                )
            except ResourceUnavailable:
                continue
            archive = cast(ResolvedArchive, view.archive)
            return ResourceData(location, archive.read_member(entry_name).read_bytes())
        return None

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

    def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
        """Read a catalog ID, declared URL, or reference handled by the underlying policy.

        A verified remote record reports its final URL as its source identity.
        An archive member reports its archive-relative member URL, and a
        remote reference naming another member of a verified archive
        returns that member's verified bytes.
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
        if source.startswith("catalog:"):
            resolved = self.catalog.resolve(source)
            if not isinstance(resolved, ResourceRecord):
                raise CatalogDefinitionError(
                    f"policy reads require a resource record; {resolved.id} is a {resolved.id.kind.value}"
                )
            record: ResourceRecord | None = resolved
        else:
            record = min(
                (
                    record
                    for record in self.catalog.records.values()
                    if isinstance(record, ResourceRecord) and record.url == source
                ),
                key=lambda record: str(record.id),
                default=None,
            )
        allow_network = self.fetch_mode is FetchMode.ON_DEMAND
        if record is not None:
            from pyxsd.catalog.fetch import _resolve_record

            view = _resolve_record(
                self, record, base=base, purpose=purpose, refresh=False, allow_network=allow_network
            )
            if record.url is not None:
                if view.archive is not None and record.archive_entry is not None:
                    # Name the selected member by its archive-relative URL so
                    # relative includes resolve to sibling member URLs that
                    # _archive_member can verify against the same archive.
                    source_id = urljoin(record.url, record.archive_entry)
                else:
                    source_id = view.final_url
                    assert source_id is not None
            else:
                source_id = view.source
            return ResourceData(source_id, view.read_bytes())

        location = source
        if base is not None and classify_resource(base).kind == "remote":
            location = resolve_reference(source, base=base, resolve_symlinks=False)
        if classify_resource(location).kind != "remote":
            return self.policy.read(source, base=base, purpose=purpose)
        member = self._archive_member(location, purpose=purpose, allow_network=allow_network)
        if member is not None:
            return member
        candidate = self._candidate(location)
        if not allow_network:
            summary = f"{location} is not a catalog resource; declare it in a manifest and run Catalog.fetch"
            raise ResourceUnavailable(summary, remediation=Remediation(summary))
        return self.policy.read(
            source if candidate is None else candidate, base=base, purpose=purpose
        )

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
