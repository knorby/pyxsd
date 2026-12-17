from __future__ import annotations

from xml.etree import ElementTree as ET

import pytest
from tests.catalog.test_oasis import MISSING, ROOT_URI
from tests.catalog.test_oasis_entries import catalog_xml

from pyxsd.catalog import (
    CatalogDefinitionError,
    CatalogResolution,
    ResolutionStep,
    XmlCatalogLimits,
    XmlCatalogResolver,
)
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xml_policy import XmlLimits

BASE = "https://example.invalid/catalog/"
FIRST = BASE + "first.xml"
SECOND = BASE + "second.xml"
THIRD = BASE + "third.xml"


@pytest.mark.parametrize(
    ("method", "kind", "key", "match", "value", "short", "long", "normalized_prefix", "normalized"),
    [
        (
            "uri",
            "URI",
            "uriStartString",
            "name",
            "a b/café.xml",
            "a b/",
            "a%20b/c",
            "a%20b/c",
            "a%20b/caf%C3%A9.xml",
        ),
        (
            "system",
            "System",
            "systemIdStartString",
            "systemId",
            "a b/café.dtd",
            "a b/",
            "a%20b/c",
            "a%20b/c",
            "a%20b/caf%C3%A9.dtd",
        ),
        (
            "public",
            "Public",
            "publicIdStartString",
            "publicId",
            "a \t b/c",
            "a",
            "a  b/",
            "a b/",
            "a b/c",
        ),
    ],
)
def test_matching_delegates_are_ordered_by_normalized_prefix_then_document_order(
    method, kind, key, match, value, short, long, normalized_prefix, normalized
):
    documents = {
        ROOT_URI: catalog_xml(
            f'<delegate{kind} {key}="{short}" catalog="third.xml"/>'
            f'<delegate{kind} {key}="{long}" catalog="first.xml"/>'
            f'<delegate{kind} {key}="{long}" catalog="second.xml"/>'
            f'<delegate{kind} {key}="not a match" catalog="missing.xml"/>'
        ),
        FIRST: catalog_xml(""),
        SECOND: catalog_xml(f'<{method} {match}="{value}" uri="winner"/>'),
        THIRD: catalog_xml(f'<{method} {match}="{value}" uri="loser"/>'),
    }
    loaded = []

    def load(uri):
        loaded.append(uri)
        return documents[uri]

    locate = getattr(XmlCatalogResolver(ROOT_URI, loader=load), f"locate_{method}")
    result = locate(value)
    assert result == CatalogResolution(BASE + "winner", (ROOT_URI, SECOND))
    assert result.steps == (
        ResolutionStep(f"delegate{kind}", ROOT_URI, normalized_prefix, SECOND),
        ResolutionStep(method, SECOND, normalized, BASE + "winner"),
    )
    assert loaded == [ROOT_URI, FIRST, SECOND]
    loaded.clear()
    assert locate(MISSING) is None
    assert loaded == [ROOT_URI]


def test_local_entries_win_before_opening_delegate_catalogs():
    catalog = XmlCatalogResolver(
        ROOT_URI,
        documents={
            ROOT_URI: catalog_xml(
                '<delegateURI uriStartString="a" catalog="missing.xml"/>'
                '<delegateSystem systemIdStartString="a" catalog="missing.xml"/>'
                '<delegatePublic publicIdStartString="a" catalog="missing.xml"/>'
                '<uri name="a" uri="exact"/><rewriteURI uriStartString="ar" rewritePrefix="rewrite/"/>'
                '<uriSuffix uriSuffix=".ext" uri="suffix"/>'
                '<system systemId="a" uri="system"/><public publicId="a" uri="public"/>'
            )
        },
    )
    assert catalog.resolve_uri("a") == BASE + "exact"
    assert catalog.resolve_uri("ar.ext") == BASE + "rewrite/.ext"
    assert catalog.resolve_uri("a.ext") == BASE + "suffix"
    assert catalog.resolve_system("a") == BASE + "system"
    assert catalog.resolve_public("a") == BASE + "public"


def test_public_delegation_obeys_scoped_preference_and_drops_system_identifier():
    catalog = XmlCatalogResolver(
        ROOT_URI,
        documents={
            ROOT_URI: catalog_xml(
                '<delegatePublic publicIdStartString="pub" catalog="missing.xml"/>'
                '<group prefer="public" xml:base="sub/">'
                '<delegatePublic publicIdStartString="p" xml:base="../" catalog="first.xml"/>'
                '</group><public publicId="pub" uri="wrong"/>',
                'prefer="system"',
            ),
            FIRST: catalog_xml(
                '<system systemId="sys" uri="wrong"/><public publicId="pub" uri="winner"/>',
                'prefer="system"',
            ),
        },
    )
    assert catalog.locate_system("sys", public_id="pub") == CatalogResolution(
        BASE + "winner", (ROOT_URI, FIRST)
    )


