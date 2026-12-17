"""Compile the opendrive schema once per process and reuse it.

The binding policy encodes what the research pinned down for this
family's schema closure; see the family README for the findings.
Compilation builds the Python classes and is worth sharing across
parses. The verified catalog schema closure is materialized with its
relative imports for the duration of each compile.
"""

from __future__ import annotations

from functools import cache

from pyxsd import Schema
from pyxsd.binding import BindingPolicy, ParseModes

from .sources import materialize

#: Manifest section that carries this family's schema closure.
SCHEMA_SECTION = "opendrive-schema"

#: Binding policy for the closure.
MODE: BindingPolicy = ParseModes.LAX

#: Alternate entry files inside the same section (OpenDRIVE ships one XSD
#: per format version; pick by the instance header's revMinor).
ENTRIES: dict[str, str] = {
    "1.4": "OpenDRIVE_1.4H.xsd",
    "1.5": "OpenDRIVE_1.5M.xsd",
    "1.7": "opendrive_17_core.xsd",
}


def compile_schema(variant: str | None = None, *, fresh: bool = False) -> Schema:
    """Compile (or return a process-cached) schema for this family.

    ``variant`` selects an alternate entry inside the section (``"1.4"``, ``"1.5"``, ``"1.7"``).
    The caller owns the validation verdict: schemas with known stock
    findings still bind documents usefully, so inspect ``schema.report``
    rather than assuming ``require_valid()`` passes.
    """
    if fresh:
        return _compile(variant)
    return _cached_compile(variant)


@cache
def _cached_compile(variant: str | None) -> Schema:
    return _compile(variant)


def _compile(variant: str | None) -> Schema:
    with materialize(SCHEMA_SECTION) as path:
        if variant:
            entry = ENTRIES.get(variant)
            if entry is None:
                raise KeyError(f"unknown {SCHEMA_SECTION} schema variant: {variant!r}")
            path = path.parent / entry
        return Schema.compile(path, mode=MODE)
