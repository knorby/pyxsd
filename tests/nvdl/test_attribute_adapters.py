"""NVDL attribute-section candidate adapters (Task 7)."""

from __future__ import annotations

import io
from hashlib import sha256
from typing import Any, cast
from xml.etree import ElementTree as ET

import pytest

from pyxsd.namespaces import NamespaceBindings
from pyxsd.nvdl import NvdlLimits
from pyxsd.nvdl.adapters import (
    PredefinedSchemaAdapter,
    RelaxNgCandidateAdapter,
    SchematronCandidateAdapter,
    XsdCandidateAdapter,
)
from pyxsd.nvdl.candidates import CandidateBuilder, CandidateKind, NvdlCandidate
from pyxsd.nvdl.constants import INSTANCE_NS, PREDEFINED_ALLOW_NAME, PREDEFINED_REJECT_NAME
from pyxsd.nvdl.errors import NvdlSchemaError
from pyxsd.nvdl.interpretations import InterpretationBuilder
from pyxsd.nvdl.model import SchemaReference
from pyxsd.nvdl.parser import parse_script
from pyxsd.nvdl.schemas import (
    CandidateContext,
    CompiledCandidateSchema,
    NvdlSchemaLoader,
    SchemaContext,
    SchemaInput,
    SchemaResourceIdentity,
)
from pyxsd.nvdl.sections import SectionBuilder
from pyxsd.nvdl.simplify import simplify_script
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef, Validity
from pyxsd.pipeline.errors import CapabilityUnavailable
from pyxsd.relaxng import RelaxNGDocument, RelaxNGSchema
from pyxsd.relaxng.names import AnyName
from pyxsd.relaxng.patterns import Element as RelaxNGElementPattern
from pyxsd.schematron import SchematronReport
from pyxsd.xdm.nodes import XdmDocument, XdmNode

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
RNG_NS = "http://relaxng.org/ns/structure/1.0"
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"
XSD_NS = "http://www.w3.org/2001/XMLSchema"

ATTRIBUTE_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><attach/></anyNamespace>'
    '<anyNamespace match="attributes"><validate schema="a.rng" useMode="m"/></anyNamespace>'
    "</mode></rules>"
)

RNG_ATTRIBUTE_XML = (
    f'<grammar xmlns="{RNG_NS}"><start>'
    '<attribute name="code"><data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" type="int"/>'
    "</attribute></start></grammar>"
)
RNC_ATTRIBUTE = "start = attribute code { xsd:int }\n"


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def attribute_candidate(
    xml: str, script: str = ATTRIBUTE_SCRIPT
) -> tuple[NvdlCandidate, PipelineDocument]:
    limits = NvdlLimits()
    simple = simplify_script(parse_script(io.BytesIO(script.encode())))
    document = pipeline_document(xml)
    sections = SectionBuilder(simple, limits).build(document)
    interpreted = InterpretationBuilder(simple, limits).build(sections)
    candidates = CandidateBuilder(limits).build(sections, interpreted).candidates
    matches = [c for c in candidates if c.kind is CandidateKind.ATTRIBUTE]
    assert len(matches) == 1
    return matches[0], document


def load_text(
    text: str,
    media: str,
    *,
    attribute_mode: bool = False,
    loader: NvdlSchemaLoader | None = None,
) -> CompiledCandidateSchema:
    effective = loader if loader is not None else NvdlSchemaLoader()
    return effective.load(
        SchemaReference(
            text=text,
            schema_type=media,
            namespace_context=NamespaceBindings.from_mapping({}),
        ),
        attribute_mode=attribute_mode,
    )


def load_uri(
    uri: str,
    media: str | None,
    *,
    attribute_mode: bool = False,
    loader: NvdlSchemaLoader | None = None,
) -> CompiledCandidateSchema:
    effective = loader if loader is not None else NvdlSchemaLoader()
    return effective.load(
        SchemaReference(uri=uri, schema_type=media), attribute_mode=attribute_mode
    )


def test_dtd_attribute_mode_is_an_operational_capability_error():
    with pytest.raises(CapabilityUnavailable) as failure:
        load_text("<!ELEMENT virtualElement ANY>", "application/xml-dtd", attribute_mode=True)
    assert failure.value.code == "dtd-attribute-candidate-unsupported"
    assert failure.value.remediation is not None


