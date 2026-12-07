"""Explicit JSON projection of native TOML documents."""

import math
import sys
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timedelta
from io import StringIO

import pytest

from pyxsd import xsd_data_types as xsd
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import DataLocation
from pyxsd.schemaless import (
    JsonDocument,
    TomlJsonProjection,
    TomlProjectionError,
    from_data,
    from_toml,
    from_toml_data,
)
from pyxsd.xdm import XdmAtomic


def test_json_projection_defaults_reject_non_json_values_at_exact_pointers():
    for text, pointer in (
        ("at = 1979-05-27T07:32:00Z", "/at"),
        ("day = 1979-05-27", "/day"),
        ("value = nan", "/value"),
    ):
        with pytest.raises(TomlProjectionError) as caught:
            from_toml(text).to_json_document()
        issue = caught.value.report.issues[0]
        assert issue.location.pointer == pointer
        assert issue.code == "toml-json-projection"


def test_json_projection_uses_only_selected_encodings():
    doc = from_toml("at = 1979-05-27T07:32:00Z\nday = 1979-05-27\nvalue = -inf")
    projected = doc.to_json_document(
        TomlJsonProjection(
            offset_datetimes="rfc3339",
            local_temporals="iso8601",
            non_finite="string",
        )
    )
    assert projected.to_data() == {
        "at": "1979-05-27T07:32:00Z",
        "day": "1979-05-27",
        "value": "-Infinity",
    }


def test_projection_policy_defaults_are_explicit_and_frozen():
    policy = TomlJsonProjection()
    assert (policy.offset_datetimes, policy.local_temporals, policy.non_finite) == (
        "reject",
        "reject",
        "reject",
    )
    with pytest.raises(FrozenInstanceError):
        policy.non_finite = "string"


@pytest.mark.parametrize(
    ("policy", "invalid"),
    [
        ("offset_datetimes", "iso8601"),
        ("local_temporals", "rfc3339"),
        ("non_finite", None),
    ],
)
def test_projection_rejects_invalid_policy_fields(policy, invalid):
    with pytest.raises(ValueError, match=policy):
        TomlJsonProjection(**{policy: invalid})


def test_direct_projection_preserves_values_order_source_and_storage():
    source = StringIO(
        'z = [true, false, -9223372036854775808, 9223372036854775807, 1.25, -0.0, "0007"]\n'
        "a = { empty = {}, items = [] }\n"
    )
    source.name = "native.toml"
    doc = from_toml(source)
    assert not doc.pin_type("/z/6", "xs:integer").has_errors
    projected = doc.to_json_document()

    assert isinstance(projected, JsonDocument)
    assert projected.source == "native.toml"
    assert projected.is_valid
    assert projected.value_at("/z/6", typed=True) == "0007"
    assert doc.value_at("/z/6", typed=True) == 7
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

    # Public reads of both models return copies, so check ownership at storage.
    assert projected._value is not doc._value
    assert projected._value["z"] is not doc._value["z"]
    assert projected._value["a"]["items"] is not doc._value["a"]["items"]
    data["a"]["items"].append("edit")
    assert projected.value_at("/a/items") == doc.value_at("/a/items") == []


def test_empty_toml_table_projects_as_empty_json_object():
    assert from_toml("").to_json_document().to_data() == {}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1979-05-27T07:32:00+00:00", "1979-05-27T07:32:00Z"),
        ("1979-05-27T07:32:00.123456Z", "1979-05-27T07:32:00.123456Z"),
        ("1979-05-27T07:32:00.125-07:30", "1979-05-27T07:32:00.125000-07:30"),
        ("0001-01-01T00:00:00+23:59", "0001-01-01T00:00:00+23:59"),
    ],
)
def test_offset_policy_preserves_clock_fraction_and_numeric_offset(text, expected):
    doc = from_toml(f"at = {text}")
    toml = doc.to_toml()
    projected = doc.to_json_document(TomlJsonProjection(offset_datetimes="rfc3339"))

    assert projected.to_data() == {"at": expected}
    assert doc.value_at("/at") == datetime.fromisoformat(text)
    assert type(doc.value_at("/at")) is datetime
    assert doc.to_toml() == toml


def test_to_json_document_rejects_a_non_projection_argument_before_touching_values():
    error = "projection must be a TomlJsonProjection"
    for document in (from_toml("x = 1"), from_toml("")):
        for projection in (object(), TomlJsonProjection, "reject"):
            with pytest.raises(TypeError, match=error):
                document.to_json_document(projection)
    assert from_toml("x = 1").to_json_document(None).to_data() == {"x": 1}


def test_a_whole_number_float_keeps_float_identity_in_toml_and_json():
    doc = from_toml("f = 1.0")
    assert type(doc.value_at("/f")) is float
    assert doc.to_toml() == "f = 1.0\n"
    projected = doc.to_json_document()
    assert type(projected.value_at("/f")) is float
    assert projected.to_data() == {"f": 1.0}


def test_wide_offset_has_separate_native_json_and_xsd_spellings():
    text = "at = 1979-05-27T07:32:00+17:30\n"
    doc = from_toml(text)
    projected = doc.to_json_document(TomlJsonProjection(offset_datetimes="rfc3339"))

    assert projected.to_data() == {"at": "1979-05-27T07:32:00+17:30"}
    assert doc.value_at("/at").utcoffset() == timedelta(hours=17, minutes=30)
    assert doc.to_toml() == text
    [atom] = doc.to_xdm()[0].get(XdmAtomic.string("at"))
    assert str(atom.value) == "1979-05-26T14:02:00Z"


