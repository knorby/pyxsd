"""Real XRechnung proof: native validation, both PDF routes, failure modes.

All runs use the installed catalog, the verified upstream archives, and
the real WeasyPrint/ReportLab renderers. This module never skips: missing
native libraries or assets fail the session fixtures outright. Each full
route execution re-runs the XRechnung Schematron ruleset and takes on the
order of a minute; module fixtures share each execution across tests.
"""

from __future__ import annotations

import hashlib
import io
import re
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from pypdf import PdfReader

try:
    from conftest import (
        CHAINED_IMPLEMENTATION,
        CHAINED_IMPLEMENTATION_V2,
        DIRECT_IMPLEMENTATION,
        FORMULA,
        NESTED_IMPLEMENTATION,
        NS,
        PDF_FORMAT,
        SAMPLE_ENTRY_SHA256,
        UBL_FORMAT,
        UPSTREAM_IDS,
        invoice_document,
        make_pipeline,
        pdf_bytes,
        pdf_text,
    )
except ImportError:
    from catalog.tests.conftest import (
        CHAINED_IMPLEMENTATION,
        CHAINED_IMPLEMENTATION_V2,
        DIRECT_IMPLEMENTATION,
        FORMULA,
        NESTED_IMPLEMENTATION,
        NS,
        PDF_FORMAT,
        SAMPLE_ENTRY_SHA256,
        UBL_FORMAT,
        UPSTREAM_IDS,
        invoice_document,
        make_pipeline,
        pdf_bytes,
        pdf_text,
    )
from pyxsd.catalog import (
    CatalogResourcePolicy,
    FetchMode,
    ResourceCache,
    ResourceLimits,
    VerifiedResourceStore,
    build_bundle,
    import_bundle,
    resolve_formula,
)
from pyxsd.pipeline import (
    AdapterContext,
    BindingView,
    DocumentProvenance,
    GateNode,
    GroupMode,
    GroupNode,
    SourceRef,
    TransformInput,
    TransformNode,
    ValidateNode,
    Validity,
)
from pyxsd.pipeline.providers import ProviderExecutionContext
from pyxsd.pipeline.routes import RoutePlanningError
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schema import Schema
from pyxsd.xdm.nodes import XdmDocument

UBL_XSD_RESOURCE = UPSTREAM_IDS[0]
EN16931_RESOURCE = UPSTREAM_IDS[1]
XRECHNUNG_RESOURCE = UPSTREAM_IDS[2]
SAMPLE_RESOURCE = UPSTREAM_IDS[3]
VALIDATION_RESOURCES = {UBL_XSD_RESOURCE, EN16931_RESOURCE, XRECHNUNG_RESOURCE}
PACKAGE_RESOURCES = (
    f"{NS}/resource/ubl-oasis-catalog@1",
    f"{NS}/resource/ubl-invoice-xhtml-xsl@1",
    f"{NS}/resource/xrechnung-invoice-css@1",
)
DIRECT_TRANSFORM = f"{NS}/transform/xrechnung-reportlab-pdf@1"
XHTML_TRANSFORM = f"{NS}/transform/ubl-invoice-xhtml@1"
RESOURCES_TRANSFORM = f"{NS}/transform/xhtml-resources@1"
RESOURCES_TRANSFORM_V2 = f"{NS}/transform/xhtml-resources@2"
WEASYPRINT_TRANSFORM = f"{NS}/transform/xhtml-pdf@1"
WEASYPRINT_TRANSFORM_V2 = f"{NS}/transform/xhtml-pdf@2"
VALIDATION_ACTIONS = ("ubl-xsd", "en16931", "xrechnung-rules")


@pytest.mark.parametrize(
    "implementation",
    [DIRECT_IMPLEMENTATION, CHAINED_IMPLEMENTATION, CHAINED_IMPLEMENTATION_V2],
)
def test_pdf_routes_use_the_invoice_valid_gate(catalog, assets, implementation):
    pipeline = make_pipeline(catalog, assets.store)
    document = invoice_document(assets.sample_xml)
    listed = pipeline.routes(
        document, PDF_FORMAT, source=UBL_FORMAT, formula=FORMULA, implementation=implementation
    )
    assert listed.available, [item.remediation for item in listed.blocked]
    (candidate,) = listed.available
    gate_ids = ("invoice-valid", "invoice-valid.2", "invoice-valid.3")
    assert candidate.gates == gate_ids, candidate.id
    first = candidate.plan.nodes["route.transform.0"]
    assert isinstance(first, TransformNode) and first.gates == gate_ids
    nodes = candidate.plan.nodes.values()
    assert tuple(node.action for node in nodes if isinstance(node, GateNode)) == VALIDATION_ACTIONS
    assert {node.id for node in nodes if isinstance(node, ValidateNode)} == set(VALIDATION_ACTIONS)
    assert all(node.mode == GroupMode.ALL for node in nodes if isinstance(node, GroupNode))


