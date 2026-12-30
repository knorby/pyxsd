"""Deterministic catalog index over explicit and installed sources."""

from __future__ import annotations

import importlib.metadata
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from operator import attrgetter
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NamedTuple, cast

from pyxsd.catalog.errors import (
    CatalogConflict,
    CatalogDefinitionError,
    CatalogIdentityError,
)
from pyxsd.catalog.extensions import (
    ExtensionIndex,
    build_extension_index,
    methods_for_target,
)
from pyxsd.catalog.ids import CatalogId, CatalogRef
from pyxsd.catalog.manifest import (
    Manifest,
    ManifestReader,
    _new_manifest,
    _pointer,
    _read_manifest_stream,
    _supported_names,
)
from pyxsd.catalog.records import (
    _REFERENCE_FIELDS,
    CatalogRecord,
    FormatRecord,
    ManifestProvenance,
    ResourceRecord,
    SchemaRecord,
    _Record,
    _reference_label,
)
from pyxsd.catalog.settings import CatalogSettings, ExtensionGrant, FetchMode, _extension_grants
from pyxsd.catalog.sources import (
    CatalogSource,
    EntryPointSourceLoader,
    ManifestOffer,
    ManifestStream,
)
from pyxsd.extension_policy import ExtensionPolicy, _PolicyInput
from pyxsd.operations import ExtensionInventory
from pyxsd.schemaless.toml_values import TomlLimits

if TYPE_CHECKING:
    import os

    import pyxsd
    from pyxsd.catalog.extension_resolution import ResolvedExtensions, _ExtensionRef
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.resources import ResolvedResource, VerifiedResourceStore
    from pyxsd.catalog.schema_source import SchemaSource
    from pyxsd.remote import RemoteResourcePolicy
    from pyxsd.resource_policy import ResourcePolicy

__all__ = ["Catalog"]


class _Loaded(NamedTuple):
    installed_id: str | None
    source: CatalogSource
    manifests: tuple[Manifest, ...]


class _Definition(NamedTuple):
    entry: int
    record: CatalogRecord
    provenance: ManifestProvenance


class _Declaration(NamedTuple):
    key: str
    target: str
    provenance: ManifestProvenance


@dataclass(frozen=True, slots=True)
class _LockEvidence:
    """Manifests and alias declarers that contribute to this catalog."""

    manifests: tuple[ManifestProvenance, ...]
    aliases: Mapping[str, tuple[ManifestProvenance, ...]]


@dataclass(frozen=True, slots=True)
class _IndexResult:
    records: Mapping[CatalogId, CatalogRecord]
    aliases: Mapping[str, str]
    overrides: Mapping[str, str]
    sources: tuple[str, ...]
    evidence: _LockEvidence
    extension_index: ExtensionIndex


