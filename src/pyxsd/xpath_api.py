"""Public document XPath: query a projection of the bound tree.

The projection is an ``xml.etree.ElementTree`` view built from the same
containers the writer serializes, so it reflects committed mutations. It
exists only to run XPath/ElementPath; results are mapped back to the
original bound nodes, and scalar results pass through unchanged.

The projection is deliberately lossy relative to the source XML: it holds
what the bound tree holds. An element's ``text`` mirrors its ``_value_``
and a child's ``tail`` mirrors the ``_tail_`` the binding recorded, so
mixed-content text is queryable in document order. Comment nodes are not
produced by parsing; a transform-made ``_comment_`` node projects as an
element under that name. An element with ``_value_ is None`` projects
``text=None``, and descriptor assignment is reflected only through the
write-through containers (see ``docs/data-model.md``).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

import elementpath

from pyxsd.namespaces import clark
from pyxsd.xsi import XSI_NAMESPACE, XSI_NIL, XSI_TYPE


def _expanded_name(node: Any) -> str | None:
    """The Clark-notation name for a bound node.

    ``_name_`` is the *matching* name, which is the local name in legacy
    namespace mode even for a namespaced declaration; the declaration
    behind the node knows the namespace, so the projection can still tag
    nodes with their expanded name. A local declaration with an
    unqualified form has no namespace and keeps its local name.
    """
    name = getattr(node, "_name_", None)
    if name is None:
        return None
    if name.startswith("{"):
        return name
    descriptor = getattr(node, "_descriptor_", None)
    get_namespace = getattr(descriptor, "getNamespace", None)
    uri = get_namespace() if callable(get_namespace) else None
    return clark(uri, name) if uri else name


def select(root: ET.Element, expr: str, *, namespaces: dict[str, str] | None = None) -> Any:
    """Evaluates *expr* over the projection, returning elementpath's result."""
    return elementpath.select(root, expr, namespaces=namespaces)


def _text_of(node: Any) -> str | None:
    """ElementTree text for a bound node.

    A bound node's ``_value_`` is a list of text pieces (or ``None`` for
    element-only content); ElementTree wants a single string.
    """
    raw = getattr(node, "_value_", None)
    if raw is None:
        return None
    if isinstance(raw, list):
        joined = "".join(str(piece) for piece in raw)
        return joined or None
    return str(raw)


_XSI_DISPLAY_TO_CLARK = {
    "xsi:type": XSI_TYPE,
    "xsi:nil": XSI_NIL,
    "xsi:schemaLocation": f"{{{XSI_NAMESPACE}}}schemaLocation",
    "xsi:noNamespaceSchemaLocation": f"{{{XSI_NAMESPACE}}}noNamespaceSchemaLocation",
}


def _xsi_clark_key(key: str) -> str | None:
    if not key.startswith("xsi:"):
        return None
    return _XSI_DISPLAY_TO_CLARK.get(key)


def _project_attribs(node: Any, css: bool) -> dict[str, str]:
    attribs = getattr(node, "_attribs_", None) or {}
    if not css:
        return {key: str(value) for key, value in attribs.items()}
    projected: dict[str, str] = {}
    deferred: list[tuple[str, str]] = []
    for key, value in attribs.items():
        clark = _xsi_clark_key(key)
        if clark is None:
            projected[key] = str(value)
        else:
            deferred.append((clark, str(value)))
    for clark, value in deferred:
        projected.setdefault(clark, value)
    return projected


def _not_comment(node: Any) -> bool:
    return False


def project(root: Any) -> tuple[ET.Element, dict[ET.Element, Any]]:
    """Builds an ElementTree projection of the bound tree for XPath.

    Returns ``(et_root, mapping)`` where ``mapping`` maps each projection
    element to the original bound node. Tags use the node's instance name
    (Clark notation in strict namespace mode, local names otherwise);
    ``attrib`` mirrors ``_attribs_``, ``text`` mirrors ``_value_``, and a
    child's ``tail`` mirrors its ``_tail_`` when the bound node has one.
    A child that cannot be named is skipped; a transform-made
    ``_comment_`` node projects as an element under that name.
    """
    return _project(root, css=False)


def _project(root: Any, *, css: bool) -> tuple[ET.Element, dict[ET.Element, Any]]:
    """Builds an ElementTree projection iteratively without mutating the binding.

    With ``css=False`` this matches :func:`project`. With ``css=True`` internal
    transform comment placeholders are omitted and their tails merged into the
    projected parent's leading text or the preceding projected child's tail,
    and built-in ``xsi:`` display attribute keys are exposed as Clark names.
    """
    is_comment: Callable[[Any], bool]
    if css:
        from pyxsd.extension_views import _is_comment

        is_comment = _is_comment
    else:
        is_comment = _not_comment

    root_name = _expanded_name(root)
    if root_name is None:
        raise ValueError("project() requires an element node")
    et_root = ET.Element(root_name, _project_attribs(root, css))
    et_root.text = _text_of(root)
    mapping: dict[ET.Element, Any] = {et_root: root}

    stack: list[tuple[ET.Element, Any]] = [
        (et_root, child) for child in reversed(getattr(root, "_children_", None) or [])
    ]
    while stack:
        parent_et, node = stack.pop()
        if is_comment(node):
            tail = getattr(node, "_tail_", None)
            if tail is not None:
                if len(parent_et):
                    previous = parent_et[-1]
                    previous.tail = (previous.tail or "") + tail
                else:
                    parent_et.text = (parent_et.text or "") + tail
            continue
        name = _expanded_name(node)
        if name is None:
            continue
        element = ET.Element(name, _project_attribs(node, css))
        element.text = _text_of(node)
        mapping[element] = node
        parent_et.append(element)
        tail = getattr(node, "_tail_", None)
        if tail is not None:
            element.tail = tail
        stack.extend(
            (element, child) for child in reversed(getattr(node, "_children_", None) or [])
        )
    return et_root, mapping
