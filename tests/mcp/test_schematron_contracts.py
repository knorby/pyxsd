"""Strict Schematron request and internal result contracts."""

import json

import pytest

pytest.importorskip("pydantic")

from pydantic import ValidationError

BASE = {
    "workspace_id": "workspace",
    "schema": {"path": "rules.sch"},
    "document": {"path": "document.xml"},
}
BATCH = {
    "workspace_id": "workspace",
    "schema": {"path": "rules.sch"},
    "documents": [{"path": "document.xml"}],
}


def _single(**changes):
    from pyxsd.mcp.contracts import SchematronValidateRequest

    return SchematronValidateRequest.model_validate_json(json.dumps({**BASE, **changes}))


def _batch(**changes):
    from pyxsd.mcp.contracts import SchematronValidateDocumentsRequest

    return SchematronValidateDocumentsRequest.model_validate_json(json.dumps({**BATCH, **changes}))


def _artifact(kind="svrl"):
    from pyxsd.mcp.contracts import ArtifactRef

    return ArtifactRef(
        id="a" * 32,
        path="artifacts/report",
        media_type="application/xml",
        size=1,
        digest="0" * 64,
        created_at=0.0,
        kind=kind,
    )


def _outcome(valid=False):
    from pyxsd.mcp.schematron import (
        SchematronCounts,
        SchematronFinding,
        SchematronValidationOutcome,
    )

    findings = (
        ()
        if valid
        else (
            SchematronFinding(
                kind="failed_assert",
                test="count > 0",
                message="count is not positive",
                context="/order",
            ),
        )
    )
    return SchematronValidationOutcome(
        valid=valid,
        phase="#ANY",
        resolved_phase="default",
        counts=SchematronCounts(
            outcomes=len(findings),
            failed_assertions=len(findings),
            successful_reports=0,
        ),
        findings=findings,
    )


def _report(projection="svrl"):
    from pyxsd.mcp.schematron import SchematronReportProjection

    return SchematronReportProjection(
        projection=projection,
        svrl=_artifact(),
        native_json=_artifact("native-json") if projection == "native-json" else None,
        data={"valid": False} if projection == "native-json" else None,
    )


def test_schematron_request_defaults_and_is_frozen():
    from pyxsd.mcp.contracts import FileRef

    request = _single()
    assert request.workspace_id == "workspace"
    assert request.schema == FileRef(path="rules.sch")
    assert request.document == FileRef(path="document.xml")
    assert request.resources == ()
    assert request.phase is None
    assert request.parameters == {}
    assert request.projection == "native-json"
    with pytest.raises(ValidationError, match="frozen_instance"):
        request.phase = "default"


@pytest.mark.parametrize("field", ["workspace_id", "schema", "document"])
@pytest.mark.parametrize("value", [None, "missing"])
def test_schematron_request_requires_every_input(field, value):
    payload = dict(BASE)
    if value == "missing":
        del payload[field]
    else:
        payload[field] = None
    from pyxsd.mcp.contracts import SchematronValidateRequest

    with pytest.raises(ValidationError):
        SchematronValidateRequest.model_validate(payload)


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_ref": {"source": {"path": "rules.sch"}}},
        {"stylesheet_parameters": {}},
        {"format": "schematron"},
        {"xquery": "docs/rules.xq"},
        {"qt4": True},
        {"embedded": "<schema/>"},
        {"nvdl": {"path": "rules.nvdl"}},
        {"query_binding": "xslt"},
        {"schema_hints": [{"path": "hint.xsd"}]},
        {"allow_network": True},
    ],
)
def test_schematron_request_rejects_unknown_or_unsupported_feature_fields(changes):
    from pyxsd.mcp.contracts import SchematronValidateRequest

    with pytest.raises(ValidationError, match="extra_forbidden"):
        SchematronValidateRequest.model_validate_json(json.dumps({**BASE, **changes}))


