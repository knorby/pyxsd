from io import BytesIO

import pytest

from pyxsd.exceptions import ValidationError
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    AdapterInput,
    BindingAdapter,
    BindingView,
    RelaxNgBinding,
    RelaxNgValidator,
    ValidatedXdmView,
    Validity,
    XsdBinding,
    XsdValidator,
)
from pyxsd.relaxng.schema import RelaxNGSchema, _parse_guard
from pyxsd.schema import Schema
from pyxsd.validation import ValidationReport
from pyxsd.xdm import as_xdm
from pyxsd.xdm import document as xdm_document
from pyxsd.xslt.runtime.builder import ResultBuilder, _NodeFactory

_BINDERS = [
    (XsdBinding, XsdValidator, "xsd", "pyxsd.xsd-binding"),
    (RelaxNgBinding, RelaxNgValidator, "relaxng", "pyxsd.relaxng-binding"),
]


@pytest.mark.parametrize(("binder_type", "validator_type", "schema_name", "adapter_id"), _BINDERS)
def test_binding_returns_the_engine_generated_root(
    request, binder_type, validator_type, schema_name, adapter_id, source_document, monkeypatch
):
    schema = request.getfixturevalue(schema_name)
    validator_input = AdapterInput(source_document)
    outcome = validator_type(schema).validate(validator_input, AdapterContext("validate"))
    view = outcome.validated_view
    bind_native = type(schema)._bind_result_tree
    calls = []

    def inspect_binding(self, element, *, capture):
        assert self is schema
        native = bind_native(self, element, capture=capture)
        calls.append((native, capture))
        return native

    monkeypatch.setattr(type(schema), "_bind_result_tree", inspect_binding)
    binding = binder_type().bind(AdapterInput(source_document, view=view), AdapterContext("bind"))

    assert calls == []
    assert binding.bound_document is outcome.native_document
    assert binding.value is outcome.native_document.root
    assert binding.value is outcome.binding
    assert type(binding.value) is type(outcome.binding)
    assert binding.validity is Validity.VALID
    assert binding.name == "bind"
    assert binding.source_action == "validate"
    assert binding.validated_view is view
    if schema_name == "xsd":
        assert binding.value.amount == [2]
    else:
        assert binding.value.amount[0].typed_value == 2


def test_invalid_xsd_binding_keeps_inspectable_partial_typed_root(xsd, invalid_document):
    validator_input = AdapterInput(invalid_document)
    view = XsdValidator(xsd).validate(validator_input, AdapterContext("validate")).validated_view
    binding = XsdBinding().bind(AdapterInput(invalid_document, view=view), AdapterContext("bind"))
    assert binding.validity is Validity.INVALID
    assert binding.source_action == "validate"
    assert binding.validated_view is view
    assert binding.value.amount == [2]


def test_invalid_relaxng_binding_keeps_inspectable_raw_root(relaxng, invalid_document):
    validator_input = AdapterInput(invalid_document)
    view = (
        RelaxNgValidator(relaxng)
        .validate(validator_input, AdapterContext("validate"))
        .validated_view
    )
    binding = RelaxNgBinding().bind(
        AdapterInput(invalid_document, view=view), AdapterContext("bind")
    )
    assert binding.validity is Validity.INVALID
    assert binding.source_action == "validate"
    assert binding.validated_view is view
    assert [child.text_value() for child in binding.value.children] == ["2", "0"]


@pytest.mark.parametrize(("binder_type", "validator_type", "schema_name", "adapter_id"), _BINDERS)
def test_binder_requires_a_validated_view_from_the_matching_engine(
    request, binder_type, validator_type, schema_name, adapter_id, source_document
):
    other_schema = request.getfixturevalue("relaxng" if schema_name == "xsd" else "xsd")
    for view in (
        None,
        ValidatedXdmView(
            "validate", source_document.tree, source_document.provenance, schema_pool=other_schema
        ),
    ):
        with pytest.raises(AdapterExecutionError) as caught:
            binder_type().bind(AdapterInput(source_document, view=view), AdapterContext("bind"))
        assert caught.value.reason == "view"
        assert caught.value.adapter_id == adapter_id
        assert caught.value.__cause__ is None


@pytest.mark.parametrize(("binder_type", "validator_type", "schema_name", "adapter_id"), _BINDERS)
def test_binder_checks_the_shape_of_the_input_document(
    request, binder_type, validator_type, schema_name, adapter_id, source_document
):
    schema = request.getfixturevalue(schema_name)
    wrong_shape = source_document.replace_xdm(as_xdm(1), action_id="wrong-shape")
    view = ValidatedXdmView(
        "validate", source_document.tree, wrong_shape.provenance, schema_pool=schema
    )
    with pytest.raises(AdapterExecutionError) as caught:
        binder_type().bind(AdapterInput(wrong_shape, view=view), AdapterContext("bind"))
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == adapter_id
    assert isinstance(caught.value.__cause__, TypeError)


