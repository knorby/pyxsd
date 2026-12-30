"""Typed route graph, availability, and ranking over catalog transforms.

Planning is inspection-only: provider probes may run, but planning executes
no transforms and fetches no resources.
Profile and association graphs are compiled in draft form (no schema reads)
so a candidate plan can be built for every route, including blocked ones.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import gettempdir
from typing import Literal, cast

from pyxsd.associations import HintMode
from pyxsd.associations.model import AssociationProgram, AssociationValidation, StylesheetCandidate
from pyxsd.catalog.cache import ResourceCache
from pyxsd.catalog.errors import CatalogDefinitionError, CatalogError, CatalogIdentityError
from pyxsd.catalog.extension_resolution import ResolvedExtensions
from pyxsd.catalog.formulas import (
    ResolvedFormula,
    _closure,
    _extension_requirements,
    _formula_extensions,
    _formula_resources,
    _profile_extensions,
    _requirement,
    _route_guarantee_errors,
    _target,
    _transform_closure,
    _transform_resources,
    resolve_formula,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef
from pyxsd.catalog.lock import _extension_text
from pyxsd.catalog.overlays import ProfileOverlay, ResolvedProfile
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import (
    ActionSpec,
    FormatRecord,
    ProfileRecord,
    ProviderRecord,
    ResourceRecord,
    TransformRecord,
)
from pyxsd.catalog.resources import VerifiedResourceStore
from pyxsd.exceptions import PyXSDError
from pyxsd.extension_policy import _PolicyInput
from pyxsd.pipeline._formula_setup import _RouteInspection, _select_transport, route_prefix
from pyxsd.pipeline.actions import (
    ActionAdapterRegistry,
    _DraftAdapter,
    _flatten,
    _gate_requirements,
    _ProfileActions,
)
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.errors import PlanDefinitionError, Remediation
from pyxsd.pipeline.formats import _ASSOCIATION_TARGETS, FormatCandidate, FormatSelection
from pyxsd.pipeline.plans import (
    BindNode,
    GateNode,
    GroupNode,
    PlanNode,
    ProcessingPlan,
    SinkNode,
    TransformNode,
    ValidateNode,
    _auto_actions,
    _members_and_owners,
)
from pyxsd.pipeline.providers import ProviderExecutionContext, ProviderTransform
from pyxsd.pipeline.values import FormatRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.providers.registry import ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy

__all__ = [
    "RouteCandidate",
    "RoutePlanner",
    "RoutePlanningError",
    "RoutePreferences",
    "RouteSet",
    "RouteStep",
]

_FIDELITY_RANKS = {"lossless": 4, "faithful": 3, "rendering": 2, "lossy": 1}
_GENERIC_XML = FormatRef("application/xml", representation="xdm-document")
_XSLT_CAPABILITY = "transform.xslt"


def _budget(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _record_format(record: FormatRecord) -> FormatRef:
    return FormatRef(
        record.media_type or "application/octet-stream",
        catalog_id=str(record.id),
        representation=record.representation,
    )


def _compatible(left: FormatRef, right: FormatRef) -> bool:
    """Catalog identity decides when both sides carry one; otherwise every
    runtime field must match. Media type alone never establishes compatibility."""
    if left.catalog_id is not None and right.catalog_id is not None:
        return left.catalog_id == right.catalog_id
    return (
        left.representation == right.representation
        and left.media_type == right.media_type
        and left.profile == right.profile
        and left.version == right.version
        and left.packaging == right.packaging
    )


def _format_key(format: FormatRef) -> tuple:
    if format.catalog_id is not None:
        return ("catalog", format.catalog_id)
    return (
        "fields",
        format.media_type,
        format.profile,
        format.version,
        format.packaging,
        format.representation,
    )


def _as_format(value: object) -> FormatRef:
    if isinstance(value, FormatRef):
        return value
    if isinstance(value, FormatSelection):
        return value.candidate.format
    if isinstance(value, FormatCandidate):
        return value.format
    raise TypeError("format must be a FormatRef, FormatCandidate, or FormatSelection")


def _unique(used: set[str], name: str) -> str:
    while name in used:
        name = f"_{name}"
    used.add(name)
    return name


def _evidence(item: AssociationValidation | StylesheetCandidate, name: str) -> str | None:
    return getattr(item.provenance, name, None)


@dataclass(frozen=True, slots=True)
class RoutePreferences:
    """Caller ranking and budget preferences for route enumeration.

    ``preferred_transforms`` and ``preferred_providers`` name catalog IDs or
    canonical ID strings. ``accepted_loss`` holds declared loss tags the
    caller accepts. Search budgets must be non-negative integers;
    ``max_cost`` may be ``None`` for no cost limit. ``max_routes`` is a
    positive result-count limit, or ``None`` to return all candidates found
    within the search budgets.

    :raises ValueError: A search budget or result-count limit is invalid.
    """

    preferred_transforms: tuple[str, ...] = ()
    preferred_providers: tuple[str, ...] = ()
    accepted_loss: frozenset[str] = frozenset()
    max_cost: int | None = None
    max_steps: int = 8
    max_routes: int | None = 32
    max_expansions: int = 10000

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "preferred_transforms", tuple(str(item) for item in self.preferred_transforms)
        )
        object.__setattr__(
            self, "preferred_providers", tuple(str(item) for item in self.preferred_providers)
        )
        object.__setattr__(
            self, "accepted_loss", frozenset(str(item) for item in self.accepted_loss)
        )
        if self.max_cost is not None:
            object.__setattr__(self, "max_cost", _budget(self.max_cost, "max_cost"))
        object.__setattr__(self, "max_steps", _budget(self.max_steps, "max_steps"))
        if self.max_routes is not None and (
            type(self.max_routes) is not int or self.max_routes <= 0
        ):
            raise ValueError("max_routes must be a positive integer or None")
        object.__setattr__(self, "max_expansions", _budget(self.max_expansions, "max_expansions"))


@dataclass(frozen=True, slots=True)
class RouteStep:
    """One typed transform edge in a route."""

    transform_id: CatalogId
    provider_id: CatalogId
    input_format: FormatRef
    output_format: FormatRef
    capability: str
    fidelity: str
    loss: tuple[str, ...] = ()
    cost: int = 1
    required_bindings: tuple[str, ...] = ()
    required_views: tuple[str, ...] = ()
    requirement_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "loss", tuple(self.loss))
        object.__setattr__(self, "required_bindings", tuple(self.required_bindings))
        object.__setattr__(self, "required_views", tuple(self.required_views))
        object.__setattr__(self, "requirement_ids", tuple(self.requirement_ids))


@dataclass(frozen=True, slots=True)
class RouteCandidate:
    """A compiled route with its probes and blocking reasons, if any.

    ``fidelity_rank`` is the minimum step rank (lossless 4 through lossy 1;
    unspecified fidelity ranks 0). ``loss`` is the sorted union of declared
    step loss tags and ``total_cost`` the summed step costs.
    A formula candidate records its formula ID. ``step_transports`` has one
    selected-or-fallback transport per step, and ``transport`` is set only when
    a single distinct transport represents the whole chain.
    ``eligibility`` separates structural fitness from local readiness:
    ``ineligible`` means the declared graph, formula constraints, loss policy,
    or route preferences make the route unusable in every environment, and
    ``structural_remediation`` names those reasons. An ineligible route is
    always ``blocked`` and no provider probe or resource check runs for it.
    An ``eligible`` route has empty ``structural_remediation``; its ``status``
    is the local readiness verdict and ``remediation`` lists every failure.

    :raises ValueError: ``eligibility`` is unknown, disagrees with
        ``structural_remediation``, or an ineligible route is not blocked.
    """

    id: str
    status: Literal["available", "blocked"]
    plan: ProcessingPlan
    steps: tuple[RouteStep, ...]
    gates: tuple[str, ...] = ()
    probes: tuple[ProviderProbe, ...] = ()
    remediation: tuple[Remediation, ...] = ()
    fidelity_rank: int = 0
    loss: tuple[str, ...] = ()
    total_cost: int = 0
    formula_id: str | None = None
    transport: str | None = None
    step_transports: tuple[str, ...] = ()
    eligibility: Literal["eligible", "ineligible"] = "eligible"
    structural_remediation: tuple[Remediation, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", tuple(self.steps))
        object.__setattr__(self, "gates", tuple(self.gates))
        object.__setattr__(self, "probes", tuple(self.probes))
        object.__setattr__(self, "remediation", tuple(self.remediation))
        object.__setattr__(self, "loss", tuple(self.loss))
        object.__setattr__(self, "structural_remediation", tuple(self.structural_remediation))
        if self.eligibility not in ("eligible", "ineligible"):
            raise ValueError("eligibility must be 'eligible' or 'ineligible'")
        if (self.eligibility == "ineligible") != bool(self.structural_remediation):
            raise ValueError(
                "eligibility is 'ineligible' exactly when structural_remediation is not empty"
            )
        if self.eligibility == "ineligible" and self.status != "blocked":
            raise ValueError("an ineligible route must have status 'blocked'")
        transports = tuple(self.step_transports)
        if len(transports) != len(self.steps):
            raise ValueError("step_transports must contain one transport for each step")
        if any(not isinstance(name, str) or not name for name in transports):
            raise TypeError("step_transports must contain non-empty strings")
        object.__setattr__(self, "step_transports", transports)


@dataclass(frozen=True, slots=True)
class RouteSet:
    """Ranked available routes followed by blocked routes, with omitted counts.

    Ineligible candidates are blocked; :attr:`RouteCandidate.eligibility`
    distinguishes them from routes that only lack local setup.
    """

    available: tuple[RouteCandidate, ...] = ()
    blocked: tuple[RouteCandidate, ...] = ()
    omitted_available: int = 0
    omitted_blocked: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "available", tuple(self.available))
        object.__setattr__(self, "blocked", tuple(self.blocked))


class RoutePlanningError(PyXSDError):
    """Route planning failed with a stable code and optional remediation."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        remediation: Remediation | None = None,
        _requires_trusted: bool = False,
    ) -> None:
        self.code = code
        self.remediation = remediation
        self._requires_trusted = _requires_trusted
        super().__init__(code if message is None else message)


