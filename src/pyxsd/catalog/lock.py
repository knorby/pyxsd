"""Reproducibility locks for catalog selections."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple, TypeVar, cast

from pyxsd.catalog.errors import (
    CatalogConflict,
    CatalogDefinitionError,
    CatalogIdentityError,
    CatalogLockError,
)
from pyxsd.catalog.extension_resolution import ResolvedExtensions, _op_identifiers
from pyxsd.catalog.extensions import ExtensionCollection, _rule_receiver
from pyxsd.catalog.fetch import _resolve_record
from pyxsd.catalog.formulas import (
    ResolvedFormula,
    _closure,
    _closure_extensions,
    _dependencies,
    _extension_dependencies,
    _profile_extensions,
    _route_transform,
    _route_transforms,
    _selected_mode,
    resolve_formula,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef, _token
from pyxsd.catalog.overlays import ProfileOverlay, ResolvedProfile
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import (
    _TRANSPORTS,
    CatalogRecord,
    FormulaRecord,
    ManifestProvenance,
    ProfileRecord,
    ResourceRecord,
    SchemaRecord,
    TransformRecord,
    _manifest_id,
    _resource_path,
    _resource_url,
    _sha256,
    validate_archive_entry,
)
from pyxsd.catalog.registry import Catalog
from pyxsd.catalog.resources import ResolvedResource
from pyxsd.extension_policy import _PolicyInput
from pyxsd.remote import RemoteResourcePolicy

__all__ = ["CatalogLock", "LockChange", "LockUpdate", "LockedResolution", "select_lock"]

_PLANE = "pyxsd.catalog"
_VERSION = 1
_TOP_KEYS = (
    "aliases",
    "lock_version",
    "manifests",
    "overlay",
    "plane",
    "profile",
    "records",
    "resources",
)
_RECORD_KEYS = ("dependencies", "formula", "resource_refs", "transports", "transforms")
_EXTENSION_KEYS = (
    "target",
    "binding",
    "action",
    "owners",
    "overlay_sha256",
    "collections",
    "operations",
    "rules",
    "required_operations",
    "required_rules",
    "exclude",
    "operations_mode",
    "validation_mode",
    "manifests",
    "overrides",
)
_COLLECTION_KEYS = (
    "key",
    "supplier",
    "implementation_revision",
    "entry_point",
    "inventory_sha256",
    "requirements",
    "manifest",
)
_Leaf = str | int | None
_Origins = tuple[tuple[str, ...], ...]
_ProfileSelection = str | CatalogRef | CatalogId | ProfileRecord
_Selection = _ProfileSelection | FormulaRecord
_SELECTION_RECORDS = (ProfileRecord, FormulaRecord)
_T = TypeVar("_T")


class _Profile(NamedTuple):
    id: str
    manifest: str


class _Manifest(NamedTuple):
    distribution: str | None
    distribution_version: str | None
    entry_point: str | None
    manifest_id: str
    manifest_path: str | None
    manifest_revision: str
    sha256: str
    source_id: str


class _Overlay(NamedTuple):
    overlay_id: str
    base_profile_id: str
    sha256: str


class _Resource(NamedTuple):
    archive_entry: str | None
    member_sha256: str | None
    origins: _Origins
    path: str | None
    sha256: str
    url: str | None


class _Target(NamedTuple):
    """A resolved lock selection: a profile or a formula route."""

    profile: ProfileRecord | None
    formula: ResolvedFormula | None
    transforms: tuple[TransformRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class LockChange:
    """One leaf difference at a JSON Pointer into a catalog lock.

    ``kind`` describes an ``"added"``, ``"removed"``, or ``"changed"`` leaf.
    Absent values are represented by ``None``; origin chains and record lists
    are represented by compact JSON strings.
    """

    pointer: str
    kind: str
    before: _Leaf
    after: _Leaf


@dataclass(frozen=True, slots=True, init=False)
class LockedResolution:
    """The selection, applied overlay, aliases and resources read from a lock.

    A profile selection sets ``profile`` and ``overlay``. A formula selection
    sets ``formula``, the resolved :class:`~pyxsd.catalog.ResolvedFormula`,
    ``transforms``, the pinned ordered transform records, and ``transports``,
    the selected transport per route transform. Aliases are read-only and
    resources are in canonical ID order. Obtain this value through
    :meth:`CatalogLock.resolve`; direct construction raises
    :exc:`TypeError`.
    """

    profile: ProfileRecord | None
    overlay: ResolvedProfile | None
    aliases: Mapping[str, CatalogId]
    resources: tuple[ResolvedResource, ...]
    formula: ResolvedFormula | None
    transforms: tuple[TransformRecord, ...]
    transports: Mapping[str, str]

    def __init__(self) -> None:
        raise TypeError("obtain a LockedResolution through CatalogLock.resolve()")


@dataclass(frozen=True, slots=True, init=False)
class LockUpdate:
    """A re-recorded lock and its leaf changes, sorted by pointer and kind.

    Obtain this value through :meth:`CatalogLock.update`; direct
    construction raises :exc:`TypeError`.
    """

    lock: CatalogLock
    changes: tuple[LockChange, ...]

    def __init__(self) -> None:
        raise TypeError("obtain a LockUpdate through CatalogLock.update()")


@dataclass(frozen=True, slots=True, init=False)
class CatalogLock:
    """Immutable, versioned evidence of one catalog and resource selection.

    The lock records resolved identities and digests. It never contains
    provider releases, executable paths or environment data. Lock version 1
    records either a profile selection or a formula together with its exact
    ordered discovered transforms, dependency records, named resources, and
    content. Optional extension evidence is ordered and never authorizes
    supplier execution. Its canonical JSON text defines equality and hashing.
    Obtain it through :meth:`create`, :meth:`update` or :meth:`from_json`;
    direct construction raises :exc:`TypeError`.
    """

    _text: str = field(repr=False)
    _profile: _Profile | None = field(compare=False)
    _aliases: Mapping[str, str] = field(compare=False)
    _manifests: Mapping[str, _Manifest] = field(compare=False)
    _overlay: _Overlay | None = field(compare=False)
    _resources: Mapping[str, _Resource] = field(compare=False)
    _formula: CatalogId | None = field(compare=False)
    _transforms: tuple[str, ...] = field(compare=False)
    _transports: Mapping[str, str] = field(compare=False)
    _records: tuple[str, ...] = field(compare=False)
    _resource_refs: Mapping[str, str] = field(compare=False)
    _extensions: str = field(compare=False, repr=False)

    def __init__(self) -> None:
        raise TypeError(
            "obtain a CatalogLock through CatalogLock.create(), CatalogLock.update() or "
            "CatalogLock.from_json()"
        )

    @classmethod
    def _new(
        cls,
        profile: _Profile | None,
        aliases: dict[str, str],
        manifests: dict[str, _Manifest],
        overlay: _Overlay | None,
        resources: dict[str, _Resource],
        formula: CatalogId | None = None,
        transforms: Iterable[str] = (),
        records: Iterable[str] = (),
        resource_refs: Mapping[str, str] | None = None,
        extensions: str = "",
        transports: Mapping[str, str] | None = None,
    ) -> CatalogLock:
        lock = object.__new__(cls)
        object.__setattr__(lock, "_profile", profile)
        object.__setattr__(lock, "_aliases", MappingProxyType(dict(sorted(aliases.items()))))
        object.__setattr__(lock, "_manifests", MappingProxyType(dict(sorted(manifests.items()))))
        object.__setattr__(lock, "_overlay", overlay)
        object.__setattr__(lock, "_resources", MappingProxyType(dict(sorted(resources.items()))))
        object.__setattr__(lock, "_formula", formula)
        object.__setattr__(lock, "_transforms", tuple(transforms))
        object.__setattr__(
            lock,
            "_transports",
            MappingProxyType(dict(sorted((transports or {}).items()))),
        )
        object.__setattr__(lock, "_records", tuple(records))
        object.__setattr__(
            lock,
            "_resource_refs",
            MappingProxyType(dict(sorted((resource_refs or {}).items()))),
        )
        object.__setattr__(lock, "_extensions", extensions)
        text = json.dumps(
            lock._document(), ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True
        )
        object.__setattr__(lock, "_text", text + "\n")
        return lock

    def _document(self) -> dict[str, object]:
        document: dict[str, object] = {
            "lock_version": _VERSION,
            "plane": _PLANE,
            "profile": None if self._profile is None else self._profile._asdict(),
            "aliases": dict(self._aliases),
            "manifests": {key: value._asdict() for key, value in self._manifests.items()},
            "overlay": None if self._overlay is None else self._overlay._asdict(),
            "resources": {key: value._asdict() for key, value in self._resources.items()},
            "records": {
                "formula": None if self._formula is None else str(self._formula),
                "transforms": list(self._transforms),
                "transports": dict(self._transports),
                "dependencies": list(self._records),
                "resource_refs": dict(self._resource_refs),
            },
        }
        if self._extensions:
            document["extensions"] = json.loads(self._extensions)
        return document

    @property
    def version(self) -> int:
        """Return the lock document's version."""
        return _VERSION

    def to_json(self) -> str:
        """Return the canonical JSON text of the lock's version with a final newline."""
        return self._text

    @classmethod
    def from_json(cls, document: str | bytes | bytearray) -> CatalogLock:
        """Read a version-1 catalog lock from text or strict UTF-8 bytes.

        The reader accepts only ``lock_version = 1``. The reader rejects
        duplicate keys and validates all fields before producing a canonical
        lock. Earlier unreleased lock grammars are not read.

        :raises TypeError: ``document`` is not text, bytes or a bytearray.
        :raises CatalogLockError: The document is malformed or its version is
            unsupported.
        """
        if isinstance(document, (bytes, bytearray)):
            try:
                document = document.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CatalogLockError("the lock document is not valid UTF-8", pointer="") from exc
        if not isinstance(document, str):
            raise TypeError("document must be a str, bytes or bytearray")
        data = _read_json(document)
        version = data.get("lock_version")
        if type(version) is not int or version != _VERSION:
            raise CatalogLockError(
                f"unsupported lock version {version!r}; this pyxsd reads lock version 1",
                pointer="/lock_version",
            )
        _check_keys(
            {key: value for key, value in data.items() if key != "extensions"}, _TOP_KEYS, ""
        )
        if data["plane"] != _PLANE:
            raise CatalogLockError(f"the lock plane must be {_PLANE!r}", pointer="/plane")
        aliases = _read_aliases(data["aliases"])
        resources = _read_resources(data["resources"])
        extensions = _read_extensions(data["extensions"]) if "extensions" in data else ""
        profile = None if data["profile"] is None else _read_profile(data["profile"])
        formula, transforms, dependencies, resource_refs, transports = _read_records(
            data["records"]
        )
        if profile is None:
            if data["overlay"] is not None:
                raise CatalogLockError(
                    "a formula lock records no overlay; overlay must be null", pointer="/overlay"
                )
            if formula is None:
                raise CatalogLockError(
                    "the lock must record a profile or a formula", pointer="/records/formula"
                )
            if not transforms:
                raise CatalogLockError(
                    "a formula lock must record its selected transforms",
                    pointer="/records/transforms",
                )
            _check_transport_keys(transforms, transports)
            overlay = None
        else:
            if formula is not None:
                raise CatalogLockError(
                    "a profile lock records no formula; records.formula must be null",
                    pointer="/records/formula",
                )
            if transforms or transports or dependencies or resource_refs:
                raise CatalogLockError(
                    "a profile lock records no formula transforms or resources",
                    pointer="/records",
                )
            overlay = _read_overlay(data["overlay"], profile)
        manifests = _read_manifests(data["manifests"], profile)
        if profile is not None:
            return cls._new(
                profile,
                aliases,
                manifests,
                overlay,
                resources,
                extensions=extensions,
            )
        assert formula is not None
        return cls._new(
            None,
            aliases,
            manifests,
            None,
            resources,
            formula,
            transforms,
            dependencies,
            resource_refs,
            extensions,
            transports,
        )

    @classmethod
    def create(
        cls,
        catalog: Catalog,
        profile: _Selection,
        *,
        aliases: Iterable[str] = (),
        overlay: ProfileOverlay | None = None,
        transforms: Iterable[object] = (),
        transports: Mapping[Any, str] | None = None,
        resources: Iterable[ResolvedResource] = (),
        extension_policy: _PolicyInput = None,
    ) -> CatalogLock:
        """Record one resolved selection without probing providers or fetching.

        ``profile`` names a profile or a formula by full catalog ID or as the
        catalog's own record. A profile locks its declared closure. A formula
        locks the exact ordered route named by ``transforms``: the selected
        transform edges, their selected transport modes, the records they and
        the formula depend on, and all declared content. ``transports`` may
        select a transport for each route transform; when omitted, each route
        transform's first locally available declared mode is selected from the
        catalog's requirements using an offline store, falling back to its
        first declared mode when none is available. Profile-action and other
        non-step transforms use their declared default mode. Alias keys must
        already resolve in the catalog. Resource views must already have been
        verified against catalog source pins, belong to the locked content, and
        may be omitted; a locked resource without a view is recorded from its
        catalog pins. ``extension_policy`` selects behavior within the
        catalog's workflow and host constraints.

        :raises TypeError: An argument has an unsupported type.
        :raises KeyError: A selected record, alias or alias target is absent.
        :raises CatalogIdentityError: A reference is invalid.
        :raises CatalogDefinitionError: A selected record has the wrong kind,
            or an extension selection is invalid or incompatible.
        :raises CatalogConflict: The overlay, a resource pin or the manifest
            evidence conflicts.
        :raises ValueError: A resource view is outside the locked content.
        """
        _check_catalog(catalog)
        keys = _alias_keys(aliases)
        _check_overlay(overlay)
        views = _views(resources)
        route = _transform_argument(transforms)
        target = select_lock(catalog, profile)
        return cls._record_selection(
            catalog,
            target,
            keys,
            overlay,
            views,
            extension_policy,
            transforms=route,
            transports=transports,
        )

    @classmethod
    def _record_selection(
        cls,
        catalog: Catalog,
        target: _Target,
        aliases: Iterable[str],
        overlay: ProfileOverlay | None,
        views: tuple[ResolvedResource, ...],
        extension_policy: _PolicyInput = None,
        previous: CatalogLock | None = None,
        transforms: tuple[object, ...] = (),
        transports: Mapping[Any, str] | None = None,
    ) -> CatalogLock:
        profile = target.profile
        if profile is None:
            formula = target.formula
            assert formula is not None
            if overlay is not None:
                raise CatalogConflict(
                    f"the overlay {overlay.overlay_id!r} targets {overlay.base_id}, "
                    f"got {formula.formula.id}"
                )
            return cls._record_formula(
                catalog,
                target,
                aliases,
                views,
                transforms=transforms,
                transports=transports,
                extension_policy=extension_policy,
            )
        if transforms:
            raise CatalogDefinitionError("a profile lock records no route transforms")
        if transports:
            raise CatalogDefinitionError("a profile lock records no route transports")
        locked_overlay = None
        scoped: ProfileRecord | ResolvedProfile = profile
        if overlay is not None:
            scoped = overlay.apply(profile)
            locked_overlay = _overlay_entry(overlay)
        rows = _profile_extensions(catalog, scoped, extension_policy)
        extensions = _extension_text(catalog, rows)
        locked_aliases = _read_aliases(_locked_aliases(catalog, aliases))
        locked_resources: dict[str, _Resource] = {}
        dependencies = _extension_dependencies(catalog, rows)
        for identity, view in _index_views(views).items():
            record = catalog.get(identity)
            if not isinstance(record, ResourceRecord):
                raise CatalogDefinitionError(
                    f"CatalogLock requires a resource record; {identity} is a {record.id.kind.value}"
                )
            if view.source_digest != record.sha256:
                raise CatalogConflict(
                    f"the resolved resource {identity} was verified against {view.source_digest}, "
                    f"the catalog records {record.sha256}"
                )
            locked_resources[identity] = _resource_entry(record, view)
        if previous is not None and previous._extensions:
            old_dependencies = _locked_extension_resources(catalog, previous._extensions)
            for identity in previous._resources:
                if identity not in locked_resources and identity not in old_dependencies:
                    record = catalog.get(identity)
                    assert isinstance(record, ResourceRecord)
                    locked_resources[identity] = _resource_entry(record, None)
        for record in dependencies:
            if isinstance(record, ResourceRecord) and str(record.id) not in locked_resources:
                locked_resources[str(record.id)] = _resource_entry(record, None)
        provenance = _provenance(profile)
        manifests = _contributing_manifests(
            catalog,
            (profile, *dependencies),
            locked_aliases,
            locked_resources,
            portable=bool(extensions),
        )
        return cls._new(
            _Profile(str(profile.id), _source_id(provenance, portable=bool(extensions))),
            locked_aliases,
            manifests,
            locked_overlay,
            locked_resources,
            extensions=extensions,
        )

    @classmethod
    def _record_formula(
        cls,
        catalog: Catalog,
        target: _Target,
        aliases: Iterable[str],
        views: tuple[ResolvedResource, ...],
        *,
        transforms: Iterable[object] = (),
        transports: Mapping[Any, str] | None = None,
        previous: CatalogLock | None = None,
        extension_policy: _PolicyInput = None,
    ) -> CatalogLock:
        resolved = target.formula
        assert resolved is not None
        selected = _route_transforms(catalog, resolved.formula, transforms)
        if not selected:
            raise CatalogDefinitionError("a formula lock requires the selected route transforms")
        selected_transports = _selected_transports(catalog, resolved, selected, transports)
        closure = _closure(
            catalog,
            resolved,
            extension_policy=extension_policy,
            transforms=selected,
            transports=selected_transports,
        )
        extensions = _extension_text(catalog, closure.extensions)
        indexed = _index_views(views)
        if previous is not None:
            current_resources = {str(record.id) for record in closure.resources}
            expected_views = (
                current_resources
                if not (extensions or previous._extensions)
                else (current_resources & indexed.keys())
            )
            _check_update_views(expected_views, indexed)
            dropped = previous._resources.keys() - current_resources
            aliases = tuple(key for key, value in previous._aliases.items() if value not in dropped)
        locked_aliases = _locked_aliases(catalog, aliases)
        locked_resources = _locked_resources(catalog, indexed, closure.resources)
        manifests = _contributing_manifests(
            catalog,
            (*closure.selections, *closure.records),
            locked_aliases,
            locked_resources,
            portable=bool(extensions),
        )
        return cls._new(
            None,
            locked_aliases,
            manifests,
            None,
            locked_resources,
            resolved.formula.id,
            tuple(str(record.id) for record in selected),
            tuple(str(record.id) for record in closure.records),
            {name: str(record.id) for name, record in resolved.resources.items()},
            extensions,
            {str(identity): transport for identity, transport in selected_transports.items()},
        )

    def verify(
        self,
        catalog: Catalog,
        *,
        overlay: ProfileOverlay | None = None,
        resources: Iterable[ResolvedResource] = (),
        extension_policy: _PolicyInput = None,
    ) -> tuple[LockChange, ...]:
        """Check the selected inputs and return informational changes.

        This method never rewrites the lock, reads a resource, or probes an
        installed tool. Supplied views are checked against the lock and their
        origin changes are reported. A formula lock is checked against the
        current catalog: its selection must still resolve, the exact locked
        transform sequence must still connect the formula and satisfy its
        guarantees, and the records and content it depends on must match the
        lock. Missing or changed edges fail closed; no other route is selected.
        Checks stop at the first normative mismatch. Pass the same
        ``extension_policy`` to verify its currently authorized behavior.

        :raises TypeError: An argument has an unsupported type.
        :raises CatalogLockError: A normative field no longer matches.
        :raises CatalogConflict: A contributing manifest identity is ambiguous.
        :raises CatalogDefinitionError: A locked formula no longer resolves.
        :raises KeyError: A supplied resource view's record is not locked.
        :raises ValueError: A view lacks its catalog record or repeats one.
        """
        changes, _ = self._verify(catalog, overlay, resources, extension_policy)
        return changes

    def _verify(
        self,
        catalog: Catalog,
        overlay: ProfileOverlay | None,
        resources: Iterable[ResolvedResource],
        extension_policy: _PolicyInput,
    ) -> tuple[tuple[LockChange, ...], _Target]:
        _check_catalog(catalog)
        _check_overlay(overlay)
        views = _views(resources)
        if self._formula is None:
            profile = self._check_profile(catalog)
            self._check_aliases(catalog)
            self._check_overlay(overlay)
            scoped = profile if overlay is None else overlay.apply(profile)
            try:
                rows = _profile_extensions(catalog, scoped, extension_policy)
            except CatalogDefinitionError as exc:
                if not self._extensions:
                    raise
                raise CatalogLockError(str(exc), pointer="/extensions") from exc
            self._check_extensions(catalog, rows)
            selected = (profile, *_extension_dependencies(catalog, rows))
            required = {str(record.id) for record in selected if isinstance(record, ResourceRecord)}
            if required - self._resources.keys():
                raise CatalogLockError(
                    "the lock does not record all extension resources", pointer="/resources"
                )
            target = _Target(profile, None)
        else:
            selected, target = self._check_formula(catalog, extension_policy)
            self._check_aliases(catalog)
            self._check_overlay(overlay)
        self._check_resource_records(catalog)
        changes = self._check_resource_views(views)
        changes.extend(self._check_manifests(catalog, selected))
        return _sorted_changes(changes), target

    def _check_profile(self, catalog: Catalog) -> ProfileRecord:
        profile = self._profile
        assert profile is not None
        identity, locked = profile
        record = catalog.records.get(CatalogId.parse(identity))
        if record is None:
            raise CatalogLockError(
                f"the locked profile {identity} is not in the catalog", pointer="/profile/id"
            )
        assert isinstance(record, ProfileRecord)
        current = _source_id(_provenance(record), portable=bool(self._extensions))
        _compare(
            locked,
            current,
            "/profile/manifest",
            f"the locked profile {identity} is now declared by {current}, the lock records {locked}",
        )
        return record

    def _selection(self, catalog: Catalog, record: FormulaRecord) -> ResolvedFormula:
        """Resolve the locked formula."""
        formula = self._formula
        assert formula is not None
        return resolve_formula(catalog, record)

    def _check_formula(
        self, catalog: Catalog, extension_policy: _PolicyInput
    ) -> tuple[tuple[CatalogRecord, ...], _Target]:
        """Check a formula selection and return the records it depends on."""
        formula = self._formula
        record = None if formula is None else catalog.records.get(formula)
        if record is None:
            raise CatalogLockError(
                f"the locked formula {formula} is not in the catalog",
                pointer="/records/formula",
            )
        assert isinstance(record, FormulaRecord)
        resolved = self._selection(catalog, record)
        selected: list[TransformRecord] = []
        for index, identity in enumerate(self._transforms):
            pointer = _pointer("/records/transforms", index)
            transform = catalog.records.get(CatalogId.parse(identity))
            if transform is None:
                raise CatalogLockError(
                    f"the locked transform {identity} is not in the catalog", pointer=pointer
                )
            selected.append(cast(TransformRecord, transform))
        try:
            transforms = _route_transforms(catalog, record, selected)
        except CatalogDefinitionError as exc:
            raise CatalogLockError(str(exc), pointer="/records/transforms") from exc
        try:
            rows = _closure_extensions(catalog, resolved, extension_policy)
        except CatalogDefinitionError as exc:
            if not self._extensions:
                raise
            raise CatalogLockError(str(exc), pointer="/extensions") from exc
        selected_transports: dict[CatalogId, str] = {}
        for transform in transforms:
            identity = str(transform.id)
            transport = self._transports[identity]
            try:
                _selected_mode(transform, transport)
            except CatalogDefinitionError as exc:
                raise CatalogLockError(
                    exc.message, pointer=_pointer("/records/transports", identity)
                ) from exc
            selected_transports[transform.id] = transport
        closure = _closure(
            catalog,
            resolved,
            extensions=rows,
            transforms=transforms,
            transports=selected_transports,
        )
        self._check_extensions(catalog, rows)
        for index, identity in enumerate(self._records):
            if catalog.records.get(CatalogId.parse(identity)) is None:
                raise CatalogLockError(
                    f"the locked record {identity} is not in the catalog",
                    pointer=_pointer("/records/dependencies", index),
                )
        refs_pointer = "/records/resource_refs"
        for name, locked in self._resource_refs.items():
            pointer = _pointer(refs_pointer, name)
            if name not in resolved.resources:
                raise CatalogLockError(
                    f"the formula {formula} no longer names the resource {name!r}",
                    pointer=pointer,
                )
            current = str(resolved.resources[name].id)
            _compare(
                locked,
                current,
                pointer,
                f"the formula resource {name!r} now resolves to {current}, "
                f"the lock records {locked}",
            )
        missing_refs = sorted(resolved.resources.keys() - self._resource_refs.keys())
        if missing_refs:
            name = missing_refs[0]
            raise CatalogLockError(
                f"the lock does not record the formula resource {name!r}",
                pointer=_pointer(refs_pointer, name),
            )
        current_records = {str(item.id) for item in closure.records}
        current_resources = {str(item.id) for item in closure.resources}
        added = sorted(current_records - set(self._records))
        if added:
            raise CatalogLockError(
                f"the formula selection now depends on the record {added[0]}, "
                "which the lock does not record",
                pointer="/records/dependencies",
            )
        removed = sorted(set(self._records) - current_records)
        if removed:
            first = removed[0]
            raise CatalogLockError(
                f"the locked record {first} no longer contributes to this selection",
                pointer=_pointer("/records/dependencies", self._records.index(first)),
            )
        added = sorted(current_resources - set(self._resources))
        if added:
            raise CatalogLockError(
                f"the formula selection now requires the resource {added[0]}, "
                "which the lock does not record",
                pointer="/resources",
            )
        removed = sorted(set(self._resources) - current_resources)
        if removed:
            raise CatalogLockError(
                f"the locked resource {removed[0]} no longer contributes to this selection",
                pointer=_pointer("/resources", removed[0]),
            )
        return (
            (*closure.selections, *closure.records),
            _Target(None, resolved, transforms),
        )

    def _check_extensions(self, catalog: Catalog, rows: tuple[ResolvedExtensions, ...]) -> None:
        _compare(
            self._extensions,
            _extension_text(catalog, rows),
            "/extensions",
            "the effective extension selection differs from the lock",
        )

    def _check_aliases(self, catalog: Catalog) -> None:
        for key, locked in self._aliases.items():
            pointer = _pointer("/aliases", key)
            current = catalog.aliases.get(key)
            if current is None:
                raise CatalogLockError(
                    f"the locked alias {key} is not in the catalog", pointer=pointer
                )
            _compare(
                locked,
                current,
                pointer,
                f"the alias {key} now resolves to {current}, the lock records {locked}",
            )
            if catalog.records.get(CatalogId.parse(current)) is None:
                raise CatalogLockError(
                    f"the locked alias {key} resolves to {current}, which is not in the catalog",
                    pointer=pointer,
                )

    def _check_overlay(self, overlay: ProfileOverlay | None) -> None:
        locked = self._overlay
        if locked is None:
            if overlay is not None:
                raise CatalogLockError(
                    "the lock records no overlay; CatalogLock.update() must run before verifying "
                    f"with the overlay {overlay.overlay_id!r}",
                    pointer="/overlay",
                )
            return
        if overlay is None:
            raise CatalogLockError(
                f"the lock records the overlay {locked.overlay_id!r}; pass that overlay to verify",
                pointer="/overlay",
            )
        _compare(
            locked.overlay_id,
            overlay.overlay_id,
            "/overlay/overlay_id",
            f"the lock records the overlay {locked.overlay_id!r}, got {overlay.overlay_id!r}",
        )
        base = str(overlay.base_id)
        _compare(
            locked.base_profile_id,
            base,
            "/overlay/base_profile_id",
            f"the overlay {locked.overlay_id!r} targets {base}, "
            f"the lock records {locked.base_profile_id}",
        )
        digest = overlay.sha256
        _compare(
            locked.sha256,
            digest,
            "/overlay/sha256",
            f"the overlay {locked.overlay_id!r} changed: the lock records {locked.sha256}, "
            f"the overlay has {digest}",
        )

    def _check_resource_records(self, catalog: Catalog) -> None:
        for identity, locked in self._resources.items():
            pointer = _pointer("/resources", identity)
            record = catalog.records.get(CatalogId.parse(identity))
            if record is None:
                raise CatalogLockError(
                    f"the locked resource {identity} is not in the catalog", pointer=pointer
                )
            assert isinstance(record, ResourceRecord)
            for name, before, after in (
                ("url", locked.url, record.url),
                ("path", locked.path, record.path),
            ):
                _compare(
                    before,
                    after,
                    _pointer(pointer, name),
                    f"the resource {identity} is now declared at {after!r}, "
                    f"the lock records {before!r}",
                )
            _compare(
                locked.sha256,
                record.sha256,
                f"{pointer}/sha256",
                f"the resource {identity} now expects {record.sha256}, "
                f"the lock records {locked.sha256}",
            )
            _compare_archive_entry(identity, pointer, locked.archive_entry, record.archive_entry)
            if record.entry_sha256 is not None:
                _compare(
                    locked.member_sha256,
                    record.entry_sha256,
                    f"{pointer}/member_sha256",
                    f"the resource {identity} now expects {record.entry_sha256}, "
                    f"the lock records {locked.member_sha256}",
                )

    def _check_resource_views(self, views: tuple[ResolvedResource, ...]) -> list[LockChange]:
        changes = []
        for identity, view in sorted(_index_views(views).items()):
            locked = self._resources[identity]
            pointer = _pointer("/resources", identity)
            _compare_archive_entry(identity, pointer, locked.archive_entry, view.archive_entry)
            _compare(
                locked.sha256,
                view.source_digest,
                f"{pointer}/sha256",
                f"the resource {identity} resolves to the source digest {view.source_digest}, "
                f"the lock records {locked.sha256}",
            )
            _check_member_digest(identity, locked, view)
            origins = _origins(view)
            if locked.origins != origins:
                changes.append(
                    LockChange(
                        f"{pointer}/origins",
                        "changed",
                        _compact_json(locked.origins),
                        _compact_json(origins),
                    )
                )
        return changes

    def _check_manifests(
        self, catalog: Catalog, selected: tuple[CatalogRecord, ...]
    ) -> list[LockChange]:
        manifests = _contributing_manifests(
            catalog, selected, self._aliases, self._resources, portable=bool(self._extensions)
        )
        changes = []
        for key, locked in self._manifests.items():
            pointer = _pointer("/manifests", key)
            current = manifests.get(key)
            if current is None:
                raise CatalogLockError(
                    f"the locked manifest {key} no longer contributes to this selection",
                    pointer=pointer,
                )
            for name, before, after in (
                ("manifest_id", locked.manifest_id, current.manifest_id),
                ("manifest_revision", locked.manifest_revision, current.manifest_revision),
                ("sha256", locked.sha256, current.sha256),
            ):
                _compare(
                    before,
                    after,
                    _pointer(pointer, name),
                    f"the manifest {key} changed: the lock records {before}, the catalog has {after}",
                )
            if locked.distribution_version != current.distribution_version:
                changes.append(
                    LockChange(
                        f"{pointer}/distribution_version",
                        "changed",
                        locked.distribution_version,
                        current.distribution_version,
                    )
                )
        if self._formula is not None or self._extensions:
            # Every manifest that contributes to a formula or extension selection must be locked.
            unlisted = sorted(manifests.keys() - self._manifests.keys())
            if unlisted:
                raise CatalogLockError(
                    f"the manifest {unlisted[0]} contributes to this selection but is not locked",
                    pointer="/manifests",
                )
        return changes

    def resolve(
        self,
        catalog: Catalog,
        *,
        overlay: ProfileOverlay | None = None,
        policy: CatalogResourcePolicy | None = None,
        extension_policy: _PolicyInput = None,
    ) -> LockedResolution:
        """Verify the lock and resolve exactly its selection offline.

        If resources are locked, ``policy`` must belong to ``catalog``. Each
        read is a standalone schema read. Policy refusals, unavailable
        resources and content verification errors propagate unchanged. A
        profile lock resolves its profile; a formula lock resolves its formula
        and pinned transforms without probing any installed tool.
        ``extension_policy`` must reproduce the extension evidence recorded by
        the lock; it never grants supplier execution.

        :raises CatalogLockError: The lock or a read member digest does not match.
        :raises TypeError: An argument has an unsupported type.
        :raises ValueError: A required policy is absent or belongs to another catalog.
        """
        _, target = self._verify(catalog, overlay, (), extension_policy)
        if policy is not None and not isinstance(policy, CatalogResourcePolicy):
            raise TypeError("policy must be a CatalogResourcePolicy or None")
        applied_overlay = None
        if target.profile is not None and overlay is not None:
            applied_overlay = overlay.apply(target.profile)
        aliases = {key: CatalogId.parse(catalog.aliases[key]) for key in self._aliases}
        resources: tuple[ResolvedResource, ...] = ()
        if self._resources:
            if policy is None:
                raise ValueError(
                    f"the lock holds {len(self._resources)} resource(s); resolve() needs the "
                    "CatalogResourcePolicy of this catalog to read them"
                )
            if policy.catalog is not catalog:
                raise ValueError("policy.catalog is not the catalog being resolved")
            resources = self._read_resources(policy)
        result = object.__new__(LockedResolution)
        object.__setattr__(result, "profile", target.profile)
        object.__setattr__(result, "overlay", applied_overlay)
        object.__setattr__(result, "aliases", MappingProxyType(aliases))
        object.__setattr__(result, "resources", resources)
        object.__setattr__(result, "formula", target.formula)
        object.__setattr__(result, "transforms", target.transforms)
        object.__setattr__(result, "transports", self._transports)
        return result

    def _read_resources(self, policy: CatalogResourcePolicy) -> tuple[ResolvedResource, ...]:
        underlying = policy.policy
        scope = (
            underlying._standalone_reads()
            if isinstance(underlying, RemoteResourcePolicy)
            else nullcontext()
        )
        views = []
        with scope:
            for identity, locked in self._resources.items():
                record = policy.catalog.get(identity)
                assert isinstance(record, ResourceRecord)
                view = _resolve_record(
                    policy, record, base=None, purpose="schema", refresh=False, allow_network=False
                )
                assert view.archive_entry == locked.archive_entry
                _check_member_digest(identity, locked, view)
                views.append(view)
        return tuple(views)

    def update(
        self,
        catalog: Catalog,
        *,
        overlay: ProfileOverlay | None = None,
        resources: Iterable[ResolvedResource] = (),
        extension_policy: _PolicyInput = None,
    ) -> LockUpdate:
        """Re-record the same selection and list its leaf changes.

        Supply the same overlay ID and current resource views. The lock keeps
        its resource IDs. A formula lock keeps its formula and exact ordered
        transforms. ``extension_policy`` may change extension evidence and
        pinned dependencies; supplied verified views are retained and only
        obsolete extension dependency pins are pruned. Update preserves the
        original lock and refreshes informational fields in the returned lock.

        :raises ValueError: The overlay or resource selection differs.
        :raises TypeError: An argument has an unsupported type.
        :raises KeyError: A selected record, alias or alias target is absent.
        :raises CatalogDefinitionError: An extension selection is invalid or incompatible.
        :raises CatalogConflict: The overlay, resource pin or manifest evidence conflicts.
        """
        _check_catalog(catalog)
        _check_overlay(overlay)
        views = _views(resources)
        locked_name = None if self._overlay is None else self._overlay.overlay_id
        current_name = None if overlay is None else overlay.overlay_id
        if locked_name != current_name:
            raise ValueError(
                f"update() keeps the locked selection; expected overlay {locked_name!r}, "
                f"got {current_name!r}; use CatalogLock.create()"
            )
        formula = self._formula
        if formula is None:
            if not self._extensions:
                _check_update_views(self._resources.keys(), _index_views(views))
            locked = self._profile
            assert locked is not None
            target = select_lock(catalog, locked.id)
            lock = self._record_selection(
                catalog,
                target,
                self._aliases,
                overlay,
                views,
                extension_policy,
                previous=self if self._extensions else None,
            )
        else:
            target = select_lock(catalog, formula)
            lock = self._record_formula(
                catalog,
                target,
                self._aliases,
                views,
                transforms=self._transforms,
                transports=dict(self._transports),
                previous=self,
                extension_policy=extension_policy,
            )
        changes = _document_changes(self._document(), lock._document())
        result = object.__new__(LockUpdate)
        object.__setattr__(result, "lock", lock)
        object.__setattr__(result, "changes", changes)
        return result


