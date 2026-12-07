"""Behavior of the native TOML document: ownership, pointers, and output."""

import io
import math
import sys
import tomllib
from collections import UserDict
from datetime import UTC, date, datetime, time, timedelta, timezone
from types import MappingProxyType

import pytest

from pyxsd.document import Document
from pyxsd.schemaless import (
    JsonDocument,
    NativeTomlValue,
    SchemalessDocument,
    TomlDocument,
    TomlLimitError,
    TomlLimits,
    TomlParseError,
    TypePolicy,
    from_toml,
    from_toml_data,
)
from pyxsd.schemaless.toml_document import _TomlPointerError
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap
from pyxsd.xdm.nodes import XdmNode

_PLUS = timezone(timedelta(hours=5, minutes=30))
_WIDE = timezone(timedelta(hours=23, minutes=59))
XSD_NS = "http://www.w3.org/2001/XMLSchema"


def _same_toml(left, right):
    """Semantic TOML equality: every NaN is equal and zero keeps its sign."""
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_toml(left[key], right[key]) for key in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same_toml(member, other) for member, other in zip(left, right, strict=True)
        )
    if isinstance(left, float):
        same_nan = math.isnan(left) and math.isnan(right)
        return same_nan or (left == right and math.copysign(1.0, left) == math.copysign(1.0, right))
    return type(left) is type(right) and left == right


def test_native_toml_document_owns_data_and_is_not_xml():
    source = {"a": [1, {"b": 2}]}
    doc = from_toml_data(source)
    source["a"][0] = 9
    assert doc.to_data() == {"a": [1, {"b": 2}]}
    assert doc.value_at("/a/1/b") == 2
    assert from_toml(doc.to_toml()).to_data() == doc.to_data()
    assert not isinstance(doc, Document)


def test_a_toml_document_is_neither_xml_nor_a_json_document():
    doc = from_toml("a = 1")
    assert isinstance(doc, TomlDocument)
    assert not isinstance(doc, (Document, SchemalessDocument, JsonDocument))
    assert not isinstance(doc.to_xdm()[0], XdmNode)
    # Validation outcomes belong to the views a caller asks for, not to TOML.
    for name in ("report", "is_valid", "require_valid"):
        assert not hasattr(doc, name)


def test_direct_construction_copies_host_data_and_names_the_source():
    source: dict[str, object] = {"x": [1], "at": datetime(2026, 1, 2, 3, 4, tzinfo=UTC)}
    doc = TomlDocument(source)
    assert doc.source == "<memory>"
    source["x"].append(2)
    source["at"] = date(2026, 1, 2)
    assert doc.to_data() == {"x": [1], "at": datetime(2026, 1, 2, 3, 4, tzinfo=UTC)}
    assert TomlDocument({"x": 1}, source="settings.toml").source == "settings.toml"


def test_general_mappings_and_tuples_become_owned_builtin_containers():
    table: dict[str, object] = {"number": 1, "pair": (1, 2)}
    shared = MappingProxyType(table)
    doc = from_toml_data(UserDict({"a": shared, "b": [UserDict(table)]}))
    table["number"] = 2
    data = doc.to_data()
    assert type(data) is dict
    assert type(data["a"]) is type(data["b"][0]) is dict
    assert data == {"a": {"number": 1, "pair": [1, 2]}, "b": [{"number": 1, "pair": [1, 2]}]}
    assert type(data["a"]["pair"]) is list
    assert data["a"] is not data["b"][0]


@pytest.mark.parametrize(
    "source",
    [
        'title = "pyxsd"\n[owner]\nname = "x"\n',
        b'title = "pyxsd"\n[owner]\nname = "x"\n',
        bytearray(b'title = "pyxsd"\n[owner]\nname = "x"\n'),
        memoryview(b'title = "pyxsd"\n[owner]\nname = "x"\n'),
        io.StringIO('title = "pyxsd"\n[owner]\nname = "x"\n'),
        io.BytesIO(b'title = "pyxsd"\n[owner]\nname = "x"\n'),
    ],
    ids=["text", "bytes", "bytearray", "memoryview", "text-stream", "bytes-stream"],
)
def test_from_toml_reads_text_buffers_and_streams(source):
    doc = from_toml(source)
    assert isinstance(doc, TomlDocument)
    assert doc.source == "<memory>"
    assert doc.to_data() == {"title": "pyxsd", "owner": {"name": "x"}}


def test_a_stream_name_is_the_document_source():
    named = io.BytesIO(b"x = 1")
    named.name = "config.toml"
    assert from_toml(named).source == "config.toml"
    numbered = io.StringIO("x = 1")
    numbered.name = 7
    assert from_toml(numbered).source == "<memory>"
    assert from_toml_data({"x": 1}).source == "<memory>"


