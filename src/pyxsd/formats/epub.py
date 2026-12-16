"""Inspect EPUB 2/3 packages and import the selected OPF package document."""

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
from pyxsd.pipeline.adapters import AdapterContext, ImportOutcome
from pyxsd.pipeline.documents import Occurrence, PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError
from pyxsd.pipeline.values import DocumentProvenance, FormatRef
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import NodeKind, XdmNode
from pyxsd.xsd_data_types import Base64Binary

__all__ = [
    "EpubGuideReference",
    "EpubImportAdapter",
    "EpubManifestItem",
    "EpubPackageInfo",
    "EpubSpineItem",
]

_MEDIA_TYPE = "application/epub+zip"
_XDM_FORMAT = FormatRef(_MEDIA_TYPE, representation="xdm-document")
_CONTAINER_PART = "META-INF/container.xml"
_MIMETYPE_PART = "mimetype"
_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
_OPF_NS = "http://www.idpf.org/2007/opf"
_CONTAINER_ROOT = f"{{{_CONTAINER_NS}}}container"
_ROOTFILES = f"{{{_CONTAINER_NS}}}rootfiles"
_ROOTFILE = f"{{{_CONTAINER_NS}}}rootfile"
_PACKAGE = f"{{{_OPF_NS}}}package"
_ITEM = f"{{{_OPF_NS}}}item"
_ITEMREF = f"{{{_OPF_NS}}}itemref"
_REFERENCE = f"{{{_OPF_NS}}}reference"
_PACKAGE_LIMITS = PackageLimits()
_XML_WHITESPACE = str.maketrans("", "", " \t\r\n")

_MIMETYPE_MISSING = "mimetype-missing"
_MIMETYPE_NOT_FIRST = "mimetype-not-first"
_MIMETYPE_COMPRESSED = "mimetype-compressed"
_MIMETYPE_WRONG = "mimetype-wrong-value"


@dataclass(frozen=True, slots=True)
class EpubManifestItem:
    """One resource declared in an OPF manifest.

    ``href`` is kept exactly as declared as evidence and is never fetched.
    ``properties`` is the ordered tuple of whitespace-separated property
    tokens, including ``nav`` when the item is an EPUB 3 navigation document.
    """

    item_id: str
    href: str
    media_type: str
    properties: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "properties", tuple(self.properties))


@dataclass(frozen=True, slots=True)
class EpubSpineItem:
    """One OPF spine reference and its linear reading-order flag."""

    idref: str
    linear: bool


@dataclass(frozen=True, slots=True)
class EpubGuideReference:
    """One EPUB 2 guide reference with its declared type, target, and title."""

    rel_type: str
    href: str
    title: str | None = None


@dataclass(frozen=True, slots=True)
class EpubPackageInfo:
    """Typed metadata from one selected OPF package document.

    ``manifest``, ``spine``, ``guide``, ``navigation``, ``metadata``, and
    ``mimetype_issues`` are immutable tuples. ``navigation`` lists the hrefs of
    manifest items whose ``properties`` include ``nav`` followed by guide
    reference hrefs, preserving their source order. ``metadata`` contains
    ``(local-name, text)`` pairs for direct element children of the OPF
    metadata element in document order, with surrounding whitespace removed.

    ``mimetype`` is the decoded content of the ``mimetype`` entry, or ``None``
    when it is absent. ``mimetype_issues`` records nonconformance without
    rejecting the package: ``"mimetype-missing"``, ``"mimetype-not-first"``
    (not the first ZIP entry), ``"mimetype-compressed"`` (not stored), and
    ``"mimetype-wrong-value"`` (not exactly ``application/epub+zip``), in that
    order.
    """

    rootfile: str
    version: str | None
    manifest: tuple[EpubManifestItem, ...]
    spine: tuple[EpubSpineItem, ...]
    guide: tuple[EpubGuideReference, ...]
    navigation: tuple[str, ...]
    metadata: tuple[tuple[str, str], ...]
    mimetype: str | None
    mimetype_issues: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "manifest", tuple(self.manifest))
        object.__setattr__(self, "spine", tuple(self.spine))
        object.__setattr__(self, "guide", tuple(self.guide))
        object.__setattr__(self, "navigation", tuple(self.navigation))
        object.__setattr__(self, "metadata", tuple(self.metadata))
        object.__setattr__(self, "mimetype_issues", tuple(self.mimetype_issues))


