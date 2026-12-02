"""Captured clean-worker Schematron validation and the dedicated MCP tool.

Every completed validation is a native verdict plus exact native report bytes;
an operational failure is a typed fault with no validation artifact.  These
tests use a real clean subprocess for the service path and a real stdio MCP
session for the registered tool.
"""

import base64
import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio

from pyxsd.mcp.audit import AuditLogger
from pyxsd.mcp.captures import CaptureFile, InputCapture, InputResourcePolicy
from pyxsd.mcp.config import Limits
from pyxsd.mcp.contracts import FileRef, InlineFile
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.redaction import redact_xslt_json
from pyxsd.mcp.schematron import (
    SchematronDocumentsResult,
    SchematronValidationResult,
    run_schematron_validation,
    run_schematron_validation_documents,
)

NS = "http://purl.oclc.org/dsdl/schematron"

RULES = f"""<schema xmlns="{NS}">
  <pattern id="p">
    <rule context="/root">
      <assert id="has-item" test="count(item) > 0">root needs one item</assert>
    </rule>
  </pattern>
</schema>"""
VALID_DOCUMENT = "<root><item/></root>"
INVALID_DOCUMENT = "<root/>"

PHASE_SCHEMA = f"""<schema xmlns="{NS}" defaultPhase="one">
  <phase id="one"><active pattern="p1"/></phase>
  <phase id="two"><active pattern="p2"/></phase>
  <pattern id="p1"><rule context="/root"><assert id="a1" test="@ok = 'yes'">one</assert></rule></pattern>
  <pattern id="p2"><rule context="/root"><assert id="a2" test="@ok = 'no'">two</assert></rule></pattern>
</schema>"""
PHASE_DOCUMENT = '<root ok="yes"/>'

ANY_SCHEMA = f"""<schema xmlns="{NS}" defaultPhase="fallback">
  <phase id="fallback" when="false()"><active pattern="p1"/></phase>
  <phase id="dynamic" when="/*/@mode = 'on'" from="/root/a"><active pattern="p2"/></phase>
  <pattern id="p1"><rule context="/root"><assert id="a1" test="false()"/></rule></pattern>
  <pattern id="p2"><rule context="b"><report id="a2" test="true()"/></rule></pattern>
</schema>"""
ANY_DOCUMENT = '<root mode="on"><a><b/></a></root>'

PARAMETER_SCHEMA = f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <param name="wanted" value="'default'"/>
  <param name="count" value="1"/>
  <param name="enabled" value="false()"/>
  <param name="labels" value="()"/>
  <pattern id="p">
    <rule context="/root">
      <assert id="a" test="$wanted = @value and $count = 3 and $enabled = true() and count($labels) = 2"/>
    </rule>
  </pattern>
</schema>"""
PARAMETER_DOCUMENT = '<root value="chosen"/>'

INCLUDED_LIBRARY = f"""<pattern xmlns="{NS}" id="included-pattern">
  <rule context="/root"><assert id="included" test="count(item) > 0">needs item</assert></rule>
</pattern>"""
INCLUDE_SCHEMA = f"""<schema xmlns="{NS}"><include href="library.sch"/></schema>"""

SUBORDINATE_SCHEMA = f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <pattern id="p" documents="'sub.xml'">
    <rule context="//item"><assert id="subordinate" test="@ok = 'yes'">item not ok</assert></rule>
  </pattern>
</schema>"""
SUBORDINATE_DOCUMENT = "<items><item ok='yes'/></items>"

NETWORK_SCHEMA = f"""<schema xmlns="{NS}">
  <include href="https://example.test/library.sch"/>
</schema>"""

XSLT = "http://www.w3.org/1999/XSL/Transform"
IMPORT_SCHEMA = f"""<schema xmlns="{NS}" xmlns:xsl="{XSLT}" queryBinding="xslt2">
  <xsl:import href="library.xsl"/>
  <pattern id="p">
    <rule context="/root"><assert id="keyed" test="key('k', 'a')">key was not imported</assert></rule>
  </pattern>
</schema>"""
IMPORT_LIBRARY = f"""<xsl:stylesheet xmlns:xsl="{XSLT}" version="2.0">
  <xsl:key name="k" match="item" use="@id"/>
</xsl:stylesheet>"""
IMPORT_DOCUMENT = '<root><item id="a"/></root>'

EVALUATION_SCHEMA = f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <pattern id="p">
    <rule context="/root">
      <report id="ok" test="if (@bad) then error() else true()"/>
    </rule>
  </pattern>
</schema>"""
EVALUATION_GOOD = "<root/>"
EVALUATION_BAD = '<root bad="1"/>'

SENSITIVE_TEXT = "file:///Users/alice/secret.xml password=hunter2"
SENSITIVE_SCHEMA = f"""<schema xmlns="{NS}">
  <pattern id="p">
    <rule context="/root">
      <assert id="sensitive" test="false()">{SENSITIVE_TEXT}</assert>
    </rule>
  </pattern>
