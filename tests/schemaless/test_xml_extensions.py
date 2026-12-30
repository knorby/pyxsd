"""Extension mixins on schemaless XML nodes and occurrence views."""

from __future__ import annotations

import io

import pytest

from pyxsd import Extensions, PyXSDError, Schema, XmlView, operation
from pyxsd.relaxng import compile as compile_rng
from pyxsd.schemaless import (
    NodeMapping,
    SchemalessElement,
    TypePolicy,
    XmlMapping,
    attribute,
    child,
    children,
    from_data,
    parse_xml,
    text,
)


class MappingLabel:
    __slots__ = ()

    def label(self) -> str:
        return "mapping"


class ExtensionLabel:
    __slots__ = ()

    @operation
    def label(self) -> str:
        return "extension"


class LaterLabel:
    __slots__ = ()

    @operation
    def label(self) -> str:
        return "later"


class Area:
    __slots__ = ()

    @operation
    def area(self) -> int:
        return 60


class AmountView:
    __slots__ = ()

    amount = attribute("amount", type="xs:integer")
    note = text(default="")


class RepeatedChildren:
    __slots__ = ()

    first = child("item")
    items = children("item")


def test_mapping_then_extensions():
    mapping = NodeMapping()
    mapping.register(MappingLabel, path="/order")

    extensions = Extensions()
    extensions.for_node(path="/order", mixin=ExtensionLabel)

    doc = parse_xml(b"<order/>", node_mapping=mapping, extensions=extensions)
    assert isinstance(doc.root, MappingLabel)
    assert isinstance(doc.root, ExtensionLabel)
    assert doc.root.label() == "extension"

    later = Extensions()
    later.for_node(path="/order", mixin=ExtensionLabel)
    later.for_node(path="/order", mixin=LaterLabel)
    later_doc = parse_xml(b"<order/>", node_mapping=mapping, extensions=later)
    assert later_doc.root.label() == "later"

    # Repeated registrations of one mixin keep one base, at its highest priority.
    repeated = Extensions()
    repeated.for_node(path="/order", mixin=ExtensionLabel)
    repeated.for_element("order", mixin=ExtensionLabel)
    repeated_doc = parse_xml(b"<order/>", extensions=repeated)
    assert sum(base is ExtensionLabel for base in type(repeated_doc.root).__mro__) == 1
    assert repeated_doc.root.label() == "extension"

    # Predicates and path selectors see unprojected lexical nodes, including
    # when a legacy mapping also matches the same node.
    seen: list[tuple[str, type]] = []

    def lexical_predicate(node):
        seen.append((node._name_, type(node)))
        if node.parent is not None:
            assert type(node.parent) is SchemalessElement
        assert all(type(child_node) is SchemalessElement for child_node in node.children)
        return node._name_ == "order"

    predicate_ext = Extensions()
    predicate_ext.for_node(predicate=lexical_predicate, mixin=ExtensionLabel)
    mapped = parse_xml(b"<order><item/></order>", node_mapping=mapping, extensions=predicate_ext)
    assert seen == [("order", SchemalessElement), ("item", SchemalessElement)]
    assert mapped.root.label() == "extension"
    assert type(mapped.root) is not SchemalessElement

    # Descriptor writes remain typed after serialization and a fresh parse.
    typed = Extensions()
    typed.for_node(path="/order", mixin=AmountView)
    first = parse_xml(b'<order amount="1">note</order>', extensions=typed)
    assert first.root.amount == 1
    edited_amount = 7
    first.root.amount = edited_amount
    assert first.root.attribute_lexical("amount") == "7"
    serialized = first.to_string()
    reread = parse_xml(serialized.encode(), extensions=typed).root
    assert reread.amount == edited_amount
    assert reread.amount != "7"
    assert reread.note == "note"
    assert first.revalidate().root.amount == edited_amount


def test_conflicting_descriptors_fail_before_projection():
    class MappingAmount:
        amount = attribute("a")

    class ExtensionAmount:
        amount = attribute("b")

    mapping = NodeMapping()
    mapping.register(MappingAmount, path="/r")
    extensions = Extensions()
    extensions.for_node(path="/r", mixin=ExtensionAmount)
    with pytest.raises(TypeError, match="descriptor"):
        parse_xml(b"<r/>", node_mapping=mapping, extensions=extensions)

    class First:
        value = attribute("a")

    class Second:
        value = attribute("a")

    conflicting = Extensions()
    conflicting.for_node(path="/r", mixin=First)
    conflicting.for_element("r", mixin=Second)
    with pytest.raises(TypeError, match="descriptor"):
        parse_xml(b"<r/>", extensions=conflicting)


