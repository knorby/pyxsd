"""Tests for NVDL candidate generation and clause 8.6 filtering (Task 6)."""

from __future__ import annotations

import dataclasses
import io

import pytest

from pyxsd.nvdl import NvdlLimitError, NvdlLimits, NvdlScriptError
from pyxsd.nvdl.candidates import CandidateBuilder, CandidateKind, CandidateSet, NvdlCandidate
from pyxsd.nvdl.interpretations import (
    ActionAssignment,
    Interpretation,
    InterpretationBuilder,
    InterpretationSet,
)
from pyxsd.nvdl.model import (
    SchemaReference,
    SimpleAction,
    SimpleMode,
    SimpleNvdlScript,
    SimpleRule,
)
from pyxsd.nvdl.parser import parse_script
from pyxsd.nvdl.sections import ElementSection, SectionBuilder, SectionSet
from pyxsd.nvdl.simplify import simplify_script
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.xdm.nodes import NodeKind, XdmDocument

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"


def simplified(text: str) -> SimpleNvdlScript:
    return simplify_script(parse_script(io.BytesIO(text.encode())))


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def build_all(
    script_text: str, xml: str, *, limits: NvdlLimits | None = None
) -> tuple[CandidateSet, SectionSet, InterpretationSet]:
    effective = limits if limits is not None else NvdlLimits()
    script = simplified(script_text)
    document = pipeline_document(xml)
    sections = SectionBuilder(script, effective).build(document)
    interpreted = InterpretationBuilder(script, effective).build(sections)
    candidates = CandidateBuilder(effective).build(sections, interpreted)
    return candidates, sections, interpreted


def build_with_script(
    script: SimpleNvdlScript, xml: str, *, limits: NvdlLimits | None = None
) -> tuple[CandidateSet, SectionSet, InterpretationSet]:
    effective = limits if limits is not None else NvdlLimits()
    sections = SectionBuilder(script, effective).build(pipeline_document(xml))
    interpreted = InterpretationBuilder(script, effective).build(sections)
    candidates = CandidateBuilder(effective).build(sections, interpreted)
    return candidates, sections, interpreted


def element_section(sections: SectionSet, local: str) -> ElementSection:
    matches = [s for s in sections.elements if s.root.local_name == local]
    assert len(matches) == 1
    return matches[0]


def candidates_for_local(
    candidates: CandidateSet, sections: SectionSet, local: str
) -> list[NvdlCandidate]:
    section = element_section(sections, local)
    return [c for c in candidates if c.section_id == section.section_id]


def descendant_names(candidate: NvdlCandidate) -> list[str | None]:
    return [node.local_name for node in candidate.root.descendants if node.kind is NodeKind.ELEMENT]


def hand_assignment(
    section_id: str,
    section_kind: str,
    action_id: str,
    *,
    kind: str,
    mode: str = "inner",
    schema_uri: str | None = None,
) -> ActionAssignment:
    action = SimpleAction(
        kind=kind,
        use_mode=mode,
        schema=SchemaReference(uri=schema_uri) if schema_uri is not None else None,
    )
    return ActionAssignment(
        assignment_id=f"{section_id}|{mode}|{action_id}",
        section_id=section_id,
        section_kind=section_kind,
        mode=mode,
        action_id=action_id,
        action=action,
    )


# -- clause 8.6 filtering ----------------------------------------------------------------


def test_only_maximal_descendant_candidates_remain():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed">'
        '<validate schema="e.rng"/><attach/></namespace></mode>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed"><e:leaf/></e:embed></doc>'
    candidates, sections, interpreted = build_all(script, instance)
    assert len(interpreted) == 2

    doc_candidates = candidates_for_local(candidates, sections, "doc")
    # The validate branch produces an empty bubble (0 descendants) and the
    # attach branch produces embed+leaf (2); only the maximal candidate
    # for this (section, action) survives filtering.
    assert len(doc_candidates) == 1
    assert doc_candidates[0].descendant_element_count == 2
    assert [doc_candidates[0].root.local_name, *descendant_names(doc_candidates[0])] == [
        "doc",
        "embed",
        "leaf",
    ]
    embed_candidates = candidates_for_local(candidates, sections, "embed")
    assert len(embed_candidates) == 1
    assert descendant_names(embed_candidates[0]) == ["leaf"]


