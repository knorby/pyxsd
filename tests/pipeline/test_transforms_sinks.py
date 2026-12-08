"""Gated transforms, destination preflight, and explicit file delivery."""

from dataclasses import FrozenInstanceError, replace
from enum import Enum
from typing import get_type_hints

import pytest

from pyxsd.pipeline import (
    ActionStatus,
    AdapterContext,
    AdapterExecutionError,
    BinaryFileSink,
    BindingView,
    CallableTransform,
    CapabilityUnavailable,
    Destination,
    DestinationError,
    DocumentProvenance,
    FallbackAttempt,
    FileDestination,
    ImportOutcome,
    OutputArtifact,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    PlanBuilder,
    PlanDefinitionError,
    SinkAdapter,
    SinkReceipt,
    TransformAdapter,
    TransformInput,
    ValidatedXdmView,
    ValidationOutcome,
    ValidationReport,
    Validity,
    XmlFileSink,
    XPathSelector,
    XsdBinding,
    XsdValidator,
)
from pyxsd.xdm.values import XdmArray, XdmAtomic, XdmMap


class RecordingTransform:
    adapter_id = "test.render"
    config_digest = None

    def __init__(self):
        self.calls = []
        self.documents = []

    def transform(self, input, context):
        self.calls.append((input, context))
        document = input.document.replace_xdm(input.document.xdm, action_id=context.action_id)
        self.documents.append(document)
        return document


class RecordingValidator:
    adapter_id = "test.validate"
    config_digest = None

    def __init__(self, *, with_view=False):
        self.with_view = with_view
        self.calls = []

    def validate(self, input, context):
        self.calls.append((input, context))
        view = (
            ValidatedXdmView(context.action_id, input.document.tree, input.document.provenance)
            if self.with_view
            else None
        )
        return ValidationOutcome(
            Validity.VALID, ValidationReport(), occurrence=input.occurrence, validated_view=view
        )


class RecordingBinder:
    adapter_id = "test.bind"
    config_digest = None

    def __init__(self, validity=Validity.VALID):
        self.validity = validity
        self.calls = []

    def bind(self, input, context):
        self.calls.append((input, context))
        return BindingView("native", input.document.tree, self.validity, "check")


class RecordingSink:
    adapter_id = "test.sink"
    config_digest = None

    def __init__(self):
        self.calls = []

    def write(self, artifact, destination, context):
        self.calls.append((artifact, destination, context))
        return SinkReceipt(context.action_id, context.destination_key)


# A str mixin keeps Enum's display spelling, unlike StrEnum.
StringKind = Enum("StringKind", {"XML": "xml"}, type=str)


class SpecializedFile(FileDestination):
    __slots__ = ()


def checked_sink_plan(validator, transform):
    return (
        Pipeline()
        .builder()
        .validate("check", using=validator, source="input")
        .transform("render", using=transform, source="input")
        .sink("save", using=XmlFileSink(), source="render", destination="xml")
        .build("save")
    )


def test_invalid_gate_skips_transform_and_preserves_invalid_result(tmp_path, invalid_document, xsd):
    transform = RecordingTransform()
    path = tmp_path / "out.xml"
    result = Pipeline().run(
        checked_sink_plan(XsdValidator(xsd), transform),
        invalid_document,
        destinations={"xml": FileDestination(path)},
    )
    assert result.validity is Validity.INVALID
    assert result.actions["check"].validity is Validity.INVALID
    assert result.actions["check"].report.issues
    assert result.report == result.actions["check"].report
    assert tuple(result.actions) == ("check", "render", "save")
    assert result.actions["render"].status is ActionStatus.BLOCKED
    assert result.actions["render"].reason == "blocked by gate 'render.gate.check' (invalid)"
    assert result.outputs["save"].status is ActionStatus.BLOCKED
    assert result.outputs["save"].reason == "blocked by upstream action 'render'"
    assert result.execution_order == ("check",)
    assert result.final_document is invalid_document
    assert not transform.calls
    assert not path.exists()


@pytest.mark.parametrize(
    ("document_fixture", "validity", "status"),
    [
        ("invalid_document", Validity.INVALID, ActionStatus.BLOCKED),
        ("source_document", Validity.VALID, ActionStatus.EXECUTED),
    ],
)
def test_gated_transform_prepares_named_bindings_and_views_before_gates(
    request, document_fixture, validity, status, xsd
):
    transform = RecordingTransform()
    plan = (
        PlanBuilder()
        .validate("check", using=XsdValidator(xsd), source="input")
        .validate("view", using=RecordingValidator(with_view=True), source="input")
        .validate("gate-check", using=RecordingValidator(), source="input")
        .bind("bound", using=XsdBinding(), source="check")
        .transform("render", source="input", using=transform, bindings=["bound"], views=["view"])
        .build("render")
    )
    result = Pipeline().run(plan, request.getfixturevalue(document_fixture))
    assert result.execution_order[:4] == ("check", "bound", "view", "gate-check")
    assert result.actions["bound"].status is ActionStatus.EXECUTED
    binding = result.bindings["bound"]
    assert binding.validity is validity
    assert binding.value is not None
    assert result.native_reports["check"][0].has_errors is (validity is Validity.INVALID)
    assert result.views["view"][0] is not None
    assert result.actions["render"].status is status
    if status is ActionStatus.BLOCKED:
        assert result.actions["render"].reason == "blocked by gate 'render.gate.check' (invalid)"
        assert not transform.calls
    else:
        [(input_, _)] = transform.calls
        assert input_.bindings["bound"] is binding
        assert input_.validated_views["view"] is result.views["view"][0]


