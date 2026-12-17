"""Explicit JSON projection of native YAML documents."""

from __future__ import annotations

import math
import sys
from dataclasses import FrozenInstanceError
from datetime import date, datetime, time
from decimal import Decimal
from io import StringIO
from typing import get_type_hints

import pytest

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import DataLocation
from pyxsd.schemaless import (
    JsonDocument,
    XmlMapping,
    YamlDocument,
    YamlDocumentReport,
    YamlJsonProjection,
    YamlLimitError,
    YamlLimits,
    YamlProjectionError,
    from_data,
    from_yaml,
    from_yaml_stream,
)
from pyxsd.schemaless import yaml_projection as projection_module
from pyxsd.schemaless.json_xdm import xdm_to_native
from pyxsd.xdm import XdmAtomic


def _document(value, *, source: str = "<memory>", max_projection_values=None):
    return YamlDocument._from_owned(
        value,
        source=source,
        index=0,
        report=YamlDocumentReport(0, source, 1, 1),
        max_projection_values=max_projection_values,
    )


def test_projection_defaults_are_explicit_frozen_and_slotted():
    policy = YamlJsonProjection()
    assert (policy.binary, policy.temporals, policy.non_finite, policy.scalar_keys) == (
        "reject",
        "reject",
        "reject",
        "reject",
    )
    assert not hasattr(policy, "__dict__")
    with pytest.raises(FrozenInstanceError):
        policy.binary = "base64"


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("binary", "hex"),
        ("binary", None),
        ("temporals", "rfc3339"),
        ("temporals", "local"),
        ("non_finite", "number"),
        ("non_finite", None),
        ("scalar_keys", "encoded"),
        ("scalar_keys", "reject-all"),
    ],
)
def test_projection_rejects_invalid_policy_fields(field, invalid):
    with pytest.raises(ValueError, match=field):
        YamlJsonProjection(**{field: invalid})


@pytest.mark.parametrize(
    ("source", "pointer", "fragment"),
    [
        ("bin: !!binary QQ==\n", "/bin", "base64"),
        ("day: 2001-12-14\n", "/day", "iso8601"),
        ("stamp: 2001-12-14T21:59:43Z\n", "/stamp", "iso8601"),
        ("numbers: [.nan, .inf, -.inf]\n", "/numbers/0", "non_finite"),
        ("1: one\n", "/1", "scalar_keys"),
        ("false: no\n", "/false", "scalar_keys"),
        ("null: value\n", "/null", "scalar_keys"),
        ("!!binary QQ==: bin\n", "/QQ==", "scalar_keys"),
        ("2001-12-14: day\n", "/2001-12-14", "scalar_keys"),
    ],
)
def test_json_projection_defaults_reject_non_json_values_at_exact_pointers(
    source, pointer, fragment
):
    stream = StringIO(source)
    stream.name = "input.yaml"
    with pytest.raises(YamlProjectionError) as caught:
        from_yaml(stream).to_json_document()
    error = caught.value
    assert isinstance(error, PyXSDError)
    report = error.report
    assert report.diagnostics_complete is True
    assert report.error_count == len(report.issues) == 1
    issue = report.issues[0]
    assert issue.code == "yaml-json-projection"
    assert issue.location == DataLocation("input.yaml", pointer)
    assert issue.location_precision == "exact"
    assert str(error) == issue.format()
    assert fragment in issue.message


def test_json_projection_uses_only_selected_encodings():
    doc = from_yaml(
        """
stamp: 1979-05-27T07:32:00Z
day: 1979-05-27
ratio: -.inf
payload: !!binary SGVsbG8=
1: one
"""
    )
    projected = doc.to_json_document(
        YamlJsonProjection(
            binary="base64",
            temporals="iso8601",
            non_finite="string",
            scalar_keys="string",
        )
    )
    assert isinstance(projected, JsonDocument)
    assert projected.to_data() == {
        "stamp": "1979-05-27T07:32:00Z",
        "day": "1979-05-27",
        "ratio": "-Infinity",
        "payload": "SGVsbG8=",
        "1": "one",
    }
    assert projected.source == "<memory>"
    assert projected.is_valid
    assert projected.types.mode == "native"


