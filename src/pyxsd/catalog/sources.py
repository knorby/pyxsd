"""Locate catalog manifest bytes without parsing them."""

from __future__ import annotations

import importlib.metadata
import importlib.resources
import os
import posixpath
from collections.abc import Callable, Iterable, Iterator
from dataclasses import KW_ONLY, dataclass, replace
from functools import partial
from importlib.resources.abc import Traversable
from pathlib import Path
from types import ModuleType
from typing import BinaryIO, NoReturn, Protocol, cast, runtime_checkable

from pyxsd.catalog.errors import CatalogConflict, CatalogDefinitionError
from pyxsd.catalog.ids import CatalogId
from pyxsd.catalog.records import PackageLocator, _nonblank_text

__all__ = [
    "CatalogSource",
    "EntryPointSourceLoader",
    "FileCatalogSource",
    "ManifestOffer",
    "ManifestStream",
    "PackageCatalogSource",
]

GROUP = "pyxsd.catalog"
#: Entry-point group for trusted extension collection factories (used at grant time).
BINDINGS_GROUP = "pyxsd.bindings"
_OPTIONAL_TEXT = (
    "base_directory",
    "distribution",
    "distribution_version",
    "entry_point",
    "manifest_path",
)
_OVERRIDE_BUFFERS = (str, bytes, bytearray)


def _offer_fields(offer: ManifestOffer | ManifestStream) -> None:
    """Validate the identity and location fields shared by both offer kinds."""
    if not isinstance(offer.source_id, str):
        raise TypeError("source_id must be a string")
    object.__setattr__(
        offer, "source_id", _nonblank_text(offer.source_id, "source_id", ("source_id",))
    )
    for label in _OPTIONAL_TEXT:
        value = getattr(offer, label)
        if value is not None and not isinstance(value, str):
            raise TypeError(f"{label} must be a string or None")
    if offer.package is not None and not isinstance(offer.package, PackageLocator):
        raise TypeError("package must be a PackageLocator or None")


@dataclass(frozen=True, slots=True)
class ManifestOffer:
    """One manifest a source can supply: its exact bytes and recorded identity.

    ``data`` is an exact :class:`bytes` snapshot the source already holds,
    ``source_id`` is a nonblank string, and the remaining fields carry the
    :class:`~pyxsd.catalog.records.ManifestProvenance` evidence the reader
    records. ``package`` locates package resources; ``base_directory`` locates
    local resources. Their mutual exclusion is checked by the provenance value
    when the reader builds it. A source that offers an eager snapshot acquires
    those bytes outside :class:`~pyxsd.schemaless.toml_values.TomlLimits`; use
    :class:`ManifestStream` to bound acquisition.

    :raises TypeError: A value has an unsupported Python type.
    :raises CatalogDefinitionError: ``source_id`` is blank.
    """

    data: bytes
    source_id: str
    _: KW_ONLY
    base_directory: str | None = None
    package: PackageLocator | None = None
    distribution: str | None = None
    distribution_version: str | None = None
    entry_point: str | None = None
    manifest_path: str | None = None

    def __post_init__(self) -> None:
        if type(self.data) is not bytes:
            raise TypeError("data must be bytes")
        _offer_fields(self)


@dataclass(frozen=True, slots=True)
class ManifestStream:
    """One manifest a source can open as a bounded binary stream.

    ``opener`` is a zero-argument callable returning a binary stream. Offering
    a stream does not open it; the catalog calls the opener once and closes
    the stream it reads. ``source_id`` is a nonblank string, and the
    remaining fields carry the same provenance evidence
    :class:`ManifestOffer` accepts. Unlike an eager snapshot, the catalog reads
    at most one byte past the effective ``TomlLimits.max_bytes``, so the
    acquisition of an oversized manifest is bounded.

    :raises TypeError: ``opener`` is not callable or a value has an unsupported
        Python type.
    :raises CatalogDefinitionError: ``source_id`` is blank.
    """

    opener: Callable[[], BinaryIO]
    source_id: str
    _: KW_ONLY
    base_directory: str | None = None
    package: PackageLocator | None = None
    distribution: str | None = None
    distribution_version: str | None = None
    entry_point: str | None = None
    manifest_path: str | None = None

    def __post_init__(self) -> None:
        if not callable(self.opener):
            raise TypeError("opener must be a zero-argument callable")
        _offer_fields(self)


@runtime_checkable
class CatalogSource(Protocol):
    """A provider of manifest offers with optional exact overrides.

    ``manifests()`` yields :class:`ManifestOffer` or :class:`ManifestStream`
    values without network access. A :class:`ManifestOffer` is an exact byte
    snapshot the source already holds, acquired outside
    :class:`~pyxsd.schemaless.toml_values.TomlLimits`. For a
    :class:`ManifestStream`, the catalog opens, reads and closes the stream,
    reading at most one byte past the byte budget. ``overrides`` holds
    canonical IDs this source may replace.
    """

    @property
    def overrides(self) -> tuple[str, ...]:
        """Return the canonical IDs this source declares as overrides."""

    def manifests(self) -> Iterable[ManifestOffer | ManifestStream]:
        """Yield the byte snapshots or unopened streams this source supplies."""


