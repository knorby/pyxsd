"""Immutable compiled RELAX NG schemas and the public compilation entry point.

Schema compilation is the Phase 1 contract.  Grammatical problems are recorded
as schema-phase findings on :attr:`RelaxNGSchema.report`; only input that
cannot be read or parsed and unsupported capabilities interrupt compilation.
Validation-only instance parsing is the Phase 2 contract: a valid schema parses
one source into a lexical :class:`~pyxsd.relaxng.tree.RelaxNGElement` tree and
returns a :class:`~pyxsd.relaxng.document.RelaxNGDocument` with a fresh report.
"""

from __future__ import annotations

import hashlib
import os
import threading
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from dataclasses import fields as dataclass_fields
from enum import Enum
from functools import cached_property
from io import BytesIO
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal, cast
from xml.etree import ElementTree as ET

from pyxsd.dtd_declarations import (
    DocumentDeclarations,
    collect_document_declarations,
    declaration_context,
)
from pyxsd.exceptions import PyXSDError
from pyxsd.extension_policy import _OFF, ExtensionPolicy, _PolicyInput, _resolve_policy
from pyxsd.extension_validation import _attach_validation
from pyxsd.extensions import ExtensionRegistration, Extensions, ExtensionSnapshot
from pyxsd.locations import IssueLocation, PathStep
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.relaxng.annotations import AnnotationCapture
from pyxsd.relaxng.binding import (
    ProjectionClassFactory,
    _RelaxNGSelection,
    bind_projection,
    projection_class_factory,
)
from pyxsd.relaxng.checks import check_compiled_grammar
from pyxsd.relaxng.contracts import grammar_fingerprint
from pyxsd.relaxng.datatypes import (
    BUILTIN_LIBRARY,
    XSD_LIBRARY,
    DatatypeContext,
    DatatypeLibraryRegistration,
    DatatypeLibraryRegistry,
    DatatypeRegistrationError,
    ScalarDatatype,
)
from pyxsd.relaxng.diagnostics import report_mismatches
from pyxsd.relaxng.document import RelaxNGDocument
from pyxsd.relaxng.evidence import EvidenceGraph, build_binding_evidence
from pyxsd.relaxng.limits import BudgetCounter, RelaxNGLimits
from pyxsd.relaxng.names import AnyName
from pyxsd.relaxng.patterns import Data, DataExcept, Element, Pattern, PatternPool, Ref
from pyxsd.relaxng.projection import ProjectionPlan, plan_projections
from pyxsd.relaxng.readers import SchemaSyntax, read_schema_syntax, select_root_syntax
from pyxsd.relaxng.resources import (
    ResourceDependency,
    ResourceLoader,
    ResourceSource,
)
from pyxsd.relaxng.simplify import CompiledGrammar, Simplifier, compose_grammars
from pyxsd.relaxng.syntax import SchemaFinding
from pyxsd.relaxng.tree import NodeContext, RelaxNGElement
from pyxsd.relaxng.validator import validate_element_recovering
from pyxsd.resource_policy import (
    ResourcePolicy,
    is_root_read_source,
    new_validation_report,
    policy_compilation,
    read_resource,
    reject_parser_override,
    source_identifier,
)
from pyxsd.validation import (
    IssueSeverity,
    ValidationIssue,
    ValidationReport,
    require_valid_report,
)
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy, enforce_tree_limits

if TYPE_CHECKING:
    from pyxsd.batch import DocumentSource, ParseOutcome
    from pyxsd.data_conversion.contracts import Fidelity, FormatName, JsonValue
    from pyxsd.relaxng.json_profile import ImportedTree

__all__ = ["RelaxNGSchema", "compile"]

#: The deterministic rejection for a same-schema concurrent or reentrant parse.
_PARSE_BUSY = (
    "one RELAX NG schema cannot parse concurrently or reentrantly; "
    "use a separate RelaxNGSchema for each concurrent parse"
)

#: One non-reentrant guard per live schema.  The weak mapping is shared only
#: to create guards; no parse-local state is stored here, and an unreferenced
#: schema takes its idle guard with it.
_PARSE_GUARDS: weakref.WeakKeyDictionary[RelaxNGSchema, threading.Lock] = (
    weakref.WeakKeyDictionary()
)
_PARSE_GUARDS_LOCK = threading.Lock()

#: The versioned shape of the registry identity.  Bump it when the digest
#: input or the built-in library identities change meaning.
_DATATYPE_FINGERPRINT_PREFIX = "pyxsd.relaxng.datatypes/1"


class _CollectDeclarations(Enum):
    """Distinguish a fresh prolog read from explicitly absent evidence."""

    COLLECT = "collect"


#: Library URIs whose implementations are part of the RELAX NG contract.
_RESERVED_DATATYPE_LIBRARIES = {BUILTIN_LIBRARY: "built-in", XSD_LIBRARY: "XSD"}


class _SchemaReport(ValidationReport):
    """Deduplicating compiler sink for the policy-owned schema-phase report.

    The compiler stages write directly into this report, so deduplication runs
    at their single insertion point.  ``add_error`` and ``add_warning``
    increment their counters before ``_retain`` is called; a dropped duplicate
    therefore removes the count it just added.  Unique findings are forwarded
    to the original report, preserving its identity, message bounds, counters,
    and application-specific behavior.  A finding is a duplicate only
    when its stable code, message, and exact source location all match, so
    distinct restrictions that share a code stay visible.  ``max_issues`` is
    the caller's diagnostic-retention budget: findings beyond it remain counted
    and visible through ``suppressed_count``, making an incomplete report
    explicitly incomplete rather than invalidating the verdict.
    """

    def __init__(self, report: ValidationReport, max_issues: int | None = None) -> None:
        super().__init__()
        self._report = report
        # Tighten, never replace, the policy's issue-retention budget. Existing
        # counts survive even if the factory supplied already-retained issues.
        report._tighten_issue_retention(max_issues)
        report.phase = "schema"
        self.phase = "schema"
        self._seen: set[tuple[str, str, IssueLocation | None]] = set()

    def _retain(self, issue: ValidationIssue) -> None:
        key = (issue.code, issue.message, issue.location)
        if key in self._seen:
            self._error_count -= issue.severity is IssueSeverity.ERROR
            self._warning_count -= issue.severity is IssueSeverity.WARNING
            return
        self._seen.add(key)
        add = (
            self._report.add_error
            if issue.severity is IssueSeverity.ERROR
            else self._report.add_warning
        )
        add(
            issue.message,
            code=issue.code,
            element=issue.element,
            phase=issue.phase,
            location=issue.location,
            constraint=issue.constraint,
            details=issue.details,
            location_precision=issue.location_precision,
        )


