"""Documentation contracts for typed routes, providers, CLI, and MCP tools."""

from __future__ import annotations

import argparse
import ast
import hashlib
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

import pyxsd.pipeline as pipeline
from pyxsd.catalog.records import FormatRecord
from pyxsd.pipeline import xslt as xslt_module
from pyxsd.pipeline_cli import _build_parser
from pyxsd.pipeline_cli import main as pipeline_cli_main

REPO = Path(__file__).resolve().parents[2]


def test_dtd_validator_input_contract():
    guide = (REPO / "docs/pipelines.md").read_text(encoding="utf-8")
    assert "DTDValidator" in guide
    assert "XDM string" in guide
    assert "candidate-scoped" in guide


EXPECTED_PIPELINE_ALL = (
    "ActionAdapterRegistry",
    "ActionResult",
    "ActionStatus",
    "AdapterContext",
    "AdapterExecutionError",
    "AdapterInput",
    "AssociationPlanCompiler",
    "BinaryFileSink",
    "BindNode",
    "BindingAdapter",
    "BindingView",
    "CallableTransform",
    "CapabilityFallbackNode",
    "CapabilityUnavailable",
    "DTDValidator",
    "Destination",
    "DestinationError",
    "DetectionEvidence",
    "DocumentProvenance",
    "ExecutableProviderAdapter",
    "FallbackAttempt",
    "FileDestination",
    "FormatCandidate",
    "FormatInspection",
    "FormatRef",
    "FormatRegistry",
    "FormatSelection",
    "GateNode",
    "GroupMode",
    "GroupNode",
    "ImportAdapter",
    "ImportNode",
    "ImportOutcome",
    "ImportedOccurrence",
    "Inspection",
    "JsonSchemaValidator",
    "JsonTextImporter",
    "Occurrence",
    "OccurrenceSet",
    "OutputArtifact",
    "Pipeline",
    "PipelineDocument",
    "PipelineExecutionError",
    "PipelineResource",
    "PipelineResult",
    "PlanBuilder",
    "PlanDefinitionError",
    "PolicyResourceFetcher",
    "ProcessingPlan",
    "ProfileCompiler",
    "RelaxNgBinding",
    "RelaxNgValidator",
    "Remediation",
    "ResourceBag",
    "ResourceBagLimits",
    "ResourceFormatError",
    "ResourceLimitError",
    "ResourceUriError",
    "RouteCandidate",
    "RoutePlanner",
    "RoutePlanningError",
    "RoutePreferences",
    "RouteSet",
    "RouteStep",
    "RunProvenance",
    "SchematronValidator",
    "SectionProvenance",
    "SelectNode",
    "SelectionError",
    "SinkAdapter",
    "SinkNode",
    "SinkReceipt",
    "SourceRef",
    "TransformAdapter",
    "TransformInput",
    "TransformNode",
    "ValidateNode",
    "ValidatedXdmView",
    "ValidationIssue",
    "ValidationLocation",
    "ValidationOutcome",
    "ValidationReport",
    "ValidatorAdapter",
    "Validity",
    "XPathSelector",
    "XmlFileSink",
    "XsdBinding",
    "XsdValidator",
    "XsltProvider",
    "YamlImportAdapter",
)

EXPECTED_REPRESENTATIONS = (
    "xdm-document",
    "xdm-map",
    "xdm-sequence",
    "resource-package",
    "binary",
)

D6_TEST_FILES = {
    "test_pipeline_formats.py",
    "test_actions.py",
    "test_association_compilation.py",
    "test_xslt_provider.py",
    "test_routes.py",
    "test_facade_routes.py",
    "test_presentation.py",
    "test_pipeline_cli.py",
    "test_pipeline_contracts.py",
    "test_pipeline_execution.py",
    "test_pipeline_tools.py",
    "test_pipeline_worker.py",
    "test_public_pipeline.py",
    "test_pipeline_documentation.py",
}


def _read(relative: str) -> str:
    return (REPO / relative).read_text(encoding="utf-8")


def _normalized(text: str) -> str:
    return " ".join(text.split()).lower()


def _public_api_modules() -> set[str]:
    module = ast.parse(_read("docs/conf.py"))
    for statement in module.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "PUBLIC_API_MODULES"
            for target in statement.targets
        ):
            return set(ast.literal_eval(statement.value.args[0]))
    raise AssertionError("PUBLIC_API_MODULES not found in docs/conf.py")


