"""Schema/document exploration over temporary session input captures."""

import hashlib
import json
import secrets
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from pydantic import JsonValue

from ..audit import AuditLogger
from ..captures import InputCapture
from ..contracts import (
    ArtifactRef,
    BatchValidationItem,
    ExplainIssueRequest,
    ExtensionPolicyConfig,
    FileRef,
    FindComponentsRequest,
    InspectSchemaRequest,
    Page,
    PageResult,
    QueryDocumentRequest,
    SchemaRef,
    ToolEnvelope,
    ValidateDocumentRequest,
    ValidateDocumentsRequest,
)
from ..errors import ToolError
from ..inputs import SessionInputs
from ..output_store import OutputStore
from ..pagination import PageTokens
from ..worker_protocol import (
    BatchParseOperation,
    DescribeOperation,
    FindOperation,
    ParseOperation,
    QueryOperation,
    WorkerReply,
)
from ..workers import WorkerPool, capture_to_wire
from .operations import (
    _catalog_error,
    _OffersSource,
    _resolved_grammar_digest,
    build_catalog_with_grants,
    narrow_extension_policy,
    resolve_catalog_target,
)

_EXPLANATIONS: dict[str, dict[str, JsonValue]] = {
    "compose-cycle": {
        "summary": "A schema include/import cycle reached a dependency already being composed.",
        "actions": [
            "Inspect the schema dependency chain and confirm its includes/imports are intentional.",
            "Check the complete compilation report before relying on the resulting schema.",
        ],
        "uncertainty": "A schema-cycle warning alone does not justify editing the instance document.",
    },
    "order": {
        "summary": "Child elements do not match the declared content-model order.",
        "actions": ["Compare the parent's children with its declared sequence or choice."],
        "uncertainty": "Recovery may identify the parent rather than one offending child.",
    },
    "invalid-attribute": {
        "summary": "An attribute is not accepted by the element declaration.",
        "actions": ["Check its expanded name, declared attributes, and wildcard policy."],
        "uncertainty": "Namespace and parse options affect attribute binding.",
    },
    "occurrence-max": {
        "summary": "Content appears more often than its declaration permits.",
        "actions": ["Inspect the repeated content and its declared maximum occurrence count."],
        "uncertainty": "Recovery may report the container rather than every excess occurrence.",
    },
    "occurrence-min": {
        "summary": "Required child content is missing from its container.",
        "actions": ["Inspect the parent's required children and minimum occurrence counts."],
        "uncertainty": "The location is the container, not a nonexistent missing child.",
    },
    "unexpected-element": {
        "summary": "A child element is not accepted at this content-model position.",
        "actions": ["Check its expanded name, position, and allowed occurrence counts."],
        "uncertainty": "Earlier errors can affect content-model recovery.",
    },
    "schema-compose": {
        "summary": "Schema composition could not resolve or combine a dependency.",
        "actions": ["Inspect include/import locations and provide the complete schema closure."],
        "uncertainty": "An incomplete schema cannot establish document validity.",
    },
    "missing-attribute": {
        "summary": "A required attribute is absent from an element.",
        "actions": ["Inspect the element location and add the declared attribute."],
        "uncertainty": "Defaults and parse modes can affect the bound tree, not this requirement.",
    },
    "value": {
        "summary": "Text content does not satisfy the declared datatype or facets.",
        "actions": ["Compare the lexical value with the declared type and constraint evidence."],
        "uncertainty": "A parse mode does not relax facet validation.",
    },
    "unknown-root": {
        "summary": "The document root matches no global element declaration.",
        "actions": ["Check the root's expanded name and the schemas selected for validation."],
        "uncertainty": "An unbound root cannot be queried as a usable document tree.",
    },
    "declaration-duplicate": {
        "summary": "Two declarations occupy the same symbol space or exclusive declaration slot.",
        "actions": ["Compare each declaration's source occurrence and expanded name."],
        "uncertainty": "Introspection preserves invalid duplicate declarations for diagnosis.",
    },
    "identity-key": {
        "summary": "A key field is missing or a key value is duplicated in its constraint scope.",
        "actions": ["Inspect the key selector, fields and related occurrence locations."],
        "uncertainty": "Identity constraints use the processor's documented XPath subset.",
    },
    "identity-keyref": {
        "summary": "A keyref value has no matching key or unique value in scope.",
        "actions": ["Check the referenced constraint and the candidate key occurrence."],
        "uncertainty": "A keyref check depends on the selected validation root and options.",
    },
    "extension-rule-unavailable": {
        "summary": "A selected extension rule was unavailable or matched no proven occurrence.",
        "actions": [
            "Check that the rule's collection is granted and selected and its target matches.",
            "For a required rule, confirm the document has an occurrence the selector can prove.",
        ],
        "uncertainty": "An unavailable rule never proves rule compliance; effective_valid stays unestablished.",
    },
    "extension-rule-blocked": {
        "summary": "An additive rule could not run because its prerequisite evidence was unavailable.",
        "actions": [
            "For typed rules, repair base grammar errors so typed binding evidence is current.",
            "Check that the rule selector matched the expected kind of occurrence.",
        ],
        "uncertainty": "A blocked rule is incomplete evidence, not a proven rule violation or pass.",
    },
    "extension-rule-error": {
        "summary": "An additive rule raised an error or returned malformed finding evidence.",
        "actions": [
            "Inspect the rule error message and the supplier's rule implementation.",
            "Re-run validation after the supplier fixes the rule defect.",
        ],
        "uncertainty": "A rule failure leaves additive validation incomplete rather than passed.",
    },
    "schema-hint": {
        "summary": "An advisory schema-location hint could not be used.",
        "actions": ["Check the hinted resource and explicit namespace/schema mappings."],
        "uncertainty": "Policy denials are failures, not harmless missing hints.",
    },
    "unknown-substitution-head": {
        "summary": "A substitutionGroup QName names no global element declaration.",
        "actions": [
            "Check the QName's prefix binding and the expanded head declaration identity.",
            "For an explicit legacy reference, call pyxsd_inspect_schema with view "
            "diagnostics for measured strict-namespace evidence.",
        ],
        "uncertainty": "Default strict handling has no further namespace alternative to probe; legacy mode already resolves many prefixed heads.",
    },
}


def _batch_result_items(reply: WorkerReply) -> list[dict[str, JsonValue]]:
    if reply.status == "error":
        assert reply.fault is not None
        raise ToolError(
            reply.fault.code,
            reply.fault.message,
            retryable=reply.fault.retryable,
            details=reply.fault.details,
        )
    if not isinstance(reply.result, dict) or not isinstance(reply.result.get("items"), list):
        raise ToolError("ipc_protocol", "Batch returned malformed service data")
    return cast(list[dict[str, JsonValue]], reply.result["items"])


