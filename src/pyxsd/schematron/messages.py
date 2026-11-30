"""Native evaluation of Schematron messages, diagnostics, and properties.

A message is a compiled part tree.  This module evaluates that tree through the
validation's own :class:`~pyxsd.xslt.expression_host.XsltExpressionSession` at
the rule context node with the rule's variable scope.  Under XSLT 3.0, message
text compiled as a text value template evaluates through that same session, so
its expressions see the rule focus and variables. Literal text, expression
values, selected names, and authored markup become immutable
:class:`~pyxsd.schematron.model.MessagePart` values before any flattening, so
serializers never reparse text and no message content is invented.

Diagnostics and properties are reusable compiled messages.  Referencing checks
resolve them in their authored reference order, keep the source identifier and
metadata, and evaluate their expressions with the referencing rule's variables.

A 2025 ``visit-each`` item is an ordinary XDM item focus here.  Every message,
diagnostic, property, and metadata template evaluates at that item, so a node
item supplies its own name and path while an atomic item has no name: a
``sch:name`` with no path is then an operational message error rather than an
invented empty name.

An expression failure, a resource policy's refusal of a document a message
part loads, or an unusable selected item raises
:class:`MessageExpansionError`; the rule driver turns that into one
:class:`~pyxsd.schematron.errors.SchematronEvaluationError` carrying the
offending part's schema occurrence.
"""

from __future__ import annotations

from collections.abc import Mapping

from pyxsd.locations import IssueLocation
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.schematron.ir import (
    CompiledDiagnostic,
    CompiledMarkup,
    CompiledMessagePart,
    CompiledMetadata,
    CompiledName,
    CompiledProperty,
    CompiledSchema,
    CompiledTemplateText,
    CompiledText,
    CompiledValueOf,
)
from pyxsd.schematron.model import (
    DiagnosticMessage,
    MessagePart,
    PropertyMessage,
    SchematronMessage,
)
from pyxsd.xdm.nodes import NodeKind, XdmNode
from pyxsd.xdm.values import XdmItem, XdmSequence
from pyxsd.xslt.errors import XsltError
from pyxsd.xslt.expression_host import (
    HostedExpression,
    LanguageVersion,
    XsltExpressionSession,
)

__all__ = [
    "MessageExpansionError",
    "evaluate_message",
    "evaluate_metadata",
    "resolve_diagnostics",
    "resolve_properties",
]


