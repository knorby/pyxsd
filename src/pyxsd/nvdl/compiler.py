"""Reusable NVDL programs, immutable dispatches, and D2 plan compilation.

:func:`compile` parses and simplifies an NVDL script once, then loads
every simple ``validate`` action's schema through one
:class:`~pyxsd.nvdl.schemas.NvdlSchemaLoader` into an immutable
``action_id -> CompiledCandidateSchema`` mapping.  The returned
:class:`NvdlProgram` is reusable across documents: :meth:`NvdlProgram.dispatch`
composes only the section, interpretation, and candidate builders (it performs
no validation and no writes), and :meth:`NvdlProgram.compile_plan` turns one
dispatch into an ordinary D2 plan — one ``all`` group of candidate validators
in deterministic document/action order, or a single internal no-duty validator
when the dispatch has no validate candidates.

Each candidate validator is a D2 ``ValidatorAdapter`` holding one
:class:`~pyxsd.nvdl.candidates.NvdlCandidate` together with its selected
compiled entry and concrete candidate adapter.  At execution it receives the
authoritative original document through the D2 adapter input and passes that
document, the compiled entry, the posture, loader, parents, and attribute mode
through :class:`~pyxsd.nvdl.schemas.CandidateContext`; the concrete adapter
derives the temporary candidate document from the original with
``replace_xdm()``.  The constant component kind is ``pyxsd.nvdl.candidate``;
canonical program, schema, and candidate identity lives in ``config_digest``,
so a plan's identity changes when schema bytes or document structure change
while equal semantic recompiles keep the same identity.

Each program owns one non-reentrant run guard: candidate validators acquire
it for a single validation and release it afterwards, so overlapping
execution of one program is rejected with
:class:`~pyxsd.nvdl.errors.NvdlConcurrencyError` before native validation
while sequential candidates, nested child programs, concurrent dispatch,
and separate programs are unaffected.  Exactly repeated referenced schemas
within one program compilation load once, with no repeated underlying read.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, cast

from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import ProviderRecord, TransformRecord
from pyxsd.nvdl.candidates import CandidateBuilder, NvdlCandidate
from pyxsd.nvdl.errors import NvdlConcurrencyError, NvdlDiagnostic
from pyxsd.nvdl.extensions import (
    BIND_TRANSFORM_NS,
    ExtensionBinding,
    ExtensionTransform,
    NvdlExtensions,
)
from pyxsd.nvdl.interpretations import InterpretationBuilder, InterpretationSet
from pyxsd.nvdl.model import (
    NvdlLimits,
    SchemaReference,
    SimpleNvdlScript,
    SimpleOption,
)
from pyxsd.nvdl.schemas import (
    CandidateContext,
    CompiledCandidateSchema,
    NvdlSchemaLoader,
    SchemaResourceIdentity,
    _options_key,
)
from pyxsd.nvdl.sections import SectionBuilder, SectionSet
from pyxsd.pipeline.adapters import (
    AdapterContext,
    AdapterInput,
    BindingView,
    TransformInput,
    ValidationOutcome,
    ValidationReport,
)
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError, PlanDefinitionError
from pyxsd.pipeline.plans import (
    BindNode,
    GateNode,
    GroupMode,
    GroupNode,
    PlanNode,
    ProcessingPlan,
    TransformNode,
    ValidateNode,
)
from pyxsd.pipeline.values import DocumentProvenance, Validity
from pyxsd.xdm.nodes import NodeKind, XdmNode

if TYPE_CHECKING:
    from pyxsd.catalog import Catalog, VerifiedResourceStore, XmlCatalogResolver
    from pyxsd.nvdl.adapters import CandidateAdapterRegistry, CandidateSchemaAdapter
    from pyxsd.nvdl.extensions import ExtensionAction
    from pyxsd.nvdl.parser import XmlSource
    from pyxsd.pipeline.actions import ActionAdapterRegistry, TransformFactory
    from pyxsd.resource_policy import ResourcePolicy

__all__ = [
    "NvdlDispatch",
    "NvdlProgram",
    "compile",
]


def compile(
    source: XmlSource,
    *,
    resource_policy: ResourcePolicy | None = None,
    catalog: Catalog | None = None,
    resource_store: VerifiedResourceStore | None = None,
    uri_resolver: XmlCatalogResolver | None = None,
    adapters: CandidateAdapterRegistry | None = None,
    limits: NvdlLimits | None = None,
    extensions: NvdlExtensions | None = None,
    actions: ActionAdapterRegistry | None = None,
) -> NvdlProgram:
    """Compile an NVDL script into a reusable :class:`NvdlProgram`.

    The script is parsed and simplified once.  Every simple ``validate``
    action's schema is then loaded and compiled through one shared schema
    loader, using the action's own ``options`` and the attribute rewriting
    mode its rule's ``match`` class selects, into an immutable mapping from
    structural action IDs to compiled candidate schemas.  Catalog or store
    compilation requires an explicit non-``None`` ``resource_policy`` and is
    rejected before any read when it is missing, exactly as the loader
    requires; the composed catalog policy then serves the root script read
    and every transitive schema read.  A referenced schema that cannot be
    loaded or compiled raises the schema loader's ``NvdlSchemaError``
    (defined in ``pyxsd.nvdl.errors`` and not part of the supported export
    set), never a candidate-invalid verdict.

    Strict syntax is the default. ``extensions=NvdlExtensions.BIND_TRANSFORM``
    allows candidate-local bind and transform declarations. A transform
    requires a catalog and a trusted provider factory supplied through
    ``actions``. Compilation resolves declarations without running factories;
    factories and catalog resource reads run only when an unblocked transform
    executes.

    :raises CatalogDefinitionError: A catalog or store is supplied without
        the explicit underlying policy it needs.
    :raises NvdlScriptError: The script is malformed or inconsistent.
    :raises ~pyxsd.pipeline.errors.PlanDefinitionError: A post-action's
        catalog transform, provider factory, or required binding is unavailable.
    :raises CapabilityUnavailable: No adapter serves a schema language, or a
        required option is unsupported.
    :raises ResourcePolicyError: The effective policy refuses a read or parse.
    """
    from pyxsd.nvdl.parser import parse_script
    from pyxsd.nvdl.simplify import simplify_script

    loader = NvdlSchemaLoader(
        resource_policy=resource_policy,
        catalog=catalog,
        resource_store=resource_store,
        uri_resolver=uri_resolver,
        registry=adapters,
        limits=limits,
    )
    effective_limits = loader.limits
    full = parse_script(
        source,
        resource_policy=loader.resource_policy,
        limits=effective_limits,
        extensions=extensions,
    )
    simple = simplify_script(full, limits=effective_limits)
    return NvdlProgram._from_simple(simple, loader=loader, limits=effective_limits, actions=actions)


class _RunGuard:
    """One program's non-reentrant execution ownership.

    Candidate validation acquires the guard non-blockingly for the
    duration of one candidate call and releases it in a ``finally`` block,
    so sequential candidates of one run never contend while overlapping
    execution of the same program -- from any thread, through any plan
    compiled for it -- is rejected before native validation.  Guards are
    owned by individual programs: no global registry or lock exists, a
    nested child program holds its own guard while its parent candidate's
    guard is held, and separate programs never block one another.
    """

    __slots__ = ("_lock", "_program_identity")

    def __init__(self, program_identity: str) -> None:
        self._lock = threading.Lock()
        self._program_identity = program_identity

    def acquire(self) -> None:
        """Take ownership, or raise :class:`NvdlConcurrencyError`."""
        if not self._lock.acquire(blocking=False):
            raise NvdlConcurrencyError(
                f"NVDL program {self._program_identity!r} is already executing; "
                "concurrent execution of one program is not supported",
                program_identity=self._program_identity,
            )

    def release(self) -> None:
        """Return ownership taken by :meth:`acquire`."""
        self._lock.release()


class CandidateValidator:
    """Validate one NVDL candidate through its selected concrete adapter.

    This is the D2 bridge owned by plan compilation.  ``candidate`` is the
    immutable temporary candidate, ``compiled`` its action's compiled schema
    entry, and ``adapter`` the concrete candidate adapter selected for the
    entry's language.  ``document`` is the exact dispatch-time original
    document; execution against any other object is rejected before a native
    call.  The component kind is the constant ``pyxsd.nvdl.candidate``;
    ``config_digest`` carries the canonical program, dispatch, candidate, and
    compiled-schema identity.
    """

    __slots__ = (
        "adapter",
        "candidate",
        "compiled",
        "config_digest",
        "document",
        "limits",
        "loader",
        "run_guard",
    )

    adapter_id = "pyxsd.nvdl.candidate"

    def __init__(
        self,
        candidate: NvdlCandidate,
        compiled: CompiledCandidateSchema,
        adapter: CandidateSchemaAdapter,
        *,
        document: PipelineDocument,
        config_digest: str,
        loader: NvdlSchemaLoader,
        limits: NvdlLimits,
        run_guard: _RunGuard | None = None,
    ) -> None:
        self.candidate = candidate
        self.compiled = compiled
        self.adapter = adapter
        self.document = document
        self.config_digest = config_digest
        self.loader = loader
        self.limits = limits
        self.run_guard = _RunGuard("unbound") if run_guard is None else run_guard

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        """Validate the held candidate against the authoritative input document.

        ``input.document`` must be the exact document object the dispatch was
        built from.  A different object, including an equal-structure re-parse,
        raises an operational error before any native validation, so stale
        candidate evidence can never label another document.

        :raises AdapterExecutionError: ``reason="document"`` when the
            executor input is not the dispatch-time original.
        :raises NvdlConcurrencyError: The owning program is already
            executing (possibly on this thread, through a nested plan).
        """
        if input.document is not self.document:
            raise AdapterExecutionError(
                "candidate validator was compiled for a different original document",
                adapter_id=self.adapter_id,
                reason="document",
            )
        self.run_guard.acquire()
        try:
            compiled = self.compiled
            if context.resource_policy is not None:
                resource_policy: ResourcePolicy | None = context.resource_policy
                xml_policy = None
                xml_limits = None
            elif compiled.resource_policy is not None:
                resource_policy = compiled.resource_policy
                xml_policy = None
                xml_limits = None
            else:
                resource_policy = None
                xml_policy = compiled.xml_policy
                xml_limits = compiled.xml_limits
            candidate_context = CandidateContext(
                compiled=compiled,
                attribute_mode=compiled.attribute_mode,
                resource_policy=resource_policy,
                xml_policy=xml_policy,
                xml_limits=xml_limits,
                limits=self.limits,
                loader=self.loader,
                depth=len(compiled.identity.parents) + 1,
                parents=compiled.identity.parents,
                original_document=input.document,
            )
            return self.adapter.validate(self.candidate, candidate_context)
        finally:
            self.run_guard.release()


class _NoDutiesValidator:
    """The internal validator of a dispatch with no validate candidates.

    It accepts a genuinely empty duty set for the exact dispatch-time
    document.  Execution against any other document object is operational
    failure, never a no-duty VALID verdict.
    """

    __slots__ = ("config_digest", "document", "run_guard")

    adapter_id = "pyxsd.nvdl.no-duties"

    def __init__(
        self, config_digest: str, document: PipelineDocument, *, run_guard: _RunGuard
    ) -> None:
        self.config_digest = config_digest
        self.document = document
        self.run_guard = run_guard

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        """Accept the matching input with an empty report and no view.

        :raises AdapterExecutionError: ``reason="document"`` when the
            executor input is not the dispatch-time original.
        :raises NvdlConcurrencyError: The owning program is already
            executing.
        """
        if input.document is not self.document:
            raise AdapterExecutionError(
                "no-duty validator was compiled for a different original document",
                adapter_id=self.adapter_id,
                reason="document",
            )
        self.run_guard.acquire()
        try:
            return ValidationOutcome(Validity.VALID, ValidationReport())
        finally:
            self.run_guard.release()


@dataclass(frozen=True, slots=True)
class NvdlDispatch:
    """One immutable, document-specific NVDL dispatch.

    ``sections``, ``interpretations``, and ``candidates`` are the builder
    products for exactly one original document, held by identity in
    ``document``.  ``program_identity`` names the compiling program and
    ``input_digest`` is the structural digest of the original tree.
    ``diagnostics`` is the program's immutable diagnostics snapshot; dispatch
    itself produces no new diagnostics.  ``identity`` is the stable digest
    over the program identity, input digest, section and interpretation IDs,
    and candidate IDs.
    """

    program_identity: str
    input_digest: str
    document: PipelineDocument
    sections: SectionSet
    interpretations: InterpretationSet
    candidates: tuple[NvdlCandidate, ...]
    diagnostics: tuple[NvdlDiagnostic, ...] = ()
    _identity: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        material = (
            self.program_identity,
            self.input_digest,
            tuple(section.section_id for section in self.sections.elements),
            tuple(section.section_id for section in self.sections.attributes),
            tuple(interpretation.interpretation_id for interpretation in self.interpretations),
            tuple(candidate.candidate_id for candidate in self.candidates),
        )
        object.__setattr__(
            self, "_identity", hashlib.sha256(repr(material).encode("utf-8")).hexdigest()
        )

    @property
    def identity(self) -> str:
        """The stable digest of this dispatch."""
        return self._identity


@dataclass(frozen=True, slots=True)
class _ResolvedTransform:
    declaration: ExtensionTransform
    record: TransformRecord
    provider: ProviderRecord
    factory: TransformFactory
    resource_policy: CatalogResourcePolicy
    config_digest: str


@dataclass(frozen=True, slots=True)
class _CandidateBinding:
    """The candidate and declaration needed to materialize an automatic binding."""

    adapter_id: ClassVar[str] = "pyxsd.nvdl.bind"
    extension_namespace: ClassVar[str] = BIND_TRANSFORM_NS
    extension_kind: ClassVar[str] = "bind"
    candidate: NvdlCandidate
    declaration: ExtensionBinding

    @property
    def extension_source(self) -> str:
        """The authored validate action for this candidate binding."""
        return self.candidate.action_id

    def bind(self, input: AdapterInput, context: AdapterContext) -> BindingView:
        """Publish the candidate's validated XDM as the declared binding name."""
        from pyxsd.nvdl.adapters import _bind_candidate

        return _bind_candidate(self.candidate, self.declaration.name, input, context)


