"""Bounded, read-only access to ZIP document packages."""

from __future__ import annotations

import math
import stat
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from hashlib import sha256
from io import BytesIO
from struct import Struct
from types import MappingProxyType
from unicodedata import normalize
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline.errors import ResourceLimitError
from pyxsd.pipeline.resources import PipelineResource, ResourceBag, ResourceBagLimits
from pyxsd.pipeline.values import SourceRef
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

__all__ = ["PackageContents", "PackageEntry", "PackageError", "PackageLimitError", "PackageLimits"]

# Fixed-size portions of the ZIP records. ZipFile handles decoding of the
# admitted central directory, including filenames and ZIP64 extra fields.
_END = Struct("<4s4H2IH")
_ZIP64_LOCATOR = Struct("<4sIQI")
_ZIP64_END = Struct("<4sQ2H2I4Q")
_CENTRAL_ENTRY = Struct("<4s24x3H12x")
_LOCAL_ENTRY = Struct("<4s2x2H16x2H")
_ZIP_FLAGS = 0x080E  # UTF-8 names, data descriptor, and deflate options
_STRICT_XML = XmlParserPolicy.strict()
_MEDIA_TYPES = {
    "gif": "image/gif",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "png": "image/png",
    "rels": "application/vnd.openxmlformats-package.relationships+xml",
    "svg": "image/svg+xml",
    "xml": "application/xml",
}


class PackageError(PyXSDError):
    """A malformed or unsafe package, part, or part reference."""


class PackageLimitError(ResourcePolicyError):
    """An archive, member, or XML part exceeded a configured budget."""


@dataclass(frozen=True, slots=True)
class PackageLimits:
    """Inclusive limits for indexing ZIP metadata and reading XML parts.

    The compression ratio is expanded bytes divided by stored bytes, per
    entry. Empty entries have no expansion.

    :raises ValueError: If a size, count or depth is not a positive integer,
        or the ratio is not a finite number of at least one. Booleans are
        not accepted as numbers.
    """

    max_archive_bytes: int = 64 * 1024 * 1024
    max_entries: int = 4096
    max_entry_bytes: int = 32 * 1024 * 1024
    max_total_bytes: int = 128 * 1024 * 1024
    max_ratio: float = 100.0
    max_xml_bytes: int = 32 * 1024 * 1024
    max_xml_depth: int = 64

    def __post_init__(self) -> None:
        for limit in fields(self):
            if limit.name == "max_ratio":
                continue
            value = getattr(self, limit.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{limit.name} must be a positive integer")
        ratio = self.max_ratio
        if type(ratio) not in (int, float) or not 1 <= ratio < math.inf:
            raise ValueError("max_ratio must be finite and at least one")


def _check_size(value: int, limit: int, name: str) -> None:
    if value > limit:
        raise PackageLimitError(f"package exceeds {name}={limit}")


def _directory_start(data: bytes, limits: PackageLimits) -> int:
    """Bound the actual central directory count before ZipFile allocates entries."""
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - _END.size - 65535))
    if end < 0 or end + _END.size > len(data):
        raise PackageError("ZIP end record is missing or truncated")
    _, disk, central_disk, disk_count, count, size, start, comment = _END.unpack_from(data, end)
    if end + _END.size + comment != len(data):
        raise PackageError("ZIP end record has an invalid comment length")

    locator = end - _ZIP64_LOCATOR.size
    if locator >= 0 and data.startswith(b"PK\x06\x07", locator):
        _, zip64_disk, zip64_offset, disks = _ZIP64_LOCATOR.unpack_from(data, locator)
        end = locator - _ZIP64_END.size
        if zip64_disk != 0 or disks != 1 or zip64_offset != end:
            raise PackageError("invalid or split ZIP64 archive")
        signature, length, _, _, disk, central_disk, disk_count, count, size, start = (
            _ZIP64_END.unpack_from(data, end)
        )
        if signature != b"PK\x06\x06" or length != _ZIP64_END.size - 12:
            raise PackageError("invalid ZIP64 end record")

    if disk != 0 or central_disk != 0 or disk_count != count:
        raise PackageError("split ZIP archives are not supported")
    # Preflight must count the same directory the ZIP reader will index.
    if start + size != end:
        raise PackageError("ZIP central directory offset or size is inconsistent")
    _check_size(count, limits.max_entries, "max_entries")
    position = start
    actual = 0
    while position + _CENTRAL_ENTRY.size <= end:
        signature, name, extra, comment = _CENTRAL_ENTRY.unpack_from(data, position)
        if signature != b"PK\x01\x02":
            raise PackageError("invalid ZIP central directory entry")
        actual += 1
        _check_size(actual, limits.max_entries, "max_entries")
        position += _CENTRAL_ENTRY.size + name + extra + comment
    if position != end or actual != count:
        raise PackageError("ZIP central directory size or count is inconsistent")
    return start


