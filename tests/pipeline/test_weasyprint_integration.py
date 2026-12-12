"""Run a real renderer when its Python package and native libraries are available."""

import os
from base64 import b64decode
from pathlib import Path

import pytest

from pyxsd.catalog import TransformRecord
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    PipelineResource,
    ResourceBag,
    SourceRef,
    TransformInput,
)
from pyxsd.pipeline.providers import ProviderExecutionContext
from pyxsd.pipeline.weasyprint import WeasyPrintProvider
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xdm.nodes import XdmDocument


@pytest.fixture(autouse=True)
def native_weasyprint():
    if os.environ.get("PYXSD_REQUIRE_WEASYPRINT") == "1":
        __import__("weasyprint")
        return
    try:
        pytest.importorskip("weasyprint", exc_type=ImportError)
    except OSError as exc:
        pytest.skip(f"WeasyPrint native libraries unavailable: {exc}")


def render_invoice(head="", resources=None, *, body="", base=None):
    tree = XdmDocument.parse(
        f'<html xmlns="http://www.w3.org/1999/xhtml"><head>{head}</head>'
        f"<body><h1>Invoice 2026-4</h1><p>Amount due: €125</p>{body}</body></html>".encode()
    )
    origin = SourceRef("invoice", base)
    document = PipelineDocument(
        (tree,),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(origin),
        resources=resources,
    )
    record = TransformRecord(
        "demo",
        "render",
        "1",
        input="format/xhtml@1",
        output="format/pdf@1",
        provider="provider/weasyprint@1",
        capability="render.html.pdf",
    )
    context = ProviderExecutionContext(resource_bag=resources, base_uri=base)
    adapter = WeasyPrintProvider().transform(record, resources={}, context=context)
    return adapter.transform(TransformInput(document, {}, {}), AdapterContext("render"))


def test_renders_self_contained_xhtml_invoice_in_memory():
    result = render_invoice("<title>Invoice 2026-4</title>")
    assert result.format == FormatRef("application/pdf", representation="binary")
    (atomic,) = result.xdm
    pdf = b64decode(atomic.lexical)
    assert pdf.startswith(b"%PDF-")
    assert len(pdf) > len(b"%PDF-")


def test_renders_with_resource_bag_stylesheet():
    css = PipelineResource.from_bytes(
        "invoice.css",
        b"h1 { color: teal; }",
        media_type="text/css",
        origin=SourceRef("invoice"),
    )
    result = render_invoice('<link rel="stylesheet" href="invoice.css"/>', ResourceBag((css,)))
    styled_pdf = b64decode(result.xdm[0].lexical)
    assert styled_pdf.startswith(b"%PDF-")
    assert styled_pdf != b64decode(render_invoice().xdm[0].lexical)


def test_file_url_image_uses_bag_bytes_without_reopening_disk(tmp_path, monkeypatch):
    png = b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aY1sAAAAASUVORK5CYII="
    )
    path = tmp_path / "logo.png"
    path.write_bytes(b"not the admitted image")
    original_read = Path.read_bytes

    def guard_read(self):
        assert self != path, "renderer reopened a ResourceBag image from disk"
        return original_read(self)

    monkeypatch.setattr(Path, "read_bytes", guard_read)
    logo = PipelineResource.from_bytes(
        "logo.png", png, media_type="image/png", origin=SourceRef("invoice")
    )
    pdf = render_invoice(
        resources=ResourceBag((logo,)),
        body='<img src="logo.png" alt="Logo"/>',
        base=(tmp_path / "invoice.xhtml").as_uri(),
    )
    assert b64decode(pdf.xdm[0].lexical).startswith(b"%PDF-")


@pytest.mark.parametrize("url", ["https://assets.invalid/invoice.css", "missing.css"])
def test_denied_stylesheet_never_returns_partial_pdf(url):
    with pytest.raises(AdapterExecutionError, match="fetch") as caught:
        render_invoice(f'<link rel="stylesheet" href="{url}"/>')
    assert isinstance(caught.value.__cause__, ResourcePolicyError)


def test_denial_during_svg_drawing_never_returns_partial_pdf():
    svg = PipelineResource.from_bytes(
        "logo.svg",
        b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">'
        b'<image href="https://assets.invalid/logo.png" width="20" height="20"/>'
        b"</svg>",
        media_type="image/svg+xml",
        origin=SourceRef("invoice"),
    )
    with pytest.raises(AdapterExecutionError, match="fetch") as caught:
        render_invoice(resources=ResourceBag((svg,)), body='<img src="logo.svg"/>')
    assert isinstance(caught.value.__cause__, ResourcePolicyError)
