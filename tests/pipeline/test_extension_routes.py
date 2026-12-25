"""Route selection is reproducible and does not activate other alternatives."""

import json

import pytest
from tests.catalog.test_extension_locks import (
    DATA,
    EXTRA,
    FORMULA,
    KEY,
    OTHER_KEY,
    PROFILE,
    SECOND_KEY,
    TRANSFORM,
    action_selection,
    make_catalog,
    without_profile,
)
from tests.pipeline.test_facade import _nvdl_program
from tests.test_remote_policy import FakeTransport, Resolver, response

from pyxsd import ExtensionPolicy
from pyxsd.associations import AssociationCompiler
from pyxsd.catalog import (
    CatalogId,
    CatalogLock,
    CatalogResourcePolicy,
    FetchMode,
    FormulaPreflight,
    ResourceCache,
    VerifiedResourceStore,
    resolve_formula,
)
from pyxsd.catalog.formulas import _formula_extensions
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
RESULT = FormatRef(
    "application/octet-stream",
    catalog_id="catalog:demo/format/result@1",
    representation="xdm-document",
)
CONVERTED = FormatRef(
    "application/octet-stream",
    catalog_id="catalog:demo/format/converted@1",
    representation="xdm-document",
)


class Provider:
    def __init__(self):
        self.probes = 0
        self.transforms = []

    def probe(self, context):
        self.probes += 1
        return ProviderProbe(
            context.provider_id, True, frozenset({"convert"}), "test", "1", {}, None
        )

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, record, *, resources, context):
        calls = self.transforms
        output_format = context.output_format

        class Adapter:
            adapter_id = "test.provider"
            config_digest = None

            def transform(self, input, context):
                calls.append(context.action_id)
                return input.document.replace_xdm(
                    input.document.xdm,
                    action_id=context.action_id,
                    format=output_format,
                )

        return Adapter()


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
    options = {"source": FORMAT, "formula": FORMULA}
    (first,) = pipeline.routes(document, RESULT, extension_policy=report, **options).available
    (second,) = pipeline.routes(document, RESULT, extension_policy=enforce, **options).available
    assert first.id != second.id
    previous_probes = provider.probes
    with pytest.raises(RoutePlanningError, match="does not match"):
        pipeline.run_route(first, document, extension_policy=enforce)
    assert provider.probes == previous_probes
    with pytest.raises(RoutePlanningError, match="no matching validation action"):
        pipeline.run_route(first, document, extension_policy=ExtensionPolicy(rule_ids=("bad",)))
    assert provider.probes == previous_probes


def test_selected_alternative_with_missing_content_blocks_before_provider_probe(tmp_path):
    catalog = make_catalog(
        tmp_path, selections=(action_selection(PROFILE, "check", (SECOND_KEY,)),)
    )
    pipeline, document, provider = setup(catalog)
    listing = pipeline.routes(document, RESULT, source=FORMAT, formula=FORMULA)
    assert not listing.available
    assert any(
        "extension-data" in item.summary for route in listing.blocked for item in route.remediation
    )
    assert not provider.probes


def test_blocked_extension_route_never_probes_or_runs(tmp_path):
    def forbidden():
        pytest.fail("inspection or an incompatible route invoked a supplier")

    catalog = make_catalog(
        tmp_path,
        selections=(
            action_selection(PROFILE, "check", (SECOND_KEY,), extension_validation="enforce"),
        ),
        factories={KEY: forbidden, SECOND_KEY: forbidden},
    )
    pipeline, document, provider = setup(catalog)
    listing = pipeline.routes(document, RESULT, source=FORMAT, formula=FORMULA)
    assert not listing.available
    (blocked,) = listing.blocked
    assert blocked.remediation
    probes = provider.probes
    with pytest.raises(RoutePlanningError):
        pipeline.run_route(blocked, document)
    assert provider.probes == probes


def test_compile_materializes_selected_extensions_without_side_effects(tmp_path):
    pipeline, document, _provider = setup(make_catalog(tmp_path))
    profile = CatalogId.parse(PROFILE)
    for mode in ("report", "enforce"):
        policy = ExtensionPolicy(collections=(KEY,), extension_validation=mode)
        plan = pipeline.compile(profile, document=document, extension_policy=policy)
        assert pipeline.run(plan, document).validity == "valid"
    plain = pipeline.compile(profile, document=document)
    assert pipeline.run(plain, document, extension_policy="off").validity == "valid"
    with pytest.raises(PlanDefinitionError, match="catalog-compiled profile"):
        pipeline.run(plain, document, extension_policy=ExtensionPolicy(collections=(KEY,)))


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
        "profile": CatalogId.parse(PROFILE),
    }
    (extended,) = pipeline.routes(document, RESULT, extension_policy=request, **common).available
    (plain,) = pipeline.routes(document, RESULT, **common).available
    assert extended.id != plain.id


def test_repeated_sibling_rows_are_deduplicated_by_scope(tmp_path):
    catalog = make_catalog(
        tmp_path,
        edit=without_profile,
        selections=(action_selection(PROFILE, "check", (KEY,)),),
    )
    pipeline, document, _ = setup(catalog)
    request = ExtensionPolicy(collections=(KEY,))
    (route,) = pipeline.routes(
        document,
        RESULT,
        source=FORMAT,
        formula=FORMULA,
        profile=CatalogId.parse(PROFILE),
        extension_policy=request,
    ).available
    assert pipeline._contexts[route.id].profile is not None
    rows = _formula_extensions(
        catalog,
        resolve_formula(catalog, FORMULA),
        request,
        profile=catalog.get(CatalogId.parse(PROFILE)),
    )
    assert len(rows) == 1
    assert rows[0].action == "check"
    assert rows[0].implementations == ()


