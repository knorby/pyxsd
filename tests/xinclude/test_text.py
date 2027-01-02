from contextlib import contextmanager
from io import BytesIO

import pytest

from pyxsd.xdm.document import parse_typed_document
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xinclude import AuthorizedResource, ResourceStream, Source, XIncludeError, compose

URI = "https://books.example/book"
ENTRY = "https://books.example/entry"
XI = "http://www.w3.org/2001/XInclude"


def _include(attributes, content=b"<chapter/>", *, version="1.1", fallback="<safe/>"):
    xml = f'<book xmlns:xi="{XI}"><xi:include {attributes}><xi:fallback>{fallback}</xi:fallback></xi:include></book>'
    return compose(Source(xml.encode(), URI), version=version, resources={ENTRY: content})


@pytest.mark.parametrize("mode", ["xml", "text/example+xml", "application/example+xml"])
def test_editions_dispatch_xml_by_type_and_suffix(mode):
    assert (
        _include(f'href="entry" parse="{mode}"').document.root_element.children[0].name == "chapter"
    )


def test_xinclude_result_supports_typed_input_copy(monkeypatch):
    composed = _include('href="entry" parse="xml"', b"<chapter>001.20</chapter>")

    def refuse(*args, **kwargs):
        raise AssertionError("XInclude structural input must not reparse empty bytes")

    monkeypatch.setattr(XdmDocument, "parse", refuse)
    for validation in ("strip", "lax"):
        fresh = parse_typed_document(composed.document, validation=validation)
        assert fresh is not composed.document
        assert fresh.root_element.local_name == "book"
        assert fresh.root_element.children[0].local_name == "chapter"
        assert fresh.root_element.children[0].string_value == "001.20"
        assert fresh.source_index.content == b""


def test_editions_switch_meaning_not_namespace():
    with pytest.raises(XIncludeError, match="parse"):
        _include('href="entry" parse="text/plain"', version="1.0")
    assert (
        _include('href="entry" parse="application/example"').document.root_element.children[0].name
        == "safe"
    )
    result = _include('href="entry" parse="text/example"', b"<&")
    assert result.document.root_element.string_value == "<&"


def test_selector_precedence_and_illegal_combinations():
    result = _include('href="entry" fragid="element(/1/1)"', b"<chapter><part/></chapter>")
    assert result.document.root_element.children[0].name == "part"
    result = _include(
        'href="entry" xpointer="element(/1)" fragid="element(/1/1)"', b"<chapter><part/></chapter>"
    )
    assert result.document.root_element.children[0].name == "chapter"
    assert "selector-conflict" in result.trace[0].warnings
    for attr in ('xpointer="a"', 'set-xml-id="a"'):
        with pytest.raises(XIncludeError, match="text"):
            _include(f'href="entry" parse="text" {attr}')


def test_literal_text_decoding_is_strict():
    result = _include('href="entry" parse="text" encoding="latin-1"', b"\xe9<&")
    assert result.document.root_element.string_value == "\xe9<&"
    for data, code in ((b"\xff", "invalid-text-encoding"), (b"\x01", "invalid-text-character")):
        with pytest.raises(XIncludeError) as caught:
            _include('href="entry" parse="text"', data)
        assert caught.value.code == code
    result = _include('href="entry" parse="text" encoding="unknown-charset"', b"ascii")
    assert result.document.root_element.children[0].name == "safe"


@pytest.mark.parametrize("encoding", ["UTF-16LE", "UTF-16BE", "UTF-32LE", "UTF-32BE"])
def test_explicit_endian_text_preserves_leading_zero_width_no_break_space(encoding):
    text = "\ufeff<t>chapter</t>"
    result = _include(f'href="entry" parse="text" encoding="{encoding}"', text.encode(encoding))
    assert result.document.root_element.string_value == text


@pytest.mark.parametrize("encoding", ["utf-16", "unrecognized-encoding"])
def test_non_mime_xml_bom_still_selects_generic_utf16(encoding):
    text = "<t>chapter</t>"
    result = _include(f'href="entry" parse="text" encoding="{encoding}"', text.encode("utf-16"))
    assert result.document.root_element.string_value == text


@pytest.mark.parametrize(
    ("attributes", "code"),
    [
        ('href="%xx" parse="application/unknown"', "invalid-uri"),
        ('href="" fragid="char=0,2" parse="text" accept="a&#10;b"', "invalid-negotiation"),
        ('xpointer="section" accept-language="en&#9;US"', "invalid-negotiation"),
    ],
)
def test_active_markup_remains_fatal_before_resource_fallback(attributes, code):
    with pytest.raises(XIncludeError) as caught:
        _include(attributes)
    assert caught.value.code == code


@pytest.mark.parametrize(
    ("fragment", "expected", "warnings"),
    [
        ("line=1,3", "b\rc\n", ()),
        ("char=1,3", "\r\n", ()),
        ("char=6,", "\n\u00e9", ()),
        ("char=99,", "", ()),
        ("line=0", "", ()),
        ("example=0,1", "a\r\nb\rc\n\u00e9", ("ignored-text-fragment",)),
        ("char=3,2", "a\r\nb\rc\n\u00e9", ("ignored-text-fragment",)),
        ("char=987654321,123456789", "a\r\nb\rc\n\u00e9", ("ignored-text-fragment",)),
        ("line=0,1;length=8", "a\r\n", ("unverified-fragment-integrity",)),
    ],
)
def test_rfc5147_ranges(fragment, expected, warnings):
    result = _include(
        f'href="entry" parse="text" fragid="{fragment}"', "a\r\nb\rc\n\u00e9".encode()
    )
    assert result.document.root_element.string_value == expected
    assert result.trace[0].warnings == warnings


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_xinclude_11_non_mime_xml_recognizes_bom_and_encoded_markup(encoding):
    xml = "<chapter>caf\u00e9</chapter>"
    result = _include('href="entry" parse="text" encoding="ascii"', xml.encode(encoding))
    assert result.document.root_element.string_value == xml


