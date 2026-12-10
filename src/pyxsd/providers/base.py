"""Immutable configuration and outcomes for provider probes."""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from pyxsd.catalog.ids import CatalogId, CatalogKind
from pyxsd.pipeline.errors import Remediation

__all__ = ["ProviderAdapter", "ProviderContext", "ProviderProbe"]


def _check_provider_id(value: CatalogId) -> None:
    if type(value) is not CatalogId or value.kind is not CatalogKind.PROVIDER:
        raise TypeError("provider_id must be a CatalogId of kind provider")


def _text_table(value: Mapping[str, str], label: str) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be a mapping")
    table: dict[str, str] = {}
    for key, member in value.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(member, str):
            raise TypeError(f"{label} must have nonblank string keys and string values")
        table[key] = member
    return dict(sorted(table.items()))


def _strings(value: Iterable[str], label: str, *, nonblank: bool = False) -> tuple[str, ...]:
    message = f"{label} must be an iterable of {'nonblank ' if nonblank else ''}strings"
    if isinstance(value, str):
        raise TypeError(message)
    try:
        items = tuple(value)
    except TypeError as error:
        raise TypeError(message) from error
    for item in items:
        if not isinstance(item, str) or (nonblank and not item.strip()):
            raise TypeError(message)
    return items


def _timeout(value: float) -> float:
    message = "probe_timeout must be a finite number greater than 0"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(message)
    try:
        seconds = float(value)
    except OverflowError as error:
        raise TypeError(message) from error
    if not isfinite(seconds) or seconds <= 0:
        raise TypeError(message)
    return seconds


@runtime_checkable
class ProviderAdapter(Protocol):
    """An installed adapter that reports capabilities for one provider."""

    @abstractmethod
    def probe(self, context: ProviderContext) -> ProviderProbe:
        """Report capabilities without transforming a document or installing anything.

        Enforce ``context.probe_timeout`` on any process the probe starts. The
        probe must not call ``register()``, ``configure()`` or ``invalidate()``
        on the registry that is probing it: that registry holds a non-reentrant
        lock for the whole probe, so such a callback deadlocks.
        """


@dataclass(frozen=True, slots=True)
class ProviderContext:
    """The configuration available to one provider probe.

    ``paths`` maps the provider's Python distribution or executable requirement
    targets to configured paths. ``search_paths`` preserves the settings'
    ordered strings without expansion. ``environment`` holds only caller-selected
    values, including empty strings. ``probe_timeout`` is the budget in seconds,
    and ``token`` identifies this configuration slice. The context owns immutable
    copies of its collections.

    :raises TypeError: A field has the wrong type, a key or token is blank, or
        the budget is not finite and positive.
    """

    provider_id: CatalogId
    paths: Mapping[str, str]
    search_paths: tuple[str, ...]
    environment: Mapping[str, str]
    probe_timeout: float
    token: str

    def __post_init__(self) -> None:
        _check_provider_id(self.provider_id)
        object.__setattr__(self, "paths", MappingProxyType(_text_table(self.paths, "paths")))
        object.__setattr__(self, "search_paths", _strings(self.search_paths, "search_paths"))
        object.__setattr__(
            self, "environment", MappingProxyType(_text_table(self.environment, "environment"))
        )
        object.__setattr__(self, "probe_timeout", _timeout(self.probe_timeout))
        if not isinstance(self.token, str) or not self.token.strip():
            raise TypeError("token must be a nonblank string")

    def __hash__(self) -> int:
        return hash(
            (
                self.provider_id,
                tuple(self.paths.items()),
                self.search_paths,
                tuple(self.environment.items()),
                self.probe_timeout,
                self.token,
            )
        )


@dataclass(frozen=True, slots=True)
class ProviderProbe:
    """The outcome of a capability probe.

    Observed names, versions, and details are diagnostics and are not catalog
    lock inputs. An unavailable probe carries display-only remediation.
    A probe never transforms a document or installs anything.

    :raises TypeError: A field has the wrong type or contains blank capability
        names, diagnostics names or versions, or detail keys; or remediation is
        missing for an unavailable probe or present for an available probe.
    """

    provider_id: CatalogId
    available: bool
    capabilities: frozenset[str]
    observed_name: str | None
    observed_version: str | None
    details: Mapping[str, str]
    remediation: Remediation | None

    def __post_init__(self) -> None:
        _check_provider_id(self.provider_id)
        if type(self.available) is not bool:
            raise TypeError("available must be a bool")
        capabilities = _strings(self.capabilities, "capabilities", nonblank=True)
        object.__setattr__(self, "capabilities", frozenset(capabilities))
        for name in ("observed_name", "observed_version"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise TypeError(f"{name} must be a nonblank string or None")
        object.__setattr__(self, "details", MappingProxyType(_text_table(self.details, "details")))
        if self.remediation is not None and not isinstance(self.remediation, Remediation):
            raise TypeError("remediation must be a Remediation or None")
        if self.available == (self.remediation is not None):
            raise TypeError("remediation is required exactly when the probe is unavailable")

    def __hash__(self) -> int:
        return hash(
            (
                self.provider_id,
                self.available,
                self.capabilities,
                self.observed_name,
                self.observed_version,
                tuple(self.details.items()),
                self.remediation,
            )
        )
