"""Formula-constrained discovered routes through trusted MCP execution."""

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_pipeline_execution import _InProcessCleanPool, _InProcessTrusted, pdf_files
from tests.mcp.test_pipeline_tools import (
    PIPELINE_EXPLORATION,
    PIPELINE_WORKSPACES,
    PROFILE_ID,
    SCHEMA_RES,
    TO_PDF_ID,
    TO_XHTML_ID,
    UBL_ID,
    XHTML_ID,
    base_files,
    call,
    manifest_text,
    upload_files,
)
from tests.mcp.test_pipeline_worker import direct, make_config, make_operation, make_scene
from tests.mcp.test_server import connected, create_workspace, structured
from tests.pipeline.test_formula_routes import (
    ALTERNATE,
    BAR,
    DIRECT,
    DIRECT_STEP,
    ENABLE_CLI,
    FOO,
    FOO_HTML,
    FORMULA,
    STYLESHEET,
    VIA_BAR_HTML,
    VIA_HTML_FOO,
    Calls,
    Converter,
    formula_files,
    preservation_manifest,
)
from tests.providers.provider_fakes import Point, entry_point
from tests.test_pipeline_cli import install_catalog, simple_catalog

from pydantic import ValidationError
from pyxsd import pipeline_cli
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.pipeline_service import CatalogLockRequest, PipelineRoutesRequest

FORMULA_PROFILE = "catalog:demo/profile/bar-profile@1"
INPUT_XML = '<bar xmlns="urn:demo:bar"><id>one</id><value>2</value></bar>'


def _content(files=None):
    content = dict(formula_files() if files is None else files)
    content.setdefault("input.xml", INPUT_XML)
    return content


def _mcp_files(files=None):
    return {
        name: data.decode("ascii") if isinstance(data, bytes) else data
        for name, data in _content(files).items()
    }


def _scene_files(files=None):
    return {
        name: data.encode("ascii") if isinstance(data, str) else data
        for name, data in _content(files).items()
    }


def _write_files(directory, files=None):
    for name, data in _content(files).items():
        path = directory / name
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)


def _by_chain(routes, chain):
    return next(
        item
        for item in (*routes["available"], *routes["blocked"])
        if tuple(step["transform_id"] for step in item["steps"]) == chain
    )


def test_mcp_catalog_overrides_are_per_call_and_reach_each_operation(tmp_path, monkeypatch):
    install_catalog(monkeypatch, simple_catalog("ubl"), include_core=True)

    async def scenario():
        async with connected(tmp_path) as (client, services):
            for tool in (await client.list_tools()).tools:
                if tool.name in PIPELINE_EXPLORATION | PIPELINE_WORKSPACES:
                    assert tool.input_schema["properties"]["catalog_overrides"]["maxItems"] == 32
                    assert "implementation" not in tool.input_schema["properties"]

            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            workspace_args = {
                "workspace_id": workspace,
                "catalog_manifests": [{"path": "catalog.toml"}],
            }
            common = dict(workspace_args, catalog_overrides=[UBL_ID, PROFILE_ID])
            shown = {"action": "show", "ref": UBL_ID}

            async def ok(name, args, **fields):
                result = await client.call_tool(name, dict(args, **fields))
                assert not result.is_error, result.content
                return structured(result)["data"]

            record = await ok("pyxsd_catalog_records", common, **shown)
            assert record["record"]["media_type"] == "application/xml"
            await ok("pyxsd_providers", common)
            await ok("pyxsd_catalog_fetch", common, refs=[SCHEMA_RES])
            await ok("pyxsd_catalog_verify", common, refs=[SCHEMA_RES])
            created = await ok(
                "pyxsd_catalog_lock", common, action="create", profile=PROFILE_ID, refs=[SCHEMA_RES]
            )
            lock = created["lock_json"]
            verified = await ok("pyxsd_catalog_lock", common, action="verify", lock_json=lock)
            assert verified["changes"] == []
            await upload_files(client, workspace, {"catalog.toml": manifest_text(revision="2")})
            updated = await ok(
                "pyxsd_catalog_lock", common, action="update", lock_json=lock, refs=[SCHEMA_RES]
            )
            assert updated["changes"]
            await ok("pyxsd_catalog_lock", common, action="verify", lock_json=updated["lock_json"])
            result, payload = await call(
                client, "pyxsd_catalog_lock", dict(workspace_args, action="verify", lock_json=lock)
            )
            assert result.is_error
            assert "competing definitions" in payload["data"]["fault"]["message"]

            original_run = services.pipeline.pool.run

            async def capture_config(operation, *, deadline):
                assert operation.config.catalog_overrides == (UBL_ID, PROFILE_ID)
                assert not hasattr(operation.config, "implementation")
                reply = await original_run(operation, deadline=deadline)
                assert reply.role == "clean"
                return reply

            monkeypatch.setattr(services.pipeline.pool, "run", capture_config)
            pipeline = dict(common, document={"path": "invoice.xml"})
            inspected = await ok("pyxsd_pipeline_inspect", pipeline, source_format=UBL_ID)
            assert inspected["inspection"]["selected"] is not None
            await ok("pyxsd_pipeline_compile", pipeline, profile=PROFILE_ID)
            route_args = dict(pipeline, source_format=UBL_ID, target_format=XHTML_ID)
            routes = await ok("pyxsd_pipeline_routes", route_args)
            (route,) = routes["routes"]["available"]
            await ok("pyxsd_pipeline_run", route_args, route_id=route["id"], outputs=["out.xml"])

            result, payload = await call(
                client, "pyxsd_catalog_records", dict(workspace_args, **shown)
            )
            assert result.is_error
            assert "competing definitions" in payload["data"]["fault"]["message"]

    anyio.run(scenario)


