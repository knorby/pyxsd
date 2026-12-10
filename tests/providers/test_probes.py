"""Probe validation, failure classification, and safe remediation."""

import os
import subprocess
from dataclasses import FrozenInstanceError, replace
from importlib.metadata import PackageNotFoundError
from types import MappingProxyType, ModuleType

import pytest
from tests.providers.provider_fakes import (
    Available,
    Calls,
    ExtraCapability,
    MissingCapability,
    Point,
    Raising,
    Unavailable,
    catalog_for,
    entry_point,
    provider,
)

from pyxsd.catalog import CatalogId
from pyxsd.pipeline import Remediation
from pyxsd.providers import (
    ProviderAdapter,
    ProviderContext,
    ProviderProbe,
    ProviderProbeError,
    ProviderRegistry,
)


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("a provider test attempted to start a process")

    for name in ("Popen", "run", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, deny)
    monkeypatch.setattr(os, "system", deny)


def _registry_for(loaded=None, *, error=None, record=None, dist=("demo-dist", "1.0"), **kwargs):
    record = provider() if record is None else record
    point = Point(entry_point(record.entry_point, "engine:factory", dist=dist), loaded, error=error)
    return ProviderRegistry(entry_points=lambda: [point], **kwargs), point


def test_absence_has_remediation_but_broken_adapter_raises():
    missing = provider("missing", distribution="weasyprint", entry_point="weasyprint")
    broken = provider("broken")
    registry, _ = _registry_for(
        lambda: Raising(RuntimeError("broken")),
        record=broken,
        catalog=catalog_for(missing, broken),
    )
    missing = registry.probe("catalog:demo/provider/missing@1")
    assert not missing.available
    assert "weasyprint" in missing.remediation.summary
    with pytest.raises(ProviderProbeError):
        registry.probe("catalog:demo/provider/broken@1")


def test_missing_entry_point_remediation_has_exact_summary_and_no_provenance():
    record = provider(distribution="optional-wheel")
    registry = ProviderRegistry(entry_points=lambda: ())
    result = registry.probe(record)
    assert not result.available and not result.capabilities
    assert result.observed_name is result.observed_version is None
    assert dict(result.details) == {
        "reason": "entry-point-not-installed",
        "elapsed_seconds": "0.000",
    }
    assert result.remediation == Remediation(
        f"provider {record.id} is not installed: install the distribution 'optional-wheel', "
        "which provides the entry point 'render' in the group 'pyxsd.providers'",
        adapter_id="render",
        capabilities=("render",),
    )
    assert registry.probe(record) is result


@pytest.mark.parametrize(
    ("stage", "error", "reason", "message"),
    [
        (
            "load",
            ModuleNotFoundError("no engine"),
            "adapter-not-importable",
            "could not be imported",
        ),
        ("load", PackageNotFoundError("wheel"), "distribution-not-installed", "is not installed"),
        ("probe", FileNotFoundError("binary"), "executable-not-found", "was not found"),
        ("probe", ImportError("no engine"), "adapter-not-importable", "could not be imported"),
        (
            "factory",
            PackageNotFoundError("wheel"),
            "distribution-not-installed",
            "is not installed",
        ),
    ],
)
def test_expected_absence_is_unavailable_and_cached(stage, error, reason, message):
    record = provider()
    adapter = Raising(error)
    factory = Calls(adapter, error=error if stage == "factory" else None)
    registry, point = _registry_for(factory, error=error if stage == "load" else None)
    result = registry.probe(record)
    assert not result.available
    assert result.details["reason"] == reason
    assert result.details["entry_point"] == "render = engine:factory"
    assert result.details["distribution"] == "demo-dist 1.0"
    assert str(record.id) in result.remediation.summary
    assert message in result.remediation.summary
    assert f"{type(error).__name__}: {error}" in result.remediation.summary
    keys = ("paths",) if isinstance(error, FileNotFoundError) else ()
    assert result.remediation.configuration_keys == keys
    assert registry.probe(record) is result
    assert point.load.arguments == [()]


