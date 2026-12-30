"""Verified resource views and bounded ZIP resource handling."""

from __future__ import annotations

import importlib.resources
import io
import os
import posixpath
import stat
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from importlib.resources.abc import Traversable
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import IO, cast
from urllib.parse import urlsplit

from pyxsd.catalog.cache import ResourceCache, ResourceLimits, _publish
from pyxsd.catalog.errors import CatalogDefinitionError, ResourceVerificationError
from pyxsd.catalog.ids import CatalogId
from pyxsd.catalog.records import (
    ManifestProvenance,
    PackageLocator,
    ResourceRecord,
    _package_relative_path,
    _resource_url,
    validate_archive_entry,
)
from pyxsd.pipeline.errors import Remediation
from pyxsd.resource_policy import ResourceData

__all__ = [
    "ArchiveEntry",
    "ResolvedArchive",
    "ResolvedResource",
    "ResourceOrigin",
    "VerifiedResourceStore",
]

_DEFAULT_LIMITS = ResourceLimits()
_WINDOWS_DEVICES = frozenset(
    (
        "AUX",
        "CON",
        "CONIN$",
        "CONOUT$",
        "NUL",
        "PRN",
        *(prefix + suffix for prefix in ("COM", "LPT") for suffix in "123456789\u00b9\u00b2\u00b3"),
    )
)


@dataclass(frozen=True, slots=True)
class ResourceOrigin:
    """Evidence of a retrieval, from requested URL through final URL.

    ``chain`` is a non-empty tuple of URL strings. ``source_id`` identifies the
    manifest source that caused the retrieval, or is ``None`` for a code record.
    Invalid argument types raise :exc:`TypeError`; an empty chain raises
    :exc:`ValueError`.
    """

    chain: tuple[str, ...]
    source_id: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.chain, tuple) or not all(isinstance(url, str) for url in self.chain):
            raise TypeError("chain must be a tuple of URL strings")
        if not self.chain:
            raise ValueError("chain must not be empty")
        if self.source_id is not None and not isinstance(self.source_id, str):
            raise TypeError("source_id must be a string or None")
        object.__setattr__(self, "chain", tuple(self.chain))


@dataclass(frozen=True, slots=True)
class ArchiveEntry:
    """A ZIP file entry's normalized name, declared size, CRC-32, and date-time.

    The six date-time parts are stored as a tuple in ZIP order (year through
    second). The metadata describes the entry; its SHA-256 identifies the bytes.
    """

    name: str
    size: int
    crc32: int
    date_time: tuple[int, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "date_time", tuple(self.date_time))


@dataclass(frozen=True, slots=True, init=False)
class ResolvedResource:
    """A verified direct resource or a selected member of a verified archive.

    ``digest`` identifies the selected bytes and ``source_digest`` identifies
    the entire source. ``record_id`` is absent for a browsed member. ``source``
    is canonical for the source kind: the declared HTTPS URL for a URL record,
    the resolved absolute path for a file-backed record, and
    ``package:<anchor>:<directory>/<path>`` (or
    ``package:<anchor>:<path>`` when the locator directory is empty) for a
    package-backed record. ``base_directory``
    and ``package`` are set only when they anchor a relative local ``path``.
    ``final_url`` is the last URL of the selected retrieval chain, or ``None``
    for local and package sources. The local anchors and retrieval origins
    describe how the source was located.

    Obtain this value through :class:`VerifiedResourceStore` or
    :meth:`ResolvedArchive.read_member`; direct construction raises
    :exc:`TypeError`.
    """

    record_id: CatalogId | None
    source: str
    digest: str
    source_digest: str
    archive_entry: str | None
    provenance: ManifestProvenance | None
    base_directory: str | None
    package: PackageLocator | None
    origins: tuple[ResourceOrigin, ...]
    _read: Callable[[], bytes] = field(repr=False, compare=False)
    _archive: ResolvedArchive | None = field(repr=False, compare=False)
    _retrieved_url: str | None = field(repr=False, compare=False)

    def __init__(self) -> None:
        raise TypeError("obtain a ResolvedResource through a store or an archive view")

    @property
    def archive(self) -> ResolvedArchive | None:
        """Return the verified archive view for a member, or ``None`` for direct bytes."""
        return self._archive

    @property
    def final_url(self) -> str | None:
        """Return the last URL of the selected retrieval chain, or ``None``.

        A cached hit reports the last URL of its first selected origin chain; a
        freshly stored resource reports the retrieval's final URL. File-backed
        and package-backed resources return ``None``.
        """
        if self._retrieved_url is not None:
            return self._retrieved_url
        if self.origins:
            return self.origins[0].chain[-1]
        return None

    def read_bytes(self) -> bytes:
        """Read the selected content and verify it again against ``digest``.

        :raises OSError: The file cannot be read.
        :raises ResourceVerificationError: The bytes violate a pin or limit.
        """
        return self._read()

    def materialize(self) -> AbstractContextManager[Path]:
        """Yield a temporary file containing the verified bytes.

        The path no longer exists after the scope ends, including on error.
        Read and verification errors propagate from :meth:`read_bytes`.
        """
        return _materialize_resource(self)


