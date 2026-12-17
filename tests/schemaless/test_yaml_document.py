"""Behavior of native YAML documents, streams, reports, and RFC 6901 reads."""

from __future__ import annotations

import hashlib
import io
import sys
from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from datetime import date

import pytest

from pyxsd.document import Document
from pyxsd.schemaless import (
    JsonDocument,
    NativeYamlValue,
    SchemalessDocument,
    TomlDocument,
    YamlDocument,
    YamlDocumentReport,
    YamlLimitError,
    YamlLimits,
    YamlParseError,
    YamlStream,
    from_yaml,
    from_yaml_stream,
)
from pyxsd.schemaless import errors as errors_module
from pyxsd.schemaless import yaml_document as yaml_document_module
from pyxsd.schemaless import yaml_values as yaml_values_module
from pyxsd.schemaless.yaml_document import _YamlPointerError
from pyxsd.source_spans import SourceIndex


def test_from_yaml_requires_exactly_one_document():
    doc = from_yaml("a: 1\n")
    assert isinstance(doc, YamlDocument)
    assert doc.source == "<memory>"
    assert doc.index == 0
    assert doc.report == YamlDocumentReport(index=0, source="<memory>", line=1, column=1)
    assert doc.to_data() == {"a": 1}

    with pytest.raises(YamlParseError, match="exactly one YAML document") as caught:
        from_yaml("a: 1\n---\nb: 2\n")
    assert caught.value.source == "<memory>"
    assert (caught.value.line, caught.value.column) == (2, 1)

    with pytest.raises(YamlParseError, match="exactly one YAML document"):
        from_yaml("")


def test_from_yaml_stream_reports_documents_and_source_indexes():
    source = "---\na: 1\n---\n- 2\n---\n"
    stream = from_yaml_stream(source)
    assert isinstance(stream, YamlStream)
    assert isinstance(stream, Sequence)
    assert [document.to_data() for document in stream.documents] == [
        {"a": 1},
        [2],
        None,
    ]
    assert [document.index for document in stream.documents] == [0, 1, 2]
    assert all(document.source == "<memory>" for document in stream.documents)
    assert len(stream.documents) == len(stream.reports) == len(stream.source_indexes) == 3
    assert [report.index for report in stream.reports] == [0, 1, 2]
    assert all(isinstance(report, YamlDocumentReport) for report in stream.reports)
    assert all(report.source == "<memory>" for report in stream.reports)
    assert [report.line for report in stream.reports] == [2, 4, 6]
    assert all(report.column == 1 for report in stream.reports)
    assert [document.report for document in stream.documents] == list(stream.reports)

    for index, source_index in enumerate(stream.source_indexes):
        assert isinstance(source_index, SourceIndex)
        assert source_index.source == "<memory>"
        assert source_index.digest == hashlib.sha256(source_index.content).hexdigest()
        assert source_index.span(()) is None
        assert source_index.extract(()) is None
        assert source_index.content == (b"a: 1\n", b"- 2\n", b"")[index]

    assert len(stream) == 3
    assert stream[0] is stream.documents[0]
    assert stream[-1].to_data() is None
    assert stream[1:] == stream.documents[1:]
    assert list(stream) == list(stream.documents)
    assert 2 in [document.index for document in stream]
    with pytest.raises(FrozenInstanceError):
        stream.documents = ()  # type: ignore[misc]
    with pytest.raises(AttributeError):
        stream.documents = ()  # type: ignore[misc]


def test_empty_stream_and_document_report():
    empty = from_yaml_stream("")
    assert isinstance(empty, YamlStream)
    assert empty.documents == ()
    assert empty.reports == ()
    assert empty.source_indexes == ()
    assert len(empty) == 0
    assert empty[0:] == ()

    single = from_yaml_stream("---\n")
    assert len(single.documents) == 1
    assert single.documents[0].to_data() is None
    assert single.reports[0].line == 2
    assert single.reports[0].column == 1


def test_document_report_and_stream_are_frozen_slotted_records():
    report = YamlDocumentReport(index=0, source="<memory>", line=1, column=1)
    assert not hasattr(report, "__dict__")
    assert report == YamlDocumentReport(0, "<memory>", 1, 1)
    with pytest.raises(FrozenInstanceError):
        report.index = 1  # type: ignore[misc]
    stream = YamlStream((), (), ())
    assert not hasattr(stream, "__dict__")
    assert stream.documents == ()
    assert stream.reports == ()
    assert stream.source_indexes == ()
    coercing = YamlStream([], [], [])
    assert coercing.documents == ()
    assert type(coercing.documents) is tuple
    assert coercing.reports == ()
    assert type(coercing.reports) is tuple
    assert coercing.source_indexes == ()
    assert type(coercing.source_indexes) is tuple


