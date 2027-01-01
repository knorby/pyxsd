"""Concrete NVDL candidate adapters: element candidates (Task 7)."""

from __future__ import annotations

import io
from dataclasses import replace
from hashlib import sha256
from typing import Any, cast
from xml.etree import ElementTree as ET

import pytest

from pyxsd.document import Document
from pyxsd.namespaces import NamespaceBindings, NamespaceContext, parse_with_namespaces
from pyxsd.nvdl import NvdlLimits
from pyxsd.nvdl.adapters import (
    NestedNvdlCandidateAdapter,
    PredefinedSchemaAdapter,
    RelaxNgCandidateAdapter,
    SchematronCandidateAdapter,
    XsdCandidateAdapter,
    default_candidate_adapter_registry,
)
from pyxsd.nvdl.candidates import CandidateBuilder, CandidateKind, NvdlCandidate, _structural_paths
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
from pyxsd.nvdl.xdm import CandidateXdmFactory
from pyxsd.pipeline import (
    AdapterExecutionError,
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    SchematronValidator,
    SectionProvenance,
    SourceRef,
    ValidationOutcome,
    ValidationReport,
    Validity,
)
from pyxsd.pipeline.errors import CapabilityUnavailable
from pyxsd.pipeline.native import XsdValidator as NativeXsdValidator
from pyxsd.relaxng import RelaxNGDocument
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.schema import Schema
from pyxsd.schematron import SchematronReport
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
RNG_NS = "http://relaxng.org/ns/structure/1.0"
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"

ELEMENT_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><validate schema="x.xsd" useMode="m"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

REJECT_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><reject message="authored refusal">'
    '<message xml:lang="fr">refus</message></reject></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

VALID_XSD = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root"><xs:complexType>'
    '<xs:sequence><xs:element name="item" type="xs:string"/>'
    '<xs:element name="item2" type="xs:string" minOccurs="0"/></xs:sequence>'
    "</xs:complexType></xs:element></xs:schema>"
)
VALID_RNG = (
    f'<grammar xmlns="{RNG_NS}"><start><element name="root">'
    '<element name="item"><text/></element>'
    '<optional><element name="item2"><text/></element></optional>'
    "</element></start></grammar>"
)
VALID_SCHEMATRON = (
    f'<schema xmlns="{SCHEMATRON_NS}"><pattern><rule context="/root">'
    "<assert test=\"item = 'x'\">item must be x</assert>"
    "</rule></pattern></schema>"
)


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def build_candidates(
    xml: str, script: str = ELEMENT_SCRIPT
) -> tuple[tuple[NvdlCandidate, ...], PipelineDocument]:
    limits = NvdlLimits()
    simple = simplify_script(parse_script(io.BytesIO(script.encode())))
    document = pipeline_document(xml)
    sections = SectionBuilder(simple, limits).build(document)
    interpreted = InterpretationBuilder(simple, limits).build(sections)
    candidates = CandidateBuilder(limits).build(sections, interpreted)
    return candidates.candidates, document


def element_candidate(candidates: tuple[NvdlCandidate, ...], local: str = "root") -> NvdlCandidate:
    matches = [
        c for c in candidates if c.kind is CandidateKind.ELEMENT and c.root.local_name == local
    ]
    assert len(matches) == 1
    return matches[0]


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
    return tuple((node.node_id, node.kind, node.annotations) for node in walk_nodes(tree))


def load_text(
    text: str,
    media: str,
    *,
    attribute_mode: bool = False,
    loader: NvdlSchemaLoader | None = None,
    base_uri: str | None = None,
) -> CompiledCandidateSchema:
    effective = loader if loader is not None else NvdlSchemaLoader()
    return effective.load(
        SchemaReference(
            text=text,
            schema_type=media,
            base_uri=base_uri,
            namespace_context=NamespaceBindings.from_mapping({}),
        ),
        attribute_mode=attribute_mode,
    )


def load_element(
    element: ET.Element, *, loader: NvdlSchemaLoader | None = None
) -> CompiledCandidateSchema:
    effective = loader if loader is not None else NvdlSchemaLoader()
    return effective.load(
        SchemaReference(
            element=element,
            inline_name=element.tag,
            namespace_context=NamespaceBindings.from_mapping({"xs": XSD_NS}),
        )
    )