def test_record_remediation_overrides_registry_detected_absence():
    class CustomRemediation(Remediation):
        pass

    remediation = CustomRemediation("Use the configured adapter")
    record = provider(remediation=remediation)
    registry, _ = _registry_for(lambda: Raising(FileNotFoundError("binary")))
    assert registry.probe(record).remediation is remediation


@pytest.mark.parametrize("reason", [{}, {"reason": "disabled"}, {"reason": ""}])
def test_adapter_absence_keeps_its_remediation_and_reason(reason):
    record = provider(remediation=Remediation("Record remedy"))
    adapter = Unavailable(
        {**reason, "system": "missing", "entry_point": "override", "distribution": "override"}
    )
    registry = ProviderRegistry()
    registry.register(record, lambda: adapter)
    result = registry.probe(record)
    assert not result.available
    assert result.remediation is adapter.remediation
    assert result.details["reason"] == (reason.get("reason") or "unavailable")
    assert result.details["system"] == "missing"
    assert "entry_point" not in result.details
    assert "distribution" not in result.details


@pytest.mark.parametrize("dist", [("demo-dist", None), (None, "1.0"), (" ", 1)])
def test_incomplete_distribution_metadata_is_omitted_from_probe_details(dist):
    record = provider()
    registry, _ = _registry_for(Available, dist=dist)
    details = registry.probe(record).details
    assert "distribution" not in details
    assert details["entry_point"] == "render = engine:factory"


def test_available_probe_missing_a_declared_capability_becomes_unavailable():
    record = provider(capabilities=("render", "archive"))
    registry, _ = _registry_for(MissingCapability)
    result = registry.probe(record)
    assert not result.available
    assert result.capabilities == frozenset()
    assert result.observed_name == "Demo Renderer"
    assert result.observed_version == "observed-42.99"
    assert result.details["coverage"] == "none"
    assert result.details["reason"] == "declared-capability-unsupported"
    assert result.remediation == Remediation(
        f"the installed adapter of provider {record.id} does not provide the declared "
        "capabilities: archive, render",
        adapter_id="render",
        capabilities=("archive", "render"),
    )


@pytest.mark.parametrize("loaded", [ModuleType("engine"), Available()])
def test_entry_point_must_load_a_callable_factory(loaded):
    record = provider()
    registry, point = _registry_for(loaded)
    with pytest.raises(ProviderProbeError) as caught:
        registry.probe(record)
    assert str(caught.value) == (
        f"entry point 'render' of provider {record.id} loaded {type(loaded).__name__}, "
        "not an adapter factory"
    )
    assert type(caught.value.remediation) is Remediation
    assert point.load.arguments == [()]


@pytest.mark.parametrize(
    "result", [object(), Available, type("NoncallableProbe", (), {"probe": 1})()]
)
@pytest.mark.parametrize("local", [False, True])
def test_invalid_factory_result_raises_on_each_probe(result, local):
    record = provider()
    factory = Calls(result)
    registry, point = _registry_for(factory)
    if local:
        registry.register(record, factory)
        assert factory.arguments == []
    for _ in range(2):
        with pytest.raises(ProviderProbeError) as caught:
            registry.probe(record)
        assert str(caught.value) == (
            f"the adapter factory of provider {record.id} returned {type(result).__name__}, "
            "not an adapter"
        )
        assert type(caught.value.remediation) is Remediation
    assert factory.arguments == [(), ()]
    assert point.load.arguments == ([] if local else [(), ()])


@pytest.mark.parametrize(
    "error", [ImportError("broken descriptor"), FileNotFoundError("broken descriptor")]
)
def test_broken_probe_attribute_is_never_expected_absence(error):
    class BrokenLookup:
        def __getattr__(self, name):
            assert name == "probe"
            raise error

    record = provider(remediation=Remediation("Do not use for errors"))
    registry, _ = _registry_for(BrokenLookup)
    with pytest.raises(ProviderProbeError) as caught:
        registry.probe(record)
    assert str(caught.value) == (
        f"the probe of provider {record.id} through entry point 'render' failed: "
        f"{type(error).__name__}: {error}"
    )
    assert caught.value.__cause__ is error
    assert type(caught.value.remediation) is Remediation
    assert caught.value.remediation is not record.remediation