def _overrides(value: Iterable[str]) -> tuple[str, ...]:
    if isinstance(value, _OVERRIDE_BUFFERS):
        raise TypeError("overrides must be an iterable of canonical catalog IDs")
    overrides: list[str] = []
    for member in value:
        if not isinstance(member, str):
            raise TypeError("overrides members must be strings")
        text = str(CatalogId.parse(member))
        if text in overrides:
            raise CatalogConflict(f"overrides declares {text} more than once")
        overrides.append(text)
    return tuple(overrides)


@dataclass(frozen=True, slots=True, init=False)
class FileCatalogSource:
    """A local file or a directory of immediate ``*.toml`` manifests.

    ``path`` is kept and reported as the given string, without expansion or
    resolution. A regular file, including a symlink to one, yields one
    :class:`ManifestStream`. A directory yields its immediate regular
    ``*.toml`` children, sorted by file name in codepoint order; subdirectories
    are never entered, a directory named ``*.toml`` is skipped, and other
    files are ignored. A dangling symlink is skipped. No other location is
    read. Each stream opens the file in binary mode when the catalog reads it,
    so :class:`~pyxsd.schemaless.toml_values.TomlLimits` bounds how much is
    read. A blank path raises :exc:`CatalogDefinitionError`; filesystem errors
    propagate unchanged.

    ``overrides`` is an iterable of canonical IDs, stored as a tuple in the
    given order. Text buffers and non-string members raise :exc:`TypeError`, a
    malformed ID raises :exc:`CatalogIdentityError`, and a repeated ID raises
    :exc:`CatalogConflict`.
    """

    path: str
    overrides: tuple[str, ...]

    def __init__(self, path: str | os.PathLike[str], overrides: Iterable[str] = ()) -> None:
        candidate = os.fspath(path) if isinstance(path, os.PathLike) else path
        if not isinstance(candidate, str):
            raise TypeError("path must be a str or an os.PathLike returning str")
        text = str.__str__(candidate)
        if not text.strip():
            raise CatalogDefinitionError("path must be a nonblank filesystem path", path=("path",))
        object.__setattr__(self, "path", text)
        object.__setattr__(self, "overrides", _overrides(overrides))

    def manifests(self) -> Iterator[ManifestStream]:
        """Yield the manifest streams this path supplies."""
        path = Path(self.path)
        if path.is_file():
            yield _file_stream(path)
            return
        for child in sorted(path.iterdir(), key=lambda item: item.name):
            if child.is_file() and child.name.endswith(".toml"):
                yield _file_stream(child)


def _file_stream(path: Path) -> ManifestStream:
    return ManifestStream(partial(_open_path, path), str(path), base_directory=str(path.parent))


def _open_path(path: Path) -> BinaryIO:
    return path.open("rb")


def _open_resource(resource: Traversable) -> BinaryIO:
    return cast(BinaryIO, resource.open("rb"))


def _package_resource_bytes(anchor: str, name: str, maximum: int) -> bytes | None:
    """Return the bounded bytes of one package-root resource, or ``None`` if absent.

    The resource is read through ``importlib.resources.files(anchor)`` so
    zip-imported packages work as well as directories. Import failures from
    the anchor propagate unchanged, a member that is not a regular file
    yields ``None``, and data beyond ``maximum`` bytes raises
    :exc:`ValueError` naming the resource and the limit.
    """
    member = importlib.resources.files(anchor).joinpath(name)
    if not member.is_file():
        return None
    parts: list[bytes] = []
    total = 0
    with member.open("rb") as stream:
        while total <= maximum:
            chunk = stream.read(maximum + 1 - total)
            if not chunk:
                break
            parts.append(chunk)
            total += len(chunk)
    if total > maximum:
        raise ValueError(
            f"package resource {anchor}:{name} exceeds the {maximum}-byte release index limit"
        )
    return b"".join(parts)