def test_stream_sources_keep_names_in_documents_reports_and_indexes(tmp_path):
    path = tmp_path / "input.yaml"
    path.write_text("---\na: 1\n---\nb: 2\n", encoding="utf-8")
    with path.open("rb") as stream:
        parsed = from_yaml_stream(stream)
    assert all(document.source == str(path) for document in parsed.documents)
    assert all(report.source == str(path) for report in parsed.reports)
    assert all(source_index.source == str(path) for source_index in parsed.source_indexes)
    assert [document.to_data() for document in parsed.documents] == [{"a": 1}, {"b": 2}]

    named = io.BytesIO(b"---\na: 1\n---\nb: 2\n")
    named.name = "stream.yaml"  # type: ignore[attr-defined]
    named_stream = from_yaml_stream(named)
    assert [report.source for report in named_stream.reports] == [
        "stream.yaml",
        "stream.yaml",
    ]

    numbered = io.StringIO("a: 1")
    numbered.name = 7  # type: ignore[attr-defined]
    assert from_yaml_stream(numbered).reports[0].source == "<memory>"


def test_document_owns_data_and_value_at_returns_independent_containers():
    source = {
        "a/b": {"~key": [10, 20]},
        "": "root-property",
        "numbers": [1, 2],
        "date": date(2026, 1, 2),
    }
    doc = from_yaml(
        '"a/b":\n  "~key": [10, 20]\n"": root-property\nnumbers: [1, 2]\ndate: 2026-01-02\n'
    )
    assert doc.to_data() == source
    assert doc.value_at("/a~1b/~0key/1") == 20
    assert doc.value_at("/a~1b/~0key/0") == 10
    assert doc.value_at("/a~1b/~0key") == [10, 20]
    assert doc.value_at("/") == "root-property"
    assert doc.value_at("") == source
    assert doc.value_at("/numbers") == [1, 2]
    assert doc.value_at("/date") == date(2026, 1, 2)
    assert type(doc.value_at("/date")) is date
    assert doc.value_at("/numbers/0") == 1

    numbers = doc.value_at("/numbers")
    assert type(numbers) is list
    numbers.append(3)
    root = doc.value_at("")
    assert type(root) is dict
    root["numbers"].append(4)
    root["a/b"]["~key"].append(5)
    assert doc.to_data() == source
    assert doc.value_at("/numbers") == [1, 2]
    assert doc.value_at("/a~1b/~0key") == [10, 20]


def test_scalar_root_documents_support_to_data_and_value_at():
    doc = from_yaml("42\n")
    assert doc.to_data() == 42
    assert type(doc.to_data()) is int
    assert doc.value_at("") == 42
    assert doc.value_at("").__class__ is int
    with pytest.raises(_YamlPointerError) as caught:
        doc.value_at("/x")
    assert caught.value.code == "unknown-yaml-pointer"
    assert "YAML pointer" in str(caught.value)


def test_aliases_are_preserved_in_copies_and_independent_of_the_document():
    doc = from_yaml("first: &shared\n  items: [1, 2]\nsecond: *shared\nthird: *shared\n")
    copied = doc.to_data()
    assert copied["first"] is copied["second"] is copied["third"]
    assert copied["first"] == {"items": [1, 2]}
    copied["first"]["items"].append(3)
    assert copied["second"]["items"] == [1, 2, 3]
    assert doc.to_data()["second"]["items"] == [1, 2]
    assert doc.value_at("/first/items") == [1, 2]

    selected = doc.value_at("/first")
    assert selected is not doc.value_at("/first")
    selected["items"].append(8)
    assert doc.to_data()["first"]["items"] == [1, 2]


def test_non_string_scalar_keys_are_not_stringified_for_pointers():
    doc = from_yaml("1: integer\n'1': text\nfalse: boolean\n")
    assert doc.to_data() == {1: "integer", "1": "text", False: "boolean"}
    assert doc.value_at("/1") == "text"
    with pytest.raises(_YamlPointerError) as caught:
        doc.value_at("/true")
    assert caught.value.code == "unknown-yaml-pointer"
    assert "the YAML pointer '/true'" in str(caught.value)


