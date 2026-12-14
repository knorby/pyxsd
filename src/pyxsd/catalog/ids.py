"""Canonical catalog IDs and references with optional revisions."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Self

from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    CatalogError,
    CatalogIdentityError,
    _invalid_type,
    _is_native,
)

__all__ = ["CatalogId", "CatalogKind", "CatalogRef"]

_PREFIX = "catalog:"
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class CatalogKind(Enum):
    """Record kinds and their singular identity spellings.

    The last three kinds are declared by manifest version 2 only.
    """

    RESOURCE = "resource"
    SCHEMA = "schema"
    FORMAT = "format"
    PROFILE = "profile"
    TRANSFORM = "transform"
    PROVIDER = "provider"
    FORMULA = "formula"
    IMPLEMENTATION = "implementation"
    REQUIREMENT = "requirement"

    @property
    def plural(self) -> str:
        """Return the corresponding manifest table name."""
        return f"{self.value}s"


_V2_KINDS = frozenset({CatalogKind.FORMULA, CatalogKind.IMPLEMENTATION, CatalogKind.REQUIREMENT})


def _token(
    value: object, part: str, position: int = 0, *, error: type[CatalogError] = CatalogIdentityError
) -> str:
    if not isinstance(value, str):
        _invalid_type(value, f"{part} at position {position}", "a string", error)
    text = str.__str__(value)
    match = _TOKEN.match(text)
    end = match.end() if match else 0
    if end == 0 or end != len(text):
        raise error(f"invalid {part} at position {position + end}: {text!r}")
    return text


def _check_identity_types(
    namespace: object, kind: object, name: object, revision: object, *, relative: object = False
) -> None:
    """Check argument types before applying any token grammar."""
    mismatch: tuple[str, str] | None = None
    for part, value, expected, label in (
        ("namespace", namespace, str, "a string"),
        ("kind", kind, CatalogKind, "a CatalogKind"),
        ("name", name, str, "a string"),
        ("revision", revision, str, "a string"),
    ):
        if isinstance(value, expected):
            continue
        if not _is_native(value):
            raise TypeError(f"{part} must be {label}")
        if mismatch is None:
            mismatch = (part, label)

    if type(relative) is not bool:
        raise TypeError("relative must be a bool")
    if mismatch is not None:
        part, label = mismatch
        error = CatalogDefinitionError if part == "kind" else CatalogIdentityError
        raise error(f"{part} must be {label}")


def _parse_text(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("value must be a string")
    return str.__str__(value)


def _read_name(value: str, offset: int, *, legacy: bool) -> tuple[CatalogKind, str, str, str, int]:
    kind_text, slash, tail = value.partition("/")
    try:
        kind = CatalogKind(kind_text)
        if legacy and kind in _V2_KINDS:
            raise ValueError
    except ValueError:
        raise CatalogIdentityError(f"invalid kind at position {offset}: {kind_text!r}") from None
    offset += len(kind_text) + len(slash)
    name_text, at, revision_text = tail.partition("@")
    name = _token(name_text, "name", offset)
    return kind, name, at, revision_text, offset + len(name) + len(at)


def _read_namespace(value: str) -> tuple[str, str, int]:
    prefix_end = len(_PREFIX)
    namespace, slash, tail = value[prefix_end:].partition("/")
    return (
        _token(namespace, "namespace", prefix_end),
        tail,
        prefix_end + len(namespace) + len(slash),
    )


@dataclass(frozen=True, slots=True)
class CatalogId:
    """A canonical, explicitly versioned catalog identity.

    String form is ``catalog:<namespace>/<kind>/<name>@<revision>``.
    Namespace, name, and revision start with an ASCII letter or digit and may
    then include ASCII letters, digits, dots, underscores, and hyphens.
    """

    namespace: str
    kind: CatalogKind
    name: str
    revision: str

    def __post_init__(self) -> None:
        _check_identity_types(self.namespace, self.kind, self.name, self.revision)
        object.__setattr__(self, "namespace", _token(self.namespace, "namespace"))
        object.__setattr__(self, "name", _token(self.name, "name"))
        object.__setattr__(self, "revision", _token(self.revision, "revision"))

    @classmethod
    def parse(cls, value: str) -> Self:
        """Parse a canonical identity, requiring the prefix and revision.

        Malformed text raises :exc:`CatalogIdentityError` with the part name
        and a zero-based character position. Non-text raises :exc:`TypeError`.
        """
        return cls._parse(value, legacy=False)

    @classmethod
    def _parse(cls, value: str, *, legacy: bool) -> Self:
        text = _parse_text(value)
        if not text.startswith(_PREFIX):
            raise CatalogIdentityError("expected 'catalog:' prefix at position 0")
        namespace, tail, offset = _read_namespace(text)
        kind, name, _, revision_text, position = _read_name(tail, offset, legacy=legacy)
        return cls(namespace, kind, name, _token(revision_text, "revision", position))

    def __str__(self) -> str:
        return f"{_PREFIX}{self.namespace}/{self.kind.value}/{self.name}@{self.revision}"


@dataclass(frozen=True, slots=True)
class CatalogRef:
    """A canonical or relative catalog reference, possibly unversioned.

    String form preserves whether the reference is relative: a relative
    reference prints ``<kind>/<name>[@<revision>]`` and an absolute reference
    prints the ``catalog:<namespace>/`` spelling, with or without a revision.
    An unversioned reference is an alias; this value never resolves it to a
    latest revision. ``relative`` is a validated keyword-only field, so a copy
    made with :func:`dataclasses.replace` keeps the reference's relativity.
    """

    namespace: str
    kind: CatalogKind
    name: str
    revision: str | None
    relative: bool = field(default=False, kw_only=True, repr=False, compare=False)

    def __post_init__(self) -> None:
        _check_identity_types(
            self.namespace,
            self.kind,
            self.name,
            "" if self.revision is None else self.revision,
            relative=self.relative,
        )
        object.__setattr__(self, "namespace", _token(self.namespace, "namespace"))
        object.__setattr__(self, "name", _token(self.name, "name"))
        if self.revision is not None:
            object.__setattr__(self, "revision", _token(self.revision, "revision"))

    @classmethod
    def parse(cls, value: str, default_namespace: str | None = None) -> Self:
        """Parse an absolute or relative catalog reference.

        The absolute forms ``catalog:<namespace>/<kind>/<name>`` and
        ``catalog:<namespace>/<kind>/<name>@<revision>`` need no
        ``default_namespace``. The relative forms ``<kind>/<name>`` and
        ``<kind>/<name>@<revision>`` require a valid ``default_namespace``.
        Malformed text raises :exc:`CatalogIdentityError` with the part name
        and a zero-based character position that counts the text as given; a
        non-string ``value`` raises :exc:`TypeError`.
        """
        return cls._parse(value, default_namespace, legacy=False)

    @classmethod
    def _parse(cls, value: str, default_namespace: str | None = None, *, legacy: bool) -> Self:
        text = _parse_text(value)
        if text.startswith(_PREFIX):
            namespace, tail, offset = _read_namespace(text)
            kind, name, at, revision_text, position = _read_name(tail, offset, legacy=legacy)
            revision = _token(revision_text, "revision", position) if at else None
            return cls(namespace, kind, name, revision)
        if default_namespace is None:
            raise CatalogIdentityError("relative reference requires a default_namespace")
        namespace = _token(default_namespace, "default_namespace")
        kind, name, at, revision_text, position = _read_name(text, 0, legacy=legacy)
        revision = _token(revision_text, "revision", position) if at else None
        return cls(namespace, kind, name, revision, relative=True)

    def to_id(self) -> CatalogId:
        """Return the canonical ID or raise :exc:`CatalogIdentityError` without a revision."""
        if self.revision is None:
            raise CatalogIdentityError("an unversioned catalog reference has no revision")
        return CatalogId(self.namespace, self.kind, self.name, self.revision)

    def __str__(self) -> str:
        spelling = f"{self.kind.value}/{self.name}"
        if self.revision is not None:
            spelling = f"{spelling}@{self.revision}"
        if self.relative:
            return spelling
        return f"{_PREFIX}{self.namespace}/{spelling}"
