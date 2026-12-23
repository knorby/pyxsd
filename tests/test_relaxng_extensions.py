"""Extension mixins on stable RELAX NG projection routes and generic views."""

from __future__ import annotations

import io
from xml.etree import ElementTree as ET

import pytest

from pyxsd import Extensions, PyXSDError, operation
from pyxsd.relaxng import (
    RelaxNGElement,
    RelaxNGSchema,
    describe_component,
    find_components,
)
from pyxsd.relaxng import compile as compile_rng
from pyxsd.relaxng.binding import bind_projection
from pyxsd.relaxng.datatypes import DatatypeContext
from pyxsd.relaxng.evidence import build_binding_evidence
from pyxsd.relaxng.projection import ProjectionPlan

NS = "http://relaxng.org/ns/structure/1.0"
XSD = "http://www.w3.org/2001/XMLSchema-datatypes"


def _grammar(body: str, name: str = "doc") -> str:
    return f'<element xmlns="{NS}" name="{name}">{body}</element>'


GENERIC_PARENT_BODY = (
    '<element name="bad"><choice>'
    f'<data type="integer" datatypeLibrary="{XSD}"/>'
    '<element name="nested"><text/></element>'
    "</choice></element>"
)
GENERIC_PARENT_XML = "<doc><bad><nested>one</nested></bad></doc>"


class Area:
    __slots__ = ()

    @operation
    def area(self) -> int:
        """Return a stable marker value."""
        return 60


class SecondArea:
    __slots__ = ()

    @operation
    def area(self) -> int:
        """Return another marker value."""
        return 70


class Label:
    __slots__ = ()

    @operation
    def label(self) -> str:
        """Return a marker label."""
        return "view"


class FirstOptional:
    __slots__ = ()

    @operation
    def label(self) -> str:
        """Return an optional label."""
        return "optional"


def _compile(body: str, extensions: Extensions | None = None) -> RelaxNGSchema:
    schema = compile_rng(io.StringIO(_grammar(body)), extensions=extensions)
    assert not schema.report.has_errors, schema.report
    return schema


def _parse(schema: RelaxNGSchema, xml: str, *, typed: bool = True):
    return schema.parse(io.StringIO(xml), typed=typed)


def _child_route(schema: RelaxNGSchema, *names: str):
    route = schema.projection.routes[schema.projection.roots[0]]
    for name in names:
        child_id = route.children[name].child_route_id
        assert child_id is not None
        route = schema.projection.routes[child_id]
    return route


def test_direct_route_and_generic_fallback():
    extensions = Extensions()
    extensions.for_element("nested", mixin=Area)
    schema = _compile(GENERIC_PARENT_BODY, extensions)

    document = _parse(schema, GENERIC_PARENT_XML)
    assert document.is_valid and document.binding_evidence is not None
    generic = document.root.bad
    stable = generic.children[0]

    assert type(generic) is RelaxNGElement
    assert not hasattr(generic, "area")
    assert type(stable) is not RelaxNGElement
    assert stable.area() == 60
    assert not hasattr(document.root, "area")
    assert not hasattr(RelaxNGElement, "area")
    assert Area in type(stable).__mro__

    direct = document.methods_at("/doc/bad/nested")
    assert [(item.name, item.kind, item.registration) for item in direct.members] == [
        ("area", "method", 0)
    ]
    assert [(spec.name, spec.selector.receiver) for spec in direct.operations] == [
        ("area", "direct")
    ]

    no_fallback = Extensions()
    no_fallback.for_element("bad", mixin=Area)
    plain_schema = _compile(GENERIC_PARENT_BODY, no_fallback)
    plain = _parse(plain_schema, GENERIC_PARENT_XML)
    assert not hasattr(plain.root.bad, "area")
    assert not hasattr(plain.view_at("/doc/bad"), "area")
    assert plain.methods_at("/doc/bad").members == ()
    assert [entry.selector.kind for entry in plain_schema.unmatched_extensions] == ["for_element"]
    assert _compile(GENERIC_PARENT_BODY)
    plain_document = _parse(_compile(GENERIC_PARENT_BODY), GENERIC_PARENT_XML)
    assert plain_document.methods_at("/doc/bad").members == ()

    with_fallback = Extensions()
    with_fallback.for_element("bad", fallback="view", mixin=Area)
    view_schema = _compile(GENERIC_PARENT_BODY, with_fallback)
    viewed = _parse(view_schema, GENERIC_PARENT_XML)
    assert not hasattr(viewed.root.bad, "area")
    assert type(viewed.root.bad) is RelaxNGElement

    view = viewed.view_at("/doc/bad")
    assert view.node is viewed.root.bad
    assert view.area() == 60
    assert not hasattr(viewed.view_at("/doc/bad/nested"), "area")
    view_inventory = viewed.methods_at("/doc/bad")
    assert [(spec.name, spec.selector.receiver) for spec in view_inventory.operations] == [
        ("area", "view")
    ]
    assert [member.selector.receiver for member in view_inventory.members] == ["view"]
    assert view_inventory.selectors[0].receiver == "view"
    assert view_inventory.members[0].selector.arguments == ("bad", "view")
    assert viewed.methods_at("/doc/bad/nested").operations == ()


