"""Prolog-scope discovery, lexical facts, and ignored-PI tests."""

from __future__ import annotations

from io import BytesIO

import pytest

from pyxsd.associations._prolog import PiByteSpan, byte_span_to_text_span, scan_prolog
from pyxsd.associations.discovery import discover
from pyxsd.associations.errors import AssociationLimitError
from pyxsd.associations.model import AssociationLimits
from pyxsd.exceptions import PyXSDError
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.nodes import XdmDocument


def test_unknown_prolog_pi_is_not_an_association_or_issue(xml_document):
    report = discover(xml_document('<?unknown data?><?oasis-xml-catalog catalog="a.xml"?><root/>'))
    assert [c.catalog for c in report.catalogs] == ["a.xml"]
    assert report.catalogs[0].ordinal == 0
    assert report.issues == ()


def test_comment_in_prolog_is_ignored(xml_document):
    report = discover(xml_document('<!-- note --><?oasis-xml-catalog catalog="a.xml"?><root/>'))
    assert [c.catalog for c in report.catalogs] == ["a.xml"]
    assert report.issues == ()


def test_xml_model_and_stylesheet_produce_associations_in_prolog_order(xml_document):
    report = discover(
        xml_document(
            '<?xml-model href="s.xsd"?><?xml-stylesheet href="s.xsl" type="text/xsl"?><root/>'
        )
    )
    assert report.catalogs == ()
    assert [m.href for m in report.xml_models] == ["s.xsd"]
    assert [s.href for s in report.stylesheets] == ["s.xsl"]
    assert [type(a).__name__ for a in report.associations] == [
        "XmlModelAssociation",
        "StylesheetAssociation",
    ]
    assert report.issues == ()


def test_nested_known_pi_is_out_of_prolog(xml_document):
    report = discover(xml_document('<root><?xml-model href="n.xsd"?><?unknown d?></root>'))
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-out-of-prolog"]
    issue = report.issues[0]
    assert issue.target == "xml-model"
    assert issue.ordinal == 0
    assert issue.severity == "ignored"
    assert issue.location is None
    assert issue.excerpt == '<?xml-model href="n.xsd"?>'


def test_nested_catalog_pi_is_out_of_prolog(xml_document):
    report = discover(xml_document('<root><?oasis-xml-catalog catalog="n.xml"?></root>'))
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-out-of-prolog"]
    assert report.issues[0].target == "oasis-xml-catalog"


def test_post_root_known_pi_is_out_of_prolog(xml_document):
    report = discover(xml_document('<root/><?xml-stylesheet href="s.xsl" type="text/xsl"?>'))
    assert report.catalogs == ()
    assert [i.code for i in report.issues] == ["association-out-of-prolog"]
    issue = report.issues[0]
    assert issue.target == "xml-stylesheet"
    assert issue.ordinal == 0
    assert issue.location is not None
    assert issue.location.span is not None
    assert issue.location.span.start == len("<root/>")


def test_ordinals_count_known_pis_in_document_order(xml_document):
    report = discover(
        xml_document(
            '<?oasis-xml-catalog catalog="a.xml"?>'
            '<root><?xml-model href="n.xsd"?></root>'
            '<?xml-stylesheet href="s.xsl" type="text/xsl"?>'
        )
    )
    assert [c.ordinal for c in report.catalogs] == [0]
    assert [(i.target, i.ordinal) for i in report.issues] == [
        ("xml-model", 1),
        ("xml-stylesheet", 2),
    ]


def test_candidate_pi_limit(xml_document):
    limits = AssociationLimits(max_candidate_pis=1)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document('<?oasis-xml-catalog catalog="a.xml"?><?xml-model href="s.xsd"?><root/>'),
            limits=limits,
        )
    assert caught.value.budget == "max_candidate_pis"
    assert caught.value.configured == 1
    assert caught.value.observed == 2
    assert caught.value.target == "xml-model"
    assert caught.value.ordinal == 1


def test_discover_accepts_pipeline_direct_document_and_element(xml_document):
    pipeline_document = xml_document('<?oasis-xml-catalog catalog="a.xml"?><root/>')
    assert discover(pipeline_document).catalogs[0].catalog == "a.xml"
    tree = pipeline_document.tree
    assert isinstance(tree, XdmDocument)
    assert discover(tree).catalogs[0].catalog == "a.xml"
    assert discover(tree.root_element).catalogs[0].catalog == "a.xml"


def test_report_source_defaults_and_explicit(xml_document, synthetic_document):
    pipeline_document = xml_document("<root/>")
    assert discover(pipeline_document).source == "memory"
    assert discover(pipeline_document.tree).source == "<memory>"
    assert discover(pipeline_document, source="doc.xml").source == "doc.xml"
    assert discover(synthetic_document, source="synthetic.xml").source == "synthetic.xml"
    assert discover(synthetic_document).source == "<memory>"