def _pointer(parent: str, key: str | int) -> str:
    return f"{parent}/{str(key).replace('~', '~0').replace('/', '~1')}"


@dataclass(slots=True)
class _ObjectPairs:
    pairs: list[tuple[str, object]]


def _reject_constant(constant: str) -> None:
    raise CatalogLockError(f"the lock document contains {constant}", pointer="")


def _unpack_object(pairs: _ObjectPairs, pointer: str) -> dict[str, object]:
    # The JSON hook runs bottom-up and has no access to parent keys or array
    # indices. Keep the pairs until their absolute pointers are available.
    result: dict[str, object] = {}
    for key, value in pairs.pairs:
        child = _pointer(pointer, key)
        if key in result:
            raise CatalogLockError(
                f"the object declares the duplicate key {key!r} more than once",
                pointer=child if pointer else "",
            )
        result[key] = _unpack_value(value, child)
    return result


def _unpack_value(value: object, pointer: str) -> object:
    if isinstance(value, _ObjectPairs):
        return _unpack_object(value, pointer)
    if isinstance(value, list):
        return [_unpack_value(item, _pointer(pointer, index)) for index, item in enumerate(value)]
    return value


def _read_json(text: str) -> dict[str, object]:
    try:
        raw = json.loads(text, object_pairs_hook=_ObjectPairs, parse_constant=_reject_constant)
        if not isinstance(raw, _ObjectPairs):
            raise CatalogLockError("the lock document must be a JSON object", pointer="")
        return _unpack_object(raw, "")
    except ValueError as exc:
        raise CatalogLockError(f"the lock document is not valid JSON: {exc}", pointer="") from exc
    except RecursionError as exc:
        raise CatalogLockError("the lock document is nested too deeply", pointer="") from exc