def test_fallback_view_applies_only_to_generic_occurrences_of_the_name():
    body = (
        '<element name="left"><element name="item"><text/></element></element>'
        '<element name="right"><element name="item"><choice>'
        f'<data type="integer" datatypeLibrary="{XSD}"/>'
        '<element name="nested"><empty/></element>'
        "</choice></element></element>"
    )
    extensions = Extensions()
    extensions.for_element("item", fallback="view", mixin=Area)
    schema = _compile(body, extensions)
    xml = "<doc><left><item>one</item></left><right><item><nested/></item></right></doc>"

    document = _parse(schema, xml)
    stable = document.root.left.item
    generic = document.root.right.item
    assert stable.area() == 60
    assert type(generic) is RelaxNGElement
    assert not hasattr(generic, "area")
    assert document.view_at("/doc/right/item").area() == 60
    assert not hasattr(document.view_at("/doc/left/item"), "area")
    assert [
        (spec.name, spec.selector.receiver)
        for spec in document.methods_at("/doc/left/item").operations
    ] == [("area", "direct")]
    assert [
        (spec.name, spec.selector.receiver)
        for spec in document.methods_at("/doc/right/item").operations
    ] == [("area", "view")]


def test_multiple_stable_same_name_routes_and_single_route_selection():
    body = (
        '<element name="left"><element name="a"><text/></element></element>'
        '<element name="right"><element name="a"><empty/></element></element>'
    )
    xml = "<doc><left><a>x</a></left><right><a/></right></doc>"
    plain = _compile(body)
    left_route = _child_route(plain, "left", "a")
    right_route = _child_route(plain, "right", "a")
    assert left_route.route_id != right_route.route_id
    with pytest.raises(ValueError, match="ambiguous"):
        plain.projection.resolve_route("a")

    all_routes = Extensions()
    all_routes.for_element("a", mixin=Area)
    schema = _compile(body, all_routes)
    document = _parse(schema, xml)
    left_class = type(document.root.left.a)
    right_class = type(document.root.right.a)
    assert left_class is not right_class
    assert document.root.left.a.area() == 60
    assert document.root.right.a.area() == 60
    named = [route.route_id for route in schema.projection.routes_for_name("a")]
    assert sorted(named) == sorted([left_route.route_id, right_route.route_id])
    assert named == sorted(named)

    one_route = Extensions()
    one_route.for_route(left_route.route_id, mixin=Area)
    selected = _parse(_compile(body, one_route), xml)
    assert selected.root.left.a.area() == 60
    assert not hasattr(selected.root.right.a, "area")
    assert not hasattr(selected.view_at("/doc/right/a"), "area")


