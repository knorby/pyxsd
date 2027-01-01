"""MCP pipeline tools over the clean worker, catalog service, and lock artifacts."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from tests.catalog.test_distribution import catalog_points

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_server import connected, create_workspace, structured

from pyxsd import pipeline_cli
from pyxsd.mcp.config import Limits
from pyxsd.mcp.contracts import FileRef
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.pipeline_service import (
    PipelineInspectRequest,
    PipelineRoutesRequest,
    PipelineRunRequest,
)
from pyxsd.mcp.worker_protocol import WorkerReply
from pyxsd.remote import RemoteResponse

XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="invoice">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="amount" type="xs:positiveInteger" maxOccurs="unbounded"/>
      </xs:sequence>
      <xs:attribute name="version" type="xs:integer" use="required"/>
    </xs:complexType>
  </xs:element>
</xs:schema>"""
XSLT = (
    '<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
    '<xsl:template match="/"><html xmlns="http://www.w3.org/1999/xhtml">invoice</html>'
    "</xsl:template></xsl:stylesheet>"
)
VALID = '<invoice version="1"><amount>2</amount></invoice>'
INVALID = '<invoice version="1"><amount>0</amount></invoice>'
XSD_NS = "http://www.w3.org/2001/XMLSchema"
MODEL_PI = f'<?xml-model href="hint.xsd" schematypens="{XSD_NS}"?>'
GROUP_PI_A = f'<?xml-model href="a.xsd" schematypens="{XSD_NS}" group="g1"?>'
GROUP_PI_B = f'<?xml-model href="b.xsd" schematypens="{XSD_NS}" group="g2"?>'
STYLESHEET_PI = '<?xml-stylesheet href="view.xsl" type="text/xsl"?>'
REMOTE_URL = "https://example.test/remote.xsd"

UBL_ID = "catalog:demo/format/ubl@1"
XHTML_ID = "catalog:demo/format/xhtml@1"
PDF_ID = "catalog:demo/format/pdf@1"
PROFILE_ID = "catalog:demo/profile/invoice@1"
SCHEMA_ID = "catalog:demo/schema/invoice@1"
SCHEMA_RES = "catalog:demo/resource/schema@1"
REMOTE_RES = "catalog:demo/resource/remote@1"
TO_XHTML_ID = "catalog:demo/transform/to-xhtml@1"
TO_PDF_ID = "catalog:demo/transform/to-pdf-via-main@1"
XSLT_PROVIDER = "catalog:pyxsd/provider/xslt@1"
MAIN_PROVIDER = "catalog:demo/provider/main@1"
BASE_A = "https://example.test/invoice.xml"
BASE_B = "https://example.test/other/invoice.xml"

PIPELINE_EXPLORATION = {
    "pyxsd_catalog_records",
    "pyxsd_providers",
    "pyxsd_pipeline_inspect",
    "pyxsd_pipeline_routes",
    "pyxsd_pipeline_compile",
}
PIPELINE_WORKSPACES = {
    "pyxsd_catalog_fetch",
    "pyxsd_catalog_verify",
    "pyxsd_catalog_lock",
    "pyxsd_pipeline_run",
}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def manifest_text(*, revision="1"):
    template = """
catalog_version = 1
manifest_id = "mcp/test_pipeline_tools/1"
namespace = "demo"
manifest_revision = "__REVISION__"

[formats.ubl]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["invoice"]

[formats.xhtml]
revision = "1"
representation = "xdm-document"
media_type = "application/xhtml+xml"

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[providers.main]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-main"
capabilities = ["convert"]

[resources.schema]
revision = "1"
path = "invoice.xsd"
media_type = "application/xml"
sha256 = "__XSD_SHA__"

[resources.view]
revision = "1"
path = "view.xsl"
media_type = "application/xslt+xml"
sha256 = "__XSLT_SHA__"

[resources.remote]
revision = "1"
url = "https://example.test/remote.xsd"
media_type = "application/xml"
sha256 = "__XSD_SHA__"

[schemas.invoice]
revision = "1"
language = "xsd"
resource = "resource/schema@1"

[profiles.invoice]
revision = "1"
source_format = "format/ubl@1"
actions = [{id = "check-invoice", kind = "validate", schema = "schema/invoice@1"}]

[transforms.to-xhtml]
revision = "1"
input = "format/ubl@1"
output = "format/xhtml@1"
provider = "catalog:pyxsd/provider/xslt@1"
capability = "transform.xslt"
settings = { stylesheet = "resource/view@1" }

[transforms.to-pdf-via-main]
revision = "1"
input = "format/ubl@1"
output = "format/pdf@1"
provider = "provider/main@1"
capability = "convert"
"""
    return (
        template.replace("__REVISION__", revision)
        .replace("__XSD_SHA__", sha(XSD))
        .replace("__XSLT_SHA__", sha(XSLT))
    )


REMOTE_PROFILE_ID = "catalog:demo/profile/invoice-remote@1"
REMOTE_SCHEMA_ID = "catalog:demo/schema/remote-invoice@1"


def remote_schema_manifest():
    return (
        manifest_text()
        + """
[schemas.remote-invoice]
revision = "1"
language = "xsd"
resource = "resource/remote@1"

[profiles.invoice-remote]
revision = "1"
source_format = "format/ubl@1"
actions = [{id = "check-remote", kind = "validate", schema = "schema/remote-invoice@1"}]
"""
    )


def base_files(document=VALID):
    return {
        "catalog.toml": manifest_text(),
        "invoice.xml": document,
        "invoice.xsd": XSD,
        "view.xsl": XSLT,
        "hint.xsd": XSD,
    }


def cache_snapshot(root):
    """Record every shared-cache file's content and modification state."""
    return {
        str(path.relative_to(root)): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


async def call(client, name, arguments):
    result = await client.call_tool(name, arguments)
    return result, structured(result)


async def upload_files(client, workspace, files):
    result = await client.call_tool(
        "pyxsd_put_files",
        {
            "workspace_id": workspace,
            "files": [{"path": path, "text": text} for path, text in files.items()],
        },
    )
    assert result.is_error is False
    return structured(result)


@pytest.fixture
def core_catalog_only(monkeypatch):
    import importlib.metadata

    core = catalog_points("pyxsd")
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda *, group: core if group == "pyxsd.catalog" else (),
    )


def catalog_args(workspace):
    return {"workspace_id": workspace, "catalog_manifests": [{"path": "catalog.toml"}]}


def pipeline_args(workspace, **extra):
    args = catalog_args(workspace)
    args["document"] = {"path": "invoice.xml"}
    args.update(extra)
    return args


class FakeTransport:
    def __init__(self, content: bytes):
        self.content = content
        self.requests = []

    def fetch(self, url, *, limits):
        self.requests.append(url)
        return RemoteResponse(url=url, status=200, headers={}, content=self.content)


def test_registration_annotations_and_strict_schemas(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, _services):
            tools = await client.list_tools()
            by_name = {tool.name: tool for tool in tools.tools}
            assert set(by_name) >= PIPELINE_EXPLORATION
            assert set(by_name) >= PIPELINE_WORKSPACES
            for name in PIPELINE_EXPLORATION | PIPELINE_WORKSPACES:
                tool = by_name[name]
                assert tool.input_schema["additionalProperties"] is False, name
                assert tool.output_schema["additionalProperties"] is False, name
                assert isinstance(tool.description, str) and len(tool.description) >= 20
            for name in (
                "pyxsd_catalog_records",
                "pyxsd_providers",
                "pyxsd_pipeline_inspect",
                "pyxsd_pipeline_routes",
                "pyxsd_pipeline_compile",
                "pyxsd_catalog_verify",
            ):
                ann = by_name[name].annotations
                assert ann.read_only_hint is True, name
                assert ann.open_world_hint is False, name
                assert ann.destructive_hint is False, name
                assert ann.idempotent_hint is True, name
            fetch = by_name["pyxsd_catalog_fetch"]
            assert fetch.annotations.read_only_hint is False
            assert fetch.annotations.open_world_hint is True
            assert fetch.annotations.destructive_hint is False
            for name in ("pyxsd_catalog_lock", "pyxsd_pipeline_run"):
                ann = by_name[name].annotations
                assert ann.read_only_hint is False, name
                assert ann.open_world_hint is False, name
                assert ann.destructive_hint is False, name

            unknown = await client.call_tool("pyxsd_pipeline_inspect", {"unexpected": 1})
            assert unknown.is_error is True
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            nested = await client.call_tool(
                "pyxsd_pipeline_inspect",
                pipeline_args(workspace, document={"path": "invoice.xml", "bogus": 1}),
            )
            assert nested.is_error is True
            bad_hints = await client.call_tool(
                "pyxsd_pipeline_routes",
                pipeline_args(workspace, target_format=XHTML_ID, hints="bogus"),
            )
            assert bad_hints.is_error is True
            bad_group = await client.call_tool(
                "pyxsd_pipeline_inspect", pipeline_args(workspace, group="")
            )
            assert bad_group.is_error is True
            fault = structured(bad_group)["data"]["fault"]
            assert fault["code"] == "invalid_argument"
            additive = await client.call_tool(
                "pyxsd_pipeline_inspect", pipeline_args(workspace, hints="additive")
            )
            assert additive.is_error is True
            assert structured(additive)["data"]["fault"]["code"] == "invalid_argument"
            bad_base = await client.call_tool(
                "pyxsd_pipeline_inspect",
                pipeline_args(workspace, document_base_uri="https://exa mple.test/x.xml"),
            )
            assert bad_base.is_error is True
            assert structured(bad_base)["data"]["fault"]["code"] == "invalid_argument"

    anyio.run(scenario)


