"""Versioned stdin/stdout protocol for prepared Python conversion runners.

One process handles exactly one request: the caller writes one canonical
JSON request (see :func:`read_request` for the required shape), the runner
performs one conversion, and writes one canonical JSON reply. Either side
rejects oversized, malformed, or unsupported messages with
:class:`ProtocolError` carrying a stable kebab-case code.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import IO

__all__ = [
    "MAX_REPLY_BYTES",
    "MAX_REQUEST_BYTES",
    "PROTOCOL",
    "ProtocolError",
    "error_reply",
    "read_request",
    "write_reply",
]

PROTOCOL = 1
MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_REPLY_BYTES = 64 * 1024 * 1024

_REQUEST_KEYS = frozenset({"protocol", "capability", "input"})
_READ_CHUNK_BYTES = 65_536


class ProtocolError(ValueError):
    """A runner request or reply is malformed, oversized, or unsupported."""


def _object_no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("invalid-request")
        result[key] = value
    return result


def _parse_json_object(raw: bytes) -> dict[str, object]:
    """Decode strict UTF-8 JSON and require one top-level object."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("invalid-request") from exc
    try:
        value = json.loads(text, object_pairs_hook=_object_no_duplicates)
    except ProtocolError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("invalid-request") from exc
    if not isinstance(value, dict):
        raise ProtocolError("invalid-request")
    return value


def read_request(stream: IO[bytes]) -> dict:
    """Read and validate one runner request from *stream*.

    At most ``MAX_REQUEST_BYTES + 1`` bytes are consumed. The request must
    be a single UTF-8 JSON object with exactly the keys ``protocol`` (the
    integer ``1``), ``capability`` (a non-blank string), and ``input`` (an
    object). Duplicate keys at any depth and trailing non-whitespace data
    are rejected.

    :raises ProtocolError: The input is oversized (``request-too-large``),
        names another protocol version (``protocol-mismatch``), or is
        otherwise malformed (``invalid-request``).
    """
    chunks: list[bytes] = []
    total = 0
    while total <= MAX_REQUEST_BYTES:
        chunk = stream.read(min(_READ_CHUNK_BYTES, MAX_REQUEST_BYTES + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > MAX_REQUEST_BYTES:
        raise ProtocolError("request-too-large")
    payload = _parse_json_object(b"".join(chunks))
    if set(payload) != _REQUEST_KEYS:
        raise ProtocolError("invalid-request")
    protocol = payload["protocol"]
    if type(protocol) is not int or protocol != PROTOCOL:
        raise ProtocolError("protocol-mismatch")
    capability = payload["capability"]
    if not isinstance(capability, str) or not capability.strip():
        raise ProtocolError("invalid-request")
    if not isinstance(payload["input"], dict):
        raise ProtocolError("invalid-request")
    return payload


def write_reply(stream: IO[bytes], reply: Mapping[str, object]) -> None:
    """Write *reply* as canonical JSON (sorted keys, compact, final newline).

    :raises ProtocolError: The encoded reply exceeds ``MAX_REPLY_BYTES``;
        nothing is written in that case.
    :raises TypeError: A reply value is not JSON serializable.
    """
    raw = (
        json.dumps(reply, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        + b"\n"
    )
    if len(raw) > MAX_REPLY_BYTES:
        raise ProtocolError("reply-too-large")
    stream.write(raw)


def error_reply(code: str, message: str) -> dict:
    """Build the standard failed-reply object for *code* and *message*."""
    return {"protocol": PROTOCOL, "ok": False, "error": {"code": code, "message": message}}
