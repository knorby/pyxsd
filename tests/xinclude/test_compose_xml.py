import pytest

from pyxsd.xinclude import Source, XIncludeAbort, XIncludeError, XIncludeLimits

XI = "http://www.w3.org/2001/XInclude"
BASE = "https://books.example/"


def _compose(body, resources=None, **options):
    from pyxsd.xinclude import compose

    return compose(
        Source(f'<book xmlns:xi="{XI}">{body}</book>'.encode(), uri=BASE + "book.xml"),
        version="1.1",
        resources={BASE + key: value for key, value in (resources or {}).items()},
        **options,
    )


def test_external_selection_sees_expanded_acquired_tree():
    result = _compose(
        '<xi:include href="chapter.xml" xpointer="element(/1/2)"/>',
        {
            "chapter.xml": f'<chapter xmlns:xi="{XI}"><a/><xi:include href="child.xml"/><b/></chapter>'.encode(),
            "child.xml": b"<selected/>",
        },
    )
    assert result.document.root_element.children[0].name == "selected"


def test_unselected_external_fatal_error_still_stops():
    with pytest.raises(XIncludeError) as caught:
        _compose(
            '<xi:include href="chapter.xml" xpointer="element(/1/1)"><xi:fallback><safe/></xi:fallback></xi:include>',
            {
                "chapter.xml": f'<chapter xmlns:xi="{XI}"><a/><xi:include href="broken.xml"/></chapter>'.encode(),
                "broken.xml": b"<malformed>",
            },
        )
    assert caught.value.code == "malformed-xml"


def test_same_document_uses_original_instruction():
    result = _compose(
        '<xi:include href="chapter.xml"/><xi:include xpointer="element(/1/1)"/>',
        {"chapter.xml": b"<chapter/>"},
    )
    a, b = result.document.root_element.children
    assert a.name == b.name == "chapter"
    assert a is not b


def test_active_loop_identity():
    with pytest.raises(XIncludeError) as caught:
        _compose('<xi:include xpointer="element(/1)"/>')
    assert caught.value.code == "inclusion-loop"
    result = _compose(
        '<a xml:id="a"/><b xml:id="b"/><xi:include xpointer="a"/><xi:include xpointer="b"/>'
    )
    assert [node.name for node in result.document.root_element.children] == ["a", "b", "a", "b"]


def test_pointer_work_limit_aborts_even_with_available_fallback():
    from pyxsd.xinclude import XIncludeAbort, XIncludeLimits
    from pyxsd.xpointer import PointerLimits

    with pytest.raises(XIncludeAbort) as caught:
        _compose(
            '<xi:include href="chapter.xml" xpointer="element(/1)">'
            "<xi:fallback><safe/></xi:fallback></xi:include>",
            {"chapter.xml": b"<chapter/>"},
            limits=XIncludeLimits(pointer=PointerLimits(max_work=1)),
        )
    assert (caught.value.code, caught.value.budget) == ("xpointer-limit", "max_work")


def test_fallback_matrix():
    result = _compose(
        '<xi:include href="missing.xml"><xi:fallback><xi:include href="ok.xml"/></xi:fallback></xi:include>'
        '<xi:include href="ok.xml"><xi:fallback><xi:include href="bad#"/></xi:fallback></xi:include>'
        '<xi:include xpointer="missing"><xi:fallback/></xi:include>',
        {"ok.xml": b"<ok/>"},
    )
    assert [node.name for node in result.document.root_element.children] == ["ok", "ok"]
    assert [attempt.outcome for attempt in result.trace] == [
        "fallback",
        "included",
        "included",
        "fallback",
    ]
    assert result.trace[0].reason == "resource-unavailable"
    with pytest.raises(XIncludeError, match="fallback"):
        _compose('<xi:include href="missing.xml"/>')


def test_composition_budgets_include_failed_and_repeated_work():
    body = (
        '<xi:include href="missing"><xi:fallback><xi:include href="ok"/></xi:fallback></xi:include>'
    )
    resources = {"ok": b"<ok/>"}
    assert _compose(
        body, resources, limits=XIncludeLimits(max_attempts=2, max_depth=2)
    ).document.root_element
    for name in ("max_attempts", "max_depth"):
        with pytest.raises(XIncludeAbort) as caught:
            _compose(body, resources, limits=XIncludeLimits(**{name: 1}))
        assert caught.value.budget == name
        assert caught.value.observed == 2
        assert [item.outcome for item in caught.value.trace] == ["aborted", "aborted"]
    one = '<xi:include href="ok"/>'
    _compose(one, resources, limits=XIncludeLimits(max_nodes=8))
    with pytest.raises(XIncludeAbort) as caught:
        _compose(one * 2, resources, limits=XIncludeLimits(max_nodes=8))
    assert caught.value.budget == "max_nodes"


