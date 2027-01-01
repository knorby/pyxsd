"""Bounded, role-validated JSON messages used across worker process boundaries.

This codec is not authentication or a sandbox. The coordinator chooses models
and identity bindings; neither is accepted from a tool argument or worker reply.
"""

import json
import warnings
from typing import Annotated, Literal, NoReturn, TypeVar

from pydantic import Field, JsonValue, TypeAdapter, model_validator

from .config import Limits
from .contracts import (
    BatchValidationItem,
    FileRef,
    Nonempty,
    OccurrenceLocation,
    SchemaRef,
    ToolFault,
    WireModel,
)
from .errors import ToolError
from .pipeline_contracts import (
    OutputName,
    PipelineConfig,
    RouteId,
    TransformCatalogId,
    validate_output_directory,
)
from .transforms import XsltTransformSpec

T = TypeVar("T", bound=WireModel)


class CaptureFileMessage(WireModel):
    path: Nonempty
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    size: Annotated[int, Field(ge=0)]


class CaptureMessage(WireModel):
    """Internal temporary input identity; never exposed as durable metadata."""

    root: Nonempty
    files: tuple[CaptureFileMessage, ...]


class CatalogCacheOrigin(WireModel):
    """Authorized retrieval origin chain for one staged verified object."""

    chain: Annotated[
        tuple[Annotated[Nonempty, Field(max_length=2048)], ...],
        Field(min_length=1, max_length=16),
    ]
    source_id: Annotated[Nonempty, Field(max_length=2048)] | None = None


class CatalogCacheEntry(WireModel):
    """One verified catalog source object admitted to operation staging."""

    record_id: Annotated[
        str,
        Field(
            pattern=(
                r"^catalog:[A-Za-z0-9][A-Za-z0-9._-]*/resource/"
                r"[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9._-]*$"
            ),
            max_length=256,
        ),
    ]
    source_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    origins: Annotated[tuple[CatalogCacheOrigin, ...], Field(min_length=1, max_length=32)]
    staged: Annotated[Nonempty, Field(max_length=256)]

    @model_validator(mode="after")
    def staged_reference(self) -> "CatalogCacheEntry":
        if self.staged != f"objects/sha256/{self.source_digest}":
            raise ValueError("staged catalog cache reference must name its source digest")
        return self


class CatalogCacheGrant(WireModel):
    """Operation-scoped verified cache bytes staged outside the live cache."""

    root: Annotated[Nonempty, Field(max_length=2048)]
    entries: Annotated[tuple[CatalogCacheEntry, ...], Field(max_length=1024)] = ()


class WorkerConfig(WireModel):
    request_id: Literal["bootstrap"] = "bootstrap"
    role: Literal["clean", "execution"]
    limits: Limits
    processor_version: Nonempty


class Operation(WireModel):
    request_id: Nonempty
    role: Literal["clean", "execution"] = "clean"
    capture: CaptureMessage


class XsltPreviewOperation(Operation):
    kind: Literal["xslt-preview"] = "xslt-preview"
    role: Literal["clean"] = "clean"
    document: FileRef | None = None
    source_schema: SchemaRef | None = None
    target_schema: SchemaRef | None = None
    transform: XsltTransformSpec


