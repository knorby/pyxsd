"""Executed ISO/IEC 19757-3:2025 feature matrix through the public API.

Each supported row in ``dispositions-2025.toml`` names one case in this module.
A normal-report supported row compiles a schema, validates a document, and
asserts the native, SVRL, and JSON result; the explicit-error row asserts both
grammar-valid error forms.  The row id is the test id, so the registry, this
module, and the public support matrix cannot drift without a failure.  Rejected
rows name the exact operation and compile error that refuses a construct this
processor deliberately does not implement.

This is a feature matrix, not an ISO conformance certificate.  The separate
pinned SchXslt corpus exercises the 2016-compatible core; no official 2025
conformance corpus is claimed.
"""

from __future__ import annotations

import io
import json
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Barrier
from urllib.parse import urlsplit

import pytest
from tests.xslt.support import run_workers

from pyxsd.namespaces import NamespaceContext
from pyxsd.relaxng.schema import RelaxNGSchema
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schematron import (
    SchematronCompileError,
    SchematronCompileLimits,
    SchematronEvaluationError,
    SchematronLimitError,
    SchematronReport,
    SchematronValidationLimits,
    schematron_error_to_svrl,
)
from pyxsd.schematron import compile as compile_schematron
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import XdmDocument

NS = "http://purl.oclc.org/dsdl/schematron"
SVRL = "http://purl.oclc.org/dsdl/svrl"
XSLT = "http://www.w3.org/1999/XSL/Transform"
XSD = "http://www.w3.org/2001/XMLSchema"
REGISTRY = Path(__file__).with_name("dispositions-2025.toml")
SVRL_GRAMMAR = Path(__file__).with_name("fixtures") / "svrl-2025.rnc"


@dataclass(frozen=True)
class FeatureRow:
    """One executed registry row."""

    id: str
    status: str
    capability: str
    standard: str
    case: str
    note: str
    error: str | None = None
    message: str | None = None


def _load_registry() -> tuple[FeatureRow, ...]:
    """Read and shape-check the closed 2025 support registry."""
    data = tomllib.loads(REGISTRY.read_text(encoding="utf-8"))
    assert set(data) == {"version", "features"}
    assert data["version"] == 1
    rows: list[FeatureRow] = []
    seen: set[str] = set()
    for entry in data["features"]:
        assert isinstance(entry, dict)
        assert set(entry) <= {
            "id",
            "status",
            "capability",
            "standard",
            "case",
            "note",
            "error",
            "message",
        }
        row = FeatureRow(**entry)
        assert row.id not in seen, f"duplicate registry id {row.id!r}"
        seen.add(row.id)
        assert row.status in {"supported", "rejected"}, row.id
        assert row.capability.strip() and row.standard.strip(), row.id
        assert row.case.strip() and row.note.strip(), row.id
        if row.status == "supported":
            assert row.error is None and row.message is None, row.id
        else:
            assert row.error and row.message, row.id
        rows.append(row)
    return tuple(rows)


ROWS = _load_registry()
SUPPORTED_ROWS = tuple(row for row in ROWS if row.status == "supported")
REJECTED_ROWS = tuple(row for row in ROWS if row.status == "rejected")


def _schema(body: str, attrs: str = "") -> bytes:
    """Return one default-namespace Schematron schema source."""
    return f'<schema xmlns="{NS}" {attrs}>{body}</schema>'.encode()


@lru_cache(maxsize=1)
def _svrl() -> RelaxNGSchema:
    """Compile the pinned 2025 SVRL grammar once for the matrix."""
    return RelaxNGSchema.compile(SVRL_GRAMMAR)


def _assert_serializers(report: SchematronReport) -> dict[str, object]:
    """Assert the native report has grammar-valid SVRL and explicit JSON."""
    svrl = report.to_svrl()
    payload = json.loads(report.to_json())
    assert payload["valid"] is report.is_valid
    assert payload["phase"] == report.phase
    assert payload["resolved_phase"] == report.resolved_phase
    assert isinstance(payload["active_patterns"], list)
    assert isinstance(payload["fired_rules"], list)
    assert isinstance(payload["outcomes"], list)
    assert "pyxsd" not in svrl.lower()
    assert "pyxsd" not in report.to_json().lower()
    grammar = _svrl()
    parsed = grammar.parse(io.StringIO(svrl), typed=False)
    assert not parsed.report.has_errors, [issue.format() for issue in parsed.report.errors]
    root = ET.fromstring(svrl)
    assert root.tag == f"{{{SVRL}}}schematron-output"
    return payload


def _pipeline(
    schema: bytes | str | Path,
    instance: bytes | str | Path | XdmDocument,
    **validate_kwargs: object,
) -> SchematronReport:
    """Compile, validate, and assert both public serializers in one call."""
    report = compile_schematron(schema).validate(instance, **validate_kwargs)
    _assert_serializers(report)
    return report


def _outcome(payload: dict[str, object], index: int) -> dict[str, object]:
    outcomes = payload["outcomes"]
    assert isinstance(outcomes, list)
    value = outcomes[index]
    assert isinstance(value, dict)
    return value


# -- supported 2025 cases -----------------------------------------------------


def _case_edition_2025(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<title>Edition</title><pattern id="p"><rule context="/root">'
            '<assert id="a" test="true()"/></rule></pattern>',
            attrs='schematronEdition=" 2025 "',
        ),
        b"<root/>",
    )

    assert report.schema.schematronEdition == "2025"
    svrl = report.to_svrl()
    assert 'schematronEdition="2025"' in svrl
    payload = json.loads(report.to_json())
    assert payload["schema"]["schematron_edition"] == "2025"


def _case_binding_xslt(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<pattern id="p"><rule context="/root">'
            '<assert id="a" test="count(item) = 2"/></rule></pattern>'
        ),
        b"<root><item/><item/></root>",
    )

    assert report.schema.query_binding == "xslt"
    assert report.schema.xslt_version == "1.0"
    assert report.is_valid is True


def _case_binding_xslt2(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<pattern id="p"><rule context="/root">'
            '<assert id="a" test="some $i in 1 to 3 satisfies $i = 2"/></rule></pattern>',
            attrs='queryBinding="xslt2"',
        ),
        b"<root/>",
    )

    assert report.schema.query_binding == "xslt2"
    assert report.schema.xslt_version == "2.0"
    assert report.is_valid is True


def _case_binding_xslt3(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<pattern id="p"><rule context="/root">'
            '<assert id="a" test="let $m := map { \'k\': 2 } return $m?k = 2"/>'
            "</rule></pattern>",
            attrs='queryBinding="xslt3"',
        ),
        b"<root/>",
    )

    assert report.schema.query_binding == "xslt3"
    assert report.schema.xslt_version == "3.0"
    assert report.is_valid is True


