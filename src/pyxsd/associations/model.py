"""Immutable association diagnostics, limits, and pseudo-attribute values."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, fields
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Literal

from pyxsd.locations import IssueLocation
from pyxsd.media_types import normalize_media_type

if TYPE_CHECKING:
    from pyxsd.associations.resolution import (
        AssociationProvenance,
        AssociationResolutionProvenance,
        ResolvedCatalogAssociation,
        StylesheetProvenance,
    )
    from pyxsd.catalog.overlays import ResolvedProfile

__all__ = [
    "AssociationIssue",
    "AssociationLimits",
    "AssociationProgram",
    "AssociationReport",
    "AssociationSettings",
    "AssociationValidation",
    "CatalogAssociation",
    "GroupDecision",
    "HintMode",
    "PseudoAttribute",
    "PseudoAttributeSet",
    "SchemaLanguage",
    "StylesheetAssociation",
    "StylesheetCandidate",
    "XmlModelAssociation",
    "XsdAssociation",
    "XsdHintSource",
]

#: Schema languages an ``xml-model`` association can declare.  The values
#: are stable identifiers shared with the resolved-program contract.
SchemaLanguage = Literal["xsd", "rng", "rnc", "dtd", "schematron", "nvdl"]

#: The root-attribute origin of an :class:`XsdAssociation` hint.
XsdHintSource = Literal["schemaLocation", "noNamespaceSchemaLocation"]

#: Stylesheet media types discovery treats as supported XSLT evidence,
#: compared after normalization (parameters stripped, case folded) by
#: :class:`StylesheetAssociation.supported` using the same rule resolution
#: applies.  A missing type and the generic XML types are also supported
#: in this narrow discovery sense: their actual stylesheet language is
#: undetermined pending later root evidence, not ruled out.
_SUPPORTED_STYLESHEET_TYPES = frozenset(
    {"text/xsl", "application/xslt+xml", "application/xml", "text/xml"}
)


@dataclass(frozen=True, slots=True)
class AssociationLimits:
    """Inclusive budgets for association discovery and compilation.

    Every field is inclusive: observing exactly the configured value succeeds
    and the next unit raises
    :class:`~pyxsd.associations.errors.AssociationLimitError`.
    ``max_candidate_pis`` bounds candidate processing instructions examined
    in one document, ``max_pseudo_attributes_per_pi`` bounds pseudo-attributes
    in one processing instruction, ``max_pi_content_characters`` bounds the
    characters in one processing instruction's content, ``max_associations``
    bounds accepted associations in one report, and
    ``max_document_catalogs`` bounds document-authored catalog hints.

    :raises ValueError: A field is not a positive integer.  Booleans and
        non-integer values are rejected rather than coerced.
    """

    max_candidate_pis: int = 1024
    max_pseudo_attributes_per_pi: int = 64
    max_pi_content_characters: int = 65536
    max_associations: int = 1024
    max_document_catalogs: int = 16

    def __post_init__(self) -> None:
        for limit in fields(self):
            value = getattr(self, limit.name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{limit.name} must be a positive integer")


class HintMode(Enum):
    """How strongly document schema associations participate in compilation.

    ``OFF`` ignores schema associations, stylesheets, and document
    catalogs entirely.  ``INSPECT`` reports them without resolving any
    resource.  ``ADDITIVE`` resolves selected schema associations and
    appends them to an optional authoritative profile.  ``DOCUMENT``
    behaves exactly like ``ADDITIVE`` when a profile is supplied and
    otherwise builds the program from the document associations alone.
    """

    OFF = "off"
    INSPECT = "inspect"
    ADDITIVE = "additive"
    DOCUMENT = "document"


@dataclass(frozen=True, slots=True)
class AssociationSettings:
    """Compiler settings for one association compilation.

    ``hints`` defaults to :attr:`HintMode.INSPECT`, so compiling without
    explicit settings never fetches a resource.  ``group`` and ``limits``
    are forwarded to discovery.  ``allow_document_catalogs`` is a separate
    opt-in honored only in ``ADDITIVE``/``DOCUMENT`` modes; ``OFF`` and
    ``INSPECT`` never load document catalogs.
    """

    hints: HintMode = HintMode.INSPECT
    group: str | None = None
    allow_document_catalogs: bool = False
    limits: AssociationLimits = AssociationLimits()


@dataclass(frozen=True, slots=True)
class PseudoAttribute:
    """One decoded W3C pseudo-attribute with its exact source offsets.

    ``name_offset`` is the character offset of the attribute name in the
    processing-instruction content, ``value_offset`` is the offset of the
    opening quote, and ``end_offset`` is one past the closing quote, so
    ``content[name_offset:end_offset]`` is the raw pseudo-attribute text.
    ``value`` is the decoded value: predefined and numeric character
    references are expanded and no other normalization is applied, so the
    decoded length may differ from the raw value span.
    """

    name: str
    value: str
    name_offset: int
    value_offset: int
    end_offset: int


@dataclass(frozen=True, slots=True)
class PseudoAttributeSet:
    """The ordered pseudo-attributes of one processing instruction.

    ``values`` preserves authored order and ``by_name`` is the same
    attributes keyed by name as a read-only mapping.  Duplicate names are
    rejected so ``by_name`` never silently drops an occurrence.  The set
    itself is iterable and sized over ``values``; values supplied as any
    iterable are copied into a tuple.

    :raises ValueError: Two values share one name.
    """

    values: tuple[PseudoAttribute, ...] = ()
    by_name: Mapping[str, PseudoAttribute] = field(
        init=False, repr=False, compare=False, hash=False
    )

    def __post_init__(self) -> None:
        values = tuple(self.values)
        by_name: dict[str, PseudoAttribute] = {}
        for attribute in values:
            if attribute.name in by_name:
                raise ValueError(f"duplicate pseudo-attribute name {attribute.name!r}")
            by_name[attribute.name] = attribute
        object.__setattr__(self, "values", values)
        object.__setattr__(self, "by_name", MappingProxyType(by_name))

    def __len__(self) -> int:
        """Return the number of pseudo-attributes."""
        return len(self.values)

    def __iter__(self) -> Iterator[PseudoAttribute]:
        """Iterate over the pseudo-attributes in authored order."""
        return iter(self.values)


@dataclass(frozen=True, slots=True)
class AssociationIssue:
    """One ignored, invalid, or unsupported association finding.

    ``code`` is a stable machine-readable identifier and ``message`` is the
    human-readable explanation.  ``target`` and ``ordinal`` identify the
    processing instruction when the finding came from one; findings from
    XSD instance hints instead carry the root attribute name
    (``schemaLocation``/``noNamespaceSchemaLocation``) as ``target`` and
    the hint-pair ordinal as ``ordinal``.  ``location`` carries exact
    source evidence when the document provided it, ``excerpt`` is a safe,
    bounded excerpt of the offending content, and ``severity`` is
    ``"error"``, ``"warning"``, or ``"ignored"``.
    """

    code: str
    message: str
    target: str | None = None
    ordinal: int | None = None
    location: IssueLocation | None = None
    excerpt: str | None = None
    severity: str = "error"


@dataclass(frozen=True, slots=True)
class CatalogAssociation:
    """One accepted document-catalog hint from an ``oasis-xml-catalog`` PI.

    ``catalog`` is the decoded ``catalog`` pseudo-attribute URI exactly as
    authored; discovery never catalog-resolves it.  ``base_uri`` retains the
    containing document's base URI so a relative ``catalog`` keeps its
    meaning.  ``ordinal`` is the candidate processing-instruction ordinal,
    ``pseudo_attributes`` is the raw parsed pseudo-attribute set (extra
    pseudo-attributes are retained), ``content`` is the original
    processing-instruction content, and ``source_location`` is the exact
    lexical location of the processing instruction, or ``None`` when the
    document has no lexical source.  ``ordering_valid`` is ``False`` when
    doctype placement could not be proven from lexical source; such
    catalogs are reported but must not be loaded.  Late catalog processing
    instructions are not represented by this type at all: discovery
    reports them as issues instead.
    """

    catalog: str
    ordinal: int
    ordering_valid: bool
    target: ClassVar[str] = "oasis-xml-catalog"
    base_uri: str | None = None
    pseudo_attributes: PseudoAttributeSet = PseudoAttributeSet()
    content: str = ""
    source_location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class XmlModelAssociation:
    """One accepted ``xml-model`` processing instruction.

    ``href`` is the required decoded ``href`` pseudo-attribute exactly as
    authored; ``type`` is the advisory media type and defaults to exactly
    ``application/xml`` when the pseudo-attribute is missing.  Missing
    optional pseudo-attributes (``schematypens``, ``charset``, ``title``,
    ``group``, and ``phase``) are ``None``; present values are retained
    exactly as authored, including an empty ``group``.  ``phase`` is
    retained for every language and forwarded only to Schematron by
    later compilation stages.  ``extensions`` holds the remaining
    pseudo-attributes, which the W3C grammar permits, as a read-only
    mapping copied from the supplied values.  ``ordinal`` is the candidate
    processing-instruction ordinal, ``pseudo_attributes`` is the raw
    parsed set, ``content`` is the original processing-instruction
    content, and ``source_location`` is the exact lexical location, or
    ``None`` when the document has no lexical source.  ``selected``
    records the group decision made for *requested* group during
    discovery.
    """

    href: str
    ordinal: int
    target: ClassVar[str] = "xml-model"
    type: str = "application/xml"
    schematypens: str | None = None
    charset: str | None = None
    title: str | None = None
    group: str | None = None
    phase: str | None = None
    extensions: Mapping[str, str] = field(default_factory=dict, hash=False)
    pseudo_attributes: PseudoAttributeSet = PseudoAttributeSet()
    content: str = ""
    source_location: IssueLocation | None = None
    selected: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "extensions", MappingProxyType(dict(self.extensions)))

    @property
    def supported(self) -> bool:
        """Whether the declared evidence is not known to be unsupported.

        A known declared language is supported.  Bare generic XML
        (``application/xml``/``text/xml``, compared after normalization:
        parameters stripped, case folded — the same table resolution
        uses) with no ``schematypens`` is also supported in this narrow
        discovery sense: its language is undetermined pending content
        evidence, not ruled out.  Explicit unsupported evidence — DTD or
        unknown media types and unknown ``schematypens`` namespaces —
        is not supported.
        """
        from pyxsd.associations.xml_model import infer_declared_language, media_language_evidence

        if infer_declared_language(self) is not None:
            return True
        if self.schematypens is not None:
            return False
        return media_language_evidence(self.type).supported


@dataclass(frozen=True, slots=True)
class StylesheetAssociation:
    """One accepted ``xml-stylesheet`` processing instruction.

    ``href`` is the required decoded ``href`` pseudo-attribute exactly as
    authored, including fragment-only values.  ``type`` is the optional
    advisory media type and is ``None`` when the pseudo-attribute is
    absent; missing ``title``, ``media``, and ``charset`` are likewise
    ``None`` and present values are retained exactly as authored.
    ``alternate`` is ``True`` only for ``alternate="yes"``, which discovery
    accepts only with a nonempty ``title``.  ``ordinal`` is the candidate
    processing-instruction ordinal, ``pseudo_attributes`` is the raw
    parsed pseudo-attribute set, ``content`` is the original
    processing-instruction content, and ``source_location`` is the exact
    lexical location, or ``None`` when the document has no lexical source.
    Discovery never selects a primary stylesheet from ``alternate``,
    ``title``, ``media``, or prolog position, and never executes one.
    """

    href: str
    ordinal: int
    target: ClassVar[str] = "xml-stylesheet"
    type: str | None = None
    title: str | None = None
    media: str | None = None
    charset: str | None = None
    alternate: bool = False
    pseudo_attributes: PseudoAttributeSet = PseudoAttributeSet()
    content: str = ""
    source_location: IssueLocation | None = None

    @property
    def supported(self) -> bool:
        """Whether the declared media type is not known to be unsupported.

        ``text/xsl`` and ``application/xslt+xml`` declare XSLT.  A missing
        type and the generic XML types are also supported in this
        discovery sense: they declare no language yet and later root
        evidence decides.  The comparison normalizes the media type
        (parameters stripped, case folded), matching resolution's
        evidence rule exactly.  Every other media type (including the
        empty string) remains visible with ``supported`` false and is
        never treated as XSLT.
        """
        if self.type is None:
            return True
        return normalize_media_type(self.type) in _SUPPORTED_STYLESHEET_TYPES


@dataclass(frozen=True, slots=True)
class XsdAssociation:
    """One accepted XSD instance hint from the original root element.

    ``href`` is the hint location exactly as authored on the root's
    ``xsi:schemaLocation`` or ``xsi:noNamespaceSchemaLocation``
    attribute; for a ``schemaLocation`` pair, ``namespace`` is the pair's
    namespace token, and for the no-namespace hint it is ``None``.
    ``source`` names the attribute the hint came from.  ``ordinal`` is
    the zero-based hint-pair index within the document's XSD hints
    (``schemaLocation`` pairs first, then the no-namespace hint), not a
    processing-instruction ordinal.  ``source_location`` is the original
    root attribute's location when available, else ``None``.
    ``base_uri`` is the root element's ``xml:base`` in effect for the
    hint (the XDM node's base URI), when available; resolution prefers
    it over the document base for relative hint locations.  Hints are
    read without editing the XDM tree, and discovery neither resolves
    nor compiles them.
    """

    href: str
    namespace: str | None
    source: XsdHintSource
    ordinal: int
    source_location: IssueLocation | None = None
    base_uri: str | None = None


@dataclass(frozen=True, slots=True)
class GroupDecision:
    """The group-selection outcome for one ``xml-model`` association.

    ``ordinal`` identifies the candidate processing instruction,
    ``selected`` says whether the association is selected for the
    requested group, and ``reason`` is the deterministic human-readable
    explanation for that outcome.
    """

    ordinal: int
    selected: bool
    reason: str


@dataclass(frozen=True, slots=True)
class AssociationReport:
    """The result of inspecting one document's associations.

    ``source`` names the document when known and ``group`` is the selected
    ``xml-model`` group, or ``None`` for the ungrouped selection.
    ``associations`` holds accepted associations in report order: prolog
    associations in prolog order, followed by XSD attribute associations
    in attribute-pair order.  ``issues`` holds ignored, invalid, or
    unsupported findings, and ``decisions`` holds the per-association
    group-selection decisions for accepted ``xml-model`` associations.
    Sequences supplied for the collections are copied into tuples.  The
    read-only :attr:`catalogs`, :attr:`xml_models`, :attr:`stylesheets`,
    and :attr:`xsd_associations` properties return the members of each
    association kind in ``associations``, each in order.
    """

    source: str | None = None
    group: str | None = None
    associations: tuple[
        CatalogAssociation | XmlModelAssociation | StylesheetAssociation | XsdAssociation,
        ...,
    ] = ()
    issues: tuple[AssociationIssue, ...] = ()
    decisions: tuple[GroupDecision, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "associations", tuple(self.associations))
        object.__setattr__(self, "issues", tuple(self.issues))
        object.__setattr__(self, "decisions", tuple(self.decisions))

    @property
    def catalogs(self) -> tuple[CatalogAssociation, ...]:
        """The catalog associations in :attr:`associations`, in order."""
        return tuple(
            association
            for association in self.associations
            if isinstance(association, CatalogAssociation)
        )

    @property
    def xml_models(self) -> tuple[XmlModelAssociation, ...]:
        """The ``xml-model`` associations in :attr:`associations`, in order."""
        return tuple(
            association
            for association in self.associations
            if isinstance(association, XmlModelAssociation)
        )

    @property
    def stylesheets(self) -> tuple[StylesheetAssociation, ...]:
        """The ``xml-stylesheet`` associations in :attr:`associations`, in order."""
        return tuple(
            association
            for association in self.associations
            if isinstance(association, StylesheetAssociation)
        )

    @property
    def xsd_associations(self) -> tuple[XsdAssociation, ...]:
        """The XSD instance-hint associations in :attr:`associations`, in order."""
        return tuple(
            association
            for association in self.associations
            if isinstance(association, XsdAssociation)
        )


@dataclass(frozen=True, slots=True)
class AssociationValidation:
    """One ordered schema-validation request in a compiled program.

    ``id`` is the stable ``association-NNNN`` identity assigned in
    selected-association order.  ``language`` is the confirmed schema
    language; programs only ever carry enabled-resolution validations,
    so it is never ``None``.  ``href`` is the first occurrence's authored
    href and
    ``resolved_uri`` the canonical resolved URI.  ``options`` are the
    canonical engine options, copied into a read-only mapping.
    ``provenance`` retains every source occurrence that collapsed into
    this validation plus the resolution evidence for the fetched bytes.
    """

    id: str
    language: SchemaLanguage
    href: str
    resolved_uri: str
    namespace: str | None
    phase: str | None
    options: Mapping[str, str]
    provenance: AssociationProvenance

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", MappingProxyType(dict(self.options)))


@dataclass(frozen=True, slots=True)
class StylesheetCandidate:
    """One stylesheet route candidate in a compiled program.

    ``association`` is the discovered ``xml-stylesheet`` occurrence.
    ``enabled`` is true only when the candidate was fetched and its
    actual root evidence confirmed XSLT; unsupported, fragment-only, and
    unresolved candidates stay visible but disabled with an
    ``unsupported_reason``.  ``provenance`` always retains the
    candidate's resolution evidence: the compiler always supplies a
    :class:`~pyxsd.associations.resolution.StylesheetProvenance`, whose
    evidence fields are empty for never-fetched candidates
    (unresolved, fragment-only, or unsupported); ``None`` occurs only
    on directly constructed candidates using the field default.  A
    candidate is never executed by association compilation.
    """

    id: str
    association: StylesheetAssociation
    resolved_uri: str
    enabled: bool
    supported: bool
    content_sha256: str | None
    unsupported_reason: str | None
    provenance: StylesheetProvenance | None = None


@dataclass(frozen=True, slots=True)
class AssociationProgram:
    """The immutable result of compiling one document's associations.

    ``profile`` is the caller's authoritative profile by identity, or
    ``None`` for a document-derived program; it is never replaced or
    mutated.  ``validations`` are ordered additions on top of the
    profile, not a structural overlay.  ``stylesheets`` are route
    candidates, ``catalogs`` the document catalogs actually loaded,
    ``report`` the discovery report, and ``provenance`` the
    resolution-wide evidence.  Sequences supplied for the collections
    are copied into tuples.
    """

    profile: ResolvedProfile | None
    validations: tuple[AssociationValidation, ...]
    stylesheets: tuple[StylesheetCandidate, ...]
    catalogs: tuple[ResolvedCatalogAssociation, ...]
    report: AssociationReport
    provenance: AssociationResolutionProvenance

    def __post_init__(self) -> None:
        object.__setattr__(self, "validations", tuple(self.validations))
        object.__setattr__(self, "stylesheets", tuple(self.stylesheets))
        object.__setattr__(self, "catalogs", tuple(self.catalogs))
