"""XRechnung catalog provider adapters: composition, WeasyPrint, and ReportLab.

The adapters are imported from ``catalog/src`` through a fixture that removes
the imported ``pyxsd_catalog`` modules afterwards. Real WeasyPrint and
ReportLab are never installed or imported here: renderers are fakes injected
through the adapters' lazy-import seams (``import_module``, ``_load_reportlab``
and ``version`` monkeypatches).
"""

from __future__ import annotations

import importlib
import sys
import tomllib
from base64 import b64decode
from dataclasses import replace
from hashlib import sha256
from importlib.metadata import PackageNotFoundError
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.providers.provider_fakes import catalog_for
from tests.providers.provider_fakes import entry_point as provider_entry_point
from tests.providers.provider_fakes import provider as make_provider_record

from pyxsd.catalog import (
    Catalog,
    CatalogResourcePolicy,
    FileCatalogSource,
    ResourceCache,
    TransformRecord,
    VerifiedResourceStore,
)
from pyxsd.catalog.ids import CatalogId
from pyxsd.document import Document
from pyxsd.formats.xhtml import XhtmlPackageError, compose_xhtml, inspect_xhtml_package
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    BindingView,
    CapabilityUnavailable,
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    PipelineResource,
    ResourceBag,
    ResourceLimitError,
    SourceRef,
    TransformInput,
    Validity,
)
from pyxsd.pipeline.providers import ProviderExecutionContext, ProviderTransform
from pyxsd.providers import ProviderContext, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.validation import ValidationReport as DocumentReport
from pyxsd.xdm import as_xdm
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt import XsltSerializationError

REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_SRC = REPO_ROOT / "catalog" / "src"
CATALOG_PROJECT = REPO_ROOT / "catalog"
ADAPTER_MODULES = (
    "pyxsd_catalog.adapters.html5lib",
    "pyxsd_catalog.adapters.xrechnung_reportlab",
    "pyxsd_catalog.adapters.weasyprint",
    "pyxsd_catalog.adapters.xhtml",
    "pyxsd_catalog.adapters",
    "pyxsd_catalog",
)
pytestmark = pytest.mark.skipif(
    not (CATALOG_PROJECT / "pyproject.toml").is_file(),
    reason="catalog/ is not present in this checkout",
)
CSS = b"p { color: teal }"
BASE_URI = "https://invoice.test/invoices/2026-4.xhtml"
PACKAGE_BASE_URI = "https://pyxsd.invalid/invoice.xhtml"
XHTML = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
    '<link rel="stylesheet" type="text/css" href="styles/invoice.css"/></head>'
    "<body><p>Invoice</p></body></html>"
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
ARTICLE_SETTINGS = {
    "document_uri": "articles/guide/index.xhtml",
    "base_uri": "https://articles.test/articles/guide/index.xhtml",
    "stylesheet": "resource/article-css@1",
    "stylesheet_uri": "styles/site.css",
    "assets": {"assets/images/figure.svg": "figure"},
    "figure": "resource/article-svg@1",
}
GENERAL_SETTINGS = {
    "document_uri": "invoice.xhtml",
    "stylesheet": "resource/xrechnung-invoice-css@1",
    "stylesheet_uri": "styles/invoice.css",
}
PACKAGE_FORMAT_V2 = FormatRef(
    "application/vnd.pyxsd.xhtml-package",
    catalog_id="catalog:pyxsd.official/format/xhtml-package@2",
    representation="resource-package",
)
PDF_FORMAT = FormatRef("application/pdf", representation="binary")
CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
DASH = "\u2014"


@pytest.fixture
def adapters(monkeypatch):
    """Import the catalog adapters from ``catalog/src``, then drop them."""
    monkeypatch.syspath_prepend(str(CATALOG_SRC))
    importlib.invalidate_caches()
    for name in ADAPTER_MODULES:
        sys.modules.pop(name, None)
    try:
        yield SimpleNamespace(
            html5lib=importlib.import_module("pyxsd_catalog.adapters.html5lib"),
            reportlab=importlib.import_module("pyxsd_catalog.adapters.xrechnung_reportlab"),
            weasyprint=importlib.import_module("pyxsd_catalog.adapters.weasyprint"),
            xhtml=importlib.import_module("pyxsd_catalog.adapters.xhtml"),
        )
    finally:
        for name in ADAPTER_MODULES:
            sys.modules.pop(name, None)


def provider_context(provider_id: str) -> ProviderContext:
    return ProviderContext(CatalogId.parse(provider_id), {}, (), {}, 10.0, "adapter-test")


def record_stub(provider_id: str, *, revision: str = "1", settings=None):
    """A minimal transform-record stand-in carrying provider, revision, and settings."""
    return SimpleNamespace(
        provider=CatalogId.parse(provider_id),
        revision=revision,
        settings={} if settings is None else settings,
    )


def xhtml_document(*, base_uri=BASE_URI, xml=XHTML):
    return PipelineDocument(
        (XdmDocument.parse(xml.encode()),),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("invoice", base_uri)),
    )


def package_document(
    *,
    xml=XHTML,
    member="invoice.xhtml",
    base_uri=None,
    stylesheet=CSS,
    stylesheet_uri="styles/invoice.css",
):
    """A coherent package whose retained tree and primary bytes agree.

    Every WeasyPrint transport inspects its input, so a bare XHTML document
    is composed first with the supported core operation.
    """
    stylesheet_resource = PipelineResource.from_bytes(
        stylesheet_uri, stylesheet, media_type="text/css", origin=SourceRef("stylesheet")
    )
    return compose_xhtml(
        xhtml_document(xml=xml),
        document_uri=member,
        stylesheet=stylesheet_resource,
        base_uri=base_uri,
    )


def package_format() -> FormatRef:
    return FormatRef(
        "application/vnd.pyxsd.xhtml-package",
        catalog_id="catalog:pyxsd.official/format/xhtml-package@1",
        representation="resource-package",
    )


def run_transform(transform, document, *, bindings=None, action_id="publish", **context):
    return transform.transform(
        TransformInput(document, bindings or {}, {}), AdapterContext(action_id, **context)
    )


# ---------------------------------------------------------------------------
# Distribution shape: extras, entry points, lazy imports
# ---------------------------------------------------------------------------


def test_adapter_modules_import_without_optional_dependencies(adapters):
    provider_module = adapters.weasyprint
    assert "weasyprint" not in sys.modules
    assert "reportlab" not in sys.modules
    # Instantiating the providers must also stay lazy.
    adapters.xhtml.provider()
    adapters.weasyprint.provider()
    adapters.reportlab.provider()
    adapters.html5lib.provider()
    assert "weasyprint" not in sys.modules
    assert "reportlab" not in sys.modules
    assert provider_module is sys.modules["pyxsd_catalog.adapters.weasyprint"]


def test_catalog_project_declares_exact_extras_and_entry_points():
    with (CATALOG_PROJECT / "pyproject.toml").open("rb") as stream:
        document = tomllib.load(stream)
    project = document["project"]
    assert project["dependencies"] == []
    assert project["optional-dependencies"] == {
        "html5lib": ["html5lib>=1.1"],
        "reportlab": ["reportlab>=5,<6"],
        "weasyprint": ["weasyprint>=70,<71"],
        "xrechnung": ["reportlab>=5,<6", "weasyprint>=70,<71"],
    }
    assert project["license"] == "BSD-3-Clause"
    assert project["entry-points"]["pyxsd.catalog"] == {"official": "pyxsd_catalog.manifests"}
    assert project["entry-points"]["pyxsd.providers"] == {
        "html5lib": "pyxsd_catalog.adapters.html5lib:provider",
        "pandoc": "pyxsd_catalog.adapters.pandoc:provider",
        "xhtml-resources": "pyxsd_catalog.adapters.xhtml:provider",
        "weasyprint": "pyxsd_catalog.adapters.weasyprint:provider",
        "xrechnung-reportlab": "pyxsd_catalog.adapters.xrechnung_reportlab:provider",
    }
    with (CATALOG_SRC / "pyxsd_catalog/manifests/providers.toml").open("rb") as stream:
        manifest = tomllib.load(stream)
    with (CATALOG_SRC / "pyxsd_catalog/manifests/html5lib.toml").open("rb") as stream:
        html5lib_manifest = tomllib.load(stream)
    with (CATALOG_SRC / "pyxsd_catalog/manifests/pandoc.toml").open("rb") as stream:
        pandoc_manifest = tomllib.load(stream)
    assert manifest["providers"]["xslt"]["entry_point"] == "pyxsd.pipeline.xslt:XsltProvider"
    assert html5lib_manifest["providers"]["html5lib"]["entry_point"] == "html5lib"
    assert pandoc_manifest["providers"]["pandoc"]["entry_point"] == "pandoc"
    assert manifest["providers"]["xhtml-resources"]["entry_point"] == "xhtml-resources"
    assert manifest["providers"]["weasyprint"]["entry_point"] == "weasyprint"
    assert manifest["providers"]["xrechnung-reportlab"]["entry_point"] == "xrechnung-reportlab"


class FakeHTML:
    """A ``weasyprint.HTML`` stand-in with an explicit keyword-only signature."""

    def __init__(self):
        self.pdf = b"%PDF-fake"
        self.fetch_urls = ()
        self.responses = []
        self.error = None
        self.swallow_fetch_error = False
        self.info = None

    def __call__(self, *, string, base_url, url_fetcher):
        self.xhtml = string
        self.base_url = base_url
        self.url_fetcher = url_fetcher
        return self

    def write_pdf(self, finisher=None):
        for url in self.fetch_urls:
            try:
                response = self.url_fetcher(url)
            except BaseException:
                if not self.swallow_fetch_error:
                    raise
            else:
                self.responses.append(response)
        if self.error is not None:
            raise self.error
        info = {"Producer": "WeasyPrint fake", "Title": "Invoice"}
        if finisher is not None:
            finisher(self, SimpleNamespace(info=info))
        self.info = info
        return self.pdf


class LocalCSS(RemoteResourcePolicy):
    def __init__(self, path):
        super().__init__()
        self.path = str(path)
        self.reads = []

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        if source != self.path:
            raise ResourcePolicyError(f"fixture policy denied {source}")
        return super().read(source, base=base, purpose=purpose)


def css_bag(*, uri="assets/main.css", media_type="text/css"):
    return ResourceBag(
        (PipelineResource.from_bytes(uri, CSS, media_type=media_type, origin=SourceRef("invoice")),)
    )


