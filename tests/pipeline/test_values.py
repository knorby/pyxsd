"""Contracts for the pipeline's format and provenance values."""

from dataclasses import FrozenInstanceError, dataclass

import pytest

from pyxsd.pipeline import DocumentProvenance, FormatRef, SectionProvenance, SourceRef, Validity
from pyxsd.xdm.nodes import NodeKind


def test_format_preserves_five_positional_arguments():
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
    assert format.representation is None
    assert FormatRef("application/xml").representation is None


def test_format_normalizes_representation_and_includes_it_in_equality_and_hashing():
    normalized = FormatRef("application/xml", representation=" XDM-DOCUMENT ")
    same = FormatRef("application/xml", representation="xdm-document")
    other = FormatRef("application/xml", representation="custom")
    absent = FormatRef("application/xml")
    assert normalized.representation == "xdm-document"
    assert normalized == same
    assert hash(normalized) == hash(same)
    assert hash(normalized) == hash(("application/xml", None, None, "single", None, "xdm-document"))
    assert len({normalized, same, other, absent}) == 3


@pytest.mark.parametrize(
    "field", ["media_type", "profile", "version", "packaging", "catalog_id", "representation"]
)
@pytest.mark.parametrize(("value", "error"), [(" \t", ValueError), (17, TypeError)])
def test_format_rejects_invalid_text_fields(field, value, error):
    with pytest.raises(error, match=field):
        FormatRef(**({"media_type": "application/xml"} | {field: value}))


class MisleadingText(str):
    def __str__(self):
        return "different text"

    def strip(self):
        return self if str.strip(self) else "not blank"

    def lower(self):
        return "not lowercase"

    def __len__(self):
        return 0

    def __eq__(self, other):
        return False

    __hash__ = str.__hash__


def test_format_stores_plain_underlying_text():
    format = FormatRef(
        *(MisleadingText(text) for text in (" TEXT/XML ", "P", "V", "B", "C", " BINARY "))
    )
    for name, text in (
        ("media_type", "text/xml"),
        ("profile", "P"),
        ("version", "V"),
        ("packaging", "B"),
        ("catalog_id", "C"),
        ("representation", "binary"),
    ):
        assert type(getattr(format, name)) is str
        assert getattr(format, name) == text
    with pytest.raises(ValueError, match="profile"):
        FormatRef("text/xml", profile=MisleadingText(" \t"))


def test_source_stores_plain_underlying_text():
    source = SourceRef(
        MisleadingText("invoice"), MisleadingText("file:///invoice"), MisleadingText("a" * 64)
    )
    for value, text in (
        (source.source_id, "invoice"),
        (source.base_uri, "file:///invoice"),
        (source.sha256, "a" * 64),
    ):
        assert type(value) is str
        assert value == text
    with pytest.raises(ValueError, match="sha256"):
        SourceRef("invoice", " ", MisleadingText("A" * 64))


@pytest.mark.parametrize(("base_uri", "error"), [(" ", ValueError), (42, TypeError)])
def test_source_rejects_invalid_base_uri(base_uri, error):
    with pytest.raises(error, match="base_uri"):
        SourceRef("source", base_uri)


@pytest.mark.parametrize(("action_id", "error"), [("", ValueError), (42, TypeError)])
def test_provenance_rejects_invalid_action_id(action_id, error):
    with pytest.raises(error, match="action_id"):
        DocumentProvenance(SourceRef("source"), action_id=action_id)


def test_provenance_stores_plain_underlying_text():
    provenance = DocumentProvenance(
        SourceRef("source"),
        action_id=MisleadingText("transform"),
        details={MisleadingText("profile"): MisleadingText("invoice")},
    )
    assert type(provenance.action_id) is str
    assert provenance.action_id == "transform"
    assert provenance.details == {"profile": "invoice"}
    ((key, value),) = provenance.details.items()
    assert type(key) is type(value) is str
    assert provenance == DocumentProvenance(
        provenance.source, action_id="transform", details={"profile": "invoice"}
    )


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


def _deep_history(root: DocumentProvenance) -> DocumentProvenance:
    history = root
    for _ in range(3000):
        history = type(root)(root.source, (history,), "transform")
    return history


def test_provenance_compares_deep_independent_histories(memory_provenance):
    original = _deep_history(memory_provenance())
    equal = _deep_history(memory_provenance())
    assert original is not equal
    assert original == equal
    assert original != _deep_history(DocumentProvenance(SourceRef("memory"), action_id="start"))


def test_provenance_looks_up_deep_independent_history_keys(memory_provenance):
    original = _deep_history(memory_provenance())
    equal = _deep_history(memory_provenance())
    assert original is not equal
    assert {original: "latest"}[equal] == "latest"


def test_provenance_repr_omits_deep_parent_history():
    root = DocumentProvenance(SourceRef("invoice.xml"), action_id="first-action")
    history = _deep_history(root)
    text = repr(history)
    assert text.startswith("DocumentProvenance(")
    assert "invoice.xml" in text
    assert "transform" in text
    assert "first-action" not in text


def test_provenance_compares_shared_ancestry_without_repeating_pairs(monkeypatch):
    depth = 12
    comparisons = 0

    compare = SourceRef.__eq__

    def count(left, right):
        nonlocal comparisons
        comparisons += 1
        assert comparisons <= depth + 1
        return compare(left, right)

    monkeypatch.setattr(SourceRef, "__eq__", count)
    left = DocumentProvenance(SourceRef("source"))
    right = DocumentProvenance(SourceRef("source"))
    for _ in range(depth):
        left = DocumentProvenance(left.source, (left, left))
        right = DocumentProvenance(right.source, (right, right))

    assert left == right