def context_for(entry: CompiledCandidateSchema, document: PipelineDocument) -> CandidateContext:
    return CandidateContext(compiled=entry, attribute_mode=True, original_document=document)


def walk_nodes(tree: XdmDocument | XdmNode) -> list[XdmNode]:
    result: list[XdmNode] = []

    def visit(node: XdmNode) -> None:
        result.append(node)
        result.extend(node.namespace_nodes)
        result.extend(node.attributes)
        for child in node.children:
            visit(child)

    visit(tree)
    return result


def snapshot(tree: XdmDocument | XdmNode) -> tuple:
    return tuple((n.node_id, n.kind, n.annotations) for n in walk_nodes(tree))


def assert_attribute_start_wrapped(entry: CompiledCandidateSchema) -> None:
    assert isinstance(entry.native, RelaxNGSchema)
    start = entry.native.grammar.start
    assert isinstance(start, RelaxNGElementPattern)
    assert isinstance(start.name_class, AnyName)


def assert_attribute_provenance(candidate, outcome, document) -> None:
    view = outcome.validated_view
    assert view is not None
    captured_ids = {n.node_id for n in walk_nodes(view.xdm)}
    original_ids = {n.node_id for n in walk_nodes(document.tree)}
    assert len(view.sections) == len(candidate.origin_map)
    for section in view.sections:
        assert section.candidate_node_id in captured_ids
        assert section.source == document.provenance.source
        assert all(s in original_ids for s in section.source_node_ids)
        origin = (section.section_id, section.action_id)
        assert origin == candidate.origin_for(candidate.root.node_id)
        if section.candidate_node_id == view.xdm.root_element.node_id:
            assert section.source_node_ids == ()
        else:
            # Copied attribute sections carry exactly the original attribute.
            assert len(section.source_node_ids) == 1
    assert candidate.source_for(candidate.root.node_id) == ()


def identity(location: str = "memory:test") -> SchemaResourceIdentity:
    return SchemaResourceIdentity(location, sha256(b"test").hexdigest(), "relaxng")


# -- RELAX NG XML ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml,validity",
    [
        ('<root code="7"/>', Validity.VALID),
        ('<root code="bad"/>', Validity.INVALID),
        ('<root code="7" extra="x"/>', Validity.INVALID),
    ],
)
def test_relaxng_xml_attribute_rewrite_accepts_exactly_the_declared_attributes(xml, validity):
    candidate, document = attribute_candidate(xml)
    assert candidate.root.name == f"{{{INSTANCE_NS}}}virtualElement"
    entry = load_text(RNG_ATTRIBUTE_XML, "application/xml", attribute_mode=True)
    assert entry.attribute_mode is True
    assert_attribute_start_wrapped(entry)
    assert entry.schema.content is not None
    assert b'name="code"' in entry.schema.content
    assert b"anyName" not in entry.schema.content
    before_candidate = snapshot(candidate.document)
    before_document = snapshot(document.tree)
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert outcome.native_document is not None
    assert outcome.native_report is cast(RelaxNGDocument, outcome.native_document).report
    assert_attribute_provenance(candidate, outcome, document)
    assert snapshot(candidate.document) == before_candidate
    assert snapshot(document.tree) == before_document


def test_relaxng_xml_attribute_rewrite_keeps_the_input_schema_unchanged():
    schema = SchemaInput(
        identity=identity(),
        language="relaxng",
        content=RNG_ATTRIBUTE_XML.encode(),
    )
    rewritten = RelaxNgCandidateAdapter().rewrite_attributes(schema)
    assert rewritten is schema
    assert schema.content == RNG_ATTRIBUTE_XML.encode()
    entry = RelaxNgCandidateAdapter().compile(schema, SchemaContext(attribute_mode=True))
    assert entry.schema is schema
    assert schema.content == RNG_ATTRIBUTE_XML.encode()
    assert_attribute_start_wrapped(entry)


def test_relaxng_xml_attribute_rewrite_pattern_root(tmp_path):
    candidate, document = attribute_candidate('<root code="7"/>')
    schema_text = (
        f'<attribute xmlns="{RNG_NS}" name="code">'
        '<data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" type="int"/>'
        "</attribute>"
    )
    entry = load_text(schema_text, "application/xml", attribute_mode=True)
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert_attribute_provenance(candidate, outcome, document)


