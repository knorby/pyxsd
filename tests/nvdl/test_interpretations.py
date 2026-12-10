"""Tests for NVDL clause 8.4 modes, context paths, and interpretations (Task 5)."""

from __future__ import annotations

import dataclasses
import io
from types import MappingProxyType

import pytest

from pyxsd.locations import IssueLocation, PathStep
from pyxsd.nvdl import NvdlLimitError, NvdlLimits, NvdlScriptError
from pyxsd.nvdl.interpretations import (
    ActionAssignment,
    Interpretation,
    InterpretationBuilder,
    InterpretationSet,
)
from pyxsd.nvdl.model import (
    ContextPath,
    ContextPathAlternative,
    SchemaReference,
    SimpleAction,
    SimpleContext,
    SimpleMode,
    SimpleNvdlScript,
    SimpleRule,
)
from pyxsd.nvdl.parser import parse_script
from pyxsd.nvdl.sections import AttributeSection, ElementSection, SectionBuilder, SectionSet
from pyxsd.nvdl.simplify import simplify_script
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.xdm.nodes import XdmDocument

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
PREDEFINED = "http://purl.oclc.org/dsdl/nvdl/ns/predefinedSchema/1.0"


def simplified(text: str) -> SimpleNvdlScript:
    return simplify_script(parse_script(io.BytesIO(text.encode())))


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def build(
    script: SimpleNvdlScript, xml: str, *, limits: NvdlLimits | None = None
) -> tuple[InterpretationSet, SectionSet]:
    effective = limits if limits is not None else NvdlLimits()
    sections = SectionBuilder(script, effective).build(pipeline_document(xml))
    interpreted = InterpretationBuilder(script, effective).build(sections)
    return interpreted, sections


def both(
    script_text: str, xml: str, *, limits: NvdlLimits | None = None
) -> tuple[InterpretationSet, SectionSet]:
    return build(simplified(script_text), xml, limits=limits)


def schema_ref(action: SimpleAction) -> SchemaReference:
    schema = action.schema
    assert schema is not None
    return schema


def element_section(
    sections: SectionSet, local: str, parent_local: str | None = None
) -> ElementSection:
    matches = [
        section
        for section in sections.elements
        if section.root.local_name == local
        and (
            parent_local is None
            or (section.root.parent is not None and section.root.parent.local_name == parent_local)
        )
    ]
    assert len(matches) == 1
    return matches[0]


def attribute_section(sections: SectionSet, namespace_uri: str) -> AttributeSection:
    matches = [s for s in sections.attributes if s.namespace_uri == namespace_uri]
    assert len(matches) == 1
    return matches[0]


def projection(interpreted: InterpretationSet) -> list[tuple]:
    return [
        (
            interpretation.interpretation_id,
            tuple(
                (
                    assignment.section_id,
                    assignment.section_kind,
                    assignment.mode,
                    assignment.action_id,
                    assignment.kind,
                )
                for assignment in interpretation.assignments
            ),
            dict(interpretation.element_modes),
        )
        for interpretation in interpreted.interpretations
    ]


MEGA_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}">'
    '<namespace ns="urn:root"><validate schema="a.rng"/><validate schema="a.rng"/></namespace>'
    '<namespace ns="urn:child"><attach/></namespace>'
    '<namespace ns="urn:q" match="attributes"><validate schema="q.rng"/></namespace>'
    "</rules>"
)
MEGA_INSTANCE = (
    '<root xmlns="urn:root" xmlns:q="urn:q" q:attr="1" plain="2">'
    '<c:child xmlns:c="urn:child"/></root>'
)


@pytest.fixture
def interpreted_sections() -> SectionSet:
    sections = SectionBuilder(simplified(MEGA_SCRIPT), NvdlLimits()).build(
        pipeline_document(MEGA_INSTANCE)
    )
    return sections


@pytest.fixture
def interpreted(interpreted_sections: SectionSet) -> InterpretationSet:
    return InterpretationBuilder(simplified(MEGA_SCRIPT), NvdlLimits()).build(interpreted_sections)


# -- the brief's example --------------------------------------------------------


def test_multiple_actions_create_multiple_required_duties(interpreted, interpreted_sections):
    section_id = interpreted_sections.elements[0].section_id
    duties = interpreted.for_section(section_id)
    assert [a.action_id for a in duties] == [
        "#implicit/rule1/validate-1",
        "#implicit/rule1/validate-2",
    ]
    assert len(duties) == 2
    assert all(a.section_id == section_id for a in duties)
    # Both validates reference the same schema, yet neither duty is merged away.
    assert [schema_ref(a.action).uri for a in duties] == ["a.rng", "a.rng"]
    assert all(a.kind == "validate" and a.is_validate and not a.is_result for a in duties)
    assert all(a.mode == "#implicit" for a in duties)


def test_attach_result_action_applies_once_per_interpretation(interpreted, interpreted_sections):
    root_id = interpreted_sections.elements[0].section_id
    child_id = interpreted_sections.elements[1].section_id
    assert [i.interpretation_id for i in interpreted.interpretations] == [
        "interpretation-0",
        "interpretation-1",
    ]
    assert len(interpreted) == 2
    assert [i.interpretation_id for i in interpreted] == [
        "interpretation-0",
        "interpretation-1",
    ]
    for interpretation in interpreted.interpretations:
        result = interpretation.result_for(child_id)
        assert result is not None
        assert result.kind == "attach" and result.is_result and not result.is_validate
        assert result.action_id == "#implicit/rule2/attach-1"
        assert interpretation.result_for(root_id) is None
        assert interpretation.mode_for(root_id) == "#implicit"
        assert interpretation.mode_for(child_id) == "#implicit"
        assert [a.action_id for a in interpretation.for_section(child_id)] == [
            "#implicit/rule2/attach-1"
        ]
    # The shared child duty deduplicates across interpretations in the set lookup.
    assert len(interpreted.for_section(child_id)) == 1


