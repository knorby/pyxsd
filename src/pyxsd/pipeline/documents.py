"""Immutable XDM snapshots, validated views, and selected occurrences."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TypeAlias, overload

import pyxsd as _pyxsd
import pyxsd.pipeline as _pipeline
from pyxsd.locations import PathStep
from pyxsd.pipeline.values import (
    DocumentProvenance,
    FormatRef,
    SectionProvenance,
    _nonempty_string,
    _require_integer,
)
from pyxsd.xdm import XdmItem, XdmSequence
from pyxsd.xdm.nodes import XdmDocument, XdmNode

__all__ = ["Occurrence", "OccurrenceSet", "PipelineDocument", "ValidatedXdmView"]

_TREE_REQUIRED = "exactly one XDM document or node"
# Keep Python 3.15's dataclass inspection from triggering the lazy import.
_OptionalResourceBag: TypeAlias = "_pipeline.ResourceBag | None"
_OptionalCheckedDocument: TypeAlias = "_pyxsd.Document | None"


@dataclass(frozen=True, slots=True, init=False, eq=False)
class PipelineDocument:
    """An immutable snapshot of an XDM sequence, format, and provenance.

    The sequence is copied into a tuple. The XDM items and any resources are
    retained by identity. The format, provenance, and any resource bag must
    have the exact declared types. Native mappings, text and byte strings,
    non-iterable input, and sequence members that are not :class:`XdmItem`
    instances raise :exc:`TypeError`. Convert native values with
    :func:`pyxsd.xdm.as_xdm` before constructing a snapshot.
    """

    _xdm: XdmSequence
    format: FormatRef
    provenance: DocumentProvenance
    resources: _OptionalResourceBag

    def __init__(
        self,
        xdm: XdmSequence,
        format: FormatRef,
        *,
        provenance: DocumentProvenance,
        resources: _OptionalResourceBag = None,
    ) -> None:
        if isinstance(xdm, (str, bytes, bytearray, Mapping)):
            raise TypeError(
                f"xdm must be an XDM item sequence or iterator; "
                f"cannot read position 0 from {type(xdm).__name__}"
            )
        try:
            items = tuple(xdm)
        except TypeError as exc:
            raise TypeError("xdm must be iterable; cannot read position 0") from exc
        for position, item in enumerate(items):
            if not isinstance(item, XdmItem):
                raise TypeError(f"xdm member at position {position} must be an XDM item")
        if type(format) is not FormatRef:
            raise TypeError("format must be a FormatRef")
        if type(provenance) is not DocumentProvenance:
            raise TypeError("provenance must be a DocumentProvenance")
        if resources is not None:
            from pyxsd.pipeline.resources import ResourceBag

            if type(resources) is not ResourceBag:
                raise TypeError("resources must be a ResourceBag or None")
        object.__setattr__(self, "_xdm", items)
        object.__setattr__(self, "format", format)
        object.__setattr__(self, "provenance", provenance)
        object.__setattr__(self, "resources", resources)

    @property
    def xdm(self) -> XdmSequence:
        """The snapshot's XDM items in sequence order."""
        return self._xdm

    @property
    def tree(self) -> XdmDocument | XdmNode:
        """The sole XDM node, including a document node.

        :raises TypeError: If the sequence does not contain exactly one node.
        """
        if len(self._xdm) != 1 or not isinstance(self._xdm[0], XdmNode):
            raise TypeError(_TREE_REQUIRED)
        return self._xdm[0]

    def replace_xdm(
        self, xdm: XdmSequence, *, action_id: str, format: FormatRef | None = None
    ) -> PipelineDocument:
        """Create a derived snapshot with this snapshot's provenance as parent.

        The new snapshot shares the original source and resources, and keeps
        the format unless an exact :class:`FormatRef` is supplied. A non-string
        action ID raises :exc:`TypeError`; an empty action ID raises
        :exc:`ValueError`.
        """
        action_id = _nonempty_string(action_id, "action_id")
        provenance = DocumentProvenance(
            source=self.provenance.source, parents=(self.provenance,), action_id=action_id
        )
        return PipelineDocument(
            xdm,
            self.format if format is None else format,
            provenance=provenance,
            resources=self.resources,
        )


