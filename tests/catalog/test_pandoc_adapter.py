"""Exercise the Pandoc CLI contract with a real, deterministic subprocess."""

from __future__ import annotations

import importlib
import json
import os
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.providers.provider_fakes import catalog_for

from pyxsd.catalog import (
    CatalogId,
    ProviderRecord,
    ResourceCache,
    ResourceRecord,
    TransformRecord,
    VerifiedResourceStore,
)
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    CapabilityUnavailable,
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    SourceRef,
    TransformAdapter,
    TransformInput,
)
from pyxsd.pipeline.providers import ProviderExecutionContext
from pyxsd.providers import ProviderContext, ProviderRegistry
from pyxsd.schemaless import from_json
from pyxsd.schemaless.json_xdm import xdm_to_native
from pyxsd.xdm import XdmAtomic, as_xdm
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xsd_data_types import Base64Binary
from pyxsd.xslt import XsltSerializationError
from pyxsd.xslt.runtime.builder import build_result_tree

CATALOG_SRC = Path(__file__).resolve().parents[2] / "catalog" / "src"
pytestmark = pytest.mark.skipif(not CATALOG_SRC.is_dir(), reason="catalog/ is not present")
PROVIDER_ID = "catalog:pyxsd.official/provider/pandoc@adapter-1"
AST_ID = "catalog:pyxsd.official/format/pandoc-ast@1"
CAPABILITY = "transform.pandoc"
MARKDOWN = FormatRef("text/markdown", representation="xdm-sequence")
AST_FORMAT = FormatRef(
    "application/vnd.pandoc.ast+json", catalog_id=AST_ID, representation="xdm-map"
)
XHTML = FormatRef("application/xhtml+xml", representation="xdm-document")
HTML_TEXT = FormatRef("text/html", representation="xdm-sequence")
DOCX = FormatRef(
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    representation="binary",
)
AST = {"pandoc-api-version": [1, 23], "meta": {}, "blocks": []}
AST_BYTES = json.dumps(AST).encode()
IMPORT = {"from": "markdown", "to": "json"}
EXPORT = {"from": "json", "to": "html"}
XML_AST_FORMAT = FormatRef(
    "application/vnd.pandoc.ast+xml",
    catalog_id="catalog:pyxsd.official/format/pandoc-ast@2",
    representation="xdm-document",
)
XML_SCHEMA_ID = "catalog:pyxsd.official/resource/pandoc-xml-validation-rnc@1"
XML_AST = b'<Pandoc api-version="1,23"><meta/><blocks><Para>Hello</Para></blocks></Pandoc>'
XML_IMPORT = {"from": "html", "to": "xml", "schema": "resource/pandoc-xml-validation-rnc@1"}
XML_EXPORT = {"from": "xml", "to": "docx", "schema": "resource/pandoc-xml-validation-rnc@1"}
XML_READERS = {"stdout": b"html\njson\nxml\n".hex()}
XML_WRITERS = {"stdout": b"docx\njson\nxml\n".hex()}


@pytest.fixture
def pandoc_module(monkeypatch):
    monkeypatch.syspath_prepend(str(CATALOG_SRC))
    return importlib.import_module("pyxsd_catalog.adapters.pandoc")


