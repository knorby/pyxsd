"""The Schematron capability page is indexed, truthful, and executable.

The page is the user-facing reference for the standalone core.  These tests
execute every Python snippet, require the documented support and exclusion
claims, and reject framing that describes the processor as an XSLT stylesheet
generator or a browser XSLT replacement.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from unittest.mock import DEFAULT, AsyncMock

import pytest
from tests.test_xslt_docs import (
    assert_artifacts,
    examples,
    read_artifact,
    run_cli,
    run_python,
    snapshot,
    upload_files,
    watch_network,
)

from pyxsd.schematron import compile as compile_schematron

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
PAGE = DOCS / "schematron.md"
REGISTRY = ROOT / "tests" / "schematron" / "dispositions-2025.toml"
DOC_REF = re.compile(r"\{doc\}`([^`]+)`")
WORKFLOW_FIXTURES = REGISTRY.parent / "fixtures/docs"
PYTHON_CASES = {
    "sch-quick-start": (False, ["positive-total"], None),
    "sch-dynamic-phase": (False, ["positive", "positive", "zero-line"], "checked"),
    "sch-captured-document": (False, ["positive-total"], None),
}
CLI_CASE = "sch-cli-verdicts"
MCP_CASES = ("sch-mcp-single", "sch-mcp-batch")

QUERY_BINDINGS = ("xslt", "xslt2", "xslt3")
UNSUPPORTED_BINDINGS = (
    "xpath",
    "xpath2",
    "xpath3",
    "xquery",
    "xquery3",
    "xquery30",
    "xquery31",
    "stx",
    "exslt",
)
SUPPORTED_2025 = (
    "sch:group",
    "sch:rules",
    "sch:phase/@when",
    "sch:phase/@from",
    "sch:rule/@visit-each",
    "sch:library",
)


def page_text() -> str:
    """Return the capability page source, which must exist."""
    assert PAGE.is_file(), "docs/schematron.md must describe the Schematron core"
    return PAGE.read_text(encoding="utf-8")


def test_schematron_example_inventory() -> None:
    assert {name: lang for name, (lang, _) in examples("sch").items()} == {
        **dict.fromkeys(PYTHON_CASES, "python"),
        CLI_CASE: "bash",
        **dict.fromkeys(MCP_CASES, "json"),
    }
    assert page_text().count("\n```python\n") == len(PYTHON_CASES)


@pytest.mark.parametrize("page", ["validation.md", "why-pyxsd.md"])
def test_validation_surfaces_name_schematron(page: str) -> None:
    text = " ".join((DOCS / page).read_text(encoding="utf-8").split())
    for phrase in (
        "standalone ISO/IEC 19757-3:2025 Schematron",
        "{doc}`schematron`",
        "`pyxsd schematron`",
        "`pyxsd_schematron_validate`",
        "`pyxsd_schematron_validate_documents`",
    ):
        assert phrase in text


@pytest.mark.parametrize("page", ["xslt.md", "schematron.md", "cli.md", "mcp.md", "supported.md"])
def test_dedicated_entry_points_are_not_described_as_absent(page: str) -> None:
    text = " ".join((DOCS / page).read_text(encoding="utf-8").lower().split())
    assert not re.search(
        r"(?:no|without) (?:dedicated |native )?(?:xslt |schematron )?"
        r"(?:cli|mcp)(?: or (?:cli|mcp))? (?:support|entry point|command|tool|claim)",
        text,
    )
    assert "fully conforms" not in text


def test_page_is_indexed_and_support_matrix_names_it() -> None:
    index = (DOCS / "index.md").read_text(encoding="utf-8")
    toctrees = re.findall(r"```\{toctree\}\n(.*?)```", index, re.S)
    assert any("schematron" in block.split() for block in toctrees)

    supported = " ".join((DOCS / "supported.md").read_text(encoding="utf-8").split())
    assert "## Schematron" in supported
    for phrase in (
        "standalone ISO/IEC 19757-3:2025 Schematron",
        "SVRL",
        "JSON",
        "CLI",
        "MCP",
        "{doc}`schematron`",
        "standalone/embedded and certification boundaries",
    ):
        assert phrase in supported, phrase
    reference = " ".join(page_text().split())
    for phrase in ("`xslt` (default", "`xslt2`", "`xslt3`", "local-only", "Embedded Schematron"):
        assert phrase in reference, phrase


def test_page_documents_the_complete_core_contract() -> None:
    flat = " ".join(page_text().split())
    for phrase in (
        "compile",
        "validate",
        "capture_xdm=True",
        "XdmDocument",
        "XdmNode",
        "Document",
        "XdmInputError",
        "failed_assert",
        "successful_report",
        "is_valid",
        "schematron-failed-assert",
        "schematron-successful-report",
        "to_svrl()",
        "to_json()",
        "to_validation_report()",
        "#DEFAULT",
        "#ALL",
        "defaultPhase",
        'stage="phase"',
        "resource_policy",
        "RemoteResourcePolicy",
        "pattern/@documents",
        "document()",
        "doc()",
        "local-only",
        "max_resources",
        "max_expanded_elements",
        "max_expressions",
        "max_outcomes",
        "SchematronLimitError",
        "partial report",
        "distinct documents",
        "fresh session",
    ):
        assert phrase in flat, phrase


def test_page_states_successful_reports_do_not_invalidate_or_raise() -> None:
    flat = " ".join(page_text().split())
    assert "successful reports never invalidate" in flat.lower()
    assert "not assertion failures" in flat.lower() or "not an assertion failure" in flat.lower()
    assert "generator marker" in flat.lower() or "library marker" in flat.lower()
    assert "Flag tokens are retained in order" in flat
    assert "`role`, `see`, `fpi`, and `icon` strings are retained verbatim" in flat


def test_resource_failure_taxonomy_is_explicit() -> None:
    flat = " ".join(page_text().split())
    assert "Direct resource admission and XML parser-policy failures" in flat
    assert "raw-instance policy or parser-limit failure" in flat
    assert "compile-time policy denial for the schema or a dependency" in flat
    assert "raise `ResourcePolicyError`, a separate `PyXSDError` branch" in flat
    assert "rather than a `SchematronError` subclass" in flat
    assert (
        "Only a subordinate `document()`, `doc()`, or `pattern/@documents` failure is "
        "wrapped as `SchematronEvaluationError`."
    ) in flat


def test_serializer_guarantees_distinguish_json_generic_from_svrl() -> None:
    flat = " ".join(page_text().split())
    assert "JSON and generic payloads both preserve every subject's path" not in flat
    assert "JSON also states each outcome's pattern ordinal" in flat
    assert "available byte spans" in flat
    assert "The report keeps the caller's selector in `phase`" in flat
    assert "emits only the `primary_subject` as `@location`" in flat
    assert "carries no source spans" in flat
    assert "omits `#ANY`, `#ALL`, and `#DEFAULT` pseudo-selectors" in flat
    assert "`instance_node: false`" in flat
    assert "constructed temporary tree" in flat


def test_query_bindings_are_exact_and_unsupported_names_are_listed() -> None:
    text = page_text()
    table = text.split("| Binding | Selected profile |", 1)[1].split("\n\n", 1)[0]
    rows = [line.split("`")[1] for line in table.splitlines() if line.startswith("| `")]
    assert rows == list(QUERY_BINDINGS)
    assert "| `xslt` (default) |" in table
    assert "XSLT 1.0" in text
    assert "XSLT 2.0" in text
    assert "XSLT 3.0" in text
    for binding in UNSUPPORTED_BINDINGS:
        assert f"`{binding}`" in text, binding
    assert "XQuery" in text
    assert "schema-aware XPath" in text
    assert "no fallback" in text.lower() or "without fallback" in text.lower()


def test_2025_constructs_and_non_core_scope_are_explicit() -> None:
    text = page_text()
    flat = " ".join(text.split())
    for feature in SUPPORTED_2025:
        assert feature in text, feature
    assert "supported" in text
    assert "standalone `sch:library`" in flat
    assert "embedded" in flat.lower()
    assert "CLI" in text
    assert "MCP" in text
    limitations = flat.split("## Deliberate scope limits", 1)[1]
    assert "No official 2025 certification" in limitations
    assert "establishes no ISO certification" in limitations
    assert "2016-compatible" in flat
    assert "XQuery" in text
    assert "QT4" in text


def test_page_documents_2025_typed_values_parameters_and_templates() -> None:
    flat = " ".join(page_text().split())
    for phrase in (
        "sch:let/@as",
        "sch:param",
        "parameters=",
        "text value templates",
        'stage="parameters"',
        "flag",
        "role",
        "severity",
        "escaped braces",
        "parentless value items",
        "required",
        "default",
        "visit-each",
        "resolved_phase",
        "firing_id",
        "file:/tmp/a%20b.xml",
        "$prefix:local",
        "trimmed value",
    ):
        assert phrase in flat, phrase


def test_public_support_matrix_anchor_targets_matrix_heading() -> None:
    _, section = page_text().split("\n(schematron-2025-support-matrix)=\n")
    next_heading = re.findall(r"^#{1,6} .+$", section, re.M)[0]
    assert next_heading == "## 2025 support matrix"


def test_public_support_matrix_matches_the_executed_registry() -> None:
    text = page_text()
    block = text.split("<!-- support-matrix:start -->", 1)[1].split(
        "<!-- support-matrix:end -->", 1
    )[0]
    documented = {}
    for line in block.splitlines():
        if not line.startswith("| `"):
            continue
        identifier, capability, status = [cell.strip() for cell in line.strip("|").split("|")]
        assert identifier.startswith("`") and identifier.endswith("`")
        assert capability
        assert status in {"supported", "rejected"}
        documented[identifier.strip("`")] = (capability, status)

    data = tomllib.loads(REGISTRY.read_text(encoding="utf-8"))
    expected = {row["id"]: (row["capability"], row["status"]) for row in data["features"]}
    assert documented == expected


def test_api_reference_links_the_schematron_surface() -> None:
    api = (DOCS / "api.md").read_text(encoding="utf-8")
    assert "## Schematron" in api
    assert "schematron_error_to_svrl" in api
    assert "SchematronSchema" in api
    assert "2025" in api
    assert "{doc}`schematron`" in api


def test_page_has_no_xslt_replacement_or_library_marker_framing() -> None:
    lowered = page_text().lower()
    for phrase in (
        "xslt replacement",
        "replaces xslt",
        "replace xslt",
        "browser xslt",
        "generated by pyxsd",
        "rendered by pyxsd",
        "created with pyxsd",
    ):
        assert phrase not in lowered, phrase


@pytest.mark.parametrize(("name", "expected"), PYTHON_CASES.items())
def test_schematron_python(
    name: str,
    expected: tuple[bool, list[str], str | None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, body = examples("sch")[name]
    monkeypatch.chdir(tmp_path)
    namespace = run_python(body)
    report = namespace["report"]
    assert (
        report.is_valid,
        [item.check_id for item in report.outcomes],
        report.resolved_phase,
    ) == (expected)
    repeated = run_python(body)["report"]
    assert report.to_svrl() == repeated.to_svrl()
    assert report.to_json() == repeated.to_json()
    assert "pyxsd" not in report.to_svrl()
    assert "pyxsd" not in report.to_json()
    if name == "sch-captured-document":
        assert report.instance is namespace["document"].to_xdm()
    assert list(tmp_path.iterdir()) == []


def test_schematron_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, body = examples("sch")[CLI_CASE]
    before = snapshot(WORKFLOW_FIXTURES)
    for name, content in before.items():
        (tmp_path / name).write_bytes(content)
    good, invalid, usage, failure = run_cli(body, tmp_path)
    assert [result.returncode for result in (good, invalid, usage, failure)] == [0, 1, 2, 3]
    assert (good.stdout, good.stderr, invalid.stderr, usage.stdout, failure.stdout) == (
        b"",
        b"",
        b"",
        b"",
        b"",
    )
    assert b"--schema" in usage.stderr
    assert b"phase" in failure.stderr
    monkeypatch.chdir(tmp_path)
    schema = compile_schematron("rules.sch")
    report = schema.validate("ready.xml", phase="#ANY", parameters={"mode": "checked"})
    rejected = schema.validate("empty.xml", phase="checked", parameters={"mode": "checked"})
    assert report.is_valid and report.resolved_phase == "checked"
    assert [item.check_id for item in rejected.failed_assertions] == ["ready"]
    expected_svrl, expected_json = report.to_svrl().encode(), rejected.to_json().encode()
    assert invalid.stdout == expected_json
    assert all(b"pyxsd" not in content for content in (expected_svrl, expected_json))
    assert snapshot(tmp_path) == {**before, "report.svrl": expected_svrl}

    with watch_network() as uri:
        remote = before["rules.sch"].replace(b"readiness.sch", uri)
        (tmp_path / "network.sch").write_bytes(remote)
        (denied,) = run_cli(
            "pyxsd schematron --schema network.sch ready.xml -o blocked.svrl", tmp_path
        )
    assert (denied.returncode, denied.stdout) == (3, b"")
    assert b"remote loading needs a remote-capable resource policy" in denied.stderr
    assert snapshot(tmp_path) == {
        **before,
        "report.svrl": expected_svrl,
        "network.sch": remote,
    }


@pytest.mark.parametrize("name", MCP_CASES)
def test_schematron_mcp(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("mcp")
    pytest.importorskip("anyio")
    import anyio
    from tests.mcp.test_schematron_validation import native_report
    from tests.mcp.test_server import connected, create_workspace, structured

    from pyxsd.mcp.errors import ToolError
    from pyxsd.mcp.redaction import redact_xslt_json

    _, body = examples("sch")[name]
    request = json.loads(body)
    files = snapshot(WORKFLOW_FIXTURES)
    working = tmp_path / "client"
    working.mkdir()
    monkeypatch.chdir(working)

    async def scenario() -> None:
        async with connected(tmp_path) as (client, services):
            assert services.settings.execution_backend == "disabled"
            request["workspace_id"] = await create_workspace(client)
            await upload_files(client, request["workspace_id"], files)
            single = name == "sch-mcp-single"
            tool = "pyxsd_schematron_validate" if single else "pyxsd_schematron_validate_documents"
            response = await client.call_tool(tool, request)
            assert not response.is_error, structured(response)
            data = structured(response)["data"]
            if single:
                items = [data]
                paths = ["ready.xml"]
                verdicts = [False]
            else:
                first, missing, last = data["items"]
                assert [item["document"]["path"] for item in data["items"]] == [
                    "ready.xml",
                    "missing.xml",
                    "empty.xml",
                ]
                assert missing["fault"]["code"] == "not_found"
                assert missing["outcome"] is None and missing["report"] is None
                assert first["fault"] is None and last["fault"] is None
                items = [first, last]
                paths = ["ready.xml", "empty.xml"]
                verdicts = [True, False]
            refs = []
            for item, path, valid in zip(items, paths, verdicts, strict=True):
                assert item["outcome"]["valid"] is valid
                assert item["outcome"]["phase"] == request["phase"]
                assert item["outcome"]["resolved_phase"] == "checked"
                native = native_report(
                    tmp_path,
                    {path: content.decode() for path, content in files.items()},
                    "rules.sch",
                    path,
                    phase=request["phase"],
                    parameters=request["parameters"],
                )
                assert native.is_valid is valid
                ref = item["report"]["svrl"]
                assert ref["kind"] == "schematron-svrl"
                assert await read_artifact(client, ref) == native.to_svrl().encode()
                refs.append(ref)
                assert item["report"]["native_json"] is None
                assert item["report"]["data"] == (
                    redact_xslt_json(json.loads(native.to_json())) if single else None
                )
            await assert_artifacts(client, refs)
            if single:
                denied = await client.call_tool(tool, {**request, "resources": []})
                assert denied.is_error
                assert structured(denied)["data"]["fault"]["code"] == "resource_denied"
                with watch_network() as uri:
                    remote = files["rules.sch"].replace(b"readiness.sch", uri)
                    await upload_files(client, request["workspace_id"], {"network.sch": remote})
                    denied = await client.call_tool(
                        tool, {**request, "schema": {"path": "network.sch"}, "resources": []}
                    )
                assert denied.is_error
                assert structured(denied)["data"]["fault"]["code"] == "resource_denied"
            else:
                put = AsyncMock(
                    wraps=services.outputs.put_bytes,
                    side_effect=[DEFAULT, ToolError("state_io", "Output store is unavailable")],
                )
                monkeypatch.setattr(services.outputs, "put_bytes", put)
                failure = await client.call_tool(tool, request)
                assert failure.is_error
                assert put.await_count == 2
                assert structured(failure)["data"]["fault"]["code"] == "state_io"
                assert "items" not in structured(failure)["data"]
            await assert_artifacts(client, refs)

    anyio.run(scenario)
    assert list(working.iterdir()) == []


def test_every_doc_reference_resolves() -> None:
    targets = DOC_REF.findall(page_text())
    assert targets
    for target in targets:
        name, _, anchor = target.partition("#")
        assert (DOCS / f"{name}.md").is_file(), target
        if anchor:
            assert f"({anchor})=" in (DOCS / f"{name}.md").read_text(encoding="utf-8"), target


def test_every_relative_markdown_link_resolves() -> None:
    for target in re.findall(r"\]\(([^)\s]+\.md)(?:#[^)]*)?\)", page_text()):
        assert (DOCS / target).is_file(), target


@pytest.mark.skipif(
    not os.environ.get("PYXSD_DOCS_BUILD"),
    reason="set PYXSD_DOCS_BUILD to a freshly built HTML directory",
)
def test_marker_is_source_only() -> None:
    build = Path(os.environ["PYXSD_DOCS_BUILD"])
    example_ids = (*examples("sch"), *examples("xslt"))
    for page in ("xslt", "schematron", "mcp", "cli"):
        rendered = (build / f"{page}.html").read_text(encoding="utf-8")
        for name in example_ids:
            assert name not in rendered
