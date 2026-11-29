"""Generic validation projection, JSON encoding, and node location paths.

The native report is the only input: failed assertions and successful reports
become generic issues by outcome kind, flags never select a severity, and every
subject keeps its exact path, document identity, and available byte span.
"""

from __future__ import annotations

import io
import json

import pytest

from pyxsd.locations import IssueLocation, PathStep
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import SCHEMATRON_NS, CompiledSchema
from pyxsd.schematron.model import (
    SchematronOutcome,
    SchematronReport,
    node_location_path,
)
from pyxsd.schematron.resources import load_schema_source
from pyxsd.schematron.runtime import validate_xdm
from pyxsd.validation import IssueSeverity, ValidationReport
from pyxsd.xdm.nodes import NodeKind, XdmDocument

NS = SCHEMATRON_NS


def _document(body: str, *, attrs: str = "") -> str:
    return f'<s:schema xmlns:s="{NS}" xmlns:e="urn:example" {attrs}>{body}</s:schema>'


def _compile(body: str, *, attrs: str = "") -> CompiledSchema:
    source = load_schema_source(io.StringIO(_document(body, attrs=attrs)))
    return compile_expanded(expand_abstract(source))


def _instance(xml: bytes, *, document_uri: str | None = None) -> XdmDocument:
    return XdmDocument.parse(xml, document_uri=document_uri)


def _report(
    xml: bytes,
    body: str,
    *,
    attrs: str = "",
    phase: str | None = None,
    document_uri: str | None = "urn:test:main",
) -> SchematronReport:
    return validate_xdm(
        _compile(body, attrs=attrs),
        _instance(xml, document_uri=document_uri),
        phase=phase,
    )


_PROJECTION_BODY = """
    <s:ns prefix="e" uri="urn:example"/>
    <s:diagnostics>
      <s:diagnostic id="d" xml:lang="en" role="hint">diag <s:value-of select="@code"/></s:diagnostic>
    </s:diagnostics>
    <s:properties>
      <s:property id="prop" scheme="urn:scheme" xml:lang="fr" role="meta">prop <s:name/></s:property>
    </s:properties>
    <s:phase id="first"><s:active pattern="p"/></s:phase>
    <s:pattern id="p">
      <s:rule id="rule" context="/root/e:item[1]">
        <s:assert id="a" test="false()" subject="../e:item/@code" xml:lang="en"
            flag="fatal" role="error-role" see="see.txt" fpi="fpi-value" icon="icon.png"
            diagnostics="d" properties="prop">Missing <s:emph>code</s:emph></s:assert>
        <s:report id="rep" test="true()" subject="." flag="warning" role="report-role">Found <s:value-of select="@code"/></s:report>
      </s:rule>
    </s:pattern>
"""

_PROJECTION_XML = b'<root><e:item xmlns:e="urn:example" code="c1"/><e:item xmlns:e="urn:example" code="c2"/></root>'


def _projection_report() -> SchematronReport:
    return _report(_PROJECTION_XML, _PROJECTION_BODY, phase="first")


# -- generic validation projection -------------------------------------------


def test_projection_uses_stable_codes_and_outcome_kind_severity() -> None:
    report = _projection_report()
    projected = report.to_validation_report()

    assert isinstance(projected, ValidationReport)
    assert len(report.successful_reports) == 1
    assert [issue.code for issue in projected.issues] == [
        "schematron-failed-assert",
        "schematron-successful-report",
    ]
    failed, reported = projected.issues
    assert failed.severity is IssueSeverity.ERROR
    assert reported.severity is IssueSeverity.WARNING
    assert failed.message == "Missing code"
    assert reported.message == "Found c1"
    assert projected.error_count == 1
    assert projected.warning_count == 1
    assert projected.suppressed_count == 0

    payload = json.loads(projected.to_json())
    assert payload["issues"][0]["details"]["kind"] == "failed_assert"
    assert "XdmNode" not in projected.to_json()


def test_projection_uses_exact_primary_subject_location() -> None:
    failed = _projection_report().to_validation_report().issues[0]

    assert failed.location == IssueLocation(
        "<memory>",
        (PathStep("root", 1), PathStep("{urn:example}item", 1)),
        "code",
    )
    assert failed.location_precision == "exact"
    assert failed.element == "code"


