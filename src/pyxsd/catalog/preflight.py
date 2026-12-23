"""Describe formula setup and check its availability in the executor environment."""

from __future__ import annotations

import ctypes.util
import importlib.metadata
import importlib.util
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib.machinery import ModuleSpec, PathFinder
from typing import TYPE_CHECKING, Literal, NamedTuple, TypeVar, cast

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from pyxsd.catalog.bundles import _bundle_codec_status
from pyxsd.catalog.errors import (
    CatalogError,
    CatalogIdentityError,
    ResourceUnavailable,
    ResourceVerificationError,
)
from pyxsd.catalog.formulas import (
    _extension_requirements,
    _formula_extensions,
    _named_resources,
    _profile,
    _profile_dependencies,
    _requirement,
    _target,
    _target_record,
    resolve_formula,
)
from pyxsd.catalog.ids import CatalogId, CatalogRef
from pyxsd.catalog.records import (
    _LAYERS,
    _TRANSPORTS,
    FormulaRecord,
    ImplementationRecord,
    ProviderRecord,
    RequirementRecord,
    ResourceRecord,
    SchemaRecord,
    TransformRecord,
)
from pyxsd.catalog.settings import FetchMode
from pyxsd.extension_policy import _PolicyInput
from pyxsd.resource_policy import ResourcePolicyError

if TYPE_CHECKING:
    from pyxsd.catalog.formulas import ResolvedFormula, _Node
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.settings import CatalogSettings
    from pyxsd.pipeline.errors import Remediation
    from pyxsd.pipeline.providers import ExecutableProviderAdapter
    from pyxsd.providers.base import ProviderContext, ProviderProbe
    from pyxsd.providers.registry import ProviderRegistry

__all__ = [
    "FormulaPreflight",
    "SetupCandidate",
    "SetupInstruction",
    "SetupMode",
    "SetupProvider",
    "SetupReport",
    "SetupState",
]

SetupState = Literal["declared", "available", "missing", "incompatible", "unverified"]
"""A declaration state or the outcome of checking one requirement or provider."""

_ModeState = Literal["declared", "available", "blocked"]
_Transport = Literal["in-process", "cli", "runner", "http"]
_ImplementationInput = str | CatalogRef | CatalogId | ImplementationRecord
_Outcome = tuple[SetupState, str]
_T = TypeVar("_T")

_MODE_STATES = ("declared", "available", "blocked")
_SETUP_STATES = ("declared", "available", "missing", "incompatible", "unverified")
_SEVERITY: Mapping[SetupState, int] = {
    "declared": 0,
    "available": 0,
    "unverified": 1,
    "missing": 2,
    "incompatible": 3,
}
_ABSENT = frozenset(
    {"entry-point-not-installed", "distribution-not-installed", "executable-not-found"}
)
_CHANNELS = {
    "darwin": ("brew", "macos", "manual"),
    "linux": ("apt", "dnf", "pacman", "conda", "linux", "manual"),
    "win32": ("winget", "choco", "scoop", "windows", "manual"),
}
_VERSION_TOKEN = re.compile(r"\d+(?:\.\d+)+")


def _validate_text(**fields: object) -> None:
    for name, value in fields.items():
        if not isinstance(value, str) or (name != "evidence" and not value.strip()):
            raise TypeError(
                f"{name} must be a string" + ("" if name == "evidence" else " that is not blank")
            )


def _validate_optional_text(**fields: object) -> None:
    _validate_text(**{name: value for name, value in fields.items() if value is not None})


def _validate_choice(name: str, value: str, choices: Iterable[str]) -> None:
    if not isinstance(value, str) or value not in choices:
        raise TypeError(f"{name} must be one of {', '.join(choices)}")


def _items(values: Iterable[_T], item_type: type[_T], name: str) -> tuple[_T, ...]:
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{name} must be a collection of {item_type.__name__}")
    copied = tuple(values)
    if not all(isinstance(item, item_type) for item in copied):
        raise TypeError(f"{name} must contain only {item_type.__name__}")
    return copied


@dataclass(frozen=True, slots=True)
class SetupInstruction:
    """Display-only setup guidance, optionally labeled by channel and linked.

    :raises TypeError: A text field is invalid.
    """

    channel: str | None
    command: str
    url: str | None = None

    def __post_init__(self) -> None:
        _validate_text(command=self.command)
        _validate_optional_text(channel=self.channel, url=self.url)


