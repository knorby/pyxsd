"""Native SVRL serialization from one immutable Schematron report.

The serializer walks the active-pattern, fired-rule, and outcome records in
their production order.  It never reparses the instance, never infers a
severity from a flag, and never adds a generator marker.
"""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from pyxsd.relaxng.schema import RelaxNGSchema
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import SCHEMATRON_NS, CompiledSchema
from pyxsd.schematron.model import (
    ActivePattern,
    FiredRule,
    MessagePart,
    SchematronMessage,
    SchematronOutcome,
    SchematronReport,
)
from pyxsd.schematron.resources import load_schema_source
from pyxsd.schematron.runtime import validate_xdm
from pyxsd.schematron.svrl import SchematronSerializationError
from pyxsd.xdm.nodes import XdmDocument

NS = SCHEMATRON_NS
SVRL = "http://purl.oclc.org/dsdl/svrl"
XML_NS = "http://www.w3.org/XML/1998/namespace"
_SVRL_FIXTURE = Path(__file__).parent / "fixtures" / "svrl.rnc"


def _document(body: str, *, attrs: str = "") -> str:
    return f'<s:schema xmlns:s="{NS}" {attrs}>{body}</s:schema>'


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


_RICH_BODY = """
    <s:ns prefix="e" uri="urn:example"/>
    <s:ns prefix="f" uri="urn:foreign"/>
    <s:diagnostics>
      <s:diagnostic id="d" xml:lang="en" role="diag">diag <s:value-of select="@code"/></s:diagnostic>
    </s:diagnostics>
    <s:properties>
      <s:property id="prop" scheme="urn:scheme" xml:lang="de" role="meta">prop <s:name/></s:property>
    </s:properties>
    <s:pattern id="p">
      <s:rule id="r1" context="/root/e:item[1]">
        <s:assert id="a" test="false()" subject="../e:item/@code" xml:lang="en"
            flag="fatal" role="err" see="see.txt" fpi="fpi-value" icon="icon.png"
            diagnostics="d" properties="prop">Missing <s:emph>code</s:emph><s:emph/>|<s:span class="s">here</s:span>|<s:dir value="ltr">D</s:dir>|<x>U</x>|<f:x a="b" f:fa="c">F</f:x></s:assert>
        <s:report id="rep" test="true()" subject=".">Found</s:report>
      </s:rule>
      <s:rule id="r2" context="/root/e:item[2]">
        <s:assert id="ok" test="true()">fine</s:assert>
      </s:rule>
    </s:pattern>
"""

_RICH_XML = b'<root xmlns:e="urn:example"><e:item code="c1"/><e:item code="c2"/></root>'


def _rich_report(**kwargs: object) -> SchematronReport:
    return _report(
        _RICH_XML,
        _RICH_BODY,
        attrs='xmlns:f="urn:foreign"',
        **kwargs,  # type: ignore[arg-type]
    )


def _svrl(report: SchematronReport) -> ET.Element:
    return ET.fromstring(report.to_svrl())


def _find(element: ET.Element, name: str) -> ET.Element:
    child = element.find(f"{{{SVRL}}}{name}")
    assert child is not None
    return child


def _findall(element: ET.Element, name: str) -> list[ET.Element]:
    return element.findall(f"{{{SVRL}}}{name}")


def _iterall(element: ET.Element, name: str) -> list[ET.Element]:
    return list(element.iter(f"{{{SVRL}}}{name}"))


def _assert_svrl_conforms(serialized: str) -> None:
    grammar = RelaxNGSchema.compile(_SVRL_FIXTURE)
    document = grammar.parse(io.StringIO(serialized), typed=False)
    assert not document.report.has_errors, [issue.format() for issue in document.report.errors]


def _manual_report(
    *,
    schema: CompiledSchema,
    instance: XdmDocument,
    active_patterns: tuple[ActivePattern, ...] = (),
    fired_rules: tuple[FiredRule, ...] = (),
    outcomes: tuple[SchematronOutcome, ...] = (),
) -> SchematronReport:
    return SchematronReport(
        schema=schema,
        instance=instance,
        phase=None,
        active_patterns=active_patterns,
        fired_rules=fired_rules,
        outcomes=outcomes,
    )


# -- document structure -------------------------------------------------------


