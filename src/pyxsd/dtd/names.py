"""Bridge XML 1.0 Fifth Edition names to Expat's older name tables."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator

from ..xsd_data_types import Name
from .errors import DTDIncompleteError

# Preserve callback byte offsets. All aliases start with a non-ASCII letter
# accepted by Expat. Every non-ASCII name is mapped, so an authored spelling
# cannot collide with a generated one, including in a later resource.
_IDEOGRAPHS = range(0x4E00, 0x9FA6)
_LEADING = tuple(
    chr(n)
    for lo, hi in (
        (0xC0, 0xD6),
        (0xD8, 0xF6),
        (0xF8, 0xFF),
        (0x410, 0x44F),
        (0x531, 0x556),
        (0x561, 0x586),
        (0x5D0, 0x5EA),
        (0x621, 0x63A),
        (0x641, 0x64A),
    )
    for n in range(lo, hi + 1)
)


def _aliases(width: int) -> Iterator[str]:
    if width == 2:
        yield from _LEADING
    else:
        for number in _IDEOGRAPHS:
            yield chr(number) + "x" * (width - 3)


_TOKEN = re.compile(
    rb"""<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?([^\s?]+).*?\?>|"""
    rb"""<!ENTITY\s+(?:%\s+)?[^\s]+\s+("[^"]*"|'[^']*')|"""
    rb"""<(?:(?:"[^"]*"|'[^']*'|[^"'<>[]))*|[&%][^;\s<&%]+;""",
    re.S,
)
_WORD = re.compile(rb"""("[^"]*"|'[^']*')|[^\s"'<>!?/()[\]|,=*+%;&]+""")
_REFERENCE = re.compile(rb"&#(x[0-9a-fA-F]{1,6}|[0-9]{1,7});")
_REPLACEMENT_TAG = re.compile(rb"<(?![!?])/?([^\s/>]+)")
_ENTITY_REF = re.compile(rb"&([^;#\s<&]+);")
_ENCODING = re.compile(rb"""^(?:\xef\xbb\xbf)?<\?xml\s[^?]*encoding\s*=\s*['"]([^'"]+)""")


class _Names:
    def __init__(self) -> None:
        self._aliases: dict[int, Iterator[str]] = {}
        self._names: dict[str, bytes] = {}
        self.original: dict[str, str] = {}

    def _name(self, raw: bytes) -> bytes:
        if raw.isascii():
            return raw
        name = raw.decode("utf-8", "surrogateescape")
        if not Name._pattern.fullmatch(name):
            return raw
        if name not in self._names:
            width = len(raw)
            pool = self._aliases.setdefault(width, _aliases(width))
            alias = next(pool, None)
            if alias is None:
                raise DTDIncompleteError("Expat name alias capacity exhausted")
            self.original[alias] = name
            self._names[name] = alias.encode()
        return self._names[name]

    @staticmethod
    def _markup(token: bytes, rename: Callable[[bytes], bytes]) -> bytes:
        # Only attribute values and ATTLIST defaults expand references.
        # Public and system literals must reach the resolver byte-for-byte.
        literal_ids = token.startswith((b"<!DOCTYPE", b"<!NOTATION", b"<!ENTITY"))

        def word(match: re.Match[bytes]) -> bytes:
            if not match[1]:
                return rename(match[0])
            if literal_ids:
                return match[0]
            return _ENTITY_REF.sub(lambda m: b"&" + rename(m[1]) + b";", match[0])

        return _WORD.sub(word, token)

    def _replacement(self, match: re.Match[bytes]) -> bytes:
        # Character references in entity values become literal name
        # characters before replacement markup is parsed.
        def character(ref: re.Match[bytes]) -> bytes:
            number = int(ref[1][1:], 16) if ref[1].startswith(b"x") else int(ref[1])
            return (
                chr(number).encode()
                if 128 <= number <= 0xEFFFF and not 0xD800 <= number <= 0xDFFF
                else ref[0]
            )

        raw = _REFERENCE.sub(character, match[1])
        alias = self._name(raw)
        if alias == raw:
            return match[0]
        if len(raw) != len(match[1]):
            # Keep the original character-reference width in the source.
            first = alias.decode()[0]
            digits = len(match[1]) - len(alias) + len(first.encode()) - 4
            alias = f"&#x{ord(first):0{digits}x};".encode() + alias[len(first.encode()) :]
        return match[0][: -len(match[1])] + alias

    def _token(self, match: re.Match[bytes], *, restore: bool = False) -> bytes:
        token = match[0]
        rename = self._original_bytes if restore else self._name
        if match[1]:
            return b"<?" + rename(match[1]) + token[2 + len(match[1]) :]
        if match[2]:
            header = self._markup(token[: -len(match[2])], rename)
            return header + _TOKEN.sub(lambda m: self._token(m, restore=restore), match[2])
        if token.startswith((b"<!--", b"<![CDATA[")):
            return token
        if not restore and b"&#" in token and (tag := _REPLACEMENT_TAG.match(token)):
            return self._replacement(tag) + self._markup(token[tag.end() :], rename)
        return self._markup(token, rename)

    def prepare(self, source: bytes) -> bytes:
        if source.isascii() and b"&#" not in source:
            return source
        encoding = _ENCODING.match(source)
        if source.startswith((b"\xff\xfe", b"\xfe\xff", b"\0<", b"<\0")) or (
            encoding and encoding[1].lower() != b"utf-8"
        ):
            return source
        return _TOKEN.sub(self._token, source)

    def restore(self, name: str) -> str:
        return self.original.get(name, name)

    def _original_bytes(self, raw: bytes) -> bytes:
        return self.restore(raw.decode()).encode()

    def replacement_text(self, text: str) -> str:
        return _TOKEN.sub(lambda m: self._token(m, restore=True), text.encode()).decode()
