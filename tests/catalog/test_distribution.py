"""Core discovers installed manifest distributions without importing engines."""

import csv
import importlib
import importlib.metadata
import json
import os
import subprocess
import sys
import zipfile
from email.parser import BytesParser
from itertools import permutations
from pathlib import Path

import pytest

from pyxsd import ExtensionPolicy, Extensions
from pyxsd.catalog import (
    Catalog,
    CatalogConflict,
    CatalogDefinitionError,
    ExtensionGrant,
    FileCatalogSource,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ID = "installed:example-catalog:local:example.installed/records"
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
BASE_MANIFEST = """\
catalog_version = 1
manifest_id = "base/schema"
namespace = "pyxsd-catalog"
manifest_revision = "1"

[resources.example]
revision = "1"
url = "https://example.invalid/example.xsd"
sha256 = "0000000000000000000000000000000000000000000000000000000000000000"
media_type = "application/xml"

[schemas.example]
revision = "1"
language = "xsd"
resource = "resource/example@1"

[providers.example]
revision = "1"
kind = "python"
distribution = "base-catalog"
entry_point = "base_catalog:provider"
capabilities = ["render"]

[extensions."pyxsd.bindings.v1"]
collections = [
  { name = "example", revision = "1", target = "schema/example@1", binding = "xsd", supplier = "base-catalog", implementation_revision = "0.1.0", inventory = { members = [{ declaration = "example.Provider.ping", kind = "method", name = "ping", registration = 0 }], operations = [{ declaration = "example.Provider.ping", documentation = "Return ping.", name = "ping", registration = 0, result = { kind = "str" } }], selectors = [{ arguments = ["Example"], kind = "for_type" }] } }
]
"""
EXTERNAL_MANIFEST = """\
catalog_version = 1
manifest_id = "acme/records"
namespace = "acme"
manifest_revision = "1"

[formats.acme]
revision = "1"
representation = "xdm-document"
suggested_schemas = ["catalog:pyxsd-catalog/schema/example@1"]
"""
LOCAL_OVERRIDE = """\
catalog_version = 1
manifest_id = "local/override"
namespace = "pyxsd-catalog"
manifest_revision = "1"

[schemas.example]
revision = "1"
language = "xsd"
description = "local replacement"
resource = "resource/example@1"
"""
LOCAL_WRONG_LANGUAGE = LOCAL_OVERRIDE.replace('language = "xsd"', 'language = "rng"')

BASE_SCHEMA_ID = "catalog:pyxsd-catalog/schema/example@1"
PROVIDER_ID = "catalog:pyxsd-catalog/provider/example@1"
ACME_FORMAT_ID = "catalog:acme/format/acme@1"
EXTENSION_KEY = "pyxsd-catalog:example@1"
BASE_SOURCE_ID = "installed:base-catalog:pyxsd-catalog:base/schema"
ACME_SOURCE_ID = "installed:acme-catalog:acme:acme/records"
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


@pytest.mark.skipif("PYXSD_DIST_DIR" not in os.environ, reason="requires fresh built archives")
def test_core_wheel_discovers_builtin_provider_offline(tmp_path):
    (wheel,) = Path(os.environ["PYXSD_DIST_DIR"]).glob("pyxsd-*.whl")
    manifest = "pyxsd/manifests/providers.toml"
    with zipfile.ZipFile(wheel) as archive:
        (metadata,) = (name for name in archive.namelist() if name.endswith("/METADATA"))
        assert BytesParser().parsebytes(archive.read(metadata))["Version"] == "1.6.0"
        record = archive.read(metadata.removesuffix("METADATA") + "RECORD").decode()
        assert manifest in {row[0] for row in csv.reader(record.splitlines())}
        assert manifest in archive.namelist()
    environment = tmp_path / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(environment)], check=True)
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        ["uv", "pip", "install", "--offline", "--python", str(python), str(wheel.resolve())],
        check=True,
    )
    script = """\
import importlib.metadata
import importlib.util
import sys

def deny_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise AssertionError(event)

sys.addaudithook(deny_network)
from pyxsd.catalog import Catalog

assert importlib.metadata.version("pyxsd") == "1.6.0"
assert importlib.util.find_spec("pyxsd_catalog") is None
(provider,) = Catalog.discover().records.values()
assert str(provider.id) == "catalog:pyxsd/provider/xslt@1"
assert provider.distribution == provider.provenance.distribution == "pyxsd"
assert provider.provenance.entry_point == "pyxsd"
assert provider.entry_point == "pyxsd.pipeline.xslt:XsltProvider"
assert "pyxsd.pipeline.xslt" not in sys.modules
assert "pyxsd.xslt" not in sys.modules
assert "pyxsd_catalog" not in sys.modules
"""
    subprocess.run([str(python), "-I", "-c", script], check=True, cwd=tmp_path)