def _record_reader_findings(report: ValidationReport, findings: tuple[SchemaFinding, ...]) -> None:
    """Merge the reader's structural findings into the schema report.

    The Phase 1 reader only emits error-severity findings; the shared
    composition stage records the same findings when it prepares a bundle, and
    the report drops the repeats.
    """
    for finding in findings:
        report.add_error(
            finding.message,
            code=finding.code,
            phase="schema",
            location=finding.location,
        )


def _datatype_registry(
    datatype_libraries: Mapping[str, DatatypeLibraryRegistration] | None,
) -> DatatypeLibraryRegistry:
    """Build the effective registry for one compilation.

    The mapping is merged over the fixed built-in and XSD identities.  A
    nonreserved URI adds an application library for this compilation; because
    every compilation owns its registry, a later compilation may register the
    same nonreserved URI with a different implementation and fingerprint.  The
    reserved libraries can never be replaced, and every custom registration
    must carry a stable fingerprint.  Validation happens before any schema
    input is read.
    """
    registry = DatatypeLibraryRegistry()
    if datatype_libraries is None:
        return registry
    if not isinstance(datatype_libraries, Mapping):
        raise TypeError("datatype_libraries must be a mapping of library URIs to registrations")
    entries = list(datatype_libraries.items())
    for uri, registration in entries:
        if not isinstance(uri, str):
            raise TypeError("a datatype library URI must be a string")
        if not isinstance(registration, DatatypeLibraryRegistration):
            raise TypeError("expected a DatatypeLibraryRegistration")
    for uri, registration in sorted(entries, key=lambda item: item[0]):
        reserved = _RESERVED_DATATYPE_LIBRARIES.get(uri)
        if reserved is not None:
            raise DatatypeRegistrationError(
                f"the reserved {reserved} datatype library {uri!r} cannot be replaced"
            )
        registry.register(uri, registration)
    return registry


def _datatype_fingerprint(registry: DatatypeLibraryRegistry) -> str:
    """A deterministic identity for the effective datatype registry.

    Length-prefixed URI/fingerprint pairs are hashed in URI order, so mapping
    insertion order, process hash seeds, and object addresses cannot affect
    the result.  The built-in identities participate: a caller can tell a
    schema compiled with only the defaults from one that added a library.
    """
    parts: list[str] = []
    for uri in registry.library_uris():
        fingerprint = registry.registration(uri).fingerprint
        parts.append(f"{len(uri)}:{uri}{len(fingerprint)}:{fingerprint}")
    digest = hashlib.sha256("".join(parts).encode("utf-8")).hexdigest()
    return f"{_DATATYPE_FINGERPRINT_PREFIX}:{digest}"


def _parse_guard(schema: RelaxNGSchema) -> threading.Lock:
    """Return the one idle guard for *schema*, creating it on first use."""
    with _PARSE_GUARDS_LOCK:
        guard = _PARSE_GUARDS.get(schema)
        if guard is None:
            guard = threading.Lock()
            _PARSE_GUARDS[schema] = guard
        return guard


def _apply_imported_contexts(
    source_root: ET.Element,
    root: RelaxNGElement,
    contexts: Mapping[int, DatatypeContext],
) -> None:
    """Adapt constructed-Element contexts onto their lexical nodes.

    The table is keyed by the temporary ElementTree's object identities only.
    Walking both trees in lockstep resolves each frame once, records it on the
    lexical revision, and retains no source element afterwards.  No context
    grants resource authority or changes the parse guard.
    """
    pending: list[tuple[ET.Element, RelaxNGElement]] = [(source_root, root)]
    while pending:
        source, node = pending.pop()
        context = contexts.get(id(source))
        if context is not None:
            current = node.revision.context_for(node)
            node.revision._replace_context(
                node,
                NodeContext(context.namespaces, context.base_uri, current.source),
            )
        source_children = list(source)
        target_children = node.children
        pending.extend(zip(source_children, target_children, strict=True))


def _instance_limits(
    schema_limits: RelaxNGLimits,
    override: RelaxNGLimits | None,
) -> RelaxNGLimits:
    """Return the effective instance-side limits for one parse.

    ``None`` means the compiled schema's defaults apply.  A supplied
    :class:`RelaxNGLimits` is authoritative for this parse: every ``None``
    field in it means unlimited, not "inherit the schema value".  The schema
    value itself is never modified.
    """
    return schema_limits if override is None else override


#: XSD 1.0 datatypes whose values must be unparsed entities declared by the
#: instance document's DTD.
_ENTITY_DATATYPE_NAMES = frozenset({"ENTITY", "ENTITIES"})