@dataclass(frozen=True, slots=True, init=False)
class Catalog:
    """An immutable, eagerly built index of catalog records and aliases.

    Obtain a catalog through :meth:`Catalog.load` or :meth:`Catalog.discover`;
    direct construction raises :exc:`TypeError`. Building it collects every
    manifest's records, lets exact named overrides select their definitions,
    merges manifest aliases with :attr:`CatalogSettings.aliases` taking
    precedence, and finally checks every typed record reference and every
    manifest alias target against the finished index. Canonical records are
    indexed before named overrides and manifest aliases, so source enumeration
    order never selects a winner.

    ``records`` maps canonical IDs to records, ``aliases`` maps absolute
    unversioned references to absolute versioned targets, and ``overrides``
    maps each overridden canonical ID to the ``source_id`` of the winning
    manifest. ``sources`` lists every source identity that supplied a
    manifest once, explicit sources in the order given and installed sources
    in sorted order. ``configured_aliases`` lists the sorted
    :attr:`CatalogSettings.aliases` keys this catalog holds, and ``settings``
    is the settings value the catalog was built with. ``extension_index``
    holds data-only ``pyxsd.bindings.v1`` collections, target defaults, and
    owner selections indexed against the finished records, exposed for
    read-only method inspection by :meth:`methods_for`.
    """

    records: Mapping[CatalogId, CatalogRecord]
    aliases: Mapping[str, str]
    overrides: Mapping[str, str]
    sources: tuple[str, ...]
    configured_aliases: tuple[str, ...]
    settings: CatalogSettings
    extension_index: ExtensionIndex
    _lock_evidence: _LockEvidence = field(repr=False, compare=False)
    _extension_grants: Mapping[str, ExtensionGrant] = field(repr=False, compare=False)
    _installed_manifests: frozenset[ManifestProvenance] = field(repr=False, compare=False)
    _manifest_sources: Mapping[ManifestProvenance, int] = field(repr=False, compare=False)

    def __init__(self) -> None:
        raise TypeError("obtain a Catalog through Catalog.load() or Catalog.discover()")

    @classmethod
    def load(
        cls,
        sources: Iterable[CatalogSource],
        *,
        settings: CatalogSettings | None = None,
        supported_extensions: Collection[str] | None = None,
        limits: TomlLimits | None = None,
        extension_grants: Iterable[ExtensionGrant] = (),
    ) -> Catalog:
        """Build an index from explicit *sources* only.

        Entry points are never enumerated; use :meth:`discover` for installed
        sources. ``settings`` defaults to :class:`CatalogSettings`; ``limits`` is passed
        to every manifest read. ``supported_extensions=None``
        (the default) recognizes ``pyxsd.bindings.v1`` and indexes its
        collections, defaults and selections. Pass an explicit collection to
        replace the supported names. All arguments are validated before any
        source is read, and every source is read exactly once.
        ``extension_grants`` contains host-owned approvals and is copied
        without probing or activating any binding supplier.

        :raises TypeError: ``sources`` is one source or is not iterable, a
            member is not a :class:`CatalogSource`, ``settings`` is not a
            :class:`CatalogSettings` or ``None``, ``limits`` is not a
            :class:`TomlLimits` or ``None``, or ``supported_extensions`` is a
            text buffer or contains non-strings.
        :raises CatalogConflict: Two sources define or override one ID without
            a unique named override, or an installed source declares an
            override.
        :raises CatalogDefinitionError: A manifest violates the contract, a
            typed record reference names no record or alias, or an alias
            target names no finished record.
        :raises CatalogCompatibilityError: A manifest requires an unsupported
            extension or version.
        :raises CatalogIdentityError: A reference or alias has invalid syntax.
        :raises TomlParseError: A manifest is not valid native TOML.
        :raises TomlLimitError: A manifest exceeds a parsing budget.
        :raises OSError: A source's own I/O fails.
        """
        settings = _checked_settings(settings)
        supported = _supported_names(supported_extensions)
        limits = _checked_limits(limits)
        members = _source_tuple(sources)
        grants = _extension_grants(extension_grants)
        loaded = [_read(member, member.manifests(), supported, limits) for member in members]
        return _build(loaded, settings, grants)

    @classmethod
    def discover(
        cls,
        sources: Iterable[CatalogSource] = (),
        *,
        installed: bool = True,
        entry_points: Callable[[], Iterable[importlib.metadata.EntryPoint]] | None = None,
        settings: CatalogSettings | None = None,
        supported_extensions: Collection[str] | None = None,
        limits: TomlLimits | None = None,
        extension_grants: Iterable[ExtensionGrant] = (),
    ) -> Catalog:
        """Build an index from explicit *sources* and installed sources.

        All arguments are validated before any source is read or any entry
        point is enumerated. Explicit sources are read and parsed first; only
        then, when ``installed`` is true, sources from
        :class:`EntryPointSourceLoader` are read and appended in sorted order.
        ``entry_points`` injects the loader's zero-argument enumerator. With
        ``installed=False`` no enumerator is called. ``settings``, ``limits``
        and ``extension_grants`` follow :meth:`load`.
        ``supported_extensions=None`` (the default) supports
        ``pyxsd.bindings.v1`` and indexes its extension data; pass an explicit
        collection (such as ``()``) to set the supported names yourself.

        :raises TypeError: An argument has the same wrong type as in
            :meth:`load`, ``installed`` is not an exact :class:`bool`, or
            ``entry_points`` is not callable.
        :raises CatalogDefinitionError: An entry-point contract is violated,
            or a manifest violates the contract.
        :raises CatalogConflict: Records, overrides, or aliases conflict, or
            an installed entry point supplies the same manifest path twice.
        """
        settings = _checked_settings(settings)
        supported = _supported_names(supported_extensions)
        limits = _checked_limits(limits)
        if type(installed) is not bool:
            raise TypeError("installed must be a bool")
        if entry_points is not None and not callable(entry_points):
            raise TypeError("entry_points must be a zero-argument callable")
        members = _source_tuple(sources)
        grants = _extension_grants(extension_grants)
        loaded = [_read(member, member.manifests(), supported, limits) for member in members]
        if installed:
            for member in EntryPointSourceLoader(entry_points).sources():
                loaded.append(
                    _read(
                        member,
                        member.manifests(),
                        supported,
                        limits,
                        installed_id=member._installed_id,
                    )
                )
        return _build(loaded, settings, grants)

    def get(self, ref: str | CatalogRef | CatalogId) -> CatalogRecord:
        """Return the record named by a versioned canonical reference.

        ``ref`` may be a canonical string, a :class:`CatalogId`, or a
        versioned :class:`CatalogRef`. Relative text raises
        :exc:`CatalogIdentityError` because there is no implicit namespace,
        and an unversioned :class:`CatalogRef` raises the error
        :meth:`CatalogRef.to_id` raises.

        :raises KeyError: The canonical ID names no record.
        :raises TypeError: ``ref`` is not a string, ``CatalogRef``, or
            ``CatalogId``.
        """
        identity = _identity(ref)
        try:
            return self.records[identity]
        except KeyError:
            raise KeyError(str(identity)) from None

    def resolve(self, ref: str | CatalogRef | CatalogId) -> CatalogRecord:
        """Return the record named by a reference, following an alias once.

        The accepted forms are those of :meth:`get` plus an absolute
        unversioned reference, as text, as a :class:`CatalogRef`, or as an
        alias key declared by a manifest or by :attr:`CatalogSettings.aliases`.
        A manifest alias always has a target record; a configured alias whose
        target names no record raises :exc:`CatalogDefinitionError` here,
        naming the alias, its target, and :attr:`CatalogSettings.aliases`.

        :raises KeyError: The canonical ID or alias names no record.
        :raises CatalogIdentityError: The reference is relative or malformed.
        :raises CatalogDefinitionError: A configured alias target is absent.
        :raises TypeError: ``ref`` is not a string, ``CatalogRef``, or
            ``CatalogId``.
        """
        reference = _reference(ref)
        if isinstance(reference, CatalogId):
            return self.get(reference)
        try:
            target = self.aliases[reference]
        except KeyError:
            raise KeyError(reference) from None
        try:
            return self.records[CatalogId.parse(target)]
        except KeyError:
            raise CatalogDefinitionError(
                f"alias {reference} target {target} from CatalogSettings.aliases names no record"
            ) from None

    def _resolve_ref(self, reference: CatalogRef) -> CatalogRecord:
        """Resolve a declared record reference, including relative aliases."""
        if not isinstance(reference, CatalogRef):
            raise TypeError("reference must be a CatalogRef")
        if reference.revision is None and reference.relative:
            key = f"catalog:{reference.namespace}/{reference.kind.value}/{reference.name}"
            return self.resolve(key)
        return self.resolve(reference)

    def fetch(
        self,
        refs: Iterable[str | CatalogRef | CatalogId],
        store: VerifiedResourceStore,
        policy: CatalogResourcePolicy | ResourcePolicy,
        refresh: bool = False,
    ) -> tuple[ResolvedResource, ...]:
        """Explicitly fetch catalog resources in reference order using *store*.

        Cached remote resources are re-authorized. A miss or *refresh* may use
        the supplied policy's transport. Verified resources fetched before a
        failure stay in the store.

        :raises TypeError: An argument or the authorization policy is invalid.
        :raises ValueError: A catalog policy belongs to another catalog or store.
        :raises KeyError: A reference does not exist.
        :raises CatalogIdentityError: A reference is malformed.
        :raises CatalogDefinitionError: A reference is not a resource.
        :raises ResourceVerificationError: The resource violates a pin or limit.
        """
        from pyxsd.catalog.fetch import ResourceFetcher
        from pyxsd.catalog.policy import CatalogResourcePolicy
        from pyxsd.catalog.resources import VerifiedResourceStore

        if type(store) is not VerifiedResourceStore:
            raise TypeError("store must be a VerifiedResourceStore")
        if isinstance(policy, CatalogResourcePolicy):
            if policy.catalog is not self:
                raise ValueError("policy belongs to another catalog")
            if policy.store is not store:
                raise ValueError("policy uses a different store")
        else:
            policy = CatalogResourcePolicy(
                self, policy, store=store, fetch_mode=FetchMode.ON_DEMAND
            )
        return ResourceFetcher(policy).fetch(refs, refresh=refresh)

    def schema_source(
        self,
        ref: str | CatalogRef | CatalogId,
        *,
        cache_root: str | os.PathLike[str] | None = None,
        remote_policy: RemoteResourcePolicy | None = None,
        resource_policy: CatalogResourcePolicy | None = None,
    ) -> SchemaSource:
        """Return an immutable declarative schema source for a schema record.

        ``ref`` follows :meth:`resolve` and must name a
        :class:`~pyxsd.catalog.SchemaRecord`. Reading the source's declarative
        fields performs no I/O, fetch, supplier import, or compilation beyond
        resolving the caller's explicit cache root. ``cache_root`` selects the
        verified resource store root and ``remote_policy`` may narrow declared
        acquisition origins and response limits for an explicit fetch or
        offline compile. ``resource_policy`` supplies an already-authorized
        catalog resource policy and verified store for a host surface; it
        cannot be combined with ``cache_root`` or ``remote_policy``, and its
        policy must be a :class:`~pyxsd.remote.RemoteResourcePolicy`.

        :raises KeyError: ``ref`` names no record or alias target.
        :raises CatalogIdentityError: ``ref`` is relative or malformed.
        :raises CatalogDefinitionError: ``ref`` is not a schema record.
        :raises TypeError: ``cache_root``, ``remote_policy``, or
            ``resource_policy`` has an invalid type.
        :raises ValueError: ``resource_policy`` belongs to another catalog or
            is combined with ``cache_root`` or ``remote_policy``.
        """
        from pyxsd.catalog.schema_source import _new_schema_source

        target = self.resolve(ref)
        if not isinstance(target, SchemaRecord):
            raise CatalogDefinitionError(
                f"schema_source target {target.id} must be a schema record"
            )
        return _new_schema_source(
            self,
            target,
            cache_root=cache_root,
            remote_policy=remote_policy,
            resource_policy=resource_policy,
        )

    def methods_for(
        self,
        ref: str | CatalogRef | CatalogId,
        *,
        extension_policy: ExtensionPolicy | Literal["off"] | None = None,
    ) -> ExtensionInventory:
        """Return advertised claims and policy availability for a target.

        ``ref`` follows :meth:`resolve` (canonical versioned reference, alias
        reference, :class:`CatalogId`, or versioned :class:`CatalogRef`) and
        must name a schema or format record. Returns an
        :class:`~pyxsd.operations.ExtensionInventory` rebuilt from static
        collection descriptors: it is not an ``Extensions`` builder, imports
        no supplier Python, and runs no factory, transport or probe.

        ``extension_policy`` defaults to :class:`ExtensionPolicy` (target
        default collections, or all candidate collections when the target
        declares no defaults); ``"off"`` disables operations and rules while
        still reporting ``claims``. Policy ``collections`` selects explicit
        collection keys ``namespace:name@revision``, ``operations`` filters
        published operations, ``extension_validation`` controls rules, and
        ``exclude`` accepts bare member names, ``collection#member``, or
        disambiguated ``kind:receiver:name`` and ``collection#kind:receiver:name``
        (where rule kinds use ``rule`` and document rules use receiver
        ``document``). ``.claims`` on the result lists every matching
        collection with its selection status, reason and provenance.

        :raises TypeError: ``ref`` or ``extension_policy`` has an unsupported type.
        :raises KeyError: ``ref`` names no record or alias target.
        :raises CatalogIdentityError: ``ref`` is relative or malformed.
        :raises CatalogDefinitionError: ``ref`` is not a schema or format record.
        """
        if extension_policy is None:
            policy = ExtensionPolicy()
        elif isinstance(extension_policy, str):
            if extension_policy != "off":
                raise TypeError("extension_policy must be an ExtensionPolicy, 'off', or None")
            policy = ExtensionPolicy("off", "off")
        elif isinstance(extension_policy, ExtensionPolicy):
            policy = extension_policy
        else:
            raise TypeError("extension_policy must be an ExtensionPolicy, 'off', or None")
        target = self.resolve(ref)
        if not isinstance(target, (SchemaRecord, FormatRecord)):
            raise CatalogDefinitionError(
                f"methods_for target {target.id} must be a schema or format record"
            )
        return methods_for_target(self.extension_index, target, policy)

    def _extension_target(
        self, ref: str | CatalogId | CatalogRef
    ) -> tuple[SchemaRecord | FormatRecord, ResourceRecord | None]:
        record = self.resolve(ref)
        if not isinstance(record, (SchemaRecord, FormatRecord)):
            raise CatalogDefinitionError(f"extension target {record.id} must be a schema or format")
        resource = (
            cast(ResourceRecord, self._resolve_ref(record.resource))
            if isinstance(record, SchemaRecord)
            else None
        )
        return record, resource

    def extension_selection(
        self,
        ref: _ExtensionRef,
        *,
        extension_policy: _PolicyInput = None,
        binding: str | None = None,
    ) -> ResolvedExtensions:
        """Resolve one allowed selection and report blocked catalog claims.

        *ref* is a schema or format reference, an :class:`ExtensionScope`, or
        a :class:`VerifiedGrammar` identifying exactly one schema. A schema
        defaults to its native binding; supply *binding* to choose a
        compatible variant or disambiguate a format. This call may inspect
        installed entry-point metadata. It imports no supplier code, invokes
        no factories and acquires no resources.

        :raises CatalogDefinitionError: The target, scope or policy is
            incompatible, ambiguous, or requests unavailable behavior.
        """
        from pyxsd.catalog.extension_resolution import _resolve_selection

        return _resolve_selection(self, ref, extension_policy, binding)[0]

    def extensions_for(
        self,
        ref: _ExtensionRef,
        *,
        extension_policy: _PolicyInput = None,
        extensions: pyxsd.Extensions | None = None,
        binding: str | None = None,
    ) -> pyxsd.Extensions:
        """Return a fresh builder for the resolved catalog and private choices.

        *ref* and *binding* follow :meth:`extension_selection`. Trusted
        factories are verified before their registrations are used. *extensions*
        is an explicit, final private layer. Disabling external operations
        leaves ordinary private Python methods callable.

        :raises CatalogDefinitionError: Selection or supplier verification fails.
        :raises TypeError: *extensions* is not an :class:`~pyxsd.Extensions`.
        """
        from pyxsd.catalog.extension_resolution import _materialize_selection

        return _materialize_selection(self, ref, extension_policy, extensions, binding)


