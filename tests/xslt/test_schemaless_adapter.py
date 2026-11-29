"""Schemaless XML at both XSLT document boundaries."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest
from tests.xslt.support import XSD_NS, stylesheet

from pyxsd.document_transform import AncillaryResultError
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.schema import Schema
from pyxsd.schemaless import SchemalessDocument, SchemalessElement, XmlMapping, from_json, parse_xml
from pyxsd.validation import ValidationReport
from pyxsd.xdm.errors import XdmInputError
from pyxsd.xdm.nodes import NodeKind, XdmDocument
from pyxsd.xslt.processor import CompiledStylesheet, XsltProcessor, _Invocation
from pyxsd.xslt.results import ResultShapeError
from pyxsd.xslt.serialization import Serializer

SOURCE_XML = "<source><value>007</value></source>"
COPY_VALUE = (
    '<xsl:template match="/"><value><xsl:value-of select="/source/value"/></value></xsl:template>'
)
XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="value" type="xs:integer"/>
</xs:schema>"""
RNG = '<element xmlns="http://relaxng.org/ns/structure/1.0" name="value"><text/></element>'


def _compile(body: str) -> CompiledStylesheet:
    return XsltProcessor().compile(io.BytesIO(stylesheet(body, declare_xs=False)))


@pytest.fixture(params=["parsed", "caller-built", "json-projected"])
def source_document(request: pytest.FixtureRequest) -> SchemalessDocument:
    if request.param == "parsed":
        return parse_xml(io.StringIO(SOURCE_XML))
    if request.param == "caller-built":
        root = SchemalessElement.from_etree(ET.fromstring(SOURCE_XML))
        return SchemalessDocument(root, None, ValidationReport())
    return from_json('{"value": "007"}').to_xml(XmlMapping("source"))


def _assert_lexical_value(document: SchemalessDocument) -> None:
    assert document.schema is None
    assert document.report_current
    assert document.is_valid
    assert not document.report.issues
    assert document.root.revision.types.mode == "lexical"
    assert document.root.scalar_value() == "007"
    tree = document.to_xdm()
    assert isinstance(tree, XdmDocument)
    assert tree.schema_pool is None
    root = tree.root_element
    assert root is not None
    assert root.name == "value"
    assert root.string_value == "007"
    assert root.type_name == f"{{{XSD_NS}}}untyped"
    assert root.annotation.governing_declaration is None
    assert root.typed_value[0].type_name == f"{{{XSD_NS}}}untypedAtomic"


@pytest.mark.parametrize("entry_point", ["result", "adapter"])
def test_fresh_schemaless_target(source_document, entry_point):
    sheet = _compile(COPY_VALUE)
    if entry_point == "result":
        result = sheet.transform(source_document, delivery="document")
        first = result.to_document(None)
        second = result.to_document(None)
    else:
        transform = sheet.as_transform(target_schema=None)
        first = source_document.transform(transform)
        second = source_document.transform(transform)

    assert isinstance(first, SchemalessDocument)
    assert isinstance(second, SchemalessDocument)
    _assert_lexical_value(first)
    _assert_lexical_value(second)
    assert first is not second
    assert first.root is not second.root
    assert first.report is not second.report
    assert first.report is not source_document.report
    assert first.to_xdm() is not second.to_xdm()

    first.root.set_text("008")

    assert not first.report_current
    with pytest.raises(XdmInputError, match="revalidate"):
        first.to_xdm()
    refreshed = first.revalidate()
    assert refreshed.report_current
    assert not refreshed.report.issues
    assert refreshed.report is not first.report
    assert refreshed.root.scalar_value() == "008"
    assert refreshed.to_xdm().string_value == "008"
    assert second.root.scalar_value() == "007"
    assert source_document.root.children[0].scalar_value() == "007"


def test_edited_schemaless_source_fails_before_invocation(source_document, monkeypatch):
    def unexpected_run(*args: Any, **kwargs: Any) -> None:
        pytest.fail("an edited source reached stylesheet invocation")

    monkeypatch.setattr(_Invocation, "run", unexpected_run)
    adapter = _compile(COPY_VALUE).as_transform(target_schema=None)
    source_document.root.children[0].set_text("008")

    with pytest.raises(XdmInputError, match="revalidate"):
        source_document.transform(adapter)