@pytest.mark.parametrize("installed_claims_override", [False, True])
def test_mcp_rejects_overrides_on_installed_definitions(
    tmp_path, monkeypatch, installed_claims_override
):
    installed_id = "catalog:demo/format/installed@1"
    install_catalog(
        monkeypatch, simple_catalog(), overrides=[installed_id] if installed_claims_override else []
    )

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            result, payload = await call(
                client,
                "pyxsd_catalog_records",
                {
                    "workspace_id": workspace,
                    "catalog_manifests": [{"path": "catalog.toml"}],
                    "catalog_overrides": [installed_id],
                },
            )
            assert result.is_error
            message = payload["data"]["fault"]["message"]
            if installed_claims_override:
                assert "installed sources must not declare overrides" in message
            else:
                assert "does not define it" in message

    anyio.run(scenario)


def test_request_models_reject_implementation_selectors():
    implementation = "catalog:demo/implementation/legacy@1"
    with pytest.raises(ValidationError):
        PipelineRoutesRequest(
            workspace_id="ws",
            document={"path": "input.xml"},
            target_format=FOO,
            implementation=implementation,
        )
    with pytest.raises(ValidationError):
        CatalogLockRequest(
            workspace_id="ws",
            action="create",
            formula=FORMULA,
            implementation=implementation,
        )


def test_clean_formula_route_blocks_trusted_adapter_without_loading(tmp_path, monkeypatch, capsys):
    def forbidden():
        pytest.fail("clean work must not load an installed provider")

    point = Point(entry_point("demo:provider", f"{__name__}:forbidden"), forbidden)
    monkeypatch.setattr(
        "pyxsd.providers.registry.importlib.metadata.entry_points",
        lambda *, group: (point,) if group == "pyxsd.providers" else (),
    )
    _write_files(tmp_path)
    from pyxsd.providers import ProviderRegistry

    with monkeypatch.context() as cli_patch:
        cli_patch.setattr(
            pipeline_cli,
            "_make_provider_registry",
            lambda catalog, _: ProviderRegistry(catalog=catalog, entry_points=lambda: ()),
        )
        status = pipeline_cli.main(
            [
                "pipeline",
                "routes",
                str(tmp_path / "input.xml"),
                "--to",
                FOO,
                "--formula",
                FORMULA,
                "--catalog",
                str(tmp_path / "catalog.toml"),
                "--json",
            ]
        )
    assert status == 0
    cli_payload = json.loads(capsys.readouterr().out)
    from_cli = _by_chain(cli_payload, (DIRECT_STEP,))
    assert "implementation_id" not in from_cli
    assert from_cli["formula_id"] == FORMULA
    assert from_cli["step_transports"] == ["in-process"]
    assert [item["catalog_id"] for item in from_cli["intermediate_formats"]] == [BAR, FOO]

    scene = make_scene(tmp_path, files=_scene_files())
    config = make_config(
        scene,
        document="input.xml",
        source_format=BAR,
        target_format=FOO,
        formula=FORMULA,
    )
    direct_result = direct(make_operation(scene, config, "routes"))
    direct_candidate = _by_chain(direct_result["routes"], (DIRECT_STEP,))
    assert direct_candidate["remediation"] == from_cli["remediation"]
    assert not point.load.arguments
    worker_out = tmp_path / "worker-out"
    worker_out.mkdir()
    with pytest.raises(ToolError) as worker_blocked:
        direct(
            make_operation(
                scene,
                config,
                "run",
                route_id=direct_candidate["id"],
                outputs=("foo.xml",),
                output_directory=str(worker_out),
            )
        )
    assert worker_blocked.value.fault.code == "route-blocked"
    worker_setup = worker_blocked.value.fault.details["setup"]
    assert worker_setup["formula"] == FORMULA
    assert any(item["id"] == direct_candidate["id"] for item in worker_setup["routes"])
    assert list(worker_out.iterdir()) == []

    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, _mcp_files())
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
            }
            result, payload = await call(
                client,
                "pyxsd_pipeline_routes",
                dict(common, formula=FORMULA),
            )
            assert not result.is_error
            routes = payload["data"]["routes"]
            candidate = _by_chain(routes, (DIRECT_STEP,))
            assert "implementation_id" not in candidate
            assert candidate["formula_id"] == FORMULA
            assert [step["transform_id"] for step in candidate["steps"]] == [DIRECT_STEP]
            assert candidate["step_transports"] == ["in-process"]
            assert [item["catalog_id"] for item in candidate["intermediate_formats"]] == [BAR, FOO]
            assert "not installed" in candidate["remediation"][0]["summary"]
            assert candidate["remediation"] == from_cli["remediation"]

            setup = payload["data"]["setup"]
            assert setup["formula"] == FORMULA
            assert setup["profile"] == FORMULA_PROFILE
            assert setup["providers"][0]["state"] != "available"
            setup_route = next(item for item in setup["routes"] if item["id"] == candidate["id"])
            assert setup_route["state"] == "blocked"
            assert setup_route["steps"][0]["transform_id"] == DIRECT_STEP
            assert setup_route["steps"][0]["transport"] == "in-process"
            assert setup_route["intermediate_formats"] == [BAR, FOO]
            assert setup_route["instructions"]

            before = await services.outputs.list()
            run = await client.call_tool(
                "pyxsd_pipeline_run", dict(common, route_id=candidate["id"], outputs=["foo.xml"])
            )
            assert run.is_error
            fault = structured(run)["data"]["fault"]
            assert fault["code"] == "route-blocked"
            assert candidate["id"] in fault["message"]
            assert (
                candidate["remediation"][0]["summary"]
                in fault["details"]["error"]["remediation"]["summary"]
            )
            assert fault["details"]["setup"]["formula"] == FORMULA
            assert any(
                item["id"] == candidate["id"] for item in fault["details"]["setup"]["routes"]
            )
            assert await services.outputs.list() == before
            assert not point.load.arguments

    anyio.run(scenario)


