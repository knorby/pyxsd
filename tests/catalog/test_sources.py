"""Explicit and installed sources locate manifest bytes without parsing."""

import importlib.metadata
import importlib.resources
import sys
import types
from dataclasses import FrozenInstanceError

import pytest

from pyxsd.catalog.errors import CatalogConflict, CatalogDefinitionError, CatalogIdentityError
from pyxsd.catalog.ids import CatalogId
from pyxsd.catalog.manifest import ManifestReader
from pyxsd.catalog.records import PackageLocator
from pyxsd.catalog.sources import (
    CatalogSource,
    EntryPointSourceLoader,
    FileCatalogSource,
    ManifestOffer,
    PackageCatalogSource,
)

ENVELOPE = 'catalog_version = 1\nnamespace = "demo"\nmanifest_revision = "r1"\n'
RESOURCE_ID = "catalog:demo/resource/base@1"


def write_manifest(path, body=ENVELOPE):
    path.write_text(body, encoding="utf-8")
    return path


class FakeTraversable:
    """A resource tree that exposes no filesystem path."""

    def __init__(self, name, data=None, children=()):
        self.name = name
        self._data = data
        self._children = {child.name: child for child in children}

    def joinpath(self, *parts):
        node = self
        for part in parts:
            node = node._children[part]
        return node

    def iterdir(self):
        return iter(self._children.values())

    def is_file(self):
        return self._data is not None

    def read_bytes(self):
        return self._data


class FakeDistribution:
    def __init__(self, name, version):
        self.name = name
        self.version = version


def entry_point(name, value, *, dist=("demo-dist", "1.0"), group="pyxsd.catalog"):
    point = importlib.metadata.EntryPoint(name=name, value=value, group=group)
    if dist is not None:
        point._for(FakeDistribution(*dist))
    return point


def module_with(name, **attributes):
    module = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    return module


# -- manifest offers ---------------------------------------------------------


def test_manifest_offer_carries_exact_bytes_and_identity():
    offer = ManifestOffer(
        b"data",
        "fixtures/a.toml",
        base_directory="fixtures",
        distribution="demo-dist",
        distribution_version="1.0",
        entry_point="official",
        manifest_path="a.toml",
    )
    assert offer.data == b"data"
    assert offer.source_id == "fixtures/a.toml"
    assert offer.base_directory == "fixtures"
    assert offer.package is None
    assert (offer.distribution, offer.distribution_version) == ("demo-dist", "1.0")
    assert (offer.entry_point, offer.manifest_path) == ("official", "a.toml")
    with pytest.raises(FrozenInstanceError):
        offer.source_id = "other"


@pytest.mark.parametrize("data", [bytearray(b"data"), memoryview(b"data"), "data"])
def test_manifest_offer_requires_exact_bytes(data):
    with pytest.raises(TypeError, match="data"):
        ManifestOffer(data, "fixtures/a.toml")


def test_manifest_offer_validates_its_identity_types():
    with pytest.raises(CatalogDefinitionError, match="nonblank") as caught:
        ManifestOffer(b"data", " ")
    assert caught.value.path == ("source_id",)
    with pytest.raises(TypeError, match="source_id"):
        ManifestOffer(b"data", 1)
    with pytest.raises(TypeError, match="base_directory"):
        ManifestOffer(b"data", "a.toml", base_directory=1)
    with pytest.raises(TypeError, match="package"):
        ManifestOffer(b"data", "a.toml", package="demo")


# -- file sources ------------------------------------------------------------


def test_file_source_reads_exactly_one_file(tmp_path):
    path = write_manifest(tmp_path / "catalog.toml")
    source = FileCatalogSource(path)
    offers = list(source.manifests())
    assert len(offers) == 1
    offer = offers[0]
    assert offer.data == path.read_bytes()
    assert offer.source_id == str(path)
    assert offer.base_directory == str(path.parent)
    assert offer.package is None
    assert source.overrides == ()
    assert source.path == str(path)
    assert isinstance(source, CatalogSource)


