"""Generalized XHTML package composition and legacy invoice compatibility."""

from __future__ import annotations

import importlib.resources
import sys
from hashlib import sha256
from types import SimpleNamespace
from typing import cast

from pyxsd_catalog.adapters.xhtml import XhtmlResourcesProvider

from pyxsd.catalog import (
    CatalogResourcePolicy,
    FetchMode,
    FormatRecord,
    ImplementationRecord,
    ResolvedResource,
    ResourceCache,
    TransformRecord,
    VerifiedResourceStore,
)
from pyxsd.formats.xhtml import inspect_xhtml_package
from pyxsd.pipeline import (
    AdapterContext,
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    SourceRef,
    TransformInput,
)
from pyxsd.pipeline.providers import ProviderExecutionContext
from pyxsd.providers import ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.xdm.nodes import XdmDocument

NS = "catalog:pyxsd.official"
XHTML_FORMAT_ID = f"{NS}/format/xhtml@1"
XHTML_PACKAGE_FORMAT_ID = f"{NS}/format/xhtml-package@2"
RESOURCES_TRANSFORM_ID = f"{NS}/transform/xhtml-resources@2"
XHTML_FORMAT = FormatRef(
    "application/xhtml+xml",
    catalog_id=XHTML_FORMAT_ID,
    representation="xdm-document",
)
XHTML_PACKAGE_FORMAT = FormatRef(
    "application/vnd.pyxsd.xhtml-package",
    catalog_id=XHTML_PACKAGE_FORMAT_ID,
    representation="resource-package",
)
XHTML = (
    b'<html xmlns="http://www.w3.org/1999/xhtml"><head>'
    b'<link rel="stylesheet" type="text/css" href="styles/invoice.css"/></head>'
    b"<body><p>Invoice</p></body></html>"
)
LEGACY_XHTML_BYTES = (
    b'\xef\xbb\xbf<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml"><head>'
    b'<meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />'
    b'<link rel="stylesheet" type="text/css" href="styles/invoice.css" />'
    b"</head><body><p>Invoice</p></body></html>"
)
ARTICLE_CSS = b"body { color: navy }"
ARTICLE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4">'
    b'<rect width="4" height="4"/></svg>'
)
ARTICLE_XHTML = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
    "<title>Article</title>"
    '<link rel="stylesheet" type="text/css" href="../../styles/site.css"/></head>'
    "<body><p>Article</p>"
    '<img src="../../assets/images/figure.svg" alt="Figure"/></body></html>'
)


def make_pipeline(catalog, store, providers):
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    return Pipeline(catalog=catalog, providers=providers, resource_policy=policy)


def xhtml_document(*, xml=XHTML, source="invoice.xhtml"):
    return PipelineDocument(
        (XdmDocument.parse(xml),),
        XHTML_FORMAT,
        provenance=DocumentProvenance(SourceRef(source)),
    )


def resolved_resource(data, *, source):
    return cast(
        ResolvedResource,
        SimpleNamespace(
            read_bytes=lambda: data,
            source=source,
            digest=sha256(data).hexdigest(),
        ),
    )


def test_generalized_xhtml_records_are_installed_without_invoice_members(catalog):
    package_format = catalog.get(f"{NS}/format/xhtml-package@2")
    assert isinstance(package_format, FormatRecord)
    assert package_format.revision == "2"
    assert package_format.representation == "resource-package"
    assert package_format.media_type == "application/vnd.pyxsd.xhtml-package"
    assert package_format.package_members == ()

    transform = catalog.get(RESOURCES_TRANSFORM_ID)
    assert isinstance(transform, TransformRecord)
    assert transform.revision == "2"
    assert str(transform.input.to_id()) == XHTML_FORMAT_ID
    assert str(transform.output.to_id()) == XHTML_PACKAGE_FORMAT_ID
    assert str(transform.provider.to_id()) == f"{NS}/provider/xhtml-resources@formula-1"
    assert transform.capability == "compose.xhtml.resources"
    assert dict(transform.settings) == {
        "document_uri": "invoice.xhtml",
        "stylesheet": "resource/xrechnung-invoice-css@1",
        "stylesheet_uri": "styles/invoice.css",
    }

    renderer = catalog.get(f"{NS}/transform/xhtml-pdf@2")
    assert isinstance(renderer, TransformRecord)
    assert renderer.revision == "2"
    assert str(renderer.input.to_id()) == XHTML_PACKAGE_FORMAT_ID
    assert str(renderer.output.to_id()) == f"{NS}/format/pdf@1"
    assert str(renderer.provider.to_id()) == f"{NS}/provider/weasyprint@adapter-1"
    assert renderer.capability == "render.xhtml.pdf"
    assert dict(renderer.settings) == {}

    implementation = catalog.get(f"{NS}/implementation/xrechnung-xhtml-weasyprint@2")
    assert isinstance(implementation, ImplementationRecord)
    assert implementation.revision == "2"
    assert str(implementation.formula.to_id()) == f"{NS}/formula/xrechnung-invoice-pdf@1"
    assert [str(step.to_id()) for step in implementation.steps] == [
        f"{NS}/transform/ubl-invoice-xhtml@1",
        RESOURCES_TRANSFORM_ID,
        f"{NS}/transform/xhtml-pdf@2",
    ]
    assert implementation.guarantees == ("valid-invoice", "preserves-lexical-values")
    assert [
        (mode.transport, [str(item.to_id()) for item in mode.requirements])
        for mode in implementation.modes
    ] == [
        ("in-process", [f"{NS}/requirement/weasyprint-python@1"]),
        ("cli", [f"{NS}/requirement/weasyprint-cli@1"]),
        ("runner", [f"{NS}/requirement/weasyprint-runner@1"]),
    ]


