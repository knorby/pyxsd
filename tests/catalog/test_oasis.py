from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from tests.catalog.test_policy import REF, XSD, Transport, entry, load_catalog
from tests.test_remote_policy import OTHER, ROOT, Resolver, response

from pyxsd.catalog import (
    CatalogDefinitionError,
    CatalogResolution,
    CatalogResourcePolicy,
    FetchMode,
    ResourceCache,
    UnsupportedCatalogEntry,
    VerifiedResourceStore,
    XmlCatalog,
    XmlCatalogLimits,
    XmlCatalogResolver,
)
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xml_policy import XmlLimits

FIXTURES = Path(__file__).parent / "fixtures" / "oasis"
ROOT_URI = "https://example.invalid/catalog/root.xml"
NEXT_URI = "https://example.invalid/catalog/next.xml"
ROOT_BASE = "https://example.invalid/catalog/root/"
NEXT_BASE = "https://example.invalid/catalog/next/"
NS = "urn:oasis:names:tc:entity:xmlns:xml:catalog"
ROOT_DOCUMENT = (FIXTURES / "root.xml").read_bytes()
NEXT_DOCUMENT = (FIXTURES / "next.xml").read_bytes()

A = "https://example.invalid/a.xml"
B = "https://example.invalid/b.xml"
C = "https://example.invalid/c.xml"
SECOND = "https://example.invalid/second.xml"
MISSING = "https://example.invalid/missing.xml"


def document(body: str, *, base: str = "") -> bytes:
    attribute = f' xml:base="{base}"' if base else ""
    return f'<catalog xmlns="{NS}"{attribute}>{body}</catalog>'.encode()


def resolver(**documents):
    return XmlCatalogResolver(
        ROOT_URI, documents={ROOT_URI: ROOT_DOCUMENT, NEXT_URI: NEXT_DOCUMENT, **documents}
    )


@pytest.fixture
def store(tmp_path):
    return VerifiedResourceStore(ResourceCache(tmp_path / "cache"))


@pytest.fixture
def catalog(tmp_path):
    return load_catalog(tmp_path, entry("root", url=ROOT))


def mapping_resolver():
    return XmlCatalogResolver(
        "https://example.invalid/catalog.xml",
        documents={
            "https://example.invalid/catalog.xml": document(f'<uri name="{ROOT}" uri="{OTHER}"/>')
        },
    )


def test_exact_uri_entry_returns_normalized_absolute_uri():
    assert resolver().resolve_uri("https://example.invalid/schema/exact.xsd") == (
        ROOT_BASE + "schemas/exact.xsd"
    )


def test_exact_system_entry_returns_normalized_absolute_uri():
    assert resolver().resolve_system("https://example.invalid/system/exact.dtd") == (
        ROOT_BASE + "dtds/exact.dtd"
    )


def test_uri_and_system_entry_tables_are_separate():
    assert resolver().resolve_uri("https://example.invalid/system/exact.dtd") is None
    assert resolver().resolve_system("https://example.invalid/schema/exact.xsd") is None


def test_rewrite_uri_uses_longest_start_string():
    assert resolver().resolve_uri("https://example.invalid/schema/deep/a.xsd") == (
        ROOT_BASE + "deep/a.xsd"
    )


def test_rewrite_system_uses_longest_start_string():
    assert resolver().resolve_system("https://example.invalid/system/deep/a.dtd") == (
        ROOT_BASE + "deep-system/a.dtd"
    )


def test_uri_suffix_uses_longest_suffix():
    assert resolver().resolve_uri("https://example.invalid/any/only.xsd") == (
        ROOT_BASE + "suffix/longer.xsd"
    )


def test_system_suffix_uses_longest_suffix():
    assert resolver().resolve_system("https://example.invalid/any/only.dtd") == (
        ROOT_BASE + "suffix/longer.dtd"
    )


def test_duplicate_exact_entries_use_document_order():
    assert resolver().resolve_uri("https://example.invalid/tie/dup.xsd") == (
        ROOT_BASE + "tie/first.xsd"
    )


