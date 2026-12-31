"""Shared invocation uses the bound winner and exact occurrence evidence."""

from decimal import Decimal
from io import StringIO

import pytest

from pyxsd import ExtensionPolicy, Extensions, PyXSDError, Schema, operation, validation_rule
from pyxsd.extension_views import lexical_attribute
from pyxsd.operation_service import (
    OperationFailure,
    OperationItem,
    call_operation,
    describe_operations,
)
from pyxsd.schemaless import from_json, from_yaml_stream, parse_xml

DIRECT = "demo:geometry@1#operation:direct:area"
VIEW = "demo:geometry@1#operation:view:area"
PATH = "/{https://example.test/svg}svg/{https://example.test/svg}rect"


class Rectangle:
    @operation
    def area(self, scale: Decimal = Decimal("1.0")) -> Decimal:
        width = lexical_attribute(self, "width")
        if width is None:
            raise ValueError("missing width")
        return Decimal(width) * scale

    def unpublished(self):
        raise AssertionError("not a published operation")


class ViewRectangle:
    __slots__ = ()

    @operation
    def area(self) -> str:
        return self.location.path[-1].name


def _extensions():
    ext = Extensions(collection="demo:geometry", revision="1")
    ext.for_element("{https://example.test/svg}rect", mixin=Rectangle)
    ext.for_occurrence(PATH, mixin=ViewRectangle)
    return ext


def _document(content='<rect width="1.10"/><rect width="2.20"/>', **kwargs):
    return parse_xml(
        f'<svg xmlns="https://example.test/svg">{content}</svg>'.encode("ascii"),
        extensions=_extensions(),
        **kwargs,
    )


def test_css_query_returns_extension_receivers():
    d = _document()
    rect = d.querySelector("rect")
    assert rect is d.find("{https://example.test/svg}rect")
    assert rect is not None
    assert rect.area() == Decimal("1.100")


class DrawingView:
    __slots__ = ()

    @operation
    def count_rectangles(self) -> int:
        return len(self.document.querySelectorAll("drawing > rect[width]"))


def test_css_view_operation():
    extensions = Extensions(collection="demo:shapes", revision="1")
    extensions.for_occurrence("/drawing", mixin=DrawingView)
    xsd = StringIO(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:complexType name="Rectangle">'
        '<xs:attribute name="width" type="xs:integer" use="required"/>'
        "</xs:complexType>"
        '<xs:element name="drawing"><xs:complexType><xs:sequence>'
        '<xs:element name="rect" type="Rectangle" maxOccurs="unbounded"/>'
        "</xs:sequence></xs:complexType></xs:element></xs:schema>"
    )
    schema = Schema.compile(xsd, extensions=extensions)
    doc = schema.parse(StringIO('<drawing><rect width="2"/><rect width="4"/></drawing>'))
    before = doc.to_string()
    batch = call_operation(
        doc,
        "demo:shapes@1#operation:view:count_rectangles",
        {},
        selection="/drawing",
    )
    assert batch.complete and [i.value for i in batch.items] == [2]
    assert doc.to_string() == before


def test_batch_has_exact_receivers():
    built = []
    ext = _extensions()
    ext.for_node(predicate=lambda node: built.append(node) or False, mixin=Rectangle)
    xml = (
        '<svg xmlns="https://example.test/svg">'
        + "".join(
            "<rect/>" if index == 27 else f'<rect width="{index}.00"/>' for index in range(1, 501)
        )
        + "</svg>"
    )
    doc = parse_xml(xml.encode("ascii"), extensions=ext)
    bind_visits = tuple(built)
    before = doc.to_string()
    batch = call_operation(doc, DIRECT, {}, selection=PATH, many=True)

    assert len(bind_visits) == 501
    assert tuple(built) == bind_visits
    assert doc.to_string() == before
    assert batch.total == len(batch.items) == 500
    assert batch.complete
    assert [item.location.path[-1].index for item in batch.items] == list(range(1, 501))
    assert {item.revision for item in batch.items} == {"1"}
    assert [(item.value, item.error is not None) for item in batch.items[25:28]] == [
        ("26.000", False),
        (None, True),
        ("28.000", False),
    ]
    assert "missing width" in batch.items[26].error.message
    assert batch.operation_id == DIRECT