@pytest.fixture
def fake_pandoc(tmp_path, monkeypatch):
    executable = tmp_path / "pandoc"
    config = tmp_path / "responses.json"
    log = tmp_path / "calls.jsonl"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"with open({str(config)!r}, encoding='utf-8') as stream:\n"
        "    config = json.load(stream)\n"
        "args = sys.argv[1:]\n"
        "response = config.get(args[0], config.get('conversion', {}))\n"
        "data = sys.stdin.buffer.read()\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps([args, data.hex(), os.getcwd(), os.listdir()]) + '\\n')\n"
        "time.sleep(response.get('delay', 0))\n"
        "sys.stdout.buffer.write(bytes.fromhex(response.get('stdout', '')))\n"
        "sys.stderr.buffer.write(bytes.fromhex(response.get('stderr', '')))\n"
        "sys.exit(response.get('status', 0))\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    def respond(**overrides):
        responses = {
            "--version": {"stdout": b"pandoc 3.14\nFeatures: +lua\n".hex()},
            "--list-input-formats": {"stdout": b"markdown\nhtml\ndocx\njson\n".hex()},
            "--list-output-formats": {"stdout": b"json\nhtml\ndocx\npdf\nchunkedhtml\n".hex()},
            "conversion": {"stdout": AST_BYTES.hex()},
        }
        responses.update(overrides)
        config.write_text(json.dumps(responses), encoding="utf-8")

    def calls():
        return (
            [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            if (log.exists())
            else []
        )

    respond()
    return SimpleNamespace(executable=executable, respond=respond, calls=calls)


def probe_context(paths=None, *, timeout=10.0, environment=None):
    return ProviderContext(
        CatalogId.parse(PROVIDER_ID), paths or {}, (), environment or {}, timeout, "test"
    )


def transform_record(settings, *, exporting=False):
    return TransformRecord(
        "pyxsd.official",
        "convert",
        "1",
        input="format/pandoc-ast@1" if exporting else "format/markdown@1",
        output="format/converted@1" if exporting else "format/pandoc-ast@1",
        provider=PROVIDER_ID,
        capability=CAPABILITY,
        settings=settings,
    )


def build(module, settings, target=AST_FORMAT, *, exporting=False, resources=None, **context):
    return module.PandocProvider().transform(
        transform_record(settings, exporting=exporting),
        resources={} if resources is None else resources,
        context=ProviderExecutionContext(output_format=target, **{"transport": "cli", **context}),
    )


def document(xdm, format=MARKDOWN):
    return PipelineDocument(xdm, format, provenance=DocumentProvenance(SourceRef("source")))


def convert(adapter, document):
    assert isinstance(adapter, TransformAdapter)
    return adapter.transform(TransformInput(document, {}, {}), AdapterContext("convert"))


def test_registry_caches_probe_and_reports_only_observed_capability(pandoc_module, fake_pandoc):
    record = ProviderRecord(
        "pyxsd.official",
        "pandoc",
        "adapter-1",
        kind="python",
        distribution="pyxsd-catalog",
        entry_point="pandoc",
        capabilities=(CAPABILITY,),
    )
    registry = ProviderRegistry(
        catalog=catalog_for(record),
        entry_points=lambda: (),
        paths={PROVIDER_ID: {"pandoc": str(fake_pandoc.executable)}},
    )
    registry.register(record, pandoc_module.provider)
    probe = registry.probe(record)
    assert probe.available
    assert probe.capabilities == frozenset({CAPABILITY})
    assert (probe.observed_name, probe.observed_version) == ("pandoc", "3.14")
    assert probe.details["input_formats"] == "markdown\nhtml\ndocx\njson"
    assert probe.details["output_formats"] == "json\nhtml\ndocx\npdf\nchunkedhtml"
    assert registry.probe(record) is probe
    assert [call[0] for call in fake_pandoc.calls()] == [
        ["--version"],
        ["--list-input-formats"],
        ["--list-output-formats"],
    ]
    registry.configure(record.id, paths={"pandoc": str(fake_pandoc.executable) + "-missing"})
    assert not registry.probe(record).available


@pytest.mark.parametrize(
    ("command", "response", "message"),
    [
        ("--version", {"stdout": b"pandoc 2.19\n".hex()}, "Pandoc 3"),
        ("--version", {"stdout": b"unrecognized\n".hex()}, "version"),
        ("--version", {"stdout": b"\xff".hex()}, "UTF-8"),
        ("--list-input-formats", {"stdout": b"".hex()}, "formats"),
        ("--list-output-formats", {"status": 7, "stderr": b"failed".hex()}, "status 7"),
        ("--version", {"stdout": (b"x" * 65537).hex()}, "stdout"),
    ],
)
def test_failed_probe_has_remediation(pandoc_module, fake_pandoc, command, response, message):
    fake_pandoc.respond(**{command: response})
    probe = pandoc_module.provider().probe(probe_context())
    assert not probe.available
    assert not probe.capabilities
    assert message in probe.details["error"]
    assert "Install Pandoc 3" in probe.remediation.summary


def test_probe_does_not_start_without_time_budget(pandoc_module, fake_pandoc):
    probe = pandoc_module.provider().probe(probe_context(timeout=0.01))
    assert not probe.available
    assert "time budget" in probe.details["error"]
    assert fake_pandoc.calls() == []


def test_probe_refuses_platform_without_bounded_process_support(
    pandoc_module, fake_pandoc, monkeypatch
):
    monkeypatch.setattr(pandoc_module, "os", SimpleNamespace(name="nt"))
    provider = pandoc_module.provider()
    assert not provider.supports_transport("cli", None)
    probe = provider.probe(probe_context())
    assert not probe.available
    assert "requires POSIX" in probe.details["error"]
    assert fake_pandoc.calls() == []


def test_import_argv_stdin_version_and_isolation(pandoc_module, fake_pandoc):
    source = document(as_xdm("# Café\n--filter=ignore"))
    settings = {**IMPORT, "standalone": True, "extensions": ["+smart", "-raw_html"]}
    adapter = build(pandoc_module, settings)
    assert isinstance(adapter, pandoc_module.PandocImportAdapter)
    one = convert(adapter, source)
    two = convert(adapter, source)
    assert one.format == replace(AST_FORMAT, version="1.23") == two.format
    assert one.provenance.parents == (source.provenance,)
    assert one.provenance.action_id == "convert"
    assert xdm_to_native(one.xdm) == AST
    conversions = [call for call in fake_pandoc.calls() if call[0][0] == "--sandbox"]
    assert len(conversions) == 2
    for args, stdin, cwd, files in conversions:
        assert args == [
            "--sandbox",
            "--from=markdown+smart-raw_html",
            "--to=json",
            "-o",
            "-",
            "--standalone",
        ]
        assert bytes.fromhex(stdin) == "# Café\n--filter=ignore".encode()
        assert files == []
        assert not Path(cwd).exists()
    assert conversions[0][2] != conversions[1][2]


@pytest.mark.parametrize(
    ("xdm", "message"),
    [
        ((), "requires one"),
        (as_xdm(42), "requires one"),
        (XdmDocument.parse(b"<p><!--comment--></p>").root_element.children, "requires one"),
        (as_xdm("\ud800"), "could not encode"),
    ],
)
def test_import_rejects_incompatible_source_before_any_process(
    pandoc_module, fake_pandoc, xdm, message
):
    with pytest.raises(AdapterExecutionError, match=message):
        convert(build(pandoc_module, IMPORT), document(xdm))
    assert fake_pandoc.calls() == []


def test_import_uses_canonical_ast_format_without_runtime_target(pandoc_module, fake_pandoc):
    result = convert(build(pandoc_module, IMPORT, target=None), document(as_xdm("source")))
    assert result.format == replace(pandoc_module.PANDOC_AST_FORMAT, version="1.23")
    assert result.format.representation == "xdm-map"
    assert result.format.media_type == AST_FORMAT.media_type


@pytest.mark.parametrize("source_kind", ["binary", "text-node", "element"])
def test_import_accepts_native_source_payloads(pandoc_module, fake_pandoc, source_kind):
    root = XdmDocument.parse(b"<p>hello</p>").root_element
    inputs = {
        "binary": ("docx", as_xdm(b"PK\x00\xff"), b"PK\x00\xff"),
        "text-node": ("markdown", root.children, b"hello"),
        "element": ("html", (root,), b"<p>hello</p>"),
    }
    reader, xdm, expected = inputs[source_kind]
    convert(build(pandoc_module, {"from": reader, "to": "json"}), document(xdm))
    assert bytes.fromhex(fake_pandoc.calls()[-1][1]) == expected


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"to": "json"},
        {"from": "markdown"},
        *(
            {**IMPORT, key: "unsafe"}
            for key in (
                "filter",
                "lua-filter",
                "template",
                "defaults",
                "include-in-header",
                "include-before-body",
                "include-after-body",
                "extract-media",
                "resource-path",
                "no-check-certificate",
                "pdf-engine",
                "url",
                "args",
            )
        ),
        {**IMPORT, "from": "https://example.test/source"},
        {**IMPORT, "from": "markdown;another-command"},
        {**IMPORT, "to": "./writer.lua"},
        {**IMPORT, "from": "markdown+raw_html"},
        {**IMPORT, "to": "pdf"},
        {**IMPORT, "standalone": 1},
        {**IMPORT, "extensions": "+smart"},
        {**IMPORT, "extensions": ["--filter", "+valid argument"]},
        {**IMPORT, "extensions": [1]},
        {**IMPORT, "limits": 2},
        {**IMPORT, "limits": {"unknown": 2}},
        {**IMPORT, "limits": {"max_stdin_bytes": 0}},
    ],
)
def test_rejects_non_allowlisted_settings_before_any_process(pandoc_module, fake_pandoc, settings):
    with pytest.raises(AdapterExecutionError, match="Pandoc"):
        build(pandoc_module, settings)
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize(
    ("settings", "target"),
    [
        ({"from": "markdown", "to": "html"}, XHTML),
        ({"from": "json", "to": "json"}, AST_FORMAT),
        (EXPORT, AST_FORMAT),
        (EXPORT, XML_AST_FORMAT),
        (IMPORT, replace(AST_FORMAT, representation="binary")),
        (IMPORT, XHTML),
        (EXPORT, FormatRef("application/pdf", representation="binary")),
        (EXPORT, replace(XHTML, representation="resource-package")),
        (EXPORT, None),
        ({"from": "json", "to": "chunkedhtml"}, XHTML),
    ],
)
def test_rejects_incompatible_ports_before_any_process(
    pandoc_module, fake_pandoc, settings, target
):
    with pytest.raises(AdapterExecutionError, match="Pandoc"):
        build(pandoc_module, settings, target)
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize("transport", [None, "in-process", "runner", "service"])
def test_only_cli_transport_is_supported(pandoc_module, fake_pandoc, transport):
    provider = pandoc_module.provider()
    assert provider.supports_transport("cli", None)
    assert provider.supports_transport("cli", None, probe_context())
    assert not provider.supports_transport(transport, None)
    with pytest.raises(CapabilityUnavailable, match="cli"):
        build(pandoc_module, IMPORT, transport=transport)
    assert fake_pandoc.calls() == []


