"""Structured validation reporting.

While an XML instance is bound to the classes generated from a schema,
recoverable problems (missing attributes, wrong element order, facet
violations) are collected into a :class:`ValidationReport` instead of
being printed immediately. The CLI prints the report to standard error
after the run; library users inspect the ``report`` of the
:class:`~pyxsd.document.Document` (a merged view of the owning
schema's compilation issues and the document's own binding issues)
or :attr:`~pyxsd.schema.Schema.report` for the schema phase alone.
"""

from __future__ import annotations

import enum
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from pyxsd._diagnostic_encoding import encode_number
from pyxsd.exceptions import ValidationError
from pyxsd.locations import (
    ConstraintInfo,
    DataLocation,
    IssueLocation,
    LocationPrecision,
    PathStep,
    SourceTextSpan,
)

if TYPE_CHECKING:
    from pyxsd.schema_base import SchemaBase
    from pyxsd.schema_context import SchemaContext

logger = logging.getLogger("pyxsd")


class CompileContextProtocol(Protocol):
    """The slice of the compilation context the schema checks read.

    Annotation-only structural view of
    :class:`~pyxsd.schema_composition.CompositionContext`, which
    satisfies it without inheriting from it: the declaration and
    derivation checks in ``pyxsd.schema_checks`` accept this
    protocol, so they depend on the attributes they actually touch
    rather than on the concrete pipeline context.

    Members (beyond the four the brief names) are exactly the
    attributes the checks functions read.
    """

    report: ValidationReport
    mode: Any
    classes: dict[str, type[SchemaBase]]
    schema_context: SchemaContext
    namespace_context: Any
    directive_ids: dict[str, Any]
    composed_schema_roots: dict[int, Any]
    composed_schema_namespaces: dict[int, str | None]
    composed_element_ids: set[int]
    composed_target_namespaces: set[str]
    resolved_imports: set[str]


class IssueSeverity(enum.Enum):
    """How serious a validation issue is."""

    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class ValidationIssue:
    """A single problem found while validating a document.

    - ``severity``: the :class:`IssueSeverity` of the issue.

    - ``code``: a short, stable, machine-readable tag describing the
      kind of problem (for example ``"missing-attribute"`` or
      ``"order"``). Codes are documented in the validation guide and
      are safe to match on in tooling.

    - ``message``: a human-readable, single-line description.

    - ``element``: the name of the element or type the issue was found
      in, when known.

    - ``phase``: the pipeline stage that produced the issue, either
      ``"schema"`` (reading the XSD, composing included schemas, building
      the generated classes) or ``"instance"`` (binding the XML document).
      Tooling and the conformance runner use this to check each stage
      independently.
    """

    severity: IssueSeverity
    code: str
    message: str
    element: str | None = None
    phase: str = "instance"
    location: IssueLocation | None = field(default=None, kw_only=True)
    constraint: ConstraintInfo | None = field(default=None, kw_only=True)
    details: dict[str, object] | None = field(default=None, kw_only=True)
    location_precision: LocationPrecision = field(default="unknown", kw_only=True)
    #: Other exact source occurrences involved in this finding.
    related_locations: tuple[IssueLocation, ...] = field(default=(), kw_only=True)

    def format(self) -> str:
        """Render the issue as one line, as shown by the CLI.

        A location with exact text-span evidence adds ``source:line:column``;
        a JSON data location adds ``source#pointer`` instead of a fabricated
        XML path; issues without a location keep their established rendering.
        """
        prefix = f"{self.severity.value}: [{self.code}]"
        location = self.location
        if isinstance(location, DataLocation):
            prefix = f"{prefix} {_data_position(location)}:"
        else:
            span = location.span if location is not None else None
            if location is not None and span is not None:
                prefix = f"{prefix} {_source_position(location, span)}:"
        if self.element is not None:
            return f"{prefix} {self.element}: {self.message}"
        return f"{prefix} {self.message}"


def _bounded_message(message: str, max_bytes: int | None) -> str:
    if max_bytes is None:
        return message
    encoded = message.encode("utf-8")
    if len(encoded) <= max_bytes:
        return message
    if max_bytes <= 3:
        return "." * max_bytes
    prefix = encoded[: max_bytes - 3].decode("utf-8", errors="ignore")
    return prefix + "..."


def _source_position(location: IssueLocation, span: SourceTextSpan) -> str:
    """Render a spanned location as ``source:line:column``, or ``line:column``."""
    if location.source is None:
        return f"{span.line}:{span.column}"
    return f"{location.source}:{span.line}:{span.column}"


def _data_position(location: DataLocation) -> str:
    """Render a JSON data location as ``source#pointer`` or ``#pointer``."""
    if location.source is None:
        return f"#{location.pointer}"
    return f"{location.source}#{location.pointer}"


