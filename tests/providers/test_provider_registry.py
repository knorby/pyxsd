"""Discovery, registry configuration, identity, and per-provider caching."""

import importlib.metadata
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from hashlib import sha256
from threading import Barrier
from types import SimpleNamespace

import pytest
from tests.providers.provider_fakes import (
    PROFILE,
    Available,
    Calls,
    Point,
    catalog_for,
    entry_point,
    provider,
)

from pyxsd.catalog import Catalog, CatalogId, CatalogIdentityError, CatalogLock, CatalogSettings
from pyxsd.pipeline import Remediation
from pyxsd.providers import ProviderEntry, ProviderRegistry, ProviderRegistryError


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("a provider test attempted to start a process")

    for name in ("Popen", "run", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, deny)
    monkeypatch.setattr(os, "system", deny)


def test_discovery_and_probe_are_lazy(monkeypatch):
    record = provider("a", entry_point="a renderer")
    adapter = Available(
        details={
            "reason": "fake",
            "elapsed_seconds": "fake",
            "entry_point": "fake",
            "distribution": "fake",
            "engine": "kept",
        }
    )
    factory = Calls(adapter)
    first = Point(entry_point("a renderer", "package:make"), factory)
    second = Point(entry_point("z", "another:make"), Available)
    enumerate_points = Calls([second, first])
    registry = ProviderRegistry(catalog=catalog_for(record), entry_points=enumerate_points)
    times = iter((2.0, 2.125))
    monkeypatch.setattr("pyxsd.providers.registry.perf_counter", lambda: next(times))

    assert enumerate_points.arguments == []
    assert registry.discover() == (
        ProviderEntry("a renderer", "package:make", "demo-dist", "1.0"),
        ProviderEntry("z", "another:make", "demo-dist", "1.0"),
    )
    assert enumerate_points.arguments == [()]
    assert first.load.arguments == second.load.arguments == factory.arguments == []
    result = registry.probe(record.id)
    assert result.available and result.capabilities == frozenset({"render"})
    assert (result.observed_name, result.observed_version) == ("Demo Renderer", "observed-42.99")
    assert dict(result.details) == {
        "reason": "available",
        "elapsed_seconds": "0.125",
        "entry_point": "a renderer = package:make",
        "distribution": "demo-dist 1.0",
        "engine": "kept",
    }
    assert registry.probe(str(record.id)) is result
    assert first.load.arguments == factory.arguments == [()]
    assert len(adapter.contexts) == 1
    assert second.load.arguments == []
    assert enumerate_points.arguments == [()]


