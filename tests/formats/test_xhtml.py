from codecs import BOM_UTF8
from dataclasses import replace
from pathlib import Path

import pytest

from pyxsd.formats.xhtml import (
    XHTML_PACKAGE_FORMAT,
    XhtmlPackageError,
    compose_xhtml,
    inspect_xhtml,
    inspect_xhtml_package,
)
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    PipelineResource,
    ResourceBag,
    SourceRef,
)
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt import serialize_xdm
from pyxsd.xslt.runtime.builder import ResultBuilder

_FIXTURE = Path(__file__).parent / "fixtures" / "article"
_MEMBER = "articles/guide/index.xhtml"
_STYLE = "styles/site.css"
_IMAGE = "assets/images/figure.svg"
_BASE = f"https://pyxsd.invalid/{_MEMBER}"
_NS = "{http://www.w3.org/1999/xhtml}"
_XML = FormatRef("application/xhtml+xml", representation="xdm-document")


def _document(xml: bytes, *, source: str = "article-source.xhtml") -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(xml, source_name=source),),
        _XML,
        provenance=DocumentProvenance(SourceRef(source)),
    )


def _resource(uri: str, data: bytes = b"", media_type: str | None = None) -> PipelineResource:
    return PipelineResource.from_bytes(uri, data, media_type=media_type, origin=SourceRef(uri))


@pytest.fixture
def article():
    return _document((_FIXTURE / "index.xhtml").read_bytes())


@pytest.fixture
def stylesheet():
    return _resource(_STYLE, (_FIXTURE / _STYLE).read_bytes(), "text/css")


@pytest.fixture
def figure():
    return _resource(_IMAGE, (_FIXTURE / _IMAGE).read_bytes(), "image/svg+xml")


@pytest.fixture
def package(article, stylesheet, figure):
    return compose_xhtml(article, document_uri=_MEMBER, stylesheet=stylesheet, assets=(figure,))


def test_inspects_title_metadata_links_and_assets(article):
    result = inspect_xhtml(article)
    assert result.title == "A field guide to clouds"
    assert result.title_location.source == "article-source.xhtml"
    assert [step.name for step in result.title_location.path] == [
        f"{_NS}html",
        f"{_NS}head",
        f"{_NS}title",
    ]
    (meta,) = result.metadata
    assert meta.attribute("name").string_value == "description"
    assert meta.attribute("content").string_value == "Notes on reading the sky"
    assert meta.source_location().path[-1].name == f"{_NS}meta"
    (link,) = result.stylesheet_links
    assert link.href == "https://example.org/print.css"
    assert link.location.attribute == "href"
    assert link.location.path[-1].name == f"{_NS}link"
    assert [(ref.href, ref.location.attribute) for ref in result.references] == [
        ("https://example.org/print.css", "href"),
        ("../../assets/images/figure.svg#cloud", "src"),
    ]


def test_composition_keeps_tree_primary_and_provenance_in_one_snapshot(article, stylesheet, figure):
    output = replace(XHTML_PACKAGE_FORMAT, catalog_id="catalog:example/format/xhtml@1")
    document = compose_xhtml(
        article,
        document_uri=_MEMBER,
        stylesheet=stylesheet,
        assets=iter((figure,)),
        base_uri=f"https://docs.example.org/{_MEMBER}",
        action_id="publish",
        output_format=output,
    )
    result = inspect_xhtml_package(document)
    assert XHTML_PACKAGE_FORMAT.catalog_id is None
    assert document.format is output
    assert result.member_path == _MEMBER
    assert result.base_uri == f"https://docs.example.org/{_MEMBER}"
    assert document.provenance.source.base_uri == result.base_uri
    assert document.provenance.parents == (article.provenance,)
    assert document.provenance.action_id == "publish"
    assert document.tree is not article.tree
    assert len(inspect_xhtml(article).stylesheet_links) == 1
    assert result.resources is document.resources
    assert result.resources.get(_STYLE) is stylesheet
    assert result.resources.get(_IMAGE) is figure
    assert result.resources.get(_MEMBER).origin == document.provenance.source
    assert document.provenance.source.sha256 == result.resources.get(_MEMBER).sha256
    assert result.primary_bytes.startswith(BOM_UTF8 + b"<!DOCTYPE html>")
    assert b"<?xml " not in result.primary_bytes
    assert b"<p>Look for <em>thin layers</em> above the horizon.</p>" in result.primary_bytes
    assert b'editorial:edition="first"' in result.primary_bytes
    assert serialize_xdm(document.xdm) == serialize_xdm((XdmDocument.parse(result.primary_bytes),))
    assert [link.href for link in inspect_xhtml(document).stylesheet_links] == [
        "https://example.org/print.css",
        "../../styles/site.css",
    ]