def _grammar_uses_unparsed_entity_types(start: Pattern) -> bool:
    """Whether *start* can validate an XSD ``ENTITY``/``ENTITIES`` value.

    The walk is iterative and identity-keyed, so legal recursive element
    definitions terminate.  Only ``data``/``dataExcept`` declarations need
    instance DTD evidence; a ``value`` pattern compares a schema-side lexical
    value and is not an instance entity declaration.
    """
    pending: list[Pattern] = [start]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        key = id(node)
        if key in seen:
            continue
        seen.add(key)
        if isinstance(node, (Data, DataExcept)):
            datatype = node.datatype
            if (
                isinstance(datatype, ScalarDatatype)
                and datatype.type_name in _ENTITY_DATATYPE_NAMES
            ):
                return True
        if isinstance(node, Ref):
            pending.append(node.target)
            continue
        # Every Pattern leaf is a dataclass instance; the shared base annotation
        # does not carry that instance type to dataclasses.fields().
        for item in dataclass_fields(cast(Any, node)):
            value = getattr(node, item.name)
            if isinstance(value, Pattern):
                pending.append(value)
    return False


class _BatchSchema:
    """The narrow schema protocol consumed by :func:`pyxsd.batch.iter_parse`.

    RELAX NG's public parse is validation-only, so the adapter supplies the
    implemented ``typed=False`` mode without changing the XSD batch contract.
    Every item still goes through :meth:`RelaxNGSchema.parse`, including its
    reentrancy guard and instance budgets.
    """

    def __init__(self, schema: RelaxNGSchema) -> None:
        self._schema = schema

    def require_valid(self) -> None:
        self._schema.require_valid()

    def parse(self, path: str | os.PathLike[str]) -> RelaxNGDocument:
        return self._schema.parse(path, typed=False)


