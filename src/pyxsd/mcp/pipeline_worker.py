"""Clean-worker execution of pipeline operations over captured bytes.

The worker rebuilds the configured facade from ``PipelineConfig`` and the
coordinator's immutable capture. It never receives a serialized
``AssociationProgram``, ``ProcessingPlan``, or adapter: association programs
are reconstructed with ``AssociationCompiler`` (directly for ``compile`` and
through the facade for route planning), routes are rebuilt from canonical
inputs and verified by route ID, or the exact named transform chain runs.
Only the built-in XSLT provider is executable in this clean worker; every
other provider probes unavailable, so routes needing it stay blocked with
their remediation. The trusted-local entry point (``trusted=True``) also
loads installed ``pyxsd.providers`` entry points. Run outputs are written only
inside the coordinator-created scoped directory and returned as bounded
name/media/size/digest metadata.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, replace
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import SplitResult, quote, unquote, urljoin, urlsplit
from urllib.request import url2pathname
from xml.etree import ElementTree as ET

from pydantic import JsonValue
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.validation import ValidationReport

from .captures import InputCapture, InputPolicyError, InputResourcePolicy
from .catalog_guard import check_workspace_catalog, is_installed_provider_record
from .config import Limits
from .errors import ToolError
from .pipeline_contracts import (
    PipelineConfig,
    PipelineOutputRef,
    validate_output_directory,
    validate_output_name,
)
from .safe_io import SafeDirectory
from .worker_protocol import CatalogCacheGrant, PipelineOperation
from .workers import capture_from_wire

if TYPE_CHECKING:
    from pyxsd.associations.model import AssociationSettings
    from pyxsd.catalog.ids import CatalogRef
    from pyxsd.catalog.overlays import ResolvedProfile
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.sources import ManifestOffer, ManifestStream
    from pyxsd.extension_validation import ExtensionValidation
    from pyxsd.formats.xhtml import XhtmlInspection
    from pyxsd.namespaces import NamespaceContext
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.facade import Pipeline
    from pyxsd.pipeline.formats import FormatSelection
    from pyxsd.pipeline.presentation import SurfaceLimits
    from pyxsd.pipeline.resources import PipelineResource, ResourceBag
    from pyxsd.pipeline.values import FormatRef, SourceRef
    from pyxsd.resource_policy import ResourceData, ResourcePurpose
    from pyxsd.xdm.nodes import XdmNode

    from .execution import ProviderEnvironmentSlice

__all__ = ["execute_pipeline"]

_PACKAGE_MEDIA_TYPES = {
    ".xhtml": "application/xhtml+xml",
    ".html": "text/html",
    ".css": "text/css",
    ".svg": "image/svg+xml",
}
# The reserved origin pyxsd.formats.xhtml uses for a package's logical base.
_XHTML_PACKAGE_ORIGIN = "https://pyxsd.invalid/"
# XHTML element names are namespaced; attribute names are unqualified.
_XHTML_LINK = "{http://www.w3.org/1999/xhtml}link"
_HREF = "href"

_POLICY_CODES = {
    "schema_limit": "limit_exceeded",
    "xml_limit": "limit_exceeded",
    "source_changed": "source_changed",
    "invalid_path": "invalid_argument",
    "unsafe_path": "invalid_argument",
    "dangerous_xml": "invalid_xml",
    "path_collision": "path_collision",
    "quota_exceeded": "quota_exceeded",
}


class _CapturePolicy(InputResourcePolicy):
    """Capture policy that also maps catalog/association URIs into the capture.

    Catalog local paths arrive as absolute filesystem paths under the capture
    root, and association hrefs arrive resolved against the document base
    (``/workspace/...``, an ``https:`` base, or a ``file:`` base). Anything
    that maps to a declared capture file is read through the capture policy;
    everything else falls through to the strict capture rules, which deny it.
    """

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        mapped = self._mapped(source, base)
        if mapped is not None:
            return super().read(mapped, base=None, purpose=purpose)
        return super().read(source, base=base, purpose=purpose)

    def _mapped(self, source: str, base: str | None) -> str | None:
        candidate = urljoin(base, source) if base else source
        parts = urlsplit(candidate)
        if parts.scheme in ("http", "https"):
            path = parts.path.lstrip("/")
            return path if path in self._files else None
        if parts.scheme == "file":
            return self._under_root(url2pathname(parts.path))
        if candidate.startswith("/"):
            return self._under_root(candidate)
        return None

    def _under_root(self, path: str) -> str | None:
        root = os.path.normpath(str(self.capture.root))
        normalized = os.path.normpath(path)
        prefix = root.rstrip(os.sep) + os.sep
        if not normalized.startswith(prefix):
            return None
        relative = normalized[len(prefix) :].replace(os.sep, "/")
        return relative if relative in self._files else None


def _grant_unavailable(url: str) -> Exception:
    from pyxsd.catalog.errors import ResourceUnavailable
    from pyxsd.pipeline.errors import Remediation

    summary = (
        f"the catalog resource {url} is not in the verified cache; "
        "run pyxsd_catalog_fetch with allow_network to retrieve it deliberately"
    )
    return ResourceUnavailable(summary, remediation=Remediation(summary))


class _GrantedPolicy(RemoteResourcePolicy):
    """Capture policy reads plus operation-scoped verified cache origins."""

    def __init__(
        self,
        capture_policy: _CapturePolicy,
        allowed_origins: dict[str, frozenset[tuple[str, ...]]],
    ) -> None:
        super().__init__()
        self._capture = capture_policy
        self._allowed_origins = allowed_origins

    def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
        return self._capture.read(source, base=base, purpose=purpose)

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        return self._capture.parse(data, context)

    def authorize(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> str:
        self._capture.read(source, base=base, purpose=purpose)
        return source

    def new_report(self) -> ValidationReport:
        """Carry the capture policy's configured diagnostic retention budgets."""
        return self._capture.new_report()

    def _chain_authorizer(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> Any:
        def authorize(chains: tuple[tuple[str, ...], ...]) -> None:
            allowed = self._allowed_origins.get(source)
            if not allowed or any(chain not in allowed for chain in chains):
                raise _grant_unavailable(source)

        return authorize


def _granted_origins(
    grant: CatalogCacheGrant, catalog: Catalog, cache: Any
) -> dict[str, frozenset[tuple[str, ...]]]:
    from pyxsd.catalog.ids import CatalogId
    from pyxsd.catalog.records import ResourceRecord

    expected: dict[str, set[tuple[tuple[str, ...], str | None]]] = {}
    entries: dict[str, list[tuple[str, frozenset[tuple[str, ...]]]]] = {}
    for entry in grant.entries:
        record = catalog.records.get(CatalogId.parse(entry.record_id))
        if not isinstance(record, ResourceRecord) or record.url is None:
            continue
        if record.sha256 != entry.source_digest:
            continue
        if any(origin.chain[0] != record.url for origin in entry.origins):
            continue
        origin_set = {(tuple(origin.chain), origin.source_id) for origin in entry.origins}
        expected.setdefault(record.sha256, set()).update(origin_set)
        entries.setdefault(record.sha256, []).append(
            (record.url, frozenset(chain for chain, _ in origin_set))
        )
    allowed: dict[str, set[tuple[str, ...]]] = {}
    for digest, items in entries.items():
        metadata = cache._read_metadata(digest)
        authorized = expected[digest] <= set(metadata._sorted_origins())
        for url, chains in items:
            target = allowed.setdefault(url, set())
            if authorized:
                target.update(chains)
    return {url: frozenset(chains) for url, chains in allowed.items()}


class _BytesSource:
    """Catalog source yielding exact manifest snapshots already verified."""

    def __init__(self, offers: Iterable[ManifestOffer], overrides: tuple[str, ...]) -> None:
        self._offers = tuple(offers)
        self.overrides = overrides

    def manifests(self) -> Iterator[ManifestOffer | ManifestStream]:
        return iter(self._offers)


@dataclass
class _Scene:
    operation: PipelineOperation
    limits: Limits
    capture: InputCapture
    policy: _CapturePolicy
    catalog: Catalog
    store: VerifiedResourceStore
    catalog_policy: CatalogResourcePolicy
    pipeline: Pipeline
    document: PipelineDocument
    intake_error: ToolError | None = None


def _bounded_message(message: str, limits: Limits) -> str:
    maximum = limits.message_bytes
    if maximum is None or len(message.encode("utf-8")) <= maximum:
        return message
    return message.encode("utf-8")[:maximum].decode("utf-8", errors="ignore")


def _surface_limits(limits: Limits) -> SurfaceLimits:
    from pyxsd.pipeline.presentation import SurfaceLimits

    page = limits.page_items if limits.page_items is not None else 16
    strings = limits.message_bytes if limits.message_bytes is not None else 1024
    if strings > 4096:
        strings = 4096
    return SurfaceLimits(
        max_candidates=page,
        max_routes=page,
        max_plan_nodes=page * 4,
        max_actions=page * 4,
        max_issues=page,
        max_associations=page,
        max_diagnostics=page,
        max_list_items=page,
        max_string_bytes=strings,
    )


def _jsonable(value: Any) -> JsonValue:
    """Convert a presentation DTO mapping into strict JSON values."""
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return cast(JsonValue, value)


def _error_payload(error: BaseException, limits: Limits) -> dict[str, JsonValue]:
    from pyxsd.pipeline.presentation import present_error

    return cast(
        dict[str, JsonValue],
        _jsonable(asdict(present_error(error, _surface_limits(limits)))),
    )


def _to_fault(error: BaseException, limits: Limits) -> ToolError:
    """Preserve policy denials and D5 codes instead of flattening them."""
    if isinstance(error, InputPolicyError):
        return ToolError(
            _POLICY_CODES.get(error.code, "resource_denied"),
            _bounded_message(str(error), limits),
            details={"code": error.code},
        )
    if isinstance(error, FileNotFoundError):
        return ToolError(
            "not_found",
            _bounded_message(str(error) or "resource not found", limits),
            details={"code": "not_found"},
        )
    from pyxsd.catalog.errors import ResourceUnavailable
    from pyxsd.pipeline.errors import Remediation
    from pyxsd.pipeline.routes import RoutePlanningError
    from pyxsd.resource_policy import ResourcePolicyError

    if isinstance(error, ResourceUnavailable):
        summary = str(error)
        if "pyxsd_catalog_fetch" not in summary:
            summary = (
                f"{summary}. Run pyxsd_catalog_fetch with allow_network to retrieve it deliberately"
            )
        replacement = ResourceUnavailable(summary, remediation=Remediation(summary))
        payload = _error_payload(replacement, limits)
        message = _bounded_message(summary, limits)
        return ToolError("resource-denied", message, details={"error": payload})
    if isinstance(error, ResourcePolicyError):
        return ToolError(
            "resource_denied",
            _bounded_message(str(error), limits),
            details={"error": _error_payload(error, limits)},
        )
    payload = _error_payload(error, limits)
    code = str(payload.get("code") or "operational-error")
    message = str(payload.get("message") or code)
    details: dict[str, JsonValue] = {"error": payload}
    if isinstance(error, RoutePlanningError) and error._requires_trusted:
        details["requires_trusted"] = True
    return ToolError(code, _bounded_message(message, limits), details=details)


def _format_ref(catalog: Catalog, value: str | CatalogRef) -> FormatRef:
    from pyxsd.catalog.errors import CatalogError
    from pyxsd.catalog.ids import CatalogRef
    from pyxsd.catalog.records import FormatRecord
    from pyxsd.pipeline.values import FormatRef

    try:
        resolved = catalog.resolve(CatalogRef.parse(value) if isinstance(value, str) else value)
    except (KeyError, CatalogError) as exc:
        raise ToolError("invalid_argument", f"format {value} is not in the catalog") from exc
    record = cast(FormatRecord, resolved)
    return FormatRef(
        record.media_type or "application/octet-stream",
        catalog_id=str(record.id),
        representation=record.representation,
    )


def _load_document(
    policy: _CapturePolicy, config: PipelineConfig, catalog: Catalog
) -> tuple[PipelineDocument, ToolError | None]:
    """Return the captured source document and the package error deferred to it.

    A raw XHTML resource package is composed into one inspected snapshot here,
    so no renderer transport serializes the captured file on its own. When that
    package cannot be composed the raw document is returned together with a
    located error; the caller raises it for an action that would execute the
    document, while inspection and route listing still work.
    """
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
    from pyxsd.xdm import as_xdm
    from pyxsd.xdm.nodes import XdmDocument

    data = policy.read(config.document.path, base=None, purpose="instance")
    source_format = config.source_format
    declared = _format_ref(catalog, source_format) if source_format is not None else None
    package_members: tuple[str, ...] = ()
    if source_format is not None:
        # _format_ref already resolved this ref as a format record.
        from pyxsd.catalog.records import FormatRecord

        package_members = cast(FormatRecord, catalog.resolve(source_format)).package_members
    base = config.document_base_uri or f"/workspace/{config.document.path}"
    source = SourceRef(config.document.path, base, config.document_digest)
    if declared is not None and declared.representation == "binary":
        return (
            PipelineDocument(as_xdm(data.content), declared, provenance=DocumentProvenance(source)),
            None,
        )
    fmt = declared or FormatRef("application/xml", representation="xdm-document")
    try:
        tree = XdmDocument.parse(BytesIO(data.content), document_uri=base, base_uri=base)
    except Exception:
        if data.content.lstrip()[:1] == b"<":
            raise ToolError(
                "invalid_xml", "pipeline source document is not well-formed XML"
            ) from None
        fallback = declared or FormatRef("application/octet-stream", representation="binary")
        return (
            PipelineDocument(as_xdm(data.content), fallback, provenance=DocumentProvenance(source)),
            None,
        )
    provenance = DocumentProvenance(source)
    if not package_members:
        return PipelineDocument((tree,), fmt, provenance=provenance), None
    resources = _capture_package(policy, config, package_members, source)
    document = PipelineDocument((tree,), fmt, provenance=provenance, resources=resources)
    try:
        return _compose_captured_xhtml(document, resources, config, fmt), None
    except ToolError as error:
        # Inspection and route listing still work on the raw document; the
        # error is raised for an action that would execute it.
        return document, error


def _capture_package(
    policy: _CapturePolicy,
    config: PipelineConfig,
    package_members: tuple[str, ...],
    source: SourceRef,
) -> ResourceBag:
    """Attach the declared package members the capture holds beside the document.

    Every transport (in-process fetcher, prepared runner request, confined CLI
    staging) then resolves assets from the same verified captured bytes.
    Members the capture does not hold stay absent; adapters fail that fetch
    closed instead of reading the host filesystem.
    """
    from pyxsd.pipeline.resources import PipelineResource, ResourceBag

    directory = PurePosixPath(config.document.path).parent
    members = []
    for member in package_members:
        try:
            captured = policy.read(str(directory / member), base=None, purpose="instance")
        except (FileNotFoundError, InputPolicyError):
            continue
        members.append(
            PipelineResource.from_bytes(
                member,
                captured.content,
                media_type=_PACKAGE_MEDIA_TYPES.get(
                    Path(member).suffix.lower(), "application/octet-stream"
                ),
                origin=source,
            )
        )
    return ResourceBag(members)


def _rel_tokens(node: XdmNode) -> list[str]:
    rel = node.attribute("rel")
    return [] if rel is None else rel.string_value.lower().split()


def _head_stylesheet_hrefs(inspection: XhtmlInspection) -> list[str]:
    """Return hrefs of persistent stylesheet links directly under ``head``.

    Composition matches only direct ``head`` children whose own ``rel``
    carries ``stylesheet`` without ``alternate``. Intake uses the same
    link-level rules, so an alternate link or an unrelated
    ``rel="alternate"`` element sharing an href never hides the persistent
    stylesheet.
    """
    head = inspection.head
    if head is None:
        return []
    hrefs: list[str] = []
    for node in head.children:
        tokens = _rel_tokens(node)
        if node.name != _XHTML_LINK or "stylesheet" not in tokens or "alternate" in tokens:
            continue
        for attribute in node.attributes:
            if attribute.name == _HREF:
                hrefs.append(attribute.string_value)
    return hrefs


def _origin(parts: SplitResult) -> tuple[str, str | None, int | None]:
    """Return the origin key package inspection compares, with default ports."""
    port = parts.port
    if port is None:
        port = {"https": 443, "http": 80}.get(parts.scheme.lower())
    return parts.scheme.lower(), parts.hostname, port


def _same_origin(
    target: SplitResult,
    origin: SplitResult,
    origin_key: tuple[str, str | None, int | None] | None,
) -> bool:
    """Return whether *target* matches *origin*, tolerating a malformed base port.

    A malformed explicit base must still select its stylesheet so composition
    reports the base error; comparing raw scheme and authority lets the
    relative link match without evaluating the bad port.
    """
    if origin_key is None:
        return (target.scheme.lower(), target.netloc.lower()) == (
            origin.scheme.lower(),
            origin.netloc.lower(),
        )
    try:
        return _origin(target) == origin_key
    except ValueError:
        return False


def _compose_captured_xhtml(
    document: PipelineDocument,
    resources: ResourceBag,
    config: PipelineConfig,
    fmt: FormatRef,
) -> PipelineDocument:
    """Compose a raw XHTML resource package into one inspected snapshot.

    Only a declared XHTML-package format (the XHTML package media type with
    resource-package representation) and an XHTML ``html`` root are
    normalized; any other resource-package format keeps its raw tree, bytes,
    and provenance unchanged. The declared member that is the document becomes
    the primary. The single persistent stylesheet link directly in ``head``
    whose target is a captured member becomes the package stylesheet and every
    other captured member an asset. An explicitly supplied absolute
    ``document_base_uri`` stays the logical base; otherwise the reserved
    default applies, never the ``/workspace/...`` capture pseudo-path.

    :raises ToolError: ``invalid_package`` when the linked stylesheet is
        missing or ambiguous, the document is not a declared member, or
        composition fails.
    """
    from pyxsd.formats.xhtml import (
        XHTML_PACKAGE_FORMAT,
        XhtmlPackageError,
        compose_xhtml,
        inspect_xhtml,
    )
    from pyxsd.pipeline.errors import ResourceUriError

    if (
        fmt.representation != XHTML_PACKAGE_FORMAT.representation
        or fmt.media_type != XHTML_PACKAGE_FORMAT.media_type
    ):
        return document
    try:
        inspection = inspect_xhtml(document)
    except XhtmlPackageError:
        return document
    members = {resource.uri: resource for resource in resources.resources}
    path = config.document.path
    directory = PurePosixPath(path).parent
    primary = next((name for name in members if directory / name == PurePosixPath(path)), None)
    details: dict[str, JsonValue] = {
        "document": path,
        "format": str(fmt.catalog_id or fmt.media_type),
        "members": _jsonable(list(members)),
    }
    if primary is None:
        raise ToolError(
            "invalid_package",
            f"document {path!r} is not a declared member of its package format; "
            f"declare {PurePosixPath(path).name!r} in package_members",
            details=details,
        )
    explicit = config.document_base_uri
    try:
        explicit_origin = urlsplit(explicit or "")
    except ValueError as exc:
        raise ToolError(
            "invalid_package",
            f"document {path!r} has an invalid document base URI {explicit!r}: {exc}",
            details={**details, "member_path": primary, "base_uri": explicit},
        ) from exc
    base_uri = explicit if explicit_origin.scheme else None
    # References resolve below the package origin at the member's own path,
    # whatever path an explicit base carries: composition validates that path
    # against the member and reports a mismatch.
    origin = explicit_origin if base_uri is not None else urlsplit(_XHTML_PACKAGE_ORIGIN)
    base = origin._replace(path="/" + quote(primary), query="", fragment="").geturl()
    linked: dict[str, PipelineResource] = {}
    unmatched: list[str] = []
    try:
        origin_key = _origin(origin)
    except ValueError:
        origin_key = None
    for href in _head_stylesheet_hrefs(inspection):
        reference = href.strip()
        try:
            target = urlsplit(reference if urlsplit(reference).scheme else urljoin(base, reference))
        except ValueError as exc:
            raise ToolError(
                "invalid_package",
                f"document {path!r} links an invalid stylesheet URI {href!r}: {exc}",
                details={**details, "member_path": primary, "stylesheet": href},
            ) from exc
        if _same_origin(target, origin, origin_key):
            try:
                member = resources.get(unquote(target.path.removeprefix("/"), errors="strict"))
            except (KeyError, ResourceUriError, UnicodeDecodeError):
                pass
            else:
                if member.uri != primary:
                    linked[member.uri] = member
                    continue
        unmatched.append(href)
    if len(linked) > 1:
        names = ", ".join(repr(member) for member in linked)
        raise ToolError(
            "invalid_package",
            f"document {path!r} links {len(linked)} package stylesheets: {names}; "
            "link exactly one stylesheet and import the others from it",
            details={**details, "stylesheets": _jsonable(list(linked))},
        )
    if not linked:
        raise ToolError(
            "invalid_package",
            _missing_stylesheet_message(path, unmatched),
            details={**details, "stylesheets": _jsonable(unmatched)},
        )
    (stylesheet,) = linked.values()
    try:
        return compose_xhtml(
            document,
            document_uri=primary,
            stylesheet=stylesheet,
            assets=tuple(
                resource
                for name, resource in members.items()
                if name not in (primary, stylesheet.uri)
            ),
            base_uri=base_uri,
            output_format=fmt,
        )
    except XhtmlPackageError as exc:
        raise ToolError(
            "invalid_package",
            f"XHTML package for document {path!r} could not be composed: {exc}",
            details={**details, "member_path": exc.member_path},
        ) from exc


def _missing_stylesheet_message(path: str, unmatched: list[str]) -> str:
    if not unmatched:
        return f"document {path!r} links no stylesheet; link the package stylesheet from the document head"
    names = ", ".join(repr(href) for href in unmatched)
    kind = "stylesheet" if len(unmatched) == 1 else "stylesheets"
    return (
        f"document {path!r} links {kind} {names} but no captured package member has that path; "
        "add the stylesheet beside the document and declare it in the format's package_members"
    )


def _build_scene(
    operation: PipelineOperation,
    limits: Limits,
    *,
    trusted: bool = False,
    provider_environment: Sequence[ProviderEnvironmentSlice] = (),
) -> _Scene:
    from pyxsd.catalog.cache import ResourceCache
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.records import ProviderRecord
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.catalog.sources import ManifestOffer
    from pyxsd.pipeline._formula_setup import _FORMULA_ROUTE_PREFIX
    from pyxsd.pipeline.facade import Pipeline
    from pyxsd.pipeline.xslt import XsltProvider
    from pyxsd.providers.registry import ProviderRegistry

    capture = capture_from_wire(operation.capture)
    config = operation.config
    files = {item.path: item for item in capture.files}
    document_entry = files.get(config.document.path)
    if document_entry is None:
        raise ToolError(
            "not_found",
            "pipeline document is not in the capture",
            details={"path": config.document.path},
        )
    if document_entry.digest != config.document_digest:
        raise ToolError(
            "source_changed",
            "pipeline document digest does not match the captured bytes",
            retryable=True,
            details={"path": config.document.path},
        )
    offers = []
    with SafeDirectory(capture.root, limits) as directory:
        for ref in config.catalog_manifests:
            entry = files.get(ref.path)
            if entry is None:
                raise ToolError(
                    "not_found",
                    "catalog manifest is not in the capture",
                    details={"path": ref.path},
                )
            captured = directory.read(ref.path, max_bytes=limits.schema_file_bytes)
            if captured.digest != entry.digest:
                raise ToolError(
                    "source_changed",
                    "catalog manifest changed after capture",
                    retryable=True,
                    details={"path": ref.path},
                )
            offers.append(
                ManifestOffer(
                    captured.content,
                    ref.path,
                    base_directory=str((capture.root / ref.path).parent),
                )
            )
    from .services.operations import build_catalog_with_grants

    host_policy: Any = (
        config.host_extension_policy.to_policy()
        if config.host_extension_policy is not None
        else None
    )
    catalog = build_catalog_with_grants(
        [_BytesSource(offers, config.catalog_overrides)],
        host_policy=host_policy,
        grant_specs=config.extension_grants,
    )
    check_workspace_catalog(catalog, [offer.source_id for offer in offers])
    cache = object.__new__(ResourceCache)
    grant = operation.catalog_grant
    if grant is None:
        object.__setattr__(cache, "root", capture.root / ".pyxsd-cache")
        origins: dict[str, frozenset[tuple[str, ...]]] = {}
    else:
        object.__setattr__(cache, "root", Path(grant.root))
        origins = _granted_origins(grant, catalog, cache)
    store = VerifiedResourceStore(cache)
    policy = _CapturePolicy(capture, limits)
    catalog_policy = CatalogResourcePolicy(
        catalog, _GrantedPolicy(policy, origins), store=store, fetch_mode=FetchMode.OFFLINE
    )
    environment_slices = None
    if trusted:
        # The trusted pipeline frame carries only operator-selected,
        # coordinator-authorized per-provider slices. Preserve the curated
        # executor PATH for normal executable lookup without forwarding any
        # other process environment setting.
        baseline = {"PATH": os.environ["PATH"]} if "PATH" in os.environ else {}
        environment_slices = {
            str(record.id): dict(baseline)
            for record in catalog.records.values()
            if isinstance(record, ProviderRecord)
        }
        grants = {item.provider_id: item for item in provider_environment}
        for record in catalog.records.values():
            if not isinstance(record, ProviderRecord):
                continue
            provider_grant = grants.get(str(record.id))
            if provider_grant is None or not is_installed_provider_record(record):
                continue
            if (
                record.distribution != provider_grant.distribution
                or record.entry_point != provider_grant.entry_point
            ):
                continue
            environment_slices[str(record.id)].update(provider_grant.environment)
    registry = ProviderRegistry(
        catalog=catalog,
        entry_points=None if trusted else lambda: [],
        environment=environment_slices,
    )
    formula_route = config.formula is not None or (
        operation.route_id is not None and operation.route_id.startswith(_FORMULA_ROUTE_PREFIX)
    )
    for record in catalog.records.values():
        if (
            isinstance(record, ProviderRecord)
            and "transform.xslt" in record.capabilities
            and (not formula_route or record.entry_point == "pyxsd.pipeline.xslt:XsltProvider")
        ):
            registry.register(record, XsltProvider)
    pipeline = Pipeline(
        catalog=catalog,
        providers=registry,
        resource_policy=catalog_policy,
        _trusted_formula_probes=trusted,
    )
    document, intake_error = _load_document(policy, config, catalog)
    return _Scene(
        operation=operation,
        limits=limits,
        capture=capture,
        policy=policy,
        catalog=catalog,
        store=store,
        catalog_policy=catalog_policy,
        pipeline=pipeline,
        document=document,
        intake_error=intake_error,
    )


def _settings(config: PipelineConfig, default: str) -> AssociationSettings:
    from pyxsd.associations.model import AssociationSettings, HintMode

    mode = config.hints if config.hints is not None else default
    return AssociationSettings(
        hints=HintMode(mode),
        group=config.group,
        allow_document_catalogs=config.allow_document_catalogs,
    )


def _profile_arg(config: PipelineConfig) -> CatalogRef | None:
    from pyxsd.catalog.ids import CatalogRef

    return CatalogRef.parse(config.profile) if config.profile is not None else None


def _resolved_profile(catalog: Catalog, canonical: str) -> ResolvedProfile:
    from pyxsd.catalog.errors import CatalogError
    from pyxsd.catalog.ids import CatalogRef
    from pyxsd.catalog.overlays import ProfileOverlay
    from pyxsd.catalog.records import ProfileRecord

    try:
        resolved = catalog.resolve(CatalogRef.parse(canonical))
    except (KeyError, CatalogError) as exc:
        raise ToolError("invalid_argument", f"profile {canonical} is not in the catalog") from exc
    record = cast(ProfileRecord, resolved)
    return ProfileOverlay(str(record.id), (), overlay_id="pipeline").apply(record)


def _select_source(scene: _Scene) -> FormatRef | FormatSelection:
    from pyxsd.pipeline.presentation import present_inspection

    config = scene.operation.config
    if config.source_format is not None:
        return _format_ref(scene.catalog, config.source_format)
    inspection = scene.pipeline.inspect(scene.document)
    candidates = inspection.formats.candidates
    if not candidates:
        raise ToolError(
            "format-not-detected",
            "no catalog format record matches the input document",
            details={
                "inspection": _jsonable(
                    asdict(present_inspection(inspection, _surface_limits(scene.limits)))
                )
            },
        )
    if inspection.formats.ambiguous:
        raise ToolError(
            "ambiguous-format",
            "the source format is ambiguous; select a candidate explicitly",
            details={
                "inspection": _jsonable(
                    asdict(present_inspection(inspection, _surface_limits(scene.limits)))
                )
            },
        )
    return inspection.select(candidates[0].candidate_id)


class _ScopedDirectory:
    """Coordinator-created output directory opened without following links."""

    def __init__(self, path_text: str) -> None:
        try:
            validate_output_directory(path_text)
        except ValueError as exc:
            raise ToolError(
                "invalid_argument",
                "pipeline output directory is unavailable or unsafe",
                details={"code": "output_directory"},
            ) from exc
        self.path = Path(path_text)
        try:
            self._fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise ToolError(
                "invalid_argument",
                "pipeline output directory is unavailable or unsafe",
                details={"code": "output_directory"},
            ) from exc

    @property
    def fd(self) -> int:
        return self._fd

    def close(self) -> None:
        os.close(self._fd)

    def __enter__(self) -> _ScopedDirectory:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _binary_output_bytes(document: PipelineDocument) -> bytes:
    """Decode a binary document exactly as the binary file sink does."""
    import base64
    import binascii

    from pyxsd.pipeline.errors import AdapterExecutionError
    from pyxsd.xdm.values import XSD_NS, XdmAtomic

    items = document.xdm
    if len(items) != 1:
        raise AdapterExecutionError(
            "binary output requires one xs:base64Binary atomic value",
            adapter_id="pyxsd.binary-file-sink",
            reason="shape",
        )
    item = items[0]
    if not isinstance(item, XdmAtomic) or item.type_name != f"{{{XSD_NS}}}base64Binary":
        raise AdapterExecutionError(
            "binary output requires one xs:base64Binary atomic value",
            adapter_id="pyxsd.binary-file-sink",
            reason="shape",
        )
    lexical = item.lexical.translate(str.maketrans("", "", "\t\n\r "))
    try:
        data = base64.b64decode(lexical, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AdapterExecutionError(
            "invalid xs:base64Binary lexical value",
            adapter_id="pyxsd.binary-file-sink",
            reason="shape",
        ) from exc
    if lexical != base64.b64encode(data).decode("ascii"):
        raise AdapterExecutionError(
            "non-canonical xs:base64Binary lexical value",
            adapter_id="pyxsd.binary-file-sink",
            reason="shape",
        )
    if not data:
        raise AdapterExecutionError(
            "binary output must not be empty",
            adapter_id="pyxsd.binary-file-sink",
            reason="shape",
        )
    return data


def _xml_output_bytes(document: PipelineDocument) -> bytes:
    """Serialize an XML document exactly as the XML file sink does."""
    from pyxsd.pipeline.errors import AdapterExecutionError
    from pyxsd.xdm.nodes import NodeKind, XdmDocument
    from pyxsd.xslt.serialization.parameters import SerializationParameters
    from pyxsd.xslt.serialization.serializer import Serializer

    try:
        tree = document.tree
    except TypeError as exc:
        raise AdapterExecutionError(
            "XML output requires a document or element node",
            adapter_id="pyxsd.xml-file-sink",
            reason="shape",
        ) from exc
    if isinstance(tree, XdmDocument):
        elements = sum(child.kind is NodeKind.ELEMENT for child in tree.children)
        valid_tree = elements == 1
    else:
        valid_tree = tree.kind is NodeKind.ELEMENT
    if not valid_tree:
        raise AdapterExecutionError(
            "XML output requires an element node or a document with exactly one element child",
            adapter_id="pyxsd.xml-file-sink",
            reason="shape",
        )
    parameters = SerializationParameters.from_attributes({})
    buffer = BytesIO()
    Serializer.write(document.xdm, parameters, buffer)
    return buffer.getvalue()


def _write_output(
    document: PipelineDocument, name: str, directory: _ScopedDirectory, limits: Limits
) -> PipelineOutputRef:
    try:
        validate_output_name(name)
    except ValueError as exc:
        raise ToolError(
            "invalid_argument",
            "pipeline output name is not a flat scoped name",
            details={"name": name},
        ) from exc
    # Serialize fully before touching the scoped directory: the bytes are
    # then written through the directory FD, so no pathname is ever reopened
    # after creation and a swapped-in symlink cannot redirect the write.
    representation = document.format.representation
    if representation == "binary":
        data = _binary_output_bytes(document)
    elif representation == "xdm-document":
        data = _xml_output_bytes(document)
    else:
        raise ToolError(
            "output-representation-unsupported",
            f"cannot write a {representation!r} document as a scoped output",
            details={"representation": str(representation)},
        )
    maximum = limits.output_bytes
    if maximum is not None and len(data) > maximum:
        raise ToolError(
            "limit_exceeded",
            "pipeline output exceeds the output byte budget",
            details={"name": name, "configured": maximum, "observed": len(data)},
        )
    try:
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            dir_fd=directory.fd,
        )
    except OSError as exc:
        raise ToolError(
            "invalid_argument",
            "scoped output path already exists or is unsafe",
            details={"name": name},
        ) from exc
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)
    return PipelineOutputRef(
        name=name,
        media_type=document.format.media_type,
        size=len(data),
        digest=hashlib.sha256(data).hexdigest(),
    )


