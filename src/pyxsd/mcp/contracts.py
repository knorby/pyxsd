"""Static protocol models, independent of schema-generated domain models."""

import warnings
from typing import TYPE_CHECKING, Annotated, Literal

if TYPE_CHECKING:
    from pyxsd.extension_policy import ExtensionPolicy

try:
    from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
except ModuleNotFoundError as exc:
    if exc.name == "pydantic":
        raise ImportError("Install pyxsd[mcp] to use the MCP integration") from exc
    raise

Nonempty = Annotated[str, Field(min_length=1)]
PositiveBudget = Annotated[int, Field(gt=0)]
CollectionKey = Annotated[
    str,
    Field(
        pattern=(
            r"^[A-Za-z0-9][A-Za-z0-9._-]*:[A-Za-z0-9][A-Za-z0-9._-]*"
            r"@[A-Za-z0-9][A-Za-z0-9._-]*$"
        ),
        max_length=256,
    ),
]
EntryPointValue = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*$",
        max_length=512,
    ),
]
ExtensionIds = Annotated[tuple[Nonempty, ...], Field(strict=False, max_length=64)]
ExtensionCollections = (
    Literal["defaults"] | Annotated[tuple[Nonempty, ...], Field(strict=False, max_length=64)]
)


class WireModel(BaseModel):
    """Reject coercion and unknown fields at the protocol boundary."""

    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, validate_default=True, allow_inf_nan=False
    )


class ExtensionPolicyConfig(WireModel):
    """Strict wire form of an effective extension policy."""

    operations: Literal["off", "auto", "selected"] = "auto"
    extension_validation: Literal["off", "report", "enforce"] = "report"
    collections: ExtensionCollections = "defaults"
    operation_ids: ExtensionIds = ()
    rule_ids: ExtensionIds = ()
    exclude: ExtensionIds = ()

    @model_validator(mode="after")
    def valid_policy(self) -> "ExtensionPolicyConfig":
        from pyxsd.extension_policy import ExtensionPolicy

        ExtensionPolicy(
            self.operations,
            self.extension_validation,
            self.collections,
            operation_ids=self.operation_ids,
            rule_ids=self.rule_ids,
            exclude=self.exclude,
        )
        return self

    def to_policy(self) -> "ExtensionPolicy":
        """Return the equivalent immutable :class:`~pyxsd.ExtensionPolicy`."""
        from pyxsd.extension_policy import ExtensionPolicy

        return ExtensionPolicy(
            self.operations,
            self.extension_validation,
            self.collections,
            operation_ids=self.operation_ids,
            rule_ids=self.rule_ids,
            exclude=self.exclude,
        )

    @classmethod
    def from_policy(cls, policy: "ExtensionPolicy") -> "ExtensionPolicyConfig":
        """Serialize an immutable extension policy for trusted worker frames."""
        return cls(
            operations=policy.operations,
            extension_validation=policy.extension_validation,
            collections=policy.collections,
            operation_ids=tuple(policy.operation_ids),
            rule_ids=tuple(policy.rule_ids),
            exclude=tuple(policy.exclude),
        )


class ExtensionGrantSpec(WireModel):
    """One launch-configured grant identity, never a caller import path."""

    collection: CollectionKey
    entry_point: EntryPointValue


class ExtensionNarrowing(WireModel):
    """Optional request fields that may narrow launch extension settings."""

    operations: Literal["off", "auto", "selected"] | None = None
    extension_validation: Literal["off", "report", "enforce"] | None = None
    collections: ExtensionCollections | None = None
    operation_ids: ExtensionIds | None = None
    rule_ids: ExtensionIds | None = None
    exclude: ExtensionIds | None = None

    @model_validator(mode="after")
    def validate_ids(self) -> "ExtensionNarrowing":
        from pyxsd.extension_policy import _ids

        if self.collections is not None and self.collections != "defaults":
            _ids(self.collections)
        for values in (self.operation_ids, self.rule_ids, self.exclude):
            if values is not None:
                _ids(values)
        return self


_NARROWING_NAMES = (
    "operations",
    "extension_validation",
    "collections",
    "operation_ids",
    "rule_ids",
    "exclude",
)


def _narrowing_supplied(fields: ExtensionNarrowing) -> bool:
    return any(getattr(fields, name) is not None for name in _NARROWING_NAMES)


