"""NVDL resource-policy hardening through the effective catalog composition.

Every catalog scenario here compiles a real NVDL program through
``pyxsd.nvdl.compile`` with a real ``Catalog`` and ``VerifiedResourceStore``.
The store is populated under an allowing remote policy (or directly through
``store.put`` with recorded origin evidence); denial scenarios then compile
through a *new* denying ``CatalogResourcePolicy`` over the same store, the
composition the loader builds internally.  Assertions instrument the real
transport, the address resolver, and the underlying remote policy's
``read()``/``authorize()`` calls: a chain-aware denial must happen through
the D3 chain authorizer with zero transport, zero DNS, zero underlying
fetches, and no cached content-byte read (proved by corrupting the cached
object, which would fail digest verification if it were read first).
"""

from __future__ import annotations

import io
from hashlib import sha256
from pathlib import Path

import pytest

import pyxsd.nvdl as nvdl
from pyxsd.catalog import (
    Catalog,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.namespaces import parse_with_namespaces
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
ROOT_URL = "https://a.example/root.xsd"
FINAL_URL = "https://b.example/real/root.xsd"
TYPES_URL = "https://a.example/types.xsd"

XSD_ROOT_ITEM = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root"><xs:complexType>'
    '<xs:sequence><xs:element name="item" type="xs:string"/></xs:sequence>'
    "</xs:complexType></xs:element></xs:schema>"
)
XSD_WITH_INCLUDE = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:include schemaLocation="types.xsd"/>'
    '<xs:element name="root" type="Number"/></xs:schema>'
)
XSD_TYPES = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:simpleType name="Number">'
    '<xs:restriction base="xs:int"/></xs:simpleType></xs:schema>'
)


def script_for(ref: str) -> bytes:
    text = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        f'<anyNamespace match="elements"><validate schema="{ref}" useMode="m"/></anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    return text.encode()


def compile_script(text: bytes, **kwargs):
    return nvdl.compile(io.BytesIO(text), **kwargs)


class DictPolicy:
    """A serving policy with per-source denial and recorded calls."""

    def __init__(self, resources: dict[str, bytes], *, denied: tuple[str, ...] = ()) -> None:
        self.resources = dict(resources)
        self.denied = denied
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        if any(fragment in source for fragment in self.denied):
            raise ResourcePolicyError(f"denied by test policy: {source}")
        try:
            content = self.resources[source]
        except KeyError as exc:
            raise ResourcePolicyError(f"unknown test resource {source!r}") from exc
        return ResourceData(source, content)

    def parse(self, data, context):
        return parse_with_namespaces(
            io.BytesIO(data.content),
            context,
            policy=XmlParserPolicy.strict(),
            limits=XmlLimits(max_bytes=1_000_000, max_depth=64),
        )


class FakeTransport:
    """A transport that can serve prepared responses and records requests."""

    def __init__(self, responses: dict[str, bytes] | None = None) -> None:
        self.responses = dict(responses or {})
        self.requests: list[str] = []

    def fetch(self, url, *, limits):
        self.requests.append(url)
        from pyxsd.remote import RemoteResponse

        return RemoteResponse(url, 200, {}, self.responses[url])


class FakeResolver:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host, port):
        self.calls.append((host, port))
        return ["93.184.216.34"]


class RevocableRemotePolicy(RemoteResourcePolicy):
    """Remote policy whose authorization can be revoked after population.

    Both ``authorize`` and ``read`` are overridden as a pair, which is the
    shape the catalog fetch layer recognizes as compatible; the loader must
    keep using the chain authorizer built from them, never a bare call.
    """

    def __init__(self, transport, resolver, **kwargs) -> None:
        super().__init__(transport=transport, resolver=resolver, **kwargs)
        self.allowed = True
        self.authorizations: list[tuple[str, str | None, str]] = []
        self.reads: list[tuple[str, str | None, str]] = []

    def authorize(self, source, *, base, purpose):
        self.authorizations.append((source, base, purpose))
        if not self.allowed:
            raise ResourcePolicyError("revoked by test policy")
        return super().authorize(source, base=base, purpose=purpose)

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        return super().read(source, base=base, purpose=purpose)


def remote_catalog(tmp_path: Path, content: bytes = XSD_ROOT_ITEM.encode()):
    """A one-record remote catalog plus an empty verified store."""
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "nvdl/test_nvdl_policy/1"\nnamespace = "demo"\nmanifest_revision = "1"\n'
        "[resources.root]\n"
        'revision = "1"\n'
        f'url = "{ROOT_URL}"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\n'
        'media_type = "text/xml"\n',
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.resolve("catalog:demo/resource/root@1")
    return catalog, store, record


def populate_redirected(store, record, content: bytes = XSD_ROOT_ITEM.encode()) -> None:
    """Cache *content* as retrieved from ROOT redirecting to FINAL_URL."""
    store.put(
        record,
        ResourceData(FINAL_URL, content),
        provenance=record.provenance,
    )


# -- direct (non-catalog) reference and transitive denials -----------------------


