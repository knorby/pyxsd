"""Validity combinators, explicit skipping, and capability fallback."""

from __future__ import annotations

import pytest

from pyxsd.pipeline import (
    ActionStatus,
    AdapterContext,
    AdapterInput,
    BindingView,
    CallableTransform,
    CapabilityUnavailable,
    FallbackAttempt,
    PipelineExecutionError,
    PlanBuilder,
    ProcessingPlan,
    Remediation,
    ValidatedXdmView,
    ValidationIssue,
    ValidationLocation,
    ValidationOutcome,
    ValidationReport,
    Validity,
    XPathSelector,
)
from pyxsd.pipeline.executor import execute_plan
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.schemaless import JsonParseError


class _ScriptedValidator:
    """Return one scripted outcome, or raise one scripted exception."""

    adapter_id = "test.scripted"
    config_digest = None

    def __init__(self, outcome, *, report=None, native_report=None, view=None) -> None:
        self.outcome = outcome
        self.report = ValidationReport() if report is None else report
        self.native_report = native_report
        self.view = view
        self.calls = 0
        self.inputs: list[AdapterInput] = []

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        self.calls += 1
        self.inputs.append(input)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return ValidationOutcome(
            self.outcome,
            self.report,
            native_report=self.native_report,
            validated_view=self.view,
            occurrence=input.occurrence,
        )


class _ScriptedBinder:
    """Bind with a scripted validity, mirroring the source validation."""

    adapter_id = "test.scripted-bind"
    config_digest = None

    def __init__(self, validity: Validity) -> None:
        self.validity = validity
        self.calls = 0

    def bind(self, input: AdapterInput, context: AdapterContext) -> BindingView:
        self.calls += 1
        return BindingView(
            context.action_id, object(), self.validity, "b-check", validated_view=input.view
        )


class _NeverCalledValidator:
    """Fail if a zero-occurrence action calls its adapter."""

    adapter_id = "test.never"
    config_digest = None

    def validate(self, input: AdapterInput, context: AdapterContext) -> ValidationOutcome:
        pytest.fail("zero occurrences must not reach the adapter")


class _FailingImporter:
    adapter_id = "test.failing-importer"
    config_digest = None

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.calls = 0

    def import_occurrence(self, occurrence, context) -> object:
        self.calls += 1
        raise self.error


def _issue(code: str, message: str) -> ValidationIssue:
    return ValidationIssue(code, message, location=ValidationLocation())


def _group_plan(mode: str, outcomes: list[object]) -> ProcessingPlan:
    builder = PlanBuilder()
    for node_id, outcome in zip(("a", "b"), outcomes, strict=True):
        builder.validate(node_id, source="input", using=_ScriptedValidator(outcome))
    getattr(builder, mode)("g", children=["a", "b"])
    return builder.build("g")


def _empty_plan(mode: str, extra: object | None = None) -> ProcessingPlan:
    builder = PlanBuilder()
    builder.select("empty", source="input", selector=XPathSelector("/root/missing"))
    builder.validate("e", source="empty", using=_NeverCalledValidator())
    children = ["e"]
    if extra is not None:
        builder.validate("x", source="input", using=_ScriptedValidator(extra))
        children.append("x")
    getattr(builder, mode)("g", children=children)
    return builder.build("g")


def _fallback_plan(
    outcomes: list[object],
    *,
    codes: tuple[str, ...] = ("missing",),
    capabilities: tuple[str, ...] = ("pdf",),
) -> ProcessingPlan:
    builder = PlanBuilder()
    for node_id, outcome in zip(("a", "b"), outcomes, strict=True):
        builder.validate(node_id, source="input", using=_ScriptedValidator(outcome))
    builder.capability_fallback(
        "f",
        alternatives=["a", "b"],
        codes=list(codes),
        capabilities=list(capabilities),
    )
    return builder.build("f")


