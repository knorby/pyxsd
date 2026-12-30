"""Shared RFC 6901 pointer mechanics for native data models.

Native JSON and native TOML values use the same address syntax: an empty
pointer names the root, every other pointer starts with ``/``, reference
tokens escape ``~`` as ``~0`` and ``/`` as ``~1``, and array members use
canonical zero-based indices. The helpers here operate on Python's native
container shapes and know nothing about the model that produced them.

Callers own their diagnostics. These functions raise plain ``ValueError`` or
``TypeError`` and :func:`pointer_syntax` returns a reason the caller can wrap
in its own error code and message. The exception text keeps its existing JSON
wording so current diagnostics stay stable.
"""

from __future__ import annotations

import re
from typing import Any

_POINTER_BAD_ESCAPE = re.compile(r"~(?:[^01]|$)")


def pointer_syntax(pointer: str) -> str:
    """Return why *pointer* is not RFC 6901 syntax, or the empty string.

    Only the pointer's own shape is checked: the empty pointer and any pointer
    beginning with ``/`` are syntactically valid when every reference token
    contains no escape other than ``~0`` or ``~1``. Whether an addressed
    member or index exists is a lookup concern, not a syntax one.
    """
    if pointer and not pointer.startswith("/"):
        return "must be empty or start with '/'"
    if any(_POINTER_BAD_ESCAPE.search(raw) for raw in pointer.split("/")[1:]):
        return "contains an invalid escape"
    return ""


def escape_pointer_segment(segment: str) -> str:
    """Escape one RFC 6901 reference token.

    ``~`` becomes ``~0`` before ``/`` becomes ``~1``, so an escaped token
    round-trips through :func:`resolve_pointer` for any string.
    """
    return segment.replace("~", "~0").replace("/", "~1")


def _pointer_message(error: Exception, pointer: str, binding: str) -> str:
    """Name the native binding while retaining the shared lookup error as the cause."""
    message = str(error)
    if message.startswith(("the JSON Pointer ", "a JSON Pointer ")):
        return message.replace("JSON Pointer", f"{binding} pointer", 1)
    return f"the {binding} pointer {pointer!r}: {message}"


def resolve_pointer(value: object, pointer: str) -> Any:
    """Resolve an RFC 6901 JSON Pointer against native *value*.

    The empty pointer names the root. ``~1`` and ``~0`` are the only escapes,
    object members are matched literally after unescaping, array indices are
    canonical zero-based decimals without leading zeros, and ``-`` is not a
    readable index. Returns the stored value (containers are not copied), or
    raises ``ValueError`` for an absent or ambiguous address and ``TypeError``
    for a non-string pointer.
    """
    if not isinstance(pointer, str):
        raise TypeError("a JSON Pointer must be a string")
    if pointer == "":
        return value
    if not pointer.startswith("/"):
        raise ValueError(f"the JSON Pointer {pointer!r} must be empty or start with '/'")
    current = value
    for raw in pointer.split("/")[1:]:
        token = _pointer_token(raw, pointer)
        if isinstance(current, dict):
            if token not in current:
                raise ValueError(f"the JSON Pointer {pointer!r} does not address a present member")
            current = current[token]
        elif isinstance(current, list):
            current = current[_array_index(token, pointer, len(current))]
        else:
            raise ValueError(f"the JSON Pointer {pointer!r} traverses a scalar value")
    return current


def _pointer_token(raw: str, pointer: str) -> str:
    """Unescape one reference token, rejecting unsupported escapes."""
    if "~" not in raw:
        return raw
    token: list[str] = []
    index = 0
    while index < len(raw):
        character = raw[index]
        if character != "~":
            token.append(character)
            index += 1
            continue
        if index + 1 >= len(raw) or raw[index + 1] not in "01":
            raise ValueError(f"the JSON Pointer {pointer!r} contains an invalid escape")
        token.append("~" if raw[index + 1] == "0" else "/")
        index += 2
    return "".join(token)


def _array_index(token: str, pointer: str, length: int) -> int:
    """Convert one canonical array index token, rejecting ``-`` and zeros."""
    if token == "-":
        raise ValueError(f"the JSON Pointer {pointer!r} names the append position '-'")
    if not token.isascii() or not token.isdigit():
        raise ValueError(f"the JSON Pointer {pointer!r} does not contain a canonical array index")
    if len(token) > 1 and token[0] == "0":
        raise ValueError(f"the JSON Pointer {pointer!r} uses a leading zero in an array index")
    index = int(token)
    if index >= length:
        raise ValueError(f"the JSON Pointer {pointer!r} names an out-of-range array index")
    return index


__all__ = ["escape_pointer_segment", "pointer_syntax", "resolve_pointer"]
