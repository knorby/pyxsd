"""NVDL program compilation into ordinary D2 plans (Task 8)."""

from __future__ import annotations

import dataclasses
import io
from hashlib import sha256
from typing import Any, cast

import pytest

import pyxsd.nvdl as nvdl
from pyxsd.catalog import (
    Catalog,
    CatalogDefinitionError,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.nvdl.adapters import (
    CandidateAdapterRegistry,
    NestedNvdlCandidateAdapter,
    PredefinedSchemaAdapter,
    RelaxNgCandidateAdapter,
    SchematronCandidateAdapter,
    XsdCandidateAdapter,
)
from pyxsd.nvdl.schemas import CandidateContext
from pyxsd.pipeline import (
    AdapterExecutionError,
    DocumentProvenance,
    FormatRef,
    GroupMode,
    GroupNode,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    PlanDefinitionError,
    SourceRef,
    ValidateNode,
    Validity,
)
from pyxsd.xdm.nodes import XdmDocument, XdmNode

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XSD_NS = "http://www.w3.org/2001/XMLSchema"

XSD_ROOT_ITEM = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root"><xs:complexType>'
    '<xs:sequence><xs:element name="item" type="xs:string"/>'
    '<xs:element name="item2" type="xs:string" minOccurs="0"/></xs:sequence>'
    "</xs:complexType></xs:element></xs:schema>"
)

ELEMENT_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><validate useMode="m"><schema>'
    f"{XSD_ROOT_ITEM}"
    "</schema></validate></anyNamespace>"
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

REF_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><validate schema="schema.xsd" useMode="m"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

ATTACH_ONLY_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><attach/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def compile_text(text: str, **kwargs) -> nvdl.NvdlProgram:
    return nvdl.compile(io.BytesIO(text.encode()), **kwargs)


def walk_nodes(tree) -> list[XdmNode]:
    result: list[XdmNode] = []

    def visit(node: XdmNode) -> None:
        result.append(node)
        result.extend(node.namespace_nodes)
        result.extend(node.attributes)
        for child in node.children:
            visit(child)

    visit(tree)
    return result


def snapshot(tree) -> tuple:
    return tuple((node.node_id, node.kind, node.annotations) for node in walk_nodes(tree))


class CountingXsdAdapter(XsdCandidateAdapter):
    """An XSD adapter recording compile/validate calls and contexts."""

    def __init__(self) -> None:
        self.compile_calls: list = []
        self.validate_calls: list = []
        self.contexts: list[CandidateContext] = []

    def compile(self, schema, context):
        self.compile_calls.append(schema)
        return super().compile(schema, context)

    def validate(self, candidate, context):
        self.validate_calls.append(candidate)
        self.contexts.append(context)
        return super().validate(candidate, context)


def counting_registry(adapter: CountingXsdAdapter) -> CandidateAdapterRegistry:
    return CandidateAdapterRegistry(
        [
            PredefinedSchemaAdapter(),
            adapter,
            RelaxNgCandidateAdapter(),
            SchematronCandidateAdapter(),
            NestedNvdlCandidateAdapter(),
        ]
    )


class ExecutorPolicy:
    """A structural policy the executor passes but XSD validation never calls."""

    def read(self, *args, **kwargs):
        raise AssertionError("executor policy read must not be called for inline XSD")

    def parse(self, *args, **kwargs):
        raise AssertionError("executor policy parse must not be called for inline XSD")


