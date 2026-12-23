"""Published operations use Python winners and check their wire contracts."""

from __future__ import annotations

import importlib
import os
import runpy
import subprocess
import sys
import typing
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal, InvalidOperation, localcontext
from io import StringIO
from typing import NotRequired, Required, TypedDict

import pytest

from pyxsd import LexicalValue


def test_publication_uses_winner():
    from pyxsd import Extensions, operation

    class Base:
        @operation
        def contains_point(self, x: float, y: float) -> bool:
            raise AssertionError("shadowed declaration")

    class Shape(Base):
        @operation
        def contains_point(self, x: float, y: float = 2.0) -> bool:
            """Test a local point.

            :example: contains_point(x=1, y=2)
            """
            return x == y

        @property
        def width(self):
            raise AssertionError("descriptor was evaluated")

        @operation
        def _contains_point(self, x: object) -> object:
            raise AssertionError("private declaration")

        def ordinary(self, *args):
            return args

    class Private:
        def contains_point(self, *args):
            return args

    registry = Extensions()
    registry.for_type("Shape", Base)
    registry.for_type("Shape", Shape)
    inventory = registry.describe()
    names = tuple(spec.name for spec in inventory.operations)
    assert names == ("contains_point",)
    spec = inventory.operations[0]
    parameters = tuple(parameter.name for parameter in spec.parameters)
    assert parameters == ("x", "y")
    assert spec.declaration.endswith(".Shape.contains_point")
    assert spec.documentation == "Test a local point."
    assert spec.examples == ("contains_point(x=1, y=2)",)
    assert spec.parameters[0].required
    assert spec.parameters[1].default == 2.0
    assert not spec.parameters[1].required
    assert spec.selector.receiver == "direct"
    assert spec.selector.bindings == ("xsd",)
    assert inventory.rules == inventory.prerequisites == ()
    assert {member.name: member.kind for member in inventory.members} == {
        "contains_point": "method",
        "ordinary": "method",
        "width": "property",
    }
    with pytest.raises(FrozenInstanceError):
        spec.name = "changed"

    registry.for_type("Shape", Private)
    assert registry.describe().operations == ()
    assert inventory.operations == (spec,)


def test_inherited_declarations_follow_combined_mro():
    from pyxsd import Extensions, operation

    class Base:
        def label(self):
            return "base"

    class Left(Base):
        pass

    class Right(Base):
        @operation
        def label(self) -> str:
            return "right"

    registry = Extensions()
    registry.for_pointer("", mixin=Right)
    registry.for_pointer("", mixin=Left)
    registry.for_pointer("", mixin=Left)
    registry.for_pointer("/different", mixin=Base)
    (spec,) = registry.describe().operations
    assert spec.declaration.endswith(".Right.label")
    assert spec.selector.receiver == "view"
    assert spec.selector.arguments == ("",)

    # An attribute override in the winning class hides the callable too.
    class Width:
        @property
        def label(self):
            raise AssertionError("descriptor was evaluated")

    registry.for_pointer("", mixin=Width)
    assert registry.describe().operations == ()


def test_inventory_fails_on_incompatible_mro_without_running_class_hooks():
    from pyxsd import Extensions

    class Base:
        def __init_subclass__(cls, **kwargs):
            assert cls.__name__ == "Derived"

    class Derived(Base):
        def label(self):
            return "base"

    registry = Extensions()
    registry.for_type("Shape", Derived)
    assert [member.name for member in registry.describe().members] == ["label"]
    registry.for_type("Shape", Base)
    with pytest.raises(TypeError, match="inconsistent mixin MRO"):
        registry.describe()


def test_operation_accepts_only_plain_synchronous_functions():
    from pyxsd import operation

    async def async_func(receiver) -> str:
        return str(receiver)

    def generator(receiver):
        yield receiver

    async def async_generator(receiver):
        yield receiver

    for value in (str, async_func, generator, async_generator):
        with pytest.raises(TypeError, match="synchronous function"):
            operation(value)