def test_typed_descriptors_require_a_path_selector_for_element_or_predicate():
    by_element = Extensions()
    by_element.for_element("order", mixin=AmountView)
    with pytest.raises(TypeError, match="path"):
        parse_xml(b'<order amount="1"/>', extensions=by_element)

    by_predicate = Extensions()
    by_predicate.for_node(predicate=lambda node: node._name_ == "order", mixin=AmountView)
    with pytest.raises(TypeError, match="path"):
        parse_xml(b'<order amount="1"/>', extensions=by_predicate)


def test_explicit_pins_override_extension_descriptor_defaults():
    extensions = Extensions()
    extensions.for_node(path="/order", mixin=AmountView)
    explicit = TypePolicy.lexical().with_pin("/order[1]/@amount", "xs:string")
    doc = parse_xml(b'<order amount="1">note</order>', extensions=extensions, types=explicit)
    assert doc.root.amount == "1"
    assert isinstance(doc.root.amount, str)
    doc.root.amount = "002"
    assert doc.root.attribute_lexical("amount") == "002"

    later = parse_xml(b'<order amount="1"/>', extensions=extensions)
    assert later.root.amount == 1
    assert not later.pin_type("/order/@amount", "xs:string").has_errors
    assert later.root.amount == "1"
    later.root.amount = "009"
    assert later.root.attribute_lexical("amount") == "009"

    mapping = NodeMapping()
    mapping.register(AmountView, path="/order")
    combined = parse_xml(
        b'<order amount="1"/>',
        node_mapping=mapping,
        extensions=extensions,
        types=TypePolicy.lexical().with_pin("/order/@amount", "xs:string"),
    )
    assert combined.root.amount == "1"


def test_path_scope_and_repeated_children():
    class SecondItem:
        __slots__ = ()

        def label(self) -> str:
            return "second"

    class ItemValue:
        __slots__ = ()

        value = text(type="xs:integer")

    extensions = Extensions()
    extensions.for_node(path="/order/item[2]", mixin=SecondItem)
    extensions.for_node(path="/order/item", mixin=ItemValue)
    doc = parse_xml(b"<order><item>01</item><item>02</item></order>", extensions=extensions)
    first, second = doc.root.children
    assert not hasattr(first, "label")
    assert second.value == 2 and second.text_value() == "02"
    assert first.value == 1 and first.text_value() == "01"
    assert second.label() == "second"
    second.value = 12
    assert second.text_value() == "12"

    repeated = Extensions()
    repeated.for_element("order", mixin=RepeatedChildren)
    ordered = parse_xml(b"<order><item/><item/></order>", extensions=repeated)
    assert len(ordered.root.items) == 2
    assert ordered.root.first is ordered.root.items[0]


def test_for_element_uses_exact_expanded_names_and_every_depth():
    class Nested:
        __slots__ = ()

        def label(self) -> str:
            return "nested"

    extensions = Extensions()
    extensions.for_element("{urn:p}item", mixin=Nested)
    doc = parse_xml(
        b'<root xmlns:p="urn:p"><p:item/><item/><group><p:item/></group></root>',
        extensions=extensions,
    )
    first, plain, group = doc.root.children
    assert hasattr(first, "label")
    assert not hasattr(plain, "label")
    assert hasattr(group.children[0], "label")


def test_unchanged_mapping_only_reads_and_projection_isolation():
    mapping = NodeMapping()
    mapping.register(MappingLabel, path="/order")
    extensions = Extensions()
    extensions.for_node(path="/order", mixin=ExtensionLabel)

    extended = parse_xml(b"<order/>", node_mapping=mapping, extensions=extensions)
    assert extended.root.label() == "extension"

    plain = parse_xml(b"<order/>", node_mapping=mapping)
    assert plain.root.label() == "mapping"
    assert not hasattr(plain.root, "area")
    assert plain.methods_at("/order").members == ()
    assert plain.extension_snapshot is None
    assert plain.unmatched_extensions == ()

    # The shared mapping machinery without a node mapping still applies types.
    typed_only = parse_xml(b"<order>12</order>", types=TypePolicy.infer())
    assert typed_only.root.scalar_value() == 12

    projected = from_data({"a": 1}).to_xml(XmlMapping.elements("order"), node_mapping=mapping)
    assert projected.root.label() == "mapping"
    assert not isinstance(projected.root, ExtensionLabel)
    assert projected.methods_at("/order").members == ()

    # Parsing with an extension selection does not touch later mapping-only reads.
    assert parse_xml(b"<order/>", node_mapping=mapping).root.label() == "mapping"


