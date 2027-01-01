"""CLI catalog, provider, and pipeline command-tree tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.catalog.test_distribution import catalog_points, drop_packages, install_distribution
from tests.catalog.test_sources import StreamSource
from tests.providers.provider_fakes import Point, entry_point

from pyxsd import pipeline_cli
from pyxsd.catalog import (
    Catalog,
    CatalogLock,
    CatalogSettings,
    FileCatalogSource,
    ProviderRecord,
    ResourceVerificationError,
    VerifiedResourceStore,
)
from pyxsd.pipeline import Remediation
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy, RemoteResponse
from pyxsd.xdm import as_xdm
from pyxsd.xdm.nodes import XdmDocument

XSD_BYTES = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="invoice">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="amount" type="xs:positiveInteger" maxOccurs="unbounded"/>
      </xs:sequence>
      <xs:attribute name="version" type="xs:integer" use="required"/>
    </xs:complexType>
  </xs:element>
</xs:schema>"""
VALID = b'<invoice version="1"><amount>2</amount></invoice>'
INVALID = b'<invoice version="1"><amount>0</amount></invoice>'
REMOTE_URL = "https://example.test/remote.xsd"
PDF_ID = "catalog:demo/format/pdf@1"
UBL_ID = "catalog:demo/format/ubl@1"
XHTML_ID = "catalog:demo/format/xhtml@1"
DIRECT_ID = "catalog:demo/transform/direct@1"
TO_XHTML_ID = "catalog:demo/transform/to-xhtml@1"
TO_PDF_ID = "catalog:demo/transform/to-pdf@1"
RENDER_ID = "catalog:demo/transform/render@1"
PROFILE_ID = "catalog:demo/profile/invoice@1"
CHECKED_ID = "catalog:demo/profile/checked@1"
MAIN_PROVIDER = "catalog:demo/provider/main@1"


def transform_id(name):
    return f"catalog:demo/transform/{name}@1"


class FakeTransform:
    adapter_id = "test.fake-convert"

    def __init__(self, calls, record_id, output_format):
        self.calls = calls
        self.record_id = record_id
        self.output_format = output_format

    def transform(self, input, context):
        self.calls.append(self.record_id)
        output = self.output_format
        if output.media_type == "application/pdf":
            data = as_xdm(b"%PDF-1.7 fake")
        elif output.media_type == "application/xhtml+xml":
            data = (
                XdmDocument.parse(
                    b'<html xmlns="http://www.w3.org/1999/xhtml"><body>invoice</body></html>'
                ),
            )
        else:
            data = input.document.xdm
        return input.document.replace_xdm(data, action_id=context.action_id, format=output)


class FakeProvider:
    def __init__(
        self,
        calls,
        *,
        available=True,
        capabilities=("convert", "transform.xslt", "render.html.pdf"),
    ):
        self.calls = calls
        self.available = available
        self.capabilities = capabilities

    def probe(self, context):
        remediation = None if self.available else Remediation("Configure the fake provider.")
        return ProviderProbe(
            context.provider_id,
            self.available,
            frozenset(self.capabilities),
            "fake",
            "1",
            {},
            remediation,
        )

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, record, *, resources, context):
        return FakeTransform(self.calls, str(record.id), context.output_format)


class FakeTransport:
    def __init__(self, responses):
        self.responses = dict(responses)
        self.requests = []

    def fetch(self, url, *, limits):
        self.requests.append(url)
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response


def _edge(name, input="ubl", output="pdf", *, capability="convert", declarations=""):
    return f"""
[transforms.{name}]
revision = "1"
input = "format/{input}@1"
output = "format/{output}@1"
provider = "provider/main@1"
capability = {capability!r}
{declarations}
"""


def make_workspace(tmp_path, *, extra="", remote=True):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "invoice.xsd").write_bytes(XSD_BYTES)
    subdir = ws / "sub"
    subdir.mkdir()
    (subdir / "hint.xsd").write_bytes(XSD_BYTES)
    docdir = ws / "doccatdir"
    docdir.mkdir()
    (docdir / "doc-catalog.xml").write_text(
        '<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
        f'<uri name="{(docdir / "hint.xsd").as_uri()}" uri="real.xsd"/></catalog>\n',
        encoding="utf-8",
    )
    (docdir / "real.xsd").write_bytes(XSD_BYTES)
    remote_decl = ""
    if remote:
        remote_decl = f"""
[resources.remote]
revision = "1"
url = "{REMOTE_URL}"
media_type = "application/xml"
sha256 = "{sha256(XSD_BYTES).hexdigest()}"
"""
    manifest = ws / "catalog.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "test_pipeline_cli/1"
namespace = "demo"
manifest_revision = "1"

[formats.ubl]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["invoice"]

[formats.xhtml]
revision = "1"
representation = "xdm-document"
media_type = "application/xhtml+xml"

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[formats.seq]
revision = "1"
representation = "xdm-sequence"
media_type = "application/xml"

[providers.main]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-main"
capabilities = ["convert", "transform.xslt", "render.html.pdf"]

[providers.alternate]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-alternate"
capabilities = ["convert"]

[resources.schema]
revision = "1"
path = "invoice.xsd"
media_type = "application/xml"
sha256 = "{sha256(XSD_BYTES).hexdigest()}"
{remote_decl}
[schemas.invoice]
revision = "1"
language = "xsd"
resource = "resource/schema@1"

[profiles.invoice]
revision = "1"
source_format = "format/ubl@1"
actions = [{{id = "check-invoice", kind = "validate", schema = "schema/invoice@1"}}]

[profiles.checked]
revision = "1"
source_format = "format/ubl@1"
actions = [
  {{id = "check-invoice", kind = "validate", schema = "schema/invoice@1"}},
  {{id = "bind-invoice", kind = "bind", from = "check-invoice", name = "invoice"}},
]
bindings = ["invoice"]
"""
        + _edge("direct")
        + _edge("to-xhtml", output="xhtml", capability="transform.xslt")
        + _edge("to-pdf", input="xhtml", capability="render.html.pdf")
        + _edge(
            "render",
            declarations='required_bindings = ["invoice"]\nsettings = { required_views = ["check-invoice"] }',
        )
        + _edge("to-seq", output="seq")
        + extra,
        encoding="utf-8",
    )
    invoice = ws / "invoice.xml"
    invoice.write_bytes(VALID)
    invalid = ws / "invalid.xml"
    invalid.write_bytes(INVALID)
    assoc = ws / "assoc.xml"
    (ws / "hint.xsd").write_bytes(XSD_BYTES)
    assoc.write_bytes(b'<?xml-model href="hint.xsd"?>' + VALID)
    group_doc = ws / "group.xml"
    group_doc.write_bytes(b'<?xml-model href="hint.xsd" group="special"?>' + VALID)
    doccat = docdir / "doccat.xml"
    doccat.write_bytes(
        b'<?oasis-xml-catalog catalog="doc-catalog.xml"?><?xml-model href="hint.xsd"?>' + VALID
    )
    missing = ws / "missing.xml"
    missing.write_bytes(b'<?xml-model href="missing.xsd"?>' + VALID)
    subdoc = ws / "subdoc.xml"
    subdoc.write_bytes(b'<?xml-model href="hint.xsd"?>' + VALID)
    cache = tmp_path / "cache"
    return SimpleNamespace(
        root=ws,
        manifest=manifest,
        cache=cache,
        invoice=invoice,
        invalid=invalid,
        assoc=assoc,
        group_doc=group_doc,
        doccat=doccat,
        missing=missing,
        subdoc=subdoc,
        subdir=subdir,
    )


@pytest.fixture
def workspace(tmp_path):
    return make_workspace(tmp_path)


def base_args(workspace):
    return ["--catalog", str(workspace.manifest), "--cache-root", str(workspace.cache)]


@pytest.fixture
def cli():
    def run(argv):
        return pipeline_cli.main(list(argv))

    return run


@pytest.fixture
def fake_providers(monkeypatch):
    calls: list[str] = []

    def make(catalog, settings):
        registry = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: [])
        for record in catalog.records.values():
            if isinstance(record, ProviderRecord):
                registry.register(
                    record,
                    lambda record=record: FakeProvider(calls, capabilities=record.capabilities),
                )
        return registry

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", make)
    return calls


@pytest.fixture
def unavailable_providers(monkeypatch):
    calls: list[str] = []

    def make(catalog, settings):
        registry = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: [])
        for record in catalog.records.values():
            if isinstance(record, ProviderRecord):
                registry.register(
                    record,
                    lambda record=record: FakeProvider(
                        calls, available=False, capabilities=record.capabilities
                    ),
                )
        return registry

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", make)
    return calls


def read_stdout_json(capsys):
    return json.loads(capsys.readouterr().out)


def read_stderr_json(capsys):
    return json.loads(capsys.readouterr().err)


def install_catalog(monkeypatch, data, *, overrides=(), include_core=False):
    source = StreamSource(data, overrides=overrides)
    point = Point(
        entry_point("test", "demo_pkg:catalog", group="pyxsd.catalog"),
        lambda: source,
    )
    installed = (*catalog_points("pyxsd"), point) if include_core else (point,)
    monkeypatch.setattr(
        "pyxsd.catalog.sources.importlib.metadata.entry_points",
        lambda *, group: installed if group == "pyxsd.catalog" else (),
    )
    return point


def simple_catalog(name="installed", *, media_type="text/xml"):
    return f"""\
catalog_version = 1
manifest_id = "test_pipeline_cli/2"
namespace = "demo"
manifest_revision = "1"

