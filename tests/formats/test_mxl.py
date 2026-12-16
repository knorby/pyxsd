"""Compressed MusicXML import selects the first rootfile and preserves the package."""

from base64 import b64encode
from hashlib import sha256
from io import BytesIO
from urllib import request
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest

from pyxsd.formats.mxl import (
    MXL_FORMAT,
    MXL_PACKAGE_MEDIA_TYPE,
    MXL_SCORE_MEDIA_TYPE,
    MxlImportAdapter,
    MxlPackageInfo,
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

_ROOTFILE = "score.musicxml"
_ALTERNATE = "alternate.musicxml"
_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"


def container_xml(*rootfiles):
    declarations = []
    for item in rootfiles:
        if isinstance(item, str):
            path, media_type = item, MXL_SCORE_MEDIA_TYPE
        else:
            path, media_type = item
        media = "" if media_type is None else f' media-type="{media_type}"'
        declarations.append(f'<rootfile full-path="{path}"{media}/>')
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<container>\n"
        "  <!-- compressed MusicXML rootfiles -->\n"
        "  <rootfiles>\n"
        f"    {''.join(declarations)}\n"
        "  </rootfiles>\n"
        "</container>"
    ).encode()


def score_xml(root_name="score-partwise", content="<part-list/>"):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<{root_name} version="4.0">{content}</{root_name}>'
    ).encode()