def _rule_explanation_fields(
    issue: dict[str, JsonValue], index: int, curated_actions: list[str]
) -> dict[str, JsonValue]:
    raw_details = issue.get("details")
    details: dict[str, JsonValue] = raw_details if isinstance(raw_details, dict) else {}
    raw_guidance = details.get("guidance")
    guidance = raw_guidance if isinstance(raw_guidance, str) else None
    raw_link = details.get("link")
    link = raw_link if isinstance(raw_link, str) else None
    raw_primary = issue.get("location")
    primary: dict[str, JsonValue] | None = raw_primary if isinstance(raw_primary, dict) else None
    raw_related = issue.get("related_locations")
    related: list[JsonValue] = raw_related if isinstance(raw_related, list) else []
    locations: list[JsonValue] = [item for item in (primary, *related) if item is not None]
    raw_message = issue.get("message")
    message = raw_message if isinstance(raw_message, str) else ""
    actions: list[JsonValue] = [guidance] if guidance is not None else list(curated_actions)
    if primary is not None and primary.get("pointer") is None:
        query: JsonValue = {"tool": "pyxsd_query_document", "location": primary}
    elif primary is not None:
        query = {"pointer": primary.get("pointer")}
    else:
        query = {"location": None}
    rule: dict[str, JsonValue] = {
        "local_id": details.get("rule"),
        "collection": details.get("collection"),
        "revision": details.get("revision"),
        "policy": details.get("policy"),
        "status": details.get("status"),
    }
    return {
        "known": True,
        "explanation_source": "retained-rule",
        "summary": guidance if guidance is not None else message,
        "actions": actions,
        "uncertainty": (
            f"Additive rule finding with stage status {details.get('status')}; "
            "base_valid, rules_valid and effective_valid are separate verdicts."
        ),
        "guidance": guidance,
        "link": link,
        "remediation": details.get("remediation"),
        "locations": locations,
        "related_locations": related,
        "rule": rule,
        "query": query,
        "issue_index": index,
    }


def _valid_report(report: JsonValue) -> bool:
    if not isinstance(report, dict):
        return False
    counts = report.get("counts")
    return isinstance(counts, dict) and counts.get("error") == 0


def _required_paths(refs: tuple[FileRef | SchemaRef, ...]) -> list[tuple[str, str]]:
    paths: list[tuple[str, str]] = []
    for ref in refs:
        if isinstance(ref, SchemaRef):
            paths.append((ref.source.path, "schema"))
            paths.extend((item.path, "schema") for item in ref.options.namespace_schemas.values())
        else:
            paths.append((ref.path, "document"))
    return paths


def _require_present(capture: InputCapture, paths: list[tuple[str, str]]) -> None:
    present = {item.path for item in capture.files}
    missing = sorted({path for path, _role in paths if path not in present})
    if missing:
        raise ToolError(
            "not_found",
            "Required file is not present in the workspace inputs",
            details={
                "role": next(role for path, role in paths if path == missing[0]),
                "path": missing[0],
                "missing": [str(path) for path in missing],
            },
        )


_NARROWING_ATTRS = (
    "operations",
    "extension_validation",
    "collections",
    "operation_ids",
    "rule_ids",
    "exclude",
)


def _extension_selected(request: Any) -> bool:
    if getattr(request, "target", None) is not None:
        return True
    if any(getattr(request, name) is not None for name in _NARROWING_ATTRS):
        return True
    return bool(getattr(request, "catalog_manifests", ()))


def _batch_extension_selected(request: Any) -> bool:
    if _extension_selected(request):
        return True
    return any(item.target is not None for item in request.documents)


def _stage_explanation(
    *,
    status: str,
    required_incomplete: bool,
    has_unavailable: bool,
    violation_count: int,
    finding_count: int,
    matched_count: int,
    policy_mode: str,
) -> tuple[str, str, str]:
    """Classify one rule stage into an outcome label, reason and remediation."""
    if status == "disabled":
        return (
            "disabled",
            "Extension rule validation is disabled by the effective policy.",
            "Set extension_validation to report or enforce with an authorized collection to run checks.",
        )
    if required_incomplete and has_unavailable:
        return (
            "unavailable",
            "A required extension rule was unavailable or matched no proven occurrence.",
            "Grant and select the required rule collection and ensure matching occurrences exist, then revalidate.",
        )
    if status != "complete":
        return (
            "incomplete",
            "Extension rule validation did not complete for every selected check.",
            "Inspect the blocked or error rule findings and base validity, then revalidate.",
        )
    if violation_count > 0:
        if policy_mode == "enforce":
            return (
                "violations",
                f"Extension rules found {violation_count} violation(s) under enforce policy.",
                "Correct the reported rule violations before using the document under enforce policy.",
            )
        return (
            "violations",
            f"Extension rules found {violation_count} violation(s) under report policy.",
            "Correct the reported rule violations; report policy does not block on rule findings.",
        )
    if finding_count > 0:
        return (
            "warnings",
            "Extension rules produced findings without error-severity violations.",
            "Review the retained warning findings, guidance and locations.",
        )
    if matched_count == 0:
        return (
            "no-matches",
            "Selected extension rules matched no occurrences in this document.",
            "Confirm the target, selectors and collection/rule filters if checks were expected to run.",
        )
    return (
        "no-violations",
        "All completed extension rules passed without findings.",
        "No rule remediation is needed.",
    )


def _extension_view(
    item: Any,
    *,
    offset: int,
    issues: list[JsonValue],
    report_ref: dict[str, JsonValue] | None,
) -> dict[str, JsonValue]:
    report = item.report
    assert report is not None
    all_issues = cast(list[JsonValue], report["issues"])
    counts = cast(dict[str, JsonValue], report["counts"])
    suppressed = int(cast(int, report["suppressed_count"]))
    raw_diag = report.get("diagnostics_complete")
    diagnostics_complete = raw_diag if isinstance(raw_diag, bool) else None
    truncated = suppressed > 0 or diagnostics_complete is False
    has_unavailable = any(
        cast(dict[str, JsonValue], issue).get("code") == "extension-rule-unavailable"
        for issue in all_issues
    )
    policy_mode = cast(str, item.policy.get("extension_validation", "report"))
    outcome, reason, remediation = _stage_explanation(
        status=item.status,
        required_incomplete=item.required_incomplete,
        has_unavailable=has_unavailable,
        violation_count=item.violation_count,
        finding_count=len(all_issues),
        matched_count=item.matched_count,
        policy_mode=policy_mode,
    )
    return {
        "status": item.status,
        "complete": item.complete,
        "outcome": outcome,
        "base_valid": item.base_valid,
        "rules_valid": item.rules_valid,
        "effective_valid": item.effective_valid,
        "required_incomplete": item.required_incomplete,
        "operational_gate_failure": item.required_incomplete or item.status == "stale",
        "violation_count": item.violation_count,
        "matched_count": item.matched_count,
        "evaluated_count": item.evaluated_count,
        "finding_count": len(all_issues),
        "counts": counts,
        "suppressed_count": suppressed,
        "truncated": truncated,
        "diagnostics_complete": diagnostics_complete,
        "policy": cast(dict[str, JsonValue], item.policy),
        "offset": offset,
        "issues": cast(JsonValue, issues),
        "report": cast(JsonValue, report_ref),
        "reason": reason,
        "remediation": remediation,
        "discovery": {
            "describe_operations": "pyxsd_describe_operations",
            "call_operation": "pyxsd_call_operation",
            "explain_issue": "pyxsd_explain_issue",
            "validate_documents": "pyxsd_validate_documents",
        },
    }


