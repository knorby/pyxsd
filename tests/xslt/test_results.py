"""Public result views, shapes, and in-memory result trees.

The result layer keeps the raw XDM sequence separate from any delivered tree
and never serializes or reparses it.  These tests exercise the independent
result objects and the sequence-normalization boundary directly.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from io import StringIO
from pathlib import Path
from types import MappingProxyType

import pytest
from tests.xslt.support import element_children as _element_children

import pyxsd.xslt.adapter as xslt_adapter
from pyxsd.document import Document
from pyxsd.exceptions import PyXSDError, ValidationError
from pyxsd.schema import Schema
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap
from pyxsd.xdm.nodes import NodeKind, XdmDocument
from pyxsd.xslt.errors import XsltError, XsltSerializationError
from pyxsd.xslt.results import (
    Message,
    ResultEntry,
    ResultShapeError,
    TransformationResult,
    _append_complex_content,
    _build_result_tree,
    _inferred_method,
    _NodeFactory,
)
from pyxsd.xslt.serialization import Serializer

OUT_URI = "http://example.com/result.xml"
SECONDARY_URI = "http://example.com/secondary.xml"
RAW_MAP = XdmMap.from_mapping({"k": 1})


def _error_code(exc: BaseException) -> str | None:
    return getattr(exc, "code", None)


def _factory() -> _NodeFactory:
    return _NodeFactory()


def test_document_tree_prefers_delivered_tree_and_accepts_one_raw_document() -> None:
    delivered = _document(b"<delivered/>")
    raw = _document(b"<raw/>")
    entry = ResultEntry(raw=(raw,), tree=delivered, output_uri=SECONDARY_URI)
    assert xslt_adapter._document_tree(entry) is delivered
    assert xslt_adapter._document_tree(ResultEntry(raw=(raw,))) is raw


def test_document_tree_rejects_entries_without_a_document_view() -> None:
    document = _document(b"<root/>")
    for raw in ((), (RAW_MAP,), (document, document)):
        with pytest.raises(ResultShapeError, match="not a document tree"):
            xslt_adapter._document_tree(ResultEntry(raw=raw))


def test_inferred_method_inspects_a_raw_document_element_and_is_case_sensitive() -> None:
    """A raw document node's document element selects HTML, by exact name."""
    html = ResultEntry(raw=(XdmDocument.parse(b"<html><body/></html>"),))
    assert _inferred_method(html) == "html"

    xhtml = ResultEntry(
        raw=(XdmDocument.parse(b'<html xmlns="http://www.w3.org/1999/xhtml"><body/></html>'),)
    )
    assert _inferred_method(xhtml) == "xhtml"

    # XML names are case-sensitive, so ``HTML`` is not the ``html`` method.
    upper = ResultEntry(raw=(XdmDocument.parse(b"<HTML><body/></HTML>"),))
    assert _inferred_method(upper) == "xml"

    other = ResultEntry(raw=(XdmDocument.parse(b"<root/>"),))
    assert _inferred_method(other) == "xml"


def _document(xml: bytes) -> XdmDocument:
    return XdmDocument.parse(xml)


def test_result_entry_normalizes_and_freezes_views() -> None:
    entry = ResultEntry(
        [XdmAtomic.integer(1)],
        output_uri=OUT_URI,
        serialization={"method": "xml"},
        messages=(Message("hello"),),
    )

    assert entry.raw == (XdmAtomic.integer(1),)
    assert isinstance(entry.serialization, MappingProxyType)
    assert entry.serialization["method"] == "xml"
    assert entry.serialized is None
    assert entry.messages[0].text == "hello"
    with pytest.raises(FrozenInstanceError):
        entry.output_uri = SECONDARY_URI  # type: ignore[misc]

    with pytest.raises(ValueError, match="absolute URI"):
        ResultEntry((), output_uri="relative/result.xml")
    with pytest.raises(TypeError, match="XDM items"):
        ResultEntry((1,))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="XdmDocument"):
        ResultEntry((), tree=_document(b"<x/>").root_element)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="serialized"):
        ResultEntry((), serialized=b"<x/>")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="serialization parameters"):
        ResultEntry((), serialization={"method": 1})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="messages"):
        ResultEntry((), messages=("not a message",))  # type: ignore[arg-type]