def test_provenance_equality_includes_ordered_parents_and_action_id():
    source = SourceRef("memory")
    before = DocumentProvenance(source, action_id="before")
    after = DocumentProvenance(source, action_id="after")
    original = DocumentProvenance(source, (before, after))

    assert original != DocumentProvenance(source, (after, before))
    assert original != DocumentProvenance(source, (before,))
    assert original != DocumentProvenance(SourceRef("different"), (before, after))
    assert original != source
    assert original == DocumentProvenance(source, (before, after))


@dataclass(frozen=True, slots=True)
class TaggedProvenance(DocumentProvenance):
    tag: int = 0

    def __hash__(self) -> int:
        return self.tag


@pytest.fixture(scope="module")
def deep_tagged_histories():
    source = SourceRef("memory")
    return tuple(
        TaggedProvenance(source, (_deep_history(DocumentProvenance(source)),)) for _ in range(2)
    )


def test_provenance_compares_deep_tagged_histories(deep_tagged_histories):
    original, equal = deep_tagged_histories
    assert original is not equal
    assert DocumentProvenance.__eq__(original, equal) is True


def test_provenance_looks_up_deep_tagged_history_keys(deep_tagged_histories):
    original, equal = deep_tagged_histories
    assert DocumentProvenance.__hash__(original) == DocumentProvenance.__hash__(equal)
    assert {original: "latest"}[equal] == "latest"


def test_provenance_requires_the_same_class():
    source = SourceRef("memory")
    base = DocumentProvenance(source)
    tagged = TaggedProvenance(source)
    assert base != tagged
    assert tagged != base
    with pytest.raises(TypeError, match="parents"):
        DocumentProvenance(source, (tagged,))


@pytest.mark.parametrize(
    "changes",
    [
        {"source": SourceRef("different")},
        {"action_id": "different"},
        {"details": {"revision": "2"}},
        {"parents": (DocumentProvenance(SourceRef("memory")),)},
    ],
    ids=["source", "action_id", "details", "parent_count"],
)
def test_provenance_compares_subclass_roots_by_base_fields(changes):
    source = SourceRef("memory")
    original = TaggedProvenance(source)
    changed = TaggedProvenance(**({"source": source} | changes))
    assert DocumentProvenance.__eq__(original, changed) is False


def test_provenance_equality_ignores_subclass_fields():
    source = SourceRef("memory")
    first = TaggedProvenance(source, tag=1)
    second = TaggedProvenance(source, tag=2)
    assert first != second
    assert DocumentProvenance.__eq__(first, second) is True


def test_provenance_base_hash_ignores_subclass_fields():
    source = SourceRef("memory")
    first = TaggedProvenance(source, tag=1)
    second = TaggedProvenance(source, tag=2)
    assert hash(first) != hash(second)
    assert DocumentProvenance.__hash__(first) == DocumentProvenance.__hash__(second)


class DerivedSource(SourceRef):
    pass


@pytest.mark.parametrize(
    "source", [DerivedSource("source"), DocumentProvenance(SourceRef("source")), object()]
)
def test_provenance_sources_require_exact_source_ref(source):
    with pytest.raises(TypeError, match="source"):
        DocumentProvenance(source)
    with pytest.raises(TypeError, match="source"):
        SectionProvenance("items", "validate", source, 0)


def test_provenance_documents_construction_cost_and_cycle_recheck():
    text = DocumentProvenance.__doc__.lower()
    for concept in ("iterative", "quadratic", "cycle"):
        assert concept in text


def test_section_provenance_records_element_node_ids(xml_document, memory_provenance):
    source = memory_provenance().source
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
    source = memory_provenance().source
    with pytest.raises(TypeError, match="candidate_node_id"):
        SectionProvenance("items", "validate", source, bad_id)
    with pytest.raises(TypeError, match="source_node_ids"):
        SectionProvenance("items", "validate", source, 0, [1, bad_id])


def test_section_provenance_stores_plain_underlying_text():
    section = SectionProvenance(
        MisleadingText("items"), MisleadingText("validate"), SourceRef("source"), 0
    )
    assert type(section.section_id) is type(section.action_id) is str
    assert (section.section_id, section.action_id) == ("items", "validate")


@pytest.mark.parametrize("field", ["section_id", "action_id"])
def test_section_provenance_rejects_non_string_ids(field):
    fields = {
        "section_id": "items",
        "action_id": "validate",
        "source": SourceRef("source"),
        "candidate_node_id": 0,
    }
    with pytest.raises(TypeError, match=field):
        SectionProvenance(**(fields | {field: 42}))


def test_validity_has_exactly_three_members():
    assert list(Validity.__members__) == ["VALID", "INVALID", "NOT_EVALUATED"]


@pytest.mark.parametrize(
    ("value", "field", "replacement"),
    [
        (FormatRef("application/xml"), "media_type", "application/json"),
        (SourceRef("a"), "source_id", "b"),
        (DocumentProvenance(SourceRef("a")), "action_id", "validate"),
        (
            SectionProvenance("a", "validate", SourceRef("a"), 0),
            "section_id",
            "b",
        ),
    ],
)
def test_value_instances_are_frozen_and_slotted(value, field, replacement):
    assert not hasattr(value, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(value, field, replacement)
