"""Native JSON values exposed as XDM maps, arrays, atomics, and sequences."""

import math
from decimal import Decimal

import pytest

from pyxsd import xsd_data_types as xsd
from pyxsd.schemaless import JsonParseError, from_data, from_json, json_xdm
from pyxsd.schemaless.json_xdm import json_to_xdm
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap

XSD_NS = "http://www.w3.org/2001/XMLSchema"


def test_nested_arrays_and_null_members_stay_nested():
    sequence = from_data({"a": [[1], None], "n": None}).to_xdm()
    root = sequence[0]
    array = root.get(XdmAtomic.string("a"))[0]
    assert isinstance(array, XdmArray)
    assert isinstance(array.get(1)[0], XdmArray)
    assert array.get(2) == ()
    assert root.contains(XdmAtomic.string("n"))
    assert root.get(XdmAtomic.string("n")) == ()


def test_converter_is_optional_and_keeps_the_native_mapping():
    assert json_to_xdm("x") == (XdmAtomic.string("x"),)
    root = json_to_xdm({"n": 2})[0]
    assert root.get(XdmAtomic.string("n")) == (XdmAtomic.integer(2),)


def test_root_json_values_have_xdm_sequence_semantics():
    assert from_json("null").to_xdm() == ()
    assert isinstance(from_json("[1,2]").to_xdm()[0], XdmArray)
    assert from_json('"x"').to_xdm()[0].type_name.endswith("string")


@pytest.mark.parametrize(
    ("value", "type_local"),
    [
        (True, "boolean"),
        (7, "integer"),
        (Decimal("1.20"), "decimal"),
        (1.5, "double"),
        ("text", "string"),
    ],
)
def test_native_scalars_use_their_exact_xdm_types(value, type_local):
    [item] = from_data(value).to_xdm()
    assert isinstance(item, XdmAtomic)
    assert item.type_name == f"{{{XSD_NS}}}{type_local}"


def test_parsed_numbers_keep_their_exact_native_type():
    root = from_json('{"i": 9007199254740993, "d": 0.1}').to_xdm()[0]
    integer = root.get(XdmAtomic.string("i"))[0]
    decimal = root.get(XdmAtomic.string("d"))[0]
    assert integer.type_name == f"{{{XSD_NS}}}integer"
    assert decimal.type_name == f"{{{XSD_NS}}}decimal"
    assert str(decimal.value) == "0.1"


def test_nested_objects_become_nested_maps_in_input_order():
    root = from_data({"outer": {"inner": {"x": 1}}, "z": 2}).to_xdm()[0]
    outer = root.get(XdmAtomic.string("outer"))[0]
    assert isinstance(outer, XdmMap)
    inner = outer.get(XdmAtomic.string("inner"))[0]
    assert inner.get(XdmAtomic.string("x")) == (XdmAtomic.integer(1),)
    assert root.keys() == (XdmAtomic.string("outer"), XdmAtomic.string("z"))


def test_empty_objects_and_arrays_remain_distinct_items():
    root = from_data({"o": {}, "a": []}).to_xdm()[0]
    empty_map = root.get(XdmAtomic.string("o"))[0]
    empty_array = root.get(XdmAtomic.string("a"))[0]
    assert isinstance(empty_map, XdmMap)
    assert empty_map.size == 0
    assert isinstance(empty_array, XdmArray)
    assert empty_array.size == 0


def test_converter_receives_escaped_pointers_and_may_override_a_scalar():
    calls = []

    def converter(pointer, value):
        calls.append((pointer, value))
        if value == 2:
            return XdmAtomic.string("two")
        return None

    root = json_to_xdm({"a/b": [1, None, {"~k": 2}], "n": None}, converter=converter)[0]

    assert calls == [("/a~1b/0", 1), ("/a~1b/2/~0k", 2)]
    array = root.get(XdmAtomic.string("a/b"))[0]
    assert array.get(1) == (XdmAtomic.integer(1),)
    assert array.get(2) == ()
    member_map = array.get(3)[0]
    assert member_map.get(XdmAtomic.string("~k")) == (XdmAtomic.string("two"),)


def test_converter_may_supply_an_empty_sequence():
    root = json_to_xdm({"x": 1}, converter=lambda pointer, value: ())[0]
    assert root.get(XdmAtomic.string("x")) == ()


