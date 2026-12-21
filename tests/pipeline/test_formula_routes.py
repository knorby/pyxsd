"""Formula selections execute the declared chain under verified setup."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tests.catalog.test_formula_records import BASE, DIRECT, FIXTURES, FORMULA, ref
from tests.test_remote_policy import FakeTransport, Resolver, response

from pyxsd import pipeline_cli
from pyxsd.associations import AssociationCompiler, AssociationSettings, HintMode
from pyxsd.catalog import (
    Catalog,
    CatalogDefinitionError,
    CatalogResourcePolicy,
    FetchMode,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.pipeline import (
    DocumentProvenance,
    FileDestination,
    FormatRef,
    GateNode,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    PipelineResource,
    Remediation,
    ResourceBag,
    RoutePreferences,
    RunProvenance,
    SourceRef,
    TransformNode,
    ValidateNode,
)
from pyxsd.pipeline.presentation import RunProvenanceDTO
from pyxsd.pipeline.routes import RoutePlanningError
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm.nodes import XdmDocument

BAR = ref("format", "bar-xml")
FOO = ref("format", "foo")
STYLE = ref("resource", "stylesheet")
DIRECT_STEP = ref("transform", "bar-to-foo-direct")
ALTERNATE = ref("implementation", "alternate")
ALT_STEP = ref("transform", "alternate")
ENABLE_CLI = "PYXSD_TEST_FORMULA_CLI"
ENABLE_ALT = "PYXSD_TEST_FORMULA_ALTERNATE"
XML = '<bar xmlns="urn:demo:bar"><id>one</id><value>2</value></bar>'
ASSET = b"formula asset"
SOURCE = FormatRef("application/xml", catalog_id=BAR, representation="xdm-document")
TARGET = FormatRef("application/vnd.demo.foo+xml", catalog_id=FOO, representation="xdm-document")
Calls = list[tuple[str, str | None, dict[str, bytes]]]

CATALOG = (
    BASE.replace('"requirement/direct-python@1"]', "]")
    .replace('"requirement/direct-cli@1"]', '"requirement/cli-enabled@1"]')
    .replace(
        'stylesheet = "resource/stylesheet@1"\n\n[implementations',
        'asset = "resource/asset@1"\nstylesheet = "resource/stylesheet@1"\n\n[implementations',
    )
    + f"""
[resources.asset]
revision = "1"
path = "asset.txt"
sha256 = "{sha256(ASSET).hexdigest()}"
media_type = "text/plain"

[requirements.cli-enabled]
revision = "1"
layer = "non-python"
kind = "service"
requires = {{ configuration_key = "{ENABLE_CLI}" }}
setup = {{ summary = "Configure the CLI fixture." }}

[requirements.alternate-enabled]
revision = "1"
layer = "non-python"
kind = "service"
requires = {{ configuration_key = "{ENABLE_ALT}" }}
setup = {{ summary = "Configure the alternate fixture." }}

[transforms.alternate]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"

