from __future__ import annotations

import pytest
from tests.catalog.test_oasis import NS, ROOT_URI

from pyxsd.catalog import (
    CatalogDefinitionError,
    CatalogResolution,
    ResolutionStep,
    XmlCatalog,
    XmlCatalogResolver,
)


def catalog_xml(body: str, attributes: str = "") -> bytes:
    return f'<catalog xmlns="{NS}" {attributes}>{body}</catalog>'.encode()


def resolver(body: str, attributes: str = "", **kwargs) -> XmlCatalogResolver:
    return XmlCatalogResolver(
        XmlCatalog.parse(catalog_xml(body, attributes), uri=ROOT_URI), **kwargs
    )


@pytest.mark.parametrize(
    ("exact", "key", "rewrite", "prefix", "suffix", "suffix_key"),
    [
        ("uri", "name", "rewriteURI", "uriStartString", "uriSuffix", "uriSuffix"),
        (
            "system",
            "systemId",
            "rewriteSystem",
            "systemIdStartString",
            "systemSuffix",
            "systemIdSuffix",
        ),
    ],
)
def test_exact_rewrite_suffix_order_and_longest_match(
    exact, key, rewrite, prefix, suffix, suffix_key
):
    lookup = getattr(
        resolver(
            f'<{suffix} {suffix_key}=".xml" uri="short.xml"/>'
            f'<{suffix} {suffix_key}="/café.xml" uri="long.xml"/>'
            f'<{rewrite} {prefix}="https://input.test/" rewritePrefix="general/"/>'
            f'<{rewrite} {prefix}="https://input.test/a b/" rewritePrefix="specific/"/>'
            f'<{exact} {key}="https://input.test/a b/exact.xml" uri="exact.xml"/>'
        ),
        f"locate_{exact}",
    )
    assert lookup("https://input.test/a%20b/exact.xml") == CatalogResolution(
        "https://example.invalid/catalog/exact.xml", (ROOT_URI,)
    )
    assert lookup("https://input.test/a b/café.xml") == CatalogResolution(
        "https://example.invalid/catalog/specific/caf%C3%A9.xml", (ROOT_URI,)
    )
    assert lookup("relative/café.xml") == CatalogResolution(
        "https://example.invalid/catalog/long.xml", (ROOT_URI,)
    )


def test_public_first_normalized_match_and_nested_bases():
    catalog = resolver(
        '<group xml:base="../outer/">'
        '<group xml:base="inner/"><public xml:base="../entries/" '
        'publicId="  -//EXAMPLE//DTD&#x9; Demo&#xD;&#xA; 1//EN  " uri="demo.dtd"/></group>'
        '</group><public publicId="-//EXAMPLE//DTD Demo 1//EN" uri="duplicate.dtd"/>',
        'prefer="system" xml:base="initial/"',
    )
    public_id = "  -//EXAMPLE//DTD \r\nDemo \t1//EN "
    assert catalog.locate_public(public_id) == CatalogResolution(
        "https://example.invalid/catalog/outer/entries/demo.dtd", (ROOT_URI,)
    )
    assert (
        catalog.resolve_public(public_id)
        == "https://example.invalid/catalog/outer/entries/demo.dtd"
    )
    assert catalog.resolve_public("-//example//DTD Demo 1//EN") is None
    assert catalog.resolve_uri(public_id) is None
    assert catalog.resolve_system(public_id) is None
    with pytest.raises(TypeError, match="public_id must be a string"):
        catalog.locate_public(42)


def test_system_matches_precede_public_fallback():
    catalog = resolver(
        '<public publicId="demo" uri="public.dtd"/>'
        '<system systemId="exact" uri="exact.dtd"/>'
        '<rewriteSystem systemIdStartString="original/" rewritePrefix="replacement/"/>'
        '<systemSuffix systemIdSuffix=".dtd" uri="suffix.dtd"/>',
        'prefer="public"',
    )
    assert (
        catalog.resolve_system("exact", public_id="demo")
        == "https://example.invalid/catalog/exact.dtd"
    )
    assert catalog.resolve_system("original/test.dtd", public_id="demo") == (
        "https://example.invalid/catalog/replacement/test.dtd"
    )
    assert catalog.resolve_system("unmapped.dtd", public_id="demo") == (
        "https://example.invalid/catalog/suffix.dtd"
    )
    assert catalog.locate_system("unmapped", public_id="demo") == CatalogResolution(
        "https://example.invalid/catalog/public.dtd", (ROOT_URI,)
    )
    with pytest.raises(TypeError, match="public_id must be a string"):
        catalog.locate_system("exact", public_id=42)


@pytest.mark.parametrize(("prefer", "expected"), [("system", None), ("public", "public.dtd")])
def test_resolver_default_preference_applies_to_unscoped_entries(prefer, expected):
    catalog = resolver('<public publicId="demo" uri="public.dtd"/>', prefer=prefer)
    location = None if expected is None else "https://example.invalid/catalog/public.dtd"
    assert catalog.resolve_system("unmapped", public_id="demo") == location


