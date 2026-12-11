"""Tests for ordered full-to-simple NVDL simplification (Task 2)."""

from __future__ import annotations

import dataclasses
import io
from xml.etree import ElementTree as ET

import pytest

from pyxsd.nvdl import NvdlLimitError, NvdlLimits, NvdlScriptError
from pyxsd.nvdl.model import (
    ContextPath,
    ContextPathAlternative,
    FullMode,
    FullNvdlScript,
    FullRule,
    SchemaReference,
    SimpleAction,
    SimpleMode,
    SimpleNvdlScript,
    SimpleRule,
)
from pyxsd.nvdl.parser import parse_script
from pyxsd.nvdl.simplify import simplify_script

NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
PREDEFINED = "http://purl.oclc.org/dsdl/nvdl/ns/predefinedSchema/1.0"


def doc(body: str, attrs: str = "") -> str:
    return f'<rules xmlns="{NS}" {attrs}>{body}</rules>'


def parse(text: str):
    return parse_script(io.BytesIO(text.encode("utf-8")))


def simplified(text: str, **kwargs):
    return simplify_script(parse(text), **kwargs)


@pytest.fixture
def full_script():
    return parse(doc('<namespace ns="urn:a" match="elements attributes"><allow/></namespace>'))


# -- the brief's example --------------------------------------------------------


def test_simplifier_defaults_modes_splits_match_and_lowers_allow(full_script):
    simple = simplify_script(full_script)
    assert simple.start_mode == "#implicit"
    assert [rule.match for rule in simple.modes["#implicit"].rules[:2]] == [
        "elements",
        "attributes",
    ]
    validate = simple.modes["#implicit"].rules[0].actions[0]
    assert validate.schema is not None
    assert validate.schema.inline_name == (
        "{http://purl.oclc.org/dsdl/nvdl/ns/predefinedSchema/1.0}allow"
    )
    assert simple.modes["#implicit"].rules[-1].match == "attributes"


def test_simplifier_produces_simple_syntax_shapes(full_script):
    simple = simplify_script(full_script)
    assert isinstance(simple, SimpleNvdlScript)
    mode = simple.modes["#implicit"]
    assert isinstance(mode, SimpleMode)
    assert mode.name == "#implicit"
    rule = mode.rules[0]
    assert isinstance(rule, SimpleRule)
    assert rule.kind == "namespace"
    assert rule.namespace_uri == "urn:a"
    assert rule.wild_card == "*"
    action = rule.actions[0]
    assert isinstance(action, SimpleAction)
    assert action.kind == "validate"
    assert action.use_mode == "#implicit"
    assert action.schema is not None
    assert action.schema.kind == "inline-element"
    assert action.schema.element is not None
    assert action.schema.element.tag == f"{{{PREDEFINED}}}allow"
    assert action.schema.uri is None
    assert action.schema.text is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        simple.start_mode = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        simple.modes["x"] = mode  # type: ignore[index]
    assert not hasattr(simple, "__dict__")
    assert not hasattr(mode, "__dict__")


def test_empty_rules_still_get_implicit_mode_with_defaults():
    simple = simplified(doc(""))
    assert simple.start_mode == "#implicit"
    rules = simple.modes["#implicit"].rules
    assert [(r.kind, r.match, r.actions[0].kind) for r in rules] == [
        ("anyNamespace", "elements", "validate"),
        ("anyNamespace", "attributes", "attach"),
    ]
    assert rules[0].actions[0].schema.inline_name == f"{{{PREDEFINED}}}reject"
    assert rules[0].namespace_uri is None
    assert rules[0].wild_card is None


# -- pass 1: annotations ---------------------------------------------------------


