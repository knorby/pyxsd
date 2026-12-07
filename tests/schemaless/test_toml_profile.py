"""Bounded profile evidence for TOML storage and policy."""

from datetime import datetime
from decimal import Decimal

import pytest

from pyxsd.locations import DataLocation
from pyxsd.schemaless import (
    ProfileLimits,
    TomlDocument,
    TomlParseError,
    TypePolicy,
    from_toml,
    from_toml_data,
)


def test_profile_reports_toml_kinds_occurrences_and_interpretations():
    doc = from_toml_data({"rows": [{"at": datetime(2026, 1, 1)}, {"at": datetime(2026, 1, 2)}]})
    profile = doc.profile()
    row = profile.at("/rows/0/at")
    assert row.native_kinds == ("local-datetime",)
    assert row.nulls == 0
    assert row.interpretation == "native"
    assert profile.at("/rows", kind="array-items").occurrences == 2
    assert profile.revision_id is None


def test_mixed_array_uses_toml_kind_order_and_xsd_lexical_text():
    doc = from_toml(
        "items = [{}, [], 07:32:00, 1979-05-27, 1979-05-27T07:32:00,"
        " 1979-05-27T07:32:00+23:59, '', inf, 3, false, -inf, nan, 1.25]"
    )
    profile = doc.profile()
    row = profile.at("/items", kind="array-items")
    assert row.native_kinds == (
        "boolean",
        "integer",
        "double",
        "string",
        "offset-datetime",
        "local-datetime",
        "date",
        "time",
        "array",
        "table",
    )
    assert row.samples == (
        "07:32:00",
        "1979-05-27",
        "1979-05-27T07:32:00",
        "1979-05-26T07:33:00Z",
        "",
        "INF",
        "3",
        "false",
        "-INF",
        "NaN",
        "1.25",
    )
    assert (row.occurrences, row.nulls, row.empties, row.mixed) == (13, 0, 3, 0)
    assert (row.parents, row.min_occurs, row.max_occurs, row.missing) == (1, 13, 13, 0)
    assert profile.at("/items/0").native_kinds == ("table",)
    assert profile.at("/items/1").native_kinds == ("array",)
    assert profile.at("/items/5").native_kinds == ("offset-datetime",)
    assert profile.at("/items/4").native_kinds == ("local-datetime",)
    assert profile.complete and not profile.revision_dirty


def test_candidate_evidence_and_failed_pins_retain_exact_pointers():
    doc = TomlDocument(
        {"a/~": ["1979-05-27", "no", "01"]}, source="values.toml", types=TypePolicy.infer()
    )
    before = doc.profile()
    assert doc.pin_type("/a~1~0/1", "xs:date").has_errors
    policy = doc.types
    after = doc.profile()
    row = after.at("/a~1~0", kind="array-items")
    candidate = row.candidate("xs:date")
    assert (candidate.passed, candidate.failed) == (1, 2)
    assert candidate.first_failure == DataLocation("values.toml", "/a~1~0/1")
    assert not candidate.from_schema_annotation
    assert row.candidate_names == (
        "xs:boolean",
        "xs:integer",
        "xs:decimal",
        "xs:double",
        "xs:date",
        "xs:dateTime",
        "xs:time",
    )
    assert row.interpretations == ("inferred", "pinned", "native")
    assert row.interpretation == "mixed"
    assert before.at("/a~1~0/1").interpretation == "native"
    assert after.at("/a~1~0/1").interpretation == "pinned"
    assert doc.types is policy
    assert doc.value_at("/a~1~0") == ["1979-05-27", "no", "01"]


def test_profile_limits_bound_samples_distinct_values_and_utf8_without_cutting_evaluation():
    doc = from_toml_data({"items": ["éé", "éè", "界", "123"]})
    profile = doc.profile(ProfileLimits(max_samples=2, max_distinct=1, max_value_bytes=3))
    row = profile.at("/items", kind="array-items")
    assert row.samples == ("é", "é")
    assert row.distinct_values == ("é",)
    assert row.truncated and not profile.complete
    assert profile.at("/items/2").samples == ("界",)
    assert not profile.at("/items/2").truncated
    assert profile.at("/items/3").samples == ("123",)
    candidate = row.candidate("xs:integer")
    assert (candidate.passed, candidate.failed) == (1, 3)
    assert candidate.first_failure == DataLocation("<memory>", "/items/0")


@pytest.mark.parametrize(
    ("max_paths", "paths"),
    [
        (1, [("", "value")]),
        (2, [("", "value"), ("/items", "value")]),
        (3, [("", "value"), ("/items", "value"), ("/items", "array-items")]),
        (4, [("", "value"), ("/items", "value"), ("/items", "array-items"), ("/items/0", "value")]),
    ],
)
def test_path_budget_truncates_rows_in_document_order(max_paths, paths):
    profile = from_toml("items = [1, 2]\nafter = {}").profile(ProfileLimits(max_paths=max_paths))
    assert not profile.complete
    assert [(row.path, row.kind) for row in profile.rows] == paths
    if max_paths >= 3:
        aggregate = profile.at("/items", kind="array-items")
        assert aggregate.occurrences == 2
        assert aggregate.samples == ("1", "2")


def test_empty_tables_and_arrays_have_no_scalar_evidence():
    profile = from_toml("table = {}\narray = []").profile()
    for pointer, kind in (("/table", "table"), ("/array", "array")):
        row = profile.at(pointer)
        assert row.native_kinds == (kind,)
        assert (row.occurrences, row.empties, row.nulls) == (1, 1, 0)
        assert row.samples == ()
        assert all((candidate.passed, candidate.failed) == (0, 0) for candidate in row.candidates)
    members = profile.at("/array", kind="array-items")
    assert (members.occurrences, members.min_occurs, members.max_occurs, members.missing) == (
        0,
        0,
        0,
        1,
    )
    assert members.native_kinds == () and members.interpretation == "native"
    assert from_toml("").profile().at("").empties == 1


def test_profile_walk_does_not_recurse_and_keeps_the_exact_deep_pointer():
    value = "deep"
    for _ in range(1_100):
        value = {"~/": value}
    row = from_toml_data(value).profile().at("/~0~1" * 1_100)
    assert row.samples == ("deep",)


def test_a_value_outside_the_native_model_is_rejected_by_the_profile_walk():
    # Validation normally owns this boundary; the walk keeps a deliberate
    # guard so a future native kind cannot surface as a bare KeyError.
    doc = TomlDocument._from_owned({"bad": Decimal("1.5")}, source="bad.toml", types=None)
    with pytest.raises(TomlParseError, match=r"pointer '/bad': Decimal") as caught:
        doc.profile()
    assert caught.value.source == "bad.toml"
