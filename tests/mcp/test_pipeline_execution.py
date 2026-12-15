"""Trustedlocal pipeline execution, backend gating, and artifact capture safety."""

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_pipeline_tools import (
    VALID,
    XHTML_ID,
    XSD,
    XSLT,
    FakeTransport,
    cache_snapshot,
    call,
    pipeline_args,
    sha,
    structured,
    upload_files,
)
from tests.mcp.test_server import connected, create_workspace
from tests.providers.provider_fakes import Point, entry_point

from pyxsd.mcp.contracts import FileRef
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.pipeline_contracts import PipelineOutputRef
from pyxsd.mcp.pipeline_service import PipelineRunRequest
from pyxsd.providers.base import ProviderProbe

UBL_ID = "catalog:demo/format/ubl@1"
PDF_ID = "catalog:demo/format/pdf@1"
TO_XHTML_ID = "catalog:demo/transform/to-xhtml@1"
TO_PDF_ID = "catalog:demo/transform/to-pdf@1"
PDF_PROVIDER = "catalog:demo/provider/demo-pdf@1"
GRANT_REMOTE_URL = "https://example.test/remote.xsd"
GRANT_REMOTE_RES = "catalog:demo/resource/remote@1"
GRANT_REMOTE_PROFILE = "catalog:demo/profile/invoice-remote@1"


def remote_manifest_text():
    return (
        manifest_text()
        + f"""
[resources.remote]
revision = "1"
url = "{GRANT_REMOTE_URL}"
media_type = "application/xml"
sha256 = "{sha(XSD)}"

[schemas.remote-invoice]
revision = "1"
language = "xsd"
resource = "resource/remote@1"

[profiles.invoice-remote]
revision = "1"
source_format = "format/ubl@1"
actions = [{{id = "check-remote", kind = "validate", schema = "schema/remote-invoice@1"}}]
"""
    )


FAKE_CALLS: list[str] = []
FAKE_STATE: dict[str, object] = {"error": None}


def manifest_text():
    template = """
catalog_version = 1
namespace = "demo"
manifest_revision = "1"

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

[providers.xslt]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-xslt"
capabilities = ["transform.xslt"]

[providers.demo-pdf]
revision = "1"
kind = "python"
distribution = "demo-pdf"
entry_point = "demo-pdf"
capabilities = ["render.html.pdf"]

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

[schemas.invoice]
revision = "1"
language = "xsd"
resource = "resource/schema@1"

[transforms.to-xhtml]
revision = "1"
input = "format/ubl@1"
output = "format/xhtml@1"
provider = "provider/xslt@1"
capability = "transform.xslt"
settings = { stylesheet = "resource/view@1" }

[transforms.to-pdf]
revision = "1"
input = "format/ubl@1"
output = "format/pdf@1"
provider = "provider/demo-pdf@1"
capability = "render.html.pdf"
"""
    return template.replace("__XSD_SHA__", sha(XSD)).replace("__XSLT_SHA__", sha(XSLT))


def pdf_files():
    return {
        "catalog.toml": manifest_text(),
        "invoice.xml": VALID,
        "invoice.xsd": XSD,
        "view.xsl": XSLT,
    }


class _FakePdfAdapter:
    adapter_id = "fake.pdf"
    config_digest = None

    def transform(self, input, context):
        if FAKE_STATE["error"] is not None:
            raise FAKE_STATE["error"]
        from pyxsd.pipeline.values import FormatRef
        from pyxsd.xdm import as_xdm

        return input.document.replace_xdm(
            as_xdm(b"%PDF-fake"),
            action_id=context.action_id,
            format=FormatRef("application/pdf", representation="binary"),
        )


class FakePdfProvider:
    def probe(self, context):
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({"render.html.pdf"}),
            "FakePdf",
            "1",
            {},
            None,
        )

    def transform(self, record, *, resources, context):
        FAKE_CALLS.append(str(record.id))
        return _FakePdfAdapter()


class _InProcessTrusted:
    """Run the trusted pipeline path in-process with the fake provider installed."""

    def __init__(self, limits=None):
        self.calls = []
        self._limits = limits

    async def run_pipeline(
        self,
        capture,
        config,
        *,
        route_id=None,
        transform_ids=(),
        outputs,
        deadline,
        catalog_grant=None,
    ):
        self.calls.append(
            {
                "route_id": route_id,
                "transform_ids": tuple(transform_ids),
                "outputs": tuple(outputs),
                "catalog_grant": catalog_grant,
            }
        )
        from pyxsd.mcp.execution import (
            CapturedPipelineOutput,
            PipelineExecutionRequest,
            PipelineRunCapture,
            capture_pipeline_output,
        )
        from pyxsd.mcp.execution_main import execute_pipeline_request
        from pyxsd.mcp.workers import capture_to_wire

        wire = capture_to_wire(capture).model_copy(
            update={"root": str(Path(capture.root).resolve())}
        )
        with tempfile.TemporaryDirectory(prefix="fake-trusted-") as directory:
            request = PipelineExecutionRequest(
                request_id="execution",
                capture=wire,
                config=config,
                route_id=route_id,
                transform_ids=tuple(transform_ids),
                outputs=tuple(outputs),
                output_directory=directory,
                limits=self._limits if self._limits is not None else _limits(),
                catalog_grant=catalog_grant,
            )
            payload = execute_pipeline_request(request)
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                captured = tuple(
                    CapturedPipelineOutput(
                        PipelineOutputRef.model_validate(item),
                        capture_pipeline_output(
                            directory_fd,
                            PipelineOutputRef.model_validate(item),
                            limit=None,
                        ),
                    )
                    for item in payload["outputs"]
                )
            finally:
                os.close(directory_fd)
            return PipelineRunCapture(payload["result"], captured)


