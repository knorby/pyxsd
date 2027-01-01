"""Shared media-type normalization for schema-language evidence.

This module is deliberately neutral: it imports nothing from the rest of
the package, so both the associations machinery and the NVDL schema
loader can share one normalized media-type table without either package
importing the other.  Generic XML types declare no specific schema
language (the explicit undetermined state); the RELAX NG compact types,
including the legacy ``application/x-rnc`` alias, declare compact syntax.
"""

from __future__ import annotations

__all__ = [
    "DTD_MEDIA_TYPES",
    "RNC_MEDIA_TYPES",
    "XML_MEDIA_TYPES",
    "normalize_media_type",
]

#: Generic XML media types.  They are supported evidence but declare no
#: specific schema language: the language stays undetermined until actual
#: retrieval metadata or XML root evidence decides it.
XML_MEDIA_TYPES = frozenset({"application/xml", "text/xml"})

#: Media types that explicitly identify an XML DTD rather than an XML document.
DTD_MEDIA_TYPES = frozenset({"application/xml-dtd"})

#: RELAX NG compact syntax media types, including the legacy
#: ``application/x-rnc`` spelling accepted as an alias.  These are the
#: values ``pyxsd.nvdl.constants`` publishes as
#: ``RELAXNG_COMPACT_MEDIA_TYPE``/``RELAXNG_COMPACT_LEGACY_MEDIA_TYPE``.
RNC_MEDIA_TYPES = frozenset({"application/relax-ng-compact-syntax", "application/x-rnc"})


def normalize_media_type(value: str | None) -> str | None:
    """Normalize a media type for evidence comparison.

    Parameters after the first ``;`` are stripped, surrounding whitespace
    is removed, and the result is lowercased.  ``None`` stays ``None``; an
    explicitly empty value normalizes to the empty string so callers can
    tell an authored empty type from a missing one.
    """
    if value is None:
        return None
    return value.split(";", 1)[0].strip().lower()
