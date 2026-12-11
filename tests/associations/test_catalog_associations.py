"""OASIS document-catalog ordering and association tests."""

from __future__ import annotations

from io import BytesIO

import pytest

from pyxsd.associations.discovery import discover
from pyxsd.associations.errors import AssociationLimitError
from pyxsd.associations.model import AssociationLimits
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.xdm.nodes import XdmDocument

LIMITS = AssociationLimits()


def test_catalog_pi_must_precede_doctype_and_uri_associations(xml_document):
    # The catalog PI precedes both the xml-model PI and the doctype, so this
    # ordering is valid. (The plan snippet asserted an order issue for this
    # exact input; that contradicts the design's ordering rules.)
    report = discover(
        xml_document(
            '<?oasis-xml-catalog catalog="late.xml"?>'
            '<?xml-model href="schema.rng"?>'
            "<!DOCTYPE root><root/>"
        )
    )
    assert [c.catalog for c in report.catalogs] == ["late.xml"]
    assert report.catalogs[0].ordering_valid is True
    assert report.issues == ()


def test_catalog_after_xml_model_is_late_and_omitted(xml_document):
    report = discover(
        xml_document(
            '<?xml-model href="schema.rng"?><?oasis-xml-catalog catalog="late.xml"?><root/>'
        )
    )
    assert report.catalogs == ()
    assert [m.href for m in report.xml_models] == ["schema.rng"]
    assert [i.code for i in report.issues] == ["association-catalog-order"]
    issue = report.issues[0]
    assert issue.target == "oasis-xml-catalog"
    assert issue.ordinal == 1
    assert issue.severity == "ignored"
    assert issue.excerpt == '<?oasis-xml-catalog catalog="late.xml"?>'
    assert issue.location is not None
    assert issue.location.span is not None
    assert issue.location.span.start == len('<?xml-model href="schema.rng"?>')


def test_catalog_after_stylesheet_is_late_and_omitted(xml_document):
    report = discover(
        xml_document(
            '<?xml-stylesheet href="style.xsl" type="text/xsl"?>'
            '<?oasis-xml-catalog catalog="late.xml"?>'
            "<root/>"
        )
    )
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-catalog-order"]
    assert report.issues[0].ordinal == 1


def test_catalog_after_doctype_is_late_and_omitted(xml_document):
    report = discover(
        xml_document('<!DOCTYPE root><?oasis-xml-catalog catalog="late.xml"?><root/>')
    )
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-catalog-order"]
    assert report.issues[0].ordinal == 0
    assert report.issues[0].location is not None
    assert report.issues[0].location.span is not None
    assert report.issues[0].location.span.start == len("<!DOCTYPE root>")


def test_catalog_inside_internal_subset_is_not_a_document_child(xml_document):
    report = discover(
        xml_document(
            "<!DOCTYPE root ["
            '<!ENTITY greeting "hello">'
            '<?oasis-xml-catalog catalog="inner.xml"?>'
            "]><root/>"
        )
    )
    assert report.catalogs == ()
    assert report.issues == ()


def test_multiple_valid_catalogs_append_in_document_order(xml_document):
    report = discover(
        xml_document(
            '<?xml version="1.0"?>'
            '<?oasis-xml-catalog catalog="first.xml"?>'
            '<?oasis-xml-catalog catalog="second.xml"?>'
            "<!DOCTYPE root><root/>"
        )
    )
    assert [c.catalog for c in report.catalogs] == ["first.xml", "second.xml"]
    assert [c.ordinal for c in report.catalogs] == [0, 1]
    assert all(c.ordering_valid for c in report.catalogs)
    assert report.associations == report.catalogs
    assert report.issues == ()


def test_first_catalog_valid_second_after_model_late(xml_document):
    report = discover(
        xml_document(
            '<?oasis-xml-catalog catalog="first.xml"?>'
            '<?xml-model href="schema.rng"?>'
            '<?oasis-xml-catalog catalog="second.xml"?>'
            "<root/>"
        )
    )
    assert [c.catalog for c in report.catalogs] == ["first.xml"]
    assert [i.code for i in report.issues] == ["association-catalog-order"]
    assert report.issues[0].ordinal == 2


def test_synthetic_xdm_cannot_enable_catalog_without_doctype_evidence(synthetic_document):
    report = discover(synthetic_document)
    assert report.catalogs[0].ordering_valid is False
    assert report.catalogs[0].catalog == "synthetic.xml"
    assert report.issues[0].code == "association-provenance-required"
    assert report.issues[0].target == "oasis-xml-catalog"
    assert report.issues[0].ordinal == 0
    assert report.issues[0].location is None


def test_missing_catalog_attribute_is_an_issue(xml_document):
    report = discover(xml_document("<?oasis-xml-catalog?><root/>"))
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-catalog-required"]
    assert report.issues[0].excerpt == "<?oasis-xml-catalog?>"
    assert report.issues[0].ordinal == 0


def test_wrong_catalog_attribute_name_is_missing(xml_document):
    report = discover(xml_document('<?oasis-xml-catalog href="a.xml"?><root/>'))
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-catalog-required"]


def test_empty_catalog_value_is_required_issue(xml_document):
    report = discover(xml_document('<?oasis-xml-catalog catalog=""?><root/>'))
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-catalog-required"]


def test_duplicate_catalog_pseudo_attribute_is_invalid(xml_document):
    report = discover(xml_document('<?oasis-xml-catalog catalog="a.xml" catalog="b.xml"?><root/>'))
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-pseudo-attributes-invalid"]
    issue = report.issues[0]
    assert issue.target == "oasis-xml-catalog"
    assert issue.ordinal == 0
    assert "duplicate" in issue.message