class PipelineOperation(Operation):
    """One clean pipeline action rebuilt from canonical captured inputs.

    ``run`` carries exactly one execution choice: the ``route_id`` returned
    by a prior ``routes`` action under identical canonical settings, or a
    nonempty ordered ``transform_ids`` chain executed exactly as named.
    Outputs are logical names written only inside ``output_directory``.
    """

    kind: Literal["pipeline"] = "pipeline"
    role: Literal["clean"] = "clean"
    config: PipelineConfig
    action: Literal["inspect", "routes", "compile", "run"]
    route_id: RouteId | None = None
    transform_ids: Annotated[tuple[TransformCatalogId, ...], Field(max_length=32)] = ()
    outputs: Annotated[tuple[OutputName, ...], Field(max_length=8)] = ()
    output_directory: Annotated[Nonempty, Field(max_length=2048)] | None = None
    catalog_grant: CatalogCacheGrant | None = None

    @model_validator(mode="after")
    def action_shape(self) -> "PipelineOperation":
        if len(set(self.transform_ids)) != len(self.transform_ids):
            raise ValueError("transform_ids must not repeat a transform")
        if len(set(self.outputs)) != len(self.outputs):
            raise ValueError("outputs must not repeat a name")
        if self.output_directory is not None:
            validate_output_directory(self.output_directory)
        if self.action != "run":
            if (
                self.route_id is not None
                or self.transform_ids
                or self.outputs
                or self.output_directory is not None
            ):
                raise ValueError("only a pipeline run carries route, transform, or output fields")
            if self.action == "inspect" and self.config.hints not in (None, "off", "inspect"):
                raise ValueError("pipeline inspect accepts hints off or inspect only")
            if self.action == "routes" and self.config.target_format is None:
                raise ValueError("pipeline routes requires a target format")
            if (
                self.action == "compile"
                and self.config.profile is None
                and self.config.hints not in ("additive", "document")
            ):
                raise ValueError("pipeline compile requires a profile or additive/document hints")
            return self
        if (self.route_id is not None) == bool(self.transform_ids):
            raise ValueError("pipeline run requires exactly one of route_id or transform_ids")
        if self.route_id is not None and self.config.target_format is None:
            raise ValueError("pipeline run by route requires a target format")
        if not self.outputs:
            raise ValueError("pipeline run requires at least one logical output name")
        if self.output_directory is None:
            raise ValueError("pipeline run requires a scoped output directory")
        return self


with warnings.catch_warnings():
    # The wire field is deliberately named ``schema``; BaseModel still exposes
    # its deprecated method of that name on the class only.
    warnings.filterwarnings(
        "ignore",
        message='Field name "schema" in .* shadows an attribute in parent .*',
        category=UserWarning,
    )

    class SchematronValidateOperation(Operation):
        """One captured Schematron validation executed by a clean worker."""

        kind: Literal["schematron-validate"] = "schematron-validate"
        role: Literal["clean"] = "clean"
        schema: FileRef  # type: ignore[assignment]
        document: FileRef
        resources: tuple[FileRef, ...] = ()
        phase: str | None = None
        parameters: dict[str, JsonValue] = Field(default_factory=dict)
        projection: Literal["native-json", "svrl"] = "native-json"


class XsltSerialization(WireModel):
    method: str
    encoding: str
    indent: bool
    omit_xml_declaration: bool
    byte_order_mark: bool


class XsltSerializedResult(WireModel):
    text: str
    data: str  # Base64 of the native serializer's exact encoded bytes.
    serialization: XsltSerialization


class XsltPreviewMessage(WireModel):
    text: str
    terminate: bool


class XsltPreviewResult(WireModel):
    principal: XsltSerializedResult
    secondary: dict[str, XsltSerializedResult]
    messages: list[XsltPreviewMessage]
    valid: bool | None
    well_formed: bool | None
    report: dict[str, JsonValue]
    structural_diff: dict[str, JsonValue] | None


def reply_frame_budget(limits: Limits, request: WireModel) -> int | None:
    """Size the IPC envelope separately from the native output budget."""
    output = limits.output_bytes
    if output is not None and isinstance(request, SchematronValidateOperation):
        # Two report bodies cross as base64 (at most 4 bytes per 3 native
        # octets, each bounded by output_bytes) plus the bounded outcome
        # preview, which may escape to six JSON bytes per source byte.
        assert limits.result_bytes is not None
        return 4 * output + 6 * limits.result_bytes + 4096
    if output is None or not isinstance(request, XsltPreviewOperation):
        return output
    # Base64 needs at most 4 bytes per octet across separately padded results.
    # Allow up to 6 JSON bytes per native octet for the ordinary display-text
    # expansion and one full escaped message. The four JSON sidecars (messages,
    # source report, target report and structural diff) are each capped to
    # result_bytes and can escape to at most six bytes per source byte. Entry
    # metadata is bounded by page_items, path_bytes and fixed serialization
    # fields. This remains a finite transport budget derived from configured
    # limits, not an aggregate quota that grows with the request.
    assert limits.message_bytes is not None
    assert limits.result_bytes is not None
    assert limits.page_items is not None
    assert limits.path_bytes is not None
    sidecars = 24 * limits.result_bytes
    entries = limits.page_items * (6 * limits.path_bytes + 512)
    return 10 * output + 6 * limits.message_bytes + sidecars + entries + 4096


