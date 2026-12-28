"""Typed route search, ranking, and exact verification."""

from __future__ import annotations

from dataclasses import replace

import pytest

from pyxsd.catalog import Catalog, CatalogResourcePolicy, FileCatalogSource, ProfileRecord
from pyxsd.catalog.cache import ResourceCache
from pyxsd.catalog.overlays import ProfileOverlay
from pyxsd.catalog.records import ActionSpec
from pyxsd.catalog.resources import VerifiedResourceStore
from pyxsd.pipeline import FormatRef, Remediation
from pyxsd.pipeline.formats import FormatRegistry
from pyxsd.pipeline.plans import TransformNode
from pyxsd.pipeline.routes import RoutePlanner, RoutePlanningError, RoutePreferences
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy

UBL = FormatRef("application/xml", catalog_id="catalog:demo/format/ubl@1")
XHTML = FormatRef("application/xhtml+xml", catalog_id="catalog:demo/format/xhtml@1")
PDF = FormatRef("application/pdf", catalog_id="catalog:demo/format/pdf@1")


def transform_id(name):
    return f"catalog:demo/transform/{name}@1"


class Engine:
    def __init__(self, *, available=True, capabilities=("convert",), version="1"):
        self.available = available
        self.capabilities = capabilities
        self.version = version

    def probe(self, context):
        remediation = None if self.available else Remediation("Configure the selected engine.")
        return ProviderProbe(
            context.provider_id,
            self.available,
            frozenset(self.capabilities),
            "test engine",
            self.version,
            {},
            remediation,
        )

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, record, *, resources, context):
        pytest.fail(f"planning attempted to construct {record.id}")


class NoReads(RemoteResourcePolicy):
    def read(self, source, *, base, purpose):
        pytest.fail(f"planning attempted to read {source!r}")


def edge(name, input="ubl", output="pdf", *, provider="main", declarations=""):
    return f"""
[transforms.{name}]
revision = "1"
input = "format/{input}@1"
output = "format/{output}@1"
provider = "provider/{provider}@1"
capability = "convert"
{declarations}
"""


def make_planner(
    tmp_path,
    *transforms,
    policy=None,
    declarations="",
    main_capabilities=("convert", "transform.xslt"),
):
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "pipeline/test_routes/1"
namespace = "demo"
manifest_revision = "1"

[formats.ubl]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["invoice"]

[formats.xhtml]
revision = "1"
representation = "xdm-document"
media_type = "application/xhtml+xml"

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[providers.main]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-main"
capabilities = [{", ".join(repr(capability) for capability in main_capabilities)}]

[providers.alternate]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-alternate"
capabilities = ["convert"]

[resources.schema]
revision = "1"
path = "invoice.xsd"
media_type = "application/xml"
sha256 = "332c45d755a4604c22906f9680016bfce96f8ad1c25004ed35f9488eb0c9e087"