def test_equal_length_rewrite_entries_use_document_order():
    assert resolver().resolve_uri("https://example.invalid/tie/other.xsd") == (
        ROOT_BASE + "tie/first/other.xsd"
    )


def test_equal_length_suffix_entries_use_document_order():
    assert resolver().resolve_uri("https://example.invalid/any/tie.xsd") == (
        ROOT_BASE + "suffix/tie-first.xsd"
    )


def test_group_xml_base_inherits_through_nesting():
    assert resolver().resolve_uri("https://example.invalid/group/exact.xsd") == (
        ROOT_BASE + "nested/relative.xsd"
    )
    assert resolver().resolve_system("https://example.invalid/group/system.dtd") == (
        ROOT_BASE + "nested/deeper/system.dtd"
    )


def test_relative_uri_result_resolves_against_xml_base():
    root = XmlCatalog.parse(
        document(
            '<uri name="https://example.invalid/schema/x.xsd" uri="a/../b/%7E.xsd"/>',
            base="base/",
        ),
        uri="https://example.invalid/cat/document.xml",
    )
    assert XmlCatalogResolver(root).resolve_uri("https://example.invalid/schema/x.xsd") == (
        "https://example.invalid/cat/base/b/%7E.xsd"
    )


def test_non_hierarchical_document_uri_rejects_a_relative_replacement():
    with pytest.raises(CatalogDefinitionError) as caught:
        XmlCatalog.parse(document('<uri name="x" uri="mapped.xml"/>'), uri="urn:example:catalog")
    message = str(caught.value)
    assert "urn:example:catalog" in message
    assert "'mapped.xml'" in message


def test_non_hierarchical_document_uri_rejects_a_relative_xml_base():
    with pytest.raises(CatalogDefinitionError) as caught:
        XmlCatalog.parse(document("", base="base/"), uri="urn:example:catalog")
    message = str(caught.value)
    assert "urn:example:catalog" in message
    assert "'base/'" in message


def test_non_hierarchical_document_uri_accepts_an_absolute_replacement():
    catalog = XmlCatalog.parse(
        document('<uri name="x" uri="https://example.invalid/mapped.xml"/>'),
        uri="urn:example:catalog",
    )
    assert XmlCatalogResolver(catalog).resolve_uri("x") == "https://example.invalid/mapped.xml"


def test_host_case_difference_does_not_match():
    root = XmlCatalog.parse(
        document('<uri name="https://EXAMPLE.invalid/schema/exact.xsd" uri="mapped.xsd"/>'),
        uri=A,
    )
    assert XmlCatalogResolver(root).resolve_uri("https://example.invalid/schema/exact.xsd") is None


def test_explicit_default_port_does_not_match():
    root = XmlCatalog.parse(
        document(
            '<system systemId="https://example.invalid:443/schema/exact.dtd" uri="mapped.dtd"/>'
        ),
        uri=A,
    )
    assert (
        XmlCatalogResolver(root).resolve_system("https://example.invalid/schema/exact.dtd") is None
    )


def test_next_catalog_is_consulted_only_after_current_entries():
    resolution = resolver().locate_uri("https://example.invalid/schema/deep/a.xsd")
    assert resolution is not None
    assert resolution.location == ROOT_BASE + "deep/a.xsd"
    assert resolution.catalogs == (ROOT_URI,)


def test_next_catalog_uses_its_own_document_base():
    resolution = resolver().locate_uri("https://example.invalid/next/exact.next")
    assert resolution is not None
    assert resolution.location == NEXT_BASE + "mapped/exact.next"
    assert resolution.catalogs == (ROOT_URI, NEXT_URI)


def test_next_catalog_group_base_is_relative_to_its_document():
    assert resolver().resolve_uri("https://example.invalid/next/group.next") == (
        "https://example.invalid/catalog/deep/group.next"
    )


def test_unresolved_uri_returns_none():
    assert resolver().resolve_uri("https://example.invalid/unresolved.none") is None
    assert resolver().locate_uri("https://example.invalid/unresolved.none") is None


