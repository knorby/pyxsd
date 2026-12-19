"""One inspected XHTML package across the in-process, CLI, and runner transports.

Every renderer transport starts from the same ``inspect_xhtml_package``
snapshot: the verified primary bytes, the primary member path, the logical
base, and the package bag. The article here is not an invoice: its primary
member is nested and its stylesheet refers to a figure through ``..``.

Doubles capture exactly what each transport hands to the renderer, the
confined CLI, and the prepared runner. The real-renderer tests never skip for
a missing renderer: they fail with setup guidance. Only the confined CLI
proof keeps the platform gate, because it needs a confinement mechanism the
host may not have.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from urllib.parse import urljoin, urlsplit
from urllib.request import url2pathname

import pytest
import pyxsd_catalog.adapters._cli as cli_adapter
import pyxsd_catalog.adapters.weasyprint as weasy_adapter
from pypdf import PdfReader
from pyxsd_catalog.adapters.xhtml import XhtmlResourcesProvider
from pyxsd_catalog.runners import weasyprint as weasy_runner

from pyxsd.catalog import (
    Catalog,
    CatalogId,
    CatalogResourcePolicy,
    FileCatalogSource,
    ResourceCache,
    TransformRecord,
    VerifiedResourceStore,
)
from pyxsd.formats.xhtml import XhtmlPackageError, inspect_xhtml_package
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    PipelineResource,
    ResourceBag,
    ResourceLimitError,
    SourceRef,
    TransformInput,
)
from pyxsd.pipeline.providers import ProviderExecutionContext
from pyxsd.providers.local import LocalProcessError, ProcessResult
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xslt import SerializationParameters, encode_xdm

NS = "catalog:pyxsd.official"
WEASY_CAPABILITY = "render.xhtml.pdf"
WEASY_PROVIDER_ID = f"{NS}/provider/weasyprint@adapter-1"
PDF_FORMAT = FormatRef("application/pdf", representation="binary")
PACKAGE_FORMAT = FormatRef(
    "application/vnd.pyxsd.xhtml-package",
    catalog_id=f"{NS}/format/xhtml-package@2",
    representation="resource-package",
)

# The article: a nested primary member, a stylesheet reached through ``..``,
# and one figure referenced from both the document and that stylesheet.
ARTICLE_MEMBER = "articles/guide/index.xhtml"
ARTICLE_BASE_URI = "https://pyxsd.invalid/articles/guide/index.xhtml"
ARTICLE_TITLE = "A field guide to clouds"
ARTICLE_STYLESHEET = "../../styles/site.css"
ARTICLE_FIGURE = "../../assets/images/figure.svg"
CSS_FIGURE = "../assets/images/figure.svg"
ARTICLE_XHTML = (
    '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:edm="urn:editorial:metadata" '
    'xml:lang="en"><head>'
    f"<title>{ARTICLE_TITLE}</title>"
    '<edm:series volume="2">Sky notes</edm:series>'
    '<meta name="description" content="Notes on reading the sky"/>'
    f'<link rel="stylesheet" type="text/css" href="{ARTICLE_STYLESHEET}"/>'
    "</head><body>"
    '<article edm:edition="first"><h1>Clouds</h1>'
    "<p>Look for <em>thin layers</em> above the horizon.</p>"
    f'<img src="{ARTICLE_FIGURE}" alt="A layered cloud"/>'
    "</article></body></html>"
).encode()
# @page sets a square 8cm page, the paragraph carries a CSS colour, and the
# article paints the figure as a background through the nested stylesheet.
ARTICLE_CSS = (
    b"@page { size: 8cm 8cm; margin: 0; }\n"
    b"article { background-image: url('../assets/images/figure.svg'); }\n"
    b"p { color: #004488; }\n"
)
# The fill colour #c8005f occurs nowhere but inside this nested asset.
ARTICLE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 20" '
    b'width="40pt" height="10pt">'
    b'<rect width="80" height="20" fill="#c8005f"/>'
    b'<path d="M 0 10 Q 40 0 80 10 Q 40 20 0 10 Z" fill="#ffffff"/></svg>'
)
PAGE_POINTS = 8 * 72 / 2.54  # 8cm
PARAGRAPH_COLOUR = rb"0 0\.266\d* 0\.533\d* rg"  # p { color: #004488 }
FIGURE_COLOUR = rb"0\.784\d* 0 0\.372\d* rg"  # SVG rect fill #c8005f
FAKE_PDF = b"%PDF-1.7 fake"
ROOT_RELATIVE_XHTML = ARTICLE_XHTML.replace(
    f'href="{ARTICLE_STYLESHEET}"'.encode(), b'href="/styles/site.css"'
).replace(f'src="{ARTICLE_FIGURE}"'.encode(), b'src="/assets/images/figure.svg"')
ABSOLUTE_XHTML = ARTICLE_XHTML.replace(
    f'href="{ARTICLE_STYLESHEET}"'.encode(),
    b'href="https://pyxsd.invalid/styles/site.css"',
).replace(
    f'src="{ARTICLE_FIGURE}"'.encode(),
    b'src="https://pyxsd.invalid/assets/images/figure.svg"',
)
SCHEME_RELATIVE_XHTML = ARTICLE_XHTML.replace(
    f'href="{ARTICLE_STYLESHEET}"'.encode(), b'href="//pyxsd.invalid/styles/site.css"'
).replace(f'src="{ARTICLE_FIGURE}"'.encode(), b'src="//pyxsd.invalid/assets/images/figure.svg"')
REFERENCE_FORMS = [
    pytest.param(ARTICLE_XHTML, ARTICLE_STYLESHEET, ARTICLE_FIGURE, id="relative"),
    pytest.param(
        ROOT_RELATIVE_XHTML,
        "/styles/site.css",
        "/assets/images/figure.svg",
        id="root-relative",
    ),
    pytest.param(
        ABSOLUTE_XHTML,
        "https://pyxsd.invalid/styles/site.css",
        "https://pyxsd.invalid/assets/images/figure.svg",
        id="absolute-same-origin",
    ),
    pytest.param(
        SCHEME_RELATIVE_XHTML,
        "//pyxsd.invalid/styles/site.css",
        "//pyxsd.invalid/assets/images/figure.svg",
        id="scheme-relative-same-origin",
    ),
]

# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------


def resolved(data: bytes, source: str):
    return SimpleNamespace(read_bytes=lambda: data, source=source, digest=sha256(data).hexdigest())


def xdm_tree(xml: bytes):
    """Parse *xml* through the supported pipeline resource XDM surface."""
    return PipelineResource.from_bytes(
        "source.xhtml",
        xml,
        media_type="application/xhtml+xml",
        origin=SourceRef("fixture"),
    ).to_xdm()


def xhtml_source(xml: bytes, source_id: str = "guide") -> PipelineDocument:
    return PipelineDocument(
        (xdm_tree(xml),),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef(source_id)),
    )


def compose(
    xml: bytes,
    settings: dict,
    resources: dict,
) -> PipelineDocument:
    """Compose through the catalog's general ``@2`` composition adapter."""
    record = TransformRecord(
        "demo",
        "compose",
        "2",
        input="format/xhtml@1",
        output="format/xhtml-package@2",
        provider="provider/xhtml-resources@formula-1",
        capability="compose.xhtml.resources",
        settings=settings,
    )
    transform = XhtmlResourcesProvider().transform(
        record, resources=resources, context=ProviderExecutionContext()
    )
    return transform.transform(TransformInput(xhtml_source(xml), {}, {}), AdapterContext("compose"))


def article_settings(*, base_uri: str | None = None, with_figure: bool = True) -> dict:
    settings = {
        "document_uri": ARTICLE_MEMBER,
        "stylesheet": "resource/article-css@1",
        "stylesheet_uri": "styles/site.css",
    }
    if base_uri is not None:
        settings["base_uri"] = base_uri
    if with_figure:
        settings["assets"] = {"assets/images/figure.svg": "figure"}
    return settings


def article_package(
    *,
    xml: bytes = ARTICLE_XHTML,
    css: bytes = ARTICLE_CSS,
    svg: bytes | None = ARTICLE_SVG,
    base_uri: str | None = None,
) -> PipelineDocument:
    """A composed ``@2`` article package with nested members."""
    resources = {"stylesheet": resolved(css, "package:test:styles/site.css")}
    if svg is not None:
        resources["figure"] = resolved(svg, "package:test:assets/images/figure.svg")
    settings = article_settings(base_uri=base_uri, with_figure=svg is not None)
    return compose(xml, settings, resources)


def primary_bytes(package: PipelineDocument) -> bytes:
    return inspect_xhtml_package(package).primary_bytes


def run(transform, package, **context) -> PipelineDocument:
    return transform.transform(
        TransformInput(package, {}, {}), AdapterContext("publish", **context)
    )


def pdf_of(result: PipelineDocument) -> bytes:
    return base64.b64decode(result.xdm[0].lexical)


def provider_record():
    return SimpleNamespace(provider=CatalogId.parse(WEASY_PROVIDER_ID))


def pdf_text(pdf: bytes) -> str:
    """Extract all text from a PDF (assertions only)."""
    reader = PdfReader(io.BytesIO(pdf))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


# ---------------------------------------------------------------------------
# Transport doubles
# ---------------------------------------------------------------------------


class FakeHTML:
    """A ``weasyprint.HTML`` stand-in resolving the article like the renderer."""

    pdf = FAKE_PDF
    error: Exception | None = None
    extra_urls: ClassVar[tuple[str, ...]] = ()
    stylesheet_href: ClassVar[str] = ARTICLE_STYLESHEET
    figure_href: ClassVar[str] = ARTICLE_FIGURE
    instances: ClassVar[list[FakeHTML]] = []

    def __init__(self, *, string: bytes, base_url: str, url_fetcher) -> None:
        self.string = string
        self.base_url = base_url
        self.url_fetcher = url_fetcher
        self.fetched: list[tuple[str, dict]] = []
        self.info: dict[str, str] | None = None
        FakeHTML.instances.append(self)

    def fetch(self, url: str) -> dict:
        response = self.url_fetcher(url)
        self.fetched.append((url, response))
        return response

    def write_pdf(self, finisher=None) -> bytes:
        # Document references resolve against the logical base; stylesheet
        # URLs resolve against the stylesheet's own response URL.
        for url in self.extra_urls:
            self.fetch(url)
        stylesheet = self.fetch(urljoin(self.base_url, self.stylesheet_href))
        self.fetch(urljoin(stylesheet["redirected_url"], CSS_FIGURE))
        self.fetch(urljoin(self.base_url, self.figure_href))
        if self.error is not None:
            raise self.error
        info = {
            "Producer": "WeasyPrint 0-fake",
            "Title": ARTICLE_TITLE,
            "Subject": "Notes on reading the sky",
        }
        if finisher is not None:
            finisher(self, SimpleNamespace(info=info))
        self.info = info
        return self.pdf


