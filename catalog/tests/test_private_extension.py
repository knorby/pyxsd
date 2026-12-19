"""A private catalog extends the official XHTML-to-DOCX route without a fork.

``fixtures/private-ingredient`` is a synthetic inactive-ingredient project: one
manifest, one XML document, and two stylesheets. Its formula maps the private
vocabulary to strict XHTML and then nests the official Pandoc implementation by
full catalog ID; it copies no official record. The tests prove the lifecycle of
that extension through the Python, CLI, and MCP surfaces: baseline reuse, an
alternative implementation, an exact override, removal, lock staleness after an
installed upgrade, and isolation from a second project.

Pandoc is replaced by a fake provider and a fake executable probe, so nothing
here starts Pandoc, installs anything, or depends on the machine.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.resources
import json
import re
import shutil
import subprocess
from base64 import b64decode
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
from tests.providers.provider_fakes import Point, entry_point

from pyxsd import pipeline_cli
from pyxsd.catalog import (
    Catalog,
    CatalogConflict,
    CatalogDefinitionError,
    CatalogId,
    CatalogLock,
    CatalogLockError,
    CatalogResourcePolicy,
    FetchMode,
    FileCatalogSource,
    ManifestOffer,
    PackageCatalogSource,
    PackageLocator,
    ResourceCache,
    VerifiedResourceStore,
    resolve_formula,
)
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    RoutePlanningError,
    SourceRef,
    XsltProvider,
)
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.relaxng import compile as compile_relaxng
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.xdm import XdmDocument, as_xdm
from pyxsd.xslt import SerializationParameters, encode_xdm

FIXTURES = Path(__file__).parent / "fixtures"
PROJECT = FIXTURES / "private-ingredient"
OVERRIDE = FIXTURES / "private-ingredient-override"
PROJECT_FILES = (
    "catalog.toml",
    "ingredient.xml",
    "ingredient-xhtml.xsl",
    "ingredient-editorial-xhtml.xsl",
)
OVERRIDE_FILES = ("catalog.toml", "ingredient-xhtml.xsl")
STYLESHEETS = ("ingredient-xhtml.xsl", "ingredient-editorial-xhtml.xsl")
OFFICIAL_MANIFESTS = Path(importlib.resources.files("pyxsd_catalog.manifests"))
OFFICIAL_VERSION = importlib.metadata.version("pyxsd-catalog")

NAMESPACE = "example.ingredients"
PRIVATE = f"catalog:{NAMESPACE}"
OFFICIAL = "catalog:pyxsd.official"
INGREDIENT = f"{PRIVATE}/format/ingredient@1"
STANDARD_STYLESHEET = f"{PRIVATE}/resource/ingredient-xhtml-xsl@1"
EDITORIAL_STYLESHEET = f"{PRIVATE}/resource/ingredient-editorial-xhtml-xsl@1"
LOCAL_STYLESHEET = f"{PRIVATE}/resource/ingredient-xhtml-local-xsl@1"
STANDARD_STEP = f"{PRIVATE}/transform/ingredient-xhtml@1"
EDITORIAL_STEP = f"{PRIVATE}/transform/ingredient-editorial-xhtml@1"
FORMULA = f"{PRIVATE}/formula/ingredient-docx@1"
STANDARD = f"{PRIVATE}/implementation/ingredient-docx-standard@1"
EDITORIAL = f"{PRIVATE}/implementation/ingredient-docx-editorial@1"
PRIVATE_MANIFEST = str(PROJECT / "catalog.toml")
OVERRIDE_MANIFEST = str(OVERRIDE / "catalog.toml")
RELEASE_SOURCE = "installed:ingredient-catalog:ingredients:catalog.toml"
OFFICIAL_SOURCE = "installed:pyxsd-catalog:official:pandoc-xml.toml"

XHTML = f"{OFFICIAL}/format/xhtml@1"
DOCX = f"{OFFICIAL}/format/docx@1"
AST = f"{OFFICIAL}/format/pandoc-ast@2"
GRAMMAR = f"{OFFICIAL}/resource/pandoc-xml-validation-rnc@1"
GRAMMAR_SHA256 = "c235e604439803494bcac5c0a5c236ab87496fe28d49fe21d8670174369cc08b"
NESTED = f"{OFFICIAL}/implementation/xhtml-docx-pandoc@1"
NESTED_STEPS = (
    f"{OFFICIAL}/transform/xhtml-to-pandoc-ast@1",
    f"{OFFICIAL}/transform/pandoc-ast-to-docx@1",
)
NESTED_FORMULA = f"{OFFICIAL}/formula/xhtml-docx@1"
REQUIREMENT = f"{OFFICIAL}/requirement/pandoc-xml@1"
XSLT_PROVIDER = f"{OFFICIAL}/provider/xslt@builtin-1"
PANDOC_PROVIDER = f"{OFFICIAL}/provider/pandoc@adapter-1"
OFFICIAL_MANIFESTS_LOCKED = (
    "installed:pyxsd-catalog:official:formats.toml",
    "installed:pyxsd-catalog:official:pandoc-xml.toml",
    "installed:pyxsd-catalog:official:pandoc.toml",
    "installed:pyxsd-catalog:official:providers.toml",
)
# Every record a lock of the standard selection depends on besides the formula
# and the selected implementation themselves.
LOCKED_RECORDS = [
    INGREDIENT,
    STANDARD_STEP,
    DOCX,
    AST,
    XHTML,
    NESTED_FORMULA,
    NESTED,
    PANDOC_PROVIDER,
    XSLT_PROVIDER,
    REQUIREMENT,
    *NESTED_STEPS,
]
MANIFEST_FIELDS = (
    "distribution",
    "distribution_version",
    "entry_point",
    "manifest_path",
    "manifest_revision",
    "sha256",
    "source_id",
)
# Transform settings keep a stylesheet reference exactly as the manifest spells it.
STANDARD_SETTING = {"stylesheet": "resource/ingredient-xhtml-xsl@1"}
EDITORIAL_SETTING = {"stylesheet": "resource/ingredient-editorial-xhtml-xsl@1"}
LOCAL_SETTING = {"stylesheet": "resource/ingredient-xhtml-local-xsl@1"}
AUTHORED_SETUP = "Install Pandoc 3.8 or later with the xml reader and writer."
MISSING_PANDOC = (
    f'{REQUIREMENT}: pandoc was not found. {AUTHORED_SETUP} pip install "pandoc" '
    "Download from https://pandoc.org/installing.html"
)
# What the nested official steps hand their provider: the transform, its
# transport, and the verified grammar the transforms name in their settings.
NESTED_CALLS = [(step, "cli", GRAMMAR, GRAMMAR_SHA256) for step in NESTED_STEPS]
STEP_TRANSPORTS = ("in-process", "cli", "cli")

SOURCE = FormatRef("application/xml", catalog_id=INGREDIENT, representation="xdm-document")
TARGET = FormatRef(
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    catalog_id=DOCX,
    representation="binary",
)
API = "1.23.1.2"
XHTML_FORMAT = FormatRef("application/xhtml+xml", catalog_id=XHTML, representation="xdm-document")
AST_FORMAT = FormatRef(
    "application/vnd.pandoc.ast+xml", catalog_id=AST, representation="xdm-document", version=API
)
XHTML_NS = "http://www.w3.org/1999/xhtml"
EDITORIAL_TABLES = (
    "implementations.ingredient-docx-editorial",
    "transforms.ingredient-editorial-xhtml",
    "resources.ingredient-editorial-xhtml-xsl",
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def xhtml_text(document: PipelineDocument) -> str:
    return encode_xdm(document.xdm, SerializationParameters(method="xml")).decode("utf-8")


def ingredient_document(path=PROJECT / "ingredient.xml", *, source_id=None, base_uri=None):
    """Wrap the fixture document with the identity a surface gives it."""
    data = path.read_bytes()
    return PipelineDocument(
        (XdmDocument.parse(data, source_name=path.name),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef(source_id or path.name, base_uri, sha256=sha256(data))
        ),
    )


def grammar_for(catalog: Catalog, store: VerifiedResourceStore):
    """Compile the pinned Pandoc XML validation grammar from installed bytes."""
    record = catalog.get(GRAMMAR)
    data = store.read_local(record, provenance=record.provenance).read_bytes()
    assert sha256(data) == GRAMMAR_SHA256
    return compile_relaxng(BytesIO(data), syntax="compact")


def assert_valid_ast(document: PipelineDocument, grammar) -> None:
    """Check the schema-validated Pandoc XML AST contract of one intermediate."""
    assert document.format == AST_FORMAT
    root = document.tree.root_element
    assert (root.local_name, root.namespace_uri) == ("Pandoc", None)
    assert root.attribute("api-version").string_value == API.replace(".", ",")
    xml = encode_xdm(document.xdm, SerializationParameters(method="xml"))
    assert grammar.parse(BytesIO(xml)).is_valid


def sources(catalog: Catalog) -> dict[str, str]:
    """Map every private record to the manifest that supplied it."""
    return {
        str(record.id): record.provenance.source_id
        for record in catalog.records.values()
        if record.id.namespace == NAMESPACE
    }


def table_block(text: str, table: str) -> str:
    """Return one ``[table]`` block of a manifest through the next table."""
    match = re.search(rf"(?ms)^\[{re.escape(table)}\]\n.*?(?=^\[|\Z)", text)
    assert match, table
    return match.group()


def without_tables(text: str, *tables: str) -> str:
    for table in tables:
        text = text.replace(table_block(text, table), "")
    return text


def manifest_text() -> str:
    return (PROJECT / "catalog.toml").read_text(encoding="utf-8")


def write_project(tmp_path: Path, name: str, text: str, *, stylesheet=None) -> Path:
    """Write a derived project manifest beside the fixture stylesheets."""
    directory = tmp_path / name
    directory.mkdir()
    (directory / "catalog.toml").write_text(text, encoding="utf-8")
    for name_ in STYLESHEETS:
        shutil.copy(PROJECT / name_, directory / name_)
    if stylesheet is not None:
        shutil.copy(stylesheet, directory / "ingredient-xhtml.xsl")
    return directory


def one(items):
    (item,) = items
    return item


def signature(candidate) -> tuple:
    return (
        candidate.id,
        candidate.status,
        [(str(step.transform_id), str(step.provider_id)) for step in candidate.steps],
        candidate.transport,
    )


# --------------------------------------------------------------------------
# A fake for the official Pandoc adapter


def _block(node) -> str:
    """Map one XHTML body element to the Pandoc XML AST element Pandoc emits for it.

    The project stylesheets emit headings, paragraphs, and lists. Any other
    element fails the lookup, so a mapping the fake cannot mirror never
    produces a quietly wrong AST.
    """
    text = escape(" ".join(node.string_value.split()))
    if node.local_name in ("ul", "ol"):
        items = "".join(
            f"<item><Plain>{escape(' '.join(item.string_value.split()))}</Plain></item>"
            for item in node.children
        )
        return f"<BulletList>{items}</BulletList>"
    name, level = {
        "h1": ("Header", ' level="1"'),
        "h2": ("Header", ' level="2"'),
        "p": ("Para", ""),
    }[node.local_name]
    return f"<{name}{level}>{text}</{name}>"


def pandoc_xml(document: PipelineDocument) -> bytes:
    """Map the strict XHTML of the project stylesheets to Pandoc's XML AST."""
    root = document.tree.root_element
    head, body = root.children
    title = escape(" ".join(head.string_value.split()))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Pandoc api-version="{API.replace(".", ",")}"><meta><entry key="title">'
        f"<MetaInlines>{title}</MetaInlines></entry></meta><blocks>"
        f"{''.join(map(_block, body.children))}</blocks></Pandoc>"
    ).encode()