class ParseOperation(Operation):
    kind: Literal["parse"] = "parse"
    schema_ref: SchemaRef | None
    document: FileRef
    hints: tuple[tuple[str | None, str], ...] = ()
    issue_offset: Annotated[int, Field(ge=0)] = 0
    issue_limit: Annotated[int, Field(gt=0)] | None = None
    # Internal coordinator option: return full report.to_dict() unpaged while
    # keeping page metadata in the worker reply. Default stays paged.
    full_report: bool = False


class BatchParseOperation(Operation):
    kind: Literal["parse-batch"] = "parse-batch"
    items: tuple[BatchValidationItem, ...]
    issue_limit: Annotated[int, Field(gt=0)] | None = None


class DescribeOperation(Operation):
    kind: Literal["describe"] = "describe"
    schema_ref: SchemaRef
    component_ids: tuple[Nonempty, ...] = ()
    view: Literal["overview", "compact", "full", "constraints", "diagnostics"] = "overview"
    depth: Annotated[int, Field(ge=0)] | None = 1
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(gt=0)] | None = None


class FindOperation(Operation):
    kind: Literal["find"] = "find"
    schema_ref: SchemaRef
    text: str | None = None
    component_kind: Nonempty | None = None
    name: Nonempty | None = None
    namespace: str | None = None
    component_id: Nonempty | None = None
    direction: Literal["uses", "used_by"] = "uses"
    depth: Annotated[int, Field(ge=0)] = 1
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(gt=0)] | None = None


class QueryOperation(Operation):
    kind: Literal["query"] = "query"
    schema_ref: SchemaRef
    document: FileRef
    xpath: Nonempty | None = None
    namespaces: dict[str, str] = Field(default_factory=dict)
    result: Literal["summary", "subtree"] = "summary"
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(gt=0)] | None = None
    location: OccurrenceLocation | None = None

    @model_validator(mode="after")
    def selector_shape(self) -> "QueryOperation":
        if (self.xpath is None) == (self.location is None):
            raise ValueError("query operation requires exactly one of xpath or location")
        return self


class DiscoverOperation(Operation):
    kind: Literal["discover"] = "discover"
    refs: tuple[FileRef | SchemaRef, ...]


class StructuralDiffOperation(Operation):
    kind: Literal["structural-diff"] = "structural-diff"
    original: FileRef
    candidate: FileRef
    limit: Annotated[int, Field(gt=0)] | None = None


class ModelOperation(Operation):
    kind: Literal["model"] = "model"
    schema_ref: SchemaRef
    element: Nonempty
    path: tuple[Nonempty, ...] = ()
    action: Literal["inspect", "validate"] = "inspect"
    data: JsonValue = None
    namespaces: dict[str, str] = Field(default_factory=dict)
    base_uri: str | None = None


class FieldSourceSpec(WireModel):
    scope: Literal["record", "root", "ancestor"] = "record"
    levels: Annotated[int, Field(ge=0)] = 0
    # MCP arguments arrive as Python lists; tuple items still validate strictly.
    path: Annotated[tuple[Nonempty, ...], Field(strict=False)] = ()
    attribute: Nonempty | None = None
    datatype: Annotated[tuple[Nonempty, Nonempty], Field(strict=False)] | None = None
    candidate_id: Nonempty | None = None

    @model_validator(mode="after")
    def exclusive_selector(self) -> "FieldSourceSpec":
        if self.datatype is not None and self.candidate_id is not None:
            raise ValueError("source datatype and candidate_id are mutually exclusive")
        return self


