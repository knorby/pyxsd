from io import BytesIO

import pytest

from pyxsd import ValidationError
from pyxsd.dtd.errors import DTDIncompleteError
from pyxsd.dtd.schema import DTDSchema


def test_compiled_schema_exposes_first_effective_lexical_declarations(tmp_path):
    entry = tmp_path / "entry.dtd"
    entry.write_text(
        '<!ENTITY % sub SYSTEM "sub.dtd">%sub;'
        '<!ELEMENT p:doc (q:doc)><!ATTLIST p:doc mode CDATA "on">'
    )
    sub = tmp_path / "sub.dtd"
    sub.write_text('<!ELEMENT q:doc EMPTY><!NOTATION info SYSTEM "not-loaded">')
    schema = DTDSchema.compile(entry)
    schema.require_valid()
    schema.require_valid()
    assert list(schema.elements) == ["q:doc", "p:doc"]
    assert schema.attributes["p:doc", "mode"].default == "on"
    assert schema.entities["parameter", "sub"].system_id == "sub.dtd"
    assert schema.notations["info"].system_id == "not-loaded"
    assert [edge.canonical_uri for edge in schema.dependencies] == [
        path.resolve().as_uri() for path in (entry, sub)
    ]
    assert schema.exclusions == ("proper-group-pe-nesting",)
    assert not hasattr(schema, "root")
    with pytest.raises(TypeError):
        schema.elements["replacement"] = schema.elements["q:doc"]


def test_invalid_semantic_grammar_remains_inspectable():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT doc (x|x)><!ELEMENT x EMPTY>"))
    assert list(schema.elements) == ["doc", "x"]
    with pytest.raises(ValidationError) as raised:
        schema.require_valid()
    assert raised.value.report is schema.report
    assert schema.report.errors[0].code == "dtd-nondeterministic-content"


def test_standalone_compilation_requires_document_supplied_parameter_entity():
    with pytest.raises(DTDIncompleteError):
        DTDSchema.compile(BytesIO(b"%from-document;"))
