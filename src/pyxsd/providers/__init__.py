"""Discover installed provider factories and probe their capabilities."""

from typing import TYPE_CHECKING, Any

__all__ = [
    "ProviderAdapter",
    "ProviderContext",
    "ProviderEntry",
    "ProviderProbe",
    "ProviderProbeError",
    "ProviderRegistry",
    "ProviderRegistryError",
]

if TYPE_CHECKING:
    from pyxsd.catalog.errors import ProviderProbeError, ProviderRegistryError
    from pyxsd.providers.base import ProviderAdapter, ProviderContext, ProviderProbe
    from pyxsd.providers.registry import ProviderEntry, ProviderRegistry


def __getattr__(name: str) -> Any:
    if name in {"ProviderAdapter", "ProviderContext", "ProviderProbe"}:
        from pyxsd.providers import base

        return getattr(base, name)
    if name in {"ProviderEntry", "ProviderRegistry"}:
        from pyxsd.providers import registry

        return getattr(registry, name)
    if name in {"ProviderProbeError", "ProviderRegistryError"}:
        from pyxsd.catalog import errors

        return getattr(errors, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