@pytest.mark.parametrize(("binder_type", "validator_type", "schema_name", "adapter_id"), _BINDERS)
@pytest.mark.parametrize("element_count", [0, 2])
def test_binder_rejects_constructed_document_with_wrong_element_count(
    request, binder_type, validator_type, schema_name, adapter_id, element_count, source_document
):
    schema = request.getfixturevalue(schema_name)
    builder = ResultBuilder(_NodeFactory())
    if element_count:
        builder.element("invoice", attributes=(("version", "1"),))
        builder.element("amount")
        builder.text("2")
        builder.end_element()
        builder.end_element()
        builder.element("extra")
        builder.end_element()
    tree = builder.to_tree()
    document = source_document.replace_xdm((tree,), action_id="construct")
    view = ValidatedXdmView("validate", tree, document.provenance, schema_pool=schema)

    with pytest.raises(AdapterExecutionError, match=rf"\b{element_count}\b") as caught:
        binder_type().bind(AdapterInput(document, view=view), AdapterContext("bind"))
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == adapter_id


@pytest.mark.parametrize(
    ("binder_type", "schema_type", "grammar"),
    [
        pytest.param(
            XsdBinding,
            Schema,
            b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
              <xs:element name="invoice" type="xs:string"/>
              <xs:element name="invoice" type="xs:string"/>
            </xs:schema>""",
            id="xsd",
        ),
        pytest.param(
            RelaxNgBinding,
            RelaxNGSchema,
            b"""<grammar xmlns="http://relaxng.org/ns/structure/1.0">
              <start><ref name="missing"/></start>
            </grammar>""",
            id="relaxng",
        ),
    ],
)
def test_binder_checks_shape_before_schema_validity(
    binder_type, schema_type, grammar, source_document, monkeypatch
):
    schema = schema_type.compile(BytesIO(grammar))
    tree = ResultBuilder(_NodeFactory()).to_tree()
    document = source_document.replace_xdm((tree,), action_id="construct")
    view = ValidatedXdmView("validate", tree, document.provenance, schema_pool=schema)

    def unexpected(self):
        pytest.fail("checked schema validity before the instance shape")

    monkeypatch.setattr(schema_type, "require_valid", unexpected)

    with pytest.raises(AdapterExecutionError, match=r"\b0\b") as caught:
        binder_type().bind(AdapterInput(document, view=view), AdapterContext("bind"))
    assert caught.value.reason == "shape"


@pytest.mark.parametrize(("binder_type", "validator_type", "schema_name", "adapter_id"), _BINDERS)
def test_binder_rejects_a_view_from_another_document(
    request, binder_type, validator_type, schema_name, adapter_id, source_document, invalid_document
):
    schema = request.getfixturevalue(schema_name)
    view = (
        validator_type(schema)
        .validate(AdapterInput(source_document), AdapterContext("validate"))
        .validated_view
    )

    with pytest.raises(AdapterExecutionError) as caught:
        binder_type().bind(AdapterInput(invalid_document, view=view), AdapterContext("bind"))
    assert caught.value.reason == "view"
    assert caught.value.adapter_id == adapter_id
    assert caught.value.__cause__ is None

    binding = binder_type().bind(AdapterInput(source_document, view=view), AdapterContext("bind"))
    assert binding.validated_view is view


@pytest.mark.parametrize(("binder_type", "validator_type", "schema_name", "adapter_id"), _BINDERS)
def test_binder_wraps_native_rejection_when_no_partial_binding_is_supported(
    request, binder_type, validator_type, schema_name, adapter_id, invalid_document, monkeypatch
):
    schema = request.getfixturevalue(schema_name)
    outcome = validator_type(schema).validate(
        AdapterInput(invalid_document), AdapterContext("validate")
    )
    cause = ValidationError("no partial binding", ValidationReport())

    def reject_binding(self, element, *, capture):
        assert capture is False
        raise cause

    monkeypatch.setattr(type(schema), "_bind_result_tree", reject_binding)
    legacy_view = ValidatedXdmView(
        "validate", outcome.validated_view.xdm, invalid_document.provenance, schema_pool=schema
    )
    with pytest.raises(AdapterExecutionError) as caught:
        binder_type().bind(AdapterInput(invalid_document, view=legacy_view), AdapterContext("bind"))
    assert caught.value.reason == "conversion"
    assert caught.value.adapter_id == adapter_id
    assert caught.value.__cause__ is cause
    assert outcome.validity is Validity.INVALID


@pytest.mark.parametrize(
    ("binder_type", "schema_type", "grammar", "code"),
    [
        pytest.param(
            XsdBinding,
            Schema,
            b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
              <xs:element name="invoice" type="xs:string"/>
              <xs:element name="invoice" type="xs:string"/>
            </xs:schema>""",
            "declaration-duplicate",
            id="xsd",
        ),
        pytest.param(
            RelaxNgBinding,
            RelaxNGSchema,
            b"""<grammar xmlns="http://relaxng.org/ns/structure/1.0">
              <start><ref name="missing"/></start>
            </grammar>""",
            "relaxng-undefined-reference",
            id="relaxng",
        ),
    ],
)
def test_binder_propagates_real_invalid_schema_before_conversion(
    binder_type, schema_type, grammar, code, source_document, monkeypatch
):
    schema = schema_type.compile(BytesIO(grammar))
    view = ValidatedXdmView(
        "validate", source_document.tree, source_document.provenance, schema_pool=schema
    )
    require_valid = schema_type.require_valid
    native_errors = []

    def record_native_failure(self):
        try:
            require_valid(self)
        except ValidationError as error:
            native_errors.append(error)
            raise

    convert = xdm_document.element_from_xdm
    conversions = []

    def record_conversion(node, namespace_context):
        conversions.append(node)
        return convert(node, namespace_context)

    monkeypatch.setattr(schema_type, "require_valid", record_native_failure)
    monkeypatch.setattr(xdm_document, "element_from_xdm", record_conversion)
    with pytest.raises(ValidationError, match="the schema is not valid") as caught:
        binder_type().bind(AdapterInput(source_document, view=view), AdapterContext("bind"))

    [native_error] = native_errors
    assert caught.value is native_error
    assert caught.value.__cause__ is None
    assert caught.value.report is schema.report
    assert [issue.code for issue in caught.value.report] == [code]
    assert conversions == []


