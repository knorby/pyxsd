"""Tests for trigger-aware NVDL element and attribute sections (Task 4)."""

from __future__ import annotations

import dataclasses
from io import BytesIO
from typing import cast

import pytest

from pyxsd.namespaces import XML_NS, NamespaceBindings
from pyxsd.nvdl import NvdlLimitError, NvdlLimits
from pyxsd.nvdl.model import SimpleNvdlScript
from pyxsd.nvdl.parser import parse_script
from pyxsd.nvdl.sections import (
    AttributeSection,
    ElementSection,
    SectionBuilder,
    SectionSet,
    SectionSlot,
)
from pyxsd.nvdl.simplify import simplify_script
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.xdm.nodes import NodeKind, XdmDocument
from pyxsd.xslt.serialization import Serializer

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XHTML = "http://www.w3.org/1999/xhtml"

TRIGGER_DOC = (
    f'<html xmlns="{XHTML}"><head><title>Title</title></head>'
    f"<body><p>Text</p><switch>On</switch></body></html>"
)


def trigger(ns: str, names: str) -> str:
    return f'<trigger ns="{ns}" nameList="{names}"/>'


def script(*triggers: str) -> SimpleNvdlScript:
    body = "".join(triggers) + '<namespace ns="urn:unused"><allow/></namespace>'
    return simplify_script(
        parse_script(BytesIO(f'<rules xmlns="{NVDL_NS}">{body}</rules>'.encode()))
    )


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def build(xml: str, *triggers: str, limits: NvdlLimits | None = None) -> SectionSet:
    builder = SectionBuilder(script(*triggers), limits if limits is not None else NvdlLimits())
    return builder.build(pipeline_document(xml))


def element_locals(section: ElementSection) -> list[str | None]:
    return [node.local_name for node in section.nodes if node.kind is NodeKind.ELEMENT]


@pytest.fixture
def sectioned_trigger_document() -> SectionSet:
    return build(TRIGGER_DOC, trigger(XHTML, "head title body switch"))


# -- the brief's example --------------------------------------------------------


def test_trigger_splits_same_namespace_section_at_named_elements(sectioned_trigger_document):
    names = [(s.root.local_name, s.section_id) for s in sectioned_trigger_document.elements]
    assert [name for name, _ in names] == ["html", "head", "title", "body", "switch"]
    assert all(section.source_node_ids for section in sectioned_trigger_document.elements)
    assert [section_id for _, section_id in names] == [
        "e:/html[1]#0",
        "e:/html[1]/head[1]#0",
        "e:/html[1]/head[1]/title[1]#0",
        "e:/html[1]/body[1]#1",
        "e:/html[1]/body[1]/switch[1]#0",
    ]
    assert all(section.namespace_uri == XHTML for section in sectioned_trigger_document.elements)
    by_root = {s.root.local_name: s for s in sectioned_trigger_document.elements}
    assert element_locals(by_root["body"]) == ["body", "p"]
    assert by_root["html"].parent_section_id is None
    assert by_root["html"].child_section_ids == (
        by_root["head"].section_id,
        by_root["body"].section_id,
    )
    assert by_root["switch"].parent_section_id == by_root["body"].section_id


# -- maximal same-namespace sections --------------------------------------------


def test_maximal_same_namespace_sections_repeat_at_namespace_boundaries():
    sections = build(
        '<root xmlns="urn:a" xmlns:b="urn:b"><child><b:foreign><b:leaf/>'
        '<deep xmlns="urn:a">back</deep></b:foreign><sibling/></child></root>'
    )
    assert [s.root.local_name for s in sections.elements] == ["root", "foreign", "deep"]
    assert [s.namespace_uri for s in sections.elements] == ["urn:a", "urn:b", "urn:a"]
    assert [s.section_id for s in sections.elements] == [
        "e:/root[1]#0",
        "e:/root[1]/child[1]/foreign[1]#0",
        "e:/root[1]/child[1]/foreign[1]/deep[1]#0",
    ]
    root, foreign, deep = sections.elements
    assert element_locals(root) == ["root", "child", "sibling"]
    assert element_locals(foreign) == ["foreign", "leaf"]
    assert element_locals(deep) == ["deep"]
    assert foreign.parent_section_id == root.section_id
    assert deep.parent_section_id == foreign.section_id
    assert root.child_section_ids == (foreign.section_id,)
    assert foreign.child_section_ids == (deep.section_id,)
    assert deep.child_section_ids == ()
    assert deep.namespace_context.as_dict()[""] == "urn:a"


