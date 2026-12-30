"""Pipeline facade inspection, compilation, and selected-route execution."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from pyxsd.associations import AssociationCompiler, AssociationSettings, HintMode
from pyxsd.catalog import (
    Catalog,
    CatalogLock,
    CatalogResourcePolicy,
    FileCatalogSource,
    FormatRecord,
    ResourceCache,
)
from pyxsd.catalog.ids import CatalogRef
from pyxsd.catalog.overlays import ProfileOverlay
from pyxsd.catalog.records import ActionSpec, ProfileRecord
from pyxsd.catalog.resources import VerifiedResourceStore
from pyxsd.pipeline import (
    ActionStatus,
    CapabilityUnavailable,
    DestinationError,
    DocumentProvenance,
    FileDestination,
    FormatRef,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    PipelineResource,
    PlanDefinitionError,
    Remediation,
    ResourceBag,
    RunProvenance,
    SourceRef,
    Validity,
    XmlFileSink,
)
from pyxsd.pipeline.actions import ActionAdapterRegistry
from pyxsd.pipeline.formats import FormatRegistry
from pyxsd.pipeline.routes import RoutePlanner, RoutePlanningError
from pyxsd.pipeline.xslt import XsltProvider
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData
from pyxsd.resource_refs import resolve_reference
from pyxsd.xdm import as_xdm
from pyxsd.xdm.nodes import XdmDocument

UBL = FormatRef(
    "application/xml", catalog_id="catalog:demo/format/ubl@1", representation="xdm-document"
)
XHTML = FormatRef(
    "application/xhtml+xml",
    catalog_id="catalog:demo/format/xhtml@1",
    representation="xdm-document",
)
PDF = FormatRef("application/pdf", catalog_id="catalog:demo/format/pdf@1", representation="binary")
XML = FormatRef("application/xml", representation="xdm-document")

XSD_BYTES = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="invoice">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="amount" type="xs:positiveInteger" maxOccurs="unbounded"/>
      </xs:sequence>
      <xs:attribute name="version" type="xs:integer" use="required"/>
    </xs:complexType>
  </xs:element>
</xs:schema>"""
VALID = b'<invoice version="1"><amount>2</amount></invoice>'
INVALID = b'<invoice version="1"><amount>0</amount></invoice>'
XSLT_BYTES = (
    b'<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
    b'<xsl:template match="/"><html xmlns="http://www.w3.org/1999/xhtml">invoice</html>'
    b"</xsl:template></xsl:stylesheet>"
)
MODEL_PI = b'<?xml-model href="hint.xsd"?>'
STYLESHEET_PI = b'<?xml-stylesheet href="view.xsl" type="text/xsl"?>'

INVOICE_CHECK = ActionSpec("check-invoice", "validate", {"schema": "schema/invoice@1"})
INVOICE_BINDING = ActionSpec("bind-invoice", "bind", {"from": "check-invoice", "name": "invoice"})
PORTS = 'required_bindings = ["invoice"]\nsettings = { required_views = ["check-invoice"] }'


def transform_id(name):
    return f"catalog:demo/transform/{name}@1"


class FakeTransform:
    adapter_id = "test.fake-convert"

    def __init__(self, calls, record_id, output_format):
        self.calls = calls
        self.record_id = record_id
        self.output_format = output_format

    def transform(self, input, context):
        self.calls.append(self.record_id)
        output = self.output_format
        if output.media_type == "application/pdf":
            data = as_xdm(b"%PDF-1.7 fake")
        elif output.media_type == "application/xhtml+xml":
            data = (
                XdmDocument.parse(
                    b'<html xmlns="http://www.w3.org/1999/xhtml"><body>invoice</body></html>'
                ),
            )
        else:
            data = input.document.xdm
        return input.document.replace_xdm(data, action_id=context.action_id, format=output)


class FakeProvider:
    def __init__(
        self,
        calls,
        *,
        available=True,
        version="1",
        capabilities=("convert", "transform.xslt", "render.html.pdf"),
    ):
        self.calls = calls
        self.available = available
        self.version = version
        self.capabilities = capabilities

    def probe(self, context):
        remediation = None if self.available else Remediation("Configure the fake provider.")
        return ProviderProbe(
            context.provider_id,
            self.available,
            frozenset(self.capabilities),
            "fake",
            self.version,
            {},
            remediation,
        )

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, record, *, resources, context):
        return FakeTransform(self.calls, str(record.id), context.output_format)


class LocalFiles(RemoteResourcePolicy):
    """Read fixture files under a file base URI for association execution."""

    def read(self, source, *, base, purpose):
        resolved = resolve_reference(source, base=base, resolve_symlinks=False) if base else source
        path = Path(urlparse(resolved).path) if resolved.startswith("file:") else Path(resolved)
        return ResourceData(resolved, path.read_bytes())


class NoReadsPolicy:
    def read(self, *args, **kwargs):
        pytest.fail("inspection attempted a resource read")

    def parse(self, *args, **kwargs):
        pytest.fail("inspection attempted a resource parse")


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


