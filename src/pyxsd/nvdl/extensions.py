"""Declarative post-actions for opt-in NVDL scripts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Flag
from typing import TYPE_CHECKING, ClassVar, Literal

if TYPE_CHECKING:
    from pyxsd.catalog.ids import CatalogRef
    from pyxsd.locations import IssueLocation

__all__ = ["ExtensionBinding", "ExtensionTransform", "NvdlExtensions"]

BIND_TRANSFORM_NS = "urn:pyxsd:nvdl:extensions:1"


class NvdlExtensions(Flag):
    """Optional grammar features for NVDL compilation.

    ``BIND_TRANSFORM`` admits declarative, candidate-local binding and catalog
    transform post-actions in the ``urn:pyxsd:nvdl:extensions:1`` namespace.
    Strict mode remains the default when no flag is supplied.
    """

    BIND_TRANSFORM = 1


@dataclass(frozen=True, slots=True)
class ExtensionBinding:
    """A named binding of the candidate's validated XDM.

    ``adapter="auto"`` selects the internal binding path; external adapter
    names and code are never accepted by the grammar.
    """

    name: str
    location: IssueLocation = field(compare=False, repr=False)
    adapter: ClassVar[Literal["auto"]] = "auto"


@dataclass(frozen=True, slots=True)
class ExtensionTransform:
    """A named candidate-local catalog transform gated on candidate validity."""

    name: str
    ref: CatalogRef
    require_valid: bool
    location: IssueLocation = field(compare=False, repr=False)


ExtensionAction = ExtensionBinding | ExtensionTransform
