"""Run the built-in provider with real association evidence and XSLT execution."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from tests.providers.provider_fakes import catalog_for, provider

from pyxsd.associations import AssociationCompiler, AssociationSettings, HintMode
from pyxsd.associations.errors import AssociationResolutionError
from pyxsd.catalog import (
    Catalog,
    CatalogResourcePolicy,
    FileCatalogSource,
    ResourceCache,
    TransformRecord,
)
from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    CatalogIdentityError,
    ResourceUnavailable,
    ResourceVerificationError,
)
from pyxsd.catalog.resources import VerifiedResourceStore
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    CapabilityUnavailable,
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    SourceRef,
    TransformInput,
)
from pyxsd.pipeline.actions import AssociationPlanCompiler
from pyxsd.pipeline.providers import (
    PolicyResourceFetcher,
    ProviderExecutionContext,
    ProviderTransform,
)
from pyxsd.pipeline.xslt import XsltProvider
from pyxsd.providers import ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt import CompiledStylesheet
from pyxsd.xslt.errors import XsltDynamicError

XHTML = FormatRef("application/xhtml+xml", representation="xdm-document")
CAPABILITY = "transform.xslt"
XHTML_RESULT = '<html xmlns="http://www.w3.org/1999/xhtml">invoice</html>'


def sheet(body, declarations=""):
    return (
        '<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
        f'{declarations}<xsl:template match="/">{body}</xsl:template></xsl:stylesheet>'
    ).encode()


class LocalSheets(RemoteResourcePolicy):
    """Allow precisely the fixture paths and any explicitly supplied virtual resources."""

    def __init__(self):
        super().__init__()
        self.allowed = set()
        self.reads = []
        self.virtual = {}

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        if source in self.virtual:
            data = self.virtual[source]
            if isinstance(data, Exception):
                raise data
            return data
        if source not in self.allowed:
            raise ResourcePolicyError(f"fixture policy denied {source}")
        return ResourceData(source, Path(source).read_bytes())


def invoice_at(tmp_path, href, *, uri=None):
    uri = uri or (tmp_path / "invoice.xml").as_uri()
    source = (
        f'<?xml-stylesheet href="{href}" type="text/xsl"?><invoice><amount>2</amount></invoice>'
    )
    tree = XdmDocument.parse(BytesIO(source.encode()), document_uri=uri, base_uri=uri)
    return PipelineDocument(
        (tree,), FormatRef("application/xml"), provenance=DocumentProvenance(SourceRef(uri, uri))
    )


def association_program(invoice, policy):
    return AssociationCompiler(resource_policy=policy).compile(
        invoice, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )


def selected(invoice, policy):
    return association_program(invoice, policy).stylesheets[0]


@pytest.fixture
def setup_xslt(tmp_path):
    policy = LocalSheets()
    main = tmp_path / "main.xsl"
    record = TransformRecord(
        "demo",
        "xhtml",
        "1",
        input="format/locked@1",
        output="format/locked@1",
        provider="provider/xslt@1",
        capability=CAPABILITY,
    )
    declared = provider("xslt", capabilities=(CAPABILITY,))
    registry = ProviderRegistry(catalog=catalog_for(declared), entry_points=lambda: ())
    registry.register(declared, XsltProvider)
    policy.allowed.add(str(main))
    return main, policy, registry, record


def run(transform, invoice, policy, **kwargs):
    return transform.transform(
        TransformInput(invoice, {}, {}), AdapterContext("publish", resource_policy=policy, **kwargs)
    )


def with_candidate(setup_xslt, body, declarations=""):
    main, policy, registry, record = setup_xslt
    main.write_bytes(sheet(body, declarations))
    invoice = invoice_at(main.parent, "main.xsl")
    candidate = selected(invoice, policy)
    assert candidate.enabled
    context = ProviderExecutionContext(stylesheet=candidate, output_format=XHTML)
    return ProviderTransform(registry, record, execution_context=context), invoice, candidate


def test_xslt_probe_has_no_engine_import_in_fresh_process():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pyxsd.catalog import CatalogId
from pyxsd.providers import ProviderContext
from pyxsd.pipeline.xslt import XsltProvider
identity = CatalogId.parse("catalog:demo/provider/xslt@1")
probe = XsltProvider().probe(ProviderContext(identity, {}, (), {}, 1, "token"))
assert probe.available and probe.capabilities == {"transform.xslt"}
assert not any(name == "pyxsd.xslt" or name.startswith("pyxsd.xslt.") for name in sys.modules)
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_xslt_transport_is_in_process_only(setup_xslt):
    policy = setup_xslt[1]
    provider = XsltProvider()
    assert provider.supports_transport("in-process", policy) is True
    assert provider.supports_transport("runner", policy) is False


def test_xslt_transform_consumes_xdm_and_returns_fresh_document(setup_xslt, monkeypatch):
    main, policy, _, _ = setup_xslt
    imports = (
        '<xsl:import href="base.xsl"/><xsl:include href="included.xsl"/>'
        '<xsl:output method="xhtml"/>'
    )
    for name, declarations in [
        ("base.xsl", '<xsl:variable name="label" select="\'Total: \'"/>'),
        (
            "included.xsl",
            '<xsl:template name="amount"><xsl:value-of select="/invoice/amount"/></xsl:template>',
        ),
    ]:
        dependency = main.with_name(name)
        dependency.write_bytes(
            b'<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
            + declarations.encode()
            + b"</xsl:stylesheet>"
        )
        policy.allowed.add(str(dependency))
    transform, invoice, candidate = with_candidate(
        setup_xslt,
        '<html xmlns="http://www.w3.org/1999/xhtml"><xsl:value-of select="$label"/>'
        '<xsl:call-template name="amount"/></html>',
        imports,
    )
    assert isinstance(policy, PolicyResourceFetcher)
    real_transform = CompiledStylesheet.transform

    def check_input(self, source, **kwargs):
        assert source is invoice.tree
        return real_transform(self, source, **kwargs)

    monkeypatch.setattr(CompiledStylesheet, "transform", check_input)
    policy.reads.clear()
    result = run(transform, invoice, policy, budgets={"max_steps": 500, "other_budget": 1})
    assert candidate.content_sha256 == sha256(main.read_bytes()).hexdigest()
    assert policy.reads == [
        (candidate.resolved_uri, invoice.provenance.source.base_uri, "schema-hint"),
        (str(main.with_name("base.xsl")), None, "schema"),
        (str(main.with_name("included.xsl")), None, "schema"),
    ]
    assert result is not invoice
    assert result.format.media_type == "application/xhtml+xml"
    assert result.provenance.parents == (invoice.provenance,)
    assert result.provenance.action_id == "publish"
    assert result.tree.root_element.local_name == "html"
    assert result.tree.root_element.string_value == "Total: 2"


@pytest.mark.parametrize(
    "change", ["bytes", "uri", "pin", "evidence", "digest-disagrees", "no-provenance"]
)
def test_candidate_refuses_substituted_resources_before_compilation(setup_xslt, change):
    main, policy, registry, record = setup_xslt
    _, invoice, candidate = with_candidate(setup_xslt, XHTML_RESULT)
    if change == "bytes":
        main.write_bytes(b"not a stylesheet")
    elif change == "uri":
        policy.virtual[str(main)] = ResourceData(
            str(main.with_name("elsewhere.xsl")), main.read_bytes()
        )
    elif change == "pin":
        policy.virtual[str(main)] = ResourceVerificationError("pin changed")
    elif change == "evidence":
        candidate = replace(candidate, content_sha256=None)
    elif change == "no-provenance":
        candidate = replace(candidate, provenance=None)
    else:
        candidate = replace(candidate, content_sha256="0" * 64)
    transform = ProviderTransform(
        registry,
        record,
        execution_context=ProviderExecutionContext(stylesheet=candidate, output_format=XHTML),
    )
    with pytest.raises(AssociationResolutionError) as caught:
        run(transform, invoice, policy)
    assert caught.value.code == "resource-changed"
    assert caught.value.association is candidate.association
    assert caught.value.location == candidate.association.source_location
    assert "original" in caught.value.remediation.summary


@pytest.mark.parametrize(
    ("source_base", "xdm_base", "document_uri", "expected_base"),
    [
        (
            "https://source.test/invoice.xml",
            "https://xdm.test/base/",
            None,
            "https://source.test/invoice.xml",
        ),
        (None, "https://xdm.test/base/", "https://xdm.test/invoice.xml", "https://xdm.test/base/"),
        (None, "", "https://xdm.test/invoice.xml", "https://xdm.test/invoice.xml"),
        (None, None, None, "https://default.test/invoice.xml"),
    ],
)
def test_provider_transform_passes_base_precedence_to_association_read(
    setup_xslt, source_base, xdm_base, document_uri, expected_base
):
    _, policy, _, _ = setup_xslt
    transform, invoice, candidate = with_candidate(setup_xslt, XHTML_RESULT)
    context_base = "https://default.test/invoice.xml"
    transform = replace(
        transform, execution_context=replace(transform.execution_context, base_uri=context_base)
    )
    tree = XdmDocument.parse(
        invoice.tree.source_index.content, base_uri=xdm_base, document_uri=document_uri
    )
    document = PipelineDocument(
        (tree,), invoice.format, provenance=DocumentProvenance(SourceRef("invoice", source_base))
    )
    policy.reads.clear()
    assert run(transform, document, policy).tree.root_element.string_value == "invoice"
    assert policy.reads == [(candidate.resolved_uri, expected_base, "schema-hint")]


@pytest.mark.parametrize(
    ("cause", "code"),
    [
        (KeyError("absent"), "association-resource-denied"),
        (CatalogDefinitionError("not a resource"), "association-resource-unavailable"),
        (CatalogIdentityError("invalid ID"), "association-resource-unavailable"),
        (ResourceUnavailable("missing from cache"), "association-resource-unavailable"),
        (ResourcePolicyError("access revoked"), "association-resource-denied"),
    ],
)
def test_plan_and_xslt_share_association_read_error_mapping(setup_xslt, cause, code):
    main, policy, registry, record = setup_xslt
    main.write_bytes(sheet(XHTML_RESULT))
    invoice = invoice_at(main.parent, "main.xsl")
    program = association_program(invoice, policy)
    (candidate,) = program.stylesheets
    policy.virtual[str(main)] = cause
    transform = ProviderTransform(
        registry,
        record,
        execution_context=ProviderExecutionContext(stylesheet=candidate, output_format=XHTML),
    )

    with pytest.raises(AssociationResolutionError) as plan_error:
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=invoice)
    with pytest.raises(AssociationResolutionError) as xslt_error:
        run(transform, invoice, policy)

    for error in (plan_error.value, xslt_error.value):
        assert error.code == code
        assert error.association is candidate.association
        assert error.location == candidate.association.source_location
        assert error.__cause__ is cause
        assert "original resource" in error.remediation.summary
    assert plan_error.value.report is program.report
    assert plan_error.value.partial.report is program.report
    assert plan_error.value.partial.provenance is program.provenance


@pytest.mark.parametrize("href", ["#embedded", "main.xsl"])
def test_fragment_only_and_disabled_candidates_are_blocked_before_fetch(setup_xslt, href):
    main, policy, registry, record = setup_xslt
    main.write_bytes(b"<not-xslt/>")
    invoice = invoice_at(main.parent, href)
    candidate = selected(invoice, policy)
    assert not candidate.enabled
    policy.allowed.clear()
    policy.reads.clear()
    transform = ProviderTransform(
        registry,
        record,
        execution_context=ProviderExecutionContext(stylesheet=candidate, output_format=XHTML),
    )
    with pytest.raises(CapabilityUnavailable) as caught:
        run(transform, invoice, policy)
    assert caught.value.capabilities == (CAPABILITY,)
    assert policy.reads == []
    if href.startswith("#"):
        assert caught.value.code == "embedded-stylesheet-unsupported"
        assert "embedded stylesheet" in caught.value.remediation.summary
    else:
        assert caught.value.code == "stylesheet-disabled"
        assert "enabled stylesheet" in caught.value.remediation.summary


@pytest.mark.parametrize("target", ["denied.xml", "https://external.test/denied.xml"])
def test_doc_cannot_bypass_explicit_policy(setup_xslt, target):
    main, policy, _, _ = setup_xslt
    main.with_name("denied.xml").write_bytes(b"<secret/>")
    transform, invoice, _ = with_candidate(
        setup_xslt, f"<html><xsl:value-of select=\"doc('{target}')/*\"/></html>"
    )
    with pytest.raises(ResourcePolicyError, match="fixture policy denied"):
        run(transform, invoice, policy)
    uri = target if "://" in target else main.with_name(target).as_uri()
    assert policy.reads[-1] == (uri, None, "instance")


def test_authorized_doc_uses_the_policy_bytes(setup_xslt):
    _, policy, _, _ = setup_xslt
    uri = "https://documents.test/data.xml"
    policy.virtual[uri] = ResourceData(uri, b"<authorized>read through policy</authorized>")
    transform, invoice, _ = with_candidate(
        setup_xslt, f"<html><xsl:value-of select=\"doc('{uri}')/*\"/></html>"
    )
    assert run(transform, invoice, policy).tree.root_element.string_value == "read through policy"
    assert policy.reads[-1] == (uri, None, "instance")


def test_candidate_reads_canonical_resource_instead_of_authored_href(setup_xslt):
    main, policy, registry, record = setup_xslt
    main.write_bytes(sheet(XHTML_RESULT))
    alias = str(main.with_name("alias.xsl"))
    policy.virtual[alias] = ResourceData(str(main), main.read_bytes())
    invoice = invoice_at(main.parent, "alias.xsl#fragment")
    candidate = selected(invoice, policy)
    assert candidate.enabled and candidate.resolved_uri == f"{main}#fragment"
    assert policy.reads[-1][0] == alias
    policy.virtual[alias] = ResourcePolicyError("the original locator is no longer valid")
    policy.reads.clear()
    transform = ProviderTransform(
        registry,
        record,
        execution_context=ProviderExecutionContext(stylesheet=candidate, output_format=XHTML),
    )
    assert run(transform, invoice, policy).tree.root_element.string_value == "invoice"
    assert [source for source, _, _ in policy.reads] == [str(main)]


@pytest.fixture
def pinned_stylesheet(setup_xslt):
    main, _, _, _ = setup_xslt
    data = sheet(XHTML_RESULT)
    declared = "https://styles.test/redirect.xsl"
    canonical = "https://styles.test/canonical.xsl"
    manifest = main.with_name("resources.toml")
    manifest.write_text(f"""catalog_version = 1
