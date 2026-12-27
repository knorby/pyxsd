"""CityGML examples: offline subset fixtures plus verified-resource real models.

The synthetic CityGML subset exercises the renderer's contract without any
download: ring extraction from ``lod2Solid``/``boundedBy``, ``xlink:href``
surface members, ``OrientableSurface`` wrappers, ring closure, height
shading, deterministic SVG bytes, and the PNG plot. The verified-resource
tests use the installed catalog cache and skip until the selected resources
are fetched.
"""

from __future__ import annotations

import re
import runpy
import sys
from contextlib import contextmanager
from hashlib import sha256
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from examples.citygml import download_sources, plan_svg, plot_city3d
from examples.citygml.common import schemas, sources
from examples.citygml.common.schemas import compile_schema
from examples.citygml.common.sources import FAMILY_ROOT

from pyxsd import ParseModes, Schema
from pyxsd.catalog import (
    Catalog,
    CatalogId,
    CatalogSettings,
    ResourceRecord,
    ResourceVerificationError,
)
from pyxsd.remote import HttpClientTransport
from pyxsd.resource_policy import ResourceData


def test_cli_defaults_use_the_citygml_family_root():
    assert plan_svg.FAMILY_ROOT == FAMILY_ROOT
    assert plan_svg.OUT_DIR == FAMILY_ROOT / "out"
    assert plan_svg.SAMPLE_SECTION == "citygml-samples"
    assert plan_svg.DEFAULT_SAMPLE == ("citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml")
    assert plot_city3d.DEFAULT_SAMPLE == plan_svg.DEFAULT_SAMPLE
    assert plan_svg.SETUP_HINT == sources.SETUP_HINT
    assert "download_sources.py" in plan_svg.SETUP_HINT


CITYGML_SUBSET_SCHEMA = """<?xml version="1.0" encoding="UTF-8"?>
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:t="urn:example:citygml-subset"
           targetNamespace="urn:example:citygml-subset"
           elementFormDefault="qualified">
  <xs:simpleType name="DoubleList">
    <xs:list itemType="xs:double"/>
  </xs:simpleType>
  <xs:complexType name="LinearRingType">
    <xs:sequence><xs:element name="posList" type="t:DoubleList"/></xs:sequence>
  </xs:complexType>
  <xs:complexType name="RingPropertyType">
    <xs:sequence><xs:element name="LinearRing" type="t:LinearRingType"/></xs:sequence>
  </xs:complexType>
  <xs:complexType name="PolygonType">
    <xs:sequence><xs:element name="exterior" type="t:RingPropertyType"/></xs:sequence>
    <xs:attribute name="id" type="xs:string"/>
  </xs:complexType>
  <xs:complexType name="OrientableSurfaceType">
    <xs:sequence>
      <xs:element name="baseSurface" type="t:SurfacePropertyType" minOccurs="0"/>
    </xs:sequence>
    <xs:attribute name="orientation" type="xs:string"/>
  </xs:complexType>
  <xs:complexType name="SurfacePropertyType">
    <xs:choice minOccurs="0">
      <xs:element name="Polygon" type="t:PolygonType"/>
      <xs:element name="OrientableSurface" type="t:OrientableSurfaceType"/>
    </xs:choice>
    <xs:attribute name="href" type="xs:string"/>
  </xs:complexType>
  <xs:complexType name="CompositeSurfaceType">
    <xs:sequence>
      <xs:element name="surfaceMember" type="t:SurfacePropertyType" maxOccurs="unbounded"/>
    </xs:sequence>
  </xs:complexType>
  <xs:complexType name="SolidType">
    <xs:sequence>
      <xs:element name="exterior">
        <xs:complexType>
          <xs:sequence><xs:element name="CompositeSurface" type="t:CompositeSurfaceType"/></xs:sequence>
        </xs:complexType>
      </xs:element>
    </xs:sequence>
  </xs:complexType>
  <xs:complexType name="SolidPropertyType">
    <xs:sequence><xs:element name="Solid" type="t:SolidType"/></xs:sequence>
  </xs:complexType>
  <xs:complexType name="MultiSurfaceType">
    <xs:sequence>
      <xs:element name="surfaceMember" type="t:SurfacePropertyType" maxOccurs="unbounded"/>
    </xs:sequence>
  </xs:complexType>
  <xs:complexType name="MultiSurfacePropertyType">
    <xs:sequence><xs:element name="MultiSurface" type="t:MultiSurfaceType"/></xs:sequence>
  </xs:complexType>
  <xs:complexType name="WallSurfaceType">
    <xs:sequence><xs:element name="lod2MultiSurface" type="t:MultiSurfacePropertyType"/></xs:sequence>
  </xs:complexType>
  <xs:complexType name="BoundedByType">
    <xs:sequence><xs:element name="WallSurface" type="t:WallSurfaceType"/></xs:sequence>
  </xs:complexType>
  <xs:complexType name="BuildingPartType">
    <xs:sequence>
      <xs:element name="measuredHeight" type="xs:double" minOccurs="0"/>
      <xs:element name="lod2Solid" type="t:SolidPropertyType" minOccurs="0"/>
    </xs:sequence>
    <xs:attribute name="id" type="xs:string"/>
  </xs:complexType>
  <xs:complexType name="BuildingType">
    <xs:sequence>
      <xs:element name="measuredHeight" type="xs:double" minOccurs="0"/>
      <xs:element name="lod2Solid" type="t:SolidPropertyType" minOccurs="0"/>
      <xs:element name="boundedBy" type="t:BoundedByType" minOccurs="0" maxOccurs="unbounded"/>
      <xs:element name="BuildingPart" type="t:BuildingPartType" minOccurs="0"/>
    </xs:sequence>
    <xs:attribute name="id" type="xs:string"/>
  </xs:complexType>
  <xs:element name="CityModel">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="cityObjectMember" minOccurs="0" maxOccurs="unbounded">
          <xs:complexType>
            <xs:sequence><xs:element name="Building" type="t:BuildingType"/></xs:sequence>
          </xs:complexType>
        </xs:element>
      </xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""

CITYGML_SUBSET_INSTANCE = """<?xml version="1.0" encoding="UTF-8"?>
<CityModel xmlns="urn:example:citygml-subset">
  <cityObjectMember>
    <Building id="short">
      <measuredHeight>3.0</measuredHeight>
      <lod2Solid>
        <Solid>
          <exterior>
            <CompositeSurface>
              <surfaceMember>
                <Polygon id="short-roof">
                  <exterior><LinearRing>
                    <posList>0 0 0 4 0 0 4 3 0 0 3 0</posList>
                  </LinearRing></exterior>
                </Polygon>
              </surfaceMember>
              <surfaceMember href="#shared-wall"/>
            </CompositeSurface>
          </exterior>
        </Solid>
      </lod2Solid>
      <boundedBy>
        <WallSurface>
          <lod2MultiSurface>
            <MultiSurface>
              <surfaceMember>
                <Polygon id="shared-wall">
                  <exterior><LinearRing>
                    <posList>0 0 0 0 3 0 0 3 3 0 0 3</posList>
                  </LinearRing></exterior>
                </Polygon>
              </surfaceMember>
            </MultiSurface>
          </lod2MultiSurface>
        </WallSurface>
      </boundedBy>
    </Building>
  </cityObjectMember>
  <cityObjectMember>
    <Building id="tall">
      <measuredHeight>12.0</measuredHeight>
      <lod2Solid>
        <Solid>
          <exterior>
            <CompositeSurface>
              <surfaceMember>
                <OrientableSurface orientation="-">
                  <baseSurface href="#tall-roof"/>
                </OrientableSurface>
              </surfaceMember>
            </CompositeSurface>
          </exterior>
        </Solid>
      </lod2Solid>
      <boundedBy>
        <WallSurface>
          <lod2MultiSurface>
            <MultiSurface>
              <surfaceMember>
                <Polygon id="tall-roof">
                  <exterior><LinearRing>
                    <posList>6 0 0 10 0 0 10 4 0 6 4 0 6 0 0</posList>
                  </LinearRing></exterior>
                </Polygon>
              </surfaceMember>
            </MultiSurface>
          </lod2MultiSurface>
        </WallSurface>
      </boundedBy>
    </Building>
  </cityObjectMember>
