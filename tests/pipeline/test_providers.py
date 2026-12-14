"""Exercise executable providers through the real D3 registry and D2 adapter."""

from __future__ import annotations

import sys
from importlib.metadata import EntryPoint

import pytest
from tests.providers.provider_fakes import (
    Available,
    Calls,
    Point,
    Raising,
    catalog_for,
    entry_point,
)
from tests.providers.provider_fakes import provider as provider_record

from pyxsd.catalog import CatalogRef, TransformRecord
from pyxsd.pipeline import (
    AdapterContext,
    CallableTransform,
    CapabilityUnavailable,
    Remediation,
    TransformInput,
)
from pyxsd.pipeline.providers import (
    ExecutableProviderAdapter,
    ProviderExecutionContext,
    ProviderTransform,
    _supports_transport,
)
from pyxsd.providers import ProviderProbeError, ProviderRegistry, ProviderRegistryError


class Executable(Available):
    def __init__(self, *, error=None):
        super().__init__()
        self.error = error

    def transform(self, record, *, resources, context):
        if self.error is not None:
            raise self.error

        def derive(input):
            source = input.document
            return source.replace_xdm(source.xdm, action_id="render")

        return CallableTransform(derive)


def test_supports_transport_context_threading():
    """Context reaches only adapters whose signature accepts it."""
    from types import SimpleNamespace

    class TwoArg:
        def supports_transport(self, transport, policy):
            return transport == "in-process"

    class ThreeArg:
        def supports_transport(self, transport, policy, context=None):
            return context is not None and getattr(context, "marker", None) == "ctx"

    class VarArgs:
        def supports_transport(self, transport, policy, *args):
            return bool(args) and getattr(args[0], "marker", None) == "ctx"

    class NonBool:
        def supports_transport(self, transport, policy, context=None):
            return 1

    class RaisingSignature:
        @property
        def __signature__(self):
            raise ValueError("no signature")

        def __call__(self, transport, policy):
            return transport == "in-process"

    class RaisingCallable:
        supports_transport = RaisingSignature()

    context = SimpleNamespace(marker="ctx")

    def check(adapter, transport, ctx=context):  # type: ignore[no-untyped-def]
        return _supports_transport(adapter, transport, None, ctx)  # type: ignore[arg-type]

    assert check(TwoArg(), "in-process") is True
    assert check(TwoArg(), "runner") is False
    assert check(TwoArg(), "in-process", ctx=None) is True
    assert check(ThreeArg(), "runner") is True
    assert check(ThreeArg(), "runner", ctx=None) is False
    assert check(VarArgs(), "runner") is True
    assert check(NonBool(), "runner") is False
    assert check(RaisingCallable(), "in-process") is True
    assert check(object(), "in-process") is False
    assert check(SimpleNamespace(supports_transport=True), "in-process") is False


@pytest.fixture
def record():
    return TransformRecord(
        "demo",
        "render",
        "1",
        input="format/locked@1",
        output="format/locked@1",
        provider="provider/render@1",
        capability="render",
    )


def registry_for(factory):
    declared = provider_record()
    point = Point(entry_point("render", "engine:factory"), factory)
    return ProviderRegistry(catalog=catalog_for(declared), entry_points=lambda: [point]), point


@pytest.mark.parametrize("probe_first", [True, False])
def test_probe_and_execution_load_the_same_adapter(record, probe_first):
    adapter = Executable()
    factory = Calls(adapter)
    registry, point = registry_for(factory)
    if probe_first:
        assert registry.probe(record.provider.to_id()).available
    assert registry.adapter(record.provider) is adapter
    assert isinstance(adapter, ExecutableProviderAdapter)
    assert registry.executable(record.provider) is adapter
    assert registry.probe(record.provider.to_id()).available
    assert len(point.load.arguments) == len(factory.arguments) == len(adapter.contexts) == 1


@pytest.mark.parametrize(
    "adapter", [Available(), type("NoExecution", (Available,), {"transform": 4})()]
)
def test_probe_only_adapter_is_explicitly_rejected(record, adapter, source_document):
    registry, _ = registry_for(lambda: adapter)
    assert registry.probe(record.provider.to_id()).available
    assert registry.adapter(record.provider) is adapter
    with pytest.raises(ProviderRegistryError, match="not executable"):
        registry.executable(record.provider)
    with pytest.raises(ProviderRegistryError, match="not executable"):
        ProviderTransform(registry, record).transform(
            TransformInput(source_document, {}, {}), AdapterContext("render")
        )