@pytest.mark.parametrize(
    ("mode", "outcomes", "expected", "executed"),
    [
        ("all", [Validity.INVALID, Validity.VALID], Validity.INVALID, ["a", "b"]),
        ("all", [Validity.VALID, Validity.VALID], Validity.VALID, ["a", "b"]),
        ("any", [Validity.INVALID, Validity.VALID], Validity.VALID, ["a", "b"]),
        ("any", [Validity.INVALID, Validity.INVALID], Validity.INVALID, ["a", "b"]),
        ("first_valid", [Validity.VALID, Validity.INVALID], Validity.VALID, ["a"]),
        ("first_valid", [Validity.INVALID, Validity.VALID], Validity.VALID, ["a", "b"]),
        ("first_valid", [Validity.INVALID, Validity.INVALID], Validity.INVALID, ["a", "b"]),
    ],
)
def test_invalid_combinator_matrix(mode, outcomes, expected, executed, source_document):
    result = execute_plan(_group_plan(mode, outcomes), source_document)

    assert result.validity is expected
    assert result.execution_order == tuple(executed)
    assert result.actions["g"].validity is expected
    assert result.actions["g"].status is ActionStatus.EXECUTED


@pytest.mark.parametrize(
    ("mode", "extra", "expected"),
    [
        ("all", Validity.VALID, Validity.NOT_EVALUATED),
        ("all", Validity.INVALID, Validity.INVALID),
        ("all", None, Validity.NOT_EVALUATED),
        ("any", Validity.INVALID, Validity.INVALID),
        ("any", Validity.VALID, Validity.VALID),
        ("any", None, Validity.NOT_EVALUATED),
        ("first_valid", Validity.VALID, Validity.VALID),
        ("first_valid", Validity.INVALID, Validity.INVALID),
        ("first_valid", None, Validity.NOT_EVALUATED),
    ],
)
def test_combinators_handle_not_evaluated_children(mode, extra, expected, source_document):
    result = execute_plan(_empty_plan(mode, extra), source_document)

    assert result.actions["e"].validity is Validity.NOT_EVALUATED
    assert result.actions["e"].status is ActionStatus.EXECUTED
    assert result.validity is expected
    assert "e" not in result.execution_order


def test_any_does_not_hide_operational_failure_after_valid_sibling(source_document):
    failure = CapabilityUnavailable("pdf", "no PDF evaluator")
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(_group_plan("any", [Validity.VALID, failure]), source_document)

    assert caught.value.partial_result.actions["a"].validity is Validity.VALID
    assert caught.value.action_id == "b"
    assert caught.value.cause is failure
    assert caught.value.__cause__ is failure
    failed = caught.value.partial_result.actions["b"]
    assert failed.status is ActionStatus.FAILED
    assert failed.cause is failure
    assert "no PDF evaluator" in (failed.reason or "")
    assert caught.value.partial_result.execution_order == ("a", "b")
    assert caught.value.remediation is None


def test_first_valid_marks_later_children_skipped(source_document):
    result = execute_plan(
        _group_plan("first_valid", [Validity.VALID, Validity.INVALID]), source_document
    )

    assert result.execution_order == ("a",)
    skipped = result.actions["b"]
    assert skipped.status is ActionStatus.SKIPPED
    assert skipped.validity is Validity.NOT_EVALUATED
    assert skipped.reason is not None
    assert "short-circuited" in skipped.reason
    assert "'g'" in skipped.reason
    assert result.actions["g"].validity is Validity.VALID