def test_invalid_document_binder_failure_is_operational_before_gate(invalid_document, xsd):
    failure = ValueError("cannot bind this invalid document")

    class ValidOnlyBinder(RecordingBinder):
        def bind(self, input, context):
            raise failure

    transform = RecordingTransform()
    plan = (
        PlanBuilder()
        .validate("check", using=XsdValidator(xsd), source="input")
        .bind("bound", using=ValidOnlyBinder(), source="check")
        .transform("render", source="input", using=transform, bindings=["bound"])
        .build("render")
    )
    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(plan, invalid_document)
    assert caught.value.action_id == "bound"
    assert caught.value.cause is failure
    partial = caught.value.partial_result
    assert partial.actions["bound"].status is ActionStatus.FAILED
    assert partial.actions["bound"].cause is failure
    assert partial.actions["check"].validity is Validity.INVALID
    assert partial.native_reports["check"][0].has_errors
    assert partial.report == partial.actions["check"].report
    assert not transform.calls


def test_gated_transform_with_blocked_source_keeps_independent_binding(invalid_document, xsd):
    transform = RecordingTransform()
    plan = (
        PlanBuilder()
        .validate("check", using=XsdValidator(xsd), source="input")
        .bind("prepared", using=XsdBinding(), source="check")
        .transform("blocked", source="input", using=transform)
        .transform(
            "downstream",
            source="blocked",
            using=transform,
            bindings=["prepared"],
            require_valid="check",
        )
        .build("downstream")
    )
    result = Pipeline().run(plan, invalid_document)
    assert result.actions["downstream"].status is ActionStatus.BLOCKED
    assert result.actions["downstream"].reason == "blocked by upstream action 'blocked'"
    assert result.actions["prepared"].status is ActionStatus.EXECUTED
    assert result.bindings["prepared"].validity is Validity.INVALID
    assert not transform.calls


def test_missing_destination_fails_before_transform(source_document):
    transform, validator = RecordingTransform(), RecordingValidator()
    with pytest.raises(DestinationError, match="destination") as caught:
        Pipeline().run(checked_sink_plan(validator, transform), source_document)
    assert not transform.calls
    assert not validator.calls
    failure = caught.value
    assert isinstance(failure, PipelineExecutionError)
    assert failure.action_id == "save"
    assert failure.remediation.configuration_keys == ("destinations.xml",)
    assert type(failure.cause) is ValueError
    assert failure.partial_result.validity is Validity.NOT_EVALUATED
    assert not failure.partial_result.actions
    assert not failure.partial_result.outputs
    assert not failure.partial_result.execution_order
    assert (
        failure.partial_result.original_document
        is failure.partial_result.final_document
        is source_document
    )


def test_independent_auto_gates_and_adapter_calls_follow_ascending_id(source_document, tmp_path):
    transform, validator = RecordingTransform(), RecordingValidator()
    plan = (
        PlanBuilder()
        .validate("b", using=validator, source="input")
        .validate("a", using=validator, source="input")
        .transform("render", using=transform, source="input")
        .sink("save", using=XmlFileSink(), source="render", destination="xml")
        .build("save")
    )
    path = tmp_path / "out.xml"
    result = Pipeline().run(
        plan, source_document, destinations={StringKind.XML: FileDestination(path)}
    )
    assert tuple(result.actions) == ("a", "b", "render", "save")
    assert result.execution_order == ("a", "b", "render", "save")
    assert result.validity is Validity.VALID
    assert path.is_file()
    assert validator.calls[0][1].destination_key is None


def test_gate_passes_a_zero_occurrence_validation(source_document):
    transform, validator = RecordingTransform(), RecordingValidator()
    plan = (
        PlanBuilder()
        .select("empty", source="input", selector=XPathSelector("/absent"))
        .validate("check", using=validator, source="empty")
        .transform("render", using=transform, source="input", require_valid="check")
        .build("render")
    )
    result = Pipeline().run(plan, source_document)
    assert result.actions["check"].validity is Validity.NOT_EVALUATED
    assert result.actions["render"].status is ActionStatus.EXECUTED
    assert not validator.calls
    assert len(transform.calls) == 1


def test_disabled_gate_permits_invalid_input(invalid_document, xsd, tmp_path):
    transform = RecordingTransform()
    result = Pipeline().run(
        PlanBuilder()
        .validate("check", using=XsdValidator(xsd), source="input")
        .transform("render", using=transform, source="input", require_valid=False)
        .sink("save", using=XmlFileSink(), source="render", destination="xml")
        .build("check"),
        invalid_document,
        destinations={"xml": FileDestination(tmp_path / "out.xml")},
    )
    assert result.validity is Validity.INVALID
    assert len(transform.calls) == 1
    assert result.outputs["save"].status is ActionStatus.EXECUTED


def test_require_valid_none_is_a_definition_error():
    with pytest.raises(PlanDefinitionError, match="require_valid"):
        PlanBuilder().transform(
            "render", using=RecordingTransform(), source="input", require_valid=None
        )


@pytest.mark.parametrize("group_mode, allowed", [("all", False), ("first_valid", True)])
def test_named_group_gate_uses_the_group_validity(group_mode, allowed, invalid_document, xsd):
    transform = RecordingTransform()
    builder = (
        PlanBuilder()
        .validate("invalid", using=XsdValidator(xsd), source="input")
        .validate("valid", using=RecordingValidator(), source="input")
        .transform("render", using=transform, source="input", require_valid="group")
    )
    getattr(builder, group_mode)("group", children=("invalid", "valid"))
    result = Pipeline().run(builder.build("render"), invalid_document)
    assert bool(transform.calls) is allowed
    assert result.actions["group"].validity is (Validity.VALID if allowed else Validity.INVALID)
    assert "render.gate.group" not in result.actions


