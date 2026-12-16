"""Inspect compressed MusicXML packages and import the first score rootfile."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast
from zipfile import ZIP_STORED

from pyxsd.formats.package import (
    PackageContents,
    PackageError,
    PackageLimitError,
    PackageLimits,
)
from pyxsd.media_types import normalize_media_type
from pyxsd.pipeline.adapters import AdapterContext, ImportOutcome
from pyxsd.pipeline.documents import Occurrence, PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError
from pyxsd.pipeline.values import DocumentProvenance, FormatRef
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import NodeKind, XdmNode
from pyxsd.xsd_data_types import Base64Binary

__all__ = [
    "MXL_FORMAT",
    "MXL_PACKAGE_MEDIA_TYPE",
    "MXL_SCORE_MEDIA_TYPE",
    "MxlImportAdapter",
    "MxlPackageInfo",
]

#: The registered media type for compressed MusicXML packages.
MXL_PACKAGE_MEDIA_TYPE = "application/vnd.recordare.musicxml"
#: The registered media type for uncompressed MusicXML scores.
MXL_SCORE_MEDIA_TYPE = "application/vnd.recordare.musicxml+xml"
#: The runtime format of an imported score document.
MXL_FORMAT = FormatRef(MXL_SCORE_MEDIA_TYPE, representation="xdm-document")
_CONTAINER_PART = "META-INF/container.xml"
_MIMETYPE_PART = "mimetype"
_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
_SCORE_ROOTS = frozenset({"score-partwise", "score-timewise", "opus"})
_PACKAGE_LIMITS = PackageLimits()
_XML_WHITESPACE = str.maketrans("", "", " \t\r\n")

_MIMETYPE_MISSING = "mimetype-missing"
_MIMETYPE_NOT_FIRST = "mimetype-not-first"
_MIMETYPE_COMPRESSED = "mimetype-compressed"
_MIMETYPE_WRONG = "mimetype-wrong-value"


@dataclass(frozen=True, slots=True)
class MxlPackageInfo:
    """Typed evidence from one compressed MusicXML package.

    ``rootfile`` is the normalized logical path of the first rootfile, and
    ``root_name`` is its document element's local name (``score-partwise``,
    ``score-timewise``, or ``opus``). ``mimetype`` is the decoded content of
    the ``mimetype`` entry, or ``None`` when it is absent.
    ``mimetype_issues`` is an immutable tuple of nonconformance codes:
    ``"mimetype-missing"``, ``"mimetype-not-first"`` (not the first ZIP
    entry), ``"mimetype-compressed"`` (not stored), and
    ``"mimetype-wrong-value"`` (not exactly
    ``application/vnd.recordare.musicxml``), in that order. Legacy packages
    without a mimetype entry remain inspectable.
    """

    rootfile: str
    root_name: str
    mimetype: str | None
    mimetype_issues: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "mimetype_issues", tuple(self.mimetype_issues))


@dataclass(frozen=True, slots=True)
class MxlImportAdapter:
    """Import a compressed MusicXML occurrence using bounded, read-only inspection.

    The occurrence item is a ``xs:base64Binary`` atomic or a text node holding
    base64-encoded package bytes. The primary XDM tree is the XML score named
    by the first ``rootfile`` in ``META-INF/container.xml``; its document
    element must have the local name ``score-partwise``, ``score-timewise``,
    or ``opus``. Alternate rootfiles, PDF and audio renditions, images, and
    other assets remain individual immutable resources in the document's
    resource bag. Only the container and the selected rootfile are parsed as
    XML, and inspection never extracts the archive, fetches resources, or
    processes DTDs or external entities.

    Mimetype ordering, compression, and content issues are recorded by
    :class:`MxlPackageInfo` instead of failing inspection, so older packages
    without a mimetype entry remain inspectable when otherwise safe.

    :raises TypeError: If the occurrence or context has the wrong type.
    :raises ~pyxsd.pipeline.errors.AdapterExecutionError: If the selected item
        is neither a binary atomic nor a text node.
    :raises PackageError: If the package, container, or selected score is
        unsafe or malformed, the first rootfile is absent or uses a
        non-MusicXML media type, or a rootfile declaration is invalid.
    :raises PackageLimitError: If package, base64, or XML budgets are exceeded.
    """

    adapter_id: str = "import.musicxml.mxl"
    limits: PackageLimits | None = None
    config_digest: str | None = None

    def import_occurrence(self, occurrence: Occurrence, context: AdapterContext) -> ImportOutcome:
        """Import the first MusicXML rootfile and the complete resource package."""
        if type(occurrence) is not Occurrence:
            raise TypeError("occurrence must be an Occurrence")
        if type(context) is not AdapterContext:
            raise TypeError("context must be an AdapterContext")
        limits = self.limits if self.limits is not None else _PACKAGE_LIMITS
        data = self._package_bytes(occurrence, context, limits)
        package = PackageContents.from_bytes(data, media_type=MXL_PACKAGE_MEDIA_TYPE, limits=limits)
        mimetype, mimetype_issues = _mimetype(package)
        rootfiles = _rootfiles(package)
        rootfile, _ = rootfiles[0]
        tree = package.entry(rootfile).as_xdm()
        root = tree.root_element
        local_name = cast(str, root.local_name)
        if local_name not in _SCORE_ROOTS:
            raise PackageError(f"unexpected MusicXML root element in {rootfile!r}")
        info = MxlPackageInfo(rootfile, local_name, mimetype, mimetype_issues)
        provenance = DocumentProvenance(
            occurrence.origin.source,
            (occurrence.origin,),
            action_id=context.action_id,
            details={"archive_sha256": package.archive_sha256, "rootfile": rootfile},
        )
        resources = package._resource_bag(None, dict(rootfiles))
        document = PipelineDocument(
            (tree,),
            MXL_FORMAT,
            provenance=provenance,
            resources=resources,
        )
        return ImportOutcome(document, native=info)

    def _package_bytes(
        self, occurrence: Occurrence, context: AdapterContext, limits: PackageLimits
    ) -> bytes:
        item = occurrence.item
        max_bytes = limits.max_archive_bytes
        if isinstance(item, XdmAtomic) and isinstance(item.value, Base64Binary):
            _check_base64_size(item.value, max_bytes)
            return item.value.to_bytes()
        if isinstance(item, XdmNode) and item.kind is NodeKind.TEXT:
            lexical = item.string_value.translate(_XML_WHITESPACE)
            _check_base64_size(lexical, max_bytes)
            try:
                return Base64Binary(lexical).to_bytes()
            except TypeError as exc:
                raise PackageError("MXL text must contain valid base64Binary") from exc
        raise AdapterExecutionError(
            f"action {context.action_id!r} requires a base64Binary atomic or text node",
            adapter_id=self.adapter_id,
            reason="shape",
        )


def _check_base64_size(lexical: str, max_bytes: int) -> None:
    if len(lexical) > 4 * ((max_bytes + 2) // 3):
        raise PackageLimitError(f"package exceeds max_archive_bytes={max_bytes}")


def _attributes(node: XdmNode) -> dict[str, str]:
    return {cast(str, attribute.name): attribute.string_value for attribute in node.attributes}


def _mimetype(package: PackageContents) -> tuple[str | None, tuple[str, ...]]:
    try:
        entry = package.entry(_MIMETYPE_PART)
    except PackageError:
        return None, (_MIMETYPE_MISSING,)
    issues: list[str] = []
    if package.entries[0] is not entry:
        issues.append(_MIMETYPE_NOT_FIRST)
    if entry.compression_method != ZIP_STORED:
        issues.append(_MIMETYPE_COMPRESSED)
    value = entry.read().decode("utf-8", errors="replace")
    if value != MXL_PACKAGE_MEDIA_TYPE:
        issues.append(_MIMETYPE_WRONG)
    return value, tuple(issues)


def _rootfiles(package: PackageContents) -> tuple[tuple[str, str], ...]:
    root = package.entry(_CONTAINER_PART).as_xdm().root_element
    namespace = root.namespace_uri
    if root.local_name != "container" or namespace not in (None, _CONTAINER_NS):
        raise PackageError("unexpected MusicXML container root in META-INF/container.xml")
    prefix = "" if namespace is None else f"{{{namespace}}}"
    rootfiles = [child for child in root.children if child.name == f"{prefix}rootfiles"]
    if len(rootfiles) != 1:
        raise PackageError("MusicXML container requires exactly one rootfiles element")
    declarations = [child for child in rootfiles[0].children if child.name == f"{prefix}rootfile"]
    if not declarations:
        raise PackageError("MusicXML container has no rootfile")
    resolved: list[tuple[str, str]] = []
    for index, declaration in enumerate(declarations):
        attributes = _attributes(declaration)
        full_path = attributes.get("full-path", "")
        if not full_path:
            raise PackageError("MusicXML rootfile is missing full-path")
        declared = attributes.get("media-type")
        media_type = declared if declared is not None else MXL_SCORE_MEDIA_TYPE
        if index == 0 and normalize_media_type(media_type) != MXL_SCORE_MEDIA_TYPE:
            raise PackageError(f"MusicXML first rootfile has unsupported media-type {declared!r}")
        resolved.append((package.resolve("", full_path), media_type))
    return tuple(resolved)
