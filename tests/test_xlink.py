from __future__ import annotations

import subprocess
import sys
from io import StringIO

import pytest

import pyxsd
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