def context_for(
    entry: CompiledCandidateSchema,
    document: PipelineDocument | None,
    *,
    attribute_mode: bool = False,
) -> CandidateContext:
    return CandidateContext(
        compiled=entry, attribute_mode=attribute_mode, original_document=document
    )


def identity(location: str = "memory:test") -> SchemaResourceIdentity:
    return SchemaResourceIdentity(location, sha256(b"test").hexdigest(), "xsd")


def assert_provenance(
    candidate: NvdlCandidate, outcome: ValidationOutcome, document: PipelineDocument
) -> None:
    view = outcome.validated_view
    assert view is not None
    captured_ids = {node.node_id for node in walk_nodes(view.xdm)}
    original_ids = {node.node_id for node in walk_nodes(document.tree)}
    assert len(view.sections) == len(candidate.origin_map)
    for section in view.sections:
        assert section.candidate_node_id in captured_ids
        assert all(source_id in original_ids for source_id in section.source_node_ids)
        assert section.source == document.provenance.source
        assert section.source_node_ids == candidate.source_for(
            _candidate_id_for_section(candidate, section)
        )
        assert (section.section_id, section.action_id) in set(candidate.origin_map.values())
    root_section = next(
        s
        for s in view.sections
        if s.candidate_node_id == cast(XdmDocument, view.xdm).root_element.node_id
    )
    assert (root_section.section_id, root_section.action_id) == candidate.origin_for(
        candidate.root.node_id
    )
    assert root_section.source_node_ids == candidate.source_for(candidate.root.node_id)


def _candidate_id_for_section(candidate: NvdlCandidate, section: SectionProvenance) -> int:
    # Sections carry captured IDs; recover the candidate ID by matching the
    # unique (origin, sources) pair only where the test helper needs it for
    # source-tuple equality. Real candidates in these tests have unique pairs
    # except repeated identical text, whose source tuples still differ by ID.
    for node_id, origin in candidate.origin_map.items():
        if origin == (section.section_id, section.action_id) and candidate.source_for(node_id) == (
            section.source_node_ids
        ):
            return node_id
    raise AssertionError("section has no candidate counterpart")


def assert_unchanged(
    candidate: NvdlCandidate,
    document: PipelineDocument,
    before_candidate: tuple,
    before_document: tuple,
) -> None:
    assert snapshot(candidate.document) == before_candidate
    assert snapshot(document.tree) == before_document


# -- default registry -------------------------------------------------------------------


def test_default_registry_registers_the_concrete_adapters():
    registry = default_candidate_adapter_registry()
    assert [a.adapter_id for a in registry.adapters] == [
        "pyxsd.nvdl.dtd",
        "pyxsd.nvdl.nested",
        "pyxsd.nvdl.predefined",
        "pyxsd.nvdl.relaxng",
        "pyxsd.nvdl.schematron",
        "pyxsd.nvdl.xsd",
    ]
    assert isinstance(registry.get("predefined"), PredefinedSchemaAdapter)
    assert isinstance(registry.get("xsd"), XsdCandidateAdapter)
    assert isinstance(registry.get("relaxng"), RelaxNgCandidateAdapter)
    assert isinstance(registry.get("relaxng-compact"), RelaxNgCandidateAdapter)
    assert isinstance(registry.get("schematron"), SchematronCandidateAdapter)
    assert isinstance(registry.get("nvdl"), NestedNvdlCandidateAdapter)
    assert registry.languages == frozenset(
        {"dtd", "nvdl", "predefined", "xsd", "relaxng", "relaxng-compact", "schematron"}
    )
    assert default_candidate_adapter_registry() is not registry


def test_loader_default_registry_serves_concrete_languages():
    loader = NvdlSchemaLoader()
    assert loader.registry.languages == default_candidate_adapter_registry().languages
    entry = loader.load(
        SchemaReference(
            text=VALID_XSD,
            schema_type="application/xml",
            namespace_context=NamespaceBindings.from_mapping({}),
        )
    )
    assert entry.adapter_id == "pyxsd.nvdl.xsd"
    assert isinstance(entry.native, Schema)