def fake_reportlab(adapters, *, build_error=None):
    """Build a fake ReportLab renderer namespace plus its recording state."""
    state = {"paragraphs": [], "tables": [], "templates": []}

    class FakeParagraph:
        def __init__(self, text, style=None):
            self.text = text
            self.style = style
            state["paragraphs"].append(self)

    class FakeSpacer:
        def __init__(self, width, height):
            self.width = width
            self.height = height

    class FakeTable:
        def __init__(self, rows, colWidths=None, repeatRows=0, hAlign=None):
            self.rows = rows
            self.col_widths = colWidths
            self.repeat_rows = repeatRows
            self.h_align = hAlign
            self.style = None
            state["tables"].append(self)

        def setStyle(self, style):
            self.style = style

    class FakeTableStyle:
        def __init__(self, commands):
            self.commands = list(commands)

    class FakeParagraphStyle:
        def __init__(self, name, parent=None, **kwargs):
            self.name = name
            self.parent = parent
            self.kwargs = kwargs

    class FakeDocTemplate:
        def __init__(self, filename, **kwargs):
            self.filename = filename
            self.kwargs = kwargs
            self.story = None
            state["templates"].append(self)

        def build(self, story):
            self.story = story
            if build_error is not None:
                raise build_error
            self.filename.write(b"%PDF-fake-reportlab")

    renderer = adapters.reportlab._Renderer(
        colors=SimpleNamespace(HexColor=lambda value: ("color", value)),
        ta_left="LEFT",
        a4="A4",
        paragraph_style=FakeParagraphStyle,
        sample_styles=lambda: {
            "Title": "title-sheet",
            "Normal": "normal-sheet",
            "Heading2": "h2-sheet",
        },
        mm=2,
        paragraph=FakeParagraph,
        simple_doc_template=FakeDocTemplate,
        spacer=FakeSpacer,
        table=FakeTable,
        table_style=FakeTableStyle,
    )
    return renderer, state


def bound_document(root: dict) -> Document:
    document = Document(None, None, None, DocumentReport())
    document.to_dict = lambda typed=False, _root=root: _root
    return document


def ubl_document() -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(b"<Invoice/>"),),
        FormatRef("application/xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("ubl-invoice")),
    )


def ubl_binding(value) -> BindingView:
    return BindingView(name="ubl", value=value, validity=Validity.VALID, source_action="ubl-xsd")


# ---------------------------------------------------------------------------
# Entry-point discovery through ProviderRegistry
# ---------------------------------------------------------------------------


def test_provider_entry_points_resolve_through_the_registry(adapters, monkeypatch):
    html = FakeHTML()
    monkeypatch.setattr(
        adapters.weasyprint, "import_module", lambda name: SimpleNamespace(HTML=html)
    )
    monkeypatch.setattr(adapters.weasyprint, "version", lambda name: "62.0")
    renderer, _state = fake_reportlab(adapters)
    monkeypatch.setattr(adapters.reportlab, "_load_reportlab", lambda: renderer)
    monkeypatch.setattr(adapters.reportlab, "version", lambda name: "4.2.0")

    declarations = (
        ("html5lib", "pyxsd_catalog.adapters.html5lib:provider", "parse.html5.xdm"),
        ("xhtml-resources", "pyxsd_catalog.adapters.xhtml:provider", "compose.xhtml.resources"),
        ("weasyprint", "pyxsd_catalog.adapters.weasyprint:provider", "render.xhtml.pdf"),
        (
            "xrechnung-reportlab",
            "pyxsd_catalog.adapters.xrechnung_reportlab:provider",
            "render.xrechnung.pdf",
        ),
    )
    records = [
        make_provider_record(
            name,
            distribution="pyxsd-catalog",
            entry_point=name,
            capabilities=(capability,),
        )
        for name, _value, capability in declarations
    ]
    points = [
        provider_entry_point(name, value, dist=("pyxsd-catalog", "0.1.0"))
        for name, value, _capability in declarations
    ]
    registry = ProviderRegistry(catalog=catalog_for(*records), entry_points=lambda: points)
    assert [entry.name for entry in registry.discover()] == [
        "html5lib",
        "weasyprint",
        "xhtml-resources",
        "xrechnung-reportlab",
    ]
    expected_types = {
        "html5lib": adapters.html5lib.Html5libProvider,
        "xhtml-resources": adapters.xhtml.XhtmlResourcesProvider,
        "weasyprint": adapters.weasyprint.WeasyPrintProvider,
        "xrechnung-reportlab": adapters.reportlab.ReportLabProvider,
    }
    for record, (_name, _value, capability) in zip(records, declarations, strict=True):
        probe = registry.probe(record)
        assert probe.available
        assert probe.capabilities == {capability}
        adapter = registry.adapter(record)
        assert isinstance(adapter, expected_types[record.name])
        assert callable(adapter.probe)
        if record.name != "html5lib":
            assert callable(adapter.transform)


# ---------------------------------------------------------------------------
# XHTML composition adapter
# ---------------------------------------------------------------------------


def stylesheet_resource(data=CSS, error=None, *, source="package:test:styles/invoice.css"):
    def read_bytes():
        if error is not None:
            raise error
        return data

    return SimpleNamespace(read_bytes=read_bytes, source=source, digest=sha256(data).hexdigest())


def asset_resource(data, *, source):
    return SimpleNamespace(read_bytes=lambda: data, source=source, digest=sha256(data).hexdigest())


def compose(
    adapters,
    document,
    *,
    resources=None,
    context=None,
    action_id="compose",
    revision="1",
    settings=None,
):
    provider = adapters.xhtml.provider()
    transform = provider.transform(
        record_stub(
            "catalog:pyxsd.official/provider/xhtml-resources@formula-1",
            revision=revision,
            settings=settings,
        ),
        resources={"stylesheet": stylesheet_resource()} if resources is None else resources,
        context=ProviderExecutionContext() if context is None else context,
    )
    return transform, run_transform(transform, document, action_id=action_id)


def general_compose(
    adapters, document, *, settings=None, resources=None, context=None, action_id="compose"
):
    return compose(
        adapters,
        document,
        resources=resources,
        context=context,
        action_id=action_id,
        revision="2",
        settings=GENERAL_SETTINGS if settings is None else settings,
    )


def test_composition_probe_and_package(adapters):
    provider = adapters.xhtml.provider()
    probe = provider.probe(
        provider_context("catalog:pyxsd.official/provider/xhtml-resources@formula-1")
    )
    assert probe.available
    assert probe.capabilities == {"compose.xhtml.resources"}
    assert probe.remediation is None

    document = xhtml_document()
    transform, package = compose(adapters, document)
    assert transform.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert transform.config_digest is None
    assert package.format == adapters.xhtml._LEGACY_PACKAGE_FORMAT
    assert package.format.catalog_id == "catalog:pyxsd.official/format/xhtml-package@1"
    assert package.format.media_type == "application/vnd.pyxsd.xhtml-package"
    assert package.format.representation == "resource-package"
    # The retained tree is parsed from the legacy bytes, not the input tree.
    assert package.xdm[0] is not document.xdm[0]
    assert isinstance(package.xdm[0], XdmDocument)
    source = package.provenance.source
    assert source.source_id == PACKAGE_BASE_URI
    assert source.base_uri == PACKAGE_BASE_URI
    assert package.provenance.parents == (document.provenance,)
    assert package.provenance.action_id == "compose"
    assert package.resources is not None
    members = package.resources.resources
    assert [member.uri for member in members] == ["invoice.xhtml", "styles/invoice.css"]
    xhtml_member, css_member = members
    assert xhtml_member.read_bytes() == LEGACY_XHTML_BYTES
    assert css_member.read_bytes() == CSS
    assert css_member.media_type == "text/css"
    assert xhtml_member.media_type == "application/xhtml+xml"
    assert css_member.origin == source
    assert source.sha256 == sha256(xhtml_member.read_bytes()).hexdigest()
    assert source.sha256 == xhtml_member.sha256
    assert "weasyprint" not in sys.modules
    assert "reportlab" not in sys.modules


def test_legacy_invoice_package_contract_is_unchanged(adapters):
    document = xhtml_document()
    transform, package = compose(adapters, document, action_id="legacy-publish")
    assert transform.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert transform.config_digest is None
    assert package.format == FormatRef(
        "application/vnd.pyxsd.xhtml-package",
        catalog_id="catalog:pyxsd.official/format/xhtml-package@1",
        representation="resource-package",
    )
    assert package.resources is not None
    members = package.resources.resources
    assert [member.uri for member in members] == ["invoice.xhtml", "styles/invoice.css"]
    xhtml_member, css_member = members
    assert xhtml_member.read_bytes() == LEGACY_XHTML_BYTES
    assert css_member.read_bytes() == CSS
    assert xhtml_member.media_type == "application/xhtml+xml"
    assert css_member.media_type == "text/css"
    source = package.provenance.source
    assert source == SourceRef(
        PACKAGE_BASE_URI,
        PACKAGE_BASE_URI,
        sha256(LEGACY_XHTML_BYTES).hexdigest(),
    )
    assert xhtml_member.origin == source
    assert css_member.origin == source
    assert package.provenance == DocumentProvenance(
        source, parents=(document.provenance,), action_id="legacy-publish"
    )
    assert package.xdm[0] is not document.xdm[0]
    assert isinstance(package.xdm[0], XdmDocument)
    assert package.xdm[0].root_element.name == "{http://www.w3.org/1999/xhtml}html"


def test_legacy_invoice_package_passes_package_inspection(adapters):
    _transform, package = compose(adapters, xhtml_document())
    inspection = inspect_xhtml_package(package)
    assert inspection.primary_bytes == LEGACY_XHTML_BYTES
    assert inspection.member_path == "invoice.xhtml"
    assert inspection.base_uri == PACKAGE_BASE_URI
    assert inspection.resources is package.resources
    assert [
        (reference.href, reference.kind, reference.member_path)
        for reference in inspection.references
    ] == [("styles/invoice.css", "stylesheet", "styles/invoice.css")]


def test_composition_honours_an_explicit_output_format(adapters):
    custom = FormatRef(
        "application/vnd.pyxsd.xhtml-package",
        catalog_id="catalog:pyxsd.official/format/xhtml-package@2",
        representation="resource-package",
    )
    _transform, package = compose(
        adapters, xhtml_document(), context=ProviderExecutionContext(output_format=custom)
    )
    assert package.format is custom


