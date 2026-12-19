"""The pyxsd-catalog distribution ships declarative manifests and no engine code."""

import configparser
import importlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from email import message_from_string
from pathlib import Path

import pytest
from tests.catalog.test_sources import entry_point

from pyxsd.catalog import (
    Catalog,
    CatalogCompatibilityError,
    CatalogDefinitionError,
    ManifestReader,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROJECT = REPO_ROOT / "catalog"
CORE = PROJECT / "src/pyxsd_catalog/manifests/core.toml"
SOURCE_ID = "installed:pyxsd-catalog:official:core.toml"
MANIFEST_SOURCE = "catalog:pyxsd.official"
CORE_TEXT = 'catalog_version = 1\nnamespace = "pyxsd.official"\nmanifest_revision = "2026-12-06"\n'
FORBIDDEN_PREFIXES = (
    "pyxsd.providers",
    "pyxsd.xslt",
    "pyxsd.schema",
    "pyxsd.transforms",
    "pyxsd.mcp",
    "pyxsd.integrations",
)
FIRST_IMPORT_SCRIPT = """\
import json
import sys

from pyxsd.catalog import Catalog

prefixes = json.loads(sys.argv[1])
catalog = Catalog.discover()
forbidden = {
    prefix: sorted(
        name for name in sys.modules if name == prefix or name.startswith(prefix + ".")
    )
    for prefix in prefixes
}
print(json.dumps({"sources": list(catalog.sources), "forbidden": forbidden}))
"""


def require_catalog_project():
    """Skip a test that needs the sibling ``catalog/`` project.

    A released source tree ships the tests without the child project, so the
    tests that read or build it skip there instead of failing.
    """
    if not (PROJECT / "pyproject.toml").is_file():
        pytest.skip("catalog/ is not present in this checkout")


def project_table():
    """Return the parsed ``catalog/pyproject.toml`` table."""
    with (PROJECT / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)


def install_distribution(root):
    """Write the on-disk layout of an installed ``pyxsd-catalog`` distribution.

    The layout is written literally so the test needs neither the sibling
    project nor a build: a ``.dist-info`` directory with ``METADATA`` and
    ``entry_points.txt`` beside the importable ``pyxsd_catalog`` package.
    """
    package = root / "pyxsd_catalog"
    manifests = package / "manifests"
    manifests.mkdir(parents=True)
    (package / "__init__.py").write_text(
        '"""Declarative catalog manifests for pyxsd."""\n', encoding="utf-8"
    )
    (manifests / "__init__.py").write_text(
        '"""Official pyxsd catalog manifests."""\n', encoding="utf-8"
    )
    (manifests / "core.toml").write_text(CORE_TEXT, encoding="utf-8")
    info = root / "pyxsd_catalog-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: pyxsd-catalog\nVersion: 0.1.0\nRequires-Python: >=3.11\n",
        encoding="utf-8",
    )
    (info / "entry_points.txt").write_text(
        "[pyxsd.catalog]\nofficial = pyxsd_catalog.manifests\n", encoding="utf-8"
    )


def discover_in_process(monkeypatch, root):
    """Discover a synthetic installation from *root* and drop its modules.

    ``pyxsd_catalog`` is loaded from *root* only, so the package name is
    removed afterwards to keep a later load from another root honest.
    """
    install_distribution(root)
    monkeypatch.syspath_prepend(str(root))
    importlib.invalidate_caches()
    try:
        return Catalog.discover()
    finally:
        sys.modules.pop("pyxsd_catalog.manifests", None)
        sys.modules.pop("pyxsd_catalog", None)


def test_project_declares_a_dependency_free_catalog_distribution():
    require_catalog_project()
    document = project_table()
    project = document["project"]
    assert project["name"] == "pyxsd-catalog"
    assert project["version"] == "0.1.0"
    assert project["requires-python"] == ">=3.11"
    assert project["dependencies"] == []
    assert project["optional-dependencies"] == {
        "html5lib": ["html5lib>=1.1"],
        "reportlab": ["reportlab>=5,<6"],
        "weasyprint": ["weasyprint>=70,<71"],
        "xrechnung": ["reportlab>=5,<6", "weasyprint>=70,<71"],
    }
    assert project["license"] == "BSD-3-Clause"
    assert project["license-files"] == ["LICENSE"]
    assert project["readme"] == "README.md"
    assert project["entry-points"]["pyxsd.catalog"] == {"official": "pyxsd_catalog.manifests"}
    assert project["entry-points"]["pyxsd.providers"] == {
        "html5lib": "pyxsd_catalog.adapters.html5lib:provider",
        "pandoc": "pyxsd_catalog.adapters.pandoc:provider",
        "xhtml-resources": "pyxsd_catalog.adapters.xhtml:provider",
        "weasyprint": "pyxsd_catalog.adapters.weasyprint:provider",
        "xrechnung-reportlab": "pyxsd_catalog.adapters.xrechnung_reportlab:provider",
    }
    assert document["build-system"] == {
        "requires": ["hatchling"],
        "build-backend": "hatchling.build",
    }
    assert document["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/pyxsd_catalog"
    ]
    assert CORE.is_file()
    assert (PROJECT / "README.md").is_file()
    assert (PROJECT / "LICENSE").is_file()