def test_candidate_context_original_document_defaults_to_none():
    entry = load_text(VALID_XSD, "application/xml")
    assert CandidateContext(compiled=entry).original_document is None


def test_candidate_context_rejects_a_non_pipeline_original_document():
    entry = load_text(VALID_XSD, "application/xml")
    with pytest.raises(TypeError, match="original_document"):
        CandidateContext(compiled=entry, original_document=object())  # type: ignore[arg-type]


# -- predefined -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,validity",
    [(PREDEFINED_ALLOW_NAME, Validity.VALID), (PREDEFINED_REJECT_NAME, Validity.INVALID)],
)
def test_predefined_allow_and_reject_element_candidates(name, validity):
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_element(ET.Element(name))
    assert entry.language == "predefined"
    before_candidate = snapshot(candidate.document)
    before_document = snapshot(document.tree)
    outcome = PredefinedSchemaAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert outcome.validated_view is None
    assert outcome.binding is None
    assert outcome.native_document is None
    if validity is Validity.VALID:
        assert outcome.report.issues == ()
    else:
        [issue] = outcome.report.issues
        assert issue.code == "nvdl-predefined-reject"
        assert candidate.action_id in issue.message
        assert candidate.candidate_id in issue.message
        assert issue.location.node_id == str(candidate.root.node_id)
    assert_unchanged(candidate, document, before_candidate, before_document)


def test_predefined_reject_retains_authored_messages_and_identities():
    candidates, document = build_candidates("<root><item>x</item></root>", script=REJECT_SCRIPT)
    candidate = element_candidate(candidates)
    assert [(message.text, message.language) for message in candidate.messages] == [
        ("authored refusal", None),
        ("refus", "fr"),
    ]
    entry = load_element(ET.Element(PREDEFINED_REJECT_NAME))
    outcome = PredefinedSchemaAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.INVALID
    messages = [issue.message for issue in outcome.report.issues]
    assert messages == ["authored refusal", "refus"]
    for issue, language in zip(outcome.report.issues, (None, "fr"), strict=True):
        evidence = cast(Any, issue.native)
        assert evidence[0] is not None
        assert evidence[0].text == issue.message
        assert evidence[0].language == language
        assert evidence[1] == candidate.action_id
        assert evidence[2] == candidate.candidate_id
        assert issue.code == "nvdl-predefined-reject"
        assert issue.location.node_id == str(candidate.root.node_id)


def test_predefined_reject_without_messages_keeps_a_deterministic_diagnostic():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements"><reject/></anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    candidates, document = build_candidates("<root><item>x</item></root>", script=script)
    candidate = element_candidate(candidates)
    assert candidate.messages == ()
    entry = load_element(ET.Element(PREDEFINED_REJECT_NAME))
    outcome = PredefinedSchemaAdapter().validate(candidate, context_for(entry, document))
    [issue] = outcome.report.issues
    assert candidate.action_id in issue.message
    assert candidate.candidate_id in issue.message
    assert issue.native == (None, candidate.action_id, candidate.candidate_id)


def test_predefined_allow_with_authored_messages_has_no_diagnostic():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements"><allow message="fine"/></anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    candidates, document = build_candidates("<root><item>x</item></root>", script=script)
    candidate = element_candidate(candidates)
    assert [(message.text, message.language) for message in candidate.messages] == [("fine", None)]
    entry = load_element(ET.Element(PREDEFINED_ALLOW_NAME))
    outcome = PredefinedSchemaAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert outcome.report.issues == ()


def test_predefined_allow_via_schema_content():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(
        '<allow xmlns="http://purl.oclc.org/dsdl/nvdl/ns/predefinedSchema/1.0"/>',
        "application/xml",
    )
    outcome = PredefinedSchemaAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert entry.native == "allow"


