"""Offline tests for the example families' source adapters (no network).

Each rendering family selects canonical verified catalog resources through its
family-local ``sources.toml``. These tests pin every selected resource ID,
check that the legacy installer/cache code is gone, and exercise the shared
render helper contract without network access.
"""

from __future__ import annotations

import tomllib
from importlib import import_module
from pathlib import Path

import pytest


@pytest.mark.parametrize("family", ["bpmn", "citygml", "musicxml", "opendrive"])
def test_render_helpers_escape_and_wrap(family):
    render = import_module(f"examples.{family}.common.render")
    assert render.esc('<a href="x">&amp;</a>') == "&lt;a href=&quot;x&quot;&gt;&amp;amp;&lt;/a&gt;"
    assert render.num(1.0) == "1"
    assert render.num(-0.0001) == "0"
    assert render.num(2.567) == "2.57"
    out = render.svg("<rect/>", width=800, height=600)
    assert out.startswith('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600"')
    assert out.endswith('viewBox="0 0 800 600"><rect/></svg>')


def test_xrechnung_render_module_exposes_esc_only():
    render = import_module("examples.xrechnung.common.render")
    assert not hasattr(render, "num") and not hasattr(render, "svg")


MUSICXML_RESOURCE = "catalog:pyxsd.official/resource/musicxml-4.0-xsd@4.0"


def test_musicxml_selects_only_the_verified_catalog_schema():
    root = Path(__file__).resolve().parents[1]
    selection = tomllib.loads(
        (root / "examples" / "musicxml" / "sources.toml").read_text(encoding="utf-8")
    )
    assert selection == {"musicxml-schema": {"resource": MUSICXML_RESOURCE}}
    sources = import_module("examples.musicxml.common.sources")
    assert sources.SOURCE_IDS == {"musicxml-schema": MUSICXML_RESOURCE}
    for name in (
        "resource",
        "materialize",
        "samples",
        "resolve_sample",
        "fetch_sources",
        "cache_root",
        "SETUP_HINT",
        "SETTINGS",
        "CACHE_ROOT",
    ):
        assert hasattr(sources, name), name
    assert sources.CACHE_ROOT is None
    assert "examples/musicxml/download_sources.py" in sources.SETUP_HINT
    assert MUSICXML_RESOURCE in sources.SETUP_HINT


