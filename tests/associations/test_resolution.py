"""Policy-authorized association resolution: I/O discipline, language, fragments."""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from tests.test_remote_policy import FakeTransport, Resolver, response

from pyxsd.associations.errors import AssociationResolutionError
from pyxsd.associations.model import (
    AssociationReport,
    CatalogAssociation,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.associations.resolution import AssociationResolver
from pyxsd.associations.xml_model import (
    infer_declared_language,
    media_language_evidence,
    normalize_media_type,
)
from pyxsd.catalog import (
    Catalog,
    CatalogDefinitionError,
    CatalogResourcePolicy,
    FetchMode,
    FileCatalogSource,
    ResourceCache,
    ResourceUnavailable,
    VerifiedResourceStore,
)
from pyxsd.catalog.oasis import CatalogResolution, XmlCatalog, XmlCatalogResolver
from pyxsd.locations import IssueLocation, SourceTextSpan
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xml_policy import XmlParserPolicy

XSD_NS = "http://www.w3.org/2001/XMLSchema"
RNG_NS = "http://relaxng.org/ns/structure/1.0"
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"
NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XSLT_NS = "http://www.w3.org/1999/XSL/Transform"

BASE = "https://example.test/docs/instance.xml"
MAIN = "https://example.test/docs/main.xsd"
OTHER_XSD = "https://example.test/docs/other.xsd"
RNG_URL = "https://example.test/docs/rules.rng"
XSLT_URL = "https://example.test/docs/styles/main.xsl"
REMOTE_ROOT = "https://a.example/root.xsd"

XSD_DOC = (
    f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:example">'
    '<xs:element name="root" type="xs:string"/></xs:schema>'
).encode()
XSD_DOC_OTHER_NS = (
    f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:other">'
    '<xs:element name="root" type="xs:string"/></xs:schema>'
).encode()
RNG_DOC = f'<grammar xmlns="{RNG_NS}"><start><empty/></start></grammar>'.encode()
SCHEMATRON_DOC = f'<schema xmlns="{SCHEMATRON_NS}"><title>t</title></schema>'.encode()
NVDL_DOC = f'<nvdl xmlns="{NVDL_NS}"/>'.encode()
XSLT_DOC = f'<xsl:stylesheet version="1.0" xmlns:xsl="{XSLT_NS}"/>'.encode()
UNKNOWN_DOC = b"<thing/>"
RNC_TEXT = b"namespace ex = 'urn:example'\nstart = empty\n"


class CountingPolicy:
    """A fake resource policy recording every authorization, read, parse, and scope."""

    def __init__(
        self,
        resources: dict[str, bytes] | None = None,
        *,
        deny: frozenset[str] = frozenset(),
        final_ids: dict[str, str] | None = None,
    ) -> None:
        self.resources = dict(resources or {})
        self.deny = deny
        self.final_ids = dict(final_ids or {})
        self.authorizations: list[tuple[str, str | None, str]] = []
        self.reads: list[tuple[str, str | None, str]] = []
        self.parses: list[ResourceData] = []
        self.scopes: list[bool] = []

    def authorize(self, source: str, *, base: str | None, purpose: str) -> str:
        self.authorizations.append((source, base, purpose))
        if source in self.deny:
            raise ResourcePolicyError(f"fake policy denies {source}")
        return source

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        self.authorize(source, base=base, purpose=purpose)
        try:
            content = self.resources[source]
        except KeyError:
            raise ResourcePolicyError(f"fake policy has no resource {source}") from None
        return ResourceData(self.final_ids.get(source, source), content)

    def parse(self, data: ResourceData, context: NamespaceContext):  # type: ignore[no-untyped-def]
        self.parses.append(data)
        return parse_with_namespaces(
            BytesIO(data.content), context, policy=XmlParserPolicy.strict()
        )

    @contextmanager
    def _pyxsd_compilation_scope(self, *, root_read: bool):  # type: ignore[no-untyped-def]
        self.scopes.append(root_read)
        yield


class CountingResolver:
    """A fake OASIS resolver with locate provenance and a call log."""

    def __init__(self, mapping: dict[str, str] | None = None, *, fail: bool = False) -> None:
        self.mapping = dict(mapping or {})
        self.fail = fail
        self.calls: list[tuple[str, str]] = []

    def locate_uri(self, uri: str) -> CatalogResolution | None:
        self.calls.append(("locate_uri", uri))
        if self.fail:
            raise CatalogDefinitionError("fake catalog chain is broken")
        target = self.mapping.get(uri)
        if target is None:
            return None
        return CatalogResolution(target, ("https://example.test/catalogs/caller.xml",))

    def locate_system(self, system: str) -> CatalogResolution | None:
        self.calls.append(("locate_system", system))
        return None

    def resolve_uri(self, uri: str) -> str | None:
        self.calls.append(("resolve_uri", uri))
        return self.mapping.get(uri)

    def resolve_system(self, system: str) -> str | None:
        self.calls.append(("resolve_system", system))
        return None


def xml_model(href: str, ordinal: int = 0, **kwargs) -> XmlModelAssociation:  # type: ignore[no-untyped-def]
    kwargs.setdefault("selected", True)
    return XmlModelAssociation(href=href, ordinal=ordinal, **kwargs)


def report_of(*associations, source: str | None = BASE) -> AssociationReport:  # type: ignore[no-untyped-def]
    return AssociationReport(source=source, associations=tuple(associations))


def oasis_catalog_xml(mapping: dict[str, str]) -> bytes:
    entries = "".join(f'<uri name="{name}" uri="{target}"/>' for name, target in mapping.items())
    return (
        f'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">{entries}</catalog>'
    ).encode()


def load_catalog(
    tmp_path: Path,
    *,
    content: bytes = XSD_DOC,
    url: str = REMOTE_ROOT,
    media: str = "application/xml",
) -> Catalog:
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "associations/test_resolution/1"\nnamespace = "demo"\nmanifest_revision = "1"\n'
        "[resources.root]\n"
        'revision = "1"\n'
        f"url = {url!r}\n"
        f'sha256 = "{sha256(content).hexdigest()}"\n'
        f'media_type = "{media}"\n',
        encoding="utf-8",
    )
    return Catalog.load([FileCatalogSource(manifest)])


class CountingRemote(RemoteResourcePolicy):
    """Remote policy counting authorize() calls; read() delegates to the base class."""

    def __init__(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(**kwargs)
        self.authorizations: list[tuple[str, str | None, str]] = []
        self.revoked = False

    def authorize(self, source: str, *, base: str | None, purpose: str) -> str:
        self.authorizations.append((source, base, purpose))
        if self.revoked:
            raise ResourcePolicyError("revoked by mutable policy")
        return super().authorize(source, base=base, purpose=purpose)

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        return super().read(source, base=base, purpose=purpose)


# -- shared media evidence ------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("Application/XML; charset=utf-8", "application/xml"),
        ("  text/xml  ", "text/xml"),
        ("application/x-rnc; charset=utf-8", "application/x-rnc"),
        ("", ""),
    ],
)
def test_normalize_media_type_strips_parameters_and_case(value, expected) -> None:  # type: ignore[no-untyped-def]
    assert normalize_media_type(value) == expected


@pytest.mark.parametrize(
    ("value", "language", "supported"),
    [
        ("application/relax-ng-compact-syntax", "rnc", True),
        ("Application/XML-DTD; charset=utf-8", "dtd", True),
        ("application/x-rnc", "rnc", True),
        ("Application/X-RNC; charset=utf-8", "rnc", True),
        ("application/xml", None, True),
        ("text/xml; charset=utf-8", None, True),
        (None, None, True),
        ("application/x-unknown", None, False),
        ("", None, False),
    ],
)
def test_media_language_evidence_table(value, language, supported) -> None:  # type: ignore[no-untyped-def]
    evidence = media_language_evidence(value)
    assert evidence.language == language
    assert evidence.supported is supported


