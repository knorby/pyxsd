"""Requirement inspection and runtime preparation for selected catalog routes."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping, Sequence
from copy import copy
from dataclasses import dataclass
from typing import cast

from pyxsd.catalog.errors import CatalogError, ResourceVerificationError
from pyxsd.catalog.extension_resolution import ResolvedExtensions
from pyxsd.catalog.fetch import _resolve_record
from pyxsd.catalog.formulas import (
    ResolvedFormula,
    _dependencies,
    _extension_dependencies,
    _extension_requirements,
    _requirement,
    _target,
)
from pyxsd.catalog.ids import CatalogId
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.preflight import FormulaPreflight, _Outcome
from pyxsd.catalog.records import (
    CatalogRecord,
    ProfileRecord,
    ProviderRecord,
    RequirementRecord,
    ResourceRecord,
    TransformRecord,
)
from pyxsd.catalog.resources import ResolvedResource
from pyxsd.catalog.settings import FetchMode
from pyxsd.pipeline.errors import Remediation
from pyxsd.pipeline.providers import (
    _ProviderSnapshot,
    _supports_transport,
)
from pyxsd.providers.base import ProviderProbe
from pyxsd.providers.registry import ProviderRegistry
from pyxsd.remote import RemoteTransportError
from pyxsd.resource_policy import ResourcePolicyError

_RESOURCE_ERRORS = (CatalogError, ResourcePolicyError, OSError, TypeError)
_ACQUISITION_ERRORS = (*_RESOURCE_ERRORS, RemoteTransportError)
_FORMULA_ROUTE_PREFIX = "formula-route-"
_ROUTE_PREFIX = "route-"
_TRUSTED_REQUIREMENTS = frozenset({"executable", "native-library"})
_EXECUTABLE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")


def route_prefix(formula: bool) -> str:
    """Return the stable route ID prefix for formula and ordinary discoveries."""
    return _FORMULA_ROUTE_PREFIX if formula else _ROUTE_PREFIX


@dataclass(frozen=True, slots=True)
class _RouteEntry:
    """One selected transform edge and the resources it receives."""

    record: TransformRecord
    resources: Mapping[str, ResourceRecord]


@dataclass(frozen=True, slots=True)
class _PreparedStep:
    snapshot: _ProviderSnapshot | None
    transport: str
    resources: Mapping[str, ResolvedResource]


@dataclass(frozen=True, slots=True)
class _FormulaSetup:
    steps: tuple[_PreparedStep, ...]
    probes: tuple[ProviderProbe, ...]
    remediation: tuple[Remediation, ...]
    transport: str | None = None
    policy: CatalogResourcePolicy | None = None
    resources: tuple[tuple[str, str, str], ...] = ()
    requires_trusted: bool = False
    extensions: tuple[ResolvedExtensions, ...] = ()


def _offline_policy(policy: CatalogResourcePolicy) -> CatalogResourcePolicy:
    if policy.fetch_mode is FetchMode.OFFLINE:
        return policy
    # Keep application overrides such as file URI handling.
    offline = copy(policy)
    object.__setattr__(offline, "fetch_mode", FetchMode.OFFLINE)
    return offline


class _RoutePreflight(FormulaPreflight):
    """Reuse requirement checks with authorized, offline resource reads."""

    def __init__(self, policy: CatalogResourcePolicy) -> None:
        offline = _offline_policy(policy)
        super().__init__(policy.catalog, policy.store, policy=offline)
        self.policy = offline
        self.views: dict[CatalogId, ResolvedResource] = {}

    def _resource(self, record: ResourceRecord) -> _Outcome:
        try:
            if record.id not in self.views:
                authorized = None
                if type(self.policy).read is not CatalogResourcePolicy.read:
                    authorized = self.policy.read(str(record.id), base=None, purpose="schema")
                view = _resolve_record(
                    self.policy,
                    record,
                    base=None,
                    purpose="schema",
                    refresh=False,
                    allow_network=False,
                )
                content = view.read_bytes()
                if authorized is not None and authorized.content != content:
                    raise ResourceVerificationError(
                        "policy bytes differ from the verified resource"
                    )
                self.views[record.id] = view
        except _RESOURCE_ERRORS as error:
            return "unverified", str(error)
        return "available", str(record.id)

    def resources(self, records: Iterable[ResourceRecord]) -> list[Remediation]:
        blocked = []
        for record in records:
            state, detail = self._resource(record)
            if state != "available":
                blocked.append(
                    Remediation(
                        f"resource {record.id}: {detail}. "
                        f"Authorize the pinned resource under this policy or fetch it explicitly "
                        f"with 'pyxsd catalog fetch {record.id}'."
                    )
                )
        return blocked

    def requirements(
        self, records: Iterable[RequirementRecord], owner: CatalogId, *, trusted: bool
    ) -> tuple[list[Remediation], bool]:
        blocked = []
        only_trusted = True
        for record in records:
            needs_trusted = not trusted and record.kind in _TRUSTED_REQUIREMENTS
            if record.kind == "executable" and not _EXECUTABLE_NAME.fullmatch(
                cast(str, record.requires["executable"])
            ):
                state, detail = "incompatible", "declare an executable name, not a path"
                needs_trusted = False
            elif needs_trusted:
                state, detail = "unverified", "requires trusted-local execution"
            else:
                state, detail = self._check_local(record, owner)
            if state != "available":
                only_trusted &= needs_trusted
                instructions = self._instructions(record)
                advice = " ".join(item.command for item in instructions)
                blocked.append(Remediation(f"{record.id}: {detail}. {advice}"))
        return blocked, bool(blocked) and only_trusted


class _RouteInspection:
    """Cache requirement and offline resource outcomes for route planning."""

    def __init__(self, policy: CatalogResourcePolicy) -> None:
        self.preflight = _RoutePreflight(policy)
        self.policy = self.preflight.policy
        self._requirements: dict[tuple[str, str, bool], tuple[tuple[Remediation, ...], bool]] = {}
        self._resources: dict[CatalogId, Remediation | None] = {}
        self._availability: dict[CatalogId, Remediation | None] = {}

    def requirements(
        self,
        records: Iterable[RequirementRecord],
        owner: CatalogId,
        *,
        trusted: bool,
    ) -> tuple[tuple[Remediation, ...], bool]:
        failures: list[Remediation] = []
        only_trusted = True
        for record in records:
            key = (str(owner), str(record.id), trusted)
            cached = self._requirements.get(key)
            if cached is None:
                blocked_list, needs_trusted = self.preflight.requirements(
                    (record,), owner, trusted=trusted
                )
                cached = (tuple(blocked_list), needs_trusted)
                self._requirements[key] = cached
            blocked_records, needs_trusted = cached
            failures.extend(blocked_records)
            if blocked_records:
                only_trusted &= needs_trusted
        unique = tuple(dict.fromkeys(failures))
        return unique, bool(unique) and only_trusted

    def resources(self, records: Iterable[ResourceRecord]) -> tuple[Remediation, ...]:
        failures: list[Remediation] = []
        for record in records:
            if record.id not in self._resources:
                blocked = self.preflight.resources((record,))
                self._resources[record.id] = blocked[0] if blocked else None
            failure = self._resources[record.id]
            if failure is not None:
                failures.append(failure)
        return tuple(dict.fromkeys(failures))

    def available_resources(self, records: Iterable[ResourceRecord]) -> tuple[Remediation, ...]:
        """Check local file-backed resources without reading their content.

        Ordinary planning keeps metadata inspection free of policy reads and
        byte reads; formula-constrained planning verifies pinned content with
        :meth:`resources`. Runtime preparation verifies every selected route.
        """
        failures: list[Remediation] = []
        for record in records:
            if record.url is not None:
                continue
            if record.id not in self._availability:
                failure = None
                try:
                    view = self.preflight.policy.store.read_local(
                        record, provenance=record.provenance
                    )
                    if not view.source.startswith("package:") and not os.path.isfile(view.source):
                        failure = Remediation(
                            f"resource {record.id}: local resource file is missing"
                        )
                except (CatalogError, OSError, TypeError, ValueError) as error:
                    failure = Remediation(f"resource {record.id}: {error}")
                self._availability[record.id] = failure
            failure = self._availability[record.id]
            if failure is not None:
                failures.append(failure)
        return tuple(dict.fromkeys(failures))

    @property
    def views(self) -> Mapping[CatalogId, ResolvedResource]:
        return self.preflight.views


def _select_transport(
    record: TransformRecord,
    snapshots: Sequence[_ProviderSnapshot],
    inspection: _RouteInspection,
    *,
    owner: CatalogId,
    trusted: bool,
) -> tuple[str, tuple[Remediation, ...], bool]:
    """Select the first eligible declared transport for one atomic edge.

    Requirements and provider transport support are evaluated per mode.
    :data:`TransformRecord.modes` is declaration ordered, so selection is
    deterministic. On failure the first declared transport is returned only as
    the blocked candidate's display value alongside the accumulated
    remediations.
    """
    failures: list[Remediation] = []
    needs_trusted = False
    for mode in record.modes:
        requirements = tuple(
            _requirement(inspection.policy.catalog, ref) for ref in mode.requirements
        )
        blocked, req_trusted = inspection.requirements(requirements, owner, trusted=trusted)
        failures.extend(blocked)
        if blocked and not req_trusted:
            continue
        unsupported: list[str] = []
        check_errors: list[tuple[str, str]] = []
        for probe, context, adapter in snapshots:
            if callable(getattr(adapter, "supports_transport", None)):
                try:
                    supported = _supports_transport(
                        adapter, mode.transport, inspection.policy, context
                    )
                except Exception as exc:
                    check_errors.append((str(probe.provider_id), str(exc)))
                    supported = False
            else:
                supported = mode.transport == "in-process"
            if not supported:
                unsupported.append(str(probe.provider_id))
        for provider_id, check_error in check_errors:
            failures.append(
                Remediation(f"{provider_id} could not check {mode.transport}: {check_error}")
            )
        if unsupported:
            failures.append(
                Remediation(
                    f"{mode.transport} is unavailable under the resource policy for "
                    f"{', '.join(dict.fromkeys(unsupported))}. "
                    "Configure a provider that supports this transport under the current policy."
                )
            )
            continue
        if not trusted and mode.transport != "in-process":
            failures.append(Remediation(f"{mode.transport} requires trusted-local execution."))
            needs_trusted = True
            continue
        if req_trusted:
            needs_trusted = True
            continue
        return mode.transport, (), False
    fallback = record.modes[0].transport if record.modes else "in-process"
    unique = tuple(dict.fromkeys(failures))
    return fallback, unique, bool(unique) and needs_trusted


def _route_resources(
    catalog,
    resolved: ResolvedFormula | None,
    entries: Sequence[_RouteEntry],
    extensions: Sequence[ResolvedExtensions],
) -> tuple[ResourceRecord, ...]:
    """Collect the content resource records a selected route reaches."""
    pending: list[CatalogRecord] = []
    if resolved is not None:
        pending.append(resolved.formula)
        pending.extend(_extension_requirements(catalog, tuple(extensions)))
        pending.extend(_extension_dependencies(catalog, tuple(extensions)))
    pending.extend(entry.record for entry in entries)
    resources: dict[CatalogId, ResourceRecord] = {}
    seen: set[CatalogId] = set()
    while pending:
        record = pending.pop()
        if isinstance(record, ResourceRecord):
            resources[record.id] = record
            continue
        if record.id in seen:
            continue
        seen.add(record.id)
        pending.extend(_dependencies(catalog, record))
    for entry in entries:
        for record in entry.resources.values():
            resources[record.id] = record
    return tuple(sorted(resources.values(), key=lambda record: str(record.id)))


def acquire_route_resources(
    policy: CatalogResourcePolicy,
    resolved: ResolvedFormula | None,
    entries: Sequence[_RouteEntry],
    extensions: Sequence[ResolvedExtensions],
) -> tuple[Remediation, ...]:
    """Fetch a selected route's resources for an authorized on-demand run.

    An ``OFFLINE`` policy performs no fetch. An ``ON_DEMAND`` policy explicitly
    fetches the resources of the selected route closure into the policy's
    verified store, converting retrieval failures to route remediation.
    Preparation and preflight remain offline and run afterwards.
    """
    if policy.fetch_mode is not FetchMode.ON_DEMAND:
        return ()
    catalog = policy.catalog
    resources = _route_resources(catalog, resolved, entries, extensions)
    try:
        catalog.fetch(
            [record.id for record in resources],
            policy.store,
            policy,
        )
    except _ACQUISITION_ERRORS as error:
        label = "formula" if resolved is not None else "route"
        return (Remediation(f"selected {label} resource acquisition failed: {error}"),)
    return ()


def _profile_resources(catalog, profile: ProfileRecord) -> tuple[ResourceRecord, ...]:
    from pyxsd.catalog.records import SchemaRecord

    resources = []
    for record in _profile_dependencies(catalog, profile):
        if isinstance(record, SchemaRecord):
            resources.append(cast(ResourceRecord, _target(catalog, record.resource)))
    return tuple(resources)


def _profile_dependencies(catalog, profile: ProfileRecord):
    from pyxsd.catalog.formulas import _profile_dependencies as dependencies

    yield from dependencies(catalog, profile)


def _prepare_route(
    entries: Sequence[_RouteEntry],
    providers: ProviderRegistry,
    policy: CatalogResourcePolicy,
    *,
    formula: ResolvedFormula | None,
    extensions: Sequence[ResolvedExtensions] = (),
    trusted: bool = True,
    refresh: bool = False,
) -> _FormulaSetup:
    catalog = policy.catalog
    inspection = _RouteInspection(policy)
    remediate: list[Remediation] = []
    only_trusted = True
    if formula is not None:
        requirements = list(formula.requirements.values())
        requirements.extend(_extension_requirements(catalog, tuple(extensions)))
        blocked, needs_trusted = inspection.requirements(
            requirements, formula.formula.id, trusted=trusted
        )
        remediate.extend(blocked)
        if blocked:
            only_trusted &= needs_trusted
        resources = list(formula.resources.values())
        if formula.profile is not None:
            resources.extend(_profile_resources(catalog, formula.profile))
        resources.extend(
            record
            for record in _extension_dependencies(catalog, tuple(extensions))
            if isinstance(record, ResourceRecord)
        )
        resource_failures = inspection.resources(resources)
        if resource_failures:
            remediate.extend(resource_failures)
            only_trusted = False
    step_resources: list[ResourceRecord] = []
    for entry in entries:
        step_resources.extend(entry.resources.values())
    geometry = {record.id: record for record in step_resources}
    resource_failures = inspection.resources(list(geometry.values()))
    if resource_failures:
        only_trusted = False
        remediate.extend(resource_failures)
    # A denied or corrupt input also blocks a trusted executor. Return it
    # without requesting another process or running an adapter probe.
    if remediate and not only_trusted:
        return _FormulaSetup(
            (),
            (),
            tuple(dict.fromkeys(remediate)),
            extensions=tuple(extensions),
        )

    probes: dict[CatalogId, ProviderProbe] = {}
    snapshots: list[_ProviderSnapshot | None] = []
    for entry in entries:
        record = entry.record
        provider = cast(ProviderRecord, _target(catalog, record.provider))
        try:
            probe, context, adapter = providers._execution_snapshot(
                provider, record.capability, refresh=refresh and provider.id not in probes
            )
        except CatalogError as error:
            if formula is not None:
                remediate.append(Remediation(f"{provider.id}: {error}"))
                only_trusted = False
            snapshots.append(None)
            continue
        probes[provider.id] = probe
        if adapter is None:
            if formula is not None:
                only_trusted &= (
                    not trusted and probe.details.get("reason") == "entry-point-not-installed"
                )
                remediate.append(
                    probe.remediation
                    or Remediation(
                        f"Provider {provider.id} does not provide {record.capability!r}."
                    )
                )
            snapshots.append(None)
            continue
        snapshots.append((probe, context, adapter))

    transports: list[str] = []
    for entry, snapshot in zip(entries, snapshots, strict=True):
        owner = formula.formula.id if formula is not None else entry.record.id
        transport, failures, mode_needs_trusted = _select_transport(
            entry.record,
            (snapshot,) if snapshot is not None else (),
            inspection,
            owner=owner,
            trusted=trusted,
        )
        transports.append(transport)
        if failures:
            remediate.extend(failures)
            only_trusted &= mode_needs_trusted
    if remediate:
        return _FormulaSetup(
            (),
            tuple(probes.values()),
            tuple(dict.fromkeys(remediate)),
            requires_trusted=only_trusted,
            extensions=tuple(extensions),
        )
    steps: list[_PreparedStep] = []
    named: set[tuple[str, CatalogId]] = set()
    if formula is not None:
        named.update((name, record.id) for name, record in formula.resources.items())
    for entry, snapshot, transport in zip(entries, snapshots, transports, strict=True):
        named.update((name, record.id) for name, record in entry.resources.items())
        verified = {name: inspection.views[record.id] for name, record in entry.resources.items()}
        steps.append(_PreparedStep(snapshot, transport, verified))
    evidence = tuple(
        sorted((name, str(identity), inspection.views[identity].digest) for name, identity in named)
    )
    effective = transports[0] if transports and len(set(transports)) == 1 else None
    return _FormulaSetup(
        tuple(steps),
        tuple(probes.values()),
        (),
        effective,
        inspection.policy,
        evidence,
        extensions=tuple(extensions),
    )
