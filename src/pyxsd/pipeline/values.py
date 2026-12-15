"""Format and provenance values shared by pipeline actions."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum, auto
from types import MappingProxyType

__all__ = ["DocumentProvenance", "FormatRef", "SectionProvenance", "SourceRef", "Validity"]

_EMPTY_DETAILS: Mapping[str, str] = MappingProxyType({})


def _nonempty_string(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    value = str.__str__(value)
    if not value:
        raise ValueError(f"{field_name} must not be empty")
    return value


def _require_integer(value: int, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")


@dataclass(frozen=True, slots=True)
class FormatRef:
    """The runtime format of a pipeline document.

    The required media type and optional representation are stripped and
    lowercased. The other optional format qualifiers preserve their spelling.
    Non-string text raises :exc:`TypeError`; blank text raises :exc:`ValueError`.
    """

    media_type: str
    profile: str | None = None
    version: str | None = None
    packaging: str | None = "single"
    catalog_id: str | None = None
    representation: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.media_type, str):
            raise TypeError("media_type must be a string")
        media_type = str.__str__(self.media_type).strip().lower()
        if not media_type:
            raise ValueError("media_type must not be blank")
        object.__setattr__(self, "media_type", media_type)

        for name in ("profile", "version", "packaging", "catalog_id", "representation"):
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")
            value = str.__str__(value)
            if not value.strip():
                raise ValueError(f"{name} must not be blank")
            if name == "representation":
                value = value.strip().lower()
            object.__setattr__(self, name, value)


@dataclass(frozen=True, slots=True)
class SourceRef:
    """The identity, optional base URI, and optional digest of a source.

    A non-string source ID or non-string base URI other than ``None`` raises
    :exc:`TypeError`. An empty source ID, a blank base URI, or a digest other
    than ``None`` or 64 lowercase hexadecimal digits raises :exc:`ValueError`.
    """

    source_id: str
    base_uri: str | None = None
    sha256: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_id", _nonempty_string(self.source_id, "source_id"))
        digest = self.sha256
        if digest is not None:
            digest = str.__str__(digest) if isinstance(digest, str) else None
            if digest is None or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise ValueError("sha256 must contain exactly 64 lowercase hexadecimal digits")
            object.__setattr__(self, "sha256", digest)
        base_uri = self.base_uri
        if base_uri is not None:
            if not isinstance(base_uri, str):
                raise TypeError("base_uri must be a string or None")
            base_uri = str.__str__(base_uri)
            if not base_uri.strip():
                raise ValueError("base_uri must not be blank")
            object.__setattr__(self, "base_uri", base_uri)


def _check_ancestry(parents: tuple[DocumentProvenance, ...]) -> None:
    # An active ancestor signals a cycle; a completed one can be shared.
    active: set[int] = set()
    complete: set[int] = set()
    stack = [(parent, False) for parent in parents]
    while stack:
        parent, leaving = stack.pop()
        identity = id(parent)
        if leaving:
            active.remove(identity)
            complete.add(identity)
            continue
        if identity in complete:
            continue
        if identity in active:
            raise ValueError("provenance parents contain a cycle")
        if type(parent) is not DocumentProvenance:
            raise TypeError("parents must contain DocumentProvenance values")
        active.add(identity)
        stack.append((parent, True))
        stack.extend((ancestor, False) for ancestor in parent.parents)


@dataclass(frozen=True, slots=True)
class DocumentProvenance:
    """Record the source and ordered direct parents of a document snapshot.

    Details are copied into a read-only mapping of strings to strings and
    participate in equality. The source and parents must have exact pipeline
    value types. Invalid field types raise :exc:`TypeError`; an empty action
    ID or a cycle in the ancestry raises :exc:`ValueError`.

    The ancestry walk is iterative and stack-safe. Each new link walks the
    whole ancestry so that a cycle introduced after construction is detected
    the next time that ancestry is used. Building a linear history one link
    at a time therefore takes quadratic work in its depth. The representation
    omits parents, so its size does not grow with the history.

    This class compares histories without recursion, requiring matching classes
    and equal base fields at each position. Its equality and hashing ignore
    extra subclass fields throughout the history. A subclass that overrides
    either method defines the behavior of its own method.
    """

    source: SourceRef
    parents: tuple[DocumentProvenance, ...] = field(default=(), repr=False)
    action_id: str | None = None
    details: Mapping[str, str] = field(default_factory=lambda: _EMPTY_DETAILS)
    _hash: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        parents = tuple(self.parents)
        _check_ancestry(parents)
        object.__setattr__(self, "parents", parents)

        details = self.details
        if details is not _EMPTY_DETAILS:
            if not isinstance(details, Mapping):
                raise TypeError("details must be a mapping of strings to strings")
            copied = {}
            for key, value in details.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise TypeError("details must be a mapping of strings to strings")
                copied[str.__str__(key)] = str.__str__(value)
            details = MappingProxyType(copied)
            object.__setattr__(self, "details", details)

        if type(self.source) is not SourceRef:
            raise TypeError("source must be a SourceRef")
        if self.action_id is not None:
            object.__setattr__(self, "action_id", _nonempty_string(self.action_id, "action_id"))

        # Use the parents' base caches regardless of their subclass methods.
        parent_hashes = tuple(DocumentProvenance.__hash__(parent) for parent in parents)
        object.__setattr__(
            self,
            "_hash",
            hash((self.source, parent_hashes, self.action_id, frozenset(details.items()))),
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DocumentProvenance):
            return NotImplemented

        pending = [(self, other)]
        visited: set[tuple[int, int]] = set()
        while pending:
            left, right = pending.pop()
            pair = (id(left), id(right))
            if left is right or pair in visited:
                continue
            visited.add(pair)

            if (
                type(left) is not type(right)
                or left.source != right.source
                or left.action_id != right.action_id
                or left.details != right.details
                or len(left.parents) != len(right.parents)
            ):
                return False
            pending.extend(zip(left.parents, right.parents, strict=True))
        return True

    def __hash__(self) -> int:
        return self._hash


@dataclass(frozen=True, slots=True)
class SectionProvenance:
    """Map a candidate node to the source node IDs for one section and action.

    Source node IDs are kept in their supplied order. The source must be an
    exact :class:`SourceRef`. Invalid field types, including booleans as
    node IDs, raise :exc:`TypeError`.
    """

    section_id: str
    action_id: str
    source: SourceRef
    candidate_node_id: int
    source_node_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        _require_integer(self.candidate_node_id, "candidate_node_id")
        source_node_ids = tuple(self.source_node_ids)
        for node_id in source_node_ids:
            _require_integer(node_id, "source_node_ids")
        object.__setattr__(self, "source_node_ids", source_node_ids)
        if type(self.source) is not SourceRef:
            raise TypeError("source must be a SourceRef")
        for name in ("section_id", "action_id"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            object.__setattr__(self, name, str.__str__(value))


class Validity(StrEnum):
    """The result of validation, including when validation was not evaluated."""

    VALID = auto()
    INVALID = auto()
    NOT_EVALUATED = auto()
