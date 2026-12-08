"""Immutable byte-backed resources and their scoped views."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from types import MappingProxyType
from typing import TypeAlias, cast
from unicodedata import normalize

import pyxsd as _pyxsd
from pyxsd.pipeline.errors import ResourceFormatError, ResourceLimitError, ResourceUriError
from pyxsd.pipeline.values import FormatRef, SourceRef
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.nodes import XdmDocument

__all__ = ["PipelineResource", "ResourceBag", "ResourceBagLimits"]

_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_XmlCacheKey: TypeAlias = "tuple[_pyxsd.XmlParserPolicy | None, _pyxsd.XmlLimits | None]"


def _validate_uri(uri: str) -> None:
    if not uri:
        raise ResourceUriError("empty URI")
    if "\0" in uri:
        raise ResourceUriError(f"resource URI contains NUL: {uri!r}")
    if "\\" in uri:
        raise ResourceUriError(f"resource URI contains a backslash: {uri!r}")
    if uri.startswith("/"):
        raise ResourceUriError(f"resource URI is an absolute path: {uri!r}")
    if _URI_SCHEME.match(uri):
        raise ResourceUriError(f"resource URI has a scheme prefix: {uri!r}")
    parts = uri.split("/")
    if "" in parts:
        raise ResourceUriError(f"resource URI contains an empty segment: {uri!r}")
    if "." in parts or ".." in parts:
        raise ResourceUriError(f"resource URI contains a dot segment: {uri!r}")


def _checked_uri(uri: str) -> tuple[str, str]:
    if not isinstance(uri, str):
        raise TypeError("uri must be a string")
    uri = str.__str__(uri)
    try:
        uri.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ResourceUriError(f"resource URI must be valid UTF-8: {uri!r}") from exc
    _validate_uri(uri)
    normalized = normalize("NFKC", uri)
    if normalized != uri:
        _validate_uri(normalized)
    return uri, normalized.casefold()


@contextmanager
def _materialize(data: bytes) -> Iterator[Path]:
    with TemporaryDirectory() as directory:
        with NamedTemporaryFile(dir=directory, delete=False) as stream:
            stream.write(data)
            path = Path(stream.name)
        yield path


@dataclass(frozen=True, slots=True)
class ResourceBagLimits:
    """Inclusive entry count, per-entry byte count, and total byte count.

    :raises TypeError: If a limit is not an integer or is a boolean.
    :raises ValueError: If a limit is negative.
    """

    max_entries: int
    max_entry_bytes: int
    max_total_bytes: int

    def __post_init__(self) -> None:
        for name, value in (
            ("max_entries", self.max_entries),
            ("max_entry_bytes", self.max_entry_bytes),
            ("max_total_bytes", self.max_total_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            value = int.__int__(value)
            if value < 0:
                raise ValueError(f"{name} must be non-negative")
            object.__setattr__(self, name, value)


@dataclass(frozen=True, slots=True, eq=False, init=False)
class PipelineResource:
    """A byte-backed resource with a logical URI, digest, and origin.

    The byte and path views use the immutable bytes admitted to a bag, with
    no additional bag budget checks. The lazy XDM cache is for sequential use.
    """

    uri: str
    media_type: str | None
    format: FormatRef | None
    sha256: str
    origin: SourceRef
    _key: str = field(repr=False)
    _data: bytes = field(repr=False)
    _xdm_cache: dict[_XmlCacheKey, XdmDocument] = field(repr=False)

    def __init__(
        self,
        uri: str,
        data: bytes | bytearray | memoryview,
        *,
        media_type: str | None = None,
        format: FormatRef | None = None,
        origin: SourceRef,
    ) -> None:
        uri, key = _checked_uri(uri)
        buffer_type = type(data)
        if not issubclass(buffer_type, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes, bytearray, or memoryview")
        if type(origin) is not SourceRef:
            raise TypeError("origin must be a SourceRef")
        if format is not None and type(format) is not FormatRef:
            raise TypeError("format must be a FormatRef or None")
        if media_type is not None:
            if not isinstance(media_type, str):
                raise TypeError("media_type must be a string or None")
            media_type = str.__str__(media_type).strip().lower()
        # Snapshot the backing bytes using the built-in buffer methods. The
        # real type keeps subclass hooks out of both dispatch and conversion.
        if issubclass(buffer_type, bytes):
            content = bytes.__bytes__(cast(bytes, data))
        elif issubclass(buffer_type, bytearray):
            content = bytes(bytearray.copy(cast(bytearray, data)))
        else:
            content = cast(memoryview, data).tobytes()
        object.__setattr__(self, "uri", uri)
        object.__setattr__(self, "media_type", media_type)
        object.__setattr__(self, "format", format)
        object.__setattr__(self, "sha256", sha256(content).hexdigest())
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "_key", key)
        object.__setattr__(self, "_data", content)
        object.__setattr__(self, "_xdm_cache", {})

    @classmethod
    def from_bytes(
        cls,
        uri: str,
        data: bytes | bytearray | memoryview,
        *,
        media_type: str | None = None,
        format: FormatRef | None = None,
        origin: SourceRef,
    ) -> PipelineResource:
        """Capture immutable bytes and compute their SHA-256 digest.

        The URI retains its accepted spelling. A supplied media type is
        stripped and lowercased.

        :raises ~pyxsd.pipeline.errors.ResourceUriError: If the URI or its NFKC form is unsafe.
        :raises TypeError: If the URI, buffer, or metadata has the wrong type.
        """
        return cls(uri, data, media_type=media_type, format=format, origin=origin)

    def read_bytes(self) -> bytes:
        """Return the admitted bytes on every call without additional budget checks."""
        return self._data

    def to_xdm(
        self,
        *,
        xml_policy: _pyxsd.XmlParserPolicy | None = None,
        xml_limits: _pyxsd.XmlLimits | None = None,
    ) -> XdmDocument:
        """Parse as XML and reuse the document for equal parser arguments.

        The format's media type takes precedence over the resource's media
        type. With neither declaration, an ``.xml`` suffix (ignoring case)
        admits XML. XML syntax and parser policy or limit errors propagate.

        :raises ~pyxsd.pipeline.errors.ResourceFormatError: If the resource is not declared as XML
            and the URI does not qualify by extension.
        """
        media_type = self.format.media_type if self.format is not None else self.media_type
        if media_type is None:
            is_xml = self.uri.casefold().endswith(".xml")
        else:
            is_xml = media_type in ("application/xml", "text/xml") or media_type.endswith("+xml")
        if not is_xml:
            raise ResourceFormatError(f"resource {self.uri!r} is not XML")
        key = (xml_policy, xml_limits)
        document = self._xdm_cache.get(key)
        if document is None:
            index = SourceIndex(self.uri, self._data, policy=xml_policy, limits=xml_limits)
            document = XdmDocument.parse(self._data, source_index=index)
            self._xdm_cache[key] = document
        return document

    def materialize(self) -> AbstractContextManager[Path]:
        """Yield a file containing the admitted bytes without rechecking budgets.

        The file has a generated name in a fresh system temporary directory.
        The directory and its contents are removed when the context exits,
        even if the caller raises an exception.
        """
        return _materialize(self._data)


@dataclass(frozen=True, slots=True, eq=False, init=False)
class ResourceBag:
    """An immutable tuple of resources in admission order.

    URIs are indexed by their NFKC and case-folded spelling. Limits are
    checked during admission, including on replacement; ``None`` is unlimited.
    Admission stores the counted bytes of the base payload, so only exact
    :class:`PipelineResource` values are admitted.

    :raises ~pyxsd.pipeline.errors.ResourceUriError: If two entries have the same URI key.
    :raises ~pyxsd.pipeline.errors.ResourceLimitError: If admission would exceed a supplied limit.
    :raises TypeError: If a member is not a resource or the limits have the wrong type.
    """

    resources: tuple[PipelineResource, ...]
    _limits: ResourceBagLimits | None = field(repr=False)
    _positions: Mapping[str, int] = field(repr=False)

    def __init__(
        self, resources: Iterable[PipelineResource] = (), *, limits: ResourceBagLimits | None = None
    ) -> None:
        if limits is not None and type(limits) is not ResourceBagLimits:
            raise TypeError("limits must be a ResourceBagLimits or None")
        admitted: list[PipelineResource] = []
        positions: dict[str, int] = {}
        total_bytes = 0
        for resource in resources:
            if type(resource) is not PipelineResource:
                raise TypeError("resource must be a PipelineResource")
            prior_position = positions.get(resource._key)
            if prior_position is not None:
                prior = admitted[prior_position]
                if prior.uri == resource.uri:
                    raise ResourceUriError(f"duplicate resource URI: {resource.uri!r}")
                raise ResourceUriError(
                    f"resource URI collision: {prior.uri!r} and {resource.uri!r}"
                )
            if limits is not None:
                if len(admitted) >= limits.max_entries:
                    raise ResourceLimitError(
                        f"resource bag exceeds max_entries={limits.max_entries}"
                    )
                entry_bytes = len(resource._data)
                if entry_bytes > limits.max_entry_bytes:
                    raise ResourceLimitError(
                        f"resource {resource.uri!r} exceeds max_entry_bytes={limits.max_entry_bytes}"
                    )
                total_bytes += entry_bytes
                if total_bytes > limits.max_total_bytes:
                    raise ResourceLimitError(
                        f"resource bag exceeds max_total_bytes={limits.max_total_bytes}"
                    )
            positions[resource._key] = len(admitted)
            admitted.append(resource)
        object.__setattr__(self, "resources", tuple(admitted))
        object.__setattr__(self, "_limits", limits)
        object.__setattr__(self, "_positions", MappingProxyType(positions))

    def get(self, uri: str) -> PipelineResource:
        """Look up a resource by its validated, normalized URI.

        :raises TypeError: If the URI is not a string.
        :raises ~pyxsd.pipeline.errors.ResourceUriError: If the URI or its NFKC form is unsafe.
        :raises KeyError: If the URI key is not in the bag.
        """
        _, key = _checked_uri(uri)
        return self.resources[self._positions[key]]

    def replace(self, resource: PipelineResource) -> ResourceBag:
        """Return a new bag with the matching URI key replaced in place.

        :raises TypeError: If the replacement is not a resource.
        :raises KeyError: If the replacement URI key is not in the bag.
        :raises ~pyxsd.pipeline.errors.ResourceLimitError: If the new bag would exceed a limit.
        """
        if type(resource) is not PipelineResource:
            raise TypeError("resource must be a PipelineResource")
        position = self._positions[resource._key]
        return ResourceBag(
            (*self.resources[:position], resource, *self.resources[position + 1 :]),
            limits=self._limits,
        )