@dataclass(frozen=True, slots=True)
class _CandidateTransform:
    """The candidate and catalog configuration needed to materialize a transform."""

    adapter_id: ClassVar[str] = "pyxsd.nvdl.transform"
    extension_namespace: ClassVar[str] = BIND_TRANSFORM_NS
    extension_kind: ClassVar[str] = "transform"
    candidate: NvdlCandidate
    resolved: _ResolvedTransform
    config_digest: str

    @property
    def extension_source(self) -> str:
        """The authored validation and resolved catalog records for this transform."""
        return (
            f"{self.candidate.action_id} {self.resolved.record.id} via {self.resolved.provider.id}"
        )

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Run the registered catalog transform on the candidate's XDM.

        Factory materialization and resource reads happen only when an
        unblocked transform executes. Binding ports are restored to their
        declared names for the provider. The provider output is re-derived
        from the authoritative original document so the continuation output
        stays candidate-local and never replaces the final document.
        """
        from pyxsd.catalog.records import ActionSpec

        record = self.resolved.record
        action = ActionSpec(context.action_id, "transform", {"transform": str(record.id)})
        adapter = self.resolved.factory(
            action=action,
            record=record,
            provider=self.resolved.provider,
            settings=MappingProxyType(dict(record.settings)),
            resource_policy=self.resolved.resource_policy,
        )
        candidate_document = input.document.replace_xdm(
            (self.candidate.document,), action_id=self.candidate.action_id
        )
        prefix = f"nvdl/{self.candidate.candidate_id}/post/"
        bindings = {name: input.bindings[f"{prefix}{name}"] for name in record.required_bindings}
        candidate_context = AdapterContext(
            context.action_id,
            resource_policy=(
                self.resolved.resource_policy
                if context.resource_policy is None
                else context.resource_policy
            ),
            budgets=context.budgets,
            provenance=candidate_document.provenance,
        )
        derived = adapter.transform(
            TransformInput(candidate_document, bindings, input.validated_views, input.occurrences),
            candidate_context,
        )
        if type(derived) is not PipelineDocument:
            raise AdapterExecutionError(
                "catalog transform returned an unsupported result; expected PipelineDocument",
                adapter_id=self.adapter_id,
                reason="conversion",
            )
        if (
            derived is candidate_document
            or derived.provenance.action_id != context.action_id
            or not any(
                parent is candidate_document.provenance for parent in derived.provenance.parents
            )
        ):
            raise AdapterExecutionError(
                "catalog transform must return a fresh document derived from the candidate "
                "input with this action ID",
                adapter_id=self.adapter_id,
                reason="provenance",
            )
        original = input.document.provenance
        return PipelineDocument(
            derived.xdm,
            derived.format,
            provenance=DocumentProvenance(
                source=original.source, parents=(original,), action_id=context.action_id
            ),
            resources=derived.resources,
        )


_ResolvedPostAction = ExtensionBinding | _ResolvedTransform


@dataclass(frozen=True, slots=True, init=False, eq=False)
class NvdlProgram:
    """A reusable compiled NVDL script, independent of any one document.

    Programs are created by :func:`compile` (or by the nested NVDL adapter
    through the shared loader).  ``identity`` is stable for equal semantic
    recompiles and changes when schema bytes change; ``diagnostics`` holds
    the compile-time findings (for example ignored optional options);
    ``schema_closure`` contains this program's direct validate schemas and
    recursive nested-NVDL closures only, in deterministic loader completion
    order — unrelated entries in a shared loader are excluded, including on
    cache hits, while genuinely shared child dependencies remain.
    """

    _simple: SimpleNvdlScript
    _loader: NvdlSchemaLoader
    _limits: NvdlLimits
    _compiled: Mapping[str, CompiledCandidateSchema]
    _post_actions: Mapping[str, tuple[_ResolvedPostAction, ...]]
    _diagnostics: tuple[NvdlDiagnostic, ...]
    _schema_closure: tuple[SchemaResourceIdentity, ...]
    _identity: str
    _run_guard: _RunGuard

    def __init__(
        self,
        *,
        simple: SimpleNvdlScript,
        loader: NvdlSchemaLoader,
        limits: NvdlLimits,
        compiled: Mapping[str, CompiledCandidateSchema],
        post_actions: Mapping[str, tuple[_ResolvedPostAction, ...]],
        diagnostics: tuple[NvdlDiagnostic, ...],
        schema_closure: tuple[SchemaResourceIdentity, ...],
    ) -> None:
        object.__setattr__(self, "_simple", simple)
        object.__setattr__(self, "_loader", loader)
        object.__setattr__(self, "_limits", limits)
        object.__setattr__(self, "_compiled", MappingProxyType(dict(compiled)))
        object.__setattr__(self, "_post_actions", MappingProxyType(dict(post_actions)))
        object.__setattr__(self, "_diagnostics", tuple(diagnostics))
        object.__setattr__(self, "_schema_closure", tuple(schema_closure))
        identity = _program_identity(simple, limits, compiled, schema_closure, diagnostics)
        if post_actions:
            identity = _digest(
                (
                    identity,
                    tuple(
                        (action_id, post.config_digest)
                        for action_id, declarations in sorted(post_actions.items())
                        for post in declarations
                        if isinstance(post, _ResolvedTransform)
                    ),
                )
            )
        object.__setattr__(self, "_identity", identity)
        object.__setattr__(self, "_run_guard", _RunGuard(identity))

    @classmethod
    def _from_simple(
        cls,
        simple: SimpleNvdlScript,
        *,
        loader: NvdlSchemaLoader,
        limits: NvdlLimits,
        actions: ActionAdapterRegistry | None = None,
    ) -> NvdlProgram:
        """Build a program from a simplified script through *loader*.

        Every validate action is loaded with its own options before the
        program object exists, so a partially constructed (in particular a
        partially recursive nested) program is never cached or returned.
        Exactly repeated referenced schemas within this one compilation
        load once: the loader cache would return the same entry, but only
        after re-reading the resource to recompute its digest, so the
        second action reuses the first entry without a repeated underlying
        read (including transitive resource reads).  Loads through
        separate compilations are unaffected and still observe changed
        bytes.
        """
        entries: dict[str, CompiledCandidateSchema] = {}
        post_actions: dict[str, tuple[_ResolvedPostAction, ...]] = {}
        by_reference: dict[tuple[object, ...], CompiledCandidateSchema] = {}
        for mode_name, mode in simple.modes.items():
            for rule_index, rule in enumerate(mode.rules):
                for action_index, action in enumerate(rule.actions):
                    action_id = f"{mode_name}/rule{rule_index + 1}/{action.kind}-{action_index + 1}"
                    if action.extensions:
                        post_actions[action_id] = _resolve_post_actions(
                            action_id, action.extensions, loader.resource_policy, actions
                        )
                    if action.kind != "validate":
                        continue
                    reference = cast(SchemaReference, action.schema)
                    attribute_mode = rule.match == "attributes"
                    if reference.uri is None:
                        entries[action_id] = loader.load(
                            reference,
                            attribute_mode=attribute_mode,
                            options=action.options,
                        )
                        continue
                    key = _reference_key(
                        reference, attribute_mode=attribute_mode, options=action.options
                    )
                    entry = by_reference.get(key)
                    if entry is None:
                        entry = loader.load(
                            reference,
                            attribute_mode=attribute_mode,
                            options=action.options,
                        )
                        by_reference[key] = entry
                    entries[action_id] = entry
        diagnostics = tuple(
            dict.fromkeys(
                diagnostic
                for action_id in sorted(entries)
                for diagnostic in entries[action_id].diagnostics
            )
        )
        return cls(
            simple=simple,
            loader=loader,
            limits=limits,
            compiled=entries,
            post_actions=post_actions,
            diagnostics=diagnostics,
            schema_closure=_program_closure(entries),
        )

    @property
    def identity(self) -> str:
        """The stable identity of this program's script and schema closure."""
        return self._identity

    @property
    def diagnostics(self) -> tuple[NvdlDiagnostic, ...]:
        """The compile-time diagnostics of this program."""
        return self._diagnostics

    @property
    def schema_closure(self) -> tuple[SchemaResourceIdentity, ...]:
        """This program's direct and recursive nested schema identities.

        Identities appear in deterministic loader completion order: a nested
        child's closure precedes the nested schema's own identity, and an
        identity reachable more than once (a genuinely shared dependency)
        appears once, at its first completion.  Ancestor identities recorded
        only in a child identity's ``parents`` chain are not closure entries
        of the child; they join an enclosing program's closure only as that
        program's own direct entries.
        """
        return self._schema_closure

    def dispatch(self, document: PipelineDocument) -> NvdlDispatch:
        """Dispatch this program's script against one original document.

        Composition is section building, interpretation building, and
        candidate building only: no candidate validation runs and nothing is
        written to the document.

        :raises TypeError: ``document`` is not a ``PipelineDocument``.
        """
        if type(document) is not PipelineDocument:
            raise TypeError("document must be a PipelineDocument")
        limits = self._limits
        sections = SectionBuilder(self._simple, limits).build(document)
        interpretations = InterpretationBuilder(self._simple, limits).build(sections)
        candidates = CandidateBuilder(limits).build(sections, interpretations)
        return NvdlDispatch(
            program_identity=self._identity,
            input_digest=_input_digest(document),
            document=document,
            sections=sections,
            interpretations=interpretations,
            candidates=candidates.candidates,
            diagnostics=self._diagnostics,
        )

    def compile_plan(
        self,
        document: PipelineDocument,
        *,
        dispatch: NvdlDispatch | None = None,
    ) -> ProcessingPlan:
        """Compile one dispatch into an ordinary processing plan.

        A supplied ``dispatch`` is reused only when it belongs to this
        program's identity and to the exact original ``document`` object;
        any other dispatch is rejected.  Without a dispatch one is composed
        for ``document`` (again without validating).  A dispatch with
        candidates becomes one terminal ``all`` group of candidate validate
        nodes in dispatch order. Opt-in post-actions are planned alongside
        their candidate's validation in a local group without contributing
        to its validity; their adapters execute candidate-locally when the
        plan runs, gated on the candidate validation by default, and publish
        named bindings and transform outputs without replacing the original
        or final document. A dispatch with no candidates becomes the single
        internal ``nvdl/no-duties`` validate node, because an empty group is
        not a valid processing plan.

        :raises TypeError: ``document`` or ``dispatch`` has the wrong type.
        :raises ~pyxsd.pipeline.errors.PlanDefinitionError: ``dispatch``
            belongs to another program or another document.
        """
        if type(document) is not PipelineDocument:
            raise TypeError("document must be a PipelineDocument")
        if dispatch is None:
            dispatch = self.dispatch(document)
        elif type(dispatch) is not NvdlDispatch:
            raise TypeError("dispatch must be an NvdlDispatch or None")
        elif dispatch.program_identity != self._identity:
            raise PlanDefinitionError(
                "dispatch belongs to a different NvdlProgram and cannot be compiled by this one"
            )
        elif dispatch.document is not document:
            raise PlanDefinitionError(
                "dispatch was created for a different document and cannot be reused here"
            )
        return self._plan_for(dispatch)

    def _plan_for(self, dispatch: NvdlDispatch) -> ProcessingPlan:
        """Build the D2 plan graph for one already-matched dispatch."""
        if not dispatch.candidates:
            config_digest = _digest((self._identity, dispatch.identity, "nvdl/no-duties"))
            node = ValidateNode(
                "nvdl/no-duties",
                "input",
                _NoDutiesValidator(config_digest, dispatch.document, run_guard=self._run_guard),
            )
            return ProcessingPlan({node.id: node}, node.id)
        nodes: dict[str, PlanNode] = {}
        children: list[str] = []
        for candidate in dispatch.candidates:
            compiled = self._compiled[candidate.action_id]
            adapter = self._loader.registry.require(compiled.language)
            config_digest = _candidate_config_digest(
                self._identity, dispatch.identity, candidate, compiled
            )
            validator = CandidateValidator(
                candidate,
                compiled,
                adapter,
                document=dispatch.document,
                config_digest=config_digest,
                loader=self._loader,
                limits=self._limits,
                run_guard=self._run_guard,
            )
            node_id = f"nvdl/{candidate.candidate_id}"
            nodes[node_id] = ValidateNode(node_id, "input", validator)
            post_actions = self._post_actions.get(candidate.action_id)
            if post_actions:
                node_id = _plan_post_actions(nodes, node_id, candidate, post_actions)
            children.append(node_id)
        group = GroupNode("group", GroupMode.ALL, children)
        nodes[group.id] = group
        return ProcessingPlan(nodes, group.id)