def test_xrechnung_v2_composition_without_renderers(catalog, tmp_path):
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    providers.register(
        catalog.get(f"{NS}/provider/xhtml-resources@formula-1"), XhtmlResourcesProvider
    )
    pipeline = make_pipeline(catalog, store, providers=providers)
    result = pipeline.run_transforms(
        xhtml_document(),
        [RESOURCES_TRANSFORM_ID],
        source=XHTML_FORMAT,
    )
    final = result.final_document
    assert final.format == XHTML_PACKAGE_FORMAT
    assert final.provenance.source.base_uri == "https://pyxsd.invalid/invoice.xhtml"
    assert result.provenance.adapter_ids == (RESOURCES_TRANSFORM_ID,)
    inspection = inspect_xhtml_package(final)
    assert inspection.member_path == "invoice.xhtml"
    assert inspection.base_uri == "https://pyxsd.invalid/invoice.xhtml"
    assert inspection.primary_bytes.startswith(b"\xef\xbb\xbf")
    assert b"styles/invoice.css" in inspection.primary_bytes
    assert b"Content-Type" not in inspection.primary_bytes
    assert [member.uri for member in inspection.resources.resources] == [
        "invoice.xhtml",
        "styles/invoice.css",
    ]
    css_bytes = (
        importlib.resources.files("pyxsd_catalog.manifests")
        .joinpath("resources/xrechnung/invoice.css")
        .read_bytes()
    )
    assert inspection.resources.get("styles/invoice.css").read_bytes() == css_bytes
    assert "weasyprint" not in sys.modules
    assert "reportlab" not in sys.modules


def test_legacy_invoice_composition_still_passes_package_inspection(catalog, tmp_path):
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    providers.register(
        catalog.get(f"{NS}/provider/xhtml-resources@formula-1"), XhtmlResourcesProvider
    )
    pipeline = make_pipeline(catalog, store, providers=providers)
    result = pipeline.run_transforms(
        xhtml_document(),
        [f"{NS}/transform/xhtml-resources@1"],
        source=XHTML_FORMAT,
    )
    final = result.final_document
    assert final.format.catalog_id == f"{NS}/format/xhtml-package@1"
    inspection = inspect_xhtml_package(final)
    assert inspection.primary_bytes == LEGACY_XHTML_BYTES
    assert inspection.member_path == "invoice.xhtml"
    assert inspection.base_uri == "https://pyxsd.invalid/invoice.xhtml"
    assert [member.uri for member in inspection.resources.resources] == [
        "invoice.xhtml",
        "styles/invoice.css",
    ]


def test_article_composition_uses_general_transform_settings():
    record = TransformRecord(
        "demo",
        "compose",
        "2",
        input="format/xhtml@1",
        output="format/xhtml-package@2",
        provider="provider/xhtml-resources@formula-1",
        capability="compose.xhtml.resources",
        settings={
            "document_uri": "articles/guide/index.xhtml",
            "base_uri": "https://articles.test/articles/guide/index.xhtml",
            "stylesheet": "resource/article-css@1",
            "stylesheet_uri": "styles/site.css",
            "assets": {"assets/images/figure.svg": "figure"},
            "figure": "resource/article-svg@1",
        },
    )
    resources = {
        "stylesheet": resolved_resource(ARTICLE_CSS, source="package:test:styles/site.css"),
        "figure": resolved_resource(ARTICLE_SVG, source="package:test:assets/images/figure.svg"),
    }
    document = xhtml_document(xml=ARTICLE_XHTML.encode(), source="article")
    transform = XhtmlResourcesProvider().transform(
        record, resources=resources, context=ProviderExecutionContext()
    )
    package = transform.transform(TransformInput(document, {}, {}), AdapterContext("compose"))
    assert package.format == XHTML_PACKAGE_FORMAT
    inspection = inspect_xhtml_package(package)
    assert inspection.member_path == "articles/guide/index.xhtml"
    assert inspection.base_uri == "https://articles.test/articles/guide/index.xhtml"
    assert [member.uri for member in inspection.resources.resources] == [
        "articles/guide/index.xhtml",
        "styles/site.css",
        "assets/images/figure.svg",
    ]
    assert inspection.resources.get("assets/images/figure.svg").read_bytes() == ARTICLE_SVG
    assert inspection.resources.get("assets/images/figure.svg").media_type == "image/svg+xml"
    assert [(reference.href, reference.member_path) for reference in inspection.references] == [
        ("../../styles/site.css", "styles/site.css"),
        ("../../assets/images/figure.svg", "assets/images/figure.svg"),
    ]
