"""Thin SDK registrations; domain behavior remains in Services and workers."""

import base64
import importlib.util
import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from mcp import types
from pydantic import ConfigDict, Field, JsonValue, SkipValidation, ValidationError
from pyxsd.data_conversion.contracts import _FIDELITY_NAMES, _FORMAT_NAMES

from .. import __version__
from .config import Limits, Settings
from .contracts import (
    ArtifactRef,
    BatchValidationItem,
    DeleteArtifactRequest,
    DocumentJsonSchemaRequest,
    ExplainIssueRequest,
    ExportDataRequest,
    FileRef,
    FindComponentsRequest,
    ImportDataRequest,
    InlineFile,
    InspectSchemaRequest,
    ListArtifactsRequest,
    ManageWorkspaceRequest,
    OccurrenceLocation,
    Page,
    PageResult,
    PutFilesRequest,
    QueryDocumentRequest,
    ReadArtifactRequest,
    SchemaRef,
    SchematronValidateDocumentsRequest,
    SchematronValidateRequest,
    ToolEnvelope,
    ValidateDocumentRequest,
    ValidateDocumentsRequest,
    WireModel,
)
from .errors import ToolError
from .output_store import OutputRef
from .pipeline_contracts import CatalogOverrides, CatalogRefId
from .previews import PreviewTransformRequest
from .responses import render_result
from .safe_io import validate_paths
from .schematron import run_schematron_validation, run_schematron_validation_documents
from .services.models import InspectModelRequest, ValidateDataRequest
from .services.records import ExportRecordsRequest, PreviewRecordsRequest
from .transforms import TransformSpec, normalize_transform
from .worker_protocol import FieldSourceSpec

if TYPE_CHECKING:
    from mcp.server import MCPServer

    from .server import Services

_PAGE = Page()

_SCHEMATRON_TOOLS = (
    "pyxsd_schematron_validate",
    "pyxsd_schematron_validate_documents",
)


def _conversion_tools() -> dict[str, JsonValue]:
    """Advertise only the conversion surface this server actually registers."""
    return {
        "tools": True,
        "export_data": True,
        "import_data": True,
        "document_json_schema": True,
        "formats": list(_FORMAT_NAMES),
        "fidelities": list(_FIDELITY_NAMES),
    }


def _schema_languages(*, schematron: bool = False) -> dict[str, JsonValue]:
    """Advertise implemented per-language contracts with explicit scopes.

    ``library`` describes the public Python schema library; ``mcp`` describes
    what this server's tools actually expose.  In particular, RELAX NG typed
    instances and pattern capture exist in the library, while MCP validation
    parses lexical trees only.  Python datatype factories are a library
    capability and are never accepted through MCP wire options.

    Schematron is emitted only when ``schematron`` is true, meaning the
    exploration group registered its two dedicated tools.  The entry names
    those tools explicitly and marks ``SchemaRef`` and the generic
    ``validate_document``/``validate_documents`` tools as not accepting it.
    """
    languages: dict[str, JsonValue] = {
        "xsd": {
            "syntax": {"xml": True, "compact": False, "dtd": False},
            "library": {
                "datatypes": {
                    "builtin": True,
                    "xsd": True,
                    "custom_python_factories": False,
                },
                "typed": True,
                "capture": {"pattern_annotations": False, "xdm": True},
                "conversion": {
                    "formats": list(_FORMAT_NAMES),
                    "fidelities": list(_FIDELITY_NAMES),
                    "json_schema": True,
                },
            },
            "mcp": {
                "datatypes": {"python_factories": False, "custom_wire": False},
                "validation": {"typed": True, "capture": False},
                "diagnostics": {
                    "completeness": "not-reported",
                    "suppressed_count": True,
                },
                "comparison": {"structural": True, "corpus": True},
                "conversion": _conversion_tools(),
                "projection": {"models": True, "records": True},
            },
        },
        "relax-ng": {
            "syntax": {"xml": True, "compact": False, "dtd": False},
            "library": {
                "datatypes": {
                    "builtin": True,
                    "xsd": True,
                    "custom_python_factories": True,
                },
                "typed": True,
                "capture": {"pattern_annotations": True, "xdm": True},
                "conversion": {
                    "formats": list(_FORMAT_NAMES),
                    "fidelities": list(_FIDELITY_NAMES),
                    "json_schema": True,
                },
            },
            "mcp": {
                "datatypes": {"python_factories": False, "custom_wire": False},
                "validation": {"typed": False, "capture": False},
                "diagnostics": {
                    "completeness": "boolean",
                    "suppressed_count": True,
                },
                "comparison": {"structural": True, "corpus": True},
                "conversion": _conversion_tools(),
                "projection": {"models": True, "records": True},
            },
        },
    }
    if schematron:
        languages["schematron"] = {
            "syntax": {"xml": True},
            "library": {"native": True, "svrl": True, "native_json": True},
            "mcp": {
                "tools": list(_SCHEMATRON_TOOLS),
                "batch": True,
                "projections": ["native-json", "svrl"],
                "schema_ref": False,
                "validate_document": False,
                "validate_documents": False,
            },
        }
    return languages


def _schematron_registered(settings: Settings) -> bool:
    """Whether the exploration group registers both dedicated Schematron tools."""
    return "exploration" in settings.enabled_groups