def test_attribute_slot_resolves_child_attribute_section(interpreted, interpreted_sections):
    q_section = attribute_section(interpreted_sections, "urn:q")
    plain_section = attribute_section(interpreted_sections, "")
    # The attribute slot's child_node is the owner element, so lookups must
    # branch on the slot kind and resolve the child attribute section.
    slots = [slot for slot in interpreted_sections.slots if slot.kind == "attribute"]
    assert [slot.child_section_id for slot in slots] == [
        q_section.section_id,
        plain_section.section_id,
    ]
    for slot in slots:
        assert slot.child_node is slot.parent_node

    q_duties = interpreted.for_section(q_section.section_id)
    assert [(a.action_id, a.kind, a.section_kind) for a in q_duties] == [
        ("#implicit/rule3/validate-1", "validate", "attribute")
    ]
    assert schema_ref(q_duties[0].action).uri == "q.rng"

    plain_duties = interpreted.for_section(plain_section.section_id)
    assert [(a.action_id, a.kind) for a in plain_duties] == [("#implicit/rule5/attach-1", "attach")]


# -- context paths ----------------------------------------------------------------


CONTEXT_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="root">'
    '<mode name="root"><namespace ns="urn:doc">'
    '<validate schema="d.rng" useMode="plain">'
    '<context path="head | /html/head" useMode="inhead"/>'
    '<context path="body" useMode="inbody"/>'
    "</validate></namespace></mode>"
    '<mode name="inhead"><namespace ns="urn:embed"><attach/></namespace></mode>'
    '<mode name="inbody"><namespace ns="urn:embed"><unwrap/></namespace></mode>'
    '<mode name="plain"><namespace ns="urn:embed"><attachPlaceholder/></namespace></mode>'
    "</rules>"
)
CONTEXT_INSTANCE = (
    '<html xmlns="urn:doc"><head><e:embed xmlns:e="urn:embed"/></head>'
    '<body><e:embed xmlns:e="urn:embed"/></body>'
    '<e:embed xmlns:e="urn:embed"/></html>'
)


def test_context_alternatives_select_correct_use_mode():
    interpreted, sections = both(CONTEXT_SCRIPT, CONTEXT_INSTANCE)
    assert len(interpreted.interpretations) == 1
    interpretation = interpreted.interpretations[0]

    head_embed = element_section(sections, "embed", "head")
    body_embed = element_section(sections, "embed", "body")
    direct_embed = element_section(sections, "embed", "html")

    # Unrooted "head" (and its rooted alternative) selects inhead; "body"
    # selects inbody; no matching context keeps the action's plain useMode.
    assert interpretation.mode_for(head_embed.section_id) == "inhead"
    assert interpretation.mode_for(body_embed.section_id) == "inbody"
    assert interpretation.mode_for(direct_embed.section_id) == "plain"
    duties = {
        section.section_id: interpreted.for_section(section.section_id)[0].kind
        for section in (head_embed, body_embed, direct_embed)
    }
    assert duties == {
        head_embed.section_id: "attach",
        body_embed.section_id: "unwrap",
        direct_embed.section_id: "attachPlaceholder",
    }
    assert interpreted.for_section(head_embed.section_id)[0].action_id == ("inhead/rule1/attach-1")


ROOTED_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="root">'
    '<mode name="root"><namespace ns="urn:doc">'
    '<validate schema="d.rng" useMode="plain">'
    '<context path="/html/head" useMode="rooted"/>'
    '<context path="head" useMode="relative"/>'
    "</validate></namespace></mode>"
    '<mode name="rooted"><namespace ns="urn:embed"><attach/></namespace></mode>'
    '<mode name="relative"><namespace ns="urn:embed"><unwrap/></namespace></mode>'
    '<mode name="plain"><namespace ns="urn:embed"><attachPlaceholder/></namespace></mode>'
    "</rules>"
)


def test_rooted_context_requires_the_full_parent_path():
    instance = CONTEXT_INSTANCE
    interpreted, sections = both(ROOTED_SCRIPT, instance)
    head_embed = element_section(sections, "embed", "head")
    # Path ("html", "head") equals the rooted choice exactly.
    assert interpreted.interpretations[0].mode_for(head_embed.section_id) == "rooted"

    # With head as the parent section root itself, the path is just
    # ("head",): the rooted choice misses and the relative suffix wins.
    rooted_head = '<head xmlns="urn:doc"><e:embed xmlns:e="urn:embed"/></head>'
    interpreted, sections = both(ROOTED_SCRIPT, rooted_head)
    head_embed = element_section(sections, "embed", "head")
    assert interpreted.interpretations[0].mode_for(head_embed.section_id) == "relative"
    assert interpreted.for_section(head_embed.section_id)[0].kind == "unwrap"


