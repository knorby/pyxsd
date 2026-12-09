"""Reproducibility locks for catalog selections."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import NamedTuple, TypeVar

from pyxsd.catalog.errors import (
    CatalogConflict,
    CatalogDefinitionError,
    CatalogIdentityError,
    CatalogLockError,
)
from pyxsd.catalog.fetch import _resolve_record
from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef, _token
from pyxsd.catalog.overlays import ProfileOverlay, ResolvedProfile
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import (
    CatalogRecord,
    ManifestProvenance,
    ProfileRecord,
    ResourceRecord,
    _resource_path,
    _resource_url,
    _sha256,
    validate_archive_entry,
)
from pyxsd.catalog.registry import Catalog
from pyxsd.catalog.resources import ResolvedResource
from pyxsd.remote import RemoteResourcePolicy

__all__ = ["CatalogLock", "LockChange", "LockUpdate", "LockedResolution"]

_PLANE = "pyxsd.catalog"
_VERSION = 1
_TOP_KEYS = ("aliases", "lock_version", "manifests", "overlay", "plane", "profile", "resources")
_Leaf = str | int | None
_Origins = tuple[tuple[str, ...], ...]
_ProfileSelection = str | CatalogRef | CatalogId | ProfileRecord
_T = TypeVar("_T")


class _Profile(NamedTuple):
    id: str
    manifest: str


class _Manifest(NamedTuple):
    distribution: str | None
    distribution_version: str | None
    entry_point: str | None
    manifest_path: str | None
    manifest_revision: str
    sha256: str
    source_id: str | None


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


@dataclass(frozen=True, slots=True)
class LockChange:
    """One leaf difference at a JSON Pointer into a catalog lock.

    ``kind`` describes an ``"added"``, ``"removed"``, or ``"changed"`` leaf.
    Absent values are represented by ``None``; origin chains are represented
    by compact JSON strings.
    """

    pointer: str
    kind: str
    before: _Leaf
    after: _Leaf


@dataclass(frozen=True, slots=True, init=False)
class LockedResolution:
    """The profile, applied overlay, aliases and resources read from a lock.

    Aliases are read-only and resources are in canonical ID order. Obtain
    this value through :meth:`CatalogLock.resolve`; direct construction
    raises :exc:`TypeError`.
    """

    profile: ProfileRecord
    overlay: ResolvedProfile | None
    aliases: Mapping[str, CatalogId]
    resources: tuple[ResolvedResource, ...]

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
    provider releases, executable paths or environment data. Its canonical
    JSON text defines equality and hashing. Obtain it through :meth:`create`,
    :meth:`update` or :meth:`from_json`; direct construction raises
    :exc:`TypeError`.
    """

    _text: str = field(repr=False)
    _profile: _Profile = field(compare=False)
    _aliases: Mapping[str, str] = field(compare=False)
    _manifests: Mapping[str, _Manifest] = field(compare=False)
    _overlay: _Overlay | None = field(compare=False)
    _resources: Mapping[str, _Resource] = field(compare=False)

    def __init__(self) -> None:
        raise TypeError(
            "obtain a CatalogLock through CatalogLock.create(), CatalogLock.update() or "
            "CatalogLock.from_json()"
        )

    @classmethod
    def _new(
        cls,
        profile: _Profile,
        aliases: dict[str, str],
        manifests: dict[str, _Manifest],
        overlay: _Overlay | None,
        resources: dict[str, _Resource],
    ) -> CatalogLock:
        lock = object.__new__(cls)
        object.__setattr__(lock, "_profile", profile)
        object.__setattr__(lock, "_aliases", MappingProxyType(dict(sorted(aliases.items()))))
        object.__setattr__(lock, "_manifests", MappingProxyType(dict(sorted(manifests.items()))))
        object.__setattr__(lock, "_overlay", overlay)
        object.__setattr__(lock, "_resources", MappingProxyType(dict(sorted(resources.items()))))
        text = json.dumps(
            lock._document(), ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True
        )
        object.__setattr__(lock, "_text", text + "\n")
        return lock

    def _document(self) -> dict[str, object]:
        return {
            "lock_version": _VERSION,
            "plane": _PLANE,
            "profile": self._profile._asdict(),
            "aliases": dict(self._aliases),
            "manifests": {key: value._asdict() for key, value in self._manifests.items()},
            "overlay": None if self._overlay is None else self._overlay._asdict(),
            "resources": {key: value._asdict() for key, value in self._resources.items()},
        }

    def to_json(self) -> str:
        """Return canonical format-1 JSON text with a final newline."""
        return self._text

    @classmethod
    def from_json(cls, document: str | bytes | bytearray) -> CatalogLock:
        """Read a format-1 lock from text or strict UTF-8 bytes.

        The reader rejects duplicate keys and validates all fields before
        producing a canonical lock.

        :raises TypeError: ``document`` is not text, bytes or a bytearray.
        :raises CatalogLockError: The document is malformed or unsupported.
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
        _check_keys(data, _TOP_KEYS, "")
        if data["plane"] != _PLANE:
            raise CatalogLockError(f"the lock plane must be {_PLANE!r}", pointer="/plane")
        profile = _read_profile(data["profile"])
        aliases = _read_aliases(data["aliases"])
        manifests = _read_manifests(data["manifests"], profile)
        overlay = _read_overlay(data["overlay"], profile)
        resources = _read_resources(data["resources"])
        return cls._new(profile, aliases, manifests, overlay, resources)

    @classmethod
    def create(
        cls,
        catalog: Catalog,
        profile: _ProfileSelection,
        *,
        aliases: Iterable[str] = (),
        overlay: ProfileOverlay | None = None,
        resources: Iterable[ResolvedResource] = (),
    ) -> CatalogLock:
        """Record one resolved selection without reading resources or writing files.

        ``profile`` names a full catalog ID or is the catalog's own profile
        record. Alias keys must already resolve in the catalog. Resource
        views must already have been verified against catalog source pins.

        :raises TypeError: An argument has an unsupported type.
        :raises KeyError: A selected record, alias or alias target is absent.
        :raises CatalogIdentityError: The profile reference is invalid.
        :raises CatalogDefinitionError: A selected record has the wrong kind.
        :raises CatalogConflict: The overlay, resource pin or manifest evidence conflicts.
        :raises ValueError: A resource view lacks a catalog record or repeats one.
        """
        _check_catalog(catalog)
        keys = _alias_keys(aliases)
        _check_overlay(overlay)
        views = _views(resources)
        record = _select_profile(catalog, profile)
        return cls._record_selection(catalog, record, keys, overlay, views)

    @classmethod
    def _record_selection(
        cls,
        catalog: Catalog,
        profile: ProfileRecord,
        aliases: Iterable[str],
        overlay: ProfileOverlay | None,
        views: tuple[ResolvedResource, ...],
    ) -> CatalogLock:
        provenance = _provenance(profile)
        locked_profile = _Profile(str(profile.id), provenance.source_id)
        locked_overlay = None
        if overlay is not None:
            overlay.apply(profile)
            locked_overlay = _overlay_entry(overlay)
        locked_aliases = {}
        for key in sorted(set(aliases)):
            target = catalog.aliases[key]
            catalog.get(CatalogId.parse(target))
            locked_aliases[key] = target
        locked_resources: dict[str, _Resource] = {}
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
            locked_resources[identity] = _Resource(
                view.archive_entry,
                view.digest if view.archive_entry is not None else None,
                _origins(view) if record.url is not None else (),
                record.path,
                record.sha256,
                record.url,
            )
        manifests = _contributing_manifests(catalog, profile, locked_aliases, locked_resources)
        return cls._new(locked_profile, locked_aliases, manifests, locked_overlay, locked_resources)

    def verify(
        self,
        catalog: Catalog,
        *,
        overlay: ProfileOverlay | None = None,
        resources: Iterable[ResolvedResource] = (),
    ) -> tuple[LockChange, ...]:
        """Check the selected inputs and return informational changes.

        This method never rewrites the lock or reads resources. Supplied
        views are checked against the lock and their origin changes are
        reported. Checks stop at the first normative mismatch.

        :raises TypeError: An argument has an unsupported type.
        :raises CatalogLockError: A normative field no longer matches.
        :raises CatalogConflict: A contributing manifest identity is ambiguous.
        :raises KeyError: A supplied resource view's record is not locked.
        :raises ValueError: A view lacks its catalog record or repeats one.
        """
        _check_catalog(catalog)
        _check_overlay(overlay)
        views = _views(resources)
        profile = self._check_profile(catalog)
        self._check_aliases(catalog)
        self._check_overlay(overlay)
        self._check_resource_records(catalog)
        changes = self._check_resource_views(views)
        changes.extend(self._check_manifests(catalog, profile))
        return _sorted_changes(changes)

    def _check_profile(self, catalog: Catalog) -> ProfileRecord:
        identity, locked = self._profile
        record = catalog.records.get(CatalogId.parse(identity))
        if record is None:
            raise CatalogLockError(
                f"the locked profile {identity} is not in the catalog", pointer="/profile/id"
            )
        assert isinstance(record, ProfileRecord)
        current = _provenance(record).source_id
        _compare(
            locked,
            current,
            "/profile/manifest",
            f"the locked profile {identity} is now declared by {current}, the lock records {locked}",
        )
        return record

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
                        _origins_json(locked.origins),
                        _origins_json(origins),
                    )
                )
        return changes

    def _check_manifests(self, catalog: Catalog, profile: ProfileRecord) -> list[LockChange]:
        manifests = _contributing_manifests(catalog, profile, self._aliases, self._resources)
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
        return changes

    def resolve(
        self,
        catalog: Catalog,
        *,
        overlay: ProfileOverlay | None = None,
        policy: CatalogResourcePolicy | None = None,
    ) -> LockedResolution:
        """Verify the lock and resolve exactly its selection offline.

        If resources are locked, ``policy`` must belong to ``catalog``. Each
        read is a standalone schema read. Policy refusals, unavailable
        resources and content verification errors propagate unchanged.

        :raises CatalogLockError: The lock or a read member digest does not match.
        :raises TypeError: An argument has an unsupported type.
        :raises ValueError: A required policy is absent or belongs to another catalog.
        """
        self.verify(catalog, overlay=overlay)
        if policy is not None and not isinstance(policy, CatalogResourcePolicy):
            raise TypeError("policy must be a CatalogResourcePolicy or None")
        profile = catalog.get(self._profile.id)
        assert isinstance(profile, ProfileRecord)
        applied_overlay = None if overlay is None else overlay.apply(profile)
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
        object.__setattr__(result, "profile", profile)
        object.__setattr__(result, "overlay", applied_overlay)
        object.__setattr__(result, "aliases", MappingProxyType(aliases))
        object.__setattr__(result, "resources", resources)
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
    ) -> LockUpdate:
        """Re-record the same selection and list its leaf changes.

        Supply the same overlay ID and resource IDs, now resolved against the
        current catalog. Use :meth:`create` to change which items are locked.
        Update preserves the original lock and refreshes informational
        fields in the returned lock.

        :raises ValueError: The overlay or resource selection differs.
        :raises TypeError: An argument has an unsupported type.
        :raises KeyError: A selected record, alias or alias target is absent.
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
        indexed = _index_views(views)
        for identity in self._resources:
            if identity not in indexed:
                raise ValueError(
                    f"update() needs the current resolution of the resource {identity}"
                )
        for identity in sorted(indexed):
            if identity not in self._resources:
                raise ValueError(
                    f"update() keeps the locked selection; the resource {identity} is not locked"
                )
        profile = _select_profile(catalog, self._profile.id)
        lock = self._record_selection(catalog, profile, self._aliases, overlay, views)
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
        if kind is CatalogKind.PROFILE:
            message = "the locked selection must be a profile"
        else:
            assert kind is CatalogKind.RESOURCE
            message = "locked resources must be resource records"
        raise CatalogLockError(f"{message}; {text!r} is a {identity.kind.value}", pointer=pointer)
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


