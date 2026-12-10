"""Trigger-aware element and attribute sections over the original XDM.

:class:`SectionBuilder` implements NVDL clauses 7.2 and 8.3 without
mutating the input document: it walks the original
:class:`~pyxsd.pipeline.PipelineDocument` tree, partitions elements into
maximal same-namespace patches, splits a patch at every element matching
a simple-script trigger (matching namespace plus a whitespace-separated
NCName ``nameList`` token), and groups each element's attributes into one
section per namespace.  No candidate action is selected here.

Every section retains the original XDM node objects it covers, their
document-local node IDs, and document order.  Section IDs derive from
document-order paths plus split ordinals -- never from object identity:
an element section ID is ``e:<path>#<ordinal>`` where ``<path>`` is the
slash-separated ``local[index]`` path of the section root (``index`` is
the one-based position among same-local-name element siblings) and
``<ordinal>`` is the root's zero-based position among section roots
sharing the same parent section.  An attribute section ID is
``a:<owner-path>[<namespace-uri>]`` with an empty namespace rendered as
``[]``.  A slot ID joins its parent and child section IDs with ``->``.

Namespace declaration nodes are not instance attributes and never form
attribute sections.  Slots and sections carry the in-scope namespace
bindings of the relevant original element as an immutable
:class:`~pyxsd.namespaces.NamespaceBindings` snapshot, so QName-valued
content keeps its meaning after a section is conceptually detached even
when the binding was declared outside the section.  Comments and
processing instructions inside an element belong to that element's
section; document-level comments and processing instructions belong
to no section.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import NamespaceBindings, local_name, namespace_of
from pyxsd.nvdl.errors import NvdlLimitError
from pyxsd.nvdl.model import NvdlLimits, SimpleNvdlScript
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.xdm.nodes import NodeKind, XdmNode

__all__ = [
    "AttributeSection",
    "ElementSection",
    "SectionBuilder",
    "SectionSet",
    "SectionSlot",
]


@dataclass(frozen=True, slots=True)
class SectionSlot:
    """One placeholder position where a detached section belongs.

    ``kind`` is ``"element"`` when the slot holds a child element
    section in ``parent_section_id`` and ``"attribute"`` when it holds
    an attribute section on an element of that section.  ``parent_node``
    is the original element containing the slot (the child root's
    parent, or the attribute owner); ``child_node`` is the original
    child section root, or the owner element for an attribute slot.
    ``source_node_ids`` are the child section's original node IDs and
    ``document_order`` is the child root's (or first attribute's)
    position, which orders slots deterministically.
    ``namespace_context`` is the immutable in-scope binding snapshot of
    ``child_node``, retained independently of namespace declaration
    nodes.
    """

    slot_id: str
    kind: str
    parent_section_id: str
    child_section_id: str
    parent_node: XdmNode
    child_node: XdmNode
    source_node_ids: tuple[int, ...]
    namespace_context: NamespaceBindings
    document_order: int


@dataclass(frozen=True, slots=True)
class ElementSection:
    """A maximal same-namespace patch of the original element tree.

    ``root`` is the original section-root element.  ``namespace_uri``
    is the root's namespace with ``""`` for no namespace.  ``nodes``
    holds every original node in the patch in document order --
    elements plus their text, comment, and processing-instruction
    children outside child sections; attribute and namespace nodes are
    excluded because attributes form their own sections.
    ``source_node_ids`` are the ``node_id`` values of ``nodes``.
    ``parent_section_id`` is the section containing the root's parent
    element, or ``None`` for a document-element section.
    ``child_section_ids`` lists the element sections rooted at children
    of this section's elements, in document order.  ``slots`` holds the
    element and attribute slots appearing in this section, in document
    order.
    """

    section_id: str
    root: XdmNode
    namespace_uri: str
    namespace_context: NamespaceBindings
    parent_section_id: str | None
    child_section_ids: tuple[str, ...]
    source_node_ids: tuple[int, ...]
    nodes: tuple[XdmNode, ...]
    slots: tuple[SectionSlot, ...]


@dataclass(frozen=True, slots=True)
class AttributeSection:
    """The nonempty attributes of one element in one namespace.

    ``owner`` is the original element carrying ``attributes`` (the
    original attribute nodes in authored order).  ``namespace_uri`` is
    ``""`` for the no-namespace set.  ``element_section_id`` is the
    element section containing the owner.  ``document_order`` is the
    first attribute's document position.
    """

    section_id: str
    owner: XdmNode
    namespace_uri: str
    namespace_context: NamespaceBindings
    element_section_id: str
    attributes: tuple[XdmNode, ...]
    source_node_ids: tuple[int, ...]
    document_order: int


@dataclass(frozen=True, slots=True)
class SectionSet:
    """All sections and slots derived from one document.

    ``elements`` and ``attributes`` are in document order; ``slots``
    merges element and attribute slots ordered by the document
    position of the section each slot holds.  ``document`` is the
    original input, retained by identity and never mutated.
    """

    document: PipelineDocument
    elements: tuple[ElementSection, ...]
    attributes: tuple[AttributeSection, ...]
    slots: tuple[SectionSlot, ...]


@dataclass(eq=False, slots=True)
class _ElementDraft:
    """Mutable accumulation for one element section during the walk."""

    root: XdmNode
    namespace_uri: str
    parent: _ElementDraft | None
    nodes: list[XdmNode]


class SectionBuilder:
    """Build trigger-aware sections for one document.

    ``script`` supplies the triggers; ``limits`` bounds the total
    number of element plus attribute sections.  The builder keeps no
    per-document state, so one instance may build many documents.
    Building performs no validation and no writes to the document.
    """

    __slots__ = ("_limits", "_triggers")

    def __init__(self, script: SimpleNvdlScript, limits: NvdlLimits) -> None:
        self._limits = limits
        self._triggers = frozenset(
            (trigger.ns, name) for trigger in script.triggers for name in trigger.name_list
        )

    def _charge(self, observed: int, location: IssueLocation | None) -> int:
        """Count one more section, raising once ``max_sections`` is crossed."""
        observed += 1
        if observed > self._limits.max_sections:
            raise NvdlLimitError(
                "sections",
                "max_sections",
                self._limits.max_sections,
                observed,
                location=location,
            )
        return observed

    def build(self, document: PipelineDocument) -> SectionSet:
        """Partition ``document``'s tree into sections and slots.

        The original XDM is only read.  Element sections are the
        patches formed by elements whose parent is in another
        namespace, the document element, or an element matching a
        trigger; every other element belongs to its parent's section.

        :raises NvdlLimitError: When the element and attribute sections
            together exceed ``limits.max_sections``.
        """
        tree = document.tree
        drafts: list[_ElementDraft] = []
        elements_in_order: list[XdmNode] = []
        draft_by_element: dict[XdmNode | None, _ElementDraft] = {}
        path_by_element: dict[XdmNode | None, str] = {}
        sibling_counts: dict[tuple[XdmNode | None, str], int] = {}
        section_count = 0

        for node in (tree, *tree.descendants):
            if node.kind is NodeKind.ELEMENT:
                parent = node.parent
                parent_draft = draft_by_element.get(parent)
                name = cast(str, node.name)
                namespace_uri = namespace_of(name) or ""
                is_root = (
                    parent_draft is None
                    or namespace_uri != parent_draft.namespace_uri
                    or (namespace_uri, local_name(name)) in self._triggers
                )
                if is_root:
                    section_count = self._charge(section_count, node.source_location())
                    draft = _ElementDraft(
                        root=node,
                        namespace_uri=namespace_uri,
                        parent=parent_draft,
                        nodes=[],
                    )
                    drafts.append(draft)
                else:
                    draft = cast(_ElementDraft, parent_draft)
                draft_by_element[node] = draft
                elements_in_order.append(node)
                draft.nodes.append(node)
                key = (parent, local_name(name))
                index = sibling_counts.get(key, 0) + 1
                sibling_counts[key] = index
                path_by_element[node] = (
                    f"{path_by_element.get(parent, '')}/{local_name(name)}[{index}]"
                )
            elif node.parent in draft_by_element:
                draft_by_element[node.parent].nodes.append(node)

        section_ids: dict[_ElementDraft, str] = {}
        ordinals: dict[_ElementDraft | None, int] = {}
        for draft in drafts:
            ordinal = ordinals.get(draft.parent, 0)
            ordinals[draft.parent] = ordinal + 1
            section_ids[draft] = f"e:{path_by_element[draft.root]}#{ordinal}"

        attribute_sections: list[AttributeSection] = []
        for element in elements_in_order:
            owner_draft = draft_by_element[element]
            groups: dict[str, list[XdmNode]] = {}
            for attribute in element.attributes:
                groups.setdefault(namespace_of(cast(str, attribute.name)) or "", []).append(
                    attribute
                )
            for namespace_uri, attributes in groups.items():
                section_count = self._charge(section_count, element.source_location())
                attribute_sections.append(
                    AttributeSection(
                        section_id=f"a:{path_by_element[element]}[{namespace_uri}]",
                        owner=element,
                        namespace_uri=namespace_uri,
                        namespace_context=_bindings(element),
                        element_section_id=section_ids[owner_draft],
                        attributes=tuple(attributes),
                        source_node_ids=tuple(attribute.node_id for attribute in attributes),
                        document_order=attributes[0].document_order,
                    )
                )

        child_ids: dict[str, list[str]] = {}
        for draft in drafts:
            if draft.parent is not None:
                child_ids.setdefault(section_ids[draft.parent], []).append(section_ids[draft])

        slots: list[SectionSlot] = []
        for draft in drafts:
            if draft.parent is not None:
                parent_id = section_ids[draft.parent]
                child_id = section_ids[draft]
                slots.append(
                    SectionSlot(
                        slot_id=f"s:{parent_id}->{child_id}",
                        kind="element",
                        parent_section_id=parent_id,
                        child_section_id=child_id,
                        parent_node=cast(XdmNode, draft.root.parent),
                        child_node=draft.root,
                        source_node_ids=tuple(node.node_id for node in draft.nodes),
                        namespace_context=_bindings(draft.root),
                        document_order=draft.root.document_order,
                    )
                )
        for section in attribute_sections:
            slots.append(
                SectionSlot(
                    slot_id=f"s:{section.element_section_id}->{section.section_id}",
                    kind="attribute",
                    parent_section_id=section.element_section_id,
                    child_section_id=section.section_id,
                    parent_node=section.owner,
                    child_node=section.owner,
                    source_node_ids=section.source_node_ids,
                    namespace_context=section.namespace_context,
                    document_order=section.document_order,
                )
            )
        slots_tuple = tuple(sorted(slots, key=lambda slot: (slot.document_order, slot.slot_id)))
        slots_by_section: dict[str, list[SectionSlot]] = {}
        for slot in slots_tuple:
            slots_by_section.setdefault(slot.parent_section_id, []).append(slot)

        elements = tuple(
            ElementSection(
                section_id=section_ids[draft],
                root=draft.root,
                namespace_uri=draft.namespace_uri,
                namespace_context=_bindings(draft.root),
                parent_section_id=(section_ids[draft.parent] if draft.parent is not None else None),
                child_section_ids=tuple(child_ids.get(section_ids[draft], ())),
                source_node_ids=tuple(node.node_id for node in draft.nodes),
                nodes=tuple(draft.nodes),
                slots=tuple(slots_by_section.get(section_ids[draft], ())),
            )
            for draft in drafts
        )
        return SectionSet(
            document=document,
            elements=elements,
            attributes=tuple(attribute_sections),
            slots=slots_tuple,
        )


def _bindings(node: XdmNode) -> NamespaceBindings:
    """The immutable in-scope namespace snapshot of one original node."""
    return NamespaceBindings.from_mapping(node.in_scope_namespaces)
