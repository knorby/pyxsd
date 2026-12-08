"""Import selected JSON text and retain source evidence in schema diagnostics."""

import sys
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal
from types import MappingProxyType
from uuid import UUID

import pytest

from pyxsd import schemaless
from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    AdapterInput,
    CapabilityUnavailable,
    FormatRef,
    ImportAdapter,
    ImportedOccurrence,
    ImportOutcome,
    JsonSchemaValidator,
    JsonTextImporter,
    Occurrence,
    PipelineDocument,
    Remediation,
    ValidatedXdmView,
    ValidationOutcome,
    ValidationReport,
    ValidatorAdapter,
    Validity,
    XPathSelector,
)
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xdm import XdmAtomic, XdmMap


def _import(occurrence, importer=None):
    context = AdapterContext("import-json")
    if importer is None:
        importer = JsonTextImporter()
    outcome = importer.import_occurrence(occurrence, context)
    return ImportedOccurrence.from_occurrence(
        occurrence, outcome.document, action_id=context.action_id, native=outcome.native
    )


def _validate(validator, imported, *, policy=None, view=None):
    return validator.validate(
        AdapterInput(imported.document, occurrence=imported, view=view),
        AdapterContext("validate-json", resource_policy=policy),
    )


def test_json_import_keeps_the_parsed_document_and_uses_its_xdm(valid_occurrence, monkeypatch):
    parse = schemaless.from_json
    parsed = []

    def record(text, **options):
        assert text == ' {"items": [{"n": 3}], "nested": {"a/b~c": 7}} '
        result = parse(text, **options)
        parsed.append(result)
        return result

    monkeypatch.setattr(schemaless, "from_json", record)
    context = AdapterContext("import-json")
    result = JsonTextImporter().import_occurrence(valid_occurrence, context)
    assert type(result) is ImportOutcome
    assert result.native is parsed[0]
    assert result.native.to_data() == {"items": [{"n": 3}], "nested": {"a/b~c": 7}}
    assert type(result.document) is PipelineDocument
    assert result.document.format == FormatRef("application/json")
    assert isinstance(result.document.xdm[0], XdmMap)
    assert result.document.resources is None
    provenance = result.document.provenance
    assert provenance.action_id == context.action_id
    assert len(provenance.parents) == 1
    assert provenance.parents[0] is valid_occurrence.origin
    assert provenance.source is valid_occurrence.origin.source


def test_json_schema_result_retains_xml_occurrence_and_root_pointer(valid_occurrence):
    context = AdapterContext("import-json")
    outcome = JsonTextImporter().import_occurrence(valid_occurrence, context)
    imported = ImportedOccurrence.from_occurrence(
        valid_occurrence, outcome.document, action_id=context.action_id, native=outcome.native
    )
    result = _validate(JsonSchemaValidator({"type": "object", "required": ["version"]}), imported)

    assert imported.native is outcome.native
    assert imported.item is valid_occurrence.item
    assert imported.node_id is valid_occurrence.node_id
    assert imported.path is valid_occurrence.path
    assert imported.ordinal is valid_occurrence.ordinal
    assert imported.origin is valid_occurrence.origin
    assert imported.action_id == context.action_id
    assert result.occurrence is imported
    assert result.validity is Validity.INVALID
    (issue,) = result.report.issues
    assert issue.code == "json-schema-invalid"
    assert issue.location.pointer == ""
    assert issue.location.node_id == str(imported.node_id)
    assert issue.location.path is imported.path
    assert result.native_document.to_data() == imported.native.to_data()
    assert result.native_report is result.native_document.report
    assert issue.location.native is result.native_report.errors[0]
    assert issue.message == "The value fails the JSON Schema 'required' constraint"
    assert result.validated_view is None


