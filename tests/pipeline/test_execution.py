"""Deterministic plan execution, result values, and operational failures."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from io import BytesIO
from typing import get_type_hints

import pytest

from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline import (
    ActionResult,
    ActionStatus,
    AdapterContext,
    AdapterExecutionError,
    AdapterInput,
    BindingView,
    CallableTransform,
    CapabilityUnavailable,
    DocumentProvenance,
    FallbackAttempt,
    FileDestination,
    FormatRef,
    ImportedOccurrence,
    ImportOutcome,
    JsonSchemaValidator,
    JsonTextImporter,
    Occurrence,
    OccurrenceSet,
    OutputArtifact,
    PipelineDocument,
    PipelineExecutionError,
    PipelineResource,
    PipelineResult,
    PlanBuilder,
    ProcessingPlan,
    Remediation,
    ResourceBag,
    RunProvenance,
    SchematronValidator,
    SinkReceipt,
    SourceRef,
    ValidatedXdmView,
    ValidationIssue,
    ValidationLocation,
    ValidationOutcome,
    ValidationReport,
    Validity,
    XmlFileSink,
    XPathSelector,
    XsdBinding,
    XsdValidator,
)
from pyxsd.pipeline.executor import execute_plan
from pyxsd.pipeline.plans import (
    BindNode,
    GateNode,
    GroupMode,
    GroupNode,
    SelectNode,
    SinkNode,
    TransformNode,
    ValidateNode,
)
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.schema import Schema
from pyxsd.schemaless import JsonDocument, JsonParseError
from pyxsd.schematron import SchematronSchema
from pyxsd.schematron.errors import SchematronEvaluationError
from pyxsd.xdm.nodes import XdmDocument


class _CountingValidator:
    """Record calls and return a scripted validity."""

    adapter_id = "test.counting"
    config_digest = None

    def __init__(
        self,
        validity: Validity = Validity.VALID,
        *,
        report: ValidationReport | None = None,
        native_report: object | None = None,
        view: ValidatedXdmView | None = None,
    ) -> None:
        self.validity = validity
        self.report = ValidationReport() if report is None else report
        self.native_report = native_report
        self.view = view
        self.calls = 0
        self.inputs: list[tuple[AdapterInput, AdapterContext]] = []

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        self.calls += 1
        self.inputs.append((input, context))
        return ValidationOutcome(
            self.validity,
            self.report,
            native_report=self.native_report,
            validated_view=self.view,
            occurrence=input.occurrence,
        )


class _CountingImporter:
    adapter_id = "test.importer"
    config_digest = None

    def __init__(self) -> None:
        self.calls = 0

    def import_occurrence(self, occurrence, context) -> ImportOutcome:
        self.calls += 1
        pytest.fail("zero occurrences must not reach the importer")


class _CountingBinder:
    adapter_id = "test.binder"
    config_digest = None

    def __init__(self) -> None:
        self.calls = 0

    def bind(self, input: AdapterInput, context: AdapterContext) -> BindingView:
        self.calls += 1
        pytest.fail("zero validated views must not reach the binder")


class _RaisingValidator:
    adapter_id = "test.raising"
    config_digest = None

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        raise self.error


class _MalformedValidator:
    adapter_id = "test.malformed"
    config_digest = None

    def validate(self, input: AdapterInput, context: AdapterContext) -> object:
        return object()


class _RefusingImporter:
    adapter_id = "test.refusing"
    config_digest = None

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def import_occurrence(self, occurrence, context) -> ImportOutcome:
        raise self.error


class _Policy:
    def read(self, *args, **kwargs):
        pytest.fail("the executor does not read resources")

    def parse(self, *args, **kwargs):
        pytest.fail("the executor does not parse resources")


class _ReadOnlyPolicy:
    def read(self, *args, **kwargs):
        pytest.fail("the executor does not read resources")


class _TwoDocumentImporter:
    adapter_id = "test.two-document-importer"
    config_digest = None

    def __init__(self) -> None:
        self.calls = 0
        self.documents: list[PipelineDocument] = []

    def import_occurrence(self, occurrence, context) -> ImportOutcome:
        self.calls += 1
        tree = XdmDocument.parse(BytesIO(b"<item/>"))
        provenance = DocumentProvenance(
            occurrence.origin.source, (occurrence.origin,), action_id=context.action_id
        )
        document = PipelineDocument((tree,), FormatRef("text/xml"), provenance=provenance)
        self.documents.append(document)
        return ImportOutcome(document)


class _MixedViewValidator:
    adapter_id = "test.mixed-view"
    config_digest = None

    def __init__(self) -> None:
        self.inputs: list[AdapterInput] = []

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        self.inputs.append(input)
        view = None
        if input.occurrence is not None and input.occurrence.ordinal == 1:
            view = ValidatedXdmView(
                context.action_id, input.document.tree, input.document.provenance
            )
        return ValidationOutcome(
            Validity.VALID,
            ValidationReport(),
            validated_view=view,
            occurrence=input.occurrence,
        )


class _RecordingBinder:
    adapter_id = "test.recording-binder"
    config_digest = None

    def __init__(self) -> None:
        self.inputs: list[AdapterInput] = []

    def bind(self, input: AdapterInput, context: AdapterContext) -> BindingView:
        self.inputs.append(input)
        return BindingView(context.action_id, object(), Validity.VALID, "validate")


class _UnprintableError(Exception):
    def __str__(self) -> str:
        raise RuntimeError("no text")


class _LookupFailingValidator:
    adapter_id = "test.lookup-failing"
    config_digest = None

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def __getattr__(self, name: str):
        if name == "validate":
            raise self.error
        raise AttributeError(name)


class _FailOnSecondValidator:
    adapter_id = "test.fail-on-second"
    config_digest = None

    def __init__(
        self,
        error: BaseException,
        view: ValidatedXdmView,
        native_report: object,
    ) -> None:
        self.error = error
        self.view = view
        self.native_report = native_report
        self.calls = 0

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        self.calls += 1
        if self.calls == 2:
            raise self.error
        return ValidationOutcome(
            Validity.VALID,
            ValidationReport(),
            native_report=self.native_report,
            validated_view=self.view,
            occurrence=input.occurrence,
        )


class _IssueThenFailValidator:
    adapter_id = "test.issue-then-fail"
    config_digest = None

    def __init__(
        self,
        report: ValidationReport,
        native_report: object,
        error: BaseException,
    ) -> None:
        self.report = report
        self.native_report = native_report
        self.error = error
        self.calls = 0

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        self.calls += 1
        if self.calls == 2:
            raise self.error
        return ValidationOutcome(
            Validity.INVALID,
            self.report,
            native_report=self.native_report,
            occurrence=input.occurrence,
        )


def _issue(code: str, message: str) -> ValidationIssue:
    return ValidationIssue(code, message, location=ValidationLocation())


def _simple_plan(validator: _CountingValidator | None = None) -> ProcessingPlan:
    return (
        PlanBuilder()
        .validate(
            "v", source="input", using=_CountingValidator() if validator is None else validator
        )
        .build("v")
    )


def test_select_import_validate_chain_builds_imported_occurrences_and_json_pointers(json_payloads):
    selector = XPathSelector("/root/payload/text()")
    schema = {
        "properties": {
            "items": {"items": {"properties": {"n": {"type": "string"}}}},
            "version": {"type": "string"},
        }
    }
    builder = PlanBuilder()
    builder.select("picked", source="input", selector=selector)
    builder.import_occurrences("parse", source="picked", using=JsonTextImporter())
    builder.validate("schema", source="parse", using=JsonSchemaValidator(schema))
    result = execute_plan(builder.build("schema"), json_payloads)

    source = selector.evaluate(json_payloads, action_id="picked")
    imported = result.actions["parse"].occurrences
    assert result.execution_order == ("picked", "parse", "schema")
    assert result.provenance.adapter_ids == (
        "pyxsd.xpath-selector",
        "pyxsd.json-text",
        "pyxsd.json-schema",
    )
    assert len(imported) == len(source) == 2
    expected = [
        {"items": [{"n": 3}], "nested": {"a/b~c": 7}},
        {"version": 2},
    ]
    for position, occurrence in enumerate(imported):
        assert type(occurrence) is ImportedOccurrence
        assert isinstance(occurrence.native, JsonDocument)
        assert occurrence.native.to_data() == expected[position]
        assert occurrence.node_id == source[position].node_id
        assert occurrence.path == source[position].path
        assert occurrence.document.format == FormatRef("application/json")
        assert occurrence.document.provenance.action_id == "parse"
    assert result.actions["parse"].status is ActionStatus.EXECUTED
    assert result.actions["parse"].validity is Validity.NOT_EVALUATED
    assert result.actions["schema"].validity is Validity.INVALID
    assert [issue.location.pointer for issue in result.report] == ["/items/0/n", "/version"]
    assert len(result.native_reports["schema"]) == 2
    assert result.views["schema"] == (None, None)


def test_zero_occurrences_skip_import_validate_and_bind(document_from_xml):
    document = document_from_xml(b"<root/>")
    validator = _CountingValidator()
    importer = _CountingImporter()
    binder = _CountingBinder()
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/root/missing"))
    builder.import_occurrences("i", source="s", using=importer)
    builder.validate("v", source="i", using=validator)
    builder.validate("chained", source="v", using=validator)
    builder.bind("b", source="chained", using=binder)
    result = execute_plan(builder.build("b"), document)

    assert result.execution_order == ("s",)
    for node_id in ("s", "i", "v", "chained", "b"):
        assert result.actions[node_id].status is ActionStatus.EXECUTED
    assert result.actions["i"].validity is Validity.NOT_EVALUATED
    assert len(result.actions["i"].occurrences) == 0
    assert result.actions["v"].validity is Validity.NOT_EVALUATED
    assert type(result.actions["v"].occurrences) is OccurrenceSet
    assert len(result.actions["v"].occurrences) == 0
    assert result.actions["v"].report.issues == ()
    assert result.actions["chained"].occurrences is None
    assert result.actions["b"].validity is Validity.NOT_EVALUATED
    assert importer.calls == validator.calls == binder.calls == 0
    assert result.native_reports["v"] == ()
    assert result.views["v"] == ()
    assert result.bindings == {}
    assert result.report.issues == ()
    assert result.validity is Validity.NOT_EVALUATED


def test_bind_one_validated_view(xsd, source_document):
    builder = PlanBuilder()
    builder.validate("v", source="input", using=XsdValidator(xsd))
    builder.bind("b", source="v", using=XsdBinding())
    result = execute_plan(builder.build("b"), source_document)

    binding = result.bindings["b"]
    assert result.execution_order == ("v", "b")
    assert type(binding) is BindingView
    assert binding.name == "b"
    assert binding.source_action == "v"
    assert result.actions["b"].binding is binding
    assert result.actions["b"].bindings == (binding,)
    assert result.actions["b"].validity is Validity.NOT_EVALUATED
    assert result.actions["v"].validity is Validity.VALID
    assert len(result.views["v"]) == 1


def test_bind_fans_out_over_every_validated_view(document_from_xml):
    document = document_from_xml(
        b"<root><invoice version='1'><amount>2</amount></invoice>"
        b"<invoice version='1'><amount>3</amount></invoice></root>"
    )
    schema = Schema.compile(
        BytesIO(
            b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
              <xs:element name="root">
                <xs:complexType>
                  <xs:sequence>
                    <xs:element name="invoice" maxOccurs="unbounded">
                      <xs:complexType>
                        <xs:sequence>
                          <xs:element name="amount" type="xs:positiveInteger"/>
                        </xs:sequence>
                        <xs:attribute name="version" type="xs:integer" use="required"/>
                      </xs:complexType>
                    </xs:element>
                  </xs:sequence>
                </xs:complexType>
              </xs:element>
            </xs:schema>"""
        )
    )
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/root/invoice"))
    builder.validate("v", source="s", using=XsdValidator(schema))
    builder.bind("b", source="v", using=XsdBinding())
    result = execute_plan(builder.build("b"), document)

    assert result.execution_order == ("s", "v", "b")
    assert len(result.actions["v"].views) == 2
    assert [view.action_id for view in result.actions["v"].views] == ["v", "v"]
    assert len(result.actions["b"].bindings) == 2
    assert result.actions["b"].binding is None
    assert result.bindings == {}