def test_exact_duplicates_collapse():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner">'
        '<namespace ns="urn:embed"><attach/></namespace>'
        '<namespace ns="urn:other">'
        '<validate schema="o1.rng"/><validate schema="o2.rng"/></namespace>'
        "</mode></rules>"
    )
    instance = (
        '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed"/><o:other xmlns:o="urn:other"/></doc>'
    )
    candidates, sections, interpreted = build_all(script, instance)
    assert len(interpreted) == 2

    doc_candidates = candidates_for_local(candidates, sections, "doc")
    assert len(doc_candidates) == 1
    assert descendant_names(doc_candidates[0]) == ["embed"]
    other_candidates = candidates_for_local(candidates, sections, "other")
    assert len(other_candidates) == 2
    assert len({c.action_id for c in other_candidates}) == 2
    assert len(candidates) == 3


def _attach_and_placeholder_branches() -> tuple[Interpretation, Interpretation, SectionSet]:
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed"><attach/></namespace></mode>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed"/></doc>'
    script_value = simplified(script)
    sections = SectionBuilder(script_value, NvdlLimits()).build(pipeline_document(instance))
    interpreted = InterpretationBuilder(script_value, NvdlLimits()).build(sections)
    doc_assignment = interpreted.interpretations[0].assignments[0]
    embed_section = element_section(sections, "embed")
    attach = hand_assignment(
        embed_section.section_id,
        "element",
        "inner/rule1/attach-1",
        kind="attach",
        mode="inner",
    )
    placeholder = hand_assignment(
        embed_section.section_id,
        "element",
        "inner/rule1/attachPlaceholder-1",
        kind="attachPlaceholder",
        mode="inner",
    )
    branch_attach = Interpretation("interpretation-0", (doc_assignment, attach), {"x": "root"})
    branch_placeholder = Interpretation(
        "interpretation-1", (doc_assignment, placeholder), {"x": "root"}
    )
    return branch_attach, branch_placeholder, sections


def test_equal_sized_distinct_candidates_both_remain_in_branch_order():
    branch_attach, branch_placeholder, sections = _attach_and_placeholder_branches()
    interpreted = InterpretationSet((branch_attach, branch_placeholder))
    candidates = CandidateBuilder(NvdlLimits()).build(sections, interpreted)

    doc_section = element_section(sections, "doc")
    doc_candidates = [c for c in candidates if c.section_id == doc_section.section_id]
    assert len(doc_candidates) == 2
    # Both have one descendant element, but the structures differ.
    assert [c.descendant_element_count for c in doc_candidates] == [1, 1]
    assert descendant_names(doc_candidates[0]) == ["embed"]
    assert descendant_names(doc_candidates[1]) == ["placeholder"]
    assert doc_candidates[0].candidate_id != doc_candidates[1].candidate_id
    assert doc_candidates[0].structural_digest != doc_candidates[1].structural_digest
    assert [c.interpretation_id for c in doc_candidates] == [
        "interpretation-0",
        "interpretation-1",
    ]

    reversed_candidates = CandidateBuilder(NvdlLimits()).build(
        sections, InterpretationSet((branch_placeholder, branch_attach))
    )
    reversed_doc = [c for c in reversed_candidates if c.section_id == doc_section.section_id]
    assert descendant_names(reversed_doc[0]) == ["placeholder"]
    assert descendant_names(reversed_doc[1]) == ["embed"]


def test_candidates_are_generated_per_branch_not_from_duty_union():
    branch_attach, branch_placeholder, sections = _attach_and_placeholder_branches()
    interpreted = InterpretationSet((branch_attach, branch_placeholder))
    doc_section = element_section(sections, "doc")
    # The union view reports one doc duty, yet the two branches recombine
    # the same (section, validate action) differently.
    assert len(interpreted.for_section(doc_section.section_id)) == 1
    candidates = CandidateBuilder(NvdlLimits()).build(sections, interpreted)
    doc_candidates = [c for c in candidates if c.section_id == doc_section.section_id]
    assert len(doc_candidates) == 2
    assert {c.action_id for c in doc_candidates} == {doc_candidates[0].action_id}


def test_attribute_candidates_are_not_size_filtered():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        '<namespace ns="urn:q" match="attributes">'
        '<validate schema="q1.rng"/><validate schema="q2.rng"/></namespace>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1"/>'
    candidates, _sections, interpreted = build_all(script, instance)
    assert len(interpreted) == 2

    attribute_candidates = [c for c in candidates if c.kind is CandidateKind.ATTRIBUTE]
    assert len(attribute_candidates) == 2
    assert len({c.action_id for c in attribute_candidates}) == 2
    assert all(c.descendant_element_count == 0 for c in attribute_candidates)
    assert all(c.root.local_name == "virtualElement" for c in attribute_candidates)
    # The identical element candidate generated in both branches collapses.
    assert len(candidates) == 3


# -- ordering -----------------------------------------------------------------------------