def test_all_gates_run_and_first_invalid_gate_id_names_the_block(invalid_document, xsd):
    transform = RecordingTransform()
    plan = (
        PlanBuilder()
        .validate("second", using=XsdValidator(xsd), source="input")
        .validate("first", using=XsdValidator(xsd), source="input")
        .transform("render", using=transform, source="input", require_valid="second")
        .gate("a-authored", action="first", transform="render")
        .build("render")
    )
    result = Pipeline().run(plan, invalid_document)
    assert result.execution_order == ("first", "second")
    assert result.actions["render"].reason == "blocked by gate 'a-authored' (invalid)"


@pytest.mark.parametrize(
    "consumer", ["transform", "select", "validate", "bind", "group", "fallback", "gate"]
)
def test_blocked_transform_propagates_to_reached_consumers(invalid_document, xsd, consumer):
    transform, validator = RecordingTransform(), RecordingValidator()
    builder = (
        PlanBuilder()
        .validate("check", using=XsdValidator(xsd), source="input")
        .transform("blocked", using=transform, source="input")
    )
    if consumer == "transform":
        builder.transform("downstream", using=transform, source="blocked")
        upstream = "blocked"
    elif consumer == "select":
        builder.select("downstream", source="blocked", selector=XPathSelector("/invoice"))
        upstream = "blocked"
    else:
        validation = "downstream" if consumer == "validate" else "waiting"
        builder.validate(validation, using=validator, source="blocked")
        upstream = "blocked" if consumer == "validate" else "waiting"
        if consumer == "bind":
            builder.bind("downstream", source="waiting", using=RecordingBinder())
        elif consumer == "group":
            builder.all("downstream", children=("waiting",))
        elif consumer == "fallback":
            builder.capability_fallback(
                "downstream", alternatives=("waiting",), codes=("X",), capabilities=("x",)
            )
        elif consumer == "gate":
            builder.transform(
                "downstream", using=transform, source="input", require_valid="waiting"
            )
            builder.gate("a-authored", action="waiting", transform="downstream")
    result = Pipeline().run(builder.build("downstream"), invalid_document)
    assert result.actions["downstream"].status is ActionStatus.BLOCKED
    assert result.actions["downstream"].reason == f"blocked by upstream action {upstream!r}"
    assert result.execution_order == ("check",)
    assert not transform.calls
    assert not validator.calls


def test_short_circuit_skips_child_depending_on_a_blocked_transform(
    invalid_document, xsd, tmp_path
):
    transform = RecordingTransform()
    builder = (
        PlanBuilder()
        .validate("check", using=XsdValidator(xsd), source="input")
        .transform("blocked", using=transform, source="input", require_valid="check")
        .validate("valid", using=RecordingValidator(), source="input")
        .validate("later", using=RecordingValidator(), source="blocked")
        .first_valid("group", children=("valid", "later"))
        .transform("render", using=transform, source="input", require_valid="group")
        .sink("save", source="render", using=XmlFileSink(), destination="xml")
    )
    result = Pipeline().run(
        builder.build("blocked"),
        invalid_document,
        destinations={"xml": FileDestination(tmp_path / "out.xml")},
    )
    assert result.actions["blocked"].status is ActionStatus.BLOCKED
    assert result.actions["later"].status is ActionStatus.SKIPPED
    assert (
        result.actions["later"].reason
        == "short-circuited after a valid child in first_valid group 'group'"
    )
    assert result.execution_order == ("check", "valid", "render", "save")


def test_blocked_fallback_keeps_attempts_already_made(invalid_document, xsd):
    class UnavailableValidator(RecordingValidator):
        def validate(self, input, context):
            raise CapabilityUnavailable("unsupported", capabilities=("validate",))

    plan = (
        PlanBuilder()
        .validate("check", using=XsdValidator(xsd), source="input")
        .transform("blocked", using=RecordingTransform(), source="input")
        .validate("unavailable", using=UnavailableValidator(), source="input")
        .validate("waiting", using=RecordingValidator(), source="blocked")
        .capability_fallback(
            "fallback",
            alternatives=("unavailable", "waiting"),
            codes=("unsupported",),
            capabilities=("validate",),
        )
        .build("fallback")
    )
    result = Pipeline().run(plan, invalid_document)
    action = result.actions["fallback"]
    assert action.status is ActionStatus.BLOCKED
    assert action.reason == "blocked by upstream action 'waiting'"
    assert action.attempts == (FallbackAttempt("unavailable", ("unsupported",)),)
    assert result.execution_order == ("unavailable", "check")


@pytest.mark.parametrize(
    "kind, reason",
    [
        ("identical", "provenance"),
        ("wrong-action", "provenance"),
        ("unrelated-parent", "provenance"),
        ("subclass", "shape"),
        ("hostile", "shape"),
    ],
)
def test_transform_rejects_non_fresh_results(source_document, kind, reason):
    class DerivedDocument(PipelineDocument):
        __slots__ = ()

    class HostileMeta(type):
        @property
        def __name__(self):
            raise RuntimeError("unavailable class name")

    class Hostile(metaclass=HostileMeta):
        pass

    def render(input):
        document = input.document
        if kind == "identical":
            return document
        if kind == "wrong-action":
            return document.replace_xdm(document.xdm, action_id="other")
        if kind == "unrelated-parent":
            equal_but_distinct = DocumentProvenance(document.provenance.source)
            provenance = DocumentProvenance(
                equal_but_distinct.source, (equal_but_distinct,), "render"
            )
            return PipelineDocument(document.xdm, document.format, provenance=provenance)
        if kind == "subclass":
            return DerivedDocument(document.xdm, document.format, provenance=document.provenance)
        return Hostile()

    plan = (
        PlanBuilder()
        .transform("render", source="input", using=CallableTransform(render))
        .build("render")
    )
    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(plan, source_document)
    error = caught.value
    assert error.action_id == "render"
    assert error.cause.reason == reason
    assert error.partial_result.execution_order == ("render",)
    action = error.partial_result.actions["render"]
    assert action.status is ActionStatus.FAILED
    assert action.cause is error.cause is error.__cause__
    assert error.partial_result.final_document is source_document