def test_no_hook_adapter_blocks_mcp_routes_and_setup_projection(tmp_path, monkeypatch):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.pipeline_worker import execute_pipeline

    calls: Calls = []
    converter = Converter(calls)
    nohook = SimpleNamespace(probe=converter.probe, transform=converter.transform)
    point = Point(entry_point("demo:provider", f"{__name__}:nohook"), lambda: nohook)
    monkeypatch.setattr(
        "pyxsd.providers.registry.importlib.metadata.entry_points",
        lambda *, group: (point,) if group == "pyxsd.providers" else (),
    )
    files = formula_files()
    files["catalog.toml"] = files["catalog.toml"].replace(
        ', requirements = ["requirement/alternate-enabled@1"]', ""
    )
    scene = make_scene(tmp_path, files=_scene_files(files))
    config = make_config(
        scene,
        document="input.xml",
        source_format=BAR,
        target_format=FOO,
        formula=FORMULA,
    )
    result = execute_pipeline(make_operation(scene, config, "routes"), Limits(), trusted=True)
    listed = result["routes"]
    assert listed["available"] == []
    blocked_chains = {
        tuple(step["transform_id"] for step in item["steps"]) for item in listed["blocked"]
    }
    assert {(DIRECT_STEP,), (VIA_BAR_HTML, VIA_HTML_FOO)} <= blocked_chains
    setup = result["setup"]
    assert setup["routes"]
    assert all(route["state"] == "blocked" for route in setup["routes"])
    assert setup["modes"]
    assert all(mode["state"] == "blocked" for mode in setup["modes"])
    assert setup["providers"][0]["state"] == "available"
    provider_commands = [
        item["command"] for provider in setup["providers"] for item in provider["instructions"]
    ]
    assert any("unavailable under the resource policy" in command for command in provider_commands)
    direct_route = _by_chain(listed, (DIRECT_STEP,))
    assert direct_route["status"] == "blocked"

    route_out = tmp_path / "route-out"
    route_out.mkdir()
    with pytest.raises(ToolError) as raised:
        execute_pipeline(
            make_operation(
                scene,
                config,
                "run",
                route_id=direct_route["id"],
                outputs=("foo.xml",),
                output_directory=str(route_out),
            ),
            Limits(),
            trusted=True,
        )
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    assert fault.details["setup"]["routes"][0]["state"] == "blocked"
    assert all(mode["state"] == "blocked" for mode in fault.details["setup"]["modes"])
    assert list(route_out.iterdir()) == []

    chain_out = tmp_path / "chain-out"
    chain_out.mkdir()
    chain_config = make_config(
        scene,
        document="input.xml",
        source_format=BAR,
        target_format=FOO,
        profile=FORMULA_PROFILE,
    )
    with pytest.raises(ToolError) as raised:
        execute_pipeline(
            make_operation(
                scene,
                chain_config,
                "run",
                transform_ids=(DIRECT_STEP,),
                outputs=("foo.xml",),
                output_directory=str(chain_out),
            ),
            Limits(),
            trusted=True,
        )
    chain_fault = raised.value.fault
    assert chain_fault.code == "route-blocked"
    assert chain_fault.details["setup"]["routes"][0]["state"] == "blocked"
    assert all(mode["state"] == "blocked" for mode in chain_fault.details["setup"]["modes"])
    assert list(chain_out.iterdir()) == []
    assert not calls


