"""Native TOML values exposed as XDM maps, arrays, and atomics."""

import math
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import MappingProxyType

import pytest

from pyxsd import xsd_data_types as xsd
from pyxsd.schemaless import TomlParseError, TypePolicy, from_toml, from_toml_data, toml_xdm
from pyxsd.schemaless.toml_xdm import _scalar_text, toml_to_xdm
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap
from pyxsd.xdm.nodes import XdmNode

XSD_NS = "http://www.w3.org/2001/XMLSchema"

_TEMPORAL_ADAPTERS = {"dateTime": "xs:dateTime", "date": "xs:date", "time": "xs:time"}


def _member(sequence, key):
    """Return the one item a converted table stores under *key*."""
    [item] = sequence[0].get(XdmAtomic.string(key))
    return item


def _sequences(sequence):
    """Yield *sequence* and every sequence nested below it."""
    stack = [sequence]
    while stack:
        head = stack.pop()
        yield head
        for item in head:
            if isinstance(item, XdmMap):
                stack.extend(value for _, value in item.entries)
            elif isinstance(item, XdmArray):
                stack.extend(item.members)


def test_native_scalars_become_maps_arrays_and_exact_xdm_types():
    root = from_toml(
        "i = 2\nf = inf\nb = true\n"
        "offset = 1979-05-27T07:32:00Z\n"
        "local = 1979-05-27T07:32:00\n"
        "day = 1979-05-27\nclock = 07:32:00\n"
    ).to_xdm()[0]
    expected = {
        "i": "integer",
        "f": "double",
        "b": "boolean",
        "offset": "dateTime",
        "local": "dateTime",
        "day": "date",
        "clock": "time",
    }
    assert isinstance(root, XdmMap)
    for key, local in expected.items():
        item = root.get(XdmAtomic.string(key))[0]
        assert item.type_name == f"{{{XSD_NS}}}{local}"
    # The built-in adapters carry an xs:dateTime as its lexical value; the
    # native datetime it decodes to has no offset for a local value.
    assert root.get(XdmAtomic.string("local"))[0].value.to_datetime().utcoffset() is None
    assert root.get(XdmAtomic.string("offset"))[0].value.to_datetime().utcoffset() == timedelta(0)


def test_the_root_is_one_map_even_when_the_table_is_empty():
    for table in ({}, {"empty": {}}):
        sequence = toml_to_xdm(table)
        assert type(sequence) is tuple and len(sequence) == 1
        assert isinstance(sequence[0], XdmMap)
    assert toml_to_xdm({})[0].size == 0
    assert from_toml("").to_xdm()[0].size == 0
    assert toml_to_xdm({"empty": {}})[0].get(XdmAtomic.string("empty"))[0].size == 0


def test_nested_tables_and_arrays_keep_their_nesting():
    root = toml_to_xdm({"a": [[1], {"b": []}, {}], "t": {"u": {"v": "x"}}})[0]
    array = root.get(XdmAtomic.string("a"))[0]
    assert isinstance(array, XdmArray) and array.size == 3
    assert all(len(member) == 1 for member in array.members)
    [inner] = array.get(1)
    assert isinstance(inner, XdmArray) and inner.get(1) == (XdmAtomic.integer(1),)
    [member_table] = array.get(2)
    assert isinstance(member_table, XdmMap)
    [empty_array] = member_table.get(XdmAtomic.string("b"))
    assert isinstance(empty_array, XdmArray) and empty_array.size == 0
    [empty_table] = array.get(3)
    assert isinstance(empty_table, XdmMap) and empty_table.size == 0
    nested = root.get(XdmAtomic.string("t"))[0].get(XdmAtomic.string("u"))[0]
    assert isinstance(nested, XdmMap)
    assert nested.get(XdmAtomic.string("v")) == (XdmAtomic.string("x"),)


def test_table_keys_are_xs_string_values_in_host_order():
    table: dict[str, object] = {"z": 1, "a/b": 2, "~": 3, "": 4, "ünïcode": 5}
    root = toml_to_xdm(table)[0]
    assert [str(key) for key, _ in root.entries] == ["z", "a/b", "~", "", "ünïcode"]
    assert all(key.type_name == f"{{{XSD_NS}}}string" for key, _ in root.entries)
    assert root.get(XdmAtomic.string("a/b")) == (XdmAtomic.integer(2),)
    assert root.get(XdmAtomic.string("~")) == (XdmAtomic.integer(3),)
    assert root.get(XdmAtomic.string("")) == (XdmAtomic.integer(4),)
    assert root.get(XdmAtomic.string("absent")) == ()


