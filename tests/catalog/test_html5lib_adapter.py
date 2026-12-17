"""Optional html5lib HTML import, provider probe, and catalog records."""

from __future__ import annotations

import importlib
import json
import os
import socket
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace
from urllib import request
from xml.sax.saxutils import escape

import pytest
from tests.providers.provider_fakes import catalog_for
from tests.providers.provider_fakes import entry_point as provider_entry_point
from tests.providers.provider_fakes import provider as make_provider_record

from pyxsd.catalog.ids import CatalogId
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    CapabilityUnavailable,
    DocumentProvenance,
    FormatRef,
    ImportAdapter,
    ImportOutcome,
    Occurrence,
    PipelineDocument,
    PlanBuilder,
    SourceRef,
    XPathSelector,
)
from pyxsd.pipeline.errors import Remediation
from pyxsd.pipeline.executor import execute_plan
from pyxsd.providers import ProviderContext, ProviderRegistry
from pyxsd.xdm import XdmAtomic, as_xdm
from pyxsd.xdm.nodes import NodeKind, XdmDocument
from pyxsd.xsd_data_types import Date, HexBinary, NormalizedString

REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_SRC = REPO_ROOT / "catalog" / "src"
CATALOG_PROJECT = REPO_ROOT / "catalog"
ADAPTER_MODULES = (
    "pyxsd_catalog.adapters.html5lib",
    "pyxsd_catalog.adapters",
    "pyxsd_catalog",
)
XHTML_NS = "http://www.w3.org/1999/xhtml"
HTML_FORMAT = FormatRef("text/html", representation="xdm-document")
PROVIDER_ID = "catalog:pyxsd.official/provider/html5lib@adapter-1"
pytestmark = pytest.mark.skipif(
    not (CATALOG_PROJECT / "pyproject.toml").is_file(),
    reason="catalog/ is not present in this checkout",
)


@pytest.fixture
def adapter_module(monkeypatch):
    """Import the catalog adapter from ``catalog/src``, then drop its modules."""
    monkeypatch.syspath_prepend(str(CATALOG_SRC))
    importlib.invalidate_caches()
    for name in ADAPTER_MODULES:
        sys.modules.pop(name, None)
    try:
        yield importlib.import_module("pyxsd_catalog.adapters.html5lib")
    finally:
        for name in ADAPTER_MODULES:
            sys.modules.pop(name, None)


def provider_context(provider_id: str = PROVIDER_ID) -> ProviderContext:
    return ProviderContext(CatalogId.parse(provider_id), {}, (), {}, 10.0, "html-test")


def _occurrence(item, source: str = "page.html") -> Occurrence:
    origin = DocumentProvenance(SourceRef(source))
    return Occurrence(item, "select", origin, 0, None, None)


def _text_node(html: str):
    (node,) = XdmDocument.parse(f"<doc>{escape(html)}</doc>".encode()).root_element.children
    assert node.kind is NodeKind.TEXT
    return node


def _import(module, html: str, *, text_node: bool = False, adapter=None):
    item = _text_node(html) if text_node else as_xdm(html)[0]
    return (adapter or module.HtmlImportAdapter()).import_occurrence(
        _occurrence(item), AdapterContext("import")
    )


def _element_namespace(root):
    return {
        node.namespace_uri for node in root.document.descendants if node.kind is NodeKind.ELEMENT
    }