@dataclass(frozen=True, slots=True, init=False)
class ResolvedArchive:
    """A verified ZIP archive view with sorted file names and read-only metadata.

    Directory entries are omitted. Obtain this value from
    :attr:`ResolvedResource.archive`; direct construction raises :exc:`TypeError`.
    """

    source: str
    digest: str
    record_id: CatalogId | None
    provenance: ManifestProvenance | None
    entry_names: tuple[str, ...]
    entries: Mapping[str, ArchiveEntry]
    _source: _Source = field(repr=False, compare=False)

    def __init__(self) -> None:
        raise TypeError("obtain a ResolvedArchive from ResolvedResource.archive")

    def read_member(self, name: str) -> ResolvedResource:
        """Resolve a file entry by its canonical POSIX name.

        :raises KeyError: The name is not a file entry in this archive.
        :raises OSError: The source or cache cannot be read or written.
        :raises ResourceVerificationError: The source or member fails verification.
        """
        entry = self.entries[name]
        with _open_zip(self._source) as (archive, _):
            return _resolve_member(self, archive, entry.name, None, None)

    def read_bytes(self) -> bytes:
        """Read the complete verified source archive bytes.

        The bytes are checked again against the source record's digest,
        declared size, and source-size limit before they are returned.

        :raises OSError: The source or cache cannot be read.
        :raises ResourceVerificationError: The source fails verification.
        """
        return self._source._read_verified()

    def materialize(self) -> AbstractContextManager[Path]:
        """Yield a temporary extraction root preserving relative file paths.

        Files are written with mode ``0o644``. The root no longer exists after
        the scope ends, including on error.

        :raises OSError: The source cannot be read or the tree cannot be written.
        :raises ResourceVerificationError: A source, entry, or extraction limit fails.
        """
        return _materialize_archive(self)