def test_unresolved_system_returns_none():
    assert resolver().resolve_system("https://example.invalid/unresolved.none") is None


def test_matching_delegate_uri_is_not_silently_skipped():
    with pytest.raises(UnsupportedCatalogEntry, match="delegateURI"):
        resolver().resolve_uri("https://example.invalid/delegate/schema.xsd")


def test_matching_delegate_system_is_not_silently_skipped():
    with pytest.raises(UnsupportedCatalogEntry, match="delegateSystem"):
        resolver().resolve_system("https://example.invalid/delegate-system/schema.dtd")


def test_non_matching_delegate_falls_through_to_next_catalog():
    assert resolver().resolve_uri("https://example.invalid/next/exact.next") == (
        NEXT_BASE + "mapped/exact.next"
    )


def test_suffix_match_precedes_a_matching_delegate():
    assert resolver().resolve_uri("https://example.invalid/delegate/only.xsd") == (
        ROOT_BASE + "suffix/longer.xsd"
    )


def test_direct_next_catalog_cycle_is_reported():
    documents = {A: document(f'<nextCatalog catalog="{A}"/>')}
    with pytest.raises(CatalogDefinitionError) as caught:
        XmlCatalogResolver(A, documents=documents).resolve_uri(MISSING)
    message = str(caught.value)
    assert "cycle" in message
    assert f"{A} -> {A}" in message


def test_indirect_next_catalog_cycle_is_reported():
    documents = {
        A: document(f'<nextCatalog catalog="{B}"/>'),
        B: document(f'<nextCatalog catalog="{A}"/>'),
    }
    with pytest.raises(CatalogDefinitionError) as caught:
        XmlCatalogResolver(A, documents=documents).resolve_uri(MISSING)
    message = str(caught.value)
    assert "cycle" in message
    assert f"{A} -> {B} -> {A}" in message


def test_next_catalog_depth_budget_is_enforced():
    documents = {
        A: document(f'<nextCatalog catalog="{B}"/>'),
        B: document(f'<nextCatalog catalog="{C}"/>'),
        C: document(""),
    }
    with pytest.raises(CatalogDefinitionError, match="max_depth=1"):
        XmlCatalogResolver(
            A, documents=documents, limits=XmlCatalogLimits(max_depth=1)
        ).resolve_uri(MISSING)
    assert (
        XmlCatalogResolver(
            A, documents=documents, limits=XmlCatalogLimits(max_depth=2)
        ).resolve_uri(MISSING)
        is None
    )


def test_next_catalog_count_budget_is_enforced():
    documents = {
        A: document(f'<nextCatalog catalog="{B}"/><nextCatalog catalog="{C}"/>'),
        B: document(""),
        C: document(""),
    }
    with pytest.raises(CatalogDefinitionError, match="max_catalogs=2"):
        XmlCatalogResolver(
            A, documents=documents, limits=XmlCatalogLimits(max_catalogs=2)
        ).resolve_uri(MISSING)


def test_missing_next_catalog_document_is_reported():
    documents = {A: document(f'<nextCatalog catalog="{B}"/>')}
    with pytest.raises(CatalogDefinitionError, match="not available") as caught:
        XmlCatalogResolver(A, documents=documents).resolve_uri(MISSING)
    assert isinstance(caught.value.__cause__, KeyError)


def test_missing_next_catalog_document_fails_before_a_later_sibling():
    documents = {
        A: document(f'<nextCatalog catalog="{B}"/><nextCatalog catalog="{SECOND}"/>'),
        SECOND: document(f'<uri name="{A}" uri="found.xml"/>'),
    }
    with pytest.raises(CatalogDefinitionError, match="not available"):
        XmlCatalogResolver(A, documents=documents).resolve_uri(A)