def test_trigger_matching_requires_namespace_and_name_list_token():
    sections = build(
        f'<html xmlns="{XHTML}"><body><switch/><table/><other/></body></html>',
        trigger(XHTML, "switch missing"),
        trigger("urn:other", "table"),
    )
    assert [s.root.local_name for s in sections.elements] == ["html", "switch"]
    assert element_locals(sections.elements[0]) == ["html", "body", "table", "other"]


def test_empty_namespace_trigger_matches_only_no_namespace_elements():
    plain = build("<root><item/><other/></root>", trigger("", "item"))
    assert [s.root.local_name for s in plain.elements] == ["root", "item"]
    assert [s.namespace_uri for s in plain.elements] == ["", ""]

    namespaced = build('<root xmlns="urn:x"><item/><other/></root>', trigger("", "item"))
    assert [s.root.local_name for s in namespaced.elements] == ["root"]
    assert element_locals(namespaced.elements[0]) == ["root", "item", "other"]


def test_nested_and_repeated_trigger_splits():
    sections = build(
        '<root xmlns="urn:t"><item><a><a/></a></item><other/><item>two</item></root>',
        trigger("urn:t", "a item"),
    )
    assert [s.root.local_name for s in sections.elements] == [
        "root",
        "item",
        "a",
        "a",
        "item",
    ]
    assert [s.section_id for s in sections.elements] == [
        "e:/root[1]#0",
        "e:/root[1]/item[1]#0",
        "e:/root[1]/item[1]/a[1]#0",
        "e:/root[1]/item[1]/a[1]/a[1]#0",
        "e:/root[1]/item[2]#1",
    ]
    inner = sections.elements[3]
    assert inner.parent_section_id == sections.elements[2].section_id

    root_triggered = build('<root xmlns="urn:t"><child/></root>', trigger("urn:t", "root"))
    assert [s.root.local_name for s in root_triggered.elements] == ["root"]
    assert root_triggered.elements[0].section_id == "e:/root[1]#0"


# -- same-local-name siblings in different namespaces -------------------------------


def test_same_local_siblings_in_different_namespaces_have_unique_ids():
    sections = build(
        '<root xmlns:a="urn:1" xmlns:b="urn:2">'
        '<a:x p="1"><a:t/></a:x><b:x p="2"><b:t/></b:x></root>',
        trigger("urn:1", "t"),
        trigger("urn:2", "t"),
    )
    element_ids = [section.section_id for section in sections.elements]
    assert element_ids == [
        "e:/root[1]#0",
        "e:/root[1]/x[1]#0",
        "e:/root[1]/x[1]/t[1]#0",
        "e:/root[1]/x[2]#1",
        "e:/root[1]/x[2]/t[1]#0",
    ]
    assert len(set(element_ids)) == len(element_ids)

    attribute_ids = [section.section_id for section in sections.attributes]
    assert attribute_ids == ["a:/root[1]/x[1][]", "a:/root[1]/x[2][]"]
    assert len(set(attribute_ids)) == len(attribute_ids)

    slot_ids = [slot.slot_id for slot in sections.slots]
    assert len(slot_ids) == 6
    assert len(set(slot_ids)) == len(slot_ids)

    root, first_x, first_t, second_x, second_t = sections.elements
    assert root.child_section_ids == (first_x.section_id, second_x.section_id)
    assert first_x.child_section_ids == (first_t.section_id,)
    assert second_x.child_section_ids == (second_t.section_id,)
    assert first_t.section_id != second_t.section_id
    for section in sections.elements:
        assert all(slot.parent_section_id == section.section_id for slot in section.slots)
    assert [slot.child_section_id for slot in first_x.slots if slot.kind == "element"] == [
        first_t.section_id
    ]
    assert [slot.child_section_id for slot in second_x.slots if slot.kind == "element"] == [
        second_t.section_id
    ]
    assert [slot.child_section_id for slot in first_x.slots if slot.kind == "attribute"] == [
        sections.attributes[0].section_id
    ]
    assert [slot.child_section_id for slot in second_x.slots if slot.kind == "attribute"] == [
        sections.attributes[1].section_id
    ]


