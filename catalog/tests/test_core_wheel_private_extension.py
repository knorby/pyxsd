"""Run the documented private project against the candidate distributions."""

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
from test_pandoc_integration import assert_docx
from test_private_extension import DOCX, FORMULA, INGREDIENT, NESTED_STEPS, STANDARD, STANDARD_STEP
from tests.catalog.test_catalog_adapter_public_imports import (
    SUPPORTED_CORE_MODULES,
    _CoreImportCollector,
)

CATALOG_ROOT = Path(__file__).resolve().parents[1]
PROJECT = Path("catalog/tests/fixtures/private-ingredient")

MCP_SCRIPT = """
import asyncio
import os
import sys
from base64 import b64decode
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

project, source, target, formula, implementation, *steps = sys.argv[1:]
server = StdioServerParameters(
    command=sys.executable,
    args=["-I", "-m", "pyxsd.mcp", "--no-persist", "--execution-backend", "trusted-local"],
    env={"PATH": os.environ["PATH"]},
)

async def main():
    async with stdio_client(server) as streams, ClientSession(*streams) as client:
        await client.initialize()

        async def call(tool, args):
            response = await client.call_tool(tool, args)
            assert not response.is_error, response
            assert response.structured_content is not None
            return response.structured_content

        created = await call("pyxsd_manage_workspace", {"action": "create"})
        workspace_id = created["data"]["id"]
        await call("pyxsd_put_files", {
            "workspace_id": workspace_id,
            "files": [
                {"path": file.name, "text": file.read_text(encoding="utf-8")}
                for file in sorted(Path(project).iterdir())
            ],
        })
        request = {
            "workspace_id": workspace_id,
            "catalog_manifests": [{"path": "catalog.toml"}],
            "source_format": source,
            "target_format": target,
            "document": {"path": "ingredient.xml"},
            "formula": formula,
            "implementation": implementation,
        }
        # The clean route listing supplies the ID; the enabled trusted backend
        # runs that same selection with the installed Pandoc provider.
        listed = await call("pyxsd_pipeline_routes", request)
        (route,) = listed["data"]["routes"]["blocked"]
        assert [step["transform_id"] for step in route["steps"]] == steps
        ran = await call("pyxsd_pipeline_run", {
            **request, "route_id": route["id"], "outputs": ["ingredient.docx"],
        })
        proof = ran["data"]["result"]["provenance"]
        assert (proof["formula_id"], proof["implementation_id"]) == (formula, implementation)
        assert proof["transform_ids"] == steps
        (artifact,) = ran["artifacts"]
        resource = await client.read_resource(f"pyxsd://artifacts/{artifact['id']}")
        (blob,) = resource.contents
        Path("mcp.docx").write_bytes(b64decode(blob.blob))

asyncio.run(main())
"""

INSTALLED_IMPORT_AUDIT = """
import importlib
import json
import sys
from pathlib import Path

import pyxsd
import pyxsd_catalog

for package in (pyxsd, pyxsd_catalog):
    assert Path(package.__file__).resolve().is_relative_to(Path(sys.prefix))
for module, names in json.loads(sys.argv[1]):
    exports = importlib.import_module(module).__all__
    assert set(names) <= set(exports), (module, names)
"""

PYTHON_EVIDENCE = """
import sys

formula, implementation, *steps = sys.argv[1:]
assert (candidate.formula_id, candidate.implementation_id) == (formula, implementation)
assert [str(step.transform_id) for step in candidate.steps] == steps
schema = result.final_document.provenance.details
assert schema["schema"] == "catalog:pyxsd.official/resource/pandoc-xml-validation-rnc@1"
assert catalog.get(schema["schema"]).provenance.distribution == "pyxsd-catalog"
"""

SECOND_PROJECT = """
import sys

from pyxsd.catalog import Catalog, resolve_formula

catalog = Catalog.discover(installed=True)
resolve_formula(catalog, "catalog:pyxsd.official/formula/xhtml-docx@1")
try:
    resolve_formula(catalog, sys.argv[1])
except KeyError:
    pass
else:
    raise AssertionError("private formula leaked into the second project")
"""


