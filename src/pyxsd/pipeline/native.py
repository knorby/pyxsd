"""Native validation, binding, and import over existing XDM snapshots."""

from __future__ import annotations

import hashlib
import json
import math
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from decimal import Decimal
from importlib import import_module
from typing import TYPE_CHECKING, Any, ClassVar, TypeAlias, cast

# Resolve public annotations through the lazy package, without loading XDM here.
import pyxsd.pipeline as _pipeline
from pyxsd.exceptions import ValidationError
from pyxsd.pipeline.errors import AdapterExecutionError, CapabilityUnavailable, Remediation
from pyxsd.pipeline.values import DocumentProvenance, FormatRef, Validity

if TYPE_CHECKING:
    from typing import Literal
    from xml.etree.ElementTree import Element

    from referencing import Registry

    from pyxsd.document import Document
    from pyxsd.dtd.schema import DTDSchema as DTDSchema
    from pyxsd.locations import DataLocation, PathStep
    from pyxsd.pipeline import native as _engine_types
    from pyxsd.relaxng import RelaxNGSchema
    from pyxsd.schema import Schema
    from pyxsd.schemaless import JsonLimits, TypePolicy
    from pyxsd.schematron import SchematronSchema
    from pyxsd.validation import ValidationIssue as NativeIssue
    from pyxsd.xdm.nodes import XdmDocument, XdmNode
    from pyxsd.xdm.schema import SchemaPool

    _GrammarSchema = Schema | RelaxNGSchema
    _StoredRegistry: TypeAlias = Registry[Any] | None
else:
    # The optional registry is opaque at runtime; reflecting on the class
    # must not require the JSON Schema extra.
    _StoredRegistry: TypeAlias = object

    class _EngineTypes:
        """Resolve native annotation names only when evaluated."""

        def __getattr__(self, name: str) -> object:
            modules = {
                "DTDSchema": "pyxsd.dtd.schema",
                "JsonLimits": "pyxsd.schemaless",
                "RelaxNGSchema": "pyxsd.relaxng",
                "Schema": "pyxsd.schema",
                "SchematronSchema": "pyxsd.schematron",
                "TypePolicy": "pyxsd.schemaless",
            }
            return getattr(import_module(modules[name]), name)

    _engine_types = _EngineTypes()

# Dataclasses on Python 3.15 probe leading qualified names for ClassVar and
# InitVar. Keep those lookups deferred until annotation introspection.
_XsdSchema: TypeAlias = "_engine_types.Schema"
_DtdSchema: TypeAlias = "_engine_types.DTDSchema"
_RelaxNgSchema: TypeAlias = "_engine_types.RelaxNGSchema"
_SchematronSchema: TypeAlias = "_engine_types.SchematronSchema"
_OptionalJsonLimits: TypeAlias = "_engine_types.JsonLimits | None"
_OptionalTypePolicy: TypeAlias = "_engine_types.TypePolicy | None"

__all__ = [
    "DTDValidator",
    "JsonSchemaValidator",
    "JsonTextImporter",
    "RelaxNgBinding",
    "RelaxNgValidator",
    "SchematronValidator",
    "XsdBinding",
    "XsdValidator",
]

_OptionScalar = bool | int | float | str | None
_Option = _OptionScalar | tuple[_OptionScalar, ...]


def _check_call(input: _pipeline.AdapterInput, context: _pipeline.AdapterContext) -> None:
    from pyxsd.pipeline.adapters import AdapterContext, AdapterInput

    if type(input) is not AdapterInput:
        raise TypeError("input must be an AdapterInput")
    if type(context) is not AdapterContext:
        raise TypeError("context must be an AdapterContext")


def _input_tree(input: _pipeline.AdapterInput, adapter_id: str) -> XdmNode:
    from pyxsd.xdm.nodes import NodeKind, XdmDocument

    try:
        tree = input.document.tree
        if isinstance(tree, XdmDocument):
            elements = tuple(child for child in tree.children if child.kind is NodeKind.ELEMENT)
            if len(elements) != 1:
                raise AdapterExecutionError(
                    f"input requires exactly one element child; found {len(elements)}",
                    adapter_id=adapter_id,
                    reason="shape",
                )
        elif tree.kind is not NodeKind.ELEMENT:
            raise TypeError("input requires an XDM document or element node")
    except TypeError as exc:
        raise AdapterExecutionError(str(exc), adapter_id=adapter_id, reason="shape") from exc
    return tree


def _is_in_tree(node: XdmNode, tree: XdmNode) -> bool:
    current: XdmNode | None = node
    while current is not None:
        if current is tree:
            return True
        current = current.parent
    return False


def _convert_tree(
    input: _pipeline.AdapterInput, schema: _GrammarSchema, adapter_id: str
) -> Element:
    from pyxsd.xdm.document import element_from_xdm
    from pyxsd.xdm.nodes import NodeKind, XdmDocument

    tree = _input_tree(input, adapter_id)
    root = tree
    if isinstance(tree, XdmDocument):
        (root,) = tuple(child for child in tree.children if child.kind is NodeKind.ELEMENT)
    try:
        return element_from_xdm(root, schema.namespace_context)
    except Exception as exc:
        raise AdapterExecutionError(
            f"cannot convert the XDM tree: {exc}", adapter_id=adapter_id, reason="conversion"
        ) from exc


def _validity(valid: bool) -> Validity:
    return Validity.VALID if valid else Validity.INVALID


