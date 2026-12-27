"""Tests for the OpenDRIVE example family.

The offline tests run a synthetic, namespace-free OpenDRIVE subset through
pyxsd, then check the geometry sampler and lane offsetting analytically, and
exercise the verified catalog adapter with synthetic records. The real-resource
tests use the selected catalog cache and skip until those resources are
fetched.
"""

from __future__ import annotations

import math
import runpy
import sys
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from examples.opendrive import download_sources, render_map
from examples.opendrive import plot_profiles as plot_profiles_module
from examples.opendrive.common import schemas, sources
from examples.opendrive.common.schemas import compile_schema
from examples.opendrive.plot_profiles import plot_profiles, profile_samples

from pyxsd import ParseModes
from pyxsd.catalog import (
    Catalog,
    CatalogId,
    CatalogSettings,
    ResourceRecord,
    ResourceVerificationError,
)
from pyxsd.remote import HttpClientTransport
from pyxsd.resource_policy import ResourceData
from pyxsd.schema import Schema

FAMILY_ROOT = Path(__file__).resolve().parents[1] / "examples" / "opendrive"


def test_cli_default_outputs_use_the_opendrive_family_root():
    assert render_map._default_output(Path("Town01.xodr")) == FAMILY_ROOT / "out/Town01.svg"
    assert plot_profiles_module._default_output(Path("curves_elevation.xodr")) == (
        FAMILY_ROOT / "out/curves_elevation-profiles.png"
    )


def test_render_map_schema_variant_maps_header_rev_minor(tmp_path):
    cases = (
        ('<OpenDRIVE><header revMajor="1" revMinor="4"/></OpenDRIVE>', "1.4"),
        ('<OpenDRIVE><header revMajor="1" revMinor="5"/></OpenDRIVE>', "1.5"),
        ('<OpenDRIVE><header revMajor="1" revMinor="6"/></OpenDRIVE>', "1.7"),
        ('<OpenDRIVE><header revMajor="1" revMinor="7"/></OpenDRIVE>', "1.7"),
        ('<OpenDRIVE><header revMajor="1" revMinor="8"/></OpenDRIVE>', "1.7"),
        ('<OpenDRIVE><header revMajor="1"/></OpenDRIVE>', "1.4"),
        ("<OpenDRIVE/>", "1.4"),
    )
    for index, (document, expected) in enumerate(cases):
        path = tmp_path / f"case{index}.xodr"
        path.write_text(document, encoding="utf-8")
        assert render_map._schema_variant(path) == expected