def test_composition_missing_stylesheet_is_an_adapter_error(adapters):
    provider = adapters.xhtml.provider()
    transform = provider.transform(
        record_stub("catalog:pyxsd.official/provider/xhtml-resources@formula-1"),
        resources={},
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(transform, xhtml_document())
    assert "stylesheet" in str(caught.value)
    assert caught.value.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert caught.value.reason == "shape"


def test_composition_unreadable_stylesheet_is_an_adapter_error(adapters):
    error = OSError("stylesheet gone")
    _transform_provider = adapters.xhtml.provider()
    transform = _transform_provider.transform(
        record_stub("catalog:pyxsd.official/provider/xhtml-resources@formula-1"),
        resources={"stylesheet": stylesheet_resource(error=error)},
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(transform, xhtml_document())
    assert "stylesheet" in str(caught.value)
    assert caught.value.reason == "conversion"
    assert caught.value.__cause__ is error


def test_composition_serialization_failure_is_an_adapter_error(adapters, monkeypatch):
    def fail(sequence, parameters):
        raise RuntimeError("cannot serialize")

    monkeypatch.setattr(adapters.xhtml, "encode_xdm", fail)
    transform = adapters.xhtml.provider().transform(
        record_stub("catalog:pyxsd.official/provider/xhtml-resources@formula-1"),
        resources={"stylesheet": stylesheet_resource()},
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(transform, xhtml_document())
    assert caught.value.reason == "conversion"
    assert isinstance(caught.value.__cause__, RuntimeError)


def test_general_composition_uses_transform_settings(adapters):
    document = PipelineDocument(
        (XdmDocument.parse(ARTICLE_XHTML.encode()),),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("article", "https://articles.test/source.xhtml")),
    )
    resources = {
        "stylesheet": stylesheet_resource(ARTICLE_CSS, source="package:test:styles/site.css"),
        "figure": asset_resource(ARTICLE_SVG, source="package:test:assets/images/figure.svg"),
    }
    transform, package = general_compose(
        adapters,
        document,
        settings=ARTICLE_SETTINGS,
        resources=resources,
        action_id="publish",
    )
    assert transform.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert transform.config_digest is None
    assert transform.output_format == PACKAGE_FORMAT_V2
    assert package.format == PACKAGE_FORMAT_V2
    assert package.format.catalog_id == "catalog:pyxsd.official/format/xhtml-package@2"
    assert package.format.media_type == "application/vnd.pyxsd.xhtml-package"
    assert package.format.representation == "resource-package"
    assert package.xdm[0] is not document.xdm[0]
    assert isinstance(package.xdm[0], XdmDocument)
    source = package.provenance.source
    assert source.source_id == ARTICLE_SETTINGS["base_uri"]
    assert source.base_uri == ARTICLE_SETTINGS["base_uri"]
    assert package.provenance.parents == (document.provenance,)
    assert package.provenance.action_id == "publish"
    assert package.resources is not None
    members = package.resources.resources
    assert [member.uri for member in members] == [
        "articles/guide/index.xhtml",
        "styles/site.css",
        "assets/images/figure.svg",
    ]
    primary, stylesheet, figure = members
    assert primary.read_bytes().startswith(b"\xef\xbb\xbf")
    assert b"Content-Type" not in primary.read_bytes()
    assert b"<title>Article</title>" in primary.read_bytes()
    assert b'<img src="../../assets/images/figure.svg" alt="Figure" />' in primary.read_bytes()
    assert primary.media_type == "application/xhtml+xml"
    assert primary.origin == source
    assert stylesheet.read_bytes() == ARTICLE_CSS
    assert stylesheet.media_type == "text/css"
    assert stylesheet.origin == SourceRef(
        "package:test:styles/site.css", sha256=sha256(ARTICLE_CSS).hexdigest()
    )
    assert figure.read_bytes() == ARTICLE_SVG
    assert figure.media_type == "image/svg+xml"
    assert figure.origin == SourceRef(
        "package:test:assets/images/figure.svg", sha256=sha256(ARTICLE_SVG).hexdigest()
    )
    inspection = inspect_xhtml_package(package)
    assert inspection.primary_bytes == primary.read_bytes()
    assert inspection.member_path == "articles/guide/index.xhtml"
    assert inspection.base_uri == ARTICLE_SETTINGS["base_uri"]
    assert [
        (reference.href, reference.kind, reference.member_path)
        for reference in inspection.references
    ] == [
        ("../../styles/site.css", "stylesheet", "styles/site.css"),
        ("../../assets/images/figure.svg", "asset", "assets/images/figure.svg"),
    ]


def test_general_composition_uses_the_xrechnung_invoice_members(adapters):
    document = xhtml_document()
    transform, package = general_compose(adapters, document)
    assert transform.output_format == PACKAGE_FORMAT_V2
    assert package.format == PACKAGE_FORMAT_V2
    assert package.resources is not None
    members = package.resources.resources
    assert [member.uri for member in members] == ["invoice.xhtml", "styles/invoice.css"]
    primary, stylesheet = members
    assert primary.read_bytes().startswith(b"\xef\xbb\xbf")
    assert b"styles/invoice.css" in primary.read_bytes()
    assert b"Content-Type" not in primary.read_bytes()
    assert primary.read_bytes() != LEGACY_XHTML_BYTES
    assert stylesheet.read_bytes() == CSS
    assert stylesheet.media_type == "text/css"
    inspection = inspect_xhtml_package(package)
    assert inspection.member_path == "invoice.xhtml"
    assert inspection.base_uri == PACKAGE_BASE_URI


def test_general_composition_honours_an_explicit_output_format(adapters):
    custom = replace(PACKAGE_FORMAT_V2, version="custom")
    _transform, package = general_compose(
        adapters, xhtml_document(), context=ProviderExecutionContext(output_format=custom)
    )
    assert package.format is custom


def test_general_composition_missing_stylesheet_is_an_adapter_error(adapters):
    transform = adapters.xhtml.provider().transform(
        record_stub(
            "catalog:pyxsd.official/provider/xhtml-resources@formula-1",
            revision="2",
            settings=GENERAL_SETTINGS,
        ),
        resources={},
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(transform, xhtml_document())
    assert "stylesheet" in str(caught.value)
    assert caught.value.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert caught.value.reason == "shape"


def test_general_composition_unreadable_stylesheet_is_an_adapter_error(adapters):
    error = OSError("stylesheet gone")
    transform = adapters.xhtml.provider().transform(
        record_stub(
            "catalog:pyxsd.official/provider/xhtml-resources@formula-1",
            revision="2",
            settings=GENERAL_SETTINGS,
        ),
        resources={"stylesheet": stylesheet_resource(error=error)},
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(transform, xhtml_document())
    assert "stylesheet" in str(caught.value)
    assert caught.value.reason == "conversion"
    assert caught.value.__cause__ is error


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"document_uri": None}, "document_uri"),
        ({"document_uri": ""}, "document_uri"),
        ({"stylesheet_uri": None}, "stylesheet_uri"),
        ({"stylesheet_uri": ""}, "stylesheet_uri"),
        ({"stylesheet": None}, "stylesheet"),
        ({"stylesheet": ""}, "stylesheet"),
        ({"base_uri": 1}, "base_uri"),
        ({"assets": []}, "assets"),
        ({"assets": {1: "figure"}}, "assets"),
        ({"assets": {"figure.svg": 1}}, "assets"),
        ({"assets": {"": "figure"}}, "assets"),
        ({"assets": {"figure.svg": ""}}, "assets"),
    ],
)
def test_general_composition_rejects_invalid_settings(adapters, change, message):
    settings = {**GENERAL_SETTINGS, **change}
    with pytest.raises(AdapterExecutionError, match=message) as caught:
        adapters.xhtml.provider().transform(
            record_stub(
                "catalog:pyxsd.official/provider/xhtml-resources@formula-1",
                revision="2",
                settings=settings,
            ),
            resources={},
            context=ProviderExecutionContext(),
        )
    assert caught.value.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert caught.value.reason == "shape"


@pytest.mark.parametrize(
    "settings",
    [
        {**ARTICLE_SETTINGS, "stylesheet_uri": "../escape.css"},
        {**ARTICLE_SETTINGS, "assets": {"../escape.svg": "figure"}},
    ],
)
def test_general_composition_rejects_unsafe_member_paths(adapters, settings):
    resources = {
        "stylesheet": stylesheet_resource(ARTICLE_CSS, source="package:test:site.css"),
        "figure": asset_resource(ARTICLE_SVG, source="package:test:figure.svg"),
    }
    transform = adapters.xhtml.provider().transform(
        record_stub(
            "catalog:pyxsd.official/provider/xhtml-resources@formula-1",
            revision="2",
            settings=settings,
        ),
        resources=resources,
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError, match="member") as caught:
        run_transform(transform, xhtml_document())
    assert caught.value.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert caught.value.reason == "shape"


def test_general_composition_missing_asset_resource_is_an_adapter_error(adapters):
    transform = adapters.xhtml.provider().transform(
        record_stub(
            "catalog:pyxsd.official/provider/xhtml-resources@formula-1",
            revision="2",
            settings=ARTICLE_SETTINGS,
        ),
        resources={"stylesheet": stylesheet_resource(ARTICLE_CSS)},
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError, match="asset") as caught:
        run_transform(transform, xhtml_document())
    assert caught.value.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert caught.value.reason == "shape"


def test_general_composition_unreadable_asset_is_an_adapter_error(adapters):
    error = OSError("asset gone")

    def broken():
        raise error

    transform = adapters.xhtml.provider().transform(
        record_stub(
            "catalog:pyxsd.official/provider/xhtml-resources@formula-1",
            revision="2",
            settings=ARTICLE_SETTINGS,
        ),
        resources={
            "stylesheet": stylesheet_resource(ARTICLE_CSS),
            "figure": SimpleNamespace(
                read_bytes=broken,
                source="package:test:figure.svg",
                digest=sha256(ARTICLE_SVG).hexdigest(),
            ),
        },
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError, match="asset") as caught:
        run_transform(transform, xhtml_document())
    assert caught.value.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert caught.value.reason == "conversion"
    assert caught.value.__cause__ is error