def _format_label(value: Any) -> str:
    return value.catalog_id or value.media_type


def _align_setup_routes(report: Any, routes: Any) -> Any:
    """Project the core setup report onto the document's discovered route IDs."""
    from pyxsd.catalog.preflight import SetupInstruction, SetupRoute, SetupRouteStep

    by_chain = {tuple(step.transform_id for step in route.steps): route for route in report.routes}
    aligned = []
    for candidate in (*routes.available, *routes.blocked):
        chain = tuple(str(step.transform_id) for step in candidate.steps)
        base = by_chain.get(chain)
        steps = tuple(
            SetupRouteStep(str(step.transform_id), transport, step.requirement_ids)
            for step, transport in zip(candidate.steps, candidate.step_transports, strict=True)
        )
        formats = (
            (
                _format_label(candidate.steps[0].input_format),
                *(_format_label(step.output_format) for step in candidate.steps),
            )
            if candidate.steps
            else ()
        )
        if candidate.eligibility == "ineligible":
            # No local setup or trusted rerun can make the route selectable, so
            # only its structural reasons are reported and no retry is offered.
            state: Any = "ineligible"
            instructions = tuple(
                SetupInstruction(None, item.summary) for item in candidate.structural_remediation
            )
        else:
            state = "available" if candidate.status == "available" else "blocked"
            if state == "blocked":
                base_instructions = base.instructions if base is not None else ()
                candidate_instructions = tuple(
                    SetupInstruction(None, item.summary) for item in candidate.remediation
                )
                instructions = tuple(dict.fromkeys((*base_instructions, *candidate_instructions)))
            else:
                instructions = ()
        aligned.append(
            SetupRoute(
                candidate.id,
                state,
                steps,
                formats,
                instructions,
                base.resource_ids if base is not None else (),
            )
        )
    return replace(report, routes=tuple(aligned))


