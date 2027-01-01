import anyio
import pytest
from tests.mcp.test_pipeline_tools import _FakePool
from tests.mcp.test_server import connected, create_workspace, structured


def test_xinclude_tools_use_clean_role_when_execution_disabled(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            assert services.settings.execution_backend == "disabled"
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {
                            "path": "book",
                            "text": '<book xmlns:xi="http://www.w3.org/2001/XInclude"><xi:include href="chapter"/></book>',
                        },
                        {"path": "chapter", "text": "<chapter/>"},
                    ],
                },
            )
            assert not saved.is_error
            request = {"workspace_id": workspace, "document": {"path": "book"}, "version": "1.1"}
            observed = await client.call_tool("pyxsd_xinclude_inspect", request)
            assert not observed.is_error, observed
            assert structured(observed)["data"]["sites"][0]["href"] == "chapter"
            assert not structured(observed).get("artifacts")
            composed = await client.call_tool("pyxsd_xinclude_compose", request)
            assert not composed.is_error, composed
            assert structured(composed)["artifacts"][0]["media_type"] == "application/xml"

    anyio.run(scenario)


def test_mcp_explains_second_copy_with_python_parity(tmp_path):
    from hashlib import sha256

    async def scenario():
        async with connected(tmp_path) as (client, _):
            workspace = await create_workspace(client)
            schema = """<element xmlns="http://relaxng.org/ns/structure/1.0" name="book"
             datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes">
             <oneOrMore><element name="chapter"><optional><attribute name="base" ns="http://www.w3.org/XML/1998/namespace"/></optional>
             <element name="count"><data type="integer"/></element></element></oneOrMore></element>"""
            book = '<book xmlns:xi="http://www.w3.org/2001/XInclude"><xi:include href="chapter"/><xi:include href="chapter"/></book>'
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "grammar", "text": schema},
                        {"path": "book", "text": book},
                        {"path": "chapter", "text": "<chapter><count>bad</count></chapter>"},
                    ],
                },
            )
            assert not saved.is_error
            request = {
                "workspace_id": workspace,
                "document": {"path": "book"},
                "version": "1.1",
                "schema_ref": {"source": {"path": "grammar"}, "format": "relax-ng"},
                "page": {"limit": 1},
            }
            first = await client.call_tool("pyxsd_xinclude_compose", request)
            assert not first.is_error, first
            envelope = structured(first)
            assert not envelope["data"]["valid"]
            first_issue = envelope["data"]["report"]["issues"][0]
            request["page"]["cursor"] = envelope["page"]["next_cursor"]
            second = await client.call_tool("pyxsd_xinclude_compose", request)
            assert not second.is_error, second
            issue = structured(second)["data"]["report"]["issues"][0]
            assert issue["code"] == "invalid-scalar"
            assert issue["origin"]["source_location"] == first_issue["origin"]["source_location"]
            assert issue["origin"]["source_location"]["source"] == "chapter"
            assert (
                issue["origin"]["source_location"]["digest"]
                == sha256(b"<chapter><count>bad</count></chapter>").hexdigest()
            )
            assert issue["origin"]["chain"][0]["path"][-1]["index"] == 2
            assert len(envelope["artifacts"]) == 2

    anyio.run(scenario)


