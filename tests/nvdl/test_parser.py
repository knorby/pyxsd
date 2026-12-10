"""Tests for strict NVDL full-syntax parsing (Task 1)."""

from __future__ import annotations

import dataclasses
import io
import pickle
from xml.etree import ElementTree as ET

import pytest

from pyxsd.locations import IssueLocation, PathStep, SourceTextSpan
from pyxsd.namespaces import NamespaceContext
from pyxsd.nvdl import NvdlDiagnostic, NvdlLimitError, NvdlLimits, NvdlScriptError
from pyxsd.nvdl.constants import EXTENSION_NS, PREDEFINED_SCHEMA_NS, STRUCTURE_NS
from pyxsd.nvdl.constants import INSTANCE_NS as CONST_INSTANCE_NS
from pyxsd.nvdl.model import FullMessage, FullOption, SchemaReference
from pyxsd.nvdl.parser import parse_script
from pyxsd.resource_policy import ResourceData, ResourcePolicyError

NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
INSTANCE_NS = "http://purl.oclc.org/dsdl/nvdl/ns/instance/1.0"


def doc(body: str, attrs: str = "") -> str:
    """Wrap *body* in a rules root with optional extra attributes."""
    return f'<rules xmlns="{NS}" {attrs}>{body}</rules>'


def byts(text: str) -> io.BytesIO:
    return io.BytesIO(text.encode("utf-8"))


def parse(text: str, **kwargs):
    return parse_script(byts(text), **kwargs)


# -- exports, limits, diagnostics, and value objects ---------------------------


def test_task_one_values_keep_their_namespace_constants():
    # The supported ``pyxsd.nvdl`` export set is pinned by
    # ``tests/nvdl/test_documentation.py``; parser internals such as
    # ``parse_script`` and the full-syntax values are imported from their
    # owning modules here and are not public exports.
    assert STRUCTURE_NS == NS
    assert CONST_INSTANCE_NS == INSTANCE_NS
    assert PREDEFINED_SCHEMA_NS == "http://purl.oclc.org/dsdl/nvdl/ns/predefinedSchema/1.0"
    assert EXTENSION_NS == "https://pyxsd.invalid/nvdl/extension/1.0"
    assert NvdlLimits().max_modes == 1_000
    assert NvdlDiagnostic(code="x", message="y").code == "x"


def test_limits_defaults_are_positive_and_documented_values():
    limits = NvdlLimits()
    assert limits.max_script_elements == 10_000
    assert limits.max_modes == 1_000
    assert limits.max_sections == 100_000
    assert limits.max_interpretations == 10_000
    assert limits.max_candidates == 10_000
    assert limits.max_candidate_elements == 1_000_000
    assert limits.max_schema_resources == 1_000
    assert limits.max_schema_depth == 16
    custom = NvdlLimits(max_modes=3, max_schema_depth=2)
    assert (custom.max_modes, custom.max_schema_depth) == (3, 2)
    with pytest.raises(dataclasses.FrozenInstanceError):
        custom.max_modes = 4  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_script_elements": 0},
        {"max_modes": -1},
        {"max_sections": True},
        {"max_interpretations": 1.5},
        {"max_candidates": "many"},
        {"max_schema_depth": 0},
    ],
)
def test_limits_reject_non_positive_or_non_integer(kwargs):
    with pytest.raises(ValueError, match="positive integer"):
        NvdlLimits(**kwargs)


def test_script_error_renders_every_location_shape():
    span = SourceTextSpan(0, 5, 3, 7, 3, 12)
    path = (PathStep(f"{{{NS}}}rules", 1),)
    with_source = IssueLocation("root.nvdl", path, span=span)
    err = NvdlScriptError("boom", code="nvdl-test", location=with_source)
    assert str(err) == "root.nvdl:3:7: boom"
    assert err.code == "nvdl-test"
    assert err.location == with_source
    assert err.diagnostics == (NvdlDiagnostic("nvdl-test", "boom", with_source),)

    no_source = IssueLocation(None, path, span=span)
    assert str(NvdlScriptError("boom", location=no_source)) == "3:7: boom"

    path_only = IssueLocation("root.nvdl", path)
    assert str(NvdlScriptError("boom", location=path_only)) == "root.nvdl: boom"

    path_no_source = IssueLocation(None, path)
    assert str(NvdlScriptError("boom", location=path_no_source)) == "boom"

    bare = NvdlScriptError("boom")
    assert str(bare) == "boom"
    assert bare.location is None
    assert bare.code == "nvdl-invalid-script"

    empty_diags = NvdlScriptError("boom", diagnostics=())
    assert empty_diags.diagnostics[0].message == "boom"

    custom = NvdlDiagnostic("custom-code", "custom message", severity="warning")
    wrapped = NvdlScriptError("outer", diagnostics=(custom,))
    assert wrapped.diagnostics == (custom,)
    assert wrapped.diagnostics[0].severity == "warning"
    assert wrapped.code == "custom-code"


def test_limit_error_attributes_and_pickle_round_trip():
    location = IssueLocation("root.nvdl", (PathStep(f"{{{NS}}}rules", 1),))
    err = NvdlLimitError("parse", "max_script_elements", 2, 3, location=location)
    assert err.stage == "parse"
    assert err.budget == "max_script_elements"
    assert err.configured == 2
    assert err.observed == 3
    assert err.location == location
    assert err.code == "nvdl-limit-exceeded"
    assert "max_script_elements" in str(err)
    clone = pickle.loads(pickle.dumps(err))
    assert (clone.stage, clone.budget, clone.configured, clone.observed) == (
        "parse",
        "max_script_elements",
        2,
        3,
    )


def test_schema_reference_requires_exactly_one_payload():
    with pytest.raises(ValueError, match="exactly one"):
        SchemaReference()
    with pytest.raises(ValueError, match="exactly one"):
        SchemaReference(uri="a.rng", text="element a { empty }")
    referenced = SchemaReference(uri="a.rng")
    assert referenced.kind == "reference"
    assert referenced.inline_name is None
    textual = SchemaReference(text="element a { empty }")
    assert textual.kind == "inline-text"


def test_model_option_and_message_defaults():
    option = FullOption(name="urn:option:x")
    assert option.arg is None
    assert option.must_support is None
    assert dict(option.annotations.attributes) == {}
    message = FullMessage(text="hello")
    assert message.language is None
    assert message.space is None
    assert message.base_uri is None
    assert dict(message.foreign_attributes) == {}
    with pytest.raises(TypeError):
        message.foreign_attributes["x"] = "y"  # type: ignore[index]