def test_svrl_root_carries_schema_namespaces_and_document_identity() -> None:
    report = _rich_report()
    serialized = report.to_svrl()
    root = ET.fromstring(serialized)

    assert serialized.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert 'xmlns:svrl="http://purl.oclc.org/dsdl/svrl"' in serialized
    assert "pyxsd" not in serialized
    assert "<!--" not in serialized
    assert serialized == report.to_svrl()

    assert root.tag == f"{{{SVRL}}}schematron-output"
    assert root.get("phase") is None
    assert [
        (entry.get("prefix"), entry.get("uri"))
        for entry in _findall(root, "ns-prefix-in-attribute-values")
    ] == [("e", "urn:example"), ("f", "urn:foreign")]

    [active] = _findall(root, "active-pattern")
    assert active.get("id") == "p"
    assert active.get("documents") == "urn:test:main"
    assert list(active) == []
    assert [child.tag for child in root] == [
        f"{{{SVRL}}}ns-prefix-in-attribute-values",
        f"{{{SVRL}}}ns-prefix-in-attribute-values",
        f"{{{SVRL}}}active-pattern",
        f"{{{SVRL}}}fired-rule",
        f"{{{SVRL}}}failed-assert",
        f"{{{SVRL}}}successful-report",
        f"{{{SVRL}}}fired-rule",
    ]
    _assert_svrl_conforms(serialized)

    fired = _iterall(root, "fired-rule")
    assert [(rule.get("id"), rule.get("document")) for rule in fired] == [
        ("r1", "urn:test:main"),
        ("r2", "urn:test:main"),
    ]
    assert [rule.get("context") for rule in fired] == [
        "/root[1]/{urn:example}item[1]",
        "/root[1]/{urn:example}item[2]",
    ]


def test_svrl_fired_rule_without_outcomes_is_retained() -> None:
    root = _svrl(_rich_report())
    children = list(root)

    assert children[-1].tag == f"{{{SVRL}}}fired-rule"
    assert children[-1].get("id") == "r2"
    assert len(_findall(root, "failed-assert")) == 1
    assert len(_findall(root, "successful-report")) == 1


