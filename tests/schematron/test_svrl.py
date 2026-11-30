"""Native SVRL serialization from one immutable Schematron report.

The serializer walks the active-pattern, fired-rule, and outcome records in
their production order.  It never reparses the instance, never infers a
severity from a flag, and never adds a generator marker.
"""

from __future__ import annotations

import hashlib
import io
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from pyxsd.relaxng.schema import RelaxNGSchema
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schematron import compile as compile_schematron
from pyxsd.schematron import schematron_error_to_svrl
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.errors import (
    SchematronCompileError,
    SchematronError,
    SchematronEvaluationError,
    SchematronLimitError,
)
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
_FIXTURES = Path(__file__).parent / "fixtures"
_SVRL_FIXTURE = _FIXTURES / "svrl-2025.rnc"
_SVRL_SOURCE = _FIXTURES / "svrl-2025.SOURCE.md"
_SVRL_LICENSE = _FIXTURES / "svrl-2025.LICENSE"
_SVRL_SHA256 = "e32d196ba283fd72acd2dd51c8bf18f38d1bb921571cde8968f8fa3de5ce6ef3"
_SVRL_2016_FIXTURE = _FIXTURES / "svrl.rnc"
_SVRL_2016_SHA256 = "ce96eaed89ec4894a5966a7cc2fc5382adf0dd9ecefc15bb3da18f708a9295d7"


def _document(body: str, *, attrs: str = "") -> str:
    return f'<s:schema xmlns:s="{NS}" {attrs}>{body}</s:schema>'


def _compile(body: str, *, attrs: str = "") -> CompiledSchema:
    source = load_schema_source(io.StringIO(_document(body, attrs=attrs)))
    return compile_expanded(expand_abstract(source))


def _instance(xml: bytes, *, document_uri: str | None = None) -> XdmDocument:
    return XdmDocument.parse(xml, document_uri=document_uri)


def _file_reference(path: Path) -> str:
    """The 2025-legal ``file:`` form of a path's already-encoded file URI."""
    return "file:" + urlsplit(path.resolve().as_uri()).path


def _assert_single_encoded_file_reference(document: str | None, path: Path) -> None:
    expected = _file_reference(path)
    assert document == expected
    assert "%2520" not in expected
    assert "%2525" not in expected
    parts = urlsplit(expected)
    assert Path(unquote(parts.path)).resolve() == path.resolve()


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


def _grammar_violations(fixture: Path, serialized: str) -> list[str]:
    """The formatted RELAX NG errors of *serialized* against one pinned grammar."""
    grammar = RelaxNGSchema.compile(fixture)
    document = grammar.parse(io.StringIO(serialized), typed=False)
    return [issue.format() for issue in document.report.errors]


def _assert_svrl_conforms(serialized: str) -> None:
    """Assert conformance to the pinned ISO/IEC 19757-3:2025 SVRL grammar."""
    violations = _grammar_violations(_SVRL_FIXTURE, serialized)
    assert not violations, violations


def _assert_svrl_conforms_to_2016(serialized: str) -> None:
    """Assert conformance to the pinned 2016 SVRL grammar."""
    violations = _grammar_violations(_SVRL_2016_FIXTURE, serialized)
    assert not violations, violations


def _assert_svrl_conforms_to_both_grammars(serialized: str) -> None:
    """Assert conformance expected of a report built from 2016 constructs only."""
    _assert_svrl_conforms(serialized)
    _assert_svrl_conforms_to_2016(serialized)