# -- the brief's example --------------------------------------------------------


def test_parser_retains_inline_schema_options_messages_and_context(nvdl_xml):
    script = parse_script(
        nvdl_xml(
            """
            <rules xmlns="http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
                   schemaType="application/xml" xml:base="https://example.test/root/">
              <namespace ns="urn:outer" match="elements attributes">
                <validate schema="child.rng" message="outer failed">
                  <option name="urn:option:phase" arg="check" mustSupport="true"/>
                  <context path="/head | body" useMode="nested"/>
                </validate>
              </namespace>
            </rules>
            """
        )
    )
    assert script.schema_type == "application/xml"
    assert script.start_mode is None
    assert script.base_uri == "https://example.test/root/"
    assert script.modes == ()
    assert script.triggers == ()
    rule = script.rules[0]
    assert rule.kind == "namespace"
    assert rule.namespace_uri == "urn:outer"
    assert rule.match == ("elements", "attributes")
    assert rule.wild_card is None
    action = rule.actions[0]
    assert action.kind == "validate"
    assert action.schema is not None
    assert action.schema.base_uri == "https://example.test/root/"
    assert action.schema.uri == "child.rng"
    assert action.schema.kind == "reference"
    assert action.schema.schema_type is None
    assert action.options[0].name == "urn:option:phase"
    assert action.options[0].arg == "check"
    assert action.options[0].must_support is True
    assert action.messages[0].text == "outer failed"
    assert action.messages[0].location is not None
    assert action.messages[0].location.attribute == "message"
    assert [(a.rooted, a.names) for a in action.contexts[0].path.alternatives] == [
        (True, ("head",)),
        (False, ("body",)),
    ]
    assert action.contexts[0].use_mode == "nested"
    assert action.contexts[0].nested_mode is None
    assert rule.location is not None
    assert rule.location.path[-1].name == f"{{{NS}}}namespace"


# -- valid full syntax ------------------------------------------------------------


def test_inline_text_schema_requires_no_parser_media_type():
    script = parse(
        doc(
            '<namespace ns="urn:a"><validate schemaType="application/x-rnc">'
            "<schema>element a { empty }</schema></validate></namespace>"
        )
    )
    schema = script.rules[0].actions[0].schema
    assert schema.kind == "inline-text"
    assert schema.text == "element a { empty }"
    assert schema.schema_type == "application/x-rnc"
    assert schema.element is None
    assert schema.uri is None
    assert schema.inline_name is None


def test_inline_element_schema_keeps_qname_context_and_base():
    text = (
        f'<rules xmlns="{NS}" xmlns:rng="http://relaxng.org/ns/structure/1.0" '
        'xmlns:t="urn:types" xml:base="https://example.test/root/">'
        '<namespace ns="urn:a"><validate>'
        '<schema xml:base="schemas/"><rng:grammar>'
        '<rng:element name="a" type="t:Thing"><rng:empty/></rng:element>'
        "</rng:grammar></schema></validate></namespace></rules>"
    )
    schema = parse(text).rules[0].actions[0].schema
    assert schema.kind == "inline-element"
    assert schema.inline_name == "{http://relaxng.org/ns/structure/1.0}grammar"
    assert schema.element is not None
    assert schema.element.tag == "{http://relaxng.org/ns/structure/1.0}grammar"
    assert schema.base_uri == "https://example.test/root/schemas/"
    assert schema.namespace_context is not None
    assert schema.namespace_context.resolve_name("t:Thing") == "{urn:types}Thing"
    assert schema.text is None


def test_element_and_attribute_messages_keep_language_and_foreign_attributes():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc">'
        '<namespace ns="urn:a"><allow message="attr msg">'
        '<message xml:lang="en" xml:space="preserve" xml:base="https://example.test/m/" '
        'doc:note="n">elem msg</message></allow></namespace></rules>'
    )
    messages = parse(text).rules[0].actions[0].messages
    assert [(m.text, m.language) for m in messages] == [
        ("attr msg", None),
        ("elem msg", "en"),
    ]
    assert messages[1].space == "preserve"
    assert messages[1].base_uri == "https://example.test/m/"
    assert dict(messages[1].foreign_attributes) == {"{urn:doc}note": "n"}


def test_modes_triggers_start_mode_and_included_modes():
    text = doc(
        '<trigger ns="urn:trig" nameList="table  switch"/>'
        '<mode name="root">'
        '<mode name="inner"><anyNamespace><attach/></anyNamespace></mode>'
        '<mode><namespace ns=""><reject/></namespace></mode>'
        '<namespace ns="urn:a" wildCard=""><allow/></namespace>'
        "</mode>",
        attrs='startMode="root"',
    )
    script = parse(text)
    assert script.start_mode == "root"
    assert script.rules == ()
    assert script.triggers[0].ns == "urn:trig"
    assert script.triggers[0].name_list == ("table", "switch")
    mode = script.modes[0]
    assert mode.name == "root"
    assert [m.name for m in mode.included_modes] == ["inner", None]
    assert mode.included_modes[1].rules[0].namespace_uri == ""
    assert mode.rules[0].wild_card == ""


def test_every_action_kind_and_nested_mode_usage():
    text = doc(
        '<namespace ns="urn:a">'
        '<validate schema="a.rng">'
        "<mode><anyNamespace><attach/></anyNamespace></mode>"
        '<context path="head/title"><mode><anyNamespace><unwrap/></anyNamespace></mode></context>'
        "</validate>"
        "<allow/><reject/><attach/>"
        "</namespace>"
        '<namespace ns="urn:b"><attachPlaceholder/></namespace>'
        '<namespace ns="urn:c"><validate schema="b.rng"/><unwrap/></namespace>'
        '<anyNamespace match="attributes"><cancelNestedActions/></anyNamespace>'
    )
    script = parse(text)
    first = script.rules[0].actions
    assert [a.kind for a in first] == ["validate", "allow", "reject", "attach"]
    validate = first[0]
    assert validate.use_mode is None
    assert validate.nested_mode is not None
    assert validate.nested_mode.rules[0].actions[0].kind == "attach"
    assert first[1].kind == "allow"
    context = validate.contexts[0]
    assert context.path.alternatives[0].names == ("head", "title")
    assert context.nested_mode is not None
    assert context.nested_mode.rules[0].actions[0].kind == "unwrap"
    assert script.rules[1].actions[0].kind == "attachPlaceholder"
    assert [a.kind for a in script.rules[2].actions] == ["validate", "unwrap"]
    cancel = script.rules[3]
    assert cancel.kind == "anyNamespace"
    assert cancel.match == ("attributes",)
    assert [a.kind for a in cancel.actions] == ["cancelNestedActions"]


