"""Import WordprocessingML and its original package parts into a pipeline."""

from __future__ import annotations

from dataclasses import dataclass

from pyxsd.formats.package import (
    PackageContents,
    PackageError,
    PackageLimitError,
    PackageLimits,
    _part_extension,
)
from pyxsd.pipeline.adapters import AdapterContext, ImportOutcome
from pyxsd.pipeline.documents import Occurrence, PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError
from pyxsd.pipeline.values import DocumentProvenance, FormatRef
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import NodeKind, XdmNode
from pyxsd.xsd_data_types import Base64Binary

__all__ = ["DocxImportAdapter", "DocxPackageInfo", "PackageRelationship"]

_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_BINARY_FORMAT = FormatRef(_MEDIA_TYPE, representation="binary")
_XDM_FORMAT = FormatRef(_MEDIA_TYPE, representation="xdm-document")
_MAIN_PART = "word/document.xml"
_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_TYPE_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_OFFICE_DOCUMENT = frozenset(
    {
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
        "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument",
    }
)
_PACKAGE_LIMITS = PackageLimits()
_XML_WHITESPACE = str.maketrans("", "", " \t\r\n")


@dataclass(frozen=True, slots=True)
class PackageRelationship:
    """A root relationship with a logical part name or an external target.

    External targets are kept as declared and are never retrieved.
    """

    id: str
    rel_type: str
    target: str
    external: bool


@dataclass(frozen=True, slots=True)
class DocxPackageInfo:
    """The main part name, root relationships in source order, and binary format."""

    main_part: str
    relationships: tuple[PackageRelationship, ...]
    format: FormatRef


@dataclass(frozen=True, slots=True)
class DocxImportAdapter:
    """Import a DOCX occurrence using the default :class:`.PackageLimits`.

    The primary XDM tree is the WordprocessingML document. All original
    parts, including metadata and the main part, remain available as
    byte-backed pipeline resources.
    """

    adapter_id: str = "import.docx.xdm"
    config_digest: str | None = None

    def import_occurrence(self, occurrence: Occurrence, context: AdapterContext) -> ImportOutcome:
        """Import a binary atomic or a text node containing XML Schema base64.

        :raises TypeError: If the occurrence or context has the wrong type.
        :raises ~pyxsd.pipeline.errors.AdapterExecutionError: If the selected item
            is neither a binary atomic nor a text node.
        :raises PackageError: If the bytes or required package parts are unsafe
            or malformed, or the unique officeDocument relationship does not
            target ``word/document.xml``.
        :raises PackageLimitError: If package or XML budgets are exceeded.
        """
        if type(occurrence) is not Occurrence:
            raise TypeError("occurrence must be an Occurrence")
        if type(context) is not AdapterContext:
            raise TypeError("context must be an AdapterContext")
        data = self._package_bytes(occurrence, context)
        package = PackageContents.from_bytes(data, media_type=_MEDIA_TYPE, limits=_PACKAGE_LIMITS)
        media_types = _content_types(package)
        relationships = _relationships(package)
        office = [rel for rel in relationships if rel.rel_type in _OFFICE_DOCUMENT]
        if len(office) != 1:
            raise PackageError("DOCX requires exactly one officeDocument relationship")
        (main,) = office
        if main.external or main.target != _MAIN_PART:
            raise PackageError(f"DOCX officeDocument relationship must target {_MAIN_PART!r}")
        tree = package.entry(main.target).as_xdm()
        provenance = DocumentProvenance(
            occurrence.origin.source,
            (occurrence.origin,),
            action_id=context.action_id,
            details={"archive_sha256": package.archive_sha256, "main_part": main.target},
        )
        doc = PipelineDocument(
            (tree,),
            _XDM_FORMAT,
            provenance=provenance,
            resources=package._resource_bag(None, media_types),
        )
        return ImportOutcome(
            doc, native=DocxPackageInfo(main.target, relationships, _BINARY_FORMAT)
        )

    def _package_bytes(self, occurrence: Occurrence, context: AdapterContext) -> bytes:
        item = occurrence.item
        if isinstance(item, XdmAtomic) and isinstance(item.value, Base64Binary):
            _check_base64_size(item.value)
            return item.value.to_bytes()
        if isinstance(item, XdmNode) and item.kind is NodeKind.TEXT:
            lexical = item.string_value.translate(_XML_WHITESPACE)
            _check_base64_size(lexical)
            try:
                return Base64Binary(lexical).to_bytes()
            except TypeError as exc:
                raise PackageError("DOCX text must contain valid base64Binary") from exc
        raise AdapterExecutionError(
            f"action {context.action_id!r} requires a base64Binary atomic or text node",
            adapter_id=self.adapter_id,
            reason="shape",
        )


def _check_base64_size(lexical: str) -> None:
    max_bytes = _PACKAGE_LIMITS.max_archive_bytes
    if len(lexical) > 4 * ((max_bytes + 2) // 3):
        raise PackageLimitError(f"package exceeds max_archive_bytes={max_bytes}")


def _part_root(package: PackageContents, part: str, name: str) -> XdmNode:
    root = package.entry(part).as_xdm().root_element
    if root.name != name:
        raise PackageError(f"unexpected DOCX metadata root in {part!r}")
    return root


def _content_types(package: PackageContents) -> dict[str, str]:
    root = _part_root(package, "[Content_Types].xml", f"{_TYPE_NS}Types")
    defaults: dict[str, str] = {}
    overrides: dict[str, str] = {}
    for child in root.children:
        attrs = {attr.name: attr.string_value for attr in child.attributes}
        if child.name == f"{_TYPE_NS}Default":
            key = attrs.get("Extension", "").casefold()
            declarations = defaults
        elif child.name == f"{_TYPE_NS}Override":
            part_name = attrs.get("PartName", "")
            if not part_name.startswith("/"):
                raise PackageError("DOCX content-type override requires an absolute part name")
            key = package.entry(part_name[1:]).name
            declarations = overrides
        else:
            continue
        media = attrs.get("ContentType", "").strip()
        if not key or not media or key in declarations:
            raise PackageError("missing or duplicate DOCX content-type declaration")
        declarations[key] = media
    return {
        entry.name: overrides.get(
            entry.name, defaults.get(_part_extension(entry.name), entry.media_type)
        )
        for entry in package.entries
    }


def _relationships(package: PackageContents) -> tuple[PackageRelationship, ...]:
    root = _part_root(package, "_rels/.rels", f"{_REL_NS}Relationships")
    relations: list[PackageRelationship] = []
    ids: set[str] = set()
    for child in root.children:
        if child.name != f"{_REL_NS}Relationship":
            continue
        attrs = {attr.name: attr.string_value for attr in child.attributes}
        rel_id = attrs.get("Id", "")
        rel_type = attrs.get("Type", "")
        target = attrs.get("Target", "")
        mode = attrs.get("TargetMode", "Internal")
        if not rel_id or not rel_type or not target or rel_id in ids:
            raise PackageError("missing or duplicate DOCX relationship metadata")
        if mode not in ("External", "Internal"):
            raise PackageError(f"invalid DOCX relationship target mode: {mode!r}")
        ids.add(rel_id)
        external = mode == "External"
        if not external:
            # _rels/.rels is a package-level relationship part. Its source
            # is the package root, not the directory holding the .rels file.
            target = package.resolve("", target.removeprefix("/"))
        relations.append(PackageRelationship(rel_id, rel_type, target, external))
    return tuple(relations)
