"""NVDL namespace and media-type constants.

These names follow ISO/IEC 19757-4:2006 with Corrigendum 1.  The structure
namespace identifies NVDL script elements; the instance namespace identifies
synthesized placeholder and virtual elements; the predefined-schema namespace
identifies the ``allow`` and ``reject`` schemas that simplification lowers
those actions to.  :data:`EXTENSION_NS` is reserved by PyXSD: strict parsing
rejects it in annotation positions with ``nvdl-extension-disabled`` instead
of interpreting or silently dropping extension content.
"""

from __future__ import annotations

__all__ = [
    "EXTENSION_NS",
    "INSTANCE_NS",
    "NVDL_NS",
    "PREDEFINED_ALLOW_NAME",
    "PREDEFINED_REJECT_NAME",
    "PREDEFINED_SCHEMA_NS",
    "RELAXNG_COMPACT_LEGACY_MEDIA_TYPE",
    "RELAXNG_COMPACT_MEDIA_TYPE",
    "STRUCTURE_NS",
    "XML_MEDIA_TYPE",
]

#: The NVDL structure namespace (script elements and grammar attributes).
STRUCTURE_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"

#: Alias for :data:`STRUCTURE_NS`.
NVDL_NS = STRUCTURE_NS

#: The NVDL instance namespace (``placeholder`` and ``virtualElement``).
INSTANCE_NS = "http://purl.oclc.org/dsdl/nvdl/ns/instance/1.0"

#: The predefined-schema namespace used for lowered ``allow``/``reject``.
PREDEFINED_SCHEMA_NS = "http://purl.oclc.org/dsdl/nvdl/ns/predefinedSchema/1.0"

#: Clark name of the predefined allow-everything schema element.
PREDEFINED_ALLOW_NAME = f"{{{PREDEFINED_SCHEMA_NS}}}allow"

#: Clark name of the predefined reject-everything schema element.
PREDEFINED_REJECT_NAME = f"{{{PREDEFINED_SCHEMA_NS}}}reject"

#: Reserved PyXSD extension namespace; strict mode never interprets it.
EXTENSION_NS = "https://pyxsd.invalid/nvdl/extension/1.0"

#: The generic XML media type.
XML_MEDIA_TYPE = "application/xml"

#: Registered RELAX NG compact syntax media type.
RELAXNG_COMPACT_MEDIA_TYPE = "application/relax-ng-compact-syntax"

#: Legacy RELAX NG compact syntax media type recognized by Jing.
RELAXNG_COMPACT_LEGACY_MEDIA_TYPE = "application/x-rnc"