def test_wildcard_never_proves_an_element_name():
    body = (
        "<zeroOrMore><element><anyName><except><name>doc</name></except></anyName>"
        "<empty/></element></zeroOrMore>"
    )
    plain = _compile(body)
    root = plain.projection.routes[plain.projection.roots[0]]
    (wildcard,) = root.wildcards
    wildcard_route = plain.projection.routes[wildcard.child_route_id]
    assert wildcard_route.expanded_name is None

    by_name = Extensions()
    by_name.for_element("other", mixin=Area)
    document = _parse(_compile(body, by_name), "<doc><other/></doc>")
    other = document.root.children[0]
    assert type(other) is not RelaxNGElement
    assert not hasattr(other, "area")
    assert not hasattr(document.view_at("/doc/other"), "area")

    with_fallback = Extensions()
    with_fallback.for_element("other", fallback="view", mixin=Area)
    fallback_document = _parse(_compile(body, with_fallback), "<doc><other/></doc>")
    assert not hasattr(fallback_document.root.children[0], "area")
    assert not hasattr(fallback_document.view_at("/doc/other"), "area")

    by_route = Extensions()
    by_route.for_route(wildcard_route.route_id, mixin=Area)
    routed = _parse(_compile(body, by_route), "<doc><other/></doc>")
    assert routed.root.children[0].area() == 60


def test_required_declarations_unknown_ids_and_inspection():
    missing_required = Extensions()
    missing_required.for_element("missing", mixin=Area, required=True)
    with pytest.raises(
        PyXSDError,
        match=r"rng compile extension for_element\('missing', None\).*required",
    ):
        _compile(GENERIC_PARENT_BODY, missing_required)

    fallback_required = Extensions()
    fallback_required.for_element("bad", fallback="view", mixin=Area, required=True)
    with pytest.raises(
        PyXSDError,
        match=r"rng compile extension for_element\('bad', 'view'\).*required",
    ):
        _compile(GENERIC_PARENT_BODY, fallback_required)

    optional = Extensions()
    optional.for_element("missing", mixin=Area)
    schema = _compile(GENERIC_PARENT_BODY, optional)
    assert schema.extension_snapshot is not None
    assert [entry.mixin for entry in schema.extension_snapshot.registrations] == [Area]
    assert [entry.selector.kind for entry in schema.unmatched_extensions] == ["for_element"]
    plain = _compile(GENERIC_PARENT_BODY)
    assert plain.extension_snapshot is None
    assert plain.unmatched_extensions == ()

    for required in (False, True):
        unknown = Extensions()
        unknown.for_route("pyxsd.relaxng.route/1:missing", mixin=Area, required=required)
        with pytest.raises(
            PyXSDError,
            match=r"rng compile extension for_route.*unknown route ID",
        ):
            _compile(GENERIC_PARENT_BODY, unknown)

    semantic = _compile(GENERIC_PARENT_BODY)
    bad_route = _child_route(semantic, "bad")
    generic_route = Extensions()
    generic_route.for_route(bad_route.route_id, mixin=Area, required=True)
    with pytest.raises(
        PyXSDError,
        match=r"rng compile extension for_route.*required",
    ):
        _compile(GENERIC_PARENT_BODY, generic_route)

    with pytest.raises(TypeError, match=r"extensions must be"):
        RelaxNGSchema.compile(
            io.StringIO(_grammar(GENERIC_PARENT_BODY)),
            extensions=object(),  # type: ignore[arg-type]
        )

    invalid = RelaxNGSchema.compile(
        io.StringIO(f'<element xmlns="{NS}" name="doc"><choice/></element>'),
        extensions=_extension_for_nested(),
    )
    assert invalid.report.has_errors
    assert invalid.unmatched_extensions == ()
    assert invalid.extension_snapshot is not None


@pytest.mark.parametrize("mixin", ["no_slots", "nonempty_slots", "inherited_slots", "lifecycle"])
def test_wrong_layout_is_rejected_before_projection(mixin):
    class Plain:
        def area(self):
            return 60

    class NonEmpty:
        __slots__ = ("value",)

        def area(self):
            return 60

    class BaseWithoutSlots:
        pass

    class Inherited(BaseWithoutSlots):
        __slots__ = ()

        def area(self):
            return 60

    class Lifecycle:
        __slots__ = ()

        def __init__(self):
            pass

        def area(self):
            return 60

    mixins = {
        "no_slots": Plain,
        "nonempty_slots": NonEmpty,
        "inherited_slots": Inherited,
        "lifecycle": Lifecycle,
    }
    extensions = Extensions()
    extensions.for_element("nested", mixin=mixins[mixin])
    if mixin == "lifecycle":
        pattern = r"rng compile extension for_element.*__init__"
    else:
        pattern = r"rng compile extension for_element.*__slots__"
    with pytest.raises(PyXSDError, match=pattern):
        _compile(GENERIC_PARENT_BODY, extensions)