@pytest.mark.parametrize(
    "changes",
    [
        {"schema": {"path": ""}},
        {"schema": {"path": 1}},
        {"schema": {}},
        {"document": {"path": ""}},
        {"document": {"path": ["document.xml"]}},
        {"resources": [{"path": ""}]},
        {"resources": "rules.sch"},
        {"phase": 1},
        {"parameters": []},
        {"projection": "json"},
    ],
)
def test_schematron_request_rejects_invalid_values_without_coercion(changes):
    from pyxsd.mcp.contracts import SchematronValidateRequest

    with pytest.raises(ValidationError):
        SchematronValidateRequest.model_validate_json(json.dumps({**BASE, **changes}))


@pytest.mark.parametrize(
    "changes",
    [
        {"resources": [{"path": "shared.sch"}, {"path": "shared.sch"}]},
        {"resources": [{"path": "rules.sch"}]},
        {"resources": [{"path": "document.xml"}]},
    ],
)
def test_schematron_request_rejects_duplicate_inputs(changes):
    from pyxsd.mcp.contracts import SchematronValidateRequest

    with pytest.raises(ValidationError, match="collide"):
        SchematronValidateRequest.model_validate_json(json.dumps({**BASE, **changes}))


@pytest.mark.parametrize("projection", ["native-json", "svrl"])
def test_schematron_projection_accepts_both_exact_choices(projection):
    request = _single(projection=projection)
    assert request.projection == projection


def test_schematron_phase_preserves_any_selector():
    request = _single(phase="#ANY")
    assert request.phase == "#ANY"
    decoded = json.loads(request.model_dump_json())
    assert decoded["phase"] == "#ANY"
    assert decoded["projection"] == "native-json"


def test_schematron_parameters_keep_native_json_types_without_string_coercion():
    values = {
        "text": "value",
        "integer": 7,
        "number": 1.5,
        "boolean": True,
        "false": False,
        "array": [1, "two", False, 3.5, [4]],
    }
    request = _single(parameters=values)
    assert request.parameters == values
    assert type(request.parameters["integer"]) is int
    assert type(request.parameters["number"]) is float
    assert type(request.parameters["boolean"]) is bool
    assert request.parameters["array"][0] == 1


def test_schematron_parameters_reject_nonfinite_values_under_shared_rules():
    from pyxsd.mcp.contracts import SchematronValidateRequest

    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError, match="finite_number"):
            SchematronValidateRequest.model_validate({**BASE, "parameters": {"name": value}})


def test_schematron_parameter_precheck_accepts_supported_values():
    from pyxsd.mcp.schematron import ensure_supported_parameters

    assert (
        ensure_supported_parameters(
            {
                "text": "value",
                "integer": 1,
                "number": 1.5,
                "boolean": False,
                "array": [1, "two", 3.5, False, [4, [5]]],
            }
        )
        is None
    )
    assert ensure_supported_parameters({}) is None


@pytest.mark.parametrize(
    "value,reason",
    [
        ({"nested": 1}, "object"),
        (None, "null"),
        ([1, {"nested": 2}], "object"),
        ([1, [None]], "null"),
    ],
)
def test_schematron_parameter_precheck_rejects_unsupported_values_as_typed_faults(value, reason):
    from pyxsd.mcp.errors import ToolError
    from pyxsd.mcp.schematron import ensure_supported_parameters

    with pytest.raises(ToolError) as error:
        ensure_supported_parameters({"name": value})
    fault = error.value.fault
    assert fault.code == "invalid_argument"
    assert fault.retryable is False
    assert fault.details == {"name": "name", "reason": reason}
    assert "name" in fault.message


def test_schematron_parameter_values_are_not_coerced_before_the_service_check():
    from pyxsd.mcp.errors import ToolError
    from pyxsd.mcp.schematron import ensure_supported_parameters

    request = _single(parameters={"object": {"nested": 1}, "null": None, "array": [1, None]})
    assert request.parameters["object"] == {"nested": 1}
    assert isinstance(request.parameters["object"], dict)
    assert request.parameters["null"] is None
    assert request.parameters["array"] == [1, None]
    with pytest.raises(ToolError):
        ensure_supported_parameters(request.parameters)