@dataclass(frozen=True, slots=True)
class VerifiedResourceStore:
    """Resolve pinned local and cached resources under explicit byte and ZIP limits.

    Local reads bypass the cache. Cached lookups require current authorization
    of the matching origins. The store performs no retrieval itself and can be
    shared by threads and processes.

    :raises TypeError: ``cache`` or ``limits`` is not an exact instance of its type.
    """

    cache: ResourceCache
    limits: ResourceLimits = _DEFAULT_LIMITS

    def __post_init__(self) -> None:
        if type(self.cache) is not ResourceCache:
            raise TypeError("cache must be a ResourceCache")
        if type(self.limits) is not ResourceLimits:
            raise TypeError("limits must be a ResourceLimits")

    def local_path(
        self, record: ResourceRecord, *, provenance: ManifestProvenance | None = None
    ) -> str:
        """Resolve a file-backed path and check manifest containment without opening it.

        :raises TypeError: An argument has the wrong type.
        :raises ValueError: The record is not file-backed.
        :raises CatalogDefinitionError: A relative path has no anchor or
            escapes its base, or a package-backed record declares an
            absolute path.
        :raises OSError: The path cannot be resolved.
        """
        _check_record(record, provenance)
        path = record.path
        if path is None or _package_path(path, provenance):
            raise ValueError("local_path requires a file-backed record")
        return str(_resolve_file_path(Path(path), provenance))

    def read_local(
        self,
        record: ResourceRecord,
        *,
        provenance: ManifestProvenance | None = None,
        content: bytes | None = None,
    ) -> ResolvedResource:
        """Resolve a local path, using the manifest anchor for relative paths.

        A file-backed path is resolved once, when this method is called: its
        absolute path becomes ``source``, and an unanchored or escaping
        relative path raises here without opening the file. A package-backed
        path stays lazy and is reported as
        ``package:<anchor>:<directory>/<path>``, or ``package:<anchor>:<path>``
        when the locator directory is empty; an absolute path under
        package-backed evidence raises here, so a package never anchors a host
        file. Reading a package member resolves it and rejects any symbolic
        link that leaves the package root, on the final member or an
        intermediate directory, before opening a host file; a contained
        symbolic link inside the package is read through its resolved path.
        Direct bytes remain lazy. A selected ZIP member is verified on
        resolution and read again on access. Local and package reads never
        write the cache. When *content* is supplied, verify those bytes
        without opening the resource file.

        :raises TypeError: An argument has the wrong type.
        :raises ValueError: The record declares no ``path``.
        :raises CatalogDefinitionError: A relative path has no anchor or
            escapes its base, a package-backed record declares an absolute
            path, or a package member resolves outside its package root.
        :raises OSError: The source cannot be read.
        :raises ResourceVerificationError: A pin, ZIP check, or byte limit fails.
        """
        _check_record(record, provenance)
        path = record.path
        if path is None:
            raise ValueError("read_local requires a record with path")
        package = _package_path(path, provenance)
        if package is not None:
            name = _package_source(package, path)
            reader = (
                partial(_read_package, package, path, self.limits)
                if content is None
                else self._provided_reader(record, content)
            )
        else:
            name = self.local_path(record, provenance=provenance)
            reader = (
                partial(_read_file, Path(name), record, self.limits, "source_bytes")
                if content is None
                else self._provided_reader(record, content)
            )
        return _resolve(_Source(record, name, provenance, self.limits, reader))

    def contains(self, record: ResourceRecord) -> bool:
        """Return whether verified object bytes for ``record`` are in the cache.

        Presence alone does not prove the bytes verify or carry usable
        origin evidence; a later read or publish still checks them.

        :raises TypeError: ``record`` is not a :class:`ResourceRecord`.
        """
        _check_record(record, None)
        return self.cache.contains(record.sha256)

    def _file_view(
        self,
        record: ResourceRecord,
        path: str,
        provenance: ManifestProvenance | None,
        content: bytes | None = None,
    ) -> ResolvedResource:
        """Build a view for a path the caller already resolved and authorized.

        This private builder performs no containment or policy check itself:
        catalog file reads pass the path returned by :meth:`local_path` after
        the active policy authorized it, or the policy supplies its own read
        bytes as *content*. Supplied *content* is verified immediately against
        the record's ``byte_size`` and SHA-256 and returned without opening
        *path*. Otherwise direct bytes stay lazy, so :exc:`OSError` and
        :exc:`ResourceVerificationError` surface from
        :meth:`ResolvedResource.read_bytes`; a record that selects a ZIP member
        is verified when the view is built.
        """
        name = _local_source(record, path, provenance)
        reader = (
            partial(_read_file, Path(path), record, self.limits, "source_bytes")
            if content is None
            else self._provided_reader(record, content)
        )
        return _resolve(_Source(record, name, provenance, self.limits, reader))

    def _provided_reader(self, record: ResourceRecord, content: bytes) -> Callable[[], bytes]:
        if type(content) is not bytes:
            raise TypeError("content must be bytes or None")
        _check_source(record, content, self.limits)
        return lambda: content

    def cached(
        self,
        record: ResourceRecord,
        *,
        provenance: ManifestProvenance | None = None,
        authorize: Callable[[ResourceRecord, tuple[ResourceOrigin, ...]], None],
    ) -> ResolvedResource | None:
        """Resolve a cached URL with matching origin evidence, or return ``None``.

        ``authorize(record, origins)`` runs before object bytes are read and
        again before every later byte read of the returned view, evaluated
        against the policy's current state; its exception propagates unchanged.
        Direct bytes remain lazy. No read repairs a corrupt source object.

        :raises TypeError: An argument has the wrong type.
        :raises ValueError: The record declares no ``url``.
        :raises ResourceVerificationError: Present bytes fail verification.
        """
        _check_record(record, provenance)
        url = record.url
        if url is None:
            raise ValueError("cached requires a record with url")
        if not callable(authorize):
            raise TypeError("authorize must be callable")
        if not self.cache._object_path(record.sha256).exists():
            return None
        metadata = self.cache._read_metadata(record.sha256)
        origins = _select_origins(metadata._sorted_origins(), url)
        if not origins:
            return None
        authorize(record, origins)
        return _resolve(self._cached_source(record, url, provenance, origins, authorize=authorize))

    def put(
        self,
        record: ResourceRecord,
        data: ResourceData,
        *,
        provenance: ManifestProvenance | None = None,
        redirect_chain: tuple[str, ...] = (),
        refresh: bool = False,
        authorize: Callable[[ResourceRecord, tuple[ResourceOrigin, ...]], None] | None = None,
    ) -> ResolvedResource:
        """Verify and publish bytes retrieved elsewhere, with their URL evidence.

        ``redirect_chain`` contains intermediate hops. ``data.source_id`` is
        the final URL. Only ``refresh=True`` can replace a corrupt source
        object. If a selected member fails verification, the verified source
        stays cached. When *authorize* is supplied, the returned view keeps it
        and runs it before every later byte read, as :meth:`cached` does.

        :raises TypeError: An argument has the wrong type or *authorize* is not callable.
        :raises ValueError: The record declares no ``url``.
        :raises CatalogDefinitionError: A retrieval URL violates the HTTPS rule.
        :raises ResourceVerificationError: A pin, ZIP check, or limit fails.
        :raises OSError: A cache file cannot be read or written.
        :raises TimeoutError: The metadata lock could not be acquired in time.
        """
        _check_record(record, provenance)
        url = record.url
        if url is None:
            raise ValueError("put requires a record with url")
        if authorize is not None and not callable(authorize):
            raise TypeError("authorize must be callable or None")
        if type(data) is not ResourceData or type(data.content) is not bytes:
            raise TypeError("data must be a ResourceData with bytes content")
        _check_source(record, data.content, self.limits)
        path = self.cache._object_path(record.sha256)
        if refresh is True or not path.exists():
            _publish(path, data.content, record.sha256)
        else:
            existing = _read_file(path, record, self.limits, "source_bytes")
            _check_digest(
                sha256(existing).hexdigest(), record.sha256, f"cached resource {record.id}"
            )
        retrieved_origin = _retrieval_origin(url, redirect_chain, data.source_id, provenance)
        with self.cache._edit_metadata(record.sha256) as metadata:
            if refresh is True:
                metadata.origins = {
                    retained for retained in metadata.origins if retained[0][0] != url
                }
                members = self.cache._member_directory(record.sha256)
                for member in members.glob("*"):
                    member.unlink(missing_ok=True)
                metadata.entries.clear()
            metadata.origins.add((retrieved_origin.chain, retrieved_origin.source_id))
            origins = _select_origins(metadata._sorted_origins(), url)
        return _resolve(
            self._cached_source(
                record,
                url,
                provenance,
                origins,
                retrieved_url=data.source_id,
                authorize=authorize,
            )
        )

    def _cached_source(
        self,
        record: ResourceRecord,
        url: str,
        provenance: ManifestProvenance | None,
        origins: tuple[ResourceOrigin, ...],
        *,
        retrieved_url: str | None = None,
        authorize: Callable[[ResourceRecord, tuple[ResourceOrigin, ...]], None] | None = None,
    ) -> _Source:
        path = self.cache._object_path(record.sha256)
        reader = partial(_read_file, path, record, self.limits, "source_bytes")
        return _Source(
            record,
            url,
            provenance,
            self.limits,
            reader,
            self.cache,
            origins,
            retrieved_url,
            authorize,
        )