def _new_catalog(
    result: _IndexResult,
    configured: tuple[str, ...],
    settings: CatalogSettings,
    *,
    grants: Mapping[str, ExtensionGrant] = MappingProxyType({}),
    installed: frozenset[ManifestProvenance] = frozenset(),
    manifest_sources: Mapping[ManifestProvenance, int] = MappingProxyType({}),
) -> Catalog:
    catalog = object.__new__(Catalog)
    object.__setattr__(catalog, "records", result.records)
    object.__setattr__(catalog, "aliases", result.aliases)
    object.__setattr__(catalog, "overrides", result.overrides)
    object.__setattr__(catalog, "sources", result.sources)
    object.__setattr__(catalog, "configured_aliases", configured)
    object.__setattr__(catalog, "settings", settings)
    object.__setattr__(catalog, "extension_index", result.extension_index)
    object.__setattr__(catalog, "_lock_evidence", result.evidence)
    object.__setattr__(catalog, "_extension_grants", grants)
    object.__setattr__(catalog, "_installed_manifests", installed)
    object.__setattr__(catalog, "_manifest_sources", manifest_sources)
    return catalog


def _checked_settings(settings: CatalogSettings | None) -> CatalogSettings:
    if settings is None:
        return CatalogSettings()
    if not isinstance(settings, CatalogSettings):
        raise TypeError("settings must be a CatalogSettings or None")
    return settings