@pytest.mark.parametrize(
    ("pointer", "code", "message"),
    [
        (7, "invalid-yaml-pointer", "a YAML pointer must be a string"),
        ("d", "invalid-yaml-pointer", "the YAML pointer 'd' must be empty or start with '/'"),
        (
            "/a~2",
            "invalid-yaml-pointer",
            "the YAML pointer '/a~2' contains an invalid escape",
        ),
        (
            "/a~",
            "invalid-yaml-pointer",
            "the YAML pointer '/a~' contains an invalid escape",
        ),
        (
            "/missing",
            "unknown-yaml-pointer",
            "the YAML pointer '/missing' does not address a present member",
        ),
        (
            "/a/1",
            "unknown-yaml-pointer",
            "the YAML pointer '/a/1' names an out-of-range array index",
        ),
        (
            "/a/01",
            "unknown-yaml-pointer",
            "the YAML pointer '/a/01' uses a leading zero in an array index",
        ),
        (
            "/a/-",
            "unknown-yaml-pointer",
            "the YAML pointer '/a/-' names the append position '-'",
        ),
        (
            "/a/\u00b9",
            "unknown-yaml-pointer",
            "the YAML pointer '/a/\u00b9' does not contain a canonical array index",
        ),
        (
            "/s/x",
            "unknown-yaml-pointer",
            "the YAML pointer '/s/x' traverses a scalar value",
        ),
    ],
)
def test_pointer_failures_name_yaml_with_exact_messages_and_codes(pointer, code, message):
    doc = from_yaml("a: [1]\ns: x\n")
    with pytest.raises(_YamlPointerError) as caught:
        doc.value_at(pointer)
    error = caught.value
    assert error.code == code
    assert str(error) == message
    assert isinstance(error, TypeError)
    assert isinstance(error, ValueError)
    assert "JSON Pointer" not in str(error)
    assert str(error.__cause__).replace("JSON Pointer", "YAML pointer") == message


def test_unknown_pointer_wording_keeps_json_pointer_as_a_literal_key():
    doc = from_yaml("a: 1\n")
    with pytest.raises(_YamlPointerError) as caught:
        doc.value_at("/JSON Pointer")
    assert caught.value.code == "unknown-yaml-pointer"
    assert str(caught.value) == (
        "the YAML pointer '/JSON Pointer' does not address a present member"
    )
    assert str(caught.value.__cause__) == (
        "the JSON Pointer '/JSON Pointer' does not address a present member"
    )


def test_overlong_array_index_still_names_the_yaml_pointer():
    doc = from_yaml("a: [1]\n")
    pointer = "/a/" + "9" * 641
    previous = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        with pytest.raises(ValueError) as caught:
            doc.value_at(pointer)
    finally:
        sys.set_int_max_str_digits(previous)
    assert caught.value.code == "unknown-yaml-pointer"
    assert str(caught.value).startswith(f"the YAML pointer {pointer!r}: ")


def test_a_yaml_document_is_not_xml_json_toml_or_a_validation_report():
    doc = from_yaml("a: 1\n")
    assert isinstance(doc, YamlDocument)
    for other in (Document, SchemalessDocument, JsonDocument, TomlDocument):
        assert not isinstance(doc, other)
    assert isinstance(doc.report, YamlDocumentReport)
    assert not hasattr(doc.report, "issues")
    assert not hasattr(doc.report, "has_errors")
    for name in (
        "is_valid",
        "require_valid",
        "test_type",
        "pin_type",
        "profile",
        "to_xdm",
        "to_json_document",
        "to_json",
        "to_xml",
        "to_toml",
    ):
        assert not hasattr(doc, name), name
    with pytest.raises(AttributeError):
        doc.report = doc.report  # type: ignore[misc]


def test_yaml_public_names_are_the_document_module_exports():
    import pyxsd.schemaless as schemaless

    assert schemaless.YamlDocument is yaml_document_module.YamlDocument
    assert schemaless.YamlDocumentReport is yaml_document_module.YamlDocumentReport
    assert schemaless.YamlStream is yaml_document_module.YamlStream
    assert schemaless.from_yaml is yaml_document_module.from_yaml
    assert schemaless.from_yaml_stream is yaml_document_module.from_yaml_stream
    assert schemaless.YamlLimits is yaml_values_module.YamlLimits
    assert schemaless.NativeYamlValue is yaml_values_module.NativeYamlValue
    assert schemaless.YamlParseError is errors_module.YamlParseError
    assert schemaless.YamlLimitError is errors_module.YamlLimitError
    assert schemaless.YamlProjectionError is errors_module.YamlProjectionError
    assert set(yaml_document_module.__all__) == {
        "YamlDocument",
        "YamlDocumentReport",
        "YamlStream",
        "from_yaml",
        "from_yaml_stream",
    }
    assert "YamlDocument" in schemaless.__all__
    assert schemaless.__all__.count("YamlDocument") == 1
    assert YamlLimits is yaml_values_module.YamlLimits
    assert NativeYamlValue is yaml_values_module.NativeYamlValue
    assert YamlStream is yaml_document_module.YamlStream
    assert YamlLimitError is errors_module.YamlLimitError
    assert YamlParseError is errors_module.YamlParseError
    assert from_yaml is yaml_document_module.from_yaml
    assert from_yaml_stream is yaml_document_module.from_yaml_stream
    assert YamlDocumentReport is yaml_document_module.YamlDocumentReport