@dataclass(frozen=True, slots=True)
class EpubImportAdapter:
    """Import an EPUB package occurrence using bounded, read-only inspection.

    The occurrence item is a ``xs:base64Binary`` atomic or a text node holding
    base64-encoded package bytes. The primary XDM tree is the selected OPF
    package document; spine documents and assets remain individual immutable
    resources in the document's resource bag. Manifest links are recorded as
    evidence only, and inspection never concatenates spine content, fetches
    resources, executes scripts, or extracts the archive.

    When the container declares multiple rootfiles, select one explicitly with
    ``rootfile`` using a normalized logical package path. Mimetype ordering,
    compression, and content issues are reported by :class:`EpubPackageInfo`
    instead of failing inspection.

    :raises TypeError: If the occurrence or context has the wrong type.
    :raises ~pyxsd.pipeline.errors.AdapterExecutionError: If the selected item
        is neither a binary atomic nor a text node.
    :raises PackageError: If the package, container, selected OPF, or required
        metadata is unsafe or malformed, or rootfile selection is ambiguous.
    :raises PackageLimitError: If package, base64, or XML budgets are exceeded.
    """

    adapter_id: str = "import.epub.xdm"
    rootfile: str | None = None
    limits: PackageLimits | None = None
    config_digest: str | None = None

    def import_occurrence(self, occurrence: Occurrence, context: AdapterContext) -> ImportOutcome:
        """Import the selected EPUB rendition and its complete resource package."""
        if type(occurrence) is not Occurrence:
            raise TypeError("occurrence must be an Occurrence")
        if type(context) is not AdapterContext:
            raise TypeError("context must be an AdapterContext")
        limits = self.limits if self.limits is not None else _PACKAGE_LIMITS
        data = self._package_bytes(occurrence, context, limits)
        package = PackageContents.from_bytes(data, media_type=_MEDIA_TYPE, limits=limits)
        mimetype, mimetype_issues = _mimetype(package)
        candidates = _rootfiles(package)
        rootfile = _select_rootfile(package, candidates, self.rootfile)
        tree = package.entry(rootfile).as_xdm()
        root = tree.root_element
        if root.name != _PACKAGE:
            raise PackageError(f"unexpected EPUB package root in {rootfile!r}")
        versions = _attributes(root)
        version = versions.get("version", "").strip() or None
        metadata = _metadata(root)
        manifest = _manifest(root)
        spine = _spine(root)
        guide = _guide(root)
        navigation = tuple(
            [item.href for item in manifest if "nav" in item.properties]
            + [reference.href for reference in guide]
        )
        info = EpubPackageInfo(
            rootfile,
            version,
            manifest,
            spine,
            guide,
            navigation,
            metadata,
            mimetype,
            mimetype_issues,
        )
        provenance = DocumentProvenance(
            occurrence.origin.source,
            (occurrence.origin,),
            action_id=context.action_id,
            details={"archive_sha256": package.archive_sha256, "rootfile": rootfile},
        )
        resources = package._resource_bag(None, _manifest_media_types(package, rootfile, manifest))
        document = PipelineDocument(
            (tree,),
            _XDM_FORMAT,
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
                raise PackageError("EPUB text must contain valid base64Binary") from exc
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
    if value != _MEDIA_TYPE:
        issues.append(_MIMETYPE_WRONG)
    return value, tuple(issues)


def _rootfiles(package: PackageContents) -> tuple[str, ...]:
    root = package.entry(_CONTAINER_PART).as_xdm().root_element
    if root.name != _CONTAINER_ROOT:
        raise PackageError("unexpected EPUB container root in META-INF/container.xml")
    paths: list[str] = []
    for child in root.children:
        if child.name != _ROOTFILES:
            continue
        for item in child.children:
            if item.name != _ROOTFILE:
                continue
            attributes = _attributes(item)
            full_path = attributes.get("full-path", "")
            if not full_path:
                raise PackageError("EPUB rootfile is missing full-path")
            normalized = package.resolve("", full_path)
            if normalized not in paths:
                paths.append(normalized)
    if not paths:
        raise PackageError("EPUB container has no rootfile")
    return tuple(paths)


def _select_rootfile(
    package: PackageContents, candidates: tuple[str, ...], requested: str | None
) -> str:
    if requested is not None:
        selected = package.resolve("", requested)
        if selected not in candidates:
            candidates_text = ", ".join(repr(path) for path in candidates)
            raise PackageError(
                f"EPUB rootfile must be declared by the container; candidates: {candidates_text}"
            )
        return selected
    if len(candidates) == 1:
        return candidates[0]
    candidates_text = ", ".join(repr(path) for path in candidates)
    raise PackageError(f"EPUB has multiple rootfiles; select one with rootfile=: {candidates_text}")


def _section(root: XdmNode, name: str) -> XdmNode:
    element = f"{{{_OPF_NS}}}{name}"
    matches = [child for child in root.children if child.name == element]
    if len(matches) != 1:
        raise PackageError(f"EPUB package document requires exactly one {name} element")
    return matches[0]


def _optional_section(root: XdmNode, name: str) -> XdmNode | None:
    element = f"{{{_OPF_NS}}}{name}"
    matches = [child for child in root.children if child.name == element]
    if len(matches) > 1:
        raise PackageError(f"EPUB package document has multiple {name} elements")
    if not matches:
        return None
    return matches[0]


def _metadata(root: XdmNode) -> tuple[tuple[str, str], ...]:
    section = _section(root, "metadata")
    entries: list[tuple[str, str]] = []
    for child in section.children:
        if child.kind is not NodeKind.ELEMENT:
            continue
        entries.append((cast(str, child.local_name), child.string_value.strip()))
    return tuple(entries)


def _manifest(root: XdmNode) -> tuple[EpubManifestItem, ...]:
    section = _section(root, "manifest")
    items: list[EpubManifestItem] = []
    identifiers: set[str] = set()
    for child in section.children:
        if child.name != _ITEM:
            continue
        attributes = _attributes(child)
        item_id = attributes.get("id", "")
        href = attributes.get("href", "")
        media_type = attributes.get("media-type", "")
        if not item_id or not href or not media_type or item_id in identifiers:
            raise PackageError("missing or duplicate EPUB manifest item metadata")
        identifiers.add(item_id)
        properties = tuple(attributes.get("properties", "").split())
        items.append(EpubManifestItem(item_id, href, media_type, properties))
    if not items:
        raise PackageError("EPUB manifest has no items")
    return tuple(items)


def _spine(root: XdmNode) -> tuple[EpubSpineItem, ...]:
    section = _section(root, "spine")
    items: list[EpubSpineItem] = []
    for child in section.children:
        if child.name != _ITEMREF:
            continue
        attributes = _attributes(child)
        idref = attributes.get("idref", "")
        if not idref:
            raise PackageError("EPUB spine item is missing idref")
        linear = attributes.get("linear", "yes")
        if linear == "yes":
            flag = True
        elif linear == "no":
            flag = False
        else:
            raise PackageError(f"invalid EPUB spine linear value: {linear!r}")
        items.append(EpubSpineItem(idref, flag))
    if not items:
        raise PackageError("EPUB spine has no items")
    return tuple(items)


def _guide(root: XdmNode) -> tuple[EpubGuideReference, ...]:
    section = _optional_section(root, "guide")
    if section is None:
        return ()
    references: list[EpubGuideReference] = []
    for child in section.children:
        if child.name != _REFERENCE:
            continue
        attributes = _attributes(child)
        rel_type = attributes.get("type", "")
        href = attributes.get("href", "")
        if not rel_type or not href:
            raise PackageError("EPUB guide reference requires type and href")
        references.append(EpubGuideReference(rel_type, href, attributes.get("title") or None))
    return tuple(references)


def _manifest_media_types(
    package: PackageContents, rootfile: str, manifest: tuple[EpubManifestItem, ...]
) -> dict[str, str]:
    media_types: dict[str, str] = {}
    for item in manifest:
        try:
            part = package.resolve(rootfile, item.href)
        except PackageError:
            continue
        media_types[part] = item.media_type
    return media_types
