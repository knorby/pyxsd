"""Exercise the private catalog's XML AST routes with an actual Pandoc binary."""

import os
import re
import shutil
import subprocess
from base64 import b64decode
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from test_private_extension import (
    AST,
    EDITORIAL,
    EDITORIAL_STEP,
    FORMULA,
    GRAMMAR,
    GRAMMAR_SHA256,
    NESTED_STEPS,
    PROJECT,
    SOURCE,
    STANDARD,
    STANDARD_STEP,
    TARGET,
    XSLT_PROVIDER,
    grammar_for,
    ingredient_document,
    policy_for,
)

from pyxsd.catalog import Catalog, FileCatalogSource, ResourceCache, VerifiedResourceStore
from pyxsd.pipeline import Pipeline, XsltProvider
from pyxsd.providers import ProviderRegistry
from pyxsd.xslt import SerializationParameters, encode_xdm

WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CONVERSIONS = [
    ("--from=html", "--to=xml"),
    ("--from=xml", "--to=docx"),
]


def pandoc_command(executable: str, option: str) -> str:
    return subprocess.check_output([executable, option], text=True, timeout=15)


@pytest.fixture(scope="module")
def real_pandoc() -> tuple[Path, str]:
    executable = shutil.which("pandoc")
    match = (
        re.match(r"pandoc (\d+)\.(\d+)(?:\.\d+)*", pandoc_command(executable, "--version"))
        if executable
        else None
    )
    if match is None or tuple(map(int, match.groups())) < (3, 8):
        reason = "Pandoc 3.8 or later is required for the real XML AST proof"
    elif not all(
        "xml" in pandoc_command(executable, option).splitlines()
        for option in ("--list-input-formats", "--list-output-formats")
    ):
        reason = f"{match[0]} must provide both the xml reader and writer"
    else:
        return Path(executable).resolve(), match[0].removeprefix("pandoc ")
    if os.environ.get("PYXSD_REQUIRE_PANDOC") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


def assert_docx(data: bytes, heading: str, functions: str) -> None:
    assert data.startswith(b"PK\x03\x04")
    with ZipFile(BytesIO(data)) as docx:
        root = ElementTree.fromstring(docx.read("word/document.xml"))
    paragraphs = ["".join(part.itertext()) for part in root.iter(f"{WORD_NS}p")]
    assert "Carthamus tinctorius seed oil" in paragraphs
    assert heading in paragraphs
    assert functions in paragraphs


@pytest.mark.parametrize(
    ("implementation", "first_step", "heading", "functions"),
    [
        (STANDARD, STANDARD_STEP, "Functions", "skin conditioning"),
        (EDITORIAL, EDITORIAL_STEP, "Declared functions", "skin conditioning, emollient"),
    ],
    ids=["standard", "editorial"],
)
def test_private_docx_with_real_pandoc(
    real_pandoc,
    tmp_path,
    monkeypatch,
    record_property,
    implementation,
    first_step,
    heading,
    functions,
):
    executable, release = real_pandoc
    catalog = Catalog.discover(sources=[FileCatalogSource(PROJECT)], installed=True)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    grammar = grammar_for(catalog, store)
    providers = ProviderRegistry(catalog=catalog)
    providers.register(catalog.get(XSLT_PROVIDER), XsltProvider)
    pipeline = Pipeline(
        catalog=catalog, providers=providers, resource_policy=policy_for(catalog, store)
    )
    document = ingredient_document()

    # Observe all child processes while delegating to the real launcher. Only
    # Pandoc probes and the two XML conversions may run (no installer or JSON).
    conversions = []
    popen = subprocess.Popen

    def observe(argv, *args, **kwargs):
        assert Path(argv[0]).resolve() == executable, argv
        options = tuple(argv[1:])
        if options[0] == "--sandbox":
            conversions.append(options[1:3])
        else:
            assert options in {
                ("--version",),
                ("--list-input-formats",),
                ("--list-output-formats",),
            }, argv
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    routes = pipeline.routes(
        document, TARGET, source=SOURCE, formula=FORMULA, implementation=implementation
    )
    assert routes.available, routes.blocked
    (route,) = routes.available
    assert [str(step.transform_id) for step in route.steps] == [first_step, *NESTED_STEPS]
    result = pipeline.run_route(route, document)
    assert conversions == CONVERSIONS
    _, ast, docx = (action.document for action in result.actions.values())
    assert str(ast.format.catalog_id) == AST
    assert ast.format.representation == "xdm-document"
    xml = encode_xdm(ast.xdm, SerializationParameters(method="xml"))
    assert grammar.parse(BytesIO(xml)).is_valid
    root = ElementTree.fromstring(xml)
    assert root.tag == "Pandoc"
    api = root.attrib["api-version"]
    assert re.fullmatch(r"\d+(?:,\d+)+", api)
    assert ast.format.version == api.replace(",", ".")
    evidence = {
        "pandoc-version": release,
        "pandoc-api-version": api,
        "schema": GRAMMAR,
        "schema-sha256": GRAMMAR_SHA256,
    }
    assert ast.provenance.details == docx.provenance.details == evidence
    for key, value in evidence.items():
        record_property(key, value)
    assert docx.format == TARGET
    assert_docx(b64decode(docx.xdm[0].lexical), heading, functions)