def test_relaxng_binder_does_not_hide_the_parse_guard(relaxng, source_document):
    view = ValidatedXdmView(
        "validate", source_document.tree, source_document.provenance, schema_pool=relaxng
    )
    guard = _parse_guard(relaxng)
    assert guard.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError, match="concurrently or reentrantly"):
            RelaxNgBinding().bind(AdapterInput(source_document, view=view), AdapterContext("bind"))
    finally:
        guard.release()


@pytest.mark.parametrize(("binder_type", "validator_type", "schema_name", "adapter_id"), _BINDERS)
def test_binder_requires_exact_call_values(
    source_document, binder_type, validator_type, schema_name, adapter_id
):
    class DerivedInput(AdapterInput):
        pass

    class DerivedContext(AdapterContext):
        pass

    with pytest.raises(TypeError, match="input"):
        binder_type().bind(DerivedInput(source_document), None)
    with pytest.raises(TypeError, match="context"):
        binder_type().bind(AdapterInput(source_document), DerivedContext("bind"))


@pytest.mark.parametrize(("binder_type", "validator_type", "schema_name", "adapter_id"), _BINDERS)
def test_binder_identity_and_protocol(binder_type, validator_type, schema_name, adapter_id):
    binder = binder_type()
    assert isinstance(binder, BindingAdapter)
    assert binder.adapter_id == adapter_id
    assert type(binder.adapter_id) is str
    assert binder.config_digest is None
    assert not isinstance(object(), BindingAdapter)


def test_binding_view_retains_its_value_and_plain_names():
    class Spelling(str):
        def __str__(self):
            return "display spelling"

    value = []
    view = BindingView(Spelling("bind"), value, Validity.VALID, Spelling("validate"))
    assert view.value is value
    assert type(view.name) is str
    assert view.name == "bind"
    assert type(view.source_action) is str
    assert view.source_action == "validate"
    assert view.validated_view is None


@pytest.mark.parametrize(
    ("name", "validity", "source_action", "error", "match"),
    [
        (4, "valid", None, TypeError, "name"),
        ("", "valid", None, ValueError, "name"),
        ("bind", "valid", None, TypeError, "validity"),
        ("bind", Validity.NOT_EVALUATED, None, ValueError, "validity"),
        ("bind", Validity.VALID, 4, TypeError, "source_action"),
        ("bind", Validity.VALID, "", ValueError, "source_action"),
    ],
)
def test_binding_view_rejects_invalid_fields(name, validity, source_action, error, match):
    with pytest.raises(error, match=match):
        BindingView(name, object(), validity, source_action)


def test_binding_view_requires_an_exact_validated_view(source_document):
    class DerivedView(ValidatedXdmView):
        pass

    view = DerivedView("validate", source_document.tree, source_document.provenance)
    with pytest.raises(TypeError, match="validated_view"):
        BindingView("bind", object(), Validity.VALID, "validate", validated_view=view)
