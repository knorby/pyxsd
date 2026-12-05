"""Declarative XSLT capabilities and their measured evidence.

A capability entry names one feature, the profiles it claims, a bounded set of
catalog cases, and the status those cases support.  The evidence is always the
raw outcome of each selected case: a pass is a pass, and a wrong error code, a
failure, an adapter gap, or a timeout is never rewritten into one.  The
declarations are deliberately explicit so a generated matrix can be regenerated
byte-for-byte without inspecting the current failure totals.

``supported`` requires every selected case to pass in every claimed profile.
``partial`` requires at least one passing and one non-passing selected case.
``unsupported`` requires every selected execution to be a decisive negative
(``fail``, ``wrong-error-code``, or ``unsupported-feature``) and no passing
selected case; a harness gap, timeout, corpus dispute, or inapplicable result
cannot certify it.  ``optional-not-claimed`` makes no selected-case claim at all
and is used for features the declared profile deliberately excludes.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from tests.xslt.dispositions import PROFILES, Disposition
from tests.xslt.outcomes import CaseResult, Outcome

if TYPE_CHECKING:  # pragma: no cover - import for type checking only
    from tests.xslt.model import TestCase
    from tests.xslt.suite import SuiteProfile

#: The closed status vocabulary a capability may declare.
Status = Literal["supported", "partial", "unsupported", "optional-not-claimed"]

#: Every status, as runtime strings for validation and rendering.
STATUS_VALUES = frozenset({"supported", "partial", "unsupported", "optional-not-claimed"})

#: One executor call over a selected case list under one profile.
Runner = Callable[[Sequence["TestCase"], "SuiteProfile", float], Sequence[CaseResult]]


class CapabilityError(ValueError):
    """A capability declaration or its measured evidence is not acceptable."""


@dataclass(frozen=True)
class Capability:
    """One declared capability and the selected cases that support its status.

    ``profiles`` names the profiles the evidence claims; ``selection`` lists
    exact catalog case IDs, never patterns.  ``limitations`` records the measured
    boundary in the author's words, and ``reference`` is a public normative
    HTTPS link.  Tuples are normalized at construction so callers may pass any
    sequence-like value.
    """

    feature: str
    profiles: tuple[str, ...]
    status: Status
    selection: tuple[str, ...]
    limitations: str
    reference: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "profiles", tuple(self.profiles))
        object.__setattr__(self, "selection", tuple(self.selection))


@dataclass(frozen=True)
class CapabilityEvidence:
    """The measured outcomes for one capability, keyed by profile and case."""

    capability: Capability
    results: tuple[tuple[str, CaseResult], ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "results", tuple(self.results))


@dataclass(frozen=True)
class EvidenceSummary:
    """Deterministic counts over one capability's selected outcomes."""

    total: int
    passed: int
    failed: int
    wrong_error_code: int
    adapter_gap: int
    timeout: int
    unsupported_feature: int
    not_applicable: int
    corpus_dispute: int
    decisive_negative: int
    expected_errors: int
    unexpected_errors: int
    coverage: tuple[tuple[str, int], ...]


def _label(capability: Capability) -> str:
    return capability.feature or "<blank feature>"


def _ordered_profiles(capability: Capability) -> tuple[str, ...]:
    """The claimed profiles in the canonical widest-first order."""
    return tuple(profile for profile in PROFILES if profile in capability.profiles)


def _reference_problem(reference: str) -> str | None:
    """The first reason *reference* is not a public normative HTTPS link."""
    if not reference:
        return "reference is blank"
    if reference != reference.strip():
        return "reference must not have leading or trailing whitespace"
    if any(character.isspace() for character in reference):
        return "reference must not contain whitespace"
    parts = urlsplit(reference)
    if parts.scheme != "https":
        return "reference must use https://"
    if not parts.netloc:
        return "reference must name a host"
    if parts.username is not None or parts.password is not None:
        return "reference must not carry credentials"
    return None


