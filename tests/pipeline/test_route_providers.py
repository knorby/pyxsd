"""Provider availability and D5 evidence at the typed planning boundary."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from io import BytesIO

import pytest
from tests.pipeline.test_routes import (
    PDF,
    UBL,
    XHTML,
    Engine,
    edge,
    make_planner,
    names,
    transform_id,
)

from pyxsd.associations import AssociationCompiler, AssociationSettings, HintMode
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.pipeline.plans import ValidateNode
from pyxsd.pipeline.providers import ProviderTransform
from pyxsd.pipeline.routes import RoutePlanningError
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.xdm.nodes import XdmDocument

XML = FormatRef("application/xml", representation="xdm-document")
PI = b'<?xml-stylesheet href="view.xsl" type="application/xslt+xml"?>'
XSLT = (
    b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0">'
    b'<xsl:template match="/"><result/></xsl:template></xsl:stylesheet>'
)
XSD = (
    b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
    b'<xs:element name="invoice" type="xs:string"/></xs:schema>'
)


def source_with_pis(pis=PI, *, base=None):
    return PipelineDocument(
        (XdmDocument.parse(BytesIO(pis + b"<invoice/>"), base_uri=base),),
        UBL,
        # Hold the admitted source digest constant so PI propagation is observable.
        provenance=DocumentProvenance(SourceRef("invoice", base, "a" * 64)),
    )


class LocalFiles(RemoteResourcePolicy):
    """Read fixture files under a file base URI, as Task 3's stylesheet tests do."""

    def read(self, source, *, base, purpose):
        from pathlib import Path
        from urllib.parse import urlparse

        from pyxsd.resource_policy import ResourceData
        from pyxsd.resource_refs import resolve_reference

        resolved = resolve_reference(source, base=base, resolve_symlinks=False) if base else source
        path = Path(urlparse(resolved).path) if resolved.startswith("file:") else Path(resolved)
        return ResourceData(resolved, path.read_bytes())


def enabled_program(tmp_path, document):
    (tmp_path / "view.xsl").write_bytes(XSLT)
    (tmp_path / "invoice.xsd").write_bytes(XSD)
    return AssociationCompiler(resource_policy=LocalFiles()).compile(
        document,
        settings=AssociationSettings(hints=HintMode.DOCUMENT),
    )


def test_unavailable_provider_only_blocks_its_route_and_never_substitutes(
    tmp_path, source_document
):
    planner = make_planner(
        tmp_path,
        edge("direct", declarations='fidelity = "faithful"'),
        edge("other", provider="alternate", declarations='fidelity = "lossy"'),
    )
    original = planner.routes(source_document, PDF, source=UBL)
    direct = original.available[0]
    provider = planner.catalog.get("catalog:demo/provider/main@1")
    planner.providers.register(
        provider, lambda: Engine(capabilities=("convert", "transform.xslt"), version="2")
    )
    changed_version = planner.routes(source_document, PDF, source=UBL).available[0]
    assert changed_version.id == direct.id
    assert changed_version.probes[0].observed_version == "2"

    planner.providers.register(
        provider,
        lambda: Engine(available=False, capabilities=("convert", "transform.xslt"), version="3"),
    )
    result = planner.routes(source_document, PDF, source=UBL)
    assert names(result.available[0]) == ["other"]
    (blocked,) = result.blocked
    assert blocked.id == direct.id
    assert blocked.plan.identity == direct.plan.identity
    assert blocked.remediation[0].summary == "Configure the selected engine."
    assert isinstance(blocked.plan.nodes[blocked.plan.terminal].adapter, ProviderTransform)

    exact = planner.exact((transform_id("direct"),), source=UBL, document=source_document)
    assert exact.status == "blocked"
    assert names(exact) == ["direct"]
    assert exact.id == direct.id
    assert exact.remediation == blocked.remediation


def test_available_provider_can_lack_the_named_capability(tmp_path, source_document):
    # The registry only reports an adapter available when it provides every
    # capability its record declares, so lack of the *named* capability is
    # exercised through a capability the alternate record does not declare.
    planner = make_planner(
        tmp_path,
        edge("direct", provider="alternate").replace(
            'capability = "convert"', 'capability = "transform.xslt"'
        ),
    )
    provider = planner.catalog.get("catalog:demo/provider/alternate@1")
    (blocked,) = planner.routes(source_document, PDF, source=UBL).blocked
    (probe,) = blocked.probes
    assert probe.available and "transform.xslt" not in probe.capabilities
    assert blocked.remediation[0].capabilities == ("transform.xslt",)
    assert blocked.remediation[0].adapter_id == str(provider.id)


