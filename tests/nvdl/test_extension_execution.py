"""Execution of opt-in NVDL binding and transform post-actions."""

from __future__ import annotations

from io import BytesIO

import pytest
from tests.nvdl.test_nvdl_extensions import BIND, EXTENSION, REF, script
from tests.nvdl.test_pipeline import pipeline_document, snapshot

from pyxsd import nvdl
from pyxsd.catalog import (
    Catalog,
    CatalogResourcePolicy,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.pipeline import (
    ActionStatus,
    CallableTransform,
    DestinationError,
    FileDestination,
    PipelineDocument,
    PipelineResource,
    ResourceBag,
    SinkNode,
    Validity,
)
from pyxsd.pipeline.actions import ActionAdapterRegistry
from pyxsd.pipeline.executor import execute_plan
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.xdm.nodes import XdmDocument

RAW_REF = "catalog:demo/transform/raw@1"
PROVIDER_ID = "catalog:demo/provider/renderer@1"
XSD = (
    '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
    '<xs:element name="root"><xs:complexType><xs:sequence>'
    '<xs:element name="item" type="xs:string"/>'
    '</xs:sequence><xs:attribute name="version" type="xs:integer" use="required"/>'
    "</xs:complexType></xs:element></xs:schema>"
)
MANIFEST = """
catalog_version = 1
manifest_id = "nvdl/test_extension_execution/1"
namespace = "demo"
manifest_revision = "1"

[formats.xml]
revision = "1"
representation = "xdm-document"
media_type = "text/xml"

[providers.renderer]
revision = "1"
kind = "python"
distribution = "never-import-this"
entry_point = "never-import-this"
capabilities = ["render"]

[transforms.render]
revision = "1"
input = "format/xml@1"
output = "format/xml@1"
provider = "provider/renderer@1"
capability = "render"
required_bindings = ["typed"]
settings = { label = "rendered" }

[transforms.raw]
revision = "1"
input = "format/xml@1"
output = "format/xml@1"
provider = "provider/renderer@1"
capability = "render"
"""


def make_policy(base):
    manifest = base / "catalog.toml"
    manifest.write_text(MANIFEST, encoding="utf-8")
    return CatalogResourcePolicy(
        Catalog.load([FileCatalogSource(manifest)]),
        RemoteResourcePolicy(),
        store=VerifiedResourceStore(ResourceCache(base / "cache")),
    )


@pytest.fixture
def catalog_policy(tmp_path):
    return make_policy(tmp_path)


def compile_extensions(content, **kwargs):
    return nvdl.compile(script(content), extensions=nvdl.NvdlExtensions.BIND_TRANSFORM, **kwargs)


def make_factory(observations, *, output_xml="<rendered/>"):
    def provider_factory(*, action, record, provider, settings, resource_policy):
        observations.append(("factory", action, record, provider, settings, resource_policy))

        def run(value):
            observations.append(("transform", action, value))
            tree = XdmDocument.parse(BytesIO(output_xml.encode("utf-8")))
            return value.document.replace_xdm((tree,), action_id=action.id)

        return CallableTransform(run, adapter_id=f"pyxsd.test.{record.name}")

    return provider_factory


def validation_id(candidate):
    return f"nvdl/{candidate.candidate_id}"


def post_id(candidate, name):
    return f"nvdl/{candidate.candidate_id}/post/{name}"


def validated_rules(post_actions):
    return f'<namespace ns=""><validate><schema>{XSD}</schema>{post_actions}</validate></namespace>'


def test_valid_candidate_publishes_named_binding_output_and_provenance(catalog_policy):
    observations = []
    program = compile_extensions(
        validated_rules(f'{BIND}<pyx:transform name="render" ref="{REF}"/>'),
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: make_factory(observations)},
        ),
    )
    document = pipeline_document('<root version="1"><item>x</item></root>')
    before = snapshot(document.tree)
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    validation = validation_id(candidate)
    binding_id = post_id(candidate, "typed")
    transform_id = post_id(candidate, "render")
    plan = program.compile_plan(document, dispatch=dispatch)
    assert not any(isinstance(node, SinkNode) for node in plan.nodes.values())

    result = execute_plan(plan, document)

    assert result.validity is Validity.VALID
    assert result.original_document is result.final_document is document
    assert snapshot(document.tree) == before
    assert result.outputs == {}
    assert result.report.issues == ()
    assert result.actions[validation].report.issues == ()

    binding = result.bindings[binding_id]
    assert binding.name == "typed"
    assert binding.source_action == validation
    assert binding.validity is Validity.VALID
    assert binding.validated_view is result.views[validation][0]
    assert binding.value is not None
    assert result.actions[binding_id].status is ActionStatus.EXECUTED
    assert result.actions[binding_id].binding is binding

    output = result.actions[transform_id].document
    assert result.actions[transform_id].status is ActionStatus.EXECUTED
    assert output is not None and output is not document
    assert output.provenance.action_id == transform_id
    assert output.provenance.parents == (document.provenance,)
    assert output.tree.root_element.local_name == "rendered"
    assert result.actions[transform_id].validity is Validity.NOT_EVALUATED
    assert result.actions[transform_id].report.issues == ()

    [(kind, action, record, provider, settings, policy)] = [
        item for item in observations if item[0] == "factory"
    ]
    assert kind == "factory"
    assert action.id == transform_id
    assert action.kind == "transform"
    assert action.values["transform"] == REF
    assert str(record.id) == REF
    assert str(provider.id) == PROVIDER_ID
    assert settings == {"label": "rendered"}
    assert policy is catalog_policy

    [transform_call] = [item for item in observations if item[0] == "transform"]
    _, _, value = transform_call
    assert value.document is not document
    assert value.document.tree.root_element.local_name == "root"
    assert tuple(value.bindings) == ("typed",)
    assert value.bindings["typed"] is binding
    assert value.validated_views == {}
    assert value.occurrences == ()

    assert "pyxsd.nvdl.bind" in result.provenance.adapter_ids
    assert "pyxsd.nvdl.transform" in result.provenance.adapter_ids
    diagnostics = result.provenance.diagnostics
    assert any(
        EXTENSION in diagnostic and binding_id in diagnostic and "executed" in diagnostic
        for diagnostic in diagnostics
    )
    assert any(
        EXTENSION in diagnostic
        and transform_id in diagnostic
        and REF in diagnostic
        and PROVIDER_ID in diagnostic
        and "executed" in diagnostic
        for diagnostic in diagnostics
    )


