from io import BytesIO
from xml.sax.saxutils import escape as xml_escape

import pytest

from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xinclude import Source, XIncludeAbort, XIncludeLimits, _fixup, compose

XI = "http://www.w3.org/2001/XInclude"
XML = "{http://www.w3.org/XML/1998/namespace}"
BASE = "https://books.example/"


def _book(body, resources, *, root="", limits=None):
    return compose(
        Source(f'<book xmlns:xi="{XI}" {root}>{body}</book>'.encode(), BASE + "book"),
        version="1.1",
        resources={BASE + href: content for href, content in resources.items()},
        limits=limits,
    )


def test_copy_overwrite_strip_namespace_and_set_id():
    result = _book(
        '<xi:include href="chapter" fragid="xpath(/chapter/*)" set-xml-id="new" '
        'xmlns:e="urn:e" xmlns:l="http://www.w3.org/2001/XInclude/local-attributes" '
        'e:k="new" l:plain="local" plain="ignored"/>',
        {
            "chapter": b'<chapter xmlns:e="urn:e"><a e:k="old" xml:id="old"><d xml:id="keep"/></a><b/></chapter>'
        },
    )
    a, b = result.document.root_element.children
    for node in (a, b):
        assert node.attribute("{urn:e}k").string_value == "new"
        assert node.attribute("plain").string_value == "local"
        assert node.attribute(XML + "id").string_value == "new"
    assert a.children[0].attribute(XML + "id").string_value == "keep"
    result = _book('<xi:include href="chapter" set-xml-id=""/>', {"chapter": b'<a xml:id="old"/>'})
    assert result.document.root_element.children[0].attribute(XML + "id") is None


def test_copied_attribute_cannot_create_a_namespace_declaration():
    from pyxsd.xinclude import XIncludeError

    with pytest.raises(XIncludeError) as caught:
        _book(
            '<xi:include href="chapter" '
            'xmlns:l="http://www.w3.org/2001/XInclude/local-attributes" l:xmlns="urn:chapter"/>',
            {"chapter": b"<chapter/>"},
        )
    assert caught.value.code == "unrepresentable-attribute"


def test_fixup_preserves_uri_and_language_through_serialization():
    result = _book(
        '<xi:include href="sub/chapter" fragid="element(/1/1)"/>',
        {
            "sub/chapter": b'<chapter xmlns:t="urn:terms" xml:base="assets/"><part name="t:v"/></chapter>'
        },
        root='xml:lang="en"',
    )
    parsed = XdmDocument.parse(BytesIO(result.to_bytes()), base_uri=BASE + "book")
    part = parsed.root_element.children[0]
    assert part.base_uri == BASE + "sub/assets/"
    assert part.attribute(XML + "lang").string_value == ""
    assert part.in_scope_namespaces["t"] == "urn:terms"


def test_serialization_keeps_order_and_literal_cr():
    result = _book(
        'before<!--note--><?p go?><xi:include href="line" parse="text"/>after',
        {"line": b"<&\r\n"},
    )
    parsed = XdmDocument.parse(result.to_bytes(), base_uri=BASE + "book")
    assert parsed.root_element.string_value == "before<&\r\nafter"
    assert [node.kind.value for node in parsed.root_element.children] == [
        "text",
        "comment",
        "processing-instruction",
        "text",
    ]
    with pytest.raises(XIncludeAbort) as caught:
        _book(
            '<xi:include href="line" parse="text"/>',
            {"line": b"&&"},
            limits=XIncludeLimits(max_output_bytes=1),
        )
    assert caught.value.budget == "max_output_bytes"


def test_namespace_reset_for_unqualified_include_and_empty_pi():
    result = _book(
        '<xi:include href="chapter"/><?empty?>',
        {"chapter": b"<chapter/>"},
        root='xmlns="urn:book"',
    )
    assert b'xmlns=""' in result.to_bytes()
    assert b"<?empty?>" in result.to_bytes()
    parsed = XdmDocument.parse(result.to_bytes())
    chapter, instruction = parsed.root_element.children
    assert chapter.name == "chapter"
    assert instruction.target == "empty"
    assert result.origin(chapter) is None


def test_selected_element_keeps_its_own_language():
    result = _book(
        '<xi:include href="chapter"/>',
        {"chapter": b'<chapter xml:lang="fr"/>'},
        root='xml:lang="en"',
    )
    attribute = result.document.root_element.children[0].attribute(XML + "lang")
    assert attribute.string_value == "fr"
    assert result.origin(attribute).generated is None


def test_output_budget_does_not_escape_large_text_all_at_once(monkeypatch):
    def bounded_escape(value, entities):
        assert len(value) <= 16 * 1024
        return xml_escape(value, entities)

    monkeypatch.setattr(_fixup, "escape", bounded_escape)
    with pytest.raises(XIncludeAbort) as caught:
        _book(
            '<xi:include href="line" parse="text"/>',
            {"line": b"&" * 65536},
            limits=XIncludeLimits(max_output_bytes=16384),
        )
    assert caught.value.budget == "max_output_bytes"