def install_fake_renderer(monkeypatch) -> None:
    FakeHTML.instances = []
    FakeHTML.pdf = FAKE_PDF
    FakeHTML.error = None
    FakeHTML.extra_urls = ()
    FakeHTML.stylesheet_href = ARTICLE_STYLESHEET
    FakeHTML.figure_href = ARTICLE_FIGURE
    monkeypatch.setattr(weasy_adapter, "import_module", lambda name: SimpleNamespace(HTML=FakeHTML))


FAKE_RUNNER = """
import base64, json, sys
MODE = __MODE__
CAPABILITY = __CAPABILITY__
RECORD = __RECORD__
LOG = __LOG__
def emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.write("\\n")
if "--probe" in sys.argv:
    emit({"protocol": 1, "capability": CAPABILITY, "ready": True})
else:
    with open(LOG, "a", encoding="utf-8") as stream:
        stream.write("run\\n")
    with open(RECORD, "w", encoding="utf-8") as stream:
        json.dump(json.loads(sys.stdin.buffer.read().decode("utf-8")), stream)
    if MODE == "error-conversion":
        emit({"protocol": 1, "ok": False, "error": {"code": "conversion-failed", "message": "fake conversion failed"}})
    elif MODE == "bad-pdf":
        emit({"protocol": 1, "ok": True, "output": {"pdf": "!!!not-base64!!!"}})
    elif MODE == "non-pdf":
        emit({"protocol": 1, "ok": True, "output": {"pdf": base64.b64encode(b"not-a-pdf").decode("ascii")}})
    elif MODE == "empty-pdf":
        emit({"protocol": 1, "ok": True, "output": {"pdf": ""}})
    else:
        emit({"protocol": 1, "ok": True, "output": {"pdf": base64.b64encode(b"%PDF-1.7 fake runner").decode("ascii")}})
"""


def write_fake_runner_root(tmp_path: Path, *, mode: str = "ok") -> Path:
    """Write a fake ``pyxsd_catalog.runners`` package recording each request."""
    root = tmp_path / "fake-src"
    package = root / "pyxsd_catalog" / "runners"
    package.mkdir(parents=True, exist_ok=True)
    (root / "pyxsd_catalog" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "weasyprint.py").write_text(
        FAKE_RUNNER.replace("__MODE__", repr(mode))
        .replace("__CAPABILITY__", repr(WEASY_CAPABILITY))
        .replace("__RECORD__", repr(str(tmp_path / "request.json")))
        .replace("__LOG__", repr(str(tmp_path / "runner.log"))),
        encoding="utf-8",
    )
    return root


