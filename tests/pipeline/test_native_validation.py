import json
import re
import sys
from dataclasses import FrozenInstanceError, replace
from io import BytesIO
from xml.etree import ElementTree as ET

import pytest

from pyxsd.document import Document
from pyxsd.exceptions import PyXSDError, ValidationError
from pyxsd.locations import IssueLocation, PathStep
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    AdapterInput,
    DocumentProvenance,
    Occurrence,
    PipelineDocument,
    PlanBuilder,
    RelaxNgValidator,
    SchematronValidator,
    SourceRef,
    ValidatedXdmView,
    ValidationIssue,
    ValidationLocation,
    ValidationOutcome,
    ValidationReport,
    ValidatorAdapter,
    Validity,
    XsdValidator,
)
from pyxsd.relaxng import RelaxNGDocument, RelaxNGSchema
from pyxsd.relaxng.schema import _parse_guard
from pyxsd.resource_policy import ResourceData, ResourcePolicy, ResourcePolicyError
from pyxsd.schema import Schema
from pyxsd.schematron import model as schematron_model
from pyxsd.schematron.errors import SchematronEvaluationError
from pyxsd.xdm import as_xdm
from pyxsd.xdm import document as xdm_document
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xslt.runtime.builder import ResultBuilder, _NodeFactory

_VALIDATORS = [
    (XsdValidator, "xsd", "pyxsd.xsd", "xsd-invalid"),
    (RelaxNgValidator, "relaxng", "pyxsd.relaxng", "relaxng-invalid"),
    (SchematronValidator, "schematron", "pyxsd.schematron", "schematron-invalid"),
]
_GRAMMARS = [(XsdValidator, "xsd"), (RelaxNgValidator, "relaxng")]
_TREE_ADAPTERS = [*_GRAMMARS, (SchematronValidator, "schematron")]
_INVOICE = (PathStep("invoice", 1),)
_SECOND_AMOUNT = (*_INVOICE, PathStep("amount", 2))


def test_dtd_validator_preserves_lexical_evidence_and_candidate_scope(source_document, monkeypatch):
    from pyxsd.dtd.document import DTDDocument
    from pyxsd.dtd.errors import DTDInputError
    from pyxsd.dtd.schema import DTDSchema
    from pyxsd.pipeline import CapabilityUnavailable, DTDValidator

    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT r EMPTY><!ELEMENT p:r EMPTY>"))
    context = AdapterContext("check")
    validator = DTDValidator(schema, root="r")
    assert validator.adapter_id == "pyxsd:validate/dtd"
    with pytest.raises(TypeError):
        DTDValidator(None)
    with pytest.raises(TypeError):
        DTDValidator(schema, root=1)
    with pytest.raises(TypeError):
        DTDValidator(schema, allow_external_subset_override=1)

    def lexical(xml):
        return AdapterInput(source_document.replace_xdm(as_xdm(xml), action_id="text"))

    with pytest.raises(DTDInputError, match="root"):
        DTDValidator(schema).validate(lexical("<r/>"), context)
    xml = lexical("<r/>")
    outcome = validator.validate(xml, context)
    assert outcome.validity is Validity.VALID
    assert isinstance(outcome.native_document, DTDDocument)
    assert outcome.validated_view.checked_document is outcome.native_document
    assert outcome.validated_view.source is xml.document.provenance
    assert outcome.native_report.metadata["dtd_mode"] == "application-selected"
    assert outcome.native_report.metadata["dtd_exclusions"] == ("proper-group-pe-nesting",)
    assert not outcome.native_report.metadata["dtd_external_subset_override"]
    unbound = DTDValidator(schema, root="p:r").validate(lexical("<p:r/>"), context)
    assert unbound.validity is Validity.VALID and unbound.validated_view is None
    assert unbound.native_document is not None
    candidate = validator.validate(AdapterInput(source_document), context)
    assert candidate.validity is Validity.INVALID
    assert candidate.native_document is candidate.validated_view is None
    assert candidate.native_report.metadata["dtd_id_scope"] == "candidate"
    assert candidate.native_report.metadata["dtd_mode"] == "application-selected"

    def unavailable(self):
        raise CapabilityUnavailable("other", "unrelated failure")

    monkeypatch.setattr(DTDDocument, "to_xdm", unavailable)
    with pytest.raises(CapabilityUnavailable, match="unrelated"):
        validator.validate(xml, context)


def test_xml_validators_do_not_annotate_shared_source(xsd, relaxng, schematron, source_document):
    source = source_document.tree
    before = source.root_element.annotations
    input = AdapterInput(document=source_document)
    context = AdapterContext("validate")

    xsd_result = XsdValidator(xsd).validate(input, context)
    rng_result = RelaxNgValidator(relaxng).validate(input, context)
    sch_result = SchematronValidator(schematron).validate(input, context)

    assert source.root_element.annotations == before
    assert xsd_result.validated_view.xdm is not rng_result.validated_view.xdm
    for result, engine, document_type in (
        (xsd_result, xsd, Document),
        (rng_result, relaxng, RelaxNGDocument),
    ):
        assert type(result.native_document) is document_type
        assert result.native_report is result.native_document.report
        assert result.binding is result.native_document.root
        view = result.validated_view
        assert view.xdm is result.native_document.to_xdm()
        assert view.xdm is not source
        assert view.source is source_document.provenance
        assert view.action_id == context.action_id
        assert view.schema_pool is engine
    assert sch_result.native_report.instance is source
    assert "schematron-output" in sch_result.native_report.to_svrl()
    assert json.loads(sch_result.native_report.to_json())["valid"] is True
    assert sch_result.validated_view is None
    assert sch_result.native_document is None
    assert sch_result.binding is None
    for result in (xsd_result, rng_result, sch_result):
        assert result.validity is Validity.VALID
        assert result.occurrence is None
        assert result.report.issues == ()