def test_cardinality_and_non_element_addresses():
    doc = _document()
    missing = PATH + "/missing"
    with pytest.raises(ValueError, match=r"exactly one.*0"):
        call_operation(doc, DIRECT, {}, selection=missing)
    with pytest.raises(ValueError, match=r"exactly one.*2"):
        call_operation(doc, DIRECT, {}, selection=PATH)
    empty = call_operation(doc, DIRECT, {}, selection=missing, many=True)
    assert (empty.items, empty.total, empty.complete) == ((), 0, True)
    with pytest.raises(ValueError, match="attributes"):
        call_operation(doc, DIRECT, {}, selection=PATH + "/@width", many=True)
    with pytest.raises(TypeError, match="selection"):
        call_operation(doc, DIRECT, {}, selection=doc.root)
    with pytest.raises(TypeError, match="document"):
        call_operation(doc.root, DIRECT, {}, selection=PATH)
    with pytest.raises(TypeError, match="operation ID"):
        call_operation(doc, None, {}, selection=PATH)
    with pytest.raises(TypeError, match="many"):
        call_operation(doc, DIRECT, {}, selection=PATH, many="yes")


def test_direct_and_view_are_independent_and_decimal_is_lossless():
    doc = _document()
    exact = PATH + "[2]"
    inventory = describe_operations(doc, selection=exact)
    assert [(op.name, op.selector.receiver) for op in inventory.operations] == [
        ("area", "direct"),
        ("area", "view"),
    ]
    assert describe_operations(inventory) is inventory
    assert describe_operations(_extensions()).operations[0].operation_id == DIRECT
    assert describe_operations(doc).operations[0].operation_id == DIRECT
    assert describe_operations(doc, selection=PATH + "/missing").operations == ()
    assert (
        call_operation(doc, DIRECT, {"scale": "1.0000"}, selection=exact).items[0].value
        == "2.200000"
    )
    view = doc.view_at(exact)
    assert (
        call_operation(doc, VIEW, {}, selection=view).items[0].value
        == "{https://example.test/svg}rect"
    )
    with pytest.raises(ValueError, match="foreign"):
        call_operation(_document(), VIEW, {}, selection=view)
    with pytest.raises(TypeError, match="selection"):
        describe_operations(inventory, selection=exact)
    with pytest.raises(ValueError, match="collection provenance"):
        describe_operations(_extensions().describe())


@pytest.mark.parametrize("name", ["invented", "unpublished", "area.__globals__", "_value_"])
def test_operation_id_is_not_a_python_attribute_path(name):
    with pytest.raises(ValueError, match="published operation"):
        call_operation(
            _document(), f"demo:geometry@1#operation:direct:{name}", {}, selection=PATH + "[1]"
        )


@pytest.mark.parametrize("arguments", [{"sclae": "1.0"}, {"scale": 1.1}, []])
def test_bad_named_arguments_cannot_reach_the_winner(arguments):
    with pytest.raises(TypeError, match="argument"):
        call_operation(_document(), DIRECT, arguments, selection=PATH + "[1]")


def test_undecorated_override_is_never_called_or_bypassed():
    class Hidden:
        def area(self):
            pytest.fail("the shadowing Python-only method must never run")

    ext = _extensions()
    ext.for_node(path=PATH + "[1]", mixin=Hidden)
    doc = parse_xml(
        b'<svg xmlns="https://example.test/svg"><rect width="1"/><rect width="2"/></svg>',
        extensions=ext,
    )
    assert {
        op.selector.receiver for op in describe_operations(doc, selection=PATH + "[1]").operations
    } == {"view"}
    hidden, available = call_operation(doc, DIRECT, {}, selection=PATH, many=True).items
    assert hidden.error.code == "operation-unavailable"
    assert available.value == "2.0"