def test_validate_consumes_a_prior_validated_view(xsd, source_document):
    second = _CountingValidator()
    builder = PlanBuilder()
    builder.validate("encore", source="input", using=XsdValidator(xsd))
    builder.validate("rules", source="encore", using=second)
    result = execute_plan(builder.build("rules"), source_document)

    assert result.execution_order == ("encore", "rules")
    assert result.actions["encore"].validity is Validity.VALID
    assert result.actions["rules"].validity is Validity.VALID
    [(input, context)] = second.inputs
    assert input.document is source_document
    assert input.view is result.actions["encore"].views[0]
    assert context.action_id == "rules"


_BENIGN_SCHEMATRON = b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron"
    queryBinding="xslt2">
  <pattern><rule context="*"><assert test="true()"/></rule></pattern>
</schema>"""


def test_ungrouped_invalid_beats_valid(xsd, invalid_document):
    builder = PlanBuilder()
    builder.validate("first", source="input", using=XsdValidator(xsd))
    builder.validate(
        "second",
        source="first",
        using=SchematronValidator(SchematronSchema.compile(_BENIGN_SCHEMATRON)),
    )
    result = execute_plan(builder.build("second"), invalid_document)

    assert result.actions["first"].validity is Validity.INVALID
    assert result.actions["second"].validity is Validity.VALID
    assert result.validity is Validity.INVALID


def test_execution_is_deterministic(document_from_xml):
    document = document_from_xml(b"<root><item>a</item><item>b</item></root>")

    def build() -> ProcessingPlan:
        builder = PlanBuilder()
        builder.validate(
            "a",
            source="input",
            using=_CountingValidator(Validity.VALID, report=ValidationReport([_issue("a", "a")])),
        )
        builder.validate(
            "z",
            source="input",
            using=_CountingValidator(Validity.VALID, report=ValidationReport([_issue("z", "z")])),
        )
        builder.all("g", children=["z", "a"])
        return builder.build("g")

    first = execute_plan(build(), document)
    second = execute_plan(build(), document)

    assert first.execution_order == second.execution_order == ("z", "a")
    assert list(first.actions) == list(second.actions) == ["z", "a", "g"]
    assert first.report == second.report
    assert [issue.message for issue in first.report] == ["z", "a"]
    assert first.provenance == second.provenance


def test_run_provenance_records_plan_resources_and_adapter_ids(xsd):
    origin = SourceRef("memory")
    zeta = PipelineResource.from_bytes("zeta.xml", b"<a/>", origin=origin)
    alpha = PipelineResource.from_bytes("alpha.xml", b"<b/>", origin=origin)
    document = PipelineDocument(
        (XdmDocument.parse(BytesIO(b"<root/>")),),
        FormatRef("text/xml"),
        provenance=DocumentProvenance(origin),
        resources=ResourceBag((zeta, alpha)),
    )
    builder = PlanBuilder()
    builder.validate("v1", source="input", using=XsdValidator(xsd))
    builder.validate("v2", source="v1", using=XsdValidator(xsd))
    plan = builder.build("v2")
    result = execute_plan(plan, document)

    assert result.provenance.plan_identity == plan.identity
    assert result.provenance.resource_hashes == (
        ("zeta.xml", zeta.sha256),
        ("alpha.xml", alpha.sha256),
    )
    assert result.provenance.adapter_ids == ("pyxsd.xsd",)
    assert result.provenance.diagnostics == ()


def test_run_provenance_hashes_are_empty_without_a_resource_bag(source_document):
    result = execute_plan(_simple_plan(), source_document)

    assert result.provenance.resource_hashes == ()
    assert result.provenance.diagnostics == ()


def test_plan_and_document_require_exact_types(source_document):
    plan = _simple_plan()
    with pytest.raises(TypeError, match="plan"):
        execute_plan(object(), source_document)
    with pytest.raises(TypeError, match="document"):
        execute_plan(plan, object())


def test_empty_destinations_are_accepted_without_sinks(source_document):
    assert not execute_plan(_simple_plan(), source_document, destinations={}).outputs


def test_destinations_must_be_a_mapping(source_document):
    with pytest.raises(TypeError, match="destinations"):
        execute_plan(_simple_plan(), source_document, destinations=[])


@pytest.mark.parametrize("policy", [object(), _ReadOnlyPolicy()], ids=["empty", "read-only"])
def test_resource_policy_shape_is_checked_before_any_adapter(source_document, policy):
    validator = _CountingValidator()
    plan = _simple_plan(validator)

    with pytest.raises(TypeError, match="resource_policy"):
        execute_plan(plan, source_document, resource_policy=policy)
    assert validator.calls == 0


def test_each_action_receives_the_run_context(source_document):
    policy = _Policy()
    validator = _CountingValidator()
    execute_plan(_simple_plan(validator), source_document, resource_policy=policy)

    [(input, context)] = validator.inputs
    assert input.document is source_document
    assert context.action_id == "v"
    assert context.resource_policy is policy
    assert context.provenance is source_document.provenance
    assert context.budgets == {}


def passthrough(input):
    return input.document.replace_xdm(input.document.xdm, action_id="t")


def test_transform_only_plan_has_no_evaluated_validity(source_document):
    builder = PlanBuilder().transform("t", using=CallableTransform(passthrough), source="input")
    result = execute_plan(builder.build("t"), source_document)
    assert result.validity is Validity.NOT_EVALUATED
    assert result.final_document.provenance.parents[0] is source_document.provenance


def test_select_reads_the_transformed_document(source_document, document_from_xml):
    replacement = document_from_xml(b"<different/>")
    transform = CallableTransform(
        lambda input: input.document.replace_xdm(replacement.xdm, action_id="t")
    )
    plan = ProcessingPlan(
        {
            "s": SelectNode("s", "t", XPathSelector("/different")),
            "t": TransformNode("t", "input", transform),
        },
        "s",
    )
    result = execute_plan(plan, source_document)
    assert result.actions["s"].occurrences[0].item is replacement.tree.root_element


def test_gate_terminal_evaluates_its_action_without_a_gate_record(source_document):
    plan = ProcessingPlan(
        {"g": GateNode("g", "v"), "v": ValidateNode("v", "input", _CountingValidator())},
        "g",
    )
    result = execute_plan(plan, source_document)
    assert tuple(result.actions) == result.execution_order == ("v",)
    assert result.validity is Validity.VALID


def test_gated_bind_blocks_when_its_gate_action_is_blocked(source_document):
    class PassingTransform:
        adapter_id = "test.pass"
        config_digest = None

        def transform(self, input, context):
            return input.document.replace_xdm(input.document.xdm, action_id=context.action_id)

    class SimpleBinder:
        adapter_id = "test.simple-binder"
        config_digest = None

        def bind(self, input, context):
            return BindingView(context.action_id, object(), Validity.VALID, "ok")

    nodes = {
        "bad": ValidateNode("bad", "input", _CountingValidator(Validity.INVALID)),
        "bad-gate": GateNode("bad-gate", "bad"),
        "blocked": TransformNode("blocked", "input", PassingTransform(), gates=("bad-gate",)),
        "downstream": ValidateNode("downstream", "blocked", _CountingValidator()),
        "blocked-group": GroupNode("blocked-group", GroupMode.ALL, ("downstream",)),
        "group-gate": GateNode("group-gate", "blocked-group"),
        "ok": ValidateNode("ok", "input", _CountingValidator()),
        "bind": BindNode("bind", "ok", SimpleBinder(), gates=("group-gate",)),
    }
    plan = ProcessingPlan(nodes, "bind")
    result = execute_plan(plan, source_document)
    assert result.actions["blocked"].status is ActionStatus.BLOCKED
    assert result.actions["downstream"].status is ActionStatus.BLOCKED
    assert result.actions["blocked-group"].status is ActionStatus.BLOCKED
    blocked_bind = result.actions["bind"]
    assert blocked_bind.status is ActionStatus.BLOCKED
    assert blocked_bind.reason == "blocked by upstream action 'blocked-group'"
    assert blocked_bind.binding is None
    assert "bind" not in result.execution_order


def test_sink_terminal_writes_to_the_supplied_path(source_document, tmp_path):
    plan = ProcessingPlan({"s": SinkNode("s", "input", XmlFileSink(), "out")}, "s")
    path = tmp_path / "out.xml"
    result = execute_plan(plan, source_document, destinations={"out": FileDestination(path)})
    assert result.outputs["s"].receipt.bytes_written == path.stat().st_size


def test_sink_roots_are_reached_even_when_they_are_not_the_terminal(source_document, tmp_path):
    builder = PlanBuilder()
    builder.validate("v", source="input", using=_CountingValidator())
    builder.sink("s", source="input", using=XmlFileSink(), destination="out")
    path = tmp_path / "out.xml"
    result = execute_plan(
        builder.build("v"), source_document, destinations={"out": FileDestination(path)}
    )
    assert result.execution_order == ("v", "s")
    assert path.is_file()


def test_fake_importer_policy_refusal_is_an_operational_failure(source_document):
    denial = ResourcePolicyError("denied")
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/invoice"))
    builder.import_occurrences("i", source="s", using=_RefusingImporter(denial))
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("i"), source_document)

    assert caught.value.action_id == "i"
    assert caught.value.cause is denial
    assert caught.value.__cause__ is denial
    assert caught.value.remediation is None
    assert caught.value.partial_result.actions["s"].status is ActionStatus.EXECUTED
    failed = caught.value.partial_result.actions["i"]
    assert failed.status is ActionStatus.FAILED
    assert type(failed.occurrences) is OccurrenceSet
    assert len(failed.occurrences) == 0
    assert failed.views == failed.native_reports == ()
    assert caught.value.partial_result.execution_order == ("s", "i")


def test_malformed_json_is_wrapped_with_the_parse_error(json_payloads):
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/root/broken/text()"))
    builder.import_occurrences("i", source="s", using=JsonTextImporter())
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("i"), json_payloads)

    assert caught.value.action_id == "i"
    assert isinstance(caught.value.cause, JsonParseError)
    assert caught.value.partial_result.actions["i"].status is ActionStatus.FAILED


def test_schematron_policy_refusal_is_an_operational_failure(tmp_path, source_document):
    primary = tmp_path / "primary.xml"
    primary.write_text("<invoice><amount>primary</amount></invoice>", encoding="utf-8")
    document = source_document.replace_xdm((XdmDocument.parse(primary),), action_id="load")
    schema = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern documents="'subordinate.xml'">
            <rule context="amount"><assert test="false()"/></rule>
          </pattern>
        </schema>"""
    )
    denial = ResourcePolicyError("rule-time read denied")

    class DenyingPolicy:
        def read(self, source, *, base, purpose):
            raise denial

        def parse(self, *args, **kwargs):
            pytest.fail("Schematron supplies the XML parser")

    builder = PlanBuilder()
    builder.validate("rules", source="input", using=SchematronValidator(schema))
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("rules"), document, resource_policy=DenyingPolicy())

    assert caught.value.action_id == "rules"
    assert isinstance(caught.value.cause, SchematronEvaluationError)
    assert caught.value.cause.__cause__ is denial
    assert caught.value.partial_result.actions["rules"].status is ActionStatus.FAILED