def test_nested_mode_on_action_without_use_mode():
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        "<mode><anyNamespace><attach/></anyNamespace></mode>"
        "</validate></namespace>"
    )
    action = parse(text).rules[0].actions[0]
    assert action.use_mode is None
    assert action.nested_mode is not None
    assert action.nested_mode.rules[0].actions[0].kind == "attach"


def test_foreign_annotations_survive_on_every_structural_element():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc" doc:version="1">'
        '<doc:note origin="rules"/>'
        '<trigger ns="urn:t" nameList="x" doc:at="trigger"/>'
        '<mode name="root" doc:at="mode">'
        '<doc:note origin="mode"/>'
        '<namespace ns="urn:a" doc:at="namespace">'
        '<doc:note origin="namespace"/>'
        '<validate schema="a.rng" doc:at="validate">'
        '<doc:note origin="validate"/>'
        '<option name="urn:o" doc:at="option"><doc:note origin="option"/></option>'
        '<context path="head" doc:at="context"><doc:note origin="context"/></context>'
        "</validate>"
        '<allow doc:at="allow"/>'
        "<attach/>"
        "</namespace>"
        '<anyNamespace doc:at="any"><cancelNestedActions doc:at="cancel">'
        '<doc:note origin="cancel"/></cancelNestedActions></anyNamespace>'
        "</mode></rules>"
    ).replace("<mode name=", "<mode name=")
    # Top-level modes need a startMode; add it.
    text = text.replace("<rules ", '<rules startMode="root" ', 1)
    script = parse(text)
    assert dict(script.annotations.attributes) == {"{urn:doc}version": "1"}
    assert [e.tag for e in script.annotations.elements] == ["{urn:doc}note"]
    trigger = script.triggers[0]
    assert dict(trigger.annotations.attributes) == {"{urn:doc}at": "trigger"}
    mode = script.modes[0]
    assert dict(mode.annotations.attributes) == {"{urn:doc}at": "mode"}
    assert [e.tag for e in mode.annotations.elements] == ["{urn:doc}note"]
    rule = mode.rules[0]
    assert dict(rule.annotations.attributes) == {"{urn:doc}at": "namespace"}
    assert [e.attrib["origin"] for e in rule.annotations.elements] == ["namespace"]
    validate = rule.actions[0]
    assert dict(validate.annotations.attributes) == {"{urn:doc}at": "validate"}
    assert [e.attrib["origin"] for e in validate.annotations.elements] == ["validate"]
    assert dict(validate.options[0].annotations.attributes) == {"{urn:doc}at": "option"}
    assert [e.attrib["origin"] for e in validate.options[0].annotations.elements] == ["option"]
    assert dict(validate.contexts[0].annotations.attributes) == {"{urn:doc}at": "context"}
    assert [e.attrib["origin"] for e in validate.contexts[0].annotations.elements] == ["context"]
    assert dict(rule.actions[1].annotations.attributes) == {"{urn:doc}at": "allow"}
    cancel_rule = mode.rules[1]
    cancel = cancel_rule.actions[0]
    assert dict(cancel.annotations.attributes) == {"{urn:doc}at": "cancel"}
    assert [e.attrib["origin"] for e in cancel.annotations.elements] == ["cancel"]


def test_empty_rules_and_empty_namespace_are_valid():
    script = parse(doc(""))
    assert script.rules == ()
    assert script.modes == ()
    script = parse(doc('<namespace ns=""><allow/></namespace>'))
    assert script.rules[0].namespace_uri == ""


def test_nested_xml_base_overrides_for_schema_reference():
    text = doc(
        '<namespace ns="urn:a" xml:base="b/"><validate schema="c.rng"/></namespace>',
        attrs='xml:base="https://example.test/a/"',
    )
    action = parse(text).rules[0].actions[0]
    assert action.schema.base_uri == "https://example.test/a/b/"


def test_non_ascii_message_text_is_preserved():
    text = doc('<namespace ns="urn:a"><allow message="café — ouvert"/></namespace>')
    assert parse(text).rules[0].actions[0].messages[0].text == "café — ouvert"


def test_boolean_option_lexical_forms():
    for lexical, expected in (("true", True), ("1", True), ("false", False), ("0", False)):
        text = doc(
            '<namespace ns="urn:a"><validate schema="a.rng">'
            f'<option name="urn:o" mustSupport="{lexical}"/></validate></namespace>'
        )
        assert parse(text).rules[0].actions[0].options[0].must_support is expected


def test_match_token_orders():
    for match in ("elements", "attributes", "elements attributes", "attributes elements"):
        script = parse(doc(f'<namespace ns="urn:a" match="{match}"><allow/></namespace>'))
        assert script.rules[0].match == tuple(match.split())


def test_media_type_surrounding_whitespace_is_stripped():
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng" '
        'schemaType=" application/xml "/></namespace>'
    )
    assert parse(text).rules[0].actions[0].schema.schema_type == "application/xml"


def test_element_input_is_copied_and_comments_skipped():
    root = ET.fromstring(
        doc(
            '<namespace ns="urn:a"><validate><schema>'
            '<g xmlns="urn:schema" a="1"/></schema></validate></namespace>'
        )
    )
    root.append(ET.Comment("ignored"))
    script = parse_script(root)
    schema = script.rules[0].actions[0].schema
    assert schema is not None
    assert schema.inline_name == "{urn:schema}g"
    root[0][0][0][0].set("a", "mutated")
    assert schema.element is not None
    assert schema.element.attrib["a"] == "1"
    assert script.location is not None
    assert script.location.source is None