def test_post_transform_keeps_derived_resources_only_in_named_output(catalog_policy):
    source = pipeline_document('<root version="1"><item>x</item></root>')
    inherited = PipelineResource.from_bytes(
        "input.txt", b"original", origin=source.provenance.source
    )
    original_resources = ResourceBag((inherited,))
    document = PipelineDocument(
        source.xdm, source.format, provenance=source.provenance, resources=original_resources
    )

    def provider_factory(*, action, **kwargs):
        def run(value):
            candidate = value.document
            resource = PipelineResource.from_bytes(
                "rendered.txt", b"produced by transform", origin=candidate.provenance.source
            )
            assert candidate.resources is original_resources
            derived = candidate.replace_xdm(
                (XdmDocument.parse(b"<rendered/>"),), action_id=action.id
            )
            return PipelineDocument(
                derived.xdm,
                derived.format,
                provenance=derived.provenance,
                resources=ResourceBag((*candidate.resources.resources, resource)),
            )

        return CallableTransform(run, adapter_id="pyxsd.test.raw")

    program = compile_extensions(
        validated_rules(f'<pyx:transform name="render" ref="{RAW_REF}"/>'),
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(transforms={PROVIDER_ID: provider_factory}),
    )
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    transform_id = post_id(candidate, "render")
    result = execute_plan(program.compile_plan(document, dispatch=dispatch), document)

    assert result.original_document is result.final_document is document
    assert result.final_document.resources is original_resources
    assert original_resources.resources == (inherited,)
    output = result.actions[transform_id].document
    assert output is not None
    assert output.provenance.parents == (document.provenance,)
    assert output.provenance.action_id == transform_id
    assert output.resources is not None
    assert output.resources.get("input.txt") is inherited
    assert output.resources.get("rendered.txt").read_bytes() == b"produced by transform"


def test_allow_candidate_binding_uses_candidate_xdm_root():
    program = compile_extensions(f"<anyNamespace><allow>{BIND}</allow></anyNamespace>")
    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    plan = program.compile_plan(document, dispatch=dispatch)
    result = execute_plan(plan, document)

    binding_id = post_id(candidate, "typed")
    binding = result.bindings[binding_id]
    assert result.validity is Validity.VALID
    assert binding.name == "typed"
    assert binding.value is candidate.root
    assert binding.validity is Validity.VALID
    assert binding.source_action == validation_id(candidate)
    assert binding.validated_view is None


