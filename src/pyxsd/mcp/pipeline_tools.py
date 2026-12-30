"""SDK registrations for the D6 pipeline tools.

These tools are deliberately distinct from the trusted transform recipes:
request models carry only workspace files, canonical catalog identities,
association settings, and logical output names. Replies are shared
``ToolEnvelope`` values rendered by the existing ``_invoke`` path.
"""

from typing import TYPE_CHECKING, Annotated, Any, Literal

from mcp import types
from pydantic import Field, JsonValue, ValidationError

from .contracts import FileRef, Page, ToolEnvelope, WireModel
from .errors import ToolError
from .pipeline_contracts import (
    CatalogOverrides,
    FormatCatalogId,
    OutputName,
    ProfileCatalogId,
    RouteId,
    TransformCatalogId,
)
from .pipeline_service import (
    CatalogFetchRequest,
    CatalogKindValue,
    CatalogLockRequest,
    CatalogRecordsRequest,
    CatalogRefId,
    CatalogVerifyRequest,
    FormulaCatalogId,
    HintModeValue,
    PipelineCompileRequest,
    PipelineInspectRequest,
    PipelineRoutesRequest,
    PipelineRunRequest,
    ProviderCatalogId,
    ProvidersRequest,
)

if TYPE_CHECKING:
    from mcp.server import MCPServer

    from .server import Services

_PAGE = Page()


def _request(model: type[WireModel], **kwargs: Any) -> Any:
    try:
        return model(**kwargs)
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_context=False, include_url=False)[0]
        raise ToolError("invalid_argument", str(issue["msg"])) from exc