def mxl_bytes(
    entries,
    *,
    mimetype=MXL_PACKAGE_MEDIA_TYPE,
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


def mxl_package(
    score=None,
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
        (_ROOTFILE, score if score is not None else score_xml()),
        *assets,
    ]
    return mxl_bytes(entries, **mimetype)


def _occurrence(item):
    origin = DocumentProvenance(SourceRef("from.mxl"))
    return Occurrence(item, "select", origin, 0, None, None)


def _import(data, adapter=None):
    (item,) = as_xdm(data)
    return (adapter or MxlImportAdapter()).import_occurrence(
        _occurrence(item), AdapterContext("import")
    )


@pytest.mark.parametrize("text", [False, True])
def test_mxl_import_preserves_score_metadata_and_all_package_assets(text, monkeypatch):
    def no_fetch(*args, **kwargs):
        pytest.fail("MXL inspection must not fetch declared resources")

    monkeypatch.setattr(request, "urlopen", no_fetch)
    score = score_xml(
        "score-partwise",
        "<work><work-title>Example Score</work-title></work><part-list/>",
    )
    alternate = b"<score-timewise><unterminated"
    assets = (
        (_ALTERNATE, alternate),
        ("renditions/score.pdf", b"%PDF-1.4\nalternate score"),
        ("assets/preview.mp3", b"\xff\xfb\x90\x00audio"),
        ("assets/cover.png", b"\x89PNG\r\n\x1a\nimage"),
        ("assets/embedded.musicxml", b"<!DOCTYPE score-partwise><broken"),
    )
    data = mxl_package(
        score,
        assets=assets,
        rootfiles=(
            _ROOTFILE,
            (_ALTERNATE, MXL_SCORE_MEDIA_TYPE),
            ("renditions/score.pdf", "application/pdf"),
        ),
    )
    if text:
        lexical = b64encode(data).decode("ascii")
        (item,) = XdmDocument.parse(
            f"<doc>{lexical[:50]}\n{lexical[50:]}</doc>".encode()
        ).root_element.children
        assert item.kind is NodeKind.TEXT
    else:
        (item,) = as_xdm(data)
    adapter = MxlImportAdapter()
    assert isinstance(adapter, ImportAdapter)
    assert adapter.adapter_id == "import.musicxml.mxl"
    assert adapter.limits is None
    assert adapter.config_digest is None
    occurrence = _occurrence(item)
    result = adapter.import_occurrence(occurrence, AdapterContext("open"))
    assert result.native == MxlPackageInfo(
        _ROOTFILE,
        "score-partwise",
        MXL_PACKAGE_MEDIA_TYPE,
        (),
    )
    document = result.document
    assert document.format == MXL_FORMAT
    assert document.format == FormatRef(MXL_SCORE_MEDIA_TYPE, representation="xdm-document")
    assert document.format.media_type == MXL_SCORE_MEDIA_TYPE
    assert document.format.media_type != MXL_PACKAGE_MEDIA_TYPE
    assert document.tree.root_element.local_name == "score-partwise"
    assert document.tree.string_value == "Example Score"
    assert document.tree.document_uri.endswith(_ROOTFILE)
    assert document.provenance.action_id == "open"
    assert document.provenance.parents == (occurrence.origin,)
    assert document.provenance.details["archive_sha256"] == sha256(data).hexdigest()
    assert document.provenance.details["rootfile"] == _ROOTFILE
    prefix = f"package/{sha256(data).hexdigest()}/"
    resources = {r.uri.removeprefix(prefix): r for r in document.resources.resources}
    assert set(resources) == {
        "mimetype",
        "META-INF/container.xml",
        _ROOTFILE,
        *(name for name, _ in assets),
    }
    for name, payload in assets:
        assert resources[name].read_bytes() == payload
        assert resources[name].origin.sha256 == sha256(payload).hexdigest()
    assert resources[_ROOTFILE].media_type == MXL_SCORE_MEDIA_TYPE
    assert resources[_ALTERNATE].media_type == MXL_SCORE_MEDIA_TYPE
    assert resources["renditions/score.pdf"].media_type == "application/pdf"
    assert resources["assets/preview.mp3"].media_type == "application/octet-stream"
    assert resources["assets/cover.png"].media_type == "image/png"


@pytest.mark.parametrize("root_name", ["score-partwise", "score-timewise", "opus"])
def test_mxl_accepts_supported_document_roots(root_name):
    result = _import(mxl_package(score_xml(root_name)))
    assert result.native == MxlPackageInfo(
        _ROOTFILE,
        root_name,
        MXL_PACKAGE_MEDIA_TYPE,
        (),
    )
    assert result.document.tree.root_element.local_name == root_name
    assert result.document.format == MXL_FORMAT


def test_mxl_uses_first_rootfile_and_retains_alternates():
    rootfiles = (
        (_ROOTFILE, MXL_SCORE_MEDIA_TYPE),
        (_ALTERNATE, MXL_SCORE_MEDIA_TYPE),
        ("rendition.pdf", "application/pdf"),
    )
    alternate = score_xml("score-timewise")
    data = mxl_package(
        score_xml("score-partwise"),
        rootfiles=rootfiles,
        assets=(
            (_ALTERNATE, alternate),
            ("rendition.pdf", b"%PDF-1.4 alternate rendition"),
        ),
    )
    result = _import(data)
    assert result.native.rootfile == _ROOTFILE
    assert result.native.root_name == "score-partwise"
    assert result.document.tree.root_element.local_name == "score-partwise"
    prefix = f"package/{sha256(data).hexdigest()}/"
    resources = {r.uri.removeprefix(prefix): r for r in result.document.resources.resources}
    assert resources[_ALTERNATE].read_bytes() == alternate
    assert resources["rendition.pdf"].read_bytes() == b"%PDF-1.4 alternate rendition"
    assert resources["rendition.pdf"].media_type == "application/pdf"


@pytest.mark.parametrize(
    "container",
    [
        container_xml((_ROOTFILE, None)),
        (
            f'<container xmlns="{_CONTAINER_NS}"><rootfiles>'
            f'<rootfile full-path="{_ROOTFILE}" media-type="{MXL_SCORE_MEDIA_TYPE}"/>'
            "</rootfiles></container>"
        ).encode(),
    ],
)
def test_mxl_rootfile_media_type_is_optional_and_container_namespace_is_tolerated(container):
    info = _import(mxl_package(container=container)).native
    assert info.rootfile == _ROOTFILE
    assert info.root_name == "score-partwise"
    assert info.mimetype == MXL_PACKAGE_MEDIA_TYPE
    assert info.mimetype_issues == ()


@pytest.mark.parametrize("declared", [_ROOTFILE, f"./{_ROOTFILE}"])
def test_mxl_normalizes_the_declared_rootfile(declared):
    data = mxl_package(container=container_xml(declared))
    assert _import(data).native.rootfile == _ROOTFILE


def test_mxl_score_root_check_uses_the_local_name():
    score = b'<m:score-timewise xmlns:m="urn:example"><m:measure/></m:score-timewise>'
    result = _import(mxl_package(score))
    assert result.native.root_name == "score-timewise"
    assert result.document.tree.root_element.namespace_uri == "urn:example"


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
            MXL_PACKAGE_MEDIA_TYPE,
            ("mimetype-not-first",),
        ),
        (
            {"mimetype_compression": ZIP_DEFLATED},
            MXL_PACKAGE_MEDIA_TYPE,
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
def test_mxl_mimetype_issues_are_evidence_not_validation(
    kwargs, expected_mimetype, expected_issues
):
    data = mxl_package(**kwargs)
    info = _import(data).native
    assert info.mimetype == expected_mimetype
    assert info.mimetype_issues == expected_issues
    assert info.rootfile == _ROOTFILE


def test_mxl_package_info_snapshots_mimetype_issues():
    issues = ["mimetype-missing"]
    info = MxlPackageInfo(_ROOTFILE, "score-partwise", None, issues)
    issues.append("mimetype-wrong-value")
    assert info.mimetype_issues == ("mimetype-missing",)


def test_mxl_parses_only_the_container_and_first_rootfile(monkeypatch):
    from pyxsd.formats.package import PackageEntry

    original = PackageEntry.as_xdm
    parsed = []

    def recording_as_xdm(self, *args, **kwargs):
        parsed.append(self.name)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PackageEntry, "as_xdm", recording_as_xdm)
    data = mxl_package(
        score_xml("score-partwise"),
        rootfiles=(_ROOTFILE, (_ALTERNATE, MXL_SCORE_MEDIA_TYPE)),
        assets=((_ALTERNATE, b"<score-timewise><unterminated"),),
    )
    _import(data)
    assert parsed == ["META-INF/container.xml", _ROOTFILE]