@pytest.mark.parametrize("stage", ["load", "factory", "probe", "registered"])
def test_unexpected_failures_keep_their_cause_and_are_not_cached(stage):
    record = provider()
    error = RuntimeError("bad engine")
    adapter = Raising(error)
    factory = Calls(adapter, error=error if stage in {"factory", "registered"} else None)
    registry, point = _registry_for(factory, error=error if stage == "load" else None)
    if stage == "registered":
        registry.register(record, factory)
    for _ in range(2):
        with pytest.raises(ProviderProbeError) as caught:
            registry.probe(record)
        assert str(record.id) in str(caught.value)
        source = (
            f"its registered factory for entry point {record.entry_point!r}"
            if stage == "registered"
            else "entry point 'render'"
        )
        assert str(caught.value) == (
            f"the probe of provider {record.id} through {source} failed: RuntimeError: bad engine"
        )
        assert caught.value.__cause__ is error
        assert caught.value.remediation.summary == str(caught.value)
    assert point.load.arguments == ([] if stage == "registered" else [(), ()])


@pytest.mark.parametrize(
    ("adapter", "message"),
    [
        (
            type("WrongType", (), {"probe": lambda self, context: True})(),
            "returned bool, not a ProviderProbe",
        ),
        (ExtraCapability(), "reports capabilities the record does not declare: archive, write"),
    ],
)
def test_invalid_probe_result_raises_and_is_not_cached(adapter, message):
    record = provider()
    registry, point = _registry_for(lambda: adapter)
    for _ in range(2):
        with pytest.raises(ProviderProbeError) as caught:
            registry.probe(record)
        assert str(caught.value) == f"the adapter of provider {record.id} {message}"
        assert caught.value.remediation.summary == str(caught.value)
    assert point.load.arguments == [(), ()]


def test_probe_for_another_provider_is_rejected():
    other = provider("other").id

    class WrongProvider(Available):
        def probe(self, context):
            return replace(super().probe(context), provider_id=other)

    record = provider()
    registry, _ = _registry_for(WrongProvider)
    with pytest.raises(ProviderProbeError) as caught:
        registry.probe(record)
    assert str(caught.value) == f"the adapter of provider {record.id} returned a probe for {other}"


def test_budget_applies_to_normal_return_and_failure_is_not_cached(monkeypatch):
    record = provider()
    adapter = Available()
    registry, point = _registry_for(lambda: adapter, probe_timeout=1)
    times = iter((0, 2, 4, 5))
    monkeypatch.setattr("pyxsd.providers.registry.perf_counter", lambda: next(times))
    with pytest.raises(ProviderProbeError) as caught:
        registry.probe(record)
    assert (
        str(caught.value)
        == f"the probe of provider {record.id} took 2.000 s, over the budget of 1.0 s"
    )
    assert registry.probe(record).details["elapsed_seconds"] == "1.000"
    assert len(adapter.contexts) == len(point.load.arguments) == 2


@pytest.mark.parametrize("error", [ImportError("absent"), RuntimeError("broken")])
def test_probe_exception_takes_precedence_over_budget(monkeypatch, error):
    clock = [10.0]
    monkeypatch.setattr("pyxsd.providers.registry.perf_counter", lambda: clock[0])

    class SlowFailure:
        def probe(self, context):
            clock[0] += context.probe_timeout + 1
            raise error

    record = provider()
    registry, _ = _registry_for(SlowFailure, probe_timeout=1)
    if isinstance(error, ImportError):
        result = registry.probe(record)
        assert result.details["reason"] == "adapter-not-importable"
        assert result.details["elapsed_seconds"] == "2.000"
    else:
        with pytest.raises(ProviderProbeError) as caught:
            registry.probe(record)
        assert caught.value.__cause__ is error
        assert "RuntimeError: broken" in str(caught.value)


def _context(**changes):
    fields = {
        "provider_id": provider().id,
        "paths": {},
        "search_paths": (),
        "environment": {},
        "probe_timeout": 1,
        "token": "token",
    }
    return ProviderContext(**(fields | changes))