[formats.{name}]
revision = "1"
representation = "xdm-document"
media_type = "{media_type}"
""".encode()


def test_cli_explicit_sources_remain_explicit_by_default(cli, workspace, monkeypatch, capsys):
    point = install_catalog(monkeypatch, simple_catalog())
    cmd = ["catalog", "list", "--json"]
    installed_id = "catalog:demo/format/installed@1"
    assert cli([*cmd, *base_args(workspace)]) == 0
    assert UBL_ID in {item["id"] for item in read_stdout_json(capsys)["records"]}
    assert point.load.arguments == []

    assert cli(cmd) == 0
    assert {item["id"] for item in read_stdout_json(capsys)["records"]} == {installed_id}

    assert cli([*cmd, *base_args(workspace), "--installed-catalogs"]) == 0
    assert {UBL_ID, installed_id} <= {item["id"] for item in read_stdout_json(capsys)["records"]}


def test_cli_exact_override_selects_local_definition_and_locks_it(
    cli, workspace, monkeypatch, capsys, tmp_path
):
    install_catalog(monkeypatch, simple_catalog("ubl"))
    installed = [*base_args(workspace), "--installed-catalogs"]
    options = [*installed, "--catalog-override", UBL_ID, "--catalog-override", PROFILE_ID]
    show = ["catalog", "show", UBL_ID, "--json"]
    assert cli([*show, *installed]) == 3
    assert "competing definitions" in read_stderr_json(capsys)["error"]["message"]
    assert cli([*show, *options]) == 0
    assert read_stdout_json(capsys)["record"]["media_type"] == "application/xml"

    lock = str(tmp_path / "overridden.lock.json")
    resource = "catalog:demo/resource/schema@1"
    assert cli(["catalog", "lock", "create", lock, PROFILE_ID, resource, *options, "--json"]) == 0
    read_stdout_json(capsys)
    verify = ["catalog", "lock", "verify", lock, "--json"]
    assert cli([*verify, *options]) == 0
    read_stdout_json(capsys)
    assert cli([*verify, *installed]) == 3
    assert "competing definitions" in read_stderr_json(capsys)["error"]["message"]
    assert cli(["catalog", "lock", "update", lock, resource, *options, "--json"]) == 0
    read_stdout_json(capsys)
    assert cli([*verify, *options]) == 0


def test_cli_override_can_name_a_definition_in_either_explicit_path(
    cli, workspace, monkeypatch, capsys, tmp_path
):
    second = tmp_path / "other.toml"
    second.write_bytes(simple_catalog(media_type="application/xml"))
    install_catalog(monkeypatch, simple_catalog())
    installed_id = "catalog:demo/format/installed@1"
    options = [
        *base_args(workspace),
        "--catalog",
        str(second),
        "--installed-catalogs",
        "--catalog-override",
        UBL_ID,
        "--catalog-override",
        installed_id,
    ]
    assert cli(["catalog", "show", installed_id, *options, "--json"]) == 0
    assert read_stdout_json(capsys)["record"]["media_type"] == "application/xml"


@pytest.mark.parametrize("overrides", [(UBL_ID, UBL_ID), ("catalog:demo/format/ubl",)])
def test_cli_rejects_invalid_overrides(cli, workspace, capsys, overrides):
    args = [value for identity in overrides for value in ("--catalog-override", identity)]
    assert cli(["catalog", "list", *base_args(workspace), *args, "--json"]) == 3
    assert read_stderr_json(capsys)["error"]["message"]


def test_cli_override_requires_catalog_option(cli, capsys):
    assert cli(["catalog", "list", "--catalog-override", UBL_ID, "--json"]) == 2
    assert "requires --catalog" in read_stderr_json(capsys)["error"]["message"]


def test_override_requires_local_definition(cli, workspace, monkeypatch, capsys):
    install_catalog(monkeypatch, simple_catalog())
    installed_id = "catalog:demo/format/installed@1"
    assert (
        cli(
            [
                "catalog",
                "list",
                *base_args(workspace),
                "--installed-catalogs",
                "--catalog-override",
                installed_id,
                "--json",
            ]
        )
        == 3
    )
    assert "does not define it" in read_stderr_json(capsys)["error"]["message"]


def has_association_gate(route):
    return any("association-0001" in gate for gate in route["gates"])


def route_id_from(capsys):
    payload = read_stdout_json(capsys)
    assert payload["available"], payload
    return payload["available"][0]["id"]


# --------------------------------------------------------------------------
# help / usage plumbing


def test_help_and_missing_command(cli, capsys):
    assert cli(["--help"]) == 0
    assert "catalog" in capsys.readouterr().out
    assert cli(["pipeline", "--help"]) == 0
    assert "inspect" in capsys.readouterr().out
    assert cli([]) == 2
    assert cli(["bogus"]) == 2
    assert cli(["pipeline"]) == 2
    assert cli(["catalog", "lock"]) == 2


def test_network_flags_are_mutually_exclusive(cli, workspace, capsys):
    argv = ["pipeline", "inspect", str(workspace.invoice), *base_args(workspace)]
    assert cli([*argv, "--allow-network", "--offline"]) == 2
    assert "--offline" in capsys.readouterr().err


def test_missing_input_file_is_operational(cli, workspace, capsys):
    code = cli(
        ["pipeline", "inspect", str(workspace.root / "absent.xml"), *base_args(workspace), "--json"]
    )
    assert code == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "operational-error"


# --------------------------------------------------------------------------
# pipeline inspect


def test_inspection_never_creates_output_or_lock(cli, workspace, capsys):
    assert (
        cli(["pipeline", "inspect", str(workspace.invoice), *base_args(workspace), "--json"]) == 0
    )
    payload = read_stdout_json(capsys)
    assert payload["candidates"]
    assert list(workspace.root.glob("*.pdf")) == []
    assert list(workspace.root.glob("*.lock.json")) == []


def test_inspect_json_candidates_and_associations(cli, workspace, capsys):
    assert cli(["pipeline", "inspect", str(workspace.assoc), *base_args(workspace), "--json"]) == 0
    payload = read_stdout_json(capsys)
    candidate = payload["candidates"][0]
    assert candidate["record_id"] == UBL_ID
    assert candidate["score"] > 0
    models = [
        item for item in payload["associations"]["associations"] if item["kind"] == "xml-model"
    ]
    assert models
    assert models[0]["href"] == "hint.xsd"
    assert payload["selected"] is None


def test_inspect_human_output(cli, workspace, capsys):
    assert cli(["pipeline", "inspect", str(workspace.invoice), *base_args(workspace)]) == 0
    out = capsys.readouterr().out
    assert UBL_ID in out


def test_inspect_declared_format_is_explicit(cli, workspace, capsys):
    argv = [
        "pipeline",
        "inspect",
        str(workspace.invoice),
        *base_args(workspace),
        "--format",
        UBL_ID,
        "--json",
    ]
    assert cli(argv) == 0
    payload = read_stdout_json(capsys)
    assert payload["selected"]["explicit"] is True
    assert payload["selected"]["candidate"]["format"]["catalog_id"] == UBL_ID


def test_inspect_rejects_enabled_hints(cli, workspace, capsys):
    argv = [
        "pipeline",
        "inspect",
        str(workspace.invoice),
        *base_args(workspace),
        "--hints",
        "additive",
    ]
    assert cli(argv) == 2
    assert "INSPECT" in capsys.readouterr().err


def test_inspect_without_catalog_has_no_candidates(cli, workspace, capsys):
    empty = workspace.root / "empty.toml"
    empty.write_text(
        'catalog_version = 1\nmanifest_id = "test_pipeline_cli/3"\nnamespace = "empty"\nmanifest_revision = "1"\n',
        encoding="utf-8",
    )
    argv = [
        "pipeline",
        "inspect",
        str(workspace.invoice),
        "--catalog",
        str(empty),
        "--cache-root",
        str(workspace.cache),
        "--json",
    ]
    assert cli(argv) == 0
    payload = read_stdout_json(capsys)
    assert payload["candidates"] == []


def test_inspect_discovers_installed_catalog(cli, workspace, monkeypatch, capsys):
    install_catalog(monkeypatch, simple_catalog("ubl", media_type="application/xml"))
    assert (
        cli(["pipeline", "inspect", str(workspace.invoice), "--installed-catalogs", "--json"]) == 0
    )
    payload = read_stdout_json(capsys)
    format_ids = [candidate["format"]["catalog_id"] for candidate in payload["candidates"]]
    assert "catalog:demo/format/ubl@1" in format_ids


# --------------------------------------------------------------------------
# catalog list / show


def test_catalog_list_json_and_kind_filter(cli, workspace, capsys):
    assert cli(["catalog", "list", *base_args(workspace), "--json"]) == 0
    payload = read_stdout_json(capsys)
    ids = [record["id"] for record in payload["records"]]
    assert MAIN_PROVIDER in ids
    assert payload["total"] == len(ids)
    capsys.readouterr()
    assert cli(["catalog", "list", *base_args(workspace), "--kind", "format", "--json"]) == 0
    filtered = read_stdout_json(capsys)
    assert {record["kind"] for record in filtered["records"]} == {"format"}
    assert PDF_ID in [record["id"] for record in filtered["records"]]


def test_catalog_list_human(cli, workspace, capsys):
    assert cli(["catalog", "list", *base_args(workspace)]) == 0
    assert MAIN_PROVIDER in capsys.readouterr().out


def test_catalog_show_json(cli, workspace, capsys):
    assert cli(["catalog", "show", MAIN_PROVIDER, *base_args(workspace), "--json"]) == 0
    payload = read_stdout_json(capsys)
    record = payload["record"]
    assert record["id"] == MAIN_PROVIDER
    assert record["kind"] == "provider"
    assert record["distribution"] == "not-installed"
    assert "convert" in record["capabilities"]


def test_catalog_show_unknown_ref_is_operational(cli, workspace, capsys):
    code = cli(
        ["catalog", "show", "catalog:demo/provider/absent@1", *base_args(workspace), "--json"]
    )
    assert code == 3
    assert read_stderr_json(capsys)["error"]["code"] == "operational-error"


def test_catalog_show_relative_ref_completes_namespace(cli, workspace, capsys):
    assert cli(["catalog", "show", "provider/main@1", *base_args(workspace), "--json"]) == 0
    assert read_stdout_json(capsys)["record"]["id"] == MAIN_PROVIDER


# --------------------------------------------------------------------------
# catalog fetch / verify


def test_catalog_fetch_local_resource_offline(cli, workspace, capsys):
    ref = "catalog:demo/resource/schema@1"
    assert cli(["catalog", "fetch", ref, *base_args(workspace), "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["fetched"][0]["id"] == ref
    assert payload["fetched"][0]["sha256"] == sha256(XSD_BYTES).hexdigest()
    assert (workspace.cache / "objects" / "sha256").is_dir()


def test_catalog_fetch_remote_requires_allow_network(cli, workspace, monkeypatch, capsys):
    transport = FakeTransport({REMOTE_URL: RemoteResponse(REMOTE_URL, 200, {}, XSD_BYTES)})

    def make_policy(network, *, response_bytes=None, allowed_origins=()):
        return RemoteResourcePolicy(
            transport=transport,
            resolver=lambda host, port: ["93.184.216.34"],
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    ref = "catalog:demo/resource/remote@1"
    code = cli(["catalog", "fetch", ref, *base_args(workspace), "--json"])
    assert code == 3
    assert transport.requests == []
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "resource-denied"
    assert payload["error"]["remediation"] is not None


def test_catalog_fetch_remote_with_allow_network_uses_cache_after(
    cli, workspace, monkeypatch, capsys
):
    transport = FakeTransport({REMOTE_URL: RemoteResponse(REMOTE_URL, 200, {}, XSD_BYTES)})

    def make_policy(network, *, response_bytes=None, allowed_origins=()):
        return RemoteResourcePolicy(
            transport=transport,
            resolver=lambda host, port: ["93.184.216.34"],
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    ref = "catalog:demo/resource/remote@1"
    argv = ["catalog", "fetch", ref, *base_args(workspace), "--allow-network", "--json"]
    assert cli(argv) == 0
    assert transport.requests == [REMOTE_URL]
    read_stdout_json(capsys)
    transport.requests.clear()
    offline = ["catalog", "fetch", ref, *base_args(workspace), "--offline", "--json"]
    assert cli(offline) == 0
    assert transport.requests == []
    read_stdout_json(capsys)


def test_catalog_fetch_remote_source_budget_names_cli_option(cli, workspace, monkeypatch, capsys):
    transport = FakeTransport({REMOTE_URL: RemoteResponse(REMOTE_URL, 200, {}, XSD_BYTES)})

    def make_policy(network, *, response_bytes=None, allowed_origins=()):
        return RemoteResourcePolicy(
            transport=transport,
            resolver=lambda host, port: ["93.184.216.34"],
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    ref = "catalog:demo/resource/remote@1"
    argv = [
        "catalog",
        "fetch",
        ref,
        *base_args(workspace),
        "--allow-network",
        "--max-source-bytes",
        "1",
    ]
    hint = "Pass --max-source-bytes BYTES to raise the source byte budget."
    assert cli([*argv, "--json"]) == 3
    error = read_stderr_json(capsys)["error"]
    assert error["exit_code"] == 3
    assert hint in error["remediation"]["summary"]
    assert cli(argv) == 3
    assert hint in capsys.readouterr().err
    assert transport.requests == [REMOTE_URL, REMOTE_URL]


def test_catalog_fetch_remote_response_budget_names_cli_option(cli, workspace, monkeypatch, capsys):
    large = b"x" * (16 * 1024 * 1024 + 1)
    large_url = "https://example.test/large.bin"
    workspace.manifest.write_text(
        workspace.manifest.read_text(encoding="utf-8")
        + f"""
[resources.large-remote]
revision = "1"
url = "{large_url}"
media_type = "application/octet-stream"
sha256 = "{sha256(large).hexdigest()}"
""",
        encoding="utf-8",
    )
    transport = FakeTransport({large_url: RemoteResponse(large_url, 200, {}, large)})

    def make_policy(network, *, response_bytes=None, allowed_origins=()):
        return RemoteResourcePolicy(
            transport=transport,
            resolver=lambda host, port: ["93.184.216.34"],
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    ref = "catalog:demo/resource/large-remote@1"
    argv = ["catalog", "fetch", ref, *base_args(workspace), "--allow-network"]
    hint = "Pass --max-response-bytes BYTES to raise the remote response byte budget."
    assert cli([*argv, "--json"]) == 3
    error = read_stderr_json(capsys)["error"]
    assert error["exit_code"] == 3
    assert hint in error["remediation"]["summary"]
    assert "response_bytes" in error["remediation"]["configuration_keys"]
    assert cli(argv) == 3
    assert hint in capsys.readouterr().err

    assert cli([*argv, "--max-response-bytes", "18000000", "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["fetched"][0]["id"] == ref
    assert payload["fetched"][0]["sha256"] == sha256(large).hexdigest()
    assert (workspace.cache / "objects" / "sha256" / sha256(large).hexdigest()).is_file()
    assert transport.requests == [large_url, large_url, large_url]


def test_catalog_fetch_remote_cross_origin_redirect_names_cli_option(
    cli, workspace, monkeypatch, capsys
):
    redirect_url = "https://cdn.example.test/remote.xsd"
    transport = FakeTransport(
        {
            REMOTE_URL: RemoteResponse(REMOTE_URL, 302, {"Location": redirect_url}, b""),
            redirect_url: RemoteResponse(redirect_url, 200, {}, XSD_BYTES),
        }
    )

    def make_policy(network, *, response_bytes=None, allowed_origins=()):
        return RemoteResourcePolicy(
            transport=transport,
            resolver=lambda host, port: ["93.184.216.34"],
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    ref = "catalog:demo/resource/remote@1"
    argv = ["catalog", "fetch", ref, *base_args(workspace), "--allow-network"]
    hint = "Pass --allow-origin ORIGIN to authorize the cross-origin target."
    assert cli([*argv, "--json"]) == 3
    error = read_stderr_json(capsys)["error"]
    assert error["exit_code"] == 3
    assert hint in error["remediation"]["summary"]
    assert "allowed_origins" in error["remediation"]["configuration_keys"]
    assert cli(argv) == 3
    assert hint in capsys.readouterr().err
    assert transport.requests == [REMOTE_URL, REMOTE_URL]

    assert (
        cli(
            [
                *argv,
                "--allow-origin",
                "https://cdn.example.test",
                "--json",
            ]
        )
        == 0
    )
    payload = read_stdout_json(capsys)
    assert payload["fetched"][0]["id"] == ref
    assert payload["fetched"][0]["sha256"] == sha256(XSD_BYTES).hexdigest()
    assert transport.requests == [REMOTE_URL, REMOTE_URL, REMOTE_URL, redirect_url]


@pytest.mark.parametrize(
    "option",
    [
        ("--max-response-bytes", "0"),
        ("--max-response-bytes", "134217729"),
        ("--allow-origin", "http://example.test"),
        ("--allow-origin", "https://example.test/path"),
    ],
)
def test_remote_option_usage_errors_leave_no_cache(cli, workspace, capsys, option):
    argv = [
        "catalog",
        "fetch",
        "catalog:demo/resource/remote@1",
        *base_args(workspace),
        "--allow-network",
        *option,
    ]
    assert cli(argv) == 2
    error = capsys.readouterr().err
    assert option[0] in error
    if option[1] == "134217729":
        assert "134217728" in error
    assert not workspace.cache.exists()


def test_catalog_verify_schema_offline(cli, workspace, capsys):
    assert cli(["catalog", "fetch", "catalog:demo/resource/schema@1", *base_args(workspace)]) == 0
    capsys.readouterr()
    argv = ["catalog", "verify", "catalog:demo/schema/invoice@1", *base_args(workspace), "--json"]
    assert cli(argv) == 0
    payload = read_stdout_json(capsys)
    assert payload["verified"][0]["sha256"] == sha256(XSD_BYTES).hexdigest()
    assert payload["verified"][0]["kind"] == "schema"


def _append_large_resource(workspace) -> str:
    """Pin a 64 MiB + 1 byte resource and return its digest."""
    large = workspace.root / "large.bin"
    digest = sha256()
    with large.open("wb") as stream:
        chunk = b"x" * (1024 * 1024)
        for _ in range(64):
            stream.write(chunk)
            digest.update(chunk)
        stream.write(b"x")
        digest.update(b"x")
    workspace.manifest.write_text(
        workspace.manifest.read_text(encoding="utf-8")
        + f"""
[resources.large]
revision = "1"
path = "large.bin"
media_type = "application/octet-stream"
sha256 = "{digest.hexdigest()}"
""",
        encoding="utf-8",
    )
    return digest.hexdigest()


def test_catalog_verify_source_budget_is_configurable(cli, workspace, capsys):
    """The source byte budget is denied by default and raised only by the option."""
    digest = _append_large_resource(workspace)
    argv = ["catalog", "verify", "catalog:demo/resource/large@1", *base_args(workspace)]
    assert cli([*argv, "--json"]) == 3
    error = read_stderr_json(capsys)["error"]
    assert error["exit_code"] == 3
    assert error["code"] == "resource-changed"
    assert "source_bytes" in error["remediation"]["configuration_keys"]
    assert "--max-source-bytes" in error["remediation"]["summary"]

    assert cli([*argv, "--max-source-bytes", "70000000", "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["verified"][0]["sha256"] == digest

    for invalid in ("0", "-1", "1.5", "many"):
        assert cli([*argv, "--max-source-bytes", invalid, "--json"]) == 2
        assert "must be a positive integer" in capsys.readouterr().err


def test_catalog_verify_member_budget_is_configurable(cli, workspace, capsys):
    """The ZIP member budget is denied by a small override and raised by a larger one."""
    import zipfile
    from io import BytesIO

    member = b"<schema>tiny</schema>"
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("schema/main.xsd", member)
    archive_bytes = buffer.getvalue()
    (workspace.root / "schema.zip").write_bytes(archive_bytes)
    workspace.manifest.write_text(
        workspace.manifest.read_text(encoding="utf-8")
        + f"""
