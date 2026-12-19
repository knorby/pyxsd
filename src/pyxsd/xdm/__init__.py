"""Independent, immutable XDM 3.1 values.

The package is reusable by XPath, serialization, and other consumers and is
independent of stylesheet execution; it does not import :mod:`pyxsd.xslt`.
"""

from __future__ import annotations

from typing import Any
from xml.etree import ElementTree as ET

from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xdm.values import (
    XdmArray,
    XdmAtomic,
    XdmFunction,
    XdmFunctionSignature,
    XdmItem,
    XdmMap,
    XdmSequence,
    XdmSequenceType,
    as_xdm,
)

__all__ = [
    "NodeKind",
    "XdmArray",
    "XdmAtomic",
    "XdmDocument",
    "XdmFunction",
    "XdmFunctionSignature",
    "XdmItem",
    "XdmMap",
    "XdmNode",
    "XdmSequence",
    "XdmSequenceType",
    "as_xdm",
    "element_from_xdm",
]


def element_from_xdm(node: XdmNode, namespace_context: Any = None) -> ET.Element:
    """Copy one XDM element subtree to an ElementTree element.

    The copy preserves names, attributes, element children, and character
    data. It omits comments and processing instructions. If
    *namespace_context* is supplied, its ``record(element, bindings)`` method
    receives each new element and its in-scope namespace bindings.

    :raises TypeError: *node* is not an XDM element node.
    :raises RecursionError: The subtree exceeds the interpreter's recursion limit.
    """
    # Keep capture machinery unloaded during ordinary XSD parsing.
    from pyxsd.xdm.document import element_from_xdm as convert

    return convert(node, namespace_context)
