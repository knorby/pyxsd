"""``xml-stylesheet`` metadata, validity, and supported determinations."""

from __future__ import annotations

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
)


def test_stylesheet_metadata_and_invalid_alternate(xml_document):
    valid = discover(
        xml_document(
            '<?xml-stylesheet href="#style" type="text/xsl" '
            'title="Print" media="print" alternate="yes"?><root/>'
        )
    ).stylesheets[0]
    assert (valid.alternate, valid.title, valid.media) == (True, "Print", "print")
    assert valid.href == "#style"
    assert any(
        i.code == "association-alternate-title"
        for i in discover(
            xml_document('<?xml-stylesheet href="a.xsl" alternate="yes"?><root/>')
        ).issues
    )
    assert valid.type == "text/xsl"
    assert valid.supported is True
    assert valid.charset is None
    assert valid.ordinal == 0
    assert valid.target == "xml-stylesheet"


def test_optional_type_and_missing_fields_default(xml_document):
    report = discover(xml_document('<?xml-stylesheet href="a.xsl"?><root/>'))
    sheet = report.stylesheets[0]
    assert sheet.type is None
    assert sheet.title is None
    assert sheet.media is None
    assert sheet.charset is None
    assert sheet.alternate is False
    # A missing type is allowed; root evidence is deferred to resolution.
    assert sheet.supported is True
    assert report.issues == ()


def test_application_xslt_xml_type_is_supported(xml_document):
    sheet = discover(
        xml_document('<?xml-stylesheet href="a.xsl" type="application/xslt+xml"?><root/>')
    ).stylesheets[0]
    assert sheet.type == "application/xslt+xml"
    assert sheet.supported is True


def test_application_xml_type_is_allowed_pending_root_evidence(xml_document):
    sheet = discover(
        xml_document('<?xml-stylesheet href="a.xsl" type="application/xml"?><root/>')
    ).stylesheets[0]
    assert sheet.type == "application/xml"
    assert sheet.supported is True


def test_unsupported_css_type_remains_visible_but_unsupported(xml_document):
    report = discover(xml_document('<?xml-stylesheet href="book.css" type="text/css"?><root/>'))
    assert [s.href for s in report.stylesheets] == ["book.css"]
    sheet = report.stylesheets[0]
    assert sheet.type == "text/css"
    assert sheet.supported is False
    assert report.issues == ()


def test_empty_type_is_retained_and_unsupported(xml_document):
    sheet = discover(xml_document('<?xml-stylesheet href="a.xsl" type=""?><root/>')).stylesheets[0]
    assert sheet.type == ""
    assert sheet.supported is False


@pytest.mark.parametrize(
    ("media_type", "expected"),
    [
        (None, True),
        ("text/xsl", True),
        ("application/xslt+xml", True),
        ("application/xml", True),
        ("TEXT/XSL", True),
        ("Application/XSLT+XML; charset=utf-8", True),
        ("APPLICATION/XML; charset=utf-8", True),
        ("Text/Xml", True),
        ("text/css", False),
        ("", False),
        ("application/xslt", False),
    ],
)
def test_stylesheet_supported_determination(media_type, expected):
    sheet = StylesheetAssociation(href="a.xsl", ordinal=0, type=media_type)
    assert sheet.supported is expected


def test_all_stylesheet_fields_are_retained(xml_document):
    content = (
        'href="sheet.xsl" type="text/xsl" title="Print" media="print" '
        'charset="utf-8" alternate="no"'
    )
    report = discover(xml_document(f"<?xml-stylesheet {content}?><root/>"))
    sheet = report.stylesheets[0]
    assert sheet.href == "sheet.xsl"
    assert sheet.type == "text/xsl"
    assert sheet.title == "Print"
    assert sheet.media == "print"
    assert sheet.charset == "utf-8"
    assert sheet.alternate is False
    assert sheet.ordinal == 0
    assert sheet.content == content
    assert sheet.pseudo_attributes.by_name["media"].value == "print"
    assert sheet.pseudo_attributes.by_name["charset"].value == "utf-8"
    assert sheet.source_location is not None
    assert sheet.source_location.span is not None
    assert sheet.source_location.span.start == 0
    assert sheet.source_location.span.end == len(f"<?xml-stylesheet {content}?>")
    assert report.issues == ()


def test_fragment_hrefs_are_preserved_exactly(xml_document):
    report = discover(
        xml_document(
            '<?xml-stylesheet href="#style" type="text/xsl"?>'
            '<?xml-stylesheet href="other.xsl#frag" type="text/xsl"?>'
            "<root/>"
        )
    )
    assert [s.href for s in report.stylesheets] == ["#style", "other.xsl#frag"]
    assert all(s.supported for s in report.stylesheets)


@pytest.mark.parametrize(
    "content",
    [
        'href="a.xsl" vendor="x"',
        'vendor="x" href="a.xsl"',
    ],
)
def test_unknown_pseudo_attribute_is_an_issue_not_an_association(xml_document, content):
    report = discover(xml_document(f"<?xml-stylesheet {content}?><root/>"))
    assert report.stylesheets == ()
    assert [i.code for i in report.issues] == ["association-stylesheet-unknown-attribute"]
    issue = report.issues[0]
    assert issue.target == "xml-stylesheet"
    assert issue.ordinal == 0
    assert "vendor" in issue.message
    assert issue.excerpt == f"<?xml-stylesheet {content}?>"
    assert issue.location is not None
    assert issue.location.span is not None
    assert issue.location.span.start == 0


@pytest.mark.parametrize("alternate", ["YES", "True", "1", ""])
def test_invalid_alternate_values_are_issues(xml_document, alternate):
    report = discover(
        xml_document(f'<?xml-stylesheet href="a.xsl" alternate="{alternate}"?><root/>')
    )
    assert report.stylesheets == ()
    assert [i.code for i in report.issues] == ["association-alternate-invalid"]
    assert report.issues[0].target == "xml-stylesheet"
    assert report.issues[0].ordinal == 0


