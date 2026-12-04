"""Preview outputs retain exact bytes and validate outside execution."""

import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_workers import XSD

from pyxsd.mcp.config import Limits
from pyxsd.mcp.contracts import FileRef, InlineFile, SchemaRef
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.inputs import SessionInputs
from pyxsd.mcp.output_store import OutputStore
from pyxsd.mcp.previews import PreviewService
from pyxsd.mcp.storage import Storage
from pyxsd.mcp.workers import WorkerPool


@asynccontextmanager
async def harness(tmp_path, *, backend="trusted-local", limits=None):
    limits = limits or Limits(enforced=True, workers=1)
    with Storage(tmp_path / "state", persist=False) as storage:
        outputs = OutputStore(storage, limits)
        inputs = SessionInputs(storage.scratch, limits)
        pool = WorkerPool(limits)
        previews = PreviewService(inputs, pool, outputs, backend=backend)
        workspace = await inputs.create()
        await inputs.put_files(
            workspace.id,
            [
                InlineFile(path="schema.xsd", text=XSD.decode()),
                InlineFile(path="document.xml", text="<root><item>bad</item></root>"),
            ],
        )
        try:
            yield previews, workspace.id
        finally:
            await pool.aclose()
            outputs.close()


async def preview(service, workspace, source):
    from pyxsd.mcp.previews import PreviewTransformRequest
    from pyxsd.mcp.transforms import normalize_transform

    request = PreviewTransformRequest(
        workspace_id=workspace,
        document=FileRef(path="document.xml"),
        source_schema=SchemaRef(source=FileRef(path="schema.xsd")),
        transform=normalize_transform(
            {"kind": "python", "source": source} if isinstance(source, str) else source,
            service.limits,
        ),
    )
    return await service.preview(workspace, request)


def test_xslt_artifact_publication_rolls_back_new_entries(tmp_path, monkeypatch, caplog):
    from pyxsd.mcp.previews import PreviewTransformRequest
    from pyxsd.mcp.transforms import normalize_transform

    style = (
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0">'
        '<xsl:template name="start">'
        '<xsl:result-document href="first.txt" method="text">first</xsl:result-document>'
        '<xsl:result-document href="second.txt" method="text">second</xsl:result-document>'
        "<out/>"
        "</xsl:template></xsl:stylesheet>"
    )

    async def scenario(target):
        async with harness(tmp_path / target, backend="disabled") as (service, workspace):
            preexisting = await service.outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="result"
            )
            await service.inputs.put_files(workspace, [InlineFile(path="main.xsl", text=style)])
            original = service.outputs.put_bytes

            async def failing(content, *, name, **options):
                if name == target:
                    raise ToolError("state_io", "injected publication failure")
                return await original(content, name=name, **options)

            monkeypatch.setattr(service.outputs, "put_bytes", failing)
            request = PreviewTransformRequest(
                workspace_id=workspace,
                document=FileRef(path="document.xml"),
                transform=normalize_transform(
                    {
                        "kind": "xslt",
                        "stylesheet": {"path": "main.xsl"},
                        "initial_template": "start",
                        "output_uri": "https://results.invalid/base.xml",
                    },
                    service.limits,
                ),
            )
            with (
                caplog.at_level(logging.INFO, logger="pyxsd.mcp.audit"),
                pytest.raises(ToolError, match="state_io"),
            ):
                await service.preview(workspace, request)
            entries, cursor = await service.outputs.list()
            assert cursor is None
            assert [entry.id for entry in entries] == [preexisting.id]
            events = [json.loads(record.message) for record in caplog.records]
            event = next(event for event in events if event["operation"] == "preview_xslt")
            assert event["status"] == "error"
            assert "candidate_digest" not in event

    for target in ("candidate.xml", "secondary-2.txt"):
        anyio.run(scenario, target)