def _grammar_issue(
    issue: NativeIssue, nodes: dict[tuple[PathStep, ...], XdmNode], code: str
) -> _pipeline.ValidationIssue:
    from pyxsd.pipeline.adapters import ValidationIssue, ValidationLocation

    location = issue.location
    if location is None:
        projected = ValidationLocation()
    else:
        # A schema-phase path addresses the schema, not the captured instance.
        node = nodes.get(location.path) if issue.phase == "instance" else None
        if node is not None and location.attribute is not None:
            node = node.attribute(location.attribute)
        projected = ValidationLocation(
            None if node is None else str(node.node_id), location.path, native=location
        )
    return ValidationIssue(code, issue.message, location=projected, native=issue)


def _grammar_report(document: Document, xdm: XdmDocument, code: str) -> _pipeline.ValidationReport:
    from pyxsd.pipeline.adapters import ValidationReport

    issues = tuple(document.report)
    if not issues:
        return ValidationReport()
    nodes = {}
    for node in xdm.descendants:
        location = node.source_location()
        if location is not None:
            nodes[location.path] = node
    return ValidationReport(_grammar_issue(issue, nodes, code) for issue in issues)


def _validate_grammar(
    input: _pipeline.AdapterInput,
    context: _pipeline.AdapterContext,
    schema: _GrammarSchema,
    adapter_id: str,
    code: str,
) -> _pipeline.ValidationOutcome:
    from pyxsd.pipeline.adapters import ValidationOutcome
    from pyxsd.pipeline.documents import ValidatedXdmView

    _check_call(input, context)
    _input_tree(input, adapter_id)
    schema.require_valid()
    element = _convert_tree(input, schema, adapter_id)
    document = schema._bind_result_tree(element, capture=True)
    xdm = document.to_xdm()
    return ValidationOutcome(
        _validity(document.is_valid),
        _grammar_report(document, xdm, code),
        native_report=document.report,
        native_document=document,
        validated_view=ValidatedXdmView(
            action_id=context.action_id,
            xdm=xdm,
            source=input.document.provenance,
            schema_pool=schema,
            checked_document=document,
        ),
        binding=document.root,
        occurrence=input.occurrence,
        validation=document.validation,
    )


@dataclass(frozen=True, slots=True)
class _XsdAttributeSectionValidator:
    """Validate an NVDL attribute candidate against global XSD attributes.

    This is the small private XSD seam behind an NVDL attribute section whose
    authored schema declares global attributes but no root element for the
    synthesized NVDL owner.  When the schema declares *element_name*, normal
    XSD element validation runs unchanged.  Otherwise each candidate
    attribute is resolved by expanded name against the schema's global
    attribute declarations and its declared datatype is applied.  No
    declaration is injected into the authored schema, and missing
    declarations or lexical failures are ordinary invalidity.
    """

    schema: _XsdSchema
    element_name: str
    adapter_id: ClassVar[str] = "pyxsd.xsd"
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        from pyxsd.schema import Schema

        if not isinstance(self.schema, Schema):
            raise TypeError("schema must be a compiled Schema")
        if not isinstance(self.element_name, str) or not self.element_name:
            raise TypeError("element_name must be a non-empty string")

    def validate(
        self, input: _pipeline.AdapterInput, context: _pipeline.AdapterContext
    ) -> _pipeline.ValidationOutcome:
        """Return XSD validity for the attribute section or declared element."""
        from pyxsd.xdm.schema import SchemaPool

        _check_call(input, context)
        _input_tree(input, self.adapter_id)
        self.schema.require_valid()
        pool = SchemaPool.from_schema(self.schema)
        if pool.get_element(self.element_name) is not None:
            return _validate_grammar(input, context, self.schema, self.adapter_id, "xsd-invalid")
        return _validate_xsd_attribute_section(input, context, self.schema, self.adapter_id, pool)


def _validate_xsd_attribute_section(
    input: _pipeline.AdapterInput,
    context: _pipeline.AdapterContext,
    schema: _XsdSchema,
    adapter_id: str,
    pool: SchemaPool,
) -> _pipeline.ValidationOutcome:
    """Assess a virtual owner's attributes against global declarations.

    The native global-attribute adapters (declaration lookup, declared
    datatype, occurrence annotations) come from the shared XDM schema pool.
    The result is a normal native :class:`Document`/XDM capture projected by
    the same grammar report and validated-view helpers as element validation,
    so candidate provenance translation and independent bindings behave the
    same on this path.
    """
    from dataclasses import replace
    from types import SimpleNamespace

    from pyxsd.document import Document
    from pyxsd.locations import ParseProvenance
    from pyxsd.namespaces import local_name
    from pyxsd.pipeline.adapters import ValidationOutcome
    from pyxsd.pipeline.documents import ValidatedXdmView
    from pyxsd.resource_policy import new_validation_report
    from pyxsd.xdm.document import _capture_element
    from pyxsd.xdm.validation import _constraint
    from pyxsd.xsd_data_types import xsd_value_key

    element = _convert_tree(input, schema, adapter_id)
    report = new_validation_report(schema.resource_policy)
    provenance = ParseProvenance(element, None)
    typed: dict[str, object] = {}
    for name, lexical in element.attrib.items():
        declaration = pool.get_attribute(name)
        location = provenance.source_location(element)
        assert location is not None
        location = replace(location, attribute=name)
        if declaration is None:
            report.add_error(
                f"attribute {name!r} has no global declaration in the schema",
                code="unknown-attribute",
                element=local_name(name),
                location=location,
            )
            continue
        type_adapter = declaration.type
        if type_adapter is None or not type_adapter.is_valid(lexical):
            report.add_error(
                f"attribute {name!r} is not valid against its declared type",
                code="invalid-attribute",
                element=local_name(name),
                location=location,
            )
            continue
        typed_value = type_adapter.cast(lexical)
        fixed = _constraint(getattr(declaration, "_er", None), "getFixed")
        if fixed is not None and xsd_value_key(typed_value) != xsd_value_key(
            type_adapter.cast(fixed)
        ):
            report.add_error(
                f"attribute {name!r} conflicts with its fixed value",
                code="fixed-attribute",
                element=local_name(name),
                location=location,
            )
            continue
        typed[name] = typed_value
    bound = SimpleNamespace(
        _name_=element.tag,
        _attribs_=typed,
        _children_=(),
        _value_=None,
        _tail_=None,
    )
    capture = _capture_element(element, bound, None)
    document = Document(
        schema,
        bound,
        element,
        report,
        provenance=provenance,
        xdm_capture=capture,
    )
    xdm = document.to_xdm()
    return ValidationOutcome(
        _validity(document.is_valid),
        _grammar_report(document, xdm, "xsd-invalid"),
        native_report=document.report,
        native_document=document,
        validated_view=ValidatedXdmView(
            action_id=context.action_id,
            xdm=xdm,
            source=input.document.provenance,
            schema_pool=schema,
            checked_document=document,
        ),
        binding=bound,
        occurrence=input.occurrence,
        validation=document.validation,
    )


