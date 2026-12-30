from __future__ import annotations

import subprocess
import sys
import weakref
from io import StringIO

import pytest

import pyxsd
from pyxsd.locations import PathStep
from pyxsd.relaxng import compile as compile_rng
from pyxsd.relaxng import uris
from pyxsd.schemaless import parse_xml

NS = "http://www.w3.org/1999/xlink"


def test_vocabulary_and_escape_compatibility():
    import pyxsd.xlink as xlink
    from pyxsd.xlink import _vocabulary

    assert xlink.XLINK_NS == "http://www.w3.org/1999/xlink"
    assert xlink.XLINK_HREF == "{http://www.w3.org/1999/xlink}href"
    assert "XLINK_NS" not in pyxsd.__all__
    assert uris.xlink_escape is _vocabulary.xlink_escape
    assert uris.xlink_escape("a b/é%20\t\x7f") == "a%20b/%C3%A9%20%09%7F"
    assert uris.xlink_escape("\ud7ff\ue000\ufffd\U00010000\U0010ffff") == (
        "%ED%9F%BF%EE%80%80%EF%BF%BD%F0%90%80%80%F4%8F%BF%BF"
    )
    for bad in ("\0", "\ud800", "\ufffe"):
        with pytest.raises(TypeError, match="non-XML character"):
            uris.xlink_escape(bad)


@pytest.mark.parametrize(
    "name", ("type", "href", "role", "arcrole", "title", "show", "actuate", "label", "from", "to")
)
def test_existing_attribute_refs_without_import(name):
    schema = pyxsd.Schema.compile(
        StringIO(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"'
            ' xmlns:l="http://www.w3.org/1999/xlink">'
            '<xs:element name="root"><xs:complexType>'
            f'<xs:attribute ref="l:{name}"/>'
            "</xs:complexType></xs:element></xs:schema>"
        ),
        mode=pyxsd.ParseModes.NAMESPACED,
    )
    document = schema.parse(
        StringIO(f'<root xmlns:l="http://www.w3.org/1999/xlink" l:{name}="value"/>')
    )
    assert not document.report.has_errors
    assert (
        pyxsd.lexical_attribute(document.root, f"{{http://www.w3.org/1999/xlink}}{name}") == "value"
    )


@pytest.mark.parametrize(
    "script",
    [
        "import pyxsd.xlink; import sys\n"
        "assert not {'pyxsd.schema', 'pyxsd.extension_views', 'pyxsd_catalog'} & sys.modules.keys()",
        "import pyxsd.relaxng.uris; import pyxsd.schema_composition; import pyxsd.xlink",
        "import pyxsd.xlink; import pyxsd.schema_composition; import pyxsd.relaxng.uris",
    ],
)
def test_xlink_import_orders(script):
    subprocess.run([sys.executable, "-c", script], check=True)


def test_attributes_and_selection():
    from pyxsd import xlink

    doc = parse_xml(
        f'<r xmlns:l="{NS}" l:href="#a" l:type="simple" l:role=" r "'
        ' l:arcrole="arc" l:title="" l:show="embed" l:actuate="onLoad" href=""/>'.encode()
    )
    view = doc.view_at("/r")
    assert (
        xlink.attributes(view)
        == xlink.attributes(doc.root)
        == xlink.LinkAttributes("#a", "simple", " r ", "arc", "", "embed", "onLoad")
    )
    assert xlink.select_href(view) == (xlink.XLINK_HREF, "#a")
    assert xlink.select_href(view, href_attributes=("href", xlink.XLINK_HREF)) == ("href", "")
    doc.root.set_attribute(xlink.XLINK_HREF, "")
    with pytest.raises(pyxsd.PyXSDError, match="stale XML view"):
        xlink.attributes(view)
    assert xlink.attributes(doc.root).href == ""
    plain = parse_xml(b'<r xmlns:f="urn:foreign" f:href="#foreign" href="#a"/>').root
    assert xlink.attributes(plain) is None and xlink.select_href(plain) is None
    with pytest.raises(TypeError):
        xlink.attributes(object())
    plain._attribs_[xlink.XLINK_HREF] = None
    with pytest.raises(pyxsd.PyXSDError, match=r"lexical.*unavailable"):
        xlink.attributes(plain)


@pytest.mark.parametrize(
    ("link_type", "href", "v10", "v11"),
    [
        ("simple", None, True, True),
        (None, "#a", False, True),
        (None, "", False, True),
        (None, None, False, False),
        *(
            (kind, "#a", False, False)
            for kind in ("", "none", "locator", "extended", "arc", "resource", "title", "unknown")
        ),
    ],
)
def test_simple_recognition(link_type, href, v10, v11):
    from pyxsd.xlink import LinkAttributes

    link = LinkAttributes(href, link_type, "role", None, None, None, None)
    assert link.is_simple("1.0") is v10
    assert link.is_simple() is v11
    with pytest.raises(ValueError, match="version"):
        link.is_simple("2.0")


