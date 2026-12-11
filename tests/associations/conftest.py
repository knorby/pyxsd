"""Shared document factories for association discovery tests."""

from __future__ import annotations

from collections.abc import Callable
from io import BytesIO
from types import SimpleNamespace

import pytest

from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.xdm.nodes import XdmDocument


@pytest.fixture
def xml_document() -> Callable[[str | bytes], PipelineDocument]:
    """Return a factory building a PipelineDocument retaining lexical source."""

    def create(source: str | bytes) -> PipelineDocument:
        data = source.encode("utf-8") if isinstance(source, str) else bytes(source)
        return PipelineDocument(
            (XdmDocument.parse(BytesIO(data)),),
            FormatRef("text/xml"),
            provenance=DocumentProvenance(SourceRef("memory")),
        )

    return create


@pytest.fixture
def synthetic_document() -> XdmDocument:
    """Return a structural XDM capture with a prolog catalog PI and no bytes."""
    from pyxsd.xdm.document import _ElementCaptureDocument, _ElementSourceIndex
    from pyxsd.xdm.nodes import _Builder

    document = _ElementCaptureDocument(
        source_name="<memory>",
        source_index=_ElementSourceIndex("<memory>"),
        document_uri=None,
        base_uri=None,
    )
    builder = _Builder(document)
    builder.processing_instruction("oasis-xml-catalog", 'catalog="synthetic.xml"')
    builder.start_element("root", {})
    builder.end_element("root")
    document._finalize_document_order()
    return document


@pytest.fixture
def fake_tree_document() -> SimpleNamespace:
    """Return a namespace whose ``tree`` is not an XDM node."""
    return SimpleNamespace(tree="not-a-node")
