"""Inspect XLink attributes and same-document references in XML bindings."""

from pyxsd.xlink._index import LocalIndex, Resolution
from pyxsd.xlink._links import (
    LinkAttributes,
    attributes,
    classify_reference,
    local_fragment,
    select_href,
)
from pyxsd.xlink._vocabulary import XLINK_HREF, XLINK_NS

__all__ = [
    "XLINK_HREF",
    "XLINK_NS",
    "LinkAttributes",
    "LocalIndex",
    "Resolution",
    "attributes",
    "classify_reference",
    "local_fragment",
    "select_href",
]