@pytest.mark.parametrize(("adapter_type", "schema_name", "adapter_id", "code"), _VALIDATORS)
def test_invalid_validation_projects_native_diagnostics(
    request, adapter_type, schema_name, adapter_id, code, invalid_document
):
    source = invalid_document.tree
    before = source.root_element.annotations
    result = adapter_type(request.getfixturevalue(schema_name)).validate(
        AdapterInput(invalid_document), AdapterContext("validate")
    )

    assert result.validity is Validity.INVALID
    assert source.root_element.annotations == before
    if schema_name == "schematron":
        diagnostics = result.native_report.outcomes
        tree = source
        assert [issue.message for issue in result.report] == [
            "Positive amount required",
            "Zero amount",
        ]
    else:
        assert result.native_report is result.native_document.report
        diagnostics = tuple(result.native_report)
        tree = result.validated_view.xdm
        assert [issue.message for issue in result.report] == [diagnostics[0].message]

    node = tree.root_element.children[1]
    assert len(result.report) == len(diagnostics) > 0
    for issue, native in zip(result.report, diagnostics, strict=True):
        assert issue.code == code
        assert issue.native is native
        assert issue.location.path == _SECOND_AMOUNT
        assert issue.location.node_id == str(node.node_id)
        assert issue.location.pointer is None
        if schema_name == "schematron":
            assert issue.location.native == node.source_location()
        else:
            assert issue.location.native is native.location


@pytest.mark.parametrize(("adapter_type", "schema_name"), _GRAMMARS)
def test_native_attribute_diagnostic_resolves_to_captured_attribute(
    request, adapter_type, schema_name, document_from_xml
):
    document = document_from_xml(b'<invoice version="bad"><amount>2</amount></invoice>')
    result = adapter_type(request.getfixturevalue(schema_name)).validate(
        AdapterInput(document), AdapterContext("validate")
    )
    [issue] = result.report
    [attribute] = result.validated_view.xdm.root_element.attributes
    assert issue.location.node_id == str(attribute.node_id)
    assert issue.location.path == _INVOICE
    assert issue.location.native.attribute == "version"


def test_xsd_keeps_schema_and_unlocated_diagnostics_without_inventing_node_ids(
    xsd, source_document
):
    schema_location = IssueLocation("schema", _INVOICE)
    xsd.report.add_warning("Schema warning", code="test", phase="schema", location=schema_location)
    xsd.report.add_warning("Unlocated warning", code="test", phase="schema")

    result = XsdValidator(xsd).validate(AdapterInput(source_document), AdapterContext("validate"))
    assert result.validity is Validity.VALID
    schema_issue, unlocated = result.report
    assert schema_issue.location == ValidationLocation(path=_INVOICE, native=schema_location)
    assert unlocated.location == ValidationLocation()


def test_xsd_returns_no_binding_when_the_engine_cannot_bind_the_root(xsd, document_from_xml):
    result = XsdValidator(xsd).validate(
        AdapterInput(document_from_xml(b"<unknown/>")), AdapterContext("validate")
    )
    assert result.validity is Validity.INVALID
    assert result.binding is result.native_document.root is None
    assert result.validated_view.xdm.root_element.name == "unknown"


def test_schematron_uses_the_native_message_fallback(schematron, document_from_xml):
    document = document_from_xml(b'<invoice version="1"><amount>-1</amount></invoice>')
    result = SchematronValidator(schematron).validate(
        AdapterInput(document), AdapterContext("rules")
    )
    assert [issue.message for issue in result.report] == [
        "Positive amount required",
        ". != '-1'",
    ]


def test_schematron_successful_report_does_not_change_validity(source_document):
    from pyxsd.schematron import SchematronSchema

    schema = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern><rule context="/"><report test="true()">Reviewed</report></rule></pattern>
        </schema>"""
    )
    result = SchematronValidator(schema).validate(
        AdapterInput(source_document), AdapterContext("rules")
    )
    assert result.validity is Validity.VALID
    [issue] = result.report
    assert issue.message == "Reviewed"
    assert issue.location.path == ()
    assert issue.location.node_id == str(source_document.tree.node_id)


@pytest.mark.parametrize(
    ("flag", "advisory", "validity"),
    [
        (None, False, Validity.INVALID),
        (None, True, Validity.INVALID),
        ("fatal", False, Validity.INVALID),
        ("fatal", True, Validity.INVALID),
        ("warning fatal", False, Validity.INVALID),
        ("warning fatal", True, Validity.INVALID),
        ("warning", False, Validity.INVALID),
        ("warning", True, Validity.VALID),
        ("information", False, Validity.INVALID),
        ("information", True, Validity.VALID),
        ("warning information", False, Validity.INVALID),
        ("warning information", True, Validity.VALID),
    ],
)
def test_schematron_advisory_flags_are_opt_in(source_document, flag, advisory, validity):
    from pyxsd.schematron import SchematronSchema

    flag_attribute = f' flag="{flag}"' if flag is not None else ""
    schema = SchematronSchema.compile(
        f"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern><rule context="/">
            <assert test="false()"{flag_attribute}>Advisory or fatal</assert>
          </rule></pattern>
        </schema>""".encode()
    )
    result = SchematronValidator(schema, advisory_flags=advisory).validate(
        AdapterInput(source_document), AdapterContext("rules")
    )
    assert result.validity is validity
    # The native report keeps its strict flag-independent verdict either way.
    assert result.native_report.is_valid is False
    assert [issue.message for issue in result.report] == ["Advisory or fatal"]