def test_configuration_invalidates_probes_and_executable_adapters(record):
    registry, point = registry_for(Executable)
    first = registry.executable(record.provider)
    probe = registry.probe(record.provider.to_id())
    registry.configure(record.provider.to_id(), environment={"ENGINE": "alternate"})
    assert registry.probe(record.provider.to_id()) is not probe
    second = registry.executable(record.provider)
    assert second is not first
    assert first.contexts[0].token != second.contexts[0].token
    assert second.contexts[0].environment == {"ENGINE": "alternate"}
    registry.invalidate(record.provider.to_id())
    assert registry.executable(record.provider) is not second
    assert len(point.load.arguments) == 3


def test_transform_rechecks_capability_and_retains_remediation(record, source_document):
    registry, _ = registry_for(Executable)
    transform = ProviderTransform(registry, record)
    assert registry.probe(record.provider.to_id()).available
    registry.register(provider_record(), lambda: Available(capabilities=()))
    with pytest.raises(CapabilityUnavailable) as caught:
        transform.transform(TransformInput(source_document, {}, {}), AdapterContext("render"))
    assert caught.value.code == "capability-unavailable"
    assert caught.value.capabilities == ("render",)
    assert caught.value.remediation == registry.probe(record.provider.to_id()).remediation
    assert "does not provide" in caught.value.remediation.summary


def test_transform_reports_missing_logical_capability_on_available_provider(
    record, source_document
):
    from dataclasses import replace

    registry, _ = registry_for(Executable)
    transform = ProviderTransform(registry, replace(record, capability="export"))
    with pytest.raises(CapabilityUnavailable) as caught:
        transform.transform(TransformInput(source_document, {}, {}), AdapterContext("render"))
    assert caught.value.capabilities == ("export",)
    assert "export" in caught.value.remediation.summary


def test_unavailable_provider_with_specialized_remediation_stays_a_capability_error(
    record, source_document
):
    from dataclasses import replace

    class InstallationRemediation(Remediation):
        pass

    recommendation = InstallationRemediation(
        "Configure this adapter", configuration_keys=("paths",), alternatives=("other",)
    )

    class Unconfigured(Available):
        def probe(self, context):
            return replace(super().probe(context), available=False, remediation=recommendation)

    registry, _ = registry_for(Unconfigured)
    with pytest.raises(CapabilityUnavailable) as caught:
        ProviderTransform(registry, record).transform(
            TransformInput(source_document, {}, {}), AdapterContext("render")
        )
    assert caught.value.remediation.summary == recommendation.summary
    assert caught.value.remediation.configuration_keys == ("paths",)
    assert caught.value.remediation.alternatives == ("other",)


def test_document_resources_override_defaults_even_when_empty(record, source_document):
    from pyxsd.pipeline import PipelineDocument, ResourceBag

    bag = ResourceBag(())
    document = PipelineDocument(
        source_document.xdm,
        source_document.format,
        provenance=source_document.provenance,
        resources=bag,
    )

    class CheckBag(Executable):
        def transform(self, record, *, resources, context):
            assert context.resource_bag is bag
            return super().transform(record, resources=resources, context=context)

    registry, _ = registry_for(CheckBag)
    default_bag = ResourceBag(())
    transform = ProviderTransform(
        registry, record, execution_context=ProviderExecutionContext(resource_bag=default_bag)
    )
    assert (
        transform.transform(TransformInput(document, {}, {}), AdapterContext("render")).resources
        is bag
    )