def test_infer_declared_language_uses_normalized_media() -> None:
    legacy = XmlModelAssociation(href="s.rnc", ordinal=0, type="APPLICATION/X-RNC; charset=utf-8")
    assert infer_declared_language(legacy) == "rnc"
    generic = XmlModelAssociation(href="s.xml", ordinal=0, type="Text/Xml; charset=utf-8")
    assert infer_declared_language(generic) is None


# -- unresolved (OFF / INSPECT) path ----------------------------------------------------


def test_unresolved_path_returns_metadata_with_zero_io() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    oasis = CountingResolver({MAIN: OTHER_XSD})
    resolver = AssociationResolver(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    location = IssueLocation("instance.xml", (), span=SourceTextSpan(0, 10, 1, 1, 1, 11))
    report = report_of(
        CatalogAssociation(
            catalog="https://example.test/docs/cat.xml", ordinal=0, ordering_valid=True
        ),
        xml_model(MAIN, 1, schematypens=XSD_NS, source_location=location),
        XsdAssociation(href=OTHER_XSD, namespace="urn:example", source="schemaLocation", ordinal=0),
        XmlModelAssociation(href=MAIN, ordinal=9, schematypens=XSD_NS),
        StylesheetAssociation(href="book.css", ordinal=2, type="text/css"),
        StylesheetAssociation(href=XSLT_URL, ordinal=3, type="text/xsl"),
    )
    resolved = resolver.resolve_unresolved(report)
    assert policy.reads == policy.parses == policy.authorizations == policy.scopes == []
    assert oasis.calls == []
    assert resolved.catalogs == ()
    assert resolved.provenance.enabled is False
    assert resolved.enabled is False
    assert resolver.uri_resolver is oasis
    # I5: inspection never populates validation stubs; the schema
    # associations remain visible only in the report.
    assert resolved.validations == ()
    assert resolved.report is report
    assert [s.id for s in resolved.stylesheets] == ["association-0001", "association-0002"]
    assert [(s.enabled, s.supported) for s in resolved.stylesheets] == [
        (False, False),
        (False, True),
    ]
    assert "unresolved" in resolved.stylesheets[1].unsupported_reason  # type: ignore[union-attr]


def test_unresolved_path_rejects_a_non_report() -> None:
    resolver = AssociationResolver(resource_policy=CountingPolicy())
    with pytest.raises(TypeError, match="AssociationReport"):
        resolver.resolve_unresolved("not-a-report")  # type: ignore[arg-type]


# -- enabled resolution: scope, denial, partial report ---------------------------------


def test_enabled_resolution_runs_in_nonroot_schema_hint_scope() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN, schematypens=XSD_NS))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert policy.scopes == [False]
    assert policy.reads == [(MAIN, BASE, "schema-hint")]
    assert policy.authorizations == [(MAIN, BASE, "schema-hint")]
    validation = resolved.validations[0]
    assert validation.id == "association-0001"
    assert validation.language == "xsd"
    assert validation.resolved_uri == MAIN
    assert validation.namespace == "urn:example"
    assert validation.provenance.content_sha256 == sha256(XSD_DOC).hexdigest()
    assert validation.provenance.root_element == f"{{{XSD_NS}}}schema"
    assert resolved.provenance.enabled is True
    assert resolved.enabled is True


def test_enabled_denial_raises_operational_error_with_partial_report() -> None:
    location = IssueLocation("instance.xml", (), span=SourceTextSpan(20, 30, 1, 21, 1, 31))
    denied = xml_model(OTHER_XSD, 1, schematypens=XSD_NS, source_location=location)
    policy = CountingPolicy({MAIN: XSD_DOC, OTHER_XSD: XSD_DOC}, deny=frozenset({OTHER_XSD}))
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN, 0, schematypens=XSD_NS), denied)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    error = caught.value
    assert error.code == "association-resource-denied"
    assert error.report is report
    assert error.association is denied
    assert error.location is location
    assert error.remediation is not None
    assert OTHER_XSD in error.remediation.summary
    assert isinstance(error.__cause__, ResourcePolicyError)
    assert error.partial is not None
    assert [v.id for v in error.partial.validations] == ["association-0001"]
    assert policy.authorizations[-1] == (OTHER_XSD, BASE, "schema-hint")


def test_enabled_resolution_rejects_bad_arguments() -> None:
    resolver = AssociationResolver(resource_policy=CountingPolicy())
    with pytest.raises(TypeError, match="AssociationReport"):
        resolver.resolve_enabled("nope", allow_document_catalogs=False)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="allow_document_catalogs"):
        resolver.resolve_enabled(report_of(), allow_document_catalogs="yes")  # type: ignore[arg-type]


def test_unselected_xml_model_is_not_resolved() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(XmlModelAssociation(href=MAIN, ordinal=0, schematypens=XSD_NS))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations == ()
    assert policy.reads == []


def test_fragment_only_validation_fails_without_a_read() -> None:
    policy = CountingPolicy()
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model("#types", schematypens=XSD_NS))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-resource-unavailable"
    assert policy.reads == []


def test_oasis_mapping_failure_is_operational() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    oasis = CountingResolver(fail=True)
    resolver = AssociationResolver(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN, schematypens=XSD_NS))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    # A broken catalog definition is catalog-plane unavailability (I1).
    assert caught.value.code == "association-resource-unavailable"
    assert caught.value.association is report.associations[0]
    assert policy.reads == []


# -- constructor composition (mirrors the NVDL loader) ----------------------------------


def test_constructor_requires_policy_and_store_for_catalog(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path)
    with pytest.raises(CatalogDefinitionError) as caught:
        AssociationResolver(catalog=catalog)
    assert caught.value.path == ("resource_policy",)
    policy = CountingPolicy({REMOTE_ROOT: XSD_DOC})
    with pytest.raises(CatalogDefinitionError) as caught:
        AssociationResolver(resource_policy=policy, catalog=catalog)  # type: ignore[arg-type]
    assert caught.value.path == ("resource_store",)
    with pytest.raises(TypeError, match="catalog must be a Catalog"):
        AssociationResolver(resource_policy=policy, catalog=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="uri_resolver"):
        AssociationResolver(resource_policy=policy, uri_resolver=object())  # type: ignore[arg-type]


def test_constructor_store_only_rules(tmp_path: Path) -> None:
    load_catalog(tmp_path)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    with pytest.raises(CatalogDefinitionError) as caught:
        AssociationResolver(resource_store=store)
    assert caught.value.path == ("resource_policy",)
    policy = CountingPolicy({REMOTE_ROOT: XSD_DOC})
    with pytest.raises(CatalogDefinitionError, match="requires a Catalog"):
        AssociationResolver(resource_policy=policy, resource_store=store)  # type: ignore[arg-type]