def test_root_loader_failure_names_the_catalog():
    error = OSError("unreadable")

    def loader(uri):
        raise error

    with pytest.raises(CatalogDefinitionError) as caught:
        XmlCatalogResolver(ROOT_URI, loader=loader).resolve_uri(MISSING)
    assert ROOT_URI in str(caught.value)
    assert caught.value.__cause__ is error


def test_next_catalog_loader_failure_names_the_catalog():
    documents = {A: document(f'<nextCatalog catalog="{B}"/>')}

    def loader(uri):
        if uri == B:
            raise OSError("unreadable")
        return documents[uri]

    with pytest.raises(CatalogDefinitionError) as caught:
        XmlCatalogResolver(A, loader=loader).resolve_uri(MISSING)
    assert B in str(caught.value)
    assert isinstance(caught.value.__cause__, OSError)


def test_ununderstandable_next_catalog_document_is_reported():
    documents = {
        A: document(f'<nextCatalog catalog="{B}"/>'),
        B: f'<notcatalog xmlns="{NS}"/>'.encode(),
    }
    with pytest.raises(CatalogDefinitionError) as caught:
        XmlCatalogResolver(A, documents=documents).resolve_uri(MISSING)
    assert B in str(caught.value)
    assert isinstance(caught.value.__cause__, CatalogDefinitionError)


def test_malformed_next_catalog_document_is_reported():
    documents = {
        A: document(f'<nextCatalog catalog="{B}"/>'),
        B: b"<catalog",
    }
    with pytest.raises(CatalogDefinitionError) as caught:
        XmlCatalogResolver(A, documents=documents).resolve_uri(MISSING)
    assert B in str(caught.value)
    assert isinstance(caught.value.__cause__, ET.ParseError)


def test_loader_supplies_next_catalog_documents():
    documents = {
        A: document(f'<nextCatalog catalog="{B}"/>'),
        B: document('<uri name="https://example.invalid/loaded.xml" uri="mapped.xml"/>'),
    }
    assert XmlCatalogResolver(A, loader=documents.__getitem__).resolve_uri(
        "https://example.invalid/loaded.xml"
    ) == ("https://example.invalid/mapped.xml")


def test_malformed_uri_attribute_is_rejected():
    with pytest.raises(CatalogDefinitionError, match="invalid uri"):
        XmlCatalog.parse(
            document('<uri name="https://example.invalid/x.xsd" uri="http://[bad"/>'), uri=A
        )


def test_malformed_xml_base_is_rejected():
    with pytest.raises(CatalogDefinitionError, match="xml:base"):
        XmlCatalog.parse(document("", base="http://[bad"), uri=A)


def test_malformed_lookup_uri_returns_none():
    assert resolver().resolve_uri("http://[bad") is None
    assert resolver().resolve_system("http://[bad") is None


def test_lookup_userinfo_matches_a_catalog_name():
    name = "https://user:secret@example.invalid/x.xsd"
    catalog = XmlCatalog.parse(
        document(f'<uri name="{name}" uri="https://example.invalid/mapped.xml"/>'), uri=A
    )
    assert XmlCatalogResolver(catalog).resolve_uri(name) == "https://example.invalid/mapped.xml"


def test_missing_required_attribute_is_rejected():
    with pytest.raises(CatalogDefinitionError, match="requires the uri attribute"):
        XmlCatalog.parse(document('<uri name="https://example.invalid/x.xsd"/>'), uri=A)
    with pytest.raises(CatalogDefinitionError, match="requires the uri attribute"):
        XmlCatalog.parse(document('<uri name="https://example.invalid/x.xsd" uri=""/>'), uri=A)


def test_unknown_catalog_element_is_rejected():
    with pytest.raises(CatalogDefinitionError, match="future"):
        XmlCatalog.parse(document("<future/>"), uri=A)


