"""Tests for the runtime node protocol (:mod:`pyxsd.nodes`)."""

from __future__ import annotations

from io import StringIO

import pytest

from conftest import run_parser
from pyxsd import XMLNode
from pyxsd.nodes import expanded_name, index_by_id
from pyxsd.schema import Schema
from pyxsd.transforms import Transform
from pyxsd.transforms.print_data import PrintData


class TestXMLNodeProtocol:
    def test_generated_instances_satisfy_the_protocol(self):
        doc = run_parser("primitives")
        root = doc.root
        assert isinstance(root, XMLNode)

    def test_synthetic_transform_nodes_satisfy_the_protocol(self):
        doc = run_parser("primitives")
        root = doc.root
        elemObj = Transform.makeElemObj(PrintData(root), "sample")
        assert isinstance(elemObj, XMLNode)


class _Node:
    def __init__(self, name, attribs=None, children=()):
        self._name_ = name
        self._attribs_ = dict(attribs or {})
        self._children_ = list(children)
        self._value_ = None


class _Descriptor:
    def __init__(self, uri):
        self._uri = uri

    def getNamespace(self):
        return self._uri


def test_expanded_name_returns_clark_names_for_namespaced_nodes():
    node = _Node("{urn:example}item")
    assert expanded_name(node) == "{urn:example}item"


def test_expanded_name_expands_legacy_local_names_from_descriptors():
    legacy = _Node("item")
    legacy._descriptor_ = _Descriptor("urn:example")
    assert expanded_name(legacy) == "{urn:example}item"
    plain = _Node("item")
    assert expanded_name(plain) == "item"


def test_expanded_name_reads_real_namespaced_bound_nodes():
    schema = Schema.compile(
        StringIO(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
            'targetNamespace="urn:example" xmlns:t="urn:example">'
            '<xs:element name="item" type="xs:string"/>'
            "</xs:schema>"
        )
    )
    document = schema.parse(StringIO('<item xmlns="urn:example">value</item>'))
    assert expanded_name(document.root) == "{urn:example}item"


def test_index_by_id_preserves_duplicates_and_document_order():
    deep = _Node("deep", {"id": "a1"})
    first = _Node("item", {"id": "a1"}, [deep])
    duplicate = _Node("item", {"id": "a1"})
    empty = _Node("item", {"id": ""})
    blank = _Node("item", {"id": "   "})
    missing = _Node("item")
    root = _Node(
        "{urn:example}inventory", {"id": "root"}, [first, duplicate, empty, blank, missing]
    )
    assert index_by_id(root) == {
        "root": (root,),
        "a1": (first, deep, duplicate),
    }


def test_index_by_id_supports_namespaced_and_unqualified_attributes():
    namespaced = _Node("{urn:example}item", {"{urn:ids}id": "ns1"})
    unqualified = _Node("{urn:example}item", {"id": "plain"})
    root = _Node("{urn:example}root", {}, [namespaced, unqualified])
    assert index_by_id(root) == {"plain": (unqualified,)}
    assert index_by_id(root, attribute="{urn:ids}id") == {"ns1": (namespaced,)}


def test_index_by_id_rejects_invalid_attribute_names():
    root = _Node("root")
    with pytest.raises(TypeError, match="attribute"):
        index_by_id(root, attribute=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="attribute"):
        index_by_id(root, attribute="")
