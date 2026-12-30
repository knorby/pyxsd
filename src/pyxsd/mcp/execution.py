"""Disposable trusted-local execution; not an operating-system sandbox."""

import hashlib
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import anyio

from pydantic import Field, JsonValue, ValidationError, model_validator

from .captures import InputCapture
from .config import Limits, validate_provider_env_entry
from .contracts import (
    ExtensionGrantSpec,
    ExtensionPolicyConfig,
    FileRef,
    Nonempty,
    SchemaRef,
    ToolFault,
    WireModel,
)
from .errors import ToolError
from .pipeline_contracts import (
    CatalogOverrides,
    CatalogRefId,
    OutputName,
    PipelineConfig,
    PipelineOutputRef,
    RouteId,
    TransformCatalogId,
    validate_document_path,
    validate_output_directory,
    validate_output_name,
)
from .transforms import (
    PipelineTransformSpec,
    PythonTransformSpec,
    TrustedTransformSpec,
    normalize_transform,
    resolve_sources,
)
from .worker_protocol import (
    CaptureMessage,
    CatalogCacheGrant,
    WorkerReply,
    decode_frame,
    encode_frame,
)
from .workers import WORKER_BOOTSTRAP, capture_to_wire


class ExecutionRequest(WireModel):
    kind: Literal["trusted-transform"] = "trusted-transform"
    request_id: str
    capture: CaptureMessage
    schema_ref: SchemaRef
    document: FileRef
    transform: TrustedTransformSpec
    sources: dict[str, str]
    output_directory: str
    limits: Limits


class ProviderEnvironmentSlice(WireModel):
    """One operator-selected environment slice for a trusted installed provider."""

    provider_id: Annotated[
        str,
        Field(
            pattern=(
                r"^catalog:[A-Za-z0-9][A-Za-z0-9._-]*/provider/"
                r"[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9._-]*$"
            ),
            max_length=256,
        ),
    ]
    distribution: Nonempty
    entry_point: Nonempty
    environment: dict[str, str] = Field(default_factory=dict, repr=False)

    @model_validator(mode="after")
    def validate_environment_names(self) -> "ProviderEnvironmentSlice":
        for env_name in self.environment:
            validate_provider_env_entry(self.provider_id, env_name)
        return self


class PipelineExecutionRequest(WireModel):
    """One trusted pipeline run rebuilt from canonical captured inputs.

    Carries no Python source, command line, or caller-chosen host
    destination: outputs are logical names written only inside the
    coordinator-created scoped ``output_directory``, and exactly one of
    ``route_id`` or the ordered ``transform_ids`` chain selects the run.
    """

    kind: Literal["processing-pipeline"] = "processing-pipeline"
    request_id: str
    capture: CaptureMessage
    config: PipelineConfig
    route_id: RouteId | None = None
    transform_ids: Annotated[tuple[TransformCatalogId, ...], Field(max_length=32)] = ()
    outputs: Annotated[tuple[OutputName, ...], Field(min_length=1, max_length=8)]
    output_directory: Annotated[Nonempty, Field(max_length=2048)]
    limits: Limits
    catalog_grant: CatalogCacheGrant | None = None
    provider_environment: Annotated[tuple[ProviderEnvironmentSlice, ...], Field(max_length=64)] = ()

    @model_validator(mode="after")
    def run_shape(self) -> "PipelineExecutionRequest":
        if len(set(self.transform_ids)) != len(self.transform_ids):
            raise ValueError("transform_ids must not repeat a transform")
        if len(set(self.outputs)) != len(self.outputs):
            raise ValueError("outputs must not repeat a name")
        if len({item.provider_id for item in self.provider_environment}) != len(
            self.provider_environment
        ):
            raise ValueError("provider_environment must not repeat a provider")
        validate_output_directory(self.output_directory)
        if (self.route_id is not None) == bool(self.transform_ids):
            raise ValueError("pipeline run requires exactly one of route_id or transform_ids")
        if self.route_id is not None and self.config.target_format is None:
            raise ValueError("pipeline run by route requires a target format")
        return self