def test_public_and_delegate_public_entries_are_ignored():
    assert resolver().resolve_uri("https://example.invalid/unrelated.xml") is None
    inert = XmlCatalog.parse(
        document(
            '<public/><public publicId="p" uri="public.xml"/>'
            '<delegatePublic/><delegatePublic publicIdStartString="p" catalog="next.xml"/>'
        ),
        uri=A,
    )
    assert XmlCatalogResolver(inert).resolve_uri(A) is None
    based = XmlCatalog.parse(
        document(
            '<public xml:base="nested/" publicId="p" uri="public.xml"/>'
            '<delegatePublic xml:base="nested/" publicIdStartString="p" catalog="next.xml"/>'
        ),
        uri=A,
    )
    assert XmlCatalogResolver(based).resolve_uri(A) is None


@pytest.mark.parametrize(
    "body",
    [
        '<public xml:base="http://[bad" publicId="p" uri="public.xml"/>',
        '<delegatePublic xml:base="http://[bad" publicIdStartString="p" catalog="next.xml"/>',
    ],
)
def test_malformed_xml_base_on_inert_entries_is_rejected(body):
    with pytest.raises(CatalogDefinitionError, match="xml:base"):
        XmlCatalog.parse(document(body), uri=A)


def test_inert_entries_use_the_base_in_effect_under_a_non_hierarchical_document():
    root = XmlCatalog.parse(
        document(
            '<group xml:base="https://example.invalid/base/">'
            '<public xml:base="nested/" publicId="p" uri="public.xml"/>'
            "</group>"
        ),
        uri="urn:example:catalog",
    )
    assert XmlCatalogResolver(root).resolve_uri("https://example.invalid/unrelated.xml") is None


def test_supported_entries_use_the_base_in_effect_under_a_non_hierarchical_document():
    root = XmlCatalog.parse(
        document(
            '<group xml:base="https://example.invalid/base/">'
            '<uri name="https://example.invalid/schema/x.xsd" uri="mapped.xsd"/>'
            "</group>"
        ),
        uri="urn:example:catalog",
    )
    assert XmlCatalogResolver(root).resolve_uri("https://example.invalid/schema/x.xsd") == (
        "https://example.invalid/base/mapped.xsd"
    )


def test_wrong_catalog_namespace_is_rejected():
    with pytest.raises(CatalogDefinitionError, match="catalog document root"):
        XmlCatalog.parse(b'<catalog xmlns="urn:not-oasis"/>', uri=A)


def test_wrong_catalog_root_element_is_rejected():
    with pytest.raises(CatalogDefinitionError, match="catalog document root"):
        XmlCatalog.parse(f'<notcatalog xmlns="{NS}"/>'.encode(), uri=A)


def test_malformed_xml_raises_parse_error():
    with pytest.raises(ET.ParseError):
        XmlCatalog.parse(b"<catalog", uri=A)


def test_doctype_is_rejected_by_the_strict_parser():
    with pytest.raises(ResourcePolicyError, match="DOCTYPE"):
        XmlCatalog.parse(f'<!DOCTYPE catalog><catalog xmlns="{NS}"/>'.encode(), uri=A)


def test_document_element_budget_is_enforced():
    with pytest.raises(ResourcePolicyError, match="max_elements"):
        XmlCatalog.parse(ROOT_DOCUMENT, uri=ROOT_URI, limits=XmlLimits(max_elements=1))


def test_document_byte_budget_is_enforced():
    with pytest.raises(ResourcePolicyError, match="max_bytes"):
        XmlCatalog.parse(bytearray(ROOT_DOCUMENT), uri=ROOT_URI, limits=XmlLimits(max_bytes=8))


def test_document_uri_must_be_absolute():
    with pytest.raises(CatalogDefinitionError, match="absolute"):
        XmlCatalog.parse(document(""), uri="relative.xml")
    with pytest.raises(CatalogDefinitionError, match="absolute"):
        XmlCatalog.parse(document(""), uri="http://[bad")
    with pytest.raises(CatalogDefinitionError, match="absolute"):
        XmlCatalogResolver("relative.xml", documents={"relative.xml": document("")})
    with pytest.raises(CatalogDefinitionError, match="absolute"):
        XmlCatalogResolver("relative.xml", documents={A: document("")})
    with pytest.raises(CatalogDefinitionError, match="absolute"):
        XmlCatalogResolver(A, documents={"relative.xml": document("")})


