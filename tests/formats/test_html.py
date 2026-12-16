"""HTML recovery is an explicit catalog import, not an XML/XHTML fallback."""

from __future__ import annotations

import importlib
import os
import sys

import pytest

from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline import FormatRef
from pyxsd.schemaless import SchemalessParseError, parse_xml
from pyxsd.xdm.nodes import NodeKind, XdmDocument

_XHTML_NS = "http://www.w3.org/1999/xhtml"
HTML_FORMAT = FormatRef("text/html", representation="xdm-document")
XHTML_FORMAT = FormatRef("application/xhtml+xml", representation="xdm-document")


def require_html5lib():
    """Import html5lib or skip; ``PYXSD_REQUIRE_HTML5LIB`` makes absence fail."""
    if os.environ.get("PYXSD_REQUIRE_HTML5LIB"):
        return importlib.import_module("html5lib")
    return pytest.importorskip("html5lib")


def test_html_and_xhtml_format_refs_remain_distinct():
    assert HTML_FORMAT != XHTML_FORMAT
    assert HTML_FORMAT.media_type == "text/html"
    assert XHTML_FORMAT.media_type == "application/xhtml+xml"
    assert FormatRef(" TEXT/HTML ", representation="XDMDOCUMENT".lower()) != HTML_FORMAT
    assert FormatRef(" TEXT/HTML ", representation=" XDM-Document ") == HTML_FORMAT


def test_malformed_xhtml_stays_on_the_strict_xml_path():
    malformed = (
        f'<html xmlns="{_XHTML_NS}"><head><title>x</title></head><body><p>one<p>two</body></html>'
    ).encode()
    with pytest.raises(SchemalessParseError):
        parse_xml(malformed)
    with pytest.raises(PyXSDError, match="malformed XML"):
        XdmDocument.parse(malformed)

    valid = (
        f'<html xmlns="{_XHTML_NS}"><head><title>x</title></head>'
        "<body><p>one</p><p>two</p></body></html>"
    ).encode()
    xdm = parse_xml(valid).to_xdm()
    assert xdm.root_element.name == f"{{{_XHTML_NS}}}html"
    assert [
        element.local_name
        for element in xdm.root_element.descendants
        if element.kind is NodeKind.ELEMENT
    ] == ["head", "title", "body", "p", "p"]


def test_optional_html5lib_requirement_skips_or_fails_when_absent(monkeypatch):
    monkeypatch.setitem(sys.modules, "html5lib", None)
    monkeypatch.delenv("PYXSD_REQUIRE_HTML5LIB", raising=False)
    with pytest.raises(pytest.skip.Exception):
        require_html5lib()

    monkeypatch.setenv("PYXSD_REQUIRE_HTML5LIB", "1")
    with pytest.raises(ModuleNotFoundError):
        require_html5lib()


def test_html5lib_test_dependency_is_available():
    module = require_html5lib()
    assert callable(module.HTMLParser)
    assert callable(module.getTreeBuilder)
