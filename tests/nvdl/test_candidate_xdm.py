"""Tests for NVDL candidate XDM reconstruction (Task 6)."""

from __future__ import annotations

import io
from typing import cast

import pytest

from pyxsd.namespaces import XML_NS, NamespaceBindings
from pyxsd.nvdl import NvdlLimitError, NvdlLimits, NvdlScriptError, parse_script
from pyxsd.nvdl.candidates import CandidateBuilder, CandidateKind, CandidateSet, NvdlCandidate
from pyxsd.nvdl.interpretations import InterpretationBuilder, InterpretationSet
from pyxsd.nvdl.model import SimpleNvdlScript
from pyxsd.nvdl.sections import ElementSection, SectionBuilder, SectionSet
from pyxsd.nvdl.simplify import simplify_script
from pyxsd.nvdl.xdm import CandidateXdmFactory
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xslt.serialization import Serializer

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
INSTANCE_NS = "http://purl.oclc.org/dsdl/nvdl/ns/instance/1.0"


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
) -> tuple[CandidateSet, SectionSet, InterpretationSet, PipelineDocument]:
    effective = limits if limits is not None else NvdlLimits()
    script = simplified(script_text)
    document = pipeline_document(xml)
    sections = SectionBuilder(script, effective).build(document)
    interpreted = InterpretationBuilder(script, effective).build(sections)
    candidates = CandidateBuilder(effective).build(sections, interpreted)
    return candidates, sections, interpreted, document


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


def child_shape(node: XdmNode) -> list[tuple[str, str | None]]:
    return [
        (
            child.kind.value,
            child.local_name if child.kind is NodeKind.ELEMENT else child.string_value,
        )
        for child in node.children
    ]


def original_element(document: PipelineDocument, local: str) -> XdmNode:
    tree = document.tree
    assert tree is not None
    matches = [
        node
        for node in (tree, *tree.descendants)
        if node.kind is NodeKind.ELEMENT and node.local_name == local
    ]
    assert len(matches) == 1
    return matches[0]


# -- attach / validate bubbling -------------------------------------------------


def test_attach_restores_child_section_with_default_attributes():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed"><attach/></namespace></mode>'
        "</rules>"
    )
    instance = (
        '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed">'
        '<e:leaf plain="1">text</e:leaf></e:embed></doc>'
    )
    candidates, sections, _interpreted, document = build_all(script, instance)

    assert len(candidates) == 1
    candidate = candidates.candidates[0]
    assert candidate.kind is CandidateKind.ELEMENT
    assert [candidate.root.local_name, *descendant_names(candidate)] == [
        "doc",
        "embed",
        "leaf",
    ]
    assert candidate.descendant_element_count == 2
    leaf = original_element(document, "leaf")
    copied_leaf = next(node for node in candidate.root.descendants if node.local_name == "leaf")
    assert candidate.source_for(copied_leaf.node_id) == (leaf.node_id,)
    # The plain attribute section falls back to the default attach rule.
    assert [(a.name, a.string_value) for a in copied_leaf.attributes] == [("plain", "1")]
    doc_section = element_section(sections, "doc")
    assert candidate.section_id == doc_section.section_id
    assert candidate.source_for(candidate.root.node_id) == (
        original_element(document, "doc").node_id,
    )


def test_validate_child_contributes_nothing_to_parent_candidate():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed">'
        '<validate schema="e.rng"/></namespace></mode>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed"><e:leaf/></e:embed></doc>'
    candidates, sections, _interpreted, _document = build_all(script, instance)

    doc_candidates = candidates_for_local(candidates, sections, "doc")
    embed_candidates = candidates_for_local(candidates, sections, "embed")
    assert len(doc_candidates) == 1
    assert descendant_names(doc_candidates[0]) == []
    assert doc_candidates[0].descendant_element_count == 0
    # The child is validated on its own branch candidate instead.
    assert len(embed_candidates) == 1
    assert descendant_names(embed_candidates[0]) == ["leaf"]


