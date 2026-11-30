"""Public facade for standalone ISO Schematron compilation and validation.

One :class:`SchematronSchema` holds the immutable compiled schema produced by
the source-load, resource-closure, abstract-expansion, and compilation stages.
It may be shared: every :meth:`SchematronSchema.validate` call opens its own
expression session, variables, document registry, and execution budget, so no
per-instance state or parser posture crosses validations.

Top-level ``sch:param`` declarations are immutable compiled definitions with
query-fragment defaults, and :meth:`SchematronSchema.validate` accepts
session-local ``parameters`` overrides for them. Top-level library
``xsl:param`` declarations use the separate ``stylesheet_parameters`` channel
because the two namespaces can collide. Typed ``sch:let/@as`` variables,
dynamic check metadata, and XSLT 3.0 message text value templates evaluate
through the same per-validation session.

Raw schema and instance sources are admitted once through the supplied
:class:`~pyxsd.resource_policy.ResourcePolicy` or XML parser policy. An
already-built XDM document or node is used unchanged, and a captured common
:class:`~pyxsd.document.Document` contributes exactly its coherent
:meth:`~pyxsd.document.Document.to_xdm` tree. A document without a capture, or
with a replaced root or edited bound tree, raises
:class:`~pyxsd.xdm.errors.XdmInputError`; its raw source is never reparsed.

A compile-time resource policy authorizes schema includes, external extends,
and imported XSLT declarations. The whole closure compiles inside the policy's
per-compilation scope, and every dependency read names its containing resource
as the base, so no dependency is ever authorized as a fresh root. It is not
validation authority: a validation without an explicit ``resource_policy``
reads only local files, so callers grant instance and subordinate-document
access per validation.
"""

from __future__ import annotations

import io
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard
from xml.etree import ElementTree as ET

from pyxsd.exceptions import PyXSDError
from pyxsd.namespaces import NamespaceContext
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    is_root_read_source,
    policy_compilation,
    read_resource,
    reject_parser_override,
    source_identifier,
)
from pyxsd.resource_refs import (
    MEMORY_SOURCE,
    classify_resource,
    require_local_reference,
    resolve_reference,
)
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import CompiledSchema
from pyxsd.schematron.limits import (
    SchematronBudgetCounter,
    SchematronCompileLimits,
    SchematronValidationLimits,
)
from pyxsd.schematron.model import SchematronReport
from pyxsd.schematron.resources import (
    ResourceSource,
    _require_validation_root,
    load_schema_source,
    resolve_resources,
)
from pyxsd.schematron.runtime import validate_xdm
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

if TYPE_CHECKING:
    from pyxsd.document import Document

__all__ = ["SchematronSchema", "compile"]

#: A raw schema or instance input: a path-like, bytes-like, or readable stream.
SchematronSource = ResourceSource | bytes | bytearray | memoryview

#: The raw input kinds a caller may supply without a resource policy.
_RAW_INPUTS = (str, os.PathLike, bytes, bytearray, memoryview)