def test_integers_booleans_and_strings_keep_their_exact_kinds():
    doc = from_toml(
        "i = 9223372036854775807\nn = -9223372036854775808\n"
        'b = true\noff = false\ns = ""\nflag = 1\ntext = "a\\nb"\n'
    )
    largest = _member(doc.to_xdm(), "i")
    assert largest == XdmAtomic.integer(2**63 - 1)
    assert _member(doc.to_xdm(), "n").value == -(2**63)
    on = _member(doc.to_xdm(), "b")
    assert on == XdmAtomic.boolean(True)
    assert on.datatype is xsd.Boolean
    # Python's bool is an int; XDM xs:boolean is not xs:integer.
    assert on != XdmAtomic.integer(1)
    assert _member(doc.to_xdm(), "off") == XdmAtomic.boolean(False)
    assert _member(doc.to_xdm(), "off") != XdmAtomic.integer(0)
    flag = _member(doc.to_xdm(), "flag")
    assert flag == XdmAtomic.integer(1)
    assert flag != XdmAtomic.boolean(True)
    assert _member(doc.to_xdm(), "s") == XdmAtomic.string("")
    assert _member(doc.to_xdm(), "text") == XdmAtomic.string("a\nb")
    assert _member(from_toml_data({"k": "ünïcode"}).to_xdm(), "k") == XdmAtomic.string("ünïcode")


@pytest.mark.parametrize(
    ("token", "lexical"),
    [("nan", "NaN"), ("inf", "INF"), ("-inf", "-INF")],
)
def test_non_finite_floats_are_xs_double_items(token, lexical):
    [item] = from_toml(f"f = {token}").to_xdm()[0].get(XdmAtomic.string("f"))
    assert item.type_name == f"{{{XSD_NS}}}double"
    assert item.datatype is xsd.Double
    assert item.lexical == lexical
    assert item.string_value == lexical
    native = float(item.value)
    if token == "nan":
        assert math.isnan(native)
    else:
        assert native == (math.inf if token == "inf" else -math.inf)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf], ids=["nan", "inf", "-inf"])
def test_host_non_finite_floats_convert_like_parsed_ones(value):
    [item] = from_toml_data({"f": value}).to_xdm()[0].get(XdmAtomic.string("f"))
    assert item.type_name == f"{{{XSD_NS}}}double"
    native = float(item.value)
    if math.isnan(value):
        assert math.isnan(native)
    else:
        assert native == value


@pytest.mark.parametrize("value", [0.0, -0.0, 1.5, 0.1, 1e300, 5e-324, 2.0, 1e-5])
def test_finite_floats_stay_exact_xs_double_values(value):
    [item] = from_toml_data({"f": value}).to_xdm()[0].get(XdmAtomic.string("f"))
    assert item.type_name == f"{{{XSD_NS}}}double"
    assert float(item.value).hex() == value.hex()
    assert math.copysign(1.0, float(item.value)) == math.copysign(1.0, value)
    assert item == XdmAtomic.double(value)


def test_a_parsed_float_is_the_same_xs_double_as_its_binary64_value():
    [item] = from_toml("f = 0.1\ng = 1e300\nz = -0.0\n").to_xdm()[0].get(XdmAtomic.string("f"))
    assert item == XdmAtomic.double(0.1)
    assert float(item.value).hex() == (0.1).hex()