def test_document_and_parser_use_the_first_stream_name():
    class RenamingStream(io.StringIO):
        names_read = 0

        @property
        def name(self):
            self.names_read += 1
            return f"settings-{self.names_read}.toml"

    valid = RenamingStream("x = 1")
    assert from_toml(valid).source == "settings-1.toml"
    assert valid.names_read == 1

    malformed = RenamingStream("x = }")
    with pytest.raises(TomlParseError, match=r"^settings-1\.toml:") as caught:
        from_toml(malformed)
    assert caught.value.source == "settings-1.toml"
    assert malformed.names_read == 1


def test_a_file_stream_keeps_its_path_in_the_document_and_its_errors(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("x = }", encoding="utf-8")
    with path.open("rb") as stream, pytest.raises(TomlParseError) as caught:
        from_toml(stream)
    assert caught.value.source == str(path)
    assert str(path) in str(caught.value)

    path.write_text("x = 1\n", encoding="utf-8")
    with path.open("rb") as stream:
        doc = from_toml(stream)
    assert doc.source == str(path)
    assert doc.to_data() == {"x": 1}


def test_toml_text_is_never_treated_as_a_path(tmp_path):
    assert from_toml("i = 2").to_data() == {"i": 2}
    with pytest.raises(TypeError, match="TOML source must be"):
        from_toml(7)  # type: ignore[arg-type]
    path = tmp_path / "config.toml"
    path.write_text("i = 2\n", encoding="utf-8")
    with pytest.raises(TomlParseError) as caught:
        from_toml(str(path))
    assert not isinstance(caught.value, OSError)
    assert from_toml(path.read_text(encoding="utf-8")).to_data() == {"i": 2}


def test_documents_forward_native_limits():
    with pytest.raises(TomlLimitError, match="max_depth") as caught:
        from_toml("[[a]]\n[[a.b]]", limits=TomlLimits(max_depth=2))
    assert "'/a/0'" in str(caught.value)
    with pytest.raises(TomlLimitError, match="max_values"):
        from_toml("a = 1\nb = 2", limits=TomlLimits(max_values=2))
    with pytest.raises(TomlLimitError, match="max_bytes"):
        from_toml("a = 1", limits=TomlLimits(max_bytes=4))
    for build in (from_toml_data, TomlDocument):
        with pytest.raises(TomlLimitError, match="max_depth"):
            build({"a": [1]}, limits=TomlLimits(max_depth=1))
        with pytest.raises(TomlLimitError, match="max_values"):
            build({"a": {"b": 1}}, limits=TomlLimits(max_values=2))
    assert from_toml("a = 1", limits=TomlLimits(max_bytes=5)).to_data() == {"a": 1}
    # The root table is depth 1, the array depth 2, and its integer depth 3.
    assert from_toml_data({"a": [1]}, limits=TomlLimits(max_depth=3)).to_data() == {"a": [1]}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ([1], r"must be a table \(mapping\), not list, at pointer ''"),
        ({"a": None}, "unsupported native TOML value at pointer '/a': NoneType"),
        (
            {"a": {"b": 2**63}},
            "the TOML integer at pointer '/a/b' is outside the signed 64-bit range",
        ),
    ],
    ids=["root", "null", "integer-range"],
)
def test_invalid_host_data_is_rejected_with_its_pointer(value, message):
    for build in (from_toml_data, TomlDocument):
        with pytest.raises(TomlParseError, match=message):
            build(value)


def test_pointer_escaping_and_array_indices():
    table: dict[str, object] = {"a/b": {"~key": [10, 20]}, "": "root-property"}
    doc = from_toml_data(table)
    assert doc.value_at("/a~1b/~0key/1") == 20
    assert doc.value_at("/a~1b/~0key/0") == 10
    assert doc.value_at("/a~1b/~0key") == [10, 20]
    assert doc.value_at("/") == "root-property"
    assert doc.value_at("") == table
    parsed = from_toml('"a/b" = {"~key" = [10, 20]}\n"" = "root-property"\n')
    assert parsed.value_at("/a~1b/~0key/1") == 20
    assert parsed.value_at("/") == "root-property"


def test_nested_array_members_are_addressed_by_index_and_escaped_key():
    doc = from_toml_data({"rows": [[1, [2, {"a/b": 3}]], [{"": [4]}]]})
    assert doc.value_at("/rows/0/1") == [2, {"a/b": 3}]
    assert doc.value_at("/rows/0/1/0") == 2
    assert doc.value_at("/rows/0/1/1/a~1b") == 3
    assert doc.value_at("/rows/1/0/") == [4]
    assert doc.value_at("/rows/1/0") == {"": [4]}


