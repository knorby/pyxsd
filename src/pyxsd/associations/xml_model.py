"""Typed ``xml-model`` parsing, declared languages, and group selection.

Discovery builds :class:`~pyxsd.associations.model.XmlModelAssociation`
values from the shared pseudo-attribute parser.  The ``type``
pseudo-attribute is advisory; a present ``schematypens`` identifies the
schema language for XML schema languages, and the RELAX NG compact
media type identifies that non-XML syntax when no ``schematypens`` is
present.  Bare ``application/xml`` declares no language and is never
guessed to mean XSD: root/media evidence is a later resolution concern.
Explicit unsupported evidence (DTD media type, unknown media type, or
unknown ``schematypens`` namespace) stays visible on the association
with ``supported`` false.

``phase`` is retained exactly as authored for every language; later
compilation forwards it only to Schematron.  Unknown extension
pseudo-attributes are retained in ``extensions``.  Nothing here
resolves, fetches, sniffs content, or compiles a schema.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from pyxsd.associations.model import (
    GroupDecision,
    PseudoAttributeSet,
    SchemaLanguage,
    XmlModelAssociation,
)
from pyxsd.locations import IssueLocation
from pyxsd.media_types import (
    DTD_MEDIA_TYPES,
    RNC_MEDIA_TYPES,
    XML_MEDIA_TYPES,
    normalize_media_type,
)
from pyxsd.namespaces import XSD_NS

__all__ = [
    "RNC_MEDIA_TYPES",
    "SCHEMA_LANGUAGE_NAMESPACES",
    "XML_MEDIA_TYPES",
    "MediaLanguageEvidence",
    "decide_xml_model_group",
    "infer_declared_language",
    "media_language_evidence",
    "normalize_media_type",
    "parse_xml_model_association",
]

#: Schema-language namespace identifiers, spelled literally here.
#: Importing the defining modules instead (``pyxsd.relaxng.syntax``,
#: ``pyxsd.schematron.ir``, ``pyxsd.nvdl.constants``) would load the
#: RELAX NG, Schematron/XSLT, and NVDL engine packages — hundreds of
#: modules — merely to read three string constants, defeating lazy
#: import of lightweight association inspection.  A test pins this
#: table's equality with the source constants, which remain the
#: definitions other packages use.
_RELAXNG_NAMESPACE = "http://relaxng.org/ns/structure/1.0"
_SCHEMATRON_NAMESPACE = "http://purl.oclc.org/dsdl/schematron"

#: Legacy Schematron namespace identifier accepted alongside
#: :data:`~pyxsd.schematron.ir.SCHEMATRON_NS`.
_LEGACY_SCHEMATRON_NAMESPACE = "http://www.ascc.net/xml/schematron"

#: The NVDL structure namespace; ``pyxsd.nvdl.constants`` carries the
#: same value under ``NVDL_NS``.
_NVDL_NAMESPACE = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"

#: The one shared namespace-to-language table: ``schematypens`` values
#: identifying a schema language, and equally the XML root namespaces
#: that confirm a language from actual content during resolution.
SCHEMA_LANGUAGE_NAMESPACES: Mapping[str, SchemaLanguage] = {
    XSD_NS: "xsd",
    _RELAXNG_NAMESPACE: "rng",
    _SCHEMATRON_NAMESPACE: "schematron",
    _LEGACY_SCHEMATRON_NAMESPACE: "schematron",
    _NVDL_NAMESPACE: "nvdl",
}

_SCHEMATYPENS_LANGUAGES = SCHEMA_LANGUAGE_NAMESPACES

_KNOWN_PSEUDO_ATTRIBUTES = frozenset(
    {"href", "type", "schematypens", "charset", "title", "group", "phase"}
)

#: The single normalized media-type table for schema-language evidence,
#: built from the neutral sets in :mod:`pyxsd.media_types` (shared with
#: the NVDL schema loader).  Keys are normalized by
#: :func:`~pyxsd.media_types.normalize_media_type`; a ``None`` language
#: with ``supported=True`` is the explicit undetermined state (generic XML,
#: or no media type at all), while ``supported=False`` means the media type
#: is known not to declare a supported schema language.
_MEDIA_LANGUAGES: Mapping[str, SchemaLanguage | None] = {
    **dict.fromkeys(RNC_MEDIA_TYPES, "rnc"),
    **dict.fromkeys(DTD_MEDIA_TYPES, "dtd"),
    **dict.fromkeys(XML_MEDIA_TYPES, None),
}


@dataclass(frozen=True, slots=True)
class MediaLanguageEvidence:
    """The language evidence one media type carries.

    ``language`` is the declared schema language, or ``None`` when the
    media type declares none.  ``supported`` distinguishes the explicit
    undetermined state (``supported=True`` with ``language=None``: generic
    XML, or no type) from known-unsupported types (``supported=False``).
    ``media_type`` is the normalized media type that was classified.
    """

    language: SchemaLanguage | None
    supported: bool
    media_type: str | None = None


def media_language_evidence(value: str | None) -> MediaLanguageEvidence:
    """Classify one media type through the shared evidence table.

    RELAX NG compact types (including the ``application/x-rnc`` alias)
    declare ``rnc``. ``application/xml-dtd`` declares ``dtd``.
    Generic XML types (``application/xml`` and
    ``text/xml``, with any parameters or case) and a missing type are the
    explicit undetermined state: supported, but with no declared language.
    Every other type is unsupported.
    """
    normalized = normalize_media_type(value)
    if normalized is None:
        return MediaLanguageEvidence(None, True, None)
    if normalized in _MEDIA_LANGUAGES:
        return MediaLanguageEvidence(_MEDIA_LANGUAGES[normalized], True, normalized)
    return MediaLanguageEvidence(None, False, normalized)


def infer_declared_language(association: XmlModelAssociation) -> SchemaLanguage | None:
    """Infer the schema language from explicit declared evidence only.

    A present ``schematypens`` is authoritative for the XML schema
    languages and wins over the advisory ``type``.  When it is absent,
    the ``application/relax-ng-compact-syntax`` media type declares
    RELAX NG compact syntax (compared after normalization: parameters
    stripped, case folded, ``application/x-rnc`` accepted as an alias).
    Bare ``application/xml`` declares nothing
    and returns ``None`` — as do DTD or unknown media types and unknown
    ``schematypens`` namespaces, which remain visible as unsupported
    associations.  Content-based inference is not performed here.
    """
    if association.schematypens is not None:
        return _SCHEMATYPENS_LANGUAGES.get(association.schematypens)
    return media_language_evidence(association.type).language


def decide_xml_model_group(
    ordinal: int, association_group: str | None, requested_group: str | None
) -> GroupDecision:
    """Decide selection of one ``xml-model`` association by group.

    A missing or empty requested group selects only associations whose
    group is missing or empty.  An explicit nonempty requested group
    selects only exact (case-sensitive) group matches; ungrouped
    associations are never implicitly included.  The returned decision
    carries the deterministic reason for the outcome.
    """
    if requested_group:
        if association_group == requested_group:
            return GroupDecision(ordinal, True, "xml-model association matches the requested group")
        if not association_group:
            return GroupDecision(
                ordinal,
                False,
                "ungrouped xml-model association is not selected by a named group",
            )
        return GroupDecision(ordinal, False, "xml-model group does not match the requested group")
    if not association_group:
        return GroupDecision(ordinal, True, "ungrouped xml-model association selected by default")
    return GroupDecision(ordinal, False, "grouped xml-model association is not selected by default")


def parse_xml_model_association(
    attributes: PseudoAttributeSet,
    *,
    ordinal: int,
    content: str,
    source_location: IssueLocation | None,
    selected: bool,
) -> XmlModelAssociation:
    """Build a typed ``xml-model`` association from parsed pseudo-attributes.

    The caller has already validated that a nonempty ``href`` is
    present.  Missing ``type`` defaults to exactly ``application/xml``;
    other missing known pseudo-attributes become ``None``.  Every
    pseudo-attribute outside the known ``xml-model`` names is retained
    in authored order in ``extensions``.
    """
    by_name = attributes.by_name

    def value(name: str) -> str | None:
        attribute = by_name.get(name)
        return attribute.value if attribute is not None else None

    type_attribute = by_name.get("type")
    return XmlModelAssociation(
        href=by_name["href"].value,
        ordinal=ordinal,
        type=type_attribute.value if type_attribute is not None else "application/xml",
        schematypens=value("schematypens"),
        charset=value("charset"),
        title=value("title"),
        group=value("group"),
        phase=value("phase"),
        extensions={
            attribute.name: attribute.value
            for attribute in attributes.values
            if attribute.name not in _KNOWN_PSEUDO_ATTRIBUTES
        },
        pseudo_attributes=attributes,
        content=content,
        source_location=source_location,
        selected=selected,
    )
