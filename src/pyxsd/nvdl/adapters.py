"""Candidate schema adapter protocol, registry, and concrete adapters.

A candidate adapter compiles one loaded schema input for one detected
language, optionally rewrites it for attribute-section validation, and
validates temporary candidates against the compiled entry.  This module
defines the protocol and the registry that resolves adapters by
language, plus the concrete predefined-schema, XSD, RELAX NG (XML and
compact), Schematron, and nested NVDL adapters.  Native schema engines are imported
lazily inside compile/validate calls so importing this module stays
free of engine and import-cycle costs; validation itself wraps the D2
native validators rather than duplicating their conversion, diagnostic,
view, or binding logic.

The registry validates adapters structurally at registration: a non-empty
string ``adapter_id``, a non-empty set of non-empty language identifiers,
and callable ``compile``, ``rewrite_attributes``, and ``validate``
methods.  Duplicate adapter identifiers and duplicate language claims
raise :exc:`ValueError`.  Looking up a language with no registered
adapter raises
:class:`~pyxsd.pipeline.errors.CapabilityUnavailable` with remediation
naming the registered alternatives.

Concrete adapters require the authoritative original document from
``CandidateContext.original_document`` and derive each candidate input
from it with ``replace_xdm()``, so provenance, format, and resources
carry through while the original tree is never annotated.  For XSD and
RELAX NG grammar validation the returned captured view receives
translated :class:`~pyxsd.pipeline.SectionProvenance` sections built
from the candidate's immutable ``origin_map``; unknown, missing, or
ambiguous node translation is an operational
:class:`~pyxsd.pipeline.errors.AdapterExecutionError` with
``reason="provenance"``, never a candidate-invalid verdict.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable
from xml.etree import ElementTree as ET

from pyxsd.exceptions import PyXSDError
from pyxsd.namespaces import NamespaceContext
from pyxsd.nvdl.constants import INSTANCE_NS, PREDEFINED_ALLOW_NAME, PREDEFINED_REJECT_NAME
from pyxsd.nvdl.errors import NvdlSchemaError
from pyxsd.nvdl.model import SimpleAction, SimpleMode, SimpleNvdlScript, SimpleRule
from pyxsd.pipeline.adapters import (
    AdapterContext,
    AdapterInput,
    BindingView,
    ValidationIssue,
    ValidationLocation,
    ValidationOutcome,
    ValidationReport,
)
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.errors import (
    AdapterExecutionError,
    CapabilityUnavailable,
    PipelineExecutionError,
    Remediation,
)
from pyxsd.pipeline.values import SectionProvenance, Validity
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode

if TYPE_CHECKING:
    from pyxsd.nvdl.candidates import NvdlCandidate
    from pyxsd.nvdl.schemas import (
        CandidateContext,
        CompiledCandidateSchema,
        SchemaContext,
        SchemaInput,
    )

__all__ = [
    "CandidateAdapterRegistry",
    "CandidateSchemaAdapter",
    "DTDCandidateAdapter",
    "NestedNvdlCandidateAdapter",
    "PredefinedSchemaAdapter",
    "RelaxNgCandidateAdapter",
    "SchematronCandidateAdapter",
    "XsdCandidateAdapter",
    "default_candidate_adapter_registry",
]

_COMPILE_ERRORS = (PyXSDError, ET.ParseError, LookupError, ValueError, OSError)
_TRANSLATABLE_KINDS = (NodeKind.ELEMENT, NodeKind.TEXT, NodeKind.ATTRIBUTE)


@runtime_checkable
class CandidateSchemaAdapter(Protocol):
    """Compile and validate candidate schemas for a set of languages.

    ``adapter_id`` is the adapter's stable configuration identity kind and
    ``languages`` is the immutable set of detected language identifiers it
    accepts.  :meth:`compile` receives the loaded schema and its context
    (including the offered options) and returns the compiled entry with
    the effective option values it actually applied.  The default
    :meth:`rewrite_attributes` behavior returns the schema unchanged, as
    clause 8.7.3 requires when no language-specific mechanism exists.
    :meth:`validate` assesses one candidate through the selected compiled
    entry carried by the candidate context.
    """

    adapter_id: str
    languages: frozenset[str]

    def compile(self, schema: SchemaInput, context: SchemaContext) -> CompiledCandidateSchema:
        """Compile *schema* under *context* and return the compiled entry."""
        ...

    def rewrite_attributes(self, schema: SchemaInput) -> SchemaInput:
        """Return *schema* rewritten for attribute candidates, or unchanged."""
        ...

    def validate(self, candidate: Any, context: CandidateContext) -> ValidationOutcome:
        """Validate *candidate* against the entry selected by *context*."""
        ...


def _check_adapter(adapter: CandidateSchemaAdapter) -> tuple[str, frozenset[str]]:
    """Validate one adapter's identity, languages, and protocol methods."""
    adapter_id = getattr(adapter, "adapter_id", None)
    if not isinstance(adapter_id, str):
        raise TypeError("adapter_id must be a non-empty string")
    if not adapter_id:
        raise ValueError("adapter_id must not be empty")
    languages = getattr(adapter, "languages", None)
    if isinstance(languages, str) or not isinstance(languages, Iterable):
        raise TypeError("languages must be an iterable of non-empty strings")
    checked = frozenset(languages)
    if not checked:
        raise ValueError("languages must not be empty")
    for language in checked:
        if not isinstance(language, str):
            raise TypeError("languages must contain only strings")
        if not language:
            raise ValueError("languages must not contain empty identifiers")
    for method in ("compile", "rewrite_attributes", "validate"):
        if not callable(getattr(adapter, method, None)):
            raise TypeError(f"adapter must provide a callable {method}() method")
    return adapter_id, checked


