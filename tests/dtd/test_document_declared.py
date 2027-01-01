from io import StringIO

import pytest

from pyxsd.dtd.errors import DTDIncompleteError, DTDInputError, DTDSyntaxError
from pyxsd.dtd.schema import DTDSchema
from pyxsd.pipeline import CapabilityUnavailable


def test_declared_requires_doctype_and_well_formed_xml():
    from pyxsd.dtd.api import validate

    with pytest.raises(DTDInputError) as caught:
        validate(StringIO("<r/>"))
    assert caught.value.code == "dtd-doctype-required"
    with pytest.raises(CapabilityUnavailable) as unsupported:
        validate(StringIO('<?xml version="1.1"?><!DOCTYPE r><r/>'))
    assert unsupported.value.code == "dtd-xml-1-1-unsupported"
    with pytest.raises(DTDSyntaxError):
        validate(StringIO("<!DOCTYPE r><r>"))
    assert not validate(StringIO("<!DOCTYPE r><r/>")).is_valid


def test_internal_only_and_document_identity():
    from pyxsd.dtd.api import validate

    dtd = "<!DOCTYPE r [<!ELEMENT r ANY><!ATTLIST r id ID #IMPLIED ref IDREF #IMPLIED>]>"
    doc = validate(StringIO(dtd + '<r ref="x"><r id="x"/></r>'))
    assert doc.is_valid
    assert doc.mode == doc.report.metadata["dtd_mode"] == "document-declared"
    assert doc.exclusions == ("proper-group-pe-nesting",)
    assert not doc.declarations.dependencies
    assert validate(StringIO(dtd + '<r ref="x"/>')).report.issues[0].code == "dtd-idref-unresolved"
    assert validate(StringIO(dtd + "<s/>")).report.issues[0].code == "dtd-root-mismatch"


def test_external_context_per_document(tmp_path):
    from pyxsd.dtd.api import validate

    grammar = tmp_path / "schema.dtd"
    grammar.write_text('%element;<!ATTLIST r a CDATA "external" b CDATA "&text;">')
    with pytest.raises(DTDIncompleteError):
        DTDSchema.compile(grammar)
    path = tmp_path / "doc.xml"
    for value in ("one", "two"):
        path.write_text(
            f'<!DOCTYPE r SYSTEM "schema.dtd" [<!ENTITY % element "<!ELEMENT r EMPTY>">'
            f'<!ENTITY text "{value}"><!ATTLIST r a CDATA "internal">]><r/>'
        )
        doc = validate(path)
        assert doc.is_valid
        assert [a.value for a in doc.attribute_values] == ["internal", value]
        assert doc.declarations.dependencies[0].reference.role == "external-subset"


@pytest.mark.parametrize(
    "grammar",
    [
        '<!ENTITY % e ">"><!ELEMENT doc (#PCDATA) %e;',
        '<!ENTITY % e "(#PCDATA)>"><!ELEMENT doc %e;',
        '<!ENTITY % a "<!ELEMENT doc (a"><!ENTITY % b "b)>">%a;%b;',
    ],
)
def test_split_declarations_are_grammar_errors(tmp_path, grammar):
    from pyxsd.dtd.api import validate

    path = tmp_path / "doc.xml"
    path.write_text('<!DOCTYPE doc SYSTEM "doc.dtd"><doc/>')
    dtd = tmp_path / "doc.dtd"
    dtd.write_text(grammar)
    for result in (validate(path), DTDSchema.compile(dtd)):
        assert "dtd-declaration-pe-nesting" in {i.code for i in result.report}
