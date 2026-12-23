"""Binding-specific snapshots and compile-owned XSD mixin selection."""

from dataclasses import FrozenInstanceError
from io import StringIO

import pytest

from pyxsd import Extensions, ParseModes, PyXSDError, Schema

XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="root">
    <xs:alternative test="@kind = 'special'">
      <xs:complexType><xs:attribute name="kind" type="xs:string"/></xs:complexType>
    </xs:alternative>
  </xs:element>
  <xs:complexType name="Another"/>
</xs:schema>"""
INSTANCE = '<root kind="special"/>'


class A:
    def labels(self):
        return ("A", *super().labels())


class B:
    def labels(self):
        return ("B",)


class Later:
    def labels(self):
        return ("later", *super().labels())


def test_snapshot_precedes_lazy_class_creation():
    first = Extensions()
    first.for_kind("complexType", mixin=A)
    second = Extensions()
    second.where(lambda er: getattr(er, "_alternativeInline", False), mixin=B)
    builder = Extensions()
    builder.include(first)
    builder.include(second)
    builder.include(first)

    snapshot = builder.snapshot("xsd")
    old = Schema.compile(StringIO(XSD), extensions=builder)
    plain = Schema.compile(StringIO(XSD))
    builder.for_kind("complexType", mixin=Later)
    new = Schema.compile(StringIO(XSD), extensions=builder)

    assert tuple(registration.mixin for registration in snapshot.registrations) == (A, B, A)
    assert tuple(registration.mixin for registration in builder.snapshot("xsd").registrations) == (
        A,
        B,
        A,
        Later,
    )
    old_root = old.parse(StringIO(INSTANCE)).root
    winners = tuple(base for base in type(old_root).__mro__ if base in (A, B, Later))
    assert winners == (A, B)
    assert old.extension_snapshot.registrations == snapshot.registrations
    assert plain.extension_snapshot is None
    assert plain.unmatched_extensions == ()
    assert old_root.labels() == ("A", "B")
    assert not hasattr(plain.parse(StringIO(INSTANCE)).root, "labels")
    assert new.parse(StringIO(INSTANCE)).root.labels() == ("later", "A", "B")


def test_compile_captures_snapshot_before_reading_input():
    builder = Extensions()
    builder.for_type("Another", B)

    class Source(StringIO):
        def read(self, size=-1):
            builder.for_type("Another", A)
            return super().read(size)

    compiled = Schema.compile(Source(XSD), extensions=builder)
    assert not issubclass(compiled.classes["Another"], A)
    assert issubclass(compiled.classes["Another"], B)
    assert issubclass(Schema.compile(StringIO(XSD), extensions=builder).classes["Another"], A)


def test_include_copies_selected_records_in_source_order():
    source = Extensions()
    source.for_type("Another", B)
    source.for_type("Another", A)
    source.for_namespace(None, A)
    source.for_type("Another", Later)
    selected = Extensions()
    selected.include(source, only=[Later, A], exclude=[B])
    source.for_type("Extra", A)
    selected.include(selected, only=[])
    assert [record.mixin for record in selected.snapshot("xsd").registrations] == [A, A, Later]

    filtered = Extensions()
    filtered.include(source, exclude=[B, Later])
    assert [record.selector.kind for record in filtered.snapshot("xsd").registrations] == [
        "for_type",
        "for_namespace",
        "for_type",
    ]


def test_include_filters_by_class_identity_even_with_equal_classes():
    class Meta(type):
        def __eq__(self, other):
            return True

    class First(metaclass=Meta):
        pass

    class Second(metaclass=Meta):
        pass

    source = Extensions()
    source.for_type("Another", First)
    source.for_type("Another", Second)
    builder = Extensions()
    builder.include(source, only=[First], exclude=[Second])
    (registration,) = builder.snapshot("xsd").registrations
    assert registration.mixin is First


@pytest.mark.parametrize(
    ("filters", "message"),
    [
        ({"only": [Later]}, "unknown.*only"),
        ({"exclude": [Later]}, "unknown.*exclude"),
        ({"only": [A], "exclude": [A]}, "both only and exclude"),
    ],
)
def test_invalid_include_filters_leave_builder_untouched(filters, message):
    source = Extensions()
    source.for_type("Another", A)
    selected = Extensions()
    selected.for_type("Another", B)
    with pytest.raises(ValueError, match=message):
        selected.include(source, **filters)
    (registration,) = selected.snapshot("xsd").registrations
    assert registration.mixin is B


def test_snapshot_and_selector_records_are_immutable():
    from pyxsd import ExtensionRegistration, ExtensionSelector, ExtensionSnapshot

    builder = Extensions()
    builder.for_type("Another", A, required=True)
    snapshot = builder.snapshot("xsd")
    assert isinstance(snapshot, ExtensionSnapshot)
    assert snapshot.binding == "xsd"
    (registration,) = snapshot.registrations
    assert isinstance(registration, ExtensionRegistration)
    assert isinstance(registration.selector, ExtensionSelector)
    assert registration.selector.kind == "for_type"
    assert registration.selector.arguments == ("Another",)
    assert registration.selector.required is True
    with pytest.raises(FrozenInstanceError):
        snapshot.registrations = ()
    with pytest.raises(AttributeError):
        registration.mixin = B
    with pytest.raises(FrozenInstanceError):
        registration.selector.arguments = ()


def _must_not_run(_):
    pytest.fail("taking a snapshot must not invoke a selector")


@pytest.mark.parametrize(
    ("method", "args", "kwargs", "bindings", "receiver", "arguments"),
    [
        (
            "for_element",
            ("{https://example.test/svg}rect",),
            {"fallback": "view"},
            ("rng", "xml"),
            "direct",
            ("{https://example.test/svg}rect", "view"),
        ),
        ("for_element", ("rect",), {}, ("rng", "xml"), "direct", ("rect", None)),
        ("for_route", ("route-1",), {}, ("rng",), "direct", ("route-1",)),
        (
            "for_node",
            (),
            {"path": "/{https://example.test/svg}svg/rect[2]"},
            ("xml",),
            "direct",
            ("/{https://example.test/svg}svg/rect[2]", None),
        ),
        ("for_node", (), {"predicate": _must_not_run}, ("xml",), "direct", (None, _must_not_run)),
        (
            "for_occurrence",
            ("/root/child[2]",),
            {},
            ("xsd", "rng", "xml"),
            "view",
            ("/root/child[2]",),
        ),
        ("for_pointer", ("",), {}, ("json", "toml", "yaml"), "view", ("",)),
        ("for_pointer", ("/a~1b/~0/0",), {}, ("json", "toml", "yaml"), "view", ("/a~1b/~0/0",)),
        (
            "for_schema",
            ("https://example.test/schema", "/$defs/value"),
            {},
            ("json",),
            "view",
            ("https://example.test/schema", "/$defs/value"),
        ),
        ("for_schema", (None, ""), {}, ("json",), "view", (None, "")),
        ("where", (_must_not_run,), {}, ("xsd",), "direct", (_must_not_run,)),
    ],
)
def test_selector_metadata_and_binding_restrictions(
    method, args, kwargs, bindings, receiver, arguments
):
    ext = Extensions()
    register = getattr(ext, method)
    assert register(*args, **kwargs, required=True)(A) is A
    assert register(*args, **kwargs, mixin=B) is None
    for binding in ("xsd", "rng", "xml", "json", "toml", "yaml"):
        if binding not in bindings:
            with pytest.raises(PyXSDError, match=rf"{binding}.*snapshot.*{method}.*unsupported"):
                ext.snapshot(binding)
            continue
        first, second = ext.snapshot(binding).registrations
        assert first.mixin is A and second.mixin is B
        assert first.selector.kind == method
        assert first.selector.arguments == arguments
        assert first.selector.receiver == receiver
        assert first.selector.bindings == bindings
        assert first.selector.required is True and second.selector.required is False


def test_unknown_binding_even_with_empty_builder():
    with pytest.raises(ValueError, match=r"rnc.*snapshot.*binding"):
        Extensions().snapshot("rnc")


@pytest.mark.parametrize(
    ("method", "args", "kwargs"),
    [
        ("for_element", ("",), {}),
        ("for_element", (5,), {}),
        ("for_element", ("p:rect",), {}),
        ("for_element", ("{urn:x}*",), {}),
        ("for_element", ("rect[2]",), {}),
        ("for_element", ("rect",), {"fallback": "direct"}),
        ("for_route", ("",), {}),
        ("for_route", (None,), {}),
        ("for_route", ("a b",), {}),
        ("for_node", (), {}),
        ("for_node", (), {"path": "/root", "predicate": _must_not_run}),
        ("for_node", (), {"predicate": "not callable"}),
        ("for_node", (), {"path": "root"}),
        ("for_occurrence", ("/root/@id",), {}),
        ("for_occurrence", ("/root[0]",), {}),
        ("for_occurrence", (1,), {}),
        ("for_pointer", ("root",), {}),
        ("for_pointer", ("/~2",), {}),
        ("for_pointer", (None,), {}),
        ("for_schema", ("", ""), {}),
        ("for_schema", ("urn:test#anchor", ""), {}),
        ("for_schema", ("urn:with space", ""), {}),
        ("for_schema", (5, ""), {}),
        ("for_schema", ("urn:test", "#/properties"), {}),
        ("for_type", ("Another",), {"required": "yes"}),
        ("for_type", ("Another",), {"mixin": "not a class"}),
        ("where", ("not callable",), {}),
    ],
)
def test_selector_syntax_fails_at_registration(method, args, kwargs):
    with pytest.raises((ValueError, TypeError), match=rf"register.*{method}"):
        getattr(Extensions(), method)(*args, **kwargs)


def test_compile_rejects_unsupported_selector_before_opening_xsd():
    ext = Extensions()
    ext.for_element("root", mixin=A)
    with pytest.raises(PyXSDError, match=r"xsd.*snapshot.*for_element.*unsupported"):
        Schema.compile("missing.xsd", extensions=ext)


def test_xsd_required_declaration_can_be_lazy_without_being_instantiated():
    ext = Extensions()
    ext.where(lambda er: getattr(er, "_alternativeInline", False), B, required=True)
    ext.for_type("Missing", A)
    schema = Schema.compile(StringIO(XSD), extensions=ext)
    schema.require_valid()
    (missed,) = schema.unmatched_extensions
    assert missed.selector.arguments == ("Missing",)
    assert schema.parse(StringIO(INSTANCE)).root.labels() == ("B",)


def test_xsd_required_miss_has_compile_diagnostic():
    ext = Extensions()
    ext.for_namespace("urn:missing", A, required=True)
    with pytest.raises(PyXSDError, match=r"xsd.*compile.*for_namespace.*urn:missing.*required"):
        Schema.compile(StringIO(XSD), extensions=ext)


def test_xsd_occurrence_selector_does_not_select_a_type():
    ext = Extensions()
    ext.for_occurrence("/root", mixin=A, required=True)
    schema = Schema.compile(StringIO(XSD), extensions=ext)
    assert schema.unmatched_extensions == ()
    assert schema.extension_snapshot.registrations[0].mixin is A
    assert not isinstance(schema.parse(StringIO(INSTANCE)).root, A)


def test_xsd_path_precedence_conflict_identifies_the_terminal_type():
    class Derived(A):
        pass

    xsd = XSD.replace(
        '<xs:complexType name="Another"/>',
        '<xs:complexType name="Another"/><xs:element name="other" type="Another"/>',
    )
    ext = Extensions()
    ext.for_path("/other", Derived, required=True)
    ext.for_path("/other", A)
    with pytest.raises(PyXSDError, match=r"xsd compile.*for_path.*'/other'.*'Another'.*MRO"):
        Schema.compile(StringIO(xsd), extensions=ext)


def test_legacy_xsd_path_resolves_a_prefixed_terminal_type():
    xsd = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
                        targetNamespace="urn:legacy" xmlns:m="urn:legacy">
      <xs:complexType name="Leaf"/>
      <xs:element name="leaf" type="m:Leaf"/>
    </xs:schema>"""
    ext = Extensions()
    ext.for_path("/leaf", B)
    schema = Schema.compile(StringIO(xsd), extensions=ext, mode=ParseModes.STRICT)
    assert schema.parse(StringIO("<leaf/>")).root.labels() == ("B",)


