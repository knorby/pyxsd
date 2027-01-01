"""Behavior required of the Expat backend on each supported interpreter."""

from xml.parsers import expat

import pytest

from pyxsd.dtd.reader import _has_dtd_support


def probe(source, grammar, *, start=True):
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_ALWAYS)
    parser.UseForeignDTD(True)
    events = []
    parser.ElementDeclHandler = lambda name, model: events.append((name, model))
    parser.AttlistDeclHandler = lambda *args: events.append(args)
    parser.DefaultHandler = events.append
    if start:
        parser.StartElementHandler = lambda name, attrs: events.append(
            (attrs, source[parser.CurrentByteIndex :])
        )
    parser.ExternalEntityRefHandler = lambda context, *_: parser.ExternalEntityParserCreate(
        context
    ).Parse(grammar, True)
    parser.Parse(source, True)
    return events


def test_normalized_attribute_callback_keeps_the_raw_offset(monkeypatch):
    monkeypatch.setattr(expat, "features", [("XML_DTD", 0), ("XML_GE", 0)])
    assert _has_dtd_support()
    tag = b'<r tokens="  alpha   beta  "/>'
    source = b'<?xml version="1.0" standalone="yes"?><!DOCTYPE r SYSTEM "s">' + tag
    grammar = b"<!ELEMENT r EMPTY><!ATTLIST r tokens NMTOKENS #IMPLIED>"
    assert ({"tokens": "alpha beta"}, tag) in probe(source, grammar)
    assert tag.decode() in probe(source, grammar, start=False)


def test_foreign_subset_sees_internal_entities_and_duplicate_elements():
    events = probe(
        b'<!DOCTYPE r [<!ENTITY % e "<!ELEMENT r EMPTY>"><!ENTITY text "ok">]><r/>',
        b'%e;<!ELEMENT r ANY><!ATTLIST r a CDATA "&text;">',
    )
    assert ("r", "a", "CDATA", "ok", 0) in events
    assert len([e for e in events if isinstance(e, tuple) and e[0] == "r" and len(e) == 2]) == 2


def test_split_declaration_rejected_but_group_boundaries_flattened():
    with pytest.raises(expat.ExpatError) as error:
        probe(b"<r/>", b'<!ENTITY % a "<!ELEMENT r (a"><!ENTITY % b "b)>">%a;%b;')
    assert error.value.code == 29
    events = probe(b"<r/>", b'<!ENTITY % a "(a"><!ENTITY % b "b)"><!ELEMENT r %a;,%b;>')
    model = next(e[1] for e in events if isinstance(e, tuple) and e[0] == "r")
    assert [item[2] for item in model[3]] == ["a", "b"]
