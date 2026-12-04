"""Limits fail closed at their configured boundaries without historical quotas."""

import json
from typing import get_args

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_exploration import INVALID, XSD, harness, upload
from tests.mcp.test_previews import harness as preview_harness
from tests.mcp.test_xslt_transforms import sheet

from pyxsd.mcp.config import Limits, Settings
from pyxsd.mcp.contracts import FileRef, InlineFile, Page, SchemaRef
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.inputs import SessionInputs
from pyxsd.mcp.previews import PreviewTransformRequest, XsltPreviewRecord
from pyxsd.mcp.services.exploration import ValidateDocumentRequest
from pyxsd.mcp.transforms import normalize_transform


def test_only_disabled_and_trusted_local_execution_are_configurable():
    assert get_args(Settings.model_fields["execution_backend"].annotation) == (
        "disabled",
        "trusted-local",
    )
    for removed in (
        "worker_memory_bytes",
        "worker_pids",
        "artifact_entries",
        "snapshot_revisions",
        "managed_bytes",
    ):
        assert removed not in Limits.model_fields


def test_session_input_count_entry_and_byte_boundaries(tmp_path):
    async def scenario():
        inputs = SessionInputs(
            tmp_path / "scratch", Limits(enforced=True, workspaces=1, workspace_bytes=3)
        )
        workspace = await inputs.create()
        with pytest.raises(ToolError, match="quota_exceeded"):
            await inputs.create()
        await inputs.put_files(workspace.id, [])
        with pytest.raises(ToolError, match="quota_exceeded"):
            await inputs.put_files(workspace.id, [InlineFile(path="a.xml", text="<a/>")])
        await inputs.release(workspace.id)

        entries = SessionInputs(tmp_path / "entries", Limits(enforced=True, input_entries=2))
        workspace = await entries.create()
        with pytest.raises(ToolError, match="quota_exceeded"):
            await entries.put_files(workspace.id, [InlineFile(path="a/b/c.xml", text="")])
        await entries.release(workspace.id)

    anyio.run(scenario)


def test_report_limits_bound_page_size_issue_collection_and_suppression(tmp_path):
    async def scenario():
        limits = Limits(enforced=True, workers=1, page_items=1, collected_issues=2)
        async with harness(tmp_path, limits) as (
            service,
            inputs,
            _pool,
            workspace,
        ):
            await upload(inputs, workspace, {"schema.xsd": XSD, "invalid.xml": INVALID})
            result = await service.validate_document(
                ValidateDocumentRequest(
                    workspace_id=workspace,
                    document=FileRef(path="invalid.xml"),
                    schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                    page=Page(limit=1),
                ),
            )
            assert result.page.returned == 1
            assert result.page.total == 4
            assert result.page.truncated is True
            report = result.data["report"]
            assert len(report["issues"]) == 1
            assert report["suppressed_count"] == 2
            assert report["counts"] == {"error": 4, "warning": 0}
            with pytest.raises(ToolError, match="invalid_argument"):
                await service.validate_document(
                    ValidateDocumentRequest(
                        workspace_id=workspace,
                        document=FileRef(path="invalid.xml"),
                        schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                        page=Page(limit=2),
                    ),
                )

    anyio.run(scenario)


async def _xslt_preview(service, workspace, style, **options):
    await service.inputs.put_files(workspace, [InlineFile(path="main.xsl", text=style)])
    spec = normalize_transform(
        {"kind": "xslt", "stylesheet": {"path": "main.xsl"}, **options.pop("recipe", {})},
        service.limits,
    )
    request = PreviewTransformRequest(workspace_id=workspace, transform=spec, **options)
    return await service.preview(workspace, request)


async def _xslt_record(service, workspace, style, **options):
    envelope = await _xslt_preview(service, workspace, style, **options)
    data = envelope.data
    # These limit tests deliberately spill; the record lives behind the summary.
    _ = data["summary"]
    reference = next(artifact for artifact in envelope.artifacts if artifact.kind == "result")
    retained = await service.outputs.read(reference.id, offset=0, length=reference.size)
    return XsltPreviewRecord.model_validate(json.loads(retained)["data"])


def test_xslt_derived_artifacts_are_bounded_by_result_bytes(tmp_path):
    limits = Limits(enforced=True, workers=1, output_bytes=8192, result_bytes=2048, page_items=50)
    markup = "<root>" + "<i>x</i>" * 300 + "</root>"
    style = sheet(
        '<xsl:output omit-xml-declaration="yes" indent="no"/>'
        f'<xsl:template match="/">{markup}</xsl:template>'
    )

    async def scenario():
        async with preview_harness(tmp_path, backend="disabled", limits=limits) as (
            service,
            workspace,
        ):
            record = await _xslt_record(
                service,
                workspace,
                style,
                document=FileRef(path="document.xml"),
            )
            candidate = await service.outputs.read(record.candidate.id, offset=0, length=8192)
            assert candidate == markup.encode()
            assert record.candidate.size == len(candidate)
            for reference in (record.report, record.diff, record.structural_diff):
                assert reference is not None
                assert reference.size <= limits.result_bytes
                retained = await service.outputs.read(
                    reference.id, offset=0, length=limits.result_bytes
                )
                assert len(retained) == reference.size
            diff = await service.outputs.read(record.diff.id, offset=0, length=limits.result_bytes)
            assert diff.endswith(b"\n[preview diff truncated]\n")
            structural = json.loads(
                await service.outputs.read(
                    record.structural_diff.id, offset=0, length=limits.result_bytes
                )
            )
            assert structural["available"] is True
            assert structural["total"] > len(structural["changes"])
            assert structural["truncated"] is True
            report = json.loads(
                await service.outputs.read(record.report.id, offset=0, length=limits.result_bytes)
            )
            assert report == {"source": None, "target": None}

    anyio.run(scenario)