def test_uri_root_without_documents_is_rejected():
    with pytest.raises(CatalogDefinitionError, match="not available"):
        XmlCatalogResolver(ROOT_URI)


def test_root_document_absent_from_documents_is_reported():
    with pytest.raises(CatalogDefinitionError, match="not available"):
        XmlCatalogResolver(ROOT_URI, documents={NEXT_URI: NEXT_DOCUMENT}).resolve_uri(MISSING)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"root": b"https://example.invalid/a.xml"}, "root must be"),
        ({"root": 1}, "root must be"),
        ({"root": A, "documents": "text"}, "documents must be"),
        ({"root": A, "documents": {A: "text"}}, "documents must be"),
        ({"root": A, "documents": {1: b""}}, "documents keys"),
        ({"root": A, "loader": 1}, "loader must be"),
        ({"root": A, "documents": {A: b""}, "loader": lambda _: b""}, "at most one"),
        ({"root": A, "documents": {A: b""}, "limits": object()}, "limits must be"),
    ],
)
def test_resolver_argument_types(kwargs, message):
    with pytest.raises(TypeError, match=message):
        XmlCatalogResolver(**kwargs)


def test_resolve_argument_types():
    with pytest.raises(TypeError, match="uri must be a string"):
        resolver().resolve_uri(None)
    with pytest.raises(TypeError, match="uri must be a string"):
        resolver().locate_uri(b"")
    with pytest.raises(TypeError, match="system must be a string"):
        resolver().resolve_system(1)
    with pytest.raises(TypeError, match="system must be a string"):
        resolver().locate_system(None)


def test_xml_catalog_parse_argument_types():
    for data in ("text", 1, None):
        with pytest.raises(TypeError, match="bytes"):
            XmlCatalog.parse(data, uri=A)
    for uri in ("", "   ", 1):
        with pytest.raises(TypeError, match="uri"):
            XmlCatalog.parse(document(""), uri=uri)
    with pytest.raises(TypeError, match="limits"):
        XmlCatalog.parse(document(""), uri=A, limits=object())


def test_xml_catalog_limits_validation():
    for name in ("max_depth", "max_catalogs"):
        with pytest.raises(CatalogDefinitionError) as caught:
            XmlCatalogLimits(**{name: 0})
        assert caught.value.path == (name,)
    for kwargs in ({"max_depth": True}, {"max_catalogs": "8"}, {"xml_limits": object()}):
        with pytest.raises(TypeError):
            XmlCatalogLimits(**kwargs)
    limits = XmlCatalogLimits()
    assert (limits.max_depth, limits.max_catalogs) == (8, 32)
    assert limits.xml_limits == XmlLimits(max_bytes=4_194_304, max_depth=64, max_elements=50_000)


def test_preparsed_root_resolves_without_documents():
    root = XmlCatalog.parse(document(f'<uri name="{A}" uri="mapped.xml"/>'), uri=ROOT_URI)
    assert XmlCatalogResolver(root).resolve_uri(A) == "https://example.invalid/catalog/mapped.xml"


def test_preparsed_root_next_catalog_without_source_is_reported():
    root = XmlCatalog.parse(document(f'<nextCatalog catalog="{B}"/>'), uri=A)
    with pytest.raises(CatalogDefinitionError, match="not available"):
        XmlCatalogResolver(root).resolve_uri(MISSING)


def test_xml_catalog_cannot_be_constructed_directly():
    with pytest.raises(TypeError, match=r"XmlCatalog\.parse"):
        XmlCatalog()


def test_resolution_requires_a_location_and_text_chain():
    with pytest.raises(TypeError, match="location"):
        CatalogResolution("", ())
    with pytest.raises(TypeError, match="catalogs"):
        CatalogResolution(A, [])
    with pytest.raises(TypeError, match="catalogs"):
        CatalogResolution(A, (A, 1))