def test_snapshot_is_frozen_and_validation_precedes_source_read():
    builder = Extensions()
    builder.for_element("order", mixin=ExtensionLabel)

    class Source(io.BytesIO):
        def read(self, size=-1):
            builder.for_element("order", mixin=LaterLabel)
            return super().read(size)

    doc = parse_xml(Source(b"<order/>"), extensions=builder)
    assert doc.root.label() == "extension"
    assert doc.extension_snapshot is not None
    assert [entry.mixin for entry in doc.extension_snapshot.registrations] == [ExtensionLabel]

    source = io.BytesIO(b"<order/>")
    with pytest.raises(TypeError, match="extensions must be"):
        parse_xml(source, extensions=object())
    assert source.tell() == 0

    unsupported = Extensions()
    unsupported.for_type("Order", Area)
    source = io.BytesIO(b"<order/>")
    with pytest.raises(PyXSDError, match=r"xml.*snapshot.*for_type.*unsupported"):
        parse_xml(source, extensions=unsupported)
    assert source.tell() == 0

    class InvalidMixin(SchemalessElement):
        __slots__ = ()

    invalid = Extensions()
    invalid.for_element("order", mixin=InvalidMixin)
    source = io.BytesIO(b"<order/>")
    with pytest.raises(TypeError, match="mixin"):
        parse_xml(source, extensions=invalid)
    assert source.tell() == 0


def test_required_direct_and_occurrence_selectors_resolve_at_load():
    class ViewLabel:
        __slots__ = ()

        @operation
        def view_label(self) -> str:
            return "view"

    required = Extensions()
    required.for_element("order", mixin=ExtensionLabel, required=True)
    required.for_node(path="/order/item[2]", mixin=LaterLabel, required=True)
    required.for_occurrence("/order/item[2]", mixin=ViewLabel, required=True)
    good = parse_xml(b"<order><item/><item/></order>", extensions=required)
    assert good.root.label() == "extension"
    assert good.root.children[1].label() == "later"
    assert good.view_at("/order/item[2]").view_label() == "view"

    with pytest.raises(PyXSDError, match=r"xml load extension for_node.*required occurrence"):
        parse_xml(b"<order><item/></order>", extensions=required)

    direct_missing = Extensions()
    direct_missing.for_element("missing", mixin=ExtensionLabel, required=True)
    with pytest.raises(PyXSDError, match=r"xml load extension for_element.*required occurrence"):
        parse_xml(b"<order/>", extensions=direct_missing)

    view_missing = Extensions()
    view_missing.for_occurrence("/order/missing", mixin=ViewLabel, required=True)
    with pytest.raises(PyXSDError, match=r"xml load extension for_occurrence.*required occurrence"):
        parse_xml(b"<order/>", extensions=view_missing)

    optional = Extensions()
    optional.for_element("missing", mixin=ExtensionLabel)
    optional_doc = parse_xml(b"<order/>", extensions=optional)
    assert [entry.selector.kind for entry in optional_doc.unmatched_extensions] == ["for_element"]


def test_views_inventory_revalidation_and_transform_boundary():
    class DirectArea:
        __slots__ = ()

        @operation
        def area(self) -> int:
            return 60

    class ViewLabel:
        __slots__ = ()

        @operation
        def label(self) -> str:
            return "view"

    extensions = Extensions()
    extensions.for_node(path="/order", mixin=DirectArea)
    extensions.for_element("order", mixin=ExtensionLabel)
    extensions.for_occurrence("/order", mixin=ViewLabel)
    doc = parse_xml(b"<order/>", extensions=extensions)
    assert doc.root.area() == 60
    assert doc.root.label() == "extension"
    view = doc.view_at("/order")
    assert isinstance(view, XmlView)
    assert view.label() == "view"
    assert view.node is doc.root
    view_type = type(view)

    inventory = doc.methods_at("/order")
    assert {(spec.name, spec.selector.receiver) for spec in inventory.operations} == {
        ("area", "direct"),
        ("label", "direct"),
        ("label", "view"),
    }
    assert {(member.name, member.selector.receiver) for member in inventory.members} == {
        ("area", "direct"),
        ("label", "direct"),
        ("label", "view"),
    }

    doc.root.set_attribute("changed", "yes")
    with pytest.raises(PyXSDError, match="stale XML view"):
        _ = view.node
    fresh = doc.view_at("/order")
    assert fresh.label() == "view"

    again = doc.revalidate()
    assert again.root is not doc.root
    assert again.root.area() == 60
    assert type(again.view_at("/order")) is view_type
    assert again.view_at("/order").label() == "view"

    transformed = again.transform(lambda root: root)
    assert transformed._xml_extensions is None
    assert transformed.extension_snapshot is not None
    assert transformed.unmatched_extensions == ()
    assert not hasattr(transformed.view_at("/order"), "label")
    assert transformed.methods_at("/order").members == ()
    restored = transformed.revalidate()
    assert restored.view_at("/order").label() == "view"
    assert restored.root.area() == 60
    assert type(restored.view_at("/order")) is view_type