</schema>"""

MALFORMED_SCHEMA = "<schema"


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _capture(directory, files):
    manifest = []
    for path, content in files.items():
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        manifest.append(CaptureFile(path, _sha(content), len(content)))
    return InputCapture("native", 1, directory, tuple(manifest))


def native_report(tmp_path, files, schema, document, *, phase=None, parameters=None, limits=None):
    """Run the native facade over the same logical source names as a worker."""
    from pyxsd.schematron import (
        SchematronCompileLimits,
        SchematronValidationLimits,
    )
    from pyxsd.schematron import (
        compile as compile_schematron,
    )

    directory = tmp_path / "native"
    directory.mkdir(parents=True, exist_ok=True)
    capture = _capture(directory, {name: text.encode() for name, text in files.items()})
    active = limits or Limits()
    policy = InputResourcePolicy(capture, active)
    compiled = compile_schematron(
        f"/workspace/{schema}",
        resource_policy=policy,
        limits=SchematronCompileLimits(max_resources=active.schema_closure_files),
    )
    return compiled.validate(
        f"/workspace/{document}",
        phase=phase,
        parameters={} if parameters is None else parameters,
        resource_policy=policy,
        limits=SchematronValidationLimits(max_outcomes=active.collected_issues),
    )


@asynccontextmanager
async def harness(tmp_path, limits=None, audit=None):
    from pyxsd.mcp.inputs import SessionInputs
    from pyxsd.mcp.output_store import OutputStore
    from pyxsd.mcp.services.exploration import ExplorationService
    from pyxsd.mcp.storage import Storage
    from pyxsd.mcp.workers import WorkerPool

    active = limits or Limits(enforced=True, workers=1)
    storage = Storage(tmp_path / "state", persist=False)
    outputs = OutputStore(storage, active)
    inputs = SessionInputs(storage.scratch, active)
    pool = WorkerPool(active)
    workspace = await inputs.create()
    service = ExplorationService(
        inputs,
        pool,
        outputs=outputs,
        audit=AuditLogger() if audit is None else audit,
    )
    try:
        yield service, inputs, pool, workspace.id, outputs
    finally:
        await pool.aclose()
        outputs.close()
        storage.close()


async def upload(inputs, workspace_id, files):
    await inputs.put_files(
        workspace_id, [InlineFile(path=path, text=text) for path, text in files.items()]
    )


def request(workspace_id, schema="rules.sch", document="document.xml", **changes):
    from pyxsd.mcp.contracts import SchematronValidateRequest

    return SchematronValidateRequest(
        workspace_id=workspace_id,
        schema=FileRef(path=schema),
        document=FileRef(path=document),
        **changes,
    )


async def validate(
    service, workspace_id, *, schema="rules.sch", document="document.xml", **changes
):
    return await run_schematron_validation(
        service, request(workspace_id, schema, document, **changes)
    )


def batch_request(workspace_id, documents, *, schema="rules.sch", **changes):
    from pyxsd.mcp.contracts import SchematronValidateDocumentsRequest

    return SchematronValidateDocumentsRequest(
        workspace_id=workspace_id,
        schema=FileRef(path=schema),
        documents=tuple(FileRef(path=document) for document in documents),
        **changes,
    )


async def validate_batch(service, workspace_id, documents, *, schema="rules.sch", **changes):
    return await run_schematron_validation_documents(
        service, batch_request(workspace_id, documents, schema=schema, **changes)
    )


def batch_result_of(envelope):
    return SchematronDocumentsResult.model_validate_json(json.dumps(envelope.data))


async def artifact_bytes(outputs, reference):
    _, content = await outputs.read_with_ref(reference.id, offset=0, length=None)
    return content


def result_of(envelope):
    return SchematronValidationResult.model_validate_json(json.dumps(envelope.data))


def test_worker_protocol_operation_is_strict_and_clean_only():
    from pyxsd.mcp import worker_protocol

    frame = (
        b'{"kind":"schematron-validate","role":"clean","request_id":"schematron",'
        b'"capture":{"root":"/private","files":[]},'
        b'"schema":{"path":"rules.sch"},"document":{"path":"document.xml"}}\n'
    )
    operation = worker_protocol.decode_operation(frame, max_bytes=len(frame), role="clean")
    assert isinstance(operation, worker_protocol.SchematronValidateOperation)
    assert operation.resources == ()
    assert operation.phase is None
    assert operation.parameters == {}
    assert operation.projection == "native-json"
    with pytest.raises(ToolError, match="ipc_protocol"):
        worker_protocol.decode_operation(
            frame.replace(b'"clean"', b'"execution"'), max_bytes=None, role="execution"
        )
    with pytest.raises(ToolError, match="ipc_protocol"):
        worker_protocol.decode_operation(
            frame.replace(b'"document":', b'"stylesheet_parameters":{},"document":'),
            max_bytes=None,
            role="clean",
        )
    with pytest.raises(ValueError):
        worker_protocol.SchematronValidateOperation(
            request_id="x",
            capture={"root": "/private", "files": []},
            schema={"path": "rules.sch"},
            document={"path": "document.xml"},
            projection="bogus",
        )


def test_completed_validation_retains_exact_svrl_and_inline_native_json(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "rules.sch": RULES,
                    "document.xml": VALID_DOCUMENT,
                    "invalid.xml": INVALID_DOCUMENT,
                },
            )
            expected = native_report(
                tmp_path,
                {"rules.sch": RULES, "document.xml": VALID_DOCUMENT},
                "rules.sch",
                "document.xml",
            )
            envelope = await validate(service, workspace)
            result = result_of(envelope)
            assert result.outcome.valid is True
            assert result.outcome.counts.outcomes == 0
            assert result.report.projection == "native-json"
            assert result.report.native_json is None
            assert result.report.data == redact_xslt_json(json.loads(expected.to_json()))
            assert len(envelope.artifacts) == 1
            svrl = envelope.artifacts[0]
            assert svrl.kind == "schematron-svrl"
            assert svrl.media_type == "application/xml"
            content = await artifact_bytes(outputs, result.report.svrl)
            assert content == expected.to_svrl().encode()
            assert svrl.digest == _sha(content)
            provenance = json.dumps(envelope.provenance)
            assert envelope.provenance["schema"]["digest"] == _sha(RULES.encode())
            assert envelope.provenance["document"]["digest"] == _sha(VALID_DOCUMENT.encode())
            assert envelope.provenance["resources"] == []
            assert "parameters" not in provenance
            assert "/Users" not in provenance

            invalid = await validate(service, workspace, document="invalid.xml")
            invalid_result = result_of(invalid)
            assert invalid_result.outcome.valid is False
            assert invalid_result.outcome.counts.failed_assertions == 1
            finding = invalid_result.outcome.findings[0]
            assert finding.kind == "failed_assert"
            assert finding.message == "root needs one item"
            assert finding.context == "/root[1]"
            assert finding.document_uri == "[redacted]"
            assert finding.test == "count(item) > 0"
            assert invalid_result.outcome.findings_truncated is False
            invalid_expected = native_report(
                tmp_path,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
                "rules.sch",
                "invalid.xml",
            )
            invalid_content = await artifact_bytes(outputs, invalid_result.report.svrl)
            assert invalid_content == invalid_expected.to_svrl().encode()

    anyio.run(scenario)


def test_batch_results_keep_order_exact_artifacts_and_provenance(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "rules.sch": RULES,
                    "first.xml": VALID_DOCUMENT,
                    "second.xml": INVALID_DOCUMENT,
                },
            )
            envelope = await validate_batch(service, workspace, ("first.xml", "second.xml"))
            result = batch_result_of(envelope)
            assert [item.document.path for item in result.items] == ["first.xml", "second.xml"]
            assert result.items[0].outcome.valid is True
            assert result.items[0].fault is None
            assert result.items[1].outcome.valid is False
            assert result.items[1].fault is None
            assert envelope.artifacts == []
            for position, item in enumerate(result.items, start=1):
                assert item.report is not None
                artifact = item.report.svrl
                expected = native_report(
                    tmp_path,
                    {
                        "rules.sch": RULES,
                        item.document.path: (
                            VALID_DOCUMENT
                            if item.document.path == "first.xml"
                            else INVALID_DOCUMENT
                        ),
                    },
                    "rules.sch",
                    item.document.path,
                )
                content = await artifact_bytes(outputs, artifact)
                assert content == expected.to_svrl().encode()
                assert artifact.digest == _sha(content)
                assert artifact.media_type == "application/xml"
                assert Path(artifact.path).name == f"report-{position}.svrl"
            provenance = envelope.provenance
            assert [entry["path"] for entry in provenance["documents"]] == [
                "first.xml",
                "second.xml",
            ]
            assert [entry["digest"] for entry in provenance["documents"]] == [
                _sha(VALID_DOCUMENT.encode()),
                _sha(INVALID_DOCUMENT.encode()),
            ]
            assert provenance["schema"]["digest"] == _sha(RULES.encode())
            assert "parameters" not in provenance
            rendered = json.dumps(provenance)
            assert str(tmp_path) not in rendered
            assert "/Users" not in rendered

            retained, _next = await outputs.list()
            assert [Path(reference.path).name for reference in retained] == [
                "report-1.svrl",
                "report-2.svrl",
            ]

    anyio.run(scenario)


def test_batch_single_document_matches_single_validation(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(inputs, workspace, {"rules.sch": RULES, "bad.xml": INVALID_DOCUMENT})
            single = await validate(service, workspace, document="bad.xml")
            batch = await validate_batch(service, workspace, ("bad.xml",))
            single_result = result_of(single)
            batch_result = batch_result_of(batch)
            assert len(batch_result.items) == 1
            item = batch_result.items[0]
            assert item.document.path == "bad.xml"
            assert item.outcome == single_result.outcome
            assert item.report is not None and single_result.report is not None
            assert item.report.data == single_result.report.data
            assert item.report.projection == single_result.report.projection
            single_svrl = await artifact_bytes(outputs, single_result.report.svrl)
            batch_svrl = await artifact_bytes(outputs, item.report.svrl)
            assert batch_svrl == single_svrl
            assert item.report.svrl.digest == single_result.report.svrl.digest
            assert item.report.svrl.media_type == single_result.report.svrl.media_type
            assert Path(item.report.svrl.path).name == "report-1.svrl"

    anyio.run(scenario)


def test_batch_item_fault_does_not_abort_completed_items(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "valid.xml": VALID_DOCUMENT, "bad.xml": INVALID_DOCUMENT},
            )
            envelope = await validate_batch(
                service, workspace, ("valid.xml", "missing.xml", "bad.xml")
            )
            result = batch_result_of(envelope)
            assert [item.document.path for item in result.items] == [
                "valid.xml",
                "missing.xml",
                "bad.xml",
            ]
            assert result.items[0].outcome is not None
            assert result.items[0].outcome.valid is True
            assert result.items[0].report is not None
            assert result.items[1].outcome is None and result.items[1].report is None
            assert result.items[1].fault is not None
            assert result.items[1].fault.code == "not_found"
            assert result.items[1].fault.details == {
                "role": "document",
                "path": "missing.xml",
                "missing": ["missing.xml"],
            }
            assert result.items[2].outcome is not None
            assert result.items[2].outcome.valid is False
            assert result.items[2].fault is None
            assert envelope.artifacts == []
            assert result.items[0].report.svrl.kind == "schematron-svrl"
            assert result.items[2].report.svrl.kind == "schematron-svrl"
            retained, _next = await outputs.list()
            assert [reference.kind for reference in retained] == [
                "schematron-svrl",
                "schematron-svrl",
            ]

    anyio.run(scenario)


def test_batch_compile_failure_faults_every_item_without_artifacts(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "bad.sch": MALFORMED_SCHEMA,
                    "valid.xml": VALID_DOCUMENT,
                    "bad.xml": INVALID_DOCUMENT,
                },
            )
            envelope = await validate_batch(
                service, workspace, ("valid.xml", "bad.xml"), schema="bad.sch"
            )
            result = batch_result_of(envelope)
            assert [item.document.path for item in result.items] == ["valid.xml", "bad.xml"]
            for item in result.items:
                assert item.outcome is None and item.report is None
                assert item.fault is not None
                assert item.fault.code == "schematron_compile_error"
                assert item.fault.details["stage"] == "compile"
            assert envelope.artifacts == []
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_batch_resource_denial_faults_every_item_without_artifacts(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "network.sch": NETWORK_SCHEMA,
                    "valid.xml": VALID_DOCUMENT,
                    "bad.xml": INVALID_DOCUMENT,
                },
            )
            envelope = await validate_batch(
                service, workspace, ("valid.xml", "bad.xml"), schema="network.sch"
            )
            result = batch_result_of(envelope)
            assert [item.fault.code for item in result.items if item.fault] == [
                "resource_denied",
                "resource_denied",
            ]
            rendered = json.dumps(envelope.data)
            assert "example.test" not in rendered
            assert envelope.artifacts == []
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_batch_evaluation_fault_is_item_local(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "eval.sch": EVALUATION_SCHEMA,
                    "good.xml": EVALUATION_GOOD,
                    "bad.xml": EVALUATION_BAD,
                },
            )
            envelope = await validate_batch(
                service, workspace, ("good.xml", "bad.xml"), schema="eval.sch"
            )
            result = batch_result_of(envelope)
            assert result.items[0].outcome is not None
            assert result.items[0].outcome.valid is True
            assert result.items[0].report is not None
            assert result.items[1].outcome is None and result.items[1].report is None
            assert result.items[1].fault is not None
            assert result.items[1].fault.code == "schematron_evaluation_error"
            assert envelope.artifacts == []
            assert result.items[0].report.svrl.kind == "schematron-svrl"
            rendered = json.dumps(envelope.data)
            assert str(tmp_path) not in rendered
            assert "/Users" not in rendered
            retained, _next = await outputs.list()
            assert [reference.kind for reference in retained] == ["schematron-svrl"]

    anyio.run(scenario)


def test_batch_limit_fault_is_item_local(tmp_path):
    async def scenario():
        limits = Limits(enforced=True, workers=1, output_bytes=512)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "valid.xml": VALID_DOCUMENT, "bad.xml": INVALID_DOCUMENT},
            )
            envelope = await validate_batch(
                service,
                workspace,
                ("valid.xml", "bad.xml"),
                projection="svrl",
            )
            result = batch_result_of(envelope)
            assert result.items[0].outcome is not None
            assert result.items[0].outcome.valid is True
            assert result.items[0].report is not None
            assert result.items[1].outcome is None and result.items[1].report is None
            assert result.items[1].fault is not None
            assert result.items[1].fault.code == "limit_exceeded"
            assert envelope.artifacts == []
            assert result.items[0].report.svrl.kind == "schematron-svrl"
            retained, _next = await outputs.list()
            assert [reference.kind for reference in retained] == ["schematron-svrl"]

    anyio.run(scenario)


def test_batch_small_budget_spills_each_native_json_and_stays_bounded(tmp_path):
    from pyxsd.mcp import responses

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=8192)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "valid.xml": VALID_DOCUMENT, "bad.xml": INVALID_DOCUMENT},
            )
            envelope = await validate_batch(service, workspace, ("bad.xml", "valid.xml"))
            result = batch_result_of(envelope)
            for item in result.items:
                assert item.report is not None
                assert item.report.projection == "native-json"
                assert item.report.native_json is not None
                assert item.report.data is None
                assert item.report.data_truncated is True
                assert item.report.native_json.kind == "schematron-json"
            retained, _next = await outputs.list()
            assert [reference.kind for reference in retained] == [
                "schematron-svrl",
                "schematron-json",
                "schematron-svrl",
                "schematron-json",
            ]
            assert envelope.artifacts == []
            rendered = await responses.render_result(envelope, outputs)
            encoded = json.dumps(rendered, ensure_ascii=False, separators=(",", ":")).encode()
            assert len(encoded) <= outputs.limits.result_bytes

    anyio.run(scenario)


def test_batch_response_limit_rolls_back_reports_and_audits_error(tmp_path):
    events = []
    documents = ("a.xml", "b.xml", "c.xml", "d.xml")

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=2000)
        audit = AuditLogger(metrics=events.append)
        async with harness(tmp_path, limits=limits, audit=audit) as (
            service,
            inputs,
            _pool,
            workspace,
            outputs,
        ):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, **dict.fromkeys(documents, VALID_DOCUMENT)},
            )
            with pytest.raises(ToolError) as raised:
                await validate_batch(service, workspace, documents, projection="svrl")
            assert raised.value.fault.code == "response_limit"
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["error"]
    assert events[0]["operation"] == "schematron_validate_documents"


def test_batch_render_quota_rolls_back_reports_and_audits_error(tmp_path):
    events = []
    documents = ("a.xml", "b.xml", "c.xml", "d.xml")

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=2000, output_bytes=2500)
        audit = AuditLogger(metrics=events.append)
        async with harness(tmp_path, limits=limits, audit=audit) as (
            service,
            inputs,
            _pool,
            workspace,
            outputs,
        ):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, **dict.fromkeys(documents, VALID_DOCUMENT)},
            )
            with pytest.raises(ToolError) as raised:
                await validate_batch(service, workspace, documents, projection="svrl")
            assert raised.value.fault.code == "quota_exceeded"
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["error"]
    assert events[0]["operation"] == "schematron_validate_documents"


def test_batch_result_store_failure_rolls_back_and_keeps_preexisting(tmp_path, monkeypatch):
    events = []
    documents = ("a.xml", "b.xml", "c.xml", "d.xml")

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=3000)
        audit = AuditLogger(metrics=events.append)
        async with harness(tmp_path, limits=limits, audit=audit) as (
            service,
            inputs,
            _pool,
            workspace,
            outputs,
        ):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, **dict.fromkeys(documents, VALID_DOCUMENT)},
            )
            original = outputs.put_bytes

            async def fail_result(content, *, name, media_type, kind, metadata=None, limit=None):
                if name == "result.json":
                    raise ToolError("state_io", "Unable to retain local output")
                return await original(
                    content,
                    name=name,
                    media_type=media_type,
                    kind=kind,
                    metadata=metadata,
                    limit=limit,
                )

            monkeypatch.setattr(outputs, "put_bytes", fail_result)
            with pytest.raises(ToolError) as raised:
                await validate_batch(service, workspace, documents, projection="svrl")
            assert raised.value.fault.code == "state_io"
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["error"]
    assert events[0]["operation"] == "schematron_validate_documents"


def test_batch_many_documents_spill_once_without_duplicate_top_level_refs(tmp_path):
    documents = tuple(f"document-{index:02d}.xml" for index in range(40))

    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, **dict.fromkeys(documents, VALID_DOCUMENT)},
            )
            envelope = await validate_batch(service, workspace, documents)
            assert [artifact.kind for artifact in envelope.artifacts] == ["result"]
            assert envelope.data["bytes"] > outputs.limits.result_bytes
            assert "items" not in envelope.data

            retained = []
            cursor = None
            while True:
                page, cursor = await outputs.list(after=cursor, limit=50)
                retained.extend(page)
                if cursor is None:
                    break
            kinds = [reference.kind for reference in retained]
            assert kinds.count("result") == 1
            assert kinds.count("schematron-svrl") == len(documents)
            assert kinds.count("schematron-json") == len(documents)

            result_ref = envelope.artifacts[0]
            recovered = json.loads(
                await outputs.read(result_ref.id, offset=0, length=result_ref.size)
            )
            assert [item["document"]["path"] for item in recovered["data"]["items"]] == list(
                documents
            )
            assert all(
                item["report"]["svrl"]["kind"] == "schematron-svrl"
                and item["report"]["native_json"]["kind"] == "schematron-json"
                for item in recovered["data"]["items"]
            )

    anyio.run(scenario)


def test_batch_large_response_limit_rolls_back_every_new_artifact(tmp_path):
    documents = tuple(f"document-{index:02d}.xml" for index in range(40))

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=256)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, **dict.fromkeys(documents, VALID_DOCUMENT)},
            )
            with pytest.raises(ToolError) as raised:
                await validate_batch(service, workspace, documents)
            assert raised.value.fault.code == "response_limit"
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


@pytest.mark.parametrize("code", ["state_closed", "state_io", "allocation_conflict"])
def test_batch_store_failure_after_first_item_is_request_wide(tmp_path, monkeypatch, code):
    from tests.mcp.test_server import connected, create_workspace, structured

    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "rules.sch", "text": RULES},
                        {"path": "first.xml", "text": VALID_DOCUMENT},
                        {"path": "second.xml", "text": VALID_DOCUMENT},
                    ],
                },
            )
            outputs = services.outputs
            original = outputs.put_bytes

            async def fail_second(content, *, name, media_type, kind, metadata=None, limit=None):
                if name.startswith("report-2."):
                    raise ToolError(code, "Output store is unavailable")
                return await original(
                    content,
                    name=name,
                    media_type=media_type,
                    kind=kind,
                    metadata=metadata,
                    limit=limit,
                )

            monkeypatch.setattr(outputs, "put_bytes", fail_second)
            events = []
            monkeypatch.setattr(
                services.exploration.audit, "emit", lambda **event: events.append(event)
            )
            response = await client.call_tool(
                "pyxsd_schematron_validate_documents",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "documents": [{"path": "first.xml"}, {"path": "second.xml"}],
                },
            )
            assert response.is_error is True
            data = structured(response)["data"]
            assert data["fault"]["code"] == code
            assert "items" not in data
            assert structured(response)["status"] == "error"
            assert len(events) == 1
            assert events[0]["operation"] == "schematron_validate_documents"
            assert events[0]["status"] == "error"
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_batch_over_corpus_max_files_is_a_request_quota_fault(tmp_path):
    async def scenario():
        limits = Limits(enforced=True, workers=1, corpus_files=1, corpus_max_files=1)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "a.xml": VALID_DOCUMENT, "b.xml": VALID_DOCUMENT},
            )
            with pytest.raises(ToolError) as raised:
                await validate_batch(service, workspace, ("a.xml", "b.xml"))
            assert raised.value.fault.code == "quota_exceeded"
            assert raised.value.fault.message == "Batch exceeds the operator file budget"
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_batch_rollback_helper_tolerates_an_unavailable_store():
    from types import SimpleNamespace

    from pyxsd.mcp import schematron as module

    async def scenario():
        await module._delete_created(SimpleNamespace(outputs=None), ["a" * 32])

    anyio.run(scenario)


def test_batch_empty_documents_is_a_request_fault(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, pool, workspace, outputs):
            await upload(inputs, workspace, {"rules.sch": RULES})
            pool.run = mock.AsyncMock()
            with pytest.raises(ToolError) as raised:
                await validate_batch(service, workspace, ())
            assert raised.value.fault.code == "invalid_argument"
            assert raised.value.fault.message == "Batch validation needs at least one item"
            pool.run.assert_not_called()
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_inline_native_json_is_redacted_but_svrl_artifact_stays_exact(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"sensitive.sch": SENSITIVE_SCHEMA, "bad.xml": INVALID_DOCUMENT},
            )
            expected = native_report(
                tmp_path,
                {"sensitive.sch": SENSITIVE_SCHEMA, "bad.xml": INVALID_DOCUMENT},
                "sensitive.sch",
                "bad.xml",
            )
            envelope = await validate(
                service, workspace, schema="sensitive.sch", document="bad.xml"
            )
            result = result_of(envelope)
            assert result.report.native_json is None
            inline = json.dumps(result.report.data, ensure_ascii=False)
            assert SENSITIVE_TEXT not in inline
            assert "file:" not in inline
            assert "hunter2" not in inline
            assert "[redacted]" in inline
            svrl = await artifact_bytes(outputs, result.report.svrl)
            assert svrl == expected.to_svrl().encode()
            assert b"file:///Users/alice/secret.xml" in svrl
            assert b"hunter2" in svrl

    anyio.run(scenario)


def test_inline_native_json_redacts_adversarial_paths_and_credentials(tmp_path):
    sensitive = (
        "../Users/alice/private.txt ./Users/alice/private.txt "
        "docs-/Users/alice/private.txt file:/Users/alice/private.xml "
        'Authorization: Digest username="u", realm="r", nonce="n", '
        'uri="/Users/alice/x", response="abc" '
        "Authorization: Negotiate negotiated-token client_secret=client-value"
    )
    schema = f"""<schema xmlns="{NS}">
  <pattern id="p">
    <rule context="/root">
      <assert id="adversarial" test="false()">{sensitive}</assert>
    </rule>
  </pattern>
