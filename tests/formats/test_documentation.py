"""User-facing contracts for packaged formats, HTML recovery, and Pandoc routes."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import fields
from importlib import import_module
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from pyxsd.formats.docx import DocxImportAdapter
from pyxsd.formats.epub import EpubImportAdapter
from pyxsd.formats.mxl import (
    MXL_FORMAT,
    MXL_PACKAGE_MEDIA_TYPE,
    MXL_SCORE_MEDIA_TYPE,
    MxlImportAdapter,
)
from pyxsd.formats.package import PackageContents, PackageError, PackageLimits
from pyxsd.pipeline import FormatRef

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
GUIDE = DOCS / "formats.md"
CATALOG = ROOT / "catalog"
CATALOG_SRC = CATALOG / "src"

PUBLIC_MODULES = {
    "pyxsd.formats": None,
    "pyxsd.formats.package": {
        "PackageContents",
        "PackageEntry",
        "PackageError",
        "PackageLimitError",
        "PackageLimits",
    },
    "pyxsd.formats.docx": {
        "DocxImportAdapter",
        "DocxPackageInfo",
        "PackageRelationship",
    },
    "pyxsd.formats.epub": {
        "EpubGuideReference",
        "EpubImportAdapter",
        "EpubManifestItem",
        "EpubPackageInfo",
        "EpubSpineItem",
    },
    "pyxsd.formats.mxl": {
        "MXL_FORMAT",
        "MXL_PACKAGE_MEDIA_TYPE",
        "MXL_SCORE_MEDIA_TYPE",
        "MxlImportAdapter",
        "MxlPackageInfo",
    },
}

CATALOG_ADAPTER_EXPORTS = {
    "html5lib.py": {
        "HTML_FORMAT",
        "Html5libProvider",
        "HtmlImportAdapter",
        "HtmlImportIssue",
        "HtmlImportReport",
        "provider",
    },
    "pandoc.py": {
        "PANDOC_AST_FORMAT",
        "PANDOC_XML_AST_FORMAT",
        "PandocExportAdapter",
        "PandocImportAdapter",
        "PandocLimits",
        "PandocProvider",
        "provider",
    },
}


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _public_api_modules() -> set[str]:
    module = ast.parse(_read("docs/conf.py"))
    for statement in module.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "PUBLIC_API_MODULES"
            for target in statement.targets
        ):
            return set(ast.literal_eval(statement.value.args[0]))
    raise AssertionError("PUBLIC_API_MODULES not found in docs/conf.py")


def _python_blocks(markdown: str) -> list[str]:
    blocks = []
    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        if lines[index].startswith("```python"):
            body = []
            index += 1
            while index < len(lines) and not lines[index].startswith("```"):
                body.append(lines[index])
                index += 1
            blocks.append("\n".join(body))
        index += 1
    return blocks


def _module_all(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            return set(ast.literal_eval(node.value))
    raise AssertionError(f"__all__ not found in {path}")


def test_formats_guide_is_indexed_and_linked() -> None:
    assert GUIDE.is_file(), "docs/formats.md must document landed format support"
    index = _read("docs/index.md")
    toctree_blocks = re.findall(r"```\{toctree\}\n(.*?)```", index, re.S)
    entries = {line.strip() for block in toctree_blocks for line in block.splitlines()}
    assert "formats" in entries
    assert "{doc}`formats`" in index
    for page in ("docs/api.md", "docs/pipelines.md", "docs/data-workflows.md"):
        assert "{doc}`formats`" in _read(page), page
    assert "formats.html" in _read("README.md")


def test_formats_modules_are_registered_and_exports_are_documented() -> None:
    registered = _public_api_modules()
    assert set(PUBLIC_MODULES) <= registered
    guide = _read("docs/formats.md")
    for module_name, expected in PUBLIC_MODULES.items():
        module = import_module(module_name)
        assert module.__doc__ and module.__doc__.strip(), module_name
        if expected is None:
            continue
        assert set(module.__all__) == expected
        assert len(module.__all__) == len(expected)
        for name in expected:
            assert hasattr(module, name), (module_name, name)
            assert name in guide, (module_name, name)


def test_catalog_records_and_provider_modules_match_docs() -> None:
    guide = _read("docs/formats.md")
    project = tomllib.loads((CATALOG / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == []
    assert project["optional-dependencies"]["html5lib"] == ["html5lib>=1.1"]
    assert project["entry-points"]["pyxsd.providers"]["html5lib"] == (
        "pyxsd_catalog.adapters.html5lib:provider"
    )
    assert project["entry-points"]["pyxsd.providers"]["pandoc"] == (
        "pyxsd_catalog.adapters.pandoc:provider"
    )
    assert "pyxsd-catalog[html5lib]" in guide
    assert "pyxsd_catalog.adapters.html5lib:provider" in guide
    assert "pyxsd_catalog.adapters.pandoc:provider" in guide
    assert "no base dependencies" in guide.lower() or "no dependencies of its own" in guide

    for exported, names in CATALOG_ADAPTER_EXPORTS.items():
        path = CATALOG_SRC / "pyxsd_catalog" / "adapters" / exported
        assert _module_all(path) == names
        for name in names:
            assert name in guide, (exported, name)

    for manifest_name in ("html5lib.toml", "pandoc.toml", "pandoc-xml.toml"):
        manifest = tomllib.loads(
            (CATALOG_SRC / "pyxsd_catalog" / "manifests" / manifest_name).read_text(
                encoding="utf-8"
            )
        )
        assert manifest["catalog_version"] == 2
        assert manifest["namespace"] == "pyxsd.official"
        for section in (
            "formats",
            "providers",
            "requirements",
            "resources",
            "transforms",
            "formulas",
            "implementations",
        ):
            for name, record in manifest.get(section, {}).items():
                reference = f"catalog:pyxsd.official/{section[:-1]}/{name}@{record['revision']}"
                assert reference in guide, reference
                if section == "formats":
                    assert record["media_type"] in guide
                    assert record["representation"] in guide
                    for extension in record.get("extensions", ()):
                        assert extension in guide
                elif section == "providers":
                    for capability in record["capabilities"]:
                        assert capability in guide
                    assert record["entry_point"] in guide
                    assert record["distribution"] in guide
                elif section == "requirements":
                    requires = record["requires"]
                    if "extra" in requires:
                        assert requires["extra"] in guide
                    if "executable" in requires:
                        assert requires["executable"] in guide
                        assert f"Pandoc {requires['version'].removeprefix('>=')} or later" in guide
                elif section == "resources":
                    assert record["media_type"] in guide
                    assert record["license"] in guide


def test_support_matrices_match_implemented_limits_and_formats() -> None:
    guide = _read("docs/formats.md")
    compact = guide.replace(",", "")
    limits = PackageLimits()
    for field in fields(PackageLimits):
        assert field.name in guide
        assert str(getattr(limits, field.name)) in compact, field.name

    from pyxsd_catalog.adapters.pandoc import PandocLimits

    pandoc_limits = PandocLimits()
    for field in fields(PandocLimits):
        assert field.name in guide
        assert str(getattr(pandoc_limits, field.name)) in compact, field.name

    for adapter in (DocxImportAdapter(), EpubImportAdapter(), MxlImportAdapter()):
        assert adapter.adapter_id in guide
    from pyxsd_catalog.adapters.html5lib import HTML_FORMAT, HtmlImportAdapter
    from pyxsd_catalog.adapters.pandoc import PandocExportAdapter, PandocImportAdapter

    assert HtmlImportAdapter().adapter_id in guide
    assert HTML_FORMAT.media_type in guide
    assert HTML_FORMAT.representation in guide
    assert PandocImportAdapter.adapter_id in guide
    assert PandocExportAdapter.adapter_id in guide
    assert "import.yaml.document" in guide
    assert "application/yaml" in guide
    assert "xdm-sequence" in guide
    assert "application/vnd.pandoc.ast+json" in guide
    assert "xdm-map" in guide
    assert "application/vnd.openxmlformats-officedocument.wordprocessingml.document" in guide
    assert "application/epub+zip" in guide
    assert MXL_PACKAGE_MEDIA_TYPE in guide
    assert MXL_SCORE_MEDIA_TYPE in guide
    assert FormatRef(MXL_SCORE_MEDIA_TYPE, representation="xdm-document") == MXL_FORMAT
    assert MXL_FORMAT.media_type in guide
    assert MXL_FORMAT.representation in guide


def test_format_guide_states_package_html_and_pandoc_boundaries() -> None:
    guide = _flat(_read("docs/formats.md"))
    for phrase in (
        "PackageContents.from_bytes",
        "PackageEntry",
        "resource_bag",
        "PackageError",
        "PackageLimitError",
        "DocxPackageInfo",
        "EpubPackageInfo",
        "MxlPackageInfo",
        "zip-central-directory",
        "package-member",
        "central directory",
        "mimetype-missing",
        "mimetype-not-first",
        "mimetype-compressed",
        "mimetype-wrong-value",
        "no extraction",
        "no network",
        "no DTD validation",
        "parse.html5.xdm",
        "transform.pandoc",
        "PyYAML>=6",
        "pyxsd[yaml]",
        "pyxsd-catalog[html5lib]",
        "html5lib>=1.1",
        "Pandoc 3 or later",
        "--sandbox",
        "--from=",
        "--to=",
        "-o -",
        "--standalone",
        "--version",
        "--list-input-formats",
        "--list-output-formats",
        "chunkedhtml",
        "no script is executed",
        "does not fetch",
        "never installs",
        "lazy",
    ):
        assert phrase in guide, phrase
    for boundary in (
        "PDF",
        "Lua",
        "template",
        "defaults",
        "extract-media",
        "resource path",
        "URL",
        "exactly one endpoint",
        "64 MiB",
        "16 MiB",
        "1 MiB",
    ):
        assert boundary in guide, boundary


def test_format_guide_avoids_unlanded_claims_and_markers() -> None:
    guide = _flat(_read("docs/formats.md")).lower()
    for forbidden in (
        "xproc",
        "xinclude",
        "xslt replacement",
        "browser xslt",
        "generated by",
        "rendered by",
        "docs/superpowers",
        "/users/",
        "automatically installs",
        "will install",
        "pdf engine is supported",
        "dtd validation is supported",
        "validates dtds",
    ):
        assert forbidden not in guide, forbidden
    assert not re.search(r"\bD\d+\b", _read("docs/formats.md"))
    # The only DTD statements are boundaries, not feature claims.
    assert "no dtd validation" in guide
    assert "pdf" in guide and ("rejected" in guide or "not available" in guide)


def test_format_guide_distinguishes_html_namespaces_and_pandoc_output_shapes() -> None:
    html, pandoc = _read("docs/formats.md").split("## Sandboxed Pandoc AST routes", 1)
    recovery = _flat(html.rsplit("`HtmlImportAdapter` has adapter ID", 1)[1].split("\n\n", 1)[0])
    assert "HTML elements use the XHTML namespace" in recovery
    assert "SVG and MathML elements and XLink attributes retain their own namespaces" in recovery
    assert "all recovered elements" not in recovery
    for representation, result in (
        ("`xdm-sequence` or unspecified", "One `xs:string` atomic decoded from UTF-8"),
        ("`binary`", "One `xs:base64Binary` atomic"),
        ("`xdm-document`", "One parsed `XdmDocument`; XML fragments are rejected"),
    ):
        assert f"| {representation} | {result} |" in pandoc
    assert (
        "`application/xhtml+xml` document targets require an `html` root in the XHTML namespace."
        in _flat(pandoc)
    )
    assert "string atomic for text, XHTML, or document targets" not in _flat(pandoc)


def test_format_guide_separates_metadata_preflight_from_lazy_payload_verification() -> None:
    guide = _flat(_read("docs/formats.md")).lower()
    assert "incorrect sizes or crcs" not in guide
    assert "keep every other part lazy" not in guide
    for phrase in (
        "container metadata and directory geometry",
        "declared sizes and ratios",
        "payload verification is lazy",
        "expanded size, crc, and deflate integrity",
        "packageentry.read()",
        "resource-bag bytes on import",
        "without xml parsing",
        "only the selected metadata parts and primary document are parsed as xml",
        "only the primary document becomes xdm",
    ):
        assert phrase in guide, phrase


def test_metadata_index_does_not_hide_lazy_crc_failure() -> None:
    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("part.bin", b"payload")
    data = bytearray(stream.getvalue())
    central = data.index(b"PK\x01\x02")
    data[central + 16] ^= 0xFF  # CRC-32 field in the central directory.
    package = PackageContents.from_bytes(data)
    assert [entry.name for entry in package.entries] == ["part.bin"]
    with pytest.raises(PackageError, match="CRC mismatch"):
        package.read("part.bin")


def test_capability_lists_name_landed_formats_and_families() -> None:
    for relative in ("README.md", "docs/index.md", "CHANGELOG.md"):
        text = _read(relative)
        flat = _flat(text)
        for token in ("DOCX", "EPUB", "Pandoc", "YAML", "html5lib"):
            assert token in flat, (relative, token)
        for family in ("MusicXML", "BPMN", "CityGML", "OpenDRIVE", "XRechnung"):
            assert family in flat, (relative, family)


def test_formats_guide_python_examples_run() -> None:
    blocks = _python_blocks(_read("docs/formats.md"))
    assert len(blocks) >= 3
    namespaces = []
    for index, source in enumerate(blocks):
        namespace: dict = {}
        exec(compile(source, f"docs/formats.md[{index}]", "exec"), namespace)
        namespaces.append(namespace)
    assert any("docx_outcome" in namespace for namespace in namespaces)
    assert any("html_outcome" in namespace for namespace in namespaces)
    assert any("probe" in namespace for namespace in namespaces)


def test_optional_dependencies_remain_lazy_in_a_fresh_interpreter() -> None:
    script = """