def test_valid_json_schema_result_retains_engine_document_and_ignores_view(
    valid_occurrence, json_payloads, monkeypatch
):
    imported = _import(valid_occurrence)
    from_data = schemaless.from_data
    validated = []

    def record(value, **options):
        document = from_data(value, **options)
        validated.append(document)
        return document

    monkeypatch.setattr(schemaless, "from_data", record)
    view = ValidatedXdmView("xml-validation", json_payloads.tree, json_payloads.provenance)
    result = _validate(JsonSchemaValidator('{"type": "object"}'), imported, view=view)
    assert result.validity is Validity.VALID
    assert result.report.issues == ()
    assert result.native_document is validated[0]
    assert result.native_document is not imported.native
    assert result.native_document.to_data() == imported.native.to_data()
    assert result.occurrence is imported
    assert result.validated_view is None


def test_nested_errors_keep_escaped_json_pointers_and_the_xml_location(valid_occurrence):
    schema = {
        "properties": {
            "items": {"items": {"properties": {"n": {"type": "string"}}}},
            "nested": {"properties": {"a/b~c": {"type": "boolean"}}},
        }
    }
    result = _validate(JsonSchemaValidator(schema), _import(valid_occurrence))
    assert result.validity is Validity.INVALID
    assert [issue.location.pointer for issue in result.report] == [
        "/items/0/n",
        "/nested/a~1b~0c",
    ]
    for issue in result.report:
        assert issue.location.node_id == str(valid_occurrence.node_id)
        assert issue.location.path == valid_occurrence.path


def test_atomic_text_is_imported_without_inventing_a_node_id(json_payloads):
    (selected,) = XPathSelector("string(/root/payload[2])").evaluate(
        json_payloads, action_id="select"
    )
    assert isinstance(selected.item, XdmAtomic)
    imported = _import(selected)
    assert imported.native.to_data() == {"version": 2}
    (issue,) = _validate(JsonSchemaValidator(False), imported).report.issues
    assert issue.location.node_id is None
    assert issue.location.pointer == ""


@pytest.mark.parametrize(
    ("expression", "kind"),
    [
        ("/root", "element"),
        ("/", "document"),
        ("/root/@id", "attribute"),
        ("/root/comment()", "comment"),
        ("/root/processing-instruction()", "processing-instruction"),
        ("map{}", "map"),
        ("[]", "array"),
        ("function() { 1 }", "function"),
    ],
)
def test_import_rejects_non_text_occurrence_kinds(document_from_xml, expression, kind):
    source = document_from_xml(b'<root id="1"><!--comment--><?test value?></root>')
    (selected,) = XPathSelector(expression).evaluate(source, action_id="select")
    with pytest.raises(AdapterExecutionError, match=f"import-json.*{kind}") as error:
        _import(selected)
    assert error.value.reason == "shape"
    assert error.value.adapter_id == "pyxsd.json-text"


def test_fan_out_keeps_distinct_source_nodes_and_import_documents(json_payloads):
    sources = XPathSelector("/root/payload/text()").evaluate(json_payloads, action_id="select")
    importer = JsonTextImporter()
    first, second = (_import(selected, importer) for selected in sources)
    assert first.node_id != second.node_id
    assert first.item is sources[0].item
    assert second.item is sources[1].item
    assert first.path is sources[0].path
    assert second.path is sources[1].path
    assert first.document is not second.document
    assert first.native is not second.native
    for occurrence in (first, second):
        provenance = occurrence.document.provenance
        assert provenance.parents == (json_payloads.provenance,)
        assert provenance.parents[0] is json_payloads.provenance
        assert provenance.source is json_payloads.provenance.source
        assert provenance.action_id == "import-json"
    assert json_payloads.provenance.action_id is None


def test_malformed_occurrence_is_not_document_invalidity(invalid_json_occurrence):
    with pytest.raises(schemaless.JsonParseError, match="Expecting value") as error:
        _import(invalid_json_occurrence)
    assert error.value.line == 1
    assert error.value.column == 13


def test_import_passes_through_engine_errors(valid_occurrence, monkeypatch):
    failure = schemaless.JsonParseError("original parse exception")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(schemaless, "from_json", fail)
    with pytest.raises(schemaless.JsonParseError) as error:
        _import(valid_occurrence)
    assert error.value is failure


