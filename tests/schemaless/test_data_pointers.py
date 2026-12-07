"""Shared RFC 6901 pointer mechanics for native data models."""

import pytest

from pyxsd.schemaless.data_pointers import (
    escape_pointer_segment,
    pointer_syntax,
    resolve_pointer,
)


def test_pointer_mechanics_share_one_rfc6901_contract():
    value = {"a/b": {"~key": [10, 20]}, "": "empty", "scalar": "x"}
    assert resolve_pointer(value, "") is value
    assert resolve_pointer(value, "/a~1b/~0key/1") == 20
    assert resolve_pointer(value, "/") == "empty"
    assert escape_pointer_segment("a~/b") == "a~0~1b"
    assert resolve_pointer({"a~/b": True}, "/" + escape_pointer_segment("a~/b")) is True
    with pytest.raises(TypeError, match="must be a string"):
        resolve_pointer(value, 1)
    for pointer in (
        "/a~1b/~0key/01",
        "/a~1b/~0key/-",
        "/a~1b/~0key/2",
        "/a~1b/~0key/¹",
        "/a~1b/missing",
        "/scalar/x",
        "/a~2",
    ):
        with pytest.raises(ValueError, match="the JSON Pointer"):
            resolve_pointer(value, pointer)


def test_pointer_syntax_names_the_exact_reason():
    assert pointer_syntax("") == ""
    assert pointer_syntax("/a~0b/~1") == ""
    assert pointer_syntax("relative") == "must be empty or start with '/'"
    assert pointer_syntax("/bad~2escape") == "contains an invalid escape"
    assert pointer_syntax("/trailing~") == "contains an invalid escape"
