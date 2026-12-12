"""Typed ``xml-stylesheet`` parsing and target-specific validation.

Discovery builds :class:`~pyxsd.associations.model.StylesheetAssociation`
values from the shared pseudo-attribute parser.  The ``xml-stylesheet``
Recommendation permits only ``href``, ``type``, ``title``, ``media``,
``charset``, and ``alternate`` pseudo-attributes, so any other
pseudo-attribute is a document error and produces an issue instead of
an executable association.  ``alternate`` accepts only the exact values
``yes`` and ``no``, and ``alternate="yes"`` requires a nonempty
``title``.  The ``type`` pseudo-attribute is optional and advisory:
supported determinations are recorded on the association (see
:class:`~pyxsd.associations.model.StylesheetAssociation`), other
stylesheet types remain visible but are never treated as XSLT, and
fragment-only hrefs are preserved exactly.  Nothing here selects a
primary stylesheet, resolves, fetches, or executes anything.
"""

from __future__ import annotations

from pyxsd.associations.model import PseudoAttributeSet, StylesheetAssociation
from pyxsd.locations import IssueLocation

__all__ = ["parse_stylesheet_association", "validate_stylesheet_attributes"]

_KNOWN_PSEUDO_ATTRIBUTES = frozenset({"href", "type", "title", "media", "charset", "alternate"})


def validate_stylesheet_attributes(attributes: PseudoAttributeSet) -> tuple[str, str] | None:
    """Return the first ``xml-stylesheet`` validity failure, or ``None``.

    The checks run in a fixed order — required nonempty ``href``, the
    permitted pseudo-attribute vocabulary, the exact ``yes``/``no``
    ``alternate`` value, and finally the nonempty ``title`` that
    ``alternate="yes"`` requires.  On failure the result is the stable
    issue ``(code, message)`` pair discovery should report; the
    pseudo-attributes themselves have already passed the shared grammar,
    so a failure here is a target-specific document error rather than a
    malformed instruction.
    """
    by_name = attributes.by_name
    href_attribute = by_name.get("href")
    if href_attribute is None or href_attribute.value == "":
        return (
            "association-href-required",
            "xml-stylesheet requires a nonempty href pseudo-attribute",
        )
    for attribute in attributes.values:
        if attribute.name not in _KNOWN_PSEUDO_ATTRIBUTES:
            return (
                "association-stylesheet-unknown-attribute",
                f"xml-stylesheet does not permit the pseudo-attribute {attribute.name!r}",
            )
    alternate_attribute = by_name.get("alternate")
    if alternate_attribute is not None and alternate_attribute.value not in ("yes", "no"):
        return (
            "association-alternate-invalid",
            "xml-stylesheet alternate pseudo-attribute must be exactly 'yes' or 'no'",
        )
    if alternate_attribute is not None and alternate_attribute.value == "yes":
        title_attribute = by_name.get("title")
        if title_attribute is None or title_attribute.value == "":
            return (
                "association-alternate-title",
                'xml-stylesheet alternate="yes" requires a nonempty title pseudo-attribute',
            )
    return None


def parse_stylesheet_association(
    attributes: PseudoAttributeSet,
    *,
    ordinal: int,
    content: str,
    source_location: IssueLocation | None,
) -> StylesheetAssociation:
    """Build a typed ``xml-stylesheet`` association from parsed pseudo-attributes.

    The caller has already validated the attributes with
    :func:`validate_stylesheet_attributes`.  Missing optional
    pseudo-attributes (``type``, ``title``, ``media``, and ``charset``)
    become ``None`` and a missing ``alternate`` becomes ``False``; present
    values are retained exactly as authored.
    """
    by_name = attributes.by_name

    def value(name: str) -> str | None:
        attribute = by_name.get(name)
        return attribute.value if attribute is not None else None

    alternate_attribute = by_name.get("alternate")
    return StylesheetAssociation(
        href=by_name["href"].value,
        ordinal=ordinal,
        type=value("type"),
        title=value("title"),
        media=value("media"),
        charset=value("charset"),
        alternate=alternate_attribute is not None and alternate_attribute.value == "yes",
        pseudo_attributes=attributes,
        content=content,
        source_location=source_location,
    )