def test_inventory_does_not_access_arbitrary_attribute_descriptors():
    from pyxsd import Extensions, operation

    class Descriptor:
        @property
        def __class__(self):
            raise AssertionError("descriptor's class was evaluated")

        def __get__(self, instance, owner):
            raise AssertionError("descriptor was evaluated")

    class Shape:
        @operation
        def label(self) -> str:
            return "shape"

    class Override:
        label = Descriptor()

    registry = Extensions()
    registry.for_type("Shape", Shape)
    registry.for_type("Shape", Override)
    assert registry.describe().operations == ()
    (member,) = registry.describe().members
    assert member.kind == "attribute"


def test_register_free_function_reuses_snapshot_selection():
    import pyxsd
    from pyxsd import (
        ExtensionInventory,
        Extensions,
        ExtensionSelector,
        OperationSpec,
        Schema,
        operation,
    )
    from pyxsd.operations import OperationParameter, OperationType

    def label(node, /, *, text: str = "sample") -> str:
        return f"{node.kind}:{text}"

    assert operation(label) is label
    registry = Extensions()
    selector = ExtensionSelector("for_type", ("Shape",), True, "direct")
    assert registry.register_operation(selector, label) is None
    copied = Extensions()
    copied.include(registry)
    snapshot = copied.snapshot("xsd")
    (record,) = snapshot.registrations
    assert record.selector == selector
    assert record.mixin.label is label
    er = type("Type", (), {"name": "Shape"})()
    assert copied.mixins_for(er) == (record.mixin,)
    inventory = copied.describe()
    (spec,) = inventory.operations
    assert isinstance(inventory, ExtensionInventory)
    assert isinstance(spec, OperationSpec)
    assert isinstance(spec.parameters[0], OperationParameter)
    assert isinstance(spec.result, OperationType)
    assert spec.declaration.endswith(".label")
    assert spec.validate_arguments({}) == {}
    assert spec.validate_arguments({"text": "prefix"}) == {"text": "prefix"}
    assert spec.validate_result("prefix") == "prefix"
    assert spec.documentation == "" and spec.examples == ()
    schema = Schema.compile(
        StringIO("""
        <xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
          <xs:complexType name="Shape"><xs:attribute name="kind" type="xs:string"/></xs:complexType>
          <xs:element name="shape" type="Shape"/>
        </xs:schema>
    """),
        extensions=copied,
    )
    root = schema.parse(StringIO('<shape kind="rect"/>')).root
    assert root.label() == "rect:sample"
    from pyxsd import operations

    for name in operations.__all__:
        assert name in pyxsd.__all__
        assert getattr(pyxsd, name) is getattr(operations, name)

    with pytest.raises(TypeError, match="decorated"):
        registry.register_operation(selector, lambda node: node)
    with pytest.raises(ValueError, match="public"):

        @operation
        def _private(node) -> str:
            return ""

        registry.register_operation(selector, _private)
    with pytest.raises(ValueError, match="selector"):
        registry.register_operation(replace(selector, kind="unrecognized"), label)
    with pytest.raises(ValueError, match="selector"):
        registry.register_operation(replace(selector, receiver="view"), label)
    with pytest.raises(TypeError, match="selector"):
        registry.register_operation("Shape", label)  # type: ignore[arg-type]
    assert registry.describe() == inventory


@pytest.mark.parametrize(
    ("kind", "arguments", "binding", "receiver"),
    [
        ("for_element", ("rect", "view"), "rng", "direct"),
        ("for_kind", ("complexType", "Base"), "xsd", "direct"),
        ("for_node", ("/rect", None), "xml", "direct"),
        ("for_pointer", ("/rect",), "json", "view"),
    ],
)
def test_free_function_uses_selector_keyword_arguments(kind, arguments, binding, receiver):
    from pyxsd import Extensions, ExtensionSelector, operation

    @operation
    def text(node) -> str:
        return str(node)

    selector = ExtensionSelector(kind, arguments, False, receiver)
    registry = Extensions()
    registry.register_operation(selector, text)
    assert registry.snapshot(binding).registrations[0].selector == selector
    assert registry.describe().operations[0].selector == selector