def test_annotation_removal_clears_schema_but_preserves_payload_and_message():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc" doc:version="1">'
        '<doc:note origin="rules"/>'
        '<namespace ns="urn:a" doc:at="namespace">'
        '<doc:note origin="namespace"/>'
        '<validate schemaType="application/x-rnc" doc:at="validate">'
        '<doc:note origin="validate"/>'
        '<option name="urn:o" doc:at="option"><doc:note origin="option"/></option>'
        '<message xml:lang="en" xml:space="preserve" xml:base="https://example.test/m/" '
        'doc:note="n">careful</message>'
        '<schema doc:a="1" doc:b="2">element a { empty }</schema>'
        '<context path="head" doc:at="context"><doc:note origin="context"/></context>'
        "</validate>"
        '<allow doc:at="allow"/>'
        "</namespace></rules>"
    )
    simple = simplified(text)
    rules = simple.modes["#implicit"].rules
    validate = rules[0].actions[0]
    # Schema foreign attributes on <schema> are cleared; payload text is exact.
    assert validate.schema is not None
    assert dict(validate.schema.annotations.attributes) == {}
    assert validate.schema.annotations.elements == ()
    assert validate.schema.text == "element a { empty }"
    # Message text and xml:lang survive; every other qualified attribute is gone
    # (the simple message type carries nothing else).
    assert [(m.text, m.language) for m in validate.messages] == [("careful", "en")]
    assert [(o.name, o.arg, o.must_support) for o in validate.options] == [("urn:o", None, False)]
    assert validate.contexts[0].path.alternatives[0].names == ("head",)
    assert validate.contexts[0].use_mode == "#implicit"


def test_annotation_removal_preserves_inline_element_payload_exactly():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc">'
        '<namespace ns="urn:a"><validate>'
        '<schema doc:a="1"><g xmlns="urn:schema" doc:b="2" plain="x">'
        '<c xmlns="urn:schema">text</c>tail</g></schema>'
        "</validate></namespace></rules>"
    )
    simple = simplified(text)
    schema = simple.modes["#implicit"].rules[0].actions[0].schema
    assert schema is not None
    assert dict(schema.annotations.attributes) == {}
    assert schema.inline_name == "{urn:schema}g"
    element = schema.element
    assert element is not None
    assert dict(element.attrib) == {"{urn:doc}b": "2", "plain": "x"}
    assert [child.tag for child in element] == ["{urn:schema}c"]
    assert element[0].text == "text"
    assert element[0].tail == "tail"


def test_trigger_annotations_are_dropped_but_trigger_survives():
    text = (
        f'<rules xmlns="{NS}" xmlns:doc="urn:doc">'
        '<trigger ns="urn:t" nameList="table switch" doc:at="trigger"/>'
        '<namespace ns="urn:a"><allow/></namespace></rules>'
    )
    simple = simplified(text)
    assert len(simple.triggers) == 1
    assert simple.triggers[0].ns == "urn:t"
    assert simple.triggers[0].name_list == ("table", "switch")


# -- pass 2: whitespace -----------------------------------------------------------


def test_whitespace_is_stripped_from_names_and_types():
    script = parse(
        doc(
            '<mode name="root"><namespace ns="urn:a">'
            '<validate schema="a.rng" useMode="root">'
            '<context path="head" useMode="root"/></validate>'
            "</namespace></mode>",
            attrs='startMode="root" schemaType=" application/xml "',
        )
    )
    mode = dataclasses.replace(script.modes[0], name=" root ")
    rule = dataclasses.replace(
        mode.rules[0],
        actions=(
            dataclasses.replace(
                mode.rules[0].actions[0],
                use_mode=" root ",
                schema=dataclasses.replace(
                    mode.rules[0].actions[0].schema, schema_type=" application/xml "
                ),
                contexts=(
                    dataclasses.replace(mode.rules[0].actions[0].contexts[0], use_mode=" root "),
                ),
            ),
        ),
    )
    script = dataclasses.replace(
        script, start_mode=" root ", modes=(dataclasses.replace(mode, rules=(rule,)),)
    )
    simple = simplify_script(script)
    assert simple.start_mode == "root"
    assert list(simple.modes) == ["root"]
    action = simple.modes["root"].rules[0].actions[0]
    assert action.use_mode == "root"
    assert action.contexts[0].use_mode == "root"
    assert action.schema is not None
    assert action.schema.schema_type == "application/xml"


# -- pass 3: message attribute ------------------------------------------------------


def test_message_attribute_becomes_first_message_child():
    simple = simplified(
        doc(
            '<namespace ns="urn:a"><allow message="attr msg">'
            "<message>elem msg</message></allow></namespace>"
        )
    )
    action = simple.modes["#implicit"].rules[0].actions[0]
    # Lowered allow keeps message order: attribute message first, then element.
    assert [(m.text, m.language) for m in action.messages] == [
        ("attr msg", None),
        ("elem msg", None),
    ]