def test_methods_at_uses_occurrence_registration_not_shared_class():
    class Marker:
        __slots__ = ()

        @operation
        def label(self) -> str:
            return "marker"

    extensions = Extensions()
    extensions.for_node(path="/root/a", mixin=Marker)
    extensions.for_node(path="/root/b", mixin=Marker)
    doc = parse_xml(b"<root><a/><b/></root>", extensions=extensions)
    assert type(doc.root.children[0]) is type(doc.root.children[1])
    for address, registration in (("/root/a", 0), ("/root/b", 1)):
        inventory = doc.methods_at(address)
        assert [
            (member.name, member.registration, member.selector.arguments)
            for member in inventory.members
        ] == [("label", registration, (address, None))]
        assert [
            (spec.name, spec.registration, spec.selector.arguments) for spec in inventory.operations
        ] == [("label", registration, (address, None))]


def test_methods_at_shared_composed_class_uses_disjoint_registration_sets():
    class First:
        __slots__ = ()

        @operation
        def label(self) -> str:
            return "first"

    class Second:
        __slots__ = ()

        @operation
        def other(self) -> str:
            return "second"

    extensions = Extensions()
    extensions.for_node(path="/root/a", mixin=First)
    extensions.for_node(path="/root/a", mixin=Second)
    extensions.for_node(path="/root/b", mixin=First)
    extensions.for_node(path="/root/b", mixin=Second)
    doc = parse_xml(b"<root><a/><b/></root>", extensions=extensions)
    assert type(doc.root.children[0]) is type(doc.root.children[1])
    for address, label_registration, other_registration in (
        ("/root/a", 0, 1),
        ("/root/b", 2, 3),
    ):
        inventory = doc.methods_at(address)
        expected_members = {
            ("label", label_registration, (address, None)),
            ("other", other_registration, (address, None)),
        }
        assert {
            (member.name, member.registration, member.selector.arguments)
            for member in inventory.members
        } == expected_members
        assert {
            (spec.name, spec.registration, spec.selector.arguments) for spec in inventory.operations
        } == expected_members


def test_direct_inventory_reports_actual_winner_registration():
    class First:
        __slots__ = ()

        @operation
        def label(self) -> str:
            return "first"

    class Second:
        __slots__ = ()

        @operation
        def label(self) -> str:
            return "second"

    extensions = Extensions()
    extensions.for_node(path="/order", mixin=First)
    extensions.for_node(path="/order", mixin=Second)
    doc = parse_xml(b"<order/>", extensions=extensions)
    assert doc.root.label() == "second"
    inventory = doc.methods_at("/order")
    assert [(spec.name, spec.registration) for spec in inventory.operations] == [("label", 1)]
    assert inventory.selectors[1].receiver == "direct"


def test_mapping_then_extensions_views_keep_the_combined_direct_classes():
    class MappingDirect:
        __slots__ = ()

        def label(self) -> str:
            return "mapping"

    class ViewOverride:
        __slots__ = ()

        def label(self) -> str:
            return "view"

    mapping = NodeMapping()
    mapping.register(MappingDirect, path="/order")
    extensions = Extensions()
    extensions.for_occurrence("/order", mixin=ViewOverride)
    doc = parse_xml(b"<order/>", node_mapping=mapping, extensions=extensions)
    assert doc.root.label() == "mapping"
    assert doc.view_at("/order").label() == "view"
    assert doc.methods_at("/order").operations == ()
    assert {member.name for member in doc.methods_at("/order").members} == {"label"}


def test_one_layout_neutral_rectangle_mixin_across_bindings():
    class Rectangle:
        __slots__ = ()

        @operation
        def area(self) -> int:
            return 60

    xsd = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
      <xs:complexType name="Rectangle"><xs:attribute name="width" type="xs:integer"/></xs:complexType>
      <xs:element name="rect" type="Rectangle"/>
    </xs:schema>"""

    xsd_extensions = Extensions()
    xsd_extensions.for_type("Rectangle", Rectangle)
    xsd_doc = Schema.compile(io.StringIO(xsd), extensions=xsd_extensions).parse(
        io.BytesIO(b"<rect/>")
    )
    assert xsd_doc.root.area() == 60

    rng = (
        '<element xmlns="http://relaxng.org/ns/structure/1.0" name="rect">'
        '<attribute name="width"/><empty/></element>'
    )
    rng_extensions = Extensions()
    rng_extensions.for_element("rect", mixin=Rectangle)
    rng_doc = compile_rng(io.StringIO(rng), extensions=rng_extensions).parse(
        io.BytesIO(b'<rect width="12"/>')
    )
    assert rng_doc.root.area() == 60

    xml_extensions = Extensions()
    xml_extensions.for_element("rect", fallback="view", mixin=Rectangle)
    xml_doc = parse_xml(b'<rect width="12"/>', extensions=xml_extensions)
    assert xml_doc.root.area() == 60
    assert Rectangle in type(xml_doc.root).__mro__
