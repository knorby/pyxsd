"""Documented launch paths work from an installed distribution, not only source fixtures."""

import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")
pytest.importorskip("mcp")

import anyio
from mcp.client.stdio import stdio_client

from mcp import ClientSession, StdioServerParameters, types

ROOT = Path(__file__).resolve().parents[2]


def _installed_wheel(tmp_path: Path) -> Path:
    import os

    directory = Path(os.environ.get("PYXSD_DIST_DIR", tmp_path / "wheels")).resolve()
    if "PYXSD_DIST_DIR" not in os.environ:
        subprocess.run(
            [shutil.which("uv"), "build", "--wheel", "--out-dir", str(directory)],
            cwd=ROOT,
            check=True,
            capture_output=True,
            timeout=120,
        )
    from pyxsd import __version__

    (wheel,) = directory.glob(f"pyxsd-{__version__}-*.whl")
    assert wheel.is_file()
    return wheel


def _assert_wheel_resources(wheel: Path) -> None:
    from pyxsd import __version__
    from pyxsd.skills import list_skills

    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    skills = {skill.name for skill in list_skills()}
    assert skills == {
        "pyxsd-cli",
        "pyxsd-development",
        "pyxsd-mcp",
        "pyxsd-xml-doctor",
        "pyxsd-xslt",
    }
    for skill in skills:
        assert f"pyxsd/skills/{skill}/SKILL.md" in names
    assert any(
        name.startswith("pyxsd/skills/references/") and name.endswith(".md") for name in names
    )
    for resource in (
        "schema-for-xslt20.xsd",
        "schema-for-xslt30.xsd",
        "XMLSchema10.xsd",
        "XMLSchema11.xsd",
        "xml.xsd",
        "LICENSE-W3C.txt",
        "NOTICE.md",
    ):
        assert f"pyxsd/xslt/resources/{resource}" in names
    assert f"pyxsd-{__version__}.dist-info/entry_points.txt" in names
    assert "pyxsd/mcp/worker_main.py" in names


