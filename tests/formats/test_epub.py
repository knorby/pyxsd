"""EPUB import selects a rendition and preserves the complete package."""

from base64 import b64encode
from hashlib import sha256
from io import BytesIO
from urllib import request
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest

from pyxsd.formats.epub import (
    EpubGuideReference,
    EpubImportAdapter,
    EpubManifestItem,
    EpubPackageInfo,
    EpubSpineItem,
)
from pyxsd.formats.package import PackageError, PackageLimitError, PackageLimits
from pyxsd.pipeline import (
    AdapterContext,
    DocumentProvenance,
    FormatRef,
    ImportAdapter,
    Occurrence,
    PipelineDocument,
    PlanBuilder,
    SourceRef,
    XPathSelector,
)
from pyxsd.pipeline.errors import AdapterExecutionError
from pyxsd.pipeline.executor import execute_plan
from pyxsd.xdm import as_xdm
from pyxsd.xdm.nodes import NodeKind, XdmDocument

from .test_package import no_extraction as no_extraction

pytestmark = pytest.mark.usefixtures("no_extraction")

_EPUB = "application/epub+zip"
_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
_OPF_NS = "http://www.idpf.org/2007/opf"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_ROOTFILE = "OEBPS/content.opf"


def container_xml(*rootfiles):
    declarations = "".join(
        f'<rootfile full-path="{path}" media-type="application/oebps-package+xml"/>'
        for path in rootfiles
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<container version="1.0" xmlns="{_CONTAINER_NS}">\n'
        "  <!-- rendition declarations -->\n"
        "  <rootfiles>\n"
        "    <!-- rootfiles can carry comments and whitespace -->\n"
        f"    {declarations}\n"
        "  </rootfiles>\n"
        "</container>"
    ).encode()


def opf_xml(
    *,
    version="3.0",
    metadata=(
        '<dc:identifier id="pub-id">urn:isbn:9780000000001</dc:identifier>\n'
        "<!-- package metadata -->\n"
        "<dc:title>Example</dc:title>\n"
        "<dc:language>en</dc:language>"
    ),
    manifest=(
        '<item id="ch1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>\n'
        '<item id="ch2" href="text/chapter2.xhtml" media-type="application/xhtml+xml"/>'
    ),
    spine='<itemref idref="ch1"/>\n<itemref idref="ch2"/>',
    guide=None,
):
    version_attribute = "" if version is None else f' version="{version}"'
    sections = []
    if metadata is not None:
        sections.append(f"  <metadata>\n{metadata}\n  </metadata>")
    if manifest is not None:
        sections.append(f"  <manifest>\n{manifest}\n  </manifest>")
    if spine is not None:
        sections.append(f"  <spine>\n{spine}\n  </spine>")
    if guide is not None:
        sections.append(f"  <guide>\n{guide}\n  </guide>")
    joined = "\n".join(sections)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<package xmlns="{_OPF_NS}" xmlns:dc="{_DC_NS}"{version_attribute}>\n'
        f"{joined}\n"
        "</package>"
    ).encode()


def epub_bytes(
    entries,
    *,
    mimetype=_EPUB,
    mimetype_first=True,
    mimetype_compression=ZIP_STORED,
):
    records = [(name, payload, ZIP_STORED) for name, payload in entries]
    if mimetype is not None:
        declaration = ("mimetype", mimetype, mimetype_compression)
        if mimetype_first:
            records.insert(0, declaration)
        else:
            records.append(declaration)
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, payload, compression in records:
            archive.writestr(name, payload, compress_type=compression)
    return stream.getvalue()


def epub_package(
    opf=None,
    *,
    assets=(),
    rootfiles=(_ROOTFILE,),
    container=None,
    **mimetype,
):
    entries = [
        (
            "META-INF/container.xml",
            container if container is not None else container_xml(*rootfiles),
        ),
        (_ROOTFILE, opf if opf is not None else opf_xml()),
        *assets,
    ]
    return epub_bytes(entries, **mimetype)


def _occurrence(item):
    origin = DocumentProvenance(SourceRef("from.epub"))
    return Occurrence(item, "select", origin, 0, None, None)


def _import(data, adapter=None):
    (item,) = as_xdm(data)
    return (adapter or EpubImportAdapter()).import_occurrence(
        _occurrence(item), AdapterContext("import")
    )


