"""Behavior of safe native YAML 1.1 values, limits, and optional dependency."""

from __future__ import annotations

import io
import math
import os
import shutil
import subprocess
import sys
import tomllib
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import pyxsd.schemaless as schemaless
import pyxsd.schemaless.yaml_values as yaml_values_module
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import DataLocation
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.schemaless import (
    NativeYamlValue,
    YamlLimitError,
    YamlLimits,
    YamlParseError,
    YamlProjectionError,
    from_yaml,
    from_yaml_stream,
)
from pyxsd.schemaless.yaml_values import _yaml_error_details

_ISO_BYTES = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00"
    b"\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00"
    b"\x01\x00\x01\x00\x00\x02\x01D\x00;"
)


class _Chunks:
    """A stream yielding chunks and an end-of-input marker."""

    def __init__(self, chunks, name=None):
        self._chunks = [*chunks]
        self.name = name
        self.reads = 0

    def read(self, size=-1):
        self.reads += 1
        if not self._chunks:
            return ""
        return self._chunks.pop(0)


class _BytesChunks(_Chunks):
    def __init__(self, chunks, name=None):
        super().__init__(chunks, name)

    def read(self, size=-1):
        self.reads += 1
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class _Unreadable:
    read = 1


class _Text(str):
    pass


class _NamedStream(io.StringIO):
    def __init__(self, text, name):
        super().__init__(text)
        self._name = name

    @property
    def name(self):
        return self._name


class _RenamingStream(io.StringIO):
    def __init__(self, text):
        super().__init__(text)
        self.reads = 0

    @property
    def name(self):
        self.reads += 1
        return f"input-{self.reads}.yaml"


class _RaisingLoader:
    def __init__(self, *args, **kwargs):
        raise RecursionError("host recursion")


def test_yaml_1_1_scalars_and_null_forms():
    source = """
yes_value: yes
no_value: no
on_value: on
off_value: off
true_value: TRUE
false_value: False
octal_value: 0777
binary_value: 0b1010
hex_value: 0x1F
underscored: 12_345
sexagesimal: 12:34:56
integer: 42
negative: -7
zero: 0
float_value: 1.5
sexagesimal_float: 190:20:30.5
nan_value: .NaN
inf_value: .Inf
negative_inf: -.inf
date_value: 2001-12-14
utc_datetime: 2001-12-14T21:59:43.10Z
offset_datetime: 2001-12-14t21:59:43.10-05:00
binary_bytes: !!binary |
  R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7
null_word: null
null_tilde: ~
null_empty:
empty_string: ""
"""
    data = from_yaml(source).to_data()
    assert data["yes_value"] is True
    assert data["no_value"] is False
    assert data["on_value"] is True
    assert data["off_value"] is False
    assert data["true_value"] is True
    assert data["false_value"] is False
    assert [type(data[key]) for key in ("yes_value", "no_value", "true_value")] == [
        bool,
        bool,
        bool,
    ]
    assert data["octal_value"] == 511
    assert type(data["octal_value"]) is int
    assert data["binary_value"] == 10
    assert data["hex_value"] == 31
    assert data["underscored"] == 12345
    assert data["sexagesimal"] == 45296
    assert data["integer"] == 42
    assert data["negative"] == -7
    assert data["zero"] == 0
    assert data["float_value"] == 1.5
    assert type(data["float_value"]) is float
    assert data["sexagesimal_float"] == 190 * 3600 + 20 * 60 + 30.5
    assert math.isnan(data["nan_value"])
    assert data["inf_value"] == math.inf
    assert data["negative_inf"] == -math.inf
    assert data["date_value"] == date(2001, 12, 14)
    assert type(data["date_value"]) is date
    assert data["utc_datetime"] == datetime(2001, 12, 14, 21, 59, 43, 100000, tzinfo=UTC)
    assert data["offset_datetime"] == datetime(
        2001, 12, 14, 21, 59, 43, 100000, tzinfo=timezone(timedelta(hours=-5))
    )
    assert data["binary_bytes"] == _ISO_BYTES
    assert type(data["binary_bytes"]) is bytes
    assert data["null_word"] is None
    assert data["null_tilde"] is None
    assert data["null_empty"] is None
    assert data["empty_string"] == ""
    assert type(data["empty_string"]) is str