@pytest.mark.parametrize(
    ("persistent", "expected_href"),
    [
        (
            b'<link href="../../styles/site.css?persistent" rel="stylesheet"/>'
            b'<link href="/styles/site.css?duplicate" rel="stylesheet"/>',
            "../../styles/site.css?persistent",
        ),
        (b"", "../../styles/site.css"),
    ],
)
def test_alternate_stylesheet_is_preserved_alongside_one_persistent_link(
    stylesheet, figure, persistent, expected_href
):
    source = _document(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head>'
        b'<link href="/styles/./site.css?rev=1" rel="StyleSheet ALTERNATE" title="print"/>'
        + persistent
        + b"</head></html>"
    )
    document = compose_xhtml(source, document_uri=_MEMBER, stylesheet=stylesheet, assets=(figure,))
    assert [link.href for link in inspect_xhtml(document).stylesheet_links] == [
        "/styles/./site.css?rev=1",
        expected_href,
    ]
    primary = inspect_xhtml_package(document).primary_bytes
    assert b'rel="StyleSheet ALTERNATE" title="print"' in primary
    assert primary.count(b'rel="stylesheet"') == 1


@pytest.mark.parametrize("uri", [_MEMBER, "STYLES/site.css", _STYLE])
def test_composition_rejects_member_collisions(article, stylesheet, uri):
    with pytest.raises(XhtmlPackageError, match=r"duplicate|collision") as caught:
        compose_xhtml(
            article, document_uri=_MEMBER, stylesheet=stylesheet, assets=(_resource(uri),)
        )
    assert caught.value.member_path == uri


def test_package_rejects_stale_primary_bytes(package):
    changed = _document(b'<html xmlns="http://www.w3.org/1999/xhtml"><head/></html>')
    stale = package.replace_xdm(changed.xdm, action_id="edit")
    with pytest.raises(XhtmlPackageError, match="recompose") as caught:
        inspect_xhtml_package(stale)
    assert caught.value.member_path == _MEMBER
    assert caught.value.location.path[-1].name == f"{_NS}html"


def test_nested_relative_references_stay_in_package(package, article, stylesheet, figure):
    result = inspect_xhtml_package(package)
    assert result.base_uri == _BASE
    assert [(ref.owner_member, ref.member_path) for ref in result.references] == [
        (_MEMBER, None),
        (_MEMBER, _STYLE),
        (_MEMBER, _IMAGE),
        (_STYLE, _IMAGE),
    ]
    assert result.references[0].resolved_uri == "https://example.org/print.css"
    assert result.references[2].resolved_uri == f"https://pyxsd.invalid/{_IMAGE}#cloud"
    assert result.references[3].resolved_uri == f"https://pyxsd.invalid/{_IMAGE}"

    missing = _resource(
        _STYLE, b"\narticle { background: url(../assets/missing.svg); }", "text/css"
    )
    incomplete = compose_xhtml(article, document_uri=_MEMBER, stylesheet=missing, assets=(figure,))
    with pytest.raises(XhtmlPackageError, match="supply") as caught:
        inspect_xhtml_package(incomplete)
    error = caught.value
    assert error.member_path == "assets/missing.svg"
    assert error.reference.owner_member == stylesheet.uri
    assert error.reference.href == "../assets/missing.svg"
    assert error.location.source == _STYLE
    assert error.location.span.line == 2


@pytest.mark.parametrize("uri", ["/index.xhtml", "../index.xhtml", "docs/./index.xhtml"])
def test_unsafe_primary_member_is_rejected(article, stylesheet, uri):
    with pytest.raises(XhtmlPackageError, match="member") as caught:
        compose_xhtml(article, document_uri=uri, stylesheet=stylesheet)
    assert caught.value.member_path == uri


@pytest.mark.parametrize(
    "base",
    [
        "/articles/guide/index.xhtml",
        "https:/articles/guide/index.xhtml",
        "https://:443/articles/guide/index.xhtml",
        "https://example.net/another.xhtml",
        "https://example.net/articles%2Fguide/index.xhtml",
        _BASE + "#fragment",
    ],
)
def test_explicit_base_must_identify_the_same_member(article, stylesheet, base):
    with pytest.raises(XhtmlPackageError, match="base URI") as caught:
        compose_xhtml(article, document_uri=_MEMBER, stylesheet=stylesheet, base_uri=base)
    assert caught.value.member_path == _MEMBER