def test_explicit_executable_override_never_falls_back(pandoc_module, fake_pandoc):
    paths = {"pandoc": "pandoc"}  # An override is a file path, not a search command.
    provider = pandoc_module.provider()
    assert not provider.probe(probe_context(paths)).available
    assert not provider.supports_transport("cli", None, probe_context(paths))
    with pytest.raises(CapabilityUnavailable, match="absolute executable path"):
        build(pandoc_module, IMPORT, paths=paths)
    assert fake_pandoc.calls() == []


def test_executable_lost_after_adapter_preparation(pandoc_module, fake_pandoc):
    adapter = build(pandoc_module, IMPORT)
    fake_pandoc.executable.chmod(0o644)
    with pytest.raises(CapabilityUnavailable, match="not executable") as caught:
        convert(adapter, document(as_xdm("hello")))
    assert caught.value.remediation is not None
    assert isinstance(caught.value.__cause__, AdapterExecutionError)
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize(
    ("settings", "target", "message"),
    [
        ({"from": "rst", "to": "json"}, AST_FORMAT, "reader 'rst'"),
        ({"from": "json", "to": "rst"}, XHTML, "writer 'rst'"),
    ],
)
def test_requires_observed_reader_and_writer(pandoc_module, fake_pandoc, settings, target, message):
    source = document(as_xdm("hello")) if target == AST_FORMAT else ast_document()
    with pytest.raises(CapabilityUnavailable, match=message):
        convert(build(pandoc_module, settings, target), source)
    assert len(fake_pandoc.calls()) == 3
    assert all("--sandbox" not in call[0] for call in fake_pandoc.calls())