@pytest.mark.parametrize(
    "target",
    [
        "candidate.diff",
        "structural.json",
        "report.json",
        "candidate.xml",
        "secondary-1.txt",
        "secondary-2.txt",
        "result.json",
    ],
)
def test_xslt_publication_cancellation_rolls_back_each_artifact(
    tmp_path, monkeypatch, caplog, target
):
    style = (
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0">'
        '<xsl:template name="start">'
        '<xsl:result-document href="first.txt" method="text">first</xsl:result-document>'
        '<xsl:result-document href="second.txt" method="text">second</xsl:result-document>'
        "<out/>"
        "</xsl:template></xsl:stylesheet>"
    )
    from pyxsd.mcp.previews import PreviewTransformRequest
    from pyxsd.mcp.transforms import normalize_transform

    async def scenario():
        limits = Limits(
            enforced=True,
            workers=1,
            output_bytes=8192,
            result_bytes=1024 if target == "result.json" else 24 * 2**10,
        )
        async with harness(tmp_path / target, backend="disabled", limits=limits) as (
            service,
            workspace,
        ):
            preexisting = await service.outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="result"
            )
            await service.inputs.put_files(workspace, [InlineFile(path="main.xsl", text=style)])
            original = service.outputs.put_bytes
            with anyio.CancelScope() as scope:

                async def cancelling(content, *, name, **options):
                    reference = await original(content, name=name, **options)
                    if name == target:
                        scope.cancel()
                    return reference

                monkeypatch.setattr(service.outputs, "put_bytes", cancelling)
                request = PreviewTransformRequest(
                    workspace_id=workspace,
                    document=FileRef(path="document.xml"),
                    transform=normalize_transform(
                        {
                            "kind": "xslt",
                            "stylesheet": {"path": "main.xsl"},
                            "initial_template": "start",
                            "output_uri": "https://results.invalid/base.xml",
                        },
                        service.limits,
                    ),
                )
                with caplog.at_level(logging.INFO, logger="pyxsd.mcp.audit"):
                    await service.preview(workspace, request)
            assert scope.cancelled_caught is True
            entries, cursor = await service.outputs.list()
            assert cursor is None
            assert [entry.id for entry in entries] == [preexisting.id]
            events = [json.loads(record.message) for record in caplog.records]
            assert not any(event.get("status") == "ok" for event in events)

    anyio.run(scenario)


def test_xslt_cancellation_rollback_tolerates_delete_failure(tmp_path, monkeypatch):
    from pyxsd.mcp.previews import PreviewTransformRequest
    from pyxsd.mcp.transforms import normalize_transform

    style = (
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0">'
        '<xsl:template name="start"><out/></xsl:template></xsl:stylesheet>'
    )

    async def scenario():
        async with harness(tmp_path, backend="disabled") as (service, workspace):
            preexisting = await service.outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="result"
            )
            await service.inputs.put_files(workspace, [InlineFile(path="main.xsl", text=style)])
            original_put = service.outputs.put_bytes
            original_delete = service.outputs.delete
            deleted = 0

            async def cancelling_put(content, *, name, **options):
                reference = await original_put(content, name=name, **options)
                if name == "report.json":
                    scope.cancel()
                return reference

            async def failing_delete(artifact_id):
                nonlocal deleted
                deleted += 1
                if deleted == 1:
                    raise ToolError("state_io", "Unable to roll back local output")
                await original_delete(artifact_id)

            with anyio.CancelScope() as scope:
                monkeypatch.setattr(service.outputs, "put_bytes", cancelling_put)
                monkeypatch.setattr(service.outputs, "delete", failing_delete)
                request = PreviewTransformRequest(
                    workspace_id=workspace,
                    document=FileRef(path="document.xml"),
                    transform=normalize_transform(
                        {
                            "kind": "xslt",
                            "stylesheet": {"path": "main.xsl"},
                            "initial_template": "start",
                        },
                        service.limits,
                    ),
                )
                await service.preview(workspace, request)

            assert scope.cancelled_caught is True
            entries, _cursor = await service.outputs.list()
            assert preexisting.id in {entry.id for entry in entries}
            assert deleted >= 2
            assert len(entries) < 3

    anyio.run(scenario)


