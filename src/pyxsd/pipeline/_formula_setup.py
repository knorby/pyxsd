"""Preflight and provider preparation for one exact formula route."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from copy import copy
from dataclasses import dataclass
from hashlib import sha256
from typing import cast

from pyxsd.catalog.errors import CatalogError, ResourceVerificationError
from pyxsd.catalog.extension_resolution import ResolvedExtensions
from pyxsd.catalog.fetch import _resolve_record
from pyxsd.catalog.formulas import (
    ResolvedFormula,
    _closure,
    _extension_dependencies,
    _extension_requirements,
    _named_resources,
    _Node,
    _profile,
    _profile_dependencies,
    _requirement,
    _target,
    _transform_resources,
)
from pyxsd.catalog.ids import CatalogId
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.preflight import FormulaPreflight, _Outcome
from pyxsd.catalog.records import (
    CatalogRecord,
    ImplementationRecord,
    ProfileRecord,
    ProviderRecord,
    RequirementRecord,
    ResourceRecord,
    SchemaRecord,
    TransformRecord,
)
from pyxsd.catalog.registry import Catalog
from pyxsd.catalog.resources import ResolvedResource
from pyxsd.catalog.settings import FetchMode
from pyxsd.pipeline.errors import Remediation
from pyxsd.pipeline.providers import _ProviderSnapshot, _transport_failures
from pyxsd.providers.base import ProviderProbe
from pyxsd.providers.registry import ProviderRegistry
from pyxsd.remote import RemoteTransportError
from pyxsd.resource_policy import ResourcePolicyError

_RESOURCE_ERRORS = (CatalogError, ResourcePolicyError, OSError, TypeError)
_ACQUISITION_ERRORS = (*_RESOURCE_ERRORS, RemoteTransportError)
_FORMULA_ROUTE_PREFIX = "formula-route-"
_TRUSTED_REQUIREMENTS = frozenset({"executable", "native-library"})
_EXECUTABLE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")


def _formula_route_key(implementation: CatalogId) -> str:
    """Locate the implementation before reconstructing and checking the full route ID."""
    return f"{_FORMULA_ROUTE_PREFIX}{sha256(str(implementation).encode()).hexdigest()[:16]}-"


@dataclass(frozen=True, slots=True)
class _FormulaStep:
    record: TransformRecord
    owner: CatalogId
    resources: Mapping[str, ResourceRecord]


@dataclass(frozen=True, slots=True)
class _FormulaChain:
    resolved: ResolvedFormula
    root: ImplementationRecord
    steps: tuple[_FormulaStep, ...]
    owners: tuple[CatalogId, ...]
    after_input: frozenset[CatalogId]
    extensions: tuple[ResolvedExtensions, ...] = ()

    @property
    def selection(self) -> tuple[str, str]:
        return str(self.resolved.formula.id), str(self.root.id)

    def input_profile(self, catalog: Catalog) -> ProfileRecord | None:
        """Use the first declared profile that applies to the original input."""
        for identity in self.owners:
            if identity not in self.after_input:
                profile = _profile(catalog, self.resolved._nodes[identity].formula)
                if profile is not None:
                    return profile
        return None

    def identity(self) -> tuple:
        """Bind the declared owners and resolved resource pins, not probe state."""
        return (
            self.selection,
            tuple(
                (
                    str(step.owner),
                    tuple(
                        (
                            name,
                            str(record.id),
                            record.sha256,
                            record.archive_entry,
                            record.entry_sha256,
                        )
                        for name, record in sorted(step.resources.items())
                    ),
                )
                for step in self.steps
            ),
        )


def _expand_formula(
    catalog: Catalog, resolved: ResolvedFormula, root: ImplementationRecord, limit: int
) -> tuple[_FormulaChain | None, int]:
    steps: list[_FormulaStep] = []
    owners: dict[CatalogId, None] = {}
    after_input: set[CatalogId] = set()
    pending: list[tuple[CatalogRecord, CatalogId, Mapping[str, ResourceRecord]]] = [
        (root, root.id, resolved.resources)
    ]
    remaining = limit
    while pending:
        if remaining == 0:
            return None, 0
        remaining -= 1
        record, owner, resources = pending.pop()
        if isinstance(record, TransformRecord):
            steps.append(
                _FormulaStep(record, owner, _transform_resources(catalog, record, resources))
            )
        else:
            node = resolved._nodes[record.id]
            owners[record.id] = None
            if steps:
                after_input.add(record.id)
            scoped = {**resources, **_named_resources(catalog, node.formula)}
            pending.extend((child, record.id, scoped) for child in reversed(node.steps))
    return _FormulaChain(
        resolved, root, tuple(steps), tuple(owners), frozenset(after_input)
    ), remaining


@dataclass(frozen=True, slots=True)
class _PreparedStep:
    snapshot: _ProviderSnapshot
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


def _offline_policy(policy: CatalogResourcePolicy) -> CatalogResourcePolicy:
    if policy.fetch_mode is FetchMode.OFFLINE:
        return policy
    # Keep application overrides such as file URI handling.
    offline = copy(policy)
    object.__setattr__(offline, "fetch_mode", FetchMode.OFFLINE)
    return offline


def _acquire_formula_resources(
    chain: _FormulaChain, policy: CatalogResourcePolicy
) -> tuple[Remediation, ...]:
    """Fetch a selected formula's closure only for an authorized on-demand run.

    An ``OFFLINE`` policy performs no fetch. An ``ON_DEMAND`` policy explicitly
    fetches the resources of the selected implementation closure into the
    policy's verified store, converting retrieval failures to route
    remediation. Preparation and preflight remain offline and run afterwards.
    """
    if policy.fetch_mode is not FetchMode.ON_DEMAND:
        return ()
    catalog = policy.catalog
    resources = _closure(catalog, chain.resolved, chain.root, extensions=chain.extensions).resources
    try:
        catalog.fetch(
            [record.id for record in resources],
            policy.store,
            policy,
        )
    except _ACQUISITION_ERRORS as error:
        return (Remediation(f"selected formula resource acquisition failed: {error}"),)
    return ()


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


def _delegated_modes(
    nodes: Mapping[CatalogId, _Node], node: _Node
) -> tuple[tuple[str, tuple[RequirementRecord, ...]], ...]:
    """Declared modes of nested implementations, in declaration order.

    Each candidate carries its own mode requirements: a delegating
    parent's direct steps may only inherit a descendant transport whose
    requirements are actually available, never an unavailable one with
    an empty requirement set.
    """
    modes: list[tuple[str, tuple[RequirementRecord, ...]]] = []
    pending = [child for _, child in reversed(tuple(node.nested()))]
    while pending:
        child = pending.pop()
        child_node = nodes[child.id]
        modes.extend(
            zip(
                (mode.transport for mode in child.modes),
                child_node.mode_requirements,
                strict=True,
            )
        )
        pending.extend(implementation for _, implementation in reversed(tuple(child_node.nested())))
    return tuple(dict(modes).items())


def _mode(
    check: _RoutePreflight,
    node: _Node,
    snapshots: list[_ProviderSnapshot],
    *,
    has_steps: bool,
    trusted: bool,
    delegated: tuple[tuple[str, tuple[RequirementRecord, ...]], ...] = (),
) -> tuple[str | None, list[Remediation], bool]:
    failures: list[Remediation] = []
    needs_trusted = False
    # Compositions declare no modes of their own: parent records may not
    # restate a nested transport. Their direct transforms therefore use a
    # delegated nested transport their providers support (checked below),
    # while compositions without direct transforms delegate entirely.
    modes = tuple(zip(node.implementation.modes, node.mode_requirements, strict=True))
    choices: list[tuple[str, tuple[RequirementRecord, ...]]] = [
        (mode.transport, requirements) for mode, requirements in modes
    ]
    if not choices and has_steps:
        choices = list(delegated)
        if not choices:
            return (
                None,
                [
                    Remediation(
                        f"{node.implementation.id} has no declared transport for its transforms. "
                        "Declare a mode supported by the provider."
                    )
                ],
                False,
            )
    for transport, requirements in choices:
        blocked, requirements_need_trusted = check.requirements(
            requirements, node.formula.id, trusted=trusted
        )
        failures.extend(blocked)
        if blocked and not requirements_need_trusted:
            continue
        unsupported, check_errors = _transport_failures(snapshots, transport, check.policy)
        for provider_id, error in check_errors:
            failures.append(Remediation(f"{provider_id} could not check {transport}: {error}"))
        if unsupported:
            failures.append(
                Remediation(
                    f"{transport} is unavailable under the resource policy for "
                    f"{', '.join(unsupported)}. "
                    "Configure a provider that supports this transport under the current policy."
                )
            )
            continue
        if not trusted and transport != "in-process":
            failures.append(Remediation(f"{transport} requires trusted-local execution."))
            needs_trusted = True
        elif requirements_need_trusted:
            needs_trusted = True
        else:
            return transport, [], False
    return None, failures, needs_trusted


def _prepare_formula(
    chain: _FormulaChain,
    providers: ProviderRegistry,
    policy: CatalogResourcePolicy,
    *,
    trusted: bool,
    refresh: bool,
) -> _FormulaSetup:
    catalog = policy.catalog
    check = _RoutePreflight(policy)
    nodes = chain.resolved._nodes
    remediate: list[Remediation] = []
    only_trusted = True
    named: set[tuple[str, CatalogId]] = set()
    formulas = {nodes[identity].formula.id: nodes[identity].formula for identity in chain.owners}
    blocked, needs_trusted = check.requirements(
        _extension_requirements(catalog, chain.extensions),
        chain.resolved.formula.id,
        trusted=trusted,
    )
    remediate.extend(blocked)
    if blocked:
        only_trusted &= needs_trusted
    content = check.resources(
        record
        for record in _extension_dependencies(catalog, chain.extensions)
        if isinstance(record, ResourceRecord)
    )
    if content:
        remediate.extend(content)
        only_trusted = False
    for formula in formulas.values():
        requirements = [_requirement(catalog, ref) for ref in formula.requirements]
        blocked, needs_trusted = check.requirements(requirements, formula.id, trusted=trusted)
        remediate.extend(blocked)
        if blocked:
            only_trusted &= needs_trusted
        resources = _named_resources(catalog, formula)
        blocked = check.resources(resources.values())
        if blocked:
            only_trusted = False
            remediate.extend(blocked)
        named.update((name, record.id) for name, record in resources.items())
        profile = _profile(catalog, formula)
        if profile is not None:
            schemas = (
                cast(ResourceRecord, _target(catalog, record.resource))
                for record in _profile_dependencies(catalog, profile)
                if isinstance(record, SchemaRecord)
            )
            blocked = check.resources(schemas)
            if blocked:
                only_trusted = False
                remediate.extend(blocked)
    for step in chain.steps:
        blocked = check.resources(step.resources.values())
        if blocked:
            only_trusted = False
            remediate.extend(blocked)
        named.update((name, record.id) for name, record in step.resources.items())
    # A denied or corrupt input also blocks a trusted executor. Return it
    # without requesting another process or running an adapter probe.
    if remediate and not only_trusted:
        return _FormulaSetup((), (), tuple(dict.fromkeys(remediate)))

    probes: dict[CatalogId, ProviderProbe] = {}
    snapshots: list[_ProviderSnapshot] = []
    grouped: dict[CatalogId, list[_ProviderSnapshot]] = {identity: [] for identity in chain.owners}
    for step in chain.steps:
        record = step.record
        provider = cast(ProviderRecord, _target(catalog, record.provider))
        try:
            probe, context, adapter = providers._execution_snapshot(
                provider, record.capability, refresh=refresh and provider.id not in probes
            )
        except CatalogError as error:
            remediate.append(Remediation(f"{provider.id}: {error}"))
            only_trusted = False
            continue
        probes[provider.id] = probe
        if adapter is None:
            only_trusted &= (
                not trusted and probe.details.get("reason") == "entry-point-not-installed"
            )
            remediate.append(
                probe.remediation
                or Remediation(f"Provider {provider.id} does not provide {record.capability!r}.")
            )
            continue
        snapshot = (probe, context, adapter)
        snapshots.append(snapshot)
        grouped[step.owner].append(snapshot)

    modes: dict[CatalogId, str | None] = {}
    owners_with_steps = {step.owner for step in chain.steps}
    for identity, group in grouped.items():
        mode, failures, mode_needs_trusted = _mode(
            check,
            nodes[identity],
            group,
            has_steps=identity in owners_with_steps,
            trusted=trusted,
            delegated=_delegated_modes(nodes, nodes[identity]),
        )
        modes[identity] = mode
        if failures:
            remediate.extend(failures)
            only_trusted &= mode_needs_trusted
    if remediate:
        return _FormulaSetup(
            (),
            tuple(probes.values()),
            tuple(dict.fromkeys(remediate)),
            requires_trusted=only_trusted,
        )
    steps: list[_PreparedStep] = []
    for step, snapshot in zip(chain.steps, snapshots, strict=True):
        transport = modes[step.owner]
        assert transport is not None
        verified = {name: check.views[record.id] for name, record in step.resources.items()}
        steps.append(_PreparedStep(snapshot, transport, verified))
    effective = modes[chain.root.id] if grouped[chain.root.id] else None
    transports = {step.transport for step in steps}
    if effective is None and len(transports) == 1:
        (effective,) = transports
    named_ids = {identity for _, identity in named}
    named.update((str(identity), identity) for identity in check.views.keys() - named_ids)
    evidence = tuple(
        sorted((name, str(identity), check.views[identity].digest) for name, identity in named)
    )
    return _FormulaSetup(
        tuple(steps), tuple(probes.values()), (), effective, check.policy, evidence
    )
