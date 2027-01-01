from io import StringIO

import pytest

from pyxsd.dtd.schema import DTDSchema
from pyxsd.pipeline.errors import CapabilityUnavailable
from pyxsd.xdm.errors import XdmInputError


def test_projection_preserves_namespace_aliases_and_effective_values(tmp_path):
    dtd = tmp_path / "grammar.dtd"
    dtd.write_text(
        "<!ELEMENT p:root (p:item,q:item)>"
        '<!ATTLIST p:root xmlns:p CDATA #REQUIRED xmlns:q CDATA "urn:test">'
        "<!ELEMENT p:item (#PCDATA)><!ELEMENT q:item (#PCDATA)>"
        '<!ATTLIST q:item a CDATA "default">'
        '<!ENTITY text "a&amp;b">'
    )
    schema = DTDSchema.compile(dtd)
    result = schema.parse(
        StringIO('<p:root xmlns:p="urn:test"><p:item>&text;</p:item><q:item/></p:root>'),
        root="p:root",
    )
    assert result.is_valid
    dtd.unlink()
    expanded = result.schemaless
    assert expanded.root._name_ == "{urn:test}root"
    assert [child._name_ for child in expanded.root._children_] == ["{urn:test}item"] * 2
    assert expanded.root._children_[0].text_value() == "a&b"
    assert expanded.root._children_[1]._attribs_ == {"a": "default"}
    xdm = result.to_xdm()
    assert xdm is result.to_xdm()
    assert [node.prefix for node in xdm.root_element.children] == ["p", "q"]
    assert xdm.root_element.children[0].string_value == "a&b"
    assert xdm.root_element.children[1].attributes[0].string_value == "default"
    assert result.root._children_[1]._name_ == "q:item"


@pytest.mark.parametrize(
    "operation",
    [
        lambda doc: doc.schemaless,
        lambda doc: doc.to_xdm(),
        lambda doc: doc.xpath("."),
        lambda doc: doc.find("."),
        lambda doc: doc.findall("."),
        lambda doc: doc.querySelector("*"),
        lambda doc: doc.querySelectorAll("*"),
        lambda doc: doc.view_at("/p:r"),
        lambda doc: doc.methods_at("/p:r"),
    ],
)
def test_unbound_prefix_only_blocks_namespace_operations(operation):
    schema = DTDSchema.compile(StringIO("<!ELEMENT p:r EMPTY>"))
    result = schema.parse(StringIO("<p:r/>"), root="p:r")
    assert result.is_valid
    with pytest.raises(CapabilityUnavailable) as failure:
        operation(result)
    assert failure.value.code == "dtd-namespace-projection-unavailable"
    assert result.to_string() == "<p:r/>"
    assert list(result.walk()) == [result.root]
    assert result.locate(result.root.source_location).bound is result.root


def test_xdm_keeps_source_base_and_refuses_a_stale_lexical_revision(tmp_path):
    schema = DTDSchema.compile(
        StringIO("<!ELEMENT r (#PCDATA)><!ATTLIST r xml:base CDATA #IMPLIED>")
    )
    instance = tmp_path / "source.xml"
    instance.write_text('<r xml:base="sub/">old</r>')
    result = schema.parse(instance, root="r")
    xdm = result.to_xdm()
    assert xdm.root_element.base_uri == (tmp_path / "sub").as_uri() + "/"
    result.root.set_text("edited")
    with pytest.raises(XdmInputError, match="changed"):
        result.to_xdm()
