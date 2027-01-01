"""Recover original attribute literals at an Expat start-element callback."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass

from .errors import DTDLimitError, DTDSyntaxError

_START = re.compile(r"<[^\s/<>]+")
_ATTRIBUTE = re.compile(r"""\s+([^\s=/>]+)\s*=\s*(?:"([^"<]*)"|'([^'<]*)')""")
_END = re.compile(r"\s*/?>\Z")


@dataclass(frozen=True, slots=True)
class RawAttributeLiteral:
    """An attribute's lexical name and unexpanded text between the quotes."""

    name: str
    value: str


def read_raw_attributes(
    source: bytes, byte_index: int, *, encoding: str, max_bytes: int | None = None
) -> tuple[RawAttributeLiteral, ...]:
    """Read one start tag, without decoding the following document content.

    Expat has already checked XML names and well-formedness. A missing tag
    boundary raises :class:`DTDSyntaxError`. The byte ceiling applies from
    the callback offset and raises :class:`DTDLimitError` on exhaustion.
    """
    codec = codecs.lookup(encoding).name
    if codec == "utf-16":
        codec = "utf-16-be" if source.startswith(b"\xfe\xff") else "utf-16-le"
    width = len(">".encode(codec))
    stop = len(source) if max_bytes is None else min(len(source), byte_index + max_bytes)
    quote = None
    quotes = ("'".encode(codec), '"'.encode(codec))
    end = ">".encode(codec)
    for pos in range(byte_index, stop - width + 1, width):
        unit = source[pos : pos + width]
        if unit == quote:
            quote = None
        elif quote is None and unit in quotes:
            quote = unit
        elif quote is None and unit == end:
            tag = source[byte_index : pos + width].decode(codec)
            break
    else:
        if max_bytes is not None and stop < len(source):
            raise DTDLimitError("instance", "max_expanded_bytes", max_bytes, max_bytes + 1)
        raise DTDSyntaxError("Unterminated XML start tag")
    start = _START.match(tag)
    if start is None:
        raise DTDSyntaxError("Expected an XML start tag")
    offset = start.end()
    attributes = []
    while match := _ATTRIBUTE.match(tag, offset):
        name, double, single = match.groups()
        attributes.append(RawAttributeLiteral(name, double if double is not None else single))
        offset = match.end()
    if not _END.match(tag, offset):
        raise DTDSyntaxError("Malformed XML attribute literal")
    return tuple(attributes)
