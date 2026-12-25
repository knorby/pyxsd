import pytest
from tests.catalog.test_policy import (
    REF,
    SCHEMA,
    SECOND,
    XSD,
    CustomPolicy,
    Locations,
    Transport,
    archive_bytes,
    entry,
    load_catalog,
)
from tests.catalog.test_policy import (
    _no_real_network as _no_real_network,
)
from tests.catalog.test_policy import (
    catalog as catalog,
)
from tests.catalog.test_policy import (
    store as store,
)
from tests.test_remote_policy import FINAL, MID, ROOT, TYPES, Resolver, response

from pyxsd.catalog import (
    CatalogDefinitionError,
    CatalogResourcePolicy,
    FetchMode,
    ResourceCache,
    ResourceFetcher,
    ResourceLimits,
    ResourceUnavailable,
    ResourceVerificationError,
    VerifiedResourceStore,
)
from pyxsd.remote import RemoteResourcePolicy


def test_bulk_fetch_verifies_and_second_offline_run_uses_cache(catalog, store):
    transport = Transport({ROOT: response(ROOT, XSD), TYPES: response(TYPES, XSD)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    result = catalog.fetch(iter((SECOND, REF, SECOND)), store, policy)
    assert [str(view.record_id) for view in result] == [SECOND, REF, SECOND]
    assert [view.read_bytes() for view in result] == [XSD, XSD, XSD]
    assert transport.requests == [TYPES, ROOT]
    transport.requests.clear()
    assert policy.read(REF, base=None, purpose="schema").content == XSD
    assert catalog.fetch([REF], store, policy)[0].read_bytes() == XSD
    assert transport.requests == []


def test_bulk_fetch_reads_standalone_even_with_an_active_compilation(catalog, store):
    transport = Transport({ROOT: response(ROOT, XSD), TYPES: response(TYPES, XSD)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    with remote.compilation(root_read=False):
        closure = remote._closure_state.get()
        views = catalog.fetch([REF, SECOND], store, remote)
        assert [view.source for view in views] == [ROOT, TYPES]
        assert remote._closure_state.get() is closure
        assert not closure.resources
    assert transport.requests == [ROOT, TYPES]


def test_on_demand_tracks_mapped_redirects_and_final_identity(catalog, store):
    hop = "https://a.example/hop.xsd"
    transport = Transport(
        {
            MID: response(MID, b"redirect", status=302, headers={"Location": hop}),
            hop: response(hop, b"", status=302, headers={"Location": FINAL}),
            FINAL: response(FINAL, XSD),
        }
    )
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(
        catalog,
        remote,
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
        location_resolver=Locations(uri=MID),
    )
    for _ in range(2):
        assert policy.read(REF, base=None, purpose="schema").source_id == FINAL
    assert transport.requests == [MID, hop, FINAL]
    view = catalog.fetch([REF], store, policy)[0]
    assert view.origins[0].chain == (ROOT, MID, hop, FINAL)
    assert view.origins[0].source_id == catalog.resolve(REF).provenance.source_id
    assert view.final_url == FINAL
    assert policy.read(REF, base=None, purpose="schema").source_id == view.final_url
    remaining = store.limits.source_bytes - len(b"redirect")
    assert transport.limits[1].response_bytes == min(remote.limits.response_bytes, remaining)


BUDGET_CONTENT = b"abcd"
REDIRECT_BODY = b"123456"


def budget_transport():
    return Transport(
        {
            ROOT: response(ROOT, REDIRECT_BODY, status=302, headers={"Location": MID}),
            MID: response(MID, BUDGET_CONTENT),
        }
    )


def assert_nothing_published(store, catalog):
    record = catalog.resolve(REF)
    assert not (store.cache.root / "objects" / "sha256" / record.sha256).exists()
    assert not (store.cache.root / "metadata" / f"{record.sha256}.json").exists()


def test_on_demand_source_budget_rejects_the_aggregate_before_publication(tmp_path, store):
    catalog = load_catalog(tmp_path, entry("root", url=ROOT, content=BUDGET_CONTENT))
    transport = budget_transport()
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    limited = VerifiedResourceStore(store.cache, ResourceLimits(source_bytes=8))
    policy = CatalogResourcePolicy(catalog, remote, store=limited, fetch_mode=FetchMode.ON_DEMAND)
    with pytest.raises(ResourceVerificationError) as caught:
        policy.read(REF, base=None, purpose="schema")
    summary = "the resource exceeds ResourceLimits.source_bytes"
    assert str(caught.value) == summary
    assert caught.value.remediation.summary == summary
    assert caught.value.remediation.configuration_keys == ("source_bytes",)
    assert_nothing_published(limited, catalog)
    with pytest.raises(ResourceUnavailable):
        CatalogResourcePolicy(catalog, remote, store=limited).read(REF, base=None, purpose="schema")
    assert transport.requests == [ROOT, MID]


def test_bulk_fetch_source_budget_rejects_the_aggregate_before_publication(tmp_path, store):
    catalog = load_catalog(tmp_path, entry("root", url=ROOT, content=BUDGET_CONTENT))
    transport = budget_transport()
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    limited = VerifiedResourceStore(store.cache, ResourceLimits(source_bytes=8))
    policy = CatalogResourcePolicy(catalog, remote, store=limited, fetch_mode=FetchMode.ON_DEMAND)
    with pytest.raises(ResourceVerificationError) as caught:
        catalog.fetch([REF], limited, policy)
    assert caught.value.remediation.configuration_keys == ("source_bytes",)
    assert caught.value.remediation.summary == ("the resource exceeds ResourceLimits.source_bytes")
    assert_nothing_published(limited, catalog)
    assert transport.requests == [ROOT, MID]


def test_source_budget_that_exactly_fits_publishes_the_resource(tmp_path, store):
    catalog = load_catalog(tmp_path, entry("root", url=ROOT, content=BUDGET_CONTENT))
    transport = budget_transport()
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    limited = VerifiedResourceStore(store.cache, ResourceLimits(source_bytes=10))
    policy = CatalogResourcePolicy(catalog, remote, store=limited, fetch_mode=FetchMode.ON_DEMAND)
    assert policy.read(REF, base=None, purpose="schema").content == BUDGET_CONTENT
    record = catalog.resolve(REF)
    assert (limited.cache.root / "objects" / "sha256" / record.sha256).read_bytes() == (
        BUDGET_CONTENT
    )
    offline = CatalogResourcePolicy(catalog, remote, store=limited)
    assert offline.read(REF, base=None, purpose="schema").content == BUDGET_CONTENT
    assert transport.requests == [ROOT, MID]


def test_bulk_digest_failure_leaves_earlier_resource_cached(tmp_path, store):
    catalog = load_catalog(
        tmp_path, entry("root", url=ROOT), entry("second", url=TYPES, content=b"types")
    )
    transport = Transport({ROOT: response(ROOT, XSD), TYPES: response(TYPES, XSD)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        catalog.fetch([REF, SECOND], store, remote)
    assert not store.cache._object_path(catalog.resolve(SECOND).sha256).exists()
    assert store.cache._object_path(catalog.resolve(REF).sha256).read_bytes() == XSD


def test_refresh_rejects_changed_bytes_without_replacing_verified_object(catalog, store):
    transport = Transport({ROOT: response(ROOT, XSD)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    catalog.fetch([REF], store, remote)
    transport.responses[ROOT] = response(ROOT, b"changed")
    assert catalog.fetch([REF], store, remote)[0].read_bytes() == XSD
    assert transport.requests == [ROOT]
    with pytest.raises(ResourceVerificationError, match=REF):
        catalog.fetch([REF], store, remote, refresh=True)
    assert store.cache._object_path(catalog.resolve(REF).sha256).read_bytes() == XSD
    assert (
        CatalogResourcePolicy(catalog, remote, store=store)
        .read(REF, base=None, purpose="schema")
        .content
        == XSD
    )


def test_refresh_repairs_corrupt_object_and_accepts_unchanged_input(catalog, store):
    transport = Transport({ROOT: response(ROOT, XSD)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    original = catalog.fetch([REF], store, policy)[0]
    store.cache._object_path(original.source_digest).write_bytes(b"corrupt")
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        policy.read(REF, base=None, purpose="schema")
    for _ in range(2):
        refreshed = catalog.fetch([REF], store, policy, refresh=True)[0]
        assert refreshed.origins == original.origins
        assert (
            refreshed.read_bytes() == policy.read(REF, base=None, purpose="schema").content == XSD
        )
    assert transport.requests == [ROOT, ROOT, ROOT]


def test_refresh_replaces_redirect_evidence_and_reextracts_archive_member(tmp_path, store):
    content = archive_bytes()
    catalog = load_catalog(
        tmp_path,
        entry(
            "root",
            url=ROOT,
            content=content,
            extra='archive_entry = "schema.xsd"',
        ),
    )
    transport = Transport(
        {
            ROOT: response(ROOT, b"", status=302, headers={"Location": MID}),
            MID: response(MID, content),
            FINAL: response(FINAL, content),
        }
    )
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    original = catalog.fetch([REF], store, remote)[0]
    member = store.cache._member_path(original.source_digest, original.digest)
    member.write_bytes(b"corrupt")
    transport.responses[ROOT] = response(ROOT, b"", status=302, headers={"Location": FINAL})
    refreshed = catalog.fetch([REF], store, remote, refresh=True)[0]
    assert tuple(origin.chain for origin in refreshed.origins) == ((ROOT, FINAL),)
    assert refreshed.read_bytes() == member.read_bytes() == XSD


def test_fetcher_checks_arguments_before_resolving_or_retrieving(tmp_path, catalog, store):
    transport = Transport({})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with pytest.raises(TypeError, match="policy"):
        ResourceFetcher(remote)
    for refs in (REF, b"ref", 2):
        with pytest.raises(TypeError, match="refs"):
            catalog.fetch(refs, store, policy)
    with pytest.raises(TypeError, match="refresh"):
        catalog.fetch(["bad"], store, policy, refresh=1)
    with pytest.raises(TypeError, match="store"):
        catalog.fetch([REF], None, policy)
    other_catalog = load_catalog(tmp_path)
    with pytest.raises(ValueError, match="catalog"):
        other_catalog.fetch([REF], store, policy)
    other_store = VerifiedResourceStore(ResourceCache(tmp_path / "other"))
    with pytest.raises(ValueError, match="store"):
        catalog.fetch([REF], other_store, policy)
    with pytest.raises(
        CatalogDefinitionError,
        match=f"Catalog.fetch requires a resource record; {SCHEMA} is a schema",
    ):
        catalog.fetch([SCHEMA], store, policy)
    assert catalog.fetch([], store, policy) == ()
    assert transport.requests == []


@pytest.mark.parametrize("refresh", [False, True])
def test_bulk_fetch_checks_remote_boundary_but_allows_custom_local(tmp_path, store, refresh):
    catalog = load_catalog(tmp_path, entry("root", url=ROOT), entry("second", path="file.xsd"))
    custom = CustomPolicy()
    assert catalog.fetch([SECOND], store, custom, refresh=refresh)[0].read_bytes() == XSD
    with pytest.raises(TypeError, match="CustomPolicy"):
        catalog.fetch([REF], store, custom, refresh=refresh)


def test_schema_source_fetch_verifies_closure_order_and_reuses_cache(tmp_path):
    schema = (
        '[schemas.root]\nrevision = "1"\nlanguage = "xsd"\n'
        'resource = "resource/root@1"\n'
        'closure = ["resource/root@1", "resource/second@1"]\n'
        'acquisition = { origins = ["https://a.example"], max_response_bytes = 1048576 }\n'
    )
    catalog = load_catalog(tmp_path, entry("root", url=ROOT), entry("second", url=TYPES), schema)
    transport = Transport({ROOT: response(ROOT, XSD), TYPES: response(TYPES, XSD)})
    host = RemoteResourcePolicy(
        transport=transport, resolver=Resolver(), allowed_origins=["https://a.example"]
    )
    source = catalog.schema_source(SCHEMA, cache_root=tmp_path / "schema-cache", remote_policy=host)
    views = source.fetch()
    assert [str(view.record_id) for view in views] == [REF, SECOND]
    assert transport.requests == [ROOT, TYPES]
    source.fetch()
    assert transport.requests == [ROOT, TYPES]
    source.fetch(refresh=True)
    assert transport.requests == [ROOT, TYPES, ROOT, TYPES]
    schema_obj = source.compile()
    assert transport.requests == [ROOT, TYPES, ROOT, TYPES]
    assert not schema_obj.report.has_errors