@dataclass(frozen=True, slots=True, init=False)
class PackageCatalogSource:
    """A sorted directory of TOML resources inside an installed package.

    ``anchor`` and ``directory`` are kept as a :class:`PackageLocator`.
    Resources are read only through the ``Traversable`` returned by
    ``importlib.resources.files(anchor)``, so the source works from a zip
    importer as well as from disk; the anchor is imported when ``manifests()``
    is called. Every immediate ``*.toml`` regular resource is yielded in
    sorted order with the file rules of :class:`FileCatalogSource`.

    ``source_id`` is ``installed:{distribution}:{entry_point}:{manifest_path}``
    when ``distribution`` and ``entry_point`` are given, otherwise
    ``package:{anchor}:{manifest_path}``, where ``manifest_path`` is POSIX and
    relative to the package root. ``overrides`` is always empty.

    :raises CatalogDefinitionError: An installed metadata field is blank, the
        distribution and entry point are not given together, or a version is
        given without a distribution.
    :raises TypeError: An installed metadata field is not a string or ``None``.
    """

    package: PackageLocator
    distribution: str | None
    distribution_version: str | None
    entry_point: str | None

    def __init__(
        self,
        anchor: str,
        directory: str = "",
        *,
        distribution: str | None = None,
        distribution_version: str | None = None,
        entry_point: str | None = None,
    ) -> None:
        object.__setattr__(self, "package", PackageLocator(anchor, directory))
        fields = (
            ("distribution", distribution),
            ("distribution_version", distribution_version),
            ("entry_point", entry_point),
        )
        values: dict[str, str | None] = {}
        for label, value in fields:
            if value is None:
                values[label] = None
                continue
            if not isinstance(value, str):
                raise TypeError(f"{label} must be a string or None")
            values[label] = _nonblank_text(value, label, (label,))
        if (distribution is None) != (entry_point is None):
            raise CatalogDefinitionError("distribution and entry_point must be given together")
        if distribution_version is not None and distribution is None:
            raise CatalogDefinitionError("distribution_version requires distribution")
        object.__setattr__(self, "distribution", values["distribution"])
        object.__setattr__(self, "distribution_version", values["distribution_version"])
        object.__setattr__(self, "entry_point", values["entry_point"])

    @property
    def overrides(self) -> tuple[str, ...]:
        """Return an empty tuple: a package source cannot override."""
        return ()

    def manifests(self) -> Iterator[ManifestStream]:
        """Yield the manifest streams in this package directory."""
        root = importlib.resources.files(self.package.anchor)
        if self.package.directory:
            root = root.joinpath(*self.package.directory.split("/"))
        for child in sorted(root.iterdir(), key=lambda item: item.name):
            if child.is_file() and child.name.endswith(".toml"):
                manifest_path = posixpath.join(self.package.directory, child.name)
                yield ManifestStream(
                    partial(_open_resource, child),
                    self._source_id(manifest_path),
                    package=self.package,
                    distribution=self.distribution,
                    distribution_version=self.distribution_version,
                    entry_point=self.entry_point,
                    manifest_path=manifest_path,
                )

    def _source_id(self, manifest_path: str) -> str:
        if self.distribution is None:
            return f"package:{self.package.anchor}:{manifest_path}"
        return f"installed:{self.distribution}:{self.entry_point}:{manifest_path}"


def _distribution_name(distribution: object) -> str:
    name = getattr(distribution, "name", None)
    return name if isinstance(name, str) and name else "<unknown distribution>"


def _entry_point_key(entry_point: importlib.metadata.EntryPoint) -> tuple[str, str, str]:
    name = getattr(entry_point.dist, "name", None)
    return (
        name if isinstance(name, str) else "",
        entry_point.name or "",
        entry_point.value or "",
    )


def _entry_point_error(entry_point: importlib.metadata.EntryPoint, problem: str) -> NoReturn:
    raise CatalogDefinitionError(
        f"entry point {entry_point.name!r} of distribution "
        f"{_distribution_name(entry_point.dist)!r} {problem}"
    )


def _loaded_sources(
    entry_point: importlib.metadata.EntryPoint, distribution: str, version: str
) -> _InstalledSource:
    loaded = entry_point.load()
    if isinstance(loaded, ModuleType):
        return _InstalledSource(
            (PackageCatalogSource(loaded.__name__),),
            distribution,
            version,
            entry_point.name,
        )
    if not callable(loaded):
        _entry_point_error(
            entry_point, f"loaded {type(loaded).__name__}, not a module or a source factory"
        )
    produced = loaded()
    if isinstance(produced, CatalogSource):
        members = (produced,)
    else:
        try:
            members = tuple(produced)
        except TypeError:
            _entry_point_error(
                entry_point,
                f"factory returned {type(produced).__name__}, "
                "not a CatalogSource or an iterable of them",
            )
        for member in members:
            if not isinstance(member, CatalogSource):
                _entry_point_error(
                    entry_point, f"factory returned {type(member).__name__}, not a CatalogSource"
                )
    return _InstalledSource(tuple(members), distribution, version, entry_point.name)


