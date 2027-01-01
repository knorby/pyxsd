"""Immutable lexical declarations and their source evidence."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, TypeAlias

from ..locations import IssueLocation

__all__ = [
    "AttributeDeclaration",
    "ContentModel",
    "DTDAttributeValue",
    "DTDDeclaration",
    "DTDDependency",
    "DTDReference",
    "DTDSource",
    "DeclarationSet",
    "DoctypeInfo",
    "ElementDeclaration",
    "EntityDeclaration",
    "NotationDeclaration",
]

ContentKind = Literal["empty", "any", "mixed", "name", "sequence", "choice"]
ContentOccurrence = Literal["one", "optional", "zero-or-more", "one-or-more"]
DefaultKind = Literal["required", "implied", "default", "fixed"]
EntityKind = Literal["general", "parameter"]
EntityForm = Literal["internal", "external-parsed", "unparsed"]


@dataclass(frozen=True, slots=True)
class DTDSource:
    """The resource and subset that contributed a declaration.

    ``byte_index`` is the zero-based offset in the declaring resource, when
    the reader has that evidence.
    """

    uri: str | None
    subset: Literal["internal", "external"]
    location: IssueLocation | None = None
    byte_index: int | None = None
    line: int | None = None
    column: int | None = None
    in_parameter_entity: bool = False

    @property
    def external_markup(self) -> bool:
        """XML 1.0 §2.9 includes declarations inside internal parameter entities."""
        return self.subset == "external" or self.in_parameter_entity


@dataclass(frozen=True, slots=True)
class ContentModel:
    """One element content particle with its lexical name and cardinality.

    Name particles carry ``name``. Groups store their particles in ``children``
    in grammar order. A mixed group with no children represents text alone.
    """

    kind: ContentKind
    occurrence: ContentOccurrence = "one"
    name: str | None = None
    children: tuple[ContentModel, ...] = ()


@dataclass(frozen=True, slots=True)
class ElementDeclaration:
    """An element's authored lexical name, content model, and origin."""

    name: str
    content: ContentModel
    source: DTDSource


@dataclass(frozen=True, slots=True)
class AttributeDeclaration:
    """One attribute definition on an element's lexical name.

    ``values`` preserves the order of enumeration or notation tokens.
    ``default`` is the normalized value of a literal or fixed default.
    """

    element: str
    name: str
    type: str
    default_kind: DefaultKind
    source: DTDSource
    values: tuple[str, ...] = ()
    default: str | None = None


@dataclass(frozen=True, slots=True)
class DTDAttributeValue:
    """An effective attribute and the evidence of how it entered the tree.

    The location identifies the containing element and attribute name. A
    defaulted value has no original attribute span. Undeclared specified
    attributes have no declaration.
    """

    name: str
    value: str
    origin: Literal["specified", "default"]
    location: IssueLocation
    declaration: AttributeDeclaration | None


@dataclass(frozen=True, slots=True)
class EntityDeclaration:
    """One general or parameter entity definition.

    An internal entity carries replacement text in ``value``. External
    forms carry authored identifiers; only unparsed entities name a
    ``notation``.
    """

    name: str
    kind: EntityKind
    form: EntityForm
    source: DTDSource
    value: str | None = None
    system_id: str | None = None
    public_id: str | None = None
    notation: str | None = None


@dataclass(frozen=True, slots=True)
class NotationDeclaration:
    """A notation and its authored system or public identifiers."""

    name: str
    source: DTDSource
    system_id: str | None = None
    public_id: str | None = None


DTDDeclaration: TypeAlias = (
    ElementDeclaration | AttributeDeclaration | EntityDeclaration | NotationDeclaration
)


@dataclass(frozen=True, slots=True)
class DoctypeInfo:
    """Authored DOCTYPE name and identifiers, before any catalog mapping."""

    name: str
    system_id: str | None = None
    public_id: str | None = None
    has_internal_subset: bool = False
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class DTDReference:
    """The authored reference for one external resource read."""

    role: Literal["external-subset", "parameter", "general"]
    system_id: str | None
    public_id: str | None = None
    base_uri: str | None = None
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class DTDDependency:
    """One authorized reference edge and the identity of the bytes read."""

    reference: DTDReference
    canonical_uri: str
    source_id: str
    purpose: Literal["schema", "instance"]
    sha256: str


@dataclass(frozen=True, slots=True)
class DeclarationSet:
    """Ordered declaration evidence and read-only, first-effective indexes.

    ``events`` keeps duplicate declarations for validity checks. Index keys
    use lexical names and distinguish general entities from parameter
    entities. ``dependencies`` keeps every read edge in encounter order.
    """

    events: tuple[DTDDeclaration, ...]
    dependencies: tuple[DTDDependency, ...] = ()
    elements: Mapping[str, ElementDeclaration] = field(init=False, repr=False)
    attributes: Mapping[tuple[str, str], AttributeDeclaration] = field(init=False, repr=False)
    entities: Mapping[tuple[EntityKind, str], EntityDeclaration] = field(init=False, repr=False)
    notations: Mapping[str, NotationDeclaration] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        elements: dict[str, ElementDeclaration] = {}
        attributes: dict[tuple[str, str], AttributeDeclaration] = {}
        entities: dict[tuple[EntityKind, str], EntityDeclaration] = {}
        notations: dict[str, NotationDeclaration] = {}
        for event in self.events:
            if isinstance(event, ElementDeclaration):
                elements.setdefault(event.name, event)
            elif isinstance(event, AttributeDeclaration):
                attributes.setdefault((event.element, event.name), event)
            elif isinstance(event, EntityDeclaration):
                entities.setdefault((event.kind, event.name), event)
            else:
                notations.setdefault(event.name, event)
        object.__setattr__(self, "elements", MappingProxyType(elements))
        object.__setattr__(self, "attributes", MappingProxyType(attributes))
        object.__setattr__(self, "entities", MappingProxyType(entities))
        object.__setattr__(self, "notations", MappingProxyType(notations))