def _checked_limits(limits: TomlLimits | None) -> TomlLimits | None:
    if limits is not None and not isinstance(limits, TomlLimits):
        raise TypeError("limits must be a TomlLimits or None")
    return limits


def _source_tuple(sources: Iterable[CatalogSource]) -> tuple[CatalogSource, ...]:
    if isinstance(sources, CatalogSource):
        raise TypeError("sources must be an iterable of CatalogSource, not one source")
    try:
        members = tuple(sources)
    except TypeError:
        raise TypeError("sources must be an iterable of CatalogSource") from None
    for index, member in enumerate(members):
        if not isinstance(member, CatalogSource):
            raise TypeError(f"sources[{index}] must be a CatalogSource")
    return members


def _read(
    source: CatalogSource,
    offers: Iterable[ManifestOffer | ManifestStream],
    supported: set[str],
    limits: TomlLimits | None,
    *,
    installed_id: str | None = None,
) -> _Loaded:
    manifests = _finalize_manifests(tuple(_manifest(offer, supported, limits) for offer in offers))
    return _Loaded(installed_id, source, manifests)


def _finalize_installed(manifest: Manifest) -> Manifest:
    """Stamp the logical installed identity once ``manifest_id`` is parsed."""
    provenance = manifest.provenance
    if (
        provenance.package is None
        or provenance.distribution is None
        or provenance.entry_point is None
        or provenance.manifest_path is None
    ):
        return manifest
    source_id = (
        f"installed:{provenance.distribution}:{provenance.entry_point}:{manifest.manifest_id}"
    )
    updated = replace(provenance, source_id=source_id)
    for record in manifest.records.values():
        object.__setattr__(record, "provenance", updated)
    bindings = manifest.extension_bindings
    if bindings is not None:
        bindings = replace(bindings, provenance=updated)
    return _new_manifest(
        manifest.manifest_id,
        manifest.namespace,
        manifest.manifest_revision,
        updated,
        manifest.aliases,
        manifest.required_extensions,
        manifest.extension_data,
        manifest.records,
        bindings,
    )


