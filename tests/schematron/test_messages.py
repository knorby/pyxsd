"""Native message, subject, diagnostic, property, and metadata outcomes.

Messages are expanded through the validation session and the rule's variable
scope, so literal text, expressions, and markup survive as structured parts
with one correct flattened string.  Subjects are evaluated to XDM nodes, and
flags and link attributes are retained exactly as authored.  A failure in any
of those expressions is an operational validation error, never a finding.
"""

from __future__ import annotations

import io
from xml.etree import ElementTree as ET

import pytest

from pyxsd.namespaces import NamespaceContext, clark
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.errors import SchematronEvaluationError
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import SCHEMATRON_NS, CompiledSchema, CompiledValueOf
from pyxsd.schematron.model import MessagePart, SchematronMessage, SchematronReport
from pyxsd.schematron.resources import load_schema_source
from pyxsd.schematron.runtime import validate_xdm
from pyxsd.xdm.nodes import XdmDocument

NS = SCHEMATRON_NS


def _document(body: str, *, attrs: str = "") -> str:
    return (
        f'<s:schema xmlns:s="{NS}" xmlns:e="urn:example" {attrs}>'
        f'<s:ns prefix="e" uri="urn:example"/>{body}</s:schema>'
    )


def _compile(body: str, *, attrs: str = "") -> CompiledSchema:
    source = load_schema_source(io.StringIO(_document(body, attrs=attrs)))
    return compile_expanded(expand_abstract(source))


def _instance(xml: bytes) -> XdmDocument:
    return XdmDocument.parse(xml)


def _validate(xml: bytes, body: str, *, attrs: str = "") -> SchematronReport:
    return validate_xdm(_compile(body, attrs=attrs), _instance(xml))


def _one_outcome(xml: bytes, body: str, *, attrs: str = "") -> SchematronReport:
    report = _validate(xml, body, attrs=attrs)
    assert len(report.outcomes) == 1
    return report


# -- message expansion --------------------------------------------------------