@pytest.mark.parametrize("use_element", [True, False])
def test_predefined_unknown_element_is_a_capability_failure(use_element):
    adapter = PredefinedSchemaAdapter()
    if use_element:
        schema = SchemaInput(
            identity=identity(),
            language="predefined",
            element=ET.Element("{http://purl.oclc.org/dsdl/nvdl/ns/predefinedSchema/1.0}bogus"),
        )
    else:
        schema = SchemaInput(
            identity=identity(),
            language="predefined",
            content=b'<bogus xmlns="http://purl.oclc.org/dsdl/nvdl/ns/predefinedSchema/1.0"/>',
        )
    with pytest.raises(CapabilityUnavailable) as caught:
        adapter.compile(schema, SchemaContext())
    assert caught.value.code == "nvdl-unknown-predefined-schema"
    assert caught.value.adapter_id == adapter.adapter_id


def test_predefined_malformed_content_is_operational():
    schema = SchemaInput(identity=identity(), language="predefined", content=b"<allow")
    with pytest.raises(NvdlSchemaError):
        PredefinedSchemaAdapter().compile(schema, SchemaContext())


def test_predefined_comment_payload_is_a_capability_failure():
    schema = SchemaInput(
        identity=identity(), language="predefined", element=cast(ET.Element, ET.Comment("payload"))
    )
    with pytest.raises(CapabilityUnavailable) as caught:
        PredefinedSchemaAdapter().compile(schema, SchemaContext())
    assert caught.value.capabilities == ()


def test_predefined_rewrite_is_unchanged():
    schema = SchemaInput(
        identity=identity(), language="predefined", element=ET.Element(PREDEFINED_ALLOW_NAME)
    )
    assert PredefinedSchemaAdapter().rewrite_attributes(schema) is schema


# -- XSD --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml,validity",
    [
        ("<root><item>x</item></root>", Validity.VALID),
        ("<root><item>x</item><extra/></root>", Validity.INVALID),
    ],
)
def test_xsd_element_candidate_valid_and_invalid(xml, validity):
    candidates, document = build_candidates(xml)
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")
    before_candidate = snapshot(candidate.document)
    before_document = snapshot(document.tree)
    outcome = XsdCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert outcome.native_document is not None
    native_document = cast(Document, outcome.native_document)
    assert outcome.native_report is native_document.report
    assert outcome.validated_view is not None
    if validity is Validity.INVALID:
        assert outcome.report.issues
        assert all(issue.code == "xsd-invalid" for issue in outcome.report.issues)
    else:
        assert outcome.binding is native_document.root
    assert_provenance(candidate, outcome, document)
    assert_unchanged(candidate, document, before_candidate, before_document)


def test_xsd_candidates_have_independent_bindings():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")
    adapter = XsdCandidateAdapter()
    first = adapter.validate(candidate, context_for(entry, document))
    second = adapter.validate(candidate, context_for(entry, document))
    assert first.binding is not None and second.binding is not None
    assert first.binding is not second.binding
    assert first.native_document is not second.native_document
    assert first.validated_view is not second.validated_view
    assert first.validated_view is not None and second.validated_view is not None
    assert first.validated_view.xdm is not second.validated_view.xdm


def test_xsd_inline_element_compiles_with_inherited_bindings():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    element = ET.fromstring(VALID_XSD)
    entry = load_element(element, loader=NvdlSchemaLoader())
    # The loader copied the element; compiling the retained element must not
    # mutate the loader's schema input element.
    schema_element = entry.schema.element
    assert schema_element is not None
    before = ET.tostring(schema_element, encoding="unicode")
    outcome = XsdCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert ET.tostring(schema_element, encoding="unicode") == before


def test_xsd_compile_with_parsed_context():
    live = NamespaceContext()
    root = parse_with_namespaces(io.BytesIO(VALID_XSD.encode()), live)
    schema = SchemaInput(
        identity=identity(),
        language="xsd",
        element=root,
        namespace_context=live.snapshot(root),
        parsed_context=live,
    )
    entry = XsdCandidateAdapter().compile(schema, SchemaContext())
    assert isinstance(entry.native, Schema)


