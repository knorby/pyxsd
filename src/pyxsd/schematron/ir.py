"""Immutable Schematron source model over grounded XDM nodes.

The source model wraps the XDM tree instead of copying or rewriting it.  Each
:class:`SourceElement` retains the exact XDM element, its effective base URI,
its in-scope ``xml:lang``, its in-scope namespace bindings, its element
children, and its original source occurrence.  Later stages splice wrappers
and adjust their provenance; they never mutate the underlying XDM tree.

All collections are immutable: children and resources are tuples and
namespace bindings are exposed through a read-only mapping.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import clark
from pyxsd.xdm.nodes import XdmDocument, XdmNode

__all__ = [
    "EXTENDS_NAME",
    "INCLUDE_NAME",
    "LIBRARY_NAME",
    "RULE_NAME",
    "SCHEMATRON_NS",
    "SCHEMA_NAME",
    "SourceElement",
    "SourceSchema",
]

#: The ISO Schematron namespace shared by the supported editions.
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"

#: The accepted document root.
SCHEMA_NAME = clark(SCHEMATRON_NS, "schema")

#: The external-resource reference that splices a referenced element in place.
INCLUDE_NAME = clark(SCHEMATRON_NS, "include")

#: The rule extension that splices referenced rule contents without its wrapper.
EXTENDS_NAME = clark(SCHEMATRON_NS, "extends")

#: The rule element whose contents an external ``extends`` imports.
RULE_NAME = clark(SCHEMATRON_NS, "rule")

#: The ISO/IEC 19757-3:2025 library root, reserved for the later 2025 phase.
LIBRARY_NAME = clark(SCHEMATRON_NS, "library")


@dataclass(frozen=True, slots=True)
class SourceElement:
    """One source element with its effective context and exact origin.

    ``element`` is the grounded XDM element this wrapper describes.
    ``base_uri`` is that element's XDM base URI after every in-scope
    ``xml:base`` is applied.  ``language`` is the nearest in-scope
    ``xml:lang`` value, or ``None`` when no language applies.  ``namespaces``
    holds the element's in-scope bindings, including ``xml``.  ``children``
    contains only element children, in document order, as wrappers; other
    child nodes remain reachable through ``element``.  ``origin`` is the exact
    source occurrence of the original XDM element and is independent of any
    later base-URI or language fixup.

    Include resolution keeps ``base_uri`` from the resource that supplied the
    element, so references written inside it still resolve against their own
    document.  It recomputes ``language`` from the splice point: a wrapper
    spliced with no explicit ``xml:lang`` inherits the language of the
    element that now contains it, while an explicit value (including an empty
    reset) wins.  ``origin`` always names the original occurrence.
    """

    element: XdmNode
    base_uri: str | None
    language: str | None
    namespaces: Mapping[str, str]
    children: tuple[SourceElement, ...]
    origin: IssueLocation | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "namespaces", MappingProxyType(dict(self.namespaces)))
        object.__setattr__(self, "children", tuple(self.children))


@dataclass(frozen=True, slots=True)
class SourceSchema:
    """One admitted schema source and the resources that supplied it.

    ``root`` is the wrapped document element.  ``resources`` retains each
    admitted XDM document, including its original bytes through
    :attr:`~pyxsd.xdm.nodes.XdmDocument.source_index`, so later stages can
    resolve and report against the same revision without reparsing.
    """

    root: SourceElement
    resources: tuple[XdmDocument, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "resources", tuple(self.resources))