def test_general_composition_unknown_asset_media_type_is_none(adapters):
    settings = {
        **GENERAL_SETTINGS,
        "assets": {"data/blob.bin": "blob"},
        "blob": "resource/blob@1",
    }
    resources = {
        "stylesheet": stylesheet_resource(),
        "blob": asset_resource(b"\x00\x01", source="package:test:blob.bin"),
    }
    _transform, package = general_compose(
        adapters,
        PipelineDocument(
            (
                XdmDocument.parse(
                    b'<html xmlns="http://www.w3.org/1999/xhtml"><head>'
                    b'<link rel="stylesheet" href="styles/invoice.css"/></head>'
                    b'<body><a href="data/blob.bin">blob</a></body></html>'
                ),
            ),
            FormatRef("application/xhtml+xml", representation="xdm-document"),
            provenance=DocumentProvenance(SourceRef("invoice")),
        ),
        settings=settings,
        resources=resources,
    )
    assert package.resources is not None
    blob = package.resources.get("data/blob.bin")
    assert blob.media_type is None


@pytest.mark.parametrize(
    ("cause", "reason"),
    [(None, "shape"), (XsltSerializationError("boom", code="SERE0023"), "conversion")],
)
def test_general_composition_package_errors_map_to_adapter_error(
    adapters, monkeypatch, cause, reason
):
    def fail(*args, **kwargs):
        raise XhtmlPackageError("composition failed") from cause

    monkeypatch.setattr(adapters.xhtml, "compose_xhtml", fail)
    transform = adapters.xhtml.provider().transform(
        record_stub(
            "catalog:pyxsd.official/provider/xhtml-resources@formula-1",
            revision="2",
            settings=GENERAL_SETTINGS,
        ),
        resources={"stylesheet": stylesheet_resource()},
        context=ProviderExecutionContext(),
    )
    with pytest.raises(AdapterExecutionError, match="composition failed") as caught:
        run_transform(transform, xhtml_document())
    assert caught.value.adapter_id == "pyxsd-catalog-xhtml-resources"
    assert caught.value.reason == reason
    assert isinstance(caught.value.__cause__, XhtmlPackageError)


@pytest.mark.parametrize(
    ("transport", "supported"),
    [("in-process", True), ("cli", False), ("runner", False), ("http", False), ("", False)],
)
def test_composition_supports_transport_matrix(adapters, transport, supported):
    provider = adapters.xhtml.provider()
    assert provider.supports_transport(transport, None) is supported
    assert provider.supports_transport(transport, object()) is supported


def test_composition_through_provider_transform(adapters):
    record = TransformRecord(
        "demo",
        "compose",
        "1",
        input="format/locked@1",
        output="format/locked@1",
        provider="provider/xhtml-resources@1",
        capability="compose.xhtml.resources",
    )
    declared = make_provider_record(
        "xhtml-resources",
        distribution="pyxsd-catalog",
        entry_point="xhtml-resources",
        capabilities=("compose.xhtml.resources",),
    )
    registry = ProviderRegistry(catalog=catalog_for(declared), entry_points=lambda: ())
    registry.register(declared, adapters.xhtml.provider)
    transform = ProviderTransform(registry, record, resources={"stylesheet": stylesheet_resource()})
    package = run_transform(transform, xhtml_document(), action_id="compose")
    assert package.format.catalog_id == "catalog:pyxsd.official/format/xhtml-package@1"
    assert package.provenance.action_id == "compose"


# ---------------------------------------------------------------------------
# WeasyPrint adapter: probe, loading, and transforms
# ---------------------------------------------------------------------------

WEASY_ID = "catalog:pyxsd.official/provider/weasyprint@adapter-1"


@pytest.mark.parametrize(
    "error",
    [
        ModuleNotFoundError("no module", name="weasyprint"),
        ImportError("broken dependency"),
        OSError("native library missing"),
        None,
    ],
    ids=["absent", "broken-import", "native-library", "missing-html"],
)
def test_weasyprint_unavailable_probe_and_transform(adapters, monkeypatch, error):
    def load(name):
        assert name == "weasyprint"
        if error is not None:
            raise error
        return SimpleNamespace()

    monkeypatch.setattr(adapters.weasyprint, "import_module", load)
    provider = adapters.weasyprint.provider()
    probe = provider.probe(provider_context(WEASY_ID))
    assert not probe.available
    assert not probe.capabilities
    assert probe.remediation is not None
    assert probe.remediation.adapter_id == "pyxsd-catalog-weasyprint"
    assert probe.remediation.capabilities == ("render.xhtml.pdf",)
    assert probe.remediation.configuration_keys == ("provider_paths", "environment")
    assert probe.remediation.documentation_links == (
        "https://doc.courtbouillon.org/weasyprint/stable/first_steps.html",
    )
    if error is not None:
        assert str(error) in probe.details["error"]
        assert type(error).__name__ in probe.details["error"]
    else:
        assert "HTML" in probe.details["error"]
    with pytest.raises(CapabilityUnavailable) as caught:
        provider.transform(record_stub(WEASY_ID), resources={}, context=ProviderExecutionContext())
    assert caught.value.capabilities == ("render.xhtml.pdf",)
    assert caught.value.remediation == probe.remediation
    if error is not None:
        assert caught.value.__cause__ is error


@pytest.mark.parametrize("version", ["2099.12", None])
def test_weasyprint_available_probe_reads_the_distribution_version(adapters, monkeypatch, version):
    def fake_version(name):
        assert name == "weasyprint"
        if version is None:
            raise PackageNotFoundError(name)
        return version

    monkeypatch.setattr(
        adapters.weasyprint, "import_module", lambda name: SimpleNamespace(HTML=FakeHTML())
    )
    monkeypatch.setattr(adapters.weasyprint, "version", fake_version)
    probe = adapters.weasyprint.provider().probe(provider_context(WEASY_ID))
    assert probe.available
    assert probe.capabilities == {"render.xhtml.pdf"}
    assert probe.observed_name == "WeasyPrint"
    assert probe.observed_version == version
    assert probe.remediation is None


def test_weasyprint_renderer_loading_response_types(adapters, monkeypatch):
    class URLFetcherResponse:
        path = "/tmp/renderer-source"

        def __init__(self, url, body, headers, /):
            self.url = url
            self.body = body
            self.headers = headers

    class HTML:
        pass

    modern = SimpleNamespace(HTML=HTML, urls=SimpleNamespace(URLFetcherResponse=URLFetcherResponse))
    monkeypatch.setattr(adapters.weasyprint, "import_module", lambda name: modern)
    html, response_factory = adapters.weasyprint._load_renderer()
    assert html is HTML
    assert response_factory is not None
    response = response_factory(
        "https://invoice.test/invoices/assets/main.css", b"body", {"Content-Type": "text/css"}
    )
    assert isinstance(response, URLFetcherResponse)
    assert response.path is None
    assert response.url == "https://invoice.test/invoices/assets/main.css"
    assert response.body == b"body"
    assert response.headers == {"Content-Type": "text/css"}

    legacy = SimpleNamespace(HTML=HTML)
    monkeypatch.setattr(adapters.weasyprint, "import_module", lambda name: legacy)
    html, response_factory = adapters.weasyprint._load_renderer()
    assert html is HTML
    assert response_factory is None

    empty_urls = SimpleNamespace(HTML=HTML, urls=SimpleNamespace())
    monkeypatch.setattr(adapters.weasyprint, "import_module", lambda name: empty_urls)
    _html, response_factory = adapters.weasyprint._load_renderer()
    assert response_factory is None


def test_weasyprint_takes_the_package_base_and_bytes(adapters):
    # The fetcher's own base URI is a decoy: the renderer sees the logical
    # base and the primary bytes of the inspected package only.
    package = package_document()
    html = FakeHTML()
    transform = adapters.weasyprint.WeasyPrintTransform(
        html_factory=html,
        fetcher=adapters.weasyprint.PolicyUrlFetcher(base_uri=BASE_URI),
    )
    result = run_transform(transform, package)
    assert html.base_url == PACKAGE_BASE_URI
    assert html.xhtml == inspect_xhtml_package(package).primary_bytes
    assert html.xhtml.startswith(b"\xef\xbb\xbf")
    assert b"<p>Invoice</p>" in html.xhtml
    assert result.format == PDF_FORMAT
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake"
    assert result.provenance.parents == (package.provenance,)
    assert result.provenance.action_id == "publish"
    # The renderer's generator marker is removed in flight.
    assert html.info == {"Title": "Invoice"}


def test_weasyprint_renders_prefixed_xhtml_from_the_package(adapters):
    package = package_document(
        xml='<h:html xmlns:h="http://www.w3.org/1999/xhtml"><h:head><h:title>T</h:title></h:head>'
        "<h:p>\u20ac125</h:p></h:html>"
    )
    html = FakeHTML()
    run_transform(
        adapters.weasyprint.WeasyPrintTransform(
            html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher()
        ),
        package,
    )
    assert html.xhtml == inspect_xhtml_package(package).primary_bytes
    assert html.xhtml.startswith(b"\xef\xbb\xbf")
    assert "<p>\u20ac125</p>" in html.xhtml.decode("utf-8-sig")


def test_weasyprint_accepts_a_package_composed_from_a_bare_root_node(adapters):
    parsed = XdmDocument.parse(XHTML.encode())
    document = PipelineDocument(
        (parsed.root_element,),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("invoice", BASE_URI)),
    )
    package = compose_xhtml(
        document,
        document_uri="invoice.xhtml",
        stylesheet=PipelineResource.from_bytes(
            "styles/invoice.css", CSS, media_type="text/css", origin=SourceRef("stylesheet")
        ),
    )
    html = FakeHTML()
    result = run_transform(
        adapters.weasyprint.WeasyPrintTransform(
            html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher()
        ),
        package,
    )
    assert html.xhtml == inspect_xhtml_package(package).primary_bytes
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake"


@pytest.mark.parametrize("value", [as_xdm("not XHTML"), (XdmDocument.parse(b"<not-html/>"),)])
def test_weasyprint_rejects_invalid_xhtml_before_rendering(adapters, value):
    html = FakeHTML()
    document = xhtml_document().replace_xdm(value, action_id="replace")
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(
            adapters.weasyprint.WeasyPrintTransform(
                html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher()
            ),
            document,
        )
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == "pyxsd-catalog-weasyprint"
    assert not hasattr(html, "xhtml")


def test_weasyprint_rejects_a_stale_tree_before_rendering(adapters):
    package = package_document()
    # replace_xdm() retains the bag, so the retained bytes are no longer the
    # serialization of the tree. No transport serializes the tree itself.
    stale = package.replace_xdm(
        (XdmDocument.parse(XHTML.replace("<p>Invoice</p>", "<p>Edited</p>").encode()),),
        action_id="edit",
    )
    assert stale.resources is package.resources
    html = FakeHTML()
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(
            adapters.weasyprint.WeasyPrintTransform(
                html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher()
            ),
            stale,
        )
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == "pyxsd-catalog-weasyprint"
    assert "primary bytes disagree with the retained tree; recompose" in str(caught.value)
    assert isinstance(caught.value.__cause__, XhtmlPackageError)
    assert not hasattr(html, "xhtml")


