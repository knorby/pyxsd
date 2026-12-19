"""Render an XHTML resource package to PDF with WeasyPrint, when installed.

This adapter ports the policy-mediated in-memory rendering formerly kept in
the core pipeline. WeasyPrint itself is an optional dependency of the
``pyxsd-catalog[weasyprint]`` extra and is imported lazily, only when the
provider is probed or a transform is prepared; importing this module never
imports the renderer. Every transport (in-process, confined CLI, and prepared
runner) starts from one ``inspect_xhtml_package`` snapshot of the input
document: its verified primary bytes, primary member path, logical base, and
package bag. No transport serializes the tree on its own, carries invoice
member names, or falls back to another transport after a failure. Resource
requests are resolved against that bag first and the caller's resource
policy second, under the same budgets and denials as the former core path.
In particular, misses at the reserved ``pyxsd.invalid`` package origin are
denied rather than fetched, and there is no default renderer fetcher.
"""

from __future__ import annotations

import io
import os
import sys
from base64 import b64decode, b64encode
from binascii import Error as BinasciiError
from collections.abc import Mapping
from contextlib import redirect_stdout
from dataclasses import dataclass, field, replace
from hashlib import sha256
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol, cast
from urllib.parse import SplitResult, unquote, urldefrag, urljoin, urlsplit
from urllib.request import url2pathname

