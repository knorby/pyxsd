"""Audit records are structured and free of source payloads."""

import json
import logging

import pytest

pytest.importorskip("mcp")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_server import connected, create_workspace
from tests.mcp.test_xslt_transforms import invoke, sheet

from pyxsd.mcp.audit import AuditLogger


def test_audit_events_include_metrics_and_redaction(caplog):
    events = []
    audit = AuditLogger(metrics=events.append)
    with caplog.at_level(logging.INFO, logger="pyxsd.mcp.audit"):
        audit.emit(
            operation="validate_document",
            status="ok",
            duration=0.25,
            workspace_id="workspace",
            generation=2,
            cache="hit",
            input_digest="a" * 64,
        )
        audit.emit(operation="query_document", status="error", duration=1.0)
    first = json.loads(caplog.records[0].message)
    second = json.loads(caplog.records[1].message)
    assert first["operation"] == "validate_document"
    assert first["workspace"] == "workspace" and first["generation"] == 2
    assert first["cache"] == "hit"
    assert first["input_digest"] == "a" * 64
    assert first["duration_ms"] == 250
    assert "workspace" not in second and "generation" not in second
    assert len(events) == 2 and events[0] == first
    rendered = caplog.text + json.dumps(events)
    for forbidden in (
        "alice@example.test",
        "<root>",
        "secret.xml",
        "access_token",
    ):
        assert forbidden not in rendered


def test_metrics_backend_is_optional_and_cannot_change_verdicts():
    def broken(_event):
        raise RuntimeError("backend credentials must not leak")

    audit = AuditLogger(metrics=broken)
    audit.emit(operation="validate_document", status="ok", duration=0.0)


def test_cache_key_is_opt_in_audit_metadata(caplog):
    events = []
    audit = AuditLogger(metrics=events.append)
    with caplog.at_level(logging.INFO, logger="pyxsd.mcp.audit"):
        audit.emit(
            operation="preview_xslt",
            status="ok",
            duration=0.1,
            cache="bypass",
            cache_key="b" * 64,
        )
        audit.emit(operation="preview_xslt", status="error", duration=0.1)
    first, second = (json.loads(record.message) for record in caplog.records)
    assert first["cache"] == "bypass" and first["cache_key"] == "b" * 64
    assert "cache_key" not in second
    assert events == [first, second]


def test_xslt_clean_worker_event_is_redacted_and_carries_the_cache_key(tmp_path, caplog):
    secret = "top-secret-stylesheet-text"
    parameter = "sensitive-parameter-value"

    async def scenario():
        async with connected(tmp_path, enabled_groups={"workspaces", "execution"}) as (
            client,
            _services,
        ):
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {
                            "path": "main.xsl",
                            "text": sheet(
                                f'<xsl:param name="p"/><xsl:template name="start">'
                                f"<xsl:message>{secret}</xsl:message><out>"
                                '<xsl:value-of select="$p"/></out></xsl:template>'
                            ),
                        }
                    ],
                },
            )
            assert not saved.is_error
            with caplog.at_level(logging.INFO, logger="pyxsd.mcp.audit"):
                err, result = await invoke(
                    client,
                    workspace,
                    recipe={
                        "initial_template": "start",
                        "parameters": {"p": parameter},
                    },
                )
            assert not err, result
            return workspace, result

    workspace, result = anyio.run(scenario)
    records = [record for record in caplog.records if record.name == "pyxsd.mcp.audit"]
    assert len(records) == 1
    event = json.loads(records[0].message)
    assert event["operation"] == "preview_xslt"
    assert event["status"] == "ok"
    assert event["workspace"] == workspace
    assert event["cache"] == "bypass"
    assert len(event["cache_key"]) == 64
    assert event["candidate_digest"] == result["candidate"]["digest"]
    assert set(event) == {
        "timestamp",
        "operation",
        "status",
        "duration_ms",
        "workspace",
        "generation",
        "cache",
        "cache_key",
        "candidate_digest",
    }
    rendered = caplog.text + json.dumps(event)
    for forbidden in (secret, parameter, "main.xsl", str(tmp_path), "/Users/"):
        assert forbidden not in rendered


def test_failed_xslt_clean_worker_event_has_no_candidate_or_payload(tmp_path, caplog):
    secret = "top-secret-malformed-stylesheet"

    async def scenario():
        async with connected(tmp_path, enabled_groups={"workspaces", "execution"}) as (
            client,
            _services,
        ):
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {
                            "path": "main.xsl",
                            "text": sheet(f"<xsl:unknown>{secret}</xsl:unknown>"),
                        }
                    ],
                },
            )
            assert not saved.is_error
            with caplog.at_level(logging.INFO, logger="pyxsd.mcp.audit"):
                err, result = await invoke(
                    client,
                    workspace,
                    recipe={"initial_template": "start"},
                )
            assert err, result
            assert result["fault"]["code"].startswith("xslt_")
            return workspace

    workspace = anyio.run(scenario)
    records = [record for record in caplog.records if record.name == "pyxsd.mcp.audit"]
    assert len(records) == 1
    event = json.loads(records[0].message)
    assert event["operation"] == "preview_xslt"
    assert event["status"] == "error"
    assert event["workspace"] == workspace
    assert "candidate_digest" not in event
    assert len(event["cache_key"]) == 64
    rendered = caplog.text + json.dumps(event)
    for forbidden in (secret, "main.xsl", str(tmp_path), "/Users/"):
        assert forbidden not in rendered
    assert "xsl:unknown" not in rendered
