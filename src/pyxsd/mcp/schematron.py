"""Typed Schematron validation results shared by clean workers and MCP tools.

The request models in :mod:`pyxsd.mcp.contracts` describe the wire input.
This module describes what a completed clean-worker operation returns and how
an independent batch item reports its own fault, so one document can fail
without changing another document's verdict.

The compact outcome is not a second implementation of Schematron semantics:
``valid``, phase identity, and counts come from the native
:class:`~pyxsd.schematron.SchematronReport`. Findings are a bounded preview for
the response envelope; the full native JSON projection is carried separately.
"""

from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from .contracts import ArtifactRef, FileRef, Nonempty, ToolFault, WireModel
from .errors import ToolError

__all__ = [
    "SchematronCounts",
    "SchematronDocumentResult",
    "SchematronDocumentsResult",
    "SchematronFinding",
    "SchematronOutcomeKind",
    "SchematronProjection",
    "SchematronReportProjection",
    "SchematronValidationOutcome",
    "SchematronValidationResult",
    "ensure_supported_parameters",
]

SchematronProjection = Literal["native-json", "svrl"]
"""The successful report body a caller asks to inspect."""

SchematronOutcomeKind = Literal["failed_assert", "successful_report"]
"""The two native outcome kinds; successful reports never invalidate a document."""


class SchematronCounts(WireModel):
    """Native outcome counts for one completed validation."""

    outcomes: Annotated[int, Field(ge=0)]
    failed_assertions: Annotated[int, Field(ge=0)]
    successful_reports: Annotated[int, Field(ge=0)]


class SchematronFinding(WireModel):
    """One bounded native outcome preview.

    ``kind`` is the native outcome kind. ``test`` and ``message`` are the
    compiled test source and flattened message text. ``context`` is the native
    location path of the rule context. Identifiers and flags retain their
    authored values; no severity is inferred from a flag.
    """

    kind: SchematronOutcomeKind
    test: str
    message: str
    context: Nonempty
    pattern_id: str | None = None
    rule_id: str | None = None
    check_id: str | None = None
    document_uri: str | None = None
    flags: tuple[str, ...] = ()
    severity: str | None = None


class SchematronValidationOutcome(WireModel):
    """Compact native outcome for one document.

    ``valid`` is true exactly when no assertion failed. ``phase`` is the
    caller's selector, including the unchanged dynamic ``#ANY`` token, and
    ``resolved_phase`` is the authored phase it selected. ``findings`` is a
    bounded preview in native order; ``findings_truncated`` says whether any
    outcomes were omitted.
    """

    valid: bool
    phase: str | None
    resolved_phase: str | None = None
    counts: SchematronCounts
    findings: tuple[SchematronFinding, ...] = ()
    findings_truncated: bool = False


class SchematronReportProjection(WireModel):
    """The retained SVRL artifact and the optional native JSON projection.

    A completed validation always retains ``svrl``. With
    ``projection="native-json"`` the deterministic native JSON payload is
    ``data`` inline or, when bounded, the ``native_json`` artifact. With
    ``projection="svrl"`` the SVRL artifact is the report body and both native
    JSON fields stay unset.
    """

    projection: SchematronProjection
    svrl: ArtifactRef
    native_json: ArtifactRef | None = None
    data: JsonValue = None
    data_truncated: bool = False


class SchematronValidationResult(WireModel):
    """One completed single-document validation."""

    document: FileRef
    outcome: SchematronValidationOutcome
    report: SchematronReportProjection


class SchematronDocumentResult(WireModel):
    """One independent batch item: a complete validation or one fault.

    A completed item carries both ``outcome`` and ``report``. A failed item
    carries a redacted ``fault`` and no report, so an operational failure is
    never presented as an invalid verdict or converted to SVRL.
    """

    document: FileRef
    outcome: SchematronValidationOutcome | None = None
    report: SchematronReportProjection | None = None
    fault: ToolFault | None = None

    @model_validator(mode="after")
    def complete_or_fault(self) -> "SchematronDocumentResult":
        if self.fault is not None:
            if self.outcome is not None or self.report is not None:
                raise ValueError("A faulted document carries no validation outcome or report")
            return self
        if self.outcome is None or self.report is None:
            raise ValueError("A completed document carries both its outcome and report")
        return self


class SchematronDocumentsResult(WireModel):
    """Independent batch results in request order."""

    items: tuple[SchematronDocumentResult, ...]


def ensure_supported_parameters(parameters: Mapping[str, JsonValue]) -> None:
    """Reject JSON parameter values the native XDM conversion cannot represent.

    The external schema ``parameters`` channel is not the native
    ``stylesheet_parameters`` channel. Values reach the native conversion
    unchanged: strings, numbers, booleans, and arrays of those values are
    supported. A JSON object or ``null`` has no unambiguous native XDM value
    and must fail with a typed request fault instead of being stringified. A
    sequence nested beyond the native conversion depth remains a later
    operational fault.

    Raises
    ------
    ToolError
        With code ``invalid_argument`` and details ``name`` and ``reason``
        (``"object"`` or ``"null"``). The caller's value is never coerced or
        included in the message.
    """
    for name, value in parameters.items():
        reason = _unsupported_parameter_shape(value)
        if reason is not None:
            raise ToolError(
                "invalid_argument",
                f"Schema parameter {name!r} value is not representable by native XDM",
                details={"name": name, "reason": reason},
            )


def _unsupported_parameter_shape(value: JsonValue) -> str | None:
    """Return the first unsupported JSON shape at any array depth."""
    stack: list[JsonValue] = [value]
    while stack:
        current = stack.pop()
        if current is None:
            return "null"
        if isinstance(current, dict):
            return "object"
        if isinstance(current, list):
            stack.extend(current)
    return None