</schema>"""
    files = {"adversarial.sch": schema, "bad.xml": INVALID_DOCUMENT}

    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(inputs, workspace, files)
            expected = native_report(tmp_path, files, "adversarial.sch", "bad.xml")
            envelope = await validate(
                service, workspace, schema="adversarial.sch", document="bad.xml"
            )
            result = result_of(envelope)
            assert result.report.native_json is None
            inline = json.dumps(result.report.data, ensure_ascii=False)
            for raw in (
                "../Users/alice",
                "./Users/alice",
                "docs-/Users",
                "file:/Users/alice",
                "username=",
                "response=",
                "negotiated-token",
                "client_secret=",
            ):
                assert raw not in inline
            assert "[redacted]" in inline
            svrl = await artifact_bytes(outputs, result.report.svrl)
            assert svrl == expected.to_svrl().encode()
            assert b"negotiated-token" in svrl
            assert b"../Users/alice" in svrl

    anyio.run(scenario)


def test_native_json_spill_keeps_exact_bytes_with_sensitive_content(tmp_path):
    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=6144)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"sensitive.sch": SENSITIVE_SCHEMA, "bad.xml": INVALID_DOCUMENT},
            )
            expected = native_report(
                tmp_path,
                {"sensitive.sch": SENSITIVE_SCHEMA, "bad.xml": INVALID_DOCUMENT},
                "sensitive.sch",
                "bad.xml",
            )
            envelope = await validate(
                service, workspace, schema="sensitive.sch", document="bad.xml"
            )
            result = result_of(envelope)
            assert result.report.data is None
            assert result.report.native_json is not None
            native = await artifact_bytes(outputs, result.report.native_json)
            assert native == expected.to_json().encode()
            assert b"file:///Users/alice/secret.xml" in native
            assert b"hunter2" in native

    anyio.run(scenario)


def test_batch_inline_native_json_is_redacted_but_artifacts_stay_exact(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "sensitive.sch": SENSITIVE_SCHEMA,
                    "a.xml": INVALID_DOCUMENT,
                    "b.xml": INVALID_DOCUMENT,
                },
            )
            envelope = await validate_batch(
                service, workspace, ("a.xml", "b.xml"), schema="sensitive.sch"
            )
            result = batch_result_of(envelope)
            assert envelope.artifacts == []
            for item in result.items:
                assert item.report is not None
                inline = json.dumps(item.report.data, ensure_ascii=False)
                assert SENSITIVE_TEXT not in inline
                assert "file:" not in inline
                assert "hunter2" not in inline
                assert "[redacted]" in inline
                expected = native_report(
                    tmp_path,
                    {"sensitive.sch": SENSITIVE_SCHEMA, item.document.path: INVALID_DOCUMENT},
                    "sensitive.sch",
                    item.document.path,
                )
                svrl = await artifact_bytes(outputs, item.report.svrl)
                assert svrl == expected.to_svrl().encode()
                assert b"hunter2" in svrl

    anyio.run(scenario)


def test_batch_native_json_spill_keeps_exact_bytes_with_sensitive_content(tmp_path):
    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=8192)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "sensitive.sch": SENSITIVE_SCHEMA,
                    "a.xml": INVALID_DOCUMENT,
                    "b.xml": INVALID_DOCUMENT,
                },
            )
            envelope = await validate_batch(
                service, workspace, ("a.xml", "b.xml"), schema="sensitive.sch"
            )
            result = batch_result_of(envelope)
            for item in result.items:
                assert item.report is not None
                assert item.report.data is None
                assert item.report.native_json is not None
                expected = native_report(
                    tmp_path,
                    {"sensitive.sch": SENSITIVE_SCHEMA, item.document.path: INVALID_DOCUMENT},
                    "sensitive.sch",
                    item.document.path,
                )
                native = await artifact_bytes(outputs, item.report.native_json)
                assert native == expected.to_json().encode()
                assert b"hunter2" in native

    anyio.run(scenario)


def test_single_result_spill_contains_only_redacted_inline_json(tmp_path, monkeypatch):
    from pyxsd.mcp import schematron as module

    monkeypatch.setattr(module, "_spill_needed", lambda envelope, budget: False)

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=3000)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"sensitive.sch": SENSITIVE_SCHEMA, "bad.xml": INVALID_DOCUMENT},
            )
            envelope = await validate(
                service, workspace, schema="sensitive.sch", document="bad.xml"
            )
            assert [artifact.kind for artifact in envelope.artifacts] == [
                "schematron-svrl",
                "result",
            ]
            result_ref = envelope.artifacts[-1]
            body = await outputs.read(result_ref.id, offset=0, length=result_ref.size)
            recovered = json.loads(body)
            rendered = json.dumps(recovered, ensure_ascii=False)
            assert "file:" not in rendered
            assert "hunter2" not in rendered
            svrl = recovered["data"]["report"]["svrl"]
            svrl_bytes = await outputs.read(svrl["id"], offset=0, length=svrl["size"])
            assert b"file:///Users/alice/secret.xml" in svrl_bytes
            assert b"hunter2" in svrl_bytes

    anyio.run(scenario)


def test_batch_result_spill_contains_only_redacted_inline_json(tmp_path, monkeypatch):
    from pyxsd.mcp import schematron as module

    monkeypatch.setattr(module, "_spill_needed", lambda envelope, budget: False)
    documents = ("a.xml", "b.xml", "c.xml", "d.xml")

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=3000)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "sensitive.sch": SENSITIVE_SCHEMA,
                    **dict.fromkeys(documents, INVALID_DOCUMENT),
                },
            )
            envelope = await validate_batch(service, workspace, documents, schema="sensitive.sch")
            assert [artifact.kind for artifact in envelope.artifacts] == ["result"]
            result_ref = envelope.artifacts[0]
            body = await outputs.read(result_ref.id, offset=0, length=result_ref.size)
            recovered = json.loads(body)
            rendered = json.dumps(recovered, ensure_ascii=False)
            assert "file:" not in rendered
            assert "hunter2" not in rendered
            first = recovered["data"]["items"][0]["report"]["svrl"]
            svrl_bytes = await outputs.read(first["id"], offset=0, length=first["size"])
            assert b"file:///Users/alice/secret.xml" in svrl_bytes
            assert b"hunter2" in svrl_bytes

    anyio.run(scenario)


def test_phase_selection_parameters_and_native_datatypes(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, _outputs):
            await upload(
                inputs,
                workspace,
                {
                    "phase.sch": PHASE_SCHEMA,
                    "phase.xml": PHASE_DOCUMENT,
                    "any.sch": ANY_SCHEMA,
                    "any.xml": ANY_DOCUMENT,
                    "params.sch": PARAMETER_SCHEMA,
                    "params.xml": PARAMETER_DOCUMENT,
                },
            )
            one = await validate(
                service, workspace, schema="phase.sch", document="phase.xml", phase="one"
            )
            assert result_of(one).outcome.valid is True
            two = await validate(
                service, workspace, schema="phase.sch", document="phase.xml", phase="two"
            )
            result = result_of(two)
            assert result.outcome.valid is False
            assert result.outcome.phase == "two"
            assert result.outcome.findings[0].check_id == "a2"

            any_phase = await validate(
                service, workspace, schema="any.sch", document="any.xml", phase="#ANY"
            )
            any_result = result_of(any_phase)
            assert any_result.outcome.valid is True
            assert any_result.outcome.phase == "#ANY"
            assert any_result.outcome.resolved_phase == "dynamic"

            parameters = {
                "wanted": "chosen",
                "count": 3,
                "enabled": True,
                "labels": ["a", "b"],
            }
            parameter_response = await validate(
                service,
                workspace,
                schema="params.sch",
                document="params.xml",
                parameters=parameters,
            )
            parameter_result = result_of(parameter_response)
            assert parameter_result.outcome.valid is True
            assert parameter_result.outcome.counts.outcomes == 0

    anyio.run(scenario)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (None, "null"),
        ({"nested": 1}, "object"),
        (["ok", None], "null"),
        (["ok", {"nested": 1}], "object"),
    ],
)
def test_unsupported_parameters_fault_before_the_worker(tmp_path, monkeypatch, value, reason):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"params.sch": PARAMETER_SCHEMA, "params.xml": PARAMETER_DOCUMENT},
            )
            runner = mock.AsyncMock()
            monkeypatch.setattr(pool, "run", runner)
            with pytest.raises(ToolError) as raised:
                await validate(
                    service,
                    workspace,
                    schema="params.sch",
                    document="params.xml",
                    parameters={"wanted": value},
                )
            assert raised.value.fault.code == "invalid_argument"
            assert raised.value.fault.details["reason"] == reason
            runner.assert_not_called()
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_declared_include_and_subordinate_document_are_captured(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, _outputs):
            await upload(
                inputs,
                workspace,
                {
                    "include.sch": INCLUDE_SCHEMA,
                    "library.sch": INCLUDED_LIBRARY,
                    "document.xml": VALID_DOCUMENT,
                    "sub.sch": SUBORDINATE_SCHEMA,
                    "primary.xml": "<root/>",
                    "sub.xml": SUBORDINATE_DOCUMENT,
                },
            )
            included = await validate(
                service,
                workspace,
                schema="include.sch",
                document="document.xml",
                resources=(FileRef(path="library.sch"),),
            )
            assert result_of(included).outcome.valid is True
            subordinate = await validate(
                service,
                workspace,
                schema="sub.sch",
                document="primary.xml",
                resources=(FileRef(path="sub.xml"),),
            )
            assert result_of(subordinate).outcome.valid is True

    anyio.run(scenario)


def test_declared_xslt_import_is_part_of_the_captured_closure(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, _outputs):
            await upload(
                inputs,
                workspace,
                {
                    "import.sch": IMPORT_SCHEMA,
                    "library.xsl": IMPORT_LIBRARY,
                    "document.xml": IMPORT_DOCUMENT,
                },
            )
            imported = await validate(
                service,
                workspace,
                schema="import.sch",
                resources=(FileRef(path="library.xsl"),),
            )
            assert result_of(imported).outcome.valid is True

            with pytest.raises(ToolError) as undeclared:
                await validate(service, workspace, schema="import.sch")
            assert undeclared.value.fault.code == "resource_denied"

    anyio.run(scenario)


def test_undeclared_and_network_resources_are_denied_without_artifacts(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "include.sch": INCLUDE_SCHEMA,
                    "library.sch": INCLUDED_LIBRARY,
                    "document.xml": VALID_DOCUMENT,
                    "network.sch": NETWORK_SCHEMA,
                    "sub.sch": SUBORDINATE_SCHEMA,
                    "primary.xml": "<root/>",
                },
            )
            with pytest.raises(ToolError) as undeclared:
                await validate(service, workspace, schema="include.sch")
            assert undeclared.value.fault.code == "resource_denied"
            assert await outputs.list() == ([], None)

            with pytest.raises(ToolError) as network:
                await validate(service, workspace, schema="network.sch")
            assert network.value.fault.code == "resource_denied"
            assert "example.test" not in network.value.fault.message
            assert await outputs.list() == ([], None)

            with pytest.raises(ToolError) as subordinate:
                await validate(service, workspace, schema="sub.sch", document="primary.xml")
            assert subordinate.value.fault.code == "resource_denied"
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_svrl_projection_retains_only_svrl(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(inputs, workspace, {"rules.sch": RULES, "document.xml": VALID_DOCUMENT})
            envelope = await validate(service, workspace, projection="svrl")
            result = result_of(envelope)
            assert result.report.projection == "svrl"
            assert result.report.native_json is None
            assert result.report.data is None
            assert result.report.data_truncated is False
            assert len(envelope.artifacts) == 1
            assert envelope.artifacts[0].kind == "schematron-svrl"
            references, _next = await outputs.list()
            assert [reference.id for reference in references] == [envelope.artifacts[0].id]

    anyio.run(scenario)


def test_small_response_budget_spills_native_json(tmp_path):
    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=6144)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            expected = native_report(
                tmp_path,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
                "rules.sch",
                "invalid.xml",
            )
            envelope = await validate(service, workspace, document="invalid.xml")
            result = result_of(envelope)
            assert result.report.data is None
            assert result.report.data_truncated is True
            assert result.report.native_json is not None
            native = await artifact_bytes(outputs, result.report.native_json)
            assert native == expected.to_json().encode()
            assert result.report.native_json.kind == "schematron-json"
            assert result.report.native_json.media_type == "application/json"
            assert len(envelope.artifacts) == 2
            assert result.outcome.counts.failed_assertions == 1

    anyio.run(scenario)


@pytest.mark.parametrize("projection", ["native-json", "svrl"])
def test_single_render_response_limit_rolls_back_and_audits_error(tmp_path, projection):
    events = []

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=512)
        audit = AuditLogger(metrics=events.append)
        async with harness(tmp_path, limits=limits, audit=audit) as (
            service,
            inputs,
            _pool,
            workspace,
            outputs,
        ):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            with pytest.raises(ToolError) as raised:
                await validate(service, workspace, document="invalid.xml", projection=projection)
            assert raised.value.fault.code == "response_limit"
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["error"]
    assert events[0]["operation"] == "schematron_validate"


def test_single_final_summary_verification_failure_rolls_back(tmp_path, monkeypatch):
    from pyxsd.mcp import schematron as module

    original = module.render_result
    events = []

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=4096)
        audit = AuditLogger(metrics=events.append)
        async with harness(tmp_path, limits=limits, audit=audit) as (
            service,
            inputs,
            _pool,
            workspace,
            outputs,
        ):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )

            async def fail_summary(envelope, outputs, *, spill=True):
                if not spill:
                    raise ToolError("response_limit", "Summary does not fit")
                return await original(envelope, outputs, spill=spill)

            monkeypatch.setattr(module, "render_result", fail_summary)
            with pytest.raises(ToolError) as raised:
                await validate(service, workspace, document="invalid.xml")
            assert raised.value.fault.code == "response_limit"
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["error"]
    assert events[0]["operation"] == "schematron_validate"


def test_batch_final_summary_verification_failure_rolls_back(tmp_path, monkeypatch):
    from pyxsd.mcp import schematron as module

    original = module.render_result
    documents = ("a.xml", "b.xml", "c.xml", "d.xml")
    events = []

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=3000)
        audit = AuditLogger(metrics=events.append)
        async with harness(tmp_path, limits=limits, audit=audit) as (
            service,
            inputs,
            _pool,
            workspace,
            outputs,
        ):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, **dict.fromkeys(documents, VALID_DOCUMENT)},
            )

            async def fail_summary(envelope, outputs, *, spill=True):
                if not spill:
                    raise ToolError("response_limit", "Summary does not fit")
                return await original(envelope, outputs, spill=spill)

            monkeypatch.setattr(module, "render_result", fail_summary)
            with pytest.raises(ToolError) as raised:
                await validate_batch(service, workspace, documents, projection="svrl")
            assert raised.value.fault.code == "response_limit"
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["error"]
    assert events[0]["operation"] == "schematron_validate_documents"


def test_single_result_store_failure_rolls_back_and_audits_error(tmp_path, monkeypatch):
    from pyxsd.mcp import schematron as module

    monkeypatch.setattr(module, "_spill_needed", lambda envelope, budget: False)
    events = []

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=3000)
        audit = AuditLogger(metrics=events.append)
        async with harness(tmp_path, limits=limits, audit=audit) as (
            service,
            inputs,
            _pool,
            workspace,
            outputs,
        ):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            original = outputs.put_bytes

            async def fail_result(content, *, name, media_type, kind, metadata=None, limit=None):
                if name == "result.json":
                    raise ToolError("state_io", "Unable to retain local output")
                return await original(
                    content,
                    name=name,
                    media_type=media_type,
                    kind=kind,
                    metadata=metadata,
                    limit=limit,
                )

            monkeypatch.setattr(outputs, "put_bytes", fail_result)
            with pytest.raises(ToolError) as raised:
                await validate(service, workspace, document="invalid.xml")
            assert raised.value.fault.code == "state_io"
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["error"]
    assert events[0]["operation"] == "schematron_validate"


def test_single_render_cancellation_rolls_back_result_spill(tmp_path, monkeypatch):
    from pyxsd.mcp import schematron as module

    monkeypatch.setattr(module, "_spill_needed", lambda envelope, budget: False)
    original = module.render_result

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=3000)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            with anyio.CancelScope() as scope:

                async def cancel_after_render(envelope, outputs, *, spill=True):
                    await original(envelope, outputs, spill=spill)
                    scope.cancel()
                    await anyio.sleep(0)

                monkeypatch.setattr(module, "render_result", cancel_after_render)
                await validate(service, workspace, document="invalid.xml")

            assert scope.cancelled_caught is True
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)


def test_batch_render_cancellation_rolls_back_reports_and_result(tmp_path, monkeypatch):
    from pyxsd.mcp import schematron as module

    original = module.render_result
    documents = ("a.xml", "b.xml", "c.xml", "d.xml")

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=3000)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, **dict.fromkeys(documents, VALID_DOCUMENT)},
            )
            with anyio.CancelScope() as scope:

                async def cancel_after_render(envelope, outputs, *, spill=True):
                    await original(envelope, outputs, spill=spill)
                    scope.cancel()
                    await anyio.sleep(0)

                monkeypatch.setattr(module, "render_result", cancel_after_render)
                await validate_batch(service, workspace, documents, projection="svrl")

            assert scope.cancelled_caught is True
            retained, _next = await outputs.list()
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)


def test_compile_evaluation_and_output_limit_faults_publish_nothing(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "bad.sch": MALFORMED_SCHEMA,
                    "rules.sch": RULES,
                    "document.xml": VALID_DOCUMENT,
                },
            )
            with pytest.raises(ToolError) as compile_fault:
                await validate(service, workspace, schema="bad.sch")
            assert compile_fault.value.fault.code == "schematron_compile_error"
            assert compile_fault.value.fault.details["stage"] == "compile"
            assert await outputs.list() == ([], None)

            with pytest.raises(ToolError) as evaluation:
                await validate(service, workspace, phase="missing")
            assert evaluation.value.fault.code == "schematron_evaluation_error"
            assert evaluation.value.fault.details["stage"] == "phase"
            assert await outputs.list() == ([], None)

    async def limited():
        limits = Limits(enforced=True, workers=1, output_bytes=256)
        async with harness(tmp_path / "limited", limits=limits) as (
            service,
            inputs,
            _pool,
            workspace,
            outputs,
        ):
            await upload(inputs, workspace, {"rules.sch": RULES, "document.xml": VALID_DOCUMENT})
            with pytest.raises(ToolError) as fault:
                await validate(service, workspace)
            assert fault.value.fault.code == "limit_exceeded"
            assert fault.value.fault.details["budget"] == "output_bytes"
            assert await outputs.list() == ([], None)

    anyio.run(scenario)
    anyio.run(limited)


def test_artifact_rollback_keeps_preexisting_outputs(tmp_path, monkeypatch):
    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=64)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            keep = await outputs.put_bytes(
                b"keep",
                name="keep.txt",
                media_type="text/plain",
                kind="test",
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            original = outputs.put_bytes

            async def fail_json(content, *, name, media_type, kind, metadata=None, limit=None):
                if name == "report.json":
                    raise ToolError("state_io", "Unable to retain local output")
                return await original(
                    content,
                    name=name,
                    media_type=media_type,
                    kind=kind,
                    metadata=metadata,
                    limit=limit,
                )

            monkeypatch.setattr(outputs, "put_bytes", fail_json)
            with pytest.raises(ToolError) as raised:
                await validate(service, workspace, document="invalid.xml")
            assert raised.value.fault.code == "state_io"
            references, _next = await outputs.list()
            assert [reference.id for reference in references] == [keep.id]

    anyio.run(scenario)


def test_audit_events_name_the_operation_without_inputs(tmp_path):
    events = []

    async def scenario():
        audit = AuditLogger(metrics=events.append)
        async with harness(tmp_path, audit=audit) as (service, inputs, _pool, workspace, _outputs):
            await upload(inputs, workspace, {"rules.sch": RULES, "document.xml": VALID_DOCUMENT})
            await validate(service, workspace)
            with pytest.raises(ToolError):
                await validate(service, workspace, phase="missing")

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["ok", "error"]
    assert {event["operation"] for event in events} == {"schematron_validate"}
    encoded = json.dumps(events)
    assert "document.xml" not in encoded
    assert "rules.sch" not in encoded
    assert all("workspace" in event and "generation" in event for event in events)


def test_real_stdio_tool_runs_with_disabled_execution_backend(tmp_path):
    from tests.mcp.test_server import connected, create_workspace, structured

    async def scenario():
        async with connected(tmp_path) as (client, services):
            assert services.settings.execution_backend == "disabled"
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "rules.sch", "text": RULES},
                        {"path": "document.xml", "text": VALID_DOCUMENT},
                        {"path": "bad.sch", "text": MALFORMED_SCHEMA},
                    ],
                },
            )
            assert saved.is_error is False
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "pyxsd_schematron_validate" in names
            assert "pyxsd_schematron_validate_documents" in names

            response = await client.call_tool(
                "pyxsd_schematron_validate",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "document": {"path": "document.xml"},
                },
            )
            assert response.is_error is False, response
            data = structured(response)["data"]
            result = SchematronValidationResult.model_validate_json(json.dumps(data))
            assert result.outcome.valid is True
            expected = native_report(
                tmp_path / "native-tool",
                {"rules.sch": RULES, "document.xml": VALID_DOCUMENT},
                "rules.sch",
                "document.xml",
            )
            artifact = await client.call_tool(
                "pyxsd_read_artifact",
                {"artifact_id": result.report.svrl.id},
            )
            content = base64.b64decode(structured(artifact)["data"]["data"])
            assert content == expected.to_svrl().encode()
            assert hashlib.sha256(content).hexdigest() == result.report.svrl.digest
            assert result.report.data == redact_xslt_json(json.loads(expected.to_json()))

            before = {
                item["id"]
                for item in structured(await client.call_tool("pyxsd_list_artifacts", {}))["data"][
                    "artifacts"
                ]
            }
            duplicate = await client.call_tool(
                "pyxsd_schematron_validate",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "document": {"path": "rules.sch"},
                },
            )
            assert duplicate.is_error is True
            fault = structured(duplicate)["data"]["fault"]
            assert fault["code"] == "path_collision"
            after = {
                item["id"]
                for item in structured(await client.call_tool("pyxsd_list_artifacts", {}))["data"][
                    "artifacts"
                ]
            }
            assert after == before

            bad = await client.call_tool(
                "pyxsd_schematron_validate",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "bad.sch"},
                    "document": {"path": "document.xml"},
                },
            )
            assert structured(bad)["data"]["fault"]["code"] == "schematron_compile_error"
            final = {
                item["id"]
                for item in structured(await client.call_tool("pyxsd_list_artifacts", {}))["data"][
                    "artifacts"
                ]
            }
            assert final == before

    anyio.run(scenario)


def test_real_stdio_single_spills_once_without_duplicate_result(tmp_path):
    from tests.mcp.test_server import connected, create_workspace, structured

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=4096)
        async with connected(tmp_path, limits=limits) as (client, services):
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "rules.sch", "text": RULES},
                        {"path": "invalid.xml", "text": INVALID_DOCUMENT},
                    ],
                },
            )
            response = await client.call_tool(
                "pyxsd_schematron_validate",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "document": {"path": "invalid.xml"},
                },
            )
            assert response.is_error is False, response
            data = structured(response)["data"]
            assert data["bytes"] > 0
            assert "outcome" not in data
            kinds = [artifact["kind"] for artifact in structured(response)["artifacts"]]
            assert kinds.count("result") == 1
            assert "schematron-svrl" in kinds
            listed, _next = await services.outputs.list(limit=None)
            retained = [artifact.kind for artifact in listed]
            assert retained.count("result") == 1

    anyio.run(scenario)


def _assert_summary_band_outcome(response, data, retained, events, *, keep_id):
    if response.is_error:
        assert data["fault"]["code"] == "response_limit"
        assert [reference.id for reference in retained] == [keep_id]
        assert events[0]["status"] == "error"
    else:
        assert "summary" in data
        kinds = [reference.kind for reference in retained]
        assert kinds.count("result") == 1
        assert events[0]["status"] == "ok"


def test_summary_band_outcome_accepts_a_bounded_success():
    keep = SimpleNamespace(id="keep", kind="test")
    result = SimpleNamespace(id="result", kind="result")
    _assert_summary_band_outcome(
        SimpleNamespace(is_error=False),
        {"summary": {}},
        [keep, result],
        [{"status": "ok"}],
        keep_id=keep.id,
    )


def test_summary_band_outcome_accepts_a_clean_typed_failure():
    keep = SimpleNamespace(id="keep", kind="test")
    _assert_summary_band_outcome(
        SimpleNamespace(is_error=True),
        {"fault": {"code": "response_limit"}},
        [keep],
        [{"status": "error"}],
        keep_id=keep.id,
    )


@pytest.mark.parametrize(
    ("projection", "budget"),
    [
        ("native-json", 3400),
        ("svrl", 2600),
        ("native-json", 3200),
        ("svrl", 2400),
    ],
)
def test_real_stdio_single_summary_band_is_bounded_or_clean_failure(
    tmp_path, monkeypatch, projection, budget
):
    from tests.mcp.test_server import connected, create_workspace, structured

    events = []

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=budget)
        async with connected(tmp_path, limits=limits) as (client, services):
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "rules.sch", "text": RULES},
                        {"path": "invalid.xml", "text": INVALID_DOCUMENT},
                    ],
                },
            )
            keep = await services.outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            monkeypatch.setattr(
                services.exploration.audit, "emit", lambda **event: events.append(event)
            )
            response = await client.call_tool(
                "pyxsd_schematron_validate",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "document": {"path": "invalid.xml"},
                    "projection": projection,
                },
            )
            retained, _next = await services.outputs.list(limit=None)
            data = structured(response)["data"]
            _assert_summary_band_outcome(response, data, retained, events, keep_id=keep.id)

    anyio.run(scenario)


@pytest.mark.parametrize("projection", ["native-json", "svrl"])
def test_real_stdio_single_tiny_budget_errors_without_artifacts(tmp_path, monkeypatch, projection):
    from tests.mcp.test_server import connected, create_workspace, structured

    events = []

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=512)
        async with connected(tmp_path, limits=limits) as (client, services):
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "rules.sch", "text": RULES},
                        {"path": "invalid.xml", "text": INVALID_DOCUMENT},
                    ],
                },
            )
            keep = await services.outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            monkeypatch.setattr(
                services.exploration.audit, "emit", lambda **event: events.append(event)
            )
            response = await client.call_tool(
                "pyxsd_schematron_validate",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "document": {"path": "invalid.xml"},
                    "projection": projection,
                },
            )
            assert response.is_error is True
            assert structured(response)["data"]["fault"]["code"] == "response_limit"
            retained, _next = await services.outputs.list(limit=None)
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)
    assert [event["status"] for event in events] == ["error"]
    assert events[0]["operation"] == "schematron_validate"


def test_real_stdio_batch_tool_returns_independent_documents(tmp_path):
    from tests.mcp.test_server import connected, create_workspace, structured

    async def scenario():
        async with connected(tmp_path) as (client, services):
            assert services.settings.execution_backend == "disabled"
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "rules.sch", "text": RULES},
                        {"path": "valid.xml", "text": VALID_DOCUMENT},
                        {"path": "bad.xml", "text": INVALID_DOCUMENT},
                    ],
                },
            )
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert {
                "pyxsd_schematron_validate",
                "pyxsd_schematron_validate_documents",
            } <= names
            capabilities = structured(await client.call_tool("pyxsd_capabilities", {}))["data"]
            assert capabilities["schema_languages"]["schematron"]["mcp"]["tools"] == [
                "pyxsd_schematron_validate",
                "pyxsd_schematron_validate_documents",
            ]

            response = await client.call_tool(
                "pyxsd_schematron_validate_documents",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "documents": [
                        {"path": "valid.xml"},
                        {"path": "missing.xml"},
                        {"path": "bad.xml"},
                    ],
                },
            )
            assert response.is_error is False, response
            data = structured(response)["data"]
            result = SchematronDocumentsResult.model_validate_json(json.dumps(data))
            assert [item.document.path for item in result.items] == [
                "valid.xml",
                "missing.xml",
                "bad.xml",
            ]
            assert result.items[0].outcome.valid is True
            assert result.items[0].fault is None
            assert result.items[1].fault.code == "not_found"
            assert result.items[1].outcome is None and result.items[1].report is None
            assert result.items[2].outcome.valid is False
            assert result.items[2].fault is None
            assert structured(response)["artifacts"] == []
            listed = structured(await client.call_tool("pyxsd_list_artifacts", {}))["data"][
                "artifacts"
            ]
            assert [artifact["kind"] for artifact in listed] == [
                "schematron-svrl",
                "schematron-svrl",
            ]
            expected_valid = native_report(
                tmp_path / "native-batch",
                {"rules.sch": RULES, "valid.xml": VALID_DOCUMENT},
                "rules.sch",
                "valid.xml",
            )
            read = await client.call_tool(
                "pyxsd_read_artifact",
                {"artifact_id": result.items[0].report.svrl.id},
            )
            assert base64.b64decode(structured(read)["data"]["data"]) == (
                expected_valid.to_svrl().encode()
            )

            before = {
                item["id"]
                for item in structured(await client.call_tool("pyxsd_list_artifacts", {}))["data"][
                    "artifacts"
                ]
            }
            duplicate = await client.call_tool(
                "pyxsd_schematron_validate_documents",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "documents": [{"path": "valid.xml"}, {"path": "valid.xml"}],
                },
            )
            assert duplicate.is_error is True
            assert structured(duplicate)["data"]["fault"]["code"] == "path_collision"
            host_path = await client.call_tool(
                "pyxsd_schematron_validate_documents",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "documents": [{"path": "/Users/example/document.xml"}],
                },
            )
            assert host_path.is_error is True
            assert structured(host_path)["data"]["fault"]["code"] == "invalid_path"
            empty = await client.call_tool(
                "pyxsd_schematron_validate_documents",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "documents": [],
                },
            )
            assert empty.is_error is True
            assert structured(empty)["data"]["fault"]["code"] == "invalid_argument"
            after = {
                item["id"]
                for item in structured(await client.call_tool("pyxsd_list_artifacts", {}))["data"][
                    "artifacts"
                ]
            }
            assert after == before

    anyio.run(scenario)


def test_real_stdio_batch_spills_once_without_duplicate_result(tmp_path):
    from tests.mcp.test_server import connected, create_workspace, structured

    documents = ("a.xml", "b.xml", "c.xml", "d.xml")

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=3000)
        async with connected(tmp_path, limits=limits) as (client, services):
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "rules.sch", "text": RULES},
                        *({"path": document, "text": VALID_DOCUMENT} for document in documents),
                    ],
                },
            )
            response = await client.call_tool(
                "pyxsd_schematron_validate_documents",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "documents": [{"path": document} for document in documents],
                    "projection": "svrl",
                },
            )
            assert response.is_error is False, response
            data = structured(response)["data"]
            assert data["bytes"] > 3000
            assert "items" not in data
            assert [artifact["kind"] for artifact in structured(response)["artifacts"]] == [
                "result"
            ]
            listed, _next = await services.outputs.list(limit=None)
            kinds = [artifact.kind for artifact in listed]
            assert kinds.count("result") == 1
            assert kinds.count("schematron-svrl") == len(documents)

    anyio.run(scenario)


def test_tool_denies_undeclared_and_network_resources(tmp_path):
    from tests.mcp.test_server import connected, create_workspace, structured

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "include.sch", "text": INCLUDE_SCHEMA},
                        {"path": "library.sch", "text": INCLUDED_LIBRARY},
                        {"path": "document.xml", "text": VALID_DOCUMENT},
                        {"path": "network.sch", "text": NETWORK_SCHEMA},
                        {"path": "bad.sch", "text": MALFORMED_SCHEMA},
                    ],
                },
            )
            for schema in ("include.sch", "network.sch"):
                response = await client.call_tool(
                    "pyxsd_schematron_validate",
                    {
                        "workspace_id": workspace,
                        "schema": {"path": schema},
                        "document": {"path": "document.xml"},
                    },
                )
                assert response.is_error is True
                fault = structured(response)["data"]["fault"]
                assert fault["code"] == "resource_denied"
                assert "example.test" not in fault["message"]
            listed = structured(await client.call_tool("pyxsd_list_artifacts", {}))["data"]
            assert listed["artifacts"] == []

            included = await client.call_tool(
                "pyxsd_schematron_validate",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "include.sch"},
                    "document": {"path": "document.xml"},
                    "resources": [{"path": "library.sch"}],
                },
            )
            assert included.is_error is False, included
            included_data = structured(included)["data"]
            assert included_data["outcome"]["valid"] is True

    anyio.run(scenario)


def test_missing_input_and_unavailable_output_store_are_typed(tmp_path):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            await upload(inputs, workspace, {"rules.sch": RULES, "document.xml": VALID_DOCUMENT})
            with pytest.raises(ToolError) as missing_schema:
                await validate(service, workspace, schema="absent.sch")
            assert missing_schema.value.fault.code == "not_found"
            assert missing_schema.value.fault.details["role"] == "schema"
            assert missing_schema.value.fault.details["missing"] == ["absent.sch"]

            with pytest.raises(ToolError) as missing_resource:
                await validate(
                    service,
                    workspace,
                    resources=(FileRef(path="absent.xml"),),
                )
            assert missing_resource.value.fault.code == "not_found"
            assert missing_resource.value.fault.details["role"] == "resource"

            service.outputs = None
            with pytest.raises(ToolError, match="Output store is unavailable"):
                await validate(service, workspace)
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_unenforced_limits_inline_the_unbounded_native_outcome(tmp_path):
    async def scenario():
        async with harness(tmp_path, limits=Limits(workers=1)) as (
            service,
            inputs,
            _pool,
            workspace,
            _outputs,
        ):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            envelope = await validate(service, workspace, document="invalid.xml")
            result = result_of(envelope)
            assert result.report.native_json is None
            assert result.outcome.findings[0].test == "count(item) > 0"
            assert result.outcome.findings_truncated is False

    anyio.run(scenario)


def test_damaged_worker_replies_are_protocol_faults():
    from types import SimpleNamespace

    from pyxsd.mcp import schematron as module

    payload = {
        "valid": True,
        "phase": None,
        "resolved_phase": None,
        "counts": {"outcomes": 0, "failed_assertions": 0, "successful_reports": 0},
        "findings": [],
        "findings_truncated": False,
    }
    good = {
        "outcome": payload,
        "svrl": base64.b64encode(b"<svrl/>").decode(),
        "native_json": base64.b64encode(b"{}").decode(),
    }
    request_value = request("workspace")
    reply = SimpleNamespace(status="ok", result=good)
    outcome, svrl, native_json = module._worker_result(reply, request_value)
    assert outcome.valid is True
    assert svrl == b"<svrl/>"
    assert native_json == b"{}"

    cases = [
        SimpleNamespace(status="ok", result=None),
        SimpleNamespace(status="ok", result={"svrl": "eA==", "native_json": None}),
        SimpleNamespace(status="ok", result={**good, "svrl": 1}),
        SimpleNamespace(status="ok", result={**good, "svrl": "not-base64!"}),
        SimpleNamespace(status="ok", result={**good, "outcome": {"valid": "yes"}}),
    ]
    for damaged in cases:
        with pytest.raises(ToolError) as raised:
            module._worker_result(damaged, request_value)
        assert raised.value.fault.code == "ipc_protocol"

    svrl_only = request_value.model_copy(update={"projection": "svrl"})
    with pytest.raises(ToolError) as inconsistent:
        module._worker_result(
            SimpleNamespace(
                status="ok",
                result={**good, "native_json": base64.b64encode(b"{}").decode()},
            ),
            svrl_only,
        )
    assert inconsistent.value.fault.code == "ipc_protocol"
    consistent = module._worker_result(
        SimpleNamespace(status="ok", result={**good, "native_json": None}), svrl_only
    )
    assert consistent[2] is None


@pytest.mark.parametrize(
    "native_json",
    [b'{"value": NaN}', b'{"value": Infinity}', b'{"value": -Infinity}', b'{"value": 1e999}'],
)
def test_nonfinite_native_json_reply_is_ipc_fault_without_artifacts(tmp_path, native_json):
    from types import SimpleNamespace

    payload = {
        "valid": True,
        "phase": None,
        "resolved_phase": None,
        "counts": {"outcomes": 0, "failed_assertions": 0, "successful_reports": 0},
        "findings": [],
        "findings_truncated": False,
    }

    async def scenario():
        async with harness(tmp_path) as (service, inputs, pool, workspace, outputs):
            await upload(inputs, workspace, {"rules.sch": RULES, "document.xml": VALID_DOCUMENT})

            async def reply(operation, *, deadline):
                return SimpleNamespace(
                    status="ok",
                    result={
                        "outcome": payload,
                        "svrl": base64.b64encode(b"<svrl/>").decode(),
                        "native_json": base64.b64encode(native_json).decode(),
                    },
                )

            pool.run = reply
            with pytest.raises(ToolError) as raised:
                await validate(service, workspace)
            assert raised.value.fault.code == "ipc_protocol"
            assert raised.value.fault.message == "Schematron worker returned malformed JSON"
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_native_json_content_and_spill_budget_are_validated():
    from pyxsd.mcp import schematron as module
    from pyxsd.mcp.contracts import ToolEnvelope

    for content in (
        b"\xff",
        b"{",
        b"[]",
        b'{"value": NaN}',
        b'{"value": Infinity}',
        b'{"value": -Infinity}',
        b'{"value": 1e999}',
    ):
        with pytest.raises(ToolError) as raised:
            module._native_json_value(content)
        assert raised.value.fault.code == "ipc_protocol"
    assert module._native_json_value(b'{"valid":true}') == {"valid": True}
    assert module._native_json_value(b'{"value":1.5}') == {"value": 1.5}
    assert module._redacted_native_json_value(
        b'{"message":"file:///Users/alice/secret.xml password=hunter2"}'
    ) == {"message": "[redacted] password=[redacted]"}
    assert module._spill_needed(ToolEnvelope(data={}), None) is False
    assert module._spill_needed(ToolEnvelope(data={}), 10) is True


def test_rollback_does_not_mask_the_original_failure(tmp_path, monkeypatch):
    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=64)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            original_put = outputs.put_bytes

            async def fail_json(content, *, name, media_type, kind, metadata=None, limit=None):
                if name == "report.json":
                    raise ToolError("state_io", "Unable to retain local output")
                return await original_put(
                    content,
                    name=name,
                    media_type=media_type,
                    kind=kind,
                    metadata=metadata,
                    limit=limit,
                )

            async def fail_delete(artifact_id):
                raise ToolError("state_io", "Unable to roll back local output")

            monkeypatch.setattr(outputs, "put_bytes", fail_json)
            monkeypatch.setattr(outputs, "delete", fail_delete)
            with pytest.raises(ToolError) as raised:
                await validate(service, workspace, document="invalid.xml")
            assert raised.value.fault.code == "state_io"

    anyio.run(scenario)


def test_tool_normalizes_a_model_validation_failure(tmp_path, monkeypatch):
    from tests.mcp.test_server import connected, create_workspace, structured

    from pydantic import BaseModel, ValidationError
    from pyxsd.mcp import tools as tools_module

    class Required(BaseModel):
        value: int

    try:
        Required()
    except ValidationError as exc:
        failure = exc

    def reject(**_):
        raise failure

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            monkeypatch.setattr(tools_module, "SchematronValidateRequest", reject)
            response = await client.call_tool(
                "pyxsd_schematron_validate",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "document": {"path": "document.xml"},
                },
            )
            assert response.is_error is True
            assert structured(response)["data"]["fault"]["code"] == "invalid_argument"

    anyio.run(scenario)


def test_batch_tool_normalizes_a_model_validation_failure(tmp_path, monkeypatch):
    from tests.mcp.test_server import connected, create_workspace, structured

    from pydantic import BaseModel, ValidationError
    from pyxsd.mcp import tools as tools_module

    class Required(BaseModel):
        value: int

    try:
        Required()
    except ValidationError as exc:
        failure = exc

    def reject(**_):
        raise failure

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            monkeypatch.setattr(tools_module, "SchematronValidateDocumentsRequest", reject)
            response = await client.call_tool(
                "pyxsd_schematron_validate_documents",
                {
                    "workspace_id": workspace,
                    "schema": {"path": "rules.sch"},
                    "documents": [{"path": "document.xml"}],
                },
            )
            assert response.is_error is True
            assert structured(response)["data"]["fault"]["code"] == "invalid_argument"

    anyio.run(scenario)


def test_configured_schema_closure_limit_is_an_operational_fault(tmp_path):
    async def scenario():
        limits = Limits(enforced=True, workers=1, schema_closure_files=1)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {
                    "include.sch": INCLUDE_SCHEMA,
                    "library.sch": INCLUDED_LIBRARY,
                    "document.xml": VALID_DOCUMENT,
                },
            )
            with pytest.raises(ToolError) as raised:
                await validate(
                    service,
                    workspace,
                    schema="include.sch",
                    resources=(FileRef(path="library.sch"),),
                )
            assert raised.value.fault.code == "limit_exceeded"
            assert raised.value.fault.details in (
                {"code": "schema_limit"},
                {
                    "stage": "compile",
                    "budget": "max_resources",
                    "configured": 1,
                    "observed": 2,
                },
            )
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_cancellation_after_svrl_publication_rolls_back(tmp_path, monkeypatch):
    cancelled_on = []

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=64)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            original = outputs.put_bytes

            with anyio.CancelScope() as scope:

                async def cancel_after_svrl(
                    content, *, name, media_type, kind, metadata=None, limit=None
                ):
                    reference = await original(
                        content,
                        name=name,
                        media_type=media_type,
                        kind=kind,
                        metadata=metadata,
                        limit=limit,
                    )
                    cancelled_on.append(name)
                    scope.cancel()
                    return reference

                monkeypatch.setattr(outputs, "put_bytes", cancel_after_svrl)
                await validate(service, workspace, document="invalid.xml")

            assert scope.cancelled_caught is True
            assert cancelled_on == ["report.svrl"]
            references, _next = await outputs.list()
            assert references == []

    anyio.run(scenario)


def test_single_cancellation_during_result_put_rolls_back(tmp_path, monkeypatch):
    committed = anyio.Event()
    release = anyio.Event()

    async def scenario():
        limits = Limits(enforced=True, workers=1, result_bytes=4096)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            original = outputs.put_bytes

            async def slow_result(content, *, name, media_type, kind, metadata=None, limit=None):
                reference = await original(
                    content,
                    name=name,
                    media_type=media_type,
                    kind=kind,
                    metadata=metadata,
                    limit=limit,
                )
                if name == "result.json":
                    committed.set()
                    await release.wait()
                return reference

            monkeypatch.setattr(outputs, "put_bytes", slow_result)

            scope = anyio.CancelScope()

            async def run_validation():
                with scope:
                    await validate(service, workspace, document="invalid.xml")

            async with anyio.create_task_group() as group:
                group.start_soon(run_validation)
                await committed.wait()
                scope.cancel()
                release.set()

            assert scope.cancelled_caught is True
            retained, _next = await outputs.list(limit=None)
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)


@pytest.mark.parametrize("projection", ["native-json", "svrl"])
def test_single_cancellation_during_report_put_rolls_back(tmp_path, monkeypatch, projection):
    committed = anyio.Event()
    release = anyio.Event()

    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            keep = await outputs.put_bytes(
                b"keep", name="keep.txt", media_type="text/plain", kind="test"
            )
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "invalid.xml": INVALID_DOCUMENT},
            )
            original = outputs.put_bytes
            blocked = []

            async def slow_report(content, *, name, media_type, kind, metadata=None, limit=None):
                reference = await original(
                    content,
                    name=name,
                    media_type=media_type,
                    kind=kind,
                    metadata=metadata,
                    limit=limit,
                )
                blocked.append(name)
                committed.set()
                await release.wait()
                return reference

            monkeypatch.setattr(outputs, "put_bytes", slow_report)

            scope = anyio.CancelScope()

            async def run_validation():
                with scope:
                    await validate(
                        service, workspace, document="invalid.xml", projection=projection
                    )

            async with anyio.create_task_group() as group:
                group.start_soon(run_validation)
                await committed.wait()
                scope.cancel()
                release.set()

            assert scope.cancelled_caught is True
            assert blocked == ["report.svrl"]
            retained, _next = await outputs.list(limit=None)
            assert [reference.id for reference in retained] == [keep.id]

    anyio.run(scenario)


def test_batch_cancellation_rolls_back_only_this_batchs_artifacts(tmp_path, monkeypatch):
    async def scenario():
        async with harness(tmp_path) as (service, inputs, _pool, workspace, outputs):
            keep = await outputs.put_bytes(
                b"keep",
                name="keep.txt",
                media_type="text/plain",
                kind="test",
            )
            await upload(
                inputs,
                workspace,
                {
                    "rules.sch": RULES,
                    "first.xml": VALID_DOCUMENT,
                    "second.xml": INVALID_DOCUMENT,
                },
            )
            from pyxsd.mcp import schematron as module

            original = module._validate_captured
            validated = []

            with anyio.CancelScope() as scope:

                async def validate_then_cancel(
                    service,
                    request,
                    capture,
                    *,
                    name_prefix="report",
                    budget=None,
                    deadline=None,
                ):
                    envelope = await original(
                        service,
                        request,
                        capture,
                        name_prefix=name_prefix,
                        budget=budget,
                        deadline=deadline,
                    )
                    validated.append(request.document.path)
                    scope.cancel()
                    return envelope

                monkeypatch.setattr(module, "_validate_captured", validate_then_cancel)
                await validate_batch(service, workspace, ("first.xml", "second.xml"))

            assert scope.cancelled_caught is True
            assert validated == ["first.xml"]
            references, _next = await outputs.list()
            assert [reference.id for reference in references] == [keep.id]

    anyio.run(scenario)


def test_json_projection_is_not_serialized_after_svrl_overflow(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache

    snapshot_files = {"rules.sch": RULES, "document.xml": VALID_DOCUMENT}
    snapshot = _capture(tmp_path, {name: text.encode() for name, text in snapshot_files.items()})

    class FakeReport:
        def to_svrl(self):
            return "x" * 64

        to_json = mock.Mock(side_effect=AssertionError("native JSON must not be serialized"))

    class FakeSchema:
        def validate(self, *args, **kwargs):
            return FakeReport()

    from pyxsd.mcp import worker_main, workers
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.worker_protocol import SchematronValidateOperation

    monkeypatch.setattr(worker_main, "compile_schematron", lambda *args, **kwargs: FakeSchema())
    operation = SchematronValidateOperation(
        request_id="schematron",
        capture=workers.capture_to_wire(snapshot),
        schema=FileRef(path="rules.sch"),
        document=FileRef(path="document.xml"),
    )
    cache = SchemaCache(Limits(enforced=True, output_bytes=32))
    try:
        with pytest.raises(ToolError) as raised:
            worker_main._execute_schematron(operation, cache)
    finally:
        cache.close()

    assert raised.value.fault.code == "limit_exceeded"
    assert raised.value.fault.details["projection"] == "svrl"
    FakeReport.to_json.assert_not_called()


def test_native_json_overflow_is_typed_and_artifact_free(tmp_path):
    async def scenario():
        limits = Limits(enforced=True, workers=1, output_bytes=512)
        async with harness(tmp_path, limits=limits) as (service, inputs, _pool, workspace, outputs):
            await upload(
                inputs,
                workspace,
                {"rules.sch": RULES, "document.xml": VALID_DOCUMENT},
            )
            with pytest.raises(ToolError) as raised:
                await validate(service, workspace)
            assert raised.value.fault.code == "limit_exceeded"
            assert raised.value.fault.details["projection"] == "native-json"
            assert await outputs.list() == ([], None)

    anyio.run(scenario)


def test_native_validation_budgets_are_derived_and_enforced(tmp_path, monkeypatch):
    from pyxsd.mcp import worker_main

    configured = Limits(
        enforced=True,
        output_bytes=1000,
        message_bytes=10,
        collected_issues=100,
        xml_elements=50,
    )
    derived = worker_main._schematron_validation_limits(configured)
    assert derived.max_outcomes == min(100, 1000 // (512 + 4 * 10)) == 1
    assert derived.max_sequence_items == 50
    assert derived.execution.max_output_bytes == 1000

    unlimited = worker_main._schematron_validation_limits(Limits())
    assert unlimited.max_outcomes is None
    assert unlimited.max_sequence_items is None
    assert unlimited.execution.max_output_bytes is None

    visit_each_schema = (
        f'<schema xmlns="{NS}" queryBinding="xslt2">'
        '<pattern id="p"><rule context="/root" visit-each="1 to 20">'
        '<assert id="a" test="true()"/></rule></pattern></schema>'
    ).encode()
    snapshot = _capture(
        tmp_path / "sequence",
        {"visit.sch": visit_each_schema, "document.xml": b"<root/>"},
    )
    from pyxsd.mcp import workers
    from pyxsd.mcp.cache import SchemaCache
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.worker_protocol import SchematronValidateOperation

    operation = SchematronValidateOperation(
        request_id="schematron",
        capture=workers.capture_to_wire(snapshot),
        schema=FileRef(path="visit.sch"),
        document=FileRef(path="document.xml"),
    )
    cache = SchemaCache(Limits(enforced=True, xml_elements=10))
    try:
        with pytest.raises(ToolError) as raised:
            worker_main._execute_schematron(operation, cache)
    finally:
        cache.close()
    assert raised.value.fault.code == "limit_exceeded"
    assert raised.value.fault.details["budget"] == "max_sequence_items"