def test_xdm_document_input_preserves_namespaces():
    from pyxsd.xdm.nodes import XdmDocument

    text = (
        f'<rules xmlns="{NS}" xmlns:t="urn:types">'
        '<namespace ns="urn:a"><validate><schema>'
        '<g xmlns="urn:schema" type="t:Thing"/>'
        "</schema></validate></namespace></rules>"
    )
    document = XdmDocument.parse(byts(text))
    script = parse_script(document)
    schema = script.rules[0].actions[0].schema
    assert schema is not None
    assert schema.inline_name == "{urn:schema}g"
    assert schema.namespace_context is not None
    assert schema.namespace_context.resolve_name("t:Thing") == "{urn:types}Thing"
    assert script.location is not None
    assert script.location.source == document.source_name


def test_text_stream_and_local_file_inputs():
    text = doc('<namespace ns="urn:a"><allow/></namespace>')
    script = parse_script(io.StringIO(text))
    assert script.rules[0].namespace_uri == "urn:a"
    assert script.location is not None
    assert script.location.source == "<memory>"


def test_local_file_path_input(tmp_path):
    path = tmp_path / "root.nvdl"
    path.write_text(doc('<namespace ns="urn:a"><allow/></namespace>'), encoding="utf-8")
    script = parse_script(path)
    assert script.rules[0].actions[0].kind == "allow"
    assert script.location is not None
    assert script.location.source == str(path)


def test_script_is_immutable_and_annotations_are_read_only():
    script = parse(doc('<namespace ns="urn:a"><allow/></namespace>'))
    with pytest.raises(dataclasses.FrozenInstanceError):
        script.start_mode = "x"
    with pytest.raises(TypeError):
        script.annotations.attributes["x"] = "y"


# -- policy-owned parsing ---------------------------------------------------------


def test_policy_named_source_reads_then_parses(policy_factory):
    body = doc('<namespace ns="urn:a"><allow/></namespace>').encode()
    policy = policy_factory({"root.nvdl": body})
    script = parse_script("root.nvdl", resource_policy=policy)
    assert script.rules[0].namespace_uri == "urn:a"
    assert policy.reads == [("root.nvdl", None, "schema")]
    assert len(policy.parses) == 1
    data, context = policy.parses[0]
    assert data == ResourceData("root.nvdl", body)
    assert isinstance(context, NamespaceContext)
    assert script.location is not None
    assert script.location.source == "root.nvdl"


def test_policy_path_object_source_is_passed_as_string(policy_factory):
    from pathlib import Path

    body = doc("").encode()
    policy = policy_factory({"root.nvdl": body})
    parse_script(Path("root.nvdl"), resource_policy=policy)
    assert policy.reads == [("root.nvdl", None, "schema")]


def test_policy_canonical_source_id_names_locations(policy_factory):
    body = doc('<namespace ns="urn:a"><allow/></namespace>').encode()
    policy = policy_factory({"root.nvdl": body}, source_id="canonical/root.nvdl")
    script = parse_script("root.nvdl", resource_policy=policy)
    assert script.location is not None
    assert script.location.source == "canonical/root.nvdl"


def test_policy_stream_input_needs_no_read(policy_factory):
    policy = policy_factory()
    text = doc('<namespace ns="urn:a"><allow/></namespace>')
    script = parse_script(io.BytesIO(text.encode()), resource_policy=policy)
    assert script.rules[0].namespace_uri == "urn:a"
    assert policy.reads == []
    ((data, _context),) = policy.parses
    assert data.source_id == "<memory>"
    assert data.content == text.encode()


def test_policy_element_input_needs_no_read_or_parse(policy_factory):
    policy = policy_factory()
    root = ET.fromstring(doc('<namespace ns="urn:a"><allow/></namespace>'))
    script = parse_script(root, resource_policy=policy)
    assert script.rules[0].namespace_uri == "urn:a"
    assert policy.reads == []
    assert policy.parses == []


def test_policy_read_denial_propagates_without_parse(policy_factory):
    policy = policy_factory(deny_read=True)
    with pytest.raises(ResourcePolicyError, match="denied"):
        parse_script("root.nvdl", resource_policy=policy)
    assert policy.reads == [("root.nvdl", None, "schema")]
    assert policy.parses == []


def test_policy_parse_denial_propagates(policy_factory):
    body = doc("").encode()
    policy = policy_factory({"root.nvdl": body}, deny_parse=True)
    with pytest.raises(ResourcePolicyError, match="denied"):
        parse_script("root.nvdl", resource_policy=policy)
    assert len(policy.reads) == 1
    assert len(policy.parses) == 1


def test_policy_parse_malformed_xml_is_script_error(policy_factory):
    policy = policy_factory({"root.nvdl": b"<rules"})
    with pytest.raises(NvdlScriptError) as caught:
        parse_script("root.nvdl", resource_policy=policy)
    assert caught.value.code == "nvdl-malformed-xml"


@pytest.mark.parametrize(
    "text",
    [
        f'<!DOCTYPE rules [<!ENTITY x "y">]><rules xmlns="{NS}"><namespace ns="urn:a">'
        "<allow message='&x;'/></namespace></rules>",
        f'<!DOCTYPE rules [<!ENTITY x SYSTEM "file:///etc/hostname">]>'
        f'<rules xmlns="{NS}"><namespace ns="urn:a"><allow message="&x;"/></namespace></rules>',
        f'<!DOCTYPE rules SYSTEM "https://example.test/x.dtd"><rules xmlns="{NS}"/>',
    ],
)
def test_no_policy_rejects_dtd_and_external_entities(text):
    with pytest.raises(ResourcePolicyError):
        parse(text)


def test_no_policy_rejects_remote_path_without_transport(monkeypatch):
    def trap(*args, **kwargs):
        raise AssertionError("network transport attempted")

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", trap)
    with pytest.raises(ResourcePolicyError, match="remote"):
        parse_script("https://example.test/root.nvdl")


def test_no_policy_malformed_xml_is_script_error():
    with pytest.raises(NvdlScriptError) as caught:
        parse_script(io.BytesIO(b"<rules"))
    assert caught.value.code == "nvdl-malformed-xml"


def test_no_policy_missing_file_is_script_error(tmp_path):
    with pytest.raises(NvdlScriptError) as caught:
        parse_script(tmp_path / "missing.nvdl")
    assert caught.value.code == "nvdl-source-unavailable"
    assert isinstance(caught.value.__cause__, OSError)


@pytest.mark.parametrize("source", [42, b"<rules/>", 3.5])
def test_unsupported_source_types_raise_type_error(source):
    with pytest.raises(TypeError, match="XmlSource"):
        parse_script(source)