@pytest.mark.parametrize(
    ("text", "local", "lexical", "native"),
    [
        (
            "1979-05-27T07:32:00Z",
            "dateTime",
            "1979-05-27T07:32:00Z",
            datetime(1979, 5, 27, 7, 32, tzinfo=UTC),
        ),
        (
            "1979-05-27T07:32:00+00:00",
            "dateTime",
            "1979-05-27T07:32:00Z",
            datetime(1979, 5, 27, 7, 32, tzinfo=UTC),
        ),
        (
            "1979-05-27T07:32:00.500000+05:30",
            "dateTime",
            "1979-05-27T07:32:00.500000+05:30",
            datetime(
                1979, 5, 27, 7, 32, 0, 500000, tzinfo=timezone(timedelta(hours=5, minutes=30))
            ),
        ),
        (
            "1979-05-27T07:32:00-14:00",
            "dateTime",
            "1979-05-27T07:32:00-14:00",
            datetime(1979, 5, 27, 7, 32, tzinfo=timezone(-timedelta(hours=14))),
        ),
        ("1979-05-27T07:32:00", "dateTime", "1979-05-27T07:32:00", datetime(1979, 5, 27, 7, 32)),
        ("1979-05-27", "date", "1979-05-27", date(1979, 5, 27)),
        ("07:32:00", "time", "07:32:00", time(7, 32)),
        ("07:32:00.123456", "time", "07:32:00.123456", time(7, 32, 0, 123456)),
    ],
)
def test_temporal_values_keep_their_native_kind_and_offset_presence(text, local, lexical, native):
    [item] = from_toml(f"at = {text}").to_xdm()[0].get(XdmAtomic.string("at"))
    assert item.type_name == f"{{{XSD_NS}}}{local}"
    assert str(item.value) == lexical
    # The item is exactly what the existing built-in adapter builds.
    adapter = TypePolicy.resolve(_TEMPORAL_ADAPTERS[local])
    assert item == adapter.to_xdm(adapter.parse(lexical))
    assert item.datatype is getattr(
        xsd, {"dateTime": "DateTime", "date": "Date", "time": "Time"}[local]
    )
    if isinstance(native, datetime):
        assert item.value.to_datetime() == native
        assert item.value.to_datetime().utcoffset() == native.utcoffset()
    elif isinstance(native, date):
        assert item.value.to_date() == native
    else:
        assert item.value.to_time() == native
        assert item.value.to_time().tzinfo is None


def test_host_temporal_values_convert_like_parsed_ones():
    table: dict[str, object] = {
        "offset": datetime(1979, 5, 27, 7, 32, tzinfo=UTC),
        "local": datetime(1979, 5, 27, 7, 32),
        "day": date(1979, 5, 27),
        "clock": time(7, 32),
    }
    sequence = from_toml_data(table).to_xdm()
    assert _member(sequence, "offset") == _member(
        from_toml("offset = 1979-05-27T07:32:00Z").to_xdm(), "offset"
    )
    assert _member(sequence, "local") == _member(
        from_toml("local = 1979-05-27T07:32:00").to_xdm(), "local"
    )
    assert _member(sequence, "day") == _member(from_toml("day = 1979-05-27").to_xdm(), "day")
    assert _member(sequence, "clock") == _member(from_toml("clock = 07:32:00").to_xdm(), "clock")


@pytest.mark.parametrize(
    ("offset", "lexical"),
    [
        ("-23:59", "1979-05-28T07:31:00Z"),
        ("-14:01", "1979-05-27T21:33:00Z"),
        ("+14:01", "1979-05-26T17:31:00Z"),
        ("+23:59", "1979-05-26T07:33:00Z"),
    ],
)
def test_an_offset_beyond_the_xsd_range_is_the_same_instant_in_utc(offset, lexical):
    value = datetime.fromisoformat(f"1979-05-27T07:32:00{offset}")
    for sequence in (
        from_toml_data({"at": value}).to_xdm(),
        from_toml(f"at = 1979-05-27T07:32:00{offset}").to_xdm(),
    ):
        [item] = sequence[0].get(XdmAtomic.string("at"))
        assert item.type_name == f"{{{XSD_NS}}}dateTime"
        assert str(item.value) == lexical
        # Still an instant with an offset, and the same instant.
        assert item.value.to_datetime() == value
        assert item.value.to_datetime().utcoffset() == timedelta(0)


def test_to_xdm_is_one_map_without_xml_wrappers_or_null_members():
    doc = from_toml('a = [[], {}]\n[t]\nx = ""\nlist = [0, [false]]\n')
    sequence = doc.to_xdm()
    assert type(sequence) is tuple and len(sequence) == 1
    assert isinstance(sequence[0], XdmMap)
    assert sequence is not doc.to_xdm()
    visited = list(_sequences(sequence))
    # The root sequence, every table value, and every array member.
    assert len(visited) == 10
    # TOML has no null: no value is ever the empty sequence.
    assert all(len(member) == 1 for member in visited)
    items = [item for member in visited for item in member]
    assert not any(isinstance(item, XdmNode) for item in items)
    for document in ("", "a = 1"):
        [root] = from_toml(document).to_xdm()
        assert isinstance(root, XdmMap)