def _merge_diagnostics_complete(left: bool | None, right: bool | None) -> bool | None:
    """Merge two completeness contributions exactly.

    ``False`` dominates every pair, including ``False + None``, because an
    incomplete contribution cannot be repaired by an unspecified or complete
    one.  Two known complete reports stay complete, and any unspecified
    contribution keeps the merged value unspecified rather than upgrading it.
    """
    if left is False or right is False:
        return False
    if left is True and right is True:
        return True
    return None


class ValidationReport:
    """An ordered collection of validation issues.

    A schema owns the report of its compilation; each document parsed
    from it gets a fresh instance report, and the document's merged
    report presents both phases in order. The binding machinery fills
    the reports in as it walks the schema and instance documents.

    ``diagnostics_complete`` is ``None`` for the existing XSD contract.
    RELAX NG reports set it to a boolean so callers can distinguish a
    complete diagnostic report from one whose retained issue details were
    suppressed by a retention budget.  Merged reports apply the documented
    dominance rule.
    """

    def __init__(
        self,
        *,
        max_issues: int | None = None,
        max_message_bytes: int | None = None,
        diagnostics_complete: bool | None = None,
    ) -> None:
        if max_issues is not None and (type(max_issues) is not int or max_issues < 0):
            raise ValueError("max_issues must be a non-negative integer or None")
        if max_message_bytes is not None and (
            type(max_message_bytes) is not int or max_message_bytes < 0
        ):
            raise ValueError("max_message_bytes must be a non-negative integer or None")
        if diagnostics_complete is not None and type(diagnostics_complete) is not bool:
            raise TypeError("diagnostics_complete must be a bool or None")
        self._max_issues = max_issues
        self._max_message_bytes = max_message_bytes
        self._diagnostics_complete = diagnostics_complete
        self._issues: list[ValidationIssue] = []
        self._error_count = 0
        self._warning_count = 0
        self._location: IssueLocation | None = None
        self._location_precision: LocationPrecision = "unknown"
        #: The phase new issues are attributed to unless one is passed
        #: explicitly. The parser flips this between schema compilation
        #: and instance binding.
        self.phase: str = "instance"

    def add_error(
        self,
        message: str,
        *,
        code: str,
        element: str | None = None,
        phase: str | None = None,
        location: IssueLocation | None = None,
        constraint: ConstraintInfo | None = None,
        details: dict[str, object] | None = None,
        location_precision: LocationPrecision = "unknown",
        related_locations: tuple[IssueLocation, ...] = (),
    ) -> None:
        """Record a fatal-severity issue."""
        if location is None:
            location = self._location
            if location_precision == "unknown":
                location_precision = self._location_precision
        self._error_count += 1
        self._retain(
            ValidationIssue(
                IssueSeverity.ERROR,
                code,
                message,
                element,
                phase or self.phase,
                location=location,
                constraint=constraint,
                details=details,
                location_precision=location_precision if location is not None else "unknown",
                related_locations=related_locations,
            )
        )

    def add_warning(
        self,
        message: str,
        *,
        code: str,
        element: str | None = None,
        phase: str | None = None,
        location: IssueLocation | None = None,
        constraint: ConstraintInfo | None = None,
        details: dict[str, object] | None = None,
        location_precision: LocationPrecision = "unknown",
    ) -> None:
        """Record a recoverable-severity issue."""
        if location is None:
            location = self._location
            if location_precision == "unknown":
                location_precision = self._location_precision
        self._warning_count += 1
        self._retain(
            ValidationIssue(
                IssueSeverity.WARNING,
                code,
                message,
                element,
                phase or self.phase,
                location=location,
                constraint=constraint,
                details=details,
                location_precision=location_precision if location is not None else "unknown",
            )
        )

    def _retain(self, issue: ValidationIssue) -> None:
        if self._max_issues is None or len(self._issues) < self._max_issues:
            message = _bounded_message(issue.message, self._max_message_bytes)
            self._issues.append(
                issue if message == issue.message else replace(issue, message=message)
            )

    def _add_issue(self, issue: ValidationIssue) -> None:
        """Record a normalized issue with its complete occurrence evidence."""
        if issue.severity is IssueSeverity.ERROR:
            self._error_count += 1
        else:
            self._warning_count += 1
        self._retain(issue)

    def _tighten_issue_retention(self, maximum: int | None) -> None:
        """Lower the retained-issue budget without replacing an existing bound.

        Findings already over the new bound are dropped; their counts remain,
        so :attr:`suppressed_count` continues to expose the incomplete report.
        This is retention only and never changes a verdict.
        """
        if maximum is None:
            return
        self._max_issues = maximum if self._max_issues is None else min(maximum, self._max_issues)
        del self._issues[self._max_issues :]

    def _set_diagnostics_complete(self, value: bool) -> None:
        """Set a known completeness value unless an incomplete one dominates."""
        if self._diagnostics_complete is not False:
            self._diagnostics_complete = value

    @contextmanager
    def _at(
        self, location: IssueLocation | None, precision: LocationPrecision = "exact"
    ) -> Iterator[None]:
        previous = self._location, self._location_precision
        self._location = location
        self._location_precision = precision if location is not None else "unknown"
        try:
            yield
        finally:
            self._location, self._location_precision = previous

    def for_phase(self, phase: str) -> list[ValidationIssue]:
        """Only the issues attributed to *phase* (``"schema"``/``"instance"``)."""
        return [i for i in self._issues if i.phase == phase]

    def extend(self, other: ValidationReport) -> None:
        """Appends every issue from *other* to this report.

        Used to merge the phase reports of one run into a single
        collection: :meth:`pyxsd.schema.Schema.parse` merges the
        schema-phase and instance-phase issues into the document's
        report, and a caller adopting the findings of a
        :meth:`pyxsd.document.Document.revalidate` run merges that
        document's report the same way. The issue objects are shared,
        not copied; the other report is left unchanged.
        """
        # Snapshot both before extending: self-extension is supported too.
        issues = tuple(other._issues)
        errors, warnings = other.error_count, other.warning_count
        completeness = other._diagnostics_complete
        for issue in issues:
            self._retain(issue)
        self._error_count += errors
        self._warning_count += warnings
        self._diagnostics_complete = _merge_diagnostics_complete(
            self._diagnostics_complete, completeness
        )

    @property
    def diagnostics_complete(self) -> bool | None:
        """Whether retained diagnostics are complete, or ``None`` when unspecified.

        ``None`` preserves the XSD wire contract.  RELAX NG reports set a
        boolean from actual retention: suppressed findings make it false.  A
        merge can never upgrade unspecified evidence or override an incomplete
        contribution.
        """
        return self._diagnostics_complete

    @property
    def error_count(self) -> int:
        """All errors, including those whose details exceeded the budget."""
        return self._error_count

    @property
    def warning_count(self) -> int:
        """All warnings, including those whose details exceeded the budget."""
        return self._warning_count

    @property
    def suppressed_count(self) -> int:
        """Findings whose details were not retained (including merged reports)."""
        return self.error_count + self.warning_count - len(self._issues)

    def to_dict(self) -> dict[str, object]:
        """Return JSON-safe details and complete counts; decimals remain strings.

        Unsupported detail values raise TypeError rather than falling back to a
        potentially lossy or executable object's string representation.
        ``diagnostics_complete`` appears only when the report specifies it, so
        legacy XSD report JSON keeps its exact shape.
        """
        payload: dict[str, object] = {
            "issues": [
                {
                    "severity": issue.severity.value,
                    "code": issue.code,
                    "message": issue.message,
                    "element": issue.element,
                    "phase": issue.phase,
                    "location": _diagnostic_value(issue.location),
                    "constraint": _diagnostic_value(issue.constraint),
                    "details": _diagnostic_value(issue.details),
                    "location_precision": issue.location_precision,
                    **(
                        {"related_locations": _diagnostic_value(issue.related_locations)}
                        if issue.related_locations
                        else {}
                    ),
                }
                for issue in self._issues
            ],
            "counts": {"error": self.error_count, "warning": self.warning_count},
            "suppressed_count": self.suppressed_count,
        }
        if self._diagnostics_complete is not None:
            payload["diagnostics_complete"] = self._diagnostics_complete
        return payload

    def to_json(self) -> str:
        """Serialize :meth:`to_dict` deterministically without optional packages."""
        return json.dumps(self.to_dict(), ensure_ascii=True, allow_nan=False)

    @property
    def issues(self) -> list[ValidationIssue]:
        """All recorded issues, in the order they were found."""
        return list(self._issues)

    @property
    def errors(self) -> list[ValidationIssue]:
        """Only the error-severity issues."""
        return [i for i in self._issues if i.severity is IssueSeverity.ERROR]

    @property
    def warnings(self) -> list[ValidationIssue]:
        """Only the warning-severity issues."""
        return [i for i in self._issues if i.severity is IssueSeverity.WARNING]

    @property
    def has_errors(self) -> bool:
        """Whether any error-severity issue was recorded."""
        return self.error_count > 0

    def __len__(self) -> int:
        return len(self._issues)

    def __bool__(self) -> bool:
        return self.error_count + self.warning_count > 0

    def __iter__(self) -> Iterator[ValidationIssue]:
        return iter(self._issues)

    def __str__(self) -> str:
        """A multi-line rendering of the report for CLI display."""
        n_errors = self.error_count
        n_warnings = self.warning_count
        parts = [f"pyxsd: {n_errors} error{'' if n_errors == 1 else 's'}"]
        if n_warnings:
            parts.append(f"{n_warnings} warning{'' if n_warnings == 1 else 's'}")
        header = ", ".join(parts)
        lines = [header]
        lines.extend(f"  {issue.format()}" for issue in self._issues)
        return "\n".join(lines)