def test_transform_chain_passes_the_new_document_and_tracks_last_transform(
    source_document, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    transform, validator = RecordingTransform(), RecordingValidator()
    original_xdm = source_document.xdm
    plan = (
        PlanBuilder()
        .transform("one", using=transform, source="input")
        .transform("two", using=transform, source="one")
        .validate("check", using=validator, source="two")
        .build("check")
    )
    result = Pipeline().run(plan, source_document)
    first, second = transform.documents
    assert result.original_document is source_document
    assert result.final_document is second
    assert source_document.xdm is original_xdm
    assert second is not first and first is not source_document
    assert second.provenance.parents[0] is first.provenance
    assert transform.calls[1][0].document is first
    assert transform.calls[1][1].provenance is first.provenance
    assert validator.calls[0][0].document is second
    assert validator.calls[0][1].provenance is second.provenance
    for name in ("one", "two"):
        action = result.actions[name]
        assert action.status is ActionStatus.EXECUTED
        assert action.validity is Validity.NOT_EVALUATED
        assert not (
            action.report.issues or action.native_reports or action.views or action.bindings
        )
        assert action.occurrences is None
    assert not result.outputs
    assert not list(tmp_path.iterdir())


def test_transform_receives_named_ports_in_key_order(source_document):
    validator, binder, transform = (
        RecordingValidator(with_view=True),
        RecordingBinder(),
        RecordingTransform(),
    )
    plan = (
        PlanBuilder()
        .validate("z", source="input", using=validator)
        .validate("a", source="input", using=validator)
        .bind("second", source="z", using=binder)
        .bind("first", source="a", using=binder)
        .transform(
            "render",
            source="input",
            using=transform,
            bindings=("second", "first"),
            views=("z", "a"),
        )
        .build("render")
    )
    result = Pipeline().run(plan, source_document)
    [(input, context)] = transform.calls
    assert context.action_id == "render"
    assert context.provenance is source_document.provenance
    assert tuple(input.bindings) == ("first", "second")
    assert tuple(input.validated_views) == ("a", "z")
    assert input.occurrences == ()
    for key in input.bindings:
        assert input.bindings[key] is result.actions[key].binding
    for key in input.validated_views:
        assert input.validated_views[key] is result.views[key][0]


@pytest.mark.parametrize(
    ("port", "count"),
    [
        ("bindings", 0),
        ("bindings", 2),
        ("views", 0),
        ("views", 1),
        ("views", 2),
        ("sink", 0),
        ("sink", 2),
    ],
)
def test_named_port_requires_one_present_value(document_from_xml, count, port):
    document = document_from_xml(b"<root>" + b"<item/>" * count + b"</root>")
    transform, sink = RecordingTransform(), RecordingSink()
    builder = (
        PlanBuilder()
        .select("items", source="input", selector=XPathSelector("/root/item"))
        .validate("check", using=RecordingValidator(with_view=count != 1), source="items")
    )
    if port != "views":
        builder.bind("bind", using=RecordingBinder(), source="check")
    if port == "sink":
        builder.sink("consumer", source="bind", using=sink, destination="out")
        destinations = {"out": Destination()}
    else:
        ports = {"bindings": ("bind",)} if port == "bindings" else {"views": ("check",)}
        builder.transform(
            "consumer", source="input", using=transform, require_valid="check", **ports
        )
        destinations = None
    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(builder.build("consumer"), document, destinations=destinations)
    assert caught.value.action_id == "consumer"
    assert caught.value.cause.reason == "view"
    assert ("check" if port == "views" else "bind") in str(caught.value.cause)
    partial = caught.value.partial_result
    assert partial.actions["consumer"].status is ActionStatus.FAILED
    assert "consumer" not in partial.execution_order
    assert not (transform.calls or sink.calls)
    if port == "sink":
        assert partial.outputs["consumer"].status is ActionStatus.FAILED


def test_destination_preflight_reports_all_and_chooses_first_affected_sink(source_document):
    validator, sink = RecordingValidator(), RecordingSink()
    plan = (
        PlanBuilder()
        .validate("check", source="input", using=validator)
        .sink("a", source="input", using=sink, destination="ok")
        .sink("b", source="input", using=sink, destination="missing")
        .sink("c", source="input", using=sink, destination="wrong")
        .build("check")
    )
    with pytest.raises(DestinationError) as caught:
        Pipeline().run(
            plan,
            source_document,
            destinations={"ok": Destination(), "wrong": object(), "extra": Destination()},
        )
    assert caught.value.action_id == "b"
    assert caught.value.remediation.configuration_keys == (
        "destinations.extra",
        "destinations.missing",
        "destinations.wrong",
    )
    for key in ("extra", "missing", "wrong"):
        assert key in str(caught.value.cause)
    assert not (validator.calls or sink.calls)


def test_unexpected_destination_uses_first_sink_or_the_terminal(source_document):
    validator, sink = RecordingValidator(), RecordingSink()
    builder = PlanBuilder().validate("check", source="input", using=validator)
    with pytest.raises(DestinationError) as without_sink:
        Pipeline().run(
            builder.build("check"), source_document, destinations={"extra": Destination()}
        )
    assert without_sink.value.action_id == "check"
    builder.sink("z", source="input", using=sink, destination="last")
    builder.sink("a", source="input", using=sink, destination="first")
    with pytest.raises(DestinationError) as with_sink:
        Pipeline().run(
            builder.build("check"),
            source_document,
            destinations={"first": Destination(), "last": Destination(), "extra": Destination()},
        )
    assert with_sink.value.action_id == "a"
    assert with_sink.value.remediation.configuration_keys == ("destinations.extra",)
    assert not (validator.calls or sink.calls)


class UnprintableKey:
    def __repr__(self):
        raise RuntimeError("cannot be represented")


class UnprintableType(type):
    @property
    def __name__(self):
        raise RuntimeError("no type name")


class UnprintableKeyWithoutTypeName(UnprintableKey, metaclass=UnprintableType):
    pass


@pytest.mark.parametrize(
    ("key", "label"),
    [
        (1, "1"),
        (UnprintableKey(), "<UnprintableKey key>"),
        (UnprintableKeyWithoutTypeName(), "<unrepresentable key>"),
    ],
    ids=["integer", "unprintable", "unprintable-type"],
)
def test_non_string_destination_key_is_reported_before_execution(source_document, key, label):
    validator = RecordingValidator()
    plan = PlanBuilder().validate("check", source="input", using=validator).build("check")
    with pytest.raises(DestinationError, match="non-string destination keys") as caught:
        Pipeline().run(plan, source_document, destinations={key: Destination()})
    assert label in str(caught.value.cause)
    assert caught.value.remediation.configuration_keys == (f"destinations.{label}",)
    partial = caught.value.partial_result
    assert partial.original_document is partial.final_document is source_document
    assert not partial.actions
    assert not partial.execution_order
    assert not validator.calls


def test_destination_preflight_rejects_duplicate_normalized_keys(source_document):
    class DistinctString(str):
        def __eq__(self, other):
            return self is other

        __hash__ = str.__hash__

    sink = RecordingSink()
    plan = PlanBuilder().sink("save", source="input", using=sink, destination="out").build("save")
    with pytest.raises(DestinationError, match="duplicate destination keys") as caught:
        Pipeline().run(
            plan,
            source_document,
            destinations={DistinctString("out"): Destination(), "out": Destination()},
        )
    assert caught.value.remediation.configuration_keys == ("destinations.out",)
    assert not sink.calls


def test_custom_sink_receives_caller_destination_and_exact_binding(source_document, tmp_path):
    sink = RecordingSink()
    destination = SpecializedFile(tmp_path / "unused")
    plan = (
        PlanBuilder()
        .validate("check", source="input", using=RecordingValidator(with_view=True))
        .bind("bind", source="check", using=RecordingBinder())
        .sink("save", source="bind", using=sink, destination="out")
        .build("save")
    )
    result = Pipeline().run(plan, source_document, destinations={"out": destination})
    [(artifact, received, context)] = sink.calls
    assert artifact is result.bindings["bind"]
    assert received is destination
    assert (context.action_id, context.destination_key) == ("save", "out")
    assert result.outputs["save"].receipt == SinkReceipt("save", "out")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("binding_validity", [Validity.VALID, Validity.INVALID])
@pytest.mark.parametrize("gated", [True, False])
def test_gated_transform_blocks_only_invalid_bindings(source_document, binding_validity, gated):
    transform, sink = RecordingTransform(), RecordingSink()
    binder = RecordingBinder(binding_validity)
    plan = (
        PlanBuilder()
        .validate("check", source="input", using=RecordingValidator())
        .bind("z-bind", source="check", using=binder)
        .bind("a-bind", source="check", using=binder)
        .transform(
            "derive",
            source="input",
            using=transform,
            bindings=("z-bind", "a-bind"),
            require_valid=gated,
        )
        .sink("save", source="derive", using=sink, destination="out")
        .build("save" if gated else "derive")
    )
    result = Pipeline().run(plan, source_document, destinations={"out": Destination()})
    assert result.actions["check"].validity is Validity.VALID
    assert len(binder.calls) == 2
    assert result.bindings["a-bind"].validity is binding_validity
    if gated and binding_validity is Validity.INVALID:
        assert result.actions["derive"].status is ActionStatus.BLOCKED
        assert result.actions["derive"].reason == "blocked by invalid binding 'a-bind'"
        assert result.outputs["save"].status is ActionStatus.BLOCKED
        assert result.outputs["save"].reason == "blocked by upstream action 'derive'"
        assert not (transform.calls or sink.calls)
        assert result.execution_order == ("check", "a-bind", "z-bind")
    else:
        [(input_, _)] = transform.calls
        assert input_.bindings["a-bind"] is result.bindings["a-bind"]
        assert result.outputs["save"].status is ActionStatus.EXECUTED


@pytest.mark.parametrize("view_ordinal", [None, 1])
def test_import_validate_bind_and_binding_sink_use_their_input_provenance(
    document_from_xml, view_ordinal
):
    class Importer:
        adapter_id = "test.import"
        config_digest = None

        def __init__(self):
            self.calls = []
            self.documents = []

        def import_occurrence(self, occurrence, context):
            self.calls.append((occurrence, context))
            document = document_from_xml(b"<imported/>")
            self.documents.append(document)
            return ImportOutcome(document)

    class SelectiveValidator(RecordingValidator):
        def validate(self, input, context):
            self.with_view = input.occurrence.ordinal == view_ordinal
            return super().validate(input, context)

    source = document_from_xml(b"<root><item/><item/></root>")
    importer, validator = Importer(), SelectiveValidator()
    binder, sink = RecordingBinder(), RecordingSink()
    plan = (
        PlanBuilder()
        .transform("derive", source="input", using=RecordingTransform())
        .select("select", source="derive", selector=XPathSelector("/root/item"))
        .import_occurrences("import", source="select", using=importer)
        .validate("check", source="import", using=validator)
        .bind("bind", source="check", using=binder)
        .sink("save", source="bind", using=sink, destination="out")
        .build("save")
    )
    result = Pipeline().run(plan, source, destinations={"out": Destination()})
    assert len(importer.calls) == len(validator.calls) == 2
    for occurrence, context in importer.calls:
        assert context.provenance is occurrence.origin is result.final_document.provenance
    for input_, context in validator.calls:
        assert context.provenance is input_.document.provenance
    [(bound_input, bind_context)] = binder.calls
    [(_, _, sink_context)] = sink.calls
    assert bound_input.document is importer.documents[view_ordinal or 0]
    assert sink_context.provenance is bind_context.provenance is bound_input.document.provenance


@pytest.mark.parametrize("failure", ["raise", "subclass", "sink_id", "destination_key"])
def test_sink_failure_preserves_only_decided_outputs_and_last_document(
    source_document, tmp_path, failure
):
    class DerivedReceipt(SinkReceipt):
        __slots__ = ()

    class FailingSink(RecordingSink):
        def write(self, artifact, destination, context):
            receipt = super().write(artifact, destination, context)
            if failure == "raise":
                raise OSError("write failed")
            if failure == "subclass":
                return DerivedReceipt(context.action_id, context.destination_key)
            return replace(receipt, **{failure: "mismatch"})

    transform, sink = RecordingTransform(), FailingSink()
    plan = (
        PlanBuilder()
        .transform("render", source="input", using=transform)
        .sink("z-written", source="render", using=XmlFileSink(), destination="xml")
        .sink("a-failure", source="render", using=sink, destination="fail")
        .sink("b-unreached", source="render", using=RecordingSink(), destination="later")
        .build("z-written")
    )
    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(
            plan,
            source_document,
            destinations={
                "xml": FileDestination(tmp_path / "written.xml"),
                "fail": Destination(),
                "later": Destination(),
            },
        )
    partial = caught.value.partial_result
    assert partial.final_document is transform.documents[-1]
    assert partial.execution_order == ("render", "z-written", "a-failure")
    assert tuple(partial.outputs) == ("a-failure", "z-written")
    artifact = partial.outputs["a-failure"]
    assert artifact.status is ActionStatus.FAILED
    assert artifact.receipt is None
    assert artifact.reason == partial.actions["a-failure"].reason
    assert partial.actions["a-failure"].cause is caught.value.cause
    assert (tmp_path / "written.xml").is_file()
    if failure == "raise":
        assert isinstance(caught.value.cause, OSError)
    else:
        assert caught.value.cause.reason == "conversion"
        assert ("SinkReceipt" if failure == "subclass" else failure) in str(caught.value.cause)


def test_deep_transform_chain_and_sink_use_the_worklist(source_document):
    transform, sink = RecordingTransform(), RecordingSink()
    builder = PlanBuilder()
    source = "input"
    for index in range(2_000):
        successor = f"render-{index}"
        builder.transform(successor, source=source, using=transform, require_valid=False)
        source = successor
    builder.sink("save", source=source, using=sink, destination="out")
    result = Pipeline().run(
        builder.build("save"), source_document, destinations={"out": Destination()}
    )
    assert len(result.execution_order) == 2_001
    assert result.execution_order[-2:] == (source, "save")
    assert result.final_document is sink.calls[0][0] is transform.documents[-1]
    assert result.validity is Validity.NOT_EVALUATED


def sink_context():
    return AdapterContext("save", destination_key="out")


@pytest.mark.parametrize("encoding", [None, "ISO-8859-1"])
@pytest.mark.parametrize("element_only", [False, True])
def test_xml_sink_prepares_encoded_xml_and_returns_receipt(
    document_from_xml, tmp_path, encoding, element_only
):
    document = document_from_xml("<root><child>caf\u00e9</child></root>".encode())
    if element_only:
        document = document.replace_xdm((document.tree.root_element,), action_id="prepare")
    path = tmp_path / "out.xml"
    parameters = {"indent": True}
    if encoding is not None:
        parameters["encoding"] = encoding
    receipt = XmlFileSink(parameters).write(document, FileDestination(path), sink_context())
    data = path.read_bytes()
    encoding = encoding or "UTF-8"
    assert (
        data.decode(encoding)
        == f'<?xml version="1.0" encoding="{encoding}"?>\n<root>\n  <child>caf\u00e9</child>\n</root>'
    )
    assert receipt == SinkReceipt(
        "save",
        "out",
        path=str(path),
        bytes_written=len(data),
        media_type=f"application/xml; charset={encoding}",
    )


@pytest.mark.parametrize("roots", [0, 2, "not-a-node", "not-an-element"])
def test_xml_sink_rejects_shapes_without_writing(source_document, tmp_path, roots):
    from pyxsd.xslt.runtime.builder import ResultBuilder

    if roots in (0, 2):
        builder = ResultBuilder.temporary()
        for _ in range(roots):
            builder.element("root")
            builder.end_element()
        node = builder.root
    elif roots == "not-an-element":
        node = source_document.tree.root_element.children[0].children[0]
    else:
        node = XdmAtomic.string("data")
    document = source_document.replace_xdm((node,), action_id="prepare")
    path = tmp_path / "out.xml"
    with pytest.raises(AdapterExecutionError, match="element") as caught:
        XmlFileSink().write(document, FileDestination(path), sink_context())
    assert caught.value.reason == "shape"
    assert not path.exists()


@pytest.mark.parametrize(
    "parameters", [[], {1: "xml"}, {"indent": []}, {"encoding": StringKind.XML}]
)
def test_xml_sink_rejects_non_plain_parameters(parameters):
    with pytest.raises(TypeError, match="parameters"):
        XmlFileSink(parameters)


def test_xml_sink_rejects_int_subclass_with_a_metaclass_equal_to_int():
    class LooksLikeInt(type):
        def __eq__(self, other):
            return other is int

    class MisleadingInt(int, metaclass=LooksLikeInt):
        def __str__(self):
            return "2"

    with pytest.raises(TypeError, match="parameters"):
        XmlFileSink({"version": MisleadingInt(1)})


def test_xml_sink_accepts_plain_float_parameters(source_document, tmp_path):
    path = tmp_path / "float.xml"
    sink = XmlFileSink({"version": 1.0})
    assert type(sink.parameters["version"]) is float
    assert sink.config_digest != XmlFileSink({"version": 1}).config_digest
    sink.write(source_document, FileDestination(path), sink_context())
    assert path.read_bytes().startswith(b'<?xml version="1.0"')


def test_xml_sink_only_configures_xml_and_snapshots_parameters():
    with pytest.raises(ValueError, match="method"):
        XmlFileSink({"method": "html"})
    parameters = {"indent": True, "item-separator": None, "version": 1}
    sink = XmlFileSink(parameters)
    parameters["indent"] = False
    assert sink.parameters["indent"] is True
    assert (
        sink.config_digest
        == XmlFileSink({"version": 1, "item-separator": None, "indent": True}).config_digest
    )
    assert sink.config_digest != XmlFileSink(parameters).config_digest
    assert len(sink.config_digest) == 64


@pytest.mark.parametrize("exists", [False, True])
def test_serializer_error_never_creates_or_truncates_file(tmp_path, source_document, exists):
    from pyxsd.xslt.errors import XsltSerializationError

    path = tmp_path / "out.xml"
    if exists:
        path.write_bytes(b"preserve")
    with pytest.raises(XsltSerializationError):
        XmlFileSink({"encoding": "invalid-codec"}).write(
            source_document, FileDestination(path), sink_context()
        )
    if exists:
        assert path.read_bytes() == b"preserve"
    else:
        assert not path.exists()


def binary(lexical):
    return XdmAtomic(lexical, "{http://www.w3.org/2001/XMLSchema}base64Binary")


@pytest.mark.parametrize("lexical", ["/wAB", " \t/w\rA\nB "])
def test_binary_sink_preserves_bytes_and_normalizes_xml_whitespace(
    source_document, tmp_path, lexical
):
    document = source_document.replace_xdm((binary(lexical),), action_id="prepare")
    path = tmp_path / "out.bin"
    receipt = BinaryFileSink().write(document, FileDestination(path), sink_context())
    assert path.read_bytes() == b"\xff\x00\x01"
    assert receipt == SinkReceipt(
        "save", "out", path=str(path), bytes_written=3, media_type="application/octet-stream"
    )
    assert BinaryFileSink().config_digest is None


@pytest.mark.parametrize(
    "kind",
    [
        "empty",
        "many",
        "node",
        "map",
        "array",
        "atomic",
        "invalid",
        "zero-bytes",
        "non-xml-whitespace",
    ],
)
def test_binary_sink_rejects_invalid_output_before_opening(source_document, tmp_path, kind):
    xdm = {
        "empty": (),
        "many": (binary("AA=="), binary("AA==")),
        "node": source_document.xdm,
        "map": (XdmMap(()),),
        "array": (XdmArray(()),),
        "atomic": (XdmAtomic.string("AA=="),),
        "invalid": (binary("not base64"),),
        "zero-bytes": (binary(" \n\t"),),
        "non-xml-whitespace": (binary("AA==\u00a0"),),
    }[kind]
    document = source_document.replace_xdm(xdm, action_id="prepare")
    path = tmp_path / "out.bin"
    with pytest.raises(AdapterExecutionError) as caught:
        BinaryFileSink().write(document, FileDestination(path), sink_context())
    assert caught.value.reason == "shape"
    assert not path.exists()


@pytest.mark.parametrize("lexical", ["AB==", "AAB="])
def test_binary_sink_rejects_noncanonical_padding_without_truncating(
    source_document, tmp_path, lexical
):
    document = source_document.replace_xdm((binary(lexical),), action_id="prepare")
    path = tmp_path / "out.bin"
    path.write_bytes(b"preserve")
    with pytest.raises(AdapterExecutionError) as caught:
        BinaryFileSink().write(document, FileDestination(path), sink_context())
    assert caught.value.reason == "shape"
    assert path.read_bytes() == b"preserve"


@pytest.mark.parametrize("sink_type", [XmlFileSink, BinaryFileSink])
def test_builtin_sinks_require_exact_document_and_file_destination(
    source_document, tmp_path, sink_type
):
    sink = sink_type()
    path = tmp_path / "out"
    with pytest.raises(AdapterExecutionError, match="PipelineDocument") as bad_artifact:
        sink.write(
            BindingView("binding", 1, Validity.VALID, "check"),
            FileDestination(path),
            sink_context(),
        )
    with pytest.raises(AdapterExecutionError, match="SpecializedFile") as bad_destination:
        sink.write(source_document, SpecializedFile(path), sink_context())
    assert bad_artifact.value.reason == bad_destination.value.reason == "shape"
    assert not path.exists()


def test_sink_requires_a_named_context_before_opening(source_document, tmp_path):
    path = tmp_path / "out.xml"
    with pytest.raises(TypeError, match="destination_key"):
        XmlFileSink().write(source_document, FileDestination(path), AdapterContext("save"))
    assert not path.exists()


def test_file_destination_normalizes_path_without_opening(tmp_path):
    class PathString(str):
        pass

    class EncodedPath:
        def __fspath__(self):
            return b"bytes"

    path = tmp_path / "absent" / "out"
    assert FileDestination(path).path == str(path)
    assert type(FileDestination(PathString(path)).path) is str
    for value in (b"bytes", EncodedPath(), object()):
        with pytest.raises(TypeError, match="path"):
            FileDestination(value)
    for value in ("", "\0"):
        with pytest.raises(ValueError, match="path"):
            FileDestination(value)
    assert not path.parent.exists()


def test_context_checks_and_preserves_destination_key():
    assert AdapterContext("save").destination_key is None
    context = AdapterContext("save", destination_key="xml")
    assert context.destination_key == "xml" and type(context.destination_key) is str
    assert context != AdapterContext("save")
    assert hash(context) == hash(AdapterContext("save", destination_key="xml"))
    for value in (1, StringKind.XML):
        with pytest.raises(TypeError, match="destination_key"):
            AdapterContext("save", destination_key=value)
    with pytest.raises(ValueError, match="destination_key"):
        AdapterContext("save", destination_key="")


def test_callable_transform_is_a_structural_adapter_and_calls_function_once(source_document):
    inputs = []
    with pytest.raises(TypeError, match="function"):
        CallableTransform(None)
    for name in (None, "", StringKind.XML):
        with pytest.raises(TypeError, match="adapter_id"):
            CallableTransform(inputs.append, adapter_id=name)
    adapter = CallableTransform(inputs.append, adapter_id="xml")
    input = TransformInput(source_document, {}, {})
    assert isinstance(adapter, TransformAdapter)
    assert isinstance(RecordingSink(), SinkAdapter)
    assert CallableTransform(inputs.append).adapter_id == "pyxsd.callable"
    assert type(adapter.adapter_id) is str and adapter.adapter_id == "xml"
    assert adapter.config_digest is None
    assert adapter.transform(input, AdapterContext("render")) is None
    assert inputs == [input]
    with pytest.raises(FrozenInstanceError):
        adapter.function = None


def test_transform_input_snapshots_ports_and_occurrences(source_document, valid_occurrence):
    view = ValidatedXdmView("check", source_document.tree, source_document.provenance)
    binding = BindingView("native", object(), Validity.VALID, "check")
    bindings = {StringKind.XML: binding}
    views = {"check": view}
    occurrences = [valid_occurrence]
    input = TransformInput(source_document, bindings, views, occurrences)
    bindings.clear()
    views.clear()
    occurrences.clear()
    assert input.bindings["xml"] is binding
    assert type(next(iter(input.bindings))) is str
    assert input.validated_views["check"] is view
    assert input.occurrences == (valid_occurrence,)
    with pytest.raises(TypeError):
        input.bindings["new"] = binding
    for field, value in [
        ("document", None),
        ("bindings", []),
        ("bindings", {1: binding}),
        ("bindings", {"key": view}),
        ("validated_views", {"key": binding}),
        ("occurrences", [None]),
        ("occurrences", None),
    ]:
        kwargs = {
            "document": source_document,
            "bindings": {},
            "validated_views": {},
            "occurrences": (),
        }
        kwargs[field] = value
        with pytest.raises(TypeError, match=field):
            TransformInput(**kwargs)


def test_receipt_and_output_values_check_types_and_status_invariants():
    receipt = SinkReceipt(
        StringKind.XML, StringKind.XML, path=StringKind.XML, media_type=StringKind.XML
    )
    for member in ("sink_id", "destination_key", "path", "media_type"):
        assert type(getattr(receipt, member)) is str
        with pytest.raises(TypeError, match=member):
            replace(receipt, **{member: 42})
    with pytest.raises(TypeError, match="bytes_written"):
        replace(receipt, bytes_written=True)
    with pytest.raises(ValueError, match="bytes_written"):
        replace(receipt, bytes_written=-1)
    executed = OutputArtifact("xml", "xml", ActionStatus.EXECUTED, receipt)
    assert executed.receipt is receipt
    for field, value in [
        ("sink_id", 1),
        ("destination_key", 1),
        ("status", "executed"),
        ("receipt", object()),
        ("reason", 1),
    ]:
        with pytest.raises(TypeError, match=field):
            replace(executed, **{field: value})
    with pytest.raises(ValueError, match="reason"):
        replace(executed, reason="not allowed")
    for status in (ActionStatus.FAILED, ActionStatus.BLOCKED, ActionStatus.SKIPPED):
        with pytest.raises(ValueError, match="reason"):
            OutputArtifact("xml", "xml", status, None)
        with pytest.raises(ValueError, match="receipt"):
            OutputArtifact("xml", "xml", status, receipt, "the reason")
        output = OutputArtifact(StringKind.XML, StringKind.XML, status, None, StringKind.XML)
        assert type(output.sink_id) is type(output.destination_key) is type(output.reason) is str


def test_result_requires_output_artifacts(source_document):
    plan = (
        PlanBuilder().validate("check", using=RecordingValidator(), source="input").build("check")
    )
    result = Pipeline().run(plan, source_document)
    with pytest.raises(TypeError, match="OutputArtifact"):
        replace(result, outputs={"save": SinkReceipt("save", "out")})


def test_new_public_annotations_resolve_at_runtime():
    for public in (
        Destination,
        DestinationError,
        FileDestination,
        SinkReceipt,
        OutputArtifact,
        TransformInput,
        TransformAdapter,
        TransformAdapter.transform,
        SinkAdapter,
        SinkAdapter.write,
        CallableTransform,
        CallableTransform.transform,
        XmlFileSink,
        XmlFileSink.__init__,
        XmlFileSink.write,
        BinaryFileSink,
        BinaryFileSink.write,
        Pipeline,
        Pipeline.__init__,
        Pipeline.builder,
        Pipeline.run,
    ):
        get_type_hints(public)