class _MemoryPolicy:
    """A resource policy over named in-memory bytes."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        try:
            return ResourceData(source, self.files[source])
        except KeyError:
            raise ResourcePolicyError(f"{source} is not an authorized resource") from None

    def parse(self, data: ResourceData, context: object) -> ET.Element:
        return ET.fromstring(data.content)


def _manual_report(
    *,
    schema: CompiledSchema,
    instance: XdmDocument,
    active_patterns: tuple[ActivePattern, ...] = (),
    fired_rules: tuple[FiredRule, ...] = (),
    outcomes: tuple[SchematronOutcome, ...] = (),
    phase: str | None = None,
    resolved_phase: str | None = None,
) -> SchematronReport:
    return SchematronReport(
        schema=schema,
        instance=instance,
        phase=phase,
        active_patterns=active_patterns,
        fired_rules=fired_rules,
        outcomes=outcomes,
        resolved_phase=resolved_phase,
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
    assert active.get("documents") is None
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
    _assert_svrl_conforms_to_both_grammars(serialized)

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
    # A 2016-construct schema: the 2016 grammar has no role on this element.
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


def test_svrl_diagnostic_role_is_emitted_for_a_2025_edition_schema_only() -> None:
    """``svrl:diagnostic-reference/@role`` exists in the 2025 grammar only."""
    serialized = _report(
        _RICH_XML, _RICH_BODY, attrs='xmlns:f="urn:foreign" schematronEdition="2025"'
    ).to_svrl()
    [diagnostic] = _findall(
        _findall(ET.fromstring(serialized), "failed-assert")[0], "diagnostic-reference"
    )
    assert diagnostic.get("role") == "diag"
    _assert_svrl_conforms(serialized)

    payload = json.loads(_rich_report().to_json())
    [failed] = [outcome for outcome in payload["outcomes"] if outcome["diagnostics"]]
    # The native role is projected to JSON whatever the edition.
    assert failed["diagnostics"][0]["role"] == "diag"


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


def test_svrl_records_subordinate_document_identity() -> None:
    sub_uri = "https://example.test/sub.xml"
    report = validate_xdm(
        _compile(
            f"""
            <s:pattern id="p" documents="'{sub_uri}'">
              <s:rule id="r" context="/root">
                <s:assert id="a" test="false()">bad</s:assert>
              </s:rule>
            </s:pattern>
            """,
            attrs='queryBinding="xslt2"',
        ),
        XdmDocument.parse(b"<root/>", document_uri="urn:test:main"),
        resource_policy=_MemoryPolicy({sub_uri: b"<root/>"}),
    )
    root = _svrl(report)

    assert [active.get("documents") for active in _findall(root, "active-pattern")] == [
        f"'{sub_uri}'",
        f"'{sub_uri}'",
    ]
    assert [fired.get("document") for fired in _iterall(root, "fired-rule")] == [
        "urn:test:main",
        sub_uri,
    ]
    _assert_svrl_conforms_to_both_grammars(report.to_svrl())


def test_svrl_represents_a_file_document_uri_as_an_encoded_file_reference(
    tmp_path: Path,
) -> None:
    """A ``file:///`` URI loses only its empty authority, never its encoding."""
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
    documents = [fired.get("document") for fired in _iterall(root, "fired-rule")]
    _assert_single_encoded_file_reference(documents[0], main)
    _assert_single_encoded_file_reference(documents[1], sub)
    payload = json.loads(report.to_json())
    assert [rule["document_uri"] for rule in payload["fired_rules"]] == [
        main.resolve().as_uri(),
        sub.resolve().as_uri(),
    ]
    _assert_svrl_conforms_to_both_grammars(report.to_svrl())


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
    rule_id: str | None = "r",
    ordinal: int | None = None,
    firing_id: int | None = None,
    context: XdmDocument | None = None,
) -> FiredRule:
    return FiredRule(
        pattern_id=pattern_id,
        rule_id=rule_id,
        context=context if context is not None else instance,
        origin=None,
        document_uri=instance.document_uri,
        pattern_ordinal=ordinal,
        firing_id=firing_id,
    )