def test_relaxng_xml_attribute_rewrite_preserves_includes(tmp_path):
    (tmp_path / "types.rng").write_text(
        f'<grammar xmlns="{RNG_NS}"><define name="code-attr">'
        '<attribute name="code"><data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" type="int"/>'
        "</attribute></define></grammar>",
        encoding="utf-8",
    )
    (tmp_path / "root.rng").write_text(
        f'<grammar xmlns="{RNG_NS}"><include href="types.rng"/>'
        '<start><ref name="code-attr"/></start></grammar>',
        encoding="utf-8",
    )
    candidate, document = attribute_candidate('<root code="7"/>')
    entry = load_uri(str(tmp_path / "root.rng"), "application/xml", attribute_mode=True)
    assert "types.rng" in (entry.schema.content or b"").decode()
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    bad_candidate, bad_document = attribute_candidate('<root code="bad"/>')
    bad_outcome = RelaxNgCandidateAdapter().validate(
        bad_candidate, context_for(entry, bad_document)
    )
    assert bad_outcome.validity is Validity.INVALID


def test_relaxng_xml_attribute_rewrite_preserves_prefixed_attribute_names():
    xml = '<root xmlns:p="urn:ex" p:code="7"/>'
    candidate, document = attribute_candidate(xml)
    [attribute] = candidate.root.attributes
    assert attribute.name == "{urn:ex}code"
    schema = (
        f'<grammar xmlns="{RNG_NS}" xmlns:p="urn:ex"><start>'
        '<attribute name="p:code"><data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" type="int"/>'
        "</attribute></start></grammar>"
    )
    entry = load_text(schema, "application/xml", attribute_mode=True)
    text = (entry.schema.content or b"").decode()
    assert 'name="p:code"' in text
    assert "urn:ex" in text
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert_attribute_provenance(candidate, outcome, document)


def test_relaxng_xml_rewrite_without_a_start_returns_the_schema_unchanged():
    schema = SchemaInput(
        identity=identity(),
        language="relaxng",
        content=(
            f'<grammar xmlns="{RNG_NS}"><define name="x"><empty/></define></grammar>'
        ).encode(),
    )
    assert RelaxNgCandidateAdapter().rewrite_attributes(schema) is schema


def test_relaxng_xml_rewrite_from_a_contextless_element():
    element = ET.fromstring(RNG_ATTRIBUTE_XML)
    schema = SchemaInput(
        identity=identity(),
        language="relaxng",
        element=element,
        namespace_context=NamespaceBindings.from_mapping({}),
    )
    rewritten = RelaxNgCandidateAdapter().rewrite_attributes(schema)
    assert rewritten is schema
    assert schema.element is element
    entry = RelaxNgCandidateAdapter().compile(schema, SchemaContext(attribute_mode=True))
    assert entry.schema.element is element
    assert ET.tostring(element, encoding="unicode") == ET.tostring(
        ET.fromstring(RNG_ATTRIBUTE_XML), encoding="unicode"
    )
    assert_attribute_start_wrapped(entry)


def test_relaxng_xml_rewrite_from_an_element_without_bindings():
    schema = SchemaInput(
        identity=identity(),
        language="relaxng",
        element=ET.fromstring(RNG_ATTRIBUTE_XML),
        namespace_context=None,
    )
    rewritten = RelaxNgCandidateAdapter().rewrite_attributes(schema)
    assert rewritten is schema
    entry = RelaxNgCandidateAdapter().compile(schema, SchemaContext(attribute_mode=True))
    assert_attribute_start_wrapped(entry)


def test_relaxng_xml_attribute_compile_without_a_document_element_is_operational():
    schema = SchemaInput(
        identity=identity(), language="relaxng", element=cast(ET.Element, ET.Comment("payload"))
    )
    assert RelaxNgCandidateAdapter().rewrite_attributes(schema) is schema
    with pytest.raises(NvdlSchemaError):
        RelaxNgCandidateAdapter().compile(schema, SchemaContext(attribute_mode=True))


def test_relaxng_xml_attribute_compile_malformed_schema_is_operational():
    schema = SchemaInput(identity=identity(), language="relaxng", content=b"<grammar")
    assert RelaxNgCandidateAdapter().rewrite_attributes(schema) is schema
    with pytest.raises(NvdlSchemaError):
        RelaxNgCandidateAdapter().compile(schema, SchemaContext(attribute_mode=True))