@pytest.mark.parametrize(
    "signature",
    [
        "(self, value: object) -> str",
        "(self, value: Unknown) -> str",
        "(self, value: int | str) -> str",
        "(self, value: list) -> str",
        "(self, value: list[int, str]) -> str",
        "(self, value: list[object]) -> str",
        "(self, value: dict[str, object]) -> str",
        "(self, value: tuple[int, ...]) -> str",
        "(self, value: 'not valid annotation !') -> str",
        "(self, value: 'missing.attr') -> str",
        "(self, value) -> str",
        "(self, value: int)",
        "(self, value: int, /) -> str",
        "(self, *value: int) -> str",
        "(self, **value: int) -> str",
        "(*, self) -> str",
        "() -> str",
        "(self=None) -> str",
        "(self, value: str = 5) -> str",
        "(self, value: float = float('inf')) -> str",
        "(self, value: Decimal = Decimal('NaN')) -> str",
        "(self, value: int = True) -> str",
        "(self, value: tuple[int, str] = (1,)) -> str",
    ],
)
def test_invalid_contract_fails_at_publication(signature):
    from pyxsd import Extensions, operation

    namespace = {"operation": operation, "Decimal": Decimal}
    exec(
        f"class Shape:\n @operation\n def check{signature}: ...",
        namespace,
    )
    registry = Extensions()
    registry.for_type("Shape", namespace["Shape"])
    with pytest.raises(TypeError, match="check"):
        registry.describe()


def test_annotation_expressions_and_predicates_are_not_run():
    from pyxsd import Extensions, operation

    def forbidden():
        raise AssertionError("annotation evaluated")

    class Example:
        @operation
        def preview(self, n: forbidden()) -> str:
            return str(n)

    class Hidden:
        preview = "local member"

    class Predicate:
        def __call__(self, node):
            raise AssertionError("predicate evaluated")

        def __repr__(self):
            raise AssertionError("predicate stringified")

        def __eq__(self, other):
            raise AssertionError("predicate compared")

    predicate = Predicate()
    registry = Extensions()
    registry.where(predicate, Example)
    with pytest.raises(TypeError, match="annotation"):
        registry.describe()
    registry.where(predicate, Hidden)
    registry.where(Predicate(), Hidden)
    inventory = registry.describe()
    assert inventory.operations == ()
    assert "0x" not in repr(inventory)
    assert [member.selector.arguments for member in inventory.members] == [
        ("predicate",),
        ("predicate",),
    ]
    assert inventory.members[0].registration != inventory.members[1].registration
    assert callable(forbidden)


class Point(TypedDict):
    """One point in local coordinates."""

    x: int
    label: NotRequired[str]


class Options(Point, total=False):
    radius: Required[float]
    note: str


class RecursiveRecord(TypedDict):
    child: NotRequired[RecursiveRecord]


def test_eager_annotations_resolve_forward_references_and_typed_aliases():
    from pyxsd import Extensions, operation

    @operation
    def shapes(receiver, eager, stringized):
        return eager, stringized

    shapes.__annotations__ = {
        "eager": list[typing.ForwardRef("Point")],
        "stringized": "typing.Tuple[int, typing.List[str]]",
        "return": tuple[int | None, list[str]],
    }
    registry = Extensions()
    registry.for_type("Shape", type("Mixin", (), {"shapes": shapes}))
    (spec,) = registry.describe().operations
    assert spec.validate_arguments({"eager": [{"x": 9}], "stringized": [1, ["text"]]}) == {
        "eager": [{"x": 9}],
        "stringized": (1, ["text"]),
    }
    assert spec.validate_result((None, ["text"])) == [None, ["text"]]