def test_mixed_parts_keep_structure_and_flatten() -> None:
    report = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item code="c1"/><e:item code="c2"/></root>',
        """
        <s:ns prefix="f" uri="urn:foreign"/>
        <s:pattern id="p">
          <s:rule id="r" context="/root/e:item[1]">
            <s:assert id="a" test="false()">Hi <s:value-of select="../e:item/@code"/>|<s:name path="../e:item"/>|<s:emph>E<s:value-of select="@code"/></s:emph>|<s:span class="s">S</s:span>|<s:dir value="ltr">D</s:dir>|<f:x a="b">F<s:value-of select="'no'"/></f:x></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2" xmlns:f="urn:foreign"',
    )
    outcome = report.outcomes[0]
    items = (
        report.instance.children[0].children[0],
        report.instance.children[0].children[1],
    )
    codes = (items[0].attribute("code"), items[1].attribute("code"))
    message = outcome.message
    assert isinstance(message, SchematronMessage)
    parts = message.parts

    assert parts[0] == MessagePart(text="Hi ")
    assert parts[1].text == "c1 c2"
    assert parts[1].nodes == codes
    assert parts[2].text == "|"

    assert parts[3].text == "e:item"
    assert parts[3].nodes == items

    assert parts[4].text == "|"

    assert parts[5].name == clark(NS, "emph")
    assert parts[5].text == "Ec1"
    assert [child.text for child in parts[5].children] == ["E", "c1"]

    assert parts[7].name == clark(NS, "span")
    assert parts[7].attributes == (("class", "s"),)
    assert parts[7].text == "S"

    assert parts[9].name == clark(NS, "dir")
    assert parts[9].attributes == (("value", "ltr"),)
    assert parts[9].text == "D"

    assert parts[11].name == clark("urn:foreign", "x")
    assert parts[11].attributes == (("a", "b"),)
    assert parts[11].text == "F"
    assert len(parts[11].children) == 2
    foreign_value_of = parts[11].children[1]
    assert foreign_value_of.name == clark(NS, "value-of")
    assert foreign_value_of.attributes == (("select", "'no'"),)
    assert foreign_value_of.children == ()
    assert foreign_value_of.text == ""

    assert message.text == "Hi c1 c2|e:item|Ec1|S|D|F"
    assert outcome.context is items[0]


def test_value_of_uses_xslt_version_flattening_and_retains_nodes() -> None:
    body = """
        <s:pattern id="p">
          <s:rule context="/root/e:item[1]">
            <s:assert test="false()"><s:value-of select="../e:item/@code"/></s:assert>
          </s:rule>
        </s:pattern>
        """
    one = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item code="c1"/><e:item code="c2"/></root>', body
    ).outcomes[0]
    both = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item code="c1"/><e:item code="c2"/></root>',
        body,
        attrs='queryBinding="xslt2"',
    ).outcomes[0]

    assert one.message.parts[0].text == "c1"
    assert both.message.parts[0].text == "c1 c2"
    assert len(one.message.parts[0].nodes) == 2
    assert len(both.message.parts[0].nodes) == 2


def test_message_expressions_see_rule_variables() -> None:
    outcome = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item code="c1"/></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item">
            <s:let name="label" value="concat(@code, '!')"/>
            <s:assert test="false()"><s:value-of select="$label"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    ).outcomes[0]

    assert outcome.message.text == "c1!"
    assert outcome.message.parts[0].nodes == ()


def test_value_of_empty_selection_produces_empty_text() -> None:
    outcome = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item/></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item">
            <s:assert test="false()"><s:value-of select="missing"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
    ).outcomes[0]

    assert outcome.message.parts[0] == MessagePart(text="")


def test_name_path_with_empty_selection_produces_empty_text() -> None:
    outcome = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item/></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item">
            <s:assert test="false()"><s:name path="missing"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
    ).outcomes[0]

    assert outcome.message.parts[0] == MessagePart(text="")


@pytest.mark.parametrize(
    ("context", "xml", "expected"),
    [
        ("e:item", b'<root xmlns:e="urn:example"><e:item/></root>', "e:item"),
        ("@e:attr", b'<root xmlns:e="urn:example" e:attr="v"/>', "e:attr"),
        ("processing-instruction()", b"<root><?pi value?></root>", "pi"),
        ("comment()", b"<root><!--comment--></root>", ""),
    ],
)
def test_name_without_path_names_the_context_node(context: str, xml: bytes, expected: str) -> None:
    report = _one_outcome(
        xml,
        f"""
        <s:pattern id="p">
          <s:rule context="{context}">
            <s:assert test="false()"><s:name/></s:assert>
          </s:rule>
        </s:pattern>
        """,
    )
    outcome = report.outcomes[0]

    assert outcome.message.parts[0].text == expected
    assert outcome.message.parts[0].nodes == (outcome.context,)


def test_name_path_selects_the_first_node_name() -> None:
    outcome = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item/><e:item/></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item[1]">
            <s:assert test="false()"><s:name path="../e:item"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
    ).outcomes[0]

    assert outcome.message.parts[0].text == "e:item"
    assert len(outcome.message.parts[0].nodes) == 2


def test_empty_message_is_retained_as_empty_parts() -> None:
    outcome = _one_outcome(
        b"<root/>",
        """
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert test="false()"/>
          </s:rule>
        </s:pattern>
        """,
    ).outcomes[0]

    assert outcome.message == SchematronMessage(parts=())
    assert outcome.message.text == ""
    assert outcome.diagnostics == ()
    assert outcome.properties == ()


# -- diagnostics and properties ----------------------------------------------


def test_diagnostics_and_properties_preserve_reference_order_and_identity() -> None:
    report = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item code="c1"/></root>',
        """
        <s:diagnostics>
          <s:diagnostic id="d2" role="diag" xml:lang="fr">See <s:value-of select="$label"/>!</s:diagnostic>
          <s:diagnostic id="d1">Plain</s:diagnostic>
        </s:diagnostics>
        <s:properties>
          <s:property id="p1" scheme="fmt" role="meta" xml:lang="de"><s:name/> / <s:value-of select="@code"/></s:property>
        </s:properties>
        <s:pattern id="p">
          <s:rule context="/root/e:item">
            <s:let name="label" value="'L'"/>
            <s:assert test="false()" diagnostics="d2 d1" properties="p1"/>
          </s:rule>
        </s:pattern>
        """,
    )
    outcome = report.outcomes[0]

    diagnostics = outcome.diagnostics
    assert [diagnostic.id for diagnostic in diagnostics] == ["d2", "d1"]
    first, second = diagnostics
    assert first.message.text == "See L!"
    assert first.message.parts[1].text == "L"
    assert first.origin is not None
    assert first.language == "fr"
    assert first.role == "diag"
    assert second.message.text == "Plain"
    assert second.language is None
    assert second.role is None

    (property_value,) = outcome.properties
    assert property_value.id == "p1"
    assert property_value.scheme == "fmt"
    assert property_value.role == "meta"
    assert property_value.language == "de"
    assert property_value.origin is not None
    assert property_value.message.text == "e:item / c1"
    assert property_value.message.parts[0].text == "e:item"
    assert property_value.message.parts[0].nodes == (outcome.context,)


# -- subjects -----------------------------------------------------------------


def test_rule_subject_is_the_default_subject() -> None:
    report = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item><e:child id="1"/><e:child id="2"/></e:item></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item" subject="e:child">
            <s:assert test="false()"/>
          </s:rule>
        </s:pattern>
        """,
    )
    outcome = report.outcomes[0]
    item = report.instance.children[0].children[0]
    children = item.children
    assert outcome.context is item
    assert outcome.subjects == children
    assert outcome.primary_subject is children[0]


