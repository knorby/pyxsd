"""Exercise XHTML publication with independently installed candidate wheels."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from pypdf import PdfReader

CATALOG_ROOT = Path(__file__).resolve().parents[1]
# Scope: production Python files changed by the XHTML publication plan.
PUBLICATION_MODULES = (
    "adapters/xhtml.py",
    "adapters/weasyprint.py",
    "adapters/_cli.py",
    "adapters/_cli_hook.py",
    "adapters/_pdf.py",
    "runners/weasyprint.py",
)
# Pin the public imports used by publication, including the imported names:
# ``from pyxsd.catalog import records`` also reaches a private core module.
PUBLIC_CORE_IMPORTS = {
    "pyxsd.catalog": {
        "CatalogRecord",
        "CatalogResourcePolicy",
        "ResolvedResource",
        "ResourceRecord",
        "TransformRecord",
    },
    "pyxsd.formats.xhtml": {
        "XhtmlPackageError",
        "XhtmlPackageInspection",
        "compose_xhtml",
        "inspect_xhtml_package",
    },
    "pyxsd.pipeline.adapters": {"AdapterContext", "TransformAdapter", "TransformInput"},
    "pyxsd.pipeline.documents": {"PipelineDocument"},
    "pyxsd.pipeline.errors": {
        "AdapterExecutionError",
        "CapabilityUnavailable",
        "Remediation",
        "ResourceLimitError",
        "ResourceUriError",
    },
    "pyxsd.pipeline.providers": {"ProviderExecutionContext"},
    "pyxsd.pipeline.resources": {"PipelineResource", "ResourceBag"},
    "pyxsd.pipeline.values": {"DocumentProvenance", "FormatRef", "SourceRef"},
    "pyxsd.providers": {"ProviderContext", "ProviderProbe"},
    "pyxsd.providers.local": {
        "ConfinementProfile",
        "LocalInvocation",
        "LocalProcessError",
        "ProcessLimits",
        "ProcessSpawnError",
        "confine_local",
        "run_local",
    },
    "pyxsd.resource_policy": {"ResourcePolicy", "ResourcePolicyError", "policy_compilation"},
    "pyxsd.xdm": {"as_xdm"},
    "pyxsd.xslt": {"SerializationParameters", "XsltSerializationError", "encode_xdm"},
}
NS = "catalog:pyxsd.official"
INVOICE_ASSETS = (
    f"{NS}/resource/ubl-invoice-2.3-xsd@2021-06-15",
    f"{NS}/resource/en16931-ubl-validation@validation-1.3.16",
    f"{NS}/resource/xrechnung-ubl-validation@2.6.0",
    f"{NS}/resource/kosit-xrechnung-sample@v2026-08-31",
)
ASSET_ORIGINS = ("https://release-assets.githubusercontent.com", "https://codeload.github.com")
INVOICE_SCRIPT = """
import sys
from base64 import b64decode
from pathlib import Path

from pyxsd.catalog import Catalog, CatalogResourcePolicy, FetchMode, ResourceCache
from pyxsd.catalog import ResourceLimits, VerifiedResourceStore
from pyxsd.pipeline import DocumentProvenance, FormatRef, Pipeline, PipelineDocument
from pyxsd.pipeline import PipelineResource, SourceRef, Validity
from pyxsd.pipeline.xslt import XsltProvider
from pyxsd.providers import ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy

ns = "catalog:pyxsd.official"
catalog = Catalog.discover()
store = VerifiedResourceStore(ResourceCache(Path("cache")), ResourceLimits(source_bytes=70000000))
policy = CatalogResourcePolicy(
    catalog, RemoteResourcePolicy(allowed_origins=sys.argv[1:]),
    store=store, fetch_mode=FetchMode.OFFLINE,
)
sample = policy.read(f"{ns}/resource/kosit-xrechnung-sample@v2026-08-31", base=None, purpose="text")
source = SourceRef(sample.source_id)
invoice_member = PipelineResource.from_bytes(
    "invoice.xml", sample.content, origin=source, media_type="application/xml",
)
ubl = FormatRef(
    "application/xml", catalog_id=f"{ns}/format/ubl-invoice@1", representation="xdm-document",
)
pdf = FormatRef("application/pdf", catalog_id=f"{ns}/format/pdf@1", representation="binary")
invoice = PipelineDocument((invoice_member.to_xdm(),), ubl, provenance=DocumentProvenance(source))
providers = ProviderRegistry(catalog=catalog)
providers.register(catalog.get(f"{ns}/provider/xslt@builtin-1"), XsltProvider)
pipeline = Pipeline(catalog=catalog, providers=providers, resource_policy=policy)
for version in (1, 2):
    implementation = f"{ns}/implementation/xrechnung-xhtml-weasyprint@{version}"
    routes = pipeline.routes(
        invoice, pdf, source=ubl, formula=f"{ns}/formula/xrechnung-invoice-pdf@1",
        implementation=implementation,
    )
    assert routes.available, routes.blocked
    (route,) = routes.available
    assert route.gates == ("invoice-valid", "invoice-valid.2", "invoice-valid.3")
    assert tuple(str(step.transform_id) for step in route.steps) == (
        f"{ns}/transform/ubl-invoice-xhtml@1",
        f"{ns}/transform/xhtml-resources@{version}",
        f"{ns}/transform/xhtml-pdf@{version}",
    )
    assert route.transport == "in-process"
    result = pipeline.run_route(route, invoice)
    for action in ("ubl-xsd", "en16931", "xrechnung-rules"):
        assert result.actions[action].validity is Validity.VALID, action
    assert result.final_document.format.catalog_id == pdf.catalog_id
    Path(f"invoice-{version}.pdf").write_bytes(b64decode(result.final_document.xdm[0].lexical))