def test_import_uses_native_limits(valid_occurrence):
    importer = JsonTextImporter(limits=schemaless.JsonLimits(max_bytes=1))
    with pytest.raises(schemaless.JsonLimitError):
        _import(valid_occurrence, importer)


def test_import_uses_scalar_pins_in_xdm_conversion(json_payloads):
    (source,) = XPathSelector("""'"42"'""").evaluate(json_payloads, action_id="select")
    importer = JsonTextImporter(types=schemaless.TypePolicy.native().with_pin("", "xs:integer"))
    imported = _import(source, importer)
    (item,) = imported.document.xdm
    assert isinstance(item, XdmAtomic)
    assert item.value == 42
    assert imported.native.to_data() == "42"
    with pytest.raises(schemaless.ScalarTypeError, match="pointer"):
        _import(replace(source, item=XdmAtomic.string('"no"')), importer)
    named_pin = JsonTextImporter(types=schemaless.TypePolicy("native", {"": "integer"}))
    assert _import(source, named_pin).document.xdm == imported.document.xdm


def test_invalid_schema_is_operational(valid_occurrence):
    validator = JsonSchemaValidator({"type": "not-a-json-type"})
    with pytest.raises(schemaless.JsonSchemaError, match="Invalid JSON Schema"):
        _validate(validator, _import(valid_occurrence))


def test_schema_operation_error_is_not_wrapped(valid_occurrence, monkeypatch):
    failure = schemaless.JsonSchemaError("original schema exception")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(schemaless, "from_data", fail)
    with pytest.raises(schemaless.JsonSchemaError) as error:
        _validate(JsonSchemaValidator(True), _import(valid_occurrence))
    assert error.value is failure


def test_missing_schema_extra_reuses_engine_remediation(valid_occurrence, monkeypatch, tmp_path):
    from tests.schemaless.test_optional_dependency import _BlockOptionalModules

    blocker = _BlockOptionalModules()
    for name in tuple(sys.modules):
        if name.partition(".")[0] in blocker.blocked:
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [blocker, *sys.meta_path])
    monkeypatch.chdir(tmp_path)
    with pytest.raises(schemaless.JsonSchemaError) as engine:
        schemaless.from_data({}, json_schema=True)
    with pytest.raises(CapabilityUnavailable) as error:
        _validate(JsonSchemaValidator(True), _import(valid_occurrence))
    failure = error.value
    message = "JSON Schema guidance requires the pyxsd[jsonschema] extra"
    assert isinstance(failure, PyXSDError)
    assert str(failure) == str(engine.value) == message
    assert failure.code == "json-schema-extra"
    assert failure.codes == ("json-schema-extra",)
    assert failure.capabilities == ("json-schema",)
    assert failure.adapter_id == "pyxsd.json-schema"
    assert failure.remediation == Remediation(
        message, adapter_id="pyxsd.json-schema", capabilities=("json-schema",)
    )
    assert isinstance(failure.__cause__, schemaless.JsonSchemaError)
    assert not list(tmp_path.iterdir())


def test_policy_denial_propagates_the_original_exception(valid_occurrence):
    target = "https://schemas.example/child.json"
    base = "https://schemas.example/root.json"
    denial = ResourcePolicyError("reference denied")

    class DenyingPolicy:
        def read(self, source, *, base, purpose):
            assert (source, base, purpose) == (
                target,
                "https://schemas.example/root.json",
                "schema",
            )
            raise denial

        def parse(self, *args, **kwargs):
            pytest.fail("JSON Schema must not invoke the XML parser")

    with pytest.raises(ResourcePolicyError) as error:
        _validate(
            JsonSchemaValidator({"$ref": target}, base_uri=base),
            _import(valid_occurrence),
            policy=DenyingPolicy(),
        )
    assert error.value is denial


