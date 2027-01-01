"""Inspect and explicitly process XML Inclusions."""

from pyxsd.xinclude._inspect import inspect
from pyxsd.xinclude._model import (
    IncludeSite,
    Source,
    Version,
    XIncludeAbort,
    XIncludeError,
    XIncludeLimits,
    XmlSource,
)
from pyxsd.xinclude._resources import (
    AuthorizedResource,
    Reader,
    ResourceRequest,
    ResourceStream,
    ResourceUnavailable,
)

__all__ = [
    "AuthorizedResource",
    "IncludeSite",
    "Reader",
    "ResourceRequest",
    "ResourceStream",
    "ResourceUnavailable",
    "Source",
    "Version",
    "XIncludeAbort",
    "XIncludeError",
    "XIncludeLimits",
    "XmlSource",
    "inspect",
]