def _artifact_ref_model(ref: Any) -> ArtifactRef:
    return ArtifactRef(
        id=ref.id,
        path=str(ref.path),
        media_type=ref.media_type,
        size=ref.size,
        digest=ref.digest,
        created_at=ref.created_at,
        kind=ref.kind,
    )


def parse_validation_reply(raw: Any, expected_count: int) -> list[Any]:
    """Validate a trusted validation reply's item count and wire shapes."""
    from pydantic import ValidationError

    from ..execution import ExtensionValidationResult

    try:
        parsed = ExtensionValidationResult.model_validate(raw)
    except ValidationError as exc:
        raise ToolError("ipc_protocol", "Execution returned malformed validation data") from exc
    if len(parsed.items) != expected_count:
        raise ToolError("ipc_protocol", "Execution returned an unexpected validation item count")
    return list(parsed.items)


class ExplorationService:
    def __init__(
        self,
        inputs: SessionInputs,
        pool: WorkerPool,
        *,
        outputs: OutputStore | None = None,
        tokens: PageTokens | None = None,
        audit: AuditLogger | None = None,
        settings: Any = None,
        pipeline: Any = None,
    ) -> None:
        self.inputs, self.pool = inputs, pool
        self.outputs = outputs
        self.tokens = PageTokens() if tokens is None else tokens
        self.audit = AuditLogger() if audit is None else audit
        self.settings = settings
        self.pipeline = pipeline
        self.trusted_execution = pipeline.trusted_execution if pipeline is not None else None

    @asynccontextmanager
    async def _capture(
        self, workspace_id: str, refs: tuple[FileRef | SchemaRef, ...] = ()
    ) -> AsyncIterator[InputCapture]:
        async with self.inputs.operation_capture(workspace_id, refs) as capture:
            _require_present(capture, _required_paths(refs))
            yield capture

    @staticmethod
    def _fingerprint(capture: InputCapture, schema: SchemaRef | None) -> str:
        data = {
            "files": [(item.path, item.digest, item.size) for item in capture.files],
            "schema": None if schema is None else schema.model_dump(mode="json"),
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _provenance(
        self, capture: InputCapture, schema: SchemaRef | None, source_path: str
    ) -> dict[str, JsonValue]:
        item = next((item for item in capture.files if item.path == source_path), None)
        return {
            "workspace_id": capture.workspace_id,
            "generation": capture.generation,
            "source": {
                "path": source_path,
                "digest": None if item is None else item.digest,
                "size": None if item is None else item.size,
            },
            "schema_fingerprint": self._fingerprint(capture, schema),
            "options": (
                {"hinted": True} if schema is None else schema.options.model_dump(mode="json")
            ),
        }

    @staticmethod
    def _result_id(request: Any, capture: InputCapture) -> str:
        data = {
            "request": request.model_dump(mode="json", exclude={"page"}),
            "generation": capture.generation,
            "files": [(item.path, item.digest, item.size) for item in capture.files],
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _deadline(self, seconds: int | None) -> float | None:
        return None if seconds is None else time.monotonic() + seconds

    def _position(self, page: Page, result_id: str) -> tuple[int, int | None]:
        budget = self.pool.limits.page_items
        limit = page.limit if page.limit is not None else budget
        if limit is not None and budget is not None and limit > budget:
            raise ToolError("invalid_argument", "Page limit exceeds the operator budget")
        offset = 0 if page.cursor is None else self.tokens.decode_page(result_id, page.cursor)
        return offset, limit

    def _envelope(
        self,
        reply: WorkerReply,
        *,
        provenance: dict[str, JsonValue],
        result_id: str,
        offset: int = 0,
    ) -> ToolEnvelope:
        if reply.status == "error":
            assert reply.fault is not None
            raise ToolError(
                reply.fault.code,
                reply.fault.message,
                retryable=reply.fault.retryable,
                details={**reply.fault.details, **provenance},
            )
        if not isinstance(reply.result, dict):
            raise ToolError("ipc_protocol", "Worker returned malformed service data")
        data = dict(reply.result)
        page_data = data.pop("page", None)
        page = None
        if isinstance(page_data, dict):
            returned = int(cast(int, page_data["returned"]))
            truncated = bool(page_data["truncated"])
            next_cursor = (
                self.tokens.encode_page(result_id, offset + returned) if truncated else None
            )
            page = PageResult(
                returned=returned,
                next_cursor=next_cursor,
                truncated=truncated,
                total=int(cast(int, page_data["total"])),
            )
        return ToolEnvelope(data=data, provenance=provenance, page=page)

    def _audit(
        self,
        operation: str,
        started: float,
        status: str,
        capture: InputCapture | None,
    ) -> None:
        self.audit.emit(
            operation=operation,
            status=status,
            duration=time.monotonic() - started,
            workspace_id=None if capture is None else capture.workspace_id,
            generation=None if capture is None else capture.generation,
        )

    async def inspect_schema(self, request: InspectSchemaRequest) -> ToolEnvelope:
        started, status, capture = time.monotonic(), "ok", None
        try:
            async with self._capture(request.workspace_id, (request.schema_ref,)) as capture:
                result_id = self._result_id(request, capture)
                offset, limit = self._position(request.page, result_id)
                reply = await self.pool.run(
                    DescribeOperation(
                        request_id=secrets.token_hex(16),
                        capture=capture_to_wire(capture),
                        schema_ref=request.schema_ref,
                        component_ids=request.component_ids,
                        view=request.view,
                        depth=request.depth,
                        offset=offset,
                        limit=limit,
                    ),
                    deadline=self._deadline(self.pool.limits.compile_query_seconds),
                )
                return self._envelope(
                    reply,
                    provenance=self._provenance(
                        capture, request.schema_ref, request.schema_ref.source.path
                    ),
                    result_id=result_id,
                    offset=offset,
                )
        except BaseException:
            status = "error"
            raise
        finally:
            self._audit("inspect_schema", started, status, capture)

    async def find_schema_components(self, request: FindComponentsRequest) -> ToolEnvelope:
        started, status, capture = time.monotonic(), "ok", None
        try:
            async with self._capture(request.workspace_id, (request.schema_ref,)) as capture:
                result_id = self._result_id(request, capture)
                offset, limit = self._position(request.page, result_id)
                reply = await self.pool.run(
                    FindOperation(
                        request_id=secrets.token_hex(16),
                        capture=capture_to_wire(capture),
                        schema_ref=request.schema_ref,
                        text=request.text,
                        component_kind=request.kind,
                        name=request.name,
                        namespace=request.namespace,
                        component_id=request.component_id,
                        direction=request.direction,
                        depth=request.depth,
                        offset=offset,
                        limit=limit,
                    ),
                    deadline=self._deadline(self.pool.limits.compile_query_seconds),
                )
                return self._envelope(
                    reply,
                    provenance=self._provenance(
                        capture, request.schema_ref, request.schema_ref.source.path
                    ),
                    result_id=result_id,
                    offset=offset,
                )
        except BaseException:
            status = "error"
            raise
        finally:
            self._audit("find_schema_components", started, status, capture)

    async def validate_document(self, request: ValidateDocumentRequest) -> ToolEnvelope:
        started, status, capture = time.monotonic(), "ok", None
        try:
            extended = _extension_selected(request)
            refs: tuple[FileRef | SchemaRef, ...] = (request.document,)
            if request.schema_ref is not None:
                refs = (request.schema_ref, request.document)
            if extended and request.catalog_manifests:
                refs = (*refs, *request.catalog_manifests)
            async with self._capture(request.workspace_id, refs) as capture:
                if extended:
                    return await self._validate_extended_document(request, capture)
                result_id = self._result_id(request, capture)
                offset, limit = self._position(request.page, result_id)
                reply = await self.pool.run(
                    ParseOperation(
                        request_id=secrets.token_hex(16),
                        capture=capture_to_wire(capture),
                        schema_ref=request.schema_ref,
                        document=request.document,
                        issue_offset=offset,
                        issue_limit=limit,
                    ),
                    deadline=self._deadline(self.pool.limits.compile_query_seconds),
                )
                if reply.status == "ok" and isinstance(reply.result, dict):
                    report = reply.result.get("report")
                    reply = reply.model_copy(
                        update={
                            "result": {
                                **reply.result,
                                "valid": _valid_report(report),
                                "binding_available": reply.result.get("root_present"),
                            }
                        }
                    )
                envelope = self._envelope(
                    reply,
                    provenance=self._provenance(capture, request.schema_ref, request.document.path),
                    result_id=result_id,
                    offset=offset,
                )
                report_data = (
                    envelope.data.get("report") if isinstance(envelope.data, dict) else None
                )
                if isinstance(envelope.data, dict) and envelope.data.get("valid") is True:
                    envelope = envelope.model_copy(
                        update={"data": {**envelope.data, "report": None}, "page": None}
                    )
                    report_data = None
                if (
                    self.outputs is not None
                    and isinstance(envelope.data, dict)
                    and envelope.data.get("valid") is False
                    and isinstance(report_data, dict)
                ):
                    reference = await self.outputs.put_bytes(
                        json.dumps(report_data, separators=(",", ":")).encode(),
                        name="report.json",
                        media_type="application/json",
                        kind="report",
                    )
                    from ..contracts import ArtifactRef

                    envelope = envelope.model_copy(
                        update={
                            "artifacts": [
                                ArtifactRef(
                                    id=reference.id,
                                    path=str(reference.path),
                                    media_type=reference.media_type,
                                    size=reference.size,
                                    digest=reference.digest,
                                    created_at=reference.created_at,
                                    kind=reference.kind,
                                )
                            ]
                        }
                    )
                return envelope
        except BaseException:
            status = "error"
            raise
        finally:
            self._audit("validate_document", started, status, capture)

    async def validate_documents(self, request: ValidateDocumentsRequest) -> ToolEnvelope:
        started, status, capture = time.monotonic(), "ok", None
        try:
            if not request.documents:
                raise ToolError("invalid_argument", "Batch validation needs at least one item")
            if (
                self.pool.limits.corpus_max_files is not None
                and len(request.documents) > self.pool.limits.corpus_max_files
            ):
                raise ToolError("quota_exceeded", "Batch exceeds the operator file budget")
            if _batch_extension_selected(request):
                return await self._validate_extended_documents(request)
            batch_refs: tuple[FileRef | SchemaRef, ...] = (
                *(entry.schema_ref for entry in request.documents if entry.schema_ref),
                *(entry.document for entry in request.documents),
            )
            async with self.inputs.operation_capture(request.workspace_id, batch_refs) as capture:
                operation = BatchParseOperation(
                    request_id=secrets.token_hex(16),
                    capture=capture_to_wire(capture),
                    items=request.documents,
                )
                reply = await self.pool.run(
                    operation,
                    deadline=self._deadline(self.pool.limits.batch_seconds),
                )
                items_data = _batch_result_items(reply)
                results: list[dict[str, JsonValue]] = []
                summary = {"total": 0, "valid": 0, "invalid": 0, "failed": 0}
                for item_request, item in zip(request.documents, items_data, strict=True):
                    summary["total"] += 1
                    document = item.get("document")
                    path = (
                        document.get("path")
                        if isinstance(document, dict)
                        else cast(str, item.get("path", ""))
                    )
                    report_data = item.get("report")
                    report: JsonValue = None
                    if item.get("valid") is False:
                        summary["invalid"] += 1
                    elif item.get("valid") is True:
                        summary["valid"] += 1
                    else:
                        summary["failed"] += 1
                    if (
                        item.get("valid") is False
                        and isinstance(report_data, dict)
                        and self.outputs is not None
                    ):
                        reference = await self.outputs.put_bytes(
                            json.dumps(report_data, separators=(",", ":")).encode(),
                            name="report.json",
                            media_type="application/json",
                            kind="report",
                        )
                        from ..contracts import ArtifactRef

                        report = cast(
                            JsonValue,
                            ArtifactRef(
                                id=reference.id,
                                path=str(reference.path),
                                media_type=reference.media_type,
                                size=reference.size,
                                digest=reference.digest,
                                created_at=reference.created_at,
                                kind=reference.kind,
                            ).model_dump(mode="json"),
                        )
                    valid = item.get("valid")
                    provenance = (
                        None
                        if valid is None
                        else {
                            "generation": capture.generation,
                            "schema_fingerprint": self._fingerprint(
                                capture, item_request.schema_ref
                            ),
                        }
                    )
                    results.append(
                        {
                            "document": {"path": path},
                            "valid": valid,
                            "counts": item.get("counts"),
                            "report": report,
                            "fault": item.get("fault"),
                            "provenance": cast(JsonValue, provenance),
                        }
                    )
                return ToolEnvelope(
                    data={"results": cast(JsonValue, results), "summary": cast(JsonValue, summary)},
                    provenance={
                        "workspace_id": capture.workspace_id,
                        "generation": capture.generation,
                    },
                )
        except BaseException:
            status = "error"
            raise
        finally:
            self._audit("validate_documents", started, status, capture)

    async def query_document(self, request: QueryDocumentRequest) -> ToolEnvelope:
        started, status, capture = time.monotonic(), "ok", None
        try:
            async with self._capture(
                request.workspace_id, (request.schema_ref, request.document)
            ) as capture:
                result_id = self._result_id(request, capture)
                offset, limit = self._position(request.page, result_id)
                reply = await self.pool.run(
                    QueryOperation(
                        request_id=secrets.token_hex(16),
                        capture=capture_to_wire(capture),
                        schema_ref=request.schema_ref,
                        document=request.document,
                        xpath=request.xpath,
                        namespaces=request.namespaces,
                        result=request.result,
                        offset=offset,
                        limit=limit,
                        location=request.location,
                    ),
                    deadline=self._deadline(self.pool.limits.compile_query_seconds),
                )
                envelope = self._envelope(
                    reply,
                    provenance=self._provenance(capture, request.schema_ref, request.document.path),
                    result_id=result_id,
                    offset=offset,
                )
                return envelope
        except BaseException:
            status = "error"
            raise
        finally:
            self._audit("query_document", started, status, capture)

    async def explain_issue(self, request: ExplainIssueRequest) -> ToolEnvelope:
        started, status = time.monotonic(), "ok"
        try:
            known = request.code in _EXPLANATIONS
            data: dict[str, JsonValue] = (
                {"code": request.code, "known": True, **_EXPLANATIONS[request.code]}
                if known
                else {
                    "code": request.code,
                    "known": False,
                    "summary": "Unknown issue code",
                    "actions": [],
                    "uncertainty": "No curated explanation is available for this code.",
                }
            )
            if request.report is not None or request.issue_index is not None:
                if request.report is None or request.issue_index is None or self.outputs is None:
                    raise ToolError("invalid_argument", "Issue lookup needs a report and index")
                issue = await self._issue(request)
                if isinstance(issue, dict) and issue.get("code") != request.code:
                    raise ToolError(
                        "invalid_argument",
                        "Supplied code does not match the referenced issue",
                        details={"supplied": request.code, "actual": issue.get("code")},
                    )
                data["issue"] = issue
                if isinstance(issue, dict) and issue.get("phase") == "extension":
                    data.update(
                        _rule_explanation_fields(
                            issue, request.issue_index, list(cast(list[str], data["actions"]))
                        )
                    )
            return ToolEnvelope(data=data)
        except BaseException:
            status = "error"
            raise
        finally:
            self._audit("explain_issue", started, status, None)

    async def _issue(self, request: ExplainIssueRequest) -> JsonValue:
        assert request.report is not None and request.issue_index is not None
        assert self.outputs is not None
        data = await self.outputs.read_ref(request.report)
        try:
            report = json.loads(data)
            return report["issues"][request.issue_index]
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise ToolError("not_found", "Issue reference is unavailable") from exc

    def _host_policy(self) -> Any:
        from pyxsd.extension_policy import ExtensionPolicy

        return self.settings.extension_policy() if self.settings is not None else ExtensionPolicy()

    def _grant_specs(self) -> tuple[Any, ...]:
        return self.settings.extension_grant_specs() if self.settings is not None else ()

    def _backend(self) -> str:
        if self.settings is not None:
            return cast(str, self.settings.execution_backend)
        return "trusted-local" if self.trusted_execution is not None else "disabled"

    def _validation_catalog(self, capture: InputCapture, manifests: tuple[FileRef, ...]) -> Any:
        from pyxsd.catalog.sources import ManifestOffer
        from pyxsd.extension_policy import ExtensionPolicy

        from ..captures import InputPolicyError, InputResourcePolicy
        from ..catalog_guard import check_workspace_catalog

        policy = InputResourcePolicy(capture, self.pool.limits)
        offers = []
        for ref in manifests:
            try:
                captured = policy.read(ref.path, base=None, purpose="schema")
            except FileNotFoundError as exc:
                raise ToolError(
                    "not_found",
                    "Catalog manifest is not present in the capture",
                    details={"path": ref.path},
                ) from exc
            except InputPolicyError as exc:
                raise ToolError(exc.code, str(exc)) from exc
            offers.append(
                ManifestOffer(
                    captured.content,
                    ref.path,
                    base_directory=str((capture.root / ref.path).parent),
                )
            )
        host_policy = self._host_policy()
        host_floor = None if host_policy == ExtensionPolicy() else host_policy
        try:
            catalog = build_catalog_with_grants(
                [_OffersSource(offers, ())],
                host_policy=host_floor,
                grant_specs=self._grant_specs(),
            )
        except Exception as exc:
            raise _catalog_error(exc) from exc
        check_workspace_catalog(catalog, [offer.source_id for offer in offers])
        return catalog

    @staticmethod
    def _record_binding(catalog: Any, record: Any, policy: Any) -> str:
        from pyxsd.catalog.errors import CatalogDefinitionError
        from pyxsd.operations_cli import _binding_for

        try:
            return _binding_for(record, catalog=catalog, policy=policy)
        except CatalogDefinitionError as exc:
            raise ToolError("invalid_argument", str(exc)) from exc

    @staticmethod
    def _clean_schema_ref_for(
        catalog: Any,
        record: Any,
        schema_ref: SchemaRef | None,
        capture: InputCapture,
        binding: str,
    ) -> SchemaRef | None:
        if schema_ref is not None or binding not in ("xsd", "rng"):
            return schema_ref
        from pyxsd.catalog.records import ResourceRecord

        resource = cast(ResourceRecord, catalog._resolve_ref(record.resource))
        matches = [item for item in capture.files if item.digest == resource.sha256]
        if len(matches) != 1:
            return None
        return SchemaRef(
            source=FileRef(path=matches[0].path),
            format="xsd" if record.language == "xsd" else "relax-ng",
        )

    @asynccontextmanager
    async def _validation_grant(self, catalog: Any) -> AsyncIterator[Any]:
        if self.pipeline is None:
            yield None
            return
        import anyio

        with tempfile.TemporaryDirectory(
            prefix="validation-grant-", dir=self.pipeline.grant_root
        ) as directory:
            root = Path(directory).resolve()
            grant = await anyio.to_thread.run_sync(self.pipeline._stage_grant, catalog, root)
            yield grant

    def _catalog_resource_policy(self, capture: InputCapture, catalog: Any) -> Any:
        from pyxsd.catalog.cache import ResourceCache
        from pyxsd.catalog.policy import CatalogResourcePolicy
        from pyxsd.catalog.resources import VerifiedResourceStore
        from pyxsd.catalog.settings import FetchMode
        from pyxsd.remote import RemoteResourcePolicy

        if self.pipeline is not None:
            store = self.pipeline._store()
            return self.pipeline._catalog_policy(catalog, store, allow_network=False)
        cache = object.__new__(ResourceCache)
        object.__setattr__(cache, "root", Path(capture.root) / ".pyxsd-cache")
        store = VerifiedResourceStore(cache)
        return CatalogResourcePolicy(
            catalog,
            RemoteResourcePolicy(),
            store=store,
            fetch_mode=FetchMode.OFFLINE,
        )

    def _verify_item_provenance(
        self,
        item: Any,
        capture: InputCapture,
        record: Any,
        catalog: Any,
        catalog_policy: Any,
        clean_schema_ref: SchemaRef | None,
        clean_ran: bool,
        clean_base_valid: bool | None,
        entry: Any,
    ) -> None:
        prov = item.provenance
        doc_info = cast(dict[str, JsonValue], prov["document"])
        mismatches: list[str] = []
        if prov.get("workspace_id") != capture.workspace_id:
            mismatches.append("workspace_id")
        if prov.get("generation") != capture.generation:
            mismatches.append("generation")
        if (doc_info.get("path"), doc_info.get("digest"), doc_info.get("size")) != (
            entry.path,
            entry.digest,
            entry.size,
        ):
            mismatches.append("document")
        if prov.get("schema_sha256") != _resolved_grammar_digest(catalog_policy, record):
            mismatches.append("schema_sha256")
        if clean_schema_ref is not None and prov.get("schema_fingerprint") != self._fingerprint(
            capture, clean_schema_ref
        ):
            mismatches.append("schema_fingerprint")
        if clean_ran and item.base_valid != clean_base_valid:
            mismatches.append("base_valid")
        if mismatches:
            raise ToolError(
                "stale_evidence",
                "Extended validation evidence does not match captured input and grammar",
                details={"mismatched": cast(JsonValue, sorted(mismatches))},
            )

    async def _run_trusted_items(
        self,
        items: tuple[Any, ...],
        capture: InputCapture,
        host_policy: Any,
        catalog: Any,
        manifests: tuple[FileRef, ...],
        deadline_seconds: int | None,
    ) -> list[Any]:
        from ..execution import ExtensionValidationRequest

        runner = self.trusted_execution
        if self._backend() != "trusted-local" or runner is None:
            raise ToolError(
                "execution_unavailable",
                "Trusted-local execution is required for extension validation",
                details={
                    "status": "unavailable",
                    "execution_backend": self._backend(),
                    "remediation": "Launch with --execution-backend trusted-local and --trust-extension grants.",
                },
            )
        async with self._validation_grant(catalog) as grant:
            wire_capture = capture_to_wire(capture).model_copy(
                update={"root": str(Path(capture.root).resolve())}
            )
            frame = ExtensionValidationRequest(
                request_id="execution",
                capture=wire_capture,
                limits=self.pool.limits,
                workspace_id=capture.workspace_id,
                generation=capture.generation,
                items=items,
                catalog_manifests=manifests,
                catalog_grant=grant,
                extension_grants=self._grant_specs(),
                host_extension_policy=ExtensionPolicyConfig.from_policy(host_policy),
            )
            raw = await runner.run_validation(frame, deadline=self._deadline(deadline_seconds))
        return parse_validation_reply(raw, len(items))

    async def _store_rule_report(
        self, item: Any
    ) -> tuple[ArtifactRef | None, dict[str, JsonValue] | None]:
        report = item.report
        assert report is not None
        if self.outputs is None or len(cast(list[JsonValue], report["issues"])) == 0:
            return None, None
        ref = await self.outputs.put_json(
            report,
            name="report.json",
            kind="report",
            metadata={"phase": "extension", "target": item.target},
        )
        model = _artifact_ref_model(ref)
        return model, cast(dict[str, JsonValue], model.model_dump(mode="json"))

    async def _store_base_report(
        self, base_report: dict[str, JsonValue] | None, base_valid: bool | None
    ) -> ArtifactRef | None:
        if self.outputs is None or base_valid is not False:
            return None
        assert base_report is not None
        ref = await self.outputs.put_json(base_report, name="report.json", kind="report")
        return _artifact_ref_model(ref)

    async def _validate_extended_document(
        self, request: ValidateDocumentRequest, capture: InputCapture
    ) -> ToolEnvelope:
        result_id = self._result_id(request, capture)
        offset, limit = self._position(request.page, result_id)
        host_policy = self._host_policy()
        explicit = narrow_extension_policy(host_policy, request)
        policy = explicit if explicit is not None else host_policy
        catalog = self._validation_catalog(capture, request.catalog_manifests)
        record = resolve_catalog_target(
            catalog, request.target, request.schema_ref, capture, noun="validation"
        )
        binding = self._record_binding(catalog, record, policy)
        xml_binding = binding in ("xsd", "rng")
        clean_schema_ref = self._clean_schema_ref_for(
            catalog, record, request.schema_ref, capture, binding
        )
        clean_ran = xml_binding and clean_schema_ref is not None
        base_report: dict[str, JsonValue] | None = None
        clean_base_valid: bool | None = None
        root_present: bool | None = None
        provenance = self._provenance(capture, clean_schema_ref, request.document.path)
        if clean_ran:
            clean_reply = await self.pool.run(
                ParseOperation(
                    request_id=secrets.token_hex(16),
                    capture=capture_to_wire(capture),
                    schema_ref=clean_schema_ref,
                    document=request.document,
                    issue_offset=0,
                    issue_limit=limit,
                    full_report=True,
                ),
                deadline=self._deadline(self.pool.limits.compile_query_seconds),
            )
            clean_env = self._envelope(
                clean_reply,
                provenance=provenance,
                result_id=result_id,
                offset=offset,
            )
            clean_data = cast(dict[str, JsonValue], clean_env.data)
            clean_base_valid = _valid_report(clean_data.get("report"))
            root_present = cast(bool | None, clean_data.get("root_present"))
            base_report = (
                cast(dict[str, JsonValue], clean_data["report"])
                if clean_base_valid is False
                else None
            )
            provenance = clean_env.provenance

        entry = next(item for item in capture.files if item.path == request.document.path)
        if policy.extension_validation == "off" and clean_ran:
            base_valid = cast(bool, clean_base_valid)
            item_result = _local_disabled_result(
                str(record.id),
                base_valid,
                base_report if base_valid is False else None,
                policy,
                self._claims(catalog, record, policy, binding),
                provenance,
                {"path": entry.path, "digest": entry.digest, "size": entry.size},
            )
        else:
            from ..execution import ExtensionValidationItem

            worker_schema_ref = clean_schema_ref if xml_binding else None
            ext_item = ExtensionValidationItem(
                document=request.document,
                target=str(record.id),
                schema_ref=worker_schema_ref,
                extension_policy=ExtensionPolicyConfig.from_policy(policy),
            )
            results = await self._run_trusted_items(
                (ext_item,),
                capture,
                host_policy,
                catalog,
                request.catalog_manifests,
                self.pool.limits.compile_query_seconds,
            )
            item_result = results[0]
            if item_result.fault is not None:
                raise ToolError(
                    item_result.fault.code,
                    item_result.fault.message,
                    retryable=item_result.fault.retryable,
                    details={**item_result.fault.details, "target": item_result.target},
                )
            self._verify_item_provenance(
                item_result,
                capture,
                record,
                catalog,
                self._catalog_resource_policy(capture, catalog),
                clean_schema_ref,
                clean_ran,
                clean_base_valid,
                entry,
            )
            if not clean_ran:
                base_report = item_result.base_report
                root_present = cast(bool | None, item_result.provenance.get("root_present"))

        base_valid = item_result.base_valid
        rule_report = item_result.report
        assert rule_report is not None
        all_issues = cast(list[JsonValue], rule_report["issues"])
        end = None if limit is None else offset + limit
        sliced = all_issues[offset:end]
        rule_model, rule_ref_dict = await self._store_rule_report(item_result)
        base_model = await self._store_base_report(base_report, base_valid)
        artifacts = [model for model in (base_model, rule_model) if model is not None]
        more = offset + len(sliced) < len(all_issues)
        page = PageResult(
            returned=len(sliced),
            next_cursor=self.tokens.encode_page(result_id, offset + len(sliced)) if more else None,
            truncated=more,
            total=len(all_issues),
        )
        extension = _extension_view(
            item_result, offset=offset, issues=sliced, report_ref=rule_ref_dict
        )
        provenance = {
            **provenance,
            "target": str(record.id),
            "execution_backend": self._backend(),
        }
        data = {
            "report": cast(JsonValue, base_report) if base_valid is False else None,
            "valid": base_valid,
            "base_valid": base_valid,
            "rules_valid": item_result.rules_valid,
            "effective_valid": item_result.effective_valid,
            "binding_available": root_present if xml_binding else True,
            "root_present": root_present,
            "target": str(record.id),
            "extension": cast(JsonValue, extension),
            "claims": cast(JsonValue, item_result.claims),
        }
        return ToolEnvelope(
            data=cast(JsonValue, data),
            provenance=provenance,
            page=page,
            artifacts=artifacts,
        )

    def _claims(
        self, catalog: Any, record: Any, policy: Any, binding: str
    ) -> list[dict[str, JsonValue]]:
        from pyxsd.operations_cli import _claims_for

        return cast(list[dict[str, JsonValue]], _claims_for(catalog, record, policy, binding))

    async def _validate_extended_documents(self, request: ValidateDocumentsRequest) -> ToolEnvelope:
        refs: list[FileRef | SchemaRef] = [*request.catalog_manifests]
        for item in request.documents:
            refs.append(item.document)
            if item.schema_ref is not None:
                refs.append(item.schema_ref)
        async with self.inputs.operation_capture(request.workspace_id, tuple(refs)) as capture:
            from ..execution import ExtensionValidationItem

            catalog = self._validation_catalog(capture, request.catalog_manifests)
            grammar_policy = self._catalog_resource_policy(capture, catalog)
            host_policy = self._host_policy()
            narrowed = narrow_extension_policy(host_policy, request)
            policy = narrowed if narrowed is not None else host_policy
            entries = {item.path: item for item in capture.files}

            plans: dict[int, tuple[str, str, SchemaRef | None]] = {}
            records: dict[int, Any] = {}
            pre_faults: dict[int, dict[str, JsonValue]] = {}
            for pos, item in enumerate(request.documents):
                try:
                    item_target = item.target if item.target is not None else request.target
                    if item_target is None and item.schema_ref is None:
                        raise ToolError(
                            "invalid_argument", "Extended batch item requires target or schema_ref"
                        )
                    record = resolve_catalog_target(
                        catalog, item_target, item.schema_ref, capture, noun="validation"
                    )
                    binding = self._record_binding(catalog, record, policy)
                    clean_schema_ref = self._clean_schema_ref_for(
                        catalog, record, item.schema_ref, capture, binding
                    )
                    records[pos] = record
                    plans[pos] = (str(record.id), binding, clean_schema_ref)
                except Exception as exc:
                    from .operations import _validation_fault

                    pre_faults[pos] = _validation_fault(exc, self.pool.limits.message_bytes)

            clean_positions = [pos for pos, plan in plans.items() if plan[2] is not None]
            clean_map: dict[int, dict[str, JsonValue]] = {}
            if clean_positions:
                clean_items = tuple(
                    BatchValidationItem(
                        document=request.documents[pos].document,
                        schema_ref=cast(SchemaRef, plans[pos][2]),
                    )
                    for pos in clean_positions
                )
                clean_reply = await self.pool.run(
                    BatchParseOperation(
                        request_id=secrets.token_hex(16),
                        capture=capture_to_wire(capture),
                        items=clean_items,
                    ),
                    deadline=self._deadline(self.pool.limits.batch_seconds),
                )
                clean_results = _batch_result_items(clean_reply)
                if len(clean_results) != len(clean_positions):
                    raise ToolError("ipc_protocol", "Batch returned an unexpected item count")
                clean_map = dict(zip(clean_positions, clean_results, strict=True))

            base_by_pos: dict[int, dict[str, JsonValue] | None] = {}
            clean_valid_by_pos: dict[int, bool] = {}
            for pos in clean_positions:
                clean_entry = clean_map[pos]
                if clean_entry.get("valid") is not None:
                    clean_valid_by_pos[pos] = cast(bool, clean_entry["valid"])
                    base_by_pos[pos] = cast(
                        dict[str, JsonValue] | None,
                        clean_entry.get("report"),
                    )

            # Only clean-successful 'off' items use local disabled results; clean
            # faulted items never run locally disabled or in trusted workers.
            local_disabled = {
                pos for pos in clean_valid_by_pos if policy.extension_validation == "off"
            }
            clean_faulted = {
                pos for pos, clean_entry in clean_map.items() if clean_entry.get("valid") is None
            }
            trusted_positions = [
                pos for pos in plans if pos not in local_disabled and pos not in clean_faulted
            ]
            trusted_map: dict[int, Any] = {}
            synthetic_map: dict[int, Any] = {}
            if trusted_positions:
                ext_items = tuple(
                    ExtensionValidationItem(
                        document=request.documents[pos].document,
                        target=plans[pos][0],
                        schema_ref=plans[pos][2],
                        extension_policy=ExtensionPolicyConfig.from_policy(policy),
                    )
                    for pos in trusted_positions
                )
                results = await self._run_trusted_items(
                    ext_items,
                    capture,
                    host_policy,
                    catalog,
                    request.catalog_manifests,
                    self.pool.limits.batch_seconds,
                )
                trusted_map = dict(zip(trusted_positions, results, strict=True))

            for pos in sorted(local_disabled):
                base_valid = clean_valid_by_pos[pos]
                record = records[pos]
                provenance = self._provenance(
                    capture, plans[pos][2], request.documents[pos].document.path
                )
                provenance["schema_sha256"] = _resolved_grammar_digest(grammar_policy, record)
                synthetic_map[pos] = _local_disabled_result(
                    plans[pos][0],
                    base_valid,
                    base_by_pos[pos] if base_valid is False else None,
                    policy,
                    self._claims(catalog, record, policy, plans[pos][1]),
                    provenance,
                    _entry_document_info(entries, request.documents[pos].document.path),
                )

            results_out: list[dict[str, JsonValue]] = []
            for pos, item in enumerate(request.documents):
                path = item.document.path
                if pos in pre_faults:
                    results_out.append(_fault_member(path, pre_faults[pos]))
                    continue
                clean_item = clean_map.get(pos)
                if clean_item is not None and clean_item.get("valid") is None:
                    results_out.append(
                        _fault_member(path, cast(dict[str, JsonValue], clean_item["fault"]))
                    )
                    continue
                item_result = synthetic_map[pos] if pos in local_disabled else trusted_map[pos]
                if item_result.fault is not None:
                    results_out.append(
                        _fault_member(
                            path,
                            cast(dict[str, JsonValue], item_result.fault.model_dump(mode="json")),
                        )
                    )
                    continue
                clean_ran = pos in clean_valid_by_pos
                clean_base_valid = clean_valid_by_pos[pos] if clean_ran else None
                base_report = (
                    base_by_pos.get(pos)
                    if clean_ran
                    else cast(dict[str, JsonValue] | None, item_result.base_report)
                )
                self._verify_item_provenance(
                    item_result,
                    capture,
                    records[pos],
                    catalog,
                    grammar_policy,
                    plans[pos][2] if clean_ran else None,
                    clean_ran,
                    clean_base_valid,
                    entries[path],
                )
                if clean_ran:
                    base_counts = cast(dict[str, JsonValue] | None, clean_map[pos].get("counts"))
                elif isinstance(item_result.base_report, dict):
                    base_counts = cast(dict[str, JsonValue], item_result.base_report["counts"])
                else:
                    base_counts = None
                results_out.append(
                    await self._extended_batch_member(
                        item_result,
                        item.document.path,
                        base_report,
                        plans[pos][2] if clean_ran else None,
                        capture,
                        base_counts,
                    )
                )

            summary = {
                "total": len(results_out),
                "valid": sum(1 for r in results_out if r["valid"] is True),
                "invalid": sum(1 for r in results_out if r["valid"] is False),
                "failed": sum(1 for r in results_out if r["fault"] is not None),
            }
            return ToolEnvelope(
                data={"results": cast(JsonValue, results_out), "summary": cast(JsonValue, summary)},
                provenance={
                    "workspace_id": capture.workspace_id,
                    "generation": capture.generation,
                },
            )

    async def _extended_batch_member(
        self,
        item_result: Any,
        path: str,
        base_report: dict[str, JsonValue] | None,
        clean_schema_ref: SchemaRef | None,
        capture: InputCapture,
        base_counts: dict[str, JsonValue] | None,
    ) -> dict[str, JsonValue]:
        base_valid = item_result.base_valid
        base_model = await self._store_base_report(base_report, base_valid)
        _rule_model, rule_ref_dict = await self._store_rule_report(item_result)
        report = item_result.report
        assert report is not None
        all_issues = cast(list[JsonValue], report["issues"])
        preview_limit = self.pool.limits.page_items or 20
        preview = all_issues[:preview_limit]
        extension = _extension_view(item_result, offset=0, issues=preview, report_ref=rule_ref_dict)
        provenance: dict[str, JsonValue] = {
            "generation": capture.generation,
            "schema_fingerprint": (
                self._fingerprint(capture, clean_schema_ref)
                if clean_schema_ref is not None
                else cast(str, item_result.provenance.get("schema_fingerprint"))
            ),
            "target": item_result.target,
        }
        return {
            "document": {"path": path},
            "valid": base_valid,
            "base_valid": base_valid,
            "rules_valid": item_result.rules_valid,
            "effective_valid": item_result.effective_valid,
            "counts": cast(JsonValue, base_counts),
            "report": (
                cast(dict[str, JsonValue], base_model.model_dump(mode="json"))
                if base_model is not None
                else None
            ),
            "fault": None,
            "provenance": cast(JsonValue, provenance),
            "extension": cast(JsonValue, extension),
            "detail_ref": cast(JsonValue, rule_ref_dict),
        }


def _entry_document_info(entries: dict[str, Any], path: str) -> dict[str, JsonValue]:
    entry = entries[path]
    return {"path": entry.path, "digest": entry.digest, "size": entry.size}


def _fault_member(path: str, fault: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {
        "document": {"path": path},
        "valid": None,
        "base_valid": None,
        "rules_valid": None,
        "effective_valid": None,
        "counts": None,
        "report": None,
        "fault": cast(JsonValue, fault),
        "provenance": None,
        "extension": None,
        "detail_ref": None,
    }


def _local_disabled_result(
    target: str,
    base_valid: bool | None,
    base_report: dict[str, JsonValue] | None,
    policy: Any,
    claims: list[dict[str, JsonValue]],
    provenance: dict[str, JsonValue],
    document_info: dict[str, JsonValue],
) -> Any:
    from pyxsd.operations_cli import _policy_dict
    from pyxsd.validation import ValidationReport

    from ..execution import ExtensionValidationItemResult

    provenance = {**provenance, "document": cast(JsonValue, document_info)}
    return ExtensionValidationItemResult(
        target=target,
        document=document_info,
        provenance=provenance,
        base_valid=base_valid,
        rules_valid=None,
        effective_valid=base_valid,
        status="disabled",
        complete=False,
        required_incomplete=False,
        policy=cast(dict[str, JsonValue], _policy_dict(policy)),
        claims=claims,
        base_report=base_report,
        report=cast(dict[str, JsonValue], ValidationReport().to_dict()),
    )