class RunLog:
    """Count the conversions a fake runner process performed."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __len__(self) -> int:
        return len(self.path.read_text(encoding="utf-8").splitlines()) if self.path.exists() else 0


def activate_staged_hook(workspace: Path, pdf: bytes | None = None) -> None:
    """Emulate the hooked renderer writing its activation token and PDF digest."""
    source = (workspace / ".pyxsd-cli-hook" / "sitecustomize.py").read_text(encoding="utf-8")
    match = re.search(r"activation=\('([^']+)', '([0-9a-f]+)'\)", source)
    assert match is not None
    lines = [match.group(2), sha256(pdf if pdf is not None else b"%PDF-1.7 fake").hexdigest()]
    (workspace / ".pyxsd-cli-hook" / "active").write_text("\n".join(lines) + "\n", encoding="utf-8")


class FakeCli:
    """A fake confined ``run_local`` reading the staged package like WeasyPrint."""

    def __init__(
        self,
        *,
        stderr: bytes = b"",
        output: bytes | None = FAKE_PDF,
        error=None,
        skip_hook: bool = False,
    ):
        self.stderr = stderr
        self.output = output
        self.error = error
        self.skip_hook = skip_hook
        self.calls: list[dict] = []
        self.reads: list[tuple[str, bytes]] = []

    def __call__(self, spec, *, input, limits):
        workspace = spec.workspace
        files = {
            str(path.relative_to(workspace)): path.read_bytes()
            for path in sorted(workspace.rglob("*"))
            if path.is_file()
        }
        self.calls.append({"spec": spec, "input": input, "limits": limits, "files": files})
        if self.error is not None:
            raise self.error
        if "--version" in spec.argv:
            return ProcessResult(0, b"WeasyPrint version 0-fake\n", b"")
        if not self.skip_hook:
            activate_staged_hook(workspace, self.output)
        argv = spec.argv
        base_url = argv[argv.index("--base-url") + 1]
        source, output_path = Path(argv[-2]), Path(argv[-1])
        self.reads.append((base_url, source.read_bytes()))
        failed = []
        for url in (
            urljoin(base_url, ARTICLE_STYLESHEET),
            urljoin(urljoin(base_url, ARTICLE_STYLESHEET), CSS_FIGURE),
        ):
            staged = Path(url2pathname(urlsplit(url).path))
            # Like the CLI: a missing staged asset is logged, and the run
            # still exits zero with an unstyled document.
            if staged.is_file():
                self.reads.append((url, staged.read_bytes()))
            else:
                failed.append(f"ERROR: Failed to load resource at {url}\n".encode())
        if self.output is not None:
            output_path.write_bytes(self.output)
        return ProcessResult(0, b"", self.stderr + b"".join(failed))


def install_fake_cli(monkeypatch, tmp_path: Path, **options) -> tuple[FakeCli, Path]:
    fake = FakeCli(**options)
    monkeypatch.setattr(cli_adapter, "run_local", fake)
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: "/usr/bin/sandbox-exec")
    cli = tmp_path / "tools" / "weasyprint"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)
    return fake, cli


TRANSPORTS = ["in-process", "runner", "cli"]


def build_transport(name: str, monkeypatch, tmp_path: Path, *, budgets=None, mode="ok", **cli):
    """Prepare one transport over doubles; return its transform and run log."""
    context = {"budgets": budgets or {}}
    if name == "in-process":
        install_fake_renderer(monkeypatch)
        transform = weasy_adapter.WeasyPrintProvider().transform(
            provider_record(), resources={}, context=ProviderExecutionContext(**context)
        )
        return transform, FakeHTML.instances
    if name == "runner":
        root = write_fake_runner_root(tmp_path, mode=mode)
        monkeypatch.setattr(weasy_adapter, "_runner_package_root", lambda: root)
        transform = weasy_adapter.WeasyPrintProvider().transform(
            provider_record(),
            resources={},
            context=ProviderExecutionContext(
                transport="runner", paths={"runner-python": sys.executable}, **context
            ),
        )
        return transform, RunLog(tmp_path / "runner.log")
    fake, cli_path = install_fake_cli(monkeypatch, tmp_path, **cli)
    transform = weasy_adapter.WeasyPrintProvider().transform(
        provider_record(),
        resources={},
        context=ProviderExecutionContext(
            transport="cli", paths={"weasyprint-cli": str(cli_path)}, **context
        ),
    )
    return transform, fake.calls


def article_responses(origin: str = "https://pyxsd.invalid") -> list[tuple[str, dict]]:
    """The stylesheet and figure responses the renderer must receive."""
    stylesheet = {
        "string": ARTICLE_CSS,
        "mime_type": "text/css",
        "redirected_url": f"{origin}/styles/site.css",
    }
    figure = {
        "string": ARTICLE_SVG,
        "mime_type": "image/svg+xml",
        "redirected_url": f"{origin}/assets/images/figure.svg",
    }
    return [
        (f"{origin}/styles/site.css", stylesheet),
        (f"{origin}/assets/images/figure.svg", figure),
        (f"{origin}/assets/images/figure.svg", figure),
    ]


# ---------------------------------------------------------------------------
# In process: the renderer consumes the inspected package
# ---------------------------------------------------------------------------


def test_in_process_consumes_the_inspected_package(monkeypatch):
    package = article_package()
    inspection = inspect_xhtml_package(package)
    seen = []
    real = weasy_adapter.inspect_xhtml_package
    monkeypatch.setattr(
        weasy_adapter,
        "inspect_xhtml_package",
        lambda document: (seen.append(document), real(document))[1],
    )
    decoy = ResourceBag(
        (
            PipelineResource.from_bytes(
                "invoice.xhtml",
                b"<html/>",
                media_type="application/xhtml+xml",
                origin=SourceRef("x"),
            ),
        )
    )
    install_fake_renderer(monkeypatch)
    transform = weasy_adapter.WeasyPrintProvider().transform(
        provider_record(),
        resources={},
        # The context carries another bag and base; only the document's own
        # inspected package reaches the renderer.
        context=ProviderExecutionContext(
            resource_bag=decoy, base_uri="https://pyxsd.invalid/invoice.xhtml"
        ),
    )
    result = run(transform, package)
    assert seen == [package]
    (html,) = FakeHTML.instances
    assert html.string == inspection.primary_bytes
    assert html.string == package.resources.get(ARTICLE_MEMBER).read_bytes()
    assert html.string.startswith(b"\xef\xbb\xbf<!DOCTYPE html>")
    assert html.base_url == ARTICLE_BASE_URI
    assert html.fetched == article_responses()
    # The renderer's generator marker is gone in flight; the document's own
    # metadata stays.
    assert html.info == {"Title": ARTICLE_TITLE, "Subject": "Notes on reading the sky"}
    assert result.format == PDF_FORMAT
    assert pdf_of(result) == FAKE_PDF
    assert result.provenance.action_id == "publish"
    assert result.provenance.parents == (package.provenance,)


def test_in_process_keeps_an_explicit_logical_base(monkeypatch):
    base = "https://articles.test/articles/guide/index.xhtml"
    transform, _runs = build_transport("in-process", monkeypatch, Path("."))
    run(transform, article_package(base_uri=base))
    (html,) = FakeHTML.instances
    assert html.base_url == base
    assert html.fetched == article_responses("https://articles.test")


# ---------------------------------------------------------------------------
# Prepared runner: the request carries the inspected package
# ---------------------------------------------------------------------------


def recorded_runner_request(monkeypatch, tmp_path: Path, package) -> dict:
    """Run the adapter over a fake runner process and return its request."""
    transform, _runs = build_transport("runner", monkeypatch, tmp_path)
    run(transform, package)
    return json.loads((tmp_path / "request.json").read_text(encoding="utf-8"))


def test_runner_request_carries_the_inspected_package(monkeypatch, tmp_path):
    package = article_package()
    inspection = inspect_xhtml_package(package)
    transform, runs = build_transport("runner", monkeypatch, tmp_path)
    result = run(transform, package)
    assert pdf_of(result) == b"%PDF-1.7 fake runner"
    assert result.format == PDF_FORMAT
    assert result.provenance.action_id == "publish"
    assert len(runs) == 1
    request = json.loads((tmp_path / "request.json").read_text(encoding="utf-8"))
    assert set(request) == {"protocol", "capability", "input"}
    assert request["protocol"] == 1
    assert request["capability"] == WEASY_CAPABILITY
    payload = request["input"]
    assert set(payload) == {"document_uri", "base_uri", "xhtml", "sha256", "resources"}
    assert payload["document_uri"] == ARTICLE_MEMBER
    assert payload["base_uri"] == ARTICLE_BASE_URI
    assert base64.b64decode(payload["xhtml"]) == inspection.primary_bytes
    assert payload["sha256"] == sha256(inspection.primary_bytes).hexdigest()
    assert payload["resources"] == [
        {
            "uri": member.uri,
            "media_type": member.media_type,
            "data": base64.b64encode(member.read_bytes()).decode("ascii"),
        }
        for member in package.resources.resources
    ]
    assert [item["uri"] for item in payload["resources"]] == [
        ARTICLE_MEMBER,
        "styles/site.css",
        "assets/images/figure.svg",
    ]
    assert [item["media_type"] for item in payload["resources"]] == [
        "application/xhtml+xml",
        "text/css",
        "image/svg+xml",
    ]


def test_runner_request_keeps_an_explicit_logical_base(monkeypatch, tmp_path):
    base = "https://articles.test/articles/guide/index.xhtml"
    request = recorded_runner_request(monkeypatch, tmp_path, article_package(base_uri=base))
    assert request["input"]["base_uri"] == base
    assert request["input"]["document_uri"] == ARTICLE_MEMBER


def test_runner_module_reconstructs_the_nested_package(monkeypatch, tmp_path):
    package = article_package()
    request = recorded_runner_request(monkeypatch, tmp_path, package)
    install_fake_renderer(monkeypatch)
    monkeypatch.setattr(weasy_runner, "_load_renderer", lambda: (FakeHTML, None))
    assert weasy_runner.render(request) == FAKE_PDF
    (html,) = FakeHTML.instances
    assert html.string == primary_bytes(package)
    assert html.base_url == ARTICLE_BASE_URI
    assert html.fetched == article_responses()
    # The runner removes the renderer's generator marker in flight too.
    assert html.info == {"Title": ARTICLE_TITLE, "Subject": "Notes on reading the sky"}


def test_runner_module_accepts_a_canonical_file_base(monkeypatch):
    package = article_package(base_uri="file:///articles/guide/index.xhtml")
    request = runner_request_for(package)
    install_fake_renderer(monkeypatch)
    monkeypatch.setattr(weasy_runner, "_load_renderer", lambda: (FakeHTML, None))
    assert weasy_runner.render(request) == FAKE_PDF
    (html,) = FakeHTML.instances
    assert html.base_url == "file:///articles/guide/index.xhtml"
    assert [url for url, _response in html.fetched] == [
        "file:///styles/site.css",
        "file:///assets/images/figure.svg",
        "file:///assets/images/figure.svg",
    ]


def test_runner_module_reconstructs_an_explicit_base(monkeypatch, tmp_path):
    base = "https://articles.test/articles/guide/index.xhtml"
    request = recorded_runner_request(monkeypatch, tmp_path, article_package(base_uri=base))
    install_fake_renderer(monkeypatch)
    monkeypatch.setattr(weasy_runner, "_load_renderer", lambda: (FakeHTML, None))
    assert weasy_runner.render(request) == FAKE_PDF
    (html,) = FakeHTML.instances
    assert html.base_url == base
    assert html.fetched == article_responses("https://articles.test")


def runner_request_for(package: PipelineDocument) -> dict:
    """The version-1 request describing *package*, built without the adapter."""
    inspection = inspect_xhtml_package(package)
    return {
        "protocol": 1,
        "capability": WEASY_CAPABILITY,
        "input": {
            "document_uri": inspection.member_path,
            "base_uri": inspection.base_uri,
            "xhtml": base64.b64encode(inspection.primary_bytes).decode("ascii"),
            "sha256": sha256(inspection.primary_bytes).hexdigest(),
            "resources": [
                {
                    "uri": member.uri,
                    "media_type": member.media_type,
                    "data": base64.b64encode(member.read_bytes()).decode("ascii"),
                }
                for member in inspection.resources.resources
            ],
        },
    }


def _drop(key):
    return lambda payload: payload.pop(key)


def _set(key, value):
    return lambda payload: payload.__setitem__(key, value)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


RUNNER_MUTATIONS = {
    "no-document-uri": _drop("document_uri"),
    "blank-document-uri": _set("document_uri", ""),
    "numeric-document-uri": _set("document_uri", 7),
    "unknown-document-uri": _set("document_uri", "other.xhtml"),
    "unsafe-document-uri": _set("document_uri", "../index.xhtml"),
    "no-base-uri": _drop("base_uri"),
    "blank-base-uri": _set("base_uri", ""),
    "numeric-base-uri": _set("base_uri", 7),
    "relative-base-uri": _set("base_uri", ARTICLE_MEMBER),
    "base-uri-for-another-member": _set("base_uri", "https://pyxsd.invalid/other.xhtml"),
    "base-uri-with-query": _set("base_uri", f"{ARTICLE_BASE_URI}?x=1"),
    "base-uri-with-fragment": _set("base_uri", f"{ARTICLE_BASE_URI}#top"),
    "base-uri-with-credentials": _set(
        "base_uri", "https://user@pyxsd.invalid/articles/guide/index.xhtml"
    ),
    "base-uri-with-space": _set("base_uri", "https://pyxsd.invalid/articles/guide/index .xhtml"),
    "base-uri-with-bad-port": _set(
        "base_uri", "https://pyxsd.invalid:bad/articles/guide/index.xhtml"
    ),
    "base-uri-with-broken-ipv6": _set("base_uri", "https://[broken/articles/guide/index.xhtml"),
    "file-base-uri-with-host": _set("base_uri", "file://host/articles/guide/index.xhtml"),
    "http-base-uri-without-host": _set("base_uri", "https:///articles/guide/index.xhtml"),
    "base-uri-noncanonical-path": _set(
        "base_uri", "https://pyxsd.invalid/articles/guide/%69ndex.xhtml"
    ),
    "base-uri-invalid-encoding": _set("base_uri", "https://pyxsd.invalid/%ff.xhtml"),
    "base-uri-unsupported-scheme": _set(
        "base_uri", "ftp://pyxsd.invalid/articles/guide/index.xhtml"
    ),
    "base-uri-without-path": _set("base_uri", "https://pyxsd.invalid"),
    "base-uri-with-dot-segment": _set(
        "base_uri", "https://pyxsd.invalid/articles/guide/./index.xhtml"
    ),
    "no-sha256": _drop("sha256"),
    "blank-sha256": _set("sha256", ""),
    "wrong-sha256": _set("sha256", "0" * 64),
    "edited-primary-bytes": lambda payload: payload.__setitem__(
        "xhtml", _b64(base64.b64decode(payload["xhtml"]) + b" ")
    ),
    "primary-member-absent": lambda payload: payload["resources"].pop(0),
    "primary-member-differs": lambda payload: payload["resources"][0].update(
        {"data": _b64(b"<html xmlns='http://www.w3.org/1999/xhtml'/>")}
    ),
    "duplicate-figure": lambda payload: payload["resources"].append(payload["resources"][-1]),
    "escaping-figure": lambda payload: payload["resources"][-1].update({"uri": "../../etc/passwd"}),
}


@pytest.mark.parametrize("name", sorted(RUNNER_MUTATIONS))
def test_runner_module_rejects_malformed_requests(monkeypatch, name):
    install_fake_renderer(monkeypatch)
    monkeypatch.setattr(weasy_runner, "_load_renderer", lambda: (FakeHTML, None))
    request = runner_request_for(article_package())
    RUNNER_MUTATIONS[name](request["input"])
    with pytest.raises(weasy_runner.ProtocolError) as caught:
        weasy_runner.render(request)
    assert str(caught.value) == "invalid-request"
    assert FakeHTML.instances == []


# ---------------------------------------------------------------------------
# Confined CLI: the primary is staged at its nested member
# ---------------------------------------------------------------------------


def cli_arguments(spec) -> tuple[Path, str, Path, Path]:
    """Return ``(workspace, base-url, input, output)`` of one confined run."""
    argv = spec.argv
    wrapper = next(
        index for index, item in enumerate(argv) if item.endswith(".pyxsd-weasyprint-cli")
    )
    assert argv[wrapper + 1] == "--base-url"
    return spec.workspace, argv[wrapper + 2], Path(argv[wrapper + 3]), Path(argv[wrapper + 4])


def test_cli_stages_nested_primary_without_changing_base(monkeypatch, tmp_path):
    package = article_package()
    outside = tmp_path / "outside"
    outside.mkdir()
    fake, cli = install_fake_cli(monkeypatch, tmp_path)
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=str(cli), profile_file=None, path_env=None, denied_roots=(str(outside),)
    )
    result = run(transform, package)
    assert pdf_of(result) == FAKE_PDF
    assert result.format == PDF_FORMAT
    assert result.provenance.action_id == "publish"
    (call,) = fake.calls
    spec = call["spec"]
    workspace, base_url, source, output = cli_arguments(spec)
    staged = workspace / "articles" / "guide" / "index.xhtml"
    # The primary is staged once, at its nested member path. There is no
    # root-level input document and stdin carries nothing.
    assert workspace == workspace.resolve()
    assert call["input"] == b""
    assert set(call["files"]) == {
        ".pyxsd-weasyprint-cli",
        ".pyxsd-cli-hook/_cli_hook.py",
        ".pyxsd-cli-hook/sitecustomize.py",
        "articles/guide/index.xhtml",
        "styles/site.css",
        "assets/images/figure.svg",
    }
    assert call["files"]["articles/guide/index.xhtml"] == primary_bytes(package)
    assert call["files"]["styles/site.css"] == ARTICLE_CSS
    assert call["files"]["assets/images/figure.svg"] == ARTICLE_SVG
    # The invocation names that staged file and its own URL as the base, so
    # the document's relative references keep their meaning. The base is not
    # the workspace root, which would move every reference two levels up.
    assert source == staged
    assert output == workspace / "output.pdf"
    assert base_url == staged.as_uri()
    assert base_url not in {f"{workspace}/", workspace.as_uri() + "/"}
    assert urljoin(base_url, ARTICLE_STYLESHEET) == (workspace / "styles" / "site.css").as_uri()
    assert (
        urljoin(base_url, ARTICLE_FIGURE)
        == (workspace / "assets" / "images" / "figure.svg").as_uri()
    )
    # The nested primary never widens the sandbox: the workspace stays the
    # only writable root, the supplied denied root is the only denial, and
    # the network stays closed.
    profile = spec.argv[1]
    assert profile.count("file-write") == 1
    assert f'(allow file-write* (subpath "{workspace}"))' in profile
    assert profile.count("deny file-read") == 1
    assert f'(deny file-read* (subpath "{outside.resolve()}"))' in profile
    assert "(deny network*)" in profile
    assert spec.enforcement == "sandbox-exec"
    assert spec.argv[2] == "--"
    assert dict(spec.environment)["TMPDIR"] == str(workspace / "tmp")
    assert dict(spec.environment)["PYTHONPATH"] == str(workspace / ".pyxsd-cli-hook")
    sitecustomize = call["files"][".pyxsd-cli-hook/sitecustomize.py"].decode("utf-8")
    assert f"workspace={str(workspace)!r}" in sitecustomize
    assert f"base_uri={ARTICLE_BASE_URI!r}" in sitecustomize
    assert (
        "members={'articles/guide/index.xhtml': 'application/xhtml+xml', "
        "'styles/site.css': 'text/css', 'assets/images/figure.svg': 'image/svg+xml'}"
        in sitecustomize
    )
    assert call["files"][".pyxsd-cli-hook/_cli_hook.py"] == (
        Path(cli_adapter.__file__).with_name("_cli_hook.py").read_bytes()
    )
    # The CLI reads the staged primary, then the stylesheet and the figure it
    # refers to, all from inside the staged root.
    assert fake.reads == [
        (staged.as_uri(), primary_bytes(package)),
        ((workspace / "styles" / "site.css").as_uri(), ARTICLE_CSS),
        ((workspace / "assets" / "images" / "figure.svg").as_uri(), ARTICLE_SVG),
    ]


def test_cli_fails_closed_when_an_isolated_wrapper_skips_the_hook(monkeypatch, tmp_path):
    # A wrapper that executes an isolated Python ignores PYTHONPATH and never
    # imports sitecustomize. Even though the CLI exits 0 and writes a branded
    # PDF, the transport requires hook activation proof and refuses it.
    script = tmp_path / "isolated_cli.py"
    script.write_text(
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[-1]).write_bytes(b'%PDF-1.7\\n/Producer (WeasyPrint 0)\\n')\n",
        encoding="utf-8",
    )
    cli = tmp_path / "isolated-weasyprint"
    cli.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{script}" "$@"\n', encoding="utf-8")
    cli.chmod(0o755)
    observed: list[tuple[int, bytes]] = []

    def run_isolated(spec, *, input, limits):
        wrapper = next(item for item in spec.argv if item.endswith(".pyxsd-weasyprint-cli"))
        index = spec.argv.index(wrapper)
        completed = subprocess.run(
            [wrapper, *spec.argv[index + 1 :]],
            cwd=spec.workspace,
            env=dict(spec.environment),
            input=b"",
            capture_output=True,
            check=False,
            timeout=60,
        )
        output = Path(spec.argv[-1])
        observed.append((completed.returncode, output.read_bytes() if output.exists() else b""))
        return ProcessResult(completed.returncode, completed.stdout, completed.stderr)

    monkeypatch.setattr(cli_adapter, "run_local", run_isolated)
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: "/usr/bin/sandbox-exec")
    transform = weasy_adapter.WeasyPrintCliTransform(cli=str(cli), profile_file=None, path_env=None)
    with pytest.raises(
        AdapterExecutionError, match="without activating the package hook"
    ) as caught:
        run(transform, article_package())
    assert caught.value.reason == "conversion"
    assert "isolated Python" in str(caught.value)
    assert observed == [(0, b"%PDF-1.7\n/Producer (WeasyPrint 0)\n")]


def test_cli_fails_closed_when_a_hooked_preview_precedes_an_unpatched_child(monkeypatch, tmp_path):
    # The first child inherits the hook and renders an in-memory preview, so
    # the activation marker records that preview's digest. An isolated second
    # child then writes a different output.pdf. The token is present, but the
    # returned PDF's digest is not, so the transport must refuse it.
    fake_root = tmp_path / "fake-renderer"
    package_dir = fake_root / "weasyprint"
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text(
        "from types import SimpleNamespace\n"
        "from . import urls\n\n\n"
        "class HTML:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n\n"
        "    def write_pdf(self, target=None, zoom=1, finisher=None, *args, **kwargs):\n"
        "        pdf = b'%PDF-1.7 hooked preview'\n"
        "        if finisher is not None:\n"
        "            finisher(None, SimpleNamespace(info={}))\n"
        "        return pdf\n",
        encoding="utf-8",
    )
    (package_dir / "urls.py").write_text(
        "class URLFetcherResponse:\n"
        "    def __init__(self, url, body, headers):\n"
        "        self.url = url\n"
        "        self.body = body\n"
        "        self.headers = headers\n\n\n"
        "class URLFetcher:\n"
        "    def fetch(self, url, headers=None):\n"
        "        raise OSError(url)\n",
        encoding="utf-8",
    )
    wrapper_py = tmp_path / "preview_wrapper.py"
    wrapper_py.write_text(
        "import pathlib, subprocess, sys\n"
        "import weasyprint\n"
        "preview = weasyprint.HTML(string='<html><body>preview</body></html>').write_pdf()\n"
        "assert preview.startswith(b'%PDF')\n"
        "output = pathlib.Path(sys.argv[-1])\n"
        "child = pathlib.Path(__file__).with_name('unpatched_child.py')\n"
        "subprocess.run([sys.executable, '-I', str(child), str(output)], check=True)\n",
        encoding="utf-8",
    )
    (tmp_path / "unpatched_child.py").write_text(
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[-1]).write_bytes("
        "b'%PDF-1.7\\n/Producer (unpatched child)\\n')\n",
        encoding="utf-8",
    )
    cli = tmp_path / "preview-weasyprint"
    cli.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{wrapper_py}" "$@"\n', encoding="utf-8")
    cli.chmod(0o755)
    observed: list[tuple[int, bytes]] = []

    def run_preview_then_child(spec, *, input, limits):
        wrapper = next(item for item in spec.argv if item.endswith(".pyxsd-weasyprint-cli"))
        index = spec.argv.index(wrapper)
        environment = dict(spec.environment)
        environment["PYTHONPATH"] = os.pathsep.join([environment["PYTHONPATH"], str(fake_root)])
        completed = subprocess.run(
            [wrapper, *spec.argv[index + 1 :]],
            cwd=spec.workspace,
            env=environment,
            input=b"",
            capture_output=True,
            check=False,
            timeout=60,
        )
        output = Path(spec.argv[-1])
        observed.append((completed.returncode, output.read_bytes() if output.exists() else b""))
        return ProcessResult(completed.returncode, completed.stdout, completed.stderr)

    monkeypatch.setattr(cli_adapter, "run_local", run_preview_then_child)
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: "/usr/bin/sandbox-exec")
    transform = weasy_adapter.WeasyPrintCliTransform(cli=str(cli), profile_file=None, path_env=None)
    with pytest.raises(AdapterExecutionError, match="not produced through the activated") as caught:
        run(transform, article_package())
    assert caught.value.reason == "conversion"
    assert observed == [(0, b"%PDF-1.7\n/Producer (unpatched child)\n")]


def test_provider_prepared_cli_consumes_the_staged_package(monkeypatch, tmp_path):
    package = article_package()
    transform, calls = build_transport("cli", monkeypatch, tmp_path)
    assert pdf_of(run(transform, package)) == FAKE_PDF
    (call,) = calls
    workspace, base_url, source, _output = cli_arguments(call["spec"])
    assert source == workspace / "articles" / "guide" / "index.xhtml"
    assert base_url == source.as_uri()
    assert call["files"]["articles/guide/index.xhtml"] == primary_bytes(package)


@pytest.mark.parametrize(
    "member",
    [
        "../escape.xhtml",
        "/abs.xhtml",
        "a/../b.xhtml",
        "a//b.xhtml",
        "output.pdf",
        ".pyxsd-weasyprint-cli",
        "OUTPUT.PDF",
        ".PyXSD-WeasyPrint-CLI",
        ".PyXSD-CLI-Hook/asset.xhtml",
        "\uff2futput.pdf",
        "",
        7,
    ],
    ids=[
        "parent",
        "absolute",
        "dot",
        "empty-segment",
        "output",
        "wrapper",
        "output-case",
        "wrapper-case",
        "hook-case",
        "output-compatibility",
        "blank",
        "numeric",
    ],
)
def test_cli_rejects_an_unsafe_primary_member_before_run(monkeypatch, tmp_path, member):
    fake, cli = install_fake_cli(monkeypatch, tmp_path)
    with pytest.raises(AdapterExecutionError, match="unsafe") as caught:
        cli_adapter.run_cli_conversion(
            cli=str(cli),
            profile_file=None,
            denied_roots=(),
            path_env=None,
            base_uri=ARTICLE_BASE_URI,
            document_uri=member,
            document_media_type="application/xhtml+xml",
            xhtml=b"<html/>",
            resources=[],
            budgets={},
        )
    assert caught.value.reason == "conversion"
    assert caught.value.adapter_id == "pyxsd-catalog-weasyprint"
    assert fake.calls == []


def test_cli_fails_closed_when_the_primary_collides_with_a_resource(monkeypatch, tmp_path):
    fake, cli = install_fake_cli(monkeypatch, tmp_path)
    resource = SimpleNamespace(uri=f"{ARTICLE_MEMBER}/figure.svg", read_bytes=lambda: ARTICLE_SVG)
    with pytest.raises(AdapterExecutionError, match="could not be prepared"):
        cli_adapter.run_cli_conversion(
            cli=str(cli),
            profile_file=None,
            denied_roots=(),
            path_env=None,
            base_uri=ARTICLE_BASE_URI,
            document_uri=ARTICLE_MEMBER,
            document_media_type="application/xhtml+xml",
            xhtml=b"<html/>",
            resources=[resource],
            budgets={},
        )
    assert fake.calls == []


# ---------------------------------------------------------------------------
# One inspected package: failures are shared by every transport
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_each_transport_inspects_the_package_once(monkeypatch, tmp_path, transport):
    package = article_package()
    seen = []
    real = weasy_adapter.inspect_xhtml_package
    monkeypatch.setattr(
        weasy_adapter,
        "inspect_xhtml_package",
        lambda document: (seen.append(document), real(document))[1],
    )
    transform, runs = build_transport(transport, monkeypatch, tmp_path)
    run(transform, package)
    assert seen == [package]
    assert len(runs) == 1


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_each_transport_rejects_a_stale_tree_before_running(monkeypatch, tmp_path, transport):
    package = article_package()
    # replace_xdm() keeps the bag, so the retained bytes no longer match.
    stale = package.replace_xdm(
        (xdm_tree(ARTICLE_XHTML.replace(b"thin layers", b"wide layers")),),
        action_id="edit",
    )
    assert stale.resources is package.resources
    transform, runs = build_transport(transport, monkeypatch, tmp_path)
    with pytest.raises(AdapterExecutionError) as caught:
        run(transform, stale)
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == "pyxsd-catalog-weasyprint"
    assert "primary bytes disagree with the retained tree; recompose" in str(caught.value)
    assert isinstance(caught.value.__cause__, XhtmlPackageError)
    assert len(runs) == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_each_transport_rejects_a_document_base_before_running(monkeypatch, tmp_path, transport):
    package = article_package()
    # Simulate a package assembled outside compose_xhtml with matching bytes and tree.
    tree = xdm_tree(
        primary_bytes(package).replace(
            b"</head>", b'<base href="https://outside.example/"/></head>'
        )
    )
    markup = encode_xdm(
        (tree,),
        SerializationParameters(
            method="xhtml",
            html_version="5.0",
            omit_xml_declaration=True,
            encoding="UTF-8",
            byte_order_mark=True,
            include_content_type=False,
        ),
    )
    primary = PipelineResource.from_bytes(
        ARTICLE_MEMBER, markup, media_type="application/xhtml+xml", origin=package.provenance.source
    )
    package = PipelineDocument(
        (tree,),
        package.format,
        provenance=package.provenance,
        resources=package.resources.replace(primary),
    )
    transform, runs = build_transport(transport, monkeypatch, tmp_path)
    monkeypatch.setattr(
        weasy_adapter.PolicyUrlFetcher,
        "fetch",
        lambda _fetcher, url: pytest.fail(f"unexpected fetch: {url}"),
    )
    with pytest.raises(AdapterExecutionError, match="logical base") as caught:
        run(transform, package)
    assert isinstance(caught.value.__cause__, XhtmlPackageError)
    assert len(runs) == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_each_transport_rejects_a_missing_package_asset_before_running(
    monkeypatch, tmp_path, transport
):
    # The document and its stylesheet both name a figure the bag lacks.
    package = article_package(svg=None)
    transform, runs = build_transport(transport, monkeypatch, tmp_path)
    with pytest.raises(AdapterExecutionError) as caught:
        run(transform, package)
    assert caught.value.reason == "shape"
    assert "missing package reference '../../assets/images/figure.svg'" in str(caught.value)
    assert isinstance(caught.value.__cause__, XhtmlPackageError)
    assert len(runs) == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("bare", ["xhtml", "root", "no-bag"])
def test_each_transport_requires_a_composed_package(monkeypatch, tmp_path, transport, bare):
    if bare == "xhtml":
        document = xhtml_source(ARTICLE_XHTML)
        message = "no resource bag; recompose the XHTML package"
    elif bare == "root":
        document = xhtml_source(b"<root/>")
        message = "supply a strict XHTML tree with one html root"
    else:
        # A retained tree with the primary bytes removed from its bag.
        document = article_package()
        others = tuple(
            member for member in document.resources.resources if member.uri != ARTICLE_MEMBER
        )
        document = PipelineDocument(
            document.xdm,
            document.format,
            provenance=document.provenance,
            resources=ResourceBag(others),
        )
        message = "cannot locate the primary member; recompose the XHTML package"
    transform, runs = build_transport(transport, monkeypatch, tmp_path)
    with pytest.raises(AdapterExecutionError) as caught:
        run(transform, document)
    assert caught.value.reason == "shape"
    assert message in str(caught.value)
    assert len(runs) == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_each_transport_rejects_an_over_budget_input(monkeypatch, tmp_path, transport):
    package = article_package()
    transform, runs = build_transport(
        transport,
        monkeypatch,
        tmp_path,
        budgets={"max_input_bytes": len(primary_bytes(package)) - 1},
    )
    # The renderer transport reports every render failure as an adapter
    # error; the process transports surface the budget itself.
    expected = AdapterExecutionError if transport == "in-process" else ResourceLimitError
    with pytest.raises(expected, match="max_input_bytes") as caught:
        run(transform, package)
    limit = caught.value.__cause__ if transport == "in-process" else caught.value
    assert isinstance(limit, ResourceLimitError)
    assert len(runs) == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_each_transport_rejects_a_bad_pdf(monkeypatch, tmp_path, transport):
    package = article_package()
    if transport == "in-process":
        transform, runs = build_transport("in-process", monkeypatch, tmp_path)
        FakeHTML.pdf = b"not-a-pdf"
        message = "PDF bytes"
    elif transport == "runner":
        transform, runs = build_transport("runner", monkeypatch, tmp_path, mode="bad-pdf")
        message = "base64"
    else:
        transform, runs = build_transport("cli", monkeypatch, tmp_path, output=b"not-a-pdf")
        message = "%PDF"
    with pytest.raises(AdapterExecutionError, match=message):
        run(transform, package)
    assert len(runs) == 1


@pytest.mark.parametrize(("mode", "message"), [("non-pdf", "%PDF"), ("empty-pdf", "no pdf output")])
def test_prepared_runner_rejects_an_invalid_pdf_payload(monkeypatch, tmp_path, mode, message):
    transform, runs = build_transport("runner", monkeypatch, tmp_path, mode=mode)
    with pytest.raises(AdapterExecutionError, match=message) as caught:
        run(transform, article_package())
    assert caught.value.reason == "conversion"
    assert len(runs) == 1


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_no_transport_falls_back_after_a_conversion_failure(monkeypatch, tmp_path, transport):
    package = article_package()
    # Each transport has one entry point that starts it. The two the failing
    # transport does not own are replaced by spies that fail the test.
    entry_points = {
        "in-process": (weasy_adapter, "_load_renderer"),
        "runner": (weasy_adapter, "_convert_with_runner"),
        "cli": (cli_adapter, "run_cli_conversion"),
    }
    foreign = []
    for name, (module, attribute) in entry_points.items():
        if name == transport:
            continue

        def forbidden(*args, _name=name, **kwargs):
            foreign.append(_name)
            raise AssertionError(f"{_name} transport was invoked after a conversion failure")

        monkeypatch.setattr(module, attribute, forbidden)
    options = {
        "in-process": {},
        "runner": {"mode": "error-conversion"},
        "cli": {"error": LocalProcessError("cli boom")},
    }
    transform, runs = build_transport(transport, monkeypatch, tmp_path, **options[transport])
    if transport == "in-process":
        FakeHTML.error = RuntimeError("layout exploded")
        message = "render"
    elif transport == "runner":
        message = "conversion-failed"
    else:
        message = "cli boom"
    with pytest.raises(AdapterExecutionError, match=message):
        run(transform, package)
    assert len(runs) == 1
    assert foreign == []


# ---------------------------------------------------------------------------
# PDF metadata hygiene and fetcher origin parity
# ---------------------------------------------------------------------------


def test_strip_generator_marker_removes_only_the_producer():
    from pyxsd_catalog.adapters._pdf import strip_generator_marker

    info = {"Producer": "WeasyPrint 70.0", "Title": "Title", "Subject": "Subject"}
    strip_generator_marker(object(), SimpleNamespace(info=info))
    assert info == {"Title": "Title", "Subject": "Subject"}
    # A PDF object without an info dictionary is left alone.
    strip_generator_marker(object(), SimpleNamespace())


def test_fetcher_matches_query_and_default_port_origins(monkeypatch):
    package = article_package()
    fetcher = weasy_adapter.PolicyUrlFetcher(
        resource_bag=package.resources, base_uri=ARTICLE_BASE_URI
    )
    # A query names the same member, as package inspection resolves it.
    assert fetcher.fetch("https://pyxsd.invalid/styles/site.css")["string"] == ARTICLE_CSS
    assert fetcher.fetch("https://pyxsd.invalid/styles/site.css?v=2")["string"] == ARTICLE_CSS
    # An explicit default port is the same origin as the omitted default.
    assert fetcher.fetch("https://pyxsd.invalid:443/styles/site.css")["string"] == ARTICLE_CSS
    explicit = weasy_adapter.PolicyUrlFetcher(
        resource_bag=package.resources,
        base_uri="https://pyxsd.invalid:443/articles/guide/index.xhtml",
    )
    assert explicit.fetch("https://pyxsd.invalid/assets/images/figure.svg")["string"] == ARTICLE_SVG
    # Another port or a malformed authority never matches the package origin.
    for url in (
        "https://pyxsd.invalid:8443/styles/site.css",
        "https://pyxsd.invalid:bad/styles/site.css",
    ):
        with pytest.raises(ResourcePolicyError, match="denied"):
            fetcher.fetch(url)


# ---------------------------------------------------------------------------
# Confined CLI runtime hook: packaged member URLs and generator marker
# ---------------------------------------------------------------------------


def staged_hook(monkeypatch, tmp_path, *, base_uri=ARTICLE_BASE_URI, members=None, name="ws"):
    from pyxsd_catalog.adapters import _cli_hook

    workspace = (tmp_path / name).resolve()
    workspace.mkdir()
    if members is None:
        members = dict.fromkeys((ARTICLE_MEMBER, "styles/site.css", "assets/images/figure.svg"))
    for member in members:
        target = workspace.joinpath(*member.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"member:" + member.encode())
    _cli_hook.configure(workspace=str(workspace), base_uri=base_uri, members=members)
    return _cli_hook, workspace


def test_cli_hook_resolves_packaged_member_urls(monkeypatch, tmp_path):
    hook, workspace = staged_hook(monkeypatch, tmp_path)
    # Absolute logical-origin URLs, with or without an explicit default port
    # or a query, name the same staged members.
    for url in (
        "https://pyxsd.invalid/styles/site.css",
        "https://pyxsd.invalid:443/styles/site.css",
        "https://pyxsd.invalid/styles/site.css?v=2",
        "https://pyxsd.invalid/STYLES/SITE.css",
        "https://pyxsd.invalid/styles/%EF%BD%93ite.css",
    ):
        assert hook.resolve(url) == workspace / "styles/site.css"
    # An explicit default port in the logical base matches the omitted one.
    hook.configure(
        workspace=str(workspace),
        base_uri="https://pyxsd.invalid:443/" + ARTICLE_MEMBER,
        members=dict.fromkeys((ARTICLE_MEMBER, "styles/site.css")),
    )
    assert hook.resolve("https://pyxsd.invalid/styles/site.css") == workspace / "styles/site.css"
    hook.configure(
        workspace=str(workspace),
        base_uri="file:///" + ARTICLE_MEMBER,
        members=dict.fromkeys((ARTICLE_MEMBER, "styles/site.css")),
    )
    assert hook.resolve("file:///" + ARTICLE_MEMBER) == workspace / ARTICLE_MEMBER
    assert hook.resolve("file:///styles/site.css?v=2") == workspace / "styles/site.css"


def test_cli_hook_passes_through_urls_outside_the_package(monkeypatch, tmp_path):
    hook, _workspace = staged_hook(monkeypatch, tmp_path)
    # Inline data and other origins are left to the CLI's default fetcher,
    # which cannot reach the network under confinement.
    assert hook.resolve("data:text/css,p%7B%7D") is None
    assert hook.resolve("https://styles.example/site.css") is None
    assert hook.resolve("https://pyxsd.invalid:8443/styles/site.css") is None
    # A file-based package has no HTTP origin to claim.
    hook.configure(
        workspace=str(tmp_path / "ws"),
        base_uri="file:///" + ARTICLE_MEMBER,
        members=dict.fromkeys((ARTICLE_MEMBER, "styles/site.css")),
    )
    assert hook.resolve("https://pyxsd.invalid/styles/site.css") is None
    # A file-based package has no logical authority, so any file authority is
    # cross-origin and refused rather than mapped to a staged member.
    with pytest.raises(hook.PackageUrlDenied, match="cross-origin"):
        hook.resolve("file://pyxsd.invalid/styles/site.css")


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://pyxsd.invalid/styles/missing.css",
        "https://pyxsd.invalid/styles/%2e%2e/escape.css",
        "https://pyxsd.invalid:bad/styles/site.css",
        "file://pyxsd.invalid:bad/styles/site.css",
    ],
)
def test_cli_hook_refuses_packaged_urls_outside_the_staged_members(monkeypatch, tmp_path, url):
    hook, _workspace = staged_hook(monkeypatch, tmp_path)
    with pytest.raises(hook.PackageUrlDenied, match="refused"):
        hook.resolve(url)


@pytest.mark.parametrize(
    "url",
    [
        "file://other.example/styles/site.css",
        "file://localhost/styles/site.css",
        "file://pyxsd.invalid/styles/site.css",
        "file://pyxsd.invalid:443/styles/site.css",
        "file:///styles/site.css",
    ],
)
def test_cli_hook_refuses_file_urls_under_an_https_base(monkeypatch, tmp_path, url):
    hook, _workspace = staged_hook(monkeypatch, tmp_path)
    with pytest.raises(hook.PackageUrlDenied, match="cross-origin"):
        hook.resolve(url)


def test_cli_hook_refuses_unconfigured_and_non_member_staged_files(monkeypatch, tmp_path):
    from pyxsd_catalog.adapters import _cli_hook

    monkeypatch.setattr(_cli_hook, "_state", None)
    with pytest.raises(_cli_hook.PackageUrlDenied, match="not configured"):
        _cli_hook.resolve("https://pyxsd.invalid/styles/site.css")
    hook, workspace = staged_hook(
        monkeypatch, tmp_path, name="other", base_uri="file:///" + ARTICLE_MEMBER
    )
    (workspace / "output.pdf").write_bytes(b"%PDF")
    with pytest.raises(hook.PackageUrlDenied, match="refused"):
        hook.resolve((workspace / "output.pdf").as_uri())
    with pytest.raises(hook.PackageUrlDenied, match="refused"):
        hook.resolve("file:///articles/guide/../../output.pdf")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/assets/images/figure.svg", "assets/images/figure.svg"),
        ("/./a//b/./c", "a/b/c"),
        ("/a/b/../c", "a/c"),
        ("/../escape.css", None),
        ("/%2Fslash.css", None),
        ("/%5cbackslash.css", None),
        ("/%00nul.css", None),
        ("/%ff.css", None),
    ],
)
def test_cli_hook_member_path_normalization(path, expected):
    from pyxsd_catalog.adapters._cli_hook import _member_path

    assert _member_path(path) == expected


def test_cli_hook_patch_serves_members_and_strips_the_producer(monkeypatch, tmp_path):

    hook, workspace = staged_hook(
        monkeypatch,
        tmp_path,
        base_uri="https://pyxsd.invalid/" + ARTICLE_MEMBER,
        members={
            ARTICLE_MEMBER: "application/xhtml+xml",
            "styles/site.css": None,
            "assets/figure": "image/svg+xml",
            "assets/blob.bin": None,
        },
    )
    default_calls: list[str] = []

    class FakeResponse:
        def __init__(self, url, body, headers):
            self.url = url
            self.body = body
            self.headers = headers

    class FakeURLFetcher:
        def fetch(self, url, headers=None):
            default_calls.append(url)
            return "default"

    class FakeHTML:
        def __init__(self, *, base_url):
            self.base_url = base_url

        def write_pdf(self, target=None, zoom=1, finisher=None, *args, **kwargs):
            info = {"Producer": "WeasyPrint 70.0", "Title": "Title"}
            if finisher is not None:
                finisher(object(), SimpleNamespace(info=info))
            default_calls.append(("write", target, zoom, info))
            return "pdf"

    urls = SimpleNamespace(URLFetcher=FakeURLFetcher, URLFetcherResponse=FakeResponse)
    html_module = SimpleNamespace(HTML=FakeHTML)
    hook._patch(urls, html_module)
    fetcher = FakeURLFetcher()
    stylesheet_url = "https://pyxsd.invalid/styles/site.css?v=2"
    response = fetcher.fetch(stylesheet_url)
    assert response.url == stylesheet_url
    assert response.body == b"member:styles/site.css"
    assert response.headers == {"Content-Type": "text/css"}
    figure = fetcher.fetch("https://pyxsd.invalid/ASSETS/%EF%BD%86igure")
    assert figure.body == b"member:assets/figure"
    assert figure.headers == {"Content-Type": "image/svg+xml"}
    unknown = fetcher.fetch("https://pyxsd.invalid/assets/blob.bin")
    assert unknown.headers == {"Content-Type": "application/octet-stream"}
    assert fetcher.fetch("data:text/plain,x") == "default"
    assert default_calls == ["data:text/plain,x"]
    # The wrapped write_pdf strips the producer and honors an existing finisher.
    seen: list[dict[str, str]] = []
    html = FakeHTML(base_url=(workspace / ARTICLE_MEMBER).as_uri())
    assert html.base_url == ARTICLE_BASE_URI
    assert (
        html.write_pdf("out.pdf", finisher=lambda document, pdf: seen.append(dict(pdf.info)))
        == "pdf"
    )
    assert seen == [{"Title": "Title"}]
    assert default_calls[-1] == ("write", "out.pdf", 1, {"Title": "Title"})

    class BareHTML:
        def write_pdf(self, target=None, zoom=1, finisher=None, *args, **kwargs):
            if finisher is not None:
                finisher(object(), SimpleNamespace())
            return "bare"

    bare_urls = SimpleNamespace(URLFetcher=FakeURLFetcher, URLFetcherResponse=FakeResponse)
    hook._patch(bare_urls, SimpleNamespace(HTML=BareHTML))
    assert BareHTML().write_pdf() == "bare"


def test_cli_hook_install_imports_and_patches_weasyprint(monkeypatch):
    from pyxsd_catalog.adapters import _cli_hook

    seen = []
    monkeypatch.setattr(_cli_hook, "_patch", lambda urls, html: seen.append((urls, html)))
    monkeypatch.setattr(_cli_hook, "_state", None)
    fake_urls = SimpleNamespace()
    fake_weasyprint = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "weasyprint", fake_weasyprint)
    monkeypatch.setitem(sys.modules, "weasyprint.urls", fake_urls)
    _cli_hook.install()
    assert seen == [(fake_urls, fake_weasyprint)]


def test_cli_hook_patch_records_activation_after_write_pdf(monkeypatch, tmp_path):
    from pyxsd_catalog.adapters import _cli_hook

    marker = tmp_path / "active"
    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    urls = SimpleNamespace(
        URLFetcher=SimpleNamespace(fetch=lambda *args, **kwargs: None),
        URLFetcherResponse=lambda *args: None,
    )

    class FirstHTML:
        def write_pdf(self, target=None, zoom=1, finisher=None, *args, **kwargs):
            return b"first-pdf"

    _cli_hook.configure(
        workspace=str(workspace),
        base_uri=ARTICLE_BASE_URI,
        members={ARTICLE_MEMBER: "application/xhtml+xml"},
        activation=(str(marker), "token-1"),
    )
    _cli_hook._patch(urls, SimpleNamespace(HTML=FirstHTML))
    assert not marker.exists()
    assert FirstHTML().write_pdf() == b"first-pdf"
    assert marker.read_text(encoding="utf-8") == f"token-1\n{sha256(b'first-pdf').hexdigest()}\n"

    # Rendering without a configured activation marker writes nothing.
    marker.unlink()

    class SecondHTML:
        def write_pdf(self, target=None, zoom=1, finisher=None, *args, **kwargs):
            return b"second-pdf"

    _cli_hook.configure(
        workspace=str(workspace), base_uri=ARTICLE_BASE_URI, members={ARTICLE_MEMBER: None}
    )
    _cli_hook._patch(urls, SimpleNamespace(HTML=SecondHTML))
    assert SecondHTML().write_pdf() == b"second-pdf"
    assert not marker.exists()

    # An unconfigured hook writes nothing either.
    class ThirdHTML:
        def write_pdf(self, target=None, zoom=1, finisher=None, *args, **kwargs):
            return b"third-pdf"

    monkeypatch.setattr(_cli_hook, "_state", None)
    _cli_hook._patch(urls, SimpleNamespace(HTML=ThirdHTML))
    assert ThirdHTML().write_pdf() == b"third-pdf"
    assert not marker.exists()


def test_cli_hook_produced_pdf_observable_forms(tmp_path):
    from pyxsd_catalog.adapters._cli_hook import _produced_pdf

    target = tmp_path / "out.pdf"
    target.write_bytes(b"file-pdf")
    assert _produced_pdf(b"bytes", None) == b"bytes"
    assert _produced_pdf(None, str(target)) == b"file-pdf"
    assert _produced_pdf(None, target) == b"file-pdf"
    assert _produced_pdf(None, None) is None
    assert _produced_pdf(None, object()) is None
    assert _produced_pdf(None, tmp_path / "missing.pdf") is None


def test_cli_hook_staged_sitecustomize_installs_in_a_fresh_interpreter(renderer_python, tmp_path):
    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    for member, data in (
        (ARTICLE_MEMBER, ARTICLE_XHTML),
        ("styles/site.css", ARTICLE_CSS),
        ("assets/images/figure.svg", ARTICLE_SVG),
    ):
        target = workspace.joinpath(*member.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    members = {
        ARTICLE_MEMBER: "application/xhtml+xml",
        "styles/site.css": "text/css",
        "assets/images/figure.svg": "image/svg+xml",
    }
    hook_dir = cli_adapter._write_cli_hook(
        workspace, base_uri=ARTICLE_BASE_URI, members=members, activation_token="test-token"
    )
    script = (
        "import weasyprint\n"
        "import weasyprint.urls\n"
        "import _cli_hook\n"
        "print(_cli_hook.resolve('https://pyxsd.invalid/styles/site.css').name)\n"
        "print(weasyprint.urls.URLFetcher.fetch.__module__)\n"
        "import pathlib, sys\n"
        "pdf = weasyprint.HTML(string='<html><body>x</body></html>').write_pdf()\n"
        "pathlib.Path(sys.argv[1]).write_bytes(pdf)\n"
    )
    fresh_pdf = tmp_path / "fresh.pdf"
    completed = subprocess.run(
        [renderer_python, "-c", script, str(fresh_pdf)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(hook_dir)},
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.splitlines() == ["site.css", "_cli_hook"]
    assert (hook_dir / "active").read_text(encoding="utf-8") == (
        f"test-token\n{sha256(fresh_pdf.read_bytes()).hexdigest()}\n"
    )


@pytest.mark.parametrize(("xml", "stylesheet_href", "figure_href"), REFERENCE_FORMS)
def test_in_process_and_runner_resolve_every_package_reference_form(
    monkeypatch, tmp_path, xml, stylesheet_href, figure_href
):
    package = article_package(xml=xml)
    expected_urls = [
        "https://pyxsd.invalid/styles/site.css",
        "https://pyxsd.invalid/assets/images/figure.svg",
        "https://pyxsd.invalid/assets/images/figure.svg",
    ]
    transform, _runs = build_transport("in-process", monkeypatch, Path("."))
    FakeHTML.stylesheet_href = stylesheet_href
    FakeHTML.figure_href = figure_href
    run(transform, package)
    (html,) = FakeHTML.instances
    assert [url for url, _response in html.fetched] == expected_urls
    # The prepared runner resolves the same inspected package identically.
    transform, runs = build_transport("runner", monkeypatch, tmp_path)
    run(transform, package)
    assert len(runs) == 1
    request = runner_request_for(package)
    install_fake_renderer(monkeypatch)
    FakeHTML.stylesheet_href = stylesheet_href
    FakeHTML.figure_href = figure_href
    monkeypatch.setattr(weasy_runner, "_load_renderer", lambda: (FakeHTML, None))
    assert weasy_runner.render(request) == FAKE_PDF
    (runner_html,) = FakeHTML.instances
    assert [url for url, _response in runner_html.fetched] == expected_urls


# ---------------------------------------------------------------------------
# Reserved-origin misses stay closed; external reads stay policy-gated
# ---------------------------------------------------------------------------


class PolicySpy:
    """A resource policy recording every read it is asked for."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        return ResourceData(source, b"")


