"""Evaluate the read-free XPath 1.0 node-selection profile over XDM."""

import math
import operator
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from elementpath import XPath1Parser
from elementpath.exceptions import ElementPathError
from elementpath.tdop import Parser

from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xpointer._ids import _IdIndex

_NODES = {"(name)", ":", "*", "node", "text", "comment", "processing-instruction"}
_AXES = {"child", "descendant", "descendant-or-self", "parent", "self", "namespace", "attribute"}
_FUNCTIONS = {
    "id",
    "position",
    "last",
    "local-name",
    "namespace-uri",
    "not",
    "contains",
    "starts-with",
    "normalize-space",
}
_COMPARISONS = {
    "=": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}
_OPERATORS = {"/", "//", "[", "@", "|", "(", ".", "..", "and", "or", "-"}
_LITERALS = {"(string)", "(integer)", "(decimal)"}
_WS = re.compile(r"[ \t\r\n]+")
_NUMBER = re.compile(r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_Value = tuple[XdmNode, ...] | str | bool | float


class _Unsupported(ValueError):
    pass


class _PointerXPathParser(XPath1Parser):
    # XPath 1.0 permits a FilterExpr (including id()) on the left of '/'.
    PATH_STEP_SYMBOLS = XPath1Parser.PATH_STEP_SYMBOLS | {"id", "("}


@dataclass(frozen=True, slots=True)
class _Focus:
    node: XdmNode
    position: int = 1
    size: int = 1


class _Evaluator:
    def __init__(
        self, namespaces: Mapping[str, str], ids: _IdIndex, charge: Callable[[int], None]
    ) -> None:
        self.namespaces = namespaces
        self.ids = ids
        self.charge = charge

    def ordered(self, nodes: Iterable[XdmNode]) -> tuple[XdmNode, ...]:
        by_order: dict[int, XdmNode] = {}
        for node in nodes:
            self.charge(1)
            by_order[node.document_order] = node
        self.charge(len(by_order) * len(by_order).bit_length())
        return tuple(by_order[key] for key in sorted(by_order))

    def descendants(self, node: XdmNode, *, own: bool) -> Iterator[XdmNode]:
        if own:
            self.charge(1)
            yield node
        stack = [iter(node.children)]
        while stack:
            child = next(stack[-1], None)
            if child is None:
                stack.pop()
                continue
            self.charge(1)
            yield child
            stack.append(iter(child.children))

    def axis(self, node: XdmNode, axis: str) -> Iterable[XdmNode]:
        if axis == "child":
            return node.children
        if axis == "attribute":
            return node.attributes
        if axis == "namespace":
            return node.namespace_nodes
        if axis == "self":
            return (node,)
        if axis == "parent":
            return (node.parent,) if node.parent is not None else ()
        return self.descendants(node, own=axis == "descendant-or-self")

    def matches(self, node: XdmNode, test: Any, axis: str) -> bool:
        symbol = test.symbol
        if symbol == "node":
            return True
        if symbol in {"text", "comment", "processing-instruction"}:
            if node.kind.value != symbol:
                return False
            return not len(test) or node.target == test[0].value
        principal = {"attribute": NodeKind.ATTRIBUTE, "namespace": NodeKind.NAMESPACE}
        if node.kind != principal.get(axis, NodeKind.ELEMENT):
            return False
        if symbol == "*":
            return True
        if symbol == ":":
            uri = self.namespaces.get(test[0].value)
            return uri == node.namespace_uri and (
                test[1].symbol == "*" or node.local_name == test[1].value
            )
        return not node.namespace_uri and node.local_name == test.value

    def step(self, node: XdmNode, axis: str, test: Any) -> tuple[XdmNode, ...]:
        selected: list[XdmNode] = []
        for candidate in self.axis(node, axis):
            self.charge(1)
            if self.matches(candidate, test, axis):
                selected.append(candidate)
        return tuple(selected)

    def string(self, value: _Value) -> str:
        if isinstance(value, tuple):
            if not value:
                return ""
            node = value[0]
            if node.kind in (NodeKind.DOCUMENT, NodeKind.ELEMENT):
                chunks = [
                    self.string((child,))
                    for child in self.descendants(node, own=False)
                    if child.kind is NodeKind.TEXT
                ]
                return "".join(chunks)
            result = node.string_value
        elif isinstance(value, bool):
            result = "true" if value else "false"
        elif isinstance(value, float):
            if math.isnan(value):
                return "NaN"
            if math.isinf(value):
                return "-Infinity" if value < 0 else "Infinity"
            result = str(int(value)) if value.is_integer() else str(value)
        else:
            result = value
        self.charge(len(result))
        return result

    def number(self, value: _Value) -> float:
        if isinstance(value, (bool, float)):
            return float(value)
        text = self.string(value).strip(" \t\r\n")
        return float(text) if _NUMBER.fullmatch(text) else math.nan

    def compare(self, symbol: str, left: _Value, right: _Value) -> bool:
        comparison = _COMPARISONS[symbol]
        if symbol in ("=", "!=") and (isinstance(left, bool) or isinstance(right, bool)):
            return comparison(_boolean(left), _boolean(right))
        left_items = ((node,) for node in left) if isinstance(left, tuple) else (left,)
        if isinstance(right, tuple):
            right_items: tuple[_Value, ...] = tuple((node,) for node in right)
            self.charge(len(right_items))
        else:
            right_items = (right,)
        numeric = symbol not in ("=", "!=") or isinstance(left, float) or isinstance(right, float)
        convert = self.number if numeric else self.string
        for a in left_items:
            for b in right_items:
                self.charge(1)
                if comparison(convert(a), convert(b)):
                    return True
        return False

    def function(self, token: Any, focus: _Focus) -> _Value:
        name = token.symbol
        if name == "position":
            return float(focus.position)
        if name == "last":
            return float(focus.size)
        first = self.run(token[0], focus) if len(token) else (focus.node,)
        if name == "not":
            return not _boolean(first)
        if name == "id":
            inputs = ((node,) for node in first) if isinstance(first, tuple) else (first,)
            return self.ordered(
                item.element
                for value in inputs
                for key in _WS.split(self.string(value))
                if key
                for item in self.ids.matching(key)
            )
        if name in ("local-name", "namespace-uri"):
            nodes = _node_set(first)
            if not nodes:
                return ""
            return (nodes[0].local_name if name == "local-name" else nodes[0].namespace_uri) or ""
        text = self.string(first)
        if name == "normalize-space":
            return _WS.sub(" ", text).strip(" ")
        other = self.string(self.run(token[1], focus))
        if name == "starts-with":
            return text.startswith(other)
        self.charge(len(text) * max(1, len(other)))
        return other in text

    def run(self, token: Any, focus: _Focus) -> _Value:
        self.charge(1)
        symbol = token.symbol
        node = focus.node
        if symbol == "(string)":
            return str(token.value)
        if symbol in ("(integer)", "(decimal)"):
            return float(token.value)
        if symbol in _NODES:
            return self.step(node, "child", token)
        if symbol in _AXES or symbol == "@":
            return self.step(node, "attribute" if symbol == "@" else symbol, token[0])
        if symbol in _FUNCTIONS:
            return self.function(token, focus)
        if symbol == ".":
            return (node,)
        if symbol == "..":
            return tuple(self.axis(node, "parent"))
        if symbol == "(":
            return self.run(token[0], focus)
        if symbol == "-":
            return -self.number(self.run(token[0], focus))
        if symbol == "[":
            candidates = _node_set(self.run(token[0], focus))
            selected = []
            for index, candidate in enumerate(candidates, 1):
                value = self.run(token[1], _Focus(candidate, index, len(candidates)))
                matches = value == index if isinstance(value, float) else _boolean(value)
                if matches:
                    selected.append(candidate)
            return tuple(selected)
        if symbol in {"/", "//"}:
            if not len(token):
                return (node.document,)
            roots = (node.document,) if len(token) == 1 else _node_set(self.run(token[0], focus))
            contexts = (
                roots
                if symbol == "/"
                else (child for root in roots for child in self.descendants(root, own=True))
            )
            return self.ordered(
                match
                for context in contexts
                for match in _node_set(self.run(token[-1], _Focus(context)))
            )
        left = self.run(token[0], focus)
        if symbol == "and":
            return _boolean(left) and _boolean(self.run(token[1], focus))
        if symbol == "or":
            return _boolean(left) or _boolean(self.run(token[1], focus))
        right = self.run(token[1], focus)
        if symbol == "|":
            return self.ordered(node for value in (left, right) for node in _node_set(value))
        return self.compare(symbol, left, right)


def _boolean(value: _Value) -> bool:
    return bool(value) and not (isinstance(value, float) and math.isnan(value))


def _node_set(value: _Value) -> tuple[XdmNode, ...]:
    if not isinstance(value, tuple):
        raise _Unsupported
    return value


def _check(token: Any, namespaces: Mapping[str, str], charge: Callable[[int], None]) -> None:
    allowed = _NODES | _AXES | _FUNCTIONS | _OPERATORS | _LITERALS | _COMPARISONS.keys()
    stack = [token]
    while stack:
        part = stack.pop()
        charge(1)
        if part.symbol not in allowed or (part.symbol == "-" and len(part) != 1):
            raise _Unsupported
        if part.symbol == ":" and part[0].value not in namespaces:
            raise _Unsupported
        if part.symbol == "*" and len(part):
            raise _Unsupported
        stack.extend(part)


def _select_xpath(
    document: XdmDocument,
    expression: str,
    namespaces: Mapping[str, str],
    ids: _IdIndex,
    charge: Callable[[int], None],
) -> tuple[XdmNode, ...] | None:
    charge(len(expression))
    # Use the TDOP syntax parser without XPath1Parser.parse's static evaluation.
    # Evaluation is restricted to the checked tokens and charged XDM traversal.
    try:
        token = Parser.parse(_PointerXPathParser(dict(namespaces)), expression)
        _check(token, namespaces, charge)
        evaluator = _Evaluator(namespaces, ids, charge)
        return _node_set(evaluator.run(token, _Focus(document)))
    except (ElementPathError, _Unsupported, OverflowError, RecursionError):
        return None