def _path_parts(name: str) -> list[str]:
    # Check both spellings: ResourceBag also considers compatibility variants
    # equivalent and checks for unsafe segments after normalization.
    if any(character in name for character in "\0\\:?#"):
        raise PackageError(f"unsafe package path {name!r}")
    parts = name.split("/")
    if "" in parts:
        raise PackageError(f"package path has an empty segment: {name!r}")
    return parts


def _entry_key(name: str) -> str:
    normalized = normalize("NFKC", name)
    parts = _path_parts(name)
    normalized_parts = _path_parts(normalized)
    if {".", ".."}.intersection(parts + normalized_parts):
        raise PackageError(f"non-canonical package entry {name!r}")
    return normalized.casefold()


def _part_extension(name: str) -> str:
    leaf = name.rsplit("/", 1)[-1]
    return leaf.rpartition(".")[2].casefold() if "." in leaf else ""


def _data_start(data: bytes, info: ZipInfo, upper: int) -> int:
    offset = info.header_offset
    if offset < 0 or offset + _LOCAL_ENTRY.size > upper:
        raise PackageError(f"invalid local ZIP header for {info.orig_filename!r}")
    signature, flags, method, name_size, extra_size = _LOCAL_ENTRY.unpack_from(data, offset)
    if (signature, flags, method) != (b"PK\x03\x04", info.flag_bits, info.compress_type):
        raise PackageError(f"inconsistent local ZIP header for {info.orig_filename!r}")
    name_start = offset + _LOCAL_ENTRY.size
    name_end = name_start + name_size
    start = name_end + extra_size
    if start + info.compress_size > upper:
        raise PackageError(f"ZIP entry {info.orig_filename!r} overlaps another ZIP record")
    encoding = "utf-8" if flags & 0x800 else "cp437"
    if data[name_start:name_end] != info.orig_filename.encode(encoding):
        raise PackageError(f"inconsistent local ZIP name for {info.orig_filename!r}")
    return start