def test_catalog_records_providers_and_pagination(tmp_path, core_catalog_only):
    async def scenario():
        async with connected(tmp_path, limits=Limits(enforced=True)) as (client, _services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            args = catalog_args(workspace)

            _r, listed = await call(
                client,
                "pyxsd_catalog_records",
                {**args, "action": "list", "kind": "format"},
            )
            assert listed["status"] == "ok"
            assert listed["data"]["total"] == 3
            assert {r["id"] for r in listed["data"]["records"]} == {UBL_ID, XHTML_ID, PDF_ID}
            assert listed["data"]["records"][0]["kind"] == "format"

            _r, page1 = await call(
                client,
                "pyxsd_catalog_records",
                {**args, "action": "list", "page": {"limit": 2}},
            )
            assert page1["page"]["returned"] == 2
            assert page1["page"]["total"] == 12
            assert page1["page"]["truncated"] is True
            cursor = page1["page"]["next_cursor"]
            assert cursor
            _r, page2 = await call(
                client,
                "pyxsd_catalog_records",
                {**args, "action": "list", "page": {"limit": 2, "cursor": cursor}},
            )
            ids1 = {r["id"] for r in page1["data"]["records"]}
            ids2 = {r["id"] for r in page2["data"]["records"]}
            assert ids1.isdisjoint(ids2)
            bad_cursor = await client.call_tool(
                "pyxsd_catalog_records",
                {**args, "action": "list", "page": {"cursor": "bogus-cursor"}},
            )
            assert bad_cursor.is_error is True
            assert structured(bad_cursor)["data"]["fault"]["code"] == "invalid_cursor"
            big_page = await client.call_tool(
                "pyxsd_catalog_records",
                {**args, "action": "list", "page": {"limit": 9999}},
            )
            assert big_page.is_error is True
            assert structured(big_page)["data"]["fault"]["code"] == "invalid_argument"

            _r, shown = await call(
                client,
                "pyxsd_catalog_records",
                {**args, "action": "show", "ref": UBL_ID},
            )
            assert shown["data"]["record"]["id"] == UBL_ID
            assert shown["data"]["record"]["media_type"] == "application/xml"
            missing_ref = await client.call_tool(
                "pyxsd_catalog_records", {**args, "action": "show"}
            )
            assert missing_ref.is_error is True
            assert structured(missing_ref)["data"]["fault"]["code"] == "invalid_argument"
            unknown = await client.call_tool(
                "pyxsd_catalog_records",
                {**args, "action": "show", "ref": "catalog:demo/format/absent@1"},
            )
            assert unknown.is_error is True
            assert structured(unknown)["data"]["fault"]["code"] == "operational-error"

            _r, providers = await call(client, "pyxsd_providers", {**args, "action": "list"})
            entries = {p["record"]["id"]: p for p in providers["data"]["providers"]}
            assert set(entries) == {XSLT_PROVIDER, MAIN_PROVIDER}
            assert entries[XSLT_PROVIDER]["probe"]["available"] is True
            assert "transform.xslt" in entries[XSLT_PROVIDER]["probe"]["capabilities"]
            main_probe = entries[MAIN_PROVIDER]["probe"]
            assert main_probe["available"] is False
            assert main_probe["remediation"]["summary"]
            _r, shown_provider = await call(
                client,
                "pyxsd_providers",
                {**args, "action": "show", "ref": XSLT_PROVIDER},
            )
            assert shown_provider["data"]["record"]["id"] == XSLT_PROVIDER
            assert shown_provider["data"]["probe"]["available"] is True
            not_provider = await client.call_tool(
                "pyxsd_providers", {**args, "action": "show", "ref": UBL_ID}
            )
            assert not_provider.is_error is True
            missing_provider_ref = await client.call_tool(
                "pyxsd_providers", {**args, "action": "show"}
            )
            assert missing_provider_ref.is_error is True
            assert structured(missing_provider_ref)["data"]["fault"]["code"] == "invalid_argument"

    anyio.run(scenario)


def test_mcp_discovers_installed_catalog_without_uploaded_manifests(tmp_path, monkeypatch):
    from tests.test_pipeline_cli import install_catalog

    installed = """
catalog_version = 1
manifest_id = "mcp/test_pipeline_tools/installed"
namespace = "demo"
manifest_revision = "1"

[formats.installed-source]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.installed-source+xml"
root_local_names = ["source"]

[formats.installed-target]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.installed-target+xml"

[providers.installed-main]
revision = "1"
kind = "python"
distribution = "installed-demo"
entry_point = "installed-demo"
capabilities = ["convert"]

[transforms.installed-to-target]
revision = "1"
input = "format/installed-source@1"
output = "format/installed-target@1"
provider = "provider/installed-main@1"
capability = "convert"

[formulas.installed-to-target]
revision = "1"
input = "format/installed-source@1"
output = "format/installed-target@1"
"""
    install_catalog(monkeypatch, installed.encode())
    formula_id = "catalog:demo/formula/installed-to-target@1"
    transform_id = "catalog:demo/transform/installed-to-target@1"

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            result, shown = await call(
                client,
                "pyxsd_catalog_records",
                {
                    "workspace_id": workspace,
                    "action": "show",
                    "ref": formula_id,
                },
            )
            assert result.is_error is False, shown
            assert shown["data"]["record"]["id"] == formula_id
            assert shown["data"]["record"]["kind"] == "formula"
            result, listed = await call(
                client,
                "pyxsd_catalog_records",
                {"workspace_id": workspace, "action": "list", "kind": "formula"},
            )
            assert result.is_error is False, listed
            assert formula_id in {record["id"] for record in listed["data"]["records"]}
            result, transforms = await call(
                client,
                "pyxsd_catalog_records",
                {"workspace_id": workspace, "action": "list", "kind": "transform"},
            )
            assert result.is_error is False, transforms
            assert transform_id in {record["id"] for record in transforms["data"]["records"]}

    anyio.run(scenario)


def test_mcp_workspace_uses_core_without_an_addon_catalog(tmp_path, core_catalog_only):
    from tests.mcp.test_pipeline_worker import direct, make_config, make_operation, make_scene

    from pyxsd.mcp.pipeline_worker import _build_scene

    scene = make_scene(tmp_path / "worker")
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID)
    operation = make_operation(scene, config, "routes")
    built = _build_scene(operation, Limits(enforced=True, workers=1))
    assert {str(record_id) for record_id in built.catalog.records} == {
        "catalog:demo/format/ubl@1",
        "catalog:demo/format/xhtml@1",
        "catalog:demo/format/pdf@1",
        XSLT_PROVIDER,
        "catalog:demo/provider/main@1",
        "catalog:demo/resource/schema@1",
        "catalog:demo/resource/view@1",
        "catalog:demo/schema/invoice@1",
        "catalog:demo/profile/invoice@1",
        "catalog:demo/transform/to-xhtml@1",
        "catalog:demo/transform/to-pdf-via-main@1",
    }
    routed = direct(operation)
    assert routed["routes"]["available"][0]["steps"][0]["transform_id"] == TO_XHTML_ID

    async def scenario():
        async with connected(tmp_path / "server") as (client, _services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            result, listed = await call(
                client,
                "pyxsd_catalog_records",
                {**catalog_args(workspace), "action": "list"},
            )
            assert result.is_error is False, listed
            assert listed["data"]["total"] == 12
            assert {
                record["id"]
                for record in listed["data"]["records"]
                if not record["id"].startswith("catalog:demo/")
            } == {XSLT_PROVIDER}

    anyio.run(scenario)


def test_mcp_rejects_duplicate_catalog_id_across_sources(tmp_path):
    duplicate = (
        'catalog_version = 1\nmanifest_id = "mcp/test_pipeline_tools/2"\n'
        'namespace = "demo"\nmanifest_revision = "1"\n'
        '[formats.ubl]\nrevision = "1"\nrepresentation = "xdm-document"\n'
        'media_type = "application/xml"\nroot_local_names = ["invoice"]\n'
    )
    manifests = [{"path": "catalog.toml"}, {"path": "duplicate.toml"}]

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            files = base_files()
            files["duplicate.toml"] = duplicate
            await upload_files(client, workspace, files)
            result = await client.call_tool(
                "pyxsd_catalog_records",
                {
                    "workspace_id": workspace,
                    "catalog_manifests": manifests,
                    "action": "list",
                },
            )
            assert result.is_error is True
            fault = structured(result)["data"]["fault"]
            assert fault["code"] == "operational-error"
            assert fault["details"]["error"]["detail_code"] == "CatalogConflict"
            assert UBL_ID in fault["message"]
            assert "duplicate.toml" in fault["message"]

            routed = await client.call_tool(
                "pyxsd_pipeline_routes",
                {
                    "workspace_id": workspace,
                    "document": {"path": "invoice.xml"},
                    "catalog_manifests": manifests,
                    "source_format": UBL_ID,
                    "target_format": XHTML_ID,
                },
            )
            assert routed.is_error is True
            route_fault = structured(routed)["data"]["fault"]
            assert route_fault["code"] == "operational-error"
            assert route_fault["details"]["error"]["detail_code"] == "CatalogConflict"
            assert UBL_ID in route_fault["message"]
            assert "duplicate.toml" in route_fault["message"]

    anyio.run(scenario)


def test_catalog_fetch_verify_and_network_gate(tmp_path, core_catalog_only):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            args = catalog_args(workspace)
            transport = FakeTransport(XSD.encode())
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]

            denied = await client.call_tool("pyxsd_catalog_fetch", {**args, "refs": [REMOTE_RES]})
            assert denied.is_error is True
            assert structured(denied)["data"]["fault"]["code"] == "resource-denied"
            assert transport.requests == []

            _r, fetched = await call(
                client,
                "pyxsd_catalog_fetch",
                {**args, "refs": [REMOTE_RES], "allow_network": True},
            )
            assert fetched["data"]["fetched"][0]["id"] == REMOTE_RES
            assert fetched["data"]["fetched"][0]["sha256"] == sha(XSD)
            assert transport.requests == [REMOTE_URL]

            _r, local = await call(client, "pyxsd_catalog_fetch", {**args, "refs": [SCHEMA_RES]})
            assert local["data"]["fetched"][0]["sha256"] == sha(XSD)

            _r, all_records = await call(
                client, "pyxsd_catalog_records", {**args, "action": "list"}
            )
            assert all_records["data"]["total"] == 12
            assert all_records["page"]["truncated"] is False

            not_resource = await client.call_tool("pyxsd_catalog_fetch", {**args, "refs": [UBL_ID]})
            assert not_resource.is_error is True
            assert structured(not_resource)["data"]["fault"]["code"] == "operational-error"

            _r, verified = await call(
                client,
                "pyxsd_catalog_verify",
                {**args, "refs": [REMOTE_RES, SCHEMA_ID, UBL_ID]},
            )
            entries = {e["id"]: e for e in verified["data"]["verified"]}
            assert entries[REMOTE_RES]["kind"] == "resource"
            assert entries[REMOTE_RES]["sha256"] == sha(XSD)
            assert entries[SCHEMA_ID]["kind"] == "schema"
            assert entries[SCHEMA_ID]["sha256"] == sha(XSD)
            assert entries[UBL_ID]["sha256"] is None
            assert transport.requests == [REMOTE_URL]
            assert verified["data"]["total"] == 3

            sparse = await create_workspace(client)
            await upload_files(client, sparse, {"catalog.toml": manifest_text()})
            missing_file = await client.call_tool(
                "pyxsd_catalog_verify", {**catalog_args(sparse), "refs": [SCHEMA_RES]}
            )
            assert missing_file.is_error is True
            assert structured(missing_file)["data"]["fault"]["code"] == "not_found"

    anyio.run(scenario)