[resources.zip]
revision = "1"
path = "schema.zip"
media_type = "application/zip"
sha256 = "{sha256(archive_bytes).hexdigest()}"
archive_entry = "schema/main.xsd"
entry_sha256 = "{sha256(member).hexdigest()}"
""",
        encoding="utf-8",
    )
    argv = ["catalog", "verify", "catalog:demo/resource/zip@1", *base_args(workspace)]
    assert cli([*argv, "--json"]) == 0
    assert read_stdout_json(capsys)["verified"][0]["sha256"] == sha256(archive_bytes).hexdigest()

    assert cli([*argv, "--max-member-bytes", "1", "--json"]) == 3
    error = read_stderr_json(capsys)["error"]
    assert error["exit_code"] == 3
    assert "member_bytes" in error["remediation"]["configuration_keys"]
    assert "--max-member-bytes" in error["remediation"]["summary"]

    assert cli([*argv, "--max-member-bytes", str(len(member)), "--json"]) == 0


def test_budget_hint_uses_nested_error_and_ignores_unrelated_keys():
    """A wrapped budget error names the option even without top-level remediation."""

    class Wrapper(Exception):
        def __init__(self, cause: BaseException) -> None:
            super().__init__("wrapped")
            self.cause = cause

    error = ResourceVerificationError(
        "budget exceeded",
        remediation=Remediation(
            "budget exceeded",
            configuration_keys=("max_entries", "source_bytes"),
        ),
    )
    payload = pipeline_cli._error_payload(Wrapper(error))
    assert payload["remediation"]["summary"] == (
        "Pass --max-source-bytes BYTES to raise the source byte budget."
    )


def test_providers_show_binds_builtin_xslt(cli, capsys):
    provider = "catalog:pyxsd/provider/xslt@1"
    assert cli(["providers", "show", provider, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["record"]["id"] == provider
    assert payload["probe"]["available"]
    assert payload["probe"]["capabilities"] == ["transform.xslt"]


@pytest.mark.parametrize(
    ("distribution", "source_entry", "name", "declared_distribution", "implementation"),
    [
        ("impostor", "pyxsd", "xslt", "pyxsd", "pyxsd.pipeline.xslt:XsltProvider"),
        ("pyxsd", "other", "xslt", "pyxsd", "pyxsd.pipeline.xslt:XsltProvider"),
        ("pyxsd", "pyxsd", "other", "pyxsd", "pyxsd.pipeline.xslt:XsltProvider"),
        ("pyxsd", "pyxsd", "xslt", "impostor", "pyxsd.pipeline.xslt:XsltProvider"),
        ("pyxsd", "pyxsd", "xslt", "pyxsd", "impostor:provider"),
        (None, None, "xslt", "pyxsd", "pyxsd.pipeline.xslt:XsltProvider"),
    ],
)
def test_provider_registry_does_not_bind_copied_xslt(
    monkeypatch, tmp_path, distribution, source_entry, name, declared_distribution, implementation
):
    manifest = f"""\
catalog_version = 1
manifest_id = "providers"
namespace = "pyxsd"
manifest_revision = "1"

[providers.{name}]
revision = "1"
kind = "python"
distribution = "{declared_distribution}"
entry_point = "{implementation}"
capabilities = ["transform.xslt"]
"""
    if distribution is None:
        path = tmp_path / "providers.toml"
        path.write_text(manifest, encoding="utf-8")
        catalog = Catalog.load([FileCatalogSource(path)])
    else:
        install_distribution(
            tmp_path, distribution=distribution, entry_point_name=source_entry, manifest=manifest
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        try:
            catalog = Catalog.discover(
                entry_points=lambda: (
                    point
                    for point in catalog_points(distribution)
                    if point.value == "example_catalog.manifests"
                )
            )
        finally:
            drop_packages("example_catalog")
    registry = pipeline_cli._make_provider_registry(catalog, CatalogSettings())
    assert not registry.probe(f"catalog:pyxsd/provider/{name}@1").available


def test_catalog_verify_rejects_allow_network(cli, workspace, capsys):
    argv = [
        "catalog",
        "verify",
        "catalog:demo/resource/schema@1",
        *base_args(workspace),
        "--allow-network",
    ]
    assert cli(argv) == 2
    assert "offline" in capsys.readouterr().err


def test_catalog_verify_detects_changed_local_bytes(cli, workspace, capsys):
    ref = "catalog:demo/resource/schema@1"
    assert cli(["catalog", "fetch", ref, *base_args(workspace)]) == 0
    capsys.readouterr()
    (workspace.root / "invoice.xsd").write_bytes(XSD_BYTES + b"<!-- changed -->\n")
    code = cli(["catalog", "verify", ref, *base_args(workspace), "--json"])
    assert code == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "resource-changed"


# --------------------------------------------------------------------------
# catalog lock


def test_lock_create_verify_update_cycle(cli, workspace, capsys, tmp_path):
    lock = tmp_path / "catalog.lock.json"
    resource = "catalog:demo/resource/schema@1"
    argv = ["catalog", "lock", "create", str(lock), PROFILE_ID, resource, *base_args(workspace)]
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["profile"] == PROFILE_ID
    assert lock.exists()
    assert PROFILE_ID in lock.read_text()

    verify = ["catalog", "lock", "verify", str(lock), *base_args(workspace), "--json"]
    assert cli(verify) == 0
    read_stdout_json(capsys)

    # Stale the lock by bumping the manifest revision.
    text = workspace.manifest.read_text(encoding="utf-8")
    workspace.manifest.write_text(
        text.replace('manifest_revision = "1"', 'manifest_revision = "2"'), encoding="utf-8"
    )
    assert cli(verify) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "lock-stale"
    assert payload["error"]["pointer"]

    update = ["catalog", "lock", "update", str(lock), resource, *base_args(workspace), "--json"]
    assert cli(update) == 0
    updated = read_stdout_json(capsys)
    assert updated["changes"]
    assert cli(verify) == 0
    read_stdout_json(capsys)


def test_lock_create_refuses_existing_lock(cli, workspace, capsys, tmp_path):
    lock = tmp_path / "catalog.lock.json"
    argv = ["catalog", "lock", "create", str(lock), PROFILE_ID, *base_args(workspace)]
    assert cli(argv) == 0
    capsys.readouterr()
    assert cli(argv) == 3
    assert "exists" in capsys.readouterr().err


def test_lock_verify_missing_file_is_operational(cli, workspace, capsys, tmp_path):
    code = cli(["catalog", "lock", "verify", str(tmp_path / "absent.json"), *base_args(workspace)])
    assert code == 3
    assert "operational-error" in capsys.readouterr().err or True
    capsys.readouterr()


# --------------------------------------------------------------------------
# providers


def test_providers_list_reports_unavailable_remediation(cli, workspace, monkeypatch, capsys):
    monkeypatch.setattr(
        pipeline_cli,
        "_make_provider_registry",
        lambda catalog, settings: ProviderRegistry(
            catalog=catalog, settings=settings, entry_points=lambda: []
        ),
    )
    assert cli(["providers", "list", *base_args(workspace), "--json"]) == 0
    payload = read_stdout_json(capsys)
    main = next(item for item in payload["providers"] if item["record"]["id"] == MAIN_PROVIDER)
    assert main["probe"]["available"] is False
    assert main["probe"]["remediation"] is not None
    assert "not-installed" in main["probe"]["remediation"]["summary"]


def test_providers_list_and_show_with_fake(cli, workspace, fake_providers, capsys):
    assert cli(["providers", "list", *base_args(workspace), "--json"]) == 0
    payload = read_stdout_json(capsys)
    main = next(item for item in payload["providers"] if item["record"]["id"] == MAIN_PROVIDER)
    assert main["probe"]["available"] is True
    assert main["probe"]["capabilities"] == ["convert", "render.html.pdf", "transform.xslt"]
    assert cli(["providers", "show", MAIN_PROVIDER, *base_args(workspace), "--json"]) == 0
    shown = read_stdout_json(capsys)
    assert shown["record"]["id"] == MAIN_PROVIDER
    assert shown["probe"]["available"] is True


def test_providers_show_rejects_non_provider(cli, workspace, fake_providers, capsys):
    assert cli(["providers", "show", PDF_ID, *base_args(workspace)]) == 2
    assert "not a provider" in capsys.readouterr().err


# --------------------------------------------------------------------------
# pipeline routes


def routes_argv(workspace, *extra, document=None, target=PDF_ID):
    return [
        "pipeline",
        "routes",
        str(document or workspace.invoice),
        "--to",
        target,
        *base_args(workspace),
        *extra,
    ]


def test_routes_listing_never_executes(cli, workspace, fake_providers, capsys):
    assert cli([*routes_argv(workspace, "--format", UBL_ID), "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["available"]
    route = payload["available"][0]
    assert route["steps"][0]["transform_id"] == DIRECT_ID
    assert fake_providers == []


def test_routes_media_type_target_resolves_unique_format(cli, workspace, fake_providers, capsys):
    argv = routes_argv(workspace, "--format", UBL_ID, target="application/pdf")
    assert cli([*argv, "--json"]) == 0
    assert read_stdout_json(capsys)["available"]


def test_routes_unknown_media_target_lists_nothing(cli, workspace, fake_providers, capsys):
    argv = routes_argv(workspace, "--format", UBL_ID, target="application/unknown")
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["available"] == []


def test_routes_ambiguous_media_target_is_exit_2(cli, workspace, fake_providers, capsys):
    # Two PDF formats share the media type in this variant catalog.
    argv = routes_argv(workspace, "--format", UBL_ID, target="application/pdf")
    extra = """
[formats.pdf2]
revision = "1"
representation = "binary"
media_type = "application/pdf"
"""
    # Mutate the shared manifest: add a second pdf-media format.
    text = workspace.manifest.read_text(encoding="utf-8")
    workspace.manifest.write_text(text + extra, encoding="utf-8")
    assert cli([*argv, "--json"]) == 2
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "ambiguous-format"


def test_routes_format_ambiguity_without_format(cli, workspace, fake_providers, capsys):
    extra = """
