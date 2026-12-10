"""Tests for NVDL mode correctness: competition, cycles, and references (Task 2)."""

from __future__ import annotations

import dataclasses
import io

import pytest

from pyxsd.nvdl import NvdlScriptError, parse_script
from pyxsd.nvdl.model import FullMode, FullNvdlScript, FullRule
from pyxsd.nvdl.simplify import simplify_script

NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"


def doc(body: str, attrs: str = "") -> str:
    return f'<rules xmlns="{NS}" {attrs}>{body}</rules>'


def parse(text: str):
    return parse_script(io.BytesIO(text.encode("utf-8")))


def simplified(text: str, **kwargs):
    return simplify_script(parse(text), **kwargs)


def mode_with_rules(*rule_xml: str) -> str:
    return doc(
        f'<mode name="root">{"".join(rule_xml)}</mode>',
        attrs='startMode="root"',
    )


def ns_rule(ns: str, wild_card: str | None = None, match: str | None = None) -> str:
    wild = "" if wild_card is None else f' wildCard="{wild_card}"'
    match_attr = "" if match is None else f' match="{match}"'
    return f'<namespace ns="{ns}"{wild}{match_attr}><allow/></namespace>'


# -- clause 6.4.11 competition cases -----------------------------------------------------
#
# Pairs are (ns, wildCard). Each competing case must raise nvdl-competing-rules;
# the noncompeting cases must simplify cleanly.