def _resolve_post_actions(
    action_id: str,
    declarations: tuple[ExtensionAction, ...],
    policy: ResourcePolicy | None,
    registry: ActionAdapterRegistry | None,
) -> tuple[_ResolvedPostAction, ...]:
    from pyxsd.pipeline.actions import ActionAdapterRegistry, _factory, _resolve_action_record

    registry = ActionAdapterRegistry() if registry is None else registry
    bindings = {post.name for post in declarations if isinstance(post, ExtensionBinding)}
    resolved: list[_ResolvedPostAction] = []
    for post in declarations:
        if isinstance(post, ExtensionBinding):
            resolved.append(post)
            continue
        post_id = f"{action_id}/post/{post.name}"
        if not isinstance(policy, CatalogResourcePolicy):
            raise PlanDefinitionError(f"{post_id!r}: a post-action transform requires a catalog")
        record = _resolve_action_record(policy.catalog, post.ref, TransformRecord, post_id)
        provider = _resolve_action_record(policy.catalog, record.provider, ProviderRecord, post_id)
        factory = _factory(registry.transforms, str(provider.id), "transform provider", post_id)
        for name in record.required_bindings:
            if name not in bindings:
                raise PlanDefinitionError(f"{post_id!r}: missing candidate binding {name!r}")
        config_digest = _digest(
            tuple(
                (str(item.id), getattr(item.provenance, "sha256", None))
                for item in (record, provider)
            )
        )
        resolved.append(_ResolvedTransform(post, record, provider, factory, policy, config_digest))
    return tuple(resolved)