</CityModel>
"""

EMPTY_INSTANCE = (
    '<?xml version="1.0" encoding="UTF-8"?><CityModel xmlns="urn:example:citygml-subset"/>'
)

#: The OGC example models ship inside the CityGML schema archive.
LOD2_SAMPLE = "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml"
LOD1_SAMPLE = "citygml/examples/2.0/building/Building_LOD1-EPSG25832.gml"
GARAGE_SAMPLE = "citygml/examples/2.0/building/Building_and_garage_LOD2-EPSG25832.gml"


def _sources_skip_reason() -> str | None:
    for name in ("citygml-schema", "citygml-samples"):
        reason = sources.readiness_error(name)
        if reason is not None:
            return reason
    try:
        with sources.materialize("citygml-schema"):
            pass
        sources.resolve_sample("citygml-samples", LOD2_SAMPLE)
    except (FileNotFoundError, ResourceVerificationError) as exc:
        return str(exc)
    return None


_SKIP_REASON = _sources_skip_reason()

requires_cache = pytest.mark.skipif(
    _SKIP_REASON is not None, reason=_SKIP_REASON or sources.SETUP_HINT
)


@pytest.fixture(scope="module")
def subset_schema():
    return Schema.compile(StringIO(CITYGML_SUBSET_SCHEMA), mode=ParseModes.NAMESPACED)


@pytest.fixture(scope="module")
def subset_document(subset_schema):
    return subset_schema.parse(StringIO(CITYGML_SUBSET_INSTANCE))


@pytest.fixture(scope="module")
def citygml_schema():
    return compile_schema()


def _polygon_tags(svg: str) -> list[str]:
    return re.findall(r"<polygon\b[^>]*/>", svg)


def _point_count(tag: str) -> int:
    points = re.search(r'points="([^"]*)"', tag)
    assert points is not None
    return len(points.group(1).split())


def test_collect_buildings_rings_heights_and_references(subset_document):
    buildings = plan_svg.collect_buildings(subset_document)
    assert [building["id"] for building in buildings] == ["short", "tall"]
    assert [building["measured_height"] for building in buildings] == [3.0, 12.0]

    short, tall = buildings
    # Two surfaces: the inline roof plus the xlink-referenced wall.
    assert len(short["rings"]) == 2
    # One surface behind an OrientableSurface/baseSurface xlink chain.
    assert len(tall["rings"]) == 1

    for building in buildings:
        for ring in building["rings"]:
            assert len(ring) >= 4
            assert ring[0] == ring[-1], "rings must be closed"
            assert all(isinstance(value, float) for point in ring for value in point)


def test_collect_buildings_includes_building_parts(subset_schema):
    instance = """<?xml version="1.0" encoding="UTF-8"?>
<CityModel xmlns="urn:example:citygml-subset">
  <cityObjectMember>
    <Building id="host">
      <measuredHeight>5.0</measuredHeight>
      <BuildingPart id="annex"><measuredHeight>2.0</measuredHeight></BuildingPart>
    </Building>
  </cityObjectMember>