def test_xsd_conflicting_precedence_has_compile_diagnostic():
    class Derived(A):
        pass

    ext = Extensions()
    ext.for_type("Another", Derived)
    ext.for_type("Another", A)
    with pytest.raises(PyXSDError, match=r"xsd.*compile.*for_type.*Another.*resolution order"):
        Schema.compile(StringIO(XSD), extensions=ext)


def test_lazy_xsd_conflict_is_reported_on_each_parse():
    class Derived(A):
        pass

    selections = []

    def select_inline(er):
        if getattr(er, "_alternativeInline", False):
            selections.append(er.name)
            return True
        return False

    ext = Extensions()
    ext.where(select_inline, Derived)
    ext.where(select_inline, A)
    schema = Schema.compile(StringIO(XSD), extensions=ext)
    schema.require_valid()
    selection_counts = []
    for _ in range(2):
        document = schema.parse(StringIO(INSTANCE))
        assert document.report.has_errors
        (issue,) = [issue for issue in document.report.issues if issue.code == "extension-class"]
        assert "xsd load" in issue.message
        assert "where" in issue.message
        assert "resolution order" in issue.message
        selection_counts.append(len(selections))
    assert selection_counts[0] > 0
    assert selection_counts[1] == selection_counts[0]


def test_unrelated_xsd_class_error_is_not_attributed_to_extensions():
    from xml.etree import ElementTree

    from pyxsd.element_representatives.element_representative import ElementRepresentative

    ext = Extensions()
    ext.for_type("Missing", A)
    compiled = Schema.compile(StringIO(XSD), extensions=ext)
    root = ElementTree.fromstring(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:simpleType name="InvalidBases"><xs:restriction base="xs:string"/></xs:simpleType>'
        "</xs:schema>"
    )
    schema_er = ElementRepresentative.factory(root, None)
    (simple,) = schema_er.processedChildren
    string_type = "{http://www.w3.org/2001/XMLSchema}string"
    simple.superClassNames = [string_type, string_type]
    with pytest.raises(TypeError, match=r"duplicate base"):
        simple.clsFor(compiled._host)
