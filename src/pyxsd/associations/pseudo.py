"""Bounded parser for the W3C ``PseudoAtts`` grammar.

One scanner implements the shared grammar used by ``xml-model`` and
``xml-stylesheet``: XML ``Name`` and whitespace rules, single- or
double-quoted values, the five predefined entities, numeric character
references, duplicate-name detection, and legal-XML-character checks.
Unquoted values, raw ``<``, raw ``&``, unknown named entities, missing
``=``, trailing junk, and mismatched quotes raise
:class:`PseudoAttributeError`; no partial set is returned after an error.
Discovery converts that internal error into an
:class:`~pyxsd.associations.model.AssociationIssue`, so the error type is
deliberately absent from the package's public exports.
"""

from __future__ import annotations

from typing import ClassVar, NoReturn

from pyxsd.associations.errors import AssociationLimitError
from pyxsd.associations.model import (
    AssociationLimits,
    PseudoAttribute,
    PseudoAttributeSet,
)

__all__ = ["parse_pseudo_attributes"]

_XML_WHITESPACE = frozenset(" \t\r\n")
_PREDEFINED_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
_DECIMAL_DIGITS = frozenset("0123456789")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

# XML 1.0 NameStartChar ranges (fifth edition); colon is a NameStartChar.
_NAME_START_RANGES = (
    (0x41, 0x5A),
    (0x5F, 0x5F),
    (0x61, 0x7A),
    (0x3A, 0x3A),
    (0xC0, 0xD6),
    (0xD8, 0xF6),
    (0xF8, 0x2FF),
    (0x370, 0x37D),
    (0x37F, 0x1FFF),
    (0x200C, 0x200D),
    (0x2070, 0x218F),
    (0x2C00, 0x2FEF),
    (0x3001, 0xD7FF),
    (0xF900, 0xFDCF),
    (0xFDF0, 0xFFFD),
    (0x10000, 0xEFFFF),
)
# NameChar additions beyond NameStartChar.
_NAME_CHAR_RANGES = (
    (0x2D, 0x2D),
    (0x2E, 0x2E),
    (0x30, 0x39),
    (0xB7, 0xB7),
    (0x300, 0x36F),
    (0x203F, 0x2040),
)