@pytest.mark.parametrize("failure", ["response_limit", "quota_exceeded", "state_io"])
def test_xslt_final_rendering_failures_roll_back_and_do_not_audit_success(
    tmp_path, monkeypatch, caplog, failure
):
    from pyxsd.mcp.previews import PreviewTransformRequest
    from pyxsd.mcp.transforms import normalize_transform

    style = (
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0">'
        '<xsl:template name="start">'
        '<xsl:result-document href="first.txt" method="text">first</xsl:result-document>'
        '<xsl:result-document href="second.txt" method="text">second</xsl:result-document>'
        "<out/>"
        "</xsl:template></xsl:stylesheet>"
    )

    async def scenario():
        limits = Limits(
            enforced=True,
            workers=1,
            output_bytes=512 if failure == "quota_exceeded" else 8192,
            result_bytes=400 if failure in {"quota_exceeded", "response_limit"} else 1024,
        )
        async with harness(tmp_path / failure, backend="disabled", limits=limits) as (
            service,
            workspace,
        ):
            preexisting = await service.outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="result"
            )
            await service.inputs.put_files(workspace, [InlineFile(path="main.xsl", text=style)])
            if failure == "state_io":
                original = service.outputs.put_bytes

                async def failing_result(content, *, name, **options):
                    if name == "result.json":
                        raise ToolError("state_io", "Unable to retain local output")
                    return await original(content, name=name, **options)

                monkeypatch.setattr(service.outputs, "put_bytes", failing_result)
            request = PreviewTransformRequest(
                workspace_id=workspace,
                document=FileRef(path="document.xml"),
                transform=normalize_transform(
                    {
                        "kind": "xslt",
                        "stylesheet": {"path": "main.xsl"},
                        "initial_template": "start",
                        "output_uri": "https://results.invalid/base.xml",
                    },
                    service.limits,
                ),
            )
            with (
                caplog.at_level(logging.INFO, logger="pyxsd.mcp.audit"),
                pytest.raises(ToolError, match=failure),
            ):
                await service.preview(workspace, request)
            entries, _cursor = await service.outputs.list()
            assert [entry.id for entry in entries] == [preexisting.id]
            events = [json.loads(record.message) for record in caplog.records]
            assert not any(event.get("status") == "ok" for event in events)

    anyio.run(scenario)


def test_xslt_successful_spill_and_direct_response_are_rendered_once(tmp_path):
    from pyxsd.mcp.previews import PreviewTransformRequest
    from pyxsd.mcp.responses import render_result
    from pyxsd.mcp.transforms import normalize_transform

    style = (
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0">'
        '<xsl:template name="start">'
        '<xsl:result-document href="first.txt" method="text">first</xsl:result-document>'
        '<xsl:result-document href="second.txt" method="text">second</xsl:result-document>'
        '<xsl:result-document href="third.txt" method="text">third</xsl:result-document>'
        '<xsl:result-document href="fourth.txt" method="text">fourth</xsl:result-document>'
        "<out/>"
        "</xsl:template></xsl:stylesheet>"
    )

    async def request_for(service, workspace, limits):
        await service.inputs.put_files(workspace, [InlineFile(path="main.xsl", text=style)])
        return PreviewTransformRequest(
            workspace_id=workspace,
            document=FileRef(path="document.xml"),
            transform=normalize_transform(
                {
                    "kind": "xslt",
                    "stylesheet": {"path": "main.xsl"},
                    "initial_template": "start",
                    "output_uri": "https://results.invalid/base.xml",
                },
                limits,
            ),
        )

    async def scenario():
        direct_limits = Limits(enforced=True, workers=1, output_bytes=8192, result_bytes=24 * 2**10)
        async with harness(tmp_path / "direct", backend="disabled", limits=direct_limits) as (
            service,
            workspace,
        ):
            request = await request_for(service, workspace, direct_limits)
            envelope = await service.preview(workspace, request)
            assert "summary" not in envelope.data
            entries, _cursor = await service.outputs.list()
            assert not any(entry.kind == "result" for entry in entries)

        spill_limits = Limits(enforced=True, workers=1, output_bytes=8192, result_bytes=2048)
        async with harness(tmp_path / "spill", backend="disabled", limits=spill_limits) as (
            service,
            workspace,
        ):
            request = await request_for(service, workspace, spill_limits)
            envelope = await service.preview(workspace, request)
            assert "summary" in envelope.data
            entries, _cursor = await service.outputs.list()
            assert [entry.kind for entry in entries].count("result") == 1
            await render_result(envelope, service.outputs)
            after, _cursor = await service.outputs.list()
            assert [entry.kind for entry in after].count("result") == 1
            assert {entry.id for entry in entries} == {entry.id for entry in after}

    anyio.run(scenario)