@pytest.mark.parametrize(
    ("raw", "kind", "fragment"),
    [
        (None, "absent", None),
        ("", "malformed", None),
        ("   ", "malformed", None),
        ("#", "malformed", None),
        ("#a b", "malformed", None),
        ("#a#b", "malformed", None),
        (" #ok ", "local", "ok"),
        ("#a%20b", "local", "a%20b"),
        ("other.xml#id", "external", None),
        ("//example.test/a", "external", None),
        ("file:///a", "external", None),
        ("https://example.test/a", "external", None),
    ],
)
def test_reference_spelling(raw, kind, fragment):
    from pyxsd.xlink import classify_reference, local_fragment

    assert (classify_reference(raw), local_fragment(raw)) == (kind, fragment)


@pytest.mark.parametrize(
    ("names", "error"),
    [
        ("href", TypeError),
        (None, TypeError),
        (("href", 1), TypeError),
        ((), ValueError),
        (("href", " "), ValueError),
    ],
)
def test_href_selection_validates_all_names(names, error):
    from pyxsd.xlink import select_href

    with pytest.raises(error):
        select_href(parse_xml(b'<r href="#a"/>').root, href_attributes=names)


def test_xml_bindings_preserve_lexical_xlink():
    from pyxsd.xlink import LinkAttributes, attributes

    rng = compile_rng(
        StringIO(
            f'<element xmlns="http://relaxng.org/ns/structure/1.0" name="r" xmlns:x="{NS}">'
            '<attribute name="x:href"/><empty/></element>'
        )
    )
    rng_doc = rng.parse(StringIO(f'<r xmlns:l="{NS}" l:href=" #a "/>'))
    xsd = pyxsd.Schema.compile(
        StringIO(
            f'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:x="{NS}">'
            '<xs:element name="r"><xs:complexType><xs:attribute ref="x:type" default="simple"/>'
            '<xs:attribute ref="x:href"/></xs:complexType></xs:element></xs:schema>'
        )
    )
    assert attributes(xsd.parse(StringIO("<r/>")).root) is None
    xsd_doc = xsd.parse(StringIO(f'<r xmlns:l="{NS}" l:href=" #a "/>'))
    for document in (rng_doc, xsd_doc):
        assert not document.report.has_errors
        assert attributes(document.view_at("/r")) == LinkAttributes(
            " #a ", None, None, None, None, None, None
        )


def test_local_index_unique_occurrences_and_aliases():
    from pyxsd.xlink import LocalIndex, Resolution

    root = parse_xml(
        b'<r xmlns:g="urn:g"><a xml:id="one" id="alias" g:id="one"/>'
        b'<a id="dup"/><a id="dup"/><a id="a%20b"/><a id=" "/><a id=" exact "/></r>'
    ).root
    first = root.children[0]
    assert LocalIndex(root).resolve("#one").target is first
    assert LocalIndex(root, ids=("id",)).resolve("#one").kind == "unresolved"
    index = LocalIndex(root, ids=("{http://www.w3.org/XML/1998/namespace}id", "{urn:g}id", "id"))
    assert index.resolve("#one").target is first
    assert index.resolve("#alias").target is first
    assert index.resolve("#dup") == Resolution("ambiguous", "dup", None)
    assert index.resolve("#a%20b").target is root.children[3]
    assert index.resolve("#exact").kind == "unresolved"
    assert LocalIndex(None).resolve("#x") == Resolution("unresolved", "x", None)
    assert index.resolve("other#one") == Resolution("external", None, None)
    assert index.resolve("#") == Resolution("malformed", None, None)
    assert index.resolve(None) == Resolution("absent", None, None)
    first.set_attribute("id", "new")
    assert index.resolve("#alias").target is first
    assert LocalIndex(root, ids=("id",)).resolve("#new").target is first