def test_invalid_candidate_default_gate_blocks_binding_and_transform(catalog_policy):
    observations = []
    program = compile_extensions(
        validated_rules(f'{BIND}<pyx:transform name="render" ref="{REF}"/>'),
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: make_factory(observations)},
        ),
    )
    document = pipeline_document("<root><item>x</item></root>")
    before = snapshot(document.tree)
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    validation = validation_id(candidate)
    binding_id = post_id(candidate, "typed")
    transform_id = post_id(candidate, "render")
    plan = program.compile_plan(document, dispatch=dispatch)

    result = execute_plan(plan, document)

    assert result.validity is Validity.INVALID
    assert result.original_document is result.final_document is document
    assert snapshot(document.tree) == before
    assert observations == []
    assert result.bindings == {}
    assert result.outputs == {}
    assert result.actions[validation].status is ActionStatus.EXECUTED
    assert result.actions[validation].validity is Validity.INVALID
    issues = result.actions[validation].report.issues
    assert issues and {issue.code for issue in issues} == {"xsd-invalid"}
    assert result.report.issues == issues
    binding_action = result.actions[binding_id]
    assert binding_action.status is ActionStatus.BLOCKED
    assert binding_action.reason == f"blocked by gate '{validation}/valid' (invalid)"
    assert binding_action.document is None
    transform_action = result.actions[transform_id]
    assert transform_action.status is ActionStatus.BLOCKED
    assert transform_action.reason == f"blocked by upstream action {binding_id!r}"
    assert transform_action.document is None
    assert "pyxsd.nvdl.bind" not in result.provenance.adapter_ids
    assert "pyxsd.nvdl.transform" not in result.provenance.adapter_ids
    assert any(
        EXTENSION in diagnostic and binding_id in diagnostic and "blocked" in diagnostic
        for diagnostic in result.provenance.diagnostics
    )
    assert any(
        EXTENSION in diagnostic and transform_id in diagnostic and "blocked" in diagnostic
        for diagnostic in result.provenance.diagnostics
    )


def test_require_valid_false_executes_on_invalid_candidate_without_suppressing_reports(
    catalog_policy,
):
    observations = []
    program = compile_extensions(
        f'<anyNamespace><reject><pyx:transform name="raw" ref="{RAW_REF}" '
        'require-valid="false"/></reject></anyNamespace>',
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: make_factory(observations)},
        ),
    )
    document = pipeline_document("<root/>")
    before = snapshot(document.tree)
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    validation = validation_id(candidate)
    transform_id = post_id(candidate, "raw")
    plan = program.compile_plan(document, dispatch=dispatch)

    result = execute_plan(plan, document)

    assert result.validity is Validity.INVALID
    assert result.original_document is result.final_document is document
    assert snapshot(document.tree) == before
    reject_issues = result.actions[validation].report.issues
    assert [issue.code for issue in reject_issues] == ["nvdl-predefined-reject"]
    assert result.report.issues == reject_issues
    assert result.outputs == {}
    assert result.bindings == {}
    action = result.actions[transform_id]
    assert action.status is ActionStatus.EXECUTED
    assert action.document is not None
    assert action.document is not document
    assert action.document.provenance.action_id == transform_id
    assert action.document.provenance.parents == (document.provenance,)
    assert len([item for item in observations if item[0] == "transform"]) == 1
    value = next(item[2] for item in observations if item[0] == "transform")
    assert value.document.tree.root_element.local_name == "root"
    assert value.document is not document


def test_multiple_candidates_keep_named_bindings_outputs_and_inputs_isolated(catalog_policy):
    observations = []
    rules = (
        '<namespace ns="urn:a"><allow>'
        f'{BIND}<pyx:transform name="raw" ref="{RAW_REF}"/>'
        "</allow></namespace>"
        '<namespace ns="urn:b"><allow>'
        f'{BIND}<pyx:transform name="raw" ref="{RAW_REF}"/>'
        "</allow></namespace>"
    )
    program = compile_extensions(
        rules,
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: make_factory(observations)},
        ),
    )
    document = pipeline_document('<a xmlns="urn:a"><b xmlns="urn:b"/></a>')
    before = snapshot(document.tree)
    dispatch = program.dispatch(document)
    assert len(dispatch.candidates) == 2
    plan = program.compile_plan(document, dispatch=dispatch)

    result = execute_plan(plan, document)

    assert result.validity is Validity.VALID
    assert result.original_document is result.final_document is document
    assert snapshot(document.tree) == before
    assert result.report.issues == ()
    binding_ids = [post_id(candidate, "typed") for candidate in dispatch.candidates]
    transform_ids = [post_id(candidate, "raw") for candidate in dispatch.candidates]
    assert set(result.bindings) == set(binding_ids)
    for candidate, binding_id, transform_id in zip(
        dispatch.candidates, binding_ids, transform_ids, strict=True
    ):
        binding = result.bindings[binding_id]
        assert binding.name == "typed"
        assert binding.source_action == validation_id(candidate)
        assert binding.value is candidate.root
        output = result.actions[transform_id].document
        assert output is not None
        assert output.provenance.action_id == transform_id
        assert output.provenance.parents == (document.provenance,)
        assert output.tree.root_element.local_name == "rendered"

    calls = [item for item in observations if item[0] == "transform"]
    assert [item[1].id for item in calls] == transform_ids
    inputs = {item[1].id: item[2] for item in calls}
    first = inputs[transform_ids[0]]
    second = inputs[transform_ids[1]]
    assert first.document.tree.root_element.local_name == "a"
    assert first.document.tree.root_element.children == ()
    assert second.document.tree.root_element.local_name == "b"
    assert second.document.tree.root_element.children == ()
    assert first.bindings == {}
    assert second.bindings == {}