def test_documented_module_launch_reports_version_and_help():
    version = subprocess.run(
        [sys.executable, "-m", "pyxsd.mcp", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert version.returncode == 0, version.stderr
    assert re.fullmatch(r"\d+\.\d+\.\d+\S*", version.stdout.strip())
    help_text = subprocess.run(
        [sys.executable, "-m", "pyxsd.mcp", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert help_text.returncode == 0, help_text.stderr
    assert "--state-dir" in help_text.stdout
    assert "trusted-local" in help_text.stdout
    assert "isolated" not in help_text.stdout


def test_documented_console_script_launch():
    script = Path(sys.executable).with_name("pyxsd-mcp")
    assert script.is_file()
    completed = subprocess.run(
        [str(script), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert "--state-dir" in completed.stdout
    assert "trusted-local" in completed.stdout


@pytest.mark.skipif(shutil.which("uvx") is None, reason="uvx is not installed")
def test_documented_uvx_launch():
    completed = subprocess.run(
        [shutil.which("uvx"), "--from", f"{ROOT}[mcp]", "pyxsd-mcp", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert "--state-dir" in completed.stdout
    assert "trusted-local" in completed.stdout


def test_uvx_is_primary_and_direct_install_remains_documented():
    guide = (ROOT / "docs/mcp.md").read_text(encoding="utf-8")
    install = guide.split("## Install and launch", 1)[1].split("##", 1)[0]
    assert install.index("uvx --from 'pyxsd[mcp]' pyxsd-mcp") < install.index(
        "pip install 'pyxsd[mcp]'"
    )
    assert "--state-dir" in install
    assert "--no-persist" in install
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "https://pyxsd.knorby.com/mcp.html" in readme
    skill = (ROOT / "src/pyxsd/skills/pyxsd-mcp/SKILL.md").read_text(encoding="utf-8")
    assert "uvx --from 'pyxsd[mcp]' pyxsd-mcp" in skill


def test_complete_mcp_install_and_execution_environment_are_documented():
    guide = (ROOT / "docs/mcp.md").read_text(encoding="utf-8")
    install = guide.split("## Install and launch", 1)[1].split("##", 1)[0]
    assert "pyxsd[mcp-all]" in install
    assert "PYXSD_MCP_EXECUTION_BACKEND" in guide
    assert "PYXSD_MCP_EXECUTION_BACKEND=disabled" in guide
    quickstart = (ROOT / "docs/quickstart.md").read_text(encoding="utf-8")
    assert "pyxsd[mcp-all]" in quickstart
    integrations = (ROOT / "docs/integrations.md").read_text(encoding="utf-8")
    assert "pyxsd[mcp-all]" in integrations
    deployment = (ROOT / "docs/mcp-deployment.md").read_text(encoding="utf-8")
    assert "PYXSD_MCP_EXECUTION_BACKEND" in deployment


def test_new_mcp_workflow_guidance_is_documented():
    guide = (ROOT / "docs/mcp.md").read_text(encoding="utf-8")
    assert '"view": "diagnostics"' in guide
    assert "namespace_probe" in guide
    assert "projection_candidates" in guide
    assert "search_truncated" in guide
    assert "corpus_glob" in guide
    assert "corpus_selection" in guide
    skill = (ROOT / "src/pyxsd/skills/pyxsd-mcp/SKILL.md").read_text(encoding="utf-8")
    assert "pyxsd[mcp-all]" in skill
    assert "diagnostics" in skill
    assert "projection_candidates" in skill
    assert "corpus_glob" in skill
    assert "execution group + Arrow" not in skill
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "mcp-all" in changelog
    assert "PYXSD_MCP_EXECUTION_BACKEND" in changelog
    assert "corpus_glob" in changelog


def test_readme_setup_includes_library_mcp_and_skills():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "## Install\n" in readme
    install = readme.split("## Install", 1)[1].split("## ", 1)[0]
    assert "pip install pyxsd" in install
    assert "pip install 'pyxsd[mcp]'" in install
    assert "npx skills add knorby/pyxsd" in install
    config = json.loads(install.split("```json", 1)[1].split("```", 1)[0])
    assert config == {
        "mcpServers": {
            "pyxsd": {
                "command": "uvx",
                "args": ["--from", "pyxsd[mcp]", "pyxsd-mcp"],
            }
        }
    }


@pytest.mark.parametrize("launch", ["module", "registry"])
def test_documented_stdio_workflow_runs_against_the_installed_entry_point(tmp_path, launch):
    async def scenario():
        parameters = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "pyxsd.mcp",
                "--no-persist",
                "--execution-backend",
                "trusted-local",
            ],
            cwd=tmp_path,
        )
        if launch == "registry":
            if shutil.which("uvx") is None:
                pytest.skip("uvx is not installed")
            wheel = _installed_wheel(tmp_path)
            _assert_wheel_resources(wheel)
            # Run the built wheel through uvx, with --refresh so a rebuilt
            # wheel at the same version cannot be served from uv's cache. The
            # `pyxsd mcp` command matches the registry package's positional
            # entry point without letting an already-published package shadow
            # the local artifact.
            parameters = StdioServerParameters(
                command=shutil.which("uvx"),
                args=[
                    "--refresh",
                    "--from",
                    f"{wheel}[mcp]",
                    "pyxsd",
                    "mcp",
                    "--no-persist",
                    "--execution-backend",
                    "trusted-local",
                ],
                env={"UV_ISOLATED": "1"},
                cwd=tmp_path,
            )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            with anyio.fail_after(30):
                initialized = await client.initialize()
                assert initialized.capabilities.tools is not None
                created = await client.call_tool(
                    "pyxsd_manage_workspace",
                    {"action": "create"},
                )
                workspace = created.structured_content["data"]["id"]
                await client.call_tool(
                    "pyxsd_put_files",
                    {
                        "workspace_id": workspace,
                        "files": [
                            {
                                "path": "order.xsd",
                                "text": (
                                    '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
                                    '<xs:element name="order" type="xs:int"/></xs:schema>'
                                ),
                            },
                            {"path": "order.xml", "text": "<order>42</order>"},
                        ],
                    },
                )
                validated = await client.call_tool(
                    "pyxsd_validate_document",
                    {
                        "workspace_id": workspace,
                        "document": {"path": "order.xml"},
                        "schema_ref": {"source": {"path": "order.xsd"}},
                    },
                )
                assert validated.structured_content["data"]["valid"] is True
                saved = await client.call_tool(
                    "pyxsd_put_files",
                    {
                        "workspace_id": workspace,
                        "files": [
                            {
                                "path": "main.xsl",
                                "text": (
                                    '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" '
                                    'version="3.0"><xsl:template name="start">'
                                    "<out>installed</out></xsl:template></xsl:stylesheet>"
                                ),
                            }
                        ],
                    },
                )
                assert saved.is_error is False, saved
                preview = await client.call_tool(
                    "pyxsd_preview_transform",
                    {
                        "workspace_id": workspace,
                        "transform": {
                            "kind": "xslt",
                            "stylesheet": {"path": "main.xsl"},
                            "initial_template": "start",
                            "method": "text",
                        },
                    },
                )
                assert preview.is_error is False, preview
                record = preview.structured_content["data"]
                artifact = await client.call_tool(
                    "pyxsd_read_artifact", {"artifact_id": record["candidate"]["id"]}
                )
                content = base64.b64decode(artifact.structured_content["data"]["data"])
                assert content == b"installed"
                assert record["candidate"]["digest"] == hashlib.sha256(content).hexdigest()
        assert not (tmp_path / ".pyxsd").exists()

    anyio.run(scenario)


@pytest.mark.parametrize("launch", ["module", "registry"])
def test_installed_artifact_executes_clean_xslt_with_disabled_backend(tmp_path, launch):
    fixtures = ROOT / "tests/fixtures/xslt/docs"

    async def scenario():
        if launch == "registry":
            if shutil.which("uvx") is None:
                pytest.skip("uvx is not installed")
            wheel = _installed_wheel(tmp_path)
            _assert_wheel_resources(wheel)
            parameters = StdioServerParameters(
                command=shutil.which("uvx"),
                args=[
                    "--refresh",
                    "--from",
                    f"{wheel}[mcp]",
                    "pyxsd",
                    "mcp",
                    "--no-persist",
                ],
                env={"UV_ISOLATED": "1"},
                cwd=tmp_path,
            )
        else:
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "pyxsd.mcp", "--no-persist"],
                cwd=tmp_path,
            )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            with anyio.fail_after(60):
                initialized = await client.initialize()
                assert initialized.capabilities.tools is not None
                names = {tool.name for tool in (await client.list_tools()).tools}
                assert {
                    "pyxsd_preview_transform",
                    "pyxsd_read_artifact",
                    "pyxsd_schematron_validate",
                    "pyxsd_schematron_validate_documents",
                } <= names
                uri = "pyxsd://skills/pyxsd-xslt/SKILL.md"
                assert uri in {
                    str(resource.uri) for resource in (await client.list_resources()).resources
                }
                (resource,) = (await client.read_resource(uri)).contents
                assert isinstance(resource, types.TextResourceContents)
                assert resource.text == (ROOT / "src/pyxsd/skills/pyxsd-xslt/SKILL.md").read_text(
                    encoding="utf-8"
                )
                created = await client.call_tool(
                    "pyxsd_manage_workspace",
                    {"action": "create"},
                )
                workspace = created.structured_content["data"]["id"]
                saved = await client.call_tool(
                    "pyxsd_put_files",
                    {
                        "workspace_id": workspace,
                        "files": [
                            {"path": name, "text": (fixtures / name).read_text(encoding="utf-8")}
                            for name in (
                                "orders.xml",
                                "orders.xsd",
                                "summary.xsd",
                                "report.xsl",
                                "shared/common.xsl",
                            )
                        ],
                    },
                )
                assert saved.is_error is False, saved
                preview = await client.call_tool(
                    "pyxsd_preview_transform",
                    {
                        "workspace_id": workspace,
                        "document": {"path": "orders.xml"},
                        "source_schema": {"source": {"path": "orders.xsd"}},
                        "target_schema": {"source": {"path": "summary.xsd"}},
                        "transform": {
                            "kind": "xslt",
                            "stylesheet": {"path": "report.xsl"},
                            "resources": [{"path": "shared/common.xsl"}],
                            "parameters": {"Q{urn:example}mode": "full"},
                            "static_parameters": {"{urn:example}debug": "true"},
                            "output_uri": "https://example.test/output/",
                        },
                    },
                )
                assert preview.is_error is False, preview
                record = preview.structured_content["data"]
                artifact = await client.call_tool(
                    "pyxsd_read_artifact", {"artifact_id": record["candidate"]["id"]}
                )
                content = base64.b64decode(artifact.structured_content["data"]["data"])
                assert content == b"<summary>2</summary>"
                assert record["valid"] is True
                assert record["candidate"]["digest"] == hashlib.sha256(content).hexdigest()
                (secondary,) = record["xslt"]["secondary"]
                assert secondary["uri"] == "https://example.test/output/detail.txt"
                assert len(record["xslt"]["messages"]) == 1
                artifact = await client.call_tool(
                    "pyxsd_read_artifact", {"artifact_id": secondary["artifact"]["id"]}
                )
                assert base64.b64decode(artifact.structured_content["data"]["data"]) == b"full"
                refused = await client.call_tool(
                    "pyxsd_preview_transform",
                    {
                        "workspace_id": workspace,
                        "document": {"path": "orders.xml"},
                        "source_schema": {"source": {"path": "orders.xsd"}},
                        "transform": {
                            "kind": "python",
                            "source": ("def transform(document, context):\n    return None\n"),
                        },
                    },
                )
                assert refused.is_error is True
                assert refused.structured_content["data"]["fault"]["code"] == (
                    "execution_unavailable"
                )
        assert not (tmp_path / ".pyxsd").exists()
        assert not (tmp_path / "detail.txt").exists()

    anyio.run(scenario)


def test_guide_python_client_is_complete(tmp_path):
    guide = (ROOT / "docs/mcp.md").read_text(encoding="utf-8")
    blocks = guide.split("```python\n")[1:]
    assert blocks, "Supply a complete Python client interaction"
    script = tmp_path / "client.py"
    script.write_text(blocks[0].split("```", 1)[0], encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "valid: True"
    assert not (tmp_path / ".pyxsd").exists()