EXTERNAL_BASE = "https://articles.test/articles/guide/index.xhtml"
EXTERNAL_CSS = b"@page { margin: 4mm; }\n"
EXTERNAL_XHTML = ARTICLE_XHTML.replace(
    b'<link rel="stylesheet" type="text/css" href="../../styles/site.css"/>',
    b'<link rel="stylesheet" type="text/css" href="../../styles/site.css"/>'
    b'<link rel="stylesheet" type="text/css" href="https://assets.test/print.css"/>',
)


def test_reserved_origin_miss_never_reaches_the_policy():
    package = article_package(svg=None)
    spy = PolicySpy()
    fetcher = weasy_adapter.PolicyUrlFetcher(
        policy=spy, resource_bag=package.resources, base_uri=ARTICLE_BASE_URI
    )
    with pytest.raises(ResourcePolicyError, match="denied"):
        fetcher.fetch("assets/images/figure.svg")
    assert spy.reads == []


def test_in_process_denies_a_missing_asset_under_an_external_base(monkeypatch):
    package = article_package(svg=None, base_uri=EXTERNAL_BASE)
    transform, runs = build_transport("in-process", monkeypatch, Path("."))
    with pytest.raises(AdapterExecutionError) as caught:
        run(transform, package)
    assert caught.value.reason == "conversion"
    assert "could not fetch 'https://articles.test/assets/images/figure.svg'" in str(caught.value)
    assert isinstance(caught.value.__cause__, ResourcePolicyError)
    assert len(runs) == 1