@dataclass(frozen=True, slots=True)
class SetupCandidate:
    """One requirement declaration and its setup evidence.

    Shared declarations have no implementation or transport. Instructions
    are copied into a tuple.

    :raises TypeError: A field has an invalid type or value.
    """

    requirement_id: str
    layer: str
    kind: str
    state: SetupState
    evidence: str | None
    instructions: tuple[SetupInstruction, ...]
    implementation_id: str | None = None
    transport: str | None = None

    def __post_init__(self) -> None:
        _validate_text(requirement_id=self.requirement_id)
        _validate_optional_text(evidence=self.evidence, implementation_id=self.implementation_id)
        _validate_choice("layer", self.layer, _LAYERS)
        _validate_choice("kind", self.kind, _LAYERS[self.layer])
        _validate_choice("state", self.state, _SETUP_STATES)
        if self.transport is not None:
            _validate_choice("transport", self.transport, _TRANSPORTS)
        object.__setattr__(
            self, "instructions", _items(self.instructions, SetupInstruction, "instructions")
        )


@dataclass(frozen=True, slots=True)
class SetupProvider:
    """One reachable provider's state, runtime evidence, and display-only guidance.

    :raises TypeError: A field has an invalid type or value.
    """

    provider_id: str
    state: SetupState
    evidence: str | None
    instructions: tuple[SetupInstruction, ...]

    def __post_init__(self) -> None:
        _validate_text(provider_id=self.provider_id)
        _validate_choice("state", self.state, _SETUP_STATES)
        _validate_optional_text(evidence=self.evidence)
        object.__setattr__(
            self, "instructions", _items(self.instructions, SetupInstruction, "instructions")
        )


@dataclass(frozen=True, slots=True)
class SetupMode:
    """One declared mode and the requirement IDs its availability depends on.

    :raises TypeError: A field has an invalid type or value.
    """

    implementation_id: str
    transport: str
    state: Literal["declared", "available", "blocked"]
    requirement_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _validate_text(implementation_id=self.implementation_id)
        _validate_choice("transport", self.transport, _TRANSPORTS)
        _validate_choice("state", self.state, _MODE_STATES)
        ids = _items(self.requirement_ids, str, "requirement_ids")
        for identity in ids:
            _validate_text(requirement_id=identity)
        object.__setattr__(self, "requirement_ids", ids)


@dataclass(frozen=True, slots=True)
class SetupReport:
    """Immutable setup data, sorted by declaration, provider ID, and mode.

    Candidates sort by implementation ID, transport, and requirement ID.
    Modes sort by implementation ID and transport.

    :raises TypeError: A field has an invalid type or value.
    """

    formula: str
    profile: str | None
    platform: str
    candidates: tuple[SetupCandidate, ...]
    providers: tuple[SetupProvider, ...]
    modes: tuple[SetupMode, ...]

    def __post_init__(self) -> None:
        _validate_text(formula=self.formula, platform=self.platform)
        _validate_optional_text(profile=self.profile)
        candidates = _items(self.candidates, SetupCandidate, "candidates")
        providers = _items(self.providers, SetupProvider, "providers")
        modes = _items(self.modes, SetupMode, "modes")
        object.__setattr__(self, "candidates", tuple(sorted(candidates, key=_candidate_sort_key)))
        object.__setattr__(
            self, "providers", tuple(sorted(providers, key=lambda item: item.provider_id))
        )
        object.__setattr__(
            self,
            "modes",
            tuple(sorted(modes, key=lambda item: (item.implementation_id, item.transport))),
        )


def _candidate_sort_key(item: SetupCandidate) -> tuple[str, str, str]:
    return item.implementation_id or "", item.transport or "", item.requirement_id


def _platform(value: str) -> str:
    if value.startswith("linux"):
        return "linux"
    return value


def _version_status(observed: str, required: str, evidence: str) -> _Outcome:
    try:
        matches = SpecifierSet(required).contains(Version(observed))
    except (InvalidSpecifier, InvalidVersion) as error:
        return "incompatible", f"{evidence}: {error}"
    if not matches:
        return "incompatible", f"{evidence} does not satisfy {required}"
    return "available", evidence


def _runner_spec(name: str) -> ModuleSpec | None:
    # util.find_spec imports a dotted name's parents. Follow their specs'
    # search locations instead, so no package or runner code executes.
    parts = name.split(".")
    spec = importlib.util.find_spec(parts[0])
    for end in range(2, len(parts) + 1):
        if spec is None or spec.submodule_search_locations is None:
            return None
        spec = PathFinder.find_spec(".".join(parts[:end]), spec.submodule_search_locations)
    return spec


def _python_metadata(requirement: RequirementRecord) -> _Outcome:
    requires = cast(Mapping[str, str], requirement.requires)
    distribution = requires["distribution"]
    runner = requirement.kind == "runner"
    protocol = f" (protocol {requires['protocol']})" if runner else ""
    try:
        installed = importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return "missing", f"distribution {distribution} is not installed{protocol}"
    except Exception as error:
        return "incompatible", f"{distribution}{protocol}: {error}"
    if not isinstance(installed, str) or not installed.strip():
        return "incompatible", f"{distribution}{protocol}: invalid installed version metadata"
    evidence = f"{distribution} {installed}{protocol}"
    if runner:
        module = requires["module"]
        try:
            spec = _runner_spec(module)
        except Exception as error:
            return "incompatible", f"{module}{protocol}: {error}"
        if spec is None:
            return "missing", f"runner module {module} was not found{protocol}"
        return "available", f"{evidence}; found {module}"
    required = requires.get("version")
    if required is not None:
        return _version_status(installed, required, evidence)
    return "available", evidence