def candidate_wheels() -> tuple[Path, Path]:
    core_value = os.environ.get("PYXSD_WHEEL")
    catalog_value = os.environ.get("PYXSD_CATALOG_WHEEL")
    message = "set both PYXSD_WHEEL and PYXSD_CATALOG_WHEEL for wheel proof"
    if core_value is None and catalog_value is None:
        pytest.skip(message)
    assert core_value is not None and catalog_value is not None, message
    core, catalog = Path(core_value).resolve(), Path(catalog_value).resolve()
    for variable, path in (("PYXSD_WHEEL", core), ("PYXSD_CATALOG_WHEEL", catalog)):
        assert path.is_file() and path.suffix == ".whl", f"{variable} is not a wheel file: {path}"
    return core, catalog


def collect_public_imports(
    source: str, filename: str, allowed: frozenset[str]
) -> list[tuple[str, tuple[str, ...]]]:
    collector = _CoreImportCollector(filename)
    collector.visit(ast.parse(source, filename=filename))
    for record in collector.imports:
        assert record.module in allowed, f"{filename}:{record.line}: {record.module} is private"
    return [(record.module, record.names) for record in collector.imports]


def test_private_extension_from_wheels(tmp_path):
    core, catalog = candidate_wheels()
    assert not tmp_path.resolve().is_relative_to(CATALOG_ROOT.parent)
    shutil.copytree(CATALOG_ROOT.parent / PROJECT, tmp_path / PROJECT)
    readme = (CATALOG_ROOT / "README.md").read_text(encoding="utf-8")
    example = readme.split("### Local records plus installed records", 1)[1]
    first, second = example.split("```python\n")[1:3]
    python_example = first.split("```", 1)[0] + "\n" + second.split("```", 1)[0]
    imports = collect_public_imports(
        python_example + PYTHON_EVIDENCE + SECOND_PROJECT,
        "README example and second project",
        frozenset(
            {"pyxsd.catalog", "pyxsd.pipeline", "pyxsd.providers", "pyxsd.remote", "pyxsd.xdm"}
        ),
    )
    imports += collect_public_imports(MCP_SCRIPT, "MCP client", frozenset())
    with ZipFile(catalog) as wheel:
        adapter = "pyxsd_catalog/adapters/pandoc.py"
        imports += collect_public_imports(
            wheel.read(adapter).decode(), adapter, SUPPORTED_CORE_MODULES
        )

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)

    def run(*argv, cwd=tmp_path):
        completed = subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=180
        )
        assert completed.returncode == 0, f"{argv[:3]}\n{completed.stdout}\n{completed.stderr}"
        return completed.stdout

    venv = tmp_path / "wheel-env"
    run("uv", "--no-config", "venv", "--python", sys.executable, str(venv))
    python = str(venv / "bin" / "python")
    run("uv", "--no-config", "pip", "install", "--python", python, f"{core}[mcp]", str(catalog))
    run(python, "-I", "-c", INSTALLED_IMPORT_AUDIT, json.dumps(imports))
    steps = [STANDARD_STEP, *NESTED_STEPS]
    run(python, "-I", "-c", python_example + PYTHON_EVIDENCE, FORMULA, STANDARD, *steps)

    common = (
        str(PROJECT / "ingredient.xml"),
        "--to",
        DOCX,
        "--format",
        INGREDIENT,
        "--formula",
        FORMULA,
        "--implementation",
        STANDARD,
        "--catalog",
        str(PROJECT),
        "--installed-catalogs",
        "--cache-root",
        str(tmp_path / "cli-cache"),
        "--json",
    )
    cli = (python, "-I", "-m", "pyxsd", "pipeline")
    (route,) = json.loads(run(*cli, "routes", *common))["available"]
    assert [step["transform_id"] for step in route["steps"]] == steps
    ran = json.loads(run(*cli, "run", *common, "--route", route["id"], "--output", "docx=cli.docx"))
    proof = ran["result"]["provenance"]
    assert (proof["formula_id"], proof["implementation_id"]) == (FORMULA, STANDARD)
    assert proof["transform_ids"] == steps
    run(python, "-I", "-c", MCP_SCRIPT, str(PROJECT), INGREDIENT, DOCX, FORMULA, STANDARD, *steps)
    for name in ("ingredient.docx", "cli.docx", "mcp.docx"):
        assert_docx((tmp_path / name).read_bytes(), "Functions", "skin conditioning")

    second = tmp_path / "second-project"
    second.mkdir()
    run(python, "-I", "-c", SECOND_PROJECT, FORMULA, cwd=second)