class CandidateAdapterRegistry:
    """The language-to-adapter mapping offered to the schema loader.

    Registration is explicit and deterministic: adapters are validated on
    entry, duplicate identifiers or language claims are rejected, and
    :attr:`adapters` reports registrations sorted by adapter identifier.
    The registry holds no engine state and performs no imports beyond the
    pipeline error types.
    """

    def __init__(self, adapters: Iterable[CandidateSchemaAdapter] = ()) -> None:
        self._by_id: dict[str, CandidateSchemaAdapter] = {}
        self._by_language: dict[str, CandidateSchemaAdapter] = {}
        for adapter in adapters:
            self.register(adapter)

    def register(self, adapter: CandidateSchemaAdapter) -> None:
        """Register *adapter* after validating its protocol surface.

        :raises TypeError: The adapter lacks a string ``adapter_id``,
            iterable string ``languages``, or a callable protocol method.
        :raises ValueError: The identifier or a language is empty, or the
            identifier or language is already registered.
        """
        adapter_id, languages = _check_adapter(adapter)
        if adapter_id in self._by_id:
            raise ValueError(f"adapter_id {adapter_id!r} is already registered")
        for language in languages:
            if language in self._by_language:
                raise ValueError(f"language {language!r} is already registered")
        self._by_id[adapter_id] = adapter
        for language in languages:
            self._by_language[language] = adapter

    def get(self, language: str) -> CandidateSchemaAdapter | None:
        """Return the adapter claiming *language*, or ``None``."""
        return self._by_language.get(language)

    def require(self, language: str) -> CandidateSchemaAdapter:
        """Return the adapter for *language* or raise with remediation.

        :raises CapabilityUnavailable: No registered adapter claims the
            language; the remediation lists the registered adapter IDs as
            alternatives.
        """
        adapter = self.get(language)
        if adapter is None:
            summary = f"no candidate adapter is registered for schema language {language!r}"
            raise CapabilityUnavailable(
                "nvdl-unknown-schema-language",
                summary,
                capabilities=(language,),
                remediation=Remediation(
                    summary,
                    capabilities=(language,),
                    alternatives=tuple(sorted(self._by_id)),
                ),
            )
        return adapter

    @property
    def adapters(self) -> tuple[CandidateSchemaAdapter, ...]:
        """The registered adapters sorted by adapter identifier."""
        return tuple(self._by_id[key] for key in sorted(self._by_id))

    @property
    def languages(self) -> frozenset[str]:
        """Every language identifier claimed by a registered adapter."""
        return frozenset(self._by_language)

    def __iter__(self) -> Iterator[CandidateSchemaAdapter]:
        return iter(self.adapters)

    def __len__(self) -> int:
        return len(self._by_id)


# -- shared adapter helpers ---------------------------------------------------------------


def _require_language(schema: SchemaInput, languages: frozenset[str], adapter_id: str) -> None:
    """Require *schema*'s language to be one this adapter serves."""
    if schema.language not in languages:
        summary = (
            f"candidate adapter {adapter_id!r} does not serve schema language {schema.language!r}"
        )
        raise CapabilityUnavailable(
            "nvdl-unknown-schema-language",
            summary,
            capabilities=(schema.language,),
            adapter_id=adapter_id,
            remediation=Remediation(
                summary,
                adapter_id=adapter_id,
                capabilities=(schema.language,),
                alternatives=tuple(sorted(languages)),
            ),
        )


def _native_posture(context: SchemaContext, *, compact: bool = False) -> dict[str, object]:
    """The native compile posture for *context*.

    A caller resource policy replaces the XML parser posture entirely;
    compact RELAX NG accepts no XML parser options, so without a policy
    it compiles with defaults only.
    """
    if context.resource_policy is not None:
        return {"resource_policy": context.resource_policy}
    if compact:
        return {}
    return {"xml_policy": context.xml_policy, "xml_limits": context.xml_limits}


def _compile_native(
    schema: SchemaInput,
    context: SchemaContext,
    adapter_id: str,
    compile_schema: Callable[[], object],
) -> CompiledCandidateSchema:
    """Compile *schema* with *compile_schema*, wrapping engine failures.

    Policy denials propagate unchanged; other engine, parse, and I/O
    failures become operational :class:`NvdlSchemaError` values carrying
    the schema-reference chain.  Semantic schema invalidity is not
    raised here: the loader's native gate calls ``require_valid()`` on
    the returned native object before caching.
    """
    from pyxsd.nvdl.schemas import CompiledCandidateSchema

    try:
        native = compile_schema()
    except ResourcePolicyError:
        raise
    except _COMPILE_ERRORS as exc:
        raise NvdlSchemaError(
            f"schema {schema.identity.location!r} ({schema.language}) could not be compiled: {exc}",
            code="nvdl-schema-invalid",
            location=schema.location,
            chain=schema.identity.chain,
        ) from exc
    return CompiledCandidateSchema(
        identity=schema.identity,
        adapter_id=adapter_id,
        language=schema.language,
        schema=schema,
        native=native,
        attribute_mode=context.attribute_mode,
    )