def test_unwrap_bubbles_only_child_section_content():
    # Clause 8.5 case 4: an unwrap bubbles its child sections only; the
    # unwrapped section's own elements and text are dropped.
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner">'
        '<namespace ns="urn:wrap"><unwrap/></namespace>'
        '<namespace ns="urn:embed"><attach/></namespace>'
        "</mode></rules>"
    )
    instance = (
        '<doc xmlns="urn:doc"><w:wrap xmlns:w="urn:wrap">droptext'
        "<w:inner>innertext</w:inner>"
        '<e:embed xmlns:e="urn:embed">keep</e:embed></w:wrap></doc>'
    )
    candidates, sections, _interpreted, _document = build_all(script, instance)

    doc_candidates = candidates_for_local(candidates, sections, "doc")
    assert len(doc_candidates) == 1
    candidate = doc_candidates[0]
    assert descendant_names(candidate) == ["embed"]
    assert candidate.root.string_value == "keep"


def test_nested_unwrap_bubbles_through_intermediate_sections():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner">'
        '<namespace ns="urn:wrap"><unwrap/></namespace>'
        '<namespace ns="urn:other"><unwrap/></namespace>'
        '<namespace ns="urn:embed"><attach/></namespace>'
        "</mode></rules>"
    )
    instance = (
        '<doc xmlns="urn:doc"><w:outer xmlns:w="urn:wrap">'
        '<v:middle xmlns:v="urn:other">'
        '<e:embed xmlns:e="urn:embed"/></v:middle></w:outer></doc>'
    )
    # Both wrapper sections unwrap, so the doc candidate receives only the
    # innermost attached section; neither wrapper is itself validated.
    candidates, sections, _interpreted, _document = build_all(script, instance)
    doc_candidates = candidates_for_local(candidates, sections, "doc")
    assert len(candidates) == 1
    assert descendant_names(doc_candidates[0]) == ["embed"]


# -- placeholders -----------------------------------------------------------------


def test_attach_placeholder_has_exact_metadata_and_empty_source():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed">'
        "<attachPlaceholder/></namespace></mode></rules>"
    )
    instance = '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed" a="1">x</e:embed></doc>'
    candidates, sections, _interpreted, document = build_all(script, instance)

    assert len(candidates) == 1
    candidate = candidates.candidates[0]
    assert descendant_names(candidate) == ["placeholder"]
    placeholder = candidate.root.children[0]
    assert placeholder.kind is NodeKind.ELEMENT
    assert placeholder.name == f"{{{INSTANCE_NS}}}placeholder"
    assert placeholder.namespace_uri == INSTANCE_NS
    assert placeholder.local_name == "placeholder"
    assert placeholder.children == ()
    assert [
        (a.name, a.string_value, a.namespace_uri, a.prefix) for a in placeholder.attributes
    ] == [
        ("ns", "urn:embed", None, ""),
        ("localName", "embed", None, ""),
    ]
    assert candidate.source_for(placeholder.node_id) == ()
    assert all(candidate.source_for(a.node_id) == () for a in placeholder.attributes)
    # Provenance still names the detached section through its placeholder
    # metadata, even though the placeholder's direct source tuple is empty.
    embed_section = element_section(sections, "embed")
    assert embed_section.root.node_id == original_element(document, "embed").node_id


def test_placeholder_for_no_namespace_section_uses_empty_ns():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns=""><attachPlaceholder/></namespace></mode>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc"><embed xmlns=""/></doc>'
    candidates, _sections, _interpreted, _document = build_all(script, instance)
    candidate = candidates.candidates[0]
    placeholder = candidate.root.children[0]
    assert [(a.name, a.string_value) for a in placeholder.attributes] == [
        ("ns", ""),
        ("localName", "embed"),
    ]


# -- attributes -------------------------------------------------------------------


