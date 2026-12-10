"""Candidate reconstruction and clause 8.6 filtering.

:class:`CandidateBuilder` implements NVDL clauses 8.5 and 8.6 over a
:class:`~pyxsd.nvdl.sections.SectionSet` and an
:class:`~pyxsd.nvdl.interpretations.InterpretationSet`:

- Candidates are generated **per interpretation branch**, never from
  ``InterpretationSet.for_section``'s union of duties: the same
  ``(section, validate action)`` may recombine differently in different
  branches because descendant sections bubble differently.
- Per branch, clause 8.5's bubble rules decide what a section
  contributes to its parent candidate: ``validate`` contributes nothing,
  ``attach`` contributes its reconstructed element tree,
  ``attachPlaceholder`` contributes a synthesized instance-namespace
  ``placeholder`` element carrying the detached root's namespace URI and
  local name, and ``unwrap`` contributes the concatenation of its child
  sections' bubbles.  An attribute section contributes its attributes to
  an element candidate only when its branch action is ``attach``;
  otherwise they are withheld (and validated separately when the action
  is ``validate``).  A validated section's own candidate is its section
  tree with every slot replaced by the corresponding bubble.
- Section nodes are filtered by :class:`~pyxsd.xdm.nodes.NodeKind` while
  copying: comments and processing instructions are excluded from the
  NVDL candidate data model, so descendant-element counts count actual
  elements only.
- Clause 8.6 filtering then runs per ``(element section, validate
  action)``: only maximal candidates (by descendant-element count)
  survive, exact structural duplicates collapse, and equal-sized
  structurally distinct candidates all remain.  Attribute candidates
  are not size-filtered; one survives per ``(attribute section,
  validate action)``.
- Final candidate order follows section document order, then the
  source action's first appearance across interpretations — not the
  interpretation builder's elements-then-attributes storage order.

Every candidate records an explicit candidate-node to original-node
source map.  Copied nodes map to their original node IDs; synthesized
placeholder and ``virtualElement`` nodes (and their synthesized
attributes) map to the empty tuple while retaining section/action
provenance in the immutable ``origin_map`` from every candidate
element/text/attribute node ID to its originating
``(section_id, action_id)`` (document and namespace nodes excluded),
so Task 7 can construct captured-view provenance without reconstructing
branch semantics.  Structural paths and digests are computed from names,
content, namespaces, and attached sections, so equal source paths with
different recombination cannot collide, and Task 7 can translate
candidate node IDs into native captured-view IDs by structural path.
Mutable compiled schemas never live on candidates: each candidate
carries only the deterministic schema-reference identity of its validate
action.  ``max_candidates`` and the cumulative
``max_candidate_elements`` budgets are charged as candidates are
generated, before filtering.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import cast

from pyxsd.locations import IssueLocation
from pyxsd.nvdl.constants import INSTANCE_NS
from pyxsd.nvdl.errors import NvdlLimitError, NvdlScriptError
from pyxsd.nvdl.interpretations import ActionAssignment, InterpretationSet
from pyxsd.nvdl.model import NvdlLimits, SimpleAction, SimpleMessage, _schema_value
from pyxsd.nvdl.sections import (
    AttributeSection,
    ElementSection,
    SectionSet,
)
from pyxsd.nvdl.xdm import CandidateXdmFactory
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode

__all__ = [
    "CandidateBuilder",
    "CandidateKind",
    "CandidateSet",
    "NvdlCandidate",
]

#: One structural-path step: ``("element", name, index)``,
#: ``("text", index, value)``, ``("attribute", name)``, or
#: ``("namespace", prefix)``.
StructuralStep = tuple[object, ...]


class CandidateKind(StrEnum):
    """Whether a candidate validates an element or an attribute section."""

    ELEMENT = "element"
    ATTRIBUTE = "attribute"


@dataclass(frozen=True, slots=True)
class NvdlCandidate:
    """One temporary validation candidate for one validate action.

    ``document`` is the candidate's temporary XDM document and ``root``
    its root element.  ``source_map`` maps candidate node IDs to the
    original node IDs they were copied from; synthesized placeholder and
    virtual-element nodes map to the empty tuple.  ``origin_map`` maps
    every candidate element, text, and attribute node ID to its
    originating ``(section_id, action_id)`` — the target section's
    validate action for target copies, each attached or placeholder
    section's own branch action for its contributions, and the
    attribute section's selected action for virtual elements and their
    attributes — independently of source tuples; the document and
    namespace nodes are excluded.  ``structural_paths``
    maps candidate node IDs to their structural path from the root
    (the root and document node have the empty path).  ``assignment_id``
    and ``interpretation_id`` name the generating branch assignment;
    ``section_id`` and ``action_id`` name the validated section and its
    source validate action.  ``messages`` is the selected action's
    immutable authored ``SimpleMessage`` tuple, retained so predefined
    reject diagnostics can use the authored text and language.
    ``schema_reference_identity`` is the deterministic digest of the
    action's schema reference; no compiled schema lives on the candidate.
    """

    candidate_id: str
    kind: CandidateKind
    section_id: str
    action_id: str
    assignment_id: str
    interpretation_id: str
    document: XdmDocument
    root: XdmNode
    source_map: Mapping[int, tuple[int, ...]]
    origin_map: Mapping[int, tuple[str, str]]
    structural_paths: Mapping[int, tuple[StructuralStep, ...]]
    descendant_element_count: int
    structural_digest: str
    schema_reference_identity: str
    messages: tuple[SimpleMessage, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_map", MappingProxyType(dict(self.source_map)))
        object.__setattr__(self, "origin_map", MappingProxyType(dict(self.origin_map)))
        object.__setattr__(self, "structural_paths", MappingProxyType(dict(self.structural_paths)))
        object.__setattr__(self, "messages", tuple(self.messages))

    def source_for(self, node_id: int) -> tuple[int, ...]:
        """The original node IDs *node_id* was copied from, or ``()``."""
        return self.source_map.get(node_id, ())

    def origin_for(self, node_id: int) -> tuple[str, str] | None:
        """The originating ``(section_id, action_id)`` of *node_id*, if any.

        Document and namespace nodes have no origin and return ``None``,
        as do unknown node IDs.
        """
        return self.origin_map.get(node_id)

    def structural_path_for(self, node_id: int) -> tuple[StructuralStep, ...]:
        """The structural path of *node_id* from the candidate root."""
        return self.structural_paths.get(node_id, ())


@dataclass(frozen=True, slots=True)
class CandidateSet:
    """All surviving candidates of one dispatch, in execution order."""

    candidates: tuple[NvdlCandidate, ...]

    def __len__(self) -> int:
        return len(self.candidates)

    def __iter__(self) -> Iterator[NvdlCandidate]:
        return iter(self.candidates)

    def for_section(self, section_id: str) -> tuple[NvdlCandidate, ...]:
        """The surviving candidates validating *section_id*."""
        return tuple(c for c in self.candidates if c.section_id == section_id)

    def for_action(self, action_id: str) -> tuple[NvdlCandidate, ...]:
        """The surviving candidates produced by source action *action_id*."""
        return tuple(c for c in self.candidates if c.action_id == action_id)


class CandidateBuilder:
    """Reconstruct and filter candidates for one document dispatch.

    ``limits`` bounds both the number of generated candidates
    (``max_candidates``) and the cumulative synthesized element total
    (``max_candidate_elements``), charged as candidates are built and
    before clause 8.6 filtering discards any of them.  The builder
    keeps no per-document state, so one instance may build many
    dispatches.
    """

    __slots__ = ("_limits",)

    def __init__(self, limits: NvdlLimits) -> None:
        self._limits = limits

    def build(self, sections: SectionSet, interpretations: InterpretationSet) -> CandidateSet:
        """Build the filtered candidate set for *sections*.

        :raises NvdlLimitError: When generated candidates or their
            cumulative element total cross the configured budgets.
        :raises NvdlScriptError: When an interpretation lacks an
            assignment for a section or carries an unknown action kind.
        """
        indexes = _SectionIndexes(sections)
        ordered_sections = indexes.ordered_sections
        section_order = {
            section.section_id: index for index, section in enumerate(ordered_sections)
        }
        action_order: dict[tuple[str, str], int] = {}
        position = 0
        for interpretation in interpretations:
            for assignment in interpretation.assignments:
                action_order.setdefault((assignment.section_id, assignment.action_id), position)
                position += 1

        generated: list[NvdlCandidate] = []
        generated_count = 0
        cumulative_elements = 0
        for interpretation in interpretations:
            assignments = {a.section_id: a for a in interpretation.assignments}
            reconstructor = _Reconstructor(indexes, assignments)
            for section in ordered_sections:
                if isinstance(section, ElementSection):
                    kind = CandidateKind.ELEMENT
                    location = section.root.source_location()
                else:
                    kind = CandidateKind.ATTRIBUTE
                    location = section.owner.source_location()
                assignment = _require_assignment(assignments, section.section_id, location)
                if assignment.kind != "validate":
                    continue
                generated_count += 1
                if generated_count > self._limits.max_candidates:
                    raise NvdlLimitError(
                        "candidates",
                        "max_candidates",
                        self._limits.max_candidates,
                        generated_count,
                        location=location,
                    )
                factory = CandidateXdmFactory()
                if kind is CandidateKind.ELEMENT:
                    root = reconstructor.emit_tree(cast(ElementSection, section), factory)
                else:
                    root = reconstructor.emit_virtual(cast(AttributeSection, section), factory)
                document = factory.finalize()
                descendant_count = sum(
                    1 for node in root.descendants if node.kind is NodeKind.ELEMENT
                )
                cumulative_elements += descendant_count + 1
                if cumulative_elements > self._limits.max_candidate_elements:
                    raise NvdlLimitError(
                        "candidates",
                        "max_candidate_elements",
                        self._limits.max_candidate_elements,
                        cumulative_elements,
                        location=location,
                    )
                digest = _structural_digest(root, factory.node_sections)
                generated.append(
                    NvdlCandidate(
                        candidate_id=(f"{section.section_id}|{assignment.action_id}|{digest}"),
                        kind=kind,
                        section_id=section.section_id,
                        action_id=assignment.action_id,
                        assignment_id=assignment.assignment_id,
                        interpretation_id=interpretation.interpretation_id,
                        document=document,
                        root=root,
                        source_map=factory.source_map,
                        origin_map=factory.origin_map,
                        structural_paths=_structural_paths(document, root),
                        descendant_element_count=descendant_count,
                        structural_digest=digest,
                        schema_reference_identity=_schema_reference_identity(assignment.action),
                        messages=tuple(assignment.action.messages),
                    )
                )

        survivors = _filter_generated(generated)
        generation_index = {id(candidate): index for index, candidate in enumerate(generated)}
        survivors.sort(
            key=lambda candidate: (
                section_order[candidate.section_id],
                action_order[(candidate.section_id, candidate.action_id)],
                generation_index[id(candidate)],
            )
        )
        return CandidateSet(tuple(survivors))


def _require_assignment(
    assignments: Mapping[str, ActionAssignment],
    section_id: str,
    location: IssueLocation | None,
) -> ActionAssignment:
    """Return one branch assignment, rejecting incomplete interpretations."""
    assignment = assignments.get(section_id)
    if assignment is None:
        raise NvdlScriptError(
            f"interpretation has no assignment for section {section_id!r}",
            code="nvdl-missing-assignment",
            location=location,
        )
    return assignment


def _filter_generated(generated: list[NvdlCandidate]) -> list[NvdlCandidate]:
    """Clause 8.6: maximal element candidates, exact duplicates collapsed."""
    groups: dict[tuple[str, str, CandidateKind], list[NvdlCandidate]] = {}
    for candidate in generated:
        key = (candidate.section_id, candidate.action_id, candidate.kind)
        groups.setdefault(key, []).append(candidate)
    survivors: list[NvdlCandidate] = []
    for (_section_id, _action_id, kind), group in groups.items():
        if kind is CandidateKind.ATTRIBUTE:
            survivors.append(group[0])
            continue
        maximal = max(candidate.descendant_element_count for candidate in group)
        seen_digests: set[str] = set()
        for candidate in group:
            if candidate.descendant_element_count != maximal:
                continue
            if candidate.structural_digest in seen_digests:
                continue
            seen_digests.add(candidate.structural_digest)
            survivors.append(candidate)
    return survivors


def _schema_reference_identity(action: SimpleAction) -> str:
    """The deterministic digest of a validate action's schema reference."""
    if action.schema is None:
        return ""
    return hashlib.sha256(repr(_schema_value(action.schema)).encode("utf-8")).hexdigest()


