"""Tests for this family BPMN renderer.

The offline half builds a synthetic BPMN subset spanning four namespaces so the DI
readers and SVG renderer stay covered when the pinned samples are absent.
The real half parses the bpmn-io samples against the pinned schema and skips
with a setup hint in a clean checkout.
"""

from __future__ import annotations

import runpy
import sys
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from examples.bpmn import download_sources
from examples.bpmn.common import schemas, sources
from examples.bpmn.common.schemas import compile_schema
from examples.bpmn.render_svg import di_edges, di_shapes, main, render_svg

from pyxsd.binding import ParseModes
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

MODEL = "http://www.omg.org/spec/BPMN/20100524/MODEL"
BPMN_DI = "http://www.omg.org/spec/BPMN/20100524/DI"
DC = "http://www.omg.org/spec/DD/20100524/DC"
DD_DI = "http://www.omg.org/spec/DD/20100524/DI"

DC_SCHEMA = f"""\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:dc="{DC}" targetNamespace="{DC}" elementFormDefault="qualified">
  <xs:complexType name="BoundsType">
    <xs:attribute name="x" type="xs:double" use="required"/>
    <xs:attribute name="y" type="xs:double" use="required"/>
    <xs:attribute name="width" type="xs:double"/>
    <xs:attribute name="height" type="xs:double" use="required"/>
  </xs:complexType>
  <xs:element name="Bounds" type="dc:BoundsType"/>
</xs:schema>
"""

DD_DI_SCHEMA = f"""\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:di="{DD_DI}" targetNamespace="{DD_DI}" elementFormDefault="qualified">
  <xs:element name="waypoint">
    <xs:complexType>
      <xs:attribute name="x" type="xs:double"/>
      <xs:attribute name="y" type="xs:double"/>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""

BPMN_DI_SCHEMA = f"""\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:di="{DD_DI}" xmlns:dc="{DC}" xmlns:bpmndi="{BPMN_DI}"
           targetNamespace="{BPMN_DI}" elementFormDefault="qualified">
  <xs:import namespace="{DC}" schemaLocation="dc.xsd"/>
  <xs:import namespace="{DD_DI}" schemaLocation="dd_di.xsd"/>
  <xs:element name="extension">
    <xs:complexType/>
  </xs:element>
  <xs:complexType name="ShapeType">
    <xs:sequence>
      <xs:element ref="bpmndi:extension" minOccurs="0"/>
      <xs:element ref="dc:Bounds" minOccurs="0"/>
    </xs:sequence>
    <xs:attribute name="id" type="xs:string" use="required"/>
    <xs:attribute name="bpmnElement" type="xs:string" use="required"/>
    <xs:attribute name="isHorizontal" type="xs:boolean"/>
  </xs:complexType>
  <xs:element name="BPMNShape" type="bpmndi:ShapeType"/>
  <xs:complexType name="EdgeType">
    <xs:sequence>
      <xs:element ref="di:waypoint" minOccurs="1" maxOccurs="unbounded"/>
    </xs:sequence>
    <xs:attribute name="id" type="xs:string" use="required"/>
    <xs:attribute name="bpmnElement" type="xs:string" use="required"/>
  </xs:complexType>
  <xs:element name="BPMNEdge" type="bpmndi:EdgeType"/>
  <xs:complexType name="PlaneType">
    <xs:sequence>
      <xs:element ref="bpmndi:BPMNShape" minOccurs="0" maxOccurs="unbounded"/>
      <xs:element ref="bpmndi:BPMNEdge" minOccurs="0" maxOccurs="unbounded"/>
    </xs:sequence>
    <xs:attribute name="id" type="xs:string" use="required"/>
    <xs:attribute name="bpmnElement" type="xs:string" use="required"/>
  </xs:complexType>
  <xs:element name="BPMNPlane" type="bpmndi:PlaneType"/>
  <xs:element name="BPMNDiagram">
    <xs:complexType>
      <xs:sequence>
        <xs:element ref="bpmndi:BPMNPlane"/>
      </xs:sequence>
      <xs:attribute name="id" type="xs:string" use="required"/>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""