def test_programming_error_from_an_adapter_is_wrapped(source_document):
    failure = TypeError("bug")
    plan = PlanBuilder().validate("v", source="input", using=_RaisingValidator(failure)).build("v")
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, source_document)

    assert caught.value.action_id == "v"
    assert caught.value.cause is failure
    assert caught.value.__cause__ is failure
    assert caught.value.remediation is None
    failed = caught.value.partial_result.actions["v"]
    assert failed.status is ActionStatus.FAILED
    assert failed.occurrences is None
    assert failed.views == failed.native_reports == ()


def test_failure_reason_without_a_message_names_the_type(source_document):
    failure = TypeError()
    plan = PlanBuilder().validate("v", source="input", using=_RaisingValidator(failure)).build("v")
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, source_document)

    assert caught.value.partial_result.actions["v"].reason == "TypeError"


def test_wrong_typed_adapter_result_is_an_operational_failure(source_document):
    plan = PlanBuilder().validate("v", source="input", using=_MalformedValidator()).build("v")
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, source_document)

    assert caught.value.action_id == "v"
    assert isinstance(caught.value.cause, AdapterExecutionError)
    assert caught.value.cause.reason == "conversion"
    assert "ValidationOutcome" in str(caught.value.cause)
    assert "object" in str(caught.value.cause)
    assert caught.value.__cause__ is caught.value.cause
    failed = caught.value.partial_result.actions["v"]
    assert failed.status is ActionStatus.FAILED
    assert failed.cause is caught.value.cause
    assert "v" in caught.value.partial_result.execution_order