def test_xslt_unrepresentable_sidecar_faults_without_artifacts(tmp_path):
    limits = Limits(enforced=True, workers=1, output_bytes=4096, result_bytes=2)
    style = sheet('<xsl:template name="start"><out/></xsl:template>')

    async def scenario():
        async with preview_harness(tmp_path, backend="disabled", limits=limits) as (
            service,
            workspace,
        ):
            with pytest.raises(ToolError, match="ipc_limit"):
                await _xslt_preview(service, workspace, style, recipe={"initial_template": "start"})
            assert await service.outputs.list() == ([], None)

    anyio.run(scenario)


def test_xslt_diff_truncation_keeps_the_configured_byte_bound():
    from pyxsd.mcp.previews import _DIFF_TRUNCATED, _truncate_diff

    assert _truncate_diff(b"short", None) == b"short"
    assert _truncate_diff(b"short", 8) == b"short"
    assert _truncate_diff(b"x" * 100, 4) == _DIFF_TRUNCATED[:4]
    bounded = _truncate_diff(b"x" * 100, 32)
    assert bounded.endswith(_DIFF_TRUNCATED)
    assert len(bounded) == 32


def test_xslt_sidecar_budget_marks_relaxng_diagnostics_incomplete(tmp_path):
    xsd = (
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="root"><xs:complexType><xs:sequence>'
        '<xs:element name="i" type="xs:int" maxOccurs="unbounded"/>'
        "</xs:sequence></xs:complexType></xs:element></xs:schema>"
    )
    rng = (
        '<element xmlns="http://relaxng.org/ns/structure/1.0" name="root">'
        '<oneOrMore><element name="i">'
        '<data type="integer" '
        'datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"/>'
        "</element></oneOrMore></element>"
    )
    style = sheet(
        '<xsl:output omit-xml-declaration="yes" indent="no"/>'
        '<xsl:template name="start"><root>'
        + "".join(f"<i>bad-{index}</i>" for index in range(12))
        + "</root></xsl:template>"
    )

    async def scenario():
        limits = Limits(
            enforced=True,
            workers=1,
            output_bytes=4096,
            result_bytes=1600,
            page_items=50,
        )
        for format, schema, marked in (
            ("xsd", xsd, False),
            ("relax-ng", rng, True),
        ):
            async with preview_harness(tmp_path / format, backend="disabled", limits=limits) as (
                service,
                workspace,
            ):
                await service.inputs.put_files(
                    workspace, [InlineFile(path="schema.xml", text=schema)]
                )
                record = await _xslt_record(
                    service,
                    workspace,
                    style,
                    target_schema=SchemaRef(format=format, source=FileRef(path="schema.xml")),
                    recipe={"initial_template": "start"},
                )
                report = json.loads(
                    await service.outputs.read(
                        record.report.id, offset=0, length=limits.result_bytes
                    )
                )
                target = report["target"]
                assert target["counts"]["error"] == 12
                assert len(target["issues"]) < 12
                assert target["suppressed_count"] == 12 - len(target["issues"])
                assert ("diagnostics_complete" in target) is marked
                assert target.get("diagnostics_complete") is (False if marked else None)

    anyio.run(scenario)


def test_xslt_secondary_count_and_uri_length_use_existing_budgets(tmp_path):
    style = sheet(
        '<xsl:template name="start">'
        '<xsl:result-document href="https://results.invalid/a.txt" method="text">a</xsl:result-document>'
        '<xsl:result-document href="https://results.invalid/b.txt" method="text">b</xsl:result-document>'
        '<xsl:result-document href="https://results.invalid/c.txt" method="text">c</xsl:result-document>'
        "</xsl:template>"
    )

    async def scenario():
        limits = Limits(enforced=True, workers=1, page_items=2)
        async with preview_harness(tmp_path / "count", backend="disabled", limits=limits) as (
            service,
            workspace,
        ):
            with pytest.raises(ToolError, match="limit_exceeded") as raised:
                await _xslt_preview(service, workspace, style, recipe={"initial_template": "start"})
            assert raised.value.fault.details == {
                "budget": "page_items",
                "configured": 2,
                "observed": 3,
            }
            assert await service.outputs.list() == ([], None)

        long_limits = Limits(enforced=True, workers=1, path_bytes=64)
        async with preview_harness(tmp_path / "uri", backend="disabled", limits=long_limits) as (
            service,
            workspace,
        ):
            with pytest.raises(ToolError, match="limit_exceeded") as raised:
                await _xslt_preview(
                    service,
                    workspace,
                    sheet(
                        '<xsl:template name="start">'
                        '<xsl:result-document href="https://results.invalid/'
                        + "x"
                        * 80
                        + '" method="text">a</xsl:result-document>'
                        "</xsl:template>"
                    ),
                    recipe={"initial_template": "start"},
                )
            assert raised.value.fault.details["budget"] == "path_bytes"
            assert raised.value.fault.details["configured"] == 64
            assert await service.outputs.list() == ([], None)

    anyio.run(scenario)
