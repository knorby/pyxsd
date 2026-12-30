"""Formula-constrained discovery over the neutral format graph."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest
from tests.catalog.test_formula_records import FIXTURES, fixture_catalog, ref
from tests.catalog.test_lock import _resource_view
from tests.test_remote_policy import FakeTransport, Resolver, response

from pyxsd import ExtensionPolicy
from pyxsd.catalog import (
    Catalog,
    CatalogConflict,
    CatalogDefinitionError,
    CatalogLock,
    CatalogLockError,
    CatalogResourcePolicy,
    CatalogSettings,
    FetchMode,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.pipeline import (
    DocumentProvenance,
    FileDestination,
    FormatRef,
    GateNode,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    Remediation,
    SourceRef,
    TransformNode,
    ValidateNode,
)
from pyxsd.pipeline.presentation import present_routes
from pyxsd.pipeline.routes import RouteCandidate, RoutePlanningError, RoutePreferences
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xdm.nodes import XdmDocument

BAR = ref("format", "bar-xml")
FOO = ref("format", "foo")
FOO_HTML = ref("format", "foo-html")
STYLE = ref("resource", "stylesheet")
A_TEMPLATE = ref("resource", "a-template")
FORMULA = ref("formula", "bar-to-foo")
DIRECT = ref("transform", "bar-to-foo-direct")
ALTERNATE = ref("transform", "bar-to-foo-alternate")
VIA_BAR_HTML = ref("transform", "bar-to-html")
VIA_HTML_FOO = ref("transform", "html-to-foo")
DIRECT_CLI = ref("requirement", "cli-enabled")
ALTERNATE_ON = ref("requirement", "alternate-enabled")
ENABLE_CLI = "PYXSD_TEST_FORMULA_CLI"
ENABLE_ALT = "PYXSD_TEST_FORMULA_ALT"
XML = '<bar xmlns="urn:demo:bar"><id>one</id><value>2</value></bar>'
ASSET = b"formula asset"
SOURCE = FormatRef("application/xml", catalog_id=BAR, representation="xdm-document")
TARGET = FormatRef("application/vnd.demo.foo+xml", catalog_id=FOO, representation="xdm-document")
HTML = FormatRef(
    "application/vnd.demo.foo-html+xml", catalog_id=FOO_HTML, representation="xdm-document"
)
Calls = list[tuple[str, str | None, dict[str, bytes]]]

BAR_XSD = (FIXTURES / "bar.xsd").read_bytes()
STYLESHEET = (FIXTURES / "bar-to-foo.xsl").read_bytes()
A_TEMPLATE_BYTES = (FIXTURES / "a-template.xsl").read_bytes()
ASSET_SHA = sha256(ASSET).hexdigest()

CATALOG = f"""
catalog_version = 1
manifest_id = "pipeline/test_formula_routes/1"
namespace = "demo"
manifest_revision = "1"

[resources.bar-xsd]
revision = "1"
path = "bar.xsd"
sha256 = "{sha256(BAR_XSD).hexdigest()}"
media_type = "application/xml"

[resources.stylesheet]
revision = "1"
path = "bar-to-foo.xsl"
sha256 = "{sha256(STYLESHEET).hexdigest()}"
media_type = "application/xslt+xml"

[resources.a-template]
revision = "1"
path = "a-template.xsl"
sha256 = "{sha256(A_TEMPLATE_BYTES).hexdigest()}"
media_type = "application/xslt+xml"

[resources.asset]
revision = "1"
path = "asset.txt"
sha256 = "{ASSET_SHA}"
media_type = "text/plain"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["bar"]

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"
root_local_names = ["foo"]

[formats.foo-html]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo-html+xml"

[schemas.bar-schema]
revision = "1"
language = "xsd"
resource = "resource/bar-xsd@1"
namespaces = ["urn:demo:bar"]