@pytest.mark.parametrize(
    "relative",
    [
        "examples/musicxml/common/sources.py",
        "examples/musicxml/download_sources.py",
        "examples/musicxml/common/schemas.py",
    ],
)
def test_musicxml_family_has_no_legacy_cache_or_downloader_code(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (
        ".cache/",
        '".cache"',
        "urllib",
        "zipfile",
        "verified.json",
        "require_cache",
        "cache_path",
        "_download",
        "hashlib",
        "MIRROR_PREFIXES",
    ):
        assert forbidden not in text, (relative, forbidden)


BPMN_SCHEMA_COMMIT = "ee4826e5e76c2348a1510ef46a2f4ccd3b080e48"
BPMN_JS_COMMIT = "e7b7435ed60f662b3d80caaefe5dccba5d3a4c75"
BPMN_EXAMPLES_COMMIT = "e6a99f5c6741599476859c65c6c05a17e2186ae5"
BPMN_RESOURCE = "catalog:pyxsd.official/resource/"
BPMN_SCHEMA_SELECTION = {
    "bpmn-schema": {
        "entry": "BPMN20.xsd",
        "files": [
            ("BPMN20.xsd", f"{BPMN_RESOURCE}bpmn-2.0-bpmn20-xsd@{BPMN_SCHEMA_COMMIT}"),
            ("BPMNDI.xsd", f"{BPMN_RESOURCE}bpmn-2.0-bpmndi-xsd@{BPMN_SCHEMA_COMMIT}"),
            ("DC.xsd", f"{BPMN_RESOURCE}bpmn-2.0-dc-xsd@{BPMN_SCHEMA_COMMIT}"),
            ("DI.xsd", f"{BPMN_RESOURCE}bpmn-2.0-di-xsd@{BPMN_SCHEMA_COMMIT}"),
            ("Semantic.xsd", f"{BPMN_RESOURCE}bpmn-2.0-semantic-xsd@{BPMN_SCHEMA_COMMIT}"),
        ],
    },
    "bpmn-data": {
        "entry": "starter.bpmn",
        "files": [
            (
                "nested-subprocesses.bpmn",
                f"{BPMN_RESOURCE}bpmn-js-nested-subprocesses-bpmn@{BPMN_JS_COMMIT}",
            ),
            (
                "sequence-flows.bpmn",
                f"{BPMN_RESOURCE}bpmn-js-sequence-flows-bpmn@{BPMN_JS_COMMIT}",
            ),
            ("simple.bpmn", f"{BPMN_RESOURCE}bpmn-js-simple-bpmn@{BPMN_JS_COMMIT}"),
            (
                "starter.bpmn",
                f"{BPMN_RESOURCE}bpmn-js-examples-starter-bpmn@{BPMN_EXAMPLES_COMMIT}",
            ),
        ],
    },
}


def test_bpmn_selects_only_verified_catalog_resources():
    root = Path(__file__).resolve().parents[1]
    selection = tomllib.loads(
        (root / "examples" / "bpmn" / "sources.toml").read_text(encoding="utf-8")
    )
    assert selection == {
        name: {
            "entry": expected["entry"],
            "files": [{"path": path, "resource": resource} for path, resource in expected["files"]],
        }
        for name, expected in BPMN_SCHEMA_SELECTION.items()
    }
    sources = import_module("examples.bpmn.common.sources")
    assert {
        name: expected["entry"] for name, expected in BPMN_SCHEMA_SELECTION.items()
    } == sources.SECTION_ENTRIES
    assert {
        name: tuple(expected["files"]) for name, expected in BPMN_SCHEMA_SELECTION.items()
    } == sources.SECTION_FILES
    assert {
        name: tuple(resource for _, resource in expected["files"])
        for name, expected in BPMN_SCHEMA_SELECTION.items()
    } == sources.SOURCE_IDS
    for name in (
        "resource",
        "materialize",
        "samples",
        "resolve_sample",
        "fetch_sources",
        "cache_root",
        "SETUP_HINT",
        "SETTINGS",
        "CACHE_ROOT",
    ):
        assert hasattr(sources, name), name
    assert sources.CACHE_ROOT is None
    assert "examples/bpmn/download_sources.py" in sources.SETUP_HINT
    assert "--only bpmn-schema --only bpmn-data" in sources.SETUP_HINT
    for expected in BPMN_SCHEMA_SELECTION.values():
        for _, resource in expected["files"]:
            assert resource in sources.SETUP_HINT


@pytest.mark.parametrize(
    "relative",
    [
        "examples/bpmn/common/sources.py",
        "examples/bpmn/download_sources.py",
        "examples/bpmn/common/schemas.py",
    ],
)
def test_bpmn_family_has_no_legacy_cache_or_downloader_code(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (
        ".cache/",
        '".cache"',
        "urllib",
        "zipfile",
        "verified.json",
        "require_cache",
        "cache_path",
        "_download",
        "hashlib",
        "MIRROR_PREFIXES",
    ):
        assert forbidden not in text, (relative, forbidden)


@pytest.mark.parametrize(
    "relative",
    [
        "examples/bpmn/server.py",
        "examples/bpmn/render_svg.py",
        "examples/bpmn/common/render.py",
    ],
)
def test_bpmn_family_has_no_stale_cache_paths(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (".cache/", '".cache"'):
        assert forbidden not in text, (relative, forbidden)


CITYGML_ARCHIVE_REVISION = "2012-03-09"
CITYGML_GML_REVISION = "2026-11-03"
CITYGML_RESOURCE = "catalog:pyxsd.official/resource/"
CITYGML_SAMPLE_PATHS = (
    "citygml/examples/2.0/building/Building_LOD0-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_LOD1-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_LOD1-LocalEngineeringCRS.gml",
    "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_LOD3-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_LOD4-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_and_garage_LOD2-EPSG25832.gml",
)


def test_citygml_selects_only_verified_catalog_resources():
    root = Path(__file__).resolve().parents[1]
    selection = tomllib.loads(
        (root / "examples" / "citygml" / "sources.toml").read_text(encoding="utf-8")
    )
    assert set(selection) == {"citygml-schema", "citygml-samples"}
    for spec in selection.values():
        assert set(spec) == {"entry", "files"}
        assert spec["files"]
        for item in spec["files"]:
            assert set(item) == {"path", "resource"}
            assert item["path"].isascii()
            assert not Path(item["path"]).is_absolute()
            assert ".." not in Path(item["path"]).parts
            assert item["resource"].startswith(CITYGML_RESOURCE)
    assert selection["citygml-schema"]["entry"] == "citygml/building/2.0/building.xsd"
    assert selection["citygml-samples"]["entry"] == (
        "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml"
    )
    schema_files = {item["path"]: item["resource"] for item in selection["citygml-schema"]["files"]}
    assert len(schema_files) == 54
    assert len(set(schema_files.values())) == 54
    assert "gml/3.1.1/base/gml.xsd" in schema_files
    assert "1999/xlink.xsd" in schema_files
    assert "election/external/xAL.xsd" in schema_files
    for path, resource in schema_files.items():
        revision = CITYGML_ARCHIVE_REVISION if path.startswith("citygml/") else CITYGML_GML_REVISION
        assert resource.startswith(CITYGML_RESOURCE)
        assert resource.endswith(f"@{revision}")
    sample_files = {
        item["path"]: item["resource"] for item in selection["citygml-samples"]["files"]
    }
    assert tuple(sample_files) == CITYGML_SAMPLE_PATHS
    for resource in sample_files.values():
        assert resource.startswith(CITYGML_RESOURCE)
        assert resource.endswith(f"@{CITYGML_ARCHIVE_REVISION}")

    sources = import_module("examples.citygml.common.sources")
    assert {name: spec["entry"] for name, spec in selection.items()} == sources.SECTION_ENTRIES
    assert {
        name: tuple((item["path"], item["resource"]) for item in spec["files"])
        for name, spec in selection.items()
    } == sources.SECTION_FILES
    assert {
        name: tuple(item["resource"] for item in spec["files"]) for name, spec in selection.items()
    } == sources.SOURCE_IDS
    for name in (
        "resource",
        "materialize",
        "samples",
        "resolve_sample",
        "fetch_sources",
        "cache_root",
        "SETUP_HINT",
        "SETTINGS",
        "CACHE_ROOT",
    ):
        assert hasattr(sources, name), name
    assert sources.CACHE_ROOT is None
    assert "examples/citygml/download_sources.py" in sources.SETUP_HINT
    assert "--only citygml-schema --only citygml-samples" in sources.SETUP_HINT


@pytest.mark.parametrize(
    "relative",
    [
        "examples/citygml/common/sources.py",
        "examples/citygml/download_sources.py",
        "examples/citygml/common/schemas.py",
    ],
)
def test_citygml_family_has_no_legacy_cache_or_downloader_code(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (
        ".cache/",
        '".cache"',
        "urllib",
        "zipfile",
        "verified.json",
        "require_cache",
        "cache_path",
        "_download",
        "hashlib",
        "MIRROR_PREFIXES",
    ):
        assert forbidden not in text, (relative, forbidden)


@pytest.mark.parametrize(
    "relative",
    [
        "examples/citygml/server.py",
        "examples/citygml/plan_svg.py",
        "examples/citygml/plot_city3d.py",
        "examples/citygml/common/render.py",
    ],
)
def test_citygml_family_has_no_stale_cache_paths(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (".cache/", '".cache"', "citygml-schemas"):
        assert forbidden not in text, (relative, forbidden)


OPENDRIVE_SCHEMA_COMMIT = "8baf0a5ccd8d7867427d66c874d713af1d8e3491"
OPENDRIVE_CARLA_COMMIT = "5929b67cc414b611b701ad251fe1e6d30f465bba"
OPENDRIVE_ESMINI_COMMIT = "d1d4423bf1104473840f59855a3b12bd6618a170"
OPENDRIVE_RESOURCE = "catalog:pyxsd.official/resource/"
OPENDRIVE_SCHEMA_FILES = (
    ("OpenDRIVE_1.4H.xsd", f"{OPENDRIVE_RESOURCE}opendrive-1.4h-xsd@{OPENDRIVE_SCHEMA_COMMIT}"),
    ("OpenDRIVE_1.5M.xsd", f"{OPENDRIVE_RESOURCE}opendrive-1.5m-xsd@{OPENDRIVE_SCHEMA_COMMIT}"),
    (
        "opendrive_17_core.xsd",
        f"{OPENDRIVE_RESOURCE}opendrive-1.7-core-xsd@{OPENDRIVE_SCHEMA_COMMIT}",
    ),
    (
        "opendrive_17_junction.xsd",
        f"{OPENDRIVE_RESOURCE}opendrive-1.7-junction-xsd@{OPENDRIVE_SCHEMA_COMMIT}",
    ),
    (
        "opendrive_17_lane.xsd",
        f"{OPENDRIVE_RESOURCE}opendrive-1.7-lane-xsd@{OPENDRIVE_SCHEMA_COMMIT}",
    ),
    (
        "opendrive_17_object.xsd",
        f"{OPENDRIVE_RESOURCE}opendrive-1.7-object-xsd@{OPENDRIVE_SCHEMA_COMMIT}",
    ),
    (
        "opendrive_17_railroad.xsd",
        f"{OPENDRIVE_RESOURCE}opendrive-1.7-railroad-xsd@{OPENDRIVE_SCHEMA_COMMIT}",
    ),
    (
        "opendrive_17_road.xsd",
        f"{OPENDRIVE_RESOURCE}opendrive-1.7-road-xsd@{OPENDRIVE_SCHEMA_COMMIT}",
    ),
    (
        "opendrive_17_signal.xsd",
        f"{OPENDRIVE_RESOURCE}opendrive-1.7-signal-xsd@{OPENDRIVE_SCHEMA_COMMIT}",
    ),
)
OPENDRIVE_DATA_FILES = (
    ("Town01.xodr", f"{OPENDRIVE_RESOURCE}opendrive-carla-town01-xodr@{OPENDRIVE_CARLA_COMMIT}"),
    ("Town02.xodr", f"{OPENDRIVE_RESOURCE}opendrive-carla-town02-xodr@{OPENDRIVE_CARLA_COMMIT}"),
    (
        "curves_elevation.xodr",
        f"{OPENDRIVE_RESOURCE}opendrive-esmini-curves-elevation-xodr@{OPENDRIVE_ESMINI_COMMIT}",
    ),
    (
        "fabriksgatan.xodr",
        f"{OPENDRIVE_RESOURCE}opendrive-esmini-fabriksgatan-xodr@{OPENDRIVE_ESMINI_COMMIT}",
    ),
    (
        "soderleden.xodr",
        f"{OPENDRIVE_RESOURCE}opendrive-esmini-soderleden-xodr@{OPENDRIVE_ESMINI_COMMIT}",
    ),
)


def test_opendrive_selects_only_verified_catalog_resources():
    root = Path(__file__).resolve().parents[1]
    selection = tomllib.loads(
        (root / "examples" / "opendrive" / "sources.toml").read_text(encoding="utf-8")
    )
    expected = {
        "opendrive-schema": {
            "entry": "OpenDRIVE_1.4H.xsd",
            "files": [
                {"path": path, "resource": resource} for path, resource in OPENDRIVE_SCHEMA_FILES
            ],
        },
        "opendrive-data": {
            "entry": "Town01.xodr",
            "files": [
                {"path": path, "resource": resource} for path, resource in OPENDRIVE_DATA_FILES
            ],
        },
    }
    assert selection == expected
    for spec in selection.values():
        assert set(spec) == {"entry", "files"}
        assert spec["files"]
        for item in spec["files"]:
            assert set(item) == {"path", "resource"}
            assert item["path"].isascii()
            assert not Path(item["path"]).is_absolute()
            assert ".." not in Path(item["path"]).parts
            assert item["resource"].startswith(OPENDRIVE_RESOURCE)
    assert len({resource for _, resource in OPENDRIVE_SCHEMA_FILES}) == 9
    assert len({resource for _, resource in OPENDRIVE_DATA_FILES}) == 5

    sources = import_module("examples.opendrive.common.sources")
    assert {name: spec["entry"] for name, spec in selection.items()} == sources.SECTION_ENTRIES
    assert {
        name: tuple((item["path"], item["resource"]) for item in spec["files"])
        for name, spec in selection.items()
    } == sources.SECTION_FILES
    assert {
        name: tuple(item["resource"] for item in spec["files"]) for name, spec in selection.items()
    } == sources.SOURCE_IDS
    for name in (
        "resource",
        "materialize",
        "samples",
        "resolve_sample",
        "fetch_sources",
        "cache_root",
        "SETUP_HINT",
        "SETTINGS",
        "CACHE_ROOT",
    ):
        assert hasattr(sources, name), name
    assert sources.CACHE_ROOT is None
    assert "examples/opendrive/download_sources.py" in sources.SETUP_HINT
    assert "--only opendrive-schema --only opendrive-data" in sources.SETUP_HINT


@pytest.mark.parametrize(
    "relative",
    [
        "examples/opendrive/common/sources.py",
        "examples/opendrive/download_sources.py",
        "examples/opendrive/common/schemas.py",
    ],
)
def test_opendrive_family_has_no_legacy_cache_or_downloader_code(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (
        ".cache/",
        '".cache"',
        "urllib",
        "zipfile",
        "verified.json",
        "require_cache",
        "cache_path",
        "_download",
        "hashlib",
        "MIRROR_PREFIXES",
    ):
        assert forbidden not in text, (relative, forbidden)


@pytest.mark.parametrize(
    "relative",
    [
        "examples/opendrive/server.py",
        "examples/opendrive/render_map.py",
        "examples/opendrive/plot_profiles.py",
        "examples/opendrive/common/render.py",
    ],
)
def test_opendrive_family_has_no_stale_cache_paths(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (".cache/", '".cache"', "opendrive-schemas", "require_cache", "cache_path"):
        assert forbidden not in text, (relative, forbidden)
