import sys
from datetime import date
from io import StringIO

import pytest

from pyxsd import Extensions, PyXSDError, operation
from pyxsd.schemaless import (
    TomlJsonProjection,
    TypePolicy,
    YamlLimitError,
    YamlLimits,
    from_data,
    from_json,
    from_toml,
    from_toml_data,
    from_yaml,
    from_yaml_stream,
)


class Buyer:
    @operation
    def label(self) -> str:
        return "buyer"


class Seller:
    @operation
    def label(self) -> str:
        return "seller"


def test_roles_follow_addresses():
    extensions = Extensions()
    extensions.for_pointer("/buyer", mixin=Buyer)
    extensions.for_pointer("/seller", mixin=Seller)
    parties = {"buyer": {"name": "Pat"}, "seller": {"name": "Pat"}}
    docs = (
        from_data(parties, extensions=extensions),
        from_toml_data(parties, extensions=extensions),
        from_yaml("buyer: &party {name: Pat}\nseller: *party\n", extensions=extensions),
    )

    from pyxsd.schemaless import NativeLocation, NativeView

    for doc in docs:
        buyer, seller = doc.view_at("/buyer"), doc.view_at("/seller")
        assert isinstance(buyer, NativeView)
        assert buyer.value() == seller.value() == {"name": "Pat"}
        assert buyer.label() != seller.label()
        assert buyer.document is doc
        assert buyer.pointer == "/buyer"
        assert isinstance(buyer.location, NativeLocation)
        assert buyer.location.source == "<memory>"
        assert buyer.location.pointer == "/buyer"
        assert buyer.location != seller.location
        assert doc.value_at("/buyer") == {"name": "Pat"}
        inventory = doc.methods_at("/buyer")
        (member,) = inventory.members
        (published,) = inventory.operations
        assert member.name == published.name == "label"
        assert member.selector.receiver == published.selector.receiver == "view"
        assert member.selector.arguments == ("/buyer",)
        assert doc.methods_at("/buyer/name").members == ()
        assert not hasattr(doc.view_at("/buyer/name"), "label")


def test_root_escaping_and_present_null():
    extensions = Extensions()
    extensions.for_pointer("", mixin=Buyer, required=True)
    extensions.for_pointer("/a~1b/~0/0", mixin=Seller, required=True)
    extensions.for_pointer("/absent", mixin=Buyer)
    doc = from_json('{"a/b":{"~":[null]}}', extensions=extensions)
    assert doc.view_at("").pointer == ""
    assert doc.view_at("").label() == "buyer"
    leaf = doc.view_at("/a~1b/~0/0")
    assert leaf.label() == "seller"
    assert leaf.value() is None
    assert from_json("null", extensions=Extensions()).view_at("").value() is None

    with pytest.raises(PyXSDError, match=r"json load extension for_pointer.*required occurrence"):
        from_json('{"a/b":{"~":[]}}', extensions=extensions)


@pytest.mark.parametrize(
    ("reader", "source"),
    [
        (from_json, '{"a/b":[null]}'),
        (from_toml, '"a/b" = [0]'),
        (from_yaml, "a/b: [null]"),
    ],
)
@pytest.mark.parametrize("pointer", [None, "/absent", "/a~1b/-", "/a~1b/00", "/a~1b/1", "/a~2b"])
def test_view_and_inventory_use_native_pointer_errors(reader, source, pointer):
    doc = reader(source)
    with pytest.raises((TypeError, ValueError)) as native:
        doc.value_at(pointer)
    for lookup in (doc.view_at, doc.methods_at):
        with pytest.raises(type(native.value)) as error:
            lookup(pointer)
        assert str(error.value) == str(native.value)


def test_native_pointer_error_names_toml_when_integer_conversion_rejects_index():
    doc = from_toml("array = [0]")
    original_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(sys.int_info.str_digits_check_threshold)
        token = "1" * (sys.int_info.str_digits_check_threshold + 1)
        with pytest.raises(ValueError, match=r"the TOML pointer '/array/"):
            doc.view_at(f"/array/{token}")
    finally:
        sys.set_int_max_str_digits(original_limit)