def test_cli_reports_a_missing_asset_under_an_external_base(monkeypatch, tmp_path):
    package = article_package(svg=None, base_uri=EXTERNAL_BASE)
    transform, calls = build_transport("cli", monkeypatch, tmp_path)
    with pytest.raises(AdapterExecutionError, match="Failed to load"):
        run(transform, package)
    assert len(calls) == 1


def test_runner_module_denies_a_missing_asset_under_an_external_base(monkeypatch):
    package = article_package(svg=None, base_uri=EXTERNAL_BASE)
    install_fake_renderer(monkeypatch)
    monkeypatch.setattr(weasy_runner, "_load_renderer", lambda: (FakeHTML, None))
    with pytest.raises(weasy_runner.ProtocolError, match="conversion-failed"):
        weasy_runner.render(runner_request_for(package))
    (html,) = FakeHTML.instances
    assert [url for url, _response in html.fetched] == ["https://articles.test/styles/site.css"]


@pytest.fixture
def pinned_print_css(tmp_path):
    """A catalog policy holding one pinned external stylesheet."""
    url = "https://assets.test/print.css"
    manifest = tmp_path / "resources.toml"
    manifest.write_text(
        f"""catalog_version = 1
namespace = "demo"
manifest_revision = "1"

[resources.print]
revision = "1"
url = "{url}"
media_type = "text/css"
sha256 = "{sha256(EXTERNAL_CSS).hexdigest()}"
""",
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.get("catalog:demo/resource/print@1")
    store.put(record, ResourceData(url, EXTERNAL_CSS), provenance=record.provenance)
    remote = RemoteResourcePolicy(
        allowed_origins=("https://assets.test",),
        allow_local_remote=True,
        resolver=lambda _host: ("93.184.216.34",),
    )
    return CatalogResourcePolicy(catalog, remote, store=store)


def test_in_process_reads_an_external_asset_only_through_the_policy(monkeypatch, pinned_print_css):
    package = article_package(xml=EXTERNAL_XHTML, base_uri=EXTERNAL_BASE)
    install_fake_renderer(monkeypatch)
    FakeHTML.extra_urls = ("https://assets.test/print.css",)
    # Without the caller's policy the external reference is denied.
    transform = weasy_adapter.WeasyPrintProvider().transform(
        provider_record(), resources={}, context=ProviderExecutionContext()
    )
    with pytest.raises(
        AdapterExecutionError, match=r"could not fetch 'https://assets.test/print.css'"
    ):
        run(transform, package)
    # The catalog policy admits exactly the pinned bytes.
    transform = weasy_adapter.WeasyPrintProvider().transform(
        provider_record(),
        resources={},
        context=ProviderExecutionContext(resource_policy=pinned_print_css),
    )
    run(transform, package)
    (_denied, allowed) = FakeHTML.instances
    assert allowed.fetched[0] == (
        "https://assets.test/print.css",
        {
            "string": EXTERNAL_CSS,
            "mime_type": "text/css",
            "redirected_url": "https://assets.test/print.css",
        },
    )
    assert allowed.fetched[1:] == article_responses("https://articles.test")


def test_in_process_denied_external_asset_is_a_conversion_failure(monkeypatch, pinned_print_css):
    class DenyingPrint(CatalogResourcePolicy):
        """The caller's catalog policy, refusing this one external asset."""

        def read(self, source, *, base, purpose):
            if "resource/print" in str(source):
                raise ResourcePolicyError("fixture policy denied the external stylesheet")
            return super().read(source, base=base, purpose=purpose)

    policy = DenyingPrint(
        pinned_print_css.catalog, pinned_print_css.policy, store=pinned_print_css.store
    )
    install_fake_renderer(monkeypatch)
    FakeHTML.extra_urls = ("https://assets.test/print.css",)
    transform = weasy_adapter.WeasyPrintProvider().transform(
        provider_record(), resources={}, context=ProviderExecutionContext(resource_policy=policy)
    )
    with pytest.raises(AdapterExecutionError, match="denied the external stylesheet") as caught:
        run(transform, article_package(xml=EXTERNAL_XHTML, base_uri=EXTERNAL_BASE))
    assert caught.value.reason == "conversion"
    assert isinstance(caught.value.__cause__, ResourcePolicyError)
    (html,) = FakeHTML.instances
    assert html.fetched == []


# ---------------------------------------------------------------------------
# Real renders: the catalog extra must be installed
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def renderer_python() -> str:
    missing = [name for name in ("weasyprint",) if importlib.util.find_spec(name) is None]
    assert not missing, (
        "the real XHTML publication proof needs the catalog extra in the test "
        f"environment (missing: {', '.join(missing)}); rerun with "
        "`uv run --extra xrechnung pytest catalog/tests/test_xhtml_publication.py`"
    )
    assert Path(sys.executable).is_absolute()
    return sys.executable


def _streams(pdf: bytes) -> list[bytes]:
    """Return every decoded stream of *pdf*."""
    from pypdf.generic import IndirectObject, StreamObject

    reader = PdfReader(io.BytesIO(pdf))
    found = []
    for generation, entries in reader.xref.items():
        if generation == 65535:
            continue
        for number in entries:
            if number == 0:
                continue
            obj = reader.get_object(IndirectObject(number, generation, reader))
            if isinstance(obj, StreamObject):
                found.append(obj.get_data())
    return found


def assert_article_pdf(pdf: bytes, *, figure: bool) -> None:
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    reader = PdfReader(io.BytesIO(pdf))
    (page,) = reader.pages
    # @page from the nested stylesheet: a square 8cm page.
    assert abs(float(page.mediabox.width) - PAGE_POINTS) < 0.5
    assert abs(float(page.mediabox.height) - PAGE_POINTS) < 0.5
    text = pdf_text(pdf)
    assert "Sky notes" in text  # namespaced head content survives
    assert "Clouds" in text and "thin layers" in text  # mixed content survives
    streams = _streams(pdf)
    assert any(re.search(PARAGRAPH_COLOUR, stream) for stream in streams), (
        "packaged stylesheet colour is missing from the PDF"
    )
    assert any(re.search(FIGURE_COLOUR, stream) for stream in streams) is figure, (
        "the nested SVG effect does not match the package"
    )
    # The output belongs to the document: its title and description remain,
    # with no generator marker, library name, logical URI, or member path
    # anywhere.
    assert set(reader.metadata) == {"/Title", "/Subject"}
    assert "/Producer" not in reader.metadata
    assert reader.metadata.title == ARTICLE_TITLE
    assert reader.metadata.subject == "Notes on reading the sky"
    lowered = pdf.lower()
    assert b"producer" not in lowered
    assert b"weasyprint" not in lowered
    assert b"pyxsd" not in lowered
    assert b"articles.test" not in pdf and b"articles/guide" not in pdf


NO_IMG = ARTICLE_XHTML.replace(
    b'<img src="../../assets/images/figure.svg" alt="A layered cloud"/>', b""
)
NO_BACKGROUND = ARTICLE_CSS.replace(
    b"article { background-image: url('../assets/images/figure.svg'); }\n", b""
)


@pytest.mark.parametrize(
    ("xml", "css", "svg", "figure"),
    [
        (ARTICLE_XHTML, ARTICLE_CSS, ARTICLE_SVG, True),
        (NO_IMG, ARTICLE_CSS, ARTICLE_SVG, True),
        (ARTICLE_XHTML, NO_BACKGROUND, ARTICLE_SVG, True),
        (NO_IMG, NO_BACKGROUND, None, False),
    ],
    ids=["document-and-stylesheet", "stylesheet-only", "document-only", "without-figure"],
)
def test_real_in_process_article_pdf(renderer_python, xml, css, svg, figure):
    html, response = weasy_adapter._load_renderer()
    transform = weasy_adapter.WeasyPrintTransform(
        html_factory=html, fetcher=weasy_adapter.PolicyUrlFetcher(), _response_factory=response
    )
    result = run(transform, article_package(xml=xml, css=css, svg=svg))
    assert result.format == PDF_FORMAT
    assert_article_pdf(pdf_of(result), figure=figure)


@pytest.mark.parametrize(("xml", "stylesheet_href", "figure_href"), REFERENCE_FORMS)
def test_real_in_process_resolves_every_reference_form(
    renderer_python, xml, stylesheet_href, figure_href
):
    html, response = weasy_adapter._load_renderer()
    transform = weasy_adapter.WeasyPrintTransform(
        html_factory=html, fetcher=weasy_adapter.PolicyUrlFetcher(), _response_factory=response
    )
    result = run(transform, article_package(xml=xml))
    assert result.format == PDF_FORMAT
    assert_article_pdf(pdf_of(result), figure=True)


@pytest.mark.parametrize(("xml", "stylesheet_href", "figure_href"), REFERENCE_FORMS)
def test_real_prepared_runner_resolves_every_reference_form(
    renderer_python, xml, stylesheet_href, figure_href
):
    transform = weasy_adapter.WeasyPrintProvider().transform(
        provider_record(),
        resources={},
        context=ProviderExecutionContext(
            transport="runner", paths={"runner-python": renderer_python}
        ),
    )
    result = run(transform, article_package(xml=xml))
    assert result.format == PDF_FORMAT
    assert_article_pdf(pdf_of(result), figure=True)


def test_real_prepared_runner_article_pdf(renderer_python):
    transform = weasy_adapter.WeasyPrintProvider().transform(
        provider_record(),
        resources={},
        context=ProviderExecutionContext(
            transport="runner", paths={"runner-python": renderer_python}
        ),
    )
    result = run(transform, article_package())
    assert result.format == PDF_FORMAT
    assert_article_pdf(pdf_of(result), figure=True)


_REAL_CLI_SKIP = pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists(),
    reason="real confinement proof needs darwin sandbox-exec",
)


