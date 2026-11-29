"""Public ``pyxsd.schematron`` facade: inputs, phases, and authority.

The facade compiles one immutable schema from a path, bytes, or stream and
validates raw resources, XDM documents and subtrees, and captured common
documents.  A captured ``Document`` is never reparsed: its coherent
``to_xdm()`` view is the validated tree, and an uncaptured, replaced, or
mutated document fails instead of silently reading its raw source again.

Validation authority is explicit.  Without a validation resource policy only
local files are reachable, and a schema compiled with a remote policy does not
lend it to validation.  A supplied validation policy admits raw instances and
subordinate ``document()``/``doc()``/``pattern/@documents`` reads.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from pyxsd.exceptions import PyXSDError
from pyxsd.namespaces import NamespaceContext
from pyxsd.relaxng.schema import RelaxNGSchema
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schema import Schema
from pyxsd.schematron import (
    SchematronEvaluationError,
    SchematronSchema,
)
from pyxsd.schematron import (
    compile as compile_schematron,
)
from pyxsd.schematron.model import node_location_path
from pyxsd.xdm.errors import XdmInputError
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xml_policy import XmlLimits

NS = "http://purl.oclc.org/dsdl/schematron"
XSLT = "http://www.w3.org/1999/XSL/Transform"
XSD = "http://www.w3.org/2001/XMLSchema"
RNG = "http://relaxng.org/ns/structure/1.0"
REMOTE_RULES = "https://example.test/rules.sch"
REMOTE_SUBORDINATE = "https://example.test/sub.xml"

SIMPLE_SCHEMA = (
    f"""<schema xmlns="{NS}">
  <pattern id="p">
    <rule context="/root"><assert id="root" test="@ok = 'yes'">root not ok</assert></rule>
    <rule context="/root/item"><assert id="item" test="@code = 'x'">item not x</assert></rule>
  </pattern>
</schema>"""
).encode()

PHASE_SCHEMA = (
    f"""<schema xmlns="{NS}" defaultPhase="one">
  <phase id="one"><active pattern="p1"/></phase>
  <phase id="two"><active pattern="p2"/></phase>
  <pattern id="p1"><rule context="/root"><assert id="a1" test="false()"/></rule></pattern>
  <pattern id="p2"><rule context="/root"><assert id="a2" test="false()"/></rule></pattern>
</schema>"""
).encode()

REMOTE_DOCUMENTS_SCHEMA = (
    f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <pattern id="p" documents="'{REMOTE_SUBORDINATE}'">
    <rule context="//item"><assert id="a" test="false()">item</assert></rule>
  </pattern>
</schema>"""
).encode()

REMOTE_DOC_CHECK_SCHEMA = (
    f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <pattern id="p">
    <rule context="/root">
      <assert id="a" test="doc('{REMOTE_SUBORDINATE}')/extra/@ok = 'yes'">extra</assert>
    </rule>
  </pattern>
</schema>"""
).encode()

INCLUDED_PATTERN = (
    f"""<pattern xmlns="{NS}" id="remote" documents="'{REMOTE_SUBORDINATE}'">
  <rule context="//item"><assert id="a" test="false()">remote item</assert></rule>
</pattern>"""
).encode()

INCLUDING_SCHEMA = (
    f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <include href="{REMOTE_RULES}"/>
</schema>"""
).encode()

XSD_SOURCE = f"""<xs:schema xmlns:xs="{XSD}">
  <xs:element name="root">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="item" minOccurs="0" maxOccurs="unbounded">
          <xs:complexType><xs:attribute name="code" type="xs:string"/></xs:complexType>
        </xs:element>
      </xs:sequence>
      <xs:attribute name="ok" type="xs:string"/>
    </xs:complexType>
  </xs:element>
</xs:schema>"""

RNG_SOURCE = f"""<element xmlns="{RNG}" name="root">
  <optional><attribute name="ok"/></optional>
  <zeroOrMore>
    <element name="item"><optional><attribute name="code"/></optional></element>
  </zeroOrMore>
</element>"""


