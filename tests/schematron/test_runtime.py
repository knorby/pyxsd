"""Native Schematron validation driver and base report model.

The driver opens one expression session per validation, evaluates schema,
phase, pattern, and rule variables in lexical order, then walks the instance's
candidate nodes explicitly.  Each pattern keeps its own first-match identity,
failed assertions and successful reports are retained as outcomes, and a
dynamic evaluation error aborts validation with schema and instance
provenance instead of producing a verdict.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from pyxsd.locations import PathStep
from pyxsd.namespaces import NamespaceContext
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.errors import SchematronEvaluationError, SchematronLimitError
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import (
    ASSERT_NAME,
    LET_NAME,
    PARAM_NAME,
    PHASE_NAME,
    RULE_NAME,
    SCHEMATRON_NS,
    CompiledSchema,
)
from pyxsd.schematron.limits import SchematronValidationLimits
from pyxsd.schematron.model import SchematronReport, node_location_path
from pyxsd.schematron.resources import load_schema_source
from pyxsd.schematron.runtime import validate_xdm
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xslt.errors import XsltError
from pyxsd.xslt.expression_host import HostedSequenceType

NS = SCHEMATRON_NS


def _document(body: str, *, attrs: str = "") -> str:
    return f'<s:schema xmlns:s="{NS}" xmlns:e="urn:example" {attrs}>{body}</s:schema>'


def _compile(body: str, *, attrs: str = "") -> CompiledSchema:
    source = load_schema_source(io.StringIO(_document(body, attrs=attrs)))
    return compile_expanded(expand_abstract(source))


def _instance(xml: bytes) -> XdmDocument:
    return XdmDocument.parse(xml)


# -- basic outcomes -----------------------------------------------------------


def test_assert_false_and_report_true_emit() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="rule" context="/">
            <s:assert id="a" test="false()">must hold</s:assert>
            <s:report id="r" test="true()">found</s:report>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b"<root/>")

    report = validate_xdm(schema, instance)

    assert isinstance(report, SchematronReport)
    assert len(report.outcomes) == 2
    failed, reported = report.outcomes
    assert failed.kind == "failed_assert"
    assert failed.test == "false()"
    assert failed.context is instance
    assert failed.pattern_id == "p"
    assert failed.rule_id == "rule"
    assert failed.check_id == "a"
    assert failed.document_uri == instance.document_uri
    assert reported.kind == "successful_report"
    assert reported.test == "true()"
    assert reported.context is instance
    assert reported.pattern_id == "p"
    assert reported.rule_id == "rule"
    assert reported.check_id == "r"
    assert report.failed_assertions == (failed,)
    assert report.successful_reports == (reported,)
    assert report.is_valid is False
    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p"]
    assert len(report.fired_rules) == 1
    assert report.fired_rules[0].pattern_id == "p"
    assert report.fired_rules[0].rule_id == "rule"
    assert report.fired_rules[0].context is instance


def test_successful_report_does_not_invalidate() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="rule" context="/">
            <s:report id="r" test="true()">found</s:report>
          </s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert report.is_valid is True
    assert report.failed_assertions == ()
    assert len(report.successful_reports) == 1
    assert report.successful_reports[0].kind == "successful_report"


def test_active_pattern_and_fired_rule_are_retained_without_outcomes() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="rule" context="/">
            <s:assert id="a" test="true()">ok</s:assert>
            <s:report id="r" test="false()">not found</s:report>
          </s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert report.outcomes == ()
    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p"]
    assert [rule.rule_id for rule in report.fired_rules] == ["rule"]
    assert report.is_valid is True


# -- rule selection and candidate traversal ----------------------------------


def test_first_matching_rule_wins_per_pattern() -> None:
    schema = _compile(
        """
        <s:pattern id="p1">
          <s:rule id="first" context="/">
            <s:assert id="a1" test="false()"/>
          </s:rule>
          <s:rule id="second" context="*">
            <s:assert id="a2" test="false()"/>
          </s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:rule id="other" context="/">
            <s:assert id="a3" test="false()"/>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b"<root><child/></root>")
    root = instance.root_element
    child = root.children[0]

    report = validate_xdm(schema, instance)

    assert [(o.pattern_id, o.rule_id, o.check_id) for o in report.outcomes] == [
        ("p1", "first", "a1"),
        ("p2", "other", "a3"),
        ("p1", "second", "a2"),
        ("p1", "second", "a2"),
    ]
    assert [rule.context for rule in report.fired_rules] == [
        instance,
        instance,
        root,
        child,
    ]


def test_candidate_node_kinds() -> None:
    schema = _compile(
        """
        <s:pattern id="doc">
          <s:rule context="/"><s:assert id="a-doc" test="false()"/></s:rule>
        </s:pattern>
        <s:pattern id="elem">
          <s:rule context="root"><s:assert id="a-elem" test="false()"/></s:rule>
        </s:pattern>
        <s:pattern id="attr">
          <s:rule context="@attr"><s:assert id="a-attr" test="false()"/></s:rule>
        </s:pattern>
        <s:pattern id="comment">
          <s:rule context="comment()"><s:assert id="a-comment" test="false()"/></s:rule>
        </s:pattern>
        <s:pattern id="pi">
          <s:rule context="processing-instruction('pi')">
            <s:assert id="a-pi" test="false()"/>
          </s:rule>
        </s:pattern>
        <s:pattern id="text">
          <s:rule context="text()"><s:assert id="a-text" test="false()"/></s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b'<?pi data?><!--c--><root attr="v">text</root>')

    report = validate_xdm(schema, instance)

    assert [(outcome.pattern_id, outcome.context.kind) for outcome in report.outcomes] == [
        ("doc", NodeKind.DOCUMENT),
        ("pi", NodeKind.PROCESSING_INSTRUCTION),
        ("comment", NodeKind.COMMENT),
        ("elem", NodeKind.ELEMENT),
        ("attr", NodeKind.ATTRIBUTE),
        ("text", NodeKind.TEXT),
    ]
    attribute = report.outcomes[4].context
    assert attribute is instance.root_element.attribute("attr")
    assert attribute not in instance.root_element.children
    assert report.outcomes[5].context.string_value == "text"


def test_group_fires_every_matching_rule_without_cross_group_shadowing() -> None:
    schema = _compile(
        """
        <s:pattern id="ordinary">
          <s:rule id="first" context="item">
            <s:assert id="ordinary-first" test="false()"/>
          </s:rule>
          <s:rule id="shadowed" context="item">
            <s:assert id="ordinary-shadowed" test="false()"/>
          </s:rule>
        </s:pattern>
        <s:group id="g1">
          <s:rule id="g1a" context="item"><s:assert id="g1a-check" test="false()"/></s:rule>
          <s:rule id="g1b" context="item"><s:assert id="g1b-check" test="false()"/></s:rule>
        </s:group>
        <s:group id="g2">
          <s:rule id="g2a" context="item"><s:assert id="g2a-check" test="false()"/></s:rule>
        </s:group>
        <s:group id="empty"/>
        """
    )
    instance = _instance(b"<root><item/></root>")
    item = instance.root_element.children[0]

    report = validate_xdm(schema, instance)

    assert [(pattern.pattern_id, pattern.kind) for pattern in report.active_patterns] == [
        ("ordinary", "pattern"),
        ("g1", "group"),
        ("g2", "group"),
        ("empty", "group"),
    ]
    assert [
        (outcome.pattern_id, outcome.rule_id, outcome.check_id) for outcome in report.outcomes
    ] == [
        ("ordinary", "first", "ordinary-first"),
        ("g1", "g1a", "g1a-check"),
        ("g1", "g1b", "g1b-check"),
        ("g2", "g2a", "g2a-check"),
    ]
    assert [rule.rule_id for rule in report.fired_rules] == ["first", "g1a", "g1b", "g2a"]
    assert all(rule.context is item for rule in report.fired_rules)
    assert all(outcome.context is item for outcome in report.outcomes)


def test_group_outcomes_are_candidate_major_then_lexical_rule_order() -> None:
    schema = _compile(
        """
        <s:group id="g">
          <s:rule id="a" context="item"><s:assert id="a-check" test="false()"/></s:rule>
          <s:rule id="b" context="item"><s:assert id="b-check" test="false()"/></s:rule>
        </s:group>
        <s:pattern id="ordinary">
          <s:rule id="c" context="item"><s:assert id="c-check" test="false()"/></s:rule>
          <s:rule id="shadowed" context="item">
            <s:assert id="shadowed-check" test="false()"/>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b"<root><item/><item/></root>")
    first, second = instance.root_element.children

    report = validate_xdm(schema, instance)

    assert [outcome.check_id for outcome in report.outcomes] == [
        "a-check",
        "b-check",
        "c-check",
        "a-check",
        "b-check",
        "c-check",
    ]
    assert [outcome.context for outcome in report.outcomes] == [
        first,
        first,
        first,
        second,
        second,
        second,
    ]
    assert [rule.rule_id for rule in report.fired_rules] == ["a", "b", "c", "a", "b", "c"]


