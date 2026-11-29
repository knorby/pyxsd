"""Corpus case model and verdict taxonomy for the pinned SchXslt suite.

A case is one upstream ``testcase`` assertion: a Schematron schema, a primary
XML instance, optional subordinate documents, an upstream ``expectValid``
flag, and optional SVRL XPath expectations.  A case carries catalog facts
only.  The expected verdict after standards adjudication is a
:class:`CasePlan`.

The outcome taxonomy keeps a contradicting verdict distinct from an inability
to reach one.  A compile error, dynamic evaluation error, exhausted budget, or
unexpected crash is an adapter gap.  Only an actual native or SVRL verdict
that contradicts the plan is a failure.
"""

from __future__ import annotations

import enum
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "RUN_FULL_CORPUS_ENV",
    "SUPPORTED_FEATURES",
    "SUPPORTED_QUERY_BINDINGS",
    "CaseFailure",
    "CasePlan",
    "CaseResult",
    "CorpusCase",
    "ExpectationResult",
    "Outcome",
    "corpus_enabled",
    "validate_case_id",
]

#: Set to ``1`` to execute the pinned corpus.  Synthetic harness tests always run.
RUN_FULL_CORPUS_ENV = "PYXSD_RUN_SCHEMATRON"

#: Query bindings the native engine implements.
SUPPORTED_QUERY_BINDINGS = frozenset({"xslt", "xslt2", "xslt3"})

#: Upstream case features the harness knows how to execute.
SUPPORTED_FEATURES = frozenset({"svrl"})

_CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def validate_case_id(value: str) -> str:
    """Return *value* when it is a stable ASCII case component.

    Case IDs become directory names beneath the derived case tree, so an ID
    may contain only ASCII letters, digits, ``.``, ``_``, and ``-`` and must
    start with an alphanumeric character.  Absolute paths, parent traversal,
    separators, spaces, and non-ASCII identifiers are rejected.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("case id must be a non-empty string")
    if not _CASE_ID.fullmatch(value):
        raise ValueError(f"case id must be a stable ASCII component: {value!r}")
    return value


@dataclass(frozen=True)
class CorpusCase:
    """One auditable assertion from the pinned SchXslt suite.

    ``schema`` and ``document`` are materialized under the case directory;
    ``documents`` includes every materialized document in authored order.
    ``expect_valid`` is the upstream ``testcase/@expectValid`` claim and is
    never rewritten.  ``query_binding`` is the binding selected for this run.
    ``features`` are upstream feature tokens.  ``expectations`` are authored
    SVRL XPath expectations.  ``source`` is the case path relative to the
    corpus root.
    """

    id: str
    schema: Path
    document: Path
    documents: tuple[Path, ...]
    phase: str | None
    expect_valid: bool
    query_binding: str
    features: tuple[str, ...]
    expectations: tuple[str, ...]
    source: str

    def __post_init__(self) -> None:
        validate_case_id(self.id)
        object.__setattr__(self, "documents", tuple(self.documents))
        object.__setattr__(self, "features", tuple(self.features))
        object.__setattr__(self, "expectations", tuple(self.expectations))
        if not self.documents:
            raise ValueError("a case requires at least one documents entry")
        if self.document not in self.documents:
            raise ValueError("the case document must appear in documents")
        if self.phase is not None and not self.phase.strip():
            raise ValueError("a case phase must be non-blank when present")
        if not isinstance(self.expect_valid, bool):
            raise ValueError("expect_valid must be a boolean")
        if not isinstance(self.query_binding, str) or not self.query_binding.strip():
            raise ValueError("a case query binding must be non-blank")
        if any(not isinstance(feature, str) or not feature for feature in self.features):
            raise ValueError("case features must be non-empty strings")
        if any(
            not isinstance(expectation, str) or not expectation.strip()
            for expectation in self.expectations
        ):
            raise ValueError("case expectations must be non-empty strings")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("a case source must be non-blank")

    @property
    def required_features(self) -> tuple[str, ...]:
        """Every feature this case needs, including an unsupported binding."""
        requirements = list(self.features)
        if self.query_binding not in SUPPORTED_QUERY_BINDINGS:
            requirements.append(f"queryBinding:{self.query_binding}")
        return tuple(requirements)

    @property
    def unsupported_features(self) -> tuple[str, ...]:
        """Requirements the harness cannot execute without a disposition."""
        return tuple(
            feature for feature in self.required_features if not _feature_supported(feature)
        )


def _feature_supported(feature: str) -> bool:
    if feature in SUPPORTED_FEATURES:
        return True
    prefix, separator, binding = feature.partition(":")
    return prefix == "queryBinding" and bool(separator) and binding in SUPPORTED_QUERY_BINDINGS


@dataclass(frozen=True)
class CasePlan:
    """One case's adjudicated expectation for this run.

    ``expected_valid`` is the standards-based native verdict.  ``expectations``
    keeps authored order and applies any explicit replacement.  ``excluded``
    cases are never compiled.  ``adjudications`` records the reasons for every
    standards correction, in disposition order.
    """

    case: CorpusCase
    expected_valid: bool
    expectations: tuple[str, ...]
    excluded_features: tuple[str, ...] = ()
    adjudications: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "expectations", tuple(self.expectations))
        object.__setattr__(self, "excluded_features", tuple(self.excluded_features))
        object.__setattr__(self, "adjudications", tuple(self.adjudications))

    @property
    def excluded(self) -> bool:
        """Whether an explicit feature disposition excludes this case."""
        return bool(self.excluded_features)


class Outcome(enum.StrEnum):
    """The settled classification of one tested case."""

    #: Native validity and every SVRL expectation matched the adjudicated plan.
    PASS = "pass"
    #: A native or structural verdict contradicted the adjudicated plan.
    FAIL = "fail"
    #: No verdict was reached: unsupported behavior, crash, error, or a limit.
    ADAPTER_GAP = "adapter-gap"
    #: An explicit feature disposition excludes the case from this run.
    PROFILE_EXCLUDED = "profile-excluded"


class CaseFailure(enum.StrEnum):
    """The audit-level reason behind a :class:`CaseResult`."""

    NONE = "none"
    WRONG_VERDICT = "wrong-verdict"
    WRONG_SVRL = "wrong-svrl"
    COMPILE_ERROR = "compile-error"
    EVALUATION_ERROR = "evaluation-error"
    LIMIT = "limit"
    CRASH = "crash"
    EXPECTATION_ERROR = "expectation-error"
    SERIALIZATION_ERROR = "serialization-error"
    SVRL_ERROR = "svrl-error"


@dataclass(frozen=True)
class ExpectationResult:
    """One SVRL XPath expectation and whether the report satisfied it."""

    expression: str
    satisfied: bool
    replacement: bool = False


@dataclass(frozen=True)
class CaseResult:
    """One tested case, its settled outcome, and deterministic audit detail."""

    case: CorpusCase
    outcome: Outcome
    failure: CaseFailure = CaseFailure.NONE
    expected_valid: bool | None = None
    actual_valid: bool | None = None
    expectations: tuple[ExpectationResult, ...] = ()
    detail: str | None = None
    adjudications: tuple[str, ...] = ()

    @property
    def satisfies_expectation(self) -> bool:
        """Whether the result is a matching verdict for the case."""
        return self.outcome is Outcome.PASS


def corpus_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether full pinned-corpus execution was explicitly requested."""
    source = os.environ if environ is None else environ
    return source.get(RUN_FULL_CORPUS_ENV) == "1"
