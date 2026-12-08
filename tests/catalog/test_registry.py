"""Catalog indexes: explicit and installed sources, overrides, and aliases."""

import importlib.metadata
import sys
from dataclasses import FrozenInstanceError
from itertools import permutations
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
    ManifestReader,
    PackageLocator,
)
from pyxsd.schemaless.errors import TomlLimitError
from pyxsd.schemaless.toml_values import TomlLimits

ROOT = "catalog:demo/schema/root@1"
OTHER = "catalog:demo/schema/other@1"
ALIAS = "catalog:demo/schema/root"
HEADER = 'catalog_version = 1\nnamespace = "demo"\nmanifest_revision = "r1"\n'


def write(directory, name, body="", *, extra="", namespace="demo", revision="r1"):
    header = (
        f"catalog_version = 1\nnamespace = {namespace!r}\nmanifest_revision = {revision!r}\n{extra}"
    )
    path = directory / name
    path.write_text(header + body, encoding="utf-8")
    return path


def schema(name="root", revision="1", description=None):
    body = (
        f'[schemas.{name}]\nrevision = {revision!r}\nlanguage = "xsd"\nresource = "resource/base"\n'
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
    path = write(tmp_path, "core.toml", schema())
    catalog = Catalog.load([FileCatalogSource(path)])
    record = catalog.get(ROOT)
    assert tuple(map(str, catalog.records)) == (ROOT,)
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


def test_catalog_records_and_settings_are_immutable(tmp_path):
    path = write(tmp_path, "core.toml", schema())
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
    first = write(tmp_path, "first.toml", schema(description="first"))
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
    first = write(tmp_path, "first.toml", schema(description="first"))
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
    installed = write(tmp_path, "installed.toml", schema(description="installed"))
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
    first = write(tmp_path, "first.toml", schema(description="first"))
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


def test_an_installed_source_cannot_override(tmp_path):
    path = write(tmp_path, "installed.toml", schema())
    module = factory_module(
        "fake_override_factory", lambda: FileCatalogSource(path, overrides=[ROOT])
    )
    try:
        with pytest.raises(CatalogConflict) as caught:
            Catalog.discover(entry_points=lambda: [entry_point("fake_override_factory:make")])
    finally:
        del sys.modules[module.__name__]
    message = str(caught.value)
    assert ROOT in message and str(path) in message and "installed" in message


def test_an_override_must_define_its_id(tmp_path):
    owner = write(tmp_path, "owner.toml", schema())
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
    path = write(tmp_path, "only.toml", schema())
    catalog = Catalog.load([FileCatalogSource(path, overrides=[ROOT])])
    assert catalog.overrides == {ROOT: str(path)}
    assert catalog.get(ROOT).provenance.source_id == str(path)


def test_an_override_must_be_unambiguous_within_its_source(tmp_path):
    directory = tmp_path / "both"
    directory.mkdir()
    first = write(directory, "a.toml", schema(description="a"))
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
    assert ROOT in message and "FileCatalogSource" in message


# -- discovery ---------------------------------------------------------------


def test_load_never_enumerates_entry_points(tmp_path, monkeypatch):
    path = write(tmp_path, "core.toml", schema())

    def enumerator():
        raise AssertionError("Catalog.load enumerated entry points")

    monkeypatch.setattr(importlib.metadata, "entry_points", enumerator)
    assert Catalog.load([FileCatalogSource(path)]).get(ROOT)


def test_discover_reads_explicit_sources_then_installed_sources(tmp_path):
    explicit = write(tmp_path, "explicit.toml", schema(name="explicit"))
    installed = write(tmp_path, "installed.toml", schema(name="installed"))
    module = factory_module("fake_discover_factory", lambda: FileCatalogSource(installed))
    try:
        catalog = Catalog.discover(
            [FileCatalogSource(explicit)],
            entry_points=lambda: [entry_point("fake_discover_factory:make")],
        )
    finally:
        del sys.modules[module.__name__]
    assert catalog.sources == (str(explicit), str(installed))
    assert catalog.get("catalog:demo/schema/explicit@1")
    assert catalog.get("catalog:demo/schema/installed@1")


def test_discover_reads_a_module_entry_point_as_installed_package(tmp_path, monkeypatch):
    package = tmp_path / "fake_catalog_resources"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "core.toml").write_text(HEADER + schema(), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        catalog = Catalog.discover(
            entry_points=lambda: [entry_point("fake_catalog_resources", dist=("demo-dist", "3.0"))]
        )
    finally:
        sys.modules.pop("fake_catalog_resources", None)
    assert catalog.sources == ("installed:demo-dist:official:core.toml",)
    record = catalog.get(ROOT)
    assert record.provenance.package == PackageLocator("fake_catalog_resources")
    assert record.provenance.manifest_path == "core.toml"
    assert record.provenance.distribution == "demo-dist"
    assert record.provenance.distribution_version == "3.0"


def test_discover_without_installed_never_enumerates(tmp_path, monkeypatch):
    path = write(tmp_path, "core.toml", schema())

    def enumerator():
        raise AssertionError("discover(installed=False) enumerated entry points")

    monkeypatch.setattr(importlib.metadata, "entry_points", enumerator)
    catalog = Catalog.discover([FileCatalogSource(path)], installed=False)
    assert catalog.get(ROOT)


def test_discover_default_uses_the_metadata_enumerator(tmp_path, monkeypatch):
    path = write(tmp_path, "core.toml", schema())
    module = factory_module("fake_default_factory", lambda: FileCatalogSource(path))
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
    assert calls == [{"group": "pyxsd.catalog"}]
    assert catalog.sources == (str(path),)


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
        tmp_path, "core.toml", schema(), extra='required_extensions = ["vendor.required"]\n'
    )
    with pytest.raises(CatalogCompatibilityError, match=r"vendor\.required"):
        Catalog.load([FileCatalogSource(path)])
    catalog = Catalog.load([FileCatalogSource(path)], supported_extensions=("vendor.required",))
    assert catalog.get(ROOT)