def _setup_preflight(scene: _Scene) -> Any:
    from pyxsd.catalog.preflight import FormulaPreflight

    return FormulaPreflight(
        scene.catalog,
        scene.store,
        providers=getattr(scene.pipeline, "_providers", None),
        settings=scene.catalog.settings,
        policy=scene.catalog_policy,
    )


def _formula_setup_payload(
    scene: _Scene, formula: str, routes: Any, *, trusted: bool = True
) -> dict[str, JsonValue]:
    report = _setup_preflight(scene).check(
        formula,
        extension_policy=_extension_policy_input(scene.operation.config),
        trusted=trusted,
    )
    report = _align_setup_routes(report, routes)
    return cast(dict[str, JsonValue], _jsonable(asdict(report)))


def _candidate_setup_payload(
    scene: _Scene,
    candidate: Any,
    remediation: Sequence[Any],
    *,
    trusted: bool = False,
) -> dict[str, JsonValue]:
    from pyxsd.catalog.records import TransformRecord

    preflight = _setup_preflight(scene)
    records: list[TransformRecord] = []
    for step in candidate.steps:
        record = scene.catalog.records.get(step.transform_id)
        if not isinstance(record, TransformRecord):
            report = preflight.check_route_steps(
                candidate.id,
                candidate.steps,
                transports=candidate.step_transports,
                remediation=remediation,
            )
            return cast(dict[str, JsonValue], _jsonable(asdict(report)))
        records.append(record)
    report = preflight.check_chain(
        tuple(records),
        route_id=candidate.id,
        trusted=trusted,
        remediation=remediation,
    )
    return cast(dict[str, JsonValue], _jsonable(asdict(report)))


