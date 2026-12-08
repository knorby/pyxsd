"""Contracts for compiling and evaluating source-aware XPath selectors."""

from __future__ import annotations

import builtins
from dataclasses import FrozenInstanceError
from io import BytesIO
from pathlib import Path

import pytest

from pyxsd.locations import PathStep
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    OccurrenceSet,
    PipelineDocument,
    PlanBuilder,
    SelectionError,
    XPathSelector,
)
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap
from pyxsd.xdm.nodes import NodeKind, XdmDocument


def _snapshot(xdm: object, provenance: DocumentProvenance) -> PipelineDocument:
    return PipelineDocument((xdm,), FormatRef("application/xml"), provenance=provenance)


@pytest.fixture
def config_document() -> XdmDocument:
    return XdmDocument.parse(
        BytesIO(
            b'<c:configurations xmlns:c="urn:example:config">'
            b'<c:configuration n="one">alpha</c:configuration>'
            b'<c:configuration n="two">beta</c:configuration>'
            b"</c:configurations>"
        )
    )


def test_selects_text_occurrences_without_losing_node_identity(
    config_document, memory_provenance
) -> None:
    selector = XPathSelector.compile(
        "//c:configuration/text()",
        namespaces={"c": "urn:example:config"},
        cardinality="one_or_more",
        on_empty="error",
    )
    document = _snapshot(config_document, memory_provenance())

    occurrences = selector.evaluate(document, action_id="select-json")

    assert [occurrence.ordinal for occurrence in occurrences] == [0, 1]
    first_configuration, second_configuration = config_document.root_element.children
    first_text = first_configuration.children[0]
    second_text = second_configuration.children[0]

    first = occurrences[0]
    assert first.item is first_text
    assert first.item.kind is NodeKind.TEXT
    assert first.origin == document.provenance
    assert first.action_id == "select-json"
    assert first.node_id == first_text.node_id
    location = first_configuration.source_location()
    assert location is not None
    assert first.path == location.path
    assert isinstance(first.path, tuple)
    assert all(isinstance(step, PathStep) for step in first.path)
    assert occurrences[1].item is second_text


@pytest.mark.parametrize(
    ("cardinality", "expression"),
    [
        ("one", "//item[1]"),
        ("one_or_more", "//item"),
        ("zero_or_one", "//item[1]"),
        ("zero_or_one", "//absence"),
        ("zero_or_more", "//absence"),
        ("zero_or_more", "//item"),
    ],
)
def test_cardinalities_accept_conforming_counts(
    xml_document, memory_provenance, cardinality, expression
) -> None:
    selector = XPathSelector.compile(expression, cardinality=cardinality)
    occurrences = selector.evaluate(_snapshot(xml_document, memory_provenance()), action_id="check")
    assert isinstance(occurrences, OccurrenceSet)


@pytest.mark.parametrize(
    ("cardinality", "expression", "actual"),
    [
        ("one", "//item", 2),
        ("one", "//absence", 0),
        ("one_or_more", "//absence", 0),
        ("zero_or_one", "//item", 2),
    ],
)
def test_cardinality_violations_report_the_rule_and_count(
    xml_document, memory_provenance, cardinality, expression, actual
) -> None:
    selector = XPathSelector.compile(expression, cardinality=cardinality)
    with pytest.raises(SelectionError) as caught:
        selector.evaluate(_snapshot(xml_document, memory_provenance()), action_id="check")

    error = caught.value
    assert error.reason == "cardinality"
    assert error.expected == cardinality
    assert error.actual == actual
    assert error.expression == expression
    assert error.action_id == "check"
    assert expression in str(error)


def test_on_empty_error_reports_an_empty_selection(xml_document, memory_provenance) -> None:
    selector = XPathSelector.compile("//absence", cardinality="zero_or_more", on_empty="error")
    with pytest.raises(SelectionError) as caught:
        selector.evaluate(_snapshot(xml_document, memory_provenance()), action_id="scan")

    error = caught.value
    assert error.reason == "empty"
    assert error.expression == "//absence"
    assert error.action_id == "scan"
    assert error.expected is None
    assert error.actual is None


def test_on_empty_skip_succeeds_without_checking_cardinality(
    xml_document, memory_provenance
) -> None:
    selector = XPathSelector.compile("//absence", cardinality="one", on_empty="skip")
    occurrences = selector.evaluate(_snapshot(xml_document, memory_provenance()), action_id="scan")
    assert isinstance(occurrences, OccurrenceSet)
    assert not occurrences