class _Policy:
    """A resource policy over named in-memory bytes that records every read."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.reads: list[tuple[str, str | None, str]] = []
        self.parses: list[str] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        try:
            return ResourceData(source, self.files[source])
        except KeyError:
            raise ResourcePolicyError(f"{source} is not an authorized resource") from None

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        self.parses.append(data.source_id)
        return ET.fromstring(data.content)


def _instance_bytes(*, ok: str = "no", code: str = "y") -> bytes:
    return f'<root ok="{ok}"><item code="{code}"/></root>'.encode()


def _captured_xsd_document(tmp_path: Path, xml: str | None = None) -> Any:
    schema_path = tmp_path / "instance.xsd"
    schema_path.write_text(XSD_SOURCE, encoding="utf-8")
    instance_path = tmp_path / "instance.xml"
    instance_path.write_text(xml or '<root ok="no"><item code="y"/></root>', encoding="utf-8")
    schema = Schema.compile(schema_path)
    assert not schema.report.has_errors
    return schema.parse(instance_path, capture_xdm=True)


def test_compile_from_path_bytes_and_stream(tmp_path: Path) -> None:
    schema_bytes = SIMPLE_SCHEMA
    schema_path = tmp_path / "schema.sch"
    schema_path.write_bytes(schema_bytes)

    compiled = [
        compile_schematron(schema_bytes),
        compile_schematron(io.BytesIO(schema_bytes)),
        compile_schematron(schema_path),
        SchematronSchema.compile(schema_bytes),
    ]

    for schema in compiled:
        assert isinstance(schema, SchematronSchema)
        report = schema.validate(_instance_bytes())
        assert [outcome.check_id for outcome in report.outcomes] == ["root", "item"]
        assert report.is_valid is False


def test_validate_raw_paths_bytes_and_streams(tmp_path: Path) -> None:
    schema = compile_schematron(SIMPLE_SCHEMA)
    path = tmp_path / "instance.xml"
    path.write_text('<root ok="no"><item code="y"/></root>', encoding="utf-8")

    from_path = schema.validate(path)
    from_bytes = schema.validate(_instance_bytes())
    from_stream = schema.validate(io.StringIO('<root ok="no"><item code="y"/></root>'))

    assert from_path.instance.source_name == str(path)
    assert from_path.instance.document_uri == path.resolve().as_uri()
    assert from_bytes.instance.source_name == "<memory>"
    assert from_bytes.instance.document_uri is None
    assert from_stream.instance.source_name == "<memory>"
    for report in (from_path, from_bytes, from_stream):
        assert [outcome.check_id for outcome in report.outcomes] == ["root", "item"]
        assert "svrl:schematron-output" in report.to_svrl()


def test_validate_xdm_document_and_subtree_passthrough() -> None:
    schema = compile_schematron(SIMPLE_SCHEMA)
    document = XdmDocument.parse(b'<root ok="yes"><item code="x"/><item code="y"/></root>')
    first, second = (child for child in document.root_element.children if child.kind == "element")

    full = schema.validate(document)
    subtree = schema.validate(second)

    assert full.instance is document
    assert [(outcome.check_id, outcome.context) for outcome in full.outcomes] == [("item", second)]
    assert subtree.instance is second
    assert [outcome.context for outcome in subtree.outcomes] == [second]
    assert subtree.outcomes[0].check_id == "item"
    # The first subtree root itself matches the item rule and passes.
    assert schema.validate(first).is_valid is True
    assert isinstance(second, XdmNode)


def test_captured_xsd_document_validates_through_to_xdm(tmp_path: Path) -> None:
    document = _captured_xsd_document(tmp_path)
    xdm = document.to_xdm()
    schema = compile_schematron(SIMPLE_SCHEMA)

    report = schema.validate(document)

    assert report.instance is xdm
    assert [outcome.check_id for outcome in report.outcomes] == ["root", "item"]
    assert report.instance.root_element.annotation.actual_type is type(document.root)


def test_captured_relaxng_document_validates_through_to_xdm() -> None:
    document = RelaxNGSchema.compile(io.StringIO(RNG_SOURCE)).parse(
        io.StringIO('<root ok="no"><item code="y"/></root>'),
        typed=False,
        capture_xdm=True,
    )
    xdm = document.to_xdm()
    schema = compile_schematron(SIMPLE_SCHEMA)

    report = schema.validate(document)

    assert report.instance is xdm
    assert [outcome.check_id for outcome in report.outcomes] == ["root", "item"]
    assert report.instance.root_element.name == "root"


def test_uncaptured_document_raises_before_any_reparse(tmp_path: Path) -> None:
    schema_path = tmp_path / "instance.xsd"
    schema_path.write_text(XSD_SOURCE, encoding="utf-8")
    instance_path = tmp_path / "instance.xml"
    instance_path.write_text('<root ok="no"/>', encoding="utf-8")
    document = Schema.compile(schema_path).parse(instance_path)

    with pytest.raises(XdmInputError, match="capture_xdm=True"):
        compile_schematron(SIMPLE_SCHEMA).validate(document)


def test_replaced_document_root_raises(tmp_path: Path) -> None:
    document = _captured_xsd_document(tmp_path)
    document.root = None

    with pytest.raises(XdmInputError, match="changed since XDM capture"):
        compile_schematron(SIMPLE_SCHEMA).validate(document)


def test_mutated_document_raises(tmp_path: Path) -> None:
    document = _captured_xsd_document(tmp_path)
    document.root._attribs_["ok"] = "yes"

    with pytest.raises(XdmInputError, match="changed since XDM capture"):
        compile_schematron(SIMPLE_SCHEMA).validate(document)


def test_captured_document_is_never_reparsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _captured_xsd_document(tmp_path)
    xdm = document.to_xdm()
    schema = compile_schematron(SIMPLE_SCHEMA)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a captured document must not be reparsed")

    monkeypatch.setattr(XdmDocument, "parse", refuse)

    report = schema.validate(document)

    assert report.instance is xdm
    assert [outcome.check_id for outcome in report.outcomes] == ["root", "item"]


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        (None, ["a1"]),
        ("#DEFAULT", ["a1"]),
        ("#ALL", ["a1", "a2"]),
        ("one", ["a1"]),
        ("two", ["a2"]),
    ],
)
def test_phase_selection_matches_runtime_semantics(phase: str | None, expected: list[str]) -> None:
    schema = compile_schematron(PHASE_SCHEMA)

    report = schema.validate(b"<root/>", phase=phase)

    assert [outcome.check_id for outcome in report.outcomes] == expected
    assert report.phase == phase


def test_unknown_phase_is_a_typed_selection_error() -> None:
    schema = compile_schematron(PHASE_SCHEMA)

    with pytest.raises(SchematronEvaluationError, match="unknown Schematron phase 'missing'") as e:
        schema.validate(b"<root/>", phase="missing")

    assert e.value.stage == "phase"
    assert e.value.code is None
    assert e.value.cause is None


def test_any_phase_is_accepted_by_the_public_facade() -> None:
    schema = compile_schematron(
        f"""<schema xmlns="{NS}" defaultPhase="fallback">
  <phase id="fallback" when="false()"><active pattern="p1"/></phase>
  <phase id="dynamic" when="/*/@mode = 'on'" from="/root/a"><active pattern="p2"/></phase>
  <pattern id="p1"><rule context="/root"><assert id="a1" test="false()"/></rule></pattern>
  <pattern id="p2"><rule context="b"><report id="a2" test="true()"/></rule></pattern>