def test_extended_validation_preserves_strict_candidate_reports_and_original(catalog_policy):
    observations = []
    rules = (
        f'<namespace ns=""><validate><schema>{XSD}</schema>'
        f'{BIND}<pyx:transform name="render" ref="{REF}"/>'
        "</validate></namespace>"
        '<namespace ns="urn:two"><reject>'
        f'<pyx:transform name="raw" ref="{RAW_REF}" require-valid="false"/>'
        "</reject></namespace>"
    )
    program = compile_extensions(
        rules,
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: make_factory(observations)},
        ),
    )
    strict_rules = (
        f'<namespace ns=""><validate><schema>{XSD}</schema></validate></namespace>'
        '<namespace ns="urn:two"><reject/></namespace>'
    )
    strict = nvdl.compile(script(strict_rules))
    document = pipeline_document('<root version="1"><item>x</item><x xmlns="urn:two"/></root>')
    before = snapshot(document.tree)
    dispatch = program.dispatch(document)
    ordinary = strict.dispatch(document)
    assert len(dispatch.candidates) == 2
    plan = program.compile_plan(document, dispatch=dispatch)
    strict_plan = strict.compile_plan(document, dispatch=ordinary)

    result = execute_plan(plan, document)
    strict_result = execute_plan(strict_plan, document)

    assert result.validity is strict_result.validity is Validity.INVALID
    assert result.original_document is result.final_document is document
    assert snapshot(document.tree) == before
    for candidate in dispatch.candidates:
        node_id = validation_id(candidate)
        assert result.actions[node_id].status is ActionStatus.EXECUTED
        assert result.actions[node_id].validity is strict_result.actions[node_id].validity
        assert result.actions[node_id].report == strict_result.actions[node_id].report
        for actual, expected in zip(
            result.actions[node_id].native_reports,
            strict_result.actions[node_id].native_reports,
            strict=True,
        ):
            assert type(actual) is type(expected)
            assert getattr(actual, "has_errors", None) == getattr(expected, "has_errors", None)
    assert result.report == strict_result.report
    assert result.report.issues
    assert result.outputs == {}
    assert strict_result.outputs == {}
    assert strict_result.bindings == {}
    assert strict_result.provenance.diagnostics == ()
    assert strict_result.provenance.adapter_ids == ("pyxsd.nvdl.candidate",)
    assert not any(isinstance(node, SinkNode) for node in strict_plan.nodes.values())
    assert not any(isinstance(node, SinkNode) for node in plan.nodes.values())

    valid_candidate, invalid_candidate = dispatch.candidates
    assert result.bindings[post_id(valid_candidate, "typed")].name == "typed"
    assert post_id(invalid_candidate, "typed") not in result.bindings
    transform_ids = {
        post_id(valid_candidate, "render"),
        post_id(invalid_candidate, "raw"),
    }
    assert {item[1].id for item in observations if item[0] == "transform"} == transform_ids
    assert all(
        result.actions[transform_id].status is ActionStatus.EXECUTED
        for transform_id in transform_ids
    )
    inputs = {item[1].id: item[2] for item in observations if item[0] == "transform"}
    assert (
        inputs[post_id(valid_candidate, "render")].document.tree.root_element.local_name == "root"
    )
    assert inputs[post_id(invalid_candidate, "raw")].document.tree.root_element.local_name == "x"


def test_extension_plan_has_no_sink_and_rejects_implicit_destinations(catalog_policy, tmp_path):
    observations = []
    program = compile_extensions(
        f'<anyNamespace><reject><pyx:transform name="raw" ref="{RAW_REF}" '
        'require-valid="false"/></reject></anyNamespace>',
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: make_factory(observations)},
        ),
    )
    document = pipeline_document("<root/>")
    plan = program.compile_plan(document)
    target = tmp_path / "implicit.xml"
    with pytest.raises(DestinationError, match="unexpected destination keys"):
        execute_plan(plan, document, destinations={"implicit": FileDestination(target)})
    assert observations == []
    assert not target.exists()
    result = execute_plan(plan, document)
    assert result.outputs == {}
    assert not target.exists()