def test_svrl_root_carries_schema_title_and_version() -> None:
    report = _report(
        b"<root/>",
        """
        <s:title>Payment Rules</s:title>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert test="true()">ok</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='schemaVersion="2.1"',
    )
    root = _svrl(report)

    assert root.get("title") == "Payment Rules"
    assert root.get("schemaVersion") == "2.1"


def test_svrl_root_omits_absent_metadata_and_retains_empty_metadata() -> None:
    absent = _svrl(_rich_report())

    assert absent.get("title") is None
    assert absent.get("schemaVersion") is None

    empty = _svrl(
        _report(
            b"<root/>",
            """
            <s:title/>
            <s:pattern id="p">
              <s:rule context="/">
                <s:assert test="true()">ok</s:assert>
              </s:rule>
            </s:pattern>
            """,
            attrs='schemaVersion=""',
        )
    )

    assert empty.get("title") == ""
    assert empty.get("schemaVersion") == ""


def test_svrl_reports_phase_only_when_a_phase_identifier_was_selected() -> None:
    phase_body = _RICH_BODY.replace(
        '<s:pattern id="p">',
        '<s:phase id="chosen"><s:active pattern="p"/></s:phase><s:pattern id="p">',
    )
    root = _svrl(_report(_RICH_XML, phase_body, attrs='xmlns:f="urn:foreign"', phase="chosen"))
    assert root.get("phase") == "chosen"

    root = _svrl(_rich_report(phase="#ALL"))
    assert root.get("phase") is None


# -- assertions and rich messages --------------------------------------------


def test_svrl_failed_assert_carries_native_metadata_and_rich_text() -> None:
    root = _svrl(_rich_report())
    [failed] = _findall(root, "failed-assert")

    assert failed.get("test") == "false()"
    assert failed.get("location") == ("/root[1]/{urn:example}item[1]/@code")
    assert failed.get("id") == "a"
    assert failed.get("flag") == "fatal"
    assert failed.get("role") == "err"

    assert [child.tag for child in failed] == [
        f"{{{SVRL}}}diagnostic-reference",
        f"{{{SVRL}}}property-reference",
        f"{{{SVRL}}}text",
    ]

    text = _find(failed, "text")
    assert text.get(f"{{{XML_NS}}}lang") == "en"
    assert text.get("see") == "see.txt"
    assert text.get("fpi") == "fpi-value"
    assert text.get("icon") == "icon.png"
    assert text.text == "Missing "

    emphases = _findall(text, "emph")
    assert [element.text for element in emphases] == ["code", None]
    assert emphases[1].get("class") is None
    assert emphases[1].find(f"{{{SVRL}}}emph") is None

    [span] = _findall(text, "span")
    assert span.get("class") == "s"
    assert span.text == "here"

    [direction] = _findall(text, "dir")
    assert direction.get("dir") == "ltr"
    assert direction.text == "D"

    plain = text.find("x")
    assert plain is not None
    assert plain.text == "U"

    [foreign] = text.findall("{urn:foreign}x")
    assert foreign.get("a") == "b"
    assert foreign.get("{urn:foreign}fa") == "c"
    assert foreign.text == "F"


def test_svrl_successful_report_is_emitted() -> None:
    root = _svrl(_rich_report())
    [reported] = _findall(root, "successful-report")

    assert reported.get("test") == "true()"
    assert reported.get("location") == "/root[1]/{urn:example}item[1]"
    assert reported.get("id") == "rep"
    assert _find(reported, "text").text == "Found"
    assert len(_findall(root, "failed-assert")) == 1


def test_svrl_diagnostics_and_properties_keep_reference_metadata() -> None:
    root = _svrl(_rich_report())
    failed = _findall(root, "failed-assert")[0]

    [diagnostic] = _findall(failed, "diagnostic-reference")
    assert diagnostic.get("diagnostic") == "d"
    assert diagnostic.get(f"{{{XML_NS}}}lang") is None
    assert diagnostic.get("role") is None
    diagnostic_text = _find(diagnostic, "text")
    assert diagnostic_text.get(f"{{{XML_NS}}}lang") == "en"
    assert diagnostic_text.text == "diag c1"

    [property_reference] = _findall(failed, "property-reference")
    assert property_reference.get("property") == "prop"
    assert property_reference.get("scheme") == "urn:scheme"
    assert property_reference.get(f"{{{XML_NS}}}lang") is None
    assert property_reference.get("role") == "meta"
    property_text = _find(property_reference, "text")
    assert property_text.get(f"{{{XML_NS}}}lang") == "de"
    assert property_text.text == "prop e:item"


# -- location paths and document identity ------------------------------------


def test_svrl_locations_cover_root_comments_and_processing_instructions() -> None:
    report = _report(
        b"<root><!--one--><!--two--><?pi x?></root>",
        """
        <s:pattern id="comments">
          <s:rule id="rc" context="/root/comment()">
            <s:assert id="ac" test="false()" subject=".">comment</s:assert>
          </s:rule>
        </s:pattern>
        <s:pattern id="pis">
          <s:rule id="rp" context="/root/processing-instruction('pi')">
            <s:assert id="ap" test="false()" subject=".">pi</s:assert>
          </s:rule>
        </s:pattern>
        <s:pattern id="doc">
          <s:rule id="rd" context="/">
            <s:assert id="ad" test="false()" subject=".">document</s:assert>
          </s:rule>
        </s:pattern>
        <s:pattern id="unused">
          <s:rule id="ru" context="/nope">
            <s:assert id="au" test="false()">never</s:assert>
          </s:rule>
        </s:pattern>
        """,
        document_uri=None,
    )
    root = _svrl(report)

    locations = {node.get("location") for node in root.iter(f"{{{SVRL}}}failed-assert")}
    assert locations == {
        "/root[1]/comment()[1]",
        "/root[1]/comment()[2]",
        "/root[1]/processing-instruction('pi')[1]",
        "/",
    }
    for active in _findall(root, "active-pattern"):
        assert active.get("documents") is None
    unused = next(
        active for active in _findall(root, "active-pattern") if active.get("id") == "unused"
    )
    assert list(unused) == []
    for fired in _iterall(root, "fired-rule"):
        assert fired.get("document") is None


def test_svrl_records_subordinate_document_identity(tmp_path: Path) -> None:
    main = tmp_path / "main.xml"
    sub = tmp_path / "sub.xml"
    main.write_text("<root/>", encoding="utf-8")
    sub.write_text("<root/>", encoding="utf-8")
    report = validate_xdm(
        _compile(
            """
            <s:pattern id="p" documents="'sub.xml'">
              <s:rule id="r" context="/root">
                <s:assert id="a" test="false()">bad</s:assert>
              </s:rule>
            </s:pattern>
            """,
            attrs='queryBinding="xslt2"',
        ),
        XdmDocument.parse(main),
    )
    root = _svrl(report)

    expected = [main.resolve().as_uri(), sub.resolve().as_uri()]
    assert [active.get("documents") for active in _findall(root, "active-pattern")] == expected
    assert [fired.get("document") for fired in _iterall(root, "fired-rule")] == expected


# -- prefix handling and malformed records -----------------------------------


def test_svrl_uses_deterministic_prefixes_that_avoid_schema_bindings() -> None:
    report = _report(
        b"<root/>",
        """
        <s:ns prefix="svrl" uri="urn:other"/>
        <s:ns prefix="ns0" uri="urn:taken"/>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert test="false()"><f:x/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='xmlns:f="urn:foreign"',
    )
    serialized = report.to_svrl()
    root = ET.fromstring(serialized)

    assert serialized.count('xmlns:svrl="http://purl.oclc.org/dsdl/svrl"') == 1
    assert 'xmlns:ns1="urn:foreign"' in serialized
    [foreign] = root.iter("{urn:foreign}x")
    assert foreign is not None
    assert [
        (entry.get("prefix"), entry.get("uri"))
        for entry in _findall(root, "ns-prefix-in-attribute-values")
    ] == [("ns0", "urn:taken"), ("svrl", "urn:other")]


