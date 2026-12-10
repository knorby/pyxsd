"""NVDL diagnostics and exception contracts.

Incorrect scripts raise :class:`NvdlScriptError` carrying structured
:class:`NvdlDiagnostic` values with source locations.  Exhausted budgets
raise :class:`NvdlLimitError`, a subclass that also names the stage, budget,
configured limit, and observed count.  Policy denials raised by a caller
resource policy or by the strict no-policy parser keep their existing
``ResourcePolicyError`` type and propagate unchanged.

A referenced or inline schema that cannot be read, is malformed, or fails
native semantic compilation raises the operational
:class:`NvdlSchemaError` instead: it carries structured diagnostics plus
the schema-reference chain that reached the failing resource, and it is
never a candidate-invalid verdict.  Missing schema-language adapters and
unsupported required options raise the D2
:class:`~pyxsd.pipeline.errors.CapabilityUnavailable` with remediation.
Overlapping execution of one NVDL program raises
:class:`NvdlConcurrencyError` at the candidate boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation

if TYPE_CHECKING:
    from pyxsd.nvdl.schemas import SchemaResourceIdentity

__all__ = [
    "NvdlConcurrencyError",
    "NvdlDiagnostic",
    "NvdlLimitError",
    "NvdlSchemaError",
    "NvdlScriptError",
]


@dataclass(frozen=True, slots=True)
class NvdlDiagnostic:
    """One structured NVDL finding.

    ``code`` is a stable machine-readable identifier (for example
    ``"nvdl-extension-disabled"``), ``message`` is the human-readable
    explanation, ``location`` names the source occurrence when one exists,
    and ``severity`` is ``"error"`` or ``"warning"``.
    """

    code: str
    message: str
    location: IssueLocation | None = None
    severity: str = "error"


class NvdlConcurrencyError(PyXSDError):
    """One NVDL program was executed concurrently with itself.

    A program owns one non-reentrant run guard at the candidate-validator
    boundary: overlapping execution of the same program (including through
    separately compiled plans for it) raises this operational error before
    any native validation, so the pipeline executor surfaces it as
    ``PipelineExecutionError.cause`` with partial evidence intact.
    Sequential candidate execution and nested child programs (which own
    separate guards) are unaffected.  ``program_identity`` names the
    program whose execution was already in progress.
    """

    def __init__(self, message: str, *, program_identity: str) -> None:
        super().__init__(message)
        self._program_identity = program_identity

    @property
    def program_identity(self) -> str:
        """The identity of the concurrently executing NVDL program."""
        return self._program_identity


class NvdlScriptError(PyXSDError):
    """An NVDL script is malformed or violates the full-syntax grammar.

    ``diagnostics`` holds the structured findings; ``code`` and ``location``
    shortcut the first diagnostic.  The rendered message prefixes the source
    occurrence when the location carries one.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "nvdl-invalid-script",
        location: IssueLocation | None = None,
        diagnostics: tuple[NvdlDiagnostic, ...] | None = None,
    ) -> None:
        if not diagnostics:
            diagnostics = (NvdlDiagnostic(code, message, location),)
        self._diagnostics = diagnostics
        super().__init__(self._render(message))

    @property
    def diagnostics(self) -> tuple[NvdlDiagnostic, ...]:
        """The structured findings carried by this failure."""
        return self._diagnostics

    @property
    def location(self) -> IssueLocation | None:
        """The first diagnostic's source occurrence, when known."""
        return self._diagnostics[0].location

    @property
    def code(self) -> str:
        """The first diagnostic's stable code."""
        return self._diagnostics[0].code

    def _render(self, message: str) -> str:
        location = self._diagnostics[0].location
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


class NvdlLimitError(NvdlScriptError):
    """A configured NVDL budget was exhausted.

    Budget exhaustion is not document invalidity: the script or dispatch that
    crossed a budget has no verdict.  ``stage`` names the work that stopped,
    ``budget`` the :class:`~pyxsd.nvdl.NvdlLimits` field, ``configured`` the
    caller's value, and ``observed`` the count that crossed it.
    """

    def __init__(
        self,
        stage: str,
        budget: str,
        configured: int,
        observed: int,
        *,
        location: IssueLocation | None = None,
    ) -> None:
        message = (
            f"NVDL {stage} budget {budget} exhausted: configured {configured}, observed {observed}"
        )
        super().__init__(
            message,
            diagnostics=(NvdlDiagnostic("nvdl-limit-exceeded", message, location),),
        )
        self._stage = stage
        self._budget = budget
        self._configured = configured
        self._observed = observed

    @property
    def stage(self) -> str:
        """The compiler or dispatch stage that exhausted the budget."""
        return self._stage

    @property
    def budget(self) -> str:
        """The :class:`~pyxsd.nvdl.NvdlLimits` field name that was exhausted."""
        return self._budget

    @property
    def configured(self) -> int:
        """The caller's configured budget value."""
        return self._configured

    @property
    def observed(self) -> int:
        """The count that crossed the configured budget."""
        return self._observed

    def __reduce__(self) -> tuple[type[NvdlLimitError], tuple[str, str, int, int]]:
        # BaseException pickles with the message alone, which cannot rebuild
        # the typed attributes through this constructor.
        return type(self), (self._stage, self._budget, self._configured, self._observed)


class NvdlSchemaError(PyXSDError):
    """A candidate schema could not be loaded or compiled.

    This failure is operational: the schema never produced a compiled
    candidate entry, so no candidate verdict exists for it.  ``diagnostics``
    holds the structured findings (the first diagnostic shortcuts ``code``
    and ``location``), and ``chain`` holds the schema-resource identities
    from the outermost reference to the failing resource.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "nvdl-schema-invalid",
        location: IssueLocation | None = None,
        diagnostics: tuple[NvdlDiagnostic, ...] | None = None,
        chain: tuple[SchemaResourceIdentity, ...] = (),
    ) -> None:
        if not diagnostics:
            diagnostics = (NvdlDiagnostic(code, message, location),)
        self._diagnostics = diagnostics
        self._chain = tuple(chain)
        super().__init__(self._render(message))

    @property
    def diagnostics(self) -> tuple[NvdlDiagnostic, ...]:
        """The structured findings carried by this failure."""
        return self._diagnostics

    @property
    def chain(self) -> tuple[SchemaResourceIdentity, ...]:
        """The reference chain from the outermost schema to the failure."""
        return self._chain

    @property
    def location(self) -> IssueLocation | None:
        """The first diagnostic's source occurrence, when known."""
        return self._diagnostics[0].location

    @property
    def code(self) -> str:
        """The first diagnostic's stable code."""
        return self._diagnostics[0].code

    def _render(self, message: str) -> str:
        location = self._diagnostics[0].location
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
