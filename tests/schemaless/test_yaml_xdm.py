"""Native YAML values exposed as XDM maps, arrays, atomics, and sequences."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import get_type_hints

import pytest

from pyxsd import xsd_data_types as xsd
from pyxsd.schemaless import (
    TypePolicy,
    YamlDocument,
    YamlDocumentReport,
    YamlParseError,
    from_yaml,
)
from pyxsd.schemaless.yaml_xdm import yaml_to_xdm
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap
from pyxsd.xdm.values import XdmSequence

XSD_NS = "http://www.w3.org/2001/XMLSchema"


def _document(value, *, source: str = "<memory>"):
    return YamlDocument._from_owned(
        value,
        source=source,
        index=0,
        report=YamlDocumentReport(0, source, 1, 1),
    )


def _member(sequence: XdmSequence, key: str) -> XdmSequence:
    root = sequence[0]
    assert isinstance(root, XdmMap)
    return root.get(XdmAtomic.string(key))


def test_scalar_values_convert_to_exact_xdm_atomics_and_null_to_empty():
    doc = from_yaml(
        """
null_value: null
true_value: yes
false_value: no
integer: 42
octal: 0777
float: 1.5
nan: .nan
inf: .inf
neg_inf: -.inf
text: hello
binary: !!binary QQ==
day: 2001-12-14
utc: 2001-12-14T21:59:43.10Z
offset: 2001-12-14T21:59:43.10-05:00
local: 2001-12-14T21:59:43
"""
    )
    sequence = doc.to_xdm()
    assert type(sequence) is tuple and len(sequence) == 1
    assert isinstance(sequence[0], XdmMap)
    assert _member(sequence, "null_value") == ()
    assert _member(sequence, "true_value") == (XdmAtomic.boolean(True),)
    assert _member(sequence, "false_value") == (XdmAtomic.boolean(False),)
    assert _member(sequence, "integer") == (XdmAtomic.integer(42),)
    assert _member(sequence, "octal") == (XdmAtomic.integer(511),)
    assert _member(sequence, "float") == (XdmAtomic.double(1.5),)
    for key, lexical, value in (
        ("nan", "NaN", math.nan),
        ("inf", "INF", math.inf),
        ("neg_inf", "-INF", -math.inf),
    ):
        [item] = _member(sequence, key)
        assert item.type_name == f"{{{XSD_NS}}}double"
        assert item.datatype is xsd.Double
        assert item.lexical == lexical
        native = float(item.value)
        if math.isnan(value):
            assert math.isnan(native)
        else:
            assert native == value
    assert _member(sequence, "text") == (XdmAtomic.string("hello"),)

    [binary] = _member(sequence, "binary")
    assert binary.type_name == f"{{{XSD_NS}}}base64Binary"
    assert binary.datatype is xsd.Base64Binary
    assert binary.value.to_bytes() == b"A"

    [day] = _member(sequence, "day")
    assert day.type_name == f"{{{XSD_NS}}}date"
    assert day.datatype is xsd.Date
    assert day.lexical == "2001-12-14"
    assert day.value.to_date() == date(2001, 12, 14)

    [utc] = _member(sequence, "utc")
    assert utc.type_name == f"{{{XSD_NS}}}dateTime"
    assert utc.lexical == "2001-12-14T21:59:43.100000Z"
    assert utc.value.to_datetime() == datetime(2001, 12, 14, 21, 59, 43, 100000, tzinfo=UTC)

    [offset] = _member(sequence, "offset")
    assert offset.type_name == f"{{{XSD_NS}}}dateTime"
    assert offset.lexical == "2001-12-14T21:59:43.100000-05:00"
    assert offset.value.to_datetime().utcoffset() == timedelta(hours=-5)

    [local] = _member(sequence, "local")
    assert local.type_name == f"{{{XSD_NS}}}dateTime"
    assert local.lexical == "2001-12-14T21:59:43"
    assert local.value.to_datetime().utcoffset() is None

    # Built-in adapters own the temporal lexical forms, as in D1.
    adapter = TypePolicy.resolve("xs:dateTime")
    assert utc == adapter.to_xdm(adapter.parse("2001-12-14T21:59:43.100000Z"))


def test_root_null_scalars_sequences_and_maps_keep_nesting():
    assert from_yaml("null").to_xdm() == ()
    assert from_yaml("42").to_xdm() == (XdmAtomic.integer(42),)
    assert from_yaml("true").to_xdm() == (XdmAtomic.boolean(True),)
    assert from_yaml("hello").to_xdm() == (XdmAtomic.string("hello"),)
    assert from_yaml("!!binary QQ==").to_xdm() == (
        XdmAtomic.typed(xsd.Base64Binary("QQ=="), xsd.Base64Binary),
    )

    root = from_yaml("- null\n- [1, null]\n- {a: null, b: 2}\n").to_xdm()
    assert len(root) == 1 and isinstance(root[0], XdmArray)
    array = root[0]
    assert array.size == 3
    assert array.get(1) == ()
    inner = array.get(2)[0]
    assert isinstance(inner, XdmArray)
    assert inner.get(1) == (XdmAtomic.integer(1),)
    assert inner.get(2) == ()
    mapping = array.get(3)[0]
    assert isinstance(mapping, XdmMap)
    assert mapping.get(XdmAtomic.string("a")) == ()
    assert mapping.get(XdmAtomic.string("b")) == (XdmAtomic.integer(2),)

    empty_array = from_yaml("[]").to_xdm()[0]
    assert isinstance(empty_array, XdmArray) and empty_array.size == 0
    assert from_yaml("{}").to_xdm()[0].size == 0
    nested_empty = from_yaml("a: []\nb: {}\n").to_xdm()[0]
    [inner_empty_array] = nested_empty.get(XdmAtomic.string("a"))
    assert isinstance(inner_empty_array, XdmArray) and inner_empty_array.size == 0
    [inner_empty_map] = nested_empty.get(XdmAtomic.string("b"))
    assert isinstance(inner_empty_map, XdmMap) and inner_empty_map.size == 0


def test_mapping_keys_are_atomic_scalar_values():
    doc = from_yaml(
        """