def test_file_source_directory_is_sorted_and_immediate_only(tmp_path):
    directory = tmp_path / "manifests"
    directory.mkdir()
    write_manifest(directory / "b.toml")
    write_manifest(directory / "a.toml")
    write_manifest(directory / "upper.TOML")
    (directory / "notes.txt").write_text("ignored", encoding="utf-8")
    nested = directory / "nested"
    nested.mkdir()
    write_manifest(nested / "c.toml")
    decoy = directory / "z.toml"
    decoy.mkdir()
    write_manifest(decoy / "inner.toml")
    write_manifest(tmp_path / "outside.toml")

    offers = list(FileCatalogSource(directory).manifests())
    assert [offer.source_id for offer in offers] == [
        str(directory / "a.toml"),
        str(directory / "b.toml"),
    ]
    assert [offer.base_directory for offer in offers] == [str(directory)] * 2


def test_file_source_does_not_scan_the_working_directory(tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    write_manifest(elsewhere / "stray.toml")
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(elsewhere)
    assert list(FileCatalogSource(empty).manifests()) == []


def test_file_source_keeps_the_path_spelling_it_was_given():
    assert FileCatalogSource("~/catalogs").path == "~/catalogs"
    assert FileCatalogSource("catalogs/").path == "catalogs/"


@pytest.mark.parametrize("value", ["", " ", "\t\n"])
def test_file_source_rejects_a_blank_path(value):
    with pytest.raises(
        CatalogDefinitionError, match="path must be a nonblank filesystem path"
    ) as caught:
        FileCatalogSource(value)
    assert caught.value.path == ("path",)


class BytesPath:
    def __fspath__(self):
        return b"bytes"


def test_file_source_rejects_non_path_types():
    with pytest.raises(TypeError, match="path"):
        FileCatalogSource(1)
    with pytest.raises(TypeError, match="path"):
        FileCatalogSource(BytesPath())


def test_file_source_propagates_missing_paths(tmp_path):
    with pytest.raises(FileNotFoundError):
        list(FileCatalogSource(tmp_path / "missing.toml").manifests())


# -- source overrides --------------------------------------------------------


def test_file_source_overrides_are_canonical_and_ordered(tmp_path):
    first = "catalog:demo/schema/root@1"
    second = "catalog:demo/resource/base@2"
    source = FileCatalogSource(tmp_path / "a.toml", overrides=[second, first])
    assert source.overrides == (second, first)


@pytest.mark.parametrize("value", ["catalog:demo/schema/root@1", b"", bytearray()])
def test_file_source_overrides_reject_text_buffers(value):
    with pytest.raises(TypeError, match="overrides"):
        FileCatalogSource("a.toml", overrides=value)


def test_file_source_overrides_reject_non_string_members():
    with pytest.raises(TypeError, match="overrides"):
        FileCatalogSource("a.toml", overrides=["catalog:demo/schema/root@1", 1])


def test_file_source_overrides_require_canonical_ids():
    with pytest.raises(CatalogIdentityError, match="catalog"):
        FileCatalogSource("a.toml", overrides=["schema/root@1"])


def test_file_source_overrides_reject_repeats():
    with pytest.raises(CatalogConflict, match=RESOURCE_ID):
        FileCatalogSource("a.toml", overrides=[RESOURCE_ID, RESOURCE_ID])


# -- package sources ---------------------------------------------------------


def resource_tree(data):
    return FakeTraversable(
        "demo_pkg",
        children=[
            FakeTraversable("a.toml", data),
            FakeTraversable("b.toml", data),
            FakeTraversable("notes.txt", data),
            FakeTraversable("sub.toml"),
            FakeTraversable(
                "manifests",
                children=[
                    FakeTraversable("one.toml", data),
                    FakeTraversable("two.toml", data),
                ],
            ),
        ],
    )


def install_tree(monkeypatch, tree):
    anchors = []

    def files(anchor):
        anchors.append(anchor)
        return tree

    monkeypatch.setattr(importlib.resources, "files", files)
    return anchors


def test_package_source_reads_sorted_immediate_resources(monkeypatch):
    data = (ENVELOPE + "resources = {}\n").encode("utf-8")
    tree = resource_tree(data)
    anchors = install_tree(monkeypatch, tree)

    source = PackageCatalogSource("demo_pkg")
    offers = list(source.manifests())
    assert anchors == ["demo_pkg"]
    assert [offer.source_id for offer in offers] == [
        "package:demo_pkg:a.toml",
        "package:demo_pkg:b.toml",
    ]
    assert [offer.manifest_path for offer in offers] == ["a.toml", "b.toml"]
    assert [offer.package for offer in offers] == [PackageLocator("demo_pkg")] * 2
    assert [offer.data for offer in offers] == [data] * 2
    assert source.package == PackageLocator("demo_pkg")
    assert source.overrides == ()


def test_package_source_joins_a_directory_and_spells_installed_ids(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    anchors = install_tree(monkeypatch, resource_tree(data))

    source = PackageCatalogSource(
        "demo_pkg",
        "manifests",
        distribution="demo-dist",
        distribution_version="1.0",
        entry_point="official",
    )
    offers = list(source.manifests())
    assert anchors == ["demo_pkg"]
    assert [offer.source_id for offer in offers] == [
        "installed:demo-dist:official:manifests/one.toml",
        "installed:demo-dist:official:manifests/two.toml",
    ]
    assert [offer.manifest_path for offer in offers] == [
        "manifests/one.toml",
        "manifests/two.toml",
    ]
    assert [offer.package for offer in offers] == [PackageLocator("demo_pkg", "manifests")] * 2
    assert [offer.distribution for offer in offers] == ["demo-dist"] * 2
    assert [offer.distribution_version for offer in offers] == ["1.0"] * 2
    assert [offer.entry_point for offer in offers] == ["official"] * 2


def test_file_and_package_sources_share_the_manifest_digest(tmp_path, monkeypatch):
    path = write_manifest(tmp_path / "core.toml")
    data = path.read_bytes()
    install_tree(monkeypatch, resource_tree(data))
    (offer,) = list(FileCatalogSource(path).manifests())
    package_offer = next(iter(PackageCatalogSource("demo_pkg").manifests()))
    file_manifest = ManifestReader.read(
        offer.data, source_id=offer.source_id, base_directory=offer.base_directory
    )
    package_manifest = ManifestReader.read(
        package_offer.data,
        source_id=package_offer.source_id,
        package=package_offer.package,
        manifest_path=package_offer.manifest_path,
    )
    assert file_manifest.provenance.sha256 == package_manifest.provenance.sha256
    assert package_manifest.provenance.package == PackageLocator("demo_pkg")
    assert package_manifest.provenance.manifest_path == "a.toml"


def test_package_source_propagates_a_missing_module():
    with pytest.raises(ModuleNotFoundError):
        list(PackageCatalogSource("pyxsd_missing_catalog_module").manifests())


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"distribution": "demo"}, "together"),
        ({"entry_point": "official"}, "together"),
        ({"distribution_version": "1.0"}, "requires distribution"),
        ({"distribution": " ", "entry_point": "official"}, "nonblank"),
        ({"distribution": "demo", "entry_point": " "}, "nonblank"),
    ],
)
def test_package_source_validates_installed_metadata(kwargs, message):
    with pytest.raises(CatalogDefinitionError, match=message):
        PackageCatalogSource("demo_pkg", **kwargs)