"""


def assert_public_core_imports(source: str, filename: str) -> None:
    imports = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Import):
            imports.extend((alias.name, ()) for alias in node.names)
        if isinstance(node, ast.ImportFrom) and node.module:
            imports.append((node.module, tuple(alias.name for alias in node.names)))
    for module, names in imports:
        if module == "pyxsd" or module.startswith("pyxsd."):
            unsupported = set(names) - PUBLIC_CORE_IMPORTS.get(module, set())
            assert module in PUBLIC_CORE_IMPORTS and not unsupported, (
                f"{filename}: unsupported import from {module}: {sorted(unsupported)}"
            )


@pytest.mark.parametrize(
    "source",
    [
        "import pyxsd.catalog.records as records",
        "from pyxsd import resource_refs",
        "from pyxsd.catalog import records as pinned_records",
        "from pyxsd.providers import *",
        "if TYPE_CHECKING:\n    from pyxsd.xslt.serialization.serializer import Serializer",
    ],
)
def test_publication_import_audit_rejects_private_imports(source: str) -> None:
    with pytest.raises(AssertionError, match="unsupported import"):
        assert_public_core_imports(source, "adapter.py")


@pytest.mark.parametrize("filename", PUBLICATION_MODULES)
def test_publication_imports_use_public_core_modules(filename: str) -> None:
    path = CATALOG_ROOT / "src" / "pyxsd_catalog" / filename
    assert_public_core_imports(path.read_text(encoding="utf-8"), filename)


@pytest.mark.skipif(
    not (os.environ.get("PYXSD_WHEEL") and os.environ.get("PYXSD_CATALOG_WHEEL")),
    reason="set both PYXSD_WHEEL and PYXSD_CATALOG_WHEEL for wheel proof",
)
def test_xhtml_publication_from_wheels(tmp_path: Path) -> None:
    core_wheel = Path(os.environ["PYXSD_WHEEL"]).resolve(strict=True)
    catalog_wheel = Path(os.environ["PYXSD_CATALOG_WHEEL"]).resolve(strict=True)
    assert core_wheel.suffix == catalog_wheel.suffix == ".whl"
    assert not tmp_path.resolve().is_relative_to(CATALOG_ROOT.parent)
    with ZipFile(catalog_wheel) as wheel:
        for filename in PUBLICATION_MODULES:
            assert_public_core_imports(wheel.read(f"pyxsd_catalog/{filename}").decode(), filename)

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)

    def run(*args: str) -> None:
        completed = subprocess.run(
            args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=1500
        )
        assert completed.returncode == 0, f"{args[:3]}\n{completed.stdout}\n{completed.stderr}"

    venv = tmp_path / "wheel-env"
    run("uv", "--no-config", "venv", "--python", sys.executable, str(venv))
    python = str(venv / "bin" / "python")
    run(
        "uv",
        "--no-config",
        "pip",
        "install",
        "--python",
        python,
        str(core_wheel),
        f"{catalog_wheel}[xrechnung]",
    )
    run(
        python,
        "-I",
        "-c",
        "import sys, pyxsd, pyxsd_catalog\n"
        "from pathlib import Path\n"
        "for package in (pyxsd, pyxsd_catalog):\n"
        "    assert Path(package.__file__).resolve().is_relative_to(Path(sys.prefix))\n",
    )
    readme = (CATALOG_ROOT / "README.md").read_text(encoding="utf-8")
    publication = readme.split("## Publish an XHTML article", 1)[1]
    article = publication.split("```python\n", 1)[1].split("```", 1)[0]
    run(python, "-I", "-c", article)
    run(
        python,
        "-I",
        "-m",
        "pyxsd",
        "catalog",
        "fetch",
        *INVOICE_ASSETS,
        "--cache-root",
        "cache",
        "--allow-network",
        "--max-source-bytes",
        "70000000",
        "--max-response-bytes",
        "70000000",
        "--allow-origin",
        ASSET_ORIGINS[0],
        "--allow-origin",
        ASSET_ORIGINS[1],
    )
    run(python, "-I", "-c", INVOICE_SCRIPT, *ASSET_ORIGINS)

    for name, expected_text in (
        ("article.pdf", "A field guide to clouds"),
        ("invoice-1.pdf", "336.9"),
        ("invoice-2.pdf", "336.9"),
    ):
        data = (tmp_path / name).read_bytes()
        assert data.startswith(b"%PDF-")
        pdf = PdfReader(BytesIO(data))
        text = " ".join(page.extract_text() for page in pdf.pages)
        assert expected_text in " ".join(text.split())
        metadata = pdf.metadata
        assert metadata is not None and "/Producer" not in metadata
        assert "weasyprint" not in str(metadata).lower()
        assert "pyxsd" not in str(metadata).lower()
        if name == "article.pdf":
            assert float(pdf.pages[0].mediabox.width) == pytest.approx(8 * 72 / 2.54)