def test_final_order_follows_section_document_order_not_storage_order():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner">'
        '<namespace ns="urn:embed"><validate schema="e.rng"/></namespace>'
        '<namespace ns="urn:q" match="attributes"><validate schema="q.rng"/></namespace>'
        "</mode></rules>"
    )
    instance = (
        '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1"><e:embed xmlns:e="urn:embed"/></doc>'
    )
    candidates, sections, _interpreted = build_all(script, instance)
    q_section = next(s for s in sections.attributes if s.namespace_uri == "urn:q")
    expected = [
        element_section(sections, "doc").section_id,
        q_section.section_id,
        element_section(sections, "embed").section_id,
    ]
    assert [c.section_id for c in candidates] == expected
    assert [c.kind for c in candidates] == [
        CandidateKind.ELEMENT,
        CandidateKind.ATTRIBUTE,
        CandidateKind.ELEMENT,
    ]


def test_action_order_within_a_section():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc">'
        '<validate schema="d1.rng"/><validate schema="d2.rng"/></namespace>'
        "</rules>"
    )
    candidates, sections, _interpreted = build_all(script, '<doc xmlns="urn:doc"/>')
    doc_candidates = candidates_for_local(candidates, sections, "doc")
    assert [c.action_id for c in doc_candidates] == [
        "#implicit/rule1/validate-1",
        "#implicit/rule1/validate-2",
    ]


# -- limits ---------------------------------------------------------------------------------


def test_max_candidates_limit_and_boundary():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc">'
        '<validate schema="d1.rng"/><validate schema="d2.rng"/></namespace>'
        "</rules>"
    )
    with pytest.raises(NvdlLimitError) as caught:
        build_all(script, '<doc xmlns="urn:doc"/>', limits=NvdlLimits(max_candidates=1))
    error = caught.value
    assert error.stage == "candidates"
    assert error.budget == "max_candidates"
    assert error.configured == 1
    assert error.observed == 2
    assert error.code == "nvdl-limit-exceeded"
    assert error.location is not None

    candidates, _s, _i = build_all(
        script, '<doc xmlns="urn:doc"/>', limits=NvdlLimits(max_candidates=2)
    )
    assert len(candidates) == 2


def test_max_candidate_elements_is_cumulative_before_filtering():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed">'
        '<validate schema="e.rng"/><attach/></namespace></mode>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed"><e:leaf/></e:embed></doc>'
    # Generated elements: doc branches use 1 and 3, the embed branch uses 2,
    # for a cumulative total of 6 even though filtering keeps fewer.
    with pytest.raises(NvdlLimitError) as caught:
        build_all(script, instance, limits=NvdlLimits(max_candidate_elements=5))
    error = caught.value
    assert error.budget == "max_candidate_elements"
    assert error.configured == 5
    assert error.observed == 6

    candidates, _s, _i = build_all(script, instance, limits=NvdlLimits(max_candidate_elements=6))
    assert len(candidates) == 2


# -- values, identity, and lookups ------------------------------------------------------------


def test_candidate_values_are_frozen_and_maps_immutable():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        "</rules>"
    )
    candidates, _sections, _interpreted = build_all(script, '<doc xmlns="urn:doc"/>')
    candidate = candidates.candidates[0]
    assert isinstance(candidate, NvdlCandidate)
    with pytest.raises(dataclasses.FrozenInstanceError):
        candidate.candidate_id = "changed"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        candidates.candidates = ()  # type: ignore[misc]
    with pytest.raises(TypeError):
        candidate.source_map[candidate.root.node_id] = ()  # type: ignore[index]
    with pytest.raises(TypeError):
        candidate.structural_paths[candidate.root.node_id] = ()  # type: ignore[index]
    with pytest.raises(TypeError):
        candidate.origin_map[candidate.root.node_id] = ("changed", "changed")  # type: ignore[index]
    assert candidate.source_for(-1) == ()
    assert candidate.structural_path_for(-1) == ()
    assert candidate.origin_for(candidate.root.node_id) == (
        candidate.section_id,
        candidate.action_id,
    )
    assert candidate.origin_for(candidate.document.node_id) is None
    assert candidate.origin_for(-1) is None
    for namespace_node in candidate.root.namespace_nodes:
        assert candidate.origin_for(namespace_node.node_id) is None
    assert CandidateKind.ELEMENT.value == "element"
    assert CandidateKind.ATTRIBUTE.value == "attribute"