def test_formula_route_artifact_through_trusted_worker(tmp_path, monkeypatch):
    calls: Calls = []
    converter = Converter(calls)
    point = Point(entry_point("demo:provider", f"{__name__}:converter"), lambda: converter)
    monkeypatch.setattr(
        "pyxsd.providers.registry.importlib.metadata.entry_points",
        lambda *, group: (point,) if group == "pyxsd.providers" else (),
    )
    monkeypatch.setenv(ENABLE_CLI, "test")

    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            files = formula_files()
            files["catalog.toml"] = files["catalog.toml"].replace(
                ', requirements = ["requirement/alternate-enabled@1"]', ""
            )
            await upload_files(client, workspace, _mcp_files(files))
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
            }
            _, listed = await call(client, "pyxsd_pipeline_routes", {**common, "formula": FORMULA})
            listed_routes = listed["data"]["routes"]
            assert {
                tuple(step["transform_id"] for step in item["steps"])
                for item in (*listed_routes["available"], *listed_routes["blocked"])
            } >= {(DIRECT_STEP,), (ALTERNATE,), (VIA_BAR_HTML, VIA_HTML_FOO)}
            direct_route = _by_chain(listed_routes, (DIRECT_STEP,))
            indirect_route = _by_chain(listed_routes, (VIA_BAR_HTML, VIA_HTML_FOO))
            assert [step["transform_id"] for step in indirect_route["steps"]] == [
                VIA_BAR_HTML,
                VIA_HTML_FOO,
            ]
            assert indirect_route["step_transports"] == ["in-process", "in-process"]
            assert [item["catalog_id"] for item in indirect_route["intermediate_formats"]] == [
                BAR,
                FOO_HTML,
                FOO,
            ]

            run = {**common, "route_id": direct_route["id"], "outputs": ["foo.xml"]}
            reject_result = await client.call_tool(
                "pyxsd_pipeline_run",
                {**run, "formula": FORMULA, "implementation": ALTERNATE},
            )
            assert reject_result.is_error
            assert not trusted.calls and not point.load.arguments

            result, payload = await call(client, "pyxsd_pipeline_run", run)
            assert not result.is_error, payload
            (artifact,) = payload["artifacts"]
            content = await services.outputs.read(artifact["id"], offset=0, length=artifact["size"])
            assert b"<foo" in content
            provenance = payload["data"]["result"]["provenance"]
            assert provenance["route_id"] == direct_route["id"]
            assert provenance["formula_id"] == FORMULA
            assert "implementation_id" not in provenance
            assert provenance["transform_ids"] == [DIRECT_STEP]
            assert provenance["step_transports"] == ["in-process"]
            assert [item["catalog_id"] for item in provenance["intermediate_formats"]] == [BAR, FOO]
            assert provenance["transport"] == "in-process"
            assert calls[0][2]["stylesheet"] == STYLESHEET

            alternate_route = _by_chain(listed_routes, (ALTERNATE,))
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {
                    **run,
                    "route_id": alternate_route["id"],
                    "formula": FORMULA,
                },
            )
            assert not result.is_error, payload
            provenance = payload["data"]["result"]["provenance"]
            assert provenance["transform_ids"] == [ALTERNATE]
            assert "implementation_id" not in provenance
            assert calls[-1][0] == ALTERNATE

            indirect_result, indirect_payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**run, "route_id": indirect_route["id"], "formula": FORMULA},
            )
            assert not indirect_result.is_error, indirect_payload
            indirect_provenance = indirect_payload["data"]["result"]["provenance"]
            assert indirect_provenance["transform_ids"] == [VIA_BAR_HTML, VIA_HTML_FOO]
            assert indirect_provenance["step_transports"] == ["in-process", "in-process"]
            assert [item["catalog_id"] for item in indirect_provenance["intermediate_formats"]] == [
                BAR,
                FOO_HTML,
                FOO,
            ]

            converter.fail = True
            before = await services.outputs.list()
            result, payload = await call(client, "pyxsd_pipeline_run", run)
            assert result.is_error
            assert "conversion failed" in payload["data"]["fault"]["message"]
            assert [call[1] for call in calls] == ["in-process"] * 5
            assert len(trusted.calls) == 4
            assert await services.outputs.list() == before

    anyio.run(scenario)


