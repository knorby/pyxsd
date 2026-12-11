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

from pyxsd.associations.model import (
    GroupDecision,
    PseudoAttributeSet,
    SchemaLanguage,
    XmlModelAssociation,
)
from pyxsd.locations import IssueLocation
from pyxsd.namespaces import XSD_NS
from pyxsd.nvdl.constants import NVDL_NS, RELAXNG_COMPACT_MEDIA_TYPE
from pyxsd.relaxng.syntax import RELAX_NG_NAMESPACE
from pyxsd.schematron.ir import SCHEMATRON_NS

__all__ = [
    "decide_xml_model_group",
    "infer_declared_language",
    "parse_xml_model_association",
]

#: Legacy Schematron namespace identifier accepted alongside
#: :data:`~pyxsd.schematron.ir.SCHEMATRON_NS`.
_LEGACY_SCHEMATRON_NAMESPACE = "http://www.ascc.net/xml/schematron"

_SCHEMATYPENS_LANGUAGES: Mapping[str, SchemaLanguage] = {
    XSD_NS: "xsd",
    RELAX_NG_NAMESPACE: "rng",
    SCHEMATRON_NS: "schematron",
    _LEGACY_SCHEMATRON_NAMESPACE: "schematron",
    NVDL_NS: "nvdl",
}

_KNOWN_PSEUDO_ATTRIBUTES = frozenset(
    {"href", "type", "schematypens", "charset", "title", "group", "phase"}
)


def infer_declared_language(association: XmlModelAssociation) -> SchemaLanguage | None:
    """Infer the schema language from explicit declared evidence only.

    A present ``schematypens`` is authoritative for the XML schema
    languages and wins over the advisory ``type``.  When it is absent,
    the ``application/relax-ng-compact-syntax`` media type declares
    RELAX NG compact syntax.  Bare ``application/xml`` declares nothing
    and returns ``None`` — as do DTD or unknown media types and unknown
    ``schematypens`` namespaces, which remain visible as unsupported
    associations.  Content-based inference is not performed here.
    """
    if association.schematypens is not None:
        return _SCHEMATYPENS_LANGUAGES.get(association.schematypens)
    if association.type == RELAXNG_COMPACT_MEDIA_TYPE:
        return "rnc"
    return None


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