def test_constructor_reuses_precomposed_policy_and_adopts_catalog(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    remote = CountingRemote(transport=FakeTransport({}), resolver=Resolver())
    precomposed = CatalogResourcePolicy(catalog, remote, store=store)
    resolver = AssociationResolver(resource_policy=precomposed, resource_store=store)
    assert resolver.resource_policy is precomposed
    assert resolver.catalog is catalog
    assert resolver.resource_store is store

    other_store = VerifiedResourceStore(ResourceCache(tmp_path / "cache2"))
    with pytest.raises(CatalogDefinitionError, match="another catalog or store"):
        AssociationResolver(
            resource_policy=precomposed, catalog=catalog, resource_store=other_store
        )
    with pytest.raises(CatalogDefinitionError, match="requires a Catalog"):
        AssociationResolver(resource_policy=precomposed, resource_store=other_store)


def test_cached_https_reauthorizes_and_revocation_denies(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.resolve("catalog:demo/resource/root@1")
    store.put(record, ResourceData(REMOTE_ROOT, XSD_DOC), provenance=record.provenance)
    transport = FakeTransport({})
    remote = CountingRemote(
        allowed_origins=["https://a.example"],
        allow_remote_hints=True,
        allow_local_remote=True,
        transport=transport,
        resolver=Resolver(),
    )
    resolver = AssociationResolver(resource_policy=remote, catalog=catalog, resource_store=store)
    report = report_of(xml_model(REMOTE_ROOT, schematypens=XSD_NS), source=None)
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    validation = resolved.validations[0]
    assert validation.provenance.record_id == str(record.id)
    assert validation.provenance.content_sha256 == sha256(XSD_DOC).hexdigest()
    assert remote.authorizations  # cached bytes went through authorize()
    assert transport.requests == []

    remote.revoked = True
    attempts = len(remote.authorizations)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-resource-denied"
    assert len(remote.authorizations) > attempts
    assert transport.requests == []


# -- ordering: caller catalogs, document catalogs, base ---------------------------------


def test_caller_oasis_mapping_wins_over_document_catalogs() -> None:
    document_target = "https://example.test/docs/via-document.xsd"
    policy = CountingPolicy(
        {
            MAIN: XSD_DOC,
            document_target: XSD_DOC,
            "https://example.test/docs/cat.xml": oasis_catalog_xml({MAIN: document_target}),
        }
    )
    oasis = CountingResolver({MAIN: MAIN})
    resolver = AssociationResolver(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    report = report_of(
        CatalogAssociation(
            catalog="cat.xml",
            ordinal=0,
            ordering_valid=True,
            base_uri=BASE,
        ),
        xml_model(MAIN, 1, schematypens=XSD_NS),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert resolved.validations[0].resolved_uri == MAIN
    assert [c.resolved_uri for c in resolved.catalogs] == ["https://example.test/docs/cat.xml"]
    assert (
        resolved.catalogs[0].content_sha256
        == sha256(policy.resources[resolved.catalogs[0].resolved_uri]).hexdigest()
    )
    assert resolved.provenance.document_catalogs == ("https://example.test/docs/cat.xml",)
    assert resolved.validations[0].provenance.catalogs == (  # type: ignore[attr-defined]
        "https://example.test/catalogs/caller.xml",
    )


def test_document_catalog_maps_after_caller_miss_and_relative_uses_base() -> None:
    mapped = "https://example.test/docs/mapped.xsd"
    policy = CountingPolicy(
        {
            mapped: XSD_DOC,
            "https://example.test/docs/cat.xml": oasis_catalog_xml(
                {"https://example.test/docs/rel.xsd": mapped}
            ),
        }
    )
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(
        CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True, base_uri=BASE),
        xml_model("rel.xsd", 1, schematypens=XSD_NS),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert resolved.validations[0].resolved_uri == mapped
    assert policy.reads[0][0] == "https://example.test/docs/cat.xml"


def test_document_catalogs_not_loaded_when_not_allowed_or_not_valid() -> None:
    for ordering_valid, allowed in ((True, False), (False, True)):
        policy = CountingPolicy({MAIN: XSD_DOC})
        resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
        report = report_of(
            CatalogAssociation(
                catalog="cat.xml", ordinal=0, ordering_valid=ordering_valid, base_uri=BASE
            ),
            xml_model(MAIN, 1, schematypens=XSD_NS),
        )
        resolved = resolver.resolve_enabled(report, allow_document_catalogs=allowed)
        assert resolved.catalogs == ()
        assert [read[0] for read in policy.reads] == [MAIN]


def test_document_catalog_load_denial_is_operational() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC}, deny=frozenset({"https://example.test/docs/cat.xml"}))
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    catalog = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True, base_uri=BASE)
    report = report_of(catalog, xml_model(MAIN, 1, schematypens=XSD_NS))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert caught.value.association is catalog
    assert caught.value.partial is not None
    assert caught.value.partial.validations == ()


def test_relative_href_resolves_against_document_base() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model("main.xsd", schematypens=XSD_NS))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations[0].resolved_uri == MAIN
    assert policy.reads == [(MAIN, BASE, "schema-hint")]


# -- language confirmation ---------------------------------------------------------------


def _resolve_one(association, resources: dict[str, bytes], **kwargs) -> object:  # type: ignore[no-untyped-def]
    policy = CountingPolicy(resources)
    resolver = AssociationResolver(resource_policy=policy, **kwargs)  # type: ignore[arg-type]
    report = report_of(association)
    return resolver.resolve_enabled(report, allow_document_catalogs=False), policy


def test_bare_xml_uses_root_evidence_for_rng() -> None:
    resolved, _ = _resolve_one(xml_model(RNG_URL), {RNG_URL: RNG_DOC})  # type: ignore[assignment]
    validation = resolved.validations[0]  # type: ignore[attr-defined]
    assert validation.language == "rng"
    assert validation.provenance.root_element == f"{{{RNG_NS}}}grammar"


@pytest.mark.parametrize(
    ("media", "content", "url"),
    [
        ("application/x-rnc", RNC_TEXT, "https://example.test/docs/rules.rnc"),
        ("application/relax-ng-compact-syntax; charset=utf-8", RNC_TEXT, RNG_URL),
        ("Text/Xml; charset=utf-8", XSD_DOC, MAIN),
    ],
)
def test_media_evidence_with_parameters_and_legacy_rnc(media, content, url) -> None:  # type: ignore[no-untyped-def]
    resolved, _ = _resolve_one(xml_model(url, type=media), {url: content})  # type: ignore[assignment]
    expected = "rnc" if "rnc" in media.lower() or "compact" in media.lower() else "xsd"
    assert resolved.validations[0].language == expected  # type: ignore[attr-defined]


def test_actual_root_overrides_advisory_rnc_media() -> None:
    resolved, _ = _resolve_one(  # type: ignore[assignment]
        xml_model(RNG_URL, type="application/x-rnc"), {RNG_URL: RNG_DOC}
    )
    assert resolved.validations[0].language == "rng"  # type: ignore[attr-defined]


def test_schematypens_schematron_and_nvdl_languages() -> None:
    sch_url = "https://example.test/docs/rules.sch"
    resolved, _ = _resolve_one(  # type: ignore[assignment]
        xml_model(sch_url, schematypens=SCHEMATRON_NS, phase="#DEFAULT"), {sch_url: SCHEMATRON_DOC}
    )
    assert resolved.validations[0].language == "schematron"  # type: ignore[attr-defined]
    assert resolved.validations[0].phase == "#DEFAULT"  # type: ignore[attr-defined]

    nvdl_url = "https://example.test/docs/script.nvdl"
    resolved, _ = _resolve_one(  # type: ignore[assignment]
        xml_model(nvdl_url, schematypens=NVDL_NS), {nvdl_url: NVDL_DOC}
    )
    assert resolved.validations[0].language == "nvdl"  # type: ignore[attr-defined]


def test_schematypens_conflicting_with_root_is_ambiguous() -> None:
    association = xml_model(MAIN, schematypens=XSD_NS, source_location=None)
    with pytest.raises(AssociationResolutionError) as caught:
        _resolve_one(association, {MAIN: RNG_DOC})
    assert caught.value.code == "association-language-ambiguous"
    assert caught.value.association is association


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (UNKNOWN_DOC, "association-language-ambiguous"),
        (b"not xml at all", "association-root-evidence-unavailable"),
    ],
)
def test_bare_xml_ambiguity_is_operational(content: bytes, code: str) -> None:
    with pytest.raises(AssociationResolutionError) as caught:
        _resolve_one(xml_model(MAIN), {MAIN: content})
    assert caught.value.code == code


def test_xsi_hint_with_unknown_root_keeps_explicit_xsd() -> None:
    association = XsdAssociation(
        href=MAIN, namespace=None, source="noNamespaceSchemaLocation", ordinal=0
    )
    resolved, _ = _resolve_one(association, {MAIN: UNKNOWN_DOC})  # type: ignore[assignment]
    assert resolved.validations[0].language == "xsd"  # type: ignore[attr-defined]