def test_direct_projection_preserves_order_source_and_storage():
    source = StringIO(
        'z: [true, false, -9223372036854775808, 9223372036854775807, 1.25, -0.0, "0007"]\n'
        "a: {empty: {}, items: []}\n"
    )
    source.name = "native.yaml"
    doc = from_yaml(source)
    projected = doc.to_json_document()

    assert isinstance(projected, JsonDocument)
    assert projected.source == "native.yaml"
    assert projected.is_valid
    data = projected.to_data()
    assert data == {
        "z": [True, False, -9223372036854775808, 9223372036854775807, 1.25, -0.0, "0007"],
        "a": {"empty": {}, "items": []},
    }
    assert list(data) == ["z", "a"]
    assert [type(value) for value in projected.value_at("/z")] == [
        bool,
        bool,
        int,
        int,
        float,
        float,
        str,
    ]
    assert math.copysign(1, projected.value_at("/z/5")) == -1

    assert projected._value is not doc._value
    assert projected._value["z"] is not doc._value["z"]
    assert projected._value["a"]["items"] is not doc._value["a"]["items"]
    data["a"]["items"].append("edit")
    assert projected.value_at("/a/items") == doc.value_at("/a/items") == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2001-12-14", "2001-12-14"),
        ("1979-05-27T07:32:00", "1979-05-27T07:32:00"),
        ("1979-05-27T07:32:00Z", "1979-05-27T07:32:00Z"),
        ("1979-05-27T07:32:00+00:00", "1979-05-27T07:32:00Z"),
        ("1979-05-27T07:32:00.123456+05:30", "1979-05-27T07:32:00.123456+05:30"),
        ("1979-05-27T07:32:00+23:59", "1979-05-27T07:32:00+23:59"),
    ],
)
def test_temporal_policy_preserves_iso8601_clock_fraction_and_offset(text, expected):
    doc = from_yaml(f"at: {text}")
    projected = doc.to_json_document(YamlJsonProjection(temporals="iso8601"))
    assert projected.to_data() == {"at": expected}
    native = doc.value_at("/at")
    assert type(native) in (date, datetime)
    assert doc.to_data() == {"at": native}


def test_binary_policy_encodes_all_bytes_as_standard_base64():
    doc = _document({"empty": b"", "data": b"Hello\x00"})
    projected = doc.to_json_document(YamlJsonProjection(binary="base64"))
    assert projected.to_data() == {"empty": "", "data": "SGVsbG8A"}
    assert doc.to_data() == {"empty": b"", "data": b"Hello\x00"}


def test_non_finite_policy_is_an_explicit_string_encoding():
    doc = from_yaml("numbers: [.nan, .inf, -.inf, -0.0, 1.25]")
    projected = doc.to_json_document(YamlJsonProjection(non_finite="string"))
    assert projected.to_data() == {"numbers": ["NaN", "Infinity", "-Infinity", -0.0, 1.25]}
    values = doc.value_at("/numbers")
    assert math.isnan(values[0])
    assert values[1] == math.inf
    assert values[2] == -math.inf
    assert math.copysign(1, projected.value_at("/numbers/3")) == -1