@dataclass(frozen=True, slots=True)
class DTDValidator:
    """Assess an XDM candidate or an atomic string containing lexical XML.

    A string needs a DOCTYPE or an explicit lexical ``root``. Its native
    document survives a failed namespace projection. Node inputs have
    candidate-local IDs and produce no binding or augmented tree.
    """

    schema: _DtdSchema
    root: str | None = None
    allow_external_subset_override: bool = False
    adapter_id: ClassVar[str] = "pyxsd:validate/dtd"
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        from pyxsd.dtd.schema import DTDSchema

        if not isinstance(self.schema, DTDSchema):
            raise TypeError("schema must be a compiled DTDSchema")
        if self.root is not None and not isinstance(self.root, str):
            raise TypeError("root must be a string or None")
        if type(self.allow_external_subset_override) is not bool:
            raise TypeError("allow_external_subset_override must be a bool")

    def validate(
        self, input: _pipeline.AdapterInput, context: _pipeline.AdapterContext
    ) -> _pipeline.ValidationOutcome:
        """Keep the native DTD findings and any lexical document evidence."""
        from io import StringIO

        from pyxsd.dtd.candidate import validate_candidate
        from pyxsd.pipeline.adapters import ValidationOutcome, ValidationReport
        from pyxsd.pipeline.documents import ValidatedXdmView
        from pyxsd.xdm import XdmAtomic

        _check_call(input, context)
        items = input.document.xdm
        document = None
        view = None
        if len(items) == 1 and isinstance(items[0], XdmAtomic) and isinstance(items[0].value, str):
            document = self.schema.parse(
                StringIO(items[0].string_value),
                root=self.root,
                allow_external_subset_override=self.allow_external_subset_override,
            )
            report = document.report
            report.metadata.update(
                dtd_exclusions=document.exclusions,
                dtd_id_scope="document",
                dtd_attribute_origins=tuple(a.origin for a in document.attribute_values),
            )
            try:
                xdm = document.to_xdm()
            except CapabilityUnavailable as exc:
                if exc.code != "dtd-namespace-projection-unavailable":
                    raise
            else:
                view = ValidatedXdmView(
                    context.action_id, xdm, input.document.provenance, checked_document=document
                )
        else:
            report = validate_candidate(
                self.schema, _input_tree(input, self.adapter_id), expected_root=self.root
            )
            report.metadata["dtd_mode"] = "application-selected"
        return ValidationOutcome(
            _validity(not report.has_errors),
            ValidationReport(_grammar_issue(issue, {}, issue.code) for issue in report),
            native_report=report,
            native_document=document,
            validated_view=view,
            occurrence=input.occurrence,
        )


@dataclass(frozen=True, slots=True)
class XsdValidator:
    """Validate a whole XDM tree using a compiled :class:`~pyxsd.schema.Schema`.

    The input must be a document with exactly one element child or a single
    element node; another XDM shape raises
    :exc:`~pyxsd.pipeline.errors.AdapterExecutionError` with ``reason="shape"``
    before the engine runs. A schema that failed compilation raises its
    :class:`~pyxsd.exceptions.ValidationError` unchanged. The schema is reused
    directly. The captured tree is independent of the input and the outcome
    retains the native document, report, and root binding. An input occurrence
    is retained as evidence without narrowing validation.
    """

    schema: _XsdSchema
    adapter_id: ClassVar[str] = "pyxsd.xsd"
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        from pyxsd.schema import Schema

        if not isinstance(self.schema, Schema):
            raise TypeError("schema must be a compiled Schema")

    def validate(
        self, input: _pipeline.AdapterInput, context: _pipeline.AdapterContext
    ) -> _pipeline.ValidationOutcome:
        """Return the native assessment or raise a shape or conversion error.

        Native schema operation exceptions propagate unchanged.
        """
        return _validate_grammar(input, context, self.schema, self.adapter_id, "xsd-invalid")