@dataclass(frozen=True, slots=True)
class _Source:
    record: ResourceRecord
    name: str
    provenance: ManifestProvenance | None
    limits: ResourceLimits
    read: Callable[[], bytes]
    cache: ResourceCache | None = None
    origins: tuple[ResourceOrigin, ...] = ()
    retrieved_url: str | None = None
    authorize: Callable[[ResourceRecord, tuple[ResourceOrigin, ...]], None] | None = None

    def _authorize(self) -> None:
        if self.authorize is not None:
            self.authorize(self.record, self.origins)

    def _read_verified(self) -> bytes:
        self._authorize()
        content = self.read()
        _check_source(self.record, content, self.limits)
        return content

    def _guarded(self, read: Callable[[], bytes]) -> Callable[[], bytes]:
        def guarded() -> bytes:
            self._authorize()
            return read()

        return guarded


def _check_record(record: ResourceRecord, provenance: ManifestProvenance | None) -> None:
    if not isinstance(record, ResourceRecord):
        raise TypeError("record must be a ResourceRecord")
    if provenance is not None and not isinstance(provenance, ManifestProvenance):
        raise TypeError("provenance must be a ManifestProvenance or None")


def _retrieval_origin(
    url: str,
    redirect_chain: tuple[str, ...],
    final_url: str,
    provenance: ManifestProvenance | None,
) -> ResourceOrigin:
    if not isinstance(redirect_chain, tuple) or not all(
        isinstance(hop, str) for hop in redirect_chain
    ):
        raise TypeError("redirect_chain must be a tuple of URL strings")
    if not isinstance(final_url, str):
        raise TypeError("source_id must be a URL string")
    hops = tuple(
        _retrieval_url(hop, ("redirect_chain", index)) for index, hop in enumerate(redirect_chain)
    )
    final = _retrieval_url(final_url, ("source_id",))
    return ResourceOrigin(
        (url, *hops, final), provenance.source_id if provenance is not None else None
    )