def test_reserved_fields_and_inconsistent_mro_are_rejected_at_compile():
    class ReservedCore:
        __slots__ = ()

        def children(self):
            return ()

    extensions = Extensions()
    extensions.for_element("nested", mixin=ReservedCore)
    with pytest.raises(PyXSDError, match=r"rng compile extension.*reserved.*children"):
        _compile(GENERIC_PARENT_BODY, extensions)

    class InheritsElement(RelaxNGElement):
        __slots__ = ()

        def area(self):
            return 60

    inherited = Extensions()
    inherited.for_element("nested", mixin=InheritsElement)
    with pytest.raises(PyXSDError, match=r"rng compile extension.*cannot inherit RelaxNGElement"):
        _compile(GENERIC_PARENT_BODY, inherited)

    class ProtectedView:
        __slots__ = ()

        def node(self):
            return None

    protected = Extensions()
    protected.for_element("bad", fallback="view", mixin=ProtectedView)
    with pytest.raises(PyXSDError, match=r"rng register extension.*for_element.*protected"):
        _compile(GENERIC_PARENT_BODY, protected)

    body = '<element name="area"><text/></element>'

    class FieldCollision:
        __slots__ = ()

        def area(self):
            return 60

    field_extensions = Extensions()
    field_extensions.for_element("doc", mixin=FieldCollision)
    with pytest.raises(PyXSDError, match=r"rng compile extension.*reserved.*area"):
        _compile(body, field_extensions)

    class Base:
        __slots__ = ()

        @operation
        def area(self) -> int:
            return 60

    class Derived(Base):
        __slots__ = ()

    conflict = Extensions()
    conflict.for_element("nested", mixin=Derived)
    conflict.for_element("nested", mixin=Base)
    with pytest.raises(PyXSDError, match=r"rng compile extension.*resolution order|MRO"):
        _compile(GENERIC_PARENT_BODY, conflict)


def test_layout_validation_precedes_node_mutation():
    # A layout-invalid mutation after compilation must still be caught before
    # bind_projection changes any node class.
    class Broken:
        __slots__ = ()

        @operation
        def area(self) -> int:
            return 1

    selected = Extensions()
    selected.for_element("nested", mixin=Broken)
    compiled = _compile(GENERIC_PARENT_BODY, selected)
    Broken.__init__ = lambda self: None  # type: ignore[method-assign]

    root = RelaxNGElement.from_etree(ET.fromstring(GENERIC_PARENT_XML))
    evidence = build_binding_evidence(
        root,
        compiled.grammar.start,
        datatype_context=DatatypeContext(None, {}),
        limits=None,
        projection_fingerprint=compiled.projection.grammar_fingerprint,
    )
    with pytest.raises(PyXSDError, match=r"rng compile extension.*__init__"):
        bind_projection(root, compiled.projection, evidence)
    assert type(root) is RelaxNGElement
    nodes = [root]
    while nodes:
        node = nodes.pop()
        assert type(node) is RelaxNGElement
        nodes.extend(node.children)


def _extension_for_nested() -> Extensions:
    extensions = Extensions()
    extensions.for_element("nested", mixin=Area)
    return extensions


