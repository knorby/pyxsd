from io import BytesIO, StringIO

import pytest

from pyxsd import Document
from pyxsd.dtd.errors import DTDSyntaxError
from pyxsd.dtd.schema import DTDSchema
from pyxsd.pipeline.errors import CapabilityUnavailable


@pytest.mark.parametrize("stream", [StringIO, lambda text: BytesIO(text.encode("utf-8"))])
def test_lexical_document_preserves_qname_and_internal_declaration_locations(stream):
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT p:root ANY>"))
    document = schema.parse(
        stream(
            '<?xml version="1.0"?>\n<!DOCTYPE p:root [\n<!ELEMENT café EMPTY>\n]>\n'
            "<p:root><!--note--><?test value?><café/></p:root>"
        )
    )
    assert isinstance(document, Document)
    assert document.mode == "application-selected"
    assert document.is_valid
    assert document.root._name_ == "p:root"
    assert [child._name_ for child in document.root._children_][-1] == "café"
    origin = document.declarations.elements["café"].source
    assert (origin.subset, origin.line, origin.column) == ("internal", 3, 16)
    assert document.doctype.has_internal_subset
    expected = "<p:root><!--note--><?test value?><café/></p:root>"
    assert document.to_string() == expected
    output = StringIO()
    document.write(output)
    assert output.getvalue() == expected


def test_reports_and_internal_declarations_are_per_document():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root ANY>"))
    first = schema.parse(StringIO("<!DOCTYPE root [<!ELEMENT child EMPTY>]><root/>"))
    second = schema.parse(StringIO("<root/>"), root="root")
    assert first.report is not second.report
    assert "child" in first.declarations.elements
    assert "child" not in second.declarations.elements
    assert "child" not in schema.elements


def test_malformed_instance_raises_syntax_error():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY>"))
    with pytest.raises(DTDSyntaxError):
        schema.parse(StringIO("<root>"), root="root")


def test_xml_11_rejected():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY>"))
    with pytest.raises(CapabilityUnavailable) as failure:
        schema.parse(StringIO('<?xml version="1.1"?><root/>'), root="root")
    assert failure.value.code == "dtd-xml-1-1-unsupported"


def test_text_stream_is_not_reinterpreted_using_its_encoding_declaration(tmp_path):
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root (#PCDATA)>"))
    document = schema.parse(
        StringIO('<?xml version="1.0" encoding="ISO-8859-1"?><root>é</root>'), root="root"
    )
    assert document.root.text_value() == "é"
    out = tmp_path / "written.xml"
    document.write(out)
    assert out.read_text(encoding="utf-8") == "<root>é</root>"