def test_execution_context_and_observed_version_are_run_data(record, source_document):
    from pyxsd.pipeline import ResourceBag
    from pyxsd.remote import RemoteResourcePolicy

    observed = []
    policy = RemoteResourcePolicy()
    paths = {"demo-dist": "my-engine"}
    environment = {"ENGINE": "configured"}
    budgets = {"max_steps": 120, "max_output_nodes": 41}
    bag = ResourceBag(())

    class CheckContext(Executable):
        def transform(self, record, *, resources, context):
            assert resources == {}
            assert context.source_id == "memory"
            assert context.base_uri is None
            assert context.environment == {"ENGINE": "configured"}
            assert context.paths == {"demo-dist": "my-engine"}
            assert context.resource_bag is bag
            assert context.resource_policy is policy
            assert context.budgets == {"max_steps": 20, "max_output_nodes": 41}
            return super().transform(record, resources=resources, context=context)

    registry, _ = registry_for(CheckContext)
    registry.configure(record.provider.to_id(), paths=paths, environment=environment)
    context = ProviderExecutionContext(
        budgets=budgets, resource_bag=bag, collect_probe=observed.append
    )
    budgets.clear()
    transform = ProviderTransform(registry, record, execution_context=context)
    expected_id = "catalog:demo/transform/render@1"
    assert transform.adapter_id == expected_id
    assert transform.config_digest is None
    result = transform.transform(
        TransformInput(source_document, {}, {}),
        AdapterContext("render", resource_policy=policy, budgets={"max_steps": 20}),
    )
    assert result is not source_document
    assert result.provenance.parents == (source_document.provenance,)
    assert [probe.observed_version for probe in observed] == ["observed-42.99"]


@pytest.mark.parametrize("stage", ["probe", "construct", "execute"])
def test_unexpected_provider_errors_remain_operational(record, source_document, stage):
    problem = RuntimeError("unexpected provider failure")

    class CrashesDuringTransform(Executable):
        def transform(self, record, *, resources, context):
            def fail(input):
                raise problem

            return CallableTransform(fail)

    adapters = {
        "probe": Raising(problem),
        "construct": Executable(error=problem),
        "execute": CrashesDuringTransform(),
    }
    registry, _ = registry_for(lambda: adapters[stage])
    transform = ProviderTransform(registry, record)
    expected = ProviderProbeError if stage == "probe" else RuntimeError
    with pytest.raises(expected) as caught:
        transform.transform(TransformInput(source_document, {}, {}), AdapterContext("render"))
    assert (caught.value.__cause__ if stage == "probe" else caught.value) is problem


def test_discovery_and_missing_provider_do_not_import_distribution(tmp_path, monkeypatch):
    module = "pyxsd_test_missing_provider_engine"
    (tmp_path / f"{module}.py").write_text("raise AssertionError('engine imported')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    declared = provider_record("missing", distribution=module)
    discovered = EntryPoint(name="another", value=f"{module}:factory", group="pyxsd.providers")
    registry = ProviderRegistry(catalog=catalog_for(declared), entry_points=lambda: [discovered])
    assert [entry.name for entry in registry.discover()] == ["another"]
    reference = CatalogRef.parse(str(declared.id))
    assert not registry.probe(declared.id).available
    with pytest.raises(ProviderRegistryError) as caught:
        registry.adapter(reference)
    assert module in caught.value.remediation.summary
    assert module not in sys.modules


def test_adapter_load_absence_is_reported_with_remediation(record):
    def missing_dependency():
        raise ImportError("optional engine")

    registry, point = registry_for(missing_dependency)
    with pytest.raises(ProviderRegistryError, match="optional engine") as caught:
        registry.executable(record.provider)
    assert caught.value.remediation.capabilities == ("render",)
    assert registry.probe(record.provider).remediation is caught.value.remediation
    with pytest.raises(ProviderRegistryError, match="optional engine"):
        registry.adapter(record.provider)
    assert len(point.load.arguments) == 1


def test_adapter_lookup_resolves_alias_and_rejects_wrong_kind(record):
    from pyxsd.catalog import CatalogSettings

    declared = provider_record()
    registry = ProviderRegistry(
        catalog=catalog_for(
            declared,
            settings=CatalogSettings(aliases={"catalog:demo/provider/current": str(declared.id)}),
        ),
        entry_points=lambda: (),
    )
    adapter = Executable()
    registry.register(declared, lambda: adapter)
    assert registry.adapter(CatalogRef.parse("catalog:demo/provider/current")) is adapter
    assert registry.executable(CatalogRef.parse("provider/current", "demo")) is adapter
    with pytest.raises(ProviderRegistryError, match="not a provider ID"):
        registry.adapter(record.output)
    with pytest.raises(ProviderRegistryError, match="has no catalog"):
        ProviderRegistry().adapter(record.provider)