def make_facade(
    tmp_path,
    *transforms,
    declarations="",
    main_capabilities=("convert", "transform.xslt", "render.html.pdf"),
    policy=None,
    register_xslt=False,
    version="1",
    actions=None,
):
    (tmp_path / "invoice.xsd").write_bytes(XSD_BYTES)
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "pipeline/test_facade_routes/1"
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
sha256 = "{sha256(XSD_BYTES).hexdigest()}"

[schemas.invoice]
revision = "1"
language = "xsd"
resource = "resource/schema@1"

[profiles.invoice]
revision = "1"
source_format = "format/ubl@1"
actions = [{{id = "check-invoice", kind = "validate", schema = "schema/invoice@1"}}]
"""
        + declarations
        + "".join(transforms),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    catalog_policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(),
        store=VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
    )
    registry = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    calls: list[str] = []
    main_fake = FakeProvider(calls, version=version)
    registry.register(catalog.get("catalog:demo/provider/main@1"), lambda: main_fake)
    registry.register(
        catalog.get("catalog:demo/provider/alternate@1"),
        lambda: FakeProvider(calls, capabilities=("convert",)),
    )
    if register_xslt:
        registry.register(catalog.get("catalog:demo/provider/xslt@1"), XsltProvider)
    pipeline = Pipeline(
        catalog=catalog,
        providers=registry,
        resource_policy=catalog_policy if policy is None else policy,
        actions=actions,
    )
    return SimpleNamespace(
        pipeline=pipeline,
        catalog=catalog,
        catalog_policy=catalog_policy,
        registry=registry,
        main_fake=main_fake,
        calls=calls,
    )


def invoice(body=VALID, *, pis=b"", base=None, sha=None, format=UBL, resources=None):
    payload = pis + body
    tree = XdmDocument.parse(BytesIO(payload), base_uri=base)
    source = SourceRef("invoice.xml", base, sha or sha256(payload).hexdigest())
    return PipelineDocument(
        (tree,), format, provenance=DocumentProvenance(source), resources=resources
    )


def make_profile(*actions, input="ubl", bindings=()):
    record = ProfileRecord(
        "demo",
        "invoice",
        "1",
        source_format=f"format/{input}@1",
        actions=actions,
        bindings=bindings,
    )
    return ProfileOverlay(str(record.id), (), overlay_id="facade-rules").apply(record)


def names(candidate):
    return [step.transform_id.name for step in candidate.steps]


def test_d2_only_pipeline_builder_and_run_still_work(tmp_path):
    pipeline = Pipeline()
    plan = pipeline.builder().sink("save", source="input", using=XmlFileSink(), destination="out")
    result = pipeline.run(
        plan.build("save"),
        invoice(),
        destinations={"out": FileDestination(tmp_path / "invoice.xml")},
    )
    assert result.original_document.format == UBL
    assert (tmp_path / "invoice.xml").exists()


def test_facade_exposes_all_operations():
    pipeline = Pipeline()
    assert {name for name in dir(pipeline) if not name.startswith("_")} == {
        "builder",
        "compile",
        "inspect",
        "routes",
        "run",
        "run_route",
        "run_transforms",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"catalog": object()},
        {"providers": object()},
        {"formats": object()},
        {"actions": object()},
    ],
)
def test_constructor_rejects_invalid_registries(kwargs):
    with pytest.raises(TypeError):
        Pipeline(**kwargs)


def test_inspect_defaults_to_inspect_with_zero_reads(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    pipeline = Pipeline(
        catalog=scene.catalog, providers=scene.registry, resource_policy=NoReadsPolicy()
    )
    document = invoice(pis=MODEL_PI + STYLESHEET_PI)
    inspection = pipeline.inspect(document)
    assert inspection.associations.xml_models[0].href == "hint.xsd"
    assert inspection.associations.stylesheets[0].href == "view.xsl"
    assert inspection.formats.selected is None
    assert [candidate.record_id.name for candidate in inspection.formats.candidates] == ["ubl"]
    assert inspection.association_pis[0][0] == "xml-model"
    assert scene.calls == []
    again = pipeline.inspect(document)
    assert again.source == inspection.source


def test_inspect_declared_format_and_off_mode(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice(pis=MODEL_PI)
    declared = scene.pipeline.inspect(document, source_format=UBL)
    assert declared.formats.selected is not None
    assert declared.formats.selected.explicit is True
    assert declared.formats.selected.candidate.format is UBL
    off = scene.pipeline.inspect(
        document, association_settings=AssociationSettings(hints=HintMode.OFF)
    )
    assert off.associations == declared.associations
    for hints in (HintMode.ADDITIVE, HintMode.DOCUMENT):
        with pytest.raises(ValueError, match="INSPECT or OFF"):
            scene.pipeline.inspect(document, association_settings=AssociationSettings(hints=hints))


def test_inspect_without_catalog_and_with_supplied_formats(tmp_path):
    document = invoice()
    declared = Pipeline().inspect(document, source_format=UBL)
    assert declared.formats.selected.candidate.format is UBL
    ubl = FormatRecord(
        "test", "ubl", "1", representation="xdm-document", media_type="application/xml"
    )
    generic = FormatRecord(
        "test", "generic", "1", representation="xdm-document", media_type="application/xml"
    )
    pipeline = Pipeline(formats=FormatRegistry((ubl, generic)))
    inspection = pipeline.inspect(document)
    assert inspection.formats.ambiguous is True
    assert inspection.select(inspection.formats.candidates[0].candidate_id).explicit is True


def test_compile_resolved_profile_and_catalog_references(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    resolved = make_profile(INVOICE_CHECK, INVOICE_BINDING)
    for source in (resolved, CatalogRef.parse("catalog:demo/profile/invoice@1")):
        plan = scene.pipeline.compile(source, document=document)
        assert plan.nodes["check-invoice"].adapter.adapter_id != "pyxsd.profile.draft"
    by_id = scene.pipeline.compile(
        scene.catalog.get("catalog:demo/profile/invoice@1").id, document=document
    )
    assert str(by_id.nodes["check-invoice"].adapter.record_id) == "catalog:demo/schema/invoice@1"
    result = scene.pipeline.run(by_id, document)
    assert result.validity is Validity.VALID
    # A catalog-only pipeline composes its default catalog policy.
    bare = Pipeline(catalog=scene.catalog, providers=scene.registry)
    assert bare.compile(resolved, document=document).terminal == "bind-invoice"


def test_route_profile_with_independent_validations_and_bind(tmp_path):
    scene = make_facade(tmp_path, edge("direct", declarations=PORTS))
    document = invoice()
    resolved = make_profile(
        INVOICE_CHECK,
        ActionSpec("check-second", "validate", {"schema": "schema/invoice@1"}),
        INVOICE_BINDING,
        bindings=("invoice",),
    )
    routes = scene.pipeline.routes(document, PDF, source=UBL, profile=resolved)
    (candidate,) = routes.available
    assert {candidate.plan.nodes[gate].action for gate in candidate.gates} == {
        "check-invoice",
        "check-second",
    }
    result = scene.pipeline.run_route(candidate, document)
    assert result.validity is Validity.VALID
    assert scene.calls == [transform_id("direct")]

    invalid = invoice(INVALID)
    (blocked_candidate,) = scene.pipeline.routes(
        invalid, PDF, source=UBL, profile=resolved
    ).available
    invalid_result = scene.pipeline.run_route(blocked_candidate, invalid)
    assert invalid_result.validity is Validity.INVALID
    assert invalid_result.actions["route.transform.0"].status is ActionStatus.BLOCKED
    assert scene.calls == [transform_id("direct")]


def test_route_profile_with_two_validations_without_bind(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    resolved = make_profile(
        INVOICE_CHECK,
        ActionSpec("check-second", "validate", {"schema": "schema/invoice@1"}),
    )
    (candidate,) = scene.pipeline.routes(document, PDF, source=UBL, profile=resolved).available
    assert {candidate.plan.nodes[gate].action for gate in candidate.gates} == {"profile.actions"}
    result = scene.pipeline.run_route(candidate, document)
    assert result.validity is Validity.VALID
    assert scene.calls == [transform_id("direct")]


def test_route_profile_authored_group_with_bind_gates_transform(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    resolved = make_profile(
        ActionSpec(
            "checks",
            "group",
            {
                "mode": "all",
                "actions": (
                    INVOICE_CHECK,
                    ActionSpec("check-second", "validate", {"schema": "schema/invoice@1"}),
                    INVOICE_BINDING,
                ),
            },
        ),
        bindings=("invoice",),
    )
    (candidate,) = scene.pipeline.routes(document, PDF, source=UBL, profile=resolved).available
    assert {candidate.plan.nodes[gate].action for gate in candidate.gates} == {"checks"}
    result = scene.pipeline.run_route(candidate, document)
    assert result.validity is Validity.VALID
    assert result.actions["check-second"].validity is Validity.VALID
    assert scene.calls == [transform_id("direct")]


def test_compile_profile_argument_errors(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    resolved = make_profile(INVOICE_CHECK)
    with pytest.raises(PlanDefinitionError, match="document"):
        scene.pipeline.compile(resolved)
    with pytest.raises(PlanDefinitionError, match="document"):
        scene.pipeline.compile(CatalogRef.parse("catalog:demo/profile/invoice@1"))
    with pytest.raises(TypeError, match="bogus"):
        scene.pipeline.compile(resolved, document=document, bogus=1)
    with pytest.raises(TypeError, match="bogus"):
        scene.pipeline.compile(
            CatalogRef.parse("catalog:demo/profile/invoice@1"), document=document, bogus=1
        )
    with pytest.raises(RoutePlanningError) as caught:
        Pipeline().compile(resolved, document=document)
    assert caught.value.code == "catalog-required"
    with pytest.raises(RoutePlanningError) as caught:
        Pipeline().compile(CatalogRef.parse("catalog:demo/profile/invoice@1"), document=document)
    assert caught.value.code == "catalog-required"
    with pytest.raises(TypeError, match="not a profile"):
        scene.pipeline.compile(CatalogRef.parse("catalog:demo/format/ubl@1"), document=document)
    with pytest.raises(KeyError):
        scene.pipeline.compile(CatalogRef.parse("catalog:demo/profile/absent@1"), document=document)


def association_document(tmp_path, body=VALID):
    (tmp_path / "hint.xsd").write_bytes(XSD_BYTES)
    (tmp_path / "view.xsl").write_bytes(XSLT_BYTES)
    return invoice(body, pis=MODEL_PI, base=str(tmp_path / "invoice.xml"))


def test_compile_association_program_is_consumed_as_is(tmp_path, monkeypatch):
    scene = make_facade(tmp_path, edge("direct"), policy=LocalFiles())
    document = association_document(tmp_path)
    profile = make_profile(INVOICE_CHECK)
    program = AssociationCompiler(resource_policy=LocalFiles()).compile(
        document, profile=profile, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    assert [validation.id for validation in program.validations] == ["association-0001"]

    def forbidden(*args, **kwargs):
        pytest.fail("an AssociationProgram must not be rediscovered")

    monkeypatch.setattr(AssociationCompiler, "compile", forbidden)
    with pytest.raises(TypeError, match="association_settings"):
        scene.pipeline.compile(
            program,
            document=document,
            association_settings=AssociationSettings(hints=HintMode.OFF),
        )
    with pytest.raises(PlanDefinitionError, match="document"):
        scene.pipeline.compile(program)
    plan = scene.pipeline.compile(program, document=document)
    assert program.profile is profile
    node = plan.nodes["association-0001"]
    assert node.adapter.association is program.validations[0]
    assert plan.nodes["check-invoice"].adapter.action is INVOICE_CHECK
    result = scene.pipeline.run(plan, document)
    assert result.validity is Validity.VALID


def test_compile_association_program_without_catalog_or_policy(tmp_path):
    document = invoice(pis=MODEL_PI)
    program = AssociationCompiler().compile(document)
    plan = Pipeline().compile(program, document=document)
    result = Pipeline().run(plan, document)
    assert result.validity is Validity.NOT_EVALUATED
    # A plain caller policy serves a profile-free program without a catalog.
    enabled_doc = association_document(tmp_path)
    enabled = AssociationCompiler(resource_policy=LocalFiles()).compile(
        enabled_doc, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    plan = Pipeline(resource_policy=LocalFiles()).compile(enabled, document=enabled_doc)
    assert plan.nodes["association-0001"].adapter.association is enabled.validations[0]


@pytest.mark.parametrize(
    "actions",
    [
        [INVOICE_CHECK, ActionSpec("bind-invoice", "bind", {"from": "check-invoice"})],
        [
            ActionSpec(
                "choose",
                "group",
                {
                    "actions": (
                        INVOICE_CHECK,
                        ActionSpec("second", "validate", {"schema": "schema/invoice@1"}),
                    ),
                    "mode": "capability_fallback",
                    "capability_fallback": {
                        "codes": ["unavailable"],
                        "capabilities": ["validate.xsd"],
                    },
                },
            )
        ],
        [ActionSpec("read", "import", {"importer": "test", "select": "/invoice"})],
    ],
)
def test_compile_association_terminal_limitation_is_structured(tmp_path, actions):
    actions_registry = ActionAdapterRegistry(
        importers={"test": lambda **_: SimpleNamespace(adapter_id="test.dummy")}
    )
    scene = make_facade(tmp_path, edge("direct"), policy=LocalFiles(), actions=actions_registry)
    document = association_document(tmp_path)
    profile = make_profile(*actions)
    program = AssociationCompiler(resource_policy=LocalFiles()).compile(
        document, profile=profile, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.compile(program, document=document)
    assert type(caught.value) is RoutePlanningError
    assert caught.value.code == "plan-invalid"
    assert "separate plans" in caught.value.remediation.summary
    assert program.profile is profile
    assert program.profile.actions == profile.actions
    # The same bind profile without association validations compiles normally.
    bind_profile = make_profile(INVOICE_CHECK, INVOICE_BINDING)
    bare = replace(
        AssociationCompiler(resource_policy=LocalFiles()).compile(
            document, profile=bind_profile, settings=AssociationSettings(hints=HintMode.ADDITIVE)
        ),
        validations=(),
    )
    assert scene.pipeline.compile(bare, document=document).terminal == "bind-invoice"


def test_compile_empty_profile_with_association_validation(tmp_path):
    scene = make_facade(tmp_path, edge("direct"), policy=LocalFiles())
    document = association_document(tmp_path)
    program = AssociationCompiler(resource_policy=LocalFiles()).compile(
        document, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    program = replace(program, profile=make_profile())
    plan = scene.pipeline.compile(program, document=document)
    assert plan.terminal == "association-0001"


def test_routes_listing_does_not_execute_and_run_route_provenance(tmp_path):
    scene = make_facade(tmp_path, edge("direct"), version="3.2-test")
    origin = SourceRef("invoice.xml")
    bag = ResourceBag([PipelineResource.from_bytes("note.txt", b"hello", origin=origin)])
    document = invoice(resources=bag)
    routes = scene.pipeline.routes(document, PDF, source=UBL)
    (route,) = routes.available
    assert names(route) == ["direct"]
    assert scene.calls == []
    result = scene.pipeline.run_route(route, document)
    assert scene.calls == [transform_id("direct")]
    assert result.original_document is document
    assert result.final_document.format.catalog_id == PDF.catalog_id
    assert result.final_document.xdm[0].value.to_bytes().startswith(b"%PDF-")
    provenance = result.provenance
    assert provenance.route_id == route.id
    assert [item.catalog_id for item in provenance.intermediate_formats] == [
        UBL.catalog_id,
        PDF.catalog_id,
    ]
    assert provenance.resource_hashes == (("note.txt", sha256(b"hello").hexdigest()),)
    assert [probe.observed_version for probe in provenance.provider_probes] == ["3.2-test"]
    assert transform_id("direct") in provenance.adapter_ids


def test_run_route_chain_exposes_intermediates(tmp_path):
    scene = make_facade(
        tmp_path,
        edge("to-xhtml", output="xhtml").replace(
            'capability = "convert"', 'capability = "transform.xslt"'
        ),
        edge("to-pdf", input="xhtml").replace(
            'capability = "convert"', 'capability = "render.html.pdf"'
        ),
    )
    document = invoice()
    (route,) = scene.pipeline.routes(document, PDF, source=UBL).available
    assert names(route) == ["to-xhtml", "to-pdf"]
    result = scene.pipeline.run_route(route, document)
    assert [item.catalog_id for item in result.provenance.intermediate_formats] == [
        UBL.catalog_id,
        XHTML.catalog_id,
        PDF.catalog_id,
    ]
    assert scene.calls == [transform_id("to-xhtml"), transform_id("to-pdf")]


def test_run_transforms_direct_and_chain_without_generic_search(tmp_path, monkeypatch):
    scene = make_facade(
        tmp_path,
        edge("direct"),
        edge("to-xhtml", output="xhtml").replace(
            'capability = "convert"', 'capability = "transform.xslt"'
        ),
        edge("to-pdf", input="xhtml").replace(
            'capability = "convert"', 'capability = "render.html.pdf"'
        ),
    )
    document = invoice()

    def forbidden_routes(*args, **kwargs):
        pytest.fail("run_transforms must not call generic route ranking")

    monkeypatch.setattr(RoutePlanner, "routes", forbidden_routes)
    direct = scene.pipeline.run_transforms(
        document, (CatalogRef.parse(transform_id("direct")),), source=UBL
    )
    assert direct.final_document.format.catalog_id == PDF.catalog_id
    assert direct.provenance.route_id
    chain = scene.pipeline.run_transforms(
        document, (transform_id("to-xhtml"), transform_id("to-pdf")), source=UBL
    )
    assert [item.catalog_id for item in chain.provenance.intermediate_formats] == [
        UBL.catalog_id,
        XHTML.catalog_id,
        PDF.catalog_id,
    ]
    assert scene.calls == [
        transform_id("direct"),
        transform_id("to-xhtml"),
        transform_id("to-pdf"),
    ]


def test_run_transforms_real_xslt_then_pdf_chain(tmp_path):
    (tmp_path / "view.xsl").write_bytes(XSLT_BYTES)
    scene = make_facade(
        tmp_path,
        edge("to-xhtml", output="xhtml", provider="xslt").replace(
            'capability = "convert"',
            'capability = "transform.xslt"\nsettings = { stylesheet = "resource/view@1" }',
        ),
        edge("to-pdf", input="xhtml").replace(
            'capability = "convert"', 'capability = "render.html.pdf"'
        ),
        declarations=f"""