class FakePandoc:
    """Stand in for the official Pandoc adapter without starting a process.

    The import step maps strict XHTML to a Pandoc XML AST document. The export
    step writes a fake DOCX container from that document: the ZIP local file
    header signature followed by the AST text. Every call records the
    transform, its transport, and the verified grammar it was handed; the
    tests validate the recorded AST against the pinned grammar themselves.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str]] = []
        self.xhtml: PipelineDocument | None = None
        self.ast: PipelineDocument | None = None

    def probe(self, context) -> ProviderProbe:
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({"transform.pandoc"}),
            "pandoc-fake",
            "3.8",
            {"input_formats": "html xml", "output_formats": "xml docx"},
            None,
        )

    def supports_transport(self, transport: str, policy, context=None) -> bool:
        return transport == "cli"

    def transform(self, record, *, resources, context):
        """Build the import or export adapter for one nested official transform."""
        schema = resources["schema"]
        self.calls.append((str(record.id), context.transport, str(schema.record_id), schema.digest))
        if record.settings["to"] == "xml":
            return _FakeImport(self, context.output_format)
        return _FakeExport(self, context.output_format)


class _FakeImport:
    adapter_id = "test.pandoc-import"
    config_digest = None

    def __init__(self, provider: FakePandoc, target: FormatRef) -> None:
        self.provider = provider
        self.target = target

    def transform(self, input, context) -> PipelineDocument:
        xhtml = input.document
        self.provider.xhtml = xhtml
        tree = XdmDocument.parse(pandoc_xml(xhtml), source_name="<Pandoc output>")
        return PipelineDocument(
            (tree,),
            replace(self.target, version=API),
            provenance=DocumentProvenance(
                xhtml.provenance.source,
                parents=(xhtml.provenance,),
                action_id=context.action_id,
            ),
        )


class _FakeExport:
    adapter_id = "test.pandoc-export"
    config_digest = None

    def __init__(self, provider: FakePandoc, target: FormatRef) -> None:
        self.provider = provider
        self.target = target

    def transform(self, input, context) -> PipelineDocument:
        document = input.document
        self.provider.ast = document
        text = " ".join(document.tree.root_element.string_value.split()).encode()
        return document.replace_xdm(
            as_xdm(b"PK\x03\x04fake docx\n" + text),
            action_id=context.action_id,
            format=self.target,
        )


# --------------------------------------------------------------------------
# Scenes and simulated installed catalogs


def fake_executable(monkeypatch, *, found: bool = True) -> None:
    """Answer the executable requirement probe for ``pandoc`` without running it."""
    monkeypatch.setattr(
        shutil, "which", lambda name, *args, **kwargs: "/fake/bin/pandoc" if found else None
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, "pandoc 3.8\n", ""),
    )


def registry_for(catalog: Catalog, pandoc: FakePandoc) -> ProviderRegistry:
    """Register the built-in XSLT provider and the fake Pandoc adapter explicitly."""
    registry = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    registry.register(catalog.get(XSLT_PROVIDER), XsltProvider)
    registry.register(catalog.get(PANDOC_PROVIDER), lambda: pandoc)
    return registry


def policy_for(catalog: Catalog, store: VerifiedResourceStore) -> CatalogResourcePolicy:
    return CatalogResourcePolicy(
        catalog, RemoteResourcePolicy(), store=store, fetch_mode=FetchMode.OFFLINE
    )


@pytest.fixture
def store(tmp_path) -> VerifiedResourceStore:
    return VerifiedResourceStore(ResourceCache(tmp_path / "cache"))


@dataclass
class Scene:
    """A catalog with a fake-execution pipeline over the fixture document."""

    catalog: Catalog
    store: VerifiedResourceStore
    pandoc: FakePandoc
    pipeline: Pipeline
    document: PipelineDocument

    def routes(self, implementation=None):
        return self.pipeline.routes(
            self.document, TARGET, source=SOURCE, formula=FORMULA, implementation=implementation
        )

    def lock(self, implementation=None) -> CatalogLock:
        return CatalogLock.create(self.catalog, FORMULA, implementation=implementation)

    def views(self):
        return self.catalog.fetch([GRAMMAR], self.store, policy_for(self.catalog, self.store))


def make_scene(catalog: Catalog, store: VerifiedResourceStore, document=None) -> Scene:
    pandoc = FakePandoc()
    return Scene(
        catalog,
        store,
        pandoc,
        Pipeline(
            catalog=catalog,
            providers=registry_for(catalog, pandoc),
            resource_policy=policy_for(catalog, store),
        ),
        document or ingredient_document(),
    )


def only_catalogs(*points):
    """Enumerate exactly *points* as the installed ``pyxsd.catalog`` entry points."""
    return lambda: points


class OfficialRelease:
    """Serve the installed official manifests as one chosen pyxsd-catalog release.

    ``changes`` replaces the bytes of named manifests and ``version`` is the
    distribution version reported to the catalog, which is how an upgrade of
    the installed official catalog appears to a lock.
    """

    def __init__(self, version: str = OFFICIAL_VERSION, changes: dict[str, bytes] | None = None):
        self.version = version
        self.changes = dict(changes or {})
        self.point = Point(
            entry_point(
                "official",
                "pyxsd_catalog.manifests",
                dist=("pyxsd-catalog", version),
                group="pyxsd.catalog",
            ),
            lambda: self,
        )

    @property
    def overrides(self) -> tuple[str, ...]:
        return ()

    def manifests(self):
        for path in sorted(OFFICIAL_MANIFESTS.glob("*.toml")):
            yield ManifestOffer(
                self.changes.get(path.name, path.read_bytes()),
                f"installed:pyxsd-catalog:official:{path.name}",
                package=PackageLocator("pyxsd_catalog.manifests"),
                distribution="pyxsd-catalog",
                distribution_version=self.version,
                entry_point="official",
                manifest_path=path.name,
            )


class Release:
    """An installed ``ingredient-catalog`` distribution built from the project fixture.

    The project manifest and stylesheets are copied into a temporary package
    and served through an installed ``pyxsd.catalog`` entry point, so the
    private baseline arrives the way a shared catalog does. ``upgrade``
    republishes the package under a new version.
    """

    def __init__(self, tmp_path: Path, monkeypatch, *, version: str = "1.0.0"):
        self._real = importlib.metadata.entry_points
        self.package = f"ingredient_catalog_{abs(hash(str(tmp_path))) % 10**8}"
        self.root = tmp_path / "releases" / self.package
        self.directory = self.root / self.package
        self.directory.mkdir(parents=True)
        (self.directory / "__init__.py").write_text("", encoding="utf-8")
        for name in PROJECT_FILES:
            shutil.copy(PROJECT / name, self.directory / name)
        monkeypatch.syspath_prepend(str(self.root))
        self.publish(version)

    @property
    def manifest(self) -> Path:
        return self.directory / "catalog.toml"

    def publish(self, version: str) -> None:
        self.version = version
        source = PackageCatalogSource(
            self.package,
            distribution="ingredient-catalog",
            distribution_version=version,
            entry_point="ingredients",
        )
        self.point = Point(
            entry_point(
                "ingredients",
                self.package,
                dist=("ingredient-catalog", version),
                group="pyxsd.catalog",
            ),
            lambda: source,
        )

    def upgrade(self, manifest: str, version: str) -> None:
        self.manifest.write_text(manifest, encoding="utf-8")
        self.publish(version)

    def catalog(self, *sources) -> Catalog:
        """Build a catalog with the installed official records and this release."""

        def catalogs():
            return (*self._real(group="pyxsd.catalog"), self.point)

        return Catalog.discover(sources=list(sources), installed=True, entry_points=catalogs)


def installed(monkeypatch, pandoc: FakePandoc, release: Release | None = None) -> Point:
    """Replace installed discovery for the test process.

    The fake adapter takes the place of the installed ``pandoc`` provider entry
    point, the official catalog stays installed, and an optional private
    release joins the installed catalogs. Every entry-point group is one
    module attribute, so one function answers them all.
    """
    point = Point(
        entry_point(
            "pandoc", f"{__name__}:pandoc_adapter", dist=("pyxsd-catalog", OFFICIAL_VERSION)
        ),
        lambda: pandoc,
    )
    real = importlib.metadata.entry_points

    def entry_points(**kwargs):
        group = kwargs.setdefault("group", "pyxsd.catalog")
        points = tuple(real(**kwargs))
        if group == "pyxsd.providers":
            points = (*(item for item in points if item.name != "pandoc"), point)
        return (*points, release.point) if group == "pyxsd.catalog" and release else points

    monkeypatch.setattr("pyxsd.providers.registry.importlib.metadata.entry_points", entry_points)
    return point


def read_json(capsys, stream="out"):
    return json.loads(getattr(capsys.readouterr(), stream))


class WorkspaceSource:
    """Offer the project manifest with the identity an MCP workspace capture gives it."""

    def __init__(self, text: str, source_id: str = "catalog.toml") -> None:
        self.text = text
        self.source_id = source_id

    @property
    def overrides(self) -> tuple[str, ...]:
        return ()

    def manifests(self):
        yield ManifestOffer(self.text.encode("utf-8"), self.source_id, base_directory=str(PROJECT))


def project_files(directory=PROJECT, names=PROJECT_FILES) -> dict[str, str]:
    return {name: (directory / name).read_text(encoding="utf-8") for name in names}


# --------------------------------------------------------------------------
# The fixture itself


def test_private_project_declares_only_its_own_records_and_maps_to_strict_xhtml(
    tmp_path, store, monkeypatch
):
    fake_executable(monkeypatch)
    for directory, names in ((PROJECT, PROJECT_FILES), (OVERRIDE, OVERRIDE_FILES)):
        assert sorted(path.name for path in directory.iterdir() if path.name != ".DS_Store") == (
            sorted(names)
        )
        assert not list(directory.rglob("*.py")), "a private project adds no provider code"
    catalog = Catalog.discover(sources=[FileCatalogSource(PROJECT)])
    assert sources(catalog) == dict.fromkeys(
        (
            INGREDIENT,
            STANDARD_STYLESHEET,
            EDITORIAL_STYLESHEET,
            STANDARD_STEP,
            EDITORIAL_STEP,
            FORMULA,
            STANDARD,
            EDITORIAL,
        ),
        PRIVATE_MANIFEST,
    )
    declared_here = [
        record
        for record in catalog.records.values()
        if record.provenance.source_id == PRIVATE_MANIFEST
    ]
    assert {record.id.namespace for record in declared_here} == {NAMESPACE}
    assert "requirement" not in {record.id.kind.value for record in declared_here}

    resolved = resolve_formula(catalog, FORMULA)
    assert (str(resolved.formula.input.to_id()), str(resolved.formula.output.to_id())) == (
        INGREDIENT,
        DOCX,
    )
    assert resolved.resources == {} and resolved.requirements == {}
    for implementation, step in ((STANDARD, STANDARD_STEP), (EDITORIAL, EDITORIAL_STEP)):
        record = catalog.get(implementation)
        assert str(record.formula.to_id()) == FORMULA
        assert [str(ref.to_id()) for ref in record.steps] == [step, NESTED]
        # Each parent names a transport only for its own XSLT step; neither
        # restates the nested CLI transport or its executable requirement.
        assert [(mode.transport, tuple(mode.requirements)) for mode in record.modes] == [
            ("in-process", ())
        ]
    nested = catalog.get(NESTED)
    assert nested.provenance.source_id == OFFICIAL_SOURCE
    assert [
        (mode.transport, [str(r.to_id()) for r in mode.requirements]) for mode in nested.modes
    ] == [("cli", [REQUIREMENT])]
    for step, settings in ((STANDARD_STEP, STANDARD_SETTING), (EDITORIAL_STEP, EDITORIAL_SETTING)):
        transform = catalog.get(step)
        assert (str(transform.input.to_id()), str(transform.output.to_id())) == (INGREDIENT, XHTML)
        assert str(transform.provider.to_id()) == XSLT_PROVIDER
        assert transform.capability == "transform.xslt"
        assert transform.settings == settings

    scene = make_scene(catalog, store)
    for transform, marker in (
        (STANDARD_STEP, '<ul class="functions">'),
        (EDITORIAL_STEP, '<p class="functions">'),
    ):
        result = scene.pipeline.run_transforms(scene.document, [transform], source=SOURCE)
        xhtml = result.final_document
        assert xhtml.format == XHTML_FORMAT
        assert xhtml.tree.root_element.name == f"{{{XHTML_NS}}}html"
        text = xhtml_text(xhtml)
        assert marker in text and "Carthamus tinctorius seed oil" in text
        assert "urn:example:ingredients" not in text and "xsl:" not in text
    assert scene.pandoc.calls == []

    overridden = make_scene(
        Catalog.discover(
            sources=[
                FileCatalogSource(PROJECT),
                FileCatalogSource(OVERRIDE, overrides=(STANDARD_STEP,)),
            ]
        ),
        store,
    )
    result = overridden.pipeline.run_transforms(overridden.document, [STANDARD_STEP], source=SOURCE)
    text = xhtml_text(result.final_document)
    assert '<ol class="functions">' in text and "Project edition" in text


# --------------------------------------------------------------------------
# Python surface


def test_baseline_reuses_the_official_downstream_implementation(tmp_path, store, monkeypatch):
    fake_executable(monkeypatch)
    scene = make_scene(Catalog.discover(sources=[FileCatalogSource(PROJECT)]), store)
    (candidate,) = scene.routes(STANDARD).available
    assert (candidate.formula_id, candidate.implementation_id, candidate.transport) == (
        FORMULA,
        STANDARD,
        "in-process",
    )
    assert [str(step.transform_id) for step in candidate.steps] == [STANDARD_STEP, *NESTED_STEPS]
    assert [str(step.provider_id) for step in candidate.steps] == [
        XSLT_PROVIDER,
        PANDOC_PROVIDER,
        PANDOC_PROVIDER,
    ]
    assert [(probe.provider_id, probe.available) for probe in candidate.probes] == [
        (CatalogId.parse(XSLT_PROVIDER), True),
        (CatalogId.parse(PANDOC_PROVIDER), True),
    ]

    result = scene.pipeline.run_route(candidate, scene.document)
    grammar = grammar_for(scene.catalog, scene.store)
    # Inspectable strict XHTML leaves the private step.
    xhtml = scene.pandoc.xhtml
    assert xhtml.format == XHTML_FORMAT
    assert xhtml.tree.root_element.name == f"{{{XHTML_NS}}}html"
    assert '<ul class="functions"><li>skin conditioning</li><li>emollient</li></ul>' in xhtml_text(
        xhtml
    )
    # The official import step produced a schema-validated Pandoc XML AST.
    assert_valid_ast(scene.pandoc.ast, grammar)
    assert [node.local_name for node in scene.pandoc.ast.tree.root_element.children] == [
        "meta",
        "blocks",
    ]
    # The official export step derived DOCX from that AST.
    final = result.final_document
    assert final.format == TARGET
    payload = b64decode(final.xdm[0].lexical)
    assert payload.startswith(b"PK\x03\x04") and b"skin conditioning" in payload
    provenance = result.provenance
    assert (provenance.formula_id, provenance.implementation_id) == (FORMULA, STANDARD)
    assert provenance.transform_ids == (STANDARD_STEP, *NESTED_STEPS)
    assert provenance.step_transports == STEP_TRANSPORTS
    assert provenance.formula_resources == (
        ("schema", GRAMMAR, GRAMMAR_SHA256),
        ("stylesheet", STANDARD_STYLESHEET, scene.catalog.get(STANDARD_STYLESHEET).sha256),
    )
    assert final.provenance.parents == (scene.pandoc.ast.provenance,)
    assert scene.pandoc.calls == NESTED_CALLS
    # The private step comes from the project and the nested chain from the
    # installed official distribution.
    assert {
        str(step.transform_id): scene.catalog.get(step.transform_id).provenance.source_id
        for step in candidate.steps
    } == dict.fromkeys((STANDARD_STEP, *NESTED_STEPS), OFFICIAL_SOURCE) | {
        STANDARD_STEP: PRIVATE_MANIFEST
    }

    lock = scene.lock(STANDARD)
    assert lock.verify(scene.catalog) == ()
    document = json.loads(lock.to_json())
    assert (document["formula"], document["implementation"]) == (FORMULA, STANDARD)
    assert document["steps"] == {STANDARD: [STANDARD_STEP, NESTED], NESTED: list(NESTED_STEPS)}
    assert sorted(document["records"]) == sorted(LOCKED_RECORDS)
    assert set(document["resources"]) == {GRAMMAR}
    assert set(document["manifests"]) == {PRIVATE_MANIFEST, *OFFICIAL_MANIFESTS_LOCKED}


def test_alternative_availability_does_not_change_baseline(tmp_path, store, monkeypatch):
    fake_executable(monkeypatch)
    # The alternative arrives as its own manifest beside the untouched baseline.
    directory = write_project(
        tmp_path, "project", without_tables(manifest_text(), *EDITORIAL_TABLES)
    )
    text = manifest_text()
    alternative = "".join(table_block(text, table) for table in EDITORIAL_TABLES)
    before = make_scene(Catalog.discover(sources=[FileCatalogSource(directory)]), store)
    baseline = one(before.routes().available)
    baseline_lock = before.lock(STANDARD)
    assert baseline_lock.verify(before.catalog) == ()

    added = directory / "alternative.toml"
    added.write_text(
        "# A later alternative for the same formula.\n"
        'catalog_version = 2\nnamespace = "example.ingredients"\nmanifest_revision = "1"\n\n'
        + alternative,
        encoding="utf-8",
    )
    after = make_scene(Catalog.discover(sources=[FileCatalogSource(directory)]), store)
    assert [str(item.id) for item in resolve_formula(before.catalog, FORMULA).implementations] == [
        STANDARD
    ]
    assert [str(item.id) for item in resolve_formula(after.catalog, FORMULA).implementations] == [
        EDITORIAL,
        STANDARD,
    ]
    listed = {item.implementation_id: item for item in after.routes().available}
    assert set(listed) == {STANDARD, EDITORIAL}
    assert signature(listed[STANDARD]) == signature(baseline)
    assert [str(step.transform_id) for step in listed[EDITORIAL].steps] == [
        EDITORIAL_STEP,
        *NESTED_STEPS,
    ]
    # The existing lock is byte-for-byte the same record and still verifies.
    assert after.lock(STANDARD).to_json() == baseline_lock.to_json()
    assert baseline_lock.verify(after.catalog) == ()
    assert after.pandoc.calls == []

    # Declaration order selects nothing: the same alternative declared first
    # gives the same routes, and nothing runs until one is selected.
    first = directory / "aaa-alternative.toml"
    added.rename(first)
    other = make_scene(Catalog.discover(sources=[FileCatalogSource(directory)]), store)
    assert {key: signature(item) for key, item in listed.items()} == {
        item.implementation_id: signature(item) for item in other.routes().available
    }
    assert other.lock(STANDARD).to_json() == baseline_lock.to_json()
    assert other.pandoc.calls == []
    first.unlink()

    # A formula-wide lock spans every implementation, so a later alternative is
    # a reported lock change rather than a silent re-resolution.
    added.write_text(alternative, encoding="utf-8")
    with pytest.raises(CatalogLockError, match="now depends on the record") as error:
        before.lock().verify(after.catalog)
    assert EDITORIAL in str(error.value)
    # Editing the baseline manifest itself is a manifest change like any other.
    (directory / "catalog.toml").write_text(text, encoding="utf-8")
    added.unlink()
    with pytest.raises(CatalogLockError, match="changed: the lock records") as error:
        baseline_lock.verify(Catalog.discover(sources=[FileCatalogSource(directory)]))
    assert error.value.pointer.endswith("/sha256")


def test_explicit_alternative_selection_runs_and_locks_its_chain(tmp_path, store, monkeypatch):
    fake_executable(monkeypatch)
    scene = make_scene(Catalog.discover(sources=[FileCatalogSource(PROJECT)]), store)
    listed = scene.routes(EDITORIAL)
    assert listed.blocked == () and len(listed.available) == 1
    (candidate,) = listed.available
    assert candidate.implementation_id == EDITORIAL
    assert [str(step.transform_id) for step in candidate.steps] == [EDITORIAL_STEP, *NESTED_STEPS]
    result = scene.pipeline.run_route(candidate, scene.document)
    assert '<p class="functions">skin conditioning, emollient</p>' in xhtml_text(scene.pandoc.xhtml)
    assert_valid_ast(scene.pandoc.ast, grammar_for(scene.catalog, scene.store))
    assert b"Declared functions" in b64decode(result.final_document.xdm[0].lexical)
    assert result.provenance.implementation_id == EDITORIAL
    assert result.provenance.transform_ids == (EDITORIAL_STEP, *NESTED_STEPS)
    assert result.provenance.step_transports == STEP_TRANSPORTS
    assert result.provenance.formula_resources == (
        ("schema", GRAMMAR, GRAMMAR_SHA256),
        ("stylesheet", EDITORIAL_STYLESHEET, scene.catalog.get(EDITORIAL_STYLESHEET).sha256),
    )
    assert scene.pandoc.calls == NESTED_CALLS

    editorial_lock = scene.lock(EDITORIAL)
    document = json.loads(editorial_lock.to_json())
    standard = json.loads(scene.lock(STANDARD).to_json())
    assert document["implementation"] == EDITORIAL
    assert sorted(document["records"]) == sorted(
        [EDITORIAL_STEP if record == STANDARD_STEP else record for record in LOCKED_RECORDS]
    )
    assert set(document["records"]) ^ set(standard["records"]) == {EDITORIAL_STEP, STANDARD_STEP}
    assert document["steps"] == {EDITORIAL: [EDITORIAL_STEP, NESTED], NESTED: list(NESTED_STEPS)}
    shared = ("records", "implementation", "steps")
    assert {key: value for key, value in document.items() if key not in shared} == {
        key: value for key, value in standard.items() if key not in shared
    }
    assert editorial_lock.verify(scene.catalog) == ()
    # Selection is exact: nothing else answers for the editorial implementation.
    with pytest.raises(RoutePlanningError) as error:
        scene.routes(f"{PRIVATE}/implementation/ingredient-docx-unknown@1")
    assert error.value.code == "formula-selection-invalid"
    with pytest.raises(RoutePlanningError) as error:
        scene.routes(NESTED)
    assert error.value.code == "formula-selection-invalid" and "does not implement" in str(
        error.value
    )


def test_exact_override_replaces_one_transform_for_this_project_alone(tmp_path, store, monkeypatch):
    fake_executable(monkeypatch)
    release = Release(tmp_path, monkeypatch)
    second = make_scene(release.catalog(), store)
    second_route = one(second.routes(STANDARD).available)
    second_lock = second.lock(STANDARD).to_json()
    assert sources(second.catalog)[STANDARD_STEP] == RELEASE_SOURCE
    project = make_scene(
        release.catalog(FileCatalogSource(OVERRIDE, overrides=(STANDARD_STEP,))), store
    )
    assert dict(project.catalog.overrides) == {STANDARD_STEP: OVERRIDE_MANIFEST}
    assert sources(project.catalog) == {
        **dict.fromkeys(sources(second.catalog), RELEASE_SOURCE),
        STANDARD_STEP: OVERRIDE_MANIFEST,
        LOCAL_STYLESHEET: OVERRIDE_MANIFEST,
    }
    assert project.catalog.get(STANDARD_STEP).settings == LOCAL_SETTING
    assert second.catalog.get(STANDARD_STEP).settings == STANDARD_SETTING

    # Dependent implementations were resolved again against the replacement.
    (candidate,) = project.routes(STANDARD).available
    assert [str(step.transform_id) for step in candidate.steps] == [STANDARD_STEP, *NESTED_STEPS]
    assert candidate.id != second_route.id
    result = project.pipeline.run_route(candidate, project.document)
    text = xhtml_text(project.pandoc.xhtml)
    assert '<ol class="functions">' in text and "Project edition" in text
    assert result.provenance.formula_resources == (
        ("schema", GRAMMAR, GRAMMAR_SHA256),
        ("stylesheet", LOCAL_STYLESHEET, project.catalog.get(LOCAL_STYLESHEET).sha256),
    )
    # The alternative is untouched by the override.
    (editorial,) = project.routes(EDITORIAL).available
    project.pipeline.run_route(editorial, project.document)
    assert '<p class="functions">' in xhtml_text(project.pandoc.xhtml)
    assert project.pandoc.calls == NESTED_CALLS * 2

    # The lock records the override manifest as a source of the selection.
    lock = project.lock(STANDARD)
    assert lock.verify(project.catalog) == ()
    manifests = json.loads(lock.to_json())["manifests"]
    assert set(manifests) == {OVERRIDE_MANIFEST, RELEASE_SOURCE, *OFFICIAL_MANIFESTS_LOCKED}
    assert manifests[OVERRIDE_MANIFEST]["source_id"] == OVERRIDE_MANIFEST
    assert manifests[RELEASE_SOURCE]["distribution"] == "ingredient-catalog"
    # A second project on the same installed distributions is byte-for-byte unchanged.
    again = make_scene(release.catalog(), store)
    assert one(again.routes(STANDARD).available).id == second_route.id
    assert again.lock(STANDARD).to_json() == second_lock
    assert again.catalog.overrides == {} and OVERRIDE_MANIFEST not in second_lock
    assert again.catalog.get(STANDARD_STEP).settings == STANDARD_SETTING

    # Without the explicit authorization the two definitions compete.
    with pytest.raises(CatalogConflict, match="competing definitions") as error:
        release.catalog(FileCatalogSource(OVERRIDE))
    assert OVERRIDE_MANIFEST in str(error.value) and RELEASE_SOURCE in str(error.value)
    # A replacement that changes the step's meaning is not an override: the
    # dependent implementation no longer forms a chain and needs another formula.
    incompatible = write_project(
        tmp_path,
        "incompatible",
        (OVERRIDE / "catalog.toml")
        .read_text(encoding="utf-8")
        .replace(f'output = "{XHTML}"', f'output = "{INGREDIENT}"'),
        stylesheet=OVERRIDE / "ingredient-xhtml.xsl",
    )
    broken = release.catalog(FileCatalogSource(incompatible, overrides=(STANDARD_STEP,)))
    assert broken.get(STANDARD_STEP).provenance.source_id == str(incompatible / "catalog.toml")
    with pytest.raises(CatalogDefinitionError) as error:
        resolve_formula(broken, FORMULA)
    assert str(error.value) == (
        f"implementation {STANDARD} step 1 takes {XHTML}, but step 0 produces {INGREDIENT}"
    )
    with pytest.raises(RoutePlanningError) as route_error:
        make_scene(broken, store).routes()
    assert route_error.value.code == "formula-selection-invalid"


def test_removed_selection_never_falls_back(tmp_path, store, monkeypatch):
    fake_executable(monkeypatch)
    release = Release(tmp_path, monkeypatch)
    scene = make_scene(release.catalog(), store)
    editorial = one(scene.routes(EDITORIAL).available)
    lock = scene.lock(EDITORIAL)
    text = lock.to_json()
    # The customization disappears from the next release of the shared catalog.
    release.upgrade(without_tables(manifest_text(), *EDITORIAL_TABLES), "1.1.0")
    after = make_scene(release.catalog(), store)
    assert [str(item.id) for item in resolve_formula(after.catalog, FORMULA).implementations] == [
        STANDARD
    ]
    # Neither a listing that names the removed implementation nor its old
    # route ID reaches another implementation.
    with pytest.raises(RoutePlanningError) as error:
        after.routes(EDITORIAL)
    assert error.value.code == "formula-selection-invalid" and EDITORIAL in str(error.value)
    replay = {
        "document": after.document,
        "target": TARGET,
        "source": SOURCE,
        "profile": None,
        "association_settings": None,
        "formula": FORMULA,
    }
    for implementation, code in ((None, "route-unknown"), (EDITORIAL, "formula-selection-invalid")):
        with pytest.raises(RoutePlanningError) as error:
            after.pipeline._select_route(editorial.id, implementation=implementation, **replay)
        assert error.value.code == code
    assert after.pandoc.calls == []
    with pytest.raises(CatalogLockError, match="is not in the catalog") as error:
        lock.verify(after.catalog)
    assert error.value.pointer == "/implementation"
    # Updating keeps the locked selection instead of silently switching it.
    with pytest.raises((KeyError, CatalogLockError)):
        lock.update(after.catalog, resources=after.views())
    assert lock.to_json() == text
    # What remains still runs, but only when it is selected by name.
    (standard,) = after.routes(STANDARD).available
    after.pipeline.run_route(standard, after.document)
    assert after.pandoc.calls == NESTED_CALLS
    assert [item.implementation_id for item in after.routes().available] == [STANDARD]


def test_removed_override_stales_the_lock_until_it_is_reviewed(tmp_path, store, monkeypatch):
    fake_executable(monkeypatch)
    release = Release(tmp_path, monkeypatch)
    second = make_scene(release.catalog(), store)
    baseline_lock = second.lock(STANDARD)
    baseline = one(second.routes(STANDARD).available)
    project = make_scene(
        release.catalog(FileCatalogSource(OVERRIDE, overrides=(STANDARD_STEP,))), store
    )
    override_lock = project.lock(STANDARD)
    text = override_lock.to_json()
    assert text != baseline_lock.to_json()
    overridden = one(project.routes(STANDARD).available)

    # The project stops supplying its override source.
    with pytest.raises(CatalogLockError, match="no longer contributes") as error:
        override_lock.verify(second.catalog)
    pointer = f"/manifests/{OVERRIDE_MANIFEST.replace('/', '~1')}"
    assert error.value.pointer == pointer
    assert override_lock.to_json() == text
    # A new resolution is the baseline again; history is not rewritten.
    restored = make_scene(release.catalog(), store)
    assert one(restored.routes(STANDARD).available).id == baseline.id != overridden.id
    # Reviewing and updating re-records the same selection from the current catalog.
    update = override_lock.update(second.catalog, resources=second.views())
    assert update.lock.to_json() == baseline_lock.to_json()
    assert sorted((change.pointer, change.kind) for change in update.changes) == sorted(
        (f"{pointer}/{field}", "removed") for field in MANIFEST_FIELDS
    )
    assert update.lock.verify(second.catalog) == () and override_lock.to_json() == text


def test_installed_manifest_upgrade_stales_the_lock(tmp_path, store, monkeypatch):
    fake_executable(monkeypatch)
    scene = make_scene(Catalog.discover(sources=[FileCatalogSource(PROJECT)]), store)
    lock = scene.lock(STANDARD)
    text = lock.to_json()

    def release_catalog(release: OfficialRelease) -> Catalog:
        return Catalog.discover(
            sources=[FileCatalogSource(PROJECT)], entry_points=only_catalogs(release.point)
        )

    # Serving the installed bytes as a simulated release reproduces the lock.
    assert (
        CatalogLock.create(
            release_catalog(OfficialRelease()), FORMULA, implementation=STANDARD
        ).to_json()
        == text
    )

    # A new distribution version with unchanged manifests is informational.
    upgraded = release_catalog(OfficialRelease(f"{OFFICIAL_VERSION}+build.1"))
    version_pointer = "/distribution_version"
    assert sorted(
        (change.pointer, change.kind, change.before, change.after)
        for change in lock.verify(upgraded)
    ) == sorted(
        (
            f"/manifests/{identity}{version_pointer}",
            "changed",
            OFFICIAL_VERSION,
            f"{OFFICIAL_VERSION}+build.1",
        )
        for identity in OFFICIAL_MANIFESTS_LOCKED
    )
    refreshed = lock.update(
        upgraded,
        resources=upgraded.fetch([GRAMMAR], scene.store, policy_for(upgraded, scene.store)),
    )
    assert sorted(change.pointer for change in refreshed.changes) == sorted(
        f"/manifests/{identity}{version_pointer}" for identity in OFFICIAL_MANIFESTS_LOCKED
    )
    assert refreshed.lock.verify(upgraded) == () and lock.to_json() == text

    # A changed contributing manifest is stale until it is reviewed.
    original = (OFFICIAL_MANIFESTS / "pandoc-xml.toml").read_bytes()
    changed_bytes, rewritten = re.subn(
        rb'manifest_revision = "[^"]*"', b'manifest_revision = "2026-12-19"', original, count=1
    )
    assert rewritten == 1 and changed_bytes != original
    next_catalog = release_catalog(
        OfficialRelease(f"{OFFICIAL_VERSION}+build.2", {"pandoc-xml.toml": changed_bytes})
    )
    manifest_pointer = "/manifests/installed:pyxsd-catalog:official:pandoc-xml.toml"
    with pytest.raises(CatalogLockError, match=r"pandoc-xml\.toml changed") as error:
        lock.verify(next_catalog)
    assert error.value.pointer == f"{manifest_pointer}/manifest_revision"
    update = lock.update(
        next_catalog,
        resources=next_catalog.fetch([GRAMMAR], scene.store, policy_for(next_catalog, scene.store)),
    )
    assert sorted((change.pointer, change.kind) for change in update.changes) == sorted(
        [
            (f"/manifests/{identity}{version_pointer}", "changed")
            for identity in OFFICIAL_MANIFESTS_LOCKED
        ]
        + [
            (f"{manifest_pointer}/manifest_revision", "changed"),
            (f"{manifest_pointer}/sha256", "changed"),
        ]
    )
    assert update.lock.verify(next_catalog) == () and lock.to_json() == text
    # A manifest that contributes nothing to this selection changes no lock.
    irrelevant = release_catalog(
        OfficialRelease(
            f"{OFFICIAL_VERSION}+build.3",
            {
                "pandoc-xml.toml": changed_bytes,
                "ubl.toml": (OFFICIAL_MANIFESTS / "ubl.toml").read_bytes() + b"# edited\n",
            },
        )
    )
    assert sorted(
        (change.pointer, change.kind, change.before, change.after)
        for change in update.lock.verify(irrelevant)
    ) == sorted(
        (
            f"/manifests/{identity}{version_pointer}",
            "changed",
            f"{OFFICIAL_VERSION}+build.2",
            f"{OFFICIAL_VERSION}+build.3",
        )
        for identity in OFFICIAL_MANIFESTS_LOCKED
    )
    stable = CatalogLock.create(
        irrelevant,
        FORMULA,
        implementation=STANDARD,
        resources=irrelevant.fetch([GRAMMAR], scene.store, policy_for(irrelevant, scene.store)),
    )
    assert stable.verify(irrelevant) == ()
    assert {
        key: value
        for key, value in json.loads(stable.to_json())["manifests"].items()
        if key.endswith("ubl.toml")
    } == {}


def test_an_override_never_broadens_to_a_new_revision(tmp_path, store, monkeypatch):
    fake_executable(monkeypatch)
    release = Release(tmp_path, monkeypatch)
    project = make_scene(
        release.catalog(FileCatalogSource(OVERRIDE, overrides=(STANDARD_STEP,))), store
    )
    lock = project.lock(STANDARD)
    step_block = table_block(manifest_text(), "transforms.ingredient-xhtml")
    # The next release of the shared catalog moves its standard implementation
    # to a new revision of the step this project overrides.
    release.upgrade(
        manifest_text()
        .replace(step_block, step_block.replace('revision = "1"', 'revision = "2"'))
        .replace(
            'steps = ["transform/ingredient-xhtml@1",',
            'steps = ["transform/ingredient-xhtml@2",',
        ),
        "1.1.0",
    )
    moved = make_scene(
        release.catalog(FileCatalogSource(OVERRIDE, overrides=(STANDARD_STEP,))), store
    )
    assert dict(moved.catalog.overrides) == {STANDARD_STEP: OVERRIDE_MANIFEST}
    assert moved.catalog.get(STANDARD_STEP).settings == LOCAL_SETTING
    (candidate,) = moved.routes(STANDARD).available
    assert [str(step.transform_id) for step in candidate.steps] == [
        f"{PRIVATE}/transform/ingredient-xhtml@2",
        *NESTED_STEPS,
    ]
    result = moved.pipeline.run_route(candidate, moved.document)
    assert result.provenance.formula_resources[1][1] == STANDARD_STYLESHEET
    assert "Project edition" not in xhtml_text(moved.pandoc.xhtml)
    with pytest.raises(CatalogLockError, match="now depends on the record") as error:
        lock.verify(moved.catalog)
    assert f"{PRIVATE}/transform/ingredient-xhtml@2" in str(error.value)
    with pytest.raises(CatalogConflict, match="does not define it"):
        release.catalog(
            FileCatalogSource(
                OVERRIDE,
                overrides=(STANDARD_STEP, f"{PRIVATE}/transform/ingredient-xhtml@2"),
            )
        )


def test_missing_pandoc_inspects_but_blocks_execution_with_authored_remediation(store, monkeypatch):
    fake_executable(monkeypatch, found=False)
    scene = make_scene(Catalog.discover(sources=[FileCatalogSource(PROJECT)]), store)
    listed = scene.routes()
    assert listed.available == () and len(listed.blocked) == 2
    standard = next(item for item in listed.blocked if item.implementation_id == STANDARD)
    assert standard.transport is None
    assert [remediation.summary for remediation in standard.remediation] == [MISSING_PANDOC]
    assert [str(step.transform_id) for step in standard.steps] == [STANDARD_STEP, *NESTED_STEPS]
    with pytest.raises(RoutePlanningError) as error:
        scene.pipeline.run_route(standard, scene.document)
    assert error.value.code == "route-blocked" and not error.value._requires_trusted
    assert error.value.remediation.summary == MISSING_PANDOC
    assert scene.pandoc.calls == []


# --------------------------------------------------------------------------
# CLI surface


def test_cli_selects_runs_and_locks_the_same_routes_as_python(tmp_path, capsys, monkeypatch):
    fake_executable(monkeypatch)
    pandoc = FakePandoc()
    installed(monkeypatch, pandoc)
    cli = pipeline_cli.main
    base = [
        "--catalog",
        str(PROJECT),
        "--installed-catalogs",
        "--cache-root",
        str(tmp_path / "cli"),
    ]
    document = PROJECT / "ingredient.xml"
    common = [str(document), "--to", DOCX, "--format", INGREDIENT, *base]
    expected = make_scene(
        Catalog.discover(sources=[FileCatalogSource(PROJECT)]),
        VerifiedResourceStore(ResourceCache(tmp_path / "python")),
        ingredient_document(
            document, source_id=str(document), base_uri=document.absolute().as_uri()
        ),
    )
    by_implementation = {item.implementation_id: item for item in expected.routes().available}

    # Listing names every implementation as its own explicit choice.
    assert cli(["pipeline", "routes", *common, "--formula", FORMULA, "--json"]) == 0
    listing = read_json(capsys)
    assert {
        (item["implementation_id"], item["status"], item["transport"])
        for item in listing["available"]
    } == {(STANDARD, "available", "in-process"), (EDITORIAL, "available", "in-process")}
    assert {item["implementation_id"]: item["id"] for item in listing["available"]} == {
        key: item.id for key, item in by_implementation.items()
    }
    selection = ["--formula", FORMULA, "--implementation", EDITORIAL]
    assert cli(["pipeline", "routes", *common, *selection]) == 0
    out = capsys.readouterr().out
    assert f"formula: {FORMULA}" in out
    assert f"implementation: {EDITORIAL}" in out and "transport: in-process" in out
    output = tmp_path / "ingredient.docx"
    choice = ["pipeline", "run", *common, *selection]
    destinations = ["--output", f"docx={output}", "--json"]
    # ``--to`` alone never executes, and a route is bound to its implementation.
    assert cli([*choice, *destinations]) == 2
    assert "never executes" in read_json(capsys, "err")["error"]["message"]
    assert (
        cli(
            [
                *choice,
                "--route",
                by_implementation[EDITORIAL].id,
                "--implementation",
                STANDARD,
                *destinations,
            ]
        )
        == 3
    )
    assert read_json(capsys, "err")["error"]["code"] == "route-unknown"
    assert not output.exists() and pandoc.calls == []
    assert cli([*choice, "--route", by_implementation[EDITORIAL].id, *destinations]) == 0
    payload = read_json(capsys)
    provenance = payload["result"]["provenance"]
    assert (provenance["formula_id"], provenance["implementation_id"]) == (FORMULA, EDITORIAL)
    assert provenance["transform_ids"] == [EDITORIAL_STEP, *NESTED_STEPS]
    assert provenance["step_transports"] == list(STEP_TRANSPORTS)
    assert output.read_bytes().startswith(b"PK\x03\x04")
    assert pandoc.calls == NESTED_CALLS
    # Each effective record still comes from the manifest that declares it.
    for ref, source_id in ((STANDARD_STEP, PRIVATE_MANIFEST), (NESTED, OFFICIAL_SOURCE)):
        assert cli(["catalog", "show", ref, *base, "--json"]) == 0
        assert read_json(capsys)["record"]["provenance"]["source_id"] == source_id

    # The lock is the lock the Python surface records for the same selection.
    lock = tmp_path / "ingredient.lock.json"
    created = [
        "catalog",
        "lock",
        "create",
        str(lock),
        FORMULA,
        "--implementation",
        STANDARD,
        *base,
        "--json",
    ]
    assert cli(created) == 0
    assert read_json(capsys)["lock_json"] == expected.lock(STANDARD).to_json()
    assert cli(["catalog", "lock", "verify", str(lock), *base, "--json"]) == 0
    assert read_json(capsys)["changes"] == []
    # The setup report reaches the nested requirement and both declared modes.
    assert cli(["catalog", "check", FORMULA, "--implementation", STANDARD, *base, "--json"]) == 0
    report = read_json(capsys)
    assert [(item["requirement_id"], item["state"]) for item in report["candidates"]] == [
        (REQUIREMENT, "available")
    ]
    assert AUTHORED_SETUP in report["candidates"][0]["instructions"][0]["command"]
    assert sorted(
        (item["implementation_id"], item["transport"], item["state"]) for item in report["modes"]
    ) == sorted([(STANDARD, "in-process", "available"), (NESTED, "cli", "available")])


def test_cli_missing_pandoc_inspects_and_blocks_with_authored_remediation(
    tmp_path, capsys, monkeypatch
):
    fake_executable(monkeypatch, found=False)
    pandoc = FakePandoc()
    installed(monkeypatch, pandoc)
    cli = pipeline_cli.main
    base = [
        "--catalog",
        str(PROJECT),
        "--installed-catalogs",
        "--cache-root",
        str(tmp_path / "cli"),
    ]
    # The setup report names the missing executable and its authored setup.
    check = ["catalog", "check", FORMULA, "--implementation", STANDARD, *base, "--json"]
    assert cli(check) == 0
    report = read_json(capsys)
    (candidate,) = report["candidates"]
    assert (candidate["requirement_id"], candidate["kind"], candidate["state"]) == (
        REQUIREMENT,
        "executable",
        "missing",
    )
    assert [item["command"] for item in candidate["instructions"]] == [
        AUTHORED_SETUP,
        'pip install "pandoc"',
        "Download from https://pandoc.org/installing.html",
    ]
    assert sorted(
        (item["implementation_id"], item["transport"], item["state"]) for item in report["modes"]
    ) == sorted([(STANDARD, "in-process", "blocked"), (NESTED, "cli", "blocked")])
    assert all(REQUIREMENT in item["requirement_ids"] for item in report["modes"])
    # Inspection still lists the chain; execution stays blocked with that setup.
    common = [
        str(PROJECT / "ingredient.xml"),
        "--to",
        DOCX,
        "--format",
        INGREDIENT,
        *base,
        "--formula",
        FORMULA,
        "--implementation",
        STANDARD,
    ]
    assert cli(["pipeline", "routes", *common, "--json"]) == 0
    listing = read_json(capsys)
    assert listing["available"] == [] and len(listing["blocked"]) == 1
    (blocked,) = listing["blocked"]
    assert [step["transform_id"] for step in blocked["steps"]] == [STANDARD_STEP, *NESTED_STEPS]
    assert [item["summary"] for item in blocked["remediation"]] == [MISSING_PANDOC]
    output = tmp_path / "never.docx"
    assert (
        cli(
            [
                "pipeline",
                "run",
                *common,
                "--route",
                blocked["id"],
                "--output",
                f"docx={output}",
                "--json",
            ]
        )
        == 3
    )
    error = read_json(capsys, "err")["error"]
    assert error["code"] == "route-blocked"
    assert error["remediation"]["summary"] == MISSING_PANDOC
    assert not output.exists() and pandoc.calls == []


def test_cli_exact_override_applies_to_one_invocation(tmp_path, capsys, monkeypatch):
    fake_executable(monkeypatch)
    pandoc = FakePandoc()
    cli = pipeline_cli.main
    release = Release(tmp_path, monkeypatch)
    installed(monkeypatch, pandoc, release)
    cache = ["--cache-root", str(tmp_path / "cli")]
    plain = ["--installed-catalogs", *cache]
    override = ["--catalog", OVERRIDE_MANIFEST, *plain]
    authorized = [*override, "--catalog-override", STANDARD_STEP]
    show = ["catalog", "show", STANDARD_STEP, "--json"]
    # Without the opt-in the local and installed definitions compete.
    assert cli([*show, *override]) == 3
    assert "competing definitions" in read_json(capsys, "err")["error"]["message"]
    assert cli([*show, *authorized]) == 0
    shown = read_json(capsys)["record"]
    assert shown["settings"] == LOCAL_SETTING
    assert shown["provenance"]["source_id"] == OVERRIDE_MANIFEST
    # The same options run the replacement and lock it.
    common = [
        str(PROJECT / "ingredient.xml"),
        "--to",
        DOCX,
        "--format",
        INGREDIENT,
        *authorized,
        "--formula",
        FORMULA,
        "--implementation",
        STANDARD,
    ]
    assert cli(["pipeline", "routes", *common, "--json"]) == 0
    (candidate,) = read_json(capsys)["available"]
    assert [step["transform_id"] for step in candidate["steps"]] == [STANDARD_STEP, *NESTED_STEPS]
    output = tmp_path / "overridden.docx"
    assert (
        cli(
            [
                "pipeline",
                "run",
                *common,
                "--route",
                candidate["id"],
                "--output",
                f"docx={output}",
                "--json",
            ]
        )
        == 0
    )
    assert b"Project edition" in output.read_bytes()
    assert read_json(capsys)["result"]["provenance"]["step_transports"] == list(STEP_TRANSPORTS)
    assert pandoc.calls == NESTED_CALLS
    lock = tmp_path / "override.lock.json"
    assert (
        cli(
            [
                "catalog",
                "lock",
                "create",
                str(lock),
                FORMULA,
                "--implementation",
                STANDARD,
                *authorized,
                "--json",
            ]
        )
        == 0
    )
    locked = json.loads(read_json(capsys)["lock_json"])
    assert OVERRIDE_MANIFEST in locked["manifests"] and RELEASE_SOURCE in locked["manifests"]
    assert cli(["catalog", "lock", "verify", str(lock), *authorized, "--json"]) == 0
    assert read_json(capsys)["changes"] == []
    # Another invocation without the opt-in sees the baseline and stales the lock.
    assert cli([*show, *plain]) == 0
    baseline = read_json(capsys)["record"]
    assert baseline["settings"] == STANDARD_SETTING
    assert baseline["provenance"]["source_id"] == RELEASE_SOURCE
    assert cli(["catalog", "lock", "verify", str(lock), *plain, "--json"]) == 3
    error = read_json(capsys, "err")["error"]
    assert error["code"] == "lock-stale" and "no longer contributes" in error["message"]
    # An installed definition cannot be replaced from the same opt-in.
    assert cli([*show, *override, "--catalog-override", NESTED]) == 3
    assert "does not define it" in read_json(capsys, "err")["error"]["message"]


def test_cli_removed_selection_blocks_and_lock_review_is_explicit(tmp_path, capsys, monkeypatch):
    fake_executable(monkeypatch)
    pandoc = FakePandoc()
    cli = pipeline_cli.main
    release = Release(tmp_path, monkeypatch)
    installed(monkeypatch, pandoc, release)
    plain = ["--installed-catalogs", "--cache-root", str(tmp_path / "cli")]
    document = str(PROJECT / "ingredient.xml")
    lock = tmp_path / "editorial.lock.json"
    routes = [
        "pipeline",
        "routes",
        document,
        "--to",
        DOCX,
        "--format",
        INGREDIENT,
        *plain,
        "--formula",
        FORMULA,
    ]
    assert cli([*routes, "--implementation", EDITORIAL, "--json"]) == 0
    (candidate,) = read_json(capsys)["available"]
    assert (
        cli(
            [
                "catalog",
                "lock",
                "create",
                str(lock),
                FORMULA,
                "--implementation",
                EDITORIAL,
                *plain,
                "--json",
            ]
        )
        == 0
    )
    assert read_json(capsys)["implementation"] == EDITORIAL
    text = lock.read_text(encoding="utf-8")

    release.upgrade(without_tables(manifest_text(), *EDITORIAL_TABLES), "1.1.0")
    # The removed implementation is not replaced by another method.
    assert cli([*routes, "--implementation", EDITORIAL, "--json"]) == 3
    error = read_json(capsys, "err")["error"]
    assert error["code"] == "formula-selection-invalid" and EDITORIAL in error["message"]
    output = tmp_path / "never.docx"
    run = [
        "pipeline",
        "run",
        *routes[2:],
        "--route",
        candidate["id"],
        "--output",
        f"docx={output}",
        "--json",
    ]
    assert cli([*run, "--implementation", EDITORIAL]) == 3
    error = read_json(capsys, "err")["error"]
    assert error["code"] == "formula-selection-invalid" and EDITORIAL in error["message"]
    assert cli(run) == 3
    assert read_json(capsys, "err")["error"]["code"] == "route-unknown"
    assert not output.exists() and pandoc.calls == []
    # Its lock is stale, and an update keeps the vanished selection.
    assert cli(["catalog", "lock", "verify", str(lock), *plain, "--json"]) == 3
    error = read_json(capsys, "err")["error"]
    assert error["code"] == "lock-stale" and "is not in the catalog" in error["message"]
    assert cli(["catalog", "lock", "update", str(lock), GRAMMAR, *plain, "--json"]) == 3
    assert lock.read_text(encoding="utf-8") == text
    # What remains is listed and runs only when selected.
    assert cli([*routes, "--json"]) == 0
    assert [item["implementation_id"] for item in read_json(capsys)["available"]] == [STANDARD]


# --------------------------------------------------------------------------
# MCP surface


def test_mcp_inspects_clean_and_runs_the_selected_chain_through_trusted_execution(
    tmp_path, monkeypatch
):
    pytest.importorskip("mcp")
    import anyio
    from tests.mcp.test_pipeline_execution import _InProcessTrusted
    from tests.mcp.test_pipeline_tools import call, upload_files
    from tests.mcp.test_server import connected, create_workspace

    fake_executable(monkeypatch)
    pandoc = FakePandoc()
    point = installed(monkeypatch, pandoc)
    expected = make_scene(
        Catalog.discover(sources=[WorkspaceSource(manifest_text())]),
        VerifiedResourceStore(ResourceCache(tmp_path / "python")),
        ingredient_document(source_id="ingredient.xml", base_uri="/workspace/ingredient.xml"),
    )
    by_implementation = {item.implementation_id: item for item in expected.routes().available}

    async def scenario():
        # The clean worker is the real isolated subprocess here: it needs no
        # fake to list the project, and it never loads an installed provider.
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await upload_files(client, workspace, project_files())
            common = {
                "workspace_id": workspace,
                "document": {"path": "ingredient.xml"},
                "catalog_manifests": [{"path": "catalog.toml"}],
                "source_format": INGREDIENT,
                "target_format": DOCX,
            }
            # The clean worker lists both choices with the authored setup and
            # never loads the provider.
            result, listed = await call(
                client, "pyxsd_pipeline_routes", {**common, "formula": FORMULA}
            )
            assert not result.is_error, listed
            assert listed["data"]["routes"]["available"] == []
            blocked = {
                item["implementation_id"]: item for item in listed["data"]["routes"]["blocked"]
            }
            assert set(blocked) == {STANDARD, EDITORIAL}
            assert {key: item["id"] for key, item in blocked.items()} == {
                key: item.id for key, item in by_implementation.items()
            }
            editorial = blocked[EDITORIAL]
            assert [step["transform_id"] for step in editorial["steps"]] == [
                EDITORIAL_STEP,
                *NESTED_STEPS,
            ]
            summaries = [item["summary"] for item in editorial["remediation"]]
            assert any("requires trusted-local execution" in text for text in summaries)
            assert any(
                f"{REQUIREMENT}: requires trusted-local execution. {AUTHORED_SETUP}" in text
                for text in summaries
            )
            assert point.load.arguments == [] and trusted.calls == []
            # The selected implementation is one explicit route.
            result, listed = await call(
                client,
                "pyxsd_pipeline_routes",
                {**common, "formula": FORMULA, "implementation": EDITORIAL},
            )
            (candidate,) = listed["data"]["routes"]["blocked"]
            assert candidate["id"] == editorial["id"] and candidate["transport"] is None
            run = {
                **common,
                "formula": FORMULA,
                "implementation": EDITORIAL,
                "route_id": candidate["id"],
                "outputs": ["ingredient.docx"],
            }
            result, payload = await call(
                client, "pyxsd_pipeline_run", {**run, "implementation": STANDARD}
            )
            assert result.is_error and payload["data"]["fault"]["code"] == "route-unknown"
            assert trusted.calls == [] and point.load.arguments == []
            result, ran = await call(client, "pyxsd_pipeline_run", run)
            assert not result.is_error, ran
            (artifact,) = ran["artifacts"]
            content = await services.outputs.read(artifact["id"], offset=0, length=artifact["size"])
            assert artifact["media_type"] == TARGET.media_type
            assert content.startswith(b"PK\x03\x04") and b"Declared functions" in content
            provenance = ran["data"]["result"]["provenance"]
            assert (provenance["formula_id"], provenance["implementation_id"]) == (
                FORMULA,
                EDITORIAL,
            )
            assert provenance["transform_ids"] == [EDITORIAL_STEP, *NESTED_STEPS]
            assert provenance["step_transports"] == list(STEP_TRANSPORTS)
            assert trusted.calls[-1]["route_id"] == candidate["id"]
            assert pandoc.calls == NESTED_CALLS
            # The lock equals the record of the same selection in Python.
            request = {"workspace_id": workspace, "catalog_manifests": [{"path": "catalog.toml"}]}
            result, created = await call(
                client,
                "pyxsd_catalog_lock",
                {**request, "action": "create", "formula": FORMULA, "implementation": EDITORIAL},
            )
            assert not result.is_error, created
            assert created["data"]["lock_json"] == expected.lock(EDITORIAL).to_json()
            result, verified = await call(
                client,
                "pyxsd_catalog_lock",
                {**request, "action": "verify", "lock_json": created["data"]["lock_json"]},
            )
            assert not result.is_error and verified["data"]["changes"] == []

    anyio.run(scenario)


def test_mcp_override_is_per_call_and_leaves_a_second_project_unchanged(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import anyio
    from tests.mcp.test_pipeline_execution import _InProcessCleanPool, _InProcessTrusted
    from tests.mcp.test_pipeline_tools import call, upload_files
    from tests.mcp.test_server import connected, create_workspace

    fake_executable(monkeypatch)
    pandoc = FakePandoc()
    release = Release(tmp_path, monkeypatch)
    installed(monkeypatch, pandoc, release)
    second_expected = (
        make_scene(release.catalog(), VerifiedResourceStore(ResourceCache(tmp_path / "python")))
        .lock(STANDARD)
        .to_json()
    )

    async def scenario():
        async with connected(tmp_path, execution_backend="trusted-local") as (client, services):
            services.pipeline.pool = _InProcessCleanPool(services.pipeline.limits)
            services.pipeline.trusted_execution = _InProcessTrusted(services.pipeline.limits)
            second = await create_workspace(client)
            await upload_files(
                client, second, {"ingredient.xml": project_files()["ingredient.xml"]}
            )
            second_request = {"workspace_id": second, "catalog_manifests": []}
            create = {"action": "create", "formula": FORMULA, "implementation": STANDARD}
            result, before = await call(client, "pyxsd_catalog_lock", {**second_request, **create})
            assert not result.is_error, before
            assert before["data"]["lock_json"] == second_expected

            first = await create_workspace(client)
            await upload_files(
                client,
                first,
                project_files(OVERRIDE, OVERRIDE_FILES)
                | {"ingredient.xml": project_files()["ingredient.xml"]},
            )
            first_request = {"workspace_id": first, "catalog_manifests": [{"path": "catalog.toml"}]}
            shown = {"action": "show", "ref": STANDARD_STEP}
            # Without the opt-in the local and installed definitions compete.
            result, payload = await call(
                client, "pyxsd_catalog_records", {**first_request, **shown}
            )
            assert (
                result.is_error and "competing definitions" in payload["data"]["fault"]["message"]
            )
            opted = {**first_request, "catalog_overrides": [STANDARD_STEP]}
            result, record = await call(client, "pyxsd_catalog_records", {**opted, **shown})
            assert not result.is_error, record
            assert record["data"]["record"]["settings"] == LOCAL_SETTING
            assert record["data"]["record"]["provenance"]["source_id"] == "catalog.toml"
            pipeline = {
                **opted,
                "document": {"path": "ingredient.xml"},
                "source_format": INGREDIENT,
                "target_format": DOCX,
                "formula": FORMULA,
                "implementation": STANDARD,
            }
            result, listed = await call(client, "pyxsd_pipeline_routes", pipeline)
            (candidate,) = listed["data"]["routes"]["blocked"]
            assert [step["transform_id"] for step in candidate["steps"]] == [
                STANDARD_STEP,
                *NESTED_STEPS,
            ]
            result, ran = await call(
                client,
                "pyxsd_pipeline_run",
                {**pipeline, "route_id": candidate["id"], "outputs": ["ingredient.docx"]},
            )
            assert not result.is_error, ran
            (artifact,) = ran["artifacts"]
            content = await services.outputs.read(artifact["id"], offset=0, length=artifact["size"])
            assert b"Project edition" in content
            assert pandoc.calls == NESTED_CALLS
            result, created = await call(client, "pyxsd_catalog_lock", {**opted, **create})
            lock_json = created["data"]["lock_json"]
            assert set(json.loads(lock_json)["manifests"]) == {
                "catalog.toml",
                RELEASE_SOURCE,
                *OFFICIAL_MANIFESTS_LOCKED,
            }
            # The second project is unchanged on the same installed catalogs.
            result, after = await call(client, "pyxsd_catalog_lock", {**second_request, **create})
            assert after["data"]["lock_json"] == before["data"]["lock_json"]
            result, stale = await call(
                client,
                "pyxsd_catalog_lock",
                {**second_request, "action": "verify", "lock_json": lock_json},
            )
            assert result.is_error and "no longer contributes" in stale["data"]["fault"]["message"]
            result, updated = await call(
                client,
                "pyxsd_catalog_lock",
                {
                    **second_request,
                    "action": "update",
                    "lock_json": lock_json,
                    "refs": [GRAMMAR],
                },
            )
            assert not result.is_error, updated
            assert updated["data"]["lock_json"] == before["data"]["lock_json"]
            assert {change["kind"] for change in updated["data"]["changes"]} == {"removed"}

    anyio.run(scenario)