@dataclass(frozen=True, slots=True)
class _Edge:
    transform_id: CatalogId
    provider_id: CatalogId
    record: TransformRecord
    input_format: FormatRef
    output_format: FormatRef
    capability: str
    fidelity: str
    fidelity_rank: int
    loss: tuple[str, ...]
    cost: int
    required_bindings: tuple[str, ...]
    required_views: tuple[str, ...]
    require_valid: bool | str
    resources: dict[str, ResourceRecord]
    stylesheet: StylesheetCandidate | None = None
    synthetic: StylesheetCandidate | None = None
    disabled: bool = False
    provider_record: ProviderRecord | None = None


@dataclass(frozen=True, slots=True)
class _Context:
    document: PipelineDocument
    source: FormatRef
    profile: ResolvedProfile | None
    program: AssociationProgram | None
    base_nodes: dict[str, PlanNode]
    bindings: dict[str, str]
    views: dict[str, str]
    optional_views: frozenset[str]
    trailing_gates: tuple[ActionSpec, ...]
    base_error: Remediation | None
    probes: dict[CatalogId, ProviderProbe]
    snapshots: dict[
        tuple[str, str], tuple[ProviderProbe | None, object, object, tuple[Remediation, ...]]
    ]
    extensions: str
    extension_error: Remediation | None
    formula: ResolvedFormula | None
    formula_extensions: tuple[ResolvedExtensions, ...]
    formula_issues: tuple[Remediation, ...]
    formula_requires_trusted: bool
    inspection: _RouteInspection
    trusted: bool
    declared_only: bool = False


def _fidelity(record: TransformRecord) -> tuple[str, int]:
    if record.fidelity is None:
        return "unspecified", 0
    rank = _FIDELITY_RANKS.get(record.fidelity)
    if rank is None:
        raise RoutePlanningError(
            "route-definition-invalid",
            f"transform {record.id} declares unknown fidelity {record.fidelity!r}",
        )
    return record.fidelity, rank


def _cost(record: TransformRecord) -> int:
    if record.cost is None:
        return 1
    if type(record.cost) is not int:
        raise RoutePlanningError(
            "route-definition-invalid",
            f"transform {record.id} cost must be a non-negative integer",
        )
    return record.cost


def _loss_tags(record: TransformRecord) -> tuple[str, ...]:
    if record.loss is None:
        return ()
    return tuple(sorted({tag.strip() for tag in record.loss.split(",") if tag.strip()}))


def _required_views(record: TransformRecord) -> tuple[str, ...]:
    raw = record.settings.get("required_views", ())
    if not isinstance(raw, tuple) or not all(isinstance(view, str) and view for view in raw):
        raise RoutePlanningError(
            "route-definition-invalid",
            f"transform {record.id} required_views must be a list of names",
        )
    return cast("tuple[str, ...]", tuple(raw))


def _require_valid(record: TransformRecord) -> bool | str:
    raw = record.settings.get("require_valid", True)
    if type(raw) is bool:
        return raw
    if isinstance(raw, str) and raw:
        return raw
    raise RoutePlanningError(
        "route-definition-invalid",
        f"transform {record.id} require_valid must be a boolean or an action ID",
    )


def _rank(candidate: RouteCandidate, preferences: RoutePreferences) -> tuple:
    if preferences.preferred_transforms or preferences.preferred_providers:
        transforms = set(preferences.preferred_transforms)
        providers = set(preferences.preferred_providers)
        outside = sum(
            1
            for step in candidate.steps
            if str(step.transform_id) not in transforms and str(step.provider_id) not in providers
        )
    else:
        outside = 0
    return (
        outside,
        -candidate.fidelity_rank,
        len(candidate.loss),
        candidate.total_cost,
        len(candidate.steps),
        candidate.id,
    )


def _ranked_routes(candidates: Sequence[RouteCandidate], prefs: RoutePreferences) -> RouteSet:
    available = sorted(
        (candidate for candidate in candidates if candidate.status == "available"),
        key=lambda candidate: _rank(candidate, prefs),
    )
    blocked = sorted(
        (candidate for candidate in candidates if candidate.status == "blocked"),
        key=lambda candidate: _rank(candidate, prefs),
    )
    limit = prefs.max_routes
    if limit is None:
        return RouteSet(tuple(available), tuple(blocked))
    kept_available = available[:limit]
    kept_blocked = blocked[: limit - len(kept_available)]
    return RouteSet(
        tuple(kept_available),
        tuple(kept_blocked),
        len(available) - len(kept_available),
        len(blocked) - len(kept_blocked),
    )