def test_root_scalars_and_empty_document_forms():
    assert from_yaml("yes").to_data() is True
    assert from_yaml("0777").to_data() == 511
    assert from_yaml("12:34:56").to_data() == 45296
    assert math.isnan(from_yaml(".nan").to_data())
    assert from_yaml("-.inf").to_data() == -math.inf
    assert from_yaml("!!binary QQ==").to_data() == b"A"
    assert from_yaml("---\n").to_data() is None
    assert from_yaml("null").to_data() is None
    assert from_yaml("~").to_data() is None
    assert from_yaml("''").to_data() == ""
    assert from_yaml("[]").to_data() == []
    assert from_yaml("{}").to_data() == {}


def test_mapping_keys_may_be_scalar_native_values():
    source = """
1: integer
false: boolean
null: empty
2001-12-14: day
!!binary QQ==: binary
'1': text
"""
    data = from_yaml(source).to_data()
    assert data == {
        1: "integer",
        False: "boolean",
        None: "empty",
        date(2001, 12, 14): "day",
        b"A": "binary",
        "1": "text",
    }


@pytest.mark.parametrize(
    ("source", "line", "column", "key"),
    [
        ("a: 1\na: 2\n", 2, 1, "a"),
        ("outer:\n  inner: 1\n  inner: 2\n", 3, 3, "inner"),
        ("1: one\n01: two\n", 2, 1, "1"),
    ],
)
def test_duplicate_mapping_keys_are_rejected_with_source_mark(source, line, column, key):
    with pytest.raises(YamlParseError) as caught:
        from_yaml(source)
    error = caught.value
    assert error.source == "<memory>"
    assert (error.line, error.column) == (line, column)
    assert "duplicate key" in str(error)
    assert "YAML mapping" in str(error)
    assert key in str(error)


@pytest.mark.parametrize(
    ("source", "tag"),
    [
        ("!custom value\n", "!custom"),
        ("!!python/object/apply:os.system ['true']\n", "python/object/apply"),
        ("!!python/name:os.system ''\n", "python/name"),
        ("!!omap [a: 1]\n", "omap"),
        ("!!pairs [a: 1]\n", "pairs"),
        ("value: !tagged {a: 1}\n", "!tagged"),
    ],
)
def test_unknown_and_unsupported_tags_are_rejected_with_source_mark(source, tag):
    with pytest.raises(YamlParseError) as caught:
        from_yaml(source)
    error = caught.value
    assert error.source == "<memory>"
    assert error.line == 1
    assert error.column == (8 if source.startswith("value:") else 1)
    assert "unsupported YAML tag" in str(error)
    assert tag in str(error)


def test_python_object_constructors_are_never_registered_or_run(tmp_path):
    import yaml

    before_constructors = dict(yaml.SafeLoader.yaml_constructors)
    before_multi = dict(yaml.SafeLoader.yaml_multi_constructors)
    assert not any(isinstance(tag, str) and "python" in tag for tag in before_constructors)
    marker = tmp_path / "marker"
    source = f"!!python/object/apply:os.system ['touch {marker}']\n"
    with pytest.raises(YamlParseError, match=r"python/object"):
        from_yaml(source)
    assert not marker.exists()
    assert yaml.SafeLoader.yaml_constructors == before_constructors
    assert yaml.SafeLoader.yaml_multi_constructors == before_multi


def test_sets_are_rejected_explicitly():
    with pytest.raises(YamlParseError, match="sets are not supported") as caught:
        from_yaml("!!set {a, b}\n")
    assert caught.value.source == "<memory>"
    assert (caught.value.line, caught.value.column) == (1, 1)


def test_merge_keys_are_rejected_as_unsupported_tags():
    source = "base: &base {a: 1}\nitem:\n  <<: *base\n"
    with pytest.raises(YamlParseError, match="unsupported YAML tag") as caught:
        from_yaml(source)
    assert "merge" in str(caught.value)
    assert (caught.value.line, caught.value.column) == (3, 3)


