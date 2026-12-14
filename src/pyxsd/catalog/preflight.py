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
from dataclasses import dataclass
from importlib.machinery import ModuleSpec, PathFinder
from typing import TYPE_CHECKING, Literal, NamedTuple, TypeVar, cast

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from pyxsd.catalog.bundles import _bundle_codec_status
from pyxsd.catalog.errors import (
    CatalogIdentityError,
    ProviderProbeError,
    ResourceUnavailable,
    ResourceVerificationError,
)
from pyxsd.catalog.formulas import (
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
from pyxsd.resource_policy import ResourcePolicyError

if TYPE_CHECKING:
    from pyxsd.catalog.formulas import ResolvedFormula
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.settings import CatalogSettings
    from pyxsd.pipeline.errors import Remediation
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


@dataclass(frozen=True, slots=True)
class _ProviderEvidence:
    report: SetupProvider
    details: Mapping[str, str]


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
    transport: str
    requirements: frozenset[_CandidateKey]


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

    def describe(self, formula: str | CatalogRef | CatalogId | FormulaRecord) -> SetupReport:
        """Return formula requirements, providers, and modes as declared.

        This reads no resource, resolves no executable, and runs no probe.
        Formula reference and definition errors propagate from
        :func:`~pyxsd.catalog.resolve_formula`.
        """
        return self._report(resolve_formula(self._catalog, formula), describe=True)

    def check(
        self,
        formula: str | CatalogRef | CatalogId | FormulaRecord,
        *,
        implementation: str | CatalogRef | CatalogId | ImplementationRecord | None = None,
        transport: Literal["in-process", "cli", "runner", "http"] | None = None,
    ) -> SetupReport:
        """Check local setup for the selected implementation and transport.

        A selected implementation includes its nested implementations. The
        transport selects reported modes; their nested requirements still
        apply. No fetch, installation, or provider transform runs.

        :raises ValueError: The implementation is outside the formula, or no
            mode in scope declares the selected transport.
        """
        return self._report(
            resolve_formula(self._catalog, formula),
            describe=False,
            implementation=implementation,
            transport=transport,
        )

    def _report(
        self,
        resolved: ResolvedFormula,
        *,
        describe: bool,
        implementation: _ImplementationInput | None = None,
        transport: _Transport | None = None,
    ) -> SetupReport:
        catalog = self._catalog
        selected = _scope(catalog, resolved, implementation)
        declarations: dict[_CandidateKey, RequirementRecord] = {}
        provider_records: dict[CatalogId, ProviderRecord] = {}
        reachable: dict[CatalogId, set[CatalogId]] = {}
        dependencies: dict[CatalogId, set[_CandidateKey]] = {}
        uses_providers: dict[_CandidateKey, set[CatalogId]] = {}
        modes: list[_ModeSelection] = []

        shared: set[_CandidateKey] = set()
        formula = resolved.formula
        for ref in formula.requirements:
            record = _requirement(catalog, ref)
            key = _CandidateKey(None, None, str(record.id), formula.id)
            declarations[key] = resolved.requirements[key.requirement]
            shared.add(key)

        # The resolver orders nodes children first, so each parent can reuse
        # its children's requirements and providers without walking them again.
        for identity, node in resolved._nodes.items():
            if identity not in selected:
                continue
            providers = reachable[identity] = set()
            inherited = set(shared)
            for step in node.steps:
                if isinstance(step, TransformRecord):
                    provider = cast(ProviderRecord, _target(catalog, step.provider))
                    provider_records[provider.id] = provider
                    providers.add(provider.id)
                else:
                    providers.update(reachable[step.id])
                    inherited.update(dependencies[step.id])
            for ref in node.formula.requirements:
                record = _requirement(catalog, ref)
                key = _CandidateKey(None, None, str(record.id), node.formula.id)
                declarations.setdefault(key, record)
                inherited.add(key)
                uses_providers.setdefault(key, set()).update(providers)
            dependencies[identity] = inherited.copy()
            for mode, records in zip(
                node.implementation.modes, node.mode_requirements, strict=True
            ):
                direct: set[_CandidateKey] = set()
                for record in records:
                    key = _CandidateKey(
                        str(identity), mode.transport, str(record.id), node.formula.id
                    )
                    declarations[key] = resolved.requirements.get(key.requirement, record)
                    uses_providers[key] = providers
                    direct.add(key)
                dependencies[identity].update(direct)
                if transport is None or transport == mode.transport:
                    requirements = frozenset(inherited | direct)
                    modes.append(_ModeSelection(identity, mode.transport, requirements))
        if transport is not None and not modes:
            raise ValueError(f"no mode in scope declares transport {transport!r}")

        for key in shared:
            uses_providers[key] = set(provider_records)
        keys = (
            declarations.keys()
            if transport is None
            else shared.union(*(mode.requirements for mode in modes))
        )
        ordered_keys = sorted(keys, key=_CandidateKey.sort_key)
        outcomes = (
            {}
            if describe
            else {key: self._check_local(declarations[key], key.formula) for key in ordered_keys}
        )
        probes = {
            identity: self._probe(provider_records[identity], describe=describe)
            for identity in sorted(provider_records, key=str)
        }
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
        for selection in modes:
            state: _ModeState = "declared"
            if not describe:
                ready = all(
                    outcomes[key][0] == "available" for key in selection.requirements
                ) and all(
                    probes[identity].report.state == "available"
                    for identity in reachable[selection.implementation]
                )
                state = "available" if ready else "blocked"
            setup_modes.append(
                SetupMode(
                    str(selection.implementation),
                    selection.transport,
                    state,
                    tuple(sorted({key.requirement for key in selection.requirements})),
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

    def _probe(self, record: ProviderRecord, *, describe: bool) -> _ProviderEvidence:
        identity = str(record.id)
        if describe:
            return _ProviderEvidence(SetupProvider(identity, "declared", None, ()), {})
        if self._providers is None:
            return _ProviderEvidence(
                SetupProvider(identity, "unverified", "no provider registry", ()), {}
            )
        try:
            probe = self._providers.probe(record)
        except ProviderProbeError as error:
            instructions = tuple(dict.fromkeys(_remediation_instructions(error.remediation)))
            return _ProviderEvidence(
                SetupProvider(identity, "incompatible", str(error), instructions), {}
            )
        observed = " ".join(part for part in (probe.observed_name, probe.observed_version) if part)
        evidence_parts = [observed] if observed else []
        state: SetupState = "available"
        if not probe.available:
            state = "missing" if probe.details.get("reason") in _ABSENT else "incompatible"
            assert probe.remediation is not None  # ProviderProbe requires remediation on failure.
            evidence_parts.append(probe.remediation.summary)
            evidence_parts.extend(f"{key}: {value}" for key, value in sorted(probe.details.items()))
        instructions = tuple(dict.fromkeys(_remediation_instructions(probe.remediation)))
        return _ProviderEvidence(
            SetupProvider(identity, state, "; ".join(evidence_parts) or None, instructions),
            probe.details,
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
