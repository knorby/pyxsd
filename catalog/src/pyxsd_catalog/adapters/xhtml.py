"""Compose an XHTML document and its stylesheet into a resource package.

The composition is renderer-independent. Revision 1 keeps the legacy invoice
package contract: its fixed invoice member paths, base URI, serialization
parameters, and serialized bytes are unchanged. Revision 2 uses general
composition with the document member, optional logical base, stylesheet, and
assets supplied by transform settings and verified catalog resources. Both
formats may carry the stylesheet and nested assets; relative references resolve
from the package bag and reserved-origin misses are denied downstream.
"""

from __future__ import annotations

import posixpath
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, ClassVar, Literal

from pyxsd.formats.xhtml import XhtmlPackageError, compose_xhtml
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError, ResourceUriError
from pyxsd.pipeline.resources import PipelineResource, ResourceBag
from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.xslt import SerializationParameters, XsltSerializationError, encode_xdm

if TYPE_CHECKING:
    from pyxsd.catalog.records import TransformRecord
    from pyxsd.catalog.resources import ResolvedResource
    from pyxsd.pipeline.adapters import AdapterContext, TransformAdapter, TransformInput
    from pyxsd.pipeline.providers import ProviderExecutionContext
    from pyxsd.providers.base import ProviderContext
    from pyxsd.resource_policy import ResourcePolicy

__all__ = [
    "XhtmlPackageTransform",
    "XhtmlResourcesProvider",
    "XhtmlResourcesTransform",
    "provider",
]