def test_group_rules_match_attributes_comments_and_processing_instructions() -> None:
    schema = _compile(
        """
        <s:group id="nodes">
          <s:rule id="attr" context="@id"><s:assert id="attr-check" test="false()"/></s:rule>
          <s:rule id="comment" context="comment()">
            <s:assert id="comment-check" test="false()"/>
          </s:rule>
          <s:rule id="pi" context="processing-instruction('pi')">
            <s:assert id="pi-check" test="false()"/>
          </s:rule>
        </s:group>
        <s:pattern id="ordinary">
          <s:rule id="ordinary-attr" context="@id">
            <s:assert id="ordinary-attr-check" test="false()"/>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b'<?pi data?><!--c--><root id="v"/>')

    report = validate_xdm(schema, instance)

    assert [(outcome.check_id, outcome.context.kind) for outcome in report.outcomes] == [
        ("pi-check", NodeKind.PROCESSING_INSTRUCTION),
        ("comment-check", NodeKind.COMMENT),
        ("attr-check", NodeKind.ATTRIBUTE),
        ("ordinary-attr-check", NodeKind.ATTRIBUTE),
    ]
    assert report.outcomes[0].context is instance.children[0]
    assert report.outcomes[1].context is instance.children[1]
    assert report.outcomes[2].context is instance.root_element.attribute("id")
    assert report.outcomes[3].context is instance.root_element.attribute("id")


def test_group_ids_participate_in_phase_selection() -> None:
    schema = _compile(
        """
        <s:phase id="ph">
          <s:active pattern="g"/>
          <s:active pattern="p"/>
          <s:active pattern="empty"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule id="p-rule" context="/"><s:assert id="p-check" test="false()"/></s:rule>
        </s:pattern>
        <s:group id="g">
          <s:rule id="g-rule" context="/"><s:assert id="g-check" test="false()"/></s:rule>
        </s:group>
        <s:group id="empty"/>
        <s:group id="unselected">
          <s:rule id="x" context="/"><s:assert id="x-check" test="false()"/></s:rule>
        </s:group>
        """,
        attrs='defaultPhase="ph"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert [(pattern.pattern_id, pattern.kind) for pattern in report.active_patterns] == [
        ("p", "pattern"),
        ("g", "group"),
        ("empty", "group"),
    ]
    assert [(outcome.pattern_id, outcome.check_id) for outcome in report.outcomes] == [
        ("p", "p-check"),
        ("g", "g-check"),
    ]


def test_group_lets_are_global_and_each_matching_rule_keeps_its_own_lets() -> None:
    schema = _compile(
        """
        <s:group id="g">
          <s:let name="shared" value="'group'"/>
          <s:rule id="a" context="item">
            <s:let name="local" value="'a'"/>
            <s:report id="ra" test="$shared = 'group' and $local = 'a'">a</s:report>
          </s:rule>
          <s:rule id="b" context="item">
            <s:let name="local" value="'b'"/>
            <s:report id="rb" test="$shared = 'group' and $local = 'b'">b</s:report>
          </s:rule>
        </s:group>
        <s:pattern id="later">
          <s:rule id="uses-group-let" context="item">
            <s:report id="rl" test="$shared = 'group'">later</s:report>
          </s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root><item/></root>"))

    assert [outcome.check_id for outcome in report.outcomes] == ["ra", "rb", "rl"]
    assert [rule.rule_id for rule in report.fired_rules] == ["a", "b", "uses-group-let"]


def test_group_rules_fire_per_document_without_node_identity_collisions(
    tmp_path: Path,
) -> None:
    main = tmp_path / "main.xml"
    main.write_text("<root><item/></root>", encoding="utf-8")
    sub = tmp_path / "sub.xml"
    sub.write_text("<root><item/></root>", encoding="utf-8")
    instance = XdmDocument.parse(main)
    schema = _compile(
        """
        <s:group id="g" documents="'sub.xml'">
          <s:rule id="one" context="item"><s:assert id="one-check" test="false()"/></s:rule>
          <s:rule id="two" context="item"><s:assert id="two-check" test="false()"/></s:rule>
        </s:group>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, instance)

    sub_uri = sub.resolve().as_uri()
    assert [pattern.document_uri for pattern in report.active_patterns] == [
        instance.document_uri,
        sub_uri,
    ]
    assert [pattern.kind for pattern in report.active_patterns] == ["group", "group"]
    assert [(rule.document_uri, rule.rule_id) for rule in report.fired_rules] == [
        (instance.document_uri, "one"),
        (instance.document_uri, "two"),
        (sub_uri, "one"),
        (sub_uri, "two"),
    ]
    assert len({id(rule.context) for rule in report.fired_rules}) == 2
    assert [outcome.document_uri for outcome in report.outcomes] == [
        instance.document_uri,
        instance.document_uri,
        sub_uri,
        sub_uri,
    ]


def test_xdm_node_subtree_uses_supplied_root_for_lets() -> None:
    schema = _compile(
        """
        <s:let name="root_name" value="name(.)"/>
        <s:let name="document_items" value="count(//item)"/>
        <s:pattern id="p">
          <s:let name="pattern_name" value="name(.)"/>
          <s:rule id="r" context="item[ancestor::root]">
            <s:let name="rule_parent" value="name(parent::*)"/>
            <s:assert
              id="provenance"
              test="concat($root_name, '|', $pattern_name, '|', $document_items,
                           '|', $rule_parent) = 'item|item|2|root'"/>
            <s:assert id="bound" test="false()"/>
          </s:rule>
        </s:pattern>
        <s:pattern id="all-items">
          <s:rule context="item"><s:assert id="bounded" test="false()"/></s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b'<root><item id="1"><sub/></item><item id="2"/></root>')
    supplied = instance.root_element.children[0]

    report = validate_xdm(schema, supplied)

    assert [outcome.check_id for outcome in report.outcomes] == ["bound", "bounded"]
    assert all(outcome.context is supplied for outcome in report.outcomes)
    assert all(rule.context is supplied for rule in report.fired_rules)


# -- phases -------------------------------------------------------------------


_PHASE_BODY = """
  <s:phase id="one"><s:active pattern="p1"/></s:phase>
  <s:phase id="two"><s:active pattern="p2"/></s:phase>
  <s:phase id="empty"/>
  <s:pattern id="p1">
    <s:rule context="/"><s:assert id="a1" test="false()"/></s:rule>
  </s:pattern>
  <s:pattern id="p2">
    <s:rule context="/"><s:assert id="a2" test="false()"/></s:rule>
  </s:pattern>
  <s:pattern id="p3">
    <s:rule context="/"><s:assert id="a3" test="false()"/></s:rule>
  </s:pattern>
"""


@pytest.mark.parametrize(
    ("attrs", "phase", "expected"),
    [
        ("", None, ["p1", "p2", "p3"]),
        ("", "#DEFAULT", ["p1", "p2", "p3"]),
        ('defaultPhase="one"', None, ["p1"]),
        ('defaultPhase="one"', "#DEFAULT", ["p1"]),
        ('defaultPhase="one"', "two", ["p2"]),
        ('defaultPhase="one"', "#ALL", ["p1", "p2", "p3"]),
        ("", "empty", []),
    ],
)
def test_phase_default_named_and_all(attrs: str, phase: str | None, expected: list[str]) -> None:
    schema = _compile(_PHASE_BODY, attrs=attrs)

    report = validate_xdm(schema, _instance(b"<root/>"), phase=phase)

    assert [pattern.pattern_id for pattern in report.active_patterns] == expected
    assert [outcome.pattern_id for outcome in report.outcomes] == expected
    assert report.is_valid is (expected == [])


def test_unknown_phase_raises_evaluation_error() -> None:
    schema = _compile(_PHASE_BODY)

    with pytest.raises(SchematronEvaluationError, match="phase"):
        validate_xdm(schema, _instance(b"<root/>"), phase="missing")


def test_phase_when_evaluates_at_the_original_root_with_preceding_root_lets() -> None:
    schema = _compile(
        """
        <s:let name="go" value="/*/@go"/>
        <s:phase id="ph" when="$go = 'yes' and count(/*/*) = 2" from="/root/a">
          <s:active pattern="p"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule id="r" context="item"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b'<root go="yes"><a><item/></a><b/></root>')

    report = validate_xdm(schema, instance, phase="#ANY")

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p"]
    assert [rule.rule_id for rule in report.fired_rules] == ["r"]
    roots = report.active_patterns[0].roots
    assert roots == (instance.root_element.children[0],)
    assert roots[0].document is instance


def test_phase_when_sees_schema_parameters_and_session_overrides() -> None:
    schema = _compile(
        """
        <s:param name="mode" value="'off'"/>
        <s:phase id="on" when="$mode = 'on'"><s:active pattern="p1"/></s:phase>
        <s:phase id="off" when="$mode = 'off'"><s:active pattern="p2"/></s:phase>
        <s:pattern id="p1">
          <s:rule context="/"><s:report id="r1" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:rule context="/"><s:report id="r2" test="true()"/></s:rule>
        </s:pattern>
        """
    )

    selected = validate_xdm(schema, _instance(b"<root/>"), phase="#ANY", parameters={"mode": "on"})
    default = validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")

    assert [outcome.check_id for outcome in selected.outcomes] == ["r1"]
    assert [outcome.check_id for outcome in default.outcomes] == ["r2"]


def test_any_skips_phases_without_when_and_explicit_selection_ignores_the_guard() -> None:
    schema = _compile(
        """
        <s:phase id="open"><s:active pattern="p1"/></s:phase>
        <s:phase id="guarded" when="false()"><s:active pattern="p2"/></s:phase>
        <s:phase id="scanned" when="true()"><s:active pattern="p3"/></s:phase>
        <s:phase id="broken" when="1 div 0"><s:active pattern="p4"/></s:phase>
        <s:pattern id="p1">
          <s:rule context="/"><s:report id="r1" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:rule context="/"><s:report id="r2" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p3">
          <s:rule context="/"><s:report id="r3" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p4">
          <s:rule context="/"><s:report id="r4" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='defaultPhase="guarded" queryBinding="xslt2"',
    )

    explicit = validate_xdm(schema, _instance(b"<root/>"), phase="guarded")
    broken = validate_xdm(schema, _instance(b"<root/>"), phase="broken")
    default = validate_xdm(schema, _instance(b"<root/>"))
    default_token = validate_xdm(schema, _instance(b"<root/>"), phase="#DEFAULT")
    dynamic = validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")

    assert [outcome.check_id for outcome in explicit.outcomes] == ["r2"]
    assert [outcome.check_id for outcome in broken.outcomes] == ["r4"]
    assert [outcome.check_id for outcome in default.outcomes] == ["r2"]
    assert [outcome.check_id for outcome in default_token.outcomes] == ["r2"]
    assert [outcome.check_id for outcome in dynamic.outcomes] == ["r3"]
    assert dynamic.phase == "#ANY"
    assert dynamic.resolved_phase == "scanned"
    assert explicit.resolved_phase == "guarded"