class ExtensionOperationRequest(WireModel):
    """One validated trusted-local operation description or invocation frame.

    The frame carries canonical captured inputs, catalog policy selection and
    launch-owned grant identities only. It never carries Python source,
    arbitrary environment variables, caller filesystem paths as imports, or
    live factory objects. The execution process rebuilds the catalog, grants
    and document binding from these canonical values before invoking T15.
    """

    kind: Literal["extension-operation"] = "extension-operation"
    request_id: str
    capture: CaptureMessage
    limits: Limits
    action: Literal["describe", "call"]
    target: CatalogRefId
    document: FileRef
    catalog_manifests: Annotated[tuple[FileRef, ...], Field(max_length=32)] = ()
    catalog_overrides: CatalogOverrides = ()
    catalog_grant: CatalogCacheGrant | None = None
    extension_grants: Annotated[tuple[ExtensionGrantSpec, ...], Field(max_length=64)] = ()
    extension_policy: ExtensionPolicyConfig | None = None
    host_extension_policy: ExtensionPolicyConfig | None = None
    select: Annotated[Nonempty, Field(max_length=4096)] | None = None
    pointers: Annotated[tuple[str, ...], Field(max_length=1024)] = ()
    operation_id: Nonempty | None = None
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    many: bool = False

    @model_validator(mode="after")
    def operation_shape(self) -> "ExtensionOperationRequest":
        validate_document_path(self.document.path)
        for ref in self.catalog_manifests:
            validate_document_path(ref.path)
        if len({item.collection for item in self.extension_grants}) != len(self.extension_grants):
            raise ValueError("extension_grants must not repeat a collection")
        if self.select is not None and self.pointers:
            raise ValueError("select and pointers are mutually exclusive")
        if self.action == "describe":
            if self.operation_id is not None or self.arguments or self.many:
                raise ValueError("describe accepts no operation_id, arguments, or many")
        else:
            if self.operation_id is None:
                raise ValueError("call requires operation_id")
            if self.select is None and not self.pointers:
                raise ValueError("call requires select or at least one pointer")
        return self


class ExtensionValidationItem(WireModel):
    """One resolved catalog target and captured input in a validation frame."""

    document: FileRef
    target: CatalogRefId
    schema_ref: SchemaRef | None = None
    extension_policy: ExtensionPolicyConfig

    @model_validator(mode="after")
    def item_paths(self) -> "ExtensionValidationItem":
        validate_document_path(self.document.path)
        if self.schema_ref is not None:
            validate_document_path(self.schema_ref.source.path)
            for ref in self.schema_ref.options.namespace_schemas.values():
                validate_document_path(ref.path)
        return self


class ExtensionValidationRequest(WireModel):
    """Trusted-local additive validation frame over one immutable capture.

    Carries only capture identity, resolved catalog target IDs, verified policy
    data and launch grant identities. It never carries Python code, factory
    objects or caller environment.
    """

    kind: Literal["extension-validation"] = "extension-validation"
    request_id: str
    capture: CaptureMessage
    limits: Limits
    workspace_id: Nonempty
    generation: Annotated[int, Field(ge=0)]
    items: Annotated[tuple[ExtensionValidationItem, ...], Field(min_length=1, max_length=1024)]
    catalog_manifests: Annotated[tuple[FileRef, ...], Field(max_length=32)] = ()
    catalog_overrides: CatalogOverrides = ()
    catalog_grant: CatalogCacheGrant | None = None
    extension_grants: Annotated[tuple[ExtensionGrantSpec, ...], Field(max_length=64)] = ()
    host_extension_policy: ExtensionPolicyConfig | None = None

    @model_validator(mode="after")
    def frame_shape(self) -> "ExtensionValidationRequest":
        for ref in self.catalog_manifests:
            validate_document_path(ref.path)
        if len({item.collection for item in self.extension_grants}) != len(self.extension_grants):
            raise ValueError("extension_grants must not repeat a collection")
        return self