def test_pipeline_compiles_dtd_profile_offline(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            files = base_files()
            grammar = "<!ELEMENT invoice ANY>"
            files["invoice.dtd"] = grammar
            files["catalog.toml"] = (
                files["catalog.toml"]
                .replace("invoice.xsd", "invoice.dtd")
                .replace('language = "xsd"', 'language = "dtd"')
                .replace(sha(XSD), sha(grammar))
            )
            await upload_files(client, workspace, files)
            result, compiled = await call(
                client, "pyxsd_pipeline_compile", pipeline_args(workspace, profile=PROFILE_ID)
            )
            assert not result.is_error, compiled
            assert "check-invoice" in {node["id"] for node in compiled["data"]["plan"]["nodes"]}

    anyio.run(scenario)


def test_pipeline_compile_and_run_use_fetched_catalog_schema_offline(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = base_files()
            files["catalog.toml"] = remote_schema_manifest()
            await upload_files(client, workspace, files)
            args = catalog_args(workspace)
            transport = FakeTransport(XSD.encode())
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]

            _r, fetched = await call(
                client,
                "pyxsd_catalog_fetch",
                {**args, "refs": [REMOTE_RES], "allow_network": True},
            )
            assert fetched["data"]["fetched"][0]["sha256"] == sha(XSD)
            _r, verified = await call(
                client,
                "pyxsd_catalog_verify",
                {**args, "refs": [REMOTE_RES, REMOTE_SCHEMA_ID]},
            )
            assert [entry["sha256"] for entry in verified["data"]["verified"]] == [
                sha(XSD),
                sha(XSD),
            ]
            assert transport.requests == [REMOTE_URL]
            before = cache_snapshot(services.pipeline.cache_root)

            result, compiled = await call(
                client,
                "pyxsd_pipeline_compile",
                pipeline_args(workspace, profile=REMOTE_PROFILE_ID),
            )
            assert result.is_error is False, compiled
            assert "check-remote" in {node["id"] for node in compiled["data"]["plan"]["nodes"]}

            result, routes = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    profile=REMOTE_PROFILE_ID,
                ),
            )
            assert result.is_error is False, routes
            route = routes["data"]["routes"]["available"][0]
            assert [step["transform_id"] for step in route["steps"]] == [TO_XHTML_ID]

            result, ran = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    profile=REMOTE_PROFILE_ID,
                    route_id=route["id"],
                    outputs=["result.xml"],
                ),
            )
            assert result.is_error is False, ran
            assert ran["data"]["result"]["validity"] == "valid"
            data = await services.outputs.read(
                ran["artifacts"][0]["id"], offset=0, length=ran["artifacts"][0]["size"]
            )
            assert b"<html" in data and b"invoice" in data
            assert transport.requests == [REMOTE_URL]
            assert cache_snapshot(services.pipeline.cache_root) == before

    anyio.run(scenario)


def _tamper_shared_metadata(services, *, case):
    digest = sha(XSD)
    metadata = services.pipeline.cache_root / "metadata" / f"{digest}.json"
    if case == "missing-origins":
        encoded = json.loads(metadata.read_text(encoding="utf-8"))
        encoded["origins"] = []
    elif case == "cross-origin":
        encoded = json.loads(metadata.read_text(encoding="utf-8"))
        encoded["origins"] = [
            {
                "chain": [REMOTE_URL, REMOTE_URL, "https://other.test/remote.xsd"],
                "source_id": "catalog.toml",
            }
        ]
    else:
        raise AssertionError(case)
    metadata.write_text(json.dumps(encoded, sort_keys=True), encoding="utf-8")


def test_catalog_cache_grant_changed_digest_rejected(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = base_files()
            files["catalog.toml"] = remote_schema_manifest()
            await upload_files(client, workspace, files)
            transport = FakeTransport(XSD.encode())
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]
            result = await client.call_tool(
                "pyxsd_catalog_fetch",
                {**catalog_args(workspace), "refs": [REMOTE_RES], "allow_network": True},
            )
            assert result.is_error is False
            before = cache_snapshot(services.pipeline.cache_root)
            original = services.pipeline.pool.run

            async def tampered(operation, *, deadline):
                grant = operation.catalog_grant
                assert grant is not None and grant.entries
                staged = Path(grant.root) / grant.entries[0].staged
                staged.write_bytes(XSD.encode() + b"<!-- changed -->")
                return await original(operation, deadline=deadline)

            services.pipeline.pool.run = tampered
            compiled = await client.call_tool(
                "pyxsd_pipeline_compile", pipeline_args(workspace, profile=REMOTE_PROFILE_ID)
            )
            assert compiled.is_error is True
            fault = structured(compiled)["data"]["fault"]
            assert fault["code"] == "resource-changed"
            assert transport.requests == [REMOTE_URL]
            assert cache_snapshot(services.pipeline.cache_root) == before

    anyio.run(scenario)


@pytest.mark.parametrize("case", ["missing", "mismatched"])
def test_catalog_cache_grant_origin_mismatch_rejected(tmp_path, case):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = base_files()
            files["catalog.toml"] = remote_schema_manifest()
            await upload_files(client, workspace, files)
            transport = FakeTransport(XSD.encode())
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]
            result = await client.call_tool(
                "pyxsd_catalog_fetch",
                {**catalog_args(workspace), "refs": [REMOTE_RES], "allow_network": True},
            )
            assert result.is_error is False
            before = cache_snapshot(services.pipeline.cache_root)
            original = services.pipeline.pool.run

            async def tampered(operation, *, deadline):
                grant = operation.catalog_grant
                assert grant is not None and grant.entries
                metadata = Path(grant.root) / "metadata" / f"{sha(XSD)}.json"
                encoded = json.loads(metadata.read_text(encoding="utf-8"))
                if case == "missing":
                    encoded["origins"] = []
                else:
                    encoded["origins"].append(
                        {
                            "chain": [
                                REMOTE_URL,
                                REMOTE_URL,
                                "https://example.test/other.xsd",
                            ],
                            "source_id": None,
                        }
                    )
                metadata.write_text(json.dumps(encoded, sort_keys=True), encoding="utf-8")
                return await original(operation, deadline=deadline)

            services.pipeline.pool.run = tampered
            compiled = await client.call_tool(
                "pyxsd_pipeline_compile", pipeline_args(workspace, profile=REMOTE_PROFILE_ID)
            )
            assert compiled.is_error is True
            fault = structured(compiled)["data"]["fault"]
            assert fault["code"] == "resource-denied"
            remediation = fault["details"]["error"]["remediation"]["summary"]
            assert remediation
            assert "pyxsd_catalog_fetch" in fault["message"]
            assert transport.requests == [REMOTE_URL]
            assert cache_snapshot(services.pipeline.cache_root) == before

    anyio.run(scenario)


@pytest.mark.parametrize("case", ["missing-origins", "cross-origin"])
def test_catalog_cache_grant_shared_origin_denied(tmp_path, case):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = base_files()
            files["catalog.toml"] = remote_schema_manifest()
            await upload_files(client, workspace, files)
            transport = FakeTransport(XSD.encode())
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]
            result = await client.call_tool(
                "pyxsd_catalog_fetch",
                {**catalog_args(workspace), "refs": [REMOTE_RES], "allow_network": True},
            )
            assert result.is_error is False
            _tamper_shared_metadata(services, case=case)
            before = cache_snapshot(services.pipeline.cache_root)
            compiled = await client.call_tool(
                "pyxsd_pipeline_compile", pipeline_args(workspace, profile=REMOTE_PROFILE_ID)
            )
            assert compiled.is_error is True
            fault = structured(compiled)["data"]["fault"]
            assert fault["code"] == "resource-denied"
            assert fault["details"]["error"]["remediation"]["summary"]
            assert transport.requests == [REMOTE_URL]
            assert cache_snapshot(services.pipeline.cache_root) == before

    anyio.run(scenario)