def _chain_setup_payload(
    scene: _Scene,
    operation: PipelineOperation,
    *,
    trusted: bool = False,
    remediation: Sequence[Any] = (),
) -> dict[str, JsonValue]:
    report = _setup_preflight(scene).check_chain(
        tuple(operation.transform_ids),
        trusted=trusted,
        remediation=remediation,
    )
    return cast(dict[str, JsonValue], _jsonable(asdict(report)))


def _precheck_chain_output(scene: _Scene, operation: PipelineOperation) -> None:
    from pyxsd.catalog.ids import CatalogRef
    from pyxsd.catalog.records import TransformRecord
    from pyxsd.pipeline.errors import Remediation
    from pyxsd.pipeline.routes import RoutePlanningError

    config = operation.config
    if config.target_format is None:
        return
    target = _format_ref(scene.catalog, config.target_format)
    try:
        resolved = scene.catalog.resolve(CatalogRef.parse(operation.transform_ids[-1]))
    except Exception:
        return
    record = cast(TransformRecord, resolved)
    output = _format_ref(scene.catalog, record.output)
    if output.catalog_id != target.catalog_id:
        raise RoutePlanningError(
            "output-mismatch",
            f"the transform chain ends at {output.catalog_id}, not the requested "
            f"target {target.catalog_id}",
            remediation=Remediation(
                "Run pipeline routes for the requested target or adjust "
                "transform_ids so the chain ends at the target format."
            ),
        )