from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import ResourceRecord
from pyxsd.formats.xhtml import XhtmlPackageError, XhtmlPackageInspection, inspect_xhtml_package
from pyxsd.pipeline.errors import (
    AdapterExecutionError,
    CapabilityUnavailable,
    Remediation,
    ResourceLimitError,
    ResourceUriError,
)
from pyxsd.pipeline.values import FormatRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.providers.local import (
    LocalInvocation,
    LocalProcessError,
    ProcessLimits,
    ProcessSpawnError,
    run_local,
)
from pyxsd.resource_policy import ResourcePolicyError, policy_compilation
from pyxsd.resource_refs import MEMORY_SOURCE, classify_resource
from pyxsd.xslt import XsltSerializationError
from pyxsd_catalog.adapters import _cli as _cli_transport
from pyxsd_catalog.adapters._pdf import PDF_MAGIC, strip_generator_marker
from pyxsd_catalog.runners._protocol import (
    MAX_REPLY_BYTES,
    ProtocolError,
    _parse_json_object,
    write_reply,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from pyxsd.catalog.records import CatalogRecord, TransformRecord
    from pyxsd.catalog.resources import ResolvedResource
    from pyxsd.pipeline.adapters import AdapterContext, TransformAdapter, TransformInput
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.providers import ProviderExecutionContext
    from pyxsd.pipeline.resources import PipelineResource, ResourceBag
    from pyxsd.providers.base import ProviderContext
    from pyxsd.resource_policy import ResourcePolicy

__all__ = [
    "PolicyUrlFetcher",
    "WeasyPrintCliTransform",
    "WeasyPrintProvider",
    "WeasyPrintRunnerTransform",
    "WeasyPrintTransform",
    "provider",
]

_CAPABILITY = "render.xhtml.pdf"
_ADAPTER_ID = "pyxsd-catalog-weasyprint"
_DOCS = "https://doc.courtbouillon.org/weasyprint/stable/first_steps.html"
_PDF_FORMAT = FormatRef("application/pdf", representation="binary")
# A base makes relative requests reach the fetcher even for an anonymous input.
# Misses at this reserved origin are never passed to the underlying policy.
_MEMORY_BASE = "https://pyxsd.invalid/"
_RESOURCE_TYPES = {".css": "text/css", ".svg": "image/svg+xml"}
_RUNNER_MODULE = "pyxsd_catalog.runners.weasyprint"
_PROBE_TIMEOUT_SECONDS = 5.0
_MAX_RUNNER_STDOUT_BYTES = MAX_REPLY_BYTES
_MAX_RUNNER_STDERR_BYTES = 1024 * 1024


def _check_budget(budgets: Mapping[str, int], name: str, value: int) -> None:
    limit = budgets.get(name, value)
    if value > limit:
        raise ResourceLimitError(f"{name}={limit} exceeded ({value})")


def _media_type(path: str) -> str:
    return _RESOURCE_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


def _origin(parts: SplitResult) -> tuple[str, str | None, int | None]:
    """Return the origin key package inspection compares, with default ports."""
    port = parts.port
    if port is None:
        port = {"https": 443, "http": 80}.get(parts.scheme.lower())
    return parts.scheme.lower(), parts.hostname, port


def _local_path(uri: str) -> str:
    parts = urlsplit(uri)
    decoded = unquote(parts.path)
    path = url2pathname(parts.path)
    if (
        parts.netloc
        or parts.query
        or decoded.startswith("//")
        or "\\" in decoded
        or "\0" in decoded
        or not Path(path).is_absolute()
    ):
        raise ResourcePolicyError(f"WeasyPrint denied nonlocal or ambiguous file URI {uri!r}")
    return path


@dataclass(kw_only=True, slots=True)
class PolicyUrlFetcher:
    """Resolve URLs through one document's in-memory bag and resource policy.

    Relative requests use ``base_uri``, or a reserved in-memory base when no
    URI is given. Bag members are addressed by their member paths below the
    origin of that base, whatever directory the primary member sits in, and a
    matching member takes precedence over every other source. Remaining local
    file reads require an explicit policy; remote reads require a matching
    pinned record in a catalog resource policy.

    ``max_resource_fetches`` counts requests, ``max_resource_bytes`` caps
    each response, and ``max_total_resource_bytes`` caps all returned
    bytes, when supplied in ``budgets``. Use a separate fetcher for each
    standalone run.
    """

    policy: ResourcePolicy | None = None
    resource_bag: ResourceBag | None = None
    base_uri: str | None = None
    budgets: Mapping[str, int] = field(default_factory=dict)
    _fetches: int = field(default=0, init=False)
    _bytes: int = field(default=0, init=False)

    @property
    def base_url(self) -> str:
        """Return the URI used for renderer-relative resource requests."""
        base = self.base_uri
        if base is None or base == MEMORY_SOURCE:
            return _MEMORY_BASE
        if classify_resource(base).kind == "local":
            return Path(base).absolute().as_uri()
        return base

    def _bag_member(self, url: str) -> PipelineResource | None:
        """Return the bag member *url* names below the package origin root.

        Member paths are relative to that root, not to the primary member's
        directory, so a nested document's ``..`` references stay in the bag.
        Origin equality matches package inspection: an explicit default port
        equals an omitted one, and a query names no different member.
        """
        if self.resource_bag is None:
            return None
        parts = urlsplit(url)
        try:
            if _origin(parts) != _origin(urlsplit(self.base_url)):
                return None
        except ValueError:
            return None
        try:
            return self.resource_bag.get(unquote(parts.path.removeprefix("/")))
        except (KeyError, ResourceUriError):
            return None

    def _read(self, url: str) -> tuple[bytes, str, str]:
        parts = urlsplit(url)
        policy = self.policy
        allowed_schemes = {"file", "http", "https", "catalog"}
        if (
            policy is None
            or parts.scheme not in allowed_schemes
            or parts.hostname == "pyxsd.invalid"
        ):
            raise ResourcePolicyError(f"WeasyPrint denied resource {url!r}")
        base = self.base_uri
        if self.base_url == _MEMORY_BASE:
            base = None
        elif urlsplit(self.base_url).scheme == "file":
            base = _local_path(self.base_url)
        if parts.scheme == "file":
            if base is not None and classify_resource(base).kind == "remote":
                raise ResourcePolicyError(
                    f"WeasyPrint denied local file URI from remote input: {url!r}"
                )
            path = _local_path(url)
            data = policy.read(path, base=base, purpose="text")
            return data.content, _media_type(path), url
        if not isinstance(policy, CatalogResourcePolicy):
            raise ResourcePolicyError(
                f"WeasyPrint denied resource {url!r} without a catalog policy"
            )
        record: CatalogRecord | None
        if parts.scheme == "catalog":
            record = policy.catalog.resolve(url)
        else:
            record = min(
                (
                    record
                    for record in policy.catalog.records.values()
                    if isinstance(record, ResourceRecord) and record.url == url
                ),
                key=lambda record: str(record.id),
                default=None,
            )
        if not isinstance(record, ResourceRecord):
            raise ResourcePolicyError(f"WeasyPrint denied resource {url!r} without a catalog pin")
        data = policy.read(str(record.id), base=base, purpose="text")
        final_url = data.source_id
        if classify_resource(final_url).kind == "local":
            final_url = Path(final_url).as_uri()
        return data.content, record.media_type, final_url

    def fetch(self, url: str) -> Mapping[str, object]:
        """Return verified or authorized bytes, a media type, and their final URI.

        :raises ~pyxsd.ResourcePolicyError: A URL is denied.
        :raises ~pyxsd.pipeline.ResourceLimitError: A request exceeds a budget.
        :raises ~pyxsd.catalog.CatalogError: Catalog resolution or verification fails.
        :raises OSError: A policy cannot read an authorized resource.
        """
        self._fetches += 1
        _check_budget(self.budgets, "max_resource_fetches", self._fetches)
        # urljoin treats some references with an explicit scheme as relative
        # when the base uses that same scheme. Keep those references distinct.
        target = urldefrag(url if urlsplit(url).scheme else urljoin(self.base_url, url)).url
        member = self._bag_member(target)
        if member is None:
            content, media_type, final_url = self._read(target)
        else:
            content = member.read_bytes()
            media_type = member.media_type or _media_type(member.uri)
            final_url = target
        _check_budget(self.budgets, "max_resource_bytes", len(content))
        self._bytes += len(content)
        _check_budget(self.budgets, "max_total_resource_bytes", self._bytes)
        return {"string": content, "mime_type": media_type, "redirected_url": final_url}


class _StopRendering(BaseException):
    """Abort the renderer even when it normally logs and ignores fetch errors."""


class _HtmlRenderer(Protocol):
    def write_pdf(self, *, finisher: Callable[[object, object], None] | None = None) -> object: ...


class _HtmlFactory(Protocol):
    def __call__(
        self, *, string: bytes, base_url: str, url_fetcher: Callable[[str], object]
    ) -> _HtmlRenderer: ...


class _FetchResponseFactory(Protocol):
    def __call__(self, url: object, body: object, headers: Mapping[str, object], /) -> object: ...


def _load_renderer() -> tuple[_HtmlFactory, _FetchResponseFactory | None]:
    # WeasyPrint prints a banner to stdout when its native libraries are
    # missing; keep stdout reserved for the caller's own protocol (the
    # MCP worker frame, the runner reply, CLI reports).
    with redirect_stdout(io.StringIO()):
        module = import_module("weasyprint")
    html = getattr(module, "HTML", None)
    if not callable(html):
        raise ImportError("weasyprint.HTML is unavailable")
    # New renderers consume a URLFetcherResponse; older ones accept a mapping.
    response_type = getattr(getattr(module, "urls", None), "URLFetcherResponse", None)
    if response_type is None:
        return html, None
    # Keep the final URL for relative imports, but prevent the renderer from
    # reopening file-URL images instead of using the authorized response bytes.
    response = type("_InMemoryResponse", (response_type,), {"path": None})
    return html, cast("_FetchResponseFactory", response)


def _remediation() -> Remediation:
    return Remediation(
        "Use a Python environment with WeasyPrint and its native libraries available.",
        adapter_id=_ADAPTER_ID,
        capabilities=(_CAPABILITY,),
        configuration_keys=("provider_paths", "environment"),
        documentation_links=(_DOCS,),
    )


def _runner_remediation() -> Remediation:
    return Remediation(
        "Configure a prepared Python interpreter with the WeasyPrint extra "
        "(paths['runner-python'] or environment['PYXSD_RUNNER_PYTHON']).",
        adapter_id=_ADAPTER_ID,
        capabilities=(_CAPABILITY,),
        configuration_keys=("provider_paths", "environment"),
        documentation_links=(_DOCS,),
    )


def _runner_package_root() -> Path:
    """Return the directory holding the ``pyxsd_catalog`` package."""
    return Path(__file__).resolve().parents[2]


def _context_tables(context: object) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """Return the ``paths`` and ``environment`` tables a context carries."""
    if context is None:
        return {}, {}
    if isinstance(context, Mapping):
        paths, environment = context.get("paths"), context.get("environment")
    else:
        paths = getattr(context, "paths", None)
        environment = getattr(context, "environment", None)
    return (
        paths if isinstance(paths, Mapping) else {},
        environment if isinstance(environment, Mapping) else {},
    )


def _runner_python(context: object) -> str | None:
    """Resolve the prepared interpreter configured on *context*, if any."""
    paths, environment = _context_tables(context)
    candidate = paths.get("runner-python")
    if candidate is None and "PYXSD_RUNNER_PYTHON" in environment:
        candidate = environment["PYXSD_RUNNER_PYTHON"]
    if candidate is None:
        candidate = os.environ.get("PYXSD_RUNNER_PYTHON")
    if not isinstance(candidate, str) or not Path(candidate).is_absolute():
        return None
    return candidate


def _runner_environment() -> dict[str, str]:
    environment = {
        "PYTHONPATH": str(_runner_package_root()),
        "PYTHONUTF8": "1",
        "PATH": os.defpath,
    }
    if sys.platform == "darwin":
        # WeasyPrint's native libraries are typically found through the
        # dyld fallback path on macOS; the parent environment (which may
        # carry it) is deliberately not inherited, so name the standard
        # prefixes directly. Nonexistent entries are harmless to dyld.
        environment["DYLD_FALLBACK_LIBRARY_PATH"] = os.pathsep.join(
            ("/opt/homebrew/lib", "/usr/local/lib")
        )
    return environment


def _invoke_runner(python: str, argv: tuple[str, ...], payload: bytes, timeout: float):
    """Run one prepared-runner invocation under bounded local-process limits."""
    with TemporaryDirectory() as workspace:
        spec = LocalInvocation(
            executable=python,
            argv=argv,
            workspace=Path(workspace),
            environment=_runner_environment(),
            enforcement="prepared-python",
            input_mode="stdin",
        )
        return run_local(
            spec,
            input=payload,
            limits=ProcessLimits(
                timeout_seconds=timeout,
                max_stdout_bytes=_MAX_RUNNER_STDOUT_BYTES,
                max_stderr_bytes=_MAX_RUNNER_STDERR_BYTES,
            ),
        )


def _probe_runner(python: str) -> bool:
    """Report whether *python*'s runner answers the protocol-v1 probe."""
    try:
        result = _invoke_runner(
            python, ("-m", _RUNNER_MODULE, "--probe"), b"", _PROBE_TIMEOUT_SECONDS
        )
    except Exception:
        return False
    if result.returncode != 0:
        return False
    try:
        payload = _parse_json_object(result.stdout)
    except ProtocolError:
        return False
    protocol = payload.get("protocol")
    return (
        type(protocol) is int
        and protocol == 1
        and payload.get("capability") == _CAPABILITY
        and payload.get("ready") is True
    )


def _parse_runner_reply(stdout: bytes) -> bytes:
    """Return the PDF bytes of one successful runner reply."""
    try:
        payload = _parse_json_object(stdout)
    except ProtocolError as exc:
        raise AdapterExecutionError(
            "prepared runner returned a malformed reply",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        ) from exc
    protocol = payload.get("protocol")
    if type(protocol) is not int or protocol != 1:
        raise AdapterExecutionError(
            "prepared runner reply protocol mismatch",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    if payload.get("ok") is not True:
        error = payload.get("error")
        code = error.get("code") if isinstance(error, Mapping) else None
        message = error.get("message") if isinstance(error, Mapping) else None
        code_text = code if isinstance(code, str) and code else "conversion-failed"
        message_text = message if isinstance(message, str) and message else code_text
        if code_text == "renderer-unavailable":
            raise CapabilityUnavailable(
                code_text,
                f"prepared runner unavailable: {message_text}",
                adapter_id=_ADAPTER_ID,
                capabilities=(_CAPABILITY,),
                remediation=_runner_remediation(),
            )
        raise AdapterExecutionError(
            f"prepared runner failed ({code_text}): {message_text}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    output = payload.get("output")
    encoded = output.get("pdf") if isinstance(output, Mapping) else None
    if not isinstance(encoded, str) or not encoded:
        raise AdapterExecutionError(
            "prepared runner reply carries no pdf output",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    try:
        pdf = b64decode(encoded, validate=True)
    except (BinasciiError, ValueError) as exc:
        raise AdapterExecutionError(
            "prepared runner reply pdf is not valid base64",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        ) from exc
    if not pdf.startswith(PDF_MAGIC):
        raise AdapterExecutionError(
            "prepared runner reply does not start with %PDF magic",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    return pdf


def _convert_with_runner(
    python: str, request: Mapping[str, object], budgets: Mapping[str, object]
) -> bytes:
    """Encode *request*, run the prepared runner once, and return its PDF."""
    buffer = BytesIO()
    try:
        write_reply(buffer, request)
    except (ProtocolError, TypeError, ValueError) as exc:
        raise AdapterExecutionError(
            f"prepared runner request could not be encoded: {exc}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        ) from exc
    try:
        result = _invoke_runner(
            python,
            ("-m", _RUNNER_MODULE),
            buffer.getvalue(),
            budgets.get("runner_timeout_seconds", 60.0),  # type: ignore[arg-type]
        )
    except ProcessSpawnError as exc:
        remediation = _runner_remediation()
        raise CapabilityUnavailable(
            "capability-unavailable",
            f"prepared runner could not be started: {exc}",
            adapter_id=_ADAPTER_ID,
            capabilities=(_CAPABILITY,),
            remediation=remediation,
        ) from exc
    except LocalProcessError as exc:
        raise AdapterExecutionError(
            f"prepared runner did not complete: {exc}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        ) from exc
    except (TypeError, ValueError) as exc:
        raise AdapterExecutionError(
            f"invalid prepared runner timeout budget: {exc}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        ) from exc
    if result.returncode != 0:
        diagnostic = result.stderr.decode("utf-8", "replace").strip()[-2000:]
        raise AdapterExecutionError(
            f"prepared runner exited with status {result.returncode}: {diagnostic}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    return _parse_runner_reply(result.stdout)


def _inspect_package(document: object, adapter_id: str) -> XhtmlPackageInspection:
    """Verify *document* is one coherent XHTML package for a transport boundary.

    This is the only place a transport reads the primary bytes, member path,
    logical base, and bag. A stale tree, a package without its bag or
    primary member, or a missing reserved-origin reference fails here,
    before any renderer, process, or staging directory exists.

    :raises AdapterExecutionError: ``shape`` when the input is not an
        inspectable XHTML package; ``conversion`` when the retained tree
        cannot be serialized.
    """
    try:
        return inspect_xhtml_package(cast("PipelineDocument", document))
    except XhtmlPackageError as exc:
        reason: Literal["shape", "conversion"] = (
            "conversion" if isinstance(exc.__cause__, XsltSerializationError) else "shape"
        )
        raise AdapterExecutionError(
            f"WeasyPrint requires an inspected XHTML package: {exc}",
            adapter_id=adapter_id,
            reason=reason,
        ) from exc


@dataclass(frozen=True, kw_only=True, slots=True)
class WeasyPrintTransform:
    """Render one inspected XHTML package and derive a binary PDF in memory.

    ``html_factory`` is the renderer's HTML constructor. ``fetcher`` supplies
    the resource policy configuration; at run time its bag and base URI are
    replaced by the inspected package's, and each render starts a fresh fetch
    budget. ``max_input_bytes`` and ``max_output_bytes`` bound the primary
    bytes and returned PDF sizes when supplied as run budgets.
    """

    html_factory: _HtmlFactory
    fetcher: PolicyUrlFetcher
    output_format: FormatRef = _PDF_FORMAT
    _response_factory: _FetchResponseFactory | None = None
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Return a fresh PDF document or raise an operational adapter error."""
        from pyxsd.xdm import as_xdm

        document = input.document
        package = _inspect_package(document, self.adapter_id)
        budgets = {**self.fetcher.budgets, **context.budgets}
        fetcher = replace(
            self.fetcher,
            resource_bag=package.resources,
            base_uri=package.base_uri,
            budgets=budgets,
        )
        fetch_failure: tuple[str, Exception] | None = None

        def fetch_url(url: str) -> object:
            nonlocal fetch_failure
            if fetch_failure is not None:
                raise _StopRendering
            try:
                response = fetcher.fetch(url)
                if self._response_factory is None:
                    return dict(response)
                return self._response_factory(
                    response["redirected_url"],
                    response["string"],
                    {"Content-Type": response["mime_type"]},
                )
            except Exception as exc:
                fetch_failure = (url, exc)
                raise _StopRendering from exc

        try:
            xhtml = package.primary_bytes
            _check_budget(budgets, "max_input_bytes", len(xhtml))
            with policy_compilation(fetcher.policy, root_read=False):
                pdf = self.html_factory(
                    string=xhtml, base_url=fetcher.base_url, url_fetcher=fetch_url
                ).write_pdf(finisher=strip_generator_marker)
            if not isinstance(pdf, bytes) or not pdf:
                raise TypeError("WeasyPrint write_pdf() must return nonempty bytes")
            if not pdf.startswith(PDF_MAGIC):
                raise TypeError("WeasyPrint write_pdf() must return PDF bytes")
            _check_budget(budgets, "max_output_bytes", len(pdf))
        except Exception as exc:
            raise AdapterExecutionError(
                f"WeasyPrint could not render PDF: {exc}",
                adapter_id=self.adapter_id,
                reason="conversion",
            ) from exc
        finally:
            if fetch_failure is not None:
                url, error = fetch_failure
                raise AdapterExecutionError(
                    f"WeasyPrint could not fetch {url!r}: {error}",
                    adapter_id=self.adapter_id,
                    reason="conversion",
                ) from error
        return document.replace_xdm(
            as_xdm(pdf), action_id=context.action_id, format=self.output_format
        )


def _runner_request(package: XhtmlPackageInspection) -> dict[str, object]:
    """Build the version-1 request that carries one inspected package.

    The request names the primary member and the logical base, carries the
    verified primary bytes with their digest, and lists every bag member.
    The runner reconstructs the same logical package from these values; no
    transport-side path or invoice member name is sent.
    """
    resources = [
        {
            "uri": member.uri,
            "media_type": member.media_type,
            "data": b64encode(member.read_bytes()).decode("ascii"),
        }
        for member in package.resources.resources
    ]
    return {
        "protocol": 1,
        "capability": _CAPABILITY,
        "input": {
            "document_uri": package.member_path,
            "base_uri": package.base_uri,
            "xhtml": b64encode(package.primary_bytes).decode("ascii"),
            "sha256": sha256(package.primary_bytes).hexdigest(),
            "resources": resources,
        },
    }


@dataclass(frozen=True, kw_only=True, slots=True)
class WeasyPrintRunnerTransform:
    """Derive a binary PDF by delegating a package to a prepared runner."""

    python: str
    budgets: Mapping[str, object] = field(default_factory=dict)
    output_format: FormatRef = _PDF_FORMAT
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "budgets", MappingProxyType(dict(self.budgets)))

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Send the inspected package to the runner once; no fallback occurs."""
        from pyxsd.xdm import as_xdm

        budgets: dict[str, object] = {**self.budgets, **context.budgets}
        package = _inspect_package(input.document, self.adapter_id)
        _check_budget(budgets, "max_input_bytes", len(package.primary_bytes))  # type: ignore[arg-type]
        pdf = _convert_with_runner(self.python, _runner_request(package), budgets)
        _check_budget(budgets, "max_output_bytes", len(pdf))  # type: ignore[arg-type]
        return input.document.replace_xdm(
            as_xdm(pdf), action_id=context.action_id, format=self.output_format
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class WeasyPrintCliTransform:
    """Derive a binary PDF by running the confined WeasyPrint CLI once.

    ``cli`` is the resolved executable the workspace wrapper execs.
    ``profile_file`` is the operator-supplied confinement profile, when
    configured; otherwise the platform default profile is built for the
    staged workspace. ``path_env`` is the configured ``PATH`` used to
    locate ``bwrap`` on linux. ``denied_roots`` names absolute roots the
    profile must deny reads from (used to prove denied asset reads).
    """

    cli: str
    profile_file: str | None
    path_env: str | None
    budgets: Mapping[str, object] = field(default_factory=dict)
    denied_roots: tuple[str, ...] = ()
    output_format: FormatRef = _PDF_FORMAT
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "budgets", MappingProxyType(dict(self.budgets)))
        object.__setattr__(self, "denied_roots", tuple(self.denied_roots))

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Stage the inspected package and run the confined CLI once; no fallback occurs."""
        from pyxsd.xdm import as_xdm

        document = input.document
        package = _inspect_package(document, self.adapter_id)
        budgets: dict[str, object] = {**self.budgets, **context.budgets}
        _check_budget(budgets, "max_input_bytes", len(package.primary_bytes))  # type: ignore[arg-type]
        # The primary is staged by its member path below; every other bag
        # member is staged beside it under its own path.
        primary = package.resources.get(package.member_path)
        members = tuple(member for member in package.resources.resources if member is not primary)
        pdf = _cli_transport.run_cli_conversion(
            cli=self.cli,
            profile_file=self.profile_file,
            denied_roots=self.denied_roots,
            path_env=self.path_env,
            base_uri=package.base_uri,
            document_uri=package.member_path,
            document_media_type=primary.media_type,
            xhtml=package.primary_bytes,
            resources=members,
            budgets=budgets,
        )
        return document.replace_xdm(
            as_xdm(pdf), action_id=context.action_id, format=self.output_format
        )


class WeasyPrintProvider:
    """Probe an installed WeasyPrint and prepare a policy-mediated PDF transform.

    The transform renders inspected ``format/xhtml-package`` documents: the
    primary bytes, the package resource bag, and the logical base URI all
    come from the input document itself, whichever package revision
    composed it. The execution context contributes only the resource policy
    and run budgets.
    """

    def __init__(self) -> None:
        self._cli_probe_cache: dict[
            tuple[str, tuple[int, int, int, int], str | None, str | None, str, str | None], bool
        ] = {}

    def probe(self, context: ProviderContext) -> ProviderProbe:
        """Report rendering capability and optional distribution diagnostics.

        The probe is configuration-aware: when the in-process renderer
        cannot load but a configured prepared runner or confined CLI
        transport is available, the provider still reports the capability
        available, because transport selection (not this probe) decides
        which mode a formula step uses. With no configured transport the
        probe stays unavailable with the in-process remediation.
        """
        load_error: ImportError | OSError | None = None
        try:
            _load_renderer()
        except (ImportError, OSError) as exc:
            load_error = exc
        if load_error is not None and not (
            self.supports_transport("runner", None, context)
            or self.supports_transport("cli", None, context)
        ):
            return ProviderProbe(
                context.provider_id,
                False,
                frozenset(),
                None,
                None,
                {"error": f"{type(load_error).__name__}: {load_error}"},
                _remediation(),
            )
        try:
            observed_version = version("weasyprint")
        except PackageNotFoundError:
            observed_name, observed_version = "WeasyPrint", None
        else:
            observed_name = "WeasyPrint"
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({_CAPABILITY}),
            observed_name,
            observed_version,
            {},
            None,
        )

    def supports_transport(
        self, transport: str, policy: ResourcePolicy | None = None, context: object = None
    ) -> bool:
        """Report in-process, runner, and CLI availability without converting.

        ``context`` (a provider or execution context, when supplied)
        carries the configured prepared interpreter and CLI/profile
        paths; without one the runner and CLI transports are unavailable
        rather than guessing the parent interpreter or PATH. The CLI
        check may run a bounded confined ``--version`` probe (cached per
        adapter instance); it never starts a conversion.
        """
        if transport == "in-process":
            try:
                return find_spec("weasyprint") is not None
            except (ImportError, AttributeError, ValueError):
                return False
        if transport == "runner":
            python = _runner_python(context)
            return python is not None and _probe_runner(python)
        if transport == "cli":
            return self._supports_cli(context)
        return False

    def _supports_cli(self, context: object) -> bool:
        """Report confined CLI availability from *context* configuration."""
        paths, environment = _context_tables(context)
        cli = _cli_transport.resolve_cli(paths, environment)
        if cli is None:
            return False
        identity = _cli_transport.cli_identity(cli)
        if identity is None:
            return False
        path_env = _cli_transport.environment_path(environment)
        try:
            profile_file = _cli_transport.resolve_profile_file(paths, environment)
            _cli_transport.check_confinement(profile_file, path_env)
            if profile_file is not None:
                _cli_transport.check_supplied_profile(profile_file)
        except CapabilityUnavailable:
            return False
        # The cache key identifies the actual binary (stat identity, not
        # just its path) and the profile file's current contents, so
        # replacing either re-probes instead of reusing a stale result.
        key = (
            cli,
            identity,
            profile_file,
            _cli_transport.profile_digest(profile_file),
            _cli_transport.platform_name(),
            path_env,
        )
        if key in self._cli_probe_cache:
            return self._cli_probe_cache[key]
        result = _cli_transport.probe_cli(cli=cli, profile_file=profile_file, path_env=path_env)
        self._cli_probe_cache[key] = result
        return result

    def transform(
        self,
        record: TransformRecord,
        *,
        resources: Mapping[str, ResolvedResource],
        context: ProviderExecutionContext,
    ) -> TransformAdapter:
        """Prepare in-memory or prepared-runner rendering with caller budgets.

        Renderer resource URLs are resolved against the input document's
        inspected package bag and the caller's policy rather than
        interpreted as named transform resources.

        :raises CapabilityUnavailable: The renderer cannot be imported, the
            selected transport is unsupported, or no prepared interpreter
            is configured for the runner transport.
        :raises AdapterExecutionError: The target is not a binary PDF.
        """
        if context.transport == "runner":
            target = context.output_format or _PDF_FORMAT
            if target.media_type != "application/pdf" or target.representation != "binary":
                raise AdapterExecutionError(
                    "WeasyPrint requires a binary PDF output format",
                    adapter_id=_ADAPTER_ID,
                    reason="shape",
                )
            python = _runner_python(context)
            if python is None:
                remediation = _runner_remediation()
                raise CapabilityUnavailable(
                    "capability-unavailable",
                    remediation.summary,
                    adapter_id=str(record.provider),
                    capabilities=(_CAPABILITY,),
                    remediation=remediation,
                )
            return WeasyPrintRunnerTransform(
                python=python, budgets=context.budgets, output_format=target
            )
        if context.transport == "cli":
            target = context.output_format or _PDF_FORMAT
            if target.media_type != "application/pdf" or target.representation != "binary":
                raise AdapterExecutionError(
                    "WeasyPrint requires a binary PDF output format",
                    adapter_id=_ADAPTER_ID,
                    reason="shape",
                )
            paths, environment = _context_tables(context)
            cli = _cli_transport.resolve_cli(paths, environment)
            if cli is None:
                remediation = _cli_transport.cli_remediation()
                raise CapabilityUnavailable(
                    "capability-unavailable",
                    remediation.summary,
                    adapter_id=str(record.provider),
                    capabilities=(_CAPABILITY,),
                    remediation=remediation,
                )
            profile_file = _cli_transport.resolve_profile_file(paths, environment)
            path_env = _cli_transport.environment_path(environment)
            _cli_transport.check_confinement(profile_file, path_env)
            if profile_file is not None:
                _cli_transport.check_supplied_profile(profile_file)
            return WeasyPrintCliTransform(
                cli=cli,
                profile_file=profile_file,
                path_env=path_env,
                budgets=context.budgets,
                output_format=target,
            )
        if context.transport is not None and context.transport != "in-process":
            remediation = _remediation()
            raise CapabilityUnavailable(
                "capability-unavailable",
                f"transport {context.transport!r} is unavailable for WeasyPrint",
                adapter_id=str(record.provider),
                capabilities=(_CAPABILITY,),
                remediation=remediation,
            )
        try:
            html, response = _load_renderer()
        except (ImportError, OSError) as exc:
            remediation = _remediation()
            raise CapabilityUnavailable(
                "capability-unavailable",
                remediation.summary,
                adapter_id=str(record.provider),
                capabilities=(_CAPABILITY,),
                remediation=remediation,
            ) from exc
        target = context.output_format or _PDF_FORMAT
        if target.media_type != "application/pdf" or target.representation != "binary":
            raise AdapterExecutionError(
                "WeasyPrint requires a binary PDF output format",
                adapter_id=_ADAPTER_ID,
                reason="shape",
            )
        return WeasyPrintTransform(
            html_factory=html,
            fetcher=PolicyUrlFetcher(
                policy=context.resource_policy,
                budgets=context.budgets,
            ),
            output_format=target,
            _response_factory=response,
        )


provider = WeasyPrintProvider