def validate_capabilities(
    capabilities: Sequence[Capability],
    *,
    known_cases: set[str] | None = None,
) -> None:
    """Validate declarations, collecting every problem before raising.

    Features and selected cases are unique across the whole matrix, every
    claimed profile is known, every reference is HTTPS, and only
    ``optional-not-claimed`` may omit its selection.  When *known_cases* is
    supplied, every selected case must name one of them.
    """
    problems: list[str] = []
    seen_features: set[str] = set()
    selected_by: dict[str, str] = {}
    for capability in capabilities:
        label = _label(capability)
        feature = capability.feature.strip()
        if not feature:
            problems.append(f"{label}: feature is blank")
        elif feature in seen_features:
            problems.append(f"{label}: duplicate feature {feature!r}")
        else:
            seen_features.add(feature)
        if capability.status not in STATUS_VALUES:
            problems.append(f"{label}: unknown capability status {capability.status!r}")
        if not capability.profiles:
            problems.append(f"{label}: no profiles listed")
        else:
            seen_profiles: set[str] = set()
            for profile in capability.profiles:
                if profile not in PROFILES:
                    problems.append(f"{label}: unknown profile {profile!r}")
                elif profile in seen_profiles:
                    problems.append(f"{label}: duplicate profile {profile!r}")
                else:
                    seen_profiles.add(profile)
        if not capability.limitations.strip():
            problems.append(f"{label}: limitations is blank")
        if capability.status == "optional-not-claimed" and capability.selection:
            problems.append(f"{label}: optional-not-claimed makes no selected-case claim")
        reference_problem = _reference_problem(capability.reference)
        if reference_problem is not None:
            problems.append(f"{label}: {reference_problem}")
        if not capability.selection:
            if capability.status in ("supported", "partial", "unsupported"):
                problems.append(
                    f"{label}: {capability.status} claim requires a non-empty selection"
                )
            continue
        seen_selection: set[str] = set()
        for case_id in capability.selection:
            if not isinstance(case_id, str) or not case_id.strip():
                problems.append(f"{label}: case id is blank")
                continue
            if case_id in seen_selection:
                problems.append(f"{label}: duplicate case {case_id!r}")
                continue
            seen_selection.add(case_id)
            owner = selected_by.setdefault(case_id, feature or label)
            if owner != (feature or label):
                problems.append(f"{label}: case {case_id!r} is already selected by {owner!r}")
            if known_cases is not None and case_id not in known_cases:
                problems.append(f"{label}: unknown case {case_id!r}")
    if problems:
        raise CapabilityError("\n".join(problems))


def summarize(evidence: CapabilityEvidence) -> EvidenceSummary:
    """Count every outcome and assertion family in *evidence*."""
    counts = Counter(Outcome(item.outcome) for _, item in evidence.results)
    coverage = Counter(family for _, item in evidence.results for family in item.coverage)
    expected_errors = sum(1 for _, item in evidence.results if item.expected_error_code is not None)
    unexpected_errors = sum(
        1
        for _, item in evidence.results
        if item.expected_error_code is None and item.actual_error_code is not None
    )
    return EvidenceSummary(
        total=len(evidence.results),
        passed=counts[Outcome.PASS],
        failed=counts[Outcome.FAIL],
        wrong_error_code=counts[Outcome.WRONG_ERROR_CODE],
        adapter_gap=counts[Outcome.ADAPTER_GAP],
        timeout=counts[Outcome.TIMEOUT],
        unsupported_feature=counts[Outcome.UNSUPPORTED_FEATURE],
        not_applicable=counts[Outcome.NOT_APPLICABLE],
        corpus_dispute=counts[Outcome.CORPUS_DISPUTE],
        decisive_negative=(
            counts[Outcome.FAIL]
            + counts[Outcome.WRONG_ERROR_CODE]
            + counts[Outcome.UNSUPPORTED_FEATURE]
        ),
        expected_errors=expected_errors,
        unexpected_errors=unexpected_errors,
        coverage=tuple(sorted(coverage.items())),
    )


