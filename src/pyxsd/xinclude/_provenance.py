"""Origin evidence for occurrences in a composed snapshot."""

from dataclasses import dataclass

from pyxsd.locations import IssueLocation
from pyxsd.source_spans import SourceSpan
from pyxsd.xdm.nodes import NodeKind, XdmNode


@dataclass(frozen=True, slots=True)
class OccurrenceOrigin:
    """An occurrence and its original evidence, scoped to one composition."""

    occurrence: XdmNode
    result_location: IssueLocation | None
    source_location: IssueLocation | None
    source_child: int | None
    result_child: int | None
    source_span: SourceSpan | None
    excerpt: bytes | None
    chain: tuple[IssueLocation, ...]
    generated: str | None
    decoded_range: tuple[str | None, int, int] | None


def _address(node: XdmNode) -> tuple[IssueLocation | None, int | None]:
    location = node.source_location()
    parent = node.parent
    if location is not None or parent is None:
        return location, None
    if node.kind == NodeKind.NAMESPACE:
        return parent.source_location(), None
    return parent.source_location(), parent.children.index(node) + 1