@pytest.mark.parametrize(
    ("source", "line", "column"),
    [
        ("? [a, b]\n: value\n", 1, 3),
        ("? {a: b}\n: value\n", 1, 3),
    ],
)
def test_complex_mapping_keys_are_rejected_without_stringifying(source, line, column):
    with pytest.raises(YamlParseError) as caught:
        from_yaml(source)
    error = caught.value
    assert "complex YAML mapping keys are not supported" in str(error)
    assert "scalar values" in str(error)
    assert (error.line, error.column) == (line, column)


@pytest.mark.parametrize(
    ("source", "fragment"),
    [
        ("!!int nope\n", "invalid literal"),
        ("!!bool maybe\n", "maybe"),
        ("!!timestamp nope\n", "groupdict"),
        ("!!binary 'A'\n", "base64"),
    ],
)
def test_scalar_constructor_failures_are_parse_errors(source, fragment):
    with pytest.raises(YamlParseError) as caught:
        from_yaml(source)
    error = caught.value
    assert error.source == "<memory>"
    assert (error.line, error.column) == (1, 1)
    assert fragment in str(error)
    assert error.__cause__ is not None


def test_aliases_preserve_safe_values_and_owned_copies():
    source = """
defaults: &defaults
  items: [1, 2]
  label: hello
copy: *defaults
scalar: &scalar 42
again: *scalar
"""
    doc = from_yaml(source)
    data = doc.to_data()
    assert data["defaults"] == {"items": [1, 2], "label": "hello"}
    assert data["defaults"] is data["copy"]
    assert data["scalar"] == data["again"] == 42

    data["defaults"]["items"].append(3)
    assert data["copy"]["items"] == [1, 2, 3]
    assert doc.value_at("/defaults/items") == [1, 2]
    assert doc.value_at("/copy/items") == [1, 2]
    assert doc.to_data()["defaults"]["items"] == [1, 2]

    first = doc.value_at("/defaults")
    second = doc.value_at("/defaults")
    assert first == second
    assert first is not second
    assert first["items"] is not second["items"]
    first["items"].append(9)
    assert doc.value_at("/defaults/items") == [1, 2]


@pytest.mark.parametrize(
    ("source", "line", "column"),
    [
        ("a: &a [*a]\n", 1, 8),
        ("a: &a\n  - *a\n", 2, 5),
        ("self: &self {back: *self}\n", 1, 20),
        ("outer: [[&outer [*outer]]]\n", 1, 18),
    ],
)
def test_recursive_aliases_are_rejected_with_source_mark(source, line, column):
    with pytest.raises(YamlParseError) as caught:
        from_yaml(source)
    error = caught.value
    assert error.source == "<memory>"
    assert "recursive alias" in str(error)
    assert "cycle" in str(error)
    assert (error.line, error.column) == (line, column)


def test_alias_budget_counts_references_across_a_stream():
    source = "a: &a [1]\nb: *a\nc: *a\n"
    with pytest.raises(YamlLimitError, match="max_aliases=1") as caught:
        from_yaml(source, limits=YamlLimits(max_aliases=1))
    assert "line 3, column 4" in str(caught.value)
    assert from_yaml(source, limits=YamlLimits(max_aliases=2)).to_data() == {
        "a": [1],
        "b": [1],
        "c": [1],
    }
    stream_source = "---\na: &a [1]\nb: *a\n---\nc: &c [2]\nd: *c\n"
    with pytest.raises(YamlLimitError, match="max_aliases=1"):
        from_yaml_stream(stream_source, limits=YamlLimits(max_aliases=1))
    assert len(from_yaml_stream(stream_source, limits=YamlLimits(max_aliases=2)).documents) == 2


def test_node_budget_counts_unique_nodes_across_documents():
    with pytest.raises(YamlLimitError, match="max_nodes=4"):
        from_yaml("a: [1, 2]\n", limits=YamlLimits(max_nodes=4))
    assert from_yaml("a: [1, 2]\n", limits=YamlLimits(max_nodes=5)).to_data() == {"a": [1, 2]}
    stream_source = "---\n1\n---\n2\n"
    with pytest.raises(YamlLimitError, match="max_nodes=1"):
        from_yaml_stream(stream_source, limits=YamlLimits(max_nodes=1))
    assert len(from_yaml_stream(stream_source, limits=YamlLimits(max_nodes=2)).documents) == 2