def test_malformed_catalog_pseudo_attributes_become_issue(xml_document):
    report = discover(xml_document("<?oasis-xml-catalog catalog=a.xml?><root/>"))
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-pseudo-attributes-invalid"]


def test_extra_pseudo_attributes_are_retained_on_valid_catalog(xml_document):
    report = discover(xml_document('<?oasis-xml-catalog catalog="a.xml" vendor="x"?><root/>'))
    assert [c.catalog for c in report.catalogs] == ["a.xml"]
    catalog = report.catalogs[0]
    assert catalog.pseudo_attributes.by_name["vendor"].value == "x"
    assert catalog.pseudo_attributes.by_name["catalog"].value == "a.xml"
    assert catalog.content == 'catalog="a.xml" vendor="x"'
    assert catalog.target == "oasis-xml-catalog"
    assert catalog.base_uri is None
    assert catalog.source_location is not None
    assert catalog.source_location.span is not None
    assert catalog.source_location.span.start == 0
    assert catalog.source_location.span.end == len(
        '<?oasis-xml-catalog catalog="a.xml" vendor="x"?>'
    )


def test_relative_catalog_retains_containing_document_base_uri():
    document = PipelineDocument(
        (
            XdmDocument.parse(
                BytesIO(b'<?oasis-xml-catalog catalog="cat/main.xml"?><root/>'),
                document_uri="file:///docs/doc.xml",
            ),
        ),
        FormatRef("text/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )
    report = discover(document)
    assert [c.catalog for c in report.catalogs] == ["cat/main.xml"]
    assert report.catalogs[0].base_uri == "file:///docs/doc.xml"


def test_no_dtd_validation_or_entity_expansion_or_fetch(xml_document):
    report = discover(
        xml_document(
            '<?oasis-xml-catalog catalog="a.xml"?>'
            "<!DOCTYPE root ["
            '<!ENTITY greeting "hello">'
            "<!ENTITY pi_like \"&lt;?oasis-xml-catalog catalog='evil.xml'?>\">"
            "]><root>&greeting;</root>"
        )
    )
    assert [c.catalog for c in report.catalogs] == ["a.xml"]
    assert report.issues == ()
    external = discover(
        xml_document(
            '<?oasis-xml-catalog catalog="a.xml"?>'
            '<!DOCTYPE root SYSTEM "missing-external.dtd"><root/>'
        )
    )
    assert [c.catalog for c in external.catalogs] == ["a.xml"]
    assert external.issues == ()


def test_document_catalog_limit(xml_document):
    limits = AssociationLimits(max_document_catalogs=1)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document(
                '<?oasis-xml-catalog catalog="a.xml"?><?oasis-xml-catalog catalog="b.xml"?><root/>'
            ),
            limits=limits,
        )
    assert caught.value.budget == "max_document_catalogs"
    assert caught.value.configured == 1
    assert caught.value.observed == 2
    assert caught.value.target == "oasis-xml-catalog"
    assert caught.value.ordinal == 1


def test_association_limit(xml_document):
    limits = AssociationLimits(max_associations=1)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document(
                '<?oasis-xml-catalog catalog="a.xml"?><?oasis-xml-catalog catalog="b.xml"?><root/>'
            ),
            limits=limits,
        )
    assert caught.value.budget == "max_associations"
    assert caught.value.configured == 1
    assert caught.value.observed == 2
    assert caught.value.ordinal == 1


def test_pseudo_content_limit_propagates_from_catalog(xml_document):
    limits = AssociationLimits(max_pi_content_characters=5)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document('<?oasis-xml-catalog catalog="a.xml"?><root/>'),
            limits=limits,
        )
    assert caught.value.budget == "max_pi_content_characters"
    assert caught.value.target == "oasis-xml-catalog"
    assert caught.value.ordinal == 0


def test_utf16_catalog_is_valid_with_character_span(xml_document):
    text = '<?oasis-xml-catalog catalog="u.xml"?><root/>'
    report = discover(xml_document(text.encode("utf-16")))
    assert [c.catalog for c in report.catalogs] == ["u.xml"]
    span = report.catalogs[0].source_location.span
    assert span is not None
    assert span.start == 0
    assert span.end == len('<?oasis-xml-catalog catalog="u.xml"?>')
    assert (span.line, span.column) == (1, 1)


def test_utf8_bom_catalog_is_valid(xml_document):
    data = b'\xef\xbb\xbf<?oasis-xml-catalog catalog="b.xml"?><root/>'
    report = discover(xml_document(data))
    assert [c.catalog for c in report.catalogs] == ["b.xml"]
    span = report.catalogs[0].source_location.span
    assert span is not None
    assert span.start == 0
    assert span.end == len('<?oasis-xml-catalog catalog="b.xml"?>')


def test_long_malformed_catalog_excerpt_is_bounded(xml_document):
    junk = "x" * 300
    report = discover(xml_document(f"<?oasis-xml-catalog {junk}?><root/>"))
    assert [i.code for i in report.issues] == ["association-pseudo-attributes-invalid"]
    excerpt = report.issues[0].excerpt
    assert excerpt is not None
    assert len(excerpt) == 128
    assert excerpt.startswith("<?oasis-xml-catalog ")


def test_report_catalogs_property_filters_non_catalog_associations():
    from pyxsd.associations.model import AssociationReport, CatalogAssociation

    kept = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True)
    report = AssociationReport(associations=(object(), kept))  # type: ignore[arg-type]
    assert report.catalogs == (kept,)
    assert report.associations[1] is kept


def test_catalog_association_is_frozen():
    from dataclasses import FrozenInstanceError

    from pyxsd.associations.model import CatalogAssociation

    association = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True)
    with pytest.raises(FrozenInstanceError):
        association.catalog = "other.xml"  # type: ignore[misc]
