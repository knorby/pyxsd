"""Read-only format detection over admitted XDM and resource metadata."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from json import dumps
from operator import attrgetter
from typing import cast
from urllib.parse import urlsplit

from pyxsd.associations import (
    AssociationCompiler,
    AssociationReport,
    AssociationSettings,
    CatalogAssociation,
    HintMode,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind
from pyxsd.catalog.records import FormatRecord
from pyxsd.media_types import normalize_media_type
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.values import FormatRef, SourceRef
from pyxsd.xdm import XdmAtomic, XdmMap
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xsd_data_types import Base64Binary

__all__ = [
    "DetectionEvidence",
    "FormatCandidate",
    "FormatInspection",
    "FormatRegistry",
    "FormatSelection",
    "Inspection",
]

_ASSOCIATION_TARGETS = frozenset(
    {CatalogAssociation.target, StylesheetAssociation.target, XmlModelAssociation.target}
)
_INSPECT_SETTINGS = AssociationSettings()
_MAGIC_PREFIXES = {
    "application/pdf": (b"%PDF-",),
    "application/zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
}


@dataclass(frozen=True, slots=True)
class DetectionEvidence:
    """An observation with an integer ranking weight and a named origin."""

    code: str
    value: str
    weight: int
    origin: str


@dataclass(frozen=True, slots=True)
class FormatCandidate:
    """A format identified by its canonical catalog ID or complete runtime value.

    ``score`` ranks candidates; it is not a probability. ``evidence`` is
    snapshotted into a tuple.
    """

    candidate_id: str
    format: FormatRef
    record_id: CatalogId | None
    score: int
    evidence: tuple[DetectionEvidence, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", tuple(self.evidence))


@dataclass(frozen=True, slots=True)
class FormatSelection:
    """A source format picked by the caller for later route construction."""

    candidate: FormatCandidate
    explicit: bool


@dataclass(frozen=True, slots=True)
class FormatInspection:
    """Ranked candidates and whether their best score is shared.

    ``selected`` is populated only when the caller declares a source format
    at inspection. Calling :meth:`select` returns a selection independently.
    """

    candidates: tuple[FormatCandidate, ...]
    selected: FormatSelection | None
    ambiguous: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))

    def select(self, candidate_id: str) -> FormatSelection:
        """Select a candidate from these results without changing them.

        :raises KeyError: The ID does not identify a candidate in this inspection.
        """
        for candidate in self.candidates:
            if candidate.candidate_id == candidate_id:
                return FormatSelection(candidate, explicit=True)
        raise KeyError(candidate_id)


@dataclass(frozen=True, slots=True)
class Inspection:
    """A source's format candidates and unresolved D5 association report.

    ``source`` carries the provenance identity, base URI, and digest when
    known. ``association_pis`` preserves full target/content pairs, even for
    ignored or malformed association PIs, in document order.
    """

    formats: FormatInspection
    associations: AssociationReport
    source: SourceRef
    association_pis: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "association_pis", tuple(self.association_pis))

    def select(self, candidate_id: str) -> FormatSelection:
        """Select a candidate by ID, or raise :exc:`KeyError` if absent."""
        return self.formats.select(candidate_id)


def _candidate(
    format: FormatRef, record_id: CatalogId | None, evidence: Iterable[DetectionEvidence]
) -> FormatCandidate:
    # Compact JSON distinguishes absent fields from text and preserves their boundaries.
    identity = (
        str(record_id)
        if record_id is not None
        else dumps(
            (
                normalize_media_type(format.media_type),
                format.profile,
                format.version,
                format.packaging,
                format.catalog_id,
                format.representation,
            ),
            separators=(",", ":"),
        )
    )
    candidate_id = f"candidate-{sha256(identity.encode('utf-8')).hexdigest()[:24]}"
    ordered = tuple(sorted(evidence, key=attrgetter("code", "value", "origin", "weight")))
    return FormatCandidate(
        candidate_id, format, record_id, sum(item.weight for item in ordered), ordered
    )


def _declared(format: FormatRef) -> FormatInspection:
    record_id = None
    if format.catalog_id is not None:
        record_id = CatalogId.parse(format.catalog_id)
        if record_id.kind is not CatalogKind.FORMAT:
            raise ValueError("source_format.catalog_id must identify a format")
    candidate = _candidate(
        format, record_id, (DetectionEvidence("declared-format", format.media_type, 0, "caller"),)
    )
    return FormatInspection(
        (candidate,), FormatSelection(candidate, explicit=True), ambiguous=False
    )


def _shape(document: PipelineDocument) -> tuple[str, XdmNode | None, bytes | None]:
    if len(document.xdm) == 1:
        (item,) = document.xdm
        if isinstance(item, XdmDocument):
            return "xdm-document", item, None
        if isinstance(item, XdmNode) and item.kind is NodeKind.ELEMENT:
            return "xdm-document", item, None
        if isinstance(item, XdmMap):
            return "xdm-map", None, None
        if isinstance(item, XdmAtomic) and isinstance(item.value, Base64Binary):
            return "binary", None, item.value.to_bytes()
    return "xdm-sequence", None, None


def _source(source: SourceRef, node: XdmNode | None, binary: bytes | None) -> SourceRef:
    digest = source.sha256
    base = source.base_uri
    if node is not None:
        xml = node.document
        base = base or xml.base_uri or xml.document_uri
        if digest is None and xml.source_index.content:
            digest = xml.source_index.digest
    elif digest is None and binary is not None:
        digest = sha256(binary).hexdigest()
    if digest == source.sha256 and base == source.base_uri:
        return source
    return replace(source, sha256=digest, base_uri=base)


def _source_path(source_id: str) -> str:
    try:
        return urlsplit(source_id).path.lower()
    except ValueError:
        # SourceRef also admits opaque display names that need not parse as URIs.
        return source_id.lower()


def _association_evidence(report: AssociationReport) -> Iterable[DetectionEvidence]:
    # A hint is diagnostic context shared by XML formats; its occurrence or
    # repetition does not establish the format or change its ranking.
    for association in report.associations:
        if isinstance(association, XsdAssociation):
            yield DetectionEvidence("association", association.href, 0, f"xsi:{association.source}")
        else:
            yield DetectionEvidence("association", association.content, 0, association.target)


def _zip_members(binary: bytes) -> frozenset[str]:
    from pyxsd.formats.package import PackageContents, PackageError, PackageLimitError

    try:
        package = PackageContents.from_bytes(binary)
    except (PackageError, PackageLimitError):
        return frozenset()
    return frozenset(entry.name for entry in package.entries)


def _observations(
    record: FormatRecord,
    media: str,
    source_path: str,
    root: XdmNode | None,
    binary: bytes | None,
    members: frozenset[str],
) -> Iterable[DetectionEvidence]:
    if record.media_type is not None and record.media_type == media:
        yield DetectionEvidence("media-type", record.media_type, 20, "document-format")
    suffixes = (suffix for suffix in record.extensions if source_path.endswith(f".{suffix}"))
    suffix = max(suffixes, key=len, default=None)
    if suffix is not None:
        yield DetectionEvidence("suffix", suffix, 10, "source-id")
    if binary is not None:
        for prefix in _MAGIC_PREFIXES.get(record.media_type or "", ()):
            if binary.startswith(prefix):
                yield DetectionEvidence("magic-bytes", prefix.hex(), 80, "xdm-binary")
    if record.package_members and members.issuperset(record.package_members):
        for member in record.package_members:
            yield DetectionEvidence("package-member", member, 40, "resource-bag")
    if (
        root is not None
        and (record.root_namespaces or record.root_local_names)
        and (not record.root_namespaces or root.namespace_uri in record.root_namespaces)
        and (not record.root_local_names or root.local_name in record.root_local_names)
    ):
        weight = 100 if record.root_namespaces and record.root_local_names else 50
        yield DetectionEvidence("root-name", cast(str, root.name), weight, "xdm-root")


class FormatRegistry:
    """Inspect documents against declarative catalog format records.

    Optional per-record ``probes`` are trusted application callbacks returning
    additional :class:`DetectionEvidence`. They must be deterministic,
    read-only functions of the admitted document. Neither probe callbacks nor
    executable providers are loaded from catalog manifests. An injected
    ``association_compiler`` is used only in D5's no-read modes.
    """

    def __init__(
        self,
        records: Iterable[FormatRecord] = (),
        *,
        probes: Mapping[CatalogId, Callable[[PipelineDocument], Iterable[DetectionEvidence]]]
        | None = None,
        association_compiler: AssociationCompiler | None = None,
    ) -> None:
        self._records = tuple(records)
        self._probes = {} if probes is None else dict(probes)
        self._association_compiler = (
            AssociationCompiler() if association_compiler is None else association_compiler
        )

    def inspect(
        self,
        document: PipelineDocument,
        *,
        source_format: FormatRef | None = None,
        association_settings: AssociationSettings = _INSPECT_SETTINGS,
    ) -> Inspection:
        """Inspect an admitted snapshot without resolving any referenced resources.

        A declared ``source_format`` produces one explicit selection and
        skips all format probes. Otherwise, every inferred candidate needs
        an explicit choice, including when there is only one.

        :raises ValueError: An association mode other than ``INSPECT`` or ``OFF``
            was requested, a declared catalog ID does not identify a format,
            or candidate IDs collide.
        """
        if association_settings.hints not in (HintMode.INSPECT, HintMode.OFF):
            raise ValueError("format inspection requires association mode INSPECT or OFF")
        representation, node, binary = _shape(document)
        source = _source(document.provenance.source, node, binary)
        if node is None:
            report = AssociationReport(source=source.source_id, group=association_settings.group)
            pis: tuple[tuple[str, str], ...] = ()
        else:
            report = self._association_compiler.compile(
                document, settings=association_settings
            ).report
            pis = tuple(
                (child.target, child.string_value)
                for child in node.document.descendants
                if child.target in _ASSOCIATION_TARGETS
            )
        resolved = (
            _declared(source_format)
            if source_format is not None
            else self._detect(document, representation, node, binary, report)
        )
        return Inspection(resolved, report, source, pis)

    def _detect(
        self,
        document: PipelineDocument,
        representation: str,
        node: XdmNode | None,
        binary: bytes | None,
        report: AssociationReport,
    ) -> FormatInspection:
        media = normalize_media_type(document.format.media_type) or document.format.media_type
        source_path = _source_path(document.provenance.source.source_id)
        root = node.root_element if isinstance(node, XdmDocument) else node
        representations = {representation}
        members: frozenset[str] = frozenset()
        zip_members: frozenset[str] | None = None
        if document.resources is not None:
            members = frozenset(resource.uri for resource in document.resources.resources)
            representations.add("resource-package")
        associations = tuple(_association_evidence(report))
        candidates: dict[str, FormatCandidate] = {}
        for record in self._records:
            if record.representation not in representations:
                continue
            evidence = list(_observations(record, media, source_path, root, binary, members))
            if (
                record.package_members
                and binary is not None
                and binary.startswith(_MAGIC_PREFIXES["application/zip"])
            ):
                if zip_members is None:
                    zip_members = _zip_members(binary)
                if zip_members.issuperset(record.package_members):
                    evidence.extend(
                        DetectionEvidence("package-member", member, 40, "zip-central-directory")
                        for member in record.package_members
                    )
            record_id = record.id
            probe = self._probes.get(record_id)
            if probe is not None:
                evidence.extend(probe(document))
            if not evidence:
                if (
                    record.media_type
                    or record.extensions
                    or record.root_namespaces
                    or record.root_local_names
                    or record.package_members
                    or probe is not None
                ):
                    continue
                evidence.append(
                    DetectionEvidence("representation", record.representation, 1, "xdm")
                )
            if record.representation == "xdm-document":
                evidence.extend(associations)
            format = replace(
                document.format,
                media_type=record.media_type or media,
                catalog_id=str(record_id),
                representation=record.representation,
            )
            candidate = _candidate(format, record_id, evidence)
            if candidate.candidate_id in candidates:
                prior = candidates[candidate.candidate_id]
                raise ValueError(
                    f"candidate ID collision {candidate.candidate_id}: {prior.record_id} and {record_id}"
                )
            candidates[candidate.candidate_id] = candidate
        ranked = tuple(
            sorted(
                candidates.values(),
                key=lambda candidate: (-candidate.score, str(candidate.record_id)),
            )
        )
        ambiguous = len(ranked) > 1 and ranked[0].score == ranked[1].score
        return FormatInspection(ranked, selected=None, ambiguous=ambiguous)