def _walk_nodes(tree: XdmDocument | XdmNode) -> list[XdmNode]:
    """Every node under *tree* in document order, attributes included."""
    result: list[XdmNode] = []

    def visit(node: XdmNode) -> None:
        result.append(node)
        result.extend(node.namespace_nodes)
        result.extend(node.attributes)
        for child in node.children:
            visit(child)

    visit(tree)
    return result


def _candidate_call(
    candidate: NvdlCandidate, context: CandidateContext, adapter_id: str
) -> tuple[Any, AdapterInput, AdapterContext]:
    """Require the original document and build the derived D2 call values.

    The candidate input is the sole candidate tree derived from the
    authoritative original document, so its provenance parent, format,
    and resources carry through.  Every source node ID the candidate
    claims must exist in the original tree.

    :raises AdapterExecutionError: With ``reason="provenance"`` when the
        original document is missing or a claimed source ID is unknown.
    """
    original = context.original_document
    if original is None:
        raise AdapterExecutionError(
            "candidate validation requires CandidateContext.original_document",
            adapter_id=adapter_id,
            reason="provenance",
        )
    original_ids = {node.node_id for node in _walk_nodes(original.tree)}
    for source_ids in candidate.source_map.values():
        for source_id in source_ids:
            if source_id not in original_ids:
                raise AdapterExecutionError(
                    f"candidate {candidate.candidate_id!r} claims source node "
                    f"{source_id} outside the original document",
                    adapter_id=adapter_id,
                    reason="provenance",
                )
    derived = original.replace_xdm((candidate.document,), action_id=candidate.action_id)
    policy = context.resource_policy
    if policy is None:
        policy = context.compiled.resource_policy
    return (
        original,
        AdapterInput(document=derived),
        AdapterContext(candidate.action_id, resource_policy=policy),
    )


def _bind_candidate(
    candidate: NvdlCandidate,
    name: str,
    input: AdapterInput,
    context: AdapterContext,
) -> BindingView:
    """Bind an NVDL candidate's validated XDM as a named binding view.

    Schema-backed element views whose captured view retains an XSD or RELAX NG
    schema use the internal native binding path against the candidate XML.
    Other candidates publish their candidate root XDM as the binding value.
    The original document is never modified.
    """
    from pyxsd.nvdl.candidates import CandidateKind
    from pyxsd.relaxng import RelaxNGSchema
    from pyxsd.schema import Schema

    validation_id = f"nvdl/{candidate.candidate_id}"
    view = input.view
    schema_pool = None if view is None else view.schema_pool
    if (
        view is not None
        and candidate.kind is CandidateKind.ELEMENT
        and isinstance(schema_pool, (Schema, RelaxNGSchema))
    ):
        from pyxsd.pipeline.native import RelaxNgBinding, XsdBinding

        candidate_document = PipelineDocument(
            (candidate.document,),
            input.document.format,
            provenance=view.source,
            resources=input.document.resources,
        )
        binder = XsdBinding() if isinstance(schema_pool, Schema) else RelaxNgBinding()
        binding = binder.bind(
            AdapterInput(candidate_document, view=view),
            AdapterContext(
                context.action_id,
                resource_policy=context.resource_policy,
                provenance=view.source,
            ),
        )
        return replace(binding, name=name, source_action=validation_id)
    return BindingView(
        name,
        candidate.root,
        Validity.VALID,
        validation_id,
        validated_view=view,
    )


def _view_error(adapter_id: str, summary: str) -> AdapterExecutionError:
    return AdapterExecutionError(summary, adapter_id=adapter_id, reason="view")


def _provenance_error(adapter_id: str, summary: str) -> AdapterExecutionError:
    return AdapterExecutionError(summary, adapter_id=adapter_id, reason="provenance")


def _stable_content(node: XdmNode) -> tuple[object, ...]:
    """The content half of a translatable node's structural key."""
    if node.kind is NodeKind.ELEMENT:
        return (node.name, node.namespace_uri)
    if node.kind is NodeKind.ATTRIBUTE:
        return (node.name, node.string_value)
    return (node.string_value,)


def _captured_paths(tree: XdmDocument | XdmNode) -> dict[int, tuple[tuple[object, ...], ...]]:
    """Structural paths for a captured tree, mirroring candidate paths.

    The document node and the root element both sit at the empty path;
    translation keys keep the node kind, so the two never collide.
    Document and namespace nodes receive no translatable entry beyond
    the document's own path slot.
    """
    paths: dict[int, tuple[tuple[object, ...], ...]] = {}

    def visit(node: XdmNode, path: tuple[tuple[object, ...], ...]) -> None:
        if node.kind is NodeKind.DOCUMENT:
            for child in node.children:
                visit(child, path)
            return
        paths[node.node_id] = path
        for attribute in node.attributes:
            paths[attribute.node_id] = (*path, ("attribute", attribute.name))
        element_index = 0
        text_index = 0
        for child in node.children:
            if child.kind is NodeKind.ELEMENT:
                visit(child, (*path, ("element", child.name, element_index)))
                element_index += 1
            else:
                paths[child.node_id] = (*path, ("text", text_index, child.string_value))
                text_index += 1

    visit(tree, ())
    return paths


