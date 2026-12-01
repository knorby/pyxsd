"""Native RELAX NG document input and result binding for XSLT."""

from __future__ import annotations

import io
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from pyxsd import Schema
from pyxsd.exceptions import ValidationError
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.relaxng import RelaxNGDocument, RelaxNGSchema
from pyxsd.resource_policy import ResourceData, ResourcePolicyError, ResourcePurpose
from pyxsd.xdm.annotations import UNTYPED, UNTYPED_ATOMIC
from pyxsd.xdm.document import parse_typed_document
from pyxsd.xdm.errors import XdmInputError
from pyxsd.xdm.nodes import NodeKind, XdmDocument
from pyxsd.xdm.schema import SchemaPool
from pyxsd.xslt import XsltProcessor
from pyxsd.xslt.processor import CompiledStylesheet

SOURCE_GRAMMAR = """\
<element xmlns="http://relaxng.org/ns/structure/1.0" name="note" ns="urn:source">
  <element name="amount"><text/></element>
</element>"""

TARGET_GRAMMAR = """\
<element xmlns="http://relaxng.org/ns/structure/1.0" name="summary" ns="urn:summary"
         xmlns:m="urn:metadata" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes">
  <attribute name="m:code"><data type="integer"/></attribute>
  <element name="label"><data type="QName"/></element>
</element>"""

SOURCE_XML = '<note xmlns="urn:source"><amount>42</amount></note>'

STYLESHEET = """\
<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0"
                xmlns:n="urn:source" xmlns:s="urn:summary" xmlns:m="urn:metadata"
                xmlns:k="urn:outer" exclude-result-prefixes="n">
  <xsl:template match="/">
    <s:summary m:code="{n:note/n:amount}">
      <s:label xmlns:k="urn:kind">k:total</s:label>
    </s:summary>
  </xsl:template>
</xsl:stylesheet>"""


@pytest.fixture
def source_schema() -> RelaxNGSchema:
    return RelaxNGSchema.compile(io.StringIO(SOURCE_GRAMMAR))


@pytest.fixture
def target_schema() -> RelaxNGSchema:
    return RelaxNGSchema.compile(io.StringIO(TARGET_GRAMMAR))


@pytest.fixture
def sheet() -> CompiledStylesheet:
    return XsltProcessor().compile(io.StringIO(STYLESHEET))


@pytest.mark.parametrize("entry_point", ["to_document", "as_transform"])
def test_bind_relaxng_document_with_namespaces(
    source_schema: RelaxNGSchema,
    target_schema: RelaxNGSchema,
    sheet: CompiledStylesheet,
    entry_point: str,
) -> None:
    source = source_schema.parse(io.StringIO(SOURCE_XML), capture_xdm=True)
    assert source.is_valid

    if entry_point == "to_document":
        result = sheet.transform(source, delivery="document")
        converted = result.to_document(target_schema)
        assert converted.to_xdm() is not result.principal_tree
    else:
        converted = source.transform(sheet.as_transform(target_schema=target_schema))

    assert isinstance(converted, RelaxNGDocument)
    assert converted.is_valid
    assert converted.schema is target_schema
    assert converted.report is not source.report
    assert isinstance(converted.source, ET.Element)
    assert converted.root.namespaces is not None
    assert converted.root.namespaces["k"] == "urn:outer"
    bound_label = converted.root.children[0]
    assert bound_label.namespaces is not None
    assert bound_label.namespaces["k"] == "urn:kind"
    root = converted.to_xdm().root_element
    assert root is not None
    assert root.name == "{urn:summary}summary"
    assert root.in_scope_namespaces["k"] == "urn:outer"
    (attr,) = root.attributes
    assert attr.name == "{urn:metadata}code"
    assert attr.string_value == "42"
    (label,) = root.children
    assert label.name == "{urn:summary}label"
    assert label.string_value == "k:total"
    assert label.in_scope_namespaces["k"] == "urn:kind"
    assert root.type_name == label.type_name == UNTYPED
    assert attr.type_name == UNTYPED_ATOMIC
    for node in (root, label, attr):
        assert node.annotation.validity == "not-validated"
        assert node.annotation.governing_declaration is None