@pytest.mark.parametrize(
    ("response", "limits", "message"),
    [
        ({"status": 9, "stderr": b"cannot convert\xff".hex()}, {}, "status 9.*cannot convert"),
        ({"delay": 5}, {"max_time_seconds": 0.2}, "timeout"),
        ({"stdout": (b"x" * 16384).hex()}, {"max_stdout_bytes": 8}, "stdout"),
        ({"stderr": (b"x" * 16384).hex()}, {"max_stderr_bytes": 8}, "stderr"),
    ],
)
def test_execution_failure_is_operational(pandoc_module, fake_pandoc, response, limits, message):
    fake_pandoc.respond(conversion=response)
    with pytest.raises(AdapterExecutionError, match=message) as caught:
        convert(build(pandoc_module, {**IMPORT, "limits": limits}), document(as_xdm("hello")))
    assert caught.value.reason == "conversion"
    assert not hasattr(caught.value, "report")
    assert len([call for call in fake_pandoc.calls() if "--sandbox" in call[0]]) <= 1


def test_stdin_budget_applies_before_probe_or_conversion(pandoc_module, fake_pandoc):
    with pytest.raises(AdapterExecutionError, match=r"stdin.*2"):
        convert(
            build(
                pandoc_module,
                {**IMPORT, "limits": {"max_stdin_bytes": 3}},
                budgets={"max_stdin_bytes": 2, "unrelated": 0},
            ),
            document(as_xdm("é!")),
        )
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize(
    ("field", "value", "error", "message"),
    [
        ("max_stdin_bytes", True, TypeError, "max_stdin_bytes"),
        ("max_stdin_bytes", 0, ValueError, "max_stdin_bytes"),
        ("max_stdout_bytes", -1, ValueError, "max_stdout_bytes"),
        ("max_stderr_bytes", 0.1, TypeError, "max_stderr_bytes"),
        ("max_time_seconds", 0, ValueError, "timeout_seconds"),
        ("max_time_seconds", float("inf"), ValueError, "timeout_seconds"),
    ],
)
def test_limits_validate_all_fields(pandoc_module, field, value, error, message):
    with pytest.raises(error, match=message):
        pandoc_module.PandocLimits(**{field: value})


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        b"\xff",
        b"[]",
        b"{}",
        b'{"pandoc-api-version": [1, 23], "x": NaN}',
        b'{"pandoc-api-version": [1], "pandoc-api-version": [2]}',
        *(
            json.dumps({**AST, "pandoc-api-version": value}).encode()
            for value in ([], [True], [-1], [1.0], "1.23")
        ),
        json.dumps({**AST, "meta": []}).encode(),
        json.dumps({**AST, "blocks": {}}).encode(),
    ],
)
def test_import_rejects_malformed_ast(pandoc_module, fake_pandoc, payload):
    fake_pandoc.respond(conversion={"stdout": payload.hex()})
    with pytest.raises(AdapterExecutionError, match="Pandoc AST") as caught:
        convert(build(pandoc_module, IMPORT), document(as_xdm("hello")))
    assert caught.value.reason == "conversion"