def test_process_control_exceptions_are_not_caught(source_document):
    failure = KeyboardInterrupt()
    plan = PlanBuilder().validate("v", source="input", using=_RaisingValidator(failure)).build("v")
    with pytest.raises(KeyboardInterrupt) as caught:
        execute_plan(plan, source_document)
    assert caught.value is failure


@pytest.fixture
def simple_result(source_document) -> PipelineResult:
    return execute_plan(_simple_plan(), source_document)


def test_execution_error_contract(simple_result):
    remedy = Remediation("add an evaluator")
    cause = CapabilityUnavailable("missing", "no evaluator", remediation=remedy)
    error = PipelineExecutionError("v", simple_result, cause, remedy)

    assert isinstance(error, PyXSDError)
    assert error.action_id == "v"
    assert error.partial_result is simple_result
    assert error.cause is cause
    assert error.remediation is remedy
    assert "v" in str(error)
    assert "no evaluator" in str(error)

    plain = PipelineExecutionError("v", simple_result, TypeError("boom"))
    assert plain.remediation is None


def test_operational_failure_retains_the_causes_remediation(source_document):
    remedy = Remediation("add an evaluator")
    failure = CapabilityUnavailable("missing", "no evaluator", remediation=remedy)
    plan = PlanBuilder().validate("v", source="input", using=_RaisingValidator(failure)).build("v")
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, source_document)

    assert caught.value.cause is failure
    assert caught.value.remediation is remedy