@pytest.mark.parametrize(
    ("pointer", "code", "message"),
    [
        (7, "invalid-toml-pointer", "must be a string"),
        ("d", "invalid-toml-pointer", "must be empty or start with '/'"),
        ("/a~2", "invalid-toml-pointer", "invalid escape"),
        ("/a~", "invalid-toml-pointer", "invalid escape"),
        ("/missing", "unknown-toml-pointer", "present member"),
        ("/a/1", "unknown-toml-pointer", "out-of-range"),
        ("/a/01", "unknown-toml-pointer", "leading zero"),
        ("/a/-", "unknown-toml-pointer", "append position"),
        ("/a/¹", "unknown-toml-pointer", "canonical array index"),
        ("/s/x", "unknown-toml-pointer", "scalar value"),
    ],
)
def test_pointer_failures_carry_toml_diagnostic_codes(pointer, code, message):
    doc = from_toml_data({"a": [1], "s": "x"})
    for typed in (False, True):
        with pytest.raises(_TomlPointerError, match=message) as caught:
            doc.value_at(pointer, typed=typed)
        error = caught.value
        assert error.code == code
        # The shared RFC 6901 mechanics raise TypeError for a pointer that is
        # not a string and ValueError otherwise; both keep catching it.
        assert isinstance(error, TypeError)
        assert isinstance(error, ValueError)
        # Public TOML text names TOML; the shared JSON wording stays the cause.
        assert "TOML pointer" in str(error)
        assert "JSON Pointer" not in str(error)
        assert "JSON Pointer" in str(error.__cause__)


@pytest.mark.parametrize(
    ("pointer", "message"),
    [
        (7, "a TOML pointer must be a string"),
        ("missing", "the TOML pointer 'missing' must be empty or start with '/'"),
        ("/a~2", "the TOML pointer '/a~2' contains an invalid escape"),
        ("/a~/b", "the TOML pointer '/a~/b' contains an invalid escape"),
    ],
)
def test_invalid_pointer_wording_names_toml(pointer, message):
    doc = from_toml("a = 1\n")
    with pytest.raises(_TomlPointerError) as caught:
        doc.value_at(pointer)
    error = caught.value
    assert str(error) == message
    assert error.code == "invalid-toml-pointer"
    assert str(error.__cause__).replace("JSON Pointer", "TOML pointer") == message


@pytest.mark.parametrize(
    ("pointer", "message"),
    [
        ("/missing", "the TOML pointer '/missing' does not address a present member"),
        ("/a/x", "the TOML pointer '/a/x' traverses a scalar value"),
    ],
)
def test_unknown_pointer_wording_names_toml(pointer, message):
    doc = from_toml("a = 1\n")
    with pytest.raises(_TomlPointerError) as caught:
        doc.value_at(pointer)
    error = caught.value
    assert str(error) == message
    assert error.code == "unknown-toml-pointer"
    assert str(error.__cause__).replace("JSON Pointer", "TOML pointer") == message


def test_unknown_pointer_wording_keeps_json_pointer_as_a_literal_key():
    doc = from_toml("a = 1")
    with pytest.raises(_TomlPointerError) as caught:
        doc.value_at("/JSON Pointer")
    assert caught.value.code == "unknown-toml-pointer"
    assert str(caught.value) == "the TOML pointer '/JSON Pointer' does not address a present member"
    assert str(caught.value.__cause__) == (
        "the JSON Pointer '/JSON Pointer' does not address a present member"
    )


def test_overlong_array_index_still_names_the_toml_pointer():
    doc = from_toml("a = [1]")
    pointer = "/a/" + "9" * 641
    previous = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        with pytest.raises(ValueError) as caught:
            doc.value_at(pointer)
    finally:
        sys.set_int_max_str_digits(previous)
    assert caught.value.code == "unknown-toml-pointer"
    assert str(caught.value).startswith(f"the TOML pointer {pointer!r}")