NS0_ATTRIBUTE_SCHEMA = (
    f'<grammar xmlns="{RNG_NS}" xmlns:ns0="urn:ex"><start>'
    '<attribute name="ns0:code"><text/></attribute></start></grammar>'
)


def test_relaxng_xml_content_only_schema_keeps_authored_ns0_prefix():
    candidate, document = attribute_candidate('<root xmlns:p="urn:ex" p:code="7"/>')
    schema = SchemaInput(
        identity=identity(),
        language="relaxng",
        content=NS0_ATTRIBUTE_SCHEMA.encode(),
    )
    entry = RelaxNgCandidateAdapter().compile(schema, SchemaContext(attribute_mode=True))
    assert entry.schema is schema
    assert schema.content == NS0_ATTRIBUTE_SCHEMA.encode()
    assert isinstance(entry.native, RelaxNGSchema)
    start = entry.native.grammar.start
    assert isinstance(start, RelaxNGElementPattern)
    assert isinstance(start.name_class, AnyName)
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID


def test_relaxng_xml_attribute_start_supplied_only_by_include(tmp_path):
    (tmp_path / "types.rng").write_text(
        f'<grammar xmlns="{RNG_NS}"><start><attribute name="code">'
        '<data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" type="int"/>'
        "</attribute></start></grammar>",
        encoding="utf-8",
    )
    root = tmp_path / "root.rng"
    root.write_text(
        f'<grammar xmlns="{RNG_NS}"><include href="types.rng"/></grammar>',
        encoding="utf-8",
    )
    candidate, document = attribute_candidate('<root code="7"/>')
    entry = load_uri(str(root), "application/xml", attribute_mode=True)
    assert entry.schema.content == root.read_bytes()
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    bad_candidate, bad_document = attribute_candidate('<root code="bad"/>')
    bad_outcome = RelaxNgCandidateAdapter().validate(
        bad_candidate, context_for(entry, bad_document)
    )
    assert bad_outcome.validity is Validity.INVALID


def test_relaxng_xml_inline_text_schema_keeps_authored_ns0_prefix():
    candidate, document = attribute_candidate('<root xmlns:p="urn:ex" p:code="7"/>')
    entry = load_text(NS0_ATTRIBUTE_SCHEMA, "application/xml", attribute_mode=True)
    assert entry.schema.namespace_context is not None
    assert entry.schema.namespace_context.as_dict()["ns0"] == "urn:ex"
    assert entry.schema.content is not None
    assert entry.schema.content.count(b"xmlns:ns0") == 1
    assert b'name="ns0:code"' in entry.schema.content
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID


# -- RELAX NG compact ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml,validity",
    [
        ('<root code="7"/>', Validity.VALID),
        ('<root code="bad"/>', Validity.INVALID),
        ('<root code="7" extra="x"/>', Validity.INVALID),
    ],
)
def test_relaxng_compact_attribute_rewrite_accepts_exactly_the_declared_attributes(xml, validity):
    candidate, document = attribute_candidate(xml)
    entry = load_text(RNC_ATTRIBUTE, "application/relax-ng-compact-syntax", attribute_mode=True)
    assert entry.attribute_mode is True
    assert_attribute_start_wrapped(entry)
    assert entry.schema.content == RNC_ATTRIBUTE.encode()
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert_attribute_provenance(candidate, outcome, document)


def test_relaxng_compact_attribute_rewrite_preserves_includes(tmp_path):
    (tmp_path / "types.rnc").write_text("codeattr = attribute code { xsd:int }\n", encoding="utf-8")
    (tmp_path / "root.rnc").write_text('include "types.rnc"\nstart = codeattr\n', encoding="utf-8")
    candidate, document = attribute_candidate('<root code="7"/>')
    entry = load_uri(
        str(tmp_path / "root.rnc"),
        "application/relax-ng-compact-syntax",
        attribute_mode=True,
    )
    text = (entry.schema.content or b"").decode()
    assert 'include "types.rnc"' in text
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID


def test_relaxng_compact_attribute_rewrite_preserves_namespace_declarations():
    candidate, document = attribute_candidate('<root xmlns:p="urn:ex" p:code="7"/>')
    entry = load_text(
        'namespace p = "urn:ex"\nstart = attribute p:code { xsd:int }\n',
        "application/relax-ng-compact-syntax",
        attribute_mode=True,
    )
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert_attribute_provenance(candidate, outcome, document)