def test_depth_budget_reports_deepest_mark_and_normalizes_empty_containers():
    with pytest.raises(YamlLimitError, match="max_depth=2") as caught:
        from_yaml("[[1]]\n", limits=YamlLimits(max_depth=2))
    assert "line 1, column 3" in str(caught.value)
    assert from_yaml("[[1]]\n", limits=YamlLimits(max_depth=3)).to_data() == [[1]]
    assert from_yaml("[]", limits=YamlLimits(max_depth=1)).to_data() == []
    assert from_yaml("{}", limits=YamlLimits(max_depth=1)).to_data() == {}
    with pytest.raises(YamlLimitError, match="max_depth=1"):
        from_yaml("a: 1", limits=YamlLimits(max_depth=1))
    with pytest.raises(YamlLimitError, match="max_depth=2"):
        from_yaml("a: &x [1]\nb: *x\n", limits=YamlLimits(max_depth=2))
    assert from_yaml("a: &x [1]\nb: *x\n", limits=YamlLimits(max_depth=3)).to_data() == {
        "a": [1],
        "b": [1],
    }


def test_mapping_entry_budget_applies_to_each_mapping():
    with pytest.raises(YamlLimitError, match="max_mapping_entries=1") as caught:
        from_yaml("a: 1\nb: 2\n", limits=YamlLimits(max_mapping_entries=1))
    assert "line 1, column 1" in str(caught.value)
    assert from_yaml("a: 1\nb: 2\n", limits=YamlLimits(max_mapping_entries=2)).to_data() == {
        "a": 1,
        "b": 2,
    }
    nested = "a:\n  b: 1\nc:\n  d: 2\n"
    assert from_yaml(nested, limits=YamlLimits(max_mapping_entries=2)).to_data() == {
        "a": {"b": 1},
        "c": {"d": 2},
    }
    assert from_yaml("[1, 2, 3]\n", limits=YamlLimits(max_mapping_entries=1)).to_data() == [
        1,
        2,
        3,
    ]


def test_scalar_byte_budget_counts_decoded_scalar_content():
    assert from_yaml("a: \u00e9\n", limits=YamlLimits(max_scalar_bytes=2)).to_data() == {
        "a": "\u00e9"
    }
    with pytest.raises(YamlLimitError, match="max_scalar_bytes=1") as caught:
        from_yaml("a: \u00e9\n", limits=YamlLimits(max_scalar_bytes=1))
    assert "line 1, column 4" in str(caught.value)
    assert from_yaml('a: "\\u00e9"\n', limits=YamlLimits(max_scalar_bytes=2)).to_data() == {
        "a": "\u00e9"
    }
    with pytest.raises(YamlLimitError, match="max_scalar_bytes=1"):
        from_yaml('a: "\\u00e9"\n', limits=YamlLimits(max_scalar_bytes=1))
    with pytest.raises(YamlLimitError, match="max_scalar_bytes=3"):
        from_yaml("a: abcd\n", limits=YamlLimits(max_scalar_bytes=3))
    assert from_yaml("a: 1234\n", limits=YamlLimits(max_scalar_bytes=4)).to_data() == {"a": 1234}
    with pytest.raises(YamlLimitError, match="max_scalar_bytes=3"):
        from_yaml("a: 1234\n", limits=YamlLimits(max_scalar_bytes=3))
    assert from_yaml("a: [1, 2]\n", limits=YamlLimits(max_scalar_bytes=1)).to_data() == {
        "a": [1, 2]
    }
    assert from_yaml("!!binary AAAA\n", limits=YamlLimits(max_scalar_bytes=3)).to_data() == (
        b"\x00\x00\x00"
    )
    with pytest.raises(YamlLimitError, match="max_scalar_bytes=2"):
        from_yaml("!!binary AAAA\n", limits=YamlLimits(max_scalar_bytes=2))


@pytest.mark.parametrize(
    ("source", "line", "column"),
    [
        ('a: "\\uD800"\n', 1, 4),
        ('!!binary "\\uD800"\n', 1, 1),
    ],
    ids=["string", "binary"],
)
def test_scalar_byte_budget_rejects_unencodable_surrogates_with_mark(source, line, column):
    with pytest.raises(YamlParseError) as caught:
        from_yaml(source, limits=YamlLimits(max_scalar_bytes=100))
    error = caught.value
    assert error.source == "<memory>"
    assert (error.line, error.column) == (line, column)
    assert error.__cause__ is not None


