"""The XRechnung family's selection and verified archive contracts."""

import re
import runpy
import sys
import tomllib
from hashlib import sha256
from pathlib import Path

import pytest
from examples.xrechnung.common import sources
from examples.xrechnung.common.schemas import compile_schema

from pyxsd import Schema
from pyxsd.catalog import (
    Catalog,
    CatalogSettings,
    ResolvedResource,
    ResourceVerificationError,
)
from pyxsd.remote import HttpClientTransport

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_ID = "catalog:pyxsd.official/resource/ubl-invoice-2.3-xsd@2021-06-15"
SAMPLE_ID = "catalog:pyxsd.official/resource/kosit-xrechnung-sample@v2026-08-31"
CEN_ID = "catalog:pyxsd.official/resource/en16931-ubl-validation@validation-1.3.16"
RULES_ID = "catalog:pyxsd.official/resource/xrechnung-ubl-validation@2.6.0"
PREFIX = "xrechnung-testsuite-2026-08-31/src/test/"
PRIMARY = PREFIX + "business-cases/standard/01.01a-INVOICE_ubl.xml"
SCHEMA_ENTRY = "xsd/maindoc/UBL-Invoice-2.3.xsd"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("XRechnung read attempted network access")

    monkeypatch.setattr(HttpClientTransport, "fetch", unexpected)


@pytest.fixture
def installed():
    def lookup(name):
        try:
            return sources.resource(name)
        except FileNotFoundError as exc:
            pytest.skip(str(exc))

    return lookup


def test_family_selects_only_pinned_catalog_resources():
    selection = tomllib.loads((ROOT / "examples/xrechnung/sources.toml").read_text("utf-8"))
    assert selection == {
        "ubl-schema": {"resource": SCHEMA_ID},
        "ubl-data": {"resource": SAMPLE_ID, "sample_prefix": PREFIX},
    }


def test_example_tests_do_not_depend_on_the_legacy_layout():
    legacy = re.compile(
        r"\.cache[/\\]ubl-data|ubl-schemas|CACHE_ROOT\s*/\s*['\"]ubl-data|cache_path\("
    )
    offenders = [
        path.name
        for path in sorted((ROOT / "tests").glob("test_xrechnung*.py"))
        if legacy.search(path.read_text("utf-8"))
    ]
    assert offenders == []


def test_materialized_schema_preserves_relative_imports_and_expires(installed):
    selected = installed("ubl-schema")
    assert str(selected.record_id) == SCHEMA_ID
    assert selected.archive_entry == SCHEMA_ENTRY
    with sources.materialize("ubl-schema") as path:
        assert path.name == "UBL-Invoice-2.3.xsd"
        assert path.read_bytes() == selected.read_bytes()
        assert (path.parent / "../common/UBL-CommonBasicComponents-2.3.xsd").is_file()
        schema = Schema.compile(path)
        assert not schema.report.has_errors, schema.report
    assert not path.exists()


def test_offline_samples_are_the_39_verified_ubl_invoices(installed):
    selected = installed("ubl-data")
    assert str(selected.record_id) == SAMPLE_ID
    assert selected.archive_entry == PRIMARY
    invoices = sources.samples("ubl-data")
    assert len({invoice.archive_entry for invoice in invoices}) == len(invoices) == 39
    for invoice in invoices:
        assert isinstance(invoice, ResolvedResource)
        assert invoice.source_digest == selected.source_digest
        assert invoice.archive_entry is not None
        assert invoice.archive_entry.startswith(PREFIX)
        assert invoice.archive_entry.endswith("INVOICE_ubl.xml")
        assert sha256(invoice.read_bytes()).hexdigest() == invoice.digest
    primary = sources.resolve_sample("ubl-data", PRIMARY)
    assert primary.digest == "74fb09c609d5fba15a8c543060998d3b92858f56a81fb5b0ed244d6794e498d1"
    installed("ubl-schema")
    with primary.materialize() as path:
        assert not compile_schema(fresh=True).parse(path).report.has_errors


