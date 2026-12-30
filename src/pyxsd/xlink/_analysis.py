"""Read-only expansion analysis over XML occurrences."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from pyxsd.locations import IssueLocation, PathStep
from pyxsd.xlink._index import _add_targets, _ids_for, _validate_ids, _walk
from pyxsd.xlink._links import _reference, _select_href, _validate_href_attributes, _validate_names
from pyxsd.xlink._vocabulary import XLINK_HREF, XML_ID

if TYPE_CHECKING:
    from pyxsd.document import Document
    from pyxsd.nodes import XMLNode


@dataclass(frozen=True, slots=True)
class ReferenceCycle:
    """One closed expansion witness in chain order.

    The primary location is the closing attribute. Related locations
    identify earlier edges, and the sequence is the earliest referencing
    element's one-based pre-order number.
    """

    chain: tuple[str, ...]
    primary_location: IssueLocation
    related_locations: tuple[IssueLocation, ...]
    sequence: int


@dataclass(frozen=True, slots=True)
class UnresolvedReference:
    """A reference that could not contribute a unique local expansion edge.

    ``fragment`` is the literal ID for missing or ambiguous targets and the
    raw value for malformed and external references. Ambiguity includes
    the candidate element locations in document order.
    """

    kind: Literal["unresolved", "ambiguous", "malformed", "external"]
    fragment: str
    location: IssueLocation
    related_locations: tuple[IssueLocation, ...]
    sequence: int


@dataclass(frozen=True, slots=True)
class ReferenceAnalysis:
    """Detached, document-ordered expansion witnesses and reference findings."""

    cycles: tuple[ReferenceCycle, ...]
    unresolved: tuple[UnresolvedReference, ...]


@dataclass(frozen=True, slots=True)
class _Occurrence:
    node: XMLNode
    parent: int | None
    step: PathStep


@dataclass(frozen=True, slots=True)
class _Edge:
    target: int
    fragment: str
    sequence: int
    attribute: str


def _witnesses(edges: dict[int, list[_Edge]]) -> Iterator[tuple[_Edge, ...]]:
    completed: set[int] = set()
    active: dict[int, int] = {}
    path: list[_Edge] = []
    for start in edges:
        if start in completed:
            continue
        active[start] = 0
        stack = [(start, iter(edges[start]))]
        while stack:
            source, outgoing = stack[-1]
            edge = next(outgoing, None)
            if edge is None:
                stack.pop()
                if path:
                    path.pop()
                del active[source]
                completed.add(source)
            elif edge.target in active:
                yield (*path[active[edge.target] :], edge)
            elif edge.target not in completed:
                path.append(edge)
                active[edge.target] = len(path)
                stack.append((edge.target, iter(edges[edge.target])))


def analyze_expansions(
    document: Document,
    *,
    element_names: Collection[str],
    href_attributes: tuple[str, ...] = (XLINK_HREF,),
    ids: tuple[str, ...] | Callable[[XMLNode], Iterable[str]] = (XML_ID,),
) -> ReferenceAnalysis:
    """Analyze explicitly selected subtree-expansion references in one document.

    Selections use expanded names. For a uniquely resolved reference each
    ID-bearing ancestor, including the referring element, contributes an
    edge to the target. Return deterministic back-edge witnesses rather
    than enumerating every possible cycle. No I/O, severity assignment,
    base URI resolution or tree mutation is performed.

    :raises TypeError: An invalid selector, name or ID value was supplied.
    :raises ValueError: A name selection is empty or contains a blank name.
    :raises ~pyxsd.PyXSDError: Lexical evidence is unavailable.
    """
    from pyxsd.extension_views import _name, _xml_location

    _validate_names(element_names, "element_names")
    names = frozenset(element_names)
    _validate_href_attributes(href_attributes)
    _validate_ids(ids)

    occurrences: dict[int, _Occurrence] = {}
    siblings: dict[tuple[int | None, str], int] = {}
    nearest_scope: dict[int | None, int | None] = {None: None}
    enclosing_scope: dict[int, int | None] = {}
    targets: dict[str, list[int]] = {}
    graph: dict[int, list[_Edge]] = {}
    references: list[tuple[int, str, str]] = []
    for sequence, parent, node in _walk(document.root):
        name = _name(document, node)
        key = (parent, name)
        sibling = siblings.get(key, 0) + 1
        siblings[key] = sibling
        occurrences[sequence] = _Occurrence(node, parent, PathStep(name, sibling))
        scope = nearest_scope[parent]
        values = _ids_for(node, ids)
        if values:
            _add_targets(targets, values, sequence)
            enclosing_scope[sequence] = scope
            scope = sequence
            graph[sequence] = []
        nearest_scope[sequence] = scope
        if name in names and (selected := _select_href(node, href_attributes)) is not None:
            references.append((sequence, *selected))

    def location(sequence: int, attribute: str | None = None) -> IssueLocation:
        occurrence = occurrences[sequence]
        provenance = document._provenance
        result = None if provenance is None else provenance.bound_location(occurrence.node)
        if result is None:
            steps = [occurrence.step]
            parent = occurrence.parent
            while parent is not None:
                ancestor = occurrences[parent]
                steps.append(ancestor.step)
                parent = ancestor.parent
            result = _xml_location(document, occurrence.node, tuple(reversed(steps)))
        return replace(result, attribute=attribute, span=None) if attribute is not None else result

    unresolved: list[UnresolvedReference] = []
    for sequence, attribute, href in references:
        kind, fragment = _reference(href)
        if kind in ("malformed", "external"):
            unresolved.append(
                UnresolvedReference(kind, href, location(sequence, attribute), (), sequence)
            )
            continue
        candidates = targets.get(fragment, ())
        if len(candidates) != 1:
            unresolved.append(
                UnresolvedReference(
                    "ambiguous" if candidates else "unresolved",
                    fragment,
                    location(sequence, attribute),
                    tuple(location(candidate) for candidate in candidates),
                    sequence,
                )
            )
            continue
        edge = _Edge(candidates[0], fragment, sequence, attribute)
        owner = nearest_scope[sequence]
        while owner is not None:
            graph[owner].append(edge)
            owner = enclosing_scope[owner]

    cycles = []
    for edges in _witnesses(graph):
        closing = edges[-1]
        cycles.append(
            ReferenceCycle(
                (f"#{closing.fragment}", *(f"#{edge.fragment}" for edge in edges)),
                location(closing.sequence, closing.attribute),
                tuple(location(edge.sequence, edge.attribute) for edge in edges[:-1]),
                min(edge.sequence for edge in edges),
            )
        )
    cycles.sort(key=lambda cycle: cycle.sequence)
    return ReferenceAnalysis(tuple(cycles), tuple(unresolved))
