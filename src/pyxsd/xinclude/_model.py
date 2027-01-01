"""Input, observations, and operation budgets for XInclude."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from pyxsd.document import Document
from pyxsd.locations import IssueLocation
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xinclude._provenance import OccurrenceOrigin, TextSegment, _address
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy
from pyxsd.xpointer import PartObservation, PointerLimits

if TYPE_CHECKING:
    from pyxsd.relaxng import RelaxNGSchema
    from pyxsd.schema import Schema
    from pyxsd.xinclude._binding import BoundComposition

Version = Literal["1.0", "1.1"]


@dataclass(frozen=True, slots=True)
class Source:
    """Supplied XML bytes with an optional absolute identity and base URI."""

    content: bytes
    uri: str | None = None
    base_uri: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.content, bytes):
            raise TypeError("Source content must be bytes")
        for uri in (self.uri, self.base_uri):
            if uri is not None and (not urlsplit(uri).scheme or "#" in uri):
                raise ValueError("Source URI and base URI must be absolute and fragment-free")


XmlSource = Source | XdmDocument | Document


@dataclass(frozen=True, slots=True)
class IncludeSite:
    """Authored inclusion and context observable without acquisition."""

    location: IssueLocation
    base_uri: str | None
    language: str | None
    href: str | None
    parse: str | None
    xpointer: str | None
    fragid: str | None
    set_xml_id: str | None
    has_fallback: bool
    conditional_on: tuple[IssueLocation, ...]
    issues: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class XIncludeLimits:
    """Positive per-operation bounds shared by all inclusion attempts."""

    max_depth: int = 64
    max_attempts: int = 4_096
    max_reads: int = 1_024
    max_input_bytes: int = 64 * 1024 * 1024
    max_output_bytes: int = 128 * 1024 * 1024
    max_nodes: int = 1_000_000
    max_work: int = 10_000_000
    pointer: PointerLimits = field(default_factory=PointerLimits)

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name == "pointer":
                if not isinstance(value, PointerLimits):
                    raise TypeError("pointer must be PointerLimits")
            elif type(value) is not int or value < 1:
                raise ValueError(f"{item.name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class IncludeAttempt:
    """One attempted inclusion, in visit order."""

    site: IncludeSite
    chain: tuple[IssueLocation, ...]
    outcome: Literal["included", "fallback", "fatal", "aborted"]
    reason: str | None = None
    resource_uri: str | None = None
    resource_identity: str | None = None
    parts: tuple[PartObservation, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Contribution:
    source: XdmNode
    chain: tuple[IssueLocation, ...]
    text_origin: tuple[str | None, int, int] | None = None
    generated: str | None = None
    segments: tuple[tuple[int, _Contribution], ...] = ()


@dataclass(frozen=True, slots=True)
class Composition:
    """A composed XDM snapshot and evidence of the inclusion attempts."""

    document: XdmDocument
    trace: tuple[IncludeAttempt, ...]
    _contributions: dict[XdmNode, _Contribution] = field(repr=False, compare=False)
    _serialized: bytes = field(repr=False)

    def to_bytes(self) -> bytes:
        """Return the composed document's frozen UTF-8 XML serialization."""
        return self._serialized

    def origin(self, node: XdmNode) -> OccurrenceOrigin | None:
        """Return source evidence for this snapshot's occurrence, if known."""
        contribution = self._contributions.get(node)
        if contribution is None:
            return None
        original = contribution.source
        result_location, result_child = _address(node)
        source_location, source_child = _address(original)
        span = original.source_span() if contribution.generated is None else None
        excerpt = None if span is None else original._source_index.content[span.start : span.end]
        segments = []
        offset = 0
        for length, item in contribution.segments:
            location, child = _address(item.source)
            segments.append(
                TextSegment(
                    (offset, offset + length), location, child, item.chain, item.text_origin
                )
            )
            offset += length
        return OccurrenceOrigin(
            node,
            result_location,
            source_location,
            source_child,
            result_child,
            span,
            excerpt,
            contribution.chain,
            contribution.generated,
            None if segments else contribution.text_origin,
            tuple(segments),
        )

    def bind(
        self,
        schema: Schema | RelaxNGSchema,
        *,
        xml_policy: XmlParserPolicy | None = None,
        xml_limits: XmlLimits | None = None,
    ) -> BoundComposition:
        """Validate and bind the exact serialized XML with the supplied schema."""
        from pyxsd.xinclude._binding import _bind

        return _bind(self, schema, xml_policy=xml_policy, xml_limits=xml_limits)


class XIncludeError(ValueError):
    """A fatal XInclude error with a stable code and optional source site."""

    def __init__(self, code: str, message: str, site: IssueLocation | None = None) -> None:
        self.code = code
        self.site = site
        self.trace: tuple[IncludeAttempt, ...] = ()
        super().__init__(message)


class XIncludeAbort(XIncludeError):
    """The host stopped the operation; fallback cannot resume it."""

    def __init__(
        self,
        code: str,
        message: str,
        site: IssueLocation | None = None,
        *,
        budget: str | None = None,
        configured: int | None = None,
        observed: int | None = None,
    ) -> None:
        self.budget = budget
        self.configured = configured
        self.observed = observed
        super().__init__(code, message, site)


class _Budget:
    def __init__(self, limits: XIncludeLimits | None) -> None:
        self.limits = limits if limits is not None else XIncludeLimits()
        self._used: dict[str, int] = {}

    def check(self, name: str, observed: int) -> None:
        configured: int = getattr(self.limits, name)
        if observed > configured:
            raise XIncludeAbort(
                "xinclude-limit",
                f"{name}: configured {configured}, observed {observed}",
                budget=name,
                configured=configured,
                observed=observed,
            )

    def consume(self, name: str, amount: int) -> None:
        observed = self._used.get(name, 0) + amount
        self.check(name, observed)
        self._used[name] = observed

    def charge(self, units: int) -> None:
        self.consume("max_work", units)
