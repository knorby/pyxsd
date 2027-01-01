from io import StringIO

import pytest

from pyxsd.dtd.schema import DTDSchema


@pytest.mark.parametrize(
    ("type_", "value", "expected"),
    [
        ("CDATA", "  a  b  ", "  a  b  "),
        ("ID", "  id:value  ", "id:value"),
        ("IDREF", "id:value", "id:value"),
        ("IDREFS", " x   id:value ", "x id:value"),
        ("ENTITY", "e", "e"),
        ("ENTITIES", "e  e", "e e"),
        ("NMTOKEN", "9:value", "9:value"),
        ("NMTOKENS", "  9:value   z  ", "9:value z"),
        ("(a|b)", " b ", "b"),
        ("NOTATION (n)", " n ", "n"),
    ],
)
def test_specified_attribute_values_keep_xml_dtd_normalization(type_, value, expected):
    schema = DTDSchema.compile(
        StringIO(
            f"<!ELEMENT r ANY><!ATTLIST r a {type_} #IMPLIED>"
            '<!NOTATION n SYSTEM "not-read"><!ENTITY e SYSTEM "not-read" NDATA n>'
        )
    )
    result = schema.parse(StringIO(f'<r a="{value}"/>'), root="r")
    (attribute,) = result.attribute_values
    assert attribute.origin == "specified"
    assert attribute.name == "a"
    assert attribute.value == result.root._attribs_["a"] == expected
    assert attribute.declaration is schema.attributes["r", "a"]


def test_defaults_keep_first_declaration_and_containing_element_evidence():
    schema = DTDSchema.compile(
        StringIO(
            '<!ELEMENT r EMPTY><!ATTLIST r a CDATA "external" b NMTOKENS #FIXED "x y" c CDATA #IMPLIED>'
        )
    )
    document = schema.parse(
        StringIO('<!DOCTYPE r [<!ATTLIST r a CDATA "first"><!ATTLIST r a CDATA "second">]><r/>')
    )
    assert document.is_valid
    assert document.root._attribs_ == {"a": "first", "b": "x y"}
    assert schema.attributes["r", "a"].default == "external"
    first, fixed = document.attribute_values
    assert first.origin == fixed.origin == "default"
    assert first.declaration.source.subset == "internal"
    assert fixed.declaration.source.subset == "external"
    assert first.location.path == document.root.source_location.path
    assert first.location.span is None
    assert document.locate(first.location).status == "missing"


@pytest.mark.parametrize(
    ("type_", "value"),
    [
        ("ID", "1id"),
        ("IDREF", "invalid ref"),
        ("IDREFS", ""),
        ("ENTITY", "1entity"),
        ("ENTITIES", "e 1entity"),
        ("NMTOKEN", "?"),
        ("NMTOKENS", "x &#x9;y"),
        ("(a|b)", "c"),
        ("NOTATION (n)", "missing"),
    ],
)
def test_invalid_attribute_lexical_values_are_reported(type_, value):
    schema = DTDSchema.compile(
        StringIO(f'<!ELEMENT r ANY><!ATTLIST r a {type_} #IMPLIED><!NOTATION n SYSTEM "n">')
    )
    result = schema.parse(StringIO(f'<r a="{value}"/>'), root="r")
    (issue,) = result.report.issues
    assert issue.code == "dtd-attribute-value"
    assert issue.details["dtd_attribute_origin"] == "specified"
    assert issue.location.attribute == "a"
    assert issue.related_locations == (result.declarations.attributes["r", "a"].source.location,)


def test_missing_required_wrong_fixed_and_undeclared_attributes_are_invalid():
    schema = DTDSchema.compile(
        StringIO('<!ELEMENT r EMPTY><!ATTLIST r required CDATA #REQUIRED fixed NMTOKEN #FIXED "a">')
    )
    result = schema.parse(StringIO('<r fixed="b" extra="value"/>'), root="r")
    assert {issue.code for issue in result.report.issues} == {
        "dtd-attribute-required",
        "dtd-attribute-fixed",
        "dtd-undeclared-attribute",
    }
    assert not result.is_valid