class SchematronSchema:
    """One immutable compiled Schematron schema, safe to share.

    Construct one with :meth:`compile` or the module-level
    :func:`~pyxsd.schematron.compile`. The object stores no per-instance
    resources or budgets; a validation receives fresh state.
    """

    __slots__ = ("_compiled",)

    def __init__(self, compiled: CompiledSchema) -> None:
        if not isinstance(compiled, CompiledSchema):
            raise TypeError("compiled must be a CompiledSchema")
        self._compiled = compiled

    @classmethod
    def compile(
        cls,
        source: SchematronSource,
        *,
        query_binding: str | None = None,
        resource_policy: ResourcePolicy | None = None,
        xml_policy: XmlParserPolicy | None = None,
        xml_limits: XmlLimits | None = None,
        limits: SchematronCompileLimits | None = None,
    ) -> SchematronSchema:
        """Load, resolve, expand, and compile one Schematron schema.

        ``source`` is a local path, bytes-like object, or readable text/binary
        stream. A remote reference requires an authorizing ``resource_policy``;
        without one it is a policy denial rather than a filesystem path.

        ``resource_policy`` owns reading and parsing the schema and every
        include, external extends, and XSLT module it names. The whole
        closure compiles inside the policy's per-compilation scope, the same
        scope :func:`pyxsd.compile` enters, so a policy that distinguishes a
        root from a dependency authorizes none of those reads as a fresh root
        and accounts every one against the same closure budgets.
        ``xml_policy`` and ``xml_limits`` configure parsing only when no
        resource policy is supplied; combining them is rejected before any
        input is read. They govern the root and every dependency parsed
        without a policy, so a bound the root satisfies also bounds each
        include and external extends.

        ``query_binding`` overrides the authored ``@queryBinding``. ``limits``
        bounds resource closure, expansion, and expression compilation. Each
        field is one compile-stage budget: ``max_expanded_elements`` counts the
        elements that includes, external extends, and abstract expansion
        produce together, so a value every stage fits alone can still be
        exhausted by their sum.
        Compile failures raise :class:`~pyxsd.schematron.errors.SchematronError`
        subclasses with the responsible source occurrence where one exists.
        """
        if not _is_raw_input(source):
            raise TypeError("source must be a path, bytes, or stream")
        admitted: ResourceSource
        if isinstance(source, (bytes, bytearray, memoryview)):
            admitted = io.BytesIO(bytes(source))
        else:
            admitted = source
        with policy_compilation(resource_policy, root_read=is_root_read_source(source)):
            loaded = load_schema_source(
                admitted,
                resource_policy=resource_policy,
                xml_policy=xml_policy,
                xml_limits=xml_limits,
            )
            # A library is a source of definitions, never a validation schema.
            # Reject it before resolving includes or expanding anything, so a
            # source that can never validate reads no dependency.
            _require_validation_root(loaded.root)
            # One compile-stage counter charges every stage, so no budget
            # restarts between resource closure, expansion, and compilation.
            counter = SchematronBudgetCounter("compile", limits)
            resolved = resolve_resources(
                loaded,
                resource_policy=resource_policy,
                counter=counter,
                xml_policy=xml_policy,
                xml_limits=xml_limits,
            )
            expanded = expand_abstract(resolved, counter=counter)
            compiled = compile_expanded(
                expanded,
                query_binding=query_binding,
                resource_policy=resource_policy,
                counter=counter,
            )
        return cls(compiled)

    def validate(
        self,
        instance: SchematronSource | XdmDocument | XdmNode | Document,
        *,
        phase: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        stylesheet_parameters: Mapping[str, Any] | None = None,
        resource_policy: ResourcePolicy | None = None,
        xml_policy: XmlParserPolicy | None = None,
        xml_limits: XmlLimits | None = None,
        limits: SchematronValidationLimits | None = None,
    ) -> SchematronReport:
        """Validate one instance against this compiled schema.

        ``instance`` is a raw local path, bytes-like object, or readable
        stream, an XDM document or subtree, or a captured common ``Document``.
        Raw input is read once and those admitted bytes are parsed separately
        by the source index and the XDM builder, plus the supplied policy's
        parser when one is present; every view describes the same revision.
        XDM input passes through unchanged; a common document contributes its
        coherent ``to_xdm()`` tree and is never reparsed. Parser options are
        rejected for already-parsed input.

        ``phase`` selects the active patterns. ``None`` and ``#DEFAULT`` use
        the schema's ``defaultPhase`` when declared and otherwise activate
        every pattern; ``#ALL`` activates every pattern without phase variables
        or a phase ``@from``; ``#ANY`` evaluates only declared 2025
        ``phase/@when`` conditions in document order and selects the first true
        phase, or activates every pattern when none match. Any other value
        names a declared phase and ignores that phase's ``@when``. A selected
        named or default phase may bound the original document's candidate
        roots with ``@from``, intersected with any supplied validation subtree;
        subordinate ``pattern/@documents`` documents stay unrestricted. An
        unknown name raises
        :class:`~pyxsd.schematron.errors.SchematronEvaluationError` with
        ``stage="phase"``.

        ``parameters`` supplies values for the compiled schema's top-level
        ``sch:param`` declarations. pyxsd implements the standard's optional
        user-supplied value this way: a key must name a declared parameter and
        a value is a primitive, XDM item, or sequence, converted through the
        host's XDM machinery. An undeclared name, an unsupported Python value,
        or a failed conversion raises
        :class:`~pyxsd.schematron.errors.SchematronEvaluationError` with
        ``stage="parameters"``. Overrides are session-local and never mutate
        the compiled schema; omitted parameters keep their evaluated defaults.

        ``stylesheet_parameters`` supplies values for the schema's top-level
        library ``xsl:param`` declarations, a separate channel from
        ``parameters`` because a schema parameter and an ``xsl:param`` can
        share a lexical name. Keys are the host's Clark-name, EQName, or
        lexical-QName parameter names; values pass through the host's XDM
        conversion and each declaration's ``@as`` type. An undeclared or
        static name, a duplicate expanded name, a failed conversion, or a
        missing required parameter (including an XSLT 3.0 typed parameter with
        no default) raises
        :class:`~pyxsd.schematron.errors.SchematronEvaluationError` with
        ``stage="parameters"``. Omitted defaulted parameters keep their
        declared default, and XSLT 2.0 does not apply the XSLT 3.0
        implicit-mandatory rule. Bindings are session-local.

        ``resource_policy`` authorizes raw instances and every subordinate
        ``document()``/``doc()``/``pattern/@documents`` read. Compilation
        authority is never reused, so ``None`` reaches only local files.
        ``limits`` bounds retained outcomes and shared execution work; an
        exhausted limit raises
        :class:`~pyxsd.schematron.errors.SchematronLimitError` and never
        returns a partial report.
        """
        return validate_xdm(
            self._compiled,
            _instance_xdm(instance, resource_policy, xml_policy, xml_limits),
            phase=phase,
            parameters=parameters,
            stylesheet_parameters=stylesheet_parameters,
            resource_policy=resource_policy,
            limits=limits,
        )