[implementations.alternate]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["transform/alternate@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [{{transport = "in-process", requirements = ["requirement/alternate-enabled@1"]}}]
"""
)


class Converter:
    adapter_id = "test.foo"

    def __init__(self, calls: Calls, *, fail=False, in_process=True):
        self.calls = calls
        self.fail = fail
        self.in_process = in_process
        self.available = True

    def probe(self, context):
        return ProviderProbe(
            context.provider_id,
            self.available,
            frozenset({"convert", "render"}),
            "test",
            "1",
            {},
            None if self.available else Remediation("Restore the fixture provider."),
        )

    def supports_transport(self, transport, policy):
        return transport == "cli" or (transport == "in-process" and self.in_process)

    def transform(self, record, *, resources, context):
        self.calls.append(
            (
                str(record.id),
                context.transport,
                {name: view.read_bytes() for name, view in resources.items()},
            )
        )
        if self.fail:
            raise RuntimeError("conversion failed")
        return SimpleNamespace(
            adapter_id=self.adapter_id,
            transform=lambda input, run: self.transform_document(input, run, context.output_format),
        )

    def transform_document(self, input, context, output_format):
        return input.document.replace_xdm(
            (XdmDocument.parse(b"<foo/>"),),
            action_id=context.action_id,
            format=output_format,
        )


def formula_files():
    return {
        "catalog.toml": CATALOG,
        "input.xml": XML,
        "bar.xsd": (FIXTURES / "bar.xsd").read_text(),
        "bar-to-foo.xsl": (FIXTURES / "bar-to-foo.xsl").read_text(),
        "asset.txt": ASSET.decode(),
    }


def registry(catalog, adapter):
    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    providers.register(catalog.get(ref("provider", "demo")), lambda: adapter)
    return providers


@pytest.fixture
def scene(tmp_path, monkeypatch):
    monkeypatch.delenv(ENABLE_ALT, raising=False)
    monkeypatch.delenv(ENABLE_CLI, raising=False)
    for name, text in formula_files().items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    calls: Calls = []
    converter = Converter(calls)
    providers = registry(catalog, converter)
    pipeline = Pipeline(catalog=catalog, providers=providers)
    document = PipelineDocument(
        (XdmDocument.parse(XML.encode()),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef("input.xml", sha256=sha256(XML.encode()).hexdigest())
        ),
    )
    return SimpleNamespace(
        pipeline=pipeline,
        document=document,
        catalog=catalog,
        providers=providers,
        converter=converter,
        calls=calls,
        source=SOURCE,
        target=TARGET,
    )


def routes(scene, **kwargs):
    return scene.pipeline.routes(scene.document, scene.target, source=scene.source, **kwargs)


def exact_candidate(scene, document, profile, transforms=(DIRECT_STEP,)):
    return scene.pipeline._planner_required().exact(
        transforms, source=SOURCE, document=document, profile=profile
    )


def invalid_document(scene):
    return PipelineDocument(
        (XdmDocument.parse(XML.replace(">2<", ">invalid<").encode()),),
        SOURCE,
        provenance=scene.document.provenance,
    )


RUNNER_IMPLEMENTATION = ref("implementation", "bar-to-foo-runner")
RUNNER_CATALOG = (
    CATALOG
    + """
[implementations.bar-to-foo-runner]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["transform/alternate@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [
  { transport = "runner" },
  { transport = "in-process" },
]
"""
)


class RunnerConverter(Converter):
    def __init__(self, calls, *, installed):
        super().__init__(calls, in_process=installed)
        self.installed = installed

    @staticmethod
    def _runner_ready(context):
        return context is not None and context.paths.get("runner") == "configured"

    def probe(self, context):
        ready = self.installed or self._runner_ready(context)
        return ProviderProbe(
            context.provider_id,
            ready,
            frozenset({"convert", "render"}),
            "test",
            "1",
            {},
            None if ready else Remediation("Configure the prepared runner."),
        )

    def supports_transport(self, transport, policy, context=None):
        if transport == "runner":
            return self._runner_ready(context)
        if transport == "in-process":
            return self.installed
        return False


def load_manifest(scene, tmp_path, text):
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(text, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    scene.pipeline = Pipeline(catalog=catalog, providers=registry(catalog, scene.converter))
    return catalog


@pytest.mark.parametrize("reconstruct", [False, True])
def test_cli_formula_association_hints_never_fetch(tmp_path, monkeypatch, capsys, reconstruct):
    for name, text in formula_files().items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    calls: Calls = []
    monkeypatch.setattr(
        pipeline_cli,
        "_make_provider_registry",
        lambda catalog, _: registry(catalog, Converter(calls)),
    )
    fetched = []

    def reject_fetch(self, source, **kwargs):
        fetched.append(source)
        raise ResourcePolicyError("fixture transport was reached")

    monkeypatch.setattr(RemoteResourcePolicy, "_fetch", reject_fetch)
    document = tmp_path / "input.xml"
    common = [
        str(document),
        "--catalog",
        str(tmp_path / "catalog.toml"),
        "--format",
        BAR,
        "--to",
        FOO,
        "--base-uri",
        "https://example.invalid/input.xml",
        "--allow-network",
        "--json",
    ]
    filtered = ["pipeline", "routes", *common, "--formula", FORMULA, "--implementation", DIRECT]
    command = filtered
    if reconstruct:
        assert pipeline_cli.main(filtered) == 0
        (candidate,) = json.loads(capsys.readouterr().out)["available"]
        command = [
            "pipeline",
            "run",
            *common,
            "--route",
            candidate["id"],
            "--output",
            f"out={tmp_path / 'foo.xml'}",
        ]
    document.write_text(
        '<?xml-model href="https://example.invalid/bar.xsd" '
        'schematypens="http://www.w3.org/2001/XMLSchema"?>' + XML,
        encoding="utf-8",
    )
    assert pipeline_cli.main([*command, "--hints", "additive"]) == 3
    assert fetched == [] and calls == []
    assert "not a catalog resource" in json.loads(capsys.readouterr().err)["error"]["message"]


@pytest.mark.parametrize("conflict", [True, False])
def test_formula_named_resource_cannot_be_rebound_by_transform(scene, tmp_path, conflict):
    settings = 'settings = { require_valid = true, fidelity = "lossless", stylesheet = '
    target = "bar-xsd" if conflict else "stylesheet"
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            settings + f'"resource/{target}@1" }}',
        ),
    )
    if conflict:
        with pytest.raises(
            CatalogDefinitionError, match="conflicts with formula input 'stylesheet'"
        ):
            routes(scene, formula=FORMULA, implementation=DIRECT)
        assert not scene.calls
    else:
        (selected,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
        result = scene.pipeline.run_route(selected, scene.document)
        assert scene.calls[0][2]["stylesheet"] == (FIXTURES / "bar-to-foo.xsl").read_bytes()
        evidence = [item for item in result.provenance.formula_resources if item[0] == "stylesheet"]
        assert len(evidence) == 1 and evidence[0][1] == STYLE


LEADING_PROFILE = (
    CATALOG.replace('profile = "profile/bar-profile@1"\n', "").replace(
        'steps = ["transform/alternate@1"]',
        'steps = ["implementation/prepare@1", "transform/alternate@1"]',
    )
    + """
[transforms.prepare]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-xml@1"
provider = "provider/demo@1"
capability = "convert"
settings = { require_valid = false }

[formulas.prepare]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-xml@1"
profile = "profile/bar-profile@1"

[implementations.prepare]
revision = "1"
formula = "formula/prepare@1"
steps = ["transform/prepare@1"]
modes = [{transport = "cli"}]
"""
)


@pytest.mark.parametrize("with_profile", [False, True])
def test_leading_nested_profile_gates_the_first_transform(
    scene, tmp_path, monkeypatch, with_profile
):
    catalog = load_manifest(scene, tmp_path, LEADING_PROFILE)
    monkeypatch.setenv(ENABLE_ALT, "yes")
    scene.document = PipelineDocument(
        (XdmDocument.parse(XML.replace(">2<", ">invalid<").encode()),),
        SOURCE,
        provenance=scene.document.provenance,
    )
    profile = catalog.get(ref("profile", "bar-profile")) if with_profile else None
    (selected,) = routes(
        scene, formula=FORMULA, implementation=ALTERNATE, profile=profile
    ).available
    assert scene.pipeline.run_route(selected, scene.document).validity.value == "invalid"
    assert not scene.calls


def test_intermediate_profile_cannot_validate_the_original_document(scene, tmp_path):
    catalog = load_manifest(
        scene,
        tmp_path,
        LEADING_PROFILE.replace(
            'steps = ["implementation/prepare@1", "transform/alternate@1"]',
            'steps = ["transform/prepare@1", "implementation/prepare@1", "transform/alternate@1"]',
        ),
    )
    (blocked,) = routes(
        scene,
        formula=FORMULA,
        implementation=ALTERNATE,
        profile=catalog.get(ref("profile", "bar-profile")),
    ).blocked
    assert any("run the nested formula separately" in item.summary for item in blocked.remediation)
    with pytest.raises(RoutePlanningError, match="requires profile"):
        scene.pipeline.run_route(blocked, scene.document)
    assert not scene.calls


def test_named_validation_already_selected_by_input_gates_runs_once(scene, tmp_path):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = "check-bar" }',
        ),
    )
    (candidate,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
    assert len(candidate.gates) == 1
    assert scene.pipeline.run_route(candidate, scene.document).validity.value == "valid"
    assert len(scene.calls) == 1


PROFILE_BIND = '{ id = "bind-bar", kind = "bind", from = "check-bar", name = "bar" },'


@pytest.mark.parametrize("require_valid", ["true", "false", '"check-bar"'])
def test_trailing_profile_gate_replaces_implicit_formula_input_gates(
    scene, tmp_path, require_valid
):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/bar-schema@1" },
  { id = "unselected", kind = "validate", schema = "schema/bar-schema@1" },
  { id = "ready", kind = "gate", require = ["other-check", "check-bar"] },
  { id = "extra", kind = "gate", require = ["check-bar"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            f'settings = {{ stylesheet = "resource/stylesheet@1", require_valid = {require_valid} }}',
        ),
    )
    (candidate,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
    transform = candidate.plan.nodes[candidate.plan.terminal]
    assert isinstance(transform, TransformNode)
    assert transform.gates == candidate.gates == ("ready", "ready.2")
    assert [
        (node.id, node.action)
        for node in candidate.plan.nodes.values()
        if isinstance(node, GateNode)
    ] == [("ready", "other-check"), ("ready.2", "check-bar")]
    assert [
        node.id for node in candidate.plan.nodes.values() if isinstance(node, ValidateNode)
    ] == ["check-bar", "other-check"]
    result = scene.pipeline.run_route(candidate, scene.document)
    assert result.validity.value == "valid"
    assert len(result.native_reports["check-bar"]) == 1
    assert len(scene.calls) == 1


def test_explicit_transform_gate_blocks_beside_trailing_profile_gate(scene, tmp_path):
    schema = (tmp_path / "bar.xsd").read_bytes().replace(b"xs:decimal", b"xs:boolean")
    (tmp_path / "other.xsd").write_bytes(schema)
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/other@1" },
  { id = "ready", kind = "gate", require = ["check-bar"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = "other-check" }',
        )
        + f"""
[resources.other]
revision = "1"
path = "other.xsd"
sha256 = "{sha256(schema).hexdigest()}"
media_type = "application/xml"

[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/other@1"
""",
    )
    (candidate,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
    transform = candidate.plan.nodes[candidate.plan.terminal]
    assert isinstance(transform, TransformNode)
    assert transform.gates == candidate.gates == ("ready", "route.transform.0.gate.other-check")
    assert [
        node.action for node in candidate.plan.nodes.values() if isinstance(node, GateNode)
    ] == ["check-bar", "other-check"]
    result = scene.pipeline.run_route(candidate, scene.document)
    assert result.validity.value == "invalid"
    assert result.actions["check-bar"].validity.value == "valid"
    assert result.actions["other-check"].validity.value == "invalid"
    assert result.actions[transform.id].status.value == "blocked"
    assert not scene.calls


def test_trailing_profile_gate_can_reference_a_group_and_an_independent_validation(scene, tmp_path):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            """
  { id = "checks", kind = "group", actions = [
    { id = "nested", kind = "validate", schema = "schema/bar-schema@1" },
  ] },
  { id = "ready.2", kind = "validate", schema = "schema/bar-schema@1" },
  { id = "ready", kind = "gate", require = ["checks", "ready.2"] },""",
        )
        .replace('required_bindings = ["bar"]\n', "")
        .replace('bindings = ["bar"]\n', ""),
    )
    (candidate,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
    assert candidate.gates == ("ready", "_ready.2")
    assert [candidate.plan.nodes[gate].action for gate in candidate.gates] == [
        "checks",
        "ready.2",
    ]
    assert scene.pipeline.run_route(candidate, scene.document).validity.value == "valid"


@pytest.mark.parametrize(
    ("require", "message"),
    [
        ('["absent"]', "available validation or group"),
        ('["bind-bar"]', "available validation or group"),
        ('["nested"]', "available validation or group"),
        ("[]", "at least one name"),
    ],
)
def test_trailing_profile_gate_rejects_invalid_requirements(scene, tmp_path, require, message):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + f"""
  {{ id = "checks", kind = "group", actions = [
    {{ id = "nested", kind = "validate", schema = "schema/bar-schema@1" }},
  ] }},
  {{ id = "ready", kind = "gate", require = {require} }},""",
        ),
    )
    with pytest.raises(RoutePlanningError, match=message):
        routes(scene, formula=FORMULA, implementation=DIRECT)
    assert not scene.calls


@pytest.mark.parametrize("gate_id", ["ready", "association-0001"])
def test_trailing_profile_gate_does_not_share_id_with_an_association(scene, tmp_path, gate_id):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND + f'\n  {{ id = "{gate_id}", kind = "gate", require = ["check-bar"] }},',
        ),
    )
    xml = (
        '<?xml-model href="bar.xsd" schematypens="http://www.w3.org/2001/XMLSchema"?>' + XML
    ).encode()
    scene.document = PipelineDocument(
        (XdmDocument.parse(xml),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef(str(tmp_path / "input.xml"), base_uri=(tmp_path / "input.xml").as_uri())
        ),
    )
    program = AssociationCompiler(resource_policy=RemoteResourcePolicy()).compile(
        scene.document, settings=AssociationSettings(hints=HintMode.DOCUMENT)
    )
    assert [validation.id for validation in program.validations] == ["association-0001"]

    if gate_id == "association-0001":
        with pytest.raises(
            RoutePlanningError, match=r"association-0001.*collides with the profile"
        ):
            routes(scene, formula=FORMULA, implementation=DIRECT, association_program=program)
    else:
        (candidate,) = routes(
            scene, formula=FORMULA, implementation=DIRECT, association_program=program
        ).available
        assert candidate.gates == ("ready",)
        assert "association-0001" not in candidate.plan.nodes


FOO_COPY = ref("transform", "foo-copy")


def test_exact_chain_trailing_profile_gate_blocks_even_with_require_valid_false(scene, tmp_path):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/bar-schema@1" },
  { id = "ready", kind = "gate", require = ["check-bar", "other-check"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = false }',
        ),
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready", "ready.2")
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode) and first.gates == ("ready", "ready.2")
    assert [candidate.plan.nodes[gate].action for gate in candidate.gates] == [
        "check-bar",
        "other-check",
    ]
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(result.native_reports["check-bar"]) == 1
    assert len(result.native_reports["other-check"]) == 1
    assert len(scene.calls) == 1

    invalid = invalid_document(scene)
    blocked_candidate = exact_candidate(scene, invalid, profile)
    assert blocked_candidate.gates == ("ready", "ready.2")
    blocked = scene.pipeline.run_transforms(invalid, (DIRECT_STEP,), source=SOURCE, profile=profile)
    assert blocked.validity.value == "invalid"
    assert blocked.actions["route.transform.0"].status.value == "blocked"
    assert blocked.actions["check-bar"].validity.value == "invalid"
    assert blocked.actions["other-check"].validity.value == "invalid"
    assert len(blocked.native_reports["check-bar"]) == 1
    assert len(blocked.native_reports["other-check"]) == 1
    assert len(scene.calls) == 1


def test_exact_chain_trailing_profile_gate_can_name_an_optional_view(scene, tmp_path):
    schema = (tmp_path / "bar.xsd").read_bytes().replace(b"xs:decimal", b"xs:boolean")
    (tmp_path / "other.xsd").write_bytes(schema)
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/other@1", required = false },
  { id = "ready", kind = "gate", require = ["other-check"] },""",
        )
        + f"""
[resources.other]
revision = "1"
path = "other.xsd"
sha256 = "{sha256(schema).hexdigest()}"
media_type = "application/xml"

[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/other@1"
""",
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready",)
    assert candidate.plan.nodes["ready"].action == "other-check"
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode) and first.gates == ("ready",)
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "invalid"
    assert result.actions["other-check"].validity.value == "invalid"
    assert result.actions["route.transform.0"].status.value == "blocked"
    assert len(result.native_reports["other-check"]) == 1
    assert not scene.calls


