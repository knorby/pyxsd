"""Supported public arbitrary-XDM serialization facade."""

from __future__ import annotations

import builtins
import io
import os
import socket
import urllib.request
from pathlib import Path

import pytest

import pyxsd.xslt
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt import (
    SerializationParameters,
    XsltSerializationError,
    encode_xdm,
    serialize_xdm,
)

XHTML_NS = "http://www.w3.org/1999/xhtml"
document = XdmDocument.parse(
    f'<html xmlns="{XHTML_NS}">'
    "<head><title>t</title></head>"
    "<body><p>hello</p><br/></body></html>".encode()
)
XHTML_XML = (
    f'<html xmlns="{XHTML_NS}"><head><title>t</title></head><body><p>hello</p><br/></body></html>'
)
XHTML_LEGACY = (
    f'<html xmlns="{XHTML_NS}"><head><title>t</title></head><body><p>hello</p><br /></body></html>'
)


def test_xslt_serialization_guide_example() -> None:
    guide = Path(__file__).resolve().parents[2] / "docs" / "xslt.md"
    source = guide.read_text(encoding="utf-8")
    marker = "[example: xslt-serialization]: #\n```python\n"
    assert marker in source
    example = source.split(marker, 1)[1].split("\n```", 1)[0]
    namespace = {}
    exec(compile(example, str(guide), "exec"), namespace)
    assert namespace["text"] == "hello"
    assert namespace["encoded"] == b"\xef\xbb\xbf42"


def test_public_encoding_uses_requested_bom_and_preserves_tree():
    encoded = encode_xdm(
        (document.root,),
        {"method": "xhtml", "html_version": "5.0", "encoding": "utf-8", "byte_order_mark": True},
        result_tree=True,
    )
    assert encoded.startswith(b"\xef\xbb\xbf")


def test_xml_and_xhtml_method_versions_serialize_document() -> None:
    assert serialize_xdm((document,)) == ('<?xml version="1.0" encoding="UTF-8"?>' + XHTML_XML)
    assert encode_xdm((document,)) == (
        b'<?xml version="1.0" encoding="UTF-8"?>' + XHTML_XML.encode("utf-8")
    )
    assert (
        serialize_xdm(
            (document,), {"method": "xml", "version": "1.1", "omit_xml_declaration": True}
        )
        == XHTML_XML
    )
    for html_version in ("1.0", "1.1"):
        assert (
            serialize_xdm(
                (document,),
                {
                    "method": "xhtml",
                    "html_version": html_version,
                    "omit_xml_declaration": True,
                    "include_content_type": False,
                },
            )
            == XHTML_LEGACY
        )
    assert (
        serialize_xdm(
            (document,),
            {
                "method": "xhtml",
                "html_version": "5.0",
                "omit_xml_declaration": True,
                "include_content_type": False,
            },
        )
        == "<!DOCTYPE html>" + XHTML_LEGACY
    )


def test_html_method_and_versions_serialize_html_elements() -> None:
    html = XdmDocument.parse(b"<html><body><p>ok</p><br/></body></html>")

    assert serialize_xdm((html,), {"method": "html"}) == ("<html><body><p>ok</p><br></body></html>")
    assert serialize_xdm((html,), {"method": "html", "version": "4.01"}) == (
        "<html><body><p>ok</p><br></body></html>"
    )
    for version_key in ("html_version", "version"):
        assert serialize_xdm((html,), {"method": "html", version_key: "5.0"}) == (
            "<!DOCTYPE html><html><body><p>ok</p><br></body></html>"
        )


def test_text_json_and_adaptive_methods_use_public_facade() -> None:
    items = (XdmAtomic.string("a"), XdmAtomic.integer(2))

    assert serialize_xdm(items, {"method": "text"}) == "a 2"
    assert serialize_xdm(items, {"method": "text", "item_separator": "|"}) == "a|2"
    assert serialize_xdm(items, SerializationParameters(method="text", item_separator="|")) == "a|2"

    mapping = XdmMap([(XdmAtomic.string("k"), XdmAtomic.integer(1))])
    assert serialize_xdm((mapping,), {"method": "json"}) == '{"k":1}'
    assert encode_xdm((mapping,), {"method": "json"}) == b'{"k":1}'
    assert serialize_xdm((XdmAtomic.string("x"),), {"method": "adaptive"}) == '"x"'


def test_mapping_and_parameter_object_inputs_are_equivalent() -> None:
    mapping = {
        "method": "xhtml",
        "html-version": "5.0",
        "omit-xml-declaration": "yes",
        "include-content-type": "no",
    }
    parameters = SerializationParameters(
        method="xhtml",
        html_version="5.0",
        omit_xml_declaration=True,
        include_content_type=False,
    )
    expected = "<!DOCTYPE html>" + XHTML_LEGACY

    assert serialize_xdm((document,), mapping) == expected
    assert serialize_xdm((document,), parameters) == expected
    assert encode_xdm((document,), mapping) == expected.encode("utf-8")
    assert encode_xdm((document,), parameters) == expected.encode("utf-8")