class MessageExpansionError(Exception):
    """One message expression or selected item could not become a part.

    ``origin`` is the compiled message part's schema occurrence.
    ``cause`` preserves the original XSLT/XPath error, or is ``None`` when the
    selected value itself was unusable.
    """

    def __init__(
        self,
        message: str,
        *,
        origin: IssueLocation | None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.origin = origin
        self.cause = cause


def evaluate_message(
    parts: tuple[CompiledMessagePart, ...],
    *,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
    version: LanguageVersion,
) -> SchematronMessage:
    """Evaluate one compiled message at *context* with *variables*."""
    return SchematronMessage(
        parts=_evaluate_parts(
            parts,
            session=session,
            context=context,
            variables=variables,
            version=version,
        )
    )


def evaluate_metadata(
    value: CompiledMetadata | None,
    *,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
    origin: IssueLocation | None,
) -> str | None:
    """Resolve one dynamic ``flag``, ``role``, or ``severity`` value.

    A literal returns unchanged; every dynamic form was compiled as one
    hosted attribute value template, including an authored exact ``$name``
    reference, so variable sequences, arrays, nodes, and errors follow one
    XSLT conversion path.  A failure raises :class:`MessageExpansionError`
    with the owning declaration's occurrence.
    """
    if value is None:
        return None
    if value.literal is not None:
        return value.literal
    template = value.template
    assert template is not None
    try:
        return session.evaluate_template(template, context=context, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
        raise MessageExpansionError(str(error), origin=origin, cause=error) from error


def resolve_diagnostics(
    schema: CompiledSchema,
    identifiers: tuple[str, ...],
    *,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
) -> tuple[DiagnosticMessage, ...]:
    """Resolve *identifiers* in authored order against *schema*'s definitions."""
    return tuple(
        _diagnostic(
            schema.diagnostics[identifier],
            session=session,
            context=context,
            variables=variables,
            version=schema.xslt_version,
        )
        for identifier in identifiers
    )


def resolve_properties(
    schema: CompiledSchema,
    identifiers: tuple[str, ...],
    *,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
) -> tuple[PropertyMessage, ...]:
    """Resolve *identifiers* in authored order against *schema*'s definitions."""
    return tuple(
        _property(
            schema.properties[identifier],
            session=session,
            context=context,
            variables=variables,
            version=schema.xslt_version,
        )
        for identifier in identifiers
    )


def _diagnostic(
    diagnostic: CompiledDiagnostic,
    *,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
    version: LanguageVersion,
) -> DiagnosticMessage:
    """Evaluate one reusable diagnostic in the referencing rule's scope."""
    return DiagnosticMessage(
        id=diagnostic.id,
        message=evaluate_message(
            diagnostic.message,
            session=session,
            context=context,
            variables=variables,
            version=version,
        ),
        origin=diagnostic.origin,
        language=diagnostic.language,
        role=evaluate_metadata(
            diagnostic.role,
            session=session,
            context=context,
            variables=variables,
            origin=diagnostic.origin,
        ),
    )


def _property(
    property_value: CompiledProperty,
    *,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
    version: LanguageVersion,
) -> PropertyMessage:
    """Evaluate one reusable property in the referencing rule's scope."""
    return PropertyMessage(
        id=property_value.id,
        message=evaluate_message(
            property_value.message,
            session=session,
            context=context,
            variables=variables,
            version=version,
        ),
        origin=property_value.origin,
        language=property_value.language,
        role=evaluate_metadata(
            property_value.role,
            session=session,
            context=context,
            variables=variables,
            origin=property_value.origin,
        ),
        scheme=property_value.scheme,
    )


def _evaluate_parts(
    parts: tuple[CompiledMessagePart, ...],
    *,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
    version: LanguageVersion,
) -> tuple[MessagePart, ...]:
    """Evaluate each compiled part in document order."""
    return tuple(
        _evaluate_part(
            part,
            session=session,
            context=context,
            variables=variables,
            version=version,
        )
        for part in parts
    )


def _evaluate_part(
    part: CompiledMessagePart,
    *,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
    version: LanguageVersion,
) -> MessagePart:
    """Evaluate one compiled part into its native immutable value."""
    if isinstance(part, CompiledText):
        return MessagePart(text=part.text)
    if isinstance(part, CompiledTemplateText):
        try:
            text = session.evaluate_template(part.template, context=context, variables=variables)
        except (XsltError, ResourcePolicyError) as error:
            raise MessageExpansionError(str(error), origin=part.origin, cause=error) from error
        return MessagePart(text=text)
    if isinstance(part, CompiledValueOf):
        sequence = _evaluate(part.select, part.origin, session, context, variables)
        nodes = tuple(item for item in sequence if isinstance(item, XdmNode))
        return MessagePart(
            text=_flatten_value(sequence, version, origin=part.origin),
            nodes=nodes,
        )
    if isinstance(part, CompiledName):
        return _evaluate_name(part, session, context, variables)
    return _evaluate_markup(part, session, context, variables, version)


def _evaluate_name(
    part: CompiledName,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
) -> MessagePart:
    """Evaluate a ``name`` part, naming the first selected node.

    A path evaluates under the current focus and must select nodes.  Without a
    path the part names the context item, which must therefore be a node: an
    atomic ``visit-each`` item has no name and is an operational message error
    rather than an invented empty name.
    """
    if part.path is None:
        if not isinstance(context, XdmNode):
            raise MessageExpansionError(
                "a name element requires a node context", origin=part.origin
            )
        return MessagePart(text=_node_name(context), nodes=(context,))
    sequence = _evaluate(part.path, part.origin, session, context, variables)
    nodes: list[XdmNode] = []
    for item in sequence:
        if not isinstance(item, XdmNode):
            raise MessageExpansionError("a name path must select nodes", origin=part.origin)
        nodes.append(item)
    text = "" if not nodes else _node_name(nodes[0])
    return MessagePart(text=text, nodes=tuple(nodes))


def _evaluate_markup(
    part: CompiledMarkup,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
    version: LanguageVersion,
) -> MessagePart:
    """Evaluate one markup element and retain its authored shape."""
    children = _evaluate_parts(
        part.children,
        session=session,
        context=context,
        variables=variables,
        version=version,
    )
    return MessagePart(
        text="".join(child.text for child in children),
        name=part.name,
        attributes=part.attributes,
        children=children,
    )


def _evaluate(
    expression: HostedExpression,
    origin: IssueLocation | None,
    session: XsltExpressionSession,
    context: XdmItem,
    variables: Mapping[str, XdmSequence],
) -> XdmSequence:
    """Evaluate one hosted expression, preserving failure provenance.

    A resource policy's refusal of a document the expression loads is kept as
    the cause like an XSLT failure, so the part's occurrence still reaches the
    operational error the driver raises.
    """
    try:
        return session.evaluate(expression, context=context, variables=variables)
    except (XsltError, ResourcePolicyError) as error:
        raise MessageExpansionError(str(error), origin=origin, cause=error) from error


def _flatten_value(
    sequence: XdmSequence, version: LanguageVersion, *, origin: IssueLocation | None
) -> str:
    """Flatten a ``value-of`` selection under the schema's XSLT version.

    XSLT 1.0 inserts the first item's string value; later versions insert
    every item's string value separated by one space.
    """
    values = [_string_value(item, origin) for item in sequence]
    if not values:
        return ""
    if version == "1.0":
        return values[0]
    return " ".join(values)


def _string_value(item: XdmItem, origin: IssueLocation | None) -> str:
    """Return one selected item's string value, or fail as a message error."""
    value = getattr(item, "string_value", None)
    if not isinstance(value, str):
        raise MessageExpansionError("a message value has no string value", origin=origin)
    return value


def _node_name(node: XdmNode) -> str:
    """Return the lexical name ``name`` reports for one XDM node."""
    if node.kind in (NodeKind.ELEMENT, NodeKind.ATTRIBUTE):
        local = node.local_name or ""
        return f"{node.prefix}:{local}" if node.prefix else local
    if node.kind is NodeKind.PROCESSING_INSTRUCTION:
        return node.target or ""
    return ""