def _extension_policy_input(config: PipelineConfig) -> Any:
    return config.extension_policy.to_policy() if config.extension_policy is not None else None


def _profile_extension_rows(scene: _Scene, config: PipelineConfig) -> tuple[Any, ...]:
    from pyxsd.catalog.errors import CatalogDefinitionError
    from pyxsd.catalog.formulas import _profile_extensions

    if config.profile is None:
        return ()
    resolved = _resolved_profile(scene.catalog, config.profile)
    try:
        return _profile_extensions(scene.catalog, resolved, _extension_policy_input(config))
    except CatalogDefinitionError as exc:
        raise ToolError("invalid_argument", str(exc)) from exc


def _extension_remediation() -> Any:
    from pyxsd.pipeline.errors import Remediation

    return Remediation(
        "Extension behavior requires trusted-local execution; enable that backend and rerun."
    )


def _candidate_has_extensions(scene: _Scene, candidate: Any, profile_rows: tuple[Any, ...]) -> bool:
    context = scene.pipeline._contexts.get(candidate.id)
    if context is not None and context.formula is not None:
        from pyxsd.catalog.formulas import _formula_extensions

        return bool(
            _formula_extensions(
                scene.catalog,
                context.formula,
                _extension_policy_input(scene.operation.config),
                profile=context.profile,
            )
        )
    return bool(profile_rows)