def capability_data(services: "Services") -> dict[str, JsonValue]:
    from pyxsd.operations_cli import _policy_dict

    settings = services.settings
    return {
        "version": __version__,
        "transport": "stdio",
        "execution_backend": settings.execution_backend,
        "enabled_groups": cast(list[JsonValue], sorted(settings.enabled_groups)),
        "source_root": None if settings.source_root is None else str(settings.source_root),
        "project_root": str(settings.project_root),
        "state_dir": str(settings.state_dir),
        "persist": settings.persist,
        "state_creation": "first_artifact",
        "limits": settings.limits.model_dump(mode="json"),
        "adapters": {
            "pydantic": {
                "enabled": settings.pydantic,
                "available": importlib.util.find_spec("pydantic") is not None,
            },
            "arrow": {
                "mode": settings.arrow,
                "available": services.arrow_available,
            },
        },
        "schema_languages": _schema_languages(schematron=_schematron_registered(settings)),
        "xinclude": {
            "available": "exploration" in settings.enabled_groups,
            "versions": ["1.0", "1.1"],
            "execution_role": "clean",
        },
        "xslt": {
            "experimental": True,
            "profiles": ["xslt-1.0", "xslt-2.0", "xslt-3.0"],
            "execution_role": "clean",
            "python_extensions": False,
        },
        "extensions": {
            "tools": ["pyxsd_describe_operations", "pyxsd_call_operation"],
            "policy": cast(JsonValue, _policy_dict(settings.extension_policy())),
            "execution_backend": settings.execution_backend,
            "calls_available": settings.execution_backend == "trusted-local",
            "grants": cast(JsonValue, sorted(settings.extension_grants)),
            "validation": {
                "tools": ["pyxsd_validate_document", "pyxsd_validate_documents"],
                "catalog_target": True,
                "native_targets": True,
                "narrowing_fields": [
                    "operations",
                    "extension_validation",
                    "collections",
                    "operation_ids",
                    "rule_ids",
                    "exclude",
                ],
                "requires_trusted_local": True,
                "available": settings.execution_backend == "trusted-local",
                "outcomes": [
                    "disabled",
                    "unavailable",
                    "incomplete",
                    "no-matches",
                    "no-violations",
                    "warnings",
                    "violations",
                ],
                "explain_tool": "pyxsd_explain_issue",
                "query_tool": "pyxsd_query_document",
                "schematron_inside": False,
            },
            "discovery": {
                "describe_operations": "pyxsd_describe_operations",
                "call_operation": "pyxsd_call_operation",
                "capabilities": "pyxsd://capabilities",
            },
        },
    }


def _with_discovery(envelope: ToolEnvelope) -> ToolEnvelope:
    data = cast(dict[str, JsonValue], envelope.data)
    return envelope.model_copy(
        update={
            "data": {
                **data,
                "discovery": {
                    "describe_operations": "pyxsd_describe_operations",
                    "call_operation": "pyxsd_call_operation",
                },
            }
        }
    )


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


def _plain(envelope: ToolEnvelope) -> types.CallToolResult:
    data = envelope.model_dump(mode="json")
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=data,
        is_error=envelope.status == "error",
    )


async def _invoke(
    services: "Services",
    operation: Callable[[], Awaitable[ToolEnvelope]],
    *,
    spill: bool = True,
) -> types.CallToolResult:
    try:
        try:
            envelope = await operation()
        except ToolError as exc:
            envelope = ToolEnvelope(
                status="error",
                data={"fault": exc.fault.model_dump(mode="json")},
                provenance=exc.fault.details,
            )
        rendered = await render_result(envelope, services.outputs, spill=spill)
        return types.CallToolResult.model_validate(
            {**rendered, "isError": envelope.status == "error"}
        )
    except ToolError as exc:
        return _plain(
            ToolEnvelope(
                status="error",
                data={"fault": exc.fault.model_dump(mode="json")},
                provenance=exc.fault.details,
            )
        )


def _encode_after(after: tuple[float, str] | None) -> str | None:
    if after is None:
        return None
    return (
        base64.urlsafe_b64encode(json.dumps([after[0], after[1]], separators=(",", ":")).encode())
        .rstrip(b"=")
        .decode("ascii")
    )


def _decode_after(cursor: str | None) -> tuple[float, str] | None:
    if cursor is None:
        return None
    try:
        if not 1 <= len(cursor) <= 128:
            raise ValueError("length")
        data = json.loads(
            base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        )
        if (
            not isinstance(data, list)
            or len(data) != 2
            or type(data[0]) not in (int, float)
            or not isinstance(data[1], str)
        ):
            raise ValueError("payload")
        return float(data[0]), data[1]
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ToolError("invalid_cursor", "Artifact cursor is invalid") from exc


def _register(
    server: "MCPServer",
    name: str,
    function: Callable[..., Awaitable[types.CallToolResult]],
    *,
    read_only: bool,
    destructive: bool = False,
    open_world: bool = False,
) -> None:
    annotations = types.ToolAnnotations(
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=not destructive,
        open_world_hint=open_world,
    )
    server.add_tool(function, name=name, annotations=annotations, structured_output=False)
    tool = server._tool_manager._tools[name]
    tool.parameters["additionalProperties"] = False
    generated = tool.fn_metadata.arg_model

    strict_arguments = type(
        "StrictArguments",
        (generated,),
        {"model_config": ConfigDict(extra="forbid", arbitrary_types_allowed=True)},
    )
    tool.fn_metadata.arg_model = strict_arguments
    # CallToolResult carries the actual error flag. Advertise the envelope held
    # inside structuredContent, not CallToolResult's own transport schema.
    tool.fn_metadata.output_schema = ToolEnvelope.model_json_schema()


