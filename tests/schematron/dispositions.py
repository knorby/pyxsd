"""Explicit adjudications for the pinned SchXslt corpus.

Dispositions are deliberately narrow.  A feature entry must name one
unsupported feature that a case actually requires; it can never exclude a
whole suite or a supported feature.  A validity entry must name a case whose
schema closure contains a report but no assert.  An expectation entry must
name the exact upstream expression it replaces.  Every entry names concrete
cases and carries a reason; validity and expectation entries also carry the
standards basis for the correction.
"""

from __future__ import annotations

import tomllib
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .catalog import CatalogError, schema_check_kinds, validate_expectation
from .model import CasePlan, CorpusCase

__all__ = [
    "Disposition",
    "DispositionError",
    "load_dispositions",
    "plan_cases",
    "validate_dispositions",
]

_KINDS = frozenset({"feature", "validity", "expectation", "oracle"})
_SCALAR_FIELDS = ("id", "kind", "feature", "reason", "standards")
_EXPECTATION_FIELDS = ("upstream_expectation", "replacement_expectation")
_FIELDS = frozenset(
    _SCALAR_FIELDS + _EXPECTATION_FIELDS + ("cases", "expected_valid", "added_expectations")
)


class DispositionError(Exception):
    """Raised when dispositions cannot be read or do not match the corpus."""


@dataclass(frozen=True)
class Disposition:
    """One adjudicated group of corpus cases."""

    id: str
    kind: str
    feature: str
    cases: tuple[str, ...]
    reason: str
    standards: str | None = None
    expected_valid: bool | None = None
    upstream_expectation: str | None = None
    replacement_expectation: str | None = None
    added_expectations: tuple[str, ...] = ()