def install_distribution(
    root,
    *,
    distribution="example-catalog",
    version="0.1.0",
    package="example_catalog",
    entry_point_name="local",
    manifest=MANIFEST,
    files=None,
):
    """Write the on-disk layout of one installed catalog distribution.

    The layout is written literally so tests need neither a build nor a
    sibling project: a ``.dist-info`` directory with ``METADATA`` and
    ``entry_points.txt`` beside the importable package and its ``manifests``
    subpackage.
    """
    package_dir = root / package
    manifests = package_dir / "manifests"
    manifests.mkdir(parents=True, exist_ok=True)
    (package_dir / "__init__.py").write_text(
        '"""Synthetic catalog contributor."""\n', encoding="utf-8"
    )
    (manifests / "__init__.py").write_text('"""Synthetic catalog manifests."""\n', encoding="utf-8")
    (manifests / "records.toml").write_text(manifest, encoding="utf-8")
    for relative, content in (files or {}).items():
        target = manifests / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    info = root / f"{package}-{version}.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {distribution}\nVersion: {version}\n"
        "Requires-Python: >=3.11\n",
        encoding="utf-8",
    )
    (info / "entry_points.txt").write_text(
        f"[pyxsd.catalog]\n{entry_point_name} = {package}.manifests\n", encoding="utf-8"
    )
    return package_dir


def drop_packages(*packages):
    for name in list(sys.modules):
        if any(name == package or name.startswith(package + ".") for package in packages):
            sys.modules.pop(name, None)


def catalog_points(*distributions):
    return [
        point
        for point in importlib.metadata.entry_points(group="pyxsd.catalog")
        if point.dist is not None and point.dist.name in distributions
    ]


def discover_in_process(monkeypatch, root):
    """Discover a synthetic installation from *root* and drop its modules.

    ``example_catalog`` is loaded from *root* only, so the package name is
    removed afterwards to keep a later load from another root honest.
    """
    install_distribution(root)
    monkeypatch.syspath_prepend(str(root))
    importlib.invalidate_caches()
    try:
        return Catalog.discover(entry_points=lambda: catalog_points("example-catalog"))
    finally:
        drop_packages("example_catalog")


def discover_base_and_external(monkeypatch, root, *, sources=(), grants=()):
    if not (root / "base_catalog").exists():
        install_distribution(
            root,
            distribution="base-catalog",
            package="base_catalog",
            entry_point_name="pyxsd-catalog",
            manifest=BASE_MANIFEST,
        )
    if not (root / "acme_catalog").exists():
        install_distribution(
            root,
            distribution="acme-catalog",
            package="acme_catalog",
            entry_point_name="acme",
            manifest=EXTERNAL_MANIFEST,
        )
    if str(root) not in sys.path:
        monkeypatch.syspath_prepend(str(root))
    importlib.invalidate_caches()
    return Catalog.discover(
        list(sources),
        entry_points=lambda: catalog_points("base-catalog", "acme-catalog"),
        extension_grants=grants,
    )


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


def test_external_distribution_composes_records_by_canonical_id(monkeypatch, tmp_path):
    try:
        catalog = discover_base_and_external(monkeypatch, tmp_path)
    finally:
        drop_packages("base_catalog", "acme_catalog")
    assert catalog.sources == (ACME_SOURCE_ID, BASE_SOURCE_ID)
    base = catalog.get(BASE_SCHEMA_ID)
    assert base.provenance is not None
    assert base.provenance.source_id == BASE_SOURCE_ID
    assert base.provenance.manifest_path == "records.toml"
    external = catalog.get(ACME_FORMAT_ID)
    assert external.provenance is not None
    assert external.provenance.source_id == ACME_SOURCE_ID
    assert [str(ref.to_id()) for ref in external.suggested_schemas] == [BASE_SCHEMA_ID]