def test_schematron_validator_limits_budget_is_enforced(document_from_xml):
    from pyxsd.schematron import SchematronSchema
    from pyxsd.schematron.errors import SchematronLimitError
    from pyxsd.schematron.limits import SchematronValidationLimits
    from pyxsd.xslt.runtime.frames import ExecutionLimits

    schema = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern><rule context="/">
            <assert test="xs:integer(/invoice/amount[1]) + xs:integer(/invoice/amount[2]) + xs:integer(/invoice/amount[3]) = 6">ok</assert>
          </rule></pattern>
        </schema>"""
    )
    document = document_from_xml(
        b'<invoice version="1"><amount>1</amount><amount>2</amount><amount>3</amount></invoice>'
    )
    limited = SchematronValidator(
        schema,
        limits=SchematronValidationLimits(execution=ExecutionLimits(max_steps=1)),
    )
    with pytest.raises(SchematronLimitError, match="max_steps"):
        limited.validate(AdapterInput(document), AdapterContext("rules"))

    default = SchematronValidator(schema)
    result = default.validate(AdapterInput(document), AdapterContext("rules"))
    assert result.validity is Validity.VALID
    assert limited.config_digest != default.config_digest
    with pytest.raises(TypeError, match="SchematronValidationLimits"):
        SchematronValidator(schema, limits="unlimited")
    with pytest.raises(TypeError, match=r"advisory_flags.*boolean"):
        SchematronValidator(schema, advisory_flags="yes")


def test_schematron_retains_a_finding_with_a_parentless_text_subject(source_document):
    from pyxsd.schematron import SchematronSchema

    schema = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <let name="text" as="text()">A diagnostic subject</let>
          <pattern>
            <rule context="/"><assert test="false()" subject="$text">Finding</assert></rule>
          </pattern>
        </schema>"""
    )

    result = SchematronValidator(schema).validate(
        AdapterInput(source_document), AdapterContext("rules")
    )

    assert result.validity is Validity.INVALID
    [issue] = result.report
    [native] = result.native_report.failed_assertions
    assert issue.native is native
    assert issue.message == "Finding"
    assert issue.location == ValidationLocation()
    assert native.primary_subject.kind is NodeKind.TEXT
    assert native.primary_subject.parent is None
    assert native.primary_subject.source_location() is None


@pytest.mark.parametrize(
    "kind",
    [NodeKind.COMMENT, NodeKind.PROCESSING_INSTRUCTION, NodeKind.ATTRIBUTE, NodeKind.ELEMENT, None],
)
def test_schematron_only_reconstructs_paths_for_in_tree_subjects(
    schematron, invalid_document, monkeypatch, kind
):
    tree = invalid_document.tree
    native_report = schematron.validate(tree)
    native, _ = native_report.outcomes
    in_tree = native.primary_subject
    if kind is None:
        subject = as_xdm(42)[0]
    else:
        subject = XdmNode(
            kind,
            document=tree,
            node_id=in_tree.node_id,
            source_name=tree.source_name,
            source_index=tree.source_index,
            name="detached",
        )
    foreign = replace(native, subjects=(subject,))
    native_report = replace(native_report, outcomes=(native, foreign))
    monkeypatch.setattr(type(schematron), "validate", lambda self, *args, **kwargs: native_report)
    locate = schematron_model._node_issue_location

    def locate_in_tree(node):
        assert node is in_tree, "path reconstruction received a foreign subject"
        return locate(node)

    monkeypatch.setattr(schematron_model, "_node_issue_location", locate_in_tree)
    result = SchematronValidator(schematron).validate(
        AdapterInput(invalid_document), AdapterContext("rules")
    )

    assert result.validity is Validity.INVALID
    assert result.native_report is native_report
    local_issue, foreign_issue = result.report
    assert local_issue.native is native
    assert local_issue.location.node_id == str(in_tree.node_id)
    assert local_issue.location.path == _SECOND_AMOUNT
    assert foreign_issue.native is foreign
    assert foreign_issue.location == ValidationLocation()


def test_schematron_projects_a_finding_on_the_supplied_attached_element(document_from_xml):
    from pyxsd.schematron import SchematronSchema

    source = document_from_xml(b"<envelope><invoice><amount>0</amount></invoice></envelope>")
    invoice = source.tree.root_element.children[0]
    amount = invoice.children[0]
    document = source.replace_xdm((invoice,), action_id="select")
    schema = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern>
            <rule context="invoice">
              <assert test="false()">Invoice finding</assert>
              <assert test="false()" subject="amount">Amount finding</assert>
            </rule>
          </pattern>
        </schema>"""
    )

    result = SchematronValidator(schema).validate(AdapterInput(document), AdapterContext("rules"))

    assert result.validity is Validity.INVALID
    invoice_path = (PathStep("envelope", 1), *_INVOICE)
    expected = ((invoice, invoice_path), (amount, (*invoice_path, PathStep("amount", 1))))
    for issue, native, (subject, path) in zip(
        result.report, result.native_report.failed_assertions, expected, strict=True
    ):
        assert issue.native is native
        assert native.primary_subject is subject
        assert issue.location.node_id == str(subject.node_id)
        assert issue.location.path is not None
        assert issue.location.path == path == native.primary_subject.source_location().path
        assert issue.location.native == native.primary_subject.source_location()


def test_schematron_does_not_locate_a_subject_above_the_supplied_element(
    source_document, monkeypatch
):
    from pyxsd.schematron import SchematronSchema

    invoice = source_document.tree.root_element
    document = source_document.replace_xdm((invoice.children[0],), action_id="select")
    schema = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern>
            <rule context="amount">
              <assert test="false()" subject="..">Finding on the enclosing invoice</assert>
            </rule>
          </pattern>
        </schema>"""
    )

    def unexpected_location(node):
        pytest.fail("location reconstruction received a subject outside the supplied element")

    monkeypatch.setattr(schematron_model, "_node_issue_location", unexpected_location)
    result = SchematronValidator(schema).validate(AdapterInput(document), AdapterContext("rules"))

    assert result.validity is Validity.INVALID
    [issue] = result.report
    [native] = result.native_report.failed_assertions
    assert issue.native is native
    assert native.primary_subject is invoice
    assert issue.location == ValidationLocation()