def _in_ranges(code_point: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(low <= code_point <= high for low, high in ranges)


def _is_xml_char(code_point: int) -> bool:
    """Whether *code_point* is one XML 1.0 ``Char``."""
    return (
        code_point in (0x9, 0xA, 0xD)
        or 0x20 <= code_point <= 0xD7FF
        or 0xE000 <= code_point <= 0xFFFD
        or 0x10000 <= code_point <= 0x10FFFF
    )


def _is_name_start(code_point: int) -> bool:
    return _in_ranges(code_point, _NAME_START_RANGES)


def _is_name_char(code_point: int) -> bool:
    return _is_name_start(code_point) or _in_ranges(code_point, _NAME_CHAR_RANGES)


class PseudoAttributeError(ValueError):
    """A ``PseudoAtts`` grammar failure inside one processing instruction.

    ``code`` is the stable machine-readable identifier for the failure.
    ``offset`` is the character offset in the instruction content where the
    failure was detected (the ``&`` for a bad reference, the name for a
    duplicate, or the opening quote for an unterminated value).
    ``target`` and ``ordinal`` identify the processing instruction.
    Discovery converts this error into an association issue; callers should
    not depend on it as public API.
    """

    code: ClassVar[str] = "association-pseudo-attributes-invalid"

    def __init__(self, message: str, target: str, ordinal: int, offset: int) -> None:
        super().__init__(message)
        self.message = message
        self.target = target
        self.ordinal = ordinal
        self.offset = offset

    def __reduce__(self) -> tuple[type[PseudoAttributeError], tuple[str, str, int, int]]:
        # BaseException pickles with the message alone, which cannot rebuild
        # the typed attributes through this constructor.
        return type(self), (self.message, self.target, self.ordinal, self.offset)


def parse_pseudo_attributes(
    content: str, *, target: str, ordinal: int, limits: AssociationLimits
) -> PseudoAttributeSet:
    """Parse *content* as W3C pseudo-attributes.

    Empty or whitespace-only content parses to an empty set; target-specific
    required-attribute rules are the caller's concern.  Leading whitespace
    and whitespace around ``=`` are permitted, and successive attributes
    must be separated by at least one XML whitespace character.  Values are
    reference-decoded only; literal characters are preserved exactly.

    :raises PseudoAttributeError: The content violates the grammar.  No
        partial set is returned.
    :raises AssociationLimitError: The content exceeds
        ``max_pi_content_characters`` or carries more than
        ``max_pseudo_attributes_per_pi`` pseudo-attributes.
    """
    if len(content) > limits.max_pi_content_characters:
        raise AssociationLimitError(
            "max_pi_content_characters",
            limits.max_pi_content_characters,
            len(content),
            target,
            ordinal,
        )

    def fail(message: str, offset: int) -> NoReturn:
        raise PseudoAttributeError(message, target, ordinal, offset)

    def skip_whitespace(start: int) -> int:
        position = start
        while position < len(content) and content[position] in _XML_WHITESPACE:
            position += 1
        return position

    def parse_reference(start: int) -> tuple[str, int]:
        """Decode the reference at *start* (an ``&``), returning its end."""
        if start + 1 < len(content) and content[start + 1] == "#":
            position = start + 2
            hexadecimal = False
            if position < len(content) and content[position] == "x":
                hexadecimal = True
                position += 1
            digits_start = position
            alphabet = _HEX_DIGITS if hexadecimal else _DECIMAL_DIGITS
            while position < len(content) and content[position] in alphabet:
                position += 1
            if position == digits_start:
                fail("character reference has no digits", start)
            if position >= len(content) or content[position] != ";":
                fail("unterminated character reference", start)
            digits = content[digits_start:position].lstrip("0")
            if not digits:
                code_point = 0
            elif len(digits) > (6 if hexadecimal else 7):
                fail("character reference is outside the XML character range", start)
            else:
                code_point = int(digits, 16 if hexadecimal else 10)
            if not _is_xml_char(code_point):
                fail("reference is not a legal XML character", start)
            return chr(code_point), position + 1
        position = start + 1
        while position < len(content) and _is_name_char(ord(content[position])):
            position += 1
        if position >= len(content) or content[position] != ";":
            fail("unterminated entity reference", start)
        name = content[start + 1 : position]
        if name not in _PREDEFINED_ENTITIES:
            fail(f"unknown entity reference &{name};", start)
        return _PREDEFINED_ENTITIES[name], position + 1

    values: list[PseudoAttribute] = []
    seen: set[str] = set()
    position = 0
    while True:
        whitespace_start = position
        position = skip_whitespace(position)
        if position >= len(content):
            break
        if values and position == whitespace_start:
            fail("expected whitespace between pseudo-attributes", position)
        if len(values) >= limits.max_pseudo_attributes_per_pi:
            raise AssociationLimitError(
                "max_pseudo_attributes_per_pi",
                limits.max_pseudo_attributes_per_pi,
                len(values) + 1,
                target,
                ordinal,
            )
        name_offset = position
        if not _is_name_start(ord(content[position])):
            fail("expected a pseudo-attribute name", position)
        while position < len(content) and _is_name_char(ord(content[position])):
            position += 1
        name = content[name_offset:position]
        position = skip_whitespace(position)
        if position >= len(content) or content[position] != "=":
            fail("expected '=' after pseudo-attribute name", position)
        position += 1
        position = skip_whitespace(position)
        if position >= len(content) or content[position] not in ('"', "'"):
            fail("expected a quoted pseudo-attribute value", position)
        quote = content[position]
        value_offset = position
        position += 1
        decoded: list[str] = []
        while True:
            if position >= len(content):
                fail("unterminated pseudo-attribute value", value_offset)
            character = content[position]
            if character == quote:
                position += 1
                break
            if character == "<":
                fail("unescaped '<' in pseudo-attribute value", position)
            if character == "&":
                reference, position = parse_reference(position)
                decoded.append(reference)
                continue
            if not _is_xml_char(ord(character)):
                fail("illegal XML character in pseudo-attribute value", position)
            decoded.append(character)
            position += 1
        if name in seen:
            fail(f"duplicate pseudo-attribute {name!r}", name_offset)
        seen.add(name)
        values.append(
            PseudoAttribute(
                name=name,
                value="".join(decoded),
                name_offset=name_offset,
                value_offset=value_offset,
                end_offset=position,
            )
        )
    return PseudoAttributeSet(tuple(values))