@pytest.mark.parametrize(
    ("args", "match"),
    [
        (("", None, TypeError("x")), "action_id"),
        ((1, None, TypeError("x")), "action_id"),
        (("v", object(), TypeError("x")), "partial_result"),
        (("v", None, "boom"), "cause"),
        (("v", None, TypeError("x"), object()), "remediation"),
    ],
)
def test_execution_error_rejects_invalid_fields(simple_result, args, match):
    action_id, partial_result, cause, *remediation = args
    if partial_result is None:
        partial_result = simple_result
    with pytest.raises(TypeError, match=match):
        PipelineExecutionError(action_id, partial_result, cause, *remediation)


def test_result_values_are_frozen_and_mappings_are_read_only(simple_result):
    with pytest.raises(FrozenInstanceError):
        simple_result.validity = Validity.INVALID
    for name in ("actions", "native_reports", "views", "bindings", "outputs"):
        with pytest.raises(TypeError):
            getattr(simple_result, name)["x"] = object()
    assert not hasattr(simple_result, "__dict__")
    assert not hasattr(simple_result.actions["v"], "__dict__")


def test_new_public_values_resolve_type_hints():
    for value in (ActionResult, FallbackAttempt, RunProvenance, PipelineResult):
        assert get_type_hints(value)


def _action_args(**overrides: object) -> dict[str, object]:
    args: dict[str, object] = {
        "node_id": "v",
        "status": ActionStatus.EXECUTED,
        "validity": Validity.VALID,
    }
    args.update(overrides)
    return args


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("node_id", 4, TypeError),
        ("node_id", "", ValueError),
        ("status", "executed", TypeError),
        ("validity", "valid", TypeError),
        ("report", object(), TypeError),
        ("native_reports", "text", TypeError),
        ("native_reports", 5, TypeError),
        ("views", [object()], TypeError),
        ("views", "text", TypeError),
        ("binding", object(), TypeError),
        ("bindings", [object()], TypeError),
        ("occurrences", object(), TypeError),
        ("attempts", [object()], TypeError),
        ("reason", 5, TypeError),
        ("reason", "", ValueError),
        ("cause", "boom", TypeError),
        ("document", object(), TypeError),
    ],
)
def test_action_result_rejects_invalid_fields(field, value, error):
    with pytest.raises(error, match=field):
        ActionResult(**_action_args(**{field: value}))


def test_action_result_stores_payloads_by_identity(memory_provenance, xml_document):
    view = ValidatedXdmView("v", xml_document, memory_provenance())
    binding = BindingView("b", object(), Validity.VALID, "v")
    occurrence = Occurrence(xml_document, "s", memory_provenance(), 0, xml_document.node_id, None)
    attempt = FallbackAttempt("a", ("code",))
    report = ValidationReport([_issue("issue", "issue")])
    native = object()
    action = ActionResult(
        "v",
        ActionStatus.EXECUTED,
        Validity.VALID,
        report=report,
        native_reports=[native],
        views=[view],
        binding=binding,
        bindings=[binding],
        occurrences=OccurrenceSet([occurrence]),
        attempts=[attempt],
    )

    assert action.report is report
    assert action.native_reports == (native,)
    assert action.views == (view,)
    assert action.binding is binding
    assert action.bindings == (binding,)
    assert action.occurrences == OccurrenceSet([occurrence])
    assert action.attempts == (attempt,)
    assert action.reason is None
    assert action.cause is None


class _Text(str):
    def __str__(self) -> str:
        return "wrong"


def test_result_values_store_plain_strings(memory_provenance, xml_document):
    cause = ValueError("x")
    action = ActionResult(
        _Text("v"),
        ActionStatus.FAILED,
        Validity.NOT_EVALUATED,
        reason=_Text("why"),
        cause=cause,
    )
    attempt = FallbackAttempt(_Text("a"), (_Text("code"),))
    provenance = RunProvenance(_Text("hash"), [(_Text("uri"), _Text("digest"))], (), ())
    document = PipelineDocument(
        (xml_document,), FormatRef("text/xml"), provenance=memory_provenance()
    )
    result = PipelineResult(
        Validity.VALID,
        document,
        document,
        {_Text("v"): action},
        (_Text("v"),),
        ValidationReport(),
        {},
        {},
        {},
        {},
        provenance,
    )

    assert type(action.node_id) is str and action.node_id == "v"
    assert type(action.reason) is str and action.reason == "why"
    assert action.cause is cause
    assert type(attempt.alternative_id) is str and attempt.alternative_id == "a"
    assert type(attempt.codes[0]) is str and attempt.codes == ("code",)
    assert type(provenance.plan_identity) is str and provenance.plan_identity == "hash"
    assert provenance.resource_hashes == (("uri", "digest"),)
    assert [type(key) for key in result.actions] == [str]
    assert result.execution_order == ("v",)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("alternative_id", 4, TypeError),
        ("alternative_id", "", ValueError),
        ("codes", "text", TypeError),
        ("codes", [5], TypeError),
    ],
)
def test_fallback_attempt_rejects_invalid_fields(field, value, error):
    args: dict[str, object] = {"alternative_id": "a", "codes": ()}
    args[field] = value
    with pytest.raises(error, match=field):
        FallbackAttempt(**args)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("plan_identity", 4, TypeError),
        ("plan_identity", "", ValueError),
        ("resource_hashes", "text", TypeError),
        ("resource_hashes", 5, TypeError),
        ("resource_hashes", [("uri",)], TypeError),
        ("resource_hashes", [("uri", 5)], TypeError),
        ("adapter_ids", "text", TypeError),
        ("adapter_ids", [5], TypeError),
        ("diagnostics", "text", TypeError),
        ("diagnostics", [5], TypeError),
    ],
)
def test_run_provenance_rejects_invalid_fields(field, value, error):
    args: dict[str, object] = {
        "plan_identity": "hash",
        "resource_hashes": (),
        "adapter_ids": (),
        "diagnostics": (),
    }
    args[field] = value
    with pytest.raises(error, match=field):
        RunProvenance(**args)


def _result_args(result: PipelineResult) -> dict[str, object]:
    return {
        "validity": result.validity,
        "original_document": result.original_document,
        "final_document": result.final_document,
        "actions": result.actions,
        "execution_order": result.execution_order,
        "report": result.report,
        "native_reports": result.native_reports,
        "views": result.views,
        "bindings": result.bindings,
        "outputs": result.outputs,
        "provenance": result.provenance,
    }


