"""Route selection is reproducible and does not activate other alternatives."""

import pytest
from tests.catalog.test_extension_locks import (
    CHILD,
    EXTRA,
    FIRST,
    FORMULA,
    KEY,
    PROFILE,
    SECOND,
    SECOND_KEY,
    make_catalog,
    without_profile,
)
from tests.catalog.test_extension_locks import selection as choose
from tests.pipeline.test_facade import _nvdl_program
from tests.test_remote_policy import FakeTransport, Resolver, response

from pyxsd import ExtensionPolicy
from pyxsd.associations import AssociationCompiler
from pyxsd.catalog import (
    CatalogId,
    CatalogResourcePolicy,
    FetchMode,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    PlanDefinitionError,
    RoutePlanningError,
    SourceRef,
)
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.xdm.nodes import XdmDocument

FORMAT = FormatRef(
    "application/octet-stream",
    catalog_id="catalog:demo/format/data@1",
    representation="xdm-document",
)


class Provider:
    def __init__(self):
        self.probes = 0

    def probe(self, context):
        self.probes += 1
        return ProviderProbe(
            context.provider_id, True, frozenset({"convert"}), "test", "1", {}, None
        )

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, *args, **kwargs):
        pytest.fail("selection must be checked before constructing a provider transform")


def setup(catalog, *, policy=None):
    provider = Provider()
    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: ())
    providers.register(catalog.get(CatalogId.parse("catalog:demo/provider/p@1")), lambda: provider)
    pipeline = Pipeline(catalog=catalog, providers=providers, resource_policy=policy)
    document = PipelineDocument(
        (XdmDocument.parse(b"<rect/>"),),
        FORMAT,
        provenance=DocumentProvenance(SourceRef("input.xml")),
    )
    return pipeline, document, provider


def test_routes_bind_effective_policy_and_reject_stale_rematerialization(tmp_path):
    pipeline, document, provider = setup(make_catalog(tmp_path))
    report = ExtensionPolicy(collections=(KEY,), extension_validation="report")
    enforce = ExtensionPolicy(collections=(KEY,), extension_validation="enforce")
    options = {"source": FORMAT, "formula": FORMULA, "implementation": FIRST}
    (first,) = pipeline.routes(document, FORMAT, extension_policy=report, **options).available
    (second,) = pipeline.routes(document, FORMAT, extension_policy=enforce, **options).available
    assert first.id != second.id
    previous_probes = provider.probes
    with pytest.raises(RoutePlanningError, match="does not match"):
        pipeline.run_route(first, document, extension_policy=enforce)
    assert provider.probes == previous_probes
    with pytest.raises(RoutePlanningError, match="no matching validation action"):
        pipeline.run_route(first, document, extension_policy=ExtensionPolicy(rule_ids=("bad",)))
    assert provider.probes == previous_probes


def test_selected_alternative_with_missing_content_blocks_before_provider_probe(tmp_path):
    catalog = make_catalog(tmp_path, selections=(choose(CHILD, (SECOND_KEY,)),))
    pipeline, document, provider = setup(catalog)
    (route,) = pipeline.routes(
        document, FORMAT, source=FORMAT, formula=FORMULA, implementation=SECOND
    ).blocked
    assert any("extension-data" in item.summary for item in route.remediation)
    assert not provider.probes


def test_blocked_implementation_cannot_substitute_another(tmp_path):
    def forbidden():
        pytest.fail("inspection or an incompatible route invoked a supplier")

    catalog = make_catalog(
        tmp_path,
        selections=(choose(CHILD, (SECOND_KEY,), extension_validation="enforce"),),
        factories={KEY: forbidden, SECOND_KEY: forbidden},
    )
    pipeline, document, provider = setup(catalog)
    listing = pipeline.routes(
        document, FORMAT, source=FORMAT, formula=FORMULA, extension_policy="off"
    )
    assert {route.implementation_id for route in listing.available} == {FIRST}
    (rejected,) = listing.blocked
    assert rejected.implementation_id == SECOND
    assert any("enforcement" in item.summary for item in rejected.remediation)
    probes = provider.probes
    with pytest.raises(RoutePlanningError, match="enforcement"):
        pipeline.run_route(rejected, document)
    assert provider.probes == probes