def test_xsi_hint_conflicting_with_rng_root_is_ambiguous() -> None:
    association = XsdAssociation(
        href=RNG_URL, namespace="urn:example", source="schemaLocation", ordinal=0
    )
    with pytest.raises(AssociationResolutionError) as caught:
        _resolve_one(association, {RNG_URL: RNG_DOC})
    assert caught.value.code == "association-language-ambiguous"


def test_unknown_media_type_is_unsupported_and_never_read() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN, type="application/x-unknown"))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-language-unsupported"
    assert policy.reads == []


def test_unknown_schematypens_is_unsupported_and_never_read() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN, schematypens="urn:example:unknown"))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-language-unsupported"
    assert policy.reads == []


def test_record_media_unsupported_overrides_bare_xml_root(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path, media="application/x-unknown")
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.resolve("catalog:demo/resource/root@1")
    store.put(record, ResourceData(REMOTE_ROOT, XSD_DOC), provenance=record.provenance)
    remote = CountingRemote(
        allowed_origins=["https://a.example"],
        allow_remote_hints=True,
        allow_local_remote=True,
        transport=FakeTransport({}),
        resolver=Resolver(),
    )
    resolver = AssociationResolver(resource_policy=remote, catalog=catalog, resource_store=store)
    report = report_of(xml_model(REMOTE_ROOT), source=None)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-language-unsupported"


# -- stylesheets --------------------------------------------------------------------------