@pytest.mark.parametrize(
    ("field", "value", "error", "match"),
    [
        ("validity", "valid", TypeError, "validity"),
        ("original_document", object(), TypeError, "original_document"),
        ("final_document", object(), TypeError, "final_document"),
        ("actions", object(), TypeError, "actions"),
        ("actions", {"v": object()}, TypeError, "actions"),
        (
            "actions",
            {5: ActionResult("v", ActionStatus.EXECUTED, Validity.VALID)},
            TypeError,
            "actions",
        ),
        ("execution_order", "text", TypeError, "execution_order"),
        ("execution_order", [5], TypeError, "execution_order"),
        ("report", object(), TypeError, "report"),
        ("native_reports", object(), TypeError, "native_reports"),
        ("native_reports", {"v": "text"}, TypeError, "native_reports"),
        ("views", object(), TypeError, "views"),
        ("views", {"v": [object()]}, TypeError, "views"),
        ("bindings", object(), TypeError, "bindings"),
        ("bindings", {"b": object()}, TypeError, "bindings"),
        ("outputs", object(), TypeError, "outputs"),
        (
            "outputs",
            {5: OutputArtifact("s", "out", ActionStatus.EXECUTED, SinkReceipt("s", "out"))},
            TypeError,
            "outputs key",
        ),
        ("provenance", object(), TypeError, "provenance"),
    ],
)
def test_pipeline_result_rejects_invalid_fields(simple_result, field, value, error, match):
    args = _result_args(simple_result)
    args[field] = value
    with pytest.raises(error, match=match):
        PipelineResult(**args)


def test_pipeline_result_copies_and_freezes_mappings(simple_result):
    action = simple_result.actions["v"]
    actions = {"v": action}
    native_reports = {"v": [object()]}
    views: dict[str, list[object]] = {"v": []}
    bindings: dict[str, object] = {}
    output = OutputArtifact("out", "file", ActionStatus.EXECUTED, SinkReceipt("out", "file"))
    outputs = {"out": output}
    result = PipelineResult(
        simple_result.validity,
        simple_result.original_document,
        simple_result.final_document,
        actions,
        simple_result.execution_order,
        simple_result.report,
        native_reports,
        views,
        bindings,
        outputs,
        simple_result.provenance,
    )

    actions.clear()
    native_reports["v"].append(object())
    views["v"].append(object())
    bindings["b"] = object()
    outputs.clear()
    outputs["other"] = output

    assert list(result.actions) == ["v"]
    assert isinstance(result.native_reports["v"], tuple)
    assert result.native_reports["v"] == (native_reports["v"][0],)
    assert result.views["v"] == ()
    assert result.bindings == {}
    assert list(result.outputs) == ["out"]
    assert result.outputs["out"] is output


def test_fan_out_views_keep_occurrence_slots_and_bind_their_own_documents(document_from_xml):
    document = document_from_xml(b"<root><item>A</item><item>B</item></root>")
    importer = _TwoDocumentImporter()
    validator = _MixedViewValidator()
    binder = _RecordingBinder()
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/root/item"))
    builder.import_occurrences("i", source="s", using=importer)
    builder.validate("v", source="i", using=validator)
    builder.bind("b", source="v", using=binder)
    result = execute_plan(builder.build("b"), document)

    assert result.execution_order == ("s", "i", "v", "b")
    views = result.actions["v"].views
    assert len(views) == 2
    assert views[0] is None
    assert views[1] is not None
    assert views == result.views["v"]
    assert result.actions["v"].native_reports == (None, None)
    assert len(binder.inputs) == 1
    assert binder.inputs[0].view is views[1]
    assert binder.inputs[0].document is importer.documents[1]
    binding = result.actions["b"].bindings[0]
    assert result.actions["b"].binding is binding
    assert result.bindings["b"] is binding


def test_bind_calls_once_with_view_none_when_no_outcome_has_a_view(schematron, source_document):
    binder = _RecordingBinder()
    builder = PlanBuilder()
    builder.validate("v", source="input", using=SchematronValidator(schematron))
    builder.bind("b", source="v", using=binder)
    result = execute_plan(builder.build("b"), source_document)

    assert result.actions["v"].views == (None,)
    assert result.views["v"] == (None,)
    assert len(binder.inputs) == 1
    assert binder.inputs[0].view is None
    assert binder.inputs[0].document is source_document


def test_bind_without_any_view_surfaces_the_binders_view_error(schematron, source_document):
    builder = PlanBuilder()
    builder.validate("v", source="input", using=SchematronValidator(schematron))
    builder.bind("b", source="v", using=XsdBinding())
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("b"), source_document)

    assert caught.value.action_id == "b"
    assert isinstance(caught.value.cause, AdapterExecutionError)
    assert caught.value.cause.reason == "view"
    assert caught.value.partial_result.actions["v"].views == (None,)


def test_group_report_follows_execution_order_for_sibling_dependencies(source_document):
    issue_a = _issue("a", "a")
    issue_b = _issue("b", "b")
    view_b = ValidatedXdmView("b", source_document.tree, source_document.provenance)
    first = _CountingValidator(Validity.VALID, report=ValidationReport([issue_b]), view=view_b)
    second = _CountingValidator(Validity.VALID, report=ValidationReport([issue_a]))
    builder = PlanBuilder()
    builder.validate("b", source="input", using=first)
    builder.validate("a", source="b", using=second)
    builder.all("g", children=["a", "b"])
    result = execute_plan(builder.build("g"), source_document)

    assert result.execution_order == ("b", "a")
    assert result.actions["g"].report.issues == (issue_b, issue_a)
    assert result.report.issues == (issue_b, issue_a)
    assert list(result.actions) == ["b", "a", "g"]
    assert second.inputs[0][0].view is view_b


def test_policy_accessor_capability_error_is_not_fallback_matched(source_document):
    failure = CapabilityUnavailable("missing", "policy exploded", capabilities=("pdf",))

    class HostilePolicy:
        def __init__(self) -> None:
            self.reads = 0

        @property
        def read(self):
            self.reads += 1
            if self.reads > 1:
                raise failure
            return self._read

        @property
        def parse(self):
            return self._parse

        def _read(self, *args, **kwargs):
            pytest.fail("the executor does not read resources")

        def _parse(self, *args, **kwargs):
            pytest.fail("the executor does not parse resources")

    policy = HostilePolicy()
    first = _CountingValidator()
    second = _CountingValidator()
    builder = PlanBuilder()
    builder.validate("a", source="input", using=first)
    builder.validate("b", source="input", using=second)
    builder.capability_fallback(
        "f", alternatives=["a", "b"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document, resource_policy=policy)

    assert caught.value.action_id == "a"
    assert caught.value.cause is failure
    assert first.calls == second.calls == 0
    partial = caught.value.partial_result
    assert partial.actions["a"].status is ActionStatus.FAILED
    assert partial.actions["f"].status is ActionStatus.FAILED
    assert partial.actions["f"].cause is failure
    assert partial.actions["f"].attempts == ()
    assert list(partial.actions) == ["a", "f"]


def test_unprintable_cause_keeps_identity_and_names_the_class(source_document):
    failure = _UnprintableError()
    plan = PlanBuilder().validate("v", source="input", using=_RaisingValidator(failure)).build("v")
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, source_document)

    assert caught.value.cause is failure
    assert caught.value.__cause__ is failure
    assert "_UnprintableError" in str(caught.value)
    failed = caught.value.partial_result.actions["v"]
    assert failed.cause is failure
    assert "_UnprintableError" in (failed.reason or "")