def test_check_subject_overrides_the_rule_subject() -> None:
    report = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item><e:child id="1"/><e:child id="2"/></e:item></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item" subject="e:child">
            <s:assert test="false()" subject="e:child[@id = '2']"/>
          </s:rule>
        </s:pattern>
        """,
    )
    outcome = report.outcomes[0]
    item = report.instance.children[0].children[0]
    assert outcome.context is item
    assert outcome.subjects == (item.children[1],)


def test_absent_subject_defaults_to_the_rule_context() -> None:
    report = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item/></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item">
            <s:assert test="false()"/>
          </s:rule>
        </s:pattern>
        """,
    )
    outcome = report.outcomes[0]
    item = report.instance.children[0].children[0]
    assert outcome.subjects == (item,)
    assert outcome.primary_subject is item


def test_explicitly_empty_subject_is_retained() -> None:
    report = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item/></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item">
            <s:assert test="false()" subject="e:missing"/>
          </s:rule>
        </s:pattern>
        """,
    )
    outcome = report.outcomes[0]
    item = report.instance.children[0].children[0]
    assert outcome.context is item
    assert outcome.subjects == ()
    assert outcome.primary_subject is item


def test_multiple_subjects_are_retained_in_selection_order() -> None:
    report = _one_outcome(
        b'<root xmlns:e="urn:example"><e:item code="first"/><e:item code="second"/></root>',
        """
        <s:pattern id="p">
          <s:rule context="/root/e:item[@code = 'first']">
            <s:assert test="false()" subject="../e:item"/>
          </s:rule>
        </s:pattern>
        """,
    )
    outcome = report.outcomes[0]
    items = report.instance.children[0].children
    assert outcome.context is items[0]
    assert outcome.subjects == items
    assert outcome.primary_subject is items[0]


def test_atomic_subject_is_an_operational_error() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root/e:item">
            <s:assert id="a" test="false()" subject="'text'">
              <s:value-of select="'never evaluated'"/>
            </s:assert>
          </s:rule>
        </s:pattern>
        """
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b'<root xmlns:e="urn:example"><e:item/></root>'))

    error = caught.value
    assert error.stage == "subject"
    assert error.code is None
    assert error.__cause__ is None
    assert error.pattern_id == "p"
    assert error.rule_id == "r"
    assert error.check_id == "a"
    assert error.location is not None
    assert error.schema_location is not None


