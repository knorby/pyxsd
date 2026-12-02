"""Real SDK clients initialize and use the subprocess stdio server."""

import base64
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from mcp.client.stdio import stdio_client
from tests.mcp.test_exploration import VALID, XSD
from tests.mcp.test_server import create_workspace, structured

from mcp import ClientSession, StdioServerParameters
from pyxsd import __version__


def test_stdio_initialization_discovery_workflow_logs_and_teardown(tmp_path):
    async def scenario():
        logs = (tmp_path / "stderr.log").open("w+")
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "pyxsd.mcp", "--state-dir", str(tmp_path / "state")],
            cwd=str(tmp_path),
        )
        async with (
            stdio_client(parameters, errlog=logs) as streams,
            ClientSession(*streams) as client,
        ):
            initialized = await client.initialize()
            assert initialized.server_info.name == "pyxsd"
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "pyxsd_validate_document" in names
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "schema.xsd", "text": XSD},
                        {"path": "document.xml", "text": VALID},
                    ],
                },
            )
            result = await client.call_tool(
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "document.xml"},
                    "schema_ref": {"source": {"path": "schema.xsd"}},
                },
            )
            assert structured(result)["data"]["valid"] is True
        logs.seek(0)
        rendered = logs.read()
        logs.close()
        assert "Traceback" not in rendered
        assert "<root>" not in rendered
        assert "validate_document" in rendered

    anyio.run(scenario)


def test_main_missing_extra_is_actionable(monkeypatch, capsys):
    import builtins

    from pyxsd.mcp.__main__ import main

    for module in list(sys.modules):
        if module == "mcp" or module.startswith("mcp.") or module == "pyxsd.mcp.server":
            monkeypatch.delitem(sys.modules, module, raising=False)
    original = builtins.__import__

    def missing(name, *args, **kwargs):
        if name == "mcp" or name.startswith("mcp."):
            raise ModuleNotFoundError("No module named 'mcp'", name="mcp")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing)
    assert main([]) == 2
    captured = capsys.readouterr()
    assert "pyxsd[mcp]" in captured.err
    assert "Traceback" not in captured.err


def test_main_run_configuration_errors_and_module_exit(tmp_path, monkeypatch, capsys):
    import runpy

    from pyxsd.mcp import __main__ as entrypoint
    from pyxsd.mcp import server
    from pyxsd.mcp.__main__ import main
    from pyxsd.mcp.errors import ToolError

    seen = []
    monkeypatch.setattr(server, "run", seen.append)
    assert (
        main(["--state-dir", str(tmp_path / "state"), "--source-root", str(tmp_path / "source")])
        == 0
    )
    assert seen[0].source_root == tmp_path / "source"

    def denied(_settings):
        raise ToolError("denied", "Denied")

    monkeypatch.setattr(server, "run", denied)
    assert main([]) == 2
    assert "denied" in capsys.readouterr().err

    def interrupted(_settings):
        raise KeyboardInterrupt

    monkeypatch.setattr(server, "run", interrupted)
    assert main([]) == 130

    monkeypatch.setattr(sys, "argv", ["pyxsd-mcp", "--version"])
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(Path(entrypoint.__file__), run_name="__main__")
    assert exited.value.code == 0


def test_main_reraises_unrelated_import_error(monkeypatch):
    from pyxsd.mcp.__main__ import main

    monkeypatch.setitem(sys.modules, "pyxsd.mcp.server", None)
    with pytest.raises(ModuleNotFoundError):
        main([])


def test_main_rejects_removed_http_options(tmp_path):
    from pyxsd.mcp.__main__ import main

    with pytest.raises(SystemExit):
        main(["--transport", "stdio", "--state-dir", str(tmp_path)])
    assert not (tmp_path / "state").exists()