import sys

import pyxsd.formats
import pyxsd.formats.docx
import pyxsd.formats.epub
import pyxsd.formats.mxl
import pyxsd.formats.package
import pyxsd.pipeline
import pyxsd.schemaless
import pyxsd_catalog.adapters.html5lib
import pyxsd_catalog.adapters.pandoc

forbidden = {"html5lib", "yaml", "reportlab", "weasyprint", "pypdf", "pydantic", "pyarrow"}
loaded = {name.split(".", 1)[0] for name in sys.modules}
assert not (forbidden & loaded), sorted(forbidden & loaded)
"""
    environment = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(ROOT / "src"), str(CATALOG_SRC)]),
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    guide = _flat(_read("docs/formats.md")).lower()
    assert "optional" in guide and "lazy" in guide
    for package in ("html5lib", "pyyaml", "pandoc"):
        assert package in guide


def test_pipelines_page_documents_the_landed_import_adapters() -> None:
    pipelines = _flat(_read("docs/pipelines.md")).lower()
    for token in (
        "docx",
        "epub",
        "compressed musicxml",
        "yaml",
        "html5lib",
        "pandoc",
        "package-member",
        "zip-central-directory",
        "xdm-sequence",
        "import.yaml.document",
        "import.docx.xdm",
        "import.epub.xdm",
        "import.musicxml.mxl",
        "import.html5.xdm",
    ):
        assert token in pipelines, token
