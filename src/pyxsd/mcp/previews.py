"""Preview outputs retain exact candidate bytes and validate outside execution."""

import base64
import difflib
import hashlib
import json
import secrets
import tempfile
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast

import anyio

from pydantic import JsonValue, model_validator

from .audit import AuditLogger
from .cache import xslt_preview_cache_key
from .captures import CaptureFile, InputCapture
from .contracts import ArtifactRef, FileRef, Nonempty, SchemaRef, ToolEnvelope, WireModel
from .errors import ToolError
from .execution import TrustedLocalExecution
from .inputs import SessionInputs
from .output_store import OutputRef, OutputStore
from .redaction import redact_xslt_diagnostic
from .responses import render_result
from .safe_io import SafeDirectory, validate_paths
from .transforms import (
    PipelineTransformSpec,
    TransformSpec,
    TrustedTransformSpec,
    XsltTransformSpec,
    normalize_transform,
    resolve_sources,
)
from .worker_protocol import (
    Operation,
    ParseOperation,
    StructuralDiffOperation,
    XsltPreviewMessage,
    XsltPreviewOperation,
    XsltPreviewResult,
    XsltSerialization,
)
from .workers import WorkerPool, capture_to_wire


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


class PreviewTransformRequest(WireModel):
    workspace_id: Nonempty
    document: FileRef | None = None
    source_schema: SchemaRef | None = None
    target_schema: SchemaRef | None = None
    transform: TransformSpec

    @model_validator(mode="after")
    def require_trusted_inputs(self) -> "PreviewTransformRequest":
        if not isinstance(self.transform, XsltTransformSpec) and (
            self.document is None or self.source_schema is None
        ):
            raise ValueError("Python and pipeline transforms require document and source_schema")
        return self

    @property
    def effective_target_schema(self) -> SchemaRef | None:
        """Return the target validator; only trusted transforms default to the source."""
        if isinstance(self.transform, XsltTransformSpec):
            return self.target_schema
        return self.target_schema or self.source_schema


class PreviewCheckpoint(WireModel):
    candidate: ArtifactRef
    report: ArtifactRef
    valid: bool
    well_formed: bool


class PreviewRecord(WireModel):
    id: Nonempty
    workspace_id: Nonempty
    generation: int
    input_digest: str
    schema_digest: str
    code_digest: str
    candidate: ArtifactRef
    report: ArtifactRef
    diff: ArtifactRef
    structural_diff: ArtifactRef
    valid: bool
    well_formed: bool
    warnings: list[str]
    checkpoints: tuple[PreviewCheckpoint, ...] = ()


class XsltSecondaryArtifact(WireModel):
    uri: Nonempty
    artifact: ArtifactRef
    serialization: XsltSerialization


class XsltPreviewDetails(WireModel):
    principal_uri: str | None
    initial_template: str | None
    initial_mode: str | None
    serialization: XsltSerialization
    secondary: list[XsltSecondaryArtifact]
    messages: list[XsltPreviewMessage]


class XsltPreviewRecord(WireModel):
    id: Nonempty
    workspace_id: Nonempty
    generation: int
    candidate: ArtifactRef
    report: ArtifactRef
    diff: ArtifactRef | None
    structural_diff: ArtifactRef | None
    valid: bool | None
    well_formed: bool | None
    xslt: XsltPreviewDetails


_XSLT_MEDIA = {
    "xml": ("xml", "application/xml"),
    "xhtml": ("xhtml", "application/xhtml+xml"),
    "html": ("html", "text/html"),
    "json": ("json", "application/json"),
    "text": ("txt", "text/plain"),
    "adaptive": ("txt", "text/plain"),
}

_DIFF_TRUNCATED = b"\n[preview diff truncated]\n"


def _artifact_name(stem: str, serialization: XsltSerialization) -> str:
    extension, _ = _XSLT_MEDIA[serialization.method]
    return f"{stem}.{extension}"


def _secondary_name(index: int, serialization: XsltSerialization) -> str:
    return _artifact_name(f"secondary-{index}", serialization)


def _truncate_diff(content: bytes, limit: int | None) -> bytes:
    if limit is None or len(content) <= limit:
        return content
    if limit <= len(_DIFF_TRUNCATED):
        return _DIFF_TRUNCATED[:limit]
    return content[: limit - len(_DIFF_TRUNCATED)] + _DIFF_TRUNCATED


async def _delete_created(outputs: OutputStore, artifact_ids: list[str]) -> None:
    """Best-effort reverse rollback that survives cancellation."""
    with anyio.CancelScope(shield=True):
        for artifact_id in reversed(artifact_ids):
            with suppress(BaseException):
                await outputs.delete(artifact_id)