[providers.xslt]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-xslt"
capabilities = ["transform.xslt"]

[resources.view]
revision = "1"
path = "view.xsl"
media_type = "application/xslt+xml"
sha256 = "{sha256(XSLT_BYTES).hexdigest()}"
""",
        register_xslt=True,
    )
    document = invoice()
    result = scene.pipeline.run_transforms(
        document, (transform_id("to-xhtml"), transform_id("to-pdf")), source=UBL
    )
    assert [item.catalog_id for item in result.provenance.intermediate_formats] == [
        UBL.catalog_id,
        XHTML.catalog_id,
        PDF.catalog_id,
    ]
    assert result.final_document.format.catalog_id == PDF.catalog_id
    assert scene.calls == [transform_id("to-pdf")]


@pytest.mark.parametrize(
    "chain",
    [
        (),
        (transform_id("to-pdf"), transform_id("to-xhtml")),
        (transform_id("to-pdf"),),
        (transform_id("render"),),
        (transform_id("absent"),),
    ],
)
def test_run_transforms_rejects_invalid_chains(tmp_path, chain):
    scene = make_facade(
        tmp_path,
        edge("to-xhtml", output="xhtml"),
        edge("to-pdf", input="xhtml"),
        edge("render", declarations=PORTS),
    )
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_transforms(invoice(), chain, source=UBL)
    assert caught.value.code == "transform-chain-invalid"
    assert scene.calls == []
    with pytest.raises(TypeError):
        scene.pipeline.run_transforms(invoice(), transform_id("to-pdf"), source=UBL)  # type: ignore[arg-type]


def test_generic_target_never_executes_from_a_single_candidate(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    routes = scene.pipeline.routes(document, PDF, source=UBL)
    assert len(routes.available) == 1
    assert scene.calls == []
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_transforms(document, (), source=UBL)
    assert caught.value.code == "transform-chain-invalid"
    assert scene.calls == []


def test_blocked_route_and_blocked_chain_are_refused(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    provider = scene.catalog.get("catalog:demo/provider/main@1")
    scene.registry.register(
        provider,
        lambda: FakeProvider(scene.calls, available=False),
    )
    document = invoice()
    routes = scene.pipeline.routes(document, PDF, source=UBL)
    assert not routes.available
    (blocked,) = routes.blocked
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(blocked, document)
    assert caught.value.code == "route-blocked"
    assert "Configure the fake provider." in caught.value.remediation.summary
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_transforms(document, (transform_id("direct"),), source=UBL)
    assert caught.value.code == "route-blocked"
    forged = replace(blocked, remediation=())
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(forged, document)
    assert caught.value.code == "route-blocked"
    assert "blocked" in str(caught.value)
    assert scene.calls == []


def test_provider_capability_is_rechecked_at_execution(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    (route,) = scene.pipeline.routes(document, PDF, source=UBL).available
    provider = scene.catalog.get("catalog:demo/provider/main@1")
    scene.registry.register(
        provider, lambda: FakeProvider(scene.calls, available=False, version="2")
    )
    with pytest.raises(PipelineExecutionError) as caught:
        scene.pipeline.run_route(route, document)
    assert isinstance(caught.value.cause, CapabilityUnavailable)
    assert caught.value.cause.capabilities == ("convert",)
    assert scene.calls == []


def test_observed_provider_version_change_is_provenance_only(tmp_path):
    scene = make_facade(tmp_path, edge("direct"), version="1")
    document = invoice()
    (route,) = scene.pipeline.routes(document, PDF, source=UBL).available
    provider = scene.catalog.get("catalog:demo/provider/main@1")
    scene.registry.register(provider, lambda: FakeProvider(scene.calls, version="2"))
    result = scene.pipeline.run_route(route, document)
    assert result.provenance.route_id == route.id
    assert {probe.observed_version for probe in result.provenance.provider_probes} == {"1", "2"}


@pytest.mark.parametrize(
    "variant",
    ["digest", "base", "pi", "steps"],
)
def test_run_route_identity_mismatches_are_refused(tmp_path, variant):
    scene = make_facade(tmp_path, edge("direct"))
    base = (tmp_path / "invoice.xml").as_uri()
    document = invoice(pis=STYLESHEET_PI, base=base, sha="a" * 64)
    (route,) = scene.pipeline.routes(document, PDF, source=UBL).available
    if variant == "digest":
        changed = invoice(pis=STYLESHEET_PI, base=base, sha="b" * 64)
        candidate = route
    elif variant == "base":
        changed = invoice(pis=STYLESHEET_PI, base="https://example.test/other.xml", sha="a" * 64)
        candidate = route
    elif variant == "pi":
        changed = invoice(
            pis=b'<?xml-stylesheet href="other.xsl" type="text/xsl"?>', base=base, sha="a" * 64
        )
        candidate = route
    else:
        changed = document
        candidate = replace(route, steps=(), step_transports=())
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(candidate, changed)
    assert caught.value.code == "route-identity-mismatch"
    assert "routes()" in caught.value.remediation.summary
    assert scene.calls == []


def test_run_route_unknown_and_wrong_types(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    planner = RoutePlanner(
        scene.catalog, providers=scene.registry, resource_policy=scene.catalog_policy
    )
    (foreign,) = planner.routes(document, PDF, source=UBL).available
    with pytest.raises(RoutePlanningError) as caught:
        scene.pipeline.run_route(foreign, document)
    assert caught.value.code == "route-unknown"
    with pytest.raises(TypeError):
        scene.pipeline.run_route(object(), document)  # type: ignore[arg-type]
    assert scene.calls == []


def test_run_route_destination_preflight_before_execution(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    (route,) = scene.pipeline.routes(document, PDF, source=UBL).available
    output = tmp_path / "out.pdf"
    with pytest.raises(DestinationError):
        scene.pipeline.run_route(route, document, destinations={"out": FileDestination(output)})
    assert scene.calls == []
    assert not output.exists()


def test_invalid_gate_blocks_the_transform_and_preserves_the_document(tmp_path):
    scene = make_facade(tmp_path, edge("render", declarations=PORTS))
    profile = make_profile(INVOICE_CHECK, INVOICE_BINDING)
    invalid = invoice(INVALID)
    (route,) = scene.pipeline.routes(invalid, PDF, source=UBL, profile=profile).available
    result = scene.pipeline.run_route(route, invalid)
    assert result.validity is Validity.INVALID
    assert result.original_document is invalid
    assert result.final_document is invalid
    assert result.actions["check-invoice"].validity is Validity.INVALID
    assert result.actions["route.transform.0"].status.value == "blocked"
    assert scene.calls == []
    valid = invoice()
    (valid_route,) = scene.pipeline.routes(valid, PDF, source=UBL, profile=profile).available
    assert scene.pipeline.run_route(valid_route, valid).validity is Validity.VALID
    assert scene.calls == [transform_id("render")]


def test_route_rematerializes_draft_profile_adapters(tmp_path):
    sink_registry = ActionAdapterRegistry(sinks={"xdm-document": lambda **_: XmlFileSink()})
    scene = make_facade(tmp_path, edge("render", declarations=PORTS), actions=sink_registry)
    save = ActionSpec("save", "sink", {"input": "input", "destination": "file"})
    profile = make_profile(INVOICE_CHECK, INVOICE_BINDING, save)
    document = invoice()
    (route,) = scene.pipeline.routes(document, PDF, source=UBL, profile=profile).available
    assert route.plan.nodes["check-invoice"].adapter.adapter_id == "pyxsd.profile.draft"
    result = scene.pipeline.run_route(route, document)
    assert result.validity is Validity.VALID
    assert result.actions["check-invoice"].status.value == "executed"
    assert result.provenance.plan_identity != route.plan.identity
    assert "save" not in result.actions


def test_routes_default_off_and_explicit_association_modes(tmp_path):
    scene = make_facade(tmp_path, edge("direct"), policy=LocalFiles())
    document = association_document(tmp_path)
    (plain,) = scene.pipeline.routes(document, PDF, source=UBL).available
    assert not [node for node in plain.plan.nodes if node.startswith("association-")]
    additive = scene.pipeline.routes(
        document,
        PDF,
        source=UBL,
        association_settings=AssociationSettings(hints=HintMode.ADDITIVE),
    ).available[0]
    assert "association-0001" in additive.plan.nodes
    assert [additive.plan.nodes[gate].action for gate in additive.gates] == ["association-0001"]
    result = scene.pipeline.run_route(additive, document)
    assert result.actions["association-0001"].status.value == "executed"
    profiled = scene.pipeline.routes(
        document,
        PDF,
        source=UBL,
        profile=make_profile(INVOICE_CHECK),
        association_settings=AssociationSettings(hints=HintMode.ADDITIVE),
    ).available[0]
    assert scene.pipeline.run_route(profiled, document).validity is Validity.VALID
    program = AssociationCompiler(resource_policy=LocalFiles()).compile(
        document, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    with pytest.raises(ValueError, match="either"):
        scene.pipeline.routes(
            document,
            PDF,
            source=UBL,
            association_program=program,
            association_settings=AssociationSettings(hints=HintMode.ADDITIVE),
        )


def test_routes_explicit_inspect_shows_disabled_stylesheet_as_blocked(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice(pis=STYLESHEET_PI)
    routes = scene.pipeline.routes(
        document,
        XML,
        source=UBL,
        association_settings=AssociationSettings(hints=HintMode.INSPECT),
    )
    assert not routes.available
    (blocked,) = routes.blocked
    assert blocked.steps[0].capability == "transform.xslt"
    assert scene.calls == []


def test_run_transforms_with_explicit_additive_settings(tmp_path):
    scene = make_facade(tmp_path, edge("direct"), policy=LocalFiles())
    document = association_document(tmp_path)
    plain = scene.pipeline.run_transforms(document, (transform_id("direct"),), source=UBL)
    assert "association-0001" not in plain.actions
    enabled = scene.pipeline.run_transforms(
        document,
        (transform_id("direct"),),
        source=UBL,
        profile=make_profile(INVOICE_CHECK),
        association_settings=AssociationSettings(hints=HintMode.ADDITIVE),
    )
    assert enabled.actions["association-0001"].status.value == "executed"
    assert enabled.actions["check-invoice"].status.value == "executed"


def test_run_route_merges_profile_with_profile_free_program(tmp_path):
    scene = make_facade(tmp_path, edge("direct"), policy=LocalFiles())
    document = association_document(tmp_path)
    program = AssociationCompiler(resource_policy=LocalFiles()).compile(
        document, settings=AssociationSettings(hints=HintMode.DOCUMENT)
    )
    assert program.profile is None
    (route,) = scene.pipeline.routes(
        document,
        PDF,
        source=UBL,
        profile=make_profile(INVOICE_CHECK),
        association_program=program,
    ).available
    result = scene.pipeline.run_route(route, document)
    assert result.validity is Validity.VALID
    assert result.actions["association-0001"].status.value == "executed"
    assert result.actions["check-invoice"].status.value == "executed"


def test_run_route_synthetic_stylesheet_uses_real_xslt(tmp_path):
    scene = make_facade(
        tmp_path,
        declarations="""