@pytest.mark.parametrize(
    ("source_validity", "expected"),
    [(Validity.INVALID, Validity.INVALID), (Validity.VALID, Validity.VALID)],
)
def test_group_verdict_counts_validation_reached_through_bind(
    source_document, source_validity, expected
):
    calls: list[object] = []
    view = ValidatedXdmView("b-check", source_document.tree, source_document.provenance)
    builder = PlanBuilder()
    builder.validate(
        "b-check", source="input", using=_ScriptedValidator(source_validity, view=view)
    )
    builder.validate("a-check", source="input", using=_ScriptedValidator(Validity.VALID))
    builder.bind("bound", using=_ScriptedBinder(source_validity), source="b-check")
    builder.all("g", children=["bound", "a-check"])
    builder.transform(
        "render",
        source="input",
        using=CallableTransform(
            lambda value: (
                calls.append(value)
                or value.document.replace_xdm(value.document.xdm, action_id="render")
            )
        ),
        require_valid=False,
    )
    builder.gate("gate1", action="g", transform="render")
    result = execute_plan(builder.build("render"), source_document)

    assert result.actions["g"].validity is expected
    assert result.validity is expected
    if expected is Validity.VALID:
        assert result.actions["render"].status is ActionStatus.EXECUTED
        assert calls
    else:
        assert result.actions["render"].status is ActionStatus.BLOCKED
        assert calls == []


def test_group_report_merges_children_in_executed_order(source_document):
    first_issue = _issue("first", "first")
    second_issue = _issue("second", "second")
    native_first = object()
    native_second = object()
    builder = PlanBuilder()
    builder.validate(
        "a",
        source="input",
        using=_ScriptedValidator(
            Validity.VALID,
            report=ValidationReport([first_issue]),
            native_report=native_first,
        ),
    )
    builder.validate(
        "b",
        source="input",
        using=_ScriptedValidator(
            Validity.VALID,
            report=ValidationReport([second_issue]),
            native_report=native_second,
        ),
    )
    builder.all("g", children=["b", "a"])
    result = execute_plan(builder.build("g"), source_document)

    assert result.execution_order == ("b", "a")
    assert result.report.issues == (second_issue, first_issue)
    assert result.actions["g"].report.issues == (second_issue, first_issue)
    assert result.actions["a"].report.issues == (first_issue,)
    assert result.native_reports["a"][0] is native_first
    assert result.native_reports["b"][0] is native_second


def test_shared_node_runs_once_for_every_reader(source_document):
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/invoice"))
    first = _ScriptedValidator(Validity.VALID)
    second = _ScriptedValidator(Validity.VALID)
    builder.validate("a", source="s", using=first)
    builder.validate("b", source="s", using=second)
    builder.all("g", children=["a", "b"])
    result = execute_plan(builder.build("g"), source_document)

    assert result.execution_order == ("s", "a", "b")
    assert first.calls == 1
    assert second.calls == 1
    assert first.inputs[0].occurrence is second.inputs[0].occurrence
    assert len(result.actions["s"].occurrences) == 1


def test_fallback_allowed_codes_attempts_in_order_and_selects_a_valid_alternative(source_document):
    failure = CapabilityUnavailable("missing", "no evaluator", capabilities=("pdf",))
    result = execute_plan(_fallback_plan([failure, Validity.VALID]), source_document)

    assert result.validity is Validity.VALID
    assert result.execution_order == ("a", "b")
    fallback = result.actions["f"]
    assert fallback.status is ActionStatus.EXECUTED
    assert fallback.validity is Validity.VALID
    assert fallback.attempts == (
        FallbackAttempt("a", ("missing",)),
        FallbackAttempt("b", ()),
    )
    assert result.actions["a"].status is ActionStatus.FAILED
    assert result.actions["a"].cause is failure
    assert list(result.actions) == ["a", "b", "f"]


def test_fallback_first_alternative_is_recorded_as_selected(source_document):
    result = execute_plan(_fallback_plan([Validity.VALID, Validity.INVALID]), source_document)

    assert result.execution_order == ("a",)
    assert result.actions["f"].attempts == (FallbackAttempt("a", ()),)
    assert list(result.actions) == ["a", "f"]
    assert "b" not in result.actions


