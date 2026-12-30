from dataclasses import FrozenInstanceError
from decimal import Decimal
from io import StringIO

import pytest
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from pyxsd import Extensions, PyXSDError, ValidationError, operation, xsd_data_types
from pyxsd.schemaless import JsonLimits, TypePolicy, from_data, from_json, from_toml, from_yaml
from pyxsd.schemaless.errors import JsonLimitError
from pyxsd.schemaless.json_schema import SchemaGuidance


class Pointer:
    def by_pointer(self):
        return self.pointer


class Referenced:
    @operation
    def label(self) -> str:
        return "reference"


class InPlace:
    @operation
    def label(self) -> str:
        return "in-place"


def _addresses(view):
    return tuple((item.resource, item.schema_pointer) for item in view.applied_schemas)


def test_same_local_pointer_different_resources():
    main = "https://example.test/root"
    other = "https://example.test/common"
    alias = "https://example.test/retrieval"
    registry = Registry().with_resource(
        alias, DRAFT202012.create_resource({"$id": other, "allOf": [{"type": "number"}]})
    )
    schema = {"$id": main, "$ref": alias, "allOf": [{"type": "integer"}]}
    extensions = Extensions()
    extensions.for_pointer("", mixin=Pointer)
    extensions.for_schema(other, "/allOf/0", mixin=Referenced)
    extensions.for_schema(main, "/allOf/0", mixin=InPlace)
    doc = from_json("1.0", json_schema=schema, reference_registry=registry, extensions=extensions)
    view = doc.view_at("")
    assert _addresses(view) == ((main, ""), (other, ""), (other, "/allOf/0"), (main, "/allOf/0"))
    assert view.label() == "in-place"
    (published,) = doc.methods_at("").operations
    assert published.selector.arguments == (main, "/allOf/0")
    with pytest.raises(FrozenInstanceError):
        view.applied_schemas[0].resource = "changed"

    extensions = Extensions()
    extensions.for_schema(other, "/allOf/0", mixin=Referenced, required=True)
    referenced = from_data(
        1, json_schema=schema, reference_registry=registry, extensions=extensions
    )
    assert referenced.view_at("").label() == "reference"

    extensions = Extensions()
    extensions.for_pointer("", mixin=Pointer)
    extensions.for_schema(main, "/allOf/0", mixin=InPlace)
    invalid = from_json(
        "1.5", json_schema=schema, reference_registry=registry, extensions=extensions
    )
    invalid_view = invalid.view_at("")
    assert invalid_view.applied_schemas == ()
    assert invalid_view.by_pointer() == ""
    assert not hasattr(invalid_view, "label")
    assert invalid.report.error_count == 1
    with pytest.raises(ValidationError) as error:
        invalid.require_valid()
    assert error.value.report is invalid.report
    assert invalid.report.issues[0].location.schema_pointer == "/allOf/0/type"


def test_nested_resources_keep_local_paths_through_pointer_and_anchor_references():
    outer = "https://example.test/schemas/root"
    nested = "https://example.test/schemas/local/nested"
    deeper = "https://example.test/schemas/deeper"
    schema = {
        "$id": outer,
        "$defs": {
            "nested": {
                "$id": "local/nested",
                "$defs": {
                    "deeper": {
                        "$id": "../deeper",
                        "properties": {"a/~": {"$anchor": "value", "type": "integer"}},
                    },
                    "yes": True,
                },
            },
        },
        "properties": {
            "byPointer": {"$ref": "#/$defs/nested/$defs/deeper"},
            "byAnchor": {"$ref": "deeper#value"},
            "byBoolean": {"$ref": "local/nested#/$defs/yes"},
            "inline": {"$id": "inline", "properties": {"n": True}},
        },
    }
    doc = from_data(
        {"byPointer": {"a/~": 1}, "byAnchor": 1, "byBoolean": None, "inline": {"n": None}},
        json_schema=schema,
    )
    assert _addresses(doc.view_at("/byPointer")) == ((outer, "/properties/byPointer"), (deeper, ""))
    assert _addresses(doc.view_at("/byPointer/a~1~0")) == ((deeper, "/properties/a~1~0"),)
    assert _addresses(doc.view_at("/byAnchor")) == (
        (outer, "/properties/byAnchor"),
        (deeper, "/properties/a~1~0"),
    )
    assert _addresses(doc.view_at("/byBoolean")) == (
        (outer, "/properties/byBoolean"),
        (nested, "/$defs/yes"),
    )
    assert _addresses(doc.view_at("/inline")) == (("https://example.test/schemas/inline", ""),)
    assert _addresses(doc.view_at("/inline/n")) == (
        ("https://example.test/schemas/inline", "/properties/n"),
    )