[profiles.bar-profile]
revision = "1"
source_format = "format/bar-xml@1"
actions = [
  {{ id = "check-bar", kind = "validate", schema = "schema/bar-schema@1" }},
  {{ id = "bind-bar", kind = "bind", from = "check-bar", name = "bar" }},
]
bindings = ["bar"]

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[transforms.bar-to-foo-direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
settings = {{ stylesheet = "resource/stylesheet@1" }}
resources = {{ stylesheet = "resource/stylesheet@1" }}
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [
  {{ transport = "in-process", requirements = [] }},
  {{ transport = "cli", requirements = ["requirement/cli-enabled@1"] }},
]

[transforms.bar-to-foo-alternate]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [
  {{ transport = "in-process", requirements = ["requirement/alternate-enabled@1"] }},
]

[transforms.bar-to-html]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "render"
required_bindings = ["bar"]
settings = {{ styles = "resource/a-template@1", title = "Bar", count = 3 }}
guarantees = ["keeps-bar-ids"]
modes = [{{ transport = "in-process", requirements = [] }}]

[transforms.html-to-foo]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
guarantees = ["keeps-values"]
modes = [
  {{ transport = "in-process", requirements = [] }},
  {{ transport = "cli", requirements = ["requirement/cli-enabled@1"] }},
]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/bar-profile@1"
required_bindings = ["bar"]
guarantees = ["keeps-bar-ids", "keeps-values"]

[formulas.bar-to-foo.resources]
stylesheet = "resource/stylesheet@1"

[requirements.cli-enabled]
revision = "1"
layer = "non-python"
kind = "service"
requires = {{ configuration_key = "{ENABLE_CLI}" }}
setup = {{ summary = "Configure the CLI fixture." }}

[requirements.alternate-enabled]
revision = "1"
layer = "non-python"
kind = "service"
requires = {{ configuration_key = "{ENABLE_ALT}" }}
setup = {{ summary = "Configure the alternate fixture." }}
"""


class Converter:
    adapter_id = "test.foo"

    def __init__(
        self,
        calls: Calls,
        *,
        available=True,
        in_process=True,
        transports=None,
        fail=False,
        transport_error=False,
    ):
        self.calls = calls
        self.available = available
        self.in_process = in_process
        self.transports = transports
        self.fail = fail
        self.transport_error = transport_error

    def probe(self, context):
        return ProviderProbe(
            context.provider_id,
            self.available,
            frozenset({"convert", "render"}),
            "test",
            "1",
            {},
            None if self.available else Remediation("Restore the fixture provider."),
        )

    def supports_transport(self, transport, policy, context=None):
        if self.transport_error:
            raise RuntimeError("broken transport probe")
        if self.transports is not None:
            return transport in self.transports
        return transport == "cli" or (transport == "in-process" and self.in_process)

    def transform(self, record, *, resources, context):
        self.calls.append(
            (
                str(record.id),
                context.transport,
                {name: view.read_bytes() for name, view in resources.items()},
            )
        )
        if self.fail:
            raise RuntimeError("conversion failed")
        output_format = context.output_format

        def convert(input, run):
            return input.document.replace_xdm(
                (XdmDocument.parse(b"<foo/>"),),
                action_id=run.action_id,
                format=output_format,
            )

        return SimpleNamespace(adapter_id=self.adapter_id, transform=convert)


def formula_files(manifest=CATALOG):
    return {
        "catalog.toml": manifest,
        "bar.xsd": BAR_XSD,
        "bar-to-foo.xsl": STYLESHEET,
        "a-template.xsl": A_TEMPLATE_BYTES,
        "asset.txt": ASSET,
    }


def registry(catalog, adapter):
    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    providers.register(catalog.get(ref("provider", "demo")), lambda: adapter)
    return providers


def build_scene(
    tmp_path,
    monkeypatch,
    *,
    manifest=CATALOG,
    adapter=None,
    files=None,
    options=None,
    document_xml=XML,
    policy=None,
):
    monkeypatch.delenv(ENABLE_ALT, raising=False)
    monkeypatch.delenv(ENABLE_CLI, raising=False)
    content = formula_files(manifest)
    if files:
        content.update(files)
    for name, data in content.items():
        path = tmp_path / name
        if data is None:
            if path.exists():
                path.unlink()
            continue
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)
    catalog = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    calls: Calls = []
    converter = Converter(calls) if adapter is None else adapter
    providers = registry(catalog, converter)
    pipeline_options = {} if options is None else options
    pipeline = Pipeline(
        catalog=catalog,
        providers=providers,
        resource_policy=policy,
        **pipeline_options,
    )
    document = PipelineDocument(
        (XdmDocument.parse(document_xml.encode()),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef("input.xml", sha256=sha256(document_xml.encode()).hexdigest())
        ),
    )
    return SimpleNamespace(
        pipeline=pipeline,
        document=document,
        catalog=catalog,
        providers=providers,
        converter=converter,
        calls=calls,
        source=SOURCE,
        target=TARGET,
    )


@pytest.fixture
def scene(tmp_path, monkeypatch):
    return build_scene(tmp_path, monkeypatch)


def routes(scene, **kwargs):
    return scene.pipeline.routes(scene.document, scene.target, source=scene.source, **kwargs)


def load_manifest(scene, tmp_path, manifest, **kwargs):
    updated = build_scene(tmp_path, kwargs.pop("monkeypatch"), manifest=manifest, **kwargs)
    scene.pipeline = updated.pipeline
    scene.catalog = updated.catalog
    scene.providers = updated.providers
    scene.converter = updated.converter
    scene.calls = updated.calls
    return updated.catalog


def chains(result):
    return {tuple(step.transform_id.name for step in route.steps) for route in result.available}


def preservation_manifest(*, normalizing=None, require=True, properties='["lexical-values"]'):
    manifest = CATALOG
    for name in ("bar-to-foo-direct", "bar-to-foo-alternate", "bar-to-html", "html-to-foo"):
        if name != normalizing:
            header = f"[transforms.{name}]\n"
            manifest = manifest.replace(header, f"{header}preserves = {properties}\n")
    if require:
        header = "[formulas.bar-to-foo]\n"
        manifest = manifest.replace(header, f'{header}preserves = ["lexical-values"]\n')
    return manifest


@pytest.mark.parametrize(
    ("normalizing", "blocked_path"),
    [
        (None, None),
        ("bar-to-foo-direct", ("bar-to-foo-direct",)),
        ("bar-to-html", ("bar-to-html", "html-to-foo")),
        ("html-to-foo", ("bar-to-html", "html-to-foo")),
    ],
)
def test_formula_requires_every_edge_to_preserve_values(
    tmp_path, monkeypatch, normalizing, blocked_path
):
    scene = build_scene(
        tmp_path, monkeypatch, manifest=preservation_manifest(normalizing=normalizing)
    )
    result = routes(scene, formula=FORMULA)
    assert chains(result) == {
        ("bar-to-foo-direct",),
        ("bar-to-html", "html-to-foo"),
    } - {blocked_path}
    if blocked_path is not None:
        blocked = route_for_chain(result, blocked_path)
        reason = f"transform {ref('transform', normalizing)} does not preserve lexical-values"
        assert blocked.eligibility == "ineligible"
        assert blocked.status == "blocked"
        assert [item.summary for item in blocked.structural_remediation] == [reason]
        assert [item.summary for item in blocked.remediation] == [reason]
    assert all(route.eligibility == "eligible" for route in result.available)
    assert all(route.structural_remediation == () for route in result.available)


def test_route_identity_covers_formula_and_transform_preservation(tmp_path, monkeypatch):
    def identity(manifest):
        scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
        return route_for(routes(scene, formula=FORMULA), "bar-to-foo-direct").id

    constrained = identity(preservation_manifest())
    assert identity(preservation_manifest(require=False)) != constrained
    assert identity(preservation_manifest(properties='["lexical-values", "layout"]')) != constrained


def route_for(result, name):
    return route_for_chain(result, (name,))


def route_for_chain(result, chain):
    return next(
        route
        for route in (*result.available, *result.blocked)
        if tuple(step.transform_id.name for step in route.steps) == chain
    )


# -- structural eligibility versus local readiness -----------------------------------


def test_structural_eligibility_is_separate_from_local_readiness(tmp_path, monkeypatch):
    scene = build_scene(
        tmp_path, monkeypatch, manifest=preservation_manifest(normalizing="bar-to-foo-direct")
    )
    scene.converter.available = False
    result = routes(scene, formula=FORMULA)
    normalizing = route_for(result, "bar-to-foo-direct")
    missing_provider = route_for_chain(result, ("bar-to-html", "html-to-foo"))
    reason = f"transform {DIRECT} does not preserve lexical-values"
    assert normalizing.eligibility == "ineligible"
    assert normalizing.status == "blocked"
    assert [item.summary for item in normalizing.structural_remediation] == [reason]
    assert normalizing.remediation == normalizing.structural_remediation
    # A structural deficit is established without consulting the provider.
    assert normalizing.probes == ()
    assert missing_provider.eligibility == "eligible"
    assert missing_provider.status == "blocked"
    assert missing_provider.structural_remediation == ()
    assert "Restore the fixture provider." in missing_provider.remediation[0].summary
    assert missing_provider.probes
    presented = {item.id: item for item in present_routes(result).blocked}
    assert presented[normalizing.id].eligibility == "ineligible"
    assert [item.summary for item in presented[normalizing.id].structural_remediation] == [reason]
    assert presented[missing_provider.id].eligibility == "eligible"
    assert presented[missing_provider.id].structural_remediation == ()
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(normalizing, scene.document)
    assert caught.value.code == "route-blocked"
    assert caught.value._requires_trusted is False
    assert reason in caught.value.remediation.summary
    assert not scene.calls


def test_ineligible_routes_skip_local_readiness_without_hiding_invalid_records(
    tmp_path, monkeypatch
):
    missing_binding = preservation_manifest(normalizing="bar-to-foo-direct").replace(
        'required_bindings = ["bar"]\nguarantees = ["keeps-bar-ids", "keeps-values"]\n'
        "\n[formulas.bar-to-foo.resources]",
        'required_bindings = ["bar", "invoice"]\nguarantees = ["keeps-bar-ids", "keeps-values"]\n'
        "\n[formulas.bar-to-foo.resources]",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=missing_binding)
    scene.converter.available = False
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    assert all(route.eligibility == "ineligible" for route in result.blocked)
    assert all(route.probes == () for route in result.blocked)
    assert all(
        any(
            "missing required bindings: invoice" in item.summary
            for item in route.structural_remediation
        )
        for route in result.blocked
    )
    assert not any(
        "Restore the fixture provider." in item.summary
        for route in result.blocked
        for item in route.remediation
    )
    # A reachable malformed record is a planning error, never ineligibility.
    malformed = preservation_manifest(normalizing="bar-to-foo-direct").replace(
        "[transforms.bar-to-html]\n",
        '[transforms.bar-to-html]\nfidelity = "bogus"\n',
    )
    assert "fidelity" in malformed
    scene = build_scene(tmp_path, monkeypatch, manifest=malformed)
    with pytest.raises(RoutePlanningError) as caught:
        routes(scene, formula=FORMULA)
    assert caught.value.code == "route-definition-invalid"
    assert not scene.calls


def test_loss_policy_and_route_constraints_are_structural_eligibility(tmp_path, monkeypatch):
    manifest = CATALOG.replace(
        '[transforms.bar-to-html]\nrevision = "1"\n',
        '[transforms.bar-to-html]\nrevision = "1"\nloss = "style"\n',
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    profile = scene.catalog.get(ref("profile", "bar-profile"))

    def ordinary(**kwargs):
        return routes(scene, profile=profile, **kwargs)

    indirect = ("bar-to-html", "html-to-foo")
    lossy = route_for_chain(ordinary(), indirect)
    assert lossy.eligibility == "ineligible"
    assert lossy.status == "blocked"
    assert [item.summary for item in lossy.structural_remediation] == [
        "route declares unaccepted loss: style"
    ]
    assert lossy.probes == ()
    assert route_for(ordinary(), "bar-to-foo-direct").eligibility == "eligible"
    accepted = ordinary(preferences=RoutePreferences(accepted_loss=frozenset({"style"})))
    assert route_for_chain(accepted, indirect).eligibility == "eligible"
    over_budget = route_for_chain(ordinary(preferences=RoutePreferences(max_steps=1)), indirect)
    assert over_budget.eligibility == "ineligible"
    assert [item.summary for item in over_budget.structural_remediation] == [
        "route declares unaccepted loss: style",
        "route has 2 steps, exceeding max_steps=1",
    ]
    assert over_budget.structural_remediation[-1].configuration_keys == ("max_steps",)


def test_route_candidate_eligibility_is_validated(scene):
    selected = route_for(routes(scene, formula=FORMULA), "bar-to-foo-direct")
    assert selected.eligibility == "eligible"
    assert selected.structural_remediation == ()
    ineligible = replace(
        selected,
        status="blocked",
        eligibility="ineligible",
        structural_remediation=[Remediation("x")],
    )
    assert ineligible.structural_remediation == (Remediation("x"),)
    with pytest.raises(ValueError, match="eligibility must be"):
        replace(selected, eligibility="unknown")
    with pytest.raises(ValueError, match="exactly when"):
        replace(selected, status="blocked", eligibility="ineligible")
    with pytest.raises(ValueError, match="exactly when"):
        replace(selected, structural_remediation=(Remediation("x"),))
    with pytest.raises(ValueError, match="status 'blocked'"):
        replace(selected, eligibility="ineligible", structural_remediation=(Remediation("x"),))


def test_lock_rejects_ineligible_selection_and_integrity_failures_still_raise(
    tmp_path, monkeypatch
):
    preserving = build_scene(tmp_path, monkeypatch, manifest=preservation_manifest())
    lock = CatalogLock.create(preserving.catalog, FORMULA, transforms=(DIRECT,))
    (tmp_path / "normalizing").mkdir()
    normalizing = build_scene(
        tmp_path / "normalizing",
        monkeypatch,
        manifest=preservation_manifest(normalizing="bar-to-foo-direct"),
    )
    reason = f"transform {DIRECT} does not preserve lexical-values"
    with pytest.raises(CatalogDefinitionError) as caught:
        CatalogLock.create(normalizing.catalog, FORMULA, transforms=(DIRECT,))
    assert caught.value.message == reason
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(normalizing.catalog)
    assert caught.value.pointer == "/records/transforms"
    conflicting = _conflicting_view(preserving.catalog, STYLE)
    with pytest.raises(CatalogConflict, match="0" * 64):
        CatalogLock.create(
            preserving.catalog, FORMULA, transforms=(DIRECT,), resources=(conflicting,)
        )


def _conflicting_view(catalog, identity):
    from pyxsd.catalog.resources import ResolvedResource

    view = _resource_view(catalog, identity)
    conflicting = object.__new__(ResolvedResource)
    for name in ResolvedResource.__dataclass_fields__:
        object.__setattr__(
            conflicting,
            name,
            "0" * 64 if name == "source_digest" else getattr(view, name),
        )
    return conflicting


# -- neutral graph discovery ---------------------------------------------------------


def test_direct_and_indirect_routes_are_both_returned(scene):
    result = routes(scene, formula=FORMULA)
    assert chains(result) == {
        ("bar-to-foo-direct",),
        ("bar-to-html", "html-to-foo"),
    }
    assert route_for(result, "bar-to-foo-alternate").status == "blocked"
    preferred = routes(
        scene,
        formula=FORMULA,
        preferences=RoutePreferences(preferred_transforms=(VIA_BAR_HTML, VIA_HTML_FOO)),
    )
    assert chains(preferred) == chains(result)
    assert tuple(step.transform_id.name for step in preferred.available[0].steps) == (
        "bar-to-html",
        "html-to-foo",
    )
    bounded = routes(scene, formula=FORMULA, preferences=RoutePreferences(max_steps=1))
    assert chains(bounded) == {("bar-to-foo-direct",)}
    assert ("bar-to-html", "html-to-foo") in {
        tuple(step.transform_id.name for step in route.steps) for route in bounded.blocked
    }
    profile = scene.catalog.get(ref("profile", "bar-profile"))
    plain = routes(scene, profile=profile)
    assert chains(plain) == {
        ("bar-to-foo-direct",),
        ("bar-to-html", "html-to-foo"),
    }
    assert route_for(plain, "bar-to-foo-alternate").status == "blocked"
    assert not scene.calls


def test_formula_and_ordinary_discovery_share_one_simple_path_planner(scene, tmp_path, monkeypatch):
    manifest = CATALOG.replace('required_bindings = ["bar"]\n', "")
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    result = routes(scene)
    assert chains(result) == {
        ("bar-to-foo-direct",),
        ("bar-to-html", "html-to-foo"),
    }
    assert route_for(result, "bar-to-foo-alternate").status == "blocked"
    assert all(route.step_transports for route in result.available)
    assert all(len(route.step_transports) == len(route.steps) for route in result.available)


def test_missing_per_edge_requirement_blocks_only_the_dependent_candidate(scene):
    result = routes(scene, formula=FORMULA)
    available = chains(result)
    assert ("bar-to-foo-alternate",) not in available
    blocked = route_for(result, "bar-to-foo-alternate")
    assert blocked.status == "blocked"
    assert "Configure the alternate fixture." in blocked.remediation[0].summary
    assert not scene.calls


def test_missing_requirement_alternate_available_when_configured(scene, monkeypatch):
    monkeypatch.setenv(ENABLE_ALT, "yes")
    result = routes(scene, formula=FORMULA)
    assert ("bar-to-foo-alternate",) in chains(result)
    assert route_for(result, "bar-to-foo-alternate").status == "available"


@pytest.mark.parametrize("extra, omitted", [(28, (0, 0)), (29, (0, 0)), (32, (2, 1))])
def test_interactive_formula_routes_cap_output_but_can_enumerate_every_identity(
    tmp_path, monkeypatch, extra, omitted
):
    scene = build_scene(
        tmp_path,
        monkeypatch,
        manifest=CATALOG
        + "".join(
            f"""
[transforms.extra-{index:02d}]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-bar-ids", "keeps-values"]
"""
            for index in range(extra)
        ),
    )
    bounded = routes(scene, formula=FORMULA)
    assert len(bounded.available) + len(bounded.blocked) == min(32, extra + 3)
    assert (bounded.omitted_available, bounded.omitted_blocked) == omitted

    preferences = RoutePreferences(max_routes=None)
    assert preferences.max_routes is None
    complete = routes(scene, formula=FORMULA, preferences=preferences)
    assert (complete.omitted_available, complete.omitted_blocked) == (0, 0)
    assert chains(complete) == {
        ("bar-to-foo-direct",),
        ("bar-to-html", "html-to-foo"),
        *((f"extra-{index:02d}",) for index in range(extra)),
    }
    (alternate,) = complete.blocked
    assert [step.transform_id.name for step in alternate.steps] == ["bar-to-foo-alternate"]
    assert [route.id for route in bounded.available] == [
        route.id for route in complete.available[: len(bounded.available)]
    ]
    assert [route.id for route in bounded.blocked] == [
        route.id for route in complete.blocked[: len(bounded.blocked)]
    ]


def test_unavailable_provider_blocks_only_its_candidate(tmp_path, monkeypatch):
    manifest = (
        CATALOG
        + """
[providers.independent]
revision = "1"
kind = "python"
distribution = "independent-tools"
entry_point = "independent:provider"
capabilities = ["convert", "render"]

[transforms.independent]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/independent@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-bar-ids", "keeps-values"]
"""
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    independent_calls: Calls = []
    scene.providers.register(
        scene.catalog.get(ref("provider", "independent")),
        lambda: Converter(independent_calls),
    )
    scene.converter.available = False
    result = routes(scene, formula=FORMULA)
    assert chains(result) == {("independent",)}
    assert {tuple(step.transform_id.name for step in route.steps) for route in result.blocked} == {
        ("bar-to-foo-direct",),
        ("bar-to-foo-alternate",),
        ("bar-to-html", "html-to-foo"),
    }
    assert "Restore the fixture provider." in result.blocked[0].remediation[0].summary
    assert not scene.calls and not independent_calls


def test_cycles_are_suppressed_and_search_budget_fails_explicitly(scene, tmp_path, monkeypatch):
    manifest = (
        CATALOG
        + """
[transforms.foo-to-bar]
revision = "1"
input = "format/foo@1"
output = "format/bar-xml@1"
provider = "provider/demo@1"
capability = "convert"
"""
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    result = routes(scene, formula=FORMULA)
    assert ("bar-to-foo-direct",) in chains(result)
    assert not any("foo-to-bar" in chain for chain in chains(result))
    with pytest.raises(RoutePlanningError) as caught:
        routes(scene, formula=FORMULA, preferences=RoutePreferences(max_expansions=1))
    assert caught.value.code == "route-search-limit"
    assert caught.value.remediation.configuration_keys == ("max_expansions",)
    assert not scene.calls


def test_formula_constraints_reject_mismatched_ports_and_bad_selections(scene, monkeypatch):
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.routes(scene.document, SOURCE, source=SOURCE, formula=FORMULA)
    assert caught.value.code == "formula-selection-invalid"
    assert "does not connect" in str(caught.value)
    with pytest.raises(RoutePlanningError) as caught:
        routes(scene, formula=ref("formula", "missing"))
    assert caught.value.code == "formula-selection-invalid"
    with pytest.raises(TypeError):
        routes(scene, formula=FORMULA, implementation=DIRECT)
    assert not scene.calls


def test_formula_constraints_require_profile_bindings_and_guarantees(scene, tmp_path, monkeypatch):
    missing_binding = CATALOG.replace(
        'required_bindings = ["bar"]\nguarantees = ["keeps-bar-ids", "keeps-values"]',
        'required_bindings = ["bar", "invoice"]\nguarantees = ["keeps-bar-ids", "keeps-values"]',
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=missing_binding)
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    assert any("invoice" in item.summary for route in result.blocked for item in route.remediation)
    missing_guarantee = CATALOG.replace(
        'guarantees = ["keeps-bar-ids", "keeps-values"]\n\n[formulas.bar-to-foo.resources]',
        'guarantees = ["keeps-bar-ids", "keeps-values", "keeps-layout"]\n\n'
        "[formulas.bar-to-foo.resources]",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=missing_guarantee)
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    assert all(
        any("keeps-layout" in item.summary for item in route.remediation)
        for route in result.blocked
    )
    assert not scene.calls


def test_profile_mismatch_and_guarantee_blocks_are_static(scene, tmp_path, monkeypatch):
    manifest = (
        CATALOG
        + """
[profiles.other-profile]
revision = "1"
source_format = "format/bar-xml@1"
actions = [{ id = "check-bar", kind = "validate", schema = "schema/bar-schema@1" }]
"""
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    other = scene.catalog.get(ref("profile", "other-profile"))
    result = routes(scene, formula=FORMULA, profile=other)
    assert result.available == ()
    blocked = result.blocked[0]
    assert any("requires profile" in item.summary for item in blocked.remediation)
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(blocked, scene.document)
    assert caught.value.code == "route-blocked"
    assert not scene.calls


# -- modes, resources, and guarantees -------------------------------------------------


def test_mode_selection_prefers_first_available_declared_transport(tmp_path, monkeypatch):
    manifest = CATALOG.replace(
        """modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
        """modes = [
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
  { transport = "in-process", requirements = [] },
]

[transforms.bar-to-foo-alternate]""",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    (direct,) = [
        route
        for route in routes(scene, formula=FORMULA).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    assert direct.step_transports == ("in-process",)
    assert direct.transport == "in-process"
    monkeypatch.setenv(ENABLE_CLI, "yes")
    (direct,) = [
        route
        for route in routes(scene, formula=FORMULA).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    assert direct.step_transports == ("cli",)
    assert direct.transport == "cli"


def test_unsupported_transport_and_transport_check_errors_block_candidates(
    scene, tmp_path, monkeypatch
):
    scene.converter.transports = {"in-process"}
    manifest = CATALOG.replace(
        """[transforms.bar-to-html]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "render"
required_bindings = ["bar"]
settings = { styles = "resource/a-template@1", title = "Bar", count = 3 }
guarantees = ["keeps-bar-ids"]
modes = [{ transport = "in-process", requirements = [] }]""",
        """[transforms.bar-to-html]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "render"
required_bindings = ["bar"]
settings = { styles = "resource/a-template@1", title = "Bar", count = 3 }
guarantees = ["keeps-bar-ids"]
modes = [{ transport = "cli", requirements = [] }]""",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    scene.converter.transports = {"in-process"}
    result = routes(scene, formula=FORMULA)
    assert ("bar-to-html", "html-to-foo") not in chains(result)
    blocked = next(
        route for route in result.blocked if route.steps[0].transform_id.name == "bar-to-html"
    )
    assert blocked.status == "blocked"
    assert any("cli is unavailable" in item.summary for item in blocked.remediation)
    scene.converter.transport_error = True
    result = routes(scene, formula=FORMULA)
    assert all(
        route.status == "blocked"
        for route in (*result.available, *result.blocked)
        if any(step.provider_id.name == "demo" for step in route.steps)
    )
    assert any(
        "could not check" in item.summary for route in result.blocked for item in route.remediation
    )


def test_per_step_transports_and_mixed_transport_candidate(scene, tmp_path, monkeypatch):
    manifest = CATALOG.replace(
        """[transforms.bar-to-html]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "render"
required_bindings = ["bar"]
settings = { styles = "resource/a-template@1", title = "Bar", count = 3 }
guarantees = ["keeps-bar-ids"]
modes = [{ transport = "in-process", requirements = [] }]""",
        """[transforms.bar-to-html]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "render"
required_bindings = ["bar"]
settings = { styles = "resource/a-template@1", title = "Bar", count = 3 }
guarantees = ["keeps-bar-ids"]
modes = [{ transport = "cli", requirements = ["requirement/cli-enabled@1"] }]""",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    monkeypatch.setenv(ENABLE_CLI, "yes")
    result = routes(scene, formula=FORMULA)
    indirect = next(route for route in result.available if len(route.steps) == 2)
    assert indirect.step_transports == ("cli", "in-process")
    assert indirect.transport is None
    assert present_routes(result).available[0].step_transports
    execution = scene.pipeline.run_route(indirect, scene.document)
    assert execution.provenance.step_transports == ("cli", "in-process")
    assert execution.provenance.transport is None
    assert [call[1] for call in scene.calls] == ["cli", "in-process"]
    assert scene.calls[0][2]["styles"] == A_TEMPLATE_BYTES
    assert scene.calls[0][2]["stylesheet"] == STYLESHEET


def test_resource_setting_is_used_while_non_resource_settings_are_skipped(scene):
    result = routes(scene, formula=FORMULA)
    indirect = next(route for route in result.available if len(route.steps) == 2)
    assert indirect.status == "available"
    execution = scene.pipeline.run_route(indirect, scene.document)
    assert scene.calls[0][2]["styles"] == A_TEMPLATE_BYTES
    assert "title" not in scene.calls[0][2]
    assert "count" not in scene.calls[0][2]
    assert execution.provenance.formula_id == FORMULA
    assert execution.provenance.transform_ids == (
        ref("transform", "bar-to-html"),
        ref("transform", "html-to-foo"),
    )
    assert [fmt.catalog_id for fmt in execution.provenance.intermediate_formats] == [
        BAR,
        FOO_HTML,
        FOO,
    ]
    assert ("styles", A_TEMPLATE, sha256(A_TEMPLATE_BYTES).hexdigest()) in (
        execution.provenance.formula_resources
    )
    assert ("stylesheet", STYLE, sha256(STYLESHEET).hexdigest()) in (
        execution.provenance.formula_resources
    )


def test_wrong_kind_and_conflicting_resources_fail_closed(scene, tmp_path, monkeypatch):
    wrong = CATALOG.replace(
        'settings = { stylesheet = "resource/stylesheet@1" }\nresources = { stylesheet = "resource/stylesheet@1" }',
        'settings = { stylesheet = "format/foo@1" }\nresources = { stylesheet = "resource/stylesheet@1" }',
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=wrong)
    with pytest.raises(CatalogDefinitionError, match="setting 'stylesheet' must name a resource"):
        routes(scene, formula=FORMULA)
    setting_conflict = CATALOG.replace(
        'settings = { stylesheet = "resource/stylesheet@1" }\nresources = { stylesheet = "resource/stylesheet@1" }',
        'settings = { stylesheet = "resource/a-template@1" }\nresources = { stylesheet = "resource/stylesheet@1" }',
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=setting_conflict)
    with pytest.raises(CatalogDefinitionError, match="conflicts with formula input 'stylesheet'"):
        routes(scene, formula=FORMULA)
    resource_conflict = CATALOG.replace(
        'resources = { stylesheet = "resource/stylesheet@1" }',
        'resources = { stylesheet = "resource/a-template@1" }',
        1,
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=resource_conflict)
    with pytest.raises(CatalogDefinitionError, match="conflicts with formula input 'stylesheet'"):
        routes(scene, formula=FORMULA)
    both = CATALOG.replace(
        'settings = { styles = "resource/a-template@1", title = "Bar", count = 3 }',
        'settings = { styles = "resource/stylesheet@1", title = "Bar", count = 3 }\nresources = { styles = "resource/a-template@1" }',
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=both)
    with pytest.raises(CatalogDefinitionError, match="conflicts with transform resource 'styles'"):
        routes(scene)


def test_formula_shared_requirement_and_resource_failures_block_visibility(
    scene, tmp_path, monkeypatch
):
    manifest = CATALOG.replace(
        'guarantees = ["keeps-bar-ids", "keeps-values"]\n\n[formulas.bar-to-foo.resources]',
        'guarantees = ["keeps-bar-ids", "keeps-values"]\n'
        'requirements = ["requirement/alternate-enabled@1"]\n\n'
        "[formulas.bar-to-foo.resources]",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    blocked = result.blocked[0]
    assert "Configure the alternate fixture." in blocked.remediation[0].summary
    scene = build_scene(tmp_path, monkeypatch, manifest=CATALOG, files={"bar.xsd": None})
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    assert any(
        ref("resource", "bar-xsd") in item.summary
        for route in result.blocked
        for item in route.remediation
    )
    assert not scene.calls


def test_embedded_formula_resource_policy_denial_blocks_before_probe(scene, tmp_path, monkeypatch):
    class DenyAsset(CatalogResourcePolicy):
        def read(self, source, *, base, purpose):
            if source == ref("resource", "stylesheet"):
                raise ResourcePolicyError("fixture policy denied stylesheet")
            return super().read(source, base=base, purpose=purpose)

    scene = build_scene(tmp_path, monkeypatch)
    store = scene.pipeline._catalog_policy().store
    policy = DenyAsset(scene.catalog, RemoteResourcePolicy(), store=store)
    scene.pipeline = Pipeline(
        catalog=scene.catalog, providers=scene.providers, resource_policy=policy
    )
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    assert any(
        "fixture policy denied stylesheet" in item.summary
        for route in result.blocked
        for item in route.remediation
    )
    with pytest.raises(RoutePlanningError, match="fixture policy denied stylesheet"):
        scene.pipeline.run_route(result.blocked[0], scene.document)
    assert not scene.calls


def test_formula_rejects_policy_for_another_catalog(scene, tmp_path, monkeypatch):
    other = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    store = scene.pipeline._catalog_policy().store
    policy = CatalogResourcePolicy(other, RemoteResourcePolicy(), store=store)
    pipeline = Pipeline(catalog=scene.catalog, providers=scene.providers, resource_policy=policy)
    scene.pipeline = pipeline
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    assert "belonging to the selected catalog" in result.blocked[0].remediation[0].summary


# -- identity, provenance, and runtime checks ----------------------------------------


def test_route_identity_is_stable_and_formula_route_has_no_implementation(scene):
    first = routes(scene, formula=FORMULA)
    second = routes(scene, formula=FORMULA)
    ids = {route.id: route for route in first.available}
    assert ids.keys() == {route.id for route in second.available}
    selected = next(
        route
        for route in first.available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    assert not hasattr(selected, "implementation_id")
    planner = scene.pipeline._planner_required()
    gate_actions = tuple(selected.plan.nodes[gate].action for gate in selected.gates)
    assert (
        planner.route_identity(
            scene.document,
            profile=scene.pipeline._resolve_profile(
                scene.catalog.get(ref("profile", "bar-profile"))
            ),
            steps=selected.steps,
            gate_actions=gate_actions,
            target=scene.target,
            formula=FORMULA,
        )
        == selected.id
    )
    assert selected.id.startswith("formula-route-")
    assert selected.formula_id == FORMULA
    assert not hasattr(present_routes(first).available[0], "implementation_id")


def test_formula_route_rejects_substituted_formula_or_steps(scene):
    (selected,) = [
        route
        for route in routes(scene, formula=FORMULA).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    forged = replace(selected, formula_id=ref("formula", "other"))
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(forged, scene.document)
    assert caught.value.code == "route-identity-mismatch"
    forged_steps = replace(selected, steps=(), step_transports=())
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(forged_steps, scene.document)
    assert caught.value.code == "route-identity-mismatch"


def test_execution_reports_formula_provenance_and_route_identity(scene):
    (selected,) = [
        route
        for route in routes(scene, formula=FORMULA).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    result = scene.pipeline.run_route(selected, scene.document)
    assert result.provenance.route_id == selected.id
    assert result.provenance.formula_id == FORMULA
    assert result.provenance.transform_ids == (DIRECT,)
    assert not hasattr(result.provenance, "implementation_id")
    assert result.provenance.step_transports == ("in-process",)
    assert result.provenance.transport == "in-process"
    assert [fmt.catalog_id for fmt in result.provenance.intermediate_formats] == [BAR, FOO]
    assert ("stylesheet", STYLE, sha256(STYLESHEET).hexdigest()) in (
        result.provenance.formula_resources
    )
    assert scene.calls[0][2]["stylesheet"] == STYLESHEET


def test_runtime_mode_recheck_keeps_identity_and_conversion_failure_never_retries(
    scene, monkeypatch
):
    (first,) = [
        route
        for route in routes(scene, formula=FORMULA).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    assert first.step_transports == ("in-process",)
    scene.converter.fail = True
    with pytest.raises(PipelineExecutionError, match="conversion failed") as error:
        scene.pipeline.run_route(first, scene.document)
    assert error.value.partial_result.provenance.transport == "in-process"
    assert [call[1] for call in scene.calls] == ["in-process"]
    scene.converter.fail = False
    scene.converter.in_process = False
    monkeypatch.setenv(ENABLE_CLI, "yes")
    result = scene.pipeline.run_route(first, scene.document)
    assert result.provenance.route_id == first.id
    assert result.provenance.transport == "cli"
    assert result.provenance.step_transports == ("cli",)
    assert [call[1] for call in scene.calls] == ["in-process", "cli"]


def test_runtime_requirement_recheck_blocks_without_fallback(tmp_path, monkeypatch):
    manifest = CATALOG.replace(
        """modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
        """modes = [
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    monkeypatch.setenv(ENABLE_CLI, "yes")
    (selected,) = [
        route
        for route in routes(scene, formula=FORMULA).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    assert selected.step_transports == ("cli",)
    monkeypatch.delenv(ENABLE_CLI)
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(selected, scene.document)
    assert caught.value.code == "route-blocked"
    assert "Configure the CLI fixture." in caught.value.remediation.summary
    assert not scene.calls


def test_runtime_resource_recheck_blocks_before_conversion(scene, tmp_path):
    (selected,) = [
        route
        for route in routes(scene, formula=FORMULA).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    (tmp_path / "bar-to-foo.xsl").write_bytes(b"changed")
    output = tmp_path / "never-written.xml"
    with pytest.raises(RoutePlanningError, match="stylesheet") as error:
        scene.pipeline.run_route(
            selected, scene.document, destinations={"out": FileDestination(output)}
        )
    assert error.value.code == "route-blocked"
    assert not scene.calls and not output.exists()


def test_profile_schema_resource_is_checked_for_formula_routes(tmp_path, monkeypatch):
    manifest = CATALOG
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    result = routes(scene, formula=FORMULA)
    assert ("bar-to-foo-direct",) in chains(result)
    (tmp_path / "bar.xsd").unlink()
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    assert any(
        ref("resource", "bar-xsd") in item.summary
        for route in result.blocked
        for item in route.remediation
    )
    assert not scene.calls


def test_schema_closure_resource_gates_formula_routes_at_planning_and_runtime(
    tmp_path, monkeypatch
):
    include_url = "https://resources.example/bar-include.xsd"
    include = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>\n'
    manifest = (
        CATALOG.replace(
            'resource = "resource/bar-xsd@1"\nnamespaces = ["urn:demo:bar"]',
            'resource = "resource/bar-xsd@1"\n'
            'closure = ["resource/bar-xsd@1", "resource/bar-include@1"]\n'
            'namespaces = ["urn:demo:bar"]',
        )
        + f"""
[resources.bar-include]
revision = "1"
url = "{include_url}"
sha256 = "{sha256(include).hexdigest()}"
media_type = "application/xml"

[transforms.plain-edge]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.plain-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    transport = FakeTransport({include_url: response(include_url, include)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    policy = CatalogResourcePolicy(
        catalog=scene.catalog, policy=remote, store=store, fetch_mode=FetchMode.ON_DEMAND
    )
    scene.pipeline = Pipeline(
        catalog=scene.catalog, providers=scene.providers, resource_policy=policy
    )
    # Planning never fetches the closure member and blocks only the dependent formula.
    listing = routes(scene, formula=FORMULA)
    assert listing.available == ()
    eligible = [route for route in listing.blocked if route.eligibility == "eligible"]
    assert eligible and all(
        any(ref("resource", "bar-include") in item.summary for item in route.remediation)
        for route in eligible
    )
    # The guarantee-less edge is structurally ineligible whatever the resource state.
    plain = route_for(listing, "plain-edge")
    assert plain.eligibility == "ineligible"
    assert [item.summary for item in plain.remediation] == [
        "route does not provide required formula guarantees: keeps-bar-ids, keeps-values"
    ]
    assert chains(routes(scene, formula=ref("formula", "plain-formula"))) == {("plain-edge",)}
    assert (
        route_for(routes(scene, formula=ref("formula", "plain-formula")), "plain-edge").eligibility
        == "eligible"
    )
    assert transport.requests == [] and not scene.calls

    fetched = scene.catalog.fetch([ref("resource", "bar-include")], store, policy)
    assert transport.requests == [include_url]
    listing = routes(scene, formula=FORMULA)
    selected = route_for(listing, "bar-to-foo-direct")
    assert selected.status == "available"
    assert scene.pipeline.run_route(selected, scene.document).final_document is not None
    calls = list(scene.calls)
    assert calls and transport.requests == [include_url]

    # A closure member that disappears after planning blocks the runtime recheck
    # before any conversion, without falling back to the network.
    store.cache._object_path(fetched[0].source_digest).unlink()
    assert routes(scene, formula=FORMULA).available == ()
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(selected, scene.document)
    assert caught.value.code == "route-blocked"
    assert ref("resource", "bar-include") in caught.value.remediation.summary
    assert scene.calls == calls and transport.requests == [include_url]


def test_nested_bundle_member_blocks_runtime_and_matches_lock(tmp_path, monkeypatch):
    from json import loads
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    outer = b"outer bundle resource\n"
    member = b"inner bundle member\n"
    manifest = (
        CATALOG.replace(
            """modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
            """modes = [
  { transport = "in-process", requirements = ["requirement/outer-bundle@1"] },
]

[transforms.bar-to-foo-alternate]""",
        )
        + f"""
[resources.outer-bundle-asset]
revision = "1"
path = "outer-bundle.txt"
sha256 = "{sha256(outer).hexdigest()}"
media_type = "text/plain"

[resources.inner-bundle-member]
revision = "1"
path = "inner-bundle.txt"
sha256 = "{sha256(member).hexdigest()}"
media_type = "text/plain"

[formulas.outer-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ outer = "resource/outer-bundle-asset@1" }}
requirements = ["requirement/inner-bundle@1"]

[formulas.inner-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ member = "resource/inner-bundle-member@1" }}

[requirements.inner-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/inner-bundle@1" }}
setup = {{ summary = "Prepare the inner bundle." }}

[requirements.outer-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/outer-bundle@1" }}
setup = {{ summary = "Prepare the outer bundle." }}
"""
    )
    scene = build_scene(
        tmp_path,
        monkeypatch,
        manifest=manifest,
        files={"outer-bundle.txt": outer, "inner-bundle.txt": member},
    )
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    bar_xsd = ref("resource", "bar-xsd")
    outer_id = ref("resource", "outer-bundle-asset")
    member_id = ref("resource", "inner-bundle-member")
    lock = CatalogLock.create(scene.catalog, FORMULA, transforms=(DIRECT,))
    expected_ids = sorted([bar_xsd, STYLE, outer_id, member_id], key=str)
    assert sorted(loads(lock.to_json())["resources"]) == expected_ids
    (tmp_path / "inner-bundle.txt").unlink()
    direct = route_for(routes(scene, formula=FORMULA), "bar-to-foo-direct")
    assert direct.status == "blocked"
    assert any(str(member_id) in item.summary for item in direct.remediation)
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(direct, scene.document)
    assert caught.value.code == "route-blocked"
    assert str(member_id) in caught.value.remediation.summary
    assert not scene.calls


def test_profile_action_transform_runs_with_declared_mode_closure(tmp_path, monkeypatch):
    from json import loads

    from pyxsd.pipeline.actions import ActionAdapterRegistry
    from pyxsd.pipeline.adapters import CallableTransform

    profile_asset = b"profile transform asset\n"
    profile_resource = ref("resource", "profile-transform-asset")
    manifest = (
        CATALOG
        + f"""
[resources.profile-transform-asset]
revision = "1"
path = "profile-transform.txt"
sha256 = "{sha256(profile_asset).hexdigest()}"
media_type = "text/plain"

[transforms.profile-step]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-xml@1"
provider = "provider/demo@1"
capability = "convert"
resources = {{ data = "resource/profile-transform-asset@1" }}

[transforms.profile-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"

[profiles.profile-with-action]
revision = "1"
source_format = "format/bar-xml@1"
actions = [
  {{ id = "run-profile-step", kind = "transform", transform = "transform/profile-step@1" }},
]

[formulas.profile-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/profile-with-action@1"
"""
    )

    def action_factory(*, action, **kwargs):
        return CallableTransform(
            lambda value: value.document.replace_xdm(value.document.xdm, action_id=action.id)
        )

    actions = ActionAdapterRegistry(transforms={str(ref("provider", "demo")): action_factory})
    scene = build_scene(
        tmp_path,
        monkeypatch,
        manifest=manifest,
        files={"profile-transform.txt": profile_asset},
        options={"actions": actions},
    )
    profile_formula = ref("formula", "profile-formula")
    listed = routes(scene, formula=profile_formula)
    selected = next(
        route
        for route in (*listed.available, *listed.blocked)
        if tuple(step.transform_id.name for step in route.steps) == ("profile-route",)
    )
    assert selected.status == "available"
    lock = CatalogLock.create(
        scene.catalog,
        profile_formula,
        transforms=(ref("transform", "profile-route"),),
    )
    document = loads(lock.to_json())
    assert str(profile_resource) in document["resources"]
    assert document["records"]["transports"] == {
        str(ref("transform", "profile-route")): "in-process"
    }
    execution = scene.pipeline.run_route(selected, scene.document)
    assert execution.final_document is not None
    assert execution.provenance.formula_id == profile_formula
    assert [call[0] for call in scene.calls] == [ref("transform", "profile-route")]
    (tmp_path / "profile-transform.txt").unlink()
    calls = list(scene.calls)
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(selected, scene.document)
    assert caught.value.code == "route-blocked"
    assert profile_resource in caught.value.remediation.summary
    assert scene.calls == calls


def test_lock_uses_planner_effective_transport_with_provider_support(tmp_path, monkeypatch):
    from json import loads

    manifest = CATALOG.replace(
        """modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
        """modes = [
  { transport = "cli" },
  { transport = "in-process" },
]

[transforms.bar-to-foo-alternate]""",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    scene.converter.transports = {"in-process"}
    direct = route_for(routes(scene, formula=FORMULA), "bar-to-foo-direct")
    assert direct.status == "available"
    assert direct.step_transports == ("in-process",)
    lock = CatalogLock.create(
        scene.catalog,
        FORMULA,
        transforms=(DIRECT,),
        providers=scene.providers,
        policy=scene.pipeline._catalog_policy(),
    )
    document = loads(lock.to_json())
    assert document["records"]["transports"] == {str(DIRECT): "in-process"}
    assert lock.verify(scene.catalog) == ()


def test_fallback_mode_lock_runtime_and_verification_agree(tmp_path, monkeypatch):
    from json import loads
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module
    from pyxsd.catalog.errors import CatalogLockError

    outer = b"outer bundle resource\n"
    member = b"inner bundle member\n"
    fallback = b"fallback unique resource\n"
    fallback_id = ref("resource", "fallback-unique")
    manifest = (
        CATALOG.replace(
            """modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
            """modes = [
  { transport = "cli", requirements = ["requirement/outer-bundle@1"] },
  { transport = "in-process", requirements = ["requirement/fallback-bundle@1"] },
]

[transforms.bar-to-foo-alternate]""",
        )
        + f"""
[resources.outer-bundle-asset]
revision = "1"
path = "outer-bundle.txt"
sha256 = "{sha256(outer).hexdigest()}"
media_type = "text/plain"

[resources.inner-bundle-member]
revision = "1"
path = "inner-bundle.txt"
sha256 = "{sha256(member).hexdigest()}"
media_type = "text/plain"

[resources.fallback-unique]
revision = "1"
path = "fallback-unique.txt"
sha256 = "{sha256(fallback).hexdigest()}"
media_type = "text/plain"

[formulas.outer-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ outer = "resource/outer-bundle-asset@1" }}
requirements = ["requirement/inner-bundle@1"]

[formulas.inner-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ member = "resource/inner-bundle-member@1" }}

[formulas.fallback-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ fallback = "resource/fallback-unique@1" }}

[requirements.inner-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/inner-bundle@1" }}
setup = {{ summary = "Prepare the inner bundle." }}

[requirements.outer-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/outer-bundle@1" }}
setup = {{ summary = "Prepare the outer bundle." }}

[requirements.fallback-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/fallback-bundle@1" }}
setup = {{ summary = "Prepare the fallback bundle." }}
"""
    )
    files = {
        "outer-bundle.txt": outer,
        "inner-bundle.txt": member,
        "fallback-unique.txt": fallback,
    }
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest, files=files)
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    (tmp_path / "inner-bundle.txt").unlink()
    direct = route_for(routes(scene, formula=FORMULA), "bar-to-foo-direct")
    assert direct.status == "available"
    assert direct.step_transports == ("in-process",)
    expected_ids = sorted([ref("resource", "bar-xsd"), STYLE, fallback_id], key=str)
    lock = CatalogLock.create(scene.catalog, FORMULA, transforms=(DIRECT,))
    document = loads(lock.to_json())
    assert sorted(document["resources"]) == expected_ids
    assert document["records"]["transports"] == {str(DIRECT): "in-process"}
    assert lock.verify(scene.catalog) == ()
    execution = scene.pipeline.run_route(direct, scene.document)
    assert execution.final_document is not None
    assert [call[0] for call in scene.calls] == [DIRECT]

    # The fallback resource's content change fails both lock resolution and runtime.
    from pyxsd.catalog import ResourceVerificationError

    (tmp_path / "fallback-unique.txt").write_bytes(b"changed")
    policy = scene.pipeline._catalog_policy()
    resolved = lock.resolve(scene.catalog, policy=policy)
    fallback_view = next(view for view in resolved.resources if str(view.record_id) == fallback_id)
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        fallback_view.read_bytes()
    calls = list(scene.calls)
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(direct, scene.document)
    assert caught.value.code == "route-blocked"
    assert fallback_id in caught.value.remediation.summary
    assert scene.calls == calls

    # A changed catalog pin for the fallback resource fails lock verification.
    changed_manifest = manifest.replace(sha256(fallback).hexdigest(), "f" * 64)
    changed_root = tmp_path / "changed"
    changed_root.mkdir()
    changed = build_scene(changed_root, monkeypatch, manifest=changed_manifest, files=files)
    with pytest.raises(CatalogLockError) as stale:
        lock.verify(changed.catalog)
    assert fallback_id in stale.value.message


def test_mixed_mode_runtime_uses_in_process_without_cli_bundle_member(tmp_path, monkeypatch):
    from json import loads
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    outer = b"outer bundle resource\n"
    member = b"inner bundle member\n"
    manifest = (
        CATALOG.replace(
            """modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
            """modes = [
  { transport = "in-process" },
  { transport = "cli", requirements = ["requirement/outer-bundle@1"] },
]

[transforms.bar-to-foo-alternate]""",
        )
        + f"""
[resources.outer-bundle-asset]
revision = "1"
path = "outer-bundle.txt"
sha256 = "{sha256(outer).hexdigest()}"
media_type = "text/plain"

[resources.inner-bundle-member]
revision = "1"
path = "inner-bundle.txt"
sha256 = "{sha256(member).hexdigest()}"
media_type = "text/plain"

[formulas.outer-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ outer = "resource/outer-bundle-asset@1" }}
requirements = ["requirement/inner-bundle@1"]

[formulas.inner-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ member = "resource/inner-bundle-member@1" }}

[requirements.inner-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/inner-bundle@1" }}
setup = {{ summary = "Prepare the inner bundle." }}

[requirements.outer-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/outer-bundle@1" }}
setup = {{ summary = "Prepare the outer bundle." }}
"""
    )
    scene = build_scene(
        tmp_path,
        monkeypatch,
        manifest=manifest,
        files={"outer-bundle.txt": outer, "inner-bundle.txt": member},
    )
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    (tmp_path / "inner-bundle.txt").unlink()
    direct = route_for(routes(scene, formula=FORMULA), "bar-to-foo-direct")
    assert direct.status == "available"
    assert direct.step_transports == ("in-process",)
    assert not scene.calls
    lock = CatalogLock.create(scene.catalog, FORMULA, transforms=(DIRECT,))
    expected_ids = sorted([ref("resource", "bar-xsd"), STYLE], key=str)
    assert sorted(loads(lock.to_json())["resources"]) == expected_ids
    execution = scene.pipeline.run_route(direct, scene.document)
    assert execution.final_document is not None
    assert [call[0] for call in scene.calls] == [DIRECT]


def test_clean_untrusted_formula_reports_external_mode_requires_trusted(tmp_path, monkeypatch):
    manifest = CATALOG.replace(
        """modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
        """modes = [
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
    )
    scene = build_scene(
        tmp_path, monkeypatch, manifest=manifest, options={"_trusted_formula_probes": False}
    )
    monkeypatch.setenv(ENABLE_CLI, "yes")
    result = routes(scene, formula=FORMULA)
    assert ("bar-to-html", "html-to-foo") in chains(result)
    blocked = next(
        route for route in result.blocked if route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    assert any(
        "cli requires trusted-local execution" in item.summary for item in blocked.remediation
    )
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(blocked, scene.document)
    assert caught.value._requires_trusted
    assert not scene.calls


def test_trusted_requirement_on_in_process_mode_is_deferred_when_untrusted(tmp_path, monkeypatch):
    manifest = CATALOG.replace(
        '{ transport = "in-process", requirements = [] },',
        '{ transport = "in-process", requirements = ["requirement/cli-enabled@1"] },',
        1,
    ).replace(
        'kind = "service"\nrequires = { configuration_key = "PYXSD_TEST_FORMULA_CLI" }\n'
        'setup = { summary = "Configure the CLI fixture." }',
        'kind = "executable"\nrequires = { executable = "demo-cli" }\n'
        'setup = { summary = "Install the CLI fixture." }',
    )
    scene = build_scene(
        tmp_path, monkeypatch, manifest=manifest, options={"_trusted_formula_probes": False}
    )
    result = routes(scene, formula=FORMULA)
    blocked = next(
        route for route in result.blocked if route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    assert any("requires trusted-local execution" in item.summary for item in blocked.remediation)
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(blocked, scene.document)
    assert caught.value._requires_trusted
    assert not scene.calls


def test_invalid_executable_path_requirement_is_blocked_without_running(
    scene, tmp_path, monkeypatch
):
    manifest = CATALOG.replace(
        'kind = "service"\nrequires = { configuration_key = "PYXSD_TEST_FORMULA_CLI" }\n'
        'setup = { summary = "Configure the CLI fixture." }',
        'kind = "executable"\nrequires = { executable = "bin/demo-cli" }\n'
        'setup = { summary = "Install the CLI fixture." }',
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    result = routes(scene, formula=FORMULA)
    direct = route_for(result, "bar-to-foo-direct")
    assert direct.status == "available"
    # The CLI mode is never selected, so the invalid external requirement does not
    # block the in-process edge; an explicit cli-only edge reports the problem.
    cli_only = CATALOG.replace(
        """modes = [
  { transport = "in-process", requirements = [] },
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
        """modes = [
  { transport = "cli", requirements = ["requirement/cli-enabled@1"] },
]

[transforms.bar-to-foo-alternate]""",
    ).replace(
        'kind = "service"\nrequires = { configuration_key = "PYXSD_TEST_FORMULA_CLI" }\n'
        'setup = { summary = "Configure the CLI fixture." }',
        'kind = "executable"\nrequires = { executable = "bin/demo-cli" }\n'
        'setup = { summary = "Install the CLI fixture." }',
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=cli_only)
    result = routes(scene, formula=FORMULA)
    blocked = route_for(result, "bar-to-foo-direct")
    assert blocked.status == "blocked"
    assert any("not a path" in item.summary for item in blocked.remediation)
    assert not scene.calls


def test_on_demand_route_execution_requires_explicit_fetch(tmp_path, monkeypatch):
    remote_url = "https://resources.example/style.xsl"
    remote_content = b"remote stylesheet"
    manifest = (
        CATALOG
        + f"""
[resources.remote-style]
revision = "1"
url = "{remote_url}"
sha256 = "{sha256(remote_content).hexdigest()}"
media_type = "application/xslt+xml"

[formats.remote-mid]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.remote-mid+xml"

[transforms.remote-outer]
revision = "1"
input = "format/bar-xml@1"
output = "format/remote-mid@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
settings = {{ styles = "resource/remote-style@1" }}

[transforms.remote-nested]
revision = "1"
input = "format/remote-mid@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
guarantees = ["keeps-bar-ids", "keeps-values"]
settings = {{ styles = "resource/a-template@1" }}
"""
    )
    monkeypatch.delenv(ENABLE_ALT, raising=False)
    monkeypatch.delenv(ENABLE_CLI, raising=False)
    content = formula_files(manifest)
    for name, data in content.items():
        path = tmp_path / name
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)
    catalog = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    calls: Calls = []
    converter = Converter(calls)
    providers = registry(catalog, converter)
    transport = FakeTransport({remote_url: response(remote_url, remote_content)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    pipeline = Pipeline(catalog=catalog, providers=providers, resource_policy=policy)
    document = PipelineDocument(
        (XdmDocument.parse(XML.encode()),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef("input.xml", sha256=sha256(XML.encode()).hexdigest())
        ),
    )
    listing = pipeline.routes(document, TARGET, source=SOURCE, formula=FORMULA)
    assert not any(
        route.steps[0].transform_id.name == "remote-outer" for route in listing.available
    )
    blocked = next(
        route for route in listing.blocked if route.steps[0].transform_id.name == "remote-outer"
    )
    assert transport.requests == []
    assert not calls
    with monkeypatch.context() as patch:

        def forbidden_fetch(*args, **kwargs):
            raise AssertionError("route execution must not fetch catalog resources")

        patch.setattr(Catalog, "fetch", forbidden_fetch)
        with pytest.raises(RoutePlanningError) as caught:
            pipeline.run_route(blocked, document)
    assert caught.value.code == "route-blocked"
    assert "not in the verified cache" in caught.value.remediation.summary
    assert "fetch it explicitly" in caught.value.remediation.summary
    assert transport.requests == []
    assert not calls

    fetched = catalog.fetch([ref("resource", "remote-style")], store, policy)
    assert [str(view.record_id) for view in fetched] == [ref("resource", "remote-style")]
    assert transport.requests == [remote_url]
    result = pipeline.run_route(blocked, document)
    assert [call[0] for call in calls] == [
        ref("transform", "remote-outer"),
        ref("transform", "remote-nested"),
    ]
    assert calls[0][2]["styles"] == remote_content
    assert calls[1][2]["styles"] == A_TEMPLATE_BYTES
    assert transport.requests == [remote_url]
    assert any(
        item[1] == ref("resource", "remote-style") for item in result.provenance.formula_resources
    )
    offline_policy = CatalogResourcePolicy(
        catalog, remote, store=store, fetch_mode=FetchMode.OFFLINE
    )
    offline = Pipeline(catalog=catalog, providers=providers, resource_policy=offline_policy)
    offline_listing = offline.routes(document, TARGET, source=SOURCE, formula=FORMULA)
    offline_route = next(
        route
        for route in (*offline_listing.available, *offline_listing.blocked)
        if route.steps[0].transform_id.name == "remote-outer"
    )
    requests = list(transport.requests)
    calls_before = len(calls)
    assert offline.run_route(offline_route, document).final_document is not None
    assert transport.requests == requests
    assert len(calls) > calls_before


def test_unfetched_resource_and_another_catalog_policy_block_execution(tmp_path, monkeypatch):
    remote_url = "https://resources.example/missing.xsl"
    remote_content = b"remote stylesheet"
    manifest = CATALOG.replace(
        '[resources.a-template]\nrevision = "1"\npath = "a-template.xsl"\n'
        f'sha256 = "{sha256(A_TEMPLATE_BYTES).hexdigest()}"\nmedia_type = "application/xslt+xml"',
        f'[resources.remote-style]\nrevision = "1"\nurl = "{remote_url}"\n'
        f'sha256 = "{sha256(remote_content).hexdigest()}"\nmedia_type = "application/xslt+xml"',
    ).replace(
        'settings = { styles = "resource/a-template@1", title = "Bar", count = 3 }',
        'settings = { styles = "resource/remote-style@1", title = "Bar", count = 3 }',
    )
    content = formula_files(manifest)
    for name, data in content.items():
        path = tmp_path / name
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)
    catalog = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    calls: Calls = []
    providers = registry(catalog, Converter(calls))
    transport = FakeTransport({})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    pipeline = Pipeline(catalog=catalog, providers=providers, resource_policy=policy)
    document = PipelineDocument(
        (XdmDocument.parse(XML.encode()),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef("input.xml", sha256=sha256(XML.encode()).hexdigest())
        ),
    )
    listing = pipeline.routes(document, TARGET, source=SOURCE, formula=FORMULA)
    indirect = next(
        route
        for route in listing.blocked
        if route.steps[0].transform_id.name == "bar-to-html" and len(route.steps) == 2
    )
    with pytest.raises(RoutePlanningError) as caught:
        pipeline.run_route(indirect, document)
    assert caught.value.code == "route-blocked"
    assert "not in the verified cache" in caught.value.remediation.summary
    assert "fetch it explicitly" in caught.value.remediation.summary
    assert transport.requests == []
    assert not calls
    from pyxsd.remote import RemoteTransportError

    with pytest.raises(RemoteTransportError, match="no fake response"):
        catalog.fetch([ref("resource", "remote-style")], store, policy)
    assert transport.requests == [remote_url]
    other = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    other_policy = CatalogResourcePolicy(other, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    mismatch = Pipeline(catalog=catalog, providers=providers, resource_policy=other_policy)
    listing = mismatch.routes(document, TARGET, source=SOURCE, formula=FORMULA)
    blocked = next(
        route
        for route in listing.blocked
        if route.steps[0].transform_id.name == "bar-to-html" and len(route.steps) == 2
    )
    with pytest.raises(RoutePlanningError) as caught:
        mismatch.run_route(blocked, document)
    assert "belonging to the selected catalog" in caught.value.remediation.summary
    assert transport.requests == [remote_url]
    assert not calls


def test_formula_route_accepts_explicit_profile_override_with_same_base(scene):
    profile = scene.catalog.get(ref("profile", "bar-profile"))
    (selected,) = [
        route
        for route in routes(scene, formula=FORMULA, profile=profile).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    result = scene.pipeline.run_route(selected, scene.document)
    assert result.provenance.formula_id == FORMULA


def test_formula_without_profile_uses_caller_profile_when_supplied(scene, tmp_path, monkeypatch):
    manifest = CATALOG.replace('profile = "profile/bar-profile@1"\n', "")
    manifest += """
[formulas.other]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    other = ref("formula", "other")
    result = routes(scene, formula=other, profile=scene.catalog.get(ref("profile", "bar-profile")))
    direct = next(
        route
        for route in result.available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    assert direct.status == "available"
    execution = scene.pipeline.run_route(direct, scene.document)
    assert execution.provenance.formula_id == other
    result = routes(scene, formula=other)
    assert result.available == ()
    assert any("bar" in item.summary for route in result.blocked for item in route.remediation)


def test_formula_gate_blocks_invalid_document_and_rematerializes_profile(scene, monkeypatch):
    invalid_document = PipelineDocument(
        (XdmDocument.parse(XML.replace(">2<", ">invalid<").encode()),),
        SOURCE,
        provenance=scene.document.provenance,
    )
    (selected,) = [
        route
        for route in scene.pipeline.routes(
            invalid_document, scene.target, source=scene.source, formula=FORMULA
        ).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    result = scene.pipeline.run_route(selected, invalid_document)
    assert result.validity.value == "invalid"
    assert not scene.calls


# -- formula resource and extension resolution branches ------------------------------


def test_target_alias_and_profile_dependency_group_and_kind_errors(tmp_path, monkeypatch):
    from pyxsd.catalog.formulas import _profile_dependencies, _target
    from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef
    from pyxsd.catalog.records import ActionSpec, ProfileRecord

    scene = build_scene(tmp_path, monkeypatch)
    aliased = fixture_catalog(
        settings=CatalogSettings(
            aliases={"catalog:demo/profile/bar-profile": ref("profile", "bar-profile")}
        )
    )
    ref_without_revision = CatalogRef("demo", CatalogKind.PROFILE, "bar-profile", None)
    assert _target(aliased, ref_without_revision).id == CatalogId.parse(
        ref("profile", "bar-profile")
    )
    grouped = ProfileRecord(
        "demo",
        "grouped-profile",
        "1",
        source_format="format/bar-xml@1",
        actions=(
            ActionSpec(
                "group",
                "group",
                {
                    "mode": "all",
                    "actions": (
                        ActionSpec("check", "validate", {"schema": "schema/bar-schema@1"}),
                    ),
                },
            ),
        ),
    )
    assert [str(record.id) for record in _profile_dependencies(scene.catalog, grouped)] == [
        BAR,
        ref("schema", "bar-schema"),
    ]
    wrong = ProfileRecord(
        "demo",
        "wrong-profile",
        "1",
        source_format="format/bar-xml@1",
        actions=(ActionSpec("check", "validate", {"schema": "format/foo@1"}),),
    )
    with pytest.raises(CatalogDefinitionError, match="needs a schema"):
        list(_profile_dependencies(scene.catalog, wrong))


def test_formula_extension_selection_scoping_branches(tmp_path, monkeypatch):
    import tomllib

    from tests.catalog.test_extension_inventory import collection_entry, envelope_toml
    from tests.catalog.test_extension_locks import KEY as EXT_KEY
    from tests.catalog.test_extension_locks import SECOND_KEY as EXT_SECOND
    from tests.catalog.test_extension_locks import builder as extension_builder

    from pyxsd import ExtensionPolicy
    from pyxsd.catalog import ExtensionGrant, ProfileOverlay
    from pyxsd.catalog.formulas import (
        _formula_extensions,
        _profile_extensions,
        resolve_formula,
    )
    from pyxsd.catalog.records import ProfileRecord

    base_manifest = """
[resources.r]
revision = "1"
path = "schema.xsd"
sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
media_type = "text/xml"

[schemas.s]
revision = "1"
language = "xsd"
resource = "resource/r@1"

[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/r@1"

[formats.data]
revision = "1"
representation = "xdm-document"

[profiles.p]
revision = "1"
source_format = "format/data@1"
actions = [
  { id = "check", kind = "validate", schema = "schema/s@1" },
  { id = "other-check", kind = "validate", schema = "schema/other@1" },
  { id = "bind-doc", kind = "bind", from = "check", name = "doc" },
]

[profiles.empty]
revision = "1"
source_format = "format/data@1"
actions = []

[formulas.f]
revision = "1"
input = "format/data@1"
output = "format/data@1"
profile = "profile/p@1"

[formulas.bare]
revision = "1"
input = "format/data@1"
output = "format/data@1"
"""

    def make(payload):
        directory = tmp_path / f"extensions-{len(list(tmp_path.glob('extensions-*')))}"
        directory.mkdir()
        path = directory / "catalog.toml"
        path.write_text(envelope_toml(payload=payload) + base_manifest, encoding="utf-8")
        (directory / "schema.xsd").write_text(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>', encoding="ascii"
        )
        source = FileCatalogSource(path)
        base = Catalog.load([source])
        factories = {
            EXT_KEY: extension_builder,
            EXT_SECOND: lambda: extension_builder(key=EXT_SECOND),
        }
        return Catalog.load(
            [source],
            extension_grants=tuple(
                ExtensionGrant(base, key, factory=factory)
                for key, factory in factories.items()
                if key in base.extension_index.collections
            ),
        )

    inventory = tomllib.loads(extension_builder().describe().to_manifest())
    first = collection_entry(name="svg", target="schema/s@1", binding="xsd", inventory=inventory)
    second = collection_entry(
        name="alternate", target="schema/other@1", binding="xsd", inventory=inventory
    )
    catalog = make(
        {
            "collections": [first, second],
            "selections": [
                {"owner": "profile/p@1", "action": "check", "policy": {"collections": [EXT_KEY]}}
            ],
        }
    )
    profile = catalog.get(ref("profile", "p"))
    resolved = ProfileOverlay(str(profile.id), (), overlay_id="pipeline").apply(profile)
    assert len(_profile_extensions(catalog, resolved, None)) == 1
    custom_overlay = ProfileOverlay(str(profile.id), (), overlay_id="custom").apply(profile)
    assert len(_profile_extensions(catalog, custom_overlay, None)) == 1
    assert (
        len(_profile_extensions(catalog, resolved, ExtensionPolicy(collections=(EXT_SECOND,)))) == 2
    )
    assert len(_profile_extensions(catalog, resolved, ExtensionPolicy(collections=(EXT_KEY,)))) == 1
    with pytest.raises(CatalogDefinitionError, match="no matching validation action"):
        _profile_extensions(catalog, resolved, ExtensionPolicy(collections=("demo:missing@1",)))
    assert _profile_extensions(catalog, resolved, "off") == ()
    empty = catalog.get(ref("profile", "empty"))
    empty_resolved = ProfileOverlay(str(empty.id), (), overlay_id="pipeline").apply(empty)
    assert _profile_extensions(catalog, empty_resolved, "off") == ()

    defaults_catalog = make(
        {
            "collections": [first, second],
            "defaults": [{"target": "schema/s@1", "keys": [EXT_KEY]}],
        }
    )
    default_profile = defaults_catalog.get(ref("profile", "p"))
    default_resolved = ProfileOverlay(str(default_profile.id), (), overlay_id="pipeline").apply(
        default_profile
    )
    assert len(_profile_extensions(defaults_catalog, default_resolved, ExtensionPolicy())) == 1
    assert (
        len(
            _profile_extensions(
                defaults_catalog, default_resolved, ExtensionPolicy(collections="defaults")
            )
        )
        == 1
    )
    assert (
        len(
            _profile_extensions(
                defaults_catalog,
                default_resolved,
                ExtensionPolicy(collections="defaults", rule_ids=("demo:svg@1#shape",)),
            )
        )
        == 1
    )

    mixed_catalog = make(
        {
            "collections": [first, second],
            "selections": [
                {"owner": "profile/p@1", "action": "check", "policy": {"collections": [EXT_KEY]}},
                {
                    "owner": "profile/p@1",
                    "action": "other-check",
                    "policy": {"collections": [EXT_SECOND]},
                },
            ],
        }
    )
    mixed_profile = mixed_catalog.get(ref("profile", "p"))
    mixed_resolved = ProfileOverlay(str(mixed_profile.id), (), overlay_id="pipeline").apply(
        mixed_profile
    )
    assert (
        len(
            _profile_extensions(
                mixed_catalog, mixed_resolved, ExtensionPolicy(collections=(EXT_KEY,))
            )
        )
        == 2
    )

    no_collections = make({"collections": []})
    no_collections_profile = no_collections.get(ref("profile", "p"))
    no_collections_resolved = ProfileOverlay(
        str(no_collections_profile.id), (), overlay_id="pipeline"
    ).apply(no_collections_profile)
    assert _profile_extensions(no_collections, no_collections_resolved, "off") == ()

    # formula extension helpers directly on the fixture catalog
    fixture = fixture_catalog()
    resolved_formula = resolve_formula(fixture, FORMULA)
    declared_profile = fixture.get(ref("profile", "bar-profile"))
    assert isinstance(declared_profile, ProfileRecord)
    assert _formula_extensions(fixture, resolved_formula, None, profile=declared_profile) == ()
    bare_catalog = fixture_catalog(
        extra=(
            (
                "bare.toml",
                """
[formulas.without-constraints]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
""",
            ),
        )
    )
    bare = resolve_formula(bare_catalog, ref("formula", "without-constraints"))
    assert _formula_extensions(bare_catalog, bare, None) == ()
    with pytest.raises(CatalogDefinitionError, match="needs a validation profile"):
        _formula_extensions(bare_catalog, bare, ExtensionPolicy(collections=("demo:svg@1",)))


# -- changed-line coverage: discovery, setup, facade, and presentation branches ------


def test_policy_bytes_must_match_the_formula_resource_pin(scene, tmp_path, monkeypatch):
    from pyxsd.resource_policy import ResourceData

    class DifferentCatalogBytes(CatalogResourcePolicy):
        def read(self, source, *, base, purpose):
            if source == STYLE:
                return ResourceData(source, b"replacement bytes")
            return super().read(source, base=base, purpose=purpose)

    scene = build_scene(tmp_path, monkeypatch)
    store = scene.pipeline._catalog_policy().store
    policy = DifferentCatalogBytes(scene.catalog, RemoteResourcePolicy(), store=store)
    scene.pipeline = Pipeline(
        catalog=scene.catalog, providers=scene.providers, resource_policy=policy
    )
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    assert any(
        "policy bytes differ from the verified resource" in item.summary
        for route in result.blocked
        for item in route.remediation
    )
    assert not scene.calls


def test_ordinary_resource_availability_is_checked_without_reading(scene, tmp_path, monkeypatch):
    manifest = CATALOG.replace('required_bindings = ["bar"]\n', "")
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    profile = scene.catalog.get(ref("profile", "bar-profile"))
    (tmp_path / "a-template.xsl").unlink()
    for _ in range(2):
        result = routes(scene, profile=profile)
        assert not any(
            route.steps[0].transform_id.name == "bar-to-html" for route in result.available
        )
        blocked = next(
            route for route in result.blocked if route.steps[0].transform_id.name == "bar-to-html"
        )
        assert any("local resource file is missing" in item.summary for item in blocked.remediation)
    from pyxsd.catalog.records import ResourceRecord
    from pyxsd.pipeline._formula_setup import _RouteInspection

    inspection = _RouteInspection(scene.pipeline._catalog_policy())
    broken = ResourceRecord(
        "demo",
        "broken-local",
        "1",
        path="nested/outside.xsd",
        sha256="a" * 64,
        media_type="application/xml",
    )
    failures = inspection.available_resources((broken,))
    assert failures and "broken-local" in failures[0].summary
    assert inspection.available_resources((broken,)) == failures


def test_formula_planning_checks_runtime_shared_requirements_and_metadata(tmp_path, monkeypatch):
    manifest = CATALOG.replace(
        'guarantees = ["keeps-bar-ids", "keeps-values"]\n\n[formulas.bar-to-foo.resources]',
        'guarantees = ["keeps-bar-ids", "keeps-values"]\n'
        'requirements = ["requirement/alternate-enabled@1"]\n\n'
        "[formulas.bar-to-foo.resources]",
    )
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    result = routes(scene, formula=FORMULA)
    blocked = route_for(result, "bar-to-foo-direct")
    with pytest.raises(RoutePlanningError, match="Configure the alternate fixture"):
        scene.pipeline.run_route(blocked, scene.document)
    assert not scene.calls


def test_unavailable_provider_and_probe_errors_recheck_at_runtime(scene, monkeypatch):
    scene.converter.available = False
    result = routes(scene, formula=FORMULA)
    blocked = route_for(result, "bar-to-foo-direct")
    with pytest.raises(RoutePlanningError, match="Restore the fixture provider"):
        scene.pipeline.run_route(blocked, scene.document)
    scene.converter.available = True
    scene.providers.invalidate(scene.catalog.get(ref("provider", "demo")))

    def broken_probe(context):
        raise ValueError("broken fixture probe")

    monkeypatch.setattr(scene.converter, "probe", broken_probe)
    result = routes(scene, formula=FORMULA)
    assert result.available == ()
    blocked = route_for(result, "bar-to-foo-direct")
    assert any("broken fixture probe" in item.summary for item in blocked.remediation)
    with pytest.raises(RoutePlanningError, match="broken fixture probe"):
        scene.pipeline.run_route(blocked, scene.document)
    assert not scene.calls


def test_clean_untrusted_entry_point_absence_requires_trusted(tmp_path, monkeypatch):
    scene = build_scene(tmp_path, monkeypatch, options={"_trusted_formula_probes": False})
    scene.pipeline = Pipeline(
        catalog=scene.catalog,
        providers=ProviderRegistry(catalog=scene.catalog, entry_points=lambda: []),
        _trusted_formula_probes=False,
    )
    result = routes(scene, formula=FORMULA)
    blocked = route_for(result, "bar-to-foo-direct")
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(blocked, scene.document)
    assert caught.value.code == "route-blocked"
    assert caught.value._requires_trusted
    assert not scene.calls


def test_wrong_catalog_formula_and_identity_errors(scene, tmp_path):
    from pyxsd.catalog.formulas import resolve_formula
    from pyxsd.catalog.ids import CatalogId

    other = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    foreign = resolve_formula(other, FORMULA)
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.routes(scene.document, scene.target, source=scene.source, formula=foreign)
    assert caught.value.code == "formula-selection-invalid"
    planner = scene.pipeline._planner_required()
    with pytest.raises(RoutePlanningError) as caught:
        planner.routes(scene.document, scene.target, source=scene.source, formula=foreign)
    assert caught.value.code == "formula-selection-invalid"
    with pytest.raises(RoutePlanningError) as caught:
        planner.routes(
            scene.document, scene.target, source=scene.source, formula=ref("formula", "missing")
        )
    assert caught.value.code == "formula-selection-invalid"
    with pytest.raises(RoutePlanningError) as caught:
        planner.routes(scene.document, scene.source, source=scene.source, formula=FORMULA)
    assert caught.value.code == "formula-selection-invalid"
    same = resolve_formula(scene.catalog, FORMULA)
    assert scene.pipeline.routes(
        scene.document, scene.target, source=scene.source, formula=same
    ).available
    profile = scene.pipeline._resolve_profile(scene.catalog.get(ref("profile", "bar-profile")))
    with pytest.raises(RoutePlanningError) as caught:
        planner.route_identity(
            scene.document, profile=profile, steps=(), target=scene.target, formula=foreign
        )
    assert caught.value.code == "route-blocked"
    with pytest.raises(RoutePlanningError) as caught:
        planner.route_identity(
            scene.document,
            profile=profile,
            steps=(),
            target=scene.target,
            formula=ref("formula", "missing"),
        )
    assert caught.value.code == "route-blocked"
    with pytest.raises(RoutePlanningError) as caught:
        planner.route_identity(
            scene.document,
            profile=profile,
            steps=(),
            target=scene.target,
            formula=FORMULA,
            extension_policy=ExtensionPolicy(collections=("demo:missing@1",)),
        )
    assert caught.value.code == "route-blocked"
    with pytest.raises(RoutePlanningError) as caught:
        planner.route_identity(
            scene.document,
            profile=None,
            steps=(),
            target=scene.target,
            extension_policy=ExtensionPolicy(collections=("demo:svg@1",)),
        )
    assert caught.value.code == "route-blocked"
    route = routes(scene, formula=FORMULA).available[0]
    step = route.steps[0]
    missing_transform = replace(
        step, transform_id=CatalogId.parse("catalog:demo/transform/not-present@1")
    )
    # Identity computation skips absent catalog transforms once the route is otherwise valid.
    assert planner.route_identity(
        scene.document,
        profile=profile,
        steps=(missing_transform,),
        target=scene.target,
        formula=FORMULA,
    )
    not_transform = replace(step, transform_id=CatalogId.parse(BAR))
    assert planner.route_identity(
        scene.document,
        profile=profile,
        steps=(not_transform,),
        target=scene.target,
        formula=FORMULA,
    )
    synthetic = SimpleNamespace(
        id="synthetic-route",
        resolved_uri="https://example.invalid/style.xsl",
        content_sha256=None,
        enabled=True,
        provenance=SimpleNamespace(record_id=None, final_uri=None, content_sha256=None),
    )
    program = SimpleNamespace(validations=(), stylesheets=(synthetic,))
    synthetic_step = replace(
        step,
        transform_id=CatalogId.parse("catalog:demo/transform/synthetic-route@1"),
    )
    assert planner.route_identity(
        scene.document,
        profile=profile,
        association_program=program,
        steps=(synthetic_step,),
        target=scene.target,
        formula=FORMULA,
    )
    assert planner._identity(
        scene.document,
        profile,
        None,
        [],
        [],
        scene.target,
        formula=None,
        extensions="extension-evidence",
    ).startswith("route-")


def test_formula_route_validation_and_generic_extension_errors(scene, tmp_path, monkeypatch):
    from pyxsd import ExtensionPolicy

    result = routes(scene, formula=FORMULA)
    selected = route_for(result, "bar-to-foo-direct")
    with pytest.raises(ValueError, match="step_transports"):
        replace(selected, step_transports=())
    with pytest.raises(TypeError, match="step_transports"):
        replace(selected, step_transports=("",))
    plain = routes(scene)
    assert plain.available == ()
    with pytest.raises(ValueError, match="step_transports"):
        RouteCandidate(selected.id, "available", selected.plan, (selected.steps[0],))
    generic_error = scene.pipeline.routes(
        scene.document,
        scene.target,
        source=scene.source,
        extension_policy=ExtensionPolicy(collections=("demo:svg@1",)),
    )
    assert generic_error.available == ()
    assert any(
        "needs a validation profile" in item.summary
        for route in generic_error.blocked
        for item in route.remediation
    )
    manifest = CATALOG.replace('profile = "profile/bar-profile@1"\n', "")
    manifest = manifest.replace('required_bindings = ["bar"]\n', "")
    manifest += """
[formulas.no-profile]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    no_profile_formula = ref("formula", "no-profile")
    (chosen,) = [
        route
        for route in routes(scene, formula=no_profile_formula).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(
            chosen,
            scene.document,
            extension_policy=ExtensionPolicy(collections=("demo:svg@1",)),
        )
    assert caught.value.code == "route-blocked"


def test_select_route_reconstructs_formula_and_generic_routes(scene, tmp_path):
    from pyxsd.pipeline.routes import RoutePreferences

    profile = scene.catalog.get(ref("profile", "bar-profile"))
    result = routes(scene, formula=FORMULA)
    selected = route_for(result, "bar-to-foo-direct")
    found = scene.pipeline._select_route(
        selected.id,
        scene.document,
        scene.target,
        source=scene.source,
        profile=None,
        association_settings=None,
        formula=FORMULA,
    )
    assert found.id == selected.id
    scanned = scene.pipeline._select_route(
        selected.id,
        scene.document,
        scene.target,
        source=scene.source,
        profile=None,
        association_settings=None,
        formula=None,
    )
    assert scanned.id == selected.id
    plain = routes(scene, profile=profile)
    generic = next(
        route for route in plain.available if route.steps[0].transform_id.name != "bar-to-html"
    )
    found_generic = scene.pipeline._select_route(
        generic.id,
        scene.document,
        scene.target,
        source=scene.source,
        profile=profile,
        association_settings=None,
        formula=None,
    )
    assert found_generic.id == generic.id
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline._select_route(
            "route-missing",
            scene.document,
            scene.target,
            source=scene.source,
            profile=profile,
            association_settings=None,
            formula=None,
        )
    assert caught.value.code == "route-unknown"
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline._select_route(
            "formula-route-missing",
            scene.document,
            scene.target,
            source=scene.source,
            profile=None,
            association_settings=None,
            formula=FORMULA,
        )
    assert caught.value.code == "route-unknown"
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline._select_route(
            "formula-route-missing",
            scene.document,
            scene.source,
            source=scene.source,
            profile=None,
            association_settings=None,
            formula=FORMULA,
        )
    assert caught.value.code == "route-unknown"
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline._select_route(
            "formula-route-missing",
            scene.document,
            scene.target,
            source=scene.source,
            profile=None,
            association_settings=None,
            formula=None,
        )
    assert caught.value.code == "route-unknown"
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline._select_route(
            "route-missing",
            scene.document,
            scene.target,
            source=scene.source,
            profile=None,
            association_settings=None,
            formula=FORMULA,
        )
    assert caught.value.code == "route-unknown"
    assert RoutePreferences


def test_route_entries_rejects_an_unknown_step_without_a_draft_record(scene):
    from pyxsd.catalog.ids import CatalogId
    from pyxsd.pipeline.routes import RoutePlanningError

    result = routes(scene, formula=FORMULA)
    selected = next(
        route
        for route in result.available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    context = scene.pipeline._contexts[selected.id]
    unknown = replace(
        selected.steps[0], transform_id=CatalogId.parse("catalog:demo/transform/missing-two@1")
    )
    altered = replace(
        selected,
        steps=(selected.steps[0], unknown),
        step_transports=("in-process", "in-process"),
    )
    with pytest.raises(RoutePlanningError, match="missing-two"):
        scene.pipeline._route_entries(altered, context)


def test_presentation_rejects_invalid_formula_resource_evidence():
    from pyxsd.pipeline.presentation import RunProvenanceDTO
    from pyxsd.pipeline.results import RunProvenance

    evidence = (("asset", ref("resource", "asset")),)
    with pytest.raises(TypeError, match="resource ID, digest"):
        RunProvenance("plan", (), (), (), formula_resources=evidence)
    with pytest.raises(TypeError, match="resource ID, digest"):
        RunProvenanceDTO("plan", formula_resources=evidence)
    valid = (("asset", ref("resource", "asset"), "a" * 64),)
    assert RunProvenanceDTO("plan", formula_resources=valid).formula_resources == valid


def test_ordinary_route_on_demand_setup_and_probe_error_branch(tmp_path, monkeypatch):
    from pyxsd.catalog import ResourceCache, VerifiedResourceStore

    manifest = CATALOG.replace('required_bindings = ["bar"]\n', "")
    scene = build_scene(tmp_path, monkeypatch, manifest=manifest)
    profile = scene.catalog.get(ref("profile", "bar-profile"))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    policy = CatalogResourcePolicy(
        scene.catalog, RemoteResourcePolicy(), store=store, fetch_mode=FetchMode.ON_DEMAND
    )
    pipeline = Pipeline(catalog=scene.catalog, providers=scene.providers, resource_policy=policy)
    scene.pipeline = pipeline
    result = pipeline.routes(scene.document, scene.target, source=scene.source, profile=profile)
    direct = next(
        route
        for route in result.available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    assert pipeline.run_route(direct, scene.document).final_document is not None

    pipeline = Pipeline(catalog=scene.catalog, providers=scene.providers, resource_policy=policy)
    scene.pipeline = pipeline
    result = pipeline.routes(scene.document, scene.target, source=scene.source, profile=profile)
    direct = next(
        route
        for route in result.available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    scene.providers.invalidate(scene.catalog.get(ref("provider", "demo")))

    def broken_probe(context):
        raise ValueError("broken ordinary probe")

    monkeypatch.setattr(scene.converter, "probe", broken_probe)
    scene.calls.clear()
    from pyxsd.catalog.errors import CatalogError
    from pyxsd.pipeline import PipelineExecutionError

    with pytest.raises((PipelineExecutionError, CatalogError)):
        pipeline.run_route(direct, scene.document)
    assert not scene.calls


def test_ordinary_route_execution_requires_explicit_fetch_for_remote_resource(
    tmp_path, monkeypatch
):
    remote_url = "https://resources.example/template.xsl"
    remote_content = b"remote template"
    manifest = CATALOG.replace('required_bindings = ["bar"]\n', "").replace(
        '[resources.a-template]\nrevision = "1"\npath = "a-template.xsl"\n'
        f'sha256 = "{sha256(A_TEMPLATE_BYTES).hexdigest()}"\nmedia_type = "application/xslt+xml"',
        f'[resources.a-template]\nrevision = "1"\nurl = "{remote_url}"\n'
        f'sha256 = "{sha256(remote_content).hexdigest()}"\nmedia_type = "application/xslt+xml"',
    )
    content = formula_files(manifest)
    for name, data in content.items():
        path = tmp_path / name
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)
    catalog = Catalog.load([FileCatalogSource(tmp_path / "catalog.toml")])
    calls: Calls = []
    providers = registry(catalog, Converter(calls))
    transport = FakeTransport({remote_url: response(remote_url, remote_content)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    pipeline = Pipeline(catalog=catalog, providers=providers, resource_policy=policy)
    document = PipelineDocument(
        (XdmDocument.parse(XML.encode()),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef("input.xml", sha256=sha256(XML.encode()).hexdigest())
        ),
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    listing = pipeline.routes(document, TARGET, source=SOURCE, profile=profile)
    selected = next(
        route
        for route in (*listing.available, *listing.blocked)
        if tuple(step.transform_id.name for step in route.steps) == ("bar-to-html", "html-to-foo")
    )
    with monkeypatch.context() as patch:

        def forbidden_fetch(*args, **kwargs):
            raise AssertionError("route execution must not fetch catalog resources")

        patch.setattr(Catalog, "fetch", forbidden_fetch)
        with pytest.raises(RoutePlanningError) as caught:
            pipeline.run_route(selected, document)
    assert caught.value.code == "route-blocked"
    assert "not in the verified cache" in caught.value.remediation.summary
    assert "fetch it explicitly" in caught.value.remediation.summary
    assert transport.requests == []
    assert not calls

    fetched = catalog.fetch([A_TEMPLATE], store, policy)
    assert [str(view.record_id) for view in fetched] == [A_TEMPLATE]
    assert transport.requests == [remote_url]
    result = pipeline.run_route(selected, document)
    assert result.final_document is not None
    assert [call[0] for call in calls] == [
        ref("transform", "bar-to-html"),
        ref("transform", "html-to-foo"),
    ]
    assert calls[0][2]["styles"] == remote_content
    assert transport.requests == [remote_url]


# -- preserved code-built exact chains and profile gates -----------------------------


DIRECT_STEP = DIRECT
PROFILE_BIND = '{ id = "bind-bar", kind = "bind", from = "check-bar", name = "bar" },'


def exact_candidate(scene, document, profile, transforms=(DIRECT_STEP,)):
    return scene.pipeline._planner_required().exact(
        transforms, source=SOURCE, document=document, profile=profile
    )


def invalid_document(scene):
    return PipelineDocument(
        (XdmDocument.parse(XML.replace(">2<", ">invalid<").encode()),),
        SOURCE,
        provenance=scene.document.provenance,
    )


def test_exact_chain_trailing_profile_gate_blocks_even_with_require_valid_false(
    scene, tmp_path, monkeypatch
):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/bar-schema@1" },
  { id = "ready", kind = "gate", require = ["check-bar", "other-check"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = false }',
        ),
        monkeypatch=monkeypatch,
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready", "ready.2")
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode) and first.gates == ("ready", "ready.2")
    assert [candidate.plan.nodes[gate].action for gate in candidate.gates] == [
        "check-bar",
        "other-check",
    ]
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(result.native_reports["check-bar"]) == 1
    assert len(result.native_reports["other-check"]) == 1
    assert len(scene.calls) == 1

    invalid = invalid_document(scene)
    blocked_candidate = exact_candidate(scene, invalid, profile)
    assert blocked_candidate.gates == ("ready", "ready.2")
    blocked = scene.pipeline.run_transforms(invalid, (DIRECT_STEP,), source=SOURCE, profile=profile)
    assert blocked.validity.value == "invalid"
    assert blocked.actions["route.transform.0"].status.value == "blocked"
    assert blocked.actions["check-bar"].validity.value == "invalid"
    assert blocked.actions["other-check"].validity.value == "invalid"
    assert len(blocked.native_reports["check-bar"]) == 1
    assert len(blocked.native_reports["other-check"]) == 1
    assert len(scene.calls) == 1


def test_exact_chain_trailing_profile_gate_can_name_an_optional_view(scene, tmp_path, monkeypatch):
    schema = (tmp_path / "bar.xsd").read_bytes().replace(b"xs:decimal", b"xs:boolean")
    (tmp_path / "other.xsd").write_bytes(schema)
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/other@1", required = false },
  { id = "ready", kind = "gate", require = ["other-check"] },""",
        )
        + f"""
[resources.other]
revision = "1"
path = "other.xsd"
sha256 = "{sha256(schema).hexdigest()}"
media_type = "application/xml"

[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/other@1"
""",
        monkeypatch=monkeypatch,
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready",)
    assert candidate.plan.nodes["ready"].action == "other-check"
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode) and first.gates == ("ready",)
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "invalid"
    assert result.actions["other-check"].validity.value == "invalid"
    assert result.actions["route.transform.0"].status.value == "blocked"
    assert len(result.native_reports["other-check"]) == 1
    assert not scene.calls


def test_exact_chain_trailing_profile_gate_can_target_a_group(scene, tmp_path, monkeypatch):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            """
  { id = "checks", kind = "group", actions = [
    { id = "nested", kind = "validate", schema = "schema/bar-schema@1" },
  ] },
  { id = "ready", kind = "gate", require = ["checks"] },""",
        )
        .replace('required_bindings = ["bar"]\n', "")
        .replace('bindings = ["bar"]\n', ""),
        monkeypatch=monkeypatch,
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready",)
    assert candidate.plan.nodes["ready"].action == "checks"
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(scene.calls) == 1


def test_exact_chain_explicit_gate_coexists_with_trailing_profile_gate(
    scene, tmp_path, monkeypatch
):
    schema = (tmp_path / "bar.xsd").read_bytes().replace(b"xs:decimal", b"xs:boolean")
    (tmp_path / "other.xsd").write_bytes(schema)
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/other@1" },
  { id = "ready", kind = "gate", require = ["check-bar"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = "other-check" }',
        )
        + f"""
[resources.other]
revision = "1"
path = "other.xsd"
sha256 = "{sha256(schema).hexdigest()}"
media_type = "application/xml"

[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/other@1"
""",
        monkeypatch=monkeypatch,
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready", "route.transform.0.gate.other-check")
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode)
    assert first.gates == ("ready", "route.transform.0.gate.other-check")
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "invalid"
    assert result.actions["check-bar"].validity.value == "valid"
    assert result.actions["other-check"].validity.value == "invalid"
    assert result.actions["route.transform.0"].status.value == "blocked"
    assert not scene.calls


def test_exact_chain_explicit_gate_dedupes_against_trailing_profile_gate(
    scene, tmp_path, monkeypatch
):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "ready", kind = "gate", require = ["check-bar"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = "check-bar" }',
        ),
        monkeypatch=monkeypatch,
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ("ready",)
    assert candidate.plan.nodes["ready"].action == "check-bar"
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(result.native_reports["check-bar"]) == 1
    assert len(scene.calls) == 1


def test_exact_chain_trailing_profile_gate_applies_only_to_input_step(scene, tmp_path, monkeypatch):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "ready", kind = "gate", require = ["check-bar"] },""",
        )
        + """
[transforms.foo-copy]
revision = "1"
input = "format/foo@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
settings = { require_valid = false }
""",
        monkeypatch=monkeypatch,
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    transforms = (DIRECT_STEP, ref("transform", "foo-copy"))
    candidate = exact_candidate(scene, scene.document, profile, transforms)
    assert candidate.gates == ("ready",)
    first = candidate.plan.nodes["route.transform.0"]
    second = candidate.plan.nodes["route.transform.1"]
    assert isinstance(first, TransformNode) and first.gates == ("ready",)
    assert isinstance(second, TransformNode) and second.gates == ()
    result = scene.pipeline.run_transforms(
        scene.document, transforms, source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(scene.calls) == 2


def test_exact_chain_without_trailing_profile_gate_keeps_require_valid_false(
    scene, tmp_path, monkeypatch
):
    catalog = load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = false }',
        ),
        monkeypatch=monkeypatch,
    )
    profile = catalog.get(ref("profile", "bar-profile"))
    candidate = exact_candidate(scene, scene.document, profile)
    assert candidate.gates == ()
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode) and first.gates == ()
    result = scene.pipeline.run_transforms(
        scene.document, (DIRECT_STEP,), source=SOURCE, profile=profile
    )
    assert result.validity.value == "valid"
    assert len(scene.calls) == 1


def test_formula_route_accepts_an_inspection_program_with_the_input_profile(scene):
    from pyxsd.associations import AssociationSettings, HintMode

    (selected,) = [
        route
        for route in routes(
            scene,
            formula=FORMULA,
            association_settings=AssociationSettings(hints=HintMode.INSPECT),
        ).available
        if route.steps[0].transform_id.name == "bar-to-foo-direct"
    ]
    assert scene.pipeline.run_route(selected, scene.document).validity.value == "valid"
    assert len(scene.calls) == 1


def test_route_identity_binds_package_members(scene):
    from pyxsd.pipeline import PipelineResource, ResourceBag

    origin = scene.document.provenance.source

    def member(uri, data, media_type="text/plain"):
        return PipelineResource.from_bytes(uri, data, media_type=media_type, origin=origin)

    def identity(members):
        document = PipelineDocument(
            scene.document.xdm,
            scene.document.format,
            provenance=scene.document.provenance,
            resources=ResourceBag(members),
        )
        (selected,) = [
            route
            for route in scene.pipeline.routes(
                document,
                scene.target,
                source=scene.source,
                formula=FORMULA,
            ).available
            if route.steps[0].transform_id.name == "bar-to-foo-direct"
        ]
        return selected.id

    first = member("styles/a.css", b"a{}", media_type="text/css")
    second = member("styles/b.css", b"b{}", media_type="text/css")
    baseline = identity((first, second))
    assert baseline == identity((second, first))
    assert (
        identity((member("styles/a.css", b"a{color:red}", media_type="text/css"), second))
        != baseline
    )
    assert identity((first,)) != baseline
    assert identity((member("styles/a.css", b"a{}", media_type="text/plain"), second)) != baseline


def test_named_validation_already_selected_by_input_gates_runs_once(scene, tmp_path, monkeypatch):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = "check-bar" }',
        ),
        monkeypatch=monkeypatch,
    )
    candidate = next(
        route
        for route in routes(scene, formula=FORMULA).available
        if len(route.steps) == 1 and route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    assert len(candidate.gates) == 1
    assert scene.pipeline.run_route(candidate, scene.document).validity.value == "valid"
    assert len(scene.calls) == 1


@pytest.mark.parametrize("require_valid", ["true", "false", '"check-bar"'])
def test_trailing_profile_gate_replaces_implicit_formula_input_gates(
    scene, tmp_path, monkeypatch, require_valid
):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/bar-schema@1" },
  { id = "unselected", kind = "validate", schema = "schema/bar-schema@1" },
  { id = "ready", kind = "gate", require = ["other-check", "check-bar"] },
  { id = "extra", kind = "gate", require = ["check-bar"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            f'settings = {{ stylesheet = "resource/stylesheet@1", require_valid = {require_valid} }}',
        ),
        monkeypatch=monkeypatch,
    )
    candidate = next(
        route
        for route in routes(scene, formula=FORMULA).available
        if len(route.steps) == 1 and route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    transform = candidate.plan.nodes[candidate.plan.terminal]
    assert isinstance(transform, TransformNode)
    assert transform.gates == candidate.gates == ("ready", "ready.2")
    assert [
        (node.id, node.action)
        for node in candidate.plan.nodes.values()
        if isinstance(node, GateNode)
    ] == [("ready", "other-check"), ("ready.2", "check-bar")]
    assert [
        node.id for node in candidate.plan.nodes.values() if isinstance(node, ValidateNode)
    ] == ["check-bar", "other-check"]
    result = scene.pipeline.run_route(candidate, scene.document)
    assert result.validity.value == "valid"
    assert len(result.native_reports["check-bar"]) == 1
    assert len(scene.calls) == 1


def test_explicit_transform_gate_blocks_beside_trailing_profile_gate(scene, tmp_path, monkeypatch):
    schema = (tmp_path / "bar.xsd").read_bytes().replace(b"xs:decimal", b"xs:boolean")
    (tmp_path / "other.xsd").write_bytes(schema)
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + """
  { id = "other-check", kind = "validate", schema = "schema/other@1" },
  { id = "ready", kind = "gate", require = ["check-bar"] },""",
        ).replace(
            'settings = { stylesheet = "resource/stylesheet@1" }',
            'settings = { stylesheet = "resource/stylesheet@1", require_valid = "other-check" }',
        )
        + f"""
[resources.other]
revision = "1"
path = "other.xsd"
sha256 = "{sha256(schema).hexdigest()}"
media_type = "application/xml"

[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/other@1"
""",
        monkeypatch=monkeypatch,
    )
    candidate = next(
        route
        for route in routes(scene, formula=FORMULA).available
        if len(route.steps) == 1 and route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    transform = candidate.plan.nodes[candidate.plan.terminal]
    assert isinstance(transform, TransformNode)
    assert transform.gates == candidate.gates == ("ready", "route.transform.0.gate.other-check")
    assert [
        node.action for node in candidate.plan.nodes.values() if isinstance(node, GateNode)
    ] == ["check-bar", "other-check"]
    result = scene.pipeline.run_route(candidate, scene.document)
    assert result.validity.value == "invalid"
    assert result.actions["check-bar"].validity.value == "valid"
    assert result.actions["other-check"].validity.value == "invalid"
    assert result.actions[transform.id].status.value == "blocked"
    assert not scene.calls


def test_trailing_profile_gate_can_reference_a_group_and_an_independent_validation(
    scene, tmp_path, monkeypatch
):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            """
  { id = "checks", kind = "group", actions = [
    { id = "nested", kind = "validate", schema = "schema/bar-schema@1" },
  ] },
  { id = "ready.2", kind = "validate", schema = "schema/bar-schema@1" },
  { id = "ready", kind = "gate", require = ["checks", "ready.2"] },""",
        )
        .replace('required_bindings = ["bar"]\n', "")
        .replace('bindings = ["bar"]\n', ""),
        monkeypatch=monkeypatch,
    )
    candidate = next(
        route
        for route in routes(scene, formula=FORMULA).available
        if len(route.steps) == 1 and route.steps[0].transform_id.name == "bar-to-foo-direct"
    )
    assert candidate.gates == ("ready", "_ready.2")
    assert [candidate.plan.nodes[gate].action for gate in candidate.gates] == [
        "checks",
        "ready.2",
    ]
    assert scene.pipeline.run_route(candidate, scene.document).validity.value == "valid"


@pytest.mark.parametrize(
    ("require", "message"),
    [
        ('["absent"]', "available validation or group"),
        ('["bind-bar"]', "available validation or group"),
        ('["nested"]', "available validation or group"),
        ("[]", "at least one name"),
    ],
)
def test_trailing_profile_gate_rejects_invalid_requirements(
    scene, tmp_path, monkeypatch, require, message
):
    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND
            + f"""
  {{ id = "checks", kind = "group", actions = [
    {{ id = "nested", kind = "validate", schema = "schema/bar-schema@1" }},
  ] }},
  {{ id = "ready", kind = "gate", require = {require} }},""",
        ),
        monkeypatch=monkeypatch,
    )
    with pytest.raises(RoutePlanningError, match=message):
        routes(scene, formula=FORMULA)
    assert not scene.calls


@pytest.mark.parametrize("gate_id", ["ready", "association-0001"])
def test_trailing_profile_gate_does_not_share_id_with_an_association(
    scene, tmp_path, monkeypatch, gate_id
):
    from pyxsd.associations import AssociationCompiler, AssociationSettings, HintMode

    load_manifest(
        scene,
        tmp_path,
        CATALOG.replace(
            PROFILE_BIND,
            PROFILE_BIND + f'\n  {{ id = "{gate_id}", kind = "gate", require = ["check-bar"] }},',
        ),
        monkeypatch=monkeypatch,
    )
    xml = (
        '<?xml-model href="bar.xsd" schematypens="http://www.w3.org/2001/XMLSchema"?>' + XML
    ).encode()
    scene.document = PipelineDocument(
        (XdmDocument.parse(xml),),
        SOURCE,
        provenance=DocumentProvenance(
            SourceRef(str(tmp_path / "input.xml"), base_uri=(tmp_path / "input.xml").as_uri())
        ),
    )
    program = AssociationCompiler(resource_policy=RemoteResourcePolicy()).compile(
        scene.document, settings=AssociationSettings(hints=HintMode.DOCUMENT)
    )
    assert [validation.id for validation in program.validations] == ["association-0001"]

    if gate_id == "association-0001":
        with pytest.raises(
            RoutePlanningError, match=r"association-0001.*collides with the profile"
        ):
            routes(scene, formula=FORMULA, association_program=program)
    else:
        candidate = next(
            route
            for route in routes(scene, formula=FORMULA, association_program=program).available
            if len(route.steps) == 1 and route.steps[0].transform_id.name == "bar-to-foo-direct"
        )
        assert candidate.gates == ("ready",)
        assert "association-0001" not in candidate.plan.nodes
