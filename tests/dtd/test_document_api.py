from io import StringIO

from pyxsd.dtd.schema import DTDSchema
from pyxsd.pipeline.documents import ValidatedXdmView
from pyxsd.pipeline.values import DocumentProvenance, SourceRef


def test_document_queries_use_the_expanded_projection():
    schema = DTDSchema.compile(
        StringIO('<!ELEMENT r (item)><!ATTLIST r xmlns CDATA "urn:test"><!ELEMENT item EMPTY>')
    )
    result = schema.parse(StringIO("<r><item/></r>"), root="r")
    expanded = result.schemaless.root._children_[0]
    assert result.find("./{urn:test}item") is expanded
    assert result.findall("./t:item", namespaces={"t": "urn:test"}) == [expanded]
    assert result.xpath("./t:item", namespaces={"t": "urn:test"}) == [expanded]
    assert result.querySelector("t|item", namespaces={"t": "urn:test"}) is expanded
    assert result.querySelectorAll("t|item", namespaces={"t": "urn:test"}) == [expanded]
    address = "/{urn:test}r/{urn:test}item"
    assert result.view_at(address).node is expanded
    assert result.methods_at(address) == result.schemaless.methods_at(address)
    view = ValidatedXdmView(
        "dtd",
        result.to_xdm(),
        DocumentProvenance(SourceRef("memory", "example")),
        checked_document=result,
    )
    assert view.checked_document is result
