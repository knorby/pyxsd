"""Exercise PDF conversion and URL mediation without loading WeasyPrint."""

from __future__ import annotations

import subprocess
import sys
from base64 import b64decode
from hashlib import sha256
from importlib.metadata import PackageNotFoundError
from types import SimpleNamespace

import pytest
from tests.providers.provider_fakes import catalog_for, provider

from pyxsd.catalog import (
    Catalog,
    CatalogResourcePolicy,
    FileCatalogSource,
    ResourceCache,
    TransformRecord,
)
from pyxsd.catalog.errors import ResourceUnavailable, ResourceVerificationError
from pyxsd.catalog.resources import VerifiedResourceStore
from pyxsd.catalog.settings import FetchMode
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    CapabilityUnavailable,
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    PipelineResource,
    ResourceBag,
    ResourceLimitError,
    SourceRef,
    TransformInput,
)
from pyxsd.pipeline import weasyprint as pdf_provider
from pyxsd.pipeline.providers import ProviderExecutionContext, ProviderTransform
from pyxsd.pipeline.weasyprint import PolicyUrlFetcher, WeasyPrintProvider, WeasyPrintTransform
from pyxsd.providers import ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm import XdmAtomic, as_xdm
from pyxsd.xdm.nodes import XdmDocument

CAPABILITY = "render.html.pdf"
BASE_URI = "https://invoice.test/invoices/2026-4.xhtml"
CSS = b"p { color: teal }"


class FakeHTML:
    def __init__(self):
        self.pdf = b"%PDF-fake"
        self.fetch_urls = ()
        self.responses = []
        self.error = None
        self.swallow_fetch_error = False

    def __call__(self, *, string, base_url, url_fetcher):
        # The explicit signature rejects filenames and URLs as renderer inputs.
        self.xhtml = string
        self.base_url = base_url
        self.url_fetcher = url_fetcher
        return self

    def write_pdf(self):
        # The explicit signature also rejects any output destination.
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


def xhtml_document(*, base_uri=BASE_URI, xml=None):
    if xml is None:
        xml = '<html xmlns="http://www.w3.org/1999/xhtml"><p>Invoice</p></html>'
    return PipelineDocument(
        (XdmDocument.parse(xml.encode()),),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("invoice", base_uri)),
    )


def css_bag(*, uri="assets/main.css", media_type="text/css"):
    return ResourceBag(
        (PipelineResource.from_bytes(uri, CSS, media_type=media_type, origin=SourceRef("invoice")),)
    )


def run(transform, document, **context):
    return transform.transform(
        TransformInput(document, {}, {}), AdapterContext("publish", **context)
    )


def registered_renderer():
    declared = provider("weasyprint", distribution="weasyprint", capabilities=(CAPABILITY,))
    registry = ProviderRegistry(catalog=catalog_for(declared), entry_points=lambda: ())
    registry.register(declared, WeasyPrintProvider)
    record = TransformRecord(
        "demo",
        "pdf",
        "1",
        input="format/locked@1",
        output="format/locked@1",
        provider="provider/weasyprint@1",
        capability=CAPABILITY,
    )
    return registry, record


def test_provider_module_import_never_imports_renderer():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
sys.modules["weasyprint"] = None
from pyxsd.pipeline.weasyprint import WeasyPrintProvider
assert WeasyPrintProvider()
assert sys.modules["weasyprint"] is None
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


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
def test_unavailable_probe_and_execution_keep_configuration_guidance(monkeypatch, error):
    def load(name):
        assert name == "weasyprint"
        if error is not None:
            raise error
        return SimpleNamespace()

    monkeypatch.setattr(pdf_provider, "import_module", load)
    registry, record = registered_renderer()
    probe = registry.probe(record.provider)
    assert not probe.available
    assert not probe.capabilities
    assert probe.remediation.configuration_keys == ("provider_paths", "environment")
    assert probe.remediation.documentation_links == (
        "https://doc.courtbouillon.org/weasyprint/stable/first_steps.html",
    )
    if error is not None:
        assert str(error) in probe.details["error"]
    else:
        assert "HTML" in probe.details["error"]
    with pytest.raises(CapabilityUnavailable) as caught:
        run(ProviderTransform(registry, record), xhtml_document())
    assert caught.value.capabilities == (CAPABILITY,)
    assert caught.value.remediation == probe.remediation