def test_encoding_uses_requested_bom_and_encoding() -> None:
    parameters = SerializationParameters(
        method="xhtml",
        html_version="5.0",
        omit_xml_declaration=True,
        include_content_type=False,
        encoding="utf-16",
        byte_order_mark=True,
    )

    encoded = encode_xdm((document,), parameters)

    assert encoded == b"\xff\xfe" + ("<!DOCTYPE html>" + XHTML_LEGACY).encode("utf-16-le")

    plain = encode_xdm(
        (document,),
        SerializationParameters(
            method="xhtml",
            html_version="5.0",
            omit_xml_declaration=True,
            include_content_type=False,
        ),
    )
    assert not plain.startswith(b"\xef\xbb\xbf")
    assert plain == ("<!DOCTYPE html>" + XHTML_LEGACY).encode("utf-8")


def test_empty_and_multi_item_sequences() -> None:
    assert serialize_xdm(()) == ""
    assert serialize_xdm((), {"method": "text"}) == ""
    assert serialize_xdm((), {"method": "json"}) == "null"
    assert encode_xdm((), {"method": "json"}) == b"null"
    assert encode_xdm((), {"method": "xml", "byte_order_mark": True}) == b"\xef\xbb\xbf"

    items = (XdmAtomic.string("a"), XdmAtomic.integer(2))
    assert serialize_xdm(items, {"method": "xml", "omit_xml_declaration": True}) == "a 2"
    assert (
        serialize_xdm(
            items,
            {"method": "xml", "omit_xml_declaration": True, "item_separator": "|"},
        )
        == "a|2"
    )
    assert encode_xdm(items, {"method": "text"}) == b"a 2"


def test_result_tree_permits_multiple_elements_and_keeps_default_errors() -> None:
    first = XdmDocument.parse(b"<one/>").root_element
    second = XdmDocument.parse(b"<two/>").root_element
    parameters = {"omit_xml_declaration": True}

    for function in (serialize_xdm, encode_xdm):
        with pytest.raises(XsltSerializationError) as error:
            function((first, second), parameters)
        assert error.value.code == "SERE0003"

    assert serialize_xdm((first, second), parameters, result_tree=True) == "<one/><two/>"
    assert encode_xdm((first, second), parameters, result_tree=True) == b"<one/><two/>"


def test_unsupported_parameters_preserve_validation_errors() -> None:
    cases = (
        (lambda: serialize_xdm((document,), {"method": "yaml"}), "SEPM0016"),
        (lambda: serialize_xdm((document,), {"unknown-attribute": "x"}), "SEPM0016"),
        (lambda: encode_xdm((document,), {"method": "yaml"}), "SEPM0016"),
        (
            lambda: serialize_xdm((document,), {"method": "xhtml", "html_version": "4.0"}),
            "SESU0013",
        ),
        (
            lambda: serialize_xdm((document,), {"method": "html", "html_version": "3.2"}),
            "SESU0013",
        ),
        (
            lambda: encode_xdm((document,), {"encoding": "not-a-real-encoding"}),
            "SESU0007",
        ),
        (
            lambda: serialize_xdm((document,), {"normalization_form": "NFX"}),
            "SESU0011",
        ),
        (
            lambda: serialize_xdm((document,), {"omit_xml_declaration": True, "standalone": True}),
            "SEPM0009",
        ),
    )

    for action, code in cases:
        with pytest.raises(XsltSerializationError) as error:
            action()
        assert error.value.code == code

    with pytest.raises(TypeError, match="parameters must be"):
        serialize_xdm((document,), "text")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="parameters must be"):
        encode_xdm((document,), [])  # type: ignore[arg-type]


def test_serialization_errors_preserve_serializer_semantics() -> None:
    array = XdmArray([XdmAtomic.integer(1)])
    cases = (
        (
            lambda: serialize_xdm((XdmAtomic.integer(1), XdmAtomic.integer(2)), {"method": "json"}),
            "SERE0023",
        ),
        (
            lambda: encode_xdm((XdmAtomic.integer(1), XdmAtomic.integer(2)), {"method": "json"}),
            "SERE0023",
        ),
        (lambda: serialize_xdm((array,), {"method": "text"}), "SENR0001"),
        (lambda: encode_xdm((array,), {"method": "text"}), "SENR0001"),
        (
            lambda: encode_xdm(
                (XdmAtomic.string("café"),), {"method": "text", "encoding": "ascii"}
            ),
            "SERE0008",
        ),
    )

    for action, code in cases:
        with pytest.raises(XsltSerializationError) as error:
            action()
        assert error.value.code == code

    assert serialize_xdm((XdmAtomic.string("café"),), {"method": "text"}) == "café"


def test_public_serialization_performs_no_file_or_network_io(monkeypatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("serialization must not perform I/O")

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", forbidden)
        patch.setattr(io, "open", forbidden)
        patch.setattr(os, "open", forbidden)
        patch.setattr(Path, "open", forbidden)
        patch.setattr(socket, "socket", forbidden)
        patch.setattr(urllib.request, "urlopen", forbidden)
        serialized = serialize_xdm(
            (document,),
            {
                "method": "xhtml",
                "html_version": "5.0",
                "omit_xml_declaration": True,
                "include_content_type": False,
            },
        )
        encoded = encode_xdm(
            (document,),
            {"method": "xml", "encoding": "utf-8", "omit_xml_declaration": True},
        )

    assert serialized == "<!DOCTYPE html>" + XHTML_LEGACY
    assert encoded == XHTML_XML.encode("utf-8")


def test_deep_serializer_is_not_published_from_public_facade() -> None:
    assert "Serializer" not in pyxsd.xslt.__all__
    assert not hasattr(pyxsd.xslt, "Serializer")
