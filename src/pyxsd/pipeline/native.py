"""Native XML validation and binding over existing XDM snapshots."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, cast

from pyxsd.exceptions import ValidationError
from pyxsd.pipeline.adapters import (
    AdapterContext,
    AdapterInput,
    BindingView,
    ValidationIssue,
    ValidationLocation,
    ValidationOutcome,
    ValidationReport,
)
from pyxsd.pipeline.errors import AdapterExecutionError
from pyxsd.pipeline.values import Validity

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from pyxsd.document import Document
    from pyxsd.locations import PathStep
    from pyxsd.relaxng import RelaxNGSchema
    from pyxsd.schema import Schema
    from pyxsd.schematron import SchematronSchema
    from pyxsd.validation import ValidationIssue as NativeIssue
    from pyxsd.xdm.nodes import XdmDocument, XdmNode

    _GrammarSchema = Schema | RelaxNGSchema

__all__ = [
    "RelaxNgBinding",
    "RelaxNgValidator",
    "SchematronValidator",
    "XsdBinding",
    "XsdValidator",
]

_OptionScalar = bool | int | float | str | None
_Option = _OptionScalar | tuple[_OptionScalar, ...]


def _check_call(input: AdapterInput, context: AdapterContext) -> None:
    if type(input) is not AdapterInput:
        raise TypeError("input must be an AdapterInput")
    if type(context) is not AdapterContext:
        raise TypeError("context must be an AdapterContext")


def _input_tree(input: AdapterInput, adapter_id: str) -> XdmNode:
    from pyxsd.xdm.nodes import NodeKind, XdmDocument

    try:
        tree = input.document.tree
        if not isinstance(tree, XdmDocument) and tree.kind is not NodeKind.ELEMENT:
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


def _convert_tree(input: AdapterInput, schema: _GrammarSchema, adapter_id: str) -> Element:
    from pyxsd.xdm.document import element_from_xdm
    from pyxsd.xdm.nodes import NodeKind, XdmDocument

    tree = _input_tree(input, adapter_id)
    root = tree
    if isinstance(tree, XdmDocument):
        elements = tuple(child for child in tree.children if child.kind is NodeKind.ELEMENT)
        if len(elements) != 1:
            raise AdapterExecutionError(
                f"input requires exactly one element child; found {len(elements)}",
                adapter_id=adapter_id,
                reason="shape",
            )
        (root,) = elements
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
) -> ValidationIssue:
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


def _grammar_report(document: Document, xdm: XdmDocument, code: str) -> ValidationReport:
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
    input: AdapterInput, context: AdapterContext, schema: _GrammarSchema, adapter_id: str, code: str
) -> ValidationOutcome:
    from pyxsd.pipeline.documents import ValidatedXdmView

    _check_call(input, context)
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
        ),
        binding=document.root,
        occurrence=input.occurrence,
    )


@dataclass(frozen=True, slots=True)
class XsdValidator:
    """Validate a whole XDM tree using a compiled :class:`~pyxsd.schema.Schema`.

    The schema is reused directly. The captured tree is independent of the
    input and the outcome retains the native document, report, and root
    binding. An input occurrence is retained as evidence without narrowing
    validation.
    """

    schema: Schema
    adapter_id: ClassVar[str] = "pyxsd.xsd"
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        from pyxsd.schema import Schema

        if not isinstance(self.schema, Schema):
            raise TypeError("schema must be a compiled Schema")

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        """Return the native assessment or raise a shape or conversion error.

        Native schema operation exceptions propagate unchanged.
        """
        return _validate_grammar(input, context, self.schema, self.adapter_id, "xsd-invalid")


@dataclass(frozen=True, slots=True)
class RelaxNgValidator:
    """Validate a whole XDM tree using a compiled RELAX NG schema.

    The schema is reused directly. The captured tree is independent of the
    input and the outcome retains the native document, report, and root
    binding. An input occurrence is retained as evidence without narrowing
    validation.
    """

    schema: RelaxNGSchema
    adapter_id: ClassVar[str] = "pyxsd.relaxng"
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        from pyxsd.relaxng import RelaxNGSchema

        if not isinstance(self.schema, RelaxNGSchema):
            raise TypeError("schema must be a compiled RelaxNGSchema")

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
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
    values must be ``None``, booleans, numbers, strings, or tuples of those
    scalars. The outcome retains the native report with its SVRL and JSON
    methods. It has no separately annotated view or native binding.
    """

    schema: SchematronSchema
    _options: tuple[tuple[str, _Option], ...] = field(repr=False)
    config_digest: str | None
    adapter_id: ClassVar[str] = "pyxsd.schematron"

    def __init__(self, schema: SchematronSchema, **options: object) -> None:
        from pyxsd.schematron import SchematronSchema

        if not isinstance(schema, SchematronSchema):
            raise TypeError("schema must be a compiled SchematronSchema")
        pairs = tuple(
            sorted((str.__str__(key), _option(key, value)) for key, value in options.items())
        )
        digest = None
        if pairs:
            payload = json.dumps(
                [(name, _option_identity(value)) for name, value in pairs],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            digest = hashlib.sha256(payload.encode("utf-8", errors="surrogatepass")).hexdigest()
        object.__setattr__(self, "schema", schema)
        object.__setattr__(self, "_options", pairs)
        object.__setattr__(self, "config_digest", digest)

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        """Run the native rules and project locations only within the supplied tree."""
        from pyxsd.schematron.model import _node_issue_location
        from pyxsd.schematron.svrl import _issue_message
        from pyxsd.xdm.nodes import XdmNode

        _check_call(input, context)
        tree = _input_tree(input, self.adapter_id)
        options: dict[str, Any] = dict(self._options)
        report = self.schema.validate(tree, **options)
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
        return ValidationOutcome(
            _validity(report.is_valid),
            ValidationReport(issues),
            native_report=report,
            occurrence=input.occurrence,
        )


def _bind_view(
    input: AdapterInput,
    context: AdapterContext,
    schema_type: type[_GrammarSchema],
    adapter_id: str,
) -> BindingView:
    _check_call(input, context)
    view = input.view
    if view is None or not isinstance(view.schema_pool, schema_type):
        raise AdapterExecutionError(
            f"a validated view from {schema_type.__name__} is required",
            adapter_id=adapter_id,
            reason="view",
        )
    schema = view.schema_pool
    schema.require_valid()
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
    )