[schemas.invoice]
revision = "1"
language = "xsd"
resource = "resource/schema@1"
"""
        + declarations
        + "".join(transforms),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    providers.register(
        catalog.get("catalog:demo/provider/main@1"),
        lambda: Engine(capabilities=("convert", "transform.xslt")),
    )
    providers.register(
        catalog.get("catalog:demo/provider/alternate@1"),
        lambda: Engine(capabilities=("convert",)),
    )
    return RoutePlanner(
        catalog,
        providers=providers,
        resource_policy=CatalogResourcePolicy(
            catalog,
            NoReads() if policy is None else policy,
            store=VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
        ),
    )


def profile(*actions, input="ubl"):
    record = ProfileRecord(
        "demo",
        "invoice",
        "1",
        source_format=f"format/{input}@1",
        actions=actions,
    )
    return ProfileOverlay(str(record.id), (), overlay_id="invoice-rules").apply(record)


INVOICE_CHECK = ActionSpec("check-invoice", "validate", {"schema": "schema/invoice@1"})
INVOICE_BINDING = ActionSpec(
    "bind-invoice",
    "bind",
    {"from": "check-invoice", "name": "invoice"},
)
PORTS = 'required_bindings = ["invoice"]\nsettings = { required_views = ["check-invoice"] }'


def names(candidate):
    return [step.transform_id.name for step in candidate.steps]


def test_fidelity_and_loss_outrank_directness(tmp_path, source_document):
    planner = make_planner(
        tmp_path,
        edge("direct-pdf", declarations='fidelity = "rendering"\nloss = "layout"'),
        edge("xrechnung-xhtml", output="xhtml", declarations='fidelity = "lossless"'),
        edge("xhtml-pdf", input="xhtml", declarations='fidelity = "faithful"'),
    )
    results = planner.routes(
        source_document,
        PDF,
        source=UBL,
        profile=profile(),
        preferences=RoutePreferences(accepted_loss={"layout"}),
    )
    chain, direct = results.available
    assert names(chain) == ["xrechnung-xhtml", "xhtml-pdf"]
    assert names(direct) == ["direct-pdf"]
    assert chain.fidelity_rank == 3
    assert direct.fidelity_rank == 2
    assert chain.steps[0].output_format == chain.steps[1].input_format
    assert chain.steps[0].output_format.catalog_id == XHTML.catalog_id
    assert direct.steps[0].output_format.catalog_id == PDF.catalog_id
    assert results.blocked == ()


def test_profile_inserts_named_ports_and_auto_gate(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("render", declarations=PORTS))
    result = planner.routes(
        source_document,
        PDF,
        source=UBL,
        profile=profile(INVOICE_CHECK, INVOICE_BINDING),
    ).available[0]
    terminal = result.plan.nodes[result.plan.terminal]
    assert isinstance(terminal, TransformNode)
    assert terminal.bindings == ("bind-invoice",)
    assert terminal.views == ("check-invoice",)
    assert terminal.gates == result.gates
    assert [result.plan.nodes[gate].action for gate in result.gates] == ["check-invoice"]
    assert result.steps[0].required_bindings == ("invoice",)
    assert result.steps[0].required_views == ("check-invoice",)


def test_missing_ports_block_only_the_edge_that_needs_them(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("render", declarations=PORTS), edge("plain"))
    routes = planner.routes(source_document, PDF, source=UBL)
    (available,) = routes.available
    (blocked,) = routes.blocked
    assert names(available) == ["plain"]
    assert names(blocked) == ["render"]
    assert "invoice" in blocked.remediation[0].summary
    assert "check-invoice" in blocked.remediation[0].summary
    assert isinstance(blocked.plan.nodes[blocked.plan.terminal], TransformNode)


def test_loss_preference_and_limits(tmp_path, source_document):
    planner = make_planner(
        tmp_path,
        edge("direct", declarations='fidelity = "lossless"\nloss = "layout, color, layout"'),
        edge("markup", output="xhtml", declarations='cost = 1\nfidelity = "lossless"'),
        edge("convert", input="xhtml", declarations='cost = 2\nfidelity = "lossless"'),
    )
    routes = planner.routes(source_document, PDF, source=UBL)
    assert names(routes.available[0]) == ["markup", "convert"]
    (blocked,) = routes.blocked
    assert blocked.loss == ("color", "layout")
    assert all(tag in blocked.remediation[0].summary for tag in blocked.loss)
    accepted = RoutePreferences(accepted_loss={"layout", "color"})
    ranked = planner.routes(source_document, PDF, source=UBL, preferences=accepted)
    assert names(ranked.available[0]) == ["markup", "convert"]
    bounded = planner.routes(
        source_document,
        PDF,
        source=UBL,
        preferences=replace(accepted, max_cost=1, max_steps=1),
    )
    assert names(bounded.available[0]) == ["direct"]
    (chain,) = bounded.blocked
    assert chain.total_cost == 3
    assert {item.configuration_keys for item in chain.remediation} == {
        ("max_steps",),
        ("max_cost",),
    }
    assert chain.id == ranked.available[0].id


def test_preferences_cost_step_count_and_stable_ties(tmp_path, source_document):
    planner = make_planner(
        tmp_path,
        edge("a", declarations='fidelity = "faithful"\ncost = 2'),
        edge("b", declarations='fidelity = "faithful"\ncost = 2'),
        edge("expensive", declarations='fidelity = "faithful"\ncost = 4'),
        edge("preferred", provider="alternate", declarations='fidelity = "lossy"'),
        edge("markup", output="xhtml", declarations='fidelity = "faithful"'),
        edge("pdf", input="xhtml", declarations='fidelity = "faithful"'),
    )
    result = planner.routes(source_document, PDF, source=UBL)
    first, second, chain, expensive, preferred = result.available
    assert {names(first)[0], names(second)[0]} == {"a", "b"}
    assert first.id < second.id
    assert names(chain) == ["markup", "pdf"]
    assert names(expensive) == ["expensive"]
    assert names(preferred) == ["preferred"]
    for preferences in (
        RoutePreferences(preferred_transforms=(transform_id("preferred"),)),
        RoutePreferences(preferred_providers=("catalog:demo/provider/alternate@1",)),
    ):
        ranked = planner.routes(source_document, PDF, source=UBL, preferences=preferences)
        assert names(ranked.available[0]) == ["preferred"]


def test_cycles_are_suppressed_per_path_and_budget_fails_explicitly(tmp_path, source_document):
    planner = make_planner(
        tmp_path,
        edge("self", output="ubl"),
        edge("return", input="xhtml", output="ubl"),
        edge("a", output="xhtml"),
        edge("b", output="xhtml"),
        edge("end", input="xhtml"),
    )
    routes = planner.routes(source_document, PDF, source=UBL)
    assert {tuple(names(route)) for route in routes.available} == {("a", "end"), ("b", "end")}
    assert routes.blocked == ()
    with pytest.raises(RoutePlanningError) as caught:
        planner.routes(
            source_document,
            PDF,
            source=UBL,
            preferences=RoutePreferences(max_expansions=1),
        )
    assert caught.value.code == "route-search-limit"
    assert caught.value.remediation.configuration_keys == ("max_expansions",)


@pytest.mark.parametrize(
    "limit, kept, omitted",
    [(1, (1, 0), (1, 2)), (3, (2, 1), (0, 1)), (None, (2, 2), (0, 0))],
)
def test_route_cap_counts_each_status(tmp_path, source_document, limit, kept, omitted):
    planner = make_planner(
        tmp_path,
        edge("a"),
        edge("b"),
        edge("c", declarations='loss = "color"'),
        edge("d", declarations='loss = "size"'),
    )
    routes = planner.routes(
        source_document,
        PDF,
        source=UBL,
        preferences=RoutePreferences(max_routes=limit),
    )
    assert (len(routes.available), len(routes.blocked)) == kept
    assert (routes.omitted_available, routes.omitted_blocked) == omitted


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_route_cap_requires_a_positive_integer_or_none(limit):
    with pytest.raises(ValueError, match="max_routes must be a positive integer or None"):
        RoutePreferences(max_routes=limit)


@pytest.mark.parametrize("budget", ["max_steps", "max_cost"])
def test_pruning_keeps_completed_budget_diagnostics(tmp_path, source_document, budget):
    planner = make_planner(
        tmp_path,
        edge("a-direct"),
        edge("b-enter", output="xhtml"),
        edge("c-finish", input="xhtml"),
        edge("d-zero-cost", input="xhtml", declarations="cost = 0"),
        edge("e-next", input="xhtml", output="middle"),
        edge("f-tail", input="middle"),
        declarations="""