manifest_id = "pipeline/test_xslt_provider/1"
namespace = "demo"
manifest_revision = "1"
[resources.style]
revision = "1"
url = "{declared}"
media_type = "application/xslt+xml"
sha256 = "{sha256(data).hexdigest()}"
""")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(main.with_name("cache")))
    resource = catalog.get("catalog:demo/resource/style@1")
    store.put(resource, ResourceData(canonical, data), provenance=resource.provenance)
    underlying = RemoteResourcePolicy(
        allowed_origins=("https://styles.test",),
        allow_local_remote=True,
        allow_remote_hints=True,
        resolver=lambda _: ("93.184.216.34",),
    )
    policy = CatalogResourcePolicy(catalog, underlying, store=store)
    invoice = invoice_at(main.parent, declared, uri="https://styles.test/invoice.xml")
    return policy, invoice, resource, declared, canonical


def test_candidate_can_reopen_a_pinned_catalog_redirect_offline(setup_xslt, pinned_stylesheet):
    _, _, registry, record = setup_xslt
    policy, invoice, resource, _, canonical = pinned_stylesheet
    candidate = selected(invoice, policy)
    assert candidate.resolved_uri == canonical
    assert candidate.provenance.record_id == str(resource.id)
    transform = ProviderTransform(
        registry,
        record,
        execution_context=ProviderExecutionContext(stylesheet=candidate, output_format=XHTML),
    )
    assert run(transform, invoice, policy).tree.root_element.string_value == "invoice"
    policy.store.cache._object_path(resource.sha256).write_bytes(b"<changed/>")
    with pytest.raises(AssociationResolutionError) as caught:
        run(transform, invoice, policy)
    assert caught.value.code == "resource-changed"
    assert isinstance(caught.value.__cause__, ResourceVerificationError)


@pytest.mark.parametrize("discovered_with_pin", [True, False])
def test_plan_and_xslt_reject_association_pin_changes_in_both_directions(
    setup_xslt, pinned_stylesheet, discovered_with_pin
):
    _, plain_policy, registry, record = setup_xslt
    catalog_policy, invoice, resource, declared, canonical = pinned_stylesheet
    content = sheet(XHTML_RESULT)
    # The original locator can be fetched without a pin and need not redirect
    # in that mode. Either read would otherwise return the expected bytes.
    plain_policy.virtual[declared] = ResourceData(declared, content)
    plain_policy.virtual[canonical] = ResourceData(canonical, content)
    if not discovered_with_pin:
        catalog_policy.store.put(
            resource, ResourceData(declared, content), provenance=resource.provenance, refresh=True
        )
    discovery_policy, execution_policy = (
        (catalog_policy, plain_policy) if discovered_with_pin else (plain_policy, catalog_policy)
    )
    program = association_program(invoice, discovery_policy)
    (candidate,) = program.stylesheets
    assert (candidate.provenance.record_id is not None) == discovered_with_pin
    transform = ProviderTransform(
        registry,
        record,
        execution_context=ProviderExecutionContext(stylesheet=candidate, output_format=XHTML),
    )

    with pytest.raises(AssociationResolutionError) as plan_error:
        AssociationPlanCompiler(resource_policy=execution_policy).compile(program, document=invoice)
    with pytest.raises(AssociationResolutionError) as xslt_error:
        run(transform, invoice, execution_policy)

    for error in (plan_error.value, xslt_error.value):
        assert error.code == "resource-changed"
        assert error.association is candidate.association


def test_xslt_execution_limits_reach_engine(setup_xslt):
    _, policy, _, _ = setup_xslt
    transform, invoice, _ = with_candidate(setup_xslt, XHTML_RESULT)
    with pytest.raises(XsltDynamicError) as caught:
        run(transform, invoice, policy, budgets={"max_output_nodes": 1})
    assert caught.value.code == "PYXSD-XSLT-001"


def test_secondary_output_is_rejected_without_writing(setup_xslt):
    main, policy, _, _ = setup_xslt
    secondary = main.with_name("secondary.xml")
    transform, invoice, _ = with_candidate(
        setup_xslt,
        f'<xsl:result-document href="{secondary.as_uri()}"><other/></xsl:result-document>'
        + XHTML_RESULT,
    )
    with pytest.raises(ResourcePolicyError, match="secondary"):
        run(transform, invoice, policy)
    assert not secondary.exists()


def test_stylesheet_messages_are_rejected_instead_of_discarded(setup_xslt):
    _, policy, _, _ = setup_xslt
    transform, invoice, _ = with_candidate(
        setup_xslt, "<xsl:message>stylesheet message</xsl:message>" + XHTML_RESULT
    )
    with pytest.raises(AdapterExecutionError, match="messages"):
        run(transform, invoice, policy)


def test_catalog_data_does_not_enable_python_functions(setup_xslt):
    _, policy, _, _ = setup_xslt
    transform, invoice, _ = with_candidate(
        setup_xslt,
        '<html xmlns:python="urn:example:python">'
        "<xsl:value-of select=\"function-available('python:run', 0)\"/></html>",
    )
    assert run(transform, invoice, policy).tree.root_element.string_value == "false"


def test_verified_catalog_stylesheet_can_be_used_without_association(setup_xslt):
    main, policy, registry, record = setup_xslt
    data = sheet(XHTML_RESULT)
    main.write_bytes(data)
    manifest = main.with_name("resources.toml")
    manifest.write_text(f"""catalog_version = 1