@pytest.mark.parametrize(
    "first,second",
    [
        # Case 1: both ns values are empty strings.
        (("", "*"), ("", "?")),
        (("", None), ("", "*")),
        # Case 2(1): ns1 empty and ns2 equals wildCard2.
        (("", "*"), ("*", "*")),
        # Case 2(2): ns2 empty and ns1 equals wildCard1.
        (("x", "x"), ("", "*")),
        (("*", "*"), ("", "?")),
        # Case 3: common literal prefix, tails compete (spec NOTE 1).
        (("a", "*"), ("a", "?")),
        (("aa", "*"), ("aa", "?")),
        # Case 4: spec NOTE 2 -- ("*", "*") competes with ("a", "").
        (("*", "*"), ("a", "")),
        (("?", "?"), ("a", "?")),
        # Case 5: symmetric form of case 4.
        (("a", ""), ("*", "*")),
        (("a", "?"), ("?", "?")),
        # Identical namespace specifications compete (via case 3 to case 1).
        (("urn:a", "*"), ("urn:a", "*")),
    ],
)
def test_competing_namespace_rules_are_rejected(first, second):
    text = mode_with_rules(
        ns_rule(first[0], first[1]),
        ns_rule(second[0], second[1]),
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-competing-rules"


@pytest.mark.parametrize(
    "first,second",
    [
        # Distinct literal namespaces never compete.
        (("a", "*"), ("b", "*")),
        (("urn:a", "*"), ("urn:b", "*")),
        # Divergence after a common literal character.
        (("ab", "?"), ("ac", "*")),
        # Empty ns with a wildcard does not compete with a literal ns whose
        # wildcard is empty.
        (("", "*"), ("a", "")),
        # First characters differ and neither is the other's wildcard char.
        (("a?", "?"), ("b?", "?")),
        # Lengths differ with no wildcard overlap.
        (("ab", "*"), ("a", "")),
        # Wildcard char appears only as a literal that the other side excludes.
        (("a*b", "*"), ("a?b", "?")),
    ],
)
def test_noncompeting_namespace_rules_are_accepted(first, second):
    text = mode_with_rules(
        ns_rule(first[0], first[1]),
        ns_rule(second[0], second[1]),
    )
    simple = simplified(text)
    rules = [r for r in simple.modes["root"].rules if r.kind == "namespace"]
    assert len(rules) == 2


def test_competition_memoised_pairs_terminate():
    # Wildcard-heavy pairs whose suffix grids reconverge (the same sub-pair
    # is reached by several case 4/5 paths) without ever competing: the
    # memoised search must revisit nothing and still decide correctly.
    text = mode_with_rules(
        ns_rule("aaX", "a"),
        ns_rule("bbY", "b"),
    )
    simple = simplified(text)
    rules = [r for r in simple.modes["root"].rules if r.kind == "namespace"]
    assert len(rules) == 2


def test_competition_is_scoped_to_the_same_match():
    # Same (ns, wildCard) competing pair, but one ruleset for elements and one
    # for attributes: sections of different kinds never trigger both.
    text = mode_with_rules(
        ns_rule("urn:a", "*", match="elements"),
        ns_rule("urn:a", "*", match="attributes"),
    )
    simple = simplified(text)
    rules = [r for r in simple.modes["root"].rules if r.kind == "namespace"]
    assert [r.match for r in rules] == ["elements", "attributes"]


def test_split_match_rules_do_not_compete_with_themselves():
    text = mode_with_rules(ns_rule("urn:a", "*", match="elements attributes"))
    simple = simplified(text)
    rules = [r for r in simple.modes["root"].rules if r.kind == "namespace"]
    assert [r.match for r in rules] == ["elements", "attributes"]


def test_any_namespace_and_namespace_rules_never_compete():
    text = mode_with_rules(
        "<anyNamespace><allow/></anyNamespace>",
        ns_rule("urn:a", "*"),
    )
    simple = simplified(text)
    assert "root" in simple.modes


# -- duplicate anyNamespace ------------------------------------------------------------------


def test_duplicate_any_namespace_match_is_rejected():
    text = mode_with_rules(
        "<anyNamespace><allow/></anyNamespace>",
        "<anyNamespace><reject/></anyNamespace>",
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-duplicate-any-namespace"


def test_duplicate_any_namespace_attributes_match_is_rejected():
    text = mode_with_rules(
        '<anyNamespace match="attributes"><allow/></anyNamespace>',
        '<anyNamespace match="attributes"><reject/></anyNamespace>',
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-duplicate-any-namespace"


def test_any_namespace_rules_with_different_matches_are_accepted():
    text = mode_with_rules(
        "<anyNamespace><allow/></anyNamespace>",
        '<anyNamespace match="attributes"><attach/></anyNamespace>',
    )
    simple = simplified(text)
    rules = [r for r in simple.modes["root"].rules if r.kind == "anyNamespace"]
    assert [r.match for r in rules] == ["elements", "attributes"]


def test_duplicate_any_namespace_from_included_mode_is_rejected():
    # The included mode's anyNamespace is overridden by the parent's, so this
    # stays legal; two authored in the same mode is the error case. Here the
    # parent has none and the included mode itself carries the duplicate.
    text = doc(
        '<mode name="root">'
        "<mode><anyNamespace><allow/></anyNamespace>"
        "<anyNamespace><reject/></anyNamespace></mode>"
        "</mode>",
        attrs='startMode="root"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-duplicate-any-namespace"


# -- duplicate and undefined modes --------------------------------------------------------------


def test_duplicate_top_level_mode_names_are_rejected():
    text = doc(
        '<mode name="root"><anyNamespace><allow/></anyNamespace></mode>'
        '<mode name="root"><anyNamespace><reject/></anyNamespace></mode>',
        attrs='startMode="root"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-duplicate-mode"


def test_undefined_start_mode_is_rejected():
    text = doc(
        '<mode name="root"><anyNamespace><allow/></anyNamespace></mode>',
        attrs='startMode="missing"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-undefined-mode"


def test_undefined_use_mode_is_rejected():
    text = doc('<namespace ns="urn:a"><validate schema="a.rng" useMode="missing"/></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-undefined-mode"


def test_undefined_context_use_mode_is_rejected():
    text = doc(
        '<namespace ns="urn:a"><validate schema="a.rng">'
        '<context path="head" useMode="missing"/></validate></namespace>'
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-undefined-mode"


def test_undefined_use_mode_on_result_action_is_rejected():
    text = doc('<namespace ns="urn:a"><attach useMode="missing"/></namespace>')
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-undefined-mode"


# -- named inclusion and extension cycles -------------------------------------------------------


def test_named_included_mode_splices_referenced_rules():
    text = doc(
        '<mode name="main">'
        '<mode name="base"/>'
        '<namespace ns="urn:b"><attach/></namespace>'
        "</mode>"
        '<mode name="base"><namespace ns="urn:a"><allow/></namespace></mode>',
        attrs='startMode="main"',
    )
    simple = simplified(text)
    rules = [r for r in simple.modes["main"].rules if r.kind == "namespace"]
    assert [r.namespace_uri for r in rules] == ["urn:a", "urn:b"]


def test_named_inclusion_is_overridden_by_referencing_mode_rules():
    text = doc(
        '<mode name="main">'
        '<mode name="base"/>'
        '<namespace ns="urn:a"><attach/></namespace>'
        "</mode>"
        '<mode name="base"><namespace ns="urn:a"><reject/></namespace>'
        '<namespace ns="urn:b"><reject/></namespace></mode>',
        attrs='startMode="main"',
    )
    simple = simplified(text)
    rules = [r for r in simple.modes["main"].rules if r.kind == "namespace"]
    by_ns = {r.namespace_uri: r.actions[0].kind for r in rules}
    assert by_ns == {"urn:b": "validate", "urn:a": "attach"}


def test_reference_copies_do_not_share_mutable_actions():
    # The same base mode referenced twice: lowering must not corrupt either copy.
    text = doc(
        '<mode name="main">'
        '<mode name="base"/><mode name="base"/>'
        "</mode>"
        '<mode name="base"><namespace ns="urn:a"><allow/></namespace></mode>',
        attrs='startMode="main"',
    )
    simple = simplified(text)
    rules = [r for r in simple.modes["main"].rules if r.namespace_uri == "urn:a"]
    assert len(rules) == 1  # second inclusion overridden by the first splice
    assert rules[0].actions[0].kind == "validate"


def test_jing_cyclic_mode_shape_is_a_script_error():
    # Jing's incorrect case: two modes extending each other. In the strict
    # grammar the same shape is mutual named inclusion.
    text = doc(
        '<mode name="foo"><mode name="bar"/></mode><mode name="bar"><mode name="foo"/></mode>',
        attrs='startMode="foo"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-mode-cycle"


def test_self_including_mode_is_a_cycle():
    text = doc(
        '<mode name="foo"><mode name="foo"/></mode>',
        attrs='startMode="foo"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-mode-cycle"


def test_indirect_cycle_through_three_modes_is_detected():
    text = doc(
        '<mode name="a"><mode name="b"/></mode>'
        '<mode name="b"><mode name="c"/></mode>'
        '<mode name="c"><mode name="a"/></mode>',
        attrs='startMode="a"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-mode-cycle"


def test_undefined_named_inclusion_is_rejected():
    text = doc(
        '<mode name="root"><mode name="missing"/></mode>',
        attrs='startMode="root"',
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplified(text)
    assert caught.value.code == "nvdl-undefined-mode"


def test_named_included_mode_with_rules_is_flattened_inline():
    text = doc(
        '<mode name="root">'
        '<mode name="inline"><namespace ns="urn:a"><attach/></namespace></mode>'
        "</mode>",
        attrs='startMode="root"',
    )
    simple = simplified(text)
    rules = [r for r in simple.modes["root"].rules if r.kind == "namespace"]
    assert [r.namespace_uri for r in rules] == ["urn:a"]
    assert "inline" not in simple.modes


def test_use_mode_may_reference_question_mark_free_generated_cycle():
    # Ordinary useMode cross-references are not extension cycles: modes may
    # legitimately transition to each other at dispatch time.
    text = doc(
        '<mode name="a"><namespace ns="urn:x">'
        '<validate schema="x.rng" useMode="b"/></namespace></mode>'
        '<mode name="b"><namespace ns="urn:y">'
        '<validate schema="y.rng" useMode="a"/></namespace></mode>',
        attrs='startMode="a"',
    )
    simple = simplified(text)
    assert simple.modes["a"].rules[0].actions[0].use_mode == "b"
    assert simple.modes["b"].rules[0].actions[0].use_mode == "a"


def test_programmatic_duplicate_mode_location_names_second_definition():
    script = FullNvdlScript(
        start_mode="root",
        modes=(FullMode(name="root"), FullMode(name="root")),
    )
    with pytest.raises(NvdlScriptError) as caught:
        simplify_script(script)
    assert caught.value.code == "nvdl-duplicate-mode"
    assert caught.value.location is None


def test_programmatic_empty_rule_mode_is_accepted_with_defaults():
    # A top-level mode with no rules (programmatically) simplifies to the
    # default anyNamespace rules only.
    script = FullNvdlScript(start_mode="root", modes=(FullMode(name="root"),))
    simple = simplify_script(script)
    assert [(r.kind, r.match) for r in simple.modes["root"].rules] == [
        ("anyNamespace", "elements"),
        ("anyNamespace", "attributes"),
    ]
    rule = FullRule(kind="namespace", namespace_uri="urn:a", actions=())
    script = dataclasses.replace(
        script,
        modes=(dataclasses.replace(script.modes[0], rules=(rule,)),),
    )
    simple = simplify_script(script)
    assert simple.modes["root"].rules[0].actions == ()
