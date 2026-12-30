"""OASIS lookups name candidates; D3 reads and XML parsing stay policy-bound."""

from dataclasses import astuple
from io import BytesIO
from xml.etree import ElementTree as ET

import pytest
from tests.catalog.test_oasis import ROOT_URI
from tests.catalog.test_oasis_entries import catalog_xml
from tests.catalog.test_policy import entry, load_catalog
from tests.test_remote_policy import FakeTransport, Resolver

import pyxsd
from pyxsd.catalog import (
    Catalog,
    CatalogLock,
    CatalogResourcePolicy,
    FetchMode,
    ManifestOffer,
    ResourceCache,
    ResourceUnavailable,
    ResourceVerificationError,
    VerifiedResourceStore,
    XmlCatalog,
    XmlCatalogResolver,
)
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError

PUBLIC_ID = "-//EXAMPLE//DTD Demo//EN"
SYSTEM_ID = "https://original.invalid/demo.dtd"
DTD_REF = "catalog:demo/resource/dtd@1"
OASIS_REF = "catalog:demo/resource/oasis@1"
IMPORT_URL = "https://lookup.invalid/types.xsd"
ROOT_URL = "https://source.invalid/root.xsd"
TARGET_URL = "https://source.invalid/types.xsd"
TARGET_REF = "catalog:demo/resource/types@1"
TYPES_DOC = (
    b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:types">'
    b'<xs:simpleType name="Number"><xs:restriction base="xs:int"/></xs:simpleType>'
    b"</xs:schema>"
)
ROOT_DOC = (
    b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
    b'xmlns:t="urn:types" targetNamespace="urn:root">'
    b'<xs:import namespace="urn:types" schemaLocation="https://lookup.invalid/types.xsd"/>'
    b'<xs:element name="root" type="t:Number"/></xs:schema>'
)
DTD = b'<!ELEMENT root EMPTY><!ATTLIST root seen CDATA "loaded"><!ENTITY external "loaded">'
INSTANCE = f'<!DOCTYPE root PUBLIC "{PUBLIC_ID}" "{SYSTEM_ID}"><root>invalid</root>'.encode()
EXTERNAL_ENTITY = (
    f'<!DOCTYPE root [<!ENTITY external SYSTEM "{SYSTEM_ID}">]><root>&external;</root>'.encode()
)


class LocalManifest:
    overrides = ()

    def __init__(self, data, base_directory):
        self.offer = ManifestOffer(data, "demo.toml", base_directory=str(base_directory))

    def manifests(self):
        return (self.offer,)