def test_svrl_does_not_declare_an_empty_namespace_uri() -> None:
    report = _report(
        b"<root/>",
        """
        <s:ns prefix="empty" uri=""/>
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert test="true()">ok</s:assert>
          </s:rule>
        </s:pattern>
        """,
    )
    serialized = report.to_svrl()
    root = ET.fromstring(serialized)

    assert "xmlns:empty" not in serialized
    assert [
        (entry.get("prefix"), entry.get("uri"))
        for entry in _findall(root, "ns-prefix-in-attribute-values")
    ] == [("empty", "")]


def _malformed_inputs() -> tuple[CompiledSchema, XdmDocument]:
    schema = _compile(
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule></s:pattern>'
    )
    instance = _instance(b"<root/>", document_uri="urn:test:doc")
    return schema, instance


def _fired(
    instance: XdmDocument,
    *,
    pattern_id: str = "p",
    rule_id: str = "r",
    ordinal: int | None = None,
) -> FiredRule:
    return FiredRule(
        pattern_id=pattern_id,
        rule_id=rule_id,
        context=instance,
        origin=None,
        document_uri=instance.document_uri,
        pattern_ordinal=ordinal,
    )


def _outcome(
    instance: XdmDocument,
    *,
    pattern_id: str = "p",
    rule_id: str = "r",
    check_id: str = "a",
    message: SchematronMessage | None = None,
    see: str | None = None,
    ordinal: int | None = None,
) -> SchematronOutcome:
    return SchematronOutcome(
        kind="failed_assert",
        test="false()",
        context=instance,
        pattern_id=pattern_id,
        rule_id=rule_id,
        check_id=check_id,
        origin=None,
        document_uri=instance.document_uri,
        message=message,
        subjects=(instance,),
        see=see,
        pattern_ordinal=ordinal,
    )


def test_svrl_rejects_a_report_without_active_patterns() -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(schema=schema, instance=instance)

    with pytest.raises(SchematronSerializationError, match="active-pattern"):
        report.to_svrl()


def test_svrl_rejects_outcomes_without_a_matching_fired_rule() -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        outcomes=(_outcome(instance),),
    )

    with pytest.raises(SchematronSerializationError, match="matching fired rule"):
        report.to_svrl()


def test_svrl_rejects_records_for_an_undeclared_active_pattern() -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("other", None, instance.document_uri, 1),),
        fired_rules=(_fired(instance, ordinal=0),),
    )

    with pytest.raises(SchematronSerializationError, match="does not declare"):
        report.to_svrl()


def test_svrl_groups_hand_built_records_by_ordinal_never_by_pattern_id() -> None:
    """Two identifier-less patterns on one document keep their own records."""
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        # The authored ids disagree with the ordinals on purpose: grouping by
        # id would pair the first active pattern with the second rule.
        active_patterns=(
            ActivePattern("same", None, instance.document_uri, 1),
            ActivePattern("same", None, instance.document_uri, 0),
        ),
        fired_rules=(
            _fired(instance, rule_id="r0", ordinal=0),
            _fired(instance, rule_id="r1", ordinal=1),
        ),
        outcomes=(
            _outcome(instance, rule_id="r1", check_id="b", ordinal=1),
            _outcome(instance, rule_id="r0", check_id="a", ordinal=0),
        ),
    )

    serialized = report.to_svrl()
    root = ET.fromstring(serialized)

    assert [(child.tag, child.get("id")) for child in root] == [
        (f"{{{SVRL}}}active-pattern", "same"),
        (f"{{{SVRL}}}fired-rule", "r1"),
        (f"{{{SVRL}}}failed-assert", "b"),
        (f"{{{SVRL}}}active-pattern", "same"),
        (f"{{{SVRL}}}fired-rule", "r0"),
        (f"{{{SVRL}}}failed-assert", "a"),
    ]
    _assert_svrl_conforms(serialized)