def _manifest_location(provenance: ManifestProvenance) -> tuple[str, str, str]:
    package = provenance.package
    assert package is not None
    return package.anchor, provenance.manifest_path or "", provenance.source_id


def _finalize_manifests(manifests: tuple[Manifest, ...]) -> tuple[Manifest, ...]:
    finalized = tuple(_finalize_installed(manifest) for manifest in manifests)
    sightings: dict[str, list[ManifestProvenance]] = {}
    for manifest in finalized:
        provenance = manifest.provenance
        if provenance.package is not None and provenance.manifest_path is not None:
            sightings.setdefault(manifest.manifest_id, []).append(provenance)
    for manifest_id in sorted(sightings):
        located = sightings[manifest_id]
        if len(located) < 2:
            continue
        ordered = sorted(_manifest_location(item) for item in located)
        details = ", ".join(
            f"{source_id} ({anchor}:{manifest_path})"
            for anchor, manifest_path, source_id in ordered
        )
        raise CatalogConflict(f"manifest_id {manifest_id!r} is supplied more than once: {details}")
    return finalized


def _manifest(
    offer: ManifestOffer | ManifestStream, supported: set[str], limits: TomlLimits | None
) -> Manifest:
    if isinstance(offer, ManifestStream):
        return _read_manifest_stream(
            offer.opener,
            source_id=offer.source_id,
            base_directory=offer.base_directory,
            supported_extensions=supported,
            limits=limits,
            package=offer.package,
            distribution=offer.distribution,
            distribution_version=offer.distribution_version,
            entry_point=offer.entry_point,
            manifest_path=offer.manifest_path,
        )
    return ManifestReader.read(
        offer.data,
        source_id=offer.source_id,
        base_directory=offer.base_directory,
        supported_extensions=supported,
        limits=limits,
        package=offer.package,
        distribution=offer.distribution,
        distribution_version=offer.distribution_version,
        entry_point=offer.entry_point,
        manifest_path=offer.manifest_path,
    )