def test_on_empty_allow_falls_through_to_cardinality(xml_document, memory_provenance) -> None:
    document = _snapshot(xml_document, memory_provenance())
    allowed = XPathSelector.compile("//absence", cardinality="zero_or_one")
    assert not allowed.evaluate(document, action_id="scan")

    required = XPathSelector.compile("//absence", cardinality="one")
    with pytest.raises(SelectionError) as caught:
        required.evaluate(document, action_id="scan")
    assert caught.value.reason == "cardinality"


def test_empty_is_reported_before_cardinality(xml_document, memory_provenance) -> None:
    selector = XPathSelector.compile("//absence", cardinality="one", on_empty="error")
    with pytest.raises(SelectionError) as caught:
        selector.evaluate(_snapshot(xml_document, memory_provenance()), action_id="scan")
    assert caught.value.reason == "empty"


def test_element_occurrences_keep_node_identity_and_path(memory_provenance) -> None:
    document = XdmDocument.parse(BytesIO(b'<root a="r"><item b="x">A</item></root>'))
    item = document.root_element.children[0]
    selector = XPathSelector.compile("//item", cardinality="one")

    (occurrence,) = selector.evaluate(_snapshot(document, memory_provenance()), action_id="pick")

    assert occurrence.item is item
    assert occurrence.node_id == item.node_id
    location = item.source_location()
    assert location is not None
    assert occurrence.path == location.path


def test_attribute_occurrences_keep_node_identity_and_path(memory_provenance) -> None:
    document = XdmDocument.parse(BytesIO(b'<root a="r"><item b="x">A</item></root>'))
    attribute = document.root_element.children[0].attribute("b")
    assert attribute is not None
    selector = XPathSelector.compile("//@b", cardinality="one")

    (occurrence,) = selector.evaluate(_snapshot(document, memory_provenance()), action_id="pick")

    assert occurrence.item is attribute
    assert occurrence.item.kind is NodeKind.ATTRIBUTE
    assert occurrence.node_id == attribute.node_id
    location = attribute.source_location()
    assert location is not None
    assert occurrence.path == location.path


def test_comment_and_processing_instruction_occurrences_use_the_ancestor_path(
    memory_provenance,
) -> None:
    document = XdmDocument.parse(BytesIO(b"<root><!--note--><?pi data?><item>A</item></root>"))
    root = document.root_element
    comment = next(child for child in root.children if child.kind is NodeKind.COMMENT)
    instruction = next(
        child for child in root.children if child.kind is NodeKind.PROCESSING_INSTRUCTION
    )
    pipeline = _snapshot(document, memory_provenance())
    location = root.source_location()
    assert location is not None

    for expression, expected in (
        ("//comment()", comment),
        ("//processing-instruction()", instruction),
    ):
        selector = XPathSelector.compile(expression, cardinality="one")
        (occurrence,) = selector.evaluate(pipeline, action_id="pick")
        assert occurrence.item is expected
        assert occurrence.node_id == expected.node_id
        assert occurrence.path == location.path


def test_atomic_map_and_array_results_have_no_node_location(
    xml_document, memory_provenance
) -> None:
    pipeline = _snapshot(xml_document, memory_provenance())
    cases = (
        ("count(//item)", XdmAtomic),
        ("map {'a': 1}", XdmMap),
        ("[1, 2]", XdmArray),
    )

    for expression, expected_type in cases:
        selector = XPathSelector.compile(expression, cardinality="one")
        (occurrence,) = selector.evaluate(pipeline, action_id="value")
        assert isinstance(occurrence.item, expected_type)
        assert occurrence.ordinal == 0
        assert occurrence.node_id is None
        assert occurrence.path is None

    (count,) = XPathSelector.compile("count(//item)", cardinality="one").evaluate(
        pipeline, action_id="value"
    )
    assert isinstance(count.item, XdmAtomic)
    assert count.item.value == 2


def test_document_node_occurrence_has_identity_but_no_source_path(
    xml_document, memory_provenance
) -> None:
    selector = XPathSelector.compile("/", cardinality="one")
    (occurrence,) = selector.evaluate(
        _snapshot(xml_document, memory_provenance()), action_id="pick"
    )
    assert occurrence.item is xml_document
    assert occurrence.node_id == 0
    assert occurrence.path is None