@pytest.fixture
def local_catalog(tmp_path):
    content = catalog_xml(
        f'<public publicId="{PUBLIC_ID}" uri="{DTD_REF}"/>'
        f'<system systemId="{SYSTEM_ID}" uri="{DTD_REF}"/>'
    )
    (tmp_path / "oasis.xml").write_bytes(content)
    (tmp_path / "demo.dtd").write_bytes(DTD)
    manifest = (
        'catalog_version = 1\nmanifest_id = "oasis/policy"\n'
        'namespace = "demo"\nmanifest_revision = "1"\n'
        + entry("oasis", path="oasis.xml", content=content)
        + entry("dtd", path="demo.dtd", content=DTD)
        + '[formats.xml]\nrevision = "1"\nrepresentation = "xdm-document"\n'
        + '[profiles.demo]\nrevision = "1"\nsource_format = "format/xml@1"\nactions = []\n'
    )
    catalog = Catalog.load([LocalManifest(manifest.encode(), tmp_path)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    transport = FakeTransport({})
    policy = CatalogResourcePolicy(
        catalog, RemoteResourcePolicy(transport=transport, resolver=Resolver()), store=store
    )
    return policy, transport


def test_public_and_system_candidates_stay_portable_and_are_not_read_by_lookup(
    tmp_path, local_catalog
):
    policy, transport = local_catalog
    # Removing the candidate bytes makes any implicit read fail.
    (tmp_path / "demo.dtd").rename(tmp_path / "held.dtd")

    def load(uri):
        return policy.read(uri, base=None, purpose="schema").content

    resolver = XmlCatalogResolver(OASIS_REF, loader=load)
    public = resolver.locate_public(PUBLIC_ID)
    system = resolver.locate_system(SYSTEM_ID, public_id=PUBLIC_ID)
    assert public is not None and system is not None
    assert public.location == system.location == DTD_REF
    assert public.catalogs == system.catalogs == (OASIS_REF,)
    assert tuple(map(astuple, public.steps)) == (("public", OASIS_REF, PUBLIC_ID, DTD_REF),)
    assert tuple(map(astuple, system.steps)) == (("system", OASIS_REF, SYSTEM_ID, DTD_REF),)

    (tmp_path / "held.dtd").rename(tmp_path / "demo.dtd")
    (view,) = policy.catalog.fetch((public.location,), policy.store, policy)
    assert view.read_bytes() == DTD
    lock = CatalogLock.create(policy.catalog, "catalog:demo/profile/demo@1", resources=(view,))
    assert DTD_REF in lock.to_json()
    assert str(tmp_path) not in lock.to_json()
    assert transport.requests == []


@pytest.mark.parametrize("content", [INSTANCE, EXTERNAL_ENTITY])
def test_catalog_mapping_does_not_enable_dtds_in_strict_xml_policy(local_catalog, content):
    policy, transport = local_catalog
    resolver = XmlCatalogResolver(
        OASIS_REF, loader=lambda uri: policy.read(uri, base=None, purpose="schema").content
    )
    assert resolver.resolve_public(PUBLIC_ID) == resolver.resolve_system(SYSTEM_ID) == DTD_REF
    with pytest.raises(ResourcePolicyError, match="DOCTYPE"):
        policy.parse(ResourceData("document.xml", content), NamespaceContext())
    assert transport.requests == []


def test_default_parser_still_ignores_external_dtds_and_does_not_validate():
    root = parse_with_namespaces(BytesIO(INSTANCE), NamespaceContext())
    assert root.text == "invalid"
    assert "seen" not in root.attrib
    with pytest.raises(ET.ParseError, match="undefined entity"):
        parse_with_namespaces(BytesIO(EXTERNAL_ENTITY), NamespaceContext())


def _offline_oasis_policy(
    tmp_path,
    mapping_uri,
    *,
    target_url=TARGET_URL,
    tamper=False,
):
    catalog = load_catalog(
        tmp_path,
        entry("root", url=ROOT_URL, content=ROOT_DOC),
        entry("types", url=target_url, content=TYPES_DOC),
    )
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    for name, url, content in (
        ("root", ROOT_URL, ROOT_DOC),
        ("types", target_url, TYPES_DOC),
    ):
        record = catalog.get(f"catalog:demo/resource/{name}@1")
        store.put(record, ResourceData(url, content), provenance=record.provenance)
    if tamper:
        record = catalog.resolve(TARGET_REF)
        store.cache._object_path(record.sha256).write_bytes(b"tampered")
    resolver = XmlCatalogResolver(
        XmlCatalog.parse(
            catalog_xml(f'<uri name="{IMPORT_URL}" uri="{mapping_uri}"/>'),
            uri="https://source.invalid/catalog.xml",
        )
    )
    transport = FakeTransport({})
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
        location_resolver=resolver,
    )
    return policy, transport


@pytest.mark.parametrize("mapping_uri", [TARGET_REF, TARGET_URL])
def test_offline_oasis_mapping_reads_catalog_or_declared_candidate(tmp_path, mapping_uri):
    policy, transport = _offline_oasis_policy(tmp_path, mapping_uri)
    assert policy.read(IMPORT_URL, base=ROOT_URL, purpose="schema") == ResourceData(
        TARGET_URL, TYPES_DOC
    )
    assert pyxsd.compile("catalog:demo/resource/root@1", resource_policy=policy) is not None
    assert transport.requests == []


def test_offline_oasis_mapping_to_undeclared_url_still_fails(tmp_path):
    policy, transport = _offline_oasis_policy(tmp_path, "https://unknown.invalid/types.xsd")
    with pytest.raises(ResourceUnavailable) as caught:
        policy.read(IMPORT_URL, base=ROOT_URL, purpose="schema")
    assert caught.value.remediation.summary == (
        f"{IMPORT_URL} is not a catalog resource; declare it in a manifest and run Catalog.fetch"
    )
    assert transport.requests == []


def test_offline_oasis_candidate_keeps_cross_origin_denial(tmp_path):
    target = "https://other.invalid/types.xsd"
    policy, transport = _offline_oasis_policy(tmp_path, target, target_url=target)
    with pytest.raises(ResourcePolicyError, match="cross-origin"):
        pyxsd.compile("catalog:demo/resource/root@1", resource_policy=policy)
    assert transport.requests == []


@pytest.mark.parametrize("mapping_uri", [TARGET_REF, TARGET_URL])
def test_offline_oasis_candidate_keeps_verification_denial(tmp_path, mapping_uri):
    policy, transport = _offline_oasis_policy(tmp_path, mapping_uri, tamper=True)
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        pyxsd.compile("catalog:demo/resource/root@1", resource_policy=policy)
    assert transport.requests == []


@pytest.mark.parametrize(
    "entry_xml",
    [
        '<delegateURI uriStartString="https://lookup.invalid/" catalog="child.xml"/>',
        '<nextCatalog catalog="child.xml"/>',
    ],
)
def test_xml_base_origin_change_is_reauthorized_on_a_verified_cache_hit(tmp_path, entry_xml):
    origin = "https://other.invalid"
    child = f"{origin}/nested/child.xml"
    lookup = "https://lookup.invalid/doc.xml"
    target = f"{origin}/nested/result.xml"
    root_bytes = catalog_xml(f'<group xml:base="{origin}/nested/">{entry_xml}</group>')
    child_bytes = catalog_xml(f'<uri name="{lookup}" uri="result.xml"/>')
    catalog = load_catalog(
        tmp_path,
        entry("root", url=ROOT_URI, content=root_bytes),
        entry("child", url=child, content=child_bytes),
    )
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    for name, url, content in (("root", ROOT_URI, root_bytes), ("child", child, child_bytes)):
        record = catalog.get(f"catalog:demo/resource/{name}@1")
        store.put(record, ResourceData(url, content), provenance=record.provenance)
    transport = FakeTransport({})
    remote = RemoteResourcePolicy(
        allowed_origins=(origin,), transport=transport, resolver=Resolver()
    )
    policy = CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.OFFLINE)
    resolver = XmlCatalogResolver(
        ROOT_URI, loader=lambda uri: policy.read(uri, base=ROOT_URI, purpose="schema").content
    )
    result = resolver.locate_uri(lookup)
    assert result is not None
    assert result.location == target
    assert result.catalogs == (ROOT_URI, child)
    assert result.steps[0].target == result.steps[1].catalog == child
    remote.allowed_origins = frozenset()
    with pytest.raises(ResourcePolicyError, match="cross-origin"):
        resolver.resolve_uri(lookup)
    assert transport.requests == []