class _DenyPolicy:
    """Refuse every subordinate read; nothing of it is ever parsed."""

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        raise ResourcePolicyError(f"the resource {source!r} is denied")

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        raise AssertionError("a refused read is never parsed")


def test_a_refused_message_document_is_an_operational_error() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:assert id="a" test="false()">
              <s:value-of select="doc('https://example.test/denied.xml')/@v"/>never shown
            </s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"), resource_policy=_DenyPolicy())

    error = caught.value
    assert (error.stage, error.code) == ("message", None)
    assert isinstance(error.__cause__, ResourcePolicyError)
    assert (error.pattern_id, error.rule_id, error.check_id) == ("p", "r", "a")
    # The responsible occurrence is the message part that loaded the document,
    # not the check that contains it.
    check = schema.patterns[0].rules[0].checks[0]
    [part] = [part for part in check.message if isinstance(part, CompiledValueOf)]
    assert error.schema_location == part.origin
    assert error.schema_location != check.origin


def test_dynamic_subject_error_is_an_operational_error() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root/e:item">
            <s:assert id="a" test="false()" subject="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b'<root xmlns:e="urn:example"><e:item/></root>'))

    error = caught.value
    assert error.stage == "subject"
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.rule_id == "r"
    assert error.check_id == "a"
    assert error.schema_location is not None


# -- flags and link metadata --------------------------------------------------


def test_flag_tokens_and_link_metadata_are_verbatim() -> None:
    report = _validate(
        b"<root/>",
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" role="rule-role" flag="rule one">
            <s:assert id="own" test="false()" role="check-role" flag="error warning"
                      see="urn:see" fpi="public-id" icon="urn:icon"
                      xml:lang="en"/>
            <s:assert id="inherited" test="false()"/>
          </s:rule>
        </s:pattern>
        """,
    )
    own, inherited = report.outcomes
    assert own.flags == ("error", "warning")
    assert own.role == "check-role"
    assert own.see == "urn:see"
    assert own.fpi == "public-id"
    assert own.icon == "urn:icon"
    assert own.language == "en"
    assert not hasattr(own, "severity")

    assert inherited.flags == ("rule", "one")
    assert inherited.role == "rule-role"
    assert inherited.see is None
    assert inherited.fpi is None
    assert inherited.icon is None
    assert inherited.language is None


# -- message evaluation errors ------------------------------------------------


def test_message_expression_error_is_an_operational_error() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:assert id="a" test="false()"><s:value-of select="1 div 0"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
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


def test_diagnostic_expression_error_is_an_operational_error() -> None:
    schema = _compile(
        """
        <s:diagnostics>
          <s:diagnostic id="d"><s:value-of select="1 div 0"/></s:diagnostic>
        </s:diagnostics>
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:assert id="a" test="false()" diagnostics="d"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "diagnostic"
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.rule_id == "r"
    assert error.check_id == "a"
    assert error.schema_location is not None


def test_property_expression_error_is_an_operational_error() -> None:
    schema = _compile(
        """
        <s:properties>
          <s:property id="prop"><s:value-of select="1 div 0"/></s:property>
        </s:properties>
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:assert id="a" test="false()" properties="prop"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    error = caught.value
    assert error.stage == "property"
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.rule_id == "r"
    assert error.check_id == "a"
    assert error.schema_location is not None


def test_name_path_that_selects_an_atomic_is_an_operational_error() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert test="false()"><s:name path="'text'"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    assert caught.value.stage == "message"
    assert caught.value.code is None
    assert caught.value.schema_location is not None


def test_value_of_an_item_without_a_string_value_is_an_operational_error() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert test="false()"><s:value-of select="map{}"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))

    assert caught.value.stage == "message"
    assert caught.value.code is None
