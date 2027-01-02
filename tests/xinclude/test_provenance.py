from io import StringIO

from pyxsd import Schema
from pyxsd.binding import ParseModes
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.xinclude import Source, compose

XI = "http://www.w3.org/2001/XInclude"
BASE = "https://books.example/"
GRAMMAR = """<element xmlns="http://relaxng.org/ns/structure/1.0" name="book"
 datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes">
 <oneOrMore><element name="chapter"><optional><attribute name="base" ns="http://www.w3.org/XML/1998/namespace"/></optional>
 <element name="count"><data type="integer"/></element></element></oneOrMore>
</element>"""


def _book(count):
    return compose(
        Source(
            f'<book xmlns:xi="{XI}"><xi:include href="chapter"/><xi:include href="chapter"/></book>'.encode(),
            BASE + "book",
        ),
        version="1.1",
        resources={BASE + "chapter": f"<chapter><count>{count}</count></chapter>".encode()},
    )


def test_result_span_never_points_to_an_unrelated_authored_node():
    content = (
        f'<book xmlns:xi="{XI}"><xi:include href="chapter"/><chapter>local</chapter></book>'
    ).encode()
    composed = compose(
        Source(content, BASE + "book"),
        version="1.1",
        resources={BASE + "chapter": b"<chapter>included</chapter>"},
    )
    included, local = composed.document.root_element.children
    assert included.source_span() is None
    assert local.source_span() is None
    assert composed.origin(included).excerpt == b"<chapter>included</chapter>"
    assert composed.origin(local).excerpt == b"<chapter>local</chapter>"


def test_same_origin_different_include_occurrences():
    schema = RelaxNGSchema.compile(StringIO(GRAMMAR))
    composed = _book("bad")
    checked = composed.bind(schema)
    issues = tuple(checked.document.report)
    assert [issue.code for issue in issues] == ["invalid-scalar", "invalid-scalar"]
    explanations = [checked.explain(issue) for issue in issues]
    assert [item.status for item in explanations] == ["mapped", "mapped"]
    assert [item.result_location.path[1].index for item in explanations] == [1, 2]
    first, second = [item.origin for item in explanations]
    assert first.source_location == second.source_location
    assert first.excerpt == second.excerpt == b"<count>bad</count>"
    assert [item.chain[0].path[-1].index for item in (first, second)] == [1, 2]
    assert composed.origin(composed.document.root_element.children[0].children[0]) == first
    assert _book(7).bind(schema).document.is_valid


def test_reject_foreign_or_stale_including_equal_issues():
    schema = RelaxNGSchema.compile(StringIO(GRAMMAR))
    composed = _book("bad")
    a = composed.bind(schema)
    b = composed.bind(schema)
    issue = next(iter(a.document.report))
    assert b.explain(issue).status == "unavailable"
    a.document.root._children_.reverse()
    assert a.explain(issue).status == "unavailable"


def test_xsd_maps_invalid_scalars_to_their_own_include():
    schema = Schema.compile(
        StringIO("""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
        <xs:element name="book"><xs:complexType><xs:sequence>
          <xs:element name="chapter" maxOccurs="unbounded"><xs:complexType><xs:sequence>
            <xs:element name="count" type="xs:integer"/>
          </xs:sequence><xs:anyAttribute processContents="skip"/></xs:complexType></xs:element>
        </xs:sequence></xs:complexType></xs:element></xs:schema>"""),
        mode=ParseModes.LAX,
    )
    checked = _book("bad").bind(schema)
    issues = tuple(checked.document.report)
    assert len(issues) == 2
    origins = [checked.explain(issue).origin for issue in issues]
    assert [item.chain[0].path[-1].index for item in origins] == [1, 2]
    assert [item.excerpt for item in origins] == [b"<count>bad</count>"] * 2


def test_missing_attribute_has_no_composed_occurrence():
    schema = Schema.compile(
        StringIO("""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
        <xs:element name="r"><xs:complexType><xs:attribute name="required" use="required"/>
        </xs:complexType></xs:element></xs:schema>"""),
        mode=ParseModes.LAX,
    )
    checked = compose(Source(b"<r/>"), version="1.1").bind(schema)
    (issue,) = checked.document.report
    explanation = checked.explain(issue)
    assert issue.code == "missing-attribute"
    assert explanation.result_location.attribute == "required"
    assert explanation.reason == "unmapped-location"


def test_document_wide_diagnostic_has_no_composed_occurrence(monkeypatch):
    schema = RelaxNGSchema.compile(StringIO(GRAMMAR))
    original_parse = RelaxNGSchema.parse

    def parse_with_document_diagnostic(self, *args, **kwargs):
        document = original_parse(self, *args, **kwargs)
        document.report.add_error("Document-wide finding", code="document-wide")
        return document

    monkeypatch.setattr(RelaxNGSchema, "parse", parse_with_document_diagnostic)
    checked = _book(7).bind(schema)
    (issue,) = checked.document.report
    assert checked.explain(issue).reason == "no-instance-location"


def test_lexical_edit_invalidates_relaxng_origin_join():
    checked = _book("bad").bind(RelaxNGSchema.compile(StringIO(GRAMMAR)))
    issue = next(iter(checked.document.report))
    checked.document.root._children_[0]._children_[0].set_text("12")
    assert checked.explain(issue).reason == "stale-binding"


def test_inspect_uses_schema_document_capture():
    from pyxsd.xinclude import inspect

    schema = Schema.compile(
        StringIO("""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
        <xs:element name="r" type="xs:anyType"/></xs:schema>"""),
        mode=ParseModes.LAX,
    )
    document = schema.parse(
        StringIO(f'<r xmlns:xi="{XI}"><xi:include href="chapter"/></r>'), capture_xdm=True
    )
    (site,) = inspect(document, version="1.1")
    assert site.href == "chapter"
    assert site.location == document.to_xdm().root_element.children[0].source_location()
