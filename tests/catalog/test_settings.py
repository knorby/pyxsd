"""D3-owned catalog settings: shape, spelling, and immutability."""

from dataclasses import FrozenInstanceError
from types import MappingProxyType

import pytest

from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.catalog.settings import CatalogSettings, FetchMode

ALIAS = "catalog:demo/schema/root"
TARGET = "catalog:demo/schema/root@1"


def test_defaults_are_offline_and_empty():
    settings = CatalogSettings()
    assert settings.aliases == {}
    assert settings.mirrors == {}
    assert settings.provider_paths == ()
    assert settings.cache_root is None
    assert settings.fetch_mode is FetchMode.OFFLINE
    assert FetchMode.OFFLINE.value == "offline"
    assert FetchMode.ON_DEMAND.value == "on_demand"


def test_aliases_are_canonical_sorted_and_owned():
    caller = {
        "catalog:demo/schema/zeta": "catalog:demo/schema/zeta@2",
        ALIAS: TARGET,
    }
    settings = CatalogSettings(aliases=caller)
    assert settings.aliases == {
        ALIAS: TARGET,
        "catalog:demo/schema/zeta": "catalog:demo/schema/zeta@2",
    }
    assert list(settings.aliases) == sorted(settings.aliases)
    assert type(settings.aliases) is MappingProxyType
    caller[ALIAS] = "catalog:demo/schema/other@1"
    assert settings.aliases[ALIAS] == TARGET
    with pytest.raises(TypeError):
        settings.aliases[ALIAS] = TARGET


@pytest.mark.parametrize(
    "aliases",
    [
        {"schema/root": TARGET},
        {"catalog:demo/schema/root@1": TARGET},
        {ALIAS: "schema/root@1"},
        {ALIAS: "catalog:demo/schema/root"},
        {ALIAS: "catalog:demo/format/root@1"},
        {ALIAS: "catalog:other/schema/root@1"},
        {"catalog:other/schema/root": TARGET},
    ],
)
def test_invalid_alias_spellings_raise_definition_errors(aliases):
    with pytest.raises(CatalogDefinitionError) as caught:
        CatalogSettings(aliases=aliases)
    key = next(iter(aliases))
    assert caught.value.path == ("aliases", key)


@pytest.mark.parametrize(
    ("aliases", "token"),
    [
        ({ALIAS: "catalog:x/schema/n@bad rev"}, "invalid revision at position 22: 'bad rev'"),
        ({"catalog:x/schema/n@bad rev": TARGET}, "invalid revision at position 22: 'bad rev'"),
    ],
)
def test_malformed_alias_spelling_reports_its_true_token_and_position(aliases, token):
    with pytest.raises(CatalogDefinitionError, match=r"unversioned|versioned") as caught:
        CatalogSettings(aliases=aliases)
    assert token in str(caught.value)
    assert "bad rev@0" not in str(caught.value)
    assert caught.value.path == ("aliases", next(iter(aliases)))
    assert caught.value.__cause__.path == ()


@pytest.mark.parametrize(
    "aliases",
    [
        ["not", "a", "mapping"],
        {1: TARGET},
        {ALIAS: 1},
    ],
)
def test_alias_types_raise_type_errors(aliases):
    with pytest.raises(TypeError):
        CatalogSettings(aliases=aliases)


def test_mirrors_are_sorted_and_frozen():
    caller = {"https://b.invalid/root": "https://mirror.invalid/b", "https://a.invalid": "x"}
    settings = CatalogSettings(mirrors=caller)
    assert settings.mirrors == {
        "https://a.invalid": "x",
        "https://b.invalid/root": "https://mirror.invalid/b",
    }
    assert list(settings.mirrors) == sorted(settings.mirrors)
    assert type(settings.mirrors) is MappingProxyType
    caller["https://a.invalid"] = "changed"
    assert settings.mirrors["https://a.invalid"] == "x"
    with pytest.raises(TypeError):
        settings.mirrors["https://a.invalid"] = "changed"


@pytest.mark.parametrize("mirrors", [["x"], {1: "x"}, {"x": 1}])
def test_mirror_types_raise_type_errors(mirrors):
    with pytest.raises(TypeError):
        CatalogSettings(mirrors=mirrors)


@pytest.mark.parametrize(
    "mirrors",
    [{" ": "x"}, {"x": " "}],
)
def test_mirror_text_must_be_nonblank(mirrors):
    with pytest.raises(CatalogDefinitionError):
        CatalogSettings(mirrors=mirrors)


def test_provider_paths_are_kept_in_order():
    settings = CatalogSettings(provider_paths=("/opt/one", "/opt/two"))
    assert settings.provider_paths == ("/opt/one", "/opt/two")


@pytest.mark.parametrize("paths", [["/opt/one"], "/opt/one", b"/opt/one"])
def test_provider_paths_require_a_tuple(paths):
    with pytest.raises(TypeError):
        CatalogSettings(provider_paths=paths)


def test_provider_paths_members_must_be_nonblank_unique_strings():
    with pytest.raises(TypeError, match="provider_paths"):
        CatalogSettings(provider_paths=("/opt/one", 1))
    with pytest.raises(CatalogDefinitionError, match="provider_paths"):
        CatalogSettings(provider_paths=("/opt/one", " "))
    with pytest.raises(CatalogDefinitionError, match="provider_paths"):
        CatalogSettings(provider_paths=("/opt/one", "/opt/one"))


def test_cache_root_is_nonblank_or_none():
    assert CatalogSettings(cache_root="/var/cache").cache_root == "/var/cache"
    assert CatalogSettings(cache_root=None).cache_root is None
    with pytest.raises(TypeError, match="cache_root"):
        CatalogSettings(cache_root=1)
    with pytest.raises(CatalogDefinitionError, match="cache_root") as caught:
        CatalogSettings(cache_root=" ")
    assert caught.value.path == ("cache_root",)


def test_fetch_mode_requires_the_enum():
    assert CatalogSettings(fetch_mode=FetchMode.ON_DEMAND).fetch_mode is FetchMode.ON_DEMAND
    for value in ("offline", 1, None):
        with pytest.raises(TypeError, match="fetch_mode"):
            CatalogSettings(fetch_mode=value)


def test_settings_are_immutable():
    settings = CatalogSettings()
    with pytest.raises(FrozenInstanceError):
        settings.fetch_mode = FetchMode.ON_DEMAND
    with pytest.raises(FrozenInstanceError):
        settings.aliases = {}
    assert not hasattr(settings, "__dict__")