def test_exact_chain_trailing_profile_gate_can_target_a_group(scene, tmp_path):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            """
  { id = "checks", kind = "group", actions = [
    { id = "nested", kind = "validate", schema = "schema/bar-schema@1" },
  ] },
  { id = "ready", kind = "gate", require = ["checks"] },""",
        )
        .replace('required_bindings = ["bar"]\n', "")
        .replace('bindings = ["bar"]\n', ""),
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready",)
    assert candidate.plan.nodes["ready"].action == "checks"
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(scene.calls) == 1


def test_exact_chain_explicit_gate_coexists_with_trailing_profile_gate(scene, tmp_path):
    schema = (tmp_path / "bar.xsd").read_bytes().replace(b"xs:decimal", b"xs:boolean")
    (tmp_path / "other.xsd").write_bytes(schema)
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/other@1" },
  { id = "ready", kind = "gate", require = ["check-bar"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = "other-check" }',
        )
        + f"""
[resources.other]
revision = "1"
path = "other.xsd"
sha256 = "{sha256(schema).hexdigest()}"
media_type = "application/xml"

[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/other@1"
""",
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready", "route.transform.0.gate.other-check")
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode)
    assert first.gates == ("ready", "route.transform.0.gate.other-check")
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "invalid"
    assert result.actions["check-bar"].validity.value == "valid"
    assert result.actions["other-check"].validity.value == "invalid"
    assert result.actions["route.transform.0"].status.value == "blocked"
    assert not scene.calls