def test_cli_execution_group_is_always_registered(tmp_path, monkeypatch):
    from pyxsd.mcp import server
    from pyxsd.mcp.__main__ import main

    settings = []
    monkeypatch.setattr(server, "run", settings.append)
    assert main(["--state-dir", str(tmp_path)]) == 0
    assert settings[-1].execution_backend == "disabled"
    assert settings[-1].enabled_groups == {"exploration", "workspaces", "execution"}
    assert main(["--state-dir", str(tmp_path), "--execution-backend", "trusted-local"]) == 0
    assert settings[-1].execution_backend == "trusted-local"
    assert settings[-1].enabled_groups == {"exploration", "workspaces", "execution"}
    monkeypatch.setenv("PYXSD_MCP_EXECUTION_BACKEND", "trusted-local")
    assert main(["--state-dir", str(tmp_path)]) == 0
    assert settings[-1].execution_backend == "trusted-local"
    assert main(["--state-dir", str(tmp_path), "--execution-backend", "disabled"]) == 0
    assert settings[-1].execution_backend == "disabled"
    assert settings[-1].enabled_groups == {"exploration", "workspaces", "execution"}


def test_cli_disabled_backend_runs_clean_xslt_and_refuses_python(tmp_path):
    async def scenario():
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "pyxsd.mcp", "--no-persist"],
            cwd=tmp_path,
        )
        async with (
            stdio_client(parameters) as streams,
            ClientSession(*streams) as client,
        ):
            await client.initialize()
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "pyxsd_preview_transform" in names
            workspace = await create_workspace(client)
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
                        {
                            "path": "main.xsl",
                            "text": (
                                '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" '
                                'version="3.0"><xsl:template name="start">'
                                "<out>clean</out></xsl:template></xsl:stylesheet>"
                            ),
                        },
                    ],
                },
            )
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
            assert base64.b64decode(artifact.structured_content["data"]["data"]) == b"clean"
            refused = await client.call_tool(
                "pyxsd_preview_transform",
                {
                    "workspace_id": workspace,
                    "document": {"path": "order.xml"},
                    "source_schema": {"source": {"path": "order.xsd"}},
                    "transform": {
                        "kind": "python",
                        "source": ("def transform(document, context):\n    return None\n"),
                    },
                },
            )
            assert refused.is_error is True
            assert refused.structured_content["data"]["fault"]["code"] == "execution_unavailable"
        assert not (tmp_path / ".pyxsd").exists()

    anyio.run(scenario)


def test_execution_backend_environment_precedence():
    from pyxsd.mcp.__main__ import _resolve_execution_backend

    assert _resolve_execution_backend(cli_value=None, environment={}) == "disabled"
    assert (
        _resolve_execution_backend(
            cli_value=None, environment={"PYXSD_MCP_EXECUTION_BACKEND": "trusted-local"}
        )
        == "trusted-local"
    )
    assert (
        _resolve_execution_backend(
            cli_value="disabled", environment={"PYXSD_MCP_EXECUTION_BACKEND": "trusted-local"}
        )
        == "disabled"
    )
    assert (
        _resolve_execution_backend(
            cli_value=None, environment={"PYXSD_MCP_EXECUTION_BACKEND": "  "}
        )
        == "disabled"
    )


def test_resource_limits_default_to_disabled_and_enable_current_defaults():
    from pyxsd.mcp.__main__ import _resolve_resource_limits

    disabled = _resolve_resource_limits(cli_value=None, overrides=(), environment={})
    assert disabled.enforced is False
    assert disabled.xml_file_bytes is None
    assert disabled.workers is None

    enabled = _resolve_resource_limits(cli_value="enabled", overrides=(), environment={})
    assert enabled.enforced is True
    assert enabled.xml_file_bytes == 64 * 2**20
    assert enabled.workers == 4