def _retrieval_url(url: str, path: tuple[str | int, ...]) -> str:
    try:
        return _resource_url(url)
    except CatalogDefinitionError as exc:
        raise CatalogDefinitionError(exc.message, path=path) from exc


def _select_origins(
    origins: list[tuple[tuple[str, ...], str | None]], url: str
) -> tuple[ResourceOrigin, ...]:
    return tuple(
        ResourceOrigin(chain, source_id) for chain, source_id in origins if chain[0] == url
    )


def _check_limit(
    record: ResourceRecord,
    limits: ResourceLimits,
    field: str,
    actual: int | float,
    unit: str,
) -> None:
    maximum = getattr(limits, field)
    if actual > maximum:
        message = (
            f"resource {record.id} has {actual} {unit}, more than ResourceLimits.{field}={maximum}"
        )
        raise ResourceVerificationError(
            message, remediation=Remediation(message, configuration_keys=(field,))
        )


def _check_digest(actual: str, expected: str, subject: str) -> None:
    if actual != expected:
        raise ResourceVerificationError(f"{subject} has SHA-256 {actual}, expected {expected}")


def _check_source(record: ResourceRecord, content: bytes, limits: ResourceLimits) -> None:
    size = len(content)
    _check_limit(record, limits, "source_bytes", size, "bytes")
    if record.byte_size is not None and size != record.byte_size:
        raise ResourceVerificationError(
            f"resource {record.id} has {size} bytes, expected byte_size={record.byte_size}"
        )
    _check_digest(sha256(content).hexdigest(), record.sha256, f"resource {record.id}")


def _read_bounded(stream: IO[bytes], maximum: int) -> bytes:
    remaining = maximum + 1
    chunks: list[bytes] = []
    while remaining:
        size = min(remaining, 1_048_576)
        chunk = stream.read(size)
        chunks.append(chunk)
        if len(chunk) != size:
            break
        remaining -= size
    return b"".join(chunks)


def _read_file(path: Path, record: ResourceRecord, limits: ResourceLimits, field: str) -> bytes:
    _check_limit(record, limits, field, path.stat().st_size, "bytes")
    with path.open("rb") as stream:
        content = _read_bounded(stream, getattr(limits, field))
    _check_limit(record, limits, field, len(content), "bytes")
    return content


def _package_path(path: str, provenance: ManifestProvenance | None) -> PackageLocator | None:
    """Return the package anchor of a package-backed path, or ``None`` for a file-backed one.

    A package-backed provenance never anchors a host path: an absolute path
    under it is a definition error even when the record itself was built
    without that evidence and a caller supplies it here.
    """
    if provenance is None or provenance.package is None:
        return None
    _package_relative_path(path, provenance)
    return provenance.package