def _structural_digest(root: XdmNode, node_sections: Mapping[int, str]) -> str:
    """Digest names, content, namespaces, and attached sections."""

    def value(node: XdmNode) -> tuple:
        section_id = node_sections.get(node.node_id)
        if node.kind is NodeKind.ELEMENT:
            return (
                "element",
                node.name,
                node.namespace_uri,
                tuple(
                    sorted(
                        (prefix, uri)
                        for prefix, uri in node.in_scope_namespaces.items()
                        if prefix != "xml"
                    )
                ),
                tuple(
                    (attribute.name, attribute.string_value, node_sections.get(attribute.node_id))
                    for attribute in node.attributes
                ),
                section_id,
                tuple(value(child) for child in node.children),
            )
        return ("text", node.string_value, section_id)

    return hashlib.sha256(repr(value(root)).encode("utf-8")).hexdigest()


def _structural_paths(
    document: XdmDocument, root: XdmNode
) -> dict[int, tuple[StructuralStep, ...]]:
    """Map every candidate node to its structural path from the root."""
    paths: dict[int, tuple[StructuralStep, ...]] = {document.node_id: ()}

    def visit(node: XdmNode, path: tuple[StructuralStep, ...]) -> None:
        paths[node.node_id] = path
        for namespace_node in node.namespace_nodes:
            paths[namespace_node.node_id] = (*path, ("namespace", namespace_node.prefix))
        for attribute in node.attributes:
            paths[attribute.node_id] = (*path, ("attribute", cast(str, attribute.name)))
        element_index = 0
        text_index = 0
        for child in node.children:
            if child.kind is NodeKind.ELEMENT:
                step: StructuralStep = ("element", cast(str, child.name), element_index)
                element_index += 1
                visit(child, (*path, step))
            else:
                text_step: StructuralStep = ("text", text_index, child.string_value)
                text_index += 1
                paths[child.node_id] = (*path, text_step)

    visit(root, ())
    return paths