def _epub3_package():
    metadata = (
        '    <dc:identifier id="pub-id"> urn:isbn:9780000000001 </dc:identifier>\n'
        "    <!-- package metadata -->\n"
        "    <dc:title>Example Book</dc:title>\n"
        "    <dc:creator>Author Name</dc:creator>\n"
        "    <dc:language>en</dc:language>\n"
        '    <meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>'
    )
    manifest = (
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml"'
        ' properties="nav scripted"/>\n'
        '<item id="ch1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>\n'
        '<item id="ch2" href="text/chapter2.xhtml" media-type="application/xhtml+xml"/>\n'
        '<item id="css" href="styles/book.css" media-type="text/css"/>\n'
        '<item id="svg" href="images/pic.svg" media-type="image/svg+xml"/>\n'
        '<item id="font" href="fonts/Book.woff2" media-type="font/woff2"/>\n'
        '<item id="remote" href="https://example.test/remote.xhtml"'
        ' media-type="application/xhtml+xml"/>\n'
        '<item id="missing" href="missing.xhtml" media-type="application/xhtml+xml"/>'
    )
    spine = (
        '<itemref idref="ch1" linear="yes"/>\n'
        '<itemref idref="ch2" linear="no"/>\n'
        '<itemref idref="nav"/>'
    )
    assets = (
        (
            "OEBPS/nav.xhtml",
            b'<html xmlns="http://www.w3.org/1999/xhtml">'
            b"<body><script>throw new Error('never run')</script></body></html>",
        ),
        ("OEBPS/chapter1.xhtml", b"<chapter>One</chapter>"),
        ("OEBPS/text/chapter2.xhtml", b"<chapter>Two</chapter>"),
        ("OEBPS/styles/book.css", b"body { color: black; }"),
        ("OEBPS/images/pic.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
        ("OEBPS/fonts/Book.woff2", b"font-bytes"),
    )
    opf = opf_xml(metadata=metadata, manifest=manifest, spine=spine)
    return opf, assets


@pytest.mark.parametrize("text", [False, True])
def test_epub3_import_preserves_metadata_and_all_package_assets(text, monkeypatch):
    def no_fetch(*args, **kwargs):
        pytest.fail("EPUB inspection must not fetch declared resources")

    monkeypatch.setattr(request, "urlopen", no_fetch)
    opf, assets = _epub3_package()
    data = epub_package(opf, assets=assets)
    if text:
        lexical = b64encode(data).decode("ascii")
        (item,) = XdmDocument.parse(
            f"<doc>{lexical[:50]}\n{lexical[50:]}</doc>".encode()
        ).root_element.children
        assert item.kind is NodeKind.TEXT
    else:
        (item,) = as_xdm(data)
    adapter = EpubImportAdapter()
    assert isinstance(adapter, ImportAdapter)
    assert adapter.adapter_id == "import.epub.xdm"
    assert adapter.rootfile is None
    assert adapter.limits is None
    assert adapter.config_digest is None
    occurrence = _occurrence(item)
    result = adapter.import_occurrence(occurrence, AdapterContext("open"))
    assert result.native == EpubPackageInfo(
        _ROOTFILE,
        "3.0",
        (
            EpubManifestItem(
                "nav",
                "nav.xhtml",
                "application/xhtml+xml",
                ("nav", "scripted"),
            ),
            EpubManifestItem("ch1", "chapter1.xhtml", "application/xhtml+xml", ()),
            EpubManifestItem("ch2", "text/chapter2.xhtml", "application/xhtml+xml", ()),
            EpubManifestItem("css", "styles/book.css", "text/css", ()),
            EpubManifestItem("svg", "images/pic.svg", "image/svg+xml", ()),
            EpubManifestItem("font", "fonts/Book.woff2", "font/woff2", ()),
            EpubManifestItem(
                "remote",
                "https://example.test/remote.xhtml",
                "application/xhtml+xml",
                (),
            ),
            EpubManifestItem("missing", "missing.xhtml", "application/xhtml+xml", ()),
        ),
        (
            EpubSpineItem("ch1", True),
            EpubSpineItem("ch2", False),
            EpubSpineItem("nav", True),
        ),
        (),
        ("nav.xhtml",),
        (
            ("identifier", "urn:isbn:9780000000001"),
            ("title", "Example Book"),
            ("creator", "Author Name"),
            ("language", "en"),
            ("meta", "2026-01-01T00:00:00Z"),
        ),
        _EPUB,
        (),
    )
    document = result.document
    assert document.format == FormatRef(_EPUB, representation="xdm-document")
    assert document.tree.root_element.name == f"{{{_OPF_NS}}}package"
    assert document.tree.document_uri.endswith(_ROOTFILE)
    assert "Chapter One" not in document.tree.string_value
    assert "Chapter Two" not in document.tree.string_value
    assert document.provenance.action_id == "open"
    assert document.provenance.parents == (occurrence.origin,)
    assert document.provenance.details["archive_sha256"] == sha256(data).hexdigest()
    assert document.provenance.details["rootfile"] == _ROOTFILE
    prefix = f"package/{sha256(data).hexdigest()}/"
    resources = {r.uri.removeprefix(prefix): r for r in document.resources.resources}
    expected_media_types = {
        "OEBPS/nav.xhtml": "application/xhtml+xml",
        "OEBPS/chapter1.xhtml": "application/xhtml+xml",
        "OEBPS/text/chapter2.xhtml": "application/xhtml+xml",
        "OEBPS/styles/book.css": "text/css",
        "OEBPS/images/pic.svg": "image/svg+xml",
        "OEBPS/fonts/Book.woff2": "font/woff2",
    }
    assert set(resources) == {
        "mimetype",
        "META-INF/container.xml",
        _ROOTFILE,
        *(name for name, _ in assets),
    }
    for name, payload in assets:
        assert resources[name].read_bytes() == payload
        assert resources[name].origin.sha256 == sha256(payload).hexdigest()
        assert resources[name].media_type == expected_media_types[name]


def test_epub2_exposes_ncx_guide_and_ordered_navigation():
    manifest = (
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n'
        '<item id="cover" href="cover.xhtml" media-type="application/xhtml+xml"/>\n'
        '<item id="ch1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>'
    )
    guide = (
        '<reference type="cover" title="Cover Page" href="cover.xhtml"/>\n'
        '<reference type="toc" href="toc.xhtml"/>'
    )
    data = epub_package(
        opf_xml(
            version="2.0",
            metadata=("<dc:title>Legacy Book</dc:title>\n<dc:creator>Old Author</dc:creator>"),
            manifest=manifest,
            spine='<itemref idref="ch1"/>',
            guide=guide,
        ),
        assets=(
            ("OEBPS/toc.ncx", b"<ncx/>"),
            ("OEBPS/cover.xhtml", b"<cover/>"),
            ("OEBPS/chapter1.xhtml", b"<chapter/>"),
        ),
    )
    info = _import(data).native
    assert info.rootfile == _ROOTFILE
    assert info.version == "2.0"
    assert info.manifest == (
        EpubManifestItem("ncx", "toc.ncx", "application/x-dtbncx+xml", ()),
        EpubManifestItem("cover", "cover.xhtml", "application/xhtml+xml", ()),
        EpubManifestItem("ch1", "chapter1.xhtml", "application/xhtml+xml", ()),
    )
    assert info.spine == (EpubSpineItem("ch1", True),)
    assert info.guide == (
        EpubGuideReference("cover", "cover.xhtml", "Cover Page"),
        EpubGuideReference("toc", "toc.xhtml", None),
    )
    assert info.navigation == ("cover.xhtml", "toc.xhtml")
    assert info.metadata == (("title", "Legacy Book"), ("creator", "Old Author"))
    assert info.mimetype == _EPUB
    assert info.mimetype_issues == ()


def test_epub_adapter_configuration_and_missing_version():
    data = epub_package(opf_xml(version=None))
    (item,) = as_xdm(data)
    adapter = EpubImportAdapter(
        "custom.epub",
        rootfile=_ROOTFILE,
        limits=PackageLimits(max_entries=64),
        config_digest="a" * 64,
    )
    assert adapter.adapter_id == "custom.epub"
    assert adapter.config_digest == "a" * 64
    result = adapter.import_occurrence(_occurrence(item), AdapterContext("import"))
    assert result.native.rootfile == _ROOTFILE
    assert result.native.version is None


@pytest.mark.parametrize(
    "kwargs, expected_mimetype, expected_issues",
    [
        (
            {"mimetype": None},
            None,
            ("mimetype-missing",),
        ),
        (
            {"mimetype_first": False},
            _EPUB,
            ("mimetype-not-first",),
        ),
        (
            {"mimetype_compression": ZIP_DEFLATED},
            _EPUB,
            ("mimetype-compressed",),
        ),
        (
            {"mimetype": "text/plain"},
            "text/plain",
            ("mimetype-wrong-value",),
        ),
        (
            {
                "mimetype": "text/plain",
                "mimetype_first": False,
                "mimetype_compression": ZIP_DEFLATED,
            },
            "text/plain",
            (
                "mimetype-not-first",
                "mimetype-compressed",
                "mimetype-wrong-value",
            ),
        ),
    ],
)
def test_epub_mimetype_issues_are_evidence_not_validation(
    kwargs, expected_mimetype, expected_issues
):
    data = epub_package(opf_xml(), **kwargs)
    info = _import(data).native
    assert info.mimetype == expected_mimetype
    assert info.mimetype_issues == expected_issues
    assert info.rootfile == _ROOTFILE


@pytest.mark.parametrize(
    "declared",
    [_ROOTFILE, "./OEBPS/../OEBPS/content.opf"],
)
def test_epub_normalizes_the_declared_rootfile(declared):
    data = epub_package(opf_xml(), rootfiles=(declared,))
    info = _import(data).native
    assert info.rootfile == _ROOTFILE


def test_epub_duplicate_declared_rootfiles_select_one_rendition():
    container = (
        f'<container xmlns="{_CONTAINER_NS}"><rootfiles>'
        f'<rootfile full-path="{_ROOTFILE}"/>'
        '<rootfile full-path="./OEBPS/content.opf"/>'
        "</rootfiles></container>"
    ).encode()
    data = epub_package(opf_xml(), container=container)
    info = _import(data).native
    assert info.rootfile == _ROOTFILE


def test_epub_multiple_rootfiles_require_explicit_rendition_selection():
    alternate = "OEBPS/alternate.opf"
    data = epub_package(
        opf_xml(version="3.0"),
        rootfiles=(_ROOTFILE, alternate),
        assets=(
            (
                alternate,
                opf_xml(
                    version="2.0",
                    metadata="<dc:title>Alternate Rendition</dc:title>",
                ),
            ),
        ),
    )
    with pytest.raises(PackageError) as caught:
        _import(data)
    message = str(caught.value)
    assert _ROOTFILE in message
    assert alternate in message
    for requested in (alternate, "./OEBPS/../OEBPS/alternate.opf"):
        info = _import(data, EpubImportAdapter(rootfile=requested)).native
        assert info.rootfile == alternate
        assert info.version == "2.0"
        assert info.metadata == (("title", "Alternate Rendition"),)


@pytest.mark.parametrize(
    "requested, match",
    [
        ("OEBPS/../../escape.opf", "escapes its root"),
        ("OEBPS/missing.opf", "no part named"),
        ("OEBPS/other.opf", "must be declared"),
    ],
)
def test_epub_explicit_rootfile_must_be_a_declared_existing_part(requested, match):
    data = epub_package(
        opf_xml(),
        rootfiles=(_ROOTFILE, "OEBPS/alternate.opf"),
        assets=(
            ("OEBPS/alternate.opf", opf_xml()),
            ("OEBPS/other.opf", opf_xml()),
        ),
    )
    with pytest.raises(PackageError, match=match):
        _import(data, EpubImportAdapter(rootfile=requested))


def test_epub_missing_container_is_rejected():
    data = epub_bytes([(_ROOTFILE, opf_xml())])
    with pytest.raises(PackageError, match=r"META-INF/container\.xml"):
        _import(data)


@pytest.mark.parametrize(
    "container, match",
    [
        (b"<container", "META-INF/container.xml"),
        (
            b'<container xmlns="urn:not-the-container-namespace"><rootfiles/></container>',
            "unexpected EPUB container root",
        ),
        (
            f'<!DOCTYPE container><container xmlns="{_CONTAINER_NS}"><rootfiles/></container>'.encode(),
            "META-INF/container.xml",
        ),
        (
            f'<container xmlns="{_CONTAINER_NS}"><rootfiles/></container>'.encode(),
            "no rootfile",
        ),
        (
            f'<container xmlns="{_CONTAINER_NS}"><rootfiles>'
            '<rootfile media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>".encode(),
            "missing full-path",
        ),
        (
            f'<container xmlns="{_CONTAINER_NS}"><rootfiles>'
            '<rootfile full-path="OEBPS/missing.opf"/>'
            "</rootfiles></container>".encode(),
            "no part named",
        ),
    ],
)
def test_epub_malformed_container_is_rejected(container, match):
    data = epub_package(opf_xml(), container=container)
    with pytest.raises(PackageError, match=match):
        _import(data)


@pytest.mark.parametrize(
    "opf, match",
    [
        (b"<package", "OEBPS/content.opf"),
        (
            f'<!DOCTYPE package><package xmlns="{_OPF_NS}"/>'.encode(),
            "OEBPS/content.opf",
        ),
        (
            f'<not-package xmlns="{_OPF_NS}"/>'.encode(),
            "unexpected EPUB package root",
        ),
        (opf_xml(metadata=None), "metadata"),
        (opf_xml(manifest=None), "manifest"),
        (opf_xml(spine=None), "spine"),
        (opf_xml().replace(b"</package>", b"<metadata/></package>"), "metadata"),
    ],
)
def test_epub_malformed_package_document_is_rejected(opf, match):
    data = epub_package(opf)
    with pytest.raises(PackageError, match=match):
        _import(data)


@pytest.mark.parametrize(
    "manifest, match",
    [
        ("", "no items"),
        ('<item href="a.xhtml" media-type="application/xhtml+xml"/>', "item metadata"),
        ('<item id="a" media-type="application/xhtml+xml"/>', "item metadata"),
        ('<item id="a" href="a.xhtml"/>', "item metadata"),
        (
            '<item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>\n'
            '<item id="a" href="b.xhtml" media-type="application/xhtml+xml"/>',
            "item metadata",
        ),
    ],
)
def test_epub_malformed_manifest_is_rejected(manifest, match):
    data = epub_package(opf_xml(manifest=manifest))
    with pytest.raises(PackageError, match=match):
        _import(data)


@pytest.mark.parametrize(
    "spine, match",
    [
        ("", "no items"),
        ('<itemref linear="yes"/>', "idref"),
        ('<itemref idref="ch1" linear="maybe"/>', "linear"),
    ],
)
def test_epub_malformed_spine_is_rejected(spine, match):
    data = epub_package(opf_xml(spine=spine))
    with pytest.raises(PackageError, match=match):
        _import(data)


@pytest.mark.parametrize(
    "guide, match",
    [
        ('<reference href="toc.xhtml"/>', "type and href"),
        ('<reference type="toc"/>', "type and href"),
        (None, "multiple guide"),
    ],
)
def test_epub_malformed_guide_is_rejected(guide, match):
    if guide is None:
        opf = opf_xml(guide='<reference type="toc" href="toc.xhtml"/>').replace(
            b"</package>", b"<guide/></package>"
        )
    else:
        opf = opf_xml(guide=guide)
    data = epub_package(opf)
    with pytest.raises(PackageError, match=match):
        _import(data)


def test_epub_budgets_cover_base64_archive_and_xml_limits():
    data = epub_package(opf_xml())
    with pytest.raises(PackageLimitError, match="max_archive_bytes"):
        _import(data, EpubImportAdapter(limits=PackageLimits(max_archive_bytes=len(data) - 1)))
    (item,) = as_xdm(b"too many bytes")
    with pytest.raises(PackageLimitError, match="max_archive_bytes=4"):
        EpubImportAdapter(limits=PackageLimits(max_archive_bytes=4)).import_occurrence(
            _occurrence(item), AdapterContext("import")
        )
    with pytest.raises(PackageLimitError, match="max_xml_bytes"):
        _import(data, EpubImportAdapter(limits=PackageLimits(max_xml_bytes=16)))


def test_epub_import_requires_binary_or_base64_text():
    context = AdapterContext("import")
    adapter = EpubImportAdapter()
    (string,) = as_xdm("not a binary value")
    element = XdmDocument.parse(b"<part>not-base64!!</part>").root_element
    for item in (string, element):
        with pytest.raises(AdapterExecutionError, match="base64"):
            adapter.import_occurrence(_occurrence(item), context)
    with pytest.raises(PackageError, match="base64"):
        adapter.import_occurrence(_occurrence(element.children[0]), context)


def test_epub_rejects_wrong_occurrence_and_context_types():
    adapter = EpubImportAdapter()
    (item,) = as_xdm(b"data")
    with pytest.raises(TypeError, match="occurrence"):
        adapter.import_occurrence(item, AdapterContext("import"))
    with pytest.raises(TypeError, match="context"):
        adapter.import_occurrence(_occurrence(item), "import")


def test_pipeline_imports_a_selected_epub_text_occurrence():
    data = epub_package(opf_xml(metadata="<dc:title>Pipeline Book</dc:title>"))
    source = XdmDocument.parse(b"<attachment>" + b64encode(data) + b"</attachment>")
    document = PipelineDocument(
        (source,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("attachments.xml")),
    )
    builder = PlanBuilder()
    builder.select("attachment", source="input", selector=XPathSelector("/attachment/text()"))
    builder.import_occurrences("epub", source="attachment", using=EpubImportAdapter())

    result = execute_plan(builder.build("epub"), document)

    (imported,) = result.actions["epub"].occurrences
    assert imported.document.tree.root_element.name == f"{{{_OPF_NS}}}package"
    assert imported.native.metadata == (("title", "Pipeline Book"),)
    assert imported.document.provenance.parents == (document.provenance,)
    assert "import.epub.xdm" in result.provenance.adapter_ids