@pytest.mark.parametrize(
    ("status", "reason", "cause"),
    [
        (ActionStatus.EXECUTED, "why", None),
        (ActionStatus.EXECUTED, None, ValueError("x")),
        (ActionStatus.FAILED, None, ValueError("x")),
        (ActionStatus.FAILED, "why", None),
        (ActionStatus.BLOCKED, None, None),
        (ActionStatus.BLOCKED, "why", ValueError("x")),
        (ActionStatus.SKIPPED, None, None),
        (ActionStatus.SKIPPED, "why", ValueError("x")),
    ],
)
def test_action_result_rejects_inconsistent_status_fields(status, reason, cause):
    with pytest.raises(ValueError, match=status.name):
        ActionResult(**_action_args(status=status, reason=reason, cause=cause))


@pytest.mark.parametrize(
    ("status", "reason", "cause"),
    [
        (ActionStatus.EXECUTED, None, None),
        (ActionStatus.FAILED, "why", ValueError("x")),
        (ActionStatus.BLOCKED, "why", None),
        (ActionStatus.SKIPPED, "why", None),
    ],
)
def test_action_result_accepts_consistent_status_fields(status, reason, cause):
    action = ActionResult(**_action_args(status=status, reason=reason, cause=cause))

    assert action.status is status
    assert action.reason == reason
    assert action.cause is cause


def test_action_result_requires_binding_to_match_bindings():
    binding = BindingView("b", object(), Validity.VALID, "v")
    other = BindingView("b", object(), Validity.VALID, "v")
    for overrides in (
        {"binding": binding},
        {"bindings": [binding]},
        {"binding": binding, "bindings": [other]},
        {"binding": binding, "bindings": [binding, other]},
    ):
        with pytest.raises(ValueError, match="binding"):
            ActionResult(**_action_args(**overrides))

    action = ActionResult(**_action_args(binding=binding, bindings=[binding]))
    assert action.binding is binding
    assert action.bindings == (binding,)


def test_long_linear_validation_chain_executes_iteratively(source_document):
    length = 2000
    builder = PlanBuilder()
    builder.validate("v0", source="input", using=_CountingValidator())
    for index in range(1, length):
        builder.validate(f"v{index}", source=f"v{index - 1}", using=_CountingValidator())
    result = execute_plan(builder.build(f"v{length - 1}"), source_document)

    expected = tuple(f"v{index}" for index in range(length))
    assert result.execution_order == expected
    assert tuple(result.actions) == expected
    assert all(result.actions[node_id].status is ActionStatus.EXECUTED for node_id in expected)


@pytest.mark.parametrize("source", ["select", "import", "validation"])
def test_first_fan_out_failure_keeps_empty_slots(json_payloads, source):
    failure = TypeError("first call failed")
    builder = PlanBuilder().select(
        "select", source="input", selector=XPathSelector("/root/payload/text()")
    )
    if source == "import":
        builder.import_occurrences("import", source="select", using=JsonTextImporter())
    elif source == "validation":
        builder.validate("validation", source="select", using=_ViewForEveryValidator())
    builder.validate("v", source=source, using=_RaisingValidator(failure))
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("v"), json_payloads)

    assert caught.value.action_id == "v"
    assert caught.value.cause is failure
    partial = caught.value.partial_result
    assert len(partial.actions[source].occurrences) == 2
    failed = partial.actions["v"]
    assert failed.status is ActionStatus.FAILED
    assert failed.cause is failure
    assert type(failed.occurrences) is OccurrenceSet
    assert len(failed.occurrences) == 0
    assert failed.views == partial.views["v"] == ()
    assert failed.native_reports == partial.native_reports["v"] == ()


def test_fan_out_failure_keeps_completed_slots(document_from_xml):
    document = document_from_xml(b"<root><item>A</item><item>B</item><item>C</item></root>")
    view = ValidatedXdmView("v", document.tree, document.provenance)
    native = object()
    failure = TypeError("second call failed")
    validator = _FailOnSecondValidator(failure, view, native)
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/root/item"))
    builder.validate("v", source="s", using=validator)
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("v"), document)

    assert caught.value.action_id == "v"
    assert caught.value.cause is failure
    assert validator.calls == 2
    partial = caught.value.partial_result
    record = partial.actions["v"]
    assert record.status is ActionStatus.FAILED
    assert record.cause is failure
    assert record.views == (view,)
    assert record.native_reports == (native,)
    assert len(record.occurrences) == 1
    assert record.occurrences[0].ordinal == 0
    assert partial.views["v"] == (view,)
    assert partial.native_reports["v"] == (native,)
    assert partial.execution_order == ("s", "v")
    assert list(partial.actions) == ["s", "v"]


def test_fan_out_failure_keeps_completed_common_reports(document_from_xml):
    document = document_from_xml(b"<root><item>A</item><item>B</item><item>C</item></root>")
    issue = _issue("bad", "first occurrence is invalid")
    report = ValidationReport([issue])
    native = object()
    failure = TypeError("second call failed")
    validator = _IssueThenFailValidator(report, native, failure)
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/root/item"))
    builder.validate("v", source="s", using=validator)
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("v"), document)

    assert caught.value.action_id == "v"
    assert caught.value.cause is failure
    assert validator.calls == 2
    partial = caught.value.partial_result
    record = partial.actions["v"]
    assert record.status is ActionStatus.FAILED
    assert record.report.issues == (issue,)
    assert record.views == (None,)
    assert record.native_reports == (native,)
    assert len(record.occurrences) == 1
    assert record.occurrences[0].ordinal == 0
    assert partial.report.issues == (issue,)
    assert partial.views["v"] == (None,)
    assert partial.native_reports["v"] == (native,)
    assert partial.execution_order == ("s", "v")
    assert list(partial.actions) == ["s", "v"]


def test_adapter_attribute_lookup_failure_is_wrapped(source_document):
    failure = AttributeError("no validate")
    plan = (
        PlanBuilder()
        .validate("v", source="input", using=_LookupFailingValidator(failure))
        .build("v")
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, source_document)

    assert caught.value.action_id == "v"
    assert caught.value.cause is failure
    assert caught.value.__cause__ is failure
    failed = caught.value.partial_result.actions["v"]
    assert failed.status is ActionStatus.FAILED
    assert failed.cause is failure
    assert "v" not in caught.value.partial_result.execution_order


