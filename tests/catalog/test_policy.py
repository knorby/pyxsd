import zipfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from tests.test_remote_policy import (
    FINAL,
    MID,
    OTHER,
    ROOT,
    ROOT_DOC,
    SIMPLE_DOC,
    TYPES,
    TYPES_DOC,
    FakeTransport,
    Resolver,
    response,
)
from tests.test_remote_policy import (
    _no_real_network as _no_real_network,
)

import pyxsd
import pyxsd.remote as remote_module
from pyxsd.catalog import (
    Catalog,
    CatalogDefinitionError,
    CatalogResourcePolicy,
    CatalogSettings,
    FetchMode,
    FileCatalogSource,
    PackageCatalogSource,
    ResourceCache,
    ResourceLimits,
    ResourceUnavailable,
    ResourceVerificationError,
    VerifiedResourceStore,
)
from pyxsd.catalog import fetch as fetch_module
from pyxsd.namespaces import NamespaceContext
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy, RemoteTransportError
from pyxsd.resource_policy import ResourceData, ResourcePolicyError, new_validation_report
from pyxsd.validation import ValidationReport

XSD = SIMPLE_DOC.encode()
REF = "catalog:demo/resource/root@1"
SECOND = "catalog:demo/resource/second@1"
SCHEMA = "catalog:demo/schema/root@1"


def entry(name, *, url=None, path=None, content=XSD, extra=""):
    location = f"url = {url!r}" if url is not None else f"path = {path!r}"
    return (
        f'[resources.{name}]\nrevision = "1"\n{location}\n'
        f'sha256 = "{sha256(content).hexdigest()}"\nmedia_type = "text/xml"\n{extra}\n'
    )


def load_catalog(tmp_path, *entries, settings=None):
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "policy/catalog"\n'
        'namespace = "demo"\nmanifest_revision = "1"\n' + "".join(entries),
        encoding="utf-8",
    )
    return Catalog.load([FileCatalogSource(manifest)], settings=settings)


class Transport(FakeTransport):
    def __init__(self, responses):
        super().__init__(responses)
        self.limits = []

    def fetch(self, url, *, limits):
        self.limits.append(limits)
        return super().fetch(url, limits=limits)


class CustomPolicy:
    def __init__(self, result=XSD):
        self.result = result
        self.reads = []
        self.parses = []

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        if isinstance(self.result, Exception):
            raise self.result
        return ResourceData("custom:document", self.result)

    def parse(self, data, context):
        self.parses.append((data, context))
        return RemoteResourcePolicy().parse(data, context)


class BothOverrides(RemoteResourcePolicy):
    def __init__(self, *, skip_inherited=False, **kwargs):
        super().__init__(**kwargs)
        self.skip_inherited = skip_inherited
        self.authorizations = []
        self.reads = []

    def authorize(self, source, *, base, purpose):
        self.authorizations.append((source, base, purpose))
        if self.skip_inherited:
            return source
        return super().authorize(source, base=base, purpose=purpose)

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        return super().read(source, base=base, purpose=purpose)


class ReadOverride(RemoteResourcePolicy):
    def read(self, source, *, base, purpose):
        return ResourceData("custom:read", XSD)


class Inherited(RemoteResourcePolicy):
    pass


class AuthorizeOverride(RemoteResourcePolicy):
    def authorize(self, source, *, base, purpose):
        return super().authorize(source, base=base, purpose=purpose)


class ReportPolicy(CustomPolicy):
    def __init__(self):
        super().__init__()
        self.reports = []

    def new_report(self):
        report = ValidationReport(max_issues=0)
        self.reports.append(report)
        return report


class RevocablePolicy(BothOverrides):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.allowed = True

    def authorize(self, source, *, base, purpose):
        if not self.allowed:
            raise ResourcePolicyError("revoked by mutable policy")
        return super().authorize(source, base=base, purpose=purpose)


class Locations:
    def __init__(self, uri=None, system=None):
        self.uri = uri
        self.system = system
        self.calls = []

    def resolve_uri(self, uri):
        self.calls.append(("uri", uri))
        return self.uri

    def resolve_system(self, system):
        self.calls.append(("system", system))
        return self.system


@pytest.fixture
def store(tmp_path):
    return VerifiedResourceStore(ResourceCache(tmp_path / "cache"))


@pytest.fixture
def catalog(tmp_path):
    return load_catalog(
        tmp_path,
        entry("root", url=ROOT),
        entry("second", url=TYPES),
        '[schemas.root]\nrevision = "1"\nlanguage = "xsd"\nresource = "resource/root@1"\n',
    )


def cached(store, catalog, ref=REF, *, final=ROOT, redirects=(), content=XSD):
    record = catalog.resolve(ref)
    return store.put(
        record,
        ResourceData(final, content),
        provenance=record.provenance,
        redirect_chain=redirects,
    )


def test_cached_remote_is_reauthorized_and_offline_miss_never_fetches(catalog, store):
    transport = Transport({})
    dns = Resolver()
    cached(store, catalog, final=OTHER)
    permitted = RemoteResourcePolicy(
        allowed_origins=["https://b.example"],
        transport=transport,
        resolver=dns,
    )
    allowed = CatalogResourcePolicy(catalog, permitted, store=store)
    assert allowed.read(ROOT, base=None, purpose="schema") == ResourceData(OTHER, XSD)
    denied = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=dns),
        store=store,
    )
    with pytest.raises(ResourcePolicyError, match=r"redirect .* cross-origin"):
        denied.read(ROOT, base=None, purpose="schema")
    with pytest.raises(ResourceUnavailable) as caught:
        allowed.read(TYPES, base=None, purpose="schema")
    assert transport.requests == dns.calls == []
    assert caught.value.remediation.summary == (
        f"the catalog resource {TYPES} is not in the verified cache; "
        "run Catalog.fetch to retrieve it deliberately"
    )


@pytest.mark.parametrize(
    ("purpose", "message"), [("schema-hint", "allow_remote_hints"), ("instance", "remote instance")]
)
def test_cached_schema_cannot_bypass_purpose(catalog, store, purpose, message):
    cached(store, catalog)
    policy = CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=store)
    with pytest.raises(ResourcePolicyError, match=message):
        policy.read(REF, base=None, purpose=purpose)


def test_file_record_cannot_pivot_from_remote_base(tmp_path, store):
    catalog = load_catalog(tmp_path, entry("root", path="missing.xsd"))
    remote = BothOverrides()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with pytest.raises(ResourcePolicyError) as caught:
        policy.read(REF, base=ROOT, purpose="schema")
    assert str(caught.value) == (
        f"the remote document '{ROOT}' cannot pivot to the local resource "
        "'https://a.example/missing.xsd'"
    )
    assert remote.authorizations == []