def test_converter_is_optional_and_keeps_the_native_mapping():
    root = toml_to_xdm({"n": 2})[0]
    assert root.get(XdmAtomic.string("n")) == (XdmAtomic.integer(2),)
    assert toml_to_xdm({"n": 2}, None)[0].get(XdmAtomic.string("n")) == (XdmAtomic.integer(2),)


def test_converter_receives_escaped_pointers_and_may_replace_a_scalar():
    calls = []
    when = datetime(1979, 5, 27, 7, 32, tzinfo=UTC)
    nan = math.nan

    def converter(pointer, value):
        calls.append((pointer, value))
        return XdmAtomic.string("replaced") if value == 2 else None

    table: dict[str, object] = {"a/b": [1, {"~k": 2}], "t": when, "f": nan}
    root = toml_to_xdm(table, converter)[0]
    assert calls[:3] == [("/a~1b/0", 1), ("/a~1b/1/~0k", 2), ("/t", when)]
    assert calls[3][0] == "/f" and calls[3][1] is nan
    assert len(calls) == 4  # table keys are never passed to the hook
    array = root.get(XdmAtomic.string("a/b"))[0]
    assert array.get(1) == (XdmAtomic.integer(1),)
    [member_table] = array.get(2)
    assert member_table.get(XdmAtomic.string("~k")) == (XdmAtomic.string("replaced"),)
    assert root.get(XdmAtomic.string("t"))[0].type_name == f"{{{XSD_NS}}}dateTime"


def test_converter_may_supply_an_empty_sequence_or_a_host_value():
    def converter(pointer, value):
        return () if value == 1 else [value, value]

    root = toml_to_xdm({"x": 1, "y": 2}, converter)[0]
    assert root.get(XdmAtomic.string("x")) == ()
    assert root.get(XdmAtomic.string("y")) == (XdmAtomic.integer(2), XdmAtomic.integer(2))


def test_values_outside_the_model_are_rejected_before_the_converter():
    calls = []

    def converter(pointer, value):
        calls.append(pointer)
        return XdmAtomic.integer(0)

    with pytest.raises(TypeError, match="not a native TOML scalar"):
        toml_to_xdm({"a": Decimal("1.5")}, converter)
    assert calls == []


@pytest.mark.parametrize(
    "value",
    [[1], "x", 1, None, MappingProxyType({"a": 1})],
    ids=["array", "string", "integer", "null", "other-mapping"],
)
def test_the_root_must_be_a_table(value):
    with pytest.raises(TypeError, match="must be a root table"):
        toml_to_xdm(value)


@pytest.mark.parametrize(
    "value",
    [None, Decimal("1.5"), b"x", (1, 2), {1, 2}, object(), MappingProxyType({"b": 1})],
    ids=["null", "decimal", "bytes", "tuple", "set", "object", "other-mapping"],
)
def test_values_outside_the_native_model_are_rejected(value):
    for table in ({"a": value}, {"a": [{"b": value}]}):
        with pytest.raises(TypeError, match="not a native TOML scalar"):
            toml_to_xdm(table)


def test_table_keys_must_be_strings():
    with pytest.raises(TypeError, match="TOML table key must be a string, not int"):
        toml_to_xdm({1: "x"})
    with pytest.raises(TypeError, match="TOML table key must be a string, not NoneType"):
        toml_to_xdm({"a": [{"b": {None: 1}}]})


def test_direct_conversion_rejects_cycles_but_accepts_shared_subtables():
    child = {"n": 1}
    root = toml_to_xdm({"a": child, "b": [child]})[0]
    shared = [root.get(XdmAtomic.string("a")), root.get(XdmAtomic.string("b"))[0].get(1)]
    assert all(
        sequence[0].get(XdmAtomic.string("n")) == (XdmAtomic.integer(1),) for sequence in shared
    )

    table_cycle: dict[str, object] = {}
    table_cycle["next"] = table_cycle
    array_cycle: list[object] = []
    array_cycle.append({"back": array_cycle})
    for cyclic in (table_cycle, {"a": [array_cycle]}, {"a": [{"b": table_cycle}]}):
        with pytest.raises(TomlParseError, match="cyclic container"):
            toml_to_xdm(cyclic)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("x y", "x y"),
        ("", ""),
        (True, "true"),
        (False, "false"),
        (2, "2"),
        (-(2**63), "-9223372036854775808"),
        (1.5, "1.5"),
        (-0.0, "-0.0"),
        (1e300, "1e+300"),
        (5e-324, "5e-324"),
        (math.nan, "NaN"),
        (math.inf, "INF"),
        (-math.inf, "-INF"),
        (datetime(1979, 5, 27, 7, 32, tzinfo=UTC), "1979-05-27T07:32:00Z"),
        (
            datetime(1979, 5, 27, 7, 32, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            "1979-05-27T07:32:00+05:30",
        ),
        (datetime(1979, 5, 27, 7, 32), "1979-05-27T07:32:00"),
        (datetime(1979, 5, 27, 7, 32, 0, 500000), "1979-05-27T07:32:00.500000"),
        (date(1979, 5, 27), "1979-05-27"),
        (time(7, 32), "07:32:00"),
        (time(7, 32, 0, 6), "07:32:00.000006"),
    ],
)
def test_scalar_text_is_the_xsd_compatible_lexical_form(value, text):
    assert _scalar_text(value) == text