def test_xinclude_10_xml_media_without_charset_recognizes_bom():
    class Reader:
        def authorize(self, request):
            return AuthorizedResource(request.uri, request.uri)

        @contextmanager
        def open(self, grant):
            with BytesIO("<p>caf\u00e9</p>".encode("utf-16")) as stream:
                yield ResourceStream(stream, media_type="application/xml")

    source = Source(
        f'<book xmlns:xi="{XI}"><xi:include href="entry" parse="text"/></book>'.encode(), URI
    )
    result = compose(source, version="1.0", reader=Reader())
    assert result.document.root_element.string_value == "<p>caf\u00e9</p>"


def test_same_document_text_uses_original_bytes():
    xml = f'<book xmlns:xi="{XI}"><xi:include parse="text" fragid="char=0,5"><xi:fallback><safe/></xi:fallback></xi:include></book>'.encode()
    assert compose(Source(xml), version="1.1").document.root_element.string_value == "<book"
    assert (
        compose(XdmDocument.parse(xml), version="1.1").document.root_element.children[0].name
        == "safe"
    )


def test_adjacent_text_is_one_xpath_node_with_ordered_origins():
    xml = (
        f'<book xmlns:xi="{XI}">before'
        '<xi:include href="entry" parse="text" fragid="char=1,3"/>after</book>'
    )
    result = compose(Source(xml.encode(), URI), version="1.1", resources={ENTRY: b"abcd"})
    (text,) = result.document.root_element.children
    assert text.string_value == "beforebcafter"
    origin = result.origin(text)
    assert [item.result_range for item in origin.text_segments] == [(0, 6), (6, 8), (8, 13)]
    assert [item.decoded_range for item in origin.text_segments] == [None, (ENTRY, 1, 3), None]
    assert [len(item.chain) for item in origin.text_segments] == [0, 1, 0]


def test_external_xpath_text_selection_uses_coalesced_acquired_text():
    result = _include(
        'href="entry" fragid="xpath(/chapter/text()[1])"',
        f'<chapter xmlns:xi="{XI}">before<xi:include href="missing"><xi:fallback>inside</xi:fallback></xi:include>after</chapter>'.encode(),
    )
    (text,) = result.document.root_element.children
    assert text.string_value == "beforeinsideafter"
    assert [len(item.chain) for item in result.origin(text).text_segments] == [1, 2, 1]


@pytest.mark.parametrize(
    ("edition", "media", "charset", "external", "encoding", "content", "expected"),
    [
        ("1.0", "text/xml", None, None, "latin-1", b"caf\xe9", None),
        ("1.0", "text/xml", "latin-1", None, "ascii", b"caf\xe9", "caf\u00e9"),
        ("1.0", "text/plain; charset=ascii", None, None, "latin-1", b"caf\xe9", "caf\u00e9"),
        (
            "1.0",
            "application/xml",
            None,
            None,
            "utf-8",
            b'<?xml version="1.0" encoding="latin-1"?><a>caf\xe9</a>',
            '<?xml version="1.0" encoding="latin-1"?><a>caf\u00e9</a>',
        ),
        ("1.1", "text/plain; charset=iso-8859-1", None, None, "ascii", b"caf\xe9", "caf\u00e9"),
        ("1.1", "text/plain; charset=ascii", None, "latin-1", "ascii", b"caf\xe9", "caf\u00e9"),
        (
            "1.1",
            "text/plain; charset=ascii",
            None,
            None,
            "ascii",
            b"\xef\xbb\xbfcaf\xc3\xa9",
            "caf\u00e9",
        ),
        (
            "1.1",
            "application/xml;charset=ascii",
            None,
            None,
            "ascii",
            "<a>caf\u00e9</a>".encode("utf-16"),
            "<a>caf\u00e9</a>",
        ),
        (
            "1.1",
            "application/xml",
            None,
            None,
            "ascii",
            "<?xml version='1.0'?><a>caf\u00e9</a>".encode("utf-16-be"),
            "<?xml version='1.0'?><a>caf\u00e9</a>",
        ),
        ("1.1", None, None, None, "ascii", b"\xef\xbb\xbfcaf\xc3\xa9", None),
        (
            "1.1",
            None,
            None,
            None,
            "latin-1",
            b'<?xml version="1.0" encoding="utf-8"?><a>caf\xc3\xa9</a>',
            '<?xml version="1.0" encoding="utf-8"?><a>caf\u00e9</a>',
        ),
    ],
)
def test_text_resource_encoding_precedence(
    edition, media, charset, external, encoding, content, expected
):
    class Reader:
        def authorize(self, request):
            return AuthorizedResource(request.uri, request.uri)

        @contextmanager
        def open(self, grant):
            assert grant.uri == ENTRY
            with BytesIO(content) as stream:
                yield ResourceStream(
                    stream, media_type=media, charset=charset, external_encoding=external
                )

    xml = (
        f'<book xmlns:xi="{XI}"><xi:include href="entry" parse="text" encoding="{encoding}">'
        "<xi:fallback>safe</xi:fallback></xi:include></book>"
    )
    if expected is None:
        with pytest.raises(XIncludeError) as caught:
            compose(Source(xml.encode(), URI), version=edition, reader=Reader())
        assert caught.value.code == "invalid-text-encoding"
    else:
        result = compose(Source(xml.encode(), URI), version=edition, reader=Reader())
        assert result.document.root_element.string_value == expected