def test_fallback_lookup_capability_error_is_not_matched(source_document):
    failure = CapabilityUnavailable("missing", "lookup exploded", capabilities=("pdf",))
    second = _CountingValidator()
    builder = PlanBuilder()
    builder.validate("a", source="input", using=_LookupFailingValidator(failure))
    builder.validate("b", source="input", using=second)
    builder.capability_fallback(
        "f", alternatives=["a", "b"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document)

    assert caught.value.action_id == "a"
    assert caught.value.cause is failure
    assert second.calls == 0
    partial = caught.value.partial_result
    assert partial.actions["a"].status is ActionStatus.FAILED
    assert partial.actions["f"].status is ActionStatus.FAILED
    assert partial.actions["f"].cause is failure
    assert partial.actions["f"].attempts == ()
    assert list(partial.actions) == ["a", "f"]


class _ViewForEveryValidator:
    adapter_id = "test.view-every"
    config_digest = None

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        return ValidationOutcome(
            Validity.VALID,
            ValidationReport(),
            validated_view=ValidatedXdmView(
                context.action_id, input.document.tree, input.document.provenance
            ),
            occurrence=input.occurrence,
        )


class _DerivedValidationOutcome(ValidationOutcome):
    pass


class _DerivedImportOutcome(ImportOutcome):
    pass


class _DerivedBindingView(BindingView):
    pass


class _DerivedOccurrenceSet(OccurrenceSet):
    pass


class _DerivedValidationValidator:
    adapter_id = "test.derived-validation"
    config_digest = None

    def validate(self, input: AdapterInput, context: AdapterContext) -> object:
        return _DerivedValidationOutcome(Validity.VALID, ValidationReport())


class _DerivedImportImporter:
    adapter_id = "test.derived-import"
    config_digest = None

    def __init__(self, document: PipelineDocument) -> None:
        self.document = document

    def import_occurrence(self, occurrence, context) -> object:
        return _DerivedImportOutcome(self.document)


class _DerivedBindingBinder:
    adapter_id = "test.derived-bind"
    config_digest = None

    def bind(self, input: AdapterInput, context: AdapterContext) -> object:
        return _DerivedBindingView(context.action_id, object(), Validity.VALID, "validate")


class _DerivedSelector:
    adapter_id = "test.derived-select"
    config_digest = None

    def evaluate(self, document, *, action_id) -> object:
        return _DerivedOccurrenceSet(())


def test_chained_validation_failure_keeps_the_forwarded_occurrence_slot(document_from_xml):
    document = document_from_xml(b"<root><item>A</item><item>B</item><item>C</item></root>")
    failure = TypeError("second chained call failed")
    second_view = ValidatedXdmView("v2", document.tree, document.provenance)
    native = object()
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/root/item"))
    builder.validate("v1", source="s", using=_ViewForEveryValidator())
    builder.validate("v2", source="v1", using=_FailOnSecondValidator(failure, second_view, native))
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("v2"), document)

    assert caught.value.action_id == "v2"
    assert caught.value.cause is failure
    partial = caught.value.partial_result
    record = partial.actions["v2"]
    assert record.status is ActionStatus.FAILED
    assert record.views == (second_view,)
    assert record.native_reports == (native,)
    assert len(record.occurrences) == 1
    assert record.occurrences[0] is partial.actions["v1"].occurrences[0]
    assert record.occurrences[0] is partial.actions["s"].occurrences[0]
    assert partial.views["v2"] == (second_view,)
    assert partial.native_reports["v2"] == (native,)
    assert len(partial.actions["v1"].occurrences) == 3
    assert list(partial.actions) == ["s", "v1", "v2"]


def test_derived_validation_outcome_is_an_operational_failure(source_document):
    plan = (
        PlanBuilder().validate("v", source="input", using=_DerivedValidationValidator()).build("v")
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, source_document)

    _assert_outcome_type_error(caught, "v", "ValidationOutcome", "_DerivedValidationOutcome")


@pytest.mark.parametrize(
    "name_error",
    [RuntimeError("class name unavailable"), None],
    ids=["lookup-raises", "non-string-name"],
)
def test_undescribable_outcome_class_is_an_operational_failure(source_document, name_error):
    class UndescribableName(type):
        def __getattribute__(cls, name):
            if name == "__name__":
                if name_error is not None:
                    raise name_error
                return 42
            return super().__getattribute__(name)

    class Outcome(ValidationOutcome, metaclass=UndescribableName):
        pass

    class Validator(_DerivedValidationValidator):
        def validate(self, input, context):
            return Outcome(Validity.VALID, ValidationReport())

    plan = PlanBuilder().validate("v", source="input", using=Validator()).build("v")
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(plan, source_document)

    _assert_outcome_type_error(caught, "v", "ValidationOutcome", "class could not be described")
    error = caught.value
    assert error.__cause__ is error.cause
    assert error.partial_result.actions["v"].cause is error.cause
    assert error.partial_result.execution_order == ("v",)
    if name_error is not None:
        assert error.cause.__cause__ is name_error
    else:
        assert isinstance(error.cause.__cause__, TypeError)


def test_derived_validation_outcome_is_not_fallback_matched(source_document):
    second = _CountingValidator()
    builder = PlanBuilder()
    builder.validate("a", source="input", using=_DerivedValidationValidator())
    builder.validate("b", source="input", using=second)
    builder.capability_fallback(
        "f", alternatives=["a", "b"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document)

    _assert_outcome_type_error(caught, "a", "ValidationOutcome", "_DerivedValidationOutcome")
    assert second.calls == 0
    assert caught.value.partial_result.actions["f"].status is ActionStatus.FAILED


def test_derived_import_outcome_is_an_operational_failure(source_document):
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/invoice"))
    builder.import_occurrences("i", source="s", using=_DerivedImportImporter(source_document))
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("i"), source_document)

    _assert_outcome_type_error(caught, "i", "ImportOutcome", "_DerivedImportOutcome")


def test_derived_binding_view_is_an_operational_failure(source_document):
    builder = PlanBuilder()
    builder.validate("v", source="input", using=_CountingValidator())
    builder.bind("b", source="v", using=_DerivedBindingBinder())
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("b"), source_document)

    _assert_outcome_type_error(caught, "b", "BindingView", "_DerivedBindingView")


def test_derived_occurrence_set_is_an_operational_failure(source_document):
    builder = PlanBuilder()
    builder.select("s", source="input", selector=_DerivedSelector())
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("s"), source_document)

    _assert_outcome_type_error(caught, "s", "OccurrenceSet", "_DerivedOccurrenceSet")


def _assert_outcome_type_error(caught, action_id, expected, received):
    assert caught.value.action_id == action_id
    cause = caught.value.cause
    assert isinstance(cause, AdapterExecutionError)
    assert cause.reason == "conversion"
    assert expected in str(cause)
    assert received in str(cause)
    assert caught.value.partial_result.actions[action_id].status is ActionStatus.FAILED