# -- attribute sections -----------------------------------------------------------


def test_attribute_sections_group_by_owner_and_namespace():
    sections = build(
        '<root xmlns="urn:a" xmlns:q="urn:q" plain="1" q:named="2" xml:lang="en" '
        'another="3"><child xmlns:r="urn:r" r:x="4" y="5"/></root>'
    )
    grouped = [
        (
            section.owner.local_name,
            section.namespace_uri,
            [attribute.local_name for attribute in section.attributes],
            section.section_id,
        )
        for section in sections.attributes
    ]
    assert grouped == [
        ("root", "", ["plain", "another"], "a:/root[1][]"),
        ("root", "urn:q", ["named"], "a:/root[1][urn:q]"),
        ("root", XML_NS, ["lang"], f"a:/root[1][{XML_NS}]"),
        ("child", "urn:r", ["x"], "a:/root[1]/child[1][urn:r]"),
        ("child", "", ["y"], "a:/root[1]/child[1][]"),
    ]
    for section in sections.attributes:
        assert section.source_node_ids == tuple(a.node_id for a in section.attributes)
        assert all(attribute in section.owner.attributes for attribute in section.attributes)
        assert not set(section.source_node_ids) & {
            node.node_id for node in section.owner.namespace_nodes
        }
    root_section = sections.attributes[0].element_section_id
    assert root_section == "e:/root[1]#0"


def test_namespace_declarations_alone_create_no_attribute_sections():
    sections = build('<root xmlns="urn:a" xmlns:q="urn:q"><child xmlns:z="urn:z"/></root>')
    assert sections.attributes == ()
    assert len(sections.elements) == 1


# -- slots ------------------------------------------------------------------------


SLOT_DOC = (
    '<html xmlns="urn:xhtml" xmlns:qty="urn:qualified-types">'
    '<body kind="qty:Thing" qty:level="1">'
    '<switch xmlns="urn:svg" plain="y"/></body></html>'
)


def test_slots_retain_parent_child_and_namespace_context():
    sections = build(SLOT_DOC, trigger("urn:xhtml", "body"))
    html, body, switch = sections.elements
    assert [s.section_id for s in sections.elements] == [
        "e:/html[1]#0",
        "e:/html[1]/body[1]#0",
        "e:/html[1]/body[1]/switch[1]#0",
    ]
    slot_shape = [
        (slot.kind, slot.parent_section_id, slot.child_section_id) for slot in sections.slots
    ]
    assert slot_shape == [
        ("element", html.section_id, body.section_id),
        ("attribute", body.section_id, sections.attributes[0].section_id),
        ("attribute", body.section_id, sections.attributes[1].section_id),
        ("element", body.section_id, switch.section_id),
        ("attribute", switch.section_id, sections.attributes[2].section_id),
    ]
    body_element_slot = sections.slots[0]
    assert body_element_slot.parent_node is html.root
    assert body_element_slot.child_node is body.root
    assert body_element_slot.source_node_ids == body.source_node_ids
    assert body_element_slot.document_order == body.root.document_order
    assert body_element_slot.namespace_context.as_dict()["qty"] == "urn:qualified-types"
    assert body_element_slot.namespace_context.resolve_qname("qty:Thing") == (
        "{urn:qualified-types}Thing"
    )

    body_attribute_slot = sections.slots[1]
    assert body_attribute_slot.parent_node is body.root
    assert body_attribute_slot.child_node is body.root
    assert body_attribute_slot.source_node_ids == sections.attributes[0].source_node_ids
    kind_attribute = body.root.attribute("kind")
    assert kind_attribute is not None
    assert body_attribute_slot.document_order == kind_attribute.document_order

    switch_slot = sections.slots[3]
    assert switch_slot.namespace_context.as_dict()[""] == "urn:svg"
    assert switch_slot.namespace_context.as_dict()["qty"] == "urn:qualified-types"

    assert [slot.kind for slot in html.slots] == ["element"]
    assert [slot.kind for slot in body.slots] == ["attribute", "attribute", "element"]
    assert [slot.kind for slot in switch.slots] == ["attribute"]
    assert html.slots[0] is sections.slots[0]
    assert body.slots[1] is sections.slots[2]
    assert isinstance(body_element_slot.namespace_context, NamespaceBindings)


