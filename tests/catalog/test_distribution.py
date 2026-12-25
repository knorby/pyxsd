"""Core discovers installed manifest distributions without importing engines."""

import importlib
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

from pyxsd.catalog import Catalog

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ID = "installed:example-catalog:local:records.toml"
RECORD_ID = "catalog:example.installed/format/example@1"
MANIFEST = """\
catalog_version = 1
manifest_id = "example.installed/records"
namespace = "example.installed"
manifest_revision = "1"

[formats.example]
revision = "1"
media_type = "application/xml"
representation = "xdm-document"
"""
FORBIDDEN_PREFIXES = (
    "pyxsd.providers",
    "pyxsd.xslt",
    "pyxsd.schema",
    "pyxsd.transforms",
    "pyxsd.mcp",
    "pyxsd.integrations",
)
FIRST_IMPORT_SCRIPT = """\
import importlib.metadata
import json
import sys

from pyxsd.catalog import Catalog

prefixes = json.loads(sys.argv[1])
synthetic = [
    point
    for point in importlib.metadata.entry_points(group="pyxsd.catalog")
    if point.dist is not None and point.dist.name == "example-catalog"
]
catalog = Catalog.discover(entry_points=lambda: synthetic)
forbidden = {
    prefix: sorted(
        name for name in sys.modules if name == prefix or name.startswith(prefix + ".")
    )
    for prefix in prefixes
}
print(json.dumps({"sources": list(catalog.sources), "forbidden": forbidden}))
"""


def install_distribution(root):
    """Write the on-disk layout of an installed ``example-catalog`` distribution.

    The layout is written literally so the test needs neither the sibling
    project nor a build: a ``.dist-info`` directory with ``METADATA`` and
    ``entry_points.txt`` beside the importable ``example_catalog`` package.
    """
    package = root / "example_catalog"
    manifests = package / "manifests"
    manifests.mkdir(parents=True)
    (package / "__init__.py").write_text('"""Synthetic catalog contributor."""\n', encoding="utf-8")
    (manifests / "__init__.py").write_text('"""Synthetic catalog manifests."""\n', encoding="utf-8")
    (manifests / "records.toml").write_text(MANIFEST, encoding="utf-8")
    info = root / "example_catalog-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: example-catalog\nVersion: 0.1.0\nRequires-Python: >=3.11\n",
        encoding="utf-8",
    )
    (info / "entry_points.txt").write_text(
        "[pyxsd.catalog]\nlocal = example_catalog.manifests\n", encoding="utf-8"
    )


def discover_in_process(monkeypatch, root):
    """Discover a synthetic installation from *root* and drop its modules.

    ``example_catalog`` is loaded from *root* only, so the package name is
    removed afterwards to keep a later load from another root honest.
    """
    install_distribution(root)
    monkeypatch.syspath_prepend(str(root))
    importlib.invalidate_caches()
    try:
        return Catalog.discover(
            entry_points=lambda: [
                point
                for point in importlib.metadata.entry_points(group="pyxsd.catalog")
                if point.dist is not None and point.dist.name == "example-catalog"
            ]
        )
    finally:
        sys.modules.pop("example_catalog.manifests", None)
        sys.modules.pop("example_catalog", None)


def test_synthetic_installation_is_enumerated_by_importlib_metadata(monkeypatch, tmp_path):
    catalog = discover_in_process(monkeypatch, tmp_path)
    assert SOURCE_ID in catalog.sources
    assert catalog.get(RECORD_ID).media_type == "application/xml"


def test_clean_first_import_loads_no_engine_or_provider_modules(tmp_path):
    install_distribution(tmp_path)
    environment = dict(
        os.environ,
        PYTHONPATH=str(tmp_path),
    )
    result = subprocess.run(
        [sys.executable, "-c", FIRST_IMPORT_SCRIPT, json.dumps(FORBIDDEN_PREFIXES)],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert SOURCE_ID in payload["sources"]
    for prefix, modules in payload["forbidden"].items():
        assert modules == [], prefix
