"""Prepared Python runner transports for the XRechnung catalog adapters.

Covers the versioned stdin/stdout runner protocol, both runner modules
(WeasyPrint and ReportLab) with fake renderers, adapter ``supports_transport``
selection, ``run_local`` integration against fake runner modules, error
mapping with no transport fallback, and a real prepared-runner proof that
renders the pinned XRechnung sample through ``sys.executable``.

Every WeasyPrint transport here consumes one inspected package. The invoice
fixtures are composed through the catalog's legacy ``@1`` adapter, so the
retained tree and the primary bytes agree before any transport runs; general
article packages are covered by ``test_xhtml_publication.py``.

The real-runner tests never skip: when the catalog extras are missing from
the test environment they fail with setup guidance.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from hashlib import sha256
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
import pyxsd_catalog.adapters._cli as cli_adapter
import pyxsd_catalog.adapters.weasyprint as weasy_adapter
import pyxsd_catalog.adapters.xhtml as xhtml_adapter
import pyxsd_catalog.adapters.xrechnung_reportlab as reportlab_adapter

from conftest import (
    CHAINED_IMPLEMENTATION,
    DIRECT_IMPLEMENTATION,
    FORMULA,
    NS,
    PDF_FORMAT,
    UBL_FORMAT,
    invoice_document,
    make_pipeline,
    pdf_bytes,
    pdf_text,
)
from pyxsd.catalog.ids import CatalogId
from pyxsd.document import Document
from pyxsd.formats.xhtml import XhtmlPackageError
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    BindingView,
    CapabilityUnavailable,
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    PipelineResource,
    SourceRef,
    TransformInput,
    Validity,
)
from pyxsd.pipeline.providers import ProviderExecutionContext, _supports_transport
from pyxsd.providers.base import ProviderContext
from pyxsd.providers.local import (
    LocalProcessError,
    ProcessCancelledError,
    ProcessLimitError,
    ProcessResult,
    ProcessSpawnError,
    ProcessTimeoutError,
)
from pyxsd.validation import ValidationReport as DocumentReport
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt import XsltSerializationError

WEASY_CAPABILITY = "render.xhtml.pdf"
REPORTLAB_CAPABILITY = "render.xrechnung.pdf"
WEASY_PROVIDER_ID = f"{NS}/provider/weasyprint@adapter-1"
REPORTLAB_PROVIDER_ID = f"{NS}/provider/xrechnung-reportlab@adapter-1"
XHTML_BYTES = (
    b'<html xmlns="http://www.w3.org/1999/xhtml"><head>'
    b'<link rel="stylesheet" type="text/css" href="styles/invoice.css"/></head>'
    b"<body><p>Invoice INV-42</p></body></html>"
)
CSS_BYTES = b"body { color: #1f4e79; }"
PACKAGE_BASE_URI = "https://pyxsd.invalid/invoice.xhtml"
PDF_FORMAT_REF = FormatRef("application/pdf", representation="binary")
CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"

FAKE_RUNNER = """
import base64, json, os, sys, time
MODE = __MODE__
CAPABILITY = __CAPABILITY__
RECORD = __RECORD__
def emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.write("\\n")
if "--probe" in sys.argv:
    if MODE == "probe-sleep":
        time.sleep(10)
    elif MODE == "probe-wrong-protocol":
        emit({"protocol": 2, "capability": CAPABILITY, "ready": True})
    elif MODE == "probe-wrong-capability":
        emit({"protocol": 1, "capability": "render.other.pdf", "ready": True})
    elif MODE == "probe-not-ready":
        emit({"protocol": 1, "capability": CAPABILITY, "ready": False})
    elif MODE == "probe-garbage":
        sys.stdout.write("garbage")
    elif MODE == "probe-nonzero":
        sys.stderr.write("probe boom")
        raise SystemExit(3)
    else:
        emit({"protocol": 1, "capability": CAPABILITY, "ready": True, "version": "0-fake"})
else:
    data = sys.stdin.buffer.read()
    if MODE == "sleep":
        time.sleep(10)
    elif MODE == "flood":
        sys.stdout.buffer.write(b"x" * 8192)
        sys.stdout.buffer.flush()
    elif MODE == "nonzero":
        sys.stderr.write("runner boom\\n")
        raise SystemExit(3)
    elif MODE == "garbage":
        sys.stdout.write("not json\\n")
    elif MODE == "wrong-protocol":
        emit({"protocol": 2, "ok": True, "output": {"pdf": "JVBERi0="}})
    elif MODE == "error-conversion":
        emit({"protocol": 1, "ok": False, "error": {"code": "conversion-failed", "message": "fake conversion failed"}})
    elif MODE == "error-renderer":
        emit({"protocol": 1, "ok": False, "error": {"code": "renderer-unavailable", "message": "fake renderer missing"}})
    elif MODE == "bad-pdf":
        emit({"protocol": 1, "ok": True, "output": {"pdf": "!!!not-base64!!!"}})
    elif MODE == "missing-pdf":
        emit({"protocol": 1, "ok": True, "output": {}})
    elif MODE == "empty-pdf":
        emit({"protocol": 1, "ok": True, "output": {"pdf": ""}})
    else:
        request = json.loads(data.decode("utf-8"))
        with open(RECORD, "w", encoding="utf-8") as stream:
            json.dump({"argv": sys.argv, "environment": dict(os.environ), "request": request}, stream)
        emit({"protocol": 1, "ok": True, "output": {"pdf": base64.b64encode(b"%PDF-1.7 fake runner").decode("ascii")}})