[providers.xslt]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-xslt"
capabilities = ["transform.xslt"]
""",
        main_capabilities=("convert", "render.html.pdf"),
        policy=LocalFiles(),
        register_xslt=True,
    )
    (tmp_path / "view.xsl").write_bytes(XSLT_BYTES)
    document = invoice(pis=STYLESHEET_PI, base=str(tmp_path / "invoice.xml"))
    program = AssociationCompiler(resource_policy=LocalFiles()).compile(
        document, settings=AssociationSettings(hints=HintMode.DOCUMENT)
    )
    (route,) = scene.pipeline.routes(
        document, XML, source=UBL, association_program=program
    ).available
    assert route.steps[0].capability == "transform.xslt"
    result = scene.pipeline.run_route(route, document)
    assert result.final_document.format == XML
    assert result.final_document.tree.root_element.local_name == "html"
    assert [item.media_type for item in result.provenance.intermediate_formats] == [
        "application/xml",
        "application/xml",
    ]


def test_run_transforms_replays_synthetic_stylesheet_edge(tmp_path):
    scene = make_facade(
        tmp_path,
        declarations="""
[providers.xslt]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-xslt"
capabilities = ["transform.xslt"]
""",
        main_capabilities=("convert", "render.html.pdf"),
        policy=LocalFiles(),
        register_xslt=True,
    )
    (tmp_path / "view.xsl").write_bytes(XSLT_BYTES)
    document = invoice(pis=STYLESHEET_PI, base=str(tmp_path / "invoice.xml"))
    program = AssociationCompiler(resource_policy=LocalFiles()).compile(
        document, settings=AssociationSettings(hints=HintMode.DOCUMENT)
    )
    (route,) = scene.pipeline.routes(
        document, XML, source=UBL, association_program=program
    ).available
    assert route.steps[0].capability == "transform.xslt"
    result = scene.pipeline.run_transforms(
        document,
        (route.steps[0].transform_id,),
        source=UBL,
        association_program=program,
    )
    assert result.provenance.route_id == route.id
    assert result.final_document.format == XML
    assert result.final_document.tree.root_element.local_name == "html"


def test_profile_and_format_argument_forms(tmp_path):
    scene = make_facade(tmp_path, edge("direct"))
    document = invoice()
    selected = scene.pipeline.inspect(document, source_format=UBL).formats.selected
    assert selected is not None
    by_selection = scene.pipeline.routes(document, PDF, source=selected)
    assert names(by_selection.available[0]) == ["direct"]
    pdf_candidate = scene.pipeline.inspect(document, source_format=PDF).formats.candidates[0]
    by_candidate_target = scene.pipeline.routes(document, pdf_candidate, source=UBL)
    assert names(by_candidate_target.available[0]) == ["direct"]
    pdf_selected = scene.pipeline.inspect(document, source_format=PDF).formats.selected
    assert pdf_selected is not None
    by_selection_target = scene.pipeline.routes(document, pdf_selected, source=UBL)
    assert names(by_selection_target.available[0]) == ["direct"]
    record = ProfileRecord(
        "demo", "invoice", "1", source_format="format/ubl@1", actions=(INVOICE_CHECK,)
    )
    assert scene.pipeline.routes(document, PDF, source=UBL, profile=record).available[0].gates
    by_ref = scene.pipeline.routes(
        document, PDF, source=UBL, profile=CatalogRef.parse("catalog:demo/profile/invoice@1")
    )
    assert by_ref.available[0].gates
    with pytest.raises(TypeError):
        scene.pipeline.routes(document, PDF, source=UBL, profile=object())
    with pytest.raises(TypeError):
        scene.pipeline.routes(document, object(), source=UBL)
    with pytest.raises(TypeError):
        scene.pipeline.routes(document, PDF, source=object())


def test_routes_and_run_transforms_require_a_catalog(tmp_path):
    document = invoice()
    with pytest.raises(RoutePlanningError) as caught:
        Pipeline().routes(document, PDF, source=UBL)
    assert caught.value.code == "catalog-required"
    with pytest.raises(RoutePlanningError) as caught:
        Pipeline().run_transforms(document, (transform_id("direct"),), source=UBL)
    assert caught.value.code == "catalog-required"


def test_no_provider_release_appears_in_a_resource_lock(tmp_path):
    scene = make_facade(tmp_path, edge("direct"), version="9.9-test")
    document = invoice()
    (route,) = scene.pipeline.routes(document, PDF, source=UBL).available
    result = scene.pipeline.run_route(route, document)
    assert result.provenance.provider_probes[0].observed_version == "9.9-test"
    lock = CatalogLock.create(scene.catalog, "catalog:demo/profile/invoice@1")
    assert "9.9-test" not in lock.to_json()


def test_run_provenance_new_fields_are_validated():
    default = RunProvenance("hash", (), (), ())
    assert default.route_id is None
    assert default.intermediate_formats == ()
    assert default.provider_probes == ()
    with pytest.raises(ValueError, match="route_id"):
        RunProvenance("hash", (), (), (), route_id="")
    with pytest.raises(TypeError, match="route_id"):
        RunProvenance("hash", (), (), (), route_id=4)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="intermediate_formats"):
        RunProvenance("hash", (), (), (), intermediate_formats=("x",))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="provider_probes"):
        RunProvenance("hash", (), (), (), provider_probes=(object(),))  # type: ignore[arg-type]