def _case_hosted_xsl(tmp_path: Path) -> None:
    (tmp_path / "extra.xsl").write_text(
        f'<xsl:stylesheet xmlns:xsl="{XSLT}" xmlns:hx2="urn:hx2" version="3.0">'
        '<xsl:function name="hx2:triple"><xsl:param name="v"/>'
        '<xsl:sequence select="$v * 3"/></xsl:function>'
        "</xsl:stylesheet>",
        encoding="utf-8",
    )
    (tmp_path / "schema.sch").write_text(
        _schema(
            '<xsl:param name="factor" select="5"/>'
            '<xsl:param name="defaulted" select="7"/>'
            '<xsl:variable name="limit" select="2"/>'
            '<xsl:function name="hx:twice"><xsl:param name="v"/>'
            '<xsl:sequence select="$v * 2"/></xsl:function>'
            '<xsl:include href="extra.xsl"/>'
            '<xsl:key name="by-id" match="item" use="@id"/>'
            '<xsl:decimal-format name="hf:eu" decimal-separator="," '
            'grouping-separator="."/>'
            "<xsl:import-schema><xs:schema>"
            '<xs:element name="amount" type="xs:decimal"/>'
            "</xs:schema></xsl:import-schema>"
            '<xsl:accumulator name="ha:count" as="xs:integer" initial-value="0">'
            '<xsl:accumulator-rule match="item" select="$value + 1"/>'
            "</xsl:accumulator>"
            '<ns prefix="hx" uri="urn:hx"/>'
            '<ns prefix="hf" uri="urn:hf"/>'
            '<ns prefix="ha" uri="urn:ha"/>'
            '<ns prefix="hx2" uri="urn:hx2"/>'
            '<pattern id="p">'
            '<rule context="/root">'
            '<assert id="key" test="key(&quot;by-id&quot;, &quot;b&quot;)/@id = &quot;b&quot;"/>'
            '<assert id="function" test="hx:twice(2) = 4"/>'
            '<assert id="composed" test="hx2:triple(2) = 6"/>'
            '<assert id="global" test="$limit = 2"/>'
            '<assert id="parameter" test="$factor = 9"/>'
            '<assert id="defaulted" test="$defaulted = 7"/>'
            '<assert id="decimal" '
            'test="format-number(1234.5, &quot;#.##0,0&quot;, &quot;hf:eu&quot;) = '
            '&quot;1.234,5&quot;"/>'
            '<assert id="schema" test="empty(.//schema-element(amount))"/>'
            "</rule>"
            '<rule context="item">'
            '<assert id="accumulator" '
            'test="accumulator-before(&quot;ha:count&quot;) = '
            'count(preceding-sibling::item) + 1"/>'
            "</rule>"
            "</pattern>",
            attrs=(
                f'xmlns:xsl="{XSLT}" xmlns:xs="{XSD}" xmlns:hx="urn:hx" '
                'xmlns:hf="urn:hf" xmlns:ha="urn:ha" xmlns:hx2="urn:hx2" '
                'queryBinding="xslt3"'
            ),
        ).decode(),
        encoding="utf-8",
    )

    report = _pipeline(
        tmp_path / "schema.sch",
        b'<root><item id="a"/><item id="b"/></root>',
        stylesheet_parameters={"factor": 9},
    )

    assert report.is_valid is True
    assert report.outcomes == ()


def _case_library_source(tmp_path: Path) -> None:
    library = tmp_path / "shared.sch"
    library.write_text(
        f'<library xmlns="{NS}"><pattern id="shared"><rule context="/root">'
        '<assert id="lib" test="@ok = &quot;yes&quot;">library rule</assert>'
        "</rule></pattern></library>",
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        f'<schema xmlns="{NS}"><include href="shared.sch"/></schema>',
        encoding="utf-8",
    )

    report = _pipeline(root, b'<root ok="no"/>')

    assert report.is_valid is False
    assert [outcome.check_id for outcome in report.outcomes] == ["lib"]

    extended = tmp_path / "extended.sch"
    extended.write_text(
        f'<schema xmlns="{NS}"><extends href="shared.sch"/></schema>',
        encoding="utf-8",
    )
    extended_report = _pipeline(extended, b'<root ok="yes"/>')
    assert [pattern.pattern_id for pattern in extended_report.active_patterns] == ["shared"]
    assert extended_report.outcomes == ()
    assert extended_report.is_valid is True

    with pytest.raises(SchematronCompileError, match="not a standalone validation schema"):
        compile_schematron(library)


def _case_internal_extends(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<pattern id="p">'
            '<rule abstract="true" id="base"><assert id="a" test="@ok = &quot;yes&quot;"/></rule>'
            '<rule id="concrete" context="/root"><extends rule="base"/></rule>'
            "</pattern>"
        ),
        b"<root/>",
    )

    assert [outcome.check_id for outcome in report.outcomes] == ["a"]
    assert report.fired_rules[0].rule_id == "concrete"
    assert report.is_valid is False


def _case_top_level_extends(tmp_path: Path) -> None:
    base = tmp_path / "base.sch"
    base.write_text(
        f'<schema xmlns="{NS}"><pattern id="base"><rule context="/root">'
        '<assert id="base-check" test="@ok = &quot;yes&quot;"/>'
        "</rule></pattern></schema>",
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        f'<schema xmlns="{NS}"><extends href="base.sch"/></schema>',
        encoding="utf-8",
    )

    report = _pipeline(root, b"<root/>")

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["base"]
    assert [outcome.check_id for outcome in report.outcomes] == ["base-check"]


def _case_rules_container(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<rules id="shared"><rule abstract="true" id="base">'
            '<assert id="global-check" test="@global = &quot;yes&quot;"/>'
            "</rule></rules>"
            '<pattern id="local"><rule abstract="true" id="base">'
            '<assert id="local-check" test="@local = &quot;yes&quot;"/>'
            "</rule>"
            '<rule context="/root"><extends rule="base"/></rule>'
            "</pattern>"
            '<pattern id="global"><rule context="/root"><extends rule="base"/></rule></pattern>'
        ),
        b'<root global="yes" local="no"/>',
    )

    assert [outcome.check_id for outcome in report.outcomes] == ["local-check"]
    assert [rule.pattern_id for rule in report.fired_rules] == ["local", "global"]