def test_duplicate_canonical_id_across_external_distributions_fails_in_any_order(
    monkeypatch, tmp_path
):
    duplicate = """\
catalog_version = 1
manifest_id = "dup/schema"
namespace = "pyxsd-catalog"
manifest_revision = "1"

[schemas.example]
revision = "1"
language = "xsd"
description = "duplicate external"
resource = "resource/example@1"
"""
    install_distribution(
        tmp_path,
        distribution="base-catalog",
        package="base_catalog",
        entry_point_name="pyxsd-catalog",
        manifest=BASE_MANIFEST,
    )
    install_distribution(
        tmp_path,
        distribution="dup-catalog",
        package="dup_catalog",
        entry_point_name="dup",
        manifest=duplicate,
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    points = catalog_points("base-catalog", "dup-catalog")
    messages = []
    try:
        for order in permutations(range(len(points))):
            with pytest.raises(CatalogConflict) as caught:
                Catalog.discover(entry_points=lambda order=order: [points[i] for i in order])
            messages.append(str(caught.value))
    finally:
        drop_packages("base_catalog", "dup_catalog")
    assert messages[0] == messages[1]
    assert BASE_SCHEMA_ID in messages[0]
    assert BASE_SOURCE_ID in messages[0]
    assert "installed:dup-catalog:dup:dup/schema" in messages[0]
    assert messages[0].index("base-catalog") < messages[0].index("dup-catalog")


def test_local_exact_id_override_is_confined_and_rechecks_dependent_contracts(
    monkeypatch, tmp_path
):
    override = tmp_path / "override.toml"
    override.write_text(LOCAL_OVERRIDE, encoding="utf-8")
    wrong = tmp_path / "wrong.toml"
    wrong.write_text(LOCAL_WRONG_LANGUAGE, encoding="utf-8")
    try:
        normal = discover_base_and_external(monkeypatch, tmp_path)
        assert normal.overrides == {}
        assert normal.get(BASE_SCHEMA_ID).description == ""
        assert normal.get(ACME_FORMAT_ID).suggested_schemas[0].to_id().name == "example"

        overridden = discover_base_and_external(
            monkeypatch,
            tmp_path,
            sources=[FileCatalogSource(override, overrides=(BASE_SCHEMA_ID,))],
        )
        assert overridden.overrides == {BASE_SCHEMA_ID: str(override)}
        replacement = overridden.get(BASE_SCHEMA_ID)
        assert replacement.description == "local replacement"
        assert replacement.provenance is not None
        assert replacement.provenance.source_id == str(override)
        assert overridden.get(ACME_FORMAT_ID).suggested_schemas[0].to_id().name == "example"

        with pytest.raises(CatalogDefinitionError, match=r"xsd|binding") as caught:
            discover_base_and_external(
                monkeypatch,
                tmp_path,
                sources=[FileCatalogSource(wrong, overrides=(BASE_SCHEMA_ID,))],
            )
        assert "binding" in str(caught.value) or "language" in str(caught.value)

        unchanged = Catalog.discover(
            entry_points=lambda: catalog_points("base-catalog", "acme-catalog")
        )
        assert unchanged.overrides == {}
        assert unchanged.get(BASE_SCHEMA_ID).description == ""
    finally:
        drop_packages("base_catalog", "acme_catalog")


def test_local_override_does_not_inherit_replaced_supplier_trust(monkeypatch, tmp_path):
    override = tmp_path / "override.toml"
    override.write_text(LOCAL_OVERRIDE, encoding="utf-8")
    calls = []

    def factory():
        calls.append("factory")
        return Extensions()

    try:
        base = discover_base_and_external(monkeypatch, tmp_path)
        approved = ExtensionGrant(base, EXTENSION_KEY, factory=factory)
        policy = ExtensionPolicy(collections=(EXTENSION_KEY,))
        trusted = discover_base_and_external(monkeypatch, tmp_path, grants=(approved,))
        trusted_claim = trusted.extension_selection(BASE_SCHEMA_ID, extension_policy=policy).claims[
            0
        ]
        assert trusted_claim.selected and trusted_claim.authorized and trusted_claim.effective

        replacement = discover_base_and_external(
            monkeypatch,
            tmp_path,
            sources=[FileCatalogSource(override, overrides=(BASE_SCHEMA_ID,))],
            grants=(approved,),
        )
        with pytest.raises(CatalogDefinitionError, match="differs from the grant") as caught:
            replacement.extension_selection(BASE_SCHEMA_ID, extension_policy=policy)
        assert "provenance" in str(caught.value) or "target" in str(caught.value)
        with pytest.raises(CatalogDefinitionError, match="differs from the grant"):
            replacement.extensions_for(BASE_SCHEMA_ID, extension_policy=policy)
        assert calls == []
    finally:
        drop_packages("base_catalog", "acme_catalog")


def test_installed_provider_record_requires_logical_source_identity(monkeypatch, tmp_path):
    from pyxsd.mcp.catalog_guard import is_installed_provider_record

    local = tmp_path / "local-provider.toml"
    local.write_text(
        """\
catalog_version = 1
manifest_id = "local/provider"
namespace = "pyxsd-catalog"
manifest_revision = "1"

[providers.example]
revision = "1"
kind = "python"
distribution = "local"
entry_point = "local:provider"
capabilities = ["render"]
""",
        encoding="utf-8",
    )
    try:
        catalog = discover_base_and_external(monkeypatch, tmp_path)
        installed = catalog.get(PROVIDER_ID)
        assert is_installed_provider_record(installed)
        workspace = Catalog.load([FileCatalogSource(local)])
        assert not is_installed_provider_record(workspace.get(PROVIDER_ID))
    finally:
        drop_packages("base_catalog", "acme_catalog")


def test_installed_provider_record_rejects_forged_source_id():
    from pyxsd.catalog import ManifestProvenance, PackageLocator, ProviderRecord
    from pyxsd.mcp.catalog_guard import is_installed_provider_record

    provenance = ManifestProvenance(
        "installed:forged-catalog:forged:base/schema",
        sha256="a" * 64,
        manifest_revision="1",
        manifest_id="base/schema",
        package=PackageLocator("base_catalog"),
        distribution="base-catalog",
        entry_point="pyxsd-catalog",
        manifest_path="records.toml",
    )
    forged = ProviderRecord(
        "pyxsd-catalog",
        "example",
        "1",
        kind="python",
        distribution="base-catalog",
        entry_point="base_catalog:provider",
        capabilities=("render",),
        provenance=provenance,
    )
    assert not is_installed_provider_record(forged)
