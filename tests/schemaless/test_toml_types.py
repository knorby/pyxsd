"""Scalar policies interpret TOML without rewriting native storage."""

import math
from datetime import date, datetime, time, timedelta

import pytest

from pyxsd import xsd_data_types as xsd
from pyxsd.locations import DataLocation
from pyxsd.schemaless import (
    ScalarAdapter,
    ScalarTypeError,
    TomlDocument,
    TypePolicy,
    from_toml,
    from_toml_data,
)
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap


def test_failed_pin_remains_visible_without_rewriting_native_data():
    doc = from_toml("count = 3")
    report = doc.pin_type("/count", "xs:date")
    assert report.has_errors
    assert doc.value_at("/count") == 3
    with pytest.raises(ScalarTypeError) as caught:
        doc.value_at("/count", typed=True)
    assert caught.value.location.pointer == "/count"


def test_native_temporal_values_skip_inference_but_strings_may_infer():
    doc = from_toml("day = 1979-05-27\nlabel = '1979-05-27'", types=TypePolicy.infer())
    root = doc.to_xdm()[0]
    assert root.get(XdmAtomic.string("day"))[0].type_name.endswith("date")
    assert root.get(XdmAtomic.string("label"))[0].type_name.endswith("date")


@pytest.mark.parametrize(
    ("pointer", "type_ref", "code", "message", "location"),
    [
        (7, "xs:date", "invalid-toml-pointer", "a TOML pointer", None),
        ("x", "xs:date", "invalid-toml-pointer", "the TOML pointer", None),
        ("/x~2", "xs:date", "invalid-toml-pointer", "invalid escape", None),
        ("/JSON Pointer", "xs:date", "unknown-toml-pointer", "'/JSON Pointer'", None),
        ("/items/01", "xs:date", "unknown-toml-pointer", "leading zero", None),
        ("", "xs:date", "non-scalar-toml-value", "addresses a container", ""),
        ("/items", "xs:date", "non-scalar-toml-value", "addresses a container", "/items"),
        ("/x", "xs:noSuchType", "unknown-scalar-type", "unknown scalar type", None),
    ],
)
def test_invalid_type_requests_report_one_problem_without_changing_policy(
    pointer, type_ref, code, message, location
):
    doc = TomlDocument({"x": 1, "items": [2]}, source="config.toml")
    policy = doc.types
    for method in (doc.test_type, doc.pin_type):
        report = method(pointer, type_ref)
        assert report.diagnostics_complete
        [issue] = report.errors
        assert issue.code == code
        assert message in issue.message
        if location is None:
            assert issue.location is None
        else:
            assert issue.location == DataLocation("config.toml", location)
            assert issue.location_precision == "exact"
        assert doc.types is policy


def test_type_testing_is_non_mutating_for_matches_and_mismatches():
    doc = TomlDocument({"n": 3}, source="config.toml")
    policy = doc.types
    assert not doc.test_type("/n", "xs:double").has_errors
    [issue] = doc.test_type("/n", "xs:date").errors
    assert issue.code == "scalar-type-invalid"
    assert issue.location == DataLocation("config.toml", "/n")
    assert issue.location_precision == "exact"
    assert doc.types is policy
    assert type(doc.value_at("/n", typed=True)) is int


def test_inference_on_typed_views_only_refines_strings_and_returns_independent_containers():
    native = {
        "a/~": ["1979-05-27", "true", "words", 1, 1.5, True, {"true": date(1979, 5, 27)}],
        "local": datetime(1979, 5, 27, 7, 32),
        "offset": datetime.fromisoformat("1979-05-27T07:32:00+23:59"),
        "clock": time(7, 32),
    }
    doc = from_toml_data(native, types=TypePolicy.infer())
    view = doc.value_at("", typed=True)
    items = view["a/~"]
    assert items[0].to_date() == date(1979, 5, 27)
    assert items[1] is True
    assert items[2:6] == ["words", 1, 1.5, True]
    assert [type(item) for item in items[2:6]] == [str, int, float, bool]
    assert type(items[6]["true"]) is date
    assert doc.value_at("/a~1~0/0", typed=True) == xsd.Date("1979-05-27")
    assert type(view["local"]) is datetime and view["local"].utcoffset() is None
    assert type(view["offset"]) is datetime
    assert view["offset"].utcoffset() == timedelta(hours=23, minutes=59)
    assert type(view["clock"]) is time
    items[6].clear()
    items.append(9)
    assert doc.to_data() == native

    [root] = doc.to_xdm()
    [array] = root.get(XdmAtomic.string("a/~"))
    assert isinstance(array, XdmArray)
    assert array.get(2) == (XdmAtomic.boolean(True),)
    assert array.get(3) == (XdmAtomic.string("words"),)
    assert array.get(4) == (XdmAtomic.integer(1),)
    assert array.get(5) == (XdmAtomic.double(1.5),)
    [table] = array.get(7)
    assert isinstance(table, XdmMap)
    assert table.get(XdmAtomic.string("true"))[0].value.to_date() == date(1979, 5, 27)
    [local] = root.get(XdmAtomic.string("local"))
    [offset] = root.get(XdmAtomic.string("offset"))
    assert local.value.to_datetime().utcoffset() is None
    assert offset.value.to_datetime() == native["offset"]
    assert offset.value.to_datetime().utcoffset() == timedelta(0)