def _outcome(
    instance: XdmDocument,
    *,
    pattern_id: str = "p",
    rule_id: str | None = "r",
    check_id: str = "a",
    message: SchematronMessage | None = None,
    see: str | None = None,
    ordinal: int | None = None,
    firing_id: int | None = None,
    flags: tuple[str, ...] = (),
    subjects: tuple[object, ...] | None = None,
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
        subjects=(instance,) if subjects is None else subjects,  # type: ignore[arg-type]
        see=see,
        pattern_ordinal=ordinal,
        firing_id=firing_id,
        flags=flags,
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
    _assert_svrl_conforms_to_both_grammars(serialized)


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
    _assert_svrl_conforms_to_both_grammars(serialized)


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
    _assert_svrl_conforms_to_both_grammars(serialized)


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


# -- pinned 2016 grammar: output built from 2016 constructs only ---------------


def test_pinned_2016_svrl_grammar_matches_hash_and_provenance() -> None:
    data = _SVRL_2016_FIXTURE.read_bytes()
    assert hashlib.sha256(data).hexdigest() == _SVRL_2016_SHA256
    assert "Copyright © ISO/IEC 2019" in data[:200].decode("utf-8")

    readme = (_FIXTURES / "README.md").read_text(encoding="utf-8")
    assert _SVRL_2016_SHA256 in readme
    assert "755d9af4c3f7e3948caa1649dd095186f1f94433" in readme


_SVRL_2016_CASES = (
    pytest.param(
        _RICH_XML,
        _RICH_BODY,
        'xmlns:f="urn:foreign"',
        None,
        id="assert-report-diagnostics-properties-rich-text",
    ),
    pytest.param(
        _RICH_XML,
        _RICH_BODY.replace(
            '<s:pattern id="p">',
            '<s:phase id="chosen"><s:active pattern="p"/></s:phase><s:pattern id="p">',
        ),
        'xmlns:f="urn:foreign"',
        "chosen",
        id="selected-phase",
    ),
    pytest.param(
        b"<root/>",
        """
        <s:title>Payment Rules</s:title>
        <s:pattern id="p" title="Pattern title" role="structural">
          <s:rule id="r" context="/" role="context" flag="warn info">
            <s:assert test="true()">ok</s:assert>
          </s:rule>
        </s:pattern>
        """,
        'schemaVersion="2.1"',
        None,
        id="titles-roles-flags-and-successful-report",
    ),
    pytest.param(
        b'<root code="7"/>',
        """
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert id="a" test="false()">code is {@code}</s:assert>
          </s:rule>
        </s:pattern>
        """,
        'queryBinding="xslt3"',
        None,
        id="text-value-template",
    ),
    pytest.param(
        b'<root code="7"/>',
        """
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert id="a" test="false()">bad <s:name path="@code"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        'queryBinding="xslt"',
        None,
        id="name-path",
    ),
    pytest.param(
        b"<root><!--one--><?pi x?></root>",
        """
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert test="false()"><f:x a="b">F</f:x>|<s:span class="s">here</s:span></s:assert>
          </s:rule>
        </s:pattern>
        """,
        'xmlns:f="urn:foreign"',
        None,
        id="foreign-markup-and-comment-locations",
    ),
)


@pytest.mark.parametrize(("xml", "body", "attrs", "phase"), _SVRL_2016_CASES)
def test_svrl_for_2016_constructs_conforms_to_both_pinned_grammars(
    xml: bytes, body: str, attrs: str, phase: str | None
) -> None:
    """A report built from 2016 constructs is valid 2016 SVRL, not only 2025 SVRL."""
    serialized = _report(xml, body, attrs=attrs, phase=phase).to_svrl()

    assert "schematronEdition" not in serialized
    _assert_svrl_conforms_to_both_grammars(serialized)


def test_2016_grammar_rejects_2025_only_output() -> None:
    """The 2016 check discriminates: the edition marker and ``svrl:error`` are 2025-only."""
    edition = _report(
        b"<root/>",
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule></s:pattern>',
        attrs='schematronEdition="2025"',
    ).to_svrl()
    assert not _grammar_violations(_SVRL_FIXTURE, edition)
    assert _grammar_violations(_SVRL_2016_FIXTURE, edition)

    error = schematron_error_to_svrl(SchematronError("generic failure"))
    assert not _grammar_violations(_SVRL_FIXTURE, error)
    assert _grammar_violations(_SVRL_2016_FIXTURE, error)


# -- pinned 2025 grammar and 2025 native metadata ----------------------------


def test_pinned_2025_svrl_grammar_matches_hash_and_provenance() -> None:
    data = _SVRL_FIXTURE.read_bytes()
    assert hashlib.sha256(data).hexdigest() == _SVRL_SHA256
    assert "Copyright © ISO/IEC 2024" in data[:600].decode("utf-8")

    source = _SVRL_SOURCE.read_text(encoding="utf-8")
    assert _SVRL_SHA256 in source
    assert "f12483d056f97feac7630dea1949449d72741271" in source
    assert "svrl.rnc" in source

    license_text = _SVRL_LICENSE.read_text(encoding="utf-8")
    assert "Copyright © ISO/IEC 2024" in license_text
    assert "THIS SCHEMA HAS BEEN MODIFIED" in license_text


def test_svrl_2025_active_group_carries_title_role_documents_and_rule_metadata() -> None:
    main_uri = "urn:test:main"
    sub_uri = "https://example.test/sub.xml"
    schema = _compile(
        f"""
        <s:group id="g" role="group-role" documents="'{sub_uri}'">
          <s:title>Group Title</s:title>
          <s:rule id="r" context="/root" role="rule-role" flag="rule-flag">
            <s:assert id="a" test="false()" severity="fatal" flag="one two"
                role="check-role">bad</s:assert>
          </s:rule>
        </s:group>
        """,
        attrs='queryBinding="xslt2" schematronEdition="2025"',
    )
    instance = XdmDocument.parse(b"<root><name>x</name></root>", document_uri=main_uri)
    policy = _MemoryPolicy({sub_uri: b"<root><name>y</name></root>"})
    report = validate_xdm(schema, instance, resource_policy=policy)

    root = _svrl(report)
    assert root.get("schematronEdition") == "2025"
    assert _findall(root, "active-pattern") == []
    groups = _findall(root, "active-group")
    assert [
        (group.get("id"), group.get("name"), group.get("role"), group.get("documents"))
        for group in groups
    ] == [
        ("g", "Group Title", "group-role", f"'{sub_uri}'"),
        ("g", "Group Title", "group-role", f"'{sub_uri}'"),
    ]

    fired = _iterall(root, "fired-rule")
    assert [rule.get("document") for rule in fired] == [main_uri, sub_uri]
    assert [(rule.get("role"), rule.get("flag")) for rule in fired] == [
        ("rule-role", "rule-flag"),
        ("rule-role", "rule-flag"),
    ]

    failed = _findall(root, "failed-assert")
    assert [assertion.get("severity") for assertion in failed] == ["fatal", "fatal"]
    assert [assertion.get("flag") for assertion in failed] == ["one two", "one two"]
    assert [assertion.get("role") for assertion in failed] == ["check-role", "check-role"]
    _assert_svrl_conforms(report.to_svrl())


def test_svrl_2025_pattern_title_role_and_absent_documents() -> None:
    report = _report(
        b"<root/>",
        """
        <s:pattern id="p" role="main-role">
          <s:title>Pattern Title</s:title>
          <s:rule context="/">
            <s:assert test="true()">ok</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='schematronEdition="2025"',
    )

    root = _svrl(report)
    [active] = _findall(root, "active-pattern")
    assert active.get("name") == "Pattern Title"
    assert active.get("role") == "main-role"
    assert active.get("documents") is None
    assert root.get("schematronEdition") == "2025"
    _assert_svrl_conforms(report.to_svrl())


def test_svrl_2025_visit_each_keeps_outer_rule_and_visited_item_identity() -> None:
    report = _report(
        b"<root><item>a</item><item>b</item></root>",
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="item">
            <s:assert id="a" test=". = 'a'">no</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    [outcome] = report.outcomes
    assert outcome.visited_ordinal == 1
    root = _svrl(report)
    [fired] = _findall(root, "fired-rule")
    assert fired.get("context") == "/root[1]"
    assert fired.get("visit-each") == "item"
    assert fired.get("document") == "urn:test:main"
    [failed] = _findall(root, "failed-assert")
    assert failed.get("location") == "/root[1]/item[2]"

    payload = json.loads(report.to_json())["outcomes"][0]
    assert payload["firing_id"] == outcome.firing_id
    assert {
        key: payload["visited"][key]
        for key in ("ordinal", "path", "document_uri", "instance_node", "value")
    } == {
        "ordinal": 1,
        "path": "/root[1]/item[2]",
        "document_uri": "urn:test:main",
        "instance_node": True,
        "value": None,
    }
    assert payload["visited"]["span"] is not None
    _assert_svrl_conforms(report.to_svrl())


def test_svrl_2025_resolved_phase_replaces_the_selector_token() -> None:
    body = """
        <s:phase id="dynamic" when="true()"><s:active pattern="p"/></s:phase>
        <s:pattern id="p">
          <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
        </s:pattern>
    """
    selected = _report(b"<root/>", body, phase="#ANY")
    assert selected.phase == "#ANY"
    assert selected.resolved_phase == "dynamic"
    assert _svrl(selected).get("phase") == "dynamic"
    payload = json.loads(selected.to_json())
    assert payload["phase"] == "#ANY"
    assert payload["resolved_phase"] == "dynamic"

    unmatched = _report(b"<root/>", body.replace('when="true()"', 'when="false()"'), phase="#ANY")
    assert unmatched.resolved_phase is None
    assert _svrl(unmatched).get("phase") is None
    assert json.loads(unmatched.to_json())["resolved_phase"] is None

    default = _report(
        b"<root/>",
        body,
        attrs='defaultPhase="dynamic"',
    )
    assert default.resolved_phase == "dynamic"
    assert _svrl(default).get("phase") == "dynamic"


def test_svrl_2025_zero_fired_rules_keeps_the_active_group() -> None:
    report = _report(
        b"<root/>",
        """
        <s:group id="g">
          <s:rule context="/missing"><s:assert test="false()">never</s:assert></s:rule>
        </s:group>
        """,
    )

    root = _svrl(report)
    [active] = _findall(root, "active-group")
    assert active.get("id") == "g"
    assert _findall(root, "fired-rule") == []
    _assert_svrl_conforms(report.to_svrl())


def test_svrl_2025_identifierless_group_rules_at_one_node_pair_exactly() -> None:
    report = _report(
        b"<root/>",
        """
        <s:group id="g">
          <s:rule context="/root"><s:assert id="a" test="false()">a</s:assert></s:rule>
          <s:rule context="/root"><s:assert id="b" test="false()">b</s:assert></s:rule>
        </s:group>
        """,
    )

    assert [rule.firing_id for rule in report.fired_rules] == [0, 1]
    assert [outcome.firing_id for outcome in report.outcomes] == [0, 1]
    assert len(report.fired_rules) == 2

    root = _svrl(report)
    assert [(child.tag.rsplit("}", 1)[-1], child.get("id")) for child in root] == [
        ("active-group", "g"),
        ("fired-rule", None),
        ("failed-assert", "a"),
        ("fired-rule", None),
        ("failed-assert", "b"),
    ]
    _assert_svrl_conforms(report.to_svrl())


def test_svrl_2025_manual_firings_pair_by_identity_never_by_list_order() -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(
            _fired(instance, rule_id=None, firing_id=1),
            _fired(instance, rule_id=None, firing_id=0),
        ),
        outcomes=(
            _outcome(instance, rule_id=None, check_id="b", firing_id=1),
            _outcome(instance, rule_id=None, check_id="a", firing_id=0),
        ),
    )

    root = _svrl(report)
    assert [child.tag.rsplit("}", 1)[-1] for child in root] == [
        "active-pattern",
        "fired-rule",
        "failed-assert",
        "fired-rule",
        "failed-assert",
    ]
    assert [child.get("id") for child in root] == ["p", None, "b", None, "a"]
    _assert_svrl_conforms(report.to_svrl())


def test_svrl_2025_rejects_ambiguous_firings_without_identity() -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(
            _fired(instance, rule_id=None),
            _fired(instance, rule_id=None),
        ),
    )

    with pytest.raises(SchematronSerializationError, match="firing identity"):
        report.to_svrl()


def test_svrl_2025_rejects_a_pseudo_selector_as_the_resolved_phase() -> None:
    schema, instance = _malformed_inputs()
    report = SchematronReport(
        schema=schema,
        instance=instance,
        phase="#ANY",
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(_fired(instance),),
        outcomes=(_outcome(instance),),
        resolved_phase="#ANY",
    )

    with pytest.raises(SchematronSerializationError, match="NMTOKEN"):
        report.to_svrl()


def test_svrl_2025_rejects_an_empty_flag_token() -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(_fired(instance),),
        outcomes=(_outcome(instance, flags=("",)),),
    )

    with pytest.raises(SchematronSerializationError, match="flag"):
        report.to_svrl()