def test_xslt_target_binding_does_not_capture_a_second_xdm_view(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache
    from pyxsd.mcp.worker_main import _execute
    from pyxsd.mcp.worker_protocol import XsltPreviewOperation
    from pyxsd.mcp.workers import capture_to_wire
    from pyxsd.schema import Schema

    original = Schema._bind_result_tree

    def refuse_capture(self, element, *, capture=True):
        assert capture is False
        document = original(self, element, capture=capture)
        assert document._xdm_capture is None
        return document

    monkeypatch.setattr(Schema, "_bind_result_tree", refuse_capture)

    async def scenario():
        async with harness(tmp_path, backend="disabled") as (service, workspace):
            schema = SchemaRef(source=FileRef(path="schema.xsd"))
            style = FileRef(path="render.xsl")
            await service.inputs.put_files(
                workspace,
                [
                    InlineFile(
                        path=style.path,
                        text='<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform"'
                        ' version="3.0"><xsl:template name="start"><root><item>7</item></root>'
                        "</xsl:template></xsl:stylesheet>",
                    )
                ],
            )
            async with service.inputs.operation_capture(workspace, (style, schema)) as capture:
                operation = XsltPreviewOperation.model_validate(
                    {
                        "request_id": "test",
                        "capture": capture_to_wire(capture),
                        "target_schema": schema,
                        "transform": {
                            "kind": "xslt",
                            "stylesheet": style,
                            "initial_template": "start",
                        },
                    }
                )
                cache = SchemaCache(service.limits)
                try:
                    result = _execute(operation, cache, "test")
                finally:
                    cache.close()
                assert result["valid"] is True
                assert result["report"]["target"]["counts"]["error"] == 0

    anyio.run(scenario)


def test_repair_retains_exact_candidate_report_and_serialization_diff(tmp_path):
    source = """from io import StringIO
def transform(document, context):
    return document.schema.parse(StringIO('<root><item>7</item></root>'))
"""

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            record = await preview(service, workspace, source)
            assert record.valid is True and record.well_formed is True
            assert record.generation == 1
            assert (
                record.input_digest == hashlib.sha256(b"<root><item>bad</item></root>").hexdigest()
            )
            assert record.code_digest == hashlib.sha256(source.encode()).hexdigest()
            content = await service.outputs.read(record.candidate.id, offset=0, length=8192)
            assert b">7<" in content
            assert hashlib.sha256(content).hexdigest() == record.candidate.digest
            assert record.candidate.kind == "preview-candidate"
            diff = await service.outputs.read(record.diff.id, offset=0, length=8192)
            assert b"bad" in diff and b"7" in diff
            structural = json.loads(
                await service.outputs.read(record.structural_diff.id, offset=0, length=8192)
            )
            assert structural["available"] is True
            assert structural["identity"] == "positional-expanded-name"
            changed = next(
                change
                for change in structural["changes"]
                if change["path"][-1] == {"name": "item", "index": 1}
            )
            assert changed["kind"] == "changed"
            assert "comments" in " ".join(record.warnings)

    anyio.run(scenario)


def test_hostile_transform_cannot_monkeypatch_clean_validator(tmp_path):
    source = """from pyxsd.document import Document
def transform(document, context):
    Document.to_string = lambda self: '<root><item>not-an-int</item></root>'
    Document.require_valid = lambda self: None
    return document
"""

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            record = await preview(service, workspace, source)
            assert record.valid is False and record.well_formed is True
            report = await service.outputs.read(record.report.id, offset=0, length=8192)
            assert b'"error":0' not in report
            candidate = await service.outputs.read(record.candidate.id, offset=0, length=8192)
            assert b"not-an-int" in candidate

    anyio.run(scenario)


def test_preview_never_falls_back_to_local_execution(tmp_path):
    from pyxsd.mcp.previews import PreviewTransformRequest

    async def scenario():
        async with harness(tmp_path, backend="disabled") as (service, workspace):
            with pytest.raises(ToolError, match="execution_unavailable"):
                await service.preview(
                    workspace,
                    PreviewTransformRequest(
                        workspace_id=workspace,
                        document=FileRef(path="document.xml"),
                        source_schema=SchemaRef(source=FileRef(path="schema.xsd")),
                        transform={
                            "kind": "python",
                            "source": "def transform(document, context): pass",
                        },
                    ),
                )

    anyio.run(scenario)


def test_worker_modified_input_paths_are_never_reused_for_clean_validation(tmp_path):
    marker = tmp_path / "keep.txt"
    marker.write_bytes(b"keep")
    source = f"""from pathlib import Path
def transform(document, context):
    path = document.schema.resource_policy.capture.root / 'schema.xsd'
    path.unlink()
    path.symlink_to({str(marker)!r})
    return document
"""

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            record = await preview(service, workspace, source)
            assert record.valid is False
            assert marker.read_bytes() == b"keep"

    anyio.run(scenario)


def test_checkpoint_verdict_ignores_executed_validator_and_retains_bytes(tmp_path):
    first = """from pyxsd.document import Document
def transform(document, context):
    Document.to_string = lambda self: '<root><item>bad-checkpoint</item></root>'
    Document.revalidate = lambda self: self
    return document
"""
    final = """from pyxsd.document import Document
def transform(document, context):
    Document.to_string = lambda self: '<root><item>42</item></root>'
    return document
"""

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            record = await preview(
                service,
                workspace,
                {
                    "kind": "pipeline",
                    "steps": [{"name": "first", "checkpoint": True}, {"name": "final"}],
                    "definitions": {"first": first, "final": final},
                },
            )
            assert record.valid is True
            assert len(record.checkpoints) == 1
            checkpoint = record.checkpoints[0]
            assert checkpoint.valid is False
            assert checkpoint.well_formed is True
            content = await service.outputs.read(checkpoint.candidate.id, offset=0, length=8192)
            assert content == b"<root><item>bad-checkpoint</item></root>"

    anyio.run(scenario)


def test_malformed_candidate_stays_inspectable(tmp_path):
    source = """from pyxsd.document import Document
def transform(document, context):
    Document.to_string = lambda self: '<root>'
    return document
"""

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            record = await preview(service, workspace, source)
            assert not record.valid and not record.well_formed
            content = await service.outputs.read(record.candidate.id, offset=0, length=8192)
            assert content == b"<root>"
            report = await service.outputs.read(record.report.id, offset=0, length=8192)
            assert json.loads(report)["fault"]["code"] == "invalid_xml"
            structural = json.loads(
                await service.outputs.read(record.structural_diff.id, offset=0, length=8192)
            )
            assert structural["available"] is False

    anyio.run(scenario)


def test_cross_schema_preview_uses_target_schema(tmp_path):
    from pyxsd.mcp.previews import PreviewTransformRequest

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            await service.inputs.put_files(
                workspace,
                [InlineFile(path="target.xsd", text=XSD.replace(b"xs:int", b"xs:string").decode())],
            )
            request = PreviewTransformRequest(
                workspace_id=workspace,
                document=FileRef(path="document.xml"),
                source_schema=SchemaRef(source=FileRef(path="schema.xsd")),
                target_schema=SchemaRef(source=FileRef(path="target.xsd")),
                transform={"kind": "python", "source": "def transform(document, context): pass"},
            )
            record = await service.preview(workspace, request)
            assert record.valid
            assert record.generation == 2

    anyio.run(scenario)


def test_transform_failure_is_typed_and_inputs_are_released(tmp_path):
    from pyxsd.mcp.previews import PreviewTransformRequest

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            request = PreviewTransformRequest(
                workspace_id=workspace,
                document=FileRef(path="document.xml"),
                source_schema=SchemaRef(source=FileRef(path="schema.xsd")),
                transform={
                    "kind": "python",
                    "source": "def transform(document, context): raise ValueError()",
                },
            )
            with pytest.raises(ToolError, match="transform_failed"):
                await service.preview(workspace, request)
            assert list((service.staging).iterdir()) == []

    anyio.run(scenario)


def test_worker_faults_surface_before_a_preview_record(tmp_path, monkeypatch):
    from pyxsd.mcp.contracts import ToolFault
    from pyxsd.mcp.worker_protocol import WorkerReply

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            async with service.inputs.capture(workspace) as capture:
                operation = await _operation(service, capture)
                (capture.root / "document.xml").write_bytes(b"changed")
                with pytest.raises(ToolError, match="source_changed"):
                    await service._execute(operation, capture, deadline=time.monotonic() + 10)

            async def failed(op, *, deadline):
                return WorkerReply(
                    request_id=op.request_id,
                    role="clean",
                    status="error",
                    fault=ToolFault(code="worker_died", message="No verdict"),
                )

            monkeypatch.setattr(service.pool, "run", failed)
            with pytest.raises(ToolError, match="worker_died"):
                await preview(service, workspace, "def transform(document, context): pass")

    anyio.run(scenario)


async def _operation(service, capture):
    from pyxsd.mcp.previews import PreviewOperation
    from pyxsd.mcp.transforms import normalize_transform
    from pyxsd.mcp.workers import capture_to_wire

    return PreviewOperation(
        request_id="direct",
        capture=capture_to_wire(capture),
        document=FileRef(path="document.xml"),
        source_schema=SchemaRef(source=FileRef(path="schema.xsd")),
        target_schema=SchemaRef(source=FileRef(path="schema.xsd")),
        transform=normalize_transform(
            {"kind": "python", "source": "def transform(document, context): pass"},
            service.limits,
        ),
        sources={},
    )


def test_structural_diff_worker_failure_is_typed(tmp_path, monkeypatch):
    from pyxsd.mcp.contracts import ToolFault
    from pyxsd.mcp.worker_protocol import StructuralDiffOperation, WorkerReply

    async def scenario():
        async with harness(tmp_path) as (service, workspace):
            original = service.pool.run

            async def fail_compare(operation, *, deadline):
                if isinstance(operation, StructuralDiffOperation):
                    return WorkerReply(
                        request_id=operation.request_id,
                        role="clean",
                        status="error",
                        fault=ToolFault(code="worker_died", message="No diff"),
                    )
                return await original(operation, deadline=deadline)

            monkeypatch.setattr(service.pool, "run", fail_compare)
            with pytest.raises(ToolError, match="worker_died"):
                await preview(service, workspace, "def transform(document, context): pass")

    anyio.run(scenario)
