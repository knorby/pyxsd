"""Public entry point for checked processing plans."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import gettempdir
from typing import TYPE_CHECKING, cast, final

import pyxsd as _pyxsd
import pyxsd.pipeline as _pipeline

if TYPE_CHECKING:
    from pyxsd.associations.compiler import AssociationCompiler
    from pyxsd.associations.model import AssociationProgram, AssociationSettings
    from pyxsd.catalog.overlays import ResolvedProfile
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.pipeline.formats import FormatCandidate, FormatRegistry, FormatSelection
    from pyxsd.pipeline.routes import RoutePlanner, RouteStep
    from pyxsd.pipeline.values import FormatRef
    from pyxsd.providers.base import ProviderProbe

__all__ = ["Pipeline"]


@dataclass(frozen=True, slots=True)
class _RouteContext:
    target: FormatRef
    profile: ResolvedProfile | None
    program: AssociationProgram | None
    steps: tuple[RouteStep, ...]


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
    )

    def __init__(
        self,
        *,
        resource_policy: _pyxsd.ResourcePolicy | None = None,
        catalog=None,
        providers=None,
        formats=None,
        actions=None,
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
        **options: object,
    ) -> _pipeline.ProcessingPlan:
        """Compile a supported program into a processing plan.

        An ``NvdlProgram`` delegates to its ``compile_plan(document)``; the
        only accepted option is ``dispatch``. An ``AssociationProgram`` is
        already compiled and is consumed as-is; association settings belong
        to the association compiler and are never accepted here. A
        ``ResolvedProfile`` or a catalog reference that resolves to a
        profile compiles through the profile compiler under this pipeline's
        catalog policy. Every non-NVDL source requires ``document``. The
        NVDL check is a local import so this module gains no import cycle
        with ``pyxsd.nvdl``.

        :raises ~pyxsd.pipeline.errors.PlanDefinitionError: A program is
            compiled without a document.
        :raises ~pyxsd.pipeline.routes.RoutePlanningError: A catalog-backed
            source was compiled without a catalog, or a profile cannot be
            combined with independent association validations.
        :raises TypeError: The source is unsupported, or an option is not
            documented for the source type.
        """
        from pyxsd.associations.model import AssociationProgram
        from pyxsd.catalog.overlays import ResolvedProfile
        from pyxsd.nvdl.compiler import NvdlProgram
        from pyxsd.pipeline.errors import PlanDefinitionError

        if isinstance(source, NvdlProgram):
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
            return self._compile_program(source, document)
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
            return self._compile_profile(source, document)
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
            return self._compile_profile(self._resolve_catalog_profile(source), document)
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
    ) -> _pipeline.RouteSet:
        """Enumerate ranked available and blocked routes to ``target``.

        ``source`` is an explicit format selection value. Association
        settings default to ``OFF``; ``INSPECT``, ``ADDITIVE``, and
        ``DOCUMENT`` modes compile an association program for this document
        under the explicit settings. A supplied ``association_program`` is
        consumed as-is and cannot be combined with enabled settings.
        Planning never executes a transform or fetches a resource.

        :raises ~pyxsd.pipeline.routes.RoutePlanningError: No catalog is
            configured, the search budget was exhausted, or a transform
            record is invalid.
        :raises TypeError: ``source``, ``target``, or ``profile`` has an
            unsupported type.
        """
        planner = self._planner_required()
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
        )
        for candidate in (*result.available, *result.blocked):
            self._contexts[candidate.id] = _RouteContext(
                target=target_format,
                profile=effective,
                program=program,
                steps=candidate.steps,
            )
        return result

    def run_route(
        self,
        route: _pipeline.RouteCandidate,
        document: _pipeline.PipelineDocument,
        *,
        destinations: Mapping[str, _pipeline.Destination] | None = None,
    ) -> _pipeline.PipelineResult:
        """Execute one available route returned by :meth:`routes`.

        The candidate identity is verified against ``document`` and the
        executable plan is rematerialized through the profile and
        association compilers under this pipeline's authorized policy;
        draft planning nodes never execute. Destinations are preflighted
        before the first transform.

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
    ) -> _pipeline.PipelineResult:
        """Execute the plan once with the supplied destinations.

        Invalidity is returned as a result. An operational failure raises
        :class:`~pyxsd.pipeline.errors.PipelineExecutionError` with a partial
        result.
        """
        from pyxsd.pipeline.executor import execute_plan

        return execute_plan(plan, document, resource_policy=self._policy, destinations=destinations)

    def _execute_candidate(self, candidate, document, *, destinations, context):
        from pyxsd.pipeline.errors import Remediation
        from pyxsd.pipeline.executor import _Run
        from pyxsd.pipeline.routes import RoutePlanningError

        if candidate.status != "available":
            raise self._blocked_error(candidate)
        if candidate.steps != context.steps:
            raise RoutePlanningError(
                "route-identity-mismatch",
                f"route {candidate.id} steps do not match the selected route",
                remediation=Remediation(
                    "Re-run Pipeline.routes() for the current document, source "
                    "selection, profile, and target, then run the selected route."
                ),
            )
        gate_actions = tuple(candidate.plan.nodes[gate].action for gate in candidate.gates)
        actual = self._planner_required().route_identity(
            document,
            profile=context.profile,
            association_program=context.program,
            steps=candidate.steps,
            gate_actions=gate_actions,
            target=context.target,
        )
        if actual != candidate.id:
            raise RoutePlanningError(
                "route-identity-mismatch",
                f"route {candidate.id} does not match the supplied document",
                remediation=Remediation(
                    "Re-run Pipeline.routes() for the current document, source "
                    "selection, profile, and target, then run the selected route."
                ),
            )
        _Run(candidate.plan, document, self._policy).preflight(destinations)
        plan, collector = self._rematerialize(candidate, document, context)
        result = self.run(plan, document, destinations=destinations)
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
        return replace(result, provenance=provenance)

    @staticmethod
    def _blocked_error(candidate):
        from pyxsd.pipeline.errors import Remediation
        from pyxsd.pipeline.routes import RoutePlanningError

        detail = "; ".join(item.summary for item in candidate.remediation) or "route is blocked"
        return RoutePlanningError(
            "route-blocked",
            f"route {candidate.id} is blocked: {detail}",
            remediation=Remediation(detail),
        )

    def _rematerialize(self, candidate, document, context):
        from pyxsd.pipeline.plans import ProcessingPlan, SinkNode, TransformNode
        from pyxsd.pipeline.providers import ProviderTransform
        from pyxsd.pipeline.routes import _prune

        base_plan = None
        if context.program is not None:
            program = context.program
            if program.profile is None and context.profile is not None:
                program = replace(program, profile=context.profile)
            base_plan = self._compile_program(program, document)
        elif context.profile is not None:
            base_plan = self._compile_profile(context.profile, document)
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
        node = candidate.plan.nodes[candidate.plan.terminal]
        while True:
            transform = cast(TransformNode, node)
            adapter = cast(ProviderTransform, transform.adapter)
            resources = adapter.resources
            stylesheet = adapter.record.settings.get("stylesheet")
            if isinstance(stylesheet, str):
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
                execution_context=replace(
                    adapter.execution_context, collect_probe=collector.append
                ),
            )
            nodes[transform.id] = replace(transform, adapter=rebuilt)
            if transform.source == "input":
                break
            node = candidate.plan.nodes[transform.source]
        plan = ProcessingPlan(_prune(nodes, candidate.plan.terminal), candidate.plan.terminal)
        return plan, collector

    def _compile_profile(self, profile, document):
        from pyxsd.pipeline.actions import ProfileCompiler

        return ProfileCompiler(
            resource_policy=self._catalog_policy_required(), actions=self._actions_registry()
        ).compile(profile, document=document)

    def _compile_program(self, program, document):
        from pyxsd.pipeline.actions import AssociationPlanCompiler

        self._check_program_terminal(program, document)
        return AssociationPlanCompiler(
            resource_policy=self._program_policy(program), actions=self._actions_registry()
        ).compile(program, document=document)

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

    def _association_compiler(self):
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

    def _association_program(self, document, profile, settings, supplied):
        from pyxsd.associations.model import HintMode

        if supplied is not None:
            if settings.hints is not HintMode.OFF:
                raise ValueError(
                    "pass either association_program or association_settings, not both"
                )
            return supplied
        if settings.hints is HintMode.OFF:
            return None
        return self._association_compiler().compile(document, profile=profile, settings=settings)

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