def test_value_at_returns_independent_containers():
    original: dict[str, object] = {
        "a": {"b": [1, {"c": 2}]},
        "s": "x",
        "i": 3,
        "f": 1.5,
        "t": [date(2026, 1, 2)],
        "~": [[1]],
    }
    doc = from_toml_data(original)

    member = doc.value_at("/a")
    assert type(member) is dict
    member["b"].append(3)
    member["b"][1]["c"] = 9
    root = doc.value_at("")
    root["a"]["b"].clear()
    array = doc.value_at("/a/b")
    assert type(array) is list
    array.append(4)
    temporal = doc.value_at("/t")
    temporal.append(date(2026, 1, 3))
    nested = doc.value_at("/~0")
    nested[0].append(2)
    nested.append([])

    assert doc.value_at("/s") == "x"
    assert doc.value_at("/i") == 3
    assert doc.value_at("/f") == 1.5
    assert doc.to_data() == original
    assert doc.value_at("/a") == {"b": [1, {"c": 2}]}
    assert doc.value_at("/a/b") == [1, {"c": 2}]
    assert doc.value_at("/t") == [date(2026, 1, 2)]
    assert doc.value_at("/~0") == [[1]]


def test_typed_reads_are_independent_native_copies_under_the_default_policy():
    doc = from_toml("n = 1\nat = 1979-05-27T07:32:00Z\nitems = [1, [2]]\ntable = {on = true}\n")
    assert doc.types == TypePolicy.native()
    for pointer in ("", "/items", "/items/1", "/n", "/at", "/table"):
        assert doc.value_at(pointer, typed=True) == doc.value_at(pointer)
    view = doc.value_at("", typed=True)
    view["items"][1].append(3)
    view["table"]["on"] = False
    assert doc.value_at("/items/1") == [2]
    assert doc.value_at("/table") == {"on": True}
    offset = doc.value_at("/at", typed=True)
    assert offset == datetime(1979, 5, 27, 7, 32, tzinfo=UTC)
    assert offset.utcoffset() == timedelta(0)


def test_types_is_a_read_only_view_of_the_document_policy():
    assert from_toml("s = 'x'").types == TypePolicy.native()
    assert from_toml_data({"s": "x"}).types == TypePolicy.native()
    assert TomlDocument({"s": "x"}).types == TypePolicy.native()
    policy = TypePolicy.infer()
    assert from_toml("s = 'x'", types=policy).types == policy
    assert from_toml_data({"s": "x"}, types=policy).types is policy
    assert TomlDocument({"s": "x"}, types=policy).types is policy
    with pytest.raises(AttributeError):
        from_toml("s = 'x'").types = TypePolicy.native()  # type: ignore[misc]


def test_to_data_returns_independent_native_temporal_values():
    table: dict[str, object] = {
        "offset": datetime(1979, 5, 27, 7, 32, tzinfo=_PLUS),
        "utc": datetime(1979, 5, 27, 7, 32, tzinfo=UTC),
        "local": datetime(1979, 5, 27, 7, 32),
        "day": date(1979, 5, 27),
        "clock": time(7, 32, 0, 500000),
        "nested": [[1]],
    }
    doc = from_toml_data(table)
    data = doc.to_data()
    assert type(data) is dict
    assert type(data["offset"]) is datetime
    assert data["offset"].utcoffset() == timedelta(hours=5, minutes=30)
    assert type(data["offset"].tzinfo) is timezone
    assert data["utc"].tzinfo is UTC
    assert data["local"].utcoffset() is None
    assert type(data["day"]) is date
    assert type(data["clock"]) is time
    assert data == table
    data["nested"][0].append(2)
    data["day"] = date(2026, 1, 2)
    again = doc.to_data()
    assert again == table
    assert again["nested"] is not data["nested"]
    assert doc.to_data() == table


def test_to_toml_is_deterministic_and_round_trips_semantically():
    table: dict[str, object] = {
        "z": [1, True, {"a/b": "x"}],
        "a key": {"empty": {}, "items": []},
        "published": datetime(1979, 5, 27, 7, 32, tzinfo=UTC),
        "plus": datetime(1979, 5, 27, 7, 32, tzinfo=_PLUS),
        "local": datetime(2026, 1, 2, 3, 4, 5, 6),
        "day": date(2026, 1, 2),
        "clock": time(3, 4, 5, 6),
        "negative_zero": -0.0,
        "nan": math.nan,
        "inf": math.inf,
        "-inf": -math.inf,
        "deep": [[[[1]]]],
    }
    doc = from_toml_data(table)
    text = doc.to_toml()
    assert text == doc.to_toml()
    assert text == (
        "-inf = -inf\n"
        '"a key" = {empty = {}, items = []}\n'
        "clock = 03:04:05.000006\n"
        "day = 2026-01-02\n"
        "deep = [[[[1]]]]\n"
        "inf = inf\n"
        "local = 2026-01-02T03:04:05.000006\n"
        "nan = nan\n"
        "negative_zero = -0.0\n"
        "plus = 1979-05-27T07:32:00+05:30\n"
        "published = 1979-05-27T07:32:00Z\n"
        'z = [1, true, {"a/b" = "x"}]\n'
    )
    again = from_toml(text)
    assert again.source == "<memory>"
    assert _same_toml(again.to_data(), table)
    assert again.to_toml() == text
    assert _same_toml(tomllib.loads(text), table)