def _limits():
    from pyxsd.mcp.config import Limits

    return Limits(enforced=True)


@pytest.fixture
def fake_pdf_entry_point(monkeypatch):
    FAKE_CALLS.clear()
    FAKE_STATE["error"] = None
    point = Point(entry_point("demo-pdf", f"{__name__}:FakePdfProvider"), FakePdfProvider)

    def installed_entry_points(*, group):
        return (point,) if group == "pyxsd.providers" else ()

    monkeypatch.setattr(
        "pyxsd.providers.registry.importlib.metadata.entry_points", installed_entry_points
    )
    return point


async def _pdf_route(client, workspace):
    result, routes = await call(
        client,
        "pyxsd_pipeline_routes",
        pipeline_args(workspace, source_format=UBL_ID, target_format=PDF_ID),
    )
    assert result.is_error is False
    blocked = routes["data"]["routes"]["blocked"]
    assert blocked and [s["transform_id"] for s in blocked[0]["steps"]] == [TO_PDF_ID]
    return blocked[0]["id"]


def test_external_route_inspectable_and_blocked_without_backend(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            assert services.pipeline.trusted_execution is None
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            route_id = await _pdf_route(client, workspace)
            before = await services.outputs.list()

            result = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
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

            chained = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    transform_ids=[TO_PDF_ID],
                    outputs=["result.pdf"],
                ),
            )
            assert chained.is_error is True
            chain_fault = structured(chained)["data"]["fault"]
            assert chain_fault["code"] == "route-blocked"
            assert route_id in chain_fault["message"]

    anyio.run(scenario)


def test_builtin_only_run_needs_no_trusted_backend(tmp_path):
    async def scenario():
        async with connected(tmp_path, execution_backend="disabled") as (client, services):
            assert services.pipeline.trusted_execution is None
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            result, ran = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    transform_ids=[TO_XHTML_ID],
                    outputs=["result.xml"],
                ),
            )
            assert result.is_error is False
            data = await services.outputs.read(
                ran["artifacts"][0]["id"], offset=0, length=ran["artifacts"][0]["size"]
            )
            assert b"<html" in data

    anyio.run(scenario)


def test_trusted_local_installed_provider_route_and_chain_identity(tmp_path, fake_pdf_entry_point):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            fake = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = fake
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            route_id = await _pdf_route(client, workspace)

            result, ran = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=PDF_ID,
                    route_id=route_id,
                    outputs=["result.pdf"],
                ),
            )
            assert result.is_error is False, ran
            provenance = ran["data"]["result"]["provenance"]
            assert provenance["route_id"] == route_id
            probe_ids = [p["provider_id"] for p in provenance["provider_probes"]]
            assert PDF_PROVIDER in probe_ids
            assert [a["kind"] for a in ran["artifacts"]] == ["pipeline-output"]
            assert ran["artifacts"][0]["media_type"] == "application/pdf"
            data = await services.outputs.read(
                ran["artifacts"][0]["id"], offset=0, length=ran["artifacts"][0]["size"]
            )
            assert data == b"%PDF-fake"
            assert FAKE_CALLS == [TO_PDF_ID]
            assert fake.calls[-1]["route_id"] == route_id
            assert fake.calls[-1]["transform_ids"] == ()

            FAKE_CALLS.clear()
            chained_result, chained = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=PDF_ID,
                    transform_ids=[TO_PDF_ID],
                    outputs=["chain.pdf"],
                ),
            )
            assert chained_result.is_error is False, chained
            assert chained["data"]["result"]["provenance"]["route_id"] == route_id
            assert fake.calls[-1]["route_id"] is None
            assert fake.calls[-1]["transform_ids"] == (TO_PDF_ID,)
            assert FAKE_CALLS == [TO_PDF_ID]
            chain_data = await services.outputs.read(
                chained["artifacts"][0]["id"],
                offset=0,
                length=chained["artifacts"][0]["size"],
            )
            assert chain_data == b"%PDF-fake"
            assert len(fake_pdf_entry_point.load.arguments) == 2

    anyio.run(scenario)


def test_trusted_local_capability_without_installed_entry_point_is_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr("pyxsd.providers.registry.importlib.metadata.entry_points", lambda **_: ())

    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            route_id = await _pdf_route(client, workspace)
            before = await services.outputs.list()

            result = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=PDF_ID,
                    route_id=route_id,
                    outputs=["result.pdf"],
                ),
            )
            assert trusted.calls[-1]["route_id"] == route_id
            assert result.is_error is True
            envelope = structured(result)
            fault = envelope["data"]["fault"]
            assert fault["code"] == "route-blocked", fault
            summary = fault["details"]["error"]["remediation"]["summary"]
            assert "install the distribution 'demo-pdf'" in summary
            assert "entry point 'demo-pdf'" in summary
            assert envelope["artifacts"] == []
            assert await services.outputs.list() == before
            assert importlib.util.find_spec("pyxsd.pipeline.weasyprint") is None

    anyio.run(scenario)


