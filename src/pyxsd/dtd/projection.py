"""Namespace-aware projections of the already processed lexical tree."""

from __future__ import annotations

from io import BytesIO
from xml.etree import ElementTree as ET

from .._lexical.xml_writer import serialize_lexical
from ..locations import IssueLocation, PathStep
from ..namespaces import NamespaceContext, parse_with_namespaces
from ..pipeline.errors import CapabilityUnavailable
from ..resource_policy import MEMORY_SOURCE
from ..schemaless.document import SchemalessDocument
from ..schemaless.tree import SchemalessElement
from ..validation import ValidationReport
from ..xdm.document import CaptureSource
from .resources import canonical_uri


def project_lexical_root(root: SchemalessElement) -> SchemalessDocument:
    """Expand namespaces from effective lexical markup without reopening sources."""
    content = serialize_lexical(root).encode("utf-8")
    namespaces = NamespaceContext()
    try:
        tree = parse_with_namespaces(BytesIO(content), namespaces)
    except ET.ParseError as exc:
        raise CapabilityUnavailable(
            "dtd-namespace-projection-unavailable",
            f"The lexical DTD document cannot be projected into XML namespaces: {exc}",
        ) from exc
    source = root.source_location
    assert source is not None
    name = source.source
    base = None if name in (None, MEMORY_SOURCE) else canonical_uri(name)
    location = IssueLocation(name, (PathStep(tree.tag, 1),))
    projected = SchemalessElement.from_etree(
        tree, namespaces=namespaces, source=location, base_uri=base
    )
    # XDM indexes the materialized projection. Its offsets must never carry
    # the source label of the original DTD-processed instance.
    capture = CaptureSource(content, "<DTD projection>", base)
    return SchemalessDocument(
        projected, name, ValidationReport(diagnostics_complete=True), capture_source=capture
    )