def test_relaxng_compact_attribute_compile_without_a_start_is_operational():
    with pytest.raises(NvdlSchemaError):
        load_text(
            "foo = attribute code { xsd:int }\n",
            "application/relax-ng-compact-syntax",
            attribute_mode=True,
        )


def test_relaxng_compact_attribute_compile_with_invalid_utf8_is_operational():
    schema = SchemaInput(identity=identity(), language="relaxng-compact", content=b"start = \xff\n")
    assert RelaxNgCandidateAdapter().rewrite_attributes(schema) is schema
    with pytest.raises(NvdlSchemaError):
        RelaxNgCandidateAdapter().compile(schema, SchemaContext(attribute_mode=True))


def test_relaxng_compact_attribute_start_supplied_only_by_include(tmp_path):
    (tmp_path / "types.rnc").write_text("start = attribute code { xsd:int }\n", encoding="utf-8")
    root = tmp_path / "root.rnc"
    root.write_text('include "types.rnc"\n', encoding="utf-8")
    candidate, document = attribute_candidate('<root code="7"/>')
    entry = load_uri(
        str(root),
        "application/relax-ng-compact-syntax",
        attribute_mode=True,
    )
    assert entry.schema.content == root.read_bytes()
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    bad_candidate, bad_document = attribute_candidate('<root code="bad"/>')
    bad_outcome = RelaxNgCandidateAdapter().validate(
        bad_candidate, context_for(entry, bad_document)
    )
    assert bad_outcome.validity is Validity.INVALID


def test_relaxng_compact_attribute_rewrite_preserves_misleading_authored_text():
    authored = (
        "# start = attribute commented { text }\n"
        'datatypes t = "http://www.w3.org/2001/XMLSchema-datatypes"\n'
        'doc = """start = attribute stringed { text }\n'
        '"""\n'
        "\\quoted = attribute other { text }\n"
        "start = attribute code { t:int }\n"
    )
    candidate, document = attribute_candidate('<root code="7"/>')
    entry = load_text(
        authored,
        "application/relax-ng-compact-syntax",
        attribute_mode=True,
    )
    assert entry.schema.content == authored.encode()
    assert isinstance(entry.native, RelaxNGSchema)
    start = entry.native.grammar.start
    assert isinstance(start, RelaxNGElementPattern)
    assert isinstance(start.name_class, AnyName)
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID


def test_relaxng_rewrite_rejects_an_unsupported_language():
    schema = SchemaInput(identity=identity(), language="xsd", content=b"<x/>")
    from pyxsd.pipeline.errors import CapabilityUnavailable

    with pytest.raises(CapabilityUnavailable):
        RelaxNgCandidateAdapter().rewrite_attributes(schema)


# -- XSD attributes -------------------------------------------------------------------------


def _virtual_xsd() -> str:
    return (
        f'<xs:schema xmlns:xs="{XSD_NS}" xmlns:i="{INSTANCE_NS}" '
        f'targetNamespace="{INSTANCE_NS}" elementFormDefault="qualified">'
        '<xs:element name="virtualElement"><xs:complexType>'
        '<xs:attribute name="code" type="xs:int"/>'
        "</xs:complexType></xs:element></xs:schema>"
    )


@pytest.mark.parametrize(
    "xml,validity",
    [('<root code="7"/>', Validity.VALID), ('<root code="bad"/>', Validity.INVALID)],
)
def test_xsd_explicit_virtual_element_valid_and_invalid(xml, validity):
    candidate, document = attribute_candidate(xml)
    entry = load_text(_virtual_xsd(), "application/xml", attribute_mode=True)
    assert entry.attribute_mode is True
    # No synthetic rewrite: the compiled schema is the authored schema.
    assert entry.schema.content == _virtual_xsd().encode()
    before = snapshot(candidate.document)
    outcome = XsdCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert outcome.native_document is not None
    assert_attribute_provenance(candidate, outcome, document)
    assert snapshot(candidate.document) == before


GLOBAL_ATTRIBUTE_XSD = (
    f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:attrs">'
    '<xs:attribute name="int" type="xs:int"/>'
    '<xs:attribute name="flag" type="xs:boolean"/>'
    '<xs:attribute name="date" type="xs:date"/>'
    "</xs:schema>"
)


