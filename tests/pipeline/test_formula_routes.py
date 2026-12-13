"""Formula selections execute the declared chain under verified setup."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest
from tests.catalog.test_formula_records import BASE, DIRECT, FIXTURES, FORMULA, ref

from pyxsd import pipeline_cli
from pyxsd.catalog import Catalog, CatalogResourcePolicy, FileCatalogSource
from pyxsd.pipeline import (
    DocumentProvenance,
    FileDestination,
    FormatRef,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    Remediation,
    RoutePreferences,
    SourceRef,
)
from pyxsd.pipeline.routes import RoutePlanningError
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourcePolicyError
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