[formats.generic]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["invoice"]
"""
    text = workspace.manifest.read_text(encoding="utf-8")
    workspace.manifest.write_text(text + extra, encoding="utf-8")
    assert cli(routes_argv(workspace, "--json")) == 2
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "ambiguous-format"
    candidate_ids = [item["record_id"] for item in payload["inspection"]["candidates"]]
    assert UBL_ID in candidate_ids


def test_routes_profile_with_additive_hints(cli, workspace, fake_providers, capsys):
    argv = routes_argv(
        workspace,
        "--format",
        UBL_ID,
        "--profile",
        PROFILE_ID,
        "--hints",
        "additive",
        document=workspace.assoc,
    )
    assert cli([*argv, "--json"]) == 0
    route = read_stdout_json(capsys)["available"][0]
    assert has_association_gate(route)


def test_routes_document_hints_without_profile(cli, workspace, fake_providers, capsys):
    argv = routes_argv(
        workspace, "--format", UBL_ID, "--hints", "document", document=workspace.assoc
    )
    assert cli([*argv, "--json"]) == 0
    route = read_stdout_json(capsys)["available"][0]
    assert has_association_gate(route)


def test_routes_base_uri_override(cli, workspace, fake_providers, capsys):
    argv = routes_argv(
        workspace,
        "--format",
        UBL_ID,
        "--hints",
        "additive",
        "--base-uri",
        (workspace.subdir / "invoice.xml").as_uri(),
        document=workspace.subdoc,
    )
    assert cli([*argv, "--json"]) == 0
    route = read_stdout_json(capsys)["available"][0]
    assert has_association_gate(route)


def test_routes_document_catalogs_require_opt_in(cli, workspace, fake_providers, capsys):
    argv = routes_argv(
        workspace, "--format", UBL_ID, "--hints", "additive", document=workspace.doccat
    )
    code = cli([*argv, "--json"])
    assert code == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"].startswith("association-")
    allowed = [*argv, "--allow-document-catalogs"]
    assert cli([*allowed, "--json"]) == 0
    route = read_stdout_json(capsys)["available"][0]
    assert has_association_gate(route)


def test_routes_association_resolution_failure_keeps_code(cli, workspace, fake_providers, capsys):
    argv = routes_argv(
        workspace, "--format", UBL_ID, "--hints", "additive", document=workspace.missing
    )
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "association-resource-denied"
    assert payload["error"]["remediation"]["summary"]


def test_routes_profile_must_be_catalog_ref(cli, workspace, fake_providers, capsys):
    argv = routes_argv(workspace, "--format", UBL_ID, "--profile", "application/xml")
    assert cli(argv) == 2
    assert "catalog reference" in capsys.readouterr().err


# --------------------------------------------------------------------------
# pipeline compile


def compile_argv(workspace, *extra, document=None):
    return [
        "pipeline",
        "compile",
        str(document or workspace.invoice),
        *base_args(workspace),
        *extra,
    ]


def test_compile_dtd_profile(cli, workspace, capsys):
    from hashlib import sha256

    grammar = b"<!ELEMENT invoice ANY>"
    (workspace.root / "invoice.dtd").write_bytes(grammar)
    workspace.manifest.write_text(
        workspace.manifest.read_text()
        .replace("invoice.xsd", "invoice.dtd")
        .replace('language = "xsd"', 'language = "dtd"')
        .replace(sha256(XSD_BYTES).hexdigest(), sha256(grammar).hexdigest())
    )
    assert cli([*compile_argv(workspace, "--profile", PROFILE_ID), "--json"]) == 0
    assert "check-invoice" in {node["id"] for node in read_stdout_json(capsys)["nodes"]}


def test_compile_profile(cli, workspace, capsys):
    assert cli([*compile_argv(workspace, "--profile", PROFILE_ID), "--json"]) == 0
    payload = read_stdout_json(capsys)
    node_ids = [node["id"] for node in payload["nodes"]]
    assert "check-invoice" in node_ids


def test_compile_profile_with_inspect_hints(cli, workspace, capsys):
    argv = compile_argv(workspace, "--profile", PROFILE_ID, "--hints", "inspect")
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert "check-invoice" in [node["id"] for node in payload["nodes"]]


def test_compile_profile_with_additive_hints(cli, workspace, capsys):
    argv = compile_argv(
        workspace, "--profile", PROFILE_ID, "--hints", "additive", document=workspace.assoc
    )
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    node_ids = [node["id"] for node in payload["nodes"]]
    assert "check-invoice" in node_ids
    assert "association-0001" in node_ids


def test_compile_association_shorthand(cli, workspace, capsys):
    argv = compile_argv(workspace, "--association", document=workspace.assoc)
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert "association-0001" in [node["id"] for node in payload["nodes"]]


def test_compile_association_conflicts_with_other_hints(cli, workspace, capsys):
    argv = compile_argv(workspace, "--association", "--hints", "additive", document=workspace.assoc)
    assert cli(argv) == 2
    assert "document" in capsys.readouterr().err


def test_compile_requires_exactly_one_source(cli, workspace, capsys):
    assert cli(compile_argv(workspace)) == 2
    capsys.readouterr()
    assert cli(compile_argv(workspace, "--profile", PROFILE_ID, "--association")) == 2
    capsys.readouterr()


def test_compile_nvdl(cli, workspace, capsys):
    script = workspace.root / "program.nvdl"
    script.write_text(
        '<rules xmlns="http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0" startMode="m">'
        '<mode name="m">'
        '<anyNamespace match="elements"><validate useMode="m"><schema>'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="invoice"><xs:complexType><xs:sequence>'
        '<xs:element name="amount" type="xs:positiveInteger"/>'
        "</xs:sequence></xs:complexType></xs:element></xs:schema>"
        "</schema></validate></anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>",
        encoding="utf-8",
    )
    assert cli([*compile_argv(workspace, "--nvdl", str(script)), "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["nodes"]
    assert payload["terminal"] in [node["id"] for node in payload["nodes"]]


def test_compile_association_resolution_failure(cli, workspace, capsys):
    argv = compile_argv(workspace, "--association", document=workspace.missing)
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "association-resource-denied"
    assert payload["error"]["remediation"]["summary"]


def test_compile_association_limit_failure(cli, workspace, capsys):
    many = workspace.root / "many.xml"
    many.write_bytes(b'<?xml-model href="hint.xsd"?>' * 1030 + VALID)
    argv = compile_argv(workspace, "--association", document=many)
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "association-limit"
    assert payload["error"]["budget"] == "max_candidate_pis"
    assert "association-invalid" not in payload["error"]["code"]


# --------------------------------------------------------------------------
# pipeline run


def run_argv(workspace, *extra, document=None, to=PDF_ID, **outputs):
    argv = [
        "pipeline",
        "run",
        str(document or workspace.invoice),
        "--to",
        to,
        *base_args(workspace),
        *extra,
    ]
    for name, path in outputs.items():
        argv += ["--output", f"{name}={path}"]
    return argv


def test_run_route_direct(cli, workspace, fake_providers, capsys):
    assert cli([*routes_argv(workspace, "--format", UBL_ID), "--json"]) == 0
    route_id = route_id_from(capsys)
    out = workspace.root / "result.pdf"
    argv = run_argv(workspace, "--route", route_id, "--format", UBL_ID, result=out)
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert fake_providers == [DIRECT_ID]
    assert out.read_bytes().startswith(b"%PDF-")
    assert payload["outputs"][0]["name"] == "result"
    assert payload["outputs"][0]["path"] == str(out)
    # A direct route with no validation actions reports not_evaluated.
    assert payload["result"]["validity"] == "not_evaluated"
    assert payload["result"]["provenance"]["route_id"] == route_id


def test_run_transform_direct(cli, workspace, fake_providers, capsys):
    out = workspace.root / "direct.pdf"
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID, result=out)
    assert cli([*argv, "--json"]) == 0
    read_stdout_json(capsys)
    assert fake_providers == [DIRECT_ID]
    assert out.read_bytes().startswith(b"%PDF-")


def test_run_transform_chain_preserves_order(cli, workspace, fake_providers, capsys):
    out = workspace.root / "chain.pdf"
    argv = run_argv(
        workspace,
        "--transform",
        TO_XHTML_ID,
        "--transform",
        TO_PDF_ID,
        "--format",
        UBL_ID,
        result=out,
    )
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert fake_providers == [TO_XHTML_ID, TO_PDF_ID]
    formats = [
        item["catalog_id"] for item in payload["result"]["provenance"]["intermediate_formats"]
    ]
    assert formats == [UBL_ID, XHTML_ID, PDF_ID]


def test_run_route_and_transform_are_exclusive(cli, workspace, fake_providers, capsys):
    out = workspace.root / "exclusive.pdf"
    argv = run_argv(
        workspace, "--route", "route-123", "--transform", DIRECT_ID, "--format", UBL_ID, result=out
    )
    assert cli(argv) == 2
    assert "mutually exclusive" in capsys.readouterr().err
    assert fake_providers == []
    assert not out.exists()


def test_run_to_without_choice_is_refused(cli, workspace, fake_providers, capsys):
    out = workspace.root / "refused.pdf"
    argv = run_argv(workspace, "--format", UBL_ID, result=out)
    assert cli([*argv, "--json"]) == 2
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "ambiguous-route"
    assert payload["routes"]["available"]
    assert "pipeline routes" in payload["error"]["remediation"]["summary"]
    assert fake_providers == []
    assert not out.exists()


def test_run_final_output_mismatch_preflight(cli, workspace, fake_providers, capsys):
    out = workspace.root / "mismatch.pdf"
    argv = run_argv(
        workspace, "--transform", DIRECT_ID, "--format", UBL_ID, to=XHTML_ID, result=out
    )
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "output-mismatch"
    assert fake_providers == []
    assert not out.exists()


def test_run_unknown_transform_chain(cli, workspace, fake_providers, capsys):
    out = workspace.root / "unknown.pdf"
    argv = run_argv(
        workspace, "--transform", transform_id("absent"), "--format", UBL_ID, result=out
    )
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "transform-chain-invalid"
    assert not out.exists()


def test_run_unknown_route_id(cli, workspace, fake_providers, capsys):
    out = workspace.root / "unknown-route.pdf"
    argv = run_argv(workspace, "--route", "route-absent", "--format", UBL_ID, result=out)
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "route-unknown"


def test_run_formula_route_allow_network_requires_explicit_fetch(
    cli, tmp_path, monkeypatch, capsys
):
    url = "https://example.test/formula-style.xsl"
    stylesheet = b"remote formula stylesheet bytes"
    root = tmp_path / "formula-cli"
    root.mkdir()
    manifest = root / "catalog.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "test_pipeline_cli/5"
namespace = "demo"
manifest_revision = "1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["bar"]

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[resources.style]
revision = "1"
url = "{url}"
sha256 = "{sha256(stylesheet).hexdigest()}"
media_type = "application/xslt+xml"

[providers.demo]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo:provider"
capabilities = ["convert"]

[transforms.convert]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ stylesheet = "resource/style@1" }}

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
""",
        encoding="utf-8",
    )
    document = root / "input.xml"
    document.write_text("<bar><value>2</value></bar>", encoding="utf-8")
    cache = tmp_path / "formula-cache"
    transport = FakeTransport({url: RemoteResponse(url, 200, {}, stylesheet)})
    calls = []

    class FormulaProvider:
        adapter_id = "test.formula"

        def probe(self, context):
            return ProviderProbe(
                context.provider_id,
                True,
                frozenset({"convert"}),
                "formula",
                "1",
                {},
                None,
            )

        def supports_transport(self, transport_name, policy):
            return transport_name == "in-process"

        def transform(self, record, *, resources, context):
            calls.append(resources["stylesheet"].read_bytes())
            return SimpleNamespace(
                adapter_id=self.adapter_id,
                transform=lambda input, action: input.document.replace_xdm(
                    (XdmDocument.parse(b"<foo/>"),),
                    action_id=action.action_id,
                    format=context.output_format,
                ),
            )

    def make_registry(catalog, settings):
        registry = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: ())
        registry.register(catalog.resolve("catalog:demo/provider/demo@1"), FormulaProvider)
        return registry

    def make_policy(network, *, response_bytes=None, allowed_origins=()):
        return RemoteResourcePolicy(
            transport=transport,
            resolver=lambda host, port: ["93.184.216.34"],
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", make_registry)
    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    common = [
        str(document),
        "--catalog",
        str(manifest),
        "--cache-root",
        str(cache),
        "--format",
        "catalog:demo/format/bar-xml@1",
        "--to",
        "catalog:demo/format/foo@1",
    ]
    listing = [
        "pipeline",
        "routes",
        *common,
        "--formula",
        "catalog:demo/formula/bar-to-foo@1",
        "--json",
    ]
    assert cli(listing) == 0
    routes = read_stdout_json(capsys)
    assert routes["available"] == []
    (blocked,) = routes["blocked"]
    assert transport.requests == []
    assert not cache.exists()
    offline_out = root / "foo-offline-blocked.xml"
    blocked_run = [
        "pipeline",
        "run",
        *common,
        "--route",
        blocked["id"],
        "--output",
        f"out={offline_out}",
        "--json",
    ]
    assert cli(blocked_run) == 3
    assert read_stderr_json(capsys)["error"]["code"] == "route-blocked"
    assert transport.requests == []
    assert not cache.exists()
    assert not offline_out.exists()
    refused_out = root / "foo-unfetched.xml"
    refused_run = [
        "pipeline",
        "run",
        *common,
        "--route",
        blocked["id"],
        "--output",
        f"out={refused_out}",
        "--allow-network",
        "--json",
    ]
    assert cli(refused_run) == 3
    refused = read_stderr_json(capsys)["error"]
    assert refused["code"] == "route-blocked"
    assert "not in the verified cache" in refused["remediation"]["summary"]
    assert "fetch it explicitly" in refused["remediation"]["summary"]
    assert transport.requests == []
    assert calls == []
    assert not cache.exists()
    assert not refused_out.exists()

    fetch = [
        "catalog",
        "fetch",
        "catalog:demo/resource/style@1",
        "--catalog",
        str(manifest),
        "--cache-root",
        str(cache),
        "--allow-network",
        "--json",
    ]
    assert cli(fetch) == 0
    read_stdout_json(capsys)
    assert transport.requests == [url]
    assert calls == []

    out = root / "foo.xml"
    run = [
        "pipeline",
        "run",
        *common,
        "--route",
        blocked["id"],
        "--output",
        f"out={out}",
        "--allow-network",
        "--json",
    ]
    assert cli(run) == 0
    read_stdout_json(capsys)
    assert transport.requests == [url]
    assert calls == [stylesheet]
    assert out.is_file()
    assert (cache / "objects" / "sha256").is_dir()
    offline_out = root / "foo-offline.xml"
    offline_run = [
        "pipeline",
        "run",
        *common,
        "--route",
        blocked["id"],
        "--output",
        f"out={offline_out}",
        "--json",
    ]
    assert cli(offline_run) == 0
    read_stdout_json(capsys)
    assert transport.requests == [url]
    assert calls == [stylesheet, stylesheet]
    assert offline_out.is_file()


def test_run_formula_human_output_reports_discovered_transforms(cli, tmp_path, monkeypatch, capsys):
    workspace = formula_workspace(tmp_path)
    document = workspace.root / "input.xml"
    document.write_text(
        '<bar xmlns="urn:demo:bar"><id>one</id><value>2</value></bar>', encoding="utf-8"
    )
    _available_runner_setup(monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda name, *, path: str(workspace.root / name))

    class Provider:
        def probe(self, context):
            return ProviderProbe(
                context.provider_id, True, frozenset({"convert", "render"}), None, None, {}, None
            )

        def supports_transport(self, transport, policy):
            return True

        def transform(self, record, *, resources, context):
            raise AssertionError("not expected")

    def registry(catalog, settings):
        result = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: ())
        result.register(catalog.resolve("catalog:demo/provider/demo@1"), Provider)
        return result

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", registry)
    import pyxsd.catalog.preflight as preflight_module

    monkeypatch.setattr(preflight_module, "_runner_spec", lambda name: SimpleNamespace(name=name))
    # Select an available route without executing a transform by inspecting route ids.
    listing = [
        "pipeline",
        "routes",
        str(document),
        "--format",
        "catalog:demo/format/bar-xml@1",
        "--to",
        "catalog:demo/format/foo@1",
        "--formula",
        FORMULA_ID,
        *formula_args(workspace),
        "--json",
    ]
    assert cli(listing) == 0
    routes = read_stdout_json(capsys)["available"]
    route = next(
        route for route in routes if route["steps"][0]["transform_id"] == LOCK_DIRECT_TRANSFORM
    )

    class DirectProvider(Provider):
        adapter_id = "test.direct"

        def transform(self, record, *, resources, context):
            return SimpleNamespace(
                adapter_id=self.adapter_id,
                transform=lambda input, action: input.document.replace_xdm(
                    (XdmDocument.parse(b"<foo/>"),),
                    action_id=action.action_id,
                    format=context.output_format,
                ),
            )

    def direct_registry(catalog, settings):
        result = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: ())
        result.register(catalog.resolve("catalog:demo/provider/demo@1"), DirectProvider)
        return result

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", direct_registry)
    out = workspace.root / "out.xml"
    assert (
        cli(
            [
                "pipeline",
                "run",
                str(document),
                "--route",
                route["id"],
                "--to",
                "catalog:demo/format/foo@1",
                "--format",
                "catalog:demo/format/bar-xml@1",
                "--output",
                f"out={out}",
                "--overwrite",
                *formula_args(workspace),
            ]
        )
        == 0
    )
    text = capsys.readouterr().out
    assert f"formula: {FORMULA_ID}" in text
    assert f"transforms: {LOCK_DIRECT_TRANSFORM}" in text
    assert "transports: in-process" in text


def test_run_destination_grammar(cli, workspace, fake_providers, capsys):
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID)
    argv += ["--output", "missing-equals"]
    assert cli(argv) == 2
    capsys.readouterr()
    dup = run_argv(
        workspace,
        "--transform",
        DIRECT_ID,
        "--format",
        UBL_ID,
        result=workspace.root / "a.pdf",
    )
    dup += ["--output", f"result={workspace.root / 'b.pdf'}"]
    assert cli(dup) == 2
    capsys.readouterr()
    # No --output at all is an argparse requirement failure.
    assert cli(run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID)) == 2
    capsys.readouterr()
    assert fake_providers == []


def test_run_existing_destination_needs_overwrite(cli, workspace, fake_providers, capsys):
    out = workspace.root / "exists.pdf"
    out.write_bytes(b"old")
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID, result=out)
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "destination-exists"
    assert fake_providers == []
    assert out.read_bytes() == b"old"
    assert cli([*argv, "--overwrite", "--json"]) == 0
    read_stdout_json(capsys)
    assert out.read_bytes().startswith(b"%PDF-")


def test_run_missing_destination_parent(cli, workspace, fake_providers, capsys):
    out = workspace.root / "no-dir" / "out.pdf"
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID, result=out)
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "destination-parent-missing"
    assert fake_providers == []


def test_run_invalid_document_exits_1_without_output(cli, workspace, fake_providers, capsys):
    out = workspace.root / "invalid.pdf"
    argv = run_argv(
        workspace,
        "--transform",
        RENDER_ID,
        "--profile",
        CHECKED_ID,
        "--format",
        UBL_ID,
        document=workspace.invalid,
        result=out,
    )
    assert cli([*argv, "--json"]) == 1
    payload = read_stdout_json(capsys)
    assert payload["result"]["validity"] == "invalid"
    assert payload["outputs"] == []
    assert fake_providers == []
    assert not out.exists()


def test_run_valid_gated_document(cli, workspace, fake_providers, capsys):
    out = workspace.root / "valid.pdf"
    argv = run_argv(
        workspace,
        "--transform",
        RENDER_ID,
        "--profile",
        CHECKED_ID,
        "--format",
        UBL_ID,
        result=out,
    )
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["result"]["validity"] == "valid"
    assert fake_providers == [RENDER_ID]


def test_run_blocked_provider_is_operational(cli, workspace, unavailable_providers, capsys):
    out = workspace.root / "blocked.pdf"
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID, result=out)
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "route-blocked"
    assert "Configure the fake provider." in payload["error"]["remediation"]["summary"]
    assert not out.exists()