def test_p9_file_record_authorizes_the_resolved_path_before_reading(tmp_path, store):
    target = tmp_path / "target.xsd"
    target.write_bytes(XSD)
    (tmp_path / "link.xsd").symlink_to(target)
    catalog = load_catalog(tmp_path, entry("root", path="link.xsd"))
    remote = BothOverrides()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    assert policy.read(REF, base=None, purpose="schema") == ResourceData(str(target), XSD)
    assert remote.authorizations == [(str(target), None, "schema")]
    assert remote.reads == []


@pytest.mark.parametrize("factory", [CustomPolicy, BothOverrides])
def test_package_records_do_not_call_the_policy_for_a_path(tmp_path, store, monkeypatch, factory):
    anchor = f"_pyxsd_catalog_policy_package_{factory.__name__.lower()}"
    package = tmp_path / anchor
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "schema.xsd").write_bytes(XSD)
    load_catalog(package, entry("root", path="schema.xsd"))
    monkeypatch.syspath_prepend(str(tmp_path))
    catalog = Catalog.load([PackageCatalogSource(anchor)])
    record = catalog.resolve(REF)
    remote = factory()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    assert policy.read(REF, base=ROOT, purpose="schema") == ResourceData(
        f"package:{anchor}:schema.xsd", XSD
    )
    assert remote.reads == []
    if isinstance(remote, BothOverrides):
        assert remote.authorizations == []
    with pytest.raises(ValueError, match="local_path requires a file-backed record"):
        store.local_path(record, provenance=record.provenance)
    assert store.read_local(record, provenance=record.provenance, content=XSD).read_bytes() == XSD


@pytest.mark.parametrize("factory", [CustomPolicy, ReadOverride, AuthorizeOverride])
def test_unsupported_remote_shape_is_rejected_at_boundary(catalog, store, factory):
    cached(store, catalog)
    record = catalog.resolve(REF)
    store.cache._object_path(record.sha256).write_bytes(b"unverified")
    policy = CatalogResourcePolicy(catalog, factory(), store=store, fetch_mode=FetchMode.ON_DEMAND)
    with pytest.raises(TypeError, match=rf"authorize\(\).*{factory.__name__}"):
        policy.read(REF, base=None, purpose="schema")
    with pytest.raises(TypeError, match=factory.__name__):
        policy.read(SECOND, base=None, purpose="schema")