def _package_source(package: PackageLocator, path: str) -> str:
    joined = posixpath.join(package.directory, path) if package.directory else path
    return f"package:{package.anchor}:{joined}"


def _local_source(record: ResourceRecord, path: str, provenance: ManifestProvenance | None) -> str:
    assert record.path is not None, "local views require a record path"
    package = _package_path(record.path, provenance)
    if package is not None:
        return _package_source(package, record.path)
    return path


def _local_anchors(
    record: ResourceRecord, provenance: ManifestProvenance | None
) -> tuple[str | None, PackageLocator | None]:
    path = record.path
    if provenance is None or path is None or Path(path).is_absolute():
        return None, None
    package = _package_path(path, provenance)
    if package is not None:
        return None, package
    return provenance.base_directory, None


def _resolve_file_path(path: Path, provenance: ManifestProvenance | None) -> Path:
    if path.is_absolute():
        return path.resolve()
    if provenance is None or provenance.base_directory is None:
        raise CatalogDefinitionError(
            "relative path resource requires a manifest base directory or package", path=("path",)
        )
    base = Path(provenance.base_directory).resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base):
        raise CatalogDefinitionError(
            "path resource escapes the manifest base directory", path=("path",)
        )
    return target


def _filesystem_path(member: Traversable) -> Path | None:
    """Return the filesystem path of *member*, or ``None`` for a virtual member."""
    if not hasattr(member, "__fspath__"):
        return None
    return Path(os.fspath(cast("os.PathLike[str]", member)))


def _is_symlink(resource: Traversable) -> bool:
    """Return whether *resource* reports itself as a symbolic link."""
    # ZIP paths require an existing archive entry before inspecting its mode.
    if isinstance(resource, zipfile.Path) and not resource.exists():
        return False
    predicate = getattr(resource, "is_symlink", None)
    return bool(predicate()) if callable(predicate) else False


def _contained_package_member(
    anchor: str, root: Traversable, parts: Sequence[str], label: str
) -> Traversable:
    """Return the package member at *parts* after verifying package containment.

    Filesystem-backed members are resolved with every symbolic link on the
    final member and each intermediate directory expanded, and the resolved
    member must remain beneath the resolved package root; the resolved path is
    returned so the read never follows a checked link again. Virtual
    traversables such as zip-imported packages have no host path to resolve, so
    a detectable ``is_symlink`` on the root, an intermediate node, or the member
    is rejected instead. Nothing is opened.

    :raises CatalogDefinitionError: The member resolves outside the package
        root, or follows a detectable symbolic link on a virtual traversable.
    """
    node = root
    nodes = [root]
    for part in parts:
        node = node.joinpath(part)
        nodes.append(node)
    root_path = _filesystem_path(root)
    member_path = _filesystem_path(node)
    if root_path is not None and member_path is not None:
        resolved = Path(os.path.realpath(member_path))
        if not resolved.is_relative_to(Path(os.path.realpath(root_path))):
            raise CatalogDefinitionError(
                f"package resource {label} resolves outside package {anchor}", path=("path",)
            )
        return resolved
    if any(_is_symlink(candidate) for candidate in nodes):
        raise CatalogDefinitionError(
            f"package resource {label} must not follow a symlink", path=("path",)
        )
    return node


def _read_package(
    package: PackageLocator,
    path: str,
    limits: ResourceLimits,
) -> bytes:
    root = importlib.resources.files(package.anchor)
    parts = (
        (*package.directory.split("/"), *path.split("/")) if package.directory else path.split("/")
    )
    joined = posixpath.join(package.directory, path) if package.directory else path
    member = _contained_package_member(package.anchor, root, parts, f"{package.anchor}:{joined}")
    if not member.is_file():
        raise FileNotFoundError(f"package resource {package.anchor}:{path} is not a file")
    with member.open("rb") as stream:
        return _read_bounded(stream, limits.source_bytes)


def _resolve(source: _Source) -> ResolvedResource:
    record = source.record
    if record.archive_entry is None:
        return _new_resource(source, record.id, record.sha256, source._read_verified)
    with _open_zip(source) as (archive, source_size):
        view = _new_archive(source, _index_zip(archive, source, source_size))
        if record.archive_entry not in view.entries:
            raise ResourceVerificationError(
                f"resource {record.id} has no ZIP file entry {record.archive_entry!r}"
            )
        return _resolve_member(view, archive, record.archive_entry, record.id, record.entry_sha256)