def test_enabled_stylesheet_edge_has_generic_xml_output_without_guessing(tmp_path):
    document = source_with_pis(base=(tmp_path / "invoice.xml").as_uri())
    program = enabled_program(tmp_path, document)
    (stylesheet,) = program.stylesheets
    assert stylesheet.enabled
    planner = make_planner(tmp_path)
    route = planner.routes(document, XML, source=UBL, association_program=program).available[0]
    assert route.steps[0].capability == "transform.xslt"
    assert route.steps[0].output_format == XML
    node = route.plan.nodes[route.plan.terminal]
    assert node.adapter.execution_context.stylesheet is stylesheet
    assert not any(isinstance(node, ValidateNode) for node in route.plan.nodes.values())
    specific = planner.routes(document, XHTML, source=UBL, association_program=program)
    assert not specific.available
    assert specific.blocked[0].steps == route.steps
    assert "application/xml" in specific.blocked[0].remediation[0].summary


def test_exact_replays_synthetic_stylesheet_edge(tmp_path):
    document = source_with_pis(base=(tmp_path / "invoice.xml").as_uri())
    program = enabled_program(tmp_path, document)
    planner = make_planner(tmp_path, edge("direct"))
    generic = planner.routes(document, XML, source=UBL, association_program=program).available[0]
    assert generic.steps[0].capability == "transform.xslt"
    exact = planner.exact(
        (generic.steps[0].transform_id,),
        source=UBL,
        document=document,
        association_program=program,
    )
    assert exact.status == "available"
    assert exact.id == generic.id
    assert exact.steps == generic.steps
    direct = planner.exact(
        (transform_id("direct"),),
        source=UBL,
        document=document,
        association_program=program,
    )
    assert names(direct) == ["direct"]


def test_exact_replays_disabled_stylesheet_as_blocked(tmp_path):
    document = source_with_pis(PI.replace(b"view.xsl", b"#embedded"))
    program = AssociationCompiler().compile(
        document, settings=AssociationSettings(hints=HintMode.INSPECT)
    )
    planner = make_planner(tmp_path)
    generic = planner.routes(document, XML, source=UBL, association_program=program).blocked[0]
    exact = planner.exact(
        (generic.steps[0].transform_id,),
        source=UBL,
        document=document,
        association_program=program,
    )
    assert exact.status == "blocked"
    assert exact.id == generic.id
    assert exact.steps == generic.steps
    assert exact.remediation == generic.remediation


def test_matched_stylesheet_uses_catalog_transform_output(tmp_path):
    document = source_with_pis(base=(tmp_path / "invoice.xml").as_uri())
    program = enabled_program(tmp_path, document)
    (candidate,) = program.stylesheets
    candidate = replace(
        candidate,
        provenance=replace(candidate.provenance, record_id="catalog:demo/resource/view@1"),
    )
    program = replace(program, stylesheets=(candidate,))
    matching = edge(
        "stylesheet",
        output="xhtml",
        declarations='settings = { stylesheet = "resource/view@1" }',
    ).replace('capability = "convert"', 'capability = "transform.xslt"')
    decoy = edge(
        "decoy",
        input="pdf",
        output="xhtml",
        declarations='settings = { stylesheet = "resource/schema@1" }',
    )
    absent = edge(
        "absent",
        input="pdf",
        output="ubl",
        declarations='settings = { stylesheet = "resource/absent@1" }',
    )
    not_resource = edge(
        "not-resource",
        input="pdf",
        output="ubl",
        declarations='settings = { stylesheet = "format/ubl@1" }',
    )
    planner = make_planner(
        tmp_path,
        matching,
        decoy,
        absent,
        not_resource,
        declarations=f"""
[resources.view]
revision = "1"
path = "view.xsl"
media_type = "application/xslt+xml"
sha256 = "{sha256(XSLT).hexdigest()}"
""",
    )
    planner.providers.register(
        planner.catalog.get("catalog:demo/provider/main@1"),
        lambda: Engine(capabilities=("convert", "transform.xslt")),
    )
    result = planner.routes(document, XHTML, source=UBL, association_program=program)
    (route,) = result.available
    assert names(route) == ["stylesheet"]
    assert route.plan.nodes[route.plan.terminal].adapter.execution_context.stylesheet is candidate
    exact = planner.exact(
        (transform_id("stylesheet"),),
        document=document,
        source=UBL,
        association_program=program,
    )
    assert exact.id == route.id