class _SectionIndexes:
    """Section lookups shared by every branch of one dispatch."""

    __slots__ = (
        "_attr_section_by_node_id",
        "_child_sections_by_id",
        "_ordered_sections",
        "_section_by_root_node_id",
    )

    def __init__(self, sections: SectionSet) -> None:
        elements_by_id = {section.section_id: section for section in sections.elements}
        self._section_by_root_node_id = {
            section.root.node_id: section for section in sections.elements
        }
        self._attr_section_by_node_id = {
            attribute.node_id: section
            for section in sections.attributes
            for attribute in section.attributes
        }
        self._child_sections_by_id = {
            section.section_id: tuple(
                elements_by_id[child_id] for child_id in section.child_section_ids
            )
            for section in sections.elements
        }
        merged: list[ElementSection | AttributeSection] = [
            *sections.elements,
            *sections.attributes,
        ]
        merged.sort(
            key=lambda section: (
                section.root.document_order
                if isinstance(section, ElementSection)
                else section.document_order,
                section.section_id,
            )
        )
        self._ordered_sections = tuple(merged)

    @property
    def ordered_sections(self) -> tuple[ElementSection | AttributeSection, ...]:
        """Every section in document order, elements and attributes merged."""
        return self._ordered_sections

    def section_by_root(self, node_id: int) -> ElementSection | None:
        """The element section rooted at original node *node_id*, if any."""
        return self._section_by_root_node_id.get(node_id)

    def attr_section_for(self, node_id: int) -> AttributeSection:
        """The attribute section containing original attribute *node_id*."""
        return self._attr_section_by_node_id[node_id]

    def child_sections(self, section_id: str) -> tuple[ElementSection, ...]:
        """The child element sections of one section, in document order."""
        return self._child_sections_by_id[section_id]


