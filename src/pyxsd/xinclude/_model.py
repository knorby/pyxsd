"""Input, observations, and operation budgets for XInclude."""

from dataclasses import dataclass, field, fields
from typing import Literal
from urllib.parse import urlsplit

from pyxsd.document import Document
from pyxsd.locations import IssueLocation
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xpointer import PartObservation, PointerLimits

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