def test_clean_worker_does_not_load_installed_provider(tmp_path, fake_pdf_entry_point):
    from tests.mcp.test_pipeline_worker import direct, make_config, make_operation, make_scene

    scene = make_scene(tmp_path, files={path: text.encode() for path, text in pdf_files().items()})
    config = make_config(scene, source_format=UBL_ID, target_format=PDF_ID)
    output = tmp_path / "output"
    output.mkdir()
    operation = make_operation(
        scene,
        config,
        "run",
        transform_ids=(TO_PDF_ID,),
        outputs=("result.pdf",),
        output_directory=str(output),
    )

    with pytest.raises(ToolError) as raised:
        direct(operation)
    assert raised.value.fault.code == "route-blocked"
    assert fake_pdf_entry_point.load.arguments == []
    assert list(output.iterdir()) == []


def test_trusted_dispatch_gated_on_backend_not_executor_presence(tmp_path, fake_pdf_entry_point):
    async def scenario():
        async with connected(tmp_path, execution_backend="disabled") as (client, services):
            fake = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = fake
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            result = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace, source_format=UBL_ID, transform_ids=[TO_PDF_ID], outputs=["r.pdf"]
                ),
            )
            assert result.is_error is True
            assert structured(result)["data"]["fault"]["code"] == "route-blocked"
            assert fake.calls == []
            assert FAKE_CALLS == []
            assert fake_pdf_entry_point.load.arguments == []

    anyio.run(scenario)


def test_trusted_provider_exception_stores_no_artifact(tmp_path, fake_pdf_entry_point):
    FAKE_STATE["error"] = RuntimeError("provider exploded")

    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            services.pipeline.trusted_execution = _InProcessTrusted(services.pipeline.limits)
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            before = await services.outputs.list()
            result = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace, source_format=UBL_ID, transform_ids=[TO_PDF_ID], outputs=["r.pdf"]
                ),
            )
            assert result.is_error is True
            fault = structured(result)["data"]["fault"]
            assert fault["code"] == "operational-error"
            after = await services.outputs.list()
            assert len(after[0]) == len(before[0])

    anyio.run(scenario)


def test_destination_preflight_and_no_arbitrary_host_destination(tmp_path, fake_pdf_entry_point):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            fake = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = fake
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())

            for arguments in (
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    transform_ids=[TO_PDF_ID],
                    outputs=["../escape.pdf"],
                ),
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    transform_ids=[TO_PDF_ID],
                    outputs=["result.pdf"],
                    destination="/tmp/escape.pdf",
                ),
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    transform_ids=[TO_PDF_ID],
                    outputs=["result.pdf"],
                    output_path="/tmp/escape.pdf",
                ),
            ):
                result = await client.call_tool("pyxsd_pipeline_run", arguments)
                assert result.is_error is True
            assert fake.calls == []
            assert FAKE_CALLS == []

            with pytest.raises(Exception) as raised:
                PipelineRunRequest(
                    workspace_id=workspace,
                    document=FileRef(path="invoice.xml"),
                    source_format=UBL_ID,
                    transform_ids=(TO_PDF_ID,),
                    outputs=("result.pdf",),
                    destination="/tmp/escape.pdf",  # type: ignore[call-arg]
                )
            assert raised.type.__name__ == "ValidationError"

    anyio.run(scenario)


def test_catalog_cache_grant_clean_to_trusted_replay(tmp_path, fake_pdf_entry_point):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            fake = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = fake
            workspace = await create_workspace(client)
            files = pdf_files()
            files["catalog.toml"] = remote_manifest_text()
            await upload_files(client, workspace, files)
            transport = FakeTransport(XSD.encode())
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]
            fetched = await client.call_tool(
                "pyxsd_catalog_fetch",
                {
                    "workspace_id": workspace,
                    "catalog_manifests": [{"path": "catalog.toml"}],
                    "refs": [GRANT_REMOTE_RES],
                    "allow_network": True,
                },
            )
            assert fetched.is_error is False
            before = cache_snapshot(services.pipeline.cache_root)
            clean_grants = []
            original = services.pipeline.pool.run

            async def capture(operation, *, deadline):
                if operation.action == "run":
                    clean_grants.append(operation.catalog_grant)
                return await original(operation, deadline=deadline)

            services.pipeline.pool.run = capture
            result, routes = await call(
                client,
                "pyxsd_pipeline_routes",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=PDF_ID,
                    profile=GRANT_REMOTE_PROFILE,
                ),
            )
            assert result.is_error is False, routes
            blocked = routes["data"]["routes"]["blocked"]
            assert blocked
            result, ran = await call(
                client,
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace,
                    source_format=UBL_ID,
                    target_format=PDF_ID,
                    profile=GRANT_REMOTE_PROFILE,
                    route_id=blocked[0]["id"],
                    outputs=["result.pdf"],
                ),
            )
            assert result.is_error is False, ran
            assert ran["data"]["result"]["validity"] == "valid"
            data = await services.outputs.read(
                ran["artifacts"][0]["id"], offset=0, length=ran["artifacts"][0]["size"]
            )
            assert data == b"%PDF-fake"
            assert transport.requests == [GRANT_REMOTE_URL]
            assert cache_snapshot(services.pipeline.cache_root) == before
            assert len(clean_grants) == 1 and clean_grants[0] is not None
            trusted_grant = fake.calls[-1]["catalog_grant"]
            assert trusted_grant is not None
            assert trusted_grant == clean_grants[0]
            assert [entry.record_id for entry in trusted_grant.entries] == [GRANT_REMOTE_RES]

    anyio.run(scenario)