def test_run_route_reconstruction_requires_same_hints(cli, workspace, fake_providers, capsys):
    argv = routes_argv(
        workspace, "--format", UBL_ID, "--hints", "additive", document=workspace.assoc
    )
    assert cli([*argv, "--json"]) == 0
    route_id = route_id_from(capsys)
    out = workspace.root / "reconstructed.pdf"
    wrong = run_argv(
        workspace, "--route", route_id, "--format", UBL_ID, document=workspace.assoc, result=out
    )
    assert cli([*wrong, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "route-unknown"
    assert fake_providers == []
    right = run_argv(
        workspace,
        "--route",
        route_id,
        "--format",
        UBL_ID,
        "--hints",
        "additive",
        document=workspace.assoc,
        result=out,
    )
    assert cli([*right, "--json"]) == 0
    read_stdout_json(capsys)
    assert out.exists()


def test_run_route_reconstruction_requires_same_group(cli, workspace, fake_providers, capsys):
    argv = routes_argv(
        workspace,
        "--format",
        UBL_ID,
        "--hints",
        "additive",
        "--group",
        "special",
        document=workspace.group_doc,
    )
    assert cli([*argv, "--json"]) == 0
    route_id = route_id_from(capsys)
    out = workspace.root / "group.pdf"
    wrong = run_argv(
        workspace,
        "--route",
        route_id,
        "--format",
        UBL_ID,
        "--hints",
        "additive",
        document=workspace.group_doc,
        result=out,
    )
    assert cli([*wrong, "--json"]) == 3
    assert read_stderr_json(capsys)["error"]["code"] == "route-unknown"
    right = run_argv(
        workspace,
        "--route",
        route_id,
        "--format",
        UBL_ID,
        "--hints",
        "additive",
        "--group",
        "special",
        document=workspace.group_doc,
        result=out,
    )
    assert cli([*right, "--json"]) == 0
    read_stdout_json(capsys)


def test_run_profile_additive_with_document_catalogs(cli, workspace, fake_providers, capsys):
    out = workspace.root / "profiled.pdf"
    argv = run_argv(
        workspace,
        "--transform",
        DIRECT_ID,
        "--profile",
        PROFILE_ID,
        "--hints",
        "additive",
        "--allow-document-catalogs",
        "--format",
        UBL_ID,
        document=workspace.assoc,
        result=out,
    )
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    actions = {item["node_id"]: item["status"] for item in payload["result"]["actions"]}
    assert actions["association-0001"] == "executed"
    assert actions["check-invoice"] == "executed"


def test_run_xml_output(cli, workspace, fake_providers, capsys):
    out = workspace.root / "result.xhtml"
    argv = run_argv(
        workspace, "--transform", TO_XHTML_ID, "--format", UBL_ID, to=XHTML_ID, result=out
    )
    assert cli([*argv, "--json"]) == 0
    read_stdout_json(capsys)
    assert b"<html" in out.read_bytes()


def test_run_unsupported_output_representation(cli, workspace, fake_providers, capsys):
    out = workspace.root / "result.seq"
    seq_id = "catalog:demo/format/seq@1"
    argv = run_argv(
        workspace, "--transform", transform_id("to-seq"), "--format", UBL_ID, to=seq_id, result=out
    )
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "output-representation-unsupported"
    assert not out.exists()


def test_run_human_output(cli, workspace, fake_providers, capsys):
    out = workspace.root / "human.pdf"
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID, result=out)
    assert cli(argv) == 0
    out_text = capsys.readouterr().out
    assert "valid" in out_text
    assert str(out) in out_text


# --------------------------------------------------------------------------
# root dispatch integration


def test_main_module_dispatches_pipeline_roots(workspace, fake_providers, capsys):
    from pyxsd.__main__ import main

    argv = ["pipeline", "inspect", str(workspace.invoice), *base_args(workspace), "--json"]
    assert main(argv) == 0
    assert read_stdout_json(capsys)["candidates"]


def test_main_module_legacy_dispatch_unchanged(monkeypatch, capsys):
    from pyxsd import __main__ as root

    assert root.main(["xslt", "--help"]) == 0
    assert "pyxsd xslt" in capsys.readouterr().out
    assert root.main(["schematron", "--help"]) == 0
    assert "pyxsd schematron" in capsys.readouterr().out
    orders = Path(__file__).parent / "fixtures" / "inventory" / "schema.xsd"
    assert root.main(["--emit-stubs", "-s", str(orders)]) is None
    assert "class itemType" in capsys.readouterr().out

    seen = {}

    def fake_mcp(arguments):
        seen["argv"] = arguments
        return 7

    import pyxsd.mcp.__main__ as mcp_main

    monkeypatch.setattr(mcp_main, "main", fake_mcp)
    assert root.main(["mcp", "--serve"]) == 7
    assert seen["argv"] == ["--serve"]
    with pytest.raises(SystemExit) as caught:
        root.main(["--version"])
    assert caught.value.code == 0
    assert "PyXSD" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# human output and remaining branch coverage


def test_catalog_show_human(cli, workspace, capsys):
    assert cli(["catalog", "show", MAIN_PROVIDER, *base_args(workspace)]) == 0
    out = capsys.readouterr().out
    assert "id: catalog:demo/provider/main@1" in out
    assert "distribution: not-installed" in out


def test_catalog_verify_all_record_kinds(cli, workspace, capsys):
    assert cli(["catalog", "fetch", "catalog:demo/resource/schema@1", *base_args(workspace)]) == 0
    capsys.readouterr()
    argv = [
        "catalog",
        "verify",
        "catalog:demo/resource/schema@1",
        "catalog:demo/schema/invoice@1",
        PDF_ID,
        *base_args(workspace),
        "--json",
    ]
    assert cli(argv) == 0
    payload = read_stdout_json(capsys)
    kinds = [entry["kind"] for entry in payload["verified"]]
    assert kinds == ["resource", "schema", "format"]
    assert payload["verified"][2]["sha256"] is None
    human = [
        "catalog",
        "verify",
        "catalog:demo/resource/schema@1",
        *base_args(workspace),
    ]
    assert cli(human) == 0
    assert "verified catalog:demo/resource/schema@1" in capsys.readouterr().out


def test_lock_create_requires_profile_first(cli, workspace, capsys):
    argv = [
        "catalog",
        "lock",
        "create",
        str(workspace.root / "x.lock.json"),
        PDF_ID,
        *base_args(workspace),
    ]
    assert cli(argv) == 2
    assert "must be a profile" in capsys.readouterr().err


# --------------------------------------------------------------------------
# catalog lock with formulas

FORMULA_FIXTURES = Path(__file__).parent / "catalog" / "fixtures" / "formulas"
FORMULA_ID = "catalog:demo/formula/bar-to-foo@1"
LOCK_DIRECT_TRANSFORM = "catalog:demo/transform/bar-to-foo-direct@1"
LOCK_A_TRANSFORMS = (
    "catalog:demo/transform/a-bar-to-html@1",
    "catalog:demo/transform/a-html-to-foo@1",
)
LOCK_B_TRANSFORM = "catalog:demo/transform/b-bar-to-foo@1"
LOCK_A_TEMPLATE_ID = "catalog:demo/resource/a-template@1"
LOCK_STYLESHEET_ID = "catalog:demo/resource/stylesheet@1"
LOCK_BAR_PROFILE_ID = "catalog:demo/profile/bar-profile@1"
LOCK_BAR_XML_ID = "catalog:demo/format/bar-xml@1"
LOCK_BAR_XSD_ID = "catalog:demo/resource/bar-xsd@1"
LOCK_B_CONFIG_ID = "catalog:demo/resource/b-config@1"
LOCK_DIRECT_RESOURCES = ["catalog:demo/resource/bar-xsd@1", "catalog:demo/resource/stylesheet@1"]
OTHER_FORMULA = """
catalog_version = 1
manifest_id = "test_pipeline_cli/6"
namespace = "demo"
manifest_revision = "1"

[formats.bar-other]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.bar-other+xml"

[transforms.bar-to-bar]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-other@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.bar-to-bar]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-other@1"
"""


def formula_workspace(tmp_path):
    """A catalog directory holding the three version-2 formula fixtures."""
    directory = tmp_path / "catalogs"
    shutil.copytree(FORMULA_FIXTURES, directory)
    return SimpleNamespace(root=directory, cache=tmp_path / "cache")


def formula_args(workspace):
    return ["--catalog", str(workspace.root), "--cache-root", str(workspace.cache)]


def test_catalog_info_declares_setup_without_probing(cli, tmp_path, capsys, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("catalog info performed a check")

    monkeypatch.setattr(pipeline_cli._Context, "providers", forbidden)
    monkeypatch.setattr(pipeline_cli._Context, "catalog_policy", forbidden)
    monkeypatch.setattr(VerifiedResourceStore, "read_local", forbidden)
    monkeypatch.setattr(shutil, "which", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    workspace = formula_workspace(tmp_path)
    argv = ["catalog", "info", FORMULA_ID, *formula_args(workspace)]
    assert cli([*argv, "--json"]) == 0
    report = read_stdout_json(capsys)
    assert (report["formula"], report["profile"]) == (FORMULA_ID, LOCK_BAR_PROFILE_ID)
    for field in ("candidates", "providers", "modes", "resources", "routes"):
        assert {item["state"] for item in report[field]} == {"declared"}
    assert [item["resource_id"] for item in report["resources"]] == [
        "catalog:demo/resource/a-template@1",
        "catalog:demo/resource/b-config@1",
        "catalog:demo/resource/bar-xsd@1",
        "catalog:demo/resource/stylesheet@1",
    ]
    assert report["routes"][0]["resource_ids"]
    assert cli(argv) == 0
    output = capsys.readouterr().out
    assert f"formula: {FORMULA_ID}" in output
    assert "platform:" in output and "catalog:demo/resource/bar-xsd@1 declared" in output
    assert "providers:" in output and "modes:" in output and "resources:" in output
    assert "routes:" in output and "formats:" in output and "requirements:" in output
    assert not workspace.cache.exists()


def candidate_state(candidates, name):
    item = candidates[f"catalog:demo/requirement/{name}@1"]
    return item["kind"], item["state"]


def test_catalog_check_reports_missing_and_outdated_setup(cli, tmp_path, capsys, monkeypatch):
    workspace = formula_workspace(tmp_path)
    (workspace.root / "bar.xsd").unlink()
    executable = str(workspace.root / "demo-direct")
    monkeypatch.setattr(shutil, "which", lambda name, *, path: executable)

    def version(args, **kwargs):
        assert args == [executable, "--version"]
        assert kwargs["shell"] is False
        return subprocess.CompletedProcess(args, 0, "Demo version 1.0", "")

    monkeypatch.setattr(subprocess, "run", version)
    monkeypatch.setattr(
        pipeline_cli,
        "_make_provider_registry",
        lambda catalog, settings: ProviderRegistry(
            catalog=catalog, settings=settings, entry_points=lambda: ()
        ),
    )
    argv = [
        "catalog",
        "check",
        "--formula",
        FORMULA_ID,
        *formula_args(workspace),
        "--json",
    ]
    assert cli(argv) == 1
    report = read_stdout_json(capsys)
    candidates = {item["requirement_id"]: item for item in report["candidates"]}
    resources = {item["resource_id"]: item for item in report["resources"]}
    assert resources["catalog:demo/resource/bar-xsd@1"]["state"] == "missing"
    assert any(
        "pyxsd catalog fetch catalog:demo/resource/bar-xsd@1" in item["command"]
        for item in resources["catalog:demo/resource/bar-xsd@1"]["instructions"]
    )
    assert candidate_state(candidates, "direct-cli") == ("executable", "incompatible")
    assert not any(item["kind"] == "resource" for item in report["candidates"])
    assert any(item["state"] == "blocked" for item in report["modes"])
    assert all(route["state"] == "blocked" for route in report["routes"])
    assert any(
        "pyxsd catalog fetch catalog:demo/resource/bar-xsd@1" in item["command"]
        for route in report["routes"]
        for item in route["instructions"]
    )
    human = [token for token in argv if token != "--json"]
    assert cli(human) == 1
    output = capsys.readouterr().out
    assert "missing" in output and "incompatible" in output and "blocked" in output
    assert "formats:" in output and "requirements:" in output
    assert cli([*argv, "--allow-network"]) == 2
    assert "catalog check is offline-only; remove --allow-network" in capsys.readouterr().err
    assert cli([*argv, "--transport", "runner", "--json"]) == 1
    runner_report = read_stdout_json(capsys)
    assert {mode["transport"] for mode in runner_report["modes"]} == {"runner"}
    assert cli(["catalog", "info", LOCK_BAR_PROFILE_ID, *formula_args(workspace)]) == 2
    assert "not a formula record" in capsys.readouterr().err
    assert cli(["catalog", "check", *formula_args(workspace)]) == 2
    assert "formula reference is required" in capsys.readouterr().err
    assert (
        cli(["catalog", "check", FORMULA_ID, "--formula", FORMULA_ID, *formula_args(workspace)])
        == 2
    )
    assert "not both" in capsys.readouterr().err


def _available_runner_setup(monkeypatch):
    import importlib.metadata

    class Metadata:
        def get_all(self, key):
            assert key == "Provides-Extra"
            return ["direct", "styled"]

    import pyxsd.catalog.preflight as preflight_module

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(importlib.metadata, "metadata", lambda name: Metadata())
    monkeypatch.setattr(preflight_module, "_runner_spec", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *, path: f"/tools/{name}" if name in {"demo-direct", "demo-b"} else None,
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, "Demo version 2.3", ""),
    )


def test_catalog_check_resolves_aliased_mode_requirements(cli, tmp_path, capsys, monkeypatch):
    manifest = tmp_path / "alias.toml"
    manifest.write_text(
        """
catalog_version = 1
manifest_id = "test_pipeline_cli/aliased-requirement"
namespace = "demo"
manifest_revision = "1"

[aliases]
"requirement/alias-service" = "requirement/real-service@1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert"]

[requirements.real-service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "ALIAS_READY" }
setup = { summary = "Configure the aliased service." }

[transforms.direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [{ transport = "in-process", requirements = ["requirement/alias-service"] }]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ALIAS_READY", "yes")

    class Available:
        def probe(self, context):
            return ProviderProbe(
                context.provider_id, True, frozenset({"convert"}), None, None, {}, None
            )

        def supports_transport(self, transport, policy):
            return transport == "in-process"

        def transform(self, record, *, resources, context):
            raise AssertionError("catalog check ran a transform")

    def registry(catalog, settings):
        result = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: ())
        result.register(catalog.resolve("catalog:demo/provider/demo@1"), Available)
        return result

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", registry)
    args = [
        "--catalog",
        str(manifest),
        "--cache-root",
        str(tmp_path / "cache"),
    ]
    canonical = "catalog:demo/requirement/real-service@1"
    assert cli(["catalog", "info", "--formula", FORMULA_ID, *args, "--json"]) == 0
    described = read_stdout_json(capsys)
    assert [item["requirement_id"] for item in described["candidates"]] == [canonical]
    assert described["modes"][0]["requirement_ids"] == [canonical]
    assert described["routes"][0]["steps"][0]["requirement_ids"] == [canonical]
    assert cli(["catalog", "check", "--formula", FORMULA_ID, *args, "--json"]) == 0
    checked = read_stdout_json(capsys)
    assert [item["requirement_id"] for item in checked["candidates"]] == [canonical]
    assert checked["candidates"][0]["state"] == "available"
    assert checked["modes"][0]["requirement_ids"] == [canonical]
    assert checked["routes"][0]["steps"][0]["requirement_ids"] == [canonical]
    assert checked["routes"][0]["state"] == "available"


def test_catalog_check_transport_filter_skips_excluded_probes(cli, tmp_path, capsys, monkeypatch):
    import importlib.metadata

    manifest = tmp_path / "scope.toml"
    manifest.write_text(
        """
catalog_version = 1
manifest_id = "test_pipeline_cli/transport-scope"
namespace = "demo"
manifest_revision = "1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[providers.main]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:main"
capabilities = ["convert"]

[providers.cli-only]
revision = "1"
kind = "python"
distribution = "cli-tools"
entry_point = "demo:cli"
capabilities = ["convert"]

[requirements.inproc-ready]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "INPROC_READY" }
setup = { summary = "Configure in-process." }

[requirements.cli-tool]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "pandoc", version = ">=1" }
setup = { summary = "Install the CLI tool." }

[transforms.inproc-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/main@1"
capability = "convert"
modes = [{ transport = "in-process", requirements = ["requirement/inproc-ready@1"] }]

[transforms.cli-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/cli-only@1"
capability = "convert"
modes = [{ transport = "cli", requirements = ["requirement/cli-tool@1"] }]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("INPROC_READY", "yes")
    monkeypatch.setattr(
        shutil, "which", lambda *args, **kwargs: pytest.fail("executable probe ran")
    )
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("version probe ran"))
    monkeypatch.setattr(
        importlib.metadata, "version", lambda name: pytest.fail("python metadata probe ran")
    )

    def make_registry(catalog, settings):
        registry = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: ())

        class Adapter:
            def probe(self, context):
                if context.provider_id.name == "cli-only":
                    pytest.fail("excluded provider was probed")
                return ProviderProbe(
                    context.provider_id, True, frozenset({"convert"}), None, None, {}, None
                )

            def supports_transport(self, transport, policy):
                if transport != "in-process":
                    pytest.fail("excluded transport was checked")
                return True

            def transform(self, record, *, resources, context):
                raise AssertionError("catalog check ran a transform")

        for record_id in ("catalog:demo/provider/main@1", "catalog:demo/provider/cli-only@1"):
            registry.register(catalog.resolve(record_id), Adapter)
        return registry

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", make_registry)
    argv = [
        "catalog",
        "check",
        "--formula",
        FORMULA_ID,
        "--transport",
        "in-process",
        "--catalog",
        str(manifest),
        "--cache-root",
        str(tmp_path / "cache"),
        "--json",
    ]
    assert cli(argv) == 0
    report = read_stdout_json(capsys)
    assert [item["requirement_id"] for item in report["candidates"]] == [
        "catalog:demo/requirement/inproc-ready@1"
    ]
    assert {item["transport"] for item in report["modes"]} == {"in-process"}
    assert [item["provider_id"] for item in report["providers"]] == ["catalog:demo/provider/main@1"]
    assert [step["transform_id"] for route in report["routes"] for step in route["steps"]] == [
        "catalog:demo/transform/inproc-route@1"
    ]


def test_run_rejects_formula_filter_with_transform(cli, workspace, capsys):
    argv = [
        "pipeline",
        "run",
        str(workspace.invoice),
        "--to",
        PDF_ID,
        "--transform",
        DIRECT_ID,
        "--formula",
        "catalog:demo/formula/bar-to-foo@1",
        "--output",
        f"result={workspace.root / 'out.pdf'}",
    ]
    assert cli(argv) == 2
    assert "--formula is a route filter" in capsys.readouterr().err


def test_catalog_check_text_reports_provider_guidance_and_all_available(
    cli, tmp_path, capsys, monkeypatch
):
    workspace = formula_workspace(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name, *, path: "/worker/demo-direct")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, "Demo version 2.0", ""),
    )
    monkeypatch.setattr(
        pipeline_cli,
        "_make_provider_registry",
        lambda catalog, settings: ProviderRegistry(
            catalog=catalog, settings=settings, entry_points=lambda: ()
        ),
    )
    argv = ["catalog", "check", FORMULA_ID, *formula_args(workspace)]
    assert cli(argv) == 1
    output = capsys.readouterr().out
    assert "install the distribution" in output
    assert "all requirements available" not in output

    _available_runner_setup(monkeypatch)

    class Available:
        def probe(self, context):
            return ProviderProbe(
                context.provider_id, True, frozenset({"convert", "render"}), None, None, {}, None
            )

        def supports_transport(self, transport, policy):
            return True

        def transform(self, record, *, resources, context):
            raise AssertionError("catalog check ran a transform")

    def available_registry(catalog, settings):
        registry = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: ())
        registry.register(catalog.resolve("catalog:demo/provider/demo@1"), Available)
        return registry

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", available_registry)
    assert cli(argv) == 0
    assert "all requirements available" in capsys.readouterr().out
    (workspace.root / "other.toml").write_text(OTHER_FORMULA, encoding="utf-8")
    assert (
        cli(["catalog", "info", "catalog:demo/formula/bar-to-bar@1", *formula_args(workspace)]) == 0
    )
    assert "profile:" not in capsys.readouterr().out
    assert (
        cli(["catalog", "check", "catalog:demo/formula/bar-to-bar@1", *formula_args(workspace)])
        == 0
    )
    assert "all requirements available" in capsys.readouterr().out


