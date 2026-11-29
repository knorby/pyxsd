"""Execute adjudicated SchXslt cases and classify every reached verdict.

Compilation and validation failures are adapter gaps: an unreadable schema, an
unsupported expression, an exhausted budget, or an unexpected crash never
counts as validity.  A native verdict that contradicts the plan is a failure,
as is a requested SVRL structure that does not hold.  Serialization and SVRL
parsing failures are output failures, not gaps, because the native verdict was
reached and the requested report could not be compared.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import cast

from pyxsd.exceptions import PyXSDError
from pyxsd.schematron import (
    SchematronCompileError,
    SchematronEvaluationError,
    SchematronLimitError,
    SchematronReport,
    SchematronSchema,
)
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xpath.engine import XPathEngine
from pyxsd.xpath.environment import ExpressionEnvironment, Focus, XPathStaticContext

from .catalog import EXPECTATION_NAMESPACES
from .model import (
    CaseFailure,
    CasePlan,
    CaseResult,
    CorpusCase,
    ExpectationResult,
    Outcome,
)

__all__ = [
    "ExpectationError",
    "SchematronDriver",
    "SvrlError",
    "evaluate_expectation",
    "format_results",
    "summarize",
]

Compiler = Callable[[Path, str], SchematronSchema]
Validator = Callable[[SchematronSchema, CorpusCase], SchematronReport]
Evaluator = Callable[[str, str], bool]


class SvrlError(Exception):
    """The serialized report is not well-formed SVRL and cannot be compared."""


class ExpectationError(Exception):
    """An SVRL expectation could not be evaluated."""


def evaluate_expectation(svrl: str, expression: str) -> bool:
    """Evaluate one SVRL XPath expectation through the public XPath API.

    The report is parsed once into XDM; ``svrl`` and ``xml`` are bound to
    their standard namespaces.  A malformed report raises
    :class:`SvrlError`; a parse or evaluation failure in the expression raises
    :class:`ExpectationError`.
    """
    try:
        document = XdmDocument.parse(svrl.encode("utf-8"), source_name="<svrl>")
    except Exception as exc:
        raise SvrlError(f"SVRL is not well-formed: {exc}") from exc

    engine = XPathEngine("3.1")
    static = XPathStaticContext(namespaces=EXPECTATION_NAMESPACES)
    try:
        compiled = engine.compile(f"boolean({expression})", static)
        sequence = engine.evaluate(
            compiled,
            ExpressionEnvironment(),
            focus=Focus.singleton(document),
        )
    except Exception as exc:
        raise ExpectationError(
            f"expectation could not be evaluated: {expression!r}: {exc}"
        ) from exc
    return bool(cast(XdmAtomic, sequence[0]).value)


class SchematronDriver:
    """Run adjudicated corpus plans through the public Schematron API.

    The compiler, validator, and SVRL evaluator are replaceable so synthetic
    tests can force every failure classification without depending on a
    particular engine defect.
    """

    def __init__(
        self,
        *,
        compiler: Compiler | None = None,
        validator: Validator | None = None,
        evaluator: Evaluator | None = None,
    ) -> None:
        self._compiler = compiler or _compile_case
        self._validator = validator or _validate_case
        self._evaluator = evaluator or evaluate_expectation

    def run(self, plan: CasePlan) -> CaseResult:
        """Compile, validate, and compare one case plan."""
        case = plan.case
        if plan.excluded:
            return CaseResult(
                case=case,
                outcome=Outcome.PROFILE_EXCLUDED,
                detail="unsupported feature(s): " + ", ".join(plan.excluded_features),
                adjudications=plan.adjudications,
            )

        try:
            schema = self._compiler(case.schema, case.query_binding)
        except SchematronLimitError as exc:
            return _gap(plan, CaseFailure.LIMIT, f"limit: {exc}")
        except SchematronCompileError as exc:
            return _gap(plan, CaseFailure.COMPILE_ERROR, f"compile error: {exc}")
        except PyXSDError as exc:
            return _gap(
                plan,
                CaseFailure.COMPILE_ERROR,
                f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # the taxonomy records every crash
            return _gap(plan, CaseFailure.CRASH, f"{type(exc).__name__}: {exc}")

        try:
            report = self._validator(schema, case)
        except SchematronLimitError as exc:
            return _gap(plan, CaseFailure.LIMIT, f"limit: {exc}")
        except SchematronEvaluationError as exc:
            return _gap(
                plan,
                CaseFailure.EVALUATION_ERROR,
                f"evaluation error: {exc}",
            )
        except PyXSDError as exc:
            return _gap(
                plan,
                CaseFailure.EVALUATION_ERROR,
                f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # the taxonomy records every crash
            return _gap(plan, CaseFailure.CRASH, f"{type(exc).__name__}: {exc}")

        actual_valid = bool(report.is_valid)
        if actual_valid != plan.expected_valid:
            return CaseResult(
                case=case,
                outcome=Outcome.FAIL,
                failure=CaseFailure.WRONG_VERDICT,
                expected_valid=plan.expected_valid,
                actual_valid=actual_valid,
                detail=(
                    "native validity mismatch: "
                    f"expected {plan.expected_valid}, observed {actual_valid}"
                ),
                adjudications=plan.adjudications,
            )

        results: list[ExpectationResult] = []
        if not plan.expectations:
            return CaseResult(
                case=case,
                outcome=Outcome.PASS,
                expected_valid=plan.expected_valid,
                actual_valid=actual_valid,
                adjudications=plan.adjudications,
            )

        try:
            svrl = report.to_svrl()
        except Exception as exc:  # no SVRL was obtained; this is a gap, not a verdict
            return CaseResult(
                case=case,
                outcome=Outcome.ADAPTER_GAP,
                failure=CaseFailure.SERIALIZATION_ERROR,
                expected_valid=plan.expected_valid,
                actual_valid=actual_valid,
                detail=f"SVRL serialization failed: {type(exc).__name__}: {exc}",
                adjudications=plan.adjudications,
            )

        for expression in plan.expectations:
            try:
                satisfied = self._evaluator(svrl, expression)
            except SvrlError as exc:
                return CaseResult(
                    case=case,
                    outcome=Outcome.FAIL,
                    failure=CaseFailure.SVRL_ERROR,
                    expected_valid=plan.expected_valid,
                    actual_valid=actual_valid,
                    expectations=tuple(results),
                    detail=f"SVRL is not well-formed: {exc}",
                    adjudications=plan.adjudications,
                )
            except Exception as exc:  # every evaluator failure is a gap
                return CaseResult(
                    case=case,
                    outcome=Outcome.ADAPTER_GAP,
                    failure=CaseFailure.EXPECTATION_ERROR,
                    expected_valid=plan.expected_valid,
                    actual_valid=actual_valid,
                    expectations=tuple(results),
                    detail=(f"SVRL expectation could not be evaluated: {expression!r}: {exc}"),
                    adjudications=plan.adjudications,
                )
            results.append(
                ExpectationResult(
                    expression=expression,
                    satisfied=satisfied,
                    replacement=expression not in case.expectations,
                )
            )
            if not satisfied:
                return CaseResult(
                    case=case,
                    outcome=Outcome.FAIL,
                    failure=CaseFailure.WRONG_SVRL,
                    expected_valid=plan.expected_valid,
                    actual_valid=actual_valid,
                    expectations=tuple(results),
                    detail=f"SVRL expectation not satisfied: {expression}",
                    adjudications=plan.adjudications,
                )

        return CaseResult(
            case=case,
            outcome=Outcome.PASS,
            expected_valid=plan.expected_valid,
            actual_valid=actual_valid,
            expectations=tuple(results),
            adjudications=plan.adjudications,
        )

    def run_all(self, plans: Iterable[CasePlan]) -> tuple[CaseResult, ...]:
        """Run every plan in order."""
        return tuple(self.run(plan) for plan in plans)


def _compile_case(path: Path, binding: str) -> SchematronSchema:
    return SchematronSchema.compile(path, query_binding=binding)


def _validate_case(schema: SchematronSchema, case: CorpusCase) -> SchematronReport:
    return schema.validate(case.document, phase=case.phase)


def _gap(plan: CasePlan, failure: CaseFailure, detail: str) -> CaseResult:
    return CaseResult(
        case=plan.case,
        outcome=Outcome.ADAPTER_GAP,
        failure=failure,
        expected_valid=plan.expected_valid,
        actual_valid=None,
        detail=detail,
        adjudications=plan.adjudications,
    )


def summarize(results: Iterable[CaseResult]) -> dict[Outcome, int]:
    """Count settled outcomes, including zero counts for the whole taxonomy."""
    counts: Counter[Outcome] = Counter()
    for result in results:
        counts[result.outcome] += 1
    return {outcome: counts[outcome] for outcome in Outcome}


def format_results(results: Iterable[CaseResult]) -> str:
    """Render every non-passing result in stable input order."""
    lines: list[str] = []
    for result in results:
        if result.outcome is Outcome.PASS:
            continue
        detail = f": {result.detail}" if result.detail else ""
        lines.append(f"{result.case.id}: {result.outcome.value} ({result.failure.value}){detail}")
    return "\n".join(lines)