def _new_resource(
    source: _Source,
    record_id: CatalogId | None,
    digest: str,
    read: Callable[[], bytes],
    archive: ResolvedArchive | None = None,
    entry: str | None = None,
) -> ResolvedResource:
    value = object.__new__(ResolvedResource)
    base_directory, package = _local_anchors(source.record, source.provenance)
    object.__setattr__(value, "record_id", record_id)
    object.__setattr__(value, "source", source.name)
    object.__setattr__(value, "digest", digest)
    object.__setattr__(value, "source_digest", source.record.sha256)
    object.__setattr__(value, "archive_entry", entry)
    object.__setattr__(value, "provenance", source.provenance)
    object.__setattr__(value, "base_directory", base_directory)
    object.__setattr__(value, "package", package)
    object.__setattr__(value, "origins", source.origins)
    object.__setattr__(value, "_read", read)
    object.__setattr__(value, "_archive", archive)
    object.__setattr__(value, "_retrieved_url", source.retrieved_url)
    return value


def _new_archive(source: _Source, entries: dict[str, ArchiveEntry]) -> ResolvedArchive:
    value = object.__new__(ResolvedArchive)
    names = tuple(sorted(entries))
    object.__setattr__(value, "source", source.name)
    object.__setattr__(value, "digest", source.record.sha256)
    object.__setattr__(value, "record_id", source.record.id)
    object.__setattr__(value, "provenance", source.provenance)
    object.__setattr__(value, "entry_names", names)
    object.__setattr__(value, "entries", MappingProxyType({name: entries[name] for name in names}))
    object.__setattr__(value, "_source", source)
    return value


@contextmanager
def _open_zip(source: _Source) -> Iterator[tuple[zipfile.ZipFile, int]]:
    content = source._read_verified()
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            yield archive, len(content)
    except (zipfile.BadZipFile, NotImplementedError) as exc:
        raise ResourceVerificationError(
            f"resource {source.record.id} has an unreadable ZIP: {exc}"
        ) from exc


def _index_zip(
    archive: zipfile.ZipFile, source: _Source, source_size: int
) -> dict[str, ArchiveEntry]:
    infos = archive.infolist()
    entries: dict[str, ArchiveEntry] = {}
    total = 0
    for info in infos:
        if info.is_dir():
            continue
        name = _file_entry_name(info, source.record)
        if name in entries:
            raise ResourceVerificationError(
                f"resource {source.record.id} has duplicate ZIP entry {name!r}"
            )
        entries[name] = ArchiveEntry(name, info.file_size, info.CRC, info.date_time)
        total += info.file_size
    limits = source.limits
    record = source.record
    _check_limit(record, limits, "max_entries", len(infos), "ZIP entries")
    for entry in entries.values():
        _check_limit(
            record, limits, "member_bytes", entry.size, f"bytes in ZIP entry {entry.name!r}"
        )
    _check_limit(record, limits, "total_bytes", total, "declared ZIP member bytes")
    _check_limit(record, limits, "expansion_ratio", total / source_size, "ZIP expansion ratio")
    return entries


def _file_entry_name(info: zipfile.ZipInfo, record: ResourceRecord) -> str:
    subject = f"resource {record.id} ZIP entry {info.orig_filename!r}"
    try:
        name = validate_archive_entry(info.orig_filename)
    except CatalogDefinitionError as exc:
        raise ResourceVerificationError(f"{subject}: {exc.message}") from exc
    if info.flag_bits & 1:
        raise ResourceVerificationError(f"{subject} is encrypted")
    mode = stat.S_IFMT(info.external_attr >> 16)
    if info.create_system == 3 and mode not in (0, stat.S_IFREG):
        raise ResourceVerificationError(f"{subject} is not a regular file")
    # Use the running ZIP reader's own list of supported compression methods.
    try:
        zipfile._check_compression(info.compress_type)  # type: ignore[attr-defined]
    except (NotImplementedError, RuntimeError) as exc:
        raise ResourceVerificationError(
            f"{subject} uses unsupported ZIP compression: {exc}"
        ) from exc
    return name