@pytest.mark.parametrize("nested", [False, True])
def test_unsupported_annotation_objects_are_not_inspected(nested):
    from pyxsd import Extensions, operation

    class Hostile:
        @property
        def __class__(self):
            raise AssertionError("annotation object inspected")

    @operation
    def show(receiver):
        return receiver

    value = Hostile()
    show.__annotations__ = {"return": list[value] if nested else value}
    registry = Extensions()
    registry.for_type("Shape", type("Mixin", (), {"show": show}))
    with pytest.raises(TypeError, match="unsupported or missing annotation"):
        registry.describe()


def test_typed_records_keep_inherited_field_obligations():
    from pyxsd import Extensions, operation

    class Shape:
        @operation
        def show(self, value: Options) -> Options:
            return value

    registry = Extensions()
    registry.for_type("Shape", Shape)
    (spec,) = registry.describe().operations
    assert spec.validate_arguments({"value": {"x": 1, "radius": 2, "note": "ok"}}) == {
        "value": {"x": 1, "radius": 2.0, "note": "ok"}
    }
    assert spec.validate_result({"x": 1, "radius": 2}) == {"x": 1, "radius": 2.0}
    for value, key in (({"x": 1}, "radius"), ({"radius": 2}, "x")):
        with pytest.raises(TypeError, match=f"missing record field '{key}'"):
            spec.validate_result(value)
    with pytest.raises(TypeError, match="mapping"):
        spec.validate_arguments([("value", {"x": 1, "radius": 2})])
    with pytest.raises(TypeError, match="field"):
        spec.validate_result({"x": 1, "radius": 2, 0: "not a string"})


@pytest.mark.skipif(sys.version_info >= (3, 14), reason="eager TypedDict annotation storage")
def test_eager_typed_record_annotations_handle_required_and_optional_fields():
    from pyxsd import Extensions, operation

    namespace = {
        "TypedDict": TypedDict,
        "NotRequired": NotRequired,
        "eager_ref": typing.ForwardRef("int"),
        "__name__": __name__,
    }
    exec(
        compile(
            "class Record(TypedDict):\n    x: eager_ref\n    note: NotRequired[str]\n",
            "<eager operation record>",
            "exec",
            dont_inherit=True,
        ),
        namespace,
    )

    @operation
    def show(receiver):
        return receiver

    show.__annotations__["return"] = namespace["Record"]
    registry = Extensions()
    registry.for_type("Shape", type("Mixin", (), {"show": show}))
    (spec,) = registry.describe().operations
    assert spec.validate_result({"x": 10}) == {"x": 10}
    assert spec.validate_result({"x": 10, "note": "label"}) == {"x": 10, "note": "label"}
    with pytest.raises(TypeError, match="missing record field 'x'"):
        spec.validate_result({"note": "label"})