def test_catalog_miss_and_hit_honor_authorize_override_per_read(catalog, store):
    transport = Transport({ROOT: response(ROOT, XSD)})
    remote = BothOverrides(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    assert policy.read(REF, base=None, purpose="schema") == ResourceData(ROOT, XSD)
    # The miss authorizes the retrieval and the returned view rechecks its read.
    assert remote.authorizations == [(ROOT, None, "schema")] * 2
    assert policy.read(REF, base=None, purpose="schema") == ResourceData(ROOT, XSD)
    # The cached hit authorizes at issuance and again before the byte read.
    assert remote.authorizations == [(ROOT, None, "schema")] * 4
    assert remote.reads == []
    assert transport.requests == [ROOT]
    view = store.cached(catalog.resolve(REF), authorize=lambda *_: None)
    assert view.origins[0].chain == (ROOT, ROOT)
    assert remote.read(ROOT, base=None, purpose="schema").content == XSD
    assert remote.reads == [(ROOT, None, "schema")]


def test_custom_file_reads_are_verified_and_keep_resolved_identity(tmp_path, store):
    target = tmp_path / "target.xsd"
    (tmp_path / "link.xsd").symlink_to(target)
    catalog = load_catalog(tmp_path, entry("root", path="link.xsd"))
    remote = CustomPolicy()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    assert policy.read("custom.xml", base=None, purpose="instance").source_id == "custom:document"
    assert policy.read(REF, base=None, purpose="schema") == ResourceData(str(target), XSD)
    assert remote.reads[-1] == (str(target), None, "schema")
    remote.result = b"incorrect"
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        policy.read(REF, base=None, purpose="schema")
    remote.result = None
    with pytest.raises(TypeError, match="content must be bytes"):
        policy.read(REF, base=None, purpose="schema")
    error = ResourcePolicyError("custom refusal")
    remote.result = error
    with pytest.raises(ResourcePolicyError) as caught:
        policy.read(REF, base=None, purpose="schema")
    assert caught.value is error


def test_relative_file_source_identity_is_shared_by_read_and_fetch(tmp_path, store):
    target = tmp_path / "schema.xsd"
    target.write_bytes(XSD)
    catalog = load_catalog(tmp_path, entry("root", path="schema.xsd"))
    record = catalog.resolve(REF)
    direct = store.read_local(record, provenance=record.provenance)
    provided = store.read_local(record, provenance=record.provenance, content=XSD)
    remote = RemoteResourcePolicy(transport=Transport({}), resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    fetched = catalog.fetch([REF], store, policy)[0]
    assert policy.read(REF, base=None, purpose="schema") == ResourceData(str(target), XSD)
    for view in (direct, provided, fetched):
        assert view.source == str(target)
        assert view.base_directory == str(tmp_path)
        assert view.package is None
        assert view.digest == record.sha256
        assert view.record_id == record.id


@pytest.mark.parametrize("factory", [BothOverrides, CustomPolicy])
def test_escaping_file_symlink_is_rejected_before_policy(tmp_path, store, factory):
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    (manifests / "link.xsd").symlink_to(tmp_path / "target.xsd")
    catalog = load_catalog(manifests, entry("root", path="link.xsd"))
    remote = factory()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with pytest.raises(CatalogDefinitionError, match="escapes the manifest base"):
        policy.read(REF, base=None, purpose="schema")
    assert remote.reads == []
    if isinstance(remote, BothOverrides):
        assert remote.authorizations == []


def test_cached_compilations_claim_and_isolate_closures(tmp_path, store):
    root = ROOT_DOC.replace('schemaLocation="types.xsd"', f'schemaLocation="{MID}"').encode()
    middle = f'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:include schemaLocation="{TYPES}"/></xs:schema>'.encode()
    catalog = load_catalog(
        tmp_path,
        entry("root", url=ROOT, content=root),
        entry("middle", url=MID, content=middle),
        entry("second", url=TYPES, content=TYPES_DOC.encode()),
    )
    cached(store, catalog, content=root)
    cached(store, catalog, "catalog:demo/resource/middle@1", final=MID, content=middle)
    cached(store, catalog, SECOND, final=TYPES, content=TYPES_DOC.encode())
    remote = RemoteResourcePolicy(limits=RemoteLimits(resources=3))
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    for _ in range(2):
        schema = pyxsd.compile(REF, resource_policy=policy)
        assert schema is not None
    with policy._pyxsd_compilation_scope(root_read=True):
        policy.read(REF, base=None, purpose="schema")
        with pytest.raises(ResourcePolicyError, match="anonymous resource"):
            policy.read(SECOND, base=None, purpose="schema")


@pytest.mark.parametrize("skip_inherited", [False, True])
def test_cached_chain_charges_only_final_even_if_already_admitted(catalog, store, skip_inherited):
    cached(store, catalog, final=OTHER, redirects=(MID,))
    cached(store, catalog, final=FINAL)
    cached(store, catalog, SECOND, final=TYPES)
    remote = BothOverrides(
        limits=RemoteLimits(resources=1),
        allowed_origins=["https://b.example"],
        skip_inherited=skip_inherited,
    )
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with policy._pyxsd_compilation_scope(root_read=True):
        assert policy.read(REF, base=None, purpose="schema").source_id == OTHER
        state = remote._closure_state.get()
        assert state.resources == {OTHER}
        assert state.depths == {OTHER: 0}
        assert state.root_origin == ("https", "b.example", 443)
        assert state.redirects == state.closure_bytes == 0
        policy.read(REF, base=ROOT, purpose="schema")
        assert state.resources == {OTHER}
        store.cache._object_path(catalog.resolve(SECOND).sha256).write_bytes(b"unverified")
        with pytest.raises(ResourcePolicyError, match="exceeds resources=1"):
            policy.read(SECOND, base=FINAL, purpose="schema")


def test_cached_root_origin_and_nonroot_depth_belong_to_final_urls(tmp_path, store):
    catalog = load_catalog(tmp_path, entry("root", url=ROOT), entry("second", url=OTHER))
    cached(store, catalog, final=OTHER, redirects=(MID,))
    final = "https://b.example/final.xsd"
    cached(store, catalog, SECOND, final=final)
    remote = RemoteResourcePolicy(allowed_origins=["https://b.example"])
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with policy._pyxsd_compilation_scope(root_read=True):
        assert policy.read(REF, base=None, purpose="schema").source_id == OTHER
        state = remote._closure_state.get()
        assert state.root_origin == ("https", "b.example", 443)
        assert policy.read(SECOND, base=OTHER, purpose="schema").source_id == final
        assert state.depths == {OTHER: 0, final: 1}


def test_cached_redirect_chain_fetched_on_demand_uses_one_resource(catalog, store):
    transport = Transport(
        {
            ROOT: response(ROOT, b"", status=302, headers={"Location": MID}),
            MID: response(MID, b"", status=302, headers={"Location": FINAL}),
            FINAL: response(FINAL, XSD),
        }
    )
    resolver = Resolver()
    remote = RemoteResourcePolicy(transport=transport, resolver=resolver)
    on_demand = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    assert on_demand.read(REF, base=None, purpose="schema") == ResourceData(FINAL, XSD)
    assert transport.requests == [ROOT, MID, FINAL]
    view = store.cached(catalog.resolve(REF), authorize=lambda *_: None)
    assert tuple(origin.chain for origin in view.origins) == ((ROOT, MID, FINAL),)
    transport.requests.clear()
    resolver.calls.clear()

    limited = RemoteResourcePolicy(
        transport=transport, resolver=resolver, limits=RemoteLimits(resources=1)
    )
    offline = CatalogResourcePolicy(catalog, limited, store=store)
    with offline._pyxsd_compilation_scope(root_read=True):
        closure = limited._closure_state.get()
        assert not closure.resources
        assert offline.read(REF, base=None, purpose="schema") == ResourceData(FINAL, XSD)
        assert closure.resources == {FINAL}
    assert transport.requests == resolver.calls == []


def test_two_cached_redirect_chains_share_one_admission(tmp_path, store):
    types = TYPES_DOC.encode()
    catalog = load_catalog(
        tmp_path, entry("root", url=ROOT), entry("second", url=TYPES, content=types)
    )
    cached(store, catalog, final=FINAL, redirects=(MID,))
    alternate = "https://a.example/second-final.xsd"
    view = cached(store, catalog, final=alternate, redirects=(FINAL,))
    assert tuple(origin.chain for origin in view.origins) == (
        (ROOT, MID, FINAL),
        (ROOT, FINAL, alternate),
    )
    cached(store, catalog, SECOND, final=TYPES, content=types)
    remote = RemoteResourcePolicy(
        transport=Transport({}), resolver=Resolver(), limits=RemoteLimits(resources=1)
    )
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with policy._pyxsd_compilation_scope(root_read=True):
        closure = remote._closure_state.get()
        assert not closure.resources
        assert policy.read(REF, base=None, purpose="schema") == ResourceData(FINAL, XSD)
        assert closure.resources == {FINAL}
        with pytest.raises(
            ResourcePolicyError, match="the remote schema closure exceeds resources=1"
        ):
            policy.read(SECOND, base=FINAL, purpose="schema")
        assert closure.resources == {FINAL}


def test_cross_origin_hop_in_second_cached_chain_is_refused_before_open(
    catalog, store, monkeypatch
):
    cached(store, catalog, final=FINAL, redirects=(MID,))
    view = cached(store, catalog, final=OTHER, redirects=(FINAL,))
    assert tuple(origin.chain for origin in view.origins) == (
        (ROOT, MID, FINAL),
        (ROOT, FINAL, OTHER),
    )
    object_path = store.cache._object_path(view.source_digest)
    original_open = Path.open

    def guard_open(path, *args, **kwargs):
        assert path != object_path, "opened cached resource before authorizing all chains"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard_open)
    transport = Transport({})
    resolver = Resolver()
    remote = RemoteResourcePolicy(
        transport=transport, resolver=resolver, limits=RemoteLimits(resources=1)
    )
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with policy._pyxsd_compilation_scope(root_read=True):
        with pytest.raises(ResourcePolicyError) as caught:
            policy.read(REF, base=None, purpose="schema")
        assert str(caught.value) == (
            f"the redirect to '{OTHER}' is cross-origin; add its origin to allowed_origins"
        )
        assert not remote._closure_state.get().resources
    assert transport.requests == resolver.calls == []


def test_catalog_policy_settings_scope_parse_and_argument_validation(tmp_path, catalog, store):
    remote = CustomPolicy()
    configured = load_catalog(tmp_path, settings=CatalogSettings(fetch_mode=FetchMode.ON_DEMAND))
    policy = CatalogResourcePolicy(configured, remote, store=store)
    assert policy.fetch_mode is FetchMode.ON_DEMAND
    assert not hasattr(policy, "__dict__")
    data = ResourceData(ROOT, XSD)
    context = NamespaceContext()
    assert policy.parse(data, context).tag.endswith("}schema")
    assert remote.parses == [(data, context)]
    assert type(new_validation_report(policy)) is type(new_validation_report(None))
    with pytest.raises(ValueError, match="unknown resource purpose"):
        policy.read("catalog:bad", base=None, purpose="bad")
    with pytest.raises(
        CatalogDefinitionError,
        match=f"policy reads require a resource record; {SCHEMA} is a schema",
    ):
        CatalogResourcePolicy(catalog, remote, store=store).read(
            SCHEMA, base=None, purpose="schema"
        )
    for args, kwargs, message in (
        ((None, remote), {"store": store}, "catalog"),
        ((catalog, object()), {"store": store}, "policy"),
        ((catalog, type("NoParse", (), {"read": remote.read})()), {"store": store}, "policy"),
        ((catalog, remote), {"store": None}, "store"),
        ((catalog, remote), {"store": store, "fetch_mode": "offline"}, "fetch_mode"),
        ((catalog, remote), {"store": store, "location_resolver": None}, None),
        ((catalog, remote), {"store": store, "location_resolver": object()}, "location_resolver"),
        (
            (catalog, remote),
            {
                "store": store,
                "location_resolver": type("NoSystem", (), {"resolve_uri": lambda *_: None})(),
            },
            "location_resolver",
        ),
    ):
        if message is None:
            assert CatalogResourcePolicy(*args, **kwargs).location_resolver is None
        else:
            with pytest.raises(TypeError, match=message):
                CatalogResourcePolicy(*args, **kwargs)


def test_non_catalog_sources_delegate_or_fail_offline(catalog, store):
    remote = CustomPolicy()
    locations = Locations(uri=OTHER)
    policy = CatalogResourcePolicy(catalog, remote, store=store, location_resolver=locations)
    policy.read("local.xml", base=None, purpose="instance")
    assert locations.calls == []
    with pytest.raises(ResourceUnavailable) as caught:
        policy.read(FINAL, base=None, purpose="schema")
    assert caught.value.remediation.summary == (
        f"{FINAL} is not a catalog resource; declare it in a manifest and run Catalog.fetch"
    )
    with pytest.raises(ResourceUnavailable, match=r"https://a\.example/undeclared\.xsd"):
        policy.read("undeclared.xsd", base=ROOT, purpose="schema")
    enabled = CatalogResourcePolicy(
        catalog,
        remote,
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
        location_resolver=locations,
    )
    enabled.read(FINAL, base=None, purpose="schema")
    assert remote.reads == [("local.xml", None, "instance"), (OTHER, None, "schema")]


def test_on_demand_relative_non_catalog_read_delegates_source_or_candidate(catalog, store):
    remote = CustomPolicy()
    locations = Locations()
    policy = CatalogResourcePolicy(
        catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND, location_resolver=locations
    )
    source = "undeclared.xsd"
    logical = "https://a.example/undeclared.xsd"
    assert policy.read(source, base=ROOT, purpose="text").source_id == "custom:document"
    locations.uri = OTHER
    assert policy.read(source, base=ROOT, purpose="text").source_id == "custom:document"
    assert remote.reads == [(source, ROOT, "text"), (OTHER, ROOT, "text")]
    assert locations.calls == [("uri", logical), ("system", logical), ("uri", logical)]


def test_offline_relative_import_reads_declared_record_after_base_resolution(tmp_path, store):
    types_doc = TYPES_DOC.encode()
    root_doc = ROOT_DOC.encode()
    catalog = load_catalog(
        tmp_path,
        entry("root", url=ROOT, content=root_doc),
        entry("second", url=TYPES, content=types_doc),
    )
    cached(store, catalog, content=root_doc)
    cached(store, catalog, SECOND, final=TYPES, content=types_doc)
    transport = FakeTransport({})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
    )
    assert policy.read("types.xsd", base=ROOT, purpose="schema") == ResourceData(TYPES, types_doc)
    assert pyxsd.compile(REF, resource_policy=policy) is not None
    with pytest.raises(ResourceUnavailable) as caught:
        policy.read("missing.xsd", base=ROOT, purpose="schema")
    assert caught.value.remediation.summary == (
        "https://a.example/missing.xsd is not a catalog resource; "
        "declare it in a manifest and run Catalog.fetch"
    )
    assert transport.requests == []