def _case_abstract_pattern(tmp_path: Path) -> None:
    del tmp_path
    body = (
        '<pattern abstract="true" id="abs">'
        '<param name="ctx" value="item"/>'
        '<param name="tag"/>'
        '<rule context="$ctx"><assert id="a" test="@id = $tag">bad</assert></rule>'
        "</pattern>"
        '<pattern is-a="abs" id="defaulted"><param name="tag" value="&quot;ok&quot;"/></pattern>'
        '<pattern is-a="abs" id="overridden">'
        '<param name="ctx" value="other"/><param name="tag" value="&quot;ok&quot;"/>'
        "</pattern>"
        '<group abstract="true" id="absg">'
        '<param name="ctx" value="item"/>'
        '<param name="tag"/>'
        '<rule context="$ctx"><assert id="grouped-check" test="@id = $tag">bad group</assert></rule>'
        "</group>"
        '<group is-a="absg" id="grouped">'
        '<param name="tag" value="&quot;ok&quot;"/>'
        "</group>"
    )
    report = _pipeline(
        _schema(body),
        b'<root><item id="bad"/><other id="bad"/></root>',
    )

    assert [(pattern.pattern_id, pattern.kind) for pattern in report.active_patterns] == [
        ("defaulted", "pattern"),
        ("overridden", "pattern"),
        ("grouped", "group"),
    ]
    assert [outcome.check_id for outcome in report.outcomes] == [
        "a",
        "grouped-check",
        "a",
    ]
    assert [outcome.context.local_name for outcome in report.outcomes] == [
        "item",
        "item",
        "other",
    ]
    assert report.is_valid is False

    with pytest.raises(SchematronCompileError, match="requires a value for parameter"):
        compile_schematron(
            _schema(
                '<pattern abstract="true" id="abs"><param name="tag"/>'
                '<rule context="item"><assert test="@id = $tag"/></rule></pattern>'
                '<pattern is-a="abs" id="broken"/>'
            )
        )


def _case_schema_params(tmp_path: Path) -> None:
    del tmp_path
    source = _schema(
        '<param name="wanted" value="&quot;default&quot;"/>'
        '<param name="n" value="1"/>'
        '<pattern id="p"><rule context="/root">'
        '<assert id="match" test="@value = $wanted"/>'
        '<report id="seen" test="$n = 2"><value-of select="concat($wanted, &quot;:&quot;, $n)"/></report>'
        "</rule></pattern>"
    )
    schema = compile_schematron(source)

    default = schema.validate(b'<root value="default"/>')
    overridden = schema.validate(
        b'<root value="chosen"/>',
        parameters={"wanted": "chosen", "n": 2},
    )
    converted = schema.validate(
        b'<root value="chosen"/>',
        parameters={"wanted": "chosen", "n": "2"},
    )

    assert default.is_valid is True
    assert [outcome.check_id for outcome in default.outcomes] == []
    assert overridden.is_valid is True
    assert [outcome.message.text for outcome in overridden.successful_reports] == ["chosen:2"]
    assert converted.is_valid is True
    assert [outcome.message.text for outcome in converted.successful_reports] == ["chosen:2"]
    _assert_serializers(overridden)

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(
            b'<root value="chosen"/>',
            parameters={"wanted": "chosen", "n": {}},
        )
    assert caught.value.stage == "parameters"
    with pytest.raises(SchematronEvaluationError, match="not declared"):
        schema.validate(b"<root/>", parameters={"missing": "x"})


def _case_typed_let(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<ns prefix="e" uri="urn:example"/>'
            '<let name="n" value="3" as="xs:integer"/>'
            '<let name="maybe" value="()" as="xs:integer?"/>'
            '<let name="item" as="element()"><e:item a="1"><e:child/></e:item></let>'
            '<let name="items" as="element()+"><e:one/><e:two/></let>'
            '<pattern id="p"><rule context="/root">'
            '<assert id="number" test="$n = 3 and empty($maybe) and $n instance of xs:integer"/>'
            '<assert id="parentless" test="root($item) is $item and empty($item/parent::node())"/>'
            '<assert id="many" test="count($items) = 2 and root($items[2]) is $items[2]"/>'
            "</rule></pattern>",
            attrs='xmlns:e="urn:example" queryBinding="xslt2"',
        ),
        b"<root/>",
    )

    assert report.is_valid is True


def _case_dynamic_metadata(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            "<diagnostics>"
            '<diagnostic id="d" role="{$diagRole}">diag <value-of select="@code"/></diagnostic>'
            "</diagnostics>"
            "<properties>"
            '<property id="prop" role="{concat(&quot;p-&quot;, $propSuffix)}" '
            'scheme="urn:meta">prop</property>'
            "</properties>"
            '<pattern id="p" role="{$patternRole}">'
            '<let name="patternRole" value="&quot;pattern-owner&quot;"/>'
            '<rule id="r" context="/root" flag="$ruleFlag" role="r-{$ruleRole}">'
            '<let name="ruleFlag" value="&quot;rule one&quot;"/>'
            '<let name="ruleRole" value="&quot;owner&quot;"/>'
            '<let name="diagRole" value="&quot;hint&quot;"/>'
            '<let name="propSuffix" value="&quot;meta&quot;"/>'
            '<let name="tokens" value="&quot;alpha  beta&quot;"/>'
            '<assert id="inherit" test="false()"/>'
            '<assert id="own" test="false()" flag="$tokens" role="$ruleRole" '
            'severity="{concat(@kind, &quot;-level&quot;)}" diagnostics="d" properties="prop"/>'
            "</rule></pattern>"
            '<group id="g" role="{concat(&quot;g-&quot;, $patternRole)}"/>',
            # A dynamic diagnostic role reaches SVRL only from a 2025-edition
            # schema: the 2016 grammar has no role on svrl:diagnostic-reference.
            attrs='queryBinding="xslt2" schematronEdition="2025"',
        ),
        b'<root code="X" kind="fatal"/>',
    )

    assert [record.role for record in report.active_patterns] == [
        "pattern-owner",
        "g-pattern-owner",
    ]
    inherited, own = report.outcomes
    assert inherited.flags == ("rule", "one")
    assert inherited.role == "r-owner"
    assert inherited.severity is None
    assert own.flags == ("alpha", "beta")
    assert own.role == "owner"
    assert own.severity == "fatal-level"
    assert own.diagnostics[0].role == "hint"
    assert own.diagnostics[0].message.text == "diag X"
    assert own.properties[0].role == "p-meta"
    assert own.properties[0].scheme == "urn:meta"
    assert report.is_valid is False
    svrl = report.to_svrl()
    assert 'severity="fatal-level"' in svrl
    assert 'flag="alpha beta"' in svrl
    assert 'role="hint"' in svrl
    assert 'role="p-meta"' in svrl
    assert 'role="pattern-owner"' in svrl
    assert 'role="g-pattern-owner"' in svrl
    payload = json.loads(report.to_json())
    assert [record["role"] for record in payload["active_patterns"]] == [
        "pattern-owner",
        "g-pattern-owner",
    ]

    issues = report.to_validation_report().issues
    assert [issue.code for issue in issues] == [
        "schematron-failed-assert",
        "schematron-failed-assert",
    ]
    assert [issue.severity.value for issue in issues] == ["error", "error"]