manifest_id = "pipeline/test_xslt_provider/2"
namespace = "demo"
manifest_revision = "1"
[resources.style]
revision = "1"
path = "main.xsl"
media_type = "application/xslt+xml"
sha256 = "{sha256(data).hexdigest()}"
""")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(main.with_name("cache")))
    (resource,) = catalog.fetch(["catalog:demo/resource/style@1"], store, policy)
    context = ProviderExecutionContext(output_format=XHTML)
    resources = {"stylesheet": resource}
    transform = ProviderTransform(registry, record, resources=resources, execution_context=context)
    resources.clear()
    assert run(transform, invoice_at(main.parent, "absent.xsl"), policy).format is XHTML


def test_xslt_requires_a_policy_target_format_and_explicit_stylesheet(setup_xslt):
    main, policy, registry, record = setup_xslt
    provider = registry.executable(record.provider)
    with pytest.raises(ResourcePolicyError, match="explicit resource policy"):
        provider.transform(record, resources={}, context=ProviderExecutionContext())
    with pytest.raises(ValueError, match="output format"):
        provider.transform(
            record, resources={}, context=ProviderExecutionContext(resource_policy=policy)
        )
    with pytest.raises(ValueError, match="verified stylesheet"):
        provider.transform(
            record,
            resources={},
            context=ProviderExecutionContext(resource_policy=policy, output_format=XHTML),
        )
    assert not main.exists()