_CAPABILITY = "compose.xhtml.resources"
_ADAPTER_ID = "pyxsd-catalog-xhtml-resources"
_LEGACY_PACKAGE_BASE_URI = "https://pyxsd.invalid/invoice.xhtml"
_LEGACY_XHTML_URI = "invoice.xhtml"
_LEGACY_CSS_URI = "styles/invoice.css"
_LEGACY_PACKAGE_FORMAT = FormatRef(
    "application/vnd.pyxsd.xhtml-package",
    catalog_id="catalog:pyxsd.official/format/xhtml-package@1",
    representation="resource-package",
)
_PACKAGE_FORMAT = FormatRef(
    "application/vnd.pyxsd.xhtml-package",
    catalog_id="catalog:pyxsd.official/format/xhtml-package@2",
    representation="resource-package",
)
_LEGACY_SERIALIZATION = SerializationParameters(
    method="xhtml",
    html_version="5.0",
    omit_xml_declaration=True,
    byte_order_mark=True,
)
_ASSET_MEDIA_TYPES = {
    ".css": "text/css",
    ".gif": "image/gif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}


def _asset_media_type(member: str) -> str | None:
    return _ASSET_MEDIA_TYPES.get(posixpath.splitext(member)[1].lower())


def _resource_origin(resolved: ResolvedResource) -> SourceRef:
    return SourceRef(resolved.source, sha256=resolved.digest)


@dataclass(frozen=True, kw_only=True, slots=True)
class XhtmlResourcesTransform:
    """Package the legacy invoice XHTML and stylesheet resources.

    Revision 1 keeps its invoice member paths, base URI, and serialization
    parameters exactly. The serialized bytes retain their automatic
    content-type metadata, and the document tree is parsed from those same
    bytes so the fixed package snapshot stays inspectable.
    """

    stylesheet: ResolvedResource | None
    output_format: FormatRef = _LEGACY_PACKAGE_FORMAT
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Return a fresh legacy invoice package derived from the input document."""
        if self.stylesheet is None:
            raise AdapterExecutionError(
                "XHTML composition requires a verified stylesheet resource named 'stylesheet'",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        try:
            stylesheet = self.stylesheet.read_bytes()
        except Exception as exc:
            raise AdapterExecutionError(
                f"XHTML composition could not read the stylesheet: {exc}",
                adapter_id=self.adapter_id,
                reason="conversion",
            ) from exc
        try:
            xhtml = encode_xdm(input.document.xdm, _LEGACY_SERIALIZATION)
            source = SourceRef(
                _LEGACY_PACKAGE_BASE_URI,
                _LEGACY_PACKAGE_BASE_URI,
                sha256(xhtml).hexdigest(),
            )
            primary = PipelineResource.from_bytes(
                _LEGACY_XHTML_URI,
                xhtml,
                media_type="application/xhtml+xml",
                origin=source,
            )
            snapshot = primary.to_xdm()
        except Exception as exc:
            raise AdapterExecutionError(
                f"XHTML composition could not serialize the XHTML document: {exc}",
                adapter_id=self.adapter_id,
                reason="conversion",
            ) from exc
        resources = ResourceBag(
            (
                primary,
                PipelineResource.from_bytes(
                    _LEGACY_CSS_URI,
                    stylesheet,
                    media_type="text/css",
                    origin=source,
                ),
            )
        )
        provenance = DocumentProvenance(
            source, parents=(input.document.provenance,), action_id=context.action_id
        )
        return PipelineDocument(
            (snapshot,), self.output_format, provenance=provenance, resources=resources
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class XhtmlPackageTransform:
    """Compose a general XHTML package from settings and verified resources."""

    document_uri: str
    base_uri: str | None
    stylesheet: ResolvedResource | None
    stylesheet_uri: str
    assets: tuple[tuple[str, str, ResolvedResource | None], ...]
    output_format: FormatRef = _PACKAGE_FORMAT
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Return a fresh package built with the supported XHTML composition."""
        if self.stylesheet is None:
            raise AdapterExecutionError(
                "XHTML composition requires a verified stylesheet resource named 'stylesheet'",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        try:
            stylesheet_bytes = self.stylesheet.read_bytes()
        except Exception as exc:
            raise AdapterExecutionError(
                f"XHTML composition could not read the stylesheet: {exc}",
                adapter_id=self.adapter_id,
                reason="conversion",
            ) from exc
        try:
            stylesheet = PipelineResource.from_bytes(
                self.stylesheet_uri,
                stylesheet_bytes,
                media_type="text/css",
                origin=_resource_origin(self.stylesheet),
            )
            assets = []
            for member, key, resolved in self.assets:
                if resolved is None:
                    raise AdapterExecutionError(
                        f"XHTML composition requires a verified asset resource {key!r} "
                        f"for member {member!r}",
                        adapter_id=self.adapter_id,
                        reason="shape",
                    )
                try:
                    data = resolved.read_bytes()
                except Exception as exc:
                    raise AdapterExecutionError(
                        f"XHTML composition could not read asset {member!r}: {exc}",
                        adapter_id=self.adapter_id,
                        reason="conversion",
                    ) from exc
                assets.append(
                    PipelineResource.from_bytes(
                        member,
                        data,
                        media_type=_asset_media_type(member),
                        origin=_resource_origin(resolved),
                    )
                )
        except ResourceUriError as exc:
            raise AdapterExecutionError(
                f"XHTML composition has an invalid package member path: {exc}",
                adapter_id=self.adapter_id,
                reason="shape",
            ) from exc
        try:
            return compose_xhtml(
                input.document,
                document_uri=self.document_uri,
                stylesheet=stylesheet,
                assets=tuple(assets),
                base_uri=self.base_uri,
                output_format=self.output_format,
                action_id=context.action_id,
            )
        except XhtmlPackageError as exc:
            reason: Literal["shape", "conversion"] = (
                "conversion" if isinstance(exc.__cause__, XsltSerializationError) else "shape"
            )
            raise AdapterExecutionError(
                f"XHTML composition failed: {exc}",
                adapter_id=self.adapter_id,
                reason=reason,
            ) from exc


def _required_setting(settings: Mapping[str, object], name: str) -> str:
    value = settings.get(name)
    if not isinstance(value, str) or not value:
        raise AdapterExecutionError(
            f"XHTML composition requires a nonempty string {name!r} setting",
            adapter_id=_ADAPTER_ID,
            reason="shape",
        )
    return value


def _package_transform(
    record: TransformRecord,
    resources: Mapping[str, ResolvedResource],
    context: ProviderExecutionContext,
) -> XhtmlPackageTransform:
    settings = record.settings
    document_uri = _required_setting(settings, "document_uri")
    stylesheet_uri = _required_setting(settings, "stylesheet_uri")
    _required_setting(settings, "stylesheet")
    base_uri = settings.get("base_uri")
    if base_uri is not None and not isinstance(base_uri, str):
        raise AdapterExecutionError(
            "XHTML composition 'base_uri' must be a string or omitted",
            adapter_id=_ADAPTER_ID,
            reason="shape",
        )
    raw_assets = settings.get("assets", {})
    if not isinstance(raw_assets, Mapping):
        raise AdapterExecutionError(
            "XHTML composition 'assets' must be a mapping of member paths to resource names",
            adapter_id=_ADAPTER_ID,
            reason="shape",
        )
    assets = []
    for member, key in raw_assets.items():
        if not isinstance(member, str) or not member or not isinstance(key, str) or not key:
            raise AdapterExecutionError(
                "XHTML composition 'assets' must map nonempty member paths to resource names",
                adapter_id=_ADAPTER_ID,
                reason="shape",
            )
        assets.append((member, key, resources.get(key)))
    return XhtmlPackageTransform(
        document_uri=document_uri,
        base_uri=base_uri,
        stylesheet=resources.get("stylesheet"),
        stylesheet_uri=stylesheet_uri,
        assets=tuple(assets),
        output_format=context.output_format or _PACKAGE_FORMAT,
    )


class XhtmlResourcesProvider:
    """Compose XHTML documents with their stylesheet into resource packages."""

    def probe(self, context: ProviderContext) -> ProviderProbe:
        """Report the composition capability; no optional dependency is needed."""
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({_CAPABILITY}),
            "pyxsd XHTML resources",
            None,
            {},
            None,
        )

    def supports_transport(self, transport: str, policy: ResourcePolicy | None = None) -> bool:
        """Composition runs in-process; it never starts another transport."""
        return transport == "in-process"

    def transform(
        self,
        record: TransformRecord,
        *,
        resources: Mapping[str, ResolvedResource],
        context: ProviderExecutionContext,
    ) -> TransformAdapter:
        """Prepare legacy or general composition from the transform revision."""
        if record.revision == "2":
            return _package_transform(record, resources, context)
        return XhtmlResourcesTransform(
            stylesheet=resources.get("stylesheet"),
            output_format=context.output_format or _LEGACY_PACKAGE_FORMAT,
        )


provider = XhtmlResourcesProvider