MODEL_SCHEMA = f"""\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:m="{MODEL}" xmlns:bpmndi="{BPMN_DI}"
           targetNamespace="{MODEL}" elementFormDefault="qualified">
  <xs:import namespace="{BPMN_DI}" schemaLocation="bpmndi.xsd"/>
  <xs:complexType name="FlowNodeType">
    <xs:attribute name="id" type="xs:string"/>
    <xs:attribute name="name" type="xs:string"/>
  </xs:complexType>
  <xs:complexType name="SequenceFlowType">
    <xs:attribute name="id" type="xs:string" use="required"/>
    <xs:attribute name="name" type="xs:string"/>
    <xs:attribute name="sourceRef" type="xs:string"/>
    <xs:attribute name="targetRef" type="xs:string"/>
  </xs:complexType>
  <xs:element name="participant" type="m:FlowNodeType"/>
  <xs:element name="lane" type="m:FlowNodeType"/>
  <xs:element name="subProcess" type="m:FlowNodeType"/>
  <xs:element name="intermediateCatchEvent" type="m:FlowNodeType"/>
  <xs:element name="textAnnotation" type="m:FlowNodeType"/>
  <xs:element name="startEvent" type="m:FlowNodeType"/>
  <xs:element name="endEvent" type="m:FlowNodeType"/>
  <xs:element name="task" type="m:FlowNodeType"/>
  <xs:element name="exclusiveGateway" type="m:FlowNodeType"/>
  <xs:element name="sequenceFlow" type="m:SequenceFlowType"/>
  <xs:element name="process">
    <xs:complexType>
      <xs:sequence>
        <xs:choice minOccurs="0" maxOccurs="unbounded">
          <xs:element ref="m:participant"/>
          <xs:element ref="m:lane"/>
          <xs:element ref="m:subProcess"/>
          <xs:element ref="m:intermediateCatchEvent"/>
          <xs:element ref="m:textAnnotation"/>
          <xs:element ref="m:startEvent"/>
          <xs:element ref="m:endEvent"/>
          <xs:element ref="m:task"/>
          <xs:element ref="m:exclusiveGateway"/>
          <xs:element ref="m:sequenceFlow"/>
        </xs:choice>
      </xs:sequence>
      <xs:attribute name="id" type="xs:string" use="required"/>
      <xs:attribute name="name" type="xs:string"/>
    </xs:complexType>
  </xs:element>
  <xs:element name="definitions">
    <xs:complexType>
      <xs:sequence>
        <xs:element ref="m:process" minOccurs="0"/>
        <xs:element ref="bpmndi:BPMNDiagram" minOccurs="0"/>
      </xs:sequence>
      <xs:attribute name="targetNamespace" type="xs:string"/>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""

INSTANCE = f"""\
<definitions xmlns="{MODEL}" xmlns:bpmndi="{BPMN_DI}" xmlns:dc="{DC}" xmlns:di="{DD_DI}"
             targetNamespace="urn:example:bpmn">
  <process id="proc" name="Order handling">
    <participant id="pool" name="Pool"/>
    <participant id="pool_unnamed"/>
    <lane id="lane" name="Lane"/>
    <startEvent id="start" name="Start"/>
    <task id="task_a" name="Do work"/>
    <exclusiveGateway id="gw" name="OK?"/>
    <task id="task_b" name="Finish &amp; sign off"/>
    <subProcess id="sub" name="Sub process"/>
    <intermediateCatchEvent id="wait" name="Wait"/>
    <textAnnotation id="note" name="Note"/>
    <task name="Anonymous"/>
    <endEvent id="end" name="End"/>
    <sequenceFlow id="f1" name="go" sourceRef="start" targetRef="task_a"/>
    <sequenceFlow id="f2" sourceRef="task_a" targetRef="gw"/>
    <sequenceFlow id="f3" name="yes" sourceRef="gw" targetRef="task_b"/>
    <sequenceFlow id="f4" sourceRef="task_b" targetRef="end"/>
    <sequenceFlow id="f5" name="broken"/>
  </process>
  <bpmndi:BPMNDiagram id="diagram">
    <bpmndi:BPMNPlane id="plane" bpmnElement="proc">
      <bpmndi:BPMNShape id="s-pool" bpmnElement="pool" isHorizontal="true">
        <dc:Bounds x="40" y="30" width="640" height="430"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-pool-unnamed" bpmnElement="pool_unnamed">
        <dc:Bounds x="700" y="30" width="80" height="80"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-lane" bpmnElement="lane" isHorizontal="true">
        <dc:Bounds x="60" y="40" width="560" height="400"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-start" bpmnElement="start">
        <dc:Bounds x="100" y="100" width="36" height="36"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-task-a" bpmnElement="task_a">
        <bpmndi:extension/>
        <dc:Bounds x="200" y="80" width="100" height="80"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-gw" bpmnElement="gw">
        <dc:Bounds x="360" y="95" width="50" height="50"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-task-b" bpmnElement="task_b">
        <dc:Bounds x="200" y="300" width="100" height="80"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-sub" bpmnElement="sub">
        <dc:Bounds x="430" y="260" width="120" height="90"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-wait" bpmnElement="wait">
        <dc:Bounds x="580" y="280" width="36" height="36"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-note" bpmnElement="note">
        <dc:Bounds x="640" y="150" width="60" height="40"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-end" bpmnElement="end">
        <dc:Bounds x="560" y="380" width="36" height="36"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="s-no-bounds" bpmnElement="missing"/>
      <bpmndi:BPMNShape id="s-bad-bounds" bpmnElement="missing">
        <dc:Bounds x="1" y="2" height="3"/>
      </bpmndi:BPMNShape>
      <bpmndi:BPMNEdge id="e1" bpmnElement="f1">
        <di:waypoint x="136" y="118"/>
        <di:waypoint x="200" y="120"/>
      </bpmndi:BPMNEdge>
      <bpmndi:BPMNEdge id="e2" bpmnElement="f2">
        <di:waypoint x="300" y="120"/>
        <di:waypoint x="360" y="120"/>
      </bpmndi:BPMNEdge>
      <bpmndi:BPMNEdge id="e3" bpmnElement="f3">
        <di:waypoint x="385" y="145"/>
        <di:waypoint x="250" y="300"/>
      </bpmndi:BPMNEdge>
      <bpmndi:BPMNEdge id="e4" bpmnElement="f4">
        <di:waypoint x="300" y="340"/>
        <di:waypoint x="560" y="398"/>
      </bpmndi:BPMNEdge>
      <bpmndi:BPMNEdge id="e5" bpmnElement="f5">
        <di:waypoint x="500" y="500"/>
        <di:waypoint y="510"/>
      </bpmndi:BPMNEdge>
    </bpmndi:BPMNPlane>
  </bpmndi:BPMNDiagram>
