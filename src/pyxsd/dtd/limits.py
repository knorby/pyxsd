"""Resource and diagnostic budgets for standalone DTD operations."""

from __future__ import annotations

from dataclasses import dataclass, fields

from ..validation import ValidationIssue, ValidationReport
from .errors import DTDLimitError

__all__ = ["DTDLimits"]


@dataclass(frozen=True, slots=True)
class DTDLimits:
    """Finite resource and diagnostic budgets for one DTD operation.

    Fields take positive integers or ``None`` to disable the specified
    budget. An exceeded work or resource budget raises
    :class:`~pyxsd.dtd.errors.DTDLimitError`. Diagnostic retention limits
    affect the report's evidence without changing its verdict.
    """

    max_declarations: int | None = 100_000
    max_content_model_nodes: int | None = 200_000
    max_content_model_depth: int | None = 1_000
    max_entity_depth: int | None = 64
    max_entity_expansions: int | None = 1_000_000
    max_expanded_bytes: int | None = 268_435_456
    max_expanded_characters: int | None = 67_108_864
    max_validation_steps: int | None = 10_000_000
    max_diagnostics: int | None = 1_000
    max_message_bytes: int | None = 4_096

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"{field.name} must be a positive integer or None")

    @classmethod
    def unlimited(cls) -> DTDLimits:
        """Disable all DTD budgets for an explicitly trusted input."""
        return cls(**dict.fromkeys(field.name for field in fields(cls)))


class _Budget:
    def __init__(self, limits: DTDLimits, stage: str) -> None:
        self.limits = limits
        self.stage = stage
        self._consumed: dict[str, int] = {}

    def consume(self, name: str, amount: int = 1) -> None:
        total = self._consumed.get(name, 0) + amount
        self.observe(name, total)
        self._consumed[name] = total

    def observe(self, name: str, value: int) -> None:
        limit = getattr(self.limits, name)
        if limit is not None and value > limit:
            raise DTDLimitError(self.stage, name, limit, value)


class _DTDReport(ValidationReport):
    metadata: dict[str, object]

    def __init__(self, limits: DTDLimits) -> None:
        super().__init__(
            max_issues=limits.max_diagnostics,
            max_message_bytes=limits.max_message_bytes,
            diagnostics_complete=True,
        )
        self.metadata = {}

    def _retain(self, issue: ValidationIssue) -> None:
        previous_count = len(self)
        super()._retain(issue)
        if len(self) == previous_count or self._issues[-1].message != issue.message:
            self._set_diagnostics_complete(False)


def new_dtd_report(limits: DTDLimits) -> _DTDReport:
    """Start a report with bounded evidence retention and complete counts."""
    return _DTDReport(limits)