@dataclass(frozen=True, slots=True)
class _InstalledSource:
    """Wrap one entry point as one source with installed identities.

    An installed manifest's normative identity is its distribution name,
    entry-point name, and package-relative manifest path. A factory therefore
    has to return package-backed sources: an offer without a
    :class:`PackageLocator` in ``package`` or a package-relative
    ``manifest_path`` is rejected when the catalog reads it. Every offer the
    entry point's sources supply is stamped with the installed identity, and
    one manifest path may appear only once across the entry point.
    """

    sources: tuple[CatalogSource, ...]
    distribution: str
    distribution_version: str
    entry_point: str

    @property
    def _installed_id(self) -> str:
        return f"installed:{self.distribution}:{self.entry_point}"

    @property
    def overrides(self) -> tuple[str, ...]:
        """Return the concatenated overrides of the wrapped sources in order."""
        return tuple(identity for source in self.sources for identity in source.overrides)

    def manifests(self) -> Iterator[ManifestOffer | ManifestStream]:
        """Yield every wrapped offer stamped with the installed identity."""
        anchors: dict[str, str] = {}
        for source in self.sources:
            for offer in source.manifests():
                package = offer.package
                path = "" if offer.manifest_path is None else str.__str__(offer.manifest_path)
                if (
                    package is None
                    or not path.strip()
                    or path.startswith("/")
                    or "\\" in path
                    or "\0" in path
                    or ".." in path.split("/")
                ):
                    raise CatalogDefinitionError(
                        f"entry point {self.entry_point!r} of distribution "
                        f"{self.distribution!r} cannot record an installed identity for "
                        f"{type(offer).__name__} from {type(source).__name__}: an installed "
                        "manifest requires a package anchor and a package-relative manifest_path"
                    )
                previous = anchors.get(path)
                if previous is not None:
                    raise CatalogConflict(
                        f"entry point {self.entry_point!r} of distribution "
                        f"{self.distribution!r} offers manifest path {path!r} more than once "
                        f"from package anchors {previous!r} and {package.anchor!r}"
                    )
                anchors[path] = package.anchor
                yield replace(
                    offer,
                    source_id=f"{self._installed_id}:{path}",
                    base_directory=None,
                    distribution=self.distribution,
                    distribution_version=self.distribution_version,
                    entry_point=self.entry_point,
                    manifest_path=path,
                )


def _load_entry_point(
    entry_point: importlib.metadata.EntryPoint,
) -> _InstalledSource:
    if entry_point.group != GROUP:
        _entry_point_error(
            entry_point,
            f"belongs to group {entry_point.group!r}, not {GROUP!r}",
        )
    distribution = entry_point.dist
    name = getattr(distribution, "name", None)
    version = getattr(distribution, "version", None)
    if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
        _entry_point_error(entry_point, "has no distribution name or version")
    return _loaded_sources(entry_point, name, version)


@dataclass(frozen=True, slots=True, init=False)
class EntryPointSourceLoader:
    """Discover installed catalog sources from ``pyxsd.catalog`` entry points.

    ``entry_points`` is a zero-argument callable returning
    ``importlib.metadata.EntryPoint`` values; ``None`` uses
    ``importlib.metadata.entry_points(group="pyxsd.catalog")``. Construction
    enumerates and imports nothing; :meth:`sources` calls the enumerator once
    and sorts its results by ``(distribution name, entry-point name, value)``
    for diagnostics and determinism only.

    An entry point may load a module, whose package resources become a
    :class:`PackageCatalogSource`, or a zero-argument factory returning one
    package-backed :class:`CatalogSource` or an iterable of them. Each entry
    point is wrapped as one source in the returned tuple, whatever number of
    sources it produced; that source's :meth:`CatalogSource.manifests`
    enumerates all of them in order with one manifest-path map per call, so a
    repeated installed identity raises :exc:`CatalogConflict` when the source
    is read, and reading it again starts a fresh map. A wrong group, missing
    distribution metadata, result of another shape, or offer without a package
    anchor and relative manifest path raises :exc:`CatalogDefinitionError`.
    Exceptions raised while loading or by a factory propagate unchanged. This
    loader is not part of the public facade.
    """

    _entry_points: Callable[[], Iterable[importlib.metadata.EntryPoint]]

    def __init__(
        self, entry_points: Callable[[], Iterable[importlib.metadata.EntryPoint]] | None = None
    ) -> None:
        enumerator: Callable[[], Iterable[importlib.metadata.EntryPoint]]
        if entry_points is None:
            enumerator = cast(
                Callable[[], Iterable[importlib.metadata.EntryPoint]],
                partial(importlib.metadata.entry_points, group=GROUP),
            )
        else:
            if not callable(entry_points):
                raise TypeError("entry_points must be a zero-argument callable")
            enumerator = entry_points
        object.__setattr__(self, "_entry_points", enumerator)

    def sources(self) -> tuple[_InstalledSource, ...]:
        """Return one wrapped source per entry point in sorted diagnostic order."""
        return tuple(
            _load_entry_point(entry_point)
            for entry_point in sorted(self._entry_points(), key=_entry_point_key)
        )