def test_package_source_rejects_non_string_metadata():
    with pytest.raises(TypeError, match="distribution"):
        PackageCatalogSource("demo_pkg", distribution=1, entry_point="official")
    with pytest.raises(TypeError, match="distribution_version"):
        PackageCatalogSource(
            "demo_pkg",
            distribution="demo",
            entry_point="official",
            distribution_version=1,
        )


# -- entry-point loader ------------------------------------------------------


def test_loader_construction_enumerates_nothing():
    calls = []

    def enumerator():
        calls.append(True)
        return ()

    loader = EntryPointSourceLoader(enumerator)
    assert calls == []
    assert loader.sources() == ()
    assert calls == [True]


def test_loader_default_enumerator_asks_for_the_catalog_group(monkeypatch):
    calls = []

    def enumerator(*args, **kwargs):
        calls.append((args, kwargs))
        return ()

    monkeypatch.setattr(importlib.metadata, "entry_points", enumerator)
    assert EntryPointSourceLoader().sources() == ()
    assert calls == [((), {"group": "pyxsd.catalog"})]


def test_loader_rejects_a_non_callable_enumerator():
    with pytest.raises(TypeError, match="callable"):
        EntryPointSourceLoader(["not", "callable"])


def test_loader_reads_a_module_entry_point(monkeypatch):
    module = module_with("fake_catalog_module")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    loader = EntryPointSourceLoader(
        lambda: [entry_point("official", "fake_catalog_module", dist=("demo-dist", "2.0"))]
    )
    assert loader.sources() == (
        PackageCatalogSource(
            "fake_catalog_module",
            distribution="demo-dist",
            distribution_version="2.0",
            entry_point="official",
        ),
    )