def test_phase_when_dynamic_error_is_operational() -> None:
    schema = _compile(
        """
        <s:phase id="ph" when="1 div 0"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    phase = schema.phases["ph"]

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")

    assert caught.value.stage == "when"
    assert caught.value.code == "FOAR0001"
    assert caught.value.schema_location == phase.origin
    assert caught.value.schema_location is not None
    assert caught.value.schema_location.path[-1] == PathStep(PHASE_NAME, 1)


def test_any_selects_the_first_matching_phase_and_stops_evaluating() -> None:
    schema = _compile(
        """
        <s:phase id="a" when="false()"><s:active pattern="p1"/></s:phase>
        <s:phase id="b" when="true()"><s:active pattern="p2"/></s:phase>
        <s:phase id="c" when="true()"><s:active pattern="p3"/></s:phase>
        <s:phase id="d" when="1 div 0"><s:active pattern="p4"/></s:phase>
        <s:pattern id="p1">
          <s:rule context="/"><s:report id="r1" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:rule context="/"><s:report id="r2" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p3">
          <s:rule context="/"><s:report id="r3" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p4">
          <s:rule context="/"><s:report id="r4" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p2"]
    assert [outcome.check_id for outcome in report.outcomes] == ["r2"]
    assert report.phase == "#ANY"


def test_any_without_a_match_activates_all_patterns_and_keeps_their_outcomes() -> None:
    schema = _compile(
        """
        <s:phase id="never" when="false()">
          <s:let name="phase_danger" value="1 div 0"/>
          <s:active pattern="p"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="false()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p"]
    assert [outcome.check_id for outcome in report.outcomes] == ["a"]
    assert report.is_valid is False
    assert report.phase == "#ANY"
    assert report.resolved_phase is None


def test_any_without_a_match_evaluates_all_pattern_lets() -> None:
    schema = _compile(
        """
        <s:phase id="never" when="false()"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:let name="pattern_danger" value="1 div 0"/>
          <s:rule context="/"><s:report id="r" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")

    assert caught.value.stage == "let"
    assert caught.value.code == "FOAR0001"


def test_any_ignores_a_phase_without_when_before_a_true_condition() -> None:
    schema = _compile(
        """
        <s:phase id="open"><s:active pattern="p1"/></s:phase>
        <s:phase id="dynamic" when="true()"><s:active pattern="p2"/></s:phase>
        <s:pattern id="p1">
          <s:rule context="/"><s:report id="r1" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:rule context="/"><s:report id="r2" test="true()"/></s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p2"]
    assert [outcome.check_id for outcome in report.outcomes] == ["r2"]
    assert report.resolved_phase == "dynamic"


def test_any_with_all_phases_lacking_when_activates_every_pattern() -> None:
    schema = _compile(
        """
        <s:phase id="first"><s:active pattern="p1"/></s:phase>
        <s:phase id="second"><s:active pattern="p2"/></s:phase>
        <s:pattern id="p1">
          <s:rule context="/"><s:report id="r1" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:rule context="/"><s:report id="r2" test="true()"/></s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p1", "p2"]
    assert [outcome.check_id for outcome in report.outcomes] == ["r1", "r2"]
    assert report.phase == "#ANY"
    assert report.resolved_phase is None


def test_any_without_a_match_activates_all_patterns_not_only_the_default() -> None:
    schema = _compile(
        """
        <s:phase id="fallback" when="false()"><s:active pattern="p1"/></s:phase>
        <s:pattern id="p1">
          <s:rule context="/"><s:report id="r1" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:rule context="/"><s:report id="r2" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='defaultPhase="fallback"',
    )

    dynamic = validate_xdm(schema, _instance(b"<root/>"), phase="#ANY")
    everything = validate_xdm(schema, _instance(b"<root/>"), phase="#ALL")

    assert [pattern.pattern_id for pattern in dynamic.active_patterns] == ["p1", "p2"]
    assert [outcome.check_id for outcome in dynamic.outcomes] == ["r1", "r2"]
    assert dynamic.resolved_phase is None
    assert [outcome.check_id for outcome in everything.outcomes] == ["r1", "r2"]


def test_phase_from_limits_candidates_but_not_xpath_navigation() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="/root/a"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule id="outside" context="c">
            <s:report id="outside-seen" test="true()"/>
          </s:rule>
          <s:rule id="inside" context="b">
            <s:report id="outside-nav" test="count(../../c) = 1" subject="../../c"/>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b"<root><a><b/></a><c/></root>")

    report = validate_xdm(schema, instance, phase="ph")

    assert [rule.rule_id for rule in report.fired_rules] == ["inside"]
    assert [outcome.check_id for outcome in report.outcomes] == ["outside-nav"]
    assert node_location_path(report.outcomes[0].primary_subject) == "/root[1]/c[1]"
    roots = report.active_patterns[0].roots
    assert roots == (instance.root_element.children[0],)


@pytest.mark.parametrize(
    ("expression", "expected_roots", "expected_outcomes"),
    [
        ("/root/c", [], []),
        ("/root", ["/root[1]/a[1]"], ["r"]),
        ("/", ["/root[1]/a[1]"], ["r"]),
        ("/root/a", ["/root[1]/a[1]"], ["r"]),
        ("/root/a/b", ["/root[1]/a[1]/b[1]"], ["r"]),
        (
            "(/root | /root/a/b | /root/c | /root/a)",
            ["/root[1]/a[1]", "/root[1]/a[1]/b[1]"],
            ["r"],
        ),
    ],
)
def test_phase_from_roots_are_intersected_with_the_supplied_subtree(
    expression: str, expected_roots: list[str], expected_outcomes: list[str]
) -> None:
    schema = _compile(
        f"""
        <s:phase id="ph" from="{expression}"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="b"><s:report id="r" test="true()"/></s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b"<root><a><b/></a><c/></root>")
    supplied = instance.root_element.children[0]

    report = validate_xdm(schema, supplied, phase="ph")

    roots = report.active_patterns[0].roots
    assert roots is not None
    assert [node_location_path(root) for root in roots] == expected_roots
    assert all(root is supplied or root.document is instance for root in roots)
    assert [outcome.check_id for outcome in report.outcomes] == expected_outcomes
    if expected_outcomes:
        assert report.outcomes[0].context.document is instance
        assert report.outcomes[0].primary_subject.document is instance


def test_phase_from_empty_selection_keeps_the_active_pattern_without_work() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="/root/none"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="false()"/></s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root/>"), phase="ph")

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p"]
    assert report.active_patterns[0].roots == ()
    assert report.fired_rules == ()
    assert report.outcomes == ()
    assert report.is_valid is True


def test_overlapping_from_roots_fire_each_node_once_by_identity() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="(/root/a | //b | /root/a/b)">
          <s:active pattern="g"/>
        </s:phase>
        <s:group id="g">
          <s:rule id="r1" context="b"><s:report id="rep1" test="true()"/></s:rule>
          <s:rule id="r2" context="b"><s:report id="rep2" test="true()"/></s:rule>
        </s:group>
        """
    )
    instance = _instance(b"<root><a><b/></a><a><b/></a></root>")
    first_a, first_b, second_a, second_b = (
        instance.root_element.children[0],
        instance.root_element.children[0].children[0],
        instance.root_element.children[1],
        instance.root_element.children[1].children[0],
    )

    report = validate_xdm(schema, instance, phase="ph")

    assert report.active_patterns[0].roots == (first_a, first_b, second_a, second_b)
    assert [rule.rule_id for rule in report.fired_rules] == ["r1", "r2", "r1", "r2"]
    assert [outcome.check_id for outcome in report.outcomes] == [
        "rep1",
        "rep2",
        "rep1",
        "rep2",
    ]
    assert {id(outcome.context) for outcome in report.outcomes} == {id(first_b), id(second_b)}
    assert [node_location_path(outcome.context) for outcome in report.outcomes] == [
        "/root[1]/a[1]/b[1]",
        "/root[1]/a[1]/b[1]",
        "/root[1]/a[2]/b[1]",
        "/root[1]/a[2]/b[1]",
    ]


def test_overlapping_from_roots_keep_ordinary_pattern_shadowing() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="(/root/a | //b | /root/a/b)">
          <s:active pattern="p"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule id="first" context="b"><s:report id="first-seen" test="true()"/></s:rule>
          <s:rule id="shadowed" context="b"><s:report id="shadowed-seen" test="true()"/></s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b"<root><a><b/></a><a><b/></a></root>")

    report = validate_xdm(schema, instance, phase="ph")

    assert [rule.rule_id for rule in report.fired_rules] == ["first", "first"]
    assert [outcome.check_id for outcome in report.outcomes] == ["first-seen", "first-seen"]
    assert len({id(outcome.context) for outcome in report.outcomes}) == 2


def test_phase_from_rejects_an_atomic_selection() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="1"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), phase="ph")

    assert caught.value.stage == "from"
    assert "must select nodes" in str(caught.value)
    assert caught.value.cause is None


def test_phase_from_dynamic_error_is_operational() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="1 div 0"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), phase="ph")

    assert caught.value.stage == "from"
    assert caught.value.code == "FOAR0001"
    assert caught.value.schema_location is not None
    assert caught.value.schema_location.path[-1] == PathStep(PHASE_NAME, 1)


def test_phase_from_rejects_namespace_nodes_as_validation_roots() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="/root/namespace::*"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(
            schema,
            _instance(b'<root xmlns:e="urn:example"/>'),
            phase="ph",
        )

    assert caught.value.stage == "from"
    assert "namespace" in str(caught.value)
    assert caught.value.cause is None


def test_phase_from_rejects_a_foreign_document_with_typed_provenance() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="parse-xml('&lt;x/&gt;')">
          <s:active pattern="p"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), phase="ph")

    assert caught.value.stage == "from"
    assert "document" in str(caught.value)
    assert caught.value.schema_location is not None
    assert caught.value.schema_location.path[-1] == PathStep(PHASE_NAME, 1)


def test_phase_from_rejects_a_detached_let_node_as_foreign() -> None:
    schema = _compile(
        """
        <s:let name="detached" as="element()"><e:x/></s:let>
        <s:phase id="ph" from="$detached"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), phase="ph")

    assert caught.value.stage == "from"
    assert "document" in str(caught.value)


def test_from_applies_only_to_a_selected_named_or_default_phase() -> None:
    body = """
        <s:phase id="ph" from="/root/a"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="c"><s:report id="r" test="true()"/></s:rule>
        </s:pattern>
    """
    schema = _compile(body)
    defaulted = _compile(body, attrs='defaultPhase="ph"')
    instance = _instance(b"<root><a><b/></a><c/></root>")

    bare_default = validate_xdm(schema, instance, phase="#DEFAULT")
    bare_all = validate_xdm(schema, instance, phase="#ALL")
    named = validate_xdm(schema, instance, phase="ph")
    implicit_default = validate_xdm(defaulted, instance)
    token_default = validate_xdm(defaulted, instance, phase="#DEFAULT")

    assert [outcome.check_id for outcome in bare_default.outcomes] == ["r"]
    assert [outcome.check_id for outcome in bare_all.outcomes] == ["r"]
    assert named.outcomes == ()
    assert named.active_patterns[0].roots == (instance.root_element.children[0],)
    assert implicit_default.outcomes == ()
    assert token_default.outcomes == ()


def test_all_ignores_a_phase_from_and_keeps_every_pattern_once() -> None:
    schema = _compile(
        """
        <s:phase id="ph" from="/root/a">
          <s:let name="phase_only" value="'phase'"/>
          <s:active pattern="p"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule context="c"><s:report id="r" test="true()"/></s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root><a/><c/></root>"), phase="#ALL")

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p"]
    assert report.active_patterns[0].roots is None
    assert [outcome.check_id for outcome in report.outcomes] == ["r"]


# -- lexical variables --------------------------------------------------------


def test_let_root_rule_lexical_and_pattern_global_visibility() -> None:
    schema = _compile(
        """
        <s:let name="schema_name" value="name(/*)"/>
        <s:phase id="ph">
          <s:let name="phase_name" value="concat($schema_name, '-phase')"/>
          <s:active pattern="p2"/>
        </s:phase>
        <s:pattern id="p1">
          <s:let name="pattern_context" value="name(/*)"/>
          <s:let name="pattern_one"
                 value="concat($phase_name, '-', $pattern_context, '-one')"/>
          <s:rule id="inactive" context="item">
            <s:assert id="never" test="false()"/>
          </s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:let name="wanted" value="'x'"/>
          <s:let name="pattern_two" value="concat($pattern_one, '-two')"/>
          <s:rule id="active" context="/root/item[@id = $wanted]">
            <s:let name="rule_name" value="concat($pattern_two, '-', name(.))"/>
            <s:assert
              id="a"
              test="concat($schema_name, '|', $phase_name, '|', $pattern_two, '|',
                           $rule_name, '|', $wanted)
                    = 'root|root-phase|root-phase-root-one-two|root-phase-root-one-two-item|x'"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='defaultPhase="ph"',
    )

    report = validate_xdm(schema, _instance(b'<root><item id="x"/></root>'))

    assert report.is_valid is True
    assert report.outcomes == ()
    assert [rule.rule_id for rule in report.fired_rules] == ["active"]


def test_phase_lets_are_absent_outside_a_selected_phase() -> None:
    schema = _compile(
        """
        <s:phase id="ph">
          <s:let name="phase_only" value="'phase'"/>
          <s:active pattern="p"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="$phase_only = 'phase'"/>
          </s:rule>
        </s:pattern>
        """
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), phase="#ALL")

    assert caught.value.code == "XPST0008"
    assert caught.value.check_id == "a"


