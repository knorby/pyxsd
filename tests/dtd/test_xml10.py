"""Local counterparts for XMLTS cases that exercise Expat boundaries."""

from io import BytesIO, StringIO

import pytest

from pyxsd.dtd.api import validate
from pyxsd.dtd.errors import DTDIncompleteError, DTDSyntaxError
from pyxsd.dtd.schema import DTDSchema


def test_fifth_edition_names_are_lexical_and_distinct():
    name = "\U0001d032"
    xml = f"""<!DOCTYPE {name} [
        <?\u0140 target?>
        <!ELEMENT {name} (\u02fe)>
        <!ELEMENT \u02fe (#PCDATA)>
        <!ATTLIST \u02fe \u02feattr CDATA #IMPLIED>
        <!ENTITY Name\u02fe "ok">
        ]><{name}><\u02fe \u02feattr="\u02fe">&Name\u02fe;{name}<?_\u203f text?></\u02fe></{name}>"""
    result = validate(StringIO(xml))
    assert result.is_valid
    assert result.doctype.name == name
    assert result.declarations.elements[name].content.children[0].name == "\u02fe"
    assert ("general", "Name\u02fe") in result.declarations.entities
    assert (
        result.to_string()
        == f'<{name}><\u02fe \u02feattr="\u02fe">ok{name}<?_\u203f text?></\u02fe></{name}>'
    )
    with pytest.raises(DTDSyntaxError):
        validate(StringIO(xml.replace(f"</{name}>", "</\u02fe>")))


def test_fifth_edition_names_in_entity_replacement_markup():
    doc = validate(StringIO('<!DOCTYPE r [<!ELEMENT r ANY><!ENTITY e "<&#x309a;/>">]><r>&e;</r>'))
    assert not doc.is_valid
    assert "\u309a" in doc.to_string()
    assert doc.declarations.entities["general", "e"].value == "<\u309a/>"


def test_unicode_references_in_attribute_and_replacement_text():
    doc = validate(
        StringIO("""<!DOCTYPE r [
        <!ELEMENT r ANY><!ELEMENT 雪 EMPTY><!ATTLIST r a CDATA #IMPLIED>
        <!ENTITY é "text"><!ENTITY x "<雪/>&é;">]><r a="&é;"><!--雪-->&x;</r>""")
    )
    assert doc.is_valid
    assert doc.declarations.entities["general", "x"].value == "<雪/>&é;"
    assert doc.to_string() == '<r a="text"><!--雪--><雪/>text</r>'
    with pytest.raises(DTDSyntaxError):
        validate(StringIO("<\u0300/>"))


@pytest.mark.parametrize(("name", "other"), [("é", "ä"), ("雪", "林")])
def test_expat_alias_capacity_is_explicit(monkeypatch, name, other):
    from pyxsd.dtd import names

    monkeypatch.setattr(names, "_LEADING", ("À",))
    monkeypatch.setattr(names, "_IDEOGRAPHS", range(0x4E00, 0x4E01))
    with pytest.raises(DTDIncompleteError, match="capacity"):
        validate(StringIO(f"<!DOCTYPE {name} [<!ELEMENT {other} EMPTY>]><{name}/>"))


def test_ascii_replacement_tag_needs_no_alias():
    doc = validate(StringIO("""<!DOCTYPE r [<!ELEMENT r ANY><!ENTITY e "<r/>">]><r>&e;é</r>"""))
    assert doc.is_valid and doc.to_string() == "<r><r/>é</r>"


def test_identifiers_are_literals_even_when_they_resemble_references():
    doc = validate(
        StringIO("""<!DOCTYPE r SYSTEM "assets/&é;.dtd" [
        <!NOTATION fmt SYSTEM "assets/&é;&#65;.fmt">
        <!ENTITY data SYSTEM "assets/&é;.txt" NDATA fmt>
    ]><r/>"""),
        resource_policy=IdentifierPolicy(),
    )
    assert doc.is_valid
    assert doc.doctype.system_id == "assets/&é;.dtd"
    assert doc.declarations.notations["fmt"].system_id == "assets/&é;&#65;.fmt"
    assert doc.declarations.entities["general", "data"].system_id == "assets/&é;.txt"


class IdentifierPolicy:
    def read(self, source, *, purpose, base):
        from pyxsd.resource_policy import ResourceData

        assert source == "assets/&é;.dtd"
        return ResourceData("grammar.dtd", b"<!ELEMENT r EMPTY>")


