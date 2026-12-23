from io import BytesIO, StringIO
from xml.etree import ElementTree as ET

import pytest

from pyxsd import Extensions, ParseModes, PyXSDError, Schema, operation
from pyxsd.relaxng import compile as compile_rng
from pyxsd.schemaless import parse_xml

NS = "https://example.test/vocabulary/shapes"
ROOT = f"/{{{NS}}}root"
ITEM = f"{{{NS}}}item"
ITEMS = f"{ROOT}/{ITEM}"
XSD = f"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
    targetNamespace="{NS}" xmlns:s="{NS}" elementFormDefault="qualified">
  <xs:complexType name="Shape" mixed="true">
    <xs:attribute name="amount" type="xs:decimal"/>
    <xs:attribute name="empty" type="xs:string"/>
    <xs:attribute name="defaulted" type="xs:string" default="implicit"/>
  </xs:complexType>
  <xs:element name="root"><xs:complexType mixed="true"><xs:sequence>
    <xs:element name="item" type="s:Shape" maxOccurs="unbounded"/>
  </xs:sequence></xs:complexType></xs:element>
</xs:schema>"""
XML = (
    f'<root xmlns="{NS}">start<item amount="336.90" empty="">first</item>'
    '<item amount="2.00">second</item>end</root>'
)


def _schema(extensions=None):
    return Schema.compile(StringIO(XSD), extensions=extensions)


class Shape:
    @operation
    def label(self) -> str:
        return "direct shape"


class Second:
    @operation
    def label(self) -> str:
        return "second occurrence"


def test_shared_type_distinct_occurrences():
    extensions = Extensions()
    extensions.for_type("Shape", Shape)
    extensions.for_occurrence(f"{ITEMS}[2]", mixin=Second)
    schema = _schema(extensions)
    doc = schema.parse(StringIO(XML))
    first, second = doc.root._children_
    assert first.label() == second.label() == "direct shape"

    view = doc.view_at(f"{ITEMS}[2]")
    assert view.node is second
    assert view.document is doc
    assert view.label() == "second occurrence"
    assert view.location.path[-1].index == 2
    assert not hasattr(doc.view_at(f"{ITEMS}[1]"), "label")
    assert [(op.name, op.selector.receiver) for op in doc.methods_at(f"{ITEMS}[1]").operations] == [
        ("label", "direct"),
    ]
    assert [(op.name, op.selector.receiver) for op in doc.methods_at(f"{ITEMS}[2]").operations] == [
        ("label", "direct"),
        ("label", "view"),
    ]

    call = view.label
    replacement = schema.parse(StringIO(XML)).root._children_[1]
    doc.root._children_[1] = replacement
    for access in (lambda: view.node, lambda: view.location, lambda: view.document, call):
        with pytest.raises(PyXSDError, match="stale XML view"):
            access()
    fresh = doc.view_at(f"{ROOT}[1]/{ITEM}[2]")
    assert fresh.node is replacement
    assert fresh.label() == "second occurrence"
    assert type(fresh) is type(view)


@pytest.mark.parametrize(
    ("address", "error", "reason"),
    [
        (ITEMS, ValueError, "ambiguous"),
        (f"{ITEMS}[3]", KeyError, "no element"),
        (f"{ROOT}[2]", KeyError, "no element"),
        ("/wrong/item", KeyError, "no element"),
        (f"{ITEMS}/@amount", ValueError, "attributes are not elements"),
        ("root", ValueError, "invalid XML"),
        ("/root[0]", ValueError, "invalid XML"),
    ],
)
def test_lookup_requires_an_exact_element(address, error, reason):
    doc = parse_xml(XML.encode())
    for lookup in (doc.view_at, doc.methods_at):
        with pytest.raises(error, match=reason):
            lookup(address)


def test_lookup_resolves_the_complete_path_and_defaults_omitted_indices():
    doc = parse_xml(b"<root><group/><group><leaf/></group></root>")
    leaf = doc.root.children[1].children[0]
    assert doc.view_at("/root/group/leaf").node is leaf
    assert doc.view_at("/root/group[2]/leaf").node is leaf
    with pytest.raises(KeyError, match="no element"):
        doc.view_at("/root/group/leaf[1]")


def test_view_without_extensions_navigates_mixed_content():
    from pyxsd import XmlView, lexical_attribute

    doc = _schema().parse(StringIO(XML))
    root = doc.view_at(ROOT)
    assert isinstance(root, XmlView)
    assert root.name == f"{{{NS}}}root"
    assert root.text == "start"
    assert root.tail is None
    first, second = root.children
    assert (first.name, first.text, first.tail) == (ITEM, "first", None)
    assert (second.name, second.text, second.tail) == (ITEM, "second", "end")
    assert first.children == ()
    assert first.location.path[-1].index == 1
    assert second.location.path[-1].index == 2
    assert lexical_attribute(first.node, "amount") == "336.90"
    assert lexical_attribute(first, "empty") == ""
    assert lexical_attribute(first, "defaulted") is None
    assert lexical_attribute(second, "empty") is None
    assert not hasattr(first, "amount")
    with pytest.raises(AttributeError):
        first.node = second.node
    with pytest.raises(AttributeError):
        del first.location
    assert doc.methods_at(ROOT).members == doc.methods_at(ROOT).selectors == ()


@pytest.mark.parametrize("binding", ["xml", "rng"])
def test_lexical_revisions_invalidate_views_and_fresh_reads_follow_edits(binding):
    from pyxsd import lexical_attribute

    xml = b'<root amount="336.90"><child/></root>'
    if binding == "xml":
        doc = parse_xml(xml)
    else:
        schema = compile_rng(
            BytesIO(
                b'<element xmlns="http://relaxng.org/ns/structure/1.0" name="root">'
                b'<attribute name="amount"/><element name="child"><empty/></element></element>'
            )
        )
        doc = schema.parse(BytesIO(xml))
    root_view = doc.view_at("/root")
    child_view = root_view.children[0]
    assert root_view.text is child_view.tail is None
    assert lexical_attribute(root_view, "amount") == "336.90"
    doc.root.set_attribute("amount", "")
    for view in (root_view, child_view):
        with pytest.raises(PyXSDError, match="stale XML view"):
            _ = view.node
    fresh = doc.view_at("/root")
    assert fresh.children[0].node is doc.root.children[0]
    assert lexical_attribute(fresh.node, "amount") == ""
    assert lexical_attribute(fresh, "absent") is None
    doc.root.remove_child(doc.root.children[0])
    with pytest.raises(KeyError, match="no element"):
        doc.view_at("/root/child")


def test_lexical_attribute_requires_evidence():
    from pyxsd import lexical_attribute

    with pytest.raises(TypeError, match="XML element"):
        lexical_attribute(object(), "amount")
    node = _schema().parse(StringIO(XML)).root._children_[0]
    node._attribs_["amount"] = node.amount
    with pytest.raises(PyXSDError, match=r"lexical.*unavailable"):
        lexical_attribute(node, "amount")
    del node._attribs_
    with pytest.raises(PyXSDError, match=r"lexical.*unavailable"):
        lexical_attribute(node, "missing")


def test_none_in_the_lexical_store_does_not_prove_absence():
    from pyxsd import lexical_attribute

    node = parse_xml(b'<root amount="1"/>').root
    node._attribs_["amount"] = 1
    with pytest.raises(PyXSDError, match=r"lexical.*unavailable"):
        lexical_attribute(node, "amount")
    node._attribs_ = None
    with pytest.raises(PyXSDError, match=r"lexical.*unavailable"):
        lexical_attribute(node, "amount")


def test_an_xml_element_named_comment_remains_addressable():
    doc = parse_xml(b"<root><_comment_/></root>")
    assert doc.view_at("/root/_comment_").node is doc.root.children[0]
    assert [view.name for view in doc.view_at("/root").children] == ["_comment_"]


def test_legacy_xsd_view_uses_expanded_names_and_reports_no_local_match():
    doc = Schema.compile(StringIO(XSD), mode=ParseModes.STRICT).parse(StringIO(XML))
    first = doc.view_at(f"{ITEMS}[1]")
    assert first.node is doc.root._children_[0]
    assert first.name == ITEM
    with pytest.raises(KeyError, match="no element"):
        doc.view_at("/root/item[1]")


def test_caller_tree_views_have_no_source_name():
    from pyxsd.schemaless.document import SchemalessDocument
    from pyxsd.schemaless.tree import SchemalessElement
    from pyxsd.validation import ValidationReport

    root = SchemalessElement.from_etree(ET.Element("root"))
    doc = SchemalessDocument._from_caller_tree(root, ValidationReport(diagnostics_complete=True))
    view = doc.view_at("/root")
    assert view.location.source is None
    assert view.name == "root"
    assert view.children == ()


def test_transformed_document_views_have_no_provenance_source():
    doc = _schema().parse(StringIO(XML))
    transformed = doc.transform(lambda root: root)
    view = transformed.view_at(f"{ITEMS}[1]")
    assert view.location.source is None
    assert view.node is transformed.root._children_[0]


def test_transform_comment_elements_are_not_view_children():
    from pyxsd.transforms.transform import Transform

    class Log(Transform):
        def __init__(self, root):
            self.root = root

    doc = _schema().parse(StringIO(XML))
    comment = Log(doc.root).makeCommentElem("internal note")
    doc.root._children_.insert(0, comment)
    assert [view.name for view in doc.view_at(ROOT).children] == [ITEM, ITEM]
    with pytest.raises(KeyError, match="no element"):
        doc.view_at("/root/_comment_")


def test_replacing_a_root_invalidates_even_an_xsd_view_of_the_same_child():
    schema = _schema()
    doc = schema.parse(StringIO(XML))
    view = doc.view_at(f"{ITEMS}[1]")
    root = schema.parse(StringIO(XML)).root
    root._children_[0] = view.node
    doc.root = root
    with pytest.raises(PyXSDError, match="stale XML view"):
        _ = view.node
    assert doc.view_at(f"{ITEMS}[1]").node is root._children_[0]


def test_view_mixins_use_super_and_inventory_resolves_the_actual_winner():
    class First:
        @operation
        def label(self) -> str:
            return "first"

    class Override:
        def label(self):
            return super().label() + " second"

        @property
        def explosive(self):
            raise AssertionError("inspection must not read properties")

    extensions = Extensions()
    extensions.for_occurrence(ITEMS, mixin=First)
    extensions.for_occurrence(f"{ITEMS}[2]", mixin=Override)
    extensions.for_occurrence(f"{ROOT}[1]/{ITEM}[2]", mixin=Override)
    doc = _schema(extensions).parse(StringIO(XML))
    assert doc.view_at(f"{ITEMS}[1]").label() == "first"
    assert doc.view_at(f"{ITEMS}[2]").label() == "first second"
    assert len(doc.methods_at(f"{ITEMS}[1]").operations) == 1
    inventory = doc.methods_at(f"{ITEMS}[2]")
    assert inventory.operations == ()
    assert {(member.name, member.kind, member.registration) for member in inventory.members} == {
        ("label", "method", 2),
        ("explosive", "property", 2),
    }


def test_direct_inventory_uses_matched_registration_and_core_precedence():
    class GeneratedCollision:
        @operation
        def amount(self) -> str:
            return "hidden by the XSD attribute field"

    def only_shape(er):
        return er.name == "Shape"

    extensions = Extensions()
    extensions.where(only_shape, Shape)
    extensions.for_type("Missing", Shape)
    extensions.for_type("Shape", GeneratedCollision)
    doc = _schema(extensions).parse(StringIO(XML))
    inventory = doc.methods_at(f"{ITEMS}[1]")
    assert [(op.name, op.registration) for op in inventory.operations] == [("label", 0)]
    assert {(member.name, member.registration) for member in inventory.members} == {("label", 0)}
    assert inventory.selectors[0].arguments == ("predicate",)
    assert str(doc.view_at(f"{ITEMS}[1]").node.amount) == "336.90"


@pytest.mark.parametrize("name", ["node", "document", "location", "children", "__init__"])
def test_view_extensions_cannot_override_navigation_or_lifecycle(name):
    class Mixin:
        pass

    setattr(Mixin, name, lambda self: None)
    with pytest.raises(PyXSDError, match=r"register.*for_occurrence.*protected"):
        Extensions().for_occurrence(ITEMS, mixin=Mixin)


def test_inherited_protected_view_names_are_rejected():
    class Base:
        node = None

    class Mixin(Base):
        pass

    with pytest.raises(PyXSDError, match=r"register.*for_occurrence.*protected"):
        Extensions().for_occurrence(ITEMS, mixin=Mixin)


def test_required_occurrences_resolve_at_load():
    extensions = Extensions()
    extensions.for_occurrence(f"{ITEMS}[2]", mixin=Second, required=True)
    schema = _schema(extensions)
    assert schema.parse(StringIO(XML)).is_valid
    with pytest.raises(PyXSDError, match=r"xsd.*load.*for_occurrence.*required occurrence"):
        schema.parse(StringIO(f'<root xmlns="{NS}"><item/></root>'))


def test_view_mixins_with_inconsistent_mro_raise_at_concrete_match():
    class Derived(Second):
        pass

    extensions = Extensions()
    extensions.for_occurrence(ITEMS, mixin=Derived)
    extensions.for_occurrence(f"{ITEMS}[2]", mixin=Second)
    doc = _schema(extensions).parse(StringIO(XML))
    assert doc.view_at(f"{ITEMS}[1]").label() == "second occurrence"
    with pytest.raises(PyXSDError, match=r"xsd.*load.*for_occurrence.*resolution order"):
        doc.view_at(f"{ITEMS}[2]")