@pytest.mark.parametrize("reference", ["https://schemas.example/unregistered.json", "child.json"])
def test_unregistered_references_are_not_fetched(valid_occurrence, monkeypatch, reference):
    def reject(*args, **kwargs):
        pytest.fail("external schema must not be fetched without a policy")

    monkeypatch.setattr("urllib.request.urlopen", reject)
    monkeypatch.setattr("builtins.open", reject)
    monkeypatch.setattr("io.open", reject)
    with pytest.raises(schemaless.JsonSchemaError, match="reference"):
        _validate(JsonSchemaValidator({"$ref": reference}), _import(valid_occurrence))


def test_local_registry_and_format_flags_reach_engine(valid_occurrence):
    from referencing import Registry
    from referencing.jsonschema import DRAFT202012

    uri = "https://schemas.example/nested.json"
    registry = Registry().with_resource(uri, DRAFT202012.create_resource({"type": "object"}))
    validator = JsonSchemaValidator(
        {"$ref": "nested.json"},
        base_uri="https://schemas.example/root.json",
        reference_registry=registry,
    )
    assert _validate(validator, _import(valid_occurrence)).validity is Validity.VALID

    source = replace(
        valid_occurrence,
        item=XdmAtomic.string('"123E4567-E89B-12D3-A456-426614174000"'),
        node_id=None,
    )
    schema = {"format": "uuid"}
    typed = _validate(JsonSchemaValidator(schema, format_typing=True), _import(source))
    assert typed.native_document.value_at("", typed=True) == UUID(
        "123e4567-e89b-12d3-a456-426614174000"
    )
    bad = replace(source, item=XdmAtomic.string('"not-a-uuid"'))
    assert _validate(JsonSchemaValidator(schema), _import(bad)).validity is Validity.VALID
    asserting = JsonSchemaValidator(schema, format_assertion=True)
    assert _validate(asserting, _import(bad)).validity is Validity.INVALID


def test_integer_and_decimal_fidelity(valid_occurrence):
    source = replace(
        valid_occurrence,
        item=XdmAtomic.string('{"i": 9007199254740993, "n": 0.30000000000000000001}'),
        node_id=None,
    )
    imported = _import(source)
    schema = {
        "properties": {
            "i": {"type": "integer", "minimum": 9007199254740993},
            "n": {"minimum": Decimal("0.30000000000000000001"), "multipleOf": Decimal("1e-20")},
        }
    }
    result = _validate(JsonSchemaValidator(schema), imported)
    assert result.validity is Validity.VALID
    assert result.native_document.to_data() == imported.native.to_data()
    assert type(result.native_document.value_at("/i")) is int
    assert type(result.native_document.value_at("/n")) is Decimal
    assert result.native_document.value_at("/n") == Decimal("0.30000000000000000001")


class _Text(str):
    def __str__(self):
        return "override must not be used"


class _MisleadingText(str):
    def __eq__(self, other):
        return other == "native"

    def __hash__(self):
        return hash("native")


class _NameImpostor:
    def __eq__(self, other):
        return other == "integer"

    def __hash__(self):
        return hash("integer")


class _ByteLimit(int):
    def __lt__(self, other):
        return False


def test_importer_executes_the_plain_inference_mode_it_hashes(valid_occurrence):
    source = replace(valid_occurrence, item=XdmAtomic.string('"42"'), node_id=None)
    plain = JsonTextImporter(types=schemaless.TypePolicy.infer())
    disguised = JsonTextImporter(types=schemaless.TypePolicy(_MisleadingText("infer")))
    assert disguised.config_digest == plain.config_digest
    actual = _import(source, disguised).document.xdm
    assert actual == _import(source, plain).document.xdm
    assert actual[0].value == 42


def test_importer_resolves_pins_by_plain_name(valid_occurrence):
    source = replace(valid_occurrence, item=XdmAtomic.string('"42"'), node_id=None)
    plain = JsonTextImporter(types=schemaless.TypePolicy.native().with_pin("", "integer"))
    disguised = JsonTextImporter(
        types=schemaless.TypePolicy("native", {"": _MisleadingText("integer")})
    )
    assert disguised.config_digest == plain.config_digest
    assert _import(source, disguised).document.xdm[0].value == 42