def test_xsd_simple_content_occurrences_are_indexable():
    from pyxsd.xlink import LocalIndex, analyze_expansions, attributes
    from pyxsd.xsd_data_types import Double

    schema = pyxsd.Schema.compile(
        StringIO(
            f'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:l="{NS}">'
            '<xs:element name="r"><xs:complexType><xs:sequence>'
            '<xs:element name="number" type="xs:double"/>'
            '<xs:element name="use"><xs:complexType><xs:attribute ref="l:href"/>'
            "</xs:complexType></xs:element></xs:sequence></xs:complexType></xs:element></xs:schema>"
        )
    )
    doc = schema.parse(
        StringIO(f'<r xmlns:l="{NS}"><number>0</number><use l:href="#missing"/></r>')
    )
    number = doc.view_at("/r/number").node
    assert isinstance(number, Double)
    assert attributes(number) is None
    assert attributes(doc.view_at("/r/number")) is None
    assert LocalIndex(doc.root).resolve("#missing").kind == "unresolved"
    report = analyze_expansions(doc, element_names=("number", "use"))
    assert [item.fragment for item in report.unresolved] == ["missing"]
    with pytest.raises(TypeError, match="XML element"):
        attributes(Double("0"))


def test_local_index_selector_and_depth():
    from pyxsd.xlink import LocalIndex

    schema = pyxsd.Schema.compile(
        StringIO(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="r">'
            '<xs:complexType><xs:sequence><xs:element name="a" maxOccurs="unbounded">'
            '<xs:complexType><xs:attribute name="key" type="xs:ID"/></xs:complexType>'
            "</xs:element></xs:sequence></xs:complexType></xs:element></xs:schema>"
        )
    )
    root = schema.parse(StringIO('<r><a key="one"/><a key="two"/></r>')).root
    calls = []

    def ids(node):
        calls.append(node)
        key = pyxsd.lexical_attribute(node, "key")
        return () if key is None else (key, key)

    index = LocalIndex(root, ids=ids)
    assert calls == [root, *root._children_]
    assert index.resolve("#two").target is calls[-1]
    error = RuntimeError("selection failed")

    def fail(node):
        raise error

    with pytest.raises(RuntimeError) as caught:
        LocalIndex(root, ids=fail)
    assert caught.value is error
    for selector in (lambda node: "id", lambda node: (1,)):
        with pytest.raises(TypeError):
            LocalIndex(root, ids=selector)
    with pytest.raises(TypeError):
        LocalIndex(None, ids="id")
    with pytest.raises(ValueError):
        LocalIndex(None, ids=())

    flat = parse_xml(b"<r>" + b"<a/>" * sys.getrecursionlimit() + b'<a id="last"/></r>').root
    parent = flat.children[0]
    for child in tuple(flat.children[1:]):
        flat.remove_child(child)
        parent.append_child(child)
        parent = child
    assert LocalIndex(flat, ids=("id",)).resolve("#last").target is parent


def test_nested_expansion_witness():
    from pyxsd.xlink import XLINK_HREF, analyze_expansions

    doc = parse_xml(
        (
            f'<r xmlns:l="{NS}"><g id="a"><g id="inner"><use id="u1" l:href="#b"/></g></g>'
            '<g id="b"><use id="u2" l:href="#a"/></g>'
            '<g id="c"><use l:href="#c"/></g>'
            '<use l:href="#a"/><use l:href="#a"/><a id="navigation" l:href="#navigation"/></r>'
        ).encode()
    )
    cycle, self_cycle = analyze_expansions(doc, element_names=("use",), ids=("id",)).cycles
    assert cycle.chain == ("#a", "#b", "#a") and cycle.sequence == 4
    assert doc.locate(cycle.primary_location).bound == "#a"
    assert [doc.locate(p).bound for p in cycle.related_locations] == ["#b"]
    assert cycle.primary_location.path == (PathStep("r", 1), PathStep("g", 2), PathStep("use", 1))
    assert cycle.primary_location.attribute == XLINK_HREF
    assert cycle.primary_location.span is None
    assert self_cycle.chain == ("#c", "#c") and self_cycle.sequence == 8
    assert self_cycle.related_locations == ()


def test_unowned_and_ambiguous_expansions():
    from types import SimpleNamespace

    from pyxsd.xlink import XLINK_HREF, ReferenceAnalysis, analyze_expansions

    doc = parse_xml(
        (
            f'<r xmlns:l="{NS}" xmlns:f="urn:foreign"><use href="#missing" l:href="#dup"/>'
            '<use l:href="#dup"/><use l:href="##a"/><use l:href=" file:///a "/>'
            '<use l:href="#target"/><use/><f:use l:href="#ignored"/>'
            '<a xml:id="dup"/><a xml:id="dup"/><b xml:id="target"/></r>'
        ).encode()
    )
    result = analyze_expansions(doc, element_names=("use",), href_attributes=("href", XLINK_HREF))
    assert not result.cycles
    assert [r.kind for r in result.unresolved] == [
        "unresolved",
        "ambiguous",
        "malformed",
        "external",
    ]
    assert [r.fragment for r in result.unresolved] == ["missing", "dup", "##a", " file:///a "]
    assert result.unresolved[0].location.attribute == "href"
    assert [p.path[-1].index for p in result.unresolved[1].related_locations] == [1, 2]
    assert all(doc.locate(r.location).status == "attribute" for r in result.unresolved)
    assert analyze_expansions(SimpleNamespace(root=None), element_names=("use",)) == (
        ReferenceAnalysis((), ())
    )
    for names, error in (
        ("use", TypeError),
        ((1,), TypeError),
        ((), ValueError),
        ((" ",), ValueError),
    ):
        with pytest.raises(error):
            analyze_expansions(doc, element_names=names)
    with pytest.raises(TypeError):
        analyze_expansions(doc, element_names=("use",), href_attributes="href")