def test_snapshot_is_frozen_before_input_read_and_class_lookup_is_lazy():
    class Added:
        __slots__ = ()

        @operation
        def area(self) -> int:
            return 99

    builder = Extensions()
    builder.for_element("nested", mixin=Area)

    class Source(io.StringIO):
        def read(self, size=-1):
            builder.for_element("nested", mixin=Added)
            return super().read(size)

    schema = RelaxNGSchema.compile(Source(_grammar(GENERIC_PARENT_BODY)), extensions=builder)
    assert not schema.report.has_errors
    assert schema.extension_snapshot is not None
    assert [entry.mixin for entry in schema.extension_snapshot.registrations] == [Area]
    factory = schema.projection_classes
    nested_route = _child_route(schema, "bad", "nested")
    assert factory._classes == {}
    selected_class = factory.class_for(nested_route.route_id)
    assert list(factory._classes) == [nested_route.route_id]
    assert Area in selected_class.__mro__
    assert Added not in selected_class.__mro__

    builder.for_element("nested", mixin=Added)
    old_document = _parse(schema, GENERIC_PARENT_XML)
    old_nested = old_document.root.bad.children[0]
    assert old_nested.area() == 60
    assert Added not in type(old_nested).__mro__

    plain = _compile(GENERIC_PARENT_BODY)
    extended = _compile(GENERIC_PARENT_BODY, builder)
    assert plain._grammar_fingerprint == extended._grammar_fingerprint
    assert plain.projection.grammar_fingerprint == extended.projection.grammar_fingerprint
    plain_class = plain.projection_classes.class_for(nested_route.route_id)
    extended_class = extended.projection_classes.class_for(nested_route.route_id)
    assert plain_class is not extended_class
    assert Area not in plain_class.__mro__
    assert Added in extended_class.__mro__
    assert extended.projection_classes.class_for(nested_route.route_id) is extended_class
    assert schema.projection_classes.class_for(nested_route.route_id) is selected_class
    another = _compile(GENERIC_PARENT_BODY, builder)
    assert another.projection_classes.class_for(nested_route.route_id) is not extended_class
    assert {component.id for component in find_components(extended, kind="route")} == {
        component.id for component in find_components(plain, kind="route")
    }
    assert describe_component(extended, nested_route.route_id).name == "nested"


def test_edits_stale_views_revalidation_and_transform_boundaries():
    extensions = Extensions()
    extensions.for_element("nested", mixin=Area)
    extensions.for_element("bad", fallback="view", mixin=Area)
    schema = _compile(GENERIC_PARENT_BODY, extensions)
    document = _parse(schema, GENERIC_PARENT_XML)

    nested = document.root.bad.children[0]
    nested_class = type(nested)
    view = document.view_at("/doc/bad")
    view_class = type(view)
    assert nested.area() == 60
    assert view.area() == 60

    nested.set_text("changed")
    with pytest.raises(PyXSDError, match="stale XML view"):
        _ = view.node
    assert type(nested) is nested_class
    assert nested.area() == 60
    fresh = document.view_at("/doc/bad")
    assert type(fresh) is view_class
    assert fresh.area() == 60
    assert document.interpretations_current is False

    revalidated = document.revalidate()
    assert revalidated.is_valid and revalidated.interpretations_current
    new_nested = revalidated.root.bad.children[0]
    assert new_nested is not nested
    assert type(new_nested) is nested_class
    assert new_nested.area() == 60
    assert type(revalidated.view_at("/doc/bad")) is view_class
    assert revalidated.view_at("/doc/bad").area() == 60

    transformed = revalidated.transform(lambda root: root)
    assert not hasattr(transformed.view_at("/doc/bad"), "area")
    restored = transformed.revalidate()
    assert restored.view_at("/doc/bad").area() == 60
    assert type(restored.root.bad.children[0]) is nested_class


def test_invalid_and_validation_only_parses_do_not_fabricate_direct_or_fallback_methods():
    extensions = Extensions()
    extensions.for_element("nested", mixin=Area)
    extensions.for_element("bad", fallback="view", mixin=Area)
    schema = _compile(GENERIC_PARENT_BODY, extensions)

    invalid = _parse(schema, "<doc><nested/></doc>", typed=True)
    assert not invalid.is_valid
    assert invalid.binding_evidence is None
    assert type(invalid.root) is RelaxNGElement
    assert not hasattr(invalid.root.children[0], "area")
    assert not hasattr(invalid.view_at("/doc/nested"), "area")
    assert invalid.methods_at("/doc/nested").members == ()
    assert invalid.methods_at("/doc/nested").operations == ()

    validation = _parse(schema, GENERIC_PARENT_XML, typed=False)
    assert validation.is_valid and validation.binding_evidence is None
    assert type(validation.root) is RelaxNGElement
    assert type(validation.root.children[0]) is RelaxNGElement
    assert not hasattr(validation.root.children[0].children[0], "area")
    assert not hasattr(validation.view_at("/doc/bad"), "area")
    assert not hasattr(validation.view_at("/doc/bad/nested"), "area")


