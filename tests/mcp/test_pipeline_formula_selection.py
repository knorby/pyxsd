"""Formula filters and explicit route IDs through the MCP boundary."""

import json

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_pipeline_execution import _InProcessTrusted, pdf_files
from tests.mcp.test_pipeline_tools import (
    PIPELINE_EXPLORATION,
    PIPELINE_WORKSPACES,
    PROFILE_ID,
    SCHEMA_RES,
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
    ALT_STEP,
    ALTERNATE,
    BAR,
    DIRECT,
    DIRECT_STEP,
    ENABLE_CLI,
    FOO,
    FORMULA,
    LEADING_PROFILE,
    Calls,
    Converter,
    formula_files,
)
from tests.providers.provider_fakes import Point, entry_point
from tests.test_pipeline_cli import install_catalog, simple_catalog

from pyxsd import pipeline_cli


def test_mcp_catalog_overrides_are_per_call_and_reach_each_operation(tmp_path, monkeypatch):
    install_catalog(monkeypatch, simple_catalog("ubl"))

    async def scenario():
        async with connected(tmp_path) as (client, services):
            for tool in (await client.list_tools()).tools:
                if tool.name in PIPELINE_EXPLORATION | PIPELINE_WORKSPACES:
                    assert tool.input_schema["properties"]["catalog_overrides"]["maxItems"] == 32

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


def test_clean_formula_route_blocks_trusted_adapter_without_loading(tmp_path, monkeypatch, capsys):
    def forbidden():
        pytest.fail("clean work must not load an installed provider")

    point = Point(entry_point("demo:provider", f"{__name__}:forbidden"), forbidden)
    monkeypatch.setattr(
        "pyxsd.providers.registry.importlib.metadata.entry_points",
        lambda *, group: (point,) if group == "pyxsd.providers" else (),
    )
    for name, text in formula_files().items():
        (tmp_path / name).write_text(text, encoding="utf-8")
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
                "--implementation",
                DIRECT,
                "--catalog",
                str(tmp_path / "catalog.toml"),
                "--json",
            ]
        )
    assert status == 0
    (from_cli,) = json.loads(capsys.readouterr().out)["blocked"]
    scene = make_scene(
        tmp_path, files={name: text.encode() for name, text in formula_files().items()}
    )
    config = make_config(
        scene,
        document="input.xml",
        source_format=BAR,
        target_format=FOO,
        formula=FORMULA,
        implementation=DIRECT,
    )
    # The same worker also blocks when the fake entry point is visible in
    # this interpreter, rather than absent from an isolated worker process.
    direct_result = direct(make_operation(scene, config, "routes"))
    assert direct_result["routes"]["blocked"][0]["remediation"] == from_cli["remediation"]
    assert not point.load.arguments

    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, formula_files())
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
                dict(common, formula=FORMULA, implementation=DIRECT),
            )
            assert not result.is_error
            (candidate,) = payload["data"]["routes"]["blocked"]
            assert candidate["implementation_id"] == DIRECT
            assert [step["transform_id"] for step in candidate["steps"]] == [DIRECT_STEP]
            assert "not installed" in candidate["remediation"][0]["summary"]
            assert candidate["remediation"] == from_cli["remediation"]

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
            assert await services.outputs.list() == before
            assert not point.load.arguments

    anyio.run(scenario)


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
            await upload_files(client, workspace, files)
            common = {
                "workspace_id": workspace,
                "document": {"path": "input.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": BAR,
                "target_format": FOO,
            }
            _, listed = await call(client, "pyxsd_pipeline_routes", {**common, "formula": FORMULA})
            by_implementation = {
                candidate["implementation_id"]: candidate
                for candidate in listed["data"]["routes"]["blocked"]
            }
            assert set(by_implementation) == {DIRECT, ALTERNATE}
            route_id = by_implementation[DIRECT]["id"]
            run = {**common, "route_id": route_id, "outputs": ["foo.xml"]}
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**run, "formula": FORMULA, "implementation": ALTERNATE},
            )
            assert result.is_error
            assert payload["data"]["fault"]["code"] == "route-unknown"
            assert not trusted.calls and not point.load.arguments

            result, payload = await call(client, "pyxsd_pipeline_run", run)
            assert not result.is_error, payload
            (artifact,) = payload["artifacts"]
            content = await services.outputs.read(artifact["id"], offset=0, length=artifact["size"])
            assert b"<foo" in content
            provenance = payload["data"]["result"]["provenance"]
            assert provenance["route_id"] == route_id
            assert provenance["formula_id"] == FORMULA
            assert provenance["implementation_id"] == DIRECT
            assert provenance["transform_ids"] == [DIRECT_STEP]
            assert provenance["transport"] == "in-process"
            assert calls[0][2]["asset"] == b"formula asset"

            alternate_id = by_implementation[ALTERNATE]["id"]
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**run, "route_id": alternate_id, "formula": FORMULA, "implementation": ALTERNATE},
            )
            assert not result.is_error, payload
            assert payload["data"]["result"]["provenance"]["transform_ids"] == [ALT_STEP]
            assert calls[-1][0] == ALT_STEP

            converter.fail = True
            before = await services.outputs.list()
            result, payload = await call(client, "pyxsd_pipeline_run", run)
            assert result.is_error
            assert "conversion failed" in payload["data"]["fault"]["message"]
            assert [call[1] for call in calls] == ["in-process"] * 3
            assert len(trusted.calls) == 3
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
            await upload_files(client, workspace, files)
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
                {**common, "formula": FORMULA, "implementation": DIRECT},
            )
            assert not result.is_error, listed
            routes = listed["data"]["routes"]
            (candidate,) = [
                item
                for item in (*routes["available"], *routes["blocked"])
                if item["implementation_id"] == DIRECT
            ]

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