# -- constructed trees, foreign subjects, and zero active patterns -----------


_CONSTRUCTED_MESSAGES = (
    "analyze-string('abc', 'b')/*",
    "parse-xml('&lt;x&gt;&lt;y/&gt;&lt;/x&gt;')/*",
)


@pytest.mark.parametrize("expression", _CONSTRUCTED_MESSAGES)
def test_svrl_2025_message_part_nodes_from_constructed_trees_have_no_location(
    expression: str,
) -> None:
    report = _report(
        b"<root/>",
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="{expression}">
            <s:assert id="a" test="false()"><s:value-of select="."/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    outcomes = json.loads(report.to_json())["outcomes"]
    nodes = [
        node
        for outcome in outcomes
        for part in outcome["message"]["parts"]
        for node in part["nodes"]
    ]
    assert nodes
    assert all(
        node
        == {
            "path": None,
            "document_uri": None,
            "span": None,
            "instance_node": False,
        }
        for node in nodes
    )
    serialized = report.to_svrl()
    assert "<memory>" not in serialized
    assert "<result>" not in serialized
    _assert_svrl_conforms(serialized)


@pytest.mark.parametrize("subject", ["parse-xml('&lt;x/&gt;')", "parse-xml('&lt;x/&gt;')/*"])
def test_svrl_2025_rejects_a_synthetic_explicit_subject(subject: str) -> None:
    report = _report(
        b"<root/>",
        f"""
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert id="a" test="false()" subject="{subject}">bad</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    with pytest.raises(SchematronSerializationError, match="instance document"):
        report.to_svrl()
    with pytest.raises(SchematronSerializationError, match="instance document"):
        report.to_json()
    with pytest.raises(SchematronSerializationError, match="instance document"):
        report.to_validation_report()


def test_svrl_2025_foreign_subject_keeps_its_own_document_not_the_primary() -> None:
    main_uri = "urn:test:main"
    sub_uri = "https://example.test/sub.xml"
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert id="a" test="false()" subject="doc('{sub_uri}')/root">bad</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = XdmDocument.parse(b"<root><name>x</name></root>", document_uri=main_uri)
    policy = _MemoryPolicy({sub_uri: b"<root><name>y</name></root>"})
    report = validate_xdm(schema, instance, resource_policy=policy)

    [subject] = json.loads(report.to_json())["outcomes"][0]["subjects"]
    assert subject["document_uri"] == sub_uri
    assert subject["path"] == "/root[1]"
    assert subject["span"] is not None

    root = _svrl(report)
    [fired] = _findall(root, "fired-rule")
    assert fired.get("document") == main_uri
    [failed] = _findall(root, "failed-assert")
    assert failed.get("location") == "/root[1]"
    _assert_svrl_conforms_to_both_grammars(report.to_svrl())


def test_zero_active_phase_does_not_evaluate_from_and_has_no_normal_svrl() -> None:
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
    with pytest.raises(
        SchematronSerializationError, match="2025 SVRL grammar requires at least one"
    ):
        report.to_svrl()


# -- explicit error serialization --------------------------------------------


def _error_from(serialized: str) -> tuple[ET.Element, ET.Element]:
    root = ET.fromstring(serialized)
    assert root.tag == f"{{{SVRL}}}schematron-output"
    [error] = _findall(root, "error")
    assert _findall(root, "failed-assert") == []
    assert _findall(root, "successful-report") == []
    return root, error


def _location_text(location: object) -> str:
    assert hasattr(location, "path")
    path = "/".join(f"{step.name}[{step.index}]" for step in location.path)  # type: ignore[attr-defined]
    rendered = f"/{path}" if path else "/"
    attribute = getattr(location, "attribute", None)
    return rendered if attribute is None else f"{rendered}/@{attribute}"


def test_error_to_svrl_represents_a_compile_error_at_its_source_location(
    tmp_path: Path,
) -> None:
    path = tmp_path / "schema.sch"
    path.write_text(
        f"""<s:schema xmlns:s="{NS}">
          <s:pattern id="p">
            <s:rule context="/"><s:assert id="a" test="1 +">bad</s:assert></s:rule>
          </s:pattern>
        </s:schema>""",
        encoding="utf-8",
    )
    with pytest.raises(SchematronCompileError) as caught:
        compile_expanded(expand_abstract(load_schema_source(path)))
    error = caught.value
    assert error.location is not None

    serialized = schematron_error_to_svrl(error)
    _, element = _error_from(serialized)
    assert element.get("document") == error.location.source
    assert element.get("location") == _location_text(error.location)
    assert element.get("code") is None
    assert element.text == str(error)
    _assert_svrl_conforms(serialized)


def test_error_to_svrl_keeps_typed_outer_and_visited_identity() -> None:
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="item">
            <s:assert id="a" test="if (count(preceding-sibling::item) = 1) then 1 div 0 else 1"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )
    instance = XdmDocument.parse(
        b"<root><item/><item/></root>",
        document_uri="urn:test:main",
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)
    error = caught.value

    assert error.stage == "check"
    assert error.visited_ordinal == 1
    assert error.visited_item is not None
    assert "item" in error.visited_item
    assert error.outer_context is not None
    assert _location_text(error.outer_context) == "/root[1]"
    assert error.location is not None
    assert _location_text(error.location) == "/root[1]/item[2]"
    assert error.document_uri == "urn:test:main"
    assert error.code is not None

    serialized = schematron_error_to_svrl(error)
    _, element = _error_from(serialized)
    assert element.get("document") == "urn:test:main"
    assert element.get("location") == "/root[1]/item[2]"
    assert element.get("code") == error.code
    assert element.text == str(error)
    _assert_svrl_conforms(serialized)


@pytest.mark.parametrize("expression", _CONSTRUCTED_MESSAGES)
def test_error_to_svrl_uses_the_outer_location_for_a_synthetic_visited_item(
    expression: str,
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

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, _instance(b"<root/>"))
    error = caught.value

    assert error.visited_ordinal == 0
    assert error.visited_item == "a synthetic node"
    assert error.outer_context is not None
    assert _location_text(error.location) == "/root[1]"
    assert error.document_uri is None

    serialized = schematron_error_to_svrl(error)
    _, element = _error_from(serialized)
    assert element.get("document") == ""
    assert element.get("location") == "/root[1]"
    _assert_svrl_conforms(serialized)


def test_error_to_svrl_represents_pattern_rule_attached_and_unknown_locations() -> None:
    attached = SchematronEvaluationError(
        "operational error during check",
        location=None,
        pattern_id="p",
        rule_id="r",
        check_id="a",
        code="XPTY0004",
        stage="check",
    )
    serialized = schematron_error_to_svrl(attached)
    _, element = _error_from(serialized)
    assert element.get("document") == ""
    assert element.get("location") == ""
    assert element.get("code") == "XPTY0004"
    assert element.text == "operational error during check"
    _assert_svrl_conforms(serialized)


def test_error_to_svrl_represents_a_limit_error_without_a_document() -> None:
    error = SchematronLimitError("validate", "max_steps", 10, 11)

    serialized = schematron_error_to_svrl(error)
    _, element = _error_from(serialized)
    assert element.get("document") == ""
    assert element.get("location") == ""
    assert element.get("code") is None
    assert element.text == str(error)
    _assert_svrl_conforms(serialized)


def test_error_to_svrl_preserves_escaping_and_is_deterministic() -> None:
    error = SchematronEvaluationError(
        'bad <text> & "quote"\tand\nnewline',
        location=None,
        code='code<&"',
        stage="check",
    )

    serialized = schematron_error_to_svrl(error)
    assert serialized == schematron_error_to_svrl(error)
    assert '<text> & "quote"' not in serialized
    _assert_svrl_conforms(serialized)
    _, element = _error_from(serialized)
    assert element.get("code") == 'code<&"'
    assert element.text == str(error)


def test_error_to_svrl_rejects_a_non_schematron_error() -> None:
    with pytest.raises(TypeError):
        schematron_error_to_svrl(ValueError("not native"))  # type: ignore[arg-type]


def test_error_to_svrl_represents_a_file_uri_as_an_encoded_file_reference(
    tmp_path: Path,
) -> None:
    path = tmp_path / "instance.xml"
    path.write_text("<root/>", encoding="utf-8")
    schema = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/root"><s:assert id="a" test="1 div 0"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, XdmDocument.parse(path))
    error = caught.value

    assert error.document_uri == path.resolve().as_uri()
    serialized = schematron_error_to_svrl(error)
    _, element = _error_from(serialized)
    _assert_single_encoded_file_reference(element.get("document"), path)
    assert element.get("location") == "/root[1]"
    _assert_svrl_conforms(serialized)


def test_evaluation_error_pickles_with_its_new_typed_fields() -> None:
    import pickle

    error = SchematronEvaluationError(
        "boom",
        location=None,
        schema_location=None,
        pattern_id="p",
        rule_id="r",
        check_id="a",
        code="XPTY0004",
        stage="check",
        document_uri="urn:test:main",
        outer_context=None,
        visited_ordinal=2,
        visited_item="XdmAtomic value",
    )

    restored = pickle.loads(pickle.dumps(error))

    assert isinstance(restored, SchematronEvaluationError)
    assert str(restored) == str(error)
    assert restored.pattern_id == "p"
    assert restored.code == "XPTY0004"
    assert restored.document_uri == "urn:test:main"
    assert restored.visited_ordinal == 2
    assert restored.visited_item == "XdmAtomic value"


@pytest.mark.parametrize(
    ("expression", "value"),
    [("(3, 'x')", "3"), ("map{}", None)],
)
def test_json_visited_atomic_items_have_no_instance_location(
    expression: str, value: str | None
) -> None:
    report = _report(
        b"<root/>",
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="{expression}">
            <s:assert id="a" test="false()">no</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    outcome = report.outcomes[0]
    visited = json.loads(report.to_json())["outcomes"][0]["visited"]
    assert visited["ordinal"] == 0
    assert visited["path"] is None
    assert visited["document_uri"] is None
    assert visited["span"] is None
    assert visited["instance_node"] is False
    assert visited["value"] == value
    assert outcome.visited is not None
    _assert_svrl_conforms(report.to_svrl())


def test_svrl_2025_rejects_a_parentless_explicit_subject() -> None:
    report = _report(
        b"<root/>",
        """
        <s:let name="made" as="element()"><x/></s:let>
        <s:pattern id="p">
          <s:rule context="/root">
            <s:assert id="a" test="false()" subject="$made">bad</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronSerializationError, match="no parent"):
        report.to_svrl()


def test_svrl_2025_rejects_a_duplicate_firing_identity() -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(
            _fired(instance, rule_id="r1", firing_id=3),
            _fired(instance, rule_id="r2", firing_id=3),
        ),
    )

    with pytest.raises(SchematronSerializationError, match="share the firing identity 3"):
        report.to_svrl()