def test_catalog_cache_grant_archive_include_offline(tmp_path):
    import zipfile

    archive_url = "https://example.test/archive.zip"
    archive_res = "catalog:demo/resource/remote-archive@1"
    schema_id = "catalog:demo/schema/remote-archive@1"
    profile_id = "catalog:demo/profile/invoice-archive@1"
    main = (
        b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        b'<xs:include schemaLocation="b.xsd"/></xs:schema>'
    )
    import io

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("dir/main.xsd", main)
        archive.writestr("dir/b.xsd", XSD)
    archive_bytes = stream.getvalue()
    manifest = (
        manifest_text()
        + f"""
[resources.remote-archive]
revision = "1"
url = "{archive_url}"
media_type = "application/zip"
sha256 = "{hashlib.sha256(archive_bytes).hexdigest()}"
archive_entry = "dir/main.xsd"
entry_sha256 = "{hashlib.sha256(main).hexdigest()}"

[schemas.remote-archive]
revision = "1"
language = "xsd"
resource = "resource/remote-archive@1"

[profiles.invoice-archive]
revision = "1"
source_format = "format/ubl@1"
actions = [{{id = "check-archive", kind = "validate", schema = "schema/remote-archive@1"}}]
"""
    )

    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = base_files()
            files["catalog.toml"] = manifest
            await upload_files(client, workspace, files)
            transport = FakeTransport(archive_bytes)
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]
            result = await client.call_tool(
                "pyxsd_catalog_fetch",
                {
                    **catalog_args(workspace),
                    "refs": [archive_res],
                    "allow_network": True,
                },
            )
            assert result.is_error is False
            result, verified = await call(
                client,
                "pyxsd_catalog_verify",
                {**catalog_args(workspace), "refs": [archive_res, schema_id]},
            )
            assert result.is_error is False, verified
            before = cache_snapshot(services.pipeline.cache_root)
            result, compiled = await call(
                client,
                "pyxsd_pipeline_compile",
                pipeline_args(workspace, profile=profile_id),
            )
            assert result.is_error is False, compiled
            assert "check-archive" in {node["id"] for node in compiled["data"]["plan"]["nodes"]}
            result, routes = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    profile=profile_id,
                ),
            )
            assert result.is_error is False, routes
            route = routes["data"]["routes"]["available"][0]
            result, ran = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    profile=profile_id,
                    route_id=route["id"],
                    outputs=["result.xml"],
                ),
            )
            assert result.is_error is False, ran
            assert ran["data"]["result"]["validity"] == "valid"
            assert transport.requests == [archive_url]
            assert cache_snapshot(services.pipeline.cache_root) == before

    anyio.run(scenario)