def test_schematron_requests_are_separate_from_validate_document():
    from pyxsd.mcp.contracts import (
        SchematronValidateDocumentsRequest,
        SchematronValidateRequest,
        ValidateDocumentRequest,
    )

    assert "schema" not in ValidateDocumentRequest.model_fields
    assert "schema_ref" in ValidateDocumentRequest.model_fields
    assert "schema" in SchematronValidateRequest.model_fields
    assert "schema_ref" not in SchematronValidateRequest.model_fields
    assert "projection" not in ValidateDocumentRequest.model_fields
    assert "documents" not in SchematronValidateRequest.model_fields
    assert "document" not in SchematronValidateDocumentsRequest.model_fields
    validated = ValidateDocumentRequest.model_validate_json(
        json.dumps(
            {
                "workspace_id": "workspace",
                "document": {"path": "document.xml"},
                "schema_ref": {"source": {"path": "schema.xsd"}},
            }
        )
    )
    assert validated.schema_ref is not None
    with pytest.raises(ValidationError, match="extra_forbidden"):
        SchematronValidateRequest.model_validate_json(
            json.dumps(
                {
                    **BASE,
                    "schema_ref": {"source": {"path": "rules.sch"}},
                }
            )
        )


@pytest.mark.parametrize("format", ["schematron", "xquery", "qt4", "nvdl", "xslt"])
def test_schema_ref_format_remains_xsd_or_relax_ng(format):
    from pyxsd.mcp.contracts import SchemaRef

    with pytest.raises(ValidationError, match="literal_error"):
        SchemaRef.model_validate_json(
            json.dumps({"source": {"path": "rules.sch"}, "format": format})
        )
    assert SchemaRef.model_fields["format"].annotation is not None


def test_batch_request_requires_documents_and_shares_single_semantics():
    from pyxsd.mcp.contracts import FileRef, SchematronValidateDocumentsRequest

    batch = _batch(
        documents=[{"path": "one.xml"}, {"path": "two.xml"}],
        resources=[{"path": "shared.sch"}],
        phase="#ANY",
        parameters={"limit": 2},
        projection="svrl",
    )
    assert batch.workspace_id == "workspace"
    assert batch.schema == FileRef(path="rules.sch")
    assert batch.documents == (FileRef(path="one.xml"), FileRef(path="two.xml"))
    assert batch.resources == (FileRef(path="shared.sch"),)
    assert batch.phase == "#ANY"
    assert batch.parameters == {"limit": 2}
    assert batch.projection == "svrl"
    payload = dict(BATCH)
    del payload["documents"]
    with pytest.raises(ValidationError):
        SchematronValidateDocumentsRequest.model_validate(payload)


@pytest.mark.parametrize(
    "changes",
    [
        {"documents": [{"path": "one.xml"}, {"path": "one.xml"}]},
        {"documents": [{"path": "rules.sch"}]},
        {"documents": [], "unknown": True},
        {"documents": [{"path": "one.xml"}], "document": {"path": "two.xml"}},
    ],
)
def test_batch_request_rejects_duplicate_documents_and_unknown_fields(changes):
    from pyxsd.mcp.contracts import SchematronValidateDocumentsRequest

    with pytest.raises(ValidationError):
        SchematronValidateDocumentsRequest.model_validate_json(json.dumps({**BATCH, **changes}))


