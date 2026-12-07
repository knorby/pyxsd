"""Shared RFC 6901 pointer mechanics for native data models."""

import pytest

from pyxsd.schemaless.data_pointers import (
    escape_pointer_segment,
    pointer_syntax,
    resolve_pointer,
)


def test_pointer_lookup_preserves_json_edge_semantics():
    value = {"a/b": {"~key": [10, 20]}, "": "empty", "scalar": "x"}
    assert resolve_pointer(value, "/a~1b/~0key/1") == 20
    assert resolve_pointer(value, "/") == "empty"
    assert escape_pointer_segment("a~/b") == "a~0~1b"
    for pointer in ("/a~1b/~0key/01", "/a~1b/~0key/-", "/scalar/x"):
        with pytest.raises(ValueError):
            resolve_pointer(value, pointer)


def test_pointer_syntax_rejects_bad_escapes_and_relative_form():
    assert pointer_syntax("") == ""
    assert pointer_syntax("/a~0b/~1") == ""
    assert pointer_syntax("relative")
    assert pointer_syntax("/bad~2escape")