def test_inherited_record_annotations_keep_their_defining_module(tmp_path, monkeypatch):
    (tmp_path / "operation_record_base.py").write_text(
        "from __future__ import annotations\n"
        "from typing import TypedDict\n"
        "Scalar = str\n"
        "class Parent(TypedDict):\n"
        "    title: Scalar\n"
    )
    (tmp_path / "operation_record_child.py").write_text(
        "from __future__ import annotations\n"
        "from pyxsd import Extensions, operation\n"
        "from operation_record_base import Parent\n"
        "Scalar = int\n"
        "class Child(Parent):\n"
        "    count: Scalar\n"
        "class Mixin:\n"
        "    @operation\n"
        "    def get(self) -> Child:\n"
        "        return {'title': 'line', 'count': 2}\n"
        "registry = Extensions()\n"
        "registry.for_type('Shape', Mixin)\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module("operation_record_child")
    try:
        (spec,) = module.registry.describe().operations
        assert spec.validate_result(module.Mixin().get()) == {"title": "line", "count": 2}
    finally:
        sys.modules.pop("operation_record_child", None)
        sys.modules.pop("operation_record_base", None)


def test_recursive_typed_record_has_no_implicit_open_contract():
    from pyxsd import Extensions, operation

    class Shape:
        @operation
        def show(self) -> RecursiveRecord:
            return {}

    registry = Extensions()
    registry.for_type("Shape", Shape)
    with pytest.raises(TypeError, match="recursive TypedDict annotation"):
        registry.describe()


def test_defaults_are_detached_and_canonical():
    from pyxsd import Extensions, operation

    namespace = {"operation": operation, "typing": typing, "Decimal": Decimal}
    exec(
        "class Shape:\n"
        " @operation\n"
        " def show(self, values: typing.Optional[list[int]] = [1], "
        "exact: Decimal = Decimal('-0.00'), unset: str | None = None) -> tuple[()]: ...",
        namespace,
    )
    registry = Extensions()
    registry.for_type("Shape", namespace["Shape"])
    (spec,) = registry.describe().operations
    values, exact, unset = spec.parameters
    default = values.default
    assert default == [1]
    default.append(2)
    assert values.default == [1]
    assert exact.default == "-0.00"
    assert unset.default_json == "null" and not unset.required
    assert spec.validate_arguments({"values": None, "exact": "+.5e+2"}) == {
        "values": None,
        "exact": Decimal("5E+1"),
    }
    assert spec.validate_result(()) == []
    with localcontext() as context:
        context.traps[InvalidOperation] = False
        context.clear_flags()
        with pytest.raises(TypeError, match="finite decimal"):
            spec.validate_arguments({"exact": "1e99999999999999999999"})
        assert not context.flags[InvalidOperation]


@pytest.mark.skipif(sys.version_info < (3, 14), reason="native deferred annotations")
def test_native_deferred_annotations_use_source_without_running_expressions(tmp_path):
    module = tmp_path / "deferred_operations.py"
    module.write_text(
        "from pyxsd import Extensions, operation\n"
        "def forbidden():\n"
        "    raise AssertionError('deferred annotation ran')\n"
        "class Shape:\n"
        "    @operation\n"
        "    def measure(self, points: list[float], scale: int = 1) -> float:\n"
        "        return sum(points) * scale\n"
        "    @operation\n"
        "    def forbidden_annotation(self, n: forbidden()) -> bool:\n"
        "        return False\n"
        "    @operation\n"
        "    def no_result_annotation(self, n: int):\n"
        "        return n\n"
    )
    namespace = runpy.run_path(str(module))
    registry = namespace["Extensions"]()
    shape = namespace["Shape"]
    registry.for_type("Shape", shape)
    with pytest.raises(TypeError, match="annotation"):
        registry.describe()
    del shape.forbidden_annotation
    with pytest.raises(TypeError, match="annotation"):
        registry.describe()
    del shape.no_result_annotation
    (spec,) = registry.describe().operations
    assert spec.validate_arguments({"points": [1, 2.5], "scale": 2}) == {
        "points": [1.0, 2.5],
        "scale": 2,
    }
    assert spec.validate_result(7.0) == 7.0

    dynamic = {}
    exec(
        compile(
            "def dynamic(self, n: int) -> int: return n", "<dynamic>", "exec", dont_inherit=True
        ),
        dynamic,
    )
    namespace["operation"](dynamic["dynamic"])
    registry.for_type("Other", type("Other", (), {"dynamic": dynamic["dynamic"]}))
    with pytest.raises(TypeError, match="annotation source unavailable"):
        registry.describe()


def test_wire_contracts_normalize_nested_data_without_loss():
    from pyxsd import Extensions, operation

    class Shape:
        @operation
        def sample(
            self, values: list[Decimal | None], *, anchor: tuple[float, int] = (1.0, 2)
        ) -> tuple[Point, Decimal, None]:
            return {"x": anchor[1]}, Decimal("336.90"), None

    registry = Extensions()
    registry.for_element("shape", mixin=Shape, fallback="view")
    (spec,) = registry.describe().operations
    assert spec.selector.arguments == ("shape", "view")
    assert spec.validate_arguments({"values": ["336.90", None], "anchor": [1, 2]}) == {
        "values": [Decimal("336.90"), None],
        "anchor": (1.0, 2),
    }
    assert spec.validate_result(({"x": 2}, Decimal("336.90"), None)) == [
        {"x": 2},
        "336.90",
        None,
    ]
    assert spec.validate_result(({"x": 2, "label": "first"}, Decimal("1E+20"), None)) == [
        {"x": 2, "label": "first"},
        "1E+20",
        None,
    ]
    for arguments in (
        {},
        {"values": [], "bogus": 1},
        {"values": "336.90"},
        {"values": ["NaN"]},
        {"values": ["1_000"]},
        {"values": [336.90]},
        {"values": ["1e99999999999999999999"]},
        {"values": [], "anchor": [float("nan"), 2]},
        {"values": [], "anchor": [10**1000, 2]},
        {"values": [], "anchor": ["1", 2]},
        {"values": [], "anchor": [1, True]},
        {"values": [], "anchor": [1]},
    ):
        with pytest.raises(TypeError, match="argument"):
            spec.validate_arguments(arguments)
    for result in (
        [{"x": 2}, Decimal("1"), None],
        ({}, Decimal("1"), None),
        ({"x": True}, Decimal("1"), None),
        ({"x": 1, "extra": 2}, Decimal("1"), None),
        ({"x": 2}, 1, None),
        ({"x": 2}, Decimal("Infinity"), None),
        ({"x": 2}, Decimal("1"), object()),
        ([], Decimal("1"), None),
    ):
        with pytest.raises(TypeError, match="result"):
            spec.validate_result(result)


def test_recursive_lexical_contract_preserves_strings_and_list_order():
    from pyxsd import Extensions, operation

    class Invoice:
        @operation
        def invoice_lines(self) -> LexicalValue:
            return [
                {"amount": "336.9", "parts": [{"key": "A"}, {"key": "B"}]},
                {"amount": "336.90", "scalar": [None, False, 3, 2.25]},
            ]

    registry = Extensions()
    registry.for_type("InvoiceType", Invoice)
    (spec,) = registry.describe().operations
    expected = [
        {"amount": "336.9", "parts": [{"key": "A"}, {"key": "B"}]},
        {"amount": "336.90", "scalar": [None, False, 3, 2.25]},
    ]
    result = Invoice().invoice_lines()
    assert spec.validate_result(result) == expected
    assert spec.validate_result(result) is not result
    shared = ["01"]
    assert spec.validate_result([shared, shared]) == [["01"], ["01"]]
    recursive_list: list = []
    recursive_list.append(recursive_list)
    recursive_dict: dict = {}
    recursive_dict["node"] = recursive_dict
    nested: LexicalValue = "leaf"
    for _ in range(100):
        nested = [nested]
    for value, reason in (
        (recursive_list, "cycle"),
        (recursive_dict, "cycle"),
        (nested, "depth"),
        ({1: "text"}, "string"),
        (object(), "lexical"),
        (float("inf"), "finite"),
        (Decimal("1.2"), "lexical"),
        ((1, 2), "lexical"),
    ):
        with pytest.raises(TypeError, match=reason):
            spec.validate_result(value)


def test_inventory_is_stable_across_independent_processes():
    script = """
from pyxsd import Extensions, operation

class Shape:
    @operation
    def area(self, factor: float = 1.0) -> float:
        return 1.0

extensions = Extensions()
extensions.where(lambda _: True, Shape)
print(extensions.describe())
"""
    outputs = [
        subprocess.check_output(
            [sys.executable, "-c", script],
            text=True,
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
        )
        for seed in (7, 82)
    ]
    assert outputs[0] == outputs[1]
    assert "__main__.Shape.area" in outputs[0] and "0x" not in outputs[0]
