"""Exact original-byte spans for XML element occurrences.

A :class:`SourceIndex` parses the original bytes with public
:mod:`xml.parsers.expat` events and records each element's byte range without
building another element tree. Paths use the same expanded-name and
same-name-sibling rules as :class:`pyxsd.locations.ParseProvenance`, so a
diagnostic address can be sliced directly out of the source.

The whole input is parsed and validated before any span is exposed. The index
applies the same declaration policy and structural budgets as
:func:`pyxsd.namespaces.parse_with_namespaces`, and it never installs an
external-resource fetcher.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from xml.parsers import expat

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import PathStep
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy, configure_expat_security

_NAMESPACE_SEPARATOR = "\x1f"


@dataclass(frozen=True)
class SourceSpan:
    """A half-open byte range in the original input: ``content[start:end]``."""

    start: int
    end: int


class SourceIndex:
    """Eagerly parsed index of element paths to exact source byte spans.

    The constructor parses and validates the whole input once; ``span`` and
    ``extract`` are cheap dictionary lookups. ``source`` names the input in
    diagnostics. ``content`` is the original encoding; spans index its bytes,
    so a UTF-16 or BOM-prefixed document is sliced in that encoding rather
    than re-encoded. ``policy`` defaults to
    :meth:`~pyxsd.xml_policy.XmlParserPolicy.default` (the same declaration
    behavior as core parsing); ``limits`` bounds the supplied bytes, element
    depth (the root is depth one), and start-tag count. A document that
    references an entity the index cannot expand is rejected, so the index
    never accepts an input the semantic parser rejected.
    """

    def __init__(
        self,
        source: str,
        content: bytes,
        *,
        policy: XmlParserPolicy | None = None,
        limits: XmlLimits | None = None,
        _charge_structure: Callable[[int], None] | None = None,
    ) -> None:
        self.source = source
        self._content = content
        self._digest = hashlib.sha256(content).hexdigest()
        effective = XmlParserPolicy.default() if policy is None else policy
        if limits is not None and limits.max_bytes is not None and len(content) > limits.max_bytes:
            raise ResourcePolicyError(f"the XML input exceeds max_bytes={limits.max_bytes}")
        unit, open_marker, close_marker, terminator = _encoding_markers(content)
        parser = expat.ParserCreate(namespace_separator=_NAMESPACE_SEPARATOR)
        # This parser starts with no declaration handlers, so the shared
        # guards are the ones that actually decide; no fetcher is installed.
        configure_expat_security(parser, effective)
        state = _IndexState(
            parser,
            source,
            content,
            unit,
            open_marker,
            close_marker,
            terminator,
            limits,
            _charge_structure,
        )
        parser.StartElementHandler = state.start
        parser.EndElementHandler = state.end
        parser.CharacterDataHandler = state.characters
        parser.CommentHandler = state.comment
        parser.ProcessingInstructionHandler = state.processing_instruction
        parser.StartCdataSectionHandler = state.start_cdata
        parser.SkippedEntityHandler = state.skipped_entity
        # ElementTree reports an entity reference it cannot expand as
        # "undefined entity". Expat only reaches the default handler for such
        # a reference, so the index fails closed the same way rather than
        # accepting a document the semantic parser rejects.
        parser.DefaultHandlerExpand = state.unexpanded_reference
        try:
            parser.Parse(content, True)
        except expat.ExpatError as exc:
            raise PyXSDError(f"{source}: malformed XML: {exc}") from exc
        self._spans = state.spans

    @classmethod
    def _unindexed(cls, source: str) -> SourceIndex:
        """Represent a constructed tree with no backing lexical XML."""
        index = cls.__new__(cls)
        index.source = source
        index._content = b""
        index._digest = hashlib.sha256(b"").hexdigest()
        index._spans = {}
        return index

    @property
    def digest(self) -> str:
        """The SHA-256 of the indexed source bytes."""
        return self._digest

    @property
    def content(self) -> bytes:
        """The original source bytes this index describes."""
        return self._content

    def span(self, path: tuple[PathStep, ...]) -> SourceSpan | None:
        """Return this occurrence's exact byte range, or ``None`` if unknown."""
        return self._spans.get(path)

    def extract(self, path: tuple[PathStep, ...]) -> bytes | None:
        """Return this occurrence's original bytes, or ``None`` if unknown."""
        span = self._spans.get(path)
        if span is None:
            return None
        return self._content[span.start : span.end]


