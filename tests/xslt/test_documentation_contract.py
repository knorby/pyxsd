"""Executable examples for the XSLT document API."""

import io
from decimal import Decimal
from pathlib import Path

import pytest
from tests.xslt.support import stylesheet

from pyxsd.schemaless import JsonDocument, SchemalessDocument, TypePolicy, from_json
from pyxsd.xslt import ResultShapeError, XsltProcessor


def test_one_invocation_returns_xml_and_native_json_without_writing(tmp_path: Path) -> None:
    source = from_json('{"amount": 0.125}')
    body = """
        <xsl:template name="main">
            <xsl:result-document href="data.json" method="json">
                <xsl:sequence select="map{'amount': ?amount}"/>
            </xsl:result-document>
            <report><xsl:value-of select="?amount"/></report>
        </xsl:template>
    """
    sheet = XsltProcessor().compile(io.BytesIO(stylesheet(body)))
    result = sheet.transform(
        global_context_item=source.to_xdm(),
        initial_template="main",
        output_uri=(tmp_path / "report.xml").as_uri(),
        delivery="document",
    )

    xml = result.to_document(None)
    json_uri = (tmp_path / "data.json").as_uri()
    data = result.to_json_document(uri=json_uri)

    assert isinstance(xml, SchemalessDocument)
    assert xml.schema is None
    assert xml.to_xdm().root_element.string_value == "0.125"
    assert xml.is_valid and not xml.report.issues
    assert isinstance(data, JsonDocument)
    assert data.source == json_uri
    assert data.types == TypePolicy.native()
    assert type(data.value_at("/amount")) is Decimal
    assert data.value_at("/amount") == Decimal("0.125")
    assert data.is_valid and not data.report.issues
    with pytest.raises(ResultShapeError, match="XdmNode"):
        result.to_json_document()
    assert not list(tmp_path.iterdir())