def test_byte_budget_counts_utf8_and_binary_buffers():
    assert from_yaml("a: 1", limits=YamlLimits(max_bytes=4)).to_data() == {"a": 1}
    with pytest.raises(YamlLimitError, match="max_bytes=3"):
        from_yaml("a: 1", limits=YamlLimits(max_bytes=3))
    assert from_yaml("\u00e9: 1", limits=YamlLimits(max_bytes=5)).to_data() == {"\u00e9": 1}
    with pytest.raises(YamlLimitError, match="max_bytes=4"):
        from_yaml("\u00e9: 1", limits=YamlLimits(max_bytes=4))
    for source in (b"a: 1", bytearray(b"a: 1"), memoryview(b"a: 1")):
        assert from_yaml(source).to_data() == {"a": 1}
    with pytest.raises(YamlLimitError, match="max_bytes=3"):
        from_yaml(bytearray(b"a: 1"), limits=YamlLimits(max_bytes=3))


def test_utf8_bom_is_accepted_and_sources_are_copied():
    assert from_yaml("\ufeffa: 1").to_data() == {"a": 1}
    assert from_yaml(b"\xef\xbb\xbfa: 1").to_data() == {"a": 1}
    assert from_yaml_stream(b"\xef\xbb\xbf---\na: 1\n").documents[0].to_data() == {"a": 1}
    buffer = bytearray(b"a: 1")
    doc = from_yaml(buffer)
    buffer[:] = b"b: 2"
    assert doc.to_data() == {"a": 1}


def test_invalid_utf8_and_unencodable_text_are_parse_errors():
    with pytest.raises(YamlParseError, match="valid UTF-8") as caught:
        from_yaml(b"a: \xff")
    assert caught.value.source == "<memory>"
    assert (caught.value.line, caught.value.column) == (None, None)
    with pytest.raises(YamlParseError, match="valid UTF-8"):
        from_yaml('a: "\ud800"')
    with pytest.raises(YamlParseError, match="valid UTF-8"):
        from_yaml(_Chunks(['a: "\ud800"']))


def test_malformed_yaml_reports_problem_mark_and_source():
    with pytest.raises(YamlParseError) as caught:
        from_yaml("a: ]\n")
    error = caught.value
    assert error.source == "<memory>"
    assert (error.line, error.column) == (1, 4)
    assert "expected the node content" in str(error)
    assert "at line 1, column 4" in str(error)

    with pytest.raises(YamlParseError) as unprintable:
        from_yaml("\x00")
    assert (unprintable.value.line, unprintable.value.column) == (None, None)
    assert "unacceptable character" in str(unprintable.value)


def test_yaml_error_details_handles_plain_yaml_errors():
    import yaml

    line, column, detail = _yaml_error_details(yaml.YAMLError("plain failure"))
    assert (line, column, detail) == (None, None, "plain failure")


def test_named_stream_source_names_and_errors(tmp_path):
    named = _NamedStream("a: 1", "config.yaml")
    doc = from_yaml(named)
    assert doc.source == "config.yaml"
    assert doc.report.source == "config.yaml"

    renaming = _RenamingStream("a: 1")
    assert from_yaml(renaming).source == "input-1.yaml"
    assert renaming.reads == 1

    numbered = _NamedStream("a: 1", 7)
    assert from_yaml(numbered).source == "<memory>"

    malformed = _NamedStream("a: ]\n", "config.yaml")
    with pytest.raises(YamlParseError) as caught:
        from_yaml(malformed)
    assert caught.value.source == "config.yaml"
    assert str(caught.value).startswith("config.yaml: ")
    assert (caught.value.line, caught.value.column) == (1, 4)

    path = tmp_path / "input.yaml"
    path.write_text("a: ]\n", encoding="utf-8")
    with path.open("rb") as stream, pytest.raises(YamlParseError) as file_error:
        from_yaml(stream)
    assert file_error.value.source == str(path)
    assert str(path) in str(file_error.value)

    path.write_text("a: 1\n", encoding="utf-8")
    with path.open("rb") as stream:
        assert from_yaml(stream).to_data() == {"a": 1}