def test_in_scope_context_survives_foreign_section_detachment():
    sections = build(
        '<root xmlns="urn:a" xmlns:qty="urn:qualified-types">'
        '<foreign xmlns="urn:b">'
        '<c:leaf xmlns:c="urn:c" type="qty:Thing"/></foreign></root>'
    )
    leaf_section = sections.elements[-1]
    assert leaf_section.root.local_name == "leaf"
    declared = {prefix for prefix, _uri in leaf_section.root.namespace_declarations}
    assert "qty" not in declared
    context = leaf_section.namespace_context.as_dict()
    assert context["qty"] == "urn:qualified-types"
    assert context[""] == "urn:b"
    assert leaf_section.namespace_context.resolve_qname("qty:Thing") == (
        "{urn:qualified-types}Thing"
    )
    leaf_slot = next(
        slot for slot in sections.slots if slot.child_section_id == leaf_section.section_id
    )
    assert leaf_slot.kind == "element"
    assert leaf_slot.namespace_context.resolve_qname("qty:Thing") == ("{urn:qualified-types}Thing")


# -- comments, PIs, and text -------------------------------------------------------


def test_comments_pis_and_text_belong_to_innermost_element_section():
    document = pipeline_document(
        "<!--before--><?pi top?><root xmlns='urn:a'><!--in-root-->"
        "<child>text<?pi mid?>tail</child><!--after-child--></root><!--after-root-->"
    )
    sections = SectionBuilder(script(), NvdlLimits()).build(document)
    assert len(sections.elements) == 1
    section = sections.elements[0]
    kinds = [(node.kind, node.local_name or node.name) for node in section.nodes]
    assert kinds[0] == (NodeKind.ELEMENT, "root")
    assert (NodeKind.COMMENT, None) in kinds
    assert (NodeKind.PROCESSING_INSTRUCTION, "pi") in kinds
    root = section.root
    expected_ids = {node.node_id for node in (root, *root.descendants)}
    assert set(section.source_node_ids) == expected_ids
    assert section.source_node_ids == tuple(node.node_id for node in (root, *root.descendants))
    doc_level_ids = {
        child.node_id for child in document.tree.children if child.kind is not NodeKind.ELEMENT
    }
    assert doc_level_ids
    assert not doc_level_ids & set(section.source_node_ids)


# -- nonmutation, determinism, and mutation checks ----------------------------------


def _fingerprint(tree) -> list[tuple]:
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


def test_build_does_not_mutate_original_document_or_nodes():
    document = pipeline_document(SLOT_DOC)
    tree = document.tree
    before_fingerprint = _fingerprint(tree)
    before_ids = [id(node) for node in (tree, *tree.descendants)]
    before_serialized = Serializer.serialize((tree,))
    builder = SectionBuilder(script(trigger("urn:xhtml", "body")), NvdlLimits())
    sections = builder.build(document)

    assert document.tree is tree
    assert _fingerprint(tree) == before_fingerprint
    assert [id(node) for node in (tree, *tree.descendants)] == before_ids
    assert Serializer.serialize((tree,)) == before_serialized
    xdm_tree = cast(XdmDocument, tree)
    for section in sections.elements:
        assert section.root in (xdm_tree.root_element, *xdm_tree.root_element.descendants)
    html = sections.elements[0]
    assert html.root is xdm_tree.root_element
    assert html.root.parent is tree


def test_rebuilding_is_deterministic_and_builder_is_reusable():
    document = pipeline_document(TRIGGER_DOC)
    builder = SectionBuilder(script(trigger(XHTML, "head title body switch")), NvdlLimits())
    first = builder.build(document)
    second = builder.build(document)
    assert first == second
    assert [s.section_id for s in second.elements] == [s.section_id for s in first.elements]


def test_changing_trigger_changes_section_ids_and_source_mappings():
    with_body = build(TRIGGER_DOC, trigger(XHTML, "head title body switch"))
    without_body = build(TRIGGER_DOC, trigger(XHTML, "head title switch"))
    assert [s.section_id for s in with_body.elements] != [
        s.section_id for s in without_body.elements
    ]
    assert [s.root.local_name for s in without_body.elements] == [
        "html",
        "head",
        "title",
        "switch",
    ]
    body_node = next(
        node for node in without_body.elements[0].root.descendants if node.local_name == "body"
    )
    assert body_node.node_id in without_body.elements[0].source_node_ids
    assert body_node.node_id not in with_body.elements[0].source_node_ids
    assert without_body.elements[-1].section_id == "e:/html[1]/body[1]/switch[1]#1"