def test_importer_executes_the_plain_limits_it_hashes(valid_occurrence):
    plain = JsonTextImporter(limits=schemaless.JsonLimits(max_bytes=1))
    disguised = JsonTextImporter(limits=schemaless.JsonLimits(max_bytes=_ByteLimit(1)))
    assert disguised.config_digest == plain.config_digest
    with pytest.raises(schemaless.JsonLimitError):
        _import(valid_occurrence, disguised)


class _Occurrence(Occurrence):
    pass


class _ImportedOccurrence(ImportedOccurrence):
    pass


class _Document(PipelineDocument):
    pass


@pytest.mark.parametrize(
    "field, value",
    [
        ("item", "x"),
        ("origin", None),
        ("ordinal", True),
        ("path", "/root"),
        ("document", None),
    ],
)
def test_imported_occurrence_direct_construction_validates_fields(valid_occurrence, field, value):
    imported = _import(valid_occurrence)
    with pytest.raises(TypeError, match=field):
        replace(imported, **{field: value})


def test_imported_occurrence_and_outcome_require_exact_documents_and_are_frozen(valid_occurrence):
    imported = _import(valid_occurrence)
    document = imported.document
    derived = _Document(document.xdm, document.format, provenance=document.provenance)
    with pytest.raises(TypeError, match="document"):
        ImportOutcome(derived)
    with pytest.raises(TypeError, match="document"):
        replace(imported, document=derived)
    result = ImportOutcome(document)
    assert result.native is None
    with pytest.raises(FrozenInstanceError):
        result.native = object()
    with pytest.raises(FrozenInstanceError):
        imported.native = None


def test_from_occurrence_accepts_a_plain_selection_and_normalizes_action_id(valid_occurrence):
    document = _import(valid_occurrence).document
    result = ImportedOccurrence.from_occurrence(valid_occurrence, document, action_id=_Text("act"))
    assert result.action_id == "act"
    assert type(result.action_id) is str
    assert result.document is document
    assert result.native is None
    for bad_action in (None, ""):
        with pytest.raises(TypeError, match="action_id"):
            ImportedOccurrence.from_occurrence(valid_occurrence, document, action_id=bad_action)
    with pytest.raises(TypeError, match="occurrence"):
        ImportedOccurrence.from_occurrence(result, document, action_id="act")


def test_adapter_values_admit_only_the_exact_occurrence_types(valid_occurrence):
    imported = _import(valid_occurrence)
    document = imported.document
    fields = (
        imported.item,
        imported.action_id,
        imported.origin,
        imported.ordinal,
        imported.node_id,
        imported.path,
    )
    report = ValidationReport()
    for occurrence in (None, valid_occurrence, imported):
        assert AdapterInput(document, occurrence=occurrence).occurrence is occurrence
        assert (
            ValidationOutcome(Validity.VALID, report, occurrence=occurrence).occurrence
            is occurrence
        )
    for invalid in (object(), _Occurrence(*fields), _ImportedOccurrence(*fields, document, None)):
        with pytest.raises(TypeError, match="occurrence"):
            AdapterInput(document, occurrence=invalid)
        with pytest.raises(TypeError, match="occurrence"):
            ValidationOutcome(Validity.VALID, report, occurrence=invalid)


def test_remediation_copies_display_data_as_plain_strings():
    remedy = Remediation(
        _Text("Get an evaluator"),
        adapter_id=_Text("provider"),
        capabilities=iter([_Text("one"), _Text("two")]),
        configuration_keys=[_Text("key")],
        documentation_links=[_Text("https://example.test/docs")],
        alternatives=[_Text("fallback")],
    )
    assert remedy == Remediation(
        "Get an evaluator",
        adapter_id="provider",
        capabilities=("one", "two"),
        configuration_keys=("key",),
        documentation_links=("https://example.test/docs",),
        alternatives=("fallback",),
    )
    for value in (
        remedy.summary,
        remedy.adapter_id,
        *remedy.capabilities,
        *remedy.configuration_keys,
        *remedy.documentation_links,
        *remedy.alternatives,
    ):
        assert type(value) is str
    assert not hasattr(remedy, "__dict__")
    with pytest.raises(FrozenInstanceError):
        remedy.summary = "other"


