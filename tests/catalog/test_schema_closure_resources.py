"""Every declared schema-closure resource reaches planning, locks, and bundles."""

from __future__ import annotations

import json
from hashlib import sha256
from io import StringIO
from types import SimpleNamespace

import pytest
from tests.test_remote_policy import FakeTransport, Resolver, response

from pyxsd.catalog import (
    BundleError,
    Catalog,
    CatalogLock,
    CatalogLockError,
    CatalogResourcePolicy,
    FetchMode,
    FileCatalogSource,
    ResourceCache,
    ResourceUnavailable,
    VerifiedResourceStore,
    build_bundle,
    import_bundle,
    resolve_formula,
)
from pyxsd.catalog.formulas import formula_closure
from pyxsd.catalog.preflight import FormulaPreflight
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData

ORIGIN = "https://example.invalid"
MAIN_XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
  targetNamespace="urn:demo:bar" xmlns:bar="urn:demo:bar" elementFormDefault="qualified">
  <xs:include schemaLocation="include.xsd"/>
  <xs:element name="bar">
    <xs:complexType><xs:sequence><xs:element ref="bar:item"/></xs:sequence></xs:complexType>
  </xs:element>
</xs:schema>
"""
INCLUDE_XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
  targetNamespace="urn:demo:bar" xmlns:bar="urn:demo:bar">
  <xs:element name="item" type="xs:string"/>
</xs:schema>
"""
STYLESHEET = b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform"/>\n'
VALID_XML = "<bar xmlns='urn:demo:bar'><item>x</item></bar>"
INVALID_XML = "<bar xmlns='urn:demo:bar'><other/></bar>"
# ``main.xsd`` reaches ``include.xsd`` through its relative schemaLocation.
FILES = {"main-xsd": "main.xsd", "include-xsd": "include.xsd", "stylesheet": "style.xsl"}
BYTES = {"main-xsd": MAIN_XSD, "include-xsd": INCLUDE_XSD, "stylesheet": STYLESHEET}
URLS = {name: f"{ORIGIN}/closure/{file}" for name, file in FILES.items()}


def ref(kind, name):
    return f"catalog:demo/{kind}/{name}@1"


MAIN = ref("resource", "main-xsd")
INCLUDE = ref("resource", "include-xsd")
STYLESHEET_ID = ref("resource", "stylesheet")
SCHEMA = ref("schema", "split-schema")
FORMULA = ref("formula", "split-formula")
PLAIN_FORMULA = ref("formula", "plain-formula")
DIRECT = ref("transform", "split-direct")
ALL_RESOURCES = sorted({MAIN, INCLUDE, STYLESHEET_ID})


def manifest_text():
    return f"""
catalog_version = 1
manifest_id = "closure/demo"
namespace = "demo"
manifest_revision = "1"

# The closure member is reached through a manifest alias.
[aliases]
"resource/included" = "{INCLUDE}"

[resources.main-xsd]
revision = "1"
url = "{URLS["main-xsd"]}"
sha256 = "{sha256(MAIN_XSD).hexdigest()}"
media_type = "application/xml"

[resources.include-xsd]
revision = "1"
url = "{URLS["include-xsd"]}"
sha256 = "{sha256(INCLUDE_XSD).hexdigest()}"
media_type = "application/xml"

[resources.stylesheet]
revision = "1"
url = "{URLS["stylesheet"]}"
sha256 = "{sha256(STYLESHEET).hexdigest()}"
media_type = "application/xslt+xml"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["bar"]

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[formats.plain-out]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.plain+xml"

[schemas.split-schema]
revision = "1"
language = "xsd"
resource = "resource/main-xsd@1"
closure = ["resource/main-xsd@1", "resource/included"]
namespaces = ["urn:demo:bar"]
acquisition = {{ origins = ["{ORIGIN}"], max_response_bytes = 1048576 }}

[profiles.split-profile]
revision = "1"
source_format = "format/bar-xml@1"
actions = [
  {{ id = "check-bar", kind = "validate", schema = "schema/split-schema@1" }},
  {{ id = "bind-bar", kind = "bind", from = "check-bar", name = "bar" }},
]
bindings = ["bar"]

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert"]

[transforms.split-direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-values"]
settings = {{ stylesheet = "resource/stylesheet@1" }}

[transforms.plain-edge]
revision = "1"
input = "format/bar-xml@1"
output = "format/plain-out@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.split-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/split-profile@1"
required_bindings = ["bar"]
guarantees = ["keeps-values"]

[formulas.plain-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/plain-out@1"
"""


