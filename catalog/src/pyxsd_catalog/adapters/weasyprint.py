"""Render an XHTML resource package to PDF with WeasyPrint, when installed.

This adapter ports the policy-mediated in-memory rendering formerly kept in
the core pipeline. WeasyPrint itself is an optional dependency of the
``pyxsd-catalog[weasyprint]`` extra and is imported lazily, only when the
provider is probed or a transform is prepared; importing this module never
imports the renderer. Resource requests made by the renderer are resolved
against the input document's resource bag first and the caller's resource
policy second, under the same budgets and denials as the former core path.
In particular, misses at the reserved ``pyxsd.invalid`` package origin are
denied rather than fetched, and there is no default renderer fetcher.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol, cast
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from urllib.request import url2pathname

from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import ResourceRecord
from pyxsd.pipeline.errors import (
    AdapterExecutionError,
    CapabilityUnavailable,
    Remediation,
    ResourceLimitError,
    ResourceUriError,
)
from pyxsd.pipeline.values import FormatRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.resource_policy import ResourcePolicyError, policy_compilation
from pyxsd.resource_refs import MEMORY_SOURCE, classify_resource

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from pyxsd.catalog.records import CatalogRecord, TransformRecord
    from pyxsd.catalog.resources import ResolvedResource
    from pyxsd.pipeline.adapters import AdapterContext, TransformAdapter, TransformInput
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.providers import ProviderExecutionContext
    from pyxsd.pipeline.resources import PipelineResource, ResourceBag
    from pyxsd.providers.base import ProviderContext
    from pyxsd.resource_policy import ResourcePolicy

__all__ = ["PolicyUrlFetcher", "WeasyPrintProvider", "WeasyPrintTransform", "provider"]

_CAPABILITY = "render.xhtml.pdf"
_ADAPTER_ID = "pyxsd-catalog-weasyprint"
_DOCS = "https://doc.courtbouillon.org/weasyprint/stable/first_steps.html"
_PDF_FORMAT = FormatRef("application/pdf", representation="binary")
# A base makes relative requests reach the fetcher even for an anonymous input.
# Misses at this reserved origin are never passed to the underlying policy.
_MEMORY_BASE = "https://pyxsd.invalid/"
_RESOURCE_TYPES = {".css": "text/css", ".svg": "image/svg+xml"}


def _check_budget(budgets: Mapping[str, int], name: str, value: int) -> None:
    limit = budgets.get(name, value)
    if value > limit:
        raise ResourceLimitError(f"{name}={limit} exceeded ({value})")


def _media_type(path: str) -> str:
    return _RESOURCE_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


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
    URI is given. A matching bag member takes precedence. Remaining local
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
        if self.resource_bag is None:
            return None
        directory = urljoin(self.base_url, ".")
        if not url.startswith(directory):
            return None
        try:
            return self.resource_bag.get(unquote(url[len(directory) :]))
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
    def write_pdf(self) -> object: ...


class _HtmlFactory(Protocol):
    def __call__(
        self, *, string: bytes, base_url: str, url_fetcher: Callable[[str], object]
    ) -> _HtmlRenderer: ...


class _FetchResponseFactory(Protocol):
    def __call__(self, url: object, body: object, headers: Mapping[str, object], /) -> object: ...


def _load_renderer() -> tuple[_HtmlFactory, _FetchResponseFactory | None]:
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


@dataclass(frozen=True, kw_only=True, slots=True)
class WeasyPrintTransform:
    """Serialize the input XHTML package and derive a binary PDF in memory.

    ``html_factory`` is the renderer's HTML constructor. ``fetcher`` supplies
    the policy configuration taken from the package document's resource bag
    and base URI; each render starts a fresh fetch budget.
    ``max_input_bytes`` and ``max_output_bytes`` bound serialized XHTML and
    returned PDF sizes when supplied as run budgets.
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
        from pyxsd.xdm.nodes import XdmDocument
        from pyxsd.xslt.serialization.parameters import SerializationParameters
        from pyxsd.xslt.serialization.serializer import Serializer

        document = input.document
        try:
            tree = document.tree
        except TypeError as exc:
            raise AdapterExecutionError(
                "WeasyPrint requires an XHTML document", adapter_id=self.adapter_id, reason="shape"
            ) from exc
        root = tree.root_element if isinstance(tree, XdmDocument) else tree
        if getattr(root, "name", None) != "{http://www.w3.org/1999/xhtml}html":
            raise AdapterExecutionError(
                "WeasyPrint requires an XHTML html element",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        budgets = {**self.fetcher.budgets, **context.budgets}
        fetcher = replace(self.fetcher, budgets=budgets)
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
            parameters = SerializationParameters(
                method="xhtml", html_version="5.0", omit_xml_declaration=True, byte_order_mark=True
            )
            xhtml = Serializer.encode(Serializer.serialize(document.xdm, parameters), parameters)
            _check_budget(budgets, "max_input_bytes", len(xhtml))
            with policy_compilation(fetcher.policy, root_read=False):
                pdf = self.html_factory(
                    string=xhtml, base_url=fetcher.base_url, url_fetcher=fetch_url
                ).write_pdf()
            if not isinstance(pdf, bytes) or not pdf:
                raise TypeError("WeasyPrint write_pdf() must return nonempty bytes")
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


class WeasyPrintProvider:
    """Probe an installed WeasyPrint and prepare a policy-mediated PDF transform.

    The transform renders ``format/xhtml-package@1`` documents: the XHTML
    tree, the package resource bag, and the package base URI all come from
    the input document through the execution context.
    """

    def probe(self, context: ProviderContext) -> ProviderProbe:
        """Report rendering capability and optional distribution diagnostics."""
        try:
            _load_renderer()
        except (ImportError, OSError) as exc:
            return ProviderProbe(
                context.provider_id,
                False,
                frozenset(),
                None,
                None,
                {"error": f"{type(exc).__name__}: {exc}"},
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

    def supports_transport(self, transport: str, policy: ResourcePolicy | None = None) -> bool:
        """WeasyPrint runs in-process in this slice; probing starts no conversion."""
        return transport == "in-process"

    def transform(
        self,
        record: TransformRecord,
        *,
        resources: Mapping[str, ResolvedResource],
        context: ProviderExecutionContext,
    ) -> TransformAdapter:
        """Prepare in-memory rendering with the caller's policy and budgets.

        Renderer resource URLs are resolved against the package's resource
        bag and policy rather than interpreted as named transform resources.

        :raises CapabilityUnavailable: The renderer cannot be imported.
        :raises AdapterExecutionError: The target is not a binary PDF.
        """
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
                resource_bag=context.resource_bag,
                base_uri=context.base_uri,
                budgets=context.budgets,
            ),
            output_format=target,
            _response_factory=response,
        )


provider = WeasyPrintProvider