class _IndexState:
    """One parse's path stack, opening offsets, and pending end-tag spans."""

    def __init__(
        self,
        parser: expat.XMLParserType,
        source: str,
        content: bytes,
        unit: int,
        open_marker: bytes,
        close_marker: bytes,
        terminator: bytes,
        limits: XmlLimits | None,
        charge_structure: Callable[[int], None] | None,
    ) -> None:
        self._parser = parser
        self._source = source
        self._content = content
        self._unit = unit
        self._open_marker = open_marker
        self._close_marker = close_marker
        self._terminator = terminator
        self._limits = limits
        self._charge_structure = charge_structure
        self.spans: dict[tuple[PathStep, ...], SourceSpan] = {}
        self._path: list[PathStep] = []
        self._counts: list[dict[str, int]] = [{}]
        self._starts: list[int] = []
        self._elements = 0
        self._pending: tuple[tuple[PathStep, ...], int, int] | None = None

    def start(self, name: str, attrs: dict[str, str]) -> None:
        if self._charge_structure is not None:
            # Reserve work for the occurrence path retained when this tag closes.
            self._charge_structure(1 + len(self._path) + len(attrs))
        self._advance()
        self._elements += 1
        limits = self._limits
        if limits is not None:
            depth = len(self._path) + 1
            if limits.max_depth is not None and depth > limits.max_depth:
                raise ResourcePolicyError(f"the XML input exceeds max_depth={limits.max_depth}")
            if limits.max_elements is not None and self._elements > limits.max_elements:
                raise ResourcePolicyError(
                    f"the XML input exceeds max_elements={limits.max_elements}"
                )
        expanded = _expanded_name(name)
        counts = self._counts[-1]
        index = counts.get(expanded, 0) + 1
        counts[expanded] = index
        self._path.append(PathStep(expanded, index))
        self._counts.append({})
        self._starts.append(self._parser.CurrentByteIndex)

    def end(self, name: str) -> None:
        self._advance()
        anchor = self._parser.CurrentByteIndex
        path = tuple(self._path)
        self._path.pop()
        self._counts.pop()
        start = self._starts.pop()
        if self._path:
            self._pending = (path, start, anchor)
        else:
            # The document element is the final end event. Trailing comments,
            # processing instructions, and whitespace cannot belong to it, so
            # its span is already decidable without waiting for another event.
            self._record(path, start, anchor, len(self._content))

    def characters(self, data: str) -> None:
        self._advance()

    def comment(self, data: str) -> None:
        self._advance()

    def processing_instruction(self, target: str, data: str) -> None:
        self._advance()

    def start_cdata(self) -> None:
        self._advance()

    def skipped_entity(self, name: str, is_parameter_entity: bool) -> None:
        """Reject a skipped entity reference; no span may be returned.

        ElementTree rejects every reference it cannot expand ("undefined
        entity"), so the index must not accept one either. This index parser
        never enables parameter-entity reading, so an unreadable parameter
        entity in the DTD subset is not reported here (and ElementTree accepts
        it); only a content reference reaches this handler.
        """
        raise PyXSDError(f"{self._source}: undefined entity &{name};")

    def unexpanded_reference(self, text: str) -> None:
        """Reject a content entity reference Expat left unexpanded.

        With every content handler installed, the default handler inside the
        document element only sees a reference such as ``&v;`` that Expat
        could not expand. DTD-subset text arrives before the root element
        starts and is ignored.
        """
        if self._path and text.startswith("&"):
            raise PyXSDError(f"{self._source}: undefined entity {text}")

    def _advance(self) -> None:
        """Close the pending element before the event at the current index."""
        pending = self._pending
        if pending is None:
            return
        path, start, anchor = pending
        self._record(path, start, anchor, self._parser.CurrentByteIndex)
        self._pending = None

    def _record(
        self,
        path: tuple[PathStep, ...],
        start: int,
        anchor: int,
        next_index: int,
    ) -> None:
        """Store one span unless its opening offset has no source element."""
        if not self._content.startswith(self._open_marker, start):
            # Markup expanded from an entity declaration has no addressable
            # opening tag; expose no span instead of an empty one.
            return
        self.spans[path] = SourceSpan(start, self._span_end(anchor, next_index))

    def _span_end(self, anchor: int, next_index: int) -> int:
        """Resolve an end event's byte index into an exclusive span end.

        Expat reports ``CurrentByteIndex`` at the ``<`` of an ordinary
        closing tag and just past ``/>`` for a self-closing tag. A following
        construct at the same index therefore proves self-closing (which
        also disambiguates ``<x/></r>``, where the next bytes look like a
        close tag). Trailing whitespace after the root is the only content
        that can appear at a later index without a registered event, so the
        closing-tag preposition remains the deciding test there.
        """
        if next_index <= anchor:
            return anchor
        if not self._content.startswith(self._close_marker, anchor):
            return anchor
        return _closing_tag_end(self._content, anchor, self._unit, self._terminator)


def _closing_tag_end(content: bytes, anchor: int, unit: int, terminator: bytes) -> int:
    """Return the byte offset just past the ``>`` ending the tag at ``anchor``.

    ``anchor`` addresses the ``<`` of ``</``. Every code unit starts at
    ``anchor + k * unit`` because Expat's byte indices are code-unit aligned
    for the detected encoding, so only those offsets may be compared: in
    UTF-16 a ``>`` byte pair can straddle two name characters at an odd
    offset and must be ignored. Starting after the two-character ``</``
    keeps the search inside the closing tag.

    A successfully parsed closing tag always has a terminator. Reaching the
    end of the input would violate that invariant, so it raises instead of
    returning a truncated span (``bytes.index`` cannot be used here because
    it would accept the unaligned pair).
    """
    position = anchor + 2 * unit
    while position < len(content):
        if content.startswith(terminator, position):
            return position + unit
        position += unit
    raise PyXSDError("the XML closing tag has no terminator at a code-unit boundary")


def _expanded_name(raw: str) -> str:
    """Convert an Expat namespaced name to ElementTree's Clark notation."""
    uri, separator, local = raw.partition(_NAMESPACE_SEPARATOR)
    if not separator:
        return raw
    return f"{{{uri}}}{local}"


def _encoding_markers(content: bytes) -> tuple[int, bytes, bytes, bytes]:
    """Return ``(unit width, opening '<', closing '</', '>' marker)``.

    Expat accepts UTF-8, UTF-16, ISO-8859-1, and US-ASCII. Only UTF-16 has
    multi-byte markup; its BOM or leading ``<`` reveals the byte order, and
    every other accepted encoding is ASCII-compatible for markup.
    """
    if content.startswith((b"\xff\xfe", b"<\x00")):
        return 2, b"<\x00", b"<\x00/\x00", b">\x00"
    if content.startswith((b"\xfe\xff", b"\x00<")):
        return 2, b"\x00<", b"\x00<\x00/", b"\x00>"
    return 1, b"<", b"</", b">"


__all__ = ["SourceIndex", "SourceSpan"]