def test_discover_rejects_non_documents(fake_tree_document):
    with pytest.raises(TypeError):
        discover(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        discover(fake_tree_document)  # type: ignore[arg-type]


def test_discovery_is_read_only(xml_document):
    document = xml_document('<?oasis-xml-catalog catalog="a.xml"?><root><child>text</child></root>')
    before = [(c.kind, c.target, c.string_value) for c in document.tree.children]
    discover(document)
    after = [(c.kind, c.target, c.string_value) for c in document.tree.children]
    assert after == before
    assert document.tree.root_element.descendants[0].string_value == "text"


def test_scan_prolog_records_document_child_pis_and_doctype():
    catalog = '<?oasis-xml-catalog catalog="a.xml"?>'
    model = '<?xml-model href="s.xsd"?>'
    inner = '<?oasis-xml-catalog catalog="inner.xml"?>'
    nested = '<?xml-stylesheet href="n.xsl"?>'
    post = '<?xml-stylesheet href="p.xsl"?>'
    content = (
        '<?xml version="1.0"?>'
        + catalog
        + model
        + "<!DOCTYPE root ["
        + '<!ENTITY x "y">'
        + inner
        + "]>"
        + "<root>"
        + nested
        + "</root>"
        + post
    ).encode("utf-8")
    facts = scan_prolog(content)
    assert facts.has_lexical_source is True
    assert facts.has_internal_subset is True
    assert [p.target for p in facts.pis] == [
        "oasis-xml-catalog",
        "xml-model",
        "xml-stylesheet",
    ]
    assert content[facts.pis[0].start : facts.pis[0].end] == catalog.encode("utf-8")
    assert content[facts.pis[1].start : facts.pis[1].end] == model.encode("utf-8")
    assert content[facts.pis[2].start : facts.pis[2].end] == post.encode("utf-8")
    assert facts.pis[0].start == len('<?xml version="1.0"?>')
    assert facts.doctype_start is not None
    assert content[facts.doctype_start : facts.doctype_start + 9] == b"<!DOCTYPE"
    assert facts.doctype_end is not None
    assert content[facts.doctype_end - 1 : facts.doctype_end] == b">"


def test_scan_prolog_without_doctype():
    content = b'<?oasis-xml-catalog catalog="a.xml"?><root/>'
    facts = scan_prolog(content)
    assert facts.doctype_start is None
    assert facts.doctype_end is None
    assert facts.has_internal_subset is False
    assert facts.pis[0].start == 0
    assert facts.pis[0].end == len(content) - len("<root/>")


def test_scan_prolog_empty_content_has_no_lexical_source():
    facts = scan_prolog(b"")
    assert facts.has_lexical_source is False
    assert facts.pis == ()
    assert facts.doctype_start is None


def test_scan_prolog_malformed_content_raises():
    with pytest.raises(PyXSDError):
        scan_prolog(b"<root>")


def test_scan_prolog_utf16_variants():
    text = '<?oasis-xml-catalog catalog="u.xml"?><root/>'
    pi = '<?oasis-xml-catalog catalog="u.xml"?>'
    for data, codec in (
        (text.encode("utf-16"), "utf-16-le"),
        (b"\xfe\xff" + text.encode("utf-16-be"), "utf-16-be"),
        (text.encode("utf-16-le"), "utf-16-le"),
        (text.encode("utf-16-be"), "utf-16-be"),
    ):
        facts = scan_prolog(data)
        span = facts.pis[0]
        assert data[span.start : span.end] == pi.encode(codec)


def test_pi_end_helper_rejects_missing_terminator():
    from pyxsd.associations._prolog import _pi_end

    with pytest.raises(PyXSDError):
        _pi_end(b"<?target data", 0, 1, b"?>")


@pytest.mark.parametrize(
    ("content", "needle", "codec", "expected"),
    [
        (b'<?xml version="1.0"?>\n<?t?>x', "<?t?>", "utf-8", (22, 27, 2, 1, 2, 6)),
        (b"\xef\xbb\xbf<?t?>x", "<?t?>", "utf-8", (0, 5, 1, 1, 1, 6)),
        ("<?t?>\n<r/>".encode("utf-16"), "<?t?>", "utf-16-le", (0, 5, 1, 1, 1, 6)),
        (b"\xfe\xff" + "<?t?><r/>".encode("utf-16-be"), "<?t?>", "utf-16-be", (0, 5, 1, 1, 1, 6)),
        ("<?t?><r/>".encode("utf-16-le"), "<?t?>", "utf-16-le", (0, 5, 1, 1, 1, 6)),
        ("<?t?><r/>".encode("utf-16-be"), "<?t?>", "utf-16-be", (0, 5, 1, 1, 1, 6)),
        (
            b'<?xml version="1.0" encoding="ISO-8859-1"?><?t caf\xe9?><r/>',
            "<?t caf\u00e9?>",
            "iso8859-1",
            (43, 53, 1, 44, 1, 54),
        ),
        (
            b'<?xml version="1.0" encoding="bogus-codec"?><?t?><r/>',
            "<?t?>",
            "utf-8",
            (44, 49, 1, 45, 1, 50),
        ),
        (b"<r>\r\n<?t?></r>", "<?t?>", "utf-8", (5, 10, 2, 1, 2, 6)),
        (b"<r>\r<?t?></r>", "<?t?>", "utf-8", (4, 9, 2, 1, 2, 6)),
        (b"<r>\n<?t?></r>", "<?t?>", "utf-8", (4, 9, 2, 1, 2, 6)),
        (b"<r><?t?></r>\r", "<?t?>", "utf-8", (3, 8, 1, 4, 1, 9)),
    ],
)
def test_byte_span_to_text_span(content, needle, codec, expected):
    start = content.find(needle.encode(codec))
    assert start >= 0
    end = start + len(needle.encode(codec))
    span = byte_span_to_text_span(content, PiByteSpan("t", start, end))
    assert (span.start, span.end, span.line, span.column, span.end_line, span.end_column) == (
        expected
    )


def test_discover_decodes_source_once_for_multiple_findings(xml_document, monkeypatch):
    import pyxsd.associations._prolog as prolog

    document = xml_document(
        '<?oasis-xml-catalog catalog="a.xml"?>'
        '<?xml-model href="s.xsd"?>'
        "<root/>"
        '<?xml-stylesheet href="s.xsl" type="text/xsl"?>'
    )
    real_decode_source = prolog._decode_source
    decode_calls: list[bytes] = []

    def counting_decode_source(content: bytes) -> tuple[str, int]:
        decode_calls.append(content)
        return real_decode_source(content)

    monkeypatch.setattr(prolog, "_decode_source", counting_decode_source)
    report = discover(document)
    assert [c.catalog for c in report.catalogs] == ["a.xml"]
    assert [m.href for m in report.xml_models] == ["s.xsd"]
    assert [i.code for i in report.issues] == ["association-out-of-prolog"]
    assert report.catalogs[0].source_location is not None
    assert report.xml_models[0].source_location is not None
    assert report.issues[0].location is not None
    assert decode_calls == [document.tree.source_index.content]


def test_text_locator_handles_out_of_order_and_repeated_spans():
    from pyxsd.associations._prolog import _TextSpanLocator

    content = b"<?a?>\n<?b?><r/>"
    locator = _TextSpanLocator(content)
    second_span = PiByteSpan("b", 6, 11)
    first_span = PiByteSpan("a", 0, 5)
    second = locator.text_span(second_span)
    assert (second.start, second.end, second.line, second.column, second.end_line) == (
        6,
        11,
        2,
        1,
        2,
    )
    assert second.end_column == 6
    first = locator.text_span(first_span)
    assert (first.start, first.end, first.line, first.column, first.end_line) == (0, 5, 1, 1, 1)
    assert first.end_column == 6
    assert locator.text_span(first_span) == first
    assert locator.text_span(second_span) == second


def test_byte_span_to_text_span_crlf_boundary_positions():
    content = b"<r>\r\n<?t?></r>"
    at_cr = byte_span_to_text_span(content, PiByteSpan("t", 3, 4))
    assert (at_cr.start, at_cr.end, at_cr.line, at_cr.column, at_cr.end_line, at_cr.end_column) == (
        3,
        4,
        1,
        4,
        2,
        1,
    )
    between_cr_lf = byte_span_to_text_span(content, PiByteSpan("t", 4, 5))
    assert (
        between_cr_lf.start,
        between_cr_lf.end,
        between_cr_lf.line,
        between_cr_lf.column,
        between_cr_lf.end_line,
        between_cr_lf.end_column,
    ) == (4, 5, 2, 1, 2, 1)


def test_hand_built_document_without_root_element():
    document = XdmDocument(
        source_name="<empty>",
        source_index=SourceIndex("<empty>", b"<unused/>"),
        document_uri=None,
        base_uri=None,
    )
    report = discover(document)
    assert report.source == "<empty>"
    assert report.associations == ()
    assert report.issues == ()


def test_mismatched_source_index_without_pis_fails_closed():
    document = XdmDocument.parse(
        BytesIO(b'<?oasis-xml-catalog catalog="cat.xml"?><root/>'),
        source_index=SourceIndex("<other>", b"<other/>"),
    )
    report = discover(document)
    assert [c.catalog for c in report.catalogs] == ["cat.xml"]
    assert report.catalogs[0].ordering_valid is False
    assert report.catalogs[0].source_location is None
    assert [i.code for i in report.issues] == ["association-provenance-required"]


def test_mismatched_source_index_content_fails_closed():
    other = b'<?oasis-xml-catalog catalog="other.xml"?><other/>'
    document = XdmDocument.parse(
        BytesIO(b'<?oasis-xml-catalog catalog="cat.xml"?><root/>'),
        source_index=SourceIndex("<other>", other),
    )
    report = discover(document)
    assert [c.catalog for c in report.catalogs] == ["cat.xml"]
    assert report.catalogs[0].ordering_valid is False
    assert report.catalogs[0].source_location is None
    assert [i.code for i in report.issues] == ["association-provenance-required"]


def test_doctype_start_helper_rejects_missing_marker():
    from pyxsd.associations._prolog import _doctype_start

    with pytest.raises(PyXSDError):
        _doctype_start(b"<root/>", 3, 1, b"<!DOCTYPE")
