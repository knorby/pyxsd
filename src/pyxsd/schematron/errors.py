"""Schematron exception contracts.

Compilation findings and instance validity stay separate: a malformed,
unsupported, or unreadable schema raises a compile error, and an exhausted
budget raises a limit error, while only a failed assertion makes an instance
invalid.  Every exception derives from :class:`pyxsd.exceptions.PyXSDError`,
so callers may catch either the specific contract or the common family.
"""

from __future__ import annotations

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation

__all__ = [
    "SchematronCompileError",
    "SchematronError",
    "SchematronEvaluationError",
    "SchematronLimitError",
]


class SchematronError(PyXSDError):
    """Base class for every fatal Schematron failure."""


class SchematronCompileError(SchematronError):
    """A source could not become a Schematron schema.

    ``location`` names the exact source occurrence when the failure has one;
    a well-formedness failure reported by the XML parser has no element
    occurrence and therefore no location.  The rendered message includes the
    source name, and a known element occurrence adds its line and column.
    """

    def __init__(self, message: str, *, location: IssueLocation | None = None) -> None:
        self._location = location
        super().__init__(self._render(message))

    @property
    def location(self) -> IssueLocation | None:
        """The source occurrence where the failure was detected, when known."""
        return self._location

    def _render(self, message: str) -> str:
        location = self._location
        if location is None:
            return message
        span = location.span
        if span is not None:
            if location.source is None:
                return f"{span.line}:{span.column}: {message}"
            return f"{location.source}:{span.line}:{span.column}: {message}"
        if location.source is None:
            return message
        return f"{location.source}: {message}"


class SchematronEvaluationError(SchematronError):
    """A validation-time expression, function, key, or document operation failed.

    This is an operational failure, never a failed assertion and never a
    successful report.  ``location`` names the instance occurrence being
    evaluated, ``schema_location`` the responsible rule, check, or variable
    declaration, and ``pattern_id``/``rule_id``/``check_id`` identify the
    producing definitions when the failure has them.  ``document_uri`` is the
    URI of the instance document that owns ``location``, or ``None`` when the
    instance was parsed without one; it is never substituted from the primary
    document when a visited subordinate supplied the location.  ``stage``
    names the work that failed (``"parameters"``, ``"let"``, ``"visit-each"``,
    ``"phase"``, ``"when"``, ``"from"``, ``"context"``, ``"check"``,
    ``"subject"``, ``"message"``, ``"diagnostic"``, ``"property"``, ``"flag"``,
    ``"role"``, ``"severity"``, or ``"documents"``),
    ``code`` preserves the original XSLT/XPath error code, and ``cause``
    retains the original exception.  A resource policy's refusal of a
    subordinate ``doc()``/``document()`` read is such a failure at any of
    those stages: ``cause`` is that ``ResourcePolicyError`` and ``code`` is
    ``None`` because no XSLT or XPath error occurred.

    ``outer_context`` is the structured occurrence of the outer matched rule
    context, independent of where ``location`` points.  ``visited_ordinal`` and
    ``visited_item`` retain a 2025 ``@visit-each`` failure's item position and
    bounded display text; they are ``None`` when no visited item was in force.
    ``visited_item`` is a display value, not a parsed message field: rewriting
    the rendered message can never change the structured identity.  The
    explicit ``svrl:error`` serializer reads ``document_uri``, ``location``,
    and ``code`` directly.  ``outer_context`` and the visited fields are typed
    native identity used to choose the authoritative location; SVRL has no
    separate slots for them, so its one ``@location``/rich-text pair represents
    that limit rather than duplicating or reparsing the identities.
    """

    def __init__(
        self,
        message: str,
        *,
        location: IssueLocation | None = None,
        schema_location: IssueLocation | None = None,
        pattern_id: str | None = None,
        rule_id: str | None = None,
        check_id: str | None = None,
        code: str | None = None,
        cause: BaseException | None = None,
        stage: str | None = None,
        document_uri: str | None = None,
        outer_context: IssueLocation | None = None,
        visited_ordinal: int | None = None,
        visited_item: str | None = None,
    ) -> None:
        super().__init__(message)
        self.location = location
        self.schema_location = schema_location
        self.pattern_id = pattern_id
        self.rule_id = rule_id
        self.check_id = check_id
        self.code = code
        self.cause = cause
        self.stage = stage
        self.document_uri = document_uri
        self.outer_context = outer_context
        self.visited_ordinal = visited_ordinal
        self.visited_item = visited_item


class SchematronLimitError(SchematronError):
    """A configured Schematron budget was exhausted.

    Budget exhaustion is not semantic invalidity: the schema or instance that
    exceeds a caller's budget has no verdict.  A budget is an inclusive bound,
    so observing exactly the configured value succeeds and the next unit of
    work raises.  ``stage`` names the compiler or validator stage, ``budget``
    the limit field, ``configured`` the caller's value, and ``observed`` the
    count that crossed it.
    """

    def __init__(self, stage: str, budget: str, configured: int, observed: int) -> None:
        super().__init__(
            f"Schematron {stage} budget {budget} exhausted: "
            f"configured {configured}, observed {observed}"
        )
        self._stage = stage
        self._budget = budget
        self._configured = configured
        self._observed = observed

    @property
    def stage(self) -> str:
        """The compiler or validator stage that exhausted the budget."""
        return self._stage

    @property
    def budget(self) -> str:
        """The limit field name that was exhausted."""
        return self._budget

    @property
    def configured(self) -> int:
        """The caller's configured value for this budget."""
        return self._configured

    @property
    def observed(self) -> int:
        """The observed count that exceeded the configured value."""
        return self._observed

    def __reduce__(self) -> tuple[type[SchematronLimitError], tuple[str, str, int, int]]:
        # BaseException pickles with the message alone, which cannot rebuild
        # the typed attributes through this constructor.
        return type(self), (self._stage, self._budget, self._configured, self._observed)