class OccurrenceStep(WireModel):
    """One expanded-name step and one-based same-name sibling index."""

    name: Nonempty
    index: Annotated[int, Field(ge=1)]


class OccurrenceLocation(WireModel):
    """Exact XML occurrence address from a retained issue location.

    Extra diagnostic location keys such as ``span`` or ``pointer`` are ignored.
    """

    model_config = ConfigDict(
        strict=True, extra="ignore", frozen=True, validate_default=True, allow_inf_nan=False
    )

    path: Annotated[tuple[OccurrenceStep, ...], Field(strict=False, max_length=1024)] = ()
    attribute: Nonempty | None = None
    source: str | None = None


class FileRef(WireModel):
    path: Annotated[
        Nonempty, Field(description="Workspace-relative or capture-relative file path.")
    ]


class InlineFile(WireModel):
    path: Annotated[
        Nonempty, Field(description="Workspace-relative destination path for this upload.")
    ]
    text: Annotated[str, Field(description="Full UTF-8 text of the file to store.")]


class CompileOptions(WireModel):
    binding: Annotated[
        Literal["lax", "strict"], Field(description="Attribute/element binding strictness.")
    ] = "lax"
    namespaces: Annotated[
        Literal["strict", "legacy"],
        Field(
            description=(
                "Namespace handling mode; strict (default) matches expanded names, "
                "legacy matches local names."
            )
        ),
    ] = "strict"
    xsd_version: Annotated[Literal["1.0", "1.1"], Field(description="XSD spec version target.")] = (
        "1.1"
    )
    namespace_schemas: Annotated[
        dict[str, FileRef],
        Field(description="Extra schemas registered for specific namespaces (hint resolution)."),
    ] = Field(default_factory=dict)


class SchemaRef(WireModel):
    source: Annotated[FileRef, Field(description="Entry schema file this reference resolves.")]
    options: CompileOptions = Field(default_factory=CompileOptions)
    format: Annotated[
        Literal["xsd", "relax-ng"],
        Field(
            description=(
                "Schema language of the entry file; filenames never select it. "
                "Omitted requests retain the XSD default."
            )
        ),
    ] = "xsd"


class ArtifactRef(WireModel):
    id: Nonempty
    path: Nonempty
    media_type: Nonempty
    size: Annotated[int, Field(ge=0)]
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    created_at: float
    kind: Nonempty


class Page(WireModel):
    cursor: Annotated[
        Nonempty | None, Field(description="Opaque cursor from page.next_cursor.")
    ] = None
    limit: Annotated[
        PositiveBudget | None,
        Field(description="Maximum items to return; must fit the page_items budget."),
    ] = None


class PageResult(WireModel):
    returned: Annotated[int, Field(ge=0)]
    next_cursor: Nonempty | None = None
    truncated: bool = False
    total: Annotated[int, Field(ge=0)] | None = None


class ToolFault(WireModel):
    code: Nonempty
    message: Nonempty
    retryable: bool = False
    details: dict[str, JsonValue] = Field(default_factory=dict)


class ToolEnvelope(WireModel):
    status: Literal["ok", "error"] = "ok"
    data: JsonValue = None
    warnings: list[str] = Field(default_factory=list)
    provenance: dict[str, JsonValue] = Field(default_factory=dict)
    page: PageResult | None = None
    artifacts: list[ArtifactRef] = Field(default_factory=list)


class InspectSchemaRequest(WireModel):
    workspace_id: Nonempty
    schema_ref: SchemaRef
    component_ids: tuple[Nonempty, ...] = ()
    view: Literal["overview", "compact", "full", "constraints", "diagnostics"] = "overview"
    depth: Annotated[int, Field(ge=0)] | None = 1
    page: Page = Field(default_factory=Page)


class FindComponentsRequest(WireModel):
    workspace_id: Nonempty
    schema_ref: SchemaRef
    text: str | None = None
    kind: Nonempty | None = None
    name: Nonempty | None = None
    namespace: str | None = None
    component_id: Nonempty | None = None
    direction: Literal["uses", "used_by"] = "uses"
    depth: Annotated[int, Field(ge=0)] = 1
    page: Page = Field(default_factory=Page)


CatalogTargetValue = Annotated[str, Field(min_length=1, max_length=256)]


