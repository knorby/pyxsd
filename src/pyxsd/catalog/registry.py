"""Deterministic catalog index over explicit and installed sources."""

from __future__ import annotations

import importlib.metadata
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import NamedTuple, cast

from pyxsd.catalog.errors import (
    CatalogConflict,
    CatalogDefinitionError,
    CatalogIdentityError,
)
from pyxsd.catalog.ids import CatalogId, CatalogRef
from pyxsd.catalog.manifest import Manifest, ManifestReader, _pointer, _supported_names
from pyxsd.catalog.records import CatalogRecord, ManifestProvenance
from pyxsd.catalog.settings import CatalogSettings, _absolute_name, _unversioned_reference
from pyxsd.catalog.sources import CatalogSource, EntryPointSourceLoader
from pyxsd.schemaless.toml_values import TomlLimits

__all__ = ["Catalog"]


class _Loaded(NamedTuple):
    installed: bool
    source: CatalogSource
    manifests: tuple[Manifest, ...]


@dataclass(frozen=True, slots=True, init=False)
class Catalog:
    """An immutable, eagerly built index of catalog records and aliases.

    Obtain a catalog through :meth:`Catalog.load` or :meth:`Catalog.discover`;
    direct construction raises :exc:`TypeError`. Canonical records are indexed
    before named overrides and manifest aliases, so source enumeration order
    never selects a winner.

    ``records`` maps canonical IDs to records, ``aliases`` maps absolute
    unversioned references to absolute versioned targets, and ``overrides``
    maps each overridden canonical ID to the ``source_id`` of the winning
    manifest. ``sources`` lists every source identity that supplied a
    manifest once, explicit sources in the order given and installed sources
    in sorted order. ``configured_aliases`` lists the sorted
    :attr:`CatalogSettings.aliases` keys this catalog holds, and ``settings``
    is the settings value the catalog was built with.
    """

    records: Mapping[CatalogId, CatalogRecord]
    aliases: Mapping[str, str]
    overrides: Mapping[str, str]
    sources: tuple[str, ...]
    configured_aliases: tuple[str, ...]
    settings: CatalogSettings

    def __init__(self) -> None:
        raise TypeError("obtain a Catalog through Catalog.load() or Catalog.discover()")

    @classmethod
    def load(
        cls,
        sources: Iterable[CatalogSource],
        *,
        settings: CatalogSettings | None = None,
        supported_extensions: Collection[str] = (),
        limits: TomlLimits | None = None,
    ) -> Catalog:
        """Build an index from explicit *sources* only.

        Entry points are never enumerated; use :meth:`discover` for installed
        sources. ``settings`` defaults to :class:`CatalogSettings`, and
        ``supported_extensions`` and ``limits`` are passed to every manifest
        read. All arguments are validated before any source is read, and every
        source is read exactly once.

        :raises TypeError: ``sources`` is one source or is not iterable, a
            member is not a :class:`CatalogSource`, ``settings`` is not a
            :class:`CatalogSettings` or ``None``, ``limits`` is not a
            :class:`TomlLimits` or ``None``, or ``supported_extensions`` is a
            text buffer or contains non-strings.
        :raises CatalogConflict: Two sources define or override one ID without
            a unique named override, or an installed source declares an
            override.
        :raises CatalogDefinitionError: A manifest violates the contract or an
            alias target names no finished record.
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
        return _build(members, (False,) * len(members), settings, supported, limits)

    @classmethod
    def discover(
        cls,
        sources: Iterable[CatalogSource] = (),
        *,
        installed: bool = True,
        entry_points: Callable[[], Iterable[importlib.metadata.EntryPoint]] | None = None,
        settings: CatalogSettings | None = None,
        supported_extensions: Collection[str] = (),
        limits: TomlLimits | None = None,
    ) -> Catalog:
        """Build an index from explicit *sources* and installed sources.

        Explicit sources are read first. When ``installed`` is true, sources
        from :class:`EntryPointSourceLoader` are appended in sorted order;
        ``entry_points`` injects its zero-argument enumerator. With
        ``installed=False`` no enumerator is called. ``settings``,
        ``supported_extensions``, and ``limits`` follow :meth:`load`.

        :raises TypeError: An argument has the same wrong type as in
            :meth:`load`, or ``entry_points`` is not callable.
        :raises CatalogDefinitionError: An entry-point contract is violated,
            or a manifest violates the contract.
        :raises CatalogConflict: Records, overrides, or aliases conflict.
        """
        settings = _checked_settings(settings)
        supported = _supported_names(supported_extensions)
        limits = _checked_limits(limits)
        members = _source_tuple(sources)
        flags = [False] * len(members)
        if installed:
            discovered = EntryPointSourceLoader(entry_points).sources()
            members = members + discovered
            flags = flags + [True] * len(discovered)
        return _build(members, tuple(flags), settings, supported, limits)

    def get(self, ref: str | CatalogRef | CatalogId) -> CatalogRecord:
        """Return the record named by a versioned canonical reference.

        ``ref`` may be a canonical string, a :class:`CatalogId`, or a
        versioned :class:`CatalogRef`. Relative text raises
        :exc:`CatalogIdentityError` because there is no implicit namespace,
        and an unversioned reference raises the error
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
        unversioned reference. A manifest alias always has a target record; a
        configured alias whose target names no record raises
        :exc:`CatalogDefinitionError` here, naming the alias, its target, and
        :attr:`CatalogSettings.aliases`.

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