1: integer
false: boolean
3.5: float
.nan: nan-key
-.inf: neg-inf-key
!!binary QQ==: binary
2001-12-14: day
2001-12-14T21:59:43Z: stamp
'1': text
"""
    )
    root = doc.to_xdm()[0]
    assert isinstance(root, XdmMap)
    keys = root.keys()
    assert XdmAtomic.integer(1) in keys
    assert XdmAtomic.boolean(False) in keys
    assert XdmAtomic.double(3.5) in keys
    assert any(
        key.type_name == f"{{{XSD_NS}}}double" and math.isnan(float(key.value)) for key in keys
    )
    assert XdmAtomic.double(-math.inf) in keys
    binary_keys = [key for key in keys if key.type_name == f"{{{XSD_NS}}}base64Binary"]
    assert [key.value.to_bytes() for key in binary_keys] == [b"A"]
    assert any(key.type_name == f"{{{XSD_NS}}}date" for key in keys)
    assert any(key.type_name == f"{{{XSD_NS}}}dateTime" for key in keys)
    assert XdmAtomic.string("1") in keys
    assert root.get(XdmAtomic.integer(1)) == (XdmAtomic.string("integer"),)
    assert root.get(XdmAtomic.boolean(False)) == (XdmAtomic.string("boolean"),)
    assert root.get(XdmAtomic.string("1")) == (XdmAtomic.string("text"),)
    assert root.get(XdmAtomic.double(-math.inf)) == (XdmAtomic.string("neg-inf-key"),)


@pytest.mark.parametrize(
    ("offset", "lexical"),
    [
        ("-23:59", "1979-05-28T07:31:00Z"),
        ("-14:01", "1979-05-27T21:33:00Z"),
        ("+14:01", "1979-05-26T17:31:00Z"),
        ("+17:30", "1979-05-26T14:02:00Z"),
        ("+23:59", "1979-05-26T07:33:00Z"),
    ],
)
def test_an_offset_beyond_the_xsd_range_is_the_same_instant_in_utc(offset, lexical):
    value = datetime.fromisoformat(f"1979-05-27T07:32:00{offset}")
    [item] = from_yaml(f"at: 1979-05-27T07:32:00{offset}\n").to_xdm()[0].get(XdmAtomic.string("at"))
    assert item.type_name == f"{{{XSD_NS}}}dateTime"
    assert str(item.value) == lexical
    assert item.value.to_datetime() == value
    assert item.value.to_datetime().utcoffset() == timedelta(0)


def test_wide_offset_fraction_and_beyond_range_instants_keep_xsd_text():
    [item] = from_yaml("at: 1979-05-27T07:32:00.5+17:30\n").to_xdm()[0].get(XdmAtomic.string("at"))
    assert str(item.value) == "1979-05-26T14:02:00.500000Z"
    for source, lexical in (
        ("9999-12-31T23:59:59.999999-23:59", "10000-01-01T23:58:59.999999Z"),
        ("0001-01-01T00:00:00+23:59", "0000-12-31T00:01:00Z"),
    ):
        [item] = from_yaml(f"at: {source}\n").to_xdm()[0].get(XdmAtomic.string("at"))
        assert item.type_name == f"{{{XSD_NS}}}dateTime"
        assert str(item.value) == lexical
        adapter = TypePolicy.resolve("xs:dateTime")
        assert item == adapter.to_xdm(adapter.parse(lexical))


def test_aliases_share_converted_xdm_containers_without_expanding():
    doc = from_yaml("first: &shared [1, 2]\nsecond: *shared\n")
    root = doc.to_xdm()[0]
    first = root.get(XdmAtomic.string("first"))
    second = root.get(XdmAtomic.string("second"))
    assert first == second
    assert first[0] is second[0]
    assert first[0].members == (
        (XdmAtomic.integer(1),),
        (XdmAtomic.integer(2),),
    )

    nested = [1]
    for _ in range(32):
        nested = [nested, nested]
    sequence = _document(nested).to_xdm()
    current = sequence
    for _ in range(32):
        array = current[0]
        assert isinstance(array, XdmArray)
        assert array.get(1)[0] is array.get(2)[0]
        current = array.get(1)
    [leaf] = current
    assert isinstance(leaf, XdmArray)
    assert leaf.members == ((XdmAtomic.integer(1),),)


def test_sets_and_complex_mapping_keys_are_rejected_with_source_marks():
    with pytest.raises(YamlParseError, match="sets are not supported") as set_error:
        from_yaml("!!set {a, b}\n").to_xdm()
    assert (set_error.value.source, set_error.value.line, set_error.value.column) == (
        "<memory>",
        1,
        1,
    )

    with pytest.raises(YamlParseError, match="complex YAML mapping keys") as key_error:
        from_yaml("? [a, b]\n: value\n").to_xdm()
    assert (key_error.value.source, key_error.value.line, key_error.value.column) == (
        "<memory>",
        1,
        3,
    )


def test_directly_constructed_unsupported_values_name_rfc6901_pointers():
    with pytest.raises(TypeError, match=r"set.*pointer '/a'") as set_error:
        _document({"a": {1, 2}}).to_xdm()
    assert isinstance(set_error.value, TypeError)

    with pytest.raises(TypeError, match=r"complex YAML mapping key.*pointer '/a'") as complex_error:
        _document({"a": {("x", "y"): 1}}).to_xdm()
    assert "complex" in str(complex_error.value)

    with pytest.raises(TypeError, match=r"tuple.*pointer '/a/1'") as unknown_error:
        _document({"a": [1, (2, 3)]}).to_xdm()
    assert "native YAML value" in str(unknown_error.value)

    with pytest.raises(TypeError, match=r"Decimal.*not a native YAML") as decimal_error:
        _document({"a": [Decimal("1.5")]}).to_xdm()
    assert "pointer '/a/0'" in str(decimal_error.value)

    with pytest.raises(TypeError, match=r"null.*XDM map key.*pointer ''") as null_key:
        from_yaml("null: value\n").to_xdm()
    assert "map key" in str(null_key.value)

    with pytest.raises(TypeError, match=r"null.*XDM map key.*pointer '/a'") as nested_null:
        _document({"a": {None: 1}}).to_xdm()
    assert "pointer '/a'" in str(nested_null.value)

    with pytest.raises(TypeError, match=r"unsupported.*pointer '/a'") as unsupported_key:
        _document({"a": {time(1, 2): 1}}).to_xdm()
    assert "time" in str(unsupported_key.value)


def test_pointer_errors_follow_non_string_scalar_key_tokens():
    with pytest.raises(TypeError, match=r"tuple.*pointer '/1'") as error:
        _document({1: (2, 3)}).to_xdm()
    assert "pointer '/1'" in str(error.value)

    with pytest.raises(TypeError, match=r"time.*not a native YAML value.*pointer '/false/x'"):
        _document({False: {"x": time(1, 2)}}).to_xdm()


def test_cyclic_containers_are_rejected_explicitly():
    mapping: dict[str, object] = {}
    mapping["self"] = mapping
    with pytest.raises(YamlParseError, match="cyclic container"):
        _document(mapping).to_xdm()

    array: list[object] = []
    array.append({"back": array})
    with pytest.raises(YamlParseError, match="cyclic container"):
        _document(array).to_xdm()


def test_direct_conversion_and_document_to_xdm_return_fresh_sequences():
    assert yaml_to_xdm(None) == ()
    [mapped] = yaml_to_xdm({"x": 1})
    assert isinstance(mapped, XdmMap)
    assert mapped.keys() == (XdmAtomic.string("x"),)
    assert mapped.values() == ((XdmAtomic.integer(1),),)
    doc = from_yaml("a: 1\n")
    first = doc.to_xdm()
    second = doc.to_xdm()
    assert first is not second
    assert first[0] is not second[0]
    assert first[0].keys() == second[0].keys() == (XdmAtomic.string("a"),)
    assert first[0].values() == second[0].values() == ((XdmAtomic.integer(1),),)
    assert get_type_hints(YamlDocument.to_xdm)["return"] == XdmSequence


def test_deep_xdm_conversion_does_not_recurse():
    depth = 2000
    value: object = 7
    for _ in range(depth):
        value = [value]
    [root] = _document({"a": value}).to_xdm()
    items = root.get(XdmAtomic.string("a"))
    for _ in range(depth):
        [item] = items
        assert isinstance(item, XdmArray) and item.size == 1
        items = item.get(1)
    assert items == (XdmAtomic.integer(7),)