def load_dispositions(path: Path) -> tuple[Disposition, ...]:
    """Read and shape-check the ``[[dispositions]]`` table from *path*."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DispositionError(f"{path}: cannot read dispositions: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise DispositionError(f"{path}: malformed TOML: {exc}") from exc

    unknown = set(data) - {"dispositions"}
    if unknown:
        raise DispositionError(f"{path}: unknown sections {sorted(unknown)}")
    entries = data.get("dispositions", [])
    if not isinstance(entries, list):
        raise DispositionError(f"{path}: expected a [[dispositions]] array of tables")

    dispositions: list[Disposition] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(entries, start=1):
        where = f"{path}: entry {index}"
        if not isinstance(entry, dict):
            raise DispositionError(f"{where}: entry is not a table")
        unknown_fields = set(entry) - _FIELDS
        if unknown_fields:
            raise DispositionError(f"{where}: unknown field {sorted(unknown_fields)[0]!r}")
        values = _entry_values(entry, where)
        disposition = Disposition(**values)  # type: ignore[arg-type]
        if not disposition.id.strip():
            raise DispositionError(f"{where}: id must be non-empty")
        if disposition.id in seen_ids:
            raise DispositionError(f"{where}: duplicate disposition id {disposition.id!r}")
        seen_ids.add(disposition.id)
        dispositions.append(disposition)
    return tuple(dispositions)


def _entry_values(entry: dict[str, object], where: str) -> dict[str, object]:
    for field in ("id", "kind", "feature", "reason"):
        value = entry.get(field)
        if not isinstance(value, str):
            raise DispositionError(f"{where}: {field} must be a string")
    kind = entry["kind"]
    assert isinstance(kind, str)
    if kind not in _KINDS:
        raise DispositionError(f"{where}: unknown kind {kind!r}")

    raw_cases = entry.get("cases")
    if not isinstance(raw_cases, list) or not all(isinstance(item, str) for item in raw_cases):
        raise DispositionError(f"{where}: cases must be an array of strings")
    if not raw_cases:
        raise DispositionError(f"{where}: no cases listed")
    if len(set(raw_cases)) != len(raw_cases):
        raise DispositionError(f"{where}: duplicate case in one disposition")

    standards = entry.get("standards")
    if standards is not None and not isinstance(standards, str):
        raise DispositionError(f"{where}: standards must be a string")
    expected_valid = entry.get("expected_valid")
    if expected_valid is not None and not isinstance(expected_valid, bool):
        raise DispositionError(f"{where}: expected_valid must be a boolean")
    upstream = entry.get("upstream_expectation")
    if upstream is not None and not isinstance(upstream, str):
        raise DispositionError(f"{where}: upstream_expectation must be a string")
    replacement = entry.get("replacement_expectation")
    if replacement is not None and not isinstance(replacement, str):
        raise DispositionError(f"{where}: replacement_expectation must be a string")
    raw_added = entry.get("added_expectations", [])
    if not isinstance(raw_added, list) or not all(
        isinstance(item, str) and item.strip() for item in raw_added
    ):
        raise DispositionError(f"{where}: added_expectations must be an array of strings")
    if len(set(raw_added)) != len(raw_added):
        raise DispositionError(f"{where}: duplicate added expectation")
    added = tuple(raw_added)

    if kind == "feature":
        if expected_valid is not None or upstream is not None or replacement is not None:
            raise DispositionError(
                f"{where}: a feature disposition must not carry validity or expectation fields"
            )
        if added:
            raise DispositionError(
                f"{where}: a feature disposition must not carry added expectations"
            )
        if standards is not None:
            raise DispositionError(f"{where}: a feature disposition must not carry standards")
    elif kind == "validity":
        if expected_valid is None:
            raise DispositionError(f"{where}: validity requires expected_valid")
        if not standards or not standards.strip():
            raise DispositionError(f"{where}: validity requires standards")
        if upstream is not None or replacement is not None or added:
            raise DispositionError(
                f"{where}: a validity disposition must not carry expectation fields"
            )
    elif kind == "expectation":
        if not upstream or not upstream.strip():
            raise DispositionError(f"{where}: expectation requires upstream_expectation")
        if not replacement or not replacement.strip():
            raise DispositionError(f"{where}: expectation requires replacement_expectation")
        if not standards or not standards.strip():
            raise DispositionError(f"{where}: expectation requires standards")
        if expected_valid is not None or added:
            raise DispositionError(
                f"{where}: an expectation disposition must not carry expected_valid "
                "or added_expectations"
            )
    else:
        if not added:
            raise DispositionError(f"{where}: oracle requires added_expectations")
        if not standards or not standards.strip():
            raise DispositionError(f"{where}: oracle requires standards")
        if expected_valid is not None or upstream is not None or replacement is not None:
            raise DispositionError(
                f"{where}: an oracle disposition must not carry validity or replacement fields"
            )

    return {
        "id": entry["id"],
        "kind": kind,
        "feature": entry["feature"],
        "cases": tuple(raw_cases),
        "reason": entry["reason"],
        "standards": standards,
        "expected_valid": expected_valid,
        "upstream_expectation": upstream,
        "replacement_expectation": replacement,
        "added_expectations": added,
    }


def validate_dispositions(
    dispositions: tuple[Disposition, ...],
    cases: Mapping[str, CorpusCase],
) -> None:
    """Check dispositions against the closed feature vocabulary and corpus."""
    problems: list[str] = []
    claimed_features: set[tuple[str, str]] = set()
    claimed_validity: set[str] = set()
    claimed_expectations: set[tuple[str, str]] = set()
    claimed_oracles: set[str] = set()
    kinds_by_case: dict[str, set[str]] = defaultdict(set)
    seen_ids: set[str] = set()

    for entry in dispositions:
        label = entry.id or "<blank id>"
        if not entry.id.strip():
            problems.append(f"{label}: tracking id is blank")
        elif entry.id in seen_ids:
            problems.append(f"{label}: duplicate tracking id")
        else:
            seen_ids.add(entry.id)
        if entry.kind not in _KINDS:
            problems.append(f"{label}: unknown kind {entry.kind!r}")
            continue
        if not entry.feature.strip():
            problems.append(f"{label}: feature is blank")
        if not entry.reason.strip():
            problems.append(f"{label}: reason is blank")
        if entry.kind in {"validity", "expectation", "oracle"} and not (
            entry.standards and entry.standards.strip()
        ):
            problems.append(f"{label}: standards is blank")
        if not entry.cases:
            problems.append(f"{label}: no cases listed")

        for case_id in entry.cases:
            case = cases.get(case_id)
            if case is None:
                problems.append(f"{label}: unknown case {case_id!r}")
                continue
            if entry.kind == "feature":
                _validate_feature_entry(
                    entry,
                    case,
                    label,
                    claimed_features,
                    kinds_by_case,
                    problems,
                )
            elif entry.kind == "validity":
                _validate_validity_entry(
                    entry,
                    case,
                    label,
                    claimed_validity,
                    kinds_by_case,
                    problems,
                )
            elif entry.kind == "expectation":
                _validate_expectation_entry(
                    entry,
                    case,
                    label,
                    claimed_expectations,
                    kinds_by_case,
                    problems,
                )
            else:
                _validate_oracle_entry(
                    entry,
                    case,
                    label,
                    claimed_oracles,
                    kinds_by_case,
                    problems,
                )

    for case_id in sorted(claimed_oracles):
        if case_id not in claimed_validity:
            problems.append(
                f"case {case_id!r} has a runtime oracle without a validity adjudication"
            )
    for case_id, case in sorted(cases.items()):
        for feature in case.unsupported_features:
            if (case_id, feature) not in claimed_features:
                problems.append(
                    f"case {case_id!r} has unsupported feature {feature!r} "
                    "with no feature disposition"
                )
    if problems:
        raise DispositionError("\n".join(problems))


def _validate_feature_entry(
    entry: Disposition,
    case: CorpusCase,
    label: str,
    claimed_features: set[tuple[str, str]],
    kinds_by_case: dict[str, set[str]],
    problems: list[str],
) -> None:
    key = (case.id, entry.feature)
    if key in claimed_features:
        problems.append(f"{label}: duplicate claim for feature {entry.feature!r}")
    claimed_features.add(key)
    if entry.feature not in case.unsupported_features:
        problems.append(f"{label}: case {case.id!r} does not require feature {entry.feature!r}")
    kinds_by_case[case.id].add("feature")
    if kinds_by_case[case.id] & {"validity", "expectation", "oracle"}:
        problems.append(
            f"{label}: cannot mix a feature exclusion with validity or expectation "
            f"adjudication for case {case.id!r}"
        )


def _validate_validity_entry(
    entry: Disposition,
    case: CorpusCase,
    label: str,
    claimed_validity: set[str],
    kinds_by_case: dict[str, set[str]],
    problems: list[str],
) -> None:
    kinds_by_case[case.id].add("validity")
    if "feature" in kinds_by_case[case.id]:
        problems.append(
            f"{label}: cannot mix a feature exclusion with validity or expectation "
            f"adjudication for case {case.id!r}"
        )
    if case.id in claimed_validity:
        problems.append(f"{label}: duplicate validity claim for case {case.id!r}")
    claimed_validity.add(case.id)
    if case.expect_valid:
        problems.append(f'{label}: case {case.id!r} does not dispute expectValid="true"')
    if entry.expected_valid is not True:
        problems.append(f"{label}: successful-report validity must adjudicate expected_valid=true")
    try:
        kinds = schema_check_kinds(case.schema, root=case.schema.parent)
    except CatalogError as exc:
        problems.append(f"{label}: cannot inspect schema closure: {exc}")
        return
    if "assert" in kinds:
        problems.append(f"{label}: case {case.id!r} has a sch:assert in its schema closure")
    if "report" not in kinds:
        problems.append(f"{label}: case {case.id!r} has no sch:report in its schema closure")


def _validate_expectation_entry(
    entry: Disposition,
    case: CorpusCase,
    label: str,
    claimed_expectations: set[tuple[str, str]],
    kinds_by_case: dict[str, set[str]],
    problems: list[str],
) -> None:
    kinds_by_case[case.id].add("expectation")
    if "feature" in kinds_by_case[case.id]:
        problems.append(
            f"{label}: cannot mix a feature exclusion with validity or expectation "
            f"adjudication for case {case.id!r}"
        )
    upstream = entry.upstream_expectation or ""
    replacement = entry.replacement_expectation or ""
    key = (case.id, upstream)
    if key in claimed_expectations:
        problems.append(f"{label}: duplicate expectation claim for case {case.id!r}")
    claimed_expectations.add(key)
    if upstream not in case.expectations:
        problems.append(f"{label}: case {case.id!r} does not declare expectation {upstream!r}")
    if replacement == upstream:
        problems.append(f"{label}: replacement expectation must differ")
    try:
        validate_expectation(replacement)
    except CatalogError as exc:
        problems.append(f"{label}: replacement {exc}")


def _validate_oracle_entry(
    entry: Disposition,
    case: CorpusCase,
    label: str,
    claimed_oracles: set[str],
    kinds_by_case: dict[str, set[str]],
    problems: list[str],
) -> None:
    kinds_by_case[case.id].add("oracle")
    if "feature" in kinds_by_case[case.id]:
        problems.append(
            f"{label}: cannot mix a feature exclusion with a runtime oracle for case {case.id!r}"
        )
    if case.id in claimed_oracles:
        problems.append(f"{label}: duplicate runtime oracle for case {case.id!r}")
    claimed_oracles.add(case.id)
    for expression in entry.added_expectations:
        if expression in case.expectations:
            problems.append(
                f"{label}: case {case.id!r} already declares expectation {expression!r}"
            )
        try:
            validate_expectation(expression)
        except CatalogError as exc:
            problems.append(f"{label}: added expectation {exc}")


def plan_cases(
    dispositions: tuple[Disposition, ...],
    cases: Mapping[str, CorpusCase],
) -> tuple[CasePlan, ...]:
    """Resolve every case to its adjudicated plan, in mapping order."""
    validate_dispositions(dispositions, cases)
    entries: dict[str, list[Disposition]] = defaultdict(list)
    for entry in dispositions:
        for case_id in entry.cases:
            entries[case_id].append(entry)

    plans: list[CasePlan] = []
    for case_id, case in cases.items():
        case_entries = entries[case_id]
        excluded = tuple(entry.feature for entry in case_entries if entry.kind == "feature")
        expected_valid = case.expect_valid
        expectations = list(case.expectations)
        adjudications: list[str] = []
        for entry in case_entries:
            if entry.kind == "validity":
                assert entry.expected_valid is not None
                expected_valid = entry.expected_valid
                adjudications.append(f"{entry.id}: {entry.standards}")
            elif entry.kind == "expectation":
                assert entry.upstream_expectation is not None
                assert entry.replacement_expectation is not None
                index = expectations.index(entry.upstream_expectation)
                expectations[index] = entry.replacement_expectation
                adjudications.append(f"{entry.id}: {entry.standards}")
            elif entry.kind == "oracle":
                expectations.extend(entry.added_expectations)
                adjudications.append(f"{entry.id}: {entry.standards}")
        plans.append(
            CasePlan(
                case=case,
                expected_valid=expected_valid,
                expectations=tuple(expectations),
                excluded_features=excluded,
                adjudications=tuple(adjudications),
            )
        )
    return tuple(plans)