def _claim_problems(capability: Capability, summary: EvidenceSummary) -> list[str]:
    """The status-specific reasons the measured evidence does not support a claim."""
    label = _label(capability)
    problems: list[str] = []
    if capability.status == "supported":
        if not capability.selection:
            problems.append(f"{label}: supported claim requires a non-empty selection")
        elif summary.total == 0:
            problems.append(f"{label}: supported claim has no measured results")
        elif summary.passed != summary.total:
            problems.append(
                f"{label}: supported requires every selected case to pass "
                f"({summary.passed}/{summary.total})"
            )
    elif capability.status == "partial":
        if not capability.selection:
            problems.append(f"{label}: partial claim requires a non-empty selection")
        elif summary.total == 0:
            problems.append(f"{label}: partial claim has no measured results")
        elif summary.passed == 0:
            problems.append(f"{label}: partial requires at least one passing selected case")
        elif summary.passed == summary.total:
            problems.append(f"{label}: partial requires a measured non-passing selected case")
    elif capability.status == "unsupported":
        if not capability.selection:
            problems.append(f"{label}: unsupported claim requires a non-empty selection")
        elif summary.total == 0:
            problems.append(f"{label}: unsupported claim has no measured results")
        elif summary.passed:
            problems.append(f"{label}: unsupported cannot record a passing selected case")
        elif summary.decisive_negative != summary.total:
            problems.append(
                f"{label}: unsupported requires every selected execution to be a decisive "
                "negative (fail, wrong-error-code, or unsupported-feature); adapter gaps, "
                "timeouts, corpus disputes, and not-applicable results cannot certify "
                "unsupported"
            )
    elif capability.status == "optional-not-claimed" and capability.selection:
        problems.append(f"{label}: optional-not-claimed makes no selected-case claim")
    return problems


def validate_evidence(evidence: CapabilityEvidence) -> None:
    """Validate one measured capability, collecting every problem before raising.

    The result names must exactly match the declared selection under every
    claimed profile.  A selected case that is not applicable to a claimed
    profile is a declaration error, not a feature limitation.  The status rules
    then read the raw outcomes; no disposition can turn a non-pass into a pass.
    """
    capability = evidence.capability
    label = _label(capability)
    summary = summarize(evidence)
    problems: list[str] = []
    if not capability.selection:
        if evidence.results:
            if capability.status == "optional-not-claimed":
                problems.append(
                    f"{label}: optional-not-claimed makes no selected-case claim "
                    "but evidence rows were recorded"
                )
            else:
                problems.append(f"{label}: no cases are selected but evidence rows were recorded")
    else:
        allowed = set(capability.profiles)
        expected = set(capability.selection)
        seen: set[tuple[str, str]] = set()
        for profile, item in evidence.results:
            if profile not in allowed:
                problems.append(f"{label}: evidence names unclaimed profile {profile!r}")
            if not item.name:
                problems.append(f"{label}: a measured result has no case name")
                continue
            key = (profile, item.name)
            if key in seen:
                problems.append(
                    f"{label}: duplicate measured result {item.name!r} under {profile!r}"
                )
                continue
            seen.add(key)
        for profile in capability.profiles:
            names = {item.name for name, item in evidence.results if name == profile and item.name}
            missing = sorted(expected - names)
            extra = sorted(names - expected)
            if missing:
                problems.append(f"{label}: no measured result for {missing[0]!r} under {profile!r}")
            if extra:
                problems.append(
                    f"{label}: unexpected measured result {extra[0]!r} under {profile!r}"
                )
        if summary.not_applicable:
            problems.append(
                f"{label}: a selected case is not applicable to a claimed profile; "
                "remove the case or the profile from the declaration"
            )
    problems.extend(_claim_problems(capability, summary))
    if problems:
        raise CapabilityError("\n".join(problems))


def measure_capabilities(
    capabilities: Sequence[Capability],
    cases: Mapping[str, TestCase],
    *,
    profiles: Mapping[str, SuiteProfile],
    runner: Runner,
    timeout: float,
) -> tuple[CapabilityEvidence, ...]:
    """Execute every selected case under every claimed profile.

    *cases* maps catalog case IDs to parsed cases.  The runner receives each
    profile's selected case tuple in declaration order, so a caller can inject
    a synthetic executor in tests and the checked-in suite in the generator.
    """
    measured: list[CapabilityEvidence] = []
    for capability in capabilities:
        label = _label(capability)
        selected: list[TestCase] = []
        for case_id in capability.selection:
            case = cases.get(case_id)
            if case is None:
                raise CapabilityError(f"{label}: unknown case {case_id!r}")
            selected.append(case)
        unknown = [profile for profile in capability.profiles if profile not in PROFILES]
        if unknown:
            raise CapabilityError(f"{label}: unknown profile {unknown[0]!r}")
        results: list[tuple[str, CaseResult]] = []
        if selected:
            for profile_name in _ordered_profiles(capability):
                profile = profiles.get(profile_name)
                if profile is None:
                    raise CapabilityError(f"{label}: unknown profile {profile_name!r}")
                results.extend(
                    (profile_name, item) for item in runner(tuple(selected), profile, timeout)
                )
        measured.append(CapabilityEvidence(capability, tuple(results)))
    return tuple(measured)