def _case_text_value_templates(tmp_path: Path) -> None:
    del tmp_path
    body = (
        '<pattern id="p"><rule context="/root">'
        '<assert id="a" test="false()">Item { @code } {{literal}} {1 + 1}</assert>'
        "</rule></pattern>"
    )

    xslt3 = _pipeline(_schema(body, attrs='queryBinding="xslt3"'), b'<root code="x"/>')
    assert xslt3.outcomes[0].message.text == "Item x {literal} 2"

    for binding in ("xslt", "xslt2"):
        report = _pipeline(
            _schema(body, attrs=f'queryBinding="{binding}"'),
            b'<root code="x"/>',
        )
        assert report.outcomes[0].message.text == "Item { @code } {{literal}} {1 + 1}"


def _case_groups(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<pattern id="ordinary">'
            '<rule id="first" context="item"><assert id="ordinary-first" test="false()"/></rule>'
            '<rule id="shadowed" context="item"><assert id="ordinary-shadowed" test="false()"/></rule>'
            "</pattern>"
            '<group id="g">'
            '<rule id="ga" context="item"><assert id="ga-check" test="false()"/></rule>'
            '<rule id="gb" context="item"><assert id="gb-check" test="false()"/></rule>'
            "</group>"
            '<group id="empty"/>'
        ),
        b"<root><item/></root>",
    )

    assert [(pattern.pattern_id, pattern.kind) for pattern in report.active_patterns] == [
        ("ordinary", "pattern"),
        ("g", "group"),
        ("empty", "group"),
    ]
    assert [outcome.check_id for outcome in report.outcomes] == [
        "ordinary-first",
        "ga-check",
        "gb-check",
    ]
    assert [rule.rule_id for rule in report.fired_rules] == ["first", "ga", "gb"]
    svrl = report.to_svrl()
    assert "<svrl:active-group" in svrl
    assert 'id="empty"' in svrl


def _case_visit_each(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<pattern id="p"><rule id="r" context="/root" visit-each="(item, 3)">'
            '<report id="node" test=". instance of element()"><value-of select="string(.)"/></report>'
            '<assert id="atomic" test=". instance of element()">not a node</assert>'
            "</rule></pattern>",
            attrs='queryBinding="xslt2"',
        ),
        b"<root><item>value</item></root>",
    )

    root = report.instance.root_element
    item = root.children[0]
    fired = report.fired_rules[0]
    node_outcome, atomic_outcome = report.outcomes

    assert fired.context is root
    assert fired.visit_each_source == "(item, 3)"
    assert fired.visited_count == 2
    assert fired.visited_preview[0] is item
    assert isinstance(fired.visited_preview[1], XdmAtomic)

    assert node_outcome.context is root
    assert node_outcome.visited is item
    assert node_outcome.visited_ordinal == 0
    assert node_outcome.subjects == (item,)
    assert node_outcome.primary_subject is item
    assert node_outcome.message.text == "value"

    assert atomic_outcome.context is root
    assert isinstance(atomic_outcome.visited, XdmAtomic)
    assert atomic_outcome.visited_ordinal == 1
    assert atomic_outcome.subjects == ()
    assert atomic_outcome.primary_subject is root
    assert report.is_valid is False

    payload = json.loads(report.to_json())
    node_json = _outcome(payload, 0)["visited"]
    atomic_json = _outcome(payload, 1)["visited"]
    assert node_json == {
        "ordinal": 0,
        "path": "/root[1]/item[1]",
        "document_uri": None,
        "span": node_json["span"],
        "instance_node": True,
        "value": None,
    }
    assert node_json["span"] is not None
    assert atomic_json["ordinal"] == 1
    assert atomic_json["path"] is None
    assert atomic_json["instance_node"] is False
    assert atomic_json["value"] == "3"
    assert 'visit-each="(item, 3)"' in report.to_svrl()


def _case_phase_when(tmp_path: Path) -> None:
    del tmp_path
    selected_source = _schema(
        '<phase id="never" when="false()"><active pattern="p1"/></phase>'
        '<phase id="dynamic" when="/root/@mode = &quot;on&quot;"><active pattern="p2"/></phase>'
        '<phase id="explode" when="1 div 0"><active pattern="p3"/></phase>'
        '<pattern id="p1"><rule context="/root"><report id="r1" test="true()"/></rule></pattern>'
        '<pattern id="p2"><rule context="/root"><report id="r2" test="true()"/></rule></pattern>'
        '<pattern id="p3"><rule context="/root"><report id="r3" test="true()"/></rule></pattern>',
        attrs='queryBinding="xslt2"',
    )
    selected = compile_schematron(selected_source).validate(b'<root mode="on"/>', phase="#ANY")

    assert selected.phase == "#ANY"
    assert selected.resolved_phase == "dynamic"
    assert [outcome.check_id for outcome in selected.outcomes] == ["r2"]
    assert [pattern.pattern_id for pattern in selected.active_patterns] == ["p2"]

    fallback_source = _schema(
        '<phase id="never" when="false()"><active pattern="p1"/></phase>'
        '<phase id="dynamic" when="/root/@mode = &quot;on&quot;"><active pattern="p2"/></phase>'
        '<pattern id="p1"><rule context="/root"><report id="r1" test="true()"/></rule></pattern>'
        '<pattern id="p2"><rule context="/root"><report id="r2" test="true()"/></rule></pattern>',
        attrs='queryBinding="xslt2"',
    )
    fallback_schema = compile_schematron(fallback_source)
    fallback = fallback_schema.validate(b'<root mode="off"/>', phase="#ANY")
    explicit = fallback_schema.validate(b'<root mode="off"/>', phase="never")

    assert fallback.phase == "#ANY"
    assert fallback.resolved_phase is None
    assert [pattern.pattern_id for pattern in fallback.active_patterns] == ["p1", "p2"]
    assert [outcome.check_id for outcome in fallback.outcomes] == ["r1", "r2"]

    assert explicit.resolved_phase == "never"
    assert [outcome.check_id for outcome in explicit.outcomes] == ["r1"]
    assert 'phase="dynamic"' in selected.to_svrl()
    assert 'phase="never"' in explicit.to_svrl()
    assert 'phase="' not in fallback.to_svrl()
    _assert_serializers(selected)
    _assert_serializers(fallback)
    _assert_serializers(explicit)