def test_error_to_svrl_represents_an_empty_message_and_a_generic_error() -> None:
    empty = schematron_error_to_svrl(SchematronCompileError("no occurrence", location=None))
    _, compile_element = _error_from(empty)
    assert compile_element.get("document") == ""
    assert compile_element.get("location") == ""
    _assert_svrl_conforms(empty)

    empty = schematron_error_to_svrl(SchematronEvaluationError(""))
    _, empty_element = _error_from(empty)
    assert empty_element.get("document") == ""
    assert empty_element.get("location") == ""
    assert empty_element.text is None
    _assert_svrl_conforms(empty)

    generic = schematron_error_to_svrl(SchematronError("generic failure"))
    _, generic_element = _error_from(generic)
    assert generic_element.get("document") == ""
    assert generic_element.get("location") == ""
    assert generic_element.get("code") is None
    assert generic_element.text == "generic failure"
    _assert_svrl_conforms(generic)


def test_json_records_a_hand_built_visited_ordinal_without_an_item() -> None:
    schema, instance = _malformed_inputs()
    outcome = SchematronOutcome(
        kind="failed_assert",
        test="false()",
        context=instance,
        pattern_id="p",
        rule_id="r",
        check_id="a",
        origin=None,
        document_uri=instance.document_uri,
        subjects=(instance,),
        visited_ordinal=0,
        firing_id=0,
    )
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(_fired(instance, firing_id=0),),
        outcomes=(outcome,),
    )

    visited = json.loads(report.to_json())["outcomes"][0]["visited"]
    assert visited == {
        "ordinal": 0,
        "path": None,
        "document_uri": None,
        "span": None,
        "instance_node": False,
        "value": None,
    }