def test_on_demand_selected_route_requires_explicit_fetch(tmp_path, monkeypatch):
    catalog = make_catalog(
        tmp_path, selections=(action_selection(PROFILE, "check", (SECOND_KEY,)),)
    )
    url = "https://example.invalid/extension-data"
    transport = FakeTransport({url: response(url, EXTRA)})
    store = VerifiedResourceStore(ResourceCache(tmp_path / "run-cache"))
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
    )
    pipeline, document, provider = setup(catalog, policy=policy)
    listing = pipeline.routes(document, RESULT, source=FORMAT, formula=FORMULA)
    assert not listing.available
    (selected,) = listing.blocked
    assert transport.requests == []
    assert not provider.probes
    with monkeypatch.context() as patch:

        def forbidden_fetch(*args, **kwargs):
            raise AssertionError("route execution must not fetch catalog resources")

        from pyxsd.catalog import Catalog

        patch.setattr(Catalog, "fetch", forbidden_fetch)
        with pytest.raises(RoutePlanningError) as caught:
            pipeline.run_route(selected, document)
    assert "not in the verified cache" in caught.value.remediation.summary
    assert "fetch it explicitly" in caught.value.remediation.summary
    assert transport.requests == []
    catalog.fetch([DATA], store, policy)
    assert transport.requests == [url]
    result = pipeline.run_route(selected, document)
    assert result.validity == "valid"
    assert provider.transforms


def test_generic_route_identity_uses_catalog_profile_selection(tmp_path):
    pipeline, document, provider = setup(make_catalog(tmp_path))
    profile = CatalogId.parse(PROFILE)
    selected = ExtensionPolicy(collections=(KEY,))
    plain = pipeline.routes(document, CONVERTED, source=FORMAT, profile=profile)
    extended = pipeline.routes(
        document, CONVERTED, source=FORMAT, profile=profile, extension_policy=selected
    )
    (first,) = plain.available
    (second,) = extended.available
    assert first.id != second.id
    with pytest.raises(RoutePlanningError, match="does not match"):
        pipeline.run_route(second, document, extension_policy="off")
    result = pipeline.run_route(second, document)
    assert result.validity == "valid"
    assert provider.transforms
    probes = provider.probes
    blocked = pipeline.routes(document, CONVERTED, source=FORMAT, extension_policy=selected)
    assert (
        blocked.blocked[0].remediation[0].summary
        == "extension selection needs a validation profile"
    )
    assert provider.probes == probes


def test_host_target_scoping_applies_to_routes_and_preflight(tmp_path):
    catalog = make_catalog(
        tmp_path,
        other_collection=True,
        host=ExtensionPolicy(
            collections=(KEY,),
            operations="selected",
            operation_ids=(f"{KEY}#area",),
        ),
        selections=(action_selection(PROFILE, "other-check", (OTHER_KEY,)),),
    )
    pipeline, document, _ = setup(catalog)
    profile = CatalogId.parse(PROFILE)
    listing = pipeline.routes(document, CONVERTED, source=FORMAT, profile=profile)
    assert listing.available and not listing.blocked
    blocked = pipeline.routes(
        document,
        CONVERTED,
        source=FORMAT,
        profile=profile,
        extension_policy=ExtensionPolicy(collections=(OTHER_KEY,)),
    )
    assert blocked.blocked and not blocked.available
    assert blocked.blocked[0].remediation
    report = FormulaPreflight(
        catalog, VerifiedResourceStore(ResourceCache(tmp_path / "preflight"))
    ).describe("catalog:demo/formula/f@1")
    assert report.formula == "catalog:demo/formula/f@1"
    assert any(mode.transform_id == TRANSFORM for mode in report.modes)


def test_pipeline_extension_evidence_matches_locks_for_plain_profiles(tmp_path):
    catalog = make_catalog(tmp_path)
    pipeline, document, _ = setup(catalog)
    policy = ExtensionPolicy(collections=(KEY,))
    lock = CatalogLock.create(catalog, FORMULA, transforms=(TRANSFORM,), extension_policy=policy)
    row = json.loads(lock.to_json())["extensions"][0]
    assert row["overlay_sha256"] is None
    rows = _formula_extensions(catalog, resolve_formula(catalog, FORMULA), policy)
    assert rows[0].overlay_sha256 is None
    (route,) = pipeline.routes(
        document,
        RESULT,
        source=FORMAT,
        formula=FORMULA,
        extension_policy=policy,
    ).available
    assert pipeline.run_route(route, document).validity == "valid"


def test_blocked_route_identity_is_canonical_and_selection_errors_are_planning_errors(tmp_path):
    pipeline, document, _ = setup(make_catalog(tmp_path))
    selected = ExtensionPolicy(collections=(KEY,))
    (blocked,) = pipeline.routes(
        document, CONVERTED, source=FORMAT, extension_policy=selected
    ).blocked
    planner = pipeline._planner_required()
    assert (
        planner.route_identity(
            document,
            profile=None,
            steps=blocked.steps,
            target=CONVERTED,
            extension_policy="off",
        )
        == blocked.id
    )
    with pytest.raises(RoutePlanningError, match="validation profile"):
        planner.route_identity(
            document,
            profile=None,
            steps=blocked.steps,
            target=CONVERTED,
            extension_policy=selected,
        )