def _build(
    loaded: list[_Loaded], settings: CatalogSettings, grants: Mapping[str, ExtensionGrant]
) -> Catalog:
    result = _index(tuple(loaded), settings)
    installed = frozenset(
        manifest.provenance
        for entry in loaded
        if entry.installed_id is not None
        for manifest in entry.manifests
    )
    manifest_sources = MappingProxyType(
        {
            manifest.provenance: position
            for position, entry in enumerate(loaded)
            for manifest in entry.manifests
        }
    )
    return _new_catalog(
        result,
        tuple(settings.aliases),
        settings,
        grants=grants,
        installed=installed,
        manifest_sources=manifest_sources,
    )


def _identity_list(identities: Iterable[str]) -> str:
    return ", ".join(sorted(set(identities)))


def _source_label(entry: _Loaded, position: int) -> str:
    identities = _identity_list(manifest.provenance.source_id for manifest in entry.manifests)
    if identities:
        return identities
    if entry.installed_id is not None:
        return entry.installed_id
    return f"{type(entry.source).__qualname__} at position {position}"


def _reject_installed_overrides(loaded: tuple[_Loaded, ...]) -> None:
    violations: list[tuple[str, str]] = []
    for position, entry in enumerate(loaded):
        if entry.installed_id is None:
            continue
        label = _source_label(entry, position)
        violations.extend((label, identity) for identity in entry.source.overrides)
    if not violations:
        return
    violations.sort()
    listed = "; ".join(f"{identity} from {label}" for label, identity in violations)
    raise CatalogConflict(f"installed sources must not declare overrides: {listed}")


