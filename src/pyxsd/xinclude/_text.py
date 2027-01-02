"""Edition-specific text decoding and RFC 5147 selection."""

import codecs
import re
from dataclasses import dataclass
from email.message import Message
from typing import Literal

from pyxsd.xinclude._model import Version, XIncludeError, _Budget
from pyxsd.xinclude._resources import ResourceUnavailable, _Resource

_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
_MEDIA = re.compile(
    rf"{_TOKEN}/{_TOKEN}(?:[ \t]*;[ \t]*{_TOKEN}=(?:{_TOKEN}|\"(?:[^\"\\\r\n]|\\[ -~])*\"))*"
)
_RANGE = re.compile(r"(line|char)=([0-9]*)(?:(,)([0-9]*))?")
_BREAK = re.compile(r"\r\n|\r|\n")
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_DECLARATION = re.compile(rb"""<\?xml\s+[^?]*?\bencoding\s*=\s*(['"])([A-Za-z][A-Za-z0-9._-]*)\1""")


def _is_xml(media: str) -> bool:
    return media in (
        "application/xml",
        "text/xml",
        "application/xml-external-parsed-entity",
        "text/xml-external-parsed-entity",
    ) or media.endswith("+xml")


def _parse_mode(version: Version, value: str | None) -> Literal["xml", "text"]:
    if value in (None, "xml"):
        return "xml"
    if value == "text":
        return "text"
    if version == "1.0" or not _MEDIA.fullmatch(value):
        raise XIncludeError("invalid-parse", "Invalid XInclude parse attribute")
    media = value.partition(";")[0].strip().lower()
    if _is_xml(media):
        return "xml"
    if media.startswith("text/"):
        return "text"
    raise ResourceUnavailable("unsupported-media-type")


@dataclass(frozen=True, slots=True)
class _TextSelection:
    text: str
    uri: str | None
    start: int
    end: int
    warnings: tuple[str, ...]


def _bom(data: bytes) -> str | None:
    for marker, encoding in (
        (codecs.BOM_UTF32_LE, "utf-32"),
        (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if data.startswith(marker):
            return encoding
    return None


def _xml_encoding(data: bytes, bom: str | None) -> str:
    if bom:
        return bom
    signatures = {
        b"\x00\x00\x00<": "utf-32-be",
        b"<\x00\x00\x00": "utf-32-le",
        b"\x00<\x00?": "utf-16-be",
        b"<\x00?\x00": "utf-16-le",
    }
    if data[:4] in signatures:
        return signatures[data[:4]]
    declaration = _DECLARATION.match(data)
    return declaration[2].decode("ascii") if declaration else "utf-8"


def _encoding(resource: _Resource, version: Version, supplied: str | None) -> str:
    if resource.external_encoding:
        return resource.external_encoding
    bom = _bom(resource.content)
    if resource.media_type:
        message = Message()
        message["content-type"] = resource.media_type
        media = message.get_content_type()
        charset = resource.charset or message.get_content_charset()
        if _is_xml(media):
            if version == "1.0" and media.startswith("text/"):
                return charset or "ascii"
            return (
                (bom if version == "1.1" else None)
                or charset
                or _xml_encoding(resource.content, bom)
            )
        if version == "1.1":
            return bom or charset or supplied or "utf-8"
    if version == "1.1":
        data = resource.content
        if bom:
            prefix = data[:64].decode(bom, errors="ignore")
            if prefix.lstrip(" \t\r\n").startswith("<"):
                if supplied is not None and bom in {"utf-16", "utf-32"}:
                    try:
                        explicit = codecs.lookup(supplied).name
                    except LookupError:
                        return bom
                    if explicit in {f"{bom}-le", f"{bom}-be"}:
                        # An explicit endian encoding treats U+FEFF as text.
                        return explicit
                return bom
        else:
            xml_encoding = _xml_encoding(data, None)
            if xml_encoding != "utf-8" or _DECLARATION.match(data):
                return xml_encoding
    return supplied or "utf-8"


def _range(text: str, fragid: str | None) -> tuple[int, int, tuple[str, ...]]:
    end = len(text)
    if fragid is None:
        return 0, end, ()
    fragment, hint, _ = fragid.partition(";")
    match = _RANGE.fullmatch(fragment)
    if match is None or not (match[2] or match[4]):
        return 0, end, ("ignored-text-fragment",)

    first_digits = match[2].lstrip("0")
    last_digits = match[4].lstrip("0") if match[4] else first_digits
    if (len(last_digits), last_digits) < (len(first_digits), first_digits):
        return 0, end, ("ignored-text-fragment",)

    def position(digits: str) -> int:
        return end + 1 if len(digits) > len(str(end)) else int(digits or "0")

    first = position(first_digits)
    last = end + 1 if match[3] and not match[4] else position(last_digits)
    if match[1] == "line":
        start_offset = 0 if first == 0 else end
        end_offset = 0 if last == 0 else end
        for line, ending in enumerate(_BREAK.finditer(text), 1):
            if line == first:
                start_offset = ending.end()
            if line == last:
                end_offset = ending.end()
                break
    else:
        start_offset, end_offset = min(first, end), min(last, end)
    warnings = ("unverified-fragment-integrity",) if hint else ()
    return start_offset, end_offset, warnings


def _decode_text(
    resource: _Resource,
    *,
    version: Version,
    encoding: str | None,
    fragid: str | None,
    budget: _Budget,
) -> _TextSelection:
    budget.charge(len(resource.content) + len(fragid or ""))
    try:
        codec = codecs.lookup(_encoding(resource, version, encoding)).name
        if codec == "utf-8":
            codec = "utf-8-sig"
        text = resource.content.decode(codec, errors="strict")
    except LookupError as exc:
        raise ResourceUnavailable("text-decoding") from exc
    except UnicodeError as exc:
        raise XIncludeError("invalid-text-encoding", "Invalid bytes for the text encoding") from exc
    budget.charge(len(text))
    if _INVALID_XML.search(text):
        raise XIncludeError(
            "invalid-text-character", "Included text contains an illegal XML character"
        )
    start, end, warnings = _range(text, fragid)
    return _TextSelection(text[start:end], resource.uri or None, start, end, warnings)
