"""XPointer Framework syntax and ordered scheme evaluation."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields
from typing import Literal

from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xpointer._ids import IdEvidence, _IdIndex
from pyxsd.xpointer._xpath import _select_xpath

PointerProfile = Literal["standard", "xpath"]
_WS = " \t\r\n"
_XML = "http://www.w3.org/XML/1998/namespace"
_XMLNS = "http://www.w3.org/2000/xmlns/"
_START = (
    "A-Z_a-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u02ff\u0370-\u037d"
    "\u037f-\u1fff\u200c-\u200d\u2070-\u218f\u2c00-\u2fef\u3001-\ud7ff"
    "\uf900-\ufdcf\ufdf0-\ufffd\U00010000-\U000effff"
)
_NAME = rf"[{_START}][{_START}0-9.\-\u00b7\u0300-\u036f\u203f-\u2040]*"
_NCNAME = re.compile(_NAME)
_QNAME = re.compile(rf"{_NAME}(?::{_NAME})?")
_CHILD_SEQUENCE = re.compile(r"(?:/[1-9][0-9]*)+")
_BINDING = re.compile(rf"({_NAME})[ \t\r\n]*=[ \t\r\n]*(.*)", re.DOTALL)


@dataclass(frozen=True, slots=True)
class PointerLimits:
    """Positive bounds on pointer parsing and selection."""

    max_bytes: int = 16_384
    max_parts: int = 64
    max_nesting: int = 64
    max_work: int = 10_000_000

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{item.name} must be a positive integer")


class XPointerLimitError(ValueError):
    """Selection stopped without trying another pointer part."""

    def __init__(self, budget: str, configured: int, observed: int) -> None:
        self.budget = budget
        self.configured = configured
        self.observed = observed
        super().__init__(f"{budget}: configured {configured}, observed {observed}")


@dataclass(frozen=True, slots=True)
class PartObservation:
    """Outcome of one attempted pointer part, numbered from one."""

    position: int
    scheme: str
    outcome: Literal["unsupported", "no-target", "selected", "context"]
    reason: str


@dataclass(frozen=True, slots=True)
class Selection:
    """Original XDM nodes and evidence from one selection."""

    nodes: tuple[XdmNode, ...]
    status: Literal["selected", "no-target", "invalid"]
    winning_part: int | None = None
    parts: tuple[PartObservation, ...] = ()
    ids: tuple[IdEvidence, ...] = ()


class _SyntaxError(ValueError):
    pass


def _limit(name: str, configured: int, observed: int) -> None:
    if observed > configured:
        raise XPointerLimitError(name, configured, observed)


def _scheme_data(pointer: str, start: int, max_nesting: int) -> tuple[str, int]:
    data: list[str] = []
    depth = 1
    index = start
    while index < len(pointer):
        char = pointer[index]
        index += 1
        if char == "^":
            if index == len(pointer) or pointer[index] not in "^()":
                raise _SyntaxError
            data.append(pointer[index])
            index += 1
            continue
        if char == "(":
            depth += 1
            _limit("max_nesting", max_nesting, depth)
        elif char == ")":
            depth -= 1
            if depth == 0:
                return "".join(data), index
        data.append(char)
    raise _SyntaxError


def _parse(pointer: str, limits: PointerLimits) -> list[tuple[str, str]]:
    parts: list[tuple[str, str]] = []
    index = 0
    while index < len(pointer):
        name = _QNAME.match(pointer, index)
        if name is None or pointer[name.end() : name.end() + 1] != "(":
            raise _SyntaxError
        _limit("max_parts", limits.max_parts, len(parts) + 1)
        data, index = _scheme_data(pointer, name.end() + 1, limits.max_nesting)
        parts.append((name[0], data))
        while index < len(pointer) and pointer[index] in _WS:
            index += 1
    if not parts:
        raise _SyntaxError
    return parts


def _element(
    document: XdmDocument, data: str, ids: _IdIndex, charge: Callable[[int], None]
) -> tuple[XdmNode | None, tuple[IdEvidence, ...]]:
    name, separator, tail = data.partition("/")
    sequence = f"/{tail}" if separator else ""
    if sequence and _CHILD_SEQUENCE.fullmatch(sequence) is None:
        return None, ()
    evidence: tuple[IdEvidence, ...] = ()
    node: XdmNode = document
    if name:
        if _NCNAME.fullmatch(name) is None:
            return None, ()
        evidence = ids.matching(name)
        if not evidence:
            return None, ()
        node = evidence[0].element
    elif not sequence:
        return None, ()
    for position in sequence.split("/")[1:]:
        needed = 0
        for child in node.children:
            charge(1)
            if child.kind is NodeKind.ELEMENT:
                needed += 1
                if str(needed) == position:
                    node = child
                    break
        else:
            return None, evidence
    return node, evidence


def _bind(data: str, namespaces: dict[str, str]) -> str:
    binding = _BINDING.fullmatch(data)
    if binding is None:
        return "invalid-binding"
    prefix, uri = binding.groups()
    if prefix == "xmlns" or uri == _XMLNS or (prefix == "xml") != (uri == _XML):
        return "reserved-binding"
    namespaces[prefix] = uri
    return "namespace-bound"


def _select(
    document: XdmDocument,
    pointer: str,
    *,
    profile: PointerProfile,
    limits: PointerLimits,
    ids: Iterable[IdEvidence] = (),
    charge_shared: Callable[[int], None] | None = None,
) -> Selection:
    work = 0

    def charge(units: int) -> None:
        nonlocal work
        work += units
        _limit("max_work", limits.max_work, work)
        if charge_shared is not None:
            charge_shared(units)

    _limit("max_bytes", limits.max_bytes, len(pointer))
    _limit("max_bytes", limits.max_bytes, len(pointer.encode("utf-8")))
    charge(len(pointer))
    index = _IdIndex(document, ids, charge)
    if _NCNAME.fullmatch(pointer):
        matching = index.matching(pointer)
        if matching:
            return Selection((matching[0].element,), "selected", ids=matching)
        return Selection((), "no-target")
    try:
        parts = _parse(pointer, limits)
    except _SyntaxError:
        return Selection((), "invalid")
    namespaces = {"xml": _XML}
    observations: list[PartObservation] = []
    evidence: list[IdEvidence] = []
    for position, (scheme, data) in enumerate(parts, 1):
        if scheme == "element":
            node, examined = _element(document, data, index, charge)
            evidence.extend(examined)
            if node is not None:
                observations.append(PartObservation(position, scheme, "selected", "element"))
                return Selection(
                    (node,), "selected", position, tuple(observations), tuple(evidence)
                )
            observation = PartObservation(position, scheme, "no-target", "element-not-found")
        elif scheme == "xmlns":
            observation = PartObservation(position, scheme, "context", _bind(data, namespaces))
        elif profile == "xpath" and scheme in ("xpath1", "xpath", "xpointer"):
            nodes = _select_xpath(document, data, namespaces, index, charge)
            if nodes:
                observations.append(PartObservation(position, scheme, "selected", "xpath-nodes"))
                return Selection(nodes, "selected", position, tuple(observations), tuple(evidence))
            reason = "xpath-unsupported" if nodes is None else "xpath-empty"
            observation = PartObservation(position, scheme, "no-target", reason)
        else:
            prefix, separator, _ = scheme.partition(":")
            reason = (
                "unbound-prefix" if separator and prefix not in namespaces else "unsupported-scheme"
            )
            observation = PartObservation(position, scheme, "unsupported", reason)
        observations.append(observation)
    return Selection((), "no-target", parts=tuple(observations), ids=tuple(evidence))


def select(
    document: XdmDocument,
    pointer: str,
    *,
    profile: PointerProfile = "xpath",
    limits: PointerLimits | None = None,
    ids: Iterable[IdEvidence] = (),
) -> Selection:
    """Select nodes in an existing XDM document without reading resources.

    Supply a pointer, without a leading ``#``. Syntax errors and misses are
    reported in the result; exhausted limits raise :class:`XPointerLimitError`.
    """
    if profile not in ("standard", "xpath"):
        raise ValueError(f"unknown pointer profile: {profile!r}")
    if limits is None:
        limits = PointerLimits()
    return _select(
        document,
        pointer,
        profile=profile,
        limits=limits,
        ids=ids,
    )