[formats.middle]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.middle+xml"
""",
    )
    routes = planner.routes(
        source_document,
        PDF,
        source=UBL,
        preferences=RoutePreferences(max_expansions=5, **{budget: 1}),
    )
    available = {tuple(names(route)) for route in routes.available}
    blocked = {tuple(names(route)): route for route in routes.blocked}
    assert available == (
        {("a-direct",), ("b-enter", "d-zero-cost")} if budget == "max_cost" else {("a-direct",)}
    )
    assert set(blocked) == (
        {("b-enter", "c-finish")}
        if budget == "max_cost"
        else {("b-enter", "c-finish"), ("b-enter", "d-zero-cost")}
    )
    for candidate in blocked.values():
        assert candidate.eligibility == "ineligible"
        assert [item.configuration_keys for item in candidate.structural_remediation] == [(budget,)]


def test_exact_verifies_named_edges_and_same_gates(tmp_path, source_document):
    planner = make_planner(
        tmp_path,
        edge("direct", declarations=PORTS),
        edge("to-html", output="xhtml"),
        edge("to-pdf", input="xhtml"),
        edge("other"),
    )
    selected = FormatRegistry().inspect(source_document, source_format=UBL).formats.selected
    selected_profile = profile(INVOICE_CHECK, INVOICE_BINDING)
    alternatives = planner.routes(source_document, PDF, source=selected, profile=selected_profile)
    for chain in (("direct",), ("to-html", "to-pdf")):
        exact = planner.exact(
            tuple(map(transform_id, chain)),
            source=selected,
            document=source_document,
            profile=selected_profile,
            preferences=RoutePreferences(max_expansions=1),
        )
        generic = next(route for route in alternatives.available if names(route) == list(chain))
        assert names(exact) == list(chain)
        assert exact.id == generic.id
        assert exact.gates == generic.gates
        assert exact.probes == generic.probes
        assert exact.plan.identity == generic.plan.identity
    assert exact.gates


@pytest.mark.parametrize(
    "chain, detail",
    [
        ((), "at least one"),
        (("to-pdf", "to-html"), "format"),
        (("direct", "to-pdf"), "format"),
        (("needs-ports",), "binding"),
        (("unknown",), "resolve"),
    ],
)
def test_exact_rejects_invalid_chains(tmp_path, source_document, chain, detail):
    planner = make_planner(
        tmp_path,
        edge("direct"),
        edge("to-html", output="xhtml"),
        edge("to-pdf", input="xhtml"),
        edge("needs-ports", declarations=PORTS),
    )
    with pytest.raises(RoutePlanningError, match=detail) as caught:
        planner.exact(tuple(map(transform_id, chain)), source=UBL, document=source_document)
    assert caught.value.code == "transform-chain-invalid"


@pytest.mark.parametrize("declaration", ['fidelity = "indeterminate"', "cost = 1.25"])
def test_unknown_fidelity_and_fractional_cost_are_definition_errors(
    tmp_path,
    source_document,
    declaration,
):
    planner = make_planner(tmp_path, edge("bad", declarations=declaration))
    with pytest.raises(RoutePlanningError) as caught:
        planner.routes(source_document, PDF, source=UBL)
    assert caught.value.code == "route-definition-invalid"


def test_incompatible_profile_is_a_structured_block(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("direct"))
    incompatible = profile(INVOICE_CHECK, input="xhtml")
    routes = planner.routes(source_document, PDF, source=UBL, profile=incompatible)
    assert not routes.available
    assert "profile input" in routes.blocked[0].remediation[0].summary
    with pytest.raises(RoutePlanningError, match="profile input") as caught:
        planner.exact(
            (transform_id("direct"),),
            source=UBL,
            document=source_document,
            profile=incompatible,
        )
    assert caught.value.code == "transform-chain-invalid"


def test_source_argument_forms(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("direct"))
    candidate = FormatRegistry().inspect(source_document, source_format=UBL).formats.candidates[0]
    by_candidate = planner.routes(source_document, PDF, source=candidate)
    assert names(by_candidate.available[0]) == ["direct"]
    with pytest.raises(TypeError):
        planner.routes(source_document, PDF, source=object())


def test_preferences_reject_invalid_budgets():
    with pytest.raises(ValueError, match="max_steps"):
        RoutePreferences(max_steps=-1)
    with pytest.raises(ValueError, match="max_cost"):
        RoutePreferences(max_cost=1.5)


@pytest.mark.parametrize(
    "declarations",
    [
        'settings = { required_views = "check-invoice" }',
        "settings = { required_views = [1] }",
        "settings = { require_valid = 1 }",
        'settings = { require_valid = "missing-action" }',
    ],
)
def test_malformed_transform_settings_are_definition_errors(
    tmp_path, source_document, declarations
):
    planner = make_planner(tmp_path, edge("bad", declarations=declarations))
    with pytest.raises(RoutePlanningError) as caught:
        planner.routes(source_document, PDF, source=UBL)
    assert caught.value.code == "route-definition-invalid"


def test_unspecified_fidelity_and_empty_loss_tags(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("plain"), edge("tagged", declarations='loss = "layout,"'))
    routes = planner.routes(source_document, PDF, source=UBL)
    (plain,) = routes.available
    assert plain.steps[0].fidelity == "unspecified"
    assert plain.fidelity_rank == 0
    (blocked,) = routes.blocked
    assert blocked.loss == ("layout",)


def test_require_valid_settings_control_profile_gates(tmp_path, source_document):
    selected_profile = profile(INVOICE_CHECK, INVOICE_BINDING)
    planner = make_planner(
        tmp_path,
        edge("named", declarations='settings = { require_valid = "check-invoice" }'),
        edge("off", declarations="settings = { require_valid = false }"),
    )
    routes = planner.routes(source_document, PDF, source=UBL, profile=selected_profile)
    by_name = {names(route)[0]: route for route in routes.available}
    assert [by_name["named"].plan.nodes[gate].action for gate in by_name["named"].gates] == [
        "check-invoice"
    ]
    assert by_name["off"].gates == ()


def test_exact_accepts_catalog_refs_and_ids(tmp_path, source_document):
    from pyxsd.catalog.ids import CatalogId, CatalogRef

    planner = make_planner(tmp_path, edge("direct"))
    for supplied in (
        CatalogRef.parse(transform_id("direct")),
        CatalogId.parse(transform_id("direct")),
    ):
        exact = planner.exact((supplied,), source=UBL, document=source_document)
        assert names(exact) == ["direct"]
    with pytest.raises(RoutePlanningError, match="resolve") as caught:
        planner.exact(
            (CatalogRef.parse("catalog:demo/transform/direct"),),
            source=UBL,
            document=source_document,
        )
    assert caught.value.code == "transform-chain-invalid"
    with pytest.raises(RoutePlanningError, match="resolve"):
        planner.exact(("not-a-catalog-id",), source=UBL, document=source_document)
    with pytest.raises(TypeError):
        planner.exact((object(),), source=UBL, document=source_document)


def test_source_without_catalog_id_uses_field_compatibility(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("direct"))
    uncatalogued = FormatRef("application/xml", representation="xdm-document")
    routes = planner.routes(source_document, PDF, source=uncatalogued)
    assert names(routes.available[0]) == ["direct"]
    other = planner.routes(
        source_document, PDF, source=FormatRef("text/plain", representation="xdm-document")
    )
    assert not other.available and not other.blocked


def test_profile_record_without_overlay_is_accepted(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("render", declarations=PORTS))
    record = ProfileRecord(
        "demo",
        "invoice",
        "1",
        source_format="format/ubl@1",
        actions=(INVOICE_CHECK, INVOICE_BINDING),
    )
    routes = planner.routes(source_document, PDF, source=UBL, profile=record)
    assert routes.available[0].gates


def test_document_format_mismatch_blocks_profile_compilation(tmp_path, source_document):
    from pyxsd.pipeline import PipelineDocument

    planner = make_planner(tmp_path, edge("direct"))
    mismatched = PipelineDocument(source_document.xdm, XHTML, provenance=source_document.provenance)
    routes = planner.routes(
        mismatched, PDF, source=UBL, profile=profile(INVOICE_CHECK, INVOICE_BINDING)
    )
    assert not routes.available
    assert "profile input" in routes.blocked[0].remediation[0].summary


def test_format_record_without_media_type_uses_octet_stream(tmp_path, source_document):
    planner = make_planner(
        tmp_path,
        edge("raw", output="raw"),
        declarations="""