def test_scalar_key_policy_encodes_every_scalar_key_kind():
    doc = from_yaml(
        """
1: int
false: bool
1.5: float
.nan: nan
.inf: inf
-.inf: ninf
null: none
!!binary QQ==: bin
2001-12-14: day
2001-12-14T21:59:43Z: stamp
"""
    )
    projected = doc.to_json_document(YamlJsonProjection(scalar_keys="string"))
    assert projected.to_data() == {
        "1": "int",
        "false": "bool",
        "1.5": "float",
        "NaN": "nan",
        "Infinity": "inf",
        "-Infinity": "ninf",
        "null": "none",
        "QQ==": "bin",
        "2001-12-14": "day",
        "2001-12-14T21:59:43Z": "stamp",
    }
    assert list(projected.to_data()) == [
        "1",
        "false",
        "1.5",
        "NaN",
        "Infinity",
        "-Infinity",
        "null",
        "QQ==",
        "2001-12-14",
        "2001-12-14T21:59:43Z",
    ]


@pytest.mark.parametrize(
    "source",
    ['1: int\n"1": text\n', '"1": text\n1: int\n'],
    ids=["non-string-first", "string-first"],
)
def test_scalar_key_stringifying_collisions_are_rejected_without_overwriting(source):
    doc = from_yaml(source)
    with pytest.raises(YamlProjectionError) as caught:
        doc.to_json_document(YamlJsonProjection(scalar_keys="string"))
    issue = caught.value.report.issues[0]
    assert issue.location == DataLocation("<memory>", "/1")
    assert issue.location_precision == "exact"
    assert "collides" in issue.message
    assert "1" in issue.message


def test_root_null_and_scalar_documents_project_to_json_values():
    assert from_yaml("null").to_json_document().to_data() is None
    assert from_yaml("42").to_json_document().to_data() == 42
    assert from_yaml('"text"').to_json_document().to_data() == "text"
    assert from_yaml("a: null\n").to_json_document().to_data() == {"a": None}


@pytest.mark.parametrize(
    ("policy", "text", "pointer", "field"),
    [
        (YamlJsonProjection(binary="base64"), "bad: 2001-12-14\n", "/bad", "temporals"),
        (YamlJsonProjection(binary="base64"), "bad: .inf\n", "/bad", "non_finite"),
        (YamlJsonProjection(binary="base64"), "1: one\n", "/1", "scalar_keys"),
        (YamlJsonProjection(temporals="iso8601"), "bad: !!binary QQ==\n", "/bad", "binary"),
        (YamlJsonProjection(temporals="iso8601"), "bad: .nan\n", "/bad", "non_finite"),
        (YamlJsonProjection(temporals="iso8601"), "1: one\n", "/1", "scalar_keys"),
        (YamlJsonProjection(non_finite="string"), "bad: !!binary QQ==\n", "/bad", "binary"),
        (YamlJsonProjection(non_finite="string"), "bad: 2001-12-14\n", "/bad", "temporals"),
        (YamlJsonProjection(non_finite="string"), "1: one\n", "/1", "scalar_keys"),
        (YamlJsonProjection(scalar_keys="string"), "bad: !!binary QQ==\n", "/bad", "binary"),
        (YamlJsonProjection(scalar_keys="string"), "bad: 2001-12-14\n", "/bad", "temporals"),
        (YamlJsonProjection(scalar_keys="string"), "bad: .inf\n", "/bad", "non_finite"),
    ],
)
def test_each_opt_in_leaves_unrelated_kinds_rejected(policy, text, pointer, field):
    with pytest.raises(YamlProjectionError) as caught:
        from_yaml(text).to_json_document(policy)
    issue = caught.value.report.issues[0]
    assert issue.location == DataLocation("<memory>", pointer)
    assert field in issue.message
    assert issue.code == "yaml-json-projection"