@pytest.mark.parametrize(
    "xml,validity",
    [
        (
            '<root xmlns:g="urn:attrs" g:int="7" g:flag="true" g:date="2024-01-02"/>',
            Validity.VALID,
        ),
        (
            '<root xmlns:g="urn:attrs" g:int="7" g:flag="maybe" g:date="2024-01-02"/>',
            Validity.INVALID,
        ),
    ],
)
def test_xsd_global_attribute_declarations_validate_without_virtual_element(xml, validity):
    candidate, document = attribute_candidate(xml)
    entry = load_text(GLOBAL_ATTRIBUTE_XSD, "application/xml", attribute_mode=True)
    assert entry.attribute_mode is True
    assert entry.schema.content == GLOBAL_ATTRIBUTE_XSD.encode()
    before_candidate = snapshot(candidate.document)
    before_document = snapshot(document.tree)
    adapter = XsdCandidateAdapter()
    outcome = adapter.validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert outcome.native_document is not None
    assert outcome.validated_view is not None
    assert_attribute_provenance(candidate, outcome, document)
    if validity is Validity.INVALID:
        assert outcome.report.issues
        assert all(issue.code == "xsd-invalid" for issue in outcome.report.issues)
    else:
        assert outcome.report.issues == ()
    assert snapshot(candidate.document) == before_candidate
    assert snapshot(document.tree) == before_document

    second = adapter.validate(candidate, context_for(entry, document))
    assert second.binding is not outcome.binding
    assert second.native_document is not outcome.native_document
    assert second.validated_view is not None
    assert outcome.validated_view is not None
    assert second.validated_view.xdm is not outcome.validated_view.xdm


GLOBAL_FIXED_ATTRIBUTE_XSD = (
    f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:attrs">'
    '<xs:attribute name="code" type="xs:int" fixed="7"/>'
    "</xs:schema>"
)


@pytest.mark.parametrize(
    "value,validity",
    [("7", Validity.VALID), ("07", Validity.VALID), ("8", Validity.INVALID)],
)
def test_xsd_global_fixed_attribute_compares_typed_values(value, validity):
    candidate, document = attribute_candidate(f'<root xmlns:g="urn:attrs" g:code="{value}"/>')
    entry = load_text(GLOBAL_FIXED_ATTRIBUTE_XSD, "application/xml", attribute_mode=True)
    outcome = XsdCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    if validity is Validity.INVALID:
        assert outcome.report.issues
        assert outcome.report.issues[0].code == "xsd-invalid"


def test_xsd_global_default_attribute_is_not_invented_absent():
    schema_text = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:attrs">'
        '<xs:attribute name="code" type="xs:int" default="7"/>'
        '<xs:attribute name="other" type="xs:int"/>'
        "</xs:schema>"
    )
    candidate, document = attribute_candidate('<root xmlns:g="urn:attrs" g:other="1"/>')
    entry = load_text(schema_text, "application/xml", attribute_mode=True)
    outcome = XsdCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert outcome.binding is not None
    assert cast(Any, outcome.binding)._attribs_ == {"{urn:attrs}other": 1}
    assert outcome.validated_view is not None
    xdm = cast(XdmDocument, outcome.validated_view.xdm)
    assert [attribute.name for attribute in xdm.root_element.attributes] == ["{urn:attrs}other"]


def test_xsd_attribute_section_validator_guards_its_inputs():
    from pyxsd.pipeline.native import _XsdAttributeSectionValidator
    from pyxsd.schema import Schema

    native = Schema.compile(io.StringIO(GLOBAL_ATTRIBUTE_XSD))
    with pytest.raises(TypeError, match="compiled Schema"):
        _XsdAttributeSectionValidator(object(), f"{{{INSTANCE_NS}}}virtualElement")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="element_name"):
        _XsdAttributeSectionValidator(native, "")


def test_xsd_global_attribute_schema_keeps_ordinary_root_validation():
    from pyxsd.schema import Schema

    native = Schema.compile(io.StringIO(GLOBAL_ATTRIBUTE_XSD))
    document = native.parse(
        io.StringIO(f'<virtualElement xmlns="{INSTANCE_NS}" xmlns:g="urn:attrs" g:int="7"/>')
    )
    assert not document.is_valid