def test_import_rejects_declared_api_version_mismatch(pandoc_module, fake_pandoc):
    with pytest.raises(AdapterExecutionError, match=r"1\.23.*2\.0"):
        convert(
            build(pandoc_module, IMPORT, replace(AST_FORMAT, version="2.0")),
            document(as_xdm("hello")),
        )


def ast_document(version="1.23", payload=AST_BYTES):
    return document(from_json(payload).to_xdm(), replace(AST_FORMAT, version=version))


@pytest.mark.parametrize(
    ("writer", "target", "output"),
    [
        ("docx", DOCX, b"PK\x00\xff"),
        ("html", HTML_TEXT, "<p>Café</p>".encode()),
        ("html", XHTML, '<html xmlns="http://www.w3.org/1999/xhtml">Café</html>'.encode()),
        ("html", FormatRef("application/xml", representation="xdm-document"), b"<doc>Cafe</doc>"),
    ],
)
def test_export_uses_native_json_and_declared_payload_type(
    pandoc_module, fake_pandoc, writer, target, output
):
    fake_pandoc.respond(conversion={"stdout": output.hex()})
    adapter = build(
        pandoc_module,
        {**EXPORT, "to": writer, "extensions": ["-smart"]},
        target,
        exporting=True,
    )
    assert isinstance(adapter, pandoc_module.PandocExportAdapter)
    source = ast_document()
    converted = convert(adapter, source)
    assert converted.format == target
    assert converted.provenance.parents == (source.provenance,)
    (item,) = converted.xdm
    if target.representation == "binary":
        assert isinstance(item, XdmAtomic)
        assert isinstance(item.value, Base64Binary)
        assert item.value.to_bytes() == output
    elif target.representation == "xdm-document":
        assert isinstance(item, XdmDocument)
        assert converted.tree is item
        assert item.source_index.content == output
    else:
        assert isinstance(item, XdmAtomic)
        assert item.value == output.decode()
    args, stdin, *_ = fake_pandoc.calls()[-1]
    assert args == ["--sandbox", "--from=json", f"--to={writer}-smart", "-o", "-"]
    assert json.loads(bytes.fromhex(stdin)) == AST


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (lambda: ast_document("2.0"), r"1\.23.*2\.0"),
        (lambda: ast_document(payload=b"{}"), "Pandoc AST"),
        (lambda: document((XdmDocument.parse(b"<a/>"),), AST_FORMAT), "Pandoc AST"),
        (lambda: document(as_xdm("hello")), "Pandoc AST"),
    ],
)
def test_export_rejects_bad_input_before_any_process(pandoc_module, fake_pandoc, source, message):
    with pytest.raises(AdapterExecutionError, match=message):
        convert(build(pandoc_module, EXPORT, XHTML, exporting=True), source())
    assert fake_pandoc.calls() == []


def test_export_rejects_non_utf8_text_result(pandoc_module, fake_pandoc):
    fake_pandoc.respond(conversion={"stdout": b"\xff".hex()})
    with pytest.raises(AdapterExecutionError, match="UTF-8"):
        convert(build(pandoc_module, EXPORT, HTML_TEXT, exporting=True), ast_document(version=None))


@pytest.mark.parametrize(
    "output",
    [
        b"<html>",
        b"<p>one</p><p>two</p>",
        b'<p xmlns="http://www.w3.org/1999/xhtml">fragment</p>',
        b'<!DOCTYPE html SYSTEM "https://example.invalid/html.dtd">'
        b'<html xmlns="http://www.w3.org/1999/xhtml"/>',
    ],
)
def test_export_rejects_invalid_xhtml_documents(pandoc_module, fake_pandoc, output):
    fake_pandoc.respond(conversion={"stdout": output.hex()})
    with pytest.raises(AdapterExecutionError, match=r"Pandoc.*document") as caught:
        convert(build(pandoc_module, EXPORT, XHTML, exporting=True), ast_document())
    assert caught.value.reason == "conversion"