@dataclass(frozen=True, slots=True, eq=False)
class PackageEntry:
    """An immutable view of one regular ZIP member.

    ``media_type`` is a suffix-based hint. Instances share their package's
    immutable bytes; reads inflate the selected part without keeping a copy
    of the expanded data in the index.
    """

    name: str
    uncompressed_size: int
    compressed_size: int
    compression_method: int
    media_type: str
    _archive: bytes = field(repr=False)
    _start: int = field(repr=False)
    _crc: int = field(repr=False)
    _limits: PackageLimits = field(repr=False)
    _uri: str = field(repr=False)

    @property
    def sha256(self) -> str:
        """The SHA-256 digest of the bytes after size and CRC verification."""
        return sha256(self.read()).hexdigest()

    def read(self) -> bytes:
        """Return bytes after bounded decompression, size and CRC verification.

        :raises PackageError: If the member data is corrupt or disagrees
            with its directory metadata.
        """
        compressed = memoryview(self._archive)[self._start : self._start + self.compressed_size]
        if self.compression_method == ZIP_STORED:
            data = bytes(compressed)
        else:
            reader = zlib.decompressobj(-zlib.MAX_WBITS)
            try:
                # Do not let a deflate stream exceed its admitted size. One
                # extra byte distinguishes a dishonest size from a valid end.
                data = reader.decompress(compressed, self.uncompressed_size + 1)
            except zlib.error as exc:
                raise PackageError(f"invalid deflate data in {self.name!r}") from exc
            if not reader.eof or reader.unused_data:
                raise PackageError(f"invalid deflate boundary in {self.name!r}")
        if len(data) != self.uncompressed_size:
            raise PackageError(f"incorrect expanded size for {self.name!r}")
        if zlib.crc32(data) != self._crc:
            raise PackageError(f"CRC mismatch for {self.name!r}")
        return data

    def as_xdm(
        self, *, xml_policy: XmlParserPolicy | None = None, xml_limits: XmlLimits | None = None
    ) -> XdmDocument:
        """Parse the part as strict XML with its logical package URI.

        A supplied policy must be strict. Caller XML limits may lower the
        package byte or depth limit and may impose a separate element limit.

        :raises PackageError: If the part is corrupt, is not well-formed XML,
            or contains a forbidden declaration.
        :raises PackageLimitError: If an XML budget is exceeded.
        :raises ValueError: If the policy would permit DTDs or entities.
        """
        if xml_policy is not None and xml_policy != _STRICT_XML:
            raise ValueError("package XML requires a strict parser policy")
        requested = xml_limits or XmlLimits()
        max_bytes = min(self._limits.max_xml_bytes, requested.max_bytes or math.inf)
        max_depth = min(self._limits.max_xml_depth, requested.max_depth or math.inf)
        _check_size(self.uncompressed_size, int(max_bytes), "max_xml_bytes")
        limits = XmlLimits(max_depth=int(max_depth), max_elements=requested.max_elements)
        data = self.read()
        try:
            index = SourceIndex(self._uri, data, policy=_STRICT_XML, limits=limits)
            return XdmDocument.parse(data, source_index=index, document_uri=self._uri)
        except ResourcePolicyError as exc:
            # SourceIndex reports both parser denials and exceeded budgets as
            # ResourcePolicyError. Only its budget errors name an exceeded bound.
            message = str(exc)
            if message.startswith("the XML input exceeds "):
                raise PackageLimitError(f"{self.name!r}: {message}") from exc
            raise PackageError(f"{self.name!r}: {message}") from exc
        except (PyXSDError, LookupError, ValueError) as exc:
            raise PackageError(f"malformed XML in {self.name!r}: {exc}") from exc


@dataclass(frozen=True, slots=True, eq=False)
class PackageContents:
    """An immutable name index of regular parts in central-directory order."""

    media_type: str | None
    archive_sha256: str
    entries: tuple[PackageEntry, ...]
    _by_name: Mapping[str, PackageEntry] = field(repr=False)

    @classmethod
    def from_bytes(
        cls,
        data: bytes | bytearray | memoryview,
        *,
        media_type: str | None = None,
        limits: PackageLimits | None = None,
    ) -> PackageContents:
        """Snapshot and index an in-memory ZIP without expanding its payload.

        Stored and deflated regular files are supported. Safe empty directory
        markers count toward the entry budget but are not returned as parts.
        Caller media type is kept as evidence without sniffing part contents.

        :raises PackageError: If ZIP metadata is malformed or unsafe.
        :raises PackageLimitError: If metadata exceeds an archive budget.
        :raises TypeError: If *data* is not one of the accepted buffer types.
        """
        limits = limits or PackageLimits()
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("package data must be bytes, bytearray, or memoryview")
        view = memoryview(data)
        _check_size(view.nbytes, limits.max_archive_bytes, "max_archive_bytes")
        content = data if type(data) is bytes else view.tobytes()
        start = _directory_start(content, limits)
        digest = sha256(content).hexdigest()
        try:
            with ZipFile(BytesIO(content)) as archive:
                entries = _index_entries(content, start, archive.infolist(), digest, limits)
        except (BadZipFile, NotImplementedError, UnicodeError) as exc:
            raise PackageError(f"malformed ZIP metadata: {exc}") from exc
        return cls(media_type, digest, entries, MappingProxyType({e.name: e for e in entries}))

    def entry(self, name: str) -> PackageEntry:
        """Look up the exact logical name, or raise :exc:`PackageError`."""
        try:
            return self._by_name[name]
        except KeyError as exc:
            raise PackageError(f"package has no part named {name!r}") from exc

    def read(self, name: str) -> bytes:
        """Return the verified bytes of the named part."""
        return self.entry(name).read()

    def resolve(self, base: str, reference: str) -> str:
        """Resolve a relative logical name against the directory of *base*.

        The empty base names the package root. Dot segments in a reference
        may traverse inside the package; escapes, absolute paths, URLs and
        missing parts raise :exc:`PackageError`. Names are matched exactly
        without URI decoding.
        """
        if base:
            _entry_key(base)
        parents = base.split("/")[:-1]
        parts = _path_parts(reference)
        _path_parts(normalize("NFKC", reference))
        for part in parts:
            if part == "..":
                if not parents:
                    raise PackageError(f"package reference escapes its root: {reference!r}")
                parents.pop()
            elif part != ".":
                parents.append(part)
        return self.entry("/".join(parents)).name

    def resource_bag(self, *, limits: ResourceBagLimits | None = None) -> ResourceBag:
        """Read and verify all parts into immutable byte-backed resources.

        Resource URIs and origins carry the archive identity and exact part
        name; each origin also includes the verified member SHA-256.

        :raises PackageError: If any member fails integrity verification.
        :raises PackageLimitError: If a supplied bag budget is exceeded.
        """
        return self._resource_bag(limits, {})

    def _resource_bag(
        self, limits: ResourceBagLimits | None, media_types: Mapping[str, str]
    ) -> ResourceBag:
        try:
            return ResourceBag(
                (
                    _resource(entry, media_types.get(entry.name, entry.media_type))
                    for entry in self.entries
                ),
                limits=limits,
            )
        except ResourceLimitError as exc:
            raise PackageLimitError(str(exc)) from exc