def _index(loaded: tuple[_Loaded, ...], settings: CatalogSettings) -> _IndexResult:
    _reject_installed_overrides(loaded)

    definitions: dict[str, list[_Definition]] = {}
    declarations: dict[str, list[_Declaration]] = {}
    source_ids: list[str] = []
    for entry_index, entry in enumerate(loaded):
        for manifest in entry.manifests:
            source_ids.append(manifest.provenance.source_id)
            for record in manifest.records.values():
                definitions.setdefault(str(record.id), []).append(
                    _Definition(entry_index, record, manifest.provenance)
                )
            for key, alias_target in manifest.aliases.items():
                declarations.setdefault(f"catalog:{manifest.namespace}/{key}", []).append(
                    _Declaration(key, str(alias_target.to_id()), manifest.provenance)
                )

    declarers: dict[str, list[int]] = {}
    for position, entry in enumerate(loaded):
        for override in entry.source.overrides:
            declarers.setdefault(override, []).append(position)

    selected: dict[str, CatalogRecord] = {}
    selected_provenance: dict[str, ManifestProvenance] = {}
    overrides: dict[str, str] = {}
    for identity in sorted(declarers):
        owners = declarers[identity]
        if len(owners) > 1:
            labels = _identity_list(
                _source_label(loaded[position], position) for position in owners
            )
            raise CatalogConflict(f"{identity} is declared as an override by {labels}")
        owner = owners[0]
        own = [
            definition for definition in definitions.get(identity, ()) if definition.entry == owner
        ]
        label = _source_label(loaded[owner], owner)
        if not own:
            raise CatalogConflict(
                f"{identity} is declared as an override by {label}, which does not define it"
            )
        if len(own) > 1:
            raise CatalogConflict(
                f"{identity} has competing definitions in "
                f"{_identity_list(definition.provenance.source_id for definition in own)}"
            )
        selected[identity] = own[0].record
        selected_provenance[identity] = own[0].provenance
        overrides[identity] = own[0].provenance.source_id

    for identity in sorted(definitions):
        if identity in selected:
            continue
        entries = definitions[identity]
        if len(entries) > 1:
            raise CatalogConflict(
                f"{identity} has competing definitions in "
                f"{_identity_list(definition.provenance.source_id for definition in entries)}"
            )
        selected[identity] = entries[0].record
        selected_provenance[identity] = entries[0].provenance

    aliases: dict[str, str] = {}
    alias_declarers: dict[str, tuple[ManifestProvenance, ...]] = {}
    for key in sorted(declarations):
        if key in settings.aliases:
            continue
        declared = sorted(
            declarations[key], key=lambda declaration: _evidence_key(declaration.provenance)
        )
        targets = {declaration.target for declaration in declared}
        if len(targets) > 1:
            raise CatalogConflict(
                f"alias {key} has competing targets in "
                f"{_identity_list(declaration.provenance.source_id for declaration in declared)}: "
                f"{', '.join(sorted(targets))}"
            )
        target = next(iter(targets))
        aliases[key] = target
        declarations[key] = declared
        alias_declarers[key] = tuple(declaration.provenance for declaration in declared)
    aliases.update(settings.aliases)

    for key, declarer_evidence in alias_declarers.items():
        target = aliases[key]
        if target in selected:
            continue
        raise CatalogDefinitionError(
            f"alias {key} target {target} is not defined by "
            f"{_identity_list(item.source_id for item in declarer_evidence)}",
            pointer=_pointer("/aliases", declarations[key][0].key),
        )

    _check_references(selected, selected_provenance, aliases)
    _check_schema_closures(selected, aliases)

    contributing = set(selected_provenance.values())
    for declarers_for_alias in alias_declarers.values():
        contributing.update(declarers_for_alias)
    evidence = _LockEvidence(
        manifests=tuple(sorted(contributing, key=_evidence_key)),
        aliases=MappingProxyType(alias_declarers),
    )
    bindings = tuple(
        manifest.extension_bindings
        for entry in loaded
        for manifest in entry.manifests
        if manifest.extension_bindings is not None
    )
    extension_index = build_extension_index(
        bindings, selected=selected, aliases=aliases, overrides=overrides
    )
    records = {CatalogId.parse(identity): selected[identity] for identity in sorted(selected)}
    return _IndexResult(
        records=MappingProxyType(records),
        aliases=MappingProxyType(aliases),
        overrides=MappingProxyType(overrides),
        sources=tuple(dict.fromkeys(source_ids)),
        evidence=evidence,
        extension_index=extension_index,
    )