@pytest.mark.parametrize(
    "relative",
    [
        "/invoice.xml",
        "C:/invoice.xml",
        "C:invoice.xml",
        "../invoice.xml",
        "x/../../invoice.xml",
        "x/../invoice.xml",
        r"x\i",
        r"\\server\share\invoice.xml",
    ],
)
def test_resolve_sample_rejects_unsafe_paths_before_accessing_cache(relative):
    with pytest.raises(ValueError, match="sample"):
        sources.resolve_sample("ubl-data", relative)


def test_resolve_sample_rejects_missing_members(installed):
    installed("ubl-data")
    with pytest.raises(FileNotFoundError, match=r"missing-INVOICE_ubl\.xml"):
        sources.resolve_sample("ubl-data", PREFIX + "missing-INVOICE_ubl.xml")


def test_cache_miss_names_the_exact_fetch_selection(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    with pytest.raises(FileNotFoundError) as raised:
        sources.resource("ubl-schema")
    assert "pyxsd catalog fetch" in str(raised.value)
    assert SCHEMA_ID in str(raised.value)


def test_missing_catalog_names_the_exact_fetch_selection(monkeypatch):
    empty = Catalog.discover(installed=False)
    monkeypatch.setattr(Catalog, "discover", lambda: empty)
    with pytest.raises(FileNotFoundError) as raised:
        sources.resource("ubl-data")
    assert "pyxsd catalog fetch" in str(raised.value)
    assert SAMPLE_ID in str(raised.value)


def test_corrupt_cache_names_the_exact_fetch_selection(installed, monkeypatch, tmp_path):
    installed("ubl-data")
    cache = sources.cache_root()
    digest = sources.resource("ubl-data").source_digest
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / f"{digest}.json").write_bytes((cache / "metadata" / f"{digest}.json").read_bytes())
    objects = tmp_path / "objects/sha256"
    objects.mkdir(parents=True)
    (objects / digest).write_bytes(b"corrupt archive")
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    with pytest.raises(ResourceVerificationError) as raised:
        sources.resource("ubl-data")
    assert "pyxsd catalog fetch" in str(raised.value)
    assert SAMPLE_ID in str(raised.value)
    assert "--force --only ubl-data" in str(raised.value)


def test_family_cache_root_follows_catalog_settings(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from tests.catalog.test_resource_cache import DATA, allow, record

    from pyxsd import pipeline_cli

    monkeypatch.setattr(sources, "SETTINGS", CatalogSettings(cache_root=str(tmp_path)))
    monkeypatch.setattr(sources, "CACHE_ROOT", None)
    assert sources.cache_root() == tmp_path
    store = sources._store()
    view = store.put(record(), DATA)
    assert (tmp_path / "objects" / "sha256" / record().sha256).is_file()
    replayed = sources._store().cached(record(), authorize=allow)
    assert replayed is not None
    assert replayed.read_bytes() == view.read_bytes() == DATA.content

    monkeypatch.setattr(sources, "SETTINGS", CatalogSettings())
    args = SimpleNamespace(
        catalog_paths=[],
        cache_root=None,
        allow_network=False,
        max_source_bytes=None,
        max_member_bytes=None,
        max_response_bytes=None,
        allow_origins=None,
    )
    context = pipeline_cli._Context(args)
    assert sources.cache_root() == context.store().cache.root


def test_fetch_reuses_all_four_verified_archives(installed):
    installed("ubl-schema")
    installed("ubl-data")
    installed("en16931-rules")
    installed("xrechnung-rules")
    assert tuple(str(resource.record_id) for resource in sources.fetch_sources()) == (
        SCHEMA_ID,
        SAMPLE_ID,
        CEN_ID,
        RULES_ID,
    )


def test_download_script_can_fetch_only_the_named_selection(installed, monkeypatch, capsys):
    from examples.xrechnung import download_sources

    installed("ubl-data")
    script = str(Path(download_sources.__file__))
    monkeypatch.setattr(sys, "argv", [script, "--only", "ubl-data"])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(script, run_name="__main__")
    assert raised.value.code == 0
    assert capsys.readouterr().out == f"verified: {SAMPLE_ID}\n"
