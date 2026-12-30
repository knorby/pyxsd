"""Inspect XLink attributes and same-document references in XML bindings."""

from pyxsd.xlink._analysis import (
    ReferenceAnalysis,
    ReferenceCycle,
    UnresolvedReference,
    analyze_expansions,
)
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
    "ReferenceAnalysis",
    "ReferenceCycle",
    "Resolution",
    "UnresolvedReference",
    "analyze_expansions",
    "attributes",
    "classify_reference",
    "local_fragment",
    "select_href",
]
