"""Explicit and installed sources locate manifest bytes without parsing."""

import importlib
import importlib.metadata
import importlib.resources
import io
import os
import sys
import types
import zipfile
from dataclasses import FrozenInstanceError
from pathlib import Path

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
    ManifestStream,
    PackageCatalogSource,
)

ENVELOPE = (
    'catalog_version = 1\nmanifest_id = "demo/manifest"\n'
    'namespace = "demo"\nmanifest_revision = "r1"\n'
)
RESOURCE_ID = "catalog:demo/resource/base@1"
_DEFAULT_DATA = ENVELOPE.encode("utf-8")
_DEFAULT_PACKAGE = PackageLocator("demo_pkg")


def write_manifest(path, body=ENVELOPE):
    path.write_text(body, encoding="utf-8")
    return path


def stream_data(offer):
    with offer.opener() as stream:
        return stream.read()


class FakeTraversable:
    """A resource tree that exposes no filesystem path and no eager bytes."""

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

    def is_dir(self):
        return self._data is None

    def open(self, mode="r"):
        assert mode == "rb"
        return io.BytesIO(self._data)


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


def test_manifest_stream_carries_an_opener_and_the_same_identity():
    stream = ManifestStream(
        lambda: io.BytesIO(b"data"),
        "installed:demo-dist:official:a.toml",
        package=PackageLocator("demo_pkg"),
        distribution="demo-dist",
        distribution_version="1.0",
        entry_point="official",
        manifest_path="a.toml",
    )
    with stream.opener() as opened:
        assert opened.read() == b"data"
    assert stream.source_id == "installed:demo-dist:official:a.toml"
    assert stream.base_directory is None
    assert stream.package == PackageLocator("demo_pkg")
    assert (stream.distribution, stream.distribution_version) == ("demo-dist", "1.0")
    assert (stream.entry_point, stream.manifest_path) == ("official", "a.toml")
    with pytest.raises(FrozenInstanceError):
        stream.source_id = "other"


def test_manifest_stream_requires_a_callable_opener():
    with pytest.raises(TypeError, match="opener"):
        ManifestStream(io.BytesIO(b"data"), "a.toml")


def test_manifest_stream_shares_the_offer_field_rules():
    with pytest.raises(CatalogDefinitionError, match="nonblank") as caught:
        ManifestStream(lambda: io.BytesIO(b""), " ")
    assert caught.value.path == ("source_id",)
    with pytest.raises(TypeError, match="source_id"):
        ManifestStream(lambda: io.BytesIO(b""), 1)
    with pytest.raises(TypeError, match="base_directory"):
        ManifestStream(lambda: io.BytesIO(b""), "a.toml", base_directory=1)
    with pytest.raises(TypeError, match="package"):
        ManifestStream(lambda: io.BytesIO(b""), "a.toml", package="demo")


# -- file sources ------------------------------------------------------------


def test_file_source_offers_a_bounded_stream_for_one_file(tmp_path):
    path = write_manifest(tmp_path / "catalog.toml")
    source = FileCatalogSource(path)
    offers = list(source.manifests())
    assert len(offers) == 1
    offer = offers[0]
    assert isinstance(offer, ManifestStream)
    assert stream_data(offer) == path.read_bytes()
    assert offer.source_id == str(path)
    assert offer.base_directory == str(path.parent)
    assert offer.package is None
    assert source.overrides == ()
    assert source.path == str(path)
    assert isinstance(source, CatalogSource)


def test_file_source_never_reads_a_file_eagerly(tmp_path, monkeypatch):
    path = write_manifest(tmp_path / "catalog.toml")
    content = path.read_bytes()
    source = FileCatalogSource(tmp_path)

    def read_bytes(self):
        raise AssertionError("FileCatalogSource read a whole file eagerly")

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    offers = list(source.manifests())
    assert len(offers) == 1
    assert stream_data(offers[0]) == content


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