@pytest.mark.parametrize(
    "field", ["capabilities", "configuration_keys", "documentation_links", "alternatives"]
)
@pytest.mark.parametrize("bad", ["string", b"bytes", bytearray(), {}, (), [""], [123], 123])
def test_remediation_sequence_validation(field, bad):
    if bad == ():
        assert getattr(Remediation("summary", **{field: bad}), field) == ()
    else:
        with pytest.raises(TypeError, match=field):
            Remediation("summary", **{field: bad})


@pytest.mark.parametrize("field", ["summary", "adapter_id"])
@pytest.mark.parametrize("bad", ["", 42])
def test_remediation_requires_nonempty_text(field, bad):
    args = {"summary": "summary", field: bad}
    with pytest.raises(TypeError, match=field):
        Remediation(**args)


def test_capability_error_exposes_its_singular_code_and_keeps_remediation():
    remediation = Remediation("summary")
    error = CapabilityUnavailable(
        _Text("code"),
        _Text("summary"),
        capabilities=[_Text("check")],
        adapter_id=_Text("adapter"),
        remediation=remediation,
    )
    assert str(error) == "summary"
    assert error.code == "code"
    assert error.codes == ("code",)
    assert error.adapter_id == "adapter"
    assert error.capabilities == ("check",)
    assert all(type(value) is str for value in (error.code, error.adapter_id, *error.capabilities))
    assert error.remediation is remediation
    default = CapabilityUnavailable("code")
    assert str(default) == "code"
    assert default.adapter_id is default.remediation is None
    assert default.capabilities == ()


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("code", ""),
        ("code", 42),
        ("summary", ""),
        ("summary", 42),
        ("adapter_id", ""),
        ("adapter_id", 42),
        ("capabilities", "check"),
        ("remediation", object()),
    ],
)
def test_capability_error_rejects_invalid_fields(field, bad):
    with pytest.raises(TypeError, match=field):
        CapabilityUnavailable(**{"code": "code", field: bad})


def test_importer_digest_covers_limits_mode_pin_keys_and_builtin_names():
    empty = JsonTextImporter()
    assert empty.adapter_id == "pyxsd.json-text"
    assert empty.config_digest is None
    assert isinstance(empty, ImportAdapter)
    first = schemaless.TypePolicy.native().with_pin("/i", "xs:integer").with_pin("/b", "boolean")
    second = schemaless.TypePolicy(
        "native", {"/b": "xs:boolean", "/i": schemaless.TypePolicy.resolve("integer")}
    )
    limits = schemaless.JsonLimits(max_depth=5)
    digest = JsonTextImporter(limits=limits, types=first).config_digest
    assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    assert JsonTextImporter(limits=limits, types=second).config_digest == digest
    assert (
        JsonTextImporter(limits=schemaless.JsonLimits(max_depth=6), types=second).config_digest
        != digest
    )
    assert (
        JsonTextImporter(limits=limits, types=replace(second, mode="infer")).config_digest != digest
    )
    assert (
        JsonTextImporter(limits=limits, types=second.with_pin("/i", "decimal")).config_digest
        != digest
    )
    assert (
        JsonTextImporter(limits=limits, types=second.with_pin("/j", "integer")).config_digest
        != digest
    )
    assert JsonTextImporter(limits=limits).config_digest != digest


@pytest.mark.parametrize(
    "pin",
    [schemaless.ScalarAdapter(int, str), "unknown-scalar-type", None, _NameImpostor()],
)
def test_importer_rejects_nonbuiltin_pins_by_key(pin):
    types = schemaless.TypePolicy("native", {"/custom": pin})
    with pytest.raises(TypeError, match=r"custom scalar pin.*'/custom'.*deterministic"):
        JsonTextImporter(types=types)


