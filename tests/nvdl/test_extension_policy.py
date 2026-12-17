"""Operational failures, D6 provider policy, and strict regression for NVDL post-actions."""

from __future__ import annotations

from io import BytesIO

import pytest
from tests.nvdl.test_extension_execution import (
    PROVIDER_ID,
    REF,
    XSD,
    compile_extensions,
    make_factory,
    make_policy,
    post_id,
    snapshot,
    validation_id,
)
from tests.nvdl.test_nvdl_extensions import BIND, EXTENSION, script
from tests.nvdl.test_pipeline import pipeline_document

from pyxsd import nvdl
from pyxsd.catalog import CatalogRef, ProviderRecord, TransformRecord
from pyxsd.pipeline import (
    ActionStatus,
    AdapterExecutionError,
    CapabilityUnavailable,
    DocumentProvenance,
    PipelineDocument,
    PipelineExecutionError,
    Remediation,
    Validity,
)
from pyxsd.pipeline.actions import ActionAdapterRegistry
from pyxsd.pipeline.executor import execute_plan
from pyxsd.pipeline.plans import BindNode, TransformNode
from pyxsd.pipeline.providers import ProviderExecutionContext, ProviderTransform
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xdm.nodes import XdmDocument


@pytest.fixture
def catalog_policy(tmp_path):
    return make_policy(tmp_path)


def valid_rules(post_actions):
    return f'<namespace ns=""><validate><schema>{XSD}</schema>{post_actions}</validate></namespace>'


def test_compile_defers_factory_and_missing_provider_is_operational(catalog_policy):
    observations = []
    rules = valid_rules(f'{BIND}<pyx:transform name="render" ref="{REF}"/>')
    program = compile_extensions(
        rules,
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: make_factory(observations)},
        ),
    )
    assert observations == []
    document = pipeline_document('<root version="1"><item>x</item></root>')
    program.compile_plan(document)
    assert observations == []

    from pyxsd.pipeline.errors import PlanDefinitionError

    with pytest.raises(PlanDefinitionError, match="requires a catalog"):
        nvdl.compile(
            script(rules),
            extensions=nvdl.NvdlExtensions.BIND_TRANSFORM,
            actions=ActionAdapterRegistry(
                transforms={PROVIDER_ID: make_factory(observations)},
            ),
        )
    with pytest.raises(PlanDefinitionError, match="unknown transform provider"):
        compile_extensions(rules, resource_policy=catalog_policy)
    assert observations == []


@pytest.mark.parametrize(
    "ref",
    [
        "https://example.test/style.xsl",
        "file:///style.xsl",
        "../style.xsl",
        "echo hi",
        "catalog:demo/schema/schema@1",
    ],
)
def test_hostile_refs_are_rejected_before_factory_resolution(catalog_policy, ref):
    observations = []
    rules = f'<anyNamespace><allow><pyx:transform name="raw" ref="{ref}"/></allow></anyNamespace>'
    with pytest.raises(nvdl.NvdlScriptError) as caught:
        compile_extensions(
            rules,
            resource_policy=catalog_policy,
            actions=ActionAdapterRegistry(
                transforms={PROVIDER_ID: make_factory(observations)},
            ),
        )
    assert caught.value.code.startswith("nvdl-extension-")
    assert observations == []