def test_exact_chain_explicit_gate_dedupes_against_trailing_profile_gate(scene, tmp_path):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "ready", kind = "gate", require = ["check-bar"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = "check-bar" }',
        ),
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready",)
    assert candidate.plan.nodes["ready"].action == "check-bar"
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(result.native_reports["check-bar"]) == 1
    assert len(scene.calls) == 1


def test_exact_chain_trailing_profile_gate_applies_only_to_input_step(scene, tmp_path):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "ready", kind = "gate", require = ["check-bar"] },""",
        )
        + """
[transforms.foo-copy]
revision = "1"
input = "format/foo@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
settings = { require_valid = false }
""",
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    transforms = (DIRECT_STEP, FOO_COPY)
    candidate = exact_candidate(scene, scene.document, profile, transforms)
    assert candidate.gates == ("ready",)
    first = candidate.plan.nodes["route.transform.0"]
    second = candidate.plan.nodes["route.transform.1"]
    assert isinstance(first, TransformNode) and first.gates == ("ready",)
    assert isinstance(second, TransformNode) and second.gates == ()
    result = scene.pipeline.run_transforms(
        scene.document, transforms, source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(scene.calls) == 2


def test_exact_chain_without_trailing_profile_gate_keeps_require_valid_false(scene, tmp_path):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = false }',
        ),
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ()
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode) and first.gates == ()
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(scene.calls) == 1


def test_formula_route_accepts_an_inspection_program_with_the_input_profile(scene):
    (selected,) = routes(
        scene,
        formula=FORMULA,
        implementation=DIRECT,
        association_settings=AssociationSettings(hints=HintMode.INSPECT),
    ).available
    assert scene.pipeline.run_route(selected, scene.document).validity.value == "valid"
    assert len(scene.calls) == 1


def test_stylesheet_setting_must_resolve_to_a_resource(scene, tmp_path):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "format/foo@1" }',
        ),
    )
    with pytest.raises(CatalogDefinitionError, match="setting 'stylesheet' must name a resource"):
        routes(scene, formula=FORMULA, implementation=DIRECT)
    assert not scene.calls


def test_formula_listing_refuses_incompatible_ports(scene):
    with pytest.raises(RoutePlanningError, match="does not connect the selected source and target"):
        scene.pipeline.routes(scene.document, SOURCE, source=SOURCE, formula=FORMULA)


def test_formula_rejects_policy_for_another_catalog(scene, tmp_path):
    other = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    store = scene.pipeline._catalog_policy().store
    scene.pipeline = Pipeline(
        catalog=scene.catalog,
        providers=scene.providers,
        resource_policy=CatalogResourcePolicy(other, RemoteResourcePolicy(), store=store),
    )
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    assert "belonging to the selected catalog" in blocked.remediation[0].summary
    assert not scene.calls


def test_formula_rejects_policy_bytes_that_disagree_with_pin(scene):
    class DifferentCatalogBytes(CatalogResourcePolicy):
        def read(self, source, *, base, purpose):
            if source == ref("resource", "asset"):
                return ResourceData(source, b"replacement bytes")
            return super().read(source, base=base, purpose=purpose)

    store = scene.pipeline._catalog_policy().store
    scene.pipeline = Pipeline(
        catalog=scene.catalog,
        providers=scene.providers,
        resource_policy=DifferentCatalogBytes(scene.catalog, RemoteResourcePolicy(), store=store),
    )
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    assert "policy bytes differ from the verified resource" in blocked.remediation[0].summary
    assert not scene.calls


def test_formula_checks_profile_schema_without_a_shared_requirement(scene, tmp_path):
    load_manifest(scene, tmp_path, CATALOG.replace('requirements = ["requirement/bar-data@1"]', ""))
    (tmp_path / "bar.xsd").unlink()
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    assert ref("resource", "bar-xsd") in blocked.remediation[0].summary
    assert not scene.calls


@pytest.mark.parametrize("method", ["probe", "supports_transport"])
def test_formula_surfaces_provider_probe_errors_as_blocked(scene, monkeypatch, method):
    def fail(*args):
        raise ValueError("broken fixture probe")

    monkeypatch.setattr(scene.converter, method, fail)
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    assert any("broken fixture probe" in item.summary for item in blocked.remediation)
    assert not scene.calls


@pytest.mark.parametrize("name", ["bin/demo-direct", "demo-direct"])
def test_clean_formula_never_probes_declared_executables(scene, tmp_path, name):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace('executable = "demo-direct"', f'executable = "{name}"').replace(
            'requirements = ["requirement/bar-data@1"]',
            'requirements = ["requirement/bar-data@1", "requirement/direct-cli@1"]',
        ),
    )
    scene.pipeline = Pipeline(
        catalog=catalog, providers=registry(catalog, scene.converter), _trusted_formula_probes=False
    )
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    reason = "not a path" if "/" in name else "requires trusted-local execution"
    assert any(reason in item.summary for item in blocked.remediation)
    assert not scene.calls


def test_clean_formula_reports_an_external_mode_that_can_be_checked_after_handoff(
    scene, monkeypatch
):
    scene.pipeline = Pipeline(
        catalog=scene.catalog, providers=scene.providers, _trusted_formula_probes=False
    )
    scene.converter.in_process = False
    monkeypatch.setenv(ENABLE_CLI, "yes")
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    with pytest.raises(RoutePlanningError, match="cli requires trusted-local") as error:
        scene.pipeline.run_route(blocked, scene.document)
    assert error.value._requires_trusted
    assert not scene.calls


def test_clean_formula_defers_a_trusted_requirement_on_an_in_process_mode(scene, tmp_path):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            '{ transport = "in-process", requirements = [] }',
            '{ transport = "in-process", requirements = ["requirement/direct-cli@1"] }',
        ),
    )
    scene.pipeline = Pipeline(
        catalog=catalog, providers=registry(catalog, scene.converter), _trusted_formula_probes=False
    )
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    with pytest.raises(
        RoutePlanningError, match=r"requirement/direct-cli@1.*requires trusted-local"
    ) as error:
        scene.pipeline.run_route(blocked, scene.document)
    assert error.value._requires_trusted
    assert not scene.calls


def test_formula_result_boundaries_refuse_resource_entries_without_a_digest():
    evidence = cast(Any, (("asset", ref("resource", "asset")),))
    with pytest.raises(TypeError, match="resource ID, digest"):
        RunProvenance("plan", (), (), (), formula_resources=evidence)
    with pytest.raises(TypeError, match="resource ID, digest"):
        RunProvenanceDTO("plan", formula_resources=evidence)


def test_two_formula_implementations_are_explicit_choices(scene, monkeypatch):
    listed = routes(scene, formula=FORMULA)
    (direct,) = listed.available
    (alternate,) = listed.blocked
    assert direct.implementation_id == DIRECT
    assert alternate.implementation_id == ALTERNATE
    assert "Configure the alternate fixture." in alternate.remediation[0].summary
    assert not scene.calls

    monkeypatch.setenv(ENABLE_ALT, "yes")
    for implementation, step in ((DIRECT, DIRECT_STEP), (ALTERNATE, ALT_STEP)):
        (selected,) = routes(scene, formula=FORMULA, implementation=implementation).available
        result = scene.pipeline.run_route(selected, scene.document)
        assert result.provenance.formula_id == FORMULA
        assert result.provenance.implementation_id == implementation
        assert result.provenance.transform_ids == (step,)
        assert result.provenance.transport == "in-process"
        assert ("asset", ref("resource", "asset"), sha256(ASSET).hexdigest()) in (
            result.provenance.formula_resources
        )
        assert scene.calls[-1][0:2] == (step, "in-process")
        assert scene.calls[-1][2]["asset"] == ASSET
    assert alternate.id == selected.id


def test_requirements_and_policy_are_checked_again_before_conversion(scene, tmp_path):
    (selected,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
    (tmp_path / "asset.txt").write_bytes(b"changed")
    output = tmp_path / "never-written.xml"
    with pytest.raises(RoutePlanningError, match="asset") as error:
        scene.pipeline.run_route(
            selected, scene.document, destinations={"out": FileDestination(output)}
        )
    assert error.value.code == "route-blocked"
    assert not scene.calls and not output.exists()


def test_formula_respects_a_policy_denial_even_for_local_pinned_content(scene):
    class DenyAsset(RemoteResourcePolicy):
        def read(self, source, *, base, purpose):
            if source.endswith("/asset.txt"):
                raise ResourcePolicyError("fixture policy denied asset")
            return super().read(source, base=base, purpose=purpose)

    scene.pipeline = Pipeline(
        catalog=scene.catalog, providers=scene.providers, resource_policy=DenyAsset()
    )
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    assert "fixture policy denied asset" in blocked.remediation[0].summary
    with pytest.raises(RoutePlanningError, match="fixture policy denied asset"):
        scene.pipeline.run_route(blocked, scene.document)
    assert not scene.calls


def test_formula_preflight_preserves_a_catalog_policy_override(scene):
    class DenyCatalogAsset(CatalogResourcePolicy):
        def read(self, source, *, base, purpose):
            if source == ref("resource", "asset"):
                raise ResourcePolicyError("catalog policy denied asset")
            return super().read(source, base=base, purpose=purpose)

    store = scene.pipeline._catalog_policy().store
    policy = DenyCatalogAsset(scene.catalog, RemoteResourcePolicy(), store=store)
    scene.pipeline = Pipeline(
        catalog=scene.catalog, providers=scene.providers, resource_policy=policy
    )
    (blocked,) = routes(scene, formula=FORMULA, implementation=DIRECT).blocked
    assert "catalog policy denied asset" in blocked.remediation[0].summary
    assert not scene.calls


@pytest.mark.parametrize(
    "selectors",
    [
        {"implementation": DIRECT},
        {"formula": FOO},
        {"formula": FORMULA, "implementation": ref("implementation", "missing")},
        {"formula": FORMULA, "implementation": DIRECT_STEP},
    ],
)
def test_invalid_formula_selections_are_refused(scene, selectors):
    with pytest.raises(RoutePlanningError) as error:
        routes(scene, **selectors)
    assert error.value.code == "formula-selection-invalid"
    assert not scene.calls


def test_route_identity_binds_package_members(scene):
    origin = scene.document.provenance.source

    def member(uri, data, media_type="text/plain"):
        return PipelineResource.from_bytes(uri, data, media_type=media_type, origin=origin)

    def identity(members):
        document = PipelineDocument(
            scene.document.xdm,
            scene.document.format,
            provenance=scene.document.provenance,
            resources=ResourceBag(members),
        )
        (selected,) = scene.pipeline.routes(
            document,
            scene.target,
            source=scene.source,
            formula=FORMULA,
            implementation=DIRECT,
        ).available
        return selected.id

    first = member("styles/a.css", b"a{}", media_type="text/css")
    second = member("styles/b.css", b"b{}", media_type="text/css")
    baseline = identity((first, second))
    assert baseline == identity((second, first))
    assert (
        identity((member("styles/a.css", b"a{color:red}", media_type="text/css"), second))
        != baseline
    )
    assert identity((first,)) != baseline
    assert identity((member("styles/a.css", b"a{}", media_type="text/plain"), second)) != baseline


def test_formula_candidate_identity_does_not_accept_substituted_implementation(scene):
    (selected,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
    forged = replace(selected, implementation_id=ALTERNATE)
    with pytest.raises(RoutePlanningError) as error:
        scene.pipeline.run_route(forged, scene.document)
    assert error.value.code == "route-identity-mismatch"
    assert not scene.calls


def test_run_rechecks_the_provider_probe_even_with_a_cached_available_listing(scene):
    (selected,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
    scene.converter.available = False
    with pytest.raises(RoutePlanningError, match="Restore the fixture provider"):
        scene.pipeline.run_route(selected, scene.document)
    assert not scene.calls


def test_formula_expansion_respects_route_search_budget(scene):
    with pytest.raises(RoutePlanningError) as error:
        routes(scene, formula=FORMULA, preferences=RoutePreferences(max_expansions=1))
    assert error.value.code == "route-search-limit"
    assert not scene.calls


def test_transforming_implementation_without_modes_stays_blocked(scene, tmp_path):
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        CATALOG.replace(
            'modes = [{transport = "in-process", requirements = ["requirement/alternate-enabled@1"]}]',
            "",
        ),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    scene.pipeline = Pipeline(catalog=catalog, providers=registry(catalog, scene.converter))
    (blocked,) = routes(scene, formula=FORMULA, implementation=ALTERNATE).blocked
    assert "no declared transport" in blocked.remediation[0].summary
    assert not scene.calls


def test_probe_time_fallback_keeps_identity_and_conversion_failure_never_retries(
    scene, monkeypatch
):
    monkeypatch.setenv(ENABLE_CLI, "yes")
    (first,) = routes(scene, formula=FORMULA, implementation=DIRECT).available
    assert first.transport == "in-process"
    scene.converter.fail = True
    with pytest.raises(PipelineExecutionError, match="conversion failed") as error:
        scene.pipeline.run_route(first, scene.document)
    assert error.value.partial_result.provenance.transport == "in-process"
    assert [call[1] for call in scene.calls] == ["in-process"]
    scene.converter.fail = False
    scene.converter.in_process = False
    result = scene.pipeline.run_route(first, scene.document)
    assert result.provenance.route_id == first.id
    assert result.provenance.transport == "cli"
    assert [call[1] for call in scene.calls] == ["in-process", "cli"]
    monkeypatch.delenv(ENABLE_CLI)
    with pytest.raises(RoutePlanningError, match="Configure the CLI fixture"):
        scene.pipeline.run_route(first, scene.document)
    assert len(scene.calls) == 2


def test_cli_formula_id_reconstructs_without_repeating_filters(tmp_path, monkeypatch, capsys):
    for name, text in formula_files().items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    calls: Calls = []
    monkeypatch.setattr(
        pipeline_cli,
        "_make_provider_registry",
        lambda catalog, _: registry(catalog, Converter(calls)),
    )
    common = [
        str(tmp_path / "input.xml"),
        "--catalog",
        str(tmp_path / "catalog.toml"),
        "--format",
        BAR,
        "--to",
        FOO,
        "--json",
    ]
    assert (
        pipeline_cli.main(
            ["pipeline", "routes", *common, "--formula", FORMULA, "--implementation", DIRECT]
        )
        == 0
    )
    (candidate,) = json.loads(capsys.readouterr().out)["available"]
    assert candidate["formula_id"] == FORMULA
    assert candidate["implementation_id"] == DIRECT
    output = tmp_path / "result.xml"
    run = ["pipeline", "run", *common, "--route", candidate["id"], "--output", f"out={output}"]
    assert pipeline_cli.main(run) == 0
    provenance = json.loads(capsys.readouterr().out)["result"]["provenance"]
    assert provenance["transform_ids"] == [DIRECT_STEP]
    assert output.is_file()
    bad_key = "formula-route-" + "0" * 16 + "-" + candidate["id"].rsplit("-", 1)[-1]
    assert pipeline_cli.main([*run, "--overwrite", "--route", bad_key]) == 3
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "route-unknown"
    assert pipeline_cli.main([*run, "--overwrite", "--to", BAR]) == 3
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "route-unknown"
    assert (
        pipeline_cli.main(
            [*run, "--overwrite", "--formula", FORMULA, "--implementation", ALTERNATE]
        )
        == 3
    )
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "route-unknown"
    (tmp_path / "input.xml").write_text(XML.replace("one", "two"), encoding="utf-8")
    assert pipeline_cli.main([*run, "--overwrite"]) == 3
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "route-unknown"
    assert len(calls) == 1


DELEGATED = (
    CATALOG.replace(
        'formula = "formula/bar-to-foo@1"\nsteps = ["transform/alternate@1"]',
        'formula = "formula/bar-to-foo@1"\nsteps = ["implementation/finish@1"]',
    ).replace(
        'modes = [{transport = "in-process", requirements = ["requirement/alternate-enabled@1"]}]',
        "",
    )
    + """