def test_json_foreign_visited_item_keeps_its_own_document_not_the_primary() -> None:
    sub_uri = "https://example.test/sub.xml"
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="doc('{sub_uri}')/root">
            <s:assert id="a" test="false()">no</s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = XdmDocument.parse(b"<root/>", document_uri="urn:test:main")
    policy = _MemoryPolicy({sub_uri: b"<root/>"})
    report = validate_xdm(schema, instance, resource_policy=policy)

    [outcome] = report.outcomes
    assert outcome.subjects == ()
    visited = json.loads(report.to_json())["outcomes"][0]["visited"]
    assert visited["ordinal"] == 0
    assert visited["path"] is None
    assert visited["document_uri"] == sub_uri
    assert visited["span"] is None
    assert visited["instance_node"] is False

    root = _svrl(report)
    [fired] = _findall(root, "fired-rule")
    assert fired.get("document") == "urn:test:main"
    [failed] = _findall(root, "failed-assert")
    assert failed.get("location") == "/root[1]"
    _assert_svrl_conforms(report.to_svrl())


def test_error_to_svrl_uses_the_outer_document_for_a_foreign_visited_item() -> None:
    sub_uri = "https://example.test/sub.xml"
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root" visit-each="doc('{sub_uri}')/root">
            <s:assert id="a" test="1 div 0"/>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = XdmDocument.parse(b"<root/>", document_uri="urn:test:main")
    policy = _MemoryPolicy({sub_uri: b"<root/>"})

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance, resource_policy=policy)
    error = caught.value

    assert error.visited_ordinal == 0
    assert error.document_uri == "urn:test:main"
    assert error.location is not None
    assert _location_text(error.location) == "/root[1]"

    serialized = schematron_error_to_svrl(error)
    _, element = _error_from(serialized)
    assert element.get("document") == "urn:test:main"
    assert element.get("location") == "/root[1]"
    _assert_svrl_conforms(serialized)