def test_xsd_compile_without_any_namespace_bindings_still_compiles():
    schema = SchemaInput(
        identity=identity(),
        language="xsd",
        element=ET.fromstring(VALID_XSD),
        namespace_context=None,
        parsed_context=None,
    )
    entry = XsdCandidateAdapter().compile(schema, SchemaContext())
    assert isinstance(entry.native, Schema)


def test_xsd_rewrite_is_unchanged():
    schema = SchemaInput(identity=identity(), language="xsd", content=VALID_XSD.encode())
    assert XsdCandidateAdapter().rewrite_attributes(schema) is schema


# -- RELAX NG element candidates ----------------------------------------------------------


@pytest.mark.parametrize(
    "xml,validity",
    [
        ("<root><item>x</item></root>", Validity.VALID),
        ("<root><item>x</item><extra/></root>", Validity.INVALID),
    ],
)
def test_relaxng_element_candidate_valid_and_invalid(xml, validity):
    candidates, document = build_candidates(xml)
    candidate = element_candidate(candidates)
    entry = load_text(VALID_RNG, "application/xml")
    before_candidate = snapshot(candidate.document)
    before_document = snapshot(document.tree)
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert outcome.native_document is not None
    assert outcome.native_report is cast(RelaxNGDocument, outcome.native_document).report
    assert outcome.validated_view is not None
    if validity is Validity.INVALID:
        assert outcome.report.issues
    assert_provenance(candidate, outcome, document)
    assert_unchanged(candidate, document, before_candidate, before_document)


def test_relaxng_candidates_have_independent_bindings():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_RNG, "application/xml")
    adapter = RelaxNgCandidateAdapter()
    first = adapter.validate(candidate, context_for(entry, document))
    second = adapter.validate(candidate, context_for(entry, document))
    assert first.binding is not second.binding
    assert first.native_document is not second.native_document


def _manual_placeholder_candidate(document: PipelineDocument) -> NvdlCandidate:
    nodes = walk_nodes(document.tree)
    root_id = next(n.node_id for n in nodes if n.kind is NodeKind.ELEMENT and n.local_name == "doc")
    child_origin = ("e:/doc[1]/child[1]#0", "act-child")
    root_origin = ("e:/doc[1]#0", "act-root")
    factory = CandidateXdmFactory()
    factory.open_element("doc", source_ids=(root_id,), origin=root_origin)
    factory.open_element(
        f"{{{INSTANCE_NS}}}placeholder",
        namespaces={"i": INSTANCE_NS},
        source_ids=(),
        origin=child_origin,
    )
    factory.add_attribute("ns", "urn:child", source_ids=(), origin=child_origin)
    factory.add_attribute("localName", "child", source_ids=(), origin=child_origin)
    factory.close_element()
    factory.close_element()
    manual_document = factory.finalize()
    root = manual_document.root_element
    return NvdlCandidate(
        candidate_id="manual-placeholder",
        kind=CandidateKind.ELEMENT,
        section_id=root_origin[0],
        action_id=root_origin[1],
        assignment_id="assignment-1",
        interpretation_id="interpretation-1",
        document=manual_document,
        root=root,
        source_map=factory.source_map,
        origin_map=factory.origin_map,
        structural_paths=_structural_paths(manual_document, root),
        descendant_element_count=1,
        structural_digest="manual",
        schema_reference_identity="",
    )


def test_relaxng_placeholder_provenance_keeps_empty_sources():
    document = pipeline_document('<doc><child xmlns="urn:child"/></doc>')
    candidate = _manual_placeholder_candidate(document)
    schema = (
        f'<grammar xmlns="{RNG_NS}" xmlns:i="{INSTANCE_NS}"><start><element name="doc">'
        '<element name="i:placeholder"><attribute name="ns"><text/></attribute>'
        '<attribute name="localName"><text/></attribute></element>'
        "</element></start></grammar>"
    )
    entry = load_text(schema, "application/xml")
    outcome = RelaxNgCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert_provenance(candidate, outcome, document)
    placeholder_id = next(
        n.node_id
        for n in walk_nodes(candidate.document)
        if n.kind is NodeKind.ELEMENT and n.local_name == "placeholder"
    )
    assert outcome.validated_view is not None
    section = next(
        s
        for s in outcome.validated_view.sections
        if (s.section_id, s.action_id) == candidate.origin_for(placeholder_id)
        and s.source_node_ids == ()
    )
    assert section is not None
    attribute_sections = [
        s
        for s in outcome.validated_view.sections
        if candidate.origin_map.get(_candidate_id_for_section(candidate, s))
        == candidate.origin_for(placeholder_id)
    ]
    assert attribute_sections  # placeholder element plus its two attributes


