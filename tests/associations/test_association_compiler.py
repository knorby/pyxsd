"""Hint-mode compiler: mode matrix, precedence, zero-I/O, and base-URI tests."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO

import pytest
from tests.test_remote_policy import FakeTransport, Resolver

from pyxsd.associations.compiler import AssociationCompiler
from pyxsd.associations.errors import AssociationLimitError, AssociationResolutionError
from pyxsd.associations.model import (
    AssociationLimits,
    AssociationSettings,
    HintMode,
)
from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.catalog.oasis import CatalogResolution
from pyxsd.catalog.overlays import ProfileOverlay
from pyxsd.catalog.records import ActionSpec, ProfileRecord
from pyxsd.namespaces import parse_with_namespaces
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xml_policy import XmlParserPolicy

XSD_NS = "http://www.w3.org/2001/XMLSchema"
BASE = "https://example.test/docs/instance.xml"
MAIN = "https://example.test/docs/main.xsd"
OTHER = "https://example.test/docs/other.xsd"
MAPPED = "https://example.test/docs/mapped.xsd"
CAT_URL = "https://example.test/docs/cat.xml"
XSLT_URL = "https://example.test/docs/styles/main.xsl"

XSD_DOC = (
    f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:example">'
    '<xs:element name="root" type="xs:string"/></xs:schema>'
).encode()
XSD_DOC_OTHER = (
    f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:other">'
    '<xs:element name="root" type="xs:string"/></xs:schema>'
).encode()
XSLT_DOC = b'<xsl:stylesheet version="1.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform"/>'
UNKNOWN_DOC = b"<thing/>"

RICH_XML = (
    f'<?oasis-xml-catalog catalog="{CAT_URL}"?>'
    f'<?xml-model href="{MAIN}" schematypens="{XSD_NS}"?>'
    f'<?xml-stylesheet href="{XSLT_URL}" type="text/xsl"?>'
    "<root/>"
)
CATALOG_XML = (
    f'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
    f'<uri name="{MAPPED}" uri="{MAIN}"/></catalog>'
).encode()
DOC_CATALOG_XML = (
    f'<?oasis-xml-catalog catalog="{CAT_URL}"?>'
    f'<?xml-model href="{MAPPED}" schematypens="{XSD_NS}"?>'
    "<root/>"
)


class CountingPolicy:
    """A fake resource policy recording every authorization, read, parse, and scope."""

    def __init__(self, resources=None, *, deny=frozenset()):
        self.resources = dict(resources or {})
        self.deny = deny
        self.authorizations = []
        self.reads = []
        self.parses = []
        self.scopes = []

    def authorize(self, source, *, base, purpose):
        self.authorizations.append((source, base, purpose))
        if source in self.deny:
            raise ResourcePolicyError(f"fake policy denies {source}")
        return source

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        self.authorize(source, base=base, purpose=purpose)
        try:
            content = self.resources[source]
        except KeyError:
            raise ResourcePolicyError(f"fake policy has no resource {source}") from None
        return ResourceData(source, content)

    def parse(self, data, context):
        self.parses.append(data)
        return parse_with_namespaces(
            BytesIO(data.content), context, policy=XmlParserPolicy.strict()
        )

    @contextmanager
    def _pyxsd_compilation_scope(self, *, root_read):
        self.scopes.append(root_read)
        yield


class CountingResolver:
    """A fake caller OASIS resolver with a call log."""

    def __init__(self, mapping=None):
        self.mapping = dict(mapping or {})
        self.calls = []

    def locate_uri(self, uri):
        self.calls.append(("locate_uri", uri))
        target = self.mapping.get(uri)
        if target is None:
            return None
        return CatalogResolution(target, ("https://example.test/catalogs/caller.xml",))

    def locate_system(self, system):
        self.calls.append(("locate_system", system))
        return None

    def resolve_uri(self, uri):
        self.calls.append(("resolve_uri", uri))
        return self.mapping.get(uri)

    def resolve_system(self, system):
        self.calls.append(("resolve_system", system))
        return None


def make_profile(*action_ids):
    actions = [ActionSpec(aid, "validate", {"schema": "schema/invoice@1"}) for aid in action_ids]
    record = ProfileRecord("demo", "invoice", "1", source_format="format/doc", actions=actions)
    return ProfileOverlay(str(record.id), (), overlay_id="test-overlay").apply(record)


def counting_compiler(resources=None, *, oasis=None):
    policy = CountingPolicy(
        {MAIN: XSD_DOC, OTHER: XSD_DOC_OTHER, XSLT_URL: XSLT_DOC, CAT_URL: CATALOG_XML}
        if resources is None
        else resources
    )
    compiler = AssociationCompiler(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    return compiler, policy


def document_with_uris(xml, *, base_uri=None, document_uri=None):
    doc = XdmDocument.parse(BytesIO(xml.encode()), base_uri=base_uri, document_uri=document_uri)
    return PipelineDocument(
        (doc,),
        FormatRef("text/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def rich_policy():
    return CountingPolicy({MAIN: XSD_DOC, XSLT_URL: XSLT_DOC, CAT_URL: CATALOG_XML})


# -- settings surface --------------------------------------------------------------------


def test_explicit_dtd_media_authorizes_only_enabled_candidate_checks():
    from pyxsd.pipeline import AssociationPlanCompiler, Validity
    from pyxsd.pipeline.executor import execute_plan

    document = document_with_uris(f'<?xml-model href="{MAIN}" type="application/xml-dtd"?><root/>')
    compiler, policy = counting_compiler({MAIN: b"<!ELEMENT root EMPTY>"})
    assert not compiler.compile(document).validations
    assert policy.reads == []
    program = compiler.compile(document, settings=AssociationSettings(hints=HintMode.ADDITIVE))
    (validation,) = program.validations
    assert validation.language == "dtd"
    assert validation.provenance.root_element is None
    plan = AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    result = execute_plan(plan, document)
    assert result.validity is Validity.VALID
    assert [purpose for _, _, purpose in policy.reads] == ["schema-hint", "schema-hint"]
    report = result.native_reports[validation.id][0]
    assert report.metadata["dtd_mode"] == "application-selected"
    assert report.metadata["dtd_id_scope"] == "candidate"


def test_settings_defaults_are_inspect_without_document_catalogs():
    settings = AssociationSettings()
    assert settings.hints is HintMode.INSPECT
    assert settings.group is None
    assert settings.allow_document_catalogs is False
    assert settings.limits == AssociationLimits()
    assert [mode.value for mode in HintMode] == ["off", "inspect", "additive", "document"]


# -- mode matrix ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "validations", "stylesheet_states", "catalogs", "enabled"),
    [
        (HintMode.OFF, 0, (), 0, False),
        (HintMode.INSPECT, 0, ("disabled",), 0, False),
        (HintMode.ADDITIVE, 1, ("enabled",), 0, True),
        (HintMode.DOCUMENT, 1, ("enabled",), 0, True),
    ],
)
@pytest.mark.parametrize("with_profile", [True, False])
def test_mode_matrix(
    xml_document, mode, validations, stylesheet_states, catalogs, enabled, with_profile
):
    policy = rich_policy()
    oasis = CountingResolver()
    compiler = AssociationCompiler(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    profile = make_profile("profile-validate") if with_profile else None
    before = profile.actions if profile is not None else None
    program = compiler.compile(
        xml_document(RICH_XML),
        profile=profile,
        settings=AssociationSettings(hints=mode),
    )
    assert program.profile is profile
    if profile is not None:
        assert program.profile.actions == before
    assert len(program.validations) == validations
    assert len(program.stylesheets) == len(stylesheet_states)
    for candidate, state in zip(program.stylesheets, stylesheet_states, strict=True):
        assert candidate.enabled is (state == "enabled")
        assert candidate.supported is True
    assert len(program.catalogs) == catalogs
    assert program.provenance.enabled is enabled
    # Discovery always ran: the report retains every association.
    assert [type(a).__name__ for a in program.report.associations] == [
        "CatalogAssociation",
        "XmlModelAssociation",
        "StylesheetAssociation",
    ]
    if mode in (HintMode.OFF, HintMode.INSPECT):
        assert policy.reads == policy.parses == policy.authorizations == policy.scopes == []
        assert oasis.calls == []
        if program.stylesheets:
            assert program.stylesheets[0].content_sha256 is None
        if program.validations:
            assert program.validations[0].provenance.content_sha256 is None
    else:
        assert policy.scopes == [False]
        assert [read[0] for read in policy.reads] == [MAIN, XSLT_URL]
        assert all(read[2] == "schema-hint" for read in policy.reads)
        assert program.validations[0].provenance.content_sha256 == sha256(XSD_DOC).hexdigest()
        assert program.stylesheets[0].content_sha256 == sha256(XSLT_DOC).hexdigest()


def test_off_discards_program_additions_but_keeps_the_report(xml_document):
    compiler, policy = counting_compiler()
    program = compiler.compile(
        xml_document(RICH_XML), settings=AssociationSettings(hints=HintMode.OFF)
    )
    assert program.validations == ()
    assert program.stylesheets == ()
    assert program.catalogs == ()
    assert len(program.report.catalogs) == 1
    assert len(program.report.xml_models) == 1
    assert len(program.report.stylesheets) == 1
    assert policy.reads == []


def test_inspect_stylesheets_are_visible_but_disabled_and_unresolved(xml_document):
    compiler, policy = counting_compiler()
    program = compiler.compile(
        xml_document(RICH_XML), settings=AssociationSettings(hints=HintMode.INSPECT)
    )
    candidate = program.stylesheets[0]
    assert candidate.enabled is False
    assert candidate.supported is True
    assert candidate.content_sha256 is None
    assert "unresolved" in candidate.unsupported_reason
    # I5: inspection reports schema associations only; no validation stubs.
    assert program.validations == ()
    assert len(program.report.xml_models) == 1
    assert program.report.xml_models[0].href == MAIN
    assert policy.reads == []


def test_document_mode_with_profile_equals_additive(xml_document):
    profile = make_profile("profile-validate")
    compiler, _ = counting_compiler()
    document = xml_document(RICH_XML)
    additive = compiler.compile(
        document, profile=profile, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    document_program = compiler.compile(
        document, profile=profile, settings=AssociationSettings(hints=HintMode.DOCUMENT)
    )
    assert additive.profile is profile
    assert document_program.profile is profile
    assert document_program.validations == additive.validations
    assert document_program.stylesheets == additive.stylesheets
    assert document_program.catalogs == additive.catalogs
    assert document_program.provenance == additive.provenance
    assert [v.id for v in document_program.validations] == ["association-0001"]
    assert [s.id for s in document_program.stylesheets] == ["association-0002"]
    assert document_program.stylesheets[0].enabled is True


def test_document_mode_without_profile_is_document_derived(xml_document):
    compiler, _ = counting_compiler()
    program = compiler.compile(
        xml_document(RICH_XML), settings=AssociationSettings(hints=HintMode.DOCUMENT)
    )
    assert program.profile is None
    assert [v.id for v in program.validations] == ["association-0001"]
    assert program.validations[0].language == "xsd"
    assert program.validations[0].resolved_uri == MAIN
    assert program.stylesheets[0].enabled is True


def test_additive_without_profile_is_a_valid_request(xml_document):
    compiler, _ = counting_compiler()
    program = compiler.compile(
        xml_document(RICH_XML), settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    assert program.profile is None
    assert len(program.validations) == 1
    assert program.provenance.enabled is True


def test_default_settings_inspect_and_never_construct_enabled_resolver(xml_document):
    policy = rich_policy()
    oasis = CountingResolver()
    compiler = AssociationCompiler(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    program = compiler.compile(xml_document(RICH_XML))
    assert program.provenance.enabled is False
    assert compiler._resolver is None
    assert policy.reads == oasis.calls == []


def test_enabled_resolver_is_constructed_once_and_reused(xml_document):
    compiler, policy = counting_compiler()
    document = xml_document(RICH_XML)
    first = compiler.compile(document, settings=AssociationSettings(hints=HintMode.ADDITIVE))
    resolver = compiler._resolver
    assert resolver is not None
    second = compiler.compile(document, settings=AssociationSettings(hints=HintMode.DOCUMENT))
    assert compiler._resolver is resolver
    assert first.validations == second.validations
    assert len(policy.reads) == 4


def test_off_and_inspect_perform_no_transport_reads():
    transport = FakeTransport({})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    compiler = AssociationCompiler(resource_policy=remote)
    doc = document_with_uris(
        f'<?xml-model href="https://example.test/docs/main.xsd" schematypens="{XSD_NS}"?>'
        f'<?xml-stylesheet href="{XSLT_URL}" type="text/xsl"?><root/>'
    )
    compiler.compile(doc, settings=AssociationSettings(hints=HintMode.OFF))
    compiler.compile(doc, settings=AssociationSettings(hints=HintMode.INSPECT))
    assert transport.requests == []


# -- document catalogs --------------------------------------------------------------------


def test_document_catalogs_load_only_with_the_opt_in(xml_document):
    compiler, policy = counting_compiler()
    program = compiler.compile(
        xml_document(DOC_CATALOG_XML),
        settings=AssociationSettings(hints=HintMode.ADDITIVE, allow_document_catalogs=True),
    )
    assert program.validations[0].resolved_uri == MAIN
    assert [c.resolved_uri for c in program.catalogs] == [CAT_URL]
    assert program.provenance.document_catalogs == (CAT_URL,)
    assert policy.reads[0][0] == CAT_URL


def test_document_catalogs_are_not_loaded_without_the_opt_in(xml_document):
    compiler, _ = counting_compiler()
    with pytest.raises(AssociationResolutionError) as caught:
        compiler.compile(
            xml_document(DOC_CATALOG_XML),
            settings=AssociationSettings(hints=HintMode.ADDITIVE),
        )
    assert caught.value.code == "association-resource-denied"
    assert caught.value.report is not None
    assert caught.value.remediation is not None


def test_allow_document_catalogs_is_ignored_in_off_and_inspect(xml_document):
    for mode in (HintMode.OFF, HintMode.INSPECT):
        compiler, policy = counting_compiler()
        program = compiler.compile(
            xml_document(DOC_CATALOG_XML),
            settings=AssociationSettings(hints=mode, allow_document_catalogs=True),
        )
        assert program.catalogs == ()
        assert policy.reads == []


def test_caller_oasis_resolver_wins_over_document_catalogs(xml_document):
    oasis = CountingResolver({MAPPED: OTHER})
    compiler, policy = counting_compiler(oasis=oasis)
    program = compiler.compile(
        xml_document(DOC_CATALOG_XML),
        settings=AssociationSettings(hints=HintMode.ADDITIVE, allow_document_catalogs=True),
    )
    assert program.validations[0].resolved_uri == OTHER
    assert program.validations[0].language == "xsd"
    assert oasis.calls == [("locate_uri", MAPPED)]
    assert [c.resolved_uri for c in program.catalogs] == [CAT_URL]
    assert [read[0] for read in policy.reads] == [CAT_URL, OTHER]


# -- unsupported / ambiguous validations --------------------------------------------------


@pytest.mark.parametrize("mode", [HintMode.ADDITIVE, HintMode.DOCUMENT])
def test_selected_unsupported_validation_raises(xml_document, mode):
    compiler, policy = counting_compiler()
    doc = xml_document(f'<?xml-model href="{MAIN}" type="application/x-unknown"?><root/>')
    with pytest.raises(AssociationResolutionError) as caught:
        compiler.compile(doc, settings=AssociationSettings(hints=mode))
    error = caught.value
    assert error.code == "association-language-unsupported"
    assert error.report is not None
    assert error.report.xml_models[0].href == MAIN
    assert error.association is not None
    assert error.association.href == MAIN
    assert error.remediation is not None
    assert policy.reads == []


@pytest.mark.parametrize("mode", [HintMode.ADDITIVE, HintMode.DOCUMENT])
def test_selected_ambiguous_validation_raises(xml_document, mode):
    policy = CountingPolicy({MAIN: UNKNOWN_DOC})
    compiler = AssociationCompiler(resource_policy=policy)  # type: ignore[arg-type]
    doc = xml_document(f'<?xml-model href="{MAIN}" type="application/xml"?><root/>')
    with pytest.raises(AssociationResolutionError) as caught:
        compiler.compile(doc, settings=AssociationSettings(hints=mode))
    assert caught.value.code == "association-language-ambiguous"
    assert caught.value.report is not None
    assert caught.value.remediation is not None


def test_unsupported_stylesheet_stays_a_disabled_candidate(xml_document):
    compiler, policy = counting_compiler()
    doc = xml_document('<?xml-stylesheet href="book.css" type="text/css"?><root/>')
    program = compiler.compile(doc, settings=AssociationSettings(hints=HintMode.ADDITIVE))
    assert program.validations == ()
    candidate = program.stylesheets[0]
    assert candidate.enabled is False
    assert candidate.supported is False
    assert candidate.unsupported_reason == "unsupported stylesheet media type: 'text/css'"
    assert policy.reads == []


def test_stylesheet_only_document_has_no_validation_plan(xml_document):
    compiler, _ = counting_compiler()
    doc = xml_document(f'<?xml-stylesheet href="{XSLT_URL}" type="text/xsl"?><root/>')
    program = compiler.compile(doc, settings=AssociationSettings(hints=HintMode.ADDITIVE))
    assert program.profile is None
    assert program.validations == ()
    assert program.stylesheets[0].enabled is True
    assert program.stylesheets[0].id == "association-0001"


# -- group and limits feed discovery --------------------------------------------------------


def test_group_setting_selects_only_the_matching_xml_model(xml_document):
    compiler, _ = counting_compiler()
    doc = xml_document(
        f'<?xml-model href="{MAIN}" schematypens="{XSD_NS}" group="g1"?>'
        f'<?xml-model href="{OTHER}" schematypens="{XSD_NS}" group="g2"?>'
        "<root/>"
    )
    program = compiler.compile(
        doc, settings=AssociationSettings(hints=HintMode.ADDITIVE, group="g2")
    )
    assert [v.href for v in program.validations] == [OTHER]
    assert program.report.group == "g2"


def test_limits_setting_bounds_discovery(xml_document):
    compiler, _ = counting_compiler()
    with pytest.raises(AssociationLimitError):
        compiler.compile(
            xml_document(RICH_XML),
            settings=AssociationSettings(
                hints=HintMode.INSPECT, limits=AssociationLimits(max_associations=1)
            ),
        )


# -- base URI -------------------------------------------------------------------------------


def test_explicit_base_uri_resolves_relative_hrefs(xml_document):
    policy = CountingPolicy({MAIN: XSD_DOC, XSLT_URL: XSLT_DOC})
    compiler = AssociationCompiler(resource_policy=policy)  # type: ignore[arg-type]
    doc = document_with_uris(
        f'<?xml-model href="main.xsd" schematypens="{XSD_NS}"?>'
        f'<?xml-stylesheet href="styles/main.xsl" type="text/xsl"?><root/>',
        base_uri=BASE,
    )
    program = compiler.compile(doc, settings=AssociationSettings(hints=HintMode.ADDITIVE))
    assert program.validations[0].resolved_uri == MAIN
    assert program.stylesheets[0].resolved_uri == XSLT_URL
    assert policy.reads == [
        (MAIN, BASE, "schema-hint"),
        (XSLT_URL, BASE, "schema-hint"),
    ]


def test_base_uri_wins_over_document_uri_and_report_source():
    policy = CountingPolicy({MAIN: XSD_DOC})
    compiler = AssociationCompiler(resource_policy=policy)  # type: ignore[arg-type]
    doc = document_with_uris(
        f'<?xml-model href="main.xsd" schematypens="{XSD_NS}"?><root/>',
        base_uri=BASE,
        document_uri="https://example.test/other/instance.xml",
    )
    program = compiler.compile(doc, settings=AssociationSettings(hints=HintMode.ADDITIVE))
    assert program.validations[0].resolved_uri == MAIN
    assert program.report.source == "memory"


def test_document_uri_is_the_base_when_base_uri_is_absent():
    policy = CountingPolicy({MAIN: XSD_DOC})
    compiler = AssociationCompiler(resource_policy=policy)  # type: ignore[arg-type]
    doc = document_with_uris(
        f'<?xml-model href="main.xsd" schematypens="{XSD_NS}"?><root/>',
        document_uri=BASE,
    )
    # parse() defaults base_uri to document_uri; clear it to exercise the fallback.
    doc.tree._base_uri = None
    program = compiler.compile(doc, settings=AssociationSettings(hints=HintMode.ADDITIVE))
    assert program.validations[0].resolved_uri == MAIN


def test_inspect_resolves_candidates_against_the_document_base_without_io():
    policy = CountingPolicy()
    compiler = AssociationCompiler(resource_policy=policy)  # type: ignore[arg-type]
    doc = document_with_uris(
        f'<?xml-model href="main.xsd" schematypens="{XSD_NS}"?>'
        f'<?xml-stylesheet href="styles/main.xsl" type="text/xsl"?><root/>',
        base_uri=BASE,
    )
    program = compiler.compile(doc, settings=AssociationSettings(hints=HintMode.INSPECT))
    assert program.validations == ()
    assert program.stylesheets[0].resolved_uri == XSLT_URL
    assert program.stylesheets[0].content_sha256 is None
    assert policy.reads == []


def test_xdm_node_document_is_accepted_directly(xml_document):
    compiler, _ = counting_compiler()
    pipeline_doc = xml_document(RICH_XML)
    program = compiler.compile(
        pipeline_doc.tree, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    assert len(program.validations) == 1


# -- constructor rules ------------------------------------------------------------------------


def test_catalog_without_policy_is_an_error_at_construction():
    with pytest.raises(CatalogDefinitionError, match="resource_policy"):
        AssociationCompiler(catalog=object())  # type: ignore[arg-type]


def test_verified_store_without_policy_is_an_error_at_construction():
    with pytest.raises(CatalogDefinitionError, match="resource_policy"):
        AssociationCompiler(verified_store=object())  # type: ignore[arg-type]


def test_catalog_and_store_with_a_policy_construct_without_reads():
    policy = CountingPolicy()
    compiler = AssociationCompiler(
        catalog=object(),
        verified_store=object(),
        resource_policy=policy,  # type: ignore[arg-type]
    )
    assert compiler is not None
    assert policy.reads == []


@pytest.mark.parametrize("mode", [HintMode.OFF, HintMode.INSPECT])
def test_off_and_inspect_never_construct_resolver_with_unusable_catalog(xml_document, mode):
    # M8: even with catalog/store objects that would fail resolver
    # construction, OFF/INSPECT must not construct the enabled resolver.
    policy = rich_policy()
    oasis = CountingResolver()
    transport = FakeTransport({})
    compiler = AssociationCompiler(
        catalog=object(),  # type: ignore[arg-type]
        verified_store=object(),  # type: ignore[arg-type]
        resource_policy=policy,  # type: ignore[arg-type]
        uri_resolver=oasis,  # type: ignore[arg-type]
    )
    program = compiler.compile(xml_document(RICH_XML), settings=AssociationSettings(hints=mode))
    assert compiler._resolver is None
    assert policy.reads == policy.authorizations == policy.parses == policy.scopes == []
    assert oasis.calls == []
    assert transport.requests == []
    assert program.validations == ()


def test_enabled_compile_delegates_catalog_type_validation_to_the_resolver(xml_document):
    compiler = AssociationCompiler(catalog=object(), resource_policy=CountingPolicy())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="catalog must be a Catalog"):
        compiler.compile(
            xml_document(RICH_XML), settings=AssociationSettings(hints=HintMode.ADDITIVE)
        )


# -- argument validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "settings",
    [
        "additive",
        AssociationSettings(hints="additive"),  # type: ignore[arg-type]
        AssociationSettings(group=7),  # type: ignore[arg-type]
        AssociationSettings(allow_document_catalogs=1),  # type: ignore[arg-type]
        AssociationSettings(limits=None),  # type: ignore[arg-type]
        AssociationSettings(limits="tight"),  # type: ignore[arg-type]
    ],
)
def test_compile_rejects_invalid_settings(xml_document, settings):
    compiler, _ = counting_compiler()
    with pytest.raises(TypeError):
        compiler.compile(xml_document(RICH_XML), settings=settings)


def test_compile_rejects_a_non_profile(xml_document):
    compiler, _ = counting_compiler()
    with pytest.raises(TypeError, match="ResolvedProfile"):
        compiler.compile(xml_document(RICH_XML), profile=object())  # type: ignore[arg-type]


def test_compile_rejects_a_non_document():
    compiler, _ = counting_compiler()
    with pytest.raises(TypeError, match="PipelineDocument"):
        compiler.compile("<root/>")  # type: ignore[arg-type]


def test_compile_rejects_a_bare_profile_record(xml_document):
    compiler, _ = counting_compiler()
    record = ProfileRecord("demo", "invoice", "1", source_format="format/doc", actions=())
    with pytest.raises(TypeError, match="ResolvedProfile"):
        compiler.compile(xml_document(RICH_XML), profile=record)  # type: ignore[arg-type]
