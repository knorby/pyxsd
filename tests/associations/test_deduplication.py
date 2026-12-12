"""Exact deduplication of resolved associations and stable action IDs."""

from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO

from pyxsd.associations.model import (
    AssociationReport,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.associations.resolution import AssociationResolver
from pyxsd.catalog.oasis import CatalogResolution
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xml_policy import XmlParserPolicy

XSD_NS = "http://www.w3.org/2001/XMLSchema"
XSLT_NS = "http://www.w3.org/1999/XSL/Transform"
BASE = "https://example.test/docs/instance.xml"
MAIN = "https://example.test/docs/main.xsd"
ALIAS = "https://example.test/alias.xsd"
SECOND = "https://example.test/docs/second.xsd"

XSD_DOC = (
    f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:example">'
    '<xs:element name="root" type="xs:string"/></xs:schema>'
).encode()
XSLT_DOC = f'<xsl:stylesheet version="1.0" xmlns:xsl="{XSLT_NS}"/>'.encode()
RNC_TEXT = b"namespace ex = 'urn:example'\nstart = empty\n"


class MappingPolicy:
    """Dict-backed policy; unknown sources deny so missing mappings fail loudly."""

    def __init__(self, resources: dict[str, bytes]) -> None:
        self.resources = dict(resources)
        self.reads: list[tuple[str, str | None, str]] = []
        self.scopes: list[bool] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        try:
            return ResourceData(source, self.resources[source])
        except KeyError:
            raise ResourcePolicyError(f"no resource {source}") from None

    def parse(self, data: ResourceData, context: NamespaceContext):  # type: ignore[no-untyped-def]
        return parse_with_namespaces(
            BytesIO(data.content), context, policy=XmlParserPolicy.strict()
        )

    @contextmanager
    def _pyxsd_compilation_scope(self, *, root_read: bool):  # type: ignore[no-untyped-def]
        self.scopes.append(root_read)
        yield


class AliasResolver:
    """OASIS-style alias resolver returning locate provenance."""

    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = dict(mapping)
        self.calls: list[str] = []

    def locate_uri(self, uri: str) -> CatalogResolution | None:
        self.calls.append(uri)
        target = self.mapping.get(uri)
        if target is None:
            return None
        return CatalogResolution(target, ("https://example.test/catalogs/caller.xml",))

    def locate_system(self, system: str) -> CatalogResolution | None:
        return None

    def resolve_uri(self, uri: str) -> str | None:
        return self.mapping.get(uri)

    def resolve_system(self, system: str) -> str | None:
        return None


def xml_model(href: str, ordinal: int = 0, **kwargs) -> XmlModelAssociation:  # type: ignore[no-untyped-def]
    kwargs.setdefault("selected", True)
    kwargs.setdefault("schematypens", XSD_NS)
    return XmlModelAssociation(href=href, ordinal=ordinal, **kwargs)


def resolver_for(
    resources: dict[str, bytes], mapping: dict[str, str] | None = None
) -> AssociationResolver:
    policy = MappingPolicy(resources)
    return AssociationResolver(
        resource_policy=policy,  # type: ignore[arg-type]
        uri_resolver=AliasResolver(mapping or {}) if mapping is not None else None,  # type: ignore[arg-type]
    )


def report_of(*associations) -> AssociationReport:  # type: ignore[no-untyped-def]
    return AssociationReport(source=BASE, associations=tuple(associations))


def test_exact_duplicates_collapse_but_phase_and_namespace_do_not() -> None:
    """The brief scenario: cross-syntax collapse, then phase/namespace splits."""
    resolver = resolver_for({MAIN: XSD_DOC}, {ALIAS: MAIN})
    report = report_of(
        xml_model(ALIAS, 0),
        XsdAssociation(href=MAIN, namespace="urn:example", source="schemaLocation", ordinal=0),
        xml_model(MAIN, 1, phase="#ALL"),
        XsdAssociation(href=MAIN, namespace="urn:other", source="schemaLocation", ordinal=1),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert [v.id for v in resolved.validations] == [
        "association-0001",
        "association-0002",
        "association-0003",
    ]
    assert [len(v.provenance.occurrences) for v in resolved.validations] == [2, 1, 1]
    assert [type(o).__name__ for o in resolved.validations[0].provenance.occurrences] == [
        "XmlModelAssociation",
        "XsdAssociation",
    ]
    assert resolved.validations[1].phase == "#ALL"
    assert resolved.validations[2].namespace == "urn:other"


def test_same_uri_through_oasis_aliases_collapses() -> None:
    other_alias = "https://example.test/other-alias.xsd"
    resolver = resolver_for({MAIN: XSD_DOC}, {ALIAS: MAIN, other_alias: MAIN})
    report = report_of(xml_model(ALIAS, 0), xml_model(other_alias, 1))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert len(resolved.validations) == 1
    assert resolved.validations[0].resolved_uri == MAIN
    assert len(resolved.validations[0].provenance.occurrences) == 2
    assert resolved.validations[0].provenance.catalogs == (
        "https://example.test/catalogs/caller.xml",
    )


def test_no_namespace_hint_keeps_none_namespace_distinct_from_xml_model() -> None:
    # M2 ruling: a no-namespace hint's namespace stays None (the schema's
    # targetNamespace is evidence only), so it does not collapse with an
    # xml-model occurrence whose namespace is that target namespace.
    resolver = resolver_for({MAIN: XSD_DOC})
    report = report_of(
        xml_model(MAIN, 0),
        XsdAssociation(href=MAIN, namespace=None, source="noNamespaceSchemaLocation", ordinal=0),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert len(resolved.validations) == 2
    assert [len(v.provenance.occurrences) for v in resolved.validations] == [1, 1]
    assert [v.namespace for v in resolved.validations] == ["urn:example", None]


def test_identical_bytes_at_different_canonical_uris_stay_distinct() -> None:
    resolver = resolver_for({MAIN: XSD_DOC, SECOND: XSD_DOC})
    report = report_of(xml_model(MAIN, 0), xml_model(SECOND, 1))
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert [v.resolved_uri for v in resolved.validations] == [MAIN, SECOND]
    assert (
        resolved.validations[0].provenance.content_sha256
        == resolved.validations[1].provenance.content_sha256
    )


def test_different_language_same_resource_stays_distinct() -> None:
    shared = "https://example.test/docs/shared"
    resolver = resolver_for({shared: RNC_TEXT})
    report = report_of(
        xml_model(shared, 0, schematypens=None, type="application/x-rnc"),
        XsdAssociation(href=shared, namespace=None, source="noNamespaceSchemaLocation", ordinal=0),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert [v.language for v in resolved.validations] == ["rnc", "xsd"]
    assert {v.resolved_uri for v in resolved.validations} == {shared}


def test_different_options_stay_distinct_but_title_does_not() -> None:
    resolver = resolver_for({MAIN: XSD_DOC})
    report = report_of(
        xml_model(MAIN, 0, extensions={"vendor": "a"}),
        xml_model(MAIN, 1, extensions={"vendor": "b"}),
        xml_model(MAIN, 2, title="First title"),
        xml_model(MAIN, 3, title="Second title"),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert [v.id for v in resolved.validations] == [
        "association-0001",
        "association-0002",
        "association-0003",
    ]
    assert [len(v.provenance.occurrences) for v in resolved.validations] == [1, 1, 2]
    assert dict(resolved.validations[0].options) == {"vendor": "a"}
    assert dict(resolved.validations[1].options) == {"vendor": "b"}


def test_ids_are_assigned_in_selected_order_across_kinds() -> None:
    stylesheet_url = "https://example.test/docs/main.xsl"
    resolver = resolver_for({MAIN: XSD_DOC, stylesheet_url: XSLT_DOC})
    report = report_of(
        StylesheetAssociation(href=stylesheet_url, ordinal=0, type="text/xsl"),
        xml_model(MAIN, 1),
        xml_model(MAIN, 2, phase="#ALL"),
    )
    resolved = resolver.resolve_enabled(report, allow_document_catalogs=False)
    assert [s.id for s in resolved.stylesheets] == ["association-0001"]
    assert [v.id for v in resolved.validations] == ["association-0002", "association-0003"]


def test_unresolved_path_has_no_validations_to_deduplicate() -> None:
    policy = MappingPolicy({MAIN: XSD_DOC})
    resolver = AssociationResolver(resource_policy=policy)  # type: ignore[arg-type]
    report = report_of(
        xml_model(MAIN, 0),
        XsdAssociation(href=MAIN, namespace="urn:example", source="schemaLocation", ordinal=0),
    )
    resolved = resolver.resolve_unresolved(report)
    assert resolved.validations == ()
    assert policy.reads == []
