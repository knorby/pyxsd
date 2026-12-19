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
    CatalogResourcePolicy,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.catalog.ids import CatalogId
from pyxsd.catalog.records import TransformRecord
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
from pyxsd.xdm.nodes import XdmDocument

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

# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------


def resolved(data: bytes, source: str):
    return SimpleNamespace(read_bytes=lambda: data, source=source, digest=sha256(data).hexdigest())


def xhtml_source(xml: bytes, source_id: str = "guide") -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(xml),),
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
    instances: ClassVar[list[FakeHTML]] = []

    def __init__(self, *, string: bytes, base_url: str, url_fetcher) -> None:
        self.string = string
        self.base_url = base_url
        self.url_fetcher = url_fetcher
        self.fetched: list[tuple[str, dict]] = []
        FakeHTML.instances.append(self)

    def fetch(self, url: str) -> dict:
        response = self.url_fetcher(url)
        self.fetched.append((url, response))
        return response

    def write_pdf(self) -> bytes:
        # Document references resolve against the logical base; stylesheet
        # URLs resolve against the stylesheet's own response URL.
        for url in self.extra_urls:
            self.fetch(url)
        stylesheet = self.fetch(urljoin(self.base_url, ARTICLE_STYLESHEET))
        self.fetch(urljoin(stylesheet["redirected_url"], CSS_FIGURE))
        self.fetch(urljoin(self.base_url, ARTICLE_FIGURE))
        if self.error is not None:
            raise self.error
        return self.pdf


def install_fake_renderer(monkeypatch) -> None:
    FakeHTML.instances = []
    FakeHTML.pdf = FAKE_PDF
    FakeHTML.error = None
    FakeHTML.extra_urls = ()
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


class FakeCli:
    """A fake confined ``run_local`` reading the staged package like WeasyPrint."""

    def __init__(self, *, stderr: bytes = b"", output: bytes | None = FAKE_PDF, error=None):
        self.stderr = stderr
        self.output = output
        self.error = error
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
    # The CLI reads the staged primary, then the stylesheet and the figure it
    # refers to, all from inside the staged root.
    assert fake.reads == [
        (staged.as_uri(), primary_bytes(package)),
        ((workspace / "styles" / "site.css").as_uri(), ARTICLE_CSS),
        ((workspace / "assets" / "images" / "figure.svg").as_uri(), ARTICLE_SVG),
    ]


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
        "",
        7,
    ],
    ids=["parent", "absolute", "dot", "empty-segment", "output", "wrapper", "blank", "numeric"],
)
def test_cli_rejects_an_unsafe_primary_member_before_run(monkeypatch, tmp_path, member):
    fake, cli = install_fake_cli(monkeypatch, tmp_path)
    with pytest.raises(AdapterExecutionError, match="unsafe") as caught:
        cli_adapter.run_cli_conversion(
            cli=str(cli),
            profile_file=None,
            denied_roots=(),
            path_env=None,
            document_uri=member,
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
            document_uri=ARTICLE_MEMBER,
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
        (XdmDocument.parse(ARTICLE_XHTML.replace(b"thin layers", b"wide layers")),),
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
        FakeHTML.pdf = b""
        message = "nonempty bytes"
    elif transport == "runner":
        transform, runs = build_transport("runner", monkeypatch, tmp_path, mode="bad-pdf")
        message = "base64"
    else:
        transform, runs = build_transport("cli", monkeypatch, tmp_path, output=b"not-a-pdf")
        message = "%PDF"
    with pytest.raises(AdapterExecutionError, match=message):
        run(transform, package)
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
    # The output belongs to the document: the renderer's own producer entry
    # and the document's title and description, with no library marker,
    # logical URI, or member path anywhere.
    assert set(reader.metadata) == {"/Producer", "/Title", "/Subject"}
    assert reader.metadata.title == ARTICLE_TITLE
    assert reader.metadata.subject == "Notes on reading the sky"
    assert "weasyprint" in str(reader.metadata.producer).lower()
    lowered = pdf.lower()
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


@_REAL_CLI_SKIP
def test_real_confined_cli_article_pdf():
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
    )
    result = run(transform, article_package())
    assert result.format == PDF_FORMAT
    assert_article_pdf(pdf_of(result), figure=True)