def test_splice_and_root_rules():
    from pyxsd.xinclude import compose

    result = _compose(
        '<xi:include href="chapter.xml" xpointer="xpath(/chapter/node())"/>',
        {"chapter.xml": b"<chapter>before<!--comment--><?p v?><em/>after</chapter>"},
    )
    assert [node.kind.value for node in result.document.root_element.children] == [
        "text",
        "comment",
        "processing-instruction",
        "element",
        "text",
    ]
    with pytest.raises(XIncludeError, match="attribute"):
        _compose('<a id="x"/><xi:include xpointer="xpath(/book/a/@id)element(/1/1)"/>')
    with pytest.raises(XIncludeError, match="document element"):
        compose(
            Source(
                f'<xi:include xmlns:xi="{XI}" href="missing"><xi:fallback/></xi:include>'.encode()
            ),
            version="1.0",
        )


def test_equal_selectors_do_not_emit_a_conflict():
    result = _compose('<a xml:id="a"/><xi:include xpointer="a" fragid="a"/>')
    assert result.document.root_element.children[-1].name == "a"
    assert result.trace[0].warnings == ()


@pytest.mark.parametrize(
    ("markup", "code"),
    [
        ("<xi:fallback/>", "misplaced-fallback"),
        ("<xi:include/>", "missing-href"),
        ('<xi:include href="book.xml"/>', "inclusion-loop"),
        ('<xi:include href="bad#"><xi:fallback><a/></xi:fallback></xi:include>', "href-fragment"),
    ],
)
def test_fatal_xml_never_activates_fallback(markup, code):
    resources = {"book.xml": b"<same/>"}
    with pytest.raises(XIncludeError) as caught:
        _compose(markup, resources)
    assert caught.value.code == code


def test_pointer_limit_aborts_before_fallback():
    from pyxsd.xpointer import PointerLimits

    with pytest.raises(XIncludeAbort) as caught:
        _compose(
            '<a/><xi:include xpointer="element(/1/1)"><xi:fallback><safe/></xi:fallback></xi:include>',
            limits=XIncludeLimits(pointer=PointerLimits(max_bytes=4)),
        )
    assert caught.value.code == "xpointer-limit"
    assert caught.value.budget == "max_bytes"


def test_known_notation_reference_cannot_silently_lose_declarations():
    chapter = (
        b"<!DOCTYPE chapter [<!NOTATION image SYSTEM 'image-format'>"
        b"<!ATTLIST figure format NOTATION (image) #REQUIRED>]>"
        b"<chapter><figure format='image'/><plain/></chapter>"
    )
    with pytest.raises(XIncludeAbort) as caught:
        _compose(
            '<xi:include href="chapter"><xi:fallback><safe/></xi:fallback></xi:include>',
            {"chapter": chapter},
        )
    assert caught.value.code == "unrepresentable-declarations"
    result = _compose('<xi:include href="chapter" xpointer="element(/1/2)"/>', {"chapter": chapter})
    assert result.document.root_element.children[0].name == "plain"


def test_external_loop_is_reported_at_attempt_that_repeats_resource():
    with pytest.raises(XIncludeError) as caught:
        _compose(
            '<xi:include href="a"/>',
            {
                "a": f'<a xmlns:xi="{XI}"><xi:include href="b"/></a>'.encode(),
                "b": f'<b xmlns:xi="{XI}"><xi:include href="a"/></b>'.encode(),
            },
        )
    assert caught.value.code == "inclusion-loop"
    assert [attempt.resource_uri for attempt in caught.value.trace] == [
        BASE + "a",
        BASE + "b",
        BASE + "a",
    ]


def test_copied_attribute_namespace_collision_preserves_result_and_origin():
    result = _compose(
        '<xi:include href="a" xmlns:p="urn:outer" p:label="new"/>',
        {"a": b'<a xmlns:p="urn:inner" xmlns:ns1="urn:reserved" p:label="old"/>'},
    )
    (node,) = result.document.root_element.children
    new = node.attribute("{urn:outer}label")
    assert new.prefix not in ("p", "ns1")
    assert node.in_scope_namespaces[new.prefix] == "urn:outer"
    assert node.attribute("{urn:inner}label").string_value == "old"
    origin = result.origin(new)
    assert origin.source_location.attribute == "{urn:outer}label"
    binding = next(item for item in node.namespace_nodes if item.prefix == new.prefix)
    assert result.origin(binding).result_location == node.source_location()
