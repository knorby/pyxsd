"""CSS selector queries over XSD, RELAX NG, and schemaless bound documents."""

from __future__ import annotations

import subprocess
import sys
from io import StringIO

import pytest
from tests.test_xpath_api import INSTANCE, NS_INSTANCE, NS_SCHEMA, SCHEMA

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

        with pytest.raises(css.SelectorError) as single_arg:
            method(":nth-child()")
        assert str(single_arg.value) == "Invalid arguments for :nth-child()"

        with pytest.raises(css.SelectorError) as syntax:
            method(":lang()")
        assert syntax.value.line is None and syntax.value.column is None
        assert syntax.value.__cause__ is not None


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


def _builder():
    from pyxsd.transforms.transform import Transform

    class Builder(Transform):
        def __init__(self) -> None:
            super().__init__(None)

    return Builder()


def test_xml_names():
    d = parse_xml(
        b'<r xmlns="urn:s" xmlns:z="urn:x" xml:id="a">'
        b'<rect id="p"/><rect xmlns=""/><Rect/><use z:href="#p"/></r>'
    )
    ns = {
        "s": "urn:s",
        "x": "urn:x",
        "xml": "http://www.w3.org/XML/1998/namespace",
    }
    assert len(d.querySelectorAll("rect")) == 2
    assert d.querySelectorAll("rect", namespaces={None: "urn:s"}) == [d.querySelector("#p")]
    assert len(d.querySelectorAll("|rect")) == 1
    assert d.querySelector("s|use[x|href]", namespaces=ns) is d.find("{urn:s}use")
    assert d.querySelector("[href]") is None
    assert d.querySelector("[xml|id]", namespaces=ns) is d.root
    assert d.querySelector("#a") is None


def test_comment_positions():
    builder = _builder()
    d = parse_xml(b"<r><_comment_ id='real'/></r>")
    real = d.root._children_[0]
    placeholder = builder.makeCommentElem("internal")
    d.root._children_.insert(0, placeholder)

    assert d.querySelector("r > _comment_:first-child") is real
    assert d.querySelectorAll("_comment_") == [real]
    assert len(d.findall("_comment_")) == 2
    assert placeholder._name_ == "_comment_"


def test_comment_omission_tail_merge_is_read_only():
    from pyxsd.xpath_api import _project

    builder = _builder()
    d = parse_xml(b"<r><a/>before</r>")
    a = d.root._children_[0]
    first = builder.makeCommentElem("lead")
    first._tail_ = " lead-tail"
    middle = builder.makeCommentElem("middle")
    middle._tail_ = " mid-tail"
    d.root._children_.insert(0, first)
    d.root._children_.insert(2, middle)
    a._tail_ = "before"

    et_root, mapping = _project(d.root, css=True)
    assert len(et_root) == 1
    assert mapping[et_root[0]] is a
    assert et_root.text == " lead-tail"
    assert et_root[0].tail == "before mid-tail"

    d_only = parse_xml(b"<r/>")
    only = builder.makeCommentElem("only")
    d_only.root._children_.append(only)
    assert d_only.querySelector("r:empty") is d_only.root
    only._tail_ = "x"
    assert d_only.querySelector("r:empty") is None
    assert d_only.root.text_value() is None
    assert only._tail_ == "x"

    d_text = parse_xml(b"<r>lead</r>")
    lead_comment = builder.makeCommentElem("lead-comment")
    lead_comment._tail_ = "a"
    extra = builder.makeElemObj("k")
    mid_comment = builder.makeCommentElem("mid")
    mid_comment._tail_ = "b"
    mid_comment2 = builder.makeCommentElem("mid2")
    mid_comment2._tail_ = "c"
    nameless = builder.makeElemObj("unused")
    nameless._name_ = None
    nameless._tail_ = "dropped"
    d_text.root._children_.extend([lead_comment, extra, nameless, mid_comment, mid_comment2])
    et_text, _ = _project(d_text.root, css=True)
    assert et_text.text == "leada"
    assert len(et_text) == 1
    assert et_text[0].tail == "bc"

    d_key = parse_xml(b"<r/>")
    d_key.root._attribs_["xsi:custom"] = "keep"
    et_key, _ = _project(d_key.root, css=True)
    assert et_key.attrib == {"xsi:custom": "keep"}

    # css=False keeps the existing XPath projection of comment placeholders.
    xpath_et, _ = _project(d_only.root, css=False)
    assert [child.tag for child in xpath_et] == ["_comment_"]


def test_xsd_attributes():
    from pyxsd.xsi import XSI_NAMESPACE, XSI_NIL

    schema = pyxsd.Schema.compile(
        StringIO(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            '<xs:element name="r" nillable="true">'
            "<xs:complexType>"
            '<xs:attribute name="color" type="xs:string" default="red"/>'
            '<xs:attribute name="empty" type="xs:string"/>'
            "</xs:complexType></xs:element></xs:schema>"
        )
    )
    d = schema.parse(
        StringIO(
            '<r xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true" empty=""/>'
        )
    )
    ns = {"x": XSI_NAMESPACE}
    assert d.querySelector('[x|nil="true"][empty=""]:not([color])', namespaces=ns) is d.root
    assert d.querySelector("[nil]", namespaces=ns) is None
    assert d.querySelector("[x|color]", namespaces=ns) is None

    d.root._attribs_["xsi:type"] = "xs:string"
    d.root._attribs_["xsi:schemaLocation"] = "urn:a a.xsd"
    d.root._attribs_["xsi:noNamespaceSchemaLocation"] = "local.xsd"
    assert d.querySelector('[x|type="xs:string"]', namespaces=ns) is d.root
    assert d.querySelector("[x|schemaLocation]", namespaces=ns) is d.root
    assert d.querySelector("[x|noNamespaceSchemaLocation]", namespaces=ns) is d.root

    # An explicit Clark attribute wins over a display spelling of the same key.
    d.root._attribs_[XSI_NIL] = "false"
    assert d.querySelector('[x|nil="true"]', namespaces=ns) is None
    assert d.querySelector('[x|nil="false"]', namespaces=ns) is d.root


def test_legacy_name():
    schema = pyxsd.Schema.compile(
        StringIO(NS_SCHEMA), mode=pyxsd.BindingPolicy(namespaces="legacy")
    )
    d = schema.parse(StringIO(NS_INSTANCE))
    assert d.root._name_ == "root"
    ns = {"t": "urn:x"}
    assert d.querySelector("t|root", namespaces=ns) is d.root
    assert d.querySelector("t|item", namespaces=ns) is d.find("{urn:x}item")


def test_deep_projection():
    from pyxsd.xpath_api import project

    builder = _builder()
    d = parse_xml(b"<r/>")
    depth = sys.getrecursionlimit() + 200
    parent = d.root
    for _ in range(depth):
        child = builder.makeElemObj("level")
        parent._children_.append(child)
        parent = child
    leaf = builder.makeElemObj("leaf")
    parent._children_.append(leaf)

    assert d.querySelector("leaf") is leaf
    assert d.querySelectorAll("level > leaf") == [leaf]
    xpath_root, mapping = project(d.root)
    assert mapping[next(xpath_root.iter("leaf"))] is leaf