def test_fallback_selects_an_invalid_alternative_and_carries_its_evidence(source_document):
    failure = CapabilityUnavailable("missing", "no evaluator", capabilities=("pdf",))
    issue = _issue("invalid", "invalid")
    native = object()
    report = ValidationReport([issue])
    view = ValidatedXdmView("b", source_document.tree, source_document.provenance)
    builder = PlanBuilder()
    builder.validate("a", source="input", using=_ScriptedValidator(failure))
    builder.validate(
        "b",
        source="input",
        using=_ScriptedValidator(Validity.INVALID, report=report, native_report=native, view=view),
    )
    builder.capability_fallback(
        "f", alternatives=["a", "b"], codes=["missing"], capabilities=["pdf"]
    )
    result = execute_plan(builder.build("f"), source_document)

    fallback = result.actions["f"]
    assert result.validity is Validity.INVALID
    assert fallback.validity is Validity.INVALID
    assert fallback.report is result.actions["b"].report
    assert fallback.report == report
    assert fallback.native_reports == (native,)
    assert fallback.views == (view,)
    assert fallback.attempts == (
        FallbackAttempt("a", ("missing",)),
        FallbackAttempt("b", ()),
    )
    assert result.report.issues == (issue,)


def test_fallback_denied_code_is_not_caught(source_document):
    failure = CapabilityUnavailable("other", "other", capabilities=("pdf",))
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(_fallback_plan([failure, Validity.VALID]), source_document)

    assert caught.value.action_id == "a"
    assert caught.value.cause is failure
    assert caught.value.partial_result.actions["a"].status is ActionStatus.FAILED
    assert caught.value.partial_result.execution_order == ("a",)
    assert "b" not in caught.value.partial_result.execution_order


def test_fallback_matching_code_with_other_capability_is_not_caught(source_document):
    failure = CapabilityUnavailable("missing", "no evaluator", capabilities=("image",))
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(_fallback_plan([failure, Validity.VALID]), source_document)

    assert caught.value.action_id == "a"
    assert caught.value.cause is failure
    assert "b" not in caught.value.partial_result.execution_order


def test_fallback_does_not_catch_a_policy_refusal(source_document):
    denial = ResourcePolicyError("denied")
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(_fallback_plan([denial, Validity.VALID]), source_document)

    assert caught.value.action_id == "a"
    assert caught.value.cause is denial
    assert "b" not in caught.value.partial_result.execution_order


def test_fallback_exhaustion_raises_with_the_last_cause_and_remediation(source_document):
    first = CapabilityUnavailable("missing", "first", capabilities=("pdf",))
    remedy = Remediation("install a PDF evaluator", capabilities=("pdf",))
    second = CapabilityUnavailable("missing", "second", capabilities=("pdf",), remediation=remedy)
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(_fallback_plan([first, second]), source_document)

    assert caught.value.action_id == "f"
    assert caught.value.cause is second
    assert caught.value.__cause__ is second
    assert caught.value.remediation is remedy
    failed = caught.value.partial_result.actions["f"]
    assert failed.status is ActionStatus.FAILED
    assert failed.cause is second
    assert failed.attempts == (
        FallbackAttempt("a", ("missing",)),
        FallbackAttempt("b", ("missing",)),
    )
    assert caught.value.partial_result.execution_order == ("a", "b")