def test_first_matching_context_wins():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="plain">'
        '<context path="head" useMode="first"/>'
        '<context path="html/head" useMode="second"/>'
        "</validate></namespace></mode>"
        '<mode name="first"><namespace ns="urn:embed"><attach/></namespace></mode>'
        '<mode name="second"><namespace ns="urn:embed"><unwrap/></namespace></mode>'
        '<mode name="plain"><namespace ns="urn:embed"><attachPlaceholder/></namespace></mode>'
        "</rules>"
    )
    interpreted, sections = both(script, CONTEXT_INSTANCE)
    head_embed = element_section(sections, "embed", "head")
    # Both contexts match ("html", "head") as suffixes; the first authored
    # context in clause 8.2 applies order wins.
    assert interpreted.interpretations[0].mode_for(head_embed.section_id) == "first"
    assert interpreted.for_section(head_embed.section_id)[0].kind == "attach"


# -- defaulted vs explicit modes ----------------------------------------------------


def test_defaulted_and_explicit_modes_agree():
    def script(action_mode: str, context_mode: str) -> str:
        return (
            f'<rules xmlns="{NVDL_NS}" startMode="root">'
            '<mode name="root">'
            '<namespace ns="urn:doc">'
            f'<validate schema="d.rng"{action_mode}>'
            f'<context path="head"{context_mode}/>'
            "</validate><attach/></namespace>"
            '<namespace ns="urn:embed"><unwrap/></namespace>'
            "</mode></rules>"
        )

    instance = (
        '<html xmlns="urn:doc"><head><e:embed xmlns:e="urn:embed"/></head>'
        '<e:embed xmlns:e="urn:embed"/></html>'
    )
    defaulted, _ = both(script("", ""), instance)
    explicit, _ = both(script(' useMode="root"', ' useMode="root"'), instance)
    assert projection(defaulted) == projection(explicit)
    interpretation = defaulted.interpretations[0]
    modes = set(interpretation.element_modes.values())
    assert modes == {"root"}


# -- nested modes and section transitions -------------------------------------------


def test_nested_action_mode_transition():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc">'
        '<validate schema="d.rng"><mode>'
        '<namespace ns="urn:embed"><unwrap/></namespace>'
        "</mode></validate><attach/></namespace></rules>"
    )
    instance = '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed"/></doc>'
    interpreted, sections = both(script, instance)
    doc = element_section(sections, "doc")
    embed = element_section(sections, "embed", "doc")
    assert len(interpreted.interpretations) == 2

    validate_branch, attach_branch = interpreted.interpretations
    # Choosing the validate action lifts the nested mode for the child.
    assert validate_branch.mode_for(embed.section_id) == "#mode-1"
    result = validate_branch.result_for(embed.section_id)
    assert result is not None and result.kind == "unwrap"
    assert result.action_id == "#mode-1/rule1/unwrap-1"
    assert validate_branch.result_for(doc.section_id) is None

    # Choosing the sibling attach action keeps the child in the implicit mode,
    # where the embed namespace falls back to the default reject.
    assert attach_branch.mode_for(embed.section_id) == "#implicit"
    fallback = attach_branch.for_section(embed.section_id)[0]
    assert fallback.kind == "validate"
    assert schema_ref(fallback.action).inline_name == f"{{{PREDEFINED}}}reject"
    assert attach_branch.result_for(doc.section_id) is not None


def test_nested_context_mode_transition():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="plain">'
        '<context path="head"><mode>'
        '<namespace ns="urn:embed"><attach/></namespace>'
        "</mode></context></validate></namespace></mode>"
        '<mode name="plain"><namespace ns="urn:embed"><unwrap/></namespace></mode>'
        "</rules>"
    )
    instance = (
        '<html xmlns="urn:doc"><head><e:embed xmlns:e="urn:embed"/></head>'
        '<e:embed xmlns:e="urn:embed"/></html>'
    )
    interpreted, sections = both(script, instance)
    interpretation = interpreted.interpretations[0]
    head_embed = element_section(sections, "embed", "head")
    direct_embed = element_section(sections, "embed", "html")
    assert interpretation.mode_for(head_embed.section_id) == "#mode-1"
    assert interpretation.mode_for(direct_embed.section_id) == "plain"
    assert interpreted.for_section(head_embed.section_id)[0].kind == "attach"
    assert interpreted.for_section(direct_embed.section_id)[0].kind == "unwrap"


def test_parent_action_choice_drives_child_mode():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:a">'
        '<validate schema="a.rng" useMode="inner"/><attach/>'
        "</namespace></mode>"
        '<mode name="inner">'
        '<namespace ns="urn:b"><validate schema="b.rng"/></namespace>'
        '<namespace ns="urn:c"><attach/></namespace>'
        "</mode></rules>"
    )
    instance = '<a xmlns="urn:a"><b:bee xmlns:b="urn:b"><c:cee xmlns:c="urn:c"/></b:bee></a>'
    interpreted, sections = both(script, instance)
    a_section = element_section(sections, "a")
    b_section = element_section(sections, "bee", "a")
    c_section = element_section(sections, "cee", "bee")
    assert len(interpreted.interpretations) == 2

    validate_branch, attach_branch = interpreted.interpretations
    assert dict(validate_branch.element_modes) == {
        a_section.section_id: "root",
        b_section.section_id: "inner",
        c_section.section_id: "inner",
    }
    assert validate_branch.result_for(c_section.section_id) is not None
    assert validate_branch.result_for(a_section.section_id) is None

    assert dict(attach_branch.element_modes) == {
        a_section.section_id: "root",
        b_section.section_id: "root",
        c_section.section_id: "root",
    }
    attach_result = attach_branch.result_for(a_section.section_id)
    assert attach_result is not None and attach_result.kind == "attach"
    assert attach_branch.result_for(c_section.section_id) is None

    # Both modes' duties for the middle section survive as separate duties.
    assert [d.action_id for d in interpreted.for_section(b_section.section_id)] == [
        "inner/rule1/validate-1",
        "root/rule2/validate-1",
    ]