def require_valid_report(report: ValidationReport) -> None:
    """Raise :class:`~pyxsd.exceptions.ValidationError` when *report* has errors.

    The shared ``require_valid()`` implementation for compiled schema types, so
    the message shape and attached report cannot drift between them.
    """
    if report.has_errors:
        raise ValidationError(
            f"the schema is not valid: {report.error_count} error(s); "
            "inspect ValidationError.report",
            report,
        )


def _diagnostic_value(value: object) -> object:
    """Encode only explicitly supported evidence, never arbitrary dataclasses."""
    from pyxsd.xsd_data_types import Boolean

    if isinstance(value, Boolean):
        return bool(value)
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, (int, float, Decimal)):
        return encode_number(value)
    if isinstance(value, PathStep):
        return {"name": value.name, "index": value.index}
    if isinstance(value, SourceTextSpan):
        return {
            "start": value.start,
            "end": value.end,
            "line": value.line,
            "column": value.column,
            "end_line": value.end_line,
            "end_column": value.end_column,
        }
    if isinstance(value, DataLocation):
        data_encoded: dict[str, object] = {
            "source": value.source,
            "path": [_diagnostic_value(step) for step in value.path],
            "attribute": value.attribute,
            "pointer": value.pointer,
            "schema_pointer": value.schema_pointer,
        }
        if value.span is not None:
            data_encoded["span"] = _diagnostic_value(value.span)
        if hasattr(value, "document_index") and value.document_index is not None:
            data_encoded["document_index"] = value.document_index
        return data_encoded
    if isinstance(value, IssueLocation):
        encoded: dict[str, object] = {
            "source": value.source,
            "path": [_diagnostic_value(step) for step in value.path],
            "attribute": value.attribute,
        }
        if value.span is not None:
            encoded["span"] = _diagnostic_value(value.span)
        return encoded
    if isinstance(value, ConstraintInfo):
        return {
            "kind": value.kind,
            "expected": _diagnostic_value(value.expected),
            "actual": _diagnostic_value(value.actual),
        }
    if isinstance(value, (tuple, list)):
        return [_diagnostic_value(item) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: _diagnostic_value(item) for key, item in value.items()}
    raise TypeError(f"unsupported diagnostic value: {type(value).__name__}")