def _plan_post_actions(
    nodes: dict[str, PlanNode],
    validation: str,
    candidate: NvdlCandidate,
    declarations: tuple[_ResolvedPostAction, ...],
) -> str:
    prefix = f"{validation}/post"
    gate = GateNode(f"{validation}/valid", validation)
    bindings = {
        post.name: f"{prefix}/{post.name}"
        for post in declarations
        if isinstance(post, ExtensionBinding)
    }
    post_nodes: list[BindNode | TransformNode] = []
    for post in declarations:
        if isinstance(post, ExtensionBinding):
            node: BindNode | TransformNode = BindNode(
                bindings[post.name],
                validation,
                _CandidateBinding(candidate, post),
                gates=(gate.id,),
            )
        else:
            declaration = post.declaration
            # The adapter descriptor holds the candidate document. The
            # pipeline's input port remains the authoritative original.
            node = TransformNode(
                f"{prefix}/{declaration.name}",
                "input",
                _CandidateTransform(candidate, post, post.config_digest),
                gates=(gate.id,) if declaration.require_valid else (),
                bindings=tuple(bindings[name] for name in post.record.required_bindings),
            )
        post_nodes.append(node)
    if any(node.gates for node in post_nodes):
        nodes[gate.id] = gate
        children = (gate.id, *(node.id for node in post_nodes))
    else:
        children = tuple(node.id for node in post_nodes)
    nodes.update((node.id, node) for node in post_nodes)
    local = GroupNode(f"{validation}/local", GroupMode.ALL, (validation,), _post_actions=children)
    nodes[local.id] = local
    return local.id