def test_real_pandoc_round_trip(pandoc_module):
    probe = pandoc_module.provider().probe(probe_context())
    if not probe.available:
        message = f"{probe.remediation.summary} {probe.details['error']}"
        if os.environ.get("PYXSD_REQUIRE_PANDOC") == "1":
            pytest.fail(message)
        pytest.skip(message)
    ast = convert(build(pandoc_module, IMPORT), document(as_xdm("# Café")))
    rendered = convert(build(pandoc_module, EXPORT, HTML_TEXT, exporting=True), ast)
    assert ast.format.version
    assert rendered.format == HTML_TEXT
    assert isinstance(rendered.xdm[0], XdmAtomic)
    assert "Café</h1>" in rendered.xdm[0].value

    standalone = build(pandoc_module, {**EXPORT, "standalone": True}, XHTML, exporting=True)
    rendered_document = convert(standalone, ast)
    assert rendered_document.format == XHTML
    (item,) = rendered_document.xdm
    assert isinstance(item, XdmDocument)
    assert item.root_element.name == "{http://www.w3.org/1999/xhtml}html"
    assert "Café" in item.string_value


def xml_schema_record():
    path = (
        CATALOG_SRC
        / "pyxsd_catalog"
        / "manifests"
        / "resources"
        / "pandoc"
        / "pandoc-xml-validation.rnc"
    )
    content = path.read_bytes()
    return ResourceRecord(
        "pyxsd.official",
        "pandoc-xml-validation-rnc",
        "1",
        path=str(path),
        sha256=sha256(content).hexdigest(),
        byte_size=len(content),
        media_type="application/relax-ng-compact-syntax",
        license="GPL-2.0-or-later",
        role="Pandoc XML validation grammar",
    )


@pytest.fixture
def xml_resources(pandoc_module, tmp_path):
    record = xml_schema_record()
    store = VerifiedResourceStore(ResourceCache(tmp_path / "resources"))
    return {"schema": store.read_local(record, provenance=record.provenance)}


def xml_document(payload=XML_AST, version=None):
    return document(
        (XdmDocument.parse(payload, source_name="source.xml"),),
        replace(XML_AST_FORMAT, version=version),
    )


def respond_xml(fake_pandoc, payload, **overrides):
    fake_pandoc.respond(
        **{
            "--list-input-formats": XML_READERS,
            "--list-output-formats": XML_WRITERS,
            "conversion": {"stdout": payload.hex()},
            **overrides,
        }
    )


@pytest.mark.parametrize(
    "schema", [XML_IMPORT["schema"], XML_SCHEMA_ID], ids=["relative", "absolute"]
)
def test_xml_round_trip_preserves_version_schema_and_source(
    pandoc_module, fake_pandoc, xml_resources, schema
):
    respond_xml(fake_pandoc, XML_AST)
    source = document((XdmDocument.parse(b"<p>Hello</p>"),), XHTML)
    ast = convert(
        build(
            pandoc_module,
            {**XML_IMPORT, "extensions": ["-raw_html"], "schema": schema},
            XML_AST_FORMAT,
            resources=xml_resources,
        ),
        source,
    )
    assert ast.format == replace(XML_AST_FORMAT, version="1.23")
    assert ast.tree.root_element.name == "Pandoc"
    assert ast.tree.root_element.attributes[0].string_value == "1,23"
    assert ast.tree.root_element.source_span().start == 0
    assert ast.provenance.parents == (source.provenance,)
    assert fake_pandoc.calls()[-1][0] == [
        "--sandbox",
        "--from=html-raw_html",
        "--to=xml",
        "-o",
        "-",
        "--standalone",
    ]

    respond_xml(fake_pandoc, b"PK\x00\xff")
    result = convert(
        build(
            pandoc_module,
            {**XML_EXPORT, "schema": schema},
            DOCX,
            exporting=True,
            resources=xml_resources,
        ),
        ast,
    )
    assert result.xdm[0].value.to_bytes() == b"PK\x00\xff"
    assert result.provenance.parents == (ast.provenance,)
    for snapshot in (ast, result):
        assert snapshot.provenance.source == source.provenance.source
        assert snapshot.provenance.details == {
            "pandoc-version": "3.14",
            "pandoc-api-version": "1,23",
            "schema": XML_SCHEMA_ID,
            "schema-sha256": "c235e604439803494bcac5c0a5c236ab87496fe28d49fe21d8670174369cc08b",
        }
    args, stdin, *_ = fake_pandoc.calls()[-1]
    assert args == ["--sandbox", "--from=xml", "--to=docx", "-o", "-"]
    assert XdmDocument.parse(bytes.fromhex(stdin)).root_element.name == "Pandoc"


