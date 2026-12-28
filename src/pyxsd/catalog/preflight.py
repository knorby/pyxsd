"""Describe formula setup and check discovered route requirements locally."""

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
from dataclasses import dataclass, field, replace
from importlib.machinery import ModuleSpec, PathFinder
from typing import TYPE_CHECKING, Literal, NamedTuple, TypeVar, cast

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from pyxsd.catalog.bundles import _bundle_codec_status
from pyxsd.catalog.errors import (
    CatalogError,
    ResourceUnavailable,
    ResourceVerificationError,
)
from pyxsd.catalog.formulas import (
    _closure,
    _extension_requirements,
    _formula_extensions,
    _formula_resources,
    _requirement,
    _target,
    _target_record,
    _transform_closure,
    resolve_formula,
)
from pyxsd.catalog.ids import CatalogId, CatalogRef
from pyxsd.catalog.records import (
    _LAYERS,
    _TRANSPORTS,
    FormatRecord,
    FormulaRecord,
    ProviderRecord,
    RequirementRecord,
    ResourceRecord,
    TransformRecord,
)
from pyxsd.catalog.settings import FetchMode
from pyxsd.extension_policy import _PolicyInput
from pyxsd.resource_policy import ResourcePolicyError

if TYPE_CHECKING:
    from pyxsd.catalog.formulas import ResolvedFormula
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.settings import CatalogSettings
    from pyxsd.pipeline.errors import Remediation
    from pyxsd.pipeline.providers import ExecutableProviderAdapter
    from pyxsd.pipeline.routes import RouteCandidate, RouteStep
    from pyxsd.pipeline.values import FormatRef
    from pyxsd.providers.base import ProviderContext, ProviderProbe
    from pyxsd.providers.registry import ProviderRegistry

__all__ = [
    "FormulaPreflight",
    "SetupCandidate",
    "SetupInstruction",
    "SetupMode",
    "SetupProvider",
    "SetupReport",
    "SetupResource",
    "SetupRoute",
    "SetupRouteStep",
    "SetupState",
]

SetupState = Literal["declared", "available", "missing", "incompatible", "unverified"]
"""A declaration state or the outcome of checking one requirement or provider."""

_ModeState = Literal["declared", "available", "blocked"]
_Transport = Literal["in-process", "cli", "runner", "http"]
_Outcome = tuple[SetupState, str]
_T = TypeVar("_T")

_MODE_STATES = ("declared", "available", "blocked")
_ROUTE_STATES = ("declared", "available", "blocked", "ineligible")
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
    "darwin": ("homebrew", "brew", "macos", "manual"),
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