def _check_keys(data: dict[str, object], keys: tuple[str, ...], pointer: str) -> None:
    unknown = sorted(data.keys() - keys)
    if unknown:
        key = unknown[0]
        raise CatalogLockError(f"unknown lock key {key!r}", pointer=_pointer(pointer, key))
    missing = sorted(set(keys) - data.keys())
    if missing:
        key = missing[0]
        raise CatalogLockError(f"missing lock key {key!r}", pointer=_pointer(pointer, key))


def _object(value: object, pointer: str, keys: tuple[str, ...] | None = None) -> dict[str, object]:
    if not isinstance(value, dict):
        raise CatalogLockError("expected a JSON object", pointer=pointer)
    if keys is not None:
        _check_keys(value, keys, pointer)
    return value


def _string(value: object, pointer: str, label: str) -> str:
    if not isinstance(value, str):
        raise CatalogLockError(f"{label} must be a string", pointer=pointer)
    return value


def _nonblank(value: object, pointer: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogLockError(f"{label} must be a nonblank string", pointer=pointer)
    return value


def _catalog_id(value: object, pointer: str, kind: CatalogKind | None = None) -> CatalogId:
    text = _string(value, pointer, "value")
    try:
        identity = CatalogId.parse(text)
    except CatalogIdentityError as exc:
        raise CatalogLockError(exc.message, pointer=pointer) from exc
    if kind is not None and identity.kind is not kind:
        messages = {
            CatalogKind.PROFILE: "the locked selection must be a profile",
            CatalogKind.RESOURCE: "locked resources must be resource records",
            CatalogKind.FORMULA: "the locked formula must be a formula record",
            CatalogKind.TRANSFORM: "the locked transforms must be transform records",
            CatalogKind.SCHEMA: "the locked extension target must be a schema",
            CatalogKind.REQUIREMENT: "the locked extension requirement must be a requirement record",
        }
        raise CatalogLockError(
            f"{messages[kind]}; {text!r} is a {identity.kind.value}", pointer=pointer
        )
    return identity


def _identity_token(value: object, pointer: str, label: str) -> str:
    try:
        return _token(_string(value, pointer, label), label)
    except CatalogIdentityError as exc:
        raise CatalogLockError(exc.message, pointer=pointer) from exc


def _read_text_field(
    data: dict[str, object], pointer: str, key: str, validate: Callable[[str], str]
) -> str:
    path = _pointer(pointer, key)
    value = _string(data[key], path, key)
    try:
        return validate(value)
    except CatalogDefinitionError as exc:
        raise CatalogLockError(exc.message, pointer=path) from exc


def _digest(data: dict[str, object], pointer: str, key: str = "sha256") -> str:
    return _read_text_field(data, pointer, key, lambda value: _sha256(value, key))


def _read_profile(value: object) -> _Profile:
    data = _object(value, "/profile", _Profile._fields)
    identity = _catalog_id(data["id"], "/profile/id", CatalogKind.PROFILE)
    return _Profile(str(identity), _nonblank(data["manifest"], "/profile/manifest", "manifest"))


def _read_aliases(value: object) -> dict[str, str]:
    data = _object(value, "/aliases")
    aliases = {}
    for key in sorted(data):
        pointer = _pointer("/aliases", key)
        try:
            ref = CatalogRef.parse(key)
        except CatalogIdentityError as exc:
            raise CatalogLockError(exc.message, pointer=pointer) from exc
        if ref.revision is not None:
            raise CatalogLockError("the locked alias key must be unversioned", pointer=pointer)
        target = _catalog_id(data[key], pointer)
        if target.namespace != ref.namespace or target.kind != ref.kind:
            raise CatalogLockError(
                f"the locked alias {key} and target {target} must have the same namespace and kind",
                pointer=pointer,
            )
        aliases[key] = str(target)
    return aliases


def _read_manifests(value: object, profile: _Profile | None) -> dict[str, _Manifest]:
    data = _object(value, "/manifests")
    if profile is not None and profile.manifest not in data:
        raise CatalogLockError(
            f"the locked profile's manifest {profile.manifest!r} is not listed",
            pointer="/profile/manifest",
        )
    return {
        key: _read_manifest(data[key], _pointer("/manifests", key), key) for key in sorted(data)
    }


def _read_manifest(value: object, pointer: str, identity: str) -> _Manifest:
    data = _object(value, pointer, _Manifest._fields)
    manifest_id = _read_text_field(
        data, pointer, "manifest_id", lambda item: _manifest_id(item, ())
    )
    source = _nonblank(data["source_id"], f"{pointer}/source_id", "source_id")
    if source != identity:
        raise CatalogLockError(
            f"the manifest key {identity!r} does not match its source identity {source!r}",
            pointer=pointer,
        )
    distribution = _optional_text(data, pointer, "distribution")
    entry = _optional_text(data, pointer, "entry_point")
    path = _optional_text(data, pointer, "manifest_path")
    if distribution is not None and entry is not None and path is not None:
        expected = f"installed:{distribution}:{entry}:{manifest_id}"
        if source != expected:
            raise CatalogLockError(
                f"the manifest key {identity!r} does not match its source identity {expected!r}",
                pointer=pointer,
            )
    version = _optional_text(data, pointer, "distribution_version")
    revision = _identity_token(
        data["manifest_revision"], f"{pointer}/manifest_revision", "manifest_revision"
    )
    return _Manifest(
        distribution, version, entry, manifest_id, path, revision, _digest(data, pointer), source
    )


def _optional_text(data: dict[str, object], pointer: str, key: str) -> str | None:
    value = data[key]
    return None if value is None else _nonblank(value, _pointer(pointer, key), key)


def _read_overlay(value: object, profile: _Profile) -> _Overlay | None:
    if value is None:
        return None
    data = _object(value, "/overlay", _Overlay._fields)
    name = _identity_token(data["overlay_id"], "/overlay/overlay_id", "overlay_id")
    base = str(
        _catalog_id(data["base_profile_id"], "/overlay/base_profile_id", CatalogKind.PROFILE)
    )
    if base != profile.id:
        raise CatalogLockError(
            f"the locked overlay targets {base}, but the locked profile is {profile.id}",
            pointer="/overlay/base_profile_id",
        )
    return _Overlay(name, base, _digest(data, "/overlay"))


def _read_resources(value: object) -> dict[str, _Resource]:
    data = _object(value, "/resources")
    resources = {}
    for key in sorted(data):
        pointer = _pointer("/resources", key)
        _catalog_id(key, pointer, CatalogKind.RESOURCE)
        resources[key] = _read_resource(data[key], pointer)
    return resources


def _read_resource(value: object, pointer: str) -> _Resource:
    data = _object(value, pointer, _Resource._fields)
    path = url = None
    if data["url"] is None:
        if data["path"] is None:
            raise CatalogLockError("the resource needs a url or path", pointer=f"{pointer}/url")
        path = _read_text_field(data, pointer, "path", _resource_path)
    else:
        if data["path"] is not None:
            raise CatalogLockError(
                "the resource cannot declare both url and path", pointer=f"{pointer}/path"
            )
        url = _read_text_field(data, pointer, "url", _resource_url)
    digest = _digest(data, pointer)
    entry = None
    if data["archive_entry"] is not None:
        entry = _read_text_field(data, pointer, "archive_entry", validate_archive_entry)
    member = data["member_sha256"]
    if entry is None and member is not None:
        raise CatalogLockError(
            "member_sha256 requires an archive_entry",
            pointer=f"{pointer}/member_sha256",
        )
    member_sha256 = None if member is None else _digest(data, pointer, "member_sha256")
    return _Resource(
        entry,
        member_sha256,
        _read_origins(data["origins"], f"{pointer}/origins"),
        path,
        digest,
        url,
    )


def _read_origins(value: object, pointer: str) -> _Origins:
    if not isinstance(value, list):
        raise CatalogLockError("origins must be an array", pointer=pointer)
    chains = []
    for index, chain in enumerate(value):
        path = _pointer(pointer, index)
        if not isinstance(chain, list) or not chain:
            raise CatalogLockError("an origin chain must be a non-empty array", pointer=path)
        urls = []
        for offset, url in enumerate(chain):
            if not isinstance(url, str) or not url:
                raise CatalogLockError(
                    "an origin URL must be a non-empty string", pointer=_pointer(path, offset)
                )
            urls.append(url)
        chains.append(tuple(urls))
    return tuple(chains)


def _read_records(
    value: object,
) -> tuple[CatalogId | None, tuple[str, ...], tuple[str, ...], dict[str, str], dict[str, str]]:
    """Read the records section of a version-1 lock."""
    data = _object(value, "/records", _RECORD_KEYS)
    raw_formula = data["formula"]
    formula = None
    if raw_formula is not None:
        formula = _catalog_id(raw_formula, "/records/formula", CatalogKind.FORMULA)
    transforms = _read_transforms(data["transforms"], formula)
    dependencies = _read_dependencies(data["dependencies"], formula)
    refs = _read_resource_refs(data["resource_refs"])
    transports = _read_transports(data["transports"])
    return formula, transforms, dependencies, refs, transports


def _read_transports(value: object) -> dict[str, str]:
    data = _object(value, "/records/transports")
    transports: dict[str, str] = {}
    for identity in sorted(data):
        pointer = _pointer("/records/transports", identity)
        transform = _catalog_id(identity, pointer, CatalogKind.TRANSFORM)
        transport = _string(data[identity], pointer, "transport")
        if transport not in _TRANSPORTS:
            raise CatalogLockError(
                f"transport must be one of {', '.join(_TRANSPORTS)}", pointer=pointer
            )
        transports[str(transform)] = transport
    return transports


def _check_transport_keys(transforms: tuple[str, ...], transports: Mapping[str, str]) -> None:
    locked = set(transforms)
    for identity in transforms:
        if identity not in transports:
            raise CatalogLockError(
                f"the lock does not record a transport for transform {identity}",
                pointer="/records/transports",
            )
    extra = sorted(set(transports) - locked)
    if extra:
        raise CatalogLockError(
            f"the locked transport names transform {extra[0]}, which is not a selected transform",
            pointer=_pointer("/records/transports", extra[0]),
        )


def _read_transforms(value: object, formula: CatalogId | None) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise CatalogLockError("transforms must be an array", pointer="/records/transforms")
    transforms: list[str] = []
    for index, item in enumerate(value):
        pointer = _pointer("/records/transforms", index)
        identity = _catalog_id(item, pointer, CatalogKind.TRANSFORM)
        if str(identity) in transforms:
            raise CatalogLockError(
                f"the locked transforms list repeats {identity}", pointer=pointer
            )
        transforms.append(str(identity))
    if formula is None and transforms:
        raise CatalogLockError(
            "a profile lock records no route transforms", pointer="/records/transforms"
        )
    return tuple(transforms)


def _read_dependencies(value: object, formula: CatalogId | None) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise CatalogLockError("dependencies must be an array", pointer="/records/dependencies")
    records: set[str] = set()
    for index, item in enumerate(value):
        pointer = _pointer("/records/dependencies", index)
        identity = _catalog_id(item, pointer)
        if identity == formula:
            raise CatalogLockError(
                f"the locked dependencies list must not repeat {identity}; it has its own field",
                pointer=pointer,
            )
        if str(identity) in records:
            raise CatalogLockError(
                f"the locked dependencies list repeats {identity}", pointer=pointer
            )
        records.add(str(identity))
    return tuple(sorted(records))


def _read_resource_refs(value: object) -> dict[str, str]:
    data = _object(value, "/records/resource_refs")
    refs = {}
    for name in sorted(data):
        pointer = _pointer("/records/resource_refs", name)
        _nonblank(name, pointer, "resource name")
        refs[name] = str(_catalog_id(data[name], pointer, CatalogKind.RESOURCE))
    return refs


def _canonical_extensions(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _extension_array(value: object, pointer: str) -> list[object]:
    if not isinstance(value, list):
        raise CatalogLockError("expected an extension array", pointer=pointer)
    return value


def _read_extensions(value: object) -> str:
    rows = _extension_array(value, "/extensions")
    if not rows:
        raise CatalogLockError("the lock needs extension evidence", pointer="/extensions")
    scopes: set[tuple[str, str, tuple[str, ...]]] = set()
    for index, raw in enumerate(rows):
        pointer = _pointer("/extensions", index)
        row = _object(raw, pointer, _EXTENSION_KEYS)
        for name in ("target", "binding", "action", "operations_mode", "validation_mode"):
            _nonblank(row[name], _pointer(pointer, name), name)
        _catalog_id(row["target"], _pointer(pointer, "target"), CatalogKind.SCHEMA)
        if row["binding"] not in ("xsd", "rng", "json"):
            raise CatalogLockError("invalid extension binding", pointer=f"{pointer}/binding")
        for name, choices in (
            ("operations_mode", ("off", "auto", "selected")),
            ("validation_mode", ("off", "report", "enforce")),
        ):
            if row[name] not in choices:
                raise CatalogLockError("invalid extension mode", pointer=_pointer(pointer, name))
        if row["overlay_sha256"] is not None:
            _digest(row, pointer, "overlay_sha256")
        for name in (
            "owners",
            "operations",
            "rules",
            "required_operations",
            "required_rules",
            "exclude",
        ):
            path = _pointer(pointer, name)
            values = _extension_array(row[name], path)
            for position, item in enumerate(values):
                _nonblank(item, _pointer(path, position), name)
                if name == "owners":
                    _catalog_id(item, _pointer(path, position))
                if item in values[:position]:
                    raise CatalogLockError(
                        f"duplicate {name} entry {item!r}", pointer=_pointer(path, position)
                    )
        scope: tuple[str, str, tuple[str, ...]] = (
            cast(str, row["target"]),
            cast(str, row["action"]),
            tuple(cast(list[str], row["owners"])),
        )
        if scope in scopes:
            raise CatalogLockError("duplicate extension selection", pointer=pointer)
        scopes.add(scope)
        manifests = _object(row["manifests"], f"{pointer}/manifests")
        for identity, manifest in manifests.items():
            _read_manifest(manifest, _pointer(f"{pointer}/manifests", identity), identity)
        for identity, source in _object(row["overrides"], f"{pointer}/overrides").items():
            path = _pointer(f"{pointer}/overrides", identity)
            _catalog_id(identity, path)
            if not isinstance(source, str) or source not in manifests:
                raise CatalogLockError("override needs a contributing manifest", pointer=path)
        collection_keys: set[str] = set()
        for position, raw_collection in enumerate(
            _extension_array(row["collections"], f"{pointer}/collections")
        ):
            path = f"{pointer}/collections/{position}"
            collection = _object(raw_collection, path, _COLLECTION_KEYS)
            _digest(collection, path, "inventory_sha256")
            key = _nonblank(collection["key"], f"{path}/key", "key")
            origin, separator, revision = key.rpartition("@")
            _identity_token(revision, f"{path}/key", "revision")
            namespace, colon, name = origin.partition(":")
            if (
                not separator
                or not colon
                or not namespace
                or not name
                or ":" in name
                or "@" in origin
                or any(character.isspace() for character in key)
            ):
                raise CatalogLockError("invalid extension collection key", pointer=f"{path}/key")
            if key in collection_keys:
                raise CatalogLockError("duplicate extension collection key", pointer=f"{path}/key")
            collection_keys.add(key)
            for name in ("supplier", "implementation_revision"):
                _nonblank(collection[name], _pointer(path, name), name)
            _optional_text(collection, path, "entry_point")
            manifest = collection["manifest"]
            if not isinstance(manifest, str) or manifest not in manifests:
                raise CatalogLockError("unknown supplier manifest", pointer=f"{path}/manifest")
            for offset, requirement in enumerate(
                _extension_array(collection["requirements"], f"{path}/requirements")
            ):
                _catalog_id(requirement, f"{path}/requirements/{offset}", CatalogKind.REQUIREMENT)
    return _canonical_extensions(rows)


def _check_catalog(catalog: Catalog) -> None:
    if not isinstance(catalog, Catalog):
        raise TypeError("catalog must be a Catalog")


def _check_overlay(overlay: ProfileOverlay | None) -> None:
    if overlay is not None and not isinstance(overlay, ProfileOverlay):
        raise TypeError("overlay must be a ProfileOverlay or None")


def _snapshot(values: Iterable[_T], item: type[_T], label: str) -> tuple[_T, ...]:
    message = f"{label} must be an iterable of {item.__name__}"
    if isinstance(values, (str, bytes, bytearray, Mapping)):
        raise TypeError(message)
    try:
        return tuple(values)
    except TypeError as exc:
        raise TypeError(message) from exc


def _alias_keys(values: Iterable[str]) -> tuple[str, ...]:
    keys = _snapshot(values, str, "aliases")
    for index, key in enumerate(keys):
        if not isinstance(key, str):
            raise TypeError(f"aliases[{index}] must be a str")
    return keys


def _selected_transports(
    catalog: Catalog,
    resolved: ResolvedFormula,
    selected: tuple[TransformRecord, ...],
    transports: Mapping[Any, str] | None,
) -> dict[CatalogId, str]:
    if transports is not None:
        if not isinstance(transports, Mapping):
            raise TypeError("transports must be a mapping or None")
        selected_by_id = {record.id: record for record in selected}
        chosen: dict[CatalogId, str] = {}
        for key, value in transports.items():
            record = _route_transform(catalog, key)
            if record.id not in selected_by_id:
                raise ValueError(
                    f"transport selection names transform {record.id} outside the selected route"
                )
            if not isinstance(value, str):
                raise TypeError("transport values must be strings")
            _selected_mode(record, value)
            chosen[record.id] = value
        missing = sorted(str(identity) for identity in selected_by_id if identity not in chosen)
        if missing:
            raise ValueError(
                f"transports must select a mode for every route transform; missing {missing[0]}"
            )
        return chosen
    if all(len(record.modes) == 1 for record in selected):
        return {record.id: record.modes[0].transport for record in selected}
    from tempfile import TemporaryDirectory

    from pyxsd.catalog.cache import ResourceCache
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.pipeline._formula_setup import _RouteInspection, _select_transport

    with TemporaryDirectory(prefix="pyxsd-lock-") as root:
        store = VerifiedResourceStore(ResourceCache(root))
        policy = CatalogResourcePolicy(
            catalog,
            RemoteResourcePolicy(),
            store=store,
            fetch_mode=FetchMode.OFFLINE,
        )
        inspection = _RouteInspection(policy)
        return {
            record.id: _select_transport(
                record,
                (),
                inspection,
                owner=resolved.formula.id,
                trusted=True,
            )[0]
            for record in selected
        }


def _transform_argument(values: Iterable[object]) -> tuple[object, ...]:
    if isinstance(values, (str, bytes, bytearray, Mapping)):
        raise TypeError("transforms must be an iterable of transform selections")
    try:
        return tuple(values)
    except TypeError as exc:
        raise TypeError("transforms must be an iterable of transform selections") from exc


def _views(values: Iterable[ResolvedResource]) -> tuple[ResolvedResource, ...]:
    views = _snapshot(values, ResolvedResource, "resources")
    for index, view in enumerate(views):
        if type(view) is not ResolvedResource:
            raise TypeError(f"resources[{index}] must be a ResolvedResource")
    return views


def _index_views(views: tuple[ResolvedResource, ...]) -> dict[str, ResolvedResource]:
    entries: dict[str, ResolvedResource] = {}
    for view in views:
        if view.record_id is None:
            raise ValueError(
                f"the resolved resource {view.source!r} has no catalog record; "
                "lock a record that declares archive_entry"
            )
        identity = str(view.record_id)
        if identity in entries:
            raise ValueError(f"resource {identity} is given twice")
        entries[identity] = view
    return entries


def _check_update_views(expected: Set[str], indexed: Mapping[str, ResolvedResource]) -> None:
    missing = sorted(expected - indexed.keys())
    if missing:
        raise ValueError(f"update() needs the current resolution of the resource {missing[0]}")
    extra = sorted(indexed.keys() - expected)
    if extra:
        raise ValueError(
            f"update() keeps the locked selection; the resource {extra[0]} is not locked"
        )


def _selected(
    catalog: Catalog,
    selection: _Selection,
    kinds: tuple[type[CatalogRecord], ...],
    requirement: str,
) -> CatalogRecord:
    """Return the catalog's own record a selection names, requiring its kind.

    ``requirement`` names the accepted records with their article.
    """
    if isinstance(selection, _SELECTION_RECORDS):
        if catalog.get(selection.id) is not selection:
            raise KeyError(str(selection.id))
        record: CatalogRecord = selection
    else:
        record = catalog.get(selection)
    if not isinstance(record, kinds):
        raise CatalogDefinitionError(
            f"CatalogLock requires {requirement} record; {record.id} is a {record.id.kind.value}"
        )
    return record


def select_lock(catalog: Catalog, selection: _Selection) -> _Target:
    """Resolve the records a lock selection names.

    ``selection`` is a profile or a formula, by full catalog ID or as the
    catalog's own record. A formula is resolved through
    :func:`~pyxsd.catalog.resolve_formula`. :meth:`CatalogLock.create` and
    :meth:`CatalogLock.update` resolve selections here, and the CLI and the
    MCP lock tool call this before recording, so every surface reports the
    same diagnostics for the same selection. Nothing is read or probed.

    :raises TypeError: ``catalog`` or ``selection`` has an unsupported type.
    :raises KeyError: A selected record is absent, or is a copy of one.
    :raises CatalogIdentityError: A reference is malformed.
    :raises CatalogDefinitionError: A selection has the wrong kind, or the
        formula does not resolve.
    """
    _check_catalog(catalog)
    record = _selected(catalog, selection, (ProfileRecord, FormulaRecord), "a profile or formula")
    if isinstance(record, ProfileRecord):
        return _Target(record, None)
    assert isinstance(record, FormulaRecord)
    resolved = resolve_formula(catalog, record)
    return _Target(None, resolved)


def _locked_aliases(catalog: Catalog, aliases: Iterable[str]) -> dict[str, str]:
    locked: dict[str, str] = {}
    for key in sorted(set(aliases)):
        target = catalog.aliases[key]
        catalog.get(CatalogId.parse(target))
        locked[key] = target
    return locked


def _resource_entry(record: ResourceRecord, view: ResolvedResource | None) -> _Resource:
    """Build the evidence of one locked resource from its record and any view."""
    if view is None:
        return _Resource(
            record.archive_entry, record.entry_sha256, (), record.path, record.sha256, record.url
        )
    return _Resource(
        view.archive_entry,
        view.digest if view.archive_entry is not None else None,
        _origins(view) if record.url is not None else (),
        record.path,
        record.sha256,
        record.url,
    )


def _locked_resources(
    catalog: Catalog,
    indexed: dict[str, ResolvedResource],
    records: Iterable[ResourceRecord],
) -> dict[str, _Resource]:
    """Record the content of a formula selection from its records and any views."""
    locked: dict[str, _Resource] = {}
    for record in records:
        identity = str(record.id)
        view = indexed.pop(identity, None)
        if view is not None and view.source_digest != record.sha256:
            raise CatalogConflict(
                f"the resolved resource {identity} was verified against {view.source_digest}, "
                f"the catalog records {record.sha256}"
            )
        locked[identity] = _resource_entry(record, view)
    for identity in sorted(indexed):
        extra = catalog.get(CatalogId.parse(identity))
        if not isinstance(extra, ResourceRecord):
            raise CatalogDefinitionError(
                f"CatalogLock requires a resource record; {identity} is a {extra.id.kind.value}"
            )
        raise ValueError(f"the resource {identity} is not part of the locked formula selection")
    return locked


def _overlay_entry(overlay: ProfileOverlay) -> _Overlay:
    return _Overlay(overlay.overlay_id, str(overlay.base_id), overlay.sha256)


def _provenance(record: CatalogRecord) -> ManifestProvenance:
    provenance = record.provenance
    assert provenance is not None
    return provenance


def _provenance_order(provenance: ManifestProvenance) -> tuple[str, ...]:
    package = provenance.package
    return (
        provenance.source_id,
        provenance.manifest_id,
        provenance.manifest_revision,
        provenance.sha256,
        provenance.distribution or "",
        provenance.distribution_version or "",
        provenance.entry_point or "",
        provenance.manifest_path or "",
        str(provenance.base_directory or ""),
        "" if package is None else f"{package.anchor}|{package.directory}",
    )


def _source_id(provenance: ManifestProvenance, *, portable: bool) -> str:
    source = provenance.source_id
    if portable and provenance.base_directory is not None:
        return f"file:{Path(source).name}"
    return source


def _manifest_entry(provenance: ManifestProvenance, *, portable: bool = False) -> _Manifest:
    return _Manifest(
        provenance.distribution,
        provenance.distribution_version,
        provenance.entry_point,
        provenance.manifest_id,
        provenance.manifest_path,
        provenance.manifest_revision,
        provenance.sha256,
        _source_id(provenance, portable=portable),
    )


def _contributing_manifests(
    catalog: Catalog,
    records: Iterable[CatalogRecord],
    aliases: Mapping[str, str],
    resources: Mapping[str, _Resource],
    *,
    portable: bool = False,
    additional: Iterable[ManifestProvenance] = (),
) -> dict[str, _Manifest]:
    provenances = {*additional, *(_provenance(record) for record in records)}
    for key, target in aliases.items():
        provenances.update(catalog._lock_evidence.aliases.get(key, ()))
        provenances.add(_provenance(catalog.records[CatalogId.parse(target)]))
    for identity in resources:
        provenances.add(_provenance(catalog.records[CatalogId.parse(identity)]))
    manifests: dict[str, _Manifest] = {}
    for provenance in sorted(provenances, key=_provenance_order):
        identity = _source_id(provenance, portable=portable)
        entry = _manifest_entry(provenance, portable=portable)
        first = manifests.setdefault(identity, entry)
        if (first.manifest_revision, first.sha256) != (entry.manifest_revision, entry.sha256):
            raise CatalogConflict(
                f"the manifest identity {identity!r} denotes two different manifests"
            )
    return manifests


def _locked_extension_resources(catalog: Catalog, extensions: str) -> set[str]:
    pending: list[CatalogRecord] = []
    for row in json.loads(extensions):
        identities = [row["target"]]
        identities.extend(
            requirement
            for collection in row["collections"]
            for requirement in collection["requirements"]
        )
        pending.extend(catalog.get(CatalogId.parse(identity)) for identity in identities)
    records: dict[CatalogId, CatalogRecord] = {}
    while pending:
        record = pending.pop()
        if record.id not in records:
            records[record.id] = record
            pending.extend(_dependencies(catalog, record))
    return {
        str(identity) for identity, record in records.items() if isinstance(record, ResourceRecord)
    }


def _extension_document(catalog: Catalog, row: ResolvedExtensions) -> dict[str, object]:
    """Project one canonical metadata selection without carrying supplier authority."""
    target = cast(SchemaRecord, catalog.get(row.target))
    records = (
        *_extension_dependencies(catalog, (row,)),
        *(catalog.get(identity) for identity in dict.fromkeys(row.owners)),
    )
    provenance = [collection.provenance for collection in row.collections]
    provenance.extend(
        choice.provenance
        for owner in row.owners
        for choice in catalog.extension_index.selections_for(owner)
    )
    manifests = _contributing_manifests(
        catalog,
        records,
        {},
        {},
        portable=True,
        additional=provenance,
    )
    offsets = {
        offset + local: collection.key
        for offset, collection in _collection_offsets(row)
        for local in range(len(collection.inventory.selectors))
    }
    return {
        "target": str(target.id),
        "binding": row.binding,
        "action": row.action,
        "owners": [str(owner) for owner in row.owners],
        "overlay_sha256": row.overlay_sha256,
        "operations_mode": row.policy.operations,
        "validation_mode": row.policy.extension_validation,
        "operations": [
            _op_identifiers(offsets[operation.registration], operation)[-1]
            for operation in row.inventory.operations
        ],
        "rules": list(
            dict.fromkeys(
                f"{rule.qualified_id.split('#', 1)[0]}#rule:{_rule_receiver(rule)}:{rule.local_id}"
                for rule in row.inventory.rules
            )
        ),
        "required_operations": row.policy._required_operations,
        "required_rules": row.policy._required_rule_selections,
        "exclude": row.policy.exclude,
        "collections": [
            {
                "key": collection.key,
                "supplier": collection.supplier,
                "implementation_revision": collection.implementation_revision,
                "entry_point": collection.entry_point,
                "inventory_sha256": collection.inventory_sha256,
                "requirements": [str(identity) for identity in collection.requirements],
                "manifest": _source_id(collection.provenance, portable=True),
            }
            for collection in row.collections
        ],
        "manifests": {key: value._asdict() for key, value in manifests.items()},
        "overrides": {
            str(record.id): _source_id(_provenance(record), portable=True)
            for record in records
            if str(record.id) in catalog.overrides
        },
    }


def _collection_offsets(row: ResolvedExtensions) -> Iterator[tuple[int, ExtensionCollection]]:
    offset = 0
    for collection in row.collections:
        yield offset, collection
        offset += len(collection.inventory.selectors)


def _extension_text(catalog: Catalog, rows: tuple[ResolvedExtensions, ...]) -> str:
    return (
        _canonical_extensions([_extension_document(catalog, row) for row in rows]) if rows else ""
    )


def _compare(before: _Leaf, after: _Leaf, pointer: str, message: str) -> None:
    if before != after:
        raise CatalogLockError(message, pointer=pointer)


def _compare_archive_entry(
    identity: str, pointer: str, before: str | None, after: str | None
) -> None:
    _compare(
        before,
        after,
        f"{pointer}/archive_entry",
        f"the resource {identity} selects the archive entry {after!r}, the lock records {before!r}",
    )


def _check_member_digest(identity: str, locked: _Resource, view: ResolvedResource) -> None:
    """Compare the locked member digest when the lock pins one.

    ``member_sha256`` is ``None`` when the lock pins no entry digest (an
    archive pin without ``entry_sha256`` or a non-archive resource). The
    pinned source archive or content digest still verifies the bytes.
    """
    if locked.member_sha256 is None:
        return
    _compare(
        locked.member_sha256,
        view.digest,
        _pointer("/resources", identity) + "/member_sha256",
        f"the resource {identity} resolves to the member digest {view.digest}, "
        f"the lock records {locked.member_sha256}",
    )


def _origins(view: ResolvedResource) -> _Origins:
    return tuple(origin.chain for origin in view.origins)


def _compact_json(value: _Origins | list[str]) -> str:
    """Render an array leaf, such as origin chains or a record list, compactly."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _sorted_changes(changes: Iterable[LockChange]) -> tuple[LockChange, ...]:
    return tuple(sorted(changes, key=lambda change: (change.pointer, change.kind)))


def _leaves(document: dict[str, object], pointer: str = "") -> dict[str, _Leaf]:
    leaves: dict[str, _Leaf] = {}
    for key, value in document.items():
        child = _pointer(pointer, key)
        if isinstance(value, dict):
            leaves.update(_leaves(value, child))
        elif isinstance(value, (tuple, list)):
            leaves[child] = _compact_json(value)
        else:
            assert value is None or isinstance(value, (int, str))
            leaves[child] = value
    return leaves


def _document_changes(
    before: dict[str, object], after: dict[str, object]
) -> tuple[LockChange, ...]:
    old, new = _leaves(before), _leaves(after)
    changes = [
        LockChange(pointer, "changed", old[pointer], new[pointer])
        for pointer in old.keys() & new.keys()
        if old[pointer] != new[pointer]
    ]
    changes.extend(
        LockChange(pointer, "removed", old[pointer], None) for pointer in old.keys() - new.keys()
    )
    changes.extend(
        LockChange(pointer, "added", None, new[pointer]) for pointer in new.keys() - old.keys()
    )
    return _sorted_changes(changes)