def _remediation_instructions(remediation: Remediation | None) -> tuple[SetupInstruction, ...]:
    if remediation is None:
        return ()
    return (
        SetupInstruction(None, remediation.summary),
        *(SetupInstruction(None, f"Configure {key}") for key in remediation.configuration_keys),
        *(SetupInstruction(None, link, link) for link in remediation.documentation_links),
        *(SetupInstruction(None, f"Alternative: {item}") for item in remediation.alternatives),
    )


_TransportRuntime = tuple["ProviderProbe", "ProviderContext", "ExecutableProviderAdapter | None"]


@dataclass(frozen=True, slots=True)
class _ProviderEvidence:
    report: SetupProvider
    details: Mapping[str, str]
    snapshots: Mapping[str, _TransportRuntime] = field(default_factory=dict)


class _CandidateKey(NamedTuple):
    implementation: str | None
    transport: str | None
    requirement: str
    formula: CatalogId

    def sort_key(self) -> tuple[str, str, str, str]:
        return self.implementation or "", self.transport or "", self.requirement, str(self.formula)


@dataclass(frozen=True, slots=True)
class _ModeSelection:
    implementation: CatalogId
    index: int
    transport: str
    direct: frozenset[_CandidateKey]


def _scope(
    catalog: Catalog, resolved: ResolvedFormula, implementation: _ImplementationInput | None
) -> set[CatalogId]:
    if implementation is None:
        return set(resolved._nodes)
    try:
        record = (
            catalog.get(implementation.id)
            if isinstance(implementation, ImplementationRecord)
            else catalog.resolve(implementation)
        )
    except (CatalogIdentityError, KeyError) as error:
        raise ValueError(f"unknown implementation {implementation}") from error
    if not isinstance(record, ImplementationRecord) or record.id not in resolved._nodes:
        raise ValueError(
            f"implementation {implementation} is outside formula {resolved.formula.id}"
        )
    if isinstance(implementation, ImplementationRecord) and implementation is not record:
        raise ValueError(f"implementation {implementation.id} is not the catalog's record")
    selected = {record.id}
    for identity in reversed(tuple(resolved._nodes)):
        if identity in selected:
            selected.update(child.id for _, child in resolved._nodes[identity].nested())
    return selected