@pytest.mark.parametrize("href, reason", [("view.xsl", "disabled"), ("#embedded", "fragment")])
def test_disabled_stylesheet_stays_visible_and_fragment_is_never_read(tmp_path, href, reason):
    document = source_with_pis(PI.replace(b"view.xsl", href.encode()))
    planner = make_planner(tmp_path)
    settings = AssociationSettings(hints=HintMode.INSPECT)
    program = AssociationCompiler().compile(document, settings=settings)
    routes = planner.routes(document, XML, source=UBL, association_program=program)
    assert not routes.available
    (blocked,) = routes.blocked
    (candidate,) = program.stylesheets
    assert candidate.unsupported_reason in blocked.remediation[0].summary
    assert reason in blocked.remediation[0].summary.lower()
    assert not any(isinstance(node, ValidateNode) for node in blocked.plan.nodes.values())


def test_route_identity_includes_pi_target_content_base_and_digest(tmp_path):
    planner = make_planner(tmp_path, edge("direct"))
    document = source_with_pis(base="https://example.test/a/invoice.xml")

    def identity(source):
        return planner.routes(source, PDF, source=UBL).available[0].id

    baseline = identity(document)
    changes = (
        source_with_pis(
            PI.replace(b"xml-stylesheet", b"xml-model"), base=document.provenance.source.base_uri
        ),
        source_with_pis(
            PI.replace(b"view.xsl", b"also.xsl"), base=document.provenance.source.base_uri
        ),
        source_with_pis(base="https://example.test/b/invoice.xml"),
        PipelineDocument(
            document.xdm,
            document.format,
            provenance=DocumentProvenance(replace(document.provenance.source, sha256="b" * 64)),
        ),
    )
    assert all(identity(changed) != baseline for changed in changes)


def test_route_identity_includes_resolved_association_uris_and_digests(tmp_path):
    document = source_with_pis(
        b'<?xml-model href="invoice.xsd" schematypens="http://www.w3.org/2001/XMLSchema"?>' + PI,
        base=(tmp_path / "invoice.xml").as_uri(),
    )
    program = enabled_program(tmp_path, document)
    planner = make_planner(tmp_path, edge("direct"))
    (validation,) = program.validations
    (stylesheet,) = program.stylesheets

    def identity(selected_program):
        return (
            planner.routes(
                document,
                PDF,
                source=UBL,
                association_program=selected_program,
            )
            .available[0]
            .id
        )

    baseline = identity(program)
    for name, item in (("validations", validation), ("stylesheets", stylesheet)):
        alternate = (tmp_path / "alternate.xml").as_uri()
        uri_change = replace(
            item, resolved_uri=alternate, provenance=replace(item.provenance, final_uri=alternate)
        )
        alternate_digest = "b" * 64
        digest_change = replace(
            item, provenance=replace(item.provenance, content_sha256=alternate_digest)
        )
        if name == "stylesheets":
            digest_change = replace(digest_change, content_sha256=alternate_digest)
        assert identity(replace(program, **{name: (uri_change,)})) != baseline
        assert identity(replace(program, **{name: (digest_change,)})) != baseline


def test_enabled_associations_must_be_resolved_before_planning(tmp_path, source_document):
    planner = make_planner(tmp_path, edge("direct"))
    for hints in (HintMode.DOCUMENT, HintMode.INSPECT):
        with pytest.raises(RoutePlanningError) as caught:
            planner.routes(
                source_document,
                PDF,
                source=UBL,
                association_settings=AssociationSettings(hints=hints),
            )
        assert caught.value.code == "association-program-required"
    off = planner.routes(
        source_document,
        PDF,
        source=UBL,
        association_settings=AssociationSettings(hints=HintMode.OFF),
    )
    assert names(off.available[0]) == ["direct"]