def test_catalog_cache_grant_rejects_unmatched_entries(tmp_path):
    from tests.mcp.test_pipeline_worker import direct, make_config, make_operation, make_scene

    from pydantic import ValidationError
    from pyxsd.mcp.worker_protocol import (
        CatalogCacheEntry,
        CatalogCacheGrant,
        CatalogCacheOrigin,
    )

    scene = make_scene(
        tmp_path / "worker", files={"catalog.toml": remote_schema_manifest().encode()}
    )
    config = make_config(scene, profile=REMOTE_PROFILE_ID)
    origin = CatalogCacheOrigin(chain=(REMOTE_URL, REMOTE_URL), source_id="catalog.toml")
    digest = sha(XSD)

    def entry(record_id=REMOTE_RES, source_digest=digest, origins=(origin,)):
        return CatalogCacheEntry(
            record_id=record_id,
            source_digest=source_digest,
            origins=origins,
            staged=f"objects/sha256/{source_digest}",
        )

    root = tmp_path / "grant"
    root.mkdir()
    cases = [
        entry(record_id="catalog:demo/resource/absent@1"),
        entry(record_id=SCHEMA_RES),
        entry(source_digest="0" * 64),
        entry(
            origins=(
                CatalogCacheOrigin(
                    chain=("https://other.test/remote.xsd", "https://other.test/remote.xsd"),
                    source_id="catalog.toml",
                ),
            )
        ),
        entry(),
    ]
    for item in cases:
        operation = make_operation(
            scene,
            config,
            "compile",
            catalog_grant=CatalogCacheGrant(root=str(root), entries=(item,)),
        )
        with pytest.raises(ToolError) as raised:
            direct(operation)
        assert raised.value.fault.code == "resource-denied"

    mismatch = tmp_path / "mismatch"
    (mismatch / "metadata").mkdir(parents=True)
    (mismatch / "objects" / "sha256").mkdir(parents=True)
    (mismatch / "objects" / "sha256" / digest).write_bytes(XSD.encode())
    (mismatch / "metadata" / f"{digest}.json").write_text(
        json.dumps(
            {
                "format": 1,
                "origins": [
                    {
                        "chain": [REMOTE_URL, REMOTE_URL],
                        "source_id": "other.toml",
                    }
                ],
                "entries": {},
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    operation = make_operation(
        scene,
        config,
        "compile",
        catalog_grant=CatalogCacheGrant(root=str(mismatch), entries=(entry(),)),
    )
    with pytest.raises(ToolError) as raised:
        direct(operation)
    assert raised.value.fault.code == "resource-denied"
    assert "pyxsd_catalog_fetch" in raised.value.fault.message

    with pytest.raises(ValidationError):
        CatalogCacheEntry(
            record_id=REMOTE_RES,
            source_digest=digest,
            origins=(origin,),
            staged="elsewhere",
        )


def test_catalog_cache_grant_archive_member_pin_mismatch_rejected(tmp_path):
    import io
    import zipfile

    archive_url = "https://example.test/archive.zip"
    profile_id = "catalog:demo/profile/invoice-archive@1"
    main = (
        b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        b'<xs:include schemaLocation="b.xsd"/></xs:schema>'
    )
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("dir/main.xsd", main)
        archive.writestr("dir/b.xsd", XSD)
    archive_bytes = stream.getvalue()
    digest = hashlib.sha256(archive_bytes).hexdigest()
    manifest = (
        manifest_text()
        + f"""
[resources.remote-archive]
revision = "1"
url = "{archive_url}"
media_type = "application/zip"
sha256 = "{digest}"
archive_entry = "dir/main.xsd"
entry_sha256 = "{"0" * 64}"

[schemas.remote-archive]
revision = "1"
language = "xsd"
resource = "resource/remote-archive@1"

[profiles.invoice-archive]
revision = "1"
source_format = "format/ubl@1"
actions = [{{id = "check-archive", kind = "validate", schema = "schema/remote-archive@1"}}]
"""
    )

    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            files = base_files()
            files["catalog.toml"] = manifest
            await upload_files(client, workspace, files)
            cache = services.pipeline.cache_root
            (cache / "objects" / "sha256").mkdir(parents=True)
            (cache / "metadata").mkdir(parents=True)
            (cache / "objects" / "sha256" / digest).write_bytes(archive_bytes)
            (cache / "metadata" / f"{digest}.json").write_text(
                json.dumps(
                    {
                        "format": 1,
                        "origins": [
                            {"chain": [archive_url, archive_url], "source_id": "catalog.toml"}
                        ],
                        "entries": {},
                    },
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            before = cache_snapshot(cache)
            result = await client.call_tool(
                "pyxsd_pipeline_compile",
                pipeline_args(workspace, profile=profile_id),
            )
            assert result.is_error is True
            fault = structured(result)["data"]["fault"]
            assert fault["code"] == "resource-denied"
            assert "pyxsd_catalog_fetch" in fault["message"]
            assert cache_snapshot(cache) == before

    anyio.run(scenario)


def test_catalog_absolute_resource_path_rejected(tmp_path, monkeypatch):
    async def scenario():
        async with connected(tmp_path) as (client, _services):
            outside = tmp_path / "outside.xsd"
            outside.write_text(XSD, encoding="utf-8")
            evil = manifest_text().replace('path = "invoice.xsd"', f'path = "{outside}"')
            assert evil != manifest_text()
            workspace = await create_workspace(client)
            files = base_files()
            files["catalog.toml"] = evil
            await upload_files(client, workspace, files)
            opened = []
            real_open = Path.open

            def spy(self, *args, **kwargs):
                if str(self) == str(outside):
                    opened.append(str(self))
                return real_open(self, *args, **kwargs)

            monkeypatch.setattr(Path, "open", spy)
            for name in ("pyxsd_catalog_fetch", "pyxsd_catalog_verify"):
                result = await client.call_tool(
                    name, {**catalog_args(workspace), "refs": [SCHEMA_RES]}
                )
                assert result.is_error is True, name
                fault = structured(result)["data"]["fault"]
                assert fault["code"] == "invalid_argument"
                assert "relative to the manifest" in fault["message"]
                assert fault["details"]["code"] == "catalog-path-absolute"
                assert fault["details"]["record"] == SCHEMA_RES
            assert opened == []

            await upload_files(client, workspace, {"catalog.toml": manifest_text()})
            result, verified = await call(
                client,
                "pyxsd_catalog_verify",
                {**catalog_args(workspace), "refs": [SCHEMA_RES]},
            )
            assert result.is_error is False
            assert verified["data"]["verified"][0]["sha256"] == sha(XSD)

    anyio.run(scenario)


def test_catalog_verify_remote_denied_before_fetch(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            transport = FakeTransport(XSD.encode())
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]
            result = await client.call_tool(
                "pyxsd_catalog_verify", {**catalog_args(workspace), "refs": [REMOTE_RES]}
            )
            assert result.is_error is True
            assert structured(result)["data"]["fault"]["code"] == "resource-denied"
            assert transport.requests == []
            assert not (services.pipeline.cache_root / "objects").exists()

    anyio.run(scenario)


def test_catalog_lock_lifecycle(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            args = catalog_args(workspace)

            missing_profile = await client.call_tool(
                "pyxsd_catalog_lock", {**args, "action": "create", "refs": [SCHEMA_RES]}
            )
            assert structured(missing_profile)["data"]["fault"]["code"] == "invalid_argument"
            wrong_kind = await client.call_tool(
                "pyxsd_catalog_lock",
                {**args, "action": "create", "profile": UBL_ID, "refs": [SCHEMA_RES]},
            )
            assert wrong_kind.is_error is True
            missing_lock = await client.call_tool(
                "pyxsd_catalog_lock", {**args, "action": "verify"}
            )
            assert structured(missing_lock)["data"]["fault"]["code"] == "invalid_argument"
            garbage_lock = await client.call_tool(
                "pyxsd_catalog_lock",
                {**args, "action": "verify", "lock_json": "hello"},
            )
            assert structured(garbage_lock)["data"]["fault"]["code"] == "lock-stale"

            result, created = await call(
                client,
                "pyxsd_catalog_lock",
                {**args, "action": "create", "profile": PROFILE_ID, "refs": [SCHEMA_RES]},
            )
            assert result.is_error is False
            assert created["data"]["profile"] == PROFILE_ID
            assert created["data"]["resources"] == [SCHEMA_RES]
            assert "lock" not in created["data"]
            lock_json = created["data"]["lock_json"]
            assert PROFILE_ID in lock_json
            assert [a["kind"] for a in created["artifacts"]] == ["catalog-lock"]
            stored = await services.outputs.read(
                created["artifacts"][0]["id"],
                offset=0,
                length=created["artifacts"][0]["size"],
            )
            assert stored.decode() == lock_json

            _r, verified = await call(
                client,
                "pyxsd_catalog_lock",
                {**args, "action": "verify", "lock_json": lock_json},
            )
            assert verified["data"]["changes"] == []

            await upload_files(client, workspace, {"catalog.toml": manifest_text(revision="2")})
            stale = await client.call_tool(
                "pyxsd_catalog_lock",
                {**args, "action": "verify", "lock_json": lock_json},
            )
            assert stale.is_error is True
            fault = structured(stale)["data"]["fault"]
            assert fault["code"] == "lock-stale"
            assert fault["details"]["error"]["pointer"].startswith("/manifests/")

            no_refs = await client.call_tool(
                "pyxsd_catalog_lock",
                {**args, "action": "update", "lock_json": lock_json},
            )
            assert structured(no_refs)["data"]["fault"]["code"] == "invalid_argument"

            _r, updated = await call(
                client,
                "pyxsd_catalog_lock",
                {**args, "action": "update", "lock_json": lock_json, "refs": [SCHEMA_RES]},
            )
            assert updated["data"]["changes"]
            assert all(c["pointer"].startswith("/manifests/") for c in updated["data"]["changes"])
            new_lock = updated["data"]["lock_json"]
            assert [a["kind"] for a in updated["artifacts"]] == ["catalog-lock"]
            _r, reverified = await call(
                client,
                "pyxsd_catalog_lock",
                {**args, "action": "verify", "lock_json": new_lock},
            )
            assert reverified["data"]["changes"] == []

            _r, profile_only = await call(
                client,
                "pyxsd_catalog_lock",
                {**args, "action": "create", "profile": PROFILE_ID},
            )
            assert profile_only["data"]["resources"] == []
            _r, profile_verified = await call(
                client,
                "pyxsd_catalog_lock",
                {
                    **args,
                    "action": "verify",
                    "lock_json": profile_only["data"]["lock_json"],
                },
            )
            assert profile_verified["data"]["changes"] == []

    anyio.run(scenario)


FORMULA_FIXTURES = Path(__file__).parent.parent / "catalog" / "fixtures" / "formulas"
FORMULA_MANIFESTS = ("base.toml", "contributor-a.toml", "contributor-b.toml")
FORMULA_MEMBERS = (
    *FORMULA_MANIFESTS,
    "bar.xsd",
    "bar-to-foo.xsl",
    "a-template.xsl",
    "b-config.json",
)
FORMULA_ID = "catalog:demo/formula/bar-to-foo@1"
DIRECT_TRANSFORM = "catalog:demo/transform/bar-to-foo-direct@1"
A_TRANSFORMS = (
    "catalog:demo/transform/a-bar-to-html@1",
    "catalog:demo/transform/a-html-to-foo@1",
)
B_TRANSFORM = "catalog:demo/transform/b-bar-to-foo@1"
OTHER_TRANSFORM = "catalog:demo/transform/bar-to-bar@1"
BAR_PROFILE_ID = "catalog:demo/profile/bar-profile@1"
BAR_XML_ID = "catalog:demo/format/bar-xml@1"
BAR_OTHER_ID = "catalog:demo/format/bar-other@1"
DIRECT_RESOURCES = ["catalog:demo/resource/bar-xsd@1", "catalog:demo/resource/stylesheet@1"]
OTHER_FORMULA = """
catalog_version = 1
manifest_id = "mcp/test_pipeline_tools/other"
namespace = "demo"
manifest_revision = "1"

[formats.bar-other]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.bar-other+xml"

[formats.lonely-in]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.lonely-in+xml"

[formats.lonely-out]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.lonely-out+xml"

[transforms.bar-to-bar]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-other@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.bar-to-bar]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-other@1"

[formulas.no-route]
revision = "1"
input = "format/lonely-in@1"
output = "format/lonely-out@1"
"""


def reply_data(envelope):
    """Return a lock reply without its inline lock document."""
    return {key: value for key, value in envelope["data"].items() if key != "lock_json"}


def _formula_upload_files():
    files = {
        f"catalogs/{name}": (FORMULA_FIXTURES / name).read_text(encoding="utf-8")
        for name in FORMULA_MEMBERS
    }
    files["catalogs/extra.toml"] = OTHER_FORMULA
    return files


def test_catalog_lock_formula_selection_agrees_with_the_cli(tmp_path, monkeypatch, capsys):
    locks = {}

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, _formula_upload_files())
            args = {
                "workspace_id": workspace,
                "catalog_manifests": [
                    {"path": f"catalogs/{name}"} for name in (*FORMULA_MANIFESTS, "extra.toml")
                ],
            }

            def call_lock(**arguments):
                return call(client, "pyxsd_catalog_lock", {**args, **arguments})

            # A formula with several discovered routes requires an explicit chain.
            result, ambiguous = await call_lock(action="create", formula=FORMULA_ID)
            assert result.is_error
            fault = ambiguous["data"]["fault"]
            assert fault["code"] == "invalid_argument"
            assert "multiple discovered routes" in fault["message"]

            result, created = await call_lock(
                action="create",
                formula=FORMULA_ID,
                transform_ids=[DIRECT_TRANSFORM],
            )
            assert result.is_error is False, created
            assert created["data"]["action"] == "create"
            assert created["data"]["formula"] == FORMULA_ID
            assert created["data"]["transforms"] == [DIRECT_TRANSFORM]
            assert "implementation" not in created["data"]
            assert "profile" not in created["data"]
            assert created["data"]["resources"] == DIRECT_RESOURCES
            assert [a["kind"] for a in created["artifacts"]] == ["catalog-lock"]
            locks["direct.lock.json"] = created["data"]["lock_json"]
            document = json.loads(locks["direct.lock.json"])
            assert document["lock_version"] == 1
            assert document["records"]["formula"] == FORMULA_ID
            assert document["records"]["transforms"] == [DIRECT_TRANSFORM]
            assert "implementation" not in document["records"]
            for lock_json in locks.values():
                _, verified = await call_lock(action="verify", lock_json=lock_json)
                assert verified["data"]["changes"] == []
            _, updated = await call_lock(
                action="update", lock_json=locks["direct.lock.json"], refs=DIRECT_RESOURCES
            )
            assert updated["data"]["changes"] == []
            assert updated["data"]["lock_json"] == locks["direct.lock.json"]

            # A create request chooses exactly one of profile and formula.
            for arguments, message in (
                (
                    {"profile": BAR_PROFILE_ID, "transform_ids": [DIRECT_TRANSFORM]},
                    "transform_ids require a formula selection",
                ),
                (
                    {"formula": FORMULA_ID},
                    "Creating a lock requires a profile or a formula",
                ),
            ):
                if "formula" in arguments and arguments["formula"] == FORMULA_ID:
                    result, rejected = await call_lock(action="create", **arguments)
                    assert rejected["data"]["fault"]["code"] == "invalid_argument"
                    assert "multiple discovered routes" in rejected["data"]["fault"]["message"]
                else:
                    result, rejected = await call_lock(action="create", **arguments)
                    assert result.is_error
                    assert rejected["data"]["fault"]["code"] == "invalid_argument"
                    assert message in rejected["data"]["fault"]["message"]
            _, neither = await call_lock(action="create", refs=[DIRECT_RESOURCES[0]])
            assert "profile or a formula" in neither["data"]["fault"]["message"]
            _, both = await call_lock(action="create", profile=BAR_PROFILE_ID, formula=FORMULA_ID)
            assert both["data"]["fault"]["code"] == "invalid_argument"
            assert (
                both["data"]["fault"]["message"]
                == "Creating a lock accepts a profile or a formula, not both"
            )
            _, duplicate = await call_lock(
                action="create",
                formula=FORMULA_ID,
                transform_ids=[DIRECT_TRANSFORM, DIRECT_TRANSFORM],
            )
            assert duplicate["data"]["fault"]["code"] == "invalid_argument"
            wrong_kind = await client.call_tool(
                "pyxsd_catalog_lock",
                {
                    **args,
                    "action": "create",
                    "formula": FORMULA_ID,
                    "transform_ids": [BAR_PROFILE_ID],
                },
            )
            assert wrong_kind.is_error
            _, wrong_route = await call_lock(
                action="create",
                formula=FORMULA_ID,
                transform_ids=[OTHER_TRANSFORM],
            )
            assert wrong_route["data"]["fault"]["code"] == "invalid_argument"
            _, absent_transform = await call_lock(
                action="create",
                formula=FORMULA_ID,
                transform_ids=["catalog:demo/transform/absent@1"],
            )
            assert absent_transform["data"]["fault"]["code"] == "invalid_argument"
            _, no_route = await call_lock(
                action="create", formula="catalog:demo/formula/no-route@1"
            )
            assert no_route["data"]["fault"]["code"] == "invalid_argument"
            assert "no route is discovered" in no_route["data"]["fault"]["message"]
            for arguments in (
                {"formula": BAR_PROFILE_ID},
                {"formula": FORMULA_ID, "implementation": DIRECT_TRANSFORM},
            ):
                result = await client.call_tool(
                    "pyxsd_catalog_lock", {**args, "action": "create", **arguments}
                )
                assert result.is_error is True
            # Existing profile requests remain unchanged.
            _, profile = await call_lock(action="create", profile=BAR_PROFILE_ID)
            assert reply_data(profile) == {
                "action": "create",
                "profile": BAR_PROFILE_ID,
                "resources": [],
            }
            assert "implementation" not in profile["data"]
            assert json.loads(profile["data"]["lock_json"])["lock_version"] == 1
            _, profile_verified = await call_lock(
                action="verify", lock_json=profile["data"]["lock_json"]
            )
            assert profile_verified["data"]["changes"] == []

    anyio.run(scenario)
    # The CLI resolves the same selection to the same lock text and messages.
    monkeypatch.chdir(tmp_path)
    shutil.copytree(FORMULA_FIXTURES, "catalogs")
    Path("catalogs/extra.toml").write_text(OTHER_FORMULA, encoding="utf-8")
    options = ["--catalog", "catalogs", "--cache-root", "cli-cache", "--json"]

    def cli(*arguments):
        return pipeline_cli.main(["catalog", "lock", *arguments, *options])

    def read(stream):
        return json.loads(getattr(capsys.readouterr(), stream))

    assert cli("create", "ambiguous.lock.json", FORMULA_ID) == 2
    error = read("err")["error"]
    assert (error["code"], "multiple discovered routes" in error["message"]) == ("usage", True)
    assert cli("create", "direct.lock.json", FORMULA_ID, "--transform", DIRECT_TRANSFORM) == 0
    assert read("out")["lock_json"] == locks["direct.lock.json"]
    assert cli("verify", "direct.lock.json") == 0
    assert read("out")["changes"] == []
    assert cli("create", "profile.lock.json", BAR_PROFILE_ID, "--transform", DIRECT_TRANSFORM) == 2
    error = read("err")["error"]
    assert (error["code"], error["message"]) == (
        "usage",
        "--transform requires a formula selection",
    )


@pytest.mark.parametrize("case", ["verify", "update", "stale"])
def test_catalog_lock_review_metadata_only_update_and_stale_routes(tmp_path, case, monkeypatch):
    from pyxsd.catalog import CatalogLock

    def refuse_reads(*args):
        pytest.fail("zero-resource update and metadata verification must not read resources")

    if case == "update":
        monkeypatch.setattr(CatalogLock, "_read_resources", refuse_reads)

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            await upload_files(
                client,
                workspace,
                {
                    "base.toml": (FORMULA_FIXTURES / "base.toml").read_text(encoding="utf-8"),
                    "extra.toml": OTHER_FORMULA,
                },
            )
            args = {
                "workspace_id": workspace,
                "catalog_manifests": [{"path": "base.toml"}, {"path": "extra.toml"}],
            }

            async def lock(**arguments):
                _, reply = await call(client, "pyxsd_catalog_lock", {**args, **arguments})
                return reply["data"]

            if case == "verify":
                created = await lock(
                    action="create", formula=FORMULA_ID, transform_ids=[DIRECT_TRANSFORM]
                )
                assert created["resources"] == DIRECT_RESOURCES
                assert await lock(action="verify", lock_json=created["lock_json"]) == {
                    "action": "verify",
                    "changes": [],
                }
                stale_version = json.loads(created["lock_json"])
                stale_version["lock_version"] = 2
                rejected = await lock(action="verify", lock_json=json.dumps(stale_version))
                assert rejected["fault"]["code"] == "lock-stale"
            elif case == "update":
                created = await lock(action="create", formula="catalog:demo/formula/bar-to-bar@1")
                assert created["resources"] == []
                updated = await lock(action="update", lock_json=created["lock_json"])
                assert "fault" not in updated, updated
                assert updated["changes"] == []
                assert updated["lock_json"] == created["lock_json"]
            else:
                created = await lock(
                    action="create", formula=FORMULA_ID, transform_ids=[DIRECT_TRANSFORM]
                )
                base = (FORMULA_FIXTURES / "base.toml").read_text(encoding="utf-8")
                changed = base.replace(
                    'guarantees = ["keeps-bar-ids", "keeps-values"]\nmodes = [\n'
                    '  { transport = "in-process", requirements = ["requirement/direct-python@1"] },',
                    'guarantees = ["keeps-bar-ids"]\nmodes = [\n'
                    '  { transport = "in-process", requirements = ["requirement/direct-python@1"] },',
                )
                assert changed != base
                await upload_files(client, workspace, {"base.toml": changed})
                rejected = await lock(action="verify", lock_json=created["lock_json"])
                assert rejected["fault"]["code"] == "lock-stale"

    anyio.run(scenario)


def test_pipeline_inspect_zero_reads_and_d5_evidence(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            secret_doc = f'<?xml-model href="secret.xsd" schematypens="{XSD_NS}"?>' + VALID
            await upload_files(client, workspace, base_files(secret_doc))
            result, inspected = await call(
                client, "pyxsd_pipeline_inspect", pipeline_args(workspace)
            )
            assert result.is_error is False
            inspection = inspected["data"]["inspection"]
            assert inspection["associations"]["total_associations"] == 1
            assert inspection["associations"]["associations"][0]["href"] == "secret.xsd"
            assert inspection["candidates"][0]["record_id"] == UBL_ID

            grouped = GROUP_PI_A + GROUP_PI_B + f'<?xml-model schematypens="{XSD_NS}"?>' + VALID
            await upload_files(
                client,
                workspace,
                {"invoice.xml": grouped, "a.xsd": XSD, "b.xsd": XSD + "<!-- b -->\n"},
            )
            _r, grouped_result = await call(
                client, "pyxsd_pipeline_inspect", pipeline_args(workspace, group="g1")
            )
            report = grouped_result["data"]["inspection"]["associations"]
            assert report["group"] == "g1"
            assert report["total_associations"] == 2
            assert [(d["ordinal"], d["selected"]) for d in report["decisions"]] == [
                (0, True),
                (1, False),
            ]
            assert report["total_issues"] == 1
            issue = report["issues"][0]
            assert issue["code"] == "association-href-required"
            assert issue["location"]["span"]["line"] == 1
            assert issue["location"]["span"]["start"] < issue["location"]["span"]["end"]
            assert issue["excerpt"].startswith("<?xml-model")
            first = report["associations"][0]
            assert first["source_location"]["span"]["start"] == 0
            assert first["group"] == "g1"

            missing = await client.call_tool(
                "pyxsd_pipeline_inspect",
                pipeline_args(workspace, document={"path": "absent.xml"}),
            )
            assert missing.is_error is True
            assert structured(missing)["data"]["fault"]["code"] == "not_found"

    anyio.run(scenario)


def test_inspection_routes_compile_never_store_document_outputs(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files(MODEL_PI + VALID))
            calls = []
            original = services.outputs.put_bytes

            async def counting(*args, **kwargs):
                calls.append((args, kwargs))
                return await original(*args, **kwargs)

            services.outputs.put_bytes = counting
            try:
                for name, extra in (
                    ("pyxsd_pipeline_inspect", {}),
                    (
                        "pyxsd_pipeline_routes",
                        {"target_format": XHTML_ID, "source_format": UBL_ID},
                    ),
                    ("pyxsd_pipeline_compile", {"profile": PROFILE_ID}),
                ):
                    result = await client.call_tool(name, pipeline_args(workspace, **extra))
                    assert result.is_error is False, name
            finally:
                services.outputs.put_bytes = original
            assert calls == []

    anyio.run(scenario)


def test_pipeline_routes_compile_and_cli_identical_ids(tmp_path):
    from dataclasses import asdict

    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.records import ProviderRecord
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.catalog.sources import FileCatalogSource
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.facade import Pipeline
    from pyxsd.pipeline.presentation import present_routes
    from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
    from pyxsd.pipeline.xslt import XsltProvider
    from pyxsd.providers.registry import ProviderRegistry
    from pyxsd.remote import RemoteResourcePolicy
    from pyxsd.xdm.nodes import XdmDocument

    facade_dir = tmp_path / "facade"
    facade_dir.mkdir()
    for name, text in base_files().items():
        (facade_dir / name).write_text(text, encoding="utf-8")
    catalog = Catalog.discover(
        [FileCatalogSource(facade_dir / "catalog.toml")],
        entry_points=lambda: catalog_points("pyxsd"),
    )
    from pyxsd.catalog.cache import ResourceCache

    cache = object.__new__(ResourceCache)
    object.__setattr__(cache, "root", facade_dir / "cache")
    store = VerifiedResourceStore(cache)
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(allow_remote_hints=False, allow_local_remote=False),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    registry = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    for record in catalog.records.values():
        if isinstance(record, ProviderRecord) and "transform.xslt" in record.capabilities:
            registry.register(record, XsltProvider)
    digest = hashlib.sha256(VALID.encode()).hexdigest()
    document = PipelineDocument(
        (XdmDocument.parse(VALID.encode(), document_uri=BASE_A, base_uri=BASE_A),),
        FormatRef("application/xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("invoice.xml", BASE_A, digest)),
    )
    source = FormatRef("application/xml", catalog_id=UBL_ID, representation="xdm-document")
    target = FormatRef("application/xhtml+xml", catalog_id=XHTML_ID, representation="xdm-document")
    cli_routes = Pipeline(catalog=catalog, providers=registry, resource_policy=policy).routes(
        document, target, source=source
    )
    cli_route = asdict(present_routes(cli_routes))["available"][0]

    async def scenario():
        async with connected(tmp_path / "state") as (client, _services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            _r, routes = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    document_base_uri=BASE_A,
                ),
            )
            route = routes["data"]["routes"]["available"][0]
            assert route["id"] == cli_route["id"]
            assert route["plan_identity"] == cli_route["plan_identity"]
            assert [s["transform_id"] for s in route["steps"]] == [TO_XHTML_ID]

            _r, profile_plan = await call(
                client,
                "pyxsd_pipeline_compile",
                pipeline_args(workspace, profile=PROFILE_ID, document_base_uri=BASE_A),
            )
            # Route plan identities above are the canonical cross-surface
            # identities; a compiled profile plan also embeds the schema
            # resource source URI, which is the capture path under MCP.
            assert len(profile_plan["data"]["plan"]["identity"]) == 64
            assert {n["id"] for n in profile_plan["data"]["plan"]["nodes"]} == {"check-invoice"}

            await upload_files(client, workspace, {"invoice.xml": MODEL_PI + VALID})
            _r, assoc_plan = await call(
                client,
                "pyxsd_pipeline_compile",
                pipeline_args(workspace, hints="document"),
            )
            assert "association-0001" in {n["id"] for n in assoc_plan["data"]["plan"]["nodes"]}
            _r, additive_plan = await call(
                client,
                "pyxsd_pipeline_compile",
                pipeline_args(workspace, profile=PROFILE_ID, hints="additive"),
            )
            assert {"check-invoice", "association-0001"} <= {
                n["id"] for n in additive_plan["data"]["plan"]["nodes"]
            }

    anyio.run(scenario)


def test_pipeline_settings_change_route_identity(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            _r, routes = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    document_base_uri=BASE_A,
                ),
            )
            route_id = routes["data"]["routes"]["available"][0]["id"]
            mismatch = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    document_base_uri=BASE_B,
                    route_id=route_id,
                    outputs=["result.xml"],
                ),
            )
            assert mismatch.is_error is True
            fault = structured(mismatch)["data"]["fault"]
            assert fault["code"] == "route-unknown"
            assert fault["details"]["error"]["remediation"]["summary"]

            grouped = GROUP_PI_A + GROUP_PI_B + VALID
            await upload_files(
                client,
                workspace,
                {"invoice.xml": grouped, "a.xsd": XSD, "b.xsd": XSD + "<!-- b -->\n"},
            )
            ids = {}
            for group in ("g1", "g2"):
                _r, grouped_routes = await call(
                    client,
                    "pyxsd_pipeline_routes",
                    pipeline_args(
                        workspace,
                        source_format=UBL_ID,
                        target_format=XHTML_ID,
                        hints="document",
                        group=group,
                    ),
                )
                ids[group] = grouped_routes["data"]["routes"]["available"][0]["id"]
            assert ids["g1"] != ids["g2"]

            catalog_doc = '<?oasis-xml-catalog catalog="doc-catalog.xml"?>' + MODEL_PI + VALID
            catalog_file = (
                '<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
                '<uri name="/workspace/hint.xsd" uri="mapped.xsd"/></catalog>'
            )
            await upload_files(
                client,
                workspace,
                {
                    "invoice.xml": catalog_doc,
                    "doc-catalog.xml": catalog_file,
                    "mapped.xsd": XSD + "<!-- mapped -->\n",
                },
            )
            doc_ids = {}
            for allowed in (True, False):
                _r, doc_routes = await call(
                    client,
                    "pyxsd_pipeline_routes",
                    pipeline_args(
                        workspace,
                        source_format=UBL_ID,
                        target_format=XHTML_ID,
                        hints="document",
                        allow_document_catalogs=allowed,
                    ),
                )
                doc_ids[allowed] = doc_routes["data"]["routes"]["available"][0]["id"]
            assert doc_ids[True] != doc_ids[False]

    anyio.run(scenario)


def test_disabled_and_fragment_stylesheet_candidates_retained(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files(STYLESHEET_PI + VALID))
            _r, disabled = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    hints="inspect",
                ),
            )
            blocked = disabled["data"]["routes"]["blocked"]
            assert blocked
            assert blocked[0]["steps"][0]["transform_id"].endswith("association-0001@1")
            assert "disabled" in blocked[0]["remediation"][0]["summary"]
            before = await services.outputs.list()
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    hints="inspect",
                    route_id=blocked[0]["id"],
                    outputs=["result.xml"],
                ),
            )
            assert result.is_error
            fault = payload["data"]["fault"]
            assert fault["code"] == "route-blocked"
            setup = fault["details"]["setup"]
            assert setup["formula"] == blocked[0]["id"]
            (setup_route,) = setup["routes"]
            assert setup_route["id"] == blocked[0]["id"]
            assert setup_route["state"] == "blocked"
            assert setup_route["steps"][0]["transform_id"].endswith("association-0001@1")
            assert setup_route["steps"][0]["transport"] == "in-process"
            assert any(
                "disabled" in item["command"].lower() for item in setup_route["instructions"]
            )
            assert payload["artifacts"] == []
            assert await services.outputs.list() == before

            fragment_doc = '<?xml-stylesheet href="#frag" type="text/xsl"?>' + VALID
            await upload_files(client, workspace, {"invoice.xml": fragment_doc})
            _r, fragment = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    hints="document",
                ),
            )
            frag_blocked = [
                r
                for r in fragment["data"]["routes"]["blocked"]
                if r["steps"] and r["steps"][0]["transform_id"].endswith("association-0001@1")
            ]
            assert frag_blocked
            assert "fragment-only" in frag_blocked[0]["remediation"][0]["summary"]
            before = await services.outputs.list()
            result, payload = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    hints="document",
                    route_id=frag_blocked[0]["id"],
                    outputs=["result.xml"],
                ),
            )
            assert result.is_error
            fault = payload["data"]["fault"]
            assert fault["code"] == "route-blocked"
            setup = fault["details"]["setup"]
            assert setup["formula"] == frag_blocked[0]["id"]
            (setup_route,) = setup["routes"]
            assert setup_route["id"] == frag_blocked[0]["id"]
            assert setup_route["state"] == "blocked"
            assert setup_route["steps"][0]["transform_id"].endswith("association-0001@1")
            assert setup_route["steps"][0]["transport"] == "in-process"
            assert any(
                "fragment-only" in item["command"].lower() for item in setup_route["instructions"]
            )
            assert payload["artifacts"] == []
            assert await services.outputs.list() == before

            await upload_files(client, workspace, {"invoice.xml": STYLESHEET_PI + VALID})
            _r, enabled = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    hints="document",
                ),
            )
            assert any(
                step["transform_id"].endswith("association-0001@1")
                for route in enabled["data"]["routes"]["available"]
                for step in route["steps"]
            )

    anyio.run(scenario)