def test_alternate_no_without_title_is_valid(xml_document):
    report = discover(xml_document('<?xml-stylesheet href="a.xsl" alternate="no"?><root/>'))
    sheet = report.stylesheets[0]
    assert sheet.alternate is False
    assert sheet.title is None
    assert report.issues == ()


def test_alternate_yes_with_empty_title_is_an_issue(xml_document):
    report = discover(
        xml_document('<?xml-stylesheet href="a.xsl" alternate="yes" title=""?><root/>')
    )
    assert report.stylesheets == ()
    assert [i.code for i in report.issues] == ["association-alternate-title"]


def test_alternate_no_with_empty_title_retains_the_empty_title(xml_document):
    report = discover(
        xml_document('<?xml-stylesheet href="a.xsl" alternate="no" title=""?><root/>')
    )
    sheet = report.stylesheets[0]
    assert sheet.alternate is False
    assert sheet.title == ""
    assert report.issues == ()


@pytest.mark.parametrize(
    "pseudo_attributes",
    [
        'type="text/xsl"',
        'href="" type="text/xsl"',
    ],
)
def test_missing_or_empty_href_is_an_issue(xml_document, pseudo_attributes):
    report = discover(xml_document(f"<?xml-stylesheet {pseudo_attributes}?><root/>"))
    assert report.stylesheets == ()
    assert [i.code for i in report.issues] == ["association-href-required"]
    assert report.issues[0].target == "xml-stylesheet"
    assert report.issues[0].ordinal == 0


def test_malformed_stylesheet_pseudo_attributes_become_an_issue(xml_document):
    report = discover(xml_document("<?xml-stylesheet href=a.xsl?><root/>"))
    assert report.stylesheets == ()
    assert [i.code for i in report.issues] == ["association-pseudo-attributes-invalid"]
    assert report.issues[0].target == "xml-stylesheet"
    assert report.issues[0].ordinal == 0


def test_duplicate_stylesheet_pseudo_attribute_becomes_an_issue(xml_document):
    report = discover(xml_document('<?xml-stylesheet href="a.xsl" href="b.xsl"?><root/>'))
    assert report.stylesheets == ()
    assert [i.code for i in report.issues] == ["association-pseudo-attributes-invalid"]


def test_stylesheet_association_is_frozen(xml_document):
    sheet = discover(xml_document('<?xml-stylesheet href="a.xsl"?><root/>')).stylesheets[0]
    with pytest.raises(FrozenInstanceError):
        sheet.href = "other.xsl"  # type: ignore[misc]


def test_stylesheets_preserve_interleaved_prolog_order(xml_document):
    report = discover(
        xml_document(
            '<?oasis-xml-catalog catalog="cat.xml"?>'
            '<?xml-stylesheet href="first.xsl" type="text/xsl"?>'
            '<?xml-model href="s.xsd"?>'
            '<?xml-stylesheet href="book.css" type="text/css"?>'
            "<root/>"
        )
    )
    assert [type(a).__name__ for a in report.associations] == [
        "CatalogAssociation",
        "StylesheetAssociation",
        "XmlModelAssociation",
        "StylesheetAssociation",
    ]
    assert [a.ordinal for a in report.associations] == [0, 1, 2, 3]
    assert [s.href for s in report.stylesheets] == ["first.xsl", "book.css"]
    assert [c.catalog for c in report.catalogs] == ["cat.xml"]
    assert [m.href for m in report.xml_models] == ["s.xsd"]
    assert report.issues == ()


def test_stylesheets_property_filters_in_order():
    catalog = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True)
    first = StylesheetAssociation(href="a.xsl", ordinal=1)
    model = XmlModelAssociation(href="s.xsd", ordinal=2)
    second = StylesheetAssociation(href="b.css", ordinal=3, type="text/css")
    report = AssociationReport(associations=(catalog, first, model, second))
    assert report.catalogs == (catalog,)
    assert report.xml_models == (model,)
    assert report.stylesheets == (first, second)


def test_stylesheets_are_not_group_filtered(xml_document):
    report = discover(
        xml_document('<?xml-model href="s.xsd"?><?xml-stylesheet href="a.xsl"?><root/>'),
        group="strict",
    )
    assert [s.href for s in report.stylesheets] == ["a.xsl"]
    assert report.xml_models[0].selected is False


def test_max_associations_counts_stylesheets(xml_document):
    limits = AssociationLimits(max_associations=1)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document('<?xml-model href="s.xsd"?><?xml-stylesheet href="a.xsl"?><root/>'),
            limits=limits,
        )
    assert caught.value.budget == "max_associations"
    assert caught.value.configured == 1
    assert caught.value.observed == 2
    assert caught.value.target == "xml-stylesheet"
    assert caught.value.ordinal == 1


def test_pseudo_content_limit_propagates_from_stylesheet(xml_document):
    limits = AssociationLimits(max_pi_content_characters=5)
    with pytest.raises(AssociationLimitError) as caught:
        discover(xml_document('<?xml-stylesheet href="a.xsl"?><root/>'), limits=limits)
    assert caught.value.budget == "max_pi_content_characters"
    assert caught.value.target == "xml-stylesheet"
    assert caught.value.ordinal == 0


def test_nested_stylesheet_is_ignored_not_an_association(xml_document):
    report = discover(xml_document('<root><?xml-stylesheet href="n.xsl"?></root>'))
    assert report.stylesheets == ()
    assert [i.code for i in report.issues] == ["association-out-of-prolog"]
    assert report.issues[0].target == "xml-stylesheet"
