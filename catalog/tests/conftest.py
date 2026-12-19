"""Real-asset fixtures for the catalog XRechnung proof.

Every fixture here fails hard when a mandatory native library, renderer,
or pinned upstream asset is missing: this suite is the no-skip proof that
the installed catalog works with real WeasyPrint/ReportLab and the real
UBL/EN 16931/XRechnung resources. Nothing in this directory skips.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from base64 import b64decode
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from pyxsd.catalog import (
    Catalog,
    CatalogResourcePolicy,
    FetchMode,
    ResourceCache,
    ResourceLimits,
    VerifiedResourceStore,
)
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    SourceRef,
)
from pyxsd.providers import ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData
from pyxsd.xdm.nodes import XdmDocument

NS = "catalog:pyxsd.official"
UBL_FORMAT = FormatRef(
    "application/xml",
    catalog_id=f"{NS}/format/ubl-invoice@1",
    representation="xdm-document",
)
PDF_FORMAT = FormatRef(
    "application/pdf",
    catalog_id=f"{NS}/format/pdf@1",
    representation="binary",
)
FORMULA = f"{NS}/formula/xrechnung-invoice-pdf@1"
DIRECT_IMPLEMENTATION = f"{NS}/implementation/xrechnung-reportlab@1"
CHAINED_IMPLEMENTATION = f"{NS}/implementation/xrechnung-xhtml-weasyprint@1"
CHAINED_IMPLEMENTATION_V2 = f"{NS}/implementation/xrechnung-xhtml-weasyprint@2"
NESTED_IMPLEMENTATION = f"{NS}/implementation/xhtml-pdf-weasyprint@adapter-1"

UPSTREAM_IDS = (
    f"{NS}/resource/ubl-invoice-2.3-xsd@2021-06-15",
    f"{NS}/resource/en16931-ubl-validation@validation-1.3.16",
    f"{NS}/resource/xrechnung-ubl-validation@2.6.0",
    f"{NS}/resource/kosit-xrechnung-sample@v2026-08-31",
)
SAMPLE_RESOURCE_ID = UPSTREAM_IDS[3]
SAMPLE_ENTRY = (
    "xrechnung-testsuite-2026-08-31/src/test/business-cases/standard/01.01a-INVOICE_ubl.xml"
)
SAMPLE_ENTRY_SHA256 = "74fb09c609d5fba15a8c543060998d3b92858f56a81fb5b0ed244d6794e498d1"
_DOWNLOAD_TIMEOUT = 120
_DOWNLOAD_CAP = 300 * 1024 * 1024
STORE_LIMITS = ResourceLimits(source_bytes=256 * 1024 * 1024, member_bytes=256 * 1024 * 1024)


def invoice_document(xml: bytes) -> PipelineDocument:
    """Wrap sample invoice bytes as a UBL pipeline document."""
    return PipelineDocument(
        (XdmDocument.parse(xml),),
        UBL_FORMAT,
        provenance=DocumentProvenance(
            SourceRef("01.01a-INVOICE_ubl.xml", sha256=hashlib.sha256(xml).hexdigest())
        ),
    )


def pdf_bytes(result: object) -> bytes:
    """Extract the binary PDF payload from a pipeline route result."""
    final_document = result.final_document  # type: ignore[attr-defined]
    return b64decode(final_document.xdm[0].lexical)


def pdf_text(pdf: bytes) -> str:
    """Extract all text from a PDF with pypdf (assertions only)."""
    reader = PdfReader(io.BytesIO(pdf))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def make_pipeline(
    catalog: Catalog,
    store: VerifiedResourceStore,
    *,
    policy: object = None,
    providers: ProviderRegistry | None = None,
    underlying: object = None,
) -> Pipeline:
    """Build a pipeline over the installed catalog and verified store.

    The built-in XSLT provider is registered explicitly, exactly as the
    trusted MCP worker registers the ``builtin-1`` sentinel; the catalog
    providers themselves arrive through installed entry points.
    """
    if policy is None:
        policy = CatalogResourcePolicy(
            catalog,
            underlying if underlying is not None else RemoteResourcePolicy(),
            store=store,
            fetch_mode=FetchMode.OFFLINE,
        )
    if providers is None:
        from pyxsd.pipeline.xslt import XsltProvider

        providers = ProviderRegistry(catalog=catalog)
        providers.register(catalog.get(f"{NS}/provider/xslt@builtin-1"), XsltProvider)
    return Pipeline(catalog=catalog, providers=providers, resource_policy=policy)


@pytest.fixture(scope="session")
def catalog() -> Catalog:
    """The installed official catalog, discovered through entry points."""
    discovered = Catalog.discover()
    assert f"{NS}/formula/xrechnung-invoice-pdf@1" in {
        str(record_id) for record_id in discovered.records
    }, "installed catalog does not contain the XRechnung formula"
    return discovered


@pytest.fixture(scope="session")
def assets(catalog: Catalog, tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """Download the four pinned upstream resources once and verify them.

    Each download is bounded in time and size, its SHA-256 must match the
    pinned record digest, and the verified bytes are published through
    ``VerifiedResourceStore.put`` (which re-verifies). Any failure raises
    instead of skipping.
    """
    root = tmp_path_factory.mktemp("pyxsd-catalog-proof-cache")
    store = VerifiedResourceStore(ResourceCache(root), STORE_LIMITS)
    contents: dict[str, bytes] = {}
    for resource_id in UPSTREAM_IDS:
        record = catalog.get(resource_id)
        url = record.url
        assert url is not None, f"{resource_id} has no URL to download"
        try:
            with urllib.request.urlopen(url, timeout=_DOWNLOAD_TIMEOUT) as response:
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    assert total <= _DOWNLOAD_CAP, (
                        f"{resource_id}: download from {url} exceeds the {_DOWNLOAD_CAP}-byte cap"
                    )
                    chunks.append(chunk)
                content = b"".join(chunks)
        except AssertionError:
            raise
        except Exception as exc:
            raise AssertionError(
                f"failed to download pinned resource {resource_id} from {url}: {exc}"
            ) from exc
        digest = hashlib.sha256(content).hexdigest()
        assert digest == record.sha256, (
            f"{resource_id}: downloaded SHA-256 {digest} != pinned {record.sha256}"
        )
        store.put(record, ResourceData(url, content), provenance=record.provenance)
        contents[resource_id] = content

    with zipfile.ZipFile(io.BytesIO(contents[SAMPLE_RESOURCE_ID])) as archive:
        sample_xml = archive.read(SAMPLE_ENTRY)
    assert hashlib.sha256(sample_xml).hexdigest() == SAMPLE_ENTRY_SHA256, (
        "KoSIT sample member digest does not match the pinned entry digest"
    )
    assert b">336.9<" in sample_xml, "sample invoice does not carry the pinned 336.9 amounts"
    cached_sample = store.cached(
        catalog.get(SAMPLE_RESOURCE_ID),
        provenance=catalog.get(SAMPLE_RESOURCE_ID).provenance,
        authorize=lambda _record, _origins: None,
    )
    assert cached_sample is not None and cached_sample.digest == SAMPLE_ENTRY_SHA256
    return SimpleNamespace(store=store, contents=contents, sample_xml=sample_xml, root=root)


@pytest.fixture(scope="session")
def sample_path(tmp_path_factory: pytest.TempPathFactory, assets: SimpleNamespace) -> Path:
    """The sample invoice written to a session file (for subprocess-free reuse)."""
    path = tmp_path_factory.mktemp("pyxsd-catalog-proof-input") / "01.01a-INVOICE_ubl.xml"
    path.write_bytes(assets.sample_xml)
    return path


README_FETCH_REFS = UPSTREAM_IDS[:3]
_DOCUMENTED_FETCH_ARGS = (
    "catalog",
    "fetch",
    *README_FETCH_REFS,
    "--cache-root",
    ".cache",
    "--allow-network",
    "--max-source-bytes",
    "70000000",
    "--max-response-bytes",
    "70000000",
    "--allow-origin",
    "https://release-assets.githubusercontent.com",
)
_CLI_TIMEOUT = 1500


def _installed_executable() -> Path:
    """Return the console script installed beside the test interpreter."""
    candidate = Path(sys.executable).with_name("pyxsd")
    if candidate.is_file():
        return candidate
    found = shutil.which("pyxsd")
    assert found is not None, "the pyxsd console script is not installed in this environment"
    return Path(found)


@pytest.fixture(scope="session")
def documented_fetch(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """Run the README's clean-cache catalog fetch through the installed CLI."""
    executable = _installed_executable()
    root = tmp_path_factory.mktemp("pyxsd-catalog-setup") / "cache"
    existed_before = root.exists()
    entries_before = tuple(sorted(path.name for path in root.iterdir())) if root.is_dir() else ()
    argv = list(_DOCUMENTED_FETCH_ARGS)
    argv[argv.index("--cache-root") + 1] = str(root)
    completed = subprocess.run(
        [str(executable), *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=_CLI_TIMEOUT,
    )
    return SimpleNamespace(
        executable=executable,
        cache_root=root,
        argv=tuple(argv),
        existed_before=existed_before,
        entries_before=entries_before,
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )
