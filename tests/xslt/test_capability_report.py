"""Synthetic contracts for the declarative XSLT capability matrix.

The capability matrix is evidence, not a scoreboard: a supported claim needs
every selected case to pass, a partial claim needs both passing and non-passing
selected cases, and an unsupported claim needs explicit negative evidence.
These tests pin those rules, the deterministic Markdown rendering, and the
generator's write/check behaviour without measuring the real corpus.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

import pytest
from tests import report_xslt_capabilities as report_module
from tests.xslt.capabilities import (
    CAPABILITIES,
    Capability,
    CapabilityError,
    CapabilityEvidence,
    Status,
    measure_capabilities,
    render_matrix,
    summarize,
    validate_capabilities,
    validate_evidence,
)
from tests.xslt.dispositions import Disposition, DispositionError
from tests.xslt.model import TestCase
from tests.xslt.outcomes import CaseResult, Outcome
from tests.xslt.suite import SuiteProfile

REF = "https://www.w3.org/TR/xslt-30/"


def test_json_capability_selects_positive_conversion_evidence() -> None:
    entries = [entry for entry in CAPABILITIES if entry.feature == "JSON conversion functions"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry.profiles == ("xslt30",)
    assert entry.status == "supported"
    assert {case.split("/")[0] for case in entry.selection} == {"json-to-xml", "xml-to-json"}
    assert "bounded" in entry.limitations


def make_cap(
    feature: str = "Feature",
    *,
    status: str = "supported",
    profiles: tuple[str, ...] = ("xslt30",),
    selection: tuple[str, ...] = ("case/a",),
    limitations: str = "Bounded evidence probe.",
    reference: str = REF,
) -> Capability:
    return Capability(
        feature,
        profiles,
        cast(Status, status),
        selection,
        limitations,
        reference,
    )


def result(
    name: str,
    outcome: Outcome,
    *,
    expected: str | None = None,
    actual: str | None = None,
    coverage: tuple[str, ...] = (),
) -> CaseResult:
    return CaseResult(
        outcome,
        name=name,
        expected_error_code=expected,
        actual_error_code=actual,
        coverage=frozenset(coverage),
    )


def passing_evidence(cap: Capability) -> CapabilityEvidence:
    return CapabilityEvidence(
        cap,
        tuple(
            (profile, result(case_id, Outcome.PASS))
            for profile in cap.profiles
            for case_id in cap.selection
        ),
    )


def mixed_evidence(cap: Capability) -> CapabilityEvidence:
    return CapabilityEvidence(
        cap,
        tuple(
            (profile, result(case_id, Outcome.PASS if index == 0 else Outcome.FAIL))
            for profile in cap.profiles
            for index, case_id in enumerate(cap.selection)
        ),
    )


def failing_evidence(cap: Capability) -> CapabilityEvidence:
    return CapabilityEvidence(
        cap,
        tuple(
            (profile, result(case_id, Outcome.FAIL))
            for profile in cap.profiles
            for case_id in cap.selection
        ),
    )


def replace_result(
    evidence: CapabilityEvidence,
    profile: str,
    case_id: str,
    outcome: Outcome,
    *,
    expected: str | None = None,
    actual: str | None = None,
    coverage: tuple[str, ...] = (),
) -> CapabilityEvidence:
    return CapabilityEvidence(
        evidence.capability,
        tuple(
            (
                name,
                result(
                    case_id,
                    outcome,
                    expected=expected,
                    actual=actual,
                    coverage=coverage,
                )
                if name == profile and item.name == case_id
                else item,
            )
            for name, item in evidence.results
        ),
    )


def case_map(*names: str) -> dict[str, TestCase]:
    return {name: cast(TestCase, SimpleNamespace(name=name)) for name in names}


def profile_map(*names: str) -> dict[str, SuiteProfile]:
    return {name: cast(SuiteProfile, SimpleNamespace(name=name)) for name in names}


def passing_runner(
    cases: Sequence[TestCase],
    profile: SuiteProfile,
    timeout: float,
) -> tuple[CaseResult, ...]:
    return tuple(result(case.name, Outcome.PASS) for case in cases)


# ---------------------------------------------------------------- claims


def test_supported_claim_accepts_all_passing_selected_cases() -> None:
    cap = make_cap()

    validate_evidence(passing_evidence(cap))


@pytest.mark.parametrize(
    "outcome",
    [
        Outcome.FAIL,
        Outcome.ADAPTER_GAP,
        Outcome.TIMEOUT,
        Outcome.UNSUPPORTED_FEATURE,
        Outcome.NOT_APPLICABLE,
        Outcome.CORPUS_DISPUTE,
    ],
)
def test_supported_claim_rejects_every_non_pass(outcome: Outcome) -> None:
    cap = make_cap()
    evidence = replace_result(passing_evidence(cap), "xslt30", "case/a", outcome)

    with pytest.raises(CapabilityError, match="supported requires every selected case to pass"):
        validate_evidence(evidence)


def test_wrong_error_code_is_not_a_pass() -> None:
    cap = make_cap()
    evidence = replace_result(
        passing_evidence(cap),
        "xslt30",
        "case/a",
        Outcome.WRONG_ERROR_CODE,
        expected="XTTE0001",
        actual="XTTE0002",
    )

    with pytest.raises(CapabilityError, match="supported requires every selected case to pass"):
        validate_evidence(evidence)
    assert summarize(evidence).wrong_error_code == 1


def test_timeout_is_not_supported_evidence() -> None:
    cap = make_cap()
    evidence = replace_result(passing_evidence(cap), "xslt30", "case/a", Outcome.TIMEOUT)

    with pytest.raises(CapabilityError, match="supported requires every selected case to pass"):
        validate_evidence(evidence)
    assert summarize(evidence).timeout == 1


def test_partial_claim_accepts_passing_and_non_passing_selection() -> None:
    cap = make_cap(status="partial", selection=("case/a", "case/b"))

    validate_evidence(mixed_evidence(cap))


def test_partial_claim_rejects_no_passing_case() -> None:
    cap = make_cap(status="partial", selection=("case/a", "case/b"))

    with pytest.raises(CapabilityError, match="partial requires at least one passing"):
        validate_evidence(failing_evidence(cap))


def test_partial_claim_rejects_an_all_passing_selection() -> None:
    cap = make_cap(status="partial", selection=("case/a", "case/b"))

    with pytest.raises(CapabilityError, match="partial requires a measured non-passing"):
        validate_evidence(passing_evidence(cap))


def test_partial_claim_allows_a_timeout_limitation() -> None:
    cap = make_cap(status="partial", selection=("case/a", "case/b"))
    evidence = replace_result(mixed_evidence(cap), "xslt30", "case/b", Outcome.TIMEOUT)

    validate_evidence(evidence)
    assert summarize(evidence).timeout == 1


def test_partial_claim_allows_an_adapter_gap_limitation() -> None:
    cap = make_cap(status="partial", selection=("case/a", "case/b"))
    evidence = replace_result(mixed_evidence(cap), "xslt30", "case/b", Outcome.ADAPTER_GAP)

    validate_evidence(evidence)
    assert summarize(evidence).adapter_gap == 1


def test_unsupported_claim_accepts_explicit_negative_evidence() -> None:
    cap = make_cap(status="unsupported")

    validate_evidence(failing_evidence(cap))


@pytest.mark.parametrize(
    "outcome",
    [
        Outcome.ADAPTER_GAP,
        Outcome.TIMEOUT,
        Outcome.CORPUS_DISPUTE,
        Outcome.NOT_APPLICABLE,
    ],
)
def test_unsupported_claim_rejects_non_decisive_outcomes(outcome: Outcome) -> None:
    cap = make_cap(status="unsupported")
    evidence = replace_result(failing_evidence(cap), "xslt30", "case/a", outcome)

    with pytest.raises(CapabilityError, match="decisive negative"):
        validate_evidence(evidence)


@pytest.mark.parametrize(
    "other",
    [
        Outcome.ADAPTER_GAP,
        Outcome.TIMEOUT,
        Outcome.CORPUS_DISPUTE,
        Outcome.NOT_APPLICABLE,
    ],
)
def test_unsupported_claim_rejects_mixed_decisive_and_unresolved(other: Outcome) -> None:
    cap = make_cap(status="unsupported", selection=("case/a", "case/b"))
    evidence = CapabilityEvidence(
        cap,
        (
            ("xslt30", result("case/a", Outcome.FAIL)),
            ("xslt30", result("case/b", other)),
        ),
    )

    with pytest.raises(CapabilityError, match="decisive negative"):
        validate_evidence(evidence)


def test_unsupported_claim_accepts_mixed_decisive_negatives() -> None:
    cap = make_cap(status="unsupported", selection=("case/a", "case/b"))
    evidence = CapabilityEvidence(
        cap,
        (
            ("xslt30", result("case/a", Outcome.FAIL)),
            ("xslt30", result("case/b", Outcome.UNSUPPORTED_FEATURE)),
        ),
    )

    validate_evidence(evidence)
    assert summarize(evidence).decisive_negative == 2


def test_unsupported_claim_rejects_a_passing_case() -> None:
    cap = make_cap(status="unsupported")

    with pytest.raises(CapabilityError, match="unsupported cannot record a passing selected case"):
        validate_evidence(passing_evidence(cap))


def test_unsupported_claim_rejects_timeout_only_evidence() -> None:
    cap = make_cap(status="unsupported")
    evidence = replace_result(failing_evidence(cap), "xslt30", "case/a", Outcome.TIMEOUT)

    with pytest.raises(CapabilityError, match="decisive negative"):
        validate_evidence(evidence)


def test_optional_not_claimed_accepts_an_empty_selection() -> None:
    cap = make_cap(status="optional-not-claimed", selection=())

    validate_capabilities((cap,))
    validate_evidence(CapabilityEvidence(cap, ()))


def test_optional_not_claimed_rejects_a_selection() -> None:
    cap = make_cap(status="optional-not-claimed", selection=("case/a",))

    with pytest.raises(CapabilityError, match="optional-not-claimed makes no selected-case claim"):
        validate_capabilities((cap,))


def test_optional_not_claimed_rejects_evidence_rows() -> None:
    cap = make_cap(status="optional-not-claimed", selection=())
    evidence = CapabilityEvidence(cap, (("xslt30", result("case/a", Outcome.PASS)),))

    with pytest.raises(CapabilityError, match="optional-not-claimed makes no selected-case claim"):
        validate_evidence(evidence)


# ----------------------------------------------------------- declarations


def test_duplicate_features_are_rejected() -> None:
    caps = (make_cap("Feature"), make_cap("Feature"))

    with pytest.raises(CapabilityError, match="duplicate feature"):
        validate_capabilities(caps)


def test_duplicate_case_within_one_selection_is_rejected() -> None:
    cap = make_cap(selection=("case/a", "case/a"))

    with pytest.raises(CapabilityError, match="duplicate case"):
        validate_capabilities((cap,))


def test_case_selected_by_two_features_is_rejected() -> None:
    caps = (make_cap("First"), make_cap("Second"))

    with pytest.raises(CapabilityError, match="already selected by 'First'"):
        validate_capabilities(caps)


@pytest.mark.parametrize("status", ["supported", "partial", "unsupported"])
def test_empty_selection_is_rejected_for_every_claiming_status(status: str) -> None:
    cap = make_cap(status=status, selection=())

    with pytest.raises(CapabilityError, match=f"{status} claim requires a non-empty selection"):
        validate_capabilities((cap,))


def test_blank_feature_is_rejected() -> None:
    with pytest.raises(CapabilityError, match="feature is blank"):
        validate_capabilities((make_cap("  "),))


def test_blank_case_id_is_rejected() -> None:
    with pytest.raises(CapabilityError, match="case id is blank"):
        validate_capabilities((make_cap(selection=("  ",)),))


def test_non_string_case_id_is_rejected() -> None:
    with pytest.raises(CapabilityError, match="case id is blank"):
        validate_capabilities((make_cap(selection=(1,)),))  # type: ignore[arg-type]


def test_blank_limitations_are_rejected() -> None:
    with pytest.raises(CapabilityError, match="limitations is blank"):
        validate_capabilities((make_cap(limitations=" "),))


def test_empty_profiles_are_rejected() -> None:
    with pytest.raises(CapabilityError, match="no profiles listed"):
        validate_capabilities((make_cap(profiles=()),))


def test_duplicate_profiles_are_rejected() -> None:
    cap = make_cap(profiles=("xslt30", "xslt30"))

    with pytest.raises(CapabilityError, match="duplicate profile"):
        validate_capabilities((cap,))


def test_unknown_profile_is_rejected() -> None:
    cap = make_cap(profiles=("xslt99",))

    with pytest.raises(CapabilityError, match="unknown profile 'xslt99'"):
        validate_capabilities((cap,))


def test_non_string_profile_is_rejected() -> None:
    cap = make_cap(profiles=(1,))  # type: ignore[arg-type]

    with pytest.raises(CapabilityError, match="unknown profile 1"):
        validate_capabilities((cap,))


def test_invalid_status_is_rejected() -> None:
    cap = make_cap(status="claimed")

    with pytest.raises(CapabilityError, match="unknown capability status 'claimed'"):
        validate_capabilities((cap,))


def test_unknown_case_is_rejected_when_the_catalog_is_known() -> None:
    cap = make_cap(selection=("case/missing",))

    with pytest.raises(CapabilityError, match="unknown case 'case/missing'"):
        validate_capabilities((cap,), known_cases={"case/other"})


@pytest.mark.parametrize(
    "reference",
    [
        "",
        " http://www.w3.org/TR/xslt-30/",
        "http://www.w3.org/TR/xslt-30/",
        "relative/path",
        "https://",
        "https:///path",
        "https://user:pass@example.org/",
        "https://example.org/a b",
    ],
)
def test_invalid_references_are_rejected(reference: str) -> None:
    cap = make_cap(reference=reference)

    with pytest.raises(CapabilityError, match="reference"):
        validate_capabilities((cap,))


def test_https_reference_is_accepted() -> None:
    validate_capabilities((make_cap(reference=REF),))
    validate_capabilities((make_cap(reference="https://www.w3.org/TR/xpath-31/"),))


def test_validation_collects_every_problem() -> None:
    caps = (
        make_cap("First", limitations=""),
        make_cap("Second", reference="http://example.org/"),
    )

    with pytest.raises(CapabilityError) as excinfo:
        validate_capabilities(caps)

    message = str(excinfo.value)
    assert "First: limitations is blank" in message
    assert "Second: reference must use https://" in message


# --------------------------------------------------------------- evidence


def test_missing_selected_result_is_rejected() -> None:
    cap = make_cap(selection=("case/a", "case/b"))
    evidence = CapabilityEvidence(cap, (("xslt30", result("case/a", Outcome.PASS)),))

    with pytest.raises(CapabilityError, match="no measured result for 'case/b'"):
        validate_evidence(evidence)


def test_extra_measured_result_is_rejected() -> None:
    cap = make_cap()
    evidence = CapabilityEvidence(
        cap,
        (
            ("xslt30", result("case/a", Outcome.PASS)),
            ("xslt30", result("case/b", Outcome.PASS)),
        ),
    )

    with pytest.raises(CapabilityError, match="unexpected measured result 'case/b'"):
        validate_evidence(evidence)


def test_duplicate_measured_result_is_rejected() -> None:
    cap = make_cap()
    duplicate = result("case/a", Outcome.PASS)
    evidence = CapabilityEvidence(cap, (("xslt30", duplicate), ("xslt30", duplicate)))

    with pytest.raises(CapabilityError, match="duplicate measured result"):
        validate_evidence(evidence)


def test_blank_measured_result_name_is_rejected() -> None:
    cap = make_cap()
    evidence = CapabilityEvidence(cap, (("xslt30", result("", Outcome.PASS)),))

    with pytest.raises(CapabilityError, match="a measured result has no case name"):
        validate_evidence(evidence)


def test_unclaimed_profile_result_is_rejected() -> None:
    cap = make_cap()
    evidence = CapabilityEvidence(
        cap,
        (
            ("xslt30", result("case/a", Outcome.PASS)),
            ("xslt20", result("case/a", Outcome.PASS)),
        ),
    )

    with pytest.raises(CapabilityError, match="unclaimed profile 'xslt20'"):
        validate_evidence(evidence)


def test_selected_case_outside_the_profile_is_rejected() -> None:
    cap = make_cap()
    evidence = replace_result(passing_evidence(cap), "xslt30", "case/a", Outcome.NOT_APPLICABLE)

    with pytest.raises(CapabilityError, match="is not applicable to a claimed profile"):
        validate_evidence(evidence)


def test_empty_evidence_for_a_non_empty_selection_is_rejected() -> None:
    for status in ("supported", "partial", "unsupported"):
        cap = make_cap(status=status)
        with pytest.raises(CapabilityError, match="no measured results"):
            validate_evidence(CapabilityEvidence(cap, ()))


@pytest.mark.parametrize("status", ["supported", "partial", "unsupported"])
def test_empty_selection_is_also_rejected_by_evidence_validation(status: str) -> None:
    cap = make_cap(status=status, selection=())

    with pytest.raises(CapabilityError, match=f"{status} claim requires a non-empty selection"):
        validate_evidence(CapabilityEvidence(cap, ()))


def test_optional_selection_is_rejected_by_evidence_validation() -> None:
    cap = make_cap(status="optional-not-claimed", selection=("case/a",))

    with pytest.raises(
        CapabilityError,
        match="optional-not-claimed makes no selected-case claim",
    ):
        validate_evidence(CapabilityEvidence(cap, ()))


def test_empty_selection_with_evidence_rows_is_rejected() -> None:
    cap = make_cap(status="unsupported", selection=())
    evidence = CapabilityEvidence(cap, (("xslt30", result("case/a", Outcome.FAIL)),))

    with pytest.raises(CapabilityError, match="no cases are selected but evidence rows"):
        validate_evidence(evidence)


# ---------------------------------------------------------------- summary


def test_summary_counts_every_measured_bucket() -> None:
    cap = make_cap(selection=("a", "b", "c", "d", "e", "f", "g", "h"))
    evidence = CapabilityEvidence(
        cap,
        (
            (
                "xslt30",
                result("a", Outcome.PASS, expected="X", actual="X", coverage=("assert-xml",)),
            ),
            ("xslt30", result("b", Outcome.WRONG_ERROR_CODE, expected="X", actual="Y")),
            ("xslt30", result("c", Outcome.FAIL, actual="Z")),
            ("xslt30", result("d", Outcome.TIMEOUT)),
            ("xslt30", result("e", Outcome.ADAPTER_GAP, coverage=("assert-equal",))),
            ("xslt30", result("f", Outcome.UNSUPPORTED_FEATURE)),
            ("xslt30", result("g", Outcome.NOT_APPLICABLE)),
            ("xslt30", result("h", Outcome.CORPUS_DISPUTE)),
        ),
    )

    summary = summarize(evidence)

    assert summary.total == 8
    assert summary.passed == 1
    assert summary.failed == 1
    assert summary.wrong_error_code == 1
    assert summary.adapter_gap == 1
    assert summary.timeout == 1
    assert summary.unsupported_feature == 1
    assert summary.decisive_negative == 3
    assert summary.not_applicable == 1
    assert summary.corpus_dispute == 1
    assert summary.expected_errors == 2
    assert summary.unexpected_errors == 1
    assert summary.coverage == (("assert-equal", 1), ("assert-xml", 1))


# --------------------------------------------------------------- rendering


def test_render_preserves_declaration_order() -> None:
    first = make_cap("Zeta")
    second = make_cap("Alpha", selection=("case/b",))
    text = render_matrix((first, second), (passing_evidence(first), passing_evidence(second)))

    assert text.index("#### Zeta") < text.index("#### Alpha")


def test_render_states_an_include_only_machine_dependent_bounded_probe() -> None:
    cap = make_cap()
    text = render_matrix((cap,), (passing_evidence(cap),))
    flat = " ".join(text.split())

    assert text.startswith("## Measured capability matrix\n")
    assert not text.startswith("# ")
    assert "### Summary" in text
    assert "### Evidence" in text
    assert "#### Feature" in text
    assert "bounded evidence probe, not a full conformance census" in flat
    assert "generating interpreter and machine" in flat
    assert "does not promise identical outcomes or totals on another machine" in flat
    assert "non-default `--timeout` is not a supported check" in flat
    assert "unique selected case IDs from case-profile executions" in flat
    assert "a harness gap or timeout cannot certify it" in flat
    assert "byte-identical" not in flat


def test_render_is_independent_of_failure_totals() -> None:
    first = make_cap("Zeta")
    second = make_cap("Alpha", selection=("case/b",))
    passing = render_matrix((first, second), (passing_evidence(first), passing_evidence(second)))
    failing = render_matrix(
        (first, second),
        (
            replace_result(passing_evidence(first), "xslt30", "case/a", Outcome.FAIL),
            replace_result(passing_evidence(second), "xslt30", "case/b", Outcome.TIMEOUT),
        ),
    )

    assert passing.index("#### Zeta") < passing.index("#### Alpha")
    assert failing.index("#### Zeta") < failing.index("#### Alpha")
    assert "| 1 | 1 | 1 | 0 |" in passing
    assert "| 1 | 1 | 0 | 1 |" in failing


def test_render_separates_unique_cases_from_case_profile_executions() -> None:
    cap = make_cap(selection=("case/a", "case/b"), profiles=("xslt30", "xslt20"))

    text = render_matrix((cap,), (passing_evidence(cap),))

    assert "| 2 | 4 | 4 | 0 |" in text
    assert "Selected cases: 2 unique" in text
    assert "Case-profile executions: 4 (4 pass, 0 non-pass)" in text


@pytest.mark.parametrize(
    ("status", "selection", "builder"),
    [
        ("supported", ("case/a",), passing_evidence),
        ("partial", ("case/a", "case/b"), mixed_evidence),
        ("unsupported", ("case/a",), failing_evidence),
        ("optional-not-claimed", (), lambda cap: CapabilityEvidence(cap, ())),
    ],
)
def test_render_shows_each_status(status: str, selection: tuple[str, ...], builder) -> None:
    cap = make_cap(status=status, selection=selection)

    text = render_matrix((cap,), (builder(cap),))

    assert f"Status: `{status}`" in text


def test_render_shows_measured_counts_and_coverage() -> None:
    cap = make_cap(status="partial", selection=("case/a", "case/b", "case/c", "case/d"))
    evidence = CapabilityEvidence(
        cap,
        (
            (
                "xslt30",
                result("case/a", Outcome.PASS, expected="X", actual="X", coverage=("assert-xml",)),
            ),
            ("xslt30", result("case/b", Outcome.WRONG_ERROR_CODE, expected="X", actual="Y")),
            ("xslt30", result("case/c", Outcome.TIMEOUT)),
            ("xslt30", result("case/d", Outcome.ADAPTER_GAP, coverage=("assert-equal",))),
        ),
    )

    text = render_matrix((cap,), (evidence,))

    assert "| 4 | 4 | 1 | 3 |" in text
    assert "Selected cases: 4 unique" in text
    assert "Case-profile executions: 4 (1 pass, 3 non-pass)" in text
    assert "Expected-error executions: 2 (wrong error code: 1; unexpected errors: 0)" in text
    assert "Outcome executions: 1 timeout, 1 adapter-gap" in text
    assert "Assertion families exercised: `assert-equal` (1), `assert-xml` (1)" in text
    assert "Executions with assertion coverage: 2 of 4" in text
    assert "wrong error code" not in text.split("### Evidence")[0]


def test_render_shows_an_expected_error_that_never_occurred() -> None:
    cap = make_cap(status="unsupported")
    evidence = replace_result(
        failing_evidence(cap),
        "xslt30",
        "case/a",
        Outcome.FAIL,
        expected="XTTE0001",
    )

    text = render_matrix((cap,), (evidence,))

    assert "no error raised" in text


def test_render_shows_unclassified_for_a_non_pass_without_a_disposition() -> None:
    cap = make_cap(status="unsupported")
    text = render_matrix((cap,), (failing_evidence(cap),))

    assert "unclassified" in text


def test_render_shows_the_disposition_of_a_non_pass() -> None:
    cap = make_cap(status="unsupported")
    disposition = Disposition(
        id="gap-1",
        title="A measured gap",
        category="implementation-gap",
        profiles=("xslt30",),
        cases=("case/a",),
        reason="Measured.",
    )

    text = render_matrix((cap,), (failing_evidence(cap),), dispositions=(disposition,))

    assert "| `gap-1` |" in text


def test_render_does_not_apply_a_disposition_to_a_pass() -> None:
    cap = make_cap()
    disposition = Disposition(
        id="historical",
        title="Historical metadata",
        category="implementation-gap",
        profiles=("xslt30",),
        cases=("case/a",),
        reason="The case now passes.",
    )

    text = render_matrix((cap,), (passing_evidence(cap),), dispositions=(disposition,))

    assert "| `historical` |" not in text


def test_render_has_no_timestamp_path_or_library_marker() -> None:
    cap = make_cap(status="unsupported")
    text = render_matrix((cap,), (failing_evidence(cap),))

    assert not re.search(r"\b20\d{2}-\d{2}-\d{2}\b", text)
    assert "/Users/" not in text
    assert str(Path.home()) not in text
    for marker in ("Generated by", "generated by", "rendered by", "pyxsd", "replacement"):
        assert marker not in text


def test_render_without_evidence_for_a_capability_is_rejected() -> None:
    cap = make_cap()

    with pytest.raises(CapabilityError, match="no evidence for capability 'Feature'"):
        render_matrix((cap,), ())


def test_render_duplicate_evidence_is_rejected() -> None:
    cap = make_cap()
    evidence = passing_evidence(cap)

    with pytest.raises(CapabilityError, match="duplicate evidence for capability 'Feature'"):
        render_matrix((cap,), (evidence, evidence))


def test_render_extra_evidence_is_rejected() -> None:
    cap = make_cap()
    extra = make_cap("Extra", selection=("case/b",))

    with pytest.raises(CapabilityError, match="evidence for unknown capability 'Extra'"):
        render_matrix((cap,), (passing_evidence(cap), passing_evidence(extra)))


def test_render_missing_selected_result_is_rejected() -> None:
    cap = make_cap(selection=("case/a", "case/b"))
    evidence = CapabilityEvidence(cap, (("xslt30", result("case/a", Outcome.PASS)),))

    with pytest.raises(CapabilityError, match="no measured result for 'case/b' under 'xslt30'"):
        render_matrix((cap,), (evidence,))


def test_render_duplicate_measured_result_is_rejected() -> None:
    cap = make_cap()
    duplicate = result("case/a", Outcome.PASS)
    evidence = CapabilityEvidence(cap, (("xslt30", duplicate), ("xslt30", duplicate)))

    with pytest.raises(CapabilityError, match="duplicate measured result"):
        render_matrix((cap,), (evidence,))


# ------------------------------------------------------------- execution


def test_measure_runs_each_profile_over_the_selected_cases() -> None:
    cap = make_cap(selection=("case/a", "case/b"), profiles=("xslt30", "xslt20"))
    calls: list[tuple[tuple[str, ...], str, float]] = []

    def runner(cases, profile, timeout):
        calls.append((tuple(case.name for case in cases), profile.name, timeout))
        return tuple(result(case.name, Outcome.PASS) for case in cases)

    evidence = measure_capabilities(
        (cap,),
        case_map("case/a", "case/b"),
        profiles=profile_map("xslt30", "xslt20"),
        runner=runner,
        timeout=2.5,
    )

    assert calls == [
        (("case/a", "case/b"), "xslt30", 2.5),
        (("case/a", "case/b"), "xslt20", 2.5),
    ]
    assert len(evidence) == 1
    assert [profile for profile, _ in evidence[0].results] == [
        "xslt30",
        "xslt30",
        "xslt20",
        "xslt20",
    ]


def test_measure_skips_the_runner_for_an_empty_selection() -> None:
    cap = make_cap(status="optional-not-claimed", selection=())
    runner = mock.Mock(return_value=())

    evidence = measure_capabilities(
        (cap,),
        {},
        profiles=profile_map("xslt30"),
        runner=runner,
        timeout=1.0,
    )

    runner.assert_not_called()
    assert evidence == (CapabilityEvidence(cap, ()),)


def test_measure_rejects_an_unknown_case() -> None:
    cap = make_cap(selection=("case/missing",))

    with pytest.raises(CapabilityError, match="unknown case 'case/missing'"):
        measure_capabilities(
            (cap,),
            {},
            profiles=profile_map("xslt30"),
            runner=passing_runner,
            timeout=1.0,
        )


def test_measure_rejects_an_unknown_profile() -> None:
    cap = make_cap(profiles=("xslt99",))

    with pytest.raises(CapabilityError, match="unknown profile 'xslt99'"):
        measure_capabilities(
            (cap,),
            case_map("case/a"),
            profiles=profile_map("xslt30"),
            runner=passing_runner,
            timeout=1.0,
        )


def test_measure_rejects_a_profile_missing_from_the_executor_map() -> None:
    cap = make_cap(profiles=("xslt20",))

    with pytest.raises(CapabilityError, match="unknown profile 'xslt20'"):
        measure_capabilities(
            (cap,),
            case_map("case/a"),
            profiles=profile_map("xslt30"),
            runner=passing_runner,
            timeout=1.0,
        )


# ------------------------------------------------------------ declarations


def test_checked_in_capabilities_are_declaratively_valid() -> None:
    validate_capabilities(CAPABILITIES)

    assert len({entry.feature for entry in CAPABILITIES}) == len(CAPABILITIES)
    assert {entry.status for entry in CAPABILITIES} == {
        "supported",
        "partial",
        "unsupported",
        "optional-not-claimed",
    }
    for entry in CAPABILITIES:
        assert entry.reference.startswith("https://")
        assert entry.limitations.strip()
        assert entry.profiles


# ------------------------------------------------------------------- CLI


def write_run(
    tmp_path: Path,
    *,
    runner=passing_runner,
    entries=None,
    cases=None,
    dispositions=(),
    argv=("--write",),
) -> int:
    cap = make_cap()
    return report_module.run(
        list(argv),
        repo_root=tmp_path,
        entries=(cap,) if entries is None else entries,
        cases=case_map("case/a") if cases is None else cases,
        dispositions=dispositions,
        runner=runner,
    )


def test_run_requires_exactly_one_mode(tmp_path: Path) -> None:
    assert write_run(tmp_path, argv=()) == 2
    assert write_run(tmp_path, argv=("--write", "--check")) == 2


@pytest.mark.parametrize(
    "argv",
    [("--write", "--timeout", "0"), ("--write", "--timeout", "-1")],
)
def test_run_rejects_a_non_positive_timeout(tmp_path: Path, argv: tuple[str, ...]) -> None:
    assert write_run(tmp_path, argv=argv) == 2


@pytest.mark.parametrize("jobs", ["0", "-1"])
def test_run_rejects_a_non_positive_job_count(tmp_path: Path, jobs: str) -> None:
    assert write_run(tmp_path, argv=("--write", "--jobs", jobs)) == 2


def test_run_rejects_a_non_default_check_budget_before_execution(tmp_path: Path) -> None:
    runner = mock.Mock()

    assert write_run(tmp_path, argv=("--check", "--timeout", "4"), runner=runner) == 2
    runner.assert_not_called()


def test_run_accepts_the_default_check_budget(tmp_path: Path) -> None:
    assert write_run(tmp_path) == 0
    assert write_run(tmp_path, argv=("--check", "--timeout", "5")) == 0


def test_run_allows_a_non_default_write_budget(tmp_path: Path) -> None:
    seen: list[float] = []

    def runner(cases, profile, timeout):
        seen.append(timeout)
        return passing_runner(cases, profile, timeout)

    assert write_run(tmp_path, argv=("--write", "--timeout", "4"), runner=runner) == 0
    assert seen == [4.0]


def test_run_write_then_check_is_byte_stable(tmp_path: Path) -> None:
    assert write_run(tmp_path) == 0
    path = tmp_path / report_module.GENERATED_PATH
    first = path.read_bytes()
    assert path.is_file()
    assert write_run(tmp_path, argv=("--check",)) == 0
    assert write_run(tmp_path, argv=("--check",)) == 0
    assert path.read_bytes() == first


def test_run_check_reports_a_missing_file(tmp_path: Path) -> None:
    assert write_run(tmp_path, argv=("--check",)) == 1


def test_run_check_reports_a_stale_file(tmp_path: Path) -> None:
    assert write_run(tmp_path) == 0
    (tmp_path / report_module.GENERATED_PATH).write_text("# stale\n", encoding="utf-8")

    assert write_run(tmp_path, argv=("--check",)) == 1


def test_run_check_reports_an_unreadable_file(tmp_path: Path, monkeypatch) -> None:
    assert write_run(tmp_path) == 0

    def unreadable(self: Path) -> bytes:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", unreadable)

    assert write_run(tmp_path, argv=("--check",)) == 1


def test_run_sets_the_optimization_environment(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("PYXSD_XSLT_OPT", raising=False)
    seen: list[str | None] = []

    def runner(cases, profile, timeout):
        seen.append(os.environ.get("PYXSD_XSLT_OPT"))
        return passing_runner(cases, profile, timeout)

    assert write_run(tmp_path, runner=runner) == 0
    assert seen == ["1"]


def test_run_uses_loaded_defaults(tmp_path: Path, monkeypatch) -> None:
    cap = make_cap()
    monkeypatch.setattr(report_module, "CAPABILITIES", (cap,))
    monkeypatch.setattr(
        report_module,
        "load_catalog",
        lambda path: SimpleNamespace(cases=case_map("case/a")),
    )
    monkeypatch.setattr(report_module, "load_dispositions", lambda path: ())
    monkeypatch.setattr(
        report_module,
        "make_runner",
        lambda jobs: passing_runner,
    )

    assert report_module.run(["--write"], repo_root=tmp_path) == 0


def test_run_reports_a_catalog_error(tmp_path: Path, monkeypatch) -> None:
    def fail(path):
        raise report_module.CatalogError("bad catalog")

    monkeypatch.setattr(report_module, "load_catalog", fail)

    assert (
        report_module.run(
            ["--write"],
            repo_root=tmp_path,
            entries=(make_cap(),),
            dispositions=(),
            runner=passing_runner,
        )
        == 2
    )


def test_run_reports_a_disposition_error(tmp_path: Path, monkeypatch) -> None:
    def fail(path):
        raise DispositionError("bad dispositions")

    monkeypatch.setattr(report_module, "load_dispositions", fail)

    assert (
        report_module.run(
            ["--write"],
            repo_root=tmp_path,
            entries=(make_cap(),),
            cases=case_map("case/a"),
            runner=passing_runner,
        )
        == 2
    )


def test_run_reports_a_declaration_error(tmp_path: Path) -> None:
    duplicate = (make_cap(), make_cap())

    assert write_run(tmp_path, entries=duplicate) == 2


def test_run_reports_an_evidence_error(tmp_path: Path) -> None:
    def wrong_runner(cases, profile, timeout):
        return (result("case/other", Outcome.PASS),)

    assert write_run(tmp_path, runner=wrong_runner) == 2


def test_make_runner_passes_the_job_count_and_budget(monkeypatch) -> None:
    calls: list[tuple[object, object, float, int | None]] = []

    def fake_run_parallel(cases, profile, *, timeout, jobs):
        calls.append((cases, profile, timeout, jobs))
        return ()

    monkeypatch.setattr(report_module, "run_parallel", fake_run_parallel)
    cases = (cast(TestCase, SimpleNamespace(name="case/a")),)
    profile = cast(SuiteProfile, SimpleNamespace(name="xslt30"))

    assert report_module.make_runner(3)(cases, profile, 1.5) == ()
    assert calls == [(cases, profile, 1.5, 3)]


def test_main_delegates_to_run(monkeypatch) -> None:
    seen: list[object] = []

    def fake_run(argv):
        seen.append(argv)
        return 7

    monkeypatch.setattr(report_module, "run", fake_run)

    assert report_module.main(["--check"]) == 7
    assert seen == [["--check"]]


def test_parse_args_defaults() -> None:
    args = report_module.parse_args(["--write"])

    assert args.write is True
    assert args.check is False
    assert args.timeout == report_module.DEFAULT_TIMEOUT
    assert args.jobs is None
