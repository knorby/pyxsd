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
from tests.catalog.test_distribution import catalog_points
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
manifest_id = "mcp/test_pipeline_execution/1"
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
provider = "catalog:pyxsd/provider/xslt@1"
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

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, record, *, resources, context):
        FAKE_CALLS.append(str(record.id))
        return _FakePdfAdapter()


_FIXTURE_OBSERVED: dict[str, dict[str, str]] = {}
FIXTURE_NAMESPACE = "catalog:fixture"
FIXTURE_SOURCE = f"{FIXTURE_NAMESPACE}/format/source@1"
FIXTURE_PDF = f"{FIXTURE_NAMESPACE}/format/pdf@1"
FIXTURE_TRANSFORM = f"{FIXTURE_NAMESPACE}/transform/convert@1"
FIXTURE_CONFIGURED = f"{FIXTURE_NAMESPACE}/provider/configured@1"
FIXTURE_OTHER = f"{FIXTURE_NAMESPACE}/provider/other@1"


class _FixtureAdapter:
    adapter_id = "fixture.env"
    config_digest = None

    def transform(self, input, context):
        from pyxsd.pipeline.values import FormatRef
        from pyxsd.xdm import as_xdm

        return input.document.replace_xdm(
            as_xdm(b"%PDF-fixture"),
            action_id=context.action_id,
            format=FormatRef("application/pdf", representation="binary"),
        )


class _FixtureConfiguredProvider:
    capability = "convert"

    def probe(self, context):
        _FIXTURE_OBSERVED.setdefault(str(context.provider_id), {})["probe"] = dict(
            context.environment
        )
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({self.capability}),
            "Fixture Configured",
            "1",
            {},
            None,
        )

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, record, *, resources, context):
        del record, resources
        _FIXTURE_OBSERVED.setdefault("transform", {})["environment"] = dict(context.environment)
        return _FixtureAdapter()


class _FixtureOtherProvider(_FixtureConfiguredProvider):
    pass