def test_multi_item_snapshot_evaluates_each_item_with_its_focus(
    xml_document, memory_provenance
) -> None:
    first, second = xml_document.root_element.children
    pipeline = PipelineDocument(
        (second, first), FormatRef("application/xml"), provenance=memory_provenance()
    )
    selector = XPathSelector.compile("concat(position(), ':', string(.), '/', last())")

    occurrences = selector.evaluate(pipeline, action_id="each")

    assert [occurrence.item.value for occurrence in occurrences] == ["1:B/2", "2:A/2"]
    assert [occurrence.ordinal for occurrence in occurrences] == [0, 1]


def test_empty_snapshot_skips_evaluation(memory_provenance) -> None:
    pipeline = PipelineDocument((), FormatRef("application/xml"), provenance=memory_provenance())
    selector = XPathSelector.compile("error()", cardinality="zero_or_more")

    occurrences = selector.evaluate(pipeline, action_id="none")

    assert isinstance(occurrences, OccurrenceSet)
    assert not occurrences


def test_empty_snapshot_still_reports_on_empty_error(memory_provenance) -> None:
    pipeline = PipelineDocument((), FormatRef("application/xml"), provenance=memory_provenance())
    selector = XPathSelector.compile("error()", on_empty="error")

    with pytest.raises(SelectionError) as caught:
        selector.evaluate(pipeline, action_id="none")
    assert caught.value.reason == "empty"


def test_namespaces_are_copied_and_each_evaluation_uses_its_snapshot(
    config_document, memory_provenance
) -> None:
    bindings = {"c": "urn:example:config"}
    selector = XPathSelector.compile(
        "//c:configuration/text()", namespaces=bindings, cardinality="one_or_more"
    )
    bindings["c"] = "urn:other"
    bindings["d"] = "urn:example:config"

    second_document = XdmDocument.parse(
        BytesIO(
            b'<c:configurations xmlns:c="urn:example:config">'
            b"<c:configuration>gamma</c:configuration>"
            b"</c:configurations>"
        )
    )
    first = selector.evaluate(_snapshot(config_document, memory_provenance()), action_id="a")
    second = selector.evaluate(_snapshot(second_document, memory_provenance()), action_id="b")

    assert [occurrence.item.string_value for occurrence in first] == ["alpha", "beta"]
    assert [occurrence.item.string_value for occurrence in second] == ["gamma"]
    assert second[0].item is second_document.root_element.children[0].children[0]
    assert selector.namespaces == {"c": "urn:example:config"}
    with pytest.raises(TypeError):
        selector.namespaces["c"] = "urn:other"


@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        ("//item[", "compile"),
        (" ", "compile"),
        ("", "compile"),
        ("//missing:item", "namespace"),
    ],
)
def test_static_failures_raise_selection_error_at_compile(expression, reason) -> None:
    with pytest.raises(SelectionError) as caught:
        XPathSelector.compile(expression, cardinality="one")

    error = caught.value
    assert error.reason == reason
    assert error.expression == expression
    assert error.action_id is None
    assert error.__cause__ is not None
    assert expression in str(error)


@pytest.mark.parametrize("expression", [None, 1, b"//item"])
def test_compile_requires_a_string_expression(expression) -> None:
    with pytest.raises(TypeError, match="expression"):
        XPathSelector.compile(expression)


