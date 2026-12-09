"""Lazy discovery and configuration-scoped caching of provider probes."""

from __future__ import annotations

import importlib.metadata
import inspect
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
from threading import Lock
from time import perf_counter
from typing import TypeVar, cast

from pyxsd.catalog.errors import CatalogIdentityError
from pyxsd.catalog.errors import ProviderProbeError as _ProviderProbeError
from pyxsd.catalog.errors import ProviderRegistryError as _ProviderRegistryError
from pyxsd.catalog.ids import CatalogId, CatalogKind
from pyxsd.catalog.records import ProviderRecord
from pyxsd.catalog.registry import Catalog
from pyxsd.catalog.settings import CatalogSettings
from pyxsd.pipeline.errors import Remediation
from pyxsd.providers.base import ProviderContext as _ProviderContext
from pyxsd.providers.base import ProviderProbe, _text_table, _timeout

__all__ = ["ProviderEntry", "ProviderRegistry"]

_GROUP = "pyxsd.providers"
_Provider = ProviderRecord | CatalogId | str
_Enumerator = Callable[[], Iterable[importlib.metadata.EntryPoint]]
_Factory = Callable[[], object]
_Point = tuple["ProviderEntry", importlib.metadata.EntryPoint]
_Slices = dict[str, dict[str, str]]
_T = TypeVar("_T")
_ABSENCE = (ImportError, FileNotFoundError)


@dataclass(frozen=True, slots=True)
class ProviderEntry:
    """Metadata for an installed ``pyxsd.providers`` entry point.

    Distribution names and versions are optional diagnostics.
    """

    name: str
    value: str
    distribution: str | None
    distribution_version: str | None


def _registry_error(message: str) -> _ProviderRegistryError:
    return _ProviderRegistryError(message, remediation=Remediation(message))


def _remediation(
    record: ProviderRecord,
    summary: str,
    *,
    capabilities: Iterable[str] | None = None,
    configuration_keys: tuple[str, ...] = (),
) -> Remediation:
    return Remediation(
        summary,
        adapter_id=record.entry_point,
        capabilities=sorted(record.capabilities if capabilities is None else capabilities),
        configuration_keys=configuration_keys,
    )


def _probe_error(record: ProviderRecord, message: str) -> _ProviderProbeError:
    return _ProviderProbeError(message, remediation=_remediation(record, message))


def _failure(
    record: ProviderRecord, entry: ProviderEntry | None, error: Exception
) -> _ProviderProbeError:
    if entry is None:
        source = f"its registered factory for entry point {record.entry_point!r}"
    else:
        source = f"entry point {entry.name!r}"
    return _probe_error(
        record, f"the probe of provider {record.id} through {source} failed: {_error_text(error)}"
    )


def _error_text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


def _call(operation: Callable[[], _T], record: ProviderRecord, entry: ProviderEntry | None) -> _T:
    try:
        return operation()
    except _ABSENCE:
        raise
    except Exception as error:
        raise _failure(record, entry, error) from error


def _provider_id(value: _Provider) -> CatalogId:
    if isinstance(value, ProviderRecord):
        return value.id
    if isinstance(value, CatalogId):
        identity = value
    elif isinstance(value, str):
        identity = CatalogId.parse(value)
    else:
        raise TypeError("provider must be a ProviderRecord, a CatalogId or a canonical ID string")
    if identity.kind is not CatalogKind.PROVIDER:
        raise _registry_error(f"{value!r} is not a provider ID")
    return identity


def _slices(value: Mapping[str, Mapping[str, str]] | None, label: str) -> _Slices:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be a mapping or None")
    result: _Slices = {}
    for key, table in value.items():
        message = f"{key!r} is not a canonical provider ID"
        try:
            identity = CatalogId.parse(key)
        except (CatalogIdentityError, TypeError):
            raise _registry_error(message) from None
        if identity.kind is not CatalogKind.PROVIDER:
            raise _registry_error(message)
        result[str(identity)] = _text_table(table, label)
    return result


