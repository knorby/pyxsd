"""Contract tests for grounded XDM nodes and source provenance.

The node layer parses the original XML itself rather than relying on the
lossy public XPath projection: comments, processing instructions, namespace
bindings, base/document URIs, identity, document order, annotations, and
source locations all survive.  These tests are corpus-independent and cover
every new statement and branch in ``pyxsd.xdm.nodes``.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation, PathStep
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.source_spans import SourceIndex, SourceSpan
from pyxsd.xdm import XdmAtomic, as_xdm
from pyxsd.xdm.nodes import (
    NodeKind,
    XdmAnnotation,
    XdmAnnotations,
    XdmDocument,
    XdmNode,
)
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

XSD_NS = "http://www.w3.org/2001/XMLSchema"
XML_NS = "http://www.w3.org/XML/1998/namespace"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
UNTYPED = f"{{{XSD_NS}}}untyped"
UNTYPED_ATOMIC = f"{{{XSD_NS}}}untypedAtomic"


def _write(tmp_path: Path, content: bytes, name: str = "doc.xml") -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


def _parse_indexed(
    tmp_path: Path, content: bytes, name: str = "doc.xml", **kwargs: Any
) -> tuple[Path, SourceIndex, XdmDocument]:
    path = _write(tmp_path, content, name)
    index = SourceIndex(str(path), content)
    return path, index, XdmDocument.parse(path, source_index=index, **kwargs)


# ---------------------------------------------------------------------------
# Node kinds, identity, provenance


def test_all_node_kinds_identity_and_provenance(tmp_path: Path) -> None:
    content = (
        b'<?xml version="1.0"?>\n'
        b"<!--before-->\n"
        b"<?top data?>\n"
        b'<root xmlns="urn:test" attr="A">'
        b"<child>value</child>"
        b"<!--inside-->"
        b"<?inner payload?>"
        b"<tail>t</tail>"
        b"</root>\n"
        b"<!--after-->"
    )
    path, index, doc = _parse_indexed(tmp_path, content)

    assert [child.kind for child in doc.children] == [
        NodeKind.COMMENT,
        NodeKind.PROCESSING_INSTRUCTION,
        NodeKind.ELEMENT,
        NodeKind.COMMENT,
    ]
    assert {child.kind for child in doc.children} >= {
        NodeKind.ELEMENT,
        NodeKind.COMMENT,
        NodeKind.PROCESSING_INSTRUCTION,
    }
    assert doc.kind is NodeKind.DOCUMENT
    assert isinstance(doc, XdmNode)
    assert doc.root_element is doc.root_element
    assert doc.root_element is doc.children[2]
    assert doc.source_index is index

    child = doc.root_element.children[0]
    expected_path = (
        PathStep("{urn:test}root", 1),
        PathStep("{urn:test}child", 1),
    )
    assert child.source_location() == IssueLocation(str(path), expected_path)
    expected_span = SourceSpan(
        content.index(b"<child>"),
        content.index(b"</child>") + len(b"</child>"),
    )
    assert child.source_span() == expected_span
    assert index.extract(expected_path) == b"<child>value</child>"

    assert doc.children[0].string_value == "before"
    assert doc.children[1].target == "top"
    assert doc.children[1].string_value == "data"
    assert doc.children[1].name == "top"
    assert doc.children[3].string_value == "after"
    assert doc.root_element.children[1].string_value == "inside"
    assert doc.root_element.children[2].target == "inner"
    assert doc.root_element.children[2].string_value == "payload"

    assert doc.root_element.name == "{urn:test}root"
    assert doc.root_element.local_name == "root"
    assert doc.root_element.namespace_uri == "urn:test"
    assert doc.root_element.prefix == ""
    assert as_xdm(doc.root_element) == (doc.root_element,)
    assert doc.root_element.node_id != child.node_id


def test_dtd_id_idref_and_xml_id_annotations(tmp_path: Path) -> None:
    content = (
        b"<!DOCTYPE r ["
        b"<!ELEMENT r (item*)>"
        b"<!ELEMENT item EMPTY>"
        b"<!ATTLIST item id ID #REQUIRED ref IDREF #IMPLIED refs IDREFS #IMPLIED"
        b" label CDATA #IMPLIED>"
        b"]>"
        b'<r><item id="a" ref="b" refs="a b" label="x"/>'
        b'<item xml:id="b" id="c"/></r>'
    )
    doc = XdmDocument.parse(content)
    items = [child for child in doc.root_element.children if child.kind is NodeKind.ELEMENT]
    first, second = items

    kinds = {attribute.local_name: attribute.annotation.id_kind for attribute in first.attributes}
    assert kinds["id"] == "ID"
    assert kinds["ref"] == "IDREF"
    assert kinds["refs"] == "IDREFS"
    assert kinds["label"] is None
    second_kinds = {attribute.name: attribute.annotation.id_kind for attribute in second.attributes}
    assert second_kinds[f"{{{XML_NS}}}id"] == "ID"
    assert second_kinds["id"] == "ID"


def test_dtd_internal_comments_and_pis_are_not_nodes(tmp_path: Path) -> None:
    content = (
        b"<!DOCTYPE r [<!--dtd comment--><?dtd pi?>"
        b'<!ENTITY e "x<!--entity--><?entity pi?>y">]>'
        b"<r>&e;</r>"
        b"<!--document comment-->"
        b"<?document pi?>"
    )
    doc = XdmDocument.parse(content)

    assert [child.kind for child in doc.children] == [
        NodeKind.ELEMENT,
        NodeKind.COMMENT,
        NodeKind.PROCESSING_INSTRUCTION,
    ]
    assert [child.string_value for child in doc.children] == ["xy", "document comment", "pi"]
    assert doc.children[1].string_value == "document comment"
    assert doc.children[2].target == "document"
    assert doc.children[2].string_value == "pi"

    root = doc.root_element
    assert [child.kind for child in root.children] == [
        NodeKind.TEXT,
        NodeKind.COMMENT,
        NodeKind.PROCESSING_INSTRUCTION,
        NodeKind.TEXT,
    ]
    assert [child.string_value for child in root.children] == ["x", "entity", "pi", "y"]
    assert root.children[1].string_value == "entity"
    assert root.children[2].target == "entity"
    assert root.children[2].string_value == "pi"

    assert all(child.string_value != "dtd comment" for child in doc.descendants)
    assert all(child.target != "dtd" for child in doc.descendants)
    assert doc.descendants[0] is root
    descendant_orders = [node.document_order for node in doc.descendants]
    assert descendant_orders == sorted(descendant_orders)


def test_comments_text_attributes_and_processing_instructions(tmp_path: Path) -> None:
    content = b'<r a="1" xmlns:p="urn:p" p:b="2"><p:e p:c="3">text</p:e></r>'
    _, _, doc = _parse_indexed(tmp_path, content)
    root = doc.root_element

    assert root.name == "r"
    assert [attribute.name for attribute in root.attributes] == ["a", "{urn:p}b"]
    assert [attribute.string_value for attribute in root.attributes] == ["1", "2"]
    assert root.attribute("a") is root.attributes[0]
    assert root.attribute("missing") is None
    assert all(attribute.parent is root for attribute in root.attributes)
    assert all(attribute.children == () for attribute in root.attributes)
    assert all(attribute.descendants == () for attribute in root.attributes)

    child = root.children[0]
    assert child.name == "{urn:p}e"
    assert child.prefix == "p"
    assert child.local_name == "e"
    assert child.namespace_uri == "urn:p"
    assert child.string_value == "text"
    assert child.children[0].kind is NodeKind.TEXT
    assert child.children[0].parent is child
    assert child.children[0].string_value == "text"

    in_scope = root.in_scope_namespaces
    assert in_scope["p"] == "urn:p"
    assert in_scope["xml"] == XML_NS
    assert [node.prefix for node in root.namespace_nodes] == ["p", "xml"]
    assert root.namespace_node("p") is root.namespace_nodes[0]
    assert root.namespace_node("missing") is None
    namespace = root.namespace_node("p")
    assert namespace is not None
    assert namespace.kind is NodeKind.NAMESPACE
    assert namespace.parent is root
    assert namespace.name == "p"
    assert namespace.local_name == "p"
    assert namespace.prefix == "p"
    assert namespace.namespace_uri is None
    assert namespace.namespace_binding == "urn:p"
    assert namespace.bound_uri == "urn:p"
    assert namespace.base_uri is None
    assert namespace.document_uri is None
    assert namespace.owner_document_uri == doc.document_uri
    assert namespace.string_value == "urn:p"
    assert namespace.children == ()
    assert namespace.attributes == ()
    assert namespace.namespace_nodes == ()
    assert root.namespace_binding is None

    assert root.children[0].annotations == XdmAnnotation(UNTYPED, False)
    assert root.attributes[0].annotations == XdmAnnotation(UNTYPED_ATOMIC, None)
    assert child.children[0].annotations == XdmAnnotation(UNTYPED_ATOMIC, None)
    assert namespace.annotations == XdmAnnotation(None, None)
    assert namespace.annotation is namespace.annotations


def test_namespace_declarations_and_prefix_rebinding(tmp_path: Path) -> None:
    content = (
        b'<r xmlns:a="urn:one" xmlns="urn:def" xmlns:z="urn:z">'
        b'<a:c xmlns:a="urn:two" xmlns:b="urn:b"><a:d/></a:c>'
        b'<u xmlns=""><v/></u>'
        b"</r>"
    )
    _, _, doc = _parse_indexed(tmp_path, content)
    root = doc.root_element
    assert root.name == "{urn:def}r"

    assert dict(root.in_scope_namespaces) == {
        "": "urn:def",
        "a": "urn:one",
        "z": "urn:z",
        "xml": XML_NS,
    }
    assert dict(root.namespace_declarations) == {
        "": "urn:def",
        "a": "urn:one",
        "z": "urn:z",
    }

    child = root.children[0]
    assert child.name == "{urn:two}c"
    assert dict(child.in_scope_namespaces) == {
        "": "urn:def",
        "a": "urn:two",
        "b": "urn:b",
        "z": "urn:z",
        "xml": XML_NS,
    }
    assert dict(child.namespace_declarations) == {"a": "urn:two", "b": "urn:b"}
    assert {node.prefix: node.namespace_binding for node in child.namespace_nodes} == {
        "": "urn:def",
        "a": "urn:two",
        "b": "urn:b",
        "z": "urn:z",
        "xml": XML_NS,
    }
    assert child.namespace_node("a") is not None
    assert child.namespace_node("a").namespace_binding == "urn:two"  # type: ignore[union-attr]
    assert root.namespace_node("a") is not None
    assert root.namespace_node("a").namespace_binding == "urn:one"  # type: ignore[union-attr]
    assert child.children[0].name == "{urn:two}d"

    default_namespace = root.namespace_node("")
    assert default_namespace is not None
    assert default_namespace.name is None
    assert default_namespace.local_name is None
    assert default_namespace.prefix == ""
    assert default_namespace.namespace_uri is None
    assert default_namespace.namespace_binding == "urn:def"
    assert all(node.namespace_uri is None for node in child.namespace_nodes)

    undeclared = root.children[1]
    assert undeclared.name == "u"
    assert undeclared.in_scope_namespaces.get("") is None
    assert undeclared.namespace_node("") is None
    assert undeclared.namespace_declarations == (("", None),)
    assert undeclared.children[0].name == "v"
    assert undeclared.children[0].namespace_declarations == ()


def test_copied_elements_own_distinct_namespace_nodes() -> None:
    from pyxsd.xslt.runtime.builder import _NodeFactory

    source = XdmDocument.parse(
        b'<r xmlns="urn:def" xmlns:p="urn:p"><a xmlns:q="urn:q" p:x="1"><b/></a></r>'
    )
    factory = _NodeFactory()
    copied = factory.clone(source.root_element, parent=None, deep=True)
    assert copied is not source.root_element
    assert copied.document is not source

    for source_element, copied_element in zip(
        (
            source.root_element,
            source.root_element.children[0],
            source.root_element.children[0].children[0],
        ),
        (copied, copied.children[0], copied.children[0].children[0]),
        strict=True,
    ):
        assert copied_element.namespace_nodes
        assert all(node.parent is copied_element for node in copied_element.namespace_nodes)
        assert all(
            node not in source_element.namespace_nodes for node in copied_element.namespace_nodes
        )
        prefixes = [node.prefix for node in copied_element.namespace_nodes]
        assert len(prefixes) == len(set(prefixes))
    assert {node.prefix: node.namespace_binding for node in copied.namespace_nodes} == {
        "": "urn:def",
        "p": "urn:p",
        "xml": XML_NS,
    }


def test_disable_output_escaping_must_be_a_boolean() -> None:
    from pyxsd.xslt.runtime.builder import _NodeFactory

    factory = _NodeFactory()
    assert factory.text("raw", disable_output_escaping=True).disable_output_escaping is True
    with pytest.raises(TypeError, match="disable_output_escaping must be a boolean"):
        factory.text("raw", disable_output_escaping=1)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Annotations, typed values, string values


def test_annotations_and_typed_values(tmp_path: Path) -> None:
    content = (
        b'<r xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
        b' xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:p="urn:p">'
        b"<u>x</u>"
        b'<n xsi:nil="true"/>'
        b'<f xsi:nil="false">v</f>'
        b'<g xsi:nil="maybe"/>'
        b'<i xsi:type="xs:integer">42</i>'
        b'<s xsi:type="xs:string">v</s>'
        b'<q xsi:type="xs:QName">a</q>'
        b'<c xsi:type="p:Custom">z</c>'
        b'<d xmlns="urn:d" xsi:type="T2"/>'
        b'<e xmlns="" xsi:type="T3"/>'
        b'<m xsi:type="missing:T4"/>'
        b"<!--comment-->"
        b"<?pi data?>"
        b"</r>"
    )
    _, _, doc = _parse_indexed(tmp_path, content)
    root = doc.root_element
    children = {child.name: child for child in root.children if child.kind is NodeKind.ELEMENT}

    assert XdmAnnotations is XdmAnnotation
    assert doc.annotation is doc.annotations
    assert doc.annotation == XdmAnnotation(None, None)
    assert doc.type_name is None
    assert doc.nilled is None
    assert root.annotation is root.annotations
    assert root.annotation.actual_type == UNTYPED
    assert root.annotations == XdmAnnotation(UNTYPED, False)
    assert root.annotation.validity == "not-validated"
    assert root.annotation.governing_declaration is None
    assert not root.nilled
    assert root.type_name == UNTYPED

    untyped = children["u"]
    assert untyped.annotations == XdmAnnotation(UNTYPED, False)
    assert untyped.annotation.actual_type == UNTYPED
    assert untyped.annotation.xsi_type is None
    assert untyped.annotation.nil_lexical is None
    assert not untyped.annotation.nil_declared
    assert untyped.typed_value == (XdmAtomic.untyped_atomic("x"),)
    assert untyped.children[0].typed_value == (XdmAtomic.untyped_atomic("x"),)

    nilled = children["n"]
    assert nilled.annotations == XdmAnnotation(
        UNTYPED, False, nil_lexical="true", nil_declared=True
    )
    assert not nilled.nilled
    assert nilled.type_name == UNTYPED
    assert nilled.annotation.nil_declared
    assert nilled.annotation.nil_lexical == "true"
    assert nilled.typed_value == (XdmAtomic.untyped_atomic(""),)

    not_nilled = children["f"]
    assert not not_nilled.nilled
    assert not not_nilled.annotation.nil_declared
    assert not_nilled.annotation.nil_lexical == "false"
    assert not_nilled.typed_value == (XdmAtomic.untyped_atomic("v"),)

    invalid_nil = children["g"]
    assert not invalid_nil.nilled
    assert not invalid_nil.annotation.nil_declared
    assert invalid_nil.annotation.nil_lexical == "maybe"
    assert invalid_nil.typed_value == (XdmAtomic.untyped_atomic(""),)

    integer = children["i"]
    assert integer.annotations == XdmAnnotation(UNTYPED, False, xsi_type=f"{{{XSD_NS}}}integer")
    assert integer.annotation.actual_type == UNTYPED
    assert integer.typed_value == (XdmAtomic.untyped_atomic("42"),)

    string = children["s"]
    assert string.annotations == XdmAnnotation(UNTYPED, False, xsi_type=f"{{{XSD_NS}}}string")
    assert string.typed_value == (XdmAtomic.untyped_atomic("v"),)

    qname = children["q"]
    assert qname.annotations == XdmAnnotation(UNTYPED, False, xsi_type=f"{{{XSD_NS}}}QName")
    assert qname.typed_value == (XdmAtomic.untyped_atomic("a"),)

    custom = children["c"]
    assert custom.annotations == XdmAnnotation(UNTYPED, False, xsi_type="{urn:p}Custom")
    assert custom.typed_value == (XdmAtomic.untyped_atomic("z"),)

    defaulted = children["{urn:d}d"]
    assert defaulted.annotations == XdmAnnotation(UNTYPED, False, xsi_type="{urn:d}T2")
    assert defaulted.typed_value == (XdmAtomic.untyped_atomic(""),)

    no_default = children["e"]
    assert no_default.annotations == XdmAnnotation(UNTYPED, False, xsi_type="T3")
    assert no_default.typed_value == (XdmAtomic.untyped_atomic(""),)

    unbound = children["m"]
    assert unbound.annotations == XdmAnnotation(UNTYPED, False, xsi_type="missing:T4")
    assert unbound.typed_value == (XdmAtomic.untyped_atomic(""),)

    attribute = root.attribute("xmlns:xs")
    assert attribute is None  # namespace declarations are never attributes
    typed_attribute = nilled.attribute(f"{{{XSI_NS}}}nil")
    assert typed_attribute is not None
    assert typed_attribute.annotations == XdmAnnotation(UNTYPED_ATOMIC, None)
    assert typed_attribute.type_name == UNTYPED_ATOMIC
    assert typed_attribute.nilled is None
    assert typed_attribute.typed_value == (XdmAtomic.untyped_atomic("true"),)

    text = untyped.children[0]
    assert text.annotations == XdmAnnotation(UNTYPED_ATOMIC, None)
    assert text.type_name == UNTYPED_ATOMIC
    assert text.nilled is None
    assert text.typed_value == (XdmAtomic.untyped_atomic("x"),)

    comment = next(child for child in root.children if child.kind is NodeKind.COMMENT)
    instruction = next(
        child for child in root.children if child.kind is NodeKind.PROCESSING_INSTRUCTION
    )
    namespace = root.namespace_node("p")
    assert namespace is not None
    for absent in (comment, instruction, namespace):
        assert absent.annotations == XdmAnnotation(None, None)
        assert absent.type_name is None
        assert absent.nilled is None
        assert absent.annotation.actual_type is None
    assert comment.typed_value == (XdmAtomic.string("comment"),)
    assert instruction.typed_value == (XdmAtomic.string("data"),)
    assert namespace.typed_value == (XdmAtomic.string("urn:p"),)


def test_string_values_merge_character_data(tmp_path: Path) -> None:
    content = b"<r>a<!--c-->b<![CDATA[c]]><x>d</x>e</r>"
    _, _, doc = _parse_indexed(tmp_path, content)
    root = doc.root_element

    assert [child.kind for child in root.children] == [
        NodeKind.TEXT,
        NodeKind.COMMENT,
        NodeKind.TEXT,
        NodeKind.ELEMENT,
        NodeKind.TEXT,
    ]
    assert [child.string_value for child in root.children] == ["a", "c", "bc", "d", "e"]
    assert root.string_value == "abcde"
    assert doc.string_value == "abcde"
    assert doc.typed_value == (XdmAtomic.untyped_atomic("abcde"),)
    assert root.children[2].string_value == "bc"

    entity_path, _, entity_doc = _parse_indexed(tmp_path, b"<r>a&amp;b</r>", name="entity.xml")
    assert entity_path.exists()
    entity_root = entity_doc.root_element
    assert len(entity_root.children) == 1
    assert entity_root.children[0].kind is NodeKind.TEXT
    assert entity_root.string_value == "a&b"

    _, _, empty_doc = _parse_indexed(tmp_path, b"<r/>", name="empty.xml")
    assert empty_doc.root_element.string_value == ""
    assert empty_doc.root_element.children == ()
    assert empty_doc.root_element.typed_value == (XdmAtomic.untyped_atomic(""),)


# ---------------------------------------------------------------------------
# Base and document URIs


def test_base_and_document_uris(tmp_path: Path) -> None:
    content = (
        b'<r xml:base="http://example.com/a/">t'
        b'<c xml:base="b"/><d xml:base=""/>'
        b'<e xml:base="http://other/x"/></r>'
    )
    _, _, doc = _parse_indexed(tmp_path, content, document_uri="http://example.com/root.xml")
    root = doc.root_element
    assert doc.document_uri == "http://example.com/root.xml"
    assert doc.base_uri == "http://example.com/root.xml"
    assert root.base_uri == "http://example.com/a/"
    assert root.children[0].base_uri == "http://example.com/a/"
    assert root.children[1].base_uri == "http://example.com/a/b"
    assert root.children[2].base_uri == "http://example.com/a/"
    assert root.children[3].base_uri == "http://other/x"
    assert root.attribute(f"{{{XML_NS}}}base") is root.attributes[0]
    assert root.attributes[0].base_uri == "http://example.com/a/"
    namespace = root.namespace_nodes[0]
    assert namespace.base_uri is None
    assert namespace.document_uri is None
    assert namespace.owner_document_uri == "http://example.com/root.xml"
    assert root.children[0].document_uri is None
    assert root.children[0].owner_document_uri == "http://example.com/root.xml"

    _, _, explicit_base = _parse_indexed(
        tmp_path,
        content,
        name="explicit.xml",
        document_uri="http://example.com/root.xml",
        base_uri="http://base/",
    )
    assert explicit_base.base_uri == "http://base/"
    assert explicit_base.document_uri == "http://example.com/root.xml"

    path = _write(tmp_path, b"<r/>", "path.xml")
    path_doc = XdmDocument.parse(path)
    assert path_doc.document_uri == path.resolve().as_uri()

    no_base = XdmDocument.parse(b"<r><c/></r>")
    assert no_base.base_uri is None
    assert no_base.root_element.base_uri is None
    assert no_base.root_element.children[0].base_uri is None

    relative = XdmDocument.parse(b'<r xml:base="rel"><c/></r>')
    assert relative.root_element.base_uri == "rel"
    assert relative.root_element.children[0].base_uri == "rel"


# ---------------------------------------------------------------------------
# Navigation and document order


def test_navigation_identity_and_document_order(tmp_path: Path) -> None:
    content = b'<r z="1"><a/><a/><b>t<c/></b></r>'
    path, index, doc = _parse_indexed(tmp_path, content)
    root = doc.root_element
    first, second, wrapper = root.children
    text = wrapper.children[0]
    child = wrapper.children[1]

    identified = (doc, root, first, second, wrapper, child)
    assert doc.node_id == 0
    assert len({node.node_id for node in identified}) == len(identified)
    assert doc.children[0] is root
    assert root.children[0] is first
    assert root.children[0] is root.children[0]

    assert first.following_sibling is second
    assert second.preceding_sibling is first
    assert first.next_sibling is second
    assert second.previous_sibling is first
    assert wrapper.following_sibling is None
    assert first.preceding_sibling is None
    assert first.next_sibling is second
    assert second.previous_sibling is first
    assert root.following_sibling is None
    assert root.preceding_sibling is None
    assert root.attributes[0].following_sibling is None
    assert root.attributes[0].preceding_sibling is None

    assert first.ancestors == (root, doc)
    assert child.ancestors == (wrapper, root, doc)
    assert first.descendants == ()
    assert wrapper.descendants == (text, child)
    assert root.descendants == (first, second, wrapper, text, child)
    assert root.root is doc
    assert child.root is doc
    assert root.document is doc
    assert child.document is doc
    assert doc.root is doc
    assert doc.document is doc

    assert root.document_order < root.namespace_nodes[0].document_order
    assert root.namespace_nodes[0].document_order < root.attributes[0].document_order
    assert root.attributes[0].document_order < first.document_order
    assert first.document_order < second.document_order
    assert second.document_order < wrapper.document_order
    assert wrapper.document_order < text.document_order
    assert text.document_order < child.document_order
    assert doc.document_order == 0

    assert first.compare_document_order(first) == 0
    assert first.compare_document_order(second) < 0
    assert second.compare_document_order(first) > 0
    assert first.is_before(second)
    assert second.is_after(first)
    assert not first.is_before(first)
    assert not first.is_after(first)
    assert not first.is_before(object())
    assert not first.is_after(object())
    assert first.compare_document_order(object()) is None  # type: ignore[arg-type]

    other_path = _write(tmp_path, b"<r/>", "other.xml")
    other = XdmDocument.parse(other_path)
    assert first.compare_document_order(other.root_element) is None
    assert not first.is_before(other.root_element)
    assert not first.is_after(other.root_element)

    assert first.source_location() == IssueLocation(str(path), (PathStep("r", 1), PathStep("a", 1)))
    assert second.source_location() == IssueLocation(
        str(path), (PathStep("r", 1), PathStep("a", 2))
    )
    assert index.extract((PathStep("r", 1), PathStep("a", 2))) == b"<a/>"
    assert first.source_span() == SourceSpan(
        content.index(b"<a/>"),
        content.index(b"<a/>") + len(b"<a/>"),
    )

    attribute = root.attributes[0]
    assert attribute.source_location() == IssueLocation(str(path), (PathStep("r", 1),), "z")
    assert attribute.source_span() is None
    assert text.source_location() is None
    assert root.namespace_nodes[0].source_location() is None
    assert first.source_span() is not None


def test_parentless_document_node(tmp_path: Path) -> None:
    _, _, doc = _parse_indexed(tmp_path, b"<r><c/></r>")
    assert doc.parent is None
    assert doc.root is doc
    assert doc.document is doc
    assert doc.following_sibling is None
    assert doc.preceding_sibling is None
    assert doc.ancestors == ()
    assert doc.descendants == (doc.root_element, doc.root_element.children[0])
    assert doc.compare_document_order(doc) == 0
    assert not doc.is_before(doc)
    assert not doc.is_after(doc)
    assert doc.source_location() is None
    assert doc.source_span() is None
    assert doc.attributes == ()
    assert doc.namespace_nodes == ()
    assert doc.in_scope_namespaces == {}
    assert doc.namespace_declarations == ()
    assert doc.annotation == XdmAnnotation(None, None)
    assert doc.type_name is None
    assert doc.nilled is None
    assert doc.name is None
    assert doc.local_name is None
    assert doc.prefix == ""
    assert doc.namespace_uri is None
    assert doc.target is None


def test_source_locations_without_an_explicit_index(tmp_path: Path) -> None:
    content = b"<r><a/><a/></r>"
    path = _write(tmp_path, content)
    doc = XdmDocument.parse(path)
    index = doc.source_index
    assert index is not None
    second = doc.root_element.children[1]
    expected_path = (PathStep("r", 1), PathStep("a", 2))
    assert second.source_location() == IssueLocation(str(path), expected_path)
    assert second.source_span() == index.span(expected_path)
    assert second.source_span() == SourceSpan(
        content.index(b"<a/>", content.index(b"<a/>") + 1),
        content.index(b"<a/>", content.index(b"<a/>") + 1) + 4,
    )


# ---------------------------------------------------------------------------
# Parsing source forms and errors


def test_parse_source_forms(tmp_path: Path) -> None:
    content = b'<r a="1"><c/></r>'
    path = _write(tmp_path, content)

    documents = [
        XdmDocument.parse(path),
        XdmDocument.parse(str(path)),
        XdmDocument.parse(content),
        XdmDocument.parse(bytearray(content)),
        XdmDocument.parse(memoryview(content)),
        XdmDocument.parse(io.BytesIO(content)),
        XdmDocument.parse(io.StringIO(content.decode("utf-8"))),
    ]
    for document in documents:
        assert document.root_element.name == "r"
        assert document.root_element.source_span() is not None
    for document in documents[:2]:
        assert document.document_uri == path.resolve().as_uri()
    for document in documents[2:]:
        assert document.document_uri is None
    assert documents[2].root_element.source_location() == IssueLocation(
        "<memory>", (PathStep("r", 1),)
    )

    with path.open("rb") as stream:
        binary_document = XdmDocument.parse(stream)
    with path.open("r", encoding="utf-8") as stream:
        text_document = XdmDocument.parse(stream)
    assert binary_document.document_uri == path.resolve().as_uri()
    assert text_document.document_uri == path.resolve().as_uri()
    assert text_document.root_element.name == "r"

    indexed = XdmDocument.parse(content, source_index=SourceIndex("given.xml", content))
    assert indexed.root_element.source_location() == IssueLocation("given.xml", (PathStep("r", 1),))

    named = XdmDocument.parse(content, source_name="named.xml")
    assert named.root_element.source_location() == IssueLocation("named.xml", (PathStep("r", 1),))

    marker = object()
    with_pool = XdmDocument.parse(content, schema_pool=marker)
    assert with_pool.schema_pool is marker

    overridden = XdmDocument.parse(
        content, document_uri="http://example.com/doc.xml", base_uri="http://base/"
    )
    assert overridden.document_uri == "http://example.com/doc.xml"
    assert overridden.base_uri == "http://base/"

    class NamedReader:
        name = "<stdin>"

        def read(self) -> str:
            return "<r/>"

    assert XdmDocument.parse(NamedReader()).document_uri is None

    class BadReader:
        name = 1

        def read(self) -> int:
            return 1

    with pytest.raises(TypeError):
        XdmDocument.parse(BadReader())
    with pytest.raises(TypeError):
        XdmDocument.parse(42)  # type: ignore[arg-type]


def test_malformed_xml_raises_pyxsd_error(tmp_path: Path) -> None:
    path = _write(tmp_path, b"<r>", "broken.xml")
    with pytest.raises(PyXSDError, match="malformed XML"):
        XdmDocument.parse(path)

    valid_index = SourceIndex("valid.xml", b"<r/>")
    with pytest.raises(PyXSDError, match="malformed XML"):
        XdmDocument.parse(b"<r>", source_index=valid_index)


@pytest.mark.parametrize(
    ("limits", "accepted", "rejected", "message"),
    [
        (XmlLimits(max_bytes=4), b"<a/>", b"<a/> ", "max_bytes=4"),
        (XmlLimits(max_depth=2), b"<a><b/></a>", b"<a><b><c/></b></a>", "max_depth=2"),
        (XmlLimits(max_elements=2), b"<a><b/></a>", b"<a><b/><c/></a>", "max_elements=2"),
    ],
)
def test_xdm_document_parse_honors_xml_limits(limits, accepted, rejected, message):
    document = XdmDocument.parse(accepted, _xml_limits=limits)

    assert document.root_element.name == "a"
    with pytest.raises(ResourcePolicyError, match=message):
        XdmDocument.parse(rejected, _xml_limits=limits)


def test_xdm_document_parse_caps_stream_read_at_max_bytes():
    class CountingReader:
        def __init__(self, content: bytes) -> None:
            self._content = content
            self.position = 0
            self.consumed = 0

        def read(self, size: int = -1) -> bytes:
            if size < 0:
                size = len(self._content) - self.position
            chunk = self._content[self.position : self.position + size]
            self.position += len(chunk)
            self.consumed += len(chunk)
            return chunk

    stream = CountingReader(b"<r/>" + b" " * 64)

    with pytest.raises(ResourcePolicyError, match="max_bytes=4"):
        XdmDocument.parse(stream, _xml_limits=XmlLimits(max_bytes=4))
    assert stream.consumed == 5


@pytest.mark.parametrize(
    "content",
    [
        b"<!DOCTYPE r><r/>",
        b'<!DOCTYPE r [<!ENTITY e "x">]><r>&e;</r>',
    ],
)
def test_xdm_document_parse_strict_policy_rejects_declarations(content):
    with pytest.raises(ResourcePolicyError, match="DOCTYPE declarations are forbidden"):
        XdmDocument.parse(content, _xml_policy=XmlParserPolicy.strict())
    permitted = XdmDocument.parse(b"<r/>", _xml_policy=XmlParserPolicy.strict())
    assert permitted.root_element.name == "r"


@pytest.mark.parametrize(
    "content",
    [
        b"<!DOCTYPE r><r/>",
        b'<!DOCTYPE r [<!ENTITY e "x">]><r>&e;</r>',
    ],
)
def test_xdm_document_parse_strict_policy_guards_semantic_expat_with_index(content):
    index = SourceIndex("given.xml", content)

    with pytest.raises(ResourcePolicyError, match="DOCTYPE declarations are forbidden"):
        XdmDocument.parse(content, source_index=index, _xml_policy=XmlParserPolicy.strict())


def test_xdm_document_parse_preserves_supplied_index_provenance_with_parser_controls():
    content = b"<r><a/></r>"
    index = SourceIndex("given.xml", content)

    document = XdmDocument.parse(
        content,
        source_index=index,
        _xml_policy=XmlParserPolicy.default(),
        _xml_limits=XmlLimits(max_bytes=len(content), max_depth=2, max_elements=2),
    )

    assert document.source_index is index
    assert document.root_element.source_location() == IssueLocation(
        "given.xml", (PathStep("r", 1),)
    )