class EqualityLiar(str):
    """Claim equality with every value while carrying its own text."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = str.__hash__


@pytest.mark.parametrize(
    ("keyword", "value"),
    [
        ("cardinality", "two"),
        ("on_empty", "ignore"),
    ],
)
def test_compile_rejects_unknown_literals(keyword, value) -> None:
    with pytest.raises(ValueError, match=keyword):
        XPathSelector.compile("//item", **{keyword: value})


@pytest.mark.parametrize(
    ("keyword", "value"),
    [
        ("cardinality", 1),
        ("on_empty", None),
    ],
)
def test_compile_requires_string_literals(keyword, value) -> None:
    with pytest.raises(TypeError, match=keyword):
        XPathSelector.compile("//item", **{keyword: value})


@pytest.mark.parametrize(
    ("keyword", "value"),
    [
        ("cardinality", EqualityLiar("two")),
        ("on_empty", EqualityLiar("ignore")),
    ],
)
def test_compile_rejects_literals_that_only_claim_to_be_accepted(keyword, value) -> None:
    with pytest.raises(ValueError, match=keyword):
        XPathSelector.compile("//item", **{keyword: value})


def test_compile_stores_plain_in_set_literals_from_subclasses() -> None:
    selector = XPathSelector.compile(
        "//item",
        cardinality=EqualityLiar("one"),
        on_empty=EqualityLiar("skip"),
    )
    assert type(selector.cardinality) is str
    assert selector.cardinality == "one"
    assert type(selector.on_empty) is str
    assert selector.on_empty == "skip"


@pytest.mark.parametrize(
    "namespaces",
    [
        [],
        [("c", "urn:example:config")],
        {"": "urn:example:config"},
        {"c": ""},
        {1: "urn:example:config"},
        {"c": 1},
    ],
)
def test_compile_rejects_malformed_namespaces(namespaces) -> None:
    with pytest.raises(TypeError, match="namespaces"):
        XPathSelector.compile("//c:item", namespaces=namespaces)


def test_no_implicit_resources_are_read(xml_document, memory_provenance, monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("selector attempted to read a file")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    pipeline = _snapshot(xml_document, memory_provenance())

    for expression, code in (
        ("doc('pyproject.toml')", "err:FODC0002"),
        ("collection()", "err:FODC0002"),
        ("unparsed-text('pyproject.toml')", "err:FOUT1170"),
    ):
        selector = XPathSelector.compile(expression)
        with pytest.raises(Exception) as caught:
            selector.evaluate(pipeline, action_id="external")
        assert not isinstance(caught.value, SelectionError)
        assert getattr(caught.value, "code", None) == code


def test_xslt_host_functions_are_not_available() -> None:
    with pytest.raises(SelectionError) as caught:
        XPathSelector.compile("key('x', 'y')")
    assert caught.value.reason == "compile"
    assert caught.value.__cause__ is not None


def test_evaluate_requires_a_pipeline_document_and_nonempty_action_id(
    xml_document, memory_provenance
) -> None:
    selector = XPathSelector.compile("//item", cardinality="one")
    pipeline = _snapshot(xml_document, memory_provenance())

    with pytest.raises(TypeError, match="document"):
        selector.evaluate(xml_document, action_id="pick")
    with pytest.raises(TypeError, match="action_id"):
        selector.evaluate(pipeline, action_id=1)
    with pytest.raises(TypeError, match="action_id"):
        selector.evaluate(pipeline, action_id="")


def test_selector_value_is_immutable_and_exposes_plain_configuration() -> None:
    selector = XPathSelector.compile(
        "//item", namespaces={"c": "urn:example:config"}, cardinality="one"
    )

    assert selector.expression == "//item"
    assert selector.namespaces == {"c": "urn:example:config"}
    assert type(selector.namespaces) is not dict
    assert selector.cardinality == "one"
    assert selector.on_empty == "allow"
    assert isinstance(selector.adapter_id, str)
    assert selector.adapter_id
    assert isinstance(selector.config_digest, str)
    assert not hasattr(selector, "__dict__")
    with pytest.raises(FrozenInstanceError):
        selector.expression = "//other"

    empty = XPathSelector.compile("//item")
    assert empty.namespaces == {}


class MisleadingText(str):
    def __str__(self) -> str:
        return "wrong"

    def __len__(self) -> int:
        return 0


def test_selector_stores_plain_strings(xml_document, memory_provenance) -> None:
    selector = XPathSelector.compile(
        MisleadingText("//item[1]"),
        namespaces={MisleadingText("c"): MisleadingText("urn:example:config")},
        cardinality=MisleadingText("one"),
        on_empty=MisleadingText("allow"),
    )
    pipeline = _snapshot(xml_document, memory_provenance())
    (occurrence,) = selector.evaluate(pipeline, action_id=MisleadingText("pick"))

    assert type(selector.expression) is str
    assert selector.expression == "//item[1]"
    assert type(selector.cardinality) is str
    assert selector.cardinality == "one"
    assert selector.namespaces == {"c": "urn:example:config"}
    assert all(
        type(key) is str and type(value) is str for key, value in selector.namespaces.items()
    )
    assert type(occurrence.action_id) is str
    assert occurrence.action_id == "pick"


def test_adapter_identity_and_digest_track_configuration() -> None:
    base = XPathSelector.compile("//item", namespaces={"c": "urn:c"})
    same = XPathSelector.compile("//item", namespaces={"c": "urn:c"})
    reordered = XPathSelector.compile("//item", namespaces={"c": "urn:c", "d": "urn:d"})
    reordered_same = XPathSelector.compile("//item", namespaces={"d": "urn:d", "c": "urn:c"})
    variants = (
        XPathSelector.compile("//other", namespaces={"c": "urn:c"}),
        XPathSelector.compile("//item", namespaces={"c": "urn:other"}),
        XPathSelector.compile("//item", namespaces={"c": "urn:c"}, cardinality="one"),
        XPathSelector.compile("//item", namespaces={"c": "urn:c"}, on_empty="skip"),
    )

    assert base.adapter_id == "pyxsd.xpath-selector"
    assert base.config_digest == same.config_digest
    assert base == same
    assert hash(base) == hash(same)
    assert base != variants[0]
    assert reordered.config_digest == reordered_same.config_digest
    assert len({base.config_digest, *(variant.config_digest for variant in variants)}) == 5


def test_selector_configuration_reaches_plan_identity() -> None:
    first = XPathSelector.compile("//item")
    second = XPathSelector.compile("//other")

    plan = PlanBuilder().select("s", source="input", selector=first).build("s")
    other = PlanBuilder().select("s", source="input", selector=second).build("s")

    assert isinstance(plan.identity, str)
    assert len(plan.identity) == 64
    assert plan.identity != other.identity
    rebuilt = PlanBuilder().select("s", source="input", selector=first).build("s")
    assert plan.identity == rebuilt.identity


class _Spelling(str):
    def __str__(self) -> str:
        return "wrong"


class _Count(int):
    pass


def test_selection_error_accepts_an_empty_expression_as_plain_text() -> None:
    error = SelectionError("selection failed", reason="compile", expression="")
    assert error.expression == ""
    assert type(error.expression) is str


def test_selection_error_stores_plain_validated_fields() -> None:
    error = SelectionError(
        "selection failed",
        reason=_Spelling("cardinality"),
        expression=_Spelling("//item"),
        action_id=_Spelling("pick"),
        expected=_Spelling("one"),
        actual=2,
    )
    assert type(error.reason) is str and error.reason == "cardinality"
    assert type(error.expression) is str and error.expression == "//item"
    assert type(error.action_id) is str and error.action_id == "pick"
    assert type(error.expected) is str and error.expected == "one"
    assert type(error.actual) is int and error.actual == 2
    assert str(error) == "selection failed"


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"reason": "unknown", "expression": "//item"}, ValueError),
        ({"reason": None, "expression": "//item"}, ValueError),
        ({"reason": "compile", "expression": None}, TypeError),
        ({"reason": "compile", "expression": "//item", "action_id": 1}, TypeError),
        ({"reason": "compile", "expression": "//item", "action_id": ""}, TypeError),
        ({"reason": "compile", "expression": "//item", "expected": 1}, TypeError),
        ({"reason": "compile", "expression": "//item", "expected": ""}, TypeError),
        ({"reason": "cardinality", "expression": "//item", "actual": "2"}, TypeError),
        ({"reason": "cardinality", "expression": "//item", "actual": True}, TypeError),
        ({"reason": "cardinality", "expression": "//item", "actual": _Count(2)}, TypeError),
        ({"reason": "cardinality", "expression": "//item", "actual": -1}, ValueError),
    ],
)
def test_selection_error_rejects_invalid_fields(kwargs, error) -> None:
    with pytest.raises(error):
        SelectionError("selection failed", **kwargs)


def test_selection_error_reports_reason_before_expression() -> None:
    with pytest.raises(ValueError, match="reason"):
        SelectionError("selection failed", reason="unknown", expression=None)
    with pytest.raises(TypeError, match="expression"):
        SelectionError("selection failed", reason="compile", expression=None, action_id=1)


class _LyingPipelineDocument(PipelineDocument):
    @property
    def xdm(self):
        raise AssertionError("a derived snapshot was read")


def test_evaluate_requires_an_exact_pipeline_document(xml_document, memory_provenance) -> None:
    selector = XPathSelector.compile("//item", cardinality="one")
    document = _LyingPipelineDocument(
        (xml_document,), FormatRef("application/xml"), provenance=memory_provenance()
    )
    with pytest.raises(TypeError, match="document"):
        selector.evaluate(document, action_id="pick")