@dataclass(frozen=True, slots=True)
class ValidatedXdmView:
    """An action's independent validated tree and optional schema pool.

    The view holds one :class:`XdmDocument` or :class:`XdmNode` by identity and
    tuples the supplied section mappings in order. The source and section
    mappings must have the exact declared pipeline value types.
    ``checked_document`` optionally retains the bound native document produced
    by this validation. Invalid field types raise :exc:`TypeError`; an empty
    action ID raises :exc:`ValueError`.
    """

    action_id: str
    xdm: XdmDocument | XdmNode
    source: DocumentProvenance
    schema_pool: object | None = None
    sections: tuple[SectionProvenance, ...] = ()
    checked_document: _OptionalCheckedDocument = field(
        default=None, kw_only=True, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if not isinstance(self.xdm, XdmNode):
            raise TypeError(_TREE_REQUIRED)
        sections = tuple(self.sections)
        for section in sections:
            if type(section) is not SectionProvenance:
                raise TypeError("sections must contain SectionProvenance values")
        if type(self.source) is not DocumentProvenance:
            raise TypeError("source must be a DocumentProvenance")
        if self.checked_document is not None:
            from pyxsd.document import Document

            if not isinstance(self.checked_document, Document):
                raise TypeError("checked_document must be a Document or None")
        object.__setattr__(self, "sections", sections)
        object.__setattr__(self, "action_id", _nonempty_string(self.action_id, "action_id"))


@dataclass(frozen=True, slots=True)
class Occurrence:
    """One selected XDM item and its original document location.

    The exact item is retained, the zero-based ordinal must be non-negative,
    and non-node items have no node ID. A path is a tuple of
    :class:`~pyxsd.locations.PathStep` values or ``None`` when unavailable.
    Invalid field types raise :exc:`TypeError`; a negative ordinal raises
    :exc:`ValueError`.
    """

    item: XdmItem
    action_id: str
    origin: DocumentProvenance
    ordinal: int
    node_id: int | None
    path: tuple[PathStep, ...] | None

    def __post_init__(self) -> None:
        if not isinstance(self.item, XdmItem):
            raise TypeError("item must be an XDM item")
        if not isinstance(self.action_id, str):
            raise TypeError("action_id must be a string")
        object.__setattr__(self, "action_id", str.__str__(self.action_id))
        if type(self.origin) is not DocumentProvenance:
            raise TypeError("origin must be a DocumentProvenance")
        _require_integer(self.ordinal, "ordinal")
        ordinal = int.__int__(self.ordinal)
        if ordinal < 0:
            raise ValueError("ordinal must be non-negative")
        object.__setattr__(self, "ordinal", ordinal)
        if self.node_id is not None:
            _require_integer(self.node_id, "node_id")
            if not isinstance(self.item, XdmNode):
                raise TypeError("node_id must be None for a non-node item")
        if self.path is not None:
            if isinstance(self.path, str):
                raise TypeError("path must contain PathStep values, not XPath text")
            try:
                path = tuple(self.path)
            except TypeError as exc:
                raise TypeError("path must be an iterable of PathStep values or None") from exc
            for step in path:
                if not isinstance(step, PathStep):
                    raise TypeError("path must contain PathStep values")
            object.__setattr__(self, "path", path)


@dataclass(frozen=True, slots=True, init=False)
class OccurrenceSet(Sequence[Occurrence]):
    """An immutable ordered sequence of selected occurrences.

    Members are copied into a tuple. A non-occurrence member raises
    :exc:`TypeError`; an ordinal that differs from its zero-based sequence
    position raises :exc:`ValueError`.
    """

    _occurrences: tuple[Occurrence, ...]

    def __init__(self, occurrences: Iterable[Occurrence] = ()) -> None:
        items = tuple(occurrences)
        for position, occurrence in enumerate(items):
            if not isinstance(occurrence, Occurrence):
                raise TypeError(f"member at position {position} must be an Occurrence")
            if occurrence.ordinal != position:
                raise ValueError(f"occurrence ordinal must match its position {position}")
        object.__setattr__(self, "_occurrences", items)

    def __len__(self) -> int:
        return len(self._occurrences)

    @overload
    def __getitem__(self, index: int) -> Occurrence: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[Occurrence, ...]: ...

    def __getitem__(self, index: int | slice) -> Occurrence | tuple[Occurrence, ...]:
        return self._occurrences[index]

    def __iter__(self) -> Iterator[Occurrence]:
        return iter(self._occurrences)