def _enumerator(value: _Enumerator | None) -> _Enumerator:
    if value is None:
        # Python 3.11 typeshed types the unfiltered call as SelectableGroups.
        return cast(_Enumerator, partial(importlib.metadata.entry_points, group=_GROUP))
    message = "entry_points must be a zero-argument callable"
    if not callable(value):
        raise TypeError(message)
    try:
        signature = inspect.signature(value)
    except (TypeError, ValueError):
        # Some built-in callables provide no signature to inspect.
        return value
    try:
        signature.bind()
    except TypeError as error:
        raise TypeError(message) from error
    return value


def _diagnostic(value: object) -> str | None:
    """Return a nonblank string diagnostic, or ``None``."""
    return value if isinstance(value, str) and value.strip() else None


def _entry(point: importlib.metadata.EntryPoint) -> ProviderEntry:
    name, value, group = point.name, point.value, point.group
    if not name.strip() or not value.strip() or group != _GROUP:
        raise _registry_error(
            f"entry point {name!r} of group {group!r} is not a provider entry point"
        )
    distribution = getattr(point, "dist", None)
    return ProviderEntry(
        name,
        value,
        _diagnostic(getattr(distribution, "name", None)),
        _diagnostic(getattr(distribution, "version", None)),
    )


def _entry_key(pair: _Point) -> tuple[str, str, str, str]:
    entry, _ = pair
    return (entry.name, entry.value, entry.distribution or "", entry.distribution_version or "")


def _duplicate(record: ProviderRecord, points: list[_Point]) -> _ProviderRegistryError:
    entries = []
    for entry, _ in points:
        distribution = entry.distribution or "<unknown distribution>"
        if entry.distribution_version is not None:
            distribution += f" {entry.distribution_version}"
        entries.append(f"{entry.name} = {entry.value} ({distribution})")
    summary = (
        f"multiple entry points named {record.entry_point!r}: {', '.join(entries)}; "
        f"register a local factory for {record.id} to choose one"
    )
    return _ProviderRegistryError(summary, remediation=_remediation(record, summary))


def _probe_method(
    adapter: object, record: ProviderRecord, entry: ProviderEntry | None
) -> Callable[[_ProviderContext], object]:
    if not isinstance(adapter, type):
        try:
            probe = getattr(adapter, "probe")  # noqa: B009 - inspect an untyped factory result
        except AttributeError:
            probe = None
        except Exception as error:
            raise _failure(record, entry, error) from error
        if callable(probe):
            return probe
    raise _probe_error(
        record,
        f"the adapter factory of provider {record.id} returned {type(adapter).__name__}, "
        "not an adapter",
    )


def _details(
    reason: str,
    elapsed: float,
    entry: ProviderEntry | None,
    observed: Mapping[str, str],
) -> dict[str, str]:
    details = dict(observed)
    details["reason"] = reason
    details["elapsed_seconds"] = f"{elapsed:.3f}"
    details.pop("entry_point", None)
    details.pop("distribution", None)
    if entry is not None:
        details["entry_point"] = f"{entry.name} = {entry.value}"
        if entry.distribution is not None and entry.distribution_version is not None:
            details["distribution"] = f"{entry.distribution} {entry.distribution_version}"
    return details


def _unavailable(
    record: ProviderRecord,
    reason: str,
    summary: str,
    entry: ProviderEntry | None,
    elapsed: float = 0.0,
    *,
    configuration_keys: tuple[str, ...] = (),
) -> ProviderProbe:
    return ProviderProbe(
        record.id,
        False,
        frozenset(),
        None,
        None,
        _details(reason, elapsed, entry, {}),
        record.remediation or _remediation(record, summary, configuration_keys=configuration_keys),
    )


