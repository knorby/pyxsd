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
    "expression", ["$x", "doc('x')", "collection()", "here()", "1", "()", "/nope", "1, 2"]
)
def test_xpath_unsupported_or_empty_results_try_next_part(expression):
    document = XdmDocument.parse(b"<r/>")
    assert select(document, f"xpointer({expression})element(/1)").winning_part == 2


def test_standard_profile_skips_xpath():
    document = XdmDocument.parse(b"<r/>")
    result = select(document, "xpath(/r)element(/1)", profile="standard")
    assert result.winning_part == 2
    assert result.parts[0].outcome == "unsupported"


def test_work_is_charged_inside_predicates():
    document = XdmDocument.parse(b"<r>" + b"<a>payload</a>" * 100 + b"</r>")
    with pytest.raises(XPointerLimitError, match="max_work"):
        select(
            document,
            "xpath(//a[contains(., 'load')])element(/1)",
            limits=PointerLimits(max_work=200),
        )
