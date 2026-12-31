"""Operational errors raised by standalone DTD assessment."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from ..exceptions import PyXSDError

if TYPE_CHECKING:
    from ..locations import IssueLocation

__all__ = ["DTDError", "DTDIncompleteError", "DTDInputError", "DTDLimitError", "DTDSyntaxError"]


class DTDError(PyXSDError):
    """A DTD operation could not produce an assessment.

    ``code`` identifies the failure for callers. ``location`` is the source
    occurrence, when available. Completed invalid assessments use a report.
    """

    _default_code: ClassVar[str] = "dtd-error"

    def __init__(
        self, message: str, *, code: str | None = None, location: IssueLocation | None = None
    ) -> None:
        super().__init__(message)
        self.code = self._default_code if code is None else code
        self.location = location


class DTDSyntaxError(DTDError):
    """The XML instance or DTD grammar is malformed."""

    _default_code = "dtd-syntax"


class DTDInputError(DTDError):
    """The source does not meet the selected assessment mode's input contract."""

    _default_code = "dtd-input"


class DTDIncompleteError(DTDError):
    """Evidence required to complete an assessment was unavailable."""

    _default_code = "dtd-incomplete"


class DTDLimitError(DTDError):
    """A budget was exceeded before an assessment could finish.

    ``stage`` identifies the operation, ``budget`` names the limit field,
    and ``configured`` and ``observed`` give the two counts in that budget's
    units.
    """

    _default_code = "dtd-limit-exceeded"

    def __init__(self, stage: str, budget: str, configured: int, observed: int) -> None:
        self.stage = stage
        self.budget = budget
        self.configured = configured
        self.observed = observed
        super().__init__(f"DTD {stage} exceeded {budget}: {observed} > {configured}")

    def __reduce__(self) -> tuple[type[DTDLimitError], tuple[str, str, int, int]]:
        return type(self), (self.stage, self.budget, self.configured, self.observed)