def build_scene(tmp_path, *, omit=()):
    path = tmp_path / "closure.toml"
    path.write_text(manifest_text(), encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(path)])
    transport = FakeTransport(
        {url: response(url, data) for url, data in zip(URLS.values(), BYTES.values(), strict=True)}
    )
    remote = RemoteResourcePolicy(
        transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN]
    )
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    for name, data in BYTES.items():
        if name in omit:
            continue
        record = catalog.get(ref("resource", name))
        store.put(record, ResourceData(URLS[name], data), provenance=record.provenance)
    return SimpleNamespace(
        catalog=catalog,
        transport=transport,
        store=store,
        on_demand=CatalogResourcePolicy(
            catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND
        ),
        offline=CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.OFFLINE),
    )


def available(context):
    return ProviderProbe(
        context.provider_id, True, frozenset({"convert"}), "Demo runtime", "2.1", {}, None
    )


def providers(catalog):
    registry = ProviderRegistry(catalog=catalog, entry_points=lambda: ())

    class Adapter:
        probe = staticmethod(available)
        supports_transport = staticmethod(lambda transport, policy, context=None: True)
        transform = staticmethod(lambda *args, **kwargs: pytest.fail("preflight ran a transform"))

    for record in catalog.records.values():
        if record.id.kind.value == "provider":
            registry.register(record, Adapter)
    return registry


def cache_object(store, data):
    return store.cache._object_path(sha256(data).hexdigest())


# -- formula closure, locks, and bundles ------------------------------------------


def test_closure_lock_and_bundle_carry_every_closure_resource(tmp_path):
    scene = build_scene(tmp_path)
    resolved = resolve_formula(scene.catalog, FORMULA)
    closure = formula_closure(resolved, transforms=(DIRECT,))
    assert [str(record.id) for record in closure.resources] == ALL_RESOURCES

    lock = CatalogLock.create(scene.catalog, FORMULA, transforms=(DIRECT,))
    document = json.loads(lock.to_json())
    assert sorted(document["resources"]) == ALL_RESOURCES
    assert CatalogLock.from_json(lock.to_json()).verify(scene.catalog) == ()
    # A lock that drops a closure member no longer matches the selection.
    del document["resources"][INCLUDE]
    with pytest.raises(CatalogLockError, match="now requires the resource " + INCLUDE):
        CatalogLock.from_json(json.dumps(document)).verify(scene.catalog)
    # Refreshing keeps every closure member and needs a view for each of them.
    verified = tuple(
        scene.store.cached(scene.catalog.get(identity), authorize=lambda record, origins: None)
        for identity in ALL_RESOURCES
    )
    assert all(view is not None for view in verified)
    refreshed = lock.update(scene.catalog, resources=verified)
    assert sorted(json.loads(refreshed.lock.to_json())["resources"]) == ALL_RESOURCES
    assert refreshed.lock.verify(scene.catalog) == ()
    without_include = tuple(view for view in verified if str(view.record_id) != INCLUDE)
    with pytest.raises(ValueError, match="needs the current resolution of the resource " + INCLUDE):
        lock.update(scene.catalog, resources=without_include)

    destination = tmp_path / "closure.tar.zst"
    index = build_bundle(
        resolved, scene.store, destination, catalog=scene.catalog, transforms=(DIRECT,)
    )
    assert [item.resource_id for item in index.resources] == ALL_RESOURCES
    members = {name: sha256(data).hexdigest() for name, data in BYTES.items()}
    assert {item.member for item in index.resources} == {
        f"objects/{digest}" for digest in members.values()
    }

    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "import"))
    report = import_bundle(destination, catalog=scene.catalog, store=fresh, lock=lock)
    assert report.imported == tuple(ALL_RESOURCES)
    assert report.existing == ()
    assert import_bundle(destination, catalog=scene.catalog, store=fresh, lock=lock).existing == (
        tuple(ALL_RESOURCES)
    )
    # The imported closure compiles and parses offline without any request.
    imported = CatalogResourcePolicy(
        scene.catalog, scene.offline.policy, store=fresh, fetch_mode=FetchMode.OFFLINE
    )
    schema = scene.catalog.schema_source(SCHEMA, resource_policy=imported).compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert schema.parse(StringIO(INVALID_XML)).report.has_errors
    assert scene.transport.requests == []