@pytest.mark.parametrize(
    ("policy", "pointer"),
    [
        (YamlJsonProjection(), "/z~1~0//1/~0~1"),
        (YamlJsonProjection(temporals="iso8601"), "/z~1~0//2"),
        (
            YamlJsonProjection(temporals="iso8601", binary="base64"),
            "/b",
        ),
    ],
)
def test_errors_follow_depth_first_document_order_with_exact_pointers(policy, pointer):
    source = StringIO(
        '"z/~": {"": [0, {"~/": 2001-12-14}, !!binary QQ==]}\na: 2001-12-14T07:32:00Z\nb: .inf\n'
    )
    source.name = "nested.yaml"
    doc = from_yaml(source)
    with pytest.raises(YamlProjectionError) as caught:
        doc.to_json_document(policy)
    report = caught.value.report
    assert report.diagnostics_complete is True
    assert report.error_count == len(report.issues) == 1
    issue = report.issues[0]
    assert issue.code == "yaml-json-projection"
    assert issue.location == DataLocation("nested.yaml", pointer)
    assert issue.location_precision == "exact"
    assert str(caught.value) == issue.format()
    assert doc.value_at("/z~1~0//1/~0~1") == date(2001, 12, 14)
    assert doc.value_at("/z~1~0//2") == b"A"

    projected = doc.to_json_document(
        YamlJsonProjection(
            binary="base64",
            temporals="iso8601",
            non_finite="string",
        )
    )
    assert projected.source == "nested.yaml"
    assert projected.to_data()["b"] == "Infinity"


def test_to_json_document_rejects_a_non_projection_argument_before_values():
    for document in (from_yaml("x: 1\n"), from_yaml("bad: .inf\n")):
        for projection in (object(), YamlJsonProjection, "reject"):
            with pytest.raises(TypeError, match="projection must be a YamlJsonProjection"):
                document.to_json_document(projection)
    assert from_yaml("x: 1\n").to_json_document().to_data() == {"x": 1}


def test_directly_constructed_sets_complex_keys_unknown_kinds_and_cycles_are_rejected():
    with pytest.raises(YamlProjectionError) as set_error:
        _document({"s": {1, 2}}, source="direct.yaml").to_json_document()
    issue = set_error.value.report.issues[0]
    assert issue.location == DataLocation("direct.yaml", "/s")
    assert "set" in issue.message

    with pytest.raises(YamlProjectionError) as complex_error:
        _document({("a", "b"): 1}, source="direct.yaml").to_json_document()
    issue = complex_error.value.report.issues[0]
    assert issue.location == DataLocation("direct.yaml", "")
    assert "complex" in issue.message
    assert "pointer" not in issue.message.lower()

    with pytest.raises(YamlProjectionError) as nested_key_error:
        _document({"a": {("x",): 1}}, source="direct.yaml").to_json_document()
    issue = nested_key_error.value.report.issues[0]
    assert issue.location == DataLocation("direct.yaml", "/a")
    assert "complex" in issue.message

    with pytest.raises(YamlProjectionError) as unknown_key_error:
        _document({"a": {time(1, 2): 1}}, source="direct.yaml").to_json_document()
    issue = unknown_key_error.value.report.issues[0]
    assert issue.location == DataLocation("direct.yaml", "/a")
    assert "mapping key" in issue.message

    with pytest.raises(YamlProjectionError) as unknown_error:
        _document({"a": [time(1, 2)]}, source="direct.yaml").to_json_document()
    issue = unknown_error.value.report.issues[0]
    assert issue.location == DataLocation("direct.yaml", "/a/0")
    assert "time" in issue.message

    with pytest.raises(YamlProjectionError) as decimal_error:
        _document({"a": Decimal("1.5")}, source="direct.yaml").to_json_document()
    issue = decimal_error.value.report.issues[0]
    assert issue.location == DataLocation("direct.yaml", "/a")
    assert "Decimal" in issue.message

    with pytest.raises(YamlProjectionError) as tuple_error:
        _document({"a": (1, 2)}, source="direct.yaml").to_json_document()
    issue = tuple_error.value.report.issues[0]
    assert issue.location == DataLocation("direct.yaml", "/a")
    assert "tuple" in issue.message

    cycle: list[object] = []
    cycle.append(cycle)
    with pytest.raises(YamlProjectionError) as cycle_error:
        _document({"a": cycle}, source="direct.yaml").to_json_document()
    issue = cycle_error.value.report.issues[0]
    assert issue.location == DataLocation("direct.yaml", "/a/0")
    assert "cyclic" in issue.message

    mapping: dict[str, object] = {}
    mapping["self"] = mapping
    with pytest.raises(YamlProjectionError, match="cyclic") as map_cycle_error:
        _document(mapping).to_json_document()
    assert map_cycle_error.value.report.issues[0].location == DataLocation("<memory>", "/self")