@pytest.mark.parametrize(
    ("binding", "expression"),
    [
        ("xslt", "string($frag) = 'text'"),
        ("xslt2", "string($frag) = 'text' and count($frag/e:v) = 1"),
    ],
)
def test_element_content_let_builds_a_value(binding: str, expression: str) -> None:
    schema = _compile(
        f"""
        <s:ns prefix="e" uri="urn:example"/>
        <s:let name="frag"><e:v a="1">text</e:v></s:let>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="{expression}"/>
          </s:rule>
        </s:pattern>
        """,
        attrs=f'queryBinding="{binding}"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert report.is_valid is True
    assert report.outcomes == ()


@pytest.mark.parametrize("binding", ["xslt", "xslt2"])
def test_element_content_let_keeps_mixed_text(binding: str) -> None:
    schema = _compile(
        """
        <s:let name="frag">before<e:v>inner</e:v>after</s:let>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="string($frag) = 'beforeinnerafter'"/>
          </s:rule>
        </s:pattern>
        """,
        attrs=f'queryBinding="{binding}"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert report.is_valid is True
    assert report.outcomes == ()


# -- dynamic errors -----------------------------------------------------------


def test_dynamic_test_error_is_not_a_failed_assert() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="rule" context="/root">
            <s:assert id="a" test="1 div 0">bad</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root/>")

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.code == "FOAR0001"
    assert error.stage == "check"
    assert error.pattern_id == "p"
    assert error.rule_id == "rule"
    assert error.check_id == "a"
    assert error.location is not None
    assert error.schema_location is not None
    assert isinstance(error.__cause__, XsltError)
    assert "pattern" in str(error)
    assert "rule" in str(error)
    assert "'a'" in str(error)


def test_let_error_reports_no_check_provenance() -> None:
    schema = _compile(
        """
        <s:let name="bad" value="1 div 0"/>
        <s:pattern id="p">
          <s:rule id="r" context="/">
            <s:assert id="a" test="true()"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "let"
    assert error.pattern_id is None
    assert error.rule_id is None
    assert error.check_id is None
    assert error.location is not None and error.location.path == ()
    assert error.schema_location is not None


def test_dynamic_attribute_test_error_has_attribute_location() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="rule" context="@attr">
            <s:assert id="a" test="1 div 0">bad</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b'<root attr="v"/>'))

    error = caught.value
    assert error.location is not None
    assert error.location.attribute == "attr"
    assert "/@attr" in str(error)


def test_rule_context_error_is_an_evaluation_error() -> None:
    schema = _compile(
        """
        <s:phase id="ph">
          <s:let name="phase_only" value="'x'"/>
          <s:active pattern="p"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule id="rule" context="item[@id = $phase_only]">
            <s:assert id="a" test="true()"/>
          </s:rule>
        </s:pattern>
        """
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root><item/></root>"), phase="#ALL")

    error = caught.value
    assert error.stage == "context"
    assert error.code == "XPST0008"
    assert error.pattern_id == "p"
    assert error.rule_id == "rule"
    assert error.check_id is None
    assert error.location is not None and error.location.path == ()
    assert "<memory>#" in str(error)
    assert error.schema_location is not None


# -- resource-policy refusals ------------------------------------------------


DENIED = "https://example.test/denied.xml"


class _DenyPolicy:
    """Refuse every subordinate read and record the attempt."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        raise ResourcePolicyError(f"the resource {source!r} is denied")

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        raise AssertionError("a refused read is never parsed")


@pytest.mark.parametrize(
    ("body", "stage", "rule_id", "check_id"),
    [
        (
            f'<s:pattern id="p"><s:let name="x" value="doc(\'{DENIED}\')"/>'
            '<s:rule id="rule" context="/root"><s:assert id="a" test="true()"/></s:rule></s:pattern>',
            "let",
            None,
            None,
        ),
        (
            f'<s:pattern id="p"><s:rule id="rule" context="/root[doc(\'{DENIED}\')]">'
            '<s:assert id="a" test="false()">t</s:assert></s:rule></s:pattern>',
            "context",
            "rule",
            None,
        ),
        (
            f'<s:pattern id="p"><s:rule id="rule" context="/root">'
            f'<s:assert id="a" test="doc(\'{DENIED}\')/x = 1">t</s:assert></s:rule></s:pattern>',
            "check",
            "rule",
            "a",
        ),
        (
            f'<s:pattern id="p"><s:rule id="rule" context="/root">'
            f'<s:assert id="a" test="false()" subject="doc(\'{DENIED}\')/x">t</s:assert></s:rule></s:pattern>',
            "subject",
            "rule",
            "a",
        ),
    ],
    ids=["let", "context", "check", "subject"],
)
def test_a_refused_document_read_is_an_evaluation_error_with_provenance(
    body: str, stage: str, rule_id: str | None, check_id: str | None
) -> None:
    schema = _compile(body, attrs='queryBinding="xslt2"')
    policy = _DenyPolicy()

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), resource_policy=policy)

    error = caught.value
    # The refusal keeps its own identity as the cause and carries no XSLT code.
    assert error.code is None
    assert isinstance(error.__cause__, ResourcePolicyError)
    assert (error.stage, error.pattern_id, error.rule_id, error.check_id) == (
        stage,
        "p",
        rule_id,
        check_id,
    )
    assert error.schema_location is not None
    assert "denied" in str(error)
    assert [(source, purpose) for source, _, purpose in policy.reads] == [(DENIED, "instance")]


def test_a_refused_context_document_is_never_a_non_match() -> None:
    body = f"""
    <s:pattern id="p">
      <s:rule id="rule" context="/root[doc('{DENIED}')]">
        <s:assert id="a" test="false()">t</s:assert>
      </s:rule>
    </s:pattern>
    """
    schema = _compile(body, attrs='queryBinding="xslt2"')

    # Without a policy the remote document is an ordinary dynamic error inside
    # a predicate, which XSLT masking turns into a non-match.
    report = validate_xdm(schema, _instance(b"<root/>"))
    assert report.is_valid is True
    assert report.fired_rules == ()

    # A policy's refusal of the same read is not a pattern failure.
    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), resource_policy=_DenyPolicy())
    assert (caught.value.stage, caught.value.code) == ("context", None)


# -- budgets and input contracts ---------------------------------------------


_TWO_ASSERTS = """
  <s:pattern id="p">
    <s:rule context="/">
      <s:assert id="a1" test="false()"/>
      <s:assert id="a2" test="false()"/>
    </s:rule>
  </s:pattern>
"""


@pytest.mark.parametrize(
    ("max_outcomes", "raises", "observed"),
    [
        (0, True, 1),
        (1, True, 2),
        (2, False, None),
    ],
)
def test_max_outcomes_bounds_produced_outcomes(
    max_outcomes: int, raises: bool, observed: int | None
) -> None:
    schema = _compile(_TWO_ASSERTS)
    limits = SchematronValidationLimits(max_outcomes=max_outcomes)

    if raises:
        with pytest.raises(SchematronLimitError) as caught:
            validate_xdm(schema, _instance(b"<root/>"), limits=limits)
        assert caught.value.stage == "validate"
        assert caught.value.budget == "max_outcomes"
        assert caught.value.observed == observed
    else:
        report = validate_xdm(schema, _instance(b"<root/>"), limits=limits)
        assert len(report.outcomes) == 2


@pytest.mark.parametrize(
    ("schema", "instance", "limits", "message"),
    [
        ("not a schema", None, None, "CompiledSchema"),
        (None, "not an instance", None, "XdmDocument or XdmNode"),
        (None, None, "not limits", "SchematronValidationLimits"),
    ],
)
def test_validation_rejects_wrong_input_types(
    schema: object, instance: object, limits: object, message: str
) -> None:
    compiled = _compile(_TWO_ASSERTS)
    document = _instance(b"<root/>")
    actual_schema = compiled if schema is None else schema
    actual_instance = document if instance is None else instance
    actual_limits = limits

    with pytest.raises(TypeError, match=message):
        validate_xdm(actual_schema, actual_instance, limits=actual_limits)  # type: ignore[arg-type]


# -- 2025 typed variables -----------------------------------------------------