# Only the pieces the renderer touches: geometry primitives, lane widths,
# elevation and superelevation. Namespace-free, like every real .xodr file.
SUBSET_SCHEMA = """\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:complexType name="widthType">
    <xs:attribute name="sOffset" type="xs:double" use="required"/>
    <xs:attribute name="a" type="xs:double" use="required"/>
    <xs:attribute name="b" type="xs:double" use="required"/>
    <xs:attribute name="c" type="xs:double" use="required"/>
    <xs:attribute name="d" type="xs:double" use="required"/>
  </xs:complexType>
  <xs:complexType name="laneOffsetType">
    <xs:attribute name="s" type="xs:double" use="required"/>
    <xs:attribute name="a" type="xs:double" use="required"/>
    <xs:attribute name="b" type="xs:double" use="required"/>
    <xs:attribute name="c" type="xs:double" use="required"/>
    <xs:attribute name="d" type="xs:double" use="required"/>
  </xs:complexType>
  <xs:complexType name="laneType">
    <xs:sequence>
      <xs:element name="width" type="widthType" minOccurs="0" maxOccurs="unbounded"/>
    </xs:sequence>
    <xs:attribute name="id" type="xs:int" use="required"/>
    <xs:attribute name="type" type="xs:string" use="required"/>
  </xs:complexType>
  <xs:complexType name="sideType">
    <xs:sequence>
      <xs:element name="lane" type="laneType" maxOccurs="unbounded"/>
    </xs:sequence>
  </xs:complexType>
  <xs:complexType name="laneSectionType">
    <xs:sequence>
      <xs:element name="left" type="sideType" minOccurs="0"/>
      <xs:element name="center" type="sideType" minOccurs="0"/>
      <xs:element name="right" type="sideType" minOccurs="0"/>
    </xs:sequence>
    <xs:attribute name="s" type="xs:double" use="required"/>
  </xs:complexType>
  <xs:complexType name="lanesType">
    <xs:sequence>
      <xs:element name="laneOffset" type="laneOffsetType" minOccurs="0" maxOccurs="unbounded"/>
      <xs:element name="laneSection" type="laneSectionType" maxOccurs="unbounded"/>
    </xs:sequence>
  </xs:complexType>
  <xs:complexType name="elevationType">
    <xs:attribute name="s" type="xs:double" use="required"/>
    <xs:attribute name="a" type="xs:double" use="required"/>
    <xs:attribute name="b" type="xs:double" use="required"/>
    <xs:attribute name="c" type="xs:double" use="required"/>
    <xs:attribute name="d" type="xs:double" use="required"/>
  </xs:complexType>
  <xs:complexType name="elevationProfileType">
    <xs:sequence>
      <xs:element name="elevation" type="elevationType" maxOccurs="unbounded"/>
    </xs:sequence>
  </xs:complexType>
  <xs:complexType name="lateralProfileType">
    <xs:sequence>
      <xs:element name="superelevation" type="elevationType" maxOccurs="unbounded"/>
    </xs:sequence>
  </xs:complexType>
  <xs:complexType name="poly3Type">
    <xs:attribute name="a" type="xs:double" use="required"/>
    <xs:attribute name="b" type="xs:double" use="required"/>
    <xs:attribute name="c" type="xs:double" use="required"/>
    <xs:attribute name="d" type="xs:double" use="required"/>
  </xs:complexType>
  <xs:complexType name="paramPoly3Type">
    <xs:attribute name="uA" type="xs:double" use="required"/>
    <xs:attribute name="uB" type="xs:double" use="required"/>
    <xs:attribute name="uC" type="xs:double" use="required"/>
    <xs:attribute name="uD" type="xs:double" use="required"/>
    <xs:attribute name="vA" type="xs:double" use="required"/>
    <xs:attribute name="vB" type="xs:double" use="required"/>
    <xs:attribute name="vC" type="xs:double" use="required"/>
    <xs:attribute name="vD" type="xs:double" use="required"/>
    <xs:attribute name="pRange" type="xs:string"/>
  </xs:complexType>
  <xs:complexType name="geometryType">
    <xs:choice>
      <xs:element name="line"/>
      <xs:element name="arc">
        <xs:complexType>
          <xs:attribute name="curvature" type="xs:double" use="required"/>
        </xs:complexType>
      </xs:element>
      <xs:element name="spiral">
        <xs:complexType>
          <xs:attribute name="curvStart" type="xs:double" use="required"/>
          <xs:attribute name="curvEnd" type="xs:double" use="required"/>
        </xs:complexType>
      </xs:element>
      <xs:element name="poly3" type="poly3Type"/>
      <xs:element name="paramPoly3" type="paramPoly3Type"/>
    </xs:choice>
    <xs:attribute name="s" type="xs:double" use="required"/>
    <xs:attribute name="x" type="xs:double" use="required"/>
    <xs:attribute name="y" type="xs:double" use="required"/>
    <xs:attribute name="hdg" type="xs:double" use="required"/>
    <xs:attribute name="length" type="xs:double" use="required"/>
  </xs:complexType>
  <xs:complexType name="planViewType">
    <xs:sequence>
      <xs:element name="geometry" type="geometryType" maxOccurs="unbounded"/>
    </xs:sequence>
  </xs:complexType>
  <xs:complexType name="roadType">
    <xs:sequence>
      <xs:element name="planView" type="planViewType"/>
      <xs:element name="elevationProfile" type="elevationProfileType" minOccurs="0"/>
      <xs:element name="lateralProfile" type="lateralProfileType" minOccurs="0"/>
      <xs:element name="lanes" type="lanesType" minOccurs="0"/>
    </xs:sequence>
    <xs:attribute name="id" type="xs:string" use="required"/>
    <xs:attribute name="name" type="xs:string"/>
    <xs:attribute name="length" type="xs:double" use="required"/>
    <xs:attribute name="junction" type="xs:string"/>
  </xs:complexType>
  <xs:complexType name="headerType">
    <xs:attribute name="revMajor" type="xs:int"/>
    <xs:attribute name="revMinor" type="xs:int"/>
  </xs:complexType>
  <xs:element name="OpenDRIVE">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="header" type="headerType"/>
        <xs:element name="road" type="roadType" maxOccurs="unbounded"/>
      </xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""

SUBSET_INSTANCE = """\
<OpenDRIVE>
  <header revMajor="1" revMinor="4"/>
  <road id="7" name="Straight" length="10" junction="-1">
    <planView>
      <geometry s="0" x="0" y="0" hdg="0" length="10"><line/></geometry>
    </planView>
    <elevationProfile>
      <elevation s="0" a="100" b="0.5" c="0.25" d="0.125"/>
    </elevationProfile>
    <lateralProfile>
      <superelevation s="0" a="0.05" b="0" c="0" d="0"/>
    </lateralProfile>
    <lanes>
      <laneSection s="0">
        <left>
          <lane id="1" type="driving">
            <width sOffset="0" a="2" b="0" c="0" d="0"/>
          </lane>
        </left>
        <center>
          <lane id="0" type="none"/>
        </center>
        <right>
          <lane id="-1" type="driving">
            <width sOffset="0" a="3" b="0" c="0" d="0"/>
          </lane>
        </right>
      </laneSection>
    </lanes>
  </road>
  <road id="8" name="Arc" length="10" junction="-1">
    <planView>
      <geometry s="0" x="0" y="0" hdg="0" length="10"><arc curvature="0.02"/></geometry>
    </planView>
  </road>
  <road id="9" name="Offset" length="4" junction="-1">
    <planView>
      <geometry s="0" x="0" y="0" hdg="0" length="4"><line/></geometry>
    </planView>
    <lanes>
      <laneOffset s="0" a="0.5" b="0" c="0" d="0"/>
      <laneSection s="0">
        <left>
          <lane id="1" type="driving">
            <width sOffset="0" a="2" b="0" c="0" d="0"/>
          </lane>
        </left>
      </laneSection>
    </lanes>
  </road>