@pytest.mark.parametrize("resource", [None, Path("styles/site.css")])
def test_unreadable_stylesheet_is_rejected(article, resource):
    with pytest.raises(XhtmlPackageError, match=r"supply.*PipelineResource"):
        compose_xhtml(article, document_uri=_MEMBER, stylesheet=resource)


def test_missing_head_is_located(stylesheet):
    document = _document(b'<html xmlns="http://www.w3.org/1999/xhtml"><body/></html>')
    assert inspect_xhtml(document).title is None
    with pytest.raises(XhtmlPackageError, match="head") as caught:
        compose_xhtml(document, document_uri=_MEMBER, stylesheet=stylesheet)
    assert caught.value.location.source == "article-source.xhtml"


def test_composition_rejects_a_document_base_with_a_location(stylesheet):
    document = _document(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head>\n'
        b'<base href="https://outside.example/"/>\n'
        b"</head><body/></html>"
    )
    with pytest.raises(XhtmlPackageError, match="logical base") as caught:
        compose_xhtml(document, document_uri=_MEMBER, stylesheet=stylesheet)
    assert caught.value.member_path == _MEMBER
    assert caught.value.location.source == "article-source.xhtml"
    assert caught.value.location.path[-1].name == _NS + "base"


@pytest.mark.parametrize("markup", [b"<html/>", b'<body xmlns="http://www.w3.org/1999/xhtml"/>'])
def test_malformed_xhtml_root_is_located(markup):
    with pytest.raises(XhtmlPackageError, match=r"XHTML.*html") as caught:
        inspect_xhtml(_document(markup))
    assert caught.value.location.source == "article-source.xhtml"


def test_atomic_input_is_not_recovered_as_html(article):
    text = PipelineDocument((XdmAtomic.string("<html>"),), _XML, provenance=article.provenance)
    with pytest.raises(XhtmlPackageError, match=r"XHTML.*html"):
        inspect_xhtml(text)


def test_missing_primary_member_requires_recomposition(package, stylesheet):
    missing = PipelineDocument(
        package.xdm,
        package.format,
        provenance=package.provenance,
        resources=ResourceBag((stylesheet,)),
    )
    with pytest.raises(XhtmlPackageError, match="recompose") as caught:
        inspect_xhtml_package(missing)
    assert caught.value.member_path == _MEMBER


def test_element_root_can_be_composed_without_including_its_ancestors():
    outer = _document(
        b'<outer xmlns:h="http://www.w3.org/1999/xhtml">'
        b'<h:html xml:lang="en"><h:head/><h:body/></h:html></outer>'
    )
    source = outer.replace_xdm((outer.tree.root_element.children[0],), action_id="extract")
    composed = compose_xhtml(
        source,
        document_uri="index.xhtml",
        stylesheet=_resource(_STYLE),
        base_uri="file:///index.xhtml",
    )
    result = inspect_xhtml_package(composed)
    assert result.base_uri == "file:///index.xhtml"
    assert b"<outer" not in result.primary_bytes
    assert b'xml:lang="en"' in result.primary_bytes
    assert result.references[0].member_path == _STYLE


def test_inspection_rejects_two_roots_and_non_element_nodes(article):
    builder = ResultBuilder.document()
    builder.copy(article.tree.root_element)
    builder.copy(article.tree.root_element)
    fragment = article.replace_xdm((builder.to_tree(),), action_id="join")
    invalid = (
        fragment,
        article.replace_xdm((article.tree.root_element.attributes[0],), action_id="select"),
    )
    for document in invalid:
        with pytest.raises(XhtmlPackageError, match="one html root"):
            inspect_xhtml(document)


def test_source_id_fallback_and_no_resource_bag(package, article):
    with pytest.raises(XhtmlPackageError, match="no resource bag"):
        inspect_xhtml_package(article)
    document = PipelineDocument(
        package.xdm,
        package.format,
        provenance=DocumentProvenance(SourceRef(_BASE)),
        resources=package.resources,
    )
    assert inspect_xhtml_package(document).member_path == _MEMBER


def test_collision_uses_first_conflicting_member_and_uri_normalization(article, stylesheet):
    with pytest.raises(XhtmlPackageError, match="collision") as caught:
        compose_xhtml(
            article,
            document_uri=_MEMBER,
            stylesheet=stylesheet,
            assets=(_resource("styles/\uff53ite.css"), _resource("other.svg")),
        )
    assert caught.value.member_path == "styles/\uff53ite.css"