def test_program_dispatch_and_plan_are_reusable_across_documents():
    program = compile_text(ELEMENT_SCRIPT)
    recompiled = compile_text(ELEMENT_SCRIPT)
    assert program.identity == recompiled.identity
    assert program.diagnostics == ()
    assert len(program.schema_closure) == 1
    assert program.schema_closure[0].language == "xsd"
    with pytest.raises(dataclasses.FrozenInstanceError):
        program._identity = "changed"  # type: ignore[misc]

    valid = pipeline_document("<root><item>x</item></root>")
    other = pipeline_document("<root><item>y</item><item2>z</item2></root>")
    invalid = pipeline_document("<root><bad/></root>")

    dispatch = program.dispatch(valid)
    redispatch = program.dispatch(valid)
    assert dispatch.identity == redispatch.identity
    assert dispatch.program_identity == program.identity
    assert dispatch.document is valid
    assert dispatch.sections.document is valid
    assert len(dispatch.interpretations) == 1
    assert len(dispatch.candidates) == 1
    assert dispatch.candidate_set.candidates == dispatch.candidates

    other_dispatch = program.dispatch(other)
    assert other_dispatch.identity != dispatch.identity
    assert other_dispatch.input_digest != dispatch.input_digest
    assert other_dispatch.candidates[0].candidate_id != dispatch.candidates[0].candidate_id
    assert other_dispatch.candidates[0].action_id == dispatch.candidates[0].action_id
    assert dispatch.diagnostics == program.diagnostics

    plan = program.compile_plan(valid, dispatch=dispatch)
    terminal = plan.nodes[plan.terminal]
    assert isinstance(terminal, GroupNode)
    assert plan.terminal == "group"
    assert terminal.kind == "group"
    assert terminal.mode is GroupMode.ALL
    candidate = dispatch.candidates[0]
    node_id = f"nvdl/{candidate.candidate_id}"
    assert set(plan.nodes) == {node_id, plan.terminal}
    assert terminal.children == (node_id,)
    node = plan.nodes[node_id]
    assert isinstance(node, ValidateNode)
    assert node.kind == "validate"
    assert node.source == "input"
    candidate_adapter = cast(Any, node.adapter)
    assert candidate_adapter.adapter_id == "pyxsd.nvdl.candidate"
    assert candidate_adapter.config_digest

    other_plan = program.compile_plan(other)
    assert other_plan.identity != plan.identity

    pipeline = Pipeline()
    result = pipeline.run(plan, valid)
    assert result.validity is Validity.VALID
    assert result.report.issues == ()
    assert result.original_document is valid
    assert result.final_document is valid
    assert dict(result.bindings) == {}
    assert result.actions[node_id].binding is None
    assert result.actions[node_id].bindings == ()
    assert result.native_reports[node_id][0] is not None
    assert result.views[node_id][0] is not None

    other_result = pipeline.run(other_plan, other)
    assert other_result.validity is Validity.VALID
    assert other_result.original_document is other
    assert other_result.final_document is other

    invalid_plan = program.compile_plan(invalid)
    invalid_result = pipeline.run(invalid_plan, invalid)
    assert invalid_result.validity is Validity.INVALID
    assert invalid_result.report.issues
    assert {issue.code for issue in invalid_result.report.issues} == {"xsd-invalid"}
    assert invalid_result.original_document is invalid
    assert invalid_result.final_document is invalid

    facade_plan = pipeline.compile(program, document=valid)
    assert facade_plan.identity == plan.identity


def test_changed_schema_bytes_change_program_and_plan_through_config_digest(tmp_path):
    schema_path = tmp_path / "schema.xsd"
    schema_path.write_text(XSD_ROOT_ITEM, encoding="utf-8")
    script_path = tmp_path / "parent.nvdl"
    script_path.write_text(REF_SCRIPT, encoding="utf-8")
    document = pipeline_document("<root><item>x</item></root>")

    first_program = nvdl.compile(str(script_path))
    first_plan = first_program.compile_plan(document)
    first_node = next(node for node in first_plan.nodes.values() if node.kind == "validate")
    assert isinstance(first_node, ValidateNode)
    first_digest = cast(Any, first_node.adapter).config_digest

    changed = XSD_ROOT_ITEM.replace('type="xs:string"', 'type="xs:int"', 1)
    schema_path.write_text(changed, encoding="utf-8")

    second_program = nvdl.compile(str(script_path))
    second_plan = second_program.compile_plan(document)
    second_node = next(node for node in second_plan.nodes.values() if node.kind == "validate")
    assert isinstance(second_node, ValidateNode)

    assert second_program.identity != first_program.identity
    assert second_plan.identity != first_plan.identity
    assert second_node.id == first_node.id
    assert cast(Any, second_node.adapter).config_digest != first_digest
    assert second_program.schema_closure[0].digest != first_program.schema_closure[0].digest


