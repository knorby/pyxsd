"""D3-owned catalog settings: shape, spelling, and immutability."""

import hashlib
import json
from dataclasses import FrozenInstanceError
from types import MappingProxyType

import pytest

from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.catalog.settings import CatalogLayer, CatalogSettings, FetchMode, LayeredSettings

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


def test_layers_apply_in_order_and_report_only_changes():
    zeta = "catalog:demo/schema/zeta"
    extra = "catalog:demo/schema/extra"
    layered = CatalogSettings.layer(
        core=CatalogLayer(
            aliases={zeta: zeta + "@1", ALIAS: TARGET},
            mirrors={"z": "z1", "a": "a1"},
            provider_paths=("core",),
            cache_root="core",
        ),
        catalog=CatalogLayer(
            aliases={zeta: zeta + "@2", ALIAS: ALIAS + "@2", extra: extra + "@1"},
            mirrors={"z": "z2", "a": "a2", "extra": "initial"},
            provider_paths=("catalog",),
            cache_root="catalog",
            fetch_mode=FetchMode.ON_DEMAND,
        ),
        user=CatalogLayer(
            aliases={ALIAS: ALIAS + "@2"},
            mirrors={"a": "a2"},
            provider_paths=("user",),
            fetch_mode=FetchMode.ON_DEMAND,
        ),
        project=CatalogLayer(
            aliases={ALIAS: ALIAS + "@3"},
            mirrors={"a": "a3"},
            provider_paths=("user",),
            cache_root="project",
            fetch_mode=FetchMode.OFFLINE,
        ),
        explicit=CatalogLayer(
            aliases={zeta: zeta + "@2"},
            mirrors={"z": "z2"},
            provider_paths=(),
        ),
    )
    assert layered.settings == CatalogSettings(
        aliases={ALIAS: ALIAS + "@3", zeta: zeta + "@2", extra: extra + "@1"},
        mirrors={"a": "a3", "z": "z2", "extra": "initial"},
        cache_root="project",
    )
    assert list(layered.settings.aliases) == [extra, ALIAS, zeta]
    assert list(layered.settings.mirrors) == ["a", "extra", "z"]
    assert [layered.origin("aliases", key) for key in (ALIAS, zeta, extra)] == [
        "project",
        "explicit",
        "catalog",
    ]
    assert [layered.origin("mirrors", key) for key in ("a", "z", "extra")] == [
        "project",
        "explicit",
        "catalog",
    ]
    assert [layered.origin(field) for field in ("provider_paths", "cache_root", "fetch_mode")] == [
        "explicit",
        "project",
        "project",
    ]
    assert [
        (o.field, o.key, o.earlier_layer, o.earlier_value, o.later_layer, o.later_value)
        for o in layered.overrides
    ] == [
        ("aliases", ALIAS, "core", TARGET, "catalog", ALIAS + "@2"),
        ("aliases", zeta, "core", zeta + "@1", "catalog", zeta + "@2"),
        ("mirrors", "a", "core", "a1", "catalog", "a2"),
        ("mirrors", "z", "core", "z1", "catalog", "z2"),
        ("provider_paths", None, "core", ("core",), "catalog", ("catalog",)),
        ("cache_root", None, "core", "core", "catalog", "catalog"),
        ("fetch_mode", None, "core", FetchMode.OFFLINE, "catalog", FetchMode.ON_DEMAND),
        ("provider_paths", None, "catalog", ("catalog",), "user", ("user",)),
        ("aliases", ALIAS, "user", ALIAS + "@2", "project", ALIAS + "@3"),
        ("mirrors", "a", "user", "a2", "project", "a3"),
        ("cache_root", None, "catalog", "catalog", "project", "project"),
        ("fetch_mode", None, "user", FetchMode.ON_DEMAND, "project", FetchMode.OFFLINE),
        ("provider_paths", None, "project", ("user",), "explicit", ()),
    ]
    with pytest.raises(FrozenInstanceError):
        layered.overrides[0].later_layer = "user"
    with pytest.raises(FrozenInstanceError):
        layered.settings = CatalogSettings()
    assert not hasattr(layered, "__dict__")
    assert not hasattr(layered.overrides[0], "__dict__")