def test_offline_relative_import_keeps_cross_origin_denial(tmp_path, store):
    root_doc = ROOT_DOC.replace("types.xsd", "//b.example/types.xsd").encode()
    types_doc = TYPES_DOC.encode()
    catalog = load_catalog(
        tmp_path,
        entry("root", url=ROOT, content=root_doc),
        entry("second", url=OTHER, content=types_doc),
    )
    cached(store, catalog, content=root_doc)
    cached(store, catalog, SECOND, final=OTHER, content=types_doc)
    transport = FakeTransport({})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
    )
    with pytest.raises(ResourcePolicyError, match="cross-origin"):
        pyxsd.compile(REF, resource_policy=policy)
    assert transport.requests == []


def test_offline_relative_import_keeps_verification_denial(tmp_path, store):
    types_doc = TYPES_DOC.encode()
    root_doc = ROOT_DOC.encode()
    catalog = load_catalog(
        tmp_path,
        entry("root", url=ROOT, content=root_doc),
        entry("second", url=TYPES, content=types_doc),
    )
    cached(store, catalog, content=root_doc)
    cached(store, catalog, SECOND, final=TYPES, content=types_doc)
    record = catalog.resolve(SECOND)
    store.cache._object_path(record.sha256).write_bytes(b"tampered")
    transport = FakeTransport({})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
    )
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        pyxsd.compile(REF, resource_policy=policy)
    assert transport.requests == []


def test_offline_relative_candidate_reads_declared_record_without_recursion(catalog, store):
    cached(store, catalog, SECOND, final=TYPES)
    transport = FakeTransport({})
    locations = Locations(system="types.xsd")
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        location_resolver=locations,
    )
    location = "https://a.example/import.xsd"
    assert policy.read(location, base=None, purpose="schema") == ResourceData(TYPES, XSD)
    assert locations.calls[:2] == [("uri", location), ("system", location)]
    assert locations.calls.count(("uri", location)) == 1
    assert transport.requests == []