def test_limits_reach_the_manifest_reader(tmp_path):
    path = write(tmp_path, "core.toml", schema())
    with pytest.raises(TomlLimitError):
        Catalog.load([FileCatalogSource(path)], limits=TomlLimits(max_bytes=8))


def test_explicit_settings_are_kept(tmp_path):
    path = write(tmp_path, "core.toml", schema())
    settings = CatalogSettings(fetch_mode=FetchMode.ON_DEMAND)
    catalog = Catalog.load([FileCatalogSource(path)], settings=settings)
    assert catalog.settings is settings


# -- aliases -----------------------------------------------------------------


def test_manifest_alias_resolves_through_the_index(tmp_path):
    path = write(tmp_path, "core.toml", aliased("schema/root", "schema/root@1", schema()))
    catalog = Catalog.load([FileCatalogSource(path)])
    assert catalog.aliases == {ALIAS: ROOT}
    assert catalog.configured_aliases == ()
    record = catalog.get(ROOT)
    assert catalog.resolve(ALIAS) is record
    assert catalog.resolve(ROOT) is record
    assert catalog.resolve(CatalogId.parse(ROOT)) is record
    assert catalog.resolve(CatalogRef("demo", CatalogKind.SCHEMA, "root", "1")) is record
    assert catalog.resolve(CatalogRef("demo", CatalogKind.SCHEMA, "root", None)) is record


def test_get_refuses_unversioned_and_relative_references(tmp_path):
    path = write(tmp_path, "core.toml", aliased("schema/root", "schema/root@1", schema()))
    catalog = Catalog.load([FileCatalogSource(path)])
    with pytest.raises(CatalogIdentityError, match="revision"):
        catalog.get(CatalogRef("demo", CatalogKind.SCHEMA, "root", None))
    with pytest.raises(CatalogIdentityError, match="catalog"):
        catalog.get("schema/root@1")
    with pytest.raises(CatalogIdentityError):
        catalog.resolve("schema/root")
    with pytest.raises(CatalogIdentityError, match="absolute"):
        catalog.resolve(CatalogRef.parse("schema/root", default_namespace="demo"))


def test_lookup_misses_and_types(tmp_path):
    path = write(tmp_path, "core.toml", aliased("schema/root", "schema/root@1", schema()))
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
    first = write(tmp_path, "first.toml", aliased("schema/root", "schema/root@1", schema()))
    second = write(tmp_path, "second.toml", aliased("schema/root", "catalog:demo/schema/root@1"))
    catalog = Catalog.load([FileCatalogSource(first), FileCatalogSource(second)])
    assert catalog.aliases == {ALIAS: ROOT}
    assert catalog.resolve(ALIAS) is catalog.get(ROOT)


def test_conflicting_alias_targets_fail_with_both_identities(tmp_path):
    first = write(tmp_path, "first.toml", aliased("schema/root", "schema/root@1", schema()))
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
    assert error.pointer == "/aliases/catalog:demo~1schema~1root"


def test_configured_alias_replaces_a_manifest_conflict(tmp_path):
    first = write(tmp_path, "first.toml", aliased("schema/root", "schema/root@1", schema()))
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
    first = write(tmp_path, "first.toml", aliased("schema/root", "schema/root@1", schema()))
    second = write(tmp_path, "second.toml", schema(revision="2"))
    settings = CatalogSettings(aliases={ALIAS: "catalog:demo/schema/root@2"})
    catalog = Catalog.load([FileCatalogSource(first), FileCatalogSource(second)], settings=settings)
    assert catalog.aliases == {ALIAS: "catalog:demo/schema/root@2"}
    assert catalog.resolve(ALIAS) is catalog.get("catalog:demo/schema/root@2")
    assert catalog.configured_aliases == (ALIAS,)


def test_configured_alias_missing_target_fails_only_when_resolved(tmp_path):
    path = write(tmp_path, "core.toml", schema())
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


# -- reader provenance -------------------------------------------------------


def test_manifest_reader_records_installed_provenance():
    data = (HEADER + schema()).encode("utf-8")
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