def _cell(value: str) -> str:
    """One Markdown table cell with pipes and line breaks made safe."""
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def _outcome_cell(item: CaseResult) -> str:
    """One outcome with the error-code evidence that qualifies it."""
    text = item.outcome.value
    if item.expected_error_code is not None:
        if item.actual_error_code is None:
            text += f" (expected {item.expected_error_code}; no error raised)"
        else:
            text += f" (expected {item.expected_error_code}; got {item.actual_error_code})"
    return f"`{_cell(text)}`"


def _disposition_ids(
    dispositions: Sequence[Disposition],
) -> dict[tuple[str, str], str]:
    """Map each (profile, case) a disposition claims to its ID."""
    mapping: dict[tuple[str, str], str] = {}
    for entry in dispositions:
        for profile in entry.profiles:
            for case_id in entry.cases:
                mapping[(profile, case_id)] = entry.id
    return mapping


def _result_map(evidence: CapabilityEvidence) -> dict[tuple[str, str], CaseResult]:
    """Index one capability's measured results, rejecting duplicates."""
    mapping: dict[tuple[str, str], CaseResult] = {}
    label = _label(evidence.capability)
    for profile, item in evidence.results:
        key = (profile, item.name)
        if key in mapping:
            raise CapabilityError(
                f"{label}: duplicate measured result {item.name!r} under {profile!r}"
            )
        mapping[key] = item
    return mapping