# -- Schematron ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml,validity",
    [
        ("<root><item>x</item></root>", Validity.VALID),
        ("<root><item>y</item></root>", Validity.INVALID),
    ],
)
def test_schematron_element_candidate_valid_and_invalid(xml, validity):
    candidates, document = build_candidates(xml)
    candidate = element_candidate(candidates)
    entry = load_text(VALID_SCHEMATRON, "application/xml")
    before_candidate = snapshot(candidate.document)
    before_document = snapshot(document.tree)
    outcome = SchematronCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is validity
    assert outcome.validated_view is None
    assert outcome.binding is None
    assert outcome.native_document is None
    assert outcome.native_report is not None
    svrl = cast(SchematronReport, outcome.native_report).to_svrl()
    assert "item must be x" in svrl or validity is Validity.VALID
    if validity is Validity.INVALID:
        assert "failed-assert" in svrl
        assert outcome.report.issues[0].code == "schematron-invalid"
    assert_unchanged(candidate, document, before_candidate, before_document)


def test_schematron_validation_uses_the_context_policy(monkeypatch):
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_SCHEMATRON, "application/xml")
    seen = []
    original = SchematronValidator.validate

    def spy(self, input, context):
        seen.append(context.resource_policy)
        return original(self, input, context)

    monkeypatch.setattr(SchematronValidator, "validate", spy)
    policy = _DenyingPolicy()
    outcome = SchematronCandidateAdapter().validate(
        candidate,
        CandidateContext(compiled=entry, resource_policy=policy, original_document=document),
    )
    assert outcome.validity is Validity.VALID
    assert seen == [policy]


def test_schematron_validation_falls_back_to_the_compiled_policy(
    monkeypatch, tmp_path, policy_factory
):
    schema_path = tmp_path / "rules.sch"
    resources = {
        str(schema_path): VALID_SCHEMATRON.encode(),
        str(schema_path.resolve()): VALID_SCHEMATRON.encode(),
    }
    policy = policy_factory(resources)
    loader = NvdlSchemaLoader(resource_policy=policy)
    entry = loader.load(SchemaReference(uri=str(schema_path), schema_type="application/xml"))
    assert entry.resource_policy is policy
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    seen = []
    original = SchematronValidator.validate

    def spy(self, input, context):
        seen.append(context.resource_policy)
        return original(self, input, context)

    monkeypatch.setattr(SchematronValidator, "validate", spy)
    outcome = SchematronCandidateAdapter().validate(candidate, context_for(entry, document))
    assert outcome.validity is Validity.VALID
    assert seen == [policy]


def test_schematron_rewrite_is_unchanged():
    schema = SchemaInput(
        identity=identity(), language="schematron", content=VALID_SCHEMATRON.encode()
    )
    assert SchematronCandidateAdapter().rewrite_attributes(schema) is schema


# -- operational failures -------------------------------------------------------------------


def _all_entries() -> list[tuple[object, CompiledCandidateSchema]]:
    loader = NvdlSchemaLoader()
    return [
        (
            PredefinedSchemaAdapter(),
            loader.load(
                SchemaReference(
                    element=ET.Element(PREDEFINED_ALLOW_NAME),
                    inline_name=PREDEFINED_ALLOW_NAME,
                    namespace_context=NamespaceBindings.from_mapping({}),
                )
            ),
        ),
        (XsdCandidateAdapter(), load_text(VALID_XSD, "application/xml", loader=loader)),
        (RelaxNgCandidateAdapter(), load_text(VALID_RNG, "application/xml", loader=loader)),
        (
            SchematronCandidateAdapter(),
            load_text(VALID_SCHEMATRON, "application/xml", loader=loader),
        ),
    ]