def test_xsd_without_declaration_rejects_unknown_global_attribute():
    candidate, document = attribute_candidate('<root code="7"/>')
    schema_text = (
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root">'
        '<xs:complexType><xs:attribute name="code" type="xs:int"/></xs:complexType>'
        "</xs:element></xs:schema>"
    )
    schema = SchemaInput(
        identity=SchemaResourceIdentity(
            "memory:x.xsd", sha256(schema_text.encode()).hexdigest(), "xsd"
        ),
        language="xsd",
        content=schema_text.encode(),
    )
    assert XsdCandidateAdapter().rewrite_attributes(schema) is schema
    entry = load_text(schema_text, "application/xml", attribute_mode=True)
    assert entry.schema.content == schema_text.encode()
    outcome = XsdCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.INVALID
    assert outcome.native_document is not None
    assert outcome.report.issues


# -- Schematron attributes --------------------------------------------------------------------


def _virtual_schematron() -> str:
    return (
        f'<schema xmlns="{SCHEMATRON_NS}" queryBinding="xslt2">'
        f'<ns prefix="i" uri="{INSTANCE_NS}"/>'
        '<pattern><rule context="i:virtualElement">'
        "<assert test=\"@code = '7'\">code must be 7</assert>"
        "</rule></pattern></schema>"
    )


@pytest.mark.parametrize(
    "xml,validity",
    [('<root code="7"/>', Validity.VALID), ('<root code="8"/>', Validity.INVALID)],
)
def test_schematron_virtual_element_valid_invalid_and_svrl(xml, validity):
    candidate, document = attribute_candidate(xml)
    entry = load_text(_virtual_schematron(), "application/xml", attribute_mode=True)
    outcome = SchematronCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert outcome.validated_view is None
    assert outcome.binding is None
    assert outcome.native_report is not None
    svrl = cast(SchematronReport, outcome.native_report).to_svrl()
    if validity is Validity.INVALID:
        assert "failed-assert" in svrl
        assert "code must be 7" in svrl
    else:
        assert cast(SchematronReport, outcome.native_report).failed_assertions == ()


def test_schematron_rewrite_is_unchanged_for_attributes():
    schema = SchemaInput(
        identity=identity(),
        language="schematron",
        content=_virtual_schematron().encode(),
    )
    assert SchematronCandidateAdapter().rewrite_attributes(schema) is schema


# -- predefined attributes ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,validity",
    [(PREDEFINED_ALLOW_NAME, Validity.VALID), (PREDEFINED_REJECT_NAME, Validity.INVALID)],
)
def test_predefined_attribute_candidates(name, validity):
    candidate, document = attribute_candidate('<root code="7"/>')
    entry = NvdlSchemaLoader().load(
        SchemaReference(
            element=ET.Element(name),
            inline_name=name,
            namespace_context=NamespaceBindings.from_mapping({}),
        ),
        attribute_mode=True,
    )
    before = snapshot(candidate.document)
    outcome = PredefinedSchemaAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    if validity is Validity.INVALID:
        assert candidate.action_id in outcome.report.issues[0].message
    assert snapshot(candidate.document) == before


def test_attribute_candidates_have_independent_grammar_bindings():
    candidate, document = attribute_candidate('<root code="7"/>')
    entry = load_text(RNG_ATTRIBUTE_XML, "application/xml", attribute_mode=True)
    adapter = RelaxNgCandidateAdapter()
    first = adapter.validate(candidate, context_for(entry, document))
    second = adapter.validate(candidate, context_for(entry, document))
    assert first.binding is not second.binding
    assert first.validated_view is not None and second.validated_view is not None
    assert first.validated_view.xdm is not second.validated_view.xdm


def test_same_attribute_candidate_under_a_policy_loader(tmp_path, policy_factory):
    """A caller-policy load compiles the rewritten schema without root re-reads."""
    policy = policy_factory({str(tmp_path / "a.rnc"): RNC_ATTRIBUTE.encode()})
    loader = NvdlSchemaLoader(resource_policy=policy)
    entry = load_uri(
        str(tmp_path / "a.rnc"),
        "application/relax-ng-compact-syntax",
        attribute_mode=True,
        loader=loader,
    )
    candidate, document = attribute_candidate('<root code="7"/>')
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert [purpose for _source, _base, purpose in policy.reads] == ["schema"]