def test_schemaless_binding_preserves_names_in_the_editable_projection(monkeypatch):
    xml = (
        '<!--before--><?doc start?><e:root xmlns:e="urn:elements" xmlns:a="urn:attrs"'
        ' a:key="007">pre<!--inside--><?note here?><e:child/>post</e:root><!--after-->'
    )
    source = parse_xml(io.StringIO(xml))
    sheet = _compile('<xsl:template match="/"><xsl:sequence select="."/></xsl:template>')
    # A sole raw document is eligible without delivery normalization.
    result = sheet.transform(source, delivery="raw")
    original = result.principal_tree
    assert [node.kind for node in original.children] == [
        NodeKind.COMMENT,
        NodeKind.PROCESSING_INSTRUCTION,
        NodeKind.ELEMENT,
        NodeKind.COMMENT,
    ]
    assert [node.kind for node in original.root_element.children] == [
        NodeKind.TEXT,
        NodeKind.COMMENT,
        NodeKind.PROCESSING_INSTRUCTION,
        NodeKind.ELEMENT,
        NodeKind.TEXT,
    ]

    def unexpected_serialize(*args: Any, **kwargs: Any) -> None:
        pytest.fail("binding serialized the result instead of converting it structurally")

    with monkeypatch.context() as binding:
        binding.setattr(Serializer, "serialize", unexpected_serialize)
        binding.setattr(ET, "tostring", unexpected_serialize)
        document = result.to_document(None)

    assert isinstance(document, SchemalessDocument)
    assert document.root.attributes == {"{urn:attrs}key": "007"}
    namespaces = document.root.namespaces
    assert namespaces is not None
    assert namespaces["e"] == "urn:elements"
    assert namespaces["a"] == "urn:attrs"
    projected = document.to_xdm()
    assert projected is not original
    assert [node.kind for node in projected.children] == [NodeKind.ELEMENT]
    root = projected.root_element
    assert root is not None
    assert root.name == "{urn:elements}root"
    assert root.namespace_uri == "urn:elements"
    attribute = root.attribute("{urn:attrs}key")
    assert attribute is not None
    assert attribute.namespace_uri == "urn:attrs"
    assert attribute.string_value == "007"
    assert [(node.kind, node.string_value) for node in root.children] == [
        (NodeKind.TEXT, "pre"),
        (NodeKind.ELEMENT, ""),
        (NodeKind.TEXT, "post"),
    ]
    assert root.children[1].name == "{urn:elements}child"


@pytest.mark.parametrize("target", ["xsd", "relaxng"])
def test_schemaless_and_schema_bound_documents_interoperate(target):
    schema = (
        Schema.compile(io.StringIO(XSD))
        if target == "xsd"
        else RelaxNGSchema.compile(io.StringIO(RNG), syntax="xml")
    )
    source = parse_xml(io.StringIO(SOURCE_XML))
    bound = source.transform(_compile(COPY_VALUE).as_transform(target_schema=schema))
    assert bound.schema is schema
    assert bound.is_valid
    assert bound.to_xdm().root_element.string_value == "007"

    copy = _compile('<xsl:template match="/"><xsl:sequence select="."/></xsl:template>')
    lexical = bound.transform(copy.as_transform(target_schema=None))
    assert isinstance(lexical, SchemalessDocument)
    _assert_lexical_value(lexical)


def test_strict_ancillary_output_and_secondary_selection(tmp_path: Path):
    output = tmp_path / "secondary.xml"
    uri = output.as_uri()
    sheet = _compile(f"""<xsl:template match="/">
      <xsl:message>started</xsl:message>
      <xsl:result-document href="{uri}"><secondary>007</secondary></xsl:result-document>
      <principal/>
    </xsl:template>""")
    source = parse_xml(io.StringIO(SOURCE_XML))
    with pytest.raises(AncillaryResultError, match="secondary"):
        source.transform(sheet.as_transform(target_schema=None))
    assert not output.exists()

    received = []
    principal = source.transform(sheet.as_transform(target_schema=None, on_result=received.append))
    assert isinstance(principal, SchemalessDocument)
    assert principal.to_xdm().root_element.name == "principal"
    [result] = received
    assert list(result.secondary) == [uri]
    assert [message.text for message in result.messages] == ["started"]
    secondary = result.to_document(None, uri=uri)
    assert isinstance(secondary, SchemalessDocument)
    assert secondary.to_string() == "<secondary>007</secondary>"
    assert secondary.report_current
    assert secondary.report is not principal.report
    assert not output.exists()


def test_schemaless_target_rejects_a_rootless_result():
    sheet = _compile('<xsl:template match="/"/>')
    result = sheet.transform(parse_xml(io.StringIO(SOURCE_XML)), delivery="document")

    with pytest.raises(ResultShapeError, match="no document element"):
        result.to_document(None)