def test_real_entry_point_imports_module_only_on_probe(tmp_path, monkeypatch):
    package = tmp_path / "task8_demo_provider"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "engine.py").write_text(
        "from tests.providers.provider_fakes import Available\n"
        "def make():\n"
        "    return Available()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    module = "task8_demo_provider.engine"
    record = provider()
    point = entry_point(record.entry_point, f"{module}:make", dist=None)
    registry = ProviderRegistry(entry_points=lambda: (point,))
    try:
        assert registry.discover() == (ProviderEntry("render", f"{module}:make", None, None),)
        assert module not in sys.modules
        result = registry.probe(record)
        assert module in sys.modules
        assert result.available
        assert "distribution" not in result.details
    finally:
        sys.modules.pop(module, None)
        sys.modules.pop(package.name, None)


def test_default_discovery_requests_only_the_provider_group(monkeypatch):
    calls = []

    def enumerate_points(*args, **kwargs):
        calls.append((args, kwargs))
        return ()

    monkeypatch.setattr(importlib.metadata, "entry_points", enumerate_points)
    registry = ProviderRegistry()
    assert registry.discover() == registry.discover() == ()
    assert calls == [((), {"group": "pyxsd.providers"})]


def test_custom_enumerator_must_accept_no_arguments():
    with pytest.raises(TypeError, match="entry_points must be a zero-argument callable"):
        ProviderRegistry(entry_points=lambda required: ())
    assert ProviderRegistry(entry_points=dict).discover() == ()


def test_enumerator_failure_propagates_unchanged_once():
    error = RuntimeError("broken metadata")
    enumerate_points = Calls(error=error)
    registry = ProviderRegistry(entry_points=enumerate_points)
    for operation in (registry.discover, lambda: registry.probe(provider())):
        with pytest.raises(RuntimeError) as caught:
            operation()
        assert caught.value is error
    assert enumerate_points.arguments == [()]


@pytest.mark.parametrize(
    ("name", "value", "group"),
    [
        (" ", "target", "pyxsd.providers"),
        ("valid", "", "pyxsd.providers"),
        ("valid", "target", "pyxsd.catalog"),
    ],
)
def test_invalid_entry_point_metadata(name, value, group):
    # Python 3.15's EntryPoint constructor rejects blank targets before discovery.
    point = Point(SimpleNamespace(name=name, value=value, group=group, dist=None), Available)
    registry = ProviderRegistry(entry_points=lambda: (point,))
    with pytest.raises(ProviderRegistryError) as caught:
        registry.discover()
    assert (
        str(caught.value)
        == f"entry point {name!r} of group {group!r} is not a provider entry point"
    )
    assert type(caught.value.remediation) is Remediation
    assert point.load.arguments == []


def test_sorting_keeps_duplicates_and_optional_distribution_fields():
    points = [
        Point(entry_point("a", "b", dist=("x", "2"))),
        Point(entry_point("a", "b", dist=("x", "1"))),
        Point(entry_point("a", "b", dist=("x", None))),
        Point(entry_point("a", "b", dist=(None, "1"))),
        Point(entry_point("a", "b", dist=None)),
        Point(entry_point("a", "a", dist=("x", "3"))),
    ]
    registry = ProviderRegistry(entry_points=lambda: points)
    assert registry.discover() == (
        ProviderEntry("a", "a", "x", "3"),
        ProviderEntry("a", "b", None, None),
        ProviderEntry("a", "b", None, "1"),
        ProviderEntry("a", "b", "x", None),
        ProviderEntry("a", "b", "x", "1"),
        ProviderEntry("a", "b", "x", "2"),
    )


def test_duplicate_entry_points_need_a_factory_for_the_exact_id():
    record = provider()
    first = Point(entry_point("render", "one:make", dist=("one", "1")), Available)
    second = Point(entry_point("render", "two:make", dist=("two", "2")), Available)
    registry = ProviderRegistry(entry_points=lambda: [second, first])
    factory = Calls(Available())
    registry.register(provider("other", entry_point="render"), factory)
    assert len(registry.discover()) == 2
    with pytest.raises(ProviderRegistryError) as caught:
        registry.probe(record)
    message = str(caught.value)
    assert message.index("render = one:make") < message.index("render = two:make")
    assert "one 1" in message and "two 2" in message
    assert message.endswith(f"; register a local factory for {record.id} to choose one")
    assert caught.value.remediation.summary == message
    assert factory.arguments == []
    registry.register(record, factory)
    assert factory.arguments == []
    assert registry.probe(record).available
    assert factory.arguments == [()]
    assert first.load.arguments == second.load.arguments == []


def test_duplicate_diagnostics_accept_missing_distribution_version():
    points = [
        Point(entry_point("render", "one:make", dist=None), Available),
        Point(entry_point("render", "two:make", dist=("two", None)), Available),
    ]
    with pytest.raises(ProviderRegistryError) as caught:
        ProviderRegistry(entry_points=lambda: points).probe(provider())
    assert "render = one:make (<unknown distribution>)" in str(caught.value)
    assert "render = two:make (two)" in str(caught.value)


def test_registration_replaces_previous_factory_and_probe_without_discovery():
    enumerate_points = Calls(())
    registry = ProviderRegistry(entry_points=enumerate_points)
    record = provider()
    old = Calls(Available(details={"factory": "old"}))
    replacement = Calls(Available(details={"factory": "replacement"}))
    registry.register(record, old)
    assert registry.probe(record).details["factory"] == "old"
    registry.register(record, replacement)
    assert replacement.arguments == []
    assert registry.probe(record).details["factory"] == "replacement"
    assert old.arguments == replacement.arguments == [()]
    assert enumerate_points.arguments == []


def test_registration_rejects_noncallable_without_changing_registry():
    record = provider()
    point = Point(entry_point("render", "package:make"), Available)
    registry = ProviderRegistry(entry_points=lambda: [point])
    with pytest.raises(TypeError, match="record"):
        registry.register(record.id, 1)
    with pytest.raises(TypeError, match="factory"):
        registry.register(record, 1)
    assert registry.probe(record).details["entry_point"] == "render = package:make"


def test_cache_tokens_track_only_the_relevant_configuration(monkeypatch):
    monkeypatch.setattr("pyxsd.providers.registry.perf_counter", lambda: 0.0)
    first, second = provider(), provider("other")
    first_adapter, second_adapter = Available(), Available()
    first_key = str(first.id)
    paths = {first_key: {"render": "~/renderer", "aux": "tools/aux"}}
    environment = {first_key: {"MODE": "caf\u00e9", "EMPTY": ""}}
    settings = CatalogSettings(provider_paths=("~/.tools", "./bin"))
    catalog = catalog_for(first, second, settings=settings)

    def make_registry(**kwargs):
        registry = ProviderRegistry(catalog=catalog, probe_timeout=5, **kwargs)
        registry.register(first, lambda: first_adapter)
        registry.register(second, lambda: second_adapter)
        return registry

    registry = make_registry(paths=paths, environment=environment)
    equivalent = make_registry(paths=paths, environment=environment)
    paths[first_key]["render"] = "mutated"
    environment[first_key]["MODE"] = "mutated"
    original = registry.probe(first)
    other = registry.probe(second)
    assert registry.probe(first) is original
    assert registry.probe(second) is other
    assert len(first_adapter.contexts) == len(second_adapter.contexts) == 1
    initial = first_adapter.contexts[-1]
    other_initial = second_adapter.contexts[-1]
    payload = {
        "environment": {"MODE": "caf\u00e9", "EMPTY": ""},
        "paths": {"render": "~/renderer", "aux": "tools/aux"},
        "probe_timeout": 5.0,
        "provider_cache_token": settings.provider_cache_token,
        "provider_id": first_key,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    assert initial.token == sha256(encoded.encode("utf-8")).hexdigest()
    assert initial.paths == payload["paths"]
    assert initial.environment == payload["environment"]
    assert initial.search_paths == ("~/.tools", "./bin")
    assert initial.probe_timeout == registry.probe_timeout == 5
    assert equivalent.probe(first) == original
    assert first_adapter.contexts[-1].token == initial.token
    assert equivalent is not registry and equivalent != registry
    with pytest.raises(FrozenInstanceError):
        registry._probe_timeout = 8

    edited_paths = {"render": "./renderer"}
    registry.configure(first.id, paths=edited_paths)
    edited_paths["render"] = "mutated"
    assert registry.probe(first) is not original
    after_path = first_adapter.contexts[-1]
    assert after_path.token != initial.token
    assert dict(after_path.paths) == {"render": "./renderer"}
    assert after_path.environment == initial.environment
    assert registry.probe(second) is other
    registry.configure(first_key, environment={})
    registry.probe(first)
    after_environment = first_adapter.contexts[-1]
    assert after_environment.token != after_path.token
    assert after_environment.environment == {}
    assert after_environment.paths == after_path.paths
    assert registry.probe(second) is other
    registry.configure(first, paths={})
    registry.probe(first)
    assert first_adapter.contexts[-1].paths == {}
    assert len(second_adapter.contexts) == 1

    changed = make_registry(settings=CatalogSettings(provider_paths=("./different",)))
    changed.probe(first)
    changed.probe(second)
    assert first_adapter.contexts[-1].token != initial.token
    assert second_adapter.contexts[-1].token != other_initial.token
    assert second_adapter.contexts[-1].search_paths == ("./different",)


def test_invalidate_only_drops_the_named_provider():
    a, b = provider("a"), provider("b")
    a_adapter, b_adapter = Available(), Available()
    registry = ProviderRegistry()
    registry.register(a, lambda: a_adapter)
    registry.register(b, lambda: b_adapter)
    registry.invalidate(a)
    registry.invalidate(str(provider("unknown").id))
    one, two = registry.probe(a), registry.probe(b)
    registry.invalidate(a.id)
    assert registry.probe(a) is not one
    assert registry.probe(b) is two
    assert len(a_adapter.contexts) == 2
    assert len(b_adapter.contexts) == 1


def test_probe_threads_share_one_cached_result():
    record = provider()
    adapter = Available()
    registry = ProviderRegistry()
    registry.register(record, lambda: adapter)
    start = Barrier(4, timeout=10)

    def worker():
        try:
            start.wait()
            return registry.probe(record)
        except BaseException:
            start.abort()
            raise

    with ThreadPoolExecutor(max_workers=4) as threads:
        futures = [threads.submit(worker) for _ in range(4)]
        results = [future.result() for future in futures]
    assert all(result is results[0] for result in results)
    assert len(adapter.contexts) == 1


def test_observed_version_never_enters_catalog_lock():
    record = provider()
    catalog = catalog_for(record)
    registry = ProviderRegistry(catalog=catalog)
    registry.register(record, Available)
    before = CatalogLock.create(catalog, PROFILE).to_json()
    version = registry.probe(record.id).observed_version
    assert version == "observed-42.99"
    after = CatalogLock.create(catalog, PROFILE).to_json()
    assert after == before and version not in after


def test_probe_by_id_needs_a_catalog_but_a_record_does_not():
    record = provider()
    registry = ProviderRegistry()
    with pytest.raises(ProviderRegistryError) as caught:
        registry.probe(record.id)
    assert str(caught.value) == (
        f"provider {record.id} cannot be looked up: this registry has no catalog; "
        "pass the ProviderRecord instead"
    )
    assert type(caught.value.remediation) is Remediation
    registry.register(record, Available)
    assert registry.probe(record).available
    with pytest.raises(KeyError) as missing:
        ProviderRegistry(catalog=catalog_for()).probe(record.id)
    assert missing.value.args == (str(record.id),)


@pytest.mark.parametrize("method", ["probe", "configure", "invalidate"])
def test_provider_methods_reject_incorrect_argument_kinds(method):
    operation = getattr(ProviderRegistry(), method)
    with pytest.raises(TypeError, match="provider must be a ProviderRecord"):
        operation(1)
    with pytest.raises(CatalogIdentityError, match="prefix"):
        operation("provider/render@1")
    nonprovider = CatalogId.parse(PROFILE)
    for value in (nonprovider, str(nonprovider)):
        with pytest.raises(ProviderRegistryError) as caught:
            operation(value)
        assert str(caught.value) == f"{value!r} is not a provider ID"
        assert type(caught.value.remediation) is Remediation


def test_noncatalog_argument_errors_carry_no_remediation():
    registry = ProviderRegistry(catalog=catalog_for())
    with pytest.raises(TypeError) as wrong_type:
        registry.probe(1)
    with pytest.raises(CatalogIdentityError) as identity:
        registry.probe("provider/render@1")
    with pytest.raises(KeyError) as missing:
        registry.probe("catalog:demo/provider/absent@1")
    assert type(wrong_type.value) is TypeError
    assert type(identity.value) is CatalogIdentityError
    assert type(missing.value) is KeyError
    for caught in (wrong_type, identity, missing):
        assert not hasattr(caught.value, "remediation")


def test_sorting_normalizes_blank_and_non_string_distribution_fields():
    points = [
        Point(entry_point("a", "a", dist=(" ", "2"))),
        Point(entry_point("a", "a", dist=(None, 1))),
        Point(entry_point("a", "a", dist=("x", "1"))),
    ]
    registry = ProviderRegistry(entry_points=lambda: points)
    assert registry.discover() == (
        ProviderEntry("a", "a", None, None),
        ProviderEntry("a", "a", None, "2"),
        ProviderEntry("a", "a", "x", "1"),
    )


@pytest.mark.parametrize(
    ("kwargs", "error", "message"),
    [
        ({"catalog": 1, "settings": 1}, TypeError, "catalog"),
        ({"settings": 1, "entry_points": 1}, TypeError, "settings"),
        ({"entry_points": 1, "paths": 1}, TypeError, "entry_points"),
        ({"paths": 1, "environment": 1}, TypeError, "paths"),
        ({"environment": 1, "probe_timeout": False}, TypeError, "environment"),
        ({"probe_timeout": False}, TypeError, "probe_timeout"),
        ({"probe_timeout": "5"}, TypeError, "probe_timeout"),
        ({"probe_timeout": 0}, TypeError, "probe_timeout"),
        ({"probe_timeout": float("nan")}, TypeError, "probe_timeout"),
        ({"probe_timeout": float("inf")}, TypeError, "probe_timeout"),
        ({"paths": {1: {}}}, ProviderRegistryError, "1 is not a canonical provider ID"),
        (
            {"paths": {"render": {}}},
            ProviderRegistryError,
            "'render' is not a canonical provider ID",
        ),
        ({"environment": {PROFILE: {}}}, ProviderRegistryError, "is not a canonical provider ID"),
        ({"paths": {"catalog:demo/provider/render@1": 1}}, TypeError, "paths"),
        (
            {"environment": {"catalog:demo/provider/render@1": {" ": "value"}}},
            TypeError,
            "environment",
        ),
    ],
)
def test_registry_constructor_validation(kwargs, error, message):
    with pytest.raises(error, match=message) as caught:
        ProviderRegistry(**kwargs)
    if error is ProviderRegistryError:
        assert type(caught.value.remediation) is Remediation


def test_registry_constructor_rejects_catalog_subclass():
    class DerivedCatalog(Catalog):
        pass

    with pytest.raises(TypeError, match="catalog"):
        ProviderRegistry(catalog=object.__new__(DerivedCatalog))


def test_configure_validates_both_slices_before_publishing_changes():
    record = provider()
    adapter = Available()
    registry = ProviderRegistry()
    registry.register(record, lambda: adapter)
    original = registry.probe(record)
    with pytest.raises(TypeError, match="paths"):
        registry.configure(record, paths="path", environment=1)
    with pytest.raises(TypeError, match="environment"):
        registry.configure(record, paths={"render": "tool"}, environment={"MODE": 1})
    assert registry.probe(record) is original
    registry.configure(record)
    assert registry.probe(record) is not original
    assert adapter.contexts[-1].paths == {}