def _with_translated_provenance(
    candidate: NvdlCandidate,
    outcome: ValidationOutcome,
    original: Any,
    adapter_id: str,
) -> ValidationOutcome:
    """Attach translated section provenance to a grammar outcome's view.

    Each candidate element/text/attribute node is translated to its
    captured-view counterpart by ``(kind, structural path)`` plus stable
    content, and paired with the originating ``(section_id, action_id)``
    from the candidate's immutable ``origin_map`` and the candidate's
    direct source tuple (empty for placeholders and virtual elements).

    :raises AdapterExecutionError: ``reason="view"`` when the grammar
        outcome carries no validated view; ``reason="provenance"`` for
        a missing origin, missing structural path, ambiguous or missing
        translation, or an origin entry with no candidate node.
    """
    view = outcome.validated_view
    if view is None:
        raise _view_error(adapter_id, "grammar validation returned no validated view to translate")
    captured_paths = _captured_paths(view.xdm)
    captured_index: dict[tuple[object, ...], int] = {}
    for node in _walk_nodes(view.xdm):
        if node.kind in _TRANSLATABLE_KINDS:
            key = (node.kind, captured_paths[node.node_id], _stable_content(node))
            captured_index[key] = node.node_id
    sections: list[SectionProvenance] = []
    seen_keys: set[tuple[object, ...]] = set()
    seen_ids: set[int] = set()
    for node in _walk_nodes(candidate.document):
        if node.kind not in _TRANSLATABLE_KINDS:
            continue
        origin = candidate.origin_map.get(node.node_id)
        if origin is None:
            raise _provenance_error(
                adapter_id,
                f"candidate node {node.node_id} has no originating section/action",
            )
        path = candidate.structural_paths.get(node.node_id)
        if path is None:
            raise _provenance_error(
                adapter_id,
                f"candidate node {node.node_id} has no structural path",
            )
        key = (node.kind, path, _stable_content(node))
        if key in seen_keys:
            raise _provenance_error(
                adapter_id,
                f"candidate node {node.node_id} translates ambiguously",
            )
        seen_keys.add(key)
        seen_ids.add(node.node_id)
        captured_id = captured_index.get(key)
        if captured_id is None:
            raise _provenance_error(
                adapter_id,
                f"candidate node {node.node_id} has no captured counterpart",
            )
        sections.append(
            SectionProvenance(
                origin[0],
                origin[1],
                original.provenance.source,
                captured_id,
                candidate.source_for(node.node_id),
            )
        )
    if len(seen_ids) != len(candidate.origin_map):
        raise _provenance_error(
            adapter_id, "candidate origin_map names a node outside the candidate tree"
        )
    return replace(outcome, validated_view=replace(view, sections=tuple(sections)))


# -- predefined schemas ---------------------------------------------------------------------


def _predefined_name(schema: SchemaInput) -> str:
    """The ``allow``/``reject`` name a predefined schema input carries."""
    tag: str | None = None
    if schema.element is not None and isinstance(schema.element.tag, str):
        tag = schema.element.tag
    elif schema.content is not None:
        try:
            tag = ET.fromstring(schema.content).tag
        except ET.ParseError as exc:
            raise NvdlSchemaError(
                f"schema {schema.identity.location!r} ({schema.language}) "
                f"could not be compiled: {exc}",
                code="nvdl-schema-invalid",
                location=schema.location,
                chain=schema.identity.chain,
            ) from exc
    if tag == PREDEFINED_ALLOW_NAME:
        return "allow"
    if tag == PREDEFINED_REJECT_NAME:
        return "reject"
    summary = f"predefined schema element {tag!r} is neither allow nor reject"
    raise CapabilityUnavailable(
        "nvdl-unknown-predefined-schema",
        summary,
        capabilities=(tag,) if tag is not None else (),
        adapter_id=PredefinedSchemaAdapter.adapter_id,
        remediation=Remediation(
            summary,
            adapter_id=PredefinedSchemaAdapter.adapter_id,
            capabilities=(tag,) if tag is not None else (),
        ),
    )