class RecordsOperation(Operation):
    kind: Literal["records"] = "records"
    schema_ref: SchemaRef
    document: FileRef
    element: Nonempty
    path: tuple[Nonempty, ...] = ()
    selector: str | None = None
    namespaces: dict[str, str] = Field(default_factory=dict)
    columns: dict[str, FieldSourceSpec] | None = None
    exact_count: bool = True


class ExportOperation(Operation):
    kind: Literal["export-records"] = "export-records"
    schema_ref: SchemaRef
    documents: tuple[FileRef, ...]
    element: Nonempty
    path: tuple[Nonempty, ...] = ()
    selector: str | None = None
    namespaces: dict[str, str] = Field(default_factory=dict)
    columns: dict[str, FieldSourceSpec] | None = None
    format: Literal["parquet", "dataset"] = "parquet"
    output_directory: Nonempty = "pending"


DataFormat = Literal["pyxsd", "pyxsd-json", "parker", "badgerfish", "jsonml"]
DataFidelity = Literal["strict", "best-effort"]


def _reject_native_options(
    format: str, typed: bool, always_list: bool, *, json_schema: bool
) -> None:
    """Apply the public native-only rule at the worker wire boundary."""
    if format == "pyxsd":
        return
    option = "JSON Schema" if json_schema else "data-export"
    if not typed:
        raise ValueError(f"typed is a native-only {option} option")
    if always_list:
        raise ValueError(f"always_list is a native-only {option} option")


class ExportDataOperation(Operation):
    kind: Literal["export-data"] = "export-data"
    schema_ref: SchemaRef
    document: FileRef
    format: DataFormat = "pyxsd"
    fidelity: DataFidelity = "best-effort"
    typed: bool = True
    always_list: bool = False

    @model_validator(mode="after")
    def native_options(self) -> "ExportDataOperation":
        _reject_native_options(self.format, self.typed, self.always_list, json_schema=False)
        return self


class ImportDataOperation(Operation):
    kind: Literal["import-data"] = "import-data"
    schema_ref: SchemaRef
    data: JsonValue
    format: DataFormat = "pyxsd-json"
    element: Nonempty | None = None
    namespaces: dict[str, str] = Field(default_factory=dict)
    fidelity: DataFidelity = "strict"
    issue_offset: Annotated[int, Field(ge=0)] = 0
    issue_limit: Annotated[int, Field(gt=0)] | None = None


class DocumentJsonSchemaOperation(Operation):
    kind: Literal["document-json-schema"] = "document-json-schema"
    schema_ref: SchemaRef
    format: DataFormat = "pyxsd-json"
    element: Nonempty | None = None
    fidelity: DataFidelity = "strict"
    typed: bool = True
    always_list: bool = False

    @model_validator(mode="after")
    def native_options(self) -> "DocumentJsonSchemaOperation":
        _reject_native_options(self.format, self.typed, self.always_list, json_schema=True)
        return self


class XIncludeOperation(Operation):
    kind: Literal["xinclude"] = "xinclude"
    action: Literal["inspect", "compose"]
    version: Literal["1.0", "1.1"]
    document: FileRef
    output_directory: Annotated[Nonempty, Field(max_length=2048)]
    schema_ref: SchemaRef | None = None
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def check_output_directory(self) -> "XIncludeOperation":
        validate_output_directory(self.output_directory)
        return self


class ComparisonOperation(Operation):
    kind: Literal["compare-schemas"] = "compare-schemas"
    old_schema: SchemaRef
    new_schema: SchemaRef
    corpus: tuple[FileRef, ...] = ()
    #: Distinguishes an empty selected/glob corpus from no corpus evidence at all.
    corpus_requested: bool = False