def _alias_chain(depth):
    nested = "&leaf {value: '42'}"
    anchor = "leaf"
    for index in range(depth):
        next_anchor = f"level{index}"
        nested = f"&{next_anchor} [{nested}, *{anchor}]"
        anchor = next_anchor
    return f"root: {nested}"


@pytest.mark.parametrize("read", ["value_at", "typed", "to_data"])
def test_projected_reads_copy_an_alias_dag_without_expanding_it(read):
    def read_root(document):
        if read == "to_data":
            return document.to_data()["root"]
        return document.value_at("/root", typed=read == "typed")

    # Fail cheaply on sharing regressions before exercising a much deeper DAG.
    small = from_yaml(_alias_chain(2), limits=YamlLimits(max_projection_values=12))
    first = read_root(small.to_json_document())
    assert first[0] is first[1]

    depth = 40
    source = from_yaml(_alias_chain(depth), limits=YamlLimits(max_aliases=depth))
    projected = source.to_json_document()
    first = read_root(projected)
    second = read_root(projected)
    assert first is not second
    for _ in range(depth):
        assert first[0] is first[1]
        first, second = first[0], second[0]
        assert first is not second
    first["value"] = "changed"
    assert second == {"value": "42"}
    assert projected.value_at("/root" + "/0" * depth + "/value") == "42"


@pytest.mark.parametrize("export", ["json", "xdm", "xml", "pinned-read"])
def test_projected_alias_expansion_is_bounded_even_with_only_structural_limits(export):
    depth = 13
    projected = from_yaml(
        _alias_chain(depth), limits=YamlLimits(max_aliases=depth)
    ).to_json_document()
    pin = "/root" + "/0" * depth + "/value"
    if export == "pinned-read":
        assert not projected.pin_type(pin, "xs:integer").has_errors
        assert projected.value_at(pin, typed=True) == 42
    with pytest.raises(YamlLimitError, match="max_projection_values=10000"):
        if export == "json":
            projected.to_json()
        elif export == "xdm":
            projected.to_xdm()
        elif export == "xml":
            projected.to_xml(XmlMapping("data"))
        else:
            projected.value_at("/root", typed=True)


def test_projected_aliases_export_at_the_explicit_value_limit():
    # The root object, its array, two object occurrences, and their two leaves.
    source = _alias_chain(1)
    projected = from_yaml(source, limits=YamlLimits(max_projection_values=6)).to_json_document()
    assert projected.to_json() == '{"root": [{"value": "42"}, {"value": "42"}]}'
    assert xdm_to_native(projected.to_xdm()) == {"root": [{"value": "42"}, {"value": "42"}]}

    assert not projected.pin_type("/root/0/value", "xs:integer").has_errors
    first, second = projected.value_at("/root", typed=True)
    assert isinstance(first["value"], int) and first["value"] == 42
    assert second["value"] == "42"
    (root,) = projected.to_xdm()
    (members,) = root.get(XdmAtomic.string("root"))
    assert members.members[0][0].get(XdmAtomic.string("value")) == (XdmAtomic.integer(42),)
    assert members.members[1][0].get(XdmAtomic.string("value")) == (XdmAtomic.string("42"),)


def test_explicit_projection_limit_can_admit_a_larger_alias_export():
    # 8,191 arrays and 8,192 copies of the two-value leaf, plus the root map.
    projected = from_yaml(
        _alias_chain(13), limits=YamlLimits(max_projection_values=24_576)
    ).to_json_document()
    assert projected.to_json().count('{"value": "42"}') == 8_192