def test_file_source_offers_a_symlink_to_a_toml_file_and_skips_a_dangling_one(tmp_path):
    directory = tmp_path / "manifests"
    directory.mkdir()
    target = write_manifest(tmp_path / "real.toml")
    link = directory / "linked.toml"
    dangling = directory / "dangling.toml"
    try:
        link.symlink_to(target)
        dangling.symlink_to(tmp_path / "missing.toml")
    except (OSError, NotImplementedError):
        pytest.skip("the platform cannot create symbolic links")
    offers = list(FileCatalogSource(directory).manifests())
    assert [offer.source_id for offer in offers] == [str(link)]
    assert stream_data(offers[0]) == target.read_bytes()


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


def install_trees(monkeypatch, trees):
    anchors = []

    def files(anchor):
        anchors.append(anchor)
        return trees[anchor]

    monkeypatch.setattr(importlib.resources, "files", files)
    return anchors


def single_resource_tree(name, data, filename="core.toml"):
    return FakeTraversable(name, children=[FakeTraversable(filename, data)])


class StreamSource:
    """A custom catalog source whose offers are manifest streams."""

    def __init__(
        self,
        data=_DEFAULT_DATA,
        *,
        overrides=(),
        package=_DEFAULT_PACKAGE,
        manifest_path="core.toml",
        base_directory=None,
        offer_type=ManifestStream,
    ):
        self._data = data
        self._overrides = tuple(overrides)
        self._package = package
        self._manifest_path = manifest_path
        self._base_directory = base_directory
        self._offer_type = offer_type

    @property
    def overrides(self):
        return self._overrides

    def manifests(self):
        if self._offer_type is ManifestOffer:
            yield ManifestOffer(
                self._data,
                "custom:core.toml",
                base_directory=self._base_directory,
                package=self._package,
                manifest_path=self._manifest_path,
            )
            return
        yield ManifestStream(
            lambda: io.BytesIO(self._data),
            "custom:core.toml",
            base_directory=self._base_directory,
            package=self._package,
            manifest_path=self._manifest_path,
        )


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
    assert [stream_data(offer) for offer in offers] == [data] * 2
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
        "package:demo_pkg:manifests/one.toml",
        "package:demo_pkg:manifests/two.toml",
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
        stream_data(offer), source_id=offer.source_id, base_directory=offer.base_directory
    )
    package_manifest = ManifestReader.read(
        stream_data(package_offer),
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


# -- recursive package sources -----------------------------------------------


def recursive_tree(data):
    return FakeTraversable(
        "fixture_catalog",
        children=[
            FakeTraversable(
                "z-family",
                children=[
                    FakeTraversable(
                        "manifests",
                        children=[
                            FakeTraversable("b.toml", data),
                            FakeTraversable("sub", children=[FakeTraversable("nested.toml", data)]),
                            FakeTraversable("notes.txt", data),
                            FakeTraversable("directory.toml"),
                        ],
                    ),
                ],
            ),
            FakeTraversable(
                "a-family",
                children=[
                    FakeTraversable("assets", children=[FakeTraversable("notes.toml", data)]),
                    FakeTraversable(
                        "manifests",
                        children=[FakeTraversable("a.toml", data)],
                    ),
                ],
            ),
        ],
    )


def test_recursive_package_source_is_ordered_and_ignores_non_manifest_assets(monkeypatch):
    data = (ENVELOPE + "resources = {}\n").encode("utf-8")
    install_tree(monkeypatch, recursive_tree(data))
    source = PackageCatalogSource("fixture_catalog", recursive=True)
    offers = list(source.manifests())
    assert [offer.manifest_path for offer in offers] == [
        "a-family/manifests/a.toml",
        "z-family/manifests/b.toml",
        "z-family/manifests/sub/nested.toml",
    ]
    assert [offer.source_id for offer in offers] == [
        f"package:fixture_catalog:{path}"
        for path in (
            "a-family/manifests/a.toml",
            "z-family/manifests/b.toml",
            "z-family/manifests/sub/nested.toml",
        )
    ]
    assert [offer.package for offer in offers] == [PackageLocator("fixture_catalog")] * 3
    assert [stream_data(offer) for offer in offers] == [data] * 3
    assert source.package == PackageLocator("fixture_catalog")


def test_recursive_package_source_default_remains_immediate_only(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    install_tree(monkeypatch, recursive_tree(data))
    source = PackageCatalogSource("fixture_catalog")
    assert list(source.manifests()) == []


def test_recursive_package_source_reports_depth_before_reading_any_manifest(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    opened = []

    class RecordingTraversable(FakeTraversable):
        def open(self, mode="r"):
            opened.append(self.name)
            return super().open(mode)

    def make_deep(levels, name):
        node = FakeTraversable("manifests", children=[FakeTraversable("schema.toml", data)])
        # The node's own name is a directory name; wrap it under levels parents.
        node.name = "manifests"
        for index in range(levels):
            node = FakeTraversable(f"level-{index}", children=[node])
        return FakeTraversable(name, children=[node])

    tree = FakeTraversable(
        "fixture_catalog",
        children=[
            RecordingTraversable(
                "a-family",
                children=[
                    RecordingTraversable(
                        "manifests",
                        children=[RecordingTraversable("first.toml", data)],
                    )
                ],
            ),
            make_deep(8, "z-family"),
        ],
    )
    install_tree(monkeypatch, tree)
    source = PackageCatalogSource("fixture_catalog", recursive=True)
    with pytest.raises(CatalogDefinitionError, match="maximum depth 8"):
        list(source.manifests())
    assert opened == []


def test_recursive_package_source_depth_boundary_and_override(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    tree = FakeTraversable(
        "fixture_catalog",
        children=[
            FakeTraversable(
                "foo",
                children=[
                    FakeTraversable(
                        "manifests",
                        children=[FakeTraversable("schema.toml", data)],
                    )
                ],
            )
        ],
    )
    install_tree(monkeypatch, tree)
    assert [
        offer.manifest_path
        for offer in PackageCatalogSource(
            "fixture_catalog", recursive=True, max_depth=2
        ).manifests()
    ] == ["foo/manifests/schema.toml"]
    with pytest.raises(CatalogDefinitionError, match="maximum depth 1"):
        list(PackageCatalogSource("fixture_catalog", recursive=True, max_depth=1).manifests())


def test_recursive_package_source_can_start_inside_a_manifests_directory(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    tree = FakeTraversable(
        "fixture_catalog",
        children=[
            FakeTraversable(
                "foo",
                children=[
                    FakeTraversable(
                        "manifests",
                        children=[
                            FakeTraversable("schema.toml", data),
                            FakeTraversable(
                                "sub",
                                children=[FakeTraversable("extra.toml", data)],
                            ),
                        ],
                    )
                ],
            )
        ],
    )
    install_tree(monkeypatch, tree)
    source = PackageCatalogSource("fixture_catalog", "foo/manifests", recursive=True)
    offers = list(source.manifests())
    assert [offer.manifest_path for offer in offers] == [
        "foo/manifests/schema.toml",
        "foo/manifests/sub/extra.toml",
    ]
    assert [offer.package for offer in offers] == [
        PackageLocator("fixture_catalog", "foo/manifests")
    ] * 2


def test_recursive_package_source_reports_count_before_reading_any_manifest(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    opened = []

    class RecordingTraversable(FakeTraversable):
        def open(self, mode="r"):
            opened.append(self.name)
            return super().open(mode)

    tree = FakeTraversable(
        "fixture_catalog",
        children=[
            RecordingTraversable(
                "foo",
                children=[
                    RecordingTraversable(
                        "manifests",
                        children=[
                            RecordingTraversable("a.toml", data),
                            RecordingTraversable("b.toml", data),
                            RecordingTraversable("c.toml", data),
                        ],
                    )
                ],
            )
        ],
    )
    install_tree(monkeypatch, tree)
    source = PackageCatalogSource("fixture_catalog", recursive=True, max_manifests=2)
    with pytest.raises(CatalogDefinitionError, match="maximum manifest count 2"):
        list(source.manifests())
    assert opened == []
    assert [
        offer.manifest_path
        for offer in PackageCatalogSource(
            "fixture_catalog", recursive=True, max_manifests=3
        ).manifests()
    ] == [
        "foo/manifests/a.toml",
        "foo/manifests/b.toml",
        "foo/manifests/c.toml",
    ]


@pytest.mark.parametrize("recursive", [1, 0, "yes", None])
def test_package_source_requires_an_exact_recursive_flag(recursive):
    with pytest.raises(TypeError, match="recursive"):
        PackageCatalogSource("demo_pkg", recursive=recursive)


@pytest.mark.parametrize("name", ["max_depth", "max_manifests"])
@pytest.mark.parametrize("value", [True, 1.5, "8"])
def test_package_source_requires_integer_traversal_bounds(name, value):
    with pytest.raises(TypeError, match=name):
        PackageCatalogSource("demo_pkg", **{name: value})


@pytest.mark.parametrize("name", ["max_depth", "max_manifests"])
@pytest.mark.parametrize("value", [0, -1])
def test_package_source_requires_positive_traversal_bounds(name, value):
    with pytest.raises(CatalogDefinitionError, match="at least 1") as caught:
        PackageCatalogSource("demo_pkg", **{name: value})
    assert caught.value.path == (name,)


def test_recursive_package_source_reads_nested_manifests_from_a_zip(tmp_path, monkeypatch):
    anchor = "_pyxsd_zip_recursive_catalog"
    data = (ENVELOPE + "resources = {}\n").encode("utf-8")
    archive = tmp_path / "recursive_catalog.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr(f"{anchor}/__init__.py", b"")
        zipped.writestr(f"{anchor}/foo/manifests/schema.toml", data)
        zipped.writestr(f"{anchor}/foo/manifests/sub/extra.toml", data)
        zipped.writestr(f"{anchor}/foo/assets/notes.toml", data)
    monkeypatch.syspath_prepend(str(archive))
    importlib.invalidate_caches()
    try:
        module = importlib.import_module(anchor)
        offers = list(PackageCatalogSource(anchor, recursive=True).manifests())
        assert [offer.manifest_path for offer in offers] == [
            "foo/manifests/schema.toml",
            "foo/manifests/sub/extra.toml",
        ]
        assert [stream_data(offer) for offer in offers] == [data, data]
        assert [offer.package for offer in offers] == [PackageLocator(anchor)] * 2
        assert module.__name__ == anchor
    finally:
        sys.modules.pop(anchor, None)
        sys.modules.pop(f"{anchor}.foo", None)
        sys.modules.pop(f"{anchor}.foo.manifests", None)
        sys.modules.pop(f"{anchor}.foo.manifests.sub", None)


def test_recursive_package_source_skips_symlinks_and_non_regular_files(tmp_path, monkeypatch):
    anchor = "_pyxsd_recursive_fs_catalog"
    package = tmp_path / anchor
    manifests = package / "foo" / "manifests"
    manifests.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    data = (ENVELOPE + "resources = {}\n").encode("utf-8")
    (manifests / "schema.toml").write_bytes(data)
    (manifests / "notes.txt").write_text("ignored", encoding="utf-8")
    target = tmp_path / "target.toml"
    target.write_bytes(data)
    outside = tmp_path / "outside"
    (outside / "manifests").mkdir(parents=True)
    (outside / "manifests" / "leak.toml").write_bytes(data)
    link = package / "linked"
    linked_manifest = manifests / "linked.toml"
    linked_notes = manifests / "linked.txt"
    outside_link = package / "linked.toml"
    fifo = manifests / "pipe.toml"
    try:
        link.symlink_to(outside, target_is_directory=True)
        linked_manifest.symlink_to(target)
        linked_notes.symlink_to(manifests / "notes.txt")
        outside_link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("the platform cannot create symbolic links")
    try:
        os.mkfifo(fifo)
    except (AttributeError, OSError, NotImplementedError):
        fifo = None
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    try:
        offers = list(PackageCatalogSource(anchor, recursive=True).manifests())
    finally:
        sys.modules.pop(anchor, None)
        sys.modules.pop(f"{anchor}.foo", None)
        sys.modules.pop(f"{anchor}.foo.manifests", None)
    assert [offer.manifest_path for offer in offers] == [
        "foo/manifests/linked.toml",
        "foo/manifests/schema.toml",
    ]
    assert [stream_data(offer) for offer in offers] == [data, data]
    assert fifo is None or not fifo.is_file()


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
    data = ENVELOPE.encode("utf-8")
    install_tree(monkeypatch, single_resource_tree(module.__name__, data))
    loader = EntryPointSourceLoader(
        lambda: [entry_point("official", "fake_catalog_module", dist=("demo-dist", "2.0"))]
    )
    (source,) = loader.sources()
    (offer,) = source.manifests()
    assert offer.source_id == f"package:{module.__name__}:core.toml"
    assert offer.package == PackageLocator(module.__name__)
    assert offer.distribution_version == "2.0"
    assert stream_data(offer) == data


def test_loader_stamps_installed_identity_onto_a_factory_source(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    install_tree(monkeypatch, resource_tree(data))
    module = module_with("fake_catalog_factory", make=lambda: PackageCatalogSource("demo_pkg"))
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_factory:make")]
        )
        (source,) = loader.sources()
        offers = list(source.manifests())
    finally:
        del sys.modules[module.__name__]
    assert [offer.source_id for offer in offers] == [
        "package:demo_pkg:a.toml",
        "package:demo_pkg:b.toml",
    ]
    assert [offer.manifest_path for offer in offers] == ["a.toml", "b.toml"]
    assert [offer.package for offer in offers] == [PackageLocator("demo_pkg")] * 2
    assert [offer.distribution for offer in offers] == ["demo-dist"] * 2
    assert [offer.distribution_version for offer in offers] == ["1.0"] * 2
    assert [offer.entry_point for offer in offers] == ["official"] * 2
    assert [offer.base_directory for offer in offers] == [None, None]


def test_loader_stamps_every_source_of_a_multi_source_factory(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    install_trees(
        monkeypatch,
        {
            "first_pkg": single_resource_tree("first_pkg", data),
            "second_pkg": single_resource_tree("second_pkg", data, "second.toml"),
        },
    )
    module = module_with(
        "fake_catalog_batch",
        make=lambda: [PackageCatalogSource("first_pkg"), PackageCatalogSource("second_pkg")],
    )
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_batch:make")]
        )
        (source,) = loader.sources()
        offers = list(source.manifests())
    finally:
        del sys.modules[module.__name__]
    assert [offer.source_id for offer in offers] == [
        "package:first_pkg:core.toml",
        "package:second_pkg:second.toml",
    ]
    assert [stream_data(offer) for offer in offers] == [data, data]


def test_loader_rejects_duplicate_manifest_paths_in_one_entry_point(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    install_trees(
        monkeypatch,
        {
            "collision_first": single_resource_tree("collision_first", data),
            "collision_second": single_resource_tree("collision_second", data),
        },
    )
    module = module_with(
        "fake_catalog_loader_collision",
        make=lambda: [
            PackageCatalogSource("collision_first"),
            PackageCatalogSource("collision_second"),
        ],
    )
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_loader_collision:make")]
        )
        (source,) = loader.sources()
        with pytest.raises(CatalogConflict) as caught:
            list(source.manifests())
    finally:
        del sys.modules[module.__name__]
    message = caught.value.message
    for detail in ("official", "demo-dist", "core.toml", "collision_first", "collision_second"):
        assert detail in message


def test_loader_starts_a_fresh_anchor_map_per_enumeration(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    install_trees(
        monkeypatch,
        {
            "repeat_first": single_resource_tree("repeat_first", data, "first.toml"),
            "repeat_second": single_resource_tree("repeat_second", data, "second.toml"),
        },
    )
    module = module_with(
        "fake_catalog_repeatable",
        make=lambda: [
            PackageCatalogSource("repeat_first"),
            PackageCatalogSource("repeat_second"),
        ],
    )
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_repeatable:make")]
        )
        (source,) = loader.sources()
        first = list(source.manifests())
        second = list(source.manifests())
    finally:
        del sys.modules[module.__name__]
    expected = [
        "package:repeat_first:first.toml",
        "package:repeat_second:second.toml",
    ]
    assert [offer.source_id for offer in first] == expected
    assert [offer.source_id for offer in second] == expected
    assert [stream_data(offer) for offer in second] == [data, data]


def test_loader_concatenates_overrides_in_source_order(monkeypatch):
    first_override = "catalog:demo/schema/first@1"
    second_override = "catalog:demo/schema/second@1"
    module = module_with(
        "fake_catalog_overrides",
        make=lambda: [
            StreamSource(overrides=[first_override]),
            StreamSource(overrides=[second_override]),
        ],
    )
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_overrides:make")]
        )
        (source,) = loader.sources()
    finally:
        del sys.modules[module.__name__]
    assert source.overrides == (first_override, second_override)


def test_loader_clears_a_factory_offer_base_directory(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    module = module_with(
        "fake_catalog_custom", make=lambda: StreamSource(data, base_directory="/host")
    )
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_custom:make")]
        )
        (source,) = loader.sources()
        (offer,) = list(source.manifests())
    finally:
        del sys.modules[module.__name__]
    assert offer.base_directory is None
    assert offer.source_id == "custom:core.toml"
    assert offer.package == PackageLocator("demo_pkg")


def test_loader_rejects_a_factory_returning_a_file_source(tmp_path):
    path = write_manifest(tmp_path / "core.toml")
    module = module_with("fake_catalog_file_factory", make=lambda: FileCatalogSource(path))
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_file_factory:make")]
        )
        (source,) = loader.sources()
        with pytest.raises(CatalogDefinitionError) as caught:
            list(source.manifests())
    finally:
        del sys.modules[module.__name__]
    message = str(caught.value)
    assert "official" in message and "demo-dist" in message
    assert "FileCatalogSource" in message and "ManifestStream" in message
    assert "package anchor and a package-relative manifest_path" in message


@pytest.mark.parametrize(
    ("kwargs", "offer_type"),
    [
        ({"package": None}, ManifestStream),
        ({"manifest_path": None}, ManifestStream),
        ({"package": None}, ManifestOffer),
        ({"manifest_path": None}, ManifestOffer),
        ({"manifest_path": ""}, ManifestStream),
        ({"manifest_path": " \t "}, ManifestOffer),
        ({"manifest_path": "/abs.toml"}, ManifestStream),
        ({"manifest_path": "../x.toml"}, ManifestOffer),
        ({"manifest_path": "catalog/../x.toml"}, ManifestStream),
        ({"manifest_path": "catalog\\x.toml"}, ManifestOffer),
        ({"manifest_path": "catalog/\0x.toml"}, ManifestStream),
    ],
)
def test_loader_rejects_an_offer_without_a_normative_identity(kwargs, offer_type):
    module = module_with(
        "fake_catalog_unanchored",
        make=lambda: StreamSource(offer_type=offer_type, **kwargs),
    )
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [entry_point("official", "fake_catalog_unanchored:make")]
        )
        (source,) = loader.sources()
        with pytest.raises(CatalogDefinitionError) as caught:
            list(source.manifests())
    finally:
        del sys.modules[module.__name__]
    message = str(caught.value)
    assert "official" in message and "demo-dist" in message
    assert "StreamSource" in message and offer_type.__name__ in message
    assert "package anchor and a package-relative manifest_path" in message


def test_loader_sorts_for_diagnostics(monkeypatch):
    data = ENVELOPE.encode("utf-8")
    install_trees(
        monkeypatch,
        {
            "alpha_pkg": single_resource_tree("alpha_pkg", data),
            "beta_pkg": single_resource_tree("beta_pkg", data),
            "gamma_pkg": single_resource_tree("gamma_pkg", data),
        },
    )
    module = module_with(
        "fake_catalog_sorted",
        alpha_a=lambda: PackageCatalogSource("alpha_pkg"),
        beta_a=lambda: PackageCatalogSource("beta_pkg"),
        gamma_a=lambda: PackageCatalogSource("gamma_pkg"),
    )
    sys.modules[module.__name__] = module
    try:
        loader = EntryPointSourceLoader(
            lambda: [
                entry_point("a", "fake_catalog_sorted:beta_a", dist=("beta", "1")),
                entry_point("z", "fake_catalog_sorted:gamma_a", dist=("gamma", "1")),
                entry_point("a", "fake_catalog_sorted:alpha_a", dist=("alpha", "1")),
            ]
        )
        sources = loader.sources()
        identities = [next(iter(source.manifests())).source_id for source in sources]
    finally:
        del sys.modules[module.__name__]
    assert identities == [
        "package:alpha_pkg:core.toml",
        "package:beta_pkg:core.toml",
        "package:gamma_pkg:core.toml",
    ]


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
