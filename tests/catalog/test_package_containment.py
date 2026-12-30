"""Package-backed resource reads never follow symlinks outside the package root."""

from __future__ import annotations

import importlib
import importlib.resources
import io
import sys
from hashlib import sha256
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest

from pyxsd.catalog import (
    BundleError,
    Catalog,
    CatalogDefinitionError,
    CatalogId,
    CatalogResourcePolicy,
    FetchMode,
    FileCatalogSource,
    FormulaRecord,
    ManifestProvenance,
    ManifestReader,
    PackageCatalogSource,
    PackageLocator,
    ResourceCache,
    ResourceRecord,
    VerifiedResourceStore,
    build_bundle,
    resolve_formula,
)
from pyxsd.catalog.release import load_release_index
from pyxsd.remote import RemoteResourcePolicy

HEADER = (
    'catalog_version = 1\nmanifest_id = "containment/core"\n'
    'namespace = "demo"\nmanifest_revision = "1"\n\n'
)
CONTENT = b"verified package bytes\n"
OUTSIDE = b"outside host bytes\n"
SIMPLE_XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="root" type="xs:string"/>
</xs:schema>
"""
VALID_XML = "<root>ok</root>"
LINKED = "catalog:demo/resource/linked@1"
SCHEMA = "catalog:demo/schema/embedded@1"
FORMULA = "catalog:demo/formula/bundle-formula@1"


def resource_block(name, path, content):
    return (
        f'[resources.{name}]\nrevision = "1"\npath = "{path}"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\nmedia_type = "application/xml"\n\n'
    )


def make_link(target, link, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError):
        pytest.skip("the platform cannot create symbolic links")


def spy_outside(monkeypatch, outside):
    """Fail if any package read opens *outside*; return every opened path."""

    opened = []
    original = Path.open

    def spy(self, *args, **kwargs):
        opened.append(self)
        if Path(self).resolve() == outside.resolve():
            pytest.fail(f"package read opened the outside host file {self}")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    return opened


@pytest.fixture
def package_factory(tmp_path, monkeypatch):
    anchors = []

    def factory(body: str = "", files=()):
        anchor = f"_pyxsd_containment_{uuid4().hex}"
        package = tmp_path / anchor
        package.mkdir()
        (package / "__init__.py").write_bytes(b"")
        (package / "core.toml").write_text(HEADER + body, encoding="utf-8")
        for name, data in files:
            target = package / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        monkeypatch.syspath_prepend(str(tmp_path))
        importlib.invalidate_caches()
        anchors.append(anchor)
        return anchor, package

    yield factory
    for anchor in anchors:
        sys.modules.pop(anchor, None)


def store_for(tmp_path, name="cache"):
    return VerifiedResourceStore(ResourceCache(tmp_path / name))


def read_package_resource(tmp_path, anchor, store):
    record = Catalog.load([PackageCatalogSource(anchor)]).get(LINKED)
    assert isinstance(record, ResourceRecord)
    return store.read_local(record, provenance=record.provenance)


# -- read_local -----------------------------------------------------------------


@pytest.mark.parametrize("case", ["final", "intermediate", "directory"])
def test_package_read_local_rejects_symlink_escape(tmp_path, monkeypatch, package_factory, case):
    outside = tmp_path / "outside.xsd"
    outside.write_bytes(OUTSIDE)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "linked.xsd").write_bytes(OUTSIDE)
    if case == "final":
        anchor, package = package_factory(resource_block("linked", "data/linked.xsd", OUTSIDE))
        (package / "data").mkdir()
        make_link(outside, package / "data" / "linked.xsd")
    elif case == "intermediate":
        anchor, package = package_factory(
            resource_block("linked", "data/escape/linked.xsd", OUTSIDE)
        )
        (package / "data").mkdir()
        make_link(outside_dir, package / "data" / "escape", directory=True)
    else:
        # A locator directory that is a symlink leaving the package root still
        # cannot anchor a resource outside the anchor package.
        anchor, package = package_factory()
        make_link(outside_dir, package / "data", directory=True)

    store = store_for(tmp_path)
    if case == "directory":
        locator = PackageLocator(anchor, "data")
        manifest = ManifestReader.read(
            (HEADER + resource_block("linked", "linked.xsd", OUTSIDE)).encode(),
            source_id=f"package:{anchor}:data/core.toml",
            package=locator,
            manifest_path="core.toml",
        )
        record = manifest.records[CatalogId.parse(LINKED)]
        assert isinstance(record, ResourceRecord)
        view = store.read_local(record, provenance=record.provenance)
        assert view.source == f"package:{anchor}:data/linked.xsd"
    else:
        view = read_package_resource(tmp_path, anchor, store)
    opened = spy_outside(monkeypatch, outside)
    with pytest.raises(CatalogDefinitionError, match="resolves outside package") as caught:
        view.read_bytes()
    assert caught.value.path == ("path",)
    assert opened == []


def test_package_read_local_accepts_relative_and_contained_members(tmp_path, package_factory):
    body = resource_block("linked", "data/linked.xsd", CONTENT) + resource_block(
        "plain", "data/plain.xsd", CONTENT
    )
    anchor, package = package_factory(
        body, [("data/plain.xsd", CONTENT), ("data/real.xsd", CONTENT)]
    )
    make_link("real.xsd", package / "data" / "linked.xsd")
    store = store_for(tmp_path)
    for name, path in (("linked", "data/linked.xsd"), ("plain", "data/plain.xsd")):
        record = Catalog.load([PackageCatalogSource(anchor)]).get(f"catalog:demo/resource/{name}@1")
        assert isinstance(record, ResourceRecord)
        view = store.read_local(record, provenance=record.provenance)
        assert view.source == f"package:{anchor}:{path}"
        assert view.package == PackageLocator(anchor)
        assert view.read_bytes() == CONTENT


def test_local_file_catalog_absolute_path_is_preserved(tmp_path):
    outside = tmp_path / "local.xsd"
    outside.write_bytes(CONTENT)
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(HEADER + resource_block("linked", str(outside), CONTENT), encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    record = catalog.get(LINKED)
    assert isinstance(record, ResourceRecord)
    view = store_for(tmp_path).read_local(record, provenance=record.provenance)
    assert view.source == str(outside.resolve())
    assert view.package is None
    assert view.read_bytes() == CONTENT


# -- virtual traversables --------------------------------------------------------


class FakeNode:
    def __init__(self, name, data=None, children=()):
        self.name = name
        self._data = data
        self._children = {child.name: child for child in children}

    def joinpath(self, *parts):
        node = self
        for part in parts:
            node = node._children[part]
        return node

    def is_file(self):
        return self._data is not None

    def open(self, mode="rb"):
        assert mode == "rb"
        return io.BytesIO(self._data)


class SymlinkNode(FakeNode):
    def is_symlink(self):
        return True


def virtual_record(path="linked.xsd"):
    package = PackageLocator("virtual_pkg", "data")
    provenance = ManifestProvenance(
        "package:virtual_pkg:core.toml",
        sha256="0" * 64,
        manifest_revision="1",
        manifest_id="containment/core",
        package=package,
    )
    return ResourceRecord(
        "demo",
        "linked",
        "1",
        path=path,
        sha256=sha256(CONTENT).hexdigest(),
        media_type="application/xml",
        provenance=provenance,
    )


def test_virtual_traversable_reads_without_symlinks(tmp_path, monkeypatch):
    tree = FakeNode(
        "virtual_pkg",
        children=[FakeNode("data", children=[FakeNode("linked.xsd", CONTENT)])],
    )
    monkeypatch.setattr(importlib.resources, "files", lambda anchor: tree)
    record = virtual_record()
    view = store_for(tmp_path).read_local(record, provenance=record.provenance)
    assert view.source == "package:virtual_pkg:data/linked.xsd"
    assert view.read_bytes() == CONTENT


@pytest.mark.parametrize("case", ["member", "directory"])
def test_virtual_traversable_rejects_detectable_symlinks(tmp_path, monkeypatch, case):
    member = (
        SymlinkNode("linked.xsd", CONTENT) if case == "member" else FakeNode("linked.xsd", CONTENT)
    )
    directory = (
        SymlinkNode("data", children=[member])
        if case == "directory"
        else FakeNode("data", children=[member])
    )
    tree = FakeNode("virtual_pkg", children=[directory])
    monkeypatch.setattr(importlib.resources, "files", lambda anchor: tree)
    record = virtual_record()
    view = store_for(tmp_path).read_local(record, provenance=record.provenance)
    with pytest.raises(CatalogDefinitionError, match="must not follow a symlink") as caught:
        view.read_bytes()
    assert caught.value.path == ("path",)


# -- SchemaSource, fetch, bundle, and release index paths ------------------------


def schema_body(path="assets/entry.xsd"):
    return (
        resource_block("entry", path, SIMPLE_XSD)
        + '[schemas.embedded]\nrevision = "1"\nlanguage = "xsd"\nresource = "resource/entry@1"\n'
    )


def test_schema_source_rejects_package_symlink_escape(tmp_path, monkeypatch, package_factory):
    outside = tmp_path / "outside.xsd"
    outside.write_bytes(SIMPLE_XSD)
    anchor, package = package_factory(schema_body())
    (package / "assets").mkdir()
    make_link(outside, package / "assets" / "entry.xsd")
    catalog = Catalog.load([PackageCatalogSource(anchor)])
    source = catalog.schema_source(SCHEMA, cache_root=tmp_path / "cache")

    opened = spy_outside(monkeypatch, outside)
    with pytest.raises(CatalogDefinitionError, match="resolves outside package"):
        source.fetch()
    with pytest.raises(CatalogDefinitionError, match="resolves outside package"):
        source.compile()
    assert opened == []


def test_schema_source_compiles_contained_package_symlink(tmp_path, package_factory):
    anchor, package = package_factory(schema_body(), [("assets/real.xsd", SIMPLE_XSD)])
    make_link("real.xsd", package / "assets" / "entry.xsd")
    catalog = Catalog.load([PackageCatalogSource(anchor)])
    source = catalog.schema_source(SCHEMA, cache_root=tmp_path / "cache")
    views = source.fetch()
    assert [view.source for view in views] == [f"package:{anchor}:assets/entry.xsd"]
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors


def test_catalog_fetch_and_bundle_reject_package_symlink_escape(
    tmp_path, monkeypatch, package_factory
):
    outside = tmp_path / "outside.xsd"
    outside.write_bytes(OUTSIDE)
    body = (
        resource_block("linked", "data/linked.xsd", OUTSIDE)
        + '[formats.bar-xml]\nrevision = "1"\nrepresentation = "xdm-document"\n'
        'media_type = "application/xml"\n\n'
        '[formats.foo]\nrevision = "1"\nrepresentation = "xdm-document"\n'
        'media_type = "application/vnd.demo.foo+xml"\n\n'
        '[schemas.embedded]\nrevision = "1"\nlanguage = "xsd"\n'
        'resource = "resource/linked@1"\n\n'
        '[profiles.profile]\nrevision = "1"\nsource_format = "format/bar-xml@1"\n'
        'actions = [{ id = "check", kind = "validate", schema = "schema/embedded@1" }]\n\n'
        '[formulas.bundle-formula]\nrevision = "1"\ninput = "format/bar-xml@1"\n'
        'output = "format/foo@1"\nprofile = "profile/profile@1"\n'
    )
    anchor, package = package_factory(body)
    (package / "data").mkdir()
    make_link(outside, package / "data" / "linked.xsd")
    catalog = Catalog.load([PackageCatalogSource(anchor)])
    store = store_for(tmp_path)

    opened = spy_outside(monkeypatch, outside)
    policy = CatalogResourcePolicy(
        catalog, RemoteResourcePolicy(), store=store, fetch_mode=FetchMode.OFFLINE
    )
    (view,) = catalog.fetch([LINKED], store, policy)
    with pytest.raises(CatalogDefinitionError, match="resolves outside package"):
        view.read_bytes()
    destination = tmp_path / "bundle.tar.zst"
    with pytest.raises(CatalogDefinitionError, match="resolves outside package"):
        build_bundle(resolve_formula(catalog, FORMULA), store, destination, catalog=catalog)
    assert not destination.exists()
    assert opened == []


def test_release_index_rejects_package_symlink_escape(tmp_path, monkeypatch, package_factory):
    outside = tmp_path / "outside.json"
    outside.write_text('{"version": 1}', encoding="utf-8")
    anchor, package = package_factory()
    make_link(outside, package / "release.json")
    formula = FormulaRecord(
        "demo",
        "bundle-formula",
        "1",
        input="format/bar-xml@1",
        output="format/foo@1",
        provenance=ManifestProvenance(
            f"package:{anchor}:core.toml",
            sha256="0" * 64,
            manifest_revision="1",
            manifest_id="containment/core",
            package=PackageLocator(anchor),
        ),
    )
    opened = spy_outside(monkeypatch, outside)
    with pytest.raises(BundleError, match="release index in package"):
        load_release_index(formula)
    assert opened == []