def _probe(**changes):
    fields = {
        "provider_id": provider().id,
        "available": True,
        "capabilities": (),
        "observed_name": None,
        "observed_version": None,
        "details": {},
        "remediation": None,
    }
    return ProviderProbe(**(fields | changes))


class DerivedId(CatalogId):
    pass


@pytest.mark.parametrize(
    ("changes", "label"),
    [
        ({"provider_id": "bad", "paths": 1}, "provider_id"),
        ({"provider_id": DerivedId.parse(str(provider().id))}, "provider_id"),
        ({"provider_id": CatalogId.parse("catalog:demo/format/a@1")}, "provider_id"),
        ({"paths": "", "search_paths": "bad"}, "paths"),
        ({"paths": {1: "bin"}}, "paths"),
        ({"paths": {"render": 1}}, "paths"),
        ({"search_paths": "path", "environment": 1}, "search_paths"),
        ({"search_paths": None}, "search_paths"),
        ({"search_paths": ["ok", 1]}, "search_paths"),
        ({"environment": {" ": ""}, "probe_timeout": False}, "environment"),
        ({"environment": {"VALUE": None}}, "environment"),
        ({"probe_timeout": True, "token": ""}, "probe_timeout"),
        ({"probe_timeout": -1}, "probe_timeout"),
        ({"probe_timeout": float("inf")}, "probe_timeout"),
        ({"probe_timeout": float("nan")}, "probe_timeout"),
        ({"probe_timeout": 10**400}, "probe_timeout"),
        ({"token": " "}, "token"),
        ({"token": 1}, "token"),
    ],
)
def test_context_validates_in_field_order(changes, label):
    with pytest.raises(TypeError, match=label):
        _context(**changes)


@pytest.mark.parametrize(
    ("changes", "label"),
    [
        ({"provider_id": "bad", "available": 1}, "provider_id"),
        ({"available": 1, "capabilities": "render"}, "available"),
        ({"capabilities": "render", "observed_name": 1}, "capabilities"),
        ({"capabilities": None}, "capabilities"),
        ({"capabilities": [" ", "ok"]}, "capabilities"),
        ({"capabilities": [1]}, "capabilities"),
        ({"observed_name": 1, "observed_version": ""}, "observed_name"),
        ({"observed_version": "", "details": 1}, "observed_version"),
        ({"details": 1, "remediation": "bad"}, "details"),
        ({"details": {"name": 1}}, "details"),
        ({"remediation": "bad"}, "remediation"),
        ({"available": False}, "remediation"),
        ({"available": True, "remediation": Remediation("bad")}, "remediation"),
    ],
)
def test_probe_validates_in_field_order(changes, label):
    with pytest.raises(TypeError, match=label):
        _probe(**changes)


def test_context_and_probe_own_inputs_and_hash_by_value():
    paths = {"z": "tool", "a": ""}
    search_paths = ["~/bin", "./bin"]
    environment = {"B": "", "A": "selected"}
    context = _context(paths=paths, search_paths=search_paths, environment=environment)
    paths.clear()
    search_paths.clear()
    environment.clear()
    assert tuple(context.paths) == ("a", "z") and isinstance(context.paths, MappingProxyType)
    assert context.search_paths == ("~/bin", "./bin")
    assert tuple(context.environment) == ("A", "B")
    equivalent = _context(
        paths={"a": "", "z": "tool"},
        search_paths=("~/bin", "./bin"),
        environment={"A": "selected", "B": ""},
    )
    assert context == equivalent and hash(context) == hash(equivalent)
    with pytest.raises(FrozenInstanceError):
        context.token = "changed"

    capabilities = ["render", "render"]
    details = {"z": "last", "a": ""}
    result = _probe(capabilities=capabilities, details=details)
    capabilities.clear()
    details.clear()
    assert result.capabilities == frozenset({"render"})
    assert tuple(result.details) == ("a", "z") and isinstance(result.details, MappingProxyType)
    same = _probe(capabilities=iter(["render"]), details={"a": "", "z": "last"})
    assert result == same and hash(result) == hash(same)
    with pytest.raises(FrozenInstanceError):
        result.available = False
    assert isinstance(Available(), ProviderAdapter)
    assert not isinstance(object(), ProviderAdapter)