def test_attached_attributes_fill_slots_and_other_attributes_form_virtual_candidate():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        '<namespace ns="urn:q" match="attributes"><attach/></namespace>'
        '<namespace ns="" match="attributes"><validate schema="p.rng"/></namespace>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1" plain="2">x</doc>'
    candidates, sections, _interpreted, document = build_all(script, instance)

    doc_candidates = candidates_for_local(candidates, sections, "doc")
    assert len(doc_candidates) == 1
    root = doc_candidates[0].root
    assert [(a.name, a.string_value) for a in root.attributes] == [("{urn:q}attr", "1")]
    plain = next(a for a in original_element(document, "doc").attributes if a.name == "plain")
    q_attr = next(
        a for a in original_element(document, "doc").attributes if a.name == "{urn:q}attr"
    )
    assert doc_candidates[0].source_for(root.attributes[0].node_id) == (q_attr.node_id,)

    attribute_candidates = [c for c in candidates if c.kind is CandidateKind.ATTRIBUTE]
    assert len(attribute_candidates) == 1
    virtual = attribute_candidates[0]
    assert virtual.root.name == f"{{{INSTANCE_NS}}}virtualElement"
    assert virtual.root.children == ()
    assert [(a.name, a.string_value) for a in virtual.root.attributes] == [("plain", "2")]
    assert virtual.source_for(virtual.root.node_id) == ()
    assert virtual.source_for(virtual.root.attributes[0].node_id) == (plain.node_id,)
    assert virtual.descendant_element_count == 0


def test_attribute_candidate_carries_namespaced_attributes_and_owner_context():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        '<namespace ns="urn:q" match="attributes"><validate schema="q.rng"/></namespace>'
        '<namespace ns="" match="attributes"><attach/></namespace>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1" plain="2"/>'
    candidates, sections, _interpreted, _document = build_all(script, instance)

    attribute_candidates = [c for c in candidates if c.kind is CandidateKind.ATTRIBUTE]
    assert len(attribute_candidates) == 1
    candidate = attribute_candidates[0]
    root = candidate.root
    assert root.namespace_uri == INSTANCE_NS
    assert root.local_name == "virtualElement"
    assert [(a.name, a.prefix, a.string_value) for a in root.attributes] == [
        ("{urn:q}attr", "q", "1")
    ]
    scope = root.in_scope_namespaces
    assert scope["q"] == "urn:q"
    assert scope[""] == "urn:doc"
    assert scope["xml"] == XML_NS
    # The plain attributes attach to the element candidate instead.
    doc_candidates = candidates_for_local(candidates, sections, "doc")
    assert [a.name for a in doc_candidates[0].root.attributes] == ["plain"]


# -- QName namespace context --------------------------------------------------------


def test_qname_context_survives_detachment_and_recombination():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed">'
        '<validate schema="e.rng"/></namespace></mode>'
        "</rules>"
    )
    instance = (
        '<html xmlns="urn:doc" xmlns:qty="urn:qualified-types"><body>'
        '<e:embed xmlns:e="urn:embed" type="qty:Thing">'
        '<e:copied kind="qty:Thing">x</e:copied></e:embed></body></html>'
    )
    candidates, sections, _interpreted, document = build_all(script, instance)

    embed_candidates = candidates_for_local(candidates, sections, "embed")
    assert len(embed_candidates) == 1
    candidate = embed_candidates[0]
    root = candidate.root
    assert root.local_name == "embed"
    assert root.in_scope_namespaces["qty"] == "urn:qualified-types"
    assert root.in_scope_namespaces["xml"] == XML_NS
    bindings = NamespaceBindings.from_mapping(root.in_scope_namespaces)
    assert bindings.resolve_qname("qty:Thing") == "{urn:qualified-types}Thing"
    assert candidate.source_for(root.node_id) == (original_element(document, "embed").node_id,)
    copied = next(
        node
        for node in root.descendants
        if node.kind is NodeKind.ELEMENT and node.local_name == "copied"
    )
    assert candidate.source_for(copied.node_id) == (original_element(document, "copied").node_id,)
    assert [(a.name, a.string_value) for a in copied.attributes] == [("kind", "qty:Thing")]