@dataclass(frozen=True, eq=False)
class RelaxNGSchema:
    """An immutable compiled RELAX NG 1.0 schema.

    ``report`` holds the merged reader, simplification, composition, and
    correctness findings of this compilation.  ``grammar`` is the composed
    semantic graph with every reference bound; its ``start`` may be a
    :class:`~pyxsd.relaxng.patterns.Ref` edge whose ``target`` is the root
    element pattern.  ``dependencies`` is the complete canonical resource
    closure, and ``namespace_context`` is the root resource's namespace
    context, keeping the authored root frame exactly (an undeclared default
    namespace remains an empty entry).  ``limits`` is the schema's effective
    budget declaration (unlimited when none was supplied), and
    ``datatype_fingerprint`` identifies the effective datatype registry.

    Separate schema objects are independent and may be compiled or used
    concurrently.  One schema does not support reentrant instance parsing;
    parses of one schema must not run concurrently or reentrantly.
    """

    report: ValidationReport
    grammar: CompiledGrammar
    namespace_context: NamespaceContext
    limits: RelaxNGLimits
    datatype_fingerprint: str
    #: The compilation's trusted resource policy (if any), retained so instance
    #: reads use the same authorized source and parser evidence.
    _resource_policy: ResourcePolicy | None = field(default=None, repr=False, compare=False)
    #: The frozen extension selection supplied at compile time, if any.
    _extension_selection: _RelaxNGSelection | None = field(default=None, repr=False, compare=False)
    _extension_policy: ExtensionPolicy = field(default=_OFF, repr=False, compare=False)

    @classmethod
    def compile(
        cls,
        source: ResourceSource,
        *,
        syntax: SchemaSyntax = "auto",
        datatype_libraries: Mapping[str, DatatypeLibraryRegistration] | None = None,
        extensions: Extensions | None = None,
        extension_policy: _PolicyInput = None,
        resource_policy: ResourcePolicy | None = None,
        xml_policy: XmlParserPolicy | None = None,
        xml_limits: XmlLimits | None = None,
        limits: RelaxNGLimits | None = None,
        _attribute_start: bool = False,
    ) -> RelaxNGSchema:
        """Compile one RELAX NG 1.0 schema in XML or compact syntax.

        - ``source`` is a local path or a readable text/binary stream.  Remote
          resources require an authorizing
          :class:`~pyxsd.resource_policy.ResourcePolicy`; an already-parsed
          ``Element`` is deliberately not accepted because it cannot carry
          policy parser evidence.

        - ``syntax`` selects the root frontend.  ``"auto"`` (the default)
          selects compact only for a named root whose path component ends in
          ``.rnc``, case-insensitively; URL query and fragment components do
          not participate.  Anonymous streams and every other named source stay
          XML.  ``"xml"`` and ``"compact"`` are explicit overrides.  Every
          include and external dependency inherits the root syntax regardless
          of its own suffix, so one closure never mixes the two frontends.

        - ``datatype_libraries`` maps library URIs to application
          registrations.  It augments the built-in and XSD libraries and may
          replace a nonreserved library; reserved identities cannot change.

        - ``extensions`` is an optional :class:`~pyxsd.Extensions` registry.
          Its ``rng`` snapshot is frozen before the schema input is read and
          selects mixins for stable exact-name routes, individual route IDs
          and optional occurrence views.  Required declarations, unknown route
          IDs, incompatible mixin layouts and reserved member collisions fail
          at compile; grammar and projection fingerprints stay semantic.

        - ``extension_policy`` controls published operations and additive
          validation independently. Explicit registries default to reporting
          rules on the bound document's ``validation`` result.

        - ``resource_policy`` is a trusted application policy whose ``read``
          and ``parse`` own every resource read, including includes and
          external references.  A compact resource uses only the policy's
          ``read`` admission; its XML ``parse`` is never called for compact
          bytes.  ``xml_policy`` and ``xml_limits`` configure XML parsing only
          without a policy and cannot be combined with one; together with a
          compact root they are rejected before input is read.

        - ``limits`` bounds schema-side compiler work.  ``None`` leaves every
          budget unlimited; exhaustion of a work budget raises
          :class:`~pyxsd.relaxng.errors.RelaxNGLimitError`.  A configured
          ``max_diagnostics`` only bounds report retention, further tightening
          any policy report bound: beyond it, findings stay counted but are not
          retained, so ``suppressed_count`` exposes the incomplete report and
          ``diagnostics_complete`` is false.  ``max_compact_tokens`` is
          cumulative across the root and every nested compact resource, and
          ``max_compact_depth`` is a high-water observation.  Truncation never
          raises a limit error or removes an invalid verdict.

        The private ``_attribute_start`` switch serves NVDL attribute-section
        validation: after every include and external reference is composed, it
        wraps the effective start in ``element * { ... }`` so an authored
        attribute pattern validates a synthesized element.  Applying the
        wrapper to the composed graph also covers a start supplied only by an
        included grammar, and it never rewrites source bytes, namespace
        frames, prefixes, comments, strings, or datatype declarations.

        Grammatical errors are recorded on :attr:`report` instead of raising.
        A malformed compact root raises
        :class:`~pyxsd.relaxng.errors.RelaxNGCompactSyntaxError`; a malformed
        nested compact resource is a schema finding at its exact location.
        Unreadable or malformed input and unsupported capabilities raise
        :class:`~pyxsd.exceptions.PyXSDError` or a more specific
        :class:`~pyxsd.exceptions.PyXSDError` subclass.
        """
        root_syntax = select_root_syntax(source, syntax)
        if root_syntax == "compact" and (xml_policy is not None or xml_limits is not None):
            raise ValueError("xml_policy and xml_limits do not apply to RELAX NG compact syntax")
        reject_parser_override(resource_policy, xml_policy, xml_limits)
        if limits is not None and not isinstance(limits, RelaxNGLimits):
            raise TypeError("limits must be a RelaxNGLimits value or None")
        if type(_attribute_start) is not bool:
            raise TypeError("_attribute_start must be a bool")
        if extensions is not None and not isinstance(extensions, Extensions):
            raise TypeError("extensions must be an Extensions value or None")
        policy = _resolve_policy(extension_policy, registered=extensions is not None)
        selection = None if extensions is None else _RelaxNGSelection(extensions.snapshot("rng"))
        effective_limits = limits if limits is not None else RelaxNGLimits()
        budget = BudgetCounter("compile", effective_limits)
        registry = _datatype_registry(datatype_libraries)
        loader = ResourceLoader(resource_policy, xml_policy=xml_policy, xml_limits=xml_limits)
        with policy_compilation(resource_policy, root_read=is_root_read_source(source)):
            try:
                resource = loader.load(source, syntax=root_syntax)
            except OSError as exc:
                raise PyXSDError(f"the schema file could not be opened: {exc}") from exc
            except ET.ParseError as exc:
                raise PyXSDError(f"the schema file is not well-formed XML: {exc}") from exc
            report = new_validation_report(resource_policy)
            compiler_report = _SchemaReport(report, effective_limits.max_diagnostics)
            full = read_schema_syntax(resource, budget=budget)
            _record_reader_findings(compiler_report, full.findings)
            bundle = Simplifier(
                compiler_report,
                PatternPool(budget),
                registry,
            ).simplify(full)
            compiled = compose_grammars(bundle, loader, budget=budget)
            if _attribute_start:
                compiled = replace(compiled, start=Element(AnyName(), compiled.start))
            check_compiled_grammar(compiled, compiler_report)
        report._set_diagnostics_complete(report.suppressed_count == 0)
        schema = cls(
            report=report,
            grammar=compiled,
            namespace_context=bundle.resource.namespaces,
            limits=effective_limits,
            datatype_fingerprint=_datatype_fingerprint(registry),
            _resource_policy=resource_policy,
            _extension_selection=selection,
            _extension_policy=policy,
        )
        if not report.has_errors:
            # Correctness checks always precede the projection budget. Do not
            # traverse malformed/unbound graphs or weaken a valid plan on limit
            # exhaustion. Materialize now, not on the first instance parse.
            plan = schema.projection
            if selection is not None:
                # The immutable selection is validated before the factory that
                # owns it exists; generated classes remain lazy until class_for.
                selection.validate_plan(plan)
                projection_class_factory(plan, selection)
        return schema

    @cached_property
    def projection(self) -> ProjectionPlan:
        """The immutable schema-static route graph shared by typed adapters.

        Compilation materializes this plan after successful correctness checks.
        The cached property preserves the existing schema constructor signature;
        directly constructed schemas use the same checked entry condition.
        """
        self.require_valid()
        return plan_projections(self.grammar, limits=self.limits)

    @cached_property
    def projection_classes(self) -> ProjectionClassFactory:
        """The generated-class factory for this schema's finite route plan.

        One factory per compiled schema preserves class identity across
        repeated parses, capture settings, and recursive instance depths.
        Separate schemas own separate class objects even for equivalent plans.
        When compiled with ``extensions``, this factory owns that frozen
        selection; classes are never shared with another selection.
        """
        return projection_class_factory(self.projection, self._extension_selection)

    @property
    def extension_snapshot(self) -> ExtensionSnapshot | None:
        """The frozen RELAX NG extension registrations supplied at compile time."""
        selection = self._extension_selection
        return None if selection is None else selection.snapshot

    @property
    def unmatched_extensions(self) -> tuple[ExtensionRegistration, ...]:
        """Optional direct extension declarations that matched no stable route.

        Required direct declarations and unknown route IDs fail compilation;
        occurrence selectors are resolved when an instance document loads.
        An invalid compilation reports no computed route matches.
        """
        selection = self._extension_selection
        if selection is None or self.report.has_errors:
            return ()
        return selection.unmatched

    @property
    def dependencies(self) -> tuple[ResourceDependency, ...]:
        """The complete canonical resource closure of the compilation."""
        return self.grammar.dependencies

    def stub(
        self,
        *,
        compact: bool = False,
        component_ids: tuple[str, ...] | None = None,
        depth: int | None = None,
    ) -> str:
        """Return typing-stub text for this schema's runtime projection classes.

        The full form is an importable-quality ``.pyi`` document containing one
        class block per stable projection route, generic-route comments, and
        start aliases.  ``compact=True`` selects the deterministic agent view:
        a two-line header with an alias legend, one line per class and member,
        and a trailing start line.

        ``component_ids`` selects RELAX NG introspection component IDs; ``depth``
        bounds their outgoing ``uses`` dependencies (``None`` follows every
        reachable component).  Only selected ``route`` components can become
        classes, so a definition or pattern ID is an inventory seed rather than
        a class.  An empty selection emits no classes or aliases.  Unknown IDs
        raise ``KeyError`` and negative depths raise ``ValueError``.

        Emitting never requires a valid schema report and never calls
        :meth:`require_valid`; a schema with compilation errors emits a
        deterministic explanatory comment and its projection plan is not
        consulted.  Selection does not mutate the schema.
        """
        from pyxsd.relaxng.stubs import emit_relaxng_stub

        return emit_relaxng_stub(self, compact=compact, component_ids=component_ids, depth=depth)

    @cached_property
    def _grammar_fingerprint(self) -> str:
        """The stable identity of this compiled grammar and datatype registry."""
        return grammar_fingerprint(self.grammar, self.datatype_fingerprint)

    def require_valid(self) -> None:
        """Raise :class:`~pyxsd.exceptions.ValidationError` when compilation failed."""
        require_valid_report(self.report)

    def iter_parse(
        self,
        sources: Iterable[DocumentSource],
        *,
        errors: Literal["raise", "report"] = "raise",
    ) -> Iterator[ParseOutcome]:
        """Lazily parse explicit local sources with this compiled schema.

        This is the same sequential batch orchestration as
        :meth:`pyxsd.Schema.iter_parse`: the schema is checked before the
        first input is pulled, each input is parsed only when requested,
        expected I/O and malformed-XML failures are isolated in report mode
        and stop the batch with :class:`pyxsd.batch.BatchParseError` in raise
        mode, duplicate source IDs are rejected, and files are closed before
        an outcome is yielded.  Documents are validation-only RELAX NG
        documents, so each item is parsed with ``typed=False``.

        Parsing one schema remains non-reentrant, but the guard covers each
        item parse rather than the yield boundary: a yielded document may
        revalidate while the batch stays open.
        """
        from pyxsd.batch import iter_parse as batch_iter_parse

        return batch_iter_parse(
            cast(Any, _BatchSchema(self)),
            sources,
            errors=errors,
        )

    def parse(
        self,
        xml: str | Path | os.PathLike[str] | IO[str] | IO[bytes] | ET.Element,
        *,
        xml_policy: XmlParserPolicy | None = None,
        xml_limits: XmlLimits | None = None,
        typed: bool = True,
        capture: str = "none",
        capture_xdm: bool = False,
        limits: RelaxNGLimits | None = None,
    ) -> RelaxNGDocument:
        """Parse one instance document into the generic RELAX NG tree.

        - ``xml`` accepts a path, a readable text/binary stream, or a
          pre-parsed ``Element`` at the caller-trusted boundary, matching
          :meth:`pyxsd.Schema.parse`.  Malformed or unreadable input raises
          :class:`~pyxsd.exceptions.PyXSDError`; grammar mismatches return a
          document with instance findings.

        - ``xml_policy`` and ``xml_limits`` configure this instance parse only.
          A pre-parsed ``Element`` is a trusted value, so parser options do
          not apply to it.  A schema compiled with a trusted
          :class:`~pyxsd.resource_policy.ResourcePolicy` reads and parses
          instances through that policy instead; combining the two is
          rejected before input is read.

        - ``typed`` defaults to ``True``.  A valid typed document receives
          complete binding evidence and exposes ``scalar_value()`` and
          ``attribute_value()`` on the lexical tree; stable routes use their
          generated projection class, while a route with a semantic fallback
          and every descendant without a unique route stay generic.  No
          instance value chooses a class layout.  ``typed=False`` remains
          evidence-free validation-only parsing and rejects typed access
          explicitly.  Typed parsing never changes the boolean verdict.

        - ``capture`` is ``"none"`` by default.  ``"patterns"`` is accepted
          with ``typed=True`` as the setting for an optional, parse-scoped
          annotation table; ``capture="patterns", typed=False`` is rejected
          with ``ValueError`` before any input is read.  Other values are
          rejected the same way.  The independent ``max_capture_entries``
          budget truncates only that table, visibly and without raising;
          capture settings never truncate mandatory scalar evidence.  Table
          materialization is lazy: parsing succeeds whenever ``capture="none"``
          does, and a declared datatype decoder failure surfaces only when
          ``document.annotations`` is requested.

        - ``capture_xdm`` retains the existing opt-in XDM meaning: the same
          source revision also becomes an unannotated XML-tree view.
          A pre-parsed ``Element`` is captured structurally, without source
          bytes or spans. Per-element bindings recorded in the schema's
          namespace context are used for both validation and capture.
          ``RelaxNGDocument.revalidate`` replays this request against its
          reparsed clone, including after a transformed-root wrapper dropped
          the stale capture object, so the fresh document captures its own
          current revision.

        - ``limits`` bounds this instance's derivative and evidence work.
          ``None`` uses the compiled schema's limits.  Supplying a
          :class:`~pyxsd.relaxng.limits.RelaxNGLimits` replaces that declaration
          for this parse, and each ``None`` field in it means unlimited rather
          than inheriting the schema value; callers preserving selected schema
          defaults can pass
          ``dataclasses.replace(schema.limits, max_memo_entries=...)``.  The
          schema value is never modified.  Exhaustion raises
          :class:`~pyxsd.relaxng.errors.RelaxNGLimitError` instead of
          reporting invalidity.  A configured ``max_diagnostics`` only bounds
          finding retention; suppressed findings stay counted, the report stays
          invalid, and ``diagnostics_complete`` becomes false.

        One schema must not parse concurrently or reentrantly.  A parse sets a
        non-blocking guard before input is consumed and clears it on every exit
        path, including malformed input, limit exhaustion, and generator close.
        A competing parse raises ``RuntimeError`` immediately instead of
        waiting; separate schema objects remain independent.

        The schema report's errors are rejected before instance input is
        consumed.  Every successful call returns a fresh document report:
        frozen schema-phase issue objects followed by this parse's instance
        findings.  Instance findings cover every independent recovery case in
        source order; recovered states never make the document valid.
        """
        if not isinstance(typed, bool):
            raise TypeError("typed must be a bool")
        if not isinstance(capture, str) or capture not in ("none", "patterns"):
            raise ValueError("capture must be 'none' or 'patterns'")
        if capture == "patterns" and not typed:
            raise ValueError("capture='patterns' requires typed=True")
        if limits is not None and not isinstance(limits, RelaxNGLimits):
            raise TypeError("limits must be a RelaxNGLimits value or None")
        reject_parser_override(self._resource_policy, xml_policy, xml_limits)
        return self._parse_guarded_instance(
            xml,
            xml_policy=xml_policy,
            xml_limits=xml_limits,
            typed=typed,
            capture=capture,
            capture_xdm=capture_xdm,
            limits=limits,
        )

    def _bind_result_tree(self, element: ET.Element, *, capture: bool = True) -> RelaxNGDocument:
        """Bind one library-built result tree without a policy re-read.

        XSLT result binding materializes *element* from an already admitted
        XDM tree. Re-reading it through a trusted resource policy would parse
        bytes that policy never admitted, so this path binds the tree directly
        instead. External pre-parsed elements still take :meth:`parse`, which
        keeps rejecting them when a policy owns parsing.
        """
        return self._parse_guarded_instance(
            element,
            xml_policy=None,
            xml_limits=None,
            typed=True,
            capture="none",
            capture_xdm=capture,
            limits=None,
            contexts={},
        )

    def from_data(
        self,
        data: JsonValue,
        *,
        format: FormatName = "pyxsd-json",
        element: str | None = None,
        namespaces: Mapping[str, str] | None = None,
        fidelity: Fidelity = "strict",
    ) -> RelaxNGDocument:
        """Build and validate a document from JSON-compatible *data*.

        The data is converted to a deterministic Clark-named ElementTree with
        one recorded datatype context per constructed element, then parsed by
        the ordinary guarded instance path with ``typed=True``, default
        capture, and no XDM.  Conversion problems (malformed shape, wrong
        containers, duplicate expanded names, bare null, malformed tags, or an
        ambiguous root) raise :class:`~pyxsd.exceptions.PyXSDError` before
        validation; lexically invalid content lands on the returned document's
        report exactly as for XML input.

        - ``format`` selects one of the five published data formats.

        - ``element`` optionally names the root with a local, Clark, or EQName
          spelling.  Root-absorbed formats require it when the start pattern
          admits more than one name; otherwise it only narrows and confirms.

        - ``namespaces`` seeds the root's inherited prefix frame.  In-band
          declarations and scalar-tag contexts shadow it per element.

        - ``fidelity`` selects strict loss rejection or the documented
          best-effort fallbacks.  An unknown value raises ``ValueError``.
        """
        from pyxsd.relaxng.json_profile import data_to_relaxng_tree

        try:
            tree = data_to_relaxng_tree(
                self,
                data,
                format=format,
                element=element,
                namespaces=namespaces,
                fidelity=fidelity,
            )
        except PyXSDError as exc:
            raise PyXSDError(f"{exc} (format={format!r})") from None
        return self._parse_imported_tree(tree, format=format)

    def from_json(
        self,
        source: str | bytes | bytearray,
        *,
        format: FormatName = "pyxsd-json",
        element: str | None = None,
        namespaces: Mapping[str, str] | None = None,
        fidelity: Fidelity = "strict",
    ) -> RelaxNGDocument:
        """Parse JSON text or UTF-8 bytes and bind it like :meth:`from_data`.

        *source* is JSON content, not a path.  The format and fidelity names
        are validated before the JSON is parsed, and duplicate object keys and
        the non-standard ``NaN``/``Infinity`` constants are rejected through
        the shared JSON boundary.  The remaining options and error behavior
        match :meth:`from_data`.
        """
        from pyxsd.data_conversion.contracts import validate_fidelity, validate_format
        from pyxsd.data_conversion.import_data import json_to_data

        requested_format = validate_format(format)
        validate_fidelity(fidelity)
        try:
            data = json_to_data(source)
        except PyXSDError as exc:
            raise PyXSDError(f"{exc} (format={requested_format!r})") from None
        return self.from_data(
            data,
            format=requested_format,
            element=element,
            namespaces=namespaces,
            fidelity=fidelity,
        )

    def json_schema(
        self,
        *,
        format: FormatName = "pyxsd-json",
        element: str | None = None,
        fidelity: Fidelity = "strict",
        typed: bool = True,
        always_list: bool = False,
    ) -> dict[str, object]:
        """Describe this schema's JSON data contract as Draft 2020-12 JSON Schema.

        The generated schema matches what :meth:`from_data` accepts and
        :meth:`RelaxNGDocument.to_data` produces for the selected format, so
        every export from a valid, current revision validates against it. It is
        a structural description, never full RELAX NG validation: grammar
        validity, name classes, datatype contexts, candidate identity, and
        unexpressed ordering are listed under
        ``x-pyxsd-validation.unvalidated``.

        - ``format`` - the data-format contract; the RELAX NG profile
          describes ``"pyxsd-json"`` and advertises
          ``x-pyxsd-profile: "relaxng"``.

        - ``element`` - an optional local, Clark, or EQName spelling that
          narrows the start name class; ``None`` describes every admitted root
          name, keeping an open class symbolic.

        - ``fidelity`` - ``"strict"`` or ``"best-effort"`` representation
          handling; an unknown value raises ``ValueError``.

        - ``typed`` / ``always_list`` - native-only export options; they must
          keep their defaults for every other format.
        """
        from pyxsd.relaxng.json_schema import build_relaxng_json_schema

        return build_relaxng_json_schema(
            self,
            format=format,
            element=element,
            fidelity=fidelity,
            typed=typed,
            always_list=always_list,
        )

    def _parse_imported_tree(self, tree: ImportedTree, *, format: FormatName) -> RelaxNGDocument:
        """Parse one imported tree, then verify its parsed tag claims.

        Contexts are adapted onto lexical nodes while the parse guard is held;
        the ElementTree and its identity-keyed table are never retained.  Claim
        verification runs only after reconstruction, and only a valid document
        can produce authoritative candidate evidence.  Verification failures
        carry the public format name like pre-validation conversion failures.
        """
        from pyxsd.relaxng.json_values import verify_tag_claims

        enforce_tree_limits(tree.root, getattr(self._resource_policy, "tree_limits", None))

        def verify(document: RelaxNGDocument) -> None:
            try:
                verify_tag_claims(tree.claims, document)
            except PyXSDError as exc:
                raise PyXSDError(f"{exc} (format={format!r})") from None

        return self._parse_guarded_instance(
            tree.root,
            xml_policy=None,
            xml_limits=None,
            typed=True,
            capture="none",
            capture_xdm=False,
            limits=None,
            contexts=tree.contexts,
            _after_binding=verify if tree.claims else None,
        )

    def _parse_guarded_instance(
        self,
        xml: str | Path | os.PathLike[str] | IO[str] | IO[bytes] | ET.Element,
        *,
        xml_policy: XmlParserPolicy | None,
        xml_limits: XmlLimits | None,
        typed: bool,
        capture: str,
        capture_xdm: bool,
        limits: RelaxNGLimits | None,
        declarations: DocumentDeclarations
        | _CollectDeclarations
        | None = _CollectDeclarations.COLLECT,
        contexts: Mapping[int, DatatypeContext] | None = None,
        _after_binding: Callable[[RelaxNGDocument], None] | None = None,
    ) -> RelaxNGDocument:
        """Guard both public parsing and private revalidation with saved evidence.

        Revalidation calls this same guarded path after serializing an
        independent lexical clone, so it retains the schema's non-reentrant
        parse guard, the document's typed/capture/instance-limit settings, and
        its accepted instance DTD evidence.  The document replays its recorded
        XDM request here, and a failure on any path releases the guard.
        """
        guard = _parse_guard(self)
        if not guard.acquire(blocking=False):
            raise RuntimeError(_PARSE_BUSY)
        try:
            document = self._parse_instance(
                xml,
                xml_policy=xml_policy,
                xml_limits=xml_limits,
                typed=typed,
                capture=capture,
                capture_xdm=capture_xdm,
                limits=limits,
                declarations=declarations,
                contexts=contexts,
            )
            if _after_binding is not None:
                _after_binding(document)
            _attach_validation(
                document,
                self.extension_snapshot,
                self._extension_policy,
                typed=document.binding_evidence is not None and document.interpretations_current,
            )
            return document
        finally:
            guard.release()

    def _instance_declarations(
        self,
        source: str | Path | os.PathLike[str] | IO[str] | IO[bytes] | ET.Element,
        xml_policy: XmlParserPolicy | None,
    ) -> DocumentDeclarations | None:
        """Collect instance DTD declarations for ENTITY/ENTITIES values.

        Paths and seekable streams can be read for their prolog and then
        restored.  A trusted resource policy, a pre-parsed ``Element``, or a
        non-seekable stream has no re-readable core-admitted evidence and
        stays lexical-only, matching the existing parser boundaries.
        """
        if self._resource_policy is not None or isinstance(source, ET.Element):
            return None
        policy = xml_policy if xml_policy is not None else XmlParserPolicy.default()
        try:
            if isinstance(source, (str, os.PathLike)):
                with open(source, "rb") as stream:
                    return collect_document_declarations(stream, policy=policy)
            seekable = getattr(source, "seekable", None)
            if seekable is None or not seekable():
                return None
            marker = source.tell()
            if marker != 0:
                # The parse consumes only the bytes after the caller's current
                # position.  Evidence collected from position zero would
                # describe a different prolog, including a possibly false
                # external-subset advisory, so leave this parse lexical-only.
                return None
            try:
                return collect_document_declarations(source, policy=policy)
            finally:
                source.seek(marker)
        except Exception:
            # Declaration evidence is best effort: an unreadable prolog or a
            # rewind failure leaves datatype validation lexical-only, and the
            # ordinary parse reports input failures in its own vocabulary.
            return None

    def _parse_instance(
        self,
        xml: str | Path | os.PathLike[str] | IO[str] | IO[bytes] | ET.Element,
        *,
        xml_policy: XmlParserPolicy | None,
        xml_limits: XmlLimits | None,
        typed: bool,
        capture: str,
        capture_xdm: bool,
        limits: RelaxNGLimits | None,
        declarations: DocumentDeclarations | _CollectDeclarations | None,
        contexts: Mapping[int, DatatypeContext] | None = None,
    ) -> RelaxNGDocument:
        """Read, validate, and wrap one instance while the parse guard is held."""
        self.require_valid()
        effective_limits = _instance_limits(self.limits, limits)

        if declarations is _CollectDeclarations.COLLECT:
            declarations = (
                self._instance_declarations(xml, xml_policy)
                if _grammar_uses_unparsed_entity_types(self.grammar.start)
                else None
            )

        source = xml
        source_id = source_identifier(source)
        namespace_context = NamespaceContext()
        xdm_source = None
        element_namespaces: NamespaceContext | None = namespace_context
        # ``contexts`` marks a library-built imported tree.  It is bound in
        # place: there is no resource to read, and its recorded namespace and
        # datatype contexts cannot survive a policy re-parse.
        if self._resource_policy is not None and contexts is None:
            try:
                data = read_resource(source, self._resource_policy, purpose="instance")
                tree = self._resource_policy.parse(data, namespace_context)
            except OSError as exc:
                raise PyXSDError(f"the xml input could not be read: {exc}") from exc
            except ET.ParseError as exc:
                raise PyXSDError(f"the xml file is not well-formed XML: {exc}") from exc
            source_id = data.source_id
            if capture_xdm:
                from pyxsd.xdm.document import CaptureSource

                xdm_source = CaptureSource.from_content(data.content, source_name=data.source_id)
        elif isinstance(source, ET.Element):
            tree = source
            # Use only bindings recorded for this instance. bindings_for()
            # alone can fall back to the grammar's root frame.
            recorded = self.namespace_context._bindings
            if source in recorded:
                for element in tree.iter():
                    namespace_context.record(element, recorded.get(element, {}))
            else:
                element_namespaces = None
        else:
            if capture_xdm:
                from pyxsd.xdm.document import CaptureSource

                max_bytes = None if xml_limits is None else xml_limits.max_bytes
                try:
                    xdm_source = CaptureSource.from_input(source, max_bytes=max_bytes)
                except OSError as exc:
                    raise PyXSDError(f"the xml input could not be read: {exc}") from exc
            parse_source: Any = BytesIO(xdm_source.data) if xdm_source is not None else source
            try:
                tree = parse_with_namespaces(
                    parse_source,
                    namespace_context,
                    policy=xml_policy,
                    limits=xml_limits,
                )
            except OSError as exc:
                raise PyXSDError(f"the xml input could not be read: {exc}") from exc
            except ET.ParseError as exc:
                raise PyXSDError(f"the xml file is not well-formed XML: {exc}") from exc

        root_location = IssueLocation(source_id, (PathStep(tree.tag, 1),))
        root = RelaxNGElement.from_etree(
            tree,
            namespaces=element_namespaces,
            base_uri=source_id,
            source=root_location,
        )
        if contexts:
            _apply_imported_contexts(tree, root, contexts)
        instance_report = new_validation_report(self._resource_policy)
        with declaration_context(declarations) as entity_evidence:
            outcome = validate_element_recovering(
                root,
                self.grammar.start,
                limits=effective_limits,
            )
            binding_evidence: EvidenceGraph | None = None
            annotations: AnnotationCapture | None = None
            if typed and outcome.valid:
                binding_evidence = build_binding_evidence(
                    root,
                    self.grammar.start,
                    datatype_context=DatatypeContext(root.base_uri, root.namespaces or {}),
                    limits=effective_limits,
                    origins=self.grammar.graph.origins if capture == "patterns" else None,
                    grammar_fingerprint=self._grammar_fingerprint,
                    projection_fingerprint=self.projection.grammar_fingerprint,
                )
                if capture == "patterns":
                    annotations = AnnotationCapture(
                        root=root,
                        evidence=binding_evidence,
                        schema_id=self._grammar_fingerprint,
                        revision_id=root.revision.revision_id,
                        definition_origins={
                            name: definition.origins
                            for name, definition in self.grammar.definitions.items()
                        },
                        max_capture_entries=effective_limits.max_capture_entries,
                    )
        report_mismatches(outcome, instance_report, limits=effective_limits)

        # A skipped external subset can hide an ENTITY/ENTITIES declaration.
        # Report that once per document at the root occurrence, exactly as the
        # XSD path does; the values stay lexical-only and the report remains a
        # valid verdict with an advisory rather than an error.
        if entity_evidence is not None and entity_evidence.external_subset_skipped:
            instance_report.add_warning(
                "the document's external DTD declarations were not retrieved, so "
                "ENTITY/ENTITIES values undeclared in the internal subset "
                "could not be rejected",
                code="dtd-external-skipped",
                location=root_location,
            )
            # report_mismatches settled completeness before this advisory was
            # retained.  Re-evaluate with the same retention rule so a
            # suppressed advisory makes the report visibly incomplete, while a
            # retained advisory leaves a complete report complete.
            instance_report._set_diagnostics_complete(instance_report.suppressed_count == 0)

        merged = new_validation_report(self._resource_policy)
        # A RELAX NG merged report is deliberately initialized as complete,
        # even when the policy factory left completeness unspecified.  The
        # merge table can only downgrade it, so a policy-declared incomplete
        # contribution stays incomplete.  XSD never runs this path.
        merged._set_diagnostics_complete(True)
        merged.extend(self.report)
        merged.extend(instance_report)

        xdm_capture = None
        if xdm_source is not None:
            from pyxsd.xdm.annotations import OccurrenceCapture
            from pyxsd.xdm.document import capture_document

            xdm_capture = capture_document(
                xdm_source,
                root,
                annotations=OccurrenceCapture(),
            )
        elif capture_xdm and isinstance(source, ET.Element):
            from pyxsd.xdm.document import _capture_element

            xdm_capture = _capture_element(tree, root, element_namespaces)
        document = RelaxNGDocument(
            schema=self,
            root=root,
            source=source,
            report=merged,
            typed=typed,
            capture=capture,
            limits=limits,
            namespace_context=namespace_context,
            declarations=declarations,
            xdm_capture=xdm_capture,
            binding_evidence=binding_evidence,
            annotations=annotations,
        )
        if binding_evidence is not None:
            # Binding runs after the document owns its typed snapshot.  Route
            # selection is plan-only; the evidence argument proves ownership and
            # keeps descriptor reads on the same revision-scoped interpretation.
            bind_projection(
                document.root,
                self.projection,
                binding_evidence,
                factory=self.projection_classes,
            )
        return document


compile = RelaxNGSchema.compile