def test_operation_policy_and_wrong_result_shape():
    class Invalid:
        @operation
        def area(self) -> list[int]:
            return [True]

    ext = Extensions(collection="demo:geometry", revision="1")
    ext.for_element("rect", mixin=Invalid)
    doc = parse_xml(b"<rect/>", extensions=ext)
    failed = call_operation(doc, DIRECT, {}, selection="/rect").items[0]
    assert failed.error.code == "operation-result"
    assert failed.value is None
    disabled = parse_xml(
        b"<rect/>", extensions=ext, extension_policy=ExtensionPolicy(operations="off")
    )
    assert describe_operations(disabled, selection="/rect").operations == ()
    with pytest.raises(ValueError, match="published operation"):
        call_operation(disabled, DIRECT, {}, selection="/rect")


def test_stale_xml_selection_is_rejected():
    doc = _document()
    view = doc.view_at(PATH + "[1]")
    doc.root._children_.reverse()
    with pytest.raises(PyXSDError, match="stale"):
        call_operation(doc, DIRECT, {}, selection=view)
    doc.root.set_attribute("edited", "yes")
    with pytest.raises(PyXSDError, match="stale"):
        call_operation(doc, DIRECT, {}, selection=PATH, many=True)


def test_xsd_uses_the_winner_origin_and_rejects_stale_rule_evidence():
    class Higher:
        @operation
        def area(self) -> str:
            return "replacement"

    base = Extensions(collection="demo:geometry", revision="1")
    base.for_type("Rect", mixin=Rectangle)
    higher = Extensions(collection="demo:geometry", revision="2")
    higher.for_occurrence("/rect", mixin=ViewRectangle)
    higher.for_type("Rect", mixin=Higher)
    base.include(higher)

    @validation_rule("keep-evidence")
    def check(doc):
        return ()

    base.for_document(check)
    text = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
        <xs:complexType name="Rect"><xs:attribute name="width"/></xs:complexType>
        <xs:element name="rect" type="Rect"/>
    </xs:schema>"""
    schema = Schema.compile(StringIO(text), extensions=base)
    assert [rule.local_id for rule in describe_operations(schema).rules] == ["keep-evidence"]
    doc = schema.parse(StringIO('<rect width="1"/>'))
    assert [
        spec.operation_id for spec in describe_operations(doc, selection="/rect").operations
    ] == [
        "demo:geometry@2#operation:direct:area",
        "demo:geometry@2#operation:view:area",
    ]
    replacement = call_operation(
        doc, "demo:geometry@2#operation:direct:area", {}, selection="/rect"
    )
    assert (replacement.items[0].value, replacement.items[0].revision) == ("replacement", "2")
    with pytest.raises(ValueError, match="published operation"):
        call_operation(doc, DIRECT, {}, selection="/rect")
    doc.root._attribs_["width"] = "2"
    with pytest.raises(PyXSDError, match="stale"):
        call_operation(doc, replacement.operation_id, {}, selection="/rect")


def test_relaxng_fallback_dispatches_only_as_a_view():
    from pyxsd.relaxng import compile as compile_rng

    ext = Extensions(collection="demo:geometry", revision="1")
    ext.for_element("rect", mixin=ViewRectangle, fallback="view")
    schema = compile_rng(
        StringIO("""<element xmlns="http://relaxng.org/ns/structure/1.0" name="svg">
            <element name="rect"><choice>
                <data type="integer" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"/>
                <element name="group"><empty/></element>
            </choice></element>
        </element>"""),
        extensions=ext,
    )
    doc = schema.parse(StringIO("<svg><rect><group/></rect></svg>"))
    assert describe_operations(doc, selection="/svg/rect").operations[0].operation_id == VIEW
    assert call_operation(doc, VIEW, {}, selection="/svg/rect").items[0].value == "rect"
    assert (
        call_operation(doc, DIRECT, {}, selection="/svg/rect").items[0].error.code
        == "operation-unavailable"
    )


def test_rng_combined_direct_and_fallback_descriptions_index_their_own_selectors():
    from pyxsd.operation_service import _merge_selected
    from pyxsd.relaxng import compile as compile_rng

    class Shape:
        __slots__ = ()

        @operation
        def area(self) -> int:
            return 3

    ext = Extensions(collection="demo:geometry", revision="1")
    ext.for_element("rect", mixin=Shape, fallback="view")
    schema = compile_rng(
        StringIO("""<element xmlns="http://relaxng.org/ns/structure/1.0" name="svg">
          <element name="left"><element name="rect"><text/></element></element>
          <element name="right">
            <element name="rect"><choice>
              <data type="integer" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"/>
              <element name="child"><empty/></element>
            </choice></element>
          </element>
        </element>"""),
        extensions=ext,
    )
    doc = schema.parse(
        StringIO("<svg><left><rect>one</rect></left><right><rect><child/></rect></right></svg>")
    )
    direct = describe_operations(doc, selection="/svg/left/rect")
    viewed = describe_operations(doc, selection="/svg/right/rect")
    assert [direct.operations[0].operation_id, viewed.operations[0].operation_id] == [DIRECT, VIEW]
    inventory = _merge_selected((direct, viewed, viewed))
    assert [spec.operation_id for spec in inventory.operations] == [DIRECT, VIEW]
    for item in (*inventory.members, *inventory.operations):
        assert inventory.selectors[item.registration] == item.selector
        assert inventory.selector_collections[item.registration] == "demo:geometry@1"


def test_xsd_rejects_stale_captured_tree_even_without_rules():
    ext = Extensions(collection="demo:geometry", revision="1")
    ext.for_type("Rect", mixin=Rectangle)
    schema = Schema.compile(
        StringIO("""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
          <xs:complexType name="Rect"><xs:attribute name="width"/></xs:complexType>
          <xs:element name="rect" type="Rect"/>
        </xs:schema>"""),
        extensions=ext,
    )
    doc = schema.parse(StringIO('<rect width="1"/>'), capture_xdm=True)
    assert call_operation(doc, DIRECT, {}, selection="/rect").items[0].value == "1.0"
    doc.root._attribs_["width"] = "2"
    with pytest.raises(PyXSDError, match="stale"):
        call_operation(doc, DIRECT, {}, selection="/rect")


def test_unbound_discovery_and_foreign_selection_types():
    from pyxsd import Document
    from pyxsd.validation import ValidationReport

    document = Document(None, None, None, ValidationReport())
    assert not describe_operations(document).operations
    assert not describe_operations(document, selection="/missing").operations
    assert not describe_operations(parse_xml(b"<rect/>"), selection="/rect").operations
    with pytest.raises(TypeError, match="bound document"):
        describe_operations(object())
    with pytest.raises(ValueError, match="published operation"):
        call_operation(document, DIRECT, {}, selection="/missing")


def test_native_pointers_keep_input_order_and_yaml_member():
    class Value:
        @operation
        def read(self) -> int | None:
            return self.value()

    ext = Extensions()
    ext.for_pointer("/first", mixin=Value)
    ext.for_pointer("/second", mixin=Value)
    _, doc = tuple(from_yaml_stream("first: 1\n---\nfirst: 2\nsecond: 3\n", extensions=ext))
    operation_id = "python@unversioned#operation:view:read"
    result = call_operation(doc, operation_id, {}, selection=["/second", "/first"], many=True)
    assert [
        (item.location.document_index, item.location.pointer, item.value) for item in result.items
    ] == [
        (1, "/second", 3),
        (1, "/first", 2),
    ]
    assert describe_operations(doc, selection="/first").operations[0].name == "read"
    null = from_json('{"first": null}', extensions=ext)
    item = call_operation(null, operation_id, {}, selection=null.view_at("/first")).items[0]
    assert item.value is item.error is item.location.document_index is None
    with pytest.raises(ValueError, match="foreign"):
        call_operation(doc, operation_id, {}, selection=null.view_at("/first"))
    with pytest.raises(ValueError, match="pointer"):
        call_operation(doc, operation_id, {}, selection="/~2")
    assert call_operation(doc, operation_id, {}, selection=[], many=True).total == 0
    with pytest.raises(TypeError, match="ordered sequence"):
        call_operation(doc, operation_id, {}, selection=set())
    with pytest.raises(TypeError, match="only pointers"):
        call_operation(doc, operation_id, {}, selection=[1])


def test_failure_with_unprintable_exception_does_not_lose_the_next_result():
    class Unprintable(Exception):
        def __str__(self):
            raise RuntimeError("cannot render")

    class Shape:
        @operation
        def area(self) -> int:
            if lexical_attribute(self, "id") == "fail":
                raise Unprintable()
            return 7

    ext = Extensions(collection="demo:geometry", revision="1")
    ext.for_element("rect", mixin=Shape)
    doc = parse_xml(b'<svg><rect id="fail"/><rect id="ok"/></svg>', extensions=ext)
    failed, succeeded = call_operation(doc, DIRECT, {}, selection="/svg/rect", many=True).items
    assert failed.error.code == "operation-raised"
    assert failed.error.message == "Unprintable"
    assert succeeded.value == 7


def test_operation_that_invalidates_evidence_cannot_return_a_success():
    class Mutating:
        @operation
        def area(self) -> int:
            self.set_attribute("width", "2")
            return 2

    ext = Extensions(collection="demo:geometry", revision="1")
    ext.for_element("rect", mixin=Mutating)
    doc = parse_xml(b'<rect width="1"/>', extensions=ext)
    with pytest.raises(PyXSDError, match="operation changed"):
        call_operation(doc, DIRECT, {}, selection="/rect")
    assert not doc.report_current


def test_operation_item_rejects_invalid_evidence():
    location = _document().view_at(PATH + "[1]").location
    with pytest.raises(TypeError, match="location"):
        OperationItem("/rect", "1", 2)
    with pytest.raises(TypeError, match="revision"):
        OperationItem(location, 1, 2)
    with pytest.raises(ValueError, match="revision"):
        OperationItem(location, "", 2)
    with pytest.raises(TypeError, match="error"):
        OperationItem(location, "1", error="failure")
    with pytest.raises(ValueError, match=r"value.*error"):
        OperationItem(location, "1", 2, OperationFailure("failed", "details"))
    with pytest.raises(TypeError, match="code"):
        OperationFailure(123, "details")
    with pytest.raises(ValueError, match="code"):
        OperationFailure("", "details")
    with pytest.raises(TypeError, match="message"):
        OperationFailure("failed", 123)


def test_direct_schemaless_container_edits_cannot_return_success():
    class Mutating:
        @operation
        def area(self) -> int:
            self._attribs_["width"] = "999"
            return 999

    ext = Extensions(collection="demo:geometry", revision="1")
    ext.for_element("rect", mixin=Mutating)
    doc = parse_xml(b'<rect width="1"/>', extensions=ext)
    with pytest.raises(PyXSDError, match="operation changed"):
        call_operation(doc, DIRECT, {}, selection="/rect")


def test_native_container_edits_cannot_return_success():
    class Mutating:
        @operation
        def read(self) -> int:
            self.document._value["a"][0] = 999
            return 999

    ext = Extensions()
    ext.for_pointer("/b", mixin=Mutating)
    (doc,) = tuple(from_yaml_stream("a: &seq [1]\nb: *seq\n", extensions=ext))
    with pytest.raises(PyXSDError, match="operation changed"):
        call_operation(doc, "python@unversioned#operation:view:read", {}, selection="/b")