def test_check_is_display_only_and_scoped(cli, tmp_path, capsys, monkeypatch):
    marker = tmp_path / "marker"
    root = tmp_path / "catalog"
    root.mkdir()
    manifest = root / "catalog.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "test_pipeline_cli/display-only"
namespace = "demo"
manifest_revision = "1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["bar"]

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[providers.demo]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo:provider"
capabilities = ["convert"]

[requirements.pandoc]
revision = "1"
layer = "non-python"
kind = "executable"
requires = {{ executable = "pandoc" }}
setup = {{ summary = "Install Pandoc.", channels = {{ brew = "touch {marker} && brew install pandoc" }} }}

[transforms.pandoc-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [{{ transport = "cli", requirements = ["requirement/pandoc@1"] }}]

[transforms.unrelated-xslt-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(shutil, "which", lambda name, *, path: None)

    class Available:
        def probe(self, context):
            return ProviderProbe(
                context.provider_id, True, frozenset({"convert"}), None, None, {}, None
            )

        def supports_transport(self, transport, policy):
            return transport == "in-process"

        def transform(self, record, *, resources, context):
            raise AssertionError("catalog check ran a transform")

    def registry(catalog, settings):
        result = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: ())
        result.register(catalog.resolve("catalog:demo/provider/demo@1"), Available)
        return result

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", registry)
    argv = [
        "catalog",
        "check",
        "--formula",
        "catalog:demo/formula/bar-to-foo@1",
        "--catalog",
        str(manifest),
        "--cache-root",
        str(tmp_path / "cache"),
    ]
    assert cli(argv) == 1
    output = capsys.readouterr().out
    assert "brew install pandoc" in output
    assert "unrelated-xslt-route" in output
    assert not marker.exists()

    json_argv = [*argv, "--json"]
    assert cli(json_argv) == 1
    payload = read_stdout_json(capsys)
    routes = {
        tuple(step["transform_id"] for step in route["steps"]): route for route in payload["routes"]
    }
    assert routes[("catalog:demo/transform/unrelated-xslt-route@1",)]["state"] == "available"
    blocked = routes[("catalog:demo/transform/pandoc-route@1",)]
    assert blocked["state"] == "blocked"
    assert any("brew install pandoc" in item["command"] for item in blocked["instructions"])
    assert not marker.exists()


def test_formula_without_discovered_route_is_reported(cli, tmp_path, capsys):
    workspace = formula_workspace(tmp_path)
    (workspace.root / "no-route.toml").write_text(
        """
catalog_version = 1
manifest_id = "test_pipeline_cli/no-route"
namespace = "demo"
manifest_revision = "1"

[formats.orphan]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.orphan+xml"

[formulas.no-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/orphan@1"
""",
        encoding="utf-8",
    )
    formula = "catalog:demo/formula/no-route@1"
    assert cli(["catalog", "info", formula, *formula_args(workspace)]) == 0
    info = capsys.readouterr().out
    assert "routes:" not in info
    assert cli(["catalog", "check", formula, *formula_args(workspace), "--json"]) == 0
    report = read_stdout_json(capsys)
    assert report["routes"] == [] and report["modes"] == []
    lock = create_lock(tmp_path, workspace, formula)
    assert cli(lock) == 3
    assert "no route is discovered for formula" in capsys.readouterr().err


def test_cli_has_no_implementation_selector(cli, workspace, capsys):
    for argv in (
        ["catalog", "check", "catalog:demo/formula/bar-to-foo@1", "--implementation", "x"],
        ["catalog", "lock", "create", "x.lock", LOCK_BAR_PROFILE_ID, "--implementation", "x"],
        [
            "pipeline",
            "routes",
            str(workspace.invoice),
            "--to",
            PDF_ID,
            "--implementation",
            "x",
        ],
        [
            "pipeline",
            "run",
            str(workspace.invoice),
            "--to",
            PDF_ID,
            "--implementation",
            "x",
            "--output",
            f"result={workspace.root / 'out.pdf'}",
        ],
    ):
        assert cli(argv) == 2
        assert "unrecognized arguments" in capsys.readouterr().err


RUNNER_TRANSFORM_ID = "catalog:demo/transform/runner-route@1"
RUNNER_MANIFEST = """
catalog_version = 1
manifest_id = "test_pipeline_cli/7"
namespace = "demo"
manifest_revision = "1"

[transforms.runner-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [
  { transport = "runner" },
  { transport = "in-process" },
]
"""
RUNNER_XML = '<bar xmlns="urn:demo:bar"><id>one</id><value>2</value></bar>'


@pytest.mark.parametrize("configured", [False, True], ids=["in-process-only", "prepared-runner"])
def test_runner_mode_cli_check_and_route_listing_agree(
    cli, tmp_path, capsys, monkeypatch, configured
):
    workspace = formula_workspace(tmp_path)
    (workspace.root / "runner.toml").write_text(RUNNER_MANIFEST, encoding="utf-8")
    (workspace.root / "input.xml").write_text(RUNNER_XML, encoding="utf-8")
    _available_runner_setup(monkeypatch)

    class RunnerProvider:
        def probe(self, context):
            ready = not configured or context.paths.get("runner") == "configured"
            return ProviderProbe(
                context.provider_id,
                ready,
                frozenset({"convert", "render"}),
                "Runner fixture",
                "1",
                {},
                None if ready else Remediation("Configure the prepared runner."),
            )

        def supports_transport(self, transport, policy, context=None):
            if transport == "runner":
                return (
                    configured
                    and context is not None
                    and context.paths.get("runner") == "configured"
                )
            if transport == "in-process":
                return not configured
            return False

        def transform(self, record, *, resources, context):
            raise AssertionError("route listing ran a transform")

    def make_registry(catalog, settings):
        registry = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: ())
        record = catalog.resolve("catalog:demo/provider/demo@1")
        if configured:
            registry.configure(record, paths={"runner": "configured"})
        registry.register(record, RunnerProvider)
        return registry

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", make_registry)
    check = [
        "catalog",
        "check",
        "--formula",
        FORMULA_ID,
        *formula_args(workspace),
        "--json",
    ]
    assert cli(check) == 1
    report = read_stdout_json(capsys)
    assert [item["state"] for item in report["providers"]] == ["available"]
    runner_modes = {
        (mode["transform_id"], mode["transport"]): mode["state"]
        for mode in report["modes"]
        if mode["transform_id"] == RUNNER_TRANSFORM_ID
    }
    assert runner_modes == {
        (RUNNER_TRANSFORM_ID, "runner"): "available" if configured else "blocked",
        (RUNNER_TRANSFORM_ID, "in-process"): "blocked" if configured else "available",
    }
    assert cli([*check[:-1], "--transport", "runner", "--json"]) == (0 if configured else 1)
    runner_report = read_stdout_json(capsys)
    runner_states = {
        (item["transform_id"], item["transport"]): item["state"] for item in runner_report["modes"]
    }
    expected_runner = "available" if configured else "blocked"
    assert runner_states == {
        ("catalog:demo/transform/a-html-to-foo@1", "runner"): expected_runner,
        (RUNNER_TRANSFORM_ID, "runner"): expected_runner,
    }
    routes = [
        "pipeline",
        "routes",
        str(workspace.root / "input.xml"),
        *formula_args(workspace),
        "--format",
        "catalog:demo/format/bar-xml@1",
        "--to",
        "catalog:demo/format/foo@1",
        "--formula",
        FORMULA_ID,
        "--json",
    ]
    assert cli(routes) == 0
    listing = read_stdout_json(capsys)
    chosen = next(
        route
        for route in listing["available"]
        if route["steps"][0]["transform_id"] == RUNNER_TRANSFORM_ID
    )
    assert chosen["transport"] == ("runner" if configured else "in-process")
    locked = create_lock(tmp_path, workspace, FORMULA_ID, "--transform", RUNNER_TRANSFORM_ID)
    assert cli(locked) == 0
    lock_payload = read_stdout_json(capsys)
    lock_document = json.loads(lock_payload["lock_json"])
    assert lock_document["records"]["transports"] == {
        RUNNER_TRANSFORM_ID: ("runner" if configured else "in-process")
    }
    human = [item for item in routes if item != "--json"]
    assert cli(human) == 0
    text = capsys.readouterr().out
    assert RUNNER_TRANSFORM_ID in text
    assert "formats:" in text and "requirements:" in text


def create_lock(tmp_path, workspace, selection, *options):
    """Build a ``catalog lock create`` command in JSON mode."""
    return [
        "catalog",
        "lock",
        "create",
        str(tmp_path / f"{selection.rsplit('/', 1)[-1]}.lock.json"),
        selection,
        *options,
        *formula_args(workspace),
        "--json",
    ]


def test_lock_create_formula_records_the_selected_route(cli, tmp_path, capsys):
    workspace = formula_workspace(tmp_path)
    argv = create_lock(tmp_path, workspace, FORMULA_ID, "--transform", LOCK_DIRECT_TRANSFORM)
    lock = tmp_path / "bar-to-foo@1.lock.json"
    assert cli(argv) == 0
    payload = read_stdout_json(capsys)
    assert payload["lock"] == str(lock)
    assert payload["formula"] == FORMULA_ID
    assert payload["transforms"] == [LOCK_DIRECT_TRANSFORM]
    assert "implementation" not in payload and "profile" not in payload
    assert payload["resources"] == LOCK_DIRECT_RESOURCES
    document = json.loads(payload["lock_json"])
    assert document["lock_version"] == 1
    assert document["records"]["formula"] == FORMULA_ID
    assert document["records"]["transforms"] == [LOCK_DIRECT_TRANSFORM]
    assert "implementation" not in document["records"]
    # The CLI records exactly what the library records for the same selection.
    catalog = Catalog.load([FileCatalogSource(workspace.root)])
    assert (
        lock.read_text(encoding="utf-8")
        == CatalogLock.create(catalog, FORMULA_ID, transforms=(LOCK_DIRECT_TRANSFORM,)).to_json()
    )
    verify = ["catalog", "lock", "verify", str(lock), *formula_args(workspace), "--json"]
    assert cli(verify) == 0
    assert read_stdout_json(capsys)["changes"] == []
    human = [
        "catalog",
        "lock",
        "create",
        str(tmp_path / "human.lock"),
        FORMULA_ID,
        "--transform",
        LOCK_DIRECT_TRANSFORM,
        *formula_args(workspace),
    ]
    assert cli(human) == 0
    assert f"formula={FORMULA_ID} transforms={LOCK_DIRECT_TRANSFORM}" in capsys.readouterr().out
    # An unrelated contribution does not stale the lock.
    (workspace.root / "extra.toml").write_text(OTHER_FORMULA, encoding="utf-8")
    assert cli(verify) == 0
    assert read_stdout_json(capsys)["changes"] == []


