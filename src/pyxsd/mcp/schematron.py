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

import base64
import binascii
import json
import math
import secrets
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, Annotated, Literal, NoReturn, cast

import anyio

from pydantic import Field, JsonValue, ValidationError, model_validator

from .contracts import (
    ArtifactRef,
    FileRef,
    Nonempty,
    SchematronValidateDocumentsRequest,
    SchematronValidateRequest,
    ToolEnvelope,
    ToolFault,
    WireModel,
)
from .errors import ToolError
from .output_store import OutputRef, OutputStore
from .redaction import redact_xslt_diagnostic, redact_xslt_json
from .responses import render_result
from .worker_protocol import SchematronValidateOperation
from .workers import capture_to_wire

if TYPE_CHECKING:
    from .captures import InputCapture
    from .services.exploration import ExplorationService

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
    "run_schematron_validation",
    "run_schematron_validation_documents",
]

SchematronProjection = Literal["native-json", "svrl"]
"""The successful report body a caller asks to inspect."""

SchematronOutcomeKind = Literal["failed_assert", "successful_report"]
"""The two native outcome kinds; successful reports never invalidate a document."""

_REQUEST_WIDE_STATE_CODES = frozenset({"state_closed", "state_io", "allocation_conflict"})
"""Store/state faults are batch-wide, not independent document outcomes."""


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


def _schematron_inputs(capture: "InputCapture", request: SchematronValidateRequest) -> None:
    """Require every declared input in the admitted capture, with typed details."""
    required = [
        ("schema", request.schema.path),
        ("document", request.document.path),
        *(("resource", ref.path) for ref in request.resources),
    ]
    present = {item.path for item in capture.files}
    missing = sorted({path for _, path in required if path not in present})
    if missing:
        role = next(role for role, path in required if path == missing[0])
        raise ToolError(
            "not_found",
            "Required Schematron input is not present in the workspace inputs",
            details={
                "role": role,
                "path": missing[0],
                "missing": cast(list[JsonValue], missing),
            },
        )


def _file_entry(capture: "InputCapture", path: str) -> dict[str, JsonValue]:
    item = next((file for file in capture.files if file.path == path), None)
    return {
        "path": path,
        "digest": None if item is None else item.digest,
        "size": None if item is None else item.size,
    }


def _schematron_provenance(
    capture: "InputCapture", request: SchematronValidateRequest
) -> dict[str, JsonValue]:
    """Name admitted logical inputs and digests, never host paths or values."""
    data: dict[str, JsonValue] = {
        "workspace_id": capture.workspace_id,
        "generation": capture.generation,
        "schema": _file_entry(capture, request.schema.path),
        "document": _file_entry(capture, request.document.path),
        "resources": [_file_entry(capture, ref.path) for ref in request.resources],
        "phase": request.phase,
        "projection": request.projection,
    }
    return cast(dict[str, JsonValue], redact_xslt_json(cast(JsonValue, data)))


def _schematron_documents_provenance(
    capture: "InputCapture", request: SchematronValidateDocumentsRequest
) -> dict[str, JsonValue]:
    """Name the shared schema/resources and every document in request order."""
    data: dict[str, JsonValue] = {
        "workspace_id": capture.workspace_id,
        "generation": capture.generation,
        "schema": _file_entry(capture, request.schema.path),
        "resources": [_file_entry(capture, ref.path) for ref in request.resources],
        "documents": [_file_entry(capture, ref.path) for ref in request.documents],
        "phase": request.phase,
        "projection": request.projection,
    }
    return cast(dict[str, JsonValue], redact_xslt_json(cast(JsonValue, data)))


def _artifact(reference: OutputRef) -> ArtifactRef:
    return ArtifactRef(
        id=reference.id,
        path=str(reference.path),
        media_type=reference.media_type,
        size=reference.size,
        digest=reference.digest,
        created_at=reference.created_at,
        kind=reference.kind,
    )


def _redacted_fault(fault: ToolFault) -> ToolFault:
    message = redact_xslt_diagnostic(fault.message)
    details = redact_xslt_json(cast(JsonValue, fault.details))
    return fault.model_copy(
        update={"message": message, "details": cast(dict[str, JsonValue], details)}
    )


def _decode_report(value: object) -> bytes:
    if not isinstance(value, str):
        raise ValueError("report data is not base64 text")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise ValueError("report data is not base64 text") from exc