def test_fallback_exhaustion_keeps_nested_alternative_records(source_document):
    first = CapabilityUnavailable("missing", "first", capabilities=("pdf",))
    second = CapabilityUnavailable("missing", "second", capabilities=("pdf",))
    builder = PlanBuilder()
    builder.validate("a", source="input", using=_ScriptedValidator(first))
    builder.all("g1", children=["a"])
    builder.validate("b", source="input", using=_ScriptedValidator(second))
    builder.all("g2", children=["b"])
    builder.capability_fallback(
        "f", alternatives=["g1", "g2"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document)

    assert caught.value.action_id == "f"
    assert caught.value.cause is second
    assert caught.value.__cause__ is second
    partial = caught.value.partial_result
    assert list(partial.actions) == ["a", "g1", "b", "g2", "f"]
    for node_id in ("a", "g1", "b", "g2", "f"):
        assert partial.actions[node_id].status is ActionStatus.FAILED
    assert partial.actions["a"].cause is first
    assert partial.actions["g1"].cause is first
    assert partial.actions["f"].attempts == (
        FallbackAttempt("g1", ("missing",)),
        FallbackAttempt("g2", ("missing",)),
    )
    assert partial.execution_order == ("a", "b")


def test_fallback_validity_counts_in_overall_validity(source_document):
    failure = CapabilityUnavailable("missing", "no evaluator", capabilities=("pdf",))
    result = execute_plan(_fallback_plan([failure, Validity.INVALID]), source_document)

    assert result.actions["f"].validity is Validity.INVALID
    assert result.validity is Validity.INVALID


def test_group_children_count_only_through_their_group(source_document):
    result = execute_plan(_group_plan("any", [Validity.INVALID, Validity.VALID]), source_document)

    assert result.actions["a"].validity is Validity.INVALID
    assert result.actions["b"].validity is Validity.VALID
    assert result.actions["g"].validity is Validity.VALID
    assert result.validity is Validity.VALID


def test_shared_failed_dependency_runs_once_and_feeds_both_attempts(source_document):
    failure = CapabilityUnavailable("missing", "no evaluator", capabilities=("pdf",))
    shared = _ScriptedValidator(failure)
    first = _ScriptedValidator(Validity.VALID)
    second = _ScriptedValidator(Validity.VALID)
    builder = PlanBuilder()
    builder.validate("p", source="input", using=shared)
    builder.validate("a", source="p", using=first)
    builder.validate("b", source="p", using=second)
    builder.capability_fallback(
        "f", alternatives=["a", "b"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document)

    assert shared.calls == 1
    assert first.calls == 0
    assert second.calls == 0
    assert caught.value.action_id == "f"
    assert caught.value.cause is failure
    partial = caught.value.partial_result
    assert partial.actions["p"].status is ActionStatus.FAILED
    assert partial.actions["p"].cause is failure
    assert partial.execution_order == ("p",)
    assert partial.actions["f"].attempts == (
        FallbackAttempt("a", ("missing",)),
        FallbackAttempt("b", ("missing",)),
    )
    assert list(partial.actions) == ["p", "f"]


def test_fallback_abort_preserves_earlier_attempts_and_failed_leaves(source_document):
    capability = CapabilityUnavailable("missing", "no evaluator", capabilities=("pdf",))
    denial = ResourcePolicyError("denied")
    builder = PlanBuilder()
    builder.validate("a", source="input", using=_ScriptedValidator(capability))
    builder.validate("b", source="input", using=_ScriptedValidator(denial))
    builder.capability_fallback(
        "f", alternatives=["a", "b"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document)

    assert caught.value.action_id == "b"
    assert caught.value.cause is denial
    partial = caught.value.partial_result
    assert partial.actions["a"].status is ActionStatus.FAILED
    assert partial.actions["b"].status is ActionStatus.FAILED
    assert partial.actions["f"].attempts == (FallbackAttempt("a", ("missing",)),)
    assert partial.execution_order == ("a", "b")
    assert list(partial.actions) == ["a", "b", "f"]


def test_fallback_abort_by_parse_error_keeps_attempts_and_stops(source_document):
    capability = CapabilityUnavailable("missing", "no evaluator", capabilities=("pdf",))
    parse_error = JsonParseError("bad json")
    first = _ScriptedValidator(capability)
    second = _ScriptedValidator(Validity.VALID)
    third = _ScriptedValidator(Validity.VALID)
    importer = _FailingImporter(parse_error)
    builder = PlanBuilder()
    builder.select("s", source="input", selector=XPathSelector("/invoice"))
    builder.import_occurrences("i", source="s", using=importer)
    builder.validate("a", source="input", using=first)
    builder.validate("b", source="i", using=second)
    builder.validate("c", source="input", using=third)
    builder.capability_fallback(
        "f", alternatives=["a", "b", "c"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document)

    assert caught.value.action_id == "i"
    assert caught.value.cause is parse_error
    assert importer.calls == 1
    assert second.calls == third.calls == 0
    partial = caught.value.partial_result
    assert partial.actions["a"].status is ActionStatus.FAILED
    assert partial.actions["i"].status is ActionStatus.FAILED
    assert partial.actions["f"].attempts == (FallbackAttempt("a", ("missing",)),)
    assert "c" not in partial.execution_order
    assert list(partial.actions) == ["a", "s", "i", "f"]


def test_fallback_abort_by_programming_error_keeps_attempts_and_stops(source_document):
    capability = CapabilityUnavailable("missing", "no evaluator", capabilities=("pdf",))
    bug = TypeError("bug")
    first = _ScriptedValidator(capability)
    second = _ScriptedValidator(bug)
    third = _ScriptedValidator(Validity.VALID)
    builder = PlanBuilder()
    builder.validate("a", source="input", using=first)
    builder.validate("b", source="input", using=second)
    builder.validate("c", source="input", using=third)
    builder.capability_fallback(
        "f", alternatives=["a", "b", "c"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document)

    assert caught.value.action_id == "b"
    assert caught.value.cause is bug
    assert third.calls == 0
    partial = caught.value.partial_result
    assert partial.actions["a"].status is ActionStatus.FAILED
    assert partial.actions["b"].status is ActionStatus.FAILED
    assert partial.actions["f"].attempts == (FallbackAttempt("a", ("missing",)),)
    assert "c" not in partial.execution_order
    assert list(partial.actions) == ["a", "b", "f"]


def test_failed_group_is_recorded_between_leaf_and_aborting_fallback(source_document):
    failure = ResourcePolicyError("denied")
    second = _ScriptedValidator(Validity.VALID)
    builder = PlanBuilder()
    builder.validate("a", source="input", using=_ScriptedValidator(failure))
    builder.all("g", children=["a"])
    builder.validate("b", source="input", using=second)
    builder.capability_fallback(
        "f", alternatives=["g", "b"], codes=["missing"], capabilities=["pdf"]
    )
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("f"), source_document)

    partial = caught.value.partial_result
    assert list(partial.actions) == ["a", "g", "f"]
    for node_id in ("a", "g", "f"):
        assert partial.actions[node_id].status is ActionStatus.FAILED
    assert partial.actions["a"].cause is failure
    assert partial.actions["g"].cause is failure
    assert partial.actions["f"].cause is failure
    assert second.calls == 0


def test_failed_group_survives_a_matching_fallback(source_document):
    capability = CapabilityUnavailable("missing", "no evaluator", capabilities=("pdf",))
    second = _ScriptedValidator(Validity.VALID)
    builder = PlanBuilder()
    builder.validate("a", source="input", using=_ScriptedValidator(capability))
    builder.all("g", children=["a"])
    builder.validate("b", source="input", using=second)
    builder.capability_fallback(
        "f", alternatives=["g", "b"], codes=["missing"], capabilities=["pdf"]
    )
    result = execute_plan(builder.build("f"), source_document)

    assert list(result.actions) == ["a", "g", "b", "f"]
    assert result.actions["a"].status is ActionStatus.FAILED
    assert result.actions["g"].status is ActionStatus.FAILED
    assert result.actions["g"].cause is capability
    assert result.actions["f"].status is ActionStatus.EXECUTED
    assert result.actions["f"].validity is Validity.VALID
    assert result.actions["f"].attempts == (
        FallbackAttempt("g", ("missing",)),
        FallbackAttempt("b", ()),
    )
    assert second.calls == 1


def test_enclosing_group_records_its_own_failure(source_document):
    failure = ResourcePolicyError("denied")
    builder = PlanBuilder()
    builder.validate("a", source="input", using=_ScriptedValidator(failure))
    builder.all("g", children=["a"])
    builder.all("outer", children=["g"])
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(builder.build("outer"), source_document)

    partial = caught.value.partial_result
    assert list(partial.actions) == ["a", "g", "outer"]
    for node_id in ("a", "g", "outer"):
        assert partial.actions[node_id].status is ActionStatus.FAILED
    assert partial.actions["g"].cause is failure
    assert partial.actions["outer"].cause is failure