def _new_catalog(
    records: Mapping[CatalogId, CatalogRecord],
    aliases: Mapping[str, str],
    overrides: Mapping[str, str],
    sources: tuple[str, ...],
    configured_aliases: tuple[str, ...],
    settings: CatalogSettings,
) -> Catalog:
    catalog = object.__new__(Catalog)
    object.__setattr__(catalog, "records", MappingProxyType(dict(records)))
    object.__setattr__(catalog, "aliases", MappingProxyType(dict(aliases)))
    object.__setattr__(catalog, "overrides", MappingProxyType(dict(overrides)))
    object.__setattr__(catalog, "sources", sources)
    object.__setattr__(catalog, "configured_aliases", configured_aliases)
    object.__setattr__(catalog, "settings", settings)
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
    installed: bool,
    supported: set[str],
    limits: TomlLimits | None,
) -> _Loaded:
    manifests = tuple(
        ManifestReader.read(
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
        for offer in source.manifests()
    )
    return _Loaded(installed, source, manifests)


def _build(
    sources: tuple[CatalogSource, ...],
    installed: tuple[bool, ...],
    settings: CatalogSettings,
    supported: set[str],
    limits: TomlLimits | None,
) -> Catalog:
    loaded = tuple(
        _read(source, is_installed, supported, limits)
        for source, is_installed in zip(sources, installed, strict=True)
    )
    records, aliases, overrides, source_ids = _index(loaded, settings)
    configured = tuple(settings.aliases)
    return _new_catalog(records, aliases, overrides, source_ids, configured, settings)


def _identities(loaded: _Loaded) -> set[str]:
    identities = {manifest.provenance.source_id for manifest in loaded.manifests}
    return identities or {f"source {loaded.source!r}"}


def _identity_list(identities: Iterable[str]) -> str:
    return ", ".join(sorted(set(identities)))


def _index(
    loaded: tuple[_Loaded, ...], settings: CatalogSettings
) -> tuple[dict[CatalogId, CatalogRecord], dict[str, str], dict[str, str], tuple[str, ...]]:
    for entry in loaded:
        if entry.installed and entry.source.overrides:
            identities = _identity_list(_identities(entry))
            declared = ", ".join(sorted(entry.source.overrides))
            raise CatalogConflict(
                f"installed source {identities} must not declare overrides: {declared}"
            )

    definitions: dict[str, list[tuple[int, CatalogRecord]]] = {}
    alias_targets: dict[str, set[str]] = {}
    alias_declarers: dict[str, set[str]] = {}
    source_ids: list[str] = []
    for index, entry in enumerate(loaded):
        for manifest in entry.manifests:
            source_ids.append(manifest.provenance.source_id)
            for record in manifest.records.values():
                definitions.setdefault(str(record.id), []).append((index, record))
            for key, alias_target in manifest.aliases.items():
                absolute = f"catalog:{manifest.namespace}/{key}"
                alias_targets.setdefault(absolute, set()).add(str(alias_target.to_id()))
                alias_declarers.setdefault(absolute, set()).add(manifest.provenance.source_id)

    declarers: dict[str, list[int]] = {}
    for index, entry in enumerate(loaded):
        for override in entry.source.overrides:
            declarers.setdefault(override, []).append(index)

    selected: dict[str, CatalogRecord] = {}
    overrides: dict[str, str] = {}
    for identity in sorted(declarers):
        declaring = declarers[identity]
        if len(declaring) > 1:
            identities = _identity_list(
                identity for index in declaring for identity in _identities(loaded[index])
            )
            raise CatalogConflict(f"{identity} is declared as an override by {identities}")
        index = declaring[0]
        own = [
            record
            for source_index, record in definitions.get(identity, ())
            if source_index == index
        ]
        identities = _identity_list(_identities(loaded[index]))
        if not own:
            raise CatalogConflict(
                f"{identity} is declared as an override by {identities}, which does not define it"
            )
        if len(own) > 1:
            raise CatalogConflict(f"{identity} has competing definitions in {identities}")
        selected[identity] = own[0]
        overrides[identity] = cast(ManifestProvenance, own[0].provenance).source_id

    for identity in sorted(definitions):
        if identity in selected:
            continue
        entries = definitions[identity]
        if len(entries) > 1:
            identities = _identity_list(
                identity for index, _ in entries for identity in _identities(loaded[index])
            )
            raise CatalogConflict(f"{identity} has competing definitions in {identities}")
        selected[identity] = entries[0][1]

    aliases: dict[str, str] = {}
    for key in sorted(alias_targets):
        targets = alias_targets[key]
        if len(targets) > 1 and key not in settings.aliases:
            identities = _identity_list(alias_declarers[key])
            raise CatalogConflict(
                f"alias {key} has competing targets in {identities}: {', '.join(sorted(targets))}"
            )
        if len(targets) == 1:
            aliases[key] = next(iter(targets))
    for key, target in settings.aliases.items():
        aliases[key] = target

    for key in sorted(aliases):
        if key in settings.aliases:
            continue
        target = aliases[key]
        if target not in selected:
            identities = _identity_list(alias_declarers[key])
            raise CatalogDefinitionError(
                f"alias {key} target {target} is not defined by {identities}",
                pointer=_pointer("/aliases", key),
            )

    records = {CatalogId.parse(identity): selected[identity] for identity in sorted(selected)}
    return records, aliases, overrides, tuple(dict.fromkeys(source_ids))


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
        if ref._relative:
            raise CatalogIdentityError("an alias reference must be absolute")
        return _absolute_name(ref)
    if isinstance(ref, str):
        try:
            return CatalogId.parse(ref)
        except CatalogIdentityError:
            if not ref.startswith("catalog:"):
                raise
        return _absolute_name(_unversioned_reference(ref))
    raise TypeError("ref must be a str, CatalogRef, or CatalogId")