@pytest.mark.parametrize("text_node", [False, True])
def test_html_import_recovers_xhtml_xdm_and_report_evidence(adapter_module, monkeypatch, text_node):
    def no_network(*args, **kwargs):
        pytest.fail("HTML import must not access the network")

    monkeypatch.setattr(request, "urlopen", no_network)
    monkeypatch.setattr(socket, "socket", no_network)
    html = (
        '<!DOCTYPE html SYSTEM "https://example.test/doc.dtd">'
        '<html><head><meta charset="windows-1252">'
        "<style>p { color: red; background: url(https://example.test/bg.png) }</style>"
        "</head><body><div><p>caf\u00e9 one<p>two"
        '<img src="https://example.test/remote.png" alt="remote">'
        "<b>bold<i>italic</b>end"
        '<script>window.__executed = "never"; fetch("https://example.test/x")</script>'
        "</div></body></html>"
    )
    result = _import(adapter_module, html, text_node=text_node)
    assert type(result) is ImportOutcome
    document = result.document
    assert document.format == HTML_FORMAT
    assert document.format.media_type == "text/html"
    assert document.format.representation == "xdm-document"
    root = document.tree.root_element
    assert root.name == f"{{{XHTML_NS}}}html"
    assert _element_namespace(root) == {XHTML_NS}
    body = next(child for child in root.children if child.local_name == "body")
    assert body.string_value.startswith("caf\u00e9 onetwo")
    elements = {
        node.local_name: node for node in root.document.descendants if node.kind is NodeKind.ELEMENT
    }
    assert "style" in elements
    assert "color: red" in elements["style"].string_value
    assert "https://example.test/bg.png" in elements["style"].string_value
    assert elements["script"].string_value == (
        'window.__executed = "never"; fetch("https://example.test/x")'
    )
    image = elements["img"]
    assert {attribute.name: attribute.string_value for attribute in image.attributes} == {
        "src": "https://example.test/remote.png",
        "alt": "remote",
    }

    report = result.native
    assert type(report) is adapter_module.HtmlImportReport
    assert report.encoding == "windows-1252"
    assert report.parser_version == importlib.metadata.version("html5lib")
    assert report.issues
    assert all(isinstance(issue, adapter_module.HtmlImportIssue) for issue in report.issues)
    assert all(issue.line is not None and issue.column is not None for issue in report.issues)
    assert any("adoption-agency" in issue.message for issue in report.issues)
    assert all(issue.message for issue in report.issues)

    assert document.provenance.action_id == "import"
    assert document.provenance.parents == (DocumentProvenance(SourceRef("page.html")),)
    assert document.provenance.details["parser_version"] == report.parser_version
    assert document.provenance.details["encoding"] == "windows-1252"


def test_report_snapshots_issue_inputs(adapter_module):
    issue = adapter_module.HtmlImportIssue("recovered", line=2, column=3)
    issues = [issue]
    report = adapter_module.HtmlImportReport("1.1", "utf-8", issues)
    issues.append(adapter_module.HtmlImportIssue("later"))
    assert report.issues == (issue,)
    assert issue.line == 2 and issue.column == 3
    assert adapter_module.HtmlImportIssue("no location") == adapter_module.HtmlImportIssue(
        "no location", None, None
    )


@pytest.mark.parametrize(
    ("namespace", "outer", "inner"),
    [
        ("http://www.w3.org/2000/svg", "svg", "title"),
        ("http://www.w3.org/1998/Math/MathML", "math", "mi"),
    ],
)
def test_explicit_foreign_namespace_survives_html_import(adapter_module, namespace, outer, inner):
    result = _import(
        adapter_module,
        f'<!DOCTYPE html><{outer} xmlns="{namespace}"><{inner}>x</{inner}></{outer}>',
    )

    document = result.document
    assert document.format == HTML_FORMAT
    assert isinstance(document.tree, XdmDocument)
    root = document.tree.root_element
    assert root.name == f"{{{XHTML_NS}}}html"
    body = next(node for node in root.children if node.local_name == "body")
    (foreign,) = body.children
    (child,) = foreign.children
    assert foreign.name == f"{{{namespace}}}{outer}"
    assert child.name == f"{{{namespace}}}{inner}"
    assert child.string_value == "x"


def test_explicit_xlink_declaration_preserves_namespaced_attributes(adapter_module):
    result = _import(
        adapter_module,
        '<!DOCTYPE html><svg xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<use xlink:href="#shape"/></svg>',
    )

    (use,) = [node for node in result.document.tree.descendants if node.local_name == "use"]
    assert use.name == "{http://www.w3.org/2000/svg}use"
    assert {attribute.name: attribute.string_value for attribute in use.attributes} == {
        "{http://www.w3.org/1999/xlink}href": "#shape"
    }