def test_non_ascii_message_text_survives_simplification():
    simple = simplified(doc('<namespace ns="urn:a"><allow message="café — ouvert"/></namespace>'))
    action = simple.modes["#implicit"].rules[0].actions[0]
    assert action.messages[0].text == "café — ouvert"


# -- pass 4: mustSupport -------------------------------------------------------------


@pytest.mark.parametrize(
    "lexical,expected",
    [(None, False), ("true", True), ("1", True), ("false", False), ("0", False)],
)
def test_must_support_defaults_to_false(lexical, expected):
    attr = "" if lexical is None else f' mustSupport="{lexical}"'
    simple = simplified(
        doc(
            '<namespace ns="urn:a"><validate schema="a.rng">'
            f'<option name="urn:o"{attr}/></validate></namespace>'
        )
    )
    option = simple.modes["#implicit"].rules[0].actions[0].options[0]
    assert option.must_support is expected


# -- pass 5: schemaType propagation ----------------------------------------------------


def test_top_level_schema_type_propagates_only_to_referenced_schemas():
    text = doc(
        '<namespace ns="urn:a">'
        '<validate schema="a.rng"/>'
        '<validate schema="b.rng" schemaType="application/x-rnc"/>'
        '<validate schemaType="application/x-rnc"><schema>element a { empty }</schema></validate>'
        '<validate><schema><g xmlns="urn:s"/></schema></validate>'
        "</namespace>",
        attrs='schemaType="application/xml"',
    )
    simple = simplified(text)
    actions = simple.modes["#implicit"].rules[0].actions
    assert [a.schema.schema_type for a in actions] == [
        "application/xml",
        "application/x-rnc",
        "application/x-rnc",
        None,
    ]


def test_no_top_level_schema_type_leaves_reference_types_empty():
    simple = simplified(doc('<namespace ns="urn:a"><validate schema="a.rng"/></namespace>'))
    assert simple.modes["#implicit"].rules[0].actions[0].schema.schema_type is None


# -- pass 6: implicit mode ----------------------------------------------------------------


def test_authored_modes_keep_start_mode_and_names():
    simple = simplified(
        doc(
            '<mode name="root"><anyNamespace><attach/></anyNamespace></mode>'
            '<mode name="inner"><anyNamespace><allow/></anyNamespace></mode>',
            attrs='startMode="inner"',
        )
    )
    assert simple.start_mode == "inner"
    assert list(simple.modes) == ["root", "inner"]