def test_missing_closure_resource_blocks_bundle_build_and_lock_resolution(tmp_path):
    scene = build_scene(tmp_path, omit={"include-xsd"})
    resolved = resolve_formula(scene.catalog, FORMULA)
    destination = tmp_path / "closure.tar.zst"
    with pytest.raises(BundleError, match="pyxsd catalog fetch " + INCLUDE):
        build_bundle(
            resolved, scene.store, destination, catalog=scene.catalog, transforms=(DIRECT,)
        )
    assert not destination.exists()

    lock = CatalogLock.create(scene.catalog, FORMULA, transforms=(DIRECT,))
    with pytest.raises(ResourceUnavailable, match="not in the verified cache"):
        lock.resolve(scene.catalog, policy=scene.offline)
    assert scene.transport.requests == []

    # Explicit acquisition is the only step that uses the network.
    views = scene.catalog.fetch([INCLUDE], scene.store, scene.on_demand)
    assert [str(view.record_id) for view in views] == [INCLUDE]
    assert scene.transport.requests == [URLS["include-xsd"]]
    assert [
        str(view.record_id) for view in lock.resolve(scene.catalog, policy=scene.offline).resources
    ] == (ALL_RESOURCES)
    assert scene.transport.requests == [URLS["include-xsd"]]


# -- offline schema compilation ----------------------------------------------------


def test_offline_compile_fails_closed_until_the_closure_is_fetched(tmp_path):
    scene = build_scene(tmp_path, omit={"include-xsd"})
    source = scene.catalog.schema_source(SCHEMA, resource_policy=scene.offline)
    assert [str(record.id) for record in source.closure] == [MAIN, INCLUDE]
    with pytest.raises(ResourceUnavailable, match="not in the verified cache"):
        source.compile()
    assert scene.transport.requests == []

    # Explicit acquisition through the source reuses the cached entry member and
    # retrieves only the missing closure member, in declared order.
    explicit = scene.catalog.schema_source(
        SCHEMA, cache_root=tmp_path / "cache", remote_policy=scene.offline.policy
    )
    assert [str(view.record_id) for view in explicit.fetch()] == [MAIN, INCLUDE]
    assert scene.transport.requests == [URLS["include-xsd"]]
    compiled = source.compile()
    assert not compiled.parse(StringIO(VALID_XML)).report.has_errors
    assert scene.transport.requests == [URLS["include-xsd"]]


# -- preflight ----------------------------------------------------------------------


def test_preflight_blocks_only_routes_that_depend_on_the_missing_closure_resource(tmp_path):
    scene = build_scene(tmp_path, omit={"include-xsd"})
    preflight = FormulaPreflight(
        scene.catalog,
        scene.store,
        providers=providers(scene.catalog),
        policy=scene.offline,
        platform="linux",
        environment={},
    )
    described = preflight.describe(FORMULA)
    assert [route.state for route in described.routes] == ["declared"]
    report = preflight.check(FORMULA)
    assert [route.state for route in report.routes] == ["blocked"]
    instructions = [item.command for item in report.routes[0].instructions]
    assert any(
        f"resource {INCLUDE}:" in command and "fetch it explicitly" in command
        for command in instructions
    )
    # An independent formula without the validating profile keeps its route.
    assert [route.state for route in preflight.check(PLAIN_FORMULA).routes] == ["available"]
    assert scene.transport.requests == []

    scene.catalog.fetch([INCLUDE], scene.store, scene.on_demand)
    assert [route.state for route in preflight.check(FORMULA).routes] == ["available"]
    assert preflight.check(FORMULA).routes[0].instructions == ()
    requests = list(scene.transport.requests)
    assert requests == [URLS["include-xsd"]]
    # A corrupt closure member is reported instead of silently compiling.
    cache_object(scene.store, INCLUDE_XSD).write_bytes(b"corrupt")
    damaged = preflight.check(FORMULA)
    assert [route.state for route in damaged.routes] == ["blocked"]
    assert any("SHA-256" in item.command for item in damaged.routes[0].instructions)
    assert scene.transport.requests == requests