def test_schematron_outcome_contract_is_strict_and_non_negative():
    from pyxsd.mcp.schematron import (
        SchematronCounts,
        SchematronFinding,
        SchematronValidationOutcome,
    )

    outcome = _outcome()
    assert outcome.counts.failed_assertions == 1
    assert outcome.findings[0].message == "count is not positive"
    assert outcome.findings_truncated is False
    with pytest.raises(ValidationError, match="frozen_instance"):
        outcome.valid = True
    for values in (
        {
            "valid": False,
            "phase": None,
            "resolved_phase": None,
            "counts": {"outcomes": -1, "failed_assertions": 0, "successful_reports": 0},
        },
        {
            "valid": False,
            "phase": None,
            "resolved_phase": None,
            "counts": {"outcomes": 1, "failed_assertions": 0, "successful_reports": 0},
            "unknown": 1,
        },
    ):
        with pytest.raises(ValidationError):
            SchematronValidationOutcome.model_validate(values)
    with pytest.raises(ValidationError):
        SchematronFinding(kind="error", test="x", message="y", context="/root")
    with pytest.raises(ValidationError):
        SchematronCounts(outcomes=1, failed_assertions=1, successful_reports=0, extra=1)


def test_schematron_report_projection_retains_svrl_and_optional_native_data():
    from pyxsd.mcp.schematron import SchematronReportProjection

    native = _report("native-json")
    assert native.projection == "native-json"
    assert native.svrl.kind == "svrl"
    assert native.native_json is not None
    assert native.data == {"valid": False}
    svrl = _report("svrl")
    assert svrl.projection == "svrl"
    assert svrl.svrl.kind == "svrl"
    assert svrl.native_json is None
    assert svrl.data is None
    with pytest.raises(ValidationError, match="extra_forbidden"):
        SchematronReportProjection.model_validate({**svrl.model_dump(), "unknown": True})
    with pytest.raises(ValidationError, match="literal_error"):
        SchematronReportProjection.model_validate({**svrl.model_dump(), "projection": "html"})


def test_schematron_validation_result_combines_outcome_and_projection():
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.schematron import SchematronValidationResult

    result = SchematronValidationResult(
        document=FileRef(path="document.xml"),
        outcome=_outcome(),
        report=_report(),
    )
    assert result.document.path == "document.xml"
    assert result.outcome.valid is False
    assert result.report.projection == "svrl"
    with pytest.raises(ValidationError, match="frozen_instance"):
        result.outcome = _outcome(valid=True)


def test_schematron_document_result_is_exactly_one_complete_outcome_or_fault():
    from pyxsd.mcp.contracts import FileRef, ToolFault
    from pyxsd.mcp.schematron import SchematronDocumentResult

    document = FileRef(path="document.xml")
    completed = SchematronDocumentResult(
        document=document,
        outcome=_outcome(),
        report=_report(),
    )
    assert completed.fault is None
    fault = ToolFault(code="invalid_schema", message="compile failed")
    failed = SchematronDocumentResult(document=document, fault=fault)
    assert failed.outcome is None
    for values in (
        {"document": document, "outcome": _outcome()},
        {"document": document, "report": _report()},
        {"document": document},
        {"document": document, "outcome": _outcome(), "report": _report(), "fault": fault},
    ):
        with pytest.raises(ValidationError):
            SchematronDocumentResult.model_validate(values)


def test_schematron_documents_result_preserves_item_order_and_independence():
    from pyxsd.mcp.contracts import FileRef, ToolFault
    from pyxsd.mcp.schematron import SchematronDocumentResult, SchematronDocumentsResult

    items = (
        SchematronDocumentResult(
            document=FileRef(path="one.xml"),
            outcome=_outcome(valid=True),
            report=_report("native-json"),
        ),
        SchematronDocumentResult(
            document=FileRef(path="two.xml"),
            fault=ToolFault(code="invalid_xml", message="parse failed"),
        ),
    )
    result = SchematronDocumentsResult(items=items)
    assert result.items == items
    assert [item.document.path for item in result.items] == ["one.xml", "two.xml"]
    assert result.items[0].outcome is not None
    assert result.items[1].outcome is None
    with pytest.raises(ValidationError, match="frozen_instance"):
        result.items = ()