@pytest.mark.parametrize(
    ("cause", "reason"),
    [(None, "shape"), (XsltSerializationError("boom", code="SERE0023"), "conversion")],
)
def test_weasyprint_inspection_failures_map_to_adapter_errors(adapters, monkeypatch, cause, reason):
    def fail(document):
        raise XhtmlPackageError("not a package") from cause

    monkeypatch.setattr(adapters.weasyprint, "inspect_xhtml_package", fail)
    html = FakeHTML()
    transform = adapters.weasyprint.WeasyPrintTransform(
        html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher()
    )
    with pytest.raises(AdapterExecutionError, match="not a package") as caught:
        run_transform(transform, package_document())
    assert caught.value.adapter_id == "pyxsd-catalog-weasyprint"
    assert caught.value.reason == reason
    assert isinstance(caught.value.__cause__, XhtmlPackageError)
    assert not hasattr(html, "xhtml")


@pytest.mark.parametrize(
    "format_",
    [
        FormatRef("application/zip", representation="binary"),
        FormatRef("application/pdf", representation="xdm-document"),
    ],
)
def test_weasyprint_rejects_a_non_pdf_target(adapters, monkeypatch, format_):
    html = FakeHTML()
    monkeypatch.setattr(
        adapters.weasyprint, "import_module", lambda name: SimpleNamespace(HTML=html)
    )
    with pytest.raises(AdapterExecutionError, match="PDF output format"):
        adapters.weasyprint.provider().transform(
            record_stub(WEASY_ID),
            resources={},
            context=ProviderExecutionContext(output_format=format_),
        )
    assert not hasattr(html, "xhtml")


def test_weasyprint_provider_honours_a_custom_pdf_target(adapters, monkeypatch):
    html = FakeHTML()
    monkeypatch.setattr(
        adapters.weasyprint, "import_module", lambda name: SimpleNamespace(HTML=html)
    )
    target = FormatRef(
        "application/pdf",
        catalog_id="catalog:pyxsd.official/format/pdf@1",
        representation="binary",
    )
    transform = adapters.weasyprint.provider().transform(
        record_stub(WEASY_ID),
        resources={},
        context=ProviderExecutionContext(output_format=target),
    )
    result = run_transform(transform, package_document())
    assert result.format is target
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake"


def test_weasyprint_modern_response_factory_is_used(adapters):
    html = FakeHTML()
    url = "https://invoice.test/invoices/assets/main.css"
    html.fetch_urls = (url,)
    calls = []

    def factory(fetched_url, body, headers, /):
        calls.append((fetched_url, body, headers))
        return "native-response"

    transform = adapters.weasyprint.WeasyPrintTransform(
        html_factory=html,
        fetcher=adapters.weasyprint.PolicyUrlFetcher(resource_bag=css_bag(), base_uri=BASE_URI),
        _response_factory=factory,
    )
    # The member sits below the nested document's own directory; the URL
    # names its path under the package origin.
    result = run_transform(
        transform,
        package_document(
            xml=XHTML.replace("styles/invoice.css", "assets/main.css"),
            member="invoices/2026-4.xhtml",
            base_uri=BASE_URI,
            stylesheet_uri="invoices/assets/main.css",
        ),
    )
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake"
    assert calls == [(url, CSS, {"Content-Type": "text/css"})]


@pytest.mark.parametrize(
    ("transport", "supported"),
    [("in-process", True), ("cli", False), ("runner", False), ("http", False)],
)
def test_weasyprint_supports_transport_matrix(adapters, monkeypatch, transport, supported):
    monkeypatch.setattr(adapters.weasyprint, "find_spec", lambda name: object())
    provider = adapters.weasyprint.provider()
    assert provider.supports_transport(transport, None) is supported
    assert provider.supports_transport(transport, object()) is supported


def test_weasyprint_renderer_disappearing_after_probe(adapters, monkeypatch):
    declared = make_provider_record(
        "weasyprint",
        distribution="pyxsd-catalog",
        entry_point="weasyprint",
        capabilities=("render.xhtml.pdf",),
    )
    registry = ProviderRegistry(catalog=catalog_for(declared), entry_points=lambda: ())
    registry.register(declared, adapters.weasyprint.provider)
    record = TransformRecord(
        "demo",
        "pdf",
        "1",
        input="format/locked@1",
        output="format/locked@1",
        provider="provider/weasyprint@1",
        capability="render.xhtml.pdf",
    )
    monkeypatch.setattr(
        adapters.weasyprint, "import_module", lambda name: SimpleNamespace(HTML=FakeHTML())
    )
    monkeypatch.setattr(adapters.weasyprint, "version", lambda name: "62.0")
    assert registry.probe(record.provider).available
    error = OSError("native library removed")

    def load(name):
        raise error

    monkeypatch.setattr(adapters.weasyprint, "import_module", load)
    with pytest.raises(CapabilityUnavailable) as caught:
        run_transform(ProviderTransform(registry, record), xhtml_document())
    assert caught.value.__cause__ is error
    assert caught.value.capabilities == ("render.xhtml.pdf",)


# ---------------------------------------------------------------------------
# WeasyPrint PolicyUrlFetcher
# ---------------------------------------------------------------------------


def test_fetcher_bag_hit_precedes_policy_and_other_hosts_are_denied(adapters):
    fetcher = adapters.weasyprint.PolicyUrlFetcher(
        policy=LocalCSS("/unrelated.css"),
        resource_bag=css_bag(uri="invoices/assets/main.css"),
        base_uri=BASE_URI,
    )
    url = "https://invoice.test/invoices/assets/main.css"
    assert fetcher.fetch(url + "#style") == {
        "string": CSS,
        "mime_type": "text/css",
        "redirected_url": url,
    }
    assert fetcher.policy.reads == []
    with pytest.raises(ResourcePolicyError):
        fetcher.fetch("https://other.test/invoices/assets/main.css")


def test_fetcher_addresses_members_below_the_package_origin(adapters):
    base = "https://articles.test/articles/guide/index.xhtml"
    bag = css_bag(uri="assets/main.css")
    # A nested document's "../assets/main.css" resolves below the origin root,
    # and a query names the same member as package inspection resolves it.
    fetcher = adapters.weasyprint.PolicyUrlFetcher(resource_bag=bag, base_uri=base)
    assert fetcher.fetch("https://articles.test/assets/main.css")["string"] == CSS
    assert fetcher.fetch("https://articles.test/assets/main.css?v=1")["string"] == CSS
    # The same member name read relative to the document's own directory
    # names no bag member: it is not a package hit and never reads the disk.
    policy = LocalCSS("/unrelated.css")
    fetcher = adapters.weasyprint.PolicyUrlFetcher(policy=policy, resource_bag=bag, base_uri=base)
    with pytest.raises(ResourcePolicyError, match="denied"):
        fetcher.fetch("https://articles.test/articles/guide/assets/main.css")
    assert policy.reads == []


def test_fetcher_anonymous_base_serves_only_bag_members(adapters):
    fetcher = adapters.weasyprint.PolicyUrlFetcher(
        resource_bag=css_bag(uri="assets/main theme.css", media_type=None)
    )
    assert fetcher.fetch("assets/main%20theme.css")["mime_type"] == "text/css"
    assert fetcher.fetch("assets/main%20theme.css")["string"] == CSS
    for url in ("assets/missing.css", "assets/%2e%2e/missing.css"):
        with pytest.raises(ResourcePolicyError):
            fetcher.fetch(url)


@pytest.mark.parametrize(
    ("base_uri", "expected"),
    [
        (None, "https://pyxsd.invalid/"),
        ("<memory>", "https://pyxsd.invalid/"),
        ("https://invoice.test/invoice.xhtml", "https://invoice.test/invoice.xhtml"),
    ],
)
def test_fetcher_base_url_for_anonymous_and_remote_bases(adapters, base_uri, expected):
    fetcher = adapters.weasyprint.PolicyUrlFetcher(base_uri=base_uri)
    assert fetcher.base_url == expected


def test_fetcher_base_url_for_a_local_base(adapters, tmp_path):
    base = tmp_path / "invoice.xhtml"
    fetcher = adapters.weasyprint.PolicyUrlFetcher(base_uri=str(base))
    assert fetcher.base_url == base.as_uri()


def test_fetcher_reads_a_file_uri_only_via_the_policy(adapters, tmp_path):
    path = tmp_path / "invoice style.css"
    path.write_bytes(CSS)
    base = tmp_path / "invoice.xhtml"
    policy = LocalCSS(path)
    fetcher = adapters.weasyprint.PolicyUrlFetcher(policy=policy, base_uri=str(base))
    assert fetcher.fetch(path.as_uri()) == {
        "string": CSS,
        "mime_type": "text/css",
        "redirected_url": path.as_uri(),
    }
    assert policy.reads == [(str(path), str(base), "text")]


def test_fetcher_denies_a_file_uri_from_a_remote_input(adapters, tmp_path):
    path = tmp_path / "style.css"
    policy = LocalCSS(path)
    fetcher = adapters.weasyprint.PolicyUrlFetcher(policy=policy, base_uri=BASE_URI)
    with pytest.raises(ResourcePolicyError, match="remote input"):
        fetcher.fetch(path.as_uri())
    assert policy.reads == []


@pytest.mark.parametrize(
    "url",
    ["file://server/style.css", "file:relative.css", "file:///foo%00.css", "file:///foo.css?q=1"],
)
def test_fetcher_denies_ambiguous_file_uris_without_the_policy(adapters, url):
    policy = LocalCSS("/not-opened.css")
    with pytest.raises(ResourcePolicyError, match="file URI"):
        adapters.weasyprint.PolicyUrlFetcher(policy=policy).fetch(url)
    assert policy.reads == []


def test_fetcher_explicit_relative_file_uri_ignores_a_local_base(adapters, tmp_path):
    policy = LocalCSS(tmp_path / "invoice.css")
    fetcher = adapters.weasyprint.PolicyUrlFetcher(
        policy=policy, base_uri=(tmp_path / "index.xhtml").as_uri()
    )
    with pytest.raises(ResourcePolicyError, match="file URI"):
        fetcher.fetch("file:invoice.css")
    assert policy.reads == []


