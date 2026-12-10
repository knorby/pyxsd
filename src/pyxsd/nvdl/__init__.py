"""Strict NVDL compilation (ISO/IEC 19757-4:2006 with Corrigendum 1).

:func:`compile` parses and simplifies a strict NVDL script once, loads and
compiles every validate action's schema, and returns a reusable
:class:`NvdlProgram`.  A program dispatches one original document at a time
into immutable candidates — the dispatch performs no validation — and a
dispatch compiles into an ordinary D2 processing plan, directly or through
:meth:`Pipeline.compile() <pyxsd.pipeline.Pipeline.compile>`.  The supported
import root is ``pyxsd.nvdl``; the private implementation modules are not
public API.  See the NVDL guide for the action and adapter matrix, resource
policies, limits, and concurrency rules.
"""

from pyxsd.nvdl.adapters import CandidateAdapterRegistry, CandidateSchemaAdapter
from pyxsd.nvdl.candidates import CandidateKind, NvdlCandidate
from pyxsd.nvdl.compiler import NvdlDispatch, NvdlProgram, compile
from pyxsd.nvdl.errors import (
    NvdlConcurrencyError,
    NvdlDiagnostic,
    NvdlLimitError,
    NvdlScriptError,
)
from pyxsd.nvdl.model import NvdlLimits
from pyxsd.nvdl.schemas import (
    CandidateContext,
    CompiledCandidateSchema,
    SchemaContext,
    SchemaInput,
    SchemaResourceIdentity,
)
from pyxsd.pipeline.errors import CapabilityUnavailable

__all__ = [
    "CandidateAdapterRegistry",
    "CandidateContext",
    "CandidateKind",
    "CandidateSchemaAdapter",
    "CapabilityUnavailable",
    "CompiledCandidateSchema",
    "NvdlCandidate",
    "NvdlConcurrencyError",
    "NvdlDiagnostic",
    "NvdlDispatch",
    "NvdlLimitError",
    "NvdlLimits",
    "NvdlProgram",
    "NvdlScriptError",
    "SchemaContext",
    "SchemaInput",
    "SchemaResourceIdentity",
    "compile",
]