class PredefinedSchemaAdapter:
    """Validate candidates against lowered ``allow``/``reject`` schemas.

    ``allow`` accepts every candidate and ``reject`` rejects every
    candidate with one deterministic NVDL diagnostic naming the
    candidate and its action.  Neither outcome carries a grammar view
    or writes any source annotation.
    """

    adapter_id: str = "pyxsd.nvdl.predefined"
    languages: frozenset[str] = frozenset({"predefined"})

    def compile(self, schema: SchemaInput, context: SchemaContext) -> CompiledCandidateSchema:
        """Compile a predefined schema to its ``allow``/``reject`` name.

        :raises CapabilityUnavailable: The schema language is not
            ``predefined``, or its root element is neither ``allow``
            nor ``reject`` in the predefined-schema namespace.
        :raises NvdlSchemaError: The schema content is not well-formed XML.
        """
        from pyxsd.nvdl.schemas import CompiledCandidateSchema

        _require_language(schema, self.languages, self.adapter_id)
        return CompiledCandidateSchema(
            identity=schema.identity,
            adapter_id=self.adapter_id,
            language=schema.language,
            schema=schema,
            native=_predefined_name(schema),
            attribute_mode=context.attribute_mode,
        )

    def rewrite_attributes(self, schema: SchemaInput) -> SchemaInput:
        """Return *schema* unchanged; predefined schemas need no rewrite."""
        _require_language(schema, self.languages, self.adapter_id)
        return schema

    def validate(self, candidate: NvdlCandidate, context: CandidateContext) -> ValidationOutcome:
        """Return the deterministic allow/reject outcome for *candidate*.

        A reject action's authored ``SimpleMessage`` values become one
        issue each, in authored order, with the authored text as the
        message.  Because D2 :class:`ValidationIssue` has no language
        field, each issue's ``native`` evidence is ``(message, action_id,
        candidate_id)``; the message retains ``xml:lang``.  A reject with
        no authored messages emits one deterministic fallback naming the
        action and candidate (its native evidence carries ``None`` as the
        message).  An allow action emits no diagnostic regardless of any
        authored messages.

        :raises AdapterExecutionError: ``reason="provenance"`` without
            an original document or with an unknown source ID;
            ``reason="view"`` when the compiled entry is not a
            predefined allow/reject entry.
        """
        _candidate_call(candidate, context, self.adapter_id)
        compiled = context.compiled
        if compiled.language != "predefined" or compiled.native not in ("allow", "reject"):
            raise _view_error(
                self.adapter_id, "predefined validation requires an allow/reject entry"
            )
        if compiled.native == "allow":
            return ValidationOutcome(Validity.VALID, ValidationReport())
        location = ValidationLocation(node_id=str(candidate.root.node_id))
        evidence = (candidate.action_id, candidate.candidate_id)
        if not candidate.messages:
            issue = ValidationIssue(
                "nvdl-predefined-reject",
                f"NVDL action {candidate.action_id!r} rejected candidate "
                f"{candidate.candidate_id!r}",
                location=location,
                native=(None, *evidence),
            )
            return ValidationOutcome(Validity.INVALID, ValidationReport((issue,)))
        issues = tuple(
            ValidationIssue(
                "nvdl-predefined-reject",
                message.text,
                location=location,
                native=(message, *evidence),
            )
            for message in candidate.messages
        )
        return ValidationOutcome(Validity.INVALID, ValidationReport(issues))


# -- XSD ------------------------------------------------------------------------------------


def _compile_xsd(schema: SchemaInput, context: SchemaContext) -> object:
    """Compile an XSD schema input through the native schema compiler."""
    from pyxsd.nvdl.schemas import _transfer_context
    from pyxsd.schema import Schema

    if schema.element is not None:
        element = copy.deepcopy(schema.element)
        live = schema.parsed_context
        if live is not None:
            namespace_context = _transfer_context(schema.element, element, live)
        else:
            namespace_context = NamespaceContext()
            bindings = (
                schema.namespace_context.as_dict() if schema.namespace_context is not None else {}
            )
            namespace_context.root_bindings = dict(bindings)
            namespace_context.record(element, dict(bindings))
        return Schema.compile(
            element,
            namespace_context=namespace_context,
            base_uri=schema.base_uri,
            **_native_posture(context),  # type: ignore[arg-type]
        )
    return Schema.compile(
        cast(Any, schema.open_stream()),
        base_uri=schema.base_uri,
        **_native_posture(context),  # type: ignore[arg-type]
    )


class XsdCandidateAdapter:
    """Validate candidates with the native XSD validator.

    Attribute candidates receive no synthetic rewrite.  An authored schema
    that explicitly declares the NVDL ``virtualElement`` root uses ordinary
    XSD element semantics.  Without that declaration, a native fallback
    resolves each candidate attribute by expanded name against global
    attribute declarations and applies their datatypes and fixed values;
    unknown globals and lexical or fixed failures are ordinary invalidity.
    """

    adapter_id: str = "pyxsd.nvdl.xsd"
    languages: frozenset[str] = frozenset({"xsd"})

    def compile(self, schema: SchemaInput, context: SchemaContext) -> CompiledCandidateSchema:
        """Compile *schema* to a native XSD schema.

        :raises CapabilityUnavailable: The schema language is not ``xsd``.
        :raises NvdlSchemaError: The schema could not be compiled.
        :raises ResourcePolicyError: The effective policy refuses a read.
        """
        _require_language(schema, self.languages, self.adapter_id)
        return _compile_native(
            schema, context, self.adapter_id, lambda: _compile_xsd(schema, context)
        )

    def rewrite_attributes(self, schema: SchemaInput) -> SchemaInput:
        """Return *schema* unchanged; XSD has no attribute rewrite."""
        _require_language(schema, self.languages, self.adapter_id)
        return schema

    def validate(self, candidate: NvdlCandidate, context: CandidateContext) -> ValidationOutcome:
        """Validate *candidate* with XSD and translate view provenance.

        An attribute-section candidate uses the native global-attribute
        seam when the authored schema has no declaration for the
        synthesized NVDL owner; an explicitly declared owner still uses
        ordinary XSD element semantics.  No rewrite or synthetic
        declaration is applied to the authored schema.  Native engine
        failures propagate unchanged as operational errors; document
        invalidity returns ``Validity.INVALID`` with the native report
        and captured view.

        :raises AdapterExecutionError: ``reason="view"`` when the
            compiled entry holds no native XSD schema or the outcome
            has no view; ``reason="provenance"`` for original-document
            or translation failures.
        """
        from pyxsd.pipeline.native import XsdValidator, _XsdAttributeSectionValidator
        from pyxsd.schema import Schema

        native = context.compiled.native
        if not isinstance(native, Schema):
            raise _view_error(self.adapter_id, "XSD validation requires a compiled Schema")
        original, adapter_input, adapter_context = _candidate_call(
            candidate, context, self.adapter_id
        )
        if context.compiled.attribute_mode:
            outcome = _XsdAttributeSectionValidator(
                native, f"{{{INSTANCE_NS}}}virtualElement"
            ).validate(adapter_input, adapter_context)
        else:
            outcome = XsdValidator(native).validate(adapter_input, adapter_context)
        return _with_translated_provenance(candidate, outcome, original, self.adapter_id)


