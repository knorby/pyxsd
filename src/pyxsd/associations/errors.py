"""Association diagnostics and budget-exhaustion errors.

Malformed associations are reported as
:class:`~pyxsd.associations.model.AssociationIssue` values by discovery;
the exceptions here cover operational failures that stop a discovery or
compilation outright.  Budget exhaustion raises
:class:`AssociationLimitError` and never truncates a report into apparently
complete metadata.
"""

from __future__ import annotations

from pyxsd.exceptions import PyXSDError

__all__ = ["AssociationError", "AssociationLimitError"]


class AssociationError(PyXSDError):
    """Base association error with a human-readable ``message``."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class AssociationLimitError(AssociationError):
    """A configured association budget was exhausted.

    ``budget`` names the :class:`~pyxsd.associations.model.AssociationLimits`
    field that was exhausted, ``configured`` is the caller's inclusive bound,
    and ``observed`` is the count that crossed it.  ``target`` and ``ordinal``
    identify the processing instruction being examined when the exhaustion was
    observed, when known.  Exhaustion has no verdict: the operation that
    crossed a budget did not succeed partially.
    """

    def __init__(
        self,
        budget: str,
        configured: int,
        observed: int,
        target: str | None = None,
        ordinal: int | None = None,
    ) -> None:
        message = (
            f"association budget {budget} exhausted: configured {configured}, observed {observed}"
        )
        super().__init__(message)
        self.budget = budget
        self.configured = configured
        self.observed = observed
        self.target = target
        self.ordinal = ordinal

    def __reduce__(
        self,
    ) -> tuple[type[AssociationLimitError], tuple[str, int, int, str | None, int | None]]:
        # BaseException pickles with the message alone, which cannot rebuild
        # the typed attributes through this constructor.
        return type(self), (self.budget, self.configured, self.observed, self.target, self.ordinal)