@pytest.mark.parametrize(
    ("offset", "lexical"),
    [
        ("-23:59", "1979-05-28T07:31:00Z"),
        ("-14:01", "1979-05-27T21:33:00Z"),
        ("+14:01", "1979-05-26T17:31:00Z"),
        ("+23:59", "1979-05-26T07:33:00Z"),
    ],
)
def test_scalar_text_expresses_a_wide_offset_in_utc(offset, lexical):
    value = datetime.fromisoformat(f"1979-05-27T07:32:00{offset}")
    assert _scalar_text(value) == lexical
    # The same instant astimezone computes, spelled with Z instead of +00:00.
    assert _scalar_text(value) == value.astimezone(UTC).isoformat().removesuffix("+00:00") + "Z"
    value = datetime.fromisoformat(f"2026-01-02T03:04:05.123456{offset}")
    assert _scalar_text(value) == value.astimezone(UTC).isoformat().removesuffix("+00:00") + "Z"


@pytest.mark.parametrize(
    ("value", "lexical"),
    [
        (
            datetime(
                9999, 12, 31, 23, 59, 59, 999999, tzinfo=timezone(-timedelta(hours=23, minutes=59))
            ),
            "10000-01-01T23:58:59.999999Z",
        ),
        (
            datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=23, minutes=59))),
            "0000-12-31T00:01:00Z",
        ),
    ],
    ids=["last-instant", "first-instant"],
)
def test_the_farthest_instants_are_expressed_beyond_the_datetime_range(value, lexical):
    with pytest.raises(OverflowError):
        value.astimezone(UTC)
    assert _scalar_text(value) == lexical
    assert TypePolicy.resolve("xs:dateTime").parse(lexical) == xsd.DateTime(lexical)
    [item] = from_toml_data({"at": value}).to_xdm()[0].get(XdmAtomic.string("at"))
    assert item.type_name == f"{{{XSD_NS}}}dateTime"
    assert str(item.value) == lexical


@pytest.mark.parametrize("value", [date(1979, 5, 27), time(7, 32), datetime(1979, 5, 27, 7, 32)])
def test_scalar_text_round_trips_through_the_temporal_adapters(value):
    name = (
        "xs:dateTime"
        if isinstance(value, datetime)
        else "xs:date"
        if isinstance(value, date)
        else "xs:time"
    )
    adapter = TypePolicy.resolve(name)
    assert adapter.test(_scalar_text(value))
    assert adapter.format(adapter.parse(_scalar_text(value))) == _scalar_text(value)


def test_deep_conversion_does_not_recurse():
    depth = 2000
    value: object = 7
    for _ in range(depth):
        value = [value]
    [root] = toml_to_xdm({"a": value})
    items = root.get(XdmAtomic.string("a"))
    for _ in range(depth):
        [item] = items
        assert isinstance(item, XdmArray) and item.size == 1
        items = item.get(1)
    assert items == (XdmAtomic.integer(7),)


def test_native_document_xdm_skips_pointer_work_even_for_deep_table_keys(monkeypatch):
    key = "nested/key~" * 10
    depth = 1_100
    value = 7
    for _ in range(depth):
        value = {key: value}
    doc = from_toml_data(value)

    def unused_escape(segment):
        pytest.fail(f"native XDM did not need to escape the pointer segment {segment!r}")

    monkeypatch.setattr(toml_xdm, "escape_pointer_segment", unused_escape)
    sequence = doc.to_xdm()
    for _ in range(depth):
        [table] = sequence
        sequence = table.get(XdmAtomic.string(key))
    assert sequence == (XdmAtomic.integer(7),)
