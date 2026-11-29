"""Authorized Schematron source loading and the initial source model.

A load admits exactly one source.  A supplied
:class:`~pyxsd.resource_policy.ResourcePolicy` owns the read and a validating
parse; without one, a local path or caller-supplied stream is read directly and
:class:`~pyxsd.xml_policy.XmlParserPolicy` and
:class:`~pyxsd.xml_policy.XmlLimits` govern parsing.  The admitted bytes feed
one :class:`~pyxsd.source_spans.SourceIndex` and one XDM document, so
well-formedness, structural budgets, and the source model all describe the same
revision.

Only a ``schema`` root in the ISO Schematron namespace is accepted by this
core.  The 2025 ``library`` root is rejected explicitly; the later 2025 phase
enables it.  A malformed or unsupported source raises
:class:`~pyxsd.schematron.errors.SchematronCompileError`, never an instance
verdict.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import IO
from xml.etree import ElementTree as ET

from pyxsd.exceptions import PyXSDError
from pyxsd.namespaces import XML_NS, NamespaceContext
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    ResourcePolicyError,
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
from pyxsd.schematron.errors import SchematronCompileError
from pyxsd.schematron.ir import (
    LIBRARY_NAME,
    SCHEMA_NAME,
    SourceElement,
    SourceSchema,
)
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

__all__ = [
    "ResourceSource",
    "load_schema_source",
]

#: The source forms a Schematron load accepts.  An already-built Element is
#: deliberately rejected: it cannot carry policy parser evidence.
ResourceSource = str | os.PathLike[str] | IO[str] | IO[bytes]


def load_schema_source(
    source: ResourceSource,
    *,
    resource_policy: ResourcePolicy | None = None,
    xml_policy: XmlParserPolicy | None = None,
    xml_limits: XmlLimits | None = None,
) -> SourceSchema:
    """Admit one ISO Schematron schema and build its immutable source model.

    - ``source`` is a local path or a readable text/binary stream.  A remote
      reference requires an authorizing
      :class:`~pyxsd.resource_policy.ResourcePolicy`; without one it is a
      policy denial rather than a filesystem path.

    - ``resource_policy`` owns reading and parsing, including the source's
      canonical name.  Its parser is called once so its declaration posture
      applies; the returned tree is not used because the source model is built
      from the same admitted bytes.

    - ``xml_policy`` and ``xml_limits`` configure XML parsing only without a
      policy.  They cannot be combined with ``resource_policy``; that
      combination is rejected before any input is read, exactly as
      :meth:`pyxsd.relaxng.schema.RelaxNGSchema.compile` rejects it.

    The source must be well-formed XML whose root is a ``schema`` element in
    :data:`~pyxsd.schematron.ir.SCHEMATRON_NS`.  A malformed document, another
    root, and the reserved 2025 ``library`` root raise
    :class:`~pyxsd.schematron.errors.SchematronCompileError`.  A refused
    read, parser-policy denial, or structural XML budget raises
    :class:`~pyxsd.resource_policy.ResourcePolicyError`.
    """
    reject_parser_override(resource_policy, xml_policy, xml_limits)
    data = _admit(source, resource_policy)
    if resource_policy is not None:
        _check_policy_parse(data, resource_policy)
    index = _source_index(data, xml_policy, xml_limits)
    document_uri = _document_uri(data.source_id)
    document = XdmDocument.parse(
        data.content,
        source_index=index,
        source_name=data.source_id,
        document_uri=document_uri,
        base_uri=document_uri,
    )
    root = _require_schema_root(document)
    return SourceSchema(root=_wrap_element(root), resources=(document,))


def _admit(source: ResourceSource, policy: ResourcePolicy | None) -> ResourceData:
    """Read the source once through the authorized path."""
    if policy is not None:
        return read_resource(source, policy, purpose="schema")
    if isinstance(source, (str, os.PathLike)):
        requested = os.fspath(source)
        local = require_local_reference(resolve_reference(requested, base=None), purpose="schema")
        try:
            content = Path(local).read_bytes()
        except OSError as exc:
            raise SchematronCompileError(
                f"the Schematron schema could not be opened: {exc}"
            ) from exc
        return ResourceData(requested, content)
    name = source_identifier(source)
    payload = source.read()
    return ResourceData(
        name if name is not None else MEMORY_SOURCE,
        payload.encode("utf-8") if isinstance(payload, str) else payload,
    )


def _check_policy_parse(data: ResourceData, policy: ResourcePolicy) -> None:
    """Let the trusted policy parse the admitted bytes before modeling them."""
    try:
        policy.parse(data, NamespaceContext())
    except ET.ParseError as exc:
        raise SchematronCompileError(
            f"{data.source_id}: the Schematron schema is not well-formed XML: {exc}"
        ) from exc


def _source_index(
    data: ResourceData,
    xml_policy: XmlParserPolicy | None,
    xml_limits: XmlLimits | None,
) -> SourceIndex:
    """Index exactly the admitted bytes under the configured XML contract."""
    try:
        return SourceIndex(data.source_id, data.content, policy=xml_policy, limits=xml_limits)
    except ResourcePolicyError:
        raise
    except PyXSDError as exc:
        raise SchematronCompileError(
            f"the Schematron schema is not well-formed XML: {exc}"
        ) from exc


def _document_uri(source_id: str) -> str | None:
    """The document URI implied by a canonical source name, when it has one."""
    if source_id.startswith("<"):
        return None
    if classify_resource(source_id).kind == "remote":
        return source_id
    return Path(source_id).resolve().as_uri()


def _require_schema_root(document: XdmDocument) -> XdmNode:
    """Return the accepted schema root or reject the document explicitly."""
    root = document.root_element
    if root.name == SCHEMA_NAME:
        return root
    if root.name == LIBRARY_NAME:
        message = "the ISO Schematron 2025 library root is not supported yet"
    else:
        message = f"expected a Schematron schema root ({SCHEMA_NAME}), found {root.name!r}"
    raise SchematronCompileError(message, location=root.source_location())


def _wrap_element(element: XdmNode) -> SourceElement:
    """Wrap one XDM element and its element descendants without copying XML."""
    return SourceElement(
        element=element,
        base_uri=element.base_uri,
        language=_language(element),
        namespaces=dict(element.in_scope_namespaces),
        children=tuple(
            _wrap_element(child) for child in element.children if child.kind is NodeKind.ELEMENT
        ),
        origin=element.source_location(),
    )


def _language(element: XdmNode) -> str | None:
    """The nearest in-scope ``xml:lang`` value, honoring an empty reset."""
    node: XdmNode | None = element
    while node is not None:
        attribute = node.attribute(f"{{{XML_NS}}}lang")
        if attribute is not None:
            return attribute.string_value or None
        node = node.parent
    return None