def test_mxl_missing_container_is_rejected():
    data = mxl_bytes([(_ROOTFILE, score_xml())])
    with pytest.raises(PackageError, match=r"META-INF/container\.xml"):
        _import(data)


@pytest.mark.parametrize(
    "container, match",
    [
        (b"<container", "META-INF/container.xml"),
        (b"<not-container/>", "unexpected MusicXML container root"),
        (
            b'<container xmlns="urn:not-the-container-namespace"><rootfiles/></container>',
            "unexpected MusicXML container root",
        ),
        (b"<container/>", "exactly one rootfiles"),
        (b"<container><rootfiles/><rootfiles/></container>", "exactly one rootfiles"),
        (b"<container><rootfiles/></container>", "no rootfile"),
        (
            b"<container><rootfiles>"
            b'<rootfile media-type="application/vnd.recordare.musicxml+xml"/>'
            b"</rootfiles></container>",
            "missing full-path",
        ),
        (
            b"<container><rootfiles>"
            b'<rootfile full-path="../escape.musicxml"/>'
            b"</rootfiles></container>",
            "escapes its root",
        ),
        (
            b"<container><rootfiles>"
            b'<rootfile full-path="missing.musicxml"/>'
            b"</rootfiles></container>",
            "no part named",
        ),
        (
            (
                b"<container><rootfiles>"
                b'<rootfile full-path="score.musicxml" media-type="application/pdf"/>'
                b"</rootfiles></container>"
            ),
            "unsupported media-type",
        ),
        (
            b"<container><rootfiles>"
            b'<rootfile full-path="score.musicxml"/>'
            b'<rootfile full-path="missing.pdf" media-type="application/pdf"/>'
            b"</rootfiles></container>",
            "no part named",
        ),
        (
            b"<container><rootfiles>"
            b'<rootfile full-path="score.musicxml"/>'
            b'<rootfile media-type="application/pdf"/>'
            b"</rootfiles></container>",
            "missing full-path",
        ),
    ],
)
def test_mxl_malformed_container_is_rejected(container, match):
    data = mxl_package(container=container)
    with pytest.raises(PackageError, match=match):
        _import(data)


@pytest.mark.parametrize(
    "score, match",
    [
        (b"<score-partwise", "score.musicxml"),
        (b"<not-musicxml/>", "unexpected MusicXML root element"),
        (b"<wrapper><score-partwise/></wrapper>", "unexpected MusicXML root element"),
    ],
)
def test_mxl_malformed_score_or_wrong_root_is_rejected(score, match):
    data = mxl_package(score)
    with pytest.raises(PackageError, match=match):
        _import(data)


def test_mxl_rejects_dtds_and_external_entities_without_processing(monkeypatch):
    def no_fetch(*args, **kwargs):
        pytest.fail("MXL parsing must not fetch DTDs or external entities")

    monkeypatch.setattr(request, "urlopen", no_fetch)
    containers = (
        b'<!DOCTYPE container SYSTEM "https://example.test/container.dtd"><container/>',
        b'<!DOCTYPE container [<!ENTITY xxe SYSTEM "https://example.test/entity">]>'
        b"<container>&xxe;</container>",
    )
    for container in containers:
        with pytest.raises(PackageError, match=r"META-INF/container\.xml"):
            _import(mxl_package(container=container))
    scores = (
        b'<!DOCTYPE score-partwise SYSTEM "https://example.test/score.dtd"><score-partwise/>',
        b'<!DOCTYPE score-partwise [<!ENTITY xxe SYSTEM "https://example.test/entity">]>'
        b"<score-partwise>&xxe;</score-partwise>",
    )
    for score in scores:
        with pytest.raises(PackageError, match=r"score\.musicxml"):
            _import(mxl_package(score))


