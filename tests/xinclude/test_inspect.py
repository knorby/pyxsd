import pytest

from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

XI = "http://www.w3.org/2001/XInclude"


def test_inspect_reports_authored_and_effective_values_without_reads(tmp_path):
    from pyxsd.xinclude import Source, inspect

    absent = tmp_path / "absent.xml"
    data = f"""<book xmlns:xi="{XI}" xml:base="chapters/" xml:lang="fr">
      <xi:include href="{absent.as_uri()}"><xi:fallback xml:base="fallback/">
        <xi:include href="" xpointer="element(/1/1)"/>
      </xi:fallback></xi:include>
      <xi:include xpointer="intro"/>
    </book>""".encode()
    primary, dormant, last = inspect(
        Source(data, uri="https://books.example/root.xml"), version="1.1"
    )
    assert primary.base_uri == "https://books.example/chapters/"
    assert primary.language == "fr"
    assert primary.has_fallback
    assert dormant.href == ""
    assert dormant.conditional_on == (primary.location,)
    assert dormant.base_uri == "https://books.example/chapters/fallback/"
    assert last.href is None
    assert last.location.path[-1].index == 2


def test_active_markup_and_dormant_markup_are_distinct():
    from pyxsd.xinclude import Source, inspect

    data = f"""<r xmlns:xi="{XI}">
      <xi:include href="a"><xi:fallback><xi:include href="b#"/></xi:fallback></xi:include>
      <xi:include href="c"><xi:fallback/><xi:fallback/></xi:include>
    </r>""".encode()
    first, dormant, bad = inspect(Source(data), version="1.1")
    assert first.issues == ()
    assert dormant.issues == ()
    assert dormant.conditional_on == (first.location,)
    assert bad.issues == ("multiple-fallbacks",)


def test_snapshot_inputs_preserve_authored_element_in_place():
    from pyxsd.xinclude import inspect

    document = XdmDocument.parse(f'<r xmlns:xi="{XI}"><xi:include href="a"/></r>'.encode())
    original = document.root_element.children[0]
    assert inspect(document, version="1.0")[0].location == original.source_location()
    assert document.root_element.children[0] is original


def test_strict_policy_and_limit_cannot_be_weakened():
    from pyxsd.xinclude import Source, XIncludeAbort, inspect

    with pytest.raises(XIncludeAbort, match="DOCTYPE"):
        inspect(Source(b"<!DOCTYPE r><r/>"), version="1.1", xml_policy=XmlParserPolicy.strict())
    with pytest.raises(XIncludeAbort, match="max_elements"):
        inspect(Source(b"<r><a/></r>"), version="1.1", xml_limits=XmlLimits(max_elements=1))
    with pytest.raises(XIncludeAbort, match="entity"):
        inspect(Source(b'<!DOCTYPE r [<!ENTITY e "text">]><r>&e;</r>'), version="1.1")


def test_raw_path_string_is_not_a_source():
    from pyxsd.xinclude import inspect

    with pytest.raises(TypeError, match="Source"):
        inspect("missing.xml", version="1.1")