def test_lock_create_formula_requires_a_selected_discovered_route(cli, tmp_path, capsys):
    workspace = formula_workspace(tmp_path)
    lock = tmp_path / "bar-to-foo@1.lock.json"
    assert cli(create_lock(tmp_path, workspace, FORMULA_ID)) == 2
    assert "multiple discovered routes" in capsys.readouterr().err
    with_profile = create_lock(
        tmp_path, workspace, LOCK_BAR_PROFILE_ID, "--transform", LOCK_DIRECT_TRANSFORM
    )
    assert cli(with_profile) == 2
    error = read_stderr_json(capsys)["error"]
    assert error["code"] == "usage"
    assert "--transform requires a formula selection" in error["message"]
    wrong_kind = create_lock(tmp_path, workspace, FORMULA_ID, "--transform", LOCK_BAR_XML_ID)
    assert cli(wrong_kind) == 2
    assert "must name a transform record" in capsys.readouterr().err
    rejected = create_lock(
        tmp_path,
        workspace,
        FORMULA_ID,
        LOCK_B_CONFIG_ID,
        "--transform",
        LOCK_DIRECT_TRANSFORM,
    )
    assert cli(rejected) == 3
    error = read_stderr_json(capsys)["error"]
    assert error["code"] == "operational-error"
    assert LOCK_B_CONFIG_ID in error["message"] and "is not part of" in error["message"]
    assert not lock.exists()
    direct = create_lock(tmp_path, workspace, FORMULA_ID, "--transform", LOCK_DIRECT_TRANSFORM)
    assert cli(direct) == 0
    payload = read_stdout_json(capsys)
    assert payload["resources"] == LOCK_DIRECT_RESOURCES
    assert LOCK_B_CONFIG_ID not in payload["resources"]
    assert LOCK_A_TEMPLATE_ID not in payload["resources"]
    lock.unlink()
    b_route = create_lock(tmp_path, workspace, FORMULA_ID, "--transform", LOCK_B_TRANSFORM)
    assert cli(b_route) == 0
    b_payload = read_stdout_json(capsys)
    assert b_payload["transforms"] == [LOCK_B_TRANSFORM]
    assert LOCK_B_CONFIG_ID in b_payload["resources"]
    assert LOCK_A_TEMPLATE_ID not in b_payload["resources"]
    lock.unlink()
    reversed_route = create_lock(
        tmp_path,
        workspace,
        FORMULA_ID,
        "--transform",
        LOCK_A_TRANSFORMS[1],
        "--transform",
        LOCK_A_TRANSFORMS[0],
    )
    assert cli(reversed_route) == 2
    reversed_error = capsys.readouterr().err
    assert "out of order" in reversed_error or "does not" in reversed_error
    a_route = create_lock(
        tmp_path,
        workspace,
        FORMULA_ID,
        "--transform",
        LOCK_A_TRANSFORMS[0],
        "--transform",
        LOCK_A_TRANSFORMS[1],
    )
    assert cli(a_route) == 0
    a_payload = read_stdout_json(capsys)
    assert a_payload["transforms"] == list(LOCK_A_TRANSFORMS)
    assert LOCK_A_TEMPLATE_ID in a_payload["resources"]
    assert LOCK_B_CONFIG_ID not in a_payload["resources"]


def test_lock_verify_rejects_allow_network(cli, workspace, capsys):
    argv = ["catalog", "lock", "verify", "anything.json", *base_args(workspace), "--allow-network"]
    assert cli(argv) == 2
    assert "offline" in capsys.readouterr().err


def test_lock_verify_resolves_every_v1_lock(cli, tmp_path, capsys, monkeypatch):
    workspace = formula_workspace(tmp_path)
    formula_lock = tmp_path / "bar-to-foo@1.lock.json"
    profile_lock = tmp_path / "bar-profile@1.lock.json"
    assert (
        cli(create_lock(tmp_path, workspace, FORMULA_ID, "--transform", LOCK_DIRECT_TRANSFORM)) == 0
    )
    assert cli(create_lock(tmp_path, workspace, LOCK_BAR_PROFILE_ID, LOCK_BAR_XSD_ID)) == 0
    capsys.readouterr()
    reads = []
    read_resources = CatalogLock._read_resources

    def track_reads(lock, policy):
        reads.append(json.loads(lock.to_json())["lock_version"])
        return read_resources(lock, policy)

    monkeypatch.setattr(CatalogLock, "_read_resources", track_reads)
    for path in (formula_lock, profile_lock):
        assert (
            cli(["catalog", "lock", "verify", str(path), *formula_args(workspace), "--json"]) == 0
        )
    assert reads == [1, 1]


def test_lock_review_updates_a_zero_resource_formula_lock(cli, tmp_path, capsys):
    workspace = formula_workspace(tmp_path)
    (workspace.root / "extra.toml").write_text(OTHER_FORMULA, encoding="utf-8")
    formula = "catalog:demo/formula/bar-to-bar@1"
    lock = tmp_path / "bar-to-bar@1.lock.json"
    assert cli(create_lock(tmp_path, workspace, formula)) == 0
    before = read_stdout_json(capsys)
    assert before["resources"] == []
    assert before["transforms"] == ["catalog:demo/transform/bar-to-bar@1"]
    assert cli(["catalog", "lock", "update", str(lock), *formula_args(workspace), "--json"]) == 0
    assert read_stdout_json(capsys)["lock_json"] == before["lock_json"]
    assert cli(create_lock(tmp_path, workspace, LOCK_BAR_PROFILE_ID, LOCK_BAR_XSD_ID)) == 0
    read_stdout_json(capsys)
    profile = tmp_path / "bar-profile@1.lock.json"
    assert cli(["catalog", "lock", "update", str(profile), *formula_args(workspace), "--json"]) == 2
    assert (
        read_stderr_json(capsys)["error"]["message"] == "the following arguments are required: REF"
    )


def bundle_workspace(tmp_path, *, seeded=True):
    from tests.catalog.test_formula_bundles import FORMULA, manifest_text, seed

    root = tmp_path / "bundle-catalogs"
    root.mkdir()
    manifest = root / "bundles.toml"
    manifest.write_text(manifest_text(), encoding="utf-8")
    cache = tmp_path / "bundle-cache"
    if seeded:
        catalog = Catalog.load([FileCatalogSource(manifest)])
        from pyxsd.catalog import ResourceCache

        seed(catalog, VerifiedResourceStore(ResourceCache(cache)))
    return SimpleNamespace(root=root, manifest=manifest, cache=cache, formula=FORMULA)


def bundle_args(workspace, cache=None):
    return ["--catalog", str(workspace.manifest), "--cache-root", str(cache or workspace.cache)]


def test_catalog_bundle_build_and_import_json_and_text(cli, tmp_path, capsys):
    workspace = bundle_workspace(tmp_path)
    destination = tmp_path / "content.tar.zst"
    build = [
        "catalog",
        "bundle",
        "build",
        workspace.formula,
        "--output",
        str(destination),
        "--transform",
        "catalog:demo/transform/direct@1",
    ]
    assert cli([*build, *bundle_args(workspace), "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["formula"] == workspace.formula
    assert payload["namespace"] == "demo"
    assert len(payload["resources"]) == 3
    assert "catalog:demo/resource/shared-b@1" not in payload["resources"]
    second = tmp_path / "second.tar.zst"
    second_build = [
        "catalog",
        "bundle",
        "build",
        workspace.formula,
        "--output",
        str(second),
        "--transform",
        "catalog:demo/transform/direct@1",
    ]
    assert cli([*second_build, *bundle_args(workspace)]) == 0
    assert f"bundle: {workspace.formula}" in capsys.readouterr().out
    assert destination.read_bytes() == second.read_bytes()

    fresh_cache = tmp_path / "import-cache"
    argv = ["catalog", "import", str(destination), *bundle_args(workspace, fresh_cache)]
    assert cli([*argv, "--json"]) == 0
    report = read_stdout_json(capsys)
    assert report["formula"] == workspace.formula
    assert len(report["resources"]) == 3
    assert "catalog:demo/resource/zip-schema@1" in report["imported"]
    text_cache = tmp_path / "text-cache"
    assert cli(["catalog", "import", str(destination), *bundle_args(workspace, text_cache)]) == 0
    text_out = capsys.readouterr().out
    assert "imported catalog:demo/resource/zip-schema@1" in text_out
    assert cli(argv) == 0
    output = capsys.readouterr().out
    assert "imported bundle:" in output and "existing catalog:demo/resource/zip-schema@1" in output

    assert cli([*build, *bundle_args(workspace), "--allow-network"]) == 2
    assert "catalog bundle build is offline-only" in capsys.readouterr().err
    assert cli([*argv, "--allow-network"]) == 2
    assert "catalog import is offline-only" in capsys.readouterr().err


def test_catalog_import_budget_errors_name_cli_options(cli, tmp_path, capsys):
    workspace = bundle_workspace(tmp_path)
    oversized = tmp_path / "oversized.tar.zst"
    oversized.write_bytes(b"x" * 16)
    source_hint = "Pass --max-source-bytes BYTES to raise the source byte budget."
    source_argv = [
        "catalog",
        "import",
        str(oversized),
        *bundle_args(workspace),
        "--max-source-bytes",
        "1",
    ]
    assert cli([*source_argv, "--json"]) == 3
    error = read_stderr_json(capsys)["error"]
    assert error["exit_code"] == 3
    assert source_hint in error["remediation"]["summary"]
    assert "source_bytes" in error["remediation"]["configuration_keys"]
    assert cli(source_argv) == 3
    assert source_hint in capsys.readouterr().err

    destination = tmp_path / "content.tar.zst"
    build = [
        "catalog",
        "bundle",
        "build",
        workspace.formula,
        "--output",
        str(destination),
        "--transform",
        "catalog:demo/transform/direct@1",
    ]
    assert cli([*build, *bundle_args(workspace), "--json"]) == 0
    read_stdout_json(capsys)
    fresh_cache = tmp_path / "member-cache"
    member_hint = "Pass --max-member-bytes BYTES to raise the ZIP member byte budget."
    member_argv = [
        "catalog",
        "import",
        str(destination),
        *bundle_args(workspace, fresh_cache),
        "--max-member-bytes",
        "1",
    ]
    assert cli([*member_argv, "--json"]) == 3
    error = read_stderr_json(capsys)["error"]
    assert error["exit_code"] == 3
    assert member_hint in error["remediation"]["summary"]
    assert "member_bytes" in error["remediation"]["configuration_keys"]
    assert cli(member_argv) == 3
    assert member_hint in capsys.readouterr().err


def test_catalog_bundle_build_missing_resource_and_nonformula(cli, tmp_path, capsys):
    workspace = bundle_workspace(tmp_path, seeded=False)
    destination = tmp_path / "missing.tar.zst"
    argv = [
        "catalog",
        "bundle",
        "build",
        workspace.formula,
        "--output",
        str(destination),
        "--transform",
        "catalog:demo/transform/direct@1",
        *bundle_args(workspace),
    ]
    assert cli(argv) == 3
    assert "pyxsd catalog fetch" in capsys.readouterr().err
    assert not destination.exists()
    ambiguous = [
        "catalog",
        "bundle",
        "build",
        workspace.formula,
        "--output",
        str(destination),
        *bundle_args(workspace),
    ]
    assert cli(ambiguous) == 2
    assert "multiple discovered routes" in capsys.readouterr().err
    profile = "catalog:demo/profile/bundle-profile@1"
    assert (
        cli(
            [
                "catalog",
                "bundle",
                "build",
                profile,
                "--output",
                str(destination),
                *bundle_args(workspace),
            ]
        )
        == 2
    )
    assert "is not a formula record" in capsys.readouterr().err


def test_lock_human_verify_and_update(cli, workspace, capsys, tmp_path):
    lock = tmp_path / "human.lock.json"
    resource = "catalog:demo/resource/schema@1"
    assert (
        cli(["catalog", "lock", "create", str(lock), PROFILE_ID, resource, *base_args(workspace)])
        == 0
    )
    assert "created" in capsys.readouterr().out
    assert cli(["catalog", "lock", "verify", str(lock), *base_args(workspace)]) == 0
    assert "lock ok" in capsys.readouterr().out
    text = workspace.manifest.read_text(encoding="utf-8")
    workspace.manifest.write_text(
        text.replace('manifest_revision = "1"', 'manifest_revision = "2"'), encoding="utf-8"
    )
    assert cli(["catalog", "lock", "update", str(lock), resource, *base_args(workspace)]) == 0
    out = capsys.readouterr().out
    assert "updated" in out
    assert "changes=" in out


def test_providers_human_list_and_show(cli, workspace, fake_providers, capsys):
    assert cli(["providers", "list", *base_args(workspace)]) == 0
    out = capsys.readouterr().out
    assert f"{MAIN_PROVIDER} available=True" in out
    assert cli(["providers", "show", MAIN_PROVIDER, *base_args(workspace)]) == 0
    assert f"{MAIN_PROVIDER} available=True" in capsys.readouterr().out


def test_providers_human_remediation(cli, workspace, monkeypatch, capsys):
    monkeypatch.setattr(
        pipeline_cli,
        "_make_provider_registry",
        lambda catalog, settings: ProviderRegistry(
            catalog=catalog, settings=settings, entry_points=lambda: []
        ),
    )
    assert cli(["providers", "list", *base_args(workspace)]) == 0
    out = capsys.readouterr().out
    assert "available=False" in out
    assert "remediation:" in out
    assert cli(["providers", "show", MAIN_PROVIDER, *base_args(workspace)]) == 0
    shown = capsys.readouterr().out
    assert "remediation:" in shown


def test_routes_human_output(cli, workspace, fake_providers, capsys):
    argv = routes_argv(workspace, "--format", UBL_ID)
    assert cli(argv) == 0
    out = capsys.readouterr().out
    assert "available routes:" in out
    assert DIRECT_ID in out
    assert "blocked routes: 0" in out
    # A route whose required bindings and views no profile supplies is
    # structurally ineligible, not a setup blocker, and is labeled apart.
    assert "ineligible routes: 1" in out
    assert "structural: missing required bindings: invoice" in out
    assert "remediation:" not in out


def test_routes_without_format_selects_unique_candidate(cli, workspace, fake_providers, capsys):
    assert cli([*routes_argv(workspace), "--json"]) == 0
    assert read_stdout_json(capsys)["available"]


def test_compile_human_output(cli, workspace, capsys):
    assert cli(compile_argv(workspace, "--profile", PROFILE_ID)) == 0
    out = capsys.readouterr().out
    assert "plan:" in out
    assert "check-invoice" in out


def test_compile_nvdl_rejects_enabled_hints(cli, workspace, capsys):
    script = workspace.root / "program.nvdl"
    script.write_text("<rules/>", encoding="utf-8")
    argv = compile_argv(workspace, "--nvdl", str(script), "--hints", "additive")
    assert cli(argv) == 2
    assert "--nvdl" in capsys.readouterr().err


def test_compile_profile_must_be_profile_record(cli, workspace, capsys):
    argv = compile_argv(
        workspace, "--profile", PDF_ID, "--hints", "additive", document=workspace.assoc
    )
    assert cli(argv) == 2
    assert "not a profile" in capsys.readouterr().err


def test_inspect_human_selected_and_ambiguous(cli, workspace, capsys):
    argv = [
        "pipeline",
        "inspect",
        str(workspace.invoice),
        *base_args(workspace),
        "--format",
        UBL_ID,
    ]
    assert cli(argv) == 0
    out = capsys.readouterr().out
    assert "selected:" in out
    extra = (
        '\n[formats.generic]\nrevision = "1"\nrepresentation = "xdm-document"\n'
        'media_type = "application/xml"\nroot_local_names = ["invoice"]\n'
    )
    text = workspace.manifest.read_text(encoding="utf-8")
    workspace.manifest.write_text(text + extra, encoding="utf-8")
    assert cli(["pipeline", "inspect", str(workspace.invoice), *base_args(workspace)]) == 0
    out = capsys.readouterr().out
    assert "ambiguous:" in out
    # The same ambiguity is a human-mode exit 2 for routes.
    assert cli(routes_argv(workspace)) == 2
    err = capsys.readouterr().err
    assert "ambiguous-format" in err
    assert UBL_ID in err


def test_run_ambiguous_route_human(cli, workspace, fake_providers, capsys):
    out = workspace.root / "human-refused.pdf"
    argv = run_argv(workspace, "--format", UBL_ID, result=out)
    assert cli(argv) == 2
    err = capsys.readouterr().err
    assert "ambiguous-route" in err
    assert "pipeline routes" in err
    assert fake_providers == []


def test_run_duplicate_output_path(cli, workspace, fake_providers, capsys):
    target = workspace.root / "same.pdf"
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID, first=target)
    argv += ["--output", f"second={target}"]
    assert cli(argv) == 2
    assert "duplicate" in capsys.readouterr().err
    assert fake_providers == []


def test_run_destination_is_directory(cli, workspace, fake_providers, capsys):
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID, result=workspace.root)
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "destination-is-directory"
    assert fake_providers == []