def _fixture_installed_catalog(tmp_path, monkeypatch):
    package_name = f"fixture_catalog_pkg_{abs(hash(str(tmp_path))) % 10**8}"
    package = tmp_path / package_name
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "fixture.toml").write_text(
        """catalog_version = 1
manifest_id = "mcp/test_pipeline_execution/2"
namespace = "fixture"
manifest_revision = "1"

[formats.source]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["source"]

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[providers.configured]
revision = "1"
kind = "python"
distribution = "fixture-catalog"
entry_point = "configured"
capabilities = ["convert"]

[providers.other]
revision = "1"
kind = "python"
distribution = "fixture-catalog"
entry_point = "other"
capabilities = ["convert"]

[transforms.convert]
revision = "1"
input = "format/source@1"
output = "format/pdf@1"
provider = "provider/configured@1"
capability = "convert"
""",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    catalog_point = entry_point(
        "official",
        package_name,
        dist=("fixture-catalog", "1.0"),
        group="pyxsd.catalog",
    )
    configured = Point(
        entry_point("configured", f"{__name__}:_FixtureConfiguredProvider"),
        _FixtureConfiguredProvider,
    )
    other = Point(
        entry_point("other", f"{__name__}:_FixtureOtherProvider"),
        _FixtureOtherProvider,
    )

    def entry_points(*, group):
        if group == "pyxsd.catalog":
            return (catalog_point,)
        if group == "pyxsd.providers":
            return (configured, other)
        return ()

    monkeypatch.setattr("pyxsd.providers.registry.importlib.metadata.entry_points", entry_points)
    monkeypatch.setattr("pyxsd.catalog.sources.importlib.metadata.entry_points", entry_points)
    return package_name, configured, other


class _InProcessCleanPool:
    """Run clean pipeline operations in-process over the fixture catalog."""

    def __init__(self, limits):
        self.limits = limits
        self.operations = []
        self.clean_environment_slices = []

    async def run(self, operation, *, deadline):
        from pyxsd.mcp.pipeline_worker import _build_scene, execute_pipeline
        from pyxsd.mcp.worker_protocol import WorkerReply

        del deadline
        self.operations.append(operation)
        clean_scene = _build_scene(operation, self.limits)
        self.clean_environment_slices.append(dict(clean_scene.pipeline._providers._environment))
        try:
            result = execute_pipeline(operation, self.limits)
        except ToolError as exc:
            return WorkerReply(
                request_id=operation.request_id,
                role="clean",
                status="error",
                fault=exc.fault,
            )
        return WorkerReply(
            request_id=operation.request_id,
            role="clean",
            status="ok",
            result=result,
        )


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
        provider_environment=(),
    ):
        self.calls.append(
            {
                "route_id": route_id,
                "transform_ids": tuple(transform_ids),
                "outputs": tuple(outputs),
                "catalog_grant": catalog_grant,
                "provider_environment": tuple(provider_environment),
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
                provider_environment=tuple(provider_environment),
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
    core = catalog_points("pyxsd")

    def installed_entry_points(*, group):
        return (point,) if group == "pyxsd.providers" else core if group == "pyxsd.catalog" else ()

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
    core = catalog_points("pyxsd")
    monkeypatch.setattr(
        "pyxsd.providers.registry.importlib.metadata.entry_points",
        lambda *, group: core if group == "pyxsd.catalog" else (),
    )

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


def test_spawn_environment_preserves_curated_keys_without_provider_configuration(
    tmp_path, monkeypatch
):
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
    assert "PYXSD_RUNNER_PYTHON" not in environment
    assert "PYXSD_WEASYPRINT_CLI" not in environment
    assert "PYXSD_WEASYPRINT_SANDBOX_PROFILE" not in environment
    assert "PYXSD_UNRELATED_SECRET" not in environment
    # uvx launch drops the operator dyld path before the server starts; the
    # spawn defaults the standard Homebrew prefixes instead.
    assert environment["DYLD_FALLBACK_LIBRARY_PATH"] == "/opt/homebrew/lib:/usr/local/lib"


def test_trusted_provider_receives_only_its_operator_configured_environment(
    tmp_path, monkeypatch, capsys
):
    from pydantic import ValidationError
    from pyxsd.mcp.config import Limits, Settings
    from pyxsd.mcp.execution import ProviderEnvironmentSlice, TrustedLocalExecution
    from pyxsd.mcp.pipeline_contracts import PipelineConfig
    from pyxsd.mcp.pipeline_worker import _build_scene
    from pyxsd.mcp.worker_protocol import PipelineOperation
    from pyxsd.mcp.workers import capture_to_wire

    monkeypatch.setenv("FIXTURE_CONFIGURED_SETTING", "configured-secret-value")
    monkeypatch.setenv("FIXTURE_SECOND_SETTING", "second-secret-value")
    monkeypatch.setenv("FIXTURE_OTHER_SETTING", "other-secret-value")
    monkeypatch.setenv("FIXTURE_RECORD_SETTING", "workspace-secret-value")
    _FIXTURE_OBSERVED.clear()
    _fixture_installed_catalog(tmp_path, monkeypatch)

    # Startup accepts repeatable grants for one provider and rejects malformed ones.
    from pyxsd.mcp import __main__ as entrypoint

    parsed = entrypoint._parse_provider_env(
        [
            f"{FIXTURE_CONFIGURED}=FIXTURE_CONFIGURED_SETTING",
            f"{FIXTURE_CONFIGURED}=FIXTURE_SECOND_SETTING",
        ]
    )
    assert parsed == {FIXTURE_CONFIGURED: ("FIXTURE_CONFIGURED_SETTING", "FIXTURE_SECOND_SETTING")}
    seen_settings = []
    monkeypatch.setattr("pyxsd.mcp.server.run", seen_settings.append)
    assert (
        entrypoint.main(
            [
                "--state-dir",
                str(tmp_path / "state"),
                "--provider-env",
                f"{FIXTURE_CONFIGURED}=FIXTURE_CONFIGURED_SETTING",
                "--provider-env",
                f"{FIXTURE_CONFIGURED}=FIXTURE_SECOND_SETTING",
            ]
        )
        == 0
    )
    assert seen_settings[-1].provider_env == {
        FIXTURE_CONFIGURED: ("FIXTURE_CONFIGURED_SETTING", "FIXTURE_SECOND_SETTING")
    }
    for bad_settings in (
        {"catalog:fixture/format/source@1": ("FIXTURE_CONFIGURED_SETTING",)},
        {FIXTURE_CONFIGURED: ("bad-name",)},
        {FIXTURE_CONFIGURED: ("FIXTURE_CONFIGURED_SETTING", "FIXTURE_CONFIGURED_SETTING")},
    ):
        with pytest.raises(ValidationError):
            Settings(state_dir=tmp_path / "state", provider_env=bad_settings)
    for malformed in (
        "missing-equals",
        "catalog:fixture/format/source@1=FIXTURE_CONFIGURED_SETTING",
        f"{FIXTURE_CONFIGURED}=bad-name",
        f"{FIXTURE_CONFIGURED}=",
        "=FIXTURE_CONFIGURED_SETTING",
    ):
        with pytest.raises(SystemExit):
            entrypoint.main(["--provider-env", malformed])
    assert "provider-env" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        entrypoint.main(
            [
                "--provider-env",
                f"{FIXTURE_CONFIGURED}=FIXTURE_CONFIGURED_SETTING",
                "--provider-env",
                f"{FIXTURE_CONFIGURED}=FIXTURE_CONFIGURED_SETTING",
            ]
        )
    assert "more than once" in capsys.readouterr().err

    # Worker-side slice construction: only the installed configured provider
    # receives its own keys, and the clean worker receives no slices.
    from pyxsd.mcp.captures import CaptureFile, InputCapture

    capture_root = tmp_path / "capture"
    capture_root.mkdir()
    document = b"<source/>"
    (capture_root / "invoice.xml").write_bytes(document)
    capture = InputCapture(
        "workspace",
        1,
        capture_root,
        (CaptureFile("invoice.xml", sha(document.decode()), len(document)),),
    )
    operation = PipelineOperation(
        request_id="fixture",
        capture=capture_to_wire(capture),
        config=PipelineConfig(
            document=FileRef(path="invoice.xml"),
            document_digest=sha(document.decode()),
            source_format=FIXTURE_SOURCE,
            target_format=FIXTURE_PDF,
        ),
        action="run",
        transform_ids=(FIXTURE_TRANSFORM,),
        outputs=("result.pdf",),
        output_directory=str(tmp_path / "out"),
    )
    (tmp_path / "out").mkdir()
    trusted_scene = _build_scene(
        operation,
        Limits(),
        trusted=True,
        provider_environment=(
            ProviderEnvironmentSlice(
                provider_id=FIXTURE_CONFIGURED,
                distribution="fixture-catalog",
                entry_point="configured",
                environment={
                    "FIXTURE_CONFIGURED_SETTING": "configured-secret-value",
                    "FIXTURE_SECOND_SETTING": "second-secret-value",
                },
            ),
            ProviderEnvironmentSlice(
                provider_id=FIXTURE_OTHER,
                distribution="fixture-catalog",
                entry_point="other",
                environment={"FIXTURE_OTHER_SETTING": "other-secret-value"},
            ),
        ),
    )
    slices = trusted_scene.pipeline._providers._environment
    assert slices[FIXTURE_CONFIGURED]["FIXTURE_CONFIGURED_SETTING"] == "configured-secret-value"
    assert slices[FIXTURE_CONFIGURED]["FIXTURE_SECOND_SETTING"] == "second-secret-value"
    assert "FIXTURE_OTHER_SETTING" not in slices[FIXTURE_CONFIGURED]
    assert slices[FIXTURE_OTHER]["FIXTURE_OTHER_SETTING"] == "other-secret-value"
    assert "FIXTURE_CONFIGURED_SETTING" not in slices[FIXTURE_OTHER]
    assert "FIXTURE_SECOND_SETTING" not in slices[FIXTURE_OTHER]
    assert slices[FIXTURE_CONFIGURED]["PATH"] and slices[FIXTURE_OTHER]["PATH"]
    clean_scene = _build_scene(operation, Limits())
    assert dict(clean_scene.pipeline._providers._environment) == {}

    # A workspace manifest record cannot rebind an operator grant, and the
    # coordinator never builds a slice from a workspace record.
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.sources import FileCatalogSource
    from pyxsd.mcp.pipeline_service import PipelineService

    workspace_manifest = tmp_path / "workspace.toml"
    workspace_manifest.write_text(
        """catalog_version = 1
manifest_id = "mcp/test_pipeline_execution/3"
namespace = "workspace"
manifest_revision = "1"

[providers.granted]
revision = "1"
kind = "python"
distribution = "fixture-catalog"
entry_point = "configured"
capabilities = ["convert"]
""",
        encoding="utf-8",
    )
    workspace_catalog = Catalog.load([FileCatalogSource(workspace_manifest)])
    coordinator = object.__new__(PipelineService)
    coordinator.provider_env = {"catalog:workspace/provider/granted@1": ("FIXTURE_RECORD_SETTING",)}
    assert coordinator._provider_environment_slices(workspace_catalog) == ()
    workspace_capture_root = tmp_path / "workspace-capture"
    workspace_capture_root.mkdir()
    (workspace_capture_root / "workspace.toml").write_bytes(workspace_manifest.read_bytes())
    (workspace_capture_root / "invoice.xml").write_bytes(document)
    workspace_capture = InputCapture(
        "workspace",
        1,
        workspace_capture_root,
        (
            CaptureFile(
                "workspace.toml",
                sha(workspace_manifest.read_text(encoding="utf-8")),
                len(workspace_manifest.read_bytes()),
            ),
            CaptureFile("invoice.xml", sha(document.decode()), len(document)),
        ),
    )
    workspace_operation = PipelineOperation(
        request_id="workspace-fixture",
        capture=capture_to_wire(workspace_capture),
        config=PipelineConfig(
            document=FileRef(path="invoice.xml"),
            document_digest=sha(document.decode()),
            catalog_manifests=(FileRef(path="workspace.toml"),),
            source_format=FIXTURE_SOURCE,
            target_format=FIXTURE_PDF,
        ),
        action="run",
        transform_ids=(FIXTURE_TRANSFORM,),
        outputs=("result.pdf",),
        output_directory=str(tmp_path / "out"),
    )
    rebinding = _build_scene(
        workspace_operation,
        Limits(),
        trusted=True,
        provider_environment=(
            ProviderEnvironmentSlice(
                provider_id="catalog:workspace/provider/granted@1",
                distribution="fixture-catalog",
                entry_point="configured",
                environment={"FIXTURE_RECORD_SETTING": "workspace-secret-value"},
            ),
        ),
    )
    workspace_slices = rebinding.pipeline._providers._environment
    assert "FIXTURE_RECORD_SETTING" not in workspace_slices["catalog:workspace/provider/granted@1"]
    mismatched_installed = _build_scene(
        operation,
        Limits(),
        trusted=True,
        provider_environment=(
            ProviderEnvironmentSlice(
                provider_id=FIXTURE_CONFIGURED,
                distribution="wrong-distribution",
                entry_point="configured",
                environment={"FIXTURE_CONFIGURED_SETTING": "configured-secret-value"},
            ),
        ),
    )
    assert (
        "FIXTURE_CONFIGURED_SETTING"
        not in (mismatched_installed.pipeline._providers._environment[FIXTURE_CONFIGURED])
    )
    mismatched_entry = _build_scene(
        operation,
        Limits(),
        trusted=True,
        provider_environment=(
            ProviderEnvironmentSlice(
                provider_id=FIXTURE_CONFIGURED,
                distribution="fixture-catalog",
                entry_point="wrong-entry-point",
                environment={"FIXTURE_CONFIGURED_SETTING": "configured-secret-value"},
            ),
        ),
    )
    assert (
        "FIXTURE_CONFIGURED_SETTING"
        not in (mismatched_entry.pipeline._providers._environment[FIXTURE_CONFIGURED])
    )
    with monkeypatch.context() as no_path:
        no_path.delenv("PATH", raising=False)
        no_path_scene = _build_scene(
            operation,
            Limits(),
            trusted=True,
            provider_environment=(),
        )
    assert "PATH" not in no_path_scene.pipeline._providers._environment[FIXTURE_CONFIGURED]
    coordinator.provider_env = {
        FIXTURE_CONFIGURED: ("FIXTURE_CONFIGURED_SETTING", "FIXTURE_SECOND_SETTING"),
        FIXTURE_OTHER: ("FIXTURE_MISSING_SETTING",),
        "catalog:missing/provider/unknown@1": ("FIXTURE_CONFIGURED_SETTING",),
    }
    resolved_slices = coordinator._provider_environment_slices(trusted_scene.catalog)
    assert [item.provider_id for item in resolved_slices] == [FIXTURE_CONFIGURED]
    assert resolved_slices[0].environment == {
        "FIXTURE_CONFIGURED_SETTING": "configured-secret-value",
        "FIXTURE_SECOND_SETTING": "second-secret-value",
    }

    # Full MCP run: the configured installed provider sees its keys, the other
    # provider and clean worker receive none, and secrets never reach tool output.
    async def scenario():
        async with connected(
            tmp_path / "server",
            execution_backend="trusted-local",
            provider_env={
                FIXTURE_CONFIGURED: ("FIXTURE_CONFIGURED_SETTING", "FIXTURE_SECOND_SETTING"),
                FIXTURE_OTHER: ("FIXTURE_OTHER_SETTING",),
            },
        ) as (client, services):
            services.pipeline.pool = _InProcessCleanPool(services.pipeline.limits)
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await upload_files(
                client,
                workspace,
                {"invoice.xml": document.decode("utf-8")},
            )
            result = await client.call_tool(
                "pyxsd_pipeline_run",
                {
                    "workspace_id": workspace,
                    "document": {"path": "invoice.xml"},
                    "source_format": FIXTURE_SOURCE,
                    "target_format": FIXTURE_PDF,
                    "transform_ids": [FIXTURE_TRANSFORM],
                    "outputs": ["result.pdf"],
                },
            )
            assert result.is_error is False, result.structured_content
            observed = _FIXTURE_OBSERVED["transform"]["environment"]
            assert observed["FIXTURE_CONFIGURED_SETTING"] == "configured-secret-value"
            assert observed["FIXTURE_SECOND_SETTING"] == "second-secret-value"
            assert "FIXTURE_OTHER_SETTING" not in observed
            all_grants = trusted.calls[-1]["provider_environment"]
            granted = {item.provider_id: item.environment for item in all_grants}
            assert granted[FIXTURE_CONFIGURED] == {
                "FIXTURE_CONFIGURED_SETTING": "configured-secret-value",
                "FIXTURE_SECOND_SETTING": "second-secret-value",
            }
            assert granted[FIXTURE_OTHER] == {"FIXTURE_OTHER_SETTING": "other-secret-value"}
            assert all(
                environment == {} for environment in services.pipeline.pool.clean_environment_slices
            )
            output = json.dumps(structured(result))
            for value in (
                "configured-secret-value",
                "second-secret-value",
                "other-secret-value",
                "workspace-secret-value",
            ):
                assert value not in output

    anyio.run(scenario)

    # The legacy trusted-transform spawn still uses only the curated process
    # environment, so provider settings never cross into it.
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
    anyio.run(lambda: runtime._spawn(b"frame\n", deadline=None, cwd=str(tmp_path)))
    environment = captured["env"]
    assert "FIXTURE_CONFIGURED_SETTING" not in environment
    assert "FIXTURE_SECOND_SETTING" not in environment
    assert "FIXTURE_OTHER_SETTING" not in environment
    assert "PATH" in environment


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
    from pyxsd.mcp.execution import ProviderEnvironmentSlice

    grant = ProviderEnvironmentSlice(
        provider_id=PDF_PROVIDER,
        distribution="demo-pdf",
        entry_point="demo-pdf",
    )
    with pytest.raises(ValidationError):
        PipelineExecutionRequest(
            **base, transform_ids=(TO_PDF_ID,), provider_environment=(grant, grant)
        )
    with pytest.raises(ValidationError):
        ProviderEnvironmentSlice(
            provider_id=PDF_PROVIDER,
            distribution="demo-pdf",
            entry_point="demo-pdf",
            environment={"bad-name": "value"},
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