</schema>""".encode()
    )

    selected = schema.validate(b'<root mode="on"><a><b/></a></root>', phase="#ANY")
    empty = schema.validate(b'<root mode="off"><a><b/></a></root>', phase="#ANY")

    assert [outcome.check_id for outcome in selected.outcomes] == ["a2"]
    assert selected.phase == "#ANY"
    assert selected.resolved_phase == "dynamic"
    assert selected.active_patterns[0].roots is not None
    assert node_location_path(selected.active_patterns[0].roots[0]) == "/root[1]/a[1]"
    assert [pattern.pattern_id for pattern in empty.active_patterns] == ["p1", "p2"]
    assert [outcome.check_id for outcome in empty.outcomes] == ["a1", "a2"]
    assert empty.phase == "#ANY"
    assert empty.resolved_phase is None


def test_raw_instance_uses_an_explicit_resource_policy(tmp_path: Path) -> None:
    source = str(tmp_path / "virtual-instance.xml")
    policy = _Policy({source: _instance_bytes()})
    schema = compile_schematron(SIMPLE_SCHEMA)

    report = schema.validate(source, resource_policy=policy)

    assert [outcome.check_id for outcome in report.outcomes] == ["root", "item"]
    assert policy.reads == [(source, None, "instance")]
    assert policy.parses == [source]
    assert report.instance.source_name == source


def test_remote_instance_uses_an_explicit_resource_policy() -> None:
    url = "https://example.test/instance.xml"
    policy = _Policy({url: _instance_bytes()})
    schema = compile_schematron(SIMPLE_SCHEMA)

    report = schema.validate(url, resource_policy=policy)

    assert report.instance.document_uri == url
    assert [outcome.check_id for outcome in report.outcomes] == ["root", "item"]
    assert policy.reads == [(url, None, "instance")]


def test_resource_policy_parser_admission_applies_to_raw_instances(tmp_path: Path) -> None:
    source = str(tmp_path / "virtual.xml")
    policy = _Policy({source: b"<root>"})
    schema = compile_schematron(SIMPLE_SCHEMA)

    with pytest.raises(PyXSDError, match="not well-formed XML"):
        schema.validate(source, resource_policy=policy)

    assert policy.reads == [(source, None, "instance")]
    assert policy.parses == [source]


def test_remote_instance_is_denied_without_a_policy() -> None:
    schema = compile_schematron(SIMPLE_SCHEMA)

    with pytest.raises(ResourcePolicyError, match="remote loading needs a remote-capable"):
        schema.validate("https://example.test/instance.xml")


def test_raw_instance_honors_xml_limits() -> None:
    schema = compile_schematron(SIMPLE_SCHEMA)

    with pytest.raises(ResourcePolicyError, match="max_depth=1"):
        schema.validate(b"<root><item/></root>", xml_limits=XmlLimits(max_depth=1))


def test_remote_subordinate_documents_are_denied_by_default() -> None:
    schema = compile_schematron(REMOTE_DOCUMENTS_SCHEMA)

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(b"<root><item/></root>")

    assert caught.value.stage == "documents"
    cause = caught.value.cause
    assert getattr(cause, "code", None) == "FODC0002"


def test_validation_policy_authorizes_remote_subordinate_documents() -> None:
    policy = _Policy({REMOTE_SUBORDINATE: b"<root><item/></root>"})
    schema = compile_schematron(REMOTE_DOCUMENTS_SCHEMA)

    report = schema.validate(b"<root><item/></root>", resource_policy=policy)

    assert policy.reads == [(REMOTE_SUBORDINATE, None, "instance")]
    assert [pattern.document_uri for pattern in report.active_patterns] == [
        None,
        REMOTE_SUBORDINATE,
    ]
    assert [outcome.document_uri for outcome in report.outcomes] == [None, REMOTE_SUBORDINATE]


def test_validation_policy_authorizes_doc_in_a_check() -> None:
    policy = _Policy({REMOTE_SUBORDINATE: b'<extra ok="yes"/>'})
    schema = compile_schematron(REMOTE_DOC_CHECK_SCHEMA)

    with pytest.raises(SchematronEvaluationError):
        schema.validate(b"<root/>")

    report = schema.validate(b"<root/>", resource_policy=policy)

    assert report.is_valid is True
    assert policy.reads == [(REMOTE_SUBORDINATE, None, "instance")]


def test_compile_policy_is_not_reused_for_validation() -> None:
    compile_policy = _Policy({REMOTE_RULES: INCLUDED_PATTERN})
    # The bytes-compiled schema is an anonymous stream: its include names
    # that stream's canonical identity as the policy base.
    rules_reads = [(REMOTE_RULES, "<memory>", "schema")]
    schema = compile_schematron(INCLUDING_SCHEMA, resource_policy=compile_policy)
    assert compile_policy.reads == rules_reads

    # The same policy can still serve the subordinate document if asked, so a
    # denial here proves the compile authority did not leak into validation.
    compile_policy.files[REMOTE_SUBORDINATE] = b"<root><item/></root>"
    with pytest.raises(SchematronEvaluationError):
        schema.validate(b"<root><item/></root>")
    assert compile_policy.reads == rules_reads

    validation_policy = _Policy({REMOTE_SUBORDINATE: b"<root><item/></root>"})
    report = schema.validate(b"<root><item/></root>", resource_policy=validation_policy)

    assert report.outcomes
    assert compile_policy.reads == rules_reads
    assert validation_policy.reads == [(REMOTE_SUBORDINATE, None, "instance")]


def test_parser_options_are_rejected_for_parsed_inputs() -> None:
    schema = compile_schematron(SIMPLE_SCHEMA)
    document = XdmDocument.parse(b"<root/>")

    with pytest.raises(ValueError, match="raw instance parsing"):
        schema.validate(document, xml_limits=XmlLimits(max_depth=1))
    with pytest.raises(ValueError, match="raw instance parsing"):
        schema.validate(document.root_element, xml_limits=XmlLimits(max_depth=1))


@pytest.mark.parametrize("instance", [object(), 42, None])
def test_validation_rejects_unknown_input_types(instance: object) -> None:
    schema = compile_schematron(SIMPLE_SCHEMA)

    with pytest.raises(TypeError, match="path, bytes, stream"):
        schema.validate(instance)  # type: ignore[arg-type]


def test_named_stream_instance_keeps_its_source_name(tmp_path: Path) -> None:
    path = tmp_path / "named.xml"
    path.write_text('<root ok="no"><item code="y"/></root>', encoding="utf-8")
    schema = compile_schematron(SIMPLE_SCHEMA)

    with path.open("r", encoding="utf-8") as stream:
        report = schema.validate(stream)

    assert report.instance.source_name == str(path)
    assert report.instance.document_uri == path.resolve().as_uri()
    assert [outcome.check_id for outcome in report.outcomes] == ["root", "item"]


def test_missing_instance_file_is_a_fatal_error(tmp_path: Path) -> None:
    schema = compile_schematron(SIMPLE_SCHEMA)

    with pytest.raises(PyXSDError, match="could not be opened"):
        schema.validate(tmp_path / "missing.xml")


def test_compile_rejects_unknown_source_types() -> None:
    with pytest.raises(TypeError, match="path, bytes, or stream"):
        compile_schematron(42)  # type: ignore[arg-type]


def test_public_facade_exports_supported_names() -> None:
    import pyxsd
    import pyxsd.schematron as schematron

    expected = {
        "ActivePattern",
        "DiagnosticMessage",
        "FiredRule",
        "MessagePart",
        "OutcomeKind",
        "PropertyMessage",
        "SchematronCompileError",
        "SchematronCompileLimits",
        "SchematronError",
        "SchematronEvaluationError",
        "SchematronLimitError",
        "SchematronMessage",
        "SchematronOutcome",
        "SchematronReport",
        "SchematronSchema",
        "SchematronSerializationError",
        "SchematronValidationLimits",
        "compile",
        "schematron_error_to_svrl",
    }

    assert set(schematron.__all__) == expected
    assert all(getattr(schematron, name) is not None for name in expected)
    assert not hasattr(pyxsd, "SchematronSchema")
    assert not any(name.startswith("Schematron") for name in pyxsd.__all__)


def test_schema_constructor_requires_a_compiled_schema() -> None:
    with pytest.raises(TypeError, match="CompiledSchema"):
        SchematronSchema("not compiled")  # type: ignore[arg-type]


# -- 2025 schema parameters ---------------------------------------------------

PARAMETER_SCHEMA = (
    f"""<schema xmlns="{NS}" queryBinding="xslt2" defaultPhase="all">
  <phase id="all"><active pattern="p"/></phase>
  <param name="wanted" value="'default'"/>
  <pattern id="p">
    <rule context="/root">
      <assert id="a" test="@value = $wanted">wrong value</assert>
      <report id="r" test="true()"><value-of select="$wanted"/></report>
    </rule>
  </pattern>
