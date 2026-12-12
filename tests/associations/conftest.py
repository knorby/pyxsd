"""Shared document factories for association discovery tests."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.xdm.nodes import XdmDocument

# Quarantine for the bare-``conftest`` name collision: when this tree is
# collected in the same invocation as top-level test modules, pytest loads
# this file as the bare ``conftest`` module, shadowing ``tests/conftest.py``
# for importers such as ``tests/test_cli.py``
# (``from conftest import …``).  Load the parent conftest by path under a
# unique module name and re-export its helpers, so bare ``conftest``
# provides them whichever file it resolves to.  The parent module defines
# no fixtures, so loading a second instance registers nothing twice.
_PARENT_CONFTEST = Path(__file__).parent.parent / "conftest.py"
_parent_spec = importlib.util.spec_from_file_location("pyxsd_tests_root_conftest", _PARENT_CONFTEST)
assert _parent_spec is not None and _parent_spec.loader is not None
_parent_conftest = importlib.util.module_from_spec(_parent_spec)
sys.modules["pyxsd_tests_root_conftest"] = _parent_conftest
_parent_spec.loader.exec_module(_parent_conftest)

fixture_dir = _parent_conftest.fixture_dir
run_parser = _parent_conftest.run_parser
canonicalize = _parent_conftest.canonicalize
canonical_parse = _parent_conftest.canonical_parse
assert_xml_canonically_equal = _parent_conftest.assert_xml_canonically_equal
FIXTURES_DIR = _parent_conftest.FIXTURES_DIR
ALL_FIXTURES = _parent_conftest.ALL_FIXTURES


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