@dataclass(frozen=True, slots=True)
class RelaxNgValidator:
    """Validate a whole XDM tree using a compiled RELAX NG schema.

    The input must be a document with exactly one element child or a single
    element node; another XDM shape raises
    :exc:`~pyxsd.pipeline.errors.AdapterExecutionError` with ``reason="shape"``
    before the engine runs. A schema that failed compilation raises its
    :class:`~pyxsd.exceptions.ValidationError` unchanged. The schema is reused
    directly. The captured tree is independent of the input and the outcome
    retains the native document, report, and root binding. An input occurrence
    is retained as evidence without narrowing validation.
    """

    schema: _RelaxNgSchema
    adapter_id: ClassVar[str] = "pyxsd.relaxng"
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        from pyxsd.relaxng import RelaxNGSchema

        if not isinstance(self.schema, RelaxNGSchema):
            raise TypeError("schema must be a compiled RelaxNGSchema")

    def validate(
        self, input: _pipeline.AdapterInput, context: _pipeline.AdapterContext
    ) -> _pipeline.ValidationOutcome:
        """Return the native assessment or raise a shape or conversion error.

        Native schema operation exceptions, including the parse guard, propagate
        unchanged.
        """
        return _validate_grammar(input, context, self.schema, self.adapter_id, "relaxng-invalid")


def _option_scalar(name: str, value: object) -> _OptionScalar:
    if isinstance(value, str):
        return str.__str__(value)
    if value is None or type(value) in (bool, int, float):
        return cast(_OptionScalar, value)
    raise TypeError(f"Schematron option {name!r} must contain only scalar values")


def _option(name: str, value: object) -> _Option:
    if type(value) is tuple:
        return tuple(_option_scalar(name, item) for item in value)
    return _option_scalar(name, value)


def _advisory(outcome: object) -> bool:
    """Whether a failed assertion is advisory-only (``warning``/``information`` flags).

    Advisory findings stay in the projected issues and the native report;
    only the pipeline outcome's validity ignores them, matching how
    application validators (for example KoSIT's) classify flagged rules.
    An outcome with no flags, or with any non-advisory flag, invalidates.
    """
    flags = getattr(outcome, "flags", ())
    return bool(flags) and all(token in ("warning", "information") for token in flags)


def _option_identity(value: _Option) -> object:
    if isinstance(value, tuple):
        return [_option_identity(item) for item in value]
    if type(value) is int:
        # Hexadecimal avoids Python's configurable decimal conversion limit.
        return {"int": hex(value)}
    return value