def test_projection_addresses_every_node_kind_without_a_document_uri() -> None:
    report = _report(
        b'<root xmlns:e="urn:e">text<!--c1--><!--c2--><?pi x?></root>',
        """
        <s:pattern id="doc">
          <s:rule context="/"><s:assert test="false()" subject=".">doc</s:assert></s:rule>
        </s:pattern>
        <s:pattern id="comment">
          <s:rule context="/root/comment()"><s:assert test="false()" subject=".">comment</s:assert></s:rule>
        </s:pattern>
        <s:pattern id="pi">
          <s:rule context="/root/processing-instruction('pi')"><s:assert test="false()" subject=".">pi</s:assert></s:rule>
        </s:pattern>
        <s:pattern id="text">
          <s:rule context="/root"><s:assert test="false()" subject="text()">text</s:assert></s:rule>
        </s:pattern>
        <s:pattern id="namespace">
          <s:rule context="/root"><s:assert test="false()" subject="namespace::e">namespace</s:assert></s:rule>
        </s:pattern>
        """,
        document_uri=None,
    )
    located = [
        (issue.details["pattern_id"], issue.location)
        for issue in report.to_validation_report().issues
        if issue.details is not None
    ]

    assert [location.source for _, location in located] == ["<memory>"] * 6
    by_pattern: dict[str, list[tuple[PathStep, ...]]] = {}
    for pattern_id, location in located:
        by_pattern.setdefault(pattern_id, []).append(location.path)
    assert by_pattern["doc"] == [()]
    assert by_pattern["comment"] == [
        (PathStep("root", 1), PathStep("#comment", 1)),
        (PathStep("root", 1), PathStep("#comment", 2)),
    ]
    assert by_pattern["pi"] == [(PathStep("root", 1), PathStep("?pi", 1))]
    assert by_pattern["text"] == [(PathStep("root", 1), PathStep("#text", 1))]
    assert by_pattern["namespace"] == [(PathStep("root", 1), PathStep("namespace::e", 1))]


def test_projection_keeps_all_subjects_and_native_metadata() -> None:
    failed, reported = _projection_report().to_validation_report().issues

    assert failed.details is not None
    assert failed.details["kind"] == "failed_assert"
    assert failed.details["test"] == "false()"
    assert failed.details["pattern_id"] == "p"
    assert failed.details["rule_id"] == "rule"
    assert failed.details["check_id"] == "a"
    assert failed.details["document_uri"] == "urn:test:main"
    assert failed.details["phase"] == "first"
    assert failed.details["context"] == "/root[1]/{urn:example}item[1]"
    assert failed.details["flags"] == ["fatal"]
    assert failed.details["language"] == "en"
    assert failed.details["role"] == "error-role"
    assert failed.details["see"] == "see.txt"
    assert failed.details["fpi"] == "fpi-value"
    assert failed.details["icon"] == "icon.png"
    assert failed.details["subjects"] == [
        {
            "path": "/root[1]/{urn:example}item[1]/@code",
            "document_uri": "urn:test:main",
            "span": None,
        },
        {
            "path": "/root[1]/{urn:example}item[2]/@code",
            "document_uri": "urn:test:main",
            "span": None,
        },
    ]

    diagnostics = failed.details["diagnostics"]
    assert isinstance(diagnostics, list)
    assert diagnostics[0]["id"] == "d"
    assert diagnostics[0]["message"]["text"] == "diag c1"
    assert diagnostics[0]["language"] == "en"
    assert diagnostics[0]["role"] == "hint"

    properties = failed.details["properties"]
    assert isinstance(properties, list)
    assert properties[0]["id"] == "prop"
    assert properties[0]["message"]["text"] == "prop e:item"
    assert properties[0]["scheme"] == "urn:scheme"
    assert properties[0]["language"] == "fr"
    assert properties[0]["role"] == "meta"

    assert reported.details is not None
    assert reported.details["kind"] == "successful_report"
    assert reported.details["flags"] == ["warning"]
    assert reported.details["role"] == "report-role"
    assert reported.details["subjects"][0]["span"] is not None