def compile(
    source: SchematronSource,
    *,
    query_binding: str | None = None,
    resource_policy: ResourcePolicy | None = None,
    xml_policy: XmlParserPolicy | None = None,
    xml_limits: XmlLimits | None = None,
    limits: SchematronCompileLimits | None = None,
) -> SchematronSchema:
    """Compile one Schematron schema; shorthand for ``SchematronSchema.compile``.

    Every argument has the same meaning as on the class method. The result is
    immutable and may serve concurrent validations of distinct documents.
    """
    return SchematronSchema.compile(
        source,
        query_binding=query_binding,
        resource_policy=resource_policy,
        xml_policy=xml_policy,
        xml_limits=xml_limits,
        limits=limits,
    )


def _instance_xdm(
    instance: SchematronSource | XdmDocument | XdmNode | Document,
    resource_policy: ResourcePolicy | None,
    xml_policy: XmlParserPolicy | None,
    xml_limits: XmlLimits | None,
) -> XdmDocument | XdmNode:
    """Return the XDM tree one validation describes, without reparsing XDM."""
    reject_parser_override(resource_policy, xml_policy, xml_limits)
    if isinstance(instance, XdmNode):
        _reject_parser_options(xml_policy, xml_limits)
        return instance
    if _is_document(instance):
        _reject_parser_options(xml_policy, xml_limits)
        return instance.to_xdm()
    if not _is_raw_input(instance):
        raise TypeError("instance must be a path, bytes, stream, XdmDocument, XdmNode, or Document")
    return _parse_instance(instance, resource_policy, xml_policy, xml_limits)


def _is_document(value: object) -> TypeGuard[Document]:
    """Whether *value* is a common captured document of any schema family."""
    from pyxsd.document import Document

    return isinstance(value, Document)


def _reject_parser_options(
    xml_policy: XmlParserPolicy | None, xml_limits: XmlLimits | None
) -> None:
    """Refuse parser options when the supplied input is already parsed."""
    if xml_policy is not None or xml_limits is not None:
        raise ValueError(
            "xml_policy and xml_limits configure raw instance parsing; "
            "a supplied XDM document or common Document is already parsed"
        )


def _is_raw_input(value: object) -> TypeGuard[SchematronSource]:
    """Whether *value* is a path-like, bytes-like, or readable stream input."""
    return isinstance(value, _RAW_INPUTS) or callable(getattr(value, "read", None))


def _parse_instance(
    source: SchematronSource,
    resource_policy: ResourcePolicy | None,
    xml_policy: XmlParserPolicy | None,
    xml_limits: XmlLimits | None,
) -> XdmDocument:
    """Admit one raw instance and parse exactly those bytes into XDM."""
    data = _instance_data(source, resource_policy)
    if resource_policy is not None:
        _check_policy_parse(data, resource_policy)
    index = SourceIndex(data.source_id, data.content, policy=xml_policy, limits=xml_limits)
    document_uri = _document_uri(data.source_id)
    return XdmDocument.parse(
        data.content,
        source_index=index,
        source_name=data.source_id,
        document_uri=document_uri,
        base_uri=document_uri,
    )


def _check_policy_parse(data: ResourceData, resource_policy: ResourcePolicy) -> None:
    """Let the trusted policy parse the admitted instance bytes.

    Its returned tree is not used: native validation needs the source-complete
    XDM tree built from the same bytes. The call applies the policy's own
    declaration posture, exactly as schema admission does.
    """
    try:
        resource_policy.parse(data, NamespaceContext())
    except ET.ParseError as exc:
        raise PyXSDError(
            f"{data.source_id}: the Schematron instance is not well-formed XML: {exc}"
        ) from exc


def _instance_data(
    source: SchematronSource, resource_policy: ResourcePolicy | None
) -> ResourceData:
    """Read one raw instance once through its authorized path."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        return ResourceData(MEMORY_SOURCE, bytes(source))
    if resource_policy is not None:
        return read_resource(source, resource_policy, purpose="instance")
    if isinstance(source, (str, os.PathLike)):
        requested = os.fspath(source)
        local = require_local_reference(resolve_reference(requested, base=None), purpose="instance")
        try:
            content = Path(local).read_bytes()
        except OSError as exc:
            raise PyXSDError(f"the Schematron instance could not be opened: {exc}") from exc
        return ResourceData(requested, content)
    name = source_identifier(source)
    payload = source.read()
    return ResourceData(
        name if name is not None else MEMORY_SOURCE,
        payload.encode("utf-8") if isinstance(payload, str) else payload,
    )


def _document_uri(source_id: str) -> str | None:
    """The document URI implied by one canonical source name, when it has one."""
    if source_id.startswith("<"):
        return None
    if classify_resource(source_id).kind == "remote":
        return source_id
    return Path(source_id).resolve().as_uri()