def test_anonymous_root_repeated_definitions_and_failed_branches():
    class NamedSource(StringIO):
        name = "display.json"

    schema = {
        "$defs": {"left": {"type": "integer"}, "right": {"type": "integer"}},
        "properties": {
            "a": {
                "allOf": [{"$ref": "#/$defs/left"}, {"$ref": "#/$defs/left"}],
                "anyOf": [{"type": "string"}, {"$ref": "#/$defs/right"}],
            }
        },
    }
    extensions = Extensions()
    extensions.for_schema(None, "/$defs/left", mixin=Referenced)
    extensions.for_schema(None, "/properties/a/anyOf/0", mixin=InPlace)
    pins = TypePolicy.native().with_pin("/a", "xs:decimal")
    doc = from_json(
        NamedSource('{"a":1.00}'), json_schema=schema, types=pins, extensions=extensions
    )
    assert _addresses(doc.view_at("")) == ((None, ""),)
    view = doc.view_at("/a")
    assert _addresses(view) == (
        (None, "/properties/a"),
        (None, "/properties/a/allOf/0"),
        (None, "/$defs/left"),
        (None, "/properties/a/allOf/1"),
        (None, "/properties/a/anyOf/1"),
        (None, "/$defs/right"),
    )
    assert view.label() == "reference"
    assert view.location.source == "display.json"
    assert view.location.schema_pointer is None
    assert type(view.value()) is Decimal
    assert type(view.value(typed=True)) is xsd_data_types.Decimal
    assert doc.types is pins
    assert doc.to_json() == '{"a": 1.00}'


def test_base_uri_names_a_schema_even_without_an_id():
    uri = "https://example.test/base"
    doc = from_json("null", json_schema=True, base_uri=uri)
    assert _addresses(doc.view_at("")) == ((uri, ""),)


def test_multiple_retrieval_aliases_for_one_canonical_schema_coalesce():
    uri = "https://example.test/canonical"
    first, second = "https://example.test/first", "https://example.test/second"
    registry = Registry().with_resources(
        (alias, DRAFT202012.create_resource({"$id": uri, "type": "integer"}))
        for alias in (first, second)
    )
    extensions = Extensions()
    extensions.for_schema(uri, "", mixin=Referenced, required=True)
    doc = from_data(
        1,
        json_schema={"allOf": [{"$ref": first}, {"$ref": second}]},
        reference_registry=registry,
        extensions=extensions,
    )
    view = doc.view_at("")
    assert view.schema_coverage_complete
    assert _addresses(view) == ((None, ""), (None, "/allOf/0"), (uri, ""), (None, "/allOf/1"))
    assert view.label() == "reference"


@pytest.mark.parametrize(
    ("reader", "source"), [(from_json, "null"), (from_toml, ""), (from_yaml, "null")]
)
def test_no_json_guidance_has_no_applications(reader, source):
    view = reader(source).view_at("")
    assert view.applied_schemas == ()
    assert not view.schema_coverage_complete


def test_required_application_distinguishes_no_match_from_unknown_coverage():
    extensions = Extensions()
    extensions.for_schema(None, "/properties/missing", mixin=Referenced, required=True)
    with pytest.raises(PyXSDError, match=r"json load extension for_schema.*no required occurrence"):
        from_json('{"present":null}', json_schema={"properties": {}}, extensions=extensions)
    for schema in (None, False):
        with pytest.raises(PyXSDError, match=r"json load extension for_schema.*incomplete"):
            from_json('{"present":null}', json_schema=schema, extensions=extensions)