def run_formula(pipeline, document, implementation):
    """List routes for one implementation and execute the available one."""
    listed = pipeline.routes(
        document, PDF_FORMAT, source=UBL_FORMAT, formula=FORMULA, implementation=implementation
    )
    assert listed.available, [item.remediation for item in listed.blocked]
    (candidate,) = listed.available
    return candidate, pipeline.run_route(candidate, document)


def _invalid_xml(sample_xml: bytes) -> bytes:
    mutated = sample_xml.replace(b">336.9<", b">999.9<")
    assert mutated != sample_xml and mutated.count(b"999.9") == 2
    return mutated


@pytest.fixture(scope="module")
def direct_run(catalog, assets):
    pipeline = make_pipeline(catalog, assets.store)
    document = invoice_document(assets.sample_xml)
    candidate, result = run_formula(pipeline, document, DIRECT_IMPLEMENTATION)
    return SimpleNamespace(candidate=candidate, result=result, document=document, pipeline=pipeline)


@pytest.fixture(scope="module")
def chained_run(catalog, assets):
    pipeline = make_pipeline(catalog, assets.store)
    document = invoice_document(assets.sample_xml)
    candidate, result = run_formula(pipeline, document, CHAINED_IMPLEMENTATION)
    return SimpleNamespace(candidate=candidate, result=result, document=document, pipeline=pipeline)


@pytest.fixture(scope="module")
def chained_v2_run(catalog, assets):
    pipeline = make_pipeline(catalog, assets.store)
    document = invoice_document(assets.sample_xml)
    candidate, result = run_formula(pipeline, document, CHAINED_IMPLEMENTATION_V2)
    return SimpleNamespace(candidate=candidate, result=result, document=document, pipeline=pipeline)


@pytest.fixture(scope="module")
def direct_invalid(catalog, assets):
    pipeline = make_pipeline(catalog, assets.store)
    document = invoice_document(_invalid_xml(assets.sample_xml))
    candidate, result = run_formula(pipeline, document, DIRECT_IMPLEMENTATION)
    return SimpleNamespace(candidate=candidate, result=result, document=document)


@pytest.fixture(scope="module")
def chained_invalid(catalog, assets):
    pipeline = make_pipeline(catalog, assets.store)
    document = invoice_document(_invalid_xml(assets.sample_xml))
    candidate, result = run_formula(pipeline, document, CHAINED_IMPLEMENTATION)
    return SimpleNamespace(candidate=candidate, result=result, document=document)


@pytest.fixture(scope="module")
def chained_v2_invalid(catalog, assets):
    pipeline = make_pipeline(catalog, assets.store)
    document = invoice_document(_invalid_xml(assets.sample_xml))
    candidate, result = run_formula(pipeline, document, CHAINED_IMPLEMENTATION_V2)
    return SimpleNamespace(candidate=candidate, result=result, document=document)


@pytest.fixture(scope="module")
def composition(catalog, assets):
    """The XHTML composition chain with no renderer entry points installed."""
    from pyxsd_catalog.adapters.xhtml import XhtmlResourcesProvider

    from pyxsd.pipeline.xslt import XsltProvider
    from pyxsd.providers import ProviderRegistry

    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    providers.register(catalog.get(f"{NS}/provider/xslt@builtin-1"), XsltProvider)
    providers.register(
        catalog.get(f"{NS}/provider/xhtml-resources@formula-1"), XhtmlResourcesProvider
    )
    pipeline = make_pipeline(catalog, assets.store, providers=providers)
    document = invoice_document(assets.sample_xml)
    result = pipeline.run_transforms(
        document, [XHTML_TRANSFORM, RESOURCES_TRANSFORM], source=UBL_FORMAT
    )
    return SimpleNamespace(result=result, providers=providers, document=document)