</CityModel>
"""
    document = subset_schema.parse(StringIO(instance))
    buildings = plan_svg.collect_buildings(document)
    assert [building["id"] for building in buildings] == ["host", "annex"]
    assert buildings[1]["measured_height"] == 2.0
    assert buildings[1]["rings"] == []  # no solid, no boundedBy geometry


def test_render_plan_draws_one_closed_polygon_per_surface(subset_document):
    svg = plan_svg.render_plan(subset_document)
    assert svg.startswith("<svg")
    assert 'fill="#f8fafc"' in svg
    tags = _polygon_tags(svg)
    assert len(tags) == 3
    assert all(_point_count(tag) >= 4 for tag in tags)
    assert all('stroke="#000000"' in tag for tag in tags)
    assert svg == plan_svg.render_plan(subset_document)
    assert svg == plan_svg.render_plan(subset_document, width=900)


def test_render_plan_shades_by_measured_height(subset_document):
    svg = plan_svg.render_plan(subset_document)
    fills: dict[str, set[str]] = {}
    for tag in _polygon_tags(svg):
        building = re.search(r'data-building="([^"]+)"', tag)
        fill = re.search(r'fill="([^"]+)"', tag)
        assert building is not None and fill is not None
        fills.setdefault(building.group(1), set()).add(fill.group(1))
    assert len(fills["short"]) == 1
    assert len(fills["tall"]) == 1
    assert fills["short"] != fills["tall"]


def test_render_plan_without_geometry_is_empty_but_valid(subset_schema):
    document = subset_schema.parse(StringIO(EMPTY_INSTANCE))
    svg = plan_svg.render_plan(document)
    assert "<svg" in svg
    assert "no building geometry" in svg
    assert "<polygon" not in svg


def test_plot_city_3d_writes_png(tmp_path, subset_document):
    pytest.importorskip("matplotlib")
    dest = tmp_path / "city3d.png"
    written = plot_city3d.plot_city_3d(subset_document, dest)
    assert written == dest
    assert dest.stat().st_size > 0
    assert dest.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@requires_cache
def test_scripts_run_from_the_command_line(tmp_path):
    svg_path = tmp_path / "plan.svg"
    with sources.resolve_sample("citygml-samples", LOD2_SAMPLE).materialize() as sample:
        assert plan_svg.main([str(sample), "-o", str(svg_path)]) == 0
    assert svg_path.read_text(encoding="utf-8").startswith("<svg")

    pytest.importorskip("matplotlib")
    png_path = tmp_path / "city3d.png"
    with sources.resolve_sample("citygml-samples", LOD2_SAMPLE).materialize() as sample:
        assert plot_city3d.main([str(sample), "-o", str(png_path)]) == 0
    assert png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_missing_sample_reports_setup_hint(tmp_path, capsys):
    missing = tmp_path / "absent.gml"
    assert plan_svg.main([str(missing)]) == 2
    assert "download_sources.py" in capsys.readouterr().err
    assert plot_city3d.main([str(missing)]) == 2
    assert "download_sources.py" in capsys.readouterr().err


def test_plan_cli_default_sample_uses_verified_selection(monkeypatch, tmp_path, subset_schema):
    sample = tmp_path / "lod2.gml"
    sample.write_text(CITYGML_SUBSET_INSTANCE, encoding="utf-8")
    requested = []

    @contextmanager
    def materialize():
        yield sample

    class Selected:
        def materialize(self):
            return materialize()

    def resolve(section, relative):
        requested.append((section, relative))
        return Selected()

    monkeypatch.setattr(plan_svg, "resolve_sample", resolve)
    monkeypatch.setattr(schemas, "compile_schema", lambda variant=None, fresh=False: subset_schema)
    monkeypatch.setattr(plan_svg, "OUT_DIR", tmp_path / "out")
    assert plan_svg.main([]) == 0
    assert requested == [("citygml-samples", LOD2_SAMPLE)]
    output = tmp_path / "out" / "citygml-plan.svg"
    assert output.read_text(encoding="utf-8").startswith("<svg")


def test_plan_cli_default_sample_missing_sources_names_setup(monkeypatch, capsys):
    def missing(section, relative):
        raise FileNotFoundError("hidden cache path")

    monkeypatch.setattr(plan_svg, "resolve_sample", missing)
    assert plan_svg.main([]) == 2
    error = capsys.readouterr().err
    assert LOD2_SAMPLE in error
    assert "download_sources.py" in error
    assert "hidden cache path" not in error


def test_plot_cli_default_sample_uses_verified_selection(monkeypatch, tmp_path, subset_schema):
    sample = tmp_path / "lod2.gml"
    sample.write_text(CITYGML_SUBSET_INSTANCE, encoding="utf-8")
    requested = []

    @contextmanager
    def materialize():
        yield sample

    class Selected:
        def materialize(self):
            return materialize()

    def resolve(section, relative):
        requested.append((section, relative))
        return Selected()

    def fake_plot(document, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"\x89PNG\r\n\x1a\nplot")
        return destination

    monkeypatch.setattr(plot_city3d, "resolve_sample", resolve)
    monkeypatch.setattr(schemas, "compile_schema", lambda variant=None, fresh=False: subset_schema)
    monkeypatch.setattr(plot_city3d, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(plot_city3d, "plot_city_3d", fake_plot)
    assert plot_city3d.main([]) == 0
    assert requested == [("citygml-samples", LOD2_SAMPLE)]
    output = tmp_path / "out" / "citygml-city3d.png"
    assert output.read_bytes().startswith(b"\x89PNG")


def test_plot_cli_default_sample_missing_sources_names_setup(monkeypatch, capsys):
    def missing(section, relative):
        raise FileNotFoundError("hidden cache path")

    monkeypatch.setattr(plot_city3d, "resolve_sample", missing)
    assert plot_city3d.main([]) == 2
    error = capsys.readouterr().err
    assert LOD2_SAMPLE in error
    assert "download_sources.py" in error
    assert "hidden cache path" not in error


def test_cli_explicit_sample_path_renders(monkeypatch, tmp_path, subset_schema, capsys):
    sample = tmp_path / "model.gml"
    sample.write_text(CITYGML_SUBSET_INSTANCE, encoding="utf-8")

    def fake_plot(document, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"\x89PNG\r\n\x1a\nplot")
        return destination

    monkeypatch.setattr(schemas, "compile_schema", lambda variant=None, fresh=False: subset_schema)
    monkeypatch.setattr(plot_city3d, "plot_city_3d", fake_plot)
    svg = tmp_path / "plan.svg"
    png = tmp_path / "city3d.png"
    assert plan_svg.main([str(sample), "-o", str(svg)]) == 0
    assert svg.read_text(encoding="utf-8").startswith("<svg")
    assert plot_city3d.main([str(sample), "-o", str(png)]) == 0
    assert png.read_bytes().startswith(b"\x89PNG")
    output = capsys.readouterr().out
    assert f"wrote {svg}" in output
    assert f"wrote {png}" in output


ARCHIVE_SHA = "bc716b2578c16fde3de96587c8b0ff9302bb10ca244b384535a4bec4af587e62"
ARCHIVE_REVISION = "2012-03-09"
GML_REVISION = "2026-11-03"
CITYGML_RESOURCE = "catalog:pyxsd-catalog/resource/"
SCHEMA_ENTRY_REF = f"{CITYGML_RESOURCE}citygml-2.0-building-xsd@{ARCHIVE_REVISION}"
SCHEMA_ENTRY_SHA = "906c8f7ed29ed6352b8d1372661a80de113794c938c4a0865ef2d7bdb38e7d15"
SAMPLE_IDS = {
    "citygml/examples/2.0/building/Building_LOD0-EPSG25832.gml": (
        f"{CITYGML_RESOURCE}citygml-2.0-building-lod0-gml@{ARCHIVE_REVISION}"
    ),
    "citygml/examples/2.0/building/Building_LOD1-EPSG25832.gml": (
        f"{CITYGML_RESOURCE}citygml-2.0-building-lod1-gml@{ARCHIVE_REVISION}"
    ),
    "citygml/examples/2.0/building/Building_LOD1-LocalEngineeringCRS.gml": (
        f"{CITYGML_RESOURCE}citygml-2.0-building-lod1-local-crs-gml@{ARCHIVE_REVISION}"
    ),
    "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml": (
        f"{CITYGML_RESOURCE}citygml-2.0-building-lod2-gml@{ARCHIVE_REVISION}"
    ),
    "citygml/examples/2.0/building/Building_LOD3-EPSG25832.gml": (
        f"{CITYGML_RESOURCE}citygml-2.0-building-lod3-gml@{ARCHIVE_REVISION}"
    ),
    "citygml/examples/2.0/building/Building_LOD4-EPSG25832.gml": (
        f"{CITYGML_RESOURCE}citygml-2.0-building-lod4-gml@{ARCHIVE_REVISION}"
    ),
    "citygml/examples/2.0/building/Building_and_garage_LOD2-EPSG25832.gml": (
        f"{CITYGML_RESOURCE}citygml-2.0-building-garage-lod2-gml@{ARCHIVE_REVISION}"
    ),
}
SAMPLE_HASHES = {
    "citygml/examples/2.0/building/Building_LOD0-EPSG25832.gml": (
        "8d45fd65c0ddfc5ca881fffe659b3f757ee0608cea62eb73ccfa9addac6ba36f"
    ),
    "citygml/examples/2.0/building/Building_LOD1-EPSG25832.gml": (
        "bf4f91103557beab233fcc0dfc60646ced90e45f28108a508e8ce1116c084e40"
    ),
    "citygml/examples/2.0/building/Building_LOD1-LocalEngineeringCRS.gml": (
        "7dd55005787996074333a90a6e6a49a66fb43332a988a93be8bfc9804c35813e"
    ),
    "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml": (
        "dab44af4b1b2bab21ac2607a7e7feb65fa99d23bdd6a7e3ca82e5d24257075d0"
    ),
    "citygml/examples/2.0/building/Building_LOD3-EPSG25832.gml": (
        "fe3b5532aca74c5d5b35554a74ba531f66efcfa7d96f9b6957ba7d0db5befc70"
    ),
    "citygml/examples/2.0/building/Building_LOD4-EPSG25832.gml": (
        "04886c93d4a194c78b164c877c8b8b7b0ce8b9dbf691f7a077d2861d78376171"
    ),
    "citygml/examples/2.0/building/Building_and_garage_LOD2-EPSG25832.gml": (
        "2c7e9c228ecc2b6549c7dd655289b7239fdb15e1e95ad49db6a757742e271f0a"
    ),
}
LOCALIZED_HASHES = {
    "citygml/building/2.0/building.xsd": (
        "9029cfa95feba1b0f1a3864b2dce01d4ec1ffd86e18e0e9568ca952413a3cea3"
    ),
    "citygml/2.0/cityGMLBase.xsd": (
        "a58762b0322219e8472a08fe4a13a1974b5721f4d8440231566258e9749c132a"
    ),
    "gml/3.1.1/base/gmlBase.xsd": (
        "18d72ccfb120687e5f0e6d7ac5bfba9be8c4e03caa2f7382649767632bf35fe0"
    ),
    "gml/3.1.1/base/gml.xsd": ("b7fcaf63660b8f9505c383edaf7ed4aa25d0750129eeb3819e1654dd996ff755"),
    "election/external/xAL.xsd": (
        "cc8353e803f2ccb594cea247b00935477d672f2c5b5affc95a04cb3721a50f0e"
    ),
    "2001/xml.xsd": "7faa8628e7d603d183e9352f1760b45827bc9e91d58f32b328131d71a3a07591",
    "gml/3.1.1/smil/smil20.xsd": (
        "ff715da429363f53d52bb88e6ed4e136bac8dd755e14d582c56adb001769a802"
    ),
}
LOCALIZE_CATALOG = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog" prefer="public">'
    b'<uri name="http://schemas.opengis.net/gml/3.1.1/base/gml.xsd"'
    b' uri="catalog:pyxsd-catalog/resource/citygml-gml-gml-xsd@2026-11-03"/>'
    b'<uri name="http://example.invalid/unselected.xsd"'
    b' uri="catalog:pyxsd-catalog/resource/missing@1"/>'
    b"</catalog>"
)


@requires_cache
def test_real_lod2_building_geometry(citygml_schema):
    with sources.resolve_sample("citygml-samples", LOD2_SAMPLE).materialize() as sample:
        document = citygml_schema.parse(sample)
    buildings = plan_svg.collect_buildings(document)
    assert len(buildings) >= 1
    building = buildings[0]
    assert len(building["rings"]) >= 6
    assert building["measured_height"] == pytest.approx(5.0)
    assert all(ring[0] == ring[-1] for ring in building["rings"])


@requires_cache
def test_real_lod2_known_schema_findings(citygml_schema):
    """Stock GML 3.1.1 closure findings, plus the instance's three errors.

    GML declares the global ``uom`` attribute after the types that reference
    it, and those types also declare a local attribute of that name.  The
    two declarations are distinct components, so ``gml:uom`` resolves and no
    ``unknown-attributeRef`` is reported.
    """
    with sources.resolve_sample("citygml-samples", LOD2_SAMPLE).materialize() as sample:
        report = citygml_schema.parse(sample).report
    assert report.error_count <= 30
    codes = {issue.code for issue in report.issues}
    assert {"particle-restriction", "order"} <= codes
    assert "unknown-attributeRef" not in codes


@requires_cache
def test_real_legacy_substitution_heads_resolve():
    """Legacy mode resolves CityGML's prefixed heads and keeps both members."""
    with sources.materialize("citygml-schema") as schema_path:
        schema = Schema.compile(schema_path, mode=ParseModes.STRICT)
        codes = {issue.code for issue in schema.report.errors}
        assert "unknown-substitution-head" not in codes
        assert "circular-substitution-group" not in codes
        assert schema.report.error_count <= 22
        with sources.resolve_sample("citygml-samples", LOD2_SAMPLE).materialize() as sample:
            document = schema.parse(sample)
    members = [
        child
        for child in document.root._children_
        if getattr(child, "_name_", None) == "cityObjectMember"
    ]
    assert len(members) == 2