def test_converter_receives_the_empty_pointer_for_a_root_scalar():
    seen = []

    def converter(pointer, value):
        seen.append((pointer, value))
        return None

    assert json_to_xdm("x", converter=converter) == (XdmAtomic.string("x"),)
    assert seen == [("", "x")]


def test_values_outside_the_native_model_are_rejected():
    with pytest.raises(TypeError, match="not a native JSON scalar"):
        json_to_xdm({1, 2})  # type: ignore[arg-type]


def test_object_keys_must_be_strings():
    with pytest.raises(TypeError, match="JSON object key must be a string"):
        json_to_xdm({1: "x"})  # type: ignore[arg-type]


def test_direct_xdm_conversion_rejects_cycles_but_accepts_shared_subtrees():
    child = {"n": 1}
    [root] = json_to_xdm([child, child])
    for member in root.members:
        assert member[0].get(XdmAtomic.string("n")) == (XdmAtomic.integer(1),)

    cycle = []
    cycle.append({"next": cycle})
    with pytest.raises(JsonParseError, match="cyclic container"):
        json_to_xdm(cycle)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf], ids=["nan", "inf", "-inf"])
def test_non_finite_floats_are_rejected(value):
    with pytest.raises(TypeError, match="non-finite floats"):
        json_to_xdm(value)


def _accepting_converter(calls):
    """A converter that records its calls and always replaces the value."""

    def converter(pointer, value):
        calls.append((pointer, value))
        return XdmAtomic.string("replacement")

    return converter


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf], ids=["nan", "inf", "-inf"])
def test_invalid_floats_are_rejected_before_the_converter(value):
    calls = []
    with pytest.raises(TypeError, match="non-finite floats"):
        json_to_xdm(value, converter=_accepting_converter(calls))
    assert calls == []


@pytest.mark.parametrize(
    "value",
    [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")],
    ids=["nan", "inf", "-inf"],
)
def test_invalid_decimals_are_rejected_before_the_converter(value):
    calls = []
    with pytest.raises(TypeError, match="finite"):
        json_to_xdm(value, converter=_accepting_converter(calls))
    assert calls == []


@pytest.mark.parametrize("value", [object(), {1, 2}], ids=["object", "set"])
def test_unsupported_objects_are_rejected_before_the_converter(value):
    calls = []
    with pytest.raises(TypeError, match="not a native JSON scalar"):
        json_to_xdm(value, converter=_accepting_converter(calls))  # type: ignore[arg-type]
    assert calls == []


def test_reverse_conversion_preserves_a_schema_derived_integer():
    class DerivedInteger(xsd.PositiveInteger):
        name = "customInteger"

    number = 9007199254740993
    item = XdmAtomic(DerivedInteger(number), "{urn:test}customInteger", DerivedInteger)
    converted = json_xdm.xdm_to_native((item,))
    assert type(converted) is int
    assert converted == number


@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")])
def test_reverse_conversion_rejects_a_nonfinite_decimal_payload(value):
    item = XdmAtomic(value, f"{{{XSD_NS}}}decimal")
    with pytest.raises(ValueError, match="decimal"):
        json_xdm.xdm_to_native((item,))


@pytest.mark.parametrize(
    ("key", "type_local"),
    [
        (XdmAtomic(42, f"{{{XSD_NS}}}string"), "string"),
        (XdmAtomic.untyped_atomic("k"), "untypedAtomic"),
    ],
)
def test_reverse_conversion_rejects_keys_other_than_xs_string_values(key, type_local):
    with pytest.raises(ValueError, match=f"map key.*{type_local}"):
        json_xdm.xdm_to_native((XdmMap([(key, ())]),))


def test_reverse_conversion_accepts_an_untyped_atomic_with_native_storage():
    assert json_xdm.xdm_to_native((XdmAtomic.untyped_atomic("text"),)) == "text"


def test_reverse_conversion_rejects_an_integer_with_a_boolean_payload():
    item = XdmAtomic(True, f"{{{XSD_NS}}}integer")
    with pytest.raises(ValueError, match="integer"):
        json_xdm.xdm_to_native((item,))


def test_reverse_conversion_accepts_deep_array_members():
    depth = 2000
    sequence = ()
    for _ in range(depth):
        sequence = (XdmArray([sequence]),)

    value = json_xdm.xdm_to_native(sequence)
    for _ in range(depth):
        assert isinstance(value, list)
        [value] = value
    assert value is None
