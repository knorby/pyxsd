"""DOCX import selects the office document and preserves the original parts."""

from base64 import b64encode
from hashlib import sha256
from urllib import request

import pytest

import pyxsd.formats.docx as docx_module
from pyxsd.formats.docx import DocxImportAdapter, DocxPackageInfo, PackageRelationship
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
from .test_package import zip_bytes

pytestmark = pytest.mark.usefixtures("no_extraction")

_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PART_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
)
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
_STRICT_OFFICE_REL = "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument"
_WML = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_CONTENT_TYPES = (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="png" ContentType="image/png"/>'
    f'<Override PartName="/word/document.xml" ContentType="{_PART_CONTENT_TYPE}"/>'
    '<Override PartName="/word/media/asset" ContentType="image/gif"/>'
    "</Types>"
).encode()
_MAIN = f'<w:document xmlns:w="{_WML}"><w:body><w:t>Example</w:t></w:body></w:document>'.encode()
_ASSETS = (
    ("word/header1.xml", b"<header/>"),
    ("word/styles.xml", b"<styles/>"),
    ("word/media/example.png", b"image-bytes"),
    ("word/media/asset", b"another-image"),
    ("customXml/item1.xml", b"<!DOCTYPE custom><custom/>"),
)


def _relationship(rel_id="rMain", rel_type=_OFFICE_REL, target="word/document.xml", mode=""):
    return f'<Relationship Id="{rel_id}" Type="{rel_type}" Target="{target}" {mode}/>'


def _relationships(*members):
    return (f'<Relationships xmlns="{_REL_NS}">' + "".join(members) + "</Relationships>").encode()


def _docx(relationships, *, types=_CONTENT_TYPES, main=_MAIN):
    return zip_bytes(
        (
            ("[Content_Types].xml", types),
            ("_rels/.rels", relationships),
            ("word/document.xml", main),
            *_ASSETS,
        )
    )


def _occurrence(item):
    origin = DocumentProvenance(SourceRef("from.docx"))
    return Occurrence(item, "select", origin, 0, None, None)


@pytest.mark.parametrize("text", [False, True])
@pytest.mark.parametrize("target", ["word/document.xml", "/word/document.xml"])
def test_docx_import_preserves_resources_and_relationships(text, target, monkeypatch):
    def no_fetch(*args, **kwargs):
        pytest.fail("document relationships must not fetch external resources")

    monkeypatch.setattr(request, "urlopen", no_fetch)
    data = _docx(
        _relationships(
            _relationship(target=target),
            _relationship("rLocal", "urn:styles", "word/styles.xml", 'TargetMode="Internal"'),
            _relationship(
                "rRemote", "urn:web", "https://example.test/resource", 'TargetMode="External"'
            ),
            "<!-- relationships can carry comments and whitespace -->",
        )
    )
    if text:
        lexical = b64encode(data).decode("ascii")
        (item,) = XdmDocument.parse(
            f"<doc>{lexical[:50]}\n{lexical[50:]}</doc>".encode()
        ).root_element.children
        assert item.kind is NodeKind.TEXT
    else:
        (item,) = as_xdm(data)
    occurrence = _occurrence(item)
    adapter = DocxImportAdapter()
    assert isinstance(adapter, ImportAdapter)
    assert adapter.adapter_id == "import.docx.xdm"
    assert adapter.config_digest is None
    result = adapter.import_occurrence(occurrence, AdapterContext("open"))
    assert result.native == DocxPackageInfo(
        "word/document.xml",
        (
            PackageRelationship("rMain", _OFFICE_REL, "word/document.xml", False),
            PackageRelationship("rLocal", "urn:styles", "word/styles.xml", False),
            PackageRelationship("rRemote", "urn:web", "https://example.test/resource", True),
        ),
        FormatRef(_DOCX, representation="binary"),
    )
    doc = result.document
    assert doc.format == FormatRef(_DOCX, representation="xdm-document")
    assert doc.tree.root_element.name == f"{{{_WML}}}document"
    assert doc.tree.string_value == "Example"
    assert doc.provenance.action_id == "open"
    assert doc.provenance.parents == (occurrence.origin,)
    prefix = f"package/{sha256(data).hexdigest()}/"
    resources = {r.uri.removeprefix(prefix): r for r in doc.resources.resources}
    assert set(resources) == {name for name, _ in _ASSETS} | {
        "word/document.xml",
        "[Content_Types].xml",
        "_rels/.rels",
    }
    for name, payload in _ASSETS:
        assert resources[name].read_bytes() == payload
        assert resources[name].origin.sha256 == sha256(payload).hexdigest()
    assert resources["word/document.xml"].media_type == _PART_CONTENT_TYPE
    assert resources["word/media/example.png"].media_type == "image/png"
    assert resources["word/media/asset"].media_type == "image/gif"


def test_docx_accepts_the_strict_office_document_relationship():
    data = _docx(_relationships(_relationship(rel_type=_STRICT_OFFICE_REL)))
    (item,) = as_xdm(data)
    adapter = DocxImportAdapter("custom", "a" * 64)
    assert adapter.adapter_id == "custom"
    assert adapter.config_digest == "a" * 64
    result = adapter.import_occurrence(_occurrence(item), AdapterContext("import"))
    assert result.native.main_part == "word/document.xml"