@pytest.fixture(scope="module")
def composition_v2(catalog, assets):
    """The generalized XHTML composition chain with no renderer entry points."""
    from pyxsd_catalog.adapters.xhtml import XhtmlResourcesProvider

    from pyxsd.pipeline.xslt import XsltProvider
    from pyxsd.providers import ProviderRegistry

    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: [])
    providers.register(catalog.get(f"{NS}/provider/xslt@builtin-1"), XsltProvider)
    providers.register(
        catalog.get(f"{NS}/provider/xhtml-resources@formula-1"), XhtmlResourcesProvider
    )
    pipeline = make_pipeline(catalog, assets.store, providers=providers)
    document = invoice_document(assets.sample_xml)
    result = pipeline.run_transforms(
        document, [XHTML_TRANSFORM, RESOURCES_TRANSFORM_V2], source=UBL_FORMAT
    )
    return SimpleNamespace(result=result, providers=providers, document=document)


# ---------------------------------------------------------------------------
# 1. Native validation
# ---------------------------------------------------------------------------


def test_en16931_resource_uses_native_five_include_source(catalog, assets):
    record = catalog.get(EN16931_RESOURCE)
    assert record.archive_entry == "schematron/EN16931-UBL-validation.sch"
    assert record.entry_sha256 == "210bcd857ff342841e341b6e27ab9b0bb806e2a2ae4235451d57bc8ab541f75a"
    source = assets.store.cached(
        record, provenance=record.provenance, authorize=lambda _r, _o: None
    )
    assert source is not None and source.digest == record.entry_sha256

    root = ET.fromstring(source.read_bytes())
    assert [
        include.attrib["href"]
        for include in root.findall("{http://purl.oclc.org/dsdl/schematron}include")
    ] == [
        "abstract/EN16931-model.sch",
        "abstract/EN16931-syntax.sch",
        "UBL/EN16931-UBL-model.sch",
        "UBL/EN16931-UBL-syntax.sch",
        "codelist/EN16931-UBL-codes.sch",
    ]


def test_native_validation_runs_all_three_schemas_and_preserves_original(
    direct_run, assets, catalog
):
    result, document = direct_run.result, direct_run.document
    from pyxsd.schematron.model import SchematronReport
    from pyxsd.validation import ValidationReport as NativeDocumentReport

    for action_id in VALIDATION_ACTIONS:
        action = result.actions[action_id]
        assert action.status.value == "executed", action_id
        assert action.validity is Validity.VALID, action_id
        reports = [r for r in result.native_reports[action_id] if r is not None]
        assert reports, action_id
    (xsd_report,) = [r for r in result.native_reports["ubl-xsd"] if r is not None]
    assert isinstance(xsd_report, NativeDocumentReport)
    for action_id in ("en16931", "xrechnung-rules"):
        (report,) = [r for r in result.native_reports[action_id] if r is not None]
        assert isinstance(report, SchematronReport), action_id
    en16931_report = result.native_reports["en16931"][0]
    assert en16931_report.is_valid is True
    # Strict native verdict retained: the sample trips only the advisory
    # BR-DE-TMP-32 information rule, so the native report is invalid while
    # the profile's explicit advisory policy keeps the action valid.
    xrechnung_report = result.native_reports["xrechnung-rules"][0]
    assert xrechnung_report.is_valid is False
    assert xrechnung_report.failed_assertions
    assert all(
        outcome.flags and all(token in ("warning", "information") for token in outcome.flags)
        for outcome in xrechnung_report.failed_assertions
    )
    assert result.actions["ubl"].status.value == "executed"
    assert result.provenance.adapter_ids.count("pyxsd.schematron") >= 1

    assert result.original_document.xdm is document.xdm
    assert result.final_document.format.catalog_id == f"{NS}/format/pdf@1"

    # The payable lexical value stays exactly "336.9" in the source document.
    root = ET.fromstring(assets.sample_xml)
    payable = root.find(
        ".//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}"
        "LegalMonetaryTotal/{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}"
        "PayableAmount"
    )
    assert payable is not None and payable.text == "336.9"
    record = catalog.get(SAMPLE_RESOURCE)
    assert record.entry_sha256 == SAMPLE_ENTRY_SHA256