@pytest.fixture
def detached_document(source_document):
    origin = source_document.tree
    carrier = XdmDocument(
        source_name=origin.source_name,
        source_index=origin.source_index,
        document_uri=None,
        base_uri=None,
    )
    path = (PathStep("amount", 1),)
    node = XdmNode(
        NodeKind.ELEMENT,
        document=carrier,
        node_id=1,
        source_name=origin.source_name,
        source_index=origin.source_index,
        name="amount",
        path=path,
    )
    text = XdmNode(
        NodeKind.TEXT,
        document=carrier,
        node_id=2,
        source_name=origin.source_name,
        source_index=origin.source_index,
        parent=node,
        value="detached",
    )
    node._append_child(text)
    return source_document.replace_xdm((node,), action_id="detached")


def test_schematron_can_project_a_diagnostic_on_an_element_rooted_tree(
    schematron, detached_document
):
    result = SchematronValidator(schematron).validate(
        AdapterInput(detached_document), AdapterContext("rules")
    )
    assert result.validity is Validity.INVALID
    issue, text_issue = result.report
    path = (PathStep("amount", 1),)
    assert issue.message == "Positive amount required"
    assert issue.native.primary_subject is detached_document.tree
    assert issue.location.node_id == "1"
    assert issue.location.path == path
    assert text_issue.message == "Text finding"
    assert text_issue.location.node_id == "2"
    assert text_issue.location.path == (*path, PathStep("#text", 1))


@pytest.mark.parametrize("serialization", ["svrl", "json"])
def test_schematron_serializes_findings_on_an_element_rooted_tree(
    schematron, detached_document, serialization
):
    result = SchematronValidator(schematron).validate(
        AdapterInput(detached_document), AdapterContext("rules")
    )
    expected = ["/amount[1]", "/amount[1]/text()[1]"]
    if serialization == "svrl":
        svrl = ET.fromstring(result.native_report.to_svrl())
        assert [node.attrib["location"] for node in svrl.findall(".//{*}failed-assert")] == expected
    else:
        payload = json.loads(result.native_report.to_json())
        assert payload["document"]["path"] == "/amount[1]"
        assert [outcome["subjects"][0]["path"] for outcome in payload["outcomes"]] == expected


def test_schematron_omits_source_node_id_for_a_subordinate_finding(tmp_path, source_document):
    from pyxsd.schematron import SchematronSchema

    primary = tmp_path / "primary.xml"
    subordinate = tmp_path / "subordinate.xml"
    primary.write_text("<invoice><amount>primary</amount></invoice>", encoding="utf-8")
    subordinate.write_text("<invoice><amount>subordinate</amount></invoice>", encoding="utf-8")
    tree = XdmDocument.parse(primary)
    document = source_document.replace_xdm((tree,), action_id="load")
    schema = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern documents="'subordinate.xml'">
            <rule context="amount"><assert test="false()"><value-of select="."/></assert></rule>
          </pattern>
        </schema>"""
    )

    result = SchematronValidator(schema).validate(AdapterInput(document), AdapterContext("rules"))

    same_tree, other_tree = result.report
    assert same_tree.message == "primary"
    assert other_tree.message == "subordinate"
    assert same_tree.location.node_id == str(tree.root_element.children[0].node_id)
    assert other_tree.native.primary_subject.node_id == int(same_tree.location.node_id)
    assert other_tree.location == ValidationLocation()
    assert other_tree.native is result.native_report.outcomes[1]
    assert other_tree.native.primary_subject.source_location().path == (
        *_INVOICE,
        PathStep("amount", 1),
    )
    assert other_tree.native.document_uri == subordinate.resolve().as_uri()


class _MemoryPolicy:
    """Admit subordinate reads from memory, or deny every read."""

    def __init__(self, content: bytes | None) -> None:
        self.content = content
        self.reads: list[tuple[str, str | None, str]] = []
        self.parsed: list[ResourceData] = []
        self.failure: ResourcePolicyError | None = None

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        if self.content is None:
            self.failure = ResourcePolicyError(f"denied {source}")
            raise self.failure
        return ResourceData(source, self.content)

    def parse(self, data: ResourceData, context: object) -> ET.Element:
        self.parsed.append(data)
        return ET.fromstring(data.content)


def _subordinate_schema():
    from pyxsd.schematron import SchematronSchema

    return SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern documents="'subordinate.xml'">
            <rule context="amount"><assert test="false()"><value-of select="."/></assert></rule>
          </pattern>
        </schema>"""
    )


def _subordinate_input(tmp_path, source_document):
    primary = tmp_path / "primary.xml"
    subordinate = tmp_path / "subordinate.xml"
    primary.write_text("<invoice><amount>primary</amount></invoice>", encoding="utf-8")
    subordinate.write_text("<invoice><amount>from-disk</amount></invoice>", encoding="utf-8")
    tree = XdmDocument.parse(primary)
    return source_document.replace_xdm((tree,), action_id="load")