def test_runtime_capability_refusal_preserves_remediation_and_validation_report(catalog_policy):
    class RefusingTransform:
        adapter_id = "test.refusing"
        config_digest = None

        def transform(self, input, context):
            raise CapabilityUnavailable(
                "capability-unavailable",
                "renderer is unavailable",
                capabilities=("render",),
                adapter_id=PROVIDER_ID,
                remediation=Remediation(
                    "Configure the renderer.",
                    adapter_id=PROVIDER_ID,
                    capabilities=("render",),
                    configuration_keys=("paths.renderer",),
                    alternatives=("other.renderer",),
                ),
            )

    def provider_factory(*, action, record, provider, settings, resource_policy):
        return RefusingTransform()

    program = compile_extensions(
        valid_rules(f'{BIND}<pyx:transform name="render" ref="{REF}"/>'),
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: provider_factory},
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

    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, document)

    error = caught.value
    assert error.action_id == transform_id
    assert isinstance(error.cause, CapabilityUnavailable)
    assert error.remediation is error.cause.remediation
    remediation = error.remediation
    assert remediation.summary == "Configure the renderer."
    assert remediation.capabilities == ("render",)
    assert remediation.configuration_keys == ("paths.renderer",)
    assert remediation.alternatives == ("other.renderer",)
    partial = error.partial_result
    assert partial.original_document is partial.final_document is document
    assert snapshot(document.tree) == before
    assert partial.outputs == {}
    assert partial.actions[validation].status is ActionStatus.EXECUTED
    assert partial.actions[validation].validity is Validity.VALID
    assert partial.actions[validation].report.issues == ()
    assert partial.actions[binding_id].status is ActionStatus.EXECUTED
    assert partial.bindings[binding_id].name == "typed"
    failed = partial.actions[transform_id]
    assert failed.status is ActionStatus.FAILED
    assert failed.cause is error.cause
    assert failed.document is None
    assert any(
        EXTENSION in diagnostic and transform_id in diagnostic and "failed" in diagnostic
        for diagnostic in partial.provenance.diagnostics
    )


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("type", "conversion"),
        ("same", "provenance"),
        ("action", "provenance"),
        ("parent", "provenance"),
    ],
)
def test_invalid_transform_results_are_operational_errors(catalog_policy, mode, reason):
    class BadResult:
        adapter_id = "test.bad-result"
        config_digest = None

        def transform(self, input, context):
            if mode == "type":
                return object()
            if mode == "same":
                return input.document
            if mode == "action":
                return input.document.replace_xdm(input.document.xdm, action_id="other")
            return PipelineDocument(
                input.document.xdm,
                input.document.format,
                provenance=DocumentProvenance(
                    input.document.provenance.source,
                    action_id=context.action_id,
                ),
            )

    def provider_factory(*, action, record, provider, settings, resource_policy):
        return BadResult()

    program = compile_extensions(
        valid_rules(f'{BIND}<pyx:transform name="render" ref="{REF}"/>'),
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(transforms={PROVIDER_ID: provider_factory}),
    )
    document = pipeline_document('<root version="1"><item>x</item></root>')
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    transform_id = post_id(candidate, "render")
    plan = program.compile_plan(document, dispatch=dispatch)

    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, document)

    error = caught.value
    assert error.action_id == transform_id
    assert isinstance(error.cause, AdapterExecutionError)
    assert error.cause.adapter_id == "pyxsd.nvdl.transform"
    assert error.cause.reason == reason
    partial = error.partial_result
    assert partial.original_document is partial.final_document is document
    assert partial.actions[transform_id].status is ActionStatus.FAILED
    assert partial.actions[transform_id].document is None


def test_factory_policy_refusal_is_operational_and_keeps_partial_evidence(catalog_policy):
    refusal = ResourcePolicyError(
        "fixture policy denied the transform resource",
        remediation=Remediation("Allow the resource in the policy."),
    )

    def provider_factory(*, action, record, provider, settings, resource_policy):
        raise refusal

    program = compile_extensions(
        valid_rules(f'{BIND}<pyx:transform name="render" ref="{REF}"/>'),
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(transforms={PROVIDER_ID: provider_factory}),
    )
    document = pipeline_document('<root version="1"><item>x</item></root>')
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    transform_id = post_id(candidate, "render")
    plan = program.compile_plan(document, dispatch=dispatch)

    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, document)

    error = caught.value
    assert error.action_id == transform_id
    assert error.cause is refusal
    assert error.cause.remediation.summary == "Allow the resource in the policy."
    partial = error.partial_result
    assert partial.original_document is partial.final_document is document
    assert partial.actions[validation_id(candidate)].validity is Validity.VALID
    assert partial.actions[transform_id].status is ActionStatus.FAILED
    assert partial.actions[transform_id].cause is refusal


