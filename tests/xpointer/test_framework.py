import pytest

from pyxsd.xdm.nodes import XdmDocument


def test_element_counts_all_element_children():
    from pyxsd.xpointer import select

    document = XdmDocument.parse(b"<r>t<a/><!--c--><?p v?><b/><a/></r>")
    result = select(document, "element(/1/2)")
    assert result.status == "selected"
    assert result.nodes[0] is document.root_element.children[-2]
    assert result.nodes[0].name == "b"


def test_framework_part_order():
    from pyxsd.xpointer import select

    document = XdmDocument.parse(b"<r><a/><b/></r>")
    result = select(document, "future((x)^))element(/1/9)element(/1/2)element(/1/1)")
    assert result.winning_part == 3
    assert [part.outcome for part in result.parts] == ["unsupported", "no-target", "selected"]


@pytest.mark.parametrize("pointer", ["element(/1", "future(^x)element(/1)", "#element(/1)"])
def test_invalid_framework_syntax(pointer):
    from pyxsd.xpointer import select

    assert select(XdmDocument.parse(b"<r/>"), pointer).status == "invalid"


def test_invalid_element_data_does_not_break_the_framework():
    from pyxsd.xpointer import select

    document = XdmDocument.parse(b"<r/>")
    assert select(document, "element(/0)element(/1)").winning_part == 2
    assert select(document, "element(%2F1)element(/1)").winning_part == 2


def test_namespace_context_is_local():
    from pyxsd.xpointer import select

    document = XdmDocument.parse(b"<r/>")
    result = select(document, "xmlns(p=urn:a)xmlns(p=urn:b)xmlns(xml=urn:a)p:future(x)element(/1)")
    assert [part.reason for part in result.parts[:4]] == [
        "namespace-bound",
        "namespace-bound",
        "reserved-binding",
        "unsupported-scheme",
    ]
    assert select(document, "p:future(x)").parts[0].reason == "unbound-prefix"


@pytest.mark.parametrize(
    ("pointer", "budget", "maximum"),
    [
        ("element(/1)", "max_bytes", 11),
        ("future(x)element(/1)", "max_parts", 2),
        ("future((x))element(/1)", "max_nesting", 2),
    ],
)
def test_pointer_limits_are_hard(pointer, budget, maximum):
    from pyxsd.xpointer import PointerLimits, XPointerLimitError, select

    document = XdmDocument.parse(b"<r/>")
    assert select(document, pointer, limits=PointerLimits(**{budget: maximum})).winning_part
    with pytest.raises(XPointerLimitError) as caught:
        select(document, pointer, limits=PointerLimits(**{budget: maximum - 1}))
    assert caught.value.budget == budget
    assert caught.value.observed == maximum


def test_pointer_work_is_charged_before_reaching_an_alternative():
    from pyxsd.xpointer import PointerLimits, XPointerLimitError, select

    document = XdmDocument.parse(b"<r/>")
    pointer = "element(/2)element(/1)"
    assert (
        select(document, pointer, limits=PointerLimits(max_work=len(pointer) + 2)).winning_part == 2
    )
    with pytest.raises(XPointerLimitError, match="max_work"):
        select(document, pointer, limits=PointerLimits(max_work=len(pointer) + 1))


@pytest.mark.parametrize(
    ("pointer", "status", "winner"),
    [
        ("", "invalid", None),
        ("element(missing) \t element(/1)", "selected", 2),
        ("element()element(/1)", "selected", 2),
        ("xmlns(n)element(/1)", "selected", 2),
    ],
)
def test_empty_and_inert_pointer_parts(pointer, status, winner):
    from pyxsd.xpointer import select

    result = select(XdmDocument.parse(b"<r/>"), pointer)
    assert result.status == status
    assert result.winning_part == winner


def test_invalid_pointer_configuration():
    from pyxsd.xpointer import PointerLimits, select

    with pytest.raises(ValueError, match="positive integer"):
        PointerLimits(max_work=0)
    with pytest.raises(ValueError, match="unknown pointer profile"):
        select(XdmDocument.parse(b"<r/>"), "element(/1)", profile="draft")