@requires_cache
def test_real_lod1_building_geometry(citygml_schema):
    with sources.resolve_sample("citygml-samples", LOD1_SAMPLE).materialize() as sample:
        document = citygml_schema.parse(sample)
    buildings = plan_svg.collect_buildings(document)
    assert len(buildings) >= 1
    assert len(buildings[0]["rings"]) >= 6
    assert buildings[0]["measured_height"] == pytest.approx(5.0)
    assert "<polygon" in plan_svg.render_plan(document)


@requires_cache
def test_real_garage_model_lists_building_part(citygml_schema):
    with sources.resolve_sample("citygml-samples", GARAGE_SAMPLE).materialize() as sample:
        document = citygml_schema.parse(sample)
    buildings = plan_svg.collect_buildings(document)
    assert len(buildings) == 2
    assert buildings[1]["measured_height"] == pytest.approx(2.5)
    assert sum(len(building["rings"]) for building in buildings) >= 12


@requires_cache
def test_real_model_renders_svg_and_png(citygml_schema, tmp_path):
    with sources.resolve_sample("citygml-samples", LOD2_SAMPLE).materialize() as sample:
        document = citygml_schema.parse(sample)
    svg = plan_svg.render_plan(document)
    assert "<svg" in svg
    assert "<polygon" in svg
    assert svg == plan_svg.render_plan(document)

    pytest.importorskip("matplotlib")
    dest = tmp_path / "lod2.png"
    plot_city3d.plot_city_3d(document, dest)
    assert dest.stat().st_size > 0


def test_sample_paths_are_ascii():
    """CI runs under LC_ALL=C on Linux; sample paths must stay ASCII."""
    for path in (LOD2_SAMPLE, LOD1_SAMPLE, GARAGE_SAMPLE, *sources.SECTION_ENTRIES.values()):
        assert Path(path).as_posix().isascii()


