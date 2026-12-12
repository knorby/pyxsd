"""Real WeasyPrint rendering through trusted MCP execution (provisioned env only)."""

import os

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_pipeline_tools import call, pipeline_args, structured, upload_files
from tests.mcp.test_server import connected, create_workspace

XHTML_ID = "catalog:demo/format/xhtml@1"
PDF_ID = "catalog:demo/format/pdf@1"
TO_PDF_ID = "catalog:demo/transform/to-pdf@1"

XHTML = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Invoice</title></head>'
    "<body><h1>Invoice 2026-4</h1><p>Amount due</p></body></html>"
)


@pytest.fixture(autouse=True)
def require_weasyprint():
    if os.environ.get("PYXSD_REQUIRE_WEASYPRINT") == "1":
        __import__("weasyprint")
        return
    try:
        pytest.importorskip("weasyprint", exc_type=ImportError)
    except OSError as exc:
        pytest.skip(f"WeasyPrint native libraries unavailable: {exc}")


def manifest_text():
    return """
catalog_version = 1
namespace = "demo"
manifest_revision = "1"

[formats.xhtml]
revision = "1"
representation = "xdm-document"
media_type = "application/xhtml+xml"

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[providers.weasyprint]
revision = "1"
kind = "python"
distribution = "weasyprint"
entry_point = "pyxsd-weasyprint"
capabilities = ["render.html.pdf"]

[transforms.to-pdf]
revision = "1"
input = "format/xhtml@1"
output = "format/pdf@1"
provider = "provider/weasyprint@1"
capability = "render.html.pdf"
"""


def pdf_files():
    return {"catalog.toml": manifest_text(), "invoice.xhtml": XHTML}


async def _route_id(client, workspace):
    result, routes = await call(
        client,
        "pyxsd_pipeline_routes",
        pipeline_args(
            workspace,
            document={"path": "invoice.xhtml"},
            source_format=XHTML_ID,
            target_format=PDF_ID,
        ),
    )
    assert result.is_error is False, routes
    candidates = routes["data"]["routes"]["available"] + routes["data"]["routes"]["blocked"]
    assert candidates and [s["transform_id"] for s in candidates[0]["steps"]] == [TO_PDF_ID]
    return candidates[0]["id"]


def test_weasyprint_trusted_local_renders_pdf_artifact(tmp_path):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            route_id = await _route_id(client, workspace)
            result, ran = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    document={"path": "invoice.xhtml"},
                    source_format=XHTML_ID,
                    target_format=PDF_ID,
                    route_id=route_id,
                    outputs=["result.pdf"],
                ),
            )
            assert result.is_error is False, ran
            assert ran["data"]["result"]["provenance"]["route_id"] == route_id
            assert ran["artifacts"][0]["media_type"] == "application/pdf"
            data = await services.outputs.read(
                ran["artifacts"][0]["id"], offset=0, length=ran["artifacts"][0]["size"]
            )
            assert data.startswith(b"%PDF-")
            assert len(data) > len(b"%PDF-")

    anyio.run(scenario)


def test_weasyprint_disabled_backend_blocks_same_route_with_remediation(tmp_path):
    async def scenario():
        async with connected(tmp_path, execution_backend="disabled") as (client, services):
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            route_id = await _route_id(client, workspace)
            before = await services.outputs.list()
            result = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    document={"path": "invoice.xhtml"},
                    source_format=XHTML_ID,
                    target_format=PDF_ID,
                    route_id=route_id,
                    outputs=["result.pdf"],
                ),
            )
            assert result.is_error is True
            fault = structured(result)["data"]["fault"]
            assert fault["code"] == "route-blocked"
            assert route_id in fault["message"]
            assert fault["details"]["error"]["remediation"]["summary"]
            after = await services.outputs.list()
            assert len(after[0]) == len(before[0])

    anyio.run(scenario)