def test_typed_let_coerces_value_and_optional_cardinality() -> None:
    schema = _compile(
        """
        <s:let name="n" value="3" as="xs:integer"/>
        <s:let name="maybe" value="()" as="xs:integer?"/>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="$n = 3 and empty($maybe) and $n instance of xs:integer"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert report.is_valid is True


@pytest.mark.parametrize("binding", ["xslt2", "xslt3"])
def test_typed_element_content_is_a_sequence_constructor_not_a_document(
    binding: str,
) -> None:
    schema = _compile(
        """
        <s:let name="item" as="element()"><e:item a="1">text</e:item></s:let>
        <s:let name="text" as="xs:string"><e:item a="1">text</e:item></s:let>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="$item instance of element() and $item/@a = '1' and $text = 'text'"/>
            <s:assert id="b" test="count($item) = 1"/>
          </s:rule>
        </s:pattern>
        """,
        attrs=f'queryBinding="{binding}"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert report.is_valid is True


@pytest.mark.parametrize(
    ("value", "as_source"),
    [
        ("'not a number'", "xs:integer"),
        ("(1, 2)", "xs:integer"),
        ("()", "xs:string"),
    ],
)
def test_typed_let_type_or_cardinality_failure_is_operational(value: str, as_source: str) -> None:
    schema = _compile(
        f"""
        <s:let name="bad" value="{value}" as="{as_source}"/>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "let"
    assert error.code == "XTTE0570"
    assert error.schema_location is not None
    assert error.schema_location.path[-1].name == LET_NAME
    assert error.pattern_id is None
    assert error.rule_id is None


def test_typed_let_expression_failure_keeps_let_provenance() -> None:
    schema = _compile(
        """
        <s:let name="bad" value="1 div 0" as="xs:integer"/>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "let"
    assert error.code == "FOAR0001"
    assert error.schema_location is not None
    assert error.schema_location.path[-1].name == LET_NAME


def test_rule_lets_shadow_global_pattern_and_parameter_values() -> None:
    schema = _compile(
        """
        <s:param name="v" value="'parameter'"/>
        <s:let name="global" value="'global'"/>
        <s:pattern id="p">
          <s:let name="shadowed" value="'pattern'"/>
          <s:rule id="inner" context="/root">
            <s:let name="v" value="'rule'"/>
            <s:let name="shadowed" value="'rule-pattern'"/>
            <s:let name="local" value="$v"/>
            <s:assert id="a" test="$local = 'rule' and $shadowed = 'rule-pattern' and $global = 'global'"/>
          </s:rule>
          <s:rule id="outer" context="/root/item">
            <s:assert id="b" test="$shadowed = 'pattern' and $v = 'parameter'"/>
          </s:rule>
        </s:pattern>
        <s:pattern id="q">
          <s:rule id="parameter" context="/root">
            <s:assert id="c" test="$v = 'parameter'"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root><item/></root>"))

    assert report.is_valid is True
    assert [outcome.check_id for outcome in report.outcomes] == []


# -- 2025 schema parameters ---------------------------------------------------


def test_schema_parameter_default_evaluates_at_the_instance_root() -> None:
    schema = _compile(
        """
        <s:param name="wanted" value="/root/@wanted"/>
        <s:pattern id="p">
          <s:rule context="/root/item">
            <s:assert id="a" test="@code = $wanted">wrong code</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b'<root wanted="x"><item code="x"/></root>'))

    assert report.is_valid is True
    assert schema.parameters["wanted"].value.source == "/root/@wanted"


def test_schema_parameter_override_supplies_an_xdm_value() -> None:
    schema = _compile(
        """
        <s:param name="limit" value="1"/>
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert id="a" test="count(item) &lt;= $limit">too many</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root><item/><item/></root>")

    default = validate_xdm(schema, instance)
    overridden = validate_xdm(schema, instance, parameters={"limit": 2})

    assert default.is_valid is False
    assert overridden.is_valid is True


def test_schema_parameter_defaults_see_earlier_parameters() -> None:
    schema = _compile(
        """
        <s:param name="base" value="2"/>
        <s:param name="twice" value="$base * 2"/>
        <s:let name="derived" value="$twice + 1"/>
        <s:pattern id="p">
          <s:rule context="/">
            <s:let name="local" value="$derived * 2"/>
            <s:assert id="a" test="$local = 10"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    assert validate_xdm(schema, _instance(b"<root/>")).is_valid is True


def test_parameter_override_replaces_a_default_visible_to_later_defaults() -> None:
    schema = _compile(
        """
        <s:param name="base" value="2"/>
        <s:param name="twice" value="$base * 2"/>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="$twice = 10"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    assert validate_xdm(schema, _instance(b"<root/>"), parameters={"base": 5}).is_valid is True


def test_external_parameters_are_typed_required_and_session_local() -> None:
    schema = _compile(
        """
        <s:param name="wanted" value="'default'"/>
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert id="a" test="@value = $wanted">wrong value</s:assert>
            <s:report id="r" test="true()"><s:value-of select="$wanted"/></s:report>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b'<root value="default"/>')

    first = validate_xdm(schema, instance, parameters={"wanted": "one"})
    second = validate_xdm(schema, instance)
    third = validate_xdm(schema, instance, parameters={"wanted": "three"})

    assert first.is_valid is False
    assert second.is_valid is True
    assert third.is_valid is False
    assert [outcome.message.text for outcome in first.successful_reports] == ["one"]
    assert [outcome.message.text for outcome in second.successful_reports] == ["default"]
    assert [outcome.message.text for outcome in third.successful_reports] == ["three"]
    assert first.outcomes[0].message.text == "wrong value"


def test_parameter_override_must_name_a_declared_parameter() -> None:
    schema = _compile(
        '<s:param name="known" value="1"/>'
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()"/></s:rule></s:pattern>'
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), parameters={"unknown": 1})

    error = caught.value
    assert error.stage == "parameters"
    assert "unknown" in str(error)
    assert error.schema_location is None


def test_parameter_override_rejects_unsupported_python_values() -> None:
    schema = _compile(
        '<s:param name="known" value="1"/>'
        '<s:pattern id="p"><s:rule context="/"><s:assert test="$known = 1"/></s:rule></s:pattern>'
    )

    for value in ({"a": 1}, [1, {"a": 2}], {1, 2}, None, object()):
        with pytest.raises(SchematronEvaluationError) as caught:
            validate_xdm(schema, _instance(b"<root/>"), parameters={"known": value})  # type: ignore[dict-item]
        error = caught.value
        assert error.stage == "parameters"
        assert error.schema_location is not None
        assert error.schema_location.path[-1].name == PARAM_NAME
        assert isinstance(error.cause, TypeError)


def test_parameter_override_rejects_non_mapping_and_non_string_names() -> None:
    schema = _compile(
        '<s:param name="known" value="1"/>'
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()"/></s:rule></s:pattern>'
    )

    with pytest.raises(TypeError, match="mapping"):
        validate_xdm(schema, _instance(b"<root/>"), parameters=[1])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="names must be strings"):
        validate_xdm(schema, _instance(b"<root/>"), parameters={1: 2})  # type: ignore[dict-item]


def test_parameter_default_evaluation_error_keeps_declaration_provenance() -> None:
    schema = _compile(
        """
        <s:param name="broken" value="1 div 0"/>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "parameters"
    assert error.code == "FOAR0001"
    assert error.schema_location is not None
    assert error.schema_location.path[-1].name == PARAM_NAME


@pytest.mark.parametrize("value", ["2", 2, 2.0])
def test_parameter_override_passes_through_host_value_conversion(value: object) -> None:
    schema = _compile(
        '<s:param name="n" value="1"/>'
        '<s:pattern id="p"><s:rule context="/"><s:assert test="$n = 2"/></s:rule></s:pattern>'
    )

    assert validate_xdm(schema, _instance(b"<root/>"), parameters={"n": value}).is_valid is True


# -- 2025 dynamic check metadata ----------------------------------------------


def test_dynamic_flag_role_and_severity_use_variable_and_avt_forms() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:let name="tokens" value="'alpha  beta'"/>
            <s:let name="owner" value="'team'"/>
            <s:assert id="direct" test="false()" flag="$tokens" role="$owner" severity="warning"/>
            <s:assert id="templated" test="false()" flag="x {20 div 2} y"
                      role="r-{@kind}" severity="{concat(@kind, '-level')}"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b'<root kind="fatal"/>'))

    direct, templated = report.outcomes
    assert direct.flags == ("alpha", "beta")
    assert direct.role == "team"
    assert direct.severity == "warning"
    assert templated.flags == ("x", "10", "y")
    assert templated.role == "r-fatal"
    assert templated.severity == "fatal-level"


def test_escaped_braces_are_literal_in_dynamic_metadata() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="false()" flag="a{{b}} c" role="{{role}}"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    outcome = validate_xdm(schema, _instance(b"<root/>")).outcomes[0]

    assert outcome.flags == ("a{b}", "c")
    assert outcome.role == "{role}"


def test_empty_dynamic_flag_is_no_tokens() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:let name="nothing" value="()"/>
            <s:assert id="a" test="false()" flag="$nothing"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    assert validate_xdm(schema, _instance(b"<root/>")).outcomes[0].flags == ()


@pytest.mark.parametrize("attribute", ["flag", "role", "severity"])
def test_dynamic_metadata_error_is_operational(attribute: str) -> None:
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:assert id="a" test="false()" {attribute}="{{1 div 0}}"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == attribute
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.rule_id == "r"
    assert error.check_id == "a"
    assert error.schema_location is not None


def test_direct_variable_metadata_without_a_string_value_is_operational() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:let name="m" value="map{}"/>
            <s:assert id="a" test="false()" flag="$m"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    assert caught.value.stage == "flag"
    assert caught.value.code == "FOTY0013"


@pytest.mark.parametrize(
    ("kind", "check", "severity", "flag", "issue_code", "issue_severity"),
    [
        ("assert", "false()", "fatal", "fatal", "schematron-failed-assert", "error"),
        ("assert", "false()", "info", "info", "schematron-failed-assert", "error"),
        ("report", "true()", "error", "error", "schematron-successful-report", "warning"),
        ("report", "true()", "arbitrary", "arbitrary", "schematron-successful-report", "warning"),
    ],
)
def test_dynamic_metadata_does_not_change_validity_or_issue_severity(
    kind: str,
    check: str,
    severity: str,
    flag: str,
    issue_code: str,
    issue_severity: str,
) -> None:
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule context="/">
            <s:{kind} id="a" test="{check}" severity="{severity}" flag="{flag}">message</s:{kind}>
          </s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root/>"))
    issues = report.to_validation_report().issues

    assert report.is_valid is (kind == "report")
    assert [outcome.kind for outcome in report.outcomes] == [
        "failed_assert" if kind == "assert" else "successful_report"
    ]
    assert [issue.code for issue in issues] == [issue_code]
    assert [issue.severity.value for issue in issues] == [issue_severity]
    assert report.outcomes[0].flags == (flag,)
    assert report.outcomes[0].severity == severity


# -- 2025 text value templates in messages ------------------------------------


def test_xslt3_message_text_interpolates_templates_variables_and_current() -> None:
    schema = _compile(
        """
        <s:let name="unit" value="'kg'"/>
        <s:pattern id="p">
          <s:rule id="r" context="/root/item">
            <s:assert id="a" test="false()">Item { @code } weighs { @weight } { $unit }
              at { string(current()/@code) }</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    report = validate_xdm(schema, _instance(b'<root><item code="x" weight="3"/></root>'))

    assert report.outcomes[0].message is not None
    assert report.outcomes[0].message.text == "Item x weighs 3 kg\n              at x"


def test_xslt3_message_template_unescapes_braces() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="false()">{{literal}} {1 + 1}</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    text = validate_xdm(schema, _instance(b"<root/>")).outcomes[0].message

    assert text is not None
    assert text.text == "{literal} 2"


@pytest.mark.parametrize("binding", ["xslt", "xslt2"])
def test_message_braces_remain_literal_outside_xslt3(binding: str) -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="false()">{literal} {{brace}}</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs=f'queryBinding="{binding}"',
    )

    text = validate_xdm(schema, _instance(b"<root/>")).outcomes[0].message

    assert text is not None
    assert text.text == "{literal} {{brace}}"


def test_text_value_template_error_is_an_operational_message_error() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:assert id="a" test="false()">{1 div 0}</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "message"
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.rule_id == "r"
    assert error.check_id == "a"
    assert error.schema_location is not None


def test_xslt3_templates_preserve_markup_and_reachable_messages() -> None:
    schema = _compile(
        """
        <s:diagnostics>
          <s:diagnostic id="d">diag {@code}</s:diagnostic>
        </s:diagnostics>
        <s:properties>
          <s:property id="prop">prop {string-length(@code)}</s:property>
        </s:properties>
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert id="a" test="false()" diagnostics="d" properties="prop">head { @code } <s:emph>em { @code }</s:emph><s:span class="c">{1 + 1}</s:span></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    outcome = validate_xdm(schema, _instance(b'<root code="xy"/>')).outcomes[0]

    assert outcome.message is not None
    assert outcome.message.text == "head xy em xy2"
    markup = {part.name: part for part in outcome.message.parts if part.name is not None}
    assert markup[f"{{{NS}}}emph"].text == "em xy"
    assert markup[f"{{{NS}}}span"].text == "2"
    assert outcome.diagnostics[0].message.text == "diag xy"
    assert outcome.properties[0].message.text == "prop 2"


def test_two_parameter_overrides_share_one_conversion_handle() -> None:
    schema = _compile(
        """
        <s:param name="a" value="1"/>
        <s:param name="b" value="2"/>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="assert" test="$a = 3 and $b = 4"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"), parameters={"a": 3, "b": 4})

    assert report.is_valid is True


def test_direct_variable_metadata_expression_error_is_operational() -> None:
    schema = _compile(
        """
        <s:phase id="ph">
          <s:let name="phaseFlag" value="'phase'"/>
          <s:active pattern="p"/>
        </s:phase>
        <s:pattern id="p">
          <s:rule id="r" context="/">
            <s:assert id="a" test="false()" flag="$phaseFlag"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), phase="#ALL")

    error = caught.value
    assert error.stage == "flag"
    assert error.code == "XPST0008"
    assert error.check_id == "a"
    assert error.schema_location is not None


def test_direct_variable_metadata_uses_the_first_item_under_xslt_1_0() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:let name="flagValue" value="'first'"/>
            <s:assert id="a" test="false()" flag="$flagValue"/>
          </s:rule>
        </s:pattern>
        """
    )

    assert validate_xdm(schema, _instance(b"<root/>")).outcomes[0].flags == ("first",)


def test_parameter_override_accepts_a_python_sequence() -> None:
    schema = _compile(
        '<s:param name="items" value="1"/>'
        '<s:pattern id="p"><s:rule context="/">'
        '<s:assert id="a" test="count($items) = 2 and $items[1] = 5"/>'
        "</s:rule></s:pattern>",
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"), parameters={"items": [5, 6]})

    assert report.is_valid is True


def test_parameter_override_accepts_an_xdm_item() -> None:
    schema = _compile(
        '<s:param name="node" value="1"/>'
        '<s:pattern id="p"><s:rule context="/">'
        '<s:assert id="a" test="$node is /root"/>'
        "</s:rule></s:pattern>",
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root/>")

    report = validate_xdm(schema, instance, parameters={"node": instance.root_element})

    assert report.is_valid is True


def test_parameter_override_string_is_not_a_query_fragment() -> None:
    schema = _compile(
        '<s:param name="literal" value="\'default\'"/>'
        '<s:pattern id="p"><s:rule context="/">'
        '<s:assert id="a" test="$literal = \'1 + 1\'"/>'
        "</s:rule></s:pattern>",
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"), parameters={"literal": "1 + 1"})

    assert report.is_valid is True


def test_parameter_override_feeds_a_root_let() -> None:
    schema = _compile(
        """
        <s:param name="base" value="2"/>
        <s:let name="derived" value="$base + 1"/>
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="$derived = 6"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"), parameters={"base": 5})

    assert report.is_valid is True


# -- fix round 1: typed content constructors ---------------------------------


def test_typed_content_ignores_stylesheet_whitespace_comments_and_pis() -> None:
    schema = _compile(
        """
        <s:ns prefix="e" uri="urn:example"/>
        <s:let name="item" as="element()">
          <!-- outer comment -->
          <?outer data?>
          <e:item a="1">
            <!-- inner comment -->
            <?inner data?>
            <e:child/>
            text
          </e:item>
          <!-- trailing comment -->
        </s:let>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="local-name($item) = 'item' and $item/@a = '1'"/>
            <s:assert id="b" test="count($item/e:child) = 1"/>
            <s:assert id="e" test="namespace-uri($item) = 'urn:example'"/>
            <s:assert id="c" test="normalize-space($item) = 'text'"/>
            <s:assert id="d" test="empty($item/comment()) and empty($item/processing-instruction())"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    assert validate_xdm(schema, _instance(b"<root/>")).is_valid is True


def test_typed_content_elements_are_parentless_value_items() -> None:
    schema = _compile(
        """
        <s:ns prefix="e" uri="urn:example"/>
        <s:let name="item" as="element()">
          <e:item><e:child/></e:item>
        </s:let>
        <s:let name="items" as="element()+">
          <e:one/><e:two/>
        </s:let>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="root" test="root($item) is $item"/>
            <s:assert id="parent" test="empty($item/parent::node())"/>
            <s:assert id="ancestor" test="empty($item/ancestor::node())"/>
            <s:assert id="count" test="count($items) = 2"/>
            <s:assert id="many" test="root($items[1]) is $items[1] and root($items[2]) is $items[2]"/>
            <s:assert id="children" test="count($item/e:child) = 1"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    assert validate_xdm(schema, _instance(b"<root/>")).is_valid is True


def test_typed_content_text_is_a_parentless_value_item() -> None:
    schema = _compile(
        """
        <s:let name="text" as="text()">hello</s:let>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="$text instance of text() and $text = 'hello'"/>
            <s:assert id="b" test="root($text) is $text and empty($text/parent::node())"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    assert validate_xdm(schema, _instance(b"<root/>")).is_valid is True


# -- fix round 1: rule, diagnostic, and property metadata --------------------


def test_dynamic_rule_metadata_applies_to_checks_and_can_be_overridden() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" flag="$ruleFlag" role="r-{$ruleRole}">
            <s:let name="ruleFlag" value="'rule one'"/>
            <s:let name="ruleRole" value="'owner'"/>
            <s:let name="ownRole" value="'check'"/>
            <s:assert id="inherit" test="false()"/>
            <s:assert id="own" test="false()" flag="own" role="$ownRole"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    inherited, own = validate_xdm(schema, _instance(b"<root/>")).outcomes

    assert inherited.flags == ("rule", "one")
    assert inherited.role == "r-owner"
    assert own.flags == ("own",)
    assert own.role == "check"


def test_dynamic_rule_metadata_error_has_rule_provenance() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" flag="{1 div 0}">
            <s:assert id="a" test="false()"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "flag"
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.rule_id == "r"
    assert error.check_id is None
    assert error.schema_location is not None
    assert error.schema_location.path[-1].name == RULE_NAME


def test_diagnostic_and_property_roles_resolve_in_the_referencing_rule_scope() -> None:
    schema = _compile(
        """
        <s:diagnostics>
          <s:diagnostic id="d" role="{$diagRole}">diag</s:diagnostic>
        </s:diagnostics>
        <s:properties>
          <s:property id="prop" role="{concat('p-', $propSuffix)}">prop</s:property>
        </s:properties>
        <s:pattern id="p">
          <s:rule context="/root">
            <s:let name="diagRole" value="'hint'"/>
            <s:let name="propSuffix" value="'meta'"/>
            <s:assert id="a" test="false()" diagnostics="d" properties="prop"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    outcome = validate_xdm(schema, _instance(b"<root/>")).outcomes[0]

    assert outcome.diagnostics[0].role == "hint"
    assert outcome.properties[0].role == "p-meta"


@pytest.mark.parametrize(
    ("attribute", "body", "stage"),
    [
        ("role", '<s:diagnostic id="d" role="{1 div 0}">diag</s:diagnostic>', "diagnostic"),
        (
            "role",
            '<s:properties><s:property id="prop" role="{1 div 0}">prop</s:property></s:properties>',
            "property",
        ),
    ],
)
def test_dynamic_diagnostic_or_property_role_error_is_operational(
    attribute: str, body: str, stage: str
) -> None:
    reference = 'diagnostics="d"' if stage == "diagnostic" else 'properties="prop"'
    diagnostics = f"<s:diagnostics>{body}</s:diagnostics>" if stage == "diagnostic" else ""
    properties = body if stage == "property" else ""
    schema = _compile(
        f"""
        {diagnostics}
        {properties}
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:assert id="a" test="false()" {reference}>bad</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == stage
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.rule_id == "r"
    assert error.check_id == "a"


# -- fix round 1: exact variable metadata uses the AVT path ------------------


def test_exact_variable_metadata_matches_the_braced_avt_form() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/root">
            <s:let name="items" value="(1, 2)"/>
            <s:let name="node" value="/root/item"/>
            <s:let name="empty" value="()"/>
            <s:assert id="direct" test="false()" flag="$items" role="$node" severity="$empty"/>
            <s:assert id="braced" test="false()" flag="{$items}" role="{$node}" severity="{$empty}"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    direct, braced = validate_xdm(
        schema, _instance(b'<root><item code="x">value</item></root>')
    ).outcomes

    assert direct.flags == braced.flags == ("1", "2")
    assert direct.role == braced.role == "value"
    assert direct.severity == braced.severity == ""


def test_exact_variable_metadata_matches_the_braced_array_form() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/root">
            <s:let name="value" value="[1, 2]"/>
            <s:assert id="direct" test="false()" flag="$value"/>
            <s:assert id="braced" test="false()" flag="{$value}"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    direct, braced = validate_xdm(schema, _instance(b"<root/>")).outcomes

    assert direct.flags == braced.flags


@pytest.mark.parametrize("form", ["$value", "{$value}"])
def test_exact_variable_metadata_matches_the_braced_map_error(form: str) -> None:
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule context="/root">
            <s:let name="value" value="map{{}}"/>
            <s:assert id="a" test="false()" flag="{form}"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    assert caught.value.stage == "flag"
    assert caught.value.code == "FOTY0013"


def test_prefixed_exact_variable_metadata_resolves_as_a_qname() -> None:
    body = """
      <s:ns prefix="p" uri="urn:vars"/>
      <xsl:variable xmlns:p="urn:vars" name="p:roleValue" select="'owner'"/>
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert id="a" test="false()" role="$p:roleValue"/>
        </s:rule>
      </s:pattern>
    """
    schema = _compile(
        body, attrs='queryBinding="xslt2" xmlns:xsl="http://www.w3.org/1999/XSL/Transform"'
    )

    assert validate_xdm(schema, _instance(b"<root/>")).outcomes[0].role == "owner"


# -- fix round 1: strict typed-let conversion --------------------------------


@pytest.mark.parametrize(
    ("value", "as_source"),
    [("'3'", "xs:integer"), ("'true'", "xs:boolean")],
)
def test_typed_let_rejects_typed_string_coercion(value: str, as_source: str) -> None:
    schema = _compile(
        f'<s:let name="bad" value="{value}" as="{as_source}"/>'
        '<s:pattern id="p"><s:rule context="/"><s:assert id="a" test="true()"/></s:rule></s:pattern>',
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    assert caught.value.stage == "let"
    assert caught.value.code == "XTTE0570"


def test_typed_let_casts_untyped_element_content() -> None:
    schema = _compile(
        """
        <s:ns prefix="e" uri="urn:example"/>
        <s:let name="n" as="xs:integer"><e:n>3</e:n></s:let>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="$n = 3 and $n instance of xs:integer"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    assert validate_xdm(schema, _instance(b"<root/>")).is_valid is True


# -- fix round 1: parameter override handle and value shapes -----------------


BASIC_PATTERN = (
    '<s:pattern id="p"><s:rule context="/"><s:assert id="a" test="$n = 2"/></s:rule></s:pattern>'
)


def test_parameter_type_is_cached_on_the_compiled_schema() -> None:
    with_parameters = _compile('<s:param name="n" value="1"/>' + BASIC_PATTERN)
    without_parameters = _compile(
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()"/></s:rule></s:pattern>'
    )

    assert isinstance(with_parameters.parameter_type, HostedSequenceType)
    assert with_parameters.parameter_type.source == "item()*"
    assert without_parameters.parameter_type is None


def test_parameter_type_fallback_still_converts_overrides() -> None:
    from dataclasses import replace

    schema = replace(_compile('<s:param name="n" value="1"/>' + BASIC_PATTERN), parameter_type=None)

    report = validate_xdm(schema, _instance(b"<root/>"), parameters={"n": 2})

    assert report.is_valid is True


def test_parameter_override_rejects_generators() -> None:
    schema = _compile(
        '<s:param name="known" value="1"/>'
        '<s:pattern id="p"><s:rule context="/"><s:assert test="$known = 1"/></s:rule></s:pattern>'
    )

    for value in ((item for item in [1]), (item for item in [{"a": 1}])):
        with pytest.raises(SchematronEvaluationError) as caught:
            validate_xdm(schema, _instance(b"<root/>"), parameters={"known": value})
        assert caught.value.stage == "parameters"
        assert isinstance(caught.value.cause, TypeError)


def test_json_includes_native_severity() -> None:
    import json

    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="false()" severity="fatal" flag="fatal">message</s:assert>
          </s:rule>
        </s:pattern>
        """
    )

    payload = json.loads(validate_xdm(schema, _instance(b"<root/>")).to_json())

    assert payload["outcomes"][0]["severity"] == "fatal"


def test_typed_content_honors_xml_space_preserve_and_default() -> None:
    schema = _compile(
        """
        <s:ns prefix="e" uri="urn:example"/>
        <s:let name="kept" as="element()">
          <e:item xml:space="preserve">  <e:child/>  </e:item>
        </s:let>
        <s:let name="stripped" as="element()">
          <e:item xml:space="default">  <e:child/>  </e:item>
        </s:let>
        <s:let name="defaultLet" as="element()" xml:space="default">
          <e:item/>
        </s:let>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="kept" test="count($kept/text()) = 2"/>
            <s:assert id="stripped" test="count($stripped/text()) = 0"/>
            <s:assert id="defaultLet" test="local-name($defaultLet) = 'item'"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    assert validate_xdm(schema, _instance(b"<root/>")).is_valid is True


# -- 2025 rule visit-each -----------------------------------------------------


def test_visit_each_evaluates_each_item_in_sequence_order_with_visited_focus() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="item[@id = $wanted or @id = 'b']">
            <s:let name="wanted" value="'a'"/>
            <s:let name="depth" value="count(ancestor::*)"/>
            <s:assert id="outer-let" test="$depth = 0"/>
            <s:assert id="a" test="@id != 'a'"/>
            <s:report id="seen" test="@id = 'b'"/>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b'<root><item id="a"/><item id="b"/></root>')
    root = instance.root_element
    first, second = root.children

    report = validate_xdm(schema, instance)

    assert len(report.fired_rules) == 1
    fired = report.fired_rules[0]
    assert fired.context is root
    assert fired.visited_count == 2
    assert fired.visited_preview == (first, second)
    assert [outcome.kind for outcome in report.outcomes] == [
        "failed_assert",
        "successful_report",
    ]
    failed, reported = report.outcomes
    assert failed.context is root
    assert failed.visited is first
    assert failed.visited_ordinal == 0
    assert failed.subjects == (first,)
    assert failed.check_id == "a"
    assert reported.context is root
    assert reported.visited is second
    assert reported.visited_ordinal == 1
    assert reported.subjects == (second,)
    assert reported.check_id == "seen"


def test_visit_each_empty_sequence_keeps_the_fired_rule_without_outcomes() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="missing">
            <s:assert id="a" test="false()">must hold</s:assert>
            <s:report id="seen" test="true()">found</s:report>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b"<root/>")

    report = validate_xdm(schema, instance)

    assert report.outcomes == ()
    assert report.is_valid is True
    assert len(report.fired_rules) == 1
    fired = report.fired_rules[0]
    assert fired.context is instance.root_element
    assert fired.visited_count == 0
    assert fired.visited_preview == ()


def test_visit_each_retains_outer_rule_and_visited_item_provenance() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="(item, 3)">
            <s:report id="found" test="true()"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root><item>value</item></root>")
    root = instance.root_element
    item = root.children[0]

    report = validate_xdm(schema, instance)

    fired = report.fired_rules[0]
    assert fired.context is root
    assert fired.visited_count == 2
    assert fired.visited_preview[0] is item
    assert isinstance(fired.visited_preview[1], XdmAtomic)
    node_outcome, atomic_outcome = report.outcomes

    # Both outcomes retain the outer matched rule context.
    assert node_outcome.context is root
    assert atomic_outcome.context is root
    assert node_outcome.visited is item
    assert node_outcome.visited_ordinal == 0
    assert atomic_outcome.visited is fired.visited_preview[1]
    assert atomic_outcome.visited_ordinal == 1

    # A visited node is the default subject and carries its true byte span.
    assert node_outcome.subjects == (item,)
    span = item.source_span()
    assert span is not None
    assert node_outcome.primary_subject.source_span() == span

    # An atomic item has no node subject, path, or invented byte span.
    assert atomic_outcome.subjects == ()
    assert isinstance(atomic_outcome.visited, XdmAtomic)
    assert atomic_outcome.primary_subject is root
    assert atomic_outcome.primary_subject.source_span() == root.source_span()


def test_visit_each_preserves_atomic_values_and_duplicate_nodes() -> None:
    integer_schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="(3, 1, 3)">
            <s:assert id="a" test=". != 1"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    string_schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="('x', 'y')">
            <s:assert id="a" test=". = 'y'"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    node_schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="(item, item)">
            <s:report id="found" test="true()"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root><item/></root>")
    item = instance.root_element.children[0]

    integer_report = validate_xdm(integer_schema, instance)
    assert len(integer_report.outcomes) == 1
    integer = integer_report.outcomes[0]
    assert isinstance(integer.visited, XdmAtomic)
    assert str(integer.visited) == "1"
    assert integer.visited_ordinal == 1
    assert integer.subjects == ()

    string_report = validate_xdm(string_schema, instance)
    assert len(string_report.outcomes) == 1
    string = string_report.outcomes[0]
    assert isinstance(string.visited, XdmAtomic)
    assert str(string.visited) == "x"
    assert string.visited_ordinal == 0
    assert string.subjects == ()

    node_report = validate_xdm(node_schema, instance)
    assert node_report.fired_rules[0].visited_count == 2
    assert node_report.fired_rules[0].visited_preview == (item, item)
    assert [outcome.visited_ordinal for outcome in node_report.outcomes] == [0, 1]
    assert [outcome.visited for outcome in node_report.outcomes] == [item, item]
    assert [outcome.subjects for outcome in node_report.outcomes] == [(item,), (item,)]


def test_visit_each_uses_the_visited_focus_for_current_and_nested_nodes() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="group/item">
            <s:assert id="matching" test="link[@ref = current()/@id]"/>
            <s:report id="link" test="true()" subject="link[@ref = current()/@id]">
              <s:value-of select="current()/@id"/>
            </s:report>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(
        b'<root><group><item id="a"><link ref="a"/></item>'
        b'<item id="b"><link ref="b"/></item></group>'
        b'<group><item id="c"><link ref="a"/></item></group></root>'
    )

    report = validate_xdm(schema, instance)

    successful = report.successful_reports
    assert [
        outcome.message.text.strip() if outcome.message else None for outcome in successful
    ] == ["a", "b", "c"]
    assert [node_location_path(outcome.subjects[0]) for outcome in successful[:2]] == [
        "/root[1]/group[1]/item[1]/link[1]",
        "/root[1]/group[1]/item[2]/link[1]",
    ]
    assert successful[2].subjects == ()
    failed = report.failed_assertions[0]
    assert node_location_path(failed.visited) == "/root[1]/group[2]/item[1]"
    assert node_location_path(failed.primary_subject) == "/root[1]/group[2]/item[1]"


def test_visit_each_rule_metadata_stays_outer_and_check_metadata_uses_the_item() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="item" flag="{string(@name)}" role="rule-{name()}">
            <s:assert id="inherit" test="false()" severity="{string(@id)}" diagnostics="d" properties="prop">
              item <s:value-of select="@id"/>
            </s:assert>
            <s:assert id="override" test="false()" flag="{string(@id)}" role="{string(@id)}"/>
          </s:rule>
        </s:pattern>
        <s:diagnostics>
          <s:diagnostic id="d" role="diag-{string(@id)}">diag <s:value-of select="@id"/></s:diagnostic>
        </s:diagnostics>
        <s:properties>
          <s:property id="prop" role="prop-{string(@id)}">prop <s:value-of select="@id"/></s:property>
        </s:properties>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b'<root name="outer"><item id="a"/><item id="b"/></root>')

    report = validate_xdm(schema, instance)

    inherited_a, override_a, inherited_b, override_b = report.outcomes
    assert inherited_a.flags == ("outer",)
    assert inherited_a.role == "rule-root"
    assert inherited_a.severity == "a"
    assert inherited_a.message is not None
    assert inherited_a.message.text.strip() == "item a"
    assert inherited_a.diagnostics[0].message.text.strip() == "diag a"
    assert inherited_a.diagnostics[0].role == "diag-a"
    assert inherited_a.properties[0].message.text.strip() == "prop a"
    assert inherited_a.properties[0].role == "prop-a"
    assert override_a.flags == ("a",)
    assert override_a.role == "a"
    assert inherited_b.flags == ("outer",)
    assert inherited_b.severity == "b"
    assert inherited_b.message is not None
    assert inherited_b.message.text.strip() == "item b"
    assert override_b.flags == ("b",)
    assert override_b.role == "b"


def test_visit_each_subjects_follow_the_visited_focus() -> None:
    schema = _compile(
        """
        <s:pattern id="p1">
          <s:rule id="rule-subject" context="/root" visit-each="group/item" subject="ancestor::group">
            <s:assert id="a" test="false()"/>
          </s:rule>
        </s:pattern>
        <s:pattern id="p2">
          <s:rule id="check-subject" context="/root" visit-each="group/item">
            <s:report id="rep" test="true()"/>
          </s:rule>
        </s:pattern>
        """
    )
    instance = _instance(
        b'<root><group id="g1"><item id="i1"/></group><group id="g2"><item id="i2"/></group></root>'
    )
    groups = list(instance.root_element.children)

    report = validate_xdm(schema, instance)

    failures, reports = report.outcomes[:2], report.outcomes[2:]
    assert [outcome.subjects for outcome in failures] == [(groups[0],), (groups[1],)]
    for outcome, group in zip(failures, groups, strict=True):
        span = group.source_span()
        assert span is not None
        assert outcome.subjects[0].source_span() == span
    assert [node_location_path(outcome.primary_subject) for outcome in reports] == [
        "/root[1]/group[1]/item[1]",
        "/root[1]/group[2]/item[1]",
    ]
    assert [outcome.visited_ordinal for outcome in reports] == [0, 1]


def test_visit_each_does_not_change_outer_rule_selection() -> None:
    schema = _compile(
        """
        <s:phase id="ph"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule id="shadow" context="item" visit-each="missing">
            <s:assert id="shadow-a" test="false()"/>
          </s:rule>
          <s:rule id="shadowed" context="item" visit-each=".">
            <s:assert id="shadowed-a" test="false()"/>
          </s:rule>
        </s:pattern>
        <s:group id="g">
          <s:rule id="g1" context="root" visit-each="item">
            <s:assert id="g1-a" test="@id = 'a'"/>
          </s:rule>
          <s:rule id="g2" context="root" visit-each="item">
            <s:report id="g2-rep" test="true()"/>
          </s:rule>
        </s:group>
        """
    )
    instance = _instance(b'<root><item id="a"/><item id="b"/></root>')

    selected = validate_xdm(schema, instance, phase="ph")
    assert [fired.rule_id for fired in selected.fired_rules] == ["shadow", "shadow"]
    assert all(fired.visited_count == 0 for fired in selected.fired_rules)
    assert all(fired.visited_preview == () for fired in selected.fired_rules)
    assert selected.outcomes == ()

    report = validate_xdm(schema, instance, phase="#ALL")
    assert [fired.rule_id for fired in report.fired_rules] == [
        "g1",
        "g2",
        "shadow",
        "shadow",
    ]
    assert [fired.visited_preview for fired in report.fired_rules[:2]] == [
        tuple(instance.root_element.children),
        tuple(instance.root_element.children),
    ]
    assert [outcome.check_id for outcome in report.outcomes] == ["g1-a", "g2-rep", "g2-rep"]


def test_visit_each_expression_error_is_operational() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="1 div 0">
            <s:assert id="a" test="false()"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root/>")

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.stage == "visit-each"
    assert error.code == "FOAR0001"
    assert (error.pattern_id, error.rule_id, error.check_id) == ("p", "r", None)
    assert error.location == instance.root_element.source_location()
    assert error.schema_location is not None
    assert error.schema_location.path[-1].name == RULE_NAME
    assert isinstance(error.__cause__, XsltError)


def test_visit_each_check_error_names_the_visited_item_and_outer_context() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="(1, 2)">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root/>")

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.stage == "check"
    assert error.code == "FOAR0001"
    assert (error.pattern_id, error.rule_id, error.check_id) == ("p", "r", "a")
    assert error.location == instance.root_element.source_location()
    assert error.schema_location is not None
    assert error.schema_location.path[-1].name == ASSERT_NAME
    assert "visit-each item 0" in str(error)
    assert "(XdmAtomic 1)" in str(error)


def test_visit_each_check_error_at_a_visited_node_uses_its_location() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="item">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root><item/></root>")
    item = instance.root_element.children[0]

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.location == item.source_location()
    assert "visit-each item 0" in str(error)


def test_visit_each_message_name_on_an_atomic_item_is_operational() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="(1, 2)">
            <s:assert id="a" test="false()"><s:name/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root/>")

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.stage == "message"
    assert error.code is None
    assert error.location == instance.root_element.source_location()
    assert "visit-each item 0" in str(error)


def test_visit_each_synthetic_node_has_no_default_subject_path() -> None:
    schema = _compile(
        """
        <s:let name="made" as="element()"><item/></s:let>
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="$made">
            <s:assert id="a" test="false()"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root/>")
    root = instance.root_element

    report = validate_xdm(schema, instance)

    outcome = report.outcomes[0]
    visited = outcome.visited
    assert isinstance(visited, XdmNode)
    assert visited.parent is None
    assert visited.source_span() is None
    assert outcome.subjects == ()
    assert outcome.primary_subject is root


def test_visit_each_synthetic_node_error_uses_the_outer_location() -> None:
    schema = _compile(
        """
        <s:let name="made" as="element()"><item/></s:let>
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="$made">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root/>")

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.stage == "check"
    assert error.location == instance.root_element.source_location()
    assert "visit-each item 0 (a synthetic node)" in str(error)


def test_visit_each_accepts_profile_valid_maps_and_arrays() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="(map { 'a': 1 }, array { 1, 2 })">
            <s:report id="rep" test="true()"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert [type(outcome.visited).__name__ for outcome in report.outcomes] == [
        "XdmMap",
        "XdmArray",
    ]
    assert [outcome.subjects for outcome in report.outcomes] == [(), ()]
    assert [outcome.visited_ordinal for outcome in report.outcomes] == [0, 1]


def test_visit_each_map_item_error_names_the_item() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="map { 'a': 1 }">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    assert "visit-each item 0 (XdmMap)" in str(caught.value)


_CONSTRUCTED_VISITED_EXPRESSIONS = (
    "analyze-string('abc', 'b')/*",
    "parse-xml('&lt;x&gt;&lt;y/&gt;&lt;/x&gt;')/*",
)


@pytest.mark.parametrize("expression", _CONSTRUCTED_VISITED_EXPRESSIONS)
def test_visit_each_constructed_tree_node_is_not_instance_addressable(
    expression: str,
) -> None:
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="{expression}">
            <s:assert id="a" test="false()"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )
    instance = _instance(b"<root/>")

    report = validate_xdm(schema, instance)

    outcome = report.outcomes[0]
    visited = outcome.visited
    assert isinstance(visited, XdmNode)
    assert visited.document is not instance.document
    assert outcome.subjects == ()
    assert outcome.primary_subject is instance.root_element
    payload = json.loads(report.to_json())["outcomes"][0]
    assert payload["subjects"] == []
    assert payload["context"] == "/root[1]"
    assert "<result>" not in json.dumps(payload)


@pytest.mark.parametrize("expression", _CONSTRUCTED_VISITED_EXPRESSIONS)
def test_visit_each_constructed_tree_error_uses_the_outer_location(
    expression: str, tmp_path: Path
) -> None:
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="{expression}">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )
    path = tmp_path / "instance.xml"
    path.write_text("<root/>", encoding="utf-8")
    instance = XdmDocument.parse(path)

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.location == instance.root_element.source_location()
    assert error.location is not None
    assert error.location.source == instance.document.source_name
    assert error.location.source not in ("<result>", "<memory>")
    assert "a synthetic node" in str(error)


def test_visit_each_text_node_error_has_a_structured_instance_location() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="text()">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(b"<root>hello</root>")
    text = instance.root_element.children[0]
    assert text.kind is NodeKind.TEXT

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.location is not None
    assert error.location.source == instance.document.source_name
    assert [step.name for step in error.location.path] == ["root", "#text"]
    assert error.location.attribute is None
    assert "rule context" in str(error)


def test_visit_each_long_atomic_error_message_is_bounded() -> None:
    value = "x" * 500
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="'{value}'">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    message = str(caught.value)
    assert "XdmAtomic " + "x" * 77 + "..." in message
    assert "x" * 78 not in message
    assert value not in message


# -- 2025 report identity, metadata, and document ownership ------------------


def test_group_firings_get_unique_identities_and_their_own_rule_metadata() -> None:
    schema = _compile(
        """
        <s:group id="g">
          <s:rule context="/root" flag="first-flag" role="first-role">
            <s:assert id="a" test="false()">a</s:assert>
          </s:rule>
          <s:rule context="/root">
            <s:assert id="b" test="false()">b</s:assert>
          </s:rule>
        </s:group>
        """
    )
    instance = _instance(b"<root/>")

    report = validate_xdm(schema, instance)

    assert [rule.firing_id for rule in report.fired_rules] == [0, 1]
    assert [outcome.firing_id for outcome in report.outcomes] == [0, 1]
    assert len({rule.firing_id for rule in report.fired_rules}) == 2
    first, second = report.fired_rules
    assert (first.flag, first.role) == (("first-flag",), "first-role")
    assert (second.flag, second.role) == ((), None)
    assert report.outcomes[0].firing_id == first.firing_id
    assert report.outcomes[1].firing_id == second.firing_id


def test_fired_rule_retains_visit_each_source_and_rule_metadata() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="item" flag="rf" role="rr">
            <s:assert id="a" test=". = 'a'">no</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )
    instance = _instance(b"<root><item>a</item><item>b</item></root>")

    report = validate_xdm(schema, instance)

    [rule] = report.fired_rules
    assert rule.visit_each_source == "item"
    assert (rule.flag, rule.role) == (("rf",), "rr")
    assert [outcome.visited_ordinal for outcome in report.outcomes] == [1]
    assert report.outcomes[0].firing_id == rule.firing_id


def test_report_retains_the_instance_documents_that_own_its_records(tmp_path: Path) -> None:
    main = tmp_path / "main.xml"
    main.write_text("<root/>", encoding="utf-8")
    sub = tmp_path / "sub.xml"
    sub.write_text("<root/>", encoding="utf-8")
    schema = _compile(
        """
        <s:pattern id="p" documents="'sub.xml'">
          <s:rule context="/root"><s:assert test="true()">ok</s:assert></s:rule>
        </s:pattern>
        """
    )
    instance = XdmDocument.parse(main)

    report = validate_xdm(schema, instance)

    assert report.documents[0] is instance.document
    assert [document.document_uri for document in report.documents] == [
        main.resolve().as_uri(),
        sub.resolve().as_uri(),
    ]
    subordinate_context = next(
        rule.context for rule in report.fired_rules if rule.document_uri == sub.resolve().as_uri()
    )
    assert subordinate_context.document is report.documents[1]


def test_single_document_report_owns_only_the_primary_document() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
        </s:pattern>
        """
    )
    instance = _instance(b"<root/>")

    report = validate_xdm(schema, instance)

    assert report.documents == (instance.document,)


def test_zero_active_phase_skips_its_from_expression() -> None:
    schema = _compile(
        """
        <s:phase id="empty" from="1 div 0"/>
        <s:pattern id="p">
          <s:rule context="/"><s:assert test="false()">unused</s:assert></s:rule>
        </s:pattern>
        """
    )

    report = validate_xdm(schema, _instance(b"<root/>"), phase="empty")

    assert report.active_patterns == ()
    assert report.fired_rules == ()
    assert report.outcomes == ()
    assert report.resolved_phase == "empty"


def test_dynamic_pattern_and_group_roles_resolve_in_the_active_set() -> None:
    schema = _compile(
        """
        <s:pattern id="p" role="$role">
          <s:let name="role" value="'owner'"/>
          <s:rule context="/root"><s:assert test="true()"/></s:rule>
        </s:pattern>
        <s:group id="g" role="{concat('g-', $role)}"/>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, _instance(b"<root/>"))

    assert [record.role for record in report.active_patterns] == ["owner", "g-owner"]
    payload = json.loads(report.to_json())
    assert [record["role"] for record in payload["active_patterns"]] == ["owner", "g-owner"]


