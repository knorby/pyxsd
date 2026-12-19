"""Official XRechnung catalog records, package resources, formulas, and locks."""

from __future__ import annotations

import importlib
import json
import sys
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

import pytest
from tests.catalog.test_sources import entry_point

from pyxsd.catalog import (
    Catalog,
    CatalogLock,
    FormatRecord,
    FormulaRecord,
    ImplementationRecord,
    ManifestReader,
    ProfileRecord,
    ProviderRecord,
    RequirementRecord,
    ResolvedResource,
    ResourceCache,
    ResourceRecord,
    SchemaRecord,
    TransformRecord,
    VerifiedResourceStore,
    resolve_formula,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROJECT = REPO_ROOT / "catalog"
pytestmark = pytest.mark.skipif(
    not (PROJECT / "pyproject.toml").is_file(),
    reason="catalog/ is not present in this checkout",
)
SRC = PROJECT / "src"
MANIFESTS = SRC / "pyxsd_catalog" / "manifests"
CORE = MANIFESTS / "core.toml"
NAMESPACE = "pyxsd.official"
MANIFEST_FILES = (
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
CSS_ACCENT = "#b00020"
ADAPTER_MODULES = (
    "pyxsd_catalog.adapters",
    "pyxsd_catalog.adapters.html5lib",
    "pyxsd_catalog.adapters.pandoc",
    "pyxsd_catalog.adapters.xhtml",
    "pyxsd_catalog.adapters.weasyprint",
    "pyxsd_catalog.adapters.xrechnung_reportlab",
    "html5lib",
    "reportlab",
    "weasyprint",
)


def cid(kind, name, revision="1"):
    return f"catalog:{NAMESPACE}/{kind}/{name}@{revision}"


def ref_id(ref):
    return str(ref.to_id())


UPSTREAM_RESOURCES: dict[str, dict[str, str | None]] = {
    cid("resource", "ubl-invoice-2.3-xsd", "2021-06-15"): {
        "revision": "2021-06-15",
        "description": "OASIS UBL 2.3 Invoice schema closure.",
        "url": "https://docs.oasis-open.org/ubl/os-UBL-2.3/UBL-2.3.zip",
        "sha256": "623bef8310db4d979ff28000a96bcc56dbcdda4f6206cf094c0aa79b75817970",
        "archive_entry": "xsd/maindoc/UBL-Invoice-2.3.xsd",
        "entry_sha256": "17be67538966292a3e8e7bd6404c9017b38919184cb7d4c8dc12f0937358e1a4",
        "media_type": "application/zip",
        "license": (
            "OASIS copyright notice; unmodified redistribution permitted with the notice retained"
        ),
        "role": "UBL 2.3 Invoice schema closure",
    },
    cid("resource", "en16931-ubl-validation", "validation-1.3.16"): {
        "revision": "validation-1.3.16",
        "description": "EN 16931 UBL Schematron validation rules.",
        "url": (
            "https://github.com/ConnectingEurope/eInvoicing-EN16931/releases/"
            "download/validation-1.3.16/en16931-ubl-1.3.16.zip"
        ),
        "sha256": "bafada015efbc5248bf5e05ad2191e1d9833ef96e9dd5f4bce420a747342da85",
        "archive_entry": "schematron/EN16931-UBL-validation.sch",
        "entry_sha256": "210bcd857ff342841e341b6e27ab9b0bb806e2a2ae4235451d57bc8ab541f75a",
        "media_type": "application/zip",
        "license": "Apache-2.0",
        "role": "EN 16931 UBL Schematron rules",
    },
    cid("resource", "xrechnung-ubl-validation", "2.6.0"): {
        "revision": "2.6.0",
        "description": "XRechnung UBL validation artefacts.",
        "url": (
            "https://projekte.kosit.org/api/v4/projects/356/packages/maven/"
            "de/xeinkauf/xrechnung-3.0.2-schematron/2.6.0/"
            "xrechnung-3.0.2-schematron-2.6.0.zip"
        ),
        "sha256": "ca5e07afd04e72cd283d581590ffff3a15f4aac9d2f40c993345d78e67ea22b4",
        "archive_entry": "schematron/ubl/XRechnung-UBL-validation.sch",
        "entry_sha256": None,
        "media_type": "application/zip",
        "license": "Apache-2.0",
        "role": "XRechnung UBL Schematron rules",
    },
    cid("resource", "kosit-xrechnung-sample", "v2026-08-31"): {
        "revision": "v2026-08-31",
        "description": "KoSIT XRechnung test suite sample invoice.",
        "url": (
            "https://github.com/itplr-kosit/xrechnung-testsuite/archive/refs/tags/v2026-08-31.zip"
        ),
        "sha256": "f31ba403a93223c2862af695cf0150f0a229bfc5ab0aa41736cf972f9944b69b",
        "archive_entry": (
            "xrechnung-testsuite-2026-08-31/src/test/business-cases/standard/01.01a-INVOICE_ubl.xml"
        ),
        "entry_sha256": "74fb09c609d5fba15a8c543060998d3b92858f56a81fb5b0ed244d6794e498d1",
        "media_type": "application/zip",
        "license": "Apache-2.0",
        "role": "XRechnung test invoice",
    },
}

PACKAGE_RESOURCES: dict[str, dict[str, str | None]] = {
    cid("resource", "ubl-invoice-xhtml-xsl"): {
        "description": "Authored UBL invoice to XHTML stylesheet.",
        "path": "resources/xrechnung/invoice-xhtml.xsl",
        "media_type": "application/xslt+xml",
        "license": "Apache-2.0",
        "role": "XHTML presentation stylesheet",
    },
    cid("resource", "xrechnung-invoice-css"): {
        "description": "Authored XRechnung invoice stylesheet.",
        "path": "resources/xrechnung/invoice.css",
        "media_type": "text/css",
        "license": "Apache-2.0",
        "role": "Invoice print stylesheet",
    },
    cid("resource", "ubl-oasis-catalog"): {
        "description": (
            "OASIS catalog mapping the standard UBL Invoice schema URL to the pinned resource."
        ),
        "path": "resources/ubl/catalog.xml",
        "media_type": "application/xml",
        "license": "Apache-2.0",
        "role": "OASIS XML catalog",
    },
}

BPMN_SCHEMA_COMMIT = "ee4826e5e76c2348a1510ef46a2f4ccd3b080e48"
BPMN_JS_COMMIT = "e7b7435ed60f662b3d80caaefe5dccba5d3a4c75"
BPMN_EXAMPLES_COMMIT = "e6a99f5c6741599476859c65c6c05a17e2186ae5"
BPMN_RESOURCE_IDS = (
    cid("resource", "bpmn-2.0-bpmn20-xsd", BPMN_SCHEMA_COMMIT),
    cid("resource", "bpmn-2.0-bpmndi-xsd", BPMN_SCHEMA_COMMIT),
    cid("resource", "bpmn-2.0-dc-xsd", BPMN_SCHEMA_COMMIT),
    cid("resource", "bpmn-2.0-di-xsd", BPMN_SCHEMA_COMMIT),
    cid("resource", "bpmn-2.0-semantic-xsd", BPMN_SCHEMA_COMMIT),
    cid("resource", "bpmn-js-nested-subprocesses-bpmn", BPMN_JS_COMMIT),
    cid("resource", "bpmn-js-sequence-flows-bpmn", BPMN_JS_COMMIT),
    cid("resource", "bpmn-js-simple-bpmn", BPMN_JS_COMMIT),
    cid("resource", "bpmn-js-examples-starter-bpmn", BPMN_EXAMPLES_COMMIT),
)
CITYGML_ARCHIVE_REVISION = "2012-03-09"
CITYGML_GML_REVISION = "2026-11-03"
CITYGML_ARCHIVE_NAMES = (
    "citygml-2.0-citygmlbase-xsd",
    "citygml-2.0-appearance-xsd",
    "citygml-2.0-bridge-xsd",
    "citygml-2.0-building-xsd",
    "citygml-2.0-cityfurniture-xsd",
    "citygml-2.0-cityobjectgroup-xsd",
    "citygml-2.0-noise-ade-xsd",
    "citygml-2.0-robotics-stdop-xsd",
    "citygml-2.0-robotics-unr-xsd",
    "citygml-2.0-generics-xsd",
    "citygml-2.0-landuse-xsd",
    "citygml-2.0-profile-base-xsd",
    "citygml-2.0-relief-xsd",
    "citygml-2.0-texturedsurface-xsd",
    "citygml-2.0-transportation-xsd",
    "citygml-2.0-tunnel-xsd",
    "citygml-2.0-vegetation-xsd",
    "citygml-2.0-waterbody-xsd",
    "citygml-2.0-xal-xsd",
    "citygml-2.0-building-lod0-gml",
    "citygml-2.0-building-lod1-gml",
    "citygml-2.0-building-lod1-local-crs-gml",
    "citygml-2.0-building-lod2-gml",
    "citygml-2.0-building-lod3-gml",
    "citygml-2.0-building-lod4-gml",
    "citygml-2.0-building-garage-lod2-gml",
)
CITYGML_GML_NAMES = (
    "citygml-w3c-xlink-xsd",
    "citygml-w3c-xml-2001-xsd",
    "citygml-w3c-xml-2009-01-xsd",
    "citygml-oasis-xal-xsd",
    "citygml-gml-basictypes-xsd",
    "citygml-gml-coordinateoperations-xsd",
    "citygml-gml-coordinatereferencesystems-xsd",
    "citygml-gml-coordinatesystems-xsd",
    "citygml-gml-coverage-xsd",
    "citygml-gml-dataquality-xsd",
    "citygml-gml-datums-xsd",
    "citygml-gml-defaultstyle-xsd",
    "citygml-gml-dictionary-xsd",
    "citygml-gml-direction-xsd",
    "citygml-gml-dynamicfeature-xsd",
    "citygml-gml-feature-xsd",
    "citygml-gml-geometryaggregates-xsd",
    "citygml-gml-geometrybasic0d1d-xsd",
    "citygml-gml-geometrybasic2d-xsd",
    "citygml-gml-geometrycomplexes-xsd",
    "citygml-gml-geometryprimitives-xsd",
    "citygml-gml-gml-xsd",
    "citygml-gml-gmlbase-xsd",
    "citygml-gml-grids-xsd",
    "citygml-gml-measures-xsd",
    "citygml-gml-observation-xsd",
    "citygml-gml-referencesystems-xsd",
    "citygml-gml-temporal-xsd",
    "citygml-gml-temporalreferencesystems-xsd",
    "citygml-gml-temporaltopology-xsd",
    "citygml-gml-topology-xsd",
    "citygml-gml-units-xsd",
    "citygml-gml-valueobjects-xsd",
    "citygml-gml-smil20-language-xsd",
    "citygml-gml-smil20-xsd",
)
CITYGML_RESOURCE_IDS = {
    *(cid("resource", name, CITYGML_ARCHIVE_REVISION) for name in CITYGML_ARCHIVE_NAMES),
    *(cid("resource", name, CITYGML_GML_REVISION) for name in CITYGML_GML_NAMES),
    cid("resource", "citygml-oasis-catalog"),
}
OPENDRIVE_SCHEMA_COMMIT = "8baf0a5ccd8d7867427d66c874d713af1d8e3491"
OPENDRIVE_CARLA_COMMIT = "5929b67cc414b611b701ad251fe1e6d30f465bba"
OPENDRIVE_ESMINI_COMMIT = "d1d4423bf1104473840f59855a3b12bd6618a170"
OPENDRIVE_RESOURCE_IDS = (
    cid("resource", "opendrive-1.4h-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-1.5m-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-1.7-core-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-1.7-junction-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-1.7-lane-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-1.7-object-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-1.7-railroad-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-1.7-road-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-1.7-signal-xsd", OPENDRIVE_SCHEMA_COMMIT),
    cid("resource", "opendrive-carla-town01-xodr", OPENDRIVE_CARLA_COMMIT),
    cid("resource", "opendrive-carla-town02-xodr", OPENDRIVE_CARLA_COMMIT),
    cid("resource", "opendrive-esmini-curves-elevation-xodr", OPENDRIVE_ESMINI_COMMIT),
    cid("resource", "opendrive-esmini-fabriksgatan-xodr", OPENDRIVE_ESMINI_COMMIT),
    cid("resource", "opendrive-esmini-soderleden-xodr", OPENDRIVE_ESMINI_COMMIT),
)
EXPECTED_RECORDS = {
    *UPSTREAM_RESOURCES,
    *PACKAGE_RESOURCES,
    cid("resource", "pandoc-xml-rnc", "3.8"),
    cid("resource", "pandoc-xml-validation-rnc"),
    *BPMN_RESOURCE_IDS,
    *CITYGML_RESOURCE_IDS,
    *OPENDRIVE_RESOURCE_IDS,
    cid("resource", "musicxml-4.0-xsd", "4.0"),
    cid("resource", "musicxml-4.0-container-xsd", "4.0"),
    cid("resource", "musicxml-4.0-xml-xsd", "4.0"),
    cid("resource", "musicxml-4.0-xlink-xsd", "4.0"),
    cid("resource", "musicxml-oasis-catalog"),
    cid("format", "ubl-invoice"),
    cid("format", "bpmn"),
    cid("format", "citygml"),
    cid("format", "opendrive"),
    cid("format", "xhtml"),
    cid("format", "xhtml-package"),
    cid("format", "xhtml-package", "2"),
    cid("format", "html"),
    cid("format", "musicxml"),
    cid("format", "mxl"),
    cid("format", "pandoc-ast"),
    cid("format", "pandoc-ast", "2"),
    cid("format", "docx"),
    cid("format", "pdf"),
    cid("schema", "ubl-invoice-2.3"),
    cid("schema", "bpmn-2.0"),
    cid("schema", "citygml-2.0"),
    cid("schema", "opendrive-1.4"),
    cid("schema", "opendrive-1.5"),
    cid("schema", "opendrive-1.7"),
    cid("schema", "en16931-ubl-1.3.16"),
    cid("schema", "xrechnung-ubl-3.0.2"),
    cid("schema", "musicxml-4.0"),
    cid("schema", "musicxml-container-4.0"),
    cid("profile", "xrechnung-invoice"),
    cid("provider", "xslt", "builtin-1"),
    cid("provider", "html5lib", "adapter-1"),
    cid("provider", "pandoc", "adapter-1"),
    cid("provider", "xhtml-resources", "formula-1"),
    cid("provider", "weasyprint", "adapter-1"),
    cid("provider", "xrechnung-reportlab", "adapter-1"),
    cid("transform", "xrechnung-reportlab-pdf"),
    cid("transform", "ubl-invoice-xhtml"),
    cid("transform", "xhtml-resources"),
    cid("transform", "xhtml-resources", "2"),
    cid("transform", "xhtml-pdf"),
    cid("transform", "xhtml-pdf", "2"),
    cid("transform", "xhtml-to-pandoc-ast"),
    cid("transform", "pandoc-ast-to-docx"),
    cid("requirement", "ubl-invoice-xsd"),
    cid("requirement", "en16931-validation"),
    cid("requirement", "xrechnung-validation"),
    cid("requirement", "html5lib-python"),
    cid("requirement", "pandoc"),
    cid("requirement", "pandoc-xml"),
    cid("requirement", "reportlab-python"),
    cid("requirement", "weasyprint-python"),
    cid("requirement", "reportlab-runner"),
    cid("requirement", "weasyprint-runner"),
    cid("requirement", "weasyprint-cli"),
    cid("formula", "xhtml-pdf"),
    cid("formula", "xhtml-docx"),
    cid("formula", "xrechnung-invoice-pdf"),
    cid("implementation", "xhtml-pdf-weasyprint", "adapter-1"),
    cid("implementation", "xhtml-docx-pandoc"),
    cid("implementation", "xrechnung-reportlab"),
    cid("implementation", "xrechnung-xhtml-weasyprint"),
    cid("implementation", "xrechnung-xhtml-weasyprint", "2"),
}

XRECHNUNG_FORMULA = cid("formula", "xrechnung-invoice-pdf")
XHTML_PDF_FORMULA = cid("formula", "xhtml-pdf")
DIRECT_IMPLEMENTATION = cid("implementation", "xrechnung-reportlab")
CHAINED_IMPLEMENTATION = cid("implementation", "xrechnung-xhtml-weasyprint")
CHAINED_IMPLEMENTATION_V2 = cid("implementation", "xrechnung-xhtml-weasyprint", "2")
NESTED_IMPLEMENTATION = cid("implementation", "xhtml-pdf-weasyprint", "adapter-1")
PACKAGE_RESOURCE_IDS = tuple(PACKAGE_RESOURCES)
UPSTREAM_RESOURCE_IDS = tuple(UPSTREAM_RESOURCES)


@pytest.fixture
def official_catalog(monkeypatch) -> Iterator[Catalog]:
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


def test_official_manifests_parse_and_carry_every_expected_record(official_catalog):
    catalog = official_catalog
    assert catalog.sources == tuple(
        f"installed:pyxsd-catalog:official:{name}" for name in MANIFEST_FILES
    )
    assert {str(record_id) for record_id in catalog.records} == EXPECTED_RECORDS
    for name in MANIFEST_FILES:
        manifest = ManifestReader.read(
            (MANIFESTS / name).read_bytes(), source_id=f"official:{name}"
        )
        assert manifest.namespace == NAMESPACE
        if name == "core.toml":
            assert manifest.manifest_revision == "2026-12-06"
            assert manifest.records == {}
        else:
            assert manifest.manifest_revision == "2026-12-13"
            assert manifest.records != {}
    for identity, expected in UPSTREAM_RESOURCES.items():
        record = get(catalog, identity)
        assert isinstance(record, ResourceRecord)
        assert record.revision == expected["revision"]
        assert record.description == expected["description"]
        assert record.url == expected["url"]
        assert record.path is None
        assert record.sha256 == expected["sha256"]
        assert record.archive_entry == expected["archive_entry"]
        assert record.entry_sha256 == expected["entry_sha256"]
        assert record.media_type == expected["media_type"]
        assert record.license == expected["license"]
        assert record.role == expected["role"]
        assert record.byte_size is None
    for identity, expected in PACKAGE_RESOURCES.items():
        record = get(catalog, identity)
        assert isinstance(record, ResourceRecord)
        assert record.revision == "1"
        assert record.description == expected["description"]
        assert record.url is None
        assert record.path == expected["path"]
        assert record.media_type == expected["media_type"]
        assert record.license == expected["license"]
        assert record.role == expected["role"]
        assert record.archive_entry is None
        assert record.entry_sha256 is None
        data = (MANIFESTS / str(expected["path"])).read_bytes()
        assert record.sha256 == sha256(data).hexdigest()
        assert record.byte_size == len(data)


def test_formats_schemas_profile_providers_transforms_and_requirements(official_catalog):
    catalog = official_catalog
    ubl_format = get(catalog, cid("format", "ubl-invoice"))
    assert isinstance(ubl_format, FormatRecord)
    assert ubl_format.revision == "1"
    assert ubl_format.representation == "xdm-document"
    assert ubl_format.media_type == "application/xml"
    assert ubl_format.root_namespaces == ("urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",)
    assert ubl_format.root_local_names == ("Invoice",)
    xhtml_format = get(catalog, cid("format", "xhtml"))
    assert isinstance(xhtml_format, FormatRecord)
    assert xhtml_format.representation == "xdm-document"
    assert xhtml_format.media_type == "application/xhtml+xml"
    assert xhtml_format.root_namespaces == ("http://www.w3.org/1999/xhtml",)
    assert xhtml_format.root_local_names == ("html",)
    package_format = get(catalog, cid("format", "xhtml-package"))
    assert isinstance(package_format, FormatRecord)
    assert package_format.representation == "resource-package"
    assert package_format.media_type == "application/vnd.pyxsd.xhtml-package"
    assert package_format.package_members == ("invoice.xhtml", "styles/invoice.css")
    package_format_v2 = get(catalog, cid("format", "xhtml-package", "2"))
    assert isinstance(package_format_v2, FormatRecord)
    assert package_format_v2.revision == "2"
    assert package_format_v2.representation == "resource-package"
    assert package_format_v2.media_type == "application/vnd.pyxsd.xhtml-package"
    assert package_format_v2.package_members == ()
    html_format = get(catalog, cid("format", "html"))
    assert isinstance(html_format, FormatRecord)
    assert html_format.revision == "1"
    assert html_format.representation == "xdm-document"
    assert html_format.media_type == "text/html"
    assert html_format.extensions == ("html", "htm")
    assert html_format.root_namespaces == ()
    assert html_format.root_local_names == ()
    pdf_format = get(catalog, cid("format", "pdf"))
    assert isinstance(pdf_format, FormatRecord)
    assert pdf_format.representation == "binary"
    assert pdf_format.media_type == "application/pdf"
    assert pdf_format.extensions == ("pdf",)

    ubl_schema = get(catalog, cid("schema", "ubl-invoice-2.3"))
    assert isinstance(ubl_schema, SchemaRecord)
    assert ubl_schema.language == "xsd"
    assert ref_id(ubl_schema.resource) == cid("resource", "ubl-invoice-2.3-xsd", "2021-06-15")
    assert ubl_schema.namespaces == ("urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",)
    en_schema = get(catalog, cid("schema", "en16931-ubl-1.3.16"))
    assert isinstance(en_schema, SchemaRecord)
    assert en_schema.language == "schematron"
    assert ref_id(en_schema.resource) == cid(
        "resource", "en16931-ubl-validation", "validation-1.3.16"
    )
    xr_schema = get(catalog, cid("schema", "xrechnung-ubl-3.0.2"))
    assert isinstance(xr_schema, SchemaRecord)
    assert xr_schema.language == "schematron"
    assert ref_id(xr_schema.resource) == cid("resource", "xrechnung-ubl-validation", "2.6.0")

    profile = get(catalog, cid("profile", "xrechnung-invoice"))
    assert isinstance(profile, ProfileRecord)
    assert profile.revision == "1"
    assert ref_id(profile.source_format) == cid("format", "ubl-invoice")
    assert [action.values["schema"] for action in profile.actions[:3]] == [
        "schema/ubl-invoice-2.3@1",
        "schema/en16931-ubl-1.3.16@1",
        "schema/xrechnung-ubl-3.0.2@1",
    ]
    bind = profile.actions[3]
    assert bind.values["from"] == "ubl-xsd"
    assert bind.values["name"] == "ubl"
    assert profile.bindings == ("ubl",)

    providers = {
        "xslt": ("builtin-1", "pyxsd", "pyxsd.pipeline.xslt:XsltProvider", ["transform.xslt"]),
        "html5lib": (
            "adapter-1",
            "pyxsd-catalog",
            "html5lib",
            ["parse.html5.xdm"],
        ),
        "pandoc": ("adapter-1", "pyxsd-catalog", "pandoc", ["transform.pandoc"]),
        "xhtml-resources": (
            "formula-1",
            "pyxsd-catalog",
            "xhtml-resources",
            ["compose.xhtml.resources"],
        ),
        "weasyprint": (
            "adapter-1",
            "pyxsd-catalog",
            "weasyprint",
            ["render.xhtml.pdf"],
        ),
        "xrechnung-reportlab": (
            "adapter-1",
            "pyxsd-catalog",
            "xrechnung-reportlab",
            ["render.xrechnung.pdf"],
        ),
    }
    for name, (revision, distribution, entry_point_name, capabilities) in providers.items():
        provider = get(catalog, cid("provider", name, revision))
        assert isinstance(provider, ProviderRecord)
        assert provider.revision == revision
        assert provider.kind == "python"
        assert provider.distribution == distribution
        assert provider.entry_point == entry_point_name
        assert list(provider.capabilities) == capabilities

    transforms = {
        ("xrechnung-reportlab-pdf", "1"): (
            cid("format", "ubl-invoice"),
            cid("format", "pdf"),
            cid("provider", "xrechnung-reportlab", "adapter-1"),
            "render.xrechnung.pdf",
            ("ubl",),
            {},
        ),
        ("ubl-invoice-xhtml", "1"): (
            cid("format", "ubl-invoice"),
            cid("format", "xhtml"),
            cid("provider", "xslt", "builtin-1"),
            "transform.xslt",
            (),
            {"stylesheet": "resource/ubl-invoice-xhtml-xsl@1"},
        ),
        ("xhtml-resources", "1"): (
            cid("format", "xhtml"),
            cid("format", "xhtml-package"),
            cid("provider", "xhtml-resources", "formula-1"),
            "compose.xhtml.resources",
            (),
            {"stylesheet": "resource/xrechnung-invoice-css@1"},
        ),
        ("xhtml-resources", "2"): (
            cid("format", "xhtml"),
            cid("format", "xhtml-package", "2"),
            cid("provider", "xhtml-resources", "formula-1"),
            "compose.xhtml.resources",
            (),
            {
                "document_uri": "invoice.xhtml",
                "stylesheet": "resource/xrechnung-invoice-css@1",
                "stylesheet_uri": "styles/invoice.css",
            },
        ),
        ("xhtml-pdf", "1"): (
            cid("format", "xhtml-package"),
            cid("format", "pdf"),
            cid("provider", "weasyprint", "adapter-1"),
            "render.xhtml.pdf",
            (),
            {},
        ),
        ("xhtml-pdf", "2"): (
            cid("format", "xhtml-package", "2"),
            cid("format", "pdf"),
            cid("provider", "weasyprint", "adapter-1"),
            "render.xhtml.pdf",
            (),
            {},
        ),
    }
    for (name, revision), (
        source,
        target,
        provider_id,
        capability,
        bindings,
        settings,
    ) in transforms.items():
        transform = get(catalog, cid("transform", name, revision))
        assert isinstance(transform, TransformRecord)
        assert transform.revision == revision
        assert ref_id(transform.input) == source
        assert ref_id(transform.output) == target
        assert ref_id(transform.provider) == provider_id
        assert transform.capability == capability
        assert transform.required_bindings == bindings
        assert dict(transform.settings) == settings

    requirements = {
        "ubl-invoice-xsd": (
            "data",
            "resource",
            {"resource": "resource/ubl-invoice-2.3-xsd@2021-06-15"},
        ),
        "en16931-validation": (
            "data",
            "resource",
            {"resource": "resource/en16931-ubl-validation@validation-1.3.16"},
        ),
        "xrechnung-validation": (
            "data",
            "resource",
            {"resource": "resource/xrechnung-ubl-validation@2.6.0"},
        ),
        "html5lib-python": (
            "python",
            "extra",
            {"distribution": "pyxsd-catalog", "extra": "html5lib"},
        ),
        "pandoc": ("non-python", "executable", {"executable": "pandoc", "version": ">=3"}),
        "pandoc-xml": ("non-python", "executable", {"executable": "pandoc", "version": ">=3.8"}),
        "reportlab-python": (
            "python",
            "extra",
            {"distribution": "pyxsd-catalog", "extra": "reportlab"},
        ),
        "weasyprint-python": (
            "python",
            "extra",
            {"distribution": "pyxsd-catalog", "extra": "weasyprint"},
        ),
        "reportlab-runner": (
            "python",
            "runner",
            {
                "distribution": "pyxsd-catalog",
                "extra": "reportlab",
                "module": "pyxsd_catalog.runners.reportlab",
                "protocol": "1",
            },
        ),
        "weasyprint-runner": (
            "python",
            "runner",
            {
                "distribution": "pyxsd-catalog",
                "extra": "weasyprint",
                "module": "pyxsd_catalog.runners.weasyprint",
                "protocol": "1",
            },
        ),
        "weasyprint-cli": (
            "non-python",
            "executable",
            {"executable": "weasyprint", "version": ">=70,<71"},
        ),
    }
    for name, (layer, kind, requires) in requirements.items():
        requirement = get(catalog, cid("requirement", name))
        assert isinstance(requirement, RequirementRecord)
        assert requirement.revision == "1"
        assert (requirement.layer, requirement.kind) == (layer, kind)
        assert dict(requirement.requires) == requires
        assert isinstance(requirement.setup["summary"], str)
        assert requirement.setup["summary"] != ""
    html5lib_requirement = get(catalog, cid("requirement", "html5lib-python"))
    assert isinstance(html5lib_requirement, RequirementRecord)
    assert html5lib_requirement.setup["extra"] == "html5lib"
    assert "pyxsd-catalog[html5lib]" in html5lib_requirement.setup["uvx"]
    pandoc_requirement = get(catalog, cid("requirement", "pandoc"))
    assert isinstance(pandoc_requirement, RequirementRecord)
    assert pandoc_requirement.setup["package"] == "pandoc"
    assert dict(pandoc_requirement.setup["channels"]) == {
        "homebrew": "brew install pandoc",
        "apt": "apt-get install pandoc",
        "manual": "https://pandoc.org/installing.html",
    }
    pandoc_ast = get(catalog, cid("format", "pandoc-ast"))
    assert isinstance(pandoc_ast, FormatRecord)
    assert pandoc_ast.media_type == "application/vnd.pandoc.ast+json"
    assert pandoc_ast.representation == "xdm-map"


def test_xrechnung_profile_declares_invoice_valid_gate(official_catalog):
    profile = get(official_catalog, cid("profile", "xrechnung-invoice"))
    assert isinstance(profile, ProfileRecord)
    assert [(action.id, action.kind) for action in profile.actions] == [
        ("ubl-xsd", "validate"),
        ("en16931", "validate"),
        ("xrechnung-rules", "validate"),
        ("ubl", "bind"),
        ("invoice-valid", "gate"),
    ]
    assert profile.actions[-1].values["require"] == ("ubl-xsd", "en16931", "xrechnung-rules")


def test_both_formulas_resolve_with_direct_chained_and_nested_implementations(official_catalog):
    catalog = official_catalog
    resolved = resolve_formula(catalog, XRECHNUNG_FORMULA)
    formula = resolved.formula
    assert isinstance(formula, FormulaRecord)
    assert formula.description == "Render a validated XRechnung invoice to PDF."
    assert ref_id(formula.input) == cid("format", "ubl-invoice")
    assert ref_id(formula.output) == cid("format", "pdf")
    assert resolved.profile is get(catalog, cid("profile", "xrechnung-invoice"))
    assert ref_id(formula.profile) == cid("profile", "xrechnung-invoice")
    assert formula.required_bindings == ("ubl",)
    assert formula.guarantees == ("valid-invoice", "preserves-lexical-values")
    assert [ref_id(item) for item in formula.requirements] == [
        cid("requirement", "ubl-invoice-xsd"),
        cid("requirement", "en16931-validation"),
        cid("requirement", "xrechnung-validation"),
    ]
    assert {name: str(record.id) for name, record in resolved.resources.items()} == {
        "invoice-css": cid("resource", "xrechnung-invoice-css"),
        "invoice-xhtml-xsl": cid("resource", "ubl-invoice-xhtml-xsl"),
        "ubl-catalog": cid("resource", "ubl-oasis-catalog"),
    }
    assert [str(item.id) for item in resolved.implementations] == [
        DIRECT_IMPLEMENTATION,
        CHAINED_IMPLEMENTATION,
        CHAINED_IMPLEMENTATION_V2,
    ]
    assert list(resolved.requirements) == [
        cid("requirement", "en16931-validation"),
        cid("requirement", "reportlab-python"),
        cid("requirement", "reportlab-runner"),
        cid("requirement", "ubl-invoice-xsd"),
        cid("requirement", "weasyprint-cli"),
        cid("requirement", "weasyprint-python"),
        cid("requirement", "weasyprint-runner"),
        cid("requirement", "xrechnung-validation"),
    ]
    direct, chained, chained_v2 = resolved.implementations
    assert isinstance(direct, ImplementationRecord)
    assert isinstance(chained, ImplementationRecord)
    assert [ref_id(step) for step in direct.steps] == [cid("transform", "xrechnung-reportlab-pdf")]
    assert direct.guarantees == ("valid-invoice", "preserves-lexical-values")
    assert [
        (mode.transport, [ref_id(item) for item in mode.requirements]) for mode in direct.modes
    ] == [
        ("in-process", [cid("requirement", "reportlab-python")]),
        ("runner", [cid("requirement", "reportlab-runner")]),
    ]
    assert [ref_id(step) for step in chained.steps] == [
        cid("transform", "ubl-invoice-xhtml"),
        cid("transform", "xhtml-resources"),
        NESTED_IMPLEMENTATION,
    ]
    assert chained.guarantees == ("valid-invoice", "preserves-lexical-values")
    assert chained.modes == ()
    assert ref_id(chained_v2.formula) == XRECHNUNG_FORMULA
    assert chained_v2.guarantees == ("valid-invoice", "preserves-lexical-values")
    assert [ref_id(step) for step in chained_v2.steps] == [
        cid("transform", "ubl-invoice-xhtml"),
        cid("transform", "xhtml-resources", "2"),
        cid("transform", "xhtml-pdf", "2"),
    ]
    assert [
        (mode.transport, [ref_id(item) for item in mode.requirements]) for mode in chained_v2.modes
    ] == [
        ("in-process", [cid("requirement", "weasyprint-python")]),
        ("cli", [cid("requirement", "weasyprint-cli")]),
        ("runner", [cid("requirement", "weasyprint-runner")]),
    ]

    nested = get(catalog, NESTED_IMPLEMENTATION)
    assert isinstance(nested, ImplementationRecord)
    assert nested.revision == "adapter-1"
    assert ref_id(nested.formula) == XHTML_PDF_FORMULA
    assert [ref_id(step) for step in nested.steps] == [cid("transform", "xhtml-pdf")]
    assert nested.guarantees == ("preserves-resources",)
    assert [
        (mode.transport, [ref_id(item) for item in mode.requirements]) for mode in nested.modes
    ] == [
        ("in-process", [cid("requirement", "weasyprint-python")]),
        ("cli", [cid("requirement", "weasyprint-cli")]),
        ("runner", [cid("requirement", "weasyprint-runner")]),
    ]

    renderer = resolve_formula(catalog, XHTML_PDF_FORMULA)
    assert renderer.profile is None
    assert dict(renderer.resources) == {}
    assert list(renderer.requirements) == [
        cid("requirement", "weasyprint-cli"),
        cid("requirement", "weasyprint-python"),
        cid("requirement", "weasyprint-runner"),
    ]
    assert [str(item.id) for item in renderer.implementations] == [NESTED_IMPLEMENTATION]
    assert renderer.formula.guarantees == ("preserves-resources",)
    assert ref_id(renderer.formula.input) == cid("format", "xhtml-package")
    assert ref_id(renderer.formula.output) == cid("format", "pdf")


def lock_document(catalog, formula, implementation=None):
    lock = CatalogLock.create(catalog, formula, implementation=implementation)
    return lock, json.loads(lock.to_json())


def test_catalog_lock_covers_both_formulas_and_every_implementation(official_catalog):
    catalog = official_catalog
    selections = (
        (XRECHNUNG_FORMULA, None),
        (XRECHNUNG_FORMULA, DIRECT_IMPLEMENTATION),
        (XRECHNUNG_FORMULA, CHAINED_IMPLEMENTATION),
        (XRECHNUNG_FORMULA, CHAINED_IMPLEMENTATION_V2),
        (XHTML_PDF_FORMULA, None),
        (XHTML_PDF_FORMULA, NESTED_IMPLEMENTATION),
    )
    for formula, implementation in selections:
        lock, document = lock_document(catalog, formula, implementation)
        assert document["lock_version"] == 2
        assert document["formula"] == formula
        assert document["implementation"] == implementation
        assert document["manifests"]
        assert lock.verify(catalog) == ()
    for implementation in (
        None,
        DIRECT_IMPLEMENTATION,
        CHAINED_IMPLEMENTATION,
        CHAINED_IMPLEMENTATION_V2,
    ):
        _, document = lock_document(catalog, XRECHNUNG_FORMULA, implementation)
        assert set(document["resources"]) >= set(PACKAGE_RESOURCE_IDS)
        assert set(document["resources"]) >= {
            cid("resource", "ubl-invoice-2.3-xsd", "2021-06-15"),
            cid("resource", "en16931-ubl-validation", "validation-1.3.16"),
            cid("resource", "xrechnung-ubl-validation", "2.6.0"),
        }
        assert cid("profile", "xrechnung-invoice") in document["records"]
    _, direct = lock_document(catalog, XRECHNUNG_FORMULA, DIRECT_IMPLEMENTATION)
    assert direct["steps"] == {DIRECT_IMPLEMENTATION: [cid("transform", "xrechnung-reportlab-pdf")]}
    _, chained = lock_document(catalog, XRECHNUNG_FORMULA, CHAINED_IMPLEMENTATION)
    assert chained["steps"] == {
        CHAINED_IMPLEMENTATION: [
            cid("transform", "ubl-invoice-xhtml"),
            cid("transform", "xhtml-resources"),
            NESTED_IMPLEMENTATION,
        ],
        NESTED_IMPLEMENTATION: [cid("transform", "xhtml-pdf")],
    }
    assert cid("format", "xhtml-package") in chained["records"]
    assert cid("format", "xhtml-package", "2") not in chained["records"]
    assert cid("implementation", "xrechnung-xhtml-weasyprint", "2") not in chained["records"]
    assert NESTED_IMPLEMENTATION in chained["records"]
    _, chained_v2 = lock_document(catalog, XRECHNUNG_FORMULA, CHAINED_IMPLEMENTATION_V2)
    assert chained_v2["steps"] == {
        CHAINED_IMPLEMENTATION_V2: [
            cid("transform", "ubl-invoice-xhtml"),
            cid("transform", "xhtml-resources", "2"),
            cid("transform", "xhtml-pdf", "2"),
        ],
    }
    assert cid("format", "xhtml-package", "2") in chained_v2["records"]
    assert cid("format", "xhtml-package") not in chained_v2["records"]
    assert cid("transform", "xhtml-resources", "2") in chained_v2["records"]
    assert cid("transform", "xhtml-pdf", "2") in chained_v2["records"]
    assert cid("transform", "xhtml-resources") not in chained_v2["records"]
    assert cid("implementation", "xrechnung-xhtml-weasyprint") not in chained_v2["records"]
    assert NESTED_IMPLEMENTATION not in chained_v2["records"]
    _, renderer = lock_document(catalog, XHTML_PDF_FORMULA, NESTED_IMPLEMENTATION)
    assert renderer["steps"] == {NESTED_IMPLEMENTATION: [cid("transform", "xhtml-pdf")]}
    assert renderer["resources"] == {}
    assert cid("provider", "weasyprint", "adapter-1") in renderer["records"]
    assert cid("requirement", "weasyprint-python") in renderer["records"]


def test_package_resources_read_through_the_verified_store(official_catalog, tmp_path):
    catalog = official_catalog
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    views = {}
    for identity in PACKAGE_RESOURCE_IDS:
        record = get(catalog, identity)
        assert isinstance(record, ResourceRecord)
        view = store.read_local(record, provenance=record.provenance)
        assert isinstance(view, ResolvedResource)
        data = view.read_bytes()
        assert data == (MANIFESTS / str(PACKAGE_RESOURCES[identity]["path"])).read_bytes()
        assert view.digest == record.sha256
        assert view.source_digest == record.sha256
        assert sha256(data).hexdigest() == record.sha256
        assert record.byte_size == len(data)
        assert view.source == f"package:pyxsd_catalog.manifests:{record.path}"
        views[identity] = data

    catalog_root = ET.fromstring(views[cid("resource", "ubl-oasis-catalog")])
    assert catalog_root.tag == "{urn:oasis:names:tc:entity:xmlns:xml:catalog}catalog"
    assert catalog_root.attrib["prefer"] == "public"
    target = "catalog:pyxsd.official/resource/ubl-invoice-2.3-xsd@2021-06-15"
    mappings = set()
    for child in catalog_root:
        local_name = child.tag.rsplit("}", 1)[-1]
        name = child.attrib["name"] if local_name == "uri" else child.attrib["systemId"]
        mappings.add((local_name, name, child.attrib["uri"]))
    http_url = "http://docs.oasis-open.org/ubl/os-UBL-2.3/xsd/maindoc/UBL-Invoice-2.3.xsd"
    https_url = "https://docs.oasis-open.org/ubl/os-UBL-2.3/xsd/maindoc/UBL-Invoice-2.3.xsd"
    assert mappings == {
        ("uri", http_url, target),
        ("uri", https_url, target),
        ("system", http_url, target),
        ("system", https_url, target),
    }

    xsl_data = views[cid("resource", "ubl-invoice-xhtml-xsl")]
    stylesheet = ET.fromstring(xsl_data)
    assert stylesheet.tag == "{http://www.w3.org/1999/XSL/Transform}stylesheet"
    assert stylesheet.attrib["version"] == "1.0"
    links = list(stylesheet.iter("{http://www.w3.org/1999/xhtml}link"))
    assert [(link.attrib["rel"], link.attrib["href"]) for link in links] == [
        ("stylesheet", "styles/invoice.css")
    ]
    xsl_text = xsl_data.decode("utf-8")
    for token in (
        "PayableAmount",
        "LineExtensionAmount",
        "TaxExclusiveAmount",
        "TaxInclusiveAmount",
        "InvoicedQuantity",
        "@unitCode",
        "InvoiceLine",
        "AllowanceCharge",
        "TaxSubtotal",
        "PartyTaxScheme",
    ):
        assert token in xsl_text
    assert "format-number" not in xsl_text
    assert "336.90" not in xsl_text

    css = views[cid("resource", "xrechnung-invoice-css")].decode("utf-8")
    for token in ("@page", "size: A4", "margin: 20mm", "@bottom-center", "counter(page)"):
        assert token in css
    assert "h1" in css
    assert CSS_ACCENT in css
    assert "@import" not in css
    assert "url(" not in css


def test_resolution_and_locking_import_no_adapter_module(official_catalog):
    catalog = official_catalog
    before = set(sys.modules)
    resolve_formula(catalog, XRECHNUNG_FORMULA)
    resolve_formula(catalog, XHTML_PDF_FORMULA)
    CatalogLock.create(catalog, XRECHNUNG_FORMULA, implementation=CHAINED_IMPLEMENTATION)
    CatalogLock.create(catalog, XHTML_PDF_FORMULA, implementation=NESTED_IMPLEMENTATION)
    added = set(sys.modules) - before
    for name in ADAPTER_MODULES:
        assert name not in added


def test_core_manifest_stays_the_empty_v1_contract_and_new_manifests_are_v2():
    with CORE.open("rb") as stream:
        core = tomllib.load(stream)
    assert core == {
        "catalog_version": 1,
        "namespace": NAMESPACE,
        "manifest_revision": "2026-12-06",
    }
    manifest = ManifestReader.read(CORE.read_bytes(), source_id="catalog:pyxsd.official")
    assert manifest.namespace == NAMESPACE
    assert manifest.manifest_revision == "2026-12-06"
    assert manifest.records == {}
    assert manifest.aliases == {}
    assert manifest.required_extensions == ()
    assert manifest.extension_data == {}
    for name in MANIFEST_FILES:
        if name == "core.toml":
            continue
        with (MANIFESTS / name).open("rb") as stream:
            document = tomllib.load(stream)
        assert document["catalog_version"] == 2
        assert document["namespace"] == NAMESPACE
        assert document["manifest_revision"] == "2026-12-13"
