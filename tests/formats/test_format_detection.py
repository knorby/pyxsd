"""Detect declared ZIP member evidence without selecting a source format."""

from dataclasses import replace
from zipfile import ZipFile

import pytest

from pyxsd.catalog import FormatRecord
from pyxsd.formats.package import PackageContents
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.pipeline.formats import FormatRegistry
from pyxsd.xdm import as_xdm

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
