"""Exercise coordinated processing through the public facade and guide."""

import re
import sys
import tempfile
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from tests.schemaless.test_optional_dependency import _BlockOptionalModules

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import PathStep
from pyxsd.pipeline import (
    ActionStatus,
    CallableTransform,
    DestinationError,
    FallbackAttempt,
    FileDestination,
    ImportedOccurrence,
    JsonSchemaValidator,
    JsonTextImporter,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    PipelineResource,
    PlanBuilder,
    PlanDefinitionError,
    RelaxNgValidator,
    ResourceBag,
    ResourceUriError,
    SchematronValidator,
    Validity,
    XmlFileSink,
    XPathSelector,
    XsdValidator,
)
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.schematron import SchematronReport, SchematronSchema
from pyxsd.schematron.errors import SchematronEvaluationError
from pyxsd.validation import ValidationReport
from pyxsd.xdm.nodes import XdmDocument

EXPECTED_XML = b'<?xml version="1.0" encoding="UTF-8"?><approved version="1"/>'


def _rerun_invoice(example, document, destination):
    return Pipeline().run(
        example["plan"], document, destinations={"rendered.xml": FileDestination(destination)}
    )


def test_coordinated_validation_keeps_three_native_reports_and_independent_views(
    run_pipeline_guide, tmp_path
):
    example = run_pipeline_guide("pipeline")["pipeline"]
    original = example["document"]
    source_xdm = example["source_xdm"]
    valid = example["result"]
    assert original.xdm is source_xdm
    assert original.xdm == source_xdm
    assert valid.original_document is original
    for action in ("xsd", "rng", "rules"):
        assert valid.actions[action].status is ActionStatus.EXECUTED
        assert len(valid.native_reports[action]) == 1
    xsd_view, rng_view = (valid.views[name][0].xdm for name in ("xsd", "rng"))
    assert xsd_view is not rng_view
    assert xsd_view is not original.tree
    assert rng_view is not original.tree
    assert valid.native_reports["rules"][0].instance is original.tree

    tree = XdmDocument.parse(
        BytesIO(b"""<invoice version="bad"><payload>{"quantity": 2}</payload></invoice>""")
    )
    invalid_doc = original.replace_xdm((tree,), action_id="invalid-invoice")
    before = invalid_doc.xdm
    invalid = _rerun_invoice(example, invalid_doc, tmp_path / "blocked.xml")
    assert invalid_doc.xdm is before
    assert invalid_doc.xdm == (tree,)
    for action, native_type, code in (
        ("xsd", ValidationReport, "xsd-invalid"),
        ("rng", ValidationReport, "relaxng-invalid"),
        ("rules", SchematronReport, "schematron-invalid"),
    ):
        record = invalid.actions[action]
        assert record.status is ActionStatus.EXECUTED
        (report,) = invalid.native_reports[action]
        assert report is record.native_reports[0]
        assert isinstance(report, native_type)
        assert {issue.code for issue in record.report.issues} == {code}


def test_named_bindings_stay_inspectable_when_invalidity_blocks_render(
    run_pipeline_guide, tmp_path, monkeypatch
):
    example = run_pipeline_guide("pipeline")["pipeline"]
    binding = example["result"].bindings["invoice-binding"]
    assert binding.validity is Validity.VALID
    assert binding.value.version == 1

    transform_call = Mock()
    monkeypatch.setattr(CallableTransform, "transform", transform_call)
    original = example["document"]
    tree = XdmDocument.parse(
        BytesIO(b"""<invoice version="bad"><payload>{"quantity": 2}</payload></invoice>""")
    )
    invalid_doc = original.replace_xdm((tree,), action_id="invalid-invoice")
    result = _rerun_invoice(example, invalid_doc, tmp_path / "blocked.xml")

    invalid_binding = result.bindings["invoice-binding"]
    assert invalid_binding.validity is Validity.INVALID
    assert invalid_binding.value is not None
    assert invalid_binding.source_action == "xsd"
    assert result.actions["invoice-binding"].status is ActionStatus.EXECUTED
    assert result.actions["xsd"].validity is Validity.INVALID
    assert example["plan"].nodes["render.gate.xsd"].action == "xsd"
    assert result.actions["render"].status is ActionStatus.BLOCKED
    assert result.actions["render"].reason.startswith("blocked by gate ")
    assert result.outputs["xml-out"].status is ActionStatus.BLOCKED
    transform_call.assert_not_called()
    assert result.native_reports.keys() >= {"xsd", "rng", "rules"}
    assert result.native_reports["xsd"][0].has_errors
    assert not (tmp_path / "blocked.xml").exists()