def test_schema_invalid_json_retains_pointer_methods_and_report():
    extensions = Extensions()
    extensions.for_pointer("", mixin=Buyer)
    extensions.for_schema(None, "", mixin=Seller)
    doc = from_json("null", json_schema={"type": "string"}, extensions=extensions)
    view = doc.view_at("")
    assert not doc.is_valid
    assert doc.report.error_count == 1
    assert view.label() == "buyer"
    assert view.value() is None
    assert doc.methods_at("").members[0].selector.kind == "for_pointer"


def test_typed_reads_and_copies_preserve_json_and_toml():
    extensions = Extensions()
    extensions.for_pointer("/order", mixin=Buyer)
    pins = TypePolicy.native().with_pin("/order/amount", "xs:integer")
    day = date(2026, 12, 22)
    json_text = '{"order":{"amount":"005"}}'
    toml_text = '[order]\namount = "005"\nday = 2026-12-22\n'
    json_doc = from_json(json_text, types=pins, extensions=extensions)
    toml_doc = from_toml(toml_text, types=pins, extensions=extensions)

    for doc, export in ((json_doc, json_doc.to_json), (toml_doc, toml_doc.to_toml)):
        before = export()
        view = doc.view_at("/order")
        assert view.label() == "buyer"
        native = view.value()
        typed = view.value(typed=True)
        assert native["amount"] == "005"
        assert typed["amount"] == 5
        native["amount"] = "777"
        typed["amount"] = 777
        assert doc.value_at("/order/amount") == "005"
        assert doc.view_at("/order/amount").value(typed=True) == 5
        assert doc.types is pins
        assert export() == before
    assert toml_doc.view_at("/order/day").value() == day
    assert toml_doc.view_at("/order/day").value(typed=True) == day
    projected = toml_doc.to_json_document(TomlJsonProjection(local_temporals="iso8601"))
    assert projected.view_at("/order/day").value() == "2026-12-22"
    assert projected.methods_at("/order").members == ()


def test_yaml_copies_keep_aliases_and_non_string_keys_without_exporting_methods():
    extensions = Extensions()
    extensions.for_pointer("", mixin=Buyer)
    extensions.for_pointer("/1", mixin=Seller)
    doc = from_yaml("1: &party {name: Pat}\nbuyer: *party\n", extensions=extensions)
    root = doc.view_at("")
    report = doc.report
    exported = root.value()
    assert exported[1] is exported["buyer"]
    exported[1]["name"] = "changed"
    assert doc.value_at("") == {1: {"name": "Pat"}, "buyer": {"name": "Pat"}}
    assert doc.to_data() == {1: {"name": "Pat"}, "buyer": {"name": "Pat"}}
    assert doc.report is report
    assert root.label() == "buyer"
    with pytest.raises(ValueError, match="YAML pointer '/1'"):
        doc.view_at("/1")
    with pytest.raises(TypeError, match="typed"):
        root.value(typed=True)

    only_strings = from_yaml("buyer: {name: Pat}\n", extensions=extensions)
    projected = only_strings.to_json_document()
    assert projected.view_at("").value() == {"buyer": {"name": "Pat"}}
    assert projected.methods_at("").members == ()
    assert from_data(projected.to_data()).methods_at("").members == ()