def _real_weasyprint_cli() -> str:
    found = shutil.which("weasyprint")
    assert found is not None, (
        "real CLI confinement proof needs the weasyprint executable on PATH; "
        "rerun the catalog suite in the provisioned environment"
    )
    return found


@pytest.mark.parametrize(
    "transport", ["in-process", "runner", pytest.param("cli", marks=_REAL_CLI_SKIP)]
)
def test_real_transports_use_declared_type_for_extensionless_stylesheet(renderer_python, transport):
    xml = NO_IMG.replace(ARTICLE_STYLESHEET.encode(), b"../../styles/site")
    settings = {**article_settings(), "stylesheet_uri": "styles/site"}
    package = compose(
        xml,
        settings,
        {
            "stylesheet": resolved(ARTICLE_CSS, "package:test:styles/site"),
            "figure": resolved(ARTICLE_SVG, "package:test:assets/images/figure.svg"),
        },
    )
    assert package.resources.get("styles/site").media_type == "text/css"
    if transport == "in-process":
        html, response = weasy_adapter._load_renderer()
        transform = weasy_adapter.WeasyPrintTransform(
            html_factory=html, fetcher=weasy_adapter.PolicyUrlFetcher(), _response_factory=response
        )
    elif transport == "runner":
        transform = weasy_adapter.WeasyPrintProvider().transform(
            provider_record(),
            resources={},
            context=ProviderExecutionContext(
                transport="runner", paths={"runner-python": renderer_python}
            ),
        )
    else:
        transform = weasy_adapter.WeasyPrintCliTransform(
            cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
        )
    assert_article_pdf(pdf_of(run(transform, package)), figure=True)