@pytest.mark.parametrize("version", ["2099.12", None])
def test_observed_distribution_metadata_is_optional_run_data(monkeypatch, version):
    html = FakeHTML()

    def distribution(name):
        assert name == "weasyprint"
        if version is None:
            raise PackageNotFoundError(name)
        return SimpleNamespace(metadata={"Name": "Observed Renderer"}, version=version)

    monkeypatch.setattr(pdf_provider, "import_module", lambda name: SimpleNamespace(HTML=html))
    monkeypatch.setattr(pdf_provider, "distribution", distribution)
    registry, record = registered_renderer()
    probes = []
    context = ProviderExecutionContext(collect_probe=probes.append)
    document = run(ProviderTransform(registry, record, execution_context=context), xhtml_document())
    (probe,) = probes
    assert probe.available and probe.capabilities == {CAPABILITY}
    assert probe.observed_name == ("WeasyPrint" if version is None else "Observed Renderer")
    assert probe.observed_version == version
    assert b64decode(document.xdm[0].lexical) == b"%PDF-fake"


def test_execution_reports_renderer_disappearing_after_probe(monkeypatch):
    registry, record = registered_renderer()
    monkeypatch.setattr(
        pdf_provider, "import_module", lambda name: SimpleNamespace(HTML=FakeHTML())
    )
    assert registry.probe(record.provider).available
    error = OSError("native library removed")

    def load(name):
        raise error

    monkeypatch.setattr(pdf_provider, "import_module", load)
    with pytest.raises(CapabilityUnavailable) as caught:
        run(ProviderTransform(registry, record), xhtml_document())
    assert caught.value.__cause__ is error
    assert caught.value.capabilities == (CAPABILITY,)


def test_default_weasyprint_fetcher_is_unreachable():
    html = FakeHTML()
    transform = WeasyPrintTransform(html_factory=html, fetcher=PolicyUrlFetcher(base_uri=BASE_URI))
    run(transform, xhtml_document())
    assert callable(html.url_fetcher)
    assert html.base_url == BASE_URI
    assert isinstance(html.xhtml, bytes)
    assert b"<p>Invoice</p>" in html.xhtml


def test_modern_renderer_response_type_is_wrapped_without_file_paths(monkeypatch):
    class URLFetcherResponse:
        path = "/tmp/renderer-source"

        def __init__(self, url, body, headers, /):
            self.url = url
            self.body = body
            self.headers = headers

    class HTML:
        pass

    module = SimpleNamespace(HTML=HTML, urls=SimpleNamespace(URLFetcherResponse=URLFetcherResponse))
    monkeypatch.setattr(pdf_provider, "import_module", lambda name: module)
    html, response_factory = pdf_provider._load_renderer()
    assert html is HTML
    assert response_factory is not None
    response = response_factory(
        "https://invoice.test/invoices/assets/main.css",
        b"body",
        {"Content-Type": "text/css"},
    )
    assert isinstance(response, URLFetcherResponse)
    assert response.path is None
    assert response.url == "https://invoice.test/invoices/assets/main.css"
    assert response.body == b"body"
    assert response.headers == {"Content-Type": "text/css"}


def test_fetch_url_builds_renderer_native_response_from_policy_bytes():
    html = FakeHTML()
    url = "https://invoice.test/invoices/assets/main.css"
    html.fetch_urls = (url,)
    calls = []

    def factory(fetched_url, body, headers, /):
        calls.append((fetched_url, body, headers))
        return "native-response"

    transform = WeasyPrintTransform(
        html_factory=html,
        fetcher=PolicyUrlFetcher(resource_bag=css_bag(), base_uri=BASE_URI),
        _response_factory=factory,
    )
    result = run(transform, xhtml_document())
    assert b64decode(result.xdm[0].lexical) == b"%PDF-fake"
    assert calls == [(url, CSS, {"Content-Type": "text/css"})]


def test_serialization_delivers_prefixed_xhtml_as_html_readable_utf8():
    document = xhtml_document(
        xml='<h:html xmlns:h="http://www.w3.org/1999/xhtml"><h:p>€125</h:p></h:html>'
    )
    html = FakeHTML()
    run(WeasyPrintTransform(html_factory=html, fetcher=PolicyUrlFetcher()), document)
    assert html.xhtml.startswith(b"\xef\xbb\xbf")
    assert "<p>€125</p>" in html.xhtml.decode("utf-8-sig")