def _case_phase_from(tmp_path: Path) -> None:
    del tmp_path
    source = _schema(
        '<phase id="bounded" from="//item"><active pattern="p"/></phase>'
        '<pattern id="p"><rule id="r" context="."><assert id="a" test="false()"/></rule></pattern>'
    )
    schema = compile_schematron(source)
    document = XdmDocument.parse(b"<root><a><item/></a><item/></root>")

    full = schema.validate(document, phase="bounded")
    supplied = document.root_element.children[0]
    partial = schema.validate(supplied, phase="bounded")

    assert [outcome.check_id for outcome in full.outcomes] == ["a", "a"]
    assert [outcome.check_id for outcome in partial.outcomes] == ["a"]
    assert partial.outcomes[0].context is supplied.children[0]
    full_roots = full.active_patterns[0].roots
    partial_roots = partial.active_patterns[0].roots
    assert full_roots is not None and len(full_roots) == 2
    assert partial_roots is not None and partial_roots == (supplied.children[0],)
    assert 'phase="bounded"' in full.to_svrl()
    _assert_serializers(full)
    _assert_serializers(partial)


def _case_subordinate_documents(tmp_path: Path) -> None:
    sub = tmp_path / "sub.xml"
    sub.write_text("<root><item/></root>", encoding="utf-8")
    main = tmp_path / "main.xml"
    main.write_text("<root><item/></root>", encoding="utf-8")
    source = _schema(
        '<pattern id="p" documents="&quot;sub.xml&quot;">'
        '<rule id="r" context="/root/item"><assert id="a" test="false()"/></rule>'
        "</pattern>",
        attrs='queryBinding="xslt2"',
    )

    report = _pipeline(source, main)

    assert [pattern.document_uri for pattern in report.active_patterns] == [
        main.resolve().as_uri(),
        sub.resolve().as_uri(),
    ]
    assert [outcome.document_uri for outcome in report.outcomes] == [
        main.resolve().as_uri(),
        sub.resolve().as_uri(),
    ]
    assert report.active_patterns[0].documents_source == '"sub.xml"'
    svrl = report.to_svrl()
    assert svrl.count("<svrl:fired-rule") == 2
    expected_sub = "file:" + urlsplit(sub.resolve().as_uri()).path
    assert f'document="{expected_sub}"' in svrl
    payload = json.loads(report.to_json())
    assert [rule["document_uri"] for rule in payload["fired_rules"]] == [
        main.resolve().as_uri(),
        sub.resolve().as_uri(),
    ]


def _case_validity_and_generic(tmp_path: Path) -> None:
    del tmp_path
    failing = _pipeline(
        _schema(
            '<pattern id="p"><rule context="/root">'
            '<assert id="a" test="false()">assert failed</assert>'
            '<report id="r" test="true()">reported</report>'
            "</rule></pattern>"
        ),
        b"<root/>",
    )
    reporting = _pipeline(
        _schema(
            '<pattern id="p"><rule context="/root">'
            '<report id="r" test="true()">reported</report>'
            "</rule></pattern>"
        ),
        b"<root/>",
    )

    assert failing.is_valid is False
    assert [outcome.kind for outcome in failing.outcomes] == [
        "failed_assert",
        "successful_report",
    ]
    issues = failing.to_validation_report().issues
    assert [(issue.code, issue.severity.value) for issue in issues] == [
        ("schematron-failed-assert", "error"),
        ("schematron-successful-report", "warning"),
    ]
    assert reporting.is_valid is True
    assert reporting.failed_assertions == ()
    assert [issue.code for issue in reporting.to_validation_report().issues] == [
        "schematron-successful-report"
    ]


def _case_svrl_2025(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            "<title>Schema title</title>"
            '<phase id="picked"><active pattern="p"/></phase>'
            '<pattern id="p" role="main" documents="()">'
            "<title>Orders</title>"
            '<rule id="r" context="/root" visit-each="(item, &quot;x&quot;)" '
            'flag="rule-flag" role="rule-role">'
            '<assert id="a" test="false()" flag="fatal warning" role="check-role" '
            'severity="error" xml:lang="en">message</assert>'
            "</rule></pattern>",
            attrs='schematronEdition="2025" schemaVersion="1.0" defaultPhase="picked" '
            'queryBinding="xslt2"',
        ),
        b"<root><item/></root>",
    )

    assert report.resolved_phase == "picked"
    svrl = report.to_svrl()
    root = ET.fromstring(svrl)
    assert root.get("title") == "Schema title"
    assert root.get("schemaVersion") == "1.0"
    assert root.get("schematronEdition") == "2025"
    assert root.get("phase") == "picked"
    [active] = root.findall(f"{{{SVRL}}}active-pattern")
    assert active.get("id") == "p"
    assert active.get("name") == "Orders"
    assert active.get("role") == "main"
    assert active.get("documents") == "()"
    [fired] = root.findall(f"{{{SVRL}}}fired-rule")
    assert fired.get("id") == "r"
    assert fired.get("context") == "/root[1]"
    assert fired.get("visit-each") == '(item, "x")'
    assert fired.get("role") == "rule-role"
    assert fired.get("flag") == "rule-flag"
    assert fired.get("document") is None
    outcomes = root.findall(f"{{{SVRL}}}failed-assert")
    assert len(outcomes) == 2
    assert outcomes[0].get("test") == "false()"
    assert outcomes[0].get("location") == "/root[1]/item[1]"
    assert outcomes[0].get("id") == "a"
    assert outcomes[0].get("role") == "check-role"
    assert outcomes[0].get("flag") == "fatal warning"
    assert outcomes[0].get("severity") == "error"
    assert (
        outcomes[0].find(f"{{{SVRL}}}text").get("{http://www.w3.org/XML/1998/namespace}lang")
        == "en"
    )
    assert outcomes[1].get("location") == "/root[1]"
    assert "svrl:active-group" not in svrl


def _case_error_svrl(tmp_path: Path) -> None:
    schema_path = tmp_path / "bad.sch"
    schema_path.write_text(
        f'<schema xmlns="{NS}" queryBinding="xquery"><pattern id="p">'
        '<rule context="/"><assert test="true()"/></rule></pattern></schema>',
        encoding="utf-8",
    )
    with pytest.raises(SchematronCompileError) as compile_caught:
        compile_schematron(schema_path)
    compile_error = compile_caught.value
    compiled_svrl = schematron_error_to_svrl(compile_error)
    grammar = _svrl()
    assert not grammar.parse(io.StringIO(compiled_svrl), typed=False).report.has_errors
    compiled_root = ET.fromstring(compiled_svrl)
    [compiled_element] = compiled_root.findall(f"{{{SVRL}}}error")
    assert compiled_element.get("document") == compile_error.location.source
    assert compiled_element.get("location") == f"/{{{NS}}}schema[1]"
    assert compiled_element.get("code") is None
    assert compiled_element.text == str(compile_error)
    assert compiled_element.find(f"{{{SVRL}}}text") is None

    schema = compile_schematron(
        _schema(
            '<pattern id="p"><rule context="/root"><assert id="a" test="1 div 0"/></rule></pattern>',
            attrs='queryBinding="xslt2"',
        )
    )
    document = XdmDocument.parse(b"<root/>", document_uri="urn:test:main")
    with pytest.raises(SchematronEvaluationError) as evaluation_caught:
        schema.validate(document)
    evaluation_error = evaluation_caught.value
    evaluation_svrl = schematron_error_to_svrl(evaluation_error)
    assert not grammar.parse(io.StringIO(evaluation_svrl), typed=False).report.has_errors
    evaluation_root = ET.fromstring(evaluation_svrl)
    [evaluation_element] = evaluation_root.findall(f"{{{SVRL}}}error")
    assert evaluation_element.get("document") == "urn:test:main"
    assert evaluation_element.get("location") == "/root[1]"
    assert evaluation_element.get("code") == "FOAR0001"
    assert evaluation_element.text == str(evaluation_error)
    assert evaluation_root.find(f"{{{SVRL}}}active-pattern") is None

    with pytest.raises(TypeError):
        schematron_error_to_svrl(ValueError("not native"))  # type: ignore[arg-type]