def test_schematron_consults_the_context_policy_for_a_rule_time_read(tmp_path, source_document):
    document = _subordinate_input(tmp_path, source_document)
    policy = _MemoryPolicy(None)

    with pytest.raises(SchematronEvaluationError, match="denied") as caught:
        SchematronValidator(_subordinate_schema()).validate(
            AdapterInput(document),
            AdapterContext("rules", resource_policy=policy),
        )

    assert policy.reads
    assert "subordinate.xml" in policy.reads[0][0]
    assert policy.failure is not None
    assert caught.value.__cause__ is policy.failure
    assert not isinstance(caught.value, AdapterExecutionError)


def test_schematron_uses_bytes_supplied_by_an_admitting_policy(tmp_path, source_document):
    document = _subordinate_input(tmp_path, source_document)
    content = b"<invoice><amount>from-memory</amount></invoice>"
    policy = _MemoryPolicy(content)

    result = SchematronValidator(_subordinate_schema()).validate(
        AdapterInput(document),
        AdapterContext("rules", resource_policy=policy),
    )

    assert policy.reads
    assert [issue.message for issue in result.report] == ["primary", "from-memory"]
    assert result.validity is Validity.INVALID


@pytest.mark.parametrize(("adapter_type", "schema_name", "adapter_id", "code"), _VALIDATORS)
def test_occurrence_is_retained_but_does_not_narrow_validation(
    request, adapter_type, schema_name, adapter_id, code, invalid_document
):
    item = invalid_document.tree.root_element.children[0]
    occurrence = Occurrence(
        item,
        "select",
        invalid_document.provenance,
        0,
        item.node_id,
        (*_INVOICE, PathStep("amount", 1)),
    )
    result = adapter_type(request.getfixturevalue(schema_name)).validate(
        AdapterInput(invalid_document, occurrence=occurrence), AdapterContext("validate")
    )
    assert result.validity is Validity.INVALID
    assert result.occurrence is occurrence
    assert result.occurrence.origin is invalid_document.provenance


@pytest.mark.parametrize(("adapter_type", "schema_name", "adapter_id", "code"), _VALIDATORS)
def test_native_validation_accepts_an_element_snapshot(
    request, adapter_type, schema_name, adapter_id, code, source_document
):
    element = source_document.tree.root_element
    document = source_document.replace_xdm((element,), action_id="element")
    result = adapter_type(request.getfixturevalue(schema_name)).validate(
        AdapterInput(document), AdapterContext("validate")
    )
    assert result.validity is Validity.VALID
    if schema_name == "schematron":
        assert result.native_report.instance is element
    else:
        assert result.validated_view.source is document.provenance


@pytest.mark.parametrize(("adapter_type", "schema_name", "adapter_id", "code"), _VALIDATORS)
@pytest.mark.parametrize("shape", ["map", "atomic", "empty", "multiple", "text", "bare-document"])
def test_wrong_xdm_shape_is_an_operational_failure(
    request, adapter_type, schema_name, adapter_id, code, source_document, shape
):
    tree = source_document.tree
    root = tree.root_element
    bare_document = XdmNode(
        NodeKind.DOCUMENT,
        document=tree,
        node_id=tree.node_id,
        source_name=tree.source_name,
        source_index=tree.source_index,
    )
    items = {
        "map": as_xdm({}),
        "atomic": as_xdm(4),
        "empty": (),
        "multiple": (root, root),
        "text": (root.children[0].children[0],),
        "bare-document": (bare_document,),
    }[shape]
    document = source_document.replace_xdm(items, action_id="wrong-shape")

    with pytest.raises(AdapterExecutionError) as caught:
        adapter_type(request.getfixturevalue(schema_name)).validate(
            AdapterInput(document), AdapterContext("validate")
        )
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == adapter_id
    assert isinstance(caught.value.__cause__, TypeError)


@pytest.mark.parametrize(("adapter_type", "schema_name"), _TREE_ADAPTERS)
@pytest.mark.parametrize("element_count", [0, 2])
def test_validator_rejects_constructed_document_with_wrong_element_count(
    request, adapter_type, schema_name, element_count, source_document
):
    builder = ResultBuilder(_NodeFactory())
    if element_count == 2:
        builder.element("invoice", attributes=(("version", "1"),))
        builder.element("amount")
        builder.text("2")
        builder.end_element()
        builder.end_element()
        builder.element("extra")
        builder.end_element()
    tree = builder.to_tree()
    document = source_document.replace_xdm((tree,), action_id="construct")
    adapter = adapter_type(request.getfixturevalue(schema_name))

    with pytest.raises(AdapterExecutionError, match=rf"\b{element_count}\b") as caught:
        adapter.validate(AdapterInput(document), AdapterContext("validate"))
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == adapter.adapter_id


@pytest.mark.parametrize(("adapter_type", "schema_name"), _GRAMMARS)
def test_conversion_error_keeps_its_cause(
    request, adapter_type, schema_name, source_document, monkeypatch
):
    cause = ValueError("malformed converted tree")

    def fail_conversion(*args, **kwargs):
        raise cause

    monkeypatch.setattr(xdm_document, "element_from_xdm", fail_conversion)
    adapter = adapter_type(request.getfixturevalue(schema_name))
    with pytest.raises(AdapterExecutionError) as caught:
        adapter.validate(AdapterInput(source_document), AdapterContext("validate"))
    assert caught.value.reason == "conversion"
    assert caught.value.adapter_id == adapter.adapter_id
    assert caught.value.__cause__ is cause