def test_run_pipeline_subprocess_executes_builtin_route(tmp_path):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (_client, services):
            from pyxsd.mcp.contracts import InlineFile
            from pyxsd.mcp.execution import TrustedLocalExecution
            from pyxsd.mcp.pipeline_contracts import PipelineConfig

            workspace = await services.inputs.create()
            await services.inputs.put_files(
                workspace.id,
                [InlineFile(path=path, text=text) for path, text in pdf_files().items()],
            )
            refs = (FileRef(path="invoice.xml"), FileRef(path="catalog.toml"))
            async with services.inputs.operation_capture(workspace.id, refs) as capture:
                digest = next(i.digest for i in capture.files if i.path == "invoice.xml")
                config = PipelineConfig(
                    document=FileRef(path="invoice.xml"),
                    document_digest=digest,
                    catalog_manifests=(FileRef(path="catalog.toml"),),
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                )
                runtime = TrustedLocalExecution(tmp_path / "trusted", services.pipeline.limits)
                captured = await runtime.run_pipeline(
                    capture,
                    config,
                    transform_ids=(TO_XHTML_ID,),
                    outputs=("result.xml",),
                    deadline=time.monotonic() + 30,
                )
            assert b"<html" in captured.outputs[0].content
            ref = captured.outputs[0].ref
            assert ref.name == "result.xml"
            assert ref.digest == hashlib.sha256(captured.outputs[0].content).hexdigest()
            assert captured.result["provenance"]["route_id"]

    anyio.run(scenario)


def test_run_pipeline_subprocess_uses_fetched_schema_grant(tmp_path):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            from pyxsd.mcp.execution import TrustedLocalExecution
            from pyxsd.mcp.pipeline_contracts import PipelineConfig

            workspace = await create_workspace(client)
            files = pdf_files()
            files["catalog.toml"] = remote_manifest_text()
            await upload_files(client, workspace, files)
            transport = FakeTransport(XSD.encode())
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = lambda host, port: ["93.184.216.34"]
            fetched = await client.call_tool(
                "pyxsd_catalog_fetch",
                {
                    "workspace_id": workspace,
                    "catalog_manifests": [{"path": "catalog.toml"}],
                    "refs": [GRANT_REMOTE_RES],
                    "allow_network": True,
                },
            )
            assert fetched.is_error is False
            refs = (FileRef(path="invoice.xml"), FileRef(path="catalog.toml"))
            async with services.inputs.operation_capture(workspace, refs) as capture:
                digest = next(i.digest for i in capture.files if i.path == "invoice.xml")
                config = PipelineConfig(
                    document=FileRef(path="invoice.xml"),
                    document_digest=digest,
                    catalog_manifests=(FileRef(path="catalog.toml"),),
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    profile=GRANT_REMOTE_PROFILE,
                )
                runtime = TrustedLocalExecution(tmp_path / "trusted", services.pipeline.limits)
                async with services.pipeline._catalog_grant(capture, config) as grant:
                    assert grant.entries
                    captured = await runtime.run_pipeline(
                        capture,
                        config,
                        transform_ids=(TO_XHTML_ID,),
                        outputs=("result.xml",),
                        deadline=time.monotonic() + 30,
                        catalog_grant=grant,
                    )
            assert captured.result["validity"] == "valid"
            assert b"<html" in captured.outputs[0].content
            assert transport.requests == [GRANT_REMOTE_URL]

    anyio.run(scenario)