def test_invalid_relaxng_target_gets_a_fresh_report(
    source_schema: RelaxNGSchema, sheet: CompiledStylesheet
) -> None:
    source = source_schema.parse(io.StringIO(SOURCE_XML), capture_xdm=True)
    target = RelaxNGSchema.compile(io.StringIO(TARGET_GRAMMAR.replace("integer", "boolean")))
    result = sheet.transform(source, delivery="document")

    with pytest.raises(ValidationError) as direct:
        result.to_document(target)
    with pytest.raises(ValidationError) as adapted:
        source.transform(sheet.as_transform(target_schema=target))

    direct_report = direct.value.report
    adapted_report = adapted.value.report
    assert direct_report is not adapted_report
    for report in (direct_report, adapted_report):
        assert report is not source.report
        assert report is not target.report
        assert report.error_count == 1
        assert [issue.code for issue in report] == ["invalid-scalar"]


@pytest.mark.parametrize("capture_xdm", [False, True], ids=["uncaptured", "edited"])
def test_relaxng_source_requires_a_coherent_xdm_capture(
    source_schema: RelaxNGSchema,
    target_schema: RelaxNGSchema,
    sheet: CompiledStylesheet,
    capture_xdm: bool,
) -> None:
    source = source_schema.parse(io.StringIO(SOURCE_XML), capture_xdm=capture_xdm)
    if capture_xdm:
        source.root.children[0].set_text("43")
    adapter = sheet.as_transform(target_schema=target_schema)

    message = "changed since XDM capture" if capture_xdm else "capture_xdm=True"
    with pytest.raises(XdmInputError, match=message):
        source.transform(adapter)


def test_relaxng_schema_cannot_be_used_to_compile_schema_aware_xslt(
    target_schema: RelaxNGSchema,
) -> None:
    with pytest.raises(TypeError, match="compiled Schema or SchemaPool"):
        XsltProcessor(schema_aware=True).compile(io.StringIO(STYLESHEET), schema=target_schema)