def test_short_circuited_unavailable_evidence_cannot_authorize_any_candidate():
    schema = {
        "anyOf": [
            {"properties": {"a": True}},
            {"$ref": "https://example.test/unavailable"},
        ],
        "properties": {"a": True},
    }
    extensions = Extensions()
    extensions.for_pointer("/a", mixin=Pointer)
    extensions.for_schema(None, "/properties/a", mixin=Referenced)
    doc = from_json('{"a":null}', json_schema=schema, extensions=extensions)
    view = doc.view_at("/a")
    assert doc.is_valid
    assert view.by_pointer() == "/a"
    assert view.applied_schemas == ()
    assert not view.schema_coverage_complete
    assert not hasattr(view, "label")

    extensions.for_schema(None, "/properties/a", mixin=Referenced, required=True)
    with pytest.raises(PyXSDError, match=r"for_schema.*incomplete"):
        from_json('{"a":null}', json_schema=schema, extensions=extensions)


def test_duplicate_nested_resource_addresses_cannot_authorize_methods():
    uri = "https://example.test/duplicated"
    schema = {"properties": {"a": {"$id": uri}, "b": {"$id": uri}}}
    extensions = Extensions()
    extensions.for_schema(uri, "", mixin=Referenced)
    doc = from_json('{"a":null,"b":null}', json_schema=schema, extensions=extensions)
    for pointer in ("/a", "/b"):
        view = doc.view_at(pointer)
        assert view.applied_schemas == ()
        assert not view.schema_coverage_complete
        assert not hasattr(view, "label")
    assert doc.is_valid


def test_duplicate_anchors_do_not_authorize_the_target_selected_by_registry_order():
    schema = {"$defs": {"one": {"$anchor": "n"}, "two": {"$anchor": "n"}}, "$ref": "#n"}
    view = from_json("null", json_schema=schema).view_at("")
    assert not view.schema_coverage_complete
    assert view.applied_schemas == ()


def test_reference_to_a_duplicated_resource_has_no_proven_target():
    uri = "https://example.test/duplicated"
    schema = {"$defs": {"a": {"$id": uri}, "b": {"$id": uri}}, "$ref": uri}
    view = from_json("null", json_schema=schema).view_at("")
    assert view.document.is_valid
    assert not view.schema_coverage_complete
    assert view.applied_schemas == ()


def test_reference_whose_dynamic_scope_changes_the_resource_is_not_static_evidence():
    outer = "https://example.test/outer"
    inner = "https://example.test/inner"
    schema = {
        "$id": outer,
        "$dynamicAnchor": "value",
        "type": "object",
        "properties": {"entry": {"$ref": inner}},
        "$defs": {
            "inner": {
                "$id": inner,
                "$defs": {"default": {"$dynamicAnchor": "value", "const": "inner"}},
                "properties": {"part": {"$ref": "#value"}},
            },
        },
    }
    doc = from_json('{"entry":{"part":{}}}', json_schema=schema)
    assert doc.is_valid
    view = doc.view_at("/entry/part")
    assert not view.schema_coverage_complete
    assert view.applied_schemas == ()


@pytest.mark.parametrize(
    ("schema", "raw", "pointer"),
    [
        ({"contains": True}, "[null]", "/0"),
        ({"unevaluatedItems": True}, "[null]", "/0"),
        ({"unevaluatedProperties": True}, '{"x":null}', "/x"),
        ({"$dynamicRef": "#n", "$defs": {"n": {"$dynamicAnchor": "n"}}}, "null", ""),
        ({"$ref": "#n", "$defs": {"n": {"$dynamicAnchor": "n"}}}, "null", ""),
        ({"$ref": "#/default", "default": {"type": "null"}}, "null", ""),
        (
            {
                "patternProperties": {"(x)": True, r"^(a)(b)\2$": True},
                "additionalProperties": True,
            },
            '{"abb":null}',
            "/abb",
        ),
    ],
)
def test_untracked_applicators_or_reference_locations_are_incomplete(schema, raw, pointer):
    doc = from_json(raw, json_schema=schema)
    assert doc.is_valid
    view = doc.view_at(pointer)
    assert not view.schema_coverage_complete
    assert view.applied_schemas == ()


