"""The installed Pandoc XML formula, its grammar pins and its real CLI route."""

import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest

from pyxsd.catalog import CatalogLock, CatalogResourcePolicy, ResourceCache, VerifiedResourceStore
from pyxsd.pipeline import DocumentProvenance, FormatRef, Pipeline, PipelineDocument, SourceRef
from pyxsd.providers import ProviderRegistry
from pyxsd.relaxng import compile as compile_relaxng
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.xdm import XdmDocument

NS = "catalog:pyxsd.official"
FORMULA = f"{NS}/formula/xhtml-docx@1"
IMPLEMENTATION = f"{NS}/implementation/xhtml-docx-pandoc@1"
AST_MEDIA = "application/vnd.pandoc.ast+xml"
DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
UPSTREAM = "resource/pandoc-xml-rnc@3.8"
VALIDATION = "resource/pandoc-xml-validation-rnc@1"
UPSTREAM_URL = "https://raw.githubusercontent.com/jgm/pandoc/3.8/tools/pandoc-xml.rnc"
PROVIDER = f"{NS}/provider/pandoc@adapter-1"


def test_pandoc_ast_contract_is_rnc_backed_xml(catalog, tmp_path):
    ast = catalog.get(f"{NS}/format/pandoc-ast@2")
    assert ast.media_type == AST_MEDIA
    assert ast.representation == "xdm-document"
    assert ast.root_local_names == ("Pandoc",)
    assert ast.root_namespaces == ()
    json_ast = catalog.get(f"{NS}/format/pandoc-ast@1")
    assert json_ast.media_type == "application/vnd.pandoc.ast+json"
    assert json_ast.representation == "xdm-map"
    docx = catalog.get(f"{NS}/format/docx@1")
    assert (docx.media_type, docx.representation, docx.extensions) == (
        DOCX_MEDIA,
        "binary",
        ("docx",),
    )

    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    grammars = {}
    for name, file, digest, size in (
        (
            UPSTREAM,
            "pandoc-xml.rnc",
            "294e5160e2f2eed05f5bbab53b872ccb8509137522df1fc43b6c4c333af697ae",
            8586,
        ),
        (
            VALIDATION,
            "pandoc-xml-validation.rnc",
            "c235e604439803494bcac5c0a5c236ab87496fe28d49fe21d8670174369cc08b",
            9617,
        ),
    ):
        resource = catalog.get(f"{NS}/{name}")
        assert resource.path == f"resources/pandoc/{file}"
        assert resource.url is None
        assert UPSTREAM_URL in resource.description
        assert resource.media_type == "application/relax-ng-compact-syntax"
        assert resource.license == "GPL-2.0-or-later"
        assert (resource.sha256, resource.byte_size) == (digest, size)
        data = store.read_local(resource, provenance=resource.provenance).read_bytes()
        assert (sha256(data).hexdigest(), len(data)) == (digest, size)
        assert b"License     : GNU GPL, version 2 or above" in data
        grammars[name] = compile_relaxng(BytesIO(data), syntax="compact")

    assert grammars[UPSTREAM].report.error_count == 6
    schema = grammars[VALIDATION]
    assert not schema.report
    assert schema.parse(BytesIO(b'<Pandoc api-version="1,23"><meta/><blocks/></Pandoc>')).is_valid
    assert not schema.parse(
        BytesIO(b'<Pandoc xmlns="urn:wrong" api-version="1,23"><meta/><blocks/></Pandoc>')
    ).is_valid
    assert not schema.parse(BytesIO(b"<Pandoc><meta/><blocks/></Pandoc>")).is_valid
    assert schema.parse(
        BytesIO(
            b'<Pandoc api-version="1,23"><meta/><blocks><Div level="note">'
            b'<Header level="2"><Link href="https://example.test">Link</Link></Header>'
            b"</Div></blocks></Pandoc>"
        )
    ).is_valid
    assert not schema.parse(
        BytesIO(
            b'<Pandoc api-version="1,23"><meta/><blocks><Header level="bad">Heading</Header>'
            b"</blocks></Pandoc>"
        )
    ).is_valid

    for name, reader, writer in (
        ("xhtml-to-pandoc-ast", "html", "xml"),
        ("pandoc-ast-to-docx", "xml", "docx"),
    ):
        transform = catalog.get(f"{NS}/transform/{name}@1")
        assert transform.settings == {"from": reader, "to": writer, "schema": VALIDATION}
    requirement = catalog.get(f"{NS}/requirement/pandoc-xml@1")
    assert requirement.requires == {"executable": "pandoc", "version": ">=3.8"}
    assert (
        "xml" in requirement.setup["summary"]
        and "reader and writer" in requirement.setup["summary"]
    )
    implementation = catalog.get(IMPLEMENTATION)
    assert str(implementation.formula.to_id()) == FORMULA
    (mode,) = implementation.modes
    assert mode.transport == "cli"
    assert [str(ref.to_id()) for ref in mode.requirements] == [f"{NS}/requirement/pandoc-xml@1"]

    lock = CatalogLock.create(catalog, FORMULA, implementation=IMPLEMENTATION)
    assert lock.verify(catalog) == ()
    locked = json.loads(lock.to_json())
    assert locked["resource_refs"] == {"schema": f"{NS}/{VALIDATION}"}
    assert locked["resources"][f"{NS}/{VALIDATION}"]["sha256"] == (
        "c235e604439803494bcac5c0a5c236ab87496fe28d49fe21d8670174369cc08b"
    )


def test_real_xhtml_docx_formula(catalog, tmp_path):
    registry = ProviderRegistry(catalog=catalog)
    probe = registry.probe(PROVIDER)
    if not probe.available or any(
        "xml" not in probe.details[key].split() for key in ("input_formats", "output_formats")
    ):
        pytest.skip("requires Pandoc with the XML reader and writer")
    policy = CatalogResourcePolicy(
        catalog, RemoteResourcePolicy(), store=VerifiedResourceStore(ResourceCache(tmp_path))
    )
    pipeline = Pipeline(catalog=catalog, providers=registry, resource_policy=policy)
    source_format = FormatRef(
        "application/xhtml+xml", catalog_id=f"{NS}/format/xhtml@1", representation="xdm-document"
    )
    target = FormatRef(DOCX_MEDIA, catalog_id=f"{NS}/format/docx@1", representation="binary")
    tree = XdmDocument.parse(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Example</title></head>'
        b'<body><h1 id="heading">Heading</h1><p>From XHTML to <em>Word</em>.</p></body></html>',
        source_name="example.xhtml",
    )
    document = PipelineDocument(
        (tree,), source_format, provenance=DocumentProvenance(SourceRef("example.xhtml"))
    )
    routes = pipeline.routes(
        document, target, source=source_format, formula=FORMULA, implementation=IMPLEMENTATION
    )
    assert routes.available, routes.blocked
    (candidate,) = routes.available
    result = pipeline.run_route(candidate, document).final_document
    assert result.format == target
    assert result.provenance.parents[0].parents == (document.provenance,)
    assert result.provenance.details["pandoc-version"] == probe.observed_version
    assert result.provenance.details["schema"] == f"{NS}/{VALIDATION}"
    with ZipFile(BytesIO(result.xdm[0].value.to_bytes())) as archive:
        body = XdmDocument.parse(archive.read("word/document.xml"))
        assert "Heading From XHTML to Word." in " ".join(body.string_value.split())