def test_local_policy_encodes_all_local_temporal_kinds_without_offsets():
    doc = from_toml("local = [1979-05-27T07:32:00.123456, 1979-05-27, 07:32:00.123456]")
    projected = doc.to_json_document(TomlJsonProjection(local_temporals="iso8601"))
    assert projected.to_data() == {
        "local": ["1979-05-27T07:32:00.123456", "1979-05-27", "07:32:00.123456"]
    }


def test_non_finite_policy_is_an_explicit_string_encoding():
    doc = from_toml("numbers = [+inf, -inf, -nan, -0.0]")
    projected = doc.to_json_document(TomlJsonProjection(non_finite="string"))
    assert projected.to_data() == {"numbers": ["Infinity", "-Infinity", "NaN", -0.0]}
    assert math.isnan(doc.value_at("/numbers/2"))


@pytest.mark.parametrize(
    ("policy", "text", "field"),
    [
        (TomlJsonProjection(offset_datetimes="rfc3339"), "bad = 07:32:00", "local_temporals"),
        (TomlJsonProjection(local_temporals="iso8601"), "bad = inf", "non_finite"),
        (
            TomlJsonProjection(non_finite="string"),
            "bad = 1979-05-27T07:32:00Z",
            "offset_datetimes",
        ),
    ],
)
def test_each_opt_in_leaves_unrelated_kinds_rejected(policy, text, field):
    with pytest.raises(TomlProjectionError) as caught:
        from_toml(text).to_json_document(policy)
    issue = caught.value.report.issues[0]
    assert issue.location == DataLocation("<memory>", "/bad")
    assert field in issue.message


@pytest.mark.parametrize(
    ("policy", "pointer"),
    [
        (TomlJsonProjection(), "/z~1~0//1/~0~1"),
        (TomlJsonProjection(local_temporals="iso8601"), "/z~1~0//2"),
        (TomlJsonProjection(local_temporals="iso8601", non_finite="string"), "/a"),
    ],
)
def test_errors_follow_depth_first_document_order_with_exact_pointers(policy, pointer):
    source = StringIO(
        '"z/~" = { "" = [0, { "~/" = 1979-05-27 }, inf] }\na = 1979-05-27T07:32:00Z\n'
    )
    source.name = "nested.toml"
    doc = from_toml(source)
    with pytest.raises(TomlProjectionError) as caught:
        doc.to_json_document(policy)
    assert isinstance(caught.value, PyXSDError)
    report = caught.value.report
    assert report.diagnostics_complete is True
    assert report.error_count == len(report.issues) == 1
    issue = report.issues[0]
    assert issue.code == "toml-json-projection"
    assert issue.location == DataLocation("nested.toml", pointer)
    assert issue.location_precision == "exact"
    assert str(caught.value) == issue.format()
    assert doc.value_at("/z~1~0//1/~0~1") == date(1979, 5, 27)
    assert doc.value_at("/z~1~0//2") == math.inf


def test_deep_host_containers_project_without_recursion_and_keep_the_leaf_pointer():
    depth = sys.getrecursionlimit() // 2 + 1
    value = math.inf
    for _ in range(depth):
        value = [{"x": value}]
    doc = from_toml_data({"root": value})
    pointer = "/root" + "/0/x" * depth

    with pytest.raises(TomlProjectionError) as caught:
        doc.to_json_document()
    assert caught.value.report.issues[0].location == DataLocation("<memory>", pointer)
    projected = doc.to_json_document(TomlJsonProjection(non_finite="string"))
    assert projected.value_at(pointer) == "Infinity"
    assert doc.value_at(pointer) == math.inf


# fmt: off
def test_projected_offset_datetime_supports_real_json_schema_validation():
    projected = from_toml("at = 1979-05-27T07:32:00Z").to_json_document(
        TomlJsonProjection(offset_datetimes="rfc3339")
    )
    validated = from_data(
        projected.to_data(),
        json_schema={"type": "object", "properties": {"at": {"type": "string", "format": "date-time"}}},
        format_assertion=True,
    )
    assert validated.is_valid
# fmt: on


def test_projected_local_datetime_fails_real_json_schema_date_time_format():
    projected = from_toml("at = 1979-05-27T07:32:00").to_json_document(
        TomlJsonProjection(local_temporals="iso8601")
    )
    schema = {
        "type": "object",
        "properties": {"at": {"type": "string", "format": "date-time"}},
    }
    validated = from_data(projected.to_data(), json_schema=schema, format_assertion=True)
    assert validated.value_at("/at") == "1979-05-27T07:32:00"
    assert not validated.is_valid
    issue = validated.report.issues[0]
    assert issue.code == "json-schema-invalid"
    assert issue.location.pointer == "/at"
    assert issue.location.schema_pointer == "/properties/at/format"


def test_projected_non_finite_values_validate_as_json_strings_not_numbers():
    projected = from_toml("values = [inf, -inf, nan]").to_json_document(
        TomlJsonProjection(non_finite="string")
    )
    values = projected.value_at("/values")
    assert from_data(values, json_schema={"items": {"type": "string"}}).is_valid
    rejected = from_data(values, json_schema={"items": {"type": "number"}})
    assert not rejected.is_valid
    assert [issue.location.pointer for issue in rejected.report.issues] == ["/0", "/1", "/2"]


def test_schema_format_typing_stays_on_the_separately_validated_json_document():
    doc = from_toml("days = 27")
    projected = doc.to_json_document()
    validated = from_data(
        projected.to_data(),
        json_schema={"properties": {"days": {"type": "integer", "format": "int32"}}},
        format_assertion=True,
        format_typing=True,
    )
    assert validated.is_valid
    asserted = validated.value_at("/days", typed=True)
    assert type(asserted) is xsd.Int
    assert asserted == 27
    assert type(projected.value_at("/days", typed=True)) is int
    assert type(doc.value_at("/days", typed=True)) is int
    assert not doc.types.pins