@dataclass(frozen=True, slots=True, init=False)
class SchematronValidator:
    """Validate the original XDM tree against compiled Schematron rules.

    Keyword options are forwarded to the engine's validation call. Their
    values must be ``None``, booleans, integers, floats, strings, or tuples of
    those scalars. Mapping-valued options such as ``parameters`` are not
    accepted. The keyword-only ``limits`` option carries a
    :class:`~pyxsd.schematron.SchematronValidationLimits` value for the
    validation call instead, and the keyword-only ``advisory_flags`` option
    opts into application-level advisory semantics: failed assertions whose
    flags are only ``warning``/``information`` tokens then stay in the
    projected issues without making the outcome invalid. By default the
    outcome validity is strict (the native report's ``is_valid``), whatever
    flags the failed assertions carry. The call context supplies
    ``resource_policy``. The input must
    be a document with exactly one element child or a single element node;
    another XDM shape raises
    :exc:`~pyxsd.pipeline.errors.AdapterExecutionError` with
    ``reason="shape"`` before the engine runs. The outcome retains the native
    report with its SVRL and JSON methods. It has no separately annotated view
    or native binding.
    """

    schema: _SchematronSchema
    _options: tuple[tuple[str, _Option], ...] = field(repr=False)
    _limits: object = field(default=None, repr=False)
    _advisory_flags: bool = field(default=False, repr=False)
    config_digest: str | None = field(default=None)
    adapter_id: ClassVar[str] = "pyxsd.schematron"

    def __init__(
        self,
        schema: SchematronSchema,
        *,
        limits: object = None,
        advisory_flags: bool = False,
        **options: object,
    ) -> None:
        from pyxsd.schematron import SchematronSchema
        from pyxsd.schematron.limits import SchematronValidationLimits

        if not isinstance(schema, SchematronSchema):
            raise TypeError("schema must be a compiled SchematronSchema")
        if limits is not None and not isinstance(limits, SchematronValidationLimits):
            raise TypeError("Schematron option 'limits' must be a SchematronValidationLimits")
        if type(advisory_flags) is not bool:
            raise TypeError("Schematron option 'advisory_flags' must be a boolean")
        if any(str.__str__(key) == "resource_policy" for key in options):
            raise TypeError(
                "Schematron option 'resource_policy' is not accepted; "
                "supply a resource policy through AdapterContext"
            )
        pairs = tuple(
            sorted((str.__str__(key), _option(key, value)) for key, value in options.items())
        )
        identity: list[tuple[str, object]] = [
            (name, _option_identity(value)) for name, value in pairs
        ]
        if limits is not None:
            identity.append(("limits", repr(limits)))
        if advisory_flags:
            identity.append(("advisory_flags", True))
        digest = None
        if identity:
            payload = json.dumps(
                identity,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            digest = hashlib.sha256(payload.encode("utf-8", errors="surrogatepass")).hexdigest()
        object.__setattr__(self, "schema", schema)
        object.__setattr__(self, "_options", pairs)
        object.__setattr__(self, "_limits", limits)
        object.__setattr__(self, "_advisory_flags", advisory_flags)
        object.__setattr__(self, "config_digest", digest)

    def validate(
        self, input: _pipeline.AdapterInput, context: _pipeline.AdapterContext
    ) -> _pipeline.ValidationOutcome:
        """Run the native rules and project locations only within the supplied tree."""
        from pyxsd.pipeline.adapters import (
            ValidationIssue,
            ValidationLocation,
            ValidationOutcome,
            ValidationReport,
        )
        from pyxsd.schematron.model import _node_issue_location
        from pyxsd.schematron.svrl import _issue_message
        from pyxsd.xdm.nodes import XdmNode

        _check_call(input, context)
        tree = _input_tree(input, self.adapter_id)
        options: dict[str, Any] = dict(self._options)
        if self._limits is not None:
            options["limits"] = self._limits
        report = self.schema.validate(tree, resource_policy=context.resource_policy, **options)
        issues = []
        for outcome in report.outcomes:
            node = outcome.primary_subject
            if isinstance(node, XdmNode) and _is_in_tree(node, tree):
                native_location = _node_issue_location(node)
                location = ValidationLocation(
                    str(node.node_id), native_location.path, native=native_location
                )
            else:
                location = ValidationLocation()
            issues.append(
                ValidationIssue(
                    "schematron-invalid",
                    _issue_message(outcome),
                    location=location,
                    native=outcome,
                )
            )
        valid = report.is_valid
        if self._advisory_flags:
            valid = not any(not _advisory(outcome) for outcome in report.failed_assertions)
        return ValidationOutcome(
            _validity(valid),
            ValidationReport(issues),
            native_report=report,
            occurrence=input.occurrence,
        )


def _selected_behavior(schema: _GrammarSchema) -> bool:
    from pyxsd.extension_policy import _OFF

    snapshot = getattr(schema, "extension_snapshot", None)
    if snapshot is None:
        return False
    policy = getattr(schema, "_extension_policy", _OFF)
    return bool(snapshot.registrations or snapshot._rules or policy.rule_ids)


def _checked_document(view: _pipeline.ValidatedXdmView, schema: _GrammarSchema, adapter_id: str):
    """Verify and return a view's checked native document, when present."""
    from pyxsd.document import Document

    handle = view.checked_document
    if handle is None:
        if _selected_behavior(schema):
            raise AdapterExecutionError(
                "a checked document is required when selected extensions are active",
                adapter_id=adapter_id,
                reason="view",
            )
        return None
    if not isinstance(handle, Document):
        raise AdapterExecutionError(
            "the checked document evidence is not a native Document",
            adapter_id=adapter_id,
            reason="view",
        )
    if handle.schema is not schema:
        raise AdapterExecutionError(
            "the checked document evidence belongs to another schema",
            adapter_id=adapter_id,
            reason="view",
        )
    if getattr(handle, "interpretations_current", True) is not True:
        raise AdapterExecutionError(
            "the checked document evidence is stale",
            adapter_id=adapter_id,
            reason="view",
        )
    try:
        current = handle.to_xdm()
    except Exception as exc:
        raise AdapterExecutionError(
            f"the checked document evidence is stale: {exc}",
            adapter_id=adapter_id,
            reason="view",
        ) from exc
    if current is not view.xdm:
        raise AdapterExecutionError(
            "the checked document evidence does not match the validated view",
            adapter_id=adapter_id,
            reason="view",
        )
    return handle


def _bind_view(
    input: _pipeline.AdapterInput,
    context: _pipeline.AdapterContext,
    schema_type: type[_GrammarSchema],
    adapter_id: str,
) -> _pipeline.BindingView:
    """Bind the input tree through the schema retained by its validated view.

    The view must have been produced from the input document itself: its
    ``source`` must be ``input.document.provenance`` by identity. A missing,
    mismatched, or foreign view raises
    :exc:`~pyxsd.pipeline.errors.AdapterExecutionError` with ``reason="view"``.
    The input shape is checked next, then ``schema.require_valid()`` runs
    outside any wrapping ``try``. When the view retains the checked native
    document from validation, that exact document supplies the binding root
    without binding a second time. A :class:`~pyxsd.exceptions.ValidationError`
    raised by the legacy bind seam becomes ``AdapterExecutionError`` with
    ``reason="conversion"`` chained from it; every other engine exception,
    including the RELAX NG parse guard and the ``require_valid()`` failure,
    propagates unchanged.
    """
    from pyxsd.pipeline.adapters import BindingView

    _check_call(input, context)
    view = input.view
    if view is None or not isinstance(view.schema_pool, schema_type):
        raise AdapterExecutionError(
            f"a validated view from {schema_type.__name__} is required",
            adapter_id=adapter_id,
            reason="view",
        )
    if view.source is not input.document.provenance:
        raise AdapterExecutionError(
            "the validated view was produced from another document",
            adapter_id=adapter_id,
            reason="view",
        )
    _input_tree(input, adapter_id)
    schema = view.schema_pool
    schema.require_valid()
    handle = _checked_document(view, schema, adapter_id)
    if handle is not None:
        return BindingView(
            context.action_id,
            handle.root,
            _validity(handle.is_valid),
            view.action_id,
            validated_view=view,
            bound_document=handle,
        )
    element = _convert_tree(input, schema, adapter_id)
    try:
        document = schema._bind_result_tree(element, capture=False)
    except ValidationError as exc:
        raise AdapterExecutionError(
            f"cannot bind the invalid document: {exc}", adapter_id=adapter_id, reason="conversion"
        ) from exc
    return BindingView(
        context.action_id,
        document.root,
        _validity(document.is_valid),
        view.action_id,
        validated_view=view,
        bound_document=document,
    )


@dataclass(frozen=True, slots=True)
class XsdBinding:
    """Expose an XSD root binding via the schema retained by a validated view."""

    adapter_id: ClassVar[str] = "pyxsd.xsd-binding"
    config_digest: ClassVar[None] = None

    def bind(
        self, input: _pipeline.AdapterInput, context: _pipeline.AdapterContext
    ) -> _pipeline.BindingView:
        """Bind the source tree with the prior view's schema, without XDM capture.

        The input must be a document with exactly one element child or a single
        element node, and the view must have been produced from that document.
        An incompatible view, a foreign view, or another XDM shape raises
        :exc:`~pyxsd.pipeline.errors.AdapterExecutionError` with ``reason="view"`` or
        ``reason="shape"``. A partial root that the engine returns remains
        inspectable on an invalid result.
        """
        from pyxsd.schema import Schema

        return _bind_view(input, context, Schema, self.adapter_id)


@dataclass(frozen=True, slots=True)
class RelaxNgBinding:
    """Expose a RELAX NG root binding via the schema retained by a validated view."""

    adapter_id: ClassVar[str] = "pyxsd.relaxng-binding"
    config_digest: ClassVar[None] = None

    def bind(
        self, input: _pipeline.AdapterInput, context: _pipeline.AdapterContext
    ) -> _pipeline.BindingView:
        """Bind the source tree with the prior view's schema, without XDM capture.

        The input must be a document with exactly one element child or a single
        element node, and the view must have been produced from that document.
        An incompatible view, a foreign view, or another XDM shape raises
        :exc:`~pyxsd.pipeline.errors.AdapterExecutionError` with ``reason="view"`` or
        ``reason="shape"``. A partial root that the engine returns remains
        inspectable on an invalid result. The native parse guard still applies.
        """
        from pyxsd.relaxng import RelaxNGSchema

        return _bind_view(input, context, RelaxNGSchema, self.adapter_id)


_JsonSchema = bool | Mapping[str, object] | str
_JsonValue = (
    bool | int | float | Decimal | str | list["_JsonValue"] | dict[str, "_JsonValue"] | None
)
_JSON_FORMAT = FormatRef("application/json")
_JSON_SCHEMA_EXTRA = "JSON Schema guidance requires the pyxsd[jsonschema] extra"


def _check_loaded_option(value: object, name: str, module_name: str, type_name: str) -> None:
    if value is not None:
        # An instance requires its defining module to be loaded already. Checking
        # that module keeps adapter construction from importing an engine.
        module = sys.modules.get(module_name)
        if module is None or type(value) is not getattr(module, type_name):
            raise TypeError(f"{name} must be a {type_name} or None")


def _json_configuration(value: _JsonValue) -> str:
    """Serialize canonical JSON with sorted keys and exact numeric values."""
    if isinstance(value, dict):
        members = (f"{json.dumps(key)}:{_json_configuration(value[key])}" for key in sorted(value))
        return "{" + ",".join(members) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_json_configuration(member) for member in value) + "]"
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        number = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
        sign, digits, exponent = number.as_tuple()
        coefficient = "".join(map(str, digits))
        significant = coefficient.rstrip("0")
        if not significant:
            return "0"
        power = cast(int, exponent) + len(coefficient) - len(significant)
        return f"{'-' * sign}{significant}e{power}"
    return json.dumps(value)