def _read_manifests(value: object, profile: _Profile) -> dict[str, _Manifest]:
    data = _object(value, "/manifests")
    if profile.manifest not in data:
        raise CatalogLockError(
            f"the locked profile's manifest {profile.manifest!r} is not listed",
            pointer="/profile/manifest",
        )
    return {
        key: _read_manifest(data[key], _pointer("/manifests", key), key) for key in sorted(data)
    }


def _read_manifest(value: object, pointer: str, identity: str) -> _Manifest:
    data = _object(value, pointer, _Manifest._fields)
    source = _optional_text(data, pointer, "source_id")
    entry = path = None
    distribution: str | None
    if source is None:
        distribution = _nonblank(data["distribution"], f"{pointer}/distribution", "distribution")
        entry = _nonblank(data["entry_point"], f"{pointer}/entry_point", "entry_point")
        path = _nonblank(data["manifest_path"], f"{pointer}/manifest_path", "manifest_path")
        expected = f"installed:{distribution}:{entry}:{path}"
    else:
        expected = source
        for key in ("entry_point", "manifest_path"):
            if data[key] is not None:
                raise CatalogLockError(f"{key} must be null", pointer=_pointer(pointer, key))
        distribution = _optional_text(data, pointer, "distribution")
    if expected != identity:
        raise CatalogLockError(
            f"the manifest key {identity!r} does not match its source identity {expected!r}",
            pointer=pointer,
        )
    version = _optional_text(data, pointer, "distribution_version")
    revision = _identity_token(
        data["manifest_revision"], f"{pointer}/manifest_revision", "manifest_revision"
    )
    return _Manifest(distribution, version, entry, path, revision, _digest(data, pointer), source)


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
    if (entry is None) != (member is None):
        raise CatalogLockError(
            "archive_entry and member_sha256 must both be null or both be present",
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


def _select_profile(catalog: Catalog, profile: _ProfileSelection) -> ProfileRecord:
    if isinstance(profile, ProfileRecord):
        if catalog.get(profile.id) is not profile:
            raise KeyError(str(profile.id))
        return profile
    record = catalog.get(profile)
    if not isinstance(record, ProfileRecord):
        raise CatalogDefinitionError(
            f"CatalogLock requires a profile record; {record.id} is a {record.id.kind.value}"
        )
    return record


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
        provenance.manifest_revision,
        provenance.sha256,
        provenance.distribution or "",
        provenance.distribution_version or "",
        provenance.entry_point or "",
        provenance.manifest_path or "",
        str(provenance.base_directory or ""),
        "" if package is None else f"{package.anchor}|{package.directory}",
    )