# -- wildcard and anyNamespace selection --------------------------------------------


def test_wildcard_namespace_selection():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:*"><validate schema="w.rng"/></namespace>'
        "</rules>"
    )
    instance = (
        '<root xmlns="urn:foo">'
        '<child xmlns="urn:"><grand xmlns="urn:bar"/></child>'
        '<other xmlns="urn"/><plain xmlns=""/>'
        "</root>"
    )
    interpreted, sections = both(script, instance)

    def duty_schema(local: str, parent_local: str | None = None) -> str | None:
        section = element_section(sections, local, parent_local)
        duty = interpreted.for_section(section.section_id)[0]
        assert len(interpreted.for_section(section.section_id)) == 1
        return duty.action.schema.uri if duty.action.schema is not None else None

    assert duty_schema("root") == "w.rng"
    # The wildcard substitutes the empty string for "urn:" too.
    assert duty_schema("child", "root") == "w.rng"
    assert duty_schema("grand", "child") == "w.rng"
    # "urn" lacks the literal colon prefix, and the empty namespace does not
    # match either: both fall back to the default reject.
    for local in ("other", "plain"):
        section = element_section(sections, local, "root")
        duty = interpreted.for_section(section.section_id)[0]
        assert schema_ref(duty.action).inline_name == f"{{{PREDEFINED}}}reject"


def test_wildcard_pattern_with_multiple_substitutions():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:*:prod:*"><validate schema="w.rng"/></namespace>'
        "</rules>"
    )
    instance = (
        '<root xmlns="urn:a:prod:b">'
        '<mid xmlns="urn:a:dev:b"><leaf xmlns="urn::prod:"/></mid>'
        "</root>"
    )
    interpreted, sections = both(script, instance)
    root = element_section(sections, "root")
    mid = element_section(sections, "mid", "root")
    leaf = element_section(sections, "leaf", "mid")
    assert schema_ref(interpreted.for_section(root.section_id)[0].action).uri == "w.rng"
    assert schema_ref(interpreted.for_section(mid.section_id)[0].action).inline_name == (
        f"{{{PREDEFINED}}}reject"
    )
    # Both wildcards substitute empty strings here.
    assert schema_ref(interpreted.for_section(leaf.section_id)[0].action).uri == "w.rng"


def test_any_namespace_fallback_and_namespace_precedence():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:a"><validate schema="a.rng"/></namespace>'
        "<anyNamespace><allow/></anyNamespace>"
        "</rules>"
    )
    instance = '<root xmlns="urn:a"><child xmlns="urn:b"/></root>'
    interpreted, sections = both(script, instance)
    root = element_section(sections, "root")
    child = element_section(sections, "child", "root")
    assert [
        (d.action_id, schema_ref(d.action).uri) for d in interpreted.for_section(root.section_id)
    ] == [("#implicit/rule1/validate-1", "a.rng")]
    child_duties = interpreted.for_section(child.section_id)
    assert [d.action_id for d in child_duties] == ["#implicit/rule2/validate-1"]
    assert schema_ref(child_duties[0].action).inline_name == f"{{{PREDEFINED}}}allow"


def test_default_reject_for_unmatched_element_namespace():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:a"><validate schema="a.rng"/></namespace>'
        "</rules>"
    )
    instance = '<root xmlns="urn:a" plain="1"><child xmlns="urn:other"/></root>'
    interpreted, sections = both(script, instance)
    child = element_section(sections, "child", "root")
    duties = interpreted.for_section(child.section_id)
    assert [(d.action_id, d.kind) for d in duties] == [("#implicit/rule2/validate-1", "validate")]
    assert schema_ref(duties[0].action).inline_name == f"{{{PREDEFINED}}}reject"

    # The default attribute arm attaches instead of rejecting.
    plain = attribute_section(sections, "")
    attr_duties = interpreted.for_section(plain.section_id)
    assert [(d.action_id, d.kind) for d in attr_duties] == [("#implicit/rule3/attach-1", "attach")]


# -- attribute rules ------------------------------------------------------------------