class _CityGmlFakeStore:
    def __init__(self, present: set[str]) -> None:
        self.present = present
        self.puts: list[tuple[object, object, object, bool]] = []

    def contains(self, record):
        return str(record.id) in self.present

    def put(self, record, data, *, provenance, refresh=False):
        self.puts.append((record, data, provenance, refresh))
        self.present.add(str(record.id))
        return SimpleNamespace(record_id=record.id)

    def cached(self, record, *, provenance, authorize):
        return SimpleNamespace(record_id=record.id)


OASIS_URL = "https://example.invalid/components/citygml/catalog.xml"
OASIS_BYTES = b"<catalog/>"


class _StubCatalog:
    def __init__(self, records):
        self.records = records

    def get(self, ref):
        return self.records[ref]


@pytest.fixture
def citygml_catalog_records(monkeypatch):
    record = ResourceRecord(
        "pyxsd-catalog",
        "citygml-oasis-catalog",
        "1",
        sha256=sha256(OASIS_BYTES).hexdigest(),
        media_type="application/xml",
        url=OASIS_URL,
    )

    def stub(ref):
        identity = CatalogId.parse(ref)
        return ResourceRecord(
            identity.namespace,
            identity.name,
            identity.revision,
            sha256="0" * 64,
            media_type="application/xml",
            url=f"https://example.invalid/{identity.name}",
        )

    records = {
        ref: stub(ref)
        for ref in (*sources.SOURCE_IDS["citygml-schema"], *sources.SOURCE_IDS["citygml-samples"])
    }
    records[sources.OASIS_CATALOG_ID] = record
    facade = type(
        "_Facade",
        (),
        {"discover": staticmethod(lambda *args, **kwargs: _StubCatalog(records))},
    )
    monkeypatch.setattr(sources, "Catalog", facade)
    return records


def test_citygml_readiness_reports_the_oasis_publication_gate(monkeypatch, citygml_catalog_records):
    monkeypatch.setattr(
        sources,
        "_store",
        lambda: _CityGmlFakeStore(set(sources.SOURCE_IDS["citygml-schema"])),
    )
    missing = sources.missing_resources("citygml-schema")
    assert missing == (sources.OASIS_CATALOG_ID,)
    reason = sources.readiness_error("citygml-schema")
    assert reason is not None
    assert sources.OASIS_CATALOG_ID in reason
    assert "unpublished before the pyxsd-catalog component publication commit" in reason
    assert sources.COMPONENT_ROOT_ENV in reason
    monkeypatch.setattr(
        sources,
        "_store",
        lambda: _CityGmlFakeStore(
            {*sources.SOURCE_IDS["citygml-schema"], sources.OASIS_CATALOG_ID}
        ),
    )
    assert sources.readiness_error("citygml-schema") is None
    assert sources.missing_resources("citygml-schema") == ()
    with pytest.raises(KeyError):
        sources.missing_resources("missing")


def test_citygml_readiness_handles_samples_and_non_oasis_gaps(monkeypatch, citygml_catalog_records):
    sample_ids = sources.SOURCE_IDS["citygml-samples"]
    monkeypatch.setattr(sources, "_store", lambda: _CityGmlFakeStore(set(sample_ids)))
    assert sources.missing_resources("citygml-samples") == ()
    assert sources.readiness_error("citygml-samples") is None

    schema_ids = sources.SOURCE_IDS["citygml-schema"]
    missing_xsd = schema_ids[0]
    present = {*schema_ids, sources.OASIS_CATALOG_ID} - {missing_xsd}
    monkeypatch.setattr(sources, "_store", lambda: _CityGmlFakeStore(present))
    assert sources.missing_resources("citygml-schema") == (missing_xsd,)
    reason = sources.readiness_error("citygml-schema")
    assert reason is not None
    assert missing_xsd in reason
    assert sources.OASIS_PUBLICATION_GATE not in reason


def test_citygml_missing_resources_without_installed_catalog(monkeypatch):
    empty = Catalog.load([])
    monkeypatch.setattr(
        sources, "Catalog", type("_Facade", (), {"discover": staticmethod(lambda: empty)})
    )
    monkeypatch.setattr(sources, "_store", lambda: _CityGmlFakeStore(set()))
    missing = sources.missing_resources("citygml-schema")
    assert missing == (
        *sources.SOURCE_IDS["citygml-schema"],
        sources.OASIS_CATALOG_ID,
    )


def test_citygml_oasis_view_reports_the_publication_gate(monkeypatch, citygml_catalog_records):
    class MissingStore:
        def cached(self, record, *, provenance, authorize):
            return None

    record = citygml_catalog_records[sources.OASIS_CATALOG_ID]
    monkeypatch.setattr(sources, "_store", lambda: MissingStore())
    with pytest.raises(FileNotFoundError) as missing:
        sources._view(record, "citygml-schema")
    reason = str(missing.value)
    assert f"Missing verified resource {sources.OASIS_CATALOG_ID}" in reason
    assert sources.OASIS_PUBLICATION_GATE in reason
    assert "--only citygml-schema" in reason


def test_citygml_component_hook_reports_missing_checkout_and_bytes(
    tmp_path, monkeypatch, citygml_catalog_records
):
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path / "cache")
    monkeypatch.delenv(sources.COMPONENT_ROOT_ENV, raising=False)
    with pytest.raises(FileNotFoundError, match="component publication commit") as unset:
        sources.component_path()
    assert sources.COMPONENT_ROOT_ENV in str(unset.value)
    with pytest.raises(FileNotFoundError, match="Missing catalog component") as missing:
        sources.component_path(tmp_path)
    assert "components/citygml/catalog.xml" in str(missing.value)
    bad = tmp_path / "bad"
    (bad / "components" / "citygml").mkdir(parents=True)
    (bad / "components" / "citygml" / "catalog.xml").write_bytes(b"<not-the-pin/>")
    with pytest.raises(sources.ResourceVerificationError):
        sources.seed_component(component_root=bad)


def test_citygml_seed_component_verifies_and_stores_checkout_bytes(
    tmp_path, monkeypatch, citygml_catalog_records
):
    checkout = tmp_path / "pyxsd-catalog"
    component = checkout / "components" / "citygml" / "catalog.xml"
    component.parent.mkdir(parents=True)
    component.write_bytes(OASIS_BYTES)
    record = citygml_catalog_records[sources.OASIS_CATALOG_ID]
    store = _CityGmlFakeStore(set())
    monkeypatch.setattr(sources, "_store", lambda: store)
    view = sources.seed_component(component_root=checkout, refresh=True)
    assert str(view.record_id) == sources.OASIS_CATALOG_ID
    assert len(store.puts) == 1
    stored_record, data, provenance, refresh = store.puts[0]
    assert stored_record.id == record.id
    assert data.source_id == record.url
    assert data.content == b"<catalog/>"
    assert provenance == record.provenance
    assert refresh is True