def test_yaml_stream_freezes_once_before_read_and_distinguishes_member_locations():
    class CountingExtensions(Extensions):
        calls = 0

        def snapshot(self, binding):
            self.calls += 1
            return super().snapshot(binding)

    extensions = CountingExtensions()
    extensions.for_pointer("/party", mixin=Buyer, required=True)

    class Source(StringIO):
        name = "parties.yaml"

        def read(self, *args):
            extensions.for_pointer("/party", mixin=Seller)
            return super().read(*args)

    stream = from_yaml_stream(Source("---\nparty: Pat\n---\nparty: Pat\n"), extensions=extensions)
    first, second = (member.view_at("/party") for member in stream)
    assert first is not second
    assert type(first) is type(second)
    assert first.location != second.location
    assert first.location.source == second.location.source == "parties.yaml"
    assert first.location.document_index == 0
    assert second.location.document_index == 1
    assert first.location.pointer == second.location.pointer == "/party"
    assert first.label() == second.label() == "buyer"
    assert first.document.report is stream.reports[0]
    assert second.document.report is stream.reports[1]
    assert extensions.calls == 1
    assert from_yaml("party: Pat", extensions=extensions).view_at("/party").label() == "seller"

    with pytest.raises(PyXSDError, match=r"yaml load extension for_pointer.*required occurrence"):
        from_yaml_stream("---\nparty: Pat\n---\nother: Pat\n", extensions=extensions)


def test_required_yaml_lookup_does_not_expand_or_project_alias_graph():
    depth = 35
    source = ["node0: &a0 leaf"]
    for level in range(1, depth + 1):
        source.append(f"node{level}: &a{level} [*a{level - 1}, *a{level - 1}]")
    pointer = f"/node{depth}" + "/0" * depth
    extensions = Extensions()
    extensions.for_pointer(pointer, mixin=Buyer, required=True)
    limits = YamlLimits(max_projection_values=4)
    doc = from_yaml("\n".join(source), extensions=extensions, limits=limits)
    assert doc.view_at(pointer).value() == "leaf"
    assert doc.view_at(pointer).label() == "buyer"
    assert not hasattr(doc.view_at(pointer[:-1] + "1"), "label")
    with pytest.raises(YamlLimitError):
        doc.to_json_document().to_data()


def test_winner_uses_actual_view_mro_and_inventory_is_data_only():
    class PrivateOverride(Buyer):
        def label(self):
            return super().label() + "-private"

        @property
        def unused(self):
            pytest.fail("inventory executed a descriptor")

    extensions = Extensions()
    extensions.for_pointer("/party", mixin=Buyer)
    extensions.for_pointer("/party", mixin=PrivateOverride)
    extensions.for_pointer("/party", mixin=PrivateOverride)
    extensions.for_pointer("/other", mixin=PrivateOverride)
    doc = from_data({"party": 1, "other": 1}, extensions=extensions)
    party = doc.view_at("/party")
    assert party.label() == "buyer-private"
    assert doc.view_at("/other").label() == "buyer-private"
    assert type(party) is type(doc.view_at("/party"))
    party_inventory = doc.methods_at("/party")
    assert [(m.name, m.kind, m.registration) for m in party_inventory.members] == [
        ("label", "method", 2),
        ("unused", "property", 2),
    ]
    assert party_inventory.operations == ()
    assert doc.methods_at("/other").members[0].registration == 3

    with pytest.raises(AttributeError, match="read-only"):
        party.state = "new"
    with pytest.raises(AttributeError, match="read-only"):
        del party.pointer


def test_incompatible_view_mixins_report_selector_and_phase():
    class ShadowsValue:
        def value(self):
            return "unsafe"

    extensions = Extensions()
    extensions.for_pointer("", mixin=ShadowsValue)
    with pytest.raises(PyXSDError, match=r"json load extension for_pointer.*protected.*value"):
        from_json("null", extensions=extensions)

    class Subclass(Buyer):
        pass

    incompatible = Extensions()
    incompatible.for_pointer("", mixin=Subclass)
    incompatible.for_pointer("", mixin=Buyer)
    doc = from_json("null", extensions=incompatible)
    with pytest.raises(
        PyXSDError, match=r"json load extension for_pointer.*method resolution order"
    ):
        doc.view_at("")

    with pytest.raises(TypeError, match="extensions must be an Extensions"):
        from_json("null", extensions=object())

    xml = Extensions()
    xml.for_occurrence("/item", mixin=Buyer)
    with pytest.raises(PyXSDError, match=r"json snapshot extension for_occurrence.*unsupported"):
        from_json("null", extensions=xml)