def test_pipeline_imports_a_selected_docx_text_occurrence():
    data = _docx(_relationships(_relationship()))
    source = XdmDocument.parse(b"<attachment>" + b64encode(data) + b"</attachment>")
    document = PipelineDocument(
        (source,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("attachments.xml")),
    )
    builder = PlanBuilder()
    builder.select("attachment", source="input", selector=XPathSelector("/attachment/text()"))
    builder.import_occurrences("docx", source="attachment", using=DocxImportAdapter())

    result = execute_plan(builder.build("docx"), document)

    (imported,) = result.actions["docx"].occurrences
    assert imported.document.tree.string_value == "Example"
    assert imported.native.main_part == "word/document.xml"
    assert imported.document.provenance.parents == (document.provenance,)
    assert "import.docx.xdm" in result.provenance.adapter_ids


@pytest.mark.parametrize(
    "relationships",
    [
        _relationships(),
        _relationships(_relationship(), _relationship("rDuplicate")),
        _relationships(_relationship(target="https://example.test/", mode='TargetMode="External"')),
        _relationships(_relationship(target="../word/document.xml")),
        _relationships(_relationship(target="//word/document.xml")),
        _relationships(_relationship(target="word/missing.xml")),
        _relationships(_relationship(target="word/header1.xml")),
        _relationships(_relationship(), _relationship("rMain", "urn:other")),
        _relationships(_relationship(mode='TargetMode="Unexpected"')),
        _relationships(_relationship(rel_id="")),
        _relationships(_relationship(rel_type="")),
        _relationships(_relationship(target="")),
        b"<Relationships/>",
        b"<broken",
    ],
)
def test_docx_refuses_missing_duplicate_or_unsafe_relationships(relationships):
    (item,) = as_xdm(_docx(relationships))
    with pytest.raises(PackageError):
        DocxImportAdapter().import_occurrence(_occurrence(item), AdapterContext("import"))


@pytest.mark.parametrize(
    "types, main",
    [
        (b"<Types/>", _MAIN),
        (b"<not-xml", _MAIN),
        (_CONTENT_TYPES, b"<not-xml"),
    ],
)
def test_docx_rejects_broken_package_metadata_or_primary_xml(types, main):
    (item,) = as_xdm(_docx(_relationships(_relationship()), types=types, main=main))
    with pytest.raises(PackageError):
        DocxImportAdapter().import_occurrence(_occurrence(item), AdapterContext("import"))


@pytest.mark.parametrize(
    "declaration",
    [
        '<Override PartName="word/document.xml" ContentType="text/xml"/>',
        '<Override PartName="/word/../word/styles.xml" ContentType="text/xml"/>',
        '<Default ContentType="text/xml"/>',
        '<Default Extension="pdf"/>',
        '<Default Extension="png" ContentType="image/jpeg"/>',
    ],
)
def test_docx_rejects_invalid_content_type_declarations(declaration):
    types = _CONTENT_TYPES.replace(b"</Types>", declaration.encode() + b"</Types>")
    (item,) = as_xdm(_docx(_relationships(_relationship()), types=types))
    with pytest.raises(PackageError, match=r"part name|part named|content-type declaration"):
        DocxImportAdapter().import_occurrence(_occurrence(item), AdapterContext("import"))


def test_indented_content_types_retain_only_declared_media():
    types = _CONTENT_TYPES.replace(b"</Types>", b" <!-- comment -->\n</Types>")
    (item,) = as_xdm(_docx(_relationships(_relationship()), types=types))
    outcome = DocxImportAdapter().import_occurrence(_occurrence(item), AdapterContext("import"))
    (header,) = [r for r in outcome.document.resources.resources if r.uri.endswith("/header1.xml")]
    assert header.media_type == "application/xml"


def test_docx_rejects_wrong_occurrence_and_context_types():
    adapter = DocxImportAdapter()
    (item,) = as_xdm(b"data")
    with pytest.raises(TypeError, match="occurrence"):
        adapter.import_occurrence(item, AdapterContext("import"))
    with pytest.raises(TypeError, match="context"):
        adapter.import_occurrence(_occurrence(item), "import")


def test_docx_budgets_base64_before_decoding(monkeypatch):
    monkeypatch.setattr(docx_module, "_PACKAGE_LIMITS", PackageLimits(max_archive_bytes=4))
    (item,) = as_xdm(b"too many bytes")
    with pytest.raises(PackageLimitError, match="max_archive_bytes=4"):
        DocxImportAdapter().import_occurrence(_occurrence(item), AdapterContext("import"))


def test_import_requires_binary_or_base64_text():
    context = AdapterContext("import")
    adapter = DocxImportAdapter()
    (string,) = as_xdm("not a binary value")
    element = XdmDocument.parse(b"<part>not-base64!!</part>").root_element
    for item in (string, element):
        with pytest.raises(AdapterExecutionError, match="base64"):
            adapter.import_occurrence(_occurrence(item), context)
    with pytest.raises(PackageError, match="base64"):
        adapter.import_occurrence(_occurrence(element.children[0]), context)