def test_profile_compile_captures_policy_and_detects_a_different_run(tmp_path):
    pipeline, document, _provider = setup(make_catalog(tmp_path))
    profile = CatalogId.parse(PROFILE)
    report = ExtensionPolicy(collections=(KEY,), extension_validation="report")
    enforce = ExtensionPolicy(collections=(KEY,), extension_validation="enforce")
    first = pipeline.compile(profile, document=document, extension_policy=report)
    second = pipeline.compile(profile, document=document, extension_policy=enforce)
    assert first.identity != second.identity
    with pytest.raises(PlanDefinitionError, match="differs from the compiled plan"):
        pipeline.run(first, document, extension_policy=enforce)
    with pytest.raises(PlanDefinitionError, match="extension-aware validation adapters"):
        pipeline.run(first, document)
    plain = pipeline.compile(profile, document=document)
    assert pipeline.run(plain, document, extension_policy="off").validity == "valid"


def test_programs_without_catalog_profiles_cannot_add_extensions(tmp_path):
    pipeline, document, _ = setup(make_catalog(tmp_path))
    policy = ExtensionPolicy(collections=(KEY,))
    with pytest.raises(TypeError, match="catalog profile"):
        pipeline.compile(_nvdl_program(), document=document, extension_policy=policy)
    program = AssociationCompiler().compile(document)
    with pytest.raises(PlanDefinitionError, match="catalog profile"):
        pipeline.compile(program, document=document, extension_policy=policy)
    plain = pipeline.compile(program, document=document)
    with pytest.raises(PlanDefinitionError, match="catalog-compiled profile"):
        pipeline.run(plain, document, extension_policy=policy)
    with pytest.raises(TypeError, match="ProcessingPlan"):
        pipeline.run(object(), document)


def test_formula_can_use_caller_profile_when_no_profile_is_declared(tmp_path):
    pipeline, document, _ = setup(make_catalog(tmp_path, edit=without_profile))
    request = ExtensionPolicy(collections=(KEY,))
    common = {
        "source": FORMAT,
        "formula": FORMULA,
        "implementation": FIRST,
        "profile": CatalogId.parse(PROFILE),
    }
    (extended,) = pipeline.routes(document, FORMAT, extension_policy=request, **common).available
    (plain,) = pipeline.routes(document, FORMAT, **common).available
    assert extended.id != plain.id


def test_on_demand_selected_route_acquires_only_its_extension_content(tmp_path):
    catalog = make_catalog(tmp_path, selections=(choose(CHILD, (SECOND_KEY,)),))
    url = "https://example.invalid/extension-data"
    transport = FakeTransport({url: response(url, EXTRA)})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=VerifiedResourceStore(ResourceCache(tmp_path / "run-cache")),
        fetch_mode=FetchMode.ON_DEMAND,
    )
    pipeline, document, _ = setup(catalog, policy=policy)
    (selected,) = pipeline.routes(
        document, FORMAT, source=FORMAT, formula=FORMULA, implementation=SECOND
    ).blocked
    assert transport.requests == []
    with pytest.raises(PlanDefinitionError, match="extension-aware validation adapters"):
        pipeline.run_route(selected, document)
    assert transport.requests == [url]


def test_generic_route_identity_uses_catalog_profile_selection(tmp_path):
    pipeline, document, provider = setup(make_catalog(tmp_path))
    profile = CatalogId.parse(PROFILE)
    selected = ExtensionPolicy(collections=(KEY,))
    target = FormatRef(
        "application/octet-stream",
        catalog_id="catalog:demo/format/converted@1",
        representation="xdm-document",
    )
    plain = pipeline.routes(document, target, source=FORMAT, profile=profile)
    extended = pipeline.routes(
        document, target, source=FORMAT, profile=profile, extension_policy=selected
    )
    (first,) = plain.available
    (second,) = extended.available
    assert first.id != second.id
    with pytest.raises(RoutePlanningError, match="does not match"):
        pipeline.run_route(second, document, extension_policy="off")
    with pytest.raises(PlanDefinitionError, match="extension-aware validation adapters"):
        pipeline.run_route(second, document)
    probes = provider.probes
    blocked = pipeline.routes(document, target, source=FORMAT, extension_policy=selected)
    assert (
        blocked.blocked[0].remediation[0].summary
        == "extension selection needs a validation profile"
    )
    assert provider.probes == probes
