"""Compose XInclude in a clean worker over an admitted input capture."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
from collections.abc import Iterator, Mapping
from contextlib import AsyncExitStack, contextmanager
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal, cast
from urllib.parse import quote, unquote, urlsplit

from pydantic import JsonValue
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation
from pyxsd.xinclude import (
    AuthorizedResource,
    OccurrenceOrigin,
    ResourceRequest,
    ResourceStream,
    ResourceUnavailable,
    Source,
    XIncludeError,
    XIncludeLimits,
    compose,
    inspect,
)
from pyxsd.xml_policy import XmlParserPolicy

from .captures import InputPolicyError, InputResourcePolicy
from .contracts import ArtifactRef, FileRef, Page, SchemaRef, ToolEnvelope, WireModel
from .errors import ToolError
from .execution import capture_candidate
from .redaction import redact_xslt_json
from .worker_protocol import XIncludeOperation
from .workers import capture_from_wire, capture_to_wire

if TYPE_CHECKING:
    from .cache import SchemaCache
    from .services.exploration import ExplorationService

_PREFIX = "file:///workspace/"
_ENCODED_SEPARATOR = re.compile(r"%2f|%5c", re.IGNORECASE)
_REPORT = "report.json"


class XIncludeRequest(WireModel):
    workspace_id: str
    action: Literal["inspect", "compose"]
    version: Literal["1.0", "1.1"]
    document: FileRef
    schema_ref: SchemaRef | None = None
    page: Page


class _CaptureReader:
    def __init__(self, policy: InputResourcePolicy) -> None:
        self.policy = policy

    def authorize(self, request: ResourceRequest) -> AuthorizedResource:
        parsed = urlsplit(request.uri)
        if (
            not request.uri.startswith(_PREFIX)
            or parsed.query
            or _ENCODED_SEPARATOR.search(parsed.path)
            or ".." in unquote(urlsplit(request.href).path).split("/")
        ):
            raise ResourceUnavailable("Resource is outside the captured namespace")
        path = unquote(parsed.path)
        try:
            relative = self.policy._path(path, None)
        except InputPolicyError as exc:
            raise ResourceUnavailable("Resource is outside the captured namespace") from exc
        uri = _PREFIX + quote(relative)
        return AuthorizedResource(uri, uri, mapping=path)

    @contextmanager
    def open(self, grant: AuthorizedResource) -> Iterator[ResourceStream]:
        assert grant.mapping is not None
        resource = self.policy.read(grant.mapping, base=None, purpose="instance")
        with BytesIO(resource.content) as stream:
            yield ResourceStream(stream)


def _location(
    location: IssueLocation | None, digests: Mapping[str, str] | None = None
) -> JsonValue:
    if location is None:
        return None
    source = location.source
    if source and source.startswith(_PREFIX):
        source = unquote(source.removeprefix(_PREFIX))
    result: dict[str, JsonValue] = {
        "source": source,
        "path": cast(JsonValue, [asdict(step) for step in location.path]),
        "attribute": location.attribute,
    }
    if digests is not None and source is not None and source in digests:
        result["digest"] = digests[source]
    return result


def _origin(origin: OccurrenceOrigin | None, digests: Mapping[str, str] | None = None) -> JsonValue:
    if origin is None:
        return None
    return {
        "source_location": _location(origin.source_location, digests),
        "chain": [_location(site, digests) for site in origin.chain],
        "generated": origin.generated,
    }


def _stage_report(directory: str, report: dict[str, JsonValue], limit: int | None) -> None:
    remaining = limit
    with (Path(directory) / _REPORT).open("xb") as stream:
        for chunk in json.JSONEncoder().iterencode(report):
            data = chunk.encode()
            if remaining is not None:
                remaining -= len(data)
                if remaining < 0:
                    raise ToolError("output_limit", "Validation report exceeds its output budget")
            stream.write(data)


def _site(site: object) -> JsonValue:
    from pyxsd.xinclude import IncludeSite

    assert isinstance(site, IncludeSite)
    text = site.href
    if text is not None:
        try:
            parsed = urlsplit(text)
            if parsed.netloc and "@" in parsed.netloc:
                parsed = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1])
            text = parsed._replace(query="").geturl()
        except ValueError:
            text = None
    return {
        "location": _location(site.location),
        "href": text,
        "parse": site.parse,
        "xpointer": site.xpointer,
        "fragid": site.fragid,
        "has_fallback": site.has_fallback,
        "conditional_on": [_location(location) for location in site.conditional_on],
        "issues": list(site.issues),
    }


def execute_xinclude(
    operation: XIncludeOperation,
    cache: SchemaCache,
    processor_version: str,
) -> dict[str, JsonValue]:
    from .worker_main import _for_schema, _page, _raise_operational, require_complete_schema

    capture = capture_from_wire(operation.capture)
    policy = InputResourcePolicy(capture, cache.limits)
    default = XIncludeLimits()
    limits = XIncludeLimits(
        max_output_bytes=min(
            default.max_output_bytes,
            cache.limits.output_bytes or default.max_output_bytes,
            # The clean worker carries the bytes as a bounded base64 field.
            (cache.limits.result_bytes or default.max_output_bytes) // 2 or 1,
        )
    )
    xml_policy = XmlParserPolicy.strict()
    first = operation.offset
    count = operation.limit or cache.limits.page_items
    last = None if count is None else first + count
    try:
        data = policy.read(operation.document.path, base=None, purpose="instance")
        source = Source(data.content, _PREFIX + quote(operation.document.path))
        if operation.action == "inspect":
            sites = inspect(
                source,
                version=operation.version,
                xml_policy=xml_policy,
                xml_limits=policy.tree_limits,
                limits=limits,
            )
            batch = [_site(site) for site in sites[first:last]]
            return {"sites": redact_xslt_json(batch), "page": _page(len(sites), first, len(batch))}
        result = compose(
            source,
            version=operation.version,
            reader=_CaptureReader(policy),
            xml_policy=xml_policy,
            xml_limits=policy.tree_limits,
            limits=limits,
        )
    except XIncludeError as exc:
        raise ToolError(
            "xinclude_error", "XInclude could not complete", details={"reason": exc.code}
        ) from exc
    except (InputPolicyError, PyXSDError) as exc:
        _raise_operational(exc, "invalid_xml", cache.limits.message_bytes)
    output: dict[str, JsonValue] = {
        "xml_b64": base64.b64encode(result.to_bytes()).decode("ascii"),
        "attempt_count": len(result.trace),
    }
    if operation.schema_ref is None:
        return output
    try:
        with cache.acquire(
            _for_schema(operation, operation.schema_ref, processor_version)
        ) as schema:
            require_complete_schema(schema)
            bound = result.bind(schema)
    except (InputPolicyError, PyXSDError) as exc:
        _raise_operational(exc, "invalid_schema", cache.limits.message_bytes)
    output["valid"] = bound.document.is_valid
    output["report"] = None
    if not bound.document.is_valid:
        report = bound.document.report
        projected = cast(dict[str, JsonValue], report.to_dict())
        issues = cast(list[dict[str, JsonValue]], projected["issues"])
        digests = {item.path: item.digest for item in capture.files}
        for issue, item in zip(report, issues, strict=True):
            explanation = bound._explain_current(issue)
            item["origin"] = _origin(explanation.origin, digests)
            item["related_origins"] = [_origin(origin, digests) for origin in explanation.related]
        projected = cast(dict[str, JsonValue], redact_xslt_json(projected))
        _stage_report(operation.output_directory, projected, cache.limits.output_bytes)
        output["report_staged"] = True
        issues = cast(list[dict[str, JsonValue]], projected["issues"])
        projected["issues"] = cast(JsonValue, issues[first:last])
        output["report"] = projected
        output["page"] = _page(len(issues), first, len(issues[first:last]))
    return output


async def run_xinclude(service: ExplorationService, request: XIncludeRequest) -> ToolEnvelope:
    refs: tuple[FileRef | SchemaRef, ...] = (request.document,)
    if request.schema_ref is not None:
        refs += (request.schema_ref,)
    outputs = service.outputs
    async with service._capture(request.workspace_id, refs) as capture, AsyncExitStack() as stack:
        directory = stack.enter_context(
            TemporaryDirectory(prefix="xinclude-", dir=outputs.storage.scratch if outputs else None)
        )
        result_id = service._result_id(request, capture)
        offset, limit = service._position(request.page, result_id)
        reply = await service.pool.run(
            XIncludeOperation(
                request_id=secrets.token_hex(16),
                capture=capture_to_wire(capture),
                action=request.action,
                version=request.version,
                document=request.document,
                output_directory=directory,
                schema_ref=request.schema_ref,
                offset=offset,
                limit=limit,
            ),
            deadline=service._deadline(service.pool.limits.compile_query_seconds),
        )
        envelope = service._envelope(
            reply,
            provenance=service._provenance(capture, request.schema_ref, request.document.path),
            result_id=result_id,
            offset=offset,
        )
        if request.action == "inspect":
            return envelope
        if not isinstance(envelope.data, dict) or outputs is None:
            raise ToolError("ipc_protocol", "XInclude result cannot be retained")
        data = dict(envelope.data)
        serialized = data.pop("xml_b64", None)
        if not isinstance(serialized, str):
            raise ToolError("ipc_protocol", "Missing XInclude XML result")
        full_report = None
        if data.pop("report_staged", False) is True:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                full_report = capture_candidate(fd, outputs.limits.output_bytes, name=_REPORT)
            finally:
                os.close(fd)
        artifact = await outputs.put_bytes(
            base64.b64decode(serialized, validate=True),
            name="composition.xml",
            media_type="application/xml",
            kind="composition",
        )
        artifacts = [
            ArtifactRef(
                id=artifact.id,
                path=str(artifact.path),
                media_type=artifact.media_type,
                size=artifact.size,
                digest=artifact.digest,
                created_at=artifact.created_at,
                kind=artifact.kind,
            )
        ]
        if full_report is not None:
            report = await outputs.put_bytes(
                full_report,
                name=_REPORT,
                media_type="application/json",
                kind="report",
            )
            artifacts.append(
                ArtifactRef(
                    id=report.id,
                    path=str(report.path),
                    media_type=report.media_type,
                    size=report.size,
                    digest=report.digest,
                    created_at=report.created_at,
                    kind=report.kind,
                )
            )
        return envelope.model_copy(update={"data": data, "artifacts": artifacts})