def test_attribute_rules_use_attribute_namespace_not_owner_element():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        '<namespace ns="urn:q" match="attributes"><validate schema="q.rng"/></namespace>'
        '<namespace ns="" match="attributes"><validate schema="p.rng"/></namespace>'
        "</rules>"
    )
    instance = (
        '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1" plain="2"><q:thing xmlns:q="urn:q"/></doc>'
    )
    interpreted, sections = both(script, instance)
    q_section = attribute_section(sections, "urn:q")
    plain_section = attribute_section(sections, "")
    assert [(d.action_id, d.mode) for d in interpreted.for_section(q_section.section_id)] == [
        ("#implicit/rule2/validate-1", "#implicit")
    ]
    assert schema_ref(interpreted.for_section(q_section.section_id)[0].action).uri == "q.rng"
    # The no-namespace attribute set uses the empty-namespace rule, not the
    # owner element's urn:doc element rule and not the default attach.
    assert [(d.action_id, d.mode) for d in interpreted.for_section(plain_section.section_id)] == [
        ("#implicit/rule3/validate-1", "#implicit")
    ]
    assert schema_ref(interpreted.for_section(plain_section.section_id)[0].action).uri == "p.rng"

    # An element in the attribute rule's namespace still uses element rules.
    thing = element_section(sections, "thing", "doc")
    thing_duties = interpreted.for_section(thing.section_id)
    assert [d.action_id for d in thing_duties] == ["#implicit/rule4/validate-1"]
    assert schema_ref(thing_duties[0].action).inline_name == f"{{{PREDEFINED}}}reject"


def test_attribute_mode_follows_explicit_owner_use_mode():
    # Corrigendum 1 §8.4 bullet 3: the attribute section's mode comes from
    # applies(owner_action, path(attribute)), not the owner's selecting mode.
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="amode"/></namespace></mode>'
        '<mode name="amode">'
        '<namespace ns="urn:q" match="attributes"><validate schema="q.rng"/></namespace>'
        "</mode></rules>"
    )
    instance = '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1"/>'
    interpreted, sections = both(script, instance)
    doc = element_section(sections, "doc")
    q_section = attribute_section(sections, "urn:q")

    doc_duties = interpreted.for_section(doc.section_id)
    assert [(d.action_id, d.mode) for d in doc_duties] == [("root/rule1/validate-1", "root")]

    duties = interpreted.for_section(q_section.section_id)
    assert [(d.action_id, d.mode, d.kind, d.section_kind) for d in duties] == [
        ("amode/rule1/validate-1", "amode", "validate", "attribute")
    ]
    assert schema_ref(duties[0].action).uri == "q.rng"
    assert duties[0].assignment_id == f"{q_section.section_id}|amode|amode/rule1/validate-1"


def test_attribute_mode_follows_owner_contexts():
    def script(contexts: str) -> str:
        return (
            f'<rules xmlns="{NVDL_NS}" startMode="root">'
            '<mode name="root"><namespace ns="urn:doc">'
            f'<validate schema="d.rng" useMode="plain">{contexts}</validate>'
            "</namespace></mode>"
            '<mode name="attrmode">'
            '<namespace ns="urn:q" match="attributes"><validate schema="qroot.rng"/></namespace>'
            "</mode>"
            '<mode name="suffixed">'
            '<namespace ns="urn:q" match="attributes"><validate schema="qsuffix.rng"/></namespace>'
            "</mode>"
            '<mode name="plain">'
            '<namespace ns="urn:q" match="attributes"><validate schema="qplain.rng"/></namespace>'
            "</mode></rules>"
        )

    # The owner element is body inside the html section, so
    # path(attribute) is ("html", "body").
    instance = '<html xmlns="urn:doc"><body xmlns:q="urn:q" q:attr="1"/></html>'

    # Rooted form: the whole attribute path must match exactly.
    interpreted, sections = both(
        script('<context path="/html/body" useMode="attrmode"/>'), instance
    )
    q_section = attribute_section(sections, "urn:q")
    duties = interpreted.for_section(q_section.section_id)
    assert [(d.action_id, d.mode) for d in duties] == [("attrmode/rule1/validate-1", "attrmode")]
    assert schema_ref(duties[0].action).uri == "qroot.rng"

    # Suffix form: "/html" misses the two-step path, then "body" matches
    # its ending sequence and steers only the attribute duty to suffixed.
    interpreted, sections = both(
        script(
            '<context path="/html" useMode="attrmode"/><context path="body" useMode="suffixed"/>'
        ),
        instance,
    )
    q_section = attribute_section(sections, "urn:q")
    duties = interpreted.for_section(q_section.section_id)
    assert [(d.action_id, d.mode) for d in duties] == [("suffixed/rule1/validate-1", "suffixed")]
    assert schema_ref(duties[0].action).uri == "qsuffix.rng"


def test_attribute_modes_differ_per_owner_branch():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="amode"/><attach useMode="bmode"/>'
        "</namespace></mode>"
        '<mode name="amode">'
        '<namespace ns="urn:q" match="attributes"><validate schema="qa.rng"/></namespace>'
        "</mode>"
        '<mode name="bmode">'
        '<namespace ns="urn:q" match="attributes"><validate schema="qb.rng"/></namespace>'
        "</mode></rules>"
    )
    instance = '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1"/>'
    interpreted, sections = both(script, instance)
    q_section = attribute_section(sections, "urn:q")
    assert len(interpreted.interpretations) == 2

    validate_branch, attach_branch = interpreted.interpretations
    assert [(d.action_id, d.mode) for d in validate_branch.for_section(q_section.section_id)] == [
        ("amode/rule1/validate-1", "amode")
    ]
    assert [(d.action_id, d.mode) for d in attach_branch.for_section(q_section.section_id)] == [
        ("bmode/rule1/validate-1", "bmode")
    ]
    assert [d.action_id for d in interpreted.for_section(q_section.section_id)] == [
        "amode/rule1/validate-1",
        "bmode/rule1/validate-1",
    ]