def _index_entries(
    data: bytes, directory_start: int, infos: list[ZipInfo], digest: str, limits: PackageLimits
) -> tuple[PackageEntry, ...]:
    _check_size(len(infos), limits.max_entries, "max_entries")
    upper = directory_start
    local_bounds: dict[int, int] = {}
    for info in sorted(infos, key=lambda entry: entry.header_offset, reverse=True):
        local_bounds[info.header_offset] = upper
        upper = info.header_offset
    entries: list[PackageEntry] = []
    names: set[str] = set()
    total = 0
    for info in infos:
        directory = info.orig_filename.endswith("/")
        name = info.orig_filename.removesuffix("/")
        key = _entry_key(name)
        if key in names:
            raise PackageError(f"duplicate normalized ZIP name {name!r}")
        names.add(key)
        if info.volume != 0:
            raise PackageError(f"ZIP entry {name!r} belongs to another disk")
        if info.flag_bits & ~_ZIP_FLAGS:
            raise PackageError(f"ZIP entry {name!r} uses encryption or unsupported flags")
        if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
            raise PackageError(f"unsupported compression method for {name!r}")
        mode = stat.S_IFMT(info.external_attr >> 16)
        if mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
            raise PackageError(f"ZIP entry {name!r} is not a regular part or directory")
        if info.compress_type == ZIP_STORED and info.compress_size != info.file_size:
            raise PackageError(f"stored ZIP entry {name!r} has inconsistent sizes")
        if info.file_size > info.compress_size * limits.max_ratio:
            raise PackageLimitError(f"ZIP entry {name!r} exceeds max_ratio={limits.max_ratio}")
        _check_size(info.file_size, limits.max_entry_bytes, "max_entry_bytes")
        total += info.file_size
        _check_size(total, limits.max_total_bytes, "max_total_bytes")
        start = _data_start(data, info, local_bounds[info.header_offset])
        if directory:
            if info.file_size:
                raise PackageError(f"ZIP directory {name!r} contains data")
            continue
        entries.append(
            PackageEntry(
                name,
                info.file_size,
                info.compress_size,
                info.compress_type,
                _MEDIA_TYPES.get(_part_extension(name), "application/octet-stream"),
                data,
                start,
                info.CRC,
                limits,
                f"package/{digest}/{name}",
            )
        )
    return tuple(entries)


def _resource(entry: PackageEntry, media_type: str) -> PipelineResource:
    data = entry.read()
    origin = SourceRef(entry._uri, entry._uri, sha256(data).hexdigest())
    return PipelineResource.from_bytes(entry._uri, data, media_type=media_type, origin=origin)