def _reference_key(
    reference: SchemaReference,
    *,
    attribute_mode: bool,
    options: tuple[SimpleOption, ...],
) -> tuple[object, ...]:
    """The within-compilation identity of one referenced schema action.

    Equal keys are loaded once by :meth:`NvdlProgram._from_simple`; every
    component that can change the loader entry -- the authored URI, its
    media type and base, the inherited namespace snapshot, the attribute
    rewriting mode, and the offered options -- contributes, so distinct
    aliases and distinct option sets never share an entry through this
    shortcut.  Inline payloads never reach this helper.
    """
    bindings: tuple[tuple[str, str], ...] = ()
    if reference.namespace_context is not None:
        bindings = tuple(sorted(reference.namespace_context.as_dict().items()))
    return (
        reference.uri,
        reference.schema_type,
        reference.base_uri,
        bindings,
        attribute_mode,
        _options_key(options),
    )


def _digest(material: object) -> str:
    return hashlib.sha256(repr(material).encode("utf-8")).hexdigest()


def _program_closure(
    compiled: Mapping[str, CompiledCandidateSchema],
) -> tuple[SchemaResourceIdentity, ...]:
    """Direct entries plus recursive nested closures, in completion order.

    Entries are visited in load order.  A nested entry contributes its child
    program's already-filtered closure before its own identity, mirroring
    loader completion (child schemas complete before the nested schema
    itself is recorded).  Identities are taken from the compiled entries
    themselves — never from the shared loader's global closure — so entries
    loaded earlier by unrelated programs or siblings are excluded on cache
    misses and hits alike, while a dependency genuinely shared with a child
    (the same cached entry object) remains, deduplicated by identity.
    """
    ordered: dict[SchemaResourceIdentity, None] = {}
    for entry in compiled.values():
        if isinstance(entry.native, NvdlProgram):
            for identity in entry.native.schema_closure:
                ordered.setdefault(identity)
        ordered.setdefault(entry.identity)
    return tuple(ordered)