def test_d5_errors_preserved_with_location_and_remediation(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            missing_doc = f'<?xml-model href="missing.xsd" schematypens="{XSD_NS}"?>' + VALID
            await upload_files(client, workspace, base_files(missing_doc))
            result = await client.call_tool(
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    hints="document",
                ),
            )
            assert result.is_error is True
            fault = structured(result)["data"]["fault"]
            assert fault["code"] == "association-resource-denied"
            error = fault["details"]["error"]
            assert error["code"] == "association-resource-denied"
            assert error["operational"] is True
            assert error["exit_code"] == 3
            assert error["remediation"]["summary"]
            assert error["location"]["span"]["line"] == 1
            assert error["association"]["href"] == "missing.xsd"
            assert error["report"] is not None

            limited_doc = '<?xml-model href="hint.xsd"?>' * 1030 + VALID
            await upload_files(client, workspace, {"invoice.xml": limited_doc})
            limited = await client.call_tool(
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    hints="document",
                ),
            )
            assert limited.is_error is True
            limited_fault = structured(limited)["data"]["fault"]
            assert limited_fault["code"] == "association-limit"
            assert limited_fault["details"]["error"]["budget"] == "max_candidate_pis"
            assert limited_fault["details"]["error"]["configured"] == 1024
            assert limited_fault["details"]["error"]["observed"] > 1024

    anyio.run(scenario)