class FormulaPreflight:
    """Inspect setup for the formulas in a catalog without running a conversion.

    Checking uses the supplied store and, for remote resources, an offline
    policy. A supplied provider registry retains its own probe context.
    Executable lookup uses explicit paths first, then configured provider
    paths and the executor's ``PATH``, unless ``search_paths`` is supplied.

    :raises TypeError: The timeout is not a number.
    :raises ValueError: The timeout is not positive and finite.
    """

    def __init__(
        self,
        catalog: Catalog,
        store: VerifiedResourceStore,
        *,
        providers: ProviderRegistry | None = None,
        settings: CatalogSettings | None = None,
        policy: CatalogResourcePolicy | None = None,
        platform: str | None = None,
        environment: Mapping[str, str] | None = None,
        executable_paths: Mapping[str, str] | None = None,
        search_paths: tuple[str, ...] | None = None,
        probe_timeout: float = 10.0,
    ) -> None:
        if isinstance(probe_timeout, bool) or not isinstance(probe_timeout, (int, float)):
            raise TypeError("probe_timeout must be a number")
        if not math.isfinite(probe_timeout) or probe_timeout <= 0:
            raise ValueError("probe_timeout must be finite and positive")
        self._catalog = catalog
        self._store = store
        self._providers = providers
        self._settings = catalog.settings if settings is None else settings
        self._policy = policy
        self._platform = _platform(sys.platform if platform is None else platform)
        self._environment = os.environ if environment is None else dict(environment)
        self._executable_paths = dict(executable_paths or {})
        self._search_paths = search_paths
        self._probe_timeout = probe_timeout

    def describe(
        self,
        formula: str | CatalogRef | CatalogId | FormulaRecord,
        *,
        extension_policy: _PolicyInput = None,
    ) -> SetupReport:
        """Return formula requirements, providers, and modes as declared.

        This reads no resource, resolves no executable, and runs no probe.
        Formula reference and definition errors propagate from
        :func:`~pyxsd.catalog.resolve_formula`.
        """
        return self._report(
            resolve_formula(self._catalog, formula),
            describe=True,
            extension_policy=extension_policy,
        )

    def check(
        self,
        formula: str | CatalogRef | CatalogId | FormulaRecord,
        *,
        implementation: str | CatalogRef | CatalogId | ImplementationRecord | None = None,
        transport: Literal["in-process", "cli", "runner", "http"] | None = None,
        extension_policy: _PolicyInput = None,
    ) -> SetupReport:
        """Check local setup for the selected implementation and transport.

        A selected implementation includes its nested implementations. The
        transport selects reported modes; their nested requirements still
        apply. ``extension_policy`` selects the extension requirements to
        assess along with the formula requirements. No fetch, installation,
        supplier or provider transform runs.

        :raises ValueError: The implementation is outside the formula, or no
            mode in scope declares the selected transport.
        """
        return self._report(
            resolve_formula(self._catalog, formula),
            describe=False,
            implementation=implementation,
            transport=transport,
            extension_policy=extension_policy,
        )

    def _report(
        self,
        resolved: ResolvedFormula,
        *,
        describe: bool,
        implementation: _ImplementationInput | None = None,
        transport: _Transport | None = None,
        extension_policy: _PolicyInput = None,
    ) -> SetupReport:
        catalog = self._catalog
        selected = _scope(catalog, resolved, implementation)
        if (
            implementation is None
            and resolved.implementations
            and (catalog.extension_index.selections or extension_policy is not None)
        ):
            alternatives = [
                root
                for root in resolved.implementations
                if transport is None
                or any(
                    mode.transport == transport
                    for identity in _scope(catalog, resolved, root)
                    for mode in resolved._nodes[identity].implementation.modes
                )
            ]
            if alternatives and any(
                _formula_extensions(catalog, resolved, root, extension_policy)
                for root in alternatives
            ):
                reports = [
                    self._report(
                        resolved,
                        describe=describe,
                        implementation=root,
                        transport=transport,
                        extension_policy=extension_policy,
                    )
                    for root in alternatives
                ]
                return SetupReport(
                    str(resolved.formula.id),
                    None if resolved.profile is None else str(resolved.profile.id),
                    self._platform,
                    tuple(dict.fromkeys(item for report in reports for item in report.candidates)),
                    tuple(dict.fromkeys(item for report in reports for item in report.providers)),
                    tuple(dict.fromkeys(item for report in reports for item in report.modes)),
                )
        declarations: dict[_CandidateKey, RequirementRecord] = {}
        provider_records: dict[CatalogId, ProviderRecord] = {}
        provider_capabilities: dict[CatalogId, set[str]] = {}
        children: dict[CatalogId, tuple[CatalogId, ...]] = {}
        direct_steps: dict[CatalogId, tuple[tuple[CatalogId, str], ...]] = {}
        formula_keys: dict[CatalogId, frozenset[_CandidateKey]] = {}
        modes_by_implementation: dict[CatalogId, list[_ModeSelection]] = {}
        ordered_nodes: list[tuple[CatalogId, _Node]] = []
        shared: set[_CandidateKey] = set()
        formula = resolved.formula
        for ref in formula.requirements:
            record = _requirement(catalog, ref)
            key = _CandidateKey(None, None, str(record.id), formula.id)
            declarations[key] = resolved.requirements[key.requirement]
            shared.add(key)
        root = (
            None
            if implementation is None
            else (
                implementation
                if isinstance(implementation, ImplementationRecord)
                else cast(ImplementationRecord, catalog.resolve(implementation))
            )
        )
        extensions = _formula_extensions(catalog, resolved, root, extension_policy)
        for record in _extension_requirements(catalog, extensions):
            key = _CandidateKey(
                None if root is None else str(root.id), None, str(record.id), formula.id
            )
            declarations[key] = record
            shared.add(key)

        # The resolver orders nodes children first so the declaration graph is
        # complete before any mode or provider comparison.
        for identity, node in resolved._nodes.items():
            if identity not in selected:
                continue
            ordered_nodes.append((identity, node))
            direct: list[tuple[CatalogId, str]] = []
            nested: list[CatalogId] = []
            for step in node.steps:
                if isinstance(step, TransformRecord):
                    provider = cast(ProviderRecord, _target(catalog, step.provider))
                    provider_records[provider.id] = provider
                    provider_capabilities.setdefault(provider.id, set()).add(step.capability)
                    direct.append((provider.id, step.capability))
                else:
                    nested.append(step.id)
            direct_steps[identity] = tuple(direct)
            children[identity] = tuple(nested)
            node_formula_keys: set[_CandidateKey] = set()
            for ref in node.formula.requirements:
                record = _requirement(catalog, ref)
                key = _CandidateKey(None, None, str(record.id), node.formula.id)
                declarations.setdefault(key, record)
                node_formula_keys.add(key)
            formula_keys[identity] = frozenset(node_formula_keys)
            selections: list[_ModeSelection] = []
            for mode_index, (mode, records) in enumerate(
                zip(node.implementation.modes, node.mode_requirements, strict=True)
            ):
                direct_keys: set[_CandidateKey] = set()
                for record in records:
                    key = _CandidateKey(
                        str(identity), mode.transport, str(record.id), node.formula.id
                    )
                    declarations[key] = resolved.requirements.get(key.requirement, record)
                    direct_keys.add(key)
                selections.append(
                    _ModeSelection(identity, mode_index, mode.transport, frozenset(direct_keys))
                )
            modes_by_implementation[identity] = selections

        mode_infos = {
            identity: tuple(selections) for identity, selections in modes_by_implementation.items()
        }
        reported_modes = [
            selection
            for identity, _ in ordered_nodes
            for selection in mode_infos[identity]
            if transport is None or selection.transport == transport
        ]
        if transport is not None and not reported_modes:
            raise ValueError(f"no mode in scope declares transport {transport!r}")

        declared_inherited: dict[CatalogId, frozenset[_CandidateKey]] = {}
        subtree_shared: dict[CatalogId, frozenset[_CandidateKey]] = {}
        reachable: dict[CatalogId, frozenset[CatalogId]] = {}
        for identity, _node in ordered_nodes:
            inherited = set(shared) | set(formula_keys[identity])
            subtree = set(formula_keys[identity])
            providers = {provider_id for provider_id, _ in direct_steps[identity]}
            for child in children[identity]:
                inherited.update(declared_inherited[child])
                for child_mode in mode_infos[child]:
                    inherited.update(child_mode.direct)
                subtree.update(subtree_shared[child])
                providers.update(reachable[child])
            declared_inherited[identity] = frozenset(inherited)
            subtree_shared[identity] = frozenset(subtree)
            reachable[identity] = frozenset(providers)

        reported_ids = {selection.implementation for selection in reported_modes}
        needed_nodes = set(selected) if transport is None else set(reported_ids)
        if transport is not None:
            for identity, _ in reversed(ordered_nodes):
                if identity in needed_nodes:
                    needed_nodes.update(children[identity])
        needed_providers = set().union(*(reachable[identity] for identity in needed_nodes))
        probes = {
            identity: self._probe(
                provider_records[identity],
                describe=describe,
                capabilities=provider_capabilities[identity],
            )
            for identity in sorted(needed_providers, key=str)
        }
        uses_providers: dict[_CandidateKey, set[CatalogId]] = {}
        for identity, _node in ordered_nodes:
            for key in formula_keys[identity]:
                uses_providers.setdefault(key, set()).update(reachable[identity])
            for selection in mode_infos[identity]:
                for key in selection.direct:
                    uses_providers[key] = set(reachable[identity])
        for key in shared:
            uses_providers[key] = set(provider_records)

        mode_ready: dict[tuple[CatalogId, int], bool] = {}
        mode_bases: dict[CatalogId, frozenset[_CandidateKey]] = {}
        mode_keys: dict[tuple[CatalogId, int], frozenset[_CandidateKey]] = {}
        keys_for_report: Iterable[_CandidateKey]
        provider_notes: dict[str, list[str]] = {}
        if describe:
            outcomes: Mapping[_CandidateKey, _Outcome] = {}
            ordered_keys = sorted(declarations, key=_CandidateKey.sort_key)
        else:
            outcome_cache: dict[_CandidateKey, _Outcome] = {}

            def outcome(key: _CandidateKey) -> _Outcome:
                if key not in outcome_cache:
                    outcome_cache[key] = self._check_local(declarations[key], key.formula)
                return outcome_cache[key]

            def available(keys: Iterable[_CandidateKey]) -> bool:
                return all(outcome(key)[0] == "available" for key in keys)

            def transport_ok(identity: CatalogId, mode_transport: str) -> bool:
                from pyxsd.pipeline.providers import _transport_failures

                snapshots: list[_TransportRuntime] = []
                for provider_id, capability in direct_steps[identity]:
                    runtime = probes[provider_id].snapshots.get(capability)
                    if runtime is None:
                        return False
                    probe, context, adapter = runtime
                    if not probe.available or adapter is None:
                        return False
                    snapshots.append((probe, context, adapter))
                if not snapshots:
                    return True
                unsupported, errors = _transport_failures(snapshots, mode_transport, self._policy)
                for checked_id, error in errors:
                    provider_notes.setdefault(checked_id, []).append(
                        f"{checked_id} could not check {mode_transport}: {error}"
                    )
                if unsupported:
                    message = (
                        f"{mode_transport} is unavailable under the resource policy for "
                        f"{', '.join(unsupported)}. Configure a provider that supports this "
                        "transport under the current policy."
                    )
                    for unsupported_id in unsupported:
                        provider_notes.setdefault(unsupported_id, []).append(message)
                return not unsupported and not errors

            selected_modes: dict[CatalogId, int | None] = {}
            selected_delegated: dict[CatalogId, frozenset[_CandidateKey] | None] = {}
            delegated_options: dict[
                CatalogId, tuple[tuple[str, frozenset[_CandidateKey]], ...]
            ] = {}
            node_usable: dict[CatalogId, bool] = {}
            for identity, _node in ordered_nodes:
                if identity not in needed_nodes:
                    continue
                shared_ok = available(shared) and available(subtree_shared[identity])
                children_ok = all(node_usable[child] for child in children[identity])
                infos = mode_infos[identity]
                assessed = (
                    tuple(selection for selection in infos if selection.transport == transport)
                    if transport is not None and identity in reported_ids
                    else infos
                )
                for selection in assessed:
                    mode_ready[(identity, selection.index)] = (
                        shared_ok
                        and available(selection.direct)
                        and transport_ok(identity, selection.transport)
                        and children_ok
                    )
                if infos:
                    index = next(
                        (
                            selection.index
                            for selection in assessed
                            if mode_ready[(identity, selection.index)]
                        ),
                        None,
                    )
                    selected_modes[identity] = index
                    node_usable[identity] = index is not None
                elif not direct_steps[identity]:
                    node_usable[identity] = shared_ok and children_ok
                else:
                    options: dict[str, frozenset[_CandidateKey]] = {}
                    pending = list(reversed(children[identity]))
                    while pending:
                        child = pending.pop()
                        for child_selection in mode_infos[child]:
                            options.setdefault(child_selection.transport, child_selection.direct)
                        pending.extend(reversed(children[child]))
                    delegated_options[identity] = tuple(options.items())
                    chosen: frozenset[_CandidateKey] | None = None
                    for option_transport, option_keys in delegated_options[identity]:
                        if available(option_keys) and transport_ok(identity, option_transport):
                            chosen = option_keys
                            break
                    selected_delegated[identity] = chosen
                    node_usable[identity] = shared_ok and children_ok and chosen is not None

            node_keys: dict[CatalogId, frozenset[_CandidateKey]] = {}
            for identity, _node in ordered_nodes:
                if identity not in needed_nodes:
                    continue
                base = set(shared) | set(formula_keys[identity])
                for child in children[identity]:
                    base.update(node_keys[child])
                mode_bases[identity] = frozenset(base)
                infos = mode_infos[identity]
                if infos:
                    selected_index = selected_modes[identity]
                    keys = set(base)
                    if selected_index is None:
                        for selection in infos:
                            keys.update(selection.direct)
                    else:
                        keys.update(infos[selected_index].direct)
                elif direct_steps[identity]:
                    keys = set(base)
                    chosen = selected_delegated.get(identity)
                    if chosen is not None:
                        keys.update(chosen)
                    else:
                        for _, option_keys in delegated_options[identity]:
                            keys.update(option_keys)
                else:
                    keys = set(base)
                node_keys[identity] = frozenset(keys)
            for identity, infos in mode_infos.items():
                if identity not in mode_bases:
                    continue
                for selection in infos:
                    mode_keys[(identity, selection.index)] = mode_bases[identity] | selection.direct
            if transport is None:
                keys_for_report = declarations.keys()
            else:
                explicit = set(shared)
                for selection in reported_modes:
                    explicit.update(mode_keys[(selection.implementation, selection.index)])
                keys_for_report = explicit
            ordered_keys = sorted(keys_for_report, key=_CandidateKey.sort_key)
            outcomes = {key: outcome(key) for key in ordered_keys}

        if provider_notes:
            provider_ids = {str(identity): identity for identity in probes}
            for provider_id, notes in provider_notes.items():
                identity = provider_ids[provider_id]
                evidence = probes[identity]
                report = evidence.report
                unique_notes = tuple(dict.fromkeys(notes))
                evidence_text = "; ".join(filter(None, (report.evidence, *unique_notes))) or None
                instructions = tuple(
                    dict.fromkeys(
                        (
                            *report.instructions,
                            *(SetupInstruction(None, note) for note in unique_notes),
                        )
                    )
                )
                probes[identity] = _ProviderEvidence(
                    SetupProvider(
                        report.provider_id,
                        report.state,
                        evidence_text,
                        instructions,
                    ),
                    evidence.details,
                    evidence.snapshots,
                )

        candidates = tuple(
            dict.fromkeys(
                self._candidate(
                    key,
                    declarations[key],
                    outcomes.get(key),
                    (
                        (provider_records[identity], probe)
                        for identity, probe in probes.items()
                        if identity in uses_providers[key]
                    ),
                )
                for key in ordered_keys
            )
        )
        setup_modes: list[SetupMode] = []
        for selection in reported_modes:
            if describe:
                state: _ModeState = "declared"
                requirement_keys = declared_inherited[selection.implementation] | selection.direct
            else:
                state = (
                    "available"
                    if mode_ready[(selection.implementation, selection.index)]
                    else "blocked"
                )
                requirement_keys = mode_keys[(selection.implementation, selection.index)]
            setup_modes.append(
                SetupMode(
                    str(selection.implementation),
                    selection.transport,
                    state,
                    tuple(sorted({key.requirement for key in requirement_keys})),
                )
            )
        profile = resolved.profile
        return SetupReport(
            str(resolved.formula.id),
            None if profile is None else str(profile.id),
            self._platform,
            candidates,
            tuple(probe.report for probe in probes.values()),
            tuple(setup_modes),
        )

    def _candidate(
        self,
        key: _CandidateKey,
        record: RequirementRecord,
        outcome: _Outcome | None,
        probes: Iterable[tuple[ProviderRecord, _ProviderEvidence]],
    ) -> SetupCandidate:
        state: SetupState = "declared"
        evidence: str | None = None
        instructions = self._instructions(record)
        if outcome is not None:
            state, evidence = outcome
            requires = cast(Mapping[str, str], record.requires)
            for provider, probe in probes:
                report = probe.report
                if (
                    record.layer == "python"
                    and outcome[0] == "available"
                    and self._providers is not None
                ):
                    if canonicalize_name(provider.distribution) != canonicalize_name(
                        requires["distribution"]
                    ):
                        continue
                    state = max(state, report.state, key=_SEVERITY.__getitem__)
                    if report.evidence is not None:
                        evidence += f"; {report.provider_id}: {report.evidence}"
                    if report.state == "available" and probe.details:
                        evidence += "; " + "; ".join(
                            f"{key}: {value}" for key, value in sorted(probe.details.items())
                        )
                    instructions.extend(report.instructions)
                elif (
                    record.kind == "native-library"
                    and report.state == "incompatible"
                    and probe.details.get("library") == requires["library"]
                ):
                    state = "incompatible"
                    evidence = f"{report.provider_id}: {report.evidence}"
                    instructions.extend(report.instructions)
        return SetupCandidate(
            key.requirement,
            record.layer,
            record.kind,
            state,
            evidence,
            tuple(dict.fromkeys(instructions)),
            key.implementation,
            key.transport,
        )

    def _instructions(self, record: RequirementRecord) -> list[SetupInstruction]:
        setup = record.setup
        requires = cast(Mapping[str, str], record.requires)
        instructions = [SetupInstruction(None, cast(str, setup["summary"]))]
        if "uvx" in setup:
            instructions.append(SetupInstruction("uvx", cast(str, setup["uvx"])))
        package = cast("str | None", setup.get("package") or setup.get("project"))
        if "extra" in setup:
            extra = setup["extra"]
            package = f"{package or requires.get('distribution', '')}[{extra}]"
        if package is not None:
            instructions.append(SetupInstruction("pip", f'pip install "{package}"'))
        channels = cast(Mapping[str, str], setup.get("channels", {}))
        preferred = [
            channel for channel in _CHANNELS.get(self._platform, ()) if channel in channels
        ]
        for channel in preferred or sorted(channels):
            command = channels[channel]
            if channel == "manual" and command.startswith(("http://", "https://")):
                instructions.append(SetupInstruction(channel, f"Download from {command}", command))
            else:
                instructions.append(SetupInstruction(channel, command))
        if record.kind == "bundle":
            target = _target_record(self._catalog, record)
            instructions.extend(
                (
                    SetupInstruction(None, f"pyxsd catalog install {target.id}"),
                    SetupInstruction(None, "pyxsd catalog import <bundle.tar.zst>"),
                )
            )
        elif record.kind == "resource":
            target = _target_record(self._catalog, record)
            instructions.append(SetupInstruction(None, f"pyxsd catalog fetch {target.id}"))
        elif record.kind == "service":
            instructions.append(
                SetupInstruction(
                    None, f"Configure {requires['configuration_key']} (no network probe performed)"
                )
            )
        return instructions

    def _probe(
        self,
        record: ProviderRecord,
        *,
        describe: bool,
        capabilities: Iterable[str],
    ) -> _ProviderEvidence:
        identity = str(record.id)
        if describe:
            return _ProviderEvidence(SetupProvider(identity, "declared", None, ()), {})
        if self._providers is None:
            return _ProviderEvidence(
                SetupProvider(identity, "unverified", "no provider registry", ()), {}
            )
        snapshots: dict[str, _TransportRuntime] = {}
        observed_probes: list[ProviderProbe] = []
        try:
            for capability in sorted(capabilities):
                observed, context, adapter = self._providers._execution_snapshot(record, capability)
                snapshots[capability] = (observed, context, adapter)
                observed_probes.append(observed)
        except CatalogError as error:
            remediation = cast("Remediation | None", getattr(error, "remediation", None))
            instructions = tuple(dict.fromkeys(_remediation_instructions(remediation)))
            return _ProviderEvidence(
                SetupProvider(identity, "incompatible", str(error), instructions), {}
            )
        probe = observed_probes[0]
        observed_text = " ".join(
            part for part in (probe.observed_name, probe.observed_version) if part
        )
        evidence_parts = [observed_text] if observed_text else []
        missing_messages: list[str] = []
        missing_instructions: list[SetupInstruction] = []
        for capability, (observed, _context, adapter) in sorted(snapshots.items()):
            if observed.available and adapter is None:
                remediation = observed.remediation
                message = (
                    remediation.summary
                    if remediation is not None
                    else f"Provider {identity} does not provide {capability!r}."
                )
                missing_messages.append(message)
                missing_instructions.extend(_remediation_instructions(remediation))
                missing_instructions.append(SetupInstruction(None, message))
        state: SetupState = "available"
        if not probe.available:
            state = "missing" if probe.details.get("reason") in _ABSENT else "incompatible"
            assert probe.remediation is not None  # ProviderProbe requires remediation on failure.
            evidence_parts.append(probe.remediation.summary)
            evidence_parts.extend(f"{key}: {value}" for key, value in sorted(probe.details.items()))
        elif missing_messages:
            state = "incompatible"
            evidence_parts.extend(missing_messages)
        instructions = tuple(
            dict.fromkeys((*_remediation_instructions(probe.remediation), *missing_instructions))
        )
        return _ProviderEvidence(
            SetupProvider(identity, state, "; ".join(evidence_parts) or None, instructions),
            probe.details,
            snapshots,
        )

    def _check_local(self, record: RequirementRecord, formula: CatalogId) -> _Outcome:
        if record.layer == "python":
            return _python_metadata(record)
        if record.layer == "data":
            return self._data(record, formula)
        requires = cast(Mapping[str, str], record.requires)
        if record.kind == "executable":
            return self._executable(requires["executable"], requires.get("version"))
        if record.kind == "native-library":
            name = requires["library"]
            observed = ctypes.util.find_library(name)
            return (
                ("available", observed)
                if observed is not None
                else ("missing", f"{name} was not found")
            )
        key = requires["configuration_key"]
        if key not in self._environment:
            return "missing", f"{key} is not configured"
        return "available", "configured"

    def _executable(self, name: str, required: str | None) -> _Outcome:
        path = self._executable_paths.get(name)
        if path is None:
            search = self._search_paths
            if search is None:
                search = (
                    *self._settings.provider_paths,
                    *self._environment.get("PATH", "").split(os.pathsep),
                )
            path = shutil.which(name, path=os.pathsep.join(entry for entry in search if entry))
        if path is None:
            return "missing", f"{name} was not found"
        if required is None:
            if name in self._executable_paths and not (
                os.path.isfile(path) and os.access(path, os.X_OK)
            ):
                return "missing", f"{path} is not an executable file"
            return "available", path
        try:
            result = subprocess.run(
                [os.path.abspath(path), "--version"],
                shell=False,
                timeout=self._probe_timeout,
                capture_output=True,
                text=True,
                check=False,
                env=self._environment,
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
            return "incompatible", f"{path}: {error}"
        match = _VERSION_TOKEN.search(f"{result.stdout}\n{result.stderr}")
        if match is None:
            return "unverified", f"{path}: no version found in --version output"
        observed = match[0]
        return _version_status(observed, required, f"{path} ({observed})")

    def _data(self, requirement: RequirementRecord, owner: CatalogId) -> _Outcome:
        catalog = self._catalog
        target = _target_record(catalog, requirement)
        if isinstance(target, ResourceRecord):
            return self._resource(target)
        formula = cast(FormulaRecord, target)
        if formula.id == owner:
            return "unverified", f"bundle cycle: {formula.id} -> {formula.id}"
        codec_available, codec_evidence = _bundle_codec_status()
        if not codec_available:
            return "missing", codec_evidence
        resources = {record.id: record for record in _named_resources(catalog, formula).values()}
        profile = _profile(catalog, formula)
        if profile is not None:
            for record in _profile_dependencies(catalog, profile):
                if isinstance(record, SchemaRecord):
                    resource = cast(ResourceRecord, _target(catalog, record.resource))
                    resources[resource.id] = resource
        state: SetupState = "available"
        evidence = [f"bundle codec {codec_evidence}"]
        for identity in sorted(resources, key=str):
            item_state, detail = self._resource(resources[identity])
            state = max(state, item_state, key=_SEVERITY.__getitem__)
            evidence.append(f"{identity}: {item_state} ({detail})")
        return state, "; ".join(evidence)

    def _resource(self, record: ResourceRecord) -> _Outcome:
        if record.url is None:
            try:
                view = self._store.read_local(record, provenance=record.provenance)
                view.read_bytes()
            except OSError as error:
                return "missing", str(error)
            except ResourceVerificationError as error:
                return "incompatible", str(error)
            return "available", view.source
        if self._policy is None or self._policy.fetch_mode is not FetchMode.OFFLINE:
            return "unverified", "preflight never fetches; no offline resource policy was supplied"
        try:
            data = self._policy.read(str(record.id), base=None, purpose="schema")
        except ResourceUnavailable as error:
            return "missing", str(error)
        except ResourceVerificationError as error:
            return "incompatible", str(error)
        except (ResourcePolicyError, TypeError) as error:
            return "unverified", str(error)
        return "available", data.source_id