def test_dispatch_and_compile_plan_perform_no_validation_or_writes():
    counting = CountingXsdAdapter()
    program = compile_text(ELEMENT_SCRIPT, adapters=counting_registry(counting))
    assert len(counting.compile_calls) == 1
    assert counting.validate_calls == []

    document = pipeline_document("<root><item>x</item></root>")
    before_document = snapshot(document.tree)
    dispatch = program.dispatch(document)
    candidate = dispatch.candidates[0]
    before_candidate = snapshot(candidate.document)
    plan = program.compile_plan(document, dispatch=dispatch)

    assert counting.validate_calls == []
    assert len(counting.compile_calls) == 1
    assert snapshot(document.tree) == before_document
    assert snapshot(candidate.document) == before_candidate
    assert plan.nodes[plan.terminal].kind == "group"


def test_candidate_validator_receives_original_document_and_strict_posture():
    counting = CountingXsdAdapter()
    program = compile_text(ELEMENT_SCRIPT, adapters=counting_registry(counting))
    document = pipeline_document("<root><item>x</item></root>")
    result = Pipeline().run(program.compile_plan(document), document)
    assert result.validity is Validity.VALID
    [context] = counting.contexts
    assert context.original_document is document
    assert context.compiled.language == "xsd"
    assert context.attribute_mode is False
    assert context.resource_policy is None
    assert context.xml_policy is not None
    assert context.xml_limits is not None
    assert context.loader is program._loader
    assert context.parents == context.compiled.identity.parents
    assert context.depth == len(context.parents) + 1


def test_candidate_validator_prefers_compiled_resource_policy(policy_factory):
    counting = CountingXsdAdapter()
    policy = policy_factory({"schema.xsd": XSD_ROOT_ITEM.encode()})
    program = compile_text(REF_SCRIPT, resource_policy=policy, adapters=counting_registry(counting))
    document = pipeline_document("<root><item>x</item></root>")
    result = Pipeline().run(program.compile_plan(document), document)
    assert result.validity is Validity.VALID
    [context] = counting.contexts
    assert context.resource_policy is policy
    assert context.xml_policy is None
    assert context.xml_limits is None
    assert context.original_document is document


def test_candidate_validator_prefers_executor_resource_policy():
    counting = CountingXsdAdapter()
    program = compile_text(ELEMENT_SCRIPT, adapters=counting_registry(counting))
    document = pipeline_document("<root><item>x</item></root>")
    policy = ExecutorPolicy()
    result = Pipeline(resource_policy=policy).run(program.compile_plan(document), document)
    assert result.validity is Validity.VALID
    [context] = counting.contexts
    assert context.resource_policy is policy
    assert context.xml_policy is None
    assert context.xml_limits is None


def test_multiple_validate_actions_are_all_duties():
    other_xsd = XSD_ROOT_ITEM.replace('name="item"', 'name="expected"')
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements">'
        f'<validate useMode="m"><schema>{XSD_ROOT_ITEM}</schema></validate>'
        f'<validate useMode="m"><schema>{other_xsd}</schema></validate>'
        "</anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    program = compile_text(script)
    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    assert len(dispatch.interpretations) == 2
    assert len(dispatch.candidates) == 2
    assert len({candidate.action_id for candidate in dispatch.candidates}) == 2

    plan = program.compile_plan(document, dispatch=dispatch)
    terminal = plan.nodes[plan.terminal]
    assert isinstance(terminal, GroupNode)
    assert list(terminal.children) == [f"nvdl/{c.candidate_id}" for c in dispatch.candidates]

    result = Pipeline().run(plan, document)
    assert result.validity is Validity.INVALID
    assert [node_id for node_id in result.execution_order if node_id.startswith("nvdl/")] == list(
        terminal.children
    )
    assert all(result.actions[node_id].status.value == "executed" for node_id in terminal.children)
    assert result.report.issues


