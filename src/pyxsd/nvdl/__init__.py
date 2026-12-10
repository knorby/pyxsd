"""Strict NVDL compilation (ISO/IEC 19757-4:2006 with Corrigendum 1).

:func:`parse_script` admits a script through a caller resource policy or, by
default, through the strict local parser profile, and returns immutable
full-syntax values.  :func:`compile` builds on the same values: it simplifies
the script, loads and compiles every validate action's schema, and returns a
reusable :class:`NvdlProgram` whose dispatches compile into ordinary D2
processing plans.
"""

from pyxsd.nvdl.compiler import NvdlDispatch, NvdlProgram, compile
from pyxsd.nvdl.constants import (
    EXTENSION_NS,
    INSTANCE_NS,
    NVDL_NS,
    PREDEFINED_ALLOW_NAME,
    PREDEFINED_REJECT_NAME,
    PREDEFINED_SCHEMA_NS,
    RELAXNG_COMPACT_LEGACY_MEDIA_TYPE,
    RELAXNG_COMPACT_MEDIA_TYPE,
    STRUCTURE_NS,
    XML_MEDIA_TYPE,
)
from pyxsd.nvdl.errors import (
    NvdlConcurrencyError,
    NvdlDiagnostic,
    NvdlLimitError,
    NvdlScriptError,
)
from pyxsd.nvdl.model import (
    ContextPath,
    ContextPathAlternative,
    ForeignAnnotations,
    FullAction,
    FullContext,
    FullMessage,
    FullMode,
    FullNvdlScript,
    FullOption,
    FullRule,
    FullTrigger,
    NvdlLimits,
    SchemaReference,
)
from pyxsd.nvdl.parser import XmlSource, parse_script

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
    "ContextPath",
    "ContextPathAlternative",
    "ForeignAnnotations",
    "FullAction",
    "FullContext",
    "FullMessage",
    "FullMode",
    "FullNvdlScript",
    "FullOption",
    "FullRule",
    "FullTrigger",
    "NvdlConcurrencyError",
    "NvdlDiagnostic",
    "NvdlDispatch",
    "NvdlLimitError",
    "NvdlLimits",
    "NvdlProgram",
    "NvdlScriptError",
    "SchemaReference",
    "XmlSource",
    "compile",
    "parse_script",
]