def test_stylesheet_fragment_restores_after_uri_resolution() -> None:
    policy = CountingPolicy({XSLT_URL: XSLT_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(
        StylesheetAssociation(href="styles/main.xsl#style", ordinal=0, type="text/xsl")
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    candidate = resolved.stylesheets[0]
    assert candidate.resolved_uri == f"{XSLT_URL}#style"
    assert candidate.enabled is True
    assert candidate.supported is True
    assert candidate.content_sha256 == sha256(XSLT_DOC).hexdigest()
    assert policy.reads == [(XSLT_URL, BASE, "schema-hint")]


def test_fragment_only_stylesheet_is_never_fetched() -> None:
    policy = CountingPolicy()
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(StylesheetAssociation(href="#style", ordinal=0, type="text/xsl"))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    candidate = resolved.stylesheets[0]
    assert candidate.resolved_uri == f"{BASE}#style"
    assert candidate.enabled is False
    assert candidate.supported is True
    assert candidate.content_sha256 is None
    assert "fragment" in (candidate.unsupported_reason or "")
    assert policy.reads == []

    no_base = report_of(
        StylesheetAssociation(href="#style", ordinal=0, type="text/xsl"), source=None
    )
    resolved = resolver.resolve_enabled(no_base, allow_document_catalogs=False)
    assert resolved.stylesheets[0].resolved_uri == "#style"
    assert policy.reads == []


@pytest.mark.parametrize(
    ("media", "content"),
    [
        (None, XSLT_DOC),
        ("application/xml; charset=utf-8", XSLT_DOC),
        ("TEXT/XML", XSLT_DOC),
        ("application/xslt+xml", XSLT_DOC),
    ],
)
def test_stylesheet_root_evidence_confirms_xslt(media, content) -> None:  # type: ignore[no-untyped-def]
    policy = CountingPolicy({XSLT_URL: content})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(StylesheetAssociation(href=XSLT_URL, ordinal=0, type=media))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.stylesheets[0].enabled is True
    assert resolved.stylesheets[0].supported is True


def test_stylesheet_actual_root_overrides_advisory_type() -> None:
    policy = CountingPolicy({XSLT_URL: RNG_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(StylesheetAssociation(href=XSLT_URL, ordinal=0, type="text/xsl"))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    candidate = resolved.stylesheets[0]
    assert candidate.enabled is False
    assert candidate.supported is False
    assert "not an XSLT" in (candidate.unsupported_reason or "")


def test_unsupported_stylesheet_type_is_never_read_or_treated_as_xslt() -> None:
    policy = CountingPolicy({XSLT_URL: XSLT_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(StylesheetAssociation(href="styles/book.css", ordinal=0, type="text/css"))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    candidate = resolved.stylesheets[0]
    assert candidate.enabled is False
    assert candidate.supported is False
    # M1: enabled-mode unsupported candidates resolve lexically like INSPECT.
    assert candidate.resolved_uri == "https://example.test/docs/styles/book.css"
    assert policy.reads == []


def test_stylesheet_non_xml_content_stays_disabled_not_operational() -> None:
    policy = CountingPolicy({XSLT_URL: b"body { color: black; }"})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(StylesheetAssociation(href=XSLT_URL, ordinal=0, type="text/xsl"))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    candidate = resolved.stylesheets[0]
    assert candidate.enabled is False
    assert candidate.supported is False


def test_supported_stylesheet_denial_is_operational() -> None:
    policy = CountingPolicy({XSLT_URL: XSLT_DOC}, deny=frozenset({XSLT_URL}))
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(StylesheetAssociation(href=XSLT_URL, ordinal=0, type="text/xsl"))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-resource-denied"


# -- no-policy local path -------------------------------------------------------------------


def test_no_policy_local_files_resolve_strictly(tmp_path: Path) -> None:
    schema = tmp_path / "main.xsd"
    schema.write_bytes(XSD_DOC)
    resolver = AssociationResolver()
    report = AssociationReport(
        source=str(tmp_path / "instance.xml"),
        associations=(xml_model("main.xsd", schematypens=XSD_NS),),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations[0].resolved_uri == str(schema.resolve())
    assert resolved.validations[0].provenance.content_sha256 == sha256(XSD_DOC).hexdigest()


def test_no_policy_remote_href_is_denied(tmp_path: Path) -> None:
    resolver = AssociationResolver()
    report = report_of(xml_model("https://example.test/main.xsd", schematypens=XSD_NS), source=None)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-resource-denied"
    assert tmp_path  # keep fixture use explicit


# -- error value semantics ------------------------------------------------------------------


def test_resolution_error_defaults_location_from_association() -> None:
    location = IssueLocation("instance.xml", ())
    association = xml_model(MAIN, source_location=location)
    error = AssociationResolutionError(
        "association-language-ambiguous",
        "ambiguous",
        report=report_of(association),
        association=association,
    )
    assert error.location is location
    assert error.partial is None
    assert error.remediation is None
    with pytest.raises(TypeError, match="Remediation"):
        AssociationResolutionError(
            "association-resource-denied",
            "denied",
            remediation="fix it",  # type: ignore[arg-type]
        )


# -- resolver shapes, record/media fallback, catalog chains, parse denial ----------------


class ResolveOnlyResolver:
    """OASIS resolver exposing only resolve_uri/resolve_system."""

    def __init__(
        self,
        uri_mapping: dict[str, str] | None = None,
        system_mapping: dict[str, str] | None = None,
    ) -> None:
        self.uri_mapping = dict(uri_mapping or {})
        self.system_mapping = dict(system_mapping or {})

    def resolve_uri(self, uri: str) -> str | None:
        return self.uri_mapping.get(uri)

    def resolve_system(self, system: str) -> str | None:
        return self.system_mapping.get(system)


class LocateOnlyResolver:
    """OASIS resolver exposing locate_uri but no locate_system."""

    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self.mapping = dict(mapping or {})

    def locate_uri(self, uri: str) -> CatalogResolution | None:
        target = self.mapping.get(uri)
        if target is None:
            return None
        return CatalogResolution(target, ("https://example.test/catalogs/only.xml",))

    def resolve_uri(self, uri: str) -> str | None:
        return self.mapping.get(uri)

    def resolve_system(self, system: str) -> str | None:
        return None


def test_resolve_only_resolver_uri_and_system_fallbacks() -> None:
    alias_uri = "https://example.test/uri-alias.xsd"
    alias_system = "https://example.test/system-alias.xsd"
    policy = CountingPolicy({MAIN: XSD_DOC})
    oasis = ResolveOnlyResolver(uri_mapping={alias_uri: MAIN}, system_mapping={alias_system: MAIN})
    resolver = AssociationResolver(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    report = report_of(
        xml_model(alias_uri, 0, schematypens=XSD_NS),
        xml_model(alias_system, 1, schematypens=XSD_NS),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert [v.resolved_uri for v in resolved.validations] == [MAIN]
    assert len(resolved.validations[0].provenance.occurrences) == 2


def test_locate_only_resolver_miss_falls_back_to_base_resolution() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy, uri_resolver=LocateOnlyResolver())  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN, schematypens=XSD_NS))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations[0].resolved_uri == MAIN
    assert resolved.validations[0].provenance.catalogs == ()


def test_document_catalog_miss_falls_back_to_base_resolution() -> None:
    policy = CountingPolicy(
        {
            MAIN: XSD_DOC,
            "https://example.test/docs/cat.xml": oasis_catalog_xml({}),
        }
    )
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(
        CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True, base_uri=BASE),
        xml_model(MAIN, 1, schematypens=XSD_NS),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert len(resolved.catalogs) == 1
    assert resolved.validations[0].resolved_uri == MAIN
    assert resolved.validations[0].provenance.catalogs == ()


def test_document_catalog_next_catalog_chain_loads_through_policy() -> None:
    mapped = "https://example.test/docs/mapped.xsd"
    root_catalog = (
        b'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
        b'<nextCatalog catalog="cat2.xml"/></catalog>'
    )
    policy = CountingPolicy(
        {
            mapped: XSD_DOC,
            "https://example.test/docs/cat.xml": root_catalog,
            "https://example.test/docs/cat2.xml": oasis_catalog_xml(
                {"https://example.test/docs/rel.xsd": mapped}
            ),
        }
    )
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(
        CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True, base_uri=BASE),
        xml_model("rel.xsd", 1, schematypens=XSD_NS),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert resolved.validations[0].resolved_uri == mapped
    assert resolved.validations[0].provenance.catalogs == (
        "https://example.test/docs/cat.xml",
        "https://example.test/docs/cat2.xml",
    )


def test_parser_policy_denial_is_operational_for_undetermined_language() -> None:
    class ParseDenyingPolicy(CountingPolicy):
        def parse(self, data: ResourceData, context: NamespaceContext):  # type: ignore[no-untyped-def,override]
            raise ResourcePolicyError("parser refuses these bytes")

    policy = ParseDenyingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-root-evidence-unavailable"
    assert isinstance(caught.value.__cause__, ResourcePolicyError)
    assert caught.value.remediation is not None


def test_parser_policy_denial_degrades_for_explicit_language() -> None:
    class ParseDenyingPolicy(CountingPolicy):
        def parse(self, data: ResourceData, context: NamespaceContext):  # type: ignore[no-untyped-def,override]
            raise ResourcePolicyError("parser refuses these bytes")

    policy = ParseDenyingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN, schematypens=XSD_NS))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations[0].language == "xsd"
    assert resolved.validations[0].provenance.root_element is None


def test_on_demand_non_record_resource_has_no_record_evidence(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    remote_root = "https://a.example/extra.xsd"
    transport = FakeTransport({remote_root: response(remote_root, XSD_DOC)})
    remote = CountingRemote(
        allow_remote_hints=True,
        allow_local_remote=True,
        transport=transport,
        resolver=Resolver(),
    )
    precomposed = CatalogResourcePolicy(
        catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND
    )
    resolver = AssociationResolver(
        resource_policy=precomposed, catalog=catalog, resource_store=store
    )
    assert resolver.resource_policy is precomposed
    report = report_of(xml_model(remote_root, schematypens=XSD_NS), source=None)
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    validation = resolved.validations[0]
    assert validation.resolved_uri == remote_root
    assert validation.provenance.record_id is None
    assert validation.provenance.media_type is None
    assert transport.requests == [remote_root]


def test_record_media_rnc_confirms_language_without_root(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path, content=RNC_TEXT, media="application/x-rnc")
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.resolve("catalog:demo/resource/root@1")
    store.put(record, ResourceData(REMOTE_ROOT, RNC_TEXT), provenance=record.provenance)
    remote = CountingRemote(
        allowed_origins=["https://a.example"],
        allow_remote_hints=True,
        allow_local_remote=True,
        transport=FakeTransport({}),
        resolver=Resolver(),
    )
    resolver = AssociationResolver(resource_policy=remote, catalog=catalog, resource_store=store)
    report = report_of(xml_model(REMOTE_ROOT), source=None)
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    validation = resolved.validations[0]
    assert validation.language == "rnc"
    assert validation.provenance.media_type == "application/x-rnc"
    assert validation.provenance.record_id == str(record.id)


def test_stylesheet_plain_root_is_not_xslt() -> None:
    policy = CountingPolicy({XSLT_URL: b"<stylesheet/>"})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(StylesheetAssociation(href=XSLT_URL, ordinal=0, type="text/xsl"))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.stylesheets[0].supported is False
    assert resolved.stylesheets[0].enabled is False


def test_malformed_document_catalog_is_operational() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC, "https://example.test/docs/cat.xml": b"not a catalog"})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    catalog = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True, base_uri=BASE)
    report = report_of(catalog, xml_model(MAIN, 1, schematypens=XSD_NS))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert caught.value.code == "association-resource-denied"
    assert caught.value.association is catalog


def test_shared_media_sets_match_nvdl_constants() -> None:
    from pyxsd.media_types import RNC_MEDIA_TYPES, XML_MEDIA_TYPES
    from pyxsd.nvdl.constants import (
        RELAXNG_COMPACT_LEGACY_MEDIA_TYPE,
        RELAXNG_COMPACT_MEDIA_TYPE,
    )

    assert {"application/xml", "text/xml"} == XML_MEDIA_TYPES
    assert {RELAXNG_COMPACT_MEDIA_TYPE, RELAXNG_COMPACT_LEGACY_MEDIA_TYPE} == RNC_MEDIA_TYPES
    from pyxsd.nvdl import schemas

    assert schemas._XML_MEDIA_TYPES is XML_MEDIA_TYPES
    assert schemas._RNC_MEDIA_TYPES is RNC_MEDIA_TYPES


def test_memory_source_carries_no_base() -> None:
    policy = CountingPolicy({"main.xsd": XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model("main.xsd", schematypens=XSD_NS), source="memory")
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations[0].resolved_uri == "main.xsd"
    assert policy.reads == [("main.xsd", None, "schema-hint")]


def test_explicit_base_uri_resolves_relative_xml_model_and_stylesheet() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC, XSLT_URL: XSLT_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(
        xml_model("main.xsd", 0, schematypens=XSD_NS),
        StylesheetAssociation(href="styles/main.xsl", ordinal=1, type="text/xsl"),
        source="<memory>",
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False, base_uri=BASE)
    assert resolved.validations[0].resolved_uri == MAIN
    assert resolved.stylesheets[0].resolved_uri == XSLT_URL
    assert resolved.stylesheets[0].enabled is True
    assert policy.reads == [(MAIN, BASE, "schema-hint"), (XSLT_URL, BASE, "schema-hint")]


def test_memory_report_with_explicit_base_uri_works() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model("main.xsd", schematypens=XSD_NS), source="<memory>")
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False, base_uri=BASE)
    assert resolved.validations[0].resolved_uri == MAIN
    assert policy.reads == [(MAIN, BASE, "schema-hint")]


def test_explicit_baseless_base_uri_overrides_report_source() -> None:
    policy = CountingPolicy({"main.xsd": XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model("main.xsd", schematypens=XSD_NS))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False, base_uri="<memory>")
    assert resolved.validations[0].resolved_uri == "main.xsd"
    assert policy.reads == [("main.xsd", None, "schema-hint")]


def test_bad_base_uri_type_is_rejected() -> None:
    resolver = AssociationResolver(resource_policy=CountingPolicy({MAIN: XSD_DOC}))
    report = report_of(xml_model(MAIN, schematypens=XSD_NS))
    with pytest.raises(TypeError, match="base_uri"):
        resolver.resolve_enabled(report, allow_document_catalogs=False, base_uri=42)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="base_uri"):
        resolver.resolve_unresolved(report, base_uri=42)  # type: ignore[arg-type]


def test_unresolved_with_explicit_base_uri_resolves_hrefs_without_io() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC, XSLT_URL: XSLT_DOC})
    oasis = CountingResolver({MAIN: OTHER_XSD})
    resolver = AssociationResolver(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    report = report_of(
        xml_model("main.xsd", 0, schematypens=XSD_NS),
        StylesheetAssociation(href="styles/main.xsl", ordinal=1, type="text/xsl"),
        StylesheetAssociation(href="#style", ordinal=2, type="text/xsl"),
        source="<memory>",
    )
    resolved = resolver.resolve_unresolved(report, base_uri=BASE)
    assert resolved.validations == ()
    assert [s.resolved_uri for s in resolved.stylesheets] == [XSLT_URL, f"{BASE}#style"]
    assert policy.reads == policy.authorizations == policy.parses == []
    assert oasis.calls == []


def test_unresolved_without_base_keeps_authored_href() -> None:
    resolver = AssociationResolver(resource_policy=CountingPolicy())
    report = report_of(
        StylesheetAssociation(href="styles/main.xsl", ordinal=0, type="text/xsl"), source=None
    )
    resolved = resolver.resolve_unresolved(report)
    assert resolved.validations == ()
    assert resolved.stylesheets[0].resolved_uri == "styles/main.xsl"


def test_policy_revoked_mid_call_redenies_second_occurrence(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.resolve("catalog:demo/resource/root@1")
    store.put(record, ResourceData(REMOTE_ROOT, XSD_DOC), provenance=record.provenance)
    transport = FakeTransport({})
    remote = CountingRemote(
        allowed_origins=["https://a.example"],
        allow_remote_hints=True,
        allow_local_remote=True,
        transport=transport,
        resolver=Resolver(),
    )

    class RevokeAfterFirstCatalogRead(CatalogResourcePolicy):
        def read(self, source, *, base, purpose):  # type: ignore[no-untyped-def,override]
            data = super().read(source, base=base, purpose=purpose)
            remote.revoked = True
            return data

    precomposed = RevokeAfterFirstCatalogRead(catalog, remote, store=store)
    resolver = AssociationResolver(
        resource_policy=precomposed, catalog=catalog, resource_store=store
    )
    second = xml_model(REMOTE_ROOT, 1, schematypens=XSD_NS)
    report = report_of(xml_model(REMOTE_ROOT, 0, schematypens=XSD_NS), second, source=None)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    error = caught.value
    assert error.code == "association-resource-denied"
    assert error.association is second
    assert error.partial is not None
    assert [v.id for v in error.partial.validations] == ["association-0001"]
    assert transport.requests == []


def test_next_catalog_reauthorizes_on_second_occurrence() -> None:
    mapped = "https://example.test/docs/mapped.xsd"
    root_catalog = (
        b'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
        b'<nextCatalog catalog="cat2.xml"/></catalog>'
    )

    class RevokeAfterMappedRead(CountingPolicy):
        def read(self, source, *, base, purpose):  # type: ignore[no-untyped-def,override]
            data = super().read(source, base=base, purpose=purpose)
            if source == mapped:
                # Revoke only the next-catalog document, isolating the
                # loader path from the mapped-resource read.
                self.deny = frozenset({"https://example.test/docs/cat2.xml"})
            return data

    policy = RevokeAfterMappedRead(
        {
            mapped: XSD_DOC,
            "https://example.test/docs/cat.xml": root_catalog,
            "https://example.test/docs/cat2.xml": oasis_catalog_xml(
                {"https://example.test/docs/rel.xsd": mapped}
            ),
        }
    )
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    second = xml_model("rel.xsd", 2, schematypens=XSD_NS)
    report = report_of(
        CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True, base_uri=BASE),
        xml_model("rel.xsd", 1, schematypens=XSD_NS),
        second,
    )
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert caught.value.code == "association-resource-denied"
    assert caught.value.association is second
    assert caught.value.partial is not None
    assert len(caught.value.partial.validations) == 1


def test_discovery_supported_agrees_with_unresolved_resolution() -> None:
    resolver = AssociationResolver(resource_policy=CountingPolicy())
    for media in (
        "TEXT/XSL",
        "Application/XSLT+XML; charset=utf-8",
        "APPLICATION/XML; charset=utf-8",
        "Text/Xml",
        "text/css",
        "",
        "application/xslt",
    ):
        association = StylesheetAssociation(href=XSLT_URL, ordinal=0, type=media)
        resolved = resolver.resolve_unresolved(report_of(association))
        assert resolved.stylesheets[0].supported is association.supported


def test_no_policy_rnc_local_file(tmp_path: Path) -> None:
    rules = tmp_path / "rules.rnc"
    rules.write_bytes(RNC_TEXT)
    resolver = AssociationResolver()
    report = AssociationReport(
        source=str(tmp_path / "instance.xml"),
        associations=(xml_model("rules.rnc", type="application/x-rnc"),),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations[0].language == "rnc"
    assert resolved.validations[0].resolved_uri == str(rules.resolve())


def test_validation_fragment_restored_after_uri_portion_read() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model("main.xsd#types", schematypens=XSD_NS))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations[0].resolved_uri == f"{MAIN}#types"
    assert policy.reads == [(MAIN, BASE, "schema-hint")]


def test_real_catalog_caller_wins_over_document_catalog_exactly_once(tmp_path: Path) -> None:
    caller_url = "https://a.example/caller.xsd"
    document_url = "https://a.example/document.xsd"
    catalog_url = "https://a.example/cat.xml"
    alias = "https://example.test/alias.xsd"

    def entry(name: str, url: str, content: bytes) -> str:
        return (
            f'[resources.{name}]\nrevision = "1"\nurl = {url!r}\n'
            f'sha256 = "{sha256(content).hexdigest()}"\nmedia_type = "application/xml"\n'
        )

    # The caller catalog also maps its own target onward: a second
    # application of the caller resolver would land on document_url.
    caller_bytes = oasis_catalog_xml({alias: caller_url, caller_url: document_url})
    document_bytes = oasis_catalog_xml({alias: document_url})
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "associations/test_resolution/2"\nnamespace = "demo"\nmanifest_revision = "1"\n'
        + entry("caller", caller_url, XSD_DOC)
        + entry("document", document_url, XSD_DOC)
        + entry("cat", catalog_url, document_bytes),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    for name, url, content in (
        ("caller", caller_url, XSD_DOC),
        ("document", document_url, XSD_DOC),
        ("cat", catalog_url, document_bytes),
    ):
        record = catalog.resolve(f"catalog:demo/resource/{name}@1")
        store.put(record, ResourceData(url, content), provenance=record.provenance)

    class CountingRealResolver:
        """Delegates to a real XmlCatalogResolver while logging every call."""

        def __init__(self, inner: XmlCatalogResolver) -> None:
            self.inner = inner
            self.calls: list[tuple[str, str]] = []

        def locate_uri(self, uri: str) -> CatalogResolution | None:
            self.calls.append(("locate_uri", uri))
            return self.inner.locate_uri(uri)

        def locate_system(self, system: str) -> CatalogResolution | None:
            self.calls.append(("locate_system", system))
            return self.inner.locate_system(system)

        def resolve_uri(self, uri: str) -> str | None:
            self.calls.append(("resolve_uri", uri))
            return self.inner.resolve_uri(uri)

        def resolve_system(self, system: str) -> str | None:
            self.calls.append(("resolve_system", system))
            return self.inner.resolve_system(system)

    inner = XmlCatalogResolver(
        XmlCatalog.parse(caller_bytes, uri="https://example.test/caller.xml")
    )
    wrapper = CountingRealResolver(inner)
    transport = FakeTransport({})
    remote = CountingRemote(
        allowed_origins=["https://a.example"],
        allow_remote_hints=True,
        allow_local_remote=True,
        transport=transport,
        resolver=Resolver(),
    )
    resolver = AssociationResolver(
        resource_policy=remote,
        catalog=catalog,
        resource_store=store,
        uri_resolver=wrapper,  # type: ignore[arg-type]
    )
    report = AssociationReport(
        source=None,
        associations=(
            CatalogAssociation(
                catalog=catalog_url,
                ordinal=0,
                ordering_valid=True,
                base_uri="https://a.example/instance.xml",
            ),
            xml_model(alias, 1, schematypens=XSD_NS),
        ),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=True)
    validation = resolved.validations[0]
    assert validation.resolved_uri == caller_url
    assert validation.provenance.record_id == "catalog:demo/resource/caller@1"
    assert validation.provenance.catalogs == ("https://example.test/caller.xml",)
    assert resolved.provenance.mapped_catalogs == ("https://example.test/caller.xml",)
    assert resolved.provenance.document_catalogs == (catalog_url,)
    assert wrapper.calls == [("locate_uri", alias)]
    assert transport.requests == []


def test_precomposed_policy_with_location_resolver_is_rejected(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    remote = CountingRemote(transport=FakeTransport({}), resolver=Resolver())
    oasis = XmlCatalogResolver(
        XmlCatalog.parse(oasis_catalog_xml({}), uri="https://example.test/caller.xml")
    )
    precomposed = CatalogResourcePolicy(catalog, remote, store=store, location_resolver=oasis)
    with pytest.raises(CatalogDefinitionError, match="location_resolver"):
        AssociationResolver(resource_policy=precomposed, catalog=catalog, resource_store=store)
    with pytest.raises(CatalogDefinitionError, match="location_resolver"):
        AssociationResolver(resource_policy=precomposed)


# -- section review 2 fix wave -----------------------------------------------------------


DOCTYPE_XSD_DOC = b'<?xml version="1.0"?><!DOCTYPE schema [<!ENTITY greeting "hi">]>' + XSD_DOC


def test_explicit_xsi_hint_tolerates_doctype_root_parse_failure() -> None:
    association = XsdAssociation(
        href=MAIN, namespace="urn:example", source="schemaLocation", ordinal=0
    )
    resolved, _ = _resolve_one(association, {MAIN: DOCTYPE_XSD_DOC})  # type: ignore[assignment]
    validation = resolved.validations[0]  # type: ignore[attr-defined]
    assert validation.language == "xsd"
    assert validation.namespace == "urn:example"
    assert validation.provenance.root_element is None
    assert validation.provenance.content_sha256 == sha256(DOCTYPE_XSD_DOC).hexdigest()


def test_explicit_schematypens_tolerates_doctype_root_parse_failure() -> None:
    resolved, _ = _resolve_one(  # type: ignore[assignment]
        xml_model(MAIN, schematypens=XSD_NS), {MAIN: DOCTYPE_XSD_DOC}
    )
    validation = resolved.validations[0]  # type: ignore[attr-defined]
    assert validation.language == "xsd"
    assert validation.namespace is None
    assert validation.provenance.root_element is None


def test_undetermined_bare_xml_doctype_raises_root_evidence_unavailable() -> None:
    association = xml_model(MAIN)
    with pytest.raises(AssociationResolutionError) as caught:
        _resolve_one(association, {MAIN: DOCTYPE_XSD_DOC})
    error = caught.value
    assert error.code == "association-root-evidence-unavailable"
    assert error.association is association
    assert error.report is not None
    assert error.partial is not None
    assert error.remediation is not None
    assert MAIN in error.remediation.summary


@pytest.mark.parametrize(
    "association",
    [
        XmlModelAssociation(
            href="catalog:demo/resource/root@1", ordinal=0, schematypens=XSD_NS, selected=True
        ),
        StylesheetAssociation(href="catalog:demo/transform/root@1", ordinal=0, type="text/xsl"),
    ],
)
def test_catalog_scheme_href_rejected_before_any_read(association) -> None:  # type: ignore[no-untyped-def]
    policy = CountingPolicy()
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(association)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-href-unsupported-scheme"
    assert caught.value.association is association
    assert caught.value.remediation is not None
    assert "catalog" in caught.value.remediation.summary
    assert policy.reads == []


def _real_catalog_resolver(tmp_path: Path, *, cache_record: bool = True):  # type: ignore[no-untyped-def]
    catalog = load_catalog(tmp_path)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    if cache_record:
        record = catalog.resolve("catalog:demo/resource/root@1")
        store.put(record, ResourceData(REMOTE_ROOT, XSD_DOC), provenance=record.provenance)
    transport = FakeTransport({})
    remote = CountingRemote(
        allowed_origins=["https://a.example"],
        allow_remote_hints=True,
        allow_local_remote=True,
        transport=transport,
        resolver=Resolver(),
    )
    resolver = AssociationResolver(resource_policy=remote, catalog=catalog, resource_store=store)
    return resolver, transport


def test_unfetched_manifest_record_is_operational_unavailable(tmp_path: Path) -> None:
    resolver, transport = _real_catalog_resolver(tmp_path, cache_record=False)
    location = IssueLocation("instance.xml", (), span=SourceTextSpan(0, 5, 1, 1, 1, 6))
    association = xml_model(REMOTE_ROOT, schematypens=XSD_NS, source_location=location)
    report = report_of(association, source=None)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)  # type: ignore[attr-defined]
    error = caught.value
    assert error.code == "association-resource-unavailable"
    assert isinstance(error.__cause__, ResourceUnavailable)
    assert error.report is report
    assert error.partial is not None and error.partial.validations == ()
    assert error.association is association
    assert error.location is location
    assert error.remediation is not None
    assert transport.requests == []


def test_nonmanifest_remote_href_offline_is_operational_unavailable(tmp_path: Path) -> None:
    resolver, transport = _real_catalog_resolver(tmp_path)
    association = xml_model("https://a.example/undeclared.xsd", schematypens=XSD_NS)
    report = report_of(association, source=None)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)  # type: ignore[attr-defined]
    error = caught.value
    assert error.code == "association-resource-unavailable"
    assert isinstance(error.__cause__, ResourceUnavailable)
    assert error.association is association
    assert error.remediation is not None
    assert transport.requests == []