def test_mcp_replay_rejects_changed_package_asset(tmp_path, monkeypatch):
    calls: Calls = []
    converter = Converter(calls)
    point = Point(entry_point("demo:provider", f"{__name__}:converter"), lambda: converter)
    monkeypatch.setattr(
        "pyxsd.providers.registry.importlib.metadata.entry_points",
        lambda *, group: (point,) if group == "pyxsd.providers" else (),
    )
    monkeypatch.setenv(ENABLE_CLI, "test")

    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            files = formula_files()
            files["catalog.toml"] = (
                files["catalog.toml"]
                .replace(
                    'root_local_names = ["bar"]',
                    'root_local_names = ["bar"]\npackage_members = ["style.css"]',
                )
                .replace(', requirements = ["requirement/alternate-enabled@1"]', "")
            )
            files["style.css"] = "body { color: #111111; }\n"
            await upload_files(client, workspace, _mcp_files(files))
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
            }
            result, listed = await call(
                client,
                "pyxsd_pipeline_routes",
                {**common, "formula": FORMULA},
            )
            assert not result.is_error, listed
            candidate = _by_chain(listed["data"]["routes"], (DIRECT_STEP,))

            await upload_files(client, workspace, {"style.css": "body { color: #222222; }\n"})
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": candidate["id"], "outputs": ["foo.xml"]},
            )
            assert result.is_error
            assert payload["data"]["fault"]["code"] == "route-unknown"
            assert not trusted.calls and not calls
            assert not point.load.arguments

    anyio.run(scenario)


def test_known_transform_resource_block_prevents_trusted_handoff(tmp_path):
    files = formula_files()
    files["catalog.toml"] = (
        files["catalog.toml"]
        .replace(
            '[transforms.bar-to-foo-alternate]\nrevision = "1"\ninput = "format/bar-xml@1"\n'
            'output = "format/foo@1"\nprovider = "provider/demo@1"\ncapability = "convert"',
            '[transforms.bar-to-foo-alternate]\nrevision = "1"\ninput = "format/bar-xml@1"\n'
            'output = "format/foo@1"\nprovider = "catalog:pyxsd/provider/xslt@1"\n'
            'capability = "transform.xslt"',
        )
        .replace(
            """modes = [
  { transport = "in-process", requirements = ["requirement/alternate-enabled@1"] },
]""",
            'resources = { missing = "resource/missing@1" }',
        )
        + """
[resources.missing]
revision = "1"
path = "missing.txt"
sha256 = "0000000000000000000000000000000000000000000000000000000000000000"
media_type = "text/plain"
"""
    )
    profile = "catalog:demo/profile/bar-profile@1"

    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await upload_files(client, workspace, _mcp_files(files))
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
                "profile": profile,
            }
            _, listed = await call(
                client,
                "pyxsd_pipeline_routes",
                {**common, "formula": FORMULA},
            )
            candidate = _by_chain(listed["data"]["routes"], (ALTERNATE,))
            assert candidate["status"] == "blocked"
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": candidate["id"], "outputs": ["foo.xml"]},
            )
            assert result.is_error
            assert not trusted.calls
            fault = payload["data"]["fault"]
            assert fault["code"] == "route-blocked"
            assert "resource/missing@1" in fault["message"]
            setup = fault["details"]["setup"]
            assert setup["formula"] == FORMULA
            resource = next(
                item
                for item in setup["resources"]
                if item["resource_id"] == "catalog:demo/resource/missing@1"
            )
            assert resource["state"] == "missing"
            assert any(
                item["command"].endswith("pyxsd catalog fetch catalog:demo/resource/missing@1'.")
                for item in resource["instructions"]
            )

    anyio.run(scenario)


def test_mcp_rejects_formula_filters_without_a_formula_route(tmp_path):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await upload_files(client, workspace, _mcp_files())
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
            }
            rejected = await client.call_tool(
                "pyxsd_pipeline_routes",
                {**common, "implementation": DIRECT},
            )
            assert rejected.is_error
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {
                    **common,
                    "formula": FORMULA,
                    "transform_ids": [DIRECT_STEP],
                    "outputs": ["foo.xml"],
                },
            )
            assert result.is_error
            assert payload["data"]["fault"]["code"] == "formula-selection-invalid"
            assert not trusted.calls

    anyio.run(scenario)


