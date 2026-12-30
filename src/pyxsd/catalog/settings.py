"""Immutable catalog settings and the resource fetch mode."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING

import pyxsd
from pyxsd.catalog.errors import CatalogDefinitionError, CatalogIdentityError
from pyxsd.catalog.extensions import ExtensionCollection
from pyxsd.catalog.ids import CatalogRef
from pyxsd.catalog.records import CatalogRecord, _nonblank_text
from pyxsd.extension_policy import ExtensionPolicy

if TYPE_CHECKING:
    from pyxsd.catalog.registry import Catalog

__all__ = [
    "CatalogLayer",
    "CatalogSettings",
    "ExtensionGrant",
    "FetchMode",
    "LayeredSettings",
    "SettingsOverride",
]


@dataclass(frozen=True, slots=True, init=False)
class ExtensionGrant:
    """Approve one exact collection and its effective target from a reviewed catalog.

    Supply either an explicitly trusted zero-argument *factory* or the
    exact installed binding *entry_point_value* approved by the host. The
    installed form requires the manifest's supplying distribution and build
    to match the entry in the ``pyxsd.bindings`` group. Construction reads
    catalog metadata only. A grant is authorization to run Python in the
    host process; it is not a sandbox. Never create grants from requests.

    :raises KeyError: *collection* is absent from *catalog*.
    :raises TypeError: The specified factory or entry value has an invalid type.
    :raises ValueError: Neither or both factory sources were specified.
    """

    collection: ExtensionCollection
    target: CatalogRecord
    resource: CatalogRecord | None
    factory: Callable[[], pyxsd.Extensions] | None = field(repr=False)
    entry_point_value: str | None

    def __init__(
        self,
        catalog: Catalog,
        collection: str,
        *,
        factory: Callable[[], pyxsd.Extensions] | None = None,
        entry_point_value: str | None = None,
    ) -> None:
        if (factory is None) == (entry_point_value is None):
            raise ValueError("approve exactly one factory or installed entry_point_value")
        if factory is not None and not callable(factory):
            raise TypeError("extension factory must be callable")
        if entry_point_value is not None and not isinstance(entry_point_value, str):
            raise TypeError("entry_point_value must be a string")
        if entry_point_value == "":
            raise ValueError("entry_point_value must not be empty")
        approved = catalog.extension_index.collections[collection]
        target, resource = catalog._extension_target(approved.target)
        object.__setattr__(self, "collection", approved)
        object.__setattr__(self, "target", target)
        object.__setattr__(self, "resource", resource)
        object.__setattr__(self, "factory", factory)
        object.__setattr__(self, "entry_point_value", entry_point_value)


def _extension_grants(grants: Iterable[ExtensionGrant]) -> Mapping[str, ExtensionGrant]:
    by_key: dict[str, ExtensionGrant] = {}
    for grant in grants:
        if not isinstance(grant, ExtensionGrant):
            raise TypeError("extension_grants members must be ExtensionGrant values")
        key = grant.collection.key
        if key in by_key:
            raise ValueError(f"duplicate extension grant for {key}")
        by_key[key] = grant
    return MappingProxyType(by_key)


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


def _cache_root(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("cache_root must be a string or None")
    return _nonblank_text(value, "cache_root", ("cache_root",))


def _check_fetch_mode(value: FetchMode) -> None:
    if not isinstance(value, FetchMode):
        raise TypeError("fetch_mode must be a FetchMode")


@dataclass(frozen=True, slots=True)
class CatalogLayer:
    """Optional values supplied by one catalog settings layer.

    Non-``None`` values use the same validation and immutable storage as
    :class:`CatalogSettings`. ``None`` means a value was not supplied, so a
    layer cannot unset ``cache_root``.

    :raises CatalogDefinitionError: A supplied value violates a settings rule.
    :raises TypeError: A supplied value has an unsupported Python type.
    """

    aliases: Mapping[str, str] | None = None
    mirrors: Mapping[str, str] | None = None
    provider_paths: tuple[str, ...] | None = None
    cache_root: str | None = None
    fetch_mode: FetchMode | None = None

    def __post_init__(self) -> None:
        if self.aliases is not None:
            object.__setattr__(self, "aliases", _aliases(self.aliases))
        if self.mirrors is not None:
            object.__setattr__(self, "mirrors", _text_table(self.mirrors, "mirrors"))
        if self.provider_paths is not None:
            object.__setattr__(self, "provider_paths", _paths(self.provider_paths))
        if self.cache_root is not None:
            object.__setattr__(self, "cache_root", _cache_root(self.cache_root))
        if self.fetch_mode is not None:
            _check_fetch_mode(self.fetch_mode)


@dataclass(frozen=True, slots=True)
class SettingsOverride:
    """A different value supplied by a later settings layer.

    ``key`` identifies one entry in ``aliases`` or ``mirrors``. It is ``None``
    for a whole-field replacement, whose values are the complete settings
    values from the earlier and later layers.
    """

    field: str
    key: str | None
    earlier_layer: str
    earlier_value: object
    later_layer: str
    later_value: object


@dataclass(frozen=True, slots=True, init=False)
class LayeredSettings:
    """Effective settings with per-value provenance and ordered changes.

    Obtain a result through :meth:`CatalogSettings.layer`; direct construction
    raises :exc:`TypeError`. Changes are ordered by layer, then by field
    (``aliases``, ``mirrors``, ``provider_paths``, ``cache_root``, ``fetch_mode``),
    then by key within a map.
    """

    settings: CatalogSettings
    overrides: tuple[SettingsOverride, ...]
    _origins: Mapping[tuple[str, str | None], str] = field(repr=False)

    def __init__(self) -> None:
        raise TypeError("obtain LayeredSettings through CatalogSettings.layer()")

    def origin(self, field: str, key: str | None = None) -> str:
        """Return the last layer to supply the requested value.

        For ``aliases`` and ``mirrors``, pass the stored key, using its
        canonical absolute spelling for an alias. For other settings, pass
        the field name alone. Repeating an equal value still sets its origin.

        :raises KeyError: The field is unknown or the map key is absent.
        """
        by_key = field in ("aliases", "mirrors")
        try:
            return self._origins[field, key if by_key else None]
        except KeyError:
            raise KeyError(key if by_key else field) from None


def _new_layered_settings(
    settings: CatalogSettings,
    overrides: list[SettingsOverride],
    origins: dict[tuple[str, str | None], str],
) -> LayeredSettings:
    result = object.__new__(LayeredSettings)
    object.__setattr__(result, "settings", settings)
    object.__setattr__(result, "overrides", tuple(overrides))
    object.__setattr__(result, "_origins", MappingProxyType(origins))
    return result


@dataclass(frozen=True, slots=True)
class CatalogSettings:
    """D3-owned configuration for catalog resolution and resource access.

    ``aliases`` maps absolute unversioned references to absolute versioned
    references of the same kind and namespace. ``mirrors`` holds nonblank text
    pairs for later resource tasks. ``provider_paths`` holds unique nonblank
    strings. ``cache_root`` is an optional nonblank path, and ``fetch_mode`` is
    an exact :class:`FetchMode`.

    ``extension_policy`` is an optional host restriction for enabled extension
    selections. It is not populated by layered workspace or project settings.

    Every mapping is copied and frozen, with keys stored in sorted order.
    A text value that breaks a rule raises :exc:`CatalogDefinitionError` with
    the offending ``path``; a value of an unsupported Python type raises
    :exc:`TypeError`.
    """

    aliases: Mapping[str, str] = field(default_factory=dict)
    mirrors: Mapping[str, str] = field(default_factory=dict)
    provider_paths: tuple[str, ...] = ()
    cache_root: str | None = None
    fetch_mode: FetchMode = FetchMode.OFFLINE
    extension_policy: ExtensionPolicy | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "aliases", _aliases(self.aliases))
        object.__setattr__(self, "mirrors", _text_table(self.mirrors, "mirrors"))
        object.__setattr__(self, "provider_paths", _paths(self.provider_paths))
        if self.cache_root is not None:
            object.__setattr__(self, "cache_root", _cache_root(self.cache_root))
        _check_fetch_mode(self.fetch_mode)
        if self.extension_policy is not None and not isinstance(
            self.extension_policy, ExtensionPolicy
        ):
            raise TypeError("settings extension_policy must be an ExtensionPolicy or None")

    @property
    def provider_cache_token(self) -> str:
        """Return the lowercase SHA-256 of the ordered provider paths.

        The paths are encoded as a compact ASCII JSON array. Other settings
        do not affect the cache namespace.
        """
        encoded = json.dumps(list(self.provider_paths), ensure_ascii=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("ascii")).hexdigest()

    @staticmethod
    def layer(
        core: CatalogLayer | None = None,
        catalog: CatalogLayer | None = None,
        user: CatalogLayer | None = None,
        project: CatalogLayer | None = None,
        explicit: CatalogLayer | None = None,
    ) -> LayeredSettings:
        """Apply layers from ``core`` through ``explicit`` in the given order.

        Unspecified fields fall back to the built-in core defaults. Later
        non-``None`` scalar and path values replace earlier ones; ``aliases``
        and ``mirrors`` merge per key. The result includes the origin of each
        effective value and one override entry per change by a later layer.

        :raises TypeError: An argument is neither a :class:`CatalogLayer`
            nor ``None``.
        """
        aliases: dict[str, str] = {}
        mirrors: dict[str, str] = {}
        defaults = CatalogSettings()
        provider_paths = defaults.provider_paths
        cache_root = defaults.cache_root
        fetch_mode = defaults.fetch_mode
        origins: dict[tuple[str, str | None], str] = {
            ("provider_paths", None): "core",
            ("cache_root", None): "core",
            ("fetch_mode", None): "core",
        }
        overrides: list[SettingsOverride] = []

        def supply(field: str, key: str | None, previous: object, value: object) -> None:
            earlier_layer = origins.get((field, key))
            if earlier_layer is not None and earlier_layer != name and previous != value:
                overrides.append(SettingsOverride(field, key, earlier_layer, previous, name, value))
            origins[field, key] = name

        for name, layer in (
            ("core", core),
            ("catalog", catalog),
            ("user", user),
            ("project", project),
            ("explicit", explicit),
        ):
            if layer is None:
                continue
            if not isinstance(layer, CatalogLayer):
                raise TypeError(f"{name} layer must be a CatalogLayer or None")
            for field_name, table, updates in (
                ("aliases", aliases, layer.aliases),
                ("mirrors", mirrors, layer.mirrors),
            ):
                if updates is not None:
                    for key, value in updates.items():
                        supply(field_name, key, table.get(key), value)
                        table[key] = value
            if layer.provider_paths is not None:
                supply("provider_paths", None, provider_paths, layer.provider_paths)
                provider_paths = layer.provider_paths
            if layer.cache_root is not None:
                supply("cache_root", None, cache_root, layer.cache_root)
                cache_root = layer.cache_root
            if layer.fetch_mode is not None:
                supply("fetch_mode", None, fetch_mode, layer.fetch_mode)
                fetch_mode = layer.fetch_mode

        settings = CatalogSettings(aliases, mirrors, provider_paths, cache_root, fetch_mode)
        return _new_layered_settings(settings, overrides, origins)
