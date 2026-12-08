"""Immutable catalog settings and the resource fetch mode."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType

from pyxsd.catalog.errors import CatalogDefinitionError, CatalogIdentityError
from pyxsd.catalog.ids import CatalogRef
from pyxsd.catalog.records import _nonblank_text

__all__ = ["CatalogSettings", "FetchMode"]


class FetchMode(Enum):
    """How a catalog may obtain a resource that is not held locally.

    ``OFFLINE`` serves only local files, package resources, and cached bytes.
    ``ON_DEMAND`` lets each policy-driven miss consult its policy, for example
    when one reference or one fetch needs a resource absent from the local
    set. Building or resolving a catalog never enables a fetch by itself.
    """

    OFFLINE = "offline"
    ON_DEMAND = "on_demand"


def _alias_pair(key: str, target: str) -> tuple[str, str]:
    try:
        alias = CatalogRef.parse(key)
    except CatalogIdentityError as error:
        raise CatalogDefinitionError(
            f"alias key {key!r} must be an absolute unversioned reference: {error}",
            path=("aliases", key),
        ) from error
    if alias.revision is not None:
        raise CatalogDefinitionError(
            f"alias key {key!r} must be an absolute unversioned reference",
            path=("aliases", key),
        )
    try:
        ref = CatalogRef.parse(target)
    except CatalogIdentityError as error:
        raise CatalogDefinitionError(
            f"alias target {target!r} must be an absolute versioned reference: {error}",
            path=("aliases", key),
        ) from error
    if ref.revision is None:
        raise CatalogDefinitionError(
            f"alias target {target!r} must be an absolute versioned reference",
            path=("aliases", key),
        )
    if ref.kind is not alias.kind or ref.namespace != alias.namespace:
        raise CatalogDefinitionError(
            f"alias target {target!r} must share the key's kind and namespace",
            path=("aliases", key),
        )
    return str(alias), str(ref.to_id())


def _aliases(value: Mapping[str, str]) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        raise TypeError("aliases must be a mapping of strings to strings")
    aliases: dict[str, str] = {}
    for key, target in value.items():
        if not isinstance(key, str) or not isinstance(target, str):
            raise TypeError("aliases keys and values must be strings")
        alias, resolved = _alias_pair(key, target)
        aliases[alias] = resolved
    return MappingProxyType(dict(sorted(aliases.items())))


def _text_table(value: Mapping[str, str], label: str) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be a mapping of strings to strings")
    table: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise TypeError(f"{label} keys and values must be strings")
        text_key = _nonblank_text(key, f"{label} key", (label, key))
        table[text_key] = _nonblank_text(item, f"{label} value", (label, key))
    return MappingProxyType(dict(sorted(table.items())))


def _paths(value: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise TypeError("provider_paths must be a tuple of strings")
    paths: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise TypeError("provider_paths members must be strings")
        path = _nonblank_text(item, "provider_paths", ("provider_paths", index))
        if path in paths:
            raise CatalogDefinitionError(
                "provider_paths must not repeat a path", path=("provider_paths", index)
            )
        paths.append(path)
    return tuple(paths)


@dataclass(frozen=True, slots=True)
class CatalogSettings:
    """D3-owned configuration for catalog resolution and resource access.

    ``aliases`` maps absolute unversioned references to absolute versioned
    references of the same kind and namespace. ``mirrors`` holds nonblank text
    pairs for later resource tasks. ``provider_paths`` holds unique nonblank
    strings. ``cache_root`` is an optional nonblank path, and ``fetch_mode`` is
    an exact :class:`FetchMode`.

    Every mapping is copied and frozen, and keys are stored sorted. A setting
    that holds structured values is a mapping whose values may be native
    arrays or tables; the extension data a manifest carries is a mapping from
    extension namespaces to tables. A text value that breaks a rule raises
    :exc:`CatalogDefinitionError` with the offending ``path``; a value of an
    unsupported Python type raises :exc:`TypeError`. This task defines the
    values only; layering belongs to a later task.
    """

    aliases: Mapping[str, str] = field(default_factory=dict)
    mirrors: Mapping[str, str] = field(default_factory=dict)
    provider_paths: tuple[str, ...] = ()
    cache_root: str | None = None
    fetch_mode: FetchMode = FetchMode.OFFLINE

    def __post_init__(self) -> None:
        object.__setattr__(self, "aliases", _aliases(self.aliases))
        object.__setattr__(self, "mirrors", _text_table(self.mirrors, "mirrors"))
        object.__setattr__(self, "provider_paths", _paths(self.provider_paths))
        if self.cache_root is not None:
            if not isinstance(self.cache_root, str):
                raise TypeError("cache_root must be a string or None")
            object.__setattr__(
                self,
                "cache_root",
                _nonblank_text(self.cache_root, "cache_root", ("cache_root",)),
            )
        if not isinstance(self.fetch_mode, FetchMode):
            raise TypeError("fetch_mode must be a FetchMode")