def test_stream_sources_join_chunks_and_reject_bad_forms():
    text_stream = _Chunks(["a: ", "1"])
    assert from_yaml(text_stream).to_data() == {"a": 1}
    assert text_stream.reads == 3

    byte_stream = _BytesChunks([b"a: ", b"1"])
    assert from_yaml(byte_stream).to_data() == {"a": 1}
    assert byte_stream.reads == 3

    empty_text = _Chunks([])
    assert from_yaml_stream(empty_text).documents == ()
    empty_bytes = _BytesChunks([])
    assert from_yaml_stream(empty_bytes).documents == ()

    for source in (
        _Chunks(["a: ", b"1"]),
        _BytesChunks([b"a: ", "1"]),
    ):
        with pytest.raises(YamlParseError, match="mixes text and bytes chunks"):
            from_yaml(source)

    with pytest.raises(YamlParseError, match="unsupported chunk type"):
        from_yaml(_Chunks([None]))

    stream = _BytesChunks([b"a: ", b"12345678"])
    with pytest.raises(YamlLimitError, match="max_bytes=5"):
        from_yaml(stream, limits=YamlLimits(max_bytes=5))
    assert stream.reads == 2


def test_non_source_objects_are_type_errors():
    with pytest.raises(TypeError, match="YAML source must be"):
        from_yaml(7)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="YAML source must be"):
        from_yaml(_Unreadable())  # type: ignore[arg-type]
    assert from_yaml(_Text("a: 1")).to_data() == {"a": 1}


def test_document_count_limits_and_exactly_one_document():
    multi = "---\na: 1\n---\nb: 2\n---\nc: 3\n"
    assert len(from_yaml_stream(multi).documents) == 3
    assert len(from_yaml_stream(multi, limits=YamlLimits(max_documents=3)).documents) == 3
    with pytest.raises(YamlLimitError, match="max_documents=2") as caught:
        from_yaml_stream(multi, limits=YamlLimits(max_documents=2))
    assert "line 5, column 1" in str(caught.value)

    with pytest.raises(YamlParseError, match="exactly one YAML document") as multiple:
        from_yaml("a: 1\n---\nb: 2\n")
    assert multiple.value.source == "<memory>"
    assert (multiple.value.line, multiple.value.column) == (2, 1)

    for empty in ("", "# only a comment\n"):
        with pytest.raises(YamlParseError, match="exactly one YAML document") as none:
            from_yaml(empty)
        assert none.value.source == "<memory>"
        assert (none.value.line, none.value.column) == (None, None)


def test_host_parser_recursion_becomes_a_limit_error(monkeypatch):
    monkeypatch.setattr(yaml_values_module, "_make_loader_class", lambda _yaml: _RaisingLoader)
    with pytest.raises(YamlLimitError, match="host parser recursion limit"):
        from_yaml("a: 1")


def test_yaml_limits_validate_all_fields_and_are_frozen_slots():
    fields = (
        "max_bytes",
        "max_documents",
        "max_aliases",
        "max_depth",
        "max_nodes",
        "max_mapping_entries",
        "max_scalar_bytes",
        "max_projection_values",
    )
    limits = YamlLimits()
    assert all(getattr(limits, name) is None for name in fields)
    assert limits == YamlLimits()
    assert not hasattr(limits, "__dict__")
    assert YamlLimits(max_projection_values=1) == YamlLimits(max_projection_values=1)
    with pytest.raises(AttributeError):
        limits.max_bytes = 1
    for name in fields:
        for value in (0, -1, True, 1.5):
            with pytest.raises(ValueError, match=f"{name} must be a positive integer or None"):
                YamlLimits(**{name: value})