def test_modes_without_start_mode_are_rejected_programmatically():
    script = FullNvdlScript(
        modes=(
            FullMode(
                name="root",
                rules=(FullRule(kind="anyNamespace", actions=()),),
            ),
        )
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplify_script(script)
    assert caught.value.code == "nvdl-invalid-script"


def test_rules_and_modes_mixed_programmatically_are_rejected():
    script = FullNvdlScript(
        start_mode="root",
        rules=(FullRule(kind="anyNamespace", actions=()),),
        modes=(FullMode(name="root"),),
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplify_script(script)
    assert caught.value.code == "nvdl-invalid-script"


# -- pass 7: nested mode lifting ------------------------------------------------------------


def test_nested_action_mode_is_lifted_and_named_in_document_order():
    simple = simplified(
        doc(
            '<namespace ns="urn:a">'
            '<validate schema="a.rng">'
            "<mode><anyNamespace><attach/></anyNamespace></mode>"
            '<context path="head"><mode><anyNamespace><unwrap/></anyNamespace></mode></context>'
            "</validate></namespace>"
        )
    )
    assert list(simple.modes) == ["#implicit", "#mode-1", "#mode-2"]
    action = simple.modes["#implicit"].rules[0].actions[0]
    assert action.use_mode == "#mode-1"
    assert action.contexts[0].use_mode == "#mode-2"
    assert simple.modes["#mode-1"].rules[0].actions[0].kind == "attach"
    assert simple.modes["#mode-1"].rules[0].actions[0].use_mode == "#mode-1"
    assert simple.modes["#mode-2"].rules[0].actions[0].kind == "unwrap"


def test_doubly_nested_mode_is_lifted_outside_in():
    simple = simplified(
        doc(
            '<namespace ns="urn:a"><validate schema="a.rng">'
            '<mode><namespace ns="urn:b">'
            '<validate schema="b.rng">'
            "<mode><anyNamespace><attach/></anyNamespace></mode>"
            "</validate></namespace></mode>"
            "</validate></namespace>"
        )
    )
    assert list(simple.modes) == ["#implicit", "#mode-1", "#mode-2"]
    outer = simple.modes["#implicit"].rules[0].actions[0]
    assert outer.use_mode == "#mode-1"
    inner_action = simple.modes["#mode-1"].rules[0].actions[0]
    assert inner_action.use_mode == "#mode-2"
    assert simple.modes["#mode-2"].rules[0].actions[0].kind == "attach"


def test_generated_names_skip_authored_collisions():
    parsed = parse(
        doc(
            '<namespace ns="urn:a"><validate schema="a.rng">'
            "<mode><anyNamespace><attach/></anyNamespace></mode>"
            "</validate></namespace>"
        )
    )
    script = FullNvdlScript(
        start_mode="#mode-1",
        modes=(
            FullMode(
                name="#mode-1",
                rules=(parsed.rules[0],),
            ),
        ),
    )
    simple = simplify_script(script)
    assert simple.modes["#mode-1"].rules[0].actions[0].use_mode == "#mode-2"
    assert "#mode-2" in simple.modes
    assert simple.modes["#mode-2"].rules[0].actions[0].kind == "attach"


# -- pass 8: match splitting and wildcard default ----------------------------------------------


def test_absent_match_defaults_to_elements():
    simple = simplified(doc('<namespace ns="urn:a" wildCard="?"><allow/></namespace>'))
    rules = simple.modes["#implicit"].rules
    assert [r.match for r in rules[:1]] == ["elements"]
    assert rules[0].wild_card == "?"


def test_match_tokens_split_elements_first_regardless_of_authored_order():
    simple = simplified(
        doc('<namespace ns="urn:a" match="attributes elements"><allow/></namespace>')
    )
    rules = simple.modes["#implicit"].rules
    assert [r.match for r in rules[:2]] == ["elements", "attributes"]
    assert rules[0].actions[0].kind == "validate"
    assert rules[1].actions[0].kind == "validate"


def test_wildcard_default_is_star_and_authored_values_survive():
    simple = simplified(
        doc(
            '<namespace ns="urn:a"><allow/></namespace>'
            '<namespace ns="urn:b" wildCard=""><allow/></namespace>'
            '<namespace ns="urn:c" wildCard="?"><allow/></namespace>'
            "<anyNamespace><allow/></anyNamespace>"
        )
    )
    rules = [r for r in simple.modes["#implicit"].rules if r.kind == "namespace"]
    assert [r.wild_card for r in rules] == ["*", "", "?"]
    any_rule = next(r for r in simple.modes["#implicit"].rules if r.kind == "anyNamespace")
    assert any_rule.wild_card is None


# -- passes 9-11: inclusion, defaults --------------------------------------------------------------


def test_included_mode_rules_are_spliced_before_parent_rules():
    simple = simplified(
        doc(
            '<mode name="root">'
            '<mode><namespace ns="urn:inner"><attach/></namespace></mode>'
            '<namespace ns="urn:outer"><allow/></namespace>'
            "</mode>",
            attrs='startMode="root"',
        )
    )
    rules = simple.modes["root"].rules
    namespace_rules = [r for r in rules if r.kind == "namespace"]
    assert [r.namespace_uri for r in namespace_rules] == ["urn:inner", "urn:outer"]


def test_parent_rule_overrides_included_rule_with_same_key():
    simple = simplified(
        doc(
            '<mode name="root">'
            '<mode><namespace ns="urn:a"><reject/></namespace>'
            '<namespace ns="urn:b"><reject/></namespace></mode>'
            '<namespace ns="urn:a"><allow/></namespace>'
            "</mode>",
            attrs='startMode="root"',
        )
    )
    rules = [r for r in simple.modes["root"].rules if r.kind == "namespace"]
    by_ns = {r.namespace_uri: r.actions[0] for r in rules}
    assert by_ns["urn:a"].schema.inline_name == f"{{{PREDEFINED}}}allow"
    # urn:b rule from the included mode survives (lowered reject).
    assert by_ns["urn:b"].schema.inline_name == f"{{{PREDEFINED}}}reject"
    assert len(rules) == 2


def test_any_namespace_override_uses_match_only():
    simple = simplified(
        doc(
            '<mode name="root">'
            '<mode><anyNamespace match="elements"><attach/></anyNamespace>'
            '<anyNamespace match="attributes"><unwrap/></anyNamespace></mode>'
            '<anyNamespace match="elements"><allow/></anyNamespace>'
            "</mode>",
            attrs='startMode="root"',
        )
    )
    rules = [r for r in simple.modes["root"].rules if r.kind == "anyNamespace"]
    by_match = {r.match: r.actions[0].kind for r in rules}
    assert by_match == {"elements": "validate", "attributes": "unwrap"}


def test_cancel_rule_in_parent_cancels_included_actions():
    simple = simplified(
        doc(
            '<mode name="root">'
            '<mode><namespace ns="urn:c"><validate schema="c.rng"/></namespace></mode>'
            '<namespace ns="urn:c"><cancelNestedActions/></namespace>'
            "</mode>",
            attrs='startMode="root"',
        )
    )
    rules = simple.modes["root"].rules
    assert all(a.kind != "cancelNestedActions" for r in rules for a in r.actions)
    assert all(r.namespace_uri != "urn:c" for r in rules)
    # Cancelled namespace falls back to the default elements reject.
    defaults = [r for r in rules if r.kind == "anyNamespace" and r.match == "elements"]
    assert defaults[0].actions[0].schema.inline_name == f"{{{PREDEFINED}}}reject"


def test_cancel_rule_inside_included_mode_is_removed():
    simple = simplified(
        doc(
            '<mode name="root">'
            '<mode><namespace ns="urn:d"><cancelNestedActions/></namespace>'
            '<namespace ns="urn:e"><attach/></namespace></mode>'
            '<namespace ns="urn:d"><allow/></namespace>'
            "</mode>",
            attrs='startMode="root"',
        )
    )
    rules = [r for r in simple.modes["root"].rules if r.kind == "namespace"]
    by_ns = {r.namespace_uri: r.actions[0].kind for r in rules}
    assert by_ns == {"urn:e": "attach", "urn:d": "validate"}


def test_bottom_up_inclusion_overrides_at_each_level():
    simple = simplified(
        doc(
            '<mode name="root">'
            "<mode>"
            '<mode><namespace ns="urn:x"><reject/></namespace>'
            '<namespace ns="urn:y"><reject/></namespace></mode>'
            '<namespace ns="urn:x"><attach/></namespace>'
            "</mode>"
            '<namespace ns="urn:y"><allow/></namespace>'
            "</mode>",
            attrs='startMode="root"',
        )
    )
    rules = [r for r in simple.modes["root"].rules if r.kind == "namespace"]
    by_ns = {r.namespace_uri: r.actions[0] for r in rules}
    # urn:x: grandchild reject overridden by mid attach; urn:y: grandchild
    # reject overridden by top allow.
    assert by_ns["urn:x"].kind == "attach"
    assert by_ns["urn:y"].schema.inline_name == f"{{{PREDEFINED}}}allow"
    assert set(by_ns) == {"urn:x", "urn:y"}


def test_default_rules_added_only_for_missing_any_namespace_matches():
    simple = simplified(
        doc(
            '<mode name="root"><anyNamespace match="elements"><allow/></anyNamespace></mode>',
            attrs='startMode="root"',
        )
    )
    rules = simple.modes["root"].rules
    assert [(r.kind, r.match) for r in rules] == [
        ("anyNamespace", "elements"),
        ("anyNamespace", "attributes"),
    ]
    assert rules[1].actions[0].kind == "attach"

    simple = simplified(
        doc(
            '<mode name="root"><anyNamespace match="attributes"><reject/></anyNamespace></mode>',
            attrs='startMode="root"',
        )
    )
    rules = simple.modes["root"].rules
    assert [(r.kind, r.match) for r in rules] == [
        ("anyNamespace", "attributes"),
        ("anyNamespace", "elements"),
    ]
    assert rules[1].actions[0].schema.inline_name == f"{{{PREDEFINED}}}reject"


def test_no_defaults_when_both_any_namespace_matches_present():
    simple = simplified(
        doc(
            "<anyNamespace><allow/></anyNamespace>"
            '<anyNamespace match="attributes"><attach/></anyNamespace>'
        )
    )
    rules = simple.modes["#implicit"].rules
    assert [(r.kind, r.match) for r in rules] == [
        ("anyNamespace", "elements"),
        ("anyNamespace", "attributes"),
    ]


# -- pass 12: allow/reject lowering ---------------------------------------------------------------------


def test_reject_lowers_to_predefined_reject_validate():
    simple = simplified(doc('<namespace ns="urn:a"><reject message="no"/></namespace>'))
    action = simple.modes["#implicit"].rules[0].actions[0]
    assert action.kind == "validate"
    assert action.schema.inline_name == f"{{{PREDEFINED}}}reject"
    assert action.schema.element.tag == f"{{{PREDEFINED}}}reject"
    assert [(m.text, m.language) for m in action.messages] == [("no", None)]
    assert action.use_mode == "#implicit"


def test_allow_with_context_lowers_and_keeps_context():
    simple = simplified(
        doc('<namespace ns="urn:a"><allow><context path="head"/></allow></namespace>')
    )
    action = simple.modes["#implicit"].rules[0].actions[0]
    assert action.kind == "validate"
    assert action.contexts[0].path.alternatives[0].names == ("head",)
    assert action.contexts[0].use_mode == "#implicit"


def test_attach_unwrap_and_placeholder_kinds_survive():
    simple = simplified(
        doc(
            '<namespace ns="urn:a"><attach/></namespace>'
            '<namespace ns="urn:b"><unwrap/></namespace>'
            '<namespace ns="urn:c"><attachPlaceholder/></namespace>'
        )
    )
    kinds = [r.actions[0].kind for r in simple.modes["#implicit"].rules if r.kind == "namespace"]
    assert kinds == ["attach", "unwrap", "attachPlaceholder"]
    for rule in simple.modes["#implicit"].rules:
        if rule.kind == "namespace":
            assert rule.actions[0].schema is None


def test_validate_missing_schema_programmatically_is_rejected():
    script = parse(doc('<namespace ns="urn:a"><validate schema="a.rng"/></namespace>'))
    broken = dataclasses.replace(
        script,
        rules=(
            dataclasses.replace(
                script.rules[0],
                actions=(dataclasses.replace(script.rules[0].actions[0], schema=None),),
            ),
        ),
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplify_script(broken)
    assert caught.value.code == "nvdl-invalid-script"


def test_unknown_action_kind_programmatically_is_rejected():
    script = parse(doc('<namespace ns="urn:a"><attach/></namespace>'))
    broken = dataclasses.replace(
        script,
        rules=(
            dataclasses.replace(
                script.rules[0],
                actions=(dataclasses.replace(script.rules[0].actions[0], kind="bogus"),),
            ),
        ),
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplify_script(broken)
    assert caught.value.code == "nvdl-invalid-script"


def test_unknown_rule_kind_programmatically_is_rejected():
    script = parse(doc('<namespace ns="urn:a"><attach/></namespace>'))
    broken = dataclasses.replace(
        script, rules=(dataclasses.replace(script.rules[0], kind="bogus"),)
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplify_script(broken)
    assert caught.value.code == "nvdl-invalid-script"


# -- pass 13: inherited useMode ----------------------------------------------------------------------------


def test_missing_use_mode_inherits_ancestor_mode():
    simple = simplified(
        doc(
            '<mode name="root"><namespace ns="urn:a">'
            '<validate schema="a.rng"><context path="head"/></validate>'
            "<attach/></namespace></mode>"
            '<mode name="other"><anyNamespace><allow/></anyNamespace></mode>',
            attrs='startMode="root"',
        )
    )
    validate, attach = simple.modes["root"].rules[0].actions
    assert validate.use_mode == "root"
    assert validate.contexts[0].use_mode == "root"
    assert attach.use_mode == "root"


def test_explicit_use_modes_are_preserved():
    simple = simplified(
        doc(
            '<mode name="root"><namespace ns="urn:a">'
            '<validate schema="a.rng" useMode="other">'
            '<context path="head" useMode="other"/></validate>'
            "</namespace></mode>"
            '<mode name="other"><anyNamespace><allow/></anyNamespace></mode>',
            attrs='startMode="root"',
        )
    )
    action = simple.modes["root"].rules[0].actions[0]
    assert action.use_mode == "other"
    assert action.contexts[0].use_mode == "other"


def test_included_mode_actions_inherit_containing_top_mode():
    simple = simplified(
        doc(
            '<mode name="root"><mode><namespace ns="urn:a"><attach/></namespace></mode></mode>',
            attrs='startMode="root"',
        )
    )
    action = next(r.actions[0] for r in simple.modes["root"].rules if r.namespace_uri == "urn:a")
    assert action.use_mode == "root"


# -- identity -------------------------------------------------------------------------------------------------


def test_equivalent_scripts_share_identity():
    first = simplified(
        doc('<namespace ns="urn:a" match="attributes elements"><allow/></namespace>')
    )
    second = simplified(
        doc(
            '<namespace ns="urn:a" match="elements attributes">'
            + '<allow xmlns:doc="urn:doc" doc:at="x"/></namespace>'
        )
    )
    assert first.identity == second.identity
    assert len(first.identity) == 64
    assert all(c in "0123456789abcdef" for c in first.identity)


def test_identity_changes_with_semantics_not_source_name():
    text = doc('<namespace ns="urn:a"><validate schema="a.rng"/></namespace>')
    one = simplified(text)
    other_ns = simplified(doc('<namespace ns="urn:b"><validate schema="a.rng"/></namespace>'))
    assert one.identity != other_ns.identity
    # Locations differ (different parse) but semantics identical -> same identity.
    again = simplified(text)
    assert one.identity == again.identity


def test_identity_ignores_inline_attribute_order():
    first = simplified(
        doc(
            '<namespace ns="urn:a"><validate><schema>'
            '<g xmlns="urn:s" a="1" b="2"/></schema></validate></namespace>'
        )
    )
    second = simplified(
        doc(
            '<namespace ns="urn:a"><validate><schema>'
            '<g xmlns="urn:s" b="2" a="1"/></schema></validate></namespace>'
        )
    )
    assert first.identity == second.identity


def test_identity_distinguishes_schema_payloads_and_contexts():
    base = doc('<namespace ns="urn:a"><validate schema="a.rng"/></namespace>')
    other_schema = simplified(doc('<namespace ns="urn:a"><validate schema="b.rng"/></namespace>'))
    assert simplified(base).identity != other_schema.identity
    with_option = simplified(
        doc(
            '<namespace ns="urn:a"><validate schema="a.rng">'
            '<option name="urn:o" arg="x"/></validate></namespace>'
        )
    )
    assert simplified(base).identity != with_option.identity
    with_message = simplified(
        doc('<namespace ns="urn:a"><validate schema="a.rng" message="hi"/></namespace>')
    )
    assert simplified(base).identity != with_message.identity


def test_identity_covers_triggers_and_context_paths():
    plain = simplified(doc('<namespace ns="urn:a"><allow/></namespace>'))
    triggered = simplified(
        doc('<trigger ns="urn:t" nameList="x"/><namespace ns="urn:a"><allow/></namespace>')
    )
    assert plain.identity != triggered.identity
    pathed = simplified(
        doc(
            '<namespace ns="urn:a"><validate schema="a.rng">'
            '<context path="/head"/></validate></namespace>'
        )
    )
    unpathed = simplified(doc('<namespace ns="urn:a"><validate schema="a.rng"/></namespace>'))
    assert pathed.identity != unpathed.identity
    rooted = simplified(
        doc(
            '<namespace ns="urn:a"><validate schema="a.rng">'
            '<context path="head"/></validate></namespace>'
        )
    )
    assert pathed.identity != rooted.identity


def test_manual_simple_script_identity_uses_value_semantics():
    def build(uri: str) -> SimpleNvdlScript:
        return SimpleNvdlScript(
            start_mode="root",
            modes={
                "root": SimpleMode(
                    name="root",
                    rules=(
                        SimpleRule(
                            kind="namespace",
                            namespace_uri="urn:a",
                            wild_card="*",
                            match="elements",
                            actions=(
                                SimpleAction(
                                    kind="validate",
                                    use_mode="root",
                                    schema=SchemaReference(uri=uri),
                                ),
                            ),
                        ),
                    ),
                )
            },
        )

    assert build("a.rng").identity == build("a.rng").identity
    assert build("a.rng").identity != build("b.rng").identity
    manual = build("a.rng")
    assert manual.triggers == ()
    path = ContextPath(alternatives=(ContextPathAlternative(rooted=True, names=("head",)),))
    assert path.alternatives[0].rooted is True


def test_inline_schema_element_identity_is_structural():
    left = ET.Element("{urn:s}g")
    left.set("a", "1")
    child = ET.SubElement(left, "{urn:s}c")
    child.text = "text"
    right = ET.Element("{urn:s}g")
    right.set("a", "1")
    ET.SubElement(right, "{urn:s}c").text = "text"
    one = SimpleNvdlScript(
        start_mode="root",
        modes={
            "root": SimpleMode(
                name="root",
                rules=(
                    SimpleRule(
                        kind="anyNamespace",
                        match="elements",
                        actions=(
                            SimpleAction(
                                kind="validate",
                                use_mode="root",
                                schema=SchemaReference(element=left, inline_name="{urn:s}g"),
                            ),
                        ),
                    ),
                ),
            )
        },
    )
    two = dataclasses.replace(
        one,
        modes={
            "root": SimpleMode(
                name="root",
                rules=(
                    SimpleRule(
                        kind="anyNamespace",
                        match="elements",
                        actions=(
                            SimpleAction(
                                kind="validate",
                                use_mode="root",
                                schema=SchemaReference(element=right, inline_name="{urn:s}g"),
                            ),
                        ),
                    ),
                ),
            )
        },
    )
    assert one.identity == two.identity


# -- limits and deep nesting ------------------------------------------------------------------------------------


def test_top_level_mode_without_name_programmatically_is_rejected():
    script = FullNvdlScript(start_mode="root", modes=(FullMode(name=None),))
    with pytest.raises(NvdlScriptError) as caught:
        simplify_script(script)
    assert caught.value.code == "nvdl-invalid-script"


def test_context_nested_mode_inside_authored_mode_is_lifted():
    simple = simplified(
        doc(
            '<mode name="root"><namespace ns="urn:a">'
            '<validate schema="a.rng">'
            '<context path="head"><mode><anyNamespace><attach/></anyNamespace></mode></context>'
            "</validate></namespace></mode>",
            attrs='startMode="root"',
        )
    )
    assert list(simple.modes) == ["root", "#mode-1"]
    action = simple.modes["root"].rules[0].actions[0]
    assert action.contexts[0].use_mode == "#mode-1"
    assert simple.modes["#mode-1"].rules[0].actions[0].kind == "attach"


def test_max_modes_counts_authored_and_generated_modes():
    text = doc(
        '<mode name="root"><namespace ns="urn:a">'
        '<validate schema="a.rng"><mode><anyNamespace><attach/></anyNamespace></mode></validate>'
        "</namespace></mode>",
        attrs='startMode="root"',
    )
    with pytest.raises(NvdlLimitError) as caught:
        simplified(text, limits=NvdlLimits(max_modes=1))
    err = caught.value
    assert err.budget == "max_modes"
    assert err.configured == 1
    assert err.observed == 2
    assert err.stage == "simplify"
    # Exactly at the budget succeeds.
    assert simplify_script(parse(text), limits=NvdlLimits(max_modes=2)).start_mode == "root"


def test_max_modes_counts_implicit_mode():
    # One implicit mode fits in a budget of one.
    simple = simplified(
        doc('<namespace ns="urn:a"><allow/></namespace>'), limits=NvdlLimits(max_modes=1)
    )
    assert simple.start_mode == "#implicit"
    # A lifted nested mode is a second simple mode and exceeds the same budget.
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        "<mode><anyNamespace><attach/></anyNamespace></mode></validate></namespace>"
    )
    with pytest.raises(NvdlLimitError) as caught:
        simplified(text, limits=NvdlLimits(max_modes=1))
    assert caught.value.budget == "max_modes"
    assert caught.value.observed == 2


def test_deeply_nested_included_modes_simplify_without_recursion():
    mode = FullMode(
        rules=(
            FullRule(
                kind="anyNamespace",
                actions=(),
            ),
        ),
    )
    for _ in range(1500):
        mode = FullMode(included_modes=(mode,))
    mode = dataclasses.replace(mode, name="leaf")
    script = FullNvdlScript(start_mode="leaf", modes=(mode,))
    simple = simplify_script(script)
    assert simple.start_mode == "leaf"
    assert [rule.match for rule in simple.modes["leaf"].rules] == ["elements", "attributes"]
    assert len(simple.identity) == 64