@pytest.mark.parametrize(("adapter_type", "schema_name"), _GRAMMARS)
def test_validator_propagates_a_schema_failure_unchanged(
    request, adapter_type, schema_name, source_document, monkeypatch
):
    cause = PyXSDError("engine operation failed")
    schema = request.getfixturevalue(schema_name)

    def fail_binding(self, element, *, capture):
        assert capture is True
        raise cause

    monkeypatch.setattr(type(schema), "_bind_result_tree", fail_binding)
    with pytest.raises(PyXSDError) as caught:
        adapter_type(schema).validate(AdapterInput(source_document), AdapterContext("validate"))
    assert caught.value is cause


@pytest.mark.parametrize(
    ("adapter_type", "schema_type", "grammar", "code"),
    [
        pytest.param(
            XsdValidator,
            Schema,
            b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
              <xs:element name="invoice" type="xs:string"/>
              <xs:element name="invoice" type="xs:string"/>
            </xs:schema>""",
            "declaration-duplicate",
            id="xsd",
        ),
        pytest.param(
            RelaxNgValidator,
            RelaxNGSchema,
            b"""<grammar xmlns="http://relaxng.org/ns/structure/1.0">
              <start><ref name="missing"/></start>
            </grammar>""",
            "relaxng-undefined-reference",
            id="relaxng",
        ),
    ],
)
def test_validator_raises_an_invalid_schema_before_instance_work(
    adapter_type, schema_type, grammar, code, source_document, monkeypatch
):
    schema = schema_type.compile(BytesIO(grammar))
    require_valid = schema_type.require_valid
    native_errors = []
    conversions = []

    def record_native_failure(self):
        try:
            require_valid(self)
        except ValidationError as error:
            native_errors.append(error)
            raise

    def record_conversion(*args, **kwargs):
        conversions.append(args)
        pytest.fail("converted an instance before checking schema validity")

    monkeypatch.setattr(schema_type, "require_valid", record_native_failure)
    monkeypatch.setattr(xdm_document, "element_from_xdm", record_conversion)
    with pytest.raises(ValidationError, match="the schema is not valid") as caught:
        adapter_type(schema).validate(AdapterInput(source_document), AdapterContext("validate"))

    [native_error] = native_errors
    assert caught.value is native_error
    assert caught.value.report is schema.report
    assert [issue.code for issue in caught.value.report] == [code]
    assert conversions == []


@pytest.mark.parametrize(
    ("adapter_type", "schema_type", "grammar"),
    [
        pytest.param(
            XsdValidator,
            Schema,
            b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
              <xs:element name="invoice" type="xs:string"/>
              <xs:element name="invoice" type="xs:string"/>
            </xs:schema>""",
            id="xsd",
        ),
        pytest.param(
            RelaxNgValidator,
            RelaxNGSchema,
            b"""<grammar xmlns="http://relaxng.org/ns/structure/1.0">
              <start><ref name="missing"/></start>
            </grammar>""",
            id="relaxng",
        ),
    ],
)
def test_shape_is_rejected_before_schema_validity(
    adapter_type, schema_type, grammar, source_document, monkeypatch
):
    schema = schema_type.compile(BytesIO(grammar))

    def unexpected(self):
        pytest.fail("checked schema validity before the instance shape")

    monkeypatch.setattr(schema_type, "require_valid", unexpected)
    tree = ResultBuilder(_NodeFactory()).to_tree()
    document = source_document.replace_xdm((tree,), action_id="construct")

    with pytest.raises(AdapterExecutionError, match=r"\b0\b") as caught:
        adapter_type(schema).validate(AdapterInput(document), AdapterContext("validate"))
    assert caught.value.reason == "shape"


def test_relaxng_validator_propagates_the_real_parse_guard(relaxng, source_document):
    guard = _parse_guard(relaxng)
    assert guard.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError, match="concurrently or reentrantly"):
            RelaxNgValidator(relaxng).validate(
                AdapterInput(source_document), AdapterContext("validate")
            )
    finally:
        guard.release()


@pytest.mark.parametrize(("adapter_type", "schema_name", "adapter_id", "code"), _VALIDATORS)
def test_validator_requires_a_compiled_schema(adapter_type, schema_name, adapter_id, code):
    with pytest.raises(TypeError, match="schema"):
        adapter_type(None)


class _DerivedInput(AdapterInput):
    pass


class _DerivedContext(AdapterContext):
    pass


@pytest.mark.parametrize(("adapter_type", "schema_name", "adapter_id", "code"), _VALIDATORS)
def test_validate_requires_exact_call_values(
    request, adapter_type, schema_name, adapter_id, code, source_document
):
    adapter = adapter_type(request.getfixturevalue(schema_name))
    with pytest.raises(TypeError, match="input"):
        adapter.validate(_DerivedInput(source_document), None)
    with pytest.raises(TypeError, match="context"):
        adapter.validate(AdapterInput(source_document), _DerivedContext("validate"))


def test_validator_identity_and_structural_protocols(xsd, relaxng, schematron):
    for adapter, expected_id in [
        (XsdValidator(xsd), "pyxsd.xsd"),
        (RelaxNgValidator(relaxng), "pyxsd.relaxng"),
        (SchematronValidator(schematron), "pyxsd.schematron"),
    ]:
        assert isinstance(adapter, ValidatorAdapter)
        assert adapter.adapter_id == expected_id
        assert type(adapter.adapter_id) is str
        assert adapter.config_digest is None
        with pytest.raises(FrozenInstanceError):
            adapter.schema = None
    assert not isinstance(object(), ValidatorAdapter)

    validator = XsdValidator(xsd)
    configured = PlanBuilder().validate("v", using=validator, source="input").build("v")
    assert configured.nodes["v"].adapter is validator
    assert configured.identity == "a7b4e2f9cbe9f2ee8097481ddcdeb85a19d8b01c135eba864e79cde9f504e1c4"