def test_pipeline_run_artifacts_and_blocked_external(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, base_files())
            _r, routes = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(workspace, source_format=UBL_ID, target_format=XHTML_ID),
            )
            route_id = routes["data"]["routes"]["available"][0]["id"]
            result, ran = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    route_id=route_id,
                    outputs=["result.xml"],
                ),
            )
            assert result.is_error is False
            assert ran["data"]["result"]["validity"] == "not_evaluated"
            assert ran["data"]["result"]["provenance"]["route_id"] == route_id
            assert ran["data"]["outputs"][0]["name"] == "result.xml"
            assert [a["kind"] for a in ran["artifacts"]] == ["pipeline-output"]
            data = await services.outputs.read(
                ran["artifacts"][0]["id"], offset=0, length=ran["artifacts"][0]["size"]
            )
            assert b"<html" in data and b"invoice" in data
            assert ran["data"]["outputs"][0]["digest"] == hashlib.sha256(data).hexdigest()
            assert ran["data"]["outputs"][0]["id"] == ran["artifacts"][0]["id"]
            assert Path(ran["artifacts"][0]["path"]).name == "result.xml"

            _r, chained = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    transform_ids=[TO_XHTML_ID],
                    outputs=["chain.xml"],
                ),
            )
            assert chained["data"]["outputs"][0]["name"] == "chain.xml"

            before = await services.outputs.list()
            blocked = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    transform_ids=[TO_PDF_ID],
                    outputs=["result.pdf"],
                ),
            )
            assert blocked.is_error is True
            assert structured(blocked)["data"]["fault"]["code"] == "route-blocked"
            after = await services.outputs.list()
            assert len(after[0]) == len(before[0])

            await upload_files(client, workspace, {"invoice.xml": INVALID})
            _r, gated_routes = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    profile=PROFILE_ID,
                ),
            )
            gated_id = gated_routes["data"]["routes"]["available"][0]["id"]
            _r, gated = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    profile=PROFILE_ID,
                    route_id=gated_id,
                    outputs=["gated.xml"],
                ),
            )
            assert gated["data"]["result"]["validity"] == "invalid"
            assert gated["data"]["outputs"] == []
            assert gated["artifacts"] == []

    anyio.run(scenario)