@pytest.mark.parametrize(
    "uri",
    ["http://[bad]/x", "file://", "file://[fe80::1%25eth0]/x"],
)
def test_svrl_omits_another_unrepresentable_document_uri(uri: str) -> None:
    schema = _compile(
        '<s:pattern id="p"><s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule></s:pattern>'
    )
    instance = _instance(b"<root/>", document_uri=uri)

    report = validate_xdm(schema, instance)

    root = _svrl(report)
    [fired] = _findall(root, "fired-rule")
    assert fired.get("document") is None
    _assert_svrl_conforms_to_both_grammars(report.to_svrl())


# -- fix round 1: file URI encoding and XSD name characters ------------------


@pytest.mark.parametrize("name", ["a b#%.xml", "a b\u00fc#%.xml"])
def test_public_validate_single_encodes_a_special_file_name(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    try:
        path.write_text("<root/>", encoding="utf-8")
    except UnicodeEncodeError:
        pytest.skip("the filesystem encoding cannot represent this test name")

    schema = compile_schematron(
        _document(
            """
            <s:pattern id="p">
              <s:rule context="/root"><s:assert id="a" test="true()">ok</s:assert></s:rule>
            </s:pattern>
            """
        ).encode()
    )
    report = schema.validate(path)

    [fired] = _findall(_svrl(report), "fired-rule")
    _assert_single_encoded_file_reference(fired.get("document"), path)
    assert json.loads(report.to_json())["fired_rules"][0]["document_uri"] == (
        path.resolve().as_uri()
    )
    _assert_svrl_conforms_to_both_grammars(report.to_svrl())

    failing = compile_schematron(
        _document(
            """
            <s:pattern id="p">
              <s:rule context="/root"><s:assert id="a" test="1 div 0"/></s:rule>
            </s:pattern>
            """,
            attrs='queryBinding="xslt2"',
        ).encode()
    )
    with pytest.raises(SchematronEvaluationError) as caught:
        failing.validate(path)
    serialized = schematron_error_to_svrl(caught.value)
    _, element = _error_from(serialized)
    _assert_single_encoded_file_reference(element.get("document"), path)
    _assert_svrl_conforms(serialized)


def test_svrl_preserves_already_encoded_non_ascii_file_paths() -> None:
    uri = "file:///tmp/caf%C3%A9.xml"
    instance = _instance(b"<root/>", document_uri=uri)

    report = validate_xdm(
        _compile(
            '<s:pattern id="p"><s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule></s:pattern>'
        ),
        instance,
    )
    [fired] = _findall(_svrl(report), "fired-rule")
    assert fired.get("document") == "file:/tmp/caf%C3%A9.xml"
    _assert_svrl_conforms_to_both_grammars(report.to_svrl())

    failing = _compile(
        """
        <s:pattern id="p">
          <s:rule context="/"><s:assert id="a" test="1 div 0"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(failing, instance)
    serialized = schematron_error_to_svrl(caught.value)
    _, element = _error_from(serialized)
    assert element.get("document") == "file:/tmp/caf%C3%A9.xml"
    _assert_svrl_conforms(serialized)


def test_svrl_2025_resolved_phase_uses_xml_name_characters() -> None:
    schema, instance = _malformed_inputs()
    for phase in ("p\u0301", "p\u203f"):
        report = _manual_report(
            schema=schema,
            instance=instance,
            active_patterns=(ActivePattern("p", None, instance.document_uri),),
            fired_rules=(_fired(instance),),
            outcomes=(_outcome(instance),),
            resolved_phase=phase,
        )
        root = _svrl(report)
        assert root.get("phase") == phase
        _assert_svrl_conforms(report.to_svrl())


@pytest.mark.parametrize("phase", ["p\u00b2", " p"])
def test_svrl_2025_rejects_a_non_name_resolved_phase_before_output(phase: str) -> None:
    schema, instance = _malformed_inputs()
    report = _manual_report(
        schema=schema,
        instance=instance,
        active_patterns=(ActivePattern("p", None, instance.document_uri),),
        fired_rules=(_fired(instance),),
        outcomes=(_outcome(instance),),
        resolved_phase=phase,
    )

    with pytest.raises(SchematronSerializationError, match="NMTOKEN"):
        report.to_svrl()


def test_svrl_encodes_a_raw_space_in_an_unencoded_file_uri_once() -> None:
    instance = _instance(b"<root/>", document_uri="file:///tmp/a b.xml")

    report = validate_xdm(
        _compile(
            '<s:pattern id="p"><s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule></s:pattern>'
        ),
        instance,
    )

    [fired] = _findall(_svrl(report), "fired-rule")
    assert fired.get("document") == "file:/tmp/a%20b.xml"
    assert "%2520" not in report.to_svrl()
    _assert_svrl_conforms_to_both_grammars(report.to_svrl())


def test_error_to_svrl_carries_a_parameter_error_document_and_location() -> None:
    schema = _compile(
        '<s:param name="known" value="1"/>'
        '<s:pattern id="p"><s:rule context="/root"><s:assert test="true()"/></s:rule></s:pattern>'
    )
    instance = _instance(b"<root/>", document_uri="urn:instance")

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance, parameters={"unknown": 1})
    error = caught.value
    assert error.document_uri == "urn:instance"
    assert error.location is not None

    serialized = schematron_error_to_svrl(error)
    _, element = _error_from(serialized)
    assert element.get("document") == "urn:instance"
    assert element.get("location") == "/"
    _assert_svrl_conforms(serialized)


def test_json_foreign_message_part_keeps_its_own_document_not_the_primary() -> None:
    sub_uri = "https://example.test/sub.xml"
    schema = _compile(
        f"""
        <s:pattern id="p">
          <s:rule id="r" context="/root">
            <s:assert id="a" test="false()">
              <s:value-of select="doc('{sub_uri}')/root"/>
            </s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = XdmDocument.parse(b"<root/>", document_uri="urn:test:main")
    policy = _MemoryPolicy({sub_uri: b"<root>sub</root>"})
    report = validate_xdm(schema, instance, resource_policy=policy)

    [outcome] = report.outcomes
    assert outcome.message is not None and outcome.message.text.strip() == "sub"
    payload = json.loads(report.to_json())["outcomes"][0]
    [node] = [node for part in payload["message"]["parts"] for node in part["nodes"]]
    assert node["document_uri"] == sub_uri
    assert node["path"] is None
    assert node["span"] is None
    assert node["instance_node"] is False

    [issue] = report.to_validation_report().issues
    assert issue.details is not None
    [node] = [node for part in issue.details["message"]["parts"] for node in part["nodes"]]
    assert node["document_uri"] == sub_uri
    assert node["path"] is None
    assert node["instance_node"] is False