class ValidateDocumentRequest(ExtensionNarrowing):
    """Single validation request with optional catalog target or policy narrowing."""

    workspace_id: Nonempty
    document: FileRef
    schema_ref: SchemaRef | None = None
    page: Page = Field(default_factory=Page)
    target: CatalogTargetValue | None = None
    catalog_manifests: Annotated[tuple[FileRef, ...], Field(max_length=32)] = ()

    @model_validator(mode="after")
    def extension_shape(self) -> "ValidateDocumentRequest":
        if self.target is not None and self.schema_ref is not None:
            raise ValueError("target and schema_ref are mutually exclusive")
        if (
            self.target is None
            and self.schema_ref is None
            and (_narrowing_supplied(self) or self.catalog_manifests)
        ):
            raise ValueError("extension selection requires target or schema_ref")
        return self


class BatchValidationItem(WireModel):
    """One document in a batch validation request, with its own schema or target."""

    document: FileRef = Field(description="Workspace-relative path of the XML document.")
    schema_ref: SchemaRef | None = Field(
        default=None,
        description=(
            "Schema for this document; omitted falls back to document schema-location hints."
        ),
    )
    target: CatalogTargetValue | None = Field(
        default=None,
        description="Optional catalog schema or native format/schema target for this item.",
    )

    @model_validator(mode="after")
    def item_shape(self) -> "BatchValidationItem":
        if self.target is not None and self.schema_ref is not None:
            raise ValueError("item target and schema_ref are mutually exclusive")
        return self


class ValidateDocumentsRequest(ExtensionNarrowing):
    workspace_id: Nonempty
    documents: tuple[BatchValidationItem, ...] = Field(
        description=(
            "One or more items, each with its own optional schema. Results keep request "
            "order; reports are retained only for invalid documents."
        )
    )
    target: CatalogTargetValue | None = None
    catalog_manifests: Annotated[tuple[FileRef, ...], Field(max_length=32)] = ()

    @model_validator(mode="after")
    def batch_target_shape(self) -> "ValidateDocumentsRequest":
        if self.target is not None and any(item.schema_ref is not None for item in self.documents):
            raise ValueError("batch target and item schema_ref are mutually exclusive")
        return self


with warnings.catch_warnings():
    # ``WireModel`` inherits BaseModel's deprecated ``schema`` classmethod. The
    # Schematron request field intentionally uses the wire name ``schema``.
    warnings.filterwarnings(
        "ignore",
        message='Field name "schema" in .* shadows an attribute in parent .*',
        category=UserWarning,
    )

    class _SchematronRequestBase(WireModel):
        """Fields shared by single and batch Schematron validation requests."""

        workspace_id: Nonempty
        # The wire field is deliberately named ``schema`` (BaseModel still
        # exposes its deprecated method of the same name only on the class).
        schema: FileRef  # type: ignore[assignment]
        resources: tuple[FileRef, ...] = ()
        phase: str | None = None
        parameters: dict[str, JsonValue] = Field(default_factory=dict)
        projection: Annotated[
            Literal["native-json", "svrl"],
            Field(
                description=(
                    "Successful report projection: deterministic native JSON or SVRL. "
                    "SVRL is always retained as an artifact."
                )
            ),
        ] = "native-json"

        def _admit_inputs(self, *additional: FileRef) -> None:
            """Reject duplicate paths under the existing portable-path rules.

            Later canonical capture admission remains authoritative; this model
            check only keeps duplicate wire inputs from reaching it.
            """
            from .errors import ToolError
            from .safe_io import validate_paths

            paths = [
                self.schema.path,
                *(ref.path for ref in additional),
                *(ref.path for ref in self.resources),
            ]
            try:
                validate_paths(paths)
            except ToolError as exc:
                raise ValueError(exc.fault.message) from exc


class SchematronValidateRequest(_SchematronRequestBase):
    """Validate one document against one Schematron schema."""

    document: FileRef

    @model_validator(mode="after")
    def unique_inputs(self) -> "SchematronValidateRequest":
        self._admit_inputs(self.document)
        return self


class SchematronValidateDocumentsRequest(_SchematronRequestBase):
    """Validate independent documents against one Schematron schema.

    Each document is a separate item with its own result or fault; request
    order is preserved. Duplicate document spellings are rejected before
    execution, so identical paths never appear as independent items.
    """

    documents: tuple[FileRef, ...]

    @model_validator(mode="after")
    def unique_inputs(self) -> "SchematronValidateDocumentsRequest":
        self._admit_inputs(*self.documents)
        return self