def _program_identity(
    simple: SimpleNvdlScript,
    limits: NvdlLimits,
    compiled: Mapping[str, CompiledCandidateSchema],
    closure: tuple[SchemaResourceIdentity, ...],
    diagnostics: tuple[NvdlDiagnostic, ...],
) -> str:
    """The stable program digest over script, limits, entries, and closure."""
    material = (
        simple.identity,
        repr(limits),
        tuple(
            sorted(
                (action_id, compiled[action_id].adapter_id, compiled[action_id].key)
                for action_id in compiled
            )
        ),
        repr(closure),
        tuple((diagnostic.code, diagnostic.message) for diagnostic in diagnostics),
    )
    return _digest(material)


def _candidate_config_digest(
    program_identity: str,
    dispatch_identity: str,
    candidate: NvdlCandidate,
    compiled: CompiledCandidateSchema,
) -> str:
    """The per-candidate configuration digest carried by its D2 validator."""
    return _digest(
        (
            program_identity,
            dispatch_identity,
            candidate.candidate_id,
            candidate.kind.value,
            candidate.section_id,
            candidate.action_id,
            compiled.adapter_id,
            compiled.key,
            compiled.identity.location,
            compiled.identity.digest,
            compiled.identity.language,
            compiled.attribute_mode,
        )
    )


def _input_digest(document: PipelineDocument) -> str:
    """The structural digest of one original document tree."""
    return _digest(_structure_value(document.tree))


def _structure_value(node: XdmNode) -> tuple:
    """The content-only structural value of one original node."""
    if node.kind is NodeKind.DOCUMENT:
        return ("document", tuple(_structure_value(child) for child in node.children))
    if node.kind is NodeKind.ELEMENT:
        return (
            "element",
            node.namespace_uri,
            node.local_name,
            tuple(
                sorted((attribute.name, attribute.string_value) for attribute in node.attributes)
            ),
            tuple(
                sorted(
                    (prefix, uri)
                    for prefix, uri in node.in_scope_namespaces.items()
                    if prefix != "xml"
                )
            ),
            tuple(_structure_value(child) for child in node.children),
        )
    return (str(node.kind), node.string_value)