def test_fifth_edition_names_in_generated_declarations_and_attributes():
    doc = validate(
        StringIO("""<!DOCTYPE r [
        <!ELEMENT r ANY>
        <!ENTITY % decl "<!ELEMENT \u02fe EMPTY><!ATTLIST \u02fe \u02fe CDATA #REQUIRED>">
        %decl;
        <!ENTITY e "<\u02fe \u02fe='\u02fe'/>">
    ]><r>&e;</r>""")
    )
    assert doc.is_valid
    assert doc.to_string() == '<r><\u02fe \u02fe="\u02fe"/></r>'
    assert doc.declarations.entities["general", "e"].value == "<\u02fe \u02fe='\u02fe'/>"
    assert doc.declarations.entities["parameter", "decl"].value == (
        "<!ELEMENT \u02fe EMPTY><!ATTLIST \u02fe \u02fe CDATA #REQUIRED>"
    )


def test_replacement_references_keep_their_spelling_in_nested_declarations():
    doc = validate(
        StringIO("""<!DOCTYPE r [
        <!ELEMENT r ANY><!ELEMENT 雪 ANY><!ATTLIST 雪 a CDATA #IMPLIED>
        <!ENTITY é "foo"><!ENTITY % decl "<!ENTITY ref '&é;'>">%decl;
    ]><r><雪 a="&#65;"/>&ref;</r>""")
    )
    assert doc.is_valid
    assert doc.to_string() == '<r><雪 a="A"/>foo</r>'
    assert doc.declarations.entities["parameter", "decl"].value == "<!ENTITY ref '&é;'>"


def test_declared_version_and_encoding(tmp_path):
    assert validate(StringIO('<?xml version="1.7"?><!DOCTYPE r [<!ELEMENT r ANY>]><r/>')).is_valid
    with pytest.raises(DTDSyntaxError):
        validate(BytesIO(b'\xef\xbb\xbf<?xml version="1.0" encoding="iso-8859-1"?><x/>'))
    (tmp_path / "doc.dtd").write_text('<?xml version="1.1" encoding="UTF-8"?><!ELEMENT r ANY>')
    with pytest.raises(DTDSyntaxError, match=r"1\.1"):
        DTDSchema.compile(tmp_path / "doc.dtd")


def test_invalid_tokenized_default_even_if_overridden():
    doc = validate(
        StringIO('<!DOCTYPE r [<!ELEMENT r EMPTY><!ATTLIST r a NMTOKEN "a/b">]><r a="ok"/>')
    )
    assert doc.report.issues[0].code == "dtd-attribute-default"


@pytest.mark.parametrize(
    ("model", "text", "valid"),
    [
        ("EMPTY", "&empty;", False),
        ("EMPTY", "<![CDATA[]]>", False),
        ("(r*)", "&#32;", False),
        ("(r*)", "&indirect;", False),
        ("(r*)", "&space;", True),
        ("(r*)", "<![CDATA[ ]]>", False),
        ("ANY", "&#x20;", True),
        ("(#PCDATA)", "<![CDATA[ ]]>", True),
    ],
)
def test_lexical_element_content(model, text, valid):
    doc = validate(
        StringIO(f"""<!DOCTYPE r [<!ELEMENT r {model}>
        <!ENTITY empty ""><!ENTITY space "&#32;"><!ENTITY indirect "&#38;#32;">]><r>{text}</r>""")
    )
    assert doc.is_valid is valid


@pytest.mark.parametrize(
    "fragment",
    [
        '<!ENTITY % e "a CDATA #IMPLIED>"><!ATTLIST r %e;',
        '<!ENTITY % e "INCLUDE["><![ %e; <!ATTLIST r a CDATA "v"> ]]>',
    ],
)
def test_declaration_and_conditional_section_pe_boundaries(fragment):
    schema = DTDSchema.compile(StringIO("<!ELEMENT r EMPTY>" + fragment))
    assert schema.report.has_errors


def test_skipped_general_entity_after_parameter_reference():
    doc = validate(
        StringIO("""<!DOCTYPE r [<!ENTITY % pe "<!ELEMENT r ANY>">%pe;]><r>&undeclared;</r>""")
    )
    assert doc.report.issues[0].code == "dtd-undeclared-entity"