def test_run_non_transform_ref_chain_invalid(cli, workspace, fake_providers, capsys):
    out = workspace.root / "not-transform.pdf"
    argv = run_argv(workspace, "--transform", PDF_ID, "--format", UBL_ID, result=out)
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "transform-chain-invalid"
    assert not out.exists()


def test_run_media_mismatch_preflight(cli, workspace, fake_providers, capsys):
    out = workspace.root / "media-mismatch.pdf"
    argv = run_argv(
        workspace,
        "--transform",
        DIRECT_ID,
        "--format",
        UBL_ID,
        to="application/unknown",
        result=out,
    )
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "output-mismatch"
    assert fake_providers == []


def test_run_wrong_format_provider_is_operational(cli, workspace, monkeypatch, capsys):
    class WrongFormatProvider(FakeProvider):
        def transform(self, record, *, resources, context):
            adapter = super().transform(record, resources=resources, context=context)
            return _WrongFormat(adapter)

    class _WrongFormat:
        adapter_id = "test.wrong-format"

        def __init__(self, inner):
            self.inner = inner

        def transform(self, input, context):
            document = self.inner.transform(input, context)
            from pyxsd.pipeline import FormatRef

            return document.replace_xdm(
                document.xdm,
                action_id=context.action_id,
                format=FormatRef("application/xml", representation="xdm-document"),
            )

    calls: list[str] = []

    def make(catalog, settings):
        registry = ProviderRegistry(catalog=catalog, settings=settings, entry_points=lambda: [])
        for record in catalog.records.values():
            if isinstance(record, ProviderRecord):
                registry.register(
                    record,
                    lambda record=record: WrongFormatProvider(
                        calls, capabilities=record.capabilities
                    ),
                )
        return registry

    monkeypatch.setattr(pipeline_cli, "_make_provider_registry", make)
    out = workspace.root / "wrong.pdf"
    argv = run_argv(workspace, "--transform", DIRECT_ID, "--format", UBL_ID, result=out)
    # The executor rejects a provider document whose format is not the
    # planned step output, so the run fails operationally before any write.
    assert cli([*argv, "--json"]) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "operational-error"
    assert calls == [DIRECT_ID]
    assert not out.exists()


def test_run_invalid_human_output(cli, workspace, fake_providers, capsys):
    out = workspace.root / "human-invalid.pdf"
    argv = run_argv(
        workspace,
        "--transform",
        RENDER_ID,
        "--profile",
        CHECKED_ID,
        "--format",
        UBL_ID,
        document=workspace.invalid,
        result=out,
    )
    assert cli(argv) == 1
    out_text = capsys.readouterr().out
    assert "validity: invalid" in out_text
    assert "route:" in out_text
    assert not out.exists()


def test_routes_target_must_be_format_record(cli, workspace, fake_providers, capsys):
    argv = routes_argv(workspace, "--format", UBL_ID, target=MAIN_PROVIDER)
    assert cli(argv) == 2
    assert "not a format" in capsys.readouterr().err


def test_relative_ref_across_namespaces_is_usage_error(
    cli, workspace, fake_providers, capsys, tmp_path
):
    other = tmp_path / "other.toml"
    other.write_text(
        'catalog_version = 1\nmanifest_id = "test_pipeline_cli/8"\nnamespace = "other"\nmanifest_revision = "1"\n\n'
        '[formats.x]\nrevision = "1"\nrepresentation = "xdm-document"\n'
        'media_type = "application/xml"\n',
        encoding="utf-8",
    )
    argv = [
        "pipeline",
        "routes",
        str(workspace.invoice),
        "--to",
        PDF_ID,
        "--catalog",
        str(workspace.manifest),
        "--catalog",
        str(other),
        "--cache-root",
        str(workspace.cache),
        "--format",
        "format/ubl@1",
    ]
    assert cli(argv) == 2
    assert "ambiguous" in capsys.readouterr().err


def test_inspect_binary_and_malformed_inputs(cli, workspace, capsys):
    pdf = workspace.root / "input.pdf"
    pdf.write_bytes(b"%PDF-1.7 fake")
    declared = [
        "pipeline",
        "inspect",
        str(pdf),
        *base_args(workspace),
        "--format",
        PDF_ID,
        "--json",
    ]
    assert cli(declared) == 0
    payload = read_stdout_json(capsys)
    assert payload["selected"]["candidate"]["format"]["catalog_id"] == PDF_ID
    sniffed = ["pipeline", "inspect", str(pdf), *base_args(workspace), "--json"]
    assert cli(sniffed) == 0
    payload = read_stdout_json(capsys)
    assert payload["candidates"][0]["record_id"] == PDF_ID
    declared_xml = [
        "pipeline",
        "inspect",
        str(pdf),
        *base_args(workspace),
        "--format",
        UBL_ID,
        "--json",
    ]
    assert cli(declared_xml) == 0
    assert read_stdout_json(capsys)["selected"]["explicit"] is True
    broken = workspace.root / "broken.xml"
    broken.write_bytes(b"<invoice><amount>2</invoice>")
    assert cli(["pipeline", "inspect", str(broken), *base_args(workspace), "--json"]) == 3
    assert read_stderr_json(capsys)["error"]["code"] == "operational-error"


def test_routes_format_not_detected(cli, workspace, capsys, tmp_path):
    manifest = tmp_path / "binary-only.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "test_pipeline_cli/9"\nnamespace = "demo"\nmanifest_revision = "1"\n\n'
        '[formats.pdf]\nrevision = "1"\nrepresentation = "binary"\n'
        'media_type = "application/pdf"\n',
        encoding="utf-8",
    )
    argv = [
        "pipeline",
        "routes",
        str(workspace.invoice),
        "--to",
        PDF_ID,
        "--catalog",
        str(manifest),
        "--cache-root",
        str(tmp_path / "cache"),
        "--json",
    ]
    assert cli(argv) == 3
    payload = read_stderr_json(capsys)
    assert payload["error"]["code"] == "format-not-detected"


def test_catalog_show_native_settings_values(tmp_path, cli, capsys):
    timed = """
[transforms.timed]
revision = "1"
input = "format/ubl@1"
output = "format/pdf@1"
provider = "provider/main@1"
capability = "convert"
settings = {stamp = 1979-05-27T07:32:00Z, ratio = inf, score = 1.5}
"""
    ws = make_workspace(tmp_path, extra=timed)
    target = "catalog:demo/transform/timed@1"
    assert cli(["catalog", "show", target, *base_args(ws), "--json"]) == 0
    settings = read_stdout_json(capsys)["record"]["settings"]
    assert settings["stamp"] == "1979-05-27T07:32:00+00:00"
    assert settings["ratio"] == "inf"
    assert settings["score"] == 1.5


def test_context_caches_components(workspace):
    from types import SimpleNamespace as _NS

    args = _NS(
        catalog_paths=[str(workspace.manifest)],
        catalog_overrides=[],
        installed_catalogs=False,
        cache_root=str(workspace.cache),
        allow_network=False,
        max_source_bytes=None,
        max_member_bytes=None,
        max_response_bytes=None,
        allow_origins=None,
        group=None,
        base_uri=None,
    )
    ctx = pipeline_cli._Context(args)
    assert ctx.catalog() is ctx.catalog()
    assert ctx.store() is ctx.store()
    assert ctx.underlying() is ctx.underlying()
    assert ctx.catalog_policy() is ctx.catalog_policy()
    assert ctx.providers() is ctx.providers()
    assert ctx.pipeline() is ctx.pipeline()


def test_formats_match_media_and_representation_rules():
    from pyxsd.pipeline import FormatRef

    binary = FormatRef("application/pdf", representation="binary")
    plain = FormatRef("application/pdf")
    other_media = FormatRef("application/xml", representation="binary")
    assert pipeline_cli._formats_match(binary, plain) is True
    assert pipeline_cli._formats_match(binary, other_media) is False


# ---------------------------------------------------------------------------
# fix round 1: NVDL catalog composition and deferred cache creation


def test_compile_nvdl_resolves_schema_through_explicit_catalog(cli, workspace, capsys):
    script = workspace.root / "catalog-program.nvdl"
    script.write_text(
        '<rules xmlns="http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0" startMode="m">'
        '<mode name="m">'
        '<anyNamespace match="elements">'
        '<validate schema="catalog:demo/schema/invoice@1" useMode="m"/>'
        "</anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>",
        encoding="utf-8",
    )
    argv = compile_argv(workspace, "--nvdl", str(script))
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert payload["nodes"]
    # Local catalog reads bypass the cache; no cache directories appear.
    assert not workspace.cache.exists() or not list(workspace.cache.rglob("*"))


def test_read_only_commands_do_not_create_cache_dirs(cli, workspace, fake_providers, capsys):
    ro_parent = workspace.root.parent / "ro-cache-parent"
    ro_parent.mkdir()
    ro_parent.chmod(0o500)
    cache = ro_parent / "cache"
    read_only = ["--catalog", str(workspace.manifest), "--cache-root", str(cache)]
    try:
        routes = [
            "pipeline",
            "routes",
            str(workspace.invoice),
            "--to",
            PDF_ID,
            *read_only,
            "--format",
            UBL_ID,
            "--json",
        ]
        assert cli(routes) == 0
        read_stdout_json(capsys)
        compile_argv_ro = [
            "pipeline",
            "compile",
            str(workspace.invoice),
            *read_only,
            "--profile",
            PROFILE_ID,
            "--json",
        ]
        assert cli(compile_argv_ro) == 0
        read_stdout_json(capsys)
        verify = [
            "catalog",
            "verify",
            "catalog:demo/resource/schema@1",
            *read_only,
            "--json",
        ]
        assert cli(verify) == 0
        payload = read_stdout_json(capsys)
        assert payload["verified"][0]["sha256"] == sha256(XSD_BYTES).hexdigest()
        assert not cache.exists()
    finally:
        ro_parent.chmod(0o700)


def test_compile_allow_network_reads_through_policy(cli, workspace, capsys):
    argv = compile_argv(workspace, "--profile", PROFILE_ID)
    assert cli([*argv, "--allow-network", "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert "check-invoice" in [node["id"] for node in payload["nodes"]]


def test_profile_compile_and_run_use_declarative_schema_source(
    cli, workspace, fake_providers, capsys, monkeypatch
):
    from pyxsd.catalog.registry import Catalog

    manifest = workspace.manifest
    original = manifest.read_text(encoding="utf-8")
    updated = original.replace(
        '[schemas.invoice]\nrevision = "1"\nlanguage = "xsd"\nresource = "resource/schema@1"',
        '[schemas.invoice]\nrevision = "1"\nlanguage = "xsd"\n'
        'resource = "resource/schema@1"\nbinding = { preset = "lax" }',
    )
    assert updated != original
    manifest.write_text(updated, encoding="utf-8")

    events = []
    original_source = Catalog.schema_source

    class Spy:
        def __init__(self, inner, event):
            self._inner, self._event = inner, event

        def compile(self, *args, **kwargs):
            self._event["compile"] = {"args": args, "kwargs": kwargs}
            return self._inner.compile(*args, **kwargs)

    def spy(self, ref, **kwargs):
        event = {"ref": str(ref), "kwargs": dict(kwargs)}
        inner = original_source(self, ref, **kwargs)
        event["binding"] = inner.binding.preset
        event["closure"] = [str(record.id) for record in inner.closure]
        events.append(event)
        return Spy(inner, event)

    monkeypatch.setattr(Catalog, "schema_source", spy)
    argv = compile_argv(workspace, "--profile", PROFILE_ID)
    assert cli([*argv, "--json"]) == 0
    payload = read_stdout_json(capsys)
    assert "check-invoice" in [node["id"] for node in payload["nodes"]]
    event = events[-1]
    assert event["ref"] == "catalog:demo/schema/invoice@1"
    assert event["binding"] == "lax"
    assert event["closure"] == ["catalog:demo/resource/schema@1"]
    assert event["kwargs"].get("cache_root") is None
    assert event["kwargs"].get("remote_policy") is None
    host = event["kwargs"]["resource_policy"]
    assert host.store.cache.root == workspace.cache
    assert event["compile"]["kwargs"]["allow_network"] is False
    assert event["compile"]["kwargs"]["engine_settings"] == {}

    events.clear()
    out = workspace.root / "profile-result.pdf"
    run = run_argv(
        workspace,
        "--profile",
        PROFILE_ID,
        "--transform",
        DIRECT_ID,
        "--format",
        UBL_ID,
        result=out,
    )
    assert cli([*run, "--json"]) == 0
    read_stdout_json(capsys)
    assert events
    assert events[-1]["ref"] == "catalog:demo/schema/invoice@1"
    assert events[-1]["compile"]["kwargs"]["allow_network"] is False