def test_svrl_rejects_indistinguishable_active_patterns() -> None:
    """Records without an ordinal are one group per document, never merged silently."""
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(
            ActivePattern(None, None, instance.document_uri),
            ActivePattern(None, None, instance.document_uri),
        ),
    )

    with pytest.raises(SchematronSerializationError, match="indistinguishable"):
        report.to_svrl()


def test_svrl_manual_report_with_matching_records_is_standard() -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(_fired(instance),),
        outcomes=(_outcome(instance),),
    )

    serialized = report.to_svrl()
    root = ET.fromstring(serialized)
    assert [child.tag for child in root] == [
        f"{{{SVRL}}}active-pattern",
        f"{{{SVRL}}}fired-rule",
        f"{{{SVRL}}}failed-assert",
    ]
    [assertion] = _findall(root, "failed-assert")
    assert _find(assertion, "text").text is None
    _assert_svrl_conforms(serialized)


def _message_report(message: SchematronMessage, *, see: str | None = None) -> SchematronReport:
    schema, instance = _malformed_inputs()
    return _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(_fired(instance),),
        outcomes=(_outcome(instance, message=message, see=see),),
    )


def test_svrl_rejects_element_content_inside_text_only_rich_text() -> None:
    message = SchematronMessage(
        parts=(
            MessagePart(
                text="x",
                name=f"{{{NS}}}emph",
                children=(MessagePart(text="y", name="{urn:foreign}b"),),
            ),
        )
    )

    with pytest.raises(SchematronSerializationError, match="text-only"):
        _message_report(message).to_svrl()


def test_svrl_rejects_svrl_rich_text_nested_inside_foreign_markup() -> None:
    message = SchematronMessage(
        parts=(
            MessagePart(
                text="x",
                name="{urn:foreign}b",
                children=(MessagePart(text="y", name=f"{{{NS}}}emph"),),
            ),
        )
    )

    with pytest.raises(SchematronSerializationError, match="foreign markup"):
        _message_report(message).to_svrl()


@pytest.mark.parametrize(
    "part",
    [
        MessagePart(text="x", name=f"{{{NS}}}span"),
        MessagePart(text="x", name=f"{{{NS}}}emph", attributes=(("extra", "x"),)),
        MessagePart(
            text="x",
            name=f"{{{NS}}}emph",
            attributes=(("{urn:foreign}extra", "x"),),
        ),
        MessagePart(
            text="x",
            name=f"{{{NS}}}dir",
            attributes=(("value", "ltr"), ("dir", "rtl")),
        ),
        MessagePart(text="x", name=f"{{{SVRL}}}foo"),
        MessagePart(text="x", name=None, children=(MessagePart(text="y"),)),
        MessagePart(
            text="x",
            name=f"{{{NS}}}emph",
            children=(MessagePart(text="y", children=(MessagePart(text="z"),)),),
        ),
    ],
)
def test_svrl_rejects_unrepresentable_message_parts(part: MessagePart) -> None:
    message = SchematronMessage(parts=(part,))

    with pytest.raises(SchematronSerializationError):
        _message_report(message).to_svrl()


def test_svrl_round_trips_xml_10_text_and_attribute_characters() -> None:
    report = _report(
        b"<root/>",
        """
        <s:pattern id="p">
          <s:rule context="/">
            <s:assert id="a" test="false()" see="a&#9;b&#10;c&#13;d">snowman \u2603&#13;b&#9;c&#10;d</s:assert>
          </s:rule>
        </s:pattern>
        """,
    )
    serialized = report.to_svrl()
    root = ET.fromstring(serialized)
    [assertion] = _findall(root, "failed-assert")
    text = _find(assertion, "text")

    assert text.get("see") == "a\tb\nc\rd"
    assert text.text == "snowman \u2603\rb\tc\nd"
    assert 'see="a&#9;b&#10;c&#13;d"' in serialized
    assert "snowman \u2603&#13;b\tc\nd" in serialized
    _assert_svrl_conforms(serialized)


@pytest.mark.parametrize(
    ("message", "see"),
    [
        (SchematronMessage(parts=(MessagePart(text="bad\x01"),)), None),
        (SchematronMessage(parts=(MessagePart(text="bad\ud800"),)), None),
        (SchematronMessage(parts=(MessagePart(text="ok"),)), "bad\x01"),
    ],
)
def test_svrl_rejects_characters_forbidden_by_xml_10(
    message: SchematronMessage, see: str | None
) -> None:
    with pytest.raises(SchematronSerializationError, match=r"XML 1\.0"):
        _message_report(message, see=see).to_svrl()