def test_stylesheet_without_xslt_provider_is_blocked(tmp_path):
    document = source_with_pis(base=(tmp_path / "invoice.xml").as_uri())
    program = enabled_program(tmp_path, document)
    planner = make_planner(tmp_path, main_capabilities=("convert",))
    routes = planner.routes(document, XML, source=UBL, association_program=program)
    assert not routes.available
    (blocked,) = routes.blocked
    assert blocked.steps[0].capability == "transform.xslt"
    assert "transform.xslt" in blocked.remediation[0].summary


def test_matched_stylesheet_by_url_and_digest(tmp_path):
    document = source_with_pis(base=(tmp_path / "invoice.xml").as_uri())
    program = enabled_program(tmp_path, document)
    (candidate,) = program.stylesheets
    assert candidate.provenance.record_id is None
    url = "https://styles.test/view.xsl"
    candidate = replace(
        candidate,
        resolved_uri=url,
        provenance=replace(candidate.provenance, final_uri=url),
    )
    program = replace(program, stylesheets=(candidate,))
    matching = edge(
        "stylesheet",
        output="xhtml",
        declarations='settings = { stylesheet = "catalog:demo/resource/view@1" }',
    ).replace('capability = "convert"', 'capability = "transform.xslt"')
    planner = make_planner(
        tmp_path,
        matching,
        declarations=f"""
[resources.view]
revision = "1"
url = "{url}"
media_type = "application/xslt+xml"
sha256 = "{sha256(XSLT).hexdigest()}"
""",
    )
    result = planner.routes(document, XHTML, source=UBL, association_program=program)
    (route,) = result.available
    assert names(route) == ["stylesheet"]
    assert route.plan.nodes[route.plan.terminal].adapter.execution_context.stylesheet is candidate


def test_association_validation_id_collision_is_a_definition_error(tmp_path):
    from pyxsd.catalog.records import ActionSpec

    document = source_with_pis(
        b'<?xml-model href="invoice.xsd" schematypens="http://www.w3.org/2001/XMLSchema"?>' + PI,
        base=(tmp_path / "invoice.xml").as_uri(),
    )
    program = enabled_program(tmp_path, document)
    (validation,) = program.validations
    colliding = ActionSpec(validation.id, "validate", {"schema": "schema/invoice@1"})
    from tests.pipeline.test_routes import profile as make_profile

    planner = make_planner(tmp_path, edge("direct"))
    with pytest.raises(RoutePlanningError, match="collides") as caught:
        planner.routes(
            document,
            PDF,
            source=UBL,
            profile=make_profile(colliding),
            association_program=program,
        )
    assert caught.value.code == "route-definition-invalid"


def test_program_profile_supplies_gates(tmp_path, source_document):
    from tests.pipeline.test_routes import INVOICE_BINDING, INVOICE_CHECK, PORTS, profile

    (tmp_path / "invoice.xml").write_bytes(b"<invoice><amount>2</amount></invoice>")
    document = PipelineDocument(
        (XdmDocument.parse(BytesIO(b"<invoice/>")),),
        UBL,
        provenance=DocumentProvenance(
            SourceRef("invoice", (tmp_path / "invoice.xml").as_uri(), "a" * 64)
        ),
    )
    program = AssociationCompiler(resource_policy=RemoteResourcePolicy()).compile(
        document,
        profile=profile(INVOICE_CHECK, INVOICE_BINDING),
        settings=AssociationSettings(hints=HintMode.DOCUMENT),
    )
    planner = make_planner(tmp_path, edge("render", declarations=PORTS))
    routes = planner.routes(document, PDF, source=UBL, association_program=program)
    assert routes.available[0].gates


def test_disabled_candidate_without_reason_uses_fallback_summary(tmp_path, source_document):
    planner = make_planner(tmp_path)
    document = source_with_pis(PI)
    program = AssociationCompiler().compile(
        document, settings=AssociationSettings(hints=HintMode.INSPECT)
    )
    (candidate,) = program.stylesheets
    program = replace(program, stylesheets=(replace(candidate, unsupported_reason=None),))
    routes = planner.routes(document, XML, source=UBL, association_program=program)
    assert "not enabled" in routes.blocked[0].remediation[0].summary
