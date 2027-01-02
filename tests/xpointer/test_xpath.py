import pytest

from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xpointer import PointerLimits, XPointerLimitError, select


@pytest.mark.parametrize(
    ("expression", "values"),
    [
        ("/book/info/title", ("T",)),
        ("/book/info/abstract/node()", ("pre", "middle", "post")),
        ("/book/reference", ("RTbody",)),
        ("/book/reference/node()[not(self::title)]", ("body",)),
        ("/reference/node()", ()),
        ("//*[local-name() = 'copyright']", ("C",)),
    ],
)
def test_docbook_node_selection_forms(expression, values):
    document = XdmDocument.parse(
        b"<book><info><title>T</title><abstract>pre<em>middle</em>post</abstract></info>"
        b"<copyright>C</copyright><reference><title>RT</title><para>body</para></reference></book>"
    )
    result = select(document, f"xpointer({expression})")
    assert tuple(node.string_value for node in result.nodes) == values


def test_xpath_id_selection_with_namespaces_and_identical_text():
    document = XdmDocument.parse(
        b'<section xmlns="http://docbook.org/ns/docbook" xml:id="intro">'
        b"<para>x<emphasis/>x</para></section>"
    )
    result = select(
        document,
        "xmlns(d=http://docbook.org/ns/docbook)xpath1(id('intro')/d:para/text())",
    )
    para = document.root_element.children[0]
    assert result.nodes == (para.children[0], para.children[2])
    assert result.nodes[0] is not result.nodes[1]


def test_union_is_unique_and_in_document_order():
    document = XdmDocument.parse(b"<r><a/><b/></r>")
    assert select(document, "xpath(/r/b | /r/a | /r/b)").nodes == document.root_element.children


@pytest.mark.parametrize(
    "expression",
    [
        "$x",
        "doc('x')",
        "collection()",
        "here()",
        "1",
        "()",
        "/nope",
        "1, 2",
        "/p:r",
        "/p:*",
        "2 * 3",
    ],
)
def test_xpath_unsupported_or_empty_results_try_next_part(expression):
    document = XdmDocument.parse(b"<r/>")
    assert select(document, f"xpointer({expression})element(/1)").winning_part == 2


def test_standard_profile_skips_xpath():
    document = XdmDocument.parse(b"<r/>")
    result = select(document, "xpath(/r)element(/1)", profile="standard")
    assert result.winning_part == 2
    assert result.parts[0].outcome == "unsupported"


def test_xpath_selects_namespace_nodes_and_indexes_multiple_ids():
    document = XdmDocument.parse(b'<r xmlns:p="urn:p"><a xml:id="a"/><b xml:id="b"/></r>')
    assert select(document, "xpath(/r/namespace::p)").nodes[0].string_value == "urn:p"
    assert select(document, "xpath(id('b a a'))").nodes == document.root_element.children


def test_xpath_stringifies_non_finite_numbers():
    document = XdmDocument.parse(b"<r/>")
    assert select(document, "xpath(/r[normalize-space(-'text') = 'NaN'])").nodes == (
        document.root_element,
    )
    huge_decimal = "9" * 350 + ".0"
    assert select(document, f"xpath(/r[normalize-space(-{huge_decimal}) = '-Infinity'])").nodes == (
        document.root_element,
    )


@pytest.mark.parametrize("decimal", ["0.000001", "-0.000001"])
def test_xpath_stringifies_small_numbers_in_decimal_notation(decimal):
    document = XdmDocument.parse(b"<r/>")
    assert select(document, f"xpath(/r[normalize-space({decimal}) = '{decimal}'])").nodes == (
        document.root_element,
    )


def test_work_is_charged_inside_predicates():
    document = XdmDocument.parse(b"<r>" + b"<a>payload</a>" * 100 + b"</r>")
    with pytest.raises(XPointerLimitError, match="max_work"):
        select(
            document,
            "xpath(//a[contains(., 'load')])element(/1)",
            limits=PointerLimits(max_work=200),
        )


@pytest.mark.parametrize(
    ("expression", "values"),
    [
        ("/", ("  start  middle end7",)),
        ("/r/a/../a[position() = last()]", ("7",)),
        ("/r/a/parent::r/a[1]", ("  start  middle end",)),
        ("/child::r/self::r/child::a[1]", ("  start  middle end",)),
        ("parent::node()", ()),
        ("/r/descendant::processing-instruction('target')", ("yes",)),
        ("/r/descendant-or-self::r/@class", ("listed",)),
        ("/r/a[starts-with(normalize-space(.), 'start')]", ("  start  middle end",)),
        ("/r/a[contains(., 'middle') and @n > -2]", ("  start  middle end",)),
        ("/r/a[@n = 7 or @n = 'missing']", ("7",)),
        ("/r/a[@n != not(@n)]", ("  start  middle end", "7")),
        ("/r/a[namespace-uri() = '' and local-name(nope) = '']", ("  start  middle end", "7")),
        ("/r/a[not(@n > nope)]", ("  start  middle end", "7")),
        ("/r/a[@n > 'not a number']", ()),
        ("/r/a[normalize-space(-2) = '-2']", ("  start  middle end", "7")),
        (
            "/r/a[normalize-space(1.5) = '1.5' and contains(not(nope), 'true')]",
            ("  start  middle end", "7"),
        ),
        (
            "/r/a[normalize-space(0) = '0' and normalize-space(nope) = '']",
            ("  start  middle end", "7"),
        ),
        ("/r/a[@n = @n]", ("  start  middle end", "7")),
        ("(/r/a)[2]", ("7",)),
    ],
)
def test_bounded_xpath_value_and_axis_semantics(expression, values):
    document = XdmDocument.parse(
        b'<r class="listed"><a n="-1">  start  <b>middle</b> end</a>'
        b'<a n="7">7</a><?target yes?><?other no?></r>'
    )
    actual = select(document, f"xpath({expression})")
    assert tuple(node.string_value for node in actual.nodes) == values