def test_validator_digest_covers_canonical_schema_and_options():
    from referencing import Registry
    from referencing.jsonschema import DRAFT202012

    one, two = "https://example.test/one", "https://example.test/two"
    resource = DRAFT202012.create_resource(True)
    registry = Registry().with_resources([(one, resource), (two, resource)])
    schema = {"properties": {"x": {"enum": [None, "text", 5, 0.5, True]}}, "type": "object"}
    validator = JsonSchemaValidator(schema, reference_registry=registry)
    assert validator.adapter_id == "pyxsd.json-schema"
    assert isinstance(validator, ValidatorAdapter)
    digest = validator.config_digest
    assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    reversed_schema = MappingProxyType(dict(reversed(tuple(schema.items()))))
    reversed_registry = Registry().with_resources([(two, resource), (one, resource)])
    assert (
        JsonSchemaValidator(reversed_schema, reference_registry=reversed_registry).config_digest
        == digest
    )
    for kwargs in (
        {"reference_registry": Registry().with_resource(one, resource)},
        {"reference_registry": registry, "base_uri": one},
        {"reference_registry": registry, "format_assertion": True},
        {"reference_registry": registry, "format_typing": True},
    ):
        assert JsonSchemaValidator(schema, **kwargs).config_digest != digest
    assert (
        JsonSchemaValidator({"type": "array"}, reference_registry=registry).config_digest != digest
    )
    assert JsonSchemaValidator(True).config_digest != JsonSchemaValidator("true").config_digest
    assert (
        JsonSchemaValidator({"minimum": Decimal("0.500")}).config_digest
        == JsonSchemaValidator({"minimum": 0.5}).config_digest
    )
    assert (
        JsonSchemaValidator({"maximum": -100}).config_digest
        != JsonSchemaValidator({"maximum": 0}).config_digest
    )


class _LyingFloat(float):
    def __str__(self):
        return "0.5"


class _LyingKeyword(str):
    def __str__(self):
        return "wrong"


def test_validator_hashes_and_executes_the_plain_float_it_snapshots(valid_occurrence, monkeypatch):
    plain = JsonSchemaValidator({"minimum": 1e9})
    disguised = JsonSchemaValidator({"minimum": _LyingFloat(1e9)})
    assert disguised.config_digest == plain.config_digest
    assert disguised.config_digest != JsonSchemaValidator({"minimum": 0.5}).config_digest

    from_data = schemaless.from_data
    executed = []

    def record(value, **options):
        executed.append(options["json_schema"])
        return from_data(value, **options)

    monkeypatch.setattr(schemaless, "from_data", record)
    _validate(disguised, _import(valid_occurrence))

    [schema] = executed
    assert type(schema["minimum"]) is float
    assert schema["minimum"] == 1e9


def test_validator_snapshots_plain_string_keys_and_values(valid_occurrence, monkeypatch):
    plain = JsonSchemaValidator({"const": "value"})
    disguised = JsonSchemaValidator({_LyingKeyword("const"): _LyingKeyword("value")})
    assert disguised.config_digest == plain.config_digest

    from_data = schemaless.from_data
    executed = []

    def record(value, **options):
        executed.append(options["json_schema"])
        return from_data(value, **options)

    monkeypatch.setattr(schemaless, "from_data", record)
    _validate(disguised, _import(valid_occurrence))

    [schema] = executed
    [(key, value)] = schema.items()
    assert type(key) is str and key == "const"
    assert type(value) is str and value == "value"


def test_validator_snapshots_the_schema_and_retains_its_digest(valid_occurrence):
    schema = {"required": ["version"]}
    validator = JsonSchemaValidator(schema)
    digest = validator.config_digest
    schema["required"].clear()
    assert _validate(validator, _import(valid_occurrence)).validity is Validity.INVALID
    assert validator.config_digest == digest


class _JsonLimits(schemaless.JsonLimits):
    pass