CleanOperation = Annotated[
    ParseOperation
    | BatchParseOperation
    | DescribeOperation
    | FindOperation
    | QueryOperation
    | DiscoverOperation
    | StructuralDiffOperation
    | ModelOperation
    | RecordsOperation
    | ExportOperation
    | ComparisonOperation
    | XIncludeOperation
    | ExportDataOperation
    | ImportDataOperation
    | DocumentJsonSchemaOperation
    | XsltPreviewOperation
    | SchematronValidateOperation
    | PipelineOperation,
    Field(discriminator="kind"),
]
_OPERATION: TypeAdapter[
    ParseOperation
    | BatchParseOperation
    | DescribeOperation
    | FindOperation
    | QueryOperation
    | DiscoverOperation
    | StructuralDiffOperation
    | ModelOperation
    | RecordsOperation
    | ExportOperation
    | ComparisonOperation
    | XIncludeOperation
    | ExportDataOperation
    | ImportDataOperation
    | DocumentJsonSchemaOperation
    | XsltPreviewOperation
    | SchematronValidateOperation
    | PipelineOperation
] = TypeAdapter(CleanOperation)


class WorkerReply(WireModel):
    request_id: Nonempty
    role: Literal["clean", "execution"]
    status: Literal["ok", "error"]
    result: JsonValue = None
    fault: ToolFault | None = None
    operations: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def consistent_outcome(self) -> "WorkerReply":
        if self.status == "ok" and self.fault is not None:
            raise ValueError("A successful worker reply cannot carry a fault")
        if self.status == "error" and (self.fault is None or self.result is not None):
            raise ValueError("An error reply needs one fault and no result")
        return self


def _budget(max_bytes: int | None) -> None:
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes <= 0):
        raise ToolError("invalid_argument", "IPC byte limit must be a positive integer")


def _object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _constant(value: str) -> NoReturn:
    raise ValueError("Nonfinite JSON number")


def encode_frame(message: WireModel, *, max_bytes: int | None) -> bytes:
    """Serialize one wire model, including its newline in the byte budget."""
    _budget(max_bytes)
    if not isinstance(message, WireModel):
        raise ToolError("ipc_protocol", "IPC requires a wire model")
    try:
        frame = (
            json.dumps(
                message.model_dump(mode="json"),
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise ToolError("ipc_protocol", "IPC message cannot be encoded") from exc
    if max_bytes is not None and len(frame) > max_bytes:
        raise ToolError("ipc_limit", "IPC frame exceeds its byte limit")
    return frame


def _decode_object(
    frame: bytes, *, max_bytes: int | None, expected: dict[str, str]
) -> dict[str, JsonValue]:
    _budget(max_bytes)
    if max_bytes is not None and len(frame) > max_bytes:
        raise ToolError("ipc_limit", "IPC frame exceeds its byte limit")
    try:
        if not frame.endswith(b"\n") or frame.count(b"\n") != 1:
            raise ValueError("Incomplete frame")
        data = json.loads(
            frame.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant
        )
        if not isinstance(data, dict) or any(
            key not in data or data[key] != value for key, value in expected.items()
        ):
            raise ValueError("Channel identity mismatch")
        return data
    except (ValueError, TypeError, RecursionError) as exc:
        raise ToolError("ipc_protocol", "Invalid IPC frame or channel identity") from exc


def decode_frame(
    frame: bytes,
    model: type[T],
    *,
    max_bytes: int | None,
    expected: dict[str, str],
) -> T:
    """Validate one complete frame against the channel's model and identities."""
    _decode_object(frame, max_bytes=max_bytes, expected=expected)
    try:
        return model.model_validate_json(frame)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ToolError("ipc_protocol", "Invalid IPC frame or channel identity") from exc


def decode_operation(
    frame: bytes, *, max_bytes: int | None, role: str
) -> (
    ParseOperation
    | BatchParseOperation
    | DescribeOperation
    | FindOperation
    | QueryOperation
    | DiscoverOperation
    | StructuralDiffOperation
    | ModelOperation
    | RecordsOperation
    | ExportOperation
    | ComparisonOperation
    | XIncludeOperation
    | ExportDataOperation
    | ImportDataOperation
    | DocumentJsonSchemaOperation
    | XsltPreviewOperation
    | SchematronValidateOperation
    | PipelineOperation
):
    """Decode the closed operation union selected by the coordinator's worker role."""
    _decode_object(frame, max_bytes=max_bytes, expected={"role": role})
    try:
        return _OPERATION.validate_json(frame)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ToolError("ipc_protocol", "Invalid worker operation") from exc