def test_overflow_spills_to_bounded_artifact(tmp_path):
    async def scenario():
        async with connected(tmp_path, limits=Limits(enforced=True, result_bytes=4096)) as (
            client,
            services,
        ):
            workspace = await create_workspace(client)
            grouped = (
                "".join(
                    f'<?xml-model href="hint.xsd" schematypens="{XSD_NS}" group="g{i}"?>'
                    for i in range(40)
                )
                + VALID
            )
            await upload_files(client, workspace, base_files(grouped))
            result, summary = await call(
                client, "pyxsd_pipeline_inspect", pipeline_args(workspace, group="g0")
            )
            assert result.is_error is False
            assert summary["data"]["bytes"] > 4096
            assert [a["kind"] for a in summary["artifacts"]] == ["result"]
            ref = summary["artifacts"][0]
            body = await services.outputs.read(ref["id"], offset=0, length=ref["size"])
            original = json.loads(body)
            assert original["data"]["inspection"]["candidates"][0]["record_id"] == UBL_ID

    anyio.run(scenario)


class _FakePool:
    def __init__(self, result, *, limits=None):
        self.result = result
        self.limits = Limits() if limits is None else limits
        self.calls = []

    async def run(self, operation, *, deadline):
        self.calls.append(operation)
        return WorkerReply(
            request_id=operation.request_id,
            role="clean",
            status="ok",
            result=self.result,
        )


class _WritingPool(_FakePool):
    def __init__(self, ref, data=b"actual-bytes", *, symlink=False, mkdir=False, limits=None):
        super().__init__(None, limits=limits)
        self.ref = ref
        self.data = data
        self.symlink = symlink
        self.mkdir = mkdir

    async def run(self, operation, *, deadline):
        self.calls.append(operation)
        root = Path(operation.output_directory)
        path = root / self.ref["name"]
        if self.symlink:
            target = root.parent / "outside.xml"
            target.write_bytes(self.data)
            path.symlink_to(target)
        elif self.mkdir:
            path.mkdir()
        elif self.data is not None:
            path.write_bytes(self.data)
        return WorkerReply(
            request_id=operation.request_id,
            role="clean",
            status="ok",
            result={"action": "run", "result": {"validity": "valid"}, "outputs": [self.ref]},
        )


def test_service_rejects_malformed_worker_replies(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (_client, services):
            from pyxsd.mcp.contracts import InlineFile

            workspace = await services.inputs.create()
            await services.inputs.put_files(
                workspace.id,
                [InlineFile(path=path, text=text) for path, text in base_files().items()],
            )
            pipeline = services.pipeline
            original_pool = pipeline.pool

            pipeline.pool = _FakePool({"unexpected": True})
            try:
                with pytest.raises(ToolError) as raised:
                    await pipeline.inspect(
                        PipelineInspectRequest(
                            workspace_id=workspace.id,
                            document=FileRef(path="invoice.xml"),
                            catalog_manifests=(FileRef(path="catalog.toml"),),
                        )
                    )
                assert raised.value.fault.code == "ipc_protocol"

                pipeline.pool = _FakePool([])
                with pytest.raises(ToolError) as raised:
                    await pipeline.inspect(
                        PipelineInspectRequest(
                            workspace_id=workspace.id,
                            document=FileRef(path="invoice.xml"),
                            catalog_manifests=(FileRef(path="catalog.toml"),),
                        )
                    )
                assert raised.value.fault.code == "ipc_protocol"

                route_request = PipelineRoutesRequest(
                    workspace_id=workspace.id,
                    document=FileRef(path="invoice.xml"),
                    catalog_manifests=(FileRef(path="catalog.toml"),),
                    target_format=XHTML_ID,
                )
                pipeline.pool = _FakePool({"action": "routes", "routes": "not-a-dict"})
                with pytest.raises(ToolError) as raised:
                    await pipeline.routes(route_request)
                assert raised.value.fault.code == "ipc_protocol"

                pipeline.pool = _FakePool(
                    {"action": "routes", "routes": {}, "setup": ["not-a-dict"]}
                )
                with pytest.raises(ToolError) as raised:
                    await pipeline.routes(route_request)
                assert raised.value.fault.code == "ipc_protocol"

                pipeline.pool = _FakePool({"action": "run", "result": {"validity": "valid"}})
                with pytest.raises(ToolError) as raised:
                    await pipeline.run(
                        PipelineRunRequest(
                            workspace_id=workspace.id,
                            document=FileRef(path="invoice.xml"),
                            catalog_manifests=(FileRef(path="catalog.toml"),),
                            source_format=UBL_ID,
                            transform_ids=(TO_XHTML_ID,),
                            outputs=("result.xml",),
                        )
                    )
                assert raised.value.fault.code == "ipc_protocol"

                pipeline.pool = _FakePool(
                    {
                        "action": "run",
                        "result": {"validity": "valid"},
                        "outputs": [{"bogus": 1}],
                    }
                )
                with pytest.raises(ToolError) as raised:
                    await pipeline.run(
                        PipelineRunRequest(
                            workspace_id=workspace.id,
                            document=FileRef(path="invoice.xml"),
                            catalog_manifests=(FileRef(path="catalog.toml"),),
                            source_format=UBL_ID,
                            transform_ids=(TO_XHTML_ID,),
                            outputs=("result.xml",),
                        )
                    )
                assert raised.value.fault.code == "ipc_protocol"
            finally:
                pipeline.pool = original_pool

    anyio.run(scenario)


def test_service_verifies_run_output_integrity(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (_client, services):
            from pyxsd.mcp.contracts import InlineFile

            workspace = await services.inputs.create()
            await services.inputs.put_files(
                workspace.id,
                [InlineFile(path=path, text=text) for path, text in base_files().items()],
            )
            pipeline = services.pipeline
            original_pool = pipeline.pool

            def request():
                return PipelineRunRequest(
                    workspace_id=workspace.id,
                    document=FileRef(path="invoice.xml"),
                    catalog_manifests=(FileRef(path="catalog.toml"),),
                    source_format=UBL_ID,
                    transform_ids=(TO_XHTML_ID,),
                    outputs=("result.xml",),
                )

            actual = b"actual-bytes"
            wrong_digest = {
                "name": "result.xml",
                "media_type": "application/xhtml+xml",
                "size": len(actual),
                "digest": hashlib.sha256(b"other").hexdigest(),
            }
            pipeline.pool = _WritingPool(wrong_digest, actual)
            try:
                with pytest.raises(ToolError) as raised:
                    await pipeline.run(request())
                assert raised.value.fault.code == "source_changed"

                good_digest = hashlib.sha256(actual).hexdigest()
                good_ref = {**wrong_digest, "digest": good_digest}
                pipeline.pool = _WritingPool(good_ref, actual, symlink=True)
                with pytest.raises(ToolError) as raised:
                    await pipeline.run(request())
                assert raised.value.fault.code == "source_changed"

                pipeline.pool = _WritingPool(good_ref, None, mkdir=True)
                with pytest.raises(ToolError) as raised:
                    await pipeline.run(request())
                assert raised.value.fault.code == "source_changed"

                long_ref = {
                    **good_ref,
                    "size": 5,
                    "digest": hashlib.sha256(b"12345").hexdigest(),
                }
                pipeline.pool = _WritingPool(long_ref, b"123456789")
                with pytest.raises(ToolError) as raised:
                    await pipeline.run(request())
                assert raised.value.fault.code == "source_changed"

                oversized_ref = {**good_ref, "size": 10**9}
                pipeline.pool = _WritingPool(
                    oversized_ref,
                    None,
                    limits=Limits(enforced=True, output_bytes=4),
                )
                with pytest.raises(ToolError) as raised:
                    await pipeline.run(request())
                assert raised.value.fault.code == "quota_exceeded"
            finally:
                pipeline.pool = original_pool

    anyio.run(scenario)