def test_projection_reports_the_primary_subject_byte_span() -> None:
    xml = b"<root><item/></root>"
    report = _report(
        xml,
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root/item">
            <s:assert id="a" test="false()" subject="."/>
          </s:rule>
        </s:pattern>
        """,
    )
    issue = report.to_validation_report().issues[0]

    start = xml.index(b"<item/>")
    assert issue.details is not None
    assert issue.details["subjects"] == [
        {
            "path": "/root[1]/item[1]",
            "document_uri": "urn:test:main",
            "span": {"start": start, "end": start + len(b"<item/>")},
        }
    ]


def test_empty_message_falls_back_to_the_compiled_test() -> None:
    report = _report(
        b"<root><item/></root>",
        """
        <s:pattern id="p">
          <s:rule context="/root/item">
            <s:assert test="false()"/>
          </s:rule>
        </s:pattern>
        """,
    )

    issue = report.to_validation_report().issues[0]
    assert issue.message == "false()"


def test_outcome_without_a_message_falls_back_to_the_compiled_test() -> None:
    schema = _compile(
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule></s:pattern>'
    )
    instance = _instance(b"<root/>", document_uri="urn:test:main")
    outcome = SchematronOutcome(
        kind="failed_assert",
        test="false()",
        context=instance,
        pattern_id="p",
        rule_id="rule",
        check_id="a",
        origin=None,
        document_uri=instance.document_uri,
        message=None,
    )
    report = SchematronReport(
        schema=schema,
        instance=instance,
        phase=None,
        active_patterns=(),
        fired_rules=(),
        outcomes=(outcome,),
    )

    issue = report.to_validation_report().issues[0]
    assert issue.message == "false()"
    assert json.loads(report.to_json())["outcomes"][0]["message"] is None


@pytest.mark.parametrize("flag", ["fatal", "warning", "not-a-severity"])
def test_flag_is_not_a_severity_mapping(flag: str) -> None:
    report = _report(
        _PROJECTION_XML,
        f"""
        <s:ns prefix="e" uri="urn:example"/>
        <s:pattern id="p">
          <s:rule id="rule" context="/root/e:item[1]">
            <s:assert id="a" test="false()" flag="{flag}">must hold</s:assert>
            <s:report id="r" test="true()" flag="{flag}">found</s:report>
          </s:rule>
        </s:pattern>
        """,
    )
    failed, reported = report.to_validation_report().issues

    assert failed.severity is IssueSeverity.ERROR
    assert reported.severity is IssueSeverity.WARNING
    assert failed.details is not None
    assert reported.details is not None
    assert failed.details["flags"] == [flag]
    assert reported.details["flags"] == [flag]


# -- JSON ---------------------------------------------------------------------


def test_json_encodes_every_native_field_without_object_reprs() -> None:
    report = _projection_report()
    payload = json.loads(report.to_json())

    assert payload["valid"] is False
    assert payload["phase"] == "first"
    assert payload["schema"] == {
        "query_binding": "xslt",
        "xslt_version": "1.0",
        "default_phase": None,
        "title": None,
        "schema_version": None,
        "schematron_edition": None,
        "namespaces": [{"prefix": "e", "uri": "urn:example"}],
    }
    assert payload["document"] == {
        "document_uri": "urn:test:main",
        "source": "<memory>",
        "path": "/",
    }

    assert payload["active_patterns"] == [
        {
            "pattern_id": "p",
            "pattern_ordinal": 0,
            "kind": "pattern",
            "title": None,
            "role": None,
            "documents_source": None,
            "document_uri": "urn:test:main",
            "roots": None,
            "roots_count": None,
            "roots_truncated": False,
            "origin": payload["active_patterns"][0]["origin"],
        }
    ]
    assert payload["active_patterns"][0]["origin"]["path"][-1] == {
        "name": f"{{{NS}}}pattern",
        "index": 1,
    }

    [fire] = payload["fired_rules"]
    assert fire["pattern_id"] == "p"
    assert fire["pattern_ordinal"] == 0
    assert fire["rule_id"] == "rule"
    assert fire["document_uri"] == "urn:test:main"
    assert fire["context"] == "/root[1]/{urn:example}item[1]"

    failed, reported = payload["outcomes"]
    assert failed["kind"] == "failed_assert"
    assert failed["test"] == "false()"
    assert failed["pattern_id"] == "p"
    assert failed["pattern_ordinal"] == 0
    assert failed["rule_id"] == "rule"
    assert failed["check_id"] == "a"
    assert failed["document_uri"] == "urn:test:main"
    assert failed["context"] == "/root[1]/{urn:example}item[1]"
    assert failed["flags"] == ["fatal"]
    assert failed["language"] == "en"
    assert failed["role"] == "error-role"
    assert failed["see"] == "see.txt"
    assert failed["fpi"] == "fpi-value"
    assert failed["icon"] == "icon.png"
    assert failed["message"]["text"] == "Missing code"
    assert [part["name"] for part in failed["message"]["parts"] if part["name"]] == [
        f"{{{NS}}}emph"
    ]
    assert failed["subjects"] == [
        {
            "path": "/root[1]/{urn:example}item[1]/@code",
            "document_uri": "urn:test:main",
            "span": None,
        },
        {
            "path": "/root[1]/{urn:example}item[2]/@code",
            "document_uri": "urn:test:main",
            "span": None,
        },
    ]
    assert failed["diagnostics"][0]["id"] == "d"
    assert failed["diagnostics"][0]["message"]["text"] == "diag c1"
    assert failed["properties"][0]["id"] == "prop"
    assert failed["properties"][0]["scheme"] == "urn:scheme"
    assert failed["properties"][0]["message"]["text"] == "prop e:item"

    assert reported["kind"] == "successful_report"
    assert reported["flags"] == ["warning"]
    assert reported["role"] == "report-role"
    assert reported["subjects"][0]["span"] is not None

    encoded = report.to_json()
    for marker in ("XdmNode", "MessagePart(", "SchematronOutcome(", "PropertyMessage("):
        assert marker not in encoded
    assert report.to_json() == encoded


def test_json_schema_metadata_distinguishes_absent_and_empty_values() -> None:
    present = json.loads(
        _report(
            b"<root/>",
            """
            <s:title>Payment Rules</s:title>
            <s:pattern id="p">
              <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
            </s:pattern>
            """,
            attrs='schemaVersion="2.1"',
        ).to_json()
    )["schema"]
    assert present["title"] == "Payment Rules"
    assert present["schema_version"] == "2.1"

    absent = json.loads(
        _report(
            b"<root/>",
            """
            <s:pattern id="p">
              <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
            </s:pattern>
            """,
        ).to_json()
    )["schema"]
    assert absent["title"] is None
    assert absent["schema_version"] is None

    empty = json.loads(
        _report(
            b"<root/>",
            """
            <s:title/>
            <s:pattern id="p">
              <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
            </s:pattern>
            """,
            attrs='schemaVersion=""',
        ).to_json()
    )["schema"]
    assert empty["title"] == ""
    assert empty["schema_version"] == ""


def test_json_records_the_selector_and_a_valid_instance() -> None:
    report = _report(
        b"<root/>",
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert test="true()">ok</s:assert>
          </s:rule>
        </s:pattern>
        """,
        phase="#ALL",
    )

    payload = json.loads(report.to_json())
    assert payload["phase"] == "#ALL"
    assert payload["valid"] is True
    assert payload["outcomes"] == []
    assert report.to_svrl() == report.to_svrl()