@pytest.mark.parametrize(
    ("payload", "version", "message"),
    [
        (b"<Pandoc>", None, "XML"),
        (AST_BYTES, None, "XML"),
        (b'<Pandoc xmlns="urn:wrong"/>', None, "unnamespaced Pandoc"),
        (
            b'<Pandoc api-version="1,23">\n<meta/><blocks><Invalid/></blocks></Pandoc>',
            None,
            r"<Pandoc output>/.*/Invalid\[1\].*schema",
        ),
        (XML_AST.replace(b"1,23", b"invalid"), None, "api-version"),
        (XML_AST, "2.0", r"1\.23.*2\.0"),
    ],
)
def test_xml_import_fails_without_fallback(
    pandoc_module, fake_pandoc, xml_resources, payload, version, message
):
    respond_xml(fake_pandoc, payload)
    adapter = build(
        pandoc_module,
        XML_IMPORT,
        replace(XML_AST_FORMAT, version=version),
        resources=xml_resources,
    )
    with pytest.raises(AdapterExecutionError, match=message) as caught:
        convert(adapter, document(as_xdm("hello")))
    assert "<Pandoc output>" in str(caught.value)
    assert [call[0][2] for call in fake_pandoc.calls() if "--sandbox" in call[0]] == ["--to=xml"]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (lambda: document(as_xdm("<Pandoc>"), XML_AST_FORMAT), "XDM document"),
        (ast_document, "Pandoc XML AST"),
        (lambda: xml_document(b"<wrong/>"), "unnamespaced Pandoc"),
        (
            lambda: xml_document(
                b'<Pandoc api-version="1,23">\n<meta/><blocks><Invalid/></blocks></Pandoc>'
            ),
            r"source.xml/.*/Invalid\[1\].*schema",
        ),
        (lambda: xml_document(XML_AST.replace(b"1,23", b"invalid")), "api-version"),
        (lambda: xml_document(version="2.0"), r"1\.23.*2\.0"),
    ],
)
def test_xml_export_rejects_invalid_input_before_pandoc(
    pandoc_module, fake_pandoc, xml_resources, source, message
):
    adapter = build(pandoc_module, XML_EXPORT, DOCX, exporting=True, resources=xml_resources)
    with pytest.raises(AdapterExecutionError, match=message) as caught:
        convert(adapter, source())
    assert "source" in str(caught.value)
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize("exporting", [False, True])
@pytest.mark.parametrize(
    ("option", "reported", "message"),
    [
        ("--list-input-formats", b"html\njson\n", "reader 'xml'"),
        ("--list-output-formats", b"docx\njson\n", "writer 'xml'"),
        ("--version", b"pandoc 3.7.9\n", "Pandoc 3.8"),
    ],
)
def test_xml_routes_require_both_xml_formats_and_minimum_version(
    pandoc_module, fake_pandoc, xml_resources, exporting, option, reported, message
):
    respond_xml(fake_pandoc, XML_AST, **{option: {"stdout": reported.hex()}})
    adapter = build(
        pandoc_module,
        XML_EXPORT if exporting else XML_IMPORT,
        DOCX if exporting else XML_AST_FORMAT,
        exporting=exporting,
        resources=xml_resources,
    )
    source = xml_document() if exporting else document(as_xdm("hello"))
    with pytest.raises(CapabilityUnavailable, match=message) as caught:
        convert(adapter, source)
    assert "source" in str(caught.value)
    assert all("--sandbox" not in call[0] for call in fake_pandoc.calls())


