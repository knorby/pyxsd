"""Shared fixtures for pipeline tests."""

from __future__ import annotations

from collections.abc import Callable
from io import BytesIO
from typing import TYPE_CHECKING

import pytest

from pyxsd.xdm.nodes import XdmDocument

if TYPE_CHECKING:
    from pyxsd.pipeline import DocumentProvenance


@pytest.fixture
def xml_document() -> XdmDocument:
    return XdmDocument.parse(BytesIO(b"<root><item>A</item><item>B</item></root>"))


@pytest.fixture
def memory_provenance() -> Callable[[], DocumentProvenance]:
    from pyxsd.pipeline import DocumentProvenance, SourceRef

    def create() -> DocumentProvenance:
        return DocumentProvenance(SourceRef("memory"))

    return create