def render_matrix(
    capabilities: Sequence[Capability],
    evidence: Sequence[CapabilityEvidence],
    *,
    dispositions: Sequence[Disposition] = (),
    timeout: float = 5.0,
) -> str:
    """Render the deterministic Markdown matrix.

    Capability order is the declaration order, and evidence rows follow the
    declared selection order under each profile in canonical order.  The output
    carries no timestamp, host path, environment-specific ordering, or library
    marker.
    """
    by_feature: dict[str, CapabilityEvidence] = {}
    for item in evidence:
        feature = item.capability.feature
        if feature in by_feature:
            raise CapabilityError(f"duplicate evidence for capability {feature!r}")
        by_feature[feature] = item
    known = {capability.feature for capability in capabilities}
    extra = sorted(set(by_feature) - known)
    if extra:
        raise CapabilityError(f"evidence for unknown capability {extra[0]!r}")
    missing = [
        capability.feature for capability in capabilities if capability.feature not in by_feature
    ]
    if missing:
        raise CapabilityError(f"no evidence for capability {missing[0]!r}")

    lines = [
        "## Measured capability matrix",
        "",
        "This matrix records explicitly selected XSLT test cases and the outcomes measured",
        "under the checked-in profiles. Each entry states only what its selected cases show:",
        "`supported` has no non-passing selected case, `partial` records both passing and",
        "non-passing selected cases, and `unsupported` records decisive negative evidence",
        "(fail, wrong-error-code, or unsupported-feature); a harness gap or timeout cannot",
        "certify it. `optional-not-claimed` marks an optional feature outside the profile; it",
        "makes no support or failure claim.",
        "",
        "Counts distinguish unique selected case IDs from case-profile executions: a case",
        "selected under three profiles contributes three executions.",
        "",
        "The selection is a bounded evidence probe, not a full conformance census. Each",
        f"selected case ran under a {timeout:g}-second per-case budget. Outcomes are measured",
        "on the generating interpreter and machine; a disposition can identify a platform",
        "resource limit, so the document does not promise identical outcomes or totals on",
        "another machine. `--check` is supported only with the default budget; a",
        "non-default `--timeout` is not a supported check.",
        "",
        "### Summary",
        "",
        "| Capability | Status | Profiles | Cases | Executions | Pass | Non-pass |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    summaries: dict[str, EvidenceSummary] = {}
    for capability in capabilities:
        item = by_feature[capability.feature]
        summary = summarize(item)
        summaries[capability.feature] = summary
        profiles = ", ".join(f"`{profile}`" for profile in _ordered_profiles(capability))
        lines.append(
            f"| {_cell(capability.feature)} | `{capability.status}` | {profiles} | "
            f"{len(capability.selection)} | {summary.total} | {summary.passed} | "
            f"{summary.total - summary.passed} |"
        )

    disposition_ids = _disposition_ids(dispositions)
    lines.extend(("", "### Evidence", ""))
    for capability in capabilities:
        item = by_feature[capability.feature]
        summary = summaries[capability.feature]
        results = _result_map(item)
        profiles = ", ".join(f"`{profile}`" for profile in _ordered_profiles(capability))
        lines.extend(
            (
                f"#### {capability.feature}",
                "",
                f"- Status: `{capability.status}`",
                f"- Profiles: {profiles}",
                f"- Reference: <{capability.reference}>",
            )
        )
        if summary.total:
            lines.extend(
                (
                    f"- Selected cases: {len(capability.selection)} unique",
                    f"- Case-profile executions: {summary.total} "
                    f"({summary.passed} pass, {summary.total - summary.passed} non-pass)",
                    f"- Expected-error executions: {summary.expected_errors} "
                    f"(wrong error code: {summary.wrong_error_code}; "
                    f"unexpected errors: {summary.unexpected_errors})",
                    f"- Outcome executions: {summary.timeout} timeout, "
                    f"{summary.adapter_gap} adapter-gap, "
                    f"{summary.unsupported_feature} unsupported-feature, "
                    f"{summary.not_applicable} not-applicable, "
                    f"{summary.corpus_dispute} corpus-dispute",
                )
            )
            coverage = ", ".join(f"`{name}` ({count})" for name, count in summary.coverage)
            lines.append(f"- Assertion families exercised: {coverage or 'none'}")
            covered = sum(1 for _, entry_result in item.results if entry_result.coverage)
            lines.append(f"- Executions with assertion coverage: {covered} of {summary.total}")
        else:
            lines.extend(("- Selected cases: none", "- Case-profile executions: none"))
        lines.append(f"- Limitations: {capability.limitations}")
        if summary.total:
            lines.extend(
                (
                    "",
                    "| Profile | Case | Outcome | Disposition |",
                    "| --- | --- | --- | --- |",
                )
            )
            for profile in _ordered_profiles(capability):
                for case_id in capability.selection:
                    key = (profile, case_id)
                    item_result = results.get(key)
                    if item_result is None:
                        raise CapabilityError(
                            f"{capability.feature}: no measured result for {case_id!r} "
                            f"under {profile!r}"
                        )
                    if item_result.outcome == Outcome.PASS:
                        disposition = "-"
                    else:
                        disposition = disposition_ids.get(key, "unclassified")
                        if disposition != "unclassified":
                            disposition = f"`{disposition}`"
                    lines.append(
                        f"| `{profile}` | `{case_id}` | {_outcome_cell(item_result)} | "
                        f"{disposition} |"
                    )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


#: The checked-in capability declarations, in matrix order.
#:
#: The order is deliberate and independent of the current pass totals.  Each
#: selection is a bounded probe; the limitations name the measured boundary and
#: the checked-in disposition when the selected evidence has one.
CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        "XSLT 3.0 non-streaming processing",
        ("xslt30",),
        "partial",
        (
            "as/as-0152",
            "avt/avt-2102",
            "declared-modes/declared-modes-001",
            "function/function-1031",
        ),
        "Selected XSLT 3.0 cases pass; one selected deep-recursion case is non-passing "
        "(disposition `deep-recursion-resource-limit`). Streaming is outside this profile.",
        "https://www.w3.org/TR/xslt-30/",
    ),
    Capability(
        "XSLT 2.0 processing",
        ("xslt20",),
        "partial",
        (
            "match/match-085",
            "match/match-086",
            "function/function-1023",
            "format-number/format-number-057",
        ),
        "Selected XSLT 2.0 cases pass; one selected format-number case reports a different "
        "error code than the catalog requires (disposition "
        "`xslt20-format-number-error-taxonomy`).",
        "https://www.w3.org/TR/xslt20/",
    ),
    Capability(
        "XSLT 1.0 processing",
        ("xslt10",),
        "partial",
        (
            "apply-templates/conflict-resolution-0102a",
            "apply-templates/conflict-resolution-0104a",
            "apply-templates/conflict-resolution-0108a",
            "apply-templates/conflict-resolution-1202a",
        ),
        "Selected XSLT 1.0 cases pass; one selected case is non-passing because the "
        "declared xslt10 profile excludes an XSLT 2.0 instruction (disposition "
        "`xslt10-profile-excludes-xslt-2-0-instructions`). That is a declared profile "
        "non-goal, not a measured XSLT 1.0 defect.",
        "https://www.w3.org/TR/xslt",
    ),
    Capability(
        "XPath 3.1",
        ("xslt30",),
        "partial",
        ("output/output-0701", "output/output-0703", "output/output-0704", "output/output-0702"),
        "Selected XPath 3.1 cases pass; one selected JSON/HTML serialization case is "
        "non-passing (disposition `json-node-html-serialization`).",
        "https://www.w3.org/TR/xpath-31/",
    ),
    Capability(
        "XSD 1.1",
        ("xslt30",),
        "partial",
        (
            "validation/validation-1301",
            "import-schema/import-schema-164",
            "type-available/type-available-0151a",
            "regex-syntax/regex-syntax-0056a",
        ),
        "Selected XSD 1.1 cases pass; one selected regex-syntax validation case is "
        "non-passing (disposition `regex-syntax-validation-residuals-xslt30`).",
        "https://www.w3.org/TR/xmlschema11-1/",
    ),
    Capability(
        "JSON conversion functions",
        ("xslt30",),
        "supported",
        (
            "json-to-xml/json-to-xml-001",
            "json-to-xml/json-to-xml-003",
            "xml-to-json/xml-to-json-A001",
            "xml-to-json/xml-to-json-A011",
        ),
        "All selected JSON/XML conversion cases pass. This bounded probe does not "
        "claim the full JSON function suite or schema-validated json-to-xml output.",
        "https://www.w3.org/TR/xpath-functions-31/#json-functions",
    ),
    Capability(
        "Schema-aware processing",
        ("xslt30", "xslt20"),
        "partial",
        ("as/as-0151", "as/as-1701", "as/as-1702", "match/match-148"),
        "Selected schema-aware cases pass in both profiles; one selected typed-match case "
        "is non-passing in both profiles (dispositions `schema-aware-typed-processing-xslt30` "
        "and `schema-aware-typed-processing-xslt20`).",
        "https://www.w3.org/TR/xslt-30/#schema-aware",
    ),
    Capability(
        "Serialization",
        ("xslt30", "xslt20"),
        "partial",
        (
            "select/select-0701",
            "select/select-6101",
            "character-map/character-map-001",
            "character-map/character-map-026",
        ),
        "Selected serialization cases pass in both profiles; one selected character-map case "
        "is non-passing in xslt20 (disposition `xslt20-native-profile-excludes-xpath-3-0-syntax`).",
        "https://www.w3.org/TR/xslt-xquery-serialization-31/",
    ),
    Capability(
        "Higher-order functions",
        ("xslt30",),
        "partial",
        (
            "expand-text/cvt-014",
            "accumulator/accumulator-065",
            "accumulator/accumulator-066",
            "higher-order-functions/higher-order-functions-068",
        ),
        "Selected higher-order-function cases pass; one selected deep-recursion case is "
        "non-passing (disposition `deep-recursion-resource-limit`).",
        "https://www.w3.org/TR/xpath-functions-31/#higher-order-functions",
    ),
    Capability(
        "Dynamic evaluation",
        ("xslt30",),
        "partial",
        (
            "evaluate/evaluate-001",
            "evaluate/evaluate-002",
            "evaluate/evaluate-003",
            "evaluate/evaluate-015",
        ),
        "Selected xsl:evaluate cases pass; one selected dynamic-evaluation case is "
        "non-passing (disposition `evaluate-residuals`).",
        "https://www.w3.org/TR/xslt-30/#element-evaluate",
    ),
    Capability(
        "Backwards compatibility",
        ("xslt30", "xslt20"),
        "partial",
        (
            "avt/avt-1203",
            "select/select-3301",
            "select/select-3401",
            "format-number/format-number-038",
        ),
        "Selected backwards-compatibility cases pass in xslt30 and xslt20; one selected "
        "format-number case is non-passing in xslt20 (disposition "
        "`xslt20-native-profile-function-surface`).",
        "https://www.w3.org/TR/xslt-30/#backwards-compatibility",
    ),
    Capability(
        "DTD handling",
        ("xslt30", "xslt20", "xslt10"),
        "partial",
        ("match/match-013", "axes/axes-197", "id/id-004", "copy/copy-1301"),
        "Selected DTD-backed cases pass in all three profiles; one selected external-entity "
        "case is non-passing in all three profiles (dispositions "
        "`external-entities-not-retrieved-xslt30`, `external-entities-not-retrieved-xslt20`, "
        "and `external-entities-not-retrieved-xslt10`).",
        "https://www.w3.org/TR/xml/#dt-doctype",
    ),
    Capability(
        "Namespace axis",
        ("xslt30", "xslt20", "xslt10"),
        "partial",
        ("axes/axes-164", "axes/axes-166", "axes/axes-170", "axes/axes-052"),
        "Selected namespace-axis cases pass in all three profiles; one selected case is "
        "non-passing in all three profiles and remains unclassified in the checked-in "
        "dispositions.",
        "https://www.w3.org/TR/xpath-31/#axes",
    ),
    Capability(
        "Disabling output escaping",
        ("xslt30", "xslt20", "xslt10"),
        "partial",
        ("bug/bug-3201", "bug/bug-1203"),
        "One selected case passes in all three profiles; one selected case passes in xslt30 "
        "and xslt20 but is non-passing in xslt10 (disposition "
        "`xslt10-profile-excludes-xslt-2-0-instructions`).",
        "https://www.w3.org/TR/xslt-30/#disable-output-escaping",
    ),
    Capability(
        "Built-in derived types",
        ("xslt30", "xslt20"),
        "supported",
        ("as/as-0143", "as/as-0144", "as/as-0145"),
        "All selected built-in-derived-type cases pass in both profiles; this is a bounded "
        "probe, not a full conformance claim.",
        "https://www.w3.org/TR/xmlschema-2/#built-in-derived",
    ),
    Capability(
        "HTML4 output",
        ("xslt30",),
        "partial",
        (
            "output/output-0195",
            "result-document/result-document-0235",
            "result-document/result-document-1402",
        ),
        "Two selected HTML4 cases pass; one selected JSON-node HTML serialization case is "
        "non-passing in xslt30 (disposition `json-node-html-serialization`). Evidence covers "
        "xslt30 only.",
        "https://www.w3.org/TR/xslt-30/#HTML-output",
    ),
    Capability(
        "HTML5 output",
        ("xslt30",),
        "partial",
        (
            "output/output-0195b",
            "output/output-0195a",
            "result-document/result-document-1402b",
        ),
        "One selected HTML5 case passes; two selected cases are non-passing in xslt30 "
        "(dispositions `default-html-version-applicability` and "
        "`json-node-html-serialization`).",
        "https://www.w3.org/TR/xslt-xquery-serialization-31/#HTML-output",
    ),
    Capability(
        "XML 1.1",
        ("xslt30",),
        "unsupported",
        ("xml-to-json/xml-to-json-D015", "xml-to-json/xml-to-json-D017"),
        "The selected XML 1.1 cases report unsupported-feature in xslt30; XML 1.1 documents "
        "are outside the declared profile.",
        "https://www.w3.org/TR/xml11/",
    ),
    Capability(
        "Stylesheet processing instructions",
        ("xslt30",),
        "unsupported",
        (
            "embedded-stylesheet/embedded-stylesheet-001",
            "embedded-stylesheet/embedded-stylesheet-002",
        ),
        "The selected embedded-stylesheet cases report unsupported-feature in xslt30; "
        "stylesheet processing instructions are outside the declared profile.",
        "https://www.w3.org/TR/xslt-30/#stylesheet-processing-instruction",
    ),
    Capability(
        "Streaming",
        ("xslt30",),
        "optional-not-claimed",
        (),
        "Streaming is explicitly outside the non-streaming declared profile; no streaming "
        "case is claimed.",
        "https://www.w3.org/TR/xslt-30/#streaming",
    ),
    Capability(
        "Streaming fallback",
        ("xslt30",),
        "optional-not-claimed",
        (),
        "Streaming fallback is outside the non-streaming declared profile; no fallback case "
        "is claimed.",
        "https://www.w3.org/TR/xslt-30/#streaming-fallback",
    ),
)