@pytest.mark.parametrize(
    "url",
    [
        "file:///not-authorized.css",
        "http://assets.test/main.css",
        "https://assets.test/main.css",
        "catalog:demo/resource/unknown@1",
        "data:text/css,p%7B%7D",
        "ftp://assets.test/main.css",
        "unknown://assets.test/main.css",
    ],
)
def test_fetcher_has_no_implicit_external_fetcher(adapters, url):
    with pytest.raises(ResourcePolicyError, match="denied"):
        adapters.weasyprint.PolicyUrlFetcher().fetch(url)


@pytest.mark.parametrize("url", ["http://assets.test/x.css", "data:text/css,p%7B%7D", "xyz:a"])
def test_fetcher_never_uses_a_local_policy_as_an_external_fetcher(adapters, url):
    policy = LocalCSS("/not-opened.css")
    with pytest.raises(ResourcePolicyError, match="denied"):
        adapters.weasyprint.PolicyUrlFetcher(policy=policy).fetch(url)
    assert not policy.reads


def test_fetcher_denies_an_https_url_without_a_catalog_policy(adapters):
    policy = LocalCSS("/not-opened.css")
    fetcher = adapters.weasyprint.PolicyUrlFetcher(policy=policy, base_uri=BASE_URI)
    with pytest.raises(ResourcePolicyError, match="catalog policy"):
        fetcher.fetch("https://assets.test/main.css")
    assert policy.reads == []


def test_fetcher_denies_a_missing_package_member_at_the_reserved_base(adapters):
    policy = LocalCSS("/not-opened.css")
    fetcher = adapters.weasyprint.PolicyUrlFetcher(
        policy=policy,
        resource_bag=ResourceBag(
            (
                PipelineResource.from_bytes(
                    "invoice.xhtml",
                    b"<html/>",
                    media_type="application/xhtml+xml",
                    origin=SourceRef("package"),
                ),
            )
        ),
        base_uri=PACKAGE_BASE_URI,
    )
    with pytest.raises(ResourcePolicyError, match="denied"):
        fetcher.fetch("styles/invoice.css")
    assert policy.reads == []


@pytest.fixture
def cached_css(tmp_path):
    url = "https://assets.test/start.css"
    final_url = "https://assets.test/revisions/1"
    manifest = tmp_path / "resources.toml"
    manifest.write_text(f"""catalog_version = 1
manifest_id = "xrechnung/resources"
namespace = "demo"
manifest_revision = "1"

[resources.style]
revision = "1"
url = "{url}"
media_type = "text/css"
sha256 = "{sha256(CSS).hexdigest()}"
""")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    cache = ResourceCache(tmp_path / "cache")
    store = VerifiedResourceStore(cache)
    record = catalog.get("catalog:demo/resource/style@1")
    store.put(record, ResourceData(final_url, CSS), provenance=record.provenance)
    remote = RemoteResourcePolicy(
        allowed_origins=("https://assets.test",),
        allow_local_remote=True,
        resolver=lambda _: ("93.184.216.34",),
    )
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    return policy, url, final_url, record, cache


def test_fetcher_verified_catalog_hit_by_url_and_by_id(adapters, cached_css):
    policy, url, final_url, record, _cache = cached_css
    fetcher = adapters.weasyprint.PolicyUrlFetcher(policy=policy)
    expected = {"string": CSS, "mime_type": "text/css", "redirected_url": final_url}
    assert fetcher.fetch(url) == expected
    assert fetcher.fetch(str(record.id)) == expected


def test_fetcher_catalog_misses_are_denied(adapters, cached_css):
    policy, _url, _final, _record, _cache = cached_css
    fetcher = adapters.weasyprint.PolicyUrlFetcher(policy=policy)
    with pytest.raises(ResourcePolicyError, match="catalog pin"):
        fetcher.fetch("https://assets.test/not-in-catalog.css")
    with pytest.raises(KeyError):
        fetcher.fetch("catalog:demo/resource/unknown@1")


def test_fetcher_local_catalog_pin_supplies_bytes(adapters, tmp_path):
    css = tmp_path / "invoice.css"
    css.write_bytes(CSS)
    manifest = tmp_path / "resources.toml"
    manifest.write_text(f"""catalog_version = 1
manifest_id = "xrechnung/resources"
namespace = "demo"
manifest_revision = "1"

[resources.style]
revision = "1"
path = "invoice.css"
media_type = "text/css"
sha256 = "{sha256(CSS).hexdigest()}"
""")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    policy = CatalogResourcePolicy(
        catalog, LocalCSS(css), store=VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    )
    fetcher = adapters.weasyprint.PolicyUrlFetcher(policy=policy)
    assert fetcher.fetch("catalog:demo/resource/style@1") == {
        "string": CSS,
        "mime_type": "text/css",
        "redirected_url": css.as_uri(),
    }


def test_weasyprint_catalog_cache_miss_is_not_a_partial_render(adapters, cached_css, tmp_path):
    from pyxsd.catalog.errors import ResourceUnavailable

    policy, url, _final, _record, _cache = cached_css
    empty_policy = CatalogResourcePolicy(
        policy.catalog,
        policy.policy,
        store=VerifiedResourceStore(ResourceCache(tmp_path / "empty-cache")),
    )
    html = FakeHTML()
    html.fetch_urls = (url,)
    transform = adapters.weasyprint.WeasyPrintTransform(
        html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher(policy=empty_policy)
    )
    with pytest.raises(AdapterExecutionError, match="fetch") as caught:
        run_transform(transform, package_document())
    assert isinstance(caught.value.__cause__, ResourceUnavailable)


def test_weasyprint_changed_catalog_bytes_are_fatal_even_if_swallowed(adapters, cached_css):
    from pyxsd.catalog.errors import ResourceVerificationError

    policy, url, _final, record, cache = cached_css
    cache._object_path(record.sha256).write_bytes(b"changed")
    html = FakeHTML()
    html.fetch_urls = (url, "styles/invoice.css")
    html.swallow_fetch_error = True
    fetcher = adapters.weasyprint.PolicyUrlFetcher(policy=policy, resource_bag=css_bag())
    with pytest.raises(AdapterExecutionError, match="fetch") as caught:
        run_transform(
            adapters.weasyprint.WeasyPrintTransform(html_factory=html, fetcher=fetcher),
            package_document(),
        )
    assert isinstance(caught.value.__cause__, ResourceVerificationError)
    assert not html.responses


@pytest.mark.parametrize(
    ("budget", "limit", "fetches"),
    [
        ("max_input_bytes", 1, ()),
        ("max_output_bytes", 1, ()),
        ("max_resource_fetches", 1, ("styles/invoice.css", "styles/invoice.css")),
        ("max_resource_bytes", len(CSS) - 1, ("styles/invoice.css",)),
        ("max_total_resource_bytes", len(CSS), ("styles/invoice.css", "styles/invoice.css")),
    ],
)
def test_weasyprint_budgets_are_operational_failures(adapters, budget, limit, fetches):
    html = FakeHTML()
    html.fetch_urls = fetches
    transform = adapters.weasyprint.WeasyPrintTransform(
        html_factory=html,
        fetcher=adapters.weasyprint.PolicyUrlFetcher(resource_bag=css_bag()),
    )
    with pytest.raises(AdapterExecutionError, match=budget) as caught:
        run_transform(transform, package_document(), budgets={budget: limit})
    assert isinstance(caught.value.__cause__, ResourceLimitError)


def test_weasyprint_fetch_budget_is_fresh_and_run_budgets_win(adapters):
    html = FakeHTML()
    html.fetch_urls = ("styles/invoice.css",)
    fetcher = adapters.weasyprint.PolicyUrlFetcher(
        resource_bag=css_bag(), budgets={"max_resource_fetches": 0}
    )
    transform = adapters.weasyprint.WeasyPrintTransform(html_factory=html, fetcher=fetcher)
    for _ in range(2):
        result = run_transform(
            transform,
            package_document(),
            budgets={"max_resource_fetches": 1, "max_output_bytes": 9},
        )
        assert b64decode(result.xdm[0].lexical) == b"%PDF-fake"
    assert len(html.responses) == 2


def test_weasyprint_renderer_exception_stays_operational(adapters):
    html = FakeHTML()
    html.error = RuntimeError("render failed")
    with pytest.raises(AdapterExecutionError, match="render") as caught:
        run_transform(
            adapters.weasyprint.WeasyPrintTransform(
                html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher()
            ),
            package_document(),
        )
    assert caught.value.__cause__ is html.error


def test_weasyprint_non_pdf_bytes_are_not_success(adapters):
    html = FakeHTML()
    html.pdf = b"not a pdf"
    with pytest.raises(AdapterExecutionError, match="PDF bytes"):
        run_transform(
            adapters.weasyprint.WeasyPrintTransform(
                html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher()
            ),
            package_document(),
        )


@pytest.mark.parametrize("payload", [None, bytearray(b"%PDF-fake"), "%PDF-fake", b""])
def test_weasyprint_missing_or_non_bytes_pdf_is_not_success(adapters, payload):
    html = FakeHTML()
    html.pdf = payload
    with pytest.raises(AdapterExecutionError, match="nonempty bytes"):
        run_transform(
            adapters.weasyprint.WeasyPrintTransform(
                html_factory=html, fetcher=adapters.weasyprint.PolicyUrlFetcher()
            ),
            package_document(),
        )


def test_weasyprint_rendering_a_composed_package_uses_its_bag(adapters, monkeypatch):
    _transform, package = compose(adapters, xhtml_document())
    html = FakeHTML()
    html.fetch_urls = ("styles/invoice.css",)
    monkeypatch.setattr(
        adapters.weasyprint, "import_module", lambda name: SimpleNamespace(HTML=html)
    )
    transform = adapters.weasyprint.provider().transform(
        record_stub(WEASY_ID),
        resources={},
        context=ProviderExecutionContext(
            resource_bag=package.resources, base_uri=package.provenance.source.base_uri
        ),
    )
    result = run_transform(transform, package, action_id="render")
    assert html.base_url == PACKAGE_BASE_URI
    assert b"styles/invoice.css" in html.xhtml
    assert html.responses == [
        {
            "string": CSS,
            "mime_type": "text/css",
            "redirected_url": "https://pyxsd.invalid/styles/invoice.css",
        }
    ]
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake"
    assert result.format == PDF_FORMAT


# ---------------------------------------------------------------------------
# ReportLab adapter: invoice facts
# ---------------------------------------------------------------------------