def test_link_matching_uses_resource_bag_normalization():
    source = _document(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head>'
        b'<link href="/STYLES/site.css" rel="stylesheet"/>'
        b"</head></html>"
    )
    package = compose_xhtml(source, document_uri=_MEMBER, stylesheet=_resource(_STYLE))
    (link,) = inspect_xhtml(package).stylesheet_links
    assert link.href == "/STYLES/site.css"
    assert inspect_xhtml_package(package).references[0].member_path == _STYLE


@pytest.mark.parametrize(
    "href",
    ["../../../outside.svg", "../../assets%2Fimage.svg", "http://[bad", "/bad\\path"],
)
def test_unsafe_references_are_located(href):
    document = _document(
        f'<html xmlns="http://www.w3.org/1999/xhtml"><head/>'
        f'<body><img src="{href}"/></body></html>'.encode()
    )
    package = compose_xhtml(document, document_uri=_MEMBER, stylesheet=_resource(_STYLE))
    with pytest.raises(XhtmlPackageError, match="unsafe reference") as caught:
        inspect_xhtml_package(package)
    assert caught.value.member_path == _MEMBER
    assert caught.value.reference.href == href
    assert caught.value.location.attribute == "src"


@pytest.mark.parametrize("href", ["/figure.svg/", "/figure.svg/.", "/figure.svg/%2E"])
def test_directory_reference_does_not_match_a_member(href):
    document = _document(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head/>'
        + f'<body><img src="{href}"/></body></html>'.encode()
    )
    package = compose_xhtml(
        document,
        document_uri=_MEMBER,
        stylesheet=_resource(_STYLE),
        assets=(_resource("figure.svg"),),
    )
    with pytest.raises(XhtmlPackageError, match="missing package reference") as caught:
        inspect_xhtml_package(package)
    assert caught.value.member_path == "figure.svg/"


@pytest.mark.parametrize("name", ["image", "use"])
def test_svg_asset_inspection_checks_both_hrefs(name):
    document = _document(
        (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head/>'
            '<body xmlns:s="http://www.w3.org/2000/svg" xmlns:l="http://www.w3.org/1999/xlink">'
            f'<s:svg><s:{name} href="#shape" l:href="../../../outside.svg"/></s:svg></body></html>'
        ).encode()
    )
    assert [ref.href for ref in inspect_xhtml(document).references] == [
        "#shape",
        "../../../outside.svg",
    ]
    package = compose_xhtml(document, document_uri=_MEMBER, stylesheet=_resource(_STYLE))
    with pytest.raises(XhtmlPackageError, match="unsafe reference") as caught:
        inspect_xhtml_package(package)
    assert caught.value.location.attribute == "{http://www.w3.org/1999/xlink}href"


def test_reference_inspection_distinguishes_fragments_and_external_missing_members():
    document = _document(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head><link/>'
        b'<link rel="icon" href="/missing.ico"/></head>'
        b'<body xmlns:s="http://www.w3.org/2000/svg"><s:svg><s:use href="#shape"/></s:svg>'
        b"</body></html>"
    )
    package = compose_xhtml(
        document,
        document_uri=_MEMBER,
        stylesheet=_resource(_STYLE),
        base_uri=f"https://example.org/{_MEMBER}",
    )
    result = inspect_xhtml_package(package)
    assert [(ref.member_path, ref.resolved_uri) for ref in result.references] == [
        (None, "https://example.org/missing.ico"),
        (_STYLE, "https://example.org/styles/site.css"),
        (_MEMBER, f"https://example.org/{_MEMBER}#shape"),
    ]


def test_absolute_same_origin_reference_uses_the_package():
    document = _document(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head/>'
        b'<body><img src="https://example.org:443/figure.svg"/></body></html>'
    )
    package = compose_xhtml(
        document,
        document_uri=_MEMBER,
        stylesheet=_resource(_STYLE),
        assets=(_resource("figure.svg"),),
        base_uri=f"https://example.org/{_MEMBER}",
    )
    assert inspect_xhtml_package(package).references[1].member_path == "figure.svg"


