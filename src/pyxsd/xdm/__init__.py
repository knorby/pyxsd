"""Independent, immutable XDM 3.1 values.

The package is reusable by XPath, serialization, and other consumers and is
independent of stylesheet execution; it does not import :mod:`pyxsd.xslt`.
"""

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
]