</OpenDRIVE>
"""


def _parse_subset(tmp_path: Path):
    schema_path = tmp_path / "subset.xsd"
    schema_path.write_text(SUBSET_SCHEMA, encoding="utf-8")
    instance_path = tmp_path / "subset.xodr"
    instance_path.write_text(SUBSET_INSTANCE, encoding="utf-8")
    document = Schema.compile(schema_path).parse(instance_path)
    assert not document.report.has_errors, document.report.issues
    return document


def test_sample_geometry_straight_line_is_exact():
    points = render_map.sample_geometry({"primitive": "line", "x": 0, "y": 0, "hdg": 0}, 10, 1.0)
    assert points == [(float(index), 0.0) for index in range(11)]


def test_sample_geometry_arc_matches_analytic_circle():
    curvature = 1.0 / 50.0
    points = render_map.sample_geometry(
        {"primitive": "arc", "x": 0, "y": 0, "hdg": 0, "curvature": curvature}, 10, 1.0
    )
    expected_x = math.sin(10 * curvature) / curvature
    expected_y = (1 - math.cos(10 * curvature)) / curvature
    assert points[0] == (0.0, 0.0)
    assert points[-1] == pytest.approx((expected_x, expected_y), abs=1e-6)
    assert len(points) == 11


def test_sample_geometry_spiral_with_constant_curvature_matches_arc():
    curvature = 1.0 / 50.0
    spiral = render_map.sample_geometry(
        {
            "primitive": "spiral",
            "x": 0,
            "y": 0,
            "hdg": 0,
            "curvStart": curvature,
            "curvEnd": curvature,
        },
        10,
        1.0,
    )
    arc = render_map.sample_geometry(
        {"primitive": "arc", "x": 0, "y": 0, "hdg": 0, "curvature": curvature}, 10, 1.0
    )
    assert spiral[-1] == pytest.approx(arc[-1], abs=1e-6)


def test_sample_geometry_samples_polynomials():
    poly3 = render_map.sample_geometry(
        {"primitive": "poly3", "x": 0, "y": 0, "hdg": 0, "a": 0, "b": 1, "c": 0, "d": 0},
        10,
        1.0,
    )
    assert poly3[-1] == pytest.approx((10.0, 10.0))
    assert poly3[5] == pytest.approx((5.0, 5.0))

    normalized = render_map.sample_geometry(
        {
            "primitive": "paramPoly3",
            "x": 0,
            "y": 0,
            "hdg": 0,
            "uA": 0,
            "uB": 10,
            "uC": 0,
            "uD": 0,
            "vA": 0,
            "vB": 0,
            "vC": 0.5,
            "vD": 0,
            "pRange": "normalized",
        },
        10,
        1.0,
    )
    assert normalized[-1] == pytest.approx((10.0, 0.5))
    assert normalized[5] == pytest.approx((5.0, 0.125))

    arc_length = render_map.sample_geometry(
        {
            "primitive": "paramPoly3",
            "x": 0,
            "y": 0,
            "hdg": 0,
            "uA": 0,
            "uB": 1,
            "uC": 0,
            "uD": 0,
            "vA": 0,
            "vB": 1,
            "vC": 0,
            "vD": 0,
            "pRange": "arcLength",
        },
        10,
        1.0,
    )
    assert arc_length[-1] == pytest.approx((10.0, 10.0))


def test_sample_geometry_rejects_bad_input():
    with pytest.raises(ValueError, match="step must be positive"):
        render_map.sample_geometry({"primitive": "line"}, 10, 0)
    with pytest.raises(ValueError, match="unsupported"):
        render_map.sample_geometry({"primitive": "bezier"}, 10)


def test_road_paths_offsets_lane_edges_and_samples_arc(tmp_path):
    document = _parse_subset(tmp_path)
    paths = render_map.road_paths(document)
    assert [path["road_id"] for path in paths] == ["7", "8", "9"]

    straight = paths[0]
    assert straight["length"] == 10.0
    assert straight["centerline"] == [(float(index), 0.0) for index in range(11)]

    lanes = {lane["id"]: lane["points"] for lane in straight["lanes"]}
    assert set(lanes) == {1, -1}
    assert lanes[1] == [(float(index), 2.0) for index in range(11)]
    assert lanes[-1] == [(float(index), -3.0) for index in range(11)]

    curvature = 1.0 / 50.0
    arc = paths[1]
    assert arc["lanes"] == []
    assert arc["centerline"][-1] == pytest.approx(
        (math.sin(10 * curvature) / curvature, (1 - math.cos(10 * curvature)) / curvature),
        abs=1e-6,
    )

    # laneOffset bends the whole cross-section by its cubic value at s.
    offset_lanes = {lane["id"]: lane["points"] for lane in paths[2]["lanes"]}
    assert offset_lanes[1] == [(float(index), 2.5) for index in range(5)]


def test_profile_samples_evaluate_cubic_exactly(tmp_path):
    profiles = profile_samples(_parse_subset(tmp_path), step=1.0)
    assert len(profiles) == 1
    profile = profiles[0]
    assert profile["road_id"] == "7"
    elevation = dict(profile["elevation"])
    assert elevation[0.0] == 100.0
    assert elevation[2.0] == 103.0
    assert elevation[10.0] == 100.0 + 5.0 + 25.0 + 125.0
    assert dict(profile["superelevation"])[2.0] == 0.05


def test_render_map_labels_roads_and_is_deterministic(tmp_path):
    document = _parse_subset(tmp_path)
    first = render_map.render_map(document, width=800)
    second = render_map.render_map(document, width=800)

    assert first == second
    assert first.startswith("<svg")
    assert first.count('class="centerline"') == 3
    assert 'class="lane"' in first
    assert '<text class="road-label"' in first
    for road_id in ("7", "8", "9"):
        assert f">{road_id}</text>" in first


SCHEMA_COMMIT = "8baf0a5ccd8d7867427d66c874d713af1d8e3491"
CARLA_COMMIT = "5929b67cc414b611b701ad251fe1e6d30f465bba"
ESMINI_COMMIT = "d1d4423bf1104473840f59855a3b12bd6618a170"
RESOURCE = "catalog:pyxsd-catalog/resource/"
SCHEMA_FILES = {
    "OpenDRIVE_1.4H.xsd": (
        f"{RESOURCE}opendrive-1.4h-xsd@{SCHEMA_COMMIT}",
        "4faba810eee3a31baa5b226f26ea57f35fcb5046159567a84a621c410f6626e2",
    ),
    "OpenDRIVE_1.5M.xsd": (
        f"{RESOURCE}opendrive-1.5m-xsd@{SCHEMA_COMMIT}",
        "c72d012accbd0c6a2462af15c21cc395238a46bad248425c3c384b5223b22f71",
    ),
    "opendrive_17_core.xsd": (
        f"{RESOURCE}opendrive-1.7-core-xsd@{SCHEMA_COMMIT}",
        "cbcd9400f222435ca6cf62f9a57d5ef72dff7b54313b697dc47d4d54da047aa6",
    ),
    "opendrive_17_junction.xsd": (
        f"{RESOURCE}opendrive-1.7-junction-xsd@{SCHEMA_COMMIT}",
        "0368e5b29f1c6ad4bcfc7f36477b64a63dadfc3e2f45daa88e7498fb6c35e7e6",
    ),
    "opendrive_17_lane.xsd": (
        f"{RESOURCE}opendrive-1.7-lane-xsd@{SCHEMA_COMMIT}",
        "58eb512802282d5f1b9ad5c23f16382867ca426ccedea9c45382ba26a1c40de2",
    ),
    "opendrive_17_object.xsd": (
        f"{RESOURCE}opendrive-1.7-object-xsd@{SCHEMA_COMMIT}",
        "e0a73391a5184450a98f1784d1a10a7db1d8eda09ad88e707ea6abc90c611a7a",
    ),
    "opendrive_17_railroad.xsd": (
        f"{RESOURCE}opendrive-1.7-railroad-xsd@{SCHEMA_COMMIT}",
        "90752714e6958cba306dff2b94dc0cc9551733ced1a6b2041b8a55f0645bfb56",
    ),
    "opendrive_17_road.xsd": (
        f"{RESOURCE}opendrive-1.7-road-xsd@{SCHEMA_COMMIT}",
        "f988a164ec5549eb8c152e7a6c0503c862af3fdb83e9ae388cf8e1e21f774df6",
    ),
    "opendrive_17_signal.xsd": (
        f"{RESOURCE}opendrive-1.7-signal-xsd@{SCHEMA_COMMIT}",
        "33d06647acd07369a4ba8cd8bab25dc88c7af746f590a7938372ead901182345",
    ),
}
DATA_FILES = {
    "Town01.xodr": (
        f"{RESOURCE}opendrive-carla-town01-xodr@{CARLA_COMMIT}",
        "15794f0dff5911837e6059ed628618ad666b3526748b698c0be25cdef7b27f70",
    ),
    "Town02.xodr": (
        f"{RESOURCE}opendrive-carla-town02-xodr@{CARLA_COMMIT}",
        "a6f47c763e09cdf34e759540eef8ef9399e2d899d8eaa33054a5203bceb5494b",
    ),
    "curves_elevation.xodr": (
        f"{RESOURCE}opendrive-esmini-curves-elevation-xodr@{ESMINI_COMMIT}",
        "f1c6ea2c39dc979b87bcae2bec36d6c5dddde7ccfe04f1205d7e670c4af6ab9e",
    ),
    "fabriksgatan.xodr": (
        f"{RESOURCE}opendrive-esmini-fabriksgatan-xodr@{ESMINI_COMMIT}",
        "dbb33d400c90845092275d7e4b4ffef336cc2599215e64b66b1b579756129a67",
    ),
    "soderleden.xodr": (
        f"{RESOURCE}opendrive-esmini-soderleden-xodr@{ESMINI_COMMIT}",
        "1ddfb98678f31521ceb2d9015fc5e35e78f30d636e8932752a0be8cc07fbc05e",
    ),
}
SCHEMA_ENTRY_REF = SCHEMA_FILES["OpenDRIVE_1.4H.xsd"][0]
DATA_ENTRY_REF = DATA_FILES["Town01.xodr"][0]


def _sources_ready() -> bool:
    try:
        with sources.materialize("opendrive-schema"):
            pass
        for name in DATA_FILES:
            sources.resolve_sample("opendrive-data", name)
    except FileNotFoundError:
        return False
    return True


requires_sources = pytest.mark.skipif(not _sources_ready(), reason=sources.SETUP_HINT)


@requires_sources
def test_town01_parses_and_renders():
    schema = compile_schema()
    assert schema.report.error_count == 0
    with sources.resolve_sample("opendrive-data", "Town01.xodr").materialize() as sample:
        document = schema.parse(sample)
    assert document.report.error_count == 0
    assert not document.report.issues

    paths = render_map.road_paths(document)
    assert len(paths) == 98
    assert all(path["centerline"] for path in paths)

    svg = render_map.render_map(document)
    assert svg.startswith("<svg")
    assert svg.count('class="centerline"') == 98


@requires_sources
def test_soderleden_parses_with_the_1_7_schema():
    schema = compile_schema("1.7")
    with sources.resolve_sample("opendrive-data", "soderleden.xodr").materialize() as sample:
        document = schema.parse(sample)
    assert document.report.error_count == 0
    assert {issue.code for issue in document.report.issues} == {"compose-cycle"}

    paths = render_map.road_paths(document)
    assert len(paths) == 5
    assert all(len(path["centerline"]) > 1 for path in paths)


@requires_sources
def test_profiles_render_to_png(tmp_path):
    pytest.importorskip("matplotlib")
    schema = compile_schema()
    with sources.resolve_sample("opendrive-data", "curves_elevation.xodr").materialize() as sample:
        document = schema.parse(sample)
    assert document.report.error_count == 0
    assert not document.report.issues

    dest = plot_profiles(document, tmp_path / "profiles.png")
    assert dest == tmp_path / "profiles.png"
    assert dest.is_file()
    assert dest.stat().st_size > 1000
    assert dest.read_bytes().startswith(b"\x89PNG")


@requires_sources
@pytest.mark.parametrize(
    "name,variant,roads,issues",
    [
        ("Town01.xodr", "1.4", 98, set()),
        ("Town02.xodr", "1.4", 68, set()),
        ("curves_elevation.xodr", "1.4", 1, set()),
        ("fabriksgatan.xodr", "1.4", 16, set()),
        ("soderleden.xodr", "1.7", 5, {"compose-cycle"}),
    ],
)
def test_selected_samples_parse_with_expected_reports(name, variant, roads, issues):
    schema = compile_schema(variant)
    with sources.resolve_sample("opendrive-data", name).materialize() as sample:
        document = schema.parse(sample)
    assert document.report.error_count == 0
    assert {issue.code for issue in document.report.issues} == issues
    paths = render_map.road_paths(document)
    assert len(paths) == roads
    assert all(path["centerline"] for path in paths)


@requires_sources
def test_schema_variants_compile_with_expected_entries_and_reports():
    for variant in ("1.4", "1.5", "1.7"):
        compiled = compile_schema(variant, fresh=True)
        assert compiled.mode == ParseModes.LAX
        assert compiled.report.error_count == 0
        if variant == "1.7":
            assert {issue.code for issue in compiled.report.issues} == {"compose-cycle"}
        else:
            assert not compiled.report.issues
    for variant in ("1.6", "1.8"):
        with pytest.raises(KeyError, match="unknown opendrive-schema schema variant"):
            compile_schema(variant, fresh=True)


@requires_sources
def test_opendrive_schema_closure_is_verified_and_scoped():
    selected = sources.resource("opendrive-schema")
    assert str(selected.record_id) == SCHEMA_ENTRY_REF
    assert selected.archive_entry is None
    assert selected.digest == SCHEMA_FILES["OpenDRIVE_1.4H.xsd"][1]
    assert selected.source_digest == selected.digest
    assert sha256(selected.read_bytes()).hexdigest() == selected.digest
    for relative, (ref, digest) in SCHEMA_FILES.items():
        view = sources.resolve_sample("opendrive-schema", relative)
        assert str(view.record_id) == ref
        assert view.digest == digest
        assert view.source_digest == digest
        assert sha256(view.read_bytes()).hexdigest() == digest
    with sources.materialize("opendrive-schema") as entry:
        root = entry.parent
        assert entry.name == "OpenDRIVE_1.4H.xsd"
        for relative, (_, digest) in SCHEMA_FILES.items():
            assert sha256((root / relative).read_bytes()).hexdigest() == digest
        compiled = compile_schema(fresh=True)
        assert compiled.mode == ParseModes.LAX
        assert compiled.report.error_count == 0
        assert not compiled.report.issues
        compiled17 = compile_schema("1.7", fresh=True)
        assert compiled17.report.error_count == 0
        assert {issue.code for issue in compiled17.report.issues} == {"compose-cycle"}
        assert compiled17.report.warning_count == 1
    assert not entry.exists()
    assert not root.exists()


@requires_sources
def test_opendrive_samples_match_pinned_hashes_and_selection_order():
    assert str(sources.resource("opendrive-data").record_id) == DATA_FILES["Town01.xodr"][0]
    corpus = sources.samples("opendrive-data")
    assert [str(item.record_id) for item in corpus] == [DATA_FILES[path][0] for path in DATA_FILES]
    assert [item.digest for item in corpus] == [DATA_FILES[path][1] for path in DATA_FILES]
    for path, (ref, digest) in DATA_FILES.items():
        selected = sources.resolve_sample("opendrive-data", path)
        assert str(selected.record_id) == ref
        assert selected.archive_entry is None
        assert selected.digest == digest
        assert selected.source_digest == digest
        assert sha256(selected.read_bytes()).hexdigest() == digest
    with sources.materialize("opendrive-data") as entry:
        root = entry.parent
        assert entry.name == "Town01.xodr"
        for path, (_, digest) in DATA_FILES.items():
            assert sha256((root / path).read_bytes()).hexdigest() == digest
    assert not entry.exists()
    assert not root.exists()


@requires_sources
def test_opendrive_fetch_sources_reuses_cache_without_network(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("verified cache reuse must not access the network")

    monkeypatch.setattr(HttpClientTransport, "fetch", no_network)
    selected = sources.fetch_sources()
    all_refs = tuple(ref for refs in sources.SOURCE_IDS.values() for ref in refs)
    assert [str(item.record_id) for item in selected] == list(all_refs)
    for item in selected:
        assert sha256(item.read_bytes()).hexdigest() == item.digest


@pytest.fixture
def synthetic_opendrive_catalog(monkeypatch, tmp_path):
    contents: dict[str, bytes] = {}
    records: dict[str, ResourceRecord] = {}
    for refs in sources.SOURCE_IDS.values():
        for ref in refs:
            identity = CatalogId.parse(ref)
            content = f"<verified>{ref}</verified>".encode()
            record = ResourceRecord(
                identity.namespace,
                identity.name,
                identity.revision,
                sha256=sha256(content).hexdigest(),
                media_type="application/xml",
                url=f"https://example.invalid/{identity.name}",
            )
            records[ref] = record
            contents[ref] = content

    class SyntheticCatalog:
        def get(self, ref):
            try:
                return records[ref]
            except KeyError:
                raise KeyError(ref) from None

    catalog = SyntheticCatalog()
    monkeypatch.setattr(sources.Catalog, "discover", lambda: catalog)
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path / "cache")
    store = sources._store()
    for ref, record in records.items():
        store.put(record, ResourceData(record.url, contents[ref]))
    return SimpleNamespace(records=records, contents=contents, catalog=catalog, root=tmp_path)


def test_opendrive_adapter_materializes_scoped_verified_tree(synthetic_opendrive_catalog):
    entry_rel = Path(sources.SECTION_ENTRIES["opendrive-schema"])
    with sources.materialize("opendrive-schema") as entry:
        root = entry.parent
        assert entry == root / entry_rel
        assert entry.name == "OpenDRIVE_1.4H.xsd"
        for relative, ref in sources.SECTION_FILES["opendrive-schema"]:
            assert (root / relative).read_bytes() == synthetic_opendrive_catalog.contents[ref]
        assert entry.read_bytes() == synthetic_opendrive_catalog.contents[SCHEMA_ENTRY_REF]
    assert not entry.exists()
    assert not root.exists()

    sample_entry_rel = Path(sources.SECTION_ENTRIES["opendrive-data"])
    with sources.materialize("opendrive-data") as sample_entry:
        sample_root = sample_entry.parent
        assert sample_entry == sample_root / sample_entry_rel
        for relative, ref in sources.SECTION_FILES["opendrive-data"]:
            assert (sample_root / relative).read_bytes() == synthetic_opendrive_catalog.contents[
                ref
            ]
    assert not sample_entry.exists()
    assert not sample_root.exists()
    with pytest.raises(KeyError), sources.materialize("missing"):
        pass


def test_opendrive_adapter_resource_samples_and_resolve_sample(synthetic_opendrive_catalog):
    selected = sources.resource("opendrive-schema")
    assert str(selected.record_id) == SCHEMA_ENTRY_REF
    assert selected.archive is None
    assert selected.digest == synthetic_opendrive_catalog.records[SCHEMA_ENTRY_REF].sha256
    assert selected.read_bytes() == synthetic_opendrive_catalog.contents[SCHEMA_ENTRY_REF]

    default_sample = sources.resource("opendrive-data")
    assert str(default_sample.record_id) == DATA_ENTRY_REF
    assert default_sample.read_bytes() == synthetic_opendrive_catalog.contents[DATA_ENTRY_REF]

    sample = sources.resolve_sample("opendrive-data", "soderleden.xodr")
    assert str(sample.record_id) == DATA_FILES["soderleden.xodr"][0]
    assert (
        sample.read_bytes()
        == synthetic_opendrive_catalog.contents[DATA_FILES["soderleden.xodr"][0]]
    )

    schema_file = sources.resolve_sample("opendrive-schema", "opendrive_17_core.xsd")
    assert str(schema_file.record_id) == SCHEMA_FILES["opendrive_17_core.xsd"][0]

    corpus = sources.samples("opendrive-data")
    assert [str(item.record_id) for item in corpus] == [DATA_FILES[path][0] for path in DATA_FILES]
    assert [item.read_bytes() for item in corpus] == [
        synthetic_opendrive_catalog.contents[DATA_FILES[path][0]] for path in DATA_FILES
    ]
    assert sources.samples("opendrive-schema") == ()

    with pytest.raises(KeyError):
        sources.samples("missing")
    with pytest.raises(KeyError):
        sources.resource("missing")
    with pytest.raises(KeyError):
        sources.resolve_sample("missing", "Town01.xodr")
    with pytest.raises(FileNotFoundError, match="Missing opendrive-data sample") as missing:
        sources.resolve_sample("opendrive-data", "missing.xodr")
    assert "download_sources.py" in str(missing.value)


@pytest.mark.parametrize(
    "relative",
    [
        "/Town01.xodr",
        "C:/Town01.xodr",
        "C:Town01.xodr",
        "../Town01.xodr",
        "x/../../Town01.xodr",
        "x/../Town01.xodr",
        r"x\Town01.xodr",
        r"\\server\share\Town01.xodr",
    ],
)
def test_opendrive_resolve_sample_rejects_unsafe_paths(relative):
    with pytest.raises(ValueError, match="sample"):
        sources.resolve_sample("opendrive-data", relative)


@pytest.fixture
def stub_opendrive_catalog(monkeypatch):
    records: dict[str, ResourceRecord] = {}

    class StubCatalog:
        def get(self, ref):
            return records[ref]

    for refs in sources.SOURCE_IDS.values():
        for ref in refs:
            identity = CatalogId.parse(ref)
            records[ref] = ResourceRecord(
                identity.namespace,
                identity.name,
                identity.revision,
                sha256="0" * 64,
                media_type="application/xml",
                url=f"https://example.invalid/{identity.name}",
            )
    facade = type(
        "_Facade",
        (),
        {"discover": staticmethod(lambda *args, **kwargs: StubCatalog())},
    )
    monkeypatch.setattr(sources, "Catalog", facade)
    return records


def test_opendrive_adapter_missing_catalog_and_cache_name_setup(
    monkeypatch, tmp_path, stub_opendrive_catalog
):
    with pytest.MonkeyPatch.context() as patch:
        empty = Catalog.discover(installed=False)
        patch.setattr(sources.Catalog, "discover", lambda: empty)
        with pytest.raises(FileNotFoundError) as missing_catalog:
            sources.resource("opendrive-schema")
        assert SCHEMA_ENTRY_REF in str(missing_catalog.value)
        assert "examples/opendrive/download_sources.py" in str(missing_catalog.value)
        assert "pyxsd catalog fetch" in str(missing_catalog.value)
        with (
            pytest.raises(FileNotFoundError) as missing_materialize,
            sources.materialize("opendrive-schema"),
        ):
            pass
        assert SCHEMA_ENTRY_REF in str(missing_materialize.value)

    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path / "empty-cache")
    with pytest.raises(FileNotFoundError) as missing_cache:
        sources.resource("opendrive-schema")
    assert "Missing verified resource" in str(missing_cache.value)
    assert SCHEMA_ENTRY_REF in str(missing_cache.value)
    assert "--only opendrive-schema" in str(missing_cache.value)


def test_opendrive_adapter_cache_verification_failures_name_force_and_selection(
    monkeypatch, stub_opendrive_catalog
):
    class CorruptStore:
        def cached(self, record, *, provenance, authorize):
            raise ResourceVerificationError(f"resource {record.id} digest mismatch")

    monkeypatch.setattr(sources, "_store", lambda: CorruptStore())
    with pytest.raises(ResourceVerificationError) as corrupt:
        sources.resource("opendrive-schema")
    assert "digest mismatch" in str(corrupt.value)
    assert "download_sources.py --force --only opendrive-schema" in str(corrupt.value)
    assert SCHEMA_ENTRY_REF in str(corrupt.value)

    class MissingStore:
        def cached(self, record, *, provenance, authorize):
            return None

    monkeypatch.setattr(sources, "_store", lambda: MissingStore())
    with pytest.raises(FileNotFoundError) as missing:
        sources.resource("opendrive-schema")
    assert "Missing verified resource" in str(missing.value)
    assert SCHEMA_ENTRY_REF in str(missing.value)


def test_opendrive_adapter_cache_root_follows_settings_and_override(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "SETTINGS", CatalogSettings(cache_root=str(tmp_path)))
    monkeypatch.setattr(sources, "CACHE_ROOT", None)
    assert sources.cache_root() == tmp_path
    override = tmp_path / "override"
    monkeypatch.setattr(sources, "CACHE_ROOT", override)
    assert sources.cache_root() == override.absolute()


def test_opendrive_fetch_sources_builds_explicit_policy_and_selection(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    calls = []

    def fake_fetch(self, refs, store, policy, *, refresh=False):
        calls.append((tuple(refs), store, policy, refresh))
        return tuple(SimpleNamespace(record_id=ref) for ref in refs)

    monkeypatch.setattr(Catalog, "fetch", fake_fetch)
    selected = sources.fetch_sources()
    all_refs = tuple(ref for refs in sources.SOURCE_IDS.values() for ref in refs)
    assert [item.record_id for item in selected] == list(all_refs)
    assert len(all_refs) == 14
    refs, store, policy, refresh = calls[-1]
    assert refs == all_refs
    assert refresh is False
    assert isinstance(policy, sources.CatalogResourcePolicy)
    assert policy.store is store
    assert policy.policy.allowed_origins == frozenset({("https", "raw.githubusercontent.com", 443)})
    assert policy.policy.limits.response_bytes == sources._SOURCE_BYTES
    assert store.limits.source_bytes == sources._SOURCE_BYTES

    subset = sources.fetch_sources(only=["opendrive-data"], force=True)
    assert [item.record_id for item in subset] == list(sources.SOURCE_IDS["opendrive-data"])
    refs, _, _, refresh = calls[-1]
    assert refs == sources.SOURCE_IDS["opendrive-data"]
    assert refresh is True

    with pytest.raises(KeyError):
        sources.fetch_sources(only=["missing"])


def test_opendrive_download_cli_prints_verified_records(monkeypatch, capsys):
    calls = []

    def fake_fetch(*, only=None, force=False):
        calls.append((only, force))
        names = only or ["opendrive-schema"]
        return tuple(SimpleNamespace(record_id=f"catalog:test/{name}") for name in names)

    monkeypatch.setattr(download_sources, "fetch_sources", fake_fetch)
    assert download_sources.main(["--only", "opendrive-data", "--force"]) == 0
    assert calls[-1] == (["opendrive-data"], True)
    assert capsys.readouterr().out == "verified: catalog:test/opendrive-data\n"

    assert download_sources.main([]) == 0
    assert calls[-1] == (None, False)
    assert capsys.readouterr().out == "verified: catalog:test/opendrive-schema\n"


def test_opendrive_download_script_runs_as_main(monkeypatch, capsys):
    def fake_fetch(*, only=None, force=False):
        return (SimpleNamespace(record_id="catalog:test/opendrive-schema"),)

    monkeypatch.setattr(sources, "fetch_sources", fake_fetch)
    script = str(Path(download_sources.__file__))
    monkeypatch.setattr(sys, "argv", [script, "--only", "opendrive-schema"])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(script, run_name="__main__")
    assert raised.value.code == 0
    assert capsys.readouterr().out == "verified: catalog:test/opendrive-schema\n"


def test_compile_schema_materializes_variant_entries_with_lax_mode(monkeypatch, tmp_path):
    for name in schemas.ENTRIES.values():
        (tmp_path / name).write_text("<xs:schema/>", encoding="utf-8")
    seen = []
    modes = []

    class FakeSchema:
        @staticmethod
        def compile(path, *, mode):
            seen.append(Path(path))
            modes.append(mode)
            return SimpleNamespace(path=Path(path), mode=mode)

    @contextmanager
    def fake_materialize(name):
        assert name == "opendrive-schema"
        yield tmp_path / "OpenDRIVE_1.4H.xsd"

    monkeypatch.setattr(schemas, "materialize", fake_materialize)
    monkeypatch.setattr(schemas, "Schema", FakeSchema)
    schemas._cached_compile.cache_clear()
    try:
        first = schemas.compile_schema()
        assert schemas.compile_schema() is first
        fresh = schemas.compile_schema(fresh=True)
        assert fresh is not first
        version_15 = schemas.compile_schema("1.5")
        assert schemas.compile_schema("1.5") is version_15
        version_17 = schemas.compile_schema("1.7")
        assert version_17.path == tmp_path / "opendrive_17_core.xsd"
        assert seen == [
            tmp_path / "OpenDRIVE_1.4H.xsd",
            tmp_path / "OpenDRIVE_1.4H.xsd",
            tmp_path / "OpenDRIVE_1.5M.xsd",
            tmp_path / "opendrive_17_core.xsd",
        ]
        assert modes == [schemas.MODE] * 4
        assert schemas.MODE == ParseModes.LAX
        with pytest.raises(KeyError, match="unknown opendrive-schema schema variant"):
            schemas.compile_schema("1.8")
    finally:
        schemas._cached_compile.cache_clear()