def _prune(nodes: dict[str, PlanNode], terminal: str) -> dict[str, PlanNode]:
    seen: set[str] = set()
    pending = [terminal]
    while pending:
        node_id = pending.pop()
        if node_id in seen or node_id not in nodes:
            continue
        seen.add(node_id)
        pending.extend(nodes[node_id].dependencies)
    return {node_id: nodes[node_id] for node_id in seen}


def _dedupe(items: Sequence[Remediation]) -> tuple[Remediation, ...]:
    result: list[Remediation] = []
    for item in items:
        if item not in result:
            result.append(item)
    return tuple(result)


class RoutePlanner:
    """Enumerate and verify typed routes over a catalog's transform graph.

    The catalog, provider registry, and resource policy are retained by
    identity. Planning probes providers but never executes transforms,
    fetches resources, or substitutes a provider or transform.
    """

    def __init__(
        self,
        catalog,
        *,
        providers: ProviderRegistry | None = None,
        resource_policy: CatalogResourcePolicy | None = None,
        actions: ActionAdapterRegistry | None = None,
    ) -> None:
        self.catalog = catalog
        self.providers = ProviderRegistry(catalog=catalog) if providers is None else providers
        self.resource_policy = (
            CatalogResourcePolicy(
                catalog,
                RemoteResourcePolicy(),
                store=VerifiedResourceStore(
                    ResourceCache(Path(gettempdir()) / "pyxsd-pipeline-route-cache")
                ),
            )
            if resource_policy is None
            else resource_policy
        )
        self.actions = ActionAdapterRegistry() if actions is None else actions
        self._static_blocked: dict[str, bool] = {}

    def routes(
        self,
        document: PipelineDocument,
        target,
        *,
        source,
        profile=None,
        preferences: RoutePreferences | None = None,
        association_program: AssociationProgram | None = None,
        association_settings=None,
        extension_policy: _PolicyInput = None,
        formula=None,
        trusted: bool = True,
        declared_only: bool = False,
    ) -> RouteSet:
        """Enumerate ranked available and blocked routes from ``source`` to ``target``.

        ``source`` is an explicit format selection value. ``profile`` is a
        resolved profile or profile record. An ``association_settings``
        argument without a compiled ``association_program`` is accepted only
        with hints off. ``formula`` constrains discovery to its ports, profile,
        bindings, guarantees, preservation, resources, and requirements without prescribing
        transform edges. Search explores simple paths, stopping extension
        of nonterminal prefixes that already exceed the step or cost budget.
        Completed candidates are ranked before applying the result-count limit;
        omitted counts include both direct and indirect alternatives. A
        candidate whose declared structure cannot satisfy the formula or the preferences is
        ``ineligible`` and reported without any provider probe; an eligible
        candidate is ``available`` or ``blocked`` by local readiness alone.
        When ``declared_only`` is true, discovery skips provider probes, local
        requirement checks, and resource reads: candidates describe the
        declared graph and each step names its first declared mode transport.

        :raises RoutePlanningError: The search budget was exhausted, settings
            require a compiled association program, a formula selection does
            not match the ports, or a transform record is invalid.
        """
        prefs = RoutePreferences() if preferences is None else preferences
        self._require_program(association_program, association_settings)
        self._static_blocked = {}
        source_format = _as_format(source)
        target_format = _as_format(target)
        resolved_formula = None
        if formula is not None:
            resolved_formula = self._resolve_formula(formula, source_format, target_format)
            if profile is None:
                profile = resolved_formula.profile
        context = self._context(
            document,
            source_format,
            profile,
            association_program,
            formula=resolved_formula,
            extension_policy=extension_policy,
            trusted=trusted,
            declared_only=declared_only,
        )
        records, matches, synthetic = self._lazy(context)
        found = self._search(context, records, matches, synthetic, target_format, prefs)
        candidates = [
            self._candidate(
                context, path, target_format, prefs, "route-definition-invalid", mismatch
            )
            for path, mismatch in found
        ]
        return _ranked_routes(candidates, prefs)

    def _resolve_formula(self, formula, source: FormatRef, target: FormatRef) -> ResolvedFormula:
        try:
            if isinstance(formula, ResolvedFormula):
                if formula._catalog is not self.catalog:
                    raise CatalogDefinitionError("formula was resolved from another catalog")
                resolved = formula
            else:
                resolved = resolve_formula(self.catalog, formula)
            record = resolved.formula
            source_record = _record_format(cast(FormatRecord, _target(self.catalog, record.input)))
            target_record = _record_format(cast(FormatRecord, _target(self.catalog, record.output)))
        except (CatalogError, KeyError) as error:
            raise RoutePlanningError("formula-selection-invalid", str(error)) from error
        if not _compatible(source, source_record) or not _compatible(target, target_record):
            raise RoutePlanningError(
                "formula-selection-invalid",
                f"{record.id} does not connect the selected source and target formats",
            )
        return resolved

    def exact(
        self,
        transforms,
        *,
        source,
        document: PipelineDocument,
        profile=None,
        preferences: RoutePreferences | None = None,
        association_program: AssociationProgram | None = None,
        association_settings=None,
    ) -> RouteCandidate:
        """Verify one caller-named ordered transform chain without searching.

        Only the named edges are produced, with the same gates and probes as
        generic planning. An unavailable provider yields a blocked candidate;
        no alternative transform is substituted.

        :raises RoutePlanningError: With code ``transform-chain-invalid``
            when the chain is empty, unresolvable, misordered, has
            incompatible formats, or lacks a required binding or view.
        """
        prefs = RoutePreferences() if preferences is None else preferences
        self._require_program(association_program, association_settings)
        supplied = tuple(transforms)
        if not supplied:
            raise RoutePlanningError(
                "transform-chain-invalid", "exact route requires at least one transform"
            )
        identities = tuple(self._transform_identity(item) for item in supplied)
        source_format = _as_format(source)
        context = self._context(document, source_format, profile, association_program)
        if context.base_error is not None:
            raise RoutePlanningError("transform-chain-invalid", context.base_error.summary)
        by_id = {
            str(edge.transform_id): edge
            for edge in self._edges(context, frozenset(map(str, identities)))
        }
        edges: list[_Edge] = []
        for identity in identities:
            edge = by_id.get(str(identity))
            if edge is None:
                raise RoutePlanningError(
                    "transform-chain-invalid",
                    f"cannot resolve transform {identity} in the catalog",
                )
            edges.append(edge)
        current = source_format
        for edge in edges:
            if not _compatible(current, edge.input_format):
                raise RoutePlanningError(
                    "transform-chain-invalid",
                    f"transform {edge.transform_id} input format {edge.input_format.media_type}"
                    f" does not match current format {current.media_type}",
                )
            missing_bindings = [
                name
                for name in edge.required_bindings
                if context.bindings.get(name) not in context.base_nodes
            ]
            missing_views = [
                name
                for name in edge.required_views
                if context.views.get(name) not in context.base_nodes
            ]
            if missing_bindings or missing_views:
                parts = []
                if missing_bindings:
                    parts.append("binding " + ", ".join(missing_bindings))
                if missing_views:
                    parts.append("view " + ", ".join(missing_views))
                raise RoutePlanningError(
                    "transform-chain-invalid",
                    f"transform {edge.transform_id} requires missing " + " and ".join(parts),
                )
            current = edge.output_format
        return self._candidate(
            context, tuple(edges), current, prefs, "transform-chain-invalid", False
        )

    @staticmethod
    def _require_program(program, settings) -> None:
        if program is None and settings is not None and settings.hints is not HintMode.OFF:
            raise RoutePlanningError(
                "association-program-required",
                remediation=Remediation(
                    "Compile associations with AssociationCompiler and pass "
                    "association_program=... to route planning."
                ),
            )

    @staticmethod
    def _transform_identity(value) -> CatalogId:
        if isinstance(value, CatalogId):
            return value
        if isinstance(value, CatalogRef):
            try:
                return value.to_id()
            except CatalogIdentityError as exc:
                raise RoutePlanningError(
                    "transform-chain-invalid",
                    f"cannot resolve unversioned transform reference {value!s}",
                ) from exc
        if isinstance(value, str):
            try:
                return CatalogId.parse(value)
            except CatalogError as exc:
                raise RoutePlanningError(
                    "transform-chain-invalid", f"cannot resolve transform {value!r}"
                ) from exc
        raise TypeError("transforms must be catalog IDs, references, or canonical ID strings")

    @staticmethod
    def _resolve_profile(value) -> ResolvedProfile | None:
        if value is None:
            return None
        if isinstance(value, ResolvedProfile):
            return value
        if isinstance(value, ProfileRecord):
            return ProfileOverlay(str(value.id), (), overlay_id="route").apply(value)
        raise TypeError("profile must be a ResolvedProfile or ProfileRecord")

    def _profile_mismatch(self, profile: ResolvedProfile, source: FormatRef) -> Remediation | None:
        reference = profile.profile.source_format
        try:
            record = cast(FormatRecord, self.catalog.resolve(reference))
        except (CatalogError, KeyError):
            return Remediation(f"profile input format {reference!s} cannot be resolved")
        if source.catalog_id is not None and str(record.id) != source.catalog_id:
            return Remediation(
                f"profile input format {record.id} does not match selected source "
                f"format {source.catalog_id}"
            )
        if source.representation is not None and source.representation != record.representation:
            return Remediation(
                f"profile input format {record.id} representation {record.representation} "
                f"does not match selected source representation {source.representation}"
            )
        return None

    def _context(
        self,
        document,
        source: FormatRef,
        profile,
        program: AssociationProgram | None,
        *,
        formula: ResolvedFormula | None = None,
        extension_policy: _PolicyInput = None,
        trusted: bool = True,
        declared_only: bool = False,
    ) -> _Context:
        effective = profile
        if program is not None and program.profile is not None:
            effective = program.profile
        resolved = self._resolve_profile(effective)
        extensions = ""
        rows: tuple[ResolvedExtensions, ...] = ()
        extension_error: Remediation | None = None
        try:
            if formula is not None:
                rows = _formula_extensions(
                    self.catalog, formula, extension_policy, profile=resolved
                )
            elif resolved is not None:
                rows = _profile_extensions(self.catalog, resolved, extension_policy)
            elif extension_policy is not None and extension_policy != "off":
                raise CatalogDefinitionError("extension selection needs a validation profile")
            extensions = _extension_text(self.catalog, rows)
        except CatalogDefinitionError as exc:
            extension_error = Remediation(str(exc))
            rows = ()
        profile_actions = _flatten(resolved.actions) if resolved is not None else {}
        base_nodes: dict[str, PlanNode] = {}
        bindings: dict[str, str] = {}
        views: dict[str, str] = {}
        optional: set[str] = set()
        trailing_gates: tuple[ActionSpec, ...] = ()
        base_error: Remediation | None = None
        if resolved is not None:
            base_error = self._profile_mismatch(resolved, source)
            if not declared_only:
                try:
                    compiler = _ProfileActions(
                        profile=resolved,
                        resource_policy=self.resource_policy,
                        actions=self.actions,
                        document=document,
                    )
                    plan = compiler.compile(materialize=False)
                    trailing_gates = tuple(compiler.pending_gates)
                    base_nodes.update(plan.nodes)
                    # The synthetic aggregate terminal only exists to give a
                    # standalone profile plan one root. Discard it when the
                    # route needs to reference its members as bindings or as
                    # targets of a trailing profile gate.
                    terminal = plan.nodes.get(plan.terminal)
                    if (
                        plan.terminal not in profile_actions
                        and isinstance(terminal, GroupNode)
                        and (
                            trailing_gates
                            or any(
                                isinstance(plan.nodes.get(child), BindNode)
                                for child in terminal.children
                            )
                        )
                    ):
                        base_nodes.pop(plan.terminal, None)
                except PlanDefinitionError as exc:
                    if base_error is None:
                        base_error = Remediation(str(exc))
                    base_nodes = {}
            for action in profile_actions.values():
                if action.kind == "bind":
                    bindings[str(action.values.get("name", action.id))] = action.id
                elif action.kind == "validate":
                    views[action.id] = action.id
                    if action.values.get("required") is False:
                        optional.add(action.id)
        if program is not None:
            for validation in program.validations:
                if validation.id in base_nodes or validation.id in profile_actions:
                    raise RoutePlanningError(
                        "route-definition-invalid",
                        f"association action ID {validation.id!r} collides with the profile",
                    )
                base_nodes[validation.id] = ValidateNode(validation.id, "input", _DraftAdapter())
                views[validation.id] = validation.id
        base_nodes = {
            node_id: node for node_id, node in base_nodes.items() if not isinstance(node, SinkNode)
        }
        inspection = _RouteInspection(self.resource_policy)
        formula_issues: tuple[Remediation, ...] = ()
        formula_requires_trusted = False
        if formula is not None and extension_error is None and not declared_only:
            formula_issues, formula_requires_trusted = self._formula_issues(
                formula, rows, inspection, trusted
            )
        return _Context(
            document,
            source,
            resolved,
            program,
            base_nodes,
            bindings,
            views,
            frozenset(optional),
            trailing_gates,
            base_error,
            {},
            {},
            extensions,
            extension_error,
            formula,
            rows,
            formula_issues,
            formula_requires_trusted,
            inspection,
            trusted,
            declared_only,
        )

    def _formula_issues(
        self,
        formula: ResolvedFormula,
        extensions: Sequence[ResolvedExtensions],
        inspection: _RouteInspection,
        trusted: bool,
    ) -> tuple[tuple[Remediation, ...], bool]:
        if self.resource_policy.catalog is not self.catalog:
            return (Remediation("Use a resource policy belonging to the selected catalog."),), False
        requirements = list(formula.requirements.values())
        requirements.extend(_extension_requirements(self.catalog, tuple(extensions)))
        blocked, needs_trusted = inspection.requirements(
            requirements, formula.formula.id, trusted=trusted
        )
        failures = list(blocked)
        only_trusted = needs_trusted if blocked else True
        resources = list(_formula_resources(self.catalog, formula, tuple(extensions)).values())
        resource_failures = inspection.resources(resources)
        if resource_failures:
            failures.extend(resource_failures)
            only_trusted = False
        unique = tuple(dict.fromkeys(failures))
        return unique, bool(unique) and only_trusted

    def _extension_identity(
        self,
        profile: ResolvedProfile | None,
        formula: ResolvedFormula | None,
        extension_policy: _PolicyInput,
    ) -> str:
        if formula is not None:
            rows = _formula_extensions(self.catalog, formula, extension_policy, profile=profile)
        elif profile is not None:
            rows = _profile_extensions(self.catalog, profile, extension_policy)
        else:
            if extension_policy is not None and extension_policy != "off":
                raise CatalogDefinitionError("extension selection needs a validation profile")
            rows = ()
        return _extension_text(self.catalog, rows)

    def _transform_records(self) -> list[TransformRecord]:
        records = [
            record
            for record in self.catalog.records.values()
            if isinstance(record, TransformRecord)
        ]
        records.sort(key=lambda record: str(record.id))
        return records

    def _matching_record(
        self, candidate: StylesheetCandidate, records: list[TransformRecord]
    ) -> TransformRecord | None:
        record_id = _evidence(candidate, "record_id")
        digest = candidate.content_sha256 or _evidence(candidate, "content_sha256")
        resolved = candidate.resolved_uri.partition("#")[0]
        for record in records:
            reference = record.settings.get("stylesheet")
            if not isinstance(reference, str):
                continue
            try:
                resource = self.catalog.resolve(CatalogRef.parse(reference, record.namespace))
            except (CatalogError, KeyError):
                continue
            if not isinstance(resource, ResourceRecord):
                continue
            if record_id is not None and str(resource.id) == record_id:
                return record
            if digest is not None and resource.sha256 == digest and resource.url == resolved:
                return record
        return None

    def _catalog_edge(
        self,
        record: TransformRecord,
        stylesheet: StylesheetCandidate | None,
        named: dict[str, ResourceRecord] | None = None,
    ) -> _Edge:
        fidelity, rank = _fidelity(record)
        provider = cast(ProviderRecord, self.catalog.resolve(record.provider))
        resources = _transform_resources(self.catalog, record, named or {})
        return _Edge(
            record.id,
            provider.id,
            record,
            _record_format(cast(FormatRecord, self.catalog.resolve(record.input))),
            _record_format(cast(FormatRecord, self.catalog.resolve(record.output))),
            record.capability,
            fidelity,
            rank,
            _loss_tags(record),
            _cost(record),
            tuple(record.required_bindings),
            _required_views(record),
            _require_valid(record),
            resources,
            stylesheet=stylesheet,
            provider_record=provider,
        )

    def _xslt_provider_record(self) -> ProviderRecord | None:
        records = [
            record
            for record in self.catalog.records.values()
            if isinstance(record, ProviderRecord) and _XSLT_CAPABILITY in record.capabilities
        ]
        records.sort(key=lambda record: str(record.id))
        return records[0] if records else None

    def _synthetic_edge(
        self,
        candidate: StylesheetCandidate,
        provider: ProviderRecord | None,
        source: FormatRef,
    ) -> _Edge:
        if provider is not None:
            namespace = provider.namespace
            provider_id = provider.id
        else:
            namespace = "pyxsd"
            provider_id = CatalogId("pyxsd", CatalogKind.PROVIDER, "xslt", "1")
        record = TransformRecord(
            namespace,
            candidate.id,
            "1",
            input=CatalogRef(namespace, CatalogKind.FORMAT, "source", "1"),
            output=CatalogRef(namespace, CatalogKind.FORMAT, "xml", "1"),
            provider=CatalogRef(
                provider_id.namespace,
                CatalogKind.PROVIDER,
                provider_id.name,
                provider_id.revision,
            ),
            capability=_XSLT_CAPABILITY,
        )
        return _Edge(
            record.id,
            provider_id,
            record,
            source,
            _GENERIC_XML,
            _XSLT_CAPABILITY,
            "unspecified",
            0,
            (),
            1,
            (),
            (),
            True,
            {},
            stylesheet=candidate,
            synthetic=candidate,
            disabled=not candidate.enabled,
            provider_record=provider,
        )

    def _matches(
        self, context: _Context, records: list[TransformRecord]
    ) -> tuple[dict[str, StylesheetCandidate], set[str]]:
        matches: dict[str, StylesheetCandidate] = {}
        matched_candidates: set[str] = set()
        if context.program is not None:
            for candidate in context.program.stylesheets:
                if not candidate.enabled:
                    continue
                record = self._matching_record(candidate, records)
                if record is not None:
                    matches[str(record.id)] = candidate
                    matched_candidates.add(candidate.id)
        return matches, matched_candidates

    def _lazy(
        self, context: _Context
    ) -> tuple[list[TransformRecord], dict[str, StylesheetCandidate], list[_Edge]]:
        """Records plus matches and synthetic edges, without validating records.

        Catalog edges are built only when search reaches a compatible state,
        so a malformed record this source cannot reach does not fail planning.
        """
        records = self._transform_records()
        matches, matched_candidates = self._matches(context, records)
        synthetic: list[_Edge] = []
        if context.program is not None:
            provider = self._xslt_provider_record()
            for candidate in context.program.stylesheets:
                if candidate.enabled and candidate.id in matched_candidates:
                    continue
                synthetic.append(self._synthetic_edge(candidate, provider, context.source))
        return records, matches, synthetic

    def _edges(self, context: _Context, wanted: frozenset[str]) -> list[_Edge]:
        # Exact resolution mirrors generic planning: wanted catalog records
        # plus any wanted synthetic stylesheet edges from the same program,
        # so a synthetic transform ID returned by routes() replays exactly.
        records, matches, synthetic = self._lazy(context)
        named = dict(context.formula.resources) if context.formula is not None else {}
        catalog = [
            self._catalog_edge(record, matches.get(str(record.id)), named)
            for record in records
            if str(record.id) in wanted
        ]
        return [*catalog, *(edge for edge in synthetic if str(edge.transform_id) in wanted)]

    def _search(
        self,
        context: _Context,
        records: list[TransformRecord],
        matches: dict[str, StylesheetCandidate],
        synthetic: list[_Edge],
        target: FormatRef,
        preferences: RoutePreferences,
    ) -> list[tuple[tuple[_Edge, ...], bool]]:
        def state_of(format: FormatRef, ports: tuple) -> tuple:
            return (_format_key(format), format, ports[0], ports[1])

        items: list[TransformRecord | _Edge] = [*records, *synthetic]
        inputs: dict[str, FormatRef] = {}
        built: dict[str, _Edge] = {}

        def materialize(item: TransformRecord | _Edge, state_format: FormatRef) -> _Edge | None:
            # Only a compatible item is built and validated; an unreachable
            # malformed record never reaches _catalog_edge.
            if isinstance(item, _Edge):
                return item if _compatible(state_format, item.input_format) else None
            key = str(item.id)
            input_format = inputs.get(key)
            if input_format is None:
                input_format = _record_format(cast(FormatRecord, self.catalog.resolve(item.input)))
                inputs[key] = input_format
            if not _compatible(state_format, input_format):
                return None
            edge = built.get(key)
            if edge is None:
                named = dict(context.formula.resources) if context.formula is not None else {}
                edge = self._catalog_edge(item, matches.get(key), named)
                built[key] = edge
            return edge

        initial_ports = (frozenset(context.bindings), frozenset(context.views))
        initial = state_of(context.source, initial_ports)
        found: list[tuple[tuple[_Edge, ...], bool]] = []
        expansions = 0
        # Path states are keyed by canonical format identity, so a selected
        # FormatRef and the record-derived format for the same catalog format
        # suppress each other as repeats.
        path_states = [(initial[0], initial[2], initial[3])]
        stack: list[tuple[tuple, tuple[_Edge, ...], int, int]] = [(initial, (), 0, 0)]
        while stack:
            state, path, cost, index = stack[-1]
            if index >= len(items):
                stack.pop()
                path_states.pop()
                continue
            stack[-1] = (state, path, cost, index + 1)
            edge = materialize(items[index], state[1])
            if edge is None:
                continue
            expansions += 1
            if expansions > preferences.max_expansions:
                raise RoutePlanningError(
                    "route-search-limit",
                    f"route search exceeded max_expansions={preferences.max_expansions}; "
                    "narrow the source, target, or provider set or raise the budget",
                    remediation=Remediation(
                        "Raise max_expansions or narrow the source, target, or provider set.",
                        configuration_keys=("max_expansions",),
                    ),
                )
            if edge.disabled:
                found.append(((*path, edge), False))
                continue
            next_state = state_of(edge.output_format, (state[2], state[3]))
            key = (next_state[0], next_state[2], next_state[3])
            if key in path_states:
                continue
            new_path = (*path, edge)
            if _compatible(next_state[1], target):
                found.append((new_path, False))
                continue
            if edge.synthetic is not None:
                found.append((new_path, True))
            # Keep completed candidates for structural diagnostics, but
            # extending an over-budget prefix cannot restore eligibility.
            next_cost = cost + edge.cost
            if len(new_path) > preferences.max_steps or (
                preferences.max_cost is not None and next_cost > preferences.max_cost
            ):
                continue
            stack.append((next_state, new_path, next_cost, 0))
            path_states.append(key)
        return found

    def _gates(
        self,
        edge: _Edge,
        source_node: str,
        step_id: str,
        nodes: dict[str, PlanNode],
        used: set[str],
        context: _Context,
        invalid_code: str,
        *,
        formula_input: bool = False,
        input_step: bool = False,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        policy = edge.require_valid
        authored = input_step and bool(context.trailing_gates)
        if policy is False and not formula_input and not authored:
            return (), ()
        owned = {member for member, _ in _members_and_owners(nodes)}
        gates: dict[str, str] = {}
        if authored:
            for gate in context.trailing_gates:
                try:
                    requirements = _gate_requirements(gate)
                except PlanDefinitionError as error:
                    raise RoutePlanningError(invalid_code, str(error)) from error
                for name, target in requirements:
                    if target in owned or not isinstance(
                        nodes.get(target), (ValidateNode, GroupNode)
                    ):
                        raise RoutePlanningError(
                            invalid_code,
                            f"profile gate {gate.id!r} requires {target!r}, which is not an "
                            "available validation or group",
                        )
                    if target not in gates:
                        gates[target] = name if name == gate.id else _unique(used, name)
        elif policy is True or formula_input:
            for action in _auto_actions(source_node, nodes, owned):
                if action not in context.optional_views:
                    gates[action] = _unique(used, f"{step_id}.gate.{action}")
        if isinstance(policy, str):
            if policy in owned or not isinstance(nodes.get(policy), (ValidateNode, GroupNode)):
                raise RoutePlanningError(
                    invalid_code,
                    f"transform {edge.transform_id} require_valid action {policy!r} is not an "
                    "available validation or group",
                )
            if policy not in gates:
                gates[policy] = _unique(used, f"{step_id}.gate.{policy}")
        for action, gate_id in gates.items():
            nodes[gate_id] = GateNode(gate_id, action)
        return tuple(gates.values()), tuple(gates)

    def _edge_execution(self, context: _Context, edge: _Edge):
        if edge.provider_record is None:
            return None, None, None, ()
        key = (str(edge.provider_id), edge.capability)
        cached = context.snapshots.get(key)
        if cached is not None:
            return cached
        issues: list[Remediation] = []
        probe = None
        provider_context = None
        adapter = None
        try:
            probe, provider_context, adapter = self.providers._execution_snapshot(
                edge.provider_record, edge.capability
            )
        except CatalogError as error:
            issues.append(Remediation(f"{edge.provider_id}: {error}"))
        else:
            if not probe.available:
                issues.append(cast(Remediation, probe.remediation))
            elif edge.capability not in probe.capabilities:
                issues.append(
                    Remediation(
                        f"Provider {edge.provider_id} does not provide "
                        f"{edge.capability!r}; select a provider that supports this capability.",
                        adapter_id=str(edge.provider_id),
                        capabilities=(edge.capability,),
                    )
                )
                adapter = None
        result = (probe, provider_context, adapter, tuple(issues))
        context.snapshots[key] = result
        return result

    def _candidate(
        self,
        context: _Context,
        path: tuple[_Edge, ...],
        target: FormatRef,
        preferences: RoutePreferences,
        invalid_code: str,
        target_mismatch: bool,
    ) -> RouteCandidate:
        nodes: dict[str, PlanNode] = dict(context.base_nodes)
        used = set(nodes) | {gate.id for gate in context.trailing_gates}
        steps: list[RouteStep] = []
        probes: list[ProviderProbe] = []
        seen_providers: set[CatalogId] = set()
        gate_nodes: list[str] = []
        gate_actions: list[str] = []
        missing_bindings: list[str] = []
        missing_views: list[str] = []
        dynamic_remediations: list[Remediation] = []
        step_transports: list[str] = []
        formula = context.formula
        loss = tuple(sorted({tag for edge in path for tag in edge.loss}))
        total_cost = sum(edge.cost for edge in path)
        # Structural issues are declared facts that no local check can change,
        # so they are settled before any provider probe or resource read runs.
        structural_before_ports: list[Remediation] = []
        for edge in path:
            if edge.disabled and edge.synthetic is not None:
                structural_before_ports.append(self._disabled_remediation(edge.synthetic))
        if target_mismatch:
            candidate = cast(StylesheetCandidate, path[-1].synthetic)
            structural_before_ports.append(
                Remediation(
                    f"stylesheet candidate {candidate.id} produces generic application/xml, "
                    f"which does not establish target {_format_key(target)}",
                    capabilities=(_XSLT_CAPABILITY,),
                )
            )
        if context.base_error is not None:
            structural_before_ports.append(context.base_error)
        if context.extension_error is not None:
            structural_before_ports.append(context.extension_error)
        structural_after_ports: list[Remediation] = []
        if formula is not None:
            if formula.profile is not None and (
                context.profile is None or context.profile.base_id != formula.profile.id
            ):
                structural_after_ports.append(
                    Remediation(
                        f"{formula.formula.id} requires profile {formula.profile.id} on its "
                        "input. Use the formula's profile or run the formula separately with "
                        "its own profile."
                    )
                )
            structural_after_ports.extend(
                Remediation(message)
                for message in _route_guarantee_errors(
                    formula.formula, tuple(edge.record for edge in path)
                )
            )
        unaccepted = sorted(set(loss) - preferences.accepted_loss)
        if unaccepted:
            structural_after_ports.append(
                Remediation("route declares unaccepted loss: " + ", ".join(unaccepted))
            )
        if len(path) > preferences.max_steps:
            structural_after_ports.append(
                Remediation(
                    f"route has {len(path)} steps, exceeding max_steps={preferences.max_steps}",
                    configuration_keys=("max_steps",),
                )
            )
        if preferences.max_cost is not None and total_cost > preferences.max_cost:
            structural_after_ports.append(
                Remediation(
                    f"route cost exceeds max_cost={preferences.max_cost}",
                    configuration_keys=("max_cost",),
                )
            )
        skip_dynamic = (
            context.declared_only
            or context.extension_error is not None
            or (bool(context.formula_issues) and not context.formula_requires_trusted)
            or bool(structural_before_ports)
            or bool(structural_after_ports)
            or self._ports_missing(context, path)
        )
        source_node = "input"
        current = context.source
        for index, edge in enumerate(path):
            step_id = _unique(used, f"route.transform.{index}")
            binding_nodes: list[str] = []
            bindings = (
                (*formula.formula.required_bindings, *edge.required_bindings)
                if index == 0 and formula is not None
                else edge.required_bindings
            )
            for name in bindings:
                node_id = context.bindings.get(name)
                if node_id is None or (not context.declared_only and node_id not in nodes):
                    missing_bindings.append(name)
                elif node_id not in binding_nodes:
                    binding_nodes.append(node_id)
            view_nodes: list[str] = []
            for name in edge.required_views:
                node_id = context.views.get(name)
                if node_id is None or (not context.declared_only and node_id not in nodes):
                    missing_views.append(name)
                elif node_id not in view_nodes:
                    view_nodes.append(node_id)
            if context.declared_only:
                gates: tuple[str, ...] = ()
                actions: tuple[str, ...] = ()
                binding_nodes, view_nodes = [], []
            else:
                gates, actions = self._gates(
                    edge,
                    source_node,
                    step_id,
                    nodes,
                    used,
                    context,
                    invalid_code,
                    formula_input=(
                        index == 0 and formula is not None and formula.formula.profile is not None
                    ),
                    input_step=index == 0,
                )
            gate_nodes.extend(gates)
            gate_actions.extend(actions)
            if edge.synthetic is not None:
                transport = "in-process"
            else:
                transport = edge.record.modes[0].transport if edge.record.modes else "in-process"
            if not skip_dynamic:
                probe, provider_context, adapter, execution_issues = self._edge_execution(
                    context, edge
                )
                if probe is not None and edge.provider_id not in seen_providers:
                    seen_providers.add(edge.provider_id)
                    probes.append(probe)
                dynamic_remediations.extend(execution_issues)
                if edge.provider_record is None and edge.synthetic is not None:
                    candidate = edge.synthetic
                    dynamic_remediations.append(
                        Remediation(
                            f"no catalog provider declares capability {_XSLT_CAPABILITY!r} "
                            f"for stylesheet candidate {candidate.id}",
                            capabilities=(_XSLT_CAPABILITY,),
                        )
                    )
                if edge.synthetic is None:
                    available = (
                        ((probe, provider_context, adapter),)
                        if adapter is not None
                        and probe is not None
                        and provider_context is not None
                        else ()
                    )
                    owner = formula.formula.id if formula is not None else edge.transform_id
                    selected, failures, _needs_trusted = _select_transport(
                        edge.record,
                        available,
                        context.inspection,
                        owner=owner,
                        trusted=context.trusted,
                    )
                    if failures:
                        dynamic_remediations.extend(failures)
                    transport = selected
            step_transports.append(transport)
            adapter_transform = ProviderTransform(
                self.providers,
                edge.record,
                execution_context=ProviderExecutionContext(
                    resource_policy=self.resource_policy,
                    output_format=edge.output_format,
                    stylesheet=edge.stylesheet,
                ),
            )
            nodes[step_id] = TransformNode(
                step_id,
                source_node,
                adapter_transform,
                gates=gates,
                bindings=tuple(binding_nodes),
                views=tuple(view_nodes),
            )
            declared_mode = next(
                (mode for mode in edge.record.modes if mode.transport == transport),
                edge.record.modes[0],
            )
            requirement_ids = tuple(
                str(_requirement(self.catalog, reference).id)
                for reference in declared_mode.requirements
            )
            steps.append(
                RouteStep(
                    edge.transform_id,
                    edge.provider_id,
                    current,
                    edge.output_format,
                    edge.capability,
                    edge.fidelity,
                    edge.loss,
                    edge.cost,
                    edge.required_bindings,
                    edge.required_views,
                    requirement_ids,
                )
            )
            current = edge.output_format
            source_node = step_id
        if not skip_dynamic:
            route_transports = {
                edge.record.id: transport
                for edge, transport in zip(path, step_transports, strict=True)
                if edge.synthetic is None
            }
            catalog_edges = tuple(edge.record for edge in path if edge.synthetic is None)
            if formula is not None:
                route_closure = _closure(
                    self.catalog,
                    formula,
                    extensions=context.formula_extensions,
                    transforms=catalog_edges,
                    transports=route_transports,
                )
            else:
                route_closure = _transform_closure(
                    self.catalog, catalog_edges, transports=route_transports
                )
            route_resources = {resource.id: resource for resource in route_closure.resources}
            for edge in path:
                route_resources.update(
                    (resource.id, resource) for resource in edge.resources.values()
                )
            if formula is None:
                dynamic_remediations.extend(
                    context.inspection.available_resources(route_resources.values())
                )
            else:
                dynamic_remediations.extend(context.inspection.resources(route_resources.values()))
        plan = ProcessingPlan(_prune(nodes, source_node), source_node)
        static_remediations: list[Remediation] = []
        static_remediations.extend(structural_before_ports)
        if missing_bindings or missing_views:
            parts = []
            if missing_bindings:
                parts.append(
                    "missing required bindings: " + ", ".join(sorted(set(missing_bindings)))
                )
            if missing_views:
                parts.append("missing required views: " + ", ".join(sorted(set(missing_views))))
            static_remediations.append(Remediation("; ".join(parts)))
        static_remediations.extend(structural_after_ports)
        structural_remediation = _dedupe(static_remediations)
        # Local readiness is assessed only for a structurally eligible route:
        # no setup can make an ineligible route selectable.
        local_remediations = (
            () if structural_remediation else (*context.formula_issues, *dynamic_remediations)
        )
        remediation = _dedupe([*static_remediations, *local_remediations])
        candidate_id = self._route_id(context, path, gate_actions, target)
        self._static_blocked[candidate_id] = bool(structural_remediation)
        transports = tuple(step_transports)
        single_transport = transports[0] if transports and len(set(transports)) == 1 else None
        return RouteCandidate(
            candidate_id,
            "blocked" if remediation else "available",
            plan,
            tuple(steps),
            tuple(gate_nodes),
            tuple(probes),
            remediation,
            min(edge.fidelity_rank for edge in path),
            loss,
            total_cost,
            formula_id=None if formula is None else str(formula.formula.id),
            transport=single_transport,
            step_transports=transports,
            eligibility="ineligible" if structural_remediation else "eligible",
            structural_remediation=structural_remediation,
        )

    @staticmethod
    def _ports_missing(context: _Context, path: tuple[_Edge, ...]) -> bool:
        """Whether any edge names a required binding or view the profile lacks.

        Gate nodes added while building a route never share an ID with a
        binding or view node, so base-plan membership answers this before any
        step is built.
        """
        formula = context.formula
        for index, edge in enumerate(path):
            bindings = (
                (*formula.formula.required_bindings, *edge.required_bindings)
                if index == 0 and formula is not None
                else edge.required_bindings
            )
            for name in bindings:
                node_id = context.bindings.get(name)
                if node_id is None or (
                    not context.declared_only and node_id not in context.base_nodes
                ):
                    return True
            for name in edge.required_views:
                node_id = context.views.get(name)
                if node_id is None or (
                    not context.declared_only and node_id not in context.base_nodes
                ):
                    return True
        return False

    @staticmethod
    def _disabled_remediation(candidate: StylesheetCandidate) -> Remediation:
        kind = "fragment-only" if candidate.association.href.startswith("#") else "disabled"
        reason = candidate.unsupported_reason or "candidate is not enabled"
        return Remediation(
            f"{candidate.id}: stylesheet candidate is {kind} ({reason}); "
            "it will not be fetched or executed",
            capabilities=(_XSLT_CAPABILITY,),
        )

    def route_identity(
        self,
        document: PipelineDocument,
        *,
        profile=None,
        association_program: AssociationProgram | None = None,
        steps: Sequence[RouteStep] = (),
        gate_actions: Sequence[str] = (),
        target,
        formula=None,
        extension_policy: _PolicyInput = None,
    ) -> str:
        """Recompute a route ID from its claimed identity inputs.

        The document supplies the source identity, digest, base URI, and
        association processing instructions. When it carries a resource
        package, identity also covers every package member's logical URI,
        digest, and declared media type, sorted by logical URI so admission
        order does not change the ID; inputs without a package omit that
        component. ``profile`` is a resolved profile or profile record,
        ``steps`` the ordered route steps, and ``target`` the selected format.
        ``formula`` is the optional formula selection constraining the route.
        Provider availability, observed versions, and selected transports
        never enter the identity, so a recomputation over the same inputs
        yields the planning-time ID. ``extension_policy`` must match the
        selection used in planning.

        :raises RoutePlanningError: A transform record is invalid or a formula
            selection cannot be resolved.
        :raises TypeError: ``profile`` or ``target`` has an unsupported type.
        """
        resolved = self._resolve_profile(profile)
        resolved_formula = None
        if formula is not None:
            try:
                if isinstance(formula, ResolvedFormula):
                    if formula._catalog is not self.catalog:
                        raise CatalogDefinitionError("formula was resolved from another catalog")
                    resolved_formula = formula
                else:
                    resolved_formula = resolve_formula(self.catalog, formula)
            except (CatalogError, KeyError) as error:
                raise RoutePlanningError(
                    "route-blocked",
                    str(error),
                    remediation=Remediation(str(error)),
                ) from error
        transforms: list[tuple[CatalogId, CatalogId, StylesheetCandidate | None]] = []
        for step in steps:
            synthetic = None
            if association_program is not None:
                try:
                    self.catalog.get(step.transform_id)
                except (CatalogError, KeyError):
                    synthetic = next(
                        (
                            candidate
                            for candidate in association_program.stylesheets
                            if candidate.id == step.transform_id.name
                        ),
                        None,
                    )
            transforms.append((step.transform_id, step.provider_id, synthetic))
        try:
            extensions = self._extension_identity(resolved, resolved_formula, extension_policy)
        except CatalogDefinitionError as error:
            raise RoutePlanningError(
                "route-blocked",
                str(error),
                remediation=Remediation(str(error)),
            ) from error
        return self._identity(
            document,
            resolved,
            association_program,
            transforms,
            list(gate_actions),
            target,
            formula=resolved_formula,
            extensions=extensions,
        )

    def _route_id(
        self,
        context: _Context,
        path: tuple[_Edge, ...],
        gate_actions: list[str],
        target: FormatRef,
    ) -> str:
        transforms = [(edge.transform_id, edge.provider_id, edge.synthetic) for edge in path]
        return self._identity(
            context.document,
            context.profile,
            context.program,
            transforms,
            gate_actions,
            target,
            formula=context.formula,
            extensions=context.extensions,
        )

    def _formula_identity(
        self,
        formula: ResolvedFormula,
        transforms: list[tuple[CatalogId, CatalogId, StylesheetCandidate | None]],
    ) -> dict[str, object]:
        formula_record = formula.formula
        resources = sorted(
            [
                name,
                str(record.id),
                record.sha256,
                record.archive_entry,
                record.entry_sha256,
            ]
            for name, record in formula.resources.items()
        )
        steps: list[object] = []
        for transform_id, _provider_id, synthetic in transforms:
            if synthetic is not None:
                continue
            try:
                record = self.catalog.get(transform_id)
            except (CatalogError, KeyError):
                continue
            if not isinstance(record, TransformRecord):
                continue
            resolved_resources = _transform_resources(self.catalog, record, formula.resources)
            steps.append(
                [
                    str(transform_id),
                    list(record.preserves),
                    sorted(
                        [
                            name,
                            str(resource.id),
                            resource.sha256,
                            resource.archive_entry,
                            resource.entry_sha256,
                        ]
                        for name, resource in resolved_resources.items()
                    ),
                ]
            )
        return {
            "id": str(formula_record.id),
            "input": str(_target(self.catalog, formula_record.input).id),
            "output": str(_target(self.catalog, formula_record.output).id),
            "profile": None if formula.profile is None else str(formula.profile.id),
            "required_bindings": list(formula_record.required_bindings),
            "guarantees": list(formula_record.guarantees),
            "preserves": list(formula_record.preserves),
            "requirements": sorted(str(record.id) for record in formula.requirements.values()),
            "resources": resources,
            "transforms": steps,
        }

    def _identity(
        self,
        document: PipelineDocument,
        profile: ResolvedProfile | None,
        program: AssociationProgram | None,
        transforms: list[tuple[CatalogId, CatalogId, StylesheetCandidate | None]],
        gate_actions: Sequence[str],
        target,
        *,
        formula: ResolvedFormula | None = None,
        extensions: str = "",
    ) -> str:
        source = document.provenance.source
        payload: dict[str, object] = {
            "source_id": source.source_id,
            "source_sha256": source.sha256,
            "base_uri": source.base_uri,
            "pis": self._pis(document),
            "profile": (
                [str(profile.base_id), profile.overlay_sha256] if profile is not None else None
            ),
            "validations": [
                [
                    item.id,
                    item.resolved_uri,
                    _evidence(item, "final_uri"),
                    _evidence(item, "content_sha256"),
                    _evidence(item, "record_id"),
                ]
                for item in (program.validations if program is not None else ())
            ],
            "stylesheets": [
                [
                    item.id,
                    item.resolved_uri,
                    item.content_sha256,
                    _evidence(item, "final_uri"),
                    _evidence(item, "content_sha256"),
                    _evidence(item, "record_id"),
                    item.enabled,
                ]
                for item in (program.stylesheets if program is not None else ())
            ],
            "transforms": [
                [
                    str(transform_id),
                    str(provider_id),
                    synthetic.id if synthetic is not None else None,
                    synthetic.resolved_uri if synthetic is not None else None,
                    _evidence(synthetic, "content_sha256") if synthetic is not None else None,
                ]
                for transform_id, provider_id, synthetic in transforms
            ],
            "gates": list(gate_actions),
            "target": _format_key(_as_format(target)),
        }
        if document.resources is not None:
            members = sorted(document.resources.resources, key=lambda member: member.uri)
            payload["package_members"] = [
                [member.uri, member.sha256, member.media_type] for member in members
            ]
        if formula is not None:
            payload["formula"] = self._formula_identity(formula, transforms)
        if extensions:
            payload["extensions"] = extensions
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8", errors="surrogatepass")
        return f"{route_prefix(formula is not None)}{hashlib.sha256(encoded).hexdigest()}"

    @staticmethod
    def _pis(document: PipelineDocument) -> list[list[str]]:
        try:
            node = document.tree
        except TypeError:
            return []
        return [
            [child.target, child.string_value]
            for child in node.document.descendants
            if child.target in _ASSOCIATION_TARGETS
        ]