def test_predefined_duties_report_once_in_order_with_native_evidence():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements">'
        '<reject message="first refusal"><message xml:lang="fr">second refusal</message></reject>'
        '<reject message="third refusal"/>'
        "</anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    # The element above carries two messages on the first reject and one on the
    # second; both reject actions fork interpretations and duties.
    program = compile_text(script)
    document = pipeline_document("<root/>")
    dispatch = program.dispatch(document)
    assert len(dispatch.candidates) == 2
    result = Pipeline().run(program.compile_plan(document, dispatch=dispatch), document)
    assert result.validity is Validity.INVALID
    assert [issue.message for issue in result.report.issues] == [
        "first refusal",
        "second refusal",
        "third refusal",
    ]
    evidence: list[Any] = [issue.native for issue in result.report.issues]
    assert [entry[1:] for entry in evidence] == [
        (dispatch.candidates[0].action_id, dispatch.candidates[0].candidate_id),
        (dispatch.candidates[0].action_id, dispatch.candidates[0].candidate_id),
        (dispatch.candidates[1].action_id, dispatch.candidates[1].candidate_id),
    ]
    assert [(entry[0].text, entry[0].language) for entry in evidence] == [
        ("first refusal", None),
        ("second refusal", "fr"),
        ("third refusal", None),
    ]
    assert len({id(issue) for issue in result.report.issues}) == 3


def test_program_diagnostics_stay_out_of_result_report(tmp_path):
    schema_path = tmp_path / "schema.xsd"
    schema_path.write_text(XSD_ROOT_ITEM, encoding="utf-8")
    option = '<option name="https://example.test/unknown"/>'
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements">'
        f'<validate schema="schema.xsd" useMode="m">{option}</validate>'
        "</anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode>"
        '<mode name="other">'
        '<anyNamespace match="elements">'
        f'<validate schema="schema.xsd" useMode="other">{option}</validate>'
        "</anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    script_path = tmp_path / "parent.nvdl"
    script_path.write_text(script, encoding="utf-8")
    program = nvdl.compile(str(script_path))
    assert [diagnostic.code for diagnostic in program.diagnostics] == ["nvdl-option-ignored"]
    entries = list(program._compiled.values())
    assert entries[0] is entries[1]

    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    assert dispatch.diagnostics == program.diagnostics
    with pytest.raises(dataclasses.FrozenInstanceError):
        dispatch.diagnostics = ()  # type: ignore[misc]
    result = Pipeline().run(program.compile_plan(document, dispatch=dispatch), document)
    assert result.validity is Validity.VALID
    assert result.report.issues == ()
    assert program.diagnostics[0].code == "nvdl-option-ignored"


