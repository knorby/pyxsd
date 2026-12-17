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

    ``BIND_TRANSFORM`` admits declarative binding and catalog transform
    post-actions in the ``urn:pyxsd:nvdl:extensions:1`` namespace.
    """

    BIND_TRANSFORM = 1


@dataclass(frozen=True, slots=True)
class ExtensionBinding:
    """A named binding of the candidate's valid result."""

    name: str
    location: IssueLocation = field(compare=False, repr=False)
    adapter: ClassVar[Literal["auto"]] = "auto"


@dataclass(frozen=True, slots=True)
class ExtensionTransform:
    """A named transform of the candidate using a catalog reference."""

    name: str
    ref: CatalogRef
    require_valid: bool
    location: IssueLocation = field(compare=False, repr=False)


ExtensionAction = ExtensionBinding | ExtensionTransform