def test_changing_namespace_boundary_changes_ids_and_source_mappings():
    same_ns = build('<root xmlns="urn:a"><child>text</child></root>')
    other_ns = build('<root xmlns="urn:a"><child xmlns="urn:b">text</child></root>')
    assert len(same_ns.elements) == 1
    assert len(other_ns.elements) == 2
    child_same = same_ns.elements[0].root.children[0]
    child_other = other_ns.elements[1].root
    assert child_same.node_id in same_ns.elements[0].source_node_ids
    assert child_other.node_id not in other_ns.elements[0].source_node_ids
    assert other_ns.elements[1].section_id == "e:/root[1]/child[1]#0"
    assert other_ns.elements[1].parent_section_id == other_ns.elements[0].section_id


# -- limits -------------------------------------------------------------------------


def test_max_sections_counts_element_sections():
    with pytest.raises(NvdlLimitError) as caught:
        build(
            '<root xmlns="urn:a"><child xmlns="urn:b"/></root>', limits=NvdlLimits(max_sections=1)
        )
    error = caught.value
    assert error.stage == "sections"
    assert error.budget == "max_sections"
    assert error.configured == 1
    assert error.observed == 2
    assert error.code == "nvdl-limit-exceeded"
    assert error.location is not None


def test_max_sections_counts_attribute_sections():
    with pytest.raises(NvdlLimitError) as caught:
        build(
            '<root xmlns="urn:a" xmlns:q="urn:q" plain="1" q:n="2"/>',
            limits=NvdlLimits(max_sections=2),
        )
    error = caught.value
    assert error.budget == "max_sections"
    assert error.configured == 2
    assert error.observed == 3
    assert error.location is not None


def test_max_sections_boundary_succeeds_at_exact_limit():
    sections = build(
        '<root xmlns="urn:a" xmlns:q="urn:q" plain="1" q:n="2"/>',
        limits=NvdlLimits(max_sections=3),
    )
    assert len(sections.elements) == 1
    assert len(sections.attributes) == 2


# -- tree shapes and depth -----------------------------------------------------------


def test_element_rooted_and_element_free_trees():
    xdm = XdmDocument.parse(BytesIO(b'<root xmlns="urn:a"><child/></root>'))
    element_rooted = PipelineDocument(
        (xdm.root_element,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )
    sections = SectionBuilder(script(), NvdlLimits()).build(element_rooted)
    assert [s.root.local_name for s in sections.elements] == ["root"]
    assert sections.elements[0].parent_section_id is None
    assert sections.document is element_rooted

    text_xdm = XdmDocument.parse(BytesIO(b"<root>hello</root>"))
    text_node = text_xdm.root_element.children[0]
    assert text_node.kind is NodeKind.TEXT
    text_rooted = PipelineDocument(
        (text_node,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )
    empty = SectionBuilder(script(), NvdlLimits()).build(text_rooted)
    assert empty.elements == ()
    assert empty.attributes == ()
    assert empty.slots == ()


def test_deep_same_namespace_document_is_one_section():
    depth = 60
    xml = (
        "".join(f"<n{i}>" for i in range(depth))
        + "leaf"
        + "".join(f"</n{i}>" for i in reversed(range(depth)))
    )
    xml = '<n0 xmlns="urn:deep">' + xml.split(">", 1)[1]
    sections = build(xml)
    assert len(sections.elements) == 1
    assert len(element_locals(sections.elements[0])) == depth


# -- frozen values ---------------------------------------------------------------------


def test_section_values_are_frozen():
    sections = build(SLOT_DOC, trigger("urn:xhtml", "body"))
    with pytest.raises(dataclasses.FrozenInstanceError):
        sections.elements[0].section_id = "changed"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        sections.attributes[0].namespace_uri = "changed"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        sections.slots[0].kind = "changed"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        sections.elements = ()  # type: ignore[misc]
    assert isinstance(sections.elements[0], ElementSection)
    assert isinstance(sections.attributes[0], AttributeSection)
    assert isinstance(sections.slots[0], SectionSlot)
    assert isinstance(sections, SectionSet)