def _worker_result(
    reply: object, request: SchematronValidateRequest
) -> tuple[SchematronValidationOutcome, bytes, bytes | None]:
    """Normalize one clean-worker reply; wire damage is always an IPC fault."""
    result = getattr(reply, "result", None)
    status = getattr(reply, "status", None)
    if status == "error":
        fault = getattr(reply, "fault", None)
        assert isinstance(fault, ToolFault)
        safe = _redacted_fault(fault)
        raise ToolError(
            safe.code,
            safe.message,
            retryable=safe.retryable,
            details=safe.details,
        )
    if not isinstance(result, dict):
        raise ToolError("ipc_protocol", "Schematron worker returned malformed data")
    try:
        outcome = SchematronValidationOutcome.model_validate_json(
            json.dumps(result["outcome"], ensure_ascii=False, allow_nan=False)
        )
        svrl = _decode_report(result["svrl"])
        native_json = (
            None if result.get("native_json") is None else _decode_report(result["native_json"])
        )
    except (KeyError, TypeError, ValueError, ValidationError) as exc:
        raise ToolError("ipc_protocol", "Schematron worker returned malformed data") from exc
    expected_json = request.projection == "native-json"
    if (native_json is not None) != expected_json:
        raise ToolError("ipc_protocol", "Schematron worker projection is inconsistent")
    return outcome, svrl, native_json


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"Non-finite JSON constant {value}")


def _finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("Non-finite JSON number")
    return parsed


def _native_json_value(content: bytes) -> JsonValue:
    """Parse the native JSON report with finite-number enforcement."""
    try:
        value = json.loads(
            content.decode("utf-8"),
            parse_constant=_reject_json_constant,
            parse_float=_finite_json_float,
        )
    except (UnicodeError, ValueError, TypeError) as exc:
        raise ToolError("ipc_protocol", "Schematron worker returned malformed JSON") from exc
    if not isinstance(value, dict):
        raise ToolError("ipc_protocol", "Schematron worker returned malformed JSON")
    return cast(JsonValue, value)


def _redacted_native_json_value(content: bytes) -> JsonValue:
    """Redact the inline native JSON only; the exact artifact bytes stay untouched."""
    return redact_xslt_json(_native_json_value(content))


def _envelope(
    result: SchematronValidationResult,
    provenance: dict[str, JsonValue],
    artifacts: list[ArtifactRef],
) -> ToolEnvelope:
    return ToolEnvelope(
        data=result.model_dump(mode="json"),
        provenance=provenance,
        artifacts=artifacts,
    )