class ExtensionValidationItemResult(WireModel):
    """One per-target trusted validation outcome or typed fault."""

    target: Nonempty
    document: dict[str, JsonValue]
    provenance: dict[str, JsonValue] = Field(default_factory=dict)
    base_valid: bool | None = None
    rules_valid: bool | None = None
    effective_valid: bool | None = None
    status: Literal["disabled", "complete", "incomplete", "stale"] | None = None
    complete: bool = False
    required_incomplete: bool = False
    violation_count: Annotated[int, Field(ge=0)] = 0
    matched_count: Annotated[int, Field(ge=0)] = 0
    evaluated_count: Annotated[int, Field(ge=0)] = 0
    policy: dict[str, JsonValue] = Field(default_factory=dict)
    claims: list[dict[str, JsonValue]] = Field(default_factory=list)
    base_report: dict[str, JsonValue] | None = None
    report: dict[str, JsonValue] | None = None
    fault: ToolFault | None = None

    @model_validator(mode="after")
    def result_shape(self) -> "ExtensionValidationItemResult":
        if self.fault is None:
            if self.status is None or self.report is None:
                raise ValueError("completed item validation needs status and rule report")
        elif (
            self.report is not None
            or self.base_report is not None
            or self.base_valid is not None
            or self.rules_valid is not None
            or self.effective_valid is not None
            or self.status is not None
        ):
            raise ValueError("faulted item validation carries only fault and identity")
        return self


class ExtensionValidationResult(WireModel):
    """Trusted validation reply preserving request item order."""

    items: Annotated[tuple[ExtensionValidationItemResult, ...], Field(strict=False)]


class OperationFailureMessage(WireModel):
    code: Nonempty
    message: str


class OperationItemMessage(WireModel):
    location: dict[str, JsonValue]
    revision: Nonempty
    value: JsonValue = None
    error: OperationFailureMessage | None = None

    @model_validator(mode="after")
    def outcome_shape(self) -> "OperationItemMessage":
        if self.error is not None and self.value is not None:
            raise ValueError("an operation item cannot have both a value and an error")
        return self


class OperationBatchMessage(WireModel):
    operation_id: Nonempty
    items: Annotated[tuple[OperationItemMessage, ...], Field(strict=False)] = ()
    total: Annotated[int, Field(ge=0)]
    complete: bool

    @model_validator(mode="after")
    def total_matches_items(self) -> "OperationBatchMessage":
        if len(self.items) != self.total:
            raise ValueError("operation batch total must equal its full item count")
        return self


class OperationDescriptionMessage(WireModel):
    target: Nonempty
    policy: dict[str, JsonValue]
    operations: list[dict[str, JsonValue]] = Field(default_factory=list)
    rules: list[dict[str, JsonValue]] = Field(default_factory=list)
    members: list[dict[str, JsonValue]] = Field(default_factory=list)
    prerequisites: list[str] = Field(default_factory=list)
    claims: list[dict[str, JsonValue]] = Field(default_factory=list)


class OperationExecutionResult(WireModel):
    action: Literal["describe", "call"]
    description: OperationDescriptionMessage | None = None
    batch: OperationBatchMessage | None = None

    @model_validator(mode="after")
    def result_shape(self) -> "OperationExecutionResult":
        if self.action == "describe":
            if self.description is None or self.batch is not None:
                raise ValueError("a describe result requires only description")
        elif self.batch is None or self.description is not None:
            raise ValueError("a call result requires only batch")
        return self


@dataclass(frozen=True)
class CapturedCandidate:
    content: bytes
    digest: str
    checkpoints: JsonValue
    process_returncode: int
    checkpoint_candidates: tuple[bytes, ...] = ()


@dataclass(frozen=True)
class CapturedPipelineOutput:
    ref: PipelineOutputRef
    content: bytes


@dataclass(frozen=True)
class PipelineRunCapture:
    result: dict[str, JsonValue]
    outputs: tuple[CapturedPipelineOutput, ...] = ()