def test_dynamic_pattern_role_error_carries_pattern_provenance() -> None:
    schema = _compile(
        """
        <s:pattern id="p" role="{1 div 0}">
          <s:rule context="/root"><s:assert test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "role"
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.check_id is None
    assert error.schema_location is not None
    assert error.schema_location.path[-1].name == "{http://purl.oclc.org/dsdl/schematron}pattern"


def test_parameter_errors_carry_the_instance_occurrence_and_document() -> None:
    schema = _compile(
        '<s:param name="known" value="1"/>'
        '<s:pattern id="p"><s:rule context="/root"><s:assert test="true()"/></s:rule></s:pattern>'
    )
    instance = XdmDocument.parse(b"<root/>", document_uri="urn:instance")

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance, parameters={"unknown": 1})

    error = caught.value
    # Parameters evaluate at the supplied root, so the document node's empty
    # path is its real location; the owning document URI is attached.
    assert error.location is not None
    assert error.location.path == ()
    assert error.document_uri == "urn:instance"


def test_parameter_shape_check_rejects_a_cycle_without_recursing() -> None:
    schema = _compile(
        '<s:param name="known" value="1"/>'
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()"/></s:rule></s:pattern>'
    )
    cyclic: list[object] = []
    cyclic.append(cyclic)

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), parameters={"known": cyclic})

    assert caught.value.stage == "parameters"
    assert isinstance(caught.value.cause, TypeError)


def test_parameter_shape_check_rejects_a_deep_sequence_without_recursing() -> None:
    schema = _compile(
        '<s:param name="known" value="1"/>'
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()"/></s:rule></s:pattern>'
    )
    nested: object = 1
    for _ in range(200):
        nested = [nested]

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), parameters={"known": nested})

    assert caught.value.stage == "parameters"
    assert isinstance(caught.value.cause, TypeError)


@pytest.mark.parametrize(
    ("xml", "step"),
    [
        (b"<root>text</root>", "#text"),
        (b"<root><!--comment--></root>", "#comment"),
        (b"<root><?target data?></root>", "?target"),
    ],
)
def test_a_non_element_rule_context_error_keeps_its_instance_location(
    xml: bytes, step: str
) -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="text() | comment() | processing-instruction()">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = _instance(xml)

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.stage == "check"
    assert error.location is not None
    assert error.location.path[-1].name == step
    assert error.location.path[0].name == "root"
    assert error.document_uri is None