def test_citygml_fetch_sources_uses_component_hook_and_reports_publication_gate(
    tmp_path, monkeypatch
):
    checkout = tmp_path / "pyxsd-catalog"
    checkout.mkdir()
    monkeypatch.setenv(sources.COMPONENT_ROOT_ENV, str(checkout))
    calls = []

    def fake_fetch(self, refs, store, policy, *, refresh=False):
        calls.append((tuple(refs), store, policy, refresh))
        return tuple(SimpleNamespace(record_id=ref) for ref in refs)

    seeded = SimpleNamespace(record_id=sources.OASIS_CATALOG_ID)
    seen = []

    def fake_seed(*, component_root=None, refresh=False):
        seen.append((component_root, refresh))
        return seeded

    monkeypatch.setattr(Catalog, "fetch", fake_fetch)
    monkeypatch.setattr(sources, "seed_component", fake_seed)
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path / "cache")
    selected = sources.fetch_sources(only=["citygml-schema"], force=True)
    expected = (*sources.SOURCE_IDS["citygml-schema"], sources.OASIS_CATALOG_ID)
    assert [item.record_id for item in selected] == list(expected)
    assert calls[-1][0] == sources.SOURCE_IDS["citygml-schema"]
    assert calls[-1][3] is True
    assert seen == [(checkout, True)]

    monkeypatch.delenv(sources.COMPONENT_ROOT_ENV)
    seen.clear()

    def fake_fetch_failure(self, refs, store, policy, *, refresh=False):
        if sources.OASIS_CATALOG_ID in refs:
            raise sources.ResourcePolicyError(
                "the remote resource 'https://example.invalid/components/citygml/catalog.xml' "
                "returned status 404"
            )
        return tuple(SimpleNamespace(record_id=ref) for ref in refs)

    monkeypatch.setattr(Catalog, "fetch", fake_fetch_failure)
    with pytest.raises(FileNotFoundError) as gated:
        sources.fetch_sources(only=["citygml-schema"])
    assert "unpublished before the pyxsd-catalog component publication commit" in str(gated.value)
    assert sources.OASIS_CATALOG_ID in str(gated.value)

    def fake_unrelated(self, refs, store, policy, *, refresh=False):
        raise sources.ResourcePolicyError("unrelated remote failure")

    monkeypatch.setattr(Catalog, "fetch", fake_unrelated)
    with pytest.raises(sources.ResourcePolicyError, match="unrelated remote failure"):
        sources.fetch_sources(only=["citygml-schema"])


@pytest.fixture
def synthetic_citygml_catalog(monkeypatch, tmp_path):
    contents: dict[str, bytes] = {}
    records: dict[str, ResourceRecord] = {}
    paths = {ref: path for files in sources.SECTION_FILES.values() for path, ref in files}
    for ref in sorted({ref for refs in sources.SOURCE_IDS.values() for ref in refs}):
        identity = CatalogId.parse(ref)
        content = f"<verified>{ref}:{paths[ref]}</verified>".encode()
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
    catalog_path = tmp_path / "citygml-catalog.xml"
    catalog_path.write_bytes(LOCALIZE_CATALOG)
    identity = CatalogId.parse(sources.OASIS_CATALOG_ID)
    catalog_record = ResourceRecord(
        identity.namespace,
        identity.name,
        identity.revision,
        sha256=sha256(LOCALIZE_CATALOG).hexdigest(),
        media_type="application/xml",
        path=str(catalog_path),
    )
    records[sources.OASIS_CATALOG_ID] = catalog_record
    contents[sources.OASIS_CATALOG_ID] = LOCALIZE_CATALOG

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
        if record.url is not None:
            store.put(record, ResourceData(record.url, contents[ref]))
    return SimpleNamespace(records=records, contents=contents, catalog=catalog, root=tmp_path)


def test_citygml_adapter_materializes_scoped_verified_tree(synthetic_citygml_catalog):
    entry_rel = Path(sources.SECTION_ENTRIES["citygml-schema"])
    with sources.materialize("citygml-schema") as entry:
        root = entry.parents[len(entry_rel.parts) - 1]
        assert entry == root / entry_rel
        assert entry.name == "building.xsd"
        for relative, ref in sources.SECTION_FILES["citygml-schema"]:
            assert (root / relative).read_bytes() == synthetic_citygml_catalog.contents[ref]
        assert entry.read_bytes() == synthetic_citygml_catalog.contents[SCHEMA_ENTRY_REF]
    assert not entry.exists()
    assert not root.exists()

    sample_entry_rel = Path(sources.SECTION_ENTRIES["citygml-samples"])
    with sources.materialize("citygml-samples") as sample_entry:
        sample_root = sample_entry.parents[len(sample_entry_rel.parts) - 1]
        for relative, ref in sources.SECTION_FILES["citygml-samples"]:
            assert (sample_root / relative).read_bytes() == synthetic_citygml_catalog.contents[ref]
    assert not sample_entry.exists()
    assert not sample_root.exists()
    with pytest.raises(KeyError), sources.materialize("missing"):
        pass


def test_citygml_adapter_resource_samples_and_resolve_sample(synthetic_citygml_catalog):
    selected = sources.resource("citygml-schema")
    assert str(selected.record_id) == SCHEMA_ENTRY_REF
    assert selected.archive is None
    assert selected.digest == synthetic_citygml_catalog.records[SCHEMA_ENTRY_REF].sha256
    assert selected.read_bytes() == synthetic_citygml_catalog.contents[SCHEMA_ENTRY_REF]

    default_sample = sources.resource("citygml-samples")
    assert str(default_sample.record_id) == SAMPLE_IDS[LOD2_SAMPLE]
    assert (
        default_sample.read_bytes() == synthetic_citygml_catalog.contents[SAMPLE_IDS[LOD2_SAMPLE]]
    )

    sample = sources.resolve_sample("citygml-samples", GARAGE_SAMPLE)
    assert str(sample.record_id) == SAMPLE_IDS[GARAGE_SAMPLE]
    assert sample.read_bytes() == synthetic_citygml_catalog.contents[SAMPLE_IDS[GARAGE_SAMPLE]]

    corpus = sources.samples("citygml-samples")
    assert [str(item.record_id) for item in corpus] == [SAMPLE_IDS[path] for path in SAMPLE_IDS]
    assert [item.read_bytes() for item in corpus] == [
        synthetic_citygml_catalog.contents[SAMPLE_IDS[path]] for path in SAMPLE_IDS
    ]
    assert sources.samples("citygml-schema") == ()

    with pytest.raises(KeyError):
        sources.samples("missing")
    with pytest.raises(KeyError):
        sources.resource("missing")
    with pytest.raises(KeyError):
        sources.resolve_sample("missing", LOD2_SAMPLE)
    with pytest.raises(FileNotFoundError, match="Missing citygml-samples sample") as missing:
        sources.resolve_sample("citygml-samples", "citygml/examples/2.0/building/missing.gml")
    assert "download_sources.py" in str(missing.value)