def test_candidate_set_lookups():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        "</rules>"
    )
    candidates, _sections, _interpreted = build_all(script, '<doc xmlns="urn:doc"/>')
    candidate = candidates.candidates[0]
    assert list(candidates) == [candidate]
    assert candidates.for_section(candidate.section_id) == (candidate,)
    assert candidates.for_action(candidate.action_id) == (candidate,)
    assert candidates.for_section("e:/missing#0") == ()
    assert candidates.for_action("missing/action-1") == ()


def test_schema_identity_is_deterministic_and_schema_sensitive():
    def one(uri: str) -> NvdlCandidate:
        script = (
            f'<rules xmlns="{NVDL_NS}">'
            f'<namespace ns="urn:doc"><validate schema="{uri}"/></namespace>'
            "</rules>"
        )
        candidates, _s, _i = build_all(script, '<doc xmlns="urn:doc"/>')
        return candidates.candidates[0]

    first = one("a.rng")
    second = one("a.rng")
    other = one("b.rng")
    assert first.schema_reference_identity
    assert first.schema_reference_identity == second.schema_reference_identity
    assert first.schema_reference_identity != other.schema_reference_identity
    assert first.candidate_id == second.candidate_id
    assert first.structural_digest == second.structural_digest
    assert not hasattr(first, "compiled_schema")


def test_validate_action_without_schema_has_empty_identity():
    action = SimpleAction(kind="validate", use_mode="root")
    script = SimpleNvdlScript(
        start_mode="root",
        modes={
            "root": SimpleMode(
                name="root",
                rules=(
                    SimpleRule(
                        kind="namespace",
                        match="elements",
                        namespace_uri="urn:doc",
                        wild_card="*",
                        actions=(action,),
                    ),
                ),
            )
        },
    )
    candidates, _sections, _interpreted = build_with_script(script, '<doc xmlns="urn:doc"/>')
    assert len(candidates) == 1
    assert candidates.candidates[0].schema_reference_identity == ""


def test_rebuild_is_deterministic():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        "</rules>"
    )
    first, _s1, _i1 = build_all(script, '<doc xmlns="urn:doc"><child/></doc>')
    second, _s2, _i2 = build_all(script, '<doc xmlns="urn:doc"><child/></doc>')
    assert [c.candidate_id for c in first] == [c.candidate_id for c in second]
    assert [c.structural_digest for c in first] == [c.structural_digest for c in second]


def test_structural_paths_identify_every_candidate_node():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc" a="1">text<child x="2">tail</child></doc>'
    candidates, _sections, _interpreted = build_all(script, instance)
    candidate = candidates.candidates[0]
    root = candidate.root
    assert candidate.structural_path_for(root.node_id) == ()
    assert candidate.structural_path_for(candidate.document.node_id) == ()
    child = next(node for node in root.descendants if node.local_name == "child")
    assert candidate.structural_path_for(child.node_id) == (("element", "{urn:doc}child", 0),)
    attribute = root.attribute("a")
    assert attribute is not None
    assert candidate.structural_path_for(attribute.node_id) == (("attribute", "a"),)
    for node in root.namespace_nodes:
        assert candidate.structural_path_for(node.node_id)[-1][0] == "namespace"


# -- defensive branches -------------------------------------------------------------------------


def test_missing_assignment_raises_structured_error():
    _branch_attach, _branch_placeholder, sections = _attach_and_placeholder_branches()
    doc_section = element_section(sections, "doc")
    doc_assignment = hand_assignment(
        doc_section.section_id,
        "element",
        "root/rule1/validate-1",
        kind="validate",
        mode="root",
        schema_uri="d.rng",
    )
    incomplete = Interpretation("interpretation-0", (doc_assignment,), {})
    with pytest.raises(NvdlScriptError) as caught:
        CandidateBuilder(NvdlLimits()).build(sections, InterpretationSet((incomplete,)))
    assert caught.value.code == "nvdl-missing-assignment"


def test_unknown_action_kind_raises_structured_error():
    _branch_attach, _branch_placeholder, sections = _attach_and_placeholder_branches()
    doc_section = element_section(sections, "doc")
    embed_section = element_section(sections, "embed")
    doc_assignment = hand_assignment(
        doc_section.section_id,
        "element",
        "root/rule1/validate-1",
        kind="validate",
        mode="root",
        schema_uri="d.rng",
    )
    bogus = hand_assignment(
        embed_section.section_id, "element", "inner/rule1/bogus-1", kind="bogus", mode="inner"
    )
    branch = Interpretation("interpretation-0", (doc_assignment, bogus), {})
    with pytest.raises(NvdlScriptError) as caught:
        CandidateBuilder(NvdlLimits()).build(sections, InterpretationSet((branch,)))
    assert caught.value.code == "nvdl-invalid-script"
