from io import StringIO

import pytest

from pyxsd import Schema
from pyxsd.xdm.nodes import XdmDocument


def test_normalized_xml_id_and_no_guessed_id():
    from pyxsd.xpointer import select

    document = XdmDocument.parse(b'<r><a id="item" ID="item" name="item"/><b xml:id=" item "/></r>')
    result = select(document, "item")
    assert result.nodes == (document.root_element.children[1],)
    assert result.ids[0].source == "xml-id"


def test_duplicate_id_selects_first_and_retains_evidence():
    from pyxsd.xpointer import select

    document = XdmDocument.parse(b'<r><a xml:id="same"/><b xml:id="same"/></r>')
    result = select(document, "same")
    assert result.nodes == document.root_element.children[:1]
    assert [item.element for item in result.ids] == list(document.root_element.children)


def test_external_id_evidence_is_tied_to_a_snapshot():
    from pyxsd.xpointer import IdEvidence, select

    document = XdmDocument.parse(b"<r><a/><b/></r>")
    evidence = IdEvidence("item", document.root_element.children[1], "external")
    earlier = IdEvidence("item", document.root_element.children[0], "external")
    assert select(document, "item").status == "no-target"
    assert select(document, "item", ids=[evidence, earlier]).nodes == (earlier.element,)
    with pytest.raises(ValueError, match="snapshot"):
        select(XdmDocument.parse(b"<r><a/><b/></r>"), "item", ids=[evidence])


def test_dtd_id_requires_a_matching_lexical_declaration():
    from pyxsd.xpointer import select

    document = XdmDocument.parse(
        b"<!DOCTYPE r [<!ATTLIST p:a name ID #IMPLIED>]>"
        b'<r xmlns:p="urn:p" xmlns:q="urn:q"><q:a name="other"/><p:a name="item"/></r>'
    )
    assert select(document, "other").status == "no-target"
    assert select(document, "item").nodes == document.root_element.children[1:]
    assert select(document, "item").ids[0].source == "dtd"


def test_id_anchored_element_uses_child_position():
    from pyxsd.xpointer import select

    document = XdmDocument.parse(b'<r><s xml:id="intro">text<a/><!--c--><b/></s></r>')
    result = select(document, "element(intro/2)")
    assert result.nodes[0].name == "b"
    assert result.ids[0].element.name == "s"


def test_schema_evidences_id_attributes_and_element_parent():
    from pyxsd.xpointer import select

    schema = Schema.compile(
        StringIO("""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
      <xs:element name="r"><xs:complexType><xs:sequence>
        <xs:element name="address"><xs:complexType><xs:sequence>
          <xs:element name="anchor" type="xs:ID"/>
        </xs:sequence><xs:attribute name="key" type="xs:ID"/></xs:complexType></xs:element>
      </xs:sequence></xs:complexType></xs:element></xs:schema>""")
    )
    document = schema.parse(
        StringIO('<r><address key="attribute"><anchor>element</anchor></address></r>'),
        capture_xdm=True,
    ).to_xdm()
    (address,) = document.root_element.children
    for value in ("attribute", "element"):
        result = select(document, value)
        assert result.nodes == (address,)
        assert result.ids[0].source == "schema"


def test_caller_cannot_pass_off_supplied_id_as_schema_evidence():
    from pyxsd.xpointer import IdEvidence, select

    document = XdmDocument.parse(b"<r/>")
    evidence = IdEvidence("item", document.root_element, "schema")
    with pytest.raises(ValueError, match="must be external"):
        select(document, "item", ids=[evidence])