def test_v1_exact_chain_keeps_route_identity_and_no_formula_binding(tmp_path):
    from tests.mcp.test_pipeline_tools import TO_XHTML_ID, UBL_ID, XHTML_ID, pipeline_args

    async def scenario():
        async with connected(tmp_path) as (client, _):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            common = pipeline_args(workspace, source_format=UBL_ID, target_format=XHTML_ID)
            result, listed = await call(client, "pyxsd_pipeline_routes", common)
            assert not result.is_error
            (candidate,) = listed["data"]["routes"]["available"]
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**common, "transform_ids": [TO_XHTML_ID], "outputs": ["result.xml"]},
            )
            assert not result.is_error
            provenance = payload["data"]["result"]["provenance"]
            assert provenance["route_id"] == candidate["id"]
            assert provenance["formula_id"] is None
            assert provenance["transform_ids"] == [TO_XHTML_ID]
            assert provenance["step_transports"] == ["in-process"]
            assert "implementation_id" not in provenance

    anyio.run(scenario)


@pytest.mark.parametrize("builtin", [True, False])
def test_clean_formula_only_runs_the_core_xslt_provider(tmp_path, builtin):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = formula_files()
            files["catalog.toml"] = (
                files["catalog.toml"]
                .replace('"demo:provider"', '"pyxsd.pipeline.xslt:XsltProvider"')
                .replace('["convert", "render"]', '["transform.xslt"]')
                .replace('capability = "convert"', 'capability = "transform.xslt"')
                .replace('capability = "render"', 'capability = "transform.xslt"')
                .replace(', requirements = ["requirement/alternate-enabled@1"]', "")
            )
            provider_id = "catalog:demo/provider/demo@1"
            if builtin:
                provider_id = "catalog:pyxsd/provider/xslt@1"
                files["catalog.toml"] = files["catalog.toml"].replace(
                    '"provider/demo@1"', f'"{provider_id}"'
                )
            await upload_files(client, workspace, _mcp_files(files))
            result, provider = await call(
                client,
                "pyxsd_providers",
                {
                    "workspace_id": workspace,
                    "catalog_manifests": [{"path": "catalog.toml"}],
                    "action": "show",
                    "ref": provider_id,
                },
            )
            assert not result.is_error, provider
            assert provider["data"]["probe"]["available"] is builtin
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
            }
            result, payload = await call(
                client,
                "pyxsd_pipeline_routes",
                {**common, "formula": FORMULA},
            )
            assert not result.is_error
            routes = payload["data"]["routes"]
            direct_candidate = _by_chain(routes, (DIRECT_STEP,))
            indirect_candidate = _by_chain(routes, (VIA_BAR_HTML, VIA_HTML_FOO))
            expected_section = "available" if builtin else "blocked"
            assert direct_candidate["status"] == expected_section
            assert indirect_candidate["status"] == expected_section
            if builtin:
                assert payload["data"]["setup"]["routes"]
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": direct_candidate["id"], "outputs": ["foo.xml"]},
            )
            if builtin:
                assert not result.is_error, payload
                (artifact,) = payload["artifacts"]
                content = await services.outputs.read(
                    artifact["id"], offset=0, length=artifact["size"]
                )
                assert b">one</foo>" in content
                provenance = payload["data"]["result"]["provenance"]
                assert provenance["formula_id"] == FORMULA
                assert provenance["transform_ids"] == [DIRECT_STEP]
                assert provenance["step_transports"] == ["in-process"]
                assert [item["catalog_id"] for item in provenance["intermediate_formats"]] == [
                    BAR,
                    FOO,
                ]
                assert "implementation_id" not in provenance
            else:
                assert result.is_error
                fault = payload["data"]["fault"]
                assert fault["code"] == "route-blocked"
                assert fault["details"]["setup"]["formula"] == FORMULA

    anyio.run(scenario)


class _CloseableInProcessCleanPool(_InProcessCleanPool):
    async def aclose(self):
        return None