def test_xml_requires_verified_schema_and_canonical_import_target(pandoc_module, fake_pandoc):
    with pytest.raises(AdapterExecutionError, match=r"verified.*schema"):
        build(pandoc_module, XML_IMPORT, XML_AST_FORMAT)
    with pytest.raises(AdapterExecutionError, match="XDM document target"):
        build(pandoc_module, XML_IMPORT, AST_FORMAT)
    with pytest.raises(AdapterExecutionError, match="exactly one 'xml' endpoint"):
        build(pandoc_module, {**XML_IMPORT, "from": "xml"}, XML_AST_FORMAT)
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize(
    ("writer", "target"),
    [
        ("docx", None),
        ("docx", XHTML),
        ("docx", FormatRef("application/epub+zip", representation="binary")),
        ("epub", DOCX),
    ],
)
def test_xml_export_requires_an_explicit_binary_docx_target(
    pandoc_module, fake_pandoc, xml_resources, writer, target
):
    with pytest.raises(AdapterExecutionError, match="binary DOCX target"):
        build(
            pandoc_module,
            {**XML_EXPORT, "to": writer},
            target,
            exporting=True,
            resources=xml_resources,
        )
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize(
    ("reader", "writer", "target"),
    [("json", "xml", XML_AST_FORMAT), ("xml", "json", AST_FORMAT)],
)
def test_rejects_mixed_json_and_xml_ast_endpoints(
    pandoc_module, fake_pandoc, reader, writer, target
):
    with pytest.raises(AdapterExecutionError, match="cannot combine 'xml' and 'json'"):
        build(pandoc_module, {"from": reader, "to": writer}, target, exporting=reader == "json")
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize(
    ("schema", "record_name", "suffix"),
    [
        pytest.param("resource/foreign@1", "pandoc-xml-validation-rnc", b"", id="wrong-setting"),
        pytest.param(XML_SCHEMA_ID, "foreign", b"", id="wrong-record-id"),
        pytest.param(XML_SCHEMA_ID, "pandoc-xml-validation-rnc", b"\n", id="wrong-digest"),
    ],
)
def test_xml_import_rejects_mismatched_schema_pin(
    pandoc_module, fake_pandoc, xml_resources, tmp_path, schema, record_name, suffix
):
    record = xml_schema_record()
    content = xml_resources["schema"].read_bytes() + suffix
    altered = replace(
        record,
        name=record_name,
        path=str(tmp_path / "grammar.rnc"),
        provenance=None,
        sha256=sha256(content).hexdigest(),
        byte_size=len(content),
    )
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    resource = store.read_local(altered, content=content)
    with pytest.raises(AdapterExecutionError, match=r"verified.*schema"):
        build(
            pandoc_module,
            {**XML_IMPORT, "schema": schema},
            XML_AST_FORMAT,
            resources={"schema": resource},
        )
    assert fake_pandoc.calls() == []


def test_xml_import_rejects_corrupt_pinned_schema(pandoc_module, fake_pandoc, tmp_path):
    record = xml_schema_record()
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    path = tmp_path / "failed.rnc"
    path.write_bytes(b" " * record.byte_size)
    source = store.read_local(replace(record, path=str(path), provenance=None))
    with pytest.raises(AdapterExecutionError, match=r"could not load .* schema: .*SHA-256"):
        build(pandoc_module, XML_IMPORT, XML_AST_FORMAT, resources={"schema": source})
    assert fake_pandoc.calls() == []


def test_xml_export_reports_structural_conversion_depth(pandoc_module, fake_pandoc, xml_resources):
    depth = sys.getrecursionlimit() + 1
    nested = XML_AST.replace(b"<Para>Hello</Para>", b"<Div>" * depth + b"</Div>" * depth)
    adapter = build(pandoc_module, XML_EXPORT, DOCX, exporting=True, resources=xml_resources)
    with pytest.raises(AdapterExecutionError, match=r"source.xml.*could not validate") as caught:
        convert(adapter, xml_document(nested))
    assert isinstance(caught.value.__cause__, RecursionError)
    assert fake_pandoc.calls() == []


def test_xml_export_reports_serialization_failure(
    pandoc_module, fake_pandoc, xml_resources, monkeypatch
):
    def fail_serialization(*args):
        raise XsltSerializationError("cannot serialize", code="SERE0008")

    monkeypatch.setattr(pandoc_module, "encode_xdm", fail_serialization)
    adapter = build(pandoc_module, XML_EXPORT, DOCX, exporting=True, resources=xml_resources)
    with pytest.raises(AdapterExecutionError, match="source: Pandoc could not encode the XML AST"):
        convert(adapter, xml_document())
    assert fake_pandoc.calls() == []


@pytest.mark.parametrize("content", ["empty", "multiple-roots", "outside-text"])
def test_xml_export_requires_one_xml_root_in_a_constructed_document(
    pandoc_module, fake_pandoc, xml_resources, content
):
    root = XdmDocument.parse(XML_AST).root_element
    nodes = {
        "empty": (),
        "multiple-roots": (root, root),
        "outside-text": (*as_xdm("content outside the root"), root),
    }
    tree = build_result_tree(nodes[content])
    adapter = build(pandoc_module, XML_EXPORT, DOCX, exporting=True, resources=xml_resources)
    with pytest.raises(AdapterExecutionError, match=r"<result>.*one XML root"):
        convert(adapter, document((tree,), XML_AST_FORMAT))
    assert fake_pandoc.calls() == []