def test_yaml_error_types_have_expected_hierarchy_and_fields():
    assert issubclass(YamlParseError, PyXSDError)
    assert issubclass(YamlLimitError, ResourcePolicyError)
    assert not issubclass(YamlLimitError, YamlParseError)
    parse = YamlParseError("malformed")
    assert (parse.source, parse.line, parse.column) == ("<memory>", None, None)
    located = YamlParseError("bad", source="x.yaml", line=3, column=4)
    assert (located.source, located.line, located.column) == ("x.yaml", 3, 4)

    assert issubclass(YamlProjectionError, PyXSDError)
    location = DataLocation("input.yaml", "/a/0")
    projection = YamlProjectionError("cannot project value", location=location)
    assert projection.report.issues[0].code == "yaml-json-projection"
    assert projection.report.issues[0].location == location
    assert projection.report.issues[0].location_precision == "exact"
    assert "cannot project value" in str(projection)
    assert "input.yaml#/a/0" in str(projection)


def test_yaml_names_are_exported_once_and_alias_is_public():
    exported = set(schemaless.__all__)
    assert {
        "NativeYamlValue",
        "YamlDocument",
        "YamlDocumentReport",
        "YamlLimitError",
        "YamlLimits",
        "YamlParseError",
        "YamlProjectionError",
        "YamlStream",
        "from_yaml",
        "from_yaml_stream",
    } <= exported
    assert schemaless.NativeYamlValue is NativeYamlValue
    assert schemaless.YamlLimits is YamlLimits
    assert set(yaml_values_module.__all__) == {"NativeYamlValue", "YamlLimits"}
    assert NativeYamlValue is not None


def test_missing_pyyaml_in_process_reports_actionable_capability_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "yaml", None)
    for operation in (lambda: from_yaml("a: 1"), lambda: from_yaml_stream("a: 1")):
        with pytest.raises(PyXSDError, match=r"pyxsd\[yaml\]") as caught:
            operation()
        assert caught.value.remediation is not None
        assert "pyxsd[yaml]" in caught.value.remediation.summary
        assert isinstance(caught.value.__cause__, ImportError)


def test_base_import_does_not_import_yaml_and_missing_extra_is_actionable():
    script = """
import sys
class Block:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "yaml" or fullname.startswith("yaml."):
            raise ModuleNotFoundError("blocked yaml", name=fullname)
        return None
sys.meta_path.insert(0, Block())

import pyxsd.schemaless as s
from pyxsd.exceptions import PyXSDError

assert "yaml" not in sys.modules
assert {
    "NativeYamlValue",
    "YamlDocument",
    "YamlDocumentReport",
    "YamlLimitError",
    "YamlLimits",
    "YamlParseError",
    "YamlProjectionError",
    "YamlStream",
    "from_yaml",
    "from_yaml_stream",
} <= set(s.__all__)
assert s.from_json('{"a": 1}').to_data() == {"a": 1}
assert s.from_toml("a = 1").to_data() == {"a": 1}
assert "yaml" not in sys.modules

for operation in (
    lambda: s.from_yaml("a: 1"),
    lambda: s.from_yaml_stream("a: 1"),
):
    try:
        operation()
    except PyXSDError as error:
        assert "pyxsd[yaml]" in str(error), str(error)
        assert error.remediation is not None
        assert "pyxsd[yaml]" in error.remediation.summary
    else:
        raise AssertionError("YAML parsing must require the pyxsd[yaml] extra")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_yaml_optional_extra_and_lock_metadata():
    root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["optional-dependencies"]["yaml"] == ["PyYAML>=6"]
    assert not any("pyyaml" in dependency.lower() for dependency in project["dependencies"])
    dev = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["dependency-groups"][
        "dev"
    ]
    assert "pyyaml>=6" in dev

    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    pyxsd = next(package for package in lock["package"] if package["name"] == "pyxsd")
    assert pyxsd["optional-dependencies"]["yaml"] == [{"name": "pyyaml"}]
    assert "yaml" in pyxsd["metadata"]["provides-extras"]
    assert {
        "name": "pyyaml",
        "marker": "extra == 'yaml'",
        "specifier": ">=6",
    } in pyxsd["metadata"]["requires-dist"]
    assert {"name": "pyyaml", "specifier": ">=6"} in pyxsd["metadata"]["requires-dev"]["dev"]


def test_both_projects_have_current_lockfiles():
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    root = Path(__file__).resolve().parents[2]
    for directory in (root, root / "catalog"):
        result = subprocess.run(
            [uv, "lock", "--check"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