DELEGATE_CATALOG_XML = (
    b'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
    b'<delegateURI uriStartString="https://example.test/docs/rel" '
    b'catalog="https://example.test/docs/other-cat.xml"/></catalog>'
)


def test_delegate_uri_in_document_catalog_is_operational() -> None:
    policy = CountingPolicy(
        {MAIN: XSD_DOC, "https://example.test/docs/cat.xml": DELEGATE_CATALOG_XML}
    )
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    association = xml_model("https://example.test/docs/rel.xsd", schematypens=XSD_NS)
    report = report_of(
        CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True, base_uri=BASE),
        association,
    )
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=True)
    error = caught.value
    assert error.code == "association-resource-denied"
    cause = error.__cause__
    assert type(cause) is ResourcePolicyError
    assert str(cause) == "fake policy has no resource https://example.test/docs/other-cat.xml"
    assert error.association is association
    assert error.report is report
    assert error.partial is not None
    assert error.partial.report is report
    assert error.partial.validations == ()
    assert error.remediation is not None
    assert association.href in error.remediation.summary
    assert policy.reads == [
        ("https://example.test/docs/cat.xml", BASE, "schema-hint"),
        ("https://example.test/docs/other-cat.xml", BASE, "schema-hint"),
    ]


def test_delegate_uri_in_caller_catalog_is_operational() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC})
    oasis = XmlCatalogResolver(
        XmlCatalog.parse(DELEGATE_CATALOG_XML, uri="https://example.test/caller.xml")
    )
    resolver = AssociationResolver(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    association = xml_model("https://example.test/docs/rel.xsd", schematypens=XSD_NS)
    report = report_of(association)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    error = caught.value
    assert error.code == "association-resource-unavailable"
    cause = error.__cause__
    assert type(cause) is CatalogDefinitionError
    assert str(cause) == (
        "delegateURI https://example.test/docs/other-cat.xml "
        "is not available from the configured documents"
    )
    assert error.association is association
    assert policy.reads == []


def test_document_catalogs_with_local_document_base(tmp_path: Path) -> None:
    schema = tmp_path / "mapped.xsd"
    schema.write_bytes(XSD_DOC)
    (tmp_path / "cat.xml").write_bytes(oasis_catalog_xml({"main.xsd": "mapped.xsd"}))
    report = AssociationReport(
        source=str(tmp_path / "instance.xml"),
        associations=(
            CatalogAssociation(
                catalog="cat.xml",
                ordinal=0,
                ordering_valid=True,
                base_uri=str(tmp_path / "instance.xml"),
            ),
            xml_model("main.xsd", 1, schematypens=XSD_NS),
        ),
    )
    resolver = AssociationResolver()
    resolved = resolver.resolve_enabled(
        report,
        allow_document_catalogs=True,
        base_uri=str(tmp_path / "instance.xml"),
    )
    assert resolved.validations[0].resolved_uri == str(schema)
    assert resolved.validations[0].provenance.content_sha256 == sha256(XSD_DOC).hexdigest()
    assert [c.resolved_uri for c in resolved.catalogs] == [str(tmp_path / "cat.xml")]
    assert resolved.validations[0].provenance.catalogs == ((tmp_path / "cat.xml").as_uri(),)


def test_collapsed_occurrences_union_catalog_provenance() -> None:
    alias_caller = "https://example.test/alias.xsd"
    alias_document = "https://example.test/docs/alias.xsd"
    policy = CountingPolicy(
        {
            MAIN: XSD_DOC,
            "https://example.test/docs/cat.xml": oasis_catalog_xml({alias_document: MAIN}),
        }
    )
    oasis = CountingResolver({alias_caller: MAIN})
    resolver = AssociationResolver(resource_policy=policy, uri_resolver=oasis)  # type: ignore[arg-type]
    report = report_of(
        CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True, base_uri=BASE),
        xml_model(alias_caller, 1, schematypens=XSD_NS),
        xml_model(alias_document, 2, schematypens=XSD_NS),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert len(resolved.validations) == 1
    validation = resolved.validations[0]
    assert validation.href == alias_caller
    assert len(validation.provenance.occurrences) == 2
    assert validation.provenance.catalogs == (
        "https://example.test/catalogs/caller.xml",
        "https://example.test/docs/cat.xml",
    )


def test_default_remote_policy_denies_remote_hint_without_transport() -> None:
    transport = FakeTransport({REMOTE_ROOT: response(REMOTE_ROOT, XSD_DOC)})
    policy = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    resolver = AssociationResolver(resource_policy=policy)
    report = report_of(xml_model(REMOTE_ROOT, schematypens=XSD_NS), source=None)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-resource-denied"
    assert "allow_remote_hints" in str(caught.value.__cause__)
    assert transport.requests == []


def test_xsd_hint_prefers_root_base_uri_over_document_base() -> None:
    based = "https://example.test/other/main.xsd"
    policy = CountingPolicy({based: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    association = XsdAssociation(
        href="main.xsd",
        namespace="urn:example",
        source="schemaLocation",
        ordinal=0,
        base_uri="https://example.test/other/",
    )
    report = report_of(association)
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert resolved.validations[0].resolved_uri == based
    assert policy.reads == [(based, "https://example.test/other/", "schema-hint")]


def test_every_public_association_code_is_enumerated() -> None:
    import re

    package = Path(__file__).parents[2] / "src" / "pyxsd" / "associations"
    found: set[str] = set()
    for module in package.glob("*.py"):
        found.update(re.findall(r'"(association-[a-z0-9-]+)"', module.read_text()))
    expected = {
        # issue codes
        "association-alternate-invalid",
        "association-alternate-title",
        "association-catalog-order",
        "association-catalog-required",
        "association-href-required",
        "association-out-of-prolog",
        "association-provenance-required",
        "association-pseudo-attributes-invalid",
        "association-stylesheet-unknown-attribute",
        "association-xsd-conflicting-hints",
        "association-xsd-empty-location",
        "association-xsd-odd-pairs",
        # operational error codes
        "association-href-unsupported-scheme",
        "association-language-ambiguous",
        "association-language-unsupported",
        "association-resource-denied",
        "association-resource-unavailable",
        "association-root-evidence-unavailable",
    }
    assert found == expected


def test_importing_nvdl_does_not_import_associations() -> None:
    src = Path(__file__).parents[2] / "src"
    env = {**os.environ, "PYTHONPATH": str(src)}
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import pyxsd.nvdl; "
            "assert 'pyxsd.associations' not in sys.modules, sorted(sys.modules)",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_file_uri_document_base_bridges_to_local_path(tmp_path: Path) -> None:
    schema = tmp_path / "main.xsd"
    schema.write_bytes(XSD_DOC)
    report = report_of(xml_model("main.xsd", schematypens=XSD_NS), source="<memory>")
    resolver = AssociationResolver()
    resolved = resolver.resolve_enabled(
        report,
        allow_document_catalogs=False,
        base_uri=(tmp_path / "instance.xml").as_uri(),
    )
    assert resolved.validations[0].resolved_uri == str(schema)


def test_relative_document_catalog_without_base_is_operational() -> None:
    policy = CountingPolicy({MAIN: XSD_DOC, "cat.xml": oasis_catalog_xml({MAIN: MAIN})})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    catalog = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True)
    report = report_of(catalog, xml_model(MAIN, 1, schematypens=XSD_NS), source=None)
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=True)
    assert caught.value.code == "association-resource-unavailable"
    assert isinstance(caught.value.__cause__, CatalogDefinitionError)
    assert caught.value.association is catalog


def test_parse_returning_no_root_is_ambiguous_for_bare_xml() -> None:
    class NoneParsePolicy(CountingPolicy):
        def parse(self, data: ResourceData, context: NamespaceContext):  # type: ignore[no-untyped-def,override]
            return None

    policy = NoneParsePolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(xml_model(MAIN))
    with pytest.raises(AssociationResolutionError) as caught:
        resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert caught.value.code == "association-language-ambiguous"


def test_schema_language_namespace_literals_match_source_constants() -> None:
    from pyxsd.associations.xml_model import SCHEMA_LANGUAGE_NAMESPACES
    from pyxsd.namespaces import XSD_NS
    from pyxsd.nvdl.constants import NVDL_NS
    from pyxsd.relaxng.syntax import RELAX_NG_NAMESPACE
    from pyxsd.schematron.ir import SCHEMATRON_NS

    assert SCHEMA_LANGUAGE_NAMESPACES == {
        XSD_NS: "xsd",
        RELAX_NG_NAMESPACE: "rng",
        SCHEMATRON_NS: "schematron",
        "http://www.ascc.net/xml/schematron": "schematron",
        NVDL_NS: "nvdl",
    }


def test_importing_associations_does_not_load_engine_packages() -> None:
    src = Path(__file__).parents[2] / "src"
    env = {**os.environ, "PYTHONPATH": str(src)}
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import pyxsd.associations; "
            "assert 'pyxsd.xslt.processor' not in sys.modules, sorted(sys.modules); "
            "assert 'pyxsd.nvdl' not in sys.modules, sorted(sys.modules)",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_unsupported_stylesheet_with_catalog_href_stays_disabled() -> None:
    policy = CountingPolicy()
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    association = StylesheetAssociation(
        href="catalog:demo/transform/root@1", ordinal=0, type="text/css"
    )
    report = report_of(association)
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    candidate = resolved.stylesheets[0]
    assert candidate.enabled is False
    assert candidate.supported is False
    assert candidate.unsupported_reason == "unsupported stylesheet media type: 'text/css'"
    assert candidate.resolved_uri == "catalog:demo/transform/root@1"
    assert policy.reads == []