def test_rng_occurrence_views_and_super_precedence():
    class Derived(Area):
        __slots__ = ()

        @operation
        def area(self) -> int:
            return super().area() + 2

    extensions = Extensions()
    extensions.for_element("nested", mixin=Area)
    extensions.for_element("nested", mixin=Derived)
    extensions.for_occurrence("/doc/bad", mixin=Label, required=True)
    extensions.for_occurrence("/doc/optional", mixin=FirstOptional)
    schema = _compile(GENERIC_PARENT_BODY, extensions)
    document = _parse(schema, GENERIC_PARENT_XML)
    assert document.root.bad.children[0].area() == 62
    view = document.view_at("/doc/bad")
    assert view.label() == "view"
    assert not hasattr(view, "area")
    assert [
        (spec.name, spec.selector.receiver) for spec in document.methods_at("/doc/bad").operations
    ] == [("label", "view")]
    with pytest.raises(PyXSDError, match=r"rng load.*for_occurrence.*required"):
        _parse(schema, "<doc/>")


def test_factory_keeps_frozen_selection_and_partitions_class_ownership():
    from pyxsd.relaxng.binding import ProjectionClassFactory, projection_class_factory

    plain = _compile(GENERIC_PARENT_BODY)
    route_id = _child_route(plain, "bad", "nested").route_id
    plain_factory = plain.projection_classes
    plain_class = plain_factory.class_for(route_id)
    assert projection_class_factory(plain.projection) is plain_factory

    extensions = _extension_for_nested()
    extended = _compile(GENERIC_PARENT_BODY, extensions)
    extended_factory = extended.projection_classes
    extended_class = extended_factory.class_for(route_id)
    assert extended_class is not plain_class
    assert projection_class_factory(extended.projection) is extended_factory
    assert isinstance(extended.projection, ProjectionPlan)

    separate_factory = ProjectionClassFactory(plain.projection)
    assert separate_factory.class_for(route_id) is not plain_class
    assert extended.extension_snapshot is not None
    assert extended.extension_snapshot.binding == "rng"
    assert (
        projection_class_factory(extended.projection, extended._extension_selection)
        is extended_factory
    )
    from pyxsd.relaxng.binding import _RelaxNGSelection

    other = _RelaxNGSelection(Extensions().snapshot("rng"))
    with pytest.raises(ValueError, match="different extension selection"):
        projection_class_factory(plain.projection, other)
    with pytest.raises(TypeError, match="selection"):
        ProjectionClassFactory(plain.projection, _selection=object())  # type: ignore[arg-type]


def test_class_creation_failure_has_selector_context():
    class MetaOne(type):
        pass

    class MetaTwo(type):
        pass

    class First(metaclass=MetaOne):
        __slots__ = ()

    class Second(metaclass=MetaTwo):
        __slots__ = ()

    extensions = Extensions()
    extensions.for_element("nested", mixin=First)
    extensions.for_element("nested", mixin=Second)
    schema = _compile(GENERIC_PARENT_BODY, extensions)
    route_id = _child_route(schema, "bad", "nested").route_id
    with pytest.raises(PyXSDError, match=r"rng compile extension for_element.*metaclass"):
        schema.projection_classes.class_for(route_id)


def test_view_class_mro_failure_has_selector_context():
    class BaseView:
        __slots__ = ()

        @operation
        def label(self) -> str:
            return "base"

    class DerivedView(BaseView):
        __slots__ = ()

    extensions = Extensions()
    extensions.for_element("bad", fallback="view", mixin=DerivedView)
    extensions.for_element("bad", fallback="view", mixin=BaseView)
    schema = _compile(GENERIC_PARENT_BODY, extensions)
    document = _parse(schema, GENERIC_PARENT_XML)
    with pytest.raises(PyXSDError, match=r"rng load extension for_element.*resolution order"):
        document.view_at("/doc/bad")
