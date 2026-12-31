"""CSS selector queries over XSD, RELAX NG, and schemaless bound documents."""

from __future__ import annotations

import subprocess
import sys
from io import StringIO

import pytest
from tests.test_xpath_api import INSTANCE, SCHEMA

import pyxsd
from pyxsd.relaxng import compile as compile_rng
from pyxsd.schemaless import parse_xml

XSD_SCHEMA = SCHEMA
RNG_SCHEMA = (
    '<element xmlns="http://relaxng.org/ns/structure/1.0" name="r">'
    '<oneOrMore><element name="item"><text/></element></oneOrMore></element>'
)


def _xsd_doc(instance: str = INSTANCE):
    schema = pyxsd.Schema.compile(StringIO(XSD_SCHEMA))
    return schema.parse(StringIO(instance))


def _rng_doc(instance: str = "<r><item>0</item><item>0</item></r>"):
    schema = compile_rng(StringIO(RNG_SCHEMA))
    return schema.parse(StringIO(instance))


def _schemaless_doc(instance: str | bytes = b"<r><item>0</item><item>0</item></r>"):
    if isinstance(instance, str):
        instance = instance.encode("utf-8")
    return parse_xml(instance)


@pytest.mark.parametrize(
    "factory",
    [_xsd_doc, _rng_doc, _schemaless_doc],
    ids=["xsd", "relaxng", "schemaless"],
)
def test_occurrences(factory):
    doc = factory(
        "<root><item>0</item><item>0</item><count>7</count></root>"
        if factory is _xsd_doc
        else "<r><item>0</item><item>0</item></r>"
    )
    a, b = doc.findall("item")
    assert a is not b
    assert doc.querySelector("item") is a
    hits = doc.querySelectorAll("item:nth-child(2), item")
    assert len(hits) == 2 and hits[0] is a and hits[1] is b
    assert doc.querySelector(":root") is doc.root
    assert doc.querySelector("missing") is None
    assert doc.querySelectorAll("missing") == []


def test_snapshot_and_mutation():
    doc = parse_xml(b'<r><item class="a b"/></r>')
    hits = doc.querySelectorAll(".b")
    assert len(hits) == 1 and hits[0] is doc.root._children_[0]
    hits[0].set_attribute("class", "c")
    assert doc.querySelectorAll(".b") == []
    assert doc.querySelector("r > .c") is hits[0]


def test_overlapping_selectors_return_each_occurrence_once():
    doc = parse_xml(b'<r><item id="one"/><item class="hot"/></r>')
    one, hot = doc.root._children_
    hits = doc.querySelectorAll("item, .hot, #one")
    assert [hit is one for hit in hits] == [True, False]
    assert [hit is hot for hit in hits] == [False, True]


def test_selector_errors_are_public_and_keep_position():
    from pyxsd import css

    assert issubclass(css.SelectorError, pyxsd.PyXSDError)
    direct = css.SelectorError("broken")
    assert direct.line is None and direct.column is None

    doc = parse_xml(b"<r><item/></r>")
    for method in (doc.querySelector, doc.querySelectorAll):
        with pytest.raises(css.SelectorError) as caught:
            method("[")
        assert isinstance(caught.value.__cause__, Exception)
        assert "expected attribute name" in str(caught.value)
        assert caught.value.line is None and caught.value.column is None

        with pytest.raises(css.SelectorError) as caught:
            method("unknown|item")
        assert "undefined namespace prefix" in str(caught.value)
        assert caught.value.line == 1 and caught.value.column == 1
        assert caught.value.__cause__ is not None

        with pytest.raises(css.SelectorError):
            method("[*|href]")


def test_no_root_raises_pyxsd_error():
    from pyxsd import css

    doc = _xsd_doc("<other><item>1</item></other>")
    assert doc.root is None
    for method in (doc.querySelector, doc.querySelectorAll):
        with pytest.raises(pyxsd.PyXSDError, match="no root to query") as caught:
            method("item")
        assert not isinstance(caught.value, css.SelectorError)


def test_cold_import_does_not_load_css_dependencies():
    code = (
        "import sys\n"
        "watched = {'cssselect2', 'tinycss2', 'webencodings'}\n"
        "import pyxsd\n"
        "assert watched.isdisjoint(sys.modules), sorted(watched & sys.modules.keys())\n"
        "import pyxsd.css\n"
        "from pyxsd.css import SelectorError\n"
        "assert watched.isdisjoint(sys.modules), sorted(watched & sys.modules.keys())\n"
        "from pyxsd.schemaless import parse_xml\n"
        "doc = parse_xml(b'<r><item/></r>')\n"
        "assert doc.querySelector('item') is not None\n"
        "assert 'cssselect2' in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_base_dependencies_declare_css_libraries():
    from importlib.metadata import metadata

    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet

    requirements = [Requirement(raw) for raw in metadata("pyxsd").get_all("Requires-Dist", [])]
    base = {
        req.name: req
        for req in requirements
        if req.marker is None or req.marker.evaluate({"extra": ""})
    }
    assert sorted(base) == [
        "cssselect2",
        "defusedxml",
        "elementpath",
        "packaging",
        "tinycss2",
    ]
    assert base["cssselect2"].marker is None
    assert base["cssselect2"].specifier == SpecifierSet(">=0.10.1,<1")
    assert base["tinycss2"].marker is None
    assert base["tinycss2"].specifier == SpecifierSet(">=1.5.1,<2")
    direct_names = {req.name for req in requirements if req.marker is None}
    assert "webencodings" not in direct_names