def test_run_pipeline_preflight_rejects_escape_before_spawn(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (_client, services):
            from pyxsd.mcp.contracts import InlineFile
            from pyxsd.mcp.execution import TrustedLocalExecution
            from pyxsd.mcp.pipeline_contracts import PipelineConfig

            workspace = await services.inputs.create()
            await services.inputs.put_files(
                workspace.id,
                [InlineFile(path=path, text=text) for path, text in pdf_files().items()],
            )
            refs = (FileRef(path="invoice.xml"), FileRef(path="catalog.toml"))
            async with services.inputs.operation_capture(workspace.id, refs) as capture:
                digest = next(i.digest for i in capture.files if i.path == "invoice.xml")
                config = PipelineConfig(
                    document=FileRef(path="invoice.xml"),
                    document_digest=digest,
                    catalog_manifests=(FileRef(path="catalog.toml"),),
                    source_format=UBL_ID,
                )
                runtime = TrustedLocalExecution(tmp_path / "trusted", services.pipeline.limits)
                with pytest.raises(ToolError) as raised:
                    await runtime.run_pipeline(
                        capture,
                        config,
                        transform_ids=(TO_PDF_ID,),
                        outputs=("../escape.pdf",),
                        deadline=time.monotonic() + 30,
                    )
                assert raised.value.fault.code == "invalid_argument"

    anyio.run(scenario)


def _output_ref(name="result.pdf", content=b"%PDF-fake", **overrides):
    fields = {
        "name": name,
        "media_type": "application/pdf",
        "size": len(content),
        "digest": hashlib.sha256(content).hexdigest(),
    }
    fields.update(overrides)
    return PipelineOutputRef.model_validate(fields)


def _capture(directory_fd, ref, limit=None):
    from pyxsd.mcp.execution import capture_pipeline_output

    return capture_pipeline_output(directory_fd, ref, limit=limit)


def test_capture_pipeline_output_accepts_private_regular_file(tmp_path):
    (tmp_path / "result.pdf").write_bytes(b"%PDF-fake")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert _capture(fd, _output_ref()) == b"%PDF-fake"
    finally:
        os.close(fd)


@pytest.mark.parametrize("kind", ["missing", "symlink", "hardlink", "directory", "fifo"])
def test_capture_pipeline_output_rejects_unsafe_kinds(tmp_path, kind):
    target = tmp_path / "result.pdf"
    if kind == "symlink":
        outside = tmp_path / "outside.pdf"
        outside.write_bytes(b"%PDF-fake")
        target.symlink_to(outside)
    elif kind == "hardlink":
        target.write_bytes(b"%PDF-fake")
        os.link(target, tmp_path / "linked.pdf")
    elif kind == "directory":
        target.mkdir()
    elif kind == "fifo":
        os.mkfifo(target)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(ToolError) as raised:
            _capture(fd, _output_ref())
        assert raised.value.fault.code == "source_changed"
    finally:
        os.close(fd)


def test_capture_pipeline_output_rejects_size_and_digest_change(tmp_path):
    (tmp_path / "result.pdf").write_bytes(b"%PDF-fake-longer")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(ToolError) as raised:
            _capture(fd, _output_ref())
        assert raised.value.fault.code == "source_changed"

        wrong_digest = _output_ref(
            content=b"%PDF-fake-longer",
            digest=hashlib.sha256(b"other-bytes----").hexdigest(),
        )
        with pytest.raises(ToolError) as raised:
            _capture(fd, wrong_digest)
        assert raised.value.fault.code == "source_changed"
    finally:
        os.close(fd)


def test_capture_pipeline_output_rejects_stat_and_read_failures(tmp_path, monkeypatch):
    content = b"%PDF-fake"
    (tmp_path / "result.pdf").write_bytes(content)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:

        def failing_fstat(_fd):
            raise OSError("stat failed")

        monkeypatch.setattr(os, "fstat", failing_fstat)
        with pytest.raises(ToolError) as raised:
            _capture(fd, _output_ref())
        assert raised.value.fault.code == "source_changed"
        monkeypatch.undo()

        class Boom:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size=-1):
                raise OSError("read failed")

        monkeypatch.setattr(os, "fdopen", lambda _fd, _mode, closefd=False: Boom())
        with pytest.raises(ToolError) as raised:
            _capture(fd, _output_ref())
        assert raised.value.fault.code == "source_changed"
        monkeypatch.undo()

        real_fstat = os.fstat

        def lying_fstat(descriptor):
            metadata = real_fstat(descriptor)
            return SimpleNamespace(st_mode=metadata.st_mode, st_nlink=1, st_size=len(content))

        (tmp_path / "result.pdf").write_bytes(content + b"x")
        monkeypatch.setattr(os, "fstat", lying_fstat)
        with pytest.raises(ToolError) as raised:
            _capture(fd, _output_ref())
        assert raised.value.fault.code == "source_changed"
    finally:
        os.close(fd)


def test_capture_pipeline_output_rejects_over_limit_and_escape(tmp_path):
    content = b"%PDF-fake"
    (tmp_path / "result.pdf").write_bytes(content)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(ToolError) as raised:
            _capture(fd, _output_ref(), limit=4)
        assert raised.value.fault.code == "quota_exceeded"

        forged = object.__new__(PipelineOutputRef)
        object.__setattr__(forged, "name", "../escape.pdf")
        object.__setattr__(forged, "media_type", "application/pdf")
        object.__setattr__(forged, "size", len(content))
        object.__setattr__(forged, "digest", hashlib.sha256(content).hexdigest())
        with pytest.raises(ToolError) as raised:
            _capture(fd, forged)
        assert raised.value.fault.code == "source_changed"
    finally:
        os.close(fd)


class _HardlinkPool:
    def __init__(self):
        from pyxsd.mcp.config import Limits

        self.limits = Limits()
        self.calls = []

    async def run(self, operation, *, deadline):
        from pyxsd.mcp.worker_protocol import WorkerReply

        self.calls.append(operation)
        root = Path(operation.output_directory)
        data = b"actual-bytes"
        path = root / "result.xml"
        path.write_bytes(data)
        os.link(path, root / "linked.xml")
        ref = {
            "name": "result.xml",
            "media_type": "application/xhtml+xml",
            "size": len(data),
            "digest": hashlib.sha256(data).hexdigest(),
        }
        return WorkerReply(
            request_id=operation.request_id,
            role="clean",
            status="ok",
            result={"action": "run", "result": {"validity": "valid"}, "outputs": [ref]},
        )


