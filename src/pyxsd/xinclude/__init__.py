"""Inspect and explicitly process XML Inclusions."""

from pyxsd.xinclude._binding import BoundComposition, IssueExplanation
from pyxsd.xinclude._compose import compose
from pyxsd.xinclude._inspect import inspect
from pyxsd.xinclude._model import (
    Composition,
    IncludeAttempt,
    IncludeSite,
    Source,
    Version,
    XIncludeAbort,
    XIncludeError,
    XIncludeLimits,
    XmlSource,
)
from pyxsd.xinclude._provenance import OccurrenceOrigin, TextSegment
from pyxsd.xinclude._resources import (
    AuthorizedResource,
    Reader,
    ResourceRequest,
    ResourceStream,
    ResourceUnavailable,
)

__all__ = [
    "AuthorizedResource",
    "BoundComposition",
    "Composition",
    "IncludeAttempt",
    "IncludeSite",
    "IssueExplanation",
    "OccurrenceOrigin",
    "Reader",
    "ResourceRequest",
    "ResourceStream",
    "ResourceUnavailable",
    "Source",
    "TextSegment",
    "Version",
    "XIncludeAbort",
    "XIncludeError",
    "XIncludeLimits",
    "XmlSource",
    "compose",
    "inspect",
]