def test_a_wide_offset_keeps_native_and_toml_values_and_normalizes_only_xdm():
    doc = from_toml("at = 1979-05-27T07:32:00+23:59\n")
    value = datetime(1979, 5, 27, 7, 32, tzinfo=_WIDE)
    offset = timedelta(hours=23, minutes=59)

    # Native storage and the writer keep the original offset.
    data = doc.to_data()
    assert data["at"] == value
    assert data["at"].utcoffset() == offset
    assert doc.value_at("/at") == value
    assert doc.value_at("/at").utcoffset() == offset
    assert doc.to_toml() == "at = 1979-05-27T07:32:00+23:59\n"

    # The XDM view is the same instant, normalized because XSD stops at ±14:00.
    [item] = doc.to_xdm()[0].get(XdmAtomic.string("at"))
    assert item.type_name == f"{{{XSD_NS}}}dateTime"
    assert str(item.value) == "1979-05-26T07:33:00Z"
    assert item.value.to_datetime() == value
    assert item.value.to_datetime().utcoffset() == timedelta(0)


def test_an_empty_root_table_is_a_full_document():
    for source in ("", "\n# only a comment\n", b""):
        doc = from_toml(source)
        assert doc.to_data() == {}
        assert doc.value_at("") == {}
        assert doc.to_toml() == ""
        [root] = doc.to_xdm()
        assert isinstance(root, XdmMap) and root.size == 0
    empty = from_toml("table = {}\narray = []\nnested = [{}, [[]]]\n")
    assert empty.to_data() == {"table": {}, "array": [], "nested": [{}, [[]]]}
    assert empty.to_toml() == "array = []\nnested = [{}, [[]]]\ntable = {}\n"
    assert empty.value_at("/table") == {}
    assert empty.value_at("/array") == []
    assert empty.value_at("/nested/1/0") == []


def _nested_table(shapes):
    """A table/array chain that ends in a scalar, one level per shape."""
    value: NativeTomlValue = 7
    for is_array in reversed(shapes):
        value = [value] if is_array else {"a/~": value}
    return value


def _nested_pointer(shapes):
    return "/root" + "".join("/0" if is_array else "/a~1~0" for is_array in shapes)


@pytest.fixture(params=["array", "table", "mixed"])
def deep_shapes(request):
    return tuple(
        request.param == "array" or (request.param == "mixed" and index % 2 == 0)
        for index in range(1100)
    )


def test_deep_document_reads_copies_and_output_do_not_recurse(deep_shapes):
    doc = from_toml_data({"root": _nested_table(deep_shapes)})
    pointer = _nested_pointer(deep_shapes)
    assert doc.value_at(pointer) == 7
    assert doc.value_at(pointer, typed=True) == 7
    # An inline table is written with TOML's ``key = value`` assignments.
    opening = "".join("[" if is_array else '{"a/~" = ' for is_array in deep_shapes)
    closing = "".join("]" if is_array else "}" for is_array in reversed(deep_shapes))
    assert doc.to_toml() == f"root = {opening}7{closing}\n"

    # Walk a returned copy down to its innermost container and change it. A
    # container is stepped into by its own kind, so every shape but the last.
    view = doc.value_at("/root")
    holder = view
    for is_array in deep_shapes[:-1]:
        holder = holder[0] if is_array else holder["a/~"]
    if deep_shapes[-1]:
        assert holder == [7]
        holder.append(8)
    else:
        assert holder == {"a/~": 7}
        holder["a/~"] = 8
    assert doc.value_at(pointer) == 7

    exported = doc.to_data()["root"]
    for is_array in deep_shapes:
        exported = exported[0] if is_array else exported["a/~"]
    assert exported == 7


def test_deep_document_xdm_view_does_not_recurse(deep_shapes):
    doc = from_toml_data({"root": _nested_table(deep_shapes)})
    [item] = doc.to_xdm()
    items = item.get(XdmAtomic.string("root"))
    for is_array in deep_shapes:
        [item] = items
        if is_array:
            assert isinstance(item, XdmArray) and item.size == 1
            items = item.get(1)
        else:
            assert isinstance(item, XdmMap) and item.size == 1
            items = item.get(XdmAtomic.string("a/~"))
    assert items == (XdmAtomic.integer(7),)