def test_mcp_non_formula_route_id_blocked_missing_provider_setup(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            common = {
                "workspace_id": workspace,
                "document": {"path": "invoice.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": UBL_ID,
                "target_format": "catalog:demo/format/pdf@1",
            }
            result, listed = await call(client, "pyxsd_pipeline_routes", common)
            assert not result.is_error, listed
            (blocked,) = listed["data"]["routes"]["blocked"]
            before = await services.outputs.list()
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": blocked["id"], "outputs": ["result.pdf"]},
            )
            assert result.is_error
            fault = payload["data"]["fault"]
            assert fault["code"] == "route-blocked"
            setup = fault["details"]["setup"]
            assert setup["formula"] == blocked["id"]
            (setup_route,) = setup["routes"]
            assert setup_route["id"] == blocked["id"]
            assert setup_route["state"] == "blocked"
            assert [step["transform_id"] for step in setup_route["steps"]] == [TO_PDF_ID]
            assert setup_route["steps"][0]["transport"] == "in-process"
            assert setup_route["steps"][0]["requirement_ids"] == []
            assert setup_route["intermediate_formats"] == [
                UBL_ID,
                "catalog:demo/format/pdf@1",
            ]
            assert setup_route["instructions"]
            assert setup["providers"][0]["state"] == "missing"
            assert setup["modes"][0]["state"] == "blocked"
            assert payload["artifacts"] == []
            assert await services.outputs.list() == before

    anyio.run(scenario)


def test_mcp_non_formula_route_id_blocked_missing_mode_requirement_setup(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = base_files()
            files["catalog.toml"] = (
                files["catalog.toml"].replace(
                    'settings = { stylesheet = "resource/view@1" }',
                    'settings = { stylesheet = "resource/view@1" }\n'
                    'modes = [{ transport = "in-process", '
                    'requirements = ["requirement/missing-service@1"] }]',
                )
                + """
[requirements.missing-service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "PYXSD_TEST_MCP_MISSING_SERVICE" }
setup = { summary = "Configure the missing MCP service." }
"""
            )
            await upload_files(client, workspace, files)
            common = {
                "workspace_id": workspace,
                "document": {"path": "invoice.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": UBL_ID,
                "target_format": XHTML_ID,
            }
            result, listed = await call(client, "pyxsd_pipeline_routes", common)
            assert not result.is_error, listed
            (blocked,) = listed["data"]["routes"]["blocked"]
            before = await services.outputs.list()
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": blocked["id"], "outputs": ["result.xml"]},
            )
            assert result.is_error
            fault = payload["data"]["fault"]
            assert fault["code"] == "route-blocked"
            setup = fault["details"]["setup"]
            assert setup["formula"] == blocked["id"]
            (setup_route,) = setup["routes"]
            assert setup_route["id"] == blocked["id"]
            assert setup_route["state"] == "blocked"
            assert [step["transform_id"] for step in setup_route["steps"]] == [TO_XHTML_ID]
            assert setup_route["steps"][0]["transport"] == "in-process"
            assert setup_route["steps"][0]["requirement_ids"] == [
                "catalog:demo/requirement/missing-service@1"
            ]
            assert any(
                "Configure the missing MCP service." in item["command"]
                for item in setup_route["instructions"]
            )
            assert setup["candidates"][0]["state"] == "missing"
            assert payload["artifacts"] == []
            assert await services.outputs.list() == before

    anyio.run(scenario)


def test_mcp_non_formula_route_id_clean_extension_gate_setup(tmp_path, monkeypatch):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            original_pool = services.pipeline.pool
            services.pipeline.pool = _CloseableInProcessCleanPool(services.pipeline.limits)
            try:
                workspace = await create_workspace(client)
                await upload_files(client, workspace, base_files())
                monkeypatch.setattr(
                    "pyxsd.mcp.pipeline_worker._candidate_has_extensions",
                    lambda *args: True,
                )
                common = {
                    "workspace_id": workspace,
                    "document": {"path": "invoice.xml"},
                    "catalog_manifests": [{"path": "catalog.toml"}],
                    "source_format": UBL_ID,
                    "target_format": XHTML_ID,
                }
                result, listed = await call(client, "pyxsd_pipeline_routes", common)
                assert not result.is_error, listed
                (blocked,) = listed["data"]["routes"]["blocked"]
                before = await services.outputs.list()
                result, payload = await call(
                    client,
                    "pyxsd_pipeline_run",
                    {**common, "route_id": blocked["id"], "outputs": ["result.xml"]},
                )
                assert result.is_error
                fault = payload["data"]["fault"]
                assert fault["code"] == "route-blocked"
                setup = fault["details"]["setup"]
                assert setup["formula"] == blocked["id"]
                (setup_route,) = setup["routes"]
                assert setup_route["id"] == blocked["id"]
                assert setup_route["state"] == "blocked"
                assert setup_route["steps"][0]["transform_id"] == TO_XHTML_ID
                assert setup_route["steps"][0]["transport"] == "in-process"
                assert any(
                    "Extension behavior requires trusted-local execution" in item["command"]
                    for item in setup_route["instructions"]
                )
                assert payload["artifacts"] == []
                assert await services.outputs.list() == before
            finally:
                services.pipeline.pool = original_pool

    anyio.run(scenario)


def test_mcp_formula_blocked_setup_merges_candidate_remediation(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            files = formula_files()
            files["catalog.toml"] = (
                files["catalog.toml"]
                .replace('"provider/demo@1"', '"catalog:pyxsd/provider/xslt@1"')
                .replace('["convert", "render"]', '["transform.xslt"]')
                .replace('capability = "convert"', 'capability = "transform.xslt"')
                .replace('capability = "render"', 'capability = "transform.xslt"')
                .replace(
                    """guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
                    """guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [
  { transport = "in-process", requirements = ["requirement/deferred-tool@1"] },
]

[transforms.bar-to-foo-alternate]""",
                )
                + """
[requirements.deferred-tool]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "demo-deferred" }
setup = { summary = "Install the deferred tool." }
"""
            )
            await upload_files(client, workspace, _mcp_files(files))
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
            }
            result, payload = await call(
                client,
                "pyxsd_pipeline_routes",
                {**common, "formula": FORMULA},
            )
            assert not result.is_error, payload
            candidate = _by_chain(payload["data"]["routes"], (DIRECT_STEP,))
            assert candidate["status"] == "blocked"
            setup = payload["data"]["setup"]
            setup_route = next(item for item in setup["routes"] if item["id"] == candidate["id"])
            assert setup_route["state"] == "blocked"
            commands = [item["command"] for item in setup_route["instructions"]]
            assert any("requires trusted-local execution" in command for command in commands)
            assert "Install the deferred tool." in commands
            deferred = next(
                item
                for item in setup["candidates"]
                if item["requirement_id"] == "catalog:demo/requirement/deferred-tool@1"
            )
            assert deferred["state"] == "unverified"
            assert deferred["evidence"] == "requires trusted-local execution"

    anyio.run(scenario)


def test_mcp_reports_structural_ineligibility_without_a_retry_offer(tmp_path, monkeypatch):
    reason = f"transform {DIRECT} does not preserve lexical-values"
    files = formula_files(preservation_manifest(normalizing="bar-to-foo-direct"))
    scene = make_scene(tmp_path, files=_scene_files(files))
    config = make_config(
        scene,
        document="input.xml",
        source_format=BAR,
        target_format=FOO,
        formula=FORMULA,
    )
    result = direct(make_operation(scene, config, "routes"))
    normalizing = _by_chain(result["routes"], (DIRECT_STEP,))
    indirect = _by_chain(result["routes"], (VIA_BAR_HTML, VIA_HTML_FOO))
    assert normalizing["status"] == "blocked"
    assert normalizing["eligibility"] == "ineligible"
    assert [item["summary"] for item in normalizing["structural_remediation"]] == [reason]
    assert normalizing["remediation"] == normalizing["structural_remediation"]
    assert indirect["eligibility"] == "eligible"
    assert indirect["structural_remediation"] == []
    assert indirect["remediation"] != []
    worker_setup = result["setup"]
    worker_route = next(item for item in worker_setup["routes"] if item["id"] == normalizing["id"])
    assert worker_route["state"] == "ineligible"
    assert [item["command"] for item in worker_route["instructions"]] == [reason]
    worker_out = tmp_path / "worker-out"
    worker_out.mkdir()
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                config,
                "run",
                route_id=normalizing["id"],
                outputs=("foo.xml",),
                output_directory=str(worker_out),
            )
        )
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    assert "requires_trusted" not in fault.details
    assert [item["state"] for item in fault.details["setup"]["routes"]] == ["ineligible"]
    assert list(worker_out.iterdir()) == []

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, _mcp_files(files))
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
            }
            result, payload = await call(
                client, "pyxsd_pipeline_routes", {**common, "formula": FORMULA}
            )
            assert not result.is_error, payload
            listed = _by_chain(payload["data"]["routes"], (DIRECT_STEP,))
            assert listed["eligibility"] == "ineligible"
            assert [item["summary"] for item in listed["structural_remediation"]] == [reason]
            assert (
                _by_chain(payload["data"]["routes"], (VIA_BAR_HTML, VIA_HTML_FOO))["eligibility"]
                == "eligible"
            )
            setup_route = next(
                item for item in payload["data"]["setup"]["routes"] if item["id"] == listed["id"]
            )
            assert setup_route["state"] == "ineligible"
            assert [item["command"] for item in setup_route["instructions"]] == [reason]
            run = await client.call_tool(
                "pyxsd_pipeline_run", dict(common, route_id=listed["id"], outputs=["foo.xml"])
            )
            assert run.is_error
            fault = structured(run)["data"]["fault"]
            assert fault["code"] == "route-blocked"
            assert "requires_trusted" not in fault["details"]
            assert [item["state"] for item in fault["details"]["setup"]["routes"]] == ["ineligible"]
            assert [
                item["command"] for item in fault["details"]["setup"]["routes"][0]["instructions"]
            ] == [reason]

    anyio.run(scenario)