def test_known_mode_resource_block_prevents_trusted_handoff(tmp_path):
    files = formula_files()
    files["catalog.toml"] = (
        LEADING_PROFILE.replace(
            'modes = [{transport = "cli"}]',
            'modes = [{transport = "cli", requirements = ["requirement/missing-file@1"]}]',
        )
        .replace(
            ', requirements = ["requirement/alternate-enabled@1"]',
            "",
        )
        .replace(
            '[transforms.alternate]\nrevision = "1"\ninput = "format/bar-xml@1"\n'
            'output = "format/foo@1"\nprovider = "provider/demo@1"\ncapability = "convert"',
            '[transforms.alternate]\nrevision = "1"\ninput = "format/bar-xml@1"\n'
            'output = "format/foo@1"\nprovider = "provider/builtin@1"\ncapability = "transform.xslt"',
        )
        + """
[providers.builtin]
revision = "1"
kind = "python"
distribution = "pyxsd"
entry_point = "pyxsd.pipeline.xslt:XsltProvider"
capabilities = ["transform.xslt"]

[resources.missing]
revision = "1"
path = "missing.txt"
sha256 = "0000000000000000000000000000000000000000000000000000000000000000"
media_type = "text/plain"

[requirements.missing-file]
revision = "1"
layer = "data"
kind = "resource"
requires = {resource = "resource/missing@1"}
setup = {summary = "Supply the missing mode input."}
"""
    )
    # Supply the input profile explicitly to isolate the handoff condition.
    profile = "catalog:demo/profile/bar-profile@1"

    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await upload_files(client, workspace, files)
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
                {**common, "formula": FORMULA, "implementation": ALTERNATE},
            )
            (candidate,) = listed["data"]["routes"]["blocked"]
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": candidate["id"], "outputs": ["foo.xml"]},
            )
            assert result.is_error
            assert not trusted.calls
            assert "Supply the missing mode input." in payload["data"]["fault"]["message"]

    anyio.run(scenario)


def test_mcp_rejects_formula_filters_without_a_formula_route(tmp_path):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await upload_files(client, workspace, formula_files())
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
                {**common, "implementation": DIRECT},
            )
            assert result.is_error
            assert payload["data"]["fault"]["code"] == "invalid_argument"
            assert "implementation requires a formula" in payload["data"]["fault"]["message"]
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

    anyio.run(scenario)


@pytest.mark.parametrize("builtin", [True, False])
def test_clean_formula_only_runs_an_explicit_builtin_xslt_provider(tmp_path, builtin):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = formula_files()
            entry_point = "pyxsd.pipeline.xslt:XsltProvider" if builtin else "external-xslt"
            files["catalog.toml"] = (
                files["catalog.toml"]
                .replace('"demo:provider"', f'"{entry_point}"')
                .replace('["convert", "render"]', '["transform.xslt"]')
                .replace('capability = "convert"', 'capability = "transform.xslt"')
            )
            await upload_files(client, workspace, files)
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
                {**common, "formula": FORMULA, "implementation": DIRECT},
            )
            assert not result.is_error
            (candidate,) = payload["data"]["routes"]["available" if builtin else "blocked"]
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": candidate["id"], "outputs": ["foo.xml"]},
            )
            if builtin:
                assert not result.is_error, payload
                (artifact,) = payload["artifacts"]
                content = await services.outputs.read(
                    artifact["id"], offset=0, length=artifact["size"]
                )
                assert b">one</foo>" in content
            else:
                assert result.is_error
                assert payload["data"]["fault"]["code"] == "route-blocked"

    anyio.run(scenario)