@pytest.mark.parametrize(
    ("html", "encoding"),
    [
        (
            '<!DOCTYPE html><html><head><meta charset="windows-1252"></head>'
            "<body>caf\u00e9</body></html>",
            "windows-1252",
        ),
        (
            '<!DOCTYPE html><html><head><meta charset="iso-8859-1"></head>'
            "<body>caf\u00e9</body></html>",
            "windows-1252",
        ),
        (
            '<!DOCTYPE html><html><head><meta http-equiv="Content-Type" '
            'content="text/html; charset=windows-1252"></head>'
            "<body>caf\u00e9</body></html>",
            "windows-1252",
        ),
        (
            '<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>caf\u00e9</body></html>',
            "utf-8",
        ),
        (
            '<!DOCTYPE html><html><head><meta charset="latin-1"></head>'
            "<body>caf\u00e9</body></html>",
            "windows-1252",
        ),
        (
            '<!DOCTYPE html><html><head><meta http-equiv="Content-Type" '
            'content="text/html; charset=latin-1"></head>'
            "<body>caf\u00e9</body></html>",
            "windows-1252",
        ),
        (
            '<!DOCTYPE html><html><head><meta http-equiv="Content-Type" '
            'content="text/html"></head><body>caf\u00e9</body></html>',
            "utf-8",
        ),
        (
            '<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width">'
            "</head><body>caf\u00e9</body></html>",
            "utf-8",
        ),
        ("<!DOCTYPE html><p>caf\u00e9", "utf-8"),
        ("\ufeff<!DOCTYPE html><p>caf\u00e9", "utf-8"),
        (
            '\ufeff<!DOCTYPE html><html><head><meta charset="windows-1252"></head>'
            "<body>caf\u00e9</body></html>",
            "utf-8",
        ),
    ],
)
def test_encoding_declarations_are_reported_and_text_stays_faithful(adapter_module, html, encoding):
    result = _import(adapter_module, html)
    assert result.native.encoding == encoding
    assert "caf\u00e9" in result.document.tree.string_value
    assert "\ufeff" not in result.document.tree.string_value


def test_recovered_tree_sanitizes_xml_illegal_names_comments_and_characters(adapter_module):
    html = (
        "<p 1a=x>digits"
        "<a:b>colon tag</a:b>"
        '<span a:b=x a_b=y a_b_2=z title="a\x01b">control\x01\x0c'
        "<b>tail</b>end\x01tail</span>"
        "<!-- a -- b --><!--end--->"
    )
    result = _import(adapter_module, html)
    root = result.document.tree.root_element
    elements = {
        node.local_name: node for node in root.document.descendants if node.kind is NodeKind.ELEMENT
    }
    paragraph = elements["p"]
    assert {attribute.name: attribute.string_value for attribute in paragraph.attributes} == {
        "_1a": "x"
    }
    assert "digits" in paragraph.string_value

    colon_tag = elements["a_b"]
    assert colon_tag.name == f"{{{XHTML_NS}}}a_b"
    assert colon_tag.string_value == "colon tag"

    span = elements["span"]
    assert {attribute.name: attribute.string_value for attribute in span.attributes} == {
        "a_b": "x",
        "a_b_2": "y",
        "a_b_2_2": "z",
        "title": "ab",
    }
    assert span.string_value == "controltailendtail"

    comments = [
        node.string_value for node in root.document.descendants if node.kind is NodeKind.COMMENT
    ]
    assert comments
    assert all("--" not in comment and not comment.endswith("-") for comment in comments)
    assert result.native.issues
    assert any("unexpected-char-in-comment" in issue.message for issue in result.native.issues)


def test_xml_name_sanitization_helpers(adapter_module):
    assert adapter_module._xml_tag("plain-name") == "plain-name"
    assert adapter_module._xml_tag("{urn:test}ok") == "{urn:test}ok"
    assert adapter_module._xml_tag("") == "_"
    assert adapter_module._xml_tag("1bad:name") == "_1bad_name"
    assert adapter_module._xml_tag("@x") == "_x"
    assert adapter_module._xml_tag("{urn:test}b@d") == "{urn:test}b_d"
    assert adapter_module._xml_text("ok\t\n\r") == "ok\t\n\r"
    assert adapter_module._xml_text("a\x01b\x0cc\ud800d\ufffee") == "abcde"
    assert adapter_module._comment_text("a--b-") == "a- -b- "
    assert adapter_module._unique_attribute({}, "a") == "a"
    assert adapter_module._unique_attribute({"a": "1", "a_2": "2"}, "a") == "a_3"


def test_recovered_tree_conversion_failure_is_an_adapter_error(adapter_module, monkeypatch):
    class BrokenXdm:
        @staticmethod
        def parse(*args, **kwargs):
            raise RuntimeError("XML conversion failed")

    monkeypatch.setattr(adapter_module, "XdmDocument", BrokenXdm)
    adapter = adapter_module.HtmlImportAdapter("custom.html")
    with pytest.raises(AdapterExecutionError) as caught:
        adapter.import_occurrence(
            _occurrence(as_xdm("<p>conversion failure</p>")[0]), AdapterContext("import")
        )
    assert caught.value.reason == "conversion"
    assert caught.value.adapter_id == "custom.html"
    assert isinstance(caught.value.__cause__, RuntimeError)