def test_transformation_result_exposes_principal_and_secondary() -> None:
    principal = ResultEntry(
        (XdmAtomic.integer(1), XdmAtomic.integer(2)),
        output_uri=OUT_URI,
        serialization={"method": "xml"},
    )
    secondary_entry = ResultEntry(
        (RAW_MAP,),
        output_uri=SECONDARY_URI,
        serialization={"method": "adaptive"},
    )
    result = TransformationResult(
        principal,
        secondary={SECONDARY_URI: secondary_entry},
        messages=(Message("note"),),
    )

    assert result.principal == (XdmAtomic.integer(1), XdmAtomic.integer(2))
    assert result.secondary[SECONDARY_URI].raw == (RAW_MAP,)
    assert isinstance(result.secondary, MappingProxyType)
    assert result.messages[0].text == "note"
    with pytest.raises(ResultShapeError, match="not a document tree"):
        _ = result.principal_tree
    with pytest.raises(FrozenInstanceError):
        result.messages = ()  # type: ignore[misc]

    document = _document(b"<result/>")
    shaped = TransformationResult(ResultEntry((document,), output_uri=OUT_URI))
    assert shaped.principal_tree is document
    with pytest.raises(ResultShapeError, match="not a document tree"):
        _ = TransformationResult(ResultEntry(())).principal_tree
    with pytest.raises(ResultShapeError, match="not a document tree"):
        _ = TransformationResult(ResultEntry((document, document))).principal_tree


@pytest.fixture
def result_target_schema() -> Schema:
    return Schema.compile(
        StringIO(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            '<xs:element name="principal" type="xs:string"/>'
            '<xs:element name="secondary" type="xs:integer"/>'
            "</xs:schema>"
        )
    )


def test_to_document_binds_the_principal_without_consuming_ancillary_results(
    result_target_schema: Schema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_serialization(*args: object, **kwargs: object) -> None:
        pytest.fail("direct result conversion serialized or wrote the result")

    monkeypatch.setattr(Serializer, "serialize", refuse_serialization)
    monkeypatch.setattr(Serializer, "write", refuse_serialization)
    principal = ResultEntry(
        (XdmAtomic.string("principal text"),),
        tree=_document(b"<principal>principal text</principal>"),
        output_uri=(tmp_path / "principal.xml").as_uri(),
    )
    secondary_uri = (tmp_path / "secondary.xml").as_uri()
    secondary = ResultEntry((RAW_MAP,), output_uri=secondary_uri)
    message = Message("retained")
    result = TransformationResult(
        principal, secondary={secondary_uri: secondary}, messages=(message,)
    )

    document = result.to_document(result_target_schema)

    assert isinstance(document, Document)
    assert document.schema is result_target_schema
    assert document.is_valid
    assert document.to_xdm().root_element.name == "principal"
    assert result.principal_entry is principal
    assert result.secondary[secondary_uri] is secondary
    assert result.messages == (message,)
    assert not list(tmp_path.iterdir())


def test_to_document_binds_the_exact_secondary_uri(result_target_schema: Schema) -> None:
    secondary = ResultEntry((_document(b"<secondary>42</secondary>"),), output_uri=SECONDARY_URI)
    other_uri = SECONDARY_URI.upper()
    other = ResultEntry((_document(b"<principal/>"),), output_uri=other_uri)
    result = TransformationResult(
        ResultEntry((RAW_MAP,)), secondary={SECONDARY_URI: secondary, other_uri: other}
    )

    document = result.to_document(result_target_schema, uri=SECONDARY_URI)

    assert isinstance(document, Document)
    assert document.schema is result_target_schema
    assert document.is_valid
    assert document.to_xdm().root_element.name == "secondary"
    assert result.secondary[SECONDARY_URI] is secondary
    assert result.secondary[other_uri] is other


def test_to_document_rejects_unknown_secondary_uri(result_target_schema: Schema) -> None:
    principal = ResultEntry((_document(b"<principal/>"),), output_uri=OUT_URI)
    result = TransformationResult(principal)

    with pytest.raises(KeyError) as caught:
        result.to_document(result_target_schema, uri=OUT_URI)

    assert caught.value.args == (OUT_URI,)


def test_to_document_rejects_a_selected_non_document(result_target_schema: Schema) -> None:
    secondary = ResultEntry((RAW_MAP,), output_uri=SECONDARY_URI)
    result = TransformationResult(
        ResultEntry((_document(b"<principal/>"),)), secondary={SECONDARY_URI: secondary}
    )

    with pytest.raises(ResultShapeError, match="secondary result is not a document tree"):
        result.to_document(result_target_schema, uri=SECONDARY_URI)


def test_to_document_rejects_a_tree_without_a_document_element(
    result_target_schema: Schema,
) -> None:
    result = TransformationResult(ResultEntry((), tree=_build_result_tree(())))

    with pytest.raises(ResultShapeError, match="principal result has no document element"):
        result.to_document(result_target_schema)


def test_to_document_rejects_a_secondary_tree_without_a_document_element(
    result_target_schema: Schema,
) -> None:
    secondary = ResultEntry((), tree=_build_result_tree(()), output_uri=SECONDARY_URI)
    result = TransformationResult(
        ResultEntry((_document(b"<principal/>"),)), secondary={SECONDARY_URI: secondary}
    )

    with pytest.raises(ResultShapeError, match="secondary result has no document element"):
        result.to_document(result_target_schema, uri=SECONDARY_URI)


def test_to_document_reports_xsd_validation_errors(result_target_schema: Schema) -> None:
    result = TransformationResult(ResultEntry((_document(b"<secondary>invalid</secondary>"),)))

    with pytest.raises(ValidationError) as caught:
        result.to_document(result_target_schema)

    assert caught.value.report.has_errors


def test_to_document_rejects_an_unsupported_schema() -> None:
    result = TransformationResult(ResultEntry((_document(b"<principal/>"),)))

    with pytest.raises(TypeError, match="Schema"):
        result.to_document(object())  # type: ignore[arg-type]


def test_transformation_result_keeps_ordered_warnings() -> None:
    result = TransformationResult(ResultEntry(()), warnings=("first", "second"))
    assert result.warnings == ("first", "second")
    with pytest.raises(TypeError, match="warnings"):
        TransformationResult(ResultEntry(()), warnings=(1,))  # type: ignore[arg-type]


def test_transformation_result_rejects_bad_secondary_entries() -> None:
    principal = ResultEntry(())
    entry = ResultEntry((), output_uri=SECONDARY_URI)

    with pytest.raises(ValueError, match="absolute URI"):
        TransformationResult(principal, secondary={"relative.xml": entry})
    with pytest.raises(TypeError, match="ResultEntry"):
        TransformationResult(principal, secondary={SECONDARY_URI: object()})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="output_uri"):
        TransformationResult(principal, secondary={OUT_URI: entry})
    with pytest.raises(TypeError, match="messages"):
        TransformationResult(principal, messages=("bad",))  # type: ignore[arg-type]