def register_tools(server: "MCPServer", services: "Services") -> None:
    exploration = "exploration" in services.settings.enabled_groups
    workspaces = "workspaces" in services.settings.enabled_groups

    async def capabilities() -> types.CallToolResult:
        """Report server version, enabled tool groups, source-root, and limits.

        Use this first: the reply names which tools are registered, the
        configured --source-root (if any), the request/response/corpus budgets,
        and whether the pydantic and arrow adapters are available.
        """
        return _plain(ToolEnvelope(data=capability_data(services)))

    _register(server, "pyxsd_capabilities", capabilities, read_only=True)

    if exploration:
        from .xinclude import XIncludeRequest, run_xinclude

        async def xinclude_inspect(
            workspace_id: str,
            document: FileRef,
            version: Literal["1.0", "1.1"],
            page: Page = _PAGE,
        ) -> types.CallToolResult:
            """Inspect authored XInclude sites without reading their targets."""

            async def operation() -> ToolEnvelope:
                request = XIncludeRequest(
                    workspace_id=workspace_id,
                    action="inspect",
                    document=document,
                    version=version,
                    page=page,
                )
                return await run_xinclude(services.exploration, request)

            return await _invoke(services, operation)

        async def xinclude_compose(
            workspace_id: str,
            document: FileRef,
            version: Literal["1.0", "1.1"],
            schema_ref: SchemaRef | None = None,
            page: Page = _PAGE,
        ) -> types.CallToolResult:
            """Compose captured XML and optionally validate it with source origins."""

            async def operation() -> ToolEnvelope:
                request = XIncludeRequest(
                    workspace_id=workspace_id,
                    action="compose",
                    document=document,
                    version=version,
                    schema_ref=schema_ref,
                    page=page,
                )
                return await run_xinclude(services.exploration, request)

            return await _invoke(services, operation)

        _register(server, "pyxsd_xinclude_inspect", xinclude_inspect, read_only=True)
        _register(server, "pyxsd_xinclude_compose", xinclude_compose, read_only=False)

        async def inspect_schema(
            workspace_id: str,
            schema_ref: SchemaRef,
            component_ids: tuple[str, ...] = (),
            view: Literal["overview", "compact", "full", "constraints", "diagnostics"] = (
                "overview"
            ),
            depth: int | None = 1,
            page: Page = _PAGE,
        ) -> types.CallToolResult:
            """Inspect a schema: overview, stubs, detail, constraints, or diagnostics.

            view "overview" summarizes namespaces, roots, and counts; "compact"
            and "full" describe components (depth controls how deep those views
            go, not the overview); "constraints" shows value/model constraints;
            "diagnostics" returns the schema compilation report and, for explicit
            legacy references with prefixed substitution heads, measured
            strict-namespace evidence.
            roots/entry_roots values are component IDs like
            "element:{namespace}name". Incomplete schemas may still be inspected
            so their missing pieces can be diagnosed.
            """
            request = InspectSchemaRequest(
                workspace_id=workspace_id,
                schema_ref=schema_ref,
                component_ids=component_ids,
                view=view,
                depth=depth,
                page=page,
            )

            async def operation() -> ToolEnvelope:
                return _with_discovery(await services.exploration.inspect_schema(request))

            return await _invoke(services, operation)

        async def find_schema_components(
            workspace_id: str,
            schema_ref: SchemaRef,
            text: str | None = None,
            kind: str | None = None,
            name: str | None = None,
            namespace: str | None = None,
            component_id: str | None = None,
            direction: Literal["uses", "used_by"] = "uses",
            depth: int = 1,
            page: Page = _PAGE,
        ) -> types.CallToolResult:
            """Search schema components by text, name, kind, namespace, or relation.

            name matches bare local names across namespaces, or Clark notation
            ({namespace}name) for an exact match; unknown kinds are rejected.
            direction/depth walk uses/used_by relations. No matches is a valid
            empty result.
            """
            request = FindComponentsRequest(
                workspace_id=workspace_id,
                schema_ref=schema_ref,
                text=text,
                kind=kind,
                name=name,
                namespace=namespace,
                component_id=component_id,
                direction=direction,
                depth=depth,
                page=page,
            )

            async def operation() -> ToolEnvelope:
                return _with_discovery(await services.exploration.find_schema_components(request))

            return await _invoke(services, operation)

        async def validate_document(
            workspace_id: str,
            document: FileRef,
            schema_ref: SchemaRef | None = None,
            page: Page = _PAGE,
            target: CatalogRefId | None = None,
            catalog_manifests: tuple[FileRef, ...] = (),
            operations: Literal["off", "auto", "selected"] | None = None,
            extension_validation: Literal["off", "report", "enforce"] | None = None,
            collections: Literal["defaults"] | tuple[str, ...] | None = None,
            operation_ids: tuple[str, ...] | None = None,
            rule_ids: tuple[str, ...] | None = None,
            exclude: tuple[str, ...] | None = None,
        ) -> types.CallToolResult:
            """Validate one XML document or catalog-target native document.

            Plain calls (schema_ref or hints, no target/narrowing) keep the clean
            worker path: grammar-invalid documents set data.valid false, and valid
            documents return report: null with no report artifact. Passing a catalog
            target (schema or native format/JSON Schema record) or narrowing fields
            selects an authorized extended run: base grammar verdict, rule verdict
            and effective verdict stay separate in data.extension (base_valid,
            rules_valid, effective_valid, status, outcome, counts, reason).
            Nonempty rule findings are paged and retained in a kind='report'
            artifact (data.extension.report) even when base_valid is true, usable
            with pyxsd_explain_issue after workspace release. Active rule checks
            require --execution-backend trusted-local and launch grants; widening
            policy fields fault with invalid_argument. ISO Schematron runs only in
            pyxsd_schematron_validate / pyxsd_schematron_validate_documents, never
            inside this tool.
            """

            async def operation() -> ToolEnvelope:
                request = _operation_request(
                    ValidateDocumentRequest,
                    workspace_id=workspace_id,
                    document=document,
                    schema_ref=schema_ref,
                    page=page,
                    target=target,
                    catalog_manifests=catalog_manifests,
                    operations=operations,
                    extension_validation=extension_validation,
                    collections=collections,
                    operation_ids=operation_ids,
                    rule_ids=rule_ids,
                    exclude=exclude,
                )
                return await services.exploration.validate_document(request)

            return await _invoke(services, operation)

        async def validate_documents(
            workspace_id: str,
            documents: tuple[BatchValidationItem, ...],
            target: CatalogRefId | None = None,
            catalog_manifests: tuple[FileRef, ...] = (),
            operations: Literal["off", "auto", "selected"] | None = None,
            extension_validation: Literal["off", "report", "enforce"] | None = None,
            collections: Literal["defaults"] | tuple[str, ...] | None = None,
            operation_ids: tuple[str, ...] | None = None,
            rule_ids: tuple[str, ...] | None = None,
            exclude: tuple[str, ...] | None = None,
        ) -> types.CallToolResult:
            """Validate many documents in one captured batch.

            Without target or narrowing fields, behavior matches clean XML batch
            validation: valid documents report counts, invalid documents retain a
            report artifact, and item faults do not affect other items. An item
            ``target`` or batch ``target``/narrowing fields selects extended
            validation: each member adds base_valid, rules_valid, effective_valid,
            per-member rule ``counts`` and stage statuses under ``extension``, and
            a ``detail_ref`` route to a retained full findings report usable with
            pyxsd_explain_issue. Plain clean successes still write no report
            artifact. Active rules run in trusted-local execution with launch
            grants. Schematron batch validation stays in
            pyxsd_schematron_validate_documents.
            """

            async def operation() -> ToolEnvelope:
                request = _operation_request(
                    ValidateDocumentsRequest,
                    workspace_id=workspace_id,
                    documents=documents,
                    target=target,
                    catalog_manifests=catalog_manifests,
                    operations=operations,
                    extension_validation=extension_validation,
                    collections=collections,
                    operation_ids=operation_ids,
                    rule_ids=rule_ids,
                    exclude=exclude,
                )
                return await services.exploration.validate_documents(request)

            return await _invoke(services, operation)

        async def schematron_validate(
            workspace_id: str,
            schema: FileRef,
            document: FileRef,
            resources: Annotated[
                tuple[FileRef, ...],
                Field(
                    description=(
                        "Declared includes, imports, and subordinate documents. "
                        "Undeclared resources are refused; network access is denied."
                    )
                ),
            ] = (),
            phase: Annotated[
                str | None,
                Field(description="Declared phase, or a dynamic #ANY/#ALL/#DEFAULT selector."),
            ] = None,
            parameters: Annotated[
                dict[str, JsonValue],
                Field(
                    description=(
                        "External schema sch:param values: strings, numbers, booleans, "
                        "or arrays; objects and null are rejected."
                    )
                ),
            ]
            | None = None,
            projection: Literal["native-json", "svrl"] = "native-json",
        ) -> types.CallToolResult:
            """Validate one XML document against an ISO Schematron schema.

            Compiles and validates once in a clean worker and projects only the
            native report. A completed document always retains an SVRL artifact;
            projection native-json also returns the deterministic native JSON
            report inline or as a retained artifact. A well-formed document
            with failed assertions is a successful call with outcome.valid false;
            compile, evaluation, policy, resource-limit, and output failures are
            typed faults with no validation artifact.
            """

            async def operation() -> ToolEnvelope:
                validate_paths(
                    [schema.path, document.path, *(ref.path for ref in resources)],
                    services.settings.limits,
                )
                try:
                    request = SchematronValidateRequest(
                        workspace_id=workspace_id,
                        schema=schema,
                        document=document,
                        resources=resources,
                        phase=phase,
                        parameters={} if parameters is None else parameters,
                        projection=projection,
                    )
                except ValidationError as exc:
                    issue = exc.errors(
                        include_input=False, include_context=False, include_url=False
                    )[0]
                    raise ToolError(
                        "invalid_argument", issue["msg"] or "Invalid Schematron request"
                    ) from exc
                return await run_schematron_validation(services.exploration, request)

            return await _invoke(services, operation)

        async def schematron_validate_documents(
            workspace_id: str,
            schema: FileRef,
            documents: Annotated[
                tuple[FileRef, ...],
                Field(
                    description=(
                        "Independent documents validated against the shared schema; "
                        "results keep request order and per-item faults."
                    )
                ),
            ],
            resources: Annotated[
                tuple[FileRef, ...],
                Field(
                    description=(
                        "Declared includes, imports, and subordinate documents shared by "
                        "every item. Undeclared resources are refused; network access is denied."
                    )
                ),
            ] = (),
            phase: Annotated[
                str | None,
                Field(description="Declared phase, or a dynamic #ANY/#ALL/#DEFAULT selector."),
            ] = None,
            parameters: Annotated[
                dict[str, JsonValue],
                Field(
                    description=(
                        "External schema sch:param values: strings, numbers, booleans, "
                        "or arrays; objects and null are rejected."
                    )
                ),
            ]
            | None = None,
            projection: Literal["native-json", "svrl"] = "native-json",
        ) -> types.CallToolResult:
            """Validate many XML documents against one ISO Schematron schema.

            Every document is an independent clean-worker validation. Results
            keep request order: a completed item carries its native outcome and
            exact SVRL/report artifacts, while an item's compile, evaluation,
            resource, policy, or limit failure returns a typed fault without
            changing any other item's verdict. Empty, duplicate, malformed, and
            path-admission failures remain request-wide faults.
            """

            async def operation() -> ToolEnvelope:
                validate_paths(
                    [
                        schema.path,
                        *(ref.path for ref in documents),
                        *(ref.path for ref in resources),
                    ],
                    services.settings.limits,
                )
                try:
                    request = SchematronValidateDocumentsRequest(
                        workspace_id=workspace_id,
                        schema=schema,
                        documents=documents,
                        resources=resources,
                        phase=phase,
                        parameters={} if parameters is None else parameters,
                        projection=projection,
                    )
                except ValidationError as exc:
                    issue = exc.errors(
                        include_input=False, include_context=False, include_url=False
                    )[0]
                    raise ToolError(
                        "invalid_argument", issue["msg"] or "Invalid Schematron request"
                    ) from exc
                return await run_schematron_validation_documents(services.exploration, request)

            return await _invoke(services, operation)

        async def query_document(
            workspace_id: str,
            document: FileRef,
            schema_ref: SchemaRef,
            xpath: Annotated[
                str | None,
                Field(description="XPath 1.0 expression; prefixes must be bound in namespaces."),
            ] = None,
            namespaces: dict[str, str] | None = None,
            result: Literal["summary", "subtree"] = "summary",
            page: Page = _PAGE,
            location: Annotated[
                OccurrenceLocation | None,
                Field(description="Exact occurrence address from a retained issue location."),
            ] = None,
        ) -> types.CallToolResult:
            """Run XPath over a document's schema-bound projection or by location.

            Supply exactly one of xpath or location. XPath runs over the bound
            projection with same-name sibling indexes in location.path; result
            "subtree" returns that occurrence's exact original source bytes:
            base64 data with its byte span and byte_length, not a serialized or
            regenerated XML document, so prefixes, attribute layout, comments,
            and CDATA stay as written. location
            takes a retained issue's location address (path of {name, index}
            steps, optional attribute and source) and resolves that exact
            occurrence without XPath string construction: a match returns its
            node summary (plus attribute value for attribute locations), and
            location_status distinguishes bound/attribute from missing.
            Requires a complete schema closure.
            """

            async def operation() -> ToolEnvelope:
                request = _operation_request(
                    QueryDocumentRequest,
                    workspace_id=workspace_id,
                    document=document,
                    schema_ref=schema_ref,
                    xpath=xpath,
                    namespaces=namespaces or {},
                    result=result,
                    page=page,
                    location=location,
                )
                return _with_discovery(await services.exploration.query_document(request))

            return await _invoke(services, operation)

        async def explain_issue(
            code: str, report: ArtifactRef | None = None, issue_index: int | None = None
        ) -> types.CallToolResult:
            """Explain a validation issue code or retained rule finding.

            With report and issue_index the explanation is checked against the
            retained validation report: a code that disagrees with the actual
            issue is rejected. Reports remain readable after workspace inputs
            are released. For retained extension rule findings (phase
            'extension'), returns the full finding plus guidance, link (spec
            URL), rule provenance, both primary and related locations in
            ``locations``, and a ``query`` location address for
            pyxsd_query_document — all read from the artifact without
            reloading suppliers or re-executing rules.
            """
            request = ExplainIssueRequest(code=code, report=report, issue_index=issue_index)
            return await _invoke(services, lambda: services.exploration.explain_issue(request))

        _register(server, "pyxsd_inspect_schema", inspect_schema, read_only=True)
        _register(server, "pyxsd_find_schema_components", find_schema_components, read_only=True)
        _register(server, "pyxsd_validate_document", validate_document, read_only=True)
        _register(server, "pyxsd_validate_documents", validate_documents, read_only=True)
        _register(server, "pyxsd_schematron_validate", schematron_validate, read_only=True)
        _register(
            server,
            "pyxsd_schematron_validate_documents",
            schematron_validate_documents,
            read_only=True,
        )
        _register(server, "pyxsd_query_document", query_document, read_only=True)
        _register(server, "pyxsd_explain_issue", explain_issue, read_only=True)

        async def export_data(
            workspace_id: str,
            schema_ref: SchemaRef,
            document: FileRef,
            format: str = "pyxsd",
            fidelity: str = "best-effort",
            typed: bool = True,
            always_list: bool = False,
        ) -> types.CallToolResult:
            """Export one XML document under a JSON data format contract.

            format is pyxsd (native), pyxsd-json, parker, badgerfish, or jsonml;
            fidelity is strict or best-effort. typed and always_list are
            native-only options and must keep their defaults for every other
            format. The compiled schema and document are leased in a clean
            worker, and only the JSON-safe data crosses back. Oversized results
            become retained JSON artifacts under the response budget.
            """
            request = ExportDataRequest(
                workspace_id=workspace_id,
                schema_ref=schema_ref,
                document=document,
                format=format,
                fidelity=fidelity,
                typed=typed,
                always_list=always_list,
            )
            return await _invoke(services, lambda: services.conversion.export_data(request))

        async def import_data(
            workspace_id: str,
            schema_ref: SchemaRef,
            data: JsonValue,
            format: str = "pyxsd-json",
            element: str | None = None,
            namespaces: dict[str, str] | None = None,
            fidelity: str = "strict",
            page: Page = _PAGE,
        ) -> types.CallToolResult:
            """Bind JSON-compatible data through the schema's normal instance parser.

            format is pyxsd (native), pyxsd-json, parker, badgerfish, or jsonml;
            fidelity is strict or best-effort. element selects or confirms the
            root with a local, Clark, or EQName spelling. Lexically invalid
            content is an ordinary validation report; malformed containers,
            scalars, tags, and non-finite numbers are typed conversion faults.
            The document itself stays in the worker: only counts and paged
            issues return.
            """
            request = ImportDataRequest(
                workspace_id=workspace_id,
                schema_ref=schema_ref,
                data=data,
                format=format,
                element=element,
                namespaces=namespaces or {},
                fidelity=fidelity,
                page=page,
            )
            return await _invoke(services, lambda: services.conversion.import_data(request))

        async def document_json_schema(
            workspace_id: str,
            schema_ref: SchemaRef,
            format: str = "pyxsd-json",
            element: str | None = None,
            fidelity: str = "strict",
            typed: bool = True,
            always_list: bool = False,
        ) -> types.CallToolResult:
            """Describe a schema's document data contract as JSON Schema.

            The Draft 2020-12 result matches what pyxsd_export_data produces
            and pyxsd_import_data accepts for the selected format and root.
            format is pyxsd (native), pyxsd-json, parker, badgerfish, or jsonml;
            fidelity is strict or best-effort. typed and always_list are
            native-only options and must keep their defaults for every other
            format. This is a structural contract, never full schema validity;
            x-pyxsd-validation lists what JSON Schema cannot express.
            """
            request = DocumentJsonSchemaRequest(
                workspace_id=workspace_id,
                schema_ref=schema_ref,
                format=format,
                element=element,
                fidelity=fidelity,
                typed=typed,
                always_list=always_list,
            )
            return await _invoke(
                services, lambda: services.conversion.document_json_schema(request)
            )

        _register(server, "pyxsd_export_data", export_data, read_only=True)
        _register(server, "pyxsd_import_data", import_data, read_only=True)
        _register(server, "pyxsd_document_json_schema", document_json_schema, read_only=True)

        async def compare_schemas(
            workspace_id: str,
            old_schema: SchemaRef,
            new_schema: SchemaRef,
            corpus: Annotated[
                tuple[FileRef, ...],
                Field(
                    description=(
                        "Optional explicit documents validated under both schemas; count "
                        "capped by the corpus_max_files budget. Mutually exclusive with "
                        "corpus_glob."
                    )
                ),
            ] = (),
            corpus_glob: Annotated[
                str | None,
                Field(
                    description=(
                        "Select corpus documents with a relative POSIX glob (* and ? within "
                        "one segment, ** across segments), e.g. corpus/**/*.xml. Uploaded "
                        "workspace files take precedence; an empty workspace selects from "
                        "the configured source root. Matches are lexical and capped by the "
                        "corpus_files budget."
                    )
                ),
            ] = None,
        ) -> types.CallToolResult:
            """Diff two schemas structurally and optionally check a corpus for impact.

            Identity is path-independent: byte-identical schemas at different
            locations produce an empty diff, and a real edit lists the changed
            components with old/new field values. Corpus documents are
            classified valid/regressed/resolved/invalid, with first-issue
            evidence for regressions and resolutions. Select a corpus either
            explicitly or with corpus_glob; the reply reports the glob and
            match count when selection was used.
            """
            from .services.comparison import CompareSchemasRequest

            request = CompareSchemasRequest(
                workspace_id=workspace_id,
                old_schema=old_schema,
                new_schema=new_schema,
                corpus=corpus,
                corpus_glob=corpus_glob,
            )

            async def operation() -> ToolEnvelope:
                return ToolEnvelope(data=await services.comparison.compare(request))

            return await _invoke(services, operation)

        _register(server, "pyxsd_compare_schemas", compare_schemas, read_only=True)

    if "execution" in services.settings.enabled_groups:

        async def preview_transform(
            workspace_id: str,
            transform: SkipValidation[TransformSpec],
            document: FileRef | None = None,
            source_schema: SchemaRef | None = None,
            target_schema: SchemaRef | None = None,
        ) -> types.CallToolResult:
            """Preview a transform with optional target validation.

            Python and pipeline recipes require a document and a source schema.
            XSLT runs in a clean worker and can invoke a template without a document.
            """

            async def operation() -> ToolEnvelope:
                # Keep the advertised schema, but validate decoded recipes here
                # so wire arrays use JSON rules and faults reach the envelope.
                spec = normalize_transform(transform, Limits())
                try:
                    request = PreviewTransformRequest(
                        workspace_id=workspace_id,
                        document=document,
                        source_schema=source_schema,
                        target_schema=target_schema,
                        transform=spec,
                    )
                except ValidationError as exc:
                    issue = exc.errors(
                        include_input=False, include_context=False, include_url=False
                    )[0]
                    raise ToolError("invalid_argument", issue["msg"]) from exc
                record = await services.previews.preview(workspace_id, request)
                if isinstance(record, ToolEnvelope):
                    return record
                return ToolEnvelope(data=record.model_dump(mode="json"))

            return await _invoke(services, operation)

        _register(server, "pyxsd_preview_transform", preview_transform, read_only=False)

    if services.settings.pydantic:

        async def inspect_model(
            workspace_id: str,
            schema_ref: SchemaRef,
            element: Annotated[
                str,
                Field(
                    description=(
                        "Root element to project: Clark notation ({namespace}name) is exact; a "
                        "bare local name works when it matches exactly one global element "
                        "(ambiguity lists candidates)."
                    )
                ),
            ],
            path: tuple[str, ...] = (),
        ) -> types.CallToolResult:
            """Project JSON Schema (optional Pydantic model) for a declaration.

            element accepts the component IDs returned by schema inspection
            (element:{namespace}name) or a bare local name when unambiguous;
            path steps select nested declarations and use Clark names. Roots
            with mixed content or repeated composites cannot be projected by
            the pydantic integration; scope a path to a projectable leaf.
            """
            request = InspectModelRequest(
                workspace_id=workspace_id, schema_ref=schema_ref, element=element, path=path
            )
            return await _invoke(services, lambda: services.models.inspect_model(request))

        async def validate_data(
            workspace_id: str,
            schema_ref: SchemaRef,
            element: str,
            data: JsonValue,
            path: tuple[str, ...] = (),
            namespaces: dict[str, str] | None = None,
            base_uri: str | None = None,
        ) -> types.CallToolResult:
            """Validate JSON data against a projected declaration's JSON Schema.

            Uses the same element/path resolution as inspect_model (Clark
            notation exact, bare local names when unambiguous) and reports
            structured errors for mismatched data.
            """
            request = ValidateDataRequest(
                workspace_id=workspace_id,
                schema_ref=schema_ref,
                element=element,
                path=path,
                data=data,
                namespaces={} if namespaces is None else dict(namespaces),
                base_uri=base_uri,
            )
            return await _invoke(services, lambda: services.models.validate_data(request))

        _register(server, "pyxsd_inspect_model", inspect_model, read_only=True)
        _register(server, "pyxsd_validate_data", validate_data, read_only=True)

    if services.arrow_available:

        async def preview_records(
            workspace_id: str,
            schema_ref: SchemaRef,
            document: FileRef,
            element: str,
            path: tuple[str, ...] = (),
            selector: str | None = None,
            namespaces: dict[str, str] | None = None,
            columns: dict[str, FieldSourceSpec] | None = None,
            exact_count: bool = True,
        ) -> types.CallToolResult:
            """Project a document's records to an Arrow table for inspection.

            element/path select the record root (same resolution rules as
            inspect_model); columns map record fields to XPath selectors. The
            preview is bounded and never writes dataset files.
            """
            request = PreviewRecordsRequest(
                workspace_id=workspace_id,
                schema_ref=schema_ref,
                document=document,
                element=element,
                path=path,
                selector=selector,
                namespaces=namespaces or {},
                columns=columns,
                exact_count=exact_count,
            )
            return await _invoke(services, lambda: services.records.preview_records(request))

        _register(server, "pyxsd_preview_records", preview_records, read_only=True)

        async def export_records(
            workspace_id: str,
            schema_ref: SchemaRef,
            documents: tuple[FileRef, ...],
            element: str,
            path: tuple[str, ...] = (),
            selector: str | None = None,
            namespaces: dict[str, str] | None = None,
            columns: dict[str, FieldSourceSpec] | None = None,
            format: Literal["parquet", "dataset"] = "parquet",
        ) -> types.CallToolResult:
            """Export projected records from many documents as retained artifacts.

            Same projection options as preview_records, but writes parquet
            or a dataset layout for the supplied documents and returns
            artifact references for reading via pyxsd_read_artifact.
            """
            request = ExportRecordsRequest(
                workspace_id=workspace_id,
                schema_ref=schema_ref,
                documents=documents,
                element=element,
                path=path,
                selector=selector,
                namespaces=namespaces or {},
                columns=columns,
                format=format,
            )

            async def operation() -> ToolEnvelope:
                return ToolEnvelope(data=await services.records.export_records(request))

            return await _invoke(services, operation)

        _register(server, "pyxsd_export_records", export_records, read_only=False)

    if workspaces:

        async def manage_workspace(
            action: Literal["create", "list", "release"],
            workspace_id: str | None = None,
        ) -> types.CallToolResult:
            """Create, list, or release session workspaces.

            Workspaces hold uploaded inputs only; release removes those inputs
            but never deletes retained artifacts. An empty workspace with a
            configured --source-root captures referenced files directly from
            that tree instead.
            """
            request = ManageWorkspaceRequest(action=action, workspace_id=workspace_id)

            async def operation() -> ToolEnvelope:
                if request.action == "create":
                    workspace = await services.inputs.create()
                    return ToolEnvelope(data=workspace.__dict__)
                if request.action == "list":
                    items = await services.inputs.list()
                    return ToolEnvelope(data={"workspaces": [item.__dict__ for item in items]})
                if request.workspace_id is None:
                    raise ToolError("invalid_argument", "Release requires a workspace ID")
                await services.inputs.release(request.workspace_id)
                return ToolEnvelope(data={"released": request.workspace_id})

            return await _invoke(services, operation)

        async def put_files(
            workspace_id: str,
            files: tuple[InlineFile, ...],
        ) -> types.CallToolResult:
            """Atomically add or replace uploaded files in a workspace.

            Supplied paths are written and omitted files are retained. The
            reply carries the new generation and the full merged manifest. An
            empty files list is a no-op that returns the current manifest.
            """
            request = PutFilesRequest(workspace_id=workspace_id, files=files)

            async def operation() -> ToolEnvelope:
                await services.inputs.put_files(request.workspace_id, request.files)
                capture = await services.inputs.manifest(request.workspace_id)
                return ToolEnvelope(
                    data={
                        "workspace_id": capture.workspace_id,
                        "generation": capture.generation,
                        "files": [
                            {"path": item.path, "digest": item.digest, "size": item.size}
                            for item in capture.files
                        ],
                    }
                )

            return await _invoke(services, operation)

        _register(
            server, "pyxsd_manage_workspace", manage_workspace, read_only=False, destructive=True
        )
        _register(server, "pyxsd_put_files", put_files, read_only=False)

    async def list_artifacts(
        limit: int | None = None, cursor: str | None = None
    ) -> types.CallToolResult:
        """List retained artifacts (reports, exports, oversized responses).

        Ordered oldest-first; use envelope page.next_cursor for continuation,
        including when the listing spills. An omitted limit uses the configured
        page_items default when resource limits are enabled and is unlimited
        otherwise. Every entry carries the id, digest, media type, size, and
        local path needed for ranged reads.
        """
        request = ListArtifactsRequest(limit=limit, cursor=cursor)

        async def operation() -> ToolEnvelope:
            after = _decode_after(request.cursor)
            refs, next_after = await services.outputs.list(after=after, limit=request.limit)
            wire = [_artifact(item) for item in refs]
            return ToolEnvelope(
                data={"artifacts": [item.model_dump(mode="json") for item in wire]},
                page=PageResult(
                    returned=len(refs),
                    next_cursor=_encode_after(next_after),
                    truncated=next_after is not None,
                    total=None,
                ),
            )

        return await _invoke(services, operation)

    async def delete_artifact(artifact_id: str) -> types.CallToolResult:
        """Delete one retained artifact by id.

        Destructive: the artifact's bytes are removed. Session inputs and
        other artifacts are untouched.
        """
        request = DeleteArtifactRequest(artifact_id=artifact_id)

        async def operation() -> ToolEnvelope:
            await services.outputs.delete(request.artifact_id)
            return ToolEnvelope(data={"deleted": request.artifact_id})

        return await _invoke(services, operation)

    async def read_artifact(
        artifact_id: str,
        offset: Annotated[int, Field(description="Byte offset into the artifact.", ge=0)] = 0,
        length: Annotated[
            int | None,
            Field(
                description=(
                    "Bytes to read; the base64 reply must fit the response budget, so request "
                    "a smaller range instead of expecting a spill. Omit to use the configured "
                    "artifact_read_bytes default, or read through EOF when limits are disabled."
                )
            ),
        ] = None,
    ) -> types.CallToolResult:
        """Read an exact bounded byte range of a retained artifact as base64.

        Returns the range plus its actual length and the artifact's total size,
        digest, media type, and local path. Length can be smaller than requested
        at end of file. An omitted length uses artifact_read_bytes when resource
        limits are enabled and reads through EOF otherwise. Ranges that would
        exceed the response budget fault with response_limit rather than
        spilling into another artifact; page large reads with offset/length.
        Artifacts survive workspace release.
        """
        request = ReadArtifactRequest(artifact_id=artifact_id, offset=offset, length=length)

        async def operation() -> ToolEnvelope:
            reference, content = await services.outputs.read_with_ref(
                request.artifact_id, offset=request.offset, length=request.length
            )
            ref = _artifact(reference)
            return ToolEnvelope(
                data={
                    "encoding": "base64",
                    "data": base64.b64encode(content).decode("ascii"),
                    "path": ref.path,
                    "media_type": ref.media_type,
                    "digest": ref.digest,
                    "size": ref.size,
                    "offset": request.offset,
                    "length": len(content),
                },
                artifacts=[ref],
            )

        # Byte-range reads never spill into a second artifact: an oversized
        # range faults with response_limit and asks for a smaller length.
        return await _invoke(services, operation, spill=False)

    _register(server, "pyxsd_list_artifacts", list_artifacts, read_only=True)
    _register(server, "pyxsd_delete_artifact", delete_artifact, read_only=False, destructive=True)
    _register(server, "pyxsd_read_artifact", read_artifact, read_only=True)

    from .pipeline_tools import register_pipeline_tools

    register_pipeline_tools(server, services)
    register_operation_tools(server, services)