def test_qname_binding_value_change_changes_structural_digest():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        "</rules>"
    )
    template = '<doc xmlns="urn:doc" xmlns:qty="{}" type="qty:Thing"/>'
    identities = []
    for uri in ("urn:qualified-types", "urn:other-types"):
        candidates, _sections, _interpreted, _document = build_all(script, template.format(uri))
        assert len(candidates) == 1
        identities.append(
            (candidates.candidates[0].candidate_id, candidates.candidates[0].structural_digest)
        )
    assert identities[0] != identities[1]


# -- text, comments, and PIs ---------------------------------------------------------


def test_text_ordering_and_multiple_slots_preserved():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed"><attach/></namespace></mode>'
        "</rules>"
    )
    instance = (
        '<doc xmlns="urn:doc">before<e:one xmlns:e="urn:embed">first</e:one>'
        'middle<e:two xmlns:e="urn:embed"/>after</doc>'
    )
    candidates, sections, _interpreted, _document = build_all(script, instance)
    doc_candidates = candidates_for_local(candidates, sections, "doc")
    assert len(doc_candidates) == 1
    assert child_shape(doc_candidates[0].root) == [
        ("text", "before"),
        ("element", "one"),
        ("text", "middle"),
        ("element", "two"),
        ("text", "after"),
    ]


def test_adjacent_text_merges_when_bubble_is_empty():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed">'
        '<validate schema="e.rng"/></namespace></mode>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc">before<e:embed xmlns:e="urn:embed">mid</e:embed>after</doc>'
    candidates, sections, _interpreted, document = build_all(script, instance)
    doc_candidates = candidates_for_local(candidates, sections, "doc")
    assert len(doc_candidates) == 1
    candidate = doc_candidates[0]
    assert child_shape(candidate.root) == [("text", "beforeafter")]
    merged = candidate.root.children[0]
    texts = [
        node for node in original_element(document, "doc").children if node.kind is NodeKind.TEXT
    ]
    assert candidate.source_for(merged.node_id) == tuple(node.node_id for node in texts)


def test_comments_and_pis_are_excluded_and_not_counted():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc">text<!--c--><?pi data?><child>more<!--inner--></child></doc>'
    candidates, _sections, _interpreted, document = build_all(script, instance)
    assert len(candidates) == 1
    candidate = candidates.candidates[0]
    kinds = [node.kind for node in (candidate.root, *candidate.root.descendants)]
    assert NodeKind.COMMENT not in kinds
    assert NodeKind.PROCESSING_INSTRUCTION not in kinds
    assert candidate.descendant_element_count == 1
    assert candidate.root.string_value == "textmore"
    doc = original_element(document, "doc")
    excluded_ids = {
        node.node_id
        for node in (doc, *doc.descendants)
        if node.kind in (NodeKind.COMMENT, NodeKind.PROCESSING_INSTRUCTION)
    }
    mapped_ids = {source for values in candidate.source_map.values() for source in values}
    assert excluded_ids
    assert not excluded_ids & mapped_ids


# -- empty inputs ---------------------------------------------------------------------


def test_empty_element_section_produces_childless_candidate():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:doc"><validate schema="d.rng"/></namespace>'
        "</rules>"
    )
    candidates, _sections, _interpreted, _document = build_all(script, '<doc xmlns="urn:doc"/>')
    assert len(candidates) == 1
    candidate = candidates.candidates[0]
    assert candidate.root.children == ()
    assert candidate.descendant_element_count == 0


def test_empty_sections_yield_no_candidates():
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
    interpreted = InterpretationBuilder(script, NvdlLimits()).build(sections)
    candidates = CandidateBuilder(NvdlLimits()).build(sections, interpreted)
    assert len(candidates) == 0
    assert candidates.candidates == ()


# -- immutability and Task 4 mutations --------------------------------------------------