def test_build_result_tree_normalizes_atomics_documents_and_text() -> None:
    source = _document(b"<root>a<child/>b</root>")
    sequence = (
        XdmAtomic.integer(1),
        XdmAtomic.integer(2),
        source,
        XdmAtomic.string("tail"),
        XdmAtomic.string(""),
    )

    document = _build_result_tree(sequence, output_uri=OUT_URI)

    assert document.kind is NodeKind.DOCUMENT
    assert document.document_uri == OUT_URI
    assert document.base_uri == OUT_URI
    assert root_string(document) == "1 2" + "a" + "b" + "tail "
    kinds = [child.kind for child in document.children]
    assert kinds == [NodeKind.TEXT, NodeKind.ELEMENT, NodeKind.TEXT]
    assert document.root_element.name == "root"
    assert document.document_order >= 0
    assert document.children[0].document_order >= 0


def root_string(document: XdmDocument) -> str:
    return "".join(child.string_value for child in document.children)


def test_build_result_tree_handles_empty_and_adjacent_text() -> None:
    empty = _build_result_tree((), output_uri=None)
    assert empty.children == ()
    assert empty.document_uri is None

    first = _document(b"<one>a</one>")
    second = _document(b"<two>b</two>")
    document = _build_result_tree((first, second))
    assert [child.local_name for child in _element_children(document)] == ["one", "two"]

    text = _build_result_tree(
        (XdmAtomic.string("a"), XdmAtomic.string("b")),
        output_uri=OUT_URI,
    )
    assert len(text.children) == 1
    assert text.children[0].string_value == "a b"


def test_build_result_tree_rejects_function_items_and_bad_nodes() -> None:
    with pytest.raises(XsltError) as error:
        _build_result_tree((XdmMap.from_mapping({"k": 1}),))
    assert _error_code(error.value) == "XTDE0450"

    flattened = _build_result_tree((XdmArray([1]),))
    assert flattened.children[0].string_value == "1"

    attribute = _document(b"<x a='1'/>").root_element.attributes[0]
    with pytest.raises(XsltError) as error:
        _build_result_tree((attribute,))
    assert _error_code(error.value) == "XTDE0420"

    namespace = _document(b"<x xmlns:p='urn:p'/>").root_element.namespace_nodes[0]
    with pytest.raises(XsltError) as error:
        _build_result_tree((namespace,))
    assert _error_code(error.value) == "XTDE0420"