def test_projection_value_budget_comes_from_document_limits():
    doc = from_yaml("a: [1, 2]\n", limits=YamlLimits(max_projection_values=3))
    assert doc.to_data() == {"a": [1, 2]}
    with pytest.raises(YamlLimitError, match="max_projection_values=3"):
        doc.to_json_document()
    allowed = from_yaml("a: [1, 2]\n", limits=YamlLimits(max_projection_values=4))
    assert allowed.to_json_document().to_data() == {"a": [1, 2]}

    stream = from_yaml_stream(
        "---\na: [1, 2]\n---\nb: 3\n", limits=YamlLimits(max_projection_values=2)
    )
    with pytest.raises(YamlLimitError, match="max_projection_values=2"):
        stream.documents[0].to_json_document()
    assert stream.documents[1].to_json_document().to_data() == {"b": 3}


def test_alias_occurrences_count_toward_the_projection_budget():
    source = "a: &shared [1]\nb: *shared\n"
    doc = from_yaml(source, limits=YamlLimits(max_projection_values=4))
    with pytest.raises(YamlLimitError, match="max_projection_values=4"):
        doc.to_json_document()
    allowed = from_yaml(source, limits=YamlLimits(max_projection_values=5))
    assert allowed.to_json_document().to_data() == {"a": [1], "b": [1]}

    nested: object = 1
    for _ in range(25):
        nested = [nested, nested]
    budgeted = _document({"root": nested}, max_projection_values=1000)
    with pytest.raises(YamlLimitError, match="max_projection_values=1000"):
        budgeted.to_json_document()


def test_deep_host_containers_project_without_recursion_and_keep_the_leaf_pointer():
    depth = sys.getrecursionlimit() // 2 + 1
    value: object = math.inf
    for _ in range(depth):
        value = [{"x": value}]
    doc = _document({"root": value}, source="deep.yaml")
    pointer = "/root" + "/0/x" * depth

    with pytest.raises(YamlProjectionError) as caught:
        doc.to_json_document()
    assert caught.value.report.issues[0].location == DataLocation("deep.yaml", pointer)
    projected = doc.to_json_document(YamlJsonProjection(non_finite="string"))
    assert projected.value_at(pointer) == "Infinity"
    assert doc.value_at(pointer) == math.inf


# fmt: off
def test_projected_values_validate_against_a_real_json_schema_fixture():
    projected = from_yaml(
        "when: 1979-05-27T07:32:00Z\n"
        "payload: !!binary SGVsbG8=\n"
        "ratio: .nan\n"
        "1: one\n"
    ).to_json_document(
        YamlJsonProjection(
            binary="base64",
            temporals="iso8601",
            non_finite="string",
            scalar_keys="string",
        )
    )
    validated = from_data(
        projected.to_data(),
        json_schema={
            "type": "object",
            "required": ["when", "payload", "ratio", "1"],
            "properties": {
                "when": {"type": "string", "format": "date-time"},
                "payload": {"type": "string", "contentEncoding": "base64"},
                "ratio": {"type": "string", "enum": ["NaN", "Infinity", "-Infinity"]},
                "1": {"type": "string"},
            },
        },
        format_assertion=True,
    )
    assert validated.is_valid
    assert type(projected.value_at("/payload")) is str
    assert type(projected.value_at("/when")) is str
    assert type(projected.value_at("/ratio")) is str
    assert type(projected.value_at("/1")) is str
# fmt: on


def test_projection_module_exports_and_method_annotations_resolve():
    assert set(projection_module.__all__) == {"YamlJsonProjection"}
    assert get_type_hints(YamlDocument.to_json_document)["return"] is JsonDocument
    assert get_type_hints(YamlDocument.to_json_document)["projection"] == (
        YamlJsonProjection | None
    )