def test_html_and_untyped_string_atomics_are_accepted(adapter_module):
    adapter = adapter_module.HtmlImportAdapter()
    for item in (XdmAtomic.untyped_atomic("<p>untyped</p>"),):
        result = adapter.import_occurrence(_occurrence(item), AdapterContext("import"))
        assert result.document.tree.string_value == "untyped"


@pytest.mark.parametrize(
    "item",
    [
        pytest.param(XdmAtomic.any_uri("https://example.test/page"), id="anyURI"),
        pytest.param(XdmAtomic.typed(HexBinary("0a"), HexBinary), id="hexBinary"),
        pytest.param(XdmAtomic.typed(Date("2026-01-01"), Date), id="date"),
        pytest.param(
            XdmAtomic.typed(NormalizedString("<p>normalized</p>"), NormalizedString),
            id="normalizedString",
        ),
    ],
)
def test_non_string_atomic_types_are_rejected(adapter_module, item):
    adapter = adapter_module.HtmlImportAdapter()
    with pytest.raises(AdapterExecutionError) as caught:
        adapter.import_occurrence(_occurrence(item), AdapterContext("import"))
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == "import.html5.xdm"
    assert "HTML" in str(caught.value)


def test_doctype_never_fetches_or_validates_and_reports_recovery(adapter_module, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("HTML doctype must not trigger DTD validation or fetching")

    monkeypatch.setattr(request, "urlopen", no_network)
    monkeypatch.setattr(socket, "socket", no_network)
    html = (
        '<!DOCTYPE html PUBLIC "-//W3C//DTD HTML 4.01//EN" '
        '"https://example.test/strict.dtd"><html><body><p>open<p>nested</body></html>'
    )
    result = _import(adapter_module, html)
    assert result.document.tree.root_element.name == f"{{{XHTML_NS}}}html"
    assert all(issue.message for issue in result.native.issues)
    assert all(
        isinstance(issue.line, int) and isinstance(issue.column, int)
        for issue in result.native.issues
    )
    # Recovery evidence is native report data, never a validation verdict.
    assert not hasattr(result.document, "report")
    assert result.native == adapter_module.HtmlImportReport(
        result.native.parser_version,
        result.native.encoding,
        result.native.issues,
    )


def test_adapter_contract_configuration_and_pipeline_import(adapter_module):
    adapter = adapter_module.HtmlImportAdapter("custom.html", "a" * 64)
    assert isinstance(adapter, ImportAdapter)
    assert adapter.adapter_id == "custom.html"
    assert adapter.config_digest == "a" * 64
    assert adapter_module.HtmlImportAdapter().adapter_id == "import.html5.xdm"
    assert adapter_module.HtmlImportAdapter().config_digest is None
    assert adapter_module.HTML_FORMAT == HTML_FORMAT

    html = "<!DOCTYPE html><p>Pipeline <b>HTML</b>"
    source = XdmDocument.parse(f"<attachment>{escape(html)}</attachment>".encode())
    document = PipelineDocument(
        (source,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("attachments.xml")),
    )
    builder = PlanBuilder()
    builder.select("attachment", source="input", selector=XPathSelector("/attachment/text()"))
    builder.import_occurrences(
        "html", source="attachment", using=adapter_module.HtmlImportAdapter()
    )
    result = execute_plan(builder.build("html"), document)
    (imported,) = result.actions["html"].occurrences
    assert imported.document.format == HTML_FORMAT
    assert imported.document.tree.root_element.name == f"{{{XHTML_NS}}}html"
    assert imported.document.provenance.parents == (document.provenance,)
    assert "import.html5.xdm" in result.provenance.adapter_ids


@pytest.mark.parametrize(
    "item",
    [
        pytest.param(as_xdm(7)[0], id="integer"),
        pytest.param(as_xdm(b"bytes")[0], id="base64"),
        pytest.param(XdmDocument.parse(b"<p>x</p>").root_element, id="element"),
        pytest.param(XdmDocument.parse(b"<p>x</p>").root_element.children[0], id="text-node-ok"),
    ],
)
def test_adapter_accepts_only_html_string_atomic_or_text_node(adapter_module, item):
    adapter = adapter_module.HtmlImportAdapter()
    occurrence = _occurrence(item)
    if not isinstance(item, XdmAtomic) and item.kind is NodeKind.TEXT:
        result = adapter.import_occurrence(occurrence, AdapterContext("import"))
        assert result.document.format == HTML_FORMAT
        return
    with pytest.raises(AdapterExecutionError) as caught:
        adapter.import_occurrence(occurrence, AdapterContext("import"))
    assert caught.value.reason == "shape"
    assert caught.value.adapter_id == "import.html5.xdm"
    assert "HTML" in str(caught.value)


def test_adapter_rejects_wrong_occurrence_and_context_types(adapter_module):
    adapter = adapter_module.HtmlImportAdapter()
    (item,) = as_xdm("<p>x</p>")
    with pytest.raises(TypeError, match="occurrence"):
        adapter.import_occurrence(item, AdapterContext("import"))
    with pytest.raises(TypeError, match="context"):
        adapter.import_occurrence(_occurrence(item), "import")


@pytest.mark.parametrize(
    "error",
    [
        ModuleNotFoundError("no module named html5lib", name="html5lib"),
        OSError("html5lib broken"),
    ],
)
def test_missing_html5lib_remediation(adapter_module, monkeypatch, error):
    def blocked(name):
        assert name == "html5lib"
        raise error

    monkeypatch.setattr(adapter_module, "import_module", blocked)
    provider = adapter_module.Html5libProvider()
    probe = provider.probe(provider_context())
    assert not probe.available
    assert probe.capabilities == frozenset()
    assert probe.observed_name is None and probe.observed_version is None
    assert str(error) in probe.details["error"]
    assert probe.remediation is not None
    assert probe.remediation.adapter_id == "import.html5.xdm"
    assert probe.remediation.capabilities == ("parse.html5.xdm",)
    assert "pyxsd-catalog[html5lib]" in probe.remediation.summary

    (item,) = as_xdm("<p>blocked</p>")
    with pytest.raises(CapabilityUnavailable) as caught:
        adapter_module.HtmlImportAdapter().import_occurrence(
            _occurrence(item), AdapterContext("import")
        )
    assert caught.value.code == "capability-unavailable"
    assert caught.value.adapter_id == "import.html5.xdm"
    assert caught.value.capabilities == ("parse.html5.xdm",)
    assert caught.value.remediation == probe.remediation
    assert caught.value.__cause__ is error


def test_html5lib_loader_validates_parser_attributes(adapter_module, monkeypatch):
    calls = []

    def load(name):
        calls.append(name)
        return SimpleNamespace()

    monkeypatch.setattr(adapter_module, "import_module", load)
    with pytest.raises(CapabilityUnavailable) as caught:
        adapter_module.HtmlImportAdapter().import_occurrence(
            _occurrence(as_xdm("<p>x</p>")[0]), AdapterContext("import")
        )
    assert isinstance(caught.value.__cause__, ImportError)
    assert "HTMLParser" in str(caught.value.__cause__)

    monkeypatch.setattr(
        adapter_module,
        "import_module",
        lambda name: SimpleNamespace(HTMLParser=lambda **kwargs: None),
    )
    with pytest.raises(CapabilityUnavailable) as caught:
        adapter_module.HtmlImportAdapter().import_occurrence(
            _occurrence(as_xdm("<p>x</p>")[0]), AdapterContext("import")
        )
    assert isinstance(caught.value.__cause__, ImportError)
    assert "getTreeBuilder" in str(caught.value.__cause__)

    module = SimpleNamespace(
        HTMLParser=lambda **kwargs: None, getTreeBuilder=lambda kind: (kind, object())
    )
    monkeypatch.setattr(adapter_module, "import_module", lambda name: module)
    assert adapter_module._import_html5lib() is module
    assert calls == ["html5lib"]


def test_provider_available_probe_and_registry_entry_point(adapter_module, monkeypatch):
    provider = adapter_module.Html5libProvider()
    assert adapter_module.provider is adapter_module.Html5libProvider
    probe = provider.probe(provider_context())
    assert probe.available
    assert probe.capabilities == {"parse.html5.xdm"}
    assert probe.observed_name == "html5lib"
    assert probe.observed_version == importlib.metadata.version("html5lib")
    assert dict(probe.details) == {}
    assert probe.remediation is None

    def missing_version(name):
        assert name == "html5lib"
        raise PackageNotFoundError(name)

    monkeypatch.setattr(adapter_module, "version", missing_version)
    fallback = provider.probe(provider_context())
    assert fallback.available
    assert fallback.observed_version == adapter_module._import_html5lib().__version__
    assert adapter_module._html5lib_version(SimpleNamespace()) is None
    assert adapter_module._html5lib_version(SimpleNamespace(__version__="")) is None
    assert adapter_module._html5lib_version(SimpleNamespace(__version__=7)) is None
    assert adapter_module._parser_version(SimpleNamespace()) == "unknown"
    assert adapter_module._parser_version(SimpleNamespace(__version__="fallback-1")) == "fallback-1"

    declared = make_provider_record(
        "html5lib",
        distribution="pyxsd-catalog",
        entry_point="html5lib",
        capabilities=("parse.html5.xdm",),
    )
    registry = ProviderRegistry(
        catalog=catalog_for(declared),
        entry_points=lambda: [
            provider_entry_point(
                "html5lib",
                "pyxsd_catalog.adapters.html5lib:provider",
                dist=("pyxsd-catalog", "0.1.0"),
            )
        ],
    )
    assert registry.probe(declared).capabilities == {"parse.html5.xdm"}
    assert isinstance(registry.adapter(declared), adapter_module.Html5libProvider)


def test_missing_html5lib_remediation_with_import_blocker_subprocess():
    script = """
import json
import sys

class _Blocker:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] == "html5lib":
            raise ImportError(f"blocked: {fullname}")
        return None

sys.meta_path.insert(0, _Blocker())
from pyxsd.catalog.ids import CatalogId
from pyxsd.pipeline import (
    AdapterContext,
    CapabilityUnavailable,
    DocumentProvenance,
    Occurrence,
    SourceRef,
)
from pyxsd.providers import ProviderContext
from pyxsd.xdm import as_xdm
from pyxsd_catalog.adapters.html5lib import Html5libProvider, HtmlImportAdapter

assert "html5lib" not in sys.modules
(item,) = as_xdm("<p>blocked</p>")
occurrence = Occurrence(
    item, "select", DocumentProvenance(SourceRef("page.html")), 0, None, None
)
summary = None
capabilities = []
try:
    HtmlImportAdapter().import_occurrence(occurrence, AdapterContext("import"))
except CapabilityUnavailable as error:
    summary = error.remediation.summary if error.remediation else None
    capabilities = list(error.capabilities)
probe = Html5libProvider().probe(
    ProviderContext(
        CatalogId.parse("catalog:pyxsd.official/provider/html5lib@adapter-1"),
        {},
        (),
        {},
        10.0,
        "blocked-test",
    )
)
print(json.dumps({
    "loaded_before": "html5lib" in sys.modules,
    "summary": summary,
    "capabilities": capabilities,
    "available": probe.available,
    "remediation": probe.remediation.summary if probe.remediation else None,
    "probe_capabilities": sorted(probe.capabilities),
}))
"""
    environment = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(REPO_ROOT / "src"), str(CATALOG_SRC)]),
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["loaded_before"] is False
    assert payload["capabilities"] == ["parse.html5.xdm"]
    assert "pyxsd-catalog[html5lib]" in payload["summary"]
    assert payload["available"] is False
    assert payload["probe_capabilities"] == []
    assert "pyxsd-catalog[html5lib]" in payload["remediation"]


def test_importing_the_adapter_never_imports_html5lib_or_renderers():
    script = """
import json
import sys

from pyxsd_catalog.adapters import html5lib as adapter

adapter.Html5libProvider()
adapter.HtmlImportAdapter()
loaded = sorted(
    name
    for name in sys.modules
    if name.split(".")[0] in {"html5lib", "reportlab", "weasyprint"}
)
print(json.dumps({"loaded": loaded}))
"""
    environment = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(REPO_ROOT / "src"), str(CATALOG_SRC)]),
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout.strip().splitlines()[-1]) == {"loaded": []}


def test_provider_unavailable_with_remediation_when_missing_parser(adapter_module, monkeypatch):
    def load(name):
        return SimpleNamespace(HTMLParser=lambda **kwargs: None)

    monkeypatch.setattr(adapter_module, "import_module", load)
    probe = adapter_module.Html5libProvider().probe(provider_context())
    assert not probe.available
    assert probe.remediation == Remediation(
        "Install html5lib with the pyxsd-catalog[html5lib] extra.",
        adapter_id="import.html5.xdm",
        capabilities=("parse.html5.xdm",),
    )
