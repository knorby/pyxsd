"""NVDL post-action plans, candidate scope, and catalog resolution."""

import pytest
from tests.nvdl.test_nvdl_extensions import BIND, REF, script
from tests.nvdl.test_pipeline import XSD_ROOT_ITEM, pipeline_document

from pyxsd import nvdl
from pyxsd.catalog import (
    Catalog,
    CatalogResourcePolicy,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.pipeline import (
    BindNode,
    CallableTransform,
    GateNode,
    GroupNode,
    TransformNode,
    ValidateNode,
    Validity,
)
from pyxsd.pipeline.actions import ActionAdapterRegistry
from pyxsd.pipeline.errors import PlanDefinitionError
from pyxsd.pipeline.executor import execute_plan
from pyxsd.remote import RemoteResourcePolicy

MANIFEST = """
catalog_version = 1
manifest_id = "nvdl/test_extension_compiler/1"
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

[transforms.raw]
revision = "1"
input = "format/xml@1"
output = "format/xml@1"
provider = "provider/renderer@1"
capability = "render"

[aliases]
"transform/default" = "transform/raw@1"
"""


@pytest.fixture
def catalog_policy(tmp_path):
    return load_policy(tmp_path / "catalog.toml", MANIFEST)


def load_policy(manifest, text):
    manifest.write_text(text, encoding="utf-8")
    return CatalogResourcePolicy(
        Catalog.load([FileCatalogSource(manifest)]),
        RemoteResourcePolicy(),
        store=VerifiedResourceStore(ResourceCache(manifest.parent / "cache")),
    )


def provider(*, action, **kwargs):
    def run(value):
        return value.document.replace_xdm(value.document.xdm, action_id=action.id)

    return CallableTransform(run)


def compile_extensions(content, **kwargs):
    return nvdl.compile(script(content), extensions=nvdl.NvdlExtensions.BIND_TRANSFORM, **kwargs)


def test_plan_keeps_post_actions_local_to_their_own_validation(catalog_policy):
    def validate(content):
        return f"<validate><schema>{XSD_ROOT_ITEM}</schema>{content}</validate>"

    def rules(post):
        return (
            '<namespace ns="">'
            + validate(post)
            + validate("")
            + '</namespace><namespace ns="urn:two"><reject/></namespace>'
        )

    program = compile_extensions(
        rules(
            f'{BIND}<pyx:transform name="render" ref="{REF}"/>'
            '<pyx:transform name="raw" ref="catalog:demo/transform/raw@1" require-valid="false"/>'
        ),
        catalog=catalog_policy.catalog,
        resource_store=catalog_policy.store,
        resource_policy=catalog_policy.policy,
        actions=ActionAdapterRegistry(
            transforms={"catalog:demo/provider/renderer@1": provider},
        ),
    )
    strict = nvdl.compile(script(rules("")))
    document = pipeline_document('<root><item/><x xmlns="urn:two"/></root>')
    dispatch, ordinary = program.dispatch(document), strict.dispatch(document)
    assert [
        (c.candidate_id, c.action_id, c.section_id, c.structural_digest)
        for c in dispatch.candidates
    ] == [
        (c.candidate_id, c.action_id, c.section_id, c.structural_digest)
        for c in ordinary.candidates
    ]
    plan = program.compile_plan(document, dispatch=dispatch)
    candidate, *others = dispatch.candidates
    validation = f"nvdl/{candidate.candidate_id}"
    assert {n.id for n in plan.nodes.values() if isinstance(n, ValidateNode)} == {
        f"nvdl/{c.candidate_id}" for c in dispatch.candidates
    }
    binds = [n for n in plan.nodes.values() if isinstance(n, BindNode)]
    assert len(binds) == 1
    binding = binds[0]
    assert binding.source == validation
    assert binding.adapter.candidate is candidate
    assert binding.adapter.declaration.name == "typed"
    (gate,) = (n for n in plan.nodes.values() if isinstance(n, GateNode))
    assert gate.action == validation
    assert binding.gates == (gate.id,)
    transforms = {
        n.adapter.resolved.declaration.name: n
        for n in plan.nodes.values()
        if isinstance(n, TransformNode)
    }
    assert set(transforms) == {"render", "raw"}
    assert transforms["render"].gates == (gate.id,)
    assert transforms["render"].bindings == (binding.id,)
    assert transforms["raw"].gates == transforms["raw"].bindings == ()
    for transform in transforms.values():
        assert transform.adapter.candidate is candidate
        assert transform.adapter.resolved.factory is provider
        assert str(transform.adapter.resolved.provider.id) == "catalog:demo/provider/renderer@1"
    assert str(transforms["render"].adapter.resolved.record.id) == REF
    terminal = plan.nodes[plan.terminal]
    assert isinstance(terminal, GroupNode)
    local, *siblings = terminal.children
    assert siblings == [f"nvdl/{c.candidate_id}" for c in others]
    assert plan.nodes[local].children == (validation,)
    assert set(plan.nodes[local]._post_actions) == {
        binding.id,
        gate.id,
        *(n.id for n in transforms.values()),
    }
    assert {n.kind for n in plan.nodes.values()} == {
        "group",
        "validate",
        "gate",
        "bind",
        "transform",
    }
    assert program.compile_plan(document).identity == plan.identity
    result = execute_plan(plan, document)
    strict_result = execute_plan(strict.compile_plan(document, dispatch=ordinary), document)
    assert result.validity is Validity.INVALID
    assert result.original_document is result.final_document is document
    for c in dispatch.candidates:
        node_id = f"nvdl/{c.candidate_id}"
        assert result.actions[node_id].validity is strict_result.actions[node_id].validity
        assert result.actions[node_id].report == strict_result.actions[node_id].report


def test_ungated_transform_only_plan_has_no_gate(catalog_policy):
    program = compile_extensions(
        '<anyNamespace><reject><pyx:transform name="raw" '
        'ref="catalog:demo/transform/default" require-valid="false"/></reject></anyNamespace>',
        resource_policy=catalog_policy,
        actions=ActionAdapterRegistry(
            transforms={"catalog:demo/provider/renderer@1": provider},
        ),
    )
    document = pipeline_document("<root/>")
    plan = program.compile_plan(document)
    (transform,) = (n for n in plan.nodes.values() if isinstance(n, TransformNode))
    group = plan.nodes[plan.nodes[plan.terminal].children[0]]
    assert group.children == (f"nvdl/{program.dispatch(document).candidates[0].candidate_id}",)
    assert group._post_actions == (transform.id,)
    assert transform.gates == ()
    assert str(transform.adapter.resolved.record.id) == "catalog:demo/transform/raw@1"
    assert not any(isinstance(n, GateNode) for n in plan.nodes.values())


def test_binding_without_transform_is_a_candidate_local_post_action():
    program = compile_extensions(f"<anyNamespace><reject>{BIND}</reject></anyNamespace>")
    document = pipeline_document("<root/>")
    plan = program.compile_plan(document)
    (binding,) = (n for n in plan.nodes.values() if isinstance(n, BindNode))
    (gate,) = (n for n in plan.nodes.values() if isinstance(n, GateNode))
    assert binding.source == gate.action
    assert binding.gates == (gate.id,)
    assert execute_plan(plan, document).validity is Validity.INVALID


def test_result_action_extensions_do_not_create_candidates():
    program = compile_extensions(f"<anyNamespace><attach>{BIND}</attach></anyNamespace>")
    document = pipeline_document("<root/>")
    assert not program.dispatch(document).candidates
    plan = program.compile_plan(document)
    assert tuple(plan.nodes) == ("nvdl/no-duties",)


@pytest.mark.parametrize(
    ("ref", "with_catalog", "with_provider", "error"),
    [
        (REF, False, False, "requires a catalog"),
        ("catalog:demo/transform/missing@1", True, False, "cannot resolve"),
        (REF, True, False, "unknown transform provider"),
        (REF, True, True, "missing candidate binding 'typed'"),
    ],
)
def test_transform_resolution_errors_are_operational(
    catalog_policy, ref, with_catalog, with_provider, error
):
    kwargs = {}
    if with_catalog:
        kwargs["resource_policy"] = catalog_policy
    if with_provider:
        kwargs["actions"] = ActionAdapterRegistry(
            transforms={"catalog:demo/provider/renderer@1": provider}
        )
    content = (
        f"<anyNamespace><allow>{BIND}</allow>"
        f'<allow><pyx:transform name="x" ref="{ref}"/></allow></anyNamespace>'
    )
    with pytest.raises(PlanDefinitionError, match=error):
        compile_extensions(content, **kwargs)


def test_extensions_affect_plan_identity_but_not_candidate_identity():
    def compile_name(name):
        return compile_extensions(
            f'<anyNamespace><allow><pyx:bind name="{name}" adapter="auto"/></allow></anyNamespace>'
        )

    document = pipeline_document("<root/>")
    first = compile_name("first")
    second = compile_name("second")
    assert first.identity != second.identity
    assert (
        first.dispatch(document).candidates[0].candidate_id
        == second.dispatch(document).candidates[0].candidate_id
    )
    assert first.compile_plan(document).identity != second.compile_plan(document).identity


def test_program_and_plan_identity_include_resolved_catalog_configuration(tmp_path, catalog_policy):
    shifted = load_policy(
        tmp_path / "changed.toml",
        MANIFEST.replace(
            'capability = "render"\n\n[aliases]',
            'capability = "render"\nsettings = {mode = "alt"}\n\n[aliases]',
        ),
    )
    rules = (
        '<anyNamespace><allow><pyx:transform name="render" '
        'ref="catalog:demo/transform/default"/></allow></anyNamespace>'
    )
    registry = ActionAdapterRegistry(transforms={"catalog:demo/provider/renderer@1": provider})
    before = compile_extensions(rules, resource_policy=catalog_policy, actions=registry)
    after = compile_extensions(rules, resource_policy=shifted, actions=registry)
    document = pipeline_document("<root/>")
    assert before.identity != after.identity
    assert before.compile_plan(document).identity != after.compile_plan(document).identity