def test_element_content_requires_attributes_first() -> None:
    factory = _factory()
    element = factory.element("{urn:test}item")
    text = factory.text("value")
    attribute = _document(b"<x a='1'/>").root_element.attributes[0]

    with pytest.raises(XsltError) as error:
        _append_complex_content(factory, element, (text, attribute), allow_attributes=True)
    assert _error_code(error.value) == "XTDE0410"

    other = factory.element("{urn:test}other")
    _append_complex_content(factory, other, (attribute,), allow_attributes=True)
    assert other.attributes[0].string_value == "1"


def test_result_shape_error_is_a_pyxsd_error() -> None:
    error = ResultShapeError("no tree")

    assert isinstance(error, PyXSDError)
    assert "no tree" in str(error)


def test_message_carries_its_content_document() -> None:
    """A message's value is the document node its constructor builds."""
    content = _build_result_tree((XdmAtomic.string("text"),))
    message = Message("text", code="XTMM9000", content=content)

    assert message.content is content
    assert message.content.string_value == "text"


def test_message_is_immutable() -> None:
    message = Message("text", code="XTMM9000")

    assert message.terminate is False
    with pytest.raises(FrozenInstanceError):
        message.text = "changed"  # type: ignore[misc]


def test_message_validation_branches() -> None:
    with pytest.raises(TypeError, match="message text"):
        Message(1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="message code"):
        Message("x", code=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="message uri"):
        Message("x", uri=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="terminate"):
        Message("x", terminate="no")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="message content"):
        Message("x", content="<doc/>")  # type: ignore[arg-type]


def test_result_entry_rejects_empty_uri_and_bad_parameter_mapping() -> None:
    with pytest.raises(ValueError, match="non-empty absolute URI"):
        ResultEntry((), output_uri="")
    with pytest.raises(TypeError, match="serialization parameters"):
        ResultEntry((), serialization=[])  # type: ignore[arg-type]


def test_transformation_result_rejects_bad_container_types() -> None:
    with pytest.raises(TypeError, match="principal_entry"):
        TransformationResult(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="secondary results"):
        TransformationResult(ResultEntry(()), secondary=[])  # type: ignore[arg-type]


def test_namespace_prefixes_and_namespace_nodes_are_preserved() -> None:
    source = _document(b"<p:root xmlns:p='urn:p' a='1'><p:child/></p:root>")
    document = _build_result_tree((source.root_element,))
    root = document.root_element

    assert root.name == "{urn:p}root"
    assert root.prefix == "p"
    assert any(node.prefix == "p" for node in root.namespace_nodes)
    assert root.attributes[0].string_value == "1"
    assert _element_children(root)[0].name == "{urn:p}child"

    factory = _factory()
    namespaced = factory.element(
        "{urn:default}element",
        namespaces={"": "urn:default"},
        attributes=(("{urn:default}attr", "v"),),
    )
    assert namespaced.prefix == ""
    assert namespaced.attributes[0].prefix == "ns1"
    assert {node.prefix: node.string_value for node in namespaced.namespace_nodes}[
        "ns1"
    ] == "urn:default"

    factory = _factory()
    prefixed = factory.element(
        "{urn:p}other",
        namespaces={"p": "urn:p"},
    )
    assert prefixed.prefix == "p"


def test_comment_pi_and_namespace_content_branches() -> None:
    source = _document(b"<root><!--c--><?pi?><child xmlns:p='urn:p'/></root>")
    comment = source.root_element.children[0]
    instruction = source.root_element.children[1]
    namespace = source.root_element.children[2].namespace_nodes[0]
    document = _build_result_tree((source.root_element,))
    root = document.root_element

    assert [child.kind for child in root.children] == [
        NodeKind.COMMENT,
        NodeKind.PROCESSING_INSTRUCTION,
        NodeKind.ELEMENT,
    ]

    factory = _factory()
    element = factory.element("root")
    _append_complex_content(
        factory,
        element,
        (namespace, comment, instruction),
        allow_attributes=True,
    )
    p_namespace = element.namespace_node("p")
    assert p_namespace is not None
    assert p_namespace.prefix == "p"
    assert element.children[0].kind is NodeKind.COMMENT
    assert element.children[1].kind is NodeKind.PROCESSING_INSTRUCTION