def _clean_extension_fault() -> Any:
    from pyxsd.pipeline.routes import RoutePlanningError

    return RoutePlanningError(
        "route-blocked",
        "extension behavior requires trusted-local execution",
        remediation=_extension_remediation(),
        _requires_trusted=True,
    )


def _run(scene: _Scene, operation: PipelineOperation, *, trusted: bool) -> dict[str, JsonValue]:
    from pyxsd.pipeline.presentation import present_result
    from pyxsd.pipeline.routes import RoutePlanningError

    config = operation.config
    if scene.intake_error is not None:
        # A package that could not be composed is never executed, however its
        # routes were listed.
        raise scene.intake_error
    source = _select_source(scene)
    settings = _settings(config, "off")
    profile = _profile_arg(config)
    policy_input = _extension_policy_input(config)
    profile_rows = _profile_extension_rows(scene, config)
    assert operation.output_directory is not None
    with _ScopedDirectory(operation.output_directory) as directory:
        candidate = None
        try:
            if operation.route_id is not None:
                assert config.target_format is not None
                target = _format_ref(scene.catalog, config.target_format)
                candidate = scene.pipeline._select_route(
                    operation.route_id,
                    scene.document,
                    target,
                    source=source,
                    profile=profile,
                    association_settings=settings,
                    formula=config.formula,
                    extension_policy=policy_input,
                )
                if not trusted and _candidate_has_extensions(scene, candidate, profile_rows):
                    candidate = replace(
                        candidate,
                        status="blocked",
                        remediation=(*candidate.remediation, _extension_remediation()),
                    )
                    raise _clean_extension_fault()
                result = scene.pipeline.run_route(
                    candidate, scene.document, extension_policy=policy_input
                )
            else:
                if config.formula is not None:
                    raise RoutePlanningError(
                        "formula-selection-invalid", "formula filters require a route ID"
                    )
                if profile_rows:
                    if not trusted:
                        raise _clean_extension_fault()
                    raise ToolError(
                        "invalid_argument",
                        "extension policy selections cannot be combined with transform_ids",
                    )
                _precheck_chain_output(scene, operation)
                result = scene.pipeline.run_transforms(
                    scene.document,
                    list(operation.transform_ids),
                    source=source,
                    profile=profile,
                    association_settings=settings,
                )
        except RoutePlanningError as error:
            if error.code != "route-blocked":
                raise
            fault = _to_fault(error, scene.limits)
            formula = (
                config.formula
                if config.formula is not None
                else (candidate.formula_id if candidate is not None else None)
            )
            error_remediation = (
                (error.remediation,) if getattr(error, "remediation", None) is not None else ()
            )
            remediation = tuple(
                dict.fromkeys(
                    (*(candidate.remediation if candidate is not None else ()), *error_remediation)
                )
            )
            try:
                if formula is not None:
                    from pyxsd.pipeline.routes import RouteSet

                    assert candidate is not None
                    blocked_candidate = replace(
                        candidate,
                        status="blocked",
                        remediation=remediation,
                    )
                    routes = RouteSet((), (blocked_candidate,), 0, 0)
                    setup = _formula_setup_payload(scene, formula, routes, trusted=trusted)
                elif candidate is not None:
                    setup = _candidate_setup_payload(scene, candidate, remediation, trusted=trusted)
                else:
                    setup = _chain_setup_payload(
                        scene,
                        operation,
                        trusted=trusted,
                        remediation=remediation,
                    )
            except Exception:
                fallback_id = (
                    candidate.id
                    if candidate is not None
                    else "transform-chain:" + ",".join(operation.transform_ids)
                )
                report = _setup_preflight(scene).check_route_steps(
                    fallback_id,
                    candidate.steps if candidate is not None else (),
                    transports=candidate.step_transports if candidate is not None else None,
                    remediation=remediation,
                )
                setup = cast(dict[str, JsonValue], _jsonable(asdict(report)))
            details = {**fault.fault.details, "setup": setup}
            raise ToolError(
                fault.fault.code,
                fault.fault.message,
                retryable=fault.fault.retryable,
                details=details,
            ) from error
        dto = present_result(result, _surface_limits(scene.limits))
        payload: dict[str, JsonValue] = {
            "action": "run",
            "result": _jsonable(asdict(dto)),
            "outputs": [],
        }
        result_payload = cast(dict[str, Any], payload["result"])
        actions_payload = cast(list[dict[str, Any]], result_payload["actions"])
        for action_item in actions_payload:
            action_obj = result.actions[action_item["node_id"]]
            action_item["validations"] = stage_slot_summaries(action_obj.validations)
        if dto.validity == "invalid":
            return payload
        outputs = [
            _write_output(result.final_document, name, directory, scene.limits)
            for name in operation.outputs
        ]
        payload["outputs"] = [ref.model_dump(mode="json") for ref in outputs]
        return payload