def _spill_needed(envelope: ToolEnvelope, budget: int | None) -> bool:
    if budget is None:
        return False
    body = json.dumps(
        envelope.model_dump(mode="json"),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    # The response budget also carries a text mirror of structured content.
    return len(body) > budget // 2


async def _publish(
    service: "ExplorationService",
    request: SchematronValidateRequest,
    outcome: SchematronValidationOutcome,
    svrl: bytes,
    native_json: bytes | None,
    provenance: dict[str, JsonValue],
    *,
    name_prefix: str = "report",
    budget: int | None = None,
) -> ToolEnvelope:
    """Publish this call's artifacts, rolling back only its own new entries.

    ``name_prefix`` keeps batch artifact names safe and deterministic by item
    position without using a document path. ``budget`` lets a batch bound each
    item's inline native JSON to a share of the response budget.
    """
    outputs = service.outputs
    assert outputs is not None
    created: list[OutputRef] = []
    try:
        inline_native_json = (
            None if native_json is None else _redacted_native_json_value(native_json)
        )
        with anyio.CancelScope(shield=True):
            svrl_reference = await outputs.put_bytes(
                svrl,
                name=f"{name_prefix}.svrl",
                media_type="application/xml",
                kind="schematron-svrl",
            )
        created.append(svrl_reference)
        await anyio.lowlevel.checkpoint()
        report = SchematronReportProjection(
            projection=request.projection,
            svrl=_artifact(svrl_reference),
        )
        if inline_native_json is not None:
            report = report.model_copy(update={"data": inline_native_json})
        result = SchematronValidationResult(
            document=request.document, outcome=outcome, report=report
        )
        artifacts = [_artifact(svrl_reference)]
        envelope = _envelope(result, provenance, artifacts)
        response_budget = outputs.limits.result_bytes if budget is None else budget
        if native_json is not None and _spill_needed(envelope, response_budget):
            with anyio.CancelScope(shield=True):
                json_reference = await outputs.put_bytes(
                    native_json,
                    name=f"{name_prefix}.json",
                    media_type="application/json",
                    kind="schematron-json",
                )
            created.append(json_reference)
            await anyio.lowlevel.checkpoint()
            report = report.model_copy(
                update={
                    "native_json": _artifact(json_reference),
                    "data": None,
                    "data_truncated": True,
                }
            )
            result = SchematronValidationResult(
                document=request.document, outcome=outcome, report=report
            )
            artifacts = [*artifacts, _artifact(json_reference)]
            envelope = _envelope(result, provenance, artifacts)
        return envelope
    except BaseException:
        # Cleanup must finish even after the caller's scope is cancelled, and
        # one failed delete must not hide the original failure or skip the
        # remaining references.  Only references created by this call are
        # tracked, so pre-existing artifacts are never candidates.
        with anyio.CancelScope(shield=True):
            for reference in reversed(created):
                with suppress(BaseException):
                    await outputs.delete(reference.id)
        raise


def _require_ready(service: "ExplorationService", parameters: Mapping[str, JsonValue]) -> None:
    """Reject request-wide faults before capturing or starting a worker."""
    ensure_supported_parameters(parameters)
    if service.outputs is None:
        raise ToolError("state_closed", "Output store is unavailable")


async def _validate_captured(
    service: "ExplorationService",
    request: SchematronValidateRequest,
    capture: "InputCapture",
    *,
    name_prefix: str = "report",
    budget: int | None = None,
    deadline: float | None = None,
) -> ToolEnvelope:
    """Validate one declared document against an existing capture."""
    _schematron_inputs(capture, request)
    operation = SchematronValidateOperation(
        request_id=secrets.token_hex(16),
        capture=capture_to_wire(capture),
        schema=request.schema,
        document=request.document,
        resources=request.resources,
        phase=request.phase,
        parameters=dict(request.parameters),
        projection=request.projection,
    )
    reply = await service.pool.run(operation, deadline=deadline)
    outcome, svrl, native_json = _worker_result(reply, request)
    return await _publish(
        service,
        request,
        outcome,
        svrl,
        native_json,
        _schematron_provenance(capture, request),
        name_prefix=name_prefix,
        budget=budget,
    )


async def _delete_created(service: "ExplorationService", artifact_ids: list[str]) -> None:
    """Best-effort batch rollback that survives cancellation."""
    outputs = service.outputs
    if outputs is None:
        return
    with anyio.CancelScope(shield=True):
        for artifact_id in reversed(artifact_ids):
            with suppress(BaseException):
                await outputs.delete(artifact_id)


class _TrackedOutputs:
    """Record artifacts created by response rendering for rollback.

    ``render_result`` only needs the store's limits and ``put_bytes``.  The
    wrapper records a result-spill reference as soon as that put returns, so a
    later cancellation or validation failure can still delete it.
    """

    def __init__(self, outputs: OutputStore, created: list[str]) -> None:
        self._outputs = outputs
        self._created = created
        self.limits = outputs.limits

    async def put_bytes(
        self,
        content: bytes,
        *,
        name: str,
        media_type: str,
        kind: str,
        metadata: dict[str, JsonValue] | None = None,
        limit: int | None = None,
    ) -> OutputRef:
        # A cancellation delivered while the store is committing the result
        # must not hide the committed reference from rollback.  Shield only the
        # delegate call; the outer cancellation resumes after the reference is
        # returned and recorded.
        with anyio.CancelScope(shield=True):
            reference = await self._outputs.put_bytes(
                content,
                name=name,
                media_type=media_type,
                kind=kind,
                metadata=metadata,
                limit=limit,
            )
        self._created.append(reference.id)
        await anyio.lowlevel.checkpoint()
        return reference


async def _render_summary(
    service: "ExplorationService", envelope: ToolEnvelope, created: list[str]
) -> ToolEnvelope:
    """Render inside the publication rollback scope and return a fitting envelope."""
    outputs = service.outputs
    assert outputs is not None
    tracked = cast(OutputStore, _TrackedOutputs(outputs, created))
    rendered = await render_result(envelope, tracked, spill=True)
    summary = ToolEnvelope.model_validate_json(
        json.dumps(rendered["structuredContent"], ensure_ascii=False, allow_nan=False)
    )
    # The tool adapter renders the returned envelope once more.  Verify that
    # the exact summary (including the real result-artifact path) takes the
    # direct no-spill path before the call is marked successful.  A failure
    # here must remain inside this operation's rollback scope.
    await render_result(summary, tracked, spill=False)
    return summary


def _batch_item_budget(service: "ExplorationService", count: int) -> int | None:
    """Bound each batch item's inline report to a share of the response budget."""
    outputs = service.outputs
    assert outputs is not None
    total = outputs.limits.result_bytes
    if total is None:
        return None
    return max(1, total // max(1, count))


async def run_schematron_validation(
    service: "ExplorationService", request: SchematronValidateRequest
) -> ToolEnvelope:
    """Validate one document through one native clean-worker operation.

    The coordinator captures every declared input, rejects unsupported
    parameter shapes before starting a worker, and publishes the SVRL artifact
    only for a completed native report.  A fault carries no outcome or report.
    """
    started = time.monotonic()
    capture: InputCapture | None = None
    status = "error"
    created: list[str] = []
    try:
        _require_ready(service, request.parameters)
        refs = (request.schema, request.document, *request.resources)
        async with service.inputs.operation_capture(request.workspace_id, refs) as captured:
            capture = captured
            seconds = service.pool.limits.compile_query_seconds
            deadline = None if seconds is None else time.monotonic() + seconds
            envelope = await _validate_captured(service, request, captured, deadline=deadline)
            created.extend(artifact.id for artifact in envelope.artifacts)
            summary = await _render_summary(service, envelope, created)
        status = "ok"
        return summary
    except BaseException:
        await _delete_created(service, created)
        raise
    finally:
        service.audit.emit(
            operation="schematron_validate",
            status=status,
            duration=time.monotonic() - started,
            workspace_id=None if capture is None else capture.workspace_id,
            generation=None if capture is None else capture.generation,
            input_digest=(
                None
                if capture is None
                else next(
                    (item.digest for item in capture.files if item.path == request.document.path),
                    None,
                )
            ),
        )


async def run_schematron_validation_documents(
    service: "ExplorationService", request: SchematronValidateDocumentsRequest
) -> ToolEnvelope:
    """Validate independent documents against one shared Schematron schema.

    One capture and one worker operation per document preserve native compile
    and validate semantics. A document's operational fault becomes its own
    redacted item and never changes a peer's verdict. Completed items retain
    their own exact SVRL and optional native JSON artifacts with deterministic
    position-based names. Request-wide empty, duplicate, path, parameter and
    output-store faults keep their existing typed semantics.
    """
    started = time.monotonic()
    capture: InputCapture | None = None
    status = "error"
    created: list[str] = []
    try:
        if not request.documents:
            raise ToolError("invalid_argument", "Batch validation needs at least one item")
        _require_ready(service, request.parameters)
        if (
            service.pool.limits.corpus_max_files is not None
            and len(request.documents) > service.pool.limits.corpus_max_files
        ):
            raise ToolError("quota_exceeded", "Batch exceeds the operator file budget")
        refs = (request.schema, *request.documents, *request.resources)
        seconds = service.pool.limits.batch_seconds
        deadline = None if seconds is None else time.monotonic() + seconds
        async with service.inputs.operation_capture(request.workspace_id, refs) as captured:
            capture = captured
            budget = _batch_item_budget(service, len(request.documents))
            items: list[SchematronDocumentResult] = []
            for position, document in enumerate(request.documents, start=1):
                item_request = SchematronValidateRequest(
                    workspace_id=request.workspace_id,
                    schema=request.schema,
                    document=document,
                    resources=request.resources,
                    phase=request.phase,
                    parameters=request.parameters,
                    projection=request.projection,
                )
                try:
                    envelope = await _validate_captured(
                        service,
                        item_request,
                        captured,
                        name_prefix=f"report-{position}",
                        budget=budget,
                        deadline=deadline,
                    )
                except ToolError as exc:
                    if exc.fault.code in _REQUEST_WIDE_STATE_CODES:
                        raise
                    items.append(
                        SchematronDocumentResult(
                            document=document, fault=_redacted_fault(exc.fault)
                        )
                    )
                    continue
                created.extend(artifact.id for artifact in envelope.artifacts)
                result = SchematronValidationResult.model_validate_json(
                    json.dumps(envelope.data, ensure_ascii=False, allow_nan=False)
                )
                items.append(
                    SchematronDocumentResult(
                        document=document, outcome=result.outcome, report=result.report
                    )
                )
            batch = SchematronDocumentsResult(items=tuple(items))
            envelope = ToolEnvelope(
                data=batch.model_dump(mode="json"),
                provenance=_schematron_documents_provenance(captured, request),
            )
            # Render while this call still owns every newly published report.
            # Each item carries its own report refs, so the top-level envelope
            # must not duplicate them.  A response or store failure rolls back
            # all new reports (and any new result spill) instead of orphaning
            # them outside the service boundary.
            summary = await _render_summary(service, envelope, created)
        status = "ok"
        return summary
    except BaseException:
        await _delete_created(service, created)
        raise
    finally:
        service.audit.emit(
            operation="schematron_validate_documents",
            status=status,
            duration=time.monotonic() - started,
            workspace_id=None if capture is None else capture.workspace_id,
            generation=None if capture is None else capture.generation,
        )