def _route_identity(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("route_id must be a string")
    if not value.strip():
        raise ValueError("route_id must not be blank")
    return value


def _remediation_items(remediation: Iterable[Remediation]) -> tuple[Remediation, ...]:
    from pyxsd.pipeline.errors import Remediation as _Remediation

    if isinstance(remediation, (str, bytes, bytearray)):
        raise TypeError("remediation must be an iterable of Remediation values")
    items = tuple(remediation)
    for item in items:
        if not isinstance(item, _Remediation):
            raise TypeError("remediation must contain Remediation values")
    return items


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

    Shared declarations have no transform or transport. A transform mode
    requirement names its transform and transport. Instructions are copied
    into a tuple.

    :raises TypeError: A field has an invalid type or value.
    """

    requirement_id: str
    layer: str
    kind: str
    state: SetupState
    evidence: str | None
    instructions: tuple[SetupInstruction, ...]
    transform_id: str | None = None
    transport: str | None = None

    def __post_init__(self) -> None:
        _validate_text(requirement_id=self.requirement_id)
        _validate_optional_text(evidence=self.evidence, transform_id=self.transform_id)
        _validate_choice("layer", self.layer, _LAYERS)
        _validate_choice("kind", self.kind, _LAYERS[self.layer])
        _validate_choice("state", self.state, _SETUP_STATES)
        if self.transport is not None:
            _validate_choice("transport", self.transport, _TRANSPORTS)
            if self.transform_id is None:
                raise TypeError("transport requires a transform_id")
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
class SetupResource:
    """One content resource of the selection's closure and its setup state.

    ``resource_id`` is the canonical resource ID. ``state`` is ``declared``
    by :meth:`FormulaPreflight.describe`; a check reports the outcome of the
    offline verified store: ``available``, ``missing``, ``incompatible``, or
    ``unverified``. ``evidence`` is empty or the verification detail, such as
    the verified source or the failure. ``instructions`` are display-only
    fetch or authorization guidance for a resource that is not available;
    they are copied into a tuple and never evaluated.

    :raises TypeError: A field has an invalid type or value.
    """

    resource_id: str
    state: SetupState
    evidence: str = ""
    instructions: tuple[SetupInstruction, ...] = ()

    def __post_init__(self) -> None:
        _validate_text(resource_id=self.resource_id, evidence=self.evidence)
        _validate_choice("state", self.state, _SETUP_STATES)
        object.__setattr__(
            self, "instructions", _items(self.instructions, SetupInstruction, "instructions")
        )


@dataclass(frozen=True, slots=True)
class SetupMode:
    """One declared transform mode and the requirement IDs it depends on.

    :raises TypeError: A field has an invalid type or value.
    """

    transform_id: str
    transport: str
    state: Literal["declared", "available", "blocked"]
    requirement_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _validate_text(transform_id=self.transform_id)
        _validate_choice("transport", self.transport, _TRANSPORTS)
        _validate_choice("state", self.state, _MODE_STATES)
        ids = _items(self.requirement_ids, str, "requirement_ids")
        for identity in ids:
            _validate_text(requirement_id=identity)
        object.__setattr__(self, "requirement_ids", ids)


@dataclass(frozen=True, slots=True)
class SetupRouteStep:
    """One discovered transform step with its selected transport and requirements.

    :raises TypeError: A field has an invalid type or value.
    """

    transform_id: str
    transport: str
    requirement_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_text(transform_id=self.transform_id)
        _validate_choice("transport", self.transport, _TRANSPORTS)
        ids = _items(self.requirement_ids, str, "requirement_ids")
        for identity in ids:
            _validate_text(requirement_id=identity)
        object.__setattr__(self, "requirement_ids", ids)


@dataclass(frozen=True, slots=True)
class SetupRoute:
    """One discovered formula route and its displayed setup information.

    ``intermediate_formats`` lists the source format followed by each step's
    output format. ``state`` is ``ineligible`` when the route's declared
    structure cannot satisfy the formula whatever the local setup; that
    verdict takes precedence over ``available`` and ``blocked`` and is
    reported by :meth:`FormulaPreflight.describe` as well. ``resource_ids``
    is the exact content closure of the route: the formula's resources and
    those of its steps, normalized to sorted unique canonical IDs. Instructions
    are display-only: structural remediation for an ineligible route, and
    setup remediation for a blocked one.

    :raises TypeError: A field has an invalid type or value.
    """

    id: str
    state: Literal["declared", "available", "blocked", "ineligible"]
    steps: tuple[SetupRouteStep, ...]
    intermediate_formats: tuple[str, ...] = ()
    instructions: tuple[SetupInstruction, ...] = ()
    resource_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_text(id=self.id)
        _validate_choice("state", self.state, _ROUTE_STATES)
        object.__setattr__(self, "steps", _items(self.steps, SetupRouteStep, "steps"))
        formats = _items(self.intermediate_formats, str, "intermediate_formats")
        for name in formats:
            _validate_text(format=name)
        object.__setattr__(self, "intermediate_formats", formats)
        object.__setattr__(
            self, "instructions", _items(self.instructions, SetupInstruction, "instructions")
        )
        ids = _items(self.resource_ids, str, "resource_ids")
        for identity in ids:
            _validate_text(resource_id=identity)
        object.__setattr__(self, "resource_ids", tuple(sorted(dict.fromkeys(ids))))


@dataclass(frozen=True, slots=True)
class SetupReport:
    """Immutable setup data, sorted by declaration, provider ID, mode, and route.

    Candidates sort by transform ID, transport, and requirement ID.
    Modes sort by transform ID and transport. Routes sort by route ID.
    Resources sort by resource ID and list each one once; every route's
    ``resource_ids`` names reported resources, so a resource shared by
    several routes still appears once with one state.

    :raises TypeError: A field has an invalid type or value.
    :raises ValueError: A resource ID repeats or a route names a resource the
        report does not list.
    """

    formula: str
    profile: str | None
    platform: str
    candidates: tuple[SetupCandidate, ...]
    providers: tuple[SetupProvider, ...]
    modes: tuple[SetupMode, ...]
    routes: tuple[SetupRoute, ...] = ()
    resources: tuple[SetupResource, ...] = ()

    def __post_init__(self) -> None:
        _validate_text(formula=self.formula, platform=self.platform)
        _validate_optional_text(profile=self.profile)
        candidates = _items(self.candidates, SetupCandidate, "candidates")
        providers = _items(self.providers, SetupProvider, "providers")
        modes = _items(self.modes, SetupMode, "modes")
        routes = _items(self.routes, SetupRoute, "routes")
        resources = _items(self.resources, SetupResource, "resources")
        object.__setattr__(self, "candidates", tuple(sorted(candidates, key=_candidate_sort_key)))
        object.__setattr__(
            self, "providers", tuple(sorted(providers, key=lambda item: item.provider_id))
        )
        object.__setattr__(
            self,
            "modes",
            tuple(sorted(modes, key=lambda item: (item.transform_id, item.transport))),
        )
        object.__setattr__(self, "routes", tuple(sorted(routes, key=lambda item: item.id)))
        object.__setattr__(
            self, "resources", tuple(sorted(resources, key=lambda item: item.resource_id))
        )
        known = {item.resource_id for item in resources}
        if len(known) != len(resources):
            raise ValueError("resources must not repeat a resource_id")
        unreported = sorted(
            {identity for route in routes for identity in route.resource_ids} - known
        )
        if unreported:
            raise ValueError(f"route resource_ids must name reported resources: {unreported[0]}")


def _candidate_sort_key(item: SetupCandidate) -> tuple[str, str, str]:
    return item.transform_id or "", item.transport or "", item.requirement_id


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


def _provided_extras(
    distribution: str, extra: str, evidence: str, *, suffix: str = ""
) -> _Outcome | None:
    """Check that an installed distribution declares its requested extra."""
    try:
        metadata = importlib.metadata.metadata(distribution)
        declared = metadata.get_all("Provides-Extra") or ()
    except Exception as error:
        return "incompatible", f"{evidence}: extra metadata unavailable: {error}"
    available = {canonicalize_name(item) for item in declared}
    if canonicalize_name(extra) not in available:
        return (
            "missing",
            f"distribution {distribution} does not provide extra {extra!r}{suffix}",
        )
    return None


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
    if requirement.kind == "extra":
        extra_failure = _provided_extras(distribution, requires["extra"], evidence)
        if extra_failure is not None:
            return extra_failure
        return "available", f"{evidence} (extra {requires['extra']})"
    if runner:
        extra_failure = _provided_extras(distribution, requires["extra"], evidence, suffix=protocol)
        if extra_failure is not None:
            return extra_failure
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


def _resource_remediation(record: ResourceRecord, detail: str) -> str:
    """Return the display-only guidance for a resource that is not available."""
    return (
        f"resource {record.id}: {detail}. Authorize the pinned resource under this "
        f"policy or fetch it explicitly with 'pyxsd catalog fetch {record.id}'."
    )


_TransportRuntime = tuple["ProviderProbe", "ProviderContext", "ExecutableProviderAdapter | None"]


@dataclass(frozen=True, slots=True)
class _ProviderEvidence:
    record: ProviderRecord
    report: SetupProvider
    details: Mapping[str, str]
    snapshots: Mapping[str, _TransportRuntime] = field(default_factory=dict)


class _CandidateKey(NamedTuple):
    transform: str | None
    transport: str | None
    requirement: str
    formula: CatalogId

    def sort_key(self) -> tuple[str, str, str, str]:
        return self.transform or "", self.transport or "", self.requirement, str(self.formula)


def _requirement_ids(catalog: Catalog, references: Iterable[CatalogRef]) -> tuple[str, ...]:
    return tuple(str(_requirement(catalog, reference).id) for reference in references)


def _format_name(value: FormatRef) -> str:
    return value.catalog_id or value.media_type


def _route_formats(route: RouteCandidate) -> tuple[str, ...]:
    """The source format followed by each step's output format."""
    return (
        _format_name(route.steps[0].input_format),
        *(_format_name(step.output_format) for step in route.steps),
    )


class FormulaPreflight:
    """Inspect setup for the formulas and discovered routes in a catalog.

    Checking uses the supplied store and, for remote resources, an offline
    policy. A supplied provider registry retains its own probe context.
    Executable lookup uses explicit paths first, then configured provider
    paths and the executor's ``PATH``, unless ``search_paths`` is supplied.
    Formula routes are discovered over the catalog's atomic transform graph;
    every discovered candidate remains visible with its setup evidence.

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
        transport: str | None = None,
        trusted: bool = True,
    ) -> SetupReport:
        """Return formula and discovered-route setup as declared.

        This reads no resource, resolves no executable, and runs no probe.
        Discovered routes, transforms, modes, providers, and the resources of
        the closure are reported in their ``declared`` state. A route whose
        declared structure cannot satisfy the formula is already
        ``ineligible`` with its structural remediation, because that verdict
        needs no local check. Formula reference and definition errors
        propagate from :func:`~pyxsd.catalog.resolve_formula`.

        :raises TypeError: ``transport`` is not a string or ``trusted`` is not a bool.
        :raises ValueError: ``transport`` is not a declared transport.
        """
        return self._report(
            resolve_formula(self._catalog, formula),
            describe=True,
            extension_policy=extension_policy,
            transport=transport,
            trusted=trusted,
        )

    def check(
        self,
        formula: str | CatalogRef | CatalogId | FormulaRecord,
        *,
        extension_policy: _PolicyInput = None,
        transport: str | None = None,
        trusted: bool = True,
    ) -> SetupReport:
        """Check local setup for a formula's discovered routes.

        ``extension_policy`` selects the extension requirements to assess
        along with the formula requirements. Every discovered route and every
        declared transform mode reports availability with display-only setup
        guidance, and every content resource of the closure is verified once
        through the offline store and reported with fetch guidance when it is
        not available. A structurally ineligible route reports ``ineligible``
        with its structural remediation instead of setup guidance. No fetch,
        installation, supplier, or provider transform runs; only the declared
        bounded provider probe and executable version probe may run.

        :raises TypeError: ``transport`` is not a string or ``trusted`` is not a bool.
        :raises ValueError: ``transport`` is not a declared transport.
        """
        return self._report(
            resolve_formula(self._catalog, formula),
            describe=False,
            extension_policy=extension_policy,
            transport=transport,
            trusted=trusted,
        )

    def check_chain(
        self,
        transforms: Iterable[str | CatalogRef | CatalogId | TransformRecord],
        *,
        route_id: str | None = None,
        trusted: bool = True,
        remediation: Iterable[Remediation] = (),
    ) -> SetupReport:
        """Check setup for one exact ordered transform chain.

        Every declared mode of every transform is evaluated with the same
        transport selection, requirement checks, resource checks, provider
        probes, and trusted-local restrictions used by route planning. The
        returned :class:`SetupReport` is validated and carries all mode
        requirement candidates, all modes, provider setup evidence, the
        resources the chain's transforms declare, and one route whose steps
        name the selected transport per transform and whose ``resource_ids``
        name that resource closure. A nonempty ``remediation`` or any blocking
        check marks the route ``blocked`` and preserves the display-only
        guidance. The report's ``formula`` field carries ``route_id`` when
        supplied, or a synthetic transform-chain identity otherwise.

        :raises TypeError: An argument has an unsupported type.
        :raises ValueError: The transform chain is empty.
        :raises KeyError: A named transform is absent from the catalog.
        """
        from pyxsd.catalog.policy import CatalogResourcePolicy
        from pyxsd.pipeline._formula_setup import (
            _EXECUTABLE_NAME,
            _TRUSTED_REQUIREMENTS,
            _RouteInspection,
            _select_transport,
        )
        from pyxsd.remote import RemoteResourcePolicy

        if type(trusted) is not bool:
            raise TypeError("trusted must be a bool")
        if route_id is not None:
            route_id = _route_identity(route_id)
        if isinstance(transforms, (str, bytes, bytearray)):
            raise TypeError("transforms must be an iterable of transform references")
        remediation_items = _remediation_items(remediation)
        records: list[TransformRecord] = []
        for item in transforms:
            if isinstance(item, TransformRecord):
                record = item
            else:
                resolved = self._catalog.resolve(item)
                if not isinstance(resolved, TransformRecord):
                    raise TypeError("transforms must name transform records")
                record = resolved
            records.append(record)
        if not records:
            raise ValueError("transform chain must not be empty")
        policy = self._policy
        if policy is None:
            policy = CatalogResourcePolicy(
                self._catalog,
                RemoteResourcePolicy(),
                store=self._store,
                fetch_mode=FetchMode.OFFLINE,
            )
        inspection = _RouteInspection(policy)
        provider_capabilities: dict[CatalogId, tuple[ProviderRecord, set[str]]] = {}
        for record in records:
            provider = cast(ProviderRecord, _target(self._catalog, record.provider))
            provider_capabilities.setdefault(provider.id, (provider, set()))[1].add(
                record.capability
            )
        provider_evidence = {
            identity: self._probe(provider, describe=False, capabilities=capabilities)
            for identity, (provider, capabilities) in provider_capabilities.items()
        }
        ordered_probes = tuple(
            provider_evidence[identity] for identity in sorted(provider_evidence, key=str)
        )
        declarations: dict[tuple[str, str, str], RequirementRecord] = {}
        owners: dict[str, CatalogId] = {}
        for record in records:
            transform_id = str(record.id)
            owners[transform_id] = record.id
            for mode in record.modes:
                for ref in mode.requirements:
                    requirement = _requirement(self._catalog, ref)
                    declarations[(transform_id, mode.transport, str(requirement.id))] = requirement
        candidates: list[SetupCandidate] = []
        candidate_by_key: dict[tuple[str, str, str], SetupCandidate] = {}
        for key in sorted(declarations):
            requirement = declarations[key]
            requires = cast(Mapping[str, str], requirement.requires)
            outcome: _Outcome
            if requirement.kind == "executable" and not _EXECUTABLE_NAME.fullmatch(
                requires["executable"]
            ):
                outcome = ("incompatible", "declare an executable name, not a path")
            elif not trusted and requirement.kind in _TRUSTED_REQUIREMENTS:
                outcome = ("unverified", "requires trusted-local execution")
            else:
                outcome = inspection.preflight._check_local(requirement, owners[key[0]])
            merged, extra = self._merge_provider(requirement, outcome, ordered_probes)
            instructions = tuple(dict.fromkeys((*self._instructions(requirement), *extra)))
            candidate = SetupCandidate(
                str(requirement.id),
                requirement.layer,
                requirement.kind,
                merged[0],
                merged[1],
                instructions,
                key[0],
                key[1],
            )
            candidates.append(candidate)
            candidate_by_key[key] = candidate
        modes: list[SetupMode] = []
        mode_states: dict[tuple[str, str], Literal["available", "blocked"]] = {}
        mode_instructions: dict[tuple[str, str], tuple[SetupInstruction, ...]] = {}
        selected_transports: dict[str, str] = {}
        transport_failures: dict[str, tuple[Remediation, ...]] = {}
        for record in records:
            transform_id = str(record.id)
            provider = cast(ProviderRecord, _target(self._catalog, record.provider))
            evidence = provider_evidence[provider.id]
            from pyxsd.pipeline.providers import _ProviderSnapshot

            snapshot = evidence.snapshots.get(record.capability)
            snapshots: tuple[_ProviderSnapshot, ...] = ()
            if (
                evidence.report.state == "available"
                and snapshot is not None
                and snapshot[2] is not None
            ):
                snapshots = (cast(_ProviderSnapshot, snapshot),)
            for mode in record.modes:
                requirement_ids = _requirement_ids(self._catalog, mode.requirements)
                blocked_mode = evidence.report.state != "available"
                issues: list[SetupInstruction] = []
                if blocked_mode:
                    issues.extend(evidence.report.instructions)
                    detail = evidence.report.evidence or evidence.report.state
                    issues.append(SetupInstruction(None, f"{provider.id}: {detail}"))
                for identity in requirement_ids:
                    candidate = candidate_by_key[(transform_id, mode.transport, identity)]
                    if candidate.state != "available":
                        blocked_mode = True
                        issues.extend(candidate.instructions)
                single = replace(record, modes=(mode,))
                _transport, failures, _needs = _select_transport(
                    single,
                    snapshots,
                    inspection,
                    owner=record.id,
                    trusted=trusted,
                )
                if failures:
                    blocked_mode = True
                    issues.extend(SetupInstruction(None, failure.summary) for failure in failures)
                state: Literal["available", "blocked"] = "blocked" if blocked_mode else "available"
                mode_states[(transform_id, mode.transport)] = state
                mode_instructions[(transform_id, mode.transport)] = tuple(dict.fromkeys(issues))
                modes.append(SetupMode(transform_id, mode.transport, state, requirement_ids))
            selected, failures, _needs = _select_transport(
                record,
                snapshots,
                inspection,
                owner=record.id,
                trusted=trusted,
            )
            selected_transports[transform_id] = selected
            transport_failures[transform_id] = failures
        # The chain's exact selected-mode closure is verified once through the
        # same authorized offline inspection that route planning uses.
        closure = _transform_closure(
            self._catalog,
            tuple(records),
            transports={record.id: selected_transports[str(record.id)] for record in records},
        )
        resource_entries = {
            str(resource.id): self._setup_resource(
                resource, inspection.preflight._resource(resource)
            )
            for resource in closure.resources
        }
        resources = tuple(resource_entries.values())
        resource_ids = tuple(resource_entries)
        steps: list[SetupRouteStep] = []
        formats: list[str] = []
        route_issues: list[SetupInstruction] = []
        route_blocked = bool(remediation_items) or any(
            entry.state != "available" for entry in resources
        )
        for index, record in enumerate(records):
            transform_id = str(record.id)
            selected = selected_transports[transform_id]
            mode = next(
                (item for item in record.modes if item.transport == selected),
                record.modes[0],
            )
            requirement_ids = _requirement_ids(self._catalog, mode.requirements)
            steps.append(SetupRouteStep(transform_id, selected, requirement_ids))
            if mode_states[(transform_id, selected)] != "available":
                route_blocked = True
            if transport_failures[transform_id]:
                route_blocked = True
            if index == 0:
                input_record = cast(FormatRecord, _target(self._catalog, record.input))
                formats.append(str(input_record.id))
            output_record = cast(FormatRecord, _target(self._catalog, record.output))
            formats.append(str(output_record.id))
        if route_blocked:
            for record in records:
                transform_id = str(record.id)
                for mode in record.modes:
                    route_issues.extend(mode_instructions[(transform_id, mode.transport)])
            for entry in resources:
                route_issues.extend(entry.instructions)
            for evidence in ordered_probes:
                route_issues.extend(evidence.report.instructions)
            route_issues.extend(SetupInstruction(None, item.summary) for item in remediation_items)
        else:
            for record in records:
                transform_id = str(record.id)
                selected = selected_transports[transform_id]
                route_issues.extend(mode_instructions[(transform_id, selected)])
        identity = (
            route_id
            if route_id is not None
            else "transform-chain:" + ",".join(str(record.id) for record in records)
        )
        route = SetupRoute(
            identity,
            "blocked" if route_blocked else "available",
            tuple(steps),
            tuple(formats),
            tuple(dict.fromkeys(route_issues)),
            resource_ids,
        )
        return SetupReport(
            identity,
            None,
            self._platform,
            tuple(candidates),
            tuple(evidence.report for evidence in ordered_probes),
            tuple(modes),
            (route,),
            resources,
        )

    def check_route_steps(
        self,
        route_id: str,
        steps: Iterable[RouteStep],
        *,
        transports: Iterable[str] | None = None,
        remediation: Iterable[Remediation] = (),
    ) -> SetupReport:
        """Check setup for a blocked route whose steps may be synthetic.

        Catalog-backed chains use :meth:`check_chain`; this helper serves
        selected association/profile candidates whose synthetic transform
        edges are not catalog records. It builds one validated blocked
        :class:`SetupReport` route directly from the selected steps,
        per-step transports, and display-only remediation without resolving
        catalog transforms or probing providers. Missing transports default
        to ``in-process`` for each step.

        :raises TypeError: An argument has an unsupported type.
        :raises ValueError: ``route_id`` is blank or transports do not match
            the step count.
        """
        from pyxsd.pipeline.routes import RouteStep

        identity = _route_identity(route_id)
        remediation_items = _remediation_items(remediation)
        if isinstance(steps, (str, bytes, bytearray)):
            raise TypeError("steps must be an iterable of RouteStep values")
        step_items = tuple(steps)
        for step in step_items:
            if not isinstance(step, RouteStep):
                raise TypeError("steps must contain RouteStep values")
        if transports is None:
            transport_items = tuple("in-process" for _ in step_items)
        else:
            if isinstance(transports, (str, bytes, bytearray)):
                raise TypeError("transports must be an iterable of strings")
            transport_items = tuple(transports)
            if len(transport_items) != len(step_items):
                raise ValueError("transports must contain one transport for each step")
        modes: list[SetupMode] = []
        setup_steps: list[SetupRouteStep] = []
        formats: list[str] = []
        for index, (step, transport) in enumerate(zip(step_items, transport_items, strict=True)):
            requirement_ids = tuple(step.requirement_ids)
            transform_id = str(step.transform_id)
            setup_steps.append(SetupRouteStep(transform_id, transport, requirement_ids))
            modes.append(SetupMode(transform_id, transport, "blocked", requirement_ids))
            if index == 0:
                formats.append(_format_name(step.input_format))
            formats.append(_format_name(step.output_format))
        instructions = tuple(SetupInstruction(None, item.summary) for item in remediation_items)
        route = SetupRoute(
            identity,
            "blocked",
            tuple(setup_steps),
            tuple(formats),
            tuple(dict.fromkeys(instructions)),
        )
        return SetupReport(
            identity,
            None,
            self._platform,
            (),
            (),
            tuple(modes),
            (route,),
        )

    def _report(
        self,
        resolved: ResolvedFormula,
        *,
        describe: bool,
        extension_policy: _PolicyInput = None,
        transport: str | None = None,
        trusted: bool = True,
    ) -> SetupReport:
        if type(trusted) is not bool:
            raise TypeError("trusted must be a bool")
        if transport is not None:
            if not isinstance(transport, str):
                raise TypeError("transport must be a string")
            if transport not in _TRANSPORTS:
                raise ValueError(f"transport must be one of {', '.join(_TRANSPORTS)}")
        catalog = self._catalog
        formula = resolved.formula
        discovered = self._discover(resolved, extension_policy=extension_policy)
        all_transforms = self._relevant_transforms(catalog, discovered)
        if transport is not None:
            if not any(
                mode.transport == transport
                for transform in all_transforms.values()
                for mode in transform.modes
            ):
                raise ValueError(f"no discovered transform declares transport {transport!r}")
            transforms = {
                key: transform
                for key, transform in all_transforms.items()
                if any(mode.transport == transport for mode in transform.modes)
            }
            scoped_modes = {
                key: tuple(mode for mode in transform.modes if mode.transport == transport)
                for key, transform in transforms.items()
            }
            discovered = tuple(
                route
                for route in discovered
                if all(str(step.transform_id) in transforms for step in route.steps)
            )
        else:
            transforms = all_transforms
            scoped_modes = {key: transform.modes for key, transform in transforms.items()}
        # The shared formula closure reports even when no routes are discovered.
        # Nothing is read here; a check verifies each resource once.
        extensions = _formula_extensions(catalog, resolved, extension_policy)
        shared = _formula_resources(catalog, resolved, extensions)
        declarations: dict[_CandidateKey, RequirementRecord] = {}
        for ref in formula.requirements:
            record = _requirement(catalog, ref)
            key = _CandidateKey(None, None, str(record.id), formula.id)
            declarations[key] = resolved.requirements[key.requirement]
        for record in _extension_requirements(catalog, extensions):
            key = _CandidateKey(None, None, str(record.id), formula.id)
            declarations[key] = record
        for transform in transforms.values():
            for mode in scoped_modes[str(transform.id)]:
                for ref in mode.requirements:
                    record = _requirement(catalog, ref)
                    key = _CandidateKey(
                        str(transform.id), mode.transport, str(record.id), formula.id
                    )
                    declarations[key] = record
        provider_capabilities: dict[CatalogId, tuple[ProviderRecord, set[str]]] = {}
        for transform in transforms.values():
            provider = cast(ProviderRecord, _target(catalog, transform.provider))
            existing = provider_capabilities.get(provider.id)
            if existing is None:
                provider_capabilities[provider.id] = (provider, {transform.capability})
            else:
                existing[1].add(transform.capability)
        provider_evidence: dict[CatalogId, _ProviderEvidence] = {}
        for identity in sorted(provider_capabilities, key=str):
            provider, capabilities = provider_capabilities[identity]
            provider_evidence[identity] = self._probe(
                provider, describe=describe, capabilities=capabilities
            )
        ordered_probes = tuple(
            provider_evidence[identity] for identity in sorted(provider_evidence, key=str)
        )
        ordered_keys = sorted(declarations, key=_CandidateKey.sort_key)
        outcomes: dict[_CandidateKey, _Outcome] = {}
        extra_instructions: dict[_CandidateKey, tuple[SetupInstruction, ...]] = {}
        resource_outcomes: dict[CatalogId, _Outcome] = {}
        if not describe:
            from pyxsd.pipeline._formula_setup import _EXECUTABLE_NAME, _TRUSTED_REQUIREMENTS

            local: dict[str, _Outcome] = {}
            for key in ordered_keys:
                record = declarations[key]
                record_identity = str(record.id)
                outcome = local.get(record_identity)
                if outcome is None:
                    requires = cast(Mapping[str, str], record.requires)
                    resolved_outcome: _Outcome
                    if record.kind == "executable" and not _EXECUTABLE_NAME.fullmatch(
                        requires["executable"]
                    ):
                        resolved_outcome = (
                            "incompatible",
                            "declare an executable name, not a path",
                        )
                    elif not trusted and record.kind in _TRUSTED_REQUIREMENTS:
                        resolved_outcome = ("unverified", "requires trusted-local execution")
                    else:
                        # A bundle requirement verifies its members through the
                        # same outcomes the resource closure reports.
                        resolved_outcome = self._check_local(record, formula.id, resource_outcomes)
                    local[record_identity] = resolved_outcome
                    outcome = resolved_outcome
                merged, instructions = self._merge_provider(record, outcome, ordered_probes)
                outcomes[key] = merged
                extra_instructions[key] = instructions
        candidates = tuple(
            self._candidate(
                key,
                declarations[key],
                outcomes.get(key),
                extra_instructions.get(key, ()),
            )
            for key in ordered_keys
        )
        candidate_by_key = {
            (
                candidate.transform_id,
                candidate.transport,
                candidate.requirement_id,
            ): candidate
            for candidate in candidates
        }
        mode_states: dict[tuple[str, str], Literal["declared", "available", "blocked"]] = {}
        mode_instructions: dict[tuple[str, str], tuple[SetupInstruction, ...]] = {}
        provider_notes: dict[CatalogId, list[SetupInstruction]] = {}
        modes: list[SetupMode] = []
        for transform in sorted(transforms.values(), key=lambda item: str(item.id)):
            provider = cast(ProviderRecord, _target(catalog, transform.provider))
            evidence = provider_evidence[provider.id]
            transform_id = str(transform.id)
            for mode in scoped_modes[transform_id]:
                requirement_ids = _requirement_ids(catalog, mode.requirements)
                if describe:
                    state: Literal["declared", "available", "blocked"] = "declared"
                    issues: tuple[SetupInstruction, ...] = ()
                else:
                    state, issues = self._mode_state(
                        transform,
                        provider,
                        mode.transport,
                        requirement_ids,
                        candidate_by_key,
                        evidence,
                        provider_notes,
                        trusted=trusted,
                    )
                mode_states[(transform_id, mode.transport)] = state
                mode_instructions[(transform_id, mode.transport)] = issues
                modes.append(SetupMode(transform_id, mode.transport, state, requirement_ids))
        providers = []
        for evidence in ordered_probes:
            report = evidence.report
            notes = provider_notes.get(evidence.record.id, [])
            if notes:
                report = replace(
                    report,
                    instructions=tuple(dict.fromkeys((*report.instructions, *notes))),
                )
            providers.append(report)
        # Transport selection settles before the closure: each route's exact
        # closure follows only the mode selected for every step. Nothing is
        # read here; a check verifies each resource once.
        selected_steps: dict[str, tuple[tuple[TransformRecord, str, tuple[str, ...]], ...]] = {}
        route_resources: list[tuple[ResourceRecord, ...]] = []
        closures: dict[str, tuple[str, ...]] = {}
        for route in discovered:
            steps = self._selected_route_steps(
                route,
                transforms,
                describe=describe,
                transport=transport,
                mode_states=mode_states,
            )
            selected_steps[route.id] = steps
            closure = _closure(
                catalog,
                resolved,
                extensions=extensions,
                transforms=tuple(transform for transform, _, _ in steps),
                transports={transform.id: name for transform, name, _ in steps},
            )
            route_resources.append(closure.resources)
            closures[route.id] = tuple(str(record.id) for record in closure.resources)
        closure_resources = dict(shared)
        for declared in route_resources:
            closure_resources.update((record.id, record) for record in declared)
        if not describe:
            for identity in sorted(closure_resources, key=str):
                if identity not in resource_outcomes:
                    resource_outcomes[identity] = self._resource(closure_resources[identity])
        resource_entries = {
            str(identity): self._setup_resource(
                record, None if describe else resource_outcomes[identity]
            )
            for identity, record in closure_resources.items()
        }
        resources = tuple(resource_entries[identity] for identity in sorted(resource_entries))
        routes = self._routes(
            discovered,
            describe=describe,
            candidates=candidates,
            candidate_by_key=candidate_by_key,
            mode_states=mode_states,
            mode_instructions=mode_instructions,
            provider_evidence=provider_evidence,
            selected_steps=selected_steps,
            resource_entries=resource_entries,
            closures=closures,
        )
        profile = resolved.profile
        return SetupReport(
            str(formula.id),
            None if profile is None else str(profile.id),
            self._platform,
            candidates,
            tuple(providers),
            tuple(modes),
            routes,
            resources,
        )

    def _setup_resource(self, record: ResourceRecord, outcome: _Outcome | None) -> SetupResource:
        """Project one verified resource outcome, or its declared state."""
        if outcome is None:
            return SetupResource(str(record.id), "declared")
        state, detail = outcome
        instructions = (
            ()
            if state == "available"
            else (SetupInstruction(None, _resource_remediation(record, detail)),)
        )
        return SetupResource(str(record.id), state, detail, instructions)

    def _discover(
        self, resolved: ResolvedFormula, *, extension_policy: _PolicyInput
    ) -> tuple[RouteCandidate, ...]:
        from pyxsd.catalog.policy import CatalogResourcePolicy
        from pyxsd.pipeline.documents import PipelineDocument
        from pyxsd.pipeline.routes import RoutePlanner, RoutePreferences
        from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
        from pyxsd.providers.registry import ProviderRegistry
        from pyxsd.remote import RemoteResourcePolicy

        catalog = self._catalog
        input_record = cast(FormatRecord, _target(catalog, resolved.formula.input))
        output_record = cast(FormatRecord, _target(catalog, resolved.formula.output))
        source = FormatRef(
            input_record.media_type or "application/octet-stream",
            catalog_id=str(input_record.id),
            representation=input_record.representation,
        )
        target = FormatRef(
            output_record.media_type or "application/octet-stream",
            catalog_id=str(output_record.id),
            representation=output_record.representation,
        )
        document = PipelineDocument(
            (),
            source,
            provenance=DocumentProvenance(SourceRef("formula-preflight")),
        )
        providers = (
            self._providers
            if self._providers is not None
            else ProviderRegistry(catalog=catalog, entry_points=lambda: ())
        )
        policy = (
            self._policy
            if self._policy is not None
            else CatalogResourcePolicy(
                catalog,
                RemoteResourcePolicy(),
                store=self._store,
                fetch_mode=FetchMode.OFFLINE,
            )
        )
        result = RoutePlanner(catalog, providers=providers, resource_policy=policy).routes(
            document,
            target,
            source=source,
            formula=resolved,
            preferences=RoutePreferences(max_routes=None),
            extension_policy=extension_policy,
            declared_only=True,
        )
        return (*result.available, *result.blocked)

    @staticmethod
    def _relevant_transforms(
        catalog: Catalog, discovered: Iterable[RouteCandidate]
    ) -> dict[str, TransformRecord]:
        transforms: dict[str, TransformRecord] = {}
        for route in discovered:
            for step in route.steps:
                identity = str(step.transform_id)
                if identity not in transforms:
                    transforms[identity] = cast(TransformRecord, catalog.resolve(step.transform_id))
        return transforms

    def _merge_provider(
        self,
        record: RequirementRecord,
        outcome: _Outcome,
        probes: Iterable[_ProviderEvidence],
    ) -> tuple[_Outcome, tuple[SetupInstruction, ...]]:
        state, evidence = outcome
        instructions: list[SetupInstruction] = []
        requires = cast(Mapping[str, str], record.requires)
        for probe in probes:
            report = probe.report
            if (
                record.layer == "python"
                and outcome[0] == "available"
                and self._providers is not None
            ):
                if canonicalize_name(probe.record.distribution) != canonicalize_name(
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
        return (state, evidence), tuple(dict.fromkeys(instructions))

    def _candidate(
        self,
        key: _CandidateKey,
        record: RequirementRecord,
        outcome: _Outcome | None,
        extra_instructions: Iterable[SetupInstruction],
    ) -> SetupCandidate:
        state: SetupState = "declared"
        evidence: str | None = None
        if outcome is not None:
            state, evidence = outcome
        instructions = tuple(dict.fromkeys((*self._instructions(record), *extra_instructions)))
        return SetupCandidate(
            key.requirement,
            record.layer,
            record.kind,
            state,
            evidence,
            instructions,
            key.transform,
            key.transport,
        )

    def _mode_state(
        self,
        transform: TransformRecord,
        provider: ProviderRecord,
        transport: str,
        requirement_ids: tuple[str, ...],
        candidates: Mapping[tuple[str | None, str | None, str], SetupCandidate],
        evidence: _ProviderEvidence,
        provider_notes: dict[CatalogId, list[SetupInstruction]],
        *,
        trusted: bool = True,
    ) -> tuple[Literal["available", "blocked"], tuple[SetupInstruction, ...]]:
        imported_notes: list[SetupInstruction] = []
        blocked = any(
            candidates[(str(transform.id), transport, identity)].state != "available"
            for identity in requirement_ids
        )
        for identity in requirement_ids:
            candidate = candidates[(str(transform.id), transport, identity)]
            if candidate.state != "available":
                imported_notes.extend(candidate.instructions)
        if not trusted and transport != "in-process":
            blocked = True
            imported_notes.append(
                SetupInstruction(None, f"{transport} requires trusted-local execution.")
            )
        if evidence.report.state != "available":
            blocked = True
            imported_notes.extend(evidence.report.instructions)
            detail = evidence.report.evidence or evidence.report.state
            imported_notes.append(SetupInstruction(None, f"{provider.id}: {detail}"))
        else:
            from pyxsd.pipeline.providers import _supports_transport

            _probe, context, adapter = evidence.snapshots[transform.capability]
            try:
                supported = _supports_transport(adapter, transport, self._policy, context)
            except Exception as error:
                blocked = True
                message = f"{provider.id} could not check {transport}: {error}"
                instructions: tuple[SetupInstruction, ...] = (
                    SetupInstruction(None, message),
                    SetupInstruction(
                        None,
                        f"{transport} is unavailable under the resource policy for "
                        f"{provider.id}. Configure a provider that supports this "
                        "transport under the current policy.",
                    ),
                )
                provider_notes.setdefault(provider.id, []).extend(instructions)
                imported_notes.extend(instructions)
            else:
                if not supported:
                    blocked = True
                    instructions = (
                        SetupInstruction(
                            None,
                            f"{transport} is unavailable under the resource policy for "
                            f"{provider.id}. Configure a provider that supports this "
                            "transport under the current policy.",
                        ),
                    )
                    provider_notes.setdefault(provider.id, []).extend(instructions)
                    imported_notes.extend(instructions)
        return ("blocked" if blocked else "available"), tuple(dict.fromkeys(imported_notes))

    def _selected_route_steps(
        self,
        route: RouteCandidate,
        transforms: Mapping[str, TransformRecord],
        *,
        describe: bool,
        transport: str | None,
        mode_states: Mapping[tuple[str, str], Literal["declared", "available", "blocked"]],
    ) -> tuple[tuple[TransformRecord, str, tuple[str, ...]], ...]:
        """Return each route step's transform and selected transport mode."""
        selected: list[tuple[TransformRecord, str, tuple[str, ...]]] = []
        for index, step in enumerate(route.steps):
            transform = transforms[str(step.transform_id)]
            selected_transport = route.step_transports[index]
            mode = next(
                (item for item in transform.modes if item.transport == selected_transport),
                transform.modes[0],
            )
            if transport is not None:
                mode = next(
                    (item for item in transform.modes if item.transport == transport),
                    transform.modes[0],
                )
            elif (
                not describe and mode_states.get((str(transform.id), mode.transport)) != "available"
            ):
                for candidate_mode in transform.modes:
                    if (
                        mode_states.get((str(transform.id), candidate_mode.transport))
                        == "available"
                    ):
                        mode = candidate_mode
                        break
            selected.append(
                (
                    transform,
                    mode.transport,
                    _requirement_ids(self._catalog, mode.requirements),
                )
            )
        return tuple(selected)

    def _routes(
        self,
        discovered: Iterable[RouteCandidate],
        *,
        describe: bool,
        candidates: tuple[SetupCandidate, ...],
        candidate_by_key: Mapping[tuple[str | None, str | None, str], SetupCandidate],
        mode_states: Mapping[tuple[str, str], Literal["declared", "available", "blocked"]],
        mode_instructions: Mapping[tuple[str, str], tuple[SetupInstruction, ...]],
        provider_evidence: Mapping[CatalogId, _ProviderEvidence],
        selected_steps: Mapping[str, tuple[tuple[TransformRecord, str, tuple[str, ...]], ...]],
        resource_entries: Mapping[str, SetupResource],
        closures: Mapping[str, tuple[str, ...]],
    ) -> tuple[SetupRoute, ...]:
        shared_available = all(
            candidate.state in ("available", "declared")
            for candidate in candidates
            if candidate.transform_id is None
        )
        routes = []
        for route in discovered:
            steps: list[SetupRouteStep] = []
            issues: list[SetupInstruction] = []
            resource_ids = closures[route.id]
            resource_available = True
            if not describe:
                # A resource the formula or any step of this route reaches
                # names itself once, with the same evidence the report lists.
                for identity in resource_ids:
                    entry = resource_entries[identity]
                    if entry.state != "available":
                        resource_available = False
                        issues.extend(entry.instructions)
            step_available = True
            for transform, step_transport, requirement_ids in selected_steps[route.id]:
                mode_state = mode_states.get((str(transform.id), step_transport), "declared")
                if not describe and mode_state != "available":
                    step_available = False
                    issues.extend(mode_instructions.get((str(transform.id), step_transport), ()))
                    for identity in requirement_ids:
                        candidate = candidate_by_key[(str(transform.id), step_transport, identity)]
                        if candidate.state != "available":
                            issues.extend(candidate.instructions)
                    provider_id = cast(
                        ProviderRecord, _target(self._catalog, transform.provider)
                    ).id
                    provider = provider_evidence[provider_id]
                    if provider.report.state != "available":
                        issues.extend(provider.report.instructions)
                steps.append(SetupRouteStep(str(transform.id), step_transport, requirement_ids))
            structural = tuple(
                dict.fromkeys(
                    SetupInstruction(None, item.summary) for item in route.structural_remediation
                )
            )
            if structural:
                # Structural ineligibility holds in every environment, so it
                # takes precedence over the local verdict and no setup guidance
                # is offered for it.
                routes.append(
                    SetupRoute(
                        route.id,
                        "ineligible",
                        tuple(steps),
                        _route_formats(route),
                        structural,
                        resource_ids,
                    )
                )
                continue
            # Discovery plans in declared-only mode, so an eligible route's
            # own remediation is empty here; its local verdict comes from the
            # resource, mode, requirement, and provider checks above.
            if not describe:
                for candidate in candidates:
                    if candidate.transform_id is None and candidate.state != "available":
                        issues.extend(candidate.instructions)
            available = shared_available and step_available and resource_available
            routes.append(
                SetupRoute(
                    route.id,
                    "declared" if describe else ("available" if available else "blocked"),
                    tuple(steps),
                    _route_formats(route),
                    () if describe else tuple(dict.fromkeys(issues)),
                    resource_ids,
                )
            )
        return tuple(routes)

    def _instructions(self, record: RequirementRecord) -> list[SetupInstruction]:
        setup = record.setup
        requires = cast(Mapping[str, str], record.requires)
        instructions = [SetupInstruction(None, cast(str, setup["summary"]))]
        if "uvx" in setup:
            instructions.append(SetupInstruction("uvx", cast(str, setup["uvx"])))
        package = cast("str | None", setup.get("package"))
        if "extra" in setup:
            extra = setup["extra"]
            package = f"{package or requires.get('distribution', '')}[{extra}]"
        if package is not None:
            instructions.append(SetupInstruction("pip", f'pip install "{package}"'))
        if "project" in setup:
            instructions.append(SetupInstruction("project", cast(str, setup["project"])))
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
            return _ProviderEvidence(record, SetupProvider(identity, "declared", None, ()), {})
        if self._providers is None:
            return _ProviderEvidence(
                record,
                SetupProvider(identity, "unverified", "no provider registry", ()),
                {},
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
                record,
                SetupProvider(identity, "incompatible", str(error), instructions),
                {},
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
            record,
            SetupProvider(identity, state, "; ".join(evidence_parts) or None, instructions),
            probe.details,
            snapshots,
        )

    def _check_local(
        self,
        record: RequirementRecord,
        formula: CatalogId,
        outcomes: dict[CatalogId, _Outcome] | None = None,
    ) -> _Outcome:
        if record.layer == "python":
            return _python_metadata(record)
        if record.layer == "data":
            return self._data(record, formula, outcomes)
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

    def _data(
        self,
        requirement: RequirementRecord,
        owner: CatalogId,
        outcomes: dict[CatalogId, _Outcome] | None = None,
    ) -> _Outcome:
        """Check a bundle requirement's codec and closure resources.

        The bundle target formula's full formula closure is verified,
        including nested bundle requirements and their members. ``outcomes``
        caches member verification so a report verifies each member once and
        the bundle candidate and the resource entry agree.
        """
        formula = cast(FormulaRecord, _target_record(self._catalog, requirement))
        if formula.id == owner:
            return "unverified", f"bundle cycle: {formula.id} -> {formula.id}"
        codec_available, codec_evidence = _bundle_codec_status()
        if not codec_available:
            return "missing", codec_evidence
        target = resolve_formula(self._catalog, formula)
        resources = {record.id: record for record in _closure(self._catalog, target).resources}
        verified = {} if outcomes is None else outcomes
        state: SetupState = "available"
        evidence = [f"bundle codec {codec_evidence}"]
        for identity in sorted(resources, key=str):
            outcome = verified.get(identity)
            if outcome is None:
                outcome = verified[identity] = self._resource(resources[identity])
            item_state, detail = outcome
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
            except CatalogError as error:
                return "unverified", str(error)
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