def _documented_commands(*docs: str) -> list[list[str]]:
    commands: list[list[str]] = []
    for doc in docs:
        for line in _read(doc).splitlines():
            stripped = line.strip()
            if (
                stripped.startswith("pyxsd pipeline ")
                or stripped.startswith("pyxsd catalog ")
                or stripped.startswith("pyxsd providers ")
                or stripped.startswith("pyxsd operations ")
                or stripped.startswith("pyxsd validate ")
            ):
                commands.append(stripped.removeprefix("pyxsd ").split())
    return commands


def _parser_leaf_commands(parser: argparse.ArgumentParser) -> set[tuple[str, ...]]:
    leaves: set[tuple[str, ...]] = set()

    def walk(current: argparse.ArgumentParser, prefix: tuple[str, ...]) -> None:
        subparsers = None
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                subparsers = action
                break
        if subparsers is None:
            if prefix:
                leaves.add(prefix)
            return
        for name, child in subparsers.choices.items():
            walk(child, (*prefix, name))

    walk(parser, ())
    return leaves


def _registered_mcp_tools() -> set[str]:
    names: set[str] = set()
    for path in sorted((REPO / "src" / "pyxsd" / "mcp").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_register"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                names.add(node.args[1].value)
    return names


def test_pipeline_root_all_is_exact():
    assert tuple(pipeline.__all__) == EXPECTED_PIPELINE_ALL


def test_public_api_modules_pin_only_supported_pipeline_roots():
    modules = _public_api_modules()
    assert {
        "pyxsd.pipeline",
        "pyxsd.pipeline.actions",
        "pyxsd.pipeline.adapters",
        "pyxsd.pipeline.documents",
        "pyxsd.pipeline.errors",
        "pyxsd.pipeline.executor",
        "pyxsd.pipeline.facade",
        "pyxsd.pipeline.formats",
        "pyxsd.pipeline.native",
        "pyxsd.pipeline.plans",
        "pyxsd.pipeline.providers",
        "pyxsd.pipeline.resources",
        "pyxsd.pipeline.results",
        "pyxsd.pipeline.routes",
        "pyxsd.pipeline.selectors",
        "pyxsd.pipeline.sinks",
        "pyxsd.pipeline.values",
        "pyxsd.pipeline.xslt",
        "pyxsd.pipeline.yaml",
    } <= modules
    # Internal seams and unrelated entry points are not supported roots.
    assert "pyxsd.pipeline.presentation" not in modules
    assert "pyxsd.pipeline._association_resources" not in modules
    assert "pyxsd.pipeline_cli" not in modules
    assert not any(name.startswith("pyxsd.mcp") for name in modules)


def test_documented_cli_commands_match_parser_and_cover_every_leaf():
    documented = _documented_commands(
        "docs/pipelines.md",
        "docs/catalog.md",
        "docs/providers.md",
        "docs/mcp.md",
        "docs/cli.md",
    )
    assert documented, "expected documented pipeline CLI commands"
    parser = _build_parser()
    for argv in documented:
        # Executing the documented command words against the real parser
        # proves every documented command and option exists.
        parser.parse_args(argv)
        if argv[:2] == ["operations", "call"]:
            assert any(flag in argv for flag in ("--select", "--pointer"))
            assert "--operation" in argv
        if "--select" in argv:
            from pyxsd.schemaless.tree import _XmlPath

            _XmlPath.parse(argv[argv.index("--select") + 1].strip("'\""))
    # Normalize: pipeline/providers/catalog leaves are (root, leaf) except
    # catalog lock and bundle leaves are (catalog, group, leaf).
    normalized = set()
    for argv in documented:
        if argv[:2] in (["catalog", "lock"], ["catalog", "bundle"]):
            normalized.add(tuple(argv[:3]))
        elif argv[0] == "validate":
            normalized.add(("validate",))
        else:
            normalized.add(tuple(argv[:2]))
    leaves = _parser_leaf_commands(parser)
    assert leaves <= normalized, leaves - normalized
    assert normalized <= leaves, normalized - leaves


def test_documented_pipeline_inspect_command_executes(tmp_path, capsys):
    (tmp_path / "catalog.toml").write_text(
        'catalog_version = 1\nmanifest_id = "pipeline/test_pipeline_documentation/1"\nnamespace = "example"\nmanifest_revision = "1"\n\n'
        "[formats.invoice]\n"
        'revision = "1"\nrepresentation = "xdm-document"\n'
        'media_type = "application/xml"\nroot_local_names = ["invoice"]\n',
        encoding="utf-8",
    )
    (tmp_path / "invoice.xml").write_text('<invoice version="1"/>', encoding="utf-8")
    code = pipeline_cli_main(
        [
            "pipeline",
            "inspect",
            str(tmp_path / "invoice.xml"),
            "--catalog",
            str(tmp_path / "catalog.toml"),
            "--cache-root",
            str(tmp_path / ".cache"),
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "catalog:example/format/invoice@1" in out


def test_inspection_example_in_pipelines_guide_executes():
    guide = _read("docs/pipelines.md")
    blocks = re.findall(
        r"^```python\n# inspection-example: ([\w-]+)\n(.*?)^```$",
        guide,
        re.MULTILINE | re.DOTALL,
    )
    assert [name for name, _ in blocks] == ["explicit-selection"]
    namespace: dict = {}
    exec(compile(blocks[0][1], "docs/pipelines.md", "exec"), namespace)
    assert namespace["selection"].explicit is True
    assert namespace["inspection"].formats.selected is None


def test_mcp_tool_catalog_matches_registry():
    mcp_doc = _read("docs/mcp.md")
    catalog_section = mcp_doc.split("## Tool catalog", 1)[1].split("\n## ", 1)[0]
    documented = set(re.findall(r"\| `(pyxsd_[a-z_]+)` \|", catalog_section))
    registered = _registered_mcp_tools()
    assert documented == registered, documented ^ registered
    # The D6 tools are documented in the catalog table, not only in prose.
    for name in (
        "pyxsd_catalog_records",
        "pyxsd_catalog_fetch",
        "pyxsd_catalog_verify",
        "pyxsd_catalog_lock",
        "pyxsd_providers",
        "pyxsd_pipeline_inspect",
        "pyxsd_pipeline_routes",
        "pyxsd_pipeline_compile",
        "pyxsd_pipeline_run",
    ):
        assert name in documented


def test_format_and_provider_support_matrices_are_complete():
    pipelines = _read("docs/pipelines.md")
    providers = _read("docs/providers.md")
    # Every catalog format representation is accepted by FormatRecord and
    # appears in the pipelines support matrix.
    for representation in EXPECTED_REPRESENTATIONS:
        record = FormatRecord(
            namespace="example",
            name="probe",
            revision="1",
            representation=representation,
        )
        assert record.representation == representation
        assert representation in pipelines
    # Built-in provider capabilities come from the provider modules.
    assert xslt_module._CAPABILITY in providers
    assert xslt_module._CAPABILITY in pipelines
    assert "render.html.pdf" not in providers
    assert "render.html.pdf" not in pipelines
    # Supported schema languages are named explicitly, not implied.
    for language in ("XSD", "RELAX NG", "Schematron", "NVDL", "JSON Schema"):
        assert language in pipelines
    # Formats are not described as media types alone.
    normalized = _normalized(pipelines)
    assert "media type alone never" in normalized or "media type alone does not" in normalized
    assert "representation" in normalized


def test_pipelines_document_the_d5_association_boundary():
    guide = _read("docs/pipelines.md")
    normalized = _normalized(guide)
    for topic in (
        "hintmode",
        "inspect",
        "additive",
        "document",
        "off",
        "digest-checked",
        "resource-changed",
        "associationprogram",
        "program.profile is profile",
        "association-nnnn",
        "stylesheet candidate",
        "blocked",
        "fragment-only",
        "never fetched",
        "embedded-stylesheet-unsupported",
        "route identity",
        "association pi",
        "source identity",
        "base uri",
        "provider availability",
        "does not change",
        "associationresolutionerror",
        "associationlimiterror",
        "association-resource-denied",
        "association-language-unsupported",
        "remediation",
        "group decisions",
    ):
        assert topic in normalized, topic
    assert "{doc}`associations`" in guide


def test_cli_exit_codes_and_route_selection_are_documented():
    normalized = _normalized(_read("docs/pipelines.md"))
    for topic in (
        "exit 0",
        "exit 1",
        "exit 2",
        "exit 3",
        "explicit",
        "run_transforms",
        "run_route",
        "generic target",
        "ambiguous",
        "fidelity",
        "lossless",
        "faithful",
        "rendering",
        "lossy",
        "direct",
        "chained",
    ):
        assert topic in normalized, topic


def test_mcp_docs_document_the_explicit_catalog_fetch_network_boundary():
    deployment = _normalized(_read("docs/mcp-deployment.md"))
    for token in (
        "offline",
        "pyxsd_catalog_fetch",
        "allow_network=true",
        "remoteresourcepolicy",
        "fetchmode.on_demand",
        "httpclienttransport",
        "schemalocation",
        "include",
        "import",
        "no inspection, schema resolution, or route execution fetches implicitly",
    ):
        assert token in deployment, token
    assert "offline by construction" not in deployment
    assert "never selects `remoteresourcepolicy`" not in deployment
    guide = _normalized(_read("docs/mcp.md"))
    for token in (
        "network transports:** none",
        "pyxsd_catalog_fetch",
        "allow_network=true",
        "remoteresourcepolicy",
        "fetchmode.on_demand",
        "httpclienttransport",
        "cache miss fails with fetch remediation",
    ):
        assert token in guide, token
    assert "the server is wholly offline" not in guide
    assert "no network loader" not in guide


def test_mcp_pipeline_guidance_covers_artifacts_and_trust():
    normalized = _normalized(_read("docs/mcp.md"))
    for topic in (
        "pyxsd_pipeline_run",
        "pyxsd_pipeline_routes",
        "trusted-local",
        "clean worker",
        "output artifact",
        "pyxsd_read_artifact",
        "route-blocked",
    ):
        assert topic in normalized, topic
    assert "does not expose coordinated processing plans" not in normalized


def test_pipelines_document_discovered_routes_without_implementation_selector():
    pipelines = _normalized(_read("docs/pipelines.md"))
    for token in (
        "atomic transform",
        "direct and indirect",
        "step_transports",
        "transform_id",
        "formula_id",
        "discovered",
        "no implementation selector exists",
        "never falls back",
    ):
        assert token in pipelines, token
    mcp = _normalized(_read("docs/mcp.md"))
    assert "no implementation selector" in mcp
    assert "implementation` to consider" not in mcp
    for page in ("docs/pipelines.md", "docs/catalog.md", "docs/mcp.md", "docs/cli.md"):
        text = _read(page)
        assert "--implementation" not in text, page
        assert "implementation=" not in text, page
        assert "implementation_id" not in text, page


def test_provider_guidance_has_no_automatic_install_or_version_lock_example():
    providers = _read("docs/providers.md")
    pipelines = _read("docs/pipelines.md")
    combined = providers + pipelines
    # Fenced examples must not install anything or pin a provider release.
    fences = re.findall(r"```(?:sh|bash|toml|python)\n(.*?)```", combined, re.DOTALL)
    fenced = "\n".join(fences)
    assert not re.search(
        r"pip\s+install|uv\s+pip\s+install|brew\s+install|apt(?:-get)?\s+install", fenced
    )
    assert not re.search(r"weasyprint\s*==|provider[^\n]{0,30}==\s*['\"]?\d", fenced, re.I)
    assert not re.search(
        r"automatically installs (?:a |the )?(?:provider|weasyprint)", combined, re.I
    )
    normalized = _normalized(providers)
    assert "operators supply" in normalized and "native prerequisites" in normalized
    assert "provider's installation documentation" in normalized


def test_catalog_lock_records_formula_selection_without_provider_releases():
    normalized = _normalized(_read("docs/catalog.md"))
    assert "resource-only" not in normalized
    assert "lock_version = 1" in normalized
    assert "lock_version = 2" not in normalized and "lock version `2`" not in normalized
    assert "resource_refs" in normalized and "transforms" in normalized
    assert "implementation field" in normalized and "formula" in normalized
    assert "provider release" in normalized
    assert "never" in normalized and "lock" in normalized


def test_rendering_examples_link_the_invoice_family_by_data_source():
    rendering_examples = _read("docs/rendering-examples.md")
    assert "github.com/knorby/pyxsd-catalog/" in rendering_examples
    assert "UBL" in rendering_examples


def test_index_readme_and_changelog_register_routes():
    assert "typed route" in _normalized(_read("docs/index.md")) or "routes" in _normalized(
        _read("docs/index.md")
    )
    readme = _normalized(_read("README.md"))
    assert "route" in readme
    assert "formula" in readme
    changelog = _normalized(_read("CHANGELOG.md"))
    assert "typed" in changelog and "route" in changelog
    assert "formula" in changelog and "direct and indirect" in changelog


def test_inspection_surface_is_lazy_in_a_fresh_interpreter():
    code = (
        "import sys\n"
        "import pyxsd.pipeline as pl\n"
        "assert 'weasyprint' not in sys.modules\n"
        "assert 'pyxsd.xslt' not in sys.modules\n"
        "assert 'pyxsd.pipeline.providers' not in sys.modules\n"
        "assert 'pyxsd.pipeline.routes' not in sys.modules\n"
        "registry = pl.FormatRegistry\n"
        "assert registry is not None\n"
        "assert 'weasyprint' not in sys.modules\n"
        "assert 'pyxsd.xslt' not in sys.modules\n"
        "assert 'pyxsd.pipeline.providers' not in sys.modules\n"
        "assert 'pyxsd.pipeline.routes' not in sys.modules\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr


def _substituted(argv: list[str], tmp_path: Path) -> list[str]:
    """Point a documented command at temporary files, keeping its refs exact."""
    lock = tmp_path / "example.lock"
    result: list[str] = []
    skip_next = False
    for index, token in enumerate(argv):
        if skip_next:
            skip_next = False
            continue
        if token in {"--catalog", "--cache-root"}:
            result.append(token)
            result.append(
                str(tmp_path / "catalog.toml" if token == "--catalog" else tmp_path / ".cache")
            )
            skip_next = True
        elif index == 3 and argv[:2] == ["catalog", "lock"]:
            result.append(str(lock))
        else:
            result.append(token)
    return result


@pytest.mark.parametrize("doc", ["docs/pipelines.md", "docs/catalog.md"])
def test_documented_lock_examples_execute_with_typed_refs(tmp_path, capsys, doc):
    # Each document's lock examples are asserted and executed separately,
    # so a ref-kind regression in either copy fails this test.
    documented = _documented_commands(doc)
    creates = [argv for argv in documented if argv[:3] == ["catalog", "lock", "create"]]
    updates = [argv for argv in documented if argv[:3] == ["catalog", "lock", "update"]]
    verifies = [argv for argv in documented if argv[:3] == ["catalog", "lock", "verify"]]
    assert len(creates) == len(updates) == len(verifies) == 1, doc
    create, update, verify_command = creates[0], updates[0], verifies[0]
    # Ref kinds are part of the documented syntax, not just parser tokens:
    # lock create takes a profile first, lock update takes resources.
    create_refs = [token for token in create[4:] if token.startswith("catalog:")]
    assert create_refs and "/profile/" in create_refs[0], create
    update_refs = [token for token in update[4:] if token.startswith("catalog:")]
    assert update_refs and all("/resource/" in ref for ref in update_refs), update

    xsd = (
        b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        b'<xs:element name="invoice" type="xs:integer"/></xs:schema>'
    )
    (tmp_path / "invoice.xsd").write_bytes(xsd)
    digest = hashlib.sha256(xsd).hexdigest()
    (tmp_path / "catalog.toml").write_text(
        'catalog_version = 1\nmanifest_id = "pipeline/test_pipeline_documentation/2"\nnamespace = "example"\nmanifest_revision = "1"\n\n'
        "[formats.invoice]\n"
        'revision = "1"\nrepresentation = "xdm-document"\n'
        'media_type = "application/xml"\nroot_local_names = ["invoice"]\n\n'
        "[resources.invoice-xsd]\n"
        'revision = "1"\npath = "invoice.xsd"\nmedia_type = "application/xml"\n'
        f'sha256 = "{digest}"\n\n'
        "[schemas.invoice]\n"
        'revision = "1"\nlanguage = "xsd"\nresource = "resource/invoice-xsd@1"\n\n'
        "[profiles.invoice]\n"
        'revision = "1"\nsource_format = "format/invoice@1"\n'
        'actions = [{ id = "check", kind = "validate", schema = "schema/invoice@1" }]\n',
        encoding="utf-8",
    )
    lock = tmp_path / "example.lock"
    assert pipeline_cli_main(_substituted(create, tmp_path)) == 0, capsys.readouterr().err
    assert lock.is_file()
    verify = _substituted(verify_command, tmp_path)
    assert pipeline_cli_main(verify) == 0, capsys.readouterr().err
    capsys.readouterr()
    assert pipeline_cli_main(_substituted(update, tmp_path)) == 0, capsys.readouterr().err
    assert pipeline_cli_main(verify) == 0, capsys.readouterr().err


def test_mcp_compile_row_matches_request_shape_without_nvdl():
    mcp_doc = _read("docs/mcp.md")
    row = next(
        line for line in mcp_doc.splitlines() if line.startswith("| `pyxsd_pipeline_compile`")
    )
    assert "NVDL" not in row, row
    assert "catalog profile" in row
    assert "association program" in row
    tree = ast.parse(_read("src/pyxsd/mcp/pipeline_service.py"))
    request = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == "PipelineCompileRequest"
    )
    fields = {
        target.id
        for statement in request.body
        if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name)
        for target in [statement.target]
    }
    assert not any("nvdl" in field.lower() for field in fields), fields


def test_d6_test_basenames_are_unique_across_the_repository():
    paths = [p for p in (REPO / "tests").rglob("test_*.py") if "__pycache__" not in p.parts]
    counts = Counter(p.name for p in paths)
    for name in D6_TEST_FILES:
        assert counts[name] == 1, name
