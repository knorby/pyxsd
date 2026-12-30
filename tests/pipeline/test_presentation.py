"""Bounded JSON presentation converts pipeline values field-by-field."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict, replace
from io import BytesIO
from itertools import pairwise

import pytest

from pyxsd.associations.errors import AssociationLimitError, AssociationResolutionError
from pyxsd.associations.model import (
    AssociationIssue,
    AssociationReport,
    CatalogAssociation,
    GroupDecision,
    PseudoAttribute,
    PseudoAttributeSet,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.associations.resolution import (
    AssociationProvenance,
    AssociationResolutionProvenance,
    ResolvedAssociations,
    ResolvedCatalogAssociation,
    ResolvedStylesheetAssociation,
    ResolvedValidation,
    StylesheetProvenance,
)
from pyxsd.catalog.errors import (
    CatalogIdentityError,
    CatalogLockError,
    ResourceUnavailable,
    ResourceVerificationError,
)
from pyxsd.catalog.ids import CatalogId
from pyxsd.exceptions import ValidationError
from pyxsd.locations import DataLocation, IssueLocation, PathStep, SourceTextSpan
from pyxsd.pipeline import (
    ActionResult,
    ActionStatus,
    AdapterExecutionError,
    BindingView,
    CapabilityUnavailable,
    DestinationError,
    DocumentProvenance,
    FallbackAttempt,
    FormatRef,
    Occurrence,
    OccurrenceSet,
    OutputArtifact,
    PipelineDocument,
    PipelineExecutionError,
    PipelineResult,
    PlanBuilder,
    PlanDefinitionError,
    Remediation,
    ResourceLimitError,
    RunProvenance,
    SelectionError,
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
)
from pyxsd.pipeline.formats import (
    DetectionEvidence,
    FormatCandidate,
    FormatInspection,
    FormatRegistry,
    FormatSelection,
    Inspection,
)
from pyxsd.pipeline.presentation import (
    FormatCandidateDTO,
    FormatDTO,
    PathStepDTO,
    ProviderProbeDTO,
    RemediationDTO,
    RouteDTO,
    RuleDiagnosticDTO,
    RuleLocationDTO,
    SourceSpanDTO,
    SurfaceLimits,
    ValidationLocationDTO,
    present_error,
    present_inspection,
    present_plan,
    present_result,
    present_routes,
    present_validation_report,
)
from pyxsd.pipeline.routes import RouteCandidate, RoutePlanningError, RouteSet, RouteStep
from pyxsd.providers.base import ProviderProbe
from pyxsd.validation import ValidationReport as LegacyValidationReport
from pyxsd.xdm.nodes import XdmDocument

DIGEST = "a" * 64
PROVIDER_ID = CatalogId.parse("catalog:demo/provider/main@1")
TRANSFORM_ID = CatalogId.parse("catalog:demo/transform/convert@1")
FORMAT_ID = CatalogId.parse("catalog:demo/format/xml@1")


class _NativeSecret:
    def __repr__(self) -> str:
        return "SECRET-NATIVE-VALUE"


class _BadStr(Exception):
    def __str__(self) -> str:
        raise RuntimeError("cannot render")


class _CodedError(Exception):
    def __init__(self, message: str, code: object) -> None:
        super().__init__(message)
        self.code = code


class _IntSubclass(int):
    pass


def _fmt(**overrides: object) -> FormatRef:
    values: dict[str, object] = {
        "media_type": "application/xml",
        "profile": "invoice",
        "version": "1",
        "packaging": "single",
        "catalog_id": str(FORMAT_ID),
        "representation": "xdm-document",
    }
    values.update(overrides)
    return FormatRef(**values)  # type: ignore[arg-type]


def _doc() -> PipelineDocument:
    tree = XdmDocument.parse(BytesIO(b"<root><item>A</item></root>"))
    return PipelineDocument(
        (tree,), _fmt(), provenance=DocumentProvenance(SourceRef("input.xml", sha256=DIGEST))
    )


_RECORD_DEFAULT = object()


def _candidate(
    candidate_id: str, score: int = 10, *, record_id=_RECORD_DEFAULT, evidence=()
) -> FormatCandidate:
    return FormatCandidate(
        candidate_id,
        _fmt(),
        FORMAT_ID if record_id is _RECORD_DEFAULT else record_id,
        score,
        evidence,
    )


def _location(source: str = "input.xml") -> IssueLocation:
    return IssueLocation(
        source,
        (PathStep("{urn:example}root", 1), PathStep("item", 2)),
        attribute="version",
        span=SourceTextSpan(10, 25, 1, 11, 1, 26),
    )


def _pseudo(name: str = "href", value: str = "main.xsd") -> PseudoAttribute:
    return PseudoAttribute(name, value, 0, 6, 20)


def _report() -> AssociationReport:
    location = _location()
    catalog = CatalogAssociation(
        "catalogs/main.xml",
        0,
        True,
        base_uri="https://example.test/docs/",
        pseudo_attributes=PseudoAttributeSet((_pseudo("catalog", "catalogs/main.xml"),)),
        content='catalog="catalogs/main.xml"',
        source_location=location,
    )
    xml_model = XmlModelAssociation(
        "main.xsd",
        1,
        type="application/xml",
        schematypens="http://www.w3.org/2001/XMLSchema",
        charset="UTF-8",
        title="Main",
        group="g1",
        phase="review",
        extensions={"extra": "yes", "mode": "strict"},
        pseudo_attributes=PseudoAttributeSet((_pseudo(),)),
        content='href="main.xsd"',
        source_location=location,
        selected=True,
    )
    stylesheet = StylesheetAssociation(
        "view.xsl",
        2,
        type="text/xsl",
        title="View",
        media="screen",
        charset="UTF-8",
        alternate=True,
        pseudo_attributes=PseudoAttributeSet((_pseudo("href", "view.xsl"),)),
        content='href="view.xsl"',
        source_location=location,
    )
    xsd = XsdAssociation(
        "hint.xsd",
        "urn:example",
        "schemaLocation",
        3,
        source_location=location,
        base_uri="https://example.test/",
    )
    return AssociationReport(
        source="input.xml",
        group="g1",
        associations=(catalog, xml_model, stylesheet, xsd),
        issues=(
            AssociationIssue(
                "bad-pseudo",
                "pseudo-attribute is malformed",
                target="xml-model",
                ordinal=1,
                location=location,
                excerpt='href="main.xsd" typ',
                severity="warning",
            ),
            AssociationIssue(
                "data-point",
                "json location",
                location=DataLocation("data.json", pointer="/root/0", schema_pointer="#/$defs/x"),
            ),
        ),
        decisions=(
            GroupDecision(1, True, "group g1 selected"),
            GroupDecision(4, False, "group does not match"),
        ),
    )


def _inspection(
    candidates: tuple[FormatCandidate, ...] = (),
    *,
    selected: FormatSelection | None = None,
    ambiguous: bool = False,
    report: AssociationReport | None = None,
    pis: tuple[tuple[str, str], ...] = (),
) -> Inspection:
    return Inspection(
        FormatInspection(candidates, selected, ambiguous),
        _report() if report is None else report,
        SourceRef("input.xml", "https://example.test/docs/", DIGEST),
        pis,
    )


def _probe(*, available: bool = True, remediation: Remediation | None = None) -> ProviderProbe:
    if available:
        return ProviderProbe(
            PROVIDER_ID,
            True,
            frozenset({"convert", "render"}),
            "fake",
            "2.0",
            {"z": "1", "a": "2"},
            None,
        )
    return ProviderProbe(
        PROVIDER_ID,
        False,
        frozenset({"convert"}),
        None,
        None,
        {},
        remediation or Remediation("Install the fake provider.", adapter_id=str(PROVIDER_ID)),
    )


class _StubComponent:
    adapter_id = "test.stub"
    config_digest = "digest-stub"


class _StubNoDigest:
    adapter_id = "test.no-digest"


def _issue(
    code: str, message: str, issue_native: object = None, **location_values: object
) -> ValidationIssue:
    return ValidationIssue(
        code, message, location=ValidationLocation(**location_values), native=issue_native
    )


def _provenance(**overrides: object) -> RunProvenance:
    values: dict[str, object] = {
        "plan_identity": "plan-hash",
        "resource_hashes": (("https://example.test/schema.xsd", "b" * 64),),
        "adapter_ids": ("test.validator",),
        "diagnostics": ("checked",),
    }
    values.update(overrides)
    return RunProvenance(**values)  # type: ignore[arg-type]


def _action(
    node_id: str, status: ActionStatus = ActionStatus.EXECUTED, **kwargs: object
) -> ActionResult:
    validity = kwargs.pop("validity", Validity.VALID)
    return ActionResult(node_id, status, validity, **kwargs)  # type: ignore[arg-type]


def _result(
    actions: dict[str, ActionResult] | None = None,
    validity: Validity = Validity.VALID,
    **kwargs: object,
) -> PipelineResult:
    document = _doc()
    actions = {} if actions is None else actions
    return PipelineResult(
        validity,
        document,
        document,
        actions,
        kwargs.pop("execution_order", tuple(actions)),
        kwargs.pop("report", ValidationReport()),
        kwargs.pop("native_reports", {}),
        kwargs.pop("views", {}),
        kwargs.pop("bindings", {}),
        kwargs.pop("outputs", {}),
        kwargs.pop("provenance", _provenance()),
    )


def _route_plan():
    return PlanBuilder().validate("v", source="input", using=_StubComponent()).build("v")


def _step() -> RouteStep:
    return RouteStep(
        TRANSFORM_ID,
        PROVIDER_ID,
        _fmt(),
        _fmt(media_type="application/pdf", representation="binary"),
        "convert",
        "faithful",
        loss=("style",),
        cost=2,
        required_bindings=("invoice",),
        required_views=("check",),
    )


def _route(
    route_id: str,
    status: str = "available",
    *,
    remediation: tuple[Remediation, ...] = (),
    probes: tuple[ProviderProbe, ...] = (),
    eligibility: str = "eligible",
    structural_remediation: tuple[Remediation, ...] = (),
) -> RouteCandidate:
    return RouteCandidate(
        route_id,
        status,  # type: ignore[arg-type]
        _route_plan(),
        (_step(),),
        gates=("v.gate.check",),
        probes=probes,
        remediation=remediation,
        fidelity_rank=3,
        loss=("style",),
        total_cost=2,
        step_transports=("in-process",),
        eligibility=eligibility,  # type: ignore[arg-type]
        structural_remediation=structural_remediation,
    )


def _ineligible(route_id: str) -> RouteCandidate:
    structural = Remediation("transform catalog:demo/transform/convert@1 does not preserve lexical")
    return _route(
        route_id,
        "blocked",
        remediation=(structural,),
        eligibility="ineligible",
        structural_remediation=(structural,),
    )


def _json(dto: object) -> str:
    return json.dumps(asdict(dto), allow_nan=False, sort_keys=True)


def test_pipeline_rule_diagnostic_round_trip_preserves_sibling_locations() -> None:
    from pyxsd import Extensions, validation_rule
    from pyxsd.locations import ConstraintInfo
    from pyxsd.schemaless import parse_xml
    from pyxsd.validation import IssueSeverity
    from pyxsd.validation import ValidationIssue as Finding

    extensions = Extensions(collection="demo:svg", revision="2")

    @validation_rule("cycle", requires="lexical")
    def cycle(doc):
        first = doc.view_at("/svg/use[1]").location
        return [
            Finding(
                IssueSeverity.ERROR,
                "svg.circular-use",
                "Reference cycle",
                location=doc.view_at("/svg/use[2]").location,
                location_precision="container",
                related_locations=(first,),
                constraint=ConstraintInfo("acyclic", [], ["#a", "#b", "#a"]),
                details={
                    "link": "https://example.test/svg#refs",
                    "guidance": "Change one reference.",
                    "observed": ["#a", "#b", "#a"],
                    "expected": "x" * 5000,
                },
            ),
            Finding(IssueSeverity.ERROR, "", "Malformed finding"),
        ]

    extensions.for_document(cycle)
    doc = parse_xml(b"<svg><use/><use/></svg>", extensions=extensions)
    base = doc.report.to_dict()
    native = doc.validation.report.to_dict()
    outcome = ValidationOutcome(Validity.VALID, ValidationReport(), validation=doc.validation)
    assert replace(outcome, native_document=doc).report is outcome.report
    assert outcome.report.issues[0].location.path[-1].index == 2
    action = _action("v", report=outcome.report, validations=(doc.validation,))
    result = _result({"v": action}, report=outcome.report)
    dto = present_validation_report(outcome.report)
    payload = json.loads(_json(dto))
    assert payload == json.loads(_json(present_result(result)))["report"]
    assert payload == json.loads(_json(present_result(result)))["actions"][0]["report"]
    assert payload["total_issues"] == 2
    issue, malformed = payload["issues"]
    assert issue["code"] == "svg.circular-use"
    assert issue["location_precision"] == "container"
    assert issue["location"]["path"][-1] == {"name": "use", "index": 2}
    assert issue["related_locations"][0]["path"][-1] == {"name": "use", "index": 1}
    assert issue["details"]["rule"] == "cycle"
    assert issue["details"]["collection"] == "demo:svg"
    assert issue["details"]["revision"] == "2"
    assert issue["details"]["policy"] == "report"
    assert issue["details"]["link"] == "https://example.test/svg#refs"
    assert issue["details"]["guidance"] == "Change one reference."
    assert issue["details"]["expected"] == {"truncated": True}
    assert issue["details"]["observed"] == ["#a", "#b", "#a"]
    assert issue["details"]["source_byte_spans"] == [[11, 17], [5, 11]]
    assert issue["constraint"]["actual"] == ["#a", "#b", "#a"]

    def rebuild_location(raw):
        return RuleLocationDTO(
            **{
                **raw,
                "path": tuple(PathStepDTO(**step) for step in raw["path"]),
                "span": None if raw["span"] is None else SourceSpanDTO(**raw["span"]),
            }
        )

    rebuilt = RuleDiagnosticDTO(
        **{
            **issue,
            "location": rebuild_location(issue["location"]),
            "related_locations": tuple(map(rebuild_location, issue["related_locations"])),
            "constraint": ConstraintInfo(**issue["constraint"]),
        }
    )
    assert rebuilt == dto.issues[0]
    assert json.loads(_json(rebuilt)) == issue
    assert malformed["code"] == "extension-rule-error"
    assert malformed["details"]["status"] == "error"
    assert doc.report.to_dict() == base
    assert doc.validation.report.to_dict() == native


@pytest.mark.parametrize(
    "kwargs, error, message",
    [
        ({"source": 123}, TypeError, "source"),
        ({"attribute": []}, TypeError, "attribute"),
        ({"span": "bad"}, TypeError, "span"),
        ({"document_index": True}, TypeError, "document_index"),
        ({"document_index": -1}, ValueError, "document_index"),
    ],
)
def test_rule_location_dto_rejects_malformed_fields(kwargs, error, message) -> None:
    with pytest.raises(error, match=message):
        RuleLocationDTO(**kwargs)


@pytest.mark.parametrize(
    "kwargs, error, message",
    [
        ({"severity": 42}, TypeError, "severity"),
        ({"severity": "notice"}, ValueError, "severity"),
        ({"location_precision": "approximate"}, ValueError, "location_precision"),
        ({"location": ValidationLocationDTO()}, TypeError, "location"),
        ({"related_locations": ("bad",)}, TypeError, "related_locations"),
        ({"constraint": "bad"}, TypeError, "constraint"),
        ({"details": "bad"}, TypeError, "details"),
        ({"details": {1: "bad"}}, TypeError, "evidence key"),
        ({"details": {"observed": float("nan")}}, ValueError, "finite"),
        ({"details": {"observed": object()}}, TypeError, "evidence"),
    ],
)
def test_rule_diagnostic_dto_rejects_malformed_fields(kwargs, error, message) -> None:
    with pytest.raises(error, match=message):
        RuleDiagnosticDTO("x", "m", **{"severity": "error", **kwargs})


def test_rule_diagnostic_dto_owns_recursively_immutable_evidence() -> None:
    from pyxsd.locations import ConstraintInfo

    observed = ["a", {"branch": 1, "valid": True, "score": 2.5, "missing": None}]
    details = {"observed": observed}
    dto = RuleDiagnosticDTO(
        "check",
        "issue",
        severity="warning",
        details=details,
        constraint=ConstraintInfo("cycle", [], observed),
        location=RuleLocationDTO(
            source="sample.xml",
            attribute="href",
            span=SourceSpanDTO(2, 3, 1, 3, 1, 4),
        ),
    )
    observed[1]["branch"] = 2
    details["extra"] = "user mutation"
    assert dto.details["observed"][1]["branch"] == 1
    assert dto.constraint.actual[1]["branch"] == 1
    assert "extra" not in dto.details
    assert deepcopy(dto) == dto
    with pytest.raises(TypeError, match="immutable"):
        dto.details["observed"][1]["branch"] = 3
    with pytest.raises(TypeError, match="immutable"):
        dto.details.update(observed=[])
    with pytest.raises(ValueError, match="kind"):
        RuleDiagnosticDTO("check", "issue", severity="warning", constraint=ConstraintInfo("", []))
    cyclic = {}
    cyclic["cycle"] = cyclic
    with pytest.raises(ValueError, match="cyclic"):
        RuleDiagnosticDTO("check", "issue", severity="warning", details=cyclic)


def test_pipeline_rule_projection_rejects_stale_evidence_and_preserves_unknown_location() -> None:
    from pyxsd import ExtensionPolicy, Extensions, PyXSDError
    from pyxsd.schemaless import parse_xml

    doc = parse_xml(
        b"<rect/>", extensions=Extensions(), extension_policy=ExtensionPolicy(rule_ids=("missing",))
    )
    outcome = ValidationOutcome(Validity.VALID, ValidationReport(), validation=doc.validation)
    issue = json.loads(_json(present_validation_report(outcome.report)))["issues"][0]
    assert issue["code"] == "extension-rule-unavailable"
    assert issue["location"] is None
    assert issue["location_precision"] == "unknown"
    assert issue["details"]["rule"] == "missing"
    doc.root.set_attribute("edited", "true")
    with pytest.raises(PyXSDError, match="stale rule diagnostics"):
        ValidationOutcome(Validity.VALID, ValidationReport(), validation=doc.validation)


def test_pipeline_rule_projection_preserves_native_pointer_and_legacy_shape() -> None:
    from pyxsd import Extensions, validation_rule
    from pyxsd.pipeline.presentation import present_validation_report
    from pyxsd.schemaless import from_yaml, from_yaml_stream
    from pyxsd.validation import IssueSeverity
    from pyxsd.validation import ValidationIssue as Finding

    extensions = Extensions()

    @validation_rule("native", requires="lexical")
    def native(doc):
        return (
            Finding(
                IssueSeverity.WARNING, "example", "Example", location=doc.view_at("/a~1b").location
            ),
        )

    extensions.for_document(native)
    _, doc = tuple(from_yaml_stream("'a/b': 1\n---\n'a/b': 2\n", extensions=extensions))
    base = ValidationReport([ValidationIssue("old", "", location=ValidationLocation())])
    outcome = ValidationOutcome(Validity.VALID, base, validation=doc.validation)
    legacy, selected = json.loads(_json(present_validation_report(outcome.report)))["issues"]
    assert set(legacy) == {"code", "message", "message_truncated", "location", "native_present"}
    assert set(legacy["location"]) == {"node_id", "path", "pointer", "native_present"}
    assert selected["location"]["pointer"] == "/a~1b"
    assert selected["location"]["document_index"] == 1
    assert selected["severity"] == "warning"
    off = ValidationOutcome(Validity.VALID, base, validation=from_yaml("plain: yes").validation)
    assert off.report is base


def _remediation() -> Remediation:
    return Remediation(
        "Install the provider or choose an alternative.",
        adapter_id=str(PROVIDER_ID),
        capabilities=("convert",),
        configuration_keys=("FAKE_PATH",),
        documentation_links=("https://example.test/providers",),
        alternatives=("catalog:demo/provider/alt@1", "catalog:demo/provider/other@1"),
    )


# -- limits --------------------------------------------------------------------


def test_surface_limits_defaults_and_validation() -> None:
    limits = SurfaceLimits()
    assert (limits.max_candidates, limits.max_routes) == (16, 32)
    assert limits.max_plan_nodes == 128
    assert limits.max_actions == 128
    assert limits.max_issues == 64
    assert limits.max_associations == 64
    assert limits.max_diagnostics == 64
    assert limits.max_list_items == 64
    assert limits.max_string_bytes == 1024
    assert SurfaceLimits(max_candidates=_IntSubclass(3)).max_candidates == 3
    assert type(SurfaceLimits(max_candidates=_IntSubclass(3)).max_candidates) is int
    assert SurfaceLimits(max_routes=0).max_routes == 0
    with pytest.raises(TypeError, match="max_candidates"):
        SurfaceLimits(max_candidates=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="max_candidates"):
        SurfaceLimits(max_candidates="3")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_candidates"):
        SurfaceLimits(max_candidates=-1)
    with pytest.raises(ValueError, match="finite"):
        SurfaceLimits(max_candidates=float("nan"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite"):
        SurfaceLimits(max_candidates=float("inf"))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="max_candidates"):
        SurfaceLimits(max_candidates=1.5)  # type: ignore[arg-type]


def test_dto_direct_construction_rejects_nonfinite_and_bad_types() -> None:
    with pytest.raises(ValueError, match="finite"):
        PathStepDTO("root", float("nan"))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="index"):
        PathStepDTO("root", 1.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="index"):
        PathStepDTO("root", True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="summary"):
        RemediationDTO(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="summary"):
        RemediationDTO("")
    with pytest.raises(TypeError, match="capabilities"):
        RemediationDTO("fix", capabilities="convert")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="capabilities"):
        RemediationDTO("fix", capabilities=("",))
    with pytest.raises(TypeError, match="media_type"):
        FormatDTO(None)  # type: ignore[arg-type]
    candidate = FormatCandidateDTO(
        "candidate-x", FormatDTO("application/xml"), None, 3, (), 0, False
    )
    assert candidate.record_id is None
    with pytest.raises(FrozenInstanceError):
        candidate.score = 9  # type: ignore[misc]
    assert not hasattr(candidate, "__dict__")
    probe = ProviderProbeDTO(str(PROVIDER_ID), True, ["b", "a"], None, None, {"k": "v"}, None)
    assert probe.capabilities == ("b", "a")
    assert probe.details == (("k", "v"),)
    with pytest.raises(ValueError, match="details"):
        ProviderProbeDTO(str(PROVIDER_ID), True, (), None, None, (("only",),), None)
    route = RouteDTO(
        "route-x",
        "available",
        "plan-hash",
        "v",
    )
    assert route.status == "available"
    assert route.steps == ()
    with pytest.raises(TypeError, match="steps"):
        RouteDTO("route-x", "available", "plan-hash", "v", steps=[_step()])  # type: ignore[arg-type]


def test_dto_shape_guards() -> None:
    from pyxsd.pipeline.presentation import GroupDecisionDTO, RunProvenanceDTO

    with pytest.raises(TypeError, match="selected"):
        GroupDecisionDTO(0, "yes", "reason")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="diagnostics"):
        RunProvenanceDTO("hash", diagnostics="diag")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="details"):
        ProviderProbeDTO(str(PROVIDER_ID), True, (), None, None, 5, None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="details"):
        ProviderProbeDTO(str(PROVIDER_ID), True, (), None, None, (5,), None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="steps"):
        RouteDTO("route-x", "available", "plan-hash", "v", steps="step")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="format"):
        FormatCandidateDTO("candidate-x", "application/xml", None, 3, (), 0, False)  # type: ignore[arg-type]
    report = AssociationReport(
        associations=(XsdAssociation("hint.xsd", None, "noNamespaceSchemaLocation", 0),)
    )
    dto = present_inspection(_inspection(report=report))
    assert dto.associations is not None
    assert dto.associations.associations[0].source_location is None


# -- inspection ------------------------------------------------------------------


def test_present_inspection_projects_every_association_kind_field_by_field() -> None:
    report = _report()
    dto = present_inspection(_inspection(pis=(("xml-model", 'href="main.xsd"'),)))
    assert dto.source.source_id == "input.xml"
    assert dto.source.base_uri == "https://example.test/docs/"
    assert dto.source.sha256 == DIGEST
    assert dto.associations.source == "input.xml"
    assert dto.associations.group == "g1"
    assert dto.associations.total_associations == 4
    assert dto.associations.associations_truncated is False

    catalog, xml_model, stylesheet, xsd = dto.associations.associations
    assert catalog.kind == "catalog"
    assert catalog.catalog == "catalogs/main.xml"
    assert catalog.ordinal == 0
    assert catalog.ordering_valid is True
    assert catalog.base_uri == "https://example.test/docs/"
    assert catalog.content == 'catalog="catalogs/main.xml"'
    assert catalog.pseudo_attributes[0].name == "catalog"
    assert catalog.pseudo_attributes[0].value == "catalogs/main.xml"
    assert (
        catalog.pseudo_attributes[0].name_offset,
        catalog.pseudo_attributes[0].value_offset,
        catalog.pseudo_attributes[0].end_offset,
    ) == (0, 6, 20)

    assert xml_model.kind == "xml-model"
    assert xml_model.href == "main.xsd"
    assert xml_model.type == "application/xml"
    assert xml_model.schematypens == "http://www.w3.org/2001/XMLSchema"
    assert xml_model.charset == "UTF-8"
    assert xml_model.title == "Main"
    assert xml_model.group == "g1"
    assert xml_model.phase == "review"
    assert xml_model.extensions == (("extra", "yes"), ("mode", "strict"))
    assert xml_model.selected is True
    assert xml_model.supported is True

    assert stylesheet.kind == "xml-stylesheet"
    assert stylesheet.href == "view.xsl"
    assert stylesheet.media == "screen"
    assert stylesheet.alternate is True
    assert stylesheet.supported is True

    assert xsd.kind == "xsd"
    assert xsd.namespace == "urn:example"
    assert xsd.source == "schemaLocation"
    assert xsd.href == "hint.xsd"
    assert xsd.base_uri == "https://example.test/"

    for association in dto.associations.associations:
        location = association.source_location
        assert location is not None
        assert location.source == "input.xml"
        assert location.attribute == "version"
        assert [(step.name, step.index) for step in location.path] == [
            ("{urn:example}root", 1),
            ("item", 2),
        ]
        span = location.span
        assert span is not None
        assert (span.start, span.end, span.line, span.column, span.end_line, span.end_column) == (
            10,
            25,
            1,
            11,
            1,
            26,
        )

    first_issue, second_issue = dto.associations.issues
    assert first_issue.code == "bad-pseudo"
    assert first_issue.message == "pseudo-attribute is malformed"
    assert first_issue.target == "xml-model"
    assert first_issue.ordinal == 1
    assert first_issue.excerpt == 'href="main.xsd" typ'
    assert first_issue.severity == "warning"
    assert first_issue.location is not None
    assert first_issue.location.attribute == "version"
    assert second_issue.location is not None
    assert second_issue.location.pointer == "/root/0"
    assert second_issue.location.schema_pointer == "#/$defs/x"
    assert dto.associations.decisions[0].ordinal == 1
    assert dto.associations.decisions[0].selected is True
    assert dto.associations.decisions[0].reason == "group g1 selected"
    assert dto.associations.decisions[1].selected is False
    assert dto.association_pis == (("xml-model", 'href="main.xsd"'),)
    assert report.associations[1].href == "main.xsd"


def test_present_inspection_preserves_order_and_reports_exact_truncation() -> None:
    candidates = (
        _candidate("candidate-z", 30),
        _candidate("candidate-a", 20),
        _candidate("candidate-m", 10),
    )
    selected = FormatSelection(candidates[2], explicit=True)
    inspection = _inspection(
        candidates, selected=selected, ambiguous=True, pis=(("t1", "c1"), ("t2", "c2"))
    )
    dto = present_inspection(inspection, SurfaceLimits(max_candidates=2, max_associations=1))
    assert [item.candidate_id for item in dto.candidates] == ["candidate-z", "candidate-a"]
    assert dto.total_candidates == 3
    assert dto.candidates_truncated is True
    assert dto.ambiguous is True
    assert dto.selected is not None
    assert dto.selected.candidate.candidate_id == "candidate-m"
    assert dto.selected.explicit is True
    assert dto.association_pis == (("t1", "c1"),)
    assert dto.total_association_pis == 2
    assert dto.association_pis_truncated is True
    assert [item.kind for item in dto.associations.associations] == ["catalog"]
    assert dto.associations.total_associations == 4
    assert dto.associations.associations_truncated is True
    assert len(dto.associations.decisions) == 1
    assert dto.associations.total_decisions == 2
    assert dto.associations.decisions_truncated is True

    issues_dto = present_inspection(inspection, SurfaceLimits(max_issues=1)).associations
    assert len(issues_dto.issues) == 1
    assert issues_dto.total_issues == 2
    assert issues_dto.issues_truncated is True

    full = present_inspection(_inspection(candidates))
    assert full.selected is None
    assert full.candidates_truncated is False
    assert full.total_candidates == 3


def test_format_candidate_evidence_bounded_with_exact_total() -> None:
    evidence = (
        DetectionEvidence("media-type", "application/xml", 20, "document-format"),
        DetectionEvidence("root-name", "{urn}root", 100, "xdm-root"),
        DetectionEvidence("suffix", "xml", 10, "source-id"),
    )
    candidate = _candidate("candidate-x", evidence=evidence)
    dto = present_inspection(_inspection((candidate,)), SurfaceLimits(max_list_items=2)).candidates[
        0
    ]
    assert [item.code for item in dto.evidence] == ["media-type", "root-name"]
    assert dto.evidence[1].weight == 100
    assert dto.total_evidence == 3
    assert dto.evidence_truncated is True
    assert dto.format.media_type == "application/xml"
    assert dto.format.catalog_id == str(FORMAT_ID)
    assert dto.record_id == str(FORMAT_ID)

    bare = present_inspection(_inspection((_candidate("candidate-y", record_id=None),))).candidates[
        0
    ]
    assert bare.record_id is None


def test_real_inspection_presentation_reports_stylesheet_pi() -> None:
    document = PipelineDocument(
        (XdmDocument.parse(BytesIO(b'<?xml-stylesheet href="view.xsl" type="text/xsl"?><root/>')),),
        FormatRef("text/xml"),
        provenance=DocumentProvenance(SourceRef("input.xml")),
    )
    dto = present_inspection(FormatRegistry().inspect(document))
    stylesheet = dto.associations.associations[0]
    assert stylesheet.kind == "xml-stylesheet"
    assert stylesheet.href == "view.xsl"
    assert dto.association_pis[0][0] == "xml-stylesheet"


# -- routes ----------------------------------------------------------------------


def test_present_routes_preserves_order_steps_probes_and_remediation() -> None:
    route_z = _route("route-z", probes=(_probe(),))
    route_a = _route("route-a")
    blocked = _route(
        "route-b", "blocked", remediation=(_remediation(),), probes=(_probe(available=False),)
    )
    dto = present_routes(RouteSet((route_z, route_a), (blocked,), 0, 0))
    assert [item.id for item in dto.available] == ["route-z", "route-a"]
    assert [item.id for item in dto.blocked] == ["route-b"]
    assert dto.total_available == 2
    assert dto.total_blocked == 1
    step = dto.available[0].steps[0]
    assert step.transform_id == str(TRANSFORM_ID)
    assert step.provider_id == str(PROVIDER_ID)
    assert step.input_format.media_type == "application/xml"
    assert step.output_format.representation == "binary"
    assert step.capability == "convert"
    assert step.fidelity == "faithful"
    assert step.loss == ("style",)
    assert step.cost == 2
    assert step.required_bindings == ("invoice",)
    assert step.required_views == ("check",)
    assert dto.available[0].plan_identity == route_z.plan.identity
    assert dto.available[0].plan_terminal == "v"
    assert dto.available[0].gates == ("v.gate.check",)
    assert dto.available[0].fidelity_rank == 3
    assert dto.available[0].total_cost == 2
    probe = dto.available[0].probes[0]
    assert probe.provider_id == str(PROVIDER_ID)
    assert probe.available is True
    assert probe.capabilities == ("convert", "render")
    assert probe.details == (("a", "2"), ("z", "1"))
    assert probe.remediation is None
    blocked_dto = dto.blocked[0]
    assert blocked_dto.remediation[0].summary == "Install the provider or choose an alternative."
    assert blocked_dto.remediation[0].alternatives == (
        "catalog:demo/provider/alt@1",
        "catalog:demo/provider/other@1",
    )
    assert blocked_dto.remediation[0].adapter_id == str(PROVIDER_ID)
    assert blocked_dto.remediation[0].capabilities == ("convert",)
    assert blocked_dto.remediation[0].configuration_keys == ("FAKE_PATH",)
    assert blocked_dto.remediation[0].documentation_links == ("https://example.test/providers",)
    assert blocked_dto.probes[0].available is False
    assert blocked_dto.probes[0].remediation is not None


def test_present_routes_omissions_include_planner_and_presentation_caps() -> None:
    routes = RouteSet(
        (_route("route-1"), _route("route-2"), _route("route-3")),
        (_route("route-4", "blocked"),),
        omitted_available=2,
        omitted_blocked=1,
    )
    dto = present_routes(routes, SurfaceLimits(max_routes=2))
    assert [item.id for item in dto.available] == ["route-1", "route-2"]
    assert dto.total_available == 5
    assert dto.available_truncated is True
    assert dto.omitted_available == 3
    assert [item.id for item in dto.blocked] == ["route-4"]
    assert dto.total_blocked == 2
    assert dto.blocked_truncated is True
    assert dto.omitted_blocked == 1

    empty = present_routes(RouteSet())
    assert empty.available == () and empty.blocked == ()
    assert empty.total_available == 0 and empty.total_blocked == 0
    assert empty.available_truncated is False and empty.blocked_truncated is False


def test_cli_discloses_omitted_routes(capsys) -> None:
    from pyxsd import pipeline_cli

    payload = asdict(present_routes(RouteSet(omitted_available=2, omitted_blocked=1)))
    pipeline_cli._routes_human(payload)
    assert "omitted routes: 2 available, 1 blocked" in capsys.readouterr().out


def test_present_routes_projects_structural_eligibility_separately() -> None:
    ineligible = _ineligible("route-i")
    blocked = _route("route-b", "blocked", remediation=(_remediation(),))
    dto = present_routes(RouteSet((_route("route-a"),), (blocked, ineligible)))
    assert dto.available[0].eligibility == "eligible"
    assert dto.available[0].structural_remediation == ()
    assert dto.blocked[0].eligibility == "eligible"
    assert dto.blocked[0].structural_remediation == ()
    assert dto.blocked[0].remediation[0].summary == "Install the provider or choose an alternative."
    assert dto.blocked[1].eligibility == "ineligible"
    assert dto.blocked[1].status == "blocked"
    assert [item.summary for item in dto.blocked[1].structural_remediation] == [
        "transform catalog:demo/transform/convert@1 does not preserve lexical"
    ]
    assert _json(dto).count("ineligible") == 1
    with pytest.raises(ValueError, match="eligibility must be"):
        RouteDTO("route-x", "blocked", "plan-hash", "v", eligibility="unknown")
    with pytest.raises(TypeError, match="structural_remediation"):
        RouteDTO(
            "route-x",
            "blocked",
            "plan-hash",
            "v",
            structural_remediation=(Remediation("not a DTO"),),
        )


def test_cli_labels_structural_ineligibility_separately_from_setup_blockers(capsys) -> None:
    from pyxsd import pipeline_cli
    from pyxsd.catalog import SetupInstruction, SetupReport, SetupRoute, SetupRouteStep

    structural = Remediation("transform catalog:demo/transform/convert@1 does not preserve lexical")
    ineligible = _ineligible("route-i")
    blocked = _route("route-b", "blocked", remediation=(_remediation(),))
    payload = asdict(present_routes(RouteSet((), (blocked, ineligible))))
    pipeline_cli._routes_human(payload)
    out = capsys.readouterr().out
    assert "blocked routes: 1" in out
    assert "ineligible routes: 1" in out
    blocked_section, ineligible_section = out.split("ineligible routes:")
    assert "route-b" in blocked_section.split("blocked routes:")[1]
    assert "remediation: Install the provider or choose an alternative." in blocked_section
    assert "route-i" in ineligible_section
    assert "remediation:" not in ineligible_section
    assert f"structural: {structural.summary}" in ineligible_section

    step = SetupRouteStep("t", "in-process", ())
    report = SetupReport(
        "f",
        None,
        "linux",
        (),
        (),
        (),
        (
            SetupRoute(
                "route-b",
                "blocked",
                (step,),
                ("format/a@1",),
                (SetupInstruction(None, "Install the provider."),),
            ),
            SetupRoute(
                "route-i",
                "ineligible",
                (step,),
                ("format/a@1",),
                (SetupInstruction(None, structural.summary),),
            ),
        ),
    )
    pipeline_cli._print_setup(report, json_mode=False, checked=True)
    out = capsys.readouterr().out
    assert "route-b blocked t" in out
    assert "remediation: Install the provider." in out
    assert "route-i ineligible t" in out
    assert f"structural: {structural.summary}" in out
    assert "all requirements available" not in out
    assert pipeline_cli._setup_blocked(report) is True
    eligible = SetupReport(
        "f",
        None,
        "linux",
        (),
        (),
        (),
        (SetupRoute("route-b", "declared", (step,)), SetupRoute("route-a", "available", (step,))),
    )
    assert pipeline_cli._setup_blocked(eligible) is False


# -- plan ------------------------------------------------------------------------


def _big_plan():
    builder = PlanBuilder()
    for node_id in ("v1", "v2", "v3", "v4", "v5"):
        builder.validate(node_id, source="input", using=_StubComponent())
    builder.all("g", children=["v1", "v2"])
    builder.capability_fallback(
        "fb", alternatives=["v3", "v4"], codes=("cap-x",), capabilities=("convert",)
    )
    builder.bind("b1", source="v5", using=_StubNoDigest())
    builder.transform(
        "t1",
        source="input",
        using=_StubComponent(),
        require_valid=False,
        bindings=["b1"],
        views=["v5"],
    )
    builder.gate("gate1", action="g", transform="t1")
    builder.select("sel", source="input", selector=XPathSelector("/root/item"))
    builder.import_occurrences("imp", source="sel", using=_StubNoDigest())
    builder.validate("vimp", source="imp", using=_StubComponent())
    builder.bind("bimp", source="vimp", using=_StubNoDigest())
    builder.sink("sink1", source="t1", using=XmlFileSink(), destination="out")
    builder.sink("sink2", source="bimp", using=XmlFileSink(), destination="picked")
    return builder.build("fb")


def test_present_plan_projects_every_node_kind() -> None:
    plan = _big_plan()
    dto = present_plan(plan)
    assert dto.identity == plan.identity
    assert dto.terminal == "fb"
    assert dto.total_nodes == len(plan.nodes)
    assert dto.truncated is False
    nodes = {item.id: item for item in dto.nodes}
    assert nodes["v1"].kind == "validate"
    assert nodes["v1"].source == "input"
    assert nodes["v1"].adapter_id == "test.stub"
    assert nodes["v1"].config_digest == "digest-stub"
    assert nodes["g"].kind == "group"
    assert nodes["g"].mode == "all"
    assert nodes["g"].children == ("v1", "v2")
    assert nodes["g"].adapter_id is None
    assert nodes["fb"].kind == "capability_fallback"
    assert nodes["fb"].alternatives == ("v3", "v4")
    assert nodes["fb"].codes == ("cap-x",)
    assert nodes["fb"].capabilities == ("convert",)
    assert nodes["b1"].kind == "bind"
    assert nodes["b1"].source == "v5"
    assert nodes["b1"].adapter_id == "test.no-digest"
    assert nodes["b1"].config_digest is None
    assert nodes["t1"].kind == "transform"
    assert nodes["t1"].bindings == ("b1",)
    assert nodes["t1"].views == ("v5",)
    assert nodes["t1"].gates == ("gate1",)
    assert nodes["gate1"].kind == "gate"
    assert nodes["gate1"].action == "g"
    assert nodes["sel"].kind == "select"
    assert nodes["sel"].source == "input"
    assert nodes["sel"].adapter_id == "pyxsd.xpath-selector"
    assert nodes["sel"].config_digest is not None
    assert nodes["imp"].kind == "import"
    assert nodes["imp"].source == "sel"
    assert nodes["sink1"].kind == "sink"
    assert nodes["sink1"].destination == "out"
    assert nodes["sink1"].adapter_id == "pyxsd.xml-file-sink"


def test_present_plan_truncation_reports_exact_total() -> None:
    plan = _big_plan()
    dto = present_plan(plan, SurfaceLimits(max_plan_nodes=2))
    assert [item.id for item in dto.nodes] == list(plan.nodes)[:2]
    assert dto.total_nodes == len(plan.nodes)
    assert dto.truncated is True


def test_present_plan_excludes_adapter_payloads() -> None:
    class _SecretAdapter:
        adapter_id = "test.secret-adapter"
        config_digest = None
        secret = "SECRET-NATIVE-VALUE"

    plan = PlanBuilder().validate("v", source="input", using=_SecretAdapter()).build("v")
    dto = present_plan(plan)
    assert dto.nodes[0].adapter_id == "test.secret-adapter"
    assert "SECRET-NATIVE-VALUE" not in _json(dto)


# -- result ----------------------------------------------------------------------


def _rich_result(validity: Validity = Validity.VALID) -> PipelineResult:
    document = _doc()
    tree = document.xdm[0]
    secret = _NativeSecret()
    provenance_doc = DocumentProvenance(SourceRef("input.xml"))
    view = ValidatedXdmView("v", tree, provenance_doc)  # type: ignore[arg-type]
    binding = BindingView("invoice", secret, Validity.VALID, "v", validated_view=view)
    occurrence = Occurrence(tree, "sel", provenance_doc, 0, tree.node_id, (PathStep("root", 1),))  # type: ignore[arg-type]
    attempt = FallbackAttempt("alt-1", ("capability-unavailable",))
    report = ValidationReport(
        (
            _issue(
                "xsd-invalid",
                "amount must be positive",
                issue_native=secret,
                node_id="n1",
                path=(PathStep("{urn}root", 1),),
                pointer="/root",
                native=secret,
            ),
            _issue("second", "second message"),
        )
    )
    action_v = _action(
        "z-action",
        report=report,
        native_reports=(secret,),
        views=(view,),
        occurrences=OccurrenceSet((occurrence,)),
        attempts=(attempt,),
    )
    action_bind = _action(
        "a-action",
        validity=Validity.INVALID,
        binding=binding,
        bindings=(binding,),
        report=ValidationReport(),
    )
    receipt = SinkReceipt(
        "sink1", "out", path="/tmp/out.xml", bytes_written=42, media_type="application/xml"
    )
    output = OutputArtifact("sink1", "out", ActionStatus.EXECUTED, receipt)
    blocked_output = OutputArtifact(
        "sink2", "picked", ActionStatus.BLOCKED, None, reason="gate-blocked"
    )
    provenance = _provenance(
        diagnostics=("alpha", "beta"),
        route_id="route-1",
        intermediate_formats=(_fmt(), _fmt(media_type="application/pdf", representation="binary")),
        provider_probes=(_probe(),),
    )
    return PipelineResult(
        validity,
        document,
        document,
        {"z-action": action_v, "a-action": action_bind},
        ("z-action", "a-action"),
        report,
        {"v": (secret,)},
        {"v": (view, None)},
        {"invoice": binding},
        {"sink1": output, "sink2": blocked_output},
        provenance,
    )


def test_present_result_projects_actions_provenance_and_outputs() -> None:
    result = _rich_result()
    dto = present_result(result, artifact_handles={"sink1": "artifact://out", "unknown": "ignored"})
    assert dto.validity == "valid"
    assert dto.partial is False
    assert dto.original_format.media_type == "application/xml"
    assert dto.final_source.source_id == "input.xml"
    assert [item.node_id for item in dto.actions] == ["z-action", "a-action"]
    assert dto.total_actions == 2
    assert dto.actions_truncated is False
    assert dto.execution_order == ("z-action", "a-action")
    first = dto.actions[0]
    assert first.status == "executed"
    assert first.validity == "valid"
    assert first.report.total_issues == 2
    assert first.report.issues[0].code == "xsd-invalid"
    assert first.report.issues[0].message == "amount must be positive"
    assert first.report.issues[0].message_truncated is False
    assert first.report.issues[0].native_present is True
    assert first.report.issues[0].location.native_present is True
    assert first.report.issues[0].location.node_id == "n1"
    assert first.report.issues[0].location.pointer == "/root"
    assert first.report.issues[0].location.path[0].name == "{urn}root"
    assert first.report.issues[1].native_present is False
    assert first.report.issues[1].location.path is None
    assert first.attempts[0].alternative_id == "alt-1"
    assert first.attempts[0].codes == ("capability-unavailable",)
    assert first.native_report_count == 1
    assert first.view_count == 1
    assert first.occurrence_count == 1
    assert first.cause_type is None
    second = dto.actions[1]
    assert second.validity == "invalid"
    assert second.bindings[0].name == "invoice"
    assert second.bindings[0].validity == "valid"
    assert second.bindings[0].source_action == "v"
    assert second.bindings[0].native_present is True
    assert second.bindings[0].has_view is True
    assert dto.bindings[0].name == "invoice"
    assert dto.native_report_total == 1
    assert dto.view_total == 1
    assert dto.outputs[0].receipt.path == "/tmp/out.xml"
    assert dto.outputs[0].receipt.bytes_written == 42
    assert dto.outputs[0].handle == "artifact://out"
    assert dto.outputs[1].receipt is None
    assert dto.outputs[1].handle is None
    assert dto.outputs[1].reason == "gate-blocked"
    provenance = dto.provenance
    assert provenance.plan_identity == "plan-hash"
    assert provenance.resource_hashes == (("https://example.test/schema.xsd", "b" * 64),)
    assert provenance.route_id == "route-1"
    assert [item.media_type for item in provenance.intermediate_formats] == [
        "application/xml",
        "application/pdf",
    ]
    assert provenance.provider_probes[0].observed_version == "2.0"
    payload = _json(dto)
    assert "SECRET-NATIVE-VALUE" not in payload
    assert "SECRET" not in payload


@pytest.mark.parametrize(
    "validity,expected",
    [
        (Validity.VALID, "valid"),
        (Validity.INVALID, "invalid"),
        (Validity.NOT_EVALUATED, "not_evaluated"),
    ],
)
def test_tri_state_validity_never_coerced_to_bool(validity: Validity, expected: str) -> None:
    dto = present_result(_result({}, validity))
    assert dto.validity == expected
    assert dto.validity in {"valid", "invalid", "not_evaluated"}
    assert type(dto.validity) is str


def test_present_result_failed_action_preserves_cause_fields() -> None:
    cause = CapabilityUnavailable(
        "capability-unavailable",
        "no renderer",
        capabilities=("render",),
        adapter_id=str(PROVIDER_ID),
        remediation=_remediation(),
    )
    action = _action(
        "t",
        ActionStatus.FAILED,
        validity=Validity.NOT_EVALUATED,
        reason="capability missing",
        cause=cause,
    )
    dto = present_result(_result({"t": action}, Validity.NOT_EVALUATED))
    item = dto.actions[0]
    assert item.status == "failed"
    assert item.reason == "capability missing"
    assert item.cause_type == "CapabilityUnavailable"
    assert item.cause_code == "capability-unavailable"
    assert item.cause_message == "no renderer"
    assert item.native_handle is None
    handled = present_result(
        _result({"t": action}, Validity.NOT_EVALUATED), native_handles={"t": "native://t"}
    )
    assert handled.actions[0].native_handle == "native://t"
    assert handled.actions[0].occurrence_count == 0


def test_present_result_exact_truncation_totals() -> None:
    actions = {f"action-{index}": _action(f"action-{index}") for index in range(5)}
    report = ValidationReport(tuple(_issue(f"code-{index}", "message") for index in range(4)))
    outputs = {
        "sink-1": OutputArtifact(
            "sink-1", "out-1", ActionStatus.EXECUTED, SinkReceipt("sink-1", "out-1")
        ),
        "sink-2": OutputArtifact(
            "sink-2", "out-2", ActionStatus.EXECUTED, SinkReceipt("sink-2", "out-2")
        ),
    }
    binding = BindingView("b", object(), Validity.VALID, "v")
    provenance = _provenance(
        resource_hashes=(("u1", "d1"), ("u2", "d2"), ("u3", "d3")),
        adapter_ids=("a1", "a2", "a3"),
        diagnostics=("d1", "d2", "d3"),
    )
    result = _result(
        actions,
        report=report,
        execution_order=tuple(actions),
        outputs=outputs,
        bindings={"b1": binding, "b2": binding},
        provenance=provenance,
    )
    limits = SurfaceLimits(
        max_actions=2,
        max_issues=2,
        max_diagnostics=2,
        max_list_items=1,
    )
    dto = present_result(result, limits)
    assert dto.total_actions == 5
    assert dto.actions_truncated is True
    assert len(dto.actions) == 2
    assert dto.total_execution_order == 5
    assert dto.execution_order_truncated is True
    assert len(dto.execution_order) == 2
    assert dto.report.total_issues == 4
    assert dto.report.issues_truncated is True
    assert len(dto.report.issues) == 2
    assert dto.total_outputs == 2
    assert dto.outputs_truncated is True
    assert len(dto.outputs) == 1
    assert dto.total_bindings == 2
    assert dto.bindings_truncated is True
    assert len(dto.bindings) == 1
    assert dto.provenance.total_resource_hashes == 3
    assert dto.provenance.resource_hashes_truncated is True
    assert dto.provenance.total_adapter_ids == 3
    assert dto.provenance.adapter_ids_truncated is True
    assert dto.provenance.total_diagnostics == 3
    assert dto.provenance.diagnostics_truncated is True
    two_diag = present_result(result, SurfaceLimits(max_diagnostics=2))
    assert two_diag.provenance.diagnostics == ("d1", "d2")


def test_bounded_utf8_strings_do_not_split_codepoints() -> None:
    long_message = "ab" + "é" * 3 + "\U0001f600" + "tail"
    action = _action(
        "v",
        ActionStatus.BLOCKED,
        validity=Validity.NOT_EVALUATED,
        reason=long_message,
        report=ValidationReport((_issue("c", long_message),)),
    )
    dto = present_result(_result({"v": action}), SurfaceLimits(max_string_bytes=5))
    item = dto.actions[0]
    assert item.reason == "abé"
    assert item.reason_truncated is True
    assert len(item.reason.encode("utf-8")) <= 5
    assert item.report.issues[0].message == "abé"
    assert item.report.issues[0].message_truncated is True
    exact = "éé"
    exact_action = _action(
        "v",
        ActionStatus.BLOCKED,
        validity=Validity.NOT_EVALUATED,
        reason=exact,
        report=ValidationReport((_issue("c", exact),)),
    )
    exact_dto = present_result(_result({"v": exact_action}), SurfaceLimits(max_string_bytes=4))
    assert exact_dto.actions[0].reason == exact
    assert exact_dto.actions[0].reason_truncated is False

    error = present_error(RuntimeError("abé\U0001f600tail"), SurfaceLimits(max_string_bytes=5))
    assert error.message == "abé"
    assert error.message_truncated is True
    assert error.message.encode("utf-8").decode("utf-8") == error.message


def test_output_reason_bounded_and_receipt_fields() -> None:
    output = OutputArtifact("s", "out", ActionStatus.BLOCKED, None, reason="x" * 20)
    dto = present_result(_result({}, outputs={"s": output}), SurfaceLimits(max_string_bytes=4))
    assert dto.outputs[0].reason == "xxxx"
    assert dto.outputs[0].reason_truncated is True


def test_deterministic_json_dumping() -> None:
    first = present_result(_rich_result())
    second = present_result(_rich_result())
    assert _json(first) == _json(second)
    payload = asdict(first)
    assert json.loads(_json(first)) == json.loads(
        json.dumps(payload, allow_nan=False, sort_keys=True)
    )
    inspection_first = _json(present_inspection(_inspection()))
    inspection_second = _json(present_inspection(_inspection()))
    assert inspection_first == inspection_second
    assert "NaN" not in inspection_first and "Infinity" not in inspection_first


# -- errors ----------------------------------------------------------------------


D5_CODES = [
    "association-resource-denied",
    "association-resource-unavailable",
    "association-language-unsupported",
    "association-language-ambiguous",
    "association-root-evidence-unavailable",
    "association-href-unsupported-scheme",
]


def _partial() -> ResolvedAssociations:
    report = _report()
    xml_model = report.xml_models[0]
    xsd = report.xsd_associations[0]
    stylesheet = report.stylesheets[0]
    validated = ResolvedValidation(
        "association-0001",
        "xsd",
        "main.xsd",
        "https://example.test/main.xsd",
        "urn:example",
        "review",
        {"extra": "yes"},
        AssociationProvenance(
            occurrences=(xml_model, xsd),
            final_uri="https://example.test/main.xsd",
            content_sha256="b" * 64,
            media_type="application/xml",
            root_element="{http://www.w3.org/2001/XMLSchema}schema",
            catalogs=("caller.xml",),
            record_id="catalog:demo/resource/main@1",
        ),
    )
    candidate = ResolvedStylesheetAssociation(
        "association-0002",
        stylesheet,
        "https://example.test/view.xsl",
        True,
        True,
        "c" * 64,
        None,
        StylesheetProvenance(
            occurrence=stylesheet,
            final_uri="https://example.test/view.xsl",
            content_sha256="c" * 64,
            media_type="text/xsl",
            root_element="{http://www.w3.org/1999/XSL/Transform}stylesheet",
            catalogs=(),
            record_id=None,
        ),
    )
    catalog_assoc = ResolvedCatalogAssociation(
        report.catalogs[0],
        "https://example.test/catalogs/main.xml",
        "https://example.test/catalogs/main.xml",
        "d" * 64,
    )
    return ResolvedAssociations(
        report,
        validations=(validated,),
        stylesheets=(candidate,),
        catalogs=(catalog_assoc,),
        provenance=AssociationResolutionProvenance(
            enabled=True,
            document_catalogs=("https://example.test/catalogs/main.xml",),
            mapped_catalogs=("caller.xml",),
        ),
    )


def _resolution_error(code: str) -> AssociationResolutionError:
    report = _report()
    association = report.xml_models[0]
    explicit_location = IssueLocation("explicit.xml", (PathStep("root", 1),))
    try:
        try:
            raise OSError("disk gone")
        except OSError as cause:
            raise AssociationResolutionError(
                code,
                f"failed for {code}",
                report=report,
                partial=_partial(),
                association=association,
                location=explicit_location,
                remediation=_remediation(),
            ) from cause
    except AssociationResolutionError as error:
        return error
    raise AssertionError("unreachable")


@pytest.mark.parametrize("code", D5_CODES)
def test_resolution_error_preserves_specific_code_and_evidence(code: str) -> None:
    dto = present_error(_resolution_error(code))
    assert dto.code == code
    assert dto.code != "association-invalid"
    assert dto.detail_code == code
    assert dto.exit_code == 3
    assert dto.operational is True
    assert dto.error_type == "AssociationResolutionError"
    assert dto.message == f"failed for {code}"
    assert dto.association is not None
    assert dto.association.kind == "xml-model"
    assert dto.association.href == "main.xsd"
    assert dto.location is not None
    assert dto.location.source == "explicit.xml"
    assert dto.association.source_location is not None
    assert dto.association.source_location.source == "input.xml"
    assert dto.remediation is not None
    assert dto.remediation.alternatives == (
        "catalog:demo/provider/alt@1",
        "catalog:demo/provider/other@1",
    )
    assert dto.cause is not None
    assert dto.cause.error_type == "OSError"
    assert dto.cause.message == "disk gone"
    assert dto.report is not None
    assert dto.report.total_associations == 4
    assert dto.report.issues[0].code == "bad-pseudo"
    assert dto.partial is not None
    assert dto.partial.enabled is True
    assert dto.partial.validations[0].id == "association-0001"
    assert dto.partial.validations[0].resolved_uri == "https://example.test/main.xsd"
    assert dto.partial.validations[0].options == (("extra", "yes"),)
    provenance = dto.partial.validations[0].provenance
    assert provenance.final_uri == "https://example.test/main.xsd"
    assert provenance.content_sha256 == "b" * 64
    assert provenance.record_id == "catalog:demo/resource/main@1"
    assert provenance.catalogs == ("caller.xml",)
    assert [item.kind for item in provenance.occurrences] == ["xml-model", "xsd"]
    stylesheet = dto.partial.stylesheets[0]
    assert stylesheet.id == "association-0002"
    assert stylesheet.enabled is True
    assert stylesheet.provenance is not None
    assert stylesheet.provenance.occurrence.href == "view.xsl"
    assert stylesheet.provenance.content_sha256 == "c" * 64
    assert dto.partial.catalogs[0].association.kind == "catalog"
    assert dto.partial.catalogs[0].content_sha256 == "d" * 64
    assert dto.partial.document_catalogs == ("https://example.test/catalogs/main.xml",)
    assert dto.partial.mapped_catalogs == ("caller.xml",)
    assert "SECRET" not in _json(dto)


def test_partial_associations_truncation_totals() -> None:
    error = _resolution_error("association-resource-denied")
    dto = present_error(error, SurfaceLimits(max_associations=0))
    assert dto.partial is not None
    assert dto.partial.validations == ()
    assert dto.partial.total_validations == 1
    assert dto.partial.validations_truncated is True
    assert dto.partial.total_stylesheets == 1
    assert dto.partial.stylesheets_truncated is True
    assert dto.partial.total_catalogs == 1
    assert len(dto.partial.catalogs) == 1
    assert dto.partial.catalogs_truncated is False


def test_resolution_error_without_optional_evidence() -> None:
    dto = present_error(AssociationResolutionError("association-resource-denied", "denied"))
    assert dto.code == "association-resource-denied"
    assert dto.report is None
    assert dto.partial is None
    assert dto.association is None
    assert dto.location is None
    assert dto.remediation is None
    assert dto.cause is None
    assert dto.budget is None and dto.ordinal is None


def test_association_limit_error_preserves_budget_evidence() -> None:
    dto = present_error(AssociationLimitError("max_associations", 2, 3, "xml-model", 7))
    assert dto.code == "association-limit"
    assert dto.code != "association-invalid"
    assert dto.budget == "max_associations"
    assert dto.configured == 2
    assert dto.observed == 3
    assert dto.target == "xml-model"
    assert dto.ordinal == 7
    assert dto.exit_code == 3
    assert dto.operational is True
    assert dto.error_type == "AssociationLimitError"
    bare = present_error(AssociationLimitError("max_candidate_pis", 1024, 1025))
    assert bare.budget == "max_candidate_pis"
    assert bare.target is None
    assert bare.ordinal is None


def test_capability_unavailable_mapping_preserves_remediation() -> None:
    error = CapabilityUnavailable(
        "capability-unavailable",
        "no renderer",
        capabilities=("render.html.pdf",),
        adapter_id=str(PROVIDER_ID),
        remediation=_remediation(),
    )
    dto = present_error(error)
    assert dto.code == "capability-unavailable"
    assert dto.detail_code == "capability-unavailable"
    assert dto.exit_code == 3
    assert dto.adapter_id == str(PROVIDER_ID)
    assert dto.capabilities == ("render.html.pdf",)
    assert dto.remediation is not None
    assert dto.remediation.alternatives[0] == "catalog:demo/provider/alt@1"
    assert dto.remediation.documentation_links == ("https://example.test/providers",)


def test_route_and_plan_error_mapping() -> None:
    blocked = present_error(
        RoutePlanningError("route-blocked", "blocked", remediation=_remediation())
    )
    assert blocked.code == "route-blocked"
    assert blocked.detail_code == "route-blocked"
    assert blocked.exit_code == 3
    assert blocked.remediation is not None
    assert blocked.remediation.summary.startswith("Install")
    chain = present_error(RoutePlanningError("transform-chain-invalid", "wrong order"))
    assert chain.code == "transform-chain-invalid"
    assert chain.detail_code == "transform-chain-invalid"
    assert chain.exit_code == 3
    plan = present_error(PlanDefinitionError("bad graph"))
    assert plan.code == "plan-invalid"
    assert plan.detail_code == "plan-definition-error"
    assert plan.exit_code == 3


def test_pipeline_execution_error_preserves_partial_result_and_cause() -> None:
    result = _rich_result(Validity.INVALID)
    cause = CapabilityUnavailable(
        "capability-unavailable", "no renderer", remediation=_remediation()
    )
    error = PipelineExecutionError("t", result, cause, _remediation())
    dto = present_error(error, native_handle="native://error")
    assert dto.code == "operational-error"
    assert dto.detail_code == "pipeline-execution-error"
    assert dto.action_id == "t"
    assert dto.native_handle == "native://error"
    assert dto.partial_result is not None
    assert dto.partial_result.partial is True
    assert dto.partial_result.validity == "invalid"
    assert [item.node_id for item in dto.partial_result.actions] == ["z-action", "a-action"]
    assert dto.cause is not None
    assert dto.cause.code == "capability-unavailable"
    assert dto.cause.remediation is not None
    assert dto.remediation is not None
    assert dto.remediation.alternatives == _remediation().alternatives

    destination = present_error(DestinationError("out", result, cause))
    assert destination.detail_code == "destination-error"
    assert destination.code == "operational-error"


def test_catalog_and_resource_error_mapping() -> None:
    lock = present_error(CatalogLockError("stale lock", pointer="/locks/0"))
    assert lock.code == "lock-stale"
    assert lock.detail_code == "catalog-lock-error"
    assert lock.pointer == "/locks/0"
    assert lock.path == ()
    changed = present_error(ResourceVerificationError("digest changed", remediation=_remediation()))
    assert changed.code == "resource-changed"
    assert changed.detail_code == "resource-verification-error"
    assert changed.remediation is not None
    denied = present_error(ResourceUnavailable("missing", remediation=_remediation()))
    assert denied.code == "resource-denied"
    assert denied.detail_code == "resource-unavailable"
    limited = present_error(ResourceLimitError("too large"))
    assert limited.code == "output-limit"
    assert limited.detail_code == "resource-limit"
    identity = present_error(CatalogIdentityError("bad id", pointer="/name", path=("formats", 0)))
    assert identity.code == "operational-error"
    assert identity.detail_code == "CatalogIdentityError"
    assert identity.pointer == "/name"
    assert identity.path == ("formats", 0)


def test_adapter_selection_and_validation_error_mapping() -> None:
    adapter = present_error(
        AdapterExecutionError("bad shape", adapter_id="test.adapter", reason="shape")
    )
    assert adapter.code == "operational-error"
    assert adapter.reason == "shape"
    assert adapter.detail_code == "shape"
    assert adapter.adapter_id == "test.adapter"
    assert adapter.expected is None
    assert adapter.actual is None
    selection = present_error(
        SelectionError("compile failed", reason="compile", expression="x" * 30, action_id="sel"),
        SurfaceLimits(max_string_bytes=4),
    )
    assert selection.code == "operational-error"
    assert selection.reason == "compile"
    assert selection.expression == "xxxx"
    assert selection.expression_truncated is True
    assert selection.adapter_id is None
    assert selection.expected is None
    assert selection.actual is None
    cardinality = present_error(
        SelectionError(
            "cardinality failed",
            reason="cardinality",
            expression="/root/item",
            action_id="sel",
            expected="one",
            actual=2,
        )
    )
    assert cardinality.code == "operational-error"
    assert cardinality.reason == "cardinality"
    assert cardinality.detail_code == "cardinality"
    assert cardinality.adapter_id is None
    assert cardinality.expected == "one"
    assert cardinality.actual == 2
    assert cardinality.action_id == "sel"
    invalid = present_error(ValidationError("completed invalid", LegacyValidationReport()))
    assert invalid.code == "invalid"
    assert invalid.exit_code == 1
    assert invalid.operational is False


def test_generic_and_coded_error_mapping() -> None:
    generic = present_error(RuntimeError("boom"))
    assert generic.code == "operational-error"
    assert generic.detail_code is None
    assert generic.error_type == "RuntimeError"
    assert generic.message == "boom"
    assert generic.exit_code == 3
    coded = present_error(_CodedError("ambiguous", "ambiguous-format"))
    assert coded.code == "ambiguous-format"
    assert coded.detail_code == "ambiguous-format"
    assert coded.exit_code == 2
    assert coded.operational is False
    bad_text = present_error(_BadStr())
    assert bad_text.message == "_BadStr"
    forged = RuntimeError("x")
    forged.remediation = "not-a-remediation"  # type: ignore[attr-defined]
    forged.pointer = 5  # type: ignore[attr-defined]
    forged.path = "not-a-path"  # type: ignore[attr-defined]
    dto = present_error(forged)
    assert dto.remediation is None
    assert dto.pointer is None
    assert dto.path == ()
    forged.path = (object(),)  # type: ignore[attr-defined]
    assert present_error(forged).path == ()


def test_cause_chain_depth_is_bounded() -> None:
    errors = [ValueError(f"level-{index}") for index in range(8)]
    for current, following in pairwise(errors):
        current.__cause__ = following
    dto = present_error(errors[0])
    depth = 0
    cursor = dto
    while cursor.cause is not None:
        depth += 1
        cursor = cursor.cause
    assert depth == 4
    assert cursor.cause is None
    assert dto.cause.message == "level-1"


def test_error_with_explicit_cause_attribute_preferred_over_dunder() -> None:
    result = _result({})
    explicit = ValueError("explicit cause")
    error = PipelineExecutionError("a", result, explicit)
    error.__cause__ = RuntimeError("dunder cause")
    dto = present_error(error)
    assert dto.cause is not None
    assert dto.cause.message == "explicit cause"


# -- input validation -------------------------------------------------------------


def test_present_functions_reject_wrong_types() -> None:
    with pytest.raises(TypeError, match="inspection"):
        present_inspection(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="limits"):
        present_inspection(_inspection(), limits=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="routes"):
        present_routes(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="plan"):
        present_plan(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="result"):
        present_result(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="error"):
        present_error("boom")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="artifact_handles"):
        present_result(_result({}), artifact_handles=[("a", "b")])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="artifact_handles"):
        present_result(_result({}), artifact_handles={1: "handle"})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="artifact_handles"):
        present_result(_result({}), artifact_handles={"sink": ""})
    with pytest.raises(TypeError, match="native_handle"):
        present_error(RuntimeError("x"), native_handle=5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="native_handles"):
        present_result(_result({}), native_handles={"action": ""})


def test_unknown_association_member_rejected() -> None:
    report = AssociationReport(associations=(object(),))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="association"):
        present_inspection(_inspection(report=report))


def test_forged_plan_node_rejected() -> None:
    plan = _route_plan()
    forged = object.__new__(type(plan))
    bogus = type("BogusNode", (), {"id": "bogus", "kind": "bogus"})()
    object.__setattr__(forged, "nodes", {"bogus": bogus})
    object.__setattr__(forged, "terminal", "bogus")
    object.__setattr__(forged, "identity", "hash")
    with pytest.raises(TypeError, match="plan node"):
        present_plan(forged)


def test_action_cause_without_code_attribute() -> None:
    class _PlainCause(Exception):
        pass

    action = _action(
        "v",
        ActionStatus.FAILED,
        validity=Validity.NOT_EVALUATED,
        reason="failed",
        cause=_PlainCause("plain failure"),
    )
    dto = present_result(_result({"v": action}))
    assert dto.actions[0].cause_code is None
    assert dto.actions[0].cause_type == "_PlainCause"
    assert dto.actions[0].cause_message == "plain failure"

    coded = _action(
        "v",
        ActionStatus.FAILED,
        validity=Validity.NOT_EVALUATED,
        reason="failed",
        cause=_CodedError("coded failure", 9),
    )
    coded_dto = present_result(_result({"v": coded}))
    assert coded_dto.actions[0].cause_code is None