def _fingerprint(tree: XdmNode) -> list[tuple]:
    rows = []
    for node in (tree, *tree.descendants):
        rows.append(
            (
                node.node_id,
                node.kind.value,
                node.name,
                node.parent.node_id if node.parent is not None else None,
                tuple(child.node_id for child in node.children),
                tuple(attr.node_id for attr in node.attributes),
                tuple(ns.node_id for ns in node.namespace_nodes),
                node.string_value,
            )
        )
    return rows


def test_candidate_build_never_mutates_original_document():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed"><attach/></namespace></mode>'
        "</rules>"
    )
    instance = (
        '<doc xmlns="urn:doc" xmlns:q="urn:q" q:attr="1">'
        '<e:embed xmlns:e="urn:embed">text</e:embed></doc>'
    )
    document = pipeline_document(instance)
    tree = document.tree
    assert tree is not None
    xdm_tree = cast(XdmDocument, tree)
    before_fingerprint = _fingerprint(xdm_tree)
    before_ids = [id(node) for node in (xdm_tree, *xdm_tree.descendants)]
    before_serialized = Serializer.serialize((xdm_tree,))
    script_value = simplified(script)
    sections = SectionBuilder(script_value, NvdlLimits()).build(document)
    interpreted = InterpretationBuilder(script_value, NvdlLimits()).build(sections)
    candidates = CandidateBuilder(NvdlLimits()).build(sections, interpreted)

    assert candidates.candidates
    assert document.tree is tree
    assert _fingerprint(xdm_tree) == before_fingerprint
    assert [id(node) for node in (xdm_tree, *xdm_tree.descendants)] == before_ids
    assert Serializer.serialize((xdm_tree,)) == before_serialized
    candidate = candidates.candidates[0]
    assert candidate.root is not xdm_tree.root_element
    assert candidate.document is not xdm_tree
    assert candidate.root.document is candidate.document


def test_namespace_boundary_change_changes_candidate_inputs():
    script = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:a"><validate schema="a.rng"/></namespace>'
        "</rules>"
    )
    same_ns, _s1, _i1, same_doc = build_all(
        script, '<root xmlns="urn:a"><child>text</child></root>'
    )
    other_ns, _s2, _i2, other_doc = build_all(
        script, '<root xmlns="urn:a"><child xmlns="urn:b">text</child></root>'
    )

    def shape(cset: CandidateSet) -> list[tuple[str | None, int]]:
        return [
            (c.root.local_name, c.descendant_element_count)
            for c in sorted(cset.candidates, key=lambda c: c.candidate_id)
        ]

    assert shape(same_ns) == [("root", 1)]
    assert sorted(shape(other_ns)) == [("child", 0), ("root", 0)]
    assert {c.candidate_id for c in same_ns} != {c.candidate_id for c in other_ns}
    for document in (same_doc, other_doc):
        tree = cast(XdmDocument, document.tree)
        assert tree.root_element is not None
    assert Serializer.serialize((cast(XdmDocument, same_doc.tree),)).endswith(
        "<child>text</child></root>"
    )


def test_trigger_change_changes_candidate_inputs():
    instance = '<root xmlns="urn:t"><item><p/></item></root>'
    base = (
        f'<rules xmlns="{NVDL_NS}">'
        '<namespace ns="urn:t"><validate schema="t.rng"/></namespace></rules>'
    )
    triggered = (
        f'<rules xmlns="{NVDL_NS}"><trigger ns="urn:t" nameList="item"/>'
        '<namespace ns="urn:t"><validate schema="t.rng"/></namespace></rules>'
    )
    plain, plain_sections, _i1, _d1 = build_all(base, instance)
    split, split_sections, _i2, _d2 = build_all(triggered, instance)

    assert [s.root.local_name for s in plain_sections.elements] == ["root"]
    assert [s.root.local_name for s in split_sections.elements] == ["root", "item"]
    assert [(c.root.local_name, c.descendant_element_count) for c in plain.candidates] == [
        ("root", 2)
    ]
    assert {(c.root.local_name, c.descendant_element_count) for c in split.candidates} == {
        ("root", 0),
        ("item", 1),
    }
    assert {c.candidate_id for c in plain} != {c.candidate_id for c in split}