[formulas.finish]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"

[implementations.finish]
revision = "1"
formula = "formula/finish@1"
steps = ["transform/alternate@1"]
modes = [{transport = "cli"}]
"""
)


MIXED = LEADING_PROFILE.replace(
    'steps = ["implementation/prepare@1", "transform/alternate@1"]',
    'steps = ["implementation/prepare@1", "implementation/finish@1"]',
).replace(
    'modes = [{transport = "in-process", requirements = ["requirement/alternate-enabled@1"]}]',
    "",
) + DELEGATED[DELEGATED.index("[formulas.finish]") :].replace(
    'modes = [{transport = "cli"}]', 'modes = [{transport = "in-process"}]'
)


@pytest.mark.parametrize(
    ("manifest", "expected_transport", "expected_steps"),
    [
        (CATALOG, "in-process", [(ALT_STEP, "in-process")]),
        (DELEGATED, "cli", [(ALT_STEP, "cli")]),
        (MIXED, None, [(ref("transform", "prepare"), "cli"), (ALT_STEP, "in-process")]),
    ],
    ids=["alternate", "delegated", "mixed"],
)
def test_cli_selects_alternate_and_reports_actual_transport(
    tmp_path,
    monkeypatch,
    capsys,
    manifest,
    expected_transport,
    expected_steps,
):
    monkeypatch.setenv(ENABLE_ALT, "yes")
    files = formula_files()
    files["catalog.toml"] = manifest
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    calls: Calls = []
    monkeypatch.setattr(
        pipeline_cli,
        "_make_provider_registry",
        lambda catalog, _: registry(catalog, Converter(calls)),
    )
    common = [
        str(tmp_path / "input.xml"),
        "--catalog",
        str(tmp_path / "catalog.toml"),
        "--format",
        BAR,
        "--to",
        FOO,
    ]
    selection = ["--formula", FORMULA, "--implementation", ALTERNATE]
    status = pipeline_cli.main(["pipeline", "routes", *common, *selection])
    assert status == 0
    listing = capsys.readouterr().out
    route_id = next(
        line.strip().split(":", 1)[0]
        for line in listing.splitlines()
        if line.lstrip().startswith("formula-route-")
    )
    assert f"implementation: {ALTERNATE}" in listing
    output = ["--output", f"out={tmp_path / 'foo.xml'}"]
    assert (
        pipeline_cli.main(
            ["pipeline", "run", *common, *selection, "--transform", ALT_STEP, *output]
        )
        == 2
    )
    assert "route filters" in capsys.readouterr().err
    assert (
        pipeline_cli.main(["pipeline", "run", *common, *selection, "--route", route_id, *output])
        == 0
    )
    result = capsys.readouterr().out
    assert f"implementation: {ALTERNATE}" in result
    for text in (listing, result):
        if expected_transport is None:
            assert "transport:" not in text
        else:
            assert f"transport: {expected_transport}" in text
    assert [call[:2] for call in calls] == expected_steps
    assert (tmp_path / "foo.xml").is_file()


def test_runner_mode_route_planner_skips_unsupported_transport(scene, tmp_path):
    load_manifest(scene, tmp_path, RUNNER_CATALOG)
    (selected,) = routes(scene, formula=FORMULA, implementation=RUNNER_IMPLEMENTATION).available
    assert selected.transport == "in-process"
    result = scene.pipeline.run_route(selected, scene.document)
    assert result.provenance.transport == "in-process"
    assert [call[1] for call in scene.calls] == ["in-process"]


def test_prepared_runner_route_uses_configured_provider_context(scene, tmp_path):
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(RUNNER_CATALOG, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    converter = RunnerConverter(scene.calls, installed=False)
    provider_record = catalog.get(ref("provider", "demo"))
    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    providers.configure(provider_record, paths={"runner": "configured"})
    providers.register(provider_record, lambda: converter)
    scene.pipeline = Pipeline(catalog=catalog, providers=providers)
    (selected,) = routes(scene, formula=FORMULA, implementation=RUNNER_IMPLEMENTATION).available
    assert selected.transport == "runner"
    result = scene.pipeline.run_route(selected, scene.document)
    assert result.provenance.transport == "runner"
    assert [call[1] for call in scene.calls] == ["runner"]


def test_nested_formula_uses_the_authored_chain_and_each_steps_transport(
    scene, tmp_path, monkeypatch
):
    monkeypatch.setenv(ENABLE_ALT, "yes")
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        CATALOG.replace(
            'steps = ["transform/alternate@1"]',
            'steps = ["implementation/prepare@1", "transform/alternate@1"]',
        )
        + """