def _operation_request(model: type[WireModel], **kwargs: Any) -> Any:
    try:
        return model(**kwargs)
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_context=False, include_url=False)[0]
        raise ToolError("invalid_argument", str(issue["msg"])) from exc


def register_operation_tools(server: "MCPServer", services: "Services") -> None:
    from .contracts import Page, SchemaRef
    from .services.operations import (
        CallOperationRequest,
        DescribeOperationsRequest,
    )

    if "exploration" not in services.settings.enabled_groups:
        return

    async def describe_operations(
        target: CatalogRefId | None = None,
        schema_ref: SchemaRef | None = None,
        workspace_id: str | None = None,
        document: FileRef | None = None,
        select: str | None = None,
        pointers: tuple[str, ...] = (),
        catalog_manifests: tuple[FileRef, ...] = (),
        catalog_overrides: CatalogOverrides = (),
        operations: Literal["off", "auto", "selected"] | None = None,
        extension_validation: Literal["off", "report", "enforce"] | None = None,
        collections: Literal["defaults"] | tuple[str, ...] | None = None,
        operation_ids: tuple[str, ...] | None = None,
        rule_ids: tuple[str, ...] | None = None,
        exclude: tuple[str, ...] | None = None,
        page: Page = _PAGE,
    ) -> types.CallToolResult:
        """Describe published operations, rules, claims and remediation.

        Accepts a catalog schema/format target (or a workspace schema matched
        by schema_ref) for static inspection without importing supplier code,
        or a captured document with select/pointers for the actual winning
        declarations on the selected occurrences. Request policy fields can
        narrow launch settings; grants are launch configuration only.
        """

        async def operation() -> ToolEnvelope:
            request = _operation_request(
                DescribeOperationsRequest,
                target=target,
                schema_ref=schema_ref,
                workspace_id=workspace_id,
                document=document,
                select=select,
                pointers=pointers,
                catalog_manifests=catalog_manifests,
                catalog_overrides=catalog_overrides,
                operations=operations,
                extension_validation=extension_validation,
                collections=collections,
                operation_ids=operation_ids,
                rule_ids=rule_ids,
                exclude=exclude,
                page=page,
            )
            return await services.operations.describe_operations(request)

        return await _invoke(services, operation)

    async def call_operation(
        operation_id: str,
        document: FileRef,
        workspace_id: str | None = None,
        target: CatalogRefId | None = None,
        schema_ref: SchemaRef | None = None,
        select: str | None = None,
        pointers: tuple[str, ...] = (),
        arguments: dict[str, JsonValue] | None = None,
        many: bool = False,
        catalog_manifests: tuple[FileRef, ...] = (),
        catalog_overrides: CatalogOverrides = (),
        operations: Literal["off", "auto", "selected"] | None = None,
        extension_validation: Literal["off", "report", "enforce"] | None = None,
        collections: Literal["defaults"] | tuple[str, ...] | None = None,
        operation_ids: tuple[str, ...] | None = None,
        rule_ids: tuple[str, ...] | None = None,
        exclude: tuple[str, ...] | None = None,
        page: Page = _PAGE,
    ) -> types.CallToolResult:
        """Invoke one published operation on selected occurrences of a document.

        operation_id must come from a prior description. select names XML
        elements with Clark names; pointers gives ordered native RFC 6901
        pointers. many must be true to run over zero or multiple matches;
        otherwise exactly one occurrence is required. Structured arguments
        are checked against the advertised contract. Results preserve order,
        exact locations, revisions and item-level failures, with bounded paging.
        """

        async def operation() -> ToolEnvelope:
            request = _operation_request(
                CallOperationRequest,
                workspace_id=workspace_id,
                target=target,
                schema_ref=schema_ref,
                document=document,
                select=select,
                pointers=pointers,
                operation_id=operation_id,
                arguments={} if arguments is None else arguments,
                many=many,
                catalog_manifests=catalog_manifests,
                catalog_overrides=catalog_overrides,
                operations=operations,
                extension_validation=extension_validation,
                collections=collections,
                operation_ids=operation_ids,
                rule_ids=rule_ids,
                exclude=exclude,
                page=page,
            )
            return await services.operations.call_operation(request)

        return await _invoke(services, operation)

    _register(server, "pyxsd_describe_operations", describe_operations, read_only=True)
    _register(server, "pyxsd_call_operation", call_operation, read_only=True)