def test_cumulative_candidate_element_limit_is_enforced():
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="root">'
        '<mode name="root"><namespace ns="urn:doc">'
        '<validate schema="d.rng" useMode="inner"/></namespace></mode>'
        '<mode name="inner"><namespace ns="urn:embed">'
        '<validate schema="e.rng"/></namespace></mode>'
        "</rules>"
    )
    instance = '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed"/></doc>'
    with pytest.raises(NvdlLimitError) as caught:
        build_all(script, instance, limits=NvdlLimits(max_candidate_elements=1))
    error = caught.value
    assert error.stage == "candidates"
    assert error.budget == "max_candidate_elements"
    assert error.configured == 1
    assert error.observed == 2

    candidates, _s, _i, _d = build_all(
        script, instance, limits=NvdlLimits(max_candidate_elements=2)
    )
    assert len(candidates) == 2


# -- CandidateXdmFactory -----------------------------------------------------------------


def test_factory_strips_implicit_xml_and_preserves_bindings():
    factory = CandidateXdmFactory()
    assert factory.root_element is None
    root = factory.open_element(
        "{urn:a}root",
        namespaces={"xml": "urn:wrong", "qty": "urn:qualified-types", "": "urn:a"},
        source_ids=(7,),
        section_id="s1",
    )
    assert root.in_scope_namespaces["xml"] == XML_NS
    assert root.in_scope_namespaces["qty"] == "urn:qualified-types"
    assert root.in_scope_namespaces[""] == "urn:a"
    assert factory.source_map[root.node_id] == (7,)
    assert factory.node_sections[root.node_id] == "s1"
    for namespace_node in root.namespace_nodes:
        assert factory.source_map[namespace_node.node_id] == ()
    assert factory.root_element is root
    factory.close_element()
    document = factory.finalize()
    assert document.root_element is root
    assert factory.source_map[document.node_id] == ()


def test_factory_text_merging_extends_source_map():
    factory = CandidateXdmFactory()
    factory.open_element("{urn:a}root", namespaces={"": "urn:a"})
    first = factory.add_text("a", source_ids=(1,))
    assert first is not None
    merged = factory.add_text("b", source_ids=(2,))
    assert merged is first
    assert first.string_value == "ab"
    assert factory.source_map[first.node_id] == (1, 2)
    assert factory.add_text("") is None
    factory.close_element()
    factory.finalize()


def test_factory_wraps_builder_errors_as_nvdl_errors():
    factory = CandidateXdmFactory()
    with pytest.raises(NvdlScriptError) as caught:
        factory.add_attribute("x", "1")
    assert caught.value.code == "nvdl-candidate-construction"
    with pytest.raises(NvdlScriptError):
        factory.add_text("x")
    with pytest.raises(NvdlScriptError):
        factory.close_element()

    factory.open_element("{urn:a}root", namespaces={"": "urn:a"})
    with pytest.raises(NvdlScriptError) as caught:
        factory.add_attribute("xmlns", "x")
    assert caught.value.code == "nvdl-candidate-construction"
    factory.close_element()


def test_factory_guards_single_root_and_finalize_state():
    factory = CandidateXdmFactory()
    factory.open_element("{urn:a}root", namespaces={"": "urn:a"})
    with pytest.raises(NvdlScriptError, match="unclosed"):
        factory.finalize()
    factory.close_element()
    with pytest.raises(NvdlScriptError, match="single candidate root"):
        factory.open_element("{urn:a}second", namespaces={"": "urn:a"})
    factory.finalize()
    with pytest.raises(NvdlScriptError, match="already finalized"):
        factory.finalize()
    with pytest.raises(NvdlScriptError, match="already finalized"):
        factory.open_element("{urn:a}late", namespaces={"": "urn:a"})
