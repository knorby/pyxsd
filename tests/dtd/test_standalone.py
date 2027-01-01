from io import BytesIO

import pytest

from pyxsd.dtd.errors import DTDIncompleteError, DTDSyntaxError
from pyxsd.dtd.schema import DTDSchema


@pytest.fixture(params=["selected", "declared"])
def check(request, tmp_path):
    def parse(grammar, body, *, standalone="yes", internal="", encoding="utf-8"):
        dtd = tmp_path / "schema.dtd"
        dtd.write_text(grammar)
        xml = (
            f'<?xml version="1.0" encoding="{encoding}" standalone="{standalone}"?>'
            f'<!DOCTYPE r SYSTEM "{dtd}" [{internal}]>{body}'
        )
        source = BytesIO(xml.encode(encoding))
        if request.param == "selected":
            return DTDSchema.compile(dtd).parse(source)
        from pyxsd.dtd.api import validate

        return validate(source)

    return parse


def test_standalone_defaults_and_element_whitespace(check):
    grammar = '<!ELEMENT r (a)><!ELEMENT a EMPTY><!ATTLIST r color CDATA #FIXED "yellow">'
    doc = check(grammar, "<r><a/> </r>")
    assert {issue.code for issue in doc.report} == {
        "dtd-standalone-default",
        "dtd-standalone-whitespace",
    }
    assert check(grammar, "<r><a/> </r>", standalone="no").is_valid
    assert check(grammar, '<r color="yellow"><a/></r>').is_valid
    assert check(grammar, "<r><a/></r>", internal='<!ATTLIST r color CDATA "red">').is_valid


@pytest.mark.parametrize(
    ("literal", "changed"),
    [
        ("one two", False),
        ("one&#32;two", False),
        ("one\ttwo", False),
        ("one&amp;two", False),
        (" one  two ", True),
        ("one &space;two", True),
        ("one&space;two", False),
        (" this&#x0d;&#x0a; also\t gets&#x20; normalized ", True),
    ],
)
def test_external_tokenized_normalization(check, literal, changed):
    doc = check(
        "<!ELEMENT r EMPTY><!ATTLIST r a NMTOKENS #IMPLIED>",
        f'<r a="{literal}"/>',
        internal='<!ENTITY space " ">',
    )
    assert ("dtd-standalone-normalization" in {i.code for i in doc.report}) is changed


def test_standalone_encoding_and_id(check):
    grammar = "<!ELEMENT r EMPTY><!ATTLIST r id ID #IMPLIED>"
    doc = check(grammar, '<r id=" é "/>', encoding="utf-16")
    assert doc.report.issues[0].code == "dtd-standalone-normalization"
    assert check(grammar, '<r id=" a "/>', internal="<!ATTLIST r id ID #IMPLIED>").is_valid


def test_external_entity_in_standalone_is_not_well_formed(check):
    grammar = '<!ELEMENT r ANY><!ENTITY e "hello">'
    with pytest.raises(DTDSyntaxError):
        check(grammar, "<r>&e;</r>")
    assert check(grammar, "<r>&e;</r>", standalone="no").is_valid


def test_internal_parameter_entity_is_external_markup(check):
    doc = check(
        "<!ELEMENT r EMPTY>",
        "<r/>",
        internal="""<!ENTITY % attr '<!ATTLIST r a CDATA "default">'>%attr;""",
    )
    assert doc.report.issues[0].code == "dtd-standalone-default"


def test_text_declaration_does_not_reset_standalone(check):
    doc = check(
        '<?xml version="1.0" encoding="UTF-8"?><!ELEMENT r EMPTY><!ATTLIST r a CDATA "foo">', "<r/>"
    )
    assert doc.report.issues[0].code == "dtd-standalone-default"


def test_entity_markup_without_tokenized_attributes_needs_no_literal(check):
    assert check(
        "<!ELEMENT r ANY><!ELEMENT a EMPTY><!ATTLIST a v CDATA #IMPLIED>",
        "<r>&item;</r>",
        internal="""<!ENTITY item '<a v="foo"/>'>""",
    ).is_valid
    with pytest.raises(DTDIncompleteError, match="literal"):
        check(
            "<!ELEMENT r ANY><!ELEMENT a EMPTY><!ATTLIST a v NMTOKEN #IMPLIED>",
            "<r>&item;</r>",
            internal="""<!ENTITY item '<a v=" foo "/>'>""",
        )
