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
from pyxsd.namespaces import XSD_NS
from pyxsd.relaxng.syntax import RELAX_NG_NAMESPACE
from pyxsd.schematron.ir import SCHEMATRON_NS

__all__ = [
    "RNC_MEDIA_TYPES",
    "XML_MEDIA_TYPES",
    "MediaLanguageEvidence",
    "decide_xml_model_group",
    "infer_declared_language",
    "media_language_evidence",
    "normalize_media_type",
    "parse_xml_model_association",
]

#: Legacy Schematron namespace identifier accepted alongside
#: :data:`~pyxsd.schematron.ir.SCHEMATRON_NS`.
_LEGACY_SCHEMATRON_NAMESPACE = "http://www.ascc.net/xml/schematron"

#: The NVDL structure namespace, spelled literally here: importing
#: ``pyxsd.nvdl.constants`` would run the NVDL package initializer, which
#: imports the NVDL schema loader, which shares this module's media
#: table -- a cycle.  The loader compares against the same constant.
_NVDL_NAMESPACE = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"

_SCHEMATYPENS_LANGUAGES: Mapping[str, SchemaLanguage] = {
    XSD_NS: "xsd",
    RELAX_NG_NAMESPACE: "rng",
    SCHEMATRON_NS: "schematron",
    _LEGACY_SCHEMATRON_NAMESPACE: "schematron",
    _NVDL_NAMESPACE: "nvdl",
}

_KNOWN_PSEUDO_ATTRIBUTES = frozenset(
    {"href", "type", "schematypens", "charset", "title", "group", "phase"}
)

#: Generic XML media types.  They are supported evidence but declare no
#: specific schema language: the language stays undetermined until actual
#: retrieval metadata or XML root evidence decides it.
XML_MEDIA_TYPES = frozenset({"application/xml", "text/xml"})

#: RELAX NG compact syntax media types, including the legacy
#: ``application/x-rnc`` spelling accepted as an alias.  Spelled
#: literally for the cycle reason given at ``_NVDL_NAMESPACE``; these are
#: the values ``pyxsd.nvdl.constants`` publishes as
#: ``RELAXNG_COMPACT_MEDIA_TYPE``/``RELAXNG_COMPACT_LEGACY_MEDIA_TYPE``.
RNC_MEDIA_TYPES = frozenset({"application/relax-ng-compact-syntax", "application/x-rnc"})

#: The single normalized media-type table for schema-language evidence.
#: Keys are normalized by :func:`normalize_media_type`; a ``None`` language
#: with ``supported=True`` is the explicit undetermined state (generic XML,
#: or no media type at all), while ``supported=False`` means the media type
#: is known not to declare a supported schema language.  The NVDL schema
#: loader shares the XML/RNC sets above for its detection branches.
_MEDIA_LANGUAGES: Mapping[str, SchemaLanguage | None] = {
    "application/relax-ng-compact-syntax": "rnc",
    "application/x-rnc": "rnc",
    "application/xml": None,
    "text/xml": None,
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


def normalize_media_type(value: str | None) -> str | None:
    """Normalize a media type for evidence comparison.

    Parameters after the first ``;`` are stripped, surrounding whitespace
    is removed, and the result is lowercased.  ``None`` stays ``None``; an
    explicitly empty value normalizes to the empty string so callers can
    tell an authored empty type from a missing one.
    """
    if value is None:
        return None
    return value.split(";", 1)[0].strip().lower()


def media_language_evidence(value: str | None) -> MediaLanguageEvidence:
    """Classify one media type through the shared evidence table.

    RELAX NG compact types (including the ``application/x-rnc`` alias)
    declare ``rnc``.  Generic XML types (``application/xml`` and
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
