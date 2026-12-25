"""An explicit D6 formula can use Pandoc without implicitly pinning it."""

from __future__ import annotations

import pytest
from tests.catalog.test_pandoc_adapter import (
    AST,
    AST_FORMAT,
    CAPABILITY,
    CATALOG_SRC,
    MARKDOWN,
    PROVIDER_ID,
    ast_document,
    document,
)

from pyxsd.catalog import Catalog, CatalogId, FileCatalogSource
from pyxsd.pipeline import (
    AdapterExecutionError,
    FormatRef,
    Pipeline,
    PipelineExecutionError,
    RoutePreferences,
    Validity,
)
from pyxsd.pipeline.routes import RoutePlanningError
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.schemaless.json_xdm import xdm_to_native
from pyxsd.xdm import as_xdm
from pyxsd.xdm.nodes import XdmDocument

pytestmark = pytest.mark.skipif(not CATALOG_SRC.is_dir(), reason="catalog/ is not present")
pytest_plugins = ("tests.catalog.test_pandoc_adapter",)
FORMULA = "catalog:pandoc-test/formula/markdown-ast@1"
IMPLEMENTATION = "catalog:pandoc-test/implementation/pandoc@1"
ALTERNATE = "catalog:pandoc-test/provider/alternate@1"
XHTML_ID = "catalog:pyxsd.official/format/xhtml@1"
XHTML_FORMULA = "catalog:pandoc-test/formula/ast-xhtml@1"

MANIFEST = f"""
catalog_version = 1
manifest_id = "pipeline/test_pandoc_routes/1"
namespace = "pandoc-test"
manifest_revision = "1"

[formats.markdown]
revision = "1"
representation = "xdm-sequence"
media_type = "text/markdown"

[providers.alternate]
revision = "1"
kind = "python"
distribution = "pandoc-test"
entry_point = "alternate"
capabilities = ["{CAPABILITY}"]

[transforms.pandoc]
revision = "1"
input = "format/markdown@1"
output = "catalog:pyxsd.official/format/pandoc-ast@1"
provider = "{PROVIDER_ID}"
capability = "{CAPABILITY}"
settings = {{ from = "markdown", to = "json" }}

[transforms.alternate]
revision = "1"
input = "format/markdown@1"
output = "catalog:pyxsd.official/format/pandoc-ast@1"
provider = "provider/alternate@1"
capability = "{CAPABILITY}"

[transforms.xhtml]
revision = "1"
input = "catalog:pyxsd.official/format/pandoc-ast@1"
output = "{XHTML_ID}"
provider = "{PROVIDER_ID}"
capability = "{CAPABILITY}"
settings = {{ from = "json", to = "html", standalone = true }}

[formulas.ast-xhtml]
revision = "1"
input = "catalog:pyxsd.official/format/pandoc-ast@1"
output = "{XHTML_ID}"

[implementations.xhtml]
revision = "1"
formula = "formula/ast-xhtml@1"
steps = ["transform/xhtml@1"]
modes = [{{ transport = "cli" }}]

[formulas.markdown-ast]
revision = "1"
input = "format/markdown@1"
output = "catalog:pyxsd.official/format/pandoc-ast@1"

[implementations.pandoc]
revision = "1"
formula = "formula/markdown-ast@1"
steps = ["transform/pandoc@1"]
modes = [{{ transport = "runner" }}, {{ transport = "cli" }}]

[implementations.alternate]
revision = "1"
formula = "formula/markdown-ast@1"
steps = ["transform/alternate@1"]
modes = [{{ transport = "in-process" }}]
"""


class Alternate:
    def probe(self, context):
        return ProviderProbe(
            context.provider_id, True, frozenset({CAPABILITY}), None, None, {}, None
        )

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, record, *, resources, context):
        pytest.fail("Pandoc selection must not execute the alternate provider")


@pytest.fixture
def scene(tmp_path, pandoc_module, fake_pandoc):
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(MANIFEST, encoding="utf-8")
    official = CATALOG_SRC / "pyxsd_catalog" / "manifests"
    catalog = Catalog.load(
        [FileCatalogSource(official / name) for name in ("formats.toml", "pandoc.toml")]
        + [FileCatalogSource(manifest)]
    )
    registry = ProviderRegistry(
        catalog=catalog,
        entry_points=lambda: (),
        paths={PROVIDER_ID: {"pandoc": str(fake_pandoc.executable)}},
    )
    registry.register(catalog.get(PROVIDER_ID), pandoc_module.provider)
    registry.register(catalog.get(ALTERNATE), Alternate)
    return Pipeline(catalog=catalog, providers=registry), document(as_xdm("hello")), registry


def routes(pipeline, original, *, implementation=None):
    return pipeline.routes(
        original,
        AST_FORMAT,
        source=MARKDOWN,
        formula=FORMULA,
        implementation=implementation,
        preferences=RoutePreferences(preferred_providers=(PROVIDER_ID,)),
    )


def test_pandoc_formula_requires_available_probe_and_uses_only_cli(scene, fake_pandoc):
    pipeline, original, registry = scene
    (candidate,) = routes(pipeline, original, implementation=IMPLEMENTATION).available
    assert candidate.transport == "cli"
    assert not any("--sandbox" in call[0] for call in fake_pandoc.calls())
    result = pipeline.run_route(candidate, original)
    assert result.provenance.transport == "cli"
    assert result.validity is Validity.NOT_EVALUATED
    assert result.final_document.format.version == "1.23"
    assert xdm_to_native(result.final_document.xdm) == AST
    registry.configure(CatalogId.parse(PROVIDER_ID), paths={"pandoc": "/missing/pandoc"})
    listed = routes(pipeline, original, implementation=IMPLEMENTATION)
    assert not listed.available
    assert any("Install Pandoc 3" in item.summary for item in listed.blocked[0].remediation)
    with pytest.raises(RoutePlanningError, match="Install Pandoc 3"):
        pipeline.run_route(candidate, original)
    assert sum("--sandbox" in call[0] for call in fake_pandoc.calls()) == 1


def test_pandoc_failure_never_runs_another_provider_or_marks_invalid(scene, fake_pandoc):
    pipeline, original, _ = scene
    candidates = routes(pipeline, original).available
    assert len(candidates) == 2
    candidate = next(item for item in candidates if item.implementation_id == IMPLEMENTATION)
    fake_pandoc.respond(conversion={"status": 4})
    with pytest.raises(PipelineExecutionError, match="status 4") as error:
        pipeline.run_route(candidate, original)
    assert isinstance(error.value.cause, AdapterExecutionError)
    partial = error.value.partial_result
    assert partial.validity is Validity.NOT_EVALUATED
    assert partial.final_document is original
    assert partial.report.issues == ()
    assert sum("--sandbox" in call[0] for call in fake_pandoc.calls()) == 1


def test_pandoc_catalog_xhtml_target_returns_a_document(scene, fake_pandoc):
    pipeline, _, _ = scene
    source = ast_document()
    target = FormatRef("application/xhtml+xml", catalog_id=XHTML_ID, representation="xdm-document")
    (candidate,) = pipeline.routes(
        source, target, source=AST_FORMAT, formula=XHTML_FORMULA
    ).available
    output = (
        b'<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml">'
        b"<body><p>Result</p></body></html>"
    )
    fake_pandoc.respond(conversion={"stdout": output.hex()})

    document = pipeline.run_route(candidate, source).final_document

    assert document.format == target
    (item,) = document.xdm
    assert isinstance(item, XdmDocument)
    assert document.tree is item
    assert item.root_element.name == "{http://www.w3.org/1999/xhtml}html"
    assert item.root_element.string_value == "Result"
