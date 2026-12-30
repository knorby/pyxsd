"""Persistent outputs are listed, read and deleted without a workspace."""

import base64

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")

import anyio
from tests.mcp.test_server import connected, create_workspace, structured, upload

from pyxsd.mcp.errors import ToolError


def test_artifact_tools_list_read_delete_and_paginate(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            first = await services.outputs.put_bytes(
                b"alpha", name="alpha.txt", media_type="text/plain", kind="result"
            )
            second = await services.outputs.put_bytes(
                b"beta", name="beta.txt", media_type="text/plain", kind="result"
            )
            listed = structured(await client.call_tool("pyxsd_list_artifacts", {"limit": 1}))
            assert [item["id"] for item in listed["data"]["artifacts"]] == [first.id]
            cursor = listed["page"]["next_cursor"]
            assert cursor
            assert "next_cursor" not in listed["data"]
            rest = structured(
                await client.call_tool("pyxsd_list_artifacts", {"limit": 1, "cursor": cursor})
            )
            assert [item["id"] for item in rest["data"]["artifacts"]] == [second.id]
            assert rest["page"]["next_cursor"] is None
            with pytest.raises(ToolError, match="invalid_cursor"):
                from pyxsd.mcp.tools import _decode_after

                _decode_after("")
            with pytest.raises(ToolError, match="invalid_cursor"):
                from pyxsd.mcp.tools import _decode_after

                _decode_after("!")
            with pytest.raises(ToolError, match="invalid_cursor"):
                from pyxsd.mcp.tools import _decode_after

                _decode_after("e30")

            read = structured(
                await client.call_tool(
                    "pyxsd_read_artifact", {"artifact_id": first.id, "length": 5}
                )
            )
            assert base64.b64decode(read["data"]["data"]) == b"alpha"
            assert read["data"]["path"].endswith("alpha.txt")
            removed = structured(
                await client.call_tool("pyxsd_delete_artifact", {"artifact_id": first.id})
            )
            assert removed["data"]["deleted"] == first.id
            again = structured(
                await client.call_tool("pyxsd_delete_artifact", {"artifact_id": first.id})
            )
            assert again["data"]["deleted"] == first.id
            failed = await client.call_tool("pyxsd_read_artifact", {"artifact_id": first.id})
            assert failed.is_error is True

    anyio.run(scenario)


def test_artifact_listing_is_unlimited_when_limits_are_disabled(tmp_path):
    from pyxsd.mcp.config import Limits

    async def scenario():
        async with connected(tmp_path, limits=Limits()) as (client, services):
            for index in range(51):
                await services.outputs.put_bytes(
                    str(index).encode(),
                    name=f"{index}.txt",
                    media_type="text/plain",
                    kind="result",
                )
            listed = structured(await client.call_tool("pyxsd_list_artifacts", {}))
            assert listed["page"]["returned"] == 51
            assert listed["page"]["next_cursor"] is None
            assert len(listed["data"]["artifacts"]) == 51

    anyio.run(scenario)


def test_artifact_listing_uses_the_configured_page_default(tmp_path):
    from pyxsd.mcp.config import Limits

    async def scenario():
        async with connected(tmp_path, limits=Limits(enforced=True, page_items=1)) as (
            client,
            services,
        ):
            for index in range(2):
                await services.outputs.put_bytes(
                    str(index).encode(),
                    name=f"{index}.txt",
                    media_type="text/plain",
                    kind="result",
                )
            listed = structured(await client.call_tool("pyxsd_list_artifacts", {}))
            assert listed["page"]["returned"] == 1
            assert listed["page"]["truncated"] is True

    anyio.run(scenario)


def test_artifact_read_verifies_content_once(tmp_path, monkeypatch):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            reference = await services.outputs.put_bytes(
                b"alpha", name="alpha.txt", media_type="text/plain", kind="result"
            )
            calls = 0
            original = services.outputs._verified

            def counted(row, descriptor, *, offset, length):
                nonlocal calls
                calls += 1
                return original(row, descriptor, offset=offset, length=length)

            monkeypatch.setattr(services.outputs, "_verified", counted)
            response = structured(
                await client.call_tool(
                    "pyxsd_read_artifact", {"artifact_id": reference.id, "length": 5}
                )
            )
            assert base64.b64decode(response["data"]["data"]) == b"alpha"
            assert calls == 1

    anyio.run(scenario)


def test_artifact_validation_errors_are_structured(tmp_path):
    from pyxsd.mcp.config import Limits

    async def scenario():
        async with connected(tmp_path, limits=Limits(enforced=True)) as (client, _services):
            workspace = await create_workspace(client)
            await upload(client, workspace)
            invalid_cursor = await client.call_tool(
                "pyxsd_list_artifacts", {"limit": 50, "cursor": "not base64!"}
            )
            assert invalid_cursor.is_error is True
            assert structured(invalid_cursor)["data"]["fault"]["code"] == "invalid_cursor"
            invalid_limit = await client.call_tool("pyxsd_list_artifacts", {"limit": 51})
            assert invalid_limit.is_error is True
            assert structured(invalid_limit)["data"]["fault"]["code"] == "invalid_argument"

    anyio.run(scenario)


def test_read_artifact_without_length_reads_through_eof_when_limits_disabled(tmp_path):
    from pyxsd.mcp.config import Limits

    async def scenario():
        async with connected(tmp_path, limits=Limits()) as (client, services):
            reference = await services.outputs.put_bytes(
                b"whole-artifact",
                name="whole.bin",
                media_type="application/octet-stream",
                kind="result",
            )
            result = await client.call_tool("pyxsd_read_artifact", {"artifact_id": reference.id})
            data = structured(result)["data"]
            assert base64.b64decode(data["data"]) == b"whole-artifact"
            assert data["length"] == len(b"whole-artifact")

    anyio.run(scenario)


def test_read_artifact_never_spills_and_fails_with_response_limit(tmp_path):
    from pyxsd.mcp.config import Limits

    async def scenario():
        async with connected(tmp_path, limits=Limits(enforced=True, result_bytes=4 * 2**10)) as (
            client,
            services,
        ):
            reference = await services.outputs.put_bytes(
                b"g" * 8192, name="big.bin", media_type="application/octet-stream", kind="result"
            )
            # A range that fits the budget returns bytes without spilling.
            fitted = structured(
                await client.call_tool(
                    "pyxsd_read_artifact", {"artifact_id": reference.id, "length": 640}
                )
            )
            assert base64.b64decode(fitted["data"]["data"]) == b"g" * 640
            before, _ = await services.outputs.list()
            assert len(before) == 1
            # An oversized range faults instead of spilling into another artifact.
            rejected = structured(
                await client.call_tool(
                    "pyxsd_read_artifact", {"artifact_id": reference.id, "length": 8192}
                )
            )
            assert rejected["status"] == "error"
            assert rejected["data"]["fault"]["code"] == "response_limit"
            after, _ = await services.outputs.list()
            assert [ref.id for ref in after] == [reference.id]

    anyio.run(scenario)


def test_artifact_range_length_reports_clamping(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            reference = await services.outputs.put_bytes(
                b"r" * 8192, name="range.bin", media_type="application/octet-stream", kind="result"
            )
            result = structured(
                await client.call_tool(
                    "pyxsd_read_artifact",
                    {"artifact_id": reference.id, "offset": 0, "length": 8193},
                )
            )
            assert result["data"]["length"] == 8192
            assert result["data"]["size"] == 8192
            assert base64.b64decode(result["data"]["data"]) == b"r" * 8192

    anyio.run(scenario)


def test_output_store_artifact_byte_limit_can_be_overridden_for_derived_results(tmp_path):
    from pyxsd.mcp.config import Limits

    async def scenario():
        async with connected(tmp_path, limits=Limits(enforced=True, output_bytes=8)) as (
            _client,
            services,
        ):
            with pytest.raises(ToolError, match="quota_exceeded"):
                await services.outputs.put_bytes(
                    b"0123456789", name="large.bin", media_type="text/plain", kind="result"
                )
            with pytest.raises(ToolError, match="quota_exceeded"):
                await services.outputs.put_bytes(
                    b"0123",
                    name="large.bin",
                    media_type="text/plain",
                    kind="result",
                    limit=3,
                )
            retained = await services.outputs.put_bytes(
                b"0123456789",
                name="derived.bin",
                media_type="text/plain",
                kind="result",
                limit=10,
            )
            assert retained.size == 10
            unlimited = await services.outputs.put_bytes(
                b"", name="empty.bin", media_type="text/plain", kind="result"
            )
            assert unlimited.size == 0

    anyio.run(scenario)


def test_xslt_secondary_artifacts_are_counted_and_path_safe(tmp_path):
    from tests.mcp.test_xslt_transforms import invoke, sheet

    from pyxsd.mcp.config import Limits

    host = tmp_path / "host" / "escaped.txt"

    async def scenario():
        async with connected(
            tmp_path,
            enabled_groups={"workspaces", "execution"},
            limits=Limits(enforced=True, output_bytes=1024, result_bytes=24 * 2**10, page_items=10),
        ) as (client, services):
            workspace = await create_workspace(client)
            style = sheet(
                '<xsl:template name="start">'
                f'<xsl:result-document href="file://{host}" method="text">host</xsl:result-document>'
                '<xsl:result-document href="https://results.invalid/a.xml"><a/></xsl:result-document>'
                '<xsl:result-document href="https://results.invalid/b.txt" method="text">beta</xsl:result-document>'
                "<out/>"
                "</xsl:template>"
            )
            put = await client.call_tool(
                "pyxsd_put_files",
                {"workspace_id": workspace, "files": [{"path": "main.xsl", "text": style}]},
            )
            assert not put.is_error
            err, data = await invoke(client, workspace, recipe={"initial_template": "start"})
            assert not err, data
            assert len(data["xslt"]["secondary"]) == 3
            entries, cursor = await services.outputs.list()
            assert cursor is None
            assert len(entries) == 5
            assert sorted(entry.kind for entry in entries) == [
                "preview-candidate",
                "preview-report",
                "preview-secondary",
                "preview-secondary",
                "preview-secondary",
            ]
            artifact_root = services.outputs.storage.artifacts.resolve()
            for entry in entries:
                assert entry.path.resolve().is_relative_to(artifact_root)
                assert entry.size <= 24 * 2**10
                assert host.name not in entry.path.parts
            assert not host.exists()

    anyio.run(scenario)


def test_spilled_list_keeps_cursor_in_envelope_page(tmp_path):
    from pyxsd.mcp.config import Limits

    async def scenario():
        async with connected(tmp_path, limits=Limits(enforced=True, result_bytes=3 * 2**10)) as (
            client,
            services,
        ):
            first_page_size = 10
            refs = [
                await services.outputs.put_bytes(
                    str(index).encode(),
                    name=f"{index}.txt",
                    media_type="text/plain",
                    kind="result",
                )
                for index in range(first_page_size + 1)
            ]
            # Overflow the first page even with short paths, while leaving room
            # for two entries whose paths include a pytest worker directory.
            first = structured(
                await client.call_tool("pyxsd_list_artifacts", {"limit": first_page_size})
            )
            assert "summary" in first["data"]
            assert "next_cursor" not in first["data"]
            cursor = first["page"]["next_cursor"]
            assert cursor
            assert first["page"]["returned"] == first_page_size
            assert first["page"]["truncated"] is True
            second = structured(
                await client.call_tool("pyxsd_list_artifacts", {"limit": 2, "cursor": cursor})
            )
            # The spill result itself is also a retained artifact and follows
            # the last original entry on the second page.
            assert second["data"]["artifacts"][0]["id"] == refs[-1].id
            assert len(second["data"]["artifacts"]) == 2
            assert second["page"]["next_cursor"] is None
            assert "next_cursor" not in second["data"]

    anyio.run(scenario)