def _read_zip_member(archive: zipfile.ZipFile, name: str, source: _Source) -> bytes:
    with archive.open(name) as stream:
        content = _read_bounded(stream, source.limits.member_bytes)
    _check_limit(
        source.record, source.limits, "member_bytes", len(content), f"bytes in ZIP entry {name!r}"
    )
    return content


def _read_local_member(source: _Source, name: str, digest: str) -> bytes:
    with _open_zip(source) as (archive, _):
        content = _read_zip_member(archive, name, source)
    _check_digest(
        sha256(content).hexdigest(), digest, f"ZIP entry {name!r} of resource {source.record.id}"
    )
    return content


def _read_cached_member(source: _Source, path: Path, name: str, digest: str) -> bytes:
    content = _read_file(path, source.record, source.limits, "member_bytes")
    _check_digest(
        sha256(content).hexdigest(), digest, f"ZIP entry {name!r} of resource {source.record.id}"
    )
    return content


def _resolve_member(
    view: ResolvedArchive,
    archive: zipfile.ZipFile,
    name: str,
    record_id: CatalogId | None,
    expected: str | None,
) -> ResolvedResource:
    source = view._source
    content = _read_zip_member(archive, name, source)
    digest = sha256(content).hexdigest()
    if expected is not None:
        _check_digest(digest, expected, f"ZIP entry {name!r} of resource {source.record.id}")
    if source.cache is None:
        reader: Callable[[], bytes] = partial(_read_local_member, source, name, digest)
    else:
        # Index evidence does not authenticate the binding from name to digest.
        # Capture it from the verified ZIP, then use the member file on reads.
        path = source.cache._member_path(view.digest, digest)
        with source.cache._edit_metadata(view.digest) as metadata:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                _publish(path, content, digest)
            else:
                _read_cached_member(source, path, name, digest)
            metadata.entries[name] = digest
        reader = source._guarded(partial(_read_cached_member, source, path, name, digest))
    return _new_resource(source, record_id, digest, reader, archive=view, entry=name)


def _materialized_path(root: Path, name: str) -> Path:
    parts = name.split("/")
    target = root.joinpath(*parts)
    if (
        target.parts != (*root.parts, *parts)
        or ".." in parts
        or (isinstance(root, PureWindowsPath) and any(_windows_reserved(part) for part in parts))
    ):
        raise ResourceVerificationError(f"resource path {name!r} cannot be materialized safely")
    return target


def _windows_reserved(part: str) -> bool:
    stem = part.partition(".")[0].rstrip(" ").upper()
    return (
        part.endswith((".", " "))
        or stem in _WINDOWS_DEVICES
        or any(char in '<>:"|?*' or ord(char) < 32 for char in part)
    )


@contextmanager
def _materialize_resource(resource: ResolvedResource) -> Iterator[Path]:
    if resource.archive_entry is not None:
        name = resource.archive_entry.rsplit("/", 1)[-1]
    elif resource.origins:
        name = urlsplit(resource.source).path.rsplit("/", 1)[-1]
    else:
        name = Path(resource.source).name
    content = resource.read_bytes()
    with TemporaryDirectory() as directory:
        path = _materialized_path(
            Path(directory), name if name not in ("", ".", "..") else "resource"
        )
        path.write_bytes(content)
        yield path


@contextmanager
def _materialize_archive(view: ResolvedArchive) -> Iterator[Path]:
    source = view._source
    _check_limit(
        source.record, source.limits, "max_materialized_files", len(view.entry_names), "ZIP files"
    )
    with TemporaryDirectory() as directory:
        root = Path(directory)
        with _open_zip(source) as (archive, _):
            total = 0
            for name in view.entry_names:
                content = _read_zip_member(archive, name, source)
                total += len(content)
                _check_limit(
                    source.record, source.limits, "total_bytes", total, "extracted ZIP member bytes"
                )
                path = _materialized_path(root, name)
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as stream:
                        stream.write(content)
                except (FileExistsError, NotADirectoryError) as exc:
                    raise ResourceVerificationError(
                        f"ZIP entry {name!r} conflicts with another entry"
                    ) from exc
                path.chmod(0o644)
        yield root