def test_resolution_provenance_names_the_path_to_the_match():
    documents = {
        A: document(f'<nextCatalog catalog="{B}"/><nextCatalog catalog="{SECOND}"/>'),
        B: document(""),
        SECOND: document(f'<uri name="{A}" uri="found.xml"/>'),
    }
    resolution = XmlCatalogResolver(A, documents=documents).locate_uri(A)
    assert resolution is not None
    assert resolution.location == "https://example.invalid/found.xml"
    assert resolution.catalogs == (A, SECOND)


def test_foreign_elements_and_descendants_are_ignored():
    catalog = XmlCatalog.parse(
        document(
            f'<other xmlns="urn:foreign"><uri name="{A}" uri="ignored.xml"/></other>'
            f'<uri name="{A}" uri="mapped.xml"/>'
        ),
        uri="https://example.invalid/catalog.xml",
    )
    assert XmlCatalogResolver(catalog).resolve_uri(A) == "https://example.invalid/mapped.xml"


def test_comparison_escapes_non_ascii_and_excluded_characters():
    catalog = XmlCatalog.parse(
        document(
            '<rewriteURI uriStartString="https://example.invalid/a b/" rewritePrefix="mapped/"/>'
        ),
        uri=A,
    )
    assert XmlCatalogResolver(catalog).resolve_uri("https://example.invalid/a b/\u00fcber.xsd") == (
        "https://example.invalid/mapped/%C3%BCber.xsd"
    )


def test_userinfo_in_a_uri_reference_is_rejected():
    with pytest.raises(CatalogDefinitionError, match="invalid uri"):
        XmlCatalog.parse(
            document(
                '<uri name="https://example.invalid/x.xsd" '
                'uri="https://user:secret@example.invalid/y.xsd"/>'
            ),
            uri=A,
        )


def test_catalog_parse_accepts_bytearray_and_memoryview():
    source = document(f'<uri name="{A}" uri="mapped.xml"/>')
    for data in (bytearray(source), memoryview(source)):
        catalog = XmlCatalog.parse(data, uri=A)
        assert XmlCatalogResolver(catalog).resolve_uri(A) == "https://example.invalid/mapped.xml"


def test_relative_lookup_compares_literally():
    catalog = XmlCatalog.parse(document('<uri name="exact.xsd" uri="mapped.xml"/>'), uri=A)
    assert XmlCatalogResolver(catalog).resolve_uri("exact.xsd") == (
        "https://example.invalid/mapped.xml"
    )


def test_matching_delegate_fails_before_any_request(tmp_path, store):
    delegate_catalog = load_catalog(
        tmp_path, entry("root", url="https://example.invalid/delegate/schema.xsd")
    )
    transport = Transport({})
    policy = CatalogResourcePolicy(
        delegate_catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
        location_resolver=resolver(),
    )
    with pytest.raises(UnsupportedCatalogEntry, match="delegateURI"):
        policy.read(REF, base=None, purpose="schema")
    with pytest.raises(UnsupportedCatalogEntry, match="delegateURI"):
        policy.read("https://example.invalid/delegate/other.xsd", base=None, purpose="schema")
    assert transport.requests == []


def test_policy_denies_mapped_candidate_before_any_request(catalog, store):
    transport = Transport({})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
        location_resolver=mapping_resolver(),
    )
    with pytest.raises(ResourcePolicyError, match="cross-origin"):
        policy.read(REF, base=None, purpose="schema")
    assert transport.requests == []


def test_policy_fetches_mapped_candidate_when_authorized(catalog, store):
    transport = Transport({OTHER: response(OTHER, XSD)})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(
            allowed_origins=["https://b.example"], transport=transport, resolver=Resolver()
        ),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
        location_resolver=mapping_resolver(),
    )
    assert policy.read(REF, base=None, purpose="schema").source_id == OTHER
    assert transport.requests == [OTHER]
    view = store.cached(catalog.resolve(REF), authorize=lambda *_: None)
    assert view is not None
    assert view.origins[0].chain == (ROOT, OTHER, OTHER)
