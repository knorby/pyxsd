"""The Schematron capability page is indexed, truthful, and executable.

The page is the user-facing reference for the standalone core.  These tests
execute every Python snippet, require the documented support and exclusion
claims, and reject framing that describes the processor as an XSLT stylesheet
generator or a browser XSLT replacement.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
PAGE = DOCS / "schematron.md"
REGISTRY = ROOT / "tests" / "schematron" / "dispositions-2025.toml"
DOC_REF = re.compile(r"\{doc\}`([^`]+)`")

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


def fenced_blocks(markdown: str, language: str) -> list[str]:
    """Return every fenced block for *language* in document order."""
    blocks: list[str] = []
    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        if lines[index].startswith(f"```{language}"):
            body: list[str] = []
            index += 1
            while index < len(lines) and not lines[index].startswith("```"):
                body.append(lines[index])
                index += 1
            blocks.append("\n".join(body))
        index += 1
    return blocks


def run_python_blocks(blocks: list[str]) -> dict[str, object]:
    """Execute every documented Python block in one fresh namespace."""
    namespace: dict[str, object] = {"__name__": "schematron_docs"}
    for index, source in enumerate(blocks):
        exec(compile(source, f"schematron.md[python:{index}]", "exec"), namespace)
    return namespace


def load_snippet(token: str) -> dict[str, object]:
    """Execute the one Python block containing *token*."""
    for index, source in enumerate(fenced_blocks(page_text(), "python")):
        if token in source:
            namespace: dict[str, object] = {"__name__": "schematron_docs"}
            exec(compile(source, f"schematron.md[python:{index}]", "exec"), namespace)
            return namespace
    raise AssertionError(f"no documented snippet contains {token!r}")


def test_page_is_indexed_and_support_matrix_names_it() -> None:
    index = (DOCS / "index.md").read_text(encoding="utf-8")
    toctrees = re.findall(r"```\{toctree\}\n(.*?)```", index, re.S)
    assert any("schematron" in block.split() for block in toctrees)

    supported = " ".join((DOCS / "supported.md").read_text(encoding="utf-8").split())
    assert "## Schematron" in supported
    for phrase in (
        "standalone ISO/IEC 19757-3:2025 Schematron",
        "`xslt` (default",
        "`xslt2`",
        "`xslt3`",
        "SVRL",
        "JSON",
        "local-only",
        "Embedded Schematron",
        "CLI",
        "MCP",
    ):
        assert phrase in supported, phrase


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
    assert "not an ISO certification" in flat
    assert "not a 2025 conformance certification" in flat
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


def test_every_documented_python_block_executes() -> None:
    blocks = fenced_blocks(page_text(), "python")
    assert len(blocks) >= 2
    namespace = run_python_blocks(blocks)
    assert "report" in namespace


def test_standalone_example_exposes_native_generic_and_serialized_results() -> None:
    namespace = load_snippet("report.to_validation_report()")
    report = namespace["report"]
    assert report.is_valid is False
    assert [outcome.check_id for outcome in report.outcomes] == ["positive-total"]
    assert [issue.code for issue in report.to_validation_report().issues] == [
        "schematron-failed-assert"
    ]
    svrl = report.to_svrl()
    payload = report.to_json()
    assert "svrl:failed-assert" in svrl
    assert '"kind": "failed_assert"' in payload
    assert "pyxsd" not in svrl
    assert "pyxsd" not in payload


def test_captured_document_example_uses_the_captured_tree() -> None:
    namespace = load_snippet("capture_xdm=True")
    document = namespace["document"]
    report = namespace["report"]
    assert report.instance is document.to_xdm()
    assert report.is_valid is False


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


def test_page_is_present_in_a_built_docs_site() -> None:
    build = os.environ.get("PYXSD_DOCS_BUILD")
    if not build:
        pytest.skip("set PYXSD_DOCS_BUILD to a freshly built HTML directory")
    assert (Path(build) / "schematron.html").is_file()
