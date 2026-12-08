"""Shared fixtures for pipeline tests."""

from __future__ import annotations

import re
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from pyxsd.xdm.nodes import XdmDocument

if TYPE_CHECKING:
    from pyxsd.pipeline import DocumentProvenance, Occurrence, PipelineDocument
    from pyxsd.relaxng import RelaxNGSchema
    from pyxsd.schema import Schema
    from pyxsd.schematron import SchematronSchema


@pytest.fixture
def run_pipeline_guide(tmp_path, monkeypatch):
    """Run the requested marked blocks in separate working directories."""
    guide = Path(__file__).resolve().parents[2] / "docs" / "pipelines.md"

    def run(*names):
        assert guide.is_file(), f"Missing pipeline guide: {guide}"
        blocks = re.findall(
            r"^```python\n# guide-example: ([\w-]+)\n(.*?)^```$",
            guide.read_text(encoding="utf-8"),
            re.MULTILINE | re.DOTALL,
        )
        assert [name for name, _ in blocks] == ["pipeline", "combinators"]
        subjects = {}
        for name in names:
            working_dir = tmp_path / f"guide-{name}"
            working_dir.mkdir()
            namespace = {"outdir": working_dir / "out"}
            with monkeypatch.context() as work:
                work.chdir(working_dir)
                exec(compile(dict(blocks)[name], str(guide), "exec"), namespace)
            subjects[name] = namespace
        return subjects

    return run


@pytest.fixture
def xml_document() -> XdmDocument:
    return XdmDocument.parse(BytesIO(b"<root><item>A</item><item>B</item></root>"))


@pytest.fixture
def memory_provenance() -> Callable[[], DocumentProvenance]:
    from pyxsd.pipeline import DocumentProvenance, SourceRef

    def create() -> DocumentProvenance:
        return DocumentProvenance(SourceRef("memory"))

    return create


@pytest.fixture
def document_from_xml(memory_provenance) -> Callable[[bytes], PipelineDocument]:
    from pyxsd.pipeline import FormatRef, PipelineDocument

    def create(xml: bytes) -> PipelineDocument:
        return PipelineDocument(
            (XdmDocument.parse(BytesIO(xml)),),
            FormatRef("text/xml"),
            provenance=memory_provenance(),
        )

    return create


@pytest.fixture
def source_document(document_from_xml) -> PipelineDocument:
    return document_from_xml(b'<invoice version="1"><amount>2</amount></invoice>')


@pytest.fixture
def invalid_document(document_from_xml) -> PipelineDocument:
    return document_from_xml(b'<invoice version="1"><amount>2</amount><amount>0</amount></invoice>')


@pytest.fixture
def json_payloads(document_from_xml) -> PipelineDocument:
    return document_from_xml(
        b'<root><payload> {"items": [{"n": 3}], "nested": {"a/b~c": 7}} </payload>'
        b'<payload>{"version": 2}</payload><broken>{"version": }</broken></root>'
    )


@pytest.fixture
def valid_occurrence(json_payloads) -> Occurrence:
    from pyxsd.pipeline import XPathSelector

    return XPathSelector("/root/payload[1]/text()").evaluate(json_payloads, action_id="select")[0]


@pytest.fixture
def invalid_json_occurrence(json_payloads) -> Occurrence:
    from pyxsd.pipeline import XPathSelector

    return XPathSelector("/root/broken/text()").evaluate(json_payloads, action_id="select")[0]


@pytest.fixture
def xsd() -> Schema:
    from pyxsd.schema import Schema

    return Schema.compile(
        BytesIO(
            b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
              <xs:element name="invoice">
                <xs:complexType>
                  <xs:sequence>
                    <xs:element name="amount" type="xs:positiveInteger" maxOccurs="unbounded"/>
                  </xs:sequence>
                  <xs:attribute name="version" type="xs:integer" use="required"/>
                </xs:complexType>
              </xs:element>
            </xs:schema>"""
        )
    )


@pytest.fixture
def relaxng() -> RelaxNGSchema:
    from pyxsd.relaxng import RelaxNGSchema

    return RelaxNGSchema.compile(
        BytesIO(
            b"""<element xmlns="http://relaxng.org/ns/structure/1.0"
                         datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"
                         name="invoice">
              <attribute name="version"><data type="integer"/></attribute>
              <oneOrMore><element name="amount"><data type="positiveInteger"/></element></oneOrMore>
            </element>"""
        )
    )


@pytest.fixture
def schematron() -> SchematronSchema:
    from pyxsd.schematron import SchematronSchema

    return SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <phase id="review"><active pattern="amounts"/></phase>
          <pattern id="amounts">
            <rule context="amount">
              <assert test="number(.) > 0">Positive amount required</assert>
              <report test=". = '0'">Zero amount</report>
              <assert test=". != '-1'"/>
              <assert test=". != 'detached'" subject="text()">Text finding</assert>
            </rule>
          </pattern>
        </schema>"""
    )