def test_expansion_locations_keep_original_xsd_sibling_indices():
    from pyxsd.xlink import analyze_expansions

    schema = pyxsd.Schema.compile(
        StringIO(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            '<xs:element name="r"><xs:complexType><xs:sequence>'
            '<xs:element name="use" type="xs:anyType" maxOccurs="unbounded"/>'
            "</xs:sequence></xs:complexType></xs:element></xs:schema>"
        )
    )
    doc = schema.parse(
        StringIO(
            f'<r xmlns:l="{NS}" xmlns:xs="http://www.w3.org/2001/XMLSchema"'
            ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            '<use xsi:type="xs:integer" l:href="#discarded">invalid</use>'
            '<use l:href="#missing"/><use xml:id="cycle" l:href="#cycle"/>'
            '<use l:href="#dup"/><use xml:id="dup" mark="first"/>'
            '<use xml:id="dup" mark="second"/></r>'
        )
    )
    result = analyze_expansions(doc, element_names=("use",))
    missing, ambiguous = result.unresolved
    (cycle,) = result.cycles
    assert [doc.locate(finding.location).bound for finding in result.unresolved] == [
        "#missing",
        "#dup",
    ]
    assert missing.location.path[-1].index == 2
    assert doc.locate(cycle.primary_location).bound == "#cycle"
    assert cycle.primary_location.span is None
    assert [location.path[-1].index for location in ambiguous.related_locations] == [5, 6]
    assert [
        doc.locate(location).bound._attribs_["mark"] for location in ambiguous.related_locations
    ] == ["first", "second"]


def test_expansion_occurrences_with_aliases():
    from pyxsd.xlink import analyze_expansions

    doc = parse_xml(
        f'<r xmlns:l="{NS}"><use id="first" alias="alias" l:href="#alias"/></r>'.encode()
    )
    seen = []

    def ids(node):
        seen.append(node)
        return node.attributes.values() if node is doc.root else ("first", "alias", "alias")

    (cycle,) = analyze_expansions(doc, element_names=("use",), ids=ids).cycles
    assert cycle.chain == ("#alias", "#alias")
    assert seen == [doc.root, doc.root.children[0]]


def test_analysis_depth_lifetime_and_no_io(monkeypatch):
    import builtins
    import socket

    from pyxsd.xlink import analyze_expansions, attributes

    count = sys.getrecursionlimit() + 1
    body = "".join(f'<use id="n{i}" l:href="#n{(i + 1) % count}"/>' for i in range(count))
    doc = parse_xml(f'<r xmlns:l="{NS}">{body}</r>'.encode())
    (cycle,) = analyze_expansions(doc, element_names=("use",), ids=("id",)).cycles
    assert len(cycle.chain) == count + 1 and cycle.chain[0] == cycle.chain[-1] == "#n0"
    assert doc.locate(cycle.primary_location).bound == "#n0"

    deep = parse_xml(
        f'<r xmlns:l="{NS}" id="root">'.encode() + b"<g/>" * count + b'<use l:href="#root"/></r>'
    )
    parent = deep.root.children[0]
    for child in tuple(deep.root.children[1:]):
        deep.root.remove_child(child)
        parent.append_child(child)
        parent = child
    (cycle,) = analyze_expansions(deep, element_names=("use",), ids=("id",)).cycles
    assert len(cycle.primary_location.path) == count + 2

    doc = parse_xml(
        f'<r xmlns:l="{NS}" xml:base="https://example.test/" l:href="other" l:actuate="onLoad"/>'.encode()
    )
    document_ref = weakref.ref(doc)

    def deny(*args, **kwargs):
        pytest.fail("unexpected I/O")

    with monkeypatch.context() as context:
        context.setattr(builtins, "open", deny)
        context.setattr(socket, "getaddrinfo", deny)
        link = attributes(doc.root)
        report = analyze_expansions(doc, element_names=("r",))
    del doc
    assert link.actuate == "onLoad"
    assert report.unresolved[0].kind == "external"
    assert document_ref() is None