def _manifest_entry(provenance: ManifestProvenance) -> _Manifest:
    distribution = provenance.distribution
    entry = provenance.entry_point
    path = provenance.manifest_path
    source: str | None = provenance.source_id
    if (
        None not in (distribution, entry, path)
        and source == f"installed:{distribution}:{entry}:{path}"
    ):
        source = None
    else:
        entry = path = None
    return _Manifest(
        distribution,
        provenance.distribution_version,
        entry,
        path,
        provenance.manifest_revision,
        provenance.sha256,
        source,
    )


def _contributing_manifests(
    catalog: Catalog,
    profile: ProfileRecord,
    aliases: Mapping[str, str],
    resources: Mapping[str, _Resource],
) -> dict[str, _Manifest]:
    provenances = {_provenance(profile)}
    for key, target in aliases.items():
        provenances.update(catalog._lock_evidence.aliases.get(key, ()))
        provenances.add(_provenance(catalog.records[CatalogId.parse(target)]))
    for identity in resources:
        provenances.add(_provenance(catalog.records[CatalogId.parse(identity)]))
    manifests: dict[str, _Manifest] = {}
    for provenance in sorted(provenances, key=_provenance_order):
        identity = provenance.source_id
        entry = _manifest_entry(provenance)
        first = manifests.setdefault(identity, entry)
        if (first.manifest_revision, first.sha256) != (entry.manifest_revision, entry.sha256):
            raise CatalogConflict(
                f"the manifest identity {identity!r} denotes two different manifests"
            )
    return manifests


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
    if locked.archive_entry is not None:
        _compare(
            locked.member_sha256,
            view.digest,
            _pointer("/resources", identity) + "/member_sha256",
            f"the resource {identity} resolves to the member digest {view.digest}, "
            f"the lock records {locked.member_sha256}",
        )


def _origins(view: ResolvedResource) -> _Origins:
    return tuple(origin.chain for origin in view.origins)


def _origins_json(origins: _Origins) -> str:
    return json.dumps(origins, ensure_ascii=False, separators=(",", ":"))


def _sorted_changes(changes: Iterable[LockChange]) -> tuple[LockChange, ...]:
    return tuple(sorted(changes, key=lambda change: (change.pointer, change.kind)))


def _leaves(document: dict[str, object], pointer: str = "") -> dict[str, _Leaf]:
    leaves: dict[str, _Leaf] = {}
    for key, value in document.items():
        child = _pointer(pointer, key)
        if isinstance(value, dict):
            leaves.update(_leaves(value, child))
        elif isinstance(value, tuple):
            leaves[child] = _origins_json(value)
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