class QueryDocumentRequest(WireModel):
    workspace_id: Nonempty
    document: FileRef
    schema_ref: SchemaRef
    xpath: Nonempty | None = None
    namespaces: dict[str, str] = Field(default_factory=dict)
    result: Literal["summary", "subtree"] = "summary"
    page: Page = Field(default_factory=Page)
    location: OccurrenceLocation | None = None

    @model_validator(mode="after")
    def query_selector(self) -> "QueryDocumentRequest":
        if (self.xpath is None) == (self.location is None):
            raise ValueError("query requires exactly one of xpath or location")
        return self


class ExportDataRequest(WireModel):
    workspace_id: Nonempty
    schema_ref: SchemaRef
    document: FileRef
    format: Annotated[
        str,
        Field(
            description=(
                "Data format contract: pyxsd (native), pyxsd-json, parker, badgerfish, or jsonml."
            )
        ),
    ] = "pyxsd"
    fidelity: Annotated[
        str,
        Field(description="Representation fidelity: strict or best-effort."),
    ] = "best-effort"
    typed: Annotated[
        bool,
        Field(description="Native-only typed scalar export; must be true for other formats."),
    ] = True
    always_list: Annotated[
        bool,
        Field(description="Native-only list policy; must be false for other formats."),
    ] = False


class ImportDataRequest(WireModel):
    workspace_id: Nonempty
    schema_ref: SchemaRef
    data: JsonValue
    format: Annotated[
        str,
        Field(
            description=(
                "Data format contract: pyxsd (native), pyxsd-json, parker, badgerfish, or jsonml."
            )
        ),
    ] = "pyxsd-json"
    element: Annotated[
        Nonempty | None,
        Field(
            description=(
                "Optional root selection as a local, Clark, or EQName spelling; required "
                "for root-absorbed formats when the schema admits more than one name."
            )
        ),
    ] = None
    namespaces: dict[str, str] = Field(default_factory=dict)
    fidelity: Annotated[
        str,
        Field(description="Representation fidelity: strict or best-effort."),
    ] = "strict"
    page: Page = Field(default_factory=Page)


class DocumentJsonSchemaRequest(WireModel):
    workspace_id: Nonempty
    schema_ref: SchemaRef
    format: Annotated[
        str,
        Field(
            description=(
                "Data format contract: pyxsd (native), pyxsd-json, parker, badgerfish, or jsonml."
            )
        ),
    ] = "pyxsd-json"
    element: Annotated[
        Nonempty | None,
        Field(
            description=(
                "Optional root selection as a local, Clark, or EQName spelling; omitted "
                "describes every concrete global root."
            )
        ),
    ] = None
    fidelity: Annotated[
        str,
        Field(description="Representation fidelity: strict or best-effort."),
    ] = "strict"
    typed: Annotated[
        bool,
        Field(description="Native-only typed scalar contract; must be true for other formats."),
    ] = True
    always_list: Annotated[
        bool,
        Field(description="Native-only list contract; must be false for other formats."),
    ] = False


class ExplainIssueRequest(WireModel):
    code: Nonempty
    report: ArtifactRef | None = None
    issue_index: Annotated[int, Field(ge=0)] | None = None


class ManageWorkspaceRequest(WireModel):
    action: Literal["create", "list", "release"]
    workspace_id: Nonempty | None = None


class PutFilesRequest(WireModel):
    workspace_id: Nonempty
    files: tuple[InlineFile, ...]


class ReadArtifactRequest(WireModel):
    artifact_id: Annotated[Nonempty, Field(description="Artifact id from a reference or listing.")]
    offset: Annotated[int, Field(description="Byte offset into the artifact.", ge=0)] = 0
    length: Annotated[
        PositiveBudget | None,
        Field(
            description=(
                "Bytes to read; oversized ranges fault with response_limit. "
                "Omit to use artifact_read_bytes when limits are enabled, or read "
                "through EOF when disabled."
            )
        ),
    ] = None


class ListArtifactsRequest(WireModel):
    cursor: Nonempty | None = None
    limit: PositiveBudget | None = None


class DeleteArtifactRequest(WireModel):
    artifact_id: Nonempty
