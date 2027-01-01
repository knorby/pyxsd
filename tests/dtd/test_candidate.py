from io import StringIO

import pytest

from pyxsd.dtd.candidate import validate_candidate
from pyxsd.dtd.limits import DTDLimits
from pyxsd.dtd.schema import DTDSchema
from pyxsd.pipeline.errors import CapabilityUnavailable
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode


def test_candidate_preserves_distinct_lexical_prefixes_for_one_namespace():
    schema = DTDSchema.compile(
        StringIO(
            "<!ELEMENT p:r (q:item)><!ELEMENT q:item (#PCDATA)>"
            "<!ATTLIST q:item q:state (a|b) #REQUIRED>"
        )
    )
    good = XdmDocument.parse(
        b'<p:r xmlns:p="urn:test" xmlns:q="urn:test"><q:item q:state="b">text</q:item></p:r>'
    )
    bad = XdmDocument.parse(
        b'<p:r xmlns:p="urn:test" xmlns:q="urn:test"><p:item q:state="b">text</p:item></p:r>'
    )
    assert not validate_candidate(schema, good).has_errors
    assert validate_candidate(schema, bad.root_element).has_errors


def test_candidate_accepts_defaults_without_injecting_them_or_claiming_document_validity():
    schema = DTDSchema.compile(
        StringIO(
            "<!ELEMENT r (i,i)><!ELEMENT i EMPTY>"
            '<!ATTLIST i id ID #IMPLIED ref IDREF "valid" kind (a|b) #FIXED "a">'
        )
    )
    xdm = XdmDocument.parse(b'<r><i id="  valid "/><i/></r>')
    before = [item.attributes for item in xdm.root_element.children]
    result = validate_candidate(schema, xdm)
    assert not result.has_errors
    assert result.metadata["dtd_id_scope"] == "candidate"
    assert "dtd_mode" not in result.metadata
    assert [item.attributes for item in xdm.root_element.children] == before
    assert xdm.root_element.children[0].attributes[0].string_value == "  valid "
    bad = XdmDocument.parse(b'<r><i id="valid"/><i kind="b" ref="absent"/></r>')
    assert {item.code for item in validate_candidate(schema, bad).issues} == {
        "dtd-attribute-fixed",
        "dtd-idref-unresolved",
    }
    assert validate_candidate(schema, xdm.root_element.children[1]).has_errors


def test_candidate_does_not_reconstruct_source_entities_or_doctype():
    schema = DTDSchema.compile(StringIO("<!ELEMENT r EMPTY><!ATTLIST r a ENTITY #IMPLIED>"))
    xdm = XdmDocument.parse(
        b'<!DOCTYPE r [<!NOTATION n SYSTEM "n"><!ENTITY raw SYSTEM "raw" NDATA n>]><r a="raw"/>'
    )
    report = validate_candidate(schema, xdm)
    assert {issue.code for issue in report.issues} == {"dtd-unparsed-entity"}


def test_candidate_expanded_name_without_lexical_prefix_evidence_raises():
    schema = DTDSchema.compile(StringIO("<!ELEMENT p:r EMPTY>"))
    document = XdmDocument.parse(b'<p:r xmlns:p="urn:test"/>')
    candidate = XdmNode(
        NodeKind.ELEMENT,
        document=document,
        node_id=100,
        source_name=document.source_name,
        source_index=document.source_index,
        name="{urn:test}r",
        namespace_uri="urn:test",
    )
    with pytest.raises(CapabilityUnavailable) as failure:
        validate_candidate(schema, candidate)
    assert failure.value.code == "dtd-prefix-evidence-required"


def test_candidate_checks_text_and_namespaces_without_rewriting_it():
    schema = DTDSchema.compile(
        StringIO(
            "<!ELEMENT r (i)><!ATTLIST r xmlns CDATA #REQUIRED a CDATA #IMPLIED>"
            "<!ELEMENT i (#PCDATA)>"
        )
    )
    xdm = XdmDocument.parse(b'<r xmlns="u" a="  text  "><i><!--c-->x<?pi data?>y</i></r>')
    assert not validate_candidate(schema, xdm, limits=DTDLimits()).has_errors
    assert xdm.root_element.attributes[0].string_value == "  text  "
    with pytest.raises(TypeError, match="document or element"):
        validate_candidate(schema, xdm.root_element.attributes[0])