def test_pdf_result_is_binary_xdm_with_fresh_provenance():
    document = xhtml_document()
    html = FakeHTML()
    format_ = FormatRef("application/pdf", version="1.7", representation="binary")
    result = run(
        WeasyPrintTransform(html_factory=html, fetcher=PolicyUrlFetcher(), output_format=format_),
        document,
    )
    assert result is not document
    assert result.format == format_
    assert result.provenance.parents == (document.provenance,)
    assert result.provenance.action_id == "publish"
    (atomic,) = result.xdm
    assert isinstance(atomic, XdmAtomic)
    assert atomic.type_name == "{http://www.w3.org/2001/XMLSchema}base64Binary"
    assert b64decode(atomic.lexical) == b"%PDF-fake"


@pytest.mark.parametrize("value", [as_xdm("not XHTML"), (XdmDocument.parse(b"<not-html/>"),)])
def test_invalid_xhtml_is_rejected_before_loading_renderer(value):
    html = FakeHTML()
    document = xhtml_document().replace_xdm(value, action_id="replace")
    with pytest.raises(AdapterExecutionError) as caught:
        run(WeasyPrintTransform(html_factory=html, fetcher=PolicyUrlFetcher()), document)
    assert caught.value.reason == "shape"
    assert not hasattr(html, "xhtml")


@pytest.mark.parametrize(
    "format_",
    [
        FormatRef("application/zip", representation="binary"),
        FormatRef("application/pdf", representation="xdm-document"),
    ],
)
def test_incompatible_catalog_target_is_rejected(monkeypatch, format_):
    html = FakeHTML()
    monkeypatch.setattr(pdf_provider, "import_module", lambda name: SimpleNamespace(HTML=html))
    registry, record = registered_renderer()
    context = ProviderExecutionContext(output_format=format_)
    with pytest.raises(AdapterExecutionError, match="PDF output format"):
        run(ProviderTransform(registry, record, execution_context=context), xhtml_document())
    assert not hasattr(html, "xhtml")