@pytest.mark.parametrize("index", range(4))
def test_missing_original_document_is_operational_for_every_adapter(index):
    candidates, _document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    adapter, entry = _all_entries()[index]
    with pytest.raises(AdapterExecutionError) as caught:
        adapter.validate(candidate, CandidateContext(compiled=entry))
    assert caught.value.reason == "provenance"
    assert caught.value.adapter_id == adapter.adapter_id


def test_unknown_original_source_id_is_operational():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")
    broken = replace(
        candidate,
        source_map={**candidate.source_map, candidate.root.node_id: (999_999,)},
    )
    with pytest.raises(AdapterExecutionError) as caught:
        XsdCandidateAdapter().validate(broken, context_for(entry, document))
    assert caught.value.reason == "provenance"


def test_missing_origin_is_operational():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")
    broken = replace(
        candidate,
        origin_map={k: v for k, v in candidate.origin_map.items() if k != candidate.root.node_id},
    )
    with pytest.raises(AdapterExecutionError) as caught:
        XsdCandidateAdapter().validate(broken, context_for(entry, document))
    assert caught.value.reason == "provenance"


def test_extra_origin_is_operational():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")
    broken = replace(candidate, origin_map={**candidate.origin_map, 999_999: ("x", "y")})
    with pytest.raises(AdapterExecutionError) as caught:
        XsdCandidateAdapter().validate(broken, context_for(entry, document))
    assert caught.value.reason == "provenance"


def test_missing_structural_path_is_operational():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")
    broken = replace(
        candidate,
        structural_paths={
            k: v for k, v in candidate.structural_paths.items() if k != candidate.root.node_id
        },
    )
    with pytest.raises(AdapterExecutionError) as caught:
        XsdCandidateAdapter().validate(broken, context_for(entry, document))
    assert caught.value.reason == "provenance"


def test_missing_translation_is_operational():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")
    item_id = next(
        n.node_id
        for n in walk_nodes(candidate.document)
        if n.kind is NodeKind.ELEMENT and n.local_name == "item"
    )
    broken = replace(
        candidate,
        structural_paths={
            **candidate.structural_paths,
            item_id: (("element", "missing", 0),),
        },
    )
    with pytest.raises(AdapterExecutionError) as caught:
        XsdCandidateAdapter().validate(broken, context_for(entry, document))
    assert caught.value.reason == "provenance"


def test_ambiguous_translation_is_operational():
    candidates, document = build_candidates("<root><item>x</item><item2>x</item2></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")
    text_ids = [n.node_id for n in walk_nodes(candidate.document) if n.kind is NodeKind.TEXT]
    assert len(text_ids) == 2
    broken = replace(
        candidate,
        structural_paths={
            **candidate.structural_paths,
            text_ids[1]: candidate.structural_paths[text_ids[0]],
        },
    )
    with pytest.raises(AdapterExecutionError) as caught:
        XsdCandidateAdapter().validate(broken, context_for(entry, document))
    assert caught.value.reason == "provenance"


@pytest.mark.parametrize(
    "adapter_type,language",
    [
        (PredefinedSchemaAdapter, "predefined"),
        (XsdCandidateAdapter, "xsd"),
        (RelaxNgCandidateAdapter, "relaxng"),
        (SchematronCandidateAdapter, "schematron"),
    ],
)
def test_wrong_native_entry_is_operational(adapter_type, language):
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    native = "bogus" if language == "predefined" else object()
    entry = CompiledCandidateSchema(
        identity=identity(),
        adapter_id=adapter_type.adapter_id,
        language=language,
        schema=SchemaInput(identity=identity(), language=language, content=b"<x/>"),
        native=native,
    )
    with pytest.raises(AdapterExecutionError) as caught:
        adapter_type().validate(candidate, context_for(entry, document))
    assert caught.value.reason == "view"


