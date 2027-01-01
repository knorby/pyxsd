import pytest

from pyxsd.dtd.automata import ContentAutomaton
from pyxsd.dtd.errors import DTDLimitError
from pyxsd.dtd.limits import DTDLimits, _Budget
from pyxsd.dtd.model import ContentModel


@pytest.mark.parametrize(
    ("model", "children", "expected"),
    [
        (ContentModel("empty"), (), True),
        (ContentModel("empty"), ("a",), False),
        (ContentModel("any"), ("a", "b"), True),
        (ContentModel("any"), ("missing",), False),
        (ContentModel("mixed", children=(ContentModel("name", name="a"),)), ("a", "a"), True),
        (ContentModel("mixed", children=(ContentModel("name", name="a"),)), ("b",), False),
    ],
)
def test_simple_content_rules(model, children, expected):
    budget = _Budget(DTDLimits(), "instance")
    assert (
        ContentAutomaton.compile(model, frozenset({"a", "b"})).accepts(children, budget=budget)
        is expected
    )


def test_position_automaton_keeps_occurrence_and_sequence_semantics():
    model = ContentModel(
        "sequence",
        children=(
            ContentModel("name", "optional", "a"),
            ContentModel(
                "choice",
                "one-or-more",
                children=(ContentModel("name", name="b"), ContentModel("name", name="c")),
            ),
            ContentModel("name", "zero-or-more", "d"),
        ),
    )
    machine = ContentAutomaton.compile(model)
    budget = _Budget(DTDLimits(), "instance")
    assert machine.accepts(("a", "b", "c", "d", "d"), budget=budget)
    assert machine.accepts(("c",), budget=budget)
    assert not machine.accepts(("a", "d"), budget=budget)
    assert not machine.accepts(("a",), budget=budget)
    assert not machine.accepts((), budget=budget)


def test_work_limit_caps_automaton_construction_and_execution():
    names = tuple(f"name{index}" for index in range(500))
    model = ContentModel(
        "sequence", children=tuple(ContentModel("name", name=name) for name in names)
    )
    budget = _Budget(DTDLimits(max_validation_steps=2), "grammar")
    with pytest.raises(DTDLimitError, match="max_validation_steps"):
        ContentAutomaton.compile(model, budget=budget)
    machine = ContentAutomaton.compile(model)
    budget = _Budget(DTDLimits(max_validation_steps=2), "instance")
    with pytest.raises(DTDLimitError, match="max_validation_steps"):
        machine.accepts(names, budget=budget)
    assert machine.accepts(names, budget=_Budget(DTDLimits(), "instance"))


def test_nullable_regular_model_accepts_empty_sequence():
    machine = ContentAutomaton.compile(ContentModel("name", "zero-or-more", "a"))
    budget = _Budget(DTDLimits(), "instance")
    assert machine.accepts((), budget=budget)
    assert machine.accepts(("a", "a"), budget=budget)