def test_system_delegation_precedes_public_fallback_and_drops_public_identifier():
    catalog = XmlCatalogResolver(
        ROOT_URI,
        documents={
            ROOT_URI: catalog_xml(
                '<public publicId="p" uri="wrong"/>'
                '<delegateSystem systemIdStartString="sys" catalog="first.xml"/>'
                '<delegateSystem systemIdStartString="s" catalog="second.xml"/>'
                '<nextCatalog catalog="missing.xml"/>',
                'prefer="public"',
            ),
            FIRST: catalog_xml('<public publicId="p" uri="wrong"/>', 'prefer="public"'),
            SECOND: catalog_xml('<system systemId="sys" uri="winner"/>'),
        },
    )
    assert catalog.locate_system("sys", public_id="p") == CatalogResolution(
        BASE + "winner", (ROOT_URI, SECOND)
    )


def test_delegation_replaces_the_current_list_even_on_a_nested_miss():
    documents = {
        ROOT_URI: catalog_xml('<nextCatalog catalog="first.xml"/><nextCatalog catalog="missing"/>'),
        FIRST: catalog_xml(
            '<delegateURI uriStartString="ab" catalog="second.xml"/>'
            '<delegateURI uriStartString="a" catalog="missing"/>'
            '<nextCatalog catalog="missing"/>'
        ),
        SECOND: catalog_xml('<delegateURI uriStartString="a" catalog="third.xml"/>'),
        THIRD: catalog_xml(""),
    }
    assert XmlCatalogResolver(ROOT_URI, documents=documents).locate_uri("abc") is None


def test_next_catalog_in_a_delegate_is_inserted_before_later_delegates():
    documents = {
        ROOT_URI: catalog_xml(
            '<delegateURI uriStartString="abc" catalog="first.xml"/>'
            '<delegateURI uriStartString="a" catalog="missing.xml"/>'
        ),
        FIRST: catalog_xml('<nextCatalog catalog="third.xml"/>'),
        THIRD: catalog_xml('<uri name="abc" uri="winner"/>'),
    }
    assert XmlCatalogResolver(ROOT_URI, documents=documents).locate_uri("abc") == CatalogResolution(
        BASE + "winner", (ROOT_URI, FIRST, THIRD)
    )


def test_next_catalog_starts_with_application_preference_not_referrers():
    documents = {
        ROOT_URI: catalog_xml(
            '<group prefer="system"><nextCatalog catalog="first.xml"/></group>', 'prefer="system"'
        ),
        FIRST: catalog_xml('<public publicId="p" uri="winner"/>'),
    }
    catalog = XmlCatalogResolver(ROOT_URI, documents=documents, prefer="public")
    assert catalog.locate_system("unmatched", public_id="p") == CatalogResolution(
        BASE + "winner", (ROOT_URI, FIRST)
    )


@pytest.mark.parametrize(
    "alias",
    [
        ROOT_URI,
        BASE + "./root.xml",
        "HTTPS://EXAMPLE.INVALID:443/catalog/extra/../%72oot.xml#part",
    ],
)
def test_mixed_catalog_cycle_uses_canonical_identity_before_read(alias):
    documents = {
        ROOT_URI: catalog_xml('<delegateURI uriStartString="a" catalog="first.xml"/>'),
        FIRST: catalog_xml(f'<nextCatalog catalog="{alias}"/>'),
    }
    with pytest.raises(CatalogDefinitionError, match="cycle") as caught:
        XmlCatalogResolver(ROOT_URI, documents=documents).resolve_uri("a")
    assert f"{ROOT_URI} -> {FIRST} -> {ROOT_URI}" in str(caught.value)


@pytest.mark.parametrize(
    ("root", "alias", "identity"),
    [
        ("file:///catalog.xml", "file://localhost/catalog.xml#entry", "file:///catalog.xml"),
        ("http://example.invalid", "http://EXAMPLE.invalid:80/..", "http://example.invalid/"),
        (
            "https://example.invalid/catalog/",
            "https://EXAMPLE.invalid/catalog/.",
            "https://example.invalid/catalog/",
        ),
        (
            "https://example.invalid/catalog%2fmain",
            "https://example.invalid/catalog%2Fmain",
            "https://example.invalid/catalog%2Fmain",
        ),
        ("urn:example:catalog", "URN:example:catalog#entry", "urn:example:catalog"),
    ],
)
def test_canonical_cycle_aliases_are_not_passed_to_the_loader(root, alias, identity):
    requested = []

    def load(uri):
        requested.append(uri)
        assert uri == root
        return catalog_xml(f'<delegateURI uriStartString="a" catalog="{alias}"/>')

    with pytest.raises(CatalogDefinitionError, match="delegateURI cycle") as caught:
        XmlCatalogResolver(root, loader=load).resolve_uri("a")
    assert f"{identity} -> {identity}" in str(caught.value)
    assert requested == [root]