def key(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}"


def rich_root() -> dict:
    cbc, cac = CBC, CAC
    return {
        key(cbc, "ID"): "INV-42",
        key(cbc, "IssueDate"): "2026-01-01",
        key(cbc, "DueDate"): "2026-01-15",
        key(cbc, "InvoiceTypeCode"): "380",
        key(cbc, "DocumentCurrencyCode"): "EUR",
        key(cbc, "BuyerReference"): "buyer-7",
        key(cbc, "Note"): ["first note", "second note"],
        key(cac, "AccountingSupplierParty"): {
            key(cac, "Party"): {
                key(cac, "PartyName"): {key(cbc, "Name"): "Supplier GmbH"},
                key(cac, "PostalAddress"): {
                    key(cbc, "StreetName"): "Main 1",
                    key(cbc, "PostalZone"): "10115",
                    key(cbc, "CityName"): "Berlin",
                    key(cac, "Country"): {key(cbc, "IdentificationCode"): "DE"},
                },
                key(cac, "PartyTaxScheme"): {key(cbc, "CompanyID"): "DE123"},
                key(cbc, "EndpointID"): {"$": "supplier-endpoint", "@schemeID": "em"},
            }
        },
        key(cac, "AccountingCustomerParty"): {
            key(cac, "Party"): {
                key(cac, "PartyLegalEntity"): {key(cbc, "RegistrationName"): "Customer AG"},
                key(cac, "PostalAddress"): {key(cbc, "CityName"): "Paris"},
            }
        },
        key(cac, "LegalMonetaryTotal"): {
            key(cbc, "LineExtensionAmount"): "300.0",
            key(cbc, "TaxExclusiveAmount"): "300.0",
            key(cbc, "TaxInclusiveAmount"): "336.9",
            key(cbc, "PayableAmount"): "336.9",
        },
        key(cac, "AllowanceCharge"): [
            {
                key(cbc, "ChargeIndicator"): "true",
                key(cbc, "Amount"): "10",
                key(cbc, "AllowanceChargeReason"): "freight",
            },
            {key(cbc, "ChargeIndicator"): "false", key(cbc, "Amount"): "5"},
        ],
        key(cac, "TaxTotal"): {
            key(cac, "TaxSubtotal"): [
                {
                    key(cac, "TaxCategory"): {key(cbc, "ID"): "S", key(cbc, "Percent"): "19.0"},
                    key(cbc, "TaxableAmount"): "300.0",
                    key(cbc, "TaxAmount"): "36.9",
                },
                {
                    key(cac, "TaxCategory"): {},
                    key(cbc, "TaxableAmount"): "0",
                    key(cbc, "TaxAmount"): "0",
                },
            ]
        },
        key(cac, "InvoiceLine"): [
            {
                key(cbc, "ID"): "1",
                key(cac, "Item"): {key(cbc, "Description"): "Widget", key(cbc, "Name"): "ignored"},
                key(cbc, "InvoicedQuantity"): {"$": "2", "@unitCode": "C62"},
                key(cbc, "LineExtensionAmount"): "100",
                key(cac, "Price"): {key(cbc, "PriceAmount"): "50"},
            },
            {
                key(cac, "Item"): {key(cbc, "Name"): "Fallback item"},
                key(cbc, "InvoicedQuantity"): "3",
                key(cbc, "LineExtensionAmount"): "200",
                key(cac, "Price"): {key(cbc, "PriceAmount"): "100"},
            },
            {
                key(cac, "Item"): {},
                key(cbc, "LineExtensionAmount"): "0",
                key(cac, "Price"): {key(cbc, "PriceAmount"): "0"},
            },
        ],
    }


def single_root() -> dict:
    cbc, cac = CBC, CAC
    return {
        key(cbc, "ID"): "INV-SINGLE",
        key(cbc, "Note"): "only note",
        key(cac, "AccountingSupplierParty"): {
            key(cac, "Party"): {
                key(cac, "PostalAddress"): {
                    key(cbc, "StreetName"): "Only Street",
                    key(cac, "Country"): {key(cbc, "IdentificationCode"): "FR"},
                },
                key(cbc, "EndpointID"): "plain-endpoint",
            }
        },
        key(cac, "AccountingCustomerParty"): {
            key(cac, "Party"): {
                key(cac, "PartyName"): {key(cbc, "Name"): "Customer"},
                key(cac, "PostalAddress"): {key(cbc, "PostalZone"): "75001"},
            }
        },
        key(cac, "LegalMonetaryTotal"): {key(cbc, "PayableAmount"): "10"},
        key(cac, "AllowanceCharge"): {
            key(cbc, "ChargeIndicator"): "false",
            key(cbc, "Amount"): "1",
            key(cbc, "AllowanceChargeReason"): "discount",
        },
        key(cac, "TaxTotal"): {
            key(cac, "TaxSubtotal"): {
                key(cac, "TaxCategory"): {key(cbc, "ID"): "Z"},
                key(cbc, "TaxableAmount"): "10",
                key(cbc, "TaxAmount"): "0",
            }
        },
        key(cac, "InvoiceLine"): {
            key(cbc, "ID"): "9",
            key(cac, "Item"): {key(cbc, "Name"): "Single"},
            key(cbc, "InvoicedQuantity"): {"@unitCode": "HUR"},
            key(cbc, "LineExtensionAmount"): "10",
            key(cac, "Price"): {key(cbc, "PriceAmount"): "10"},
        },
    }


def test_reportlab_fact_normalisation_helpers(adapters):
    module = adapters.reportlab
    assert module._first(["a", "b"]) == "a"
    assert module._first([]) is None
    assert module._first("x") == "x"
    assert module._text(["a"]) == "a"
    assert module._text([]) is None
    assert module._text({"$": "v", "@attr": "1"}) == "v"
    assert module._text({"@attr": "1"}) is None
    assert module._text(None) is None
    assert module._text(5) is None
    assert module._mapping([{"a": 1}]) == {"a": 1}
    assert module._mapping([]) == {}
    assert module._mapping("x") == {}
    assert module._mapping({"a": 1}) == {"a": 1}
    assert module._elements({"k": {"a": 1}}, "k") == [{"a": 1}]
    assert module._elements({"k": [{"a": 1}, "skip", {"b": 2}]}, "k") == [{"a": 1}, {"b": 2}]
    assert module._elements({}, "k") == []
    assert module._strings("one") == ["one"]
    assert module._strings(["a", "", None]) == ["a"]
    assert module._strings(None) == []
    assert module.money(None) == DASH
    assert module.money("336.9") == "336.90"
    assert module.percent(None) == DASH
    assert module.percent("19.0") == "19"
    assert module.percent("7.5") == "7.5"


def test_reportlab_invoice_facts_preserve_lexical_values(adapters):
    facts = adapters.reportlab._invoice_facts(bound_document(rich_root()))
    assert facts["id"] == "INV-42"
    assert facts["currency"] == "EUR"
    assert facts["notes"] == ["first note", "second note"]
    assert facts["totals"]["payable"] == "336.9"
    assert facts["totals"]["payable"] != "336.90"
    assert facts["supplier"]["name"] == "Supplier GmbH"
    assert facts["supplier"]["address"] == ["Main 1", "10115 Berlin", "DE"]
    assert facts["supplier"]["endpoint"] == "supplier-endpoint"
    assert facts["supplier"]["endpoint_scheme"] == "em"
    assert facts["customer"]["name"] == "Customer AG"
    assert facts["customer"]["address"] == ["Paris"]
    assert facts["customer"]["tax_id"] is None
    assert facts["allowances"] == [
        {"charge": True, "amount": "10", "reason": "freight"},
        {"charge": False, "amount": "5", "reason": None},
    ]
    assert facts["tax_subtotals"][0]["percent"] == "19.0"
    assert facts["tax_subtotals"][1]["category"] is None
    assert facts["lines"][0]["quantity"] == "2"
    assert facts["lines"][0]["unit_code"] == "C62"
    assert facts["lines"][1]["description"] == "Fallback item"
    assert facts["lines"][1]["unit_code"] is None
    assert facts["lines"][2]["description"] is None
    assert facts["lines"][2]["quantity"] is None


def test_reportlab_invoice_facts_single_forms(adapters):
    facts = adapters.reportlab._invoice_facts(bound_document(single_root()))
    assert facts["notes"] == ["only note"]
    assert facts["supplier"]["name"] is None
    assert facts["supplier"]["address"] == ["Only Street", "FR"]
    assert facts["supplier"]["endpoint"] == "plain-endpoint"
    assert facts["supplier"]["endpoint_scheme"] is None
    assert facts["customer"]["address"] == ["75001"]
    assert facts["lines"][0]["quantity"] is None
    assert facts["lines"][0]["unit_code"] == "HUR"
    assert facts["allowances"] == [{"charge": False, "amount": "1", "reason": "discount"}]
    assert facts["tax_subtotals"][0]["percent"] is None


def test_reportlab_invoice_facts_minimal_document(adapters):
    facts = adapters.reportlab._invoice_facts(bound_document({}))
    assert facts["id"] is None
    assert facts["currency"] is None
    assert facts["notes"] == []
    assert facts["supplier"] == {
        "name": None,
        "address": [],
        "tax_id": None,
        "endpoint": None,
        "endpoint_scheme": None,
    }
    assert facts["totals"] == {
        "line_extension": None,
        "tax_exclusive": None,
        "tax_inclusive": None,
        "payable": None,
    }
    assert facts["lines"] == []
    assert facts["allowances"] == []
    assert facts["tax_subtotals"] == []


# ---------------------------------------------------------------------------
# ReportLab adapter: probe, loading, and transforms
# ---------------------------------------------------------------------------

REPORTLAB_ID = "catalog:pyxsd.official/provider/xrechnung-reportlab@adapter-1"


def reportlab_transform(adapters, monkeypatch, *, renderer=None, context=None):
    if renderer is None:
        renderer, _state = fake_reportlab(adapters)
    monkeypatch.setattr(adapters.reportlab, "_load_reportlab", lambda: renderer)
    return adapters.reportlab.provider().transform(
        record_stub(REPORTLAB_ID),
        resources={},
        context=ProviderExecutionContext() if context is None else context,
    )


