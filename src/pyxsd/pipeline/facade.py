"""Public entry point for checked processing plans."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import gettempdir
from typing import TYPE_CHECKING, Any, Literal, cast, final

import pyxsd as _pyxsd
import pyxsd.pipeline as _pipeline

if TYPE_CHECKING:
    from pyxsd.associations.compiler import AssociationCompiler
    from pyxsd.associations.model import AssociationProgram, AssociationSettings
    from pyxsd.catalog.ids import CatalogId, CatalogRef
    from pyxsd.catalog.overlays import ResolvedProfile
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.records import FormulaRecord, ImplementationRecord
    from pyxsd.extension_policy import _PolicyInput
    from pyxsd.pipeline._formula_setup import _FormulaChain, _FormulaSetup
    from pyxsd.pipeline.errors import Remediation
    from pyxsd.pipeline.formats import FormatCandidate, FormatRegistry, FormatSelection
    from pyxsd.pipeline.routes import RouteCandidate, RoutePlanner, RouteStep
    from pyxsd.pipeline.values import FormatRef
    from pyxsd.providers.base import ProviderProbe

__all__ = ["Pipeline"]


@dataclass(frozen=True, slots=True)
class _RouteContext:
    target: FormatRef
    profile: ResolvedProfile | None
    program: AssociationProgram | None
    steps: tuple[RouteStep, ...]
    formula: _FormulaChain | None = None
    # ``Any`` keeps dataclass annotation evaluation from importing the routes
    # module (and the whole processing stack) when ``Pipeline`` is loaded.
    draft: Any = None
    extension_policy: _PolicyInput = None


@final
class Pipeline:
    """Build and run processing plans with optional catalog-backed operations.

    The resource policy must expose callable ``read`` and ``parse`` methods.
    The facade keeps it by identity and does not invoke it at construction.
    An optional catalog, provider registry, format registry, and action
    adapter registry enable inspection, catalog compilation, and typed
    routes; a pipeline without them keeps the original builder, NVDL
    compilation, and ``run`` behavior.
    """

    __slots__ = (
        "_actions",
        "_association_compiler_cache",
        "_catalog",
        "_composed_policy",
        "_contexts",
        "_formats",
        "_planner",
        "_policy",
        "_providers",
        "_trusted_formula_probes",
    )

    def __init__(
        self,
        *,
        resource_policy: _pyxsd.ResourcePolicy | None = None,
        catalog=None,
        providers=None,
        formats=None,
        actions=None,
        _trusted_formula_probes: bool = True,
    ) -> None:
        if resource_policy is not None:
            from pyxsd.pipeline.adapters import AdapterContext

            AdapterContext("pipeline", resource_policy=resource_policy)
        if catalog is not None:
            from pyxsd.catalog.registry import Catalog

            if not isinstance(catalog, Catalog):
                raise TypeError("catalog must be a Catalog")
        if providers is not None:
            from pyxsd.providers.registry import ProviderRegistry

            if not isinstance(providers, ProviderRegistry):
                raise TypeError("providers must be a ProviderRegistry")
        if formats is not None:
            from pyxsd.pipeline.formats import FormatRegistry

            if not isinstance(formats, FormatRegistry):
                raise TypeError("formats must be a FormatRegistry")
        if actions is not None:
            from pyxsd.pipeline.actions import ActionAdapterRegistry

            if not isinstance(actions, ActionAdapterRegistry):
                raise TypeError("actions must be an ActionAdapterRegistry")
        self._policy = resource_policy
        self._catalog = catalog
        self._providers = providers
        self._trusted_formula_probes = _trusted_formula_probes
        self._formats: FormatRegistry | None = formats
        self._actions = actions
        self._planner: RoutePlanner | None = None
        self._composed_policy: CatalogResourcePolicy | None = None
        self._association_compiler_cache: AssociationCompiler | None = None
        self._contexts: dict[str, _RouteContext] = {}

    def builder(self) -> _pipeline.PlanBuilder:
        """Return a new builder for authoring a checked processing plan."""
        from pyxsd.pipeline.plans import PlanBuilder

        return PlanBuilder()

    def compile(
        self,
        source: object,
        *,
        document: _pipeline.PipelineDocument | None = None,
        extension_policy: _pyxsd.ExtensionPolicy | Literal["off"] | None = None,
        **options: object,
    ) -> _pipeline.ProcessingPlan:
        """Compile a supported program into a processing plan.

        An ``NvdlProgram`` delegates to its ``compile_plan(document)``; the
        only accepted option is ``dispatch``. An ``AssociationProgram`` is
        already compiled and is consumed as-is; association settings belong
        to the association compiler and are never accepted here. A
        ``ResolvedProfile`` or a catalog reference that resolves to a
        profile compiles through the profile compiler under this pipeline's
        catalog policy. ``extension_policy`` selects behavior for catalog
        validation actions. Every non-NVDL source requires ``document``. The
        NVDL check is a local import so this module gains no import cycle
        with ``pyxsd.nvdl``.

        :raises ~pyxsd.pipeline.errors.PlanDefinitionError: A program is
            compiled without a document, or an action factory cannot accept
            a selected extension workflow.
        :raises ~pyxsd.pipeline.routes.RoutePlanningError: A catalog-backed
            source was compiled without a catalog, or a profile cannot be
            combined with independent association validations.
        :raises ~pyxsd.catalog.errors.CatalogDefinitionError: A catalog
            extension selection is invalid or incompatible.
        :raises TypeError: The source is unsupported, or an option is not
            documented for the source type.
        """
        from pyxsd.associations.model import AssociationProgram
        from pyxsd.catalog.overlays import ResolvedProfile
        from pyxsd.nvdl.compiler import NvdlProgram
        from pyxsd.pipeline.errors import PlanDefinitionError

        if isinstance(source, NvdlProgram):
            if extension_policy is not None:
                raise TypeError("extension_policy requires a catalog profile")
            if document is None:
                raise PlanDefinitionError(
                    "compiling an NvdlProgram requires a document; "
                    "pass document=... to Pipeline.compile()"
                )
            dispatch = options.pop("dispatch", None)
            if options:
                raise TypeError(
                    f"unexpected compile options for an NvdlProgram: {', '.join(sorted(options))}"
                )
            return source.compile_plan(document, dispatch=dispatch)  # type: ignore[arg-type]
        if isinstance(source, AssociationProgram):
            if document is None:
                raise PlanDefinitionError(
                    "compiling an AssociationProgram requires a document; "
                    "pass document=... to Pipeline.compile()"
                )
            if options:
                raise TypeError(
                    "unexpected compile options for an AssociationProgram: "
                    f"{', '.join(sorted(options))}"
                )
            return self._compile_program(source, document, extension_policy=extension_policy)
        if isinstance(source, ResolvedProfile):
            if document is None:
                raise PlanDefinitionError(
                    "compiling a ResolvedProfile requires a document; "
                    "pass document=... to Pipeline.compile()"
                )
            if options:
                raise TypeError(
                    "unexpected compile options for a ResolvedProfile: "
                    f"{', '.join(sorted(options))}"
                )
            return self._compile_profile(source, document, extension_policy=extension_policy)
        from pyxsd.catalog.ids import CatalogId, CatalogRef

        if isinstance(source, (CatalogRef, CatalogId)):
            if document is None:
                raise PlanDefinitionError(
                    "compiling a catalog profile requires a document; "
                    "pass document=... to Pipeline.compile()"
                )
            if options:
                raise TypeError(
                    "unexpected compile options for a catalog profile: "
                    f"{', '.join(sorted(options))}"
                )
            return self._compile_profile(
                self._resolve_catalog_profile(source), document, extension_policy=extension_policy
            )
        raise TypeError(
            f"unsupported compile source {type(source).__name__!r}: "
            "Pipeline.compile accepts an NvdlProgram, AssociationProgram, "
            "ResolvedProfile, or catalog profile reference"
        )

    def inspect(
        self,
        document: _pipeline.PipelineDocument,
        *,
        source_format: _pipeline.FormatRef | None = None,
        association_settings: AssociationSettings | None = None,
    ) -> _pipeline.Inspection:
        """Inspect a document's formats and associations without executing it.

        Association settings default to ``INSPECT`` semantics, which
        report document associations with zero associated-resource reads.
        A declared ``source_format`` returns one explicit selection;
        otherwise every inferred candidate needs an explicit choice.

        :raises ValueError: An association mode other than ``INSPECT`` or
            ``OFF`` was requested.
        """
        from pyxsd.associations.model import AssociationSettings

        settings = AssociationSettings() if association_settings is None else association_settings
        return self._formats_registry().inspect(
            document, source_format=source_format, association_settings=settings
        )

    def routes(
        self,
        document: _pipeline.PipelineDocument,
        target: FormatRef | FormatCandidate | FormatSelection,
        *,
        source: FormatRef | FormatCandidate | FormatSelection,
        profile: object = None,
        association_settings: AssociationSettings | None = None,
        association_program: AssociationProgram | None = None,
        preferences: _pipeline.RoutePreferences | None = None,
        formula: str | CatalogId | CatalogRef | FormulaRecord | None = None,
        implementation: str | CatalogId | CatalogRef | ImplementationRecord | None = None,
        extension_policy: _pyxsd.ExtensionPolicy | Literal["off"] | None = None,
    ) -> _pipeline.RouteSet:
        """Enumerate ranked available and blocked routes to ``target``.

        ``source`` is an explicit format selection value. Association
        settings default to ``OFF``; ``INSPECT``, ``ADDITIVE``, and
        ``DOCUMENT`` modes compile an association program for this document
        under the explicit settings. A supplied ``association_program`` is
        consumed as-is and cannot be combined with enabled settings.
        Planning never executes a transform or fetches a resource.

        When ``formula`` is supplied, only its authored implementation
        chains are considered, with the formula's profile as the default.
        Pass ``implementation`` with ``formula`` to select one such chain.
        The selected eligible transport is advisory until a run rechecks it.
        ``extension_policy`` contributes the per-action selection to route identity.

        :raises ~pyxsd.pipeline.routes.RoutePlanningError: No catalog is
            configured, the search budget was exhausted, or a transform
            record is invalid.
        :raises TypeError: ``source``, ``target``, or ``profile`` has an
            unsupported type.
        """
        planner = self._planner_required()
        if formula is not None or implementation is not None:
            return self._formula_routes(
                document,
                target,
                source=source,
                profile=profile,
                association_settings=association_settings,
                association_program=association_program,
                preferences=preferences,
                formula=formula,
                implementation=implementation,
                extension_policy=extension_policy,
            )
        resolved = self._resolve_profile(profile)
        settings = self._settings_or_off(association_settings)
        program = self._association_program(document, resolved, settings, association_program)
        effective = (
            program.profile if (program is not None and program.profile is not None) else resolved
        )
        target_format = self._as_format(target)
        result = planner.routes(
            document,
            target_format,
            source=source,
            profile=effective,
            preferences=preferences,
            association_program=program,
            association_settings=settings,
            extension_policy=extension_policy,
        )
        for candidate in (*result.available, *result.blocked):
            self._contexts[candidate.id] = _RouteContext(
                target=target_format,
                profile=effective,
                program=program,
                steps=candidate.steps,
                extension_policy=extension_policy,
            )
        return result

    def _formula_routes(
        self,
        document,
        target,
        *,
        source,
        profile,
        association_settings,
        association_program=None,
        preferences=None,
        formula=None,
        implementation=None,
        route_id=None,
        extension_policy=None,
    ) -> _pipeline.RouteSet:
        from pyxsd.catalog.errors import CatalogError
        from pyxsd.catalog.formulas import _formula_extensions, _target, resolve_formula
        from pyxsd.catalog.records import FormatRecord, ImplementationRecord
        from pyxsd.pipeline._formula_setup import (
            _expand_formula,
            _formula_route_key,
            _offline_policy,
        )
        from pyxsd.pipeline.errors import Remediation
        from pyxsd.pipeline.routes import (
            RoutePlanningError,
            RoutePreferences,
            _compatible,
            _ranked_routes,
            _record_format,
        )

        catalog = self._require_catalog()
        planner = self._planner_required()
        if formula is None and implementation is not None:
            raise RoutePlanningError(
                "formula-selection-invalid", "implementation requires a formula selection"
            )
        selected = implementation
        if formula is None:
            assert route_id is not None
            selected = next(
                (
                    record
                    for record in catalog.records.values()
                    if isinstance(record, ImplementationRecord)
                    and route_id.startswith(_formula_route_key(record.id))
                ),
                None,
            )
            if selected is None:
                return _pipeline.RouteSet()
            formula = _target(catalog, selected.formula).id
        try:
            resolved = resolve_formula(catalog, formula)
            if selected is not None and not isinstance(selected, ImplementationRecord):
                selected = catalog.resolve(selected)
        except (CatalogError, KeyError) as error:
            raise RoutePlanningError("formula-selection-invalid", str(error)) from error
        if selected is not None and not any(item is selected for item in resolved.implementations):
            raise RoutePlanningError(
                "formula-selection-invalid",
                f"{implementation} does not implement {resolved.formula.id}",
            )

        record = resolved.formula
        prefs = RoutePreferences() if preferences is None else preferences
        remaining = prefs.max_expansions
        settings = self._settings_or_off(association_settings)
        target_format = self._as_format(target)
        source_format = self._as_format(source)
        ports_match = _compatible(
            source_format, _record_format(cast(FormatRecord, _target(catalog, record.input)))
        ) and _compatible(
            target_format, _record_format(cast(FormatRecord, _target(catalog, record.output)))
        )
        if not ports_match:
            if route_id is not None:
                return _pipeline.RouteSet()
            raise RoutePlanningError(
                "formula-selection-invalid",
                f"{record.id} does not connect the selected source and target formats",
            )
        offline = _offline_policy(planner.resource_policy)
        candidates = []
        contexts = {}
        for item in resolved.implementations:
            if selected is not None and item is not selected:
                continue
            if route_id is not None and not route_id.startswith(_formula_route_key(item.id)):
                continue
            chain, remaining = _expand_formula(catalog, resolved, item, remaining)
            if chain is None:
                raise RoutePlanningError(
                    "route-search-limit",
                    f"expanding {item.id} exceeded max_expansions={prefs.max_expansions}",
                    remediation=Remediation(
                        "Increase max_expansions or shorten the implementation."
                    ),
                )
            base_profile = self._resolve_profile(
                chain.input_profile(catalog) if profile is None else profile
            )
            program = self._association_program(
                document, base_profile, settings, association_program, policy=offline
            )
            effective = (
                program.profile
                if program is not None and program.profile is not None
                else base_profile
            )
            extension_error = None
            try:
                chain = replace(
                    chain,
                    extensions=_formula_extensions(
                        catalog, resolved, item, extension_policy, profile=effective
                    ),
                )
            except CatalogError as error:
                extension_error = Remediation(str(error))
            draft = planner._formula_candidate(
                document,
                target_format,
                source_format,
                effective,
                program,
                chain,
                prefs,
                extension_error,
            )
            if route_id is not None and draft.id != route_id:
                continue
            context = _RouteContext(
                target_format, effective, program, draft.steps, chain, draft, extension_policy
            )
            contexts[draft.id] = context
            candidates.append(
                self._check_formula_route(draft, context) if route_id is None else draft
            )
        result = _ranked_routes(candidates, prefs)
        for candidate in (*result.available, *result.blocked):
            self._contexts[candidate.id] = contexts[candidate.id]
        return result

    def _select_route(
        self,
        route_id,
        document,
        target,
        *,
        source,
        profile,
        association_settings,
        formula,
        implementation,
        extension_policy=None,
    ) -> _pipeline.RouteCandidate:
        from pyxsd.pipeline._formula_setup import _FORMULA_ROUTE_PREFIX
        from pyxsd.pipeline.errors import Remediation
        from pyxsd.pipeline.routes import RoutePlanningError

        if (
            formula is not None
            or implementation is not None
            or route_id.startswith(_FORMULA_ROUTE_PREFIX)
        ):
            found = self._formula_routes(
                document,
                target,
                source=source,
                profile=profile,
                association_settings=association_settings,
                formula=formula,
                implementation=implementation,
                route_id=route_id,
                extension_policy=extension_policy,
            )
        else:
            found = self.routes(
                document,
                target,
                source=source,
                profile=profile,
                association_settings=association_settings,
                extension_policy=extension_policy,
            )
        for candidate in (*found.available, *found.blocked):
            if candidate.id == route_id:
                return candidate
        raise RoutePlanningError(
            "route-unknown",
            f"route {route_id!r} is not among the routes reconstructed for this document",
            remediation=Remediation(
                "Run pipeline routes with the same format, profile, hint, group, base "
                "and catalog settings and pass one of the returned route IDs."
            ),
        )

    def _acquire_formula_route(self, chain: _FormulaChain) -> tuple[Remediation, ...]:
        from pyxsd.pipeline._formula_setup import _acquire_formula_resources

        planner = self._planner_required()
        policy = planner.resource_policy
        if policy.catalog is not self._catalog:
            return ()
        return _acquire_formula_resources(chain, policy)

    def _prepare_formula_route(self, chain: _FormulaChain, *, refresh: bool) -> _FormulaSetup:
        from pyxsd.pipeline._formula_setup import _FormulaSetup, _prepare_formula
        from pyxsd.pipeline.errors import Remediation

        planner = self._planner_required()
        policy = planner.resource_policy
        if policy.catalog is not self._catalog:
            return _FormulaSetup(
                (), (), (Remediation("Use a resource policy belonging to the selected catalog."),)
            )
        return _prepare_formula(
            chain, planner.providers, policy, trusted=self._trusted_formula_probes, refresh=refresh
        )

    def _check_formula_route(
        self, draft: _pipeline.RouteCandidate, context: _RouteContext
    ) -> _pipeline.RouteCandidate:
        if draft.status == "blocked":
            return draft
        assert context.formula is not None
        setup = self._prepare_formula_route(context.formula, refresh=False)
        return replace(
            draft,
            status="blocked" if setup.remediation else "available",
            probes=setup.probes,
            remediation=setup.remediation,
            transport=setup.transport,
        )

    def run_route(
        self,
        route: _pipeline.RouteCandidate,
        document: _pipeline.PipelineDocument,
        *,
        destinations: Mapping[str, _pipeline.Destination] | None = None,
        extension_policy: _pyxsd.ExtensionPolicy | Literal["off"] | None = None,
    ) -> _pipeline.PipelineResult:
        """Execute one available route returned by :meth:`routes`.

        The candidate identity is verified against ``document`` and the
        executable plan is rematerialized through the profile and
        association compilers under this pipeline's authorized policy;
        draft planning nodes never execute. Destinations are preflighted
        before the first transform. If given, ``extension_policy`` must
        resolve to the same behavior as the planned route.

        :raises ~pyxsd.pipeline.routes.RoutePlanningError: The route is
            blocked, unknown to this pipeline, or no longer matches the
            document.
        :raises ~pyxsd.pipeline.errors.DestinationError: The destinations
            do not match the plan's sink keys.
        """
        from pyxsd.pipeline.errors import Remediation
        from pyxsd.pipeline.routes import RoutePlanningError

        if not isinstance(route, _pipeline.RouteCandidate):
            raise TypeError("route must be a RouteCandidate")
        context = self._contexts.get(route.id)
        if context is None:
            raise RoutePlanningError(
                "route-unknown",
                f"route {route.id!r} was not produced by this pipeline's routes()",
                remediation=Remediation(
                    "Call Pipeline.routes() on this Pipeline and pass one of "
                    "the returned candidates to run_route()."
                ),
            )
        if extension_policy is not None:
            context = replace(context, extension_policy=extension_policy)
        return self._execute_candidate(route, document, destinations=destinations, context=context)

    def run_transforms(
        self,
        document: _pipeline.PipelineDocument,
        transforms,
        *,
        source: FormatRef | FormatCandidate | FormatSelection,
        profile: object = None,
        association_settings: AssociationSettings | None = None,
        association_program: AssociationProgram | None = None,
        destinations: Mapping[str, _pipeline.Destination] | None = None,
    ) -> _pipeline.PipelineResult:
        """Execute exactly the named ordered transform chain.

        The chain is verified through the typed planner's exact path and
        shares route execution and provenance with :meth:`run_route`. No
        generic ranking, alternative search, or provider substitution
        occurs; a generic target is never executed merely because one
        candidate exists.

        :raises ~pyxsd.pipeline.routes.RoutePlanningError: With code
            ``transform-chain-invalid`` for an empty, misordered, or
            incompatible chain, or ``route-blocked`` when a named provider
            is unavailable.
        """
        if isinstance(transforms, (str, bytes)):
            raise TypeError("transforms must be a sequence of catalog references, not one string")
        planner = self._planner_required()
        resolved = self._resolve_profile(profile)
        settings = self._settings_or_off(association_settings)
        program = self._association_program(document, resolved, settings, association_program)
        effective = (
            program.profile if (program is not None and program.profile is not None) else resolved
        )
        candidate = planner.exact(
            transforms,
            source=source,
            document=document,
            profile=effective,
            association_program=program,
            association_settings=settings,
        )
        context = _RouteContext(
            target=candidate.steps[-1].output_format,
            profile=effective,
            program=program,
            steps=candidate.steps,
        )
        return self._execute_candidate(
            candidate, document, destinations=destinations, context=context
        )

    def run(
        self,
        plan: _pipeline.ProcessingPlan,
        document: _pipeline.PipelineDocument,
        *,
        destinations: Mapping[str, _pipeline.Destination] | None = None,
        extension_policy: _pyxsd.ExtensionPolicy | Literal["off"] | None = None,
    ) -> _pipeline.PipelineResult:
        """Execute the plan once with the supplied destinations.

        Invalidity is returned as a result. An operational failure raises
        :class:`~pyxsd.pipeline.errors.PipelineExecutionError` with a partial
        result. Supplying a non-off ``extension_policy`` is unsupported for a
        plain plan without captured extension evidence.

        :raises TypeError: ``plan`` is not a processing plan.
        :raises ~pyxsd.pipeline.errors.PlanDefinitionError: A non-off
            ``extension_policy`` was supplied for a plain plan.
        """
        from pyxsd.pipeline.errors import PlanDefinitionError
        from pyxsd.pipeline.executor import execute_plan

        if not isinstance(plan, _pipeline.ProcessingPlan):
            raise TypeError("plan must be a ProcessingPlan")
        selection = plan._extension_selection
        if selection is not None or (extension_policy is not None and extension_policy != "off"):
            from pyxsd.catalog.formulas import _profile_extensions
            from pyxsd.catalog.lock import _extension_text

            if selection is None:
                raise PlanDefinitionError("extension_policy requires a catalog-compiled profile")
            from pyxsd.catalog.errors import CatalogError
            from pyxsd.catalog.extension_resolution import _policy

            catalog = self._require_catalog()
            if _extension_text(catalog, selection.rows) != selection.evidence:
                raise PlanDefinitionError("the extension selection differs from the compiled plan")
            requested = selection.policy if extension_policy is None else extension_policy
            try:
                current = _profile_extensions(catalog, selection.profile, requested)
            except CatalogError as error:
                raise PlanDefinitionError(
                    f"the extension selection differs from the compiled plan: {error}"
                ) from error
            if current:
                if _extension_text(catalog, current) != selection.evidence:
                    raise PlanDefinitionError(
                        "the extension selection differs from the compiled plan"
                    )
            elif selection.rows:
                effective = _policy(requested)
                if any(row.policy != effective for row in selection.rows):
                    raise PlanDefinitionError(
                        "the extension selection differs from the compiled plan"
                    )
        return execute_plan(plan, document, resource_policy=self._policy, destinations=destinations)

    def _execute_candidate(self, candidate, document, *, destinations, context):
        from pyxsd.catalog.errors import CatalogDefinitionError
        from pyxsd.catalog.formulas import _formula_extensions
        from pyxsd.pipeline.errors import PipelineExecutionError, Remediation
        from pyxsd.pipeline.executor import _Run, execute_plan
        from pyxsd.pipeline.routes import RoutePlanningError

        formula = context.formula
        if formula is None and candidate.status != "available":
            raise self._blocked_error(candidate)
        if candidate.steps != context.steps or (
            formula is not None
            and (candidate.formula_id, candidate.implementation_id) != formula.selection
        ):
            raise RoutePlanningError(
                "route-identity-mismatch",
                f"route {candidate.id} steps do not match the selected route",
                remediation=Remediation(
                    "Re-run Pipeline.routes() for the current document, source "
                    "selection, profile, and target, then run the selected route."
                ),
            )
        if context.draft is not None:
            candidate = cast("RouteCandidate", context.draft)
        if candidate.status != "available":
            raise self._blocked_error(candidate)
        gate_actions = tuple(candidate.plan.nodes[gate].action for gate in candidate.gates)
        try:
            if formula is not None:
                formula = replace(
                    formula,
                    extensions=_formula_extensions(
                        self._require_catalog(),
                        formula.resolved,
                        formula.root,
                        context.extension_policy,
                        profile=context.profile,
                    ),
                )
            actual = self._planner_required().route_identity(
                document,
                profile=context.profile,
                association_program=context.program,
                steps=candidate.steps,
                gate_actions=gate_actions,
                target=context.target,
                _formula=formula,
                extension_policy=context.extension_policy,
            )
        except CatalogDefinitionError as error:
            raise RoutePlanningError(
                "route-blocked", str(error), remediation=Remediation(str(error))
            ) from error
        if actual != candidate.id:
            raise RoutePlanningError(
                "route-identity-mismatch",
                f"route {candidate.id} does not match the supplied document",
                remediation=Remediation(
                    "Re-run Pipeline.routes() for the current document, source "
                    "selection, profile, and target, then run the selected route."
                ),
            )
        setup = None
        if formula is not None:
            acquisition = self._acquire_formula_route(formula)
            setup = self._prepare_formula_route(formula, refresh=True)
            remediation = tuple(dict.fromkeys((*acquisition, *setup.remediation)))
            if remediation:
                raise self._blocked_error(
                    replace(candidate, remediation=remediation),
                    requires_trusted=setup.requires_trusted,
                )
        _Run(candidate.plan, document, self._policy).preflight(destinations)
        plan, collector = self._rematerialize(candidate, document, context, setup=setup)
        if setup is not None:
            try:
                result = execute_plan(
                    plan, document, resource_policy=setup.policy, destinations=destinations
                )
            except PipelineExecutionError as error:
                error.partial_result = self._route_result(
                    error.partial_result, candidate, collector, setup
                )
                raise
        else:
            result = self.run(plan, document, destinations=destinations)
        return self._route_result(result, candidate, collector, setup)

    @staticmethod
    def _route_result(result, candidate, collector, setup):
        probes = list(candidate.probes)
        for probe in collector:
            if probe not in probes:
                probes.append(probe)
        intermediates = (
            candidate.steps[0].input_format,
            *(step.output_format for step in candidate.steps),
        )
        provenance = replace(
            result.provenance,
            route_id=candidate.id,
            intermediate_formats=intermediates,
            provider_probes=tuple(probes),
        )
        if setup is not None:
            provenance = replace(
                provenance,
                formula_id=candidate.formula_id,
                implementation_id=candidate.implementation_id,
                transform_ids=tuple(str(step.transform_id) for step in candidate.steps),
                formula_resources=setup.resources,
                transport=setup.transport,
                step_transports=tuple(step.transport for step in setup.steps),
            )
        return replace(result, provenance=provenance)

    @staticmethod
    def _blocked_error(candidate, *, requires_trusted: bool = False):
        from pyxsd.pipeline.errors import Remediation
        from pyxsd.pipeline.routes import RoutePlanningError

        detail = "; ".join(item.summary for item in candidate.remediation) or "route is blocked"
        return RoutePlanningError(
            "route-blocked",
            f"route {candidate.id} is blocked: {detail}",
            remediation=Remediation(detail),
            _requires_trusted=requires_trusted,
        )

    def _rematerialize(self, candidate, document, context, *, setup: _FormulaSetup | None = None):
        from pyxsd.pipeline.plans import ProcessingPlan, SinkNode, TransformNode
        from pyxsd.pipeline.providers import ProviderTransform
        from pyxsd.pipeline.routes import _prune

        base_plan = None
        policy = None if setup is None else setup.policy
        extensions = context.formula.extensions if context.formula is not None else None
        if context.program is not None:
            program = context.program
            if program.profile is None and context.profile is not None:
                program = replace(program, profile=context.profile)
            base_plan = self._compile_program(
                program,
                document,
                policy=policy,
                extension_policy=context.extension_policy,
                extensions=extensions,
            )
        elif context.profile is not None:
            base_plan = self._compile_profile(
                context.profile,
                document,
                policy=policy,
                extension_policy=context.extension_policy,
                extensions=extensions,
            )
        nodes = {}
        if base_plan is not None:
            nodes = {
                node_id: node
                for node_id, node in base_plan.nodes.items()
                if not isinstance(node, SinkNode)
            }
        for gate_id in candidate.gates:
            nodes[gate_id] = candidate.plan.nodes[gate_id]
        collector: list[ProviderProbe] = []
        prepared = iter(reversed(setup.steps)) if setup is not None else None
        node = candidate.plan.nodes[candidate.plan.terminal]
        while True:
            transform = cast(TransformNode, node)
            adapter = cast(ProviderTransform, transform.adapter)
            resources = adapter.resources
            execution = replace(adapter.execution_context, collect_probe=collector.append)
            snapshot = None
            stylesheet = adapter.record.settings.get("stylesheet")
            if prepared is not None:
                step = next(prepared)
                resources = step.resources
                snapshot = step.snapshot
                execution = replace(execution, transport=step.transport)
            elif isinstance(stylesheet, str):
                # Planning never fetches; a catalog stylesheet resource is
                # resolved and verified only now, under the caller's policy.
                from pyxsd.catalog.ids import CatalogRef

                policy = self._catalog_policy_required()
                fetched = self._require_catalog().fetch(
                    [CatalogRef.parse(stylesheet, adapter.record.namespace)],
                    policy.store,
                    policy,
                )
                resources = {"stylesheet": fetched[0]}
            rebuilt = ProviderTransform(
                adapter.registry,
                adapter.record,
                resources=resources,
                execution_context=execution,
                _snapshot=snapshot,
            )
            nodes[transform.id] = replace(transform, adapter=rebuilt)
            if transform.source == "input":
                break
            node = candidate.plan.nodes[transform.source]
        plan = ProcessingPlan(_prune(nodes, candidate.plan.terminal), candidate.plan.terminal)
        if base_plan is not None and base_plan._extension_selection is not None:
            plan = plan._with_selection(base_plan._extension_selection)
        return plan, collector

    def _compile_profile(
        self,
        profile,
        document,
        *,
        policy: CatalogResourcePolicy | None = None,
        extension_policy: _PolicyInput = None,
        extensions=None,
    ):
        from pyxsd.catalog.formulas import _profile_extensions
        from pyxsd.pipeline.actions import ProfileCompiler

        policy = self._catalog_policy_required() if policy is None else policy
        selection = (
            _profile_extensions(policy.catalog, profile, extension_policy)
            if extensions is None
            else tuple(extensions)
        )
        return ProfileCompiler(
            resource_policy=policy,
            actions=self._actions_registry(),
        ).compile(
            profile,
            document=document,
            extensions=selection,
            extension_policy=extension_policy,
        )

    def _compile_program(
        self,
        program,
        document,
        *,
        policy: CatalogResourcePolicy | None = None,
        extension_policy: _PolicyInput = None,
        extensions=None,
    ):
        from pyxsd.catalog.formulas import _profile_extensions
        from pyxsd.pipeline.actions import AssociationPlanCompiler
        from pyxsd.pipeline.errors import PlanDefinitionError

        selection: tuple = ()
        if program.profile is not None:
            selection = (
                _profile_extensions(self._require_catalog(), program.profile, extension_policy)
                if extensions is None
                else tuple(extensions)
            )
        elif extension_policy is not None and extension_policy != "off":
            raise PlanDefinitionError("extension_policy requires a catalog profile")
        elif extensions:
            raise PlanDefinitionError("extension selections require a catalog profile")
        self._check_program_terminal(program, document)
        return AssociationPlanCompiler(
            resource_policy=self._program_policy(program) if policy is None else policy,
            actions=self._actions_registry(),
        ).compile(
            program,
            document=document,
            extensions=selection,
            extension_policy=extension_policy,
        )

    def _check_program_terminal(self, program, document) -> None:
        profile = program.profile
        if profile is None or not program.validations or not profile.actions:
            return
        from pyxsd.pipeline.actions import ProfileCompiler
        from pyxsd.pipeline.errors import Remediation
        from pyxsd.pipeline.plans import GroupNode, SinkNode, TransformNode, ValidateNode
        from pyxsd.pipeline.routes import RoutePlanningError

        draft = ProfileCompiler(
            resource_policy=self._catalog_policy_required(), actions=self._actions_registry()
        ).compile(profile, document=document, materialize=False)
        terminal = draft.nodes[draft.terminal]
        if isinstance(terminal, (TransformNode, ValidateNode, GroupNode, SinkNode)):
            return
        raise RoutePlanningError(
            "plan-invalid",
            f"profile {profile.base_id} ends with a {terminal.kind} action combined "
            "with independent association validations",
            remediation=Remediation(
                "Run the profile and the association validations as separate "
                "plans, or end the profile with a validation, group, or transform action."
            ),
        )

    def _program_policy(self, program):
        if program.profile is not None:
            return self._catalog_policy_required()
        policy = self._catalog_policy()
        if policy is not None:
            return policy
        if self._policy is not None:
            return self._policy
        from pyxsd.remote import RemoteResourcePolicy

        return RemoteResourcePolicy()

    def _catalog_policy_required(self) -> CatalogResourcePolicy:
        self._require_catalog()
        return cast("CatalogResourcePolicy", self._catalog_policy())

    def _catalog_policy(self) -> CatalogResourcePolicy | None:
        if self._composed_policy is not None:
            return self._composed_policy
        from pyxsd.catalog.policy import CatalogResourcePolicy

        if isinstance(self._policy, CatalogResourcePolicy):
            self._composed_policy = self._policy
            return self._composed_policy
        if self._catalog is None:
            return None
        from pyxsd.catalog.cache import ResourceCache
        from pyxsd.catalog.resources import VerifiedResourceStore
        from pyxsd.remote import RemoteResourcePolicy

        self._composed_policy = CatalogResourcePolicy(
            self._catalog,
            self._policy if self._policy is not None else RemoteResourcePolicy(),
            store=VerifiedResourceStore(
                ResourceCache(Path(gettempdir()) / "pyxsd-pipeline-facade-cache")
            ),
        )
        return self._composed_policy

    def _require_catalog(self):
        if self._catalog is None:
            from pyxsd.pipeline.errors import Remediation
            from pyxsd.pipeline.routes import RoutePlanningError

            raise RoutePlanningError(
                "catalog-required",
                "this operation requires a catalog",
                remediation=Remediation(
                    "Construct the Pipeline with catalog=... to use catalog-backed operations."
                ),
            )
        return self._catalog

    def _planner_required(self):
        catalog = self._require_catalog()
        if self._planner is None:
            from pyxsd.pipeline.routes import RoutePlanner

            self._planner = RoutePlanner(
                catalog,
                providers=self._providers,
                resource_policy=self._catalog_policy(),
                actions=self._actions_registry(),
            )
        return self._planner

    def _actions_registry(self):
        if self._actions is None:
            from pyxsd.pipeline.actions import ActionAdapterRegistry

            self._actions = ActionAdapterRegistry()
        return self._actions

    def _formats_registry(self):
        if self._formats is not None:
            return self._formats
        from pyxsd.catalog.records import FormatRecord
        from pyxsd.pipeline.formats import FormatRegistry

        records: tuple[FormatRecord, ...] = ()
        if self._catalog is not None:
            records = tuple(
                record
                for record in self._catalog.records.values()
                if isinstance(record, FormatRecord)
            )
        self._formats = FormatRegistry(records)
        return self._formats

    def _association_compiler(self, policy: CatalogResourcePolicy | None = None):
        if policy is not None:
            from pyxsd.associations.compiler import AssociationCompiler

            return AssociationCompiler(
                catalog=self._require_catalog(), verified_store=policy.store, resource_policy=policy
            )
        if self._association_compiler_cache is not None:
            return self._association_compiler_cache
        from pyxsd.associations.compiler import AssociationCompiler

        policy = self._catalog_policy_required()
        self._association_compiler_cache = AssociationCompiler(
            catalog=self._require_catalog(),
            verified_store=policy.store,
            resource_policy=policy,
        )
        return self._association_compiler_cache

    def _association_program(self, document, profile, settings, supplied, *, policy=None):
        from pyxsd.associations.model import HintMode

        if supplied is not None:
            if settings.hints is not HintMode.OFF:
                raise ValueError(
                    "pass either association_program or association_settings, not both"
                )
            return supplied
        if settings.hints is HintMode.OFF:
            return None
        return self._association_compiler(policy).compile(
            document, profile=profile, settings=settings
        )

    def _resolve_profile(self, value):
        if value is None:
            return None
        from pyxsd.catalog.overlays import ProfileOverlay, ResolvedProfile
        from pyxsd.catalog.records import ProfileRecord

        if isinstance(value, ResolvedProfile):
            return value
        if isinstance(value, ProfileRecord):
            return ProfileOverlay(str(value.id), (), overlay_id="pipeline").apply(value)
        from pyxsd.catalog.ids import CatalogId, CatalogRef

        if isinstance(value, (CatalogRef, CatalogId)):
            return self._resolve_catalog_profile(value)
        raise TypeError(
            "profile must be a ResolvedProfile, ProfileRecord, catalog reference, or None"
        )

    def _resolve_catalog_profile(self, ref):
        from pyxsd.catalog.overlays import ProfileOverlay
        from pyxsd.catalog.records import ProfileRecord

        record = self._require_catalog().resolve(ref)
        if not isinstance(record, ProfileRecord):
            raise TypeError(
                f"catalog reference {ref!r} resolves to a {type(record).__name__}, not a profile"
            )
        return ProfileOverlay(str(record.id), (), overlay_id="pipeline").apply(record)

    @staticmethod
    def _as_format(value):
        from pyxsd.pipeline.formats import FormatCandidate, FormatSelection
        from pyxsd.pipeline.values import FormatRef

        if isinstance(value, FormatRef):
            return value
        if isinstance(value, FormatSelection):
            return value.candidate.format
        if isinstance(value, FormatCandidate):
            return value.format
        raise TypeError("format must be a FormatRef, FormatCandidate, or FormatSelection")

    @staticmethod
    def _settings_or_off(settings):
        if settings is not None:
            return settings
        from pyxsd.associations.model import AssociationSettings, HintMode

        return AssociationSettings(hints=HintMode.OFF)