def test_custom_pin_is_document_local_and_precedes_inference():
    policy = TypePolicy.infer()
    first = from_toml_data({"a/b": {"~": ["true"]}}, types=policy)
    second = from_toml_data({"a/b": {"~": ["true"]}}, types=policy)
    adapter = ScalarAdapter(lambda text: text.upper(), str, lambda value: XdmAtomic.string(value))
    pointer = "/a~1b/~0/0"
    assert not first.pin_type(pointer, adapter).has_errors
    assert first.types is not policy and first.types.pins[pointer] is adapter
    assert second.types is policy and not policy.pins
    with pytest.raises(TypeError):
        first.types.pins[pointer] = adapter
    assert first.value_at("/a~1b", typed=True) == {"~": ["TRUE"]}
    assert second.value_at(pointer, typed=True) is True
    assert first.to_data() == second.to_data() == {"a/b": {"~": ["true"]}}
    [table] = first.to_xdm()[0].get(XdmAtomic.string("a/b"))
    [array] = table.get(XdmAtomic.string("~"))
    assert array.get(1) == (XdmAtomic.string("TRUE"),)


def test_failed_inference_policy_pin_names_the_nested_occurrence_in_every_typed_view():
    doc = TomlDocument({"a/b": [{"~": "true"}]}, source="options.toml", types=TypePolicy.infer())
    pointer = "/a~1b/0/~0"
    [issue] = doc.pin_type(pointer, "xs:date").errors
    assert issue.location == DataLocation("options.toml", pointer)
    assert doc.types.pins[pointer] is TypePolicy.resolve("xs:date")
    for read in (lambda: doc.value_at("/a~1b/0", typed=True), doc.to_xdm):
        with pytest.raises(ScalarTypeError) as caught:
            read()
        assert caught.value.location == DataLocation("options.toml", pointer)
        assert "TOML value" in str(caught.value)
    assert doc.value_at(pointer) == "true"
    assert doc.to_toml() == '"a/b" = [{"~" = "true"}]\n'
    assert not doc.pin_type(pointer, "xs:boolean").has_errors
    assert doc.value_at(pointer, typed=True) is True


@pytest.mark.parametrize(("token", "text"), [("nan", "NaN"), ("inf", "INF"), ("-inf", "-INF")])
def test_pins_see_xsd_lexical_nonfinite_values(token, text):
    doc = from_toml(f"n = {token}")
    assert not doc.pin_type("/n", "xs:string").has_errors
    assert doc.value_at("/n", typed=True) == text
    assert doc.to_xdm()[0].get(XdmAtomic.string("n")) == (XdmAtomic.string(text),)
    assert doc.to_toml() == f"n = {token}\n"
    assert not math.isfinite(doc.value_at("/n"))


def test_a_datetime_pin_uses_utc_lexical_for_a_wide_offset():
    doc = from_toml("at = 1979-05-27T07:32:00+23:59")
    policy = TypePolicy.native().with_pin("/at", "xs:dateTime")
    pinned = from_toml_data(doc.to_data(), types=policy)
    assert str(pinned.value_at("/at", typed=True)) == "1979-05-26T07:33:00Z"
    assert pinned.to_xdm()[0].get(XdmAtomic.string("at")) == doc.to_xdm()[0].get(
        XdmAtomic.string("at")
    )
    assert pinned.value_at("/at").utcoffset() == timedelta(hours=23, minutes=59)
