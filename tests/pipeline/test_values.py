"""Contracts for the pipeline's format and provenance values."""

from dataclasses import FrozenInstanceError

import pytest

from pyxsd.pipeline import DocumentProvenance, FormatRef, SectionProvenance, SourceRef, Validity
from pyxsd.xdm.nodes import NodeKind


def test_format_normalizes_only_media_type():
    format = FormatRef(" Application/XML ", "Invoice", "V1", "Bundle", "Catalogue")
    assert format.media_type == "application/xml"
    assert (format.profile, format.version, format.packaging, format.catalog_id) == (
        "Invoice",
        "V1",
        "Bundle",
        "Catalogue",
    )
    assert FormatRef("application/xml").packaging == "single"
    assert FormatRef("application/xml", packaging=None).packaging is None


@pytest.mark.parametrize("field", ["media_type", "profile", "version", "packaging", "catalog_id"])
@pytest.mark.parametrize(("value", "error"), [(" \t", ValueError), (17, TypeError)])
def test_format_rejects_invalid_text_fields(field, value, error):
    with pytest.raises(error, match=field):
        FormatRef(**({"media_type": "application/xml"} | {field: value}))


def test_source_records_identity_uri_and_digest():
    assert SourceRef("memory").sha256 is None
    digest = "0123456789abcdef" * 4
    source = SourceRef("invoice.xml", "file:///documents/invoice.xml", digest)
    assert (source.source_id, source.base_uri, source.sha256) == (
        "invoice.xml",
        "file:///documents/invoice.xml",
        digest,
    )


@pytest.mark.parametrize("digest", ["a" * 63, "a" * 65, "A" * 64, "g" * 64, 123])
def test_source_rejects_invalid_sha256(digest):
    with pytest.raises(ValueError, match="sha256"):
        SourceRef("source", sha256=digest)


@pytest.mark.parametrize(("source_id", "error"), [("", ValueError), (None, TypeError)])
def test_source_requires_a_nonempty_string_id(source_id, error):
    with pytest.raises(error, match="source_id"):
        SourceRef(source_id)


def test_provenance_shares_an_immutable_empty_default(memory_provenance):
    first = memory_provenance()
    second = memory_provenance()
    assert first.details is second.details
    assert first.details == {}
    with pytest.raises(TypeError):
        first.details["key"] = "value"


def test_provenance_copies_details_and_compares_them_by_value():
    source = SourceRef("source")
    details = {"profile": "invoice", "version": "1"}
    original = DocumentProvenance(source, details=details)
    details["version"] = "2"
    with pytest.raises(TypeError):
        original.details["version"] = "3"
    equal = DocumentProvenance(source, details={"version": "1", "profile": "invoice"})
    changed = DocumentProvenance(source, details=details)
    assert original.details == {"profile": "invoice", "version": "1"}
    assert original == equal
    assert hash(original) == hash(equal)
    assert original != changed
    assert {original: "kept"}[equal] == "kept"


@pytest.mark.parametrize("details", [[("key", "value")], {"key": []}, {1: "value"}])
def test_provenance_rejects_mappings_outside_the_string_contract(details):
    with pytest.raises(TypeError, match="details"):
        DocumentProvenance(SourceRef("source"), details=details)


def test_provenance_copies_parents_and_accepts_shared_ancestry(memory_provenance):
    ancestor = memory_provenance()
    left = DocumentProvenance(ancestor.source, [ancestor], "left")
    right = DocumentProvenance(ancestor.source, [ancestor], "right")
    parents = [left, right]
    joined = DocumentProvenance(ancestor.source, parents, "join")
    parents.clear()
    assert joined.parents == (left, right)
    assert joined.parents[0].parents[0] is joined.parents[1].parents[0] is ancestor


def test_provenance_rejects_non_provenance_parents():
    source = SourceRef("source")
    with pytest.raises(TypeError, match="parents"):
        DocumentProvenance(source, (source,))


def test_provenance_rejects_a_cycle_in_its_ancestors(memory_provenance):
    ancestor = memory_provenance()
    parent = DocumentProvenance(ancestor.source, (ancestor,))
    object.__setattr__(ancestor, "parents", (parent,))
    with pytest.raises(ValueError, match="cycle"):
        DocumentProvenance(ancestor.source, (parent,))


def test_provenance_accepts_and_hashes_deep_ancestry(memory_provenance):
    root = memory_provenance()
    parent = root
    for _ in range(3000):
        parent = DocumentProvenance(root.source, (parent,), "transform")

    assert parent.source is root.source
    assert {parent: "latest"}[parent] == "latest"
    for _ in range(3000):
        (parent,) = parent.parents
    assert parent is root


def test_section_provenance_records_element_node_ids(xml_document, memory_provenance):
    source = memory_provenance()
    root = xml_document.root_element
    assert root is not None
    first, second = root.children
    assert first.kind is second.kind is NodeKind.ELEMENT
    source_ids = [first.node_id, second.node_id]
    section = SectionProvenance("items", "validate", source, root.node_id, source_ids)
    source_ids.reverse()

    assert section.section_id == "items"
    assert section.action_id == "validate"
    assert section.source is source
    assert section.candidate_node_id == root.node_id
    assert section.source_node_ids == (first.node_id, second.node_id)
    assert SectionProvenance("items", "validate", source, root.node_id).source_node_ids == ()


@pytest.mark.parametrize("bad_id", [True, "1"])
def test_section_provenance_rejects_invalid_node_ids(memory_provenance, bad_id):
    source = memory_provenance()
    with pytest.raises(TypeError, match="candidate_node_id"):
        SectionProvenance("items", "validate", source, bad_id)
    with pytest.raises(TypeError, match="source_node_ids"):
        SectionProvenance("items", "validate", source, 0, [1, bad_id])


def test_validity_has_exactly_three_members():
    assert list(Validity.__members__) == ["VALID", "INVALID", "NOT_EVALUATED"]


@pytest.mark.parametrize(
    ("value", "field", "replacement"),
    [
        (FormatRef("application/xml"), "media_type", "application/json"),
        (SourceRef("a"), "source_id", "b"),
        (DocumentProvenance(SourceRef("a")), "action_id", "validate"),
        (
            SectionProvenance("a", "validate", DocumentProvenance(SourceRef("a")), 0),
            "section_id",
            "b",
        ),
    ],
)
def test_value_instances_are_frozen_and_slotted(value, field, replacement):
    assert not hasattr(value, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(value, field, replacement)