class _Reconstructor:
    """Clause 8.5 bubble reconstruction for one interpretation branch."""

    __slots__ = ("_assignments", "_indexes")

    def __init__(
        self,
        indexes: _SectionIndexes,
        assignments: Mapping[str, ActionAssignment],
    ) -> None:
        self._indexes = indexes
        self._assignments = assignments

    def _assignment(self, section: ElementSection | AttributeSection) -> ActionAssignment:
        if isinstance(section, ElementSection):
            location = section.root.source_location()
        else:
            location = section.owner.source_location()
        return _require_assignment(self._assignments, section.section_id, location)

    def emit_tree(self, section: ElementSection, factory: CandidateXdmFactory) -> XdmNode:
        """Emit one section's element tree (its validate/attach form)."""
        return self._emit_element(
            section.root, section, factory, self._assignment(section).action_id
        )

    def emit_virtual(self, section: AttributeSection, factory: CandidateXdmFactory) -> XdmNode:
        """Emit the empty ``virtualElement`` candidate of an attribute section."""
        origin = (section.section_id, self._assignment(section).action_id)
        root = factory.open_element(
            f"{{{INSTANCE_NS}}}virtualElement",
            namespaces=section.namespace_context.as_dict(),
            source_ids=(),
            origin=origin,
        )
        for attribute in section.attributes:
            factory.add_attribute(
                cast(str, attribute.name),
                attribute.string_value,
                prefix=attribute.prefix,
                source_ids=(attribute.node_id,),
                origin=origin,
            )
        factory.close_element()
        return root

    def emit_bubble(self, section: ElementSection, factory: CandidateXdmFactory) -> None:
        """Emit what *section* contributes to its parent candidate."""
        assignment = self._assignment(section)
        kind = assignment.kind
        if kind == "validate":
            return
        if kind == "attach":
            self._emit_element(section.root, section, factory, assignment.action_id)
            return
        if kind == "attachPlaceholder":
            self._emit_placeholder(section, factory)
            return
        if kind == "unwrap":
            for child_section in self._indexes.child_sections(section.section_id):
                self.emit_bubble(child_section, factory)
            return
        raise NvdlScriptError(
            f"unknown action kind {kind!r}",
            code="nvdl-invalid-script",
            location=assignment.action.location,
        )

    def _emit_placeholder(self, section: ElementSection, factory: CandidateXdmFactory) -> None:
        origin = (section.section_id, self._assignment(section).action_id)
        factory.open_element(
            f"{{{INSTANCE_NS}}}placeholder",
            namespaces=section.namespace_context.as_dict(),
            source_ids=(),
            origin=origin,
        )
        factory.add_attribute(
            "ns",
            section.namespace_uri,
            source_ids=(),
            origin=origin,
        )
        factory.add_attribute(
            "localName",
            cast(str, section.root.local_name),
            source_ids=(),
            origin=origin,
        )
        factory.close_element()

    def _emit_element(
        self,
        node: XdmNode,
        section: ElementSection,
        factory: CandidateXdmFactory,
        action_id: str,
    ) -> XdmNode:
        origin = (section.section_id, action_id)
        opened = factory.open_element(
            cast(str, node.name),
            namespaces=node.in_scope_namespaces,
            prefix=node.prefix,
            source_ids=(node.node_id,),
            origin=origin,
        )
        for attribute in node.attributes:
            attr_section = self._indexes.attr_section_for(attribute.node_id)
            attr_assignment = self._assignment(attr_section)
            if attr_assignment.kind == "attach":
                factory.add_attribute(
                    cast(str, attribute.name),
                    attribute.string_value,
                    prefix=attribute.prefix,
                    source_ids=(attribute.node_id,),
                    origin=(attr_section.section_id, attr_assignment.action_id),
                )
        for child in node.children:
            if child.kind is NodeKind.ELEMENT:
                child_section = self._indexes.section_by_root(child.node_id)
                if child_section is None:
                    self._emit_element(child, section, factory, action_id)
                else:
                    self.emit_bubble(child_section, factory)
            elif child.kind is NodeKind.TEXT:
                factory.add_text(
                    child.string_value,
                    source_ids=(child.node_id,),
                    origin=origin,
                )
            # Comments and processing instructions are excluded from the
            # NVDL candidate data model.
        factory.close_element()
        return opened