# ---------------------------------------------------------------------------
# 2. Invalid invoice blocks both sinks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fixture_name", ["direct_invalid", "chained_invalid", "chained_v2_invalid"]
)
def test_invalid_invoice_blocks_both_sinks(request, fixture_name):
    run = request.getfixturevalue(fixture_name)
    result = run.result
    assert result.validity is Validity.INVALID
    assert result.actions["en16931"].validity is Validity.INVALID
    assert result.actions["ubl-xsd"].validity is Validity.VALID
    for action_id in VALIDATION_ACTIONS:
        assert result.actions[action_id].status.value == "executed"
        (report,) = result.native_reports[action_id]
        assert report is not None
    transform_actions = [
        action_id for action_id in result.actions if action_id.startswith("route.transform")
    ]
    assert transform_actions
    for action_id in transform_actions:
        assert result.actions[action_id].status.value == "blocked", action_id
    # No PDF: the final document is still the original UBL invoice.
    assert result.final_document is run.document
    assert result.final_document.format.catalog_id == f"{NS}/format/ubl-invoice@1"
    assert result.final_document.format.representation == "xdm-document"


# ---------------------------------------------------------------------------
# 3. Direct ReportLab route
# ---------------------------------------------------------------------------


def test_direct_reportlab_route(direct_run, catalog):
    result = direct_run.result
    pdf = pdf_bytes(result)
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    text = pdf_text(pdf)
    # ReportLab formats the exact lexical "336.9" to two decimals at render time.
    assert "336.90" in text
    assert "[Seller trading name]" in text
    assert "[Buyer name]" in text

    provenance = result.provenance
    assert provenance.formula_id == FORMULA
    assert provenance.implementation_id == DIRECT_IMPLEMENTATION
    assert provenance.transform_ids == (DIRECT_TRANSFORM,)
    assert provenance.transport == "in-process"
    assert provenance.step_transports == ("in-process",)
    assert DIRECT_TRANSFORM in provenance.adapter_ids
    resources = {
        (name, resource_id): digest for name, resource_id, digest in provenance.formula_resources
    }
    for name, resource_id in [
        ("ubl-catalog", PACKAGE_RESOURCES[0]),
        ("invoice-xhtml-xsl", PACKAGE_RESOURCES[1]),
        ("invoice-css", PACKAGE_RESOURCES[2]),
    ]:
        record = catalog.get(resource_id)
        assert resources[(name, resource_id)] == record.sha256
    binding = result.bindings["ubl"]
    assert binding.name == "ubl" and binding.source_action == "ubl-xsd"


# ---------------------------------------------------------------------------
# 4. Chained WeasyPrint route
# ---------------------------------------------------------------------------


def test_chained_weasyprint_route(chained_run, catalog):
    result = chained_run.result
    pdf = pdf_bytes(result)
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    text = pdf_text(pdf)
    # The XHTML route emits the document's exact lexical values.
    assert "336.9" in text
    assert "[Seller trading name]" in text
    assert "[Buyer name]" in text
    assert "123456XX" in text

    provenance = result.provenance
    assert provenance.formula_id == FORMULA
    assert provenance.implementation_id == CHAINED_IMPLEMENTATION
    assert provenance.transform_ids == (XHTML_TRANSFORM, RESOURCES_TRANSFORM, WEASYPRINT_TRANSFORM)
    # The final step is the nested implementation's own transform: the
    # authored @adapter-1 implementation steps exactly that transform.
    nested = catalog.get(NESTED_IMPLEMENTATION)
    assert [str(step.to_id()) for step in nested.steps] == [WEASYPRINT_TRANSFORM]
    assert provenance.transform_ids[-1] == WEASYPRINT_TRANSFORM
    assert provenance.step_transports == ("in-process", "in-process", "in-process")
    assert WEASYPRINT_TRANSFORM in provenance.adapter_ids
    resources = {(name, resource_id) for name, resource_id, _ in provenance.formula_resources}
    assert ("stylesheet", PACKAGE_RESOURCES[2]) in resources
    assert ("ubl-catalog", PACKAGE_RESOURCES[0]) in resources


def test_chained_v2_weasyprint_route(chained_v2_run, catalog):
    result = chained_v2_run.result
    pdf = pdf_bytes(result)
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    text = pdf_text(pdf)
    assert "336.9" in text
    assert "[Seller trading name]" in text
    assert "[Buyer name]" in text
    assert "123456XX" in text

    provenance = result.provenance
    assert provenance.formula_id == FORMULA
    assert provenance.implementation_id == CHAINED_IMPLEMENTATION_V2
    assert provenance.implementation_id != CHAINED_IMPLEMENTATION
    assert provenance.transform_ids == (
        XHTML_TRANSFORM,
        RESOURCES_TRANSFORM_V2,
        WEASYPRINT_TRANSFORM_V2,
    )
    assert provenance.step_transports == ("in-process", "in-process", "in-process")
    assert WEASYPRINT_TRANSFORM_V2 in provenance.adapter_ids
    assert WEASYPRINT_TRANSFORM not in provenance.adapter_ids
    resources = {(name, resource_id) for name, resource_id, _ in provenance.formula_resources}
    assert ("stylesheet", PACKAGE_RESOURCES[2]) in resources
    assert ("ubl-catalog", PACKAGE_RESOURCES[0]) in resources
    assert result.original_document.xdm is chained_v2_run.document.xdm


