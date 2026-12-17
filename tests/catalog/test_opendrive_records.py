"""Official OpenDRIVE catalog records and schema/format contracts."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from tests.catalog.test_sources import entry_point

from pyxsd.catalog import (
    Catalog,
    FormatRecord,
    ManifestReader,
    ResourceRecord,
    SchemaRecord,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROJECT = REPO_ROOT / "catalog"
pytestmark = pytest.mark.skipif(
    not (PROJECT / "pyproject.toml").is_file(),
    reason="catalog/ is not present in this checkout",
)
SRC = PROJECT / "src"
MANIFESTS = SRC / "pyxsd_catalog" / "manifests"
NAMESPACE = "pyxsd.official"
SCHEMA_COMMIT = "8baf0a5ccd8d7867427d66c874d713af1d8e3491"
SCHEMA_BASE = (
    f"https://raw.githubusercontent.com/asam-ev/qc-opendrive/{SCHEMA_COMMIT}/qc_opendrive/schema/"
)
SCHEMA_LICENSE = "MPL-2.0 (mirror); schemas Copyright ASAM e.V."
SCHEMA_ROLE = "ASAM OpenDRIVE XSDs from ASAM's own repository: 1.4H, 1.5M, and the 1.7.0 module set"
SCHEMA_REVISION = f"asam-ev/qc-opendrive @ {SCHEMA_COMMIT}"
CARLA_COMMIT = "5929b67cc414b611b701ad251fe1e6d30f465bba"
CARLA_BASE = (
    "https://raw.githubusercontent.com/carla-simulator/opendrive-test-files/"
    f"{CARLA_COMMIT}/OpenDrive/"
)
ESMINI_COMMIT = "d1d4423bf1104473840f59855a3b12bd6618a170"
ESMINI_BASE = f"https://raw.githubusercontent.com/esmini/esmini/{ESMINI_COMMIT}/resources/xodr/"
DATA_LICENSE = "MIT (CARLA files); MPL-2.0 (esmini files)"
DATA_ROLE = (
    "Real road networks: CARLA Town01/Town02 (v1.4, dense junctions) and esmini "
    "feature demos (spirals, paramPoly3, elevation)"
)
CARLA_REVISION = f"carla-simulator/opendrive-test-files @ {CARLA_COMMIT}"
ESMINI_REVISION = f"esmini/esmini @ {ESMINI_COMMIT}"
SCHEMA_RESOURCES = {
    "opendrive-1.4h-xsd": (
        f"{SCHEMA_BASE}1.4/OpenDRIVE_1.4H.xsd",
        "4faba810eee3a31baa5b226f26ea57f35fcb5046159567a84a621c410f6626e2",
        "OpenDRIVE_1.4H.xsd",
    ),
    "opendrive-1.5m-xsd": (
        f"{SCHEMA_BASE}1.5/OpenDRIVE_1.5M.xsd",
        "c72d012accbd0c6a2462af15c21cc395238a46bad248425c3c384b5223b22f71",
        "OpenDRIVE_1.5M.xsd",
    ),
    "opendrive-1.7-core-xsd": (
        f"{SCHEMA_BASE}1.7.0/opendrive_17_core.xsd",
        "cbcd9400f222435ca6cf62f9a57d5ef72dff7b54313b697dc47d4d54da047aa6",
        "opendrive_17_core.xsd",
    ),
    "opendrive-1.7-junction-xsd": (
        f"{SCHEMA_BASE}1.7.0/opendrive_17_junction.xsd",
        "0368e5b29f1c6ad4bcfc7f36477b64a63dadfc3e2f45daa88e7498fb6c35e7e6",
        "opendrive_17_junction.xsd",
    ),
    "opendrive-1.7-lane-xsd": (
        f"{SCHEMA_BASE}1.7.0/opendrive_17_lane.xsd",
        "58eb512802282d5f1b9ad5c23f16382867ca426ccedea9c45382ba26a1c40de2",
        "opendrive_17_lane.xsd",
    ),
    "opendrive-1.7-object-xsd": (
        f"{SCHEMA_BASE}1.7.0/opendrive_17_object.xsd",
        "e0a73391a5184450a98f1784d1a10a7db1d8eda09ad88e707ea6abc90c611a7a",
        "opendrive_17_object.xsd",
    ),
    "opendrive-1.7-railroad-xsd": (
        f"{SCHEMA_BASE}1.7.0/opendrive_17_railroad.xsd",
        "90752714e6958cba306dff2b94dc0cc9551733ced1a6b2041b8a55f0645bfb56",
        "opendrive_17_railroad.xsd",
    ),
    "opendrive-1.7-road-xsd": (
        f"{SCHEMA_BASE}1.7.0/opendrive_17_road.xsd",
        "f988a164ec5549eb8c152e7a6c0503c862af3fdb83e9ae388cf8e1e21f774df6",
        "opendrive_17_road.xsd",
    ),
    "opendrive-1.7-signal-xsd": (
        f"{SCHEMA_BASE}1.7.0/opendrive_17_signal.xsd",
        "33d06647acd07369a4ba8cd8bab25dc88c7af746f590a7938372ead901182345",
        "opendrive_17_signal.xsd",
    ),
}
DATA_RESOURCES = {
    "opendrive-carla-town01-xodr": (
        f"{CARLA_BASE}Town01.xodr",
        "15794f0dff5911837e6059ed628618ad666b3526748b698c0be25cdef7b27f70",
        CARLA_COMMIT,
        CARLA_REVISION,
        "Town01.xodr",
    ),
    "opendrive-carla-town02-xodr": (
        f"{CARLA_BASE}Town02.xodr",
        "a6f47c763e09cdf34e759540eef8ef9399e2d899d8eaa33054a5203bceb5494b",
        CARLA_COMMIT,
        CARLA_REVISION,
        "Town02.xodr",
    ),
    "opendrive-esmini-curves-elevation-xodr": (
        f"{ESMINI_BASE}curves_elevation.xodr",
        "f1c6ea2c39dc979b87bcae2bec36d6c5dddde7ccfe04f1205d7e670c4af6ab9e",
        ESMINI_COMMIT,
        ESMINI_REVISION,
        "curves_elevation.xodr",
    ),
    "opendrive-esmini-fabriksgatan-xodr": (
        f"{ESMINI_BASE}fabriksgatan.xodr",
        "dbb33d400c90845092275d7e4b4ffef336cc2599215e64b66b1b579756129a67",
        ESMINI_COMMIT,
        ESMINI_REVISION,
        "fabriksgatan.xodr",
    ),
    "opendrive-esmini-soderleden-xodr": (
        f"{ESMINI_BASE}soderleden.xodr",
        "1ddfb98678f31521ceb2d9015fc5e35e78f30d636e8932752a0be8cc07fbc05e",
        ESMINI_COMMIT,
        ESMINI_REVISION,
        "soderleden.xodr",
    ),
}


def cid(kind: str, name: str, revision: str = "1") -> str:
    return f"catalog:{NAMESPACE}/{kind}/{name}@{revision}"


@pytest.fixture
def official_catalog(monkeypatch):
    point = entry_point("official", "pyxsd_catalog.manifests", dist=("pyxsd-catalog", "0.1.0"))
    monkeypatch.syspath_prepend(str(SRC))
    importlib.invalidate_caches()
    sys.modules.pop("pyxsd_catalog.manifests", None)
    sys.modules.pop("pyxsd_catalog", None)
    try:
        yield Catalog.discover(entry_points=lambda: [point])
    finally:
        sys.modules.pop("pyxsd_catalog.manifests", None)
        sys.modules.pop("pyxsd_catalog", None)


def get(catalog, identity):
    return catalog.get(identity)


def test_opendrive_manifest_publishes_verified_schema_and_sample_resources(official_catalog):
    catalog = official_catalog
    assert "installed:pyxsd-catalog:official:opendrive.toml" in catalog.sources
    for name, (url, digest, filename) in SCHEMA_RESOURCES.items():
        record = get(catalog, cid("resource", name, SCHEMA_COMMIT))
        assert isinstance(record, ResourceRecord)
        assert record.revision == SCHEMA_COMMIT
        assert filename in record.description
        assert record.description.endswith(f"({SCHEMA_REVISION}).")
        assert record.url == url
        assert record.path is None
        assert record.sha256 == digest
        assert record.archive_entry is None
        assert record.entry_sha256 is None
        assert record.media_type == "application/xml"
        assert record.license == SCHEMA_LICENSE
        assert record.role == SCHEMA_ROLE
        assert record.byte_size is None
    for name, (url, digest, revision, revision_label, filename) in DATA_RESOURCES.items():
        record = get(catalog, cid("resource", name, revision))
        assert isinstance(record, ResourceRecord)
        assert record.revision == revision
        assert filename in record.description
        assert record.description.endswith(f"({revision_label}).")
        assert record.url == url
        assert record.path is None
        assert record.sha256 == digest
        assert record.archive_entry is None
        assert record.entry_sha256 is None
        assert record.media_type == "application/xml"
        assert record.license == DATA_LICENSE
        assert record.role == DATA_ROLE
        assert record.byte_size is None

    assert (MANIFESTS / "opendrive.toml").is_file()
    manifest = ManifestReader.read(
        (MANIFESTS / "opendrive.toml").read_bytes(), source_id="official:opendrive.toml"
    )
    assert manifest.namespace == NAMESPACE
    assert manifest.manifest_revision == "2026-12-13"
    assert manifest.extension_data == {}
    assert manifest.aliases == {}


def test_opendrive_resources_pin_only_current_schema_versions_and_samples(official_catalog):
    catalog = official_catalog
    resource_names = {
        str(record.id).split("/resource/", 1)[1].split("@", 1)[0]
        for record in catalog.records.values()
        if isinstance(record, ResourceRecord) and "/resource/opendrive-" in str(record.id)
    }
    assert resource_names == set(SCHEMA_RESOURCES) | set(DATA_RESOURCES)
    assert not any("1.6" in name or "1.8" in name or "1.9" in name for name in resource_names)


def test_opendrive_schema_and_format_records_preserve_contracts(official_catalog):
    catalog = official_catalog
    schema_resources = {
        "opendrive-1.4": "opendrive-1.4h-xsd",
        "opendrive-1.5": "opendrive-1.5m-xsd",
        "opendrive-1.7": "opendrive-1.7-core-xsd",
    }
    for name, resource_name in schema_resources.items():
        schema = get(catalog, cid("schema", name))
        assert isinstance(schema, SchemaRecord)
        assert schema.language == "xsd"
        assert str(schema.resource.to_id()) == cid("resource", resource_name, SCHEMA_COMMIT)
        assert schema.namespaces == ()
        assert [str(item.to_id()) for item in schema.suggested_for] == [cid("format", "opendrive")]

    opendrive = get(catalog, cid("format", "opendrive"))
    assert isinstance(opendrive, FormatRecord)
    assert opendrive.representation == "xdm-document"
    assert opendrive.media_type == "application/xml"
    assert opendrive.extensions == ("xodr",)
    assert opendrive.root_namespaces == ()
    assert opendrive.root_local_names == ("OpenDRIVE",)
    assert [str(item.to_id()) for item in opendrive.suggested_schemas] == [
        cid("schema", "opendrive-1.4"),
        cid("schema", "opendrive-1.5"),
        cid("schema", "opendrive-1.7"),
    ]
