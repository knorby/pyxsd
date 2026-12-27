"""Catalog indexes: explicit and installed sources, overrides, and aliases."""

import importlib
import importlib.metadata
import io
import sys
from dataclasses import FrozenInstanceError
from hashlib import sha256
from itertools import permutations
from pathlib import Path
from types import MappingProxyType, ModuleType

import pytest

from pyxsd.catalog import (
    Catalog,
    CatalogCompatibilityError,
    CatalogConflict,
    CatalogDefinitionError,
    CatalogId,
    CatalogIdentityError,
    CatalogKind,
    CatalogRef,
    CatalogSettings,
    FetchMode,
    FileCatalogSource,
    ManifestOffer,
    ManifestReader,
    ManifestStream,
    PackageCatalogSource,
    PackageLocator,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.catalog.registry import _index, _new_catalog
from pyxsd.schemaless.errors import TomlLimitError, TomlParseError
from pyxsd.schemaless.toml_values import TomlLimits

ROOT = "catalog:demo/schema/root@1"
OTHER = "catalog:demo/schema/other@1"
RESOURCE = "catalog:demo/resource/base@1"
ALIAS = "catalog:demo/schema/root"
HEADER = (
    'catalog_version = 1\nmanifest_id = "demo/manifest"\n'
    'namespace = "demo"\nmanifest_revision = "r1"\n'
)
DIGEST = "0" * 64
_DEFAULT_DATA = HEADER.encode("utf-8")
_DEFAULT_PACKAGE = PackageLocator("demo_pkg")


def write(directory, name, body="", *, extra="", namespace="demo", revision="r1"):
    manifest_id = f"{namespace}/{name.removesuffix('.toml')}"
    header = (
        f"catalog_version = 1\nmanifest_id = {manifest_id!r}\n"
        f"namespace = {namespace!r}\nmanifest_revision = {revision!r}\n{extra}"
    )
    path = directory / name
    path.write_text(header + body, encoding="utf-8")
    return path


def resource(name="base", revision="1"):
    return (
        f'[resources.{name}]\nrevision = {revision!r}\npath = "{name}.xml"\n'
        f'sha256 = "{DIGEST}"\nmedia_type = "text/plain"\n'
    )


def schema(name="root", revision="1", description=None, resource_ref="resource/base@1"):
    body = (
        f'[schemas.{name}]\nrevision = {revision!r}\nlanguage = "xsd"\n'
        f"resource = {resource_ref!r}\n"
    )
    if description is not None:
        body += f"description = {description!r}\n"
    return body


def aliased(key, target, body=""):
    return body + f'[aliases]\n"{key}" = "{target}"\n'


class FakeDistribution:
    def __init__(self, name, version):
        self.name = name
        self.version = version


def entry_point(value, *, name="official", dist=("demo-dist", "1.0")):
    point = importlib.metadata.EntryPoint(name=name, value=value, group="pyxsd.catalog")
    if dist is not None:
        point._for(FakeDistribution(*dist))
    return point


def factory_module(name, factory):
    module = ModuleType(name)
    module.make = factory
    sys.modules[name] = module
    return module


def install_package(root, name, body, *, filename="core.toml", manifest_header=HEADER):
    package = root / name
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    path = package / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(manifest_header + body, encoding="utf-8")
    return path


class StreamSource:
    """A custom catalog source whose offers are manifest streams."""

    def __init__(
        self,
        data=_DEFAULT_DATA,
        *,
        overrides=(),
        package=_DEFAULT_PACKAGE,
        manifest_path="core.toml",
    ):
        self._data = data
        self._overrides = tuple(overrides)
        self._package = package
        self._manifest_path = manifest_path

    @property
    def overrides(self):
        return self._overrides

    def manifests(self):
        yield ManifestStream(
            lambda: io.BytesIO(self._data),
            "custom:core.toml",
            package=self._package,
            manifest_path=self._manifest_path,
        )


class CountingStream(io.BytesIO):
    """A binary stream that records how much a caller read from it."""

    def __init__(self, data):
        super().__init__(data)
        self.total = 0
        self.requests = []

    def read(self, size=-1):
        self.requests.append(size)
        chunk = super().read(size)
        self.total += len(chunk)
        return chunk


class CountingSource:
    """A source that offers one counted manifest stream."""

    def __init__(self, data):
        self._data = data
        self.stream = None

    @property
    def overrides(self):
        return ()

    def manifests(self):
        self.stream = CountingStream(self._data)
        yield ManifestStream(lambda: self.stream, "counting:core.toml")


class OfferSource:
    """A custom source that offers an eager exact-byte snapshot."""

    def __init__(self, data):
        self._data = data

    @property
    def overrides(self):
        return ()

    def manifests(self):
        yield ManifestOffer(self._data, "offered:core.toml")


def test_empty_source_list_builds_an_empty_catalog():
    catalog = Catalog.load([])
    assert catalog.records == {}
    assert catalog.aliases == {}
    assert catalog.overrides == {}
    assert catalog.sources == ()
    assert catalog.configured_aliases == ()
    assert catalog.settings == CatalogSettings()
    assert catalog.settings.fetch_mode is FetchMode.OFFLINE


def test_load_indexes_records_and_source_identities(tmp_path):
    path = write(tmp_path, "core.toml", resource() + schema())
    catalog = Catalog.load([FileCatalogSource(path)])
    record = catalog.get(ROOT)
    assert tuple(map(str, catalog.records)) == (RESOURCE, ROOT)
    assert catalog.records[CatalogId.parse(ROOT)] is record
    assert record.id == CatalogId.parse(ROOT)
    assert record.provenance.source_id == str(path)
    assert catalog.sources == (str(path),)
    assert catalog.aliases == catalog.overrides == {}
    assert catalog.configured_aliases == ()
    assert type(catalog.records) is MappingProxyType
    assert type(catalog.aliases) is MappingProxyType
    assert type(catalog.overrides) is MappingProxyType
    assert not hasattr(catalog, "__dict__")


def test_a_manifestless_source_is_absent_from_catalog_sources(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    catalog = Catalog.load([FileCatalogSource(empty)])
    assert catalog.sources == ()
    assert catalog.records == {}


def test_catalog_records_and_settings_are_immutable(tmp_path):
    path = write(tmp_path, "core.toml", resource() + schema())
    catalog = Catalog.load([FileCatalogSource(path)])
    with pytest.raises(FrozenInstanceError):
        catalog.settings = CatalogSettings()
    with pytest.raises(TypeError):
        catalog.records[CatalogId.parse(ROOT)] = None
    with pytest.raises(TypeError):
        catalog.aliases[ALIAS] = ROOT


def test_direct_catalog_construction_is_forbidden():
    with pytest.raises(TypeError, match=r"Catalog\.load\(\) or Catalog\.discover\(\)"):
        Catalog()


def test_load_rejects_malformed_sources():
    catalog = Catalog.load([])
    for sources in (FileCatalogSource("a.toml"), 42, None):
        with pytest.raises(TypeError, match="sources"):
            Catalog.load(sources)
    with pytest.raises(TypeError, match=r"sources\[1\]"):
        Catalog.load([FileCatalogSource("a.toml"), "b.toml"])
    assert catalog.sources == ()


def test_duplicate_definitions_require_a_named_override(tmp_path):
    first = write(tmp_path, "first.toml", resource() + schema(description="first"))
    second = write(tmp_path, "second.toml", schema(description="second"))
    with pytest.raises(CatalogConflict) as caught:
        Catalog.load([FileCatalogSource(first), FileCatalogSource(second)])
    message = str(caught.value)
    identities = sorted((str(first), str(second)))
    assert ROOT in message
    for identity in identities:
        assert message.count(identity) == 1
    assert message.index(identities[0]) < message.index(identities[1])


def test_duplicate_message_is_independent_of_source_order(tmp_path):
    first = write(tmp_path, "first.toml", resource() + schema(description="first"))
    second = write(tmp_path, "second.toml", schema(description="second"))
    messages = []
    for order in permutations((0, 1)):
        sources = [FileCatalogSource(first), FileCatalogSource(second)]
        with pytest.raises(CatalogConflict) as caught:
            Catalog.load([sources[index] for index in order])
        messages.append(str(caught.value))
    assert messages[0] == messages[1]


@pytest.mark.parametrize("order", list(permutations((0, 1))))
def test_override_wins_under_every_source_order(tmp_path, order):
    installed = write(tmp_path, "installed.toml", resource() + schema(description="installed"))
    local = write(tmp_path, "local.toml", schema(description="local"))
    sources = [
        FileCatalogSource(installed),
        FileCatalogSource(local, overrides=[ROOT]),
    ]
    catalog = Catalog.load([sources[index] for index in order])
    record = catalog.get(ROOT)
    assert record.description == "local"
    assert record.provenance.source_id == str(local)
    assert catalog.overrides == {ROOT: str(local)}


def test_two_sources_cannot_override_one_id(tmp_path):
    first = write(tmp_path, "first.toml", resource() + schema(description="first"))
    second = write(tmp_path, "second.toml", schema(description="second"))
    with pytest.raises(CatalogConflict) as caught:
        Catalog.load(
            [
                FileCatalogSource(first, overrides=[ROOT]),
                FileCatalogSource(second, overrides=[ROOT]),
            ]
        )
    message = str(caught.value)
    assert ROOT in message
    for path in (first, second):
        assert message.count(str(path)) == 1


def test_an_installed_source_cannot_override():
    data = (HEADER + resource() + schema()).encode("utf-8")
    module = factory_module("fake_override_factory", lambda: StreamSource(data, overrides=[ROOT]))
    try:
        with pytest.raises(CatalogConflict) as caught:
            Catalog.discover(entry_points=lambda: [entry_point("fake_override_factory:make")])
    finally:
        del sys.modules[module.__name__]
    message = str(caught.value)
    assert ROOT in message and "installed" in message
    assert "installed:demo-dist:official:demo/manifest" in message


def test_an_installed_package_rejects_absolute_resource_paths_before_any_host_read(
    tmp_path, monkeypatch
):
    outside = tmp_path / "outside.xml"
    outside.write_bytes(b"host file")
    body = (
        f'[resources.base]\nrevision = "1"\npath = "{outside}"\n'
        f'sha256 = "{DIGEST}"\nmedia_type = "text/plain"\n'
    )
    install_package(tmp_path, "fake_absolute_package", body)
    monkeypatch.syspath_prepend(str(tmp_path))
    opened = []
    real_open = Path.open

    def spy(self, *args, **kwargs):
        opened.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    try:
        with pytest.raises(CatalogDefinitionError, match="package-relative") as caught:
            Catalog.discover(
                entry_points=lambda: [
                    entry_point("fake_absolute_package", dist=("demo-dist", "3.0"))
                ]
            )
    finally:
        sys.modules.pop("fake_absolute_package", None)
    assert caught.value.pointer == "/resources/base/path"
    assert caught.value.path == ("path",)
    assert opened and outside not in opened


def test_an_override_must_define_its_id(tmp_path):
    owner = write(tmp_path, "owner.toml", resource() + schema())
    declarer = write(tmp_path, "declarer.toml", schema(name="other"))
    with pytest.raises(CatalogConflict) as caught:
        Catalog.load(
            [
                FileCatalogSource(owner),
                FileCatalogSource(declarer, overrides=[ROOT]),
            ]
        )
    message = str(caught.value)
    assert ROOT in message and str(declarer) in message


def test_an_override_without_a_competing_definition_still_stands(tmp_path):
    path = write(tmp_path, "only.toml", resource() + schema())
    catalog = Catalog.load([FileCatalogSource(path, overrides=[ROOT])])
    assert catalog.overrides == {ROOT: str(path)}
    assert catalog.get(ROOT).provenance.source_id == str(path)


def test_an_override_must_be_unambiguous_within_its_source(tmp_path):
    directory = tmp_path / "both"
    directory.mkdir()
    first = write(directory, "a.toml", resource() + schema(description="a"))
    second = write(directory, "b.toml", schema(description="b"))
    with pytest.raises(CatalogConflict) as caught:
        Catalog.load([FileCatalogSource(directory, overrides=[ROOT])])
    message = str(caught.value)
    assert ROOT in message
    assert str(first) in message and str(second) in message


def test_an_override_from_a_manifestless_source_names_the_source(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(CatalogConflict) as caught:
        Catalog.load([FileCatalogSource(empty, overrides=[ROOT])])
    message = str(caught.value)
    assert ROOT in message and "FileCatalogSource at position 0" in message


def test_manifestless_installed_overrides_use_entry_point_labels():
    class EmptySource:
        def __init__(self, identity):
            self.overrides = (identity,)

        def manifests(self):
            return ()

    members = [EmptySource(ROOT), EmptySource(OTHER)]
    alpha = factory_module("fake_empty_alpha", lambda: members)
    beta = factory_module("fake_empty_beta", lambda: EmptySource(ROOT))
    points = [
        entry_point("fake_empty_beta:make", dist=("beta", "1"), name="make"),
        entry_point("fake_empty_alpha:make", dist=("alpha", "1"), name="make"),
    ]
    messages = []
    try:
        for _ in range(2):
            with pytest.raises(CatalogConflict) as caught:
                Catalog.discover(entry_points=lambda: points)
            messages.append(caught.value.message)
            members.reverse()
    finally:
        del sys.modules[alpha.__name__]
        del sys.modules[beta.__name__]
    assert (
        messages
        == [
            "installed sources must not declare overrides: "
            f"{OTHER} from installed:alpha:make; {ROOT} from installed:alpha:make; "
            f"{ROOT} from installed:beta:make"
        ]
        * 2
    )


def test_two_installed_override_violations_are_aggregated_in_a_stable_order(tmp_path):
    data = (HEADER + resource() + schema()).encode("utf-8")

    def sources(distribution):
        return StreamSource(data, overrides=[ROOT])

    alpha = factory_module("fake_bad_alpha", lambda: sources("alpha"))
    beta = factory_module("fake_bad_beta", lambda: sources("beta"))
    points = [
        entry_point("fake_bad_alpha:make", dist=("alpha", "1"), name="make"),
        entry_point("fake_bad_beta:make", dist=("beta", "1"), name="make"),
    ]
    messages = []
    try:
        for order in permutations((0, 1)):
            with pytest.raises(CatalogConflict) as caught:
                Catalog.discover(
                    entry_points=lambda order=order: [points[index] for index in order]
                )
            messages.append(str(caught.value))
    finally:
        del sys.modules[alpha.__name__]
        del sys.modules[beta.__name__]
    assert messages[0] == messages[1]
    assert "installed:alpha:make:demo/manifest" in messages[0]
    assert "installed:beta:make:demo/manifest" in messages[0]
    assert messages[0].index("installed:alpha") < messages[0].index("installed:beta")


def test_a_record_conflict_names_only_the_manifests_holding_the_record(tmp_path):
    directory = tmp_path / "many"
    directory.mkdir()
    owner = write(directory, "a.toml", resource() + schema(description="a"))
    unrelated = write(directory, "b.toml", schema(name="other"))
    second = write(tmp_path, "second.toml", schema(description="second"))
    with pytest.raises(CatalogConflict) as caught:
        Catalog.load([FileCatalogSource(directory), FileCatalogSource(second)])
    message = str(caught.value)
    assert str(owner) in message and str(second) in message
    assert str(unrelated) not in message


# -- discovery ---------------------------------------------------------------


def test_discover_rejects_duplicate_installed_manifest_paths(tmp_path, monkeypatch):
    first = "fake_collision_first"
    second = "fake_collision_second"
    install_package(tmp_path, first, resource("first"))
    install_package(tmp_path, second, resource("second"))
    monkeypatch.syspath_prepend(str(tmp_path))
    module = factory_module(
        "fake_collision_factory",
        lambda: [PackageCatalogSource(first), PackageCatalogSource(second)],
    )
    try:
        with pytest.raises(CatalogConflict) as caught:
            Catalog.discover(entry_points=lambda: [entry_point("fake_collision_factory:make")])
    finally:
        del sys.modules[module.__name__]
        sys.modules.pop(first, None)
        sys.modules.pop(second, None)
    message = caught.value.message
    for detail in ("official", "demo-dist", "core.toml", first, second):
        assert detail in message


def test_load_never_enumerates_entry_points(tmp_path, monkeypatch):
    path = write(tmp_path, "core.toml", resource() + schema())

    def enumerator():
        raise AssertionError("Catalog.load enumerated entry points")

    monkeypatch.setattr(importlib.metadata, "entry_points", enumerator)
    assert Catalog.load([FileCatalogSource(path)]).get(ROOT)


def test_discover_reads_explicit_sources_then_installed_sources(tmp_path, monkeypatch):
    explicit = write(tmp_path, "explicit.toml", resource() + schema(name="explicit"))
    install_package(tmp_path, "fake_discover_package", schema(name="installed"))
    monkeypatch.syspath_prepend(str(tmp_path))
    module = factory_module(
        "fake_discover_factory", lambda: PackageCatalogSource("fake_discover_package")
    )
    try:
        catalog = Catalog.discover(
            [FileCatalogSource(explicit)],
            entry_points=lambda: [entry_point("fake_discover_factory:make")],
        )
    finally:
        del sys.modules[module.__name__]
        sys.modules.pop("fake_discover_package", None)
    assert catalog.sources == (
        str(explicit),
        "installed:demo-dist:official:demo/manifest",
    )
    assert catalog.get("catalog:demo/schema/explicit@1")
    assert catalog.get("catalog:demo/schema/installed@1")
    assert catalog.get(RESOURCE).provenance.source_id == str(explicit)


def test_discover_reads_a_module_entry_point_as_installed_package(tmp_path, monkeypatch):
    package = tmp_path / "fake_catalog_resources"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "core.toml").write_text(HEADER + resource() + schema(), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        catalog = Catalog.discover(
            entry_points=lambda: [entry_point("fake_catalog_resources", dist=("demo-dist", "3.0"))]
        )
    finally:
        sys.modules.pop("fake_catalog_resources", None)
    assert catalog.sources == ("installed:demo-dist:official:demo/manifest",)
    record = catalog.get(ROOT)
    assert record.provenance.package == PackageLocator("fake_catalog_resources")
    assert record.provenance.manifest_path == "core.toml"
    assert record.provenance.distribution == "demo-dist"
    assert record.provenance.distribution_version == "3.0"


def test_a_factory_discovered_package_keeps_its_identity_across_host_roots(tmp_path, monkeypatch):
    body = resource() + schema()
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    install_package(first_root, "hosted_catalog", body)
    install_package(second_root, "hosted_catalog", body)
    modules = []
    try:
        catalogs = []
        for root in (first_root, second_root):
            monkeypatch.syspath_prepend(str(root))
            module = factory_module(
                "hosted_factory", lambda: PackageCatalogSource("hosted_catalog")
            )
            modules.append(module.__name__)
            catalogs.append(
                Catalog.discover(entry_points=lambda: [entry_point("hosted_factory:make")])
            )
            del sys.modules[module.__name__]
            sys.modules.pop("hosted_catalog", None)
    finally:
        for name in modules:
            sys.modules.pop(name, None)
        sys.modules.pop("hosted_catalog", None)
    provenance = [catalog.get(ROOT).provenance for catalog in catalogs]
    assert provenance[0].source_id == provenance[1].source_id
    assert provenance[0].source_id == "installed:demo-dist:official:demo/manifest"
    for record in provenance:
        assert (record.distribution, record.entry_point) == ("demo-dist", "official")
        assert record.package == PackageLocator("hosted_catalog")
        assert record.manifest_path == "core.toml"
        assert record.base_directory is None
        for value in (record.source_id, record.package.anchor):
            assert str(tmp_path) not in value


def test_discover_without_installed_never_enumerates(tmp_path, monkeypatch):
    path = write(tmp_path, "core.toml", resource() + schema())

    def enumerator():
        raise AssertionError("discover(installed=False) enumerated entry points")

    monkeypatch.setattr(importlib.metadata, "entry_points", enumerator)
    catalog = Catalog.discover([FileCatalogSource(path)], installed=False)
    assert catalog.get(ROOT)


def test_discover_default_uses_the_metadata_enumerator(tmp_path, monkeypatch):
    install_package(tmp_path, "fake_default_package", resource() + schema())
    monkeypatch.syspath_prepend(str(tmp_path))
    module = factory_module(
        "fake_default_factory", lambda: PackageCatalogSource("fake_default_package")
    )
    points = [entry_point("fake_default_factory:make")]
    calls = []

    def enumerator(*args, **kwargs):
        calls.append(kwargs)
        return points

    monkeypatch.setattr(importlib.metadata, "entry_points", enumerator)
    try:
        catalog = Catalog.discover()
    finally:
        del sys.modules[module.__name__]
        sys.modules.pop("fake_default_package", None)
    assert calls == [{"group": "pyxsd.catalog"}]
    assert catalog.sources == ("installed:demo-dist:official:demo/manifest",)


def test_explicit_manifest_errors_take_precedence_over_broken_entry_points(tmp_path):
    malformed = tmp_path / "malformed.toml"
    malformed.write_text("catalog_version = = 1\n", encoding="utf-8")
    with pytest.raises(TomlParseError):
        Catalog.discover(
            [FileCatalogSource(malformed)],
            entry_points=lambda: [entry_point("no_such_module_for_catalog")],
        )


def test_installed_arguments_are_validated_before_any_io(tmp_path):
    missing = tmp_path / "missing.toml"
    with pytest.raises(TypeError, match="installed"):
        Catalog.discover([FileCatalogSource(missing)], installed=1)
    with pytest.raises(TypeError, match="entry_points"):
        Catalog.discover([FileCatalogSource(missing)], installed=False, entry_points=["no"])
    with pytest.raises(TypeError, match="entry_points"):
        Catalog.discover([FileCatalogSource(missing)], entry_points=["no"])


# -- logical manifest identity in installed sources -------------------------


def test_installed_source_identity_uses_manifest_id_not_physical_path(tmp_path, monkeypatch):
    package = tmp_path / "moved_alpha"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    first_manifest = package / "alpha" / "manifests" / "one.toml"
    first_manifest.parent.mkdir(parents=True)
    first_manifest.write_text(HEADER + resource() + schema(), encoding="utf-8")

    other = tmp_path / "moved_beta"
    other.mkdir()
    (other / "__init__.py").write_text("", encoding="utf-8")
    second_manifest = other / "beta" / "manifests" / "two.toml"
    second_manifest.parent.mkdir(parents=True)
    second_manifest.write_text(HEADER + resource() + schema(), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    catalogs = []
    modules = []
    try:
        for anchor in ("moved_alpha", "moved_beta"):
            module = factory_module(
                f"factory_{anchor}",
                lambda anchor=anchor: PackageCatalogSource(anchor, recursive=True),
            )
            modules.append(module.__name__)
            catalogs.append(
                Catalog.discover(
                    entry_points=lambda module=module: [entry_point(f"{module.__name__}:make")]
                )
            )
    finally:
        for name in modules:
            sys.modules.pop(name, None)
        for name in ("moved_alpha", "moved_beta"):
            sys.modules.pop(name, None)
        for name in (
            "moved_alpha.alpha",
            "moved_alpha.alpha.manifests",
            "moved_beta.beta",
            "moved_beta.beta.manifests",
        ):
            sys.modules.pop(name, None)
    first, second = (catalog.get(ROOT) for catalog in catalogs)
    assert first.provenance is not None and second.provenance is not None
    assert first.provenance.source_id == second.provenance.source_id
    assert first.provenance.source_id == "installed:demo-dist:official:demo/manifest"
    assert first.provenance.manifest_path == "alpha/manifests/one.toml"
    assert second.provenance.manifest_path == "beta/manifests/two.toml"
    assert first.provenance.package == PackageLocator("moved_alpha")
    assert second.provenance.package == PackageLocator("moved_beta")
    assert (
        catalogs[0].sources
        == catalogs[1].sources
        == ("installed:demo-dist:official:demo/manifest",)
    )


def test_direct_installed_package_source_uses_logical_identity(tmp_path, monkeypatch):
    package = tmp_path / "direct_installed_package"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "core.toml").write_text(HEADER + resource() + schema(), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    try:
        catalog = Catalog.load(
            [
                PackageCatalogSource(
                    "direct_installed_package",
                    distribution="demo-dist",
                    entry_point="official",
                )
            ]
        )
    finally:
        sys.modules.pop("direct_installed_package", None)
    provenance = catalog.get(ROOT).provenance
    assert provenance is not None
    assert provenance.source_id == "installed:demo-dist:official:demo/manifest"
    assert provenance.manifest_path == "core.toml"
    assert catalog.sources == ("installed:demo-dist:official:demo/manifest",)


def test_duplicate_logical_manifest_ids_in_one_factory_fail_in_any_order(tmp_path, monkeypatch):
    first = install_package(tmp_path, "dup_first", resource("first"), filename="first.toml")
    second = install_package(tmp_path, "dup_second", resource("second"), filename="second.toml")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    sources = [PackageCatalogSource("dup_first"), PackageCatalogSource("dup_second")]
    messages = []
    try:
        for order in permutations((0, 1)):
            module = factory_module(
                "fake_logical_duplicate_factory",
                lambda order=order: [sources[index] for index in order],
            )
            try:
                with pytest.raises(CatalogConflict) as caught:
                    Catalog.discover(
                        entry_points=lambda module=module: [entry_point(f"{module.__name__}:make")]
                    )
            finally:
                del sys.modules[module.__name__]
            messages.append(str(caught.value))
    finally:
        sys.modules.pop("dup_first", None)
        sys.modules.pop("dup_second", None)
    assert messages[0] == messages[1]
    message = messages[0]
    assert "demo/manifest" in message
    assert "installed:demo-dist:official:demo/manifest" in message
    assert "dup_first:first.toml" in message and "dup_second:second.toml" in message
    assert message.index("dup_first") < message.index("dup_second")
    assert first is not None and second is not None


def test_recursive_package_rejects_duplicate_logical_manifest_ids(tmp_path, monkeypatch):
    package = tmp_path / "recursive_duplicate_package"
    manifests = package / "foo" / "manifests"
    manifests.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (manifests / "a.toml").write_text(HEADER + resource("first"), encoding="utf-8")
    (manifests / "b.toml").write_text(HEADER + resource("second"), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    module = factory_module(
        "fake_recursive_duplicate_factory",
        lambda: PackageCatalogSource("recursive_duplicate_package", recursive=True),
    )
    try:
        with pytest.raises(CatalogConflict) as caught:
            Catalog.discover(entry_points=lambda: [entry_point(f"{module.__name__}:make")])
    finally:
        del sys.modules[module.__name__]
        for name in (
            "recursive_duplicate_package",
            "recursive_duplicate_package.foo",
            "recursive_duplicate_package.foo.manifests",
        ):
            sys.modules.pop(name, None)
    message = str(caught.value)
    assert "demo/manifest" in message
    assert "foo/manifests/a.toml" in message and "foo/manifests/b.toml" in message


def test_recursive_package_resource_path_resolves_from_physical_package_root(tmp_path, monkeypatch):
    anchor = "recursive_resource_package"
    package = tmp_path / anchor
    manifests = package / "foo" / "manifests"
    assets = package / "foo" / "assets"
    manifests.mkdir(parents=True)
    assets.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    content = b"package asset bytes\n"
    (assets / "data.txt").write_bytes(content)
    manifest = (
        'catalog_version = 1\nmanifest_id = "foo/schema"\n'
        'namespace = "demo"\nmanifest_revision = "1"\n'
        '[resources.base]\nrevision = "1"\npath = "foo/assets/data.txt"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\nmedia_type = "text/plain"\n'
    )
    (manifests / "schema.toml").write_text(manifest, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    try:
        catalog = Catalog.load([PackageCatalogSource(anchor, recursive=True)])
    finally:
        for name in (anchor, f"{anchor}.foo", f"{anchor}.foo.manifests", f"{anchor}.foo.assets"):
            sys.modules.pop(name, None)
    record = catalog.resolve(RESOURCE)
    assert record.provenance is not None
    assert record.provenance.source_id == f"package:{anchor}:foo/manifests/schema.toml"
    assert record.provenance.manifest_id == "foo/schema"
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    view = store.read_local(record, provenance=record.provenance)
    assert view.read_bytes() == content
    assert view.source == f"package:{anchor}:foo/assets/data.txt"


# -- settings, extensions, and limits ----------------------------------------


def test_settings_extensions_and_limits_are_validated_before_reading(tmp_path):
    missing = tmp_path / "missing.toml"
    with pytest.raises(TypeError, match="settings"):
        Catalog.load([FileCatalogSource(missing)], settings=object())
    with pytest.raises(TypeError, match="supported_extensions"):
        Catalog.load([FileCatalogSource(missing)], supported_extensions="vendor.required")
    with pytest.raises(TypeError, match="limits"):
        Catalog.load([FileCatalogSource(missing)], limits=object())


def test_supported_extensions_reach_the_manifest_reader(tmp_path):
    path = write(
        tmp_path,
        "core.toml",
        resource() + schema(),
        extra='required_extensions = ["vendor.required"]\n',
    )
    with pytest.raises(CatalogCompatibilityError, match=r"vendor\.required"):
        Catalog.load([FileCatalogSource(path)])
    catalog = Catalog.load([FileCatalogSource(path)], supported_extensions=("vendor.required",))
    assert catalog.get(ROOT)


def test_limits_reach_the_manifest_reader(tmp_path):
    path = write(tmp_path, "core.toml", resource() + schema())
    with pytest.raises(TomlLimitError):
        Catalog.load([FileCatalogSource(path)], limits=TomlLimits(max_bytes=8))


def test_an_oversized_file_manifest_matches_the_bytes_message(tmp_path):
    payload = b"#" * 65
    path = tmp_path / "large.toml"
    path.write_bytes(payload)
    with pytest.raises(TomlLimitError) as loaded:
        Catalog.load([FileCatalogSource(path)], limits=TomlLimits(max_bytes=64))
    with pytest.raises(TomlLimitError) as direct:
        ManifestReader.read(payload, source_id=str(path), limits=TomlLimits(max_bytes=64))
    assert str(loaded.value) == str(direct.value)


def test_an_oversized_package_manifest_matches_the_bytes_message(tmp_path, monkeypatch):
    payload = b"#" * 65
    package = tmp_path / "fake_large_catalog"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "core.toml").write_bytes(payload)
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        with pytest.raises(TomlLimitError) as discovered:
            Catalog.discover(
                entry_points=lambda: [entry_point("fake_large_catalog")],
                limits=TomlLimits(max_bytes=64),
            )
    finally:
        sys.modules.pop("fake_large_catalog", None)
    with pytest.raises(TomlLimitError) as direct:
        ManifestReader.read(
            payload,
            source_id="package:fake_large_catalog:core.toml",
            limits=TomlLimits(max_bytes=64),
        )
    assert str(discovered.value) == str(direct.value)


def test_a_builtin_file_source_never_reads_a_whole_file_eagerly(tmp_path, monkeypatch):
    path = write(tmp_path, "core.toml", resource() + schema())

    def read_bytes(self):
        raise AssertionError("Catalog.load read a manifest file eagerly")

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert Catalog.load([FileCatalogSource(path)]).get(ROOT)


def test_catalog_load_reads_at_most_one_byte_past_the_limit():
    payload = b"#" * 200
    source = CountingSource(payload)
    with pytest.raises(TomlLimitError):
        Catalog.load([source], limits=TomlLimits(max_bytes=32))
    assert source.stream.total == 33
    assert source.stream.requests == [33]
    assert source.stream.closed


def test_catalog_load_reads_exactly_the_accepted_bytes():
    payload = (HEADER + resource() + schema()).encode("utf-8")
    source = CountingSource(payload)
    catalog = Catalog.load([source])
    assert catalog.get(ROOT)
    assert source.stream.total == len(payload)


def test_catalog_load_accepts_an_eager_byte_snapshot():
    payload = (HEADER + resource() + schema()).encode("utf-8")
    catalog = Catalog.load([OfferSource(payload)])
    record = catalog.get(ROOT)
    assert record.provenance.source_id == "offered:core.toml"
    assert record.provenance.sha256 == sha256(payload).hexdigest()


def test_explicit_settings_are_kept(tmp_path):
    path = write(tmp_path, "core.toml", resource() + schema())
    settings = CatalogSettings(fetch_mode=FetchMode.ON_DEMAND)
    catalog = Catalog.load([FileCatalogSource(path)], settings=settings)
    assert catalog.settings is settings


# -- record reference targets ------------------------------------------------


def reference_manifest():
    formats = "".join(
        f'[formats.{name}]\nrevision = "1"\nrepresentation = "binary"\n'
        for name in ("f_in", "f_out", "g_in", "g_out", "other")
    )
    return (
        resource("main")
        + resource("bag")
        + schema(resource_ref="resource/main@1")
        + 'suggested_for = ["format/doc@1"]\n'
        + (
            '[formats.doc]\nrevision = "1"\nrepresentation = "xdm-document"\n'
            'importer = "transform/import@1"\nexporter = "transform/export@1"\n'
            'suggested_schemas = ["schema/root@1"]\nresource_bag = ["resource/bag@1"]\n'
        )
        + formats
        + ('[profiles.main]\nrevision = "1"\nsource_format = "format/other@1"\nactions = []\n')
        + (
            '[transforms.import]\nrevision = "1"\ninput = "format/f_in@1"\n'
            'output = "format/f_out@1"\nprovider = "provider/renderer@1"\n'
            'capability = "render"\n'
        )
        + (
            '[transforms.export]\nrevision = "1"\ninput = "format/g_in@1"\n'
            'output = "format/g_out@1"\nprovider = "provider/renderer@1"\n'
            'capability = "render"\n'
        )
        + (
            '[providers.renderer]\nrevision = "1"\nkind = "python"\n'
            'distribution = "demo"\nentry_point = "demo:renderer"\n'
            'capabilities = ["render"]\n'
        )
    )


def test_every_typed_reference_field_resolves_in_a_complete_index(tmp_path):
    path = write(tmp_path, "core.toml", reference_manifest())
    catalog = Catalog.load([FileCatalogSource(path)])
    for identity in (
        "catalog:demo/resource/main@1",
        "catalog:demo/resource/bag@1",
        "catalog:demo/schema/root@1",
        "catalog:demo/format/doc@1",
        "catalog:demo/profile/main@1",
        "catalog:demo/transform/import@1",
        "catalog:demo/transform/export@1",
        "catalog:demo/provider/renderer@1",
    ):
        assert catalog.get(identity)


@pytest.mark.parametrize(
    ("referrer", "field_name", "index", "written"),
    [
        (ROOT, "resource", None, "resource/main@1"),
        (ROOT, "suggested_for", 0, "format/doc@1"),
        ("catalog:demo/format/doc@1", "importer", None, "transform/import@1"),
        ("catalog:demo/format/doc@1", "exporter", None, "transform/export@1"),
        ("catalog:demo/format/doc@1", "suggested_schemas", 0, "schema/root@1"),
        ("catalog:demo/format/doc@1", "resource_bag", 0, "resource/bag@1"),
        ("catalog:demo/profile/main@1", "source_format", None, "format/other@1"),
        ("catalog:demo/transform/import@1", "input", None, "format/f_in@1"),
        ("catalog:demo/transform/import@1", "output", None, "format/f_out@1"),
        ("catalog:demo/transform/import@1", "provider", None, "provider/renderer@1"),
    ],
)
def test_each_typed_reference_field_names_a_selected_record(
    tmp_path, referrer, field_name, index, written
):
    path = write(tmp_path, "core.toml", reference_manifest())
    catalog = Catalog.load([FileCatalogSource(path)])
    value = getattr(catalog.get(referrer), field_name)
    reference = value if index is None else value[index]
    assert str(reference.to_id()) == f"catalog:demo/{written}"


@pytest.mark.parametrize(
    ("written", "missing", "referrer", "label", "path"),
    [
        ("resource/main@1", "resource/missing@1", ROOT, "resource", ("resource",)),
        (
            "format/doc@1",
            "format/missing@1",
            ROOT,
            "suggested_for[0]",
            ("suggested_for", 0),
        ),
        (
            "transform/import@1",
            "transform/missing@1",
            "catalog:demo/format/doc@1",
            "importer",
            ("importer",),
        ),
        (
            "transform/export@1",
            "transform/missing@1",
            "catalog:demo/format/doc@1",
            "exporter",
            ("exporter",),
        ),
        (
            "schema/root@1",
            "schema/missing@1",
            "catalog:demo/format/doc@1",
            "suggested_schemas[0]",
            ("suggested_schemas", 0),
        ),
        (
            "resource/bag@1",
            "resource/missing@1",
            "catalog:demo/format/doc@1",
            "resource_bag[0]",
            ("resource_bag", 0),
        ),
        (
            "format/other@1",
            "format/missing@1",
            "catalog:demo/profile/main@1",
            "source_format",
            ("source_format",),
        ),
        (
            "format/f_in@1",
            "format/missing@1",
            "catalog:demo/transform/import@1",
            "input",
            ("input",),
        ),
        (
            "format/f_out@1",
            "format/missing@1",
            "catalog:demo/transform/import@1",
            "output",
            ("output",),
        ),
        (
            "provider/renderer@1",
            "provider/missing@1",
            "catalog:demo/transform/import@1",
            "provider",
            ("provider",),
        ),
    ],
)
def test_a_reference_naming_no_selected_record_fails_the_build(
    tmp_path, written, missing, referrer, label, path
):
    body = reference_manifest().replace(written, missing, 1)
    manifest = write(tmp_path, "core.toml", body)
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([FileCatalogSource(manifest)])
    error = caught.value
    assert error.path == path
    assert error.pointer is None
    message = str(error)
    assert referrer in message
    assert str(manifest) in message
    assert label in message
    assert repr(missing) in message
    assert f"catalog:demo/{missing}" in message


def test_a_versioned_reference_cannot_resolve_through_an_alias(tmp_path):
    body = aliased(
        "resource/main",
        "resource/other@1",
        resource("other") + schema(resource_ref="resource/main@1"),
    )
    path = write(tmp_path, "core.toml", body)
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([FileCatalogSource(path)])
    assert caught.value.path == ("resource",)
    assert "catalog:demo/resource/main@1" in str(caught.value)


@pytest.mark.parametrize("spelling", ["resource/main", "catalog:demo/resource/main"])
def test_an_unversioned_reference_resolves_through_a_manifest_alias(tmp_path, spelling):
    path = write(
        tmp_path,
        "core.toml",
        aliased("resource/main", "resource/main@1", resource("main"))
        + schema(resource_ref=spelling),
    )
    catalog = Catalog.load([FileCatalogSource(path)])
    record = catalog.get(ROOT)
    assert str(record.resource) == spelling
    assert record.resource.revision is None
    assert catalog.resolve("catalog:demo/resource/main").id == CatalogId.parse(
        "catalog:demo/resource/main@1"
    )


@pytest.mark.parametrize("spelling", ["resource/main", "catalog:demo/resource/main"])
def test_an_unversioned_reference_with_no_alias_fails_the_build(tmp_path, spelling):
    path = write(tmp_path, "core.toml", resource("main") + schema(resource_ref=spelling))
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([FileCatalogSource(path)])
    assert caught.value.path == ("resource",)
    assert repr(spelling) in str(caught.value)
    assert "catalog:demo/resource/main" in str(caught.value)


def test_a_record_reference_through_a_configured_alias_stays_lazy(tmp_path):
    path = write(tmp_path, "core.toml", schema(resource_ref="resource/main"))
    settings = CatalogSettings(
        aliases={"catalog:demo/resource/main": "catalog:demo/resource/missing@1"}
    )
    catalog = Catalog.load([FileCatalogSource(path)], settings=settings)
    assert catalog.get(ROOT)
    with pytest.raises(CatalogDefinitionError, match="catalog:demo/resource/missing@1"):
        catalog.resolve("catalog:demo/resource/main")


# -- lock evidence -----------------------------------------------------------


def test_index_mappings_are_read_only_and_shared_with_the_catalog():
    settings = CatalogSettings()
    result = _index((), settings)
    catalog = _new_catalog(result, (), settings)
    for name in ("records", "aliases", "overrides"):
        mapping = getattr(result, name)
        assert mapping is getattr(catalog, name)
        with pytest.raises(TypeError):
            mapping["new"] = ROOT
    with pytest.raises(TypeError):
        result.evidence.aliases[ALIAS] = ()


def test_lock_evidence_breaks_source_id_ties_by_digest(tmp_path):
    record = write(tmp_path, "records.toml", resource() + schema())
    declarations = [
        (HEADER + aliased("schema/root", "schema/root@1") + f"# {label}\n").encode()
        for label in ("first", "second")
    ]
    digests = sorted(sha256(data).hexdigest() for data in declarations)
    for offered in permutations(declarations):
        catalog = Catalog.load(
            [FileCatalogSource(record), *(OfferSource(data) for data in offered)]
        )
        evidence = catalog._lock_evidence
        assert [
            item.sha256 for item in evidence.manifests if item.source_id == "offered:core.toml"
        ] == digests
        assert [item.sha256 for item in evidence.aliases[ALIAS]] == digests


def test_private_lock_evidence_does_not_change_catalog_equality_or_repr(tmp_path):
    record = write(tmp_path, "records.toml", resource() + schema())
    catalogs = [
        Catalog.load(
            [
                FileCatalogSource(record),
                OfferSource((HEADER + aliased("schema/root", "schema/root@1") + comment).encode()),
            ]
        )
        for comment in ("# first\n", "# second\n")
    ]
    first, second = catalogs
    assert first._lock_evidence != second._lock_evidence
    assert first == second
    assert repr(first) == repr(second)
    assert "_lock_evidence=" not in repr(first)


def test_lock_evidence_retains_contributing_manifests_and_alias_declarers(tmp_path):
    first = write(
        tmp_path,
        "first.toml",
        aliased("schema/root", "schema/root@1", resource() + schema()),
    )
    second = write(tmp_path, "second.toml", aliased("schema/root", "catalog:demo/schema/root@1"))
    absent = write(tmp_path, "absent.toml")
    catalog = Catalog.load(
        [FileCatalogSource(first), FileCatalogSource(second), FileCatalogSource(absent)]
    )
    evidence = catalog._lock_evidence
    contributors = [provenance.source_id for provenance in evidence.manifests]
    assert contributors == sorted((str(first), str(second)))
    second_bytes = second.read_bytes()
    second_provenance = next(
        provenance for provenance in evidence.manifests if provenance.source_id == str(second)
    )
    assert second_provenance.sha256 == sha256(second_bytes).hexdigest()
    assert second_provenance.manifest_revision == "r1"
    assert [item.source_id for item in evidence.aliases[ALIAS]] == sorted((str(first), str(second)))
    assert str(absent) not in contributors


def test_a_configured_alias_leaves_no_manifest_declarers(tmp_path):
    first = write(
        tmp_path,
        "first.toml",
        aliased("schema/root", "schema/root@1", resource() + schema()),
    )
    settings = CatalogSettings(aliases={ALIAS: ROOT})
    catalog = Catalog.load([FileCatalogSource(first)], settings=settings)
    assert catalog.aliases == {ALIAS: ROOT}
    assert ALIAS not in catalog._lock_evidence.aliases
    assert [item.source_id for item in catalog._lock_evidence.manifests] == [str(first)]


# -- aliases -----------------------------------------------------------------


def test_manifest_alias_resolves_through_the_index(tmp_path):
    path = write(
        tmp_path, "core.toml", aliased("schema/root", "schema/root@1", resource() + schema())
    )
    catalog = Catalog.load([FileCatalogSource(path)])
    assert catalog.aliases == {ALIAS: ROOT}
    assert catalog.configured_aliases == ()
    record = catalog.get(ROOT)
    assert catalog.resolve(ALIAS) is record
    assert catalog.resolve(ROOT) is record
    assert catalog.resolve(CatalogId.parse(ROOT)) is record
    assert catalog.resolve(CatalogRef("demo", CatalogKind.SCHEMA, "root", "1")) is record
    assert catalog.resolve(CatalogRef("demo", CatalogKind.SCHEMA, "root", None)) is record
    assert catalog.resolve("catalog:demo/schema/root") is record


def test_get_refuses_unversioned_and_relative_references(tmp_path):
    path = write(
        tmp_path, "core.toml", aliased("schema/root", "schema/root@1", resource() + schema())
    )
    catalog = Catalog.load([FileCatalogSource(path)])
    with pytest.raises(CatalogIdentityError, match="revision"):
        catalog.get(CatalogRef("demo", CatalogKind.SCHEMA, "root", None))
    with pytest.raises(CatalogIdentityError, match="revision"):
        catalog.get("catalog:demo/schema/root")
    with pytest.raises(CatalogIdentityError, match="catalog"):
        catalog.get("schema/root@1")
    with pytest.raises(CatalogIdentityError):
        catalog.resolve("schema/root")
    with pytest.raises(CatalogIdentityError, match="absolute"):
        catalog.resolve(CatalogRef.parse("schema/root", default_namespace="demo"))


def test_get_looks_up_a_relative_versioned_reference_by_identity(tmp_path):
    path = write(
        tmp_path, "core.toml", aliased("schema/root", "schema/root@1", resource() + schema())
    )
    catalog = Catalog.load([FileCatalogSource(path)])
    relative = CatalogRef.parse("schema/root@1", default_namespace="demo")
    assert relative.relative and relative.revision == "1"
    assert catalog.get(relative) is catalog.get(ROOT)
    missing = CatalogRef.parse("schema/missing@1", default_namespace="demo")
    assert missing.relative
    with pytest.raises(KeyError) as caught:
        catalog.get(missing)
    assert caught.value.args == ("catalog:demo/schema/missing@1",)


def test_lookup_misses_and_types(tmp_path):
    path = write(
        tmp_path, "core.toml", aliased("schema/root", "schema/root@1", resource() + schema())
    )
    catalog = Catalog.load([FileCatalogSource(path)])
    with pytest.raises(KeyError) as caught:
        catalog.get("catalog:demo/schema/missing@1")
    assert caught.value.args == ("catalog:demo/schema/missing@1",)
    with pytest.raises(KeyError) as caught:
        catalog.resolve("catalog:demo/schema/missing")
    assert caught.value.args == ("catalog:demo/schema/missing",)
    for method in (catalog.get, catalog.resolve):
        with pytest.raises(TypeError, match="ref"):
            method(1)


def test_equal_alias_targets_merge_across_sources(tmp_path):
    first = write(
        tmp_path, "first.toml", aliased("schema/root", "schema/root@1", resource() + schema())
    )
    second = write(tmp_path, "second.toml", aliased("schema/root", "catalog:demo/schema/root@1"))
    catalog = Catalog.load([FileCatalogSource(first), FileCatalogSource(second)])
    assert catalog.aliases == {ALIAS: ROOT}
    assert catalog.resolve(ALIAS) is catalog.get(ROOT)


def test_conflicting_alias_targets_fail_with_both_identities(tmp_path):
    first = write(
        tmp_path, "first.toml", aliased("schema/root", "schema/root@1", resource() + schema())
    )
    second = write(
        tmp_path,
        "second.toml",
        aliased("schema/root", "schema/other@1", schema(name="other")),
    )
    with pytest.raises(CatalogConflict) as caught:
        Catalog.load([FileCatalogSource(first), FileCatalogSource(second)])
    message = str(caught.value)
    identities = sorted((str(first), str(second)))
    assert ALIAS in message
    for identity in identities:
        assert message.count(identity) == 1
    assert message.index(identities[0]) < message.index(identities[1])


def test_alias_target_must_name_a_finished_record(tmp_path):
    path = write(tmp_path, "core.toml", aliased("schema/root", "schema/root@1"))
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([FileCatalogSource(path)])
    error = caught.value
    assert ALIAS in str(error) and ROOT in str(error) and str(path) in str(error)
    assert error.pointer == "/aliases/schema~1root"


def test_a_dangling_alias_pointer_uses_its_relative_key_as_written(tmp_path):
    first = write(tmp_path, "a-first.toml", aliased("schema/root", "schema/root@1"))
    second = write(tmp_path, "z-second.toml", aliased("schema/root", "schema/root@1"))
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([FileCatalogSource(second), FileCatalogSource(first)])
    assert caught.value.pointer == "/aliases/schema~1root"
    assert "catalog:demo/schema/root" in str(caught.value)


def test_configured_alias_replaces_a_manifest_conflict(tmp_path):
    first = write(
        tmp_path, "first.toml", aliased("schema/root", "schema/root@1", resource() + schema())
    )
    second = write(
        tmp_path,
        "second.toml",
        aliased("schema/root", "schema/other@1", schema(name="other")),
    )
    settings = CatalogSettings(aliases={ALIAS: OTHER})
    catalog = Catalog.load([FileCatalogSource(first), FileCatalogSource(second)], settings=settings)
    assert catalog.aliases == {ALIAS: OTHER}
    assert catalog.configured_aliases == (ALIAS,)
    assert catalog.resolve(ALIAS) is catalog.get(OTHER)


def test_configured_alias_replaces_an_agreeing_manifest_alias(tmp_path):
    first = write(
        tmp_path, "first.toml", aliased("schema/root", "schema/root@1", resource() + schema())
    )
    second = write(tmp_path, "second.toml", schema(revision="2"))
    settings = CatalogSettings(aliases={ALIAS: "catalog:demo/schema/root@2"})
    catalog = Catalog.load([FileCatalogSource(first), FileCatalogSource(second)], settings=settings)
    assert catalog.aliases == {ALIAS: "catalog:demo/schema/root@2"}
    assert catalog.resolve(ALIAS) is catalog.get("catalog:demo/schema/root@2")
    assert catalog.configured_aliases == (ALIAS,)


def test_configured_alias_missing_target_fails_only_when_resolved(tmp_path):
    path = write(tmp_path, "core.toml", resource() + schema())
    settings = CatalogSettings(aliases={ALIAS: "catalog:demo/schema/missing@1"})
    catalog = Catalog.load([FileCatalogSource(path)], settings=settings)
    assert catalog.get(ROOT)
    assert catalog.aliases == {ALIAS: "catalog:demo/schema/missing@1"}
    with pytest.raises(CatalogDefinitionError) as caught:
        catalog.resolve(ALIAS)
    message = str(caught.value)
    assert ALIAS in message
    assert "catalog:demo/schema/missing@1" in message
    assert "CatalogSettings.aliases" in message


# -- overrides over installed sources ----------------------------------------


def test_a_local_override_wins_over_an_installed_factory_record(tmp_path, monkeypatch):
    install_package(tmp_path, "fake_override_package", resource() + schema(description="installed"))
    monkeypatch.syspath_prepend(str(tmp_path))
    local = write(tmp_path, "local.toml", schema(description="local"))
    module = factory_module(
        "fake_override_package_factory",
        lambda: PackageCatalogSource("fake_override_package"),
    )
    try:
        catalog = Catalog.discover(
            [FileCatalogSource(local, overrides=[ROOT])],
            entry_points=lambda: [entry_point("fake_override_package_factory:make")],
        )
    finally:
        del sys.modules[module.__name__]
        sys.modules.pop("fake_override_package", None)
    assert catalog.overrides == {ROOT: str(local)}
    record = catalog.get(ROOT)
    assert record.description == "local"
    assert catalog.sources == (
        str(local),
        "installed:demo-dist:official:demo/manifest",
    )
    assert catalog.get(RESOURCE).provenance.entry_point == "official"


# -- reader provenance -------------------------------------------------------


def test_manifest_reader_records_installed_provenance():
    data = (HEADER + resource() + schema()).encode("utf-8")
    manifest = ManifestReader.read(
        data,
        source_id="installed:demo-dist:official:manifests/core.toml",
        package=PackageLocator("demo_pkg", "manifests"),
        distribution="demo-dist",
        distribution_version="1.0",
        entry_point="official",
        manifest_path="manifests/core.toml",
    )
    provenance = manifest.provenance
    assert provenance.base_directory is None
    assert provenance.package == PackageLocator("demo_pkg", "manifests")
    assert provenance.distribution == "demo-dist"
    assert provenance.distribution_version == "1.0"
    assert provenance.entry_point == "official"
    assert provenance.manifest_path == "manifests/core.toml"


def test_manifest_reader_rejects_two_location_anchors():
    data = (HEADER + schema()).encode("utf-8")
    with pytest.raises(CatalogDefinitionError, match="mutually exclusive"):
        ManifestReader.read(
            data,
            source_id="core.toml",
            base_directory=".",
            package=PackageLocator("demo_pkg"),
        )