[transforms.prepare]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-xml@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.prepare]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-xml@1"
resources = { nested = "resource/asset@1" }

[implementations.prepare]
revision = "1"
formula = "formula/prepare@1"
steps = ["transform/prepare@1"]
modes = [{transport = "cli"}]
""",
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    scene.pipeline = Pipeline(catalog=catalog, providers=registry(catalog, scene.converter))
    (candidate,) = routes(scene, formula=FORMULA, implementation=ALTERNATE).available
    result = scene.pipeline.run_route(candidate, scene.document)
    assert result.provenance.transform_ids == (ref("transform", "prepare"), ALT_STEP)
    assert result.provenance.step_transports == ("cli", "in-process")
    assert scene.calls[0][2]["nested"] == ASSET
    assert "nested" not in scene.calls[1][2]


DELEGATED_DIRECT = (
    CATALOG.replace(
        'steps = ["transform/alternate@1"]',
        'steps = ["transform/prepare@1", "implementation/finish@1"]',
    ).replace(
        'modes = [{transport = "in-process", requirements = ["requirement/alternate-enabled@1"]}]',
        "",
    )
    + """
[transforms.prepare]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-xml@1"
provider = "provider/demo@1"
capability = "convert"
settings = { require_valid = false }

"""
    + DELEGATED[DELEGATED.index("[formulas.finish]") :].replace(
        'modes = [{transport = "cli"}]', 'modes = [{transport = "in-process"}]'
    )
)


DELEGATED_DIRECT_UNAVAILABLE = DELEGATED_DIRECT.replace(
    'modes = [{transport = "in-process"}]',
    'modes = [{transport = "in-process", requirements = ["requirement/alternate-enabled@1"]}]',
)


def test_delegating_parent_does_not_inherit_unavailable_descendant_transport(scene, tmp_path):
    load_manifest(scene, tmp_path, DELEGATED_DIRECT_UNAVAILABLE)
    listed = routes(scene, formula=FORMULA, implementation=ALTERNATE)
    assert listed.available == ()
    (blocked,) = listed.blocked
    assert any("alternate" in item.summary for item in blocked.remediation)
    assert not scene.calls


def test_delegating_parent_direct_steps_use_the_nested_transport(scene, tmp_path):
    load_manifest(scene, tmp_path, DELEGATED_DIRECT)
    listed = routes(scene, formula=FORMULA, implementation=ALTERNATE)
    assert listed.available, [item.remediation for item in listed.blocked]
    (candidate,) = listed.available
    result = scene.pipeline.run_route(candidate, scene.document)
    assert result.provenance.transform_ids == (ref("transform", "prepare"), ALT_STEP)
    assert result.provenance.step_transports == ("in-process", "in-process")
    assert [call[0] for call in scene.calls] == [ref("transform", "prepare"), ALT_STEP]
    assert [call[1] for call in scene.calls] == ["in-process", "in-process"]


REMOTE_OUTER_STYLE = ref("resource", "remote-outer-style")
REMOTE_NESTED_STYLE = ref("resource", "remote-nested-style")
REMOTE_ALTERNATIVE_STYLE = ref("resource", "remote-alternative-style")
REMOTE_URLS = {
    str(REMOTE_OUTER_STYLE): "https://resources.example/outer.xsl",
    str(REMOTE_NESTED_STYLE): "https://resources.example/nested.css",
    str(REMOTE_ALTERNATIVE_STYLE): "https://resources.example/alternative.xsl",
}
REMOTE_URL_IDS = {url: identity for identity, url in REMOTE_URLS.items()}
REMOTE_CONTENT = {
    str(REMOTE_OUTER_STYLE): b"remote outer stylesheet",
    str(REMOTE_NESTED_STYLE): b"remote nested styles",
    str(REMOTE_ALTERNATIVE_STYLE): b"remote alternative stylesheet",
}
EXPECTED_SELECTED_RESOURCES = [str(REMOTE_NESTED_STYLE), str(REMOTE_OUTER_STYLE)]
REMOTE_FORMULA = ref("formula", "remote-settings")
REMOTE_DIRECT = ref("implementation", "remote-settings-direct")
REMOTE_REQUIREMENT = ref("implementation", "remote-settings-requirement")
REMOTE_OUTER_STEP = ref("transform", "remote-outer")
REMOTE_NESTED_STEP = ref("transform", "remote-nested")
REMOTE_SETTINGS = (
    CATALOG
    + f"""