def _rule_stage_summary(validation: ExtensionValidation) -> dict[str, JsonValue]:
    """Project one additive stage's verdict and completion for pipeline wire results."""
    report = validation.report
    return {
        "status": validation.status,
        "complete": validation.complete,
        "base_valid": validation.base_valid,
        "rules_valid": validation.rules_valid,
        "effective_valid": validation.effective_valid,
        "required_incomplete": validation.required_incomplete,
        "policy_mode": validation.policy.extension_validation,
        "violation_count": validation.violation_count,
        "matched_count": validation.matched_count,
        "evaluated_count": validation.evaluated_count,
        "error_count": report.error_count,
        "warning_count": report.warning_count,
        "suppressed_count": report.suppressed_count,
        "diagnostics_complete": report.diagnostics_complete,
    }


def stage_slot_summaries(
    validations: Iterable[ExtensionValidation | None],
) -> list[dict[str, JsonValue] | None]:
    """Return slot-aligned rule stage summaries for ``ActionResult.validations``."""
    return [None if item is None else _rule_stage_summary(item) for item in validations]


def _compile(scene: _Scene, operation: PipelineOperation, *, trusted: bool) -> dict[str, JsonValue]:
    from pyxsd.associations.compiler import AssociationCompiler
    from pyxsd.pipeline.presentation import present_plan

    config = operation.config
    if config.hints in ("additive", "document"):
        profile = (
            _resolved_profile(scene.catalog, config.profile) if config.profile is not None else None
        )
        program = AssociationCompiler(
            catalog=scene.catalog,
            verified_store=scene.store,
            resource_policy=scene.catalog_policy,
        ).compile(scene.document, profile=profile, settings=_settings(config, "document"))
        plan = scene.pipeline.compile(program, document=scene.document)
    else:
        assert config.profile is not None
        _resolved_profile(scene.catalog, config.profile)
        rows = _profile_extension_rows(scene, config)
        if not trusted and rows:
            raise _clean_extension_fault()
        plan = scene.pipeline.compile(
            _profile_arg(config),
            document=scene.document,
            extension_policy=_extension_policy_input(config),
        )
    return {
        "action": "compile",
        "plan": _jsonable(asdict(present_plan(plan, _surface_limits(scene.limits)))),
    }


