"""Validate exact composed bytes and join findings to their origins."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from io import BytesIO
from types import MappingProxyType
from typing import IO, Literal, cast

from pyxsd.document import Document
from pyxsd.locations import IssueLocation, LocationPrecision, PathStep
from pyxsd.relaxng import RelaxNGDocument, RelaxNGSchema
from pyxsd.relaxng.tree import RelaxNGElement
from pyxsd.schema import Schema
from pyxsd.validation import ValidationIssue
from pyxsd.xdm.nodes import XdmNode
from pyxsd.xinclude._model import Composition
from pyxsd.xinclude._provenance import OccurrenceOrigin
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

_Path = tuple[tuple[PathStep, ...], str | None]


@dataclass(frozen=True, slots=True)
class IssueExplanation:
    """One finding's original evidence and the validator's location precision."""

    status: Literal["mapped", "unavailable"]
    result_location: IssueLocation | None
    precision: LocationPrecision
    origin: OccurrenceOrigin | None = None
    related: tuple[OccurrenceOrigin | None, ...] = ()
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class BoundComposition:
    """A validator result paired with its composition and parse revision."""

    document: Document | RelaxNGDocument
    composition: Composition
    _fresh: Callable[[], bool] = field(repr=False, compare=False)
    _issues: Mapping[int, ValidationIssue] = field(repr=False, compare=False)
    _paths: Mapping[_Path, XdmNode] = field(repr=False, compare=False)

    def _origin(self, location: IssueLocation) -> OccurrenceOrigin | None:
        node = self._paths.get((location.path, location.attribute))
        return None if node is None else self.composition.origin(node)

    def explain(self, issue: ValidationIssue) -> IssueExplanation:
        """Join an instance finding from this still-current binding."""
        location = issue.location
        precision = issue.location_precision
        if self._issues.get(id(issue)) is not issue:
            return IssueExplanation("unavailable", location, precision, reason="foreign-issue")
        if not self._fresh():
            return IssueExplanation("unavailable", location, precision, reason="stale-binding")
        return self._explain_current(issue)

    def _explain_current(self, issue: ValidationIssue) -> IssueExplanation:
        """Join a finding during projection of a private, newly bound document."""
        location = issue.location
        precision = issue.location_precision
        if issue.phase != "instance" or location is None:
            return IssueExplanation(
                "unavailable", location, precision, reason="no-instance-location"
            )
        origin = self._origin(location)
        related = tuple(
            self._origin(item) if item.source == location.source else None
            for item in issue.related_locations
        )
        if origin is None:
            return IssueExplanation(
                "unavailable", location, precision, related=related, reason="unmapped-location"
            )
        return IssueExplanation("mapped", location, precision, origin, related)


def _rng_nodes(document: RelaxNGDocument) -> tuple[RelaxNGElement, ...]:
    nodes = []
    pending = [document.root]
    while pending:
        node = pending.pop()
        nodes.append(node)
        pending.extend(reversed(node._children_))
    return tuple(nodes)


def _freshness(document: Document | RelaxNGDocument) -> Callable[[], bool]:
    current = document._extension_freshness()
    if not isinstance(document, RelaxNGDocument):
        return current
    original = _rng_nodes(document)

    def same_occurrences() -> bool:
        if not current():
            return False
        live = _rng_nodes(document)
        return len(live) == len(original) and all(
            a is b for a, b in zip(live, original, strict=True)
        )

    return same_occurrences


def _bind(
    composition: Composition,
    schema: Schema | RelaxNGSchema,
    *,
    xml_policy: XmlParserPolicy | None,
    xml_limits: XmlLimits | None,
) -> BoundComposition:
    with BytesIO(composition.to_bytes()) as stream:
        if isinstance(schema, Schema):
            document: Document | RelaxNGDocument = schema.parse(
                cast(IO[str], stream),
                xml_policy=xml_policy,
                xml_limits=xml_limits,
            )
        else:
            document = schema.parse(stream, xml_policy=xml_policy, xml_limits=xml_limits)
    paths = {}
    for node in composition._contributions:
        location = node.source_location()
        if location is not None:
            paths[location.path, location.attribute] = node
    return BoundComposition(
        document,
        composition,
        _freshness(document),
        MappingProxyType({id(issue): issue for issue in document.report}),
        MappingProxyType(paths),
    )