# ---------------------------------------------------------------------------
# 5. Composition with neither renderer
# ---------------------------------------------------------------------------


def test_composition_without_renderers(composition, catalog):
    for provider_id in (
        f"{NS}/provider/weasyprint@adapter-1",
        f"{NS}/provider/xrechnung-reportlab@adapter-1",
    ):
        probe = composition.providers.probe(provider_id)
        assert probe.available is False, provider_id

    result = composition.result
    final = result.final_document
    assert final.format.catalog_id == f"{NS}/format/xhtml-package@1"
    assert final.format.representation == "resource-package"
    assert final.provenance.source.base_uri == "https://pyxsd.invalid/invoice.xhtml"
    assert final.provenance.source.source_id == "https://pyxsd.invalid/invoice.xhtml"

    bag = final.resources
    assert bag is not None
    members = {resource.uri: resource for resource in bag.resources}
    assert set(members) == {"invoice.xhtml", "styles/invoice.css"}
    css_record = catalog.get(PACKAGE_RESOURCES[2])
    assert hashlib.sha256(members["styles/invoice.css"].read_bytes()).hexdigest() == (
        css_record.sha256
    )
    assert members["styles/invoice.css"].media_type == "text/css"
    xhtml = members["invoice.xhtml"].read_bytes()
    assert b"336.9" in xhtml
    assert b"styles/invoice.css" in xhtml
    assert b"123456XX" in xhtml


def test_composition_v2_without_renderers(composition_v2, catalog):
    for provider_id in (
        f"{NS}/provider/weasyprint@adapter-1",
        f"{NS}/provider/xrechnung-reportlab@adapter-1",
    ):
        probe = composition_v2.providers.probe(provider_id)
        assert probe.available is False, provider_id

    from pyxsd.formats.xhtml import inspect_xhtml_package

    result = composition_v2.result
    final = result.final_document
    assert final.format.catalog_id == f"{NS}/format/xhtml-package@2"
    assert final.format.representation == "resource-package"
    assert final.provenance.source.base_uri == "https://pyxsd.invalid/invoice.xhtml"
    assert final.provenance.source.source_id == "https://pyxsd.invalid/invoice.xhtml"

    inspection = inspect_xhtml_package(final)
    assert inspection.member_path == "invoice.xhtml"
    assert inspection.base_uri == "https://pyxsd.invalid/invoice.xhtml"
    bag = final.resources
    assert bag is not None
    members = {resource.uri: resource for resource in bag.resources}
    assert set(members) == {"invoice.xhtml", "styles/invoice.css"}
    css_record = catalog.get(PACKAGE_RESOURCES[2])
    assert hashlib.sha256(members["styles/invoice.css"].read_bytes()).hexdigest() == (
        css_record.sha256
    )
    assert members["styles/invoice.css"].media_type == "text/css"
    xhtml = members["invoice.xhtml"].read_bytes()
    assert b"336.9" in xhtml
    assert b"styles/invoice.css" in xhtml
    assert b"123456XX" in xhtml
    assert b"Content-Type" not in xhtml
    assert inspection.primary_bytes == xhtml
    assert result.provenance.adapter_ids == (
        f"{NS}/transform/ubl-invoice-xhtml@1",
        RESOURCES_TRANSFORM_V2,
    )


# ---------------------------------------------------------------------------
# 6. Independent renderer input
# ---------------------------------------------------------------------------


