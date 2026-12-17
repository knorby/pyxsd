"""Resolution evidence and canonical identities for OASIS catalog walks."""

from dataclasses import astuple
from re import escape

import pytest
from tests.catalog.test_oasis import ROOT_URI
from tests.catalog.test_oasis_entries import catalog_xml

from pyxsd.catalog import (
    CatalogDefinitionError,
    CatalogResolution,
    ResolutionStep,
    XmlCatalogLimits,
    XmlCatalogResolver,
)

BASE = "https://example.invalid/catalog/"
ALIAS_ROOT = "https://EXAMPLE.invalid:443/catalog/./%72oot.xml#root"
CHILD = BASE + "child.xml"
ALIAS_CHILD = "https://EXAMPLE.invalid:443/catalog/extra/../%63hild.xml#child"
LEAF = BASE + "leaf.xml"
DELEGATE = '<delegateURI uriStartString="doc/" catalog="{}"/>'
NEXT = '<nextCatalog catalog="{}"/>'


def test_provenance_records_only_the_winning_path_in_order():
    catalog = XmlCatalogResolver(
        ROOT_URI,
        documents={
            ROOT_URI: catalog_xml(NEXT.format("miss.xml") + NEXT.format("child.xml")),
            BASE + "miss.xml": catalog_xml(""),
            CHILD: catalog_xml(
                '<delegateURI uriStartString="doc/x" catalog="dead.xml"/>'
                + DELEGATE.format("leaf.xml")
            ),
            BASE + "dead.xml": catalog_xml(""),
            LEAF: catalog_xml(
                '<rewriteURI uriStartString="doc/" rewritePrefix="general/"/>'
                '<rewriteURI uriStartString="doc/x " rewritePrefix="specific/"/>'
            ),
        },
    )
    result = catalog.locate_uri("doc/x menu.xml")
    assert result is not None
    location = BASE + "specific/menu.xml"
    assert result.location == location
    assert result.catalogs == (ROOT_URI, CHILD, LEAF)
    assert tuple(map(astuple, result.steps)) == (
        ("nextCatalog", ROOT_URI, "", CHILD),
        ("delegateURI", CHILD, "doc/", LEAF),
        ("rewriteURI", LEAF, "doc/x%20", location),
    )
    assert result.steps[-1] == ResolutionStep("rewriteURI", LEAF, "doc/x%20", location)
    escaped_lookup = catalog.locate_uri("doc/x%20menu.xml")
    assert escaped_lookup is not None
    assert escaped_lookup.steps == result.steps
    legacy = CatalogResolution(location, result.catalogs)
    assert legacy.steps == ()
    assert legacy == result
    assert hash(legacy) == hash(result)


@pytest.mark.parametrize("steps", [[], ("uri",)])
def test_resolution_rejects_malformed_steps(steps):
    with pytest.raises(TypeError, match="steps must be a tuple of ResolutionStep"):
        CatalogResolution(ROOT_URI, (ROOT_URI,), steps)


@pytest.mark.parametrize("match_kind", ["file", "posix", "drive", "unc"])
def test_step_evidence_omits_host_paths_without_changing_resolved_location(tmp_path, match_kind):
    root = (tmp_path / "root.xml").as_uri()
    child = (tmp_path / "child.xml").as_uri()
    target = (tmp_path / "found.xml").as_uri()
    match = {
        "file": target,
        "posix": "/home/private/found.xml",
        "drive": r"C:\private\found.xml",
        "unc": r"\\private\share\found.xml",
    }[match_kind]
    catalog = XmlCatalogResolver(
        root,
        documents={
            root: catalog_xml(NEXT.format("child.xml")),
            child: catalog_xml(f'<uri name="{match}" uri="found.xml"/>'),
        },
    )
    result = catalog.locate_uri(match)
    assert result is not None
    assert result.location == target
    assert [astuple(step) for step in result.steps] == [
        ("nextCatalog", "file:<local>", "", "file:<local>"),
        ("uri", "file:<local>", "file:<local>", "file:<local>"),
    ]


@pytest.mark.parametrize(("entry", "kind"), [(DELEGATE, "delegateURI"), (NEXT, "nextCatalog")])
@pytest.mark.parametrize("indirect", [False, True])
def test_cycle_diagnostics_name_canonical_chain(entry, kind, indirect):
    documents = {ALIAS_ROOT: catalog_xml(entry.format(ALIAS_ROOT))}
    chain = f"{ROOT_URI} -> {ROOT_URI}"
    if indirect:
        documents = {
            ALIAS_ROOT: catalog_xml(entry.format(ALIAS_CHILD)),
            ALIAS_CHILD: catalog_xml(entry.format(ALIAS_ROOT)),
        }
        chain = f"{ROOT_URI} -> {CHILD} -> {ROOT_URI}"
    requested = []

    def load(uri):
        requested.append(uri)
        return documents[uri]

    with pytest.raises(CatalogDefinitionError, match=escape(f"{kind} cycle: {chain}")):
        XmlCatalogResolver(ALIAS_ROOT, loader=load).locate_uri("doc/input")
    assert requested == list(documents)


@pytest.mark.parametrize("entry", [DELEGATE, NEXT], ids=["delegate", "nextCatalog"])
@pytest.mark.parametrize("budget", ["max_depth", "max_catalogs"])
def test_walk_limit_diagnostics_name_canonical_chain_before_read(entry, budget):
    documents = {
        ALIAS_ROOT: catalog_xml(entry.format(ALIAS_CHILD)),
        ALIAS_CHILD: catalog_xml(entry.format(LEAF)),
    }
    limit = {"max_depth": 1, "max_catalogs": 2}[budget]
    chain = f"{ROOT_URI} -> {CHILD} -> {LEAF}"
    with pytest.raises(CatalogDefinitionError, match=escape(f"{budget}={limit}: {chain}")):
        XmlCatalogResolver(
            ALIAS_ROOT, documents=documents, limits=XmlCatalogLimits(**{budget: limit})
        ).locate_uri("doc/input")


def test_configured_catalog_aliases_cannot_supply_two_documents():
    with pytest.raises(CatalogDefinitionError, match=escape(f"duplicate catalog {ROOT_URI}")):
        XmlCatalogResolver(
            ROOT_URI, documents={ROOT_URI: catalog_xml(""), ALIAS_ROOT: catalog_xml("")}
        )


def test_cycle_diagnostic_retains_query_identity():
    queried = f"{ROOT_URI}?variant=2"
    alias, _, _ = ALIAS_ROOT.partition("#")
    catalog = XmlCatalogResolver(
        queried, documents={queried: catalog_xml(NEXT.format(f"{alias}?variant=2"))}
    )
    with pytest.raises(CatalogDefinitionError, match=escape(f"{queried} -> {queried}")):
        catalog.locate_uri("doc/input")


@pytest.mark.parametrize("base", ["https://[bad", "%GG"])
def test_invalid_xml_base_diagnostic_names_catalog_and_base(base):
    catalog = XmlCatalogResolver(
        ALIAS_ROOT, documents={ALIAS_ROOT: catalog_xml("", f'xml:base="{base}"')}
    )
    with pytest.raises(CatalogDefinitionError, match=escape(f"catalog {ROOT_URI}")) as caught:
        catalog.locate_uri("doc/input")
    assert repr(base) in str(caught.value)