def test_relaxng_result_capture_never_serializes_or_reparses(
    source_schema: RelaxNGSchema, target_schema: RelaxNGSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = source_schema.parse(io.StringIO(SOURCE_XML), capture_xdm=True)
    sheet = XsltProcessor(validation="preserve").compile(io.StringIO(STYLESHEET))
    result = sheet.transform(source, delivery="document")

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("RELAX NG result capture went through XML text")

    monkeypatch.setattr(ET, "tostring", refuse)
    monkeypatch.setattr(XdmDocument, "parse", refuse)

    direct = result.to_document(target_schema)
    adapted = source.transform(sheet.as_transform(target_schema=target_schema))
    assert direct.is_valid and adapted.is_valid
    assert direct.to_xdm().root_element.children[0].in_scope_namespaces["k"] == "urn:kind"
    assert adapted.to_xdm().root_element.children[0].in_scope_namespaces["k"] == "urn:kind"


def test_relaxng_policy_target_binds_a_result_tree_without_rereading(
    source_schema: RelaxNGSchema, sheet: CompiledStylesheet, tmp_path: Path
) -> None:
    class Policy:
        def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
            reads.append(purpose)
            return ResourceData(source, Path(source).read_bytes())

        def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
            parses.append(data.source_id)
            return parse_with_namespaces(io.BytesIO(data.content), context)

    reads: list[ResourcePurpose] = []
    parses: list[str] = []
    grammar = tmp_path / "target.rng"
    grammar.write_text(TARGET_GRAMMAR, encoding="utf-8")
    target = RelaxNGSchema.compile(grammar, resource_policy=Policy())
    path = tmp_path / "target.xml"
    path.write_text(
        '<s:summary xmlns:s="urn:summary" xmlns:m="urn:metadata" m:code="42">'
        '<s:label xmlns:k="urn:kind">k:total</s:label></s:summary>',
        encoding="utf-8",
    )
    assert target.parse(path, capture_xdm=True).is_valid
    source = source_schema.parse(io.StringIO(SOURCE_XML), capture_xdm=True)
    result = sheet.transform(source, delivery="document")

    direct = result.to_document(target)
    adapted = source.transform(sheet.as_transform(target_schema=target))

    assert direct.is_valid and adapted.is_valid
    assert direct.report is not target.report
    assert adapted.report is not target.report
    assert reads == ["schema", "instance"]
    assert parses == [str(grammar), str(path)]
    # An external pre-parsed Element still cannot bypass the policy parser.
    with pytest.raises(ResourcePolicyError, match="unverified Element"):
        target.parse(ET.fromstring("<summary/>"), capture_xdm=True)


def test_relaxng_policy_target_invalid_verdicts_are_fresh(
    source_schema: RelaxNGSchema, sheet: CompiledStylesheet, tmp_path: Path
) -> None:
    class Policy:
        def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
            return ResourceData(source, Path(source).read_bytes())

        def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
            return parse_with_namespaces(io.BytesIO(data.content), context)

    grammar = tmp_path / "target.rng"
    grammar.write_text(TARGET_GRAMMAR.replace("integer", "boolean"), encoding="utf-8")
    target = RelaxNGSchema.compile(grammar, resource_policy=Policy())
    source = source_schema.parse(io.StringIO(SOURCE_XML), capture_xdm=True)
    result = sheet.transform(source, delivery="document")

    with pytest.raises(ValidationError) as first:
        result.to_document(target)
    with pytest.raises(ValidationError) as second:
        result.to_document(target)

    for error in (first, second):
        assert error.value.report is not target.report
        assert error.value.report.error_count == 1
        assert [issue.code for issue in error.value.report] == ["invalid-scalar"]
    assert first.value.report is not second.value.report


@pytest.mark.parametrize("validation", ["strip", "lax"])
def test_trusted_element_capture_preserves_structure_without_lexical_source(
    monkeypatch: pytest.MonkeyPatch, validation: str
) -> None:
    schema = RelaxNGSchema.compile(io.StringIO(SOURCE_GRAMMAR))
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    tree = ET.fromstring(
        '<note xmlns="urn:source"><amount>4<!--four--><?next digit?>2</amount></note>',
        parser,
    )
    tree.tail = "outside the captured document"

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("trusted Element capture used XML text")

    monkeypatch.setattr(ET, "tostring", refuse)
    monkeypatch.setattr(XdmDocument, "parse", refuse)
    document = schema.parse(tree, typed=False, capture_xdm=True)

    assert document.is_valid
    xdm = document.to_xdm()
    assert xdm.root_element.name == "{urn:source}note"
    assert xdm.root_element.source_span() is None
    assert len(xdm.children) == 1
    assert xdm.source_index.content == b""
    fresh = parse_typed_document(document, validation=validation)
    assert fresh is not xdm
    assert fresh.root_element.document is fresh
    assert fresh.root_element.parent is fresh
    assert [
        (child.kind, child.string_value) for child in fresh.root_element.children[0].children
    ] == [
        (NodeKind.TEXT, "4"),
        (NodeKind.COMMENT, "four"),
        (NodeKind.PROCESSING_INSTRUCTION, "digit"),
        (NodeKind.TEXT, "2"),
    ]
    document.root.children[0].set_text("43")
    with pytest.raises(XdmInputError, match="changed since XDM capture"):
        document.to_xdm()


def test_relaxng_text_capture_keeps_original_bytes_and_source_spans(
    source_schema: RelaxNGSchema,
) -> None:
    xml = b'<n:note xmlns:n="urn:source"><n:amount>42</n:amount></n:note>'
    document = source_schema.parse(io.BytesIO(xml), capture_xdm=True)
    xdm = document.to_xdm()
    assert xdm.source_index.content == xml
    assert xdm.root_element.prefix == "n"
    assert xdm.root_element.source_span() is not None
    fresh = parse_typed_document(xdm, validation="lax")
    assert fresh is not xdm
    assert fresh.source_index.content == xml


def test_structural_capture_is_reassessed_without_previous_xsd_annotations() -> None:
    relaxng = RelaxNGSchema.compile(
        io.StringIO(
            '<element xmlns="http://relaxng.org/ns/structure/1.0" name="doc"><text/></element>'
        )
    )
    xsd = Schema.compile(
        io.StringIO(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            '<xs:element name="doc" type="xs:integer"/></xs:schema>'
        )
    )
    document = relaxng.parse(ET.fromstring("<doc>42</doc>"), capture_xdm=True)
    original = document.to_xdm()

    assessed = parse_typed_document(
        document, validation="strict", schema_pool=SchemaPool.from_schema(xsd)
    )
    fresh = parse_typed_document(assessed, validation="lax")

    assert original.root_element.type_name == UNTYPED
    assert assessed.root_element.type_name == "{http://www.w3.org/2001/XMLSchema}integer"
    assert fresh.root_element.type_name == UNTYPED
    assert fresh.root_element.annotation.governing_declaration is None


def test_trusted_element_capture_keeps_default_undeclaration_and_expanded_attributes() -> None:
    schema = RelaxNGSchema.compile(
        io.StringIO(
            '<element xmlns="http://relaxng.org/ns/structure/1.0" name="root" ns="urn:root">'
            "<zeroOrMore><attribute><anyName/><text/></attribute></zeroOrMore>"
            '<element name="local" ns=""><empty/></element></element>'
        )
    )
    tree = parse_with_namespaces(
        io.StringIO(
            '<root xmlns="urn:root" xmlns:ns0="urn:reserved" flag="yes"'
            ' xml:id="root-id" xml:base="sub/"><local xmlns=""/></root>'
        ),
        schema.namespace_context,
    )
    tree.set("{urn:root}code", "42")
    document = schema.parse(tree, capture_xdm=True)
    assert document.is_valid

    xdm = parse_typed_document(
        document, validation="lax", base_uri="https://example.org/instance.xml"
    )
    root = xdm.root_element
    assert root.prefix == ""
    assert root.base_uri == "https://example.org/sub/"
    assert root.in_scope_namespaces["ns0"] == "urn:reserved"
    code = root.attribute("{urn:root}code")
    assert code is not None and code.prefix
    assert root.in_scope_namespaces[code.prefix] == "urn:root"
    assert code.string_value == "42"
    flag = root.attribute("flag")
    assert flag is not None and flag.prefix == ""
    assert flag.string_value == "yes"
    xml_id = root.attribute("{http://www.w3.org/XML/1998/namespace}id")
    assert xml_id is not None and xml_id.annotation.id_kind == "ID"
    (local,) = root.children
    assert local.name == "local"
    assert "" not in local.in_scope_namespaces


def test_structural_copy_applies_document_uri_to_every_node(
    source_schema: RelaxNGSchema, target_schema: RelaxNGSchema, sheet: CompiledStylesheet
) -> None:
    source = source_schema.parse(io.StringIO(SOURCE_XML), capture_xdm=True)
    document = source.transform(sheet.as_transform(target_schema=target_schema))
    original = document.to_xdm()

    uri = "https://example.org/new.xml"
    fresh = parse_typed_document(document, validation="lax", document_uri=uri)
    root = fresh.root_element
    (attr,) = root.attributes
    (child,) = root.children

    assert fresh.document_uri == uri
    assert root.owner_document_uri == attr.owner_document_uri == child.owner_document_uri == uri
    assert child.children[0].owner_document_uri == uri
    assert child.namespace_nodes
    assert all(node.owner_document_uri == uri for node in child.namespace_nodes)
    assert root.document_uri is None
    assert original.document_uri is None
    assert original.root_element.owner_document_uri is None


def test_trusted_unqualified_element_capture_preserves_recorded_default_for_qname() -> None:
    schema = RelaxNGSchema.compile(
        io.StringIO(
            '<element xmlns="http://relaxng.org/ns/structure/1.0" name="label"'
            ' xmlns:k="urn:kind" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes">'
            '<value type="QName">k:total</value></element>'
        )
    )
    tree = ET.fromstring("<label>total</label>")
    schema.namespace_context.record(tree, {"": "urn:kind"})
    document = schema.parse(tree, capture_xdm=True)

    assert document.is_valid, list(document.report)
    assert document.root.namespaces == {"": "urn:kind"}
    root = document.to_xdm().root_element
    assert root.name == "label"
    assert root.in_scope_namespaces[""] == "urn:kind"


@pytest.mark.parametrize(
    "separator", [" ", "\t", "\r", "\n", ""], ids=["space", "tab", "cr", "lf", "empty"]
)
def test_trusted_element_capture_splits_processing_instruction_on_xml_whitespace(
    source_schema: RelaxNGSchema, separator: str
) -> None:
    tree = ET.Element("{urn:source}note")
    amount = ET.SubElement(tree, "{urn:source}amount")
    amount.text = "42"
    instruction = ET.ProcessingInstruction("next")
    data = "digit\tand space " if separator else ""
    instruction.text = f"next{separator}{data}"
    amount.append(instruction)

    document = source_schema.parse(tree, typed=False, capture_xdm=True)

    assert document.is_valid
    node = document.to_xdm().root_element.children[0].children[-1]
    assert node.kind is NodeKind.PROCESSING_INSTRUCTION
    assert node.name == "next"
    assert node.string_value == data
