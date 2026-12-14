"""Compose an XHTML document and its stylesheet into a resource package.

The composition is renderer-independent: it serializes the input XHTML with
the same parameters the former core WeasyPrint path used, and packages the
serialized bytes together with the verified stylesheet under one reserved
base URI. Relative assets resolve from the package bag; anything missing at
that reserved origin is denied by downstream fetchers rather than fetched.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, ClassVar

from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError
from pyxsd.pipeline.resources import PipelineResource, ResourceBag
from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.xslt.serialization.parameters import SerializationParameters
from pyxsd.xslt.serialization.serializer import Serializer

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pyxsd.catalog.records import TransformRecord
    from pyxsd.catalog.resources import ResolvedResource
    from pyxsd.pipeline.adapters import AdapterContext, TransformAdapter, TransformInput
    from pyxsd.pipeline.providers import ProviderExecutionContext
    from pyxsd.providers.base import ProviderContext
    from pyxsd.resource_policy import ResourcePolicy

__all__ = ["XhtmlResourcesProvider", "XhtmlResourcesTransform", "provider"]

_CAPABILITY = "compose.xhtml.resources"
_ADAPTER_ID = "pyxsd-catalog-xhtml-resources"
_PACKAGE_BASE_URI = "https://pyxsd.invalid/invoice.xhtml"
_PACKAGE_FORMAT = FormatRef(
    "application/vnd.pyxsd.xhtml-package",
    catalog_id="catalog:pyxsd.official/format/xhtml-package@1",
    representation="resource-package",
)
_XHTML_URI = "invoice.xhtml"
_CSS_URI = "styles/invoice.css"


@dataclass(frozen=True, kw_only=True, slots=True)
class XhtmlResourcesTransform:
    """Package the input XHTML tree and the verified stylesheet resources.

    ``stylesheet`` is the verified catalog resource named ``stylesheet`` by
    the transform record, read when the transform runs. The package keeps
    the input's XDM tree by identity; only the serialized bytes and the
    stylesheet bytes are added as bag members.
    """

    stylesheet: ResolvedResource | None
    output_format: FormatRef = _PACKAGE_FORMAT
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Return a fresh package document derived from the input document."""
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
            parameters = SerializationParameters(
                method="xhtml",
                html_version="5.0",
                omit_xml_declaration=True,
                byte_order_mark=True,
            )
            xhtml = Serializer.encode(
                Serializer.serialize(input.document.xdm, parameters), parameters
            )
        except Exception as exc:
            raise AdapterExecutionError(
                f"XHTML composition could not serialize the XHTML document: {exc}",
                adapter_id=self.adapter_id,
                reason="conversion",
            ) from exc
        source = SourceRef(
            source_id=_PACKAGE_BASE_URI,
            base_uri=_PACKAGE_BASE_URI,
            sha256=sha256(xhtml).hexdigest(),
        )
        resources = ResourceBag(
            (
                PipelineResource.from_bytes(
                    _XHTML_URI, xhtml, media_type="application/xhtml+xml", origin=source
                ),
                PipelineResource.from_bytes(
                    _CSS_URI, stylesheet, media_type="text/css", origin=source
                ),
            )
        )
        provenance = DocumentProvenance(
            source, parents=(input.document.provenance,), action_id=context.action_id
        )
        return PipelineDocument(
            input.document.xdm, self.output_format, provenance=provenance, resources=resources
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
        """Prepare composition from the verified ``stylesheet`` resource."""
        return XhtmlResourcesTransform(
            stylesheet=resources.get("stylesheet"),
            output_format=context.output_format or _PACKAGE_FORMAT,
        )


provider = XhtmlResourcesProvider