def test_layer_defaults_origins_and_missing_keys():
    layered = CatalogSettings.layer()
    assert layered.settings == CatalogSettings()
    assert layered.overrides == ()
    for field in ("provider_paths", "cache_root", "fetch_mode"):
        assert layered.origin(field) == "core"
    for field, key, missing in (
        ("aliases", ALIAS, ALIAS),
        ("mirrors", "x", "x"),
        ("aliases", None, None),
        ("unknown", None, "unknown"),
    ):
        with pytest.raises(KeyError) as caught:
            layered.origin(field, key)
        assert caught.value.args == (missing,)
    configured = CatalogSettings.layer(project=CatalogLayer(cache_root="cache"))
    assert configured.origin("cache_root") == "project"
    assert configured.overrides[0].earlier_value is None
    assert CatalogSettings.layer().origin("cache_root") == "core"
    with pytest.raises(TypeError, match=r"CatalogSettings\.layer"):
        LayeredSettings()


@pytest.mark.parametrize("parameter", ["core", "catalog", "user", "project", "explicit"])
def test_layer_rejects_non_layer_arguments(parameter):
    with pytest.raises(TypeError) as caught:
        CatalogSettings.layer(**{parameter: CatalogSettings()})
    assert str(caught.value) == f"{parameter} layer must be a CatalogLayer or None"


def test_layer_copies_and_freezes_values_with_settings_normalization():
    class Text(str):
        pass

    aliases = {Text(ALIAS): Text(TARGET)}
    mirrors = {Text("z"): Text("z1"), Text("a"): Text("a1")}
    layer = CatalogLayer(
        aliases=aliases, mirrors=mirrors, provider_paths=(Text("path"),), cache_root=Text("cache")
    )
    aliases.clear()
    mirrors.clear()
    assert layer.aliases == {ALIAS: TARGET}
    assert list(layer.mirrors.items()) == [("a", "a1"), ("z", "z1")]
    assert type(next(iter(layer.aliases))) is str
    assert type(layer.provider_paths[0]) is str
    assert type(layer.cache_root) is str
    with pytest.raises(TypeError):
        layer.mirrors["x"] = "y"
    with pytest.raises(FrozenInstanceError):
        layer.cache_root = "other"
    assert not hasattr(layer, "__dict__")
    empty = CatalogLayer()
    assert (
        empty.aliases,
        empty.mirrors,
        empty.provider_paths,
        empty.cache_root,
        empty.fetch_mode,
    ) == (
        None,
        None,
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("aliases", {ALIAS: "bad"}, CatalogDefinitionError),
        ("mirrors", {"a": ""}, CatalogDefinitionError),
        ("provider_paths", ("x", "x"), CatalogDefinitionError),
        ("cache_root", " ", CatalogDefinitionError),
        ("cache_root", 1, TypeError),
        ("fetch_mode", "offline", TypeError),
    ],
)
def test_layer_uses_the_settings_validation_rules(field, value, error):
    with pytest.raises(error) as settings_error:
        CatalogSettings(**{field: value})
    with pytest.raises(error) as layer_error:
        CatalogLayer(**{field: value})
    assert str(layer_error.value) == str(settings_error.value)
    if error is CatalogDefinitionError:
        assert layer_error.value.path == settings_error.value.path


def test_provider_cache_token_depends_only_on_ordered_provider_paths():
    paths = ("/vendors/\u00e9", "/other")
    layer = CatalogLayer(provider_paths=paths)
    settings = CatalogSettings.layer(core=layer, user=layer).settings
    changed = CatalogSettings.layer(core=layer, project=CatalogLayer(provider_paths=paths[::-1]))
    for value in (CatalogSettings(), settings, changed.settings):
        expected = json.dumps(list(value.provider_paths), ensure_ascii=True, separators=(",", ":"))
        assert value.provider_cache_token == hashlib.sha256(expected.encode("ascii")).hexdigest()
    assert settings.provider_cache_token != changed.settings.provider_cache_token
    assert (
        settings.provider_cache_token
        == CatalogSettings(
            aliases={ALIAS: TARGET},
            mirrors={"a": "b"},
            cache_root="cache",
            fetch_mode=FetchMode.ON_DEMAND,
            provider_paths=paths,
        ).provider_cache_token
    )