def test_combinators_with_real_validators_distinguish_invalidity_and_operational_failure(
    xsd, schematron, invalid_document, json_payloads, tmp_path, monkeypatch
):
    rng = RelaxNGSchema.compile(
        StringIO(
            """<element xmlns="http://relaxng.org/ns/structure/1.0" name="invoice">
              <attribute name="version"><text/></attribute>
              <oneOrMore><element name="amount"><text/></element></oneOrMore>
            </element>"""
        )
    )
    calls = []

    def render(input):
        calls.append(input.document)
        return input.document.replace_xdm(input.document.xdm, action_id="render")

    for mode, children, expected in (
        ("all", ["xsd", "rng"], Validity.INVALID),
        ("any", ["xsd", "rng"], Validity.VALID),
        ("first_valid", ["rng", "xsd"], Validity.VALID),
    ):
        builder = (
            PlanBuilder()
            .validate("xsd", using=XsdValidator(xsd), source="input")
            .validate("rng", using=RelaxNgValidator(rng), source="input")
        )
        getattr(builder, mode)("schema-valid", children=children)
        plan = builder.transform(
            "render", using=CallableTransform(render), source="input", require_valid="schema-valid"
        ).build("render")
        result = Pipeline().run(plan, invalid_document)
        assert result.actions["schema-valid"].validity is result.validity is expected
        assert result.actions["rng"].status is ActionStatus.EXECUTED
        assert result.actions["rng"].validity is Validity.VALID
        if mode == "first_valid":
            assert result.actions["xsd"].status is ActionStatus.SKIPPED
            assert tuple(node for node in result.execution_order if node in children) == ("rng",)
        else:
            assert result.actions["xsd"].status is ActionStatus.EXECUTED
            assert result.actions["xsd"].validity is Validity.INVALID
        assert result.actions["render"].status is (
            ActionStatus.BLOCKED if mode == "all" else ActionStatus.EXECUTED
        )
    assert calls == [invalid_document, invalid_document]

    fallback = (
        PlanBuilder()
        .select("pick", selector=XPathSelector.compile("/root/payload/text()"), source="input")
        .import_occurrences("parse", using=JsonTextImporter(), source="pick")
        .validate("json", using=JsonSchemaValidator(True), source="parse")
        .validate("rules", using=SchematronValidator(schematron), source="input")
        .capability_fallback(
            "fallback",
            alternatives=["json", "rules"],
            codes=["json-schema-extra"],
            capabilities=["json-schema"],
        )
        .build("fallback")
    )
    with monkeypatch.context() as missing_extra:
        blocker = _BlockOptionalModules()
        for name in tuple(sys.modules):
            if name.partition(".")[0] in blocker.blocked:
                missing_extra.delitem(sys.modules, name)
        missing_extra.setattr(sys, "meta_path", [blocker, *sys.meta_path])
        result = Pipeline().run(fallback, json_payloads)
    record = result.actions["fallback"]
    assert record.validity is Validity.VALID
    assert record.native_reports == result.native_reports["rules"]
    assert isinstance(record.native_reports[0], SchematronReport)
    assert record.attempts == (
        FallbackAttempt("json", ("json-schema-extra",)),
        FallbackAttempt("rules", ()),
    )

    primary = tmp_path / "primary.xml"
    primary.write_bytes(b'<invoice version="1"><amount>2</amount></invoice>')
    document = invalid_document.replace_xdm((XdmDocument.parse(primary),), action_id="load")
    denial = ResourcePolicyError("rule-time read denied")

    class DenyingPolicy:
        parse = Mock()

        def read(self, source, *, base, purpose):
            assert source == (tmp_path / "subordinate.xml").as_uri()
            raise denial

    rules = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern documents="'subordinate.xml'">
            <rule context="amount"><assert test="true()"/></rule>
          </pattern>
        </schema>"""
    )
    plan = (
        PlanBuilder()
        .validate("xsd", using=XsdValidator(xsd), source="input")
        .validate("rules", using=SchematronValidator(rules), source="input")
        .any("schemas", children=["xsd", "rules"])
        .build("schemas")
    )
    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline(resource_policy=DenyingPolicy()).run(plan, document)
    DenyingPolicy.parse.assert_not_called()
    failure = caught.value
    assert failure.action_id == "rules"
    assert isinstance(failure.cause, SchematronEvaluationError)
    assert failure.cause.__cause__ is denial
    partial = failure.partial_result
    assert partial.actions["xsd"].status is ActionStatus.EXECUTED
    assert partial.actions["xsd"].validity is Validity.VALID
    assert isinstance(partial.native_reports["xsd"][0], ValidationReport)
    assert partial.actions["rules"].status is ActionStatus.FAILED


def test_selected_json_occurrences_keep_xml_locations_and_pointer_slots(
    run_pipeline_guide, tmp_path, monkeypatch
):
    example = run_pipeline_guide("pipeline")["pipeline"]
    validate = JsonSchemaValidator.validate
    outcomes = []

    def record_outcome(self, input, context):
        outcome = validate(self, input, context)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(JsonSchemaValidator, "validate", record_outcome)
    document = example["document"]
    tree = XdmDocument.parse(
        BytesIO(b"""<invoice version="1">
            <payload>{"quantity": "many"}</payload><payload>{"quantity": false}</payload>
        </invoice>""")
    )
    variant = document.replace_xdm((tree,), action_id="invalid-payloads")
    result = _rerun_invoice(example, variant, tmp_path / "blocked.xml")
    select_action = example["plan"].nodes["payload-json"].source
    selected = result.actions[select_action].occurrences
    imported = result.actions["payload-json"].occurrences
    checked = result.actions["payload-schema"]
    assert checked.status is ActionStatus.EXECUTED
    assert checked.validity is Validity.INVALID
    assert len(checked.native_reports) == 2
    assert checked.views == (None, None)
    for ordinal, (source, occurrence, validated, issue, native, outcome) in enumerate(
        zip(
            selected,
            imported,
            checked.occurrences,
            checked.report.issues,
            checked.native_reports,
            outcomes,
            strict=True,
        )
    ):
        assert source.action_id == select_action == "payload"
        assert isinstance(occurrence, ImportedOccurrence)
        assert validated is occurrence is outcome.occurrence
        assert occurrence.item is source.item
        assert occurrence.origin is source.origin is variant.provenance
        assert occurrence.ordinal == source.ordinal == ordinal
        assert occurrence.node_id == source.node_id
        assert issue.location.node_id == str(source.node_id)
        assert (
            issue.location.path
            == occurrence.path
            == source.path
            == (PathStep("invoice", 1), PathStep("payload", ordinal + 1))
        )
        assert issue.location.pointer == native.issues[0].location.pointer == "/quantity"


def test_resource_bag_hashes_lazy_xml_and_scoped_file(source_document, xsd, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    origin = source_document.provenance.source
    with pytest.raises(ResourceUriError, match="dot segment"):
        PipelineResource.from_bytes("invoice/../payload.xml", b"<payload/>", origin=origin)
    payload = PipelineResource.from_bytes("invoice/payload.xml", b"<payload/>", origin=origin)
    collision = PipelineResource.from_bytes("INVOICE/PAYLOAD.xml", b"<other/>", origin=origin)
    with pytest.raises(ResourceUriError, match="collision"):
        ResourceBag((payload, collision))
    malformed = PipelineResource.from_bytes(
        "invoice/malformed.xml", b"<unclosed>", media_type="application/xml", origin=origin
    )
    bag = ResourceBag((payload, malformed))
    document = PipelineDocument(
        source_document.xdm,
        source_document.format,
        provenance=source_document.provenance,
        resources=bag,
    )
    plan = PlanBuilder().validate("xsd", using=XsdValidator(xsd), source="input").build("xsd")
    result = Pipeline().run(plan, document)
    assert result.provenance.resource_hashes == (
        ("invoice/payload.xml", payload.sha256),
        ("invoice/malformed.xml", malformed.sha256),
    )
    tree = payload.to_xdm()
    assert tree.root_element.name == "payload"
    assert payload.to_xdm() is tree
    with pytest.raises(PyXSDError, match=r"malformed\.xml: malformed XML"):
        malformed.to_xdm()

    with payload.materialize() as path:
        assert path.parent.parent.resolve() == tmp_path.resolve()
        assert path.is_file()
        assert path.read_bytes() == b"<payload/>"
    with pytest.raises(FileNotFoundError):
        path.read_bytes()
    assert not path.parent.exists()


def test_only_explicit_sinks_write_and_destination_keys_are_preflighted(
    run_pipeline_guide, tmp_path, monkeypatch, xsd, source_document
):
    example = run_pipeline_guide("pipeline")["pipeline"]
    output_dir = tmp_path / "guide-pipeline" / "out"
    (output,) = output_dir.iterdir()
    assert output.name == "invoice.xml"
    assert output.read_bytes() == EXPECTED_XML
    assert list(output_dir.parent.iterdir()) == [output_dir]
    artifact = example["result"].outputs["xml-out"]
    assert artifact.receipt.path == str(Path("out") / "invoice.xml")

    workspace = tmp_path / "preflight"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    inspection = PlanBuilder().validate("xsd", using=XsdValidator(xsd), source="input").build("xsd")
    assert Pipeline().run(inspection, source_document).validity is Validity.VALID
    assert not list(workspace.iterdir())

    adapter = Mock()
    adapter.adapter_id = "test.render"
    adapter.config_digest = None
    builder = (
        PlanBuilder()
        .transform("render", using=adapter, source="input")
        .sink("xml-out", using=XmlFileSink(), source="render", destination="rendered.xml")
    )
    with pytest.raises(DestinationError, match=r"rendered\.xml"):
        Pipeline().run(builder.build("xml-out"), source_document)
    adapter.transform.assert_not_called()
    assert not list(workspace.iterdir())

    builder.sink("other", using=XmlFileSink(), source="render", destination="rendered.xml")
    with pytest.raises(PlanDefinitionError, match=r"share destination key 'rendered\.xml'"):
        builder.build("xml-out")
    assert not list(workspace.iterdir())


def test_documentation_index_and_every_marked_example(run_pipeline_guide):
    docs = Path(__file__).resolve().parents[2] / "docs"
    toctrees = re.findall(
        r"^```\{toctree\}\n(.*?)^```$",
        (docs / "index.md").read_text(encoding="utf-8"),
        re.MULTILINE | re.DOTALL,
    )
    examples = run_pipeline_guide("pipeline", "combinators")
    assert any("pipelines" in tree.splitlines() for tree in toctrees)
    assert examples["pipeline"]["result"].outputs["xml-out"].status is ActionStatus.EXECUTED
    assert examples["combinators"]["result"].actions["render"].status is ActionStatus.EXECUTED