def test_shipped_core_manifest_is_an_empty_contract():
    require_catalog_project()
    manifest = ManifestReader.read(CORE.read_bytes(), source_id=MANIFEST_SOURCE)
    assert manifest.namespace == "pyxsd.official"
    assert manifest.manifest_revision == "2026-12-06"
    assert manifest.records == {}
    assert manifest.aliases == {}
    assert manifest.required_extensions == ()
    assert manifest.extension_data == {}


def test_shipped_core_manifest_rejects_unknown_keys_and_other_versions():
    require_catalog_project()
    with pytest.raises(CatalogDefinitionError) as caught:
        ManifestReader.read(
            CORE.read_bytes() + b'unexpected = "value"\n', source_id=MANIFEST_SOURCE
        )
    assert caught.value.pointer == "/unexpected"
    with pytest.raises(CatalogCompatibilityError) as caught:
        ManifestReader.read(
            CORE.read_bytes().replace(b"catalog_version = 1", b"catalog_version = 3", 1),
            source_id=MANIFEST_SOURCE,
        )
    assert str(caught.value).endswith("at /catalog_version")


def test_source_tree_discovery_reads_the_official_manifests(monkeypatch):
    require_catalog_project()
    point = entry_point("official", "pyxsd_catalog.manifests", dist=("pyxsd-catalog", "0.1.0"))
    monkeypatch.syspath_prepend(str(PROJECT / "src"))
    before = set(sys.modules)
    try:
        catalog = Catalog.discover(entry_points=lambda: [point])
        added = set(sys.modules) - before
    finally:
        sys.modules.pop("pyxsd_catalog.manifests", None)
        sys.modules.pop("pyxsd_catalog", None)
    manifest_names = (
        "bpmn.toml",
        "citygml.toml",
        "core.toml",
        "formats.toml",
        "formulas.toml",
        "html5lib.toml",
        "musicxml.toml",
        "opendrive.toml",
        "pandoc-xml.toml",
        "pandoc.toml",
        "profiles.toml",
        "providers.toml",
        "transforms.toml",
        "ubl.toml",
        "xhtml-publication.toml",
        "xrechnung.toml",
    )
    assert catalog.sources == tuple(
        f"installed:pyxsd-catalog:official:{name}" for name in manifest_names
    )
    assert "catalog:pyxsd.official/formula/xrechnung-invoice-pdf@1" in {
        str(record_id) for record_id in catalog.records
    }
    assert "catalog:pyxsd.official/format/html@1" in {
        str(record_id) for record_id in catalog.records
    }
    assert "catalog:pyxsd.official/provider/html5lib@adapter-1" in {
        str(record_id) for record_id in catalog.records
    }
    assert "catalog:pyxsd.official/requirement/html5lib-python@1" in {
        str(record_id) for record_id in catalog.records
    }
    assert {
        "catalog:pyxsd.official/format/pandoc-ast@1",
        "catalog:pyxsd.official/format/pandoc-ast@2",
        "catalog:pyxsd.official/format/docx@1",
        "catalog:pyxsd.official/formula/xhtml-docx@1",
        "catalog:pyxsd.official/implementation/xhtml-docx-pandoc@1",
        "catalog:pyxsd.official/provider/pandoc@adapter-1",
        "catalog:pyxsd.official/requirement/pandoc@1",
        "catalog:pyxsd.official/requirement/pandoc-xml@1",
        "catalog:pyxsd.official/resource/pandoc-xml-rnc@3.8",
        "catalog:pyxsd.official/resource/pandoc-xml-validation-rnc@1",
        "catalog:pyxsd.official/transform/pandoc-ast-to-docx@1",
        "catalog:pyxsd.official/transform/xhtml-to-pandoc-ast@1",
    } <= {str(record_id) for record_id in catalog.records}
    assert catalog.aliases == {}
    assert [name for name in added if name.startswith("pyxsd.providers")] == []