</schema>"""
).encode()


def test_validate_accepts_schema_parameter_overrides() -> None:
    schema = compile_schematron(PARAMETER_SCHEMA)

    default = schema.validate(b'<root value="default"/>')
    overridden = schema.validate(b'<root value="chosen"/>', parameters={"wanted": "chosen"})
    phased = schema.validate(
        b'<root value="chosen"/>', phase="#ALL", parameters={"wanted": "chosen"}
    )

    assert default.is_valid is True
    assert overridden.is_valid is True
    assert phased.is_valid is True
    assert [outcome.message.text for outcome in default.successful_reports] == ["default"]
    assert [outcome.message.text for outcome in overridden.successful_reports] == ["chosen"]


def test_validate_rejects_undeclared_schema_parameter_overrides() -> None:
    schema = compile_schematron(PARAMETER_SCHEMA)

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(b"<root/>", parameters={"unknown": "value"})

    assert caught.value.stage == "parameters"
    assert "unknown" in str(caught.value)


def test_validate_rejects_non_mapping_schema_parameters() -> None:
    schema = compile_schematron(PARAMETER_SCHEMA)

    with pytest.raises(TypeError, match="mapping"):
        schema.validate(b"<root/>", parameters=["wanted"])  # type: ignore[arg-type]


def test_public_error_svrl_serializer_and_2025_report_metadata() -> None:
    import pyxsd.schematron as schematron

    assert "schematron_error_to_svrl" in schematron.__all__
    error = SchematronEvaluationError(
        "operational error",
        pattern_id="p",
        rule_id="r",
        check_id="a",
        code="XPTY0004",
        stage="check",
    )
    serialized = schematron.schematron_error_to_svrl(error)
    root = ET.fromstring(serialized)
    [element] = root.findall("{http://purl.oclc.org/dsdl/svrl}error")
    assert element.get("document") == ""
    assert element.get("location") == ""
    assert element.get("code") == "XPTY0004"

    schema = compile_schematron(
        f"""<schema xmlns="{NS}" schematronEdition="2025">
  <phase id="chosen"><active pattern="p"/></phase>
  <pattern id="p"><rule context="/root"><assert test="true()">ok</assert></rule></pattern>