def test_citygml_localize_uses_oasis_mapping_and_leaves_unknown_urls(synthetic_citygml_catalog):
    root = synthetic_citygml_catalog.root / "tree"
    schema_dir = root / "citygml" / "2.0"
    schema_dir.mkdir(parents=True)
    schema = schema_dir / "cityGMLBase.xsd"
    schema.write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:import namespace="urn:gml" '
        'schemaLocation="http://schemas.opengis.net/gml/3.1.1/base/gml.xsd"/>'
        '<xs:import namespace="urn:unselected" '
        'schemaLocation="http://example.invalid/unselected.xsd"/>'
        '<xs:import namespace="urn:other" '
        'schemaLocation="http://example.invalid/other.xsd"/>'
        "</xs:schema>",
        encoding="utf-8",
    )
    (root / "gml" / "3.1.1" / "base").mkdir(parents=True)
    (root / "gml" / "3.1.1" / "base" / "gml.xsd").write_text("<xs:schema/>", encoding="utf-8")
    untouched = root / "untouched.xsd"
    untouched.write_text(
        '<xs:schema schemaLocation="http://example.invalid/other.xsd"/>',
        encoding="utf-8",
    )
    sources._localize(root, synthetic_citygml_catalog.catalog)
    rewritten = schema.read_text(encoding="utf-8")
    assert 'schemaLocation="../../gml/3.1.1/base/gml.xsd"' in rewritten
    assert 'schemaLocation="http://example.invalid/unselected.xsd"' in rewritten
    assert 'schemaLocation="http://example.invalid/other.xsd"' in rewritten
    assert untouched.read_text(encoding="utf-8") == (
        '<xs:schema schemaLocation="http://example.invalid/other.xsd"/>'
    )


@pytest.mark.parametrize(
    "relative",
    [
        "/citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml",
        "C:/citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml",
        "C:citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml",
        "../Building_LOD2-EPSG25832.gml",
        "x/../../Building_LOD2-EPSG25832.gml",
        "x/../Building_LOD2-EPSG25832.gml",
        r"x\Building_LOD2-EPSG25832.gml",
        r"\\server\share\Building_LOD2-EPSG25832.gml",
    ],
)
def test_citygml_resolve_sample_rejects_unsafe_paths(relative):
    with pytest.raises(ValueError, match="sample"):
        sources.resolve_sample("citygml-samples", relative)


def test_citygml_adapter_missing_catalog_and_cache_name_setup(
    monkeypatch, tmp_path, citygml_catalog_records
):
    with pytest.MonkeyPatch.context() as patch:
        empty = Catalog.discover(installed=False)
        patch.setattr(sources.Catalog, "discover", lambda: empty)
        with pytest.raises(FileNotFoundError) as missing_catalog:
            sources.resource("citygml-schema")
        assert SCHEMA_ENTRY_REF in str(missing_catalog.value)
        assert "examples/citygml/download_sources.py" in str(missing_catalog.value)
        assert "pyxsd catalog fetch" in str(missing_catalog.value)
        with (
            pytest.raises(FileNotFoundError) as missing_materialize,
            sources.materialize("citygml-schema"),
        ):
            pass
        assert SCHEMA_ENTRY_REF in str(missing_materialize.value)

    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path / "empty-cache")
    with pytest.raises(FileNotFoundError) as missing_cache:
        sources.resource("citygml-schema")
    assert "Missing verified resource" in str(missing_cache.value)
    assert SCHEMA_ENTRY_REF in str(missing_cache.value)
    assert "--only citygml-schema" in str(missing_cache.value)


def test_citygml_adapter_cache_verification_failures_name_force_and_selection(
    monkeypatch, citygml_catalog_records
):
    class CorruptStore:
        def cached(self, record, *, provenance, authorize):
            raise ResourceVerificationError(f"resource {record.id} digest mismatch")

    monkeypatch.setattr(sources, "_store", lambda: CorruptStore())
    with pytest.raises(ResourceVerificationError) as corrupt:
        sources.resource("citygml-schema")
    assert "digest mismatch" in str(corrupt.value)
    assert "download_sources.py --force --only citygml-schema" in str(corrupt.value)
    assert SCHEMA_ENTRY_REF in str(corrupt.value)

    class MissingStore:
        def cached(self, record, *, provenance, authorize):
            return None

    monkeypatch.setattr(sources, "_store", lambda: MissingStore())
    with pytest.raises(FileNotFoundError) as missing:
        sources.resource("citygml-schema")
    assert "Missing verified resource" in str(missing.value)
    assert SCHEMA_ENTRY_REF in str(missing.value)


def test_citygml_adapter_cache_root_follows_settings_and_override(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "SETTINGS", CatalogSettings(cache_root=str(tmp_path)))
    monkeypatch.setattr(sources, "CACHE_ROOT", None)
    assert sources.cache_root() == tmp_path
    override = tmp_path / "override"
    monkeypatch.setattr(sources, "CACHE_ROOT", override)
    assert sources.cache_root() == override.absolute()


