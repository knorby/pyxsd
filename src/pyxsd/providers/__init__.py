"""Discover installed provider capabilities lazily and probe them without installing.

Only entry points in the ``pyxsd.providers`` group are read. Constructing a
:class:`ProviderRegistry` enumerates nothing. An entry point's ``.load()`` runs
when its adapter is requested or the provider is first probed. A factory takes
no arguments and returns an adapter whose ``probe(context)`` reports capabilities.
:meth:`ProviderRegistry.executable` requires an adapter with a transform method.
Expected absence during a probe returns
an unavailable :class:`ProviderProbe` with display-only remediation; a malformed
adapter or an unexpected probe exception raises :class:`ProviderProbeError` and
is not misreported as document invalidity. Observed provider names and versions
are diagnostics, never catalog lock inputs. A probe never installs a
distribution and never executes a document transform.

:meth:`ProviderRegistry.probe` serializes probes within one registry and holds
a non-reentrant lock for the whole probe, so an adapter or factory must not call
back into the same registry. A path or environment change creates a new
configuration token and invalidates only that provider's cached adapter and probe.
"""

from typing import TYPE_CHECKING, Any

__all__ = [
    "ConfinementProfile",
    "ProviderAdapter",
    "ProviderContext",
    "ProviderEntry",
    "ProviderProbe",
    "ProviderProbeError",
    "ProviderRegistry",
    "ProviderRegistryError",
    "confine_local",
]

if TYPE_CHECKING:
    from pyxsd.catalog.errors import ProviderProbeError, ProviderRegistryError
    from pyxsd.providers._process import ConfinementProfile, confine_local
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
    if name in {"ConfinementProfile", "confine_local"}:
        from pyxsd.providers import local

        return getattr(local, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