def test_mcp_result_budget_limits_page_transport_not_retained_report(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    from pyxsd.mcp.config import Limits

    async def scenario():
        limits = Limits(enforced=True, result_bytes=8_192, output_bytes=128_000)
        async with connected(tmp_path, limits=limits) as (client, services):
            workspace = await create_workspace(client)
            independent_issues = 32
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {
                            "path": "book",
                            "text": "<r>" + "<n>bad</n>" * independent_issues + "</r>",
                        },
                        {
                            "path": "grammar",
                            "text": '<element xmlns="http://relaxng.org/ns/structure/1.0" name="r" '
                            'datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes">'
                            '<oneOrMore><element name="n"><data type="integer"/></element>'
                            "</oneOrMore></element>",
                        },
                    ],
                },
            )
            assert not saved.is_error

            run = services.exploration.pool.run

            async def check_transport(message, *, deadline):
                reply = await run(message, deadline=deadline)
                assert len(json.dumps(reply.result)) < limits.result_bytes
                return reply

            monkeypatch.setattr(services.exploration.pool, "run", check_transport)
            result = await client.call_tool(
                "pyxsd_xinclude_compose",
                {
                    "workspace_id": workspace,
                    "document": {"path": "book"},
                    "version": "1.1",
                    "schema_ref": {"source": {"path": "grammar"}, "format": "relax-ng"},
                    "page": {"limit": 1},
                },
            )
            assert not result.is_error, result
            envelope = structured(result)
            assert len(envelope["data"]["report"]["issues"]) == 1
            report = next(a for a in envelope["artifacts"] if a["kind"] == "report")
            assert report["size"] > limits.result_bytes
            retained = json.loads(Path(report["path"]).read_bytes())
            assert len(retained["issues"]) == independent_issues
            assert retained["issues"][0] == envelope["data"]["report"]["issues"][0]

    anyio.run(scenario)


def test_mcp_inspection_redacts_negotiated_uri_and_never_opens_it(tmp_path):
    async def scenario():
        async with connected(tmp_path) as (client, _):
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {
                            "path": "book",
                            "text": '<book xmlns:xi="http://www.w3.org/2001/XInclude">'
                            '<xi:include href="https://user:password@example.test/doc?secret=opaque"/>'
                            '<xi:include href="https://[invalid"/><xi:include xpointer="part"/></book>',
                        }
                    ],
                },
            )
            assert not saved.is_error
            observed = await client.call_tool(
                "pyxsd_xinclude_inspect",
                {"workspace_id": workspace, "document": {"path": "book"}, "version": "1.1"},
            )
            assert not observed.is_error, observed
            assert [site["href"] for site in structured(observed)["data"]["sites"]] == [
                "https://example.test/doc",
                None,
                None,
            ]

    anyio.run(scenario)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ('<xi:include href="missing"/>', "resource-unavailable"),
        ('<xi:include href="../outside"/>', "resource-unavailable"),
        ('<xi:include href="https://example.test/never"/>', "resource-unavailable"),
        ('<xi:include href="."/>', "resource-unavailable"),
        ('<xi:include href="missing#"/>', "href-fragment"),
    ],
)
def test_mcp_composition_faults_do_not_publish_artifacts(tmp_path, body, reason):
    async def scenario():
        async with connected(tmp_path) as (client, _):
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {
                            "path": "book",
                            "text": f'<book xmlns:xi="http://www.w3.org/2001/XInclude">{body}</book>',
                        }
                    ],
                },
            )
            assert not saved.is_error
            result = await client.call_tool(
                "pyxsd_xinclude_compose",
                {"workspace_id": workspace, "document": {"path": "book"}, "version": "1.1"},
            )
            assert result.is_error, result
            assert structured(result)["data"]["fault"]["details"]["reason"] == reason
            assert not structured(result).get("artifacts")

    anyio.run(scenario)


@pytest.mark.parametrize(
    "grammar",
    [
        '<element xmlns="http://relaxng.org/ns/structure/1.0" name="r"><empty/></element>',
        "<malformed>",
    ],
)
def test_mcp_binding_publishes_xml_only_for_valid_schema(tmp_path, grammar):
    async def scenario():
        async with connected(tmp_path) as (client, _):
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "book", "text": "<r/>"},
                        {"path": "grammar", "text": grammar},
                    ],
                },
            )
            assert not saved.is_error
            result = await client.call_tool(
                "pyxsd_xinclude_compose",
                {
                    "workspace_id": workspace,
                    "document": {"path": "book"},
                    "version": "1.1",
                    "schema_ref": {"source": {"path": "grammar"}, "format": "relax-ng"},
                },
            )
            envelope = structured(result)
            if grammar == "<malformed>":
                assert result.is_error
                assert envelope["data"]["fault"]["code"] == "invalid_schema"
                assert not envelope.get("artifacts")
            else:
                assert not result.is_error
                assert envelope["data"]["valid"] is True
                assert envelope["data"]["report"] is None
                assert len(envelope["artifacts"]) == 1

    anyio.run(scenario)


