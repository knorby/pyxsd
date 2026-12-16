"""Detect declared ZIP member evidence without selecting a source format."""

from dataclasses import replace
from zipfile import ZipFile

import pytest

from pyxsd.catalog import FormatRecord
from pyxsd.formats.mxl import MXL_FORMAT, MXL_PACKAGE_MEDIA_TYPE, MXL_SCORE_MEDIA_TYPE
from pyxsd.formats.package import PackageContents
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.pipeline.formats import FormatRegistry
from pyxsd.xdm import as_xdm
from pyxsd.xdm.nodes import XdmDocument

from .test_package import zip_bytes

_DOCX = FormatRecord(
    namespace="test",
    name="docx",
    revision="1",
    representation="binary",
    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    extensions=("docx",),
    package_members=("[Content_Types].xml", "_rels/.rels"),
)
_EPUB = FormatRecord(
    namespace="test",
    name="epub",
    revision="1",
    representation="binary",
    media_type="application/epub+zip",
    extensions=("epub",),
    package_members=("META-INF/container.xml", "OEBPS/content.opf"),
)
_MXL = FormatRecord(
    namespace="test",
    name="mxl",
    revision="1",
    representation="binary",
    media_type=MXL_PACKAGE_MEDIA_TYPE,
    extensions=("mxl",),
    package_members=("META-INF/container.xml",),
)
_MUSICXML = FormatRecord(
    namespace="test",
    name="musicxml",
    revision="1",
    representation="xdm-document",
    media_type=MXL_SCORE_MEDIA_TYPE,
    extensions=("musicxml",),
    root_local_names=("score-partwise", "score-timewise", "opus"),
)
_ZIP = FormatRecord(
    namespace="test",
    name="zip",
    revision="1",
    representation="binary",
    media_type="application/zip",
)


def _inspect(data, name="no-extension", *, records=(_DOCX, _ZIP)):
    doc = PipelineDocument(
        as_xdm(data),
        FormatRef("application/octet-stream"),
        provenance=DocumentProvenance(SourceRef(name)),
    )
    return FormatRegistry(records).inspect(doc).formats


def test_detection_uses_zip_names_without_reading_any_members(monkeypatch):
    data = zip_bytes([("[Content_Types].xml", b"metadata"), ("_rels/.rels", b"metadata")])

    def no_reads(*args, **kwargs):
        pytest.fail("binary package detection must use only metadata")

    monkeypatch.setattr(ZipFile, "read", no_reads)
    inspection = _inspect(data)
    assert inspection.selected is None
    docx = next(item for item in inspection.candidates if item.record_id == _DOCX.id)
    assert [(e.code, e.value, e.origin) for e in docx.evidence] == [
        ("package-member", "[Content_Types].xml", "zip-central-directory"),
        ("package-member", "_rels/.rels", "zip-central-directory"),
    ]
    assert inspection.select(docx.candidate_id).explicit is True


@pytest.mark.parametrize(
    "data",
    [
        b"[Content_Types].xml _rels/.rels",
        b"PK\x03\x04invalid ZIP",
        zip_bytes([("ordinary.txt", b"plain")]),
        zip_bytes([("[Content_Types].xml", b"partial")]),
        zip_bytes([("../escape", b"unsafe"), ("[Content_Types].xml", b"a"), ("_rels/.rels", b"b")]),
        zip_bytes(
            [("[Content_Types].xml", b"a"), ("_rels/.rels", b"b")]
            + [(f"extra/{i}", b"") for i in range(4095)]
        ),
    ],
)
def test_non_zip_partial_invalid_or_over_budget_has_no_docx_member_evidence(data):
    inspection = _inspect(data, "report.docx")
    assert inspection.selected is None
    docx = next(item for item in inspection.candidates if item.record_id == _DOCX.id)
    assert [(e.code, e.value) for e in docx.evidence] == [("suffix", "docx")]


def test_generic_zip_is_not_docx_without_evidence():
    inspection = _inspect(zip_bytes([("ordinary.txt", b"plain")]))
    assert [candidate.record_id for candidate in inspection.candidates] == [_ZIP.id]
    assert inspection.selected is None


def test_epub_detection_requires_container_and_package_document_evidence():
    data = zip_bytes(
        [
            ("META-INF/container.xml", b"container"),
            ("OEBPS/content.opf", b"package"),
        ]
    )
    inspection = _inspect(data, records=(_EPUB, _ZIP))
    assert inspection.selected is None
    epub = next(item for item in inspection.candidates if item.record_id == _EPUB.id)
    assert [(e.code, e.value, e.origin) for e in epub.evidence] == [
        ("package-member", "META-INF/container.xml", "zip-central-directory"),
        ("package-member", "OEBPS/content.opf", "zip-central-directory"),
    ]
    assert inspection.select(epub.candidate_id).explicit is True