def report_or_log(
    report: ValidationReport | None,
    severity: IssueSeverity,
    *,
    code: str,
    message: str,
    element: str | None = None,
    phase: str | None = None,
    constraint: ConstraintInfo | None = None,
    location: IssueLocation | None = None,
    location_precision: LocationPrecision = "unknown",
    details: dict[str, object] | None = None,
) -> None:
    """Records an issue on *report*, or logs it when *report* is ``None``.

    The shared sink for validation diagnostics that may run with or
    without an owning report attached (hand-written overlay classes,
    representatives built in isolation). With a report, *severity*
    selects :meth:`ValidationReport.add_error` /
    :meth:`ValidationReport.add_warning`; without one, the issue is
    logged on the ``pyxsd`` logger at the matching level instead.

    - ``report``: the report to record on, or ``None`` to log.
    - ``severity``: the :class:`IssueSeverity` of the issue.
    - ``code``: the machine-readable issue code.
    - ``message``: the human-readable description.
    - ``element``: the element or type the issue was found in, when known.
    - ``phase``: the pipeline stage to attribute the issue to; ``None``
      keeps the report's own default phase.
    """
    if report is None:
        logger.log(
            logging.ERROR if severity is IssueSeverity.ERROR else logging.WARNING,
            "%s[%s] %s",
            element or "pyxsd",
            code,
            message,
        )
        return
    if severity is IssueSeverity.ERROR:
        report.add_error(
            message,
            code=code,
            element=element,
            phase=phase,
            constraint=constraint,
            location=location,
            location_precision=location_precision,
            details=details,
        )
    else:
        report.add_warning(
            message,
            code=code,
            element=element,
            phase=phase,
            constraint=constraint,
            location=location,
            location_precision=location_precision,
            details=details,
        )