def test_dispatch_mismatch_and_wrong_types_are_rejected():
    program = compile_text(ELEMENT_SCRIPT)
    document = pipeline_document("<root><item>x</item></root>")
    other_document = pipeline_document("<root><item>y</item></root>")
    dispatch = program.dispatch(document)
    other_dispatch = program.dispatch(other_document)

    with pytest.raises(PlanDefinitionError, match="dispatch"):
        program.compile_plan(document, dispatch=other_dispatch)

    other_program = compile_text(ELEMENT_SCRIPT.replace('name="item"', 'name="otheritem"'))
    foreign_dispatch = other_program.dispatch(document)
    with pytest.raises(PlanDefinitionError, match="dispatch"):
        program.compile_plan(document, dispatch=foreign_dispatch)

    with pytest.raises(TypeError):
        program.dispatch("not a document")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        program.compile_plan("not a document")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        program.compile_plan(document, dispatch=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        program.compile_plan("not a document", dispatch=dispatch)  # type: ignore[arg-type]


def test_no_duties_plan_is_one_internal_validate_node():
    program = compile_text(ATTACH_ONLY_SCRIPT)
    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    assert dispatch.candidates == ()
    plan = program.compile_plan(document, dispatch=dispatch)
    assert set(plan.nodes) == {"nvdl/no-duties"}
    assert plan.terminal == "nvdl/no-duties"
    node = plan.nodes[plan.terminal]
    assert isinstance(node, ValidateNode)
    assert node.kind == "validate"
    assert node.source == "input"
    no_duties_adapter = cast(Any, node.adapter)
    assert no_duties_adapter.adapter_id == "pyxsd.nvdl.no-duties"
    assert no_duties_adapter.config_digest

    result = Pipeline().run(plan, document)
    assert result.validity is Validity.VALID
    assert result.report.issues == ()
    assert result.actions["nvdl/no-duties"].views == (None,)
    assert result.actions["nvdl/no-duties"].native_reports == (None,)
    assert result.views["nvdl/no-duties"] == (None,)
    assert result.original_document is document
    assert result.final_document is document


@pytest.mark.parametrize("same_xml", [False, True])
def test_candidate_plan_rejects_execution_against_another_document(same_xml):
    adapter = CountingXsdAdapter()
    program = compile_text(ELEMENT_SCRIPT, adapters=counting_registry(adapter))
    document = pipeline_document("<root><item>x</item></root>")
    other = pipeline_document(
        "<root><item>x</item></root>" if same_xml else "<root><bad>x</bad></root>"
    )
    assert other is not document
    plan = program.compile_plan(document)
    before = snapshot(other.tree)

    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(plan, other)

    cause = caught.value.cause
    assert isinstance(cause, AdapterExecutionError)
    assert cause.reason == "document"
    assert cause.adapter_id == "pyxsd.nvdl.candidate"
    assert caught.value.partial_result.original_document is other
    assert adapter.validate_calls == []
    assert snapshot(other.tree) == before

    matched = Pipeline().run(plan, document)
    assert matched.validity is Validity.VALID
    assert len(adapter.validate_calls) == 1
    assert f"nvdl/{adapter.validate_calls[0].candidate_id}" in plan.nodes


@pytest.mark.parametrize("same_xml", [False, True])
def test_no_duties_plan_rejects_execution_against_another_document(same_xml):
    program = compile_text(ATTACH_ONLY_SCRIPT)
    document = pipeline_document("<root><item>x</item></root>")
    other = pipeline_document(
        "<root><item>x</item></root>" if same_xml else "<root><bad>x</bad></root>"
    )
    plan = program.compile_plan(document)
    before = snapshot(other.tree)

    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(plan, other)

    cause = caught.value.cause
    assert isinstance(cause, AdapterExecutionError)
    assert cause.reason == "document"
    assert cause.adapter_id == "pyxsd.nvdl.no-duties"
    assert caught.value.partial_result.original_document is other
    assert snapshot(other.tree) == before

    matched = Pipeline().run(plan, document)
    assert matched.validity is Validity.VALID


def _both_spellings(path, content: bytes) -> dict[str, bytes]:
    resolved = path.resolve()
    return {str(path): content, str(resolved): content}


def _catalog(tmp_path, content: bytes):
    (tmp_path / "root.xsd").write_bytes(content)
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nnamespace = "demo"\nmanifest_revision = "1"\n'
        '[resources.root]\nrevision = "1"\npath = "root.xsd"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\nmedia_type = "text/xml"\n',
        encoding="utf-8",
    )
    return Catalog.load([FileCatalogSource(manifest)])


def test_catalog_backed_compile_reads_schema_through_composed_policy(tmp_path, policy_factory):
    content = XSD_ROOT_ITEM.encode()
    catalog = _catalog(tmp_path, content)
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements">'
        '<validate schema="catalog:demo/resource/root@1" useMode="m"/></anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    program = compile_text(script, resource_policy=policy, catalog=catalog, resource_store=store)
    assert program.schema_closure[0].location == "catalog:demo/resource/root@1"
    assert program.schema_closure[0].digest == sha256(content).hexdigest()
    document = pipeline_document("<root><item>x</item></root>")
    result = Pipeline().run(program.compile_plan(document), document)
    assert result.validity is Validity.VALID


def test_catalog_without_policy_is_definition_error_before_read(tmp_path):
    content = XSD_ROOT_ITEM.encode()
    catalog = _catalog(tmp_path, content)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    with pytest.raises(CatalogDefinitionError):
        compile_text(
            ELEMENT_SCRIPT,
            catalog=catalog,
            resource_store=store,
        )


def test_public_compiler_exports_are_on_the_module():
    assert "compile" in nvdl.__all__
    assert "NvdlProgram" in nvdl.__all__
    assert "NvdlDispatch" in nvdl.__all__
    assert callable(nvdl.compile)
    # Text-bearing documents exercise the structural input digest.
    program = compile_text(ELEMENT_SCRIPT)
    dispatch = program.dispatch(pipeline_document("<root><item>x</item></root>"))
    changed = program.dispatch(pipeline_document("<root><item>y</item></root>"))
    assert dispatch.input_digest != changed.input_digest
    assert dispatch.candidates[0].kind.value == "element"