def _case_firing_identity_json(tmp_path: Path) -> None:
    del tmp_path
    report = _pipeline(
        _schema(
            '<group id="g">'
            '<rule context="/root"><assert id="a" test="false()">a</assert></rule>'
            '<rule context="/root"><assert id="b" test="false()">b</assert></rule>'
            "</group>"
        ),
        b"<root/>",
    )

    first, second = report.fired_rules
    assert first.rule_id is None and second.rule_id is None
    assert first.firing_id != second.firing_id
    assert [outcome.firing_id for outcome in report.outcomes] == [
        first.firing_id,
        second.firing_id,
    ]
    payload = json.loads(report.to_json())
    assert [rule["firing_id"] for rule in payload["fired_rules"]] == [
        first.firing_id,
        second.firing_id,
    ]
    assert [outcome["firing_id"] for outcome in payload["outcomes"]] == [
        first.firing_id,
        second.firing_id,
    ]
    assert [pattern["kind"] for pattern in payload["active_patterns"]] == ["group"]
    assert report.to_svrl().count("<svrl:fired-rule") == 2


def _case_file_uri(tmp_path: Path) -> None:
    path = tmp_path / "a b#%.xml"
    path.write_text("<root/>", encoding="utf-8")
    report = _pipeline(
        _schema(
            '<pattern id="p"><rule context="/root"><assert id="a" test="false()"/></rule></pattern>'
        ),
        path,
    )

    exact = path.resolve().as_uri()
    assert report.outcomes[0].document_uri == exact
    payload = json.loads(report.to_json())
    assert payload["outcomes"][0]["document_uri"] == exact

    svrl = report.to_svrl()
    root = ET.fromstring(svrl)
    [fired] = root.findall(f"{{{SVRL}}}fired-rule")
    rendered = fired.get("document")
    assert rendered is not None and rendered.startswith("file:/")
    assert "%2520" not in rendered and "%2525" not in rendered and "%2523" not in rendered
    from urllib.parse import unquote

    assert path.resolve() == Path(unquote(urlsplit(rendered).path))

    urn = XdmDocument.parse(b"<root/>", document_uri="urn:test:main")
    urn_report = compile_schematron(
        _schema(
            '<pattern id="p"><rule context="/root"><assert id="a" test="false()"/></rule></pattern>'
        )
    ).validate(urn)
    assert urn_report.outcomes[0].document_uri == "urn:test:main"
    urn_root = ET.fromstring(urn_report.to_svrl())
    assert urn_root.find(f"{{{SVRL}}}fired-rule").get("document") == "urn:test:main"