def _json_config_digest(value: _JsonValue) -> str:
    return hashlib.sha256(_json_configuration(value).encode("ascii")).hexdigest()


def _canonical_type_policy(types: TypePolicy) -> tuple[TypePolicy, dict[str, _JsonValue]]:
    # The engine has no public reverse lookup for its built-in scalar adapters.
    from pyxsd.schemaless.types import _BUILTINS

    built_in_names = {id(adapter): name for name, adapter in _BUILTINS.items()}
    pins = {}
    for pointer, pin in types.pins.items():
        pointer = str.__str__(pointer)
        try:
            adapter = types.resolve(str.__str__(pin)) if isinstance(pin, str) else pin
            pins[pointer] = _BUILTINS[built_in_names[id(adapter)]]
        except (KeyError, TypeError, ValueError) as exc:
            raise TypeError(
                f"custom scalar pin {pointer!r} cannot contribute to a deterministic "
                "configuration digest"
            ) from exc
    mode = cast("Literal['lexical', 'native', 'infer']", str.__str__(types.mode))
    policy = type(types)(mode, pins)
    names: dict[str, _JsonValue] = {
        pointer: built_in_names[id(adapter)] for pointer, adapter in policy.pins.items()
    }
    return policy, {"mode": policy.mode, "pins": names}


def _canonical_limits(limits: JsonLimits) -> JsonLimits:
    """Rebuild limits from exact integers so the executed object is the hashed one."""
    values = {}
    for option in fields(limits):
        value = getattr(limits, option.name)
        values[option.name] = None if value is None else int.__int__(value)
    return type(limits)(**values)