@pytest.mark.parametrize("target", [BASE + "/root.xml", BASE + "%2Froot.xml"])
def test_empty_path_segments_and_reserved_escapes_do_not_alias_other_documents(target):
    documents = {
        ROOT_URI: catalog_xml(f'<delegateURI uriStartString="a" catalog="{target}"/>'),
        target: catalog_xml('<uri name="a" uri="https://example.invalid/winner"/>'),
    }
    assert XmlCatalogResolver(ROOT_URI, documents=documents).locate_uri("a") == CatalogResolution(
        "https://example.invalid/winner", (ROOT_URI, target)
    )


def test_delegate_can_follow_a_query_distinct_catalog():
    queried = ROOT_URI + "?variant=2"
    documents = {
        ROOT_URI: catalog_xml('<delegateURI uriStartString="a" catalog="?variant=2"/>'),
        queried: catalog_xml('<uri name="a" uri="winner"/>'),
    }
    assert XmlCatalogResolver(ROOT_URI, documents=documents).locate_uri("a") == CatalogResolution(
        BASE + "winner", (ROOT_URI, queried)
    )


def test_next_catalog_keeps_the_resolved_spelling_for_document_lookup():
    target = BASE + "café.xml"
    documents = {
        ROOT_URI: catalog_xml('<nextCatalog catalog="café.xml"/>'),
        target: catalog_xml('<uri name="a" uri="winner"/>'),
    }
    assert XmlCatalogResolver(ROOT_URI, documents=documents).locate_uri("a") == CatalogResolution(
        BASE + "winner", (ROOT_URI, target)
    )


def test_duplicate_siblings_count_as_loads_not_cycles():
    documents = {
        ROOT_URI: catalog_xml(
            '<delegateURI uriStartString="a" catalog="first.xml"/>'
            '<delegateURI uriStartString="a" catalog="first.xml"/>'
            '<delegateURI uriStartString="a" catalog="second.xml"/>'
        ),
        FIRST: catalog_xml(""),
        SECOND: catalog_xml('<uri name="a" uri="winner"/>'),
    }
    with pytest.raises(CatalogDefinitionError, match="max_catalogs=3"):
        XmlCatalogResolver(
            ROOT_URI, documents=documents, limits=XmlCatalogLimits(max_catalogs=3)
        ).locate_uri("a")
    assert XmlCatalogResolver(
        ROOT_URI, documents=documents, limits=XmlCatalogLimits(max_catalogs=4)
    ).locate_uri("a") == CatalogResolution(BASE + "winner", (ROOT_URI, SECOND))


def test_delegation_and_next_catalog_share_depth_budget():
    documents = {
        ROOT_URI: catalog_xml('<nextCatalog catalog="first.xml"/>'),
        FIRST: catalog_xml('<delegateURI uriStartString="a" catalog="second.xml"/>'),
        SECOND: catalog_xml('<uri name="a" uri="winner"/>'),
    }
    with pytest.raises(CatalogDefinitionError, match="max_depth=1"):
        XmlCatalogResolver(
            ROOT_URI, documents=documents, limits=XmlCatalogLimits(max_depth=1)
        ).locate_uri("a")
    assert XmlCatalogResolver(
        ROOT_URI, documents=documents, limits=XmlCatalogLimits(max_depth=2)
    ).locate_uri("a") == CatalogResolution(BASE + "winner", (ROOT_URI, FIRST, SECOND))


@pytest.mark.parametrize(
    ("document", "cause"),
    [(None, KeyError), (b"<broken", ET.ParseError), (b"<foreign/>", CatalogDefinitionError)],
)
def test_delegate_load_failure_names_target_and_preserves_cause(document, cause):
    documents = {ROOT_URI: catalog_xml('<delegateURI uriStartString="a" catalog="first.xml"/>')}
    if document is not None:
        documents[FIRST] = document
    with pytest.raises(CatalogDefinitionError, match=f"delegateURI {FIRST}") as caught:
        XmlCatalogResolver(ROOT_URI, documents=documents).resolve_uri("a")
    assert isinstance(caught.value.__cause__, cause)


@pytest.mark.parametrize(
    ("child", "message"),
    [
        (b"<!DOCTYPE catalog SYSTEM 'https://outside.invalid/x'>" + catalog_xml(""), "DOCTYPE"),
        (catalog_xml("<group><group/></group>"), "max_depth=2"),
    ],
)
def test_delegation_preserves_strict_xml_policy_and_limits(child, message):
    documents = {
        ROOT_URI: catalog_xml('<delegateURI uriStartString="a" catalog="first.xml"/>'),
        FIRST: child,
    }
    catalog = XmlCatalogResolver(
        ROOT_URI, documents=documents, limits=XmlCatalogLimits(xml_limits=XmlLimits(max_depth=2))
    )
    with pytest.raises(ResourcePolicyError, match=message):
        catalog.resolve_uri("a")
