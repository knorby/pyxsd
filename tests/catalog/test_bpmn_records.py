"""Official BPMN catalog records and format/schema contracts."""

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
BPMN_NS = "http://www.omg.org/spec/BPMN/20100524/MODEL"
SCHEMA_COMMIT = "ee4826e5e76c2348a1510ef46a2f4ccd3b080e48"
SCHEMA_BASE = (
    "https://raw.githubusercontent.com/camunda/camunda-bpm-platform/"
    f"{SCHEMA_COMMIT}/model-api/bpmn-model/src/main/resources/org/camunda/bpm/model/bpmn/schema/"
)
BPMN_JS_COMMIT = "e7b7435ed60f662b3d80caaefe5dccba5d3a4c75"
BPMN_JS_BASE = (
    f"https://raw.githubusercontent.com/bpmn-io/bpmn-js/{BPMN_JS_COMMIT}/test/fixtures/bpmn/"
)
BPMN_EXAMPLES_COMMIT = "e6a99f5c6741599476859c65c6c05a17e2186ae5"
STARTER_URL = (
    "https://raw.githubusercontent.com/bpmn-io/bpmn-js-examples/"
    f"{BPMN_EXAMPLES_COMMIT}/starter/diagram.bpmn"
)
SCHEMA_LICENSE = "Apache-2.0 (mirror); schemas Copyright (c) Object Management Group"
SCHEMA_ROLE = "OMG BPMN 2.0 XSD set (BPMN20, Semantic, BPMNDI, DC, DI) via the Camunda mirror"
DATA_LICENSE = "MIT"
SCHEMA_REVISION = f"camunda/camunda-bpm-platform @ {SCHEMA_COMMIT}"
BPMN_JS_REVISION = f"bpmn-io/bpmn-js @ {BPMN_JS_COMMIT}"
BPMN_EXAMPLES_REVISION = f"bpmn-io/bpmn-js-examples @ {BPMN_EXAMPLES_COMMIT}"
DATA_ROLE = (
    "Real bpmn.io diagrams carrying BPMNDI layout: the starter diagram (pool, lane, "
    "gateways) and three bpmn-js fixtures"
)
SCHEMA_RESOURCES = {
    "bpmn-2.0-bpmn20-xsd": (
        f"{SCHEMA_BASE}BPMN20.xsd",
        "165ce3c1d9b9bd39ca0e8884cc0fc3ce1940e163d015d9f1c9d910dd3a6a5306",
    ),
    "bpmn-2.0-bpmndi-xsd": (
        f"{SCHEMA_BASE}BPMNDI.xsd",
        "1bfaab6a1e3b4184055100b15d1404e3414601fd47768feb7e932b4cd49fe77f",
    ),
    "bpmn-2.0-dc-xsd": (
        f"{SCHEMA_BASE}DC.xsd",
        "b325cd3c0d03628d5a4e10f78a1e8816b4344a2b35c459b4f5ca1a9c71097590",
    ),
    "bpmn-2.0-di-xsd": (
        f"{SCHEMA_BASE}DI.xsd",
        "62fa0d89138ac5de62152061be07c899a74e7b983c0486dc6803113e1a5f94a2",
    ),
    "bpmn-2.0-semantic-xsd": (
        f"{SCHEMA_BASE}Semantic.xsd",
        "521f69e5a1740a6a9817e213af66546b270e9f00e1a0fb616e7350c8faef83fa",
    ),
}
DATA_RESOURCES = {
    "bpmn-js-nested-subprocesses-bpmn": (
        f"{BPMN_JS_BASE}nested-subprocesses.bpmn",
        "b9227f15acfd06876d9a61488cb2984ba50eb281922ac1ae6b90873fb63c271f",
        BPMN_JS_COMMIT,
    ),
    "bpmn-js-sequence-flows-bpmn": (
        f"{BPMN_JS_BASE}sequence-flows.bpmn",
        "a7ae766a5a95816bed1691a35106f47a698b8eb2fe5698214a1e7c961d12d5c5",
        BPMN_JS_COMMIT,
    ),
    "bpmn-js-simple-bpmn": (
        f"{BPMN_JS_BASE}simple.bpmn",
        "48e0f2877bd5d1e947f424313cf6ad9822fcd852f6bb31ad6d7cda56f7c7546f",
        BPMN_JS_COMMIT,
    ),
    "bpmn-js-examples-starter-bpmn": (
        STARTER_URL,
        "985c2c317af60a00b83d62fd218b63e2949b293d612b32c50937cd1304f1aba2",
        BPMN_EXAMPLES_COMMIT,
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


def test_bpmn_manifest_publishes_verified_schema_and_sample_resources(official_catalog):
    catalog = official_catalog
    assert "installed:pyxsd-catalog:official:bpmn.toml" in catalog.sources
    for name, (url, digest) in SCHEMA_RESOURCES.items():
        record = get(catalog, cid("resource", name, SCHEMA_COMMIT))
        assert isinstance(record, ResourceRecord)
        assert record.revision == SCHEMA_COMMIT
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
    for name, (url, digest, revision) in DATA_RESOURCES.items():
        record = get(catalog, cid("resource", name, revision))
        assert isinstance(record, ResourceRecord)
        assert record.revision == revision
        revision_label = (
            BPMN_EXAMPLES_REVISION if revision == BPMN_EXAMPLES_COMMIT else BPMN_JS_REVISION
        )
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

    assert (MANIFESTS / "bpmn.toml").is_file()
    manifest = ManifestReader.read(
        (MANIFESTS / "bpmn.toml").read_bytes(), source_id="official:bpmn.toml"
    )
    assert manifest.namespace == NAMESPACE
    assert manifest.manifest_revision == "2026-12-13"
    assert manifest.extension_data == {}
    assert manifest.aliases == {}


def test_bpmn_schema_and_format_records_preserve_contracts(official_catalog):
    catalog = official_catalog
    schema = get(catalog, cid("schema", "bpmn-2.0"))
    assert isinstance(schema, SchemaRecord)
    assert schema.language == "xsd"
    assert str(schema.resource.to_id()) == cid("resource", "bpmn-2.0-bpmn20-xsd", SCHEMA_COMMIT)
    assert schema.namespaces == (BPMN_NS,)
    assert [str(item.to_id()) for item in schema.suggested_for] == [cid("format", "bpmn")]

    bpmn = get(catalog, cid("format", "bpmn"))
    assert isinstance(bpmn, FormatRecord)
    assert bpmn.representation == "xdm-document"
    assert bpmn.media_type == "application/xml"
    assert bpmn.extensions == ("bpmn",)
    assert bpmn.root_namespaces == (BPMN_NS,)
    assert bpmn.root_local_names == ("definitions",)
    assert [str(item.to_id()) for item in bpmn.suggested_schemas] == [cid("schema", "bpmn-2.0")]