class _TrackedOutputs:
    """Record response-spill artifacts for the surrounding publication rollback."""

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
        # Shield only the store commit.  The returned reference is recorded
        # before the next checkpoint, so cancellation cannot orphan it.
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
    envelope: ToolEnvelope, outputs: OutputStore, created: list[str]
) -> ToolEnvelope:
    """Render the exact XSLT response inside its rollback scope."""
    tracked = cast(OutputStore, _TrackedOutputs(outputs, created))
    rendered = await render_result(envelope, tracked, spill=True)
    summary = ToolEnvelope.model_validate_json(
        json.dumps(rendered["structuredContent"], ensure_ascii=False, allow_nan=False)
    )
    # The tool adapter renders the returned summary once more.  Verify that the
    # exact summary, including any result-artifact path, is on the direct path.
    await render_result(summary, tracked, spill=False)
    return summary


class PreviewOperation(Operation):
    kind: Literal["preview"] = "preview"
    role: Literal["execution"] = "execution"
    document: FileRef
    source_schema: SchemaRef
    target_schema: SchemaRef
    transform: TrustedTransformSpec
    sources: dict[str, str]


class PreviewService:
    def __init__(
        self,
        inputs: SessionInputs,
        pool: WorkerPool,
        outputs: OutputStore,
        *,
        backend: str = "disabled",
        registry: dict[str, str] | None = None,
    ) -> None:
        self.inputs, self.pool, self.outputs = inputs, pool, outputs
        self.limits = inputs.limits
        self.backend = backend
        self.registry = dict(registry or {})
        self.audit = AuditLogger()
        self.staging = outputs.storage.scratch / "preview-staging"
        self.staging.mkdir(mode=0o700, exist_ok=True)
        self.execution = TrustedLocalExecution(self.staging, self.limits)

    async def preview(
        self, workspace_id: str, request: PreviewTransformRequest
    ) -> PreviewRecord | XsltPreviewRecord | ToolEnvelope:
        if isinstance(request.transform, XsltTransformSpec):
            return await self._preview_xslt(workspace_id, request, request.transform)
        if self.backend != "trusted-local":
            raise ToolError("execution_unavailable", "No supported execution backend configured")
        document, source_schema = request.document, request.source_schema
        target_schema = request.effective_target_schema
        assert document is not None and source_schema is not None and target_schema is not None
        spec = normalize_transform(request.transform, self.limits)
        sources = (
            resolve_sources(spec, self.registry, self.limits)
            if isinstance(spec, PipelineTransformSpec)
            else {}
        )
        preview_refs: tuple[FileRef | SchemaRef, ...] = tuple(
            ref
            for ref in (
                request.document,
                request.source_schema,
                request.target_schema,
            )
            if ref is not None
        )
        async with self.inputs.operation_capture(workspace_id, preview_refs) as capture:
            operation = PreviewOperation(
                request_id=secrets.token_hex(16),
                capture=capture_to_wire(capture),
                document=document,
                source_schema=source_schema,
                target_schema=target_schema,
                transform=spec,
                sources=sources,
            )
            return await self._execute(
                operation,
                capture,
                deadline=(
                    None
                    if self.limits.transform_seconds is None
                    else time.monotonic() + self.limits.transform_seconds
                ),
            )

    async def _preview_xslt(
        self, workspace_id: str, request: PreviewTransformRequest, spec: XsltTransformSpec
    ) -> ToolEnvelope:
        if request.document is None and request.source_schema is not None:
            raise ToolError("invalid_argument", "Source validation requires a document")
        refs = (
            spec.stylesheet,
            *spec.resources,
            *(
                ref
                for ref in (request.document, request.source_schema, request.target_schema)
                if ref is not None
            ),
        )
        paths = {
            file.path
            for ref in refs
            for file in (
                (ref.source, *ref.options.namespace_schemas.values())
                if isinstance(ref, SchemaRef)
                else (ref,)
            )
        }
        validate_paths(sorted(paths), self.limits)
        async with self.inputs.operation_capture(workspace_id, refs) as capture:
            if not paths.issubset(item.path for item in capture.files):
                raise ToolError("not_found", "Declared preview input not found")
            operation = XsltPreviewOperation(
                request_id=secrets.token_hex(16),
                capture=capture_to_wire(capture),
                document=request.document,
                source_schema=request.source_schema,
                target_schema=request.target_schema,
                transform=spec,
            )
            cache_key = xslt_preview_cache_key(operation, self.limits, workspace_id=workspace_id)
            started = time.monotonic()
            created: list[str] = []
            candidate_digest: str | None = None
            status = "error"
            try:
                reply = await self.pool.run(
                    operation,
                    deadline=(
                        None
                        if self.limits.transform_seconds is None
                        else time.monotonic() + self.limits.transform_seconds
                    ),
                )
                if reply.fault is not None:
                    raise ToolError(
                        reply.fault.code,
                        reply.fault.message,
                        retryable=reply.fault.retryable,
                        details=reply.fault.details,
                    )
                original = None
                if operation.document is not None:
                    original = self._originals(capture, {operation.document.path})[
                        operation.document.path
                    ]
                result = XsltPreviewResult.model_validate(reply.result)
                record = await self._record_xslt(operation, capture, result, original, created)
                envelope = ToolEnvelope(data=record.model_dump(mode="json"))
                summary = await _render_summary(envelope, self.outputs, created)
                candidate_digest = record.candidate.digest
                status = "ok"
                return summary
            except BaseException:
                await _delete_created(self.outputs, created)
                raise
            finally:
                self._audit_xslt(
                    cache_key,
                    started,
                    status,
                    capture,
                    candidate_digest=candidate_digest if status == "ok" else None,
                )

    def _audit_xslt(
        self,
        cache_key: str,
        started: float,
        status: str,
        capture: InputCapture,
        *,
        candidate_digest: str | None = None,
    ) -> None:
        """Emit bounded clean-worker metadata, never an input or host value."""
        self.audit.emit(
            operation="preview_xslt",
            status=status,
            duration=time.monotonic() - started,
            workspace_id=capture.workspace_id,
            generation=capture.generation,
            cache="bypass",
            cache_key=cache_key,
            candidate_digest=candidate_digest,
        )

    async def _record_xslt(
        self,
        operation: XsltPreviewOperation,
        capture: InputCapture,
        result: XsltPreviewResult,
        original: bytes | None,
        created: list[str],
    ) -> XsltPreviewRecord:
        diff_ref = structural_ref = None
        content = base64.b64decode(result.principal.data)
        if original is not None:
            diff_ref = await self._put_diff(
                original,
                content,
                limit=self.limits.result_bytes,
                redact=True,
                tracked=created,
            )
            structural_ref = await self._put_structural(
                result.structural_diff,
                limit=self.limits.result_bytes,
                ensure_ascii=False,
                tracked=created,
            )
        report_ref = await self._put_report(
            result.report,
            limit=self.limits.result_bytes,
            ensure_ascii=False,
            tracked=created,
        )
        candidate_ref = await self._put_xslt(
            content,
            result.principal.serialization,
            "candidate",
            "preview-candidate",
            tracked=created,
        )
        secondary: list[XsltSecondaryArtifact] = []
        for index, (uri, entry) in enumerate(
            sorted(result.secondary.items(), key=lambda item: item[0]), start=1
        ):
            artifact = await self._put_xslt(
                base64.b64decode(entry.data),
                entry.serialization,
                f"secondary-{index}",
                "preview-secondary",
                tracked=created,
            )
            secondary.append(
                XsltSecondaryArtifact(
                    uri=uri,
                    artifact=artifact,
                    serialization=entry.serialization,
                )
            )
        return XsltPreviewRecord(
            id=operation.request_id,
            workspace_id=capture.workspace_id,
            generation=capture.generation,
            candidate=candidate_ref,
            report=report_ref,
            diff=diff_ref,
            structural_diff=structural_ref,
            valid=result.valid,
            well_formed=result.well_formed,
            xslt=XsltPreviewDetails(
                principal_uri=operation.transform.output_uri,
                initial_template=operation.transform.initial_template,
                initial_mode=operation.transform.initial_mode,
                serialization=result.principal.serialization,
                secondary=secondary,
                messages=result.messages,
            ),
        )

    async def _put_xslt(
        self,
        content: bytes,
        serialization: XsltSerialization,
        stem: str,
        kind: str,
        *,
        tracked: list[str] | None = None,
    ) -> ArtifactRef:
        _, media = _XSLT_MEDIA[serialization.method]
        return await self._put(
            content,
            media,
            name=_artifact_name(stem, serialization),
            kind=kind,
            tracked=tracked,
        )

    async def _put(
        self,
        content: bytes,
        media: str,
        *,
        name: str,
        kind: str,
        limit: int | None = None,
        tracked: list[str] | None = None,
    ) -> ArtifactRef:
        if tracked is None:
            reference = await self.outputs.put_bytes(
                content, name=name, media_type=media, kind=kind, limit=limit
            )
        else:
            # Shield only the store commit; record the returned reference before
            # the next checkpoint so cancellation cannot orphan it.
            with anyio.CancelScope(shield=True):
                reference = await self.outputs.put_bytes(
                    content, name=name, media_type=media, kind=kind, limit=limit
                )
            tracked.append(reference.id)
            await anyio.lowlevel.checkpoint()
        return _artifact(reference)

    async def _execute(
        self, operation: PreviewOperation, capture: InputCapture, *, deadline: float | None
    ) -> PreviewRecord:
        # Preserve inputs before user code runs. Local execution has launching-user
        # privileges; it must not supply the schema bytes used for the final verdict.
        originals = self._originals(capture, {item.path for item in capture.files})
        original = originals[operation.document.path]
        with tempfile.TemporaryDirectory(prefix="preview-", dir=self.staging) as directory:
            root = Path(directory)
            self._materialize(root, originals)
            isolated = replace(capture, root=root)
            candidate = await self.execution.run(
                isolated,
                operation.source_schema,
                operation.document,
                operation.transform,
                registry=operation.sources,
                deadline=deadline,
            )
        valid, well_formed, report = await self._validate(
            operation, capture, originals, candidate.content, operation.target_schema, deadline
        )
        structural: JsonValue = (
            await self._compare(operation, capture, originals, candidate.content, deadline)
            if well_formed
            else {"available": False, "reason": "Candidate is not well-formed XML"}
        )
        checkpoints = []
        for index, content in enumerate(candidate.checkpoint_candidates):
            checkpoint_valid, checkpoint_formed, checkpoint_report = await self._validate(
                operation, capture, originals, content, operation.source_schema, deadline
            )
            checkpoints.append(
                PreviewCheckpoint(
                    candidate=await self._put(
                        content,
                        "application/xml",
                        name=f"checkpoint-{index}.xml",
                        kind="preview-checkpoint",
                    ),
                    report=await self._put(
                        json.dumps(checkpoint_report, separators=(",", ":")).encode(),
                        "application/json",
                        name=f"checkpoint-{index}-report.json",
                        kind="preview-checkpoint-report",
                    ),
                    valid=checkpoint_valid,
                    well_formed=checkpoint_formed,
                )
            )
        return await self._record(
            operation,
            capture,
            original,
            candidate.content,
            valid,
            well_formed,
            report,
            tuple(checkpoints),
            structural,
        )

    async def _compare(
        self,
        operation: PreviewOperation,
        capture: InputCapture,
        originals: dict[str, bytes],
        content: bytes,
        deadline: float | None,
    ) -> JsonValue:
        with tempfile.TemporaryDirectory(prefix="comparison-", dir=self.staging) as directory:
            root = Path(directory)
            self._materialize(root, originals)
            name = "candidate-" + secrets.token_hex(16) + ".xml"
            (root / name).write_bytes(content)
            comparison = replace(
                capture,
                root=root,
                files=(
                    *capture.files,
                    CaptureFile(name, hashlib.sha256(content).hexdigest(), len(content)),
                ),
            )
            reply = await self.pool.run(
                StructuralDiffOperation(
                    request_id=secrets.token_hex(16),
                    capture=capture_to_wire(comparison),
                    original=operation.document,
                    candidate=FileRef(path=name),
                    limit=self.limits.page_items,
                ),
                deadline=deadline,
            )
        if reply.status == "error":
            assert reply.fault is not None
            raise ToolError(reply.fault.code, reply.fault.message)
        return reply.result

    async def _validate(
        self,
        operation: PreviewOperation,
        capture: InputCapture,
        originals: dict[str, bytes],
        content: bytes,
        schema_ref: SchemaRef,
        deadline: float | None,
    ) -> tuple[bool, bool, JsonValue]:
        # Never reuse a directory the executed code could have changed. Build
        # the validation input only after termination, from retained bytes.
        with tempfile.TemporaryDirectory(prefix="validation-", dir=self.staging) as directory:
            root = Path(directory)
            self._materialize(root, originals)
            candidate_path = "candidate-" + secrets.token_hex(16) + ".xml"
            (root / candidate_path).write_bytes(content)
            digest = hashlib.sha256(content).hexdigest()
            validation_capture = replace(
                capture,
                root=root,
                files=(
                    *capture.files,
                    CaptureFile(candidate_path, digest, len(content)),
                ),
            )
            validation = await self.pool.run(
                ParseOperation(
                    request_id=secrets.token_hex(16),
                    capture=capture_to_wire(validation_capture),
                    schema_ref=schema_ref,
                    document=FileRef(path=candidate_path),
                    issue_limit=self.limits.page_items,
                ),
                deadline=deadline,
            )
        well_formed = validation.status == "ok"
        data = validation.result if isinstance(validation.result, dict) else {}
        report = data.get("report", {})
        valid = (
            well_formed
            and isinstance(report, dict)
            and isinstance(report.get("counts"), dict)
            and cast(dict, report["counts"]).get("error") == 0
        )
        if validation.status == "error":
            assert validation.fault is not None
            if validation.fault.code not in {"invalid_xml", "invalid_schema"}:
                raise ToolError(validation.fault.code, validation.fault.message)
            report = {"fault": validation.fault.model_dump(mode="json")}
        return bool(valid), well_formed, report

    async def _record(
        self,
        operation: PreviewOperation,
        capture: InputCapture,
        original: bytes,
        content: bytes,
        valid: bool,
        well_formed: bool,
        report: JsonValue,
        checkpoints: tuple[PreviewCheckpoint, ...],
        structural: JsonValue,
    ) -> PreviewRecord:
        candidate_ref = await self._put(
            content, "application/xml", name="candidate.xml", kind="preview-candidate"
        )
        report_ref = await self._put_report(report)
        diff_ref = await self._put_diff(original, content)
        structural_ref = await self._put_structural(structural)
        code = (
            operation.transform.source
            if hasattr(operation.transform, "source")
            else json.dumps(
                {
                    "recipe": operation.transform.model_dump(mode="json"),
                    "sources": operation.sources,
                },
                sort_keys=True,
            )
        )
        return PreviewRecord(
            id=operation.request_id,
            workspace_id=capture.workspace_id,
            generation=capture.generation,
            input_digest=hashlib.sha256(original).hexdigest(),
            schema_digest=hashlib.sha256(
                json.dumps(
                    {
                        "files": [(item.path, item.digest) for item in capture.files],
                        "schema": operation.target_schema.model_dump(mode="json"),
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest(),
            code_digest=hashlib.sha256(code.encode()).hexdigest(),
            candidate=candidate_ref,
            report=report_ref,
            diff=diff_ref,
            structural_diff=structural_ref,
            checkpoints=checkpoints,
            valid=bool(valid),
            well_formed=well_formed,
            warnings=[
                "Serialization may alter prefixes, layout, mixed-content presentation and comments; the byte diff includes serialization-only changes."
            ],
        )

    def _originals(self, capture: InputCapture, paths: set[str]) -> dict[str, bytes]:
        originals = {}
        with SafeDirectory(capture.root) as source:
            for item in capture.files:
                if item.path in paths:
                    data = source.read(item.path, max_bytes=self.limits.xml_file_bytes)
                    if data.digest != item.digest:
                        raise ToolError("source_changed", "Preview input differs from its manifest")
                    originals[item.path] = data.content
        return originals

    async def _put_report(
        self,
        report: JsonValue,
        *,
        limit: int | None = None,
        ensure_ascii: bool = True,
        tracked: list[str] | None = None,
    ) -> ArtifactRef:
        return await self._put(
            json.dumps(report, separators=(",", ":"), ensure_ascii=ensure_ascii).encode(),
            "application/json",
            name="report.json",
            kind="preview-report",
            limit=limit,
            tracked=tracked,
        )

    async def _put_diff(
        self,
        original: bytes,
        candidate: bytes,
        *,
        limit: int | None = None,
        redact: bool = False,
        tracked: list[str] | None = None,
    ) -> ArtifactRef:
        diff = "".join(
            difflib.unified_diff(
                original.decode("utf-8", errors="replace").splitlines(keepends=True),
                candidate.decode("utf-8", errors="replace").splitlines(keepends=True),
                fromfile="original",
                tofile="candidate",
            )
        )
        if redact:
            diff = redact_xslt_diagnostic(diff)
        return await self._put(
            _truncate_diff(diff.encode(), limit),
            "text/x-diff",
            name="candidate.diff",
            kind="preview-diff",
            limit=limit,
            tracked=tracked,
        )

    async def _put_structural(
        self,
        structural: JsonValue,
        *,
        limit: int | None = None,
        ensure_ascii: bool = True,
        tracked: list[str] | None = None,
    ) -> ArtifactRef:
        return await self._put(
            json.dumps(structural, separators=(",", ":"), ensure_ascii=ensure_ascii).encode(),
            "application/json",
            name="structural.json",
            kind="preview-structural",
            limit=limit,
            tracked=tracked,
        )

    @staticmethod
    def _materialize(root: Path, files: dict[str, bytes]) -> None:
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