class _TypePolicy(schemaless.TypePolicy):
    pass


class _Context(AdapterContext):
    pass


class _Input(AdapterInput):
    pass


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("limits", 1, "JsonLimits"),
        ("limits", _JsonLimits(), "JsonLimits"),
        ("types", "native", "TypePolicy"),
        ("types", _TypePolicy("native"), "TypePolicy"),
    ],
)
def test_importer_constructor_checks_exact_engine_types(name, value, expected):
    with pytest.raises(TypeError, match=f"{name}.*{expected}"):
        JsonTextImporter(**{name: value})


@pytest.mark.parametrize(
    "value",
    [
        None,
        1,
        [],
        object(),
        {"nested": {1: True}},
        {"x": object()},
        {"x": float("inf")},
        {"x": Decimal("NaN")},
    ],
)
def test_validator_rejects_non_schema_argument_types(value):
    with pytest.raises(TypeError, match="schema"):
        JsonSchemaValidator(value)


def test_validator_rejects_a_cyclic_schema_argument():
    value = {}
    value["cycle"] = value
    with pytest.raises(TypeError, match="schema"):
        JsonSchemaValidator(value)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("base_uri", 1),
        ("reference_registry", {}),
        ("format_assertion", 1),
        ("format_typing", None),
    ],
)
def test_validator_rejects_invalid_options(name, value):
    with pytest.raises(TypeError, match=name):
        JsonSchemaValidator(True, **{name: value})


def test_import_rejects_invalid_call_arguments(valid_occurrence):
    importer = JsonTextImporter()
    with pytest.raises(TypeError, match="occurrence"):
        importer.import_occurrence(_import(valid_occurrence), AdapterContext("import"))
    with pytest.raises(TypeError, match="context"):
        importer.import_occurrence(valid_occurrence, _Context("import"))


def test_validator_rejects_invalid_call_arguments(valid_occurrence):
    validator = JsonSchemaValidator(True)
    imported = _import(valid_occurrence)
    with pytest.raises(TypeError, match="input"):
        validator.validate(_Input(imported.document), AdapterContext("validate"))
    with pytest.raises(TypeError, match="context"):
        validator.validate(AdapterInput(imported.document), _Context("validate"))


def test_validator_requires_an_imported_occurrence_with_native_json(valid_occurrence):
    imported = _import(valid_occurrence)
    validator = JsonSchemaValidator(True)
    for occurrence in (None, valid_occurrence, replace(imported, native=None)):
        with pytest.raises(
            AdapterExecutionError, match=r"validate-json.*ImportedOccurrence"
        ) as error:
            validator.validate(
                AdapterInput(imported.document, occurrence=occurrence),
                AdapterContext("validate-json"),
            )
        assert error.value.reason == "shape"
        assert error.value.adapter_id == validator.adapter_id


def test_validator_rejects_a_document_from_a_different_import(valid_occurrence):
    one = _import(valid_occurrence)
    two = _import(valid_occurrence)
    with pytest.raises(AdapterExecutionError, match="validate-json") as error:
        JsonSchemaValidator(True).validate(
            AdapterInput(one.document, occurrence=two), AdapterContext("validate-json")
        )
    assert error.value.reason == "shape"


def test_schema_tuple_and_list_sequences_have_one_identity_and_validate_identically(
    valid_occurrence,
):
    def schema(items):
        return {"properties": {"items": {"type": "array", "prefixItems": items}}}

    prefix = {"properties": {"n": {"type": "string"}}}
    tuple_validator = JsonSchemaValidator(schema((prefix,)))
    list_validator = JsonSchemaValidator(schema([prefix]))
    assert tuple_validator.config_digest == list_validator.config_digest

    imported = _import(valid_occurrence)
    for validator in (tuple_validator, list_validator):
        result = _validate(validator, imported)
        assert result.validity is Validity.INVALID
        (issue,) = result.report.issues
        assert issue.location.pointer == "/items/0/n"
        assert issue.code == "json-schema-invalid"