def test_mxl_xml_and_archive_budgets_raise_limit_errors():
    nested = score_xml("score-partwise", "<part><measure><note/></measure></part>")
    data = mxl_package(nested)
    with pytest.raises(PackageLimitError, match="max_depth=3"):
        _import(data, MxlImportAdapter(limits=PackageLimits(max_xml_depth=3)))

    container = container_xml((_ROOTFILE, None))
    large_score = score_xml(
        "score-partwise",
        "<work><work-title>" + "x" * 400 + "</work-title></work><part-list/>",
    )
    data = mxl_package(large_score, container=container)
    limit = len(container) + 10
    assert len(container) < limit < len(large_score)
    with pytest.raises(PackageLimitError, match=f"max_xml_bytes={limit}"):
        _import(data, MxlImportAdapter(limits=PackageLimits(max_xml_bytes=limit)))
    with pytest.raises(PackageLimitError, match="max_xml_bytes=10"):
        _import(data, MxlImportAdapter(limits=PackageLimits(max_xml_bytes=10)))
    with pytest.raises(PackageLimitError, match="max_archive_bytes"):
        _import(
            data,
            MxlImportAdapter(limits=PackageLimits(max_archive_bytes=len(data) - 1)),
        )

    (item,) = as_xdm(b"too many bytes")
    with pytest.raises(PackageLimitError, match="max_archive_bytes=4"):
        MxlImportAdapter(limits=PackageLimits(max_archive_bytes=4)).import_occurrence(
            _occurrence(item), AdapterContext("import")
        )


def test_mxl_import_requires_binary_or_base64_text():
    context = AdapterContext("import")
    adapter = MxlImportAdapter()
    (string,) = as_xdm("not a binary value")
    element = XdmDocument.parse(b"<part>not-base64!!</part>").root_element
    for item in (string, element):
        with pytest.raises(AdapterExecutionError, match="base64"):
            adapter.import_occurrence(_occurrence(item), context)
    with pytest.raises(PackageError, match="base64"):
        adapter.import_occurrence(_occurrence(element.children[0]), context)


def test_mxl_rejects_wrong_occurrence_and_context_types():
    adapter = MxlImportAdapter()
    (item,) = as_xdm(b"data")
    with pytest.raises(TypeError, match="occurrence"):
        adapter.import_occurrence(item, AdapterContext("import"))
    with pytest.raises(TypeError, match="context"):
        adapter.import_occurrence(_occurrence(item), "import")


def test_mxl_adapter_configuration():
    data = mxl_package()
    (item,) = as_xdm(data)
    adapter = MxlImportAdapter("custom.mxl", PackageLimits(max_entries=64), "a" * 64)
    assert adapter.adapter_id == "custom.mxl"
    assert adapter.limits == PackageLimits(max_entries=64)
    assert adapter.config_digest == "a" * 64
    result = adapter.import_occurrence(_occurrence(item), AdapterContext("import"))
    assert result.native.rootfile == _ROOTFILE


def test_pipeline_imports_a_selected_mxl_text_occurrence():
    data = mxl_package(
        score_xml(
            "score-partwise",
            "<work><work-title>Pipeline Score</work-title></work><part-list/>",
        )
    )
    source = XdmDocument.parse(b"<attachment>" + b64encode(data) + b"</attachment>")
    document = PipelineDocument(
        (source,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("attachments.xml")),
    )
    builder = PlanBuilder()
    builder.select("attachment", source="input", selector=XPathSelector("/attachment/text()"))
    builder.import_occurrences("mxl", source="attachment", using=MxlImportAdapter())

    result = execute_plan(builder.build("mxl"), document)

    (imported,) = result.actions["mxl"].occurrences
    assert imported.document.tree.root_element.local_name == "score-partwise"
    assert imported.document.tree.string_value == "Pipeline Score"
    assert imported.native.root_name == "score-partwise"
    assert imported.document.provenance.parents == (document.provenance,)
    assert "import.musicxml.mxl" in result.provenance.adapter_ids