[formats.raw]
revision = "1"
representation = "binary"
""",
    )
    target = FormatRef("application/octet-stream", catalog_id="catalog:demo/format/raw@1")
    routes = planner.routes(source_document, target, source=UBL)
    assert routes.available[0].steps[0].output_format.media_type == "application/octet-stream"


def test_planner_defaults_without_registries(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("direct"))
    bare = RoutePlanner(planner.catalog)
    routes = bare.routes(source_document, PDF, source=UBL)
    assert not routes.available
    assert routes.blocked
    with pytest.raises(TypeError):
        bare.routes(source_document, PDF, source=UBL, profile=object())


def test_missing_binding_only_and_view_only_are_named(tmp_path, source_document):
    from pyxsd.catalog.records import ActionSpec

    planner = make_planner(
        tmp_path,
        edge("needs-binding", declarations='required_bindings = ["invoice"]'),
        edge("needs-view", declarations='settings = { required_views = ["check-invoice"] }'),
    )
    routes = planner.routes(source_document, PDF, source=UBL)
    summaries = {names(route)[0]: route.remediation[0].summary for route in routes.blocked}
    assert "bindings: invoice" in summaries["needs-binding"]
    assert "views: check-invoice" in summaries["needs-view"]
    assert "bindings" not in summaries["needs-view"]
    with pytest.raises(RoutePlanningError, match="binding") as caught:
        planner.exact((transform_id("needs-binding"),), source=UBL, document=source_document)
    assert caught.value.code == "transform-chain-invalid"
    with pytest.raises(RoutePlanningError, match="view"):
        planner.exact((transform_id("needs-view"),), source=UBL, document=source_document)
    grouped_profile = profile(
        ActionSpec(
            "review",
            "group",
            {"mode": "all", "actions": (INVOICE_CHECK,)},
        )
    )
    grouped_planner = make_planner(
        tmp_path,
        edge("grouped", declarations='settings = { require_valid = "check-invoice" }'),
    )
    with pytest.raises(RoutePlanningError) as caught:
        grouped_planner.routes(source_document, PDF, source=UBL, profile=grouped_profile)
    assert caught.value.code == "route-definition-invalid"


def test_profile_representation_and_unresolved_input_are_blocks(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("direct"))
    binary_source = FormatRef("application/xml", catalog_id=UBL.catalog_id, representation="binary")
    routes = planner.routes(source_document, PDF, source=binary_source, profile=profile())
    assert "profile input" in routes.blocked[0].remediation[0].summary
    absent = profile(input="absent")
    routes = planner.routes(source_document, PDF, source=UBL, profile=absent)
    assert "profile input" in routes.blocked[0].remediation[0].summary


def test_binary_document_has_no_association_pis(tmp_path):
    from pyxsd.pipeline import DocumentProvenance, PipelineDocument, SourceRef
    from pyxsd.xdm import as_xdm

    planner = make_planner(tmp_path, edge("to-ubl", input="pdf", output="ubl"))
    binary = PipelineDocument(
        as_xdm(b"%PDF-1.7 fake"),
        FormatRef("application/pdf", representation="binary"),
        provenance=DocumentProvenance(SourceRef("invoice.pdf")),
    )
    source = FormatRef("application/pdf", representation="binary")
    routes = planner.routes(binary, UBL, source=source)
    assert routes.available[0].steps[0].transform_id.name == "to-ubl"


def test_generated_step_ids_avoid_profile_node_collisions(tmp_path, source_document):
    from pyxsd.catalog.records import ActionSpec

    planner = make_planner(tmp_path, edge("direct"))
    colliding = profile(ActionSpec("route.transform.0", "validate", {"schema": "schema/invoice@1"}))
    routes = planner.routes(source_document, PDF, source=UBL, profile=colliding)
    assert routes.available[0].plan.terminal.startswith("_")


def test_optional_profile_validation_is_not_an_auto_gate(tmp_path, source_document):
    from pyxsd.catalog.records import ActionSpec

    planner = make_planner(tmp_path, edge("direct"))
    optional = ActionSpec(
        "optional-check", "validate", {"schema": "schema/invoice@1", "required": False}
    )
    binding = ActionSpec("bind-invoice", "bind", {"from": "optional-check", "name": "invoice"})
    routes = planner.routes(source_document, PDF, source=UBL, profile=profile(optional, binding))
    (route,) = routes.available
    assert route.gates == ()


def test_duplicate_required_ports_are_inserted_once(tmp_path, source_document):
    planner = make_planner(
        tmp_path,
        edge(
            "render",
            declarations=(
                'required_bindings = ["invoice", "invoice"]\n'
                'settings = { required_views = ["check-invoice", "check-invoice"] }'
            ),
        ),
    )
    routes = planner.routes(
        source_document, PDF, source=UBL, profile=profile(INVOICE_CHECK, INVOICE_BINDING)
    )
    terminal = routes.available[0].plan.nodes[routes.available[0].plan.terminal]
    assert terminal.bindings == ("bind-invoice",)
    assert terminal.views == ("check-invoice",)


def test_unreachable_malformed_transform_does_not_block_planning(tmp_path, source_document):
    planner = make_planner(
        tmp_path,
        edge("direct"),
        edge("bad-cost", input="xhtml", declarations="cost = 1.25"),
        edge("bad-fidelity", input="xhtml", declarations='fidelity = "indeterminate"'),
    )
    routes = planner.routes(source_document, PDF, source=UBL)
    assert names(routes.available[0]) == ["direct"]
    with pytest.raises(RoutePlanningError) as caught:
        planner.routes(source_document, PDF, source=XHTML)
    assert caught.value.code == "route-definition-invalid"


def test_repeated_provider_remediation_is_reported_once(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("to-html", output="xhtml"), edge("to-pdf", input="xhtml"))
    provider = planner.catalog.get("catalog:demo/provider/main@1")
    planner.providers.register(
        provider,
        lambda: Engine(available=False, capabilities=("convert", "transform.xslt")),
    )
    routes = planner.routes(source_document, PDF, source=UBL)
    (blocked,) = routes.blocked
    assert [item.summary for item in blocked.remediation] == ["Configure the selected engine."]
