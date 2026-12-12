"""Association diagnostics and budget-exhaustion errors.

Malformed associations are reported as
:class:`~pyxsd.associations.model.AssociationIssue` values by discovery;
the exceptions here cover operational failures that stop a discovery or
compilation outright.  Budget exhaustion raises
:class:`AssociationLimitError` and never truncates a report into apparently
complete metadata.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyxsd.exceptions import PyXSDError

if TYPE_CHECKING:
    from pyxsd.associations.model import (
        AssociationReport,
        CatalogAssociation,
        StylesheetAssociation,
        XmlModelAssociation,
        XsdAssociation,
    )
    from pyxsd.associations.resolution import ResolvedAssociations
    from pyxsd.locations import IssueLocation
    from pyxsd.pipeline.errors import Remediation

__all__ = ["AssociationError", "AssociationLimitError", "AssociationResolutionError"]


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


class AssociationResolutionError(AssociationError):
    """Enabled association resolution failed operationally.

    ``code`` is a stable machine-readable identifier: a resource that the
    policy denied is ``association-resource-denied``, one it could not
    supply (unfetched/unavailable catalog resources, unsupported
    catalog entries, a missing fragment target) is
    ``association-resource-unavailable``, a ``catalog:`` href is
    ``association-href-unsupported-scheme``, unparseable root evidence
    for an undetermined language is
    ``association-root-evidence-unavailable``, and language outcomes are
    ``association-language-unsupported`` and
    ``association-language-ambiguous``.  ``report`` is the discovery report
    being resolved and ``partial`` is the partially resolved result
    assembled before the failure, when available; neither manufactures a
    validation verdict for the instance.  ``association`` is the original
    discovered occurrence that failed, and ``location`` is its source
    location (taken from the association when not given explicitly).
    ``remediation`` is display-only guidance for the caller.

    Instances are deliberately not picklable and define no
    ``__reduce__``: the carried report and association values contain
    immutable mappings (``mappingproxy`` extension tables) that pickle
    rejects, so — unlike :class:`AssociationLimitError` — there is no
    faithful reconstruction to offer.  Transport the code, message, and
    location instead.

    :raises TypeError: ``remediation`` is not a
        :class:`~pyxsd.pipeline.Remediation` or ``None``.
    """

    def __init__(
        self,
        code: str,
        message: str,
        report: AssociationReport | None = None,
        partial: ResolvedAssociations | None = None,
        association: CatalogAssociation
        | XmlModelAssociation
        | StylesheetAssociation
        | XsdAssociation
        | None = None,
        location: IssueLocation | None = None,
        remediation: Remediation | None = None,
    ) -> None:
        if remediation is not None:
            from pyxsd.pipeline.errors import Remediation as _Remediation

            if type(remediation) is not _Remediation:
                raise TypeError("remediation must be a Remediation or None")
        super().__init__(message)
        self.code = code
        self.report = report
        self.partial = partial
        self.association = association
        self.location = (
            location if location is not None else getattr(association, "source_location", None)
        )
        self.remediation = remediation