"""


def write_fake_runner_root(tmp_path: Path, *, mode: str = "ok"):
    """Write a fake ``pyxsd_catalog.runners`` package recording its request."""
    root = tmp_path / "fake-src"
    package = root / "pyxsd_catalog" / "runners"
    package.mkdir(parents=True, exist_ok=True)
    (root / "pyxsd_catalog" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    record = tmp_path / "recorded.json"
    for name, capability in (
        ("weasyprint", WEASY_CAPABILITY),
        ("reportlab", REPORTLAB_CAPABILITY),
    ):
        text = (
            FAKE_RUNNER.replace("__MODE__", repr(mode))
            .replace("__CAPABILITY__", repr(capability))
            .replace("__RECORD__", repr(str(record)))
        )
        (package / f"{name}.py").write_text(text, encoding="utf-8")
    # Same-size rewrites within one wall-clock second would reuse stale
    # timestamp-validated bytecode; drop caches from earlier invocations.
    for cache in root.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    return root, record


def legacy_invoice_package(*, xhtml=XHTML_BYTES, css=CSS_BYTES):
    """The legacy ``@1`` invoice package, composed by the catalog adapter.

    Its retained tree is parsed from the serialized primary, so package
    inspection accepts the snapshot every WeasyPrint transport requires.
    """
    stylesheet = SimpleNamespace(
        read_bytes=lambda: css,
        source="package:test:styles/invoice.css",
        digest=sha256(css).hexdigest(),
    )
    source = PipelineDocument(
        (
            PipelineResource.from_bytes(
                "invoice.xhtml",
                xhtml,
                media_type="application/xhtml+xml",
                origin=SourceRef("invoice"),
            ).to_xdm(),
        ),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("invoice")),
    )
    record = SimpleNamespace(
        provider=CatalogId.parse(f"{NS}/provider/xhtml-resources@formula-1"),
        revision="1",
        settings={},
    )
    transform = xhtml_adapter.XhtmlResourcesProvider().transform(
        record, resources={"stylesheet": stylesheet}, context=ProviderExecutionContext()
    )
    return transform.transform(TransformInput(source, {}, {}), AdapterContext("compose"))


INVOICE_PACKAGE = legacy_invoice_package()
INVOICE_PRIMARY = INVOICE_PACKAGE.resources.get("invoice.xhtml").read_bytes()


def package_document():
    """The legacy XHTML package document carrying XHTML and CSS bag members."""
    return INVOICE_PACKAGE


def bound_invoice_document(root: dict) -> Document:
    document = Document(None, None, None, DocumentReport())
    document.to_dict = lambda typed=False, _root=root: _root  # type: ignore[method-assign]
    return document


def invoice_root() -> dict:
    return {
        f"{{{CBC}}}ID": "INV-42",
        f"{{{CAC}}}LegalMonetaryTotal": {
            f"{{{CBC}}}PayableAmount": "336.9",
        },
    }


def ubl_binding(document: Document) -> BindingView:
    return BindingView(name="ubl", value=document, validity=Validity.VALID, source_action="ubl-xsd")


def ubl_pipeline_document() -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(b"<Invoice/>"),),
        FormatRef("application/xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("ubl-invoice")),
    )


def provider_stub(provider_id: str, *, revision="1"):
    return SimpleNamespace(provider=CatalogId.parse(provider_id), revision=revision, settings={})


def runner_context(**overrides):
    values = {"transport": "runner", "paths": {"runner-python": sys.executable}}
    values.update(overrides)
    return ProviderExecutionContext(**values)


def run_adapter_transform(transform, document, bindings=None, action_id="runner-action"):
    return transform.transform(
        TransformInput(document, bindings or {}, {}), AdapterContext(action_id)
    )


# ---------------------------------------------------------------------------
# 1. Runner protocol v1
# ---------------------------------------------------------------------------


def _protocol():
    from pyxsd_catalog.runners import _protocol as protocol

    return protocol


def _request_bytes(**overrides) -> bytes:
    request = {"protocol": 1, "capability": WEASY_CAPABILITY, "input": {"xhtml": "eA=="}}
    request.update(overrides)
    return json.dumps(request).encode("utf-8")


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"", "invalid-request"),
        (b"not json", "invalid-request"),
        (b'{"protocol": 1, "protocol": 1, "capability": "x", "input": {}}', "invalid-request"),
        (b'{"protocol": 1, "capability": "x", "input": {"a": 1, "a": 2}}', "invalid-request"),
        (b"[1, 2]", "invalid-request"),
        (b'"text"', "invalid-request"),
        (b"42", "invalid-request"),
        (b"null", "invalid-request"),
        (b'{"protocol": 1, "capability": "x"}', "invalid-request"),
        (b'{"protocol": 1, "input": {}}', "invalid-request"),
        (b'{"capability": "x", "input": {}}', "invalid-request"),
        (b'{"protocol": 1, "capability": "x", "input": {}, "extra": 1}', "invalid-request"),
        (b'{"protocol": 2, "capability": "x", "input": {}}', "protocol-mismatch"),
        (b'{"protocol": "1", "capability": "x", "input": {}}', "protocol-mismatch"),
        (b'{"protocol": true, "capability": "x", "input": {}}', "protocol-mismatch"),
        (b'{"protocol": 1.0, "capability": "x", "input": {}}', "protocol-mismatch"),
        (b'{"protocol": 1, "capability": "", "input": {}}', "invalid-request"),
        (b'{"protocol": 1, "capability": "  ", "input": {}}', "invalid-request"),
        (b'{"protocol": 1, "capability": 7, "input": {}}', "invalid-request"),
        (b'{"protocol": 1, "capability": "x", "input": []}', "invalid-request"),
        (b'{"protocol": 1, "capability": "x", "input": null}', "invalid-request"),
        (b'{"protocol": 1, "capability": "x", "input": {}} trailing', "invalid-request"),
        (b"\xff\xfe{}", "invalid-request"),
    ],
)
def test_read_request_rejects_malformed(raw, code):
    protocol = _protocol()
    with pytest.raises(protocol.ProtocolError) as caught:
        protocol.read_request(io.BytesIO(raw))
    assert str(caught.value) == code
    assert isinstance(caught.value, ValueError)


def test_read_request_accepts_valid_and_trailing_whitespace():
    protocol = _protocol()
    request = protocol.read_request(io.BytesIO(_request_bytes() + b" \n\t"))
    assert request == {"protocol": 1, "capability": WEASY_CAPABILITY, "input": {"xhtml": "eA=="}}
    assert protocol.PROTOCOL == 1
    assert protocol.MAX_REQUEST_BYTES == 64 * 1024 * 1024
    assert protocol.MAX_REPLY_BYTES == 64 * 1024 * 1024


class _DripStream:
    """A stream whose reads return at most three bytes at a time."""

    def __init__(self, data: bytes):
        self._data = data
        self._position = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._data[self._position : self._position + 3]
        self._position += len(chunk)
        return chunk


def test_read_request_handles_short_reads():
    protocol = _protocol()
    request = protocol.read_request(_DripStream(_request_bytes()))
    assert request["capability"] == WEASY_CAPABILITY


def test_read_request_rejects_oversized_input():
    protocol = _protocol()
    oversized = b"x" * (protocol.MAX_REQUEST_BYTES + 1)
    with pytest.raises(protocol.ProtocolError, match="request-too-large"):
        protocol.read_request(io.BytesIO(oversized))


def test_write_reply_is_canonical_with_final_newline():
    protocol = _protocol()
    stream = io.BytesIO()
    protocol.write_reply(stream, {"b": 1, "a": {"pdf": "x"}, "ok": True})
    assert stream.getvalue() == b'{"a":{"pdf":"x"},"b":1,"ok":true}\n'


def test_write_reply_rejects_oversized_reply_without_writing():
    protocol = _protocol()
    stream = io.BytesIO()
    with pytest.raises(protocol.ProtocolError, match="reply-too-large"):
        protocol.write_reply(stream, {"data": "x" * protocol.MAX_REPLY_BYTES})
    assert stream.getvalue() == b""


def test_write_reply_rejects_non_serializable_values():
    protocol = _protocol()
    with pytest.raises(TypeError):
        protocol.write_reply(io.BytesIO(), {"value": object()})


def test_error_reply_shape():
    protocol = _protocol()
    assert protocol.error_reply("invalid-request", "bad input") == {
        "protocol": 1,
        "ok": False,
        "error": {"code": "invalid-request", "message": "bad input"},
    }


# ---------------------------------------------------------------------------
# 2. Runner modules with fake renderers
# ---------------------------------------------------------------------------


class FakeHTML:
    """A ``weasyprint.HTML`` stand-in recording construction and fetches."""

    pdf = b"%PDF-fake"
    error = None
    fetch_urls: tuple[str, ...] = ()
    swallow_fetch_error = False

    def __init__(self, *, string, base_url, url_fetcher):
        self.string = string
        self.base_url = base_url
        self.url_fetcher = url_fetcher
        self.responses = []
        self.info = None
        FakeHTML.instances.append(self)

    instances: ClassVar[list[FakeHTML]] = []

    def write_pdf(self, finisher=None):
        for url in self.fetch_urls:
            try:
                self.responses.append(self.url_fetcher(url))
            except BaseException:
                if not self.swallow_fetch_error:
                    raise
        if self.error is not None:
            raise self.error
        info = {"Producer": "WeasyPrint 0-fake", "Title": "Invoice INV-42"}
        if finisher is not None:
            finisher(self, SimpleNamespace(info=info))
        self.info = info
        return self.pdf


class FakeResponse:
    def __init__(self, url, body, headers):
        self.url = url
        self.body = body
        self.headers = headers


def weasy_request(**input_overrides):
    """A version-1 runner request carrying the legacy invoice package."""
    payload = {
        "document_uri": "invoice.xhtml",
        "base_uri": PACKAGE_BASE_URI,
        "xhtml": base64.b64encode(INVOICE_PRIMARY).decode("ascii"),
        "sha256": sha256(INVOICE_PRIMARY).hexdigest(),
        "resources": [
            {
                "uri": "invoice.xhtml",
                "media_type": "application/xhtml+xml",
                "data": base64.b64encode(INVOICE_PRIMARY).decode("ascii"),
            },
            {
                "uri": "styles/invoice.css",
                "media_type": "text/css",
                "data": base64.b64encode(CSS_BYTES).decode("ascii"),
            },
        ],
    }
    payload.update(input_overrides)
    return {"protocol": 1, "capability": WEASY_CAPABILITY, "input": payload}


def serialization_failure(*args, **kwargs):
    """Stand in for package inspection when the retained tree cannot serialize."""
    raise XhtmlPackageError("cannot serialize strict XHTML") from XsltSerializationError(
        "boom", code="SERE0023"
    )


def _weasy_runner(monkeypatch, *, response_factory=None, **fake_overrides):
    from pyxsd_catalog.runners import weasyprint as runner

    FakeHTML.instances = []
    FakeHTML.pdf = b"%PDF-fake"
    FakeHTML.error = None
    FakeHTML.fetch_urls = ()
    FakeHTML.swallow_fetch_error = False
    for name, value in fake_overrides.items():
        setattr(FakeHTML, name, value)
    monkeypatch.setattr(runner, "_load_renderer", lambda: (FakeHTML, response_factory))
    return runner


def test_weasyprint_runner_render_fetches_supplied_resources_only(monkeypatch):
    runner = _weasy_runner(monkeypatch, fetch_urls=("styles/invoice.css",))
    pdf = runner.render(weasy_request())
    assert pdf == b"%PDF-fake"
    (html,) = FakeHTML.instances
    # The renderer receives the request's verified primary bytes unchanged.
    assert html.info == {"Title": "Invoice INV-42"}
    assert html.string == INVOICE_PRIMARY
    assert html.string.startswith(b"\xef\xbb\xbf<!DOCTYPE html>")
    assert html.base_url == PACKAGE_BASE_URI
    (response,) = html.responses
    assert response["string"] == CSS_BYTES
    assert response["mime_type"] == "text/css"
    assert response["redirected_url"] == f"{PACKAGE_BASE_URI.rsplit('/', 1)[0]}/styles/invoice.css"


def test_weasyprint_runner_render_uses_response_factory(monkeypatch):
    runner = _weasy_runner(
        monkeypatch, response_factory=FakeResponse, fetch_urls=("styles/invoice.css",)
    )
    assert runner.render(weasy_request()) == b"%PDF-fake"
    (response,) = FakeHTML.instances[0].responses
    assert isinstance(response, FakeResponse)
    assert response.body == CSS_BYTES
    assert response.headers == {"Content-Type": "text/css"}


def test_weasyprint_runner_render_denies_missing_resources(monkeypatch):
    runner = _weasy_runner(monkeypatch, fetch_urls=("missing.css",))
    with pytest.raises(Exception) as caught:
        runner.render(weasy_request())
    from pyxsd_catalog.runners._protocol import ProtocolError

    assert isinstance(caught.value, ProtocolError)
    assert str(caught.value) == "conversion-failed"


def test_weasyprint_runner_render_reports_swallowed_fetch_failure(monkeypatch):
    runner = _weasy_runner(
        monkeypatch,
        fetch_urls=("missing.css", "also-missing.css"),
        swallow_fetch_error=True,
    )
    from pyxsd_catalog.runners._protocol import ProtocolError

    with pytest.raises(ProtocolError, match="conversion-failed"):
        runner.render(weasy_request())


@pytest.mark.parametrize("pdf", [b"", "text", None, b"not-a-pdf"])
def test_weasyprint_runner_render_rejects_bad_pdf(monkeypatch, pdf):
    runner = _weasy_runner(monkeypatch, pdf=pdf)
    from pyxsd_catalog.runners._protocol import ProtocolError

    with pytest.raises(ProtocolError, match="conversion-failed"):
        runner.render(weasy_request())


def test_weasyprint_runner_render_wraps_renderer_errors(monkeypatch):
    runner = _weasy_runner(monkeypatch, error=RuntimeError("layout exploded"))
    from pyxsd_catalog.runners._protocol import ProtocolError

    with pytest.raises(ProtocolError, match="conversion-failed") as caught:
        runner.render(weasy_request())
    assert isinstance(caught.value.__cause__, RuntimeError)


def test_weasyprint_runner_render_reports_unavailable_renderer(monkeypatch):
    runner = _weasy_runner(monkeypatch)

    def unavailable():
        raise ImportError("no weasyprint")

    monkeypatch.setattr(runner, "_load_renderer", unavailable)
    from pyxsd_catalog.runners._protocol import ProtocolError

    with pytest.raises(ProtocolError, match="renderer-unavailable"):
        runner.render(weasy_request())


@pytest.mark.parametrize(
    ("bad_request", "code"),
    [
        (["not", "a", "mapping"], "invalid-request"),
        ({"protocol": 1, "capability": "other.pdf", "input": {}}, "protocol-mismatch"),
        ({"protocol": 1, "capability": WEASY_CAPABILITY}, "invalid-request"),
        ({"protocol": 1, "capability": WEASY_CAPABILITY, "input": []}, "invalid-request"),
        (weasy_request(xhtml=7), "invalid-request"),
        (weasy_request(xhtml="!!!"), "invalid-request"),
        (weasy_request(resources="nope"), "invalid-request"),
        (weasy_request(resources=["nope"]), "invalid-request"),
        (weasy_request(resources=[{"data": "eA=="}]), "invalid-request"),
        (weasy_request(resources=[{"uri": 7, "data": "eA=="}]), "invalid-request"),
        (weasy_request(resources=[{"uri": "a.css"}]), "invalid-request"),
        (weasy_request(resources=[{"uri": "a.css", "data": "!!!"}]), "invalid-request"),
        (
            weasy_request(resources=[{"uri": "a.css", "data": "eA==", "media_type": 7}]),
            "invalid-request",
        ),
        (weasy_request(resources=[{"uri": "/absolute.css", "data": "eA=="}]), "invalid-request"),
        # The primary member, logical base, and digest must agree with the bytes.
        (weasy_request(document_uri=None), "invalid-request"),
        (weasy_request(document_uri=7), "invalid-request"),
        (weasy_request(document_uri="other.xhtml"), "invalid-request"),
        (weasy_request(base_uri=None), "invalid-request"),
        (weasy_request(base_uri=""), "invalid-request"),
        (weasy_request(sha256=None), "invalid-request"),
        (weasy_request(sha256="0" * 64), "invalid-request"),
        (weasy_request(resources=weasy_request()["input"]["resources"][1:]), "invalid-request"),
        (
            weasy_request(
                resources=[
                    {"uri": "a.css", "data": "eA=="},
                    {"uri": "a.css", "data": "eQ=="},
                ]
            ),
            "invalid-request",
        ),
    ],
)
def test_weasyprint_runner_render_rejects_bad_requests(monkeypatch, bad_request, code):
    runner = _weasy_runner(monkeypatch)
    from pyxsd_catalog.runners._protocol import ProtocolError

    with pytest.raises(ProtocolError) as caught:
        runner.render(bad_request)
    assert str(caught.value) == code


def test_weasyprint_runner_probe_ready_and_unready(monkeypatch):
    runner = _weasy_runner(monkeypatch)
    monkeypatch.setattr(runner, "version", lambda name: "62.3")
    assert runner.probe() == {
        "protocol": 1,
        "capability": WEASY_CAPABILITY,
        "ready": True,
        "version": "62.3",
    }
    assert FakeHTML.instances == []  # a probe never converts

    from importlib.metadata import PackageNotFoundError

    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(runner, "version", missing)
    assert runner.probe() == {
        "protocol": 1,
        "capability": WEASY_CAPABILITY,
        "ready": True,
    }
    monkeypatch.setattr(runner, "version", lambda name: " ")
    assert "version" not in runner.probe()

    def unavailable():
        raise OSError("native library missing")

    monkeypatch.setattr(runner, "_load_renderer", unavailable)
    assert runner.probe() == {
        "protocol": 1,
        "capability": WEASY_CAPABILITY,
        "ready": False,
    }


def reportlab_request(facts=None):
    return {
        "protocol": 1,
        "capability": REPORTLAB_CAPABILITY,
        "input": {"facts": {"id": "INV-42"} if facts is None else facts},
    }


def test_reportlab_runner_render_uses_shared_facts_path(monkeypatch):
    from pyxsd_catalog.runners import reportlab as runner

    seen = {}

    def fake_render(facts):
        seen["facts"] = facts
        return b"%PDF-fake-reportlab"

    monkeypatch.setattr(runner, "render_facts_pdf_bytes", fake_render)
    assert runner.render(reportlab_request()) == b"%PDF-fake-reportlab"
    assert seen["facts"] == {"id": "INV-42"}


@pytest.mark.parametrize(
    ("bad_request", "code"),
    [
        (["not", "a", "mapping"], "invalid-request"),
        ({"protocol": 1, "capability": "other.pdf", "input": {}}, "protocol-mismatch"),
        ({"protocol": 1, "capability": REPORTLAB_CAPABILITY}, "invalid-request"),
        (reportlab_request(facts=[]), "invalid-request"),
        (
            {"protocol": 1, "capability": REPORTLAB_CAPABILITY, "input": {"facts": None}},
            "invalid-request",
        ),
        ({"protocol": 1, "capability": REPORTLAB_CAPABILITY, "input": {}}, "invalid-request"),
    ],
)
def test_reportlab_runner_render_rejects_bad_requests(monkeypatch, bad_request, code):
    from pyxsd_catalog.runners import reportlab as runner
    from pyxsd_catalog.runners._protocol import ProtocolError

    monkeypatch.setattr(runner, "render_facts_pdf_bytes", lambda facts: b"%PDF")
    with pytest.raises(ProtocolError) as caught:
        runner.render(bad_request)
    assert str(caught.value) == code


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ImportError("no reportlab"), "renderer-unavailable"),
        (OSError("native library missing"), "renderer-unavailable"),
        (RuntimeError("layout exploded"), "conversion-failed"),
    ],
)
def test_reportlab_runner_render_maps_renderer_errors(monkeypatch, error, code):
    from pyxsd_catalog.runners import reportlab as runner
    from pyxsd_catalog.runners._protocol import ProtocolError

    def fail(facts):
        raise error

    monkeypatch.setattr(runner, "render_facts_pdf_bytes", fail)
    with pytest.raises(ProtocolError) as caught:
        runner.render(reportlab_request())
    assert str(caught.value) == code
    assert caught.value.__cause__ is error


def test_reportlab_runner_render_passes_through_protocol_errors(monkeypatch):
    from pyxsd_catalog.runners import reportlab as runner
    from pyxsd_catalog.runners._protocol import ProtocolError

    failure = ProtocolError("conversion-failed")

    def fail(facts):
        raise failure

    monkeypatch.setattr(runner, "render_facts_pdf_bytes", fail)
    with pytest.raises(ProtocolError) as caught:
        runner.render(reportlab_request())
    assert caught.value is failure


def test_reportlab_runner_probe_ready_and_unready(monkeypatch):
    from pyxsd_catalog.runners import reportlab as runner

    converted = []
    monkeypatch.setattr(runner, "_load_reportlab", lambda: SimpleNamespace())
    monkeypatch.setattr(runner, "render_facts_pdf_bytes", lambda facts: converted.append(facts))
    monkeypatch.setattr(runner, "version", lambda name: "4.5.1")
    assert runner.probe() == {
        "protocol": 1,
        "capability": REPORTLAB_CAPABILITY,
        "ready": True,
        "version": "4.5.1",
    }
    assert converted == []

    from importlib.metadata import PackageNotFoundError

    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(runner, "version", missing)
    assert runner.probe() == {
        "protocol": 1,
        "capability": REPORTLAB_CAPABILITY,
        "ready": True,
    }

    def unavailable():
        raise ImportError("no reportlab")

    monkeypatch.setattr(runner, "_load_reportlab", unavailable)
    assert runner.probe() == {
        "protocol": 1,
        "capability": REPORTLAB_CAPABILITY,
        "ready": False,
    }


def test_runner_modules_import_without_renderers():
    # In a fresh interpreter, importing the runner packages must not import
    # either renderer (both are imported lazily, on probe/render).
    script = (
        "import sys\n"
        "import pyxsd_catalog.runners.reportlab, pyxsd_catalog.runners.weasyprint\n"
        "print('weasyprint' in sys.modules, 'reportlab' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False False"


# ---------------------------------------------------------------------------
# Runner main() plumbing (stdin/stdout, error replies, exit codes)
# ---------------------------------------------------------------------------


class _BrokenStream:
    def write(self, data):
        raise OSError("stdout closed")


def _run_main(monkeypatch, module, argv, *, stdin_data=b"", broken_stdout=False):
    output = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(stdin_data)))
    monkeypatch.setattr(
        sys, "stdout", SimpleNamespace(buffer=_BrokenStream() if broken_stdout else output)
    )
    result = module.main(argv) if argv is not None else module.main()
    return result, output.getvalue()


def _runner_modules():
    from pyxsd_catalog.runners import reportlab, weasyprint

    return [weasyprint, reportlab]


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
def test_runner_main_probe(monkeypatch, module):
    monkeypatch.setattr(
        module, "probe", lambda: {"protocol": 1, "capability": module.CAPABILITY, "ready": True}
    )
    code, out = _run_main(monkeypatch, module, ["--probe"])
    assert code == 0
    assert json.loads(out) == {
        "capability": module.CAPABILITY,
        "protocol": 1,
        "ready": True,
    }
    assert out.endswith(b"\n")


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
def test_runner_main_probe_unwritable_returns_two(monkeypatch, module):
    monkeypatch.setattr(module, "probe", lambda: {"protocol": 1, "ready": True})
    code, _out = _run_main(monkeypatch, module, ["--probe"], broken_stdout=True)
    assert code == 2


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
def test_runner_main_conversion_success(monkeypatch, module):
    monkeypatch.setattr(module, "render", lambda request: b"%PDF-main")
    request = {"protocol": 1, "capability": module.CAPABILITY, "input": {}}
    code, out = _run_main(monkeypatch, module, [], stdin_data=json.dumps(request).encode("utf-8"))
    assert code == 0
    reply = json.loads(out)
    assert reply["protocol"] == 1 and reply["ok"] is True
    assert base64.b64decode(reply["output"]["pdf"]) == b"%PDF-main"


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
def test_runner_main_protocol_error_reply(monkeypatch, module):
    monkeypatch.setattr(module, "render", lambda request: b"%PDF")  # never reached
    code, out = _run_main(monkeypatch, module, [], stdin_data=b"garbage")
    assert code == 0
    reply = json.loads(out)
    assert reply["ok"] is False
    assert reply["error"]["code"] == "invalid-request"


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
def test_runner_main_render_protocol_error_reply(monkeypatch, module):
    from pyxsd_catalog.runners._protocol import ProtocolError

    def fail(request):
        raise ProtocolError("protocol-mismatch")

    monkeypatch.setattr(module, "render", fail)
    request = {"protocol": 1, "capability": module.CAPABILITY, "input": {}}
    code, out = _run_main(monkeypatch, module, [], stdin_data=json.dumps(request).encode("utf-8"))
    assert code == 0
    assert json.loads(out)["error"]["code"] == "protocol-mismatch"


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
def test_runner_main_render_failure_is_conversion_failed(monkeypatch, module):
    def fail(request):
        raise RuntimeError("boom")

    monkeypatch.setattr(module, "render", fail)
    request = {"protocol": 1, "capability": module.CAPABILITY, "input": {}}
    code, out = _run_main(monkeypatch, module, [], stdin_data=json.dumps(request).encode("utf-8"))
    assert code == 0
    assert json.loads(out)["error"]["code"] == "conversion-failed"


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
@pytest.mark.parametrize(
    "scenario",
    ["success", "protocol-error", "render-error", "unknown-args"],
    ids=["success", "protocol-error", "render-error", "unknown-args"],
)
def test_runner_main_unwritable_reply_returns_two(monkeypatch, module, scenario):
    from pyxsd_catalog.runners._protocol import ProtocolError

    request = {"protocol": 1, "capability": module.CAPABILITY, "input": {}}
    if scenario == "success":
        monkeypatch.setattr(module, "render", lambda req: b"%PDF")
        argv, stdin_data = [], json.dumps(request).encode("utf-8")
    elif scenario == "protocol-error":
        argv, stdin_data = [], b"garbage"
    elif scenario == "render-error":

        def fail(req):
            raise ProtocolError("invalid-request")

        monkeypatch.setattr(module, "render", fail)
        argv, stdin_data = [], json.dumps(request).encode("utf-8")
    else:
        argv, stdin_data = ["--bogus"], b""
    code, _out = _run_main(monkeypatch, module, argv, stdin_data=stdin_data, broken_stdout=True)
    assert code == 2


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
def test_runner_main_unknown_args_reply(monkeypatch, module):
    called = []
    monkeypatch.setattr(module, "render", lambda request: called.append(request))
    code, out = _run_main(monkeypatch, module, ["--bogus"])
    assert code == 0
    assert called == []
    assert json.loads(out)["error"]["code"] == "invalid-request"


@pytest.mark.parametrize("module", _runner_modules(), ids=["weasyprint", "reportlab"])
def test_runner_main_default_argv_uses_sys_argv(monkeypatch, module):
    monkeypatch.setattr(
        module, "probe", lambda: {"protocol": 1, "capability": module.CAPABILITY, "ready": False}
    )
    monkeypatch.setattr(sys, "argv", ["pyxsd_catalog.runners", "--probe"])
    code, out = _run_main(monkeypatch, module, None)
    assert code == 0
    assert json.loads(out)["ready"] is False


# ---------------------------------------------------------------------------
# 3. supports_transport matrices
# ---------------------------------------------------------------------------


def test_core_supports_transport_context_threading():
    class TwoArg:
        def supports_transport(self, transport, policy):
            return transport == "in-process"

    class ThreeArg:
        def supports_transport(self, transport, policy, context=None):
            return context is not None and getattr(context, "marker", None) == "ctx"

    class VarArgs:
        def supports_transport(self, transport, policy, *args):
            return bool(args) and getattr(args[0], "marker", None) == "ctx"

    class NonBool:
        def supports_transport(self, transport, policy, context=None):
            return 1

    class RaisingSignature:
        @property
        def __signature__(self):
            raise ValueError("no signature")

        def __call__(self, transport, policy):
            return transport == "in-process"

    class RaisingCallable:
        supports_transport = RaisingSignature()

    context = SimpleNamespace(marker="ctx")
    assert _supports_transport(TwoArg(), "in-process", None, context) is True
    assert _supports_transport(TwoArg(), "runner", None, context) is False
    assert _supports_transport(TwoArg(), "in-process", None) is True
    assert _supports_transport(ThreeArg(), "runner", None, context) is True
    assert _supports_transport(ThreeArg(), "runner", None) is False
    assert _supports_transport(VarArgs(), "runner", None, context) is True
    assert _supports_transport(NonBool(), "runner", None, context) is False
    assert _supports_transport(RaisingCallable(), "in-process", None, context) is True
    assert _supports_transport(object(), "in-process", None, context) is False
    assert (
        _supports_transport(SimpleNamespace(supports_transport=True), "in-process", None, context)
        is False
    )


@pytest.mark.parametrize("present", [True, False])
def test_weasyprint_supports_in_process_requires_importable(monkeypatch, present):
    provider = weasy_adapter.WeasyPrintProvider()
    monkeypatch.setattr(weasy_adapter, "find_spec", lambda name: object() if present else None)
    assert provider.supports_transport("in-process", None) is present
    assert provider.supports_transport("in-process", object()) is present


def test_weasyprint_supports_in_process_find_spec_failure(monkeypatch):
    def broken(name):
        raise ValueError("spec is None")

    monkeypatch.setattr(weasy_adapter, "find_spec", broken)
    assert weasy_adapter.WeasyPrintProvider().supports_transport("in-process", None) is False


@pytest.mark.parametrize("present", [True, False])
def test_reportlab_supports_in_process_requires_importable(monkeypatch, present):
    provider = reportlab_adapter.ReportLabProvider()
    monkeypatch.setattr(reportlab_adapter, "find_spec", lambda name: object() if present else None)
    assert provider.supports_transport("in-process", None) is present


def test_reportlab_supports_in_process_find_spec_failure(monkeypatch):
    def broken(name):
        raise ValueError("spec is None")

    monkeypatch.setattr(reportlab_adapter, "find_spec", broken)
    assert reportlab_adapter.ReportLabProvider().supports_transport("in-process", None) is False


@pytest.mark.parametrize(
    ("adapter_module", "provider_type"),
    [
        (weasy_adapter, weasy_adapter.WeasyPrintProvider),
        (reportlab_adapter, reportlab_adapter.ReportLabProvider),
    ],
    ids=["weasyprint", "reportlab"],
)
@pytest.mark.parametrize("transport", ["cli", "http", "", "runner "])
def test_supports_transport_rejects_cli_and_unknown(adapter_module, provider_type, transport):
    # "cli" is False in this slice: the WeasyPrint confinement profile is
    # Task 9b-2 and ReportLab has no CLI.
    assert provider_type().supports_transport(transport, None) is False


def _supports_matrix(adapter_module, provider_type, monkeypatch, tmp_path, mode="ok"):
    root, _record = write_fake_runner_root(tmp_path, mode=mode)
    monkeypatch.setattr(adapter_module, "_runner_package_root", lambda: root)
    return provider_type()


@pytest.mark.parametrize(
    ("adapter_module", "provider_type", "provider_id"),
    [
        (weasy_adapter, weasy_adapter.WeasyPrintProvider, WEASY_PROVIDER_ID),
        (reportlab_adapter, reportlab_adapter.ReportLabProvider, REPORTLAB_PROVIDER_ID),
    ],
    ids=["weasyprint", "reportlab"],
)
def test_supports_transport_runner_context_forms(
    adapter_module, provider_type, provider_id, monkeypatch, tmp_path
):
    provider = _supports_matrix(adapter_module, provider_type, monkeypatch, tmp_path)
    probe_context = ProviderContext(
        CatalogId.parse(provider_id), {"runner-python": sys.executable}, (), {}, 5.0, "supports"
    )
    assert provider.supports_transport("runner", None, probe_context) is True
    assert provider.supports_transport("runner", None, runner_context()) is True
    assert (
        provider.supports_transport(
            "runner", None, {"paths": {"runner-python": sys.executable}, "environment": {}}
        )
        is True
    )
    assert (
        provider.supports_transport(
            "runner", None, {"environment": {"PYXSD_RUNNER_PYTHON": sys.executable}}
        )
        is True
    )
    assert (
        provider.supports_transport(
            "runner", None, SimpleNamespace(paths={"runner-python": sys.executable}, environment={})
        )
        is True
    )
    # No context, empty context, and context without interpreter tables.
    assert provider.supports_transport("runner", None) is False
    assert provider.supports_transport("runner", None, None) is False
    assert provider.supports_transport("runner", None, object()) is False
    assert provider.supports_transport("runner", None, {}) is False
    assert (
        provider.supports_transport("runner", None, SimpleNamespace(paths=None, environment=None))
        is False
    )
    # Paths take precedence over environment, even when the path is unusable.
    assert (
        provider.supports_transport(
            "runner",
            None,
            {
                "paths": {"runner-python": "relative/python"},
                "environment": {"PYXSD_RUNNER_PYTHON": sys.executable},
            },
        )
        is False
    )
    assert (
        provider.supports_transport(
            "runner", None, {"paths": {"runner-python": 7}, "environment": {}}
        )
        is False
    )
    assert (
        provider.supports_transport(
            "runner", None, {"environment": {"PYXSD_RUNNER_PYTHON": "relative/python"}}
        )
        is False
    )


def _probe_context(provider_id=WEASY_PROVIDER_ID, paths=None, environment=None):
    return ProviderContext(
        CatalogId.parse(provider_id), paths or {}, (), environment or {}, 5.0, "probe"
    )


def test_weasyprint_probe_unavailable_without_renderer_or_transport(monkeypatch):
    def missing():
        raise ImportError("no weasyprint")

    monkeypatch.setattr(weasy_adapter, "_load_renderer", missing)
    result = weasy_adapter.WeasyPrintProvider().probe(_probe_context())
    assert result.available is False
    assert result.capabilities == frozenset()
    assert result.remediation is not None
    assert result.remediation.summary.startswith("Use a Python environment with WeasyPrint")


def test_weasyprint_probe_available_via_configured_runner(monkeypatch, tmp_path):
    def missing():
        raise ImportError("no weasyprint")

    monkeypatch.setattr(weasy_adapter, "_load_renderer", missing)
    provider = _supports_matrix(
        weasy_adapter, weasy_adapter.WeasyPrintProvider, monkeypatch, tmp_path
    )
    result = provider.probe(_probe_context(paths={"runner-python": sys.executable}))
    assert result.available is True
    assert result.capabilities == frozenset({WEASY_CAPABILITY})
    assert result.remediation is None


def test_weasyprint_probe_available_via_configured_cli(monkeypatch, tmp_path):
    def missing():
        raise ImportError("no weasyprint")

    monkeypatch.setattr(weasy_adapter, "_load_renderer", missing)
    _calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    result = weasy_adapter.WeasyPrintProvider().probe(
        _probe_context(paths={"weasyprint-cli": str(cli)})
    )
    assert result.available is True
    assert result.capabilities == frozenset({WEASY_CAPABILITY})
    assert result.remediation is None


def test_weasyprint_probe_available_when_renderer_loads(monkeypatch):
    monkeypatch.setattr(weasy_adapter, "_load_renderer", lambda: (object(), None))
    result = weasy_adapter.WeasyPrintProvider().probe(_probe_context())
    assert result.available is True
    assert result.capabilities == frozenset({WEASY_CAPABILITY})


@pytest.mark.parametrize(
    "error",
    [ImportError("no reportlab"), PackageNotFoundError("reportlab")],
    ids=["import-error", "package-not-found"],
)
@pytest.mark.parametrize("location", ["paths", "environment"])
def test_reportlab_probe_available_via_configured_runner(monkeypatch, tmp_path, error, location):
    def missing():
        raise error

    monkeypatch.setattr(reportlab_adapter, "_load_reportlab", missing)
    provider = _supports_matrix(
        reportlab_adapter, reportlab_adapter.ReportLabProvider, monkeypatch, tmp_path
    )
    if location == "paths":
        context = _probe_context(REPORTLAB_PROVIDER_ID, paths={"runner-python": sys.executable})
    else:
        context = _probe_context(
            REPORTLAB_PROVIDER_ID, environment={"PYXSD_RUNNER_PYTHON": sys.executable}
        )
    result = provider.probe(context)
    assert result.available is True
    assert result.capabilities == frozenset({REPORTLAB_CAPABILITY})
    assert result.remediation is None
    assert provider.supports_transport("runner", None, context) is True


def test_reportlab_probe_available_via_runner_returns_registry_adapter(
    catalog, monkeypatch, tmp_path
):
    def missing():
        raise ImportError("no reportlab")

    monkeypatch.setattr(reportlab_adapter, "_load_reportlab", missing)
    root, _record = write_fake_runner_root(tmp_path)
    monkeypatch.setattr(reportlab_adapter, "_runner_package_root", lambda: root)
    from pyxsd.providers import ProviderRegistry

    providers = ProviderRegistry(catalog=catalog)
    providers.configure(REPORTLAB_PROVIDER_ID, paths={"runner-python": sys.executable})
    probe = providers.probe(REPORTLAB_PROVIDER_ID)
    assert probe.available is True
    assert REPORTLAB_CAPABILITY in probe.capabilities
    # The registry hands the adapter to execution only when its probe reports
    # the capability available; a runner-only provider must pass that gate.
    _probe, _context, adapter = providers._execution_snapshot(
        REPORTLAB_PROVIDER_ID, REPORTLAB_CAPABILITY
    )
    assert adapter is not None


def test_reportlab_probe_unavailable_when_runner_not_ready(monkeypatch, tmp_path):
    def missing():
        raise ImportError("no reportlab")

    monkeypatch.setattr(reportlab_adapter, "_load_reportlab", missing)
    provider = _supports_matrix(
        reportlab_adapter,
        reportlab_adapter.ReportLabProvider,
        monkeypatch,
        tmp_path,
        mode="probe-not-ready",
    )
    context = _probe_context(REPORTLAB_PROVIDER_ID, paths={"runner-python": sys.executable})
    result = provider.probe(context)
    assert result.available is False
    assert result.capabilities == frozenset()
    assert result.remediation is not None
    assert "pyxsd-catalog[reportlab]" in result.remediation.summary
    assert "ImportError" in result.details["error"]


def test_load_renderer_suppresses_import_banner_stdout(monkeypatch, tmp_path, capsys):
    # WeasyPrint prints a banner to stdout when native libraries are
    # missing; the adapter must keep stdout clean for caller protocols.
    fake = tmp_path / "weasyprint.py"
    fake.write_text(
        "print('WeasyPrint could not import some external libraries.')\nclass HTML:\n    pass\n",
        encoding="utf-8",
    )
    for name in [
        key for key in sys.modules if key == "weasyprint" or key.startswith("weasyprint.")
    ]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    html, response = weasy_adapter._load_renderer()
    assert html.__name__ == "HTML"
    assert response is None
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("adapter_module", "provider_type"),
    [
        (weasy_adapter, weasy_adapter.WeasyPrintProvider),
        (reportlab_adapter, reportlab_adapter.ReportLabProvider),
    ],
    ids=["weasyprint", "reportlab"],
)
@pytest.mark.parametrize(
    "mode",
    [
        "probe-wrong-protocol",
        "probe-wrong-capability",
        "probe-not-ready",
        "probe-garbage",
        "probe-nonzero",
    ],
)
def test_supports_transport_runner_probe_failures(
    adapter_module, provider_type, monkeypatch, tmp_path, mode
):
    provider = _supports_matrix(adapter_module, provider_type, monkeypatch, tmp_path, mode=mode)
    assert provider.supports_transport("runner", None, runner_context()) is False


@pytest.mark.parametrize(
    ("adapter_module", "provider_type"),
    [
        (weasy_adapter, weasy_adapter.WeasyPrintProvider),
        (reportlab_adapter, reportlab_adapter.ReportLabProvider),
    ],
    ids=["weasyprint", "reportlab"],
)
def test_supports_transport_runner_probe_timeout(
    adapter_module, provider_type, monkeypatch, tmp_path
):
    provider = _supports_matrix(
        adapter_module, provider_type, monkeypatch, tmp_path, mode="probe-sleep"
    )
    monkeypatch.setattr(adapter_module, "_PROBE_TIMEOUT_SECONDS", 0.3)
    assert provider.supports_transport("runner", None, runner_context()) is False


@pytest.mark.parametrize(
    ("adapter_module", "provider_type"),
    [
        (weasy_adapter, weasy_adapter.WeasyPrintProvider),
        (reportlab_adapter, reportlab_adapter.ReportLabProvider),
    ],
    ids=["weasyprint", "reportlab"],
)
def test_supports_transport_runner_missing_interpreter(
    adapter_module, provider_type, monkeypatch, tmp_path
):
    provider = _supports_matrix(adapter_module, provider_type, monkeypatch, tmp_path)
    context = runner_context(paths={"runner-python": "/nonexistent/pyxsd-runner-python"})
    assert provider.supports_transport("runner", None, context) is False


# ---------------------------------------------------------------------------
# 4-5. Runner transform preparation and run_local integration / error mapping
# ---------------------------------------------------------------------------


def _weasy_runner_transform(monkeypatch, tmp_path, *, mode="ok", **context_overrides):
    root, record = write_fake_runner_root(tmp_path, mode=mode)
    monkeypatch.setattr(weasy_adapter, "_runner_package_root", lambda: root)
    provider = weasy_adapter.WeasyPrintProvider()
    transform = provider.transform(
        provider_stub(WEASY_PROVIDER_ID),
        resources={},
        context=runner_context(**context_overrides),
    )
    return transform, record


def _reportlab_runner_transform(monkeypatch, tmp_path, *, mode="ok", **context_overrides):
    root, record = write_fake_runner_root(tmp_path, mode=mode)
    monkeypatch.setattr(reportlab_adapter, "_runner_package_root", lambda: root)
    provider = reportlab_adapter.ReportLabProvider()
    transform = provider.transform(
        provider_stub(REPORTLAB_PROVIDER_ID),
        resources={},
        context=runner_context(**context_overrides),
    )
    return transform, record


@pytest.mark.parametrize(
    "adapter_module", [weasy_adapter, reportlab_adapter], ids=["weasyprint", "reportlab"]
)
def test_runner_environment_platform_keys(adapter_module, monkeypatch):
    monkeypatch.setattr(adapter_module.sys, "platform", "linux")
    linux_env = adapter_module._runner_environment()
    assert set(linux_env) == {"PYTHONPATH", "PYTHONUTF8", "PATH"}
    monkeypatch.setattr(adapter_module.sys, "platform", "darwin")
    darwin_env = adapter_module._runner_environment()
    assert darwin_env["DYLD_FALLBACK_LIBRARY_PATH"] == os.pathsep.join(
        ("/opt/homebrew/lib", "/usr/local/lib")
    )


def test_weasyprint_runner_transform_sends_exact_xhtml_and_css(monkeypatch, tmp_path):
    transform, record = _weasy_runner_transform(monkeypatch, tmp_path)
    result = run_adapter_transform(transform, package_document())
    assert result.format == PDF_FORMAT_REF
    assert base64.b64decode(result.xdm[0].lexical) == b"%PDF-1.7 fake runner"
    assert result.provenance.action_id == "runner-action"

    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["argv"][0].endswith("pyxsd_catalog/runners/weasyprint.py")
    request = recorded["request"]
    assert request["protocol"] == 1
    assert request["capability"] == WEASY_CAPABILITY

    # The request carries the inspected package exactly: its primary bytes
    # are the legacy snapshot, not an independent serialization of the tree.
    payload = request["input"]
    assert set(payload) == {"document_uri", "base_uri", "xhtml", "sha256", "resources"}
    assert payload["document_uri"] == "invoice.xhtml"
    assert payload["base_uri"] == PACKAGE_BASE_URI
    assert base64.b64decode(payload["xhtml"]) == INVOICE_PRIMARY
    assert payload["sha256"] == sha256(INVOICE_PRIMARY).hexdigest()
    resources = {item["uri"]: item for item in payload["resources"]}
    assert base64.b64decode(resources["invoice.xhtml"]["data"]) == INVOICE_PRIMARY
    assert resources["invoice.xhtml"]["media_type"] == "application/xhtml+xml"
    assert base64.b64decode(resources["styles/invoice.css"]["data"]) == CSS_BYTES
    assert resources["styles/invoice.css"]["media_type"] == "text/css"

    environment = recorded["environment"]
    runtime_keys = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert set(environment) - runtime_keys <= {
        "PYTHONPATH",
        "PYTHONUTF8",
        "PATH",
        "DYLD_FALLBACK_LIBRARY_PATH",
    }
    assert {"PYTHONPATH", "PYTHONUTF8", "PATH"} <= set(environment)
    assert environment["PYTHONPATH"] == str(tmp_path / "fake-src")
    assert environment["PYTHONUTF8"] == "1"
    assert environment["PATH"]
    if sys.platform == "darwin":
        assert environment["DYLD_FALLBACK_LIBRARY_PATH"] == os.pathsep.join(
            ("/opt/homebrew/lib", "/usr/local/lib")
        )
    else:
        assert "DYLD_FALLBACK_LIBRARY_PATH" not in environment


def test_reportlab_runner_transform_sends_exact_facts(monkeypatch, tmp_path):
    transform, record = _reportlab_runner_transform(monkeypatch, tmp_path)
    document = ubl_pipeline_document()
    result = run_adapter_transform(
        transform, document, bindings={"ubl": ubl_binding(bound_invoice_document(invoice_root()))}
    )
    assert result.format == PDF_FORMAT_REF
    assert base64.b64decode(result.xdm[0].lexical) == b"%PDF-1.7 fake runner"

    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["argv"][0].endswith("pyxsd_catalog/runners/reportlab.py")
    request = recorded["request"]
    assert request["capability"] == REPORTLAB_CAPABILITY
    facts = request["input"]["facts"]
    assert facts["id"] == "INV-42"
    assert facts["totals"]["payable"] == "336.9"


def _fake_reportlab_renderer():
    class FakeTemplate:
        def __init__(self, buffer, **kwargs):
            self.buffer = buffer
            self.kwargs = kwargs

        def build(self, story):
            self.buffer.write(b"%PDF-facts")

    return SimpleNamespace(
        colors=SimpleNamespace(HexColor=lambda value: value),
        ta_left="LEFT",
        a4="A4",
        paragraph_style=lambda *a, **kw: SimpleNamespace(),
        sample_styles=lambda: {"Title": {}, "Normal": {}, "Heading2": {}},
        mm=1,
        paragraph=lambda *a: SimpleNamespace(),
        simple_doc_template=FakeTemplate,
        spacer=lambda *a: SimpleNamespace(),
        table=lambda *a, **kw: SimpleNamespace(setStyle=lambda style: None),
        table_style=lambda commands: commands,
    )


def test_reportlab_in_process_paths_share_facts_layout(monkeypatch):
    # render_pdf_bytes (document path) and ReportLabTransform both route
    # through the shared facts renderer used by the runner.
    renderer = _fake_reportlab_renderer()
    monkeypatch.setattr(reportlab_adapter, "_load_reportlab", lambda: renderer)
    document = bound_invoice_document(invoice_root())
    assert reportlab_adapter.render_pdf_bytes(document) == b"%PDF-facts"
    transform = reportlab_adapter.ReportLabTransform(renderer=renderer)
    result = run_adapter_transform(
        transform,
        ubl_pipeline_document(),
        bindings={"ubl": ubl_binding(document)},
    )
    assert base64.b64decode(result.xdm[0].lexical) == b"%PDF-facts"


def test_weasyprint_in_process_transform_and_shape_guard(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    FakeHTML.instances = []
    FakeHTML.pdf = b"%PDF-inprocess"
    FakeHTML.error = None
    FakeHTML.fetch_urls = ()
    FakeHTML.swallow_fetch_error = False
    transform = weasy_adapter.WeasyPrintTransform(
        html_factory=FakeHTML,
        fetcher=weasy_adapter.PolicyUrlFetcher(resource_bag=package_document().resources),
    )
    result = run_adapter_transform(transform, package_document())
    assert base64.b64decode(result.xdm[0].lexical) == b"%PDF-inprocess"
    # The renderer's generator marker is removed in flight; document
    # metadata stays.
    assert FakeHTML.instances[-1].info == {"Title": "Invoice INV-42"}

    runner_transform, record = _weasy_runner_transform(monkeypatch, tmp_path)
    multi_node_document = PipelineDocument(
        (XdmDocument.parse(XHTML_BYTES), XdmDocument.parse(XHTML_BYTES)),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("invoice")),
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(runner_transform, multi_node_document)
    assert caught.value.reason == "shape"
    assert not record.exists()


def test_reportlab_render_facts_pdf_bytes_shares_layout(monkeypatch):
    # The public helper accepts the JSON-safe facts the runner receives.
    calls = {}

    class FakeTemplate:
        def __init__(self, buffer, **kwargs):
            calls["kwargs"] = kwargs
            self.buffer = buffer

        def build(self, story):
            self.buffer.write(b"%PDF-facts")

    renderer = SimpleNamespace(
        colors=SimpleNamespace(HexColor=lambda value: value),
        ta_left="LEFT",
        a4="A4",
        paragraph_style=lambda *a, **kw: SimpleNamespace(),
        sample_styles=lambda: {"Title": {}, "Normal": {}, "Heading2": {}},
        mm=1,
        paragraph=lambda *a: SimpleNamespace(),
        simple_doc_template=FakeTemplate,
        spacer=lambda *a: SimpleNamespace(),
        table=lambda *a, **kw: SimpleNamespace(setStyle=lambda style: None),
        table_style=lambda commands: commands,
    )
    monkeypatch.setattr(reportlab_adapter, "_load_reportlab", lambda: renderer)
    facts = reportlab_adapter._invoice_facts(bound_invoice_document(invoice_root()))
    assert reportlab_adapter.render_facts_pdf_bytes(facts) == b"%PDF-facts"
    assert calls["kwargs"]["title"] == "Invoice INV-42"


@pytest.mark.parametrize(
    ("adapter_module", "provider_type", "provider_id"),
    [
        (weasy_adapter, weasy_adapter.WeasyPrintProvider, WEASY_PROVIDER_ID),
        (reportlab_adapter, reportlab_adapter.ReportLabProvider, REPORTLAB_PROVIDER_ID),
    ],
    ids=["weasyprint", "reportlab"],
)
@pytest.mark.parametrize("transport", ["cli", "http", "bogus"])
def test_transform_rejects_unsupported_transport_without_conversion(
    adapter_module, provider_type, provider_id, monkeypatch, tmp_path, transport
):
    root, record = write_fake_runner_root(tmp_path)
    monkeypatch.setattr(adapter_module, "_runner_package_root", lambda: root)
    context = ProviderExecutionContext(transport=transport, paths={"runner-python": sys.executable})
    with pytest.raises(CapabilityUnavailable) as caught:
        provider_type().transform(provider_stub(provider_id), resources={}, context=context)
    assert caught.value.capabilities
    assert not record.exists()


@pytest.mark.parametrize(
    ("adapter_module", "provider_type", "provider_id"),
    [
        (weasy_adapter, weasy_adapter.WeasyPrintProvider, WEASY_PROVIDER_ID),
        (reportlab_adapter, reportlab_adapter.ReportLabProvider, REPORTLAB_PROVIDER_ID),
    ],
    ids=["weasyprint", "reportlab"],
)
@pytest.mark.parametrize(
    "context",
    [
        ProviderExecutionContext(transport="runner"),
        ProviderExecutionContext(transport="runner", paths={"runner-python": "relative/python"}),
        ProviderExecutionContext(transport="runner", environment={"PYXSD_RUNNER_PYTHON": ""}),
    ],
)
def test_transform_runner_without_interpreter_is_unavailable(
    adapter_module, provider_type, provider_id, context
):
    with pytest.raises(CapabilityUnavailable):
        provider_type().transform(provider_stub(provider_id), resources={}, context=context)


@pytest.mark.parametrize(
    ("adapter_module", "provider_type", "provider_id"),
    [
        (weasy_adapter, weasy_adapter.WeasyPrintProvider, WEASY_PROVIDER_ID),
        (reportlab_adapter, reportlab_adapter.ReportLabProvider, REPORTLAB_PROVIDER_ID),
    ],
    ids=["weasyprint", "reportlab"],
)
def test_transform_runner_rejects_non_pdf_target(
    adapter_module, provider_type, provider_id, monkeypatch, tmp_path
):
    from pyxsd.pipeline.errors import AdapterExecutionError

    root, _record = write_fake_runner_root(tmp_path)
    monkeypatch.setattr(adapter_module, "_runner_package_root", lambda: root)
    context = ProviderExecutionContext(
        transport="runner",
        paths={"runner-python": sys.executable},
        output_format=FormatRef("text/plain", representation="xdm-document"),
    )
    with pytest.raises(AdapterExecutionError) as caught:
        provider_type().transform(provider_stub(provider_id), resources={}, context=context)
    assert caught.value.reason == "shape"


def test_weasyprint_runner_transform_rejects_non_xhtml_before_process(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    transform, record = _weasy_runner_transform(monkeypatch, tmp_path)
    document = PipelineDocument(
        (XdmDocument.parse(b"<root/>"),),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=DocumentProvenance(SourceRef("invoice")),
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, document)
    assert caught.value.reason == "shape"
    assert not record.exists()


def test_reportlab_runner_transform_requires_binding_before_process(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    transform, record = _reportlab_runner_transform(monkeypatch, tmp_path)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, ubl_pipeline_document())
    assert caught.value.reason == "view"
    assert not record.exists()


RUNNER_ERROR_SCENARIOS = [
    # (mode, exception type, message fragment)
    ("garbage", Exception, "malformed"),
    ("wrong-protocol", Exception, "protocol"),
    ("error-conversion", Exception, "conversion-failed"),
    ("bad-pdf", Exception, "base64"),
    ("missing-pdf", Exception, "pdf"),
    ("empty-pdf", Exception, "pdf"),
    ("nonzero", Exception, "runner boom"),
]


@pytest.mark.parametrize("mode,fragment", [(m, f) for m, _e, f in RUNNER_ERROR_SCENARIOS])
def test_weasyprint_runner_errors_map_without_fallback(monkeypatch, tmp_path, mode, fragment):
    from pyxsd.pipeline.errors import AdapterExecutionError

    transform, _record = _weasy_runner_transform(monkeypatch, tmp_path, mode=mode)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, package_document())
    assert fragment in str(caught.value)


@pytest.mark.parametrize("mode,fragment", [(m, f) for m, _e, f in RUNNER_ERROR_SCENARIOS])
def test_reportlab_runner_errors_map_without_fallback(monkeypatch, tmp_path, mode, fragment):
    from pyxsd.pipeline.errors import AdapterExecutionError

    transform, _record = _reportlab_runner_transform(monkeypatch, tmp_path, mode=mode)
    document = ubl_pipeline_document()
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(
            transform,
            document,
            bindings={"ubl": ubl_binding(bound_invoice_document(invoice_root()))},
        )
    assert fragment in str(caught.value)


@pytest.mark.parametrize(
    ("builder", "run"),
    [
        ("weasy", None),
        ("reportlab", None),
    ],
)
def test_runner_renderer_unavailable_reply_maps_to_capability(builder, run, monkeypatch, tmp_path):
    if builder == "weasy":
        transform, _record = _weasy_runner_transform(monkeypatch, tmp_path, mode="error-renderer")
        document, bindings = package_document(), {}
    else:
        transform, _record = _reportlab_runner_transform(
            monkeypatch, tmp_path, mode="error-renderer"
        )
        document = ubl_pipeline_document()
        bindings = {"ubl": ubl_binding(bound_invoice_document(invoice_root()))}
    with pytest.raises(CapabilityUnavailable) as caught:
        run_adapter_transform(transform, document, bindings=bindings)
    assert "fake renderer missing" in str(caught.value)


def test_weasyprint_runner_timeout_and_limit_map_without_fallback(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    transform, _record = _weasy_runner_transform(
        monkeypatch, tmp_path, mode="sleep", budgets={"runner_timeout_seconds": 0.3}
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, package_document())
    assert "timeout" in str(caught.value)

    transform, _record = _weasy_runner_transform(monkeypatch, tmp_path, mode="flood")
    monkeypatch.setattr(weasy_adapter, "_MAX_RUNNER_STDOUT_BYTES", 1024)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, package_document())
    assert "stdout" in str(caught.value)


def test_reportlab_runner_timeout_and_limit_map_without_fallback(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    bindings = {"ubl": ubl_binding(bound_invoice_document(invoice_root()))}
    transform, _record = _reportlab_runner_transform(
        monkeypatch, tmp_path, mode="sleep", budgets={"runner_timeout_seconds": 0.3}
    )
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, ubl_pipeline_document(), bindings=bindings)
    assert "timeout" in str(caught.value)

    transform, _record = _reportlab_runner_transform(monkeypatch, tmp_path, mode="flood")
    monkeypatch.setattr(reportlab_adapter, "_MAX_RUNNER_STDOUT_BYTES", 1024)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, ubl_pipeline_document(), bindings=bindings)
    assert "stdout" in str(caught.value)


@pytest.mark.parametrize(
    ("builder", "adapter_module"),
    [("weasy", weasy_adapter), ("reportlab", reportlab_adapter)],
)
def test_runner_missing_interpreter_file_maps_to_unavailable(
    builder, adapter_module, monkeypatch, tmp_path
):
    from pyxsd.pipeline.errors import AdapterExecutionError

    context = ProviderExecutionContext(
        transport="runner", paths={"runner-python": "/nonexistent/pyxsd-runner-python"}
    )
    # Preparation succeeds (absolute path); invocation surfaces the spawn error.
    if builder == "weasy":
        transform = weasy_adapter.WeasyPrintProvider().transform(
            provider_stub(WEASY_PROVIDER_ID), resources={}, context=context
        )
        document, bindings = package_document(), {}
    else:
        transform = reportlab_adapter.ReportLabProvider().transform(
            provider_stub(REPORTLAB_PROVIDER_ID), resources={}, context=context
        )
        document = ubl_pipeline_document()
        bindings = {"ubl": ubl_binding(bound_invoice_document(invoice_root()))}
    with pytest.raises((CapabilityUnavailable, AdapterExecutionError)):
        run_adapter_transform(transform, document, bindings=bindings)


def test_weasyprint_runner_serialization_failure_before_process(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    transform, record = _weasy_runner_transform(monkeypatch, tmp_path)

    monkeypatch.setattr(weasy_adapter, "inspect_xhtml_package", serialization_failure)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, package_document())
    assert caught.value.reason == "conversion"
    assert isinstance(caught.value.__cause__, XhtmlPackageError)
    assert not record.exists()


def test_weasyprint_runner_respects_input_budget(monkeypatch, tmp_path):
    from pyxsd.pipeline import ResourceLimitError

    transform, record = _weasy_runner_transform(
        monkeypatch, tmp_path, budgets={"max_input_bytes": 8}
    )
    with pytest.raises(ResourceLimitError):
        run_adapter_transform(transform, package_document())
    assert not record.exists()


def test_weasyprint_runner_respects_output_budget(monkeypatch, tmp_path):
    from pyxsd.pipeline import ResourceLimitError

    transform, _record = _weasy_runner_transform(
        monkeypatch, tmp_path, budgets={"max_output_bytes": 4}
    )
    with pytest.raises(ResourceLimitError):
        run_adapter_transform(transform, package_document())


@pytest.mark.parametrize(
    ("builder", "adapter_module"),
    [("weasy", weasy_adapter), ("reportlab", reportlab_adapter)],
)
def test_runner_request_encoding_failure_maps_to_adapter_error(
    builder, adapter_module, monkeypatch, tmp_path
):
    from pyxsd_catalog.runners._protocol import ProtocolError

    def deny(stream, reply):
        raise ProtocolError("reply-too-large")

    monkeypatch.setattr(adapter_module, "write_reply", deny)
    if builder == "weasy":
        transform, _record = _weasy_runner_transform(monkeypatch, tmp_path)
        document, bindings = package_document(), {}
    else:
        transform, _record = _reportlab_runner_transform(monkeypatch, tmp_path)
        document = ubl_pipeline_document()
        bindings = {"ubl": ubl_binding(bound_invoice_document(invoice_root()))}
    with pytest.raises(Exception) as caught:
        run_adapter_transform(transform, document, bindings=bindings)
    assert "could not be encoded" in str(caught.value)


@pytest.mark.parametrize(
    ("builder", "adapter_module"),
    [("weasy", weasy_adapter), ("reportlab", reportlab_adapter)],
)
def test_runner_invalid_timeout_budget_maps_to_adapter_error(
    builder, adapter_module, monkeypatch, tmp_path
):
    if builder == "weasy":
        transform, _record = _weasy_runner_transform(
            monkeypatch, tmp_path, budgets={"runner_timeout_seconds": "soon"}
        )
        document, bindings = package_document(), {}
    else:
        transform, _record = _reportlab_runner_transform(
            monkeypatch, tmp_path, budgets={"runner_timeout_seconds": "soon"}
        )
        document = ubl_pipeline_document()
        bindings = {"ubl": ubl_binding(bound_invoice_document(invoice_root()))}
    with pytest.raises(Exception) as caught:
        run_adapter_transform(transform, document, bindings=bindings)
    assert "invalid prepared runner timeout" in str(caught.value)


def test_reportlab_runner_facts_failure_maps_to_adapter_error(monkeypatch, tmp_path):
    transform, record = _reportlab_runner_transform(monkeypatch, tmp_path)
    broken = bound_invoice_document(invoice_root())

    def explode(typed=False):
        raise RuntimeError("facts exploded")

    broken.to_dict = explode  # type: ignore[method-assign]
    with pytest.raises(Exception) as caught:
        run_adapter_transform(
            transform,
            ubl_pipeline_document(),
            bindings={"ubl": ubl_binding(broken)},
        )
    assert "could not render" in str(caught.value)
    assert not record.exists()


def test_weasyprint_runner_rejects_a_document_without_a_bag(monkeypatch, tmp_path):
    # A bare XHTML document is not a package: no independent serialization
    # path exists, and the runner is never started.
    transform, record = _weasy_runner_transform(monkeypatch, tmp_path)
    document = PipelineDocument(
        (XdmDocument.parse(XHTML_BYTES),),
        FormatRef(
            "application/vnd.pyxsd.xhtml-package",
            catalog_id=f"{NS}/format/xhtml-package@1",
            representation="resource-package",
        ),
        provenance=DocumentProvenance(SourceRef("invoice", PACKAGE_BASE_URI)),
    )
    assert document.resources is None
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, document)
    assert caught.value.reason == "shape"
    assert "no resource bag; recompose the XHTML package" in str(caught.value)
    assert not record.exists()


# ---------------------------------------------------------------------------
# 6. Real prepared-runner proof (no skip: extras must be installed)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def runner_python():
    missing = [
        name for name in ("weasyprint", "reportlab") if importlib.util.find_spec(name) is None
    ]
    assert not missing, (
        f"prepared-runner proof needs the catalog extras in the test "
        f"environment (missing: {', '.join(missing)}); rerun with "
        "`uv run --extra xrechnung --with pytest --with <pyxsd-wheel> "
        "pytest tests/test_xrechnung_local_transports.py` from catalog/"
    )
    assert Path(sys.executable).is_absolute()
    return sys.executable


def _runner_providers(catalog, runner_python_executable):
    from pyxsd.pipeline.xslt import XsltProvider
    from pyxsd.providers import ProviderRegistry

    providers = ProviderRegistry(catalog=catalog)
    providers.register(catalog.get(f"{NS}/provider/xslt@builtin-1"), XsltProvider)
    providers.configure(WEASY_PROVIDER_ID, paths={"runner-python": runner_python_executable})
    providers.configure(REPORTLAB_PROVIDER_ID, paths={"runner-python": runner_python_executable})
    return providers


def test_real_reportlab_prepared_runner_route(catalog, assets, runner_python, monkeypatch):
    monkeypatch.setattr(reportlab_adapter, "find_spec", lambda name: None)
    providers = _runner_providers(catalog, runner_python)
    pipeline = make_pipeline(catalog, assets.store, providers=providers)
    document = invoice_document(assets.sample_xml)
    listed = pipeline.routes(
        document,
        PDF_FORMAT,
        source=UBL_FORMAT,
        formula=FORMULA,
        implementation=DIRECT_IMPLEMENTATION,
    )
    assert listed.available, [item.remediation for item in listed.blocked]
    (candidate,) = listed.available
    assert candidate.transport == "runner"
    result = pipeline.run_route(candidate, document)
    pdf = pdf_bytes(result)
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    assert "336.90" in pdf_text(pdf)
    assert result.provenance.transport == "runner"
    assert result.provenance.step_transports == ("runner",)
    assert result.provenance.implementation_id == DIRECT_IMPLEMENTATION


def test_real_weasyprint_prepared_runner_route(catalog, assets, runner_python, monkeypatch):
    monkeypatch.setattr(weasy_adapter, "find_spec", lambda name: None)
    providers = _runner_providers(catalog, runner_python)
    pipeline = make_pipeline(catalog, assets.store, providers=providers)
    document = invoice_document(assets.sample_xml)
    listed = pipeline.routes(
        document,
        PDF_FORMAT,
        source=UBL_FORMAT,
        formula=FORMULA,
        implementation=CHAINED_IMPLEMENTATION,
    )
    assert listed.available, [item.remediation for item in listed.blocked]
    (candidate,) = listed.available
    result = pipeline.run_route(candidate, document)
    pdf = pdf_bytes(result)
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    text = pdf_text(pdf)
    assert "336.9" in text
    assert "123456XX" in text
    # Composition steps stay in-process; the nested WeasyPrint step is the
    # prepared runner step.
    assert result.provenance.step_transports == ("in-process", "in-process", "runner")
    assert result.provenance.implementation_id == CHAINED_IMPLEMENTATION


# ---------------------------------------------------------------------------
# 7. Raw CLI transport: resolution, profiles, staging, errors (fake run_local)
# ---------------------------------------------------------------------------

FAKE_CLI_PDF = b"%PDF-1.7 fake cli"
INSIDE_CSS = b"@page { size: 10cm 10cm; margin: 0; } body { color: #111111; }"


def _write_executable(path: Path, *, executable: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return path


def _activate_staged_hook(workspace: Path, pdf: bytes | None = None) -> None:
    """Emulate the hooked renderer writing its activation token and PDF digest."""
    source = (workspace / ".pyxsd-cli-hook" / "sitecustomize.py").read_text(encoding="utf-8")
    match = re.search(r"activation=\('([^']+)', '([0-9a-f]+)'\)", source)
    assert match is not None
    lines = [match.group(2), sha256(pdf if pdf is not None else b"%PDF-1.7 fake").hexdigest()]
    (workspace / ".pyxsd-cli-hook" / "active").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _record_cli_run(
    calls, *, returncode=0, stderr=b"", output=FAKE_CLI_PDF, error=None, skip_hook=False
):
    """A fake ``run_local`` recording each confined invocation it receives."""

    def fake(spec, *, input, limits):
        workspace = spec.workspace
        if spec.input_mode == "file":
            # Emulate run_local's own file staging so staged paths are visible.
            (workspace / spec.input_name).write_bytes(input)
        files = {}
        modes = {}
        for path in sorted(workspace.rglob("*")):
            if path.is_file():
                relative = str(path.relative_to(workspace))
                files[relative] = path.read_bytes()
                modes[relative] = stat.S_IMODE(path.stat().st_mode)
        calls.append(
            {
                "spec": spec,
                "input": input,
                "limits": limits,
                "files": files,
                "modes": modes,
            }
        )
        if error is not None:
            raise error
        if "--version" in spec.argv:
            return ProcessResult(returncode, b"WeasyPrint version 0-fake\n", stderr)
        if not skip_hook:
            _activate_staged_hook(workspace, output)
        if output is not None:
            Path(spec.argv[-1]).write_bytes(output)
        return ProcessResult(returncode, b"", stderr)

    return fake


def _install_fake_cli(monkeypatch, tmp_path, **fake_kwargs):
    calls: list = []
    monkeypatch.setattr(cli_adapter, "run_local", _record_cli_run(calls, **fake_kwargs))
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: "/usr/bin/sandbox-exec")
    cli = _write_executable(tmp_path / "tools" / "weasyprint")
    return calls, cli


def _cli_provider_transform(
    cli, *, profile_file=None, budgets=None, extra_paths=None, environment=None
):
    paths = {"weasyprint-cli": str(cli)}
    if profile_file is not None:
        paths["weasyprint-sandbox-profile"] = str(profile_file)
    if extra_paths:
        paths.update(extra_paths)
    context = ProviderExecutionContext(
        transport="cli",
        paths=paths,
        environment=environment if environment is not None else {},
        budgets=budgets or {},
    )
    return weasy_adapter.WeasyPrintProvider().transform(
        provider_stub(WEASY_PROVIDER_ID), resources={}, context=context
    )


def _direct_cli_transform(cli, *, denied_roots=(), budgets=None, profile_file=None, path_env=None):
    return weasy_adapter.WeasyPrintCliTransform(
        cli=str(cli),
        profile_file=str(profile_file) if profile_file is not None else None,
        path_env=path_env,
        denied_roots=denied_roots,
        budgets=budgets or {},
    )


def _package_document_with_css(css: bytes):
    return legacy_invoice_package(css=css)


def _package_document_with_external_link(xhtml: bytes):
    """A legacy package whose document also links a stylesheet outside the bag."""
    return legacy_invoice_package(xhtml=xhtml, css=INSIDE_CSS)


def _bare_package_document(xhtml: bytes):
    """A package-format document without any bag; no transport accepts it."""
    return PipelineDocument(
        (XdmDocument.parse(xhtml),),
        FormatRef(
            "application/vnd.pyxsd.xhtml-package",
            catalog_id=f"{NS}/format/xhtml-package@1",
            representation="resource-package",
        ),
        provenance=DocumentProvenance(SourceRef("invoice", PACKAGE_BASE_URI)),
    )


def test_cli_resolution_paths_beat_environment_and_path(tmp_path):
    configured = _write_executable(tmp_path / "configured" / "weasyprint")
    via_env = _write_executable(tmp_path / "env" / "weasyprint")
    on_path = _write_executable(tmp_path / "path" / "weasyprint")
    assert cli_adapter.resolve_cli(
        {"weasyprint-cli": str(configured)},
        {"PYXSD_WEASYPRINT_CLI": str(via_env), "PATH": str(on_path.parent)},
    ) == str(configured)


def test_cli_resolution_environment_beats_path(tmp_path):
    via_env = _write_executable(tmp_path / "env" / "weasyprint")
    on_path = _write_executable(tmp_path / "path" / "weasyprint")
    assert cli_adapter.resolve_cli(
        {}, {"PYXSD_WEASYPRINT_CLI": str(via_env), "PATH": str(on_path.parent)}
    ) == str(via_env)


def test_cli_resolution_path_search(tmp_path):
    on_path = _write_executable(tmp_path / "path" / "weasyprint")
    assert cli_adapter.resolve_cli({}, {"PATH": str(on_path.parent)}) == str(on_path)


def test_cli_resolution_configured_invalid_blocks_fallback(tmp_path):
    via_env = _write_executable(tmp_path / "env" / "weasyprint")
    assert (
        cli_adapter.resolve_cli(
            {"weasyprint-cli": "relative/weasyprint"},
            {"PYXSD_WEASYPRINT_CLI": str(via_env)},
        )
        is None
    )


def test_cli_resolution_non_executable_and_missing(tmp_path):
    plain = _write_executable(tmp_path / "plain" / "weasyprint", executable=False)
    assert cli_adapter.resolve_cli({"weasyprint-cli": str(plain)}, {}) is None
    assert cli_adapter.resolve_cli({"weasyprint-cli": str(tmp_path / "missing")}, {}) is None
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    assert cli_adapter.resolve_cli({}, {"PATH": str(empty_bin)}) is None
    assert cli_adapter.resolve_cli({}, {"PATH": ""}) is None


def test_cli_resolution_non_string_values(tmp_path):
    assert cli_adapter.resolve_cli({"weasyprint-cli": 7}, {}) is None  # type: ignore[arg-type]
    assert cli_adapter.resolve_cli({}, {"PYXSD_WEASYPRINT_CLI": 7}) is None  # type: ignore[arg-type]
    assert cli_adapter.resolve_cli({}, {"PATH": 7}) is None  # type: ignore[arg-type]


def test_cli_resolution_never_uses_parent_path(tmp_path, monkeypatch):
    on_path = _write_executable(tmp_path / "path" / "weasyprint")
    monkeypatch.setenv("PATH", str(on_path.parent))
    assert cli_adapter.resolve_cli({}, {}) is None


def test_profile_file_resolution_and_missing(tmp_path):
    configured = tmp_path / "configured.sb"
    configured.write_text("(version 1)\n", encoding="utf-8")
    via_env = tmp_path / "env.sb"
    via_env.write_text("(version 1)\n", encoding="utf-8")
    assert cli_adapter.resolve_profile_file(
        {"weasyprint-sandbox-profile": str(configured)},
        {"PYXSD_WEASYPRINT_SANDBOX_PROFILE": str(via_env)},
    ) == str(configured)
    assert cli_adapter.resolve_profile_file(
        {}, {"PYXSD_WEASYPRINT_SANDBOX_PROFILE": str(via_env)}
    ) == str(via_env)
    assert cli_adapter.resolve_profile_file({}, {}) is None
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.resolve_profile_file(
            {"weasyprint-sandbox-profile": str(tmp_path / "missing.sb")}, {}
        )
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.resolve_profile_file({"weasyprint-sandbox-profile": 7}, {})  # type: ignore[arg-type]


def test_sandbox_exec_probe_variants(tmp_path, monkeypatch):
    executable = _write_executable(tmp_path / "sandbox-exec")
    monkeypatch.setattr(cli_adapter, "_SANDBOX_EXEC_PATH", str(executable))
    assert cli_adapter._sandbox_exec() == str(executable)
    executable.chmod(0o644)
    assert cli_adapter._sandbox_exec() is None
    monkeypatch.setattr(cli_adapter, "_SANDBOX_EXEC_PATH", str(tmp_path / "missing"))
    assert cli_adapter._sandbox_exec() is None


def test_check_confinement_darwin(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: "/usr/bin/sandbox-exec")
    assert cli_adapter.check_confinement(None, None) == ("sandbox-exec", "/usr/bin/sandbox-exec")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: None)
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.check_confinement(None, None)


def test_check_confinement_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "linux")
    bwrap = _write_executable(tmp_path / "bin" / "bwrap")
    assert cli_adapter.check_confinement(None, str(bwrap.parent)) == ("bwrap", str(bwrap))
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.check_confinement(str(tmp_path / "profile.sb"), str(bwrap.parent))
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.check_confinement(None, str(empty_bin))
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.check_confinement(None, None)


def test_check_confinement_unsupported_platform(monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "win32")
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.check_confinement(None, None)


def test_darwin_profile_text_exact():
    workspace = str(Path("/tmp/ws").resolve())
    denied = str(Path("/tmp/denied").resolve())
    text = cli_adapter.darwin_profile_text(Path("/tmp/ws"), ("/tmp/denied",))
    assert text == (
        "(version 1)\n"
        "(deny default)\n"
        "(allow process*)\n"
        "(allow sysctl-read)\n"
        f'(deny file-read* (subpath "{denied}"))\n'
        "(allow file-read*)\n"
        f'(allow file-write* (subpath "{workspace}"))\n'
        "(deny network*)\n"
    )
    without = cli_adapter.darwin_profile_text(Path("/tmp/ws"), ())
    assert "deny file-read" not in without
    escaped = cli_adapter.darwin_profile_text(Path("/tmp/ws"), ('/tmp/a"b', "/tmp/c\nd"))
    assert '\\"' in escaped
    assert "\\n" in escaped


def _darwin_profile(monkeypatch, *, denied_roots=(), profile_file=None):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: "/usr/bin/sandbox-exec")
    return cli_adapter.build_profile(
        workspace=Path("/tmp/ws"),
        denied_roots=denied_roots,
        profile_file=str(profile_file) if profile_file is not None else None,
        path_env=None,
    )


def test_build_profile_darwin_default(tmp_path, monkeypatch):
    profile = _darwin_profile(monkeypatch)
    assert profile.kind == "sandbox-exec"
    assert profile.argv_prefix[0] == "/usr/bin/sandbox-exec"
    assert profile.argv_prefix[1] == "-p"
    assert profile.argv_prefix[3] == "--"
    text = profile.argv_prefix[2]
    assert "(deny network*)" in text
    assert f'(allow file-write* (subpath "{Path("/tmp/ws").resolve()}"))' in text
    assert "deny file-read" not in text
    assert profile.network is False
    assert profile.write_roots == (str(Path("/tmp/ws").resolve()),)
    assert profile.denied_roots == ()
    denied = _darwin_profile(monkeypatch, denied_roots=("/tmp/denied",))
    assert (
        f'(deny file-read* (subpath "{Path("/tmp/denied").resolve()}"))' in (denied.argv_prefix[2])
    )
    assert denied.denied_roots == (str(Path("/tmp/denied").resolve()),)


def test_build_profile_darwin_supplied_substitutions(tmp_path, monkeypatch):
    profile_file = tmp_path / "custom.sb"
    profile_file.write_text(
        '(version 1)\n(allow file-write* (subpath "{workspace}"))\n'
        '(deny file-read* (subpath "{denied_root}"))\n(deny network*)\n',
        encoding="utf-8",
    )
    profile = _darwin_profile(monkeypatch, denied_roots=("/tmp/denied",), profile_file=profile_file)
    text = profile.argv_prefix[2]
    assert str(Path("/tmp/ws").resolve()) in text and "{workspace}" not in text
    assert str(Path("/tmp/denied").resolve()) in text and "{denied_root}" not in text
    without = _darwin_profile(monkeypatch, profile_file=profile_file)
    assert "{denied_root}" not in without.argv_prefix[2]
    assert '(subpath "")' in without.argv_prefix[2]


@pytest.mark.parametrize("content", [b"(version 1)\n(allow network*)\n", b"\xff\xfe garbage"])
def test_build_profile_darwin_supplied_rejected(tmp_path, monkeypatch, content):
    from pyxsd.pipeline.errors import AdapterExecutionError

    profile_file = tmp_path / "custom.sb"
    profile_file.write_bytes(content)
    with pytest.raises(AdapterExecutionError):
        _darwin_profile(monkeypatch, profile_file=profile_file)


def test_build_profile_darwin_supplied_missing_file(tmp_path, monkeypatch):
    from pyxsd.pipeline.errors import AdapterExecutionError

    with pytest.raises(AdapterExecutionError):
        _darwin_profile(monkeypatch, profile_file=tmp_path)  # a directory, not a file


def test_build_profile_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "linux")
    bwrap = _write_executable(tmp_path / "bin" / "bwrap")
    profile = cli_adapter.build_profile(
        workspace=Path("/tmp/ws"),
        denied_roots=("/tmp/denied",),
        profile_file=None,
        path_env=str(bwrap.parent),
    )
    assert profile.kind == "bwrap"
    assert profile.argv_prefix[0] == str(bwrap)
    assert "--unshare-net" in profile.argv_prefix
    assert "--tmpfs" in profile.argv_prefix
    assert str(Path("/tmp/denied").resolve()) in profile.argv_prefix
    assert "--bind" in profile.argv_prefix
    assert profile.network is False


def test_check_supplied_profile(tmp_path):
    ok = tmp_path / "ok.sb"
    ok.write_text("(version 1)\n(deny network*)\n", encoding="utf-8")
    assert cli_adapter.check_supplied_profile(str(ok)) is None
    bad = tmp_path / "bad.sb"
    bad.write_text("(allow network*)\n", encoding="utf-8")
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.check_supplied_profile(str(bad))
    binary = tmp_path / "binary.sb"
    binary.write_bytes(b"\xff\xfe")
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.check_supplied_profile(str(binary))
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.check_supplied_profile(str(tmp_path / "missing.sb"))


def test_environment_path_helper():
    assert cli_adapter.environment_path({"PATH": "/bin"}) == "/bin"
    assert cli_adapter.environment_path({}) is None
    assert cli_adapter.environment_path({"PATH": 7}) is None  # type: ignore[arg-type]


def _probe(monkeypatch, tmp_path, **fake_kwargs):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path, **fake_kwargs)
    result = cli_adapter.probe_cli(cli=str(cli), profile_file=None, path_env=None)
    return result, calls


def test_probe_cli_success(monkeypatch, tmp_path):
    result, calls = _probe(monkeypatch, tmp_path)
    assert result is True
    (call,) = calls
    spec = call["spec"]
    assert spec.executable == "/usr/bin/sandbox-exec"
    assert "--version" in spec.argv
    assert spec.argv[-1] == "--version"
    assert spec.enforcement == "sandbox-exec"
    assert call["input"] == b""
    assert set(spec.environment) == {
        "TMPDIR",
        "HOME",
        "XDG_CACHE_HOME",
        "LANG",
        "LC_ALL",
        "PYTHONIOENCODING",
    }


def test_probe_cli_nonzero_is_false(monkeypatch, tmp_path):
    result, calls = _probe(monkeypatch, tmp_path, returncode=2)
    assert result is False
    assert len(calls) == 1


def test_probe_cli_spawn_error_is_false(monkeypatch, tmp_path):
    result, calls = _probe(monkeypatch, tmp_path, error=ProcessSpawnError("cannot start"))
    assert result is False
    assert len(calls) == 1


def test_probe_cli_network_profile_is_false(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    profile_file = tmp_path / "network.sb"
    profile_file.write_text("(allow network*)\n", encoding="utf-8")
    assert (
        cli_adapter.probe_cli(cli=str(cli), profile_file=str(profile_file), path_env=None) is False
    )
    assert calls == []


@pytest.mark.parametrize(
    "uri",
    [
        "/abs.css",
        "../escape.css",
        "a/../../escape.css",
        "a/../b.css",
        "a\\b.css",
        "a\0b.css",
        "",
        "a//b.css",
        "a/./b.css",
        "https://example.invalid/a.css",
        ".pyxsd-weasyprint-cli",
        "output.pdf",
        ".pyxsd-cli-hook",
        ".pyxsd-cli-hook/sitecustomize.py",
        7,
    ],
)
@pytest.mark.parametrize("stage", ["resources", "primary"])
def test_stage_members_rejects_unsafe_uri(tmp_path, uri, stage):
    from pyxsd.pipeline.errors import AdapterExecutionError

    resource = SimpleNamespace(uri=uri, read_bytes=lambda: b"x")
    with pytest.raises(AdapterExecutionError, match="unsafe"):
        if stage == "resources":
            cli_adapter._stage_resources(tmp_path, [resource])
        else:
            cli_adapter._stage_primary(tmp_path, uri, b"<html/>")
    assert list(tmp_path.iterdir()) == []


def test_stage_primary_keeps_the_nested_member_path(tmp_path):
    staged = cli_adapter._stage_primary(tmp_path, "articles/guide/index.xhtml", b"<html/>")
    assert staged == tmp_path / "articles" / "guide" / "index.xhtml"
    assert staged.read_bytes() == b"<html/>"


def test_stage_resources_writes_relative_paths(tmp_path):
    resources = [
        SimpleNamespace(uri="a/b/c.css", read_bytes=lambda: b"nested"),
        SimpleNamespace(uri="top.css", read_bytes=lambda: b"top"),
    ]
    cli_adapter._stage_resources(tmp_path, resources)
    assert (tmp_path / "a" / "b" / "c.css").read_bytes() == b"nested"
    assert (tmp_path / "top.css").read_bytes() == b"top"


def test_write_wrapper_contents_and_mode(tmp_path):
    cli = _write_executable(tmp_path / "tools" / "weasyprint")
    wrapper = cli_adapter._write_wrapper(tmp_path, str(cli))
    assert wrapper.read_text(encoding="utf-8") == (
        "#!/bin/sh\n"
        "export DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib:/usr/local/lib\n"
        f'exec "{cli}" "$@"\n'
    )
    assert stat.S_IMODE(wrapper.stat().st_mode) == 0o700
    weird = cli_adapter._write_wrapper(tmp_path, '/tmp/a"b$c`d\\e')
    assert 'exec "/tmp/a\\"b\\$c\\`d\\\\e" "$@"' in weird.read_text(encoding="utf-8")


def test_cli_conversion_happy_path_staging(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _cli_provider_transform(cli)
    result = run_adapter_transform(transform, package_document())
    assert result.format == PDF_FORMAT_REF
    assert base64.b64decode(result.xdm[0].lexical) == FAKE_CLI_PDF
    assert result.provenance.action_id == "runner-action"

    (call,) = calls
    spec = call["spec"]
    workspace = spec.workspace
    staged = workspace / "invoice.xhtml"
    assert spec.executable == "/usr/bin/sandbox-exec"
    assert spec.argv[0] == "-p"
    profile_text = spec.argv[1]
    assert "(deny network*)" in profile_text
    assert f'(allow file-write* (subpath "{workspace.resolve()}"))' in profile_text
    assert spec.argv[2] == "--"
    assert spec.argv[3].endswith(".pyxsd-weasyprint-cli")
    # The CLI is invoked on the staged primary with that file's own URL as
    # its base; stdin carries nothing.
    assert spec.argv[4:] == ("--base-url", staged.as_uri(), str(staged), f"{workspace}/output.pdf")
    assert spec.input_mode == "stdin"
    assert spec.enforcement == "sandbox-exec"
    assert dict(spec.environment) == {
        "TMPDIR": str(workspace / "tmp"),
        "HOME": str(workspace / "home"),
        "XDG_CACHE_HOME": str(workspace / "cache"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(workspace / ".pyxsd-cli-hook"),
    }
    assert call["limits"].timeout_seconds == 60.0
    assert call["limits"].max_stdout_bytes == 1 << 20
    assert call["limits"].max_stderr_bytes == 1 << 20

    # The staged primary is the inspected package snapshot, byte for byte.
    assert call["input"] == b""
    assert call["files"]["invoice.xhtml"] == INVOICE_PRIMARY
    assert call["files"]["styles/invoice.css"] == CSS_BYTES
    # The CLI runtime hook is staged inside the workspace with the package.
    assert call["files"][".pyxsd-cli-hook/_cli_hook.py"] == (
        Path(cli_adapter.__file__).with_name("_cli_hook.py").read_bytes()
    )
    sitecustomize = call["files"][".pyxsd-cli-hook/sitecustomize.py"].decode("utf-8")
    assert "base_uri='https://pyxsd.invalid/invoice.xhtml'" in sitecustomize
    assert (
        "members={'invoice.xhtml': 'application/xhtml+xml', 'styles/invoice.css': 'text/css'}"
        in sitecustomize
    )
    assert f"workspace={str(workspace)!r}" in sitecustomize
    assert "raise SystemExit(1)" in sitecustomize
    assert call["modes"][".pyxsd-weasyprint-cli"] == 0o700
    assert call["files"][".pyxsd-weasyprint-cli"].decode("utf-8") == (
        "#!/bin/sh\n"
        "export DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib:/usr/local/lib\n"
        f'exec "{cli}" "$@"\n'
    )


def test_cli_conversion_fails_closed_without_hook_activation(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path, skip_hook=True)
    transform = _direct_cli_transform(cli)
    with pytest.raises(
        AdapterExecutionError, match="without activating the package hook"
    ) as caught:
        run_adapter_transform(transform, package_document())
    assert caught.value.reason == "conversion"
    assert len(calls) == 1


def test_cli_conversion_denied_root_in_profile(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    transform = _direct_cli_transform(cli, denied_roots=(str(outside),))
    run_adapter_transform(transform, package_document())
    (call,) = calls
    text = call["spec"].argv[1]
    assert f'(deny file-read* (subpath "{outside.resolve()}"))' in text
    assert "(deny network*)" in text
    assert call["spec"].enforcement == "sandbox-exec"


def test_cli_conversion_rejects_a_document_without_a_bag(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    # A bare XHTML document is not a package: nothing is staged or run.
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, _bare_package_document(XHTML_BYTES))
    assert caught.value.reason == "shape"
    assert "no resource bag; recompose the XHTML package" in str(caught.value)
    assert calls == []


def test_cli_reserved_origin_miss_never_stages_or_runs(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    # A reserved-origin reference the bag lacks is not an external fetch the
    # CLI could attempt: inspection rejects the package before staging.
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    xhtml = XHTML_BYTES.replace(
        b"</head>",
        b'<link rel="stylesheet" type="text/css" href="https://pyxsd.invalid/remote.css"/></head>',
    )
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, legacy_invoice_package(xhtml=xhtml))
    assert caught.value.reason == "shape"
    assert "missing package reference 'https://pyxsd.invalid/remote.css'" in str(caught.value)
    assert calls == []


def test_cli_conversion_nonzero_exit(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(
        monkeypatch, tmp_path, returncode=3, stderr=b"cli boom\n", output=None
    )
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, package_document())
    message = str(caught.value)
    assert "status 3" in message and "cli boom" in message
    assert "weasyprint-cli" in message
    assert len(calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        ProcessSpawnError("cannot start"),
        ProcessTimeoutError("too slow"),
        ProcessLimitError("too big"),
        ProcessCancelledError("stop"),
        LocalProcessError("generic failure"),
    ],
)
def test_cli_conversion_process_errors_no_retry(monkeypatch, tmp_path, error):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path, error=error)
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, package_document())
    assert str(error) in str(caught.value)
    assert len(calls) == 1


def test_cli_conversion_failed_load_stderr_fails(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(
        monkeypatch,
        tmp_path,
        stderr=b"ERROR: Failed to load stylesheet at file:///x.css: denied\n",
    )
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, package_document())
    assert "Failed to load" in str(caught.value)
    assert len(calls) == 1


def test_cli_conversion_benign_stderr_succeeds(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path, stderr=b"WARNING: benign font notice\n")
    transform = _direct_cli_transform(cli)
    result = run_adapter_transform(transform, package_document())
    assert base64.b64decode(result.xdm[0].lexical) == FAKE_CLI_PDF
    assert len(calls) == 1


def test_cli_conversion_missing_output(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path, output=None)
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError, match="no output"):
        run_adapter_transform(transform, package_document())
    assert len(calls) == 1


def test_cli_conversion_oversized_output(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path, output=b"%PDF-123456789")
    transform = _direct_cli_transform(cli, budgets={"max_output_bytes": 4})
    with pytest.raises(AdapterExecutionError, match="exceeds"):
        run_adapter_transform(transform, package_document())
    assert len(calls) == 1


@pytest.mark.parametrize("output", [b"not-a-pdf", b""])
def test_cli_conversion_bad_magic(monkeypatch, tmp_path, output):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path, output=output)
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError, match="%PDF"):
        run_adapter_transform(transform, package_document())
    assert len(calls) == 1


def test_cli_conversion_invalid_output_budget(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _direct_cli_transform(cli, budgets={"max_output_bytes": "many"})
    with pytest.raises(AdapterExecutionError, match="max_output_bytes"):
        run_adapter_transform(transform, package_document())
    # Rejected before invocation, like the timeout budget.
    assert calls == []


def test_cli_conversion_invalid_timeout_budget(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _direct_cli_transform(cli, budgets={"cli_timeout_seconds": "soon"})
    with pytest.raises(AdapterExecutionError, match="could not be prepared"):
        run_adapter_transform(transform, package_document())
    assert calls == []


def test_cli_conversion_timeout_budget_override(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _direct_cli_transform(cli, budgets={"cli_timeout_seconds": 7})
    run_adapter_transform(transform, package_document())
    (call,) = calls
    assert call["limits"].timeout_seconds == 7.0


def test_cli_conversion_relative_denied_root_rejected(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _direct_cli_transform(cli, denied_roots=("relative/outside",))
    with pytest.raises(AdapterExecutionError, match="could not be prepared"):
        run_adapter_transform(transform, package_document())
    assert calls == []


def test_cli_conversion_unsafe_resource_rejected_before_run(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    resource = SimpleNamespace(uri="../escape.css", read_bytes=lambda: b"x")
    with pytest.raises(AdapterExecutionError, match="unsafe"):
        cli_adapter.run_cli_conversion(
            cli=str(cli),
            profile_file=None,
            denied_roots=(),
            path_env=None,
            base_uri=PACKAGE_BASE_URI,
            document_uri="invoice.xhtml",
            document_media_type="application/xhtml+xml",
            xhtml=b"<html/>",
            resources=[resource],
            budgets={},
        )
    assert calls == []


def test_cli_conversion_staging_oserror_wrapped(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)

    def explode() -> bytes:
        raise OSError("disk gone")

    resource = SimpleNamespace(uri="a.css", read_bytes=explode)
    with pytest.raises(AdapterExecutionError, match="could not be prepared"):
        cli_adapter.run_cli_conversion(
            cli=str(cli),
            profile_file=None,
            denied_roots=(),
            path_env=None,
            base_uri=PACKAGE_BASE_URI,
            document_uri="invoice.xhtml",
            document_media_type="application/xhtml+xml",
            xhtml=b"<html/>",
            resources=[resource],
            budgets={},
        )
    assert calls == []


def test_cli_transform_rejects_non_xhtml_before_run(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _direct_cli_transform(cli)
    document = _bare_package_document(b"<root/>")
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, document)
    assert caught.value.reason == "shape"
    assert calls == []


def test_cli_transform_serialization_failure_before_run(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)

    monkeypatch.setattr(weasy_adapter, "inspect_xhtml_package", serialization_failure)
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, package_document())
    assert caught.value.reason == "conversion"
    assert isinstance(caught.value.__cause__, XhtmlPackageError)
    assert calls == []


def test_cli_transform_respects_input_budget(monkeypatch, tmp_path):
    from pyxsd.pipeline import ResourceLimitError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _direct_cli_transform(cli, budgets={"max_input_bytes": 8})
    with pytest.raises(ResourceLimitError):
        run_adapter_transform(transform, package_document())
    assert calls == []


def _cli_context(
    *, cli=None, profile_file=None, environment=None, budgets=None, output_format=None
):
    paths = {}
    if cli is not None:
        paths["weasyprint-cli"] = str(cli)
    if profile_file is not None:
        paths["weasyprint-sandbox-profile"] = str(profile_file)
    return ProviderExecutionContext(
        transport="cli",
        paths=paths,
        environment=environment or {},
        budgets=budgets or {},
        output_format=output_format,
    )


def test_cli_provider_rejects_non_pdf_target(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    _calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    context = _cli_context(
        cli=cli, output_format=FormatRef("text/plain", representation="xdm-document")
    )
    with pytest.raises(AdapterExecutionError) as caught:
        weasy_adapter.WeasyPrintProvider().transform(
            provider_stub(WEASY_PROVIDER_ID), resources={}, context=context
        )
    assert caught.value.reason == "shape"


def test_cli_provider_missing_cli_remediation(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    context = _cli_context(environment={"PATH": str(empty_bin)})
    with pytest.raises(CapabilityUnavailable) as caught:
        weasy_adapter.WeasyPrintProvider().transform(
            provider_stub(WEASY_PROVIDER_ID), resources={}, context=context
        )
    summary = caught.value.remediation.summary if caught.value.remediation else ""
    assert "weasyprint-cli" in summary
    assert "PYXSD_WEASYPRINT_CLI" in summary
    assert "PATH" in summary


def test_cli_provider_relative_cli_path_blocks_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    via_env = _write_executable(tmp_path / "env" / "weasyprint")
    context = ProviderExecutionContext(
        transport="cli",
        paths={"weasyprint-cli": "relative/weasyprint"},
        environment={"PYXSD_WEASYPRINT_CLI": str(via_env)},
    )
    with pytest.raises(CapabilityUnavailable):
        weasy_adapter.WeasyPrintProvider().transform(
            provider_stub(WEASY_PROVIDER_ID), resources={}, context=context
        )


def test_cli_provider_missing_profile_file(tmp_path, monkeypatch):
    cli = _write_executable(tmp_path / "tools" / "weasyprint")
    context = _cli_context(cli=cli, profile_file=tmp_path / "missing.sb")
    with pytest.raises(CapabilityUnavailable) as caught:
        weasy_adapter.WeasyPrintProvider().transform(
            provider_stub(WEASY_PROVIDER_ID), resources={}, context=context
        )
    summary = caught.value.remediation.summary if caught.value.remediation else ""
    assert "sandbox-profile" in summary or "PYXSD_WEASYPRINT_SANDBOX_PROFILE" in summary


def test_cli_provider_missing_sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: None)
    cli = _write_executable(tmp_path / "tools" / "weasyprint")
    with pytest.raises(CapabilityUnavailable):
        weasy_adapter.WeasyPrintProvider().transform(
            provider_stub(WEASY_PROVIDER_ID), resources={}, context=_cli_context(cli=cli)
        )


def test_cli_provider_network_profile_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "darwin")
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: "/usr/bin/sandbox-exec")
    profile_file = tmp_path / "network.sb"
    profile_file.write_text("(version 1)\n(allow network*)\n", encoding="utf-8")
    cli = _write_executable(tmp_path / "tools" / "weasyprint")
    with pytest.raises(CapabilityUnavailable):
        weasy_adapter.WeasyPrintProvider().transform(
            provider_stub(WEASY_PROVIDER_ID),
            resources={},
            context=_cli_context(cli=cli, profile_file=profile_file),
        )


def test_cli_provider_unsupported_platform(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "win32")
    cli = _write_executable(tmp_path / "tools" / "weasyprint")
    with pytest.raises(CapabilityUnavailable):
        weasy_adapter.WeasyPrintProvider().transform(
            provider_stub(WEASY_PROVIDER_ID), resources={}, context=_cli_context(cli=cli)
        )


def test_cli_supports_happy_path_and_cache(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    provider = weasy_adapter.WeasyPrintProvider()
    context = _cli_context(cli=cli)
    assert provider.supports_transport("cli", None, context) is True
    assert provider.supports_transport("cli", None, context) is True
    assert len(calls) == 1
    # A probe never converts: only --version runs reach the fake.
    assert all(call["spec"].argv[-1] == "--version" for call in calls)
    assert all(call["input"] == b"" for call in calls)
    # A different CLI is a different cache entry and probes again.
    other = _write_executable(tmp_path / "other" / "weasyprint")
    assert provider.supports_transport("cli", None, _cli_context(cli=other)) is True
    assert len(calls) == 2
    # Mapping and attribute contexts resolve the same configuration.
    assert (
        provider.supports_transport(
            "cli", None, {"paths": {"weasyprint-cli": str(cli)}, "environment": {}}
        )
        is True
    )
    assert (
        provider.supports_transport(
            "cli",
            None,
            SimpleNamespace(paths={"weasyprint-cli": str(cli)}, environment={}),
        )
        is True
    )
    assert len(calls) == 2


def test_cli_supports_missing_cli(monkeypatch, tmp_path):
    calls, _cli_path = _install_fake_cli(monkeypatch, tmp_path)
    provider = weasy_adapter.WeasyPrintProvider()
    assert provider.supports_transport("cli", None, _cli_context()) is False
    assert provider.supports_transport("cli", None) is False
    assert provider.supports_transport("cli", None, None) is False
    assert calls == []


def test_cli_supports_missing_profile(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    provider = weasy_adapter.WeasyPrintProvider()
    context = _cli_context(cli=cli, profile_file=tmp_path / "missing.sb")
    assert provider.supports_transport("cli", None, context) is False
    assert calls == []


def test_cli_supports_missing_sandbox(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    monkeypatch.setattr(cli_adapter, "_sandbox_exec", lambda: None)
    provider = weasy_adapter.WeasyPrintProvider()
    assert provider.supports_transport("cli", None, _cli_context(cli=cli)) is False
    assert calls == []


def test_cli_supports_network_profile(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    profile_file = tmp_path / "network.sb"
    profile_file.write_text("(allow network*)\n", encoding="utf-8")
    provider = weasy_adapter.WeasyPrintProvider()
    context = _cli_context(cli=cli, profile_file=profile_file)
    assert provider.supports_transport("cli", None, context) is False
    assert calls == []


def test_cli_supports_failed_probe_cached(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path, returncode=2)
    provider = weasy_adapter.WeasyPrintProvider()
    context = _cli_context(cli=cli)
    assert provider.supports_transport("cli", None, context) is False
    assert provider.supports_transport("cli", None, context) is False
    assert len(calls) == 1


def test_cli_supports_probe_spawn_error(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path, error=ProcessSpawnError("cannot start"))
    provider = weasy_adapter.WeasyPrintProvider()
    assert provider.supports_transport("cli", None, _cli_context(cli=cli)) is False
    assert len(calls) == 1


def test_cli_supports_linux_bwrap(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    monkeypatch.setattr(cli_adapter, "platform_name", lambda: "linux")
    bwrap = _write_executable(tmp_path / "bin" / "bwrap")
    provider = weasy_adapter.WeasyPrintProvider()
    context = _cli_context(cli=cli, environment={"PATH": str(bwrap.parent)})
    assert provider.supports_transport("cli", None, context) is True
    (call,) = calls
    assert call["spec"].executable == str(bwrap)
    assert call["spec"].enforcement == "bwrap"


# ---------------------------------------------------------------------------
# 8. Real darwin confinement proof (skipped only without sandbox-exec)
# ---------------------------------------------------------------------------

_REAL_CLI_SKIP = pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists(),
    reason="real confinement proof needs darwin sandbox-exec",
)


def _real_weasyprint_cli() -> str:
    found = shutil.which("weasyprint")
    assert found is not None, (
        "real CLI confinement proof needs the weasyprint executable on PATH; "
        "rerun the catalog suite in the provisioned environment"
        " (`uv run --extra xrechnung --with pytest --with <pyxsd-wheel> pytest ...`)"
    )
    return found


@_REAL_CLI_SKIP
def test_real_weasyprint_cli_allowed_asset():
    from pypdf import PdfReader

    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
    )
    result = run_adapter_transform(transform, _package_document_with_css(INSIDE_CSS))
    pdf = base64.b64decode(result.xdm[0].lexical)
    assert pdf.startswith(b"%PDF")
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    # @page size 10cm x 10cm from the workspace CSS was applied.
    assert abs(float(page.mediabox.width) - 283.4646) < 1.0
    assert abs(float(page.mediabox.height) - 283.4646) < 1.0
    assert "Invoice INV-42" in pdf_text(pdf)


@_REAL_CLI_SKIP
def test_real_weasyprint_cli_provider_route():
    cli = _real_weasyprint_cli()
    context = ProviderExecutionContext(transport="cli", paths={"weasyprint-cli": cli})
    transform = weasy_adapter.WeasyPrintProvider().transform(
        provider_stub(WEASY_PROVIDER_ID), resources={}, context=context
    )
    result = run_adapter_transform(transform, _package_document_with_css(INSIDE_CSS))
    pdf = base64.b64decode(result.xdm[0].lexical)
    assert pdf.startswith(b"%PDF")
    assert "Invoice INV-42" in pdf_text(pdf)


@_REAL_CLI_SKIP
def test_real_weasyprint_cli_supports_probe():
    provider = weasy_adapter.WeasyPrintProvider()
    context = ProviderExecutionContext(
        transport="cli", paths={"weasyprint-cli": _real_weasyprint_cli()}
    )
    assert provider.supports_transport("cli", None, context) is True


@_REAL_CLI_SKIP
def test_real_weasyprint_cli_denied_asset(tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.css"
    secret.write_text("@page { size: 20cm 20cm; margin: 0; }", encoding="utf-8")
    xhtml = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head>'
        b'<link rel="stylesheet" type="text/css" href="'
        + secret.as_uri().encode("ascii")
        + b'"/></head><body><p>Denied asset</p></body></html>'
    )
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(),
        profile_file=None,
        path_env=os.environ.get("PATH"),
        denied_roots=(str(outside.resolve()),),
    )
    # The package itself is complete; its document additionally links a
    # stylesheet at an absolute file URI that confinement denies.
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, _package_document_with_external_link(xhtml))
    assert "Failed to load" in str(caught.value)


@_REAL_CLI_SKIP
def test_real_weasyprint_cli_network_denied():
    from pyxsd.pipeline.errors import AdapterExecutionError

    xhtml = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head>'
        b'<link rel="stylesheet" type="text/css" '
        b'href="https://example.invalid/remote.css"/></head>'
        b"<body><p>Network asset</p></body></html>"
    )
    transform = weasy_adapter.WeasyPrintCliTransform(
        cli=_real_weasyprint_cli(), profile_file=None, path_env=os.environ.get("PATH")
    )
    # An external reference is reported by inspection but never fetched by
    # it; only the CLI tries, and the confinement profile denies the network.
    with pytest.raises(AdapterExecutionError) as caught:
        run_adapter_transform(transform, _package_document_with_external_link(xhtml))
    assert "Failed to load" in str(caught.value)


# ---------------------------------------------------------------------------
# 9. Review fixes: supplied-profile safeguards, precedence, budgets, probe
#    cache identity, canonical workspace and denied roots
# ---------------------------------------------------------------------------

SUPPLIED_NETWORK_BYPASSES = [
    "(version 1)\n(allow default)\n(deny network*)\n",
    "(version 1)\n(allow\n network*)\n(deny network*)\n",
    "(version 1)\n(allow file-read*)\n",
    "(version 1)\n(deny network-outbound)\n(deny network-inbound)\n",
    "(version 1)\n(allow network-bind)\n(deny network*)\n",
    "(version 1)\n(allow network*)\n(deny network*)\n",
    # SBPL comments are token separators: a comment between the keyword
    # and the operation (or before a rule) must not hide an allow rule.
    "(deny network*)(allow ; note\n network*)",
    "(allow default)(deny network*)(; note\nallow network*)",
    '(deny network*)\n; "quoted ; note\n(allow network*)\n',
]


@pytest.mark.parametrize("content", SUPPLIED_NETWORK_BYPASSES)
def test_supplied_profile_network_bypass_rejected_at_build(tmp_path, monkeypatch, content):
    from pyxsd.pipeline.errors import AdapterExecutionError

    profile_file = tmp_path / "bypass.sb"
    profile_file.write_text(content, encoding="utf-8")
    with pytest.raises(AdapterExecutionError, match="network"):
        _darwin_profile(monkeypatch, profile_file=profile_file)


@pytest.mark.parametrize("content", SUPPLIED_NETWORK_BYPASSES)
def test_supplied_profile_network_bypass_rejected_at_preparation(tmp_path, content):
    profile_file = tmp_path / "bypass.sb"
    profile_file.write_text(content, encoding="utf-8")
    with pytest.raises(CapabilityUnavailable, match="network"):
        cli_adapter.check_supplied_profile(str(profile_file))


def test_supplied_profile_placeholder_injection_rejected(tmp_path, monkeypatch):
    from pyxsd.pipeline.errors import AdapterExecutionError

    profile_file = tmp_path / "inject.sb"
    profile_file.write_text(
        '(deny file-read* (subpath "{denied_root}"))\n(deny network*)\n',
        encoding="utf-8",
    )
    payload = '/tmp/x"\n(allow network*)\n(bogus "'
    with pytest.raises(AdapterExecutionError, match="network"):
        _darwin_profile(monkeypatch, denied_roots=(payload,), profile_file=profile_file)


def test_supplied_profile_substitution_escapes_values(tmp_path, monkeypatch):
    profile_file = tmp_path / "escape.sb"
    profile_file.write_text(
        '(allow file-write* (subpath "{workspace}"))\n'
        '(deny file-read* (subpath "{denied_root}"))\n(deny network*)\n',
        encoding="utf-8",
    )
    denied = '/tmp/a"b\\c\nd'
    profile = _darwin_profile(monkeypatch, denied_roots=(denied,), profile_file=profile_file)
    text = profile.argv_prefix[2]
    # Canonicalized then SBPL-escaped: quote, backslash, and newline stay
    # inside the quoted subpath and cannot inject new rules.
    assert '\\"' in text
    assert "\\\\" in text
    assert "\\n" in text
    assert str(Path(denied).resolve()) not in text
    workspace_profile = cli_adapter.build_profile(
        workspace=Path('/tmp/w"s'),
        denied_roots=(),
        profile_file=str(profile_file),
        path_env=None,
    )
    assert '\\"' in workspace_profile.argv_prefix[2]


def test_cli_resolution_empty_and_falsy_values_block_fallback(tmp_path):
    via_env = _write_executable(tmp_path / "env" / "weasyprint")
    on_path = _write_executable(tmp_path / "path" / "weasyprint")
    assert (
        cli_adapter.resolve_cli({"weasyprint-cli": ""}, {"PYXSD_WEASYPRINT_CLI": str(via_env)})
        is None
    )
    assert (
        cli_adapter.resolve_cli({}, {"PYXSD_WEASYPRINT_CLI": "", "PATH": str(on_path.parent)})
        is None
    )
    assert (
        cli_adapter.resolve_cli({"weasyprint-cli": 0}, {"PYXSD_WEASYPRINT_CLI": str(via_env)})
        is None  # type: ignore[arg-type]
    )
    assert cli_adapter.resolve_cli({"weasyprint-cli": False}, {}) is None  # type: ignore[arg-type]


def test_profile_file_empty_and_falsy_values_block_fallback(tmp_path):
    via_env = tmp_path / "env.sb"
    via_env.write_text("(version 1)\n(deny network*)\n", encoding="utf-8")
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.resolve_profile_file(
            {"weasyprint-sandbox-profile": ""},
            {"PYXSD_WEASYPRINT_SANDBOX_PROFILE": str(via_env)},
        )
    with pytest.raises(CapabilityUnavailable):
        cli_adapter.resolve_profile_file(
            {},
            {"PYXSD_WEASYPRINT_SANDBOX_PROFILE": 0},  # type: ignore[arg-type]
        )


def test_cli_conversion_unreadable_output_wrapped(monkeypatch, tmp_path):
    from pyxsd.pipeline.errors import AdapterExecutionError

    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    real_read_bytes = Path.read_bytes

    def flaky_read(self, *args, **kwargs):
        if self.name == "output.pdf":
            raise OSError("read blew up")
        return real_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", flaky_read)
    transform = _direct_cli_transform(cli)
    with pytest.raises(AdapterExecutionError, match="could not be read"):
        run_adapter_transform(transform, package_document())
    assert len(calls) == 1


def test_cli_identity_and_profile_digest_units(tmp_path):
    import hashlib

    assert cli_adapter.cli_identity(str(tmp_path / "missing")) is None
    tool = _write_executable(tmp_path / "tool")
    identity = cli_adapter.cli_identity(str(tool))
    assert identity is not None and len(identity) == 4
    assert cli_adapter.profile_digest(None) is None
    profile_file = tmp_path / "p.sb"
    profile_file.write_bytes(b"(deny network*)")
    assert (
        cli_adapter.profile_digest(str(profile_file))
        == hashlib.sha256(b"(deny network*)").hexdigest()
    )
    assert cli_adapter.profile_digest(str(tmp_path / "missing.sb")) is None


def test_cli_supports_profile_content_change_reprobes(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    profile_file = tmp_path / "profile.sb"
    profile_file.write_text("(version 1)\n(deny network*)\n", encoding="utf-8")
    provider = weasy_adapter.WeasyPrintProvider()
    context = _cli_context(cli=cli, profile_file=profile_file)
    assert provider.supports_transport("cli", None, context) is True
    assert provider.supports_transport("cli", None, context) is True
    assert len(calls) == 1
    profile_file.write_text("(version 1)\n(deny network*)\n; second revision\n", encoding="utf-8")
    assert provider.supports_transport("cli", None, context) is True
    assert len(calls) == 2


def test_cli_supports_cli_binary_change_reprobes(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    provider = weasy_adapter.WeasyPrintProvider()
    context = _cli_context(cli=cli)
    assert provider.supports_transport("cli", None, context) is True
    assert len(calls) == 1
    cli.write_text("#!/bin/sh\nexit 0\n# replaced binary with a different size\n", encoding="utf-8")
    cli.chmod(0o755)
    assert provider.supports_transport("cli", None, context) is True
    assert len(calls) == 2


def test_cli_supports_identity_failure(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    monkeypatch.setattr(cli_adapter, "cli_identity", lambda path: None)
    provider = weasy_adapter.WeasyPrintProvider()
    assert provider.supports_transport("cli", None, _cli_context(cli=cli)) is False
    assert calls == []


def test_cli_conversion_denied_roots_all_canonical(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    real_outside = tmp_path / "real-outside"
    real_outside.mkdir()
    other_outside = tmp_path / "other-outside"
    other_outside.mkdir()
    link = tmp_path / "link-outside"
    link.symlink_to(real_outside, target_is_directory=True)
    transform = _direct_cli_transform(cli, denied_roots=(str(link), str(other_outside)))
    run_adapter_transform(transform, package_document())
    (call,) = calls
    text = call["spec"].argv[1]
    assert f'(deny file-read* (subpath "{real_outside.resolve()}"))' in text
    assert f'(deny file-read* (subpath "{other_outside.resolve()}"))' in text
    assert f'(subpath "{link}")' not in text


def test_cli_conversion_canonical_workspace(monkeypatch, tmp_path):
    calls, cli = _install_fake_cli(monkeypatch, tmp_path)
    transform = _cli_provider_transform(cli)
    run_adapter_transform(transform, package_document())
    (call,) = calls
    spec = call["spec"]
    assert spec.workspace == spec.workspace.resolve()
    assert f'(allow file-write* (subpath "{spec.workspace}"))' in spec.argv[1]
    # The base is the staged primary's own URL inside that workspace.
    assert spec.argv[4] == "--base-url"
    assert spec.argv[5] == (spec.workspace / "invoice.xhtml").as_uri()
    assert spec.argv[6] == str(spec.workspace / "invoice.xhtml")


def test_supplied_profile_semicolon_in_quoted_root(tmp_path, monkeypatch):
    profile_file = tmp_path / "semi.sb"
    profile_file.write_text(
        '(deny file-read* (subpath "{denied_root}"))\n(deny network*)\n',
        encoding="utf-8",
    )
    # A semicolon inside a quoted string is data, not a comment starter.
    profile = _darwin_profile(monkeypatch, denied_roots=("/tmp/a;b",), profile_file=profile_file)
    assert str(Path("/tmp/a;b").resolve()) in profile.argv_prefix[2]


def test_supplied_profile_trailing_comment_accepted(tmp_path):
    profile_file = tmp_path / "trailing.sb"
    profile_file.write_text(
        "(version 1)\n(deny network*)\n; trailing note without newline",
        encoding="utf-8",
    )
    assert cli_adapter.check_supplied_profile(str(profile_file)) is None


def test_supplied_profile_denied_roots_expansion(tmp_path, monkeypatch):
    profile_file = tmp_path / "multi.sb"
    profile_file.write_text("(version 1)\n{denied_roots}\n(deny network*)\n", encoding="utf-8")
    first = str(Path("/tmp/first-denied").resolve())
    second = str(Path("/tmp/second-denied").resolve())
    profile = _darwin_profile(
        monkeypatch,
        denied_roots=("/tmp/first-denied", "/tmp/second-denied"),
        profile_file=profile_file,
    )
    text = profile.argv_prefix[2]
    assert f'(deny file-read* (subpath "{first}"))' in text
    assert f'(deny file-read* (subpath "{second}"))' in text
    assert "{denied_roots}" not in text
    assert profile.denied_roots == (first, second)


def test_supplied_profile_combined_placeholders_single_root(tmp_path, monkeypatch):
    profile_file = tmp_path / "combined.sb"
    profile_file.write_text(
        '(version 1)\n{denied_roots}\n(deny file-read* (subpath "{denied_root}"))\n'
        "(deny network*)\n",
        encoding="utf-8",
    )
    root = str(Path("/tmp/only-denied").resolve())
    profile = _darwin_profile(
        monkeypatch, denied_roots=("/tmp/only-denied",), profile_file=profile_file
    )
    text = profile.argv_prefix[2]
    # Both placeholders expand for the single-root case.
    assert text.count(f'(deny file-read* (subpath "{root}"))') == 2
    assert "{denied_root}" not in text
    assert "{denied_roots}" not in text


def test_supplied_profile_denied_roots_empty_expansion(tmp_path, monkeypatch):
    profile_file = tmp_path / "empty.sb"
    profile_file.write_text("(version 1)\n{denied_roots}\n(deny network*)\n", encoding="utf-8")
    profile = _darwin_profile(monkeypatch, profile_file=profile_file)
    assert "deny file-read" not in profile.argv_prefix[2]
    assert "{denied_roots}" not in profile.argv_prefix[2]


def test_supplied_profile_singular_placeholder_multiple_roots_rejected(tmp_path, monkeypatch):
    from pyxsd.pipeline.errors import AdapterExecutionError

    profile_file = tmp_path / "singular.sb"
    profile_file.write_text(
        '(version 1)\n(deny file-read* (subpath "{denied_root}"))\n(deny network*)\n',
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError, match="denied_roots"):
        _darwin_profile(
            monkeypatch,
            denied_roots=("/tmp/first-denied", "/tmp/second-denied"),
            profile_file=profile_file,
        )
