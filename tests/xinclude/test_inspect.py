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


def test_inspection_preserves_edition_specific_markup_findings():
    from pyxsd.xinclude import Source, inspect

    source = Source(
        f'<r xmlns:xi="{XI}"><xi:include href="part" fragid="a"><xi:unknown/>'
        "</xi:include></r>".encode()
    )
    assert inspect(source, version="1.0")[0].issues == (
        "invalid-include-child",
        "ignored-1.1-attributes",
    )
    assert inspect(source, version="1.1")[0].issues == ("invalid-include-child",)


def test_invalid_public_configuration_fails_before_processing():
    from pyxsd.xinclude import Source, XIncludeLimits, compose, inspect

    source = Source(b"<r/>")
    with pytest.raises(TypeError, match="bytes"):
        Source("<r/>")
    with pytest.raises(ValueError, match="absolute"):
        Source(b"<r/>", uri="relative.xml")
    with pytest.raises(TypeError, match="PointerLimits"):
        XIncludeLimits(pointer=1)
    with pytest.raises(ValueError, match="max_work"):
        XIncludeLimits(max_work=0)
    for processor in (compose, inspect):
        with pytest.raises(ValueError, match="unknown XInclude version"):
            processor(source, version="2.0")
    with pytest.raises(ValueError, match="unknown pointer profile"):
        compose(source, version="1.1", profile="other")


def test_structural_budget_applies_during_capture_before_end_of_input():
    from pyxsd.xinclude import Source, XIncludeAbort, XIncludeLimits, inspect

    # No closing tags: indexing the entire input before charging tree work
    # would report a syntax failure instead of the earlier host abort.
    content = b"<r>" * 100
    with pytest.raises(XIncludeAbort) as caught:
        inspect(Source(content), version="1.1", limits=XIncludeLimits(max_work=800))
    assert caught.value.budget == "max_work"