def test_citygml_fetch_sources_builds_explicit_policy_and_selection(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    calls = []

    def fake_fetch(self, refs, store, policy, *, refresh=False):
        calls.append((tuple(refs), store, policy, refresh))
        return tuple(SimpleNamespace(record_id=ref) for ref in refs)

    monkeypatch.setattr(Catalog, "fetch", fake_fetch)
    selected = sources.fetch_sources()
    all_refs = tuple(ref for refs in sources.SOURCE_IDS.values() for ref in refs)
    schema_refs = (*all_refs, sources.OASIS_CATALOG_ID)
    assert [item.record_id for item in selected] == list(schema_refs)
    assert len(all_refs) == 61
    refs, store, policy, refresh = calls[-1]
    assert refs == schema_refs
    assert refresh is False
    assert isinstance(policy, sources.CatalogResourcePolicy)
    assert policy.store is store
    assert policy.policy.allowed_origins == frozenset(
        {
            ("https", "schemas.opengis.net", 443),
            ("https", "www.w3.org", 443),
            ("https", "docs.oasis-open.org", 443),
            ("https", "raw.githubusercontent.com", 443),
        }
    )
    assert policy.policy.limits.response_bytes == sources._SOURCE_BYTES
    assert store.limits.source_bytes == sources._SOURCE_BYTES

    subset = sources.fetch_sources(only=["citygml-samples"], force=True)
    assert [item.record_id for item in subset] == list(sources.SOURCE_IDS["citygml-samples"])
    refs, _, _, refresh = calls[-1]
    assert refs == sources.SOURCE_IDS["citygml-samples"]
    assert refresh is True

    with pytest.raises(KeyError):
        sources.fetch_sources(only=["missing"])


def test_citygml_download_cli_prints_verified_records(monkeypatch, capsys):
    calls = []

    def fake_fetch(*, only=None, force=False, component_root=None):
        calls.append((only, force, component_root))
        names = only or ["citygml-schema"]
        return tuple(SimpleNamespace(record_id=f"catalog:test/{name}") for name in names)

    monkeypatch.setattr(download_sources, "fetch_sources", fake_fetch)
    assert download_sources.main(["--only", "citygml-samples", "--force"]) == 0
    assert calls[-1] == (["citygml-samples"], True, None)
    assert capsys.readouterr().out == "verified: catalog:test/citygml-samples\n"

    assert download_sources.main([]) == 0
    assert calls[-1] == (None, False, None)
    assert capsys.readouterr().out == "verified: catalog:test/citygml-schema\n"

    root = Path("/tmp/checkout")
    assert download_sources.main(["--component-root", str(root)]) == 0
    assert calls[-1] == (None, False, root)
    capsys.readouterr()


def test_citygml_download_script_runs_as_main(monkeypatch, capsys):
    def fake_fetch(*, only=None, force=False, component_root=None):
        return (SimpleNamespace(record_id="catalog:test/citygml-schema"),)

    monkeypatch.setattr(sources, "fetch_sources", fake_fetch)
    script = str(Path(download_sources.__file__))
    monkeypatch.setattr(sys, "argv", [script, "--only", "citygml-schema"])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(script, run_name="__main__")
    assert raised.value.code == 0
    assert capsys.readouterr().out == "verified: catalog:test/citygml-schema\n"


def test_compile_schema_materializes_entry_with_namespaced_mode(monkeypatch, tmp_path):
    schema_path = tmp_path / "schema.xsd"
    schema_path.write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
        'targetNamespace="urn:example:citygml" xmlns:t="urn:example:citygml" '
        'elementFormDefault="qualified">'
        '<xs:element name="CityModel" type="xs:string"/></xs:schema>',
        encoding="utf-8",
    )
    seen = []

    @contextmanager
    def fake_materialize(name):
        seen.append(name)
        yield schema_path

    monkeypatch.setattr(schemas, "materialize", fake_materialize)
    schemas._cached_compile.cache_clear()
    try:
        compiled = schemas.compile_schema()
        assert schemas.compile_schema() is compiled
        fresh = schemas.compile_schema(fresh=True)
        assert fresh is not compiled
        assert seen == ["citygml-schema", "citygml-schema"]
        for schema in (compiled, fresh):
            assert schema.mode == ParseModes.NAMESPACED
            assert schema.report.error_count == 0
            assert not schema.report.issues
    finally:
        schemas._cached_compile.cache_clear()


@requires_cache
def test_citygml_schema_closure_is_verified_localized_and_scoped():
    selected = sources.resource("citygml-schema")
    assert str(selected.record_id) == SCHEMA_ENTRY_REF
    assert selected.archive_entry == "citygml/building/2.0/building.xsd"
    assert selected.digest == SCHEMA_ENTRY_SHA
    assert selected.source_digest == ARCHIVE_SHA
    assert sha256(selected.read_bytes()).hexdigest() == SCHEMA_ENTRY_SHA
    entry_rel = Path(sources.SECTION_ENTRIES["citygml-schema"])
    with sources.materialize("citygml-schema") as path:
        root = path.parents[len(entry_rel.parts) - 1]
        assert path == root / entry_rel
        for relative, expected in LOCALIZED_HASHES.items():
            assert sha256((root / relative).read_bytes()).hexdigest() == expected
        base = (root / "citygml/2.0/cityGMLBase.xsd").read_text(encoding="utf-8")
        assert 'schemaLocation="../../gml/3.1.1/base/gml.xsd"' in base
        assert 'schemaLocation="../../election/external/xAL.xsd"' in base
        building = (root / "citygml/building/2.0/building.xsd").read_text(encoding="utf-8")
        assert 'schemaLocation="../../../gml/3.1.1/base/gml.xsd"' in building
        assert 'schemaLocation="../../../citygml/2.0/cityGMLBase.xsd"' in building
        compiled = compile_schema(fresh=True)
        assert compiled.mode == ParseModes.NAMESPACED
        assert compiled.report.error_count <= 22
        with sources.resolve_sample("citygml-samples", LOD2_SAMPLE).materialize() as sample:
            document = compiled.parse(sample)
            assert document.report.error_count <= 30
            assert len(plan_svg.collect_buildings(document)) >= 1
    assert not path.exists()
    assert not root.exists()


@requires_cache
def test_citygml_samples_match_pinned_hashes_and_selection_order():
    assert str(sources.resource("citygml-samples").record_id) == SAMPLE_IDS[LOD2_SAMPLE]
    corpus = sources.samples("citygml-samples")
    assert [str(item.record_id) for item in corpus] == [SAMPLE_IDS[path] for path in SAMPLE_IDS]
    assert [item.digest for item in corpus] == [SAMPLE_HASHES[path] for path in SAMPLE_IDS]
    for path, expected in SAMPLE_HASHES.items():
        selected = sources.resolve_sample("citygml-samples", path)
        assert selected.archive_entry == path
        assert selected.digest == expected
        assert selected.source_digest == ARCHIVE_SHA
        assert sha256(selected.read_bytes()).hexdigest() == expected
    entry_rel = Path(sources.SECTION_ENTRIES["citygml-samples"])
    with sources.materialize("citygml-samples") as entry:
        root = entry.parents[len(entry_rel.parts) - 1]
        assert entry == root / entry_rel
        for path, expected in SAMPLE_HASHES.items():
            assert sha256((root / path).read_bytes()).hexdigest() == expected
    assert not entry.exists()
    assert not root.exists()


@requires_cache
def test_citygml_fetch_sources_reuses_cache_without_network(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("verified cache reuse must not access the network")

    monkeypatch.setattr(HttpClientTransport, "fetch", no_network)
    selected = sources.fetch_sources()
    all_refs = tuple(ref for refs in sources.SOURCE_IDS.values() for ref in refs)
    assert [str(item.record_id) for item in selected] == list(all_refs)
    for item in selected:
        assert sha256(item.read_bytes()).hexdigest() == item.digest
    sample_views = {str(item.record_id): item for item in selected}
    for path, expected in SAMPLE_HASHES.items():
        assert sample_views[SAMPLE_IDS[path]].digest == expected
    assert sample_views[SCHEMA_ENTRY_REF].digest == SCHEMA_ENTRY_SHA
    assert sample_views[f"{CITYGML_RESOURCE}citygml-w3c-xlink-xsd@{GML_REVISION}"].digest == (
        "c3dbbaa28b884377ecd4a6c49d1f12566d8227cb0dce8ced10c0f66f8fa266e3"
    )


def test_single_schema_family_rejects_variants():
    from examples.citygml.common import schemas

    assert not hasattr(schemas, "ENTRIES")
    with pytest.raises(KeyError, match="single schema entry"):
        compile_schema("1.7")