</schema>""".encode()
    )
    report = schema.validate(b"<root/>", phase="chosen")
    assert report.resolved_phase == "chosen"
    assert report.documents
    assert report.to_svrl().count('schematronEdition="2025"') == 1
    assert 'phase="chosen"' in report.to_svrl()


STYLESHEET_PARAMETER_SCHEMA = (
    f"""<schema xmlns="{NS}" xmlns:xsl="{XSLT}" xmlns:xs="{XSD}"
        xmlns:hx="urn:hx" queryBinding="xslt3">
  <xsl:param name="requiredOne" required="yes"/>
  <xsl:param name="defaulted" select="'fallback'"/>
  <xsl:param name="typed" as="xs:integer"/>
  <xsl:param name="typedDefault" as="xs:integer" select="41"/>
  <xsl:param name="shadow"/>
  <xsl:function name="hx:shadow"><xsl:sequence select="$shadow"/></xsl:function>
  <ns prefix="hx" uri="urn:hx"/>
  <param name="shadow" value="'schema'"/>
  <pattern id="p">
    <rule context="/root">
      <assert id="required" test="$requiredOne = 'hello'"/>
      <assert id="defaulted" test="$defaulted = 'fallback'"/>
      <assert id="typed" test="$typed = 5"/>
      <assert id="typed-default" test="$typedDefault = 41"/>
      <assert id="schema-shadow" test="$shadow = 'schema'"/>
      <assert id="stylesheet-shadow" test="hx:shadow() = 'xslt'"/>
    </rule>
  </pattern>