def test_provider_transform_uses_d6_registry_transport_policy_and_candidate_input(catalog_policy):
    provider_record = catalog_policy.catalog.resolve(CatalogRef.parse(PROVIDER_ID))
    transform_record = catalog_policy.catalog.resolve(CatalogRef.parse(REF))
    assert isinstance(provider_record, ProviderRecord)
    assert isinstance(transform_record, TransformRecord)

    class RecordingAdapter:
        adapter_id = "test.recording-provider"
        config_digest = None

        def __init__(self, record, observations):
            self.record = record
            self.observations = observations

        def transform(self, input, context):
            self.observations.append(("execute", self.record, input, context))
            tree = XdmDocument.parse(BytesIO(b"<rendered/>"))
            return input.document.replace_xdm((tree,), action_id=context.action_id)

    class DemoProvider:
        def __init__(self, observations):
            self.observations = observations
            self.probe_contexts = []
            self.construct_contexts = []

        def probe(self, context):
            self.probe_contexts.append(context)
            return ProviderProbe(
                context.provider_id,
                True,
                frozenset({"render"}),
                "Demo renderer",
                "1.0",
                {},
                None,
            )

        def transform(self, record, *, resources, context):
            self.construct_contexts.append((record, resources, context))
            return RecordingAdapter(record, self.observations)

    observations = []
    provider = DemoProvider(observations)
    registry = ProviderRegistry(
        catalog=catalog_policy.catalog,
        entry_points=lambda: (),
    )
    registry.register(provider_record, lambda: provider)
    factory_arguments = []

    def provider_factory(*, action, record, provider, settings, resource_policy):
        factory_arguments.append((action, record, provider, settings, resource_policy))
        return ProviderTransform(
            registry,
            record,
            execution_context=ProviderExecutionContext(resource_policy=resource_policy),
        )

    program = compile_extensions(
        valid_rules(f'{BIND}<pyx:transform name="render" ref="{REF}"/>'),
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: provider_factory},
        ),
    )
    document = pipeline_document('<root version="1"><item>x</item></root>')
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    binding_id = post_id(candidate, "typed")
    transform_id = post_id(candidate, "render")
    plan = program.compile_plan(document, dispatch=dispatch)

    result = execute_plan(plan, document, resource_policy=catalog_policy)

    [(action, record, provider_arg, settings, policy)] = factory_arguments
    assert action.id == transform_id
    assert action.kind == "transform"
    assert action.values["transform"] == REF
    assert record is transform_record
    assert provider_arg is provider_record
    assert settings == {"label": "rendered"}
    assert policy is catalog_policy
    assert len(provider.probe_contexts) == 1
    assert str(provider.probe_contexts[0].provider_id) == PROVIDER_ID
    [(constructed_record, resources, construct_context)] = provider.construct_contexts
    assert constructed_record is transform_record
    assert resources == {}
    assert construct_context.resource_policy is catalog_policy
    assert construct_context.transport is None
    [(kind, recorded_record, value, context)] = [
        item for item in observations if item[0] == "execute"
    ]
    assert kind == "execute"
    assert recorded_record is transform_record
    assert value.document.tree.root_element.local_name == "root"
    assert value.bindings["typed"] is result.bindings[binding_id]
    assert context.action_id == transform_id
    assert context.resource_policy is catalog_policy
    assert context.provenance is value.document.provenance
    assert result.validity is Validity.VALID
    assert result.original_document is result.final_document is document
    output = result.actions[transform_id].document
    assert output is not None
    assert output.provenance.action_id == transform_id
    assert output.provenance.parents == (document.provenance,)
    assert output.tree.root_element.local_name == "rendered"
    assert any(
        EXTENSION in diagnostic
        and transform_id in diagnostic
        and REF in diagnostic
        and PROVIDER_ID in diagnostic
        for diagnostic in result.provenance.diagnostics
    )


def test_unavailable_d6_provider_is_operational_without_install_or_output(catalog_policy, tmp_path):
    provider_record = catalog_policy.catalog.resolve(CatalogRef.parse(PROVIDER_ID))
    assert isinstance(provider_record, ProviderRecord)
    registry = ProviderRegistry(catalog=catalog_policy.catalog, entry_points=lambda: ())

    def provider_factory(*, action, record, provider, settings, resource_policy):
        return ProviderTransform(
            registry,
            record,
            execution_context=ProviderExecutionContext(resource_policy=resource_policy),
        )

    program = compile_extensions(
        valid_rules(f'{BIND}<pyx:transform name="render" ref="{REF}"/>'),
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={PROVIDER_ID: provider_factory},
        ),
    )
    document = pipeline_document('<root version="1"><item>x</item></root>')
    before_files = set(tmp_path.rglob("*"))
    dispatch = program.dispatch(document)
    (candidate,) = dispatch.candidates
    transform_id = post_id(candidate, "render")
    plan = program.compile_plan(document, dispatch=dispatch)

    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, document)

    error = caught.value
    assert error.action_id == transform_id
    assert isinstance(error.cause, CapabilityUnavailable)
    assert error.remediation is error.cause.remediation
    assert error.cause.capabilities == ("render",)
    assert error.cause.adapter_id == PROVIDER_ID
    assert error.remediation is not None
    assert "not installed" in error.remediation.summary
    partial = error.partial_result
    assert partial.original_document is partial.final_document is document
    assert partial.outputs == {}
    assert partial.actions[transform_id].status is ActionStatus.FAILED
    assert partial.actions[transform_id].document is None
    assert set(tmp_path.rglob("*")) == before_files


def test_strict_mode_rejects_extensions_and_strict_runs_have_no_extension_records(catalog_policy):
    for namespace in (EXTENSION, "https://pyxsd.invalid/nvdl/extension/1.0"):
        with pytest.raises(nvdl.NvdlScriptError) as caught:
            nvdl.compile(
                script(
                    f"<anyNamespace><allow>{BIND}</allow></anyNamespace>",
                    namespace=namespace,
                )
            )
        assert caught.value.code == "nvdl-extension-disabled"

    strict_rules = f'<namespace ns=""><validate><schema>{XSD}</schema></validate></namespace>'
    strict = nvdl.compile(script(strict_rules))
    document = pipeline_document('<root version="1"><item>x</item></root>')
    plan = strict.compile_plan(document)
    assert not any(isinstance(node, (BindNode, TransformNode)) for node in plan.nodes.values())
    result = execute_plan(plan, document)
    assert result.validity is Validity.VALID
    assert result.original_document is result.final_document is document
    assert result.bindings == {}
    assert result.outputs == {}
    assert result.provenance.diagnostics == ()
    assert result.provenance.adapter_ids == ("pyxsd.nvdl.candidate",)