def capture_candidate(
    directory_fd: int, limit: int | None, *, name: str = "candidate.xml"
) -> bytes:
    """Read one private regular inode after execution has stopped."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except OSError as exc:
        raise ToolError("unsafe_candidate", "Candidate is missing or unsafe") from exc
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ToolError("unsafe_candidate", "Candidate must be a private regular file")
        if limit is not None and metadata.st_size > limit:
            raise ToolError("output_limit", "Candidate exceeds its output budget")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read() if limit is None else stream.read(limit + 1)
        if limit is not None and len(content) > limit:
            raise ToolError("output_limit", "Candidate exceeds its output budget")
        return content
    finally:
        os.close(fd)


def _output_changed(name: str) -> ToolError:
    return ToolError(
        "source_changed",
        "Pipeline output changed after execution",
        retryable=True,
        details={"name": name},
    )


def capture_pipeline_output(
    directory_fd: int, ref: PipelineOutputRef, *, limit: int | None
) -> bytes:
    """Read one scoped output after execution, verifying its private inode.

    The reference name must be one flat segment, the opened inode must be a
    single-link regular file whose size matches the worker-reported
    metadata, and the bytes read must match the reported size and digest.
    """
    try:
        validate_output_name(ref.name)
    except ValueError as exc:
        raise _output_changed(ref.name) from exc
    if limit is not None and ref.size > limit:
        raise ToolError(
            "quota_exceeded",
            "Pipeline output exceeds the output byte budget",
            details={"name": ref.name, "configured": limit, "observed": ref.size},
        )
    try:
        fd = os.open(ref.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except OSError as exc:
        raise _output_changed(ref.name) from exc
    try:
        try:
            metadata = os.fstat(fd)
        except OSError as exc:
            raise _output_changed(ref.name) from exc
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size != ref.size
        ):
            raise _output_changed(ref.name)
        chunks: list[bytes] = []
        remaining = ref.size + 1
        try:
            with os.fdopen(fd, "rb", closefd=False) as stream:
                while remaining > 0:
                    chunk = stream.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
        except OSError as exc:
            raise _output_changed(ref.name) from exc
        data = b"".join(chunks)
        if len(data) != ref.size or hashlib.sha256(data).hexdigest() != ref.digest:
            raise _output_changed(ref.name)
        return data
    finally:
        os.close(fd)


class TrustedLocalExecution:
    """Explicit local-only code execution with launching-user privileges.

    Never choose this backend as an isolated-runtime fallback. The caller owns
    authorization and must refuse it on HTTP before invoking this class.
    """

    def __init__(self, root: Path, limits: Limits) -> None:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root, self.limits = root, limits

    async def _spawn(
        self, frame: bytes, *, deadline: float | None, cwd: str
    ) -> tuple[bytes, int | None]:
        """Run one execution frame to completion; return stdout and return code."""
        environment = {"PATH": os.defpath, "PYTHONIOENCODING": "utf-8", "LC_ALL": "C"}
        for name in (
            "COVERAGE_PROCESS_CONFIG",
            "COVERAGE_RUN",
            "DYLD_FALLBACK_LIBRARY_PATH",
            "PATH",
        ):
            if name in os.environ:
                environment[name] = os.environ[name]
        if sys.platform == "darwin" and "DYLD_FALLBACK_LIBRARY_PATH" not in environment:
            # uvx launch removes the dyld fallback path before the server
            # starts, but native renderer libraries on darwin are found
            # through the standard Homebrew prefixes. Name them directly
            # (as the prepared-runner environment already does) so trusted
            # provider code can load them; an operator value always wins.
            environment["DYLD_FALLBACK_LIBRARY_PATH"] = "/opt/homebrew/lib:/usr/local/lib"
        bootstrap = WORKER_BOOTSTRAP.replace("pyxsd.mcp.worker_main", "pyxsd.mcp.execution_main")
        process = await anyio.open_process(
            (
                sys.executable,
                "-I",
                "-u",
                "-c",
                bootstrap,
                "--request-bytes",
                "unlimited"
                if self.limits.request_bytes is None
                else str(self.limits.request_bytes),
            ),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=environment,
            cwd=cwd,
            start_new_session=True,
        )
        output = bytearray()
        try:
            timeout = (
                nullcontext()
                if deadline is None
                else anyio.fail_after(max(0, deadline - time.monotonic()))
            )
            with timeout:
                assert process.stdin is not None and process.stdout is not None
                await process.stdin.send(frame)
                await process.stdin.aclose()
                while True:
                    try:
                        chunk = await process.stdout.receive(
                            self.limits.io_chunk_bytes or 65536
                            if self.limits.request_bytes is None
                            else min(
                                self.limits.io_chunk_bytes or 65536,
                                self.limits.request_bytes + 1 - len(output),
                            )
                        )
                    except anyio.EndOfStream:
                        break
                    output.extend(chunk)
                    if (
                        self.limits.request_bytes is not None
                        and len(output) > self.limits.request_bytes
                    ):
                        raise ToolError("ipc_limit", "Execution stdout exceeds its budget")
                await process.wait()
        except TimeoutError as exc:
            raise ToolError("deadline_exceeded", "Transform exceeded its deadline") from exc
        finally:
            with anyio.CancelScope(shield=True):
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.aclose()
        return bytes(output), process.returncode

    async def run_operation(
        self,
        request: ExtensionOperationRequest,
        *,
        deadline: float | None,
    ) -> dict[str, JsonValue]:
        """Run one validated operation frame in a disposable trusted process."""
        wire = request.model_copy(
            update={
                "capture": request.capture.model_copy(
                    update={"root": str(Path(request.capture.root).resolve())}
                )
            }
        )
        with tempfile.TemporaryDirectory(prefix="operation-execution-", dir=self.root) as directory:
            frame = encode_frame(wire, max_bytes=self.limits.request_bytes)
            output, returncode = await self._spawn(frame, deadline=deadline, cwd=directory)
            reply = self._decode_reply(output)
            if reply is None or returncode != 0:
                raise ToolError("ipc_protocol", "Execution ended without a complete result")
            if not isinstance(reply.result, dict):
                raise ToolError("ipc_protocol", "Execution returned malformed operation data")
            try:
                result = OperationExecutionResult.model_validate(reply.result)
            except ValidationError as exc:
                raise ToolError(
                    "ipc_protocol", "Execution returned malformed operation data"
                ) from exc
            return result.model_dump(mode="json")

    async def run_validation(
        self,
        request: ExtensionValidationRequest,
        *,
        deadline: float | None,
    ) -> dict[str, JsonValue]:
        """Run one validated extension validation frame in a trusted process.

        :raises ToolError: When the process fails, returns a fault or replies
            with malformed or protocol-inconsistent validation data.
        """
        wire = request.model_copy(
            update={
                "capture": request.capture.model_copy(
                    update={"root": str(Path(request.capture.root).resolve())}
                )
            }
        )
        with tempfile.TemporaryDirectory(
            prefix="validation-execution-", dir=self.root
        ) as directory:
            frame = encode_frame(wire, max_bytes=self.limits.request_bytes)
            output, returncode = await self._spawn(frame, deadline=deadline, cwd=directory)
            reply = self._decode_reply(output)
            if reply is None or returncode != 0:
                raise ToolError(
                    "ipc_protocol", "Execution ended without a complete validation result"
                )
            if not isinstance(reply.result, dict):
                raise ToolError("ipc_protocol", "Execution returned malformed validation data")
            try:
                result = ExtensionValidationResult.model_validate(reply.result)
            except ValidationError as exc:
                raise ToolError(
                    "ipc_protocol", "Execution returned malformed validation data"
                ) from exc
            return result.model_dump(mode="json")

    def _decode_reply(self, output: bytes) -> WorkerReply | None:
        if not output:
            return None
        reply = decode_frame(
            output,
            WorkerReply,
            max_bytes=self.limits.request_bytes,
            expected={"request_id": "execution", "role": "execution"},
        )
        if reply.status == "error":
            assert reply.fault is not None
            raise ToolError(
                reply.fault.code,
                reply.fault.message,
                retryable=reply.fault.retryable,
                details=reply.fault.details,
            )
        return reply

    async def run(
        self,
        capture: InputCapture,
        schema_ref: SchemaRef,
        document: FileRef,
        transform: PythonTransformSpec | PipelineTransformSpec,
        *,
        registry: dict[str, str],
        deadline: float | None,
    ) -> CapturedCandidate:
        transform = normalize_transform(transform, self.limits)
        sources = (
            resolve_sources(transform, registry, self.limits)
            if isinstance(transform, PipelineTransformSpec)
            else {}
        )
        with tempfile.TemporaryDirectory(prefix="execution-", dir=self.root) as directory:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                request = ExecutionRequest(
                    request_id="execution",
                    capture=capture_to_wire(capture),
                    schema_ref=schema_ref,
                    document=document,
                    transform=transform,
                    sources=sources,
                    output_directory=directory,
                    limits=self.limits,
                )
                frame = encode_frame(request, max_bytes=self.limits.request_bytes)
                output, returncode = await self._spawn(frame, deadline=deadline, cwd=directory)
                reply = self._decode_reply(output)
                content = capture_candidate(directory_fd, self.limits.output_bytes)
                if reply is None or returncode != 0:
                    raise ToolError("ipc_protocol", "Execution ended without a complete result")
                checkpoints = []
                remaining = (
                    None
                    if self.limits.output_bytes is None
                    else self.limits.output_bytes - len(content)
                )
                if isinstance(transform, PipelineTransformSpec):
                    for index, step in enumerate(transform.steps):
                        if step.checkpoint:
                            retained = capture_candidate(
                                directory_fd, remaining, name=f"checkpoint-{index}.xml"
                            )
                            if remaining is not None:
                                remaining -= len(retained)
                            checkpoints.append(retained)
                assert returncode is not None
                return CapturedCandidate(
                    content,
                    hashlib.sha256(content).hexdigest(),
                    reply.result,
                    returncode,
                    tuple(checkpoints),
                )
            finally:
                os.close(directory_fd)

    async def run_pipeline(
        self,
        capture: InputCapture,
        config: PipelineConfig,
        *,
        route_id: RouteId | None = None,
        transform_ids: tuple[TransformCatalogId, ...] = (),
        outputs: tuple[OutputName, ...],
        deadline: float | None,
        catalog_grant: CatalogCacheGrant | None = None,
        provider_environment: tuple[ProviderEnvironmentSlice, ...] = (),
    ) -> PipelineRunCapture:
        """Run one selected route or exact transform chain in a scoped worker.

        Output destinations are preflighted before any process starts: each
        name must be one flat segment. The worker returns only result data
        and output metadata; the coordinator captures each private regular
        output file and verifies its size and digest before returning bytes.
        """
        for name in outputs:
            try:
                validate_output_name(name)
            except ValueError as exc:
                raise ToolError(
                    "invalid_argument",
                    "pipeline output name is not a flat scoped name",
                    details={"name": name},
                ) from exc
        wire = capture_to_wire(capture).model_copy(
            update={"root": str(Path(capture.root).resolve())}
        )
        with tempfile.TemporaryDirectory(prefix="pipeline-execution-", dir=self.root) as directory:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                request = PipelineExecutionRequest(
                    request_id="execution",
                    capture=wire,
                    config=config,
                    route_id=route_id,
                    transform_ids=transform_ids,
                    outputs=outputs,
                    output_directory=directory,
                    limits=self.limits,
                    catalog_grant=catalog_grant,
                    provider_environment=tuple(provider_environment),
                )
                frame = encode_frame(request, max_bytes=self.limits.request_bytes)
                output, returncode = await self._spawn(frame, deadline=deadline, cwd=directory)
                reply = self._decode_reply(output)
                if reply is None or returncode != 0:
                    raise ToolError("ipc_protocol", "Execution ended without a complete result")
                result = reply.result
                if not isinstance(result, dict):
                    raise ToolError("ipc_protocol", "Execution returned malformed pipeline data")
                result_data = result.get("result")
                outputs_raw = result.get("outputs")
                if not isinstance(result_data, dict) or not isinstance(outputs_raw, list):
                    raise ToolError("ipc_protocol", "Execution returned malformed pipeline data")
                try:
                    refs = [PipelineOutputRef.model_validate(item) for item in outputs_raw]
                except ValidationError as exc:
                    raise ToolError(
                        "ipc_protocol", "Execution returned malformed pipeline output metadata"
                    ) from exc
                expected = [] if result_data.get("validity") == "invalid" else list(outputs)
                if [ref.name for ref in refs] != expected:
                    raise ToolError("ipc_protocol", "Execution returned unexpected output names")
                captured = tuple(
                    CapturedPipelineOutput(
                        ref,
                        capture_pipeline_output(directory_fd, ref, limit=self.limits.output_bytes),
                    )
                    for ref in refs
                )
                return PipelineRunCapture(result_data, captured)
            finally:
                os.close(directory_fd)