@pytest.mark.parametrize(
    ("schema", "raw", "pointer", "schema_pointer"),
    [
        (
            {"properties": {"known": True}, "unevaluatedProperties": True},
            '{"known":null,"other":null}',
            "/known",
            "/properties/known",
        ),
        (
            {"prefixItems": [True], "items": True, "unevaluatedItems": True},
            "[null,null]",
            "/1",
            "/items",
        ),
        (
            {"prefixItems": [True], "unevaluatedItems": True},
            "[null,null]",
            "/0",
            "/prefixItems/0",
        ),
    ],
)
def test_unevaluated_keywords_cannot_apply_to_members_covered_in_place(
    schema, raw, pointer, schema_pointer
):
    extensions = Extensions()
    extensions.for_schema(None, schema_pointer, mixin=Referenced, required=True)
    doc = from_json(raw, json_schema=schema, extensions=extensions)
    view = doc.view_at(pointer)
    assert view.schema_coverage_complete
    assert _addresses(view) == ((None, schema_pointer),)
    assert view.label() == "reference"


def test_required_finds_proven_match_despite_incomplete_evidence_elsewhere():
    schema = {
        "properties": {
            "unknown": {"anyOf": [True, {"$ref": "https://example.test/unavailable"}]},
            "known/~": {"items": True},
        },
    }
    extensions = Extensions()
    extensions.for_schema(None, "/properties/known~1~0/items", mixin=Referenced, required=True)
    doc = from_json('{"unknown":null,"known/~":[null]}', json_schema=schema, extensions=extensions)
    assert not doc.view_at("/unknown").schema_coverage_complete
    assert doc.view_at("/known~1~0/0").schema_coverage_complete
    assert doc.view_at("/known~1~0/0").label() == "reference"
    assert doc.view_at("/known~1~0/0").value() is None


def test_view_application_information_is_protected():
    class Shadow:
        applied_schemas = ()

    extensions = Extensions()
    extensions.for_schema(None, "", mixin=Shadow)
    with pytest.raises(PyXSDError, match=r"for_schema.*protected.*applied_schemas"):
        from_json("null", json_schema=True, extensions=extensions)


def test_required_schema_lookup_honors_json_limits():
    extensions = Extensions()
    extensions.for_schema(None, "/items", mixin=Referenced, required=True)
    args = {"json_schema": {"items": True}, "extensions": extensions}
    doc = from_json("[null]", limits=JsonLimits(max_values=2), **args)
    assert doc.view_at("/0").label() == "reference"
    with pytest.raises(JsonLimitError):
        from_json("[null,null]", limits=JsonLimits(max_values=2), **args)


def test_schema_lookup_is_lazy_and_never_revalidates(monkeypatch):
    validations, looked_up = [], []
    evaluate = SchemaGuidance._evaluate

    def record_evaluation(self, value, **kwargs):
        validations.append(value)
        report, applied = evaluate(self, value, **kwargs)
        occurrences = applied.occurrences_at

        def record_lookup(pointer):
            looked_up.append(pointer)
            return occurrences(pointer)

        applied.occurrences_at = record_lookup
        return report, applied

    monkeypatch.setattr(SchemaGuidance, "_evaluate", record_evaluation)
    doc = from_json('{"a":null}', json_schema={"properties": {"a": True}})
    view = doc.view_at("/a")
    location = view.location
    assert looked_up == []
    assert location.schema_pointer is None
    assert view.location is location
    validations.clear()

    extensions = Extensions()
    extensions.for_schema(None, "/properties/a", mixin=Referenced)
    doc = from_json(
        '{"a":null,"b":null}', json_schema={"properties": {"a": True}}, extensions=extensions
    )
    assert looked_up == []
    assert doc.view_at("/a").label() == "reference"
    assert "b" not in "".join(looked_up)
    assert validations == [{"a": None, "b": None}]

    looked_up.clear()
    extensions.for_schema(None, "/properties/a", mixin=Referenced, required=True)
    from_json('{"a":null,"b":null}', json_schema={"properties": {"a": True}}, extensions=extensions)
    assert looked_up == ["", "/a"]
    assert len(validations) == 2
