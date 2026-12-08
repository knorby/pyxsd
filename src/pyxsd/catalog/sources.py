"""Locate catalog manifest bytes without parsing them."""

from __future__ import annotations

import importlib.metadata
import importlib.resources
import os
import posixpath
from collections.abc import Callable, Iterable, Iterator
from dataclasses import KW_ONLY, dataclass
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import NoReturn, Protocol, cast, runtime_checkable

from pyxsd.catalog.errors import CatalogConflict, CatalogDefinitionError
from pyxsd.catalog.ids import CatalogId
from pyxsd.catalog.records import PackageLocator, _nonblank_text

__all__ = [
    "CatalogSource",
    "EntryPointSourceLoader",
    "FileCatalogSource",
    "ManifestOffer",
    "PackageCatalogSource",
]

GROUP = "pyxsd.catalog"
_OPTIONAL_TEXT = (
    "base_directory",
    "distribution",
    "distribution_version",
    "entry_point",
    "manifest_path",
)
_OVERRIDE_BUFFERS = (str, bytes, bytearray)


@dataclass(frozen=True, slots=True)
class ManifestOffer:
    """One manifest a source can supply: its exact bytes and recorded identity.

    ``data`` is an exact :class:`bytes` snapshot, ``source_id`` is a nonblank
    string, and the remaining fields carry the
    :class:`~pyxsd.catalog.records.ManifestProvenance` evidence the reader
    records. ``package`` locates package resources; ``base_directory`` locates
    local resources. Their mutual exclusion is checked by the provenance value
    when the reader builds it.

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
        if not isinstance(self.source_id, str):
            raise TypeError("source_id must be a string")
        object.__setattr__(
            self, "source_id", _nonblank_text(self.source_id, "source_id", ("source_id",))
        )
        for label in _OPTIONAL_TEXT:
            value = getattr(self, label)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{label} must be a string or None")
        if self.package is not None and not isinstance(self.package, PackageLocator):
            raise TypeError("package must be a PackageLocator or None")


@runtime_checkable
class CatalogSource(Protocol):
    """A provider of manifest offers with optional exact overrides.

    ``manifests()`` performs the source's I/O when called, reads each manifest
    once, yields :class:`ManifestOffer` values, and never touches the network.
    ``overrides`` holds canonical IDs this source may replace.
    """

    @property
    def overrides(self) -> tuple[str, ...]:
        """Return the canonical IDs this source declares as overrides."""

    def manifests(self) -> Iterable[ManifestOffer]:
        """Yield the manifests this source supplies, reading each one once."""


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


@dataclass(frozen=True, slots=True)
class FileCatalogSource:
    """A local file or a directory of immediate ``*.toml`` manifests.

    ``path`` is kept and reported as the given string, without expansion or
    resolution. A regular file, including a symlink to one, yields one offer.
    A directory yields its immediate regular ``*.toml`` children, sorted by
    file name in codepoint order; subdirectories are never entered, a
    directory named ``*.toml`` is skipped, and other files are ignored. No
    other location is read. A blank path raises :exc:`CatalogDefinitionError`;
    filesystem errors propagate unchanged.

    ``overrides`` is an iterable of canonical IDs, stored as a tuple in the
    given order. Text buffers and non-string members raise :exc:`TypeError`, a
    malformed ID raises :exc:`CatalogIdentityError`, and a repeated ID raises
    :exc:`CatalogConflict`.
    """

    path: str | os.PathLike[str]
    overrides: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        path = os.fspath(self.path) if isinstance(self.path, os.PathLike) else self.path
        if not isinstance(path, str):
            raise TypeError("path must be a str or an os.PathLike returning str")
        text = str.__str__(path)
        if not text.strip():
            raise CatalogDefinitionError("path must be a nonblank filesystem path", path=("path",))
        object.__setattr__(self, "path", text)
        object.__setattr__(self, "overrides", _overrides(self.overrides))

    def manifests(self) -> Iterator[ManifestOffer]:
        """Yield the manifest offers this path supplies."""
        path = Path(cast(str, self.path))
        if path.is_file():
            yield ManifestOffer(path.read_bytes(), str(path), base_directory=str(path.parent))
            return
        for child in sorted(path.iterdir(), key=lambda item: item.name):
            if child.is_file() and child.name.endswith(".toml"):
                yield ManifestOffer(
                    child.read_bytes(), str(child), base_directory=str(child.parent)
                )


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

    def manifests(self) -> Iterator[ManifestOffer]:
        """Yield the manifest offers in this package directory."""
        root = importlib.resources.files(self.package.anchor)
        if self.package.directory:
            root = root.joinpath(*self.package.directory.split("/"))
        for child in sorted(root.iterdir(), key=lambda item: item.name):
            if child.is_file() and child.name.endswith(".toml"):
                manifest_path = posixpath.join(self.package.directory, child.name)
                yield ManifestOffer(
                    child.read_bytes(),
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
) -> tuple[CatalogSource, ...]:
    loaded = entry_point.load()
    if isinstance(loaded, ModuleType):
        return (
            PackageCatalogSource(
                loaded.__name__,
                distribution=distribution,
                distribution_version=version,
                entry_point=entry_point.name,
            ),
        )
    if not callable(loaded):
        _entry_point_error(
            entry_point, f"loaded {type(loaded).__name__}, not a module or a source factory"
        )
    produced = loaded()
    if isinstance(produced, CatalogSource):
        return (produced,)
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
    return members


def _load_entry_point(
    entry_point: importlib.metadata.EntryPoint,
) -> tuple[CatalogSource, ...]:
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
    :class:`CatalogSource` or an iterable of them. A wrong group, missing
    distribution metadata, or a result of another shape raises
    :exc:`CatalogDefinitionError`. Exceptions raised while loading or by a
    factory propagate unchanged. This loader is not part of the public
    facade.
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

    def sources(self) -> tuple[CatalogSource, ...]:
        """Return the discovered sources in sorted diagnostic order."""
        found: list[CatalogSource] = []
        for entry_point in sorted(self._entry_points(), key=_entry_point_key):
            found.extend(_load_entry_point(entry_point))
        return tuple(found)