def test_reportlab_available_probe_uses_the_installed_version(adapters, monkeypatch):
    renderer, _state = fake_reportlab(adapters)
    monkeypatch.setattr(adapters.reportlab, "_load_reportlab", lambda: renderer)

    def fake_version(name):
        assert name == "reportlab"
        return "4.2.5"

    monkeypatch.setattr(adapters.reportlab, "version", fake_version)
    probe = adapters.reportlab.provider().probe(provider_context(REPORTLAB_ID))
    assert probe.available
    assert probe.capabilities == {"render.xrechnung.pdf"}
    assert probe.observed_name == "ReportLab"
    assert probe.observed_version == "4.2.5"
    assert probe.remediation is None


def test_reportlab_probe_without_distribution_metadata(adapters, monkeypatch):
    renderer, _state = fake_reportlab(adapters)
    monkeypatch.setattr(adapters.reportlab, "_load_reportlab", lambda: renderer)

    def missing_version(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(adapters.reportlab, "version", missing_version)
    probe = adapters.reportlab.provider().probe(provider_context(REPORTLAB_ID))
    assert probe.available
    assert probe.observed_version is None


@pytest.mark.parametrize(
    "error",
    [ModuleNotFoundError("no module", name="reportlab"), OSError("native library missing")],
)
def test_reportlab_unavailable_probe_names_the_extra(adapters, monkeypatch, error):
    def load():
        raise error

    monkeypatch.setattr(adapters.reportlab, "_load_reportlab", load)
    provider = adapters.reportlab.provider()
    probe = provider.probe(provider_context(REPORTLAB_ID))
    assert not probe.available
    assert not probe.capabilities
    assert probe.remediation is not None
    assert probe.remediation.adapter_id == "pyxsd-catalog-xrechnung-reportlab"
    assert probe.remediation.capabilities == ("render.xrechnung.pdf",)
    assert "pyxsd-catalog[reportlab]" in probe.remediation.summary
    assert (
        "uvx --with 'pyxsd[mcp]' --with 'pyxsd-catalog[reportlab]' pyxsd-mcp"
        in probe.remediation.summary
    )
    assert str(error) in probe.details["error"]
    with pytest.raises(CapabilityUnavailable) as caught:
        provider.transform(
            record_stub(REPORTLAB_ID), resources={}, context=ProviderExecutionContext()
        )
    assert caught.value.capabilities == ("render.xrechnung.pdf",)
    assert caught.value.__cause__ is error


def test_reportlab_loader_imports_the_real_submodules(adapters, monkeypatch):
    renderer, _state = fake_reportlab(adapters)
    modules = {
        "reportlab.lib.colors": SimpleNamespace(HexColor=renderer.colors.HexColor),
        "reportlab.lib.enums": SimpleNamespace(TA_LEFT=renderer.ta_left),
        "reportlab.lib.pagesizes": SimpleNamespace(A4=renderer.a4),
        "reportlab.lib.styles": SimpleNamespace(
            ParagraphStyle=renderer.paragraph_style, getSampleStyleSheet=renderer.sample_styles
        ),
        "reportlab.platypus": SimpleNamespace(
            Paragraph=renderer.paragraph,
            SimpleDocTemplate=renderer.simple_doc_template,
            Spacer=renderer.spacer,
            Table=renderer.table,
            TableStyle=renderer.table_style,
        ),
        "reportlab.lib.units": SimpleNamespace(mm=renderer.mm),
    }
    monkeypatch.setattr(adapters.reportlab, "import_module", lambda name: modules[name])
    loaded = adapters.reportlab._load_reportlab()
    assert loaded.colors is modules["reportlab.lib.colors"]
    assert loaded.ta_left == "LEFT"
    assert loaded.a4 == "A4"
    assert loaded.paragraph_style is renderer.paragraph_style
    assert loaded.sample_styles is renderer.sample_styles
    assert loaded.mm == 2
    assert loaded.paragraph is renderer.paragraph
    assert loaded.simple_doc_template is renderer.simple_doc_template
    assert loaded.spacer is renderer.spacer
    assert loaded.table is renderer.table
    assert loaded.table_style is renderer.table_style


@pytest.mark.parametrize(
    ("transport", "supported"),
    [("in-process", True), ("cli", False), ("runner", False), ("http", False)],
)
def test_reportlab_supports_transport_matrix(adapters, monkeypatch, transport, supported):
    monkeypatch.setattr(adapters.reportlab, "find_spec", lambda name: object())
    provider = adapters.reportlab.provider()
    assert provider.supports_transport(transport, None) is supported
    assert provider.supports_transport(transport, object()) is supported


def test_reportlab_renders_a_rich_invoice_to_pdf_bytes(adapters, monkeypatch):
    renderer, state = fake_reportlab(adapters)
    transform = reportlab_transform(adapters, monkeypatch, renderer=renderer)
    document = ubl_document()
    result = run_transform(
        transform,
        document,
        bindings={"ubl": ubl_binding(bound_document(rich_root()))},
        action_id="render",
    )
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake-reportlab"
    assert result.format == PDF_FORMAT
    assert result.provenance.parents == (document.provenance,)
    assert result.provenance.action_id == "render"
    assert transform.adapter_id == "pyxsd-catalog-xrechnung-reportlab"
    assert transform.config_digest is None
    (template,) = state["templates"]
    assert isinstance(template.filename, BytesIO)
    assert template.kwargs["title"] == "Invoice INV-42"
    assert template.kwargs["pagesize"] == "A4"
    texts = [paragraph.text for paragraph in state["paragraphs"]]
    cells = [
        cell
        for table in state["tables"]
        for row in table.rows
        for cell in row
        if isinstance(cell, str)
    ]
    assert any("Invoice INV-42" in text for text in texts)
    assert "336.90 EUR" in cells
    assert any("Supplier GmbH" in text for text in texts)
    assert any("Customer AG" in text for text in texts)
    assert any("first note" in text for text in texts)
    assert len(state["tables"]) == 5


def test_reportlab_renders_a_minimal_invoice(adapters, monkeypatch):
    renderer, state = fake_reportlab(adapters)
    transform = reportlab_transform(adapters, monkeypatch, renderer=renderer)
    result = run_transform(
        transform,
        ubl_document(),
        bindings={"ubl": ubl_binding(bound_document({}))},
        action_id="render",
    )
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake-reportlab"
    (template,) = state["templates"]
    assert template.kwargs["title"] == "Invoice"
    texts = [paragraph.text for paragraph in state["paragraphs"]]
    assert any(text.endswith("Invoice") for text in texts)
    line_tables = [table for table in state["tables"] if table.rows and table.rows[0][0] == "Line"]
    assert len(line_tables) == 1
    assert line_tables[0].rows[-1][1] == "No invoice lines in this document."
    assert len(state["tables"]) == 3


def test_reportlab_binds_a_validated_view_through_public_schema(adapters, monkeypatch):
    from pyxsd import Schema
    from pyxsd.pipeline import ValidatedXdmView

    renderer, state = fake_reportlab(adapters)
    transform = reportlab_transform(adapters, monkeypatch, renderer=renderer)
    schema = Schema.compile(
        BytesIO(
            b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            b'<xs:element name="Invoice" type="xs:string"/>'
            b"</xs:schema>"
        )
    )
    source = ubl_document()
    tree = XdmDocument.parse(b"<Invoice>INV-42</Invoice>").root_element
    view = ValidatedXdmView("validate", tree, source.provenance, schema_pool=schema)
    binding = BindingView(
        name="ubl",
        value="bound through the validated view",
        validity=Validity.VALID,
        source_action="ubl-xsd",
        validated_view=view,
    )
    result = run_transform(transform, source, bindings={"ubl": binding}, action_id="render")
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake-reportlab"
    texts = [paragraph.text for paragraph in state["paragraphs"]]
    assert any("Invoice" in text for text in texts)


def test_reportlab_renders_single_form_invoice_cells(adapters, monkeypatch):
    renderer, state = fake_reportlab(adapters)
    transform = reportlab_transform(adapters, monkeypatch, renderer=renderer)
    run_transform(
        transform,
        ubl_document(),
        bindings={"ubl": ubl_binding(bound_document(single_root()))},
        action_id="render",
    )
    texts = [paragraph.text for paragraph in state["paragraphs"]]
    assert any("only note" in text for text in texts)
    cells = [cell for table in state["tables"] for row in table.rows for cell in row]
    assert f"{DASH} HUR" in cells


@pytest.mark.parametrize(
    "bindings",
    [{}, {"ubl": ubl_binding("not a document")}, {"ubl": ubl_binding(None)}],
    ids=["missing", "wrong-type", "none-value"],
)
def test_reportlab_requires_a_document_ubl_binding(adapters, monkeypatch, bindings):
    transform = reportlab_transform(adapters, monkeypatch)
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(transform, ubl_document(), bindings=bindings)
    assert "'ubl'" in str(caught.value) or "ubl" in str(caught.value)
    assert caught.value.reason == "view"
    assert caught.value.adapter_id == "pyxsd-catalog-xrechnung-reportlab"


def test_reportlab_render_failure_is_an_adapter_error(adapters, monkeypatch):
    error = RuntimeError("platypus boom")
    renderer, _state = fake_reportlab(adapters, build_error=error)
    transform = reportlab_transform(adapters, monkeypatch, renderer=renderer)
    with pytest.raises(AdapterExecutionError) as caught:
        run_transform(
            transform,
            ubl_document(),
            bindings={"ubl": ubl_binding(bound_document(rich_root()))},
        )
    assert caught.value.reason == "conversion"
    assert caught.value.__cause__ is error


@pytest.mark.parametrize(
    "format_",
    [
        FormatRef("application/zip", representation="binary"),
        FormatRef("application/pdf", representation="xdm-document"),
    ],
)
def test_reportlab_rejects_a_non_pdf_target(adapters, monkeypatch, format_):
    renderer, _state = fake_reportlab(adapters)
    monkeypatch.setattr(adapters.reportlab, "_load_reportlab", lambda: renderer)
    with pytest.raises(AdapterExecutionError, match="PDF output format"):
        adapters.reportlab.provider().transform(
            record_stub(REPORTLAB_ID),
            resources={},
            context=ProviderExecutionContext(output_format=format_),
        )


def test_reportlab_honours_a_custom_pdf_target(adapters, monkeypatch):
    target = FormatRef(
        "application/pdf",
        catalog_id="catalog:pyxsd.official/format/pdf@1",
        representation="binary",
    )
    transform = reportlab_transform(
        adapters, monkeypatch, context=ProviderExecutionContext(output_format=target)
    )
    result = run_transform(
        transform,
        ubl_document(),
        bindings={"ubl": ubl_binding(bound_document({}))},
    )
    assert result.format is target