def test_offline_self_mapping_candidate_does_not_recurse(catalog, store):
    locations = Locations(uri=OTHER)
    transport = FakeTransport({})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        location_resolver=locations,
    )
    with pytest.raises(ResourceUnavailable) as caught:
        policy.read(OTHER, base=None, purpose="schema")
    assert caught.value.remediation.summary == (
        f"{OTHER} is not a catalog resource; declare it in a manifest and run Catalog.fetch"
    )
    assert locations.calls == [("uri", OTHER)]
    assert transport.requests == []


@pytest.mark.parametrize(("candidate", "requested"), [(None, ROOT), (MID, MID)])
def test_location_mapping_records_logical_url_and_fallback(catalog, store, candidate, requested):
    locations = Locations(system=candidate)
    transport = Transport({requested: response(requested, XSD)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(
        catalog,
        remote,
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
        location_resolver=locations,
    )
    assert policy.read(REF, base=None, purpose="schema").source_id == requested
    assert transport.requests == [requested]
    assert locations.calls == [("uri", ROOT), ("system", ROOT)]
    view = store.cached(catalog.resolve(REF), authorize=lambda *_: None)
    assert view.origins[0].chain == ((ROOT, ROOT) if requested == ROOT else (ROOT, MID, MID))


@pytest.mark.parametrize(("candidate", "error"), [(OTHER, ResourcePolicyError), (1, TypeError)])
def test_denied_or_invalid_candidate_never_requests(catalog, store, candidate, error):
    transport = Transport({})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
        location_resolver=Locations(uri=candidate),
    )
    with pytest.raises(error):
        policy.read(REF, base=None, purpose="schema")
    assert transport.requests == []


def test_duplicate_record_url_selects_the_first_id(tmp_path, store):
    catalog = load_catalog(
        tmp_path, entry("second", url=ROOT, content=b"other"), entry("root", url=ROOT)
    )
    cached(store, catalog)
    policy = CatalogResourcePolicy(catalog, Inherited(), store=store)
    assert policy.read(ROOT, base=None, purpose="schema").content == XSD


def test_cached_redirect_is_refused_after_origin_is_revoked(catalog, store):
    transport = Transport(
        {
            ROOT: response(ROOT, b"", status=302, headers={"Location": OTHER}),
            OTHER: response(OTHER, XSD),
        }
    )
    remote = RemoteResourcePolicy(
        allowed_origins=["https://b.example"], transport=transport, resolver=Resolver()
    )
    catalog.fetch([REF], store, remote)
    assert transport.requests == [ROOT, OTHER]
    transport.requests.clear()
    remote.allowed_origins = frozenset()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with pytest.raises(ResourcePolicyError, match=f"the redirect to '{OTHER}' is cross-origin"):
        policy.read(REF, base=None, purpose="schema")
    assert transport.requests == []


def test_issued_cached_view_rechecks_a_mutable_policy_on_every_read(catalog, store):
    cached(store, catalog)
    remote = RevocablePolicy()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    view = fetch_module._resolve_record(
        policy,
        catalog.resolve(REF),
        base=None,
        purpose="schema",
        refresh=False,
        allow_network=False,
    )
    assert view.read_bytes() == XSD
    remote.allowed = False
    with pytest.raises(ResourcePolicyError) as caught:
        view.read_bytes()
    assert str(caught.value) == "revoked by mutable policy"
    with pytest.raises(ResourcePolicyError) as caught, view.materialize():
        pytest.fail("materialized revoked cached bytes")
    assert str(caught.value) == "revoked by mutable policy"
    assert remote.reads == []


def test_fetched_miss_view_rechecks_a_mutable_policy_before_read(catalog, store):
    transport = Transport({ROOT: response(ROOT, XSD)})
    remote = RevocablePolicy(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    view = fetch_module._resolve_record(
        policy,
        catalog.resolve(REF),
        base=None,
        purpose="schema",
        refresh=False,
        allow_network=True,
    )
    assert view.read_bytes() == XSD
    assert transport.requests == [ROOT]
    remote.allowed = False
    with pytest.raises(ResourcePolicyError) as caught:
        view.read_bytes()
    assert str(caught.value) == "revoked by mutable policy"
    assert transport.requests == [ROOT]


def test_issued_cached_view_rechecks_the_recorded_depth_after_a_reset(catalog, store):
    cached(store, catalog, SECOND, final=TYPES)
    remote = RemoteResourcePolicy()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    assert remote.authorize(ROOT, base=None, purpose="schema") == ROOT
    assert remote.authorize(MID, base=ROOT, purpose="schema") == MID
    view = fetch_module._resolve_record(
        policy,
        catalog.resolve(SECOND),
        base=MID,
        purpose="schema",
        refresh=False,
        allow_network=False,
    )
    assert view.read_bytes() == XSD
    # A standalone root read from another caller resets the fallback closure.
    assert remote.authorize(ROOT, base=None, purpose="schema") == ROOT
    remote.limits = RemoteLimits(depth=1)
    with pytest.raises(ResourcePolicyError, match="exceeds depth=1"):
        view.read_bytes()


def test_issued_cached_view_rechecks_a_revoked_redirect_origin(catalog, store):
    transport = Transport(
        {
            ROOT: response(ROOT, b"", status=302, headers={"Location": OTHER}),
            OTHER: response(OTHER, XSD),
        }
    )
    remote = RemoteResourcePolicy(
        allowed_origins=["https://b.example"], transport=transport, resolver=Resolver()
    )
    catalog.fetch([REF], store, remote)
    assert transport.requests == [ROOT, OTHER]
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    view = fetch_module._resolve_record(
        policy,
        catalog.resolve(REF),
        base=None,
        purpose="schema",
        refresh=False,
        allow_network=False,
    )
    assert view.read_bytes() == XSD
    remote.allowed_origins = frozenset()
    with pytest.raises(ResourcePolicyError, match=f"the redirect to '{OTHER}' is cross-origin"):
        view.read_bytes()
    assert transport.requests == [ROOT, OTHER]


def test_cached_view_reads_do_not_double_debit_remote_budgets(catalog, store):
    cached(store, catalog, final=OTHER, redirects=(MID,))
    remote = RemoteResourcePolicy(
        limits=RemoteLimits(resources=1, redirects=1),
        allowed_origins=["https://b.example"],
    )
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    with policy._pyxsd_compilation_scope(root_read=True):
        view = fetch_module._resolve_record(
            policy,
            catalog.resolve(REF),
            base=None,
            purpose="schema",
            refresh=False,
            allow_network=False,
        )
        closure = remote._closure_state.get()
        assert closure.resources == {OTHER}
        assert view.read_bytes() == XSD
        assert view.read_bytes() == XSD
        assert closure.resources == {OTHER}
        assert closure.redirects == 0
        assert closure.depths == {OTHER: 0}


def test_policy_wrapper_delegates_the_optional_report_factory(catalog, store):
    remote = ReportPolicy()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    report = new_validation_report(policy)
    assert report is remote.reports[-1]
    report.add_error("first issue", code="test")
    assert len(report) == 0


def test_miss_reports_its_final_url_if_other_evidence_arrives_during_retrieval(catalog, store):
    class PublishingTransport(Transport):
        def fetch(self, url, *, limits):
            if url == ROOT:
                cached(store, catalog, final=MID)
            return super().fetch(url, limits=limits)

    transport = PublishingTransport(
        {
            ROOT: response(ROOT, b"", status=302, headers={"Location": FINAL}),
            FINAL: response(FINAL, XSD),
        }
    )
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    assert policy.read(REF, base=None, purpose="schema").source_id == FINAL
    assert policy.read(REF, base=None, purpose="schema").source_id == MID
    assert transport.requests == [ROOT, FINAL]


def test_catalog_retrieval_propagates_transport_failure_before_deadline(catalog, store):
    failure = RemoteTransportError("connection dropped")
    remote = RemoteResourcePolicy(transport=Transport({ROOT: failure}), resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    with pytest.raises(RemoteTransportError) as caught:
        policy.read(REF, base=None, purpose="schema")
    assert caught.value is failure


def test_catalog_retrieval_rejects_non_https_final_identity(catalog, store):
    class WrongFinal(RemoteResourcePolicy):
        def _fetch(self, url, *, depth, closure):
            _, content, later = super()._fetch(url, depth=depth, closure=closure)
            return "https://name@a.example/schema.xsd", content, later

    remote = WrongFinal(transport=Transport({ROOT: response(ROOT, XSD)}), resolver=Resolver())
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    with pytest.raises(ResourceVerificationError, match="valid absolute HTTPS URL"):
        policy.read(REF, base=None, purpose="schema")
    assert not store.cache._object_path(catalog.resolve(REF).sha256).exists()


@pytest.mark.parametrize(
    ("behavior", "field"),
    [("large", "source_bytes"), ("slow", "fetch_timeout"), ("error", "fetch_timeout")],
)
def test_catalog_retrieval_enforces_byte_and_time_limits(
    tmp_path, catalog, monkeypatch, behavior, field
):
    now = [10.0]
    monkeypatch.setattr(fetch_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(remote_module, "monotonic", lambda: now[0])

    class BoundedTransport(Transport):
        def fetch(self, url, *, limits):
            result = super().fetch(url, limits=limits)
            if behavior != "large":
                now[0] += 3
            if behavior == "error":
                raise OSError("slow connection")
            return result

    transport = BoundedTransport({ROOT: response(ROOT, XSD if behavior == "large" else b"short")})
    store = VerifiedResourceStore(
        ResourceCache(tmp_path / "cache"), ResourceLimits(source_bytes=8, fetch_timeout=2)
    )
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
    )
    with pytest.raises(ResourceVerificationError) as caught:
        policy.read(REF, base=None, purpose="schema")
    summary = caught.value.remediation.summary
    assert summary == (
        "the resource exceeds ResourceLimits.source_bytes"
        if field == "source_bytes"
        else "the retrieval exceeded ResourceLimits.fetch_timeout; raise the limit or check the connection"
    )
    assert (transport.limits[0].response_bytes, transport.limits[0].request_seconds) == (8, 2)
    if behavior == "error":
        assert isinstance(caught.value.__cause__, OSError)


def archive_bytes():
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("schema.xsd", XSD)
    return stream.getvalue()


def _archive_with_include():
    stream = BytesIO()
    main = (
        b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        b'<xs:include schemaLocation="b.xsd"/></xs:schema>'
    )
    included = (
        b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        b'<xs:element name="root" type="xs:string"/></xs:schema>'
    )
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("dir/main.xsd", main)
        archive.writestr("dir/b.xsd", included)
    return stream.getvalue(), main, included


def test_archive_member_relative_include_resolves_through_policy(tmp_path, store):
    from urllib.parse import urljoin

    content, main, included = _archive_with_include()
    catalog = load_catalog(
        tmp_path,
        entry("root", url=ROOT, content=content, extra='archive_entry = "dir/main.xsd"'),
    )
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=Transport({}), resolver=Resolver()),
        store=store,
    )
    selected_url = urljoin(ROOT, "dir/main.xsd")
    # Before the archive is cached, neither its selected member nor an
    # unrelated remote reference resolves through the archive.
    with pytest.raises(ResourceUnavailable):
        policy.read(selected_url, base=None, purpose="schema")
    with pytest.raises(ResourceUnavailable):
        policy.read("https://a.example/elsewhere.xsd", base=None, purpose="schema")

    cached(store, catalog, content=content)
    selected = policy.read(REF, base=None, purpose="schema")
    assert selected.content == main
    assert selected.source_id == f"{selected_url}#{REF}"

    # An object without origin metadata cannot be authorized offline, so
    # the bound sibling lookup falls through to the offline refusal.
    record = catalog.resolve(REF)
    metadata_path = store.cache._metadata_path(record.sha256)
    saved_metadata = metadata_path.read_bytes()
    metadata_path.unlink()
    with pytest.raises(ResourceUnavailable):
        policy.read("b.xsd", base=selected.source_id, purpose="schema")
    metadata_path.write_bytes(saved_metadata)

    sibling = policy.read("b.xsd", base=selected.source_id, purpose="schema")
    assert sibling.content == included
    assert sibling.source_id == f"{urljoin(ROOT, 'dir/b.xsd')}#{REF}"
    with pytest.raises(ResourceUnavailable):
        policy.read("https://a.example/elsewhere.xsd", base=None, purpose="schema")

    schema = pyxsd.compile(REF, resource_policy=policy)
    assert schema is not None


def test_zip_bytes_do_not_depend_on_wall_clock(monkeypatch):
    # Catalog digests are computed from _zip_bytes(members) and compared with a
    # second _zip_bytes(members) call later in the test. String arcnames would
    # stamp the current local time into each member, so a tick between calls
    # changes the archive SHA-256 without any member content changing.
    members, _ = _rng_zip_members()
    monkeypatch.setattr(zipfile.time, "time", lambda: 1_700_000_000.0)
    first = _zip_bytes(members)
    monkeypatch.setattr(zipfile.time, "time", lambda: 1_700_000_002.0)
    second = _zip_bytes(members)
    assert first == second


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, data in members.items():
            # Fixed ZipInfo metadata: identical members must produce identical
            # archive bytes, because catalog records pin the archive SHA-256.
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            archive.writestr(info, data)
    return stream.getvalue()


def test_archive_member_resolution_is_bound_to_the_including_archive(tmp_path, store):
    from urllib.parse import urljoin

    url_a = "https://a.example/zips/a.zip"
    url_b = "https://a.example/zips/dir/b.zip"
    main_a = (
        b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        b'<xs:include schemaLocation="x.xsd"/></xs:schema>'
    )
    content_a = b"archive-a-sibling"
    content_b = b"archive-b-sibling"
    zip_a = _zip_bytes({"dir/main.xsd": main_a, "dir/x.xsd": content_a})
    zip_b = _zip_bytes({"x.xsd": content_b})
    catalog = load_catalog(
        tmp_path,
        entry("root", url=url_a, content=zip_a, extra='archive_entry = "dir/main.xsd"'),
        entry("second", url=url_b, content=zip_b, extra='archive_entry = "x.xsd"'),
    )
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=Transport({}), resolver=Resolver()),
        store=store,
    )
    cached(store, catalog, content=zip_a)
    cached(store, catalog, ref=SECOND, final=url_b, content=zip_b)

    selected_a = policy.read(REF, base=None, purpose="schema")
    selected_b = policy.read(SECOND, base=None, purpose="schema")
    # The two archives collide on one candidate URL; fragments keep each
    # member bound to its own archive.
    assert selected_a.source_id == f"{urljoin(url_a, 'dir/main.xsd')}#{REF}"
    assert selected_b.source_id == f"{urljoin(url_b, 'x.xsd')}#{SECOND}"
    assert urljoin(url_a, "dir/x.xsd") == urljoin(url_b, "x.xsd")

    sibling = policy.read("x.xsd", base=selected_a.source_id, purpose="schema")
    assert sibling.content == content_a
    assert sibling.source_id == f"{urljoin(url_a, 'dir/x.xsd')}#{REF}"

    # A bare candidate URL (no including identity) binds nothing.
    with pytest.raises(ResourceUnavailable):
        policy.read(urljoin(url_a, "dir/x.xsd"), base=None, purpose="schema")
    with pytest.raises(ResourcePolicyError, match="pivot"):
        policy.read("x.xsd", base="catalog:demo/resource/missing@1#dir/main.xsd", purpose="schema")
    with pytest.raises(ResourceUnavailable):
        policy.read("x.xsd", base="https://a.example/zips/dir/main.xsd#garbage", purpose="schema")
    with pytest.raises(ResourceUnavailable):
        policy.read(
            "x.xsd", base=urljoin(url_a, "dir/main.xsd") + "#catalog:garbage", purpose="schema"
        )
    with pytest.raises(ResourceUnavailable):
        policy.read(
            "x.xsd",
            base=urljoin(url_a, "dir/main.xsd") + "#catalog:demo/format/root@1",
            purpose="schema",
        )

    # Missing sibling and archive-escaping references stay refused.
    with pytest.raises(ResourceUnavailable):
        policy.read("missing.xsd", base=selected_a.source_id, purpose="schema")
    with pytest.raises(ResourceUnavailable):
        policy.read("../../outside.xsd", base=selected_a.source_id, purpose="schema")

    # Corrupting the unrelated archive cannot break this archive's lookup:
    # it is never opened while resolving archive A's sibling.
    record_b = catalog.resolve(SECOND)
    object_path = store.cache.root / "objects" / "sha256" / record_b.sha256
    original_b = object_path.read_bytes()
    tampered = bytearray(original_b)
    tampered[len(tampered) // 2] ^= 0xFF
    object_path.write_bytes(bytes(tampered))
    try:
        again = policy.read("x.xsd", base=selected_a.source_id, purpose="schema")
        assert again.content == content_a
    finally:
        store.put(
            record_b,
            ResourceData(record_b.url, zip_b),
            provenance=record_b.provenance,
            refresh=True,
        )
    assert object_path.read_bytes() == original_b

    # Authorization runs through the bound archive with the including
    # member as parent: a policy whose authorize() denies refuses the
    # sibling even though the archive is cached and verified.
    class _DenyAuthorize(RemoteResourcePolicy):
        def authorize(self, source, *, base, purpose):
            raise ResourcePolicyError("fixture denied archive origin")

        def read(self, source, *, base, purpose):
            return super().read(source, base=base, purpose=purpose)

    denied = CatalogResourcePolicy(
        catalog,
        _DenyAuthorize(transport=Transport({}), resolver=Resolver()),
        store=store,
    )
    with pytest.raises(ResourcePolicyError, match="denied archive origin"):
        denied.read("x.xsd", base=selected_a.source_id, purpose="schema")


RNG_REF = "catalog:demo/resource/rng@1"
RNG_NS_URI = "http://relaxng.org/ns/structure/1.0"


def _rng_zip_members(include_leaf=True, xml_base_escapes=False):
    escape_base = ' xml:base="https://outside.example/schemas/"' if xml_base_escapes else ""
    main = (
        f'<grammar xmlns="{RNG_NS_URI}">'
        f'<include href="parts/one.rng"{escape_base}/>'
        '<include xml:base="nested/sub/" href="two.rng"/>'
        '<start><element name="drawing"><choice>'
        '<ref name="from-one"/><ref name="from-two"/>'
        '<externalRef xml:base="shared/" href="ext.rng"/>'
        "</choice></element></start></grammar>"
    ).encode("ascii")
    members = {
        "pkg/main.rng": main,
        "pkg/parts/one.rng": (
            f'<grammar xmlns="{RNG_NS_URI}">'
            '<include href="leaf.rng"/>'
            '<define name="from-one"><ref name="from-leaf"/></define></grammar>'
        ).encode("ascii"),
        "pkg/nested/sub/two.rng": (
            f'<grammar xmlns="{RNG_NS_URI}"><define name="from-two"><text/></define></grammar>'
        ).encode("ascii"),
        "pkg/shared/ext.rng": (
            f'<grammar xmlns="{RNG_NS_URI}"><start><text/></start></grammar>'
        ).encode("ascii"),
    }
    if include_leaf:
        members["pkg/parts/leaf.rng"] = (
            f'<grammar xmlns="{RNG_NS_URI}"><define name="from-leaf"><text/></define></grammar>'
        ).encode("ascii")
    return members, main


def _rng_catalog(
    tmp_path,
    store,
    *,
    archive_url,
    members,
    name="rng",
    extra_toml="",
):
    content = _zip_bytes(members)
    text = (
        f'catalog_version = 1\nmanifest_id = "policy/rng"\n'
        f'namespace = "demo"\nmanifest_revision = "1"\n'
        f'[resources.{name}]\nrevision = "1"\nurl = "{archive_url}"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\nbyte_size = {len(content)}\n'
        f'archive_entry = "pkg/main.rng"\nmedia_type = "application/zip"\n' + extra_toml
    )
    manifest = tmp_path / f"{name}-catalog.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(text, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    record = catalog.get(f"catalog:demo/resource/{name}@1")
    store.put(
        record,
        ResourceData(archive_url, content),
        provenance=record.provenance,
    )
    return catalog, record, content


def test_relaxng_archive_nested_includes_xml_base_externalref_offline(tmp_path, store):
    from urllib.parse import urljoin

    from pyxsd.catalog import CatalogId
    from pyxsd.pipeline import (
        ActionAdapterRegistry,
        DocumentProvenance,
        FormatRef,
        Pipeline,
        PipelineDocument,
        SourceRef,
        Validity,
    )
    from pyxsd.relaxng import RelaxNGSchema
    from pyxsd.xdm import XdmDocument

    archive_url = "https://a.example/zips/rng.zip"
    members, _ = _rng_zip_members()
    catalog, record, _ = _rng_catalog(tmp_path, store, archive_url=archive_url, members=members)

    # A second cached archive is corrupted after seeding: resolving archive A's
    # members must never open or index it.
    decoy_url = "https://b.example/zips/decoy.zip"
    decoy_members = dict(members)
    decoy_members["pkg/parts/leaf.rng"] = (
        b"<grammar xmlns='http://relaxng.org/ns/structure/1.0'><define name='decoy'><empty/></define></grammar>"
    )
    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    _, decoy_record, _ = _rng_catalog(
        decoy_dir, store, archive_url=decoy_url, members=decoy_members, name="decoy"
    )
    assert decoy_record.sha256 != record.sha256
    object_path = store.cache._object_path(decoy_record.sha256)
    object_path.write_bytes(b"corrupted decoy archive")

    transport = Transport({})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    selected = policy.read(RNG_REF, base=None, purpose="schema")
    assert selected.source_id == f"{urljoin(archive_url, 'pkg/main.rng')}#{RNG_REF}"
    with pytest.raises(ResourceUnavailable):
        policy.read(urljoin(archive_url, "pkg/parts/leaf.rng"), base=None, purpose="schema")

    # Direct RELAX NG compile through CatalogResourcePolicy (no wrapper).
    schema = RelaxNGSchema.compile(RNG_REF, resource_policy=policy)
    assert not schema.report.has_errors, [issue.message for issue in schema.report.issues]
    closure_names = {
        item.canonical_id.split("#", 1)[0].rsplit("/", 1)[-1] for item in schema.dependencies
    }
    assert {"main.rng", "one.rng", "leaf.rng", "two.rng", "ext.rng"} <= closure_names
    assert all(item.canonical_id.endswith(f"#{RNG_REF}") for item in schema.dependencies)
    instance = schema.parse(BytesIO(b"<drawing>hello</drawing>"))
    assert instance.is_valid, [issue.message for issue in instance.report.issues]
    assert transport.limits == []

    # Default pipeline ActionAdapterRegistry compiles the archive schema offline
    # with no custom rng schema factory or policy wrapper.
    pipe_extra = (
        '[schemas.rng]\nrevision = "1"\nlanguage = "rng"\n'
        'resource = "resource/rng@1"\n'
        '[formats.drawing]\nrevision = "1"\nrepresentation = "xdm-document"\n'
        'media_type = "application/xml"\n'
        '[profiles.rng-p]\nrevision = "1"\nsource_format = "format/drawing@1"\n'
        'actions = [{ id = "check", kind = "validate", schema = "schema/rng@1" }, '
        '{ id = "ok", kind = "gate", require = ["check"] }]\n'
    )
    pipe_dir = tmp_path / "pipeline"
    pipe_dir.mkdir()
    pipe_catalog, _, _ = _rng_catalog(
        pipe_dir,
        store,
        archive_url="https://a.example/zips/pipe.zip",
        members=members,
        extra_toml=pipe_extra,
    )
    pipe_store = VerifiedResourceStore(ResourceCache(tmp_path / "pipe-cache"))
    pipe_rec = pipe_catalog.get(record.id)
    pipe_store.put(
        pipe_rec,
        ResourceData("https://a.example/zips/pipe.zip", _zip_bytes(members)),
        provenance=pipe_rec.provenance,
    )
    pipe_policy = CatalogResourcePolicy(
        pipe_catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=pipe_store,
        fetch_mode=FetchMode.OFFLINE,
    )
    pipeline = Pipeline(
        catalog=pipe_catalog,
        actions=ActionAdapterRegistry(),
        resource_policy=pipe_policy,
    )
    fmt = FormatRef(
        "application/xml",
        catalog_id="catalog:demo/format/drawing@1",
        representation="xdm-document",
    )
    doc = PipelineDocument(
        (XdmDocument.parse(b"<drawing>hello</drawing>"),),
        fmt,
        provenance=DocumentProvenance(SourceRef("drawing.xml")),
    )
    plan = pipeline.compile(CatalogId.parse("catalog:demo/profile/rng-p@1"), document=doc)
    result = pipeline.run(plan, doc)
    assert result.validity is Validity.VALID
    assert result.actions["check"].validity is Validity.VALID
    assert transport.limits == []
    assert policy._pyxsd_dependency_base("https://a.example/plain.rng") is None
    assert policy._pyxsd_dependency_base(RNG_REF) is None


def test_relaxng_archive_missing_and_escaping_members_fail_closed_offline(tmp_path, store):
    from pyxsd.relaxng import RelaxNGSchema

    transport = Transport({})
    archive_url = "https://a.example/zips/missing.zip"
    members, _ = _rng_zip_members(include_leaf=False)
    cat_missing, _, _ = _rng_catalog(
        tmp_path, store, archive_url=archive_url, members=members, name="missing"
    )
    policy_missing = CatalogResourcePolicy(
        cat_missing,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    with pytest.raises(ResourceUnavailable):
        RelaxNGSchema.compile("catalog:demo/resource/missing@1", resource_policy=policy_missing)
    assert transport.limits == []

    escape_url = "https://a.example/zips/escape.zip"
    esc_members, _ = _rng_zip_members(xml_base_escapes=True)
    cat_esc, _, _ = _rng_catalog(
        tmp_path, store, archive_url=escape_url, members=esc_members, name="escape"
    )
    policy_esc = CatalogResourcePolicy(
        cat_esc,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    with pytest.raises(ResourceUnavailable):
        RelaxNGSchema.compile("catalog:demo/resource/escape@1", resource_policy=policy_esc)
    assert transport.limits == []