def test_synthetic_installation_is_enumerated_by_importlib_metadata(monkeypatch, tmp_path):
    catalog = discover_in_process(monkeypatch, tmp_path)
    assert catalog.sources == (SOURCE_ID,)
    assert catalog.records == {}


def test_clean_first_import_loads_no_engine_or_provider_modules(tmp_path):
    install_distribution(tmp_path)
    environment = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(REPO_ROOT / "src"), str(tmp_path)]),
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
    assert payload["sources"] == [SOURCE_ID]
    for prefix, modules in payload["forbidden"].items():
        assert modules == [], prefix


def test_built_archives_carry_the_manifest_and_metadata(tmp_path):
    require_catalog_project()
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available to build the distribution")
    version = project_table()["project"]["version"]
    out = tmp_path / "dist"
    subprocess.run(
        [uv, "build", "catalog", "--offline", "--out-dir", str(out)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=600,
    )
    wheels = sorted(out.glob(f"pyxsd_catalog-{version}-*.whl"))
    sdists = sorted(out.glob(f"pyxsd_catalog-{version}.tar.gz"))
    assert len(wheels) == 1, sorted(out.iterdir())
    assert len(sdists) == 1, sorted(out.iterdir())

    with zipfile.ZipFile(wheels[0]) as wheel:
        names = wheel.namelist()
        info = f"pyxsd_catalog-{version}.dist-info"
        for member in (
            "pyxsd_catalog/__init__.py",
            "pyxsd_catalog/adapters/__init__.py",
            "pyxsd_catalog/adapters/html5lib.py",
            "pyxsd_catalog/adapters/pandoc.py",
            "pyxsd_catalog/adapters/xhtml.py",
            "pyxsd_catalog/adapters/weasyprint.py",
            "pyxsd_catalog/adapters/xrechnung_reportlab.py",
            "pyxsd_catalog/manifests/__init__.py",
            "pyxsd_catalog/manifests/bpmn.toml",
            "pyxsd_catalog/manifests/citygml.toml",
            "pyxsd_catalog/manifests/core.toml",
            "pyxsd_catalog/manifests/formats.toml",
            "pyxsd_catalog/manifests/formulas.toml",
            "pyxsd_catalog/manifests/html5lib.toml",
            "pyxsd_catalog/manifests/musicxml.toml",
            "pyxsd_catalog/manifests/opendrive.toml",
            "pyxsd_catalog/manifests/pandoc-xml.toml",
            "pyxsd_catalog/manifests/pandoc.toml",
            "pyxsd_catalog/manifests/profiles.toml",
            "pyxsd_catalog/manifests/providers.toml",
            "pyxsd_catalog/manifests/transforms.toml",
            "pyxsd_catalog/manifests/ubl.toml",
            "pyxsd_catalog/manifests/xhtml-publication.toml",
            "pyxsd_catalog/manifests/xrechnung.toml",
            "pyxsd_catalog/manifests/resources/citygml/catalog.xml",
            "pyxsd_catalog/manifests/resources/musicxml/catalog.xml",
            "pyxsd_catalog/manifests/resources/pandoc/pandoc-xml.rnc",
            "pyxsd_catalog/manifests/resources/pandoc/pandoc-xml-validation.rnc",
            "pyxsd_catalog/manifests/resources/ubl/catalog.xml",
            "pyxsd_catalog/manifests/resources/xrechnung/invoice-xhtml.xsl",
            "pyxsd_catalog/manifests/resources/xrechnung/invoice.css",
            f"{info}/entry_points.txt",
            f"{info}/METADATA",
            f"{info}/WHEEL",
            f"{info}/licenses/LICENSE",
        ):
            assert member in names
        assert wheel.read("pyxsd_catalog/manifests/core.toml") == CORE.read_bytes()
        for name in ("pandoc-xml.rnc", "pandoc-xml-validation.rnc"):
            member = f"pyxsd_catalog/manifests/resources/pandoc/{name}"
            assert wheel.read(member) == (PROJECT / "src" / member).read_bytes()
        assert (
            wheel.read("pyxsd_catalog/manifests/resources/xrechnung/invoice.css")
            == (
                PROJECT / "src/pyxsd_catalog/manifests/resources/xrechnung/invoice.css"
            ).read_bytes()
        )
        assert wheel.read(f"{info}/licenses/LICENSE") == (PROJECT / "LICENSE").read_bytes()
        entry_points = configparser.ConfigParser()
        entry_points.read_string(wheel.read(f"{info}/entry_points.txt").decode("utf-8"))
        assert entry_points["pyxsd.catalog"]["official"] == "pyxsd_catalog.manifests"
        assert dict(entry_points["pyxsd.providers"]) == {
            "html5lib": "pyxsd_catalog.adapters.html5lib:provider",
            "pandoc": "pyxsd_catalog.adapters.pandoc:provider",
            "xhtml-resources": "pyxsd_catalog.adapters.xhtml:provider",
            "weasyprint": "pyxsd_catalog.adapters.weasyprint:provider",
            "xrechnung-reportlab": "pyxsd_catalog.adapters.xrechnung_reportlab:provider",
        }
        metadata = message_from_string(wheel.read(f"{info}/METADATA").decode("utf-8"))
        assert metadata["Name"] == "pyxsd-catalog"
        assert metadata["Version"] == version
        assert metadata["Requires-Python"] == ">=3.11"
        assert metadata["License-Expression"] == "BSD-3-Clause"
        assert metadata.get_all("License-File") == ["LICENSE"]
        assert metadata.get_all("Requires-Dist") == [
            "html5lib>=1.1; extra == 'html5lib'",
            "reportlab<6,>=5; extra == 'reportlab'",
            "weasyprint<71,>=70; extra == 'weasyprint'",
            "reportlab<6,>=5; extra == 'xrechnung'",
            "weasyprint<71,>=70; extra == 'xrechnung'",
        ]
        assert metadata.get_all("Provides-Extra") == [
            "html5lib",
            "reportlab",
            "weasyprint",
            "xrechnung",
        ]

    with tarfile.open(sdists[0]) as archive:
        names = [member.name.removeprefix("./") for member in archive.getmembers()]
        roots = {name.split("/", 1)[0] for name in names}
        assert roots == {f"pyxsd_catalog-{version}"}
        root = roots.pop()
        for member in (
            "pyproject.toml",
            "README.md",
            "LICENSE",
            "src/pyxsd_catalog/__init__.py",
            "src/pyxsd_catalog/adapters/__init__.py",
            "src/pyxsd_catalog/adapters/html5lib.py",
            "src/pyxsd_catalog/adapters/pandoc.py",
            "src/pyxsd_catalog/adapters/xhtml.py",
            "src/pyxsd_catalog/adapters/weasyprint.py",
            "src/pyxsd_catalog/adapters/xrechnung_reportlab.py",
            "src/pyxsd_catalog/manifests/__init__.py",
            "src/pyxsd_catalog/manifests/bpmn.toml",
            "src/pyxsd_catalog/manifests/citygml.toml",
            "src/pyxsd_catalog/manifests/core.toml",
            "src/pyxsd_catalog/manifests/formats.toml",
            "src/pyxsd_catalog/manifests/formulas.toml",
            "src/pyxsd_catalog/manifests/html5lib.toml",
            "src/pyxsd_catalog/manifests/musicxml.toml",
            "src/pyxsd_catalog/manifests/opendrive.toml",
            "src/pyxsd_catalog/manifests/pandoc-xml.toml",
            "src/pyxsd_catalog/manifests/pandoc.toml",
            "src/pyxsd_catalog/manifests/profiles.toml",
            "src/pyxsd_catalog/manifests/providers.toml",
            "src/pyxsd_catalog/manifests/transforms.toml",
            "src/pyxsd_catalog/manifests/ubl.toml",
            "src/pyxsd_catalog/manifests/xhtml-publication.toml",
            "src/pyxsd_catalog/manifests/xrechnung.toml",
            "src/pyxsd_catalog/manifests/resources/citygml/catalog.xml",
            "src/pyxsd_catalog/manifests/resources/musicxml/catalog.xml",
            "src/pyxsd_catalog/manifests/resources/pandoc/pandoc-xml.rnc",
            "src/pyxsd_catalog/manifests/resources/pandoc/pandoc-xml-validation.rnc",
            "src/pyxsd_catalog/manifests/resources/ubl/catalog.xml",
            "src/pyxsd_catalog/manifests/resources/xrechnung/invoice-xhtml.xsl",
            "src/pyxsd_catalog/manifests/resources/xrechnung/invoice.css",
        ):
            assert f"{root}/{member}" in names
        manifest = archive.extractfile(f"{root}/src/pyxsd_catalog/manifests/core.toml")
        license_file = archive.extractfile(f"{root}/LICENSE")
        assert manifest is not None and license_file is not None
        assert manifest.read() == CORE.read_bytes()
        assert license_file.read() == (PROJECT / "LICENSE").read_bytes()