def test_attribute_multiple_actions_create_multiple_duties():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        '<namespace ns="urn:q" match="attributes">'
        '<validate schema="q.rng"/><validate schema="q.rng"/>'
        "</namespace></rules>"
    )
    instance = '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1"/>'
    interpreted, sections = both(script, instance)
    q_section = attribute_section(sections, "urn:q")
    duties = interpreted.for_section(q_section.section_id)
    assert [d.action_id for d in duties] == [
        "#implicit/rule2/validate-1",
        "#implicit/rule2/validate-2",
    ]
    assert len(interpreted.interpretations) == 2


# -- simplification inheritance ---------------------------------------------------------


def test_cancel_nested_actions_falls_back_to_default_reject():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root">'
        '<mode><namespace ns="urn:c"><validate schema="c.rng"/></namespace></mode>'
        '<namespace ns="urn:c"><cancelNestedActions/></namespace>'
        "</mode></rules>"
    )
    instance = '<root xmlns="urn:x"><c:thing xmlns:c="urn:c"/></root>'
    interpreted, sections = both(script, instance)
    thing = element_section(sections, "thing", "root")
    duties = interpreted.for_section(thing.section_id)
    # Simplification already cancelled the included validate, leaving only
    # the default anyNamespace reject for this namespace.
    assert [(d.action_id, d.kind) for d in duties] == [("root/rule1/validate-1", "validate")]
    assert schema_ref(duties[0].action).inline_name == f"{{{PREDEFINED}}}reject"


def test_inherited_included_rules_combine_in_document_order():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root">'
        '<mode><namespace ns="urn:a"><validate schema="a.rng"/></namespace></mode>'
        '<namespace ns="urn:b"><validate schema="b.rng"/></namespace>'
        "</mode></rules>"
    )
    instance = '<root xmlns="urn:z"><a:one xmlns:a="urn:a"/><b:two xmlns:b="urn:b"/></root>'
    interpreted, sections = both(script, instance)
    assert len(interpreted.interpretations) == 1
    assignments = interpreted.interpretations[0].assignments
    sequence = [
        (assignment.section_id, assignment.action_id)
        for assignment in assignments
        if assignment.section_kind == "element"
    ]
    by_local = {s.root.local_name: s.section_id for s in sections.elements}
    assert sequence == [
        (by_local["root"], "root/rule3/validate-1"),
        (by_local["one"], "root/rule1/validate-1"),
        (by_local["two"], "root/rule2/validate-1"),
    ]


# -- hand-built script failures -----------------------------------------------------------


def hand_script(rules: tuple[SimpleRule, ...], *, start_mode: str = "root") -> SimpleNvdlScript:
    return SimpleNvdlScript(
        start_mode=start_mode,
        modes={"root": SimpleMode(name="root", rules=rules)},
    )


def validate_action(uri: str, use_mode: str = "root") -> SimpleAction:
    return SimpleAction(kind="validate", use_mode=use_mode, schema=SchemaReference(uri=uri))


def test_no_matching_rule_raises():
    script = hand_script(
        (
            SimpleRule(
                kind="namespace",
                match="elements",
                namespace_uri="urn:a",
                wild_card="*",
                actions=(validate_action("a.rng"),),
            ),
        )
    )
    with pytest.raises(NvdlScriptError) as caught:
        build(script, '<root xmlns="urn:b"/>')
    error = caught.value
    assert error.code == "nvdl-no-matching-rule"
    assert error.location is not None
    assert "urn:b" in str(error) or "no matching" in str(error)


def test_no_matching_attribute_rule_raises():
    script = hand_script(
        (
            SimpleRule(
                kind="anyNamespace",
                match="elements",
                actions=(validate_action("a.rng"),),
            ),
        )
    )
    with pytest.raises(NvdlScriptError) as caught:
        build(script, '<root xmlns="urn:a" plain="1"/>')
    assert caught.value.code == "nvdl-no-matching-rule"
    assert caught.value.location is not None


def test_wild_card_none_is_an_exact_match():
    script = hand_script(
        (
            SimpleRule(
                kind="namespace",
                match="elements",
                namespace_uri="urn:a",
                wild_card=None,
                actions=(validate_action("exact.rng"),),
            ),
            SimpleRule(
                kind="anyNamespace",
                match="elements",
                actions=(validate_action("fallback.rng"),),
            ),
        )
    )
    interpreted, sections = build(script, '<root xmlns="urn:a"><child xmlns="urn:ab"/></root>')
    root = element_section(sections, "root")
    child = element_section(sections, "child", "root")
    assert schema_ref(interpreted.for_section(root.section_id)[0].action).uri == "exact.rng"
    assert schema_ref(interpreted.for_section(child.section_id)[0].action).uri == "fallback.rng"


