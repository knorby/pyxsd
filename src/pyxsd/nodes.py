"""Runtime node protocol for parsed XML instance trees.

The parser turns an XML document into a tree of dynamically generated
schema classes. The tree carries its data in four bookkeeping
attributes, and everything that walks the tree — the writers, the
transform framework, and user transforms — consumes that shape rather
than any concrete class. :class:`XMLNode` describes that shape as a
:class:`typing.Protocol`, so user code can annotate transforms without
importing anything dynamic.

The module also exposes the two small public XML identity helpers used by
vocabulary operations: :func:`expanded_name` and :func:`index_by_id`. They
do not implement XML ID typing, XLink, or XInclude.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pyxsd.namespaces import clark
from pyxsd.tree import iter_tree


@runtime_checkable
class XMLNode(Protocol):
    """Structural type of one node in a parsed instance tree.

    Both the generated schema classes and the synthetic nodes built by
    :meth:`Transform.makeElemObj <pyxsd.transforms.Transform.makeElemObj>`
    satisfy this protocol:

    - ``_name_``: the element's tag name.
    - ``_attribs_``: attribute names mapped to their lexical values.
    - ``_children_``: child nodes in document order (a child may be
      ``None`` when an optional element is absent).
    - ``_value_``: the element's text split on line boundaries, or
      ``None`` when it has none.
    """

    _name_: str
    _attribs_: dict[str, str]
    _children_: list[Any]
    _value_: list[str] | None


def expanded_name(node: XMLNode) -> str:
    """Return *node*'s element name in Clark notation.

    A node bound in namespaced mode already carries ``{uri}local``. In legacy
    namespace mode the node stores only its matching local name, so its
    descriptor's namespace is used to produce the expanded name when one is
    available. Unqualified names stay plain local names.

    This helper reports the name recorded on the node; it does not implement
    XML ID typing, XLink, or XInclude.
    """
    name = node._name_
    if name.startswith("{"):
        return name
    descriptor = getattr(node, "_descriptor_", None)
    get_namespace = getattr(descriptor, "getNamespace", None)
    uri = get_namespace() if callable(get_namespace) else None
    return clark(uri, name) if uri else name


def index_by_id(root: XMLNode, *, attribute: str = "id") -> dict[str, tuple[XMLNode, ...]]:
    """Index *root* and its descendants by an ID attribute in document order.

    Every matching element is visited once in pre-order and grouped by its
    exact attribute value; duplicate values retain all occurrences in
    document order. Empty and whitespace-only values are ignored. *attribute*
    is matched as stored in each node's ``_attribs_`` mapping, so namespaced
    attributes use Clark notation and unqualified attributes use their local
    name.

    This helper does not implement XML ID typing, XLink, or XInclude.

    :raises TypeError: *attribute* is not a string.
    :raises ValueError: *attribute* is empty.
    """
    if not isinstance(attribute, str):
        raise TypeError("attribute must be a string")
    if not attribute:
        raise ValueError("attribute must not be empty")
    grouped: dict[str, list[XMLNode]] = {}
    for node in iter_tree(root):
        value = node._attribs_.get(attribute)
        if not value or not value.strip():
            continue
        grouped.setdefault(value, []).append(node)
    return {value: tuple(nodes) for value, nodes in grouped.items()}


__all__ = ["XMLNode", "expanded_name", "index_by_id"]