[resources.remote-outer-style]
revision = "1"
url = "{REMOTE_URLS[str(REMOTE_OUTER_STYLE)]}"
sha256 = "{sha256(REMOTE_CONTENT[str(REMOTE_OUTER_STYLE)]).hexdigest()}"
media_type = "application/xslt+xml"

[resources.remote-nested-style]
revision = "1"
url = "{REMOTE_URLS[str(REMOTE_NESTED_STYLE)]}"
sha256 = "{sha256(REMOTE_CONTENT[str(REMOTE_NESTED_STYLE)]).hexdigest()}"
media_type = "text/css"

[resources.remote-alternative-style]
revision = "1"
url = "{REMOTE_URLS[str(REMOTE_ALTERNATIVE_STYLE)]}"
sha256 = "{sha256(REMOTE_CONTENT[str(REMOTE_ALTERNATIVE_STYLE)]).hexdigest()}"
media_type = "application/xslt+xml"

[formats.remote-mid]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.remote-mid+xml"

[transforms.remote-outer]
revision = "1"
input = "format/bar-xml@1"
output = "format/remote-mid@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ stylesheet = "resource/remote-outer-style@1" }}

[transforms.remote-nested]
revision = "1"
input = "format/remote-mid@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ styles = "resource/remote-nested-style@1", title = "Remote" }}

[transforms.remote-alternative]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ stylesheet = "resource/remote-alternative-style@1" }}

[formulas.remote-nested]
revision = "1"
input = "format/remote-mid@1"
output = "format/foo@1"

[formulas.remote-settings]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"

[implementations.remote-nested]
revision = "1"
formula = "formula/remote-nested@1"
steps = ["transform/remote-nested@1"]
modes = [{{ transport = "in-process", requirements = [] }}]

[implementations.remote-settings-direct]
revision = "1"
formula = "formula/remote-settings@1"
steps = ["transform/remote-outer@1", "implementation/remote-nested@1"]

[implementations.remote-settings-requirement]
revision = "1"
formula = "formula/remote-settings@1"
steps = ["transform/remote-outer@1", "transform/remote-nested@1"]
modes = [
  {{ transport = "in-process", requirements = ["requirement/alternate-enabled@1"] }},
]