</definitions>
"""


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory):
    root = tmp_path_factory.mktemp("bpmn-schema")
    for name, text in (
        ("dc.xsd", DC_SCHEMA),
        ("dd_di.xsd", DD_DI_SCHEMA),
        ("bpmndi.xsd", BPMN_DI_SCHEMA),
        ("model.xsd", MODEL_SCHEMA),
    ):
        (root / name).write_text(text, encoding="utf-8")
    schema = Schema.compile(root / "model.xsd", mode=ParseModes.STRICT.replace(namespaces="strict"))
    assert not schema.report.has_errors
    instance = root / "instance.xml"
    instance.write_text(INSTANCE, encoding="utf-8")
    document = schema.parse(instance)
    assert not document.report.has_errors
    return document


def test_di_shapes_classify_by_referenced_element(synthetic):
    shapes = di_shapes(synthetic)
    assert [shape["element_id"] for shape in shapes] == [
        "pool",
        "pool_unnamed",
        "lane",
        "start",
        "task_a",
        "gw",
        "task_b",
        "sub",
        "wait",
        "note",
        "end",
    ]
    assert {shape["element_id"]: shape["kind"] for shape in shapes} == {
        "pool": "participant",
        "pool_unnamed": "participant",
        "lane": "lane",
        "start": "start_event",
        "task_a": "task",
        "gw": "gateway",
        "task_b": "task",
        "sub": "subprocess",
        "wait": "event",
        "note": "other",
        "end": "end_event",
    }


def test_di_shapes_carry_bounds_labels_and_orientation(synthetic):
    shapes = {shape["element_id"]: shape for shape in di_shapes(synthetic)}
    task = shapes["task_a"]
    assert (task["x"], task["y"], task["w"], task["h"]) == (200.0, 80.0, 100.0, 80.0)
    assert task["label"] == "Do work"
    assert task["is_horizontal"] is False
    assert shapes["lane"]["is_horizontal"] is True
    assert shapes["pool_unnamed"]["label"] == ""


def test_di_edges_carry_waypoints_and_semantic_labels(synthetic):
    edges = di_edges(synthetic)
    assert [edge["element_id"] for edge in edges] == ["f1", "f2", "f3", "f4", "f5"]
    assert edges[0]["waypoints"] == [(136.0, 118.0), (200.0, 120.0)]
    assert edges[2]["waypoints"] == [(385.0, 145.0), (250.0, 300.0)]
    # A waypoint missing a coordinate is dropped, not guessed.
    assert edges[4]["waypoints"] == [(500.0, 500.0)]
    assert {edge["element_id"]: edge["label"] for edge in edges} == {
        "f1": "go",
        "f2": "",
        "f3": "yes",
        "f4": "",
        "f5": "broken",
    }


SVG = "{http://www.w3.org/2000/svg}"


def _elements(svg: str, tag: str) -> list:
    return list(ET.fromstring(svg).iter(f"{SVG}{tag}"))


def test_render_svg_draws_each_glyph_and_one_arrowhead(synthetic):
    svg = render_svg(synthetic, width=800)
    assert svg.startswith("<svg ")
    assert svg.count("<marker") == 1
    assert "<defs>" in svg

    tasks = [rect for rect in _elements(svg, "rect") if rect.get("data-kind") == "task"]
    assert len(tasks) == 2
    assert all(rect.get("rx") for rect in tasks)
    assert len(_elements(svg, "polygon")) == 1  # the gateway diamond
    circles = {circle.get("data-kind"): circle for circle in _elements(svg, "circle")}
    assert set(circles) == {"start_event", "end_event", "event"}
    assert float(circles["end_event"].get("stroke-width")) > float(
        circles["start_event"].get("stroke-width")
    )
    rect_kinds = [rect.get("data-kind") for rect in _elements(svg, "rect")]
    assert rect_kinds.count("lane") == 1
    assert rect_kinds.count("participant") == 2
    assert rect_kinds.count("subprocess") == 1
    assert rect_kinds.count("other") == 1
    # Each [+] badge is a small rect with one horizontal and one vertical line.
    assert len(_elements(svg, "line")) == 2
    polylines = _elements(svg, "polyline")
    assert len(polylines) == 4
    assert all(polyline.get("marker-end") == "url(#bpmn-arrow)" for polyline in polylines)
    # The edge whose second waypoint lost its x coordinate is not drawn.
    assert "f5" not in {polyline.get("data-element") for polyline in polylines}


def test_render_svg_writes_labels_and_escapes_text(synthetic):
    svg = render_svg(synthetic, width=800)
    labels = [element.text for element in _elements(svg, "text")]
    assert "Do work" in labels
    assert "OK?" in labels
    assert "Lane" in labels
    assert "Pool" in labels
    assert "Sub process" in labels
    assert "Note" in labels
    assert "go" in labels
    assert "yes" in labels
    assert "Finish &amp; sign off" in svg
    assert "Finish & sign off" not in svg


def test_render_svg_flips_the_bpmn_y_axis(synthetic):
    svg = render_svg(synthetic, width=800)
    by_element = {
        element.get("data-element"): element
        for element in _elements(svg, "rect")
        if element.get("data-element")
    }
    # task_a sits at DI y=80, task_b at y=300: the larger DI y is nearer the
    # SVG top, so task_a's SVG y is the larger of the two.
    assert float(by_element["task_a"].get("y")) > float(by_element["task_b"].get("y"))


def test_render_svg_is_deterministic(synthetic):
    assert render_svg(synthetic, width=800) == render_svg(synthetic, width=800)


def test_render_svg_with_no_di_geometry_is_still_well_formed():
    class _EmptyDocument:
        def to_dict(self):
            return {}

        def xpath(self, *_args, **_kwargs):
            return []

    svg = render_svg(_EmptyDocument(), width=400)
    assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg" width="400"')
    assert ET.fromstring(svg).get("height") == "100"
    assert svg.count("<marker") == 1


BPMN_SCHEMA_COMMIT = "ee4826e5e76c2348a1510ef46a2f4ccd3b080e48"
BPMN_JS_COMMIT = "e7b7435ed60f662b3d80caaefe5dccba5d3a4c75"
BPMN_EXAMPLES_COMMIT = "e6a99f5c6741599476859c65c6c05a17e2186ae5"
BPMN_RESOURCE = "catalog:pyxsd-catalog/resource/"
BPMN_SCHEMA_IDS = {
    "BPMN20.xsd": f"{BPMN_RESOURCE}bpmn-2.0-bpmn20-xsd@{BPMN_SCHEMA_COMMIT}",
    "BPMNDI.xsd": f"{BPMN_RESOURCE}bpmn-2.0-bpmndi-xsd@{BPMN_SCHEMA_COMMIT}",
    "DC.xsd": f"{BPMN_RESOURCE}bpmn-2.0-dc-xsd@{BPMN_SCHEMA_COMMIT}",
    "DI.xsd": f"{BPMN_RESOURCE}bpmn-2.0-di-xsd@{BPMN_SCHEMA_COMMIT}",
    "Semantic.xsd": f"{BPMN_RESOURCE}bpmn-2.0-semantic-xsd@{BPMN_SCHEMA_COMMIT}",
}
BPMN_SCHEMA_HASHES = {
    "BPMN20.xsd": "165ce3c1d9b9bd39ca0e8884cc0fc3ce1940e163d015d9f1c9d910dd3a6a5306",
    "BPMNDI.xsd": "1bfaab6a1e3b4184055100b15d1404e3414601fd47768feb7e932b4cd49fe77f",
    "DC.xsd": "b325cd3c0d03628d5a4e10f78a1e8816b4344a2b35c459b4f5ca1a9c71097590",
    "DI.xsd": "62fa0d89138ac5de62152061be07c899a74e7b983c0486dc6803113e1a5f94a2",
    "Semantic.xsd": "521f69e5a1740a6a9817e213af66546b270e9f00e1a0fb616e7350c8faef83fa",
}
BPMN_SAMPLE_IDS = {
    "nested-subprocesses.bpmn": (
        f"{BPMN_RESOURCE}bpmn-js-nested-subprocesses-bpmn@{BPMN_JS_COMMIT}"
    ),
    "sequence-flows.bpmn": f"{BPMN_RESOURCE}bpmn-js-sequence-flows-bpmn@{BPMN_JS_COMMIT}",
    "simple.bpmn": f"{BPMN_RESOURCE}bpmn-js-simple-bpmn@{BPMN_JS_COMMIT}",
    "starter.bpmn": (f"{BPMN_RESOURCE}bpmn-js-examples-starter-bpmn@{BPMN_EXAMPLES_COMMIT}"),
}
BPMN_SAMPLE_HASHES = {
    "nested-subprocesses.bpmn": "b9227f15acfd06876d9a61488cb2984ba50eb281922ac1ae6b90873fb63c271f",
    "sequence-flows.bpmn": "a7ae766a5a95816bed1691a35106f47a698b8eb2fe5698214a1e7c961d12d5c5",
    "simple.bpmn": "48e0f2877bd5d1e947f424313cf6ad9822fcd852f6bb31ad6d7cda56f7c7546f",
    "starter.bpmn": "985c2c317af60a00b83d62fd218b63e2949b293d612b32c50937cd1304f1aba2",
}
SAMPLE_NAMES = (
    "starter.bpmn",
    "nested-subprocesses.bpmn",
    "simple.bpmn",
    "sequence-flows.bpmn",
)


@pytest.fixture
def synthetic_bpmn_catalog(monkeypatch, tmp_path):
    contents: dict[str, bytes] = {}
    records: dict[str, ResourceRecord] = {}
    for files in sources.SECTION_FILES.values():
        for path, ref in files:
            identity = CatalogId.parse(ref)
            content = f"<verified>{ref}:{path}</verified>".encode()
            record = ResourceRecord(
                identity.namespace,
                identity.name,
                identity.revision,
                sha256=sha256(content).hexdigest(),
                media_type="application/xml",
                url=f"https://raw.githubusercontent.com/example/{identity.name}/{path}",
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
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    store = sources._store()
    for ref, record in records.items():
        store.put(record, ResourceData(record.url, contents[ref]))
    return SimpleNamespace(records=records, contents=contents, root=tmp_path)


def test_bpmn_adapter_materializes_scoped_verified_schema_tree(synthetic_bpmn_catalog):
    with sources.materialize("bpmn-schema") as entry:
        assert entry.name == "BPMN20.xsd"
        root = entry.parent
        assert sorted(path.name for path in root.iterdir()) == sorted(BPMN_SCHEMA_HASHES)
        for path, ref in sources.SECTION_FILES["bpmn-schema"]:
            assert (root / path).read_bytes() == synthetic_bpmn_catalog.contents[ref]
        assert entry.read_bytes() == synthetic_bpmn_catalog.contents[BPMN_SCHEMA_IDS["BPMN20.xsd"]]
    assert not entry.exists()
    assert not root.exists()
    with pytest.raises(KeyError), sources.materialize("missing"):
        pass


def test_bpmn_adapter_resource_samples_and_resolve_sample(synthetic_bpmn_catalog):
    selected = sources.resource("bpmn-schema")
    schema_ref = BPMN_SCHEMA_IDS["BPMN20.xsd"]
    assert str(selected.record_id) == schema_ref
    assert selected.archive is None
    assert selected.digest == synthetic_bpmn_catalog.records[schema_ref].sha256
    assert selected.source_digest == selected.digest
    assert selected.read_bytes() == synthetic_bpmn_catalog.contents[schema_ref]

    sample = sources.resolve_sample("bpmn-data", "starter.bpmn")
    sample_ref = BPMN_SAMPLE_IDS["starter.bpmn"]
    assert str(sample.record_id) == sample_ref
    assert sample.read_bytes() == synthetic_bpmn_catalog.contents[sample_ref]

    corpus = sources.samples("bpmn-data")
    assert [str(item.record_id) for item in corpus] == [
        BPMN_SAMPLE_IDS[name] for name in BPMN_SAMPLE_IDS
    ]
    assert [item.read_bytes() for item in corpus] == [
        synthetic_bpmn_catalog.contents[BPMN_SAMPLE_IDS[name]] for name in BPMN_SAMPLE_IDS
    ]
    assert sources.samples("bpmn-schema") == ()

    with pytest.raises(KeyError):
        sources.samples("missing")
    with pytest.raises(KeyError):
        sources.resource("missing")
    with pytest.raises(KeyError):
        sources.resolve_sample("missing", "BPMN20.xsd")
    with pytest.raises(FileNotFoundError, match="Missing bpmn-data sample") as missing:
        sources.resolve_sample("bpmn-data", "missing.bpmn")
    assert "download_sources.py" in str(missing.value)


@pytest.mark.parametrize(
    "relative",
    [
        "/starter.bpmn",
        "C:/starter.bpmn",
        "C:starter.bpmn",
        "../starter.bpmn",
        "x/../../starter.bpmn",
        "x/../starter.bpmn",
        r"x\starter",
        r"\\server\share\starter.bpmn",
    ],
)
def test_bpmn_resolve_sample_rejects_unsafe_paths(relative):
    with pytest.raises(ValueError, match="sample"):
        sources.resolve_sample("bpmn-data", relative)


@pytest.fixture
def stub_bpmn_catalog(monkeypatch):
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


def test_bpmn_adapter_missing_catalog_and_cache_name_setup(
    monkeypatch, tmp_path, stub_bpmn_catalog
):
    schema_ref = BPMN_SCHEMA_IDS["BPMN20.xsd"]
    with pytest.MonkeyPatch.context() as patch:
        empty = Catalog.discover(installed=False)
        patch.setattr(sources.Catalog, "discover", lambda: empty)
        with pytest.raises(FileNotFoundError) as missing_catalog:
            sources.resource("bpmn-schema")
        assert schema_ref in str(missing_catalog.value)
        assert "examples/bpmn/download_sources.py" in str(missing_catalog.value)
        assert "pyxsd catalog fetch" in str(missing_catalog.value)

        with (
            pytest.raises(FileNotFoundError) as missing_materialize,
            sources.materialize("bpmn-schema"),
        ):
            pass
        assert schema_ref in str(missing_materialize.value)

    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    with pytest.raises(FileNotFoundError) as missing_cache:
        sources.resource("bpmn-schema")
    assert "Missing verified resource" in str(missing_cache.value)
    assert schema_ref in str(missing_cache.value)
    assert "--only bpmn-schema" in str(missing_cache.value)


def test_bpmn_adapter_cache_verification_failures_name_force_and_selection(
    monkeypatch, stub_bpmn_catalog
):
    class CorruptStore:
        def cached(self, record, *, provenance, authorize):
            raise ResourceVerificationError("digest mismatch")

    monkeypatch.setattr(sources, "_store", lambda: CorruptStore())
    schema_ref = BPMN_SCHEMA_IDS["BPMN20.xsd"]
    with pytest.raises(ResourceVerificationError) as corrupt:
        sources.resource("bpmn-schema")
    assert "digest mismatch" in str(corrupt.value)
    assert "download_sources.py --force --only bpmn-schema" in str(corrupt.value)
    assert schema_ref in str(corrupt.value)

    class MissingStore:
        def cached(self, record, *, provenance, authorize):
            return None

    monkeypatch.setattr(sources, "_store", lambda: MissingStore())
    with pytest.raises(FileNotFoundError) as missing:
        sources.resource("bpmn-schema")
    assert "Missing verified resource" in str(missing.value)
    assert schema_ref in str(missing.value)


def test_bpmn_adapter_cache_root_follows_settings_and_override(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "SETTINGS", CatalogSettings(cache_root=str(tmp_path)))
    monkeypatch.setattr(sources, "CACHE_ROOT", None)
    assert sources.cache_root() == tmp_path
    override = tmp_path / "override"
    monkeypatch.setattr(sources, "CACHE_ROOT", override)
    assert sources.cache_root() == override.absolute()


def test_bpmn_fetch_sources_builds_explicit_policy_and_selection(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    calls = []

    def fake_fetch(self, refs, store, policy, *, refresh=False):
        calls.append((tuple(refs), store, policy, refresh))
        return tuple(SimpleNamespace(record_id=ref) for ref in refs)

    monkeypatch.setattr(Catalog, "fetch", fake_fetch)
    selected = sources.fetch_sources()
    all_refs = tuple(ref for refs in sources.SOURCE_IDS.values() for ref in refs)
    assert [item.record_id for item in selected] == list(all_refs)
    refs, store, policy, refresh = calls[-1]
    assert refs == all_refs
    assert refresh is False
    assert isinstance(policy, sources.CatalogResourcePolicy)
    assert policy.store is store
    assert policy.policy.allowed_origins == frozenset({("https", "raw.githubusercontent.com", 443)})
    assert policy.policy.limits.response_bytes == sources._SOURCE_BYTES
    assert store.limits.source_bytes == sources._SOURCE_BYTES

    subset = sources.fetch_sources(only=["bpmn-data"], force=True)
    assert [item.record_id for item in subset] == list(sources.SOURCE_IDS["bpmn-data"])
    refs, _, _, refresh = calls[-1]
    assert refs == sources.SOURCE_IDS["bpmn-data"]
    assert refresh is True

    with pytest.raises(KeyError):
        sources.fetch_sources(only=["missing"])


def test_bpmn_download_cli_prints_verified_records(monkeypatch, capsys):
    calls = []

    def fake_fetch(*, only=None, force=False):
        calls.append((only, force))
        names = only or ["bpmn-schema"]
        return tuple(SimpleNamespace(record_id=f"catalog:test/{name}") for name in names)

    monkeypatch.setattr(download_sources, "fetch_sources", fake_fetch)
    assert download_sources.main(["--only", "bpmn-data", "--force"]) == 0
    assert calls[-1] == (["bpmn-data"], True)
    assert capsys.readouterr().out == "verified: catalog:test/bpmn-data\n"

    assert download_sources.main([]) == 0
    assert calls[-1] == (None, False)
    assert capsys.readouterr().out == "verified: catalog:test/bpmn-schema\n"


def test_bpmn_download_script_runs_as_main(monkeypatch, capsys):
    def fake_fetch(*, only=None, force=False):
        return (SimpleNamespace(record_id="catalog:test/bpmn-schema"),)

    monkeypatch.setattr(sources, "fetch_sources", fake_fetch)
    script = str(Path(download_sources.__file__))
    monkeypatch.setattr(sys, "argv", [script, "--only", "bpmn-schema"])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(script, run_name="__main__")
    assert raised.value.code == 0
    assert capsys.readouterr().out == "verified: catalog:test/bpmn-schema\n"


def test_compile_schema_materializes_entry_with_namespaced_mode(monkeypatch, tmp_path):
    schema_path = tmp_path / "schema.xsd"
    schema_path.write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
        'targetNamespace="urn:example:bpmn" xmlns:t="urn:example:bpmn" '
        'elementFormDefault="qualified">'
        '<xs:element name="item" type="xs:string"/></xs:schema>',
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
        assert seen == ["bpmn-schema", "bpmn-schema"]
        for schema in (compiled, fresh):
            assert schema.mode == ParseModes.NAMESPACED
            assert schema.report.error_count == 0
            assert not schema.report.issues
    finally:
        schemas._cached_compile.cache_clear()


def _bpmn_sources_ready() -> bool:
    try:
        with sources.materialize("bpmn-schema"):
            pass
        sources.samples("bpmn-data")
    except FileNotFoundError:
        return False
    return True


requires_bpmn_sources = pytest.mark.skipif(
    not _bpmn_sources_ready(),
    reason=sources.SETUP_HINT,
)


@pytest.fixture(scope="module")
def real_schema():
    return compile_schema()


@requires_bpmn_sources
def test_bpmn_schema_closure_is_verified_and_scoped():
    selected = sources.resource("bpmn-schema")
    assert str(selected.record_id) == BPMN_SCHEMA_IDS["BPMN20.xsd"]
    assert selected.archive_entry is None
    assert selected.digest == BPMN_SCHEMA_HASHES["BPMN20.xsd"]
    assert selected.source_digest == BPMN_SCHEMA_HASHES["BPMN20.xsd"]
    assert sha256(selected.read_bytes()).hexdigest() == BPMN_SCHEMA_HASHES["BPMN20.xsd"]
    with sources.materialize("bpmn-schema") as path:
        assert path.name == "BPMN20.xsd"
        for name, expected in BPMN_SCHEMA_HASHES.items():
            assert sha256((path.parent / name).read_bytes()).hexdigest() == expected
        compiled = compile_schema(fresh=True)
        assert compiled.report.error_count == 0
        assert not compiled.report.issues
        assert compiled.mode == ParseModes.NAMESPACED
    assert not path.exists()
    assert not path.parent.exists()
    with sources.resolve_sample("bpmn-data", "starter.bpmn").materialize() as sample:
        document = compiled.parse(sample)
        assert document.report.error_count == 0
        assert not document.report.issues
        assert len(di_shapes(document)) == 8
        assert len(di_edges(document)) == 6


@requires_bpmn_sources
def test_bpmn_samples_match_pinned_hashes_and_selection_order():
    assert str(sources.resource("bpmn-data").record_id) == BPMN_SAMPLE_IDS["starter.bpmn"]
    corpus = sources.samples("bpmn-data")
    assert [str(item.record_id) for item in corpus] == [
        BPMN_SAMPLE_IDS[name] for name in BPMN_SAMPLE_IDS
    ]
    assert [item.digest for item in corpus] == [
        BPMN_SAMPLE_HASHES[name] for name in BPMN_SAMPLE_IDS
    ]
    with sources.materialize("bpmn-data") as entry:
        assert entry.name == "starter.bpmn"
        for name, expected in BPMN_SAMPLE_HASHES.items():
            assert sha256((entry.parent / name).read_bytes()).hexdigest() == expected
    for name, expected in BPMN_SAMPLE_HASHES.items():
        selected = sources.resolve_sample("bpmn-data", name)
        assert selected.archive_entry is None
        assert selected.digest == expected
        with selected.materialize() as path:
            assert sha256(path.read_bytes()).hexdigest() == expected


@requires_bpmn_sources
def test_bpmn_fetch_sources_reuses_cache_without_network(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("verified cache reuse must not access the network")

    monkeypatch.setattr(HttpClientTransport, "fetch", no_network)
    selected = sources.fetch_sources()
    assert [str(item.record_id) for item in selected] == [
        ref for refs in sources.SOURCE_IDS.values() for ref in refs
    ]
    assert [sha256(item.read_bytes()).hexdigest() for item in selected] == [
        *BPMN_SCHEMA_HASHES.values(),
        *BPMN_SAMPLE_HASHES.values(),
    ]


@requires_bpmn_sources
def test_real_samples_parse_against_the_pinned_schema(real_schema):
    for name in SAMPLE_NAMES:
        with sources.resolve_sample("bpmn-data", name).materialize() as path:
            document = real_schema.parse(path)
        assert not document.report.has_errors, (name, document.report.issues)


@requires_bpmn_sources
def test_starter_shapes_and_edges_match_the_di(real_schema):
    with sources.resolve_sample("bpmn-data", "starter.bpmn").materialize() as path:
        document = real_schema.parse(path)
    shapes = di_shapes(document)
    assert len(shapes) == 8  # participant, lane, 2 tasks, 2 gateways, 2 events
    assert [shape["kind"] for shape in shapes] == [
        "participant",
        "lane",
        "task",
        "task",
        "start_event",
        "end_event",
        "gateway",
        "gateway",
    ]
    assert next(shape for shape in shapes if shape["kind"] == "lane")["is_horizontal"]
    edges = di_edges(document)
    assert len(edges) == 6
    assert {edge["label"] for edge in edges} >= {"Yes", "No"}


@requires_bpmn_sources
def test_starter_renders_labels_and_is_deterministic(real_schema):
    with sources.resolve_sample("bpmn-data", "starter.bpmn").materialize() as path:
        document = real_schema.parse(path)
    first = render_svg(document)
    assert first == render_svg(document)
    assert first.startswith('<svg xmlns="http://www.w3.org/2000/svg" width="1000"')
    assert first.count("<marker") == 1
    for text in ("Customer", "Scan QR code", "Scan successful?", "Yes", "No"):
        assert text in first
    assert len(_elements(first, "polyline")) == 6
    assert len(_elements(first, "rect")) >= 4
    assert int(ET.fromstring(first).get("height")) > 0


@requires_bpmn_sources
def test_nested_subprocesses_get_the_plus_badge(real_schema):
    with sources.resolve_sample("bpmn-data", "nested-subprocesses.bpmn").materialize() as path:
        document = real_schema.parse(path)
    svg = render_svg(document)
    subprocesses = [
        rect for rect in _elements(svg, "rect") if rect.get("data-kind") == "subprocess"
    ]
    assert len(subprocesses) == 2
    # Each [+] badge is a small rect with one horizontal and one vertical line.
    assert len(_elements(svg, "line")) == 4


@requires_bpmn_sources
def test_cli_writes_svg_and_rejects_invalid_bpmn(tmp_path, capsys):
    output = tmp_path / "starter.svg"
    with sources.resolve_sample("bpmn-data", "starter.bpmn").materialize() as path:
        assert main([str(path), "-o", str(output)]) == 0
    assert output.read_text(encoding="utf-8").startswith("<svg ")
    assert "wrote" in capsys.readouterr().out

    broken = tmp_path / "broken.bpmn"
    broken.write_text("<definitions/>", encoding="utf-8")
    assert main([str(broken), "-o", str(tmp_path / "broken.svg")]) == 1
    assert "validation error" in capsys.readouterr().err
    assert not (tmp_path / "broken.svg").exists()


@requires_bpmn_sources
def test_cli_defaults_to_the_family_out_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "FAMILY_ROOT", tmp_path)
    with sources.materialize("bpmn-data") as path:
        assert main([str(path), "--width", "640"]) == 0
    written = tmp_path / "out" / "starter.svg"
    assert written.read_text(encoding="utf-8").startswith(
        '<svg xmlns="http://www.w3.org/2000/svg" width="640"'
    )


def test_single_schema_family_rejects_variants():
    assert not hasattr(schemas, "ENTRIES")
    with pytest.raises(KeyError, match="single schema entry"):
        compile_schema("1.7")