@pytest.mark.parametrize(
    ("reply", "has_outputs"), [([], True), ({"attempt_count": 0}, True), ({}, False)]
)
def test_mcp_rejects_unpublishable_composition_result(tmp_path, monkeypatch, reply, has_outputs):
    async def scenario():
        async with connected(tmp_path) as (client, services):
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {"workspace_id": workspace, "files": [{"path": "book", "text": "<r/>"}]},
            )
            assert not saved.is_error
            with monkeypatch.context() as patch:
                patch.setattr(services.exploration, "pool", _FakePool(reply))
                if not has_outputs:
                    patch.setattr(services.exploration, "outputs", None)
                response = await client.call_tool(
                    "pyxsd_xinclude_compose",
                    {"workspace_id": workspace, "document": {"path": "book"}, "version": "1.1"},
                )
            envelope = structured(response)
            assert response.is_error
            assert envelope["data"]["fault"]["code"] == "ipc_protocol"
            assert not envelope.get("artifacts")

    anyio.run(scenario)


def test_worker_rejects_over_budget_input_before_composing(tmp_path):
    from hashlib import sha256

    from pyxsd import __version__
    from pyxsd.mcp.cache import SchemaCache
    from pyxsd.mcp.captures import CaptureFile, InputCapture
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.errors import ToolError
    from pyxsd.mcp.worker_protocol import XIncludeOperation
    from pyxsd.mcp.workers import capture_to_wire
    from pyxsd.mcp.xinclude import execute_xinclude

    content = b"<book/>"
    (tmp_path / "book").write_bytes(content)
    capture = InputCapture(
        "workspace", 1, tmp_path, (CaptureFile("book", sha256(content).hexdigest(), len(content)),)
    )
    operation = XIncludeOperation(
        request_id="test",
        capture=capture_to_wire(capture),
        action="compose",
        version="1.1",
        document=FileRef(path="book"),
        output_directory=str(tmp_path),
    )
    with pytest.raises(ToolError) as caught:
        execute_xinclude(
            operation, SchemaCache(Limits(enforced=True, xml_file_bytes=4)), __version__
        )
    assert caught.value.fault.code == "limit_exceeded"


def test_origin_projection_distinguishes_absent_location_and_absent_origin():
    from pyxsd.locations import IssueLocation, PathStep
    from pyxsd.mcp.xinclude import _origin
    from pyxsd.xdm.nodes import XdmDocument
    from pyxsd.xinclude import OccurrenceOrigin

    node = XdmDocument.parse(b"<book/>").root_element
    location = IssueLocation("chapter.xml", (PathStep("chapter", 2),))
    origin = OccurrenceOrigin(node, None, None, None, None, None, None, (location,), None, None)
    assert _origin(None) is None
    assert _origin(origin) == {
        "source_location": None,
        "chain": [
            {"source": "chapter.xml", "path": [{"name": "chapter", "index": 2}], "attribute": None}
        ],
        "generated": None,
    }
    sourceless = IssueLocation(None, (PathStep("book", 1),))
    origin = OccurrenceOrigin(
        node, None, sourceless, None, None, None, None, (location,), None, None
    )
    assert _origin(origin, {})["source_location"]["source"] is None


def test_report_staging_enforces_output_limit_before_writing_more(tmp_path):
    from pyxsd.mcp.errors import ToolError
    from pyxsd.mcp.xinclude import _stage_report

    with pytest.raises(ToolError) as caught:
        _stage_report(str(tmp_path), {"issues": ["diagnostic"]}, 2)
    assert caught.value.fault.code == "output_limit"
    assert (tmp_path / "report.json").stat().st_size <= 2