def _absence(
    record: ProviderRecord, entry: ProviderEntry | None, error: Exception, elapsed: float
) -> ProviderProbe:
    detail = _error_text(error)
    if isinstance(error, importlib.metadata.PackageNotFoundError):
        reason = "distribution-not-installed"
        summary = f"the distribution providing provider {record.id} is not installed: {detail}"
        keys: tuple[str, ...] = ()
    elif isinstance(error, ImportError):
        reason = "adapter-not-importable"
        summary = f"the adapter of provider {record.id} could not be imported: {detail}"
        keys = ()
    else:
        assert isinstance(error, FileNotFoundError)
        reason = "executable-not-found"
        summary = (
            f"the executable of provider {record.id} was not found: {detail}; "
            "configure its path through the registry's paths"
        )
        keys = ("paths",)
    return _unavailable(record, reason, summary, entry, elapsed, configuration_keys=keys)


def _validated_probe(
    result: object, record: ProviderRecord, elapsed: float, entry: ProviderEntry | None
) -> ProviderProbe:
    adapter = f"the adapter of provider {record.id}"
    if type(result) is not ProviderProbe:
        raise _probe_error(
            record, f"{adapter} returned {type(result).__name__}, not a ProviderProbe"
        )
    if result.provider_id != record.id:
        raise _probe_error(record, f"{adapter} returned a probe for {result.provider_id}")
    declared = set(record.capabilities)
    extra = result.capabilities - declared
    if extra:
        raise _probe_error(
            record,
            f"{adapter} reports capabilities the record does not declare: {', '.join(sorted(extra))}",
        )
    if not result.available:
        reason = result.details.get("reason") or "unavailable"
        return replace(result, details=_details(reason, elapsed, entry, result.details))

    missing = sorted(declared - result.capabilities)
    if missing:
        summary = (
            f"the installed adapter of provider {record.id} does not provide the declared "
            f"capabilities: {', '.join(missing)}"
        )
        return replace(
            result,
            available=False,
            details=_details("declared-capability-unsupported", elapsed, entry, result.details),
            remediation=record.remediation or _remediation(record, summary, capabilities=missing),
        )
    return replace(result, details=_details("available", elapsed, entry, result.details))