def test_denied_referenced_schema_is_operational_and_input_resources_do_not_weaken_it():
    # The serving policy's resource table *contains* the schema bytes; a
    # denying decision must win over that availability.
    policy = DictPolicy({"root.xsd": XSD_ROOT_ITEM.encode()}, denied=("root.xsd",))
    with pytest.raises(ResourcePolicyError) as caught:
        compile_script(script_for("root.xsd"), resource_policy=policy)
    assert "root.xsd" in str(caught.value)
    assert policy.reads == [("root.xsd", None, "schema")]


def test_denied_transitive_include_is_operational_with_attempted_chain():
    policy = DictPolicy(
        {"root.xsd": XSD_WITH_INCLUDE.encode(), "types.xsd": XSD_TYPES.encode()},
        denied=("types.xsd",),
    )
    with pytest.raises(ResourcePolicyError) as caught:
        compile_script(script_for("root.xsd"), resource_policy=policy)
    assert "types.xsd" in str(caught.value)
    sources = [source for source, _base, _purpose in policy.reads]
    assert sources[0] == "root.xsd"
    assert any("types.xsd" in source for source in sources[1:])
    assert all(purpose == "schema" for _s, _b, purpose in policy.reads)


def test_transitive_include_allowed_through_same_policy_compiles():
    # Control for the denial test: the identical composition allows the
    # transitive read, so the denial above is the policy decision, not a
    # broken include path.
    policy = DictPolicy({"root.xsd": XSD_WITH_INCLUDE.encode(), "types.xsd": XSD_TYPES.encode()})
    program = compile_script(script_for("root.xsd"), resource_policy=policy)
    assert program.schema_closure[0].language == "xsd"
    assert any("types.xsd" in source for source, _b, _p in policy.reads)


# -- catalog cached-record denials through the composed policy -------------------


def test_catalog_cached_record_chain_denial_uses_origin_evidence(tmp_path):
    catalog, store, record = remote_catalog(tmp_path)
    populate_redirected(store, record)

    transport = FakeTransport({ROOT_URL: XSD_ROOT_ITEM.encode()})
    # An allowing policy for the recorded redirect origin populates nothing
    # new: the cached record serves the compile offline.
    allowed = RevocableRemotePolicy(
        transport, FakeResolver(), allowed_origins=("https://b.example",)
    )
    program = compile_script(
        script_for("catalog:demo/resource/root@1"),
        resource_policy=allowed,
        catalog=catalog,
        resource_store=store,
    )
    assert program.schema_closure[0].location == "catalog:demo/resource/root@1"
    assert transport.requests == []
    assert allowed.reads == []
    assert allowed.authorizations

    # A bare authorize(ROOT_URL) would succeed here; only the chain-aware
    # authorizer sees the recorded redirect to the cross-origin FINAL_URL.
    # The transport could serve ROOT_URL, yet it must stay untouched.
    denied = RevocableRemotePolicy(transport, FakeResolver())
    with pytest.raises(ResourcePolicyError) as caught:
        compile_script(
            script_for("catalog:demo/resource/root@1"),
            resource_policy=denied,
            catalog=catalog,
            resource_store=store,
        )
    assert FINAL_URL in str(caught.value)
    assert "cross-origin" in str(caught.value)
    assert transport.requests == []
    assert denied.reads == []
    assert denied.authorizations[0][0] == ROOT_URL


def test_catalog_cached_denial_reads_no_content_bytes(tmp_path):
    catalog, store, record = remote_catalog(tmp_path)
    populate_redirected(store, record)
    # Corrupt the cached object: any content read before authorization
    # would surface as a digest verification failure instead of the denial.
    store.cache._object_path(record.sha256).write_bytes(b"corrupt-content")

    transport = FakeTransport()
    policy = RevocableRemotePolicy(
        transport, FakeResolver(), allowed_origins=("https://b.example",)
    )
    policy.allowed = False
    with pytest.raises(ResourcePolicyError, match="revoked"):
        compile_script(
            script_for("catalog:demo/resource/root@1"),
            resource_policy=policy,
            catalog=catalog,
            resource_store=store,
        )
    assert transport.requests == []
    assert policy.reads == []


def test_catalog_cached_record_reauthorized_on_every_later_compile(tmp_path):
    catalog, store, record = remote_catalog(tmp_path)
    populate_redirected(store, record)

    transport = FakeTransport()
    resolver = FakeResolver()
    policy = RevocableRemotePolicy(transport, resolver, allowed_origins=("https://b.example",))
    first = compile_script(
        script_for("catalog:demo/resource/root@1"),
        resource_policy=policy,
        catalog=catalog,
        resource_store=store,
    )
    assert transport.requests == []
    assert policy.reads == []

    policy.allowed = False
    transport.requests.clear()
    resolver.calls.clear()
    policy.authorizations.clear()
    with pytest.raises(ResourcePolicyError, match="revoked"):
        compile_script(
            script_for("catalog:demo/resource/root@1"),
            resource_policy=policy,
            catalog=catalog,
            resource_store=store,
        )
    assert transport.requests == []
    assert resolver.calls == []
    assert policy.reads == []
    assert policy.authorizations  # chain authorization ran before any content
    assert first.schema_closure[0].digest == record.sha256