[implementations.remote-settings-alternative]
revision = "1"
formula = "formula/remote-settings@1"
steps = ["transform/remote-alternative@1"]
modes = [{{ transport = "in-process", requirements = [] }}]
"""
)


def remote_responses():
    return {
        REMOTE_URLS[identity]: response(REMOTE_URLS[identity], content)
        for identity, content in REMOTE_CONTENT.items()
    }


def remote_scene(tmp_path, monkeypatch, *, mode=FetchMode.ON_DEMAND, responses=None):
    monkeypatch.delenv(ENABLE_ALT, raising=False)
    monkeypatch.delenv(ENABLE_CLI, raising=False)
    files = formula_files()
    files["catalog.toml"] = REMOTE_SETTINGS
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    calls: Calls = []
    converter = Converter(calls)
    providers = registry(catalog, converter)
    transport = FakeTransport(remote_responses() if responses is None else responses)
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=mode)
    pipeline = Pipeline(catalog=catalog, providers=providers, resource_policy=policy)
    document = PipelineDocument(
        (XdmDocument.parse(XML.encode()),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef("input.xml", sha256=sha256(XML.encode()).hexdigest())
        ),
    )
    return SimpleNamespace(
        pipeline=pipeline,
        document=document,
        catalog=catalog,
        providers=providers,
        converter=converter,
        calls=calls,
        source=SOURCE,
        target=TARGET,
        transport=transport,
        remote=remote,
        store=store,
        policy=policy,
    )


def requested_resource_ids(transport):
    return [REMOTE_URL_IDS[url] for url in transport.requests]


def test_on_demand_execution_acquires_selected_formula_resources_once(tmp_path, monkeypatch):
    scene = remote_scene(tmp_path, monkeypatch)
    listing = scene.pipeline.routes(
        scene.document,
        scene.target,
        source=scene.source,
        formula=REMOTE_FORMULA,
        implementation=REMOTE_DIRECT,
    )
    assert listing.available == ()
    (selected_route,) = listing.blocked
    assert scene.transport.requests == []
    assert not scene.calls
    result = scene.pipeline.run_route(selected_route, scene.document)
    assert result.final_document is not None
    requested_ids = requested_resource_ids(scene.transport)
    assert requested_ids == EXPECTED_SELECTED_RESOURCES
    assert str(REMOTE_ALTERNATIVE_STYLE) not in requested_ids
    assert [call[0] for call in scene.calls] == [
        str(REMOTE_OUTER_STEP),
        str(REMOTE_NESTED_STEP),
    ]
    assert scene.calls[0][2]["stylesheet"] == REMOTE_CONTENT[str(REMOTE_OUTER_STYLE)]
    assert scene.calls[1][2]["styles"] == REMOTE_CONTENT[str(REMOTE_NESTED_STYLE)]
    assert {item[1] for item in result.provenance.formula_resources} == set(
        EXPECTED_SELECTED_RESOURCES
    )

    offline_policy = CatalogResourcePolicy(
        scene.catalog, scene.remote, store=scene.store, fetch_mode=FetchMode.OFFLINE
    )
    offline = Pipeline(
        catalog=scene.catalog, providers=scene.providers, resource_policy=offline_policy
    )
    offline_listing = offline.routes(
        scene.document,
        scene.target,
        source=scene.source,
        formula=REMOTE_FORMULA,
        implementation=REMOTE_DIRECT,
    )
    (offline_route,) = offline_listing.available
    requests = list(scene.transport.requests)
    calls = len(scene.calls)
    offline_result = offline.run_route(offline_route, scene.document)
    assert offline_result.final_document is not None
    assert scene.transport.requests == requests
    assert len(scene.calls) == calls + 2


def test_offline_execution_never_fetches_or_runs_adapter(tmp_path, monkeypatch):
    scene = remote_scene(tmp_path, monkeypatch, mode=FetchMode.OFFLINE)
    listing = scene.pipeline.routes(
        scene.document,
        scene.target,
        source=scene.source,
        formula=REMOTE_FORMULA,
        implementation=REMOTE_DIRECT,
    )
    (blocked,) = listing.blocked
    assert scene.transport.requests == []
    with pytest.raises(RoutePlanningError) as error:
        scene.pipeline.run_route(blocked, scene.document)
    assert error.value.code == "route-blocked"
    assert str(REMOTE_NESTED_STYLE) in error.value.remediation.summary
    assert scene.transport.requests == []
    assert not scene.calls


def test_on_demand_policy_for_another_catalog_never_fetches(tmp_path, monkeypatch):
    scene = remote_scene(tmp_path, monkeypatch)
    other = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    assert other is not scene.catalog
    policy = CatalogResourcePolicy(
        other, scene.remote, store=scene.store, fetch_mode=FetchMode.ON_DEMAND
    )
    pipeline = Pipeline(catalog=scene.catalog, providers=scene.providers, resource_policy=policy)
    listing = pipeline.routes(
        scene.document,
        scene.target,
        source=scene.source,
        formula=REMOTE_FORMULA,
        implementation=REMOTE_DIRECT,
    )
    (blocked,) = listing.blocked
    with pytest.raises(RoutePlanningError) as error:
        pipeline.run_route(blocked, scene.document)
    assert error.value.code == "route-blocked"
    assert "belonging to the selected catalog" in error.value.remediation.summary
    assert scene.transport.requests == []
    assert not scene.calls


def test_acquisition_failure_becomes_route_remediation(tmp_path, monkeypatch):
    missing = REMOTE_URLS[str(REMOTE_NESTED_STYLE)]
    responses = remote_responses()
    del responses[missing]
    scene = remote_scene(tmp_path, monkeypatch, responses=responses)
    listing = scene.pipeline.routes(
        scene.document,
        scene.target,
        source=scene.source,
        formula=REMOTE_FORMULA,
        implementation=REMOTE_DIRECT,
    )
    (blocked,) = listing.blocked
    with pytest.raises(RoutePlanningError) as error:
        scene.pipeline.run_route(blocked, scene.document)
    assert error.value.code == "route-blocked"
    assert f"no fake response for {missing}" in error.value.remediation.summary
    assert requested_resource_ids(scene.transport) == [str(REMOTE_NESTED_STYLE)]
    assert not scene.calls


@pytest.mark.parametrize(
    ("failure", "implementation", "reason"),
    [
        ("provider", REMOTE_DIRECT, "Restore the fixture provider."),
        ("requirement", REMOTE_REQUIREMENT, "Configure the alternate fixture."),
    ],
)
def test_execution_after_acquisition_still_gates_blocked_routes(
    tmp_path, monkeypatch, failure, implementation, reason
):
    scene = remote_scene(tmp_path, monkeypatch)
    listing = scene.pipeline.routes(
        scene.document,
        scene.target,
        source=scene.source,
        formula=REMOTE_FORMULA,
        implementation=implementation,
    )
    (blocked,) = listing.blocked
    if failure == "provider":
        scene.converter.available = False
    with pytest.raises(RoutePlanningError) as error:
        scene.pipeline.run_route(blocked, scene.document)
    assert error.value.code == "route-blocked"
    assert reason in error.value.remediation.summary
    assert requested_resource_ids(scene.transport) == EXPECTED_SELECTED_RESOURCES
    assert str(REMOTE_ALTERNATIVE_STYLE) not in requested_resource_ids(scene.transport)
    assert not scene.calls