@_REAL_CLI_SKIP
@pytest.mark.parametrize(
    ("authority", "href"),
    [
        pytest.param("docs.example", "//other.example/styles/site.css", id="different-host"),
        pytest.param("docs.example:8443", "//docs.example/styles/site.css", id="omitted-port"),
        pytest.param("docs.example", "file://docs.example/styles/site.css", id="file-host"),
        pytest.param("docs.example", "file:///styles/site.css", id="file-local"),
        pytest.param("docs.example", "http://docs.example/styles/site.css", id="different-scheme"),
    ],
)
def test_real_confined_cli_refuses_cross_origin_member_lookalikes(authority, href):
    link = f'<link rel="stylesheet" type="text/css" href="{href}"/>'.encode()
    package = article_package(
        xml=ARTICLE_XHTML.replace(b"</head>", link + b"</head>"),
        base_uri=f"https://{authority}/{ARTICLE_MEMBER}",
    )
    (reference,) = (ref for ref in inspect_xhtml_package(package).references if ref.href == href)
    assert reference.member_path is None
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
    )
    with pytest.raises(AdapterExecutionError, match="Failed to load"):
        run(transform, package)


@_REAL_CLI_SKIP
@pytest.mark.parametrize(
    ("base_port", "reference_port"),
    [pytest.param(":8443", ":8443", id="nondefault"), pytest.param(":443", "", id="default")],
)
def test_real_confined_cli_preserves_scheme_relative_authority_in_html_and_css(
    base_port, reference_port
):
    origin = f"//docs.example{reference_port}"
    stylesheet = f"{origin}/styles/site.css?v=2"
    figure = f"{origin}/assets/images/figure.svg?v=2"
    # Only the stylesheet uses the figure, so its PDF colour proves the CSS
    # response kept the logical base for resolving the nested network path.
    xml = ARTICLE_XHTML.replace(ARTICLE_STYLESHEET.encode(), stylesheet.encode()).replace(
        f'<img src="{ARTICLE_FIGURE}" alt="A layered cloud"/>'.encode(), b""
    )
    css = ARTICLE_CSS.replace(b"../assets/images/figure.svg", figure.encode())
    package = article_package(
        xml=xml, css=css, base_uri=f"https://docs.example{base_port}/{ARTICLE_MEMBER}"
    )
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
    )
    assert_article_pdf(pdf_of(run(transform, package)), figure=True)