</schema>"""
).encode()


def test_stylesheet_parameters_bind_supplied_defaulted_typed_and_colliding_names() -> None:
    schema = compile_schematron(STYLESHEET_PARAMETER_SCHEMA)

    report = schema.validate(
        b"<root/>",
        stylesheet_parameters={"requiredOne": "hello", "typed": 5, "shadow": "xslt"},
    )

    assert report.is_valid is True
    assert [outcome.check_id for outcome in report.outcomes] == []


def test_a_missing_required_stylesheet_parameter_is_a_typed_parameter_error() -> None:
    schema = compile_schematron(STYLESHEET_PARAMETER_SCHEMA)

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(
            XdmDocument.parse(b"<root/>", document_uri="urn:instance"),
            stylesheet_parameters={"typed": 5, "shadow": "xslt"},
        )

    assert caught.value.stage == "parameters"
    assert caught.value.code == "XTDE0050"
    assert caught.value.document_uri == "urn:instance"
    assert caught.value.cause is not None
    assert "requiredOne" in str(caught.value)


def test_a_typed_stylesheet_parameter_is_implicitly_mandatory_under_xslt3() -> None:
    schema = compile_schematron(STYLESHEET_PARAMETER_SCHEMA)

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(
            b"<root/>",
            stylesheet_parameters={"requiredOne": "hello", "shadow": "xslt"},
        )

    assert caught.value.stage == "parameters"
    assert caught.value.code == "XTDE0050"


def test_an_invalid_stylesheet_parameter_value_keeps_its_conversion_code() -> None:
    schema = compile_schematron(STYLESHEET_PARAMETER_SCHEMA)

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(
            b"<root/>",
            stylesheet_parameters={
                "requiredOne": "hello",
                "typed": "not-a-number",
                "shadow": "xslt",
            },
        )

    assert caught.value.stage == "parameters"
    assert caught.value.code == "XTTE0590"
    assert "typed" in str(caught.value)


def test_unknown_stylesheet_parameters_are_typed_parameter_errors() -> None:
    schema = compile_schematron(STYLESHEET_PARAMETER_SCHEMA)

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(
            b"<root/>",
            stylesheet_parameters={
                "requiredOne": "hello",
                "typed": 5,
                "shadow": "xslt",
                "missing": 1,
            },
        )

    assert caught.value.stage == "parameters"
    assert "missing" in str(caught.value)


def test_stylesheet_parameters_must_be_a_mapping() -> None:
    schema = compile_schematron(STYLESHEET_PARAMETER_SCHEMA)

    with pytest.raises(TypeError, match="stylesheet_parameters"):
        schema.validate(b"<root/>", stylesheet_parameters=["typed"])  # type: ignore[arg-type]