def test_loader_accepts_a_factory_returning_one_source(tmp_path):
    path = write_manifest(tmp_path / "core.toml")
    module = module_with("fake_catalog_factory", make=lambda: FileCatalogSource(path))
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_factory:make")]
        )
        assert loader.sources() == (FileCatalogSource(path),)
    finally:
        del sys.modules[module.__name__]


def test_loader_accepts_a_factory_returning_several_sources(tmp_path):
    first = FileCatalogSource(tmp_path / "a.toml")
    second = FileCatalogSource(tmp_path / "b.toml")
    module = module_with("fake_catalog_batch", make=lambda: [first, second])
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_batch:make")]
        )
        assert loader.sources() == (first, second)
    finally:
        del sys.modules[module.__name__]


def test_loader_sorts_for_diagnostics(tmp_path):
    paths = {name: FileCatalogSource(tmp_path / name) for name in ("alpha-a", "alpha-z", "beta-a")}
    module = module_with(
        "fake_catalog_sorted",
        alpha_a=lambda: paths["alpha-a"],
        alpha_z=lambda: paths["alpha-z"],
        beta_a=lambda: paths["beta-a"],
    )
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [
                entry_point("a", "fake_catalog_sorted:beta_a", dist=("beta", "1")),
                entry_point("z", "fake_catalog_sorted:alpha_z", dist=("alpha", "1")),
                entry_point("a", "fake_catalog_sorted:alpha_a", dist=("alpha", "1")),
            ]
        )
        assert loader.sources() == (paths["alpha-a"], paths["alpha-z"], paths["beta-a"])
    finally:
        del sys.modules[module.__name__]


def test_loader_rejects_another_group_without_loading_it():
    loader = EntryPointSourceLoader(
        lambda: [entry_point("official", "module_that_must_not_be_imported", group="other.group")]
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        loader.sources()
    message = str(caught.value)
    assert "official" in message and "demo-dist" in message and "other.group" in message


@pytest.mark.parametrize("dist", [None, (None, "1.0"), ("demo-dist", None)])
def test_loader_requires_distribution_name_and_version(dist):
    loader = EntryPointSourceLoader(lambda: [entry_point("official", "demo", dist=dist)])
    with pytest.raises(CatalogDefinitionError, match="official"):
        loader.sources()


def test_loader_rejects_a_value_that_is_not_module_or_callable():
    module = module_with("fake_catalog_values", value=42)
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_values:value")]
        )
        with pytest.raises(CatalogDefinitionError) as caught:
            loader.sources()
    finally:
        del sys.modules[module.__name__]
    message = str(caught.value)
    assert "demo-dist" in message and "official" in message and "int" in message


def test_loader_rejects_a_factory_result_that_is_not_a_source():
    module = module_with("fake_catalog_bad_factory", make=lambda: 42)
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_bad_factory:make")]
        )
        with pytest.raises(CatalogDefinitionError) as caught:
            loader.sources()
    finally:
        del sys.modules[module.__name__]
    message = str(caught.value)
    assert "demo-dist" in message and "official" in message and "int" in message


def test_loader_rejects_a_member_that_is_not_a_source():
    module = module_with("fake_catalog_mixed_factory", make=lambda: [object()])
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_mixed_factory:make")]
        )
        with pytest.raises(CatalogDefinitionError) as caught:
            loader.sources()
    finally:
        del sys.modules[module.__name__]
    message = str(caught.value)
    assert "demo-dist" in message and "official" in message and "object" in message


def test_loader_propagates_factory_and_import_errors():
    module = module_with("fake_catalog_raising_factory", make=_boom)
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_raising_factory:make")]
        )
        with pytest.raises(RuntimeError, match="boom"):
            loader.sources()
    finally:
        del sys.modules[module.__name__]
    loader = EntryPointSourceLoader(lambda: [entry_point("official", "module_that_does_not_exist")])
    with pytest.raises(ModuleNotFoundError):
        loader.sources()


def _boom():
    raise RuntimeError("boom")


def test_catalog_id_parse_is_canonical(tmp_path):
    source = FileCatalogSource(tmp_path / "a.toml", overrides=["catalog:demo/schema/root@1"])
    assert source.overrides == (str(CatalogId.parse("catalog:demo/schema/root@1")),)