@_REAL_CLI_SKIP
@pytest.mark.parametrize(("xml", "stylesheet_href", "figure_href"), REFERENCE_FORMS)
def test_real_confined_cli_resolves_every_reference_form(xml, stylesheet_href, figure_href):
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
    )
    result = run(transform, article_package(xml=xml))
    assert result.format == PDF_FORMAT
    assert_article_pdf(pdf_of(result), figure=True)


@_REAL_CLI_SKIP
def test_real_confined_cli_resolves_normalized_members():
    xml = NO_IMG.replace(ARTICLE_STYLESHEET.encode(), b"/STYLES/site.css")
    css = ARTICLE_CSS.replace(b"figure.svg", b"%EF%BD%86igure.svg")
    package = article_package(xml=xml, css=css)
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
    )
    # The page width and figure colour require both alias lookups to succeed.
    assert_article_pdf(pdf_of(run(transform, package)), figure=True)


@_REAL_CLI_SKIP
@pytest.mark.parametrize(
    "base_uri", [None, "file:///" + ARTICLE_MEMBER], ids=["default-base", "file-base"]
)
def test_real_confined_cli_article_pdf(base_uri):
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
    )
    result = run(transform, article_package(base_uri=base_uri))
    assert result.format == PDF_FORMAT
    assert_article_pdf(pdf_of(result), figure=True)