def register_pipeline_tools(server: "MCPServer", services: "Services") -> None:
    from .tools import _invoke, _register

    if "exploration" in services.settings.enabled_groups:

        async def catalog_records(
            workspace_id: str,
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
            action: Literal["list", "show"] = "list",
            kind: CatalogKindValue | None = None,
            ref: CatalogRefId | None = None,
            operations: Literal["off", "auto", "selected"] | None = None,
            extension_validation: Literal["off", "report", "enforce"] | None = None,
            collections: Literal["defaults"] | tuple[str, ...] | None = None,
            operation_ids: tuple[str, ...] | None = None,
            rule_ids: tuple[str, ...] | None = None,
            exclude: tuple[str, ...] | None = None,
            page: Page = _PAGE,
        ) -> types.CallToolResult:
            """List catalog records or show one canonical record.

            Reads installed catalog records and manifests uploaded to the
            workspace, filters by kind when given, and pages list replies with
            page.next_cursor. A show reply carries the same record projection
            as the CLI, plus discovery metadata for schema/format method
            inspection without loading supplier code.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.catalog_records(
                    _request(
                        CatalogRecordsRequest,
                        workspace_id=workspace_id,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        action=action,
                        kind=kind,
                        ref=ref,
                        operations=operations,
                        extension_validation=extension_validation,
                        collections=collections,
                        operation_ids=operation_ids,
                        rule_ids=rule_ids,
                        exclude=exclude,
                        page=page,
                    )
                )

            return await _invoke(services, operation)

        _register(server, "pyxsd_catalog_records", catalog_records, read_only=True)

        async def providers(
            workspace_id: str,
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
            action: Literal["list", "show"] = "list",
            ref: ProviderCatalogId | None = None,
            page: Page = _PAGE,
        ) -> types.CallToolResult:
            """List catalog providers with probes, or show one provider.

            The built-in XSLT provider probes from this server; every other
            catalog provider reports unavailable with its remediation until
            trusted execution is enabled. Probes never execute transforms.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.providers(
                    _request(
                        ProvidersRequest,
                        workspace_id=workspace_id,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        action=action,
                        ref=ref,
                        page=page,
                    )
                )

            return await _invoke(services, operation)

        _register(server, "pyxsd_providers", providers, read_only=True)

        async def pipeline_inspect(
            workspace_id: str,
            document: FileRef,
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
            source_format: FormatCatalogId | None = None,
            hints: HintModeValue | None = None,
            group: Annotated[
                str | None,
                Field(description="Association group selection; inspected evidence only."),
            ] = None,
            allow_document_catalogs: bool = False,
            document_base_uri: Annotated[
                str | None,
                Field(description="Document base URI when the source supplies none."),
            ] = None,
            operations: Literal["off", "auto", "selected"] | None = None,
            extension_validation: Literal["off", "report", "enforce"] | None = None,
            collections: Literal["defaults"] | tuple[str, ...] | None = None,
            operation_ids: tuple[str, ...] | None = None,
            rule_ids: tuple[str, ...] | None = None,
            exclude: tuple[str, ...] | None = None,
        ) -> types.CallToolResult:
            """Inspect a document's format candidates and D5 associations.

            Read-only: association evidence is reported with zero
            associated-resource reads, no document output is written, and
            an ambiguous format is returned as candidates rather than a
            fault. Hints accept only off or inspect here.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.inspect(
                    _request(
                        PipelineInspectRequest,
                        workspace_id=workspace_id,
                        document=document,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        source_format=source_format,
                        hints=hints,
                        group=group,
                        allow_document_catalogs=allow_document_catalogs,
                        document_base_uri=document_base_uri,
                        operations=operations,
                        extension_validation=extension_validation,
                        collections=collections,
                        operation_ids=operation_ids,
                        rule_ids=rule_ids,
                        exclude=exclude,
                    )
                )

            return await _invoke(services, operation)

        _register(server, "pyxsd_pipeline_inspect", pipeline_inspect, read_only=True)

        async def pipeline_routes(
            workspace_id: str,
            document: FileRef,
            target_format: FormatCatalogId,
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
            source_format: FormatCatalogId | None = None,
            profile: ProfileCatalogId | None = None,
            formula: FormulaCatalogId | None = None,
            hints: HintModeValue | None = None,
            group: Annotated[
                str | None,
                Field(description="Association group selection for enabled hints."),
            ] = None,
            allow_document_catalogs: bool = False,
            document_base_uri: Annotated[
                str | None,
                Field(description="Document base URI; it feeds the route identity."),
            ] = None,
            operations: Literal["off", "auto", "selected"] | None = None,
            extension_validation: Literal["off", "report", "enforce"] | None = None,
            collections: Literal["defaults"] | tuple[str, ...] | None = None,
            operation_ids: tuple[str, ...] | None = None,
            rule_ids: tuple[str, ...] | None = None,
            exclude: tuple[str, ...] | None = None,
        ) -> types.CallToolResult:
            """Enumerate available and blocked typed routes to a target.

            Read-only: no transform executes and no document output is
            written. Disabled and fragment-only stylesheet candidates stay
            visible as blocked routes with their remediation. A formula
            constrains discovery by its ports, profile, resources,
            requirements, and guarantees; every direct and indirect candidate
            remains visible, and formula responses include the core setup
            report projected with the same models as the CLI and Python API.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.routes(
                    _request(
                        PipelineRoutesRequest,
                        workspace_id=workspace_id,
                        document=document,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        source_format=source_format,
                        target_format=target_format,
                        profile=profile,
                        formula=formula,
                        hints=hints,
                        group=group,
                        allow_document_catalogs=allow_document_catalogs,
                        document_base_uri=document_base_uri,
                        operations=operations,
                        extension_validation=extension_validation,
                        collections=collections,
                        operation_ids=operation_ids,
                        rule_ids=rule_ids,
                        exclude=exclude,
                    )
                )

            return await _invoke(services, operation)

        _register(server, "pyxsd_pipeline_routes", pipeline_routes, read_only=True)

        async def pipeline_compile(
            workspace_id: str,
            document: FileRef,
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
            profile: ProfileCatalogId | None = None,
            hints: HintModeValue | None = None,
            group: Annotated[
                str | None,
                Field(description="Association group selection for enabled hints."),
            ] = None,
            allow_document_catalogs: bool = False,
            document_base_uri: Annotated[
                str | None,
                Field(description="Document base URI for association resolution."),
            ] = None,
            operations: Literal["off", "auto", "selected"] | None = None,
            extension_validation: Literal["off", "report", "enforce"] | None = None,
            collections: Literal["defaults"] | tuple[str, ...] | None = None,
            operation_ids: tuple[str, ...] | None = None,
            rule_ids: tuple[str, ...] | None = None,
            exclude: tuple[str, ...] | None = None,
        ) -> types.CallToolResult:
            """Compile a profile or document association program to a plan.

            Read-only: the reply is the bounded plan projection with the
            same node identities as the CLI and Python surfaces. Pass a
            profile, or additive/document hints for the document program.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.compile(
                    _request(
                        PipelineCompileRequest,
                        workspace_id=workspace_id,
                        document=document,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        profile=profile,
                        hints=hints,
                        group=group,
                        allow_document_catalogs=allow_document_catalogs,
                        document_base_uri=document_base_uri,
                        operations=operations,
                        extension_validation=extension_validation,
                        collections=collections,
                        operation_ids=operation_ids,
                        rule_ids=rule_ids,
                        exclude=exclude,
                    )
                )

            return await _invoke(services, operation)

        _register(server, "pyxsd_pipeline_compile", pipeline_compile, read_only=True)

    if "workspaces" in services.settings.enabled_groups:

        async def catalog_fetch(
            workspace_id: str,
            refs: tuple[CatalogRefId, ...],
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
            allow_network: Annotated[
                bool,
                Field(
                    description=(
                        "Permit HTTPS retrieval of remote resources on a cache miss. "
                        "Without it, only local and already-cached resources are served."
                    )
                ),
            ] = False,
        ) -> types.CallToolResult:
            """Fetch catalog resources into the verified session cache.

            This is the one explicit-fetch tool: it is the only pipeline
            tool that may touch the network, and only when allow_network
            is true. Fetched bytes are pin-verified before caching.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.catalog_fetch(
                    _request(
                        CatalogFetchRequest,
                        workspace_id=workspace_id,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        refs=refs,
                        allow_network=allow_network,
                    )
                )

            return await _invoke(services, operation)

        _register(
            server,
            "pyxsd_catalog_fetch",
            catalog_fetch,
            read_only=False,
            open_world=True,
        )

        async def catalog_verify(
            workspace_id: str,
            refs: tuple[CatalogRefId, ...],
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
        ) -> types.CallToolResult:
            """Verify catalog resources offline against their pins.

            Read-only and network-free: remote resources are served only
            from the verified cache populated by an earlier explicit
            fetch; local resources are re-read and digest-checked.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.catalog_verify(
                    _request(
                        CatalogVerifyRequest,
                        workspace_id=workspace_id,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        refs=refs,
                    )
                )

            return await _invoke(services, operation)

        _register(server, "pyxsd_catalog_verify", catalog_verify, read_only=True)

        async def catalog_lock(
            workspace_id: str,
            action: Literal["create", "verify", "update"],
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
            profile: ProfileCatalogId | None = None,
            formula: FormulaCatalogId | None = None,
            transform_ids: Annotated[
                tuple[TransformCatalogId, ...],
                Field(
                    description=(
                        "Ordered discovered transform route for a formula lock; "
                        "required when the formula has multiple discovered routes."
                    )
                ),
            ] = (),
            refs: tuple[CatalogRefId, ...] = (),
            lock_json: Annotated[
                JsonValue,
                Field(
                    description=(
                        "Lock document from a create/update reply (text or parsed "
                        "object) or its catalog-lock artifact; required for verify/update."
                    )
                ),
            ] = None,
            operations: Literal["off", "auto", "selected"] | None = None,
            extension_validation: Literal["off", "report", "enforce"] | None = None,
            collections: Literal["defaults"] | tuple[str, ...] | None = None,
            operation_ids: tuple[str, ...] | None = None,
            rule_ids: tuple[str, ...] | None = None,
            exclude: tuple[str, ...] | None = None,
        ) -> types.CallToolResult:
            """Create, verify, or update a version-1 catalog lock as an artifact.

            Create locks a profile plus the named resources, or a formula's
            exact discovered transform route (pass transform_ids when the
            formula has more than one discovered route) with its selected
            closure. Verify is offline, never probes an installed tool, and
            reports leaf changes or a lock-stale fault; update re-records the
            same selection. Locks are returned as retained artifacts and
            inline lock_json, never as host file paths.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.catalog_lock(
                    _request(
                        CatalogLockRequest,
                        workspace_id=workspace_id,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        action=action,
                        profile=profile,
                        formula=formula,
                        transform_ids=transform_ids,
                        refs=refs,
                        lock_json=lock_json,
                        operations=operations,
                        extension_validation=extension_validation,
                        collections=collections,
                        operation_ids=operation_ids,
                        rule_ids=rule_ids,
                        exclude=exclude,
                    )
                )

            return await _invoke(services, operation)

        _register(server, "pyxsd_catalog_lock", catalog_lock, read_only=False)

        async def pipeline_run(
            workspace_id: str,
            document: FileRef,
            outputs: Annotated[
                tuple[OutputName, ...],
                Field(
                    description=(
                        "Logical output names; each becomes a retained artifact. "
                        "No host destination paths are accepted."
                    )
                ),
            ],
            catalog_manifests: tuple[FileRef, ...] = (),
            catalog_overrides: CatalogOverrides = (),
            source_format: FormatCatalogId | None = None,
            target_format: FormatCatalogId | None = None,
            profile: ProfileCatalogId | None = None,
            formula: FormulaCatalogId | None = None,
            route_id: RouteId | None = None,
            transform_ids: Annotated[
                tuple[TransformCatalogId, ...],
                Field(
                    description=("Exact ordered transform chain; mutually exclusive with route_id.")
                ),
            ] = (),
            hints: HintModeValue | None = None,
            group: Annotated[
                str | None,
                Field(description="Association group selection for enabled hints."),
            ] = None,
            allow_document_catalogs: bool = False,
            document_base_uri: Annotated[
                str | None,
                Field(description="Document base URI; must match the routes call."),
            ] = None,
            operations: Literal["off", "auto", "selected"] | None = None,
            extension_validation: Literal["off", "report", "enforce"] | None = None,
            collections: Literal["defaults"] | tuple[str, ...] | None = None,
            operation_ids: tuple[str, ...] | None = None,
            rule_ids: tuple[str, ...] | None = None,
            exclude: tuple[str, ...] | None = None,
        ) -> types.CallToolResult:
            """Run one selected route or exact transform chain, returning artifacts.

            Pass exactly one of route_id (from pyxsd_pipeline_routes under
            identical settings) or a nonempty ordered transform_ids chain.
            A formula can constrain a route ID lookup; it need not be
            repeated when a formula route ID is supplied. Built-in chains
            execute in the clean worker. Routes needing external providers
            run only through trusted-local execution: with that backend
            disabled they stay blocked with the same route ID and remediation,
            never substituted, and include the core setup report. Outputs are
            retained artifacts, never host paths.
            """

            async def operation() -> ToolEnvelope:
                return await services.pipeline.run(
                    _request(
                        PipelineRunRequest,
                        workspace_id=workspace_id,
                        document=document,
                        catalog_manifests=catalog_manifests,
                        catalog_overrides=catalog_overrides,
                        source_format=source_format,
                        target_format=target_format,
                        profile=profile,
                        route_id=route_id,
                        transform_ids=transform_ids,
                        formula=formula,
                        outputs=outputs,
                        hints=hints,
                        group=group,
                        allow_document_catalogs=allow_document_catalogs,
                        document_base_uri=document_base_uri,
                        operations=operations,
                        extension_validation=extension_validation,
                        collections=collections,
                        operation_ids=operation_ids,
                        rule_ids=rule_ids,
                        exclude=exclude,
                    )
                )

            return await _invoke(services, operation)

        _register(server, "pyxsd_pipeline_run", pipeline_run, read_only=False)