# -- DTD --------------------------------------------------------------------------------------


class DTDCandidateAdapter:
    """Compile a DTD and assess element candidates with their lexical names."""

    adapter_id = "pyxsd.nvdl.dtd"
    languages = frozenset({"dtd"})

    def _reject_attributes(self) -> None:
        summary = "DTD validation cannot rewrite an NVDL attribute-section candidate"
        raise CapabilityUnavailable(
            "dtd-attribute-candidate-unsupported",
            summary,
            adapter_id=self.adapter_id,
            remediation=Remediation(
                summary,
                adapter_id=self.adapter_id,
                alternatives=("pyxsd.nvdl.xsd", "pyxsd.nvdl.relaxng"),
            ),
        )

    def compile(self, schema: SchemaInput, context: SchemaContext) -> CompiledCandidateSchema:
        """Compile the policy-admitted DTD and its external parameter entities."""
        from pyxsd.dtd.schema import DTDSchema

        _require_language(schema, self.languages, self.adapter_id)
        if context.attribute_mode:
            self._reject_attributes()
        return _compile_native(
            schema,
            context,
            self.adapter_id,
            lambda: DTDSchema.compile(
                schema.open_stream(),
                resource_policy=context.resource_policy,
                uri_resolver=context.uri_resolver,
            ),
        )

    def rewrite_attributes(self, schema: SchemaInput) -> SchemaInput:
        """Keep the input unchanged; compilation rejects attribute sections."""
        _require_language(schema, self.languages, self.adapter_id)
        return schema

    def validate(self, candidate: NvdlCandidate, context: CandidateContext) -> ValidationOutcome:
        """Report candidate-local validity with no bound or rewritten view."""
        from pyxsd.dtd.candidate import validate_candidate
        from pyxsd.dtd.schema import DTDSchema
        from pyxsd.pipeline.native import _grammar_issue

        if context.attribute_mode:
            self._reject_attributes()
        native = context.compiled.native
        if not isinstance(native, DTDSchema):
            raise _view_error(self.adapter_id, "DTD validation requires a compiled DTDSchema")
        _candidate_call(candidate, context, self.adapter_id)
        report = validate_candidate(native, candidate.document)
        return ValidationOutcome(
            Validity.INVALID if report.has_errors else Validity.VALID,
            ValidationReport(_grammar_issue(issue, {}, issue.code) for issue in report),
            native_report=report,
        )


# -- RELAX NG ---------------------------------------------------------------------------------


def _compile_relaxng(schema: SchemaInput, context: SchemaContext) -> object:
    """Compile a RELAX NG schema input through the native compiler.

    Attribute-section validation asks the native compiler to wrap the
    composed start pattern after include/external resolution.  The
    authored bytes, retained element, namespace frames, prefixes,
    comments, strings, and datatype declarations are never rewritten.
    """
    from pyxsd.relaxng import RelaxNGSchema

    syntax: Any = "compact" if schema.language == "relaxng-compact" else "xml"
    return RelaxNGSchema.compile(
        schema.open_stream(),
        syntax=syntax,
        _attribute_start=context.attribute_mode,
        **_native_posture(context, compact=syntax == "compact"),  # type: ignore[arg-type]
    )


class RelaxNgCandidateAdapter:
    """Validate candidates with the D2 RELAX NG validator.

    Attribute candidates use the clause 8.7.3 rewrite: the original
    start pattern is wrapped in an any-name element so the same
    attribute patterns validate the synthesized ``virtualElement``
    candidate under its original expanded attribute names.
    """

    adapter_id: str = "pyxsd.nvdl.relaxng"
    languages: frozenset[str] = frozenset({"relaxng", "relaxng-compact"})

    def compile(self, schema: SchemaInput, context: SchemaContext) -> CompiledCandidateSchema:
        """Compile *schema* to a native RELAX NG schema.

        :raises CapabilityUnavailable: The schema language is neither
            ``relaxng`` nor ``relaxng-compact``.
        :raises NvdlSchemaError: The schema could not be compiled.
        :raises ResourcePolicyError: The effective policy refuses a read.
        """
        _require_language(schema, self.languages, self.adapter_id)
        return _compile_native(
            schema, context, self.adapter_id, lambda: _compile_relaxng(schema, context)
        )

    def rewrite_attributes(self, schema: SchemaInput) -> SchemaInput:
        """Return *schema* unchanged for attribute candidates.

        Clause 8.7.3's start-pattern wrapper belongs to compilation: the
        native compiler applies it to the composed grammar, after every
        include and external reference has resolved.  Keeping the
        authored input unchanged is what preserves exact bytes, authored
        prefixes and frames, comments, multiline strings, quoted
        identifiers, datatype declarations, and include-only starts.

        :raises CapabilityUnavailable: The schema language is neither
            ``relaxng`` nor ``relaxng-compact``.
        """
        _require_language(schema, self.languages, self.adapter_id)
        return schema

    def validate(self, candidate: NvdlCandidate, context: CandidateContext) -> ValidationOutcome:
        """Validate *candidate* with RELAX NG and translate view provenance.

        Native engine failures, including the RELAX NG parse guard,
        propagate unchanged as operational errors; document invalidity
        returns ``Validity.INVALID`` with the native report and
        captured view.

        :raises AdapterExecutionError: ``reason="view"`` when the
            compiled entry holds no native RELAX NG schema or the
            outcome has no view; ``reason="provenance"`` for
            original-document or translation failures.
        """
        from pyxsd.pipeline.native import RelaxNgValidator
        from pyxsd.relaxng import RelaxNGSchema

        native = context.compiled.native
        if not isinstance(native, RelaxNGSchema):
            raise _view_error(
                self.adapter_id, "RELAX NG validation requires a compiled RelaxNGSchema"
            )
        original, adapter_input, adapter_context = _candidate_call(
            candidate, context, self.adapter_id
        )
        outcome = RelaxNgValidator(native).validate(adapter_input, adapter_context)
        return _with_translated_provenance(candidate, outcome, original, self.adapter_id)