def test_namespaced_element_without_a_bound_prefix_gets_a_default_binding() -> None:
    factory = _factory()
    element = factory.element("{urn:unbound}name")

    assert element.prefix == ""
    assert element.in_scope_namespaces[""] == "urn:unbound"
    assert any(
        node.prefix == "" and node.string_value == "urn:unbound" for node in element.namespace_nodes
    )


def test_constructed_and_cloned_annotations_are_preserved() -> None:
    from pyxsd.xdm.nodes import XdmAnnotation

    factory = _factory()
    element = factory.element("{urn:x}item", attributes=(("a", "1"),))
    text = factory.text("value")

    assert element.annotation.type_name == "{http://www.w3.org/2001/XMLSchema}untyped"
    assert element.attributes[0].annotation.type_name == (
        "{http://www.w3.org/2001/XMLSchema}untypedAtomic"
    )
    assert text.annotation.type_name == ("{http://www.w3.org/2001/XMLSchema}untypedAtomic")

    source = _document(b"<typed/>").root_element
    source._apply_occurrence_annotation(XdmAnnotation("urn:type", False))
    clone = _build_result_tree((source,)).root_element
    assert clone.annotation is source.annotation


def test_namespace_prefix_generation_and_collision() -> None:
    from pyxsd.xslt.results import _prefix_for

    assert _prefix_for("urn:missing", {}) is None

    factory = _factory()
    collided = factory.element(
        "{urn:new}element",
        namespaces={"": "urn:other", "ns1": "urn:other-two"},
    )
    assert collided.prefix == "ns2"
    assert collided.in_scope_namespaces["ns2"] == "urn:new"

    factory = _factory()
    occupied_default = factory.element(
        "{urn:new}element",
        namespaces={"": "urn:occupied"},
    )
    assert occupied_default.prefix == "ns1"
    assert occupied_default.in_scope_namespaces["ns1"] == "urn:new"


def test_principal_and_secondary_serialize_with_independent_parameters() -> None:
    principal = ResultEntry(
        (_document(b"<principal>text</principal>"),),
        output_uri=OUT_URI,
        serialization={"method": "xml"},
    )
    secondary = ResultEntry(
        (_document(b"<secondary>text</secondary>"),),
        output_uri=SECONDARY_URI,
        serialization={"method": "text"},
    )
    result = TransformationResult(principal, secondary={SECONDARY_URI: secondary})

    assert (result.serialize() or "").startswith('<?xml version="1.0"')
    assert result.serialize(SECONDARY_URI) == "text"


def test_invalid_secondary_parameters_cannot_change_the_principal_serialization() -> None:
    principal = ResultEntry(
        (_document(b"<principal/>"),),
        output_uri=OUT_URI,
        serialization={"method": "xml", "omit-xml-declaration": "yes"},
    )
    secondary = ResultEntry(
        (_document(b"<secondary/>"),),
        output_uri=SECONDARY_URI,
        serialization={"method": "xml"},
    )
    result = TransformationResult(principal, secondary={SECONDARY_URI: secondary})
    assert result.serialize() == "<principal/>"

    bad_secondary = ResultEntry(
        (_document("<secondary><!--caf\u00e9--></secondary>".encode()),),
        output_uri=SECONDARY_URI,
        serialization={"method": "xml", "encoding": "ascii"},
    )
    bad_result = TransformationResult(principal, secondary={SECONDARY_URI: bad_secondary})
    with pytest.raises(XsltSerializationError):
        bad_result.serialize(SECONDARY_URI)
    assert bad_result.serialize() == "<principal/>"


def test_result_entry_legacy_flag_is_typed() -> None:
    with pytest.raises(TypeError, match="legacy"):
        ResultEntry((), legacy="yes")  # type: ignore[arg-type]


def test_default_output_method_is_xml_for_a_non_html_root() -> None:
    entry = ResultEntry(
        (_document(b"<root/>"),),
        output_uri=OUT_URI,
        serialization={},
    )
    result = TransformationResult(entry)
    assert result.serialize() == ('<?xml version="1.0" encoding="UTF-8"?><root/>')


def test_default_output_method_skips_atomic_and_non_element_items() -> None:
    entry = ResultEntry(
        (XdmAtomic.string("text"), XdmAtomic.integer(2)),
        output_uri=OUT_URI,
        serialization={},
    )
    assert TransformationResult(entry).serialize() == (
        '<?xml version="1.0" encoding="UTF-8"?>text 2'
    )