def test_stylesheet_references_keep_the_owning_response_url():
    document = _document(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head>'
        b'<link rel="stylesheet" href="https://example.org:443/STYLES/site.css?rev=1"/>'
        b"</head></html>"
    )
    stylesheet = _resource(_STYLE, b"article { background: url(images/figure.svg); }")
    package = compose_xhtml(
        document,
        document_uri=_MEMBER,
        stylesheet=stylesheet,
        assets=(_resource("styles/images/figure.svg"),),
        base_uri=f"https://example.org/{_MEMBER}",
    )
    _, figure = inspect_xhtml_package(package).references
    assert figure.owner_member == _STYLE
    assert figure.member_path == "styles/images/figure.svg"
    assert figure.resolved_uri == "https://example.org:443/STYLES/images/figure.svg"


def test_origin_root_is_not_the_primary_member(article, stylesheet, figure):
    original = (_FIXTURE / "index.xhtml").read_bytes()
    document = _document(
        original.replace(b"https://example.org/print.css", b"https://pyxsd.invalid")
    )
    package = compose_xhtml(document, document_uri=_MEMBER, stylesheet=stylesheet, assets=(figure,))
    with pytest.raises(XhtmlPackageError, match="missing package reference") as caught:
        inspect_xhtml_package(package)
    assert caught.value.reference.resolved_uri == "https://pyxsd.invalid/"
    assert caught.value.location.attribute == "href"


def test_serialized_snapshot_uses_the_xml_normalized_tree():
    builder = ResultBuilder.document()
    builder.comment("one\rtwo")
    builder.element(_NS + "html")
    builder.element(_NS + "head")
    builder.end_element()
    builder.end_element()
    source = PipelineDocument(
        (builder.to_tree(),),
        _XML,
        provenance=DocumentProvenance(SourceRef("generated")),
    )
    package = compose_xhtml(source, document_uri=_MEMBER, stylesheet=_resource(_STYLE))
    primary = inspect_xhtml_package(package).primary_bytes
    assert b"<!--one\ntwo-->" in primary
    assert package.tree.source_index.content == primary


def test_css_imports_are_located_and_visit_package_members_once():
    document = _document(b'<html xmlns="http://www.w3.org/1999/xhtml"><head/></html>')
    style = _resource(
        _STYLE,
        b'/* url(not-a-resource) */\n@import "theme/base.css";\n'
        b'p { content: "url(still-not-a-resource)"; background: url(/figure.svg); }',
    )
    imported = _resource("styles/theme/base.css", b'@import url("../site.css");')
    package = compose_xhtml(
        document,
        document_uri=_MEMBER,
        stylesheet=style,
        assets=(imported, _resource("figure.svg")),
    )
    result = inspect_xhtml_package(package)
    assert [(ref.kind, ref.member_path) for ref in result.references] == [
        ("stylesheet", _STYLE),
        ("stylesheet", "styles/theme/base.css"),
        ("asset", "figure.svg"),
        ("stylesheet", _STYLE),
    ]
    assert result.references[1].location.span.line == 2
    assert result.references[1].location.span.column == 1
    assert result.references[2].location.span.line == 3


def test_unreadable_css_reports_member(article, figure):
    package = compose_xhtml(
        article,
        document_uri=_MEMBER,
        stylesheet=_resource(_STYLE, b"\xff"),
        assets=(figure,),
    )
    with pytest.raises(XhtmlPackageError, match="UTF-8 stylesheet") as caught:
        inspect_xhtml_package(package)
    assert caught.value.member_path == _STYLE


def test_serialize_failure_reports_primary_member():
    builder = ResultBuilder.document()
    builder.element(_NS + "html")
    builder.element(_NS + "head")
    builder.comment("\ud800")
    builder.end_element()
    builder.end_element()
    document = PipelineDocument(
        (builder.to_tree(),),
        _XML,
        provenance=DocumentProvenance(SourceRef("generated")),
    )
    with pytest.raises(XhtmlPackageError, match="cannot serialize") as caught:
        compose_xhtml(document, document_uri=_MEMBER, stylesheet=_resource(_STYLE))
    assert caught.value.member_path == _MEMBER


def test_invalid_serialized_xml_reports_primary_member():
    builder = ResultBuilder.document()
    builder.element(_NS + "html")
    builder.element(_NS + "head")
    builder.end_element()
    builder.end_element()
    builder.text("text outside the document element")
    document = PipelineDocument(
        (builder.to_tree(),),
        _XML,
        provenance=DocumentProvenance(SourceRef("generated")),
    )
    with pytest.raises(XhtmlPackageError, match="strict XHTML") as caught:
        compose_xhtml(document, document_uri=_MEMBER, stylesheet=_resource(_STYLE))
    assert caught.value.member_path == _MEMBER