@pytest.mark.parametrize(
    "data",
    [
        zip_bytes([("ordinary.txt", b"plain")]),
        zip_bytes([("META-INF/container.xml", b"container")]),
        zip_bytes([("OEBPS/content.opf", b"package")]),
        b"PK\x03\x04not a ZIP",
    ],
)
def test_epub_extension_alone_does_not_add_container_or_package_evidence(data):
    inspection = _inspect(data, "book.epub", records=(_EPUB, _ZIP))
    assert inspection.selected is None
    epub = next(item for item in inspection.candidates if item.record_id == _EPUB.id)
    assert [(e.code, e.value) for e in epub.evidence] == [("suffix", "epub")]


@pytest.mark.parametrize(
    "entries",
    [
        [("META-INF/container.xml", b"container"), ("score.musicxml", b"score")],
        [
            ("mimetype", b"application/vnd.recordare.musicxml"),
            ("META-INF/container.xml", b"container"),
            ("score.musicxml", b"score"),
        ],
    ],
)
def test_mxl_detection_uses_container_evidence_with_or_without_mimetype(entries):
    inspection = _inspect(zip_bytes(entries), records=(_MXL, _ZIP))
    assert inspection.selected is None
    mxl = next(item for item in inspection.candidates if item.record_id == _MXL.id)
    assert [(e.code, e.value, e.origin) for e in mxl.evidence] == [
        ("package-member", "META-INF/container.xml", "zip-central-directory"),
    ]
    assert mxl.format == FormatRef(
        MXL_PACKAGE_MEDIA_TYPE,
        catalog_id=str(_MXL.id),
        representation="binary",
    )
    assert mxl.format != MXL_FORMAT
    assert inspection.select(mxl.candidate_id).explicit is True


@pytest.mark.parametrize(
    "data",
    [
        zip_bytes([("ordinary.txt", b"plain")]),
        zip_bytes([("mimetype", b"application/vnd.recordare.musicxml")]),
        b"PK\x03\x04not a ZIP",
    ],
)
def test_mxl_extension_or_mimetype_alone_does_not_add_container_evidence(data):
    inspection = _inspect(data, "score.mxl", records=(_MXL, _ZIP))
    assert inspection.selected is None
    mxl = next(item for item in inspection.candidates if item.record_id == _MXL.id)
    assert [(e.code, e.value) for e in mxl.evidence] == [("suffix", "mxl")]


def test_compressed_and_uncompressed_musicxml_candidates_keep_distinct_formats():
    assert FormatRef(MXL_SCORE_MEDIA_TYPE, representation="xdm-document") == MXL_FORMAT
    assert MXL_FORMAT.media_type == "application/vnd.recordare.musicxml+xml"
    assert MXL_FORMAT.media_type != MXL_PACKAGE_MEDIA_TYPE
    assert FormatRef(MXL_PACKAGE_MEDIA_TYPE, representation="binary") != MXL_FORMAT

    compressed = _inspect(
        zip_bytes([("META-INF/container.xml", b"container")]),
        records=(_MXL, _MUSICXML),
    )
    mxl = next(item for item in compressed.candidates if item.record_id == _MXL.id)
    assert mxl.format == FormatRef(
        MXL_PACKAGE_MEDIA_TYPE,
        catalog_id=str(_MXL.id),
        representation="binary",
    )

    score = PipelineDocument(
        (XdmDocument.parse(b'<score-partwise version="4.0"/>'),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("score.musicxml")),
    )
    uncompressed = FormatRegistry((_MXL, _MUSICXML)).inspect(score).formats
    musicxml = next(item for item in uncompressed.candidates if item.record_id == _MUSICXML.id)
    assert musicxml.format == replace(MXL_FORMAT, catalog_id=str(_MUSICXML.id))
    assert [(e.code, e.value) for e in musicxml.evidence] == [
        ("root-name", "score-partwise"),
        ("suffix", "musicxml"),
    ]
    assert mxl.format != musicxml.format
    assert mxl.format.media_type != musicxml.format.media_type


def test_applicable_records_share_one_package_index(monkeypatch):
    index = PackageContents.from_bytes
    calls = []

    def record_index(data):
        calls.append(data)
        return index(data)

    monkeypatch.setattr(PackageContents, "from_bytes", staticmethod(record_index))
    data = zip_bytes([("[Content_Types].xml", b"metadata"), ("_rels/.rels", b"metadata")])
    alternate = replace(_DOCX, name="other-docx")
    inspection = _inspect(data, records=(_DOCX, alternate))
    assert {item.record_id for item in inspection.candidates} == {_DOCX.id, alternate.id}
    assert inspection.ambiguous and inspection.selected is None
    assert calls == [data]
