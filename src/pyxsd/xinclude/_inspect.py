"""Capture XDM context and inspect authored inclusion instructions."""

from collections.abc import Iterator
from dataclasses import dataclass

from pyxsd.document import Document
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xinclude._model import (
    IncludeSite,
    Source,
    Version,
    XIncludeAbort,
    XIncludeError,
    XIncludeLimits,
    XmlSource,
    _Budget,
)
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

_XI = "{http://www.w3.org/2001/XInclude}"
_XML = "{http://www.w3.org/XML/1998/namespace}"
_INCLUDE = _XI + "include"
_FALLBACK = _XI + "fallback"


@dataclass(frozen=True, slots=True)
class _Snapshot:
    document: XdmDocument
    identity: str | None
    content: bytes | None


def _capture(
    source: XmlSource,
    *,
    xml_policy: XmlParserPolicy | None,
    xml_limits: XmlLimits | None,
    budget: _Budget,
    acquired: bool = False,
) -> _Snapshot:
    if isinstance(source, Document):
        source = source.to_xdm()
    if isinstance(source, XdmDocument):
        return _Snapshot(source, source.document_uri, None)
    if not isinstance(source, Source):
        raise TypeError("use Source, XdmDocument, or a document with a coherent XDM capture")
    if not acquired:
        budget.consume("max_input_bytes", len(source.content))
    # Meter parsing before allocating trees, then meter actual tree operations.
    budget.charge(len(source.content))
    policy = (
        XmlParserPolicy.strict()
        if xml_policy is not None and xml_policy.forbid_dtd
        else XmlParserPolicy.protected()
    )
    try:
        document = XdmDocument.parse(
            source.content,
            source_name=source.uri or "<memory>",
            document_uri=source.uri,
            base_uri=source.base_uri or source.uri,
            _charge_structure=budget.charge,
            _xml_policy=policy,
            _xml_limits=xml_limits,
        )
    except ResourcePolicyError as exc:
        raise XIncludeAbort("xml-policy", str(exc)) from exc
    except PyXSDError as exc:
        raise XIncludeError("malformed-xml", str(exc)) from exc
    return _Snapshot(document, source.uri, source.content)


def _attr(node: XdmNode, name: str) -> str | None:
    value = node.attribute(name)
    return None if value is None else value.string_value


def _markup_issues(
    node: XdmNode, version: Version, href: str | None, fallbacks: int
) -> tuple[str, ...]:
    issues: list[str] = []
    if href is not None and "#" in href:
        issues.append("href-fragment")
    if fallbacks > 1:
        issues.append("multiple-fallbacks")
    if any(
        child.name and child.name.startswith(_XI) and child.name != _FALLBACK
        for child in node.children
        if child.kind is NodeKind.ELEMENT
    ):
        issues.append("invalid-include-child")
    if version == "1.0" and any(_attr(node, key) is not None for key in ("fragid", "set-xml-id")):
        issues.append("ignored-1.1-attributes")
    return tuple(issues)


def _sites(document: XdmDocument, version: Version, budget: _Budget) -> Iterator[IncludeSite]:
    stack: list[tuple[Iterator[XdmNode], str | None, tuple[IssueLocation, ...]]] = [
        (iter(document.children), None, ())
    ]
    while stack:
        children, language, conditional_on = stack[-1]
        node = next(children, None)
        if node is None:
            stack.pop()
            continue
        budget.charge(1)
        if node.kind is not NodeKind.ELEMENT:
            continue
        own_language = _attr(node, _XML + "lang")
        if own_language is not None:
            language = own_language or None
        location = node.source_location()
        assert location is not None
        if node.name == _FALLBACK and node.parent is not None and node.parent.name == _INCLUDE:
            parent_location = node.parent.source_location()
            assert parent_location is not None
            conditional_on = (*conditional_on, parent_location)
        if node.name == _INCLUDE:
            budget.consume("max_attempts", 1)
            budget.charge(len(node.children) + len(conditional_on))
            fallbacks = sum(
                child.kind is NodeKind.ELEMENT and child.name == _FALLBACK
                for child in node.children
            )
            href = _attr(node, "href")
            issues = () if conditional_on else _markup_issues(node, version, href, fallbacks)
            yield IncludeSite(
                location,
                node.base_uri,
                language,
                href,
                _attr(node, "parse"),
                _attr(node, "xpointer"),
                _attr(node, "fragid"),
                _attr(node, "set-xml-id"),
                bool(fallbacks),
                conditional_on,
                issues,
            )
        stack.append((iter(node.children), language, conditional_on))


def inspect(
    source: XmlSource,
    *,
    version: Version,
    xml_policy: XmlParserPolicy | None = None,
    xml_limits: XmlLimits | None = None,
    limits: XIncludeLimits | None = None,
) -> tuple[IncludeSite, ...]:
    """Describe authored instructions without reading targets or evaluating selectors.

    The caller supplies XML bytes or an existing coherent XDM snapshot.
    ``version`` selects the rules for the whole source. Observations from
    inactive fallbacks are conditional; they do not produce active errors.
    """
    if version not in ("1.0", "1.1"):
        raise ValueError(f"unknown XInclude version: {version!r}")
    budget = _Budget(limits)
    snapshot = _capture(source, xml_policy=xml_policy, xml_limits=xml_limits, budget=budget)
    return tuple(_sites(snapshot.document, version, budget))