@dataclass(frozen=True, slots=True, init=False, eq=False)
class ProviderRegistry:
    """Discover installed provider factories and cache their capability probes.

    Construction does not enumerate installed metadata or load adapters.
    ``catalog`` supplies records for ID lookups. ``settings`` overrides its
    settings; the default without a catalog is an empty :class:`CatalogSettings`.
    ``entry_points`` optionally supplies the provider group's metadata.
    ``paths`` and ``environment`` are keyed by canonical provider ID, and the
    registry owns a copy of each slice.

    A factory or adapter must not call :meth:`register`, :meth:`configure` or
    :meth:`invalidate` on the same registry during discovery or probing. The
    registry holds a non-reentrant lock for the whole probe, so such a callback
    deadlocks; a reentrant invalidation would also leave the outer probe free
    to cache a result that the invalidation had already dropped.

    :raises TypeError: An argument has the wrong type or the budget is invalid.
    :raises ProviderRegistryError: A configuration key is not a canonical provider ID.
    """

    _catalog: Catalog | None = field(repr=False)
    _settings: CatalogSettings = field(repr=False)
    _entry_points: _Enumerator = field(repr=False)
    _paths: _Slices = field(repr=False)
    _environment: _Slices = field(repr=False)
    _probe_timeout: float = field(repr=False)
    _lock: Lock = field(repr=False)
    _discovery: tuple[_Point, ...] | BaseException | None = field(repr=False)
    _factories: dict[str, _Factory] = field(repr=False)
    _cache: dict[tuple[str, str], ProviderProbe] = field(repr=False)

    def __init__(
        self,
        *,
        catalog: Catalog | None = None,
        settings: CatalogSettings | None = None,
        entry_points: _Enumerator | None = None,
        paths: Mapping[str, Mapping[str, str]] | None = None,
        environment: Mapping[str, Mapping[str, str]] | None = None,
        probe_timeout: float = 10.0,
    ) -> None:
        if catalog is not None and type(catalog) is not Catalog:
            raise TypeError("catalog must be a Catalog or None")
        if settings is not None and not isinstance(settings, CatalogSettings):
            raise TypeError("settings must be a CatalogSettings or None")
        enumerate_points = _enumerator(entry_points)
        path_slices = _slices(paths, "paths")
        environment_slices = _slices(environment, "environment")
        budget = _timeout(probe_timeout)
        if settings is None:
            settings = catalog.settings if catalog is not None else CatalogSettings()
        object.__setattr__(self, "_catalog", catalog)
        object.__setattr__(self, "_settings", settings)
        object.__setattr__(self, "_entry_points", enumerate_points)
        object.__setattr__(self, "_paths", path_slices)
        object.__setattr__(self, "_environment", environment_slices)
        object.__setattr__(self, "_probe_timeout", budget)
        object.__setattr__(self, "_lock", Lock())
        object.__setattr__(self, "_discovery", None)
        object.__setattr__(self, "_factories", {})
        object.__setattr__(self, "_cache", {})

    @property
    def probe_timeout(self) -> float:
        """Return the budget for a single probe, in seconds."""
        return self._probe_timeout

    def _discover(self) -> tuple[_Point, ...]:
        discovery = self._discovery
        if discovery is None:
            try:
                discovery = tuple(
                    sorted(
                        ((_entry(point), point) for point in self._entry_points()), key=_entry_key
                    )
                )
            except BaseException as error:
                object.__setattr__(self, "_discovery", error)
                raise
            object.__setattr__(self, "_discovery", discovery)
        if isinstance(discovery, BaseException):
            raise discovery
        return discovery

    def discover(self) -> tuple[ProviderEntry, ...]:
        """List entry points sorted by name, target, distribution, and version.

        The registry enumerates at most once. Duplicate names remain visible;
        discovery does not load factories. Enumerator errors propagate unchanged.

        :raises ProviderRegistryError: Entry-point metadata is invalid.
        """
        with self._lock:
            return tuple(entry for entry, _ in self._discover())

    def _record(self, provider: _Provider) -> ProviderRecord:
        if isinstance(provider, ProviderRecord):
            return provider
        identity = _provider_id(provider)
        if self._catalog is None:
            raise _registry_error(
                f"provider {identity} cannot be looked up: this registry has no catalog; "
                "pass the ProviderRecord instead"
            )
        record = self._catalog.get(identity)
        assert isinstance(record, ProviderRecord)
        return record

    def _run_probe(self, record: ProviderRecord, context: _ProviderContext) -> ProviderProbe:
        factory = self._factories.get(str(record.id))
        entry = None
        if factory is None:
            matches = [pair for pair in self._discover() if pair[0].name == record.entry_point]
            if not matches:
                return _unavailable(
                    record,
                    "entry-point-not-installed",
                    f"provider {record.id} is not installed: install the distribution "
                    f"{record.distribution!r}, which provides the entry point "
                    f"{record.entry_point!r} in the group 'pyxsd.providers'",
                    None,
                )
            if len(matches) > 1:
                raise _duplicate(record, matches)
            entry, point = matches[0]

        started = None
        try:
            if entry is not None:
                loaded = _call(lambda: point.load(), record, entry)
                if not callable(loaded):
                    raise _probe_error(
                        record,
                        f"entry point {entry.name!r} of provider {record.id} loaded "
                        f"{type(loaded).__name__}, not an adapter factory",
                    )
                factory = loaded
            assert factory is not None
            adapter = _call(factory, record, entry)
            probe = _probe_method(adapter, record, entry)
            started = perf_counter()
            result = _call(partial(probe, context), record, entry)
        except _ABSENCE as error:
            elapsed = 0.0 if started is None else perf_counter() - started
            return _absence(record, entry, error, elapsed)
        elapsed = perf_counter() - started
        if elapsed > self._probe_timeout:
            raise _probe_error(
                record,
                f"the probe of provider {record.id} took {elapsed:.3f} s, "
                f"over the budget of {self._probe_timeout} s",
            )
        return _validated_probe(result, record, elapsed, entry)

    def probe(self, provider: _Provider) -> ProviderProbe:
        """Probe one record or canonical provider ID, returning a cached outcome on a hit.

        Probes within one registry are serialized. The registry measures normal
        probe returns and cannot interrupt a running probe; the adapter must
        enforce the time budget on any process it starts. The probe never
        transforms a document or installs anything. An adapter or factory must
        not call :meth:`register`, :meth:`configure` or :meth:`invalidate` on
        this registry while it is probed: the probe lock is not reentrant.

        :raises TypeError: ``provider`` is not a record, ID, or string.
        :raises CatalogIdentityError: ``provider`` is not canonical text.
        :raises KeyError: The catalog does not contain the provider ID.
        :raises ProviderRegistryError: The ID is not a provider, there is no
            catalog for the lookup, or the entry point is ambiguous or invalid.
        :raises ProviderProbeError: The adapter is broken or returned over budget.
        """
        with self._lock:
            record = self._record(provider)
            identity = str(record.id)
            paths = self._paths.get(identity, {})
            environment = self._environment.get(identity, {})
            payload = {
                "environment": environment,
                "paths": paths,
                "probe_timeout": self._probe_timeout,
                "provider_cache_token": self._settings.provider_cache_token,
                "provider_id": identity,
            }
            encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
            token = sha256(encoded.encode("utf-8")).hexdigest()
            key = (identity, token)
            cached = self._cache.get(key)
            if cached is not None:
                return cached
            context = _ProviderContext(
                record.id,
                paths,
                self._settings.provider_paths,
                environment,
                self._probe_timeout,
                token,
            )
            result = self._run_probe(record, context)
            self._cache[key] = result
            return result

    def _invalidate(self, identity: str) -> None:
        for key in tuple(self._cache):
            if key[0] == identity:
                del self._cache[key]

    def register(self, record: ProviderRecord, factory: _Factory) -> None:
        """Replace the zero-argument adapter factory for the exact record ID.

        Drops that provider's cached probes. The factory runs only when needed
        by :meth:`probe`.

        :raises TypeError: ``record`` is not a :class:`ProviderRecord` or
            ``factory`` is not callable.
        """
        if type(record) is not ProviderRecord:
            raise TypeError("record must be a ProviderRecord")
        if not callable(factory):
            raise TypeError("factory must be callable")
        identity = str(record.id)
        with self._lock:
            self._factories[identity] = factory
            self._invalidate(identity)

    def configure(
        self,
        provider: _Provider,
        *,
        paths: Mapping[str, str] | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        """Replace any supplied configuration slice and drop this provider's probes.

        An empty mapping clears its slice; ``None`` leaves it unchanged.
        ``provider`` can name an ID without a catalog.

        :raises TypeError: An argument has an unsupported type or slice member.
        :raises CatalogIdentityError: ``provider`` is not canonical text.
        :raises ProviderRegistryError: The ID is not a provider ID.
        """
        identity = str(_provider_id(provider))
        path_slice = None if paths is None else _text_table(paths, "paths")
        environment_slice = None if environment is None else _text_table(environment, "environment")
        with self._lock:
            if path_slice is not None:
                self._paths[identity] = path_slice
            if environment_slice is not None:
                self._environment[identity] = environment_slice
            self._invalidate(identity)

    def invalidate(self, provider: _Provider) -> None:
        """Drop cached probes for a provider ID, even if it has not been probed.

        :raises TypeError: ``provider`` is not a record, ID, or string.
        :raises CatalogIdentityError: ``provider`` is not canonical text.
        :raises ProviderRegistryError: The ID is not a provider ID.
        """
        identity = str(_provider_id(provider))
        with self._lock:
            self._invalidate(identity)