def test_bag_hit_takes_precedence_over_policy_and_uses_selected_source_base():
    fetcher = PolicyUrlFetcher(
        policy=LocalCSS("/unrelated.css"), resource_bag=css_bag(), base_uri=BASE_URI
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


def test_only_admitted_bag_members_resolve_at_anonymous_base():
    fetcher = PolicyUrlFetcher(resource_bag=css_bag(uri="assets/main theme.css", media_type=None))
    assert fetcher.fetch("assets/main%20theme.css")["mime_type"] == "text/css"
    assert fetcher.fetch("assets/main%20theme.css")["string"] == CSS
    for url in ("assets/missing.css", "assets/%2e%2e/missing.css"):
        with pytest.raises(ResourcePolicyError):
            fetcher.fetch(url)


def test_provider_fetches_file_uri_only_via_caller_policy(monkeypatch, tmp_path):
    path = tmp_path / "invoice style.css"
    path.write_bytes(CSS)
    base = tmp_path / "invoice.xhtml"
    html = FakeHTML()
    html.fetch_urls = (path.as_uri(),)
    monkeypatch.setattr(pdf_provider, "import_module", lambda name: SimpleNamespace(HTML=html))
    policy = LocalCSS(path)
    registry, record = registered_renderer()
    target = FormatRef(
        "application/pdf", catalog_id="catalog:demo/format/pdf@1", representation="binary"
    )
    context = ProviderExecutionContext(output_format=target)
    result = run(
        ProviderTransform(registry, record, execution_context=context),
        xhtml_document(base_uri=str(base)),
        resource_policy=policy,
    )
    assert html.base_url == base.as_uri()
    assert result.format is target
    assert html.responses == [
        {"string": CSS, "mime_type": "text/css", "redirected_url": path.as_uri()}
    ]
    assert policy.reads == [(str(path), str(base), "text")]


@pytest.fixture
def cached_css(tmp_path):
    url = "https://assets.test/start.css"
    final_url = "https://assets.test/revisions/1"
    manifest = tmp_path / "resources.toml"
    manifest.write_text(f"""catalog_version = 1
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


def test_verified_catalog_hit_preserves_final_url_and_declared_media_type(cached_css):
    policy, url, final_url, record, _ = cached_css
    fetcher = PolicyUrlFetcher(policy=policy)
    response = {"string": CSS, "mime_type": "text/css", "redirected_url": final_url}
    assert fetcher.fetch(url) == response
    assert fetcher.fetch(str(record.id)) == response


def test_local_catalog_pin_supplies_bytes_after_authorization(tmp_path):
    css = tmp_path / "invoice.css"
    css.write_bytes(CSS)
    manifest = tmp_path / "resources.toml"
    manifest.write_text(f"""catalog_version = 1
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
    fetcher = PolicyUrlFetcher(policy=policy)
    assert fetcher.fetch("catalog:demo/resource/style@1") == {
        "string": CSS,
        "mime_type": "text/css",
        "redirected_url": css.as_uri(),
    }


def test_verified_catalog_cache_miss_is_not_a_partial_render(cached_css, tmp_path):
    policy, url, _, _, _ = cached_css
    policy = CatalogResourcePolicy(
        policy.catalog,
        policy.policy,
        store=VerifiedResourceStore(ResourceCache(tmp_path / "empty")),
    )
    html = FakeHTML()
    html.fetch_urls = (url,)
    transform = WeasyPrintTransform(html_factory=html, fetcher=PolicyUrlFetcher(policy=policy))
    with pytest.raises(AdapterExecutionError, match="fetch") as caught:
        run(transform, xhtml_document())
    assert isinstance(caught.value.__cause__, ResourceUnavailable)


def test_catalog_changed_bytes_are_fatal_even_if_renderer_swallows_error(cached_css):
    policy, url, _, record, cache = cached_css
    cache._object_path(record.sha256).write_bytes(b"changed")
    html = FakeHTML()
    html.fetch_urls = (url, "assets/main.css")
    html.swallow_fetch_error = True
    fetcher = PolicyUrlFetcher(policy=policy, resource_bag=css_bag())
    with pytest.raises(AdapterExecutionError, match="fetch") as caught:
        run(WeasyPrintTransform(html_factory=html, fetcher=fetcher), xhtml_document())
    assert isinstance(caught.value.__cause__, ResourceVerificationError)
    assert not html.responses


def test_undeclared_https_is_denied_even_with_catalog_on_demand(cached_css):
    policy, _, _, _, _ = cached_css
    policy = CatalogResourcePolicy(
        policy.catalog, policy.policy, store=policy.store, fetch_mode=FetchMode.ON_DEMAND
    )
    with pytest.raises(ResourcePolicyError, match="catalog"):
        PolicyUrlFetcher(policy=policy).fetch("https://assets.test/not-in-catalog.css")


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
def test_no_external_scheme_has_an_implicit_fetcher(url):
    with pytest.raises(ResourcePolicyError, match="denied"):
        PolicyUrlFetcher().fetch(url)


@pytest.mark.parametrize("url", ["http://assets.test/x.css", "data:text/css,p%7B%7D", "xyz:a"])
def test_local_policy_is_never_used_as_an_external_url_fetcher(url):
    policy = LocalCSS("/not-opened.css")
    with pytest.raises(ResourcePolicyError, match="denied"):
        PolicyUrlFetcher(policy=policy).fetch(url)
    assert not policy.reads


@pytest.mark.parametrize(
    "url",
    ["file://server/style.css", "file:relative.css", "file:///foo%00.css", "file:///foo.css?q=1"],
)
def test_ambiguous_file_url_is_denied_without_calling_local_policy(url):
    policy = LocalCSS("/not-opened.css")
    with pytest.raises(ResourcePolicyError, match="file URI"):
        PolicyUrlFetcher(policy=policy).fetch(url)
    assert not policy.reads


def test_explicit_relative_file_uri_does_not_inherit_a_local_base(tmp_path):
    policy = LocalCSS(tmp_path / "invoice.css")
    fetcher = PolicyUrlFetcher(policy=policy, base_uri=(tmp_path / "index.xhtml").as_uri())
    with pytest.raises(ResourcePolicyError, match="file URI"):
        fetcher.fetch("file:invoice.css")
    assert not policy.reads


def test_file_uri_from_remote_input_is_denied_before_policy_resolution(tmp_path):
    path = tmp_path / "style.css"
    policy = LocalCSS(path)
    with pytest.raises(ResourcePolicyError, match="remote input"):
        PolicyUrlFetcher(policy=policy, base_uri=BASE_URI).fetch(path.as_uri())
    assert not policy.reads


@pytest.mark.parametrize(
    ("source_base", "xdm_base", "expected"),
    [
        ("https://source.test/invoice.xhtml", "https://xdm.test/invoice.xhtml", "source"),
        (None, "https://xdm.test/invoice.xhtml", "xdm"),
        (None, None, "default"),
    ],
)
def test_provider_transform_preserves_remote_base_for_pdf_fetch_guard(
    tmp_path, monkeypatch, source_base, xdm_base, expected
):
    path = tmp_path / "style.css"
    path.write_bytes(CSS)
    policy = LocalCSS(path)
    html = FakeHTML()
    html.fetch_urls = (path.as_uri(),)
    monkeypatch.setattr(pdf_provider, "import_module", lambda name: SimpleNamespace(HTML=html))
    registry, record = registered_renderer()
    context = ProviderExecutionContext(base_uri="https://default.test/invoice.xhtml")
    document = PipelineDocument(
        (XdmDocument.parse(b'<html xmlns="http://www.w3.org/1999/xhtml"/>', base_uri=xdm_base),),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("invoice", source_base)),
    )

    with pytest.raises(AdapterExecutionError, match="fetch") as error:
        run(
            ProviderTransform(registry, record, execution_context=context),
            document,
            resource_policy=policy,
        )

    assert isinstance(error.value.__cause__, ResourcePolicyError)
    assert "remote input" in str(error.value.__cause__)
    assert html.base_url == f"https://{expected}.test/invoice.xhtml"
    assert not policy.reads


@pytest.mark.parametrize(
    ("budget", "limit", "fetches"),
    [
        ("max_input_bytes", 1, ()),
        ("max_output_bytes", 1, ()),
        ("max_resource_fetches", 1, ("assets/main.css", "assets/main.css")),
        ("max_resource_bytes", len(CSS) - 1, ("assets/main.css",)),
        ("max_total_resource_bytes", len(CSS), ("assets/main.css", "assets/main.css")),
    ],
)
def test_budget_excess_is_an_operational_failure(budget, limit, fetches):
    html = FakeHTML()
    html.fetch_urls = fetches
    transform = WeasyPrintTransform(
        html_factory=html, fetcher=PolicyUrlFetcher(resource_bag=css_bag())
    )
    with pytest.raises(AdapterExecutionError, match=budget) as caught:
        run(transform, xhtml_document(), budgets={budget: limit})
    assert isinstance(caught.value.__cause__, ResourceLimitError)


def test_fetch_budget_is_fresh_for_each_render_and_run_override_takes_precedence():
    html = FakeHTML()
    html.fetch_urls = ("assets/main.css",)
    fetcher = PolicyUrlFetcher(resource_bag=css_bag(), budgets={"max_resource_fetches": 0})
    transform = WeasyPrintTransform(html_factory=html, fetcher=fetcher)
    for _ in range(2):
        result = run(
            transform, xhtml_document(), budgets={"max_resource_fetches": 1, "max_output_bytes": 9}
        )
        assert b64decode(result.xdm[0].lexical) == b"%PDF-fake"
    assert len(html.responses) == 2


def test_renderer_exception_stays_operational_with_original_cause():
    html = FakeHTML()
    html.error = RuntimeError("render failed")
    with pytest.raises(AdapterExecutionError, match="render") as caught:
        run(WeasyPrintTransform(html_factory=html, fetcher=PolicyUrlFetcher()), xhtml_document())
    assert caught.value.__cause__ is html.error


@pytest.mark.parametrize("payload", [None, bytearray(b"%PDF-fake"), "%PDF-fake", b""])
def test_missing_or_non_bytes_pdf_is_not_success(payload):
    html = FakeHTML()
    html.pdf = payload
    with pytest.raises(AdapterExecutionError, match="nonempty bytes"):
        run(WeasyPrintTransform(html_factory=html, fetcher=PolicyUrlFetcher()), xhtml_document())