def test_schematron_options_reach_the_engine_and_have_canonical_identity(
    schematron, source_document
):
    first = SchematronValidator(schematron, phase="review", parameters=None)
    second = SchematronValidator(schematron, parameters=None, phase="review")
    different = SchematronValidator(schematron, parameters=None, phase="#ALL")
    assert re.fullmatch(r"[a-f0-9]{64}", first.config_digest)
    assert first.config_digest == second.config_digest
    assert first.config_digest != different.config_digest
    result = first.validate(AdapterInput(source_document), AdapterContext("validate"))
    assert result.native_report.resolved_phase == "review"


def test_schematron_accepts_supported_immutable_option_values(schematron):
    options = (None, False, 4, 1.5, _Text("review"))
    first = SchematronValidator(schematron, **{_Text("options"): options})
    second = SchematronValidator(schematron, options=(None, False, 4, 1.5, "review"))
    assert first.config_digest == second.config_digest


def test_schematron_option_identity_is_independent_of_the_integer_string_limit(schematron):
    large = 1 << 20_000
    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(0)
        first = SchematronValidator(schematron, extra=(large,))
        sys.set_int_max_str_digits(640)
        again = SchematronValidator(schematron, extra=(large,))
        text = SchematronValidator(schematron, extra=(hex(large),))
    finally:
        sys.set_int_max_str_digits(previous_limit)
    assert again.config_digest == first.config_digest
    assert text.config_digest != first.config_digest


@pytest.mark.parametrize("value", [[], {}, object(), (object(),), ((1,),)])
def test_schematron_rejects_unsupported_option_values(schematron, value):
    with pytest.raises(TypeError, match="unsupported"):
        SchematronValidator(schematron, unsupported=value)


@pytest.mark.parametrize("value", [None, object()])
def test_schematron_rejects_a_resource_policy_option(schematron, value):
    with pytest.raises(TypeError, match="resource_policy"):
        SchematronValidator(schematron, resource_policy=value)


class _Text(str):
    def __str__(self):
        return "display spelling"


class _Number(int):
    pass


class _Policy(ResourcePolicy):
    __hash__ = None

    def read(self, *args, **kwargs):
        raise AssertionError("policy read was invoked")

    def parse(self, *args, **kwargs):
        raise AssertionError("policy parse was invoked")


class _MissingRead:
    parse = _Policy.parse


class _UncallableParse:
    read = _Policy.read
    parse = 0


class _DerivedProvenance(DocumentProvenance):
    pass


class _DerivedDocument(PipelineDocument):
    pass


class _DerivedOccurrence(Occurrence):
    pass


class _DerivedView(ValidatedXdmView):
    pass


class _DerivedLocation(ValidationLocation):
    pass


class _DerivedIssue(ValidationIssue):
    pass


class _DerivedReport(ValidationReport):
    pass


def test_adapter_context_stores_policy_and_canonical_read_only_budgets(memory_provenance):
    policy = _Policy()
    provenance = memory_provenance()
    budgets = {"time": 2, _Text("steps"): 0}
    context = AdapterContext(
        _Text("check"), resource_policy=policy, budgets=budgets, provenance=provenance
    )
    reordered = AdapterContext(
        "check", resource_policy=policy, budgets={"steps": 0, "time": 2}, provenance=provenance
    )
    budgets["time"] = 10
    assert type(context.action_id) is str
    assert context.action_id == "check"
    assert context.resource_policy is policy
    assert context.provenance is provenance
    assert list(context.budgets.items()) == [("steps", 0), ("time", 2)]
    assert all(type(key) is str for key in context.budgets)
    assert context == reordered
    assert hash(context) == hash(reordered)
    with pytest.raises(TypeError):
        context.budgets["steps"] = 4


@pytest.mark.parametrize(
    ("policy", "member"),
    [(_MissingRead(), "read"), (_UncallableParse(), "parse"), ("policy", "read")],
)
def test_adapter_context_rejects_invalid_policies_before_budgets(policy, member):
    with pytest.raises(TypeError, match=rf"resource_policy.*{member}"):
        AdapterContext("check", resource_policy=policy, budgets=object())


@pytest.mark.parametrize(
    ("args", "kwargs", "error", "match"),
    [
        ((None,), {"resource_policy": object()}, TypeError, "action_id"),
        (("",), {}, ValueError, "action_id"),
        (("check",), {"budgets": [("steps", 0)]}, TypeError, "budgets"),
        (("check",), {"budgets": {4: 1}}, TypeError, "budget"),
        (("check",), {"budgets": {"": 1}}, ValueError, "budget"),
        (("check",), {"budgets": {"steps": True}}, TypeError, "budget"),
        (("check",), {"budgets": {"steps": _Number(1)}}, TypeError, "budget"),
        (("check",), {"budgets": {"steps": -1}}, ValueError, "budget"),
        (
            ("check",),
            {"provenance": _DerivedProvenance(SourceRef("memory"))},
            TypeError,
            "provenance",
        ),
    ],
)
def test_adapter_context_rejects_invalid_fields(args, kwargs, error, match):
    with pytest.raises(error, match=match):
        AdapterContext(*args, **kwargs)