class _MemoryPolicy:
    """A resource policy over named in-memory bytes."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        try:
            return ResourceData(source, self.files[source])
        except KeyError:
            raise ResourcePolicyError(f"{source} is not authorized") from None

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        del context
        return ET.fromstring(data.content)


def _case_resources(tmp_path: Path) -> None:
    del tmp_path
    schema_url = "https://example.test/root.sch"
    subordinate_url = "https://example.test/sub.xml"
    schema_bytes = _schema(
        f'<pattern id="p" documents="&quot;{subordinate_url}&quot;">'
        '<rule context="/root"><assert id="a" test="false()"/></rule>'
        "</pattern>",
        attrs='queryBinding="xslt2"',
    )
    compile_policy = _MemoryPolicy({schema_url: schema_bytes})
    schema = compile_schematron(schema_url, resource_policy=compile_policy)

    assert compile_policy.reads == [(schema_url, None, "schema")]

    with pytest.raises(SchematronEvaluationError) as denied:
        schema.validate(b"<root/>")
    assert denied.value.stage == "documents"

    validation_policy = _MemoryPolicy({subordinate_url: b"<root/>"})
    report = schema.validate(b"<root/>", resource_policy=validation_policy)
    assert [outcome.document_uri for outcome in report.outcomes] == [
        None,
        subordinate_url,
    ]
    assert validation_policy.reads == [(subordinate_url, None, "instance")]
    _assert_serializers(report)

    with pytest.raises(ResourcePolicyError, match="remote loading needs"):
        schema.validate("https://example.test/missing.xml")


def _case_budgets(tmp_path: Path) -> None:
    del tmp_path
    source = _schema(
        '<pattern id="p"><rule context="/root">'
        '<assert id="a" test="false()"/><assert id="b" test="false()"/>'
        "</rule></pattern>"
    )
    with pytest.raises(SchematronLimitError) as compile_caught:
        compile_schematron(source, limits=SchematronCompileLimits(max_expressions=0))
    assert (
        compile_caught.value.stage,
        compile_caught.value.budget,
        compile_caught.value.configured,
        compile_caught.value.observed,
    ) == ("compile", "max_expressions", 0, 1)

    schema = compile_schematron(source)
    bounded = SchematronValidationLimits(max_outcomes=1)
    with pytest.raises(SchematronLimitError) as validation_caught:
        schema.validate(b"<root/>", limits=bounded)
    assert (
        validation_caught.value.stage,
        validation_caught.value.budget,
        validation_caught.value.configured,
        validation_caught.value.observed,
    ) == ("validate", "max_outcomes", 1, 2)

    exact = schema.validate(b"<root/>", limits=SchematronValidationLimits(max_outcomes=2))
    assert len(exact.outcomes) == 2
    _assert_serializers(exact)


def _case_concurrency(tmp_path: Path) -> None:
    del tmp_path
    source = _schema(
        '<param name="wanted" value="&quot;default&quot;"/>'
        '<pattern id="p"><let name="n" value="string-length($wanted)" as="xs:integer"/>'
        '<rule context="/root"><assert id="match" test="@value = $wanted"/>'
        '<report id="seen" test="true()">'
        '<value-of select="concat($wanted, &quot;:&quot;, $n)"/></report>'
        "</rule></pattern>",
        attrs='queryBinding="xslt2"',
    )
    schema = compile_schematron(source)
    workers = 4
    barrier = Barrier(workers, timeout=60)

    def work(index: int, _barrier: Barrier = barrier) -> tuple[str, str]:
        wanted = f"value-{index}"
        document = XdmDocument.parse(
            f'<root value="{wanted}"/>'.encode(),
            document_uri=f"urn:concurrent:{index}",
        )
        _barrier.wait()
        report = schema.validate(document, parameters={"wanted": wanted})
        default = schema.validate(document)
        assert report.is_valid is True
        assert report.outcomes[0].message.text == f"{wanted}:{len(wanted)}"
        assert default.is_valid is False
        return report.outcomes[0].message.text, document.document_uri or ""

    results = run_workers(barrier, work)

    for index, (message, uri) in enumerate(results):
        wanted = f"value-{index}"
        assert message == f"{wanted}:{len(wanted)}"
        assert uri == f"urn:concurrent:{index}"

    _assert_serializers(
        schema.validate(
            XdmDocument.parse(b'<root value="value-0"/>', document_uri="urn:concurrent:0"),
            parameters={"wanted": "value-0"},
        )
    )


SUPPORTED_CASES = {
    "edition-2025": _case_edition_2025,
    "binding-xslt": _case_binding_xslt,
    "binding-xslt2": _case_binding_xslt2,
    "binding-xslt3": _case_binding_xslt3,
    "hosted-xsl": _case_hosted_xsl,
    "library-source": _case_library_source,
    "internal-extends": _case_internal_extends,
    "top-level-extends": _case_top_level_extends,
    "rules-container": _case_rules_container,
    "abstract-pattern": _case_abstract_pattern,
    "schema-param": _case_schema_params,
    "typed-let": _case_typed_let,
    "dynamic-metadata": _case_dynamic_metadata,
    "text-value-templates": _case_text_value_templates,
    "groups": _case_groups,
    "visit-each": _case_visit_each,
    "phase-when": _case_phase_when,
    "phase-from": _case_phase_from,
    "subordinate-documents": _case_subordinate_documents,
    "validity-and-generic": _case_validity_and_generic,
    "svrl-2025": _case_svrl_2025,
    "error-svrl": _case_error_svrl,
    "firing-identity-json": _case_firing_identity_json,
    "file-uri": _case_file_uri,
    "resources": _case_resources,
    "budgets": _case_budgets,
    "concurrency": _case_concurrency,
}


@pytest.mark.parametrize("row", SUPPORTED_ROWS, ids=lambda row: row.id)
def test_supported_2025_feature(row: FeatureRow, tmp_path: Path) -> None:
    """Run the registered end-to-end case for one supported row."""
    case = SUPPORTED_CASES.get(row.id)
    assert case is not None, f"registry row {row.id!r} has no executed case"
    assert case.__name__ == row.case
    case(tmp_path)


def test_combined_phase_groups_visit_each_and_subordinates(tmp_path: Path) -> None:
    """One validation combines a dynamic phase, from, groups, visit-each, and documents."""
    sub = tmp_path / "sub.xml"
    sub.write_text("<root><item>bad</item></root>", encoding="utf-8")
    main = tmp_path / "main.xml"
    main.write_text(
        '<root mode="on"><chosen><item>ok</item></chosen><item>bad</item></root>',
        encoding="utf-8",
    )
    source = _schema(
        '<phase id="picked" when="/root/@mode = &quot;on&quot;" from="/root/chosen">'
        '<active pattern="p"/><active pattern="g"/></phase>'
        '<pattern id="p" documents="&quot;sub.xml&quot;">'
        '<rule id="pr" context="item" visit-each="(., &quot;atomic&quot;)">'
        '<assert id="pa" test=". = &quot;ok&quot;">item <value-of select="."/></assert>'
        "</rule></pattern>"
        '<group id="g">'
        '<rule id="g1" context="item"><report id="g1r" test="true()"/></rule>'
        '<rule id="g2" context="item"><report id="g2r" test="true()"/></rule>'
        "</group>",
        attrs='queryBinding="xslt2"',
    )

    report = compile_schematron(source).validate(main, phase="#ANY")

    assert report.phase == "#ANY"
    assert report.resolved_phase == "picked"
    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p", "p", "g"]
    primary_p, sub_p, group = report.active_patterns
    assert primary_p.document_uri == main.resolve().as_uri()
    assert sub_p.document_uri == sub.resolve().as_uri()
    assert primary_p.roots == (report.documents[0].root_element.children[0],)
    assert sub_p.roots is None
    assert group.roots == primary_p.roots

    pattern_firings = [rule for rule in report.fired_rules if rule.pattern_id == "p"]
    group_firings = [rule for rule in report.fired_rules if rule.pattern_id == "g"]
    assert [rule.visit_each_source for rule in pattern_firings] == ['(., "atomic")'] * 2
    assert [rule.rule_id for rule in group_firings] == ["g1", "g2"]
    assert len({rule.firing_id for rule in group_firings}) == 2

    assert len(report.failed_assertions) == 3
    assert len(report.successful_reports) == 2
    assert {outcome.document_uri for outcome in report.failed_assertions} == {
        main.resolve().as_uri(),
        sub.resolve().as_uri(),
    }
    assert {outcome.check_id for outcome in report.successful_reports} == {"g1r", "g2r"}

    svrl = report.to_svrl()
    assert 'phase="picked"' in svrl
    assert "<svrl:active-group" in svrl
    assert svrl.count('visit-each="(., &quot;atomic&quot;)"') == 2
    assert 'document="file:' in svrl
    payload = _assert_serializers(report)
    assert payload["resolved_phase"] == "picked"
    assert [pattern["kind"] for pattern in payload["active_patterns"]] == [
        "pattern",
        "pattern",
        "group",
    ]


def test_exact_prefixed_and_trimmed_metadata_references() -> None:
    """Exact variable references are trimmed and may use a prefixed QName."""
    report = _pipeline(
        _schema(
            '<ns prefix="p" uri="urn:meta"/>'
            '<xsl:variable xmlns:p="urn:meta" name="p:roleValue" select="&quot;prefixed&quot;"/>'
            '<pattern id="p"><rule context="/root">'
            '<let name="pad" value="&quot;padded&quot;"/>'
            '<assert id="trimmed" test="false()" role="  $pad  " flag="  $pad  " '
            'severity="$pad"/>'
            '<assert id="prefixed" test="false()" role="$p:roleValue"/>'
            "</rule></pattern>",
            attrs=f'xmlns:xsl="{XSLT}" queryBinding="xslt2"',
        ),
        b"<root/>",
    )

    trimmed, prefixed = report.outcomes
    assert trimmed.role == "padded"
    assert trimmed.flags == ("padded",)
    assert trimmed.severity == "padded"
    assert prefixed.role == "prefixed"


# -- explicit rejections ------------------------------------------------------


def _compile_body(body: str, attrs: str = "") -> None:
    """Compile one schema body that a rejection row expects to fail."""
    compile_schematron(_schema(body, attrs))


def _reject_binding(name: str) -> None:
    _compile_body(
        '<pattern id="p"><rule context="/"><assert test="true()"/></rule></pattern>',
        attrs=f'queryBinding="{name}"',
    )


def _reject_binding_xpath(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xpath")


def _reject_binding_xpath2(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xpath2")


def _reject_binding_xpath3(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xpath3")


def _reject_binding_xquery(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xquery")


def _reject_binding_xquery3(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xquery3")


def _reject_binding_xquery30(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xquery30")


def _reject_binding_xquery31(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xquery31")


def _reject_binding_stx(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("stx")


def _reject_binding_exslt(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("exslt")


def _reject_binding_unknown(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xslt4")


def _reject_binding_qt4(tmp_path: Path) -> None:
    del tmp_path
    _reject_binding("xquery40")


def _reject_edition(tmp_path: Path) -> None:
    del tmp_path
    _compile_body(
        '<pattern id="p"><rule context="/"><assert test="true()"/></rule></pattern>',
        attrs='schematronEdition="2016"',
    )


def _reject_library_standalone(tmp_path: Path) -> None:
    del tmp_path
    compile_schematron(f'<library xmlns="{NS}"/>'.encode())


def _reject_group_in_phase(tmp_path: Path) -> None:
    del tmp_path
    _compile_body(
        '<phase id="p"><group id="g"/></phase>'
        '<pattern id="x"><rule context="/"><assert test="true()"/></rule></pattern>'
    )


def _reject_group_nested(tmp_path: Path) -> None:
    del tmp_path
    _compile_body('<pattern id="p"><group id="g"/></pattern>')


def _reject_rules_misplaced(tmp_path: Path) -> None:
    del tmp_path
    _compile_body('<phase id="p"><rules/></phase><pattern id="x"/>')


def _reject_concrete_param(tmp_path: Path) -> None:
    del tmp_path
    _compile_body('<pattern id="p"><param name="x" value="1"/></pattern>')


def _reject_schema_param_as(tmp_path: Path) -> None:
    del tmp_path
    _compile_body(
        '<param name="x" value="1" as="xs:string"/>'
        '<pattern id="p"><rule context="/"><assert test="true()"/></rule></pattern>'
    )


def _reject_typed_let_on_xslt(tmp_path: Path) -> None:
    del tmp_path
    _compile_body(
        '<let name="x" value="1" as="xs:integer"/>'
        '<pattern id="p"><rule context="/"><assert test="true()"/></rule></pattern>'
    )


def _reject_cross_kind_is_a(tmp_path: Path) -> None:
    del tmp_path
    _compile_body(
        '<pattern abstract="true" id="abs"><rule context="item"><assert test="true()"/></rule></pattern>'
        '<group is-a="abs" id="broken"/>'
    )


def _reject_name_in_diagnostic(tmp_path: Path) -> None:
    del tmp_path
    _compile_body(
        '<diagnostics><diagnostic id="d"><name/></diagnostic></diagnostics>'
        '<pattern id="p"><rule context="/"><assert test="true()"/></rule></pattern>'
    )


def _reject_library_extends_schema(tmp_path: Path) -> None:
    base = tmp_path / "base.sch"
    base.write_text(
        f'<schema xmlns="{NS}"><pattern id="p"><rule context="/">'
        '<assert test="true()"/></rule></pattern></schema>',
        encoding="utf-8",
    )
    library = tmp_path / "library.sch"
    library.write_text(
        f'<library xmlns="{NS}"><extends href="base.sch"/></library>',
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        f'<schema xmlns="{NS}"><include href="library.sch"/></schema>',
        encoding="utf-8",
    )
    compile_schematron(root)


def _reject_message_comment(tmp_path: Path) -> None:
    del tmp_path
    _compile_body(
        '<pattern id="p"><rule context="/"><assert test="true()">'
        "<!--cannot be preserved--></assert></rule></pattern>"
    )


def _reject_message_pi(tmp_path: Path) -> None:
    del tmp_path
    _compile_body(
        '<pattern id="p"><rule context="/"><assert test="true()">'
        "<?cannot preserved?></assert></rule></pattern>"
    )


REJECTED_CASES = {
    "binding-xpath": _reject_binding_xpath,
    "binding-xpath2": _reject_binding_xpath2,
    "binding-xpath3": _reject_binding_xpath3,
    "binding-xquery": _reject_binding_xquery,
    "binding-xquery3": _reject_binding_xquery3,
    "binding-xquery30": _reject_binding_xquery30,
    "binding-xquery31": _reject_binding_xquery31,
    "binding-stx": _reject_binding_stx,
    "binding-exslt": _reject_binding_exslt,
    "binding-unknown": _reject_binding_unknown,
    "binding-qt4": _reject_binding_qt4,
    "edition-unsupported": _reject_edition,
    "library-standalone": _reject_library_standalone,
    "group-in-phase": _reject_group_in_phase,
    "group-nested": _reject_group_nested,
    "rules-misplaced": _reject_rules_misplaced,
    "concrete-param": _reject_concrete_param,
    "schema-param-as": _reject_schema_param_as,
    "typed-let-on-xslt": _reject_typed_let_on_xslt,
    "cross-kind-is-a": _reject_cross_kind_is_a,
    "name-in-diagnostic": _reject_name_in_diagnostic,
    "library-extends-schema": _reject_library_extends_schema,
    "message-comment": _reject_message_comment,
    "message-pi": _reject_message_pi,
}

_REJECTION_TYPES = {
    "SchematronCompileError": SchematronCompileError,
    "SchematronEvaluationError": SchematronEvaluationError,
    "SchematronLimitError": SchematronLimitError,
}


@pytest.mark.parametrize("row", REJECTED_ROWS, ids=lambda row: row.id)
def test_declared_2025_rejection(row: FeatureRow, tmp_path: Path) -> None:
    """Run the registered operation and require its exact typed rejection."""
    case = REJECTED_CASES.get(row.id)
    assert case is not None, f"registry row {row.id!r} has no executed rejection"
    assert case.__name__ == row.case
    error_type = _REJECTION_TYPES[row.error or ""]
    with pytest.raises(error_type, match=row.message or ""):
        case(tmp_path)


def test_registry_and_executed_cases_are_closed() -> None:
    """No registry row or executed case may exist without its counterpart."""
    assert set(SUPPORTED_CASES) == {row.id for row in SUPPORTED_ROWS}
    assert set(REJECTED_CASES) == {row.id for row in REJECTED_ROWS}
    assert len(ROWS) == len({row.id for row in ROWS})
    assert {row.status for row in ROWS} == {"supported", "rejected"}
