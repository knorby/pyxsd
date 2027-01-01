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