@pytest.mark.parametrize("prefer", ["public", "system"])
def test_malformed_system_identifier_obeys_scoped_public_fallback(prefer):
    catalog = resolver(
        '<public publicId="demo" uri="ignored.dtd"/>'
        f'<group prefer="{prefer}"><public publicId="demo" uri="public.dtd"/></group>',
        'prefer="system"',
    )
    system = "https://[bad"

    assert catalog.locate_system(system) is None
    assert catalog.resolve_system(system) is None
    located = catalog.locate_system(system, public_id="  demo ")
    resolved = catalog.resolve_system(system, public_id="  demo ")
    if prefer == "system":
        assert located is None
        assert resolved is None
    else:
        expected = "https://example.invalid/catalog/public.dtd"
        assert resolved == expected
        assert located is not None
        assert located.location == expected
        assert located.catalogs == (ROOT_URI,)
        assert located.steps == (ResolutionStep("public", ROOT_URI, "demo", expected),)


def test_preference_is_scoped_in_document_order():
    catalog = resolver(
        '<public publicId="demo" uri="root.dtd"/>'
        '<group prefer="public">'
        '<group prefer="system"><public publicId="demo" uri="nested-system.dtd"/></group>'
        '<group><public publicId="demo" uri="nested-public.dtd"/></group>'
        '</group><public publicId="after" uri="after.dtd"/>',
        'prefer="system"',
        prefer="public",
    )
    assert catalog.resolve_public("demo") == "https://example.invalid/catalog/root.dtd"
    assert catalog.resolve_system("unmapped", public_id="demo") == (
        "https://example.invalid/catalog/nested-public.dtd"
    )
    assert catalog.resolve_system("unmapped", public_id="after") is None


def test_publicid_urn_is_unwrapped_once_for_each_lookup_kind():
    catalog = resolver(
        """<public publicId="-//EXAMPLE//A B::C+:/;'?#%2F" uri="public.dtd"/>"""
        '<uri name="urn:publicid:-:EXAMPLE:A+B" uri="wrong.dtd"/>',
        'prefer="system"',
    )
    urn = "URN:PublicID:-:EXAMPLE:A++B;C%2b%3A%2F%3B%27%3F%23%252F"
    expected = "https://example.invalid/catalog/public.dtd"
    assert catalog.resolve_public(urn) == expected
    assert catalog.resolve_uri(urn) == expected
    assert catalog.resolve_system(urn) == expected
    assert catalog.resolve_system(urn, public_id="-//EXAMPLE//A B::C+:/;'?#%2F") == expected
    assert catalog.resolve_uri("urn:publicid:-:EXAMPLE:A+B") is None
    with pytest.raises(CatalogDefinitionError, match="public identifier"):
        catalog.resolve_system(urn, public_id="different")


def test_foreign_entries_and_attributes_do_not_affect_matching():
    catalog = resolver(
        '<ex:public publicId="demo" uri="foreign.dtd"><public/></ex:public>'
        '<public ex:priority="high" publicId="demo" uri="real.dtd"><ex:metadata/></public>',
        'xmlns:ex="urn:extension" ex:setting="irrelevant" id="test"',
    )
    assert catalog.resolve_public("demo") == "https://example.invalid/catalog/real.dtd"


def test_uri_result_preserves_authored_target_spelling():
    catalog = resolver('<uri name="a" uri="café menu.xml"/>', 'xml:base="my docs/"')
    assert catalog.resolve_uri("a") == "https://example.invalid/catalog/my docs/café menu.xml"


@pytest.mark.parametrize(
    ("body", "attributes", "error"),
    [
        ("<public/>", "", "requires the publicId attribute"),
        ('<public publicId="  &#x9; "/>', "", "publicId"),
        ('<public publicId="demo"/>', "", "requires the uri attribute"),
        ('<public publicId="demo" uri="%GG"/>', "", "invalid uri"),
        ('<public publicId="demo" uri="http://[bad"/>', "", "invalid uri"),
        ('<public publicId="demo" uri="https://test.invalid:bad/a"/>', "", "invalid uri"),
        ('<delegatePublic catalog="other.xml"/>', "", "requires the publicIdStartString attribute"),
        ('<delegatePublic publicIdStartString="demo"/>', "", "requires the catalog attribute"),
        (
            '<delegateSystem systemIdStartString="demo" catalog="//user@host/c"/>',
            "",
            "invalid catalog",
        ),
        ('<delegateURI uriStartString="demo" catalog=""/>', "", "requires the catalog attribute"),
        ('<group prefer="unknown"/>', "", "prefer"),
        ("", 'prefer="unknown"', "prefer"),
        ("", 'unexpected="value"', "unexpected"),
        ('<group xmlns:c="' + NS + '" c:id="wrong"/>', "", "attribute"),
        ('<uri name="a" uri="b" other="c"/>', "", "other"),
        ('<unknown xmlns=""/>', "", "unknown"),
        ('<public publicId="a" uri="b"><system systemId="c" uri="d"/></public>', "", "system"),
        ('<public publicId="a" uri="b">bad</public>', "", "text"),
        ('<group><public publicId="a" uri="b"/>bad</group>', "", "text"),
    ],
)
def test_malformed_supported_or_unknown_non_extension_content_is_rejected(body, attributes, error):
    with pytest.raises(CatalogDefinitionError, match=error):
        resolver(body, attributes)


def test_resolver_rejects_invalid_default_preference():
    with pytest.raises(CatalogDefinitionError, match="prefer"):
        resolver("", prefer="unknown")