@pytest.mark.parametrize("case", ["start", "action", "context"])
def test_undefined_modes_raise(case: str):
    if case == "start":
        script = hand_script(
            (
                SimpleRule(
                    kind="anyNamespace",
                    match="elements",
                    actions=(validate_action("a.rng"),),
                ),
            ),
            start_mode="missing",
        )
        instance = '<root xmlns="urn:a"/>'
    elif case == "action":
        script = hand_script(
            (
                SimpleRule(
                    kind="namespace",
                    match="elements",
                    namespace_uri="urn:a",
                    wild_card="*",
                    actions=(validate_action("a.rng", use_mode="missing"),),
                ),
                SimpleRule(
                    kind="anyNamespace",
                    match="elements",
                    actions=(validate_action("fallback.rng"),),
                ),
            )
        )
        instance = '<root xmlns="urn:a"><child xmlns="urn:b"/></root>'
    else:
        action = SimpleAction(
            kind="validate",
            use_mode="root",
            schema=SchemaReference(uri="a.rng"),
            contexts=(
                SimpleContext(
                    path=ContextPath(
                        alternatives=(ContextPathAlternative(rooted=False, names=("root",)),)
                    ),
                    use_mode="missing",
                ),
            ),
        )
        script = hand_script(
            (
                SimpleRule(
                    kind="namespace",
                    match="elements",
                    namespace_uri="urn:a",
                    wild_card="*",
                    actions=(action,),
                ),
                SimpleRule(
                    kind="anyNamespace",
                    match="elements",
                    actions=(validate_action("fallback.rng"),),
                ),
            )
        )
        instance = '<root xmlns="urn:a"><child xmlns="urn:b"/></root>'
    with pytest.raises(NvdlScriptError) as caught:
        build(script, instance)
    assert caught.value.code == "nvdl-undefined-mode"


def test_multiple_result_actions_raise():
    location = IssueLocation(None, (PathStep(f"{{{NVDL_NS}}}attach", 2),))
    script = hand_script(
        (
            SimpleRule(
                kind="namespace",
                match="elements",
                namespace_uri="urn:a",
                wild_card="*",
                actions=(
                    SimpleAction(kind="attach", use_mode="root"),
                    SimpleAction(kind="attach", use_mode="root", location=location),
                ),
            ),
        )
    )
    with pytest.raises(NvdlScriptError) as caught:
        build(script, '<root xmlns="urn:a"/>')
    assert caught.value.code == "nvdl-multiple-result-actions"
    assert caught.value.location == location


@pytest.mark.parametrize("kind", ["bogus", "cancelNestedActions"])
def test_unknown_action_kind_raises(kind: str):
    script = hand_script(
        (
            SimpleRule(
                kind="namespace",
                match="elements",
                namespace_uri="urn:a",
                wild_card="*",
                actions=(SimpleAction(kind=kind, use_mode="root"),),
            ),
        )
    )
    with pytest.raises(NvdlScriptError) as caught:
        build(script, '<root xmlns="urn:a"/>')
    assert caught.value.code == "nvdl-invalid-script"


def test_empty_context_alternatives_fall_back_to_action_mode():
    action = SimpleAction(
        kind="validate",
        use_mode="root",
        schema=SchemaReference(uri="a.rng"),
        contexts=(SimpleContext(path=ContextPath(alternatives=()), use_mode="other"),),
    )
    script = SimpleNvdlScript(
        start_mode="root",
        modes={
            "root": SimpleMode(
                name="root",
                rules=(
                    SimpleRule(
                        kind="namespace",
                        match="elements",
                        namespace_uri="urn:a",
                        wild_card="*",
                        actions=(action,),
                    ),
                    SimpleRule(
                        kind="namespace",
                        match="elements",
                        namespace_uri="urn:b",
                        wild_card="*",
                        actions=(SimpleAction(kind="unwrap", use_mode="root"),),
                    ),
                ),
            ),
            "other": SimpleMode(
                name="other",
                rules=(
                    SimpleRule(
                        kind="namespace",
                        match="elements",
                        namespace_uri="urn:b",
                        wild_card="*",
                        actions=(SimpleAction(kind="attach", use_mode="other"),),
                    ),
                ),
            ),
        },
    )
    interpreted, sections = build(script, '<root xmlns="urn:a"><child xmlns="urn:b"/></root>')
    child = element_section(sections, "child", "root")
    interpretation = interpreted.interpretations[0]
    # No alternative matches, so the action's own useMode governs the child.
    assert interpretation.mode_for(child.section_id) == "root"
    assert interpreted.for_section(child.section_id)[0].kind == "unwrap"


# -- limits --------------------------------------------------------------------------------


BRANCH_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}">'
    '<namespace ns="urn:a"><validate schema="1.rng"/><validate schema="2.rng"/></namespace>'
    '<namespace ns="urn:b"><validate schema="3.rng"/><validate schema="4.rng"/></namespace>'
    "</rules>"
)
BRANCH_INSTANCE = '<root xmlns="urn:a"><child xmlns="urn:b"/></root>'


def test_max_interpretations_limit_and_boundary():
    with pytest.raises(NvdlLimitError) as caught:
        both(BRANCH_SCRIPT, BRANCH_INSTANCE, limits=NvdlLimits(max_interpretations=2))
    error = caught.value
    assert error.stage == "interpretations"
    assert error.budget == "max_interpretations"
    assert error.configured == 2
    # Charging at construction stops at the first crossing: limit + 1.
    assert error.observed == 3
    assert error.code == "nvdl-limit-exceeded"
    assert error.location is not None

    interpreted, _sections = both(
        BRANCH_SCRIPT, BRANCH_INSTANCE, limits=NvdlLimits(max_interpretations=4)
    )
    assert len(interpreted.interpretations) == 4
    assert [i.interpretation_id for i in interpreted.interpretations] == [
        "interpretation-0",
        "interpretation-1",
        "interpretation-2",
        "interpretation-3",
    ]


