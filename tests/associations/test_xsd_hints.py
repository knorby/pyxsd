"""XSD instance hints from the original XDM root, plus legacy hint behavior."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import FrozenInstanceError

import pytest

from pyxsd.associations.discovery import discover
from pyxsd.associations.errors import AssociationLimitError
from pyxsd.associations.model import (
    AssociationLimits,
    AssociationReport,
    CatalogAssociation,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.associations.xsd import extract_xsd_associations
from pyxsd.namespaces import XSI_NS, clark
from pyxsd.schema_hints import (
    resolve_schema_hint,
    schema_location_info,
    schema_location_pairs,
    schema_location_pairs_from_attributes,
)
from pyxsd.validation import ValidationReport

XSI = 'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
SCHEMA_LOCATION = clark(XSI_NS, "schemaLocation")
NO_NAMESPACE_LOCATION = clark(XSI_NS, "noNamespaceSchemaLocation")


def _root_attributes(document):
    return {a.name: a.string_value for a in document.tree.root_element.attributes}


def test_multiple_schema_location_pairs_become_xsd_associations(xml_document):
    report = discover(xml_document(f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b b.xsd"/>'))
    assert [(a.namespace, a.href, a.source, a.ordinal) for a in report.xsd_associations] == [
        ("urn:a", "a.xsd", "schemaLocation", 0),
        ("urn:b", "b.xsd", "schemaLocation", 1),
    ]
    assert report.associations == report.xsd_associations
    assert report.issues == ()
    for association in report.xsd_associations:
        assert association.source_location is not None
        assert association.source_location.attribute == SCHEMA_LOCATION
        assert association.source_location.path[-1].name == "root"


def test_no_namespace_schema_location_becomes_a_single_association(xml_document):
    report = discover(xml_document(f'<root {XSI} xsi:noNamespaceSchemaLocation="main.xsd"/>'))
    assert [(a.namespace, a.href, a.source, a.ordinal) for a in report.xsd_associations] == [
        (None, "main.xsd", "noNamespaceSchemaLocation", 0)
    ]
    location = report.xsd_associations[0].source_location
    assert location is not None
    assert location.attribute == NO_NAMESPACE_LOCATION
    assert report.issues == ()


def test_no_namespace_href_is_preserved_exactly_as_authored(xml_document):
    # Matches the legacy pairs helper, which returns the authored value
    # unchanged rather than stripping surrounding whitespace.
    report = discover(xml_document(f'<root {XSI} xsi:noNamespaceSchemaLocation="  main.xsd  "/>'))
    assert [a.href for a in report.xsd_associations] == ["  main.xsd  "]
    assert report.issues == ()


def test_both_hint_attributes_are_complementary_and_report_no_conflict(xml_document):
    # Valid namespaced schemaLocation pairs plus a no-namespace hint are
    # complementary under XSD semantics, not conflicting.
    report = discover(
        xml_document(
            f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b b.xsd"'
            ' xsi:noNamespaceSchemaLocation="main.xsd"/>'
        )
    )
    assert [(a.namespace, a.href, a.ordinal) for a in report.xsd_associations] == [
        ("urn:a", "a.xsd", 0),
        ("urn:b", "b.xsd", 1),
        (None, "main.xsd", 2),
    ]
    assert report.issues == ()


def test_odd_schema_location_pairs_are_a_diagnostic_without_mutation(xml_document):
    document = xml_document(f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b"/>')
    before = _root_attributes(document)
    report = discover(document)
    assert report.xsd_associations == ()
    assert [i.code for i in report.issues] == ["association-xsd-odd-pairs"]
    issue = report.issues[0]
    assert issue.target == "schemaLocation"
    assert issue.ordinal == 1
    assert issue.location is not None
    assert issue.location.attribute == SCHEMA_LOCATION
    # Discovery never applies the legacy repair: the authored attributes are
    # exactly as parsed, with no rewritten no-namespace hint added.
    after = _root_attributes(document)
    assert after == before
    assert after[SCHEMA_LOCATION] == "urn:a a.xsd urn:b"
    assert NO_NAMESPACE_LOCATION not in after


def test_odd_pairs_with_a_no_namespace_hint_report_the_hint_and_a_conflict(xml_document):
    # The legacy repair would rewrite the odd schemaLocation into the
    # no-namespace slot, overwriting the explicit hint: that is exactly
    # the conflicting shape. The explicit hint stays visible.
    report = discover(
        xml_document(
            f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b"'
            ' xsi:noNamespaceSchemaLocation="main.xsd"/>'
        )
    )
    assert [(a.namespace, a.href, a.ordinal) for a in report.xsd_associations] == [
        (None, "main.xsd", 0)
    ]
    assert [i.code for i in report.issues] == [
        "association-xsd-odd-pairs",
        "association-xsd-conflicting-hints",
    ]
    odd_issue, conflict_issue = report.issues
    assert (odd_issue.target, odd_issue.ordinal) == ("schemaLocation", 1)
    assert conflict_issue.target == "noNamespaceSchemaLocation"
    assert conflict_issue.ordinal == 0
    assert conflict_issue.severity == "warning"
    assert conflict_issue.location is not None
    assert conflict_issue.location.attribute == NO_NAMESPACE_LOCATION


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_schema_location_with_a_no_namespace_hint_reports_a_conflict(xml_document, value):
    report = discover(
        xml_document(
            f'<root {XSI} xsi:schemaLocation="{value}" xsi:noNamespaceSchemaLocation="main.xsd"/>'
        )
    )
    assert [(a.namespace, a.href, a.ordinal) for a in report.xsd_associations] == [
        (None, "main.xsd", 0)
    ]
    assert [i.code for i in report.issues] == [
        "association-xsd-empty-location",
        "association-xsd-conflicting-hints",
    ]
    conflict_issue = report.issues[1]
    assert conflict_issue.target == "noNamespaceSchemaLocation"
    assert conflict_issue.ordinal == 0
    assert conflict_issue.severity == "warning"


@pytest.mark.parametrize(
    ("schema_value", "no_namespace_value", "schema_code"),
    [
        ("urn:a a.xsd urn:b", "", "association-xsd-odd-pairs"),
        ("urn:a a.xsd urn:b", "   ", "association-xsd-odd-pairs"),
        ("", "", "association-xsd-empty-location"),
        ("   ", "   ", "association-xsd-empty-location"),
    ],
)
def test_malformed_schema_location_with_an_empty_no_namespace_hint_has_no_conflict(
    xml_document, schema_value, no_namespace_value, schema_code
):
    # No usable no-namespace hint means nothing competes for the slot:
    # only the malformed-pair and empty-location diagnostics appear.
    report = discover(
        xml_document(
            f'<root {XSI} xsi:schemaLocation="{schema_value}"'
            f' xsi:noNamespaceSchemaLocation="{no_namespace_value}"/>'
        )
    )
    assert report.xsd_associations == ()
    assert [i.code for i in report.issues] == [
        schema_code,
        "association-xsd-empty-location",
    ]


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_schema_location_is_a_diagnostic(xml_document, value):
    report = discover(xml_document(f'<root {XSI} xsi:schemaLocation="{value}"/>'))
    assert report.xsd_associations == ()
    assert [i.code for i in report.issues] == ["association-xsd-empty-location"]
    issue = report.issues[0]
    assert issue.target == "schemaLocation"
    assert issue.ordinal == 0


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_no_namespace_location_is_a_diagnostic(xml_document, value):
    report = discover(xml_document(f'<root {XSI} xsi:noNamespaceSchemaLocation="{value}"/>'))
    assert report.xsd_associations == ()
    assert [i.code for i in report.issues] == ["association-xsd-empty-location"]
    issue = report.issues[0]
    assert issue.target == "noNamespaceSchemaLocation"
    assert issue.ordinal == 0


def test_valid_pairs_with_an_empty_no_namespace_hint_report_both_findings(xml_document):
    report = discover(
        xml_document(
            f'<root {XSI} xsi:schemaLocation="urn:a a.xsd" xsi:noNamespaceSchemaLocation=""/>'
        )
    )
    assert [(a.namespace, a.href, a.ordinal) for a in report.xsd_associations] == [
        ("urn:a", "a.xsd", 0)
    ]
    assert [i.code for i in report.issues] == ["association-xsd-empty-location"]
    assert report.issues[0].target == "noNamespaceSchemaLocation"
    assert report.issues[0].ordinal == 1


def test_discovery_does_not_mutate_xdm_attributes(xml_document):
    document = xml_document(
        f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b"'
        ' xsi:noNamespaceSchemaLocation="main.xsd"><child>text</child></root>'
    )
    before = _root_attributes(document)
    first = discover(document)
    assert _root_attributes(document) == before
    second = discover(document)
    assert _root_attributes(document) == before
    assert second.xsd_associations == first.xsd_associations
    assert [i.code for i in second.issues] == [i.code for i in first.issues]


def test_shared_mapping_helper_matches_legacy_pair_semantics():
    cases = [
        (
            {SCHEMA_LOCATION: "urn:a a.xsd urn:b b.xsd", NO_NAMESPACE_LOCATION: "main.xsd"},
            [("urn:a", "a.xsd"), ("urn:b", "b.xsd"), (None, "main.xsd")],
        ),
        ({SCHEMA_LOCATION: "urn:a a.xsd urn:b"}, []),
        (
            {SCHEMA_LOCATION: "urn:a a.xsd urn:b", NO_NAMESPACE_LOCATION: "main.xsd"},
            [(None, "main.xsd")],
        ),
        ({SCHEMA_LOCATION: "   "}, []),
        ({NO_NAMESPACE_LOCATION: "main.xsd"}, [(None, "main.xsd")]),
        ({}, []),
    ]
    for attributes, expected in cases:
        assert schema_location_pairs_from_attributes(attributes) == expected


def test_legacy_schema_location_pairs_delegates_to_the_mapping_helper():
    root = ET.fromstring(
        f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b b.xsd"'
        ' xsi:noNamespaceSchemaLocation="main.xsd"/>'
    )
    expected = [("urn:a", "a.xsd"), ("urn:b", "b.xsd"), (None, "main.xsd")]
    assert schema_location_pairs(root) == expected
    assert schema_location_pairs(root) == schema_location_pairs_from_attributes(root.attrib)

    odd = ET.fromstring(
        f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b"'
        ' xsi:noNamespaceSchemaLocation="main.xsd"/>'
    )
    # Legacy semantics: odd schema pairs are dropped, the no-namespace
    # hint is still appended last.
    assert schema_location_pairs(odd) == [(None, "main.xsd")]


def test_legacy_schema_location_info_rewrites_odd_pairs_unchanged():
    root = ET.fromstring(f'<root {XSI} xsi:schemaLocation="only.xsd"/>')
    report = ValidationReport()
    assert schema_location_info(root, "l", report=report) == "only.xsd"
    assert schema_location_info(root, "n", report=report) is None
    assert schema_location_info(root, "t", report=report).endswith("noNamespaceSchemaLocation")
    assert SCHEMA_LOCATION not in root.attrib
    assert root.attrib[NO_NAMESPACE_LOCATION] == "only.xsd"
    assert [w.code for w in report.warnings] == ["schema-hint"]


def test_legacy_schema_location_info_valid_pairs_are_unchanged():
    root = ET.fromstring(f'<root {XSI} xsi:schemaLocation="urn:a a.xsd"/>')
    before = dict(root.attrib)
    assert schema_location_info(root, "n") == "urn:a"
    assert schema_location_info(root, "l") == "a.xsd"
    assert schema_location_info(root, "t").endswith("schemaLocation")
    assert root.attrib == before


def test_resolve_schema_hint_keeps_the_legacy_repair_behavior(tmp_path):
    root = ET.fromstring(f'<root {XSI} xsi:schemaLocation="only.xsd"/>')
    assert resolve_schema_hint(root, tmp_path) == (None, str(tmp_path / "only.xsd"))
    assert SCHEMA_LOCATION not in root.attrib
    assert root.attrib[NO_NAMESPACE_LOCATION] == "only.xsd"


def test_xsd_associations_follow_all_prolog_associations(xml_document):
    report = discover(
        xml_document(
            '<?oasis-xml-catalog catalog="cat.xml"?>'
            '<?xml-model href="model.xsd"?>'
            '<?xml-stylesheet href="a.xsl" type="text/xsl"?>'
            f'<root {XSI} xsi:schemaLocation="urn:a a.xsd"'
            ' xsi:noNamespaceSchemaLocation="main.xsd"/>'
        )
    )
    assert [type(a).__name__ for a in report.associations] == [
        "CatalogAssociation",
        "XmlModelAssociation",
        "StylesheetAssociation",
        "XsdAssociation",
        "XsdAssociation",
    ]
    # Prolog ordinals count candidate PIs; XSD ordinals count hint pairs.
    assert [a.ordinal for a in report.associations] == [0, 1, 2, 0, 1]
    assert [a.source for a in report.xsd_associations] == [
        "schemaLocation",
        "noNamespaceSchemaLocation",
    ]
    assert report.issues == ()


def test_root_without_hints_has_no_xsd_findings(xml_document):
    report = discover(xml_document("<root><child/></root>"))
    assert report.xsd_associations == ()
    assert report.issues == ()


def test_only_the_root_elements_hints_are_read(xml_document):
    report = discover(xml_document(f'<root {XSI}><child xsi:schemaLocation="urn:a a.xsd"/></root>'))
    assert report.xsd_associations == ()
    assert report.issues == ()


def test_extract_xsd_associations_without_a_root_is_empty():
    assert extract_xsd_associations(None) == ((), ())


def test_max_associations_counts_xsd_pairs(xml_document):
    limits = AssociationLimits(max_associations=2)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document(
                '<?xml-model href="model.xsd"?>'
                f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b b.xsd"/>'
            ),
            limits=limits,
        )
    assert caught.value.budget == "max_associations"
    assert caught.value.configured == 2
    assert caught.value.observed == 3
    assert caught.value.target == "schemaLocation"
    assert caught.value.ordinal == 1


def test_max_associations_counts_the_no_namespace_hint(xml_document):
    limits = AssociationLimits(max_associations=1)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document(
                '<?xml-stylesheet href="a.xsl"?>'
                f'<root {XSI} xsi:noNamespaceSchemaLocation="main.xsd"/>'
            ),
            limits=limits,
        )
    assert caught.value.budget == "max_associations"
    assert caught.value.observed == 2
    assert caught.value.target == "noNamespaceSchemaLocation"
    assert caught.value.ordinal == 0


def test_extract_stops_at_first_excess_pair(xml_document):
    document = xml_document(
        f'<root {XSI} xsi:schemaLocation="urn:a a.xsd urn:b b.xsd urn:c c.xsd"/>'
    )
    root = document.tree.root_element
    unlimited, _issues = extract_xsd_associations(root)
    assert len(unlimited) == 3
    limits = AssociationLimits(max_associations=2)
    with pytest.raises(AssociationLimitError) as caught:
        extract_xsd_associations(root, limits=limits, accepted=1)
    assert caught.value.budget == "max_associations"
    assert caught.value.configured == 2
    assert caught.value.observed == 3
    assert caught.value.target == "schemaLocation"
    assert caught.value.ordinal == 1


def test_root_xml_base_is_carried_on_xsd_association(xml_document):
    report = discover(
        xml_document(
            f'<root {XSI} xml:base="https://example.test/base/" '
            'xsi:noNamespaceSchemaLocation="main.xsd"/>'
        )
    )
    assert report.xsd_associations[0].base_uri == "https://example.test/base/"


def test_xsd_associations_property_filters_in_order():
    catalog = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True)
    model = XmlModelAssociation(href="m.xsd", ordinal=1)
    sheet = StylesheetAssociation(href="a.xsl", ordinal=2)
    first = XsdAssociation(href="a.xsd", namespace="urn:a", source="schemaLocation", ordinal=0)
    second = XsdAssociation(
        href="main.xsd", namespace=None, source="noNamespaceSchemaLocation", ordinal=1
    )
    report = AssociationReport(associations=(catalog, first, model, sheet, second))
    assert report.xsd_associations == (first, second)
    assert report.stylesheets == (sheet,)


def test_xsd_association_shape_and_frozenness(xml_document):
    association = discover(
        xml_document(f'<root {XSI} xsi:noNamespaceSchemaLocation="main.xsd"/>')
    ).xsd_associations[0]
    assert not hasattr(association, "pseudo_attributes")
    assert not hasattr(association, "content")
    assert not hasattr(association, "target")
    with pytest.raises(FrozenInstanceError):
        association.href = "other.xsd"  # type: ignore[misc]