def execute_pipeline(
    operation: PipelineOperation,
    limits: Limits,
    *,
    trusted: bool = False,
    provider_environment: Sequence[ProviderEnvironmentSlice] = (),
) -> dict[str, JsonValue]:
    """Execute one validated pipeline operation in this clean worker.

    The operation is re-validated from its serialized form so a forged
    in-process copy cannot bypass wire constraints. Expected pipeline,
    catalog, association, and policy failures become typed ``ToolError``
    faults preserving the presentation error code, location, and
    remediation.
    """
    from pyxsd.pipeline.presentation import present_inspection, present_routes

    operation = PipelineOperation.model_validate(operation.model_dump())
    try:
        scene = _build_scene(
            operation,
            limits,
            trusted=trusted,
            provider_environment=provider_environment,
        )
        if operation.action == "inspect":
            config = operation.config
            declared = (
                _format_ref(scene.catalog, config.source_format)
                if config.source_format is not None
                else None
            )
            inspection = scene.pipeline.inspect(
                scene.document,
                source_format=declared,
                association_settings=_settings(config, "inspect"),
            )
            return {
                "action": "inspect",
                "inspection": _jsonable(
                    asdict(present_inspection(inspection, _surface_limits(limits)))
                ),
            }
        if operation.action == "routes":
            config = operation.config
            assert config.target_format is not None
            routes = scene.pipeline.routes(
                scene.document,
                _format_ref(scene.catalog, config.target_format),
                source=_select_source(scene),
                profile=_profile_arg(config),
                association_settings=_settings(config, "off"),
                formula=config.formula,
                extension_policy=_extension_policy_input(config),
            )
            if not trusted:
                from pyxsd.pipeline.routes import RouteSet

                try:
                    profile_rows = _profile_extension_rows(scene, config)
                except ToolError:
                    profile_rows = ()
                available = []
                newly_blocked = []
                for candidate in routes.available:
                    if _candidate_has_extensions(scene, candidate, profile_rows):
                        newly_blocked.append(
                            replace(
                                candidate,
                                status="blocked",
                                remediation=(*candidate.remediation, _extension_remediation()),
                            )
                        )
                    else:
                        available.append(candidate)
                if newly_blocked:
                    routes = RouteSet(
                        tuple(available),
                        (*routes.blocked, *newly_blocked),
                        routes.omitted_available,
                        routes.omitted_blocked,
                    )
            payload: dict[str, JsonValue] = {
                "action": "routes",
                "routes": _jsonable(asdict(present_routes(routes, _surface_limits(limits)))),
            }
            if config.formula is not None:
                payload["setup"] = _formula_setup_payload(
                    scene, config.formula, routes, trusted=trusted
                )
            return payload
        if operation.action == "compile":
            return _compile(scene, operation, trusted=trusted)
        return _run(scene, operation, trusted=trusted)
    except ToolError:
        raise
    except Exception as exc:
        raise _to_fault(exc, limits) from exc