# -- Schematron ---------------------------------------------------------------------------------


def _compile_schematron(schema: SchemaInput, context: SchemaContext) -> object:
    """Compile a Schematron schema input through the native compiler."""
    from pyxsd.schematron import SchematronSchema

    return SchematronSchema.compile(
        schema.open_stream(),
        **_native_posture(context),  # type: ignore[arg-type]
    )


class SchematronCandidateAdapter:
    """Validate candidates directly against compiled Schematron rules.

    The candidate XDM is consumed unchanged — including a
    ``virtualElement`` attribute candidate, which rules may target
    explicitly — and the outcome retains the native Schematron report
    with its SVRL and JSON projections and no grammar view.
    """

    adapter_id: str = "pyxsd.nvdl.schematron"
    languages: frozenset[str] = frozenset({"schematron"})

    def compile(self, schema: SchemaInput, context: SchemaContext) -> CompiledCandidateSchema:
        """Compile *schema* to a native Schematron schema.

        :raises CapabilityUnavailable: The schema language is not
            ``schematron``.
        :raises NvdlSchemaError: The schema could not be compiled.
        :raises ResourcePolicyError: The effective policy refuses a read.
        """
        _require_language(schema, self.languages, self.adapter_id)
        return _compile_native(
            schema, context, self.adapter_id, lambda: _compile_schematron(schema, context)
        )

    def rewrite_attributes(self, schema: SchemaInput) -> SchemaInput:
        """Return *schema* unchanged; Schematron consumes XDM directly."""
        _require_language(schema, self.languages, self.adapter_id)
        return schema

    def validate(self, candidate: NvdlCandidate, context: CandidateContext) -> ValidationOutcome:
        """Validate *candidate* XDM directly with the D2 Schematron validator.

        The native report (with SVRL) is retained and no grammar view
        or binding is produced.

        :raises AdapterExecutionError: ``reason="view"`` when the
            compiled entry holds no native Schematron schema;
            ``reason="provenance"`` for original-document failures.
        """
        from pyxsd.pipeline.native import SchematronValidator
        from pyxsd.schematron import SchematronSchema

        native = context.compiled.native
        if not isinstance(native, SchematronSchema):
            raise _view_error(
                self.adapter_id, "Schematron validation requires a compiled SchematronSchema"
            )
        _original, adapter_input, adapter_context = _candidate_call(
            candidate, context, self.adapter_id
        )
        return SchematronValidator(native).validate(adapter_input, adapter_context)


# -- nested NVDL ---------------------------------------------------------------------------------


def _attribute_wrapper_script(simple: SimpleNvdlScript) -> SimpleNvdlScript:
    """Wrap *simple* so an attribute candidate's virtual owner is permitted.

    The wrapper mode is the new start mode.  Its instance-namespace element
    rule (backed by an ``anyNamespace`` element rule) attaches the virtual
    owner element, and that attach action's ``useMode`` is the authored
    start mode, so the candidate's attribute sections are interpreted
    directly in the child start mode.  Authored modes are retained
    unchanged; the generated mode name cannot collide with an authored
    NCName or with simplification's ``#implicit``/``#mode-N`` names.
    """
    start_mode = simple.start_mode
    attach = SimpleAction(kind="attach", use_mode=start_mode)
    wrapper = SimpleMode(
        name="#nvdl-attribute-wrapper",
        rules=(
            SimpleRule(
                kind="namespace",
                match="elements",
                namespace_uri=INSTANCE_NS,
                wild_card="*",
                actions=(attach,),
            ),
            SimpleRule(
                kind="anyNamespace",
                match="elements",
                namespace_uri=None,
                wild_card=None,
                actions=(attach,),
            ),
        ),
    )
    modes = dict(simple.modes)
    modes[wrapper.name] = wrapper
    return SimpleNvdlScript(
        start_mode=wrapper.name,
        modes=modes,
        triggers=simple.triggers,
        location=simple.location,
        base_uri=simple.base_uri,
        source=simple.source,
    )


