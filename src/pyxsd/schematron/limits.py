"""Immutable budget declarations for Schematron compilation and validation.

``None`` leaves a budget unlimited, which preserves the core's behavior on
trusted input.  A configured budget is a non-negative integer and the bound is
inclusive: observing exactly the configured work count succeeds, and the next
unit raises :class:`~pyxsd.schematron.errors.SchematronLimitError`.  Boolean
and non-integer values are rejected rather than coerced.  Exhaustion never
turns into semantic invalidity.

Compilation and validation limits are separate types because expansion and
report-retention bounds differ from XSLT execution bounds.  ``execution``
reuses the existing :class:`~pyxsd.xslt.runtime.frames.ExecutionLimits` so one
validation charges nested expression work to the same budget contract as the
internal XSLT host.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields

from pyxsd.schematron.errors import SchematronLimitError
from pyxsd.xslt.runtime.frames import ExecutionLimits

__all__ = [
    "SchematronBudgetCounter",
    "SchematronCompileLimits",
    "SchematronValidationLimits",
]


def _validate_budget(name: str, value: int | None) -> None:
    """Accept a non-negative integer or ``None``; reject everything else."""
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Schematron budget {name} must be a non-negative integer or None")


@dataclass(frozen=True, slots=True)
class SchematronCompileLimits:
    """Optional budgets for resolve, expansion, and expression compilation.

    ``max_resources`` counts admitted source resources, including the root.
    ``max_expanded_elements`` counts source elements produced by include,
    external-extends, and abstract expansion together, so one value bounds the
    combined work of both stages rather than each stage on its own.
    ``max_expressions`` counts compiled query expressions.  A zero budget
    admits no unit of that work.
    """

    max_resources: int | None = None
    max_expanded_elements: int | None = None
    max_expressions: int | None = None

    def __post_init__(self) -> None:
        for limit in fields(self):
            _validate_budget(limit.name, getattr(self, limit.name))


@dataclass(frozen=True, slots=True)
class SchematronValidationLimits:
    """Optional budgets for one validation invocation.

    ``max_outcomes`` bounds retained outcomes; ``max_sequence_items`` bounds
    any single sequence the driver materializes or retains, in particular a
    ``rule/@visit-each`` result and a schema-parameter default.  The check
    happens on the returned sequence's length before the driver traverses,
    charges per-item work for, or previews it, so a large selection raises
    without multiplying work per item or retaining the sequence.  The XPath
    engine still materializes one dispatch's result; ``execution.max_steps``
    cannot interrupt work inside that dispatch, so ``max_sequence_items`` is
    the sequence-size bound, not ``max_steps``.

    ``execution`` carries the XSLT execution budgets used by the expression
    host.  A zero ``max_outcomes`` retains no outcome and therefore raises on
    the first produced outcome; a zero ``max_sequence_items`` rejects any
    non-empty sequence.
    """

    max_outcomes: int | None = None
    max_sequence_items: int | None = None
    execution: ExecutionLimits = field(default_factory=ExecutionLimits)

    def __post_init__(self) -> None:
        _validate_budget("max_outcomes", self.max_outcomes)
        _validate_budget("max_sequence_items", self.max_sequence_items)
        if not isinstance(self.execution, ExecutionLimits):
            raise TypeError("Schematron validation execution must be an ExecutionLimits value")


def _stage_counter(
    limits: SchematronCompileLimits | SchematronValidationLimits | None,
    counter: SchematronBudgetCounter | None,
    stage: str,
) -> SchematronBudgetCounter:
    """Return the shared stage *counter*, or a fresh one for *limits*.

    A pipeline that runs several stages under one budget creates one counter
    and hands it to each stage, so the stages observe one cumulative count
    instead of restarting the budget between them.  A stage called on its own
    passes only ``limits``.  Passing both is ambiguous and is rejected.
    """
    if counter is None:
        return SchematronBudgetCounter(stage, limits)
    if limits is not None:
        raise ValueError("supply either limits or a shared counter, not both")
    return counter


_COMPILE_BUDGETS = frozenset(limit.name for limit in fields(SchematronCompileLimits))
_VALIDATION_BUDGETS = frozenset(limit.name for limit in fields(SchematronValidationLimits)) - {
    "execution"
}
_ALL_BUDGETS = _COMPILE_BUDGETS | _VALIDATION_BUDGETS


class SchematronBudgetCounter:
    """One stage's running observation of the configured budgets.

    A counter is per compilation or per validation; it counts each budget
    name independently and never mutates its limits value.  ``stage`` names
    the work being charged.  The counter accepts only budgets that belong to
    the supplied limits type, so a validation counter cannot charge a
    compile-only budget by accident.
    """

    def __init__(
        self,
        stage: str,
        limits: SchematronCompileLimits | SchematronValidationLimits | None = None,
    ) -> None:
        self._stage = stage
        self._limits = limits
        self._observed: dict[str, int] = {}

    @property
    def stage(self) -> str:
        """The compilation or validation stage this counter charges."""
        return self._stage

    def consume(self, budget: str, amount: int = 1) -> None:
        """Record *amount* units of *budget*, raising when the bound is crossed."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError("amount must be a non-negative integer")
        configured = self._configured(budget)
        observed = self._observed.get(budget, 0) + amount
        self._observed[budget] = observed
        if configured is not None and observed > configured:
            raise SchematronLimitError(self._stage, budget, configured, observed)

    def observe(self, budget: str, observed: int) -> None:
        """Check *observed* as a high-water mark without charging the budget.

        Repeated observations never accumulate, and a successful observation
        leaves cumulative :meth:`consume` counts untouched.
        """
        if isinstance(observed, bool) or not isinstance(observed, int) or observed < 0:
            raise ValueError("observed must be a non-negative integer")
        configured = self._configured(budget)
        if configured is not None and observed > configured:
            raise SchematronLimitError(self._stage, budget, configured, observed)

    def _configured(self, budget: str) -> int | None:
        if isinstance(self._limits, SchematronValidationLimits):
            known = _VALIDATION_BUDGETS
        elif isinstance(self._limits, SchematronCompileLimits):
            known = _COMPILE_BUDGETS
        else:
            known = _ALL_BUDGETS
        if budget not in known:
            raise ValueError(f"unknown Schematron budget {budget!r}")
        if self._limits is None:
            return None
        return getattr(self._limits, budget)