@dataclass(frozen=True, slots=True, init=False)
class JsonTextImporter:
    """Parse a selected XDM atomic value or text node as native JSON.

    The result keeps the parsed :class:`~pyxsd.schemaless.JsonDocument` and its
    XDM conversion, with provenance that points back to the selected document.
    Explicit scalar pins must name built-in types so the configuration has a
    deterministic digest. Unsupported options or custom scalar pins raise
    :exc:`TypeError`.
    """

    _limits: _OptionalJsonLimits
    _types: _OptionalTypePolicy
    _extensions: object
    config_digest: str | None
    adapter_id: ClassVar[str] = "pyxsd.json-text"

    def __init__(
        self,
        *,
        limits: _OptionalJsonLimits = None,
        types: _OptionalTypePolicy = None,
        extensions: object = None,
        extension_policy: object = None,
    ) -> None:
        _check_loaded_option(limits, "limits", "pyxsd.schemaless", "JsonLimits")
        _check_loaded_option(types, "types", "pyxsd.schemaless", "TypePolicy")
        frozen = None
        extension_digest = None
        if extensions is not None or extension_policy is not None:
            from pyxsd.pipeline.adapters import (
                _extension_choice_digest,
                _freeze_extension_builder,
            )

            frozen = _freeze_extension_builder(extensions, extension_policy)
            extension_digest = _extension_choice_digest(frozen)
        if limits is not None:
            limits = _canonical_limits(limits)
        policy_config = None
        if types is not None:
            types, policy_config = _canonical_type_policy(types)
        digest = None
        if limits is not None or types is not None or frozen is not None:
            payload: dict[str, object] = {
                "limits": None if limits is None else asdict(limits),
                "types": policy_config,
            }
            if frozen is not None:
                payload["extensions"] = extension_digest
            digest = _json_config_digest(cast("_JsonValue", payload))
        object.__setattr__(self, "_limits", limits)
        object.__setattr__(self, "_types", types)
        object.__setattr__(self, "_extensions", frozen)
        object.__setattr__(self, "config_digest", digest)

    def import_occurrence(
        self, occurrence: _pipeline.Occurrence, context: _pipeline.AdapterContext
    ) -> _pipeline.ImportOutcome:
        """Import one selection, keeping the engine's native document unchanged.

        :raises TypeError: If the arguments do not have their exact declared types.
        :raises ~pyxsd.pipeline.errors.AdapterExecutionError: If the item is neither atomic nor a text node.
        :raises ~pyxsd.schemaless.JsonParseError: If the text is not strict JSON.
        """
        from pyxsd.pipeline.adapters import AdapterContext, ImportOutcome
        from pyxsd.pipeline.documents import Occurrence, PipelineDocument

        if type(occurrence) is not Occurrence:
            raise TypeError("occurrence must be an Occurrence")
        if type(context) is not AdapterContext:
            raise TypeError("context must be an AdapterContext")

        from pyxsd.schemaless import from_json
        from pyxsd.xdm import XdmAtomic
        from pyxsd.xdm.nodes import NodeKind, XdmNode

        item = occurrence.item
        if not isinstance(item, XdmAtomic) and not (
            isinstance(item, XdmNode) and item.kind is NodeKind.TEXT
        ):
            kind = (
                item.kind.value
                if isinstance(item, XdmNode)
                else type(item).__name__.removeprefix("Xdm").lower()
            )
            raise AdapterExecutionError(
                f"action {context.action_id!r} requires an atomic value or text node; got {kind}",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        if self._extensions is not None:
            native = from_json(
                item.string_value,
                limits=self._limits,
                types=self._types,
                extensions=cast(Any, self._extensions),
            )
        else:
            native = from_json(item.string_value, limits=self._limits, types=self._types)
        provenance = DocumentProvenance(
            occurrence.origin.source, (occurrence.origin,), action_id=context.action_id
        )
        document = PipelineDocument(native.to_xdm(), _JSON_FORMAT, provenance=provenance)
        return ImportOutcome(document, native=native)


def _snapshot_schema(value: object) -> _JsonValue:
    """Copy the schema as exact JSON values for hashing and evaluation.

    Mappings become dictionaries with plain string keys and sequences become
    lists, preserving object member order. Booleans, integers, finite floats,
    decimals, strings, and ``None`` are stored as their exact base types, so a
    subclass cannot change either the configuration digest or the value the
    engine executes.
    """
    if isinstance(value, Mapping):
        members: dict[str, _JsonValue] = {}
        for key, child in value.items():
            if not isinstance(key, str):
                raise TypeError("schema object keys must be strings")
            members[str.__str__(key)] = _snapshot_schema(child)
        return members
    if isinstance(value, (list, tuple)):
        return [_snapshot_schema(child) for child in value]
    if isinstance(value, str):
        return str.__str__(value)
    if value is None or type(value) is bool:
        return value
    if isinstance(value, int):
        return int.__int__(value)
    if isinstance(value, float):
        number = float.__float__(value)
        if not math.isfinite(number):
            raise TypeError("schema must contain only finite JSON numbers")
        return number
    if isinstance(value, Decimal):
        decimal_number = Decimal(value)
        if not decimal_number.is_finite():
            raise TypeError("schema must contain only finite JSON numbers")
        return decimal_number
    raise TypeError("schema must contain only JSON values")


@dataclass(frozen=True, slots=True, init=False)
class JsonSchemaValidator:
    """Validate imported JSON against a Draft 2020-12 JSON Schema.

    The schema may be a boolean, mapping, or strict JSON text. The constructor
    checks argument types and takes a configuration snapshot; schema evaluation
    waits until :meth:`validate`. External references require a supplied local
    registry or an authorizing resource policy.
    """

    _schema: _JsonSchema
    _base_uri: str | None
    _reference_registry: _StoredRegistry
    _format_assertion: bool
    _format_typing: bool
    _extensions: object
    config_digest: str
    adapter_id: ClassVar[str] = "pyxsd.json-schema"

    def __init__(
        self,
        schema: _JsonSchema,
        *,
        base_uri: str | None = None,
        reference_registry: Registry[Any] | None = None,
        format_assertion: bool = False,
        format_typing: bool = False,
        extensions: object = None,
        extension_policy: object = None,
    ) -> None:
        if not isinstance(schema, (bool, Mapping, str)):
            raise TypeError("schema must be a boolean, mapping, or JSON text")
        if base_uri is not None:
            if not isinstance(base_uri, str):
                raise TypeError("base_uri must be a string or None")
            base_uri = str.__str__(base_uri)
        _check_loaded_option(reference_registry, "reference_registry", "referencing", "Registry")
        if type(format_assertion) is not bool:
            raise TypeError("format_assertion must be a bool")
        if type(format_typing) is not bool:
            raise TypeError("format_typing must be a bool")
        frozen = None
        extension_digest = None
        if extensions is not None or extension_policy is not None:
            from pyxsd.pipeline.adapters import (
                _extension_choice_digest,
                _freeze_extension_builder,
            )

            frozen = _freeze_extension_builder(extensions, extension_policy)
            extension_digest = _extension_choice_digest(frozen)
        registry_keys: list[_JsonValue] = []
        if reference_registry is not None:
            registry_keys.extend(sorted(reference_registry))
        try:
            snapshot = _snapshot_schema(schema)
            config: dict[str, object] = {
                "schema": snapshot,
                "base_uri": base_uri,
                "reference_registry": registry_keys,
                "format_assertion": format_assertion,
                "format_typing": format_typing,
            }
            if frozen is not None:
                config["extensions"] = extension_digest
            digest = _json_config_digest(cast("_JsonValue", config))
        except RecursionError as exc:
            raise TypeError(
                "schema must be finite JSON data within the host recursion limit"
            ) from exc
        object.__setattr__(self, "_schema", snapshot)
        object.__setattr__(self, "_base_uri", base_uri)
        object.__setattr__(self, "_reference_registry", reference_registry)
        object.__setattr__(self, "_format_assertion", format_assertion)
        object.__setattr__(self, "_format_typing", format_typing)
        object.__setattr__(self, "_extensions", frozen)
        object.__setattr__(self, "config_digest", digest)

    def validate(
        self, input: _pipeline.AdapterInput, context: _pipeline.AdapterContext
    ) -> _pipeline.ValidationOutcome:
        """Assess the native JSON and report pointers alongside the XML location.

        Instance errors produce an invalid outcome. An invalid schema or a
        policy denial raises the engine's exception.

        :raises ~pyxsd.pipeline.errors.AdapterExecutionError: If the input lacks an imported
            JSON occurrence with its document.
        :raises ~pyxsd.pipeline.errors.CapabilityUnavailable: If the JSON Schema extra is missing.
        """
        from pyxsd.pipeline.adapters import (
            ImportedOccurrence,
            ValidationIssue,
            ValidationLocation,
            ValidationOutcome,
            ValidationReport,
        )

        _check_call(input, context)

        from pyxsd.resource_policy import ResourcePolicyError
        from pyxsd.schemaless import JsonDocument, JsonSchemaError, from_data

        occurrence = input.occurrence
        if (
            type(occurrence) is not ImportedOccurrence
            or input.document is not occurrence.document
            or not isinstance(occurrence.native, JsonDocument)
        ):
            raise AdapterExecutionError(
                f"action {context.action_id!r} requires the document and an ImportedOccurrence "
                "carrying native JSON",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        options: dict[str, Any] = {
            "json_schema": self._schema,
            "base_uri": self._base_uri,
            "reference_registry": self._reference_registry,
            "resource_policy": context.resource_policy,
            "format_assertion": self._format_assertion,
            "format_typing": self._format_typing,
        }
        if self._extensions is not None:
            options["extensions"] = self._extensions
        try:
            validated = from_data(occurrence.native.to_data(), **options)
        except JsonSchemaError as error:
            cause = error.__cause__
            if isinstance(cause, ResourcePolicyError):
                raise cause from cause.__cause__
            message = str(error)
            if isinstance(cause, ImportError) and message == _JSON_SCHEMA_EXTRA:
                capabilities = ("json-schema",)
                raise CapabilityUnavailable(
                    "json-schema-extra",
                    message,
                    capabilities=capabilities,
                    adapter_id=self.adapter_id,
                    remediation=Remediation(
                        message, adapter_id=self.adapter_id, capabilities=capabilities
                    ),
                ) from error
            raise
        node_id = None if occurrence.node_id is None else str(occurrence.node_id)
        return ValidationOutcome(
            _validity(validated.is_valid),
            ValidationReport(
                ValidationIssue(
                    "json-schema-invalid",
                    issue.message,
                    location=ValidationLocation(
                        node_id,
                        occurrence.path,
                        cast("DataLocation", issue.location).pointer,
                        native=issue,
                    ),
                    native=issue,
                )
                for issue in validated.report.errors
            ),
            native_report=validated.report,
            native_document=validated,
            occurrence=occurrence,
            validation=validated.validation,
        )
