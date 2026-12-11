"""Original-XDM XSD instance hints as associations.

Discovery reads the root element's ``xsi:schemaLocation`` and
``xsi:noNamespaceSchemaLocation`` attributes from the immutable XDM tree
and turns each valid hint into an :class:`~pyxsd.associations.model.XsdAssociation`.
Pair tokenization is delegated to the shared mapping helper in
:mod:`pyxsd.schema_hints`; the mutating legacy repair path
(``schema_location_info``) is never invoked here, so odd pairs and other
malformed hints become diagnostics without editing the document.
A conflict exists only in the shape the legacy repair would rewrite:
a present ``schemaLocation`` whose tokens are empty or odd, alongside a
usable explicit ``noNamespaceSchemaLocation`` — the repair would delete
the former and overwrite the latter.  That shape is reported as a
warning alongside the retained no-namespace association; valid
``schemaLocation`` pairs and a no-namespace hint are complementary and
report both associations with no warning.  Nothing here resolves,
fetches, or compiles a schema.
"""

from __future__ import annotations

from typing import cast

from pyxsd.associations.errors import AssociationLimitError
from pyxsd.associations.model import AssociationIssue, AssociationLimits, XsdAssociation
from pyxsd.namespaces import XSI_NS, clark
from pyxsd.schema_hints import schema_location_pairs_from_attributes
from pyxsd.xdm.nodes import XdmNode

__all__ = ["extract_xsd_associations"]

_SCHEMA_LOCATION_NAME = clark(XSI_NS, "schemaLocation")
_NO_NAMESPACE_LOCATION_NAME = clark(XSI_NS, "noNamespaceSchemaLocation")
_SCHEMA_LOCATION_TARGET = "schemaLocation"
_NO_NAMESPACE_TARGET = "noNamespaceSchemaLocation"


def extract_xsd_associations(
    root: XdmNode | None,
    *,
    limits: AssociationLimits | None = None,
    accepted: int = 0,
) -> tuple[tuple[XsdAssociation, ...], tuple[AssociationIssue, ...]]:
    """Extract XSD instance-hint associations and findings from *root*.

    *root* is the document element (or ``None`` for a document without
    one).  ``schemaLocation`` pairs are reported first, in attribute
    order, then the no-namespace hint; each association's ``ordinal`` is
    its zero-based index in that combined hint sequence, and its
    ``base_uri`` is the root's ``xml:base`` in effect.  An odd-token
    ``schemaLocation``, an empty or whitespace-only hint location, and
    the conflicting shape described in the module docstring each produce
    a diagnostic and no association for the offending hint.  The root's
    attributes are only read, never edited.

    When *limits* is given, extraction stops at the first hint pair
    that would exceed ``max_associations`` given *accepted* associations
    already counted by the caller, raising
    :class:`~pyxsd.associations.errors.AssociationLimitError` naming
    that pair — matching the processing-instruction limit behavior in
    discovery, which passes its running accepted count.
    """
    if root is None:
        return (), ()
    attributes_by_name: dict[str, XdmNode] = {}
    for attribute in root.attributes:
        attributes_by_name[cast(str, attribute.name)] = attribute
    schema_attribute = attributes_by_name.get(_SCHEMA_LOCATION_NAME)
    no_namespace_attribute = attributes_by_name.get(_NO_NAMESPACE_LOCATION_NAME)

    associations: list[XsdAssociation] = []
    issues: list[AssociationIssue] = []
    ordinal = 0
    schema_location_malformed = False
    root_base_uri = root.base_uri

    def check_limit(target: str, hint_ordinal: int) -> None:
        if limits is None:
            return
        observed = accepted + len(associations) + 1
        if observed > limits.max_associations:
            raise AssociationLimitError(
                "max_associations",
                limits.max_associations,
                observed,
                target,
                hint_ordinal,
            )

    if schema_attribute is not None:
        value = schema_attribute.string_value
        tokens = value.split()
        if not tokens:
            schema_location_malformed = True
            issues.append(
                _issue(
                    "association-xsd-empty-location",
                    "xsi:schemaLocation carries no namespace/location pairs",
                    _SCHEMA_LOCATION_TARGET,
                    ordinal,
                    schema_attribute,
                )
            )
        elif len(tokens) % 2:
            schema_location_malformed = True
            issues.append(
                _issue(
                    "association-xsd-odd-pairs",
                    "xsi:schemaLocation must contain an even number of "
                    "namespace/location pair tokens",
                    _SCHEMA_LOCATION_TARGET,
                    len(tokens) // 2,
                    schema_attribute,
                )
            )
        else:
            pairs = schema_location_pairs_from_attributes({_SCHEMA_LOCATION_NAME: value})
            for namespace, location in pairs:
                check_limit(_SCHEMA_LOCATION_TARGET, ordinal)
                associations.append(
                    XsdAssociation(
                        href=location,
                        namespace=namespace,
                        source="schemaLocation",
                        ordinal=ordinal,
                        source_location=schema_attribute.source_location(),
                        base_uri=root_base_uri,
                    )
                )
                ordinal += 1

    if no_namespace_attribute is not None:
        value = no_namespace_attribute.string_value
        if not value.strip():
            issues.append(
                _issue(
                    "association-xsd-empty-location",
                    "xsi:noNamespaceSchemaLocation carries an empty location",
                    _NO_NAMESPACE_TARGET,
                    ordinal,
                    no_namespace_attribute,
                )
            )
        else:
            no_namespace_ordinal = ordinal
            check_limit(_NO_NAMESPACE_TARGET, ordinal)
            associations.append(
                XsdAssociation(
                    href=value,
                    namespace=None,
                    source="noNamespaceSchemaLocation",
                    ordinal=ordinal,
                    source_location=no_namespace_attribute.source_location(),
                    base_uri=root_base_uri,
                )
            )
            ordinal += 1
            if schema_location_malformed:
                issues.append(
                    AssociationIssue(
                        "association-xsd-conflicting-hints",
                        "malformed xsi:schemaLocation would be repaired into "
                        "xsi:noNamespaceSchemaLocation, conflicting with the explicit "
                        "no-namespace hint; the explicit hint is reported unchanged",
                        target=_NO_NAMESPACE_TARGET,
                        ordinal=no_namespace_ordinal,
                        location=no_namespace_attribute.source_location(),
                        excerpt=_excerpt(_NO_NAMESPACE_TARGET, value),
                        severity="warning",
                    )
                )
    return tuple(associations), tuple(issues)


def _issue(
    code: str,
    message: str,
    target: str,
    ordinal: int,
    attribute: XdmNode,
) -> AssociationIssue:
    return AssociationIssue(
        code,
        message,
        target=target,
        ordinal=ordinal,
        location=attribute.source_location(),
        excerpt=_excerpt(target, attribute.string_value),
    )


def _excerpt(source: str, value: str) -> str:
    """Return the authored hint attribute text, bounded to 128 chars."""
    return f'xsi:{source}="{value}"'[:128]
