"""Preserve inclusion context and serialize the resulting XML."""

from collections.abc import Iterator
from urllib.parse import urljoin
from xml.sax.saxutils import escape

from pyxsd.xdm.nodes import NodeKind, XdmNode
from pyxsd.xinclude._inspect import _XML, _attr
from pyxsd.xinclude._model import _Budget

_LOCAL = "{http://www.w3.org/2001/XInclude/local-attributes}"
_TEXT_ESCAPE = {"\r": "&#13;"}
_ATTRIBUTE_ESCAPE = {"\t": "&#9;", "\n": "&#10;", "\r": "&#13;", '"': "&quot;"}


def _language(node: XdmNode | None, budget: _Budget) -> str:
    while node is not None:
        budget.charge(1)
        language = _attr(node, _XML + "lang")
        if language is not None:
            return language
        node = node.parent
    return ""


def _context_attributes(
    node: XdmNode,
    source: XdmNode,
    budget: _Budget,
) -> Iterator[tuple[str, str, str]]:
    assert node.parent is not None
    base = node.base_uri
    parent_base = node.parent.base_uri
    lexical = _attr(node, _XML + "base")
    moved_base = parent_base if lexical is None else urljoin(parent_base or "", lexical)
    if base is not None and base != moved_base:
        yield _XML + "base", base, "xml-base"
    own_language = _attr(node, _XML + "lang")
    parent_language = _language(node.parent, budget)
    if own_language is None:
        original_language = _language(source, budget)
        if original_language != parent_language:
            yield _XML + "lang", original_language, "xml-lang"


def _copied_attributes(site: XdmNode) -> Iterator[tuple[str, XdmNode]]:
    for attribute in site.attributes:
        name = attribute.name
        if name and name.startswith("{") and not name.startswith(_XML):
            yield name.removeprefix(_LOCAL), attribute


def _qname(node: XdmNode) -> str:
    local = node.local_name
    assert local is not None
    return f"{node.prefix}:{local}" if node.prefix else local


def _start_tag(node: XdmNode) -> Iterator[str]:
    yield "<" + _qname(node)
    assert node.parent is not None
    before = node.parent.in_scope_namespaces
    current = node.in_scope_namespaces
    if before.get("") and not current.get(""):
        yield ' xmlns=""'
    for prefix, uri in current.items():
        if prefix != "xml" and before.get(prefix) != uri:
            label = f"xmlns:{prefix}" if prefix else "xmlns"
            yield f' {label}="{escape(uri, _ATTRIBUTE_ESCAPE)}"'
    for attribute in node.attributes:
        yield f' {_qname(attribute)}="{escape(attribute.string_value, _ATTRIBUTE_ESCAPE)}"'
    yield ">"


def _markup(document: XdmNode) -> Iterator[str]:
    stack: list[tuple[Iterator[XdmNode], str]] = [(iter(document.children), "")]
    while stack:
        nodes, close = stack[-1]
        node = next(nodes, None)
        if node is None:
            stack.pop()
            yield close
        elif node.kind == NodeKind.ELEMENT:
            yield from _start_tag(node)
            stack.append((iter(node.children), f"</{_qname(node)}>"))
        elif node.kind == NodeKind.TEXT:
            yield escape(node.string_value, _TEXT_ESCAPE)
        elif node.kind == NodeKind.COMMENT:
            yield f"<!--{node.string_value}-->"
        elif node.kind == NodeKind.PROCESSING_INSTRUCTION:
            data = f" {node.string_value}" if node.string_value else ""
            yield f"<?{node.target}{data}?>"


def _serialize(document: XdmNode, budget: _Budget) -> bytes:
    result = bytearray()
    for markup in _markup(document):
        budget.charge(len(markup))
        data = markup.encode("utf-8")
        budget.consume("max_output_bytes", len(data))
        result.extend(data)
    return bytes(result)