def test_predefined_wrong_language_entry_is_operational():
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = CompiledCandidateSchema(
        identity=identity(),
        adapter_id=PredefinedSchemaAdapter.adapter_id,
        language="xsd",
        schema=SchemaInput(identity=identity(), language="xsd", content=b"<x/>"),
        native="allow",
    )
    with pytest.raises(AdapterExecutionError) as caught:
        PredefinedSchemaAdapter().validate(candidate, context_for(entry, document))
    assert caught.value.reason == "view"


def test_grammar_outcome_without_a_view_is_operational(monkeypatch):
    candidates, document = build_candidates("<root><item>x</item></root>")
    candidate = element_candidate(candidates)
    entry = load_text(VALID_XSD, "application/xml")

    def no_view(self, input, context):
        return ValidationOutcome(Validity.VALID, ValidationReport())

    monkeypatch.setattr(NativeXsdValidator, "validate", no_view)
    with pytest.raises(AdapterExecutionError) as caught:
        XsdCandidateAdapter().validate(candidate, context_for(entry, document))
    assert caught.value.reason == "view"


@pytest.mark.parametrize(
    "adapter_type",
    [
        PredefinedSchemaAdapter,
        XsdCandidateAdapter,
        RelaxNgCandidateAdapter,
        SchematronCandidateAdapter,
    ],
)
def test_compile_rejects_an_unsupported_language(adapter_type):
    schema = SchemaInput(identity=identity(), language="text/x-bogus", content=b"payload")
    with pytest.raises(CapabilityUnavailable) as caught:
        adapter_type().compile(schema, SchemaContext())
    assert caught.value.code == "nvdl-unknown-schema-language"
    assert caught.value.capabilities == ("text/x-bogus",)


# -- compile failures -----------------------------------------------------------------------


def test_xsd_malformed_stream_is_operational_schema_error():
    schema = SchemaInput(identity=identity(), language="xsd", content=b"<xs:schema")
    with pytest.raises(NvdlSchemaError) as caught:
        XsdCandidateAdapter().compile(schema, SchemaContext())
    assert caught.value.code == "nvdl-schema-invalid"
    assert caught.value.chain == (schema.identity,)


def test_semantically_invalid_xsd_fails_at_load_not_as_invalidity():
    invalid = (
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root" type="xs:missing"/></xs:schema>'
    )
    with pytest.raises(NvdlSchemaError):
        load_text(invalid, "application/xml")


def test_semantically_invalid_relaxng_fails_at_load_not_as_invalidity():
    invalid = f'<grammar xmlns="{RNG_NS}"><start><ref name="missing"/></start></grammar>'
    with pytest.raises(NvdlSchemaError):
        load_text(invalid, "application/xml")


def test_invalid_schematron_schema_fails_at_load():
    invalid = (
        f'<schema xmlns="{SCHEMATRON_NS}"><pattern><rule context="/root">'
        '<assert test="^^^">broken</assert></rule></pattern></schema>'
    )
    with pytest.raises(NvdlSchemaError):
        load_text(invalid, "application/xml")


class _DenyingPolicy:
    def read(self, source, *, base, purpose):
        raise ResourcePolicyError(f"denied {source}")

    def parse(self, data, context):
        raise ResourcePolicyError("parse denied")


def test_compile_propagates_resource_policy_denials():
    schema = SchemaInput(
        identity=identity(location="memory:root.xsd"),
        language="xsd",
        content=(
            f'<xs:schema xmlns:xs="{XSD_NS}">'
            '<xs:include schemaLocation="https://example.test/missing.xsd"/>'
            '<xs:element name="root" type="xs:string"/></xs:schema>'
        ).encode(),
        base_uri="memory:root.xsd",
    )
    context = SchemaContext(resource_policy=_DenyingPolicy())
    with pytest.raises(ResourcePolicyError):
        XsdCandidateAdapter().compile(schema, context)


def test_unknown_language_at_load_lists_concrete_alternatives():
    with pytest.raises(CapabilityUnavailable) as caught:
        load_text("payload", "text/x-unknown")
    assert caught.value.code == "nvdl-unknown-schema-language"
    assert caught.value.remediation is not None
    assert "pyxsd.nvdl.xsd" in caught.value.remediation.alternatives
