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
from xml.etree import ElementTree as ET

import pytest

from pyxsd.namespaces import NamespaceContext
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.errors import SchematronEvaluationError, SchematronLimitError
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import SCHEMATRON_NS, CompiledSchema
from pyxsd.schematron.limits import SchematronValidationLimits
from pyxsd.schematron.model import SchematronReport
from pyxsd.schematron.resources import load_schema_source
from pyxsd.schematron.runtime import validate_xdm
from pyxsd.xdm.nodes import NodeKind, XdmDocument
from pyxsd.xslt.errors import XsltError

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
    assert error.location is None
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
    assert error.location is None
    assert "the instance root" in str(error)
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