_evidence_key = attrgetter("source_id", "sha256")


def _check_references(
    selected: Mapping[str, CatalogRecord],
    provenance: Mapping[str, ManifestProvenance],
    aliases: Mapping[str, str],
) -> None:
    """Require every typed record reference of every selected record to resolve."""
    for identity in sorted(selected):
        record = selected[identity]
        source_id = provenance[identity].source_id
        for reference_field in _REFERENCE_FIELDS.get(record.id.kind, ()):
            for value, path in reference_field.values(record):
                # Requirement tables keep their reference text as written.
                reference = (
                    value
                    if isinstance(value, CatalogRef)
                    else CatalogRef.parse(
                        cast(str, value), default_namespace=cast("_Record", record).namespace
                    )
                )
                _check_reference(
                    record, source_id, reference_field.name, path, reference, selected, aliases
                )


def _resolved_reference_id(reference: CatalogRef, aliases: Mapping[str, str]) -> str:
    if reference.revision is not None:
        return str(reference.to_id())
    key = f"catalog:{reference.namespace}/{reference.kind.value}/{reference.name}"
    return aliases.get(key, key)


def _schema_resources(catalog: Catalog, record: SchemaRecord) -> tuple[ResourceRecord, ...]:
    """Return a schema's declared closure as resource records, in declared order.

    This is the one projection of a schema record onto the content it needs.
    The closure already contains the entry resource exactly once, so the entry
    is not added again, and every member follows a manifest or configured alias
    once. Nothing is read.
    """
    return tuple(
        cast(ResourceRecord, catalog._resolve_ref(reference))
        for reference in cast(tuple[CatalogRef, ...], record.closure)
    )


def _check_schema_closures(
    selected: Mapping[str, CatalogRecord], aliases: Mapping[str, str]
) -> None:
    """Require canonical closure identity and exactly one entry resource."""
    for identity in sorted(selected):
        record = selected[identity]
        if not isinstance(record, SchemaRecord):
            continue
        closure = cast(tuple[CatalogRef, ...], record.closure)
        seen: set[str] = set()
        for index, reference in enumerate(closure):
            target = _resolved_reference_id(reference, aliases)
            if target in seen:
                raise CatalogDefinitionError(
                    f"closure contains duplicate resource {reference}", path=("closure", index)
                )
            seen.add(target)
        entry = _resolved_reference_id(record.resource, aliases)
        if entry not in seen:
            raise CatalogDefinitionError(
                "closure must include the schema entry resource exactly once",
                path=("closure",),
            )


def _check_reference(
    record: CatalogRecord,
    source_id: str,
    field_name: str,
    path: tuple[str | int, ...],
    reference: CatalogRef,
    selected: Mapping[str, CatalogRecord],
    aliases: Mapping[str, str],
) -> None:
    if reference.revision is None:
        target = f"catalog:{reference.namespace}/{reference.kind.value}/{reference.name}"
        if target in aliases:
            return
    else:
        target = str(reference.to_id())
        if target in selected:
            return
    raise CatalogDefinitionError(
        f"{record.id} from {source_id} field {_reference_label(path)} refers to "
        f"{str(reference)!r}, whose target {target} is not defined",
        path=path,
    )


def _identity(ref: object) -> CatalogId:
    if isinstance(ref, CatalogId):
        return ref
    if isinstance(ref, CatalogRef):
        return ref.to_id()
    if isinstance(ref, str):
        return CatalogId.parse(ref)
    raise TypeError("ref must be a str, CatalogRef, or CatalogId")


def _reference(ref: object) -> CatalogId | str:
    if isinstance(ref, CatalogId):
        return ref
    if isinstance(ref, CatalogRef):
        if ref.revision is not None:
            return ref.to_id()
        if ref.relative:
            raise CatalogIdentityError("an alias reference must be absolute")
        return str(ref)
    if isinstance(ref, str):
        reference = CatalogRef.parse(ref)
        return reference.to_id() if reference.revision is not None else str(reference)
    raise TypeError("ref must be a str, CatalogRef, or CatalogId")