def test_script_element_limit_raises_limit_error_with_location():
    text = doc('<namespace ns="urn:a"><allow/></namespace>')
    with pytest.raises(NvdlLimitError) as caught:
        parse(text, limits=NvdlLimits(max_script_elements=2))
    err = caught.value
    assert err.stage == "parse"
    assert err.budget == "max_script_elements"
    assert err.configured == 2
    assert err.observed == 3
    assert err.location is not None
    assert err.location.path[-1].name == f"{{{NS}}}allow"


# -- grammar errors ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text,code",
    [
        ("<other/>", "nvdl-invalid-root"),
        ('<rules xmlns="urn:wrong"/>', "nvdl-invalid-root"),
        (f'<rules xmlns="{EXTENSION_NS}"/>', "nvdl-extension-disabled"),
    ],
)
def test_junk_roots_are_rejected(text, code):
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == code
    assert caught.value.location is not None
    assert len(caught.value.location.path) == 1


def test_comment_root_is_rejected():
    from typing import cast

    with pytest.raises(NvdlScriptError) as caught:
        parse_script(cast(ET.Element, ET.Comment("nope")))
    assert caught.value.code == "nvdl-invalid-root"


def test_missing_namespace_ns_reports_attribute_location():
    text = doc("<namespace><allow/></namespace>")
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    err = caught.value
    assert err.code == "nvdl-missing-attribute"
    assert err.location is not None
    assert err.location.attribute == "ns"
    assert [step.name for step in err.location.path] == [
        f"{{{NS}}}rules",
        f"{{{NS}}}namespace",
    ]