def test_resource_limit_override_precedence_and_environment_toggle():
    from pyxsd.mcp.__main__ import _resolve_resource_limits

    resolved = _resolve_resource_limits(
        cli_value=None,
        overrides=("xml_file_bytes=11",),
        environment={
            "PYXSD_MCP_RESOURCE_LIMITS": "enabled",
            "PYXSD_MCP_XML_FILE_BYTES": "10",
            "PYXSD_MCP_CORPUS_FILES": "12",
        },
    )
    assert resolved.enforced is True
    assert resolved.xml_file_bytes == 11
    assert resolved.corpus_files == 12

    disabled = _resolve_resource_limits(
        cli_value="disabled",
        overrides=(),
        environment={"PYXSD_MCP_RESOURCE_LIMITS": "enabled"},
    )
    assert disabled.enforced is False
    assert disabled.xml_file_bytes is None


@pytest.mark.parametrize(
    ("overrides", "environment"),
    [
        (("xml_file_bytes=1",), {}),
        ((), {"PYXSD_MCP_XML_FILE_BYTES": "1"}),
        (("unknown=1",), {"PYXSD_MCP_RESOURCE_LIMITS": "enabled"}),
        (("workers=0",), {"PYXSD_MCP_RESOURCE_LIMITS": "enabled"}),
        (("xml_file_bytes=1.5",), {"PYXSD_MCP_RESOURCE_LIMITS": "enabled"}),
        (("xml_file_bytes",), {"PYXSD_MCP_RESOURCE_LIMITS": "enabled"}),
    ],
)
def test_invalid_resource_limit_override_fails_before_startup(overrides, environment, monkeypatch):
    from pyxsd.mcp import server
    from pyxsd.mcp.__main__ import main

    def forbidden(_settings):
        raise AssertionError("server must not start")

    monkeypatch.setattr(server, "run", forbidden)
    for name in list(environment):
        monkeypatch.setenv(name, environment[name])
    with pytest.raises(SystemExit) as exited:
        main(["--limit", *overrides] if overrides else [])
    assert exited.value.code == 2


@pytest.mark.parametrize("value", ["1", "true", "on"])
def test_invalid_resource_limits_toggle_fails_before_startup(value, monkeypatch):
    from pyxsd.mcp import server
    from pyxsd.mcp.__main__ import main

    def forbidden(_settings):
        raise AssertionError("server must not start")

    monkeypatch.setattr(server, "run", forbidden)
    monkeypatch.setenv("PYXSD_MCP_RESOURCE_LIMITS", value)
    with pytest.raises(SystemExit) as exited:
        main([])
    assert exited.value.code == 2


def test_invalid_resource_limits_environment_fails_even_with_cli_override(monkeypatch):
    from pyxsd.mcp import server
    from pyxsd.mcp.__main__ import main

    def forbidden(_settings):
        raise AssertionError("server must not start")

    monkeypatch.setattr(server, "run", forbidden)
    monkeypatch.setenv("PYXSD_MCP_RESOURCE_LIMITS", "invalid")
    with pytest.raises(SystemExit) as exited:
        main(["--resource-limits", "enabled"])
    assert exited.value.code == 2


def test_invalid_resource_limits_cli_value_is_rejected_directly():
    from pyxsd.mcp.__main__ import _resolve_resource_limits

    with pytest.raises(ValueError, match="must be one of"):
        _resolve_resource_limits("invalid", (), {})


@pytest.mark.parametrize("value", ["1", "true", "sandbox"])
def test_invalid_execution_backend_environment_fails_before_startup(value, monkeypatch):
    from pyxsd.mcp import server
    from pyxsd.mcp.__main__ import main

    def forbidden(_settings):
        raise AssertionError("server must not start")

    monkeypatch.setattr(server, "run", forbidden)
    monkeypatch.setenv("PYXSD_MCP_EXECUTION_BACKEND", value)
    with pytest.raises(SystemExit) as exited:
        main([])
    assert exited.value.code == 2


def test_main_version_does_not_require_sdk(capsys):
    from pyxsd.mcp.__main__ import main

    assert main(["--version"]) == 0
    assert __version__ in capsys.readouterr().out