def test_max_interpretations_charges_at_first_crossing_with_many_actions():
    # A later section whose rule carries 100 validates must hit the budget
    # at the first crossing (observed == limit + 1), not after materialising
    # every partial the rule would fork.
    many = "".join('<validate schema="b.rng"/>' for _ in range(100))
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:a"><validate schema="a.rng"/><validate schema="a.rng"/></namespace>'
        f'<namespace ns="urn:b">{many}</namespace>'
        "</rules>"
    )
    instance = '<root xmlns="urn:a"><child xmlns="urn:b"/></root>'
    with pytest.raises(NvdlLimitError) as caught:
        both(script, instance, limits=NvdlLimits(max_interpretations=2))
    error = caught.value
    assert error.stage == "interpretations"
    assert error.budget == "max_interpretations"
    assert error.configured == 2
    assert error.observed == 3
    assert error.location is not None

    interpreted, _sections = both(script, instance, limits=NvdlLimits(max_interpretations=200))
    assert len(interpreted.interpretations) == 200


def test_max_interpretations_counts_attribute_branches():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        '<namespace ns="urn:q" match="attributes">'
        '<validate schema="q1.rng"/><validate schema="q2.rng"/>'
        "</namespace></rules>"
    )
    instance = '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1"/>'
    with pytest.raises(NvdlLimitError) as caught:
        both(script, instance, limits=NvdlLimits(max_interpretations=1))
    error = caught.value
    assert error.budget == "max_interpretations"
    assert error.configured == 1
    assert error.observed == 2

    interpreted, _sections = both(script, instance, limits=NvdlLimits(max_interpretations=2))
    assert len(interpreted.interpretations) == 2


# -- empty and rooted trees -----------------------------------------------------------------


def test_empty_sections_yield_one_empty_interpretation():
    script = simplified(
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:a"><validate schema="a.rng"/></namespace></rules>'
    )
    xdm = XdmDocument.parse(io.BytesIO(b"<root>hello</root>"))
    text_node = xdm.root_element.children[0]
    document = PipelineDocument(
        (text_node,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )
    sections = SectionBuilder(script, NvdlLimits()).build(document)
    assert sections.elements == ()
    interpreted = InterpretationBuilder(script, NvdlLimits()).build(sections)
    assert len(interpreted.interpretations) == 1
    interpretation = interpreted.interpretations[0]
    assert interpretation.interpretation_id == "interpretation-0"
    assert interpretation.assignments == ()
    assert dict(interpretation.element_modes) == {}
    assert interpreted.for_section("e:/missing#0") == ()


def test_element_rooted_tree_context_path():
    script = simplified(
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="plain">'
        '<context path="body" useMode="inbody"/>'
        "</validate></namespace></mode>"
        '<mode name="inbody"><namespace ns="urn:embed"><attach/></namespace></mode>'
        '<mode name="plain"><namespace ns="urn:embed"><unwrap/></namespace></mode>'
        "</rules>"
    )
    xdm = XdmDocument.parse(
        io.BytesIO(b'<html xmlns="urn:doc"><body><e:embed xmlns:e="urn:embed"/></body></html>')
    )
    document = PipelineDocument(
        (xdm.root_element,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )
    sections = SectionBuilder(script, NvdlLimits()).build(document)
    interpreted = InterpretationBuilder(script, NvdlLimits()).build(sections)
    embed = element_section(sections, "embed", "body")
    assert interpreted.interpretations[0].mode_for(embed.section_id) == "inbody"


# -- determinism, immutability, lookups -----------------------------------------------------


def test_rebuild_is_deterministic_and_builder_is_reusable(interpreted_sections):
    script = simplified(MEGA_SCRIPT)
    builder = InterpretationBuilder(script, NvdlLimits())
    first = builder.build(interpreted_sections)
    second = builder.build(interpreted_sections)
    assert projection(first) == projection(second)

    other_sections = SectionBuilder(script, NvdlLimits()).build(
        pipeline_document('<root xmlns="urn:root"/>')
    )
    reused = builder.build(other_sections)
    assert len(reused.interpretations) == 2
    assert all(
        assignment.section_id == other_sections.elements[0].section_id
        for interpretation in reused.interpretations
        for assignment in interpretation.assignments
    )


def test_values_are_frozen_and_lookups_immutable(interpreted, interpreted_sections):
    assignment = interpreted.interpretations[0].assignments[0]
    assert isinstance(assignment, ActionAssignment)
    with pytest.raises(dataclasses.FrozenInstanceError):
        assignment.section_id = "changed"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        interpreted.interpretations[0].interpretation_id = "changed"
    with pytest.raises(dataclasses.FrozenInstanceError):
        interpreted.interpretations = ()
    with pytest.raises(TypeError):
        interpreted.interpretations[0].element_modes["x"] = "root"

    modes = {"e:/root[1]#0": "root"}
    manual = Interpretation("interpretation-0", (), modes)
    modes["e:/root[1]#0"] = "changed"
    assert manual.element_modes["e:/root[1]#0"] == "root"
    assert isinstance(manual.element_modes, MappingProxyType)
    assert isinstance(interpreted, InterpretationSet)


def test_unknown_section_lookups_are_empty(interpreted, interpreted_sections):
    assert interpreted.for_section("e:/missing#0") == ()
    interpretation = interpreted.interpretations[0]
    assert interpretation.for_section("e:/missing#0") == ()
    assert interpretation.mode_for("e:/missing#0") is None
    assert interpretation.result_for("e:/missing#0") is None