@pytest.mark.parametrize("match", ["elements elements", "bogus", "", "elements bogus"])
def test_malformed_match_tokens_are_rejected(match):
    text = doc(f'<namespace ns="urn:a" match="{match}"><allow/></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-match"
    assert caught.value.location is not None
    assert caught.value.location.attribute == "match"


@pytest.mark.parametrize("path", ["/", "head//body", "head |", "", "9bad", "head/", "|head"])
def test_malformed_context_paths_are_rejected(path):
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        f'<context path="{path}"/></validate></namespace>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-context-path"


@pytest.mark.parametrize("media", ["application", "app lication/xml", "/xml", "application/", ""])
def test_malformed_media_types_are_rejected(media):
    text = doc(f'<namespace ns="urn:a"><validate schema="a.rng" schemaType="{media}"/></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-media-type"
    assert caught.value.location is not None
    assert caught.value.location.attribute == "schemaType"


def test_multiple_result_actions_are_rejected():
    text = doc('<namespace ns="urn:a"><attach/><unwrap/></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-multiple-result-actions"


def test_invalid_boolean_option_is_rejected():
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        '<option name="urn:o" mustSupport="yes"/></validate></namespace>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-boolean"
    assert caught.value.location is not None
    assert caught.value.location.attribute == "mustSupport"


@pytest.mark.parametrize(
    "body,code",
    [
        ('<namespace ns="urn:a"></namespace>', "nvdl-missing-action"),
        (
            '<namespace ns="urn:a"><cancelNestedActions/><allow/></namespace>',
            "nvdl-cancel-nested-actions-alone",
        ),
        (
            "<anyNamespace><cancelNestedActions/><cancelNestedActions/></anyNamespace>",
            "nvdl-cancel-nested-actions-alone",
        ),
    ],
)
def test_action_cardinality_is_enforced(body, code):
    with pytest.raises(NvdlScriptError) as caught:
        parse(doc(body))
    assert caught.value.code == code


@pytest.mark.parametrize(
    "text",
    [
        # Extension element in a foreign/annotation position under rules.
        f'<rules xmlns="{NS}" xmlns:ext="{EXTENSION_NS}"><namespace ns="urn:a">'
        "<allow/></namespace><ext:feature/></rules>",
        # Extension attribute on a structural element.
        f'<rules xmlns="{NS}" xmlns:ext="{EXTENSION_NS}">'
        '<namespace ns="urn:a" ext:flag="1"><allow/></namespace></rules>',
        # Extension element inside a validate action.
        f'<rules xmlns="{NS}" xmlns:ext="{EXTENSION_NS}"><namespace ns="urn:a">'
        '<validate schema="a.rng"><ext:feature/></validate></namespace></rules>',
        # Extension element inside an option (foreign-only content).
        f'<rules xmlns="{NS}" xmlns:ext="{EXTENSION_NS}"><namespace ns="urn:a">'
        '<validate schema="a.rng"><option name="urn:o"><ext:feature/></option>'
        "</validate></namespace></rules>",
    ],
)
def test_extension_namespace_is_disabled(text):
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-extension-disabled"
    assert caught.value.location is not None


def test_generic_foreign_annotation_is_not_extension():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc"><doc:note/>'
        '<namespace ns="urn:a"><allow/></namespace></rules>'
    )
    script = parse(text)
    assert [e.tag for e in script.annotations.elements] == ["{urn:doc}note"]


@pytest.mark.parametrize(
    "text,code",
    [
        # Unknown NVDL element inside a rule.
        (doc('<namespace ns="urn:a"><bogus/></namespace>'), "nvdl-unknown-element"),
        # Unknown NVDL element inside a trigger (foreign-only content).
        (doc('<trigger ns="urn:t" nameList="x"><bogus/></trigger>'), "nvdl-unknown-element"),
        # Unknown no-namespace attribute.
        (doc('<namespace ns="urn:a" bogus="1"><allow/></namespace>'), "nvdl-unknown-attribute"),
        # Attribute in the NVDL structure namespace is not a grammar attribute.
        (
            f'<rules xmlns="{NS}" xmlns:nvdl="{NS}"><namespace ns="urn:a" nvdl:foo="1">'
            "<allow/></namespace></rules>",
            "nvdl-unknown-attribute",
        ),
        # anyNamespace cannot carry wildCard or ns.
        (doc('<anyNamespace wildCard="*"><allow/></anyNamespace>'), "nvdl-unknown-attribute"),
        (doc('<anyNamespace ns="urn:a"><allow/></anyNamespace>'), "nvdl-unknown-attribute"),
    ],
)
def test_unknown_elements_and_attributes_are_rejected(text, code):
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == code
    assert caught.value.location is not None


@pytest.mark.parametrize(
    "text",
    [
        doc('<namespace ns="urn:a"><allow/></namespace>', attrs='startMode="9bad"'),
        doc(
            '<mode name="a b"><anyNamespace><allow/></anyNamespace></mode>',
            attrs='startMode="root"',
        ),
        doc('<namespace ns="urn:a"><validate schema="a.rng" useMode="a:b"/></namespace>'),
    ],
)
def test_invalid_ncname_values_are_rejected(text):
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-ncname"
    assert caught.value.location is not None
    assert caught.value.location.attribute is not None


def test_wildcard_longer_than_one_character_is_rejected():
    text = doc('<namespace ns="urn:a" wildCard="**"><allow/></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-wildcard"


@pytest.mark.parametrize("name_list", ["", "9x", "ok 9x"])
def test_trigger_name_list_requires_ncnames(name_list):
    text = doc(f'<trigger ns="urn:t" nameList="{name_list}"/>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-name-list"


@pytest.mark.parametrize(
    "text",
    [
        doc('hello<namespace ns="urn:a"><allow/></namespace>'),
        doc('<namespace ns="urn:a"><allow/>junk</namespace>'),
    ],
)
def test_non_whitespace_text_in_structure_is_rejected(text):
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-text"
    assert caught.value.location is not None


def test_validate_needs_exactly_one_schema():
    missing = doc('<namespace ns="urn:a"><validate/></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(missing)
    assert caught.value.code == "nvdl-missing-schema"

    both = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        "<schema>text</schema></validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(both)
    assert caught.value.code == "nvdl-multiple-schemas"


def test_two_schema_elements_are_rejected():
    text = doc(
        '<namespace ns="urn:a"><validate>'
        "<schema>one</schema><schema>two</schema>"
        "</validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-multiple-schemas"


def test_empty_schema_reference_is_rejected():
    text = doc('<namespace ns="urn:a"><validate schema="  "/></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-schema-reference"


@pytest.mark.parametrize(
    "inner",
    [
        '<schema><a xmlns="urn:s"/><b xmlns="urn:s"/></schema>',
        '<schema>junk<a xmlns="urn:s"/></schema>',
        '<schema><a xmlns="urn:s"/>junk</schema>',
        f'<schema><bogus xmlns="{NS}"/></schema>',
    ],
)
def test_schema_element_content_shape_is_enforced(inner):
    text = doc(f'<namespace ns="urn:a"><validate>{inner}</validate></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code in {"nvdl-invalid-schema-content", "nvdl-invalid-text"}
    assert caught.value.location is not None


@pytest.mark.parametrize(
    "message",
    [
        '<message><b xmlns="urn:x"/></message>',
        '<message xml:space="bogus">text</message>',
        '<message xml:id="x">text</message>',
        '<message plain="x">text</message>',
    ],
)
def test_message_element_attributes_are_enforced(message):
    text = doc(f'<namespace ns="urn:a"><allow>{message}</allow></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.location is not None


def test_option_requires_name_and_foreign_only_content():
    missing = doc(
        '<namespace ns="urn:a"><validate schema="a.rng"><option arg="x"/></validate></namespace>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(missing)
    assert caught.value.code == "nvdl-missing-attribute"
    assert caught.value.location is not None
    assert caught.value.location.attribute == "name"

    nvdl_child = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        '<option name="urn:o"><bogus/></option></validate></namespace>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(nvdl_child)
    assert caught.value.code == "nvdl-unknown-element"


def test_context_requires_path():
    text = doc('<namespace ns="urn:a"><validate schema="a.rng"><context/></validate></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-missing-attribute"
    assert caught.value.location is not None
    assert caught.value.location.attribute == "path"


def test_use_mode_attribute_and_nested_mode_conflict():
    action = doc(
        '<namespace ns="urn:a"><validate schema="a.rng" useMode="m">'
        "<mode><anyNamespace><allow/></anyNamespace></mode></validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(action)
    assert caught.value.code == "nvdl-conflicting-mode-usage"

    context = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        '<context path="head" useMode="m">'
        "<mode><anyNamespace><allow/></anyNamespace></mode></context>"
        "</validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(context)
    assert caught.value.code == "nvdl-conflicting-mode-usage"


def test_two_nested_modes_in_one_context_are_rejected():
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        '<context path="head">'
        "<mode><anyNamespace><allow/></anyNamespace></mode>"
        "<mode><anyNamespace><allow/></anyNamespace></mode>"
        "</context></validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-multiple-nested-modes"


def test_top_level_mode_requires_name_and_nested_mode_forbids_it():
    missing = doc(
        "<mode><anyNamespace><allow/></anyNamespace></mode>",
        attrs='startMode="root"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(missing)
    assert caught.value.code == "nvdl-missing-attribute"
    assert caught.value.location is not None
    assert caught.value.location.attribute == "name"

    nested_named = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        '<mode name="nope"><anyNamespace><allow/></anyNamespace></mode>'
        "</validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(nested_named)
    assert caught.value.code == "nvdl-unknown-attribute"


@pytest.mark.parametrize(
    "text",
    [
        # Modes and direct rules cannot mix at the top level.
        doc(
            '<mode name="root"><anyNamespace><allow/></anyNamespace></mode>'
            '<namespace ns="urn:a"><allow/></namespace>',
            attrs='startMode="root"',
        ),
        doc(
            '<namespace ns="urn:a"><allow/></namespace>'
            '<mode name="root"><anyNamespace><allow/></anyNamespace></mode>',
            attrs='startMode="root"',
        ),
        # Modes without startMode.
        doc('<mode name="root"><anyNamespace><allow/></anyNamespace></mode>'),
        # startMode without any mode.
        doc('<namespace ns="urn:a"><allow/></namespace>', attrs='startMode="root"'),
        # Trigger after a rule.
        doc('<namespace ns="urn:a"><allow/></namespace><trigger ns="urn:t" nameList="x"/>'),
        # Included mode after a rule inside a mode.
        doc(
            '<mode name="root"><anyNamespace><allow/></anyNamespace>'
            "<mode><anyNamespace><allow/></anyNamespace></mode></mode>",
            attrs='startMode="root"',
        ),
    ],
)
def test_rules_and_mode_structure_is_enforced(text):
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.location is not None


@pytest.mark.parametrize(
    "inner",
    [
        # Option after the schema element.
        '<validate><schema>t</schema><option name="urn:o"/></validate>',
        # Message after a context.
        '<validate schema="a.rng"><context path="head"/><message>late</message></validate>',
        # Schema element after a context.
        '<validate><context path="head"/><schema>t</schema></validate>',
        # Nested mode after a context.
        '<validate schema="a.rng"><context path="head"/>'
        "<mode><anyNamespace><allow/></anyNamespace></mode></validate>",
        # Message after a nested mode on allow.
        "<allow><mode><anyNamespace><allow/></anyNamespace></mode><message>late</message></allow>",
    ],
)
def test_action_child_order_is_enforced(inner):
    text = doc(f'<namespace ns="urn:a">{inner}</namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.location is not None


def test_cancel_nested_actions_rejects_local_attributes():
    text = doc('<anyNamespace><cancelNestedActions message="x"/></anyNamespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-unknown-attribute"


def test_trigger_missing_attributes_are_rejected():
    text = doc('<trigger nameList="x"/>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-missing-attribute"
    assert caught.value.location is not None
    assert caught.value.location.attribute == "ns"


def test_unknown_element_under_rules_is_rejected():
    with pytest.raises(NvdlScriptError) as caught:
        parse(doc("<bogus/>"))
    assert caught.value.code == "nvdl-unknown-element"
    assert caught.value.location is not None
    assert caught.value.location.path[-1].name == f"{{{NS}}}bogus"


@pytest.mark.parametrize(
    "inner,code",
    [
        (f'<ext:feature xmlns:ext="{EXTENSION_NS}"/>', "nvdl-extension-disabled"),
        ("<bogus/>", "nvdl-unknown-element"),
    ],
)
def test_mode_children_are_checked(inner, code):
    text = doc(
        f'<mode name="root">{inner}<anyNamespace><allow/></anyNamespace></mode>',
        attrs='startMode="root"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == code


def test_extension_element_inside_rule_is_disabled():
    text = (
        f'<rules xmlns="{NS}" xmlns:ext="{EXTENSION_NS}"><namespace ns="urn:a">'
        "<allow/><ext:feature/></namespace></rules>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-extension-disabled"


def test_validate_message_element_and_unknown_child():
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        "<message>element message</message></validate></namespace>"
    )
    messages = parse(text).rules[0].actions[0].messages
    assert [(m.text, m.location.attribute if m.location else None) for m in messages] == [
        ("element message", None)
    ]
    unknown = doc('<namespace ns="urn:a"><validate schema="a.rng"><bogus/></validate></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(unknown)
    assert caught.value.code == "nvdl-unknown-element"


def test_second_nested_mode_in_validate_is_rejected():
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        "<mode><anyNamespace><allow/></anyNamespace></mode>"
        "<mode><anyNamespace><allow/></anyNamespace></mode>"
        "</validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-multiple-nested-modes"


def test_simple_action_foreign_annotation_and_context():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc"><namespace ns="urn:a">'
        '<allow><doc:note/><context path="head"/></allow>'
        "</namespace></rules>"
    )
    action = parse(text).rules[0].actions[0]
    assert [e.tag for e in action.annotations.elements] == ["{urn:doc}note"]
    assert action.contexts[0].path.alternatives[0].names == ("head",)


@pytest.mark.parametrize(
    "inner,code",
    [
        (f'<ext:feature xmlns:ext="{EXTENSION_NS}"/>', "nvdl-extension-disabled"),
        ("<bogus/>", "nvdl-unknown-element"),
        (
            '<context path="head"/><mode><anyNamespace><allow/></anyNamespace></mode>',
            "nvdl-invalid-structure",
        ),
        (
            "<mode><anyNamespace><allow/></anyNamespace></mode>"
            "<mode><anyNamespace><allow/></anyNamespace></mode>",
            "nvdl-multiple-nested-modes",
        ),
    ],
)
def test_simple_action_children_are_checked(inner, code):
    text = doc(f'<namespace ns="urn:a"><allow>{inner}</allow></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == code


def test_simple_action_use_mode_and_nested_mode_conflict():
    text = doc(
        '<namespace ns="urn:a"><allow useMode="m">'
        "<mode><anyNamespace><allow/></anyNamespace></mode></allow></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-conflicting-mode-usage"


def test_message_extension_attribute_is_disabled():
    text = (
        f'<rules xmlns="{NS}" xmlns:ext="{EXTENSION_NS}"><namespace ns="urn:a">'
        '<allow><message ext:note="x">text</message></allow></namespace></rules>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-extension-disabled"
    assert caught.value.location is not None
    assert caught.value.location.attribute == f"{{{EXTENSION_NS}}}note"


@pytest.mark.parametrize(
    "inner,code",
    [
        (f'<ext:feature xmlns:ext="{EXTENSION_NS}"/>', "nvdl-extension-disabled"),
        ("<bogus/>", "nvdl-unknown-element"),
    ],
)
def test_context_children_are_checked(inner, code):
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        f'<context path="head">{inner}</context></validate></namespace>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == code


# -- fix round 1: extension namespace inside foreign annotation subtrees -------


def test_nested_extension_element_inside_generic_annotation_is_rejected():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc" xmlns:ext="{EXTENSION_NS}">'
        "<doc:note><ext:feature/></doc:note>"
        '<namespace ns="urn:a"><allow/></namespace></rules>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    err = caught.value
    assert err.code == "nvdl-extension-disabled"
    assert err.location is not None
    assert [step.name for step in err.location.path] == [
        f"{{{NS}}}rules",
        "{urn:doc}note",
        f"{{{EXTENSION_NS}}}feature",
    ]


def test_extension_attribute_on_generic_annotation_is_rejected():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc" xmlns:ext="{EXTENSION_NS}">'
        '<doc:note ext:flag="1"/>'
        '<namespace ns="urn:a"><allow/></namespace></rules>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    err = caught.value
    assert err.code == "nvdl-extension-disabled"
    assert err.location is not None
    assert err.location.attribute == f"{{{EXTENSION_NS}}}flag"
    assert err.location.path[-1].name == "{urn:doc}note"


def test_extension_attribute_nested_under_generic_annotation_is_rejected():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc" xmlns:ext="{EXTENSION_NS}">'
        '<namespace ns="urn:a"><validate schema="a.rng">'
        '<doc:note><doc:inner ext:flag="2"/></doc:note>'
        "</validate></namespace></rules>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    err = caught.value
    assert err.code == "nvdl-extension-disabled"
    assert err.location is not None
    assert err.location.attribute == f"{{{EXTENSION_NS}}}flag"
    assert [step.name for step in err.location.path[-2:]] == [
        "{urn:doc}note",
        "{urn:doc}inner",
    ]


def test_nested_extension_inside_option_annotation_is_rejected():
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        f'<option name="urn:o"><doc:note xmlns:doc="urn:doc">'
        f'<ext:feature xmlns:ext="{EXTENSION_NS}"/></doc:note></option>'
        "</validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-extension-disabled"
    assert caught.value.location is not None
    assert caught.value.location.path[-1].name == f"{{{EXTENSION_NS}}}feature"


def test_extension_namespace_remains_allowed_inside_inline_schema_payload():
    text = (
        f'<rules xmlns="{NS}" xmlns:ext="{EXTENSION_NS}">'
        '<namespace ns="urn:a"><validate><schema>'
        '<ext:grammar ext:flag="1"><ext:child/></ext:grammar>'
        "</schema></validate></namespace></rules>"
    )
    schema = parse(text).rules[0].actions[0].schema
    assert schema is not None
    assert schema.kind == "inline-element"
    assert schema.inline_name == f"{{{EXTENSION_NS}}}grammar"
    assert schema.element is not None
    assert schema.element.attrib[f"{{{EXTENSION_NS}}}flag"] == "1"
    assert [child.tag for child in schema.element] == [f"{{{EXTENSION_NS}}}child"]


def test_comment_inside_generic_annotation_from_element_input_is_kept():
    root = ET.fromstring(
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc"><doc:note/>'
        '<namespace ns="urn:a"><allow/></namespace></rules>'
    )
    note = root[0]
    note.append(ET.Comment("annotation comment"))
    script = parse_script(root)
    assert [e.tag for e in script.annotations.elements] == ["{urn:doc}note"]
    assert len(script.annotations.elements[0]) == 1


# -- fix round 1: foreign attributes on <schema> elements -----------------------


def test_schema_element_foreign_attributes_survive_on_text_reference():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc" xml:base="https://example.test/">'
        '<namespace ns="urn:a"><validate schemaType="application/x-rnc">'
        '<schema doc:a="1" doc:b="2">element a { empty }</schema>'
        "</validate></namespace></rules>"
    )
    schema = parse(text).rules[0].actions[0].schema
    assert schema is not None
    assert schema.kind == "inline-text"
    assert schema.text == "element a { empty }"
    assert dict(schema.annotations.attributes) == {"{urn:doc}a": "1", "{urn:doc}b": "2"}
    assert schema.annotations.elements == ()
    assert schema.base_uri == "https://example.test/"
    assert schema.location is not None
    assert schema.location.path[-1].name == f"{{{NS}}}schema"
    assert schema.namespace_context is not None
    assert schema.namespace_context.prefix_for("urn:doc") == "doc"
    with pytest.raises(TypeError):
        schema.annotations.attributes["{urn:doc}c"] = "3"


def test_schema_element_foreign_attributes_survive_on_element_reference():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc"><namespace ns="urn:a"><validate>'
        '<schema doc:origin="inline"><g xmlns="urn:schema"/></schema>'
        "</validate></namespace></rules>"
    )
    schema = parse(text).rules[0].actions[0].schema
    assert schema is not None
    assert schema.kind == "inline-element"
    assert schema.inline_name == "{urn:schema}g"
    assert dict(schema.annotations.attributes) == {"{urn:doc}origin": "inline"}


@pytest.mark.parametrize(
    "schema_attrs,code",
    [
        (f'xmlns:ext="{EXTENSION_NS}" ext:a="1"', "nvdl-extension-disabled"),
        ('plain="1"', "nvdl-unknown-attribute"),
        (f'xmlns:nvdl="{NS}" nvdl:a="1"', "nvdl-unknown-attribute"),
    ],
)
def test_schema_element_disallowed_attributes_are_rejected(schema_attrs, code):
    text = doc(
        '<namespace ns="urn:a"><validate>'
        f"<schema {schema_attrs}>element a {{ empty }}</schema>"
        "</validate></namespace>"
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == code
    assert caught.value.location is not None
    assert caught.value.location.path[-1].name == f"{{{NS}}}schema"


def test_referenced_schema_has_empty_annotations():
    text = doc('<namespace ns="urn:a"><validate schema="a.rng"/></namespace>')
    schema = parse(text).rules[0].actions[0].schema
    assert schema is not None
    assert dict(schema.annotations.attributes) == {}
    assert schema.annotations.elements == ()


def test_parser_retains_inline_element_descendant_namespace_frames():
    xsd = "http://www.w3.org/2001/XMLSchema"
    text = doc(
        '<namespace ns="urn:example" xmlns:p="urn:outer">'
        "<validate><schema>"
        f'<xs:schema xmlns:xs="{xsd}" targetNamespace="urn:inner">'
        '<xs:element xmlns:p="urn:inner" name="root" type="p:Number"/>'
        "</xs:schema>"
        "</schema></validate></namespace>"
    )
    schema = parse(text).rules[0].actions[0].schema
    assert schema is not None
    assert schema.kind == "inline-element"
    assert schema.inline_context is not None
    assert schema.namespace_context is not None
    assert schema.namespace_context.as_dict()["p"] == "urn:outer"
    assert schema.inline_context.bindings_for(schema.element)["p"] == "urn:outer"
    descendants = [el for el in schema.element.iter() if el.tag == f"{{{xsd}}}element"]
    assert len(descendants) == 1
    assert schema.inline_context.bindings_for(descendants[0])["p"] == "urn:inner"


@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        "phase",
        "/options/phase",
        "//example.test/phase",
        "urn:",
        "https://exa mple.test/x",
        "1urn:x",
        "https://[invalid",
        "https://example.test:bad/options/phase",
        "urn:option:%ZZ",
    ],
)
def test_parser_rejects_non_absolute_option_names(name):
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        f'<option name="{name}"/></validate></namespace>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        parse(text)
    assert caught.value.code == "nvdl-invalid-option-name"
    assert caught.value.location is not None
    assert caught.value.location.attribute == "name"


@pytest.mark.parametrize(
    "name",
    [
        "urn:option:phase",
        "https://example.test/options/phase",
        "https://example.test:8443/options/phase",
        "urn:option:pha%20se",
    ],
)
def test_parser_accepts_absolute_option_names(name):
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        f'<option name="{name}"/></validate></namespace>'
    )
    action = parse(text).rules[0].actions[0]
    assert action.options[0].name == name