@dataclass(frozen=True, slots=True)
class XsdBinding:
    """Expose an XSD root binding via the schema retained by a validated view."""

    adapter_id: ClassVar[str] = "pyxsd.xsd-binding"
    config_digest: ClassVar[None] = None

    def bind(self, input: AdapterInput, context: AdapterContext) -> BindingView:
        """Bind the source tree with the prior view's schema, without XDM capture.

        A partial root that the engine returns remains inspectable on an
        invalid result. An incompatible view or source shape raises
        :exc:`AdapterExecutionError`.
        """
        from pyxsd.schema import Schema

        return _bind_view(input, context, Schema, self.adapter_id)


@dataclass(frozen=True, slots=True)
class RelaxNgBinding:
    """Expose a RELAX NG root binding via the schema retained by a validated view."""

    adapter_id: ClassVar[str] = "pyxsd.relaxng-binding"
    config_digest: ClassVar[None] = None

    def bind(self, input: AdapterInput, context: AdapterContext) -> BindingView:
        """Bind the source tree with the prior view's schema, without XDM capture.

        A partial root that the engine returns remains inspectable on an
        invalid result. An incompatible view or source shape raises
        :exc:`AdapterExecutionError`. The native parse guard still applies.
        """
        from pyxsd.relaxng import RelaxNGSchema

        return _bind_view(input, context, RelaxNGSchema, self.adapter_id)