def test_independent_renderer_input(composition, catalog):
    from pyxsd_catalog.adapters.weasyprint import WeasyPrintProvider

    package = composition.result.final_document
    record = catalog.get(WEASYPRINT_TRANSFORM)
    provider = WeasyPrintProvider()
    # A plain remote policy (no catalog resolver). The legacy package itself
    # supplies the primary bytes, members, and base the transport inspects;
    # the execution context carries no bag or base.
    transform = provider.transform(
        record,
        resources={},
        context=ProviderExecutionContext(
            resource_policy=RemoteResourcePolicy(),
            output_format=PDF_FORMAT,
        ),
    )
    result = transform.transform(
        TransformInput(package, {}, {}), AdapterContext("independent-render")
    )
    pdf = pdf_bytes(SimpleNamespace(final_document=result))
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    assert "123456XX" in pdf_text(pdf)


# ---------------------------------------------------------------------------
# 7. CSS reaches the PDF
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fixture_name", ["chained_run", "chained_v2_run"])
def test_css_reaches_pdf(request, fixture_name):
    run = request.getfixturevalue(fixture_name)
    pdf = pdf_bytes(run.result)
    reader = PdfReader(io.BytesIO(pdf))
    assert len(reader.pages) == 1
    page = reader.pages[0]
    # A4 at 72dpi: 595.28 x 841.89 pt (CSS @page size: A4).
    assert abs(float(page.mediabox.width) - 595.28) < 2
    assert abs(float(page.mediabox.height) - 841.89) < 2
    text = page.extract_text() or ""
    assert "123456XX" in text
    content = page.get_contents().get_data()
    # h1 { color: #b00020 } -> (0.690196, 0, 0.12549) rg in WeasyPrint 69.
    assert re.search(rb"0\.69\d* 0 0\.12\d* rg", content), (
        "packaged CSS accent color operator not found in PDF content stream"
    )


# ---------------------------------------------------------------------------
# 8. Missing, denied, changed, and over-budget resources
# ---------------------------------------------------------------------------


class _DenyCss(CatalogResourcePolicy):
    def read(self, source, *, base, purpose):
        if source == PACKAGE_RESOURCES[2]:
            raise ResourcePolicyError("fixture policy denied invoice CSS")
        return super().read(source, base=base, purpose=purpose)


def _assert_blocked(pipeline, document):
    listed = pipeline.routes(
        document,
        PDF_FORMAT,
        source=UBL_FORMAT,
        formula=FORMULA,
        implementation=CHAINED_IMPLEMENTATION,
    )
    assert listed.available == ()
    assert listed.blocked and listed.blocked[0].remediation
    with pytest.raises(RoutePlanningError) as caught:
        pipeline.run_route(listed.blocked[0], document)
    assert caught.value.code == "route-blocked"
    return listed.blocked[0]


def test_missing_resource_blocks_chained_route(catalog, assets, tmp_path):
    fresh = VerifiedResourceStore(
        ResourceCache(tmp_path / "empty-cache"),
        ResourceLimits(source_bytes=256 * 1024 * 1024),
    )
    pipeline = make_pipeline(catalog, fresh)
    blocked = _assert_blocked(pipeline, invoice_document(assets.sample_xml))
    assert any(
        "en16931" in item.summary or "ubl-invoice-2.3" in item.summary
        for item in blocked.remediation
    )


def test_denied_resource_blocks_chained_route(catalog, assets):
    policy = _DenyCss(
        catalog,
        RemoteResourcePolicy(),
        store=assets.store,
        fetch_mode=FetchMode.OFFLINE,
    )
    pipeline = make_pipeline(catalog, assets.store, policy=policy)
    blocked = _assert_blocked(pipeline, invoice_document(assets.sample_xml))
    assert any("denied invoice CSS" in item.summary for item in blocked.remediation)