class NestedNvdlCandidateAdapter:
    """Validate candidates by recursively dispatching a child NVDL program.

    Compilation parses and simplifies the child script from the loaded
    schema input and builds its program through the loader bound in the
    schema context, so child schemas share the parent loader's policy,
    closure, cache, and active-stack cycle/depth protections.  The child
    program is completed (and only then cached by the loader) before its
    entry is returned; a cycle therefore leaves no partially recursive
    program behind.  In attribute mode the child script is wrapped so the
    virtual owner element is permitted while the child start mode applies
    to its attributes.

    Validation derives the candidate document from the authoritative
    original document, dispatches and compiles the child plan (candidate
    validate nodes plus their terminal ``all`` group, or the no-duty
    equivalent — never transforms or sinks), and executes that plan
    synchronously to completion before any sibling candidate resumes.  The
    child's native :class:`~pyxsd.pipeline.PipelineResult` becomes the
    outcome's native report with validity and report preserved, and no
    merged binding object is produced.  No parent native schema parse guard
    is held while the child executes: the parent entry's native object is
    the child program itself, not an entered native schema.
    """

    adapter_id: str = "pyxsd.nvdl.nested"
    languages: frozenset[str] = frozenset({"nvdl"})

    def compile(self, schema: SchemaInput, context: SchemaContext) -> CompiledCandidateSchema:
        """Compile a nested NVDL schema to its child program.

        :raises CapabilityUnavailable: The schema language is not ``nvdl``.
        :raises AdapterExecutionError: ``reason="shape"`` when the context
            is not bound to a schema loader.
        :raises NvdlScriptError: The child script is malformed or
            inconsistent.
        :raises NvdlSchemaError: A child schema cannot be loaded (including
            nested cycles).
        :raises NvdlLimitError: A child budget is exhausted.
        :raises ResourcePolicyError: The effective policy refuses a read.
        """
        from pyxsd.nvdl.compiler import NvdlProgram
        from pyxsd.nvdl.parser import parse_script
        from pyxsd.nvdl.schemas import CompiledCandidateSchema
        from pyxsd.nvdl.simplify import simplify_script

        _require_language(schema, self.languages, self.adapter_id)
        if context.loader is None:
            raise AdapterExecutionError(
                "nested NVDL compilation requires a loader-bound schema context",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        full = parse_script(
            schema.open_stream(),
            resource_policy=context.resource_policy,
            limits=context.limits,
        )
        simple = simplify_script(
            full,
            limits=context.limits,
            _attribute_default="reject" if context.attribute_mode else "attach",
        )
        if context.attribute_mode:
            simple = _attribute_wrapper_script(simple)
        program = NvdlProgram._from_simple(simple, loader=context.loader, limits=context.limits)
        return CompiledCandidateSchema(
            identity=schema.identity,
            adapter_id=self.adapter_id,
            language=schema.language,
            schema=schema,
            native=program,
            diagnostics=program.diagnostics,
            attribute_mode=context.attribute_mode,
        )

    def rewrite_attributes(self, schema: SchemaInput) -> SchemaInput:
        """Return *schema* unchanged; nested scripts are wrapped at compile time.

        Attribute-mode wrapping belongs to compilation (see
        :meth:`compile`), exactly as RELAX NG's start wrapper does, so the
        authored schema input itself is never rewritten.

        :raises CapabilityUnavailable: The schema language is not ``nvdl``.
        """
        _require_language(schema, self.languages, self.adapter_id)
        return schema

    def validate(self, candidate: NvdlCandidate, context: CandidateContext) -> ValidationOutcome:
        """Validate *candidate* with a synchronous child plan execution.

        The child's validity and projected report are preserved, its native
        ``PipelineResult`` is retained as the outcome's native report, and
        no binding or single validated view is merged from the child.

        :raises AdapterExecutionError: ``reason="view"`` when the compiled
            entry is not a nested NVDL program entry;
            ``reason="provenance"`` for original-document failures.  A child
            operational failure propagates its original cause, never an
            invalid verdict.
        """
        from pyxsd.nvdl.compiler import NvdlProgram
        from pyxsd.pipeline.executor import execute_plan

        compiled = context.compiled
        if compiled.language != "nvdl" or not isinstance(compiled.native, NvdlProgram):
            raise _view_error(
                self.adapter_id, "nested NVDL validation requires a compiled child program"
            )
        _original, adapter_input, adapter_context = _candidate_call(
            candidate, context, self.adapter_id
        )
        program = compiled.native
        derived = adapter_input.document
        dispatch = program.dispatch(derived)
        plan = program.compile_plan(derived, dispatch=dispatch)
        try:
            result = execute_plan(plan, derived, resource_policy=adapter_context.resource_policy)
        except PipelineExecutionError as exc:
            raise exc.cause from exc
        return ValidationOutcome(
            result.validity,
            result.report,
            native_report=result,
        )


def default_candidate_adapter_registry() -> CandidateAdapterRegistry:
    """Return a registry holding the built-in candidate adapters.

    Registration reuses :class:`CandidateAdapterRegistry` semantics:
    each adapter is validated on entry and duplicate identifiers or
    language claims are rejected.
    """
    return CandidateAdapterRegistry(
        [
            PredefinedSchemaAdapter(),
            XsdCandidateAdapter(),
            DTDCandidateAdapter(),
            RelaxNgCandidateAdapter(),
            SchematronCandidateAdapter(),
            NestedNvdlCandidateAdapter(),
        ]
    )