def test_json_message_parts_retain_names_and_node_paths() -> None:
    report = _report(
        _PROJECTION_XML,
        """
        <s:ns prefix="e" uri="urn:example"/>
        <s:ns prefix="f" uri="urn:foreign"/>
        <s:pattern id="p">
          <s:rule context="/root/e:item[1]">
            <s:assert test="false()"><s:emph>E<s:value-of select="../e:item/@code"/></s:emph><f:x a="b"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='xmlns:f="urn:foreign"',
    )
    [outcome] = json.loads(report.to_json())["outcomes"]
    [emph, foreign] = outcome["message"]["parts"]

    assert emph["name"] == f"{{{NS}}}emph"
    assert emph["children"][0]["text"] == "E"
    assert emph["children"][1]["text"] != ""
    assert emph["children"][1]["nodes"][0]["path"] == "/root[1]/{urn:example}item[1]/@code"
    assert emph["children"][1]["nodes"][0]["document_uri"] == "urn:test:main"
    assert foreign["name"] == "{urn:foreign}x"
    assert foreign["attributes"] == [{"name": "a", "value": "b"}]


# -- location paths -----------------------------------------------------------


def test_location_path_distinguishes_same_named_siblings_and_attributes() -> None:
    instance = _instance(
        b'<r xmlns:e="urn:e" id="x"><e:i e:code="c1"/><other/><e:i e:code="c2"/></r>'
    )
    root = instance.children[0]
    items = [child for child in root.children if child.local_name == "i"]

    assert node_location_path(instance) == "/"
    assert node_location_path(root) == "/r[1]"
    assert node_location_path(items[0]) == "/r[1]/{urn:e}i[1]"
    assert node_location_path(items[1]) == "/r[1]/{urn:e}i[2]"
    assert node_location_path(root.attribute("id")) == "/r[1]/@id"
    assert node_location_path(items[0].attribute("{urn:e}code")) == (
        "/r[1]/{urn:e}i[1]/@{urn:e}code"
    )


def test_location_path_represents_text_comments_and_processing_instructions() -> None:
    instance = _instance(b"<root>a<!--c1--><?pi x?><!--c2-->b</root>")
    root = instance.children[0]
    texts = [child for child in root.children if child.kind is NodeKind.TEXT]
    comments = [child for child in root.children if child.kind is NodeKind.COMMENT]
    instructions = [
        child for child in root.children if child.kind is NodeKind.PROCESSING_INSTRUCTION
    ]

    assert node_location_path(texts[0]) == "/root[1]/text()[1]"
    assert node_location_path(comments[0]) == "/root[1]/comment()[1]"
    assert node_location_path(comments[1]) == "/root[1]/comment()[2]"
    assert node_location_path(instructions[0]) == "/root[1]/processing-instruction('pi')[1]"
    assert node_location_path(texts[1]) == "/root[1]/text()[2]"


def test_location_path_represents_namespace_nodes() -> None:
    instance = _instance(b'<root xmlns="urn:d" xmlns:e="urn:e"/>')
    root = instance.children[0]
    default = next(node for node in root.namespace_nodes if node.prefix == "")
    prefixed = next(node for node in root.namespace_nodes if node.prefix == "e")

    assert node_location_path(default) == "/{urn:d}root[1]/namespace::*"
    assert node_location_path(prefixed) == "/{urn:d}root[1]/namespace::e"
