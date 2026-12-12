"""Bounded lexical scan of an XML document's prolog evidence.

XDM document children are authoritative for processing-instruction
target, content, and order, but they carry no processing-instruction
locations and no document-type-declaration position.  This scanner runs
over the original source bytes with :mod:`xml.parsers.expat` events to
record each document-level processing instruction's exact byte span in
lexical order plus the doctype boundary.  Instructions inside the
internal subset and nested inside the document element are not
document-level instructions and are not recorded.  Parameter-entity
parsing is disabled and no external-entity handler is installed, so
scanning never resolves external entities, expands DTDs, or fetches
anything.

Documents without lexical bytes (synthetic XDM) yield facts with
``has_lexical_source=False`` and no records; discovery fails closed on
such catalog hints instead of inventing doctype placement.
"""

from __future__ import annotations

import codecs
import re
from bisect import bisect_right
from dataclasses import dataclass
from xml.parsers import expat

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import SourceTextSpan

__all__ = ["PiByteSpan", "PrologFacts", "byte_span_to_text_span", "scan_prolog"]

_ENCODING_RE = re.compile(r"encoding\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class PiByteSpan:
    """One document-level processing instruction's lexical evidence.

    ``start`` is the byte offset of the ``<`` opening the processing
    instruction in the original source and ``end`` is one past the ``>``
    closing it, so ``content_bytes[start:end]`` is the authored
    processing instruction.  ``content`` is the processing-instruction
    data the parser reported, retained for alignment with the XDM node.
    """

    target: str
    start: int
    end: int
    content: str = ""


@dataclass(frozen=True, slots=True)
class PrologFacts:
    """The lexical evidence collected from one document's original bytes.

    ``pis`` holds the document-level processing instructions (outside
    the document type declaration and outside the document element) in
    lexical order.  ``doctype_start`` is the byte offset of the ``<``
    opening the document type declaration and ``doctype_end`` is one
    past its closing ``>``; each is ``None`` when there is no document
    type declaration.  ``has_internal_subset`` records whether the
    declaration had an internal subset.  ``root_start`` is the byte
    offset of the document element, or ``None`` when absent.
    ``has_lexical_source`` is false only when no lexical bytes were
    supplied.
    """

    pis: tuple[PiByteSpan, ...] = ()
    doctype_start: int | None = None
    doctype_end: int | None = None
    has_internal_subset: bool = False
    root_start: int | None = None
    has_lexical_source: bool = True


def _encoding_markers(content: bytes) -> tuple[int, bytes, bytes]:
    """Return ``(code-unit width, PI terminator, doctype marker)``.

    Expat accepts UTF-8, UTF-16, ISO-8859-1, and US-ASCII.  Only UTF-16
    has multi-byte markup; its BOM or leading ``<`` reveals the byte
    order, and every other accepted encoding is ASCII-compatible for
    markup, so searches step by whole code units from an Expat-aligned
    offset.
    """
    if content.startswith((b"\xff\xfe", b"<\x00")):
        return 2, b"?\x00>\x00", "<!DOCTYPE".encode("utf-16-le")
    if content.startswith((b"\xfe\xff", b"\x00<")):
        return 2, b"\x00?\x00>", "<!DOCTYPE".encode("utf-16-be")
    return 1, b"?>", b"<!DOCTYPE"


def _pi_end(content: bytes, start: int, unit: int, terminator: bytes) -> int:
    """Return the offset just past the terminator at or after ``start``.

    Only code-unit-aligned offsets are considered, because Expat's byte
    indices are aligned for the detected encoding; an unaligned match
    can straddle two UTF-16 characters.

    :raises PyXSDError: No aligned terminator exists at or after
        ``start``.
    """
    position = start
    while position < len(content):
        if content.startswith(terminator, position):
            return position + len(terminator)
        position += unit
    raise PyXSDError("processing instruction has no terminator at a code-unit boundary")


def _doctype_start(content: bytes, anchor: int, unit: int, marker: bytes) -> int:
    """Return the offset of the ``<!DOCTYPE`` opening at or before ``anchor``.

    Expat reports its byte index inside the declaration when the
    start-doctype handler runs, so the opening is the nearest aligned
    marker at or before the anchor; markup inside the declaration
    header itself cannot contain ``<``, so no false marker intervenes.

    :raises PyXSDError: No aligned marker exists at or before ``anchor``.
    """
    position = anchor
    while position >= 0:
        if content.startswith(marker, position):
            return position
        position -= unit
    raise PyXSDError("document type declaration has no opening at a code-unit boundary")


_XML_DECLARATION_RE = re.compile(r"<\?xml\s.*?\?>", re.DOTALL)


def _declared_encoding(content: bytes) -> str:
    """Return the XML declaration's encoding name, or UTF-8 when absent/unknown."""
    head = content[:1024].decode("ascii", errors="ignore")
    declaration = _XML_DECLARATION_RE.match(head)
    if declaration is None:
        return "utf-8"
    match = _ENCODING_RE.search(declaration.group(0))
    if match is None:
        return "utf-8"
    name = match.group(1)
    try:
        return codecs.lookup(name).name
    except LookupError:
        return "utf-8"


def _decode_source(content: bytes) -> tuple[str, int]:
    """Return ``(codec, byte offset past any BOM)`` for *content*."""
    if content.startswith(b"\xff\xfe"):
        return "utf-16-le", 2
    if content.startswith(b"\xfe\xff"):
        return "utf-16-be", 2
    if content.startswith(b"\xef\xbb\xbf"):
        return "utf-8", 3
    if content.startswith(b"<\x00"):
        return "utf-16-le", 0
    if content.startswith(b"\x00<"):
        return "utf-16-be", 0
    return _declared_encoding(content), 0


_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")


class _TextSpanLocator:
    """Convert byte spans in one source to character spans, decoding once.

    The source is decoded a single time to precompute line starts for
    ``bisect`` lookups.  A monotone cursor converts byte offsets to
    character offsets by decoding only the slice since the previous
    offset; an out-of-order offset resets the cursor to the start of
    the decodable source and decodes from there.
    """

    def __init__(self, content: bytes) -> None:
        encoding, offset = _decode_source(content)
        self._content = content
        self._encoding = encoding
        self._offset = offset
        self._cursor_byte = offset
        self._cursor_char = 0
        text = content[offset:].decode(encoding)
        line_starts = [0]
        line_numbers = [1]
        line = 1
        for match in _LINE_BREAK_RE.finditer(text):
            line += 1
            if match.group() == "\r\n":
                # A position between CR and LF already begins the next
                # line, matching a scan of the prefix ending there.
                line_starts.append(match.start() + 1)
                line_numbers.append(line)
            line_starts.append(match.end())
            line_numbers.append(line)
        self._line_starts = line_starts
        self._line_numbers = line_numbers

    def text_span(self, span: PiByteSpan) -> SourceTextSpan:
        """Return *span* as a character span in the decoded source."""
        start = self._char_offset(span.start)
        end = self._char_offset(span.end)
        start_line, start_column = self._line_column(start)
        end_line, end_column = self._line_column(end)
        return SourceTextSpan(
            start=start,
            end=end,
            line=start_line,
            column=start_column,
            end_line=end_line,
            end_column=end_column,
        )

    def _char_offset(self, byte_offset: int) -> int:
        if byte_offset < self._cursor_byte:
            self._cursor_byte = self._offset
            self._cursor_char = 0
        if byte_offset > self._cursor_byte:
            decoded = self._content[self._cursor_byte : byte_offset].decode(self._encoding)
            self._cursor_char += len(decoded)
            self._cursor_byte = byte_offset
        return self._cursor_char

    def _line_column(self, position: int) -> tuple[int, int]:
        index = bisect_right(self._line_starts, position) - 1
        return self._line_numbers[index], position - self._line_starts[index] + 1


def byte_span_to_text_span(content: bytes, span: PiByteSpan) -> SourceTextSpan:
    """Convert a byte span in *content* to a character span.

    Offsets are zero-based character offsets into the decoded source
    after a leading BOM is removed, matching
    :class:`~pyxsd.locations.SourceTextSpan`.  The source encoding is
    determined from the BOM, a UTF-16 leading ``<``, or the XML
    declaration's ``encoding`` pseudo-attribute, falling back to UTF-8
    when the declared name is unknown.
    """
    return _TextSpanLocator(content).text_span(span)


def scan_prolog(content: bytes) -> PrologFacts:
    """Scan *content*'s original bytes for prolog lexical evidence.

    Empty content yields facts with ``has_lexical_source=False``.
    Malformed content raises :class:`~pyxsd.exceptions.PyXSDError`,
    mirroring the source index.  The scan installs no
    external-resource fetcher and never resolves external entities or
    expands DTDs.
    """
    if not content:
        return PrologFacts(has_lexical_source=False)
    unit, terminator, marker = _encoding_markers(content)
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    records: list[PiByteSpan] = []
    doctype_start: int | None = None
    doctype_end: int | None = None
    has_internal_subset = False
    root_start: int | None = None
    inside_doctype = False
    depth = 0

    def start_doctype(
        name: str, system_id: str | None, public_id: str | None, has_internal_subset_flag: bool
    ) -> None:
        nonlocal doctype_start, has_internal_subset, inside_doctype
        del name, system_id, public_id
        inside_doctype = True
        has_internal_subset = bool(has_internal_subset_flag)
        doctype_start = _doctype_start(content, parser.CurrentByteIndex, unit, marker)

    def end_doctype() -> None:
        nonlocal doctype_end, inside_doctype
        inside_doctype = False
        doctype_end = parser.CurrentByteIndex + unit

    def processing_instruction(target: str, data: str) -> None:
        if inside_doctype or depth > 0:
            return
        start = parser.CurrentByteIndex
        records.append(
            PiByteSpan(
                target=target,
                start=start,
                end=_pi_end(content, start, unit, terminator),
                content=data,
            )
        )

    def start_element(name: str, attributes: dict[str, str]) -> None:
        nonlocal depth, root_start
        del name, attributes
        if root_start is None:
            root_start = parser.CurrentByteIndex
        depth += 1

    def end_element(name: str) -> None:
        nonlocal depth
        del name
        depth -= 1

    parser.StartDoctypeDeclHandler = start_doctype
    parser.EndDoctypeDeclHandler = end_doctype
    parser.ProcessingInstructionHandler = processing_instruction
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    try:
        parser.Parse(content, True)
    except expat.ExpatError as exc:
        raise PyXSDError(f"malformed XML in prolog scan: {exc}") from exc
    return PrologFacts(
        pis=tuple(records),
        doctype_start=doctype_start,
        doctype_end=doctype_end,
        has_internal_subset=has_internal_subset,
        root_start=root_start,
        has_lexical_source=True,
    )