def test_changed_cached_bytes_block_chained_route(catalog, assets):
    record = catalog.get(EN16931_RESOURCE)
    object_path = assets.store.cache.root / "objects" / "sha256" / record.sha256
    original = object_path.read_bytes()
    tampered = bytearray(original)
    tampered[len(tampered) // 2] ^= 0xFF
    object_path.write_bytes(bytes(tampered))
    try:
        pipeline = make_pipeline(catalog, assets.store)
        blocked = _assert_blocked(pipeline, invoice_document(assets.sample_xml))
        assert any(
            EN16931_RESOURCE in item.summary and "SHA-256" in item.summary
            for item in blocked.remediation
        ), [item.summary for item in blocked.remediation]
    finally:
        assets.store.put(
            record,
            ResourceData(record.url, assets.contents[EN16931_RESOURCE]),
            provenance=record.provenance,
            refresh=True,
        )
    assert object_path.read_bytes() == original


def test_over_budget_resource_blocks_chained_route(catalog, assets):
    limited = VerifiedResourceStore(
        assets.store.cache,
        ResourceLimits(source_bytes=256 * 1024 * 1024, member_bytes=1024, total_bytes=2048),
    )
    pipeline = make_pipeline(catalog, limited)
    blocked = _assert_blocked(pipeline, invoice_document(assets.sample_xml))
    assert any("member_bytes" in item.summary for item in blocked.remediation), [
        item.summary for item in blocked.remediation
    ]


# ---------------------------------------------------------------------------
# 9. Repeat verified offline run
# ---------------------------------------------------------------------------


class _NoNetworkTransport:
    def fetch(self, url, *, limits):
        raise AssertionError(f"network fetch attempted: {url}")


class _NoNetworkResolver:
    def __call__(self, host, port):
        raise AssertionError(f"network resolution attempted: {host}")


def test_repeat_verified_offline_run(catalog, assets, chained_run):
    underlying = RemoteResourcePolicy(
        transport=_NoNetworkTransport(), resolver=_NoNetworkResolver()
    )
    policy = CatalogResourcePolicy(
        catalog, underlying, store=assets.store, fetch_mode=FetchMode.OFFLINE
    )
    pipeline = make_pipeline(catalog, assets.store, policy=policy)
    _candidate, result = run_formula(
        pipeline, invoice_document(assets.sample_xml), CHAINED_IMPLEMENTATION
    )
    assert result.validity is Validity.VALID
    first_pdf = pdf_bytes(chained_run.result)
    second_pdf = pdf_bytes(result)
    first_reader = PdfReader(io.BytesIO(first_pdf))
    second_reader = PdfReader(io.BytesIO(second_pdf))
    assert len(second_reader.pages) == len(first_reader.pages)
    assert pdf_text(second_pdf) == pdf_text(first_pdf)


# ---------------------------------------------------------------------------
# 10. Release bundle and local import
# ---------------------------------------------------------------------------


def test_release_bundle_and_local_import(catalog, assets, tmp_path):
    resolved = resolve_formula(catalog, FORMULA)
    destination = tmp_path / "xrechnung-invoice-pdf.bundle.tar.zst"
    index = build_bundle(resolved, assets.store, destination, catalog=catalog)
    bundled_ids = {item.resource_id for item in index.resources}
    # The bundle carries the full declared closure: the three upstream
    # validation archives plus the package-backed XSLT/CSS/catalog
    # resources (recorded with a null source URL and verified on import).
    assert bundled_ids == VALIDATION_RESOURCES | set(PACKAGE_RESOURCES)
    assert destination.is_file()

    from pyxsd.catalog import CatalogLock

    fresh = VerifiedResourceStore(
        ResourceCache(tmp_path / "fresh-cache"),
        ResourceLimits(source_bytes=256 * 1024 * 1024, member_bytes=256 * 1024 * 1024),
    )
    lock = CatalogLock.create(catalog, FORMULA)
    report = import_bundle(destination, catalog=catalog, store=fresh, lock=lock)
    assert set(report.resources) == bundled_ids
    assert set(report.imported) == VALIDATION_RESOURCES
    assert set(report.existing) == set(PACKAGE_RESOURCES)
    for resource_id in VALIDATION_RESOURCES:
        record = catalog.get(resource_id)
        assert fresh.contains(record)
        view = fresh.cached(record, provenance=record.provenance, authorize=lambda _r, _o: None)
        assert view is not None
        if record.archive_entry is not None:
            assert view.archive is not None
            assert view.archive.read_bytes() is not None
            assert len(view.archive.read_bytes()) > 0

    # All package resources verify from the installed wheel in the fresh store.
    for resource_id in PACKAGE_RESOURCES:
        record = catalog.get(resource_id)
        view = fresh.read_local(record, provenance=record.provenance)
        assert view.digest == record.sha256
        assert hashlib.sha256(view.read_bytes()).hexdigest() == record.sha256

    # The KoSIT sample is the input document, cached and verified separately.
    sample_record = catalog.get(SAMPLE_RESOURCE)
    sample_view = assets.store.cached(
        sample_record,
        provenance=sample_record.provenance,
        authorize=lambda _r, _o: None,
    )
    assert sample_view is not None
    assert sample_view.digest == SAMPLE_ENTRY_SHA256
    assert b">336.9<" in sample_view.read_bytes()

    # The locked, freshly imported store executes the chained route
    # fully offline (package resources come from the installed wheel).
    pipeline = make_pipeline(catalog, fresh)
    _candidate, result = run_formula(
        pipeline, invoice_document(assets.sample_xml), CHAINED_IMPLEMENTATION
    )
    assert result.validity is Validity.VALID
    assert "336.9" in pdf_text(pdf_bytes(result))


# ---------------------------------------------------------------------------
# Public ReportLab helper (also exercised through the example delegation)
# ---------------------------------------------------------------------------


def _ubl_schema(catalog, assets):
    record = catalog.get(UBL_XSD_RESOURCE)
    view = assets.store.cached(record, provenance=record.provenance, authorize=lambda _r, _o: None)
    assert view is not None and view.archive is not None
    with view.archive.materialize() as root:
        return Schema.compile(root / "xsd" / "maindoc" / "UBL-Invoice-2.3.xsd")


def test_render_pdf_bytes_helper(catalog, assets):
    from pyxsd_catalog.adapters.xrechnung_reportlab import render_pdf_bytes

    schema = _ubl_schema(catalog, assets)
    document = schema.parse(io.BytesIO(assets.sample_xml))
    pdf = render_pdf_bytes(document)
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
    assert "336.90" in pdf_text(pdf)


def test_bind_document_failures(catalog, assets):
    from pyxsd_catalog.adapters.xrechnung_reportlab import ReportLabTransform, _load_reportlab

    from pyxsd.pipeline.errors import AdapterExecutionError

    transform = ReportLabTransform(renderer=_load_reportlab(), output_format=PDF_FORMAT)
    document = invoice_document(assets.sample_xml)
    # Missing binding, and a binding without a validated view: view errors.
    with pytest.raises(AdapterExecutionError) as caught:
        transform.transform(TransformInput(document, {}, {}), AdapterContext("bind-missing"))
    assert caught.value.reason == "view"
    schemaless = BindingView("ubl", "not a document", Validity.VALID, "ubl-xsd")
    with pytest.raises(AdapterExecutionError) as caught:
        transform.transform(
            TransformInput(document, {"ubl": schemaless}, {}), AdapterContext("bind-viewless")
        )
    assert caught.value.reason == "view"

    from pyxsd.pipeline.documents import ValidatedXdmView

    schema = _ubl_schema(catalog, assets)

    def binding_for(xml: bytes) -> BindingView:
        view = ValidatedXdmView(
            "ubl-xsd",
            XdmDocument.parse(xml),
            DocumentProvenance(SourceRef("01.01a-INVOICE_ubl.xml")),
            schema_pool=schema,
        )
        return BindingView("ubl", object(), Validity.VALID, "ubl-xsd", validated_view=view)

    # The validated view is the source, not the transform input: a distinct
    # input tree (different ID and payable) must not change the rendering.
    distinct_input = invoice_document(
        assets.sample_xml.replace(b"123456XX", b"999999XX").replace(b">336.9<", b">999.9<")
    )
    result = transform.transform(
        TransformInput(distinct_input, {"ubl": binding_for(assets.sample_xml)}, {}),
        AdapterContext("bind-distinct"),
    )
    text = pdf_text(pdf_bytes(SimpleNamespace(final_document=result)))
    assert "123456XX" in text and "336.90" in text
    assert "999999XX" not in text and "999.90" not in text

    # A validated tree that does not bind against the view's schema is
    # rejected instead of rendering partial facts.
    with pytest.raises(AdapterExecutionError, match="invalid invoice") as caught:
        transform.transform(
            TransformInput(document, {"ubl": binding_for(b"<unknown/>")}, {}),
            AdapterContext("bind-mismatched"),
        )
    assert caught.value.reason == "conversion"

    # A validated view that cannot even be serialized/parsed as a document
    # fails conversion in the reconstruction itself.
    text_node = XdmDocument.parse(b"<root>text</root>").root_element.children[0]
    text_view = ValidatedXdmView(
        "ubl-xsd",
        text_node,
        DocumentProvenance(SourceRef("01.01a-INVOICE_ubl.xml")),
        schema_pool=schema,
    )
    text_binding = BindingView("ubl", object(), Validity.VALID, "ubl-xsd", validated_view=text_view)
    with pytest.raises(AdapterExecutionError, match="could not bind") as caught:
        transform.transform(
            TransformInput(document, {"ubl": text_binding}, {}),
            AdapterContext("bind-unparsable"),
        )
    assert caught.value.reason == "conversion"