def test_adapter_input_and_outcome_retain_exact_objects(source_document):
    tree = source_document.tree
    view = ValidatedXdmView("validate", tree, source_document.provenance)
    occurrence = Occurrence(tree, "select", source_document.provenance, 0, tree.node_id, None)
    input = AdapterInput(source_document, occurrence=occurrence, view=view)
    assert input.document is source_document
    assert input.occurrence is occurrence
    assert input.view is view
    report = ValidationReport()
    native_report, native_document, binding = object(), object(), object()
    outcome = ValidationOutcome(
        Validity.VALID,
        report,
        native_report=native_report,
        native_document=native_document,
        validated_view=view,
        binding=binding,
        occurrence=occurrence,
    )
    assert outcome.report is report
    assert outcome.native_report is native_report
    assert outcome.native_document is native_document
    assert outcome.validated_view is view
    assert outcome.binding is binding
    assert outcome.occurrence is occurrence


def test_adapter_input_rejects_derived_pipeline_values(source_document):
    tree = source_document.tree
    provenance = source_document.provenance
    document = _DerivedDocument((tree,), source_document.format, provenance=provenance)
    occurrence = _DerivedOccurrence(tree, "select", provenance, 0, tree.node_id, None)
    view = _DerivedView("validate", tree, provenance)
    with pytest.raises(TypeError, match="document"):
        AdapterInput(document, occurrence=occurrence, view=view)
    with pytest.raises(TypeError, match="occurrence"):
        AdapterInput(source_document, occurrence=occurrence, view=view)
    with pytest.raises(TypeError, match="view"):
        AdapterInput(source_document, view=view)


def test_validation_location_issue_and_report_keep_plain_strings_and_native_evidence():
    native_location, native_issue = object(), object()
    location = ValidationLocation(_Text("4"), _INVOICE, _Text("/a~0b/~1"), native=native_location)
    issue = ValidationIssue(_Text("invalid"), _Text(""), location=location, native=native_issue)
    for actual, expected in [
        (location.node_id, "4"),
        (location.pointer, "/a~0b/~1"),
        (issue.code, "invalid"),
        (issue.message, ""),
    ]:
        assert type(actual) is str
        assert actual == expected
    assert location.path == _INVOICE
    assert location.native is native_location
    assert issue.location is location
    assert issue.native is native_issue
    assert ValidationLocation(pointer="").pointer == ""
    values = [issue, ValidationIssue("next", "message", location=ValidationLocation())]
    report = ValidationReport(values)
    values.clear()
    assert len(report) == 2
    assert tuple(report) == report.issues
    assert report.issues[0] is issue
    assert report.issues[1].code == "next"


@pytest.mark.parametrize(
    ("fields", "error", "match"),
    [
        ({"node_id": 1, "path": "/invoice"}, TypeError, "node_id"),
        ({"node_id": ""}, ValueError, "node_id"),
        ({"path": "/invoice"}, TypeError, "path"),
        ({"path": ("invoice",)}, TypeError, "path"),
        ({"pointer": 1}, TypeError, "pointer"),
        ({"pointer": "bad"}, ValueError, "pointer"),
        ({"pointer": "/bad~2"}, ValueError, "pointer"),
    ],
)
def test_validation_location_rejects_invalid_fields(fields, error, match):
    with pytest.raises(error, match=match):
        ValidationLocation(**fields)


@pytest.mark.parametrize(
    ("code", "message", "location", "error", "match"),
    [
        (4, None, None, TypeError, "code"),
        ("", "", None, ValueError, "code"),
        ("invalid", 4, None, TypeError, "message"),
        ("invalid", "", _DerivedLocation(), TypeError, "location"),
    ],
)
def test_validation_issue_requires_valid_code_message_and_location(
    code, message, location, error, match
):
    with pytest.raises(error, match=match):
        ValidationIssue(code, message, location=location)


def test_validation_report_requires_exact_issues():
    with pytest.raises(TypeError, match="issues"):
        ValidationReport((_DerivedIssue("invalid", "", location=ValidationLocation()),))


@pytest.mark.parametrize(
    ("validity", "error"), [("valid", TypeError), (Validity.NOT_EVALUATED, ValueError)]
)
def test_validation_outcome_only_accepts_evaluated_validity(validity, error):
    with pytest.raises(error, match="validity"):
        ValidationOutcome(validity, None)


def test_validation_outcome_rejects_derived_pipeline_values(source_document):
    tree = source_document.tree
    provenance = source_document.provenance
    view = _DerivedView("validate", tree, provenance)
    occurrence = _DerivedOccurrence(tree, "select", provenance, 0, tree.node_id, None)
    with pytest.raises(TypeError, match="report"):
        ValidationOutcome(Validity.INVALID, _DerivedReport(), validated_view=view)
    with pytest.raises(TypeError, match="validated_view"):
        ValidationOutcome(Validity.INVALID, ValidationReport(), validated_view=view)
    with pytest.raises(TypeError, match="occurrence"):
        ValidationOutcome(Validity.INVALID, ValidationReport(), occurrence=occurrence)


@pytest.mark.parametrize("reason", ["shape", "conversion", "view"])
def test_adapter_execution_error_keeps_plain_identity_and_reason(reason):
    error = AdapterExecutionError("failed", adapter_id=_Text("example"), reason=_Text(reason))
    assert isinstance(error, PyXSDError)
    assert str(error) == "failed"
    assert type(error.adapter_id) is str
    assert error.adapter_id == "example"
    assert type(error.reason) is str
    assert error.reason == reason


@pytest.mark.parametrize(
    ("adapter_id", "reason", "error", "match"),
    [
        (None, object(), TypeError, "adapter_id"),
        ("", "shape", ValueError, "adapter_id"),
        ("test", "other", ValueError, "reason"),
        ("test", object(), ValueError, "reason"),
    ],
)
def test_adapter_execution_error_rejects_invalid_fields(adapter_id, reason, error, match):
    with pytest.raises(error, match=match):
        AdapterExecutionError("failed", adapter_id=adapter_id, reason=reason)