def test_service_rejects_hardlinked_clean_output(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (_client, services):
            from pyxsd.mcp.contracts import InlineFile

            workspace = await services.inputs.create()
            await services.inputs.put_files(
                workspace.id,
                [InlineFile(path=path, text=text) for path, text in pdf_files().items()],
            )
            pipeline = services.pipeline
            original = pipeline.pool
            pipeline.pool = _HardlinkPool()
            try:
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
                assert raised.value.fault.code == "source_changed"
            finally:
                pipeline.pool = original

    anyio.run(scenario)


def _legacy_frame(kind_marker="missing"):
    from tests.mcp.test_workers import make_snapshot

    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import SchemaRef
    from pyxsd.mcp.execution import ExecutionRequest, PipelineExecutionRequest
    from pyxsd.mcp.pipeline_contracts import PipelineConfig
    from pyxsd.mcp.transforms import PythonTransformSpec
    from pyxsd.mcp.worker_protocol import encode_frame
    from pyxsd.mcp.workers import capture_to_wire

    snapshot = make_snapshot(Path(tempfile.mkdtemp()))
    legacy = ExecutionRequest(
        request_id="execution",
        capture=capture_to_wire(snapshot),
        schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
        document=FileRef(path="document.xml"),
        transform=PythonTransformSpec(source="def transform(document, context): pass"),
        sources={},
        output_directory="/tmp/scoped-out",
        limits=Limits(enforced=True),
    )
    frame = encode_frame(legacy, max_bytes=None)
    if kind_marker == "missing":
        data = json.loads(frame)
        del data["kind"]
        frame = (json.dumps(data) + "\n").encode()
    pipeline = PipelineExecutionRequest(
        request_id="execution",
        capture=capture_to_wire(snapshot),
        config=PipelineConfig(
            document=FileRef(path="document.xml"),
            document_digest="0" * 64,
            source_format=UBL_ID,
            target_format=PDF_ID,
        ),
        transform_ids=(TO_PDF_ID,),
        outputs=("result.pdf",),
        output_directory="/tmp/scoped-out",
        limits=Limits(enforced=True),
    )
    pipeline_frame = encode_frame(pipeline, max_bytes=None)
    return legacy, frame, pipeline, pipeline_frame


def test_decode_execution_request_kind_compatibility(tmp_path):
    from pyxsd.mcp.execution import ExecutionRequest, PipelineExecutionRequest
    from pyxsd.mcp.execution_main import decode_execution_request

    legacy, missing_frame, pipeline, pipeline_frame = _legacy_frame()
    decoded = decode_execution_request(missing_frame, max_bytes=None)
    assert isinstance(decoded, ExecutionRequest)
    assert decoded.kind == "trusted-transform"

    explicit = decode_execution_request(
        json.dumps({**json.loads(missing_frame), "kind": "trusted-transform"}).encode() + b"\n",
        max_bytes=None,
    )
    assert isinstance(explicit, ExecutionRequest)

    decoded_pipeline = decode_execution_request(pipeline_frame, max_bytes=None)
    assert isinstance(decoded_pipeline, PipelineExecutionRequest)
    assert decoded_pipeline.kind == "processing-pipeline"
    assert legacy.kind == "trusted-transform"
    assert pipeline.kind == "processing-pipeline"

    bogus = json.dumps({**json.loads(pipeline_frame), "kind": "bogus"}).encode() + b"\n"
    with pytest.raises(ToolError) as raised:
        decode_execution_request(bogus, max_bytes=None)
    assert raised.value.fault.code == "ipc_protocol"

    # Only a missing kind defaults; empty or non-string kinds fail closed.
    for rejected_kind in ("", 7):
        rejected = json.dumps({**json.loads(missing_frame), "kind": rejected_kind}).encode() + b"\n"
        with pytest.raises(ToolError) as raised:
            decode_execution_request(rejected, max_bytes=None)
        assert raised.value.fault.code == "ipc_protocol"


def test_spawn_environment_passes_fallback_but_not_broad_dyld(tmp_path, monkeypatch):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.execution import TrustedLocalExecution

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("DYLD_FALLBACK_LIBRARY_PATH", "/opt/homebrew/lib")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/operator/override")
    captured: dict[str, object] = {}

    class _Stdin:
        async def send(self, _frame):
            return None

        async def aclose(self):
            return None

    class _Stdout:
        async def receive(self, _size):
            raise anyio.EndOfStream

    class _Process:
        stdin = _Stdin()
        stdout = _Stdout()
        pid = 999999
        returncode = 0

        async def wait(self):
            return None

        async def aclose(self):
            return None

    async def fake_open_process(*_args, **kwargs):
        captured.update(kwargs)
        return _Process()

    monkeypatch.setattr("pyxsd.mcp.execution.anyio.open_process", fake_open_process)
    monkeypatch.setattr(os, "killpg", lambda *_args: None)
    runtime = TrustedLocalExecution(tmp_path / "trusted", Limits())

    async def scenario():
        return await runtime._spawn(b"frame\n", deadline=None, cwd=str(tmp_path))

    output, returncode = anyio.run(scenario)
    assert (output, returncode) == (b"", 0)
    environment = captured["env"]
    assert environment["DYLD_FALLBACK_LIBRARY_PATH"] == "/opt/homebrew/lib"
    assert "DYLD_LIBRARY_PATH" not in environment


def test_spawn_environment_forwards_executor_keys_and_defaults_dyld(tmp_path, monkeypatch):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.execution import TrustedLocalExecution

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("DYLD_FALLBACK_LIBRARY_PATH", raising=False)
    monkeypatch.setenv("PATH", "/prepared/bin")
    monkeypatch.setenv("PYXSD_RUNNER_PYTHON", "/prepared/python")
    monkeypatch.setenv("PYXSD_WEASYPRINT_CLI", "/prepared/weasyprint")
    monkeypatch.setenv("PYXSD_WEASYPRINT_SANDBOX_PROFILE", "/prepared/profile.sb")
    monkeypatch.setenv("PYXSD_UNRELATED_SECRET", "do-not-forward")
    captured: dict[str, object] = {}

    class _Stdin:
        async def send(self, _frame):
            return None

        async def aclose(self):
            return None

    class _Stdout:
        async def receive(self, _size):
            raise anyio.EndOfStream

    class _Process:
        stdin = _Stdin()
        stdout = _Stdout()
        pid = 999999
        returncode = 0

        async def wait(self):
            return None

        async def aclose(self):
            return None

    async def fake_open_process(*_args, **kwargs):
        captured.update(kwargs)
        return _Process()

    monkeypatch.setattr("pyxsd.mcp.execution.anyio.open_process", fake_open_process)
    monkeypatch.setattr(os, "killpg", lambda *_args: None)
    runtime = TrustedLocalExecution(tmp_path / "trusted", Limits())

    async def scenario():
        return await runtime._spawn(b"frame\n", deadline=None, cwd=str(tmp_path))

    anyio.run(scenario)
    environment = captured["env"]
    assert environment["PATH"] == "/prepared/bin"
    assert environment["PYXSD_RUNNER_PYTHON"] == "/prepared/python"
    assert environment["PYXSD_WEASYPRINT_CLI"] == "/prepared/weasyprint"
    assert environment["PYXSD_WEASYPRINT_SANDBOX_PROFILE"] == "/prepared/profile.sb"
    assert "PYXSD_UNRELATED_SECRET" not in environment
    # uvx launch drops the operator dyld path before the server starts; the
    # spawn defaults the standard Homebrew prefixes instead.
    assert environment["DYLD_FALLBACK_LIBRARY_PATH"] == "/opt/homebrew/lib:/usr/local/lib"


def test_pipeline_execution_request_shape_validation(tmp_path):
    from pydantic import ValidationError
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.execution import PipelineExecutionRequest
    from pyxsd.mcp.pipeline_contracts import PipelineConfig
    from pyxsd.mcp.worker_protocol import CaptureMessage

    capture = CaptureMessage(root="/tmp/capture", files=())
    base = {
        "request_id": "execution",
        "capture": capture,
        "config": PipelineConfig(
            document=FileRef(path="invoice.xml"),
            document_digest="0" * 64,
            source_format=UBL_ID,
            target_format=PDF_ID,
        ),
        "outputs": ("result.pdf",),
        "output_directory": "/tmp/scoped-out",
        "limits": Limits(),
    }
    with pytest.raises(ValidationError):
        PipelineExecutionRequest(**base, route_id="route-" + "0" * 64, transform_ids=(TO_PDF_ID,))
    with pytest.raises(ValidationError):
        PipelineExecutionRequest(**base)
    with pytest.raises(ValidationError):
        PipelineExecutionRequest(
            **{**base, "config": base["config"].model_copy(update={"target_format": None})},
            route_id="route-" + "0" * 64,
        )
    with pytest.raises(ValidationError):
        PipelineExecutionRequest(
            **base,
            transform_ids=(TO_PDF_ID,),
            output_path="/tmp/escape.pdf",  # type: ignore[call-arg]
        )
    with pytest.raises(ValidationError):
        PipelineExecutionRequest(**base, transform_ids=(TO_PDF_ID, TO_PDF_ID), route_id=None)
    with pytest.raises(ValidationError):
        PipelineExecutionRequest(
            **{**base, "outputs": ("result.pdf", "result.pdf")}, transform_ids=(TO_PDF_ID,)
        )


def test_run_pipeline_reply_validation(tmp_path):
    from tests.mcp.test_workers import make_snapshot

    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import ToolFault
    from pyxsd.mcp.execution import TrustedLocalExecution
    from pyxsd.mcp.pipeline_contracts import PipelineConfig
    from pyxsd.mcp.worker_protocol import WorkerReply, encode_frame

    snapshot_root = tmp_path / "snapshot"
    snapshot_root.mkdir(exist_ok=True)
    snapshot = make_snapshot(snapshot_root)
    config = PipelineConfig(
        document=FileRef(path="document.xml"),
        document_digest="0" * 64,
        source_format=UBL_ID,
        target_format=PDF_ID,
    )
    content = b"%PDF-fake"
    good_ref = {
        "name": "result.pdf",
        "media_type": "application/pdf",
        "size": len(content),
        "digest": hashlib.sha256(content).hexdigest(),
    }

    def reply_frame(result=None, *, fault=None):
        reply = WorkerReply(
            request_id="execution",
            role="execution",
            status="error" if fault is not None else "ok",
            result=result,
            fault=fault,
        )
        return encode_frame(reply, max_bytes=None)

    async def scenario():
        runtime = TrustedLocalExecution(tmp_path / "trusted", Limits())

        async def run_with(frame, *, returncode=0, write=False):
            async def fake_spawn(sent, *, deadline, cwd):
                if write:
                    Path(cwd, "result.pdf").write_bytes(content)
                return frame, returncode

            runtime._spawn = fake_spawn
            return await runtime.run_pipeline(
                snapshot,
                config,
                transform_ids=(TO_PDF_ID,),
                outputs=("result.pdf",),
                deadline=None,
            )

        with pytest.raises(ToolError) as raised:
            await run_with(
                reply_frame(fault=ToolFault(code="route-blocked", message="blocked here"))
            )
        assert raised.value.fault.code == "route-blocked"
        assert raised.value.fault.message == "blocked here"

        with pytest.raises(ToolError) as raised:
            await run_with(b"")
        assert raised.value.fault.code == "ipc_protocol"

        with pytest.raises(ToolError) as raised:
            await run_with(reply_frame({"result": {}, "outputs": []}), returncode=1)
        assert raised.value.fault.code == "ipc_protocol"

        with pytest.raises(ToolError) as raised:
            await run_with(reply_frame("not-a-dict"))
        assert raised.value.fault.code == "ipc_protocol"

        with pytest.raises(ToolError) as raised:
            await run_with(reply_frame({"result": "not-a-dict", "outputs": []}))
        assert raised.value.fault.code == "ipc_protocol"

        with pytest.raises(ToolError) as raised:
            await run_with(reply_frame({"result": {}, "outputs": [{"bogus": 1}]}))
        assert raised.value.fault.code == "ipc_protocol"

        with pytest.raises(ToolError) as raised:
            await run_with(reply_frame({"result": {"validity": "valid"}, "outputs": []}))
        assert raised.value.fault.code == "ipc_protocol"

        gated = await run_with(reply_frame({"result": {"validity": "invalid"}, "outputs": []}))
        assert gated.outputs == ()
        assert gated.result["validity"] == "invalid"

        captured = await run_with(
            reply_frame({"result": {"validity": "valid"}, "outputs": [good_ref]}),
            write=True,
        )
        assert captured.outputs[0].content == content
        assert captured.outputs[0].ref.name == "result.pdf"

    anyio.run(scenario)


def test_read_outputs_rejects_missing_scoped_root(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (_client, services):
            with pytest.raises(ToolError) as raised:
                services.pipeline._read_outputs(tmp_path / "missing", [_output_ref()])
            assert raised.value.fault.code == "source_changed"

    anyio.run(scenario)


def test_trusted_backend_without_executor_keeps_blocked_verdict(tmp_path):
    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (
            client,
            services,
        ):
            services.pipeline.trusted_execution = None
            workspace = await create_workspace(client)
            await upload_files(client, workspace, pdf_files())
            result = await client.call_tool(
                "pyxsd_pipeline_run",
                pipeline_args(
                    workspace, source_format=UBL_ID, transform_ids=[TO_PDF_ID], outputs=["r.pdf"]
                ),
            )
            assert result.is_error is True
            assert structured(result)["data"]["fault"]["code"] == "route-blocked"

    anyio.run(scenario)


def test_execution_main_dispatches_by_kind(tmp_path, monkeypatch):
    import pyxsd.mcp.execution_main as main_module
    from pyxsd.mcp.execution_main import main

    _legacy, missing_frame, _pipeline, pipeline_frame = _legacy_frame()
    calls = []
    monkeypatch.setattr(
        main_module,
        "execute",
        lambda request: calls.append(("legacy", request)) or {"via": "legacy"},
    )
    monkeypatch.setattr(
        main_module,
        "execute_pipeline_request",
        lambda request: calls.append(("pipeline", request)) or {"via": "pipeline"},
    )

    def run_main(frame):
        stdin = SimpleNamespace(buffer=BytesIO(frame))
        stdout_buffer = BytesIO()
        stdout = SimpleNamespace(buffer=stdout_buffer)
        monkeypatch.setattr("sys.stdin", stdin)
        monkeypatch.setattr("sys.stdout", stdout)
        assert main([]) == 0
        return json.loads(stdout_buffer.getvalue())

    reply = run_main(missing_frame)
    assert reply["result"] == {"via": "legacy"}
    reply = run_main(pipeline_frame)
    assert reply["result"] == {"via": "pipeline"}
    bogus = json.dumps({**json.loads(pipeline_frame), "kind": "bogus"}).encode() + b"\n"
    reply = run_main(bogus)
    assert reply["status"] == "error"
    assert reply["fault"]["code"] == "ipc_protocol"
    assert [name for name, _request in calls] == ["legacy", "pipeline"]
