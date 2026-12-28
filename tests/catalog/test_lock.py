"""Catalog lock serialization, verification, and offline resolution."""

import json
import platform
import sys
from dataclasses import FrozenInstanceError, dataclass, replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import MappingProxyType, ModuleType
from zipfile import ZIP_STORED, ZipFile, ZipInfo

import pytest
from tests.catalog.test_policy import BothOverrides, CustomPolicy
from tests.catalog.test_registry import entry_point
from tests.test_remote_policy import FINAL, ROOT, TYPES, FakeTransport, Resolver, response
from tests.test_remote_policy import _no_real_network as _no_real_network

from pyxsd.catalog import (
    ActionSpec,
    AddAction,
    Catalog,
    CatalogConflict,
    CatalogDefinitionError,
    CatalogId,
    CatalogIdentityError,
    CatalogLockError,
    CatalogRef,
    CatalogResourcePolicy,
    CatalogSettings,
    FetchMode,
    ManifestOffer,
    PackageCatalogSource,
    ProfileOverlay,
    ResourceCache,
    ResourceRecord,
    ResourceUnavailable,
    ResourceVerificationError,
    VerifiedResourceStore,
    resolve_formula,
)
from pyxsd.catalog.formulas import formula_closure
from pyxsd.catalog.lock import CatalogLock, LockChange, LockedResolution, LockUpdate, select_lock
from pyxsd.catalog.resources import ResolvedResource
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourcePolicyError

PROFILE = "catalog:demo/profile/locked@1"
ALIAS = "catalog:demo/schema/legacy"
SCHEMA = "catalog:demo/schema/direct@1"
DIRECT_ID = "catalog:demo/resource/direct@1"
ARCHIVE_ID = "catalog:demo/resource/archive@1"
ALIAS_POINTER = "/aliases/catalog:demo~1schema~1legacy"
DIRECT_POINTER = "/resources/catalog:demo~1resource~1direct@1"
ARCHIVE_POINTER = "/resources/catalog:demo~1resource~1archive@1"
DIRECT = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>\n'
MEMBER = DIRECT.replace(b"/>", b' targetNamespace="urn:member"/>')
DIRECT_SHA256 = "f8222ab439b02d31da1a9992da9bc5f82bee7b163678abb82c9836032666f494"
ARCHIVE_SHA256 = "64878d3be9b9b9342b5a293195e159c1957f3ec1124a0b63fc07757c4407dbaf"
MEMBER_SHA256 = "52ac52061e89189805c546520927044d967e6b238e5d90bed5e409b7a1b0ba10"
OTHER_SHA256 = "0" * 64
FIXTURE = Path(__file__).parent / "fixtures" / "lock-v1.json"
HEADER = (
    b'catalog_version = 1\nmanifest_id = "demo/lock"\nnamespace = "demo"\nmanifest_revision = "1"\n'
)
ALIAS_TABLE = b'[aliases]\n"schema/legacy" = "schema/direct@1"\n'
PROFILE_TABLE = b"""[profiles.locked]
revision = "1"
source_format = "format/locked@1"
actions = [
  { id = "first", kind = "validate", schema = "schema/direct@1" },
  { id = "second", kind = "validate", schema = "schema/direct@1" },
]
"""
SCHEMA_TABLE = b"""[schemas.direct]
revision = "1"
language = "xsd"
resource = "resource/direct@1"
namespaces = ["urn:demo"]
"""
MANIFEST = (
    HEADER
    + f"""
[resources.direct]
revision = "1"
url = "{ROOT}"
sha256 = "{DIRECT_SHA256}"
media_type = "text/xml"

[resources.archive]
revision = "1"
url = "{TYPES}"
sha256 = "{ARCHIVE_SHA256}"
media_type = "application/zip"
archive_entry = "member.xsd"
entry_sha256 = "{MEMBER_SHA256}"

[formats.locked]
revision = "1"
representation = "xdm-document"

""".encode()
    + SCHEMA_TABLE
    + ALIAS_TABLE
    + PROFILE_TABLE
)


def _zip_bytes():
    buffer = BytesIO()
    info = ZipInfo("member.xsd", date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    with ZipFile(buffer, "w", ZIP_STORED) as archive:
        archive.writestr(info, MEMBER)
    return buffer.getvalue()


ARCHIVE = _zip_bytes()


@dataclass
class _Source:
    offers: tuple[ManifestOffer, ...]
    overrides: tuple[str, ...] = ()

    def manifests(self):
        return iter(self.offers)


def _catalog(data=MANIFEST, *, source_id="lock.toml", extra=(), settings=None, **provenance):
    source = _Source((ManifestOffer(data, source_id, **provenance), *extra))
    return Catalog.load([source], settings=settings)


def _overlay(*, base=PROFILE, name="locked-extra", action="extra"):
    step = ActionSpec(action, "validate", {"schema": "schema/direct@1"})
    return ProfileOverlay(base, (AddAction(step),), overlay_id=name)


def _store(path):
    return VerifiedResourceStore(ResourceCache(path))


def _policy(catalog, store, transport, *, fetch_mode=FetchMode.OFFLINE):
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    return CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=fetch_mode)


def _fetch(catalog, store, transport=None):
    if transport is None:
        transport = FakeTransport({ROOT: response(ROOT, DIRECT), TYPES: response(TYPES, ARCHIVE)})
    return catalog.fetch((DIRECT_ID, ARCHIVE_ID), store, _policy(catalog, store, transport))


@pytest.fixture
def selection(tmp_path):
    catalog = _catalog()
    store = _store(tmp_path / "store")
    return catalog, store, _fetch(catalog, store)


def _fixture_text():
    return FIXTURE.read_bytes().decode("utf-8")


def test_fixture_matches_real_resolution_and_round_trips(selection):
    catalog, _, views = selection
    assert sha256(DIRECT).hexdigest() == DIRECT_SHA256
    assert sha256(ARCHIVE).hexdigest() == ARCHIVE_SHA256
    assert sha256(MEMBER).hexdigest() == MEMBER_SHA256
    lock = CatalogLock.create(
        catalog, PROFILE, aliases=[ALIAS], overlay=_overlay(), resources=views
    )
    text = _fixture_text()
    assert lock.to_json() == lock.to_json() == text
    for document in (text, text.encode(), bytearray(text.encode())):
        assert CatalogLock.from_json(document).to_json() == text
    equivalent = CatalogLock.create(
        catalog,
        catalog.get(PROFILE),
        aliases=iter((ALIAS, ALIAS)),
        overlay=_overlay(),
        resources=reversed(views),
    )
    assert lock == equivalent == CatalogLock.from_json(text)
    assert hash(lock) == hash(equivalent)
    assert lock != CatalogLock.create(catalog, CatalogRef.parse(PROFILE))
    with pytest.raises(FrozenInstanceError):
        lock._text = ""


def test_fixture_holds_only_lock_fields():
    def keys(value):
        if isinstance(value, dict):
            return set(value).union(*(keys(child) for child in value.values()))
        return set()

    text = _fixture_text()
    assert keys(json.loads(text)) == {
        "aliases",
        "lock_version",
        "manifests",
        "overlay",
        "plane",
        "profile",
        "records",
        "dependencies",
        "formula",
        "resource_refs",
        "transports",
        "transforms",
        "resources",
        ALIAS,
        "lock.toml",
        ARCHIVE_ID,
        DIRECT_ID,
        "distribution",
        "distribution_version",
        "entry_point",
        "manifest_id",
        "manifest_path",
        "manifest_revision",
        "sha256",
        "source_id",
        "overlay_id",
        "base_profile_id",
        "id",
        "manifest",
        "archive_entry",
        "member_sha256",
        "origins",
        "path",
        "url",
    }
    for forbidden in (
        "requirements",
        "incompatible_with",
        "settings",
        sys.executable,
        sys.version,
        platform.python_version(),
        "example-provider-distribution",
    ):
        assert forbidden not in text


def test_provider_records_and_environment_are_not_lock_inputs(monkeypatch):
    provider = b"""
[providers.extra]
revision = "1"
kind = "python"
distribution = "example-provider-distribution"
entry_point = "extra:provide"
capabilities = ["convert"]
"""
    catalog = _catalog(extra=(ManifestOffer(HEADER + provider, "provider.toml"),))
    monkeypatch.setenv("LOCK_TEST_ENV", "separate-environment")
    lock = CatalogLock.create(catalog, PROFILE)
    assert lock == CatalogLock.create(_catalog(), PROFILE)
    assert "separate-environment" not in lock.to_json()


@pytest.mark.parametrize(
    "document,pointer,message",
    [
        (b"\xff", "", "the lock document is not valid UTF-8"),
        ("{broken", "", "the lock document is not valid JSON:"),
        ("[]", "", "object"),
        ("NaN", "", "NaN"),
        ('{"value": Infinity}', "", "Infinity"),
        ('{"value": -Infinity}', "", "-Infinity"),
        (
            '{"nested":' + "[" * 10000 + "]" * 10000 + "}",
            "",
            "the lock document is nested too deeply",
        ),
        ('{"lock_version": 1, "lock_version": 1}', "", "lock_version"),
        ('{"manifests":{"a~/b":{}, "a~/b":{}}}', "/manifests/a~0~1b", "a~/b"),
        ('{"list":[{"x":0,"x":1}]}', "/list/0/x", "x"),
    ],
)
def test_invalid_json_reports_a_pointer(document, pointer, message):
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(document)
    assert caught.value.pointer == pointer
    assert message in str(caught.value)


_DELETE = object()


def _modified(text, path, value):
    document = json.loads(text)
    node = document
    for key in path[:-1]:
        node = node[key]
    if value is _DELETE:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return json.dumps(document)


@pytest.mark.parametrize(
    "path,value,pointer",
    [
        (("lock_version",), _DELETE, "/lock_version"),
        (("lock_version",), 3, "/lock_version"),
        (("lock_version",), "1", "/lock_version"),
        (("lock_version",), 1.0, "/lock_version"),
        (("lock_version",), True, "/lock_version"),
        (("unknown~/",), None, "/unknown~0~1"),
        (("plane",), _DELETE, "/plane"),
        (("plane",), "another.plane", "/plane"),
        (("profile",), [], "/profile"),
        (("profile", "unknown"), None, "/profile/unknown"),
        (("profile", "id"), _DELETE, "/profile/id"),
        (("profile", "id"), 1, "/profile/id"),
        (("profile", "id"), "profile/locked", "/profile/id"),
        (("profile", "id"), SCHEMA, "/profile/id"),
        (("profile", "manifest"), "  ", "/profile/manifest"),
        (("profile", "manifest"), "unlisted", "/profile/manifest"),
        (("aliases",), [], "/aliases"),
        (("aliases",), {"schema/legacy": SCHEMA}, "/aliases/schema~1legacy"),
        (("aliases",), {SCHEMA: SCHEMA}, "/aliases/catalog:demo~1schema~1direct@1"),
        (("aliases", ALIAS), "catalog:demo/schema/direct", ALIAS_POINTER),
        (("aliases", ALIAS), SCHEMA.replace(":demo/", ":other/"), ALIAS_POINTER),
        (("aliases", ALIAS), PROFILE, ALIAS_POINTER),
        (("manifests",), [], "/manifests"),
        (("manifests", "lock.toml"), [], "/manifests/lock.toml"),
        (("manifests", "lock.toml", "source_id"), None, "/manifests/lock.toml/source_id"),
        (("manifests", "lock.toml", "source_id"), " ", "/manifests/lock.toml/source_id"),
        (("manifests", "lock.toml", "source_id"), "other", "/manifests/lock.toml"),
        (("manifests", "lock.toml", "manifest_id"), _DELETE, "/manifests/lock.toml/manifest_id"),
        (("manifests", "lock.toml", "manifest_id"), "a/../b", "/manifests/lock.toml/manifest_id"),
        (("manifests", "lock.toml", "manifest_id"), 1, "/manifests/lock.toml/manifest_id"),
        (("manifests", "lock.toml", "entry_point"), 1, "/manifests/lock.toml/entry_point"),
        (("manifests", "lock.toml", "manifest_path"), 1, "/manifests/lock.toml/manifest_path"),
        (("manifests", "lock.toml", "distribution"), 1, "/manifests/lock.toml/distribution"),
        (
            ("manifests", "lock.toml", "distribution_version"),
            "",
            "/manifests/lock.toml/distribution_version",
        ),
        (
            ("manifests", "lock.toml", "manifest_revision"),
            "@",
            "/manifests/lock.toml/manifest_revision",
        ),
        (("manifests", "lock.toml", "sha256"), "A" * 64, "/manifests/lock.toml/sha256"),
        (("overlay",), [], "/overlay"),
        (("overlay", "overlay_id"), "@", "/overlay/overlay_id"),
        (("overlay", "base_profile_id"), PROFILE[:-1] + "2", "/overlay/base_profile_id"),
        (("overlay", "base_profile_id"), SCHEMA, "/overlay/base_profile_id"),
        (("overlay", "sha256"), 123, "/overlay/sha256"),
        (("resources",), [], "/resources"),
        (("resources", SCHEMA), {}, "/resources/catalog:demo~1schema~1direct@1"),
        (("resources", DIRECT_ID), [], DIRECT_POINTER),
        (("resources", DIRECT_ID, "url"), None, DIRECT_POINTER + "/url"),
        (("resources", DIRECT_ID, "path"), "also.xml", DIRECT_POINTER + "/path"),
        (("resources", DIRECT_ID, "url"), "file://remote", DIRECT_POINTER + "/url"),
        (("resources", DIRECT_ID, "url"), 1, DIRECT_POINTER + "/url"),
        (("resources", DIRECT_ID, "sha256"), "fake", DIRECT_POINTER + "/sha256"),
        (("resources", ARCHIVE_ID, "archive_entry"), "../bad", ARCHIVE_POINTER + "/archive_entry"),
        (("resources", ARCHIVE_ID, "archive_entry"), 1, ARCHIVE_POINTER + "/archive_entry"),
        (
            ("resources", DIRECT_ID, "member_sha256"),
            MEMBER_SHA256,
            DIRECT_POINTER + "/member_sha256",
        ),
        (("resources", ARCHIVE_ID, "member_sha256"), "x", ARCHIVE_POINTER + "/member_sha256"),
        (("resources", DIRECT_ID, "origins"), {}, DIRECT_POINTER + "/origins"),
        (("resources", DIRECT_ID, "origins"), ["url"], DIRECT_POINTER + "/origins/0"),
        (("resources", DIRECT_ID, "origins"), [[]], DIRECT_POINTER + "/origins/0"),
        (("resources", DIRECT_ID, "origins"), [[""]], DIRECT_POINTER + "/origins/0/0"),
        (("resources", DIRECT_ID, "origins"), [[None]], DIRECT_POINTER + "/origins/0/0"),
    ],
)
def test_invalid_wire_field_reports_its_pointer(path, value, pointer):
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(_modified(_fixture_text(), path, value))
    assert caught.value.pointer == pointer
    assert caught.value.message


def test_read_order_and_existing_validator_messages():
    text = _fixture_text()
    doc = json.loads(text)
    doc["lock_version"] = False
    doc["z"] = doc["a"] = None
    del doc["profile"]
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(json.dumps(doc))
    assert caught.value.pointer == "/lock_version"
    assert str(caught.value) == ("unsupported lock version False; this pyxsd reads lock version 1")
    doc["lock_version"] = 1
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(json.dumps(doc))
    assert caught.value.pointer == "/a"
    assert str(caught.value) == "unknown lock key 'a'"
    del doc["a"], doc["z"], doc["plane"]
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(json.dumps(doc))
    assert caught.value.pointer == "/plane"
    for path, value, message in [
        (("profile", "id"), "relative", "expected 'catalog:' prefix at position 0"),
        (
            ("profile", "id"),
            SCHEMA,
            f"the locked selection must be a profile; {SCHEMA!r} is a schema",
        ),
        (
            ("resources", SCHEMA),
            {},
            f"locked resources must be resource records; {SCHEMA!r} is a schema",
        ),
        (
            ("resources", DIRECT_ID, "url"),
            "http://a.example",
            "url must be a valid absolute HTTPS URL",
        ),
    ]:
        with pytest.raises(CatalogLockError) as caught:
            CatalogLock.from_json(_modified(text, path, value))
        assert message in str(caught.value)


def test_malformed_map_entries_report_the_sorted_first_pointer():
    cases = [
        (
            "aliases",
            {"catalog:demo/schema/zeta": 1, "catalog:demo/schema/alpha": 1},
            "/aliases/catalog:demo~1schema~1alpha",
        ),
        ("manifests", {"zzz": [], "aaa": []}, "/manifests/aaa"),
        (
            "resources",
            {
                "catalog:demo/resource/zeta@1": [],
                "catalog:demo/resource/alpha@1": [],
            },
            "/resources/catalog:demo~1resource~1alpha@1",
        ),
    ]
    for section, entries, pointer in cases:
        document = json.loads(_fixture_text())
        document[section].update(entries)
        with pytest.raises(CatalogLockError) as caught:
            CatalogLock.from_json(json.dumps(document))
        assert caught.value.pointer == pointer


def test_path_validation_reuses_record_rules():
    doc = json.loads(_fixture_text())
    resource = doc["resources"][DIRECT_ID]
    resource["url"] = None
    resource["origins"] = []
    for path in ("../local.xml", 123):
        resource["path"] = path
        with pytest.raises(CatalogLockError) as caught:
            CatalogLock.from_json(json.dumps(doc))
        assert caught.value.pointer == DIRECT_POINTER + "/path"
    resource["path"] = "déclaré.xml"
    lock = CatalogLock.from_json(json.dumps(doc))
    assert "déclaré.xml" in lock.to_json()


def test_factory_only_types_and_error_pointer():
    for constructor in (CatalogLock, LockedResolution, LockUpdate):
        with pytest.raises(TypeError):
            constructor()
    with pytest.raises(TypeError):
        CatalogLock.from_json(1)
    error = CatalogLockError("invalid")
    assert error.pointer is None and str(error) == "invalid"
    assert CatalogLockError("invalid", pointer="").pointer == ""
    with pytest.raises(TypeError, match="pointer"):
        CatalogLockError("invalid", pointer=1)


@pytest.mark.parametrize("name", ["aliases", "resources"])
@pytest.mark.parametrize("value", [1, "", b"", bytearray(), {}, [None]])
def test_create_checks_argument_types_before_lookup(name, value):
    with pytest.raises(TypeError, match=name):
        CatalogLock.create(_catalog(), "unknown", **{name: value})


@pytest.mark.parametrize("value", [[], "", 0, False, b"", bytearray()])
def test_create_validates_transports_mapping_even_when_falsy(value):
    catalog = _catalog()
    with pytest.raises(TypeError, match="transports"):
        CatalogLock.create(catalog, PROFILE, transports=value)
    with pytest.raises(TypeError, match="transports"):
        CatalogLock._record_selection(
            catalog, select_lock(catalog, PROFILE), (), None, (), transports=value
        )
    route = _catalog(ROUTE_MANIFEST)
    with pytest.raises(TypeError, match="transports"):
        CatalogLock.create(
            route,
            ROUTE_FORMULA,
            transforms=(ROUTE_EDGE_ONE,),
            transports=value,
        )


def test_type_errors_precede_definition_errors_in_argument_order():
    with pytest.raises(TypeError, match="catalog"):
        CatalogLock.create(None, "unknown", aliases=None, overlay=0, resources=None)
    with pytest.raises(TypeError, match="aliases"):
        CatalogLock.create(_catalog(), "unknown", aliases=[0], overlay=0, resources=None)
    with pytest.raises(TypeError, match="overlay"):
        CatalogLock.create(_catalog(), "unknown", overlay=0, resources=None)
    with pytest.raises(TypeError, match="ref"):
        CatalogLock.create(_catalog(), 1)

    class NotIterable:
        __iter__ = None

    with pytest.raises(TypeError, match="aliases"):
        CatalogLock.create(_catalog(), PROFILE, aliases=NotIterable())


def _view_with(view, **fields):
    """Change evidence to simulate a view from another record or resolution."""
    clone = object.__new__(type(view))
    for field in view.__dataclass_fields__:
        object.__setattr__(clone, field, fields.get(field, getattr(view, field)))
    return clone


def test_create_rejects_incompatible_or_missing_records(selection):
    catalog, _, (direct, member) = selection
    with pytest.raises(CatalogIdentityError):
        CatalogLock.create(catalog, "profile/locked")
    with pytest.raises(KeyError, match="locked@2"):
        CatalogLock.create(catalog, PROFILE[:-1] + "2")
    with pytest.raises(KeyError, match="locked@1"):
        CatalogLock.create(catalog, replace(catalog.get(PROFILE)))
    with pytest.raises(CatalogDefinitionError, match="requires a profile or formula record"):
        CatalogLock.create(catalog, SCHEMA)
    with pytest.raises(KeyError, match="schema/missing"):
        CatalogLock.create(catalog, PROFILE, aliases=["catalog:demo/schema/missing"])
    with pytest.raises(CatalogConflict, match="targets"):
        CatalogLock.create(catalog, PROFILE, overlay=_overlay(base=PROFILE[:-1] + "2"))
    with pytest.raises(KeyError, match="resource/missing"):
        CatalogLock.create(
            catalog,
            PROFILE,
            resources=[
                _view_with(
                    direct, record_id=CatalogId.parse(DIRECT_ID.replace("direct", "missing"))
                )
            ],
        )
    with pytest.raises(CatalogDefinitionError, match="requires a resource record"):
        CatalogLock.create(
            catalog, PROFILE, resources=[_view_with(direct, record_id=CatalogId.parse(PROFILE))]
        )
    with pytest.raises(CatalogConflict, match=f"{OTHER_SHA256}.*{DIRECT_SHA256}"):
        CatalogLock.create(
            catalog, PROFILE, resources=[_view_with(direct, source_digest=OTHER_SHA256)]
        )
    with pytest.raises(ValueError, match="has no catalog record"):
        CatalogLock.create(catalog, PROFILE, resources=[member.archive.read_member("member.xsd")])
    with pytest.raises(ValueError, match="given twice"):
        CatalogLock.create(catalog, PROFILE, resources=[direct, direct])


def test_manifest_identity_collision_rejected_and_equal_evidence_deduplicated():
    root = MANIFEST.replace(ALIAS_TABLE, b"")
    declarations = HEADER + ALIAS_TABLE
    with pytest.raises(
        CatalogConflict, match="the manifest identity 'x' denotes two different manifests"
    ):
        CatalogLock.create(
            _catalog(root, source_id="x", extra=(ManifestOffer(declarations, "x"),)),
            PROFILE,
            aliases=[ALIAS],
        )
    for offers, distribution, version in [
        (
            (
                ManifestOffer(declarations, "x", distribution_version="0.1.1"),
                ManifestOffer(declarations, "x"),
            ),
            None,
            None,
        ),
        (
            (
                ManifestOffer(declarations, "x", distribution="zeta"),
                ManifestOffer(declarations, "x", distribution="alpha", distribution_version="2"),
            ),
            "alpha",
            "2",
        ),
    ]:
        catalog = _catalog(root, extra=offers)
        lock = CatalogLock.create(catalog, PROFILE, aliases=[ALIAS])
        entry = json.loads(lock.to_json())["manifests"]["x"]
        assert entry["distribution"] == distribution
        assert entry["distribution_version"] == version
        assert lock.verify(_catalog(root, extra=offers[::-1])) == ()


def test_manifest_identity_collision_is_reported_by_verify():
    catalog = _catalog()
    lock = CatalogLock.create(catalog, PROFILE, aliases=[ALIAS])
    colliding = _catalog(MANIFEST, extra=(ManifestOffer(HEADER + ALIAS_TABLE, "lock.toml"),))
    with pytest.raises(CatalogConflict) as caught:
        lock.verify(colliding)
    assert str(caught.value) == "the manifest identity 'lock.toml' denotes two different manifests"
    assert not hasattr(caught.value, "pointer")


def _assert_mismatch(
    lock, catalog, pointer, *message_parts, overlay=None, resolves=True, resources=()
):
    text = lock.to_json()
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(catalog, overlay=overlay, resources=resources)
    assert caught.value.pointer == pointer
    for part in message_parts:
        assert part in caught.value.message
    if resolves:
        with pytest.raises(CatalogLockError) as resolved:
            lock.resolve(catalog, overlay=overlay)
        assert resolved.value.pointer == pointer
        assert resolved.value.message == caught.value.message
    assert lock.to_json() == text


@pytest.mark.parametrize(
    "old,new,pointer,parts",
    [
        (
            b'namespaces = ["urn:demo"]',
            b'namespaces = ["urn:changed"]',
            "/manifests/lock.toml/sha256",
            ("changed", "lock.toml"),
        ),
        (
            b'manifest_revision = "1"',
            b'manifest_revision = "2"',
            "/manifests/lock.toml/manifest_revision",
            ("lock.toml", "1", "2"),
        ),
        (
            PROFILE_TABLE,
            PROFILE_TABLE.replace(b'revision = "1"', b'revision = "2"'),
            "/profile/id",
            (PROFILE, "not in the catalog"),
        ),
        (PROFILE_TABLE, b"", "/profile/id", (PROFILE, "not in the catalog")),
        (ALIAS_TABLE, b"", ALIAS_POINTER, (ALIAS, "not in the catalog")),
        (ROOT.encode(), FINAL.encode(), DIRECT_POINTER + "/url", (DIRECT_ID, ROOT, FINAL)),
        (
            DIRECT_SHA256.encode(),
            OTHER_SHA256.encode(),
            DIRECT_POINTER + "/sha256",
            (DIRECT_ID, DIRECT_SHA256, OTHER_SHA256),
        ),
        (
            MEMBER_SHA256.encode(),
            OTHER_SHA256.encode(),
            ARCHIVE_POINTER + "/member_sha256",
            (ARCHIVE_ID, MEMBER_SHA256, OTHER_SHA256),
        ),
        (
            b"member.xsd",
            b"other.xsd",
            ARCHIVE_POINTER + "/archive_entry",
            (ARCHIVE_ID, "member.xsd", "other.xsd"),
        ),
    ],
)
def test_catalog_side_mutations_fail_closed(selection, old, new, pointer, parts):
    catalog, _, views = selection
    overlay = _overlay()
    lock = CatalogLock.create(catalog, PROFILE, aliases=[ALIAS], overlay=overlay, resources=views)
    changed = MANIFEST.replace(old, new)
    if pointer.endswith("/sha256") and pointer.startswith("/manifests"):
        parts = (*parts, sha256(MANIFEST).hexdigest(), sha256(changed).hexdigest())
    _assert_mismatch(lock, _catalog(changed), pointer, *parts, overlay=overlay)


def test_alias_change_precedes_manifest_digest_and_other_defects(selection):
    catalog, _, views = selection
    overlay = _overlay()
    lock = CatalogLock.create(catalog, PROFILE, aliases=[ALIAS], overlay=overlay, resources=views)
    other_schema = SCHEMA_TABLE.replace(b"schemas.direct", b"schemas.other")
    updated_alias = ALIAS_TABLE.replace(b"schema/direct@1", b"schema/other@1")
    data = MANIFEST.replace(ALIAS_TABLE, other_schema + updated_alias).replace(
        b'namespaces = ["urn:demo"]',
        b'namespaces = ["urn:changed"]',
    )
    _assert_mismatch(
        lock,
        _catalog(data),
        ALIAS_POINTER,
        ALIAS,
        SCHEMA,
        SCHEMA.replace("direct", "other"),
        overlay=overlay,
    )
    _assert_mismatch(lock, _catalog(data.replace(PROFILE_TABLE, b"")), "/profile/id", PROFILE)
    changed_resource = _catalog(MANIFEST.replace(ROOT.encode(), FINAL.encode()))
    _assert_mismatch(lock, changed_resource, "/overlay", "pass that overlay")
    _assert_mismatch(lock, changed_resource, DIRECT_POINTER + "/url", ROOT, FINAL, overlay=overlay)


def test_overlay_mismatches_are_specific():
    catalog = _catalog()
    original = _overlay()
    lock = CatalogLock.create(catalog, PROFILE, overlay=original)
    updated = _overlay(action="another")
    _assert_mismatch(lock, catalog, "/overlay", "locked-extra", "pass that overlay")
    _assert_mismatch(
        lock,
        catalog,
        "/overlay/overlay_id",
        "locked-extra",
        "other",
        overlay=_overlay(name="other"),
    )
    _assert_mismatch(
        lock,
        catalog,
        "/overlay/base_profile_id",
        PROFILE,
        PROFILE[:-1] + "2",
        overlay=_overlay(base=PROFILE[:-1] + "2"),
    )
    _assert_mismatch(
        lock,
        catalog,
        "/overlay/sha256",
        "locked-extra",
        original.sha256,
        updated.sha256,
        overlay=updated,
    )
    empty = CatalogLock.create(catalog, PROFILE)
    _assert_mismatch(
        empty, catalog, "/overlay", "records no overlay", "locked-extra", overlay=original
    )


def test_current_views_check_membership_and_pins_without_resolving(selection):
    catalog, _, (direct, member) = selection
    lock = CatalogLock.create(catalog, PROFILE, resources=[member])
    assert lock.verify(catalog, resources=[member]) == ()
    for field, value, pointer, expected in [
        ("archive_entry", None, "/archive_entry", "member.xsd"),
        ("source_digest", OTHER_SHA256, "/sha256", ARCHIVE_SHA256),
        ("digest", OTHER_SHA256, "/member_sha256", MEMBER_SHA256),
    ]:
        _assert_mismatch(
            lock,
            catalog,
            ARCHIVE_POINTER + pointer,
            ARCHIVE_ID,
            expected,
            resolves=False,
            resources=[_view_with(member, **{field: value})],
        )
    with pytest.raises(KeyError, match="resource/direct@1"):
        lock.verify(catalog, resources=[direct])
    with pytest.raises(ValueError, match="has no catalog record"):
        lock.verify(catalog, resources=[member.archive.read_member("member.xsd")])
    with pytest.raises(ValueError, match="given twice"):
        lock.verify(catalog, resources=[member, member])


def test_configured_alias_targets_must_exist_without_a_declarer():
    data = (
        MANIFEST.replace(ALIAS_TABLE, b"")
        .replace(SCHEMA_TABLE, b"")
        .replace(
            PROFILE_TABLE,
            PROFILE_TABLE.replace(b'"schema/direct@1"', b'"schema/legacy"'),
        )
    )
    settings = CatalogSettings(aliases={ALIAS: SCHEMA})
    catalog = _catalog(
        data, settings=settings, extra=(ManifestOffer(HEADER + SCHEMA_TABLE, "target"),)
    )
    lock = CatalogLock.create(catalog, PROFILE, aliases=[ALIAS])
    assert set(json.loads(lock.to_json())["manifests"]) == {"lock.toml", "target"}
    assert lock.verify(catalog) == ()
    missing = _catalog(data, settings=settings)
    _assert_mismatch(
        lock,
        missing,
        ALIAS_POINTER,
        f"the locked alias {ALIAS} resolves to {SCHEMA}, which is not in the catalog",
    )
    with pytest.raises(KeyError, match="schema/direct@1"):
        CatalogLock.create(missing, PROFILE, aliases=[ALIAS])


def test_contributing_manifests_added_removed_and_unrelated():
    data = MANIFEST.replace(ALIAS_TABLE, b"").replace(SCHEMA_TABLE, b"")
    alias = ManifestOffer(HEADER + ALIAS_TABLE, "alias~/one")
    schema = ManifestOffer(HEADER + SCHEMA_TABLE, "target")
    irrelevant = ManifestOffer(HEADER + b"# unused", "unrelated")
    old = _catalog(data, extra=(alias, schema, irrelevant))
    lock = CatalogLock.create(old, PROFILE, aliases=[ALIAS])
    assert set(json.loads(lock.to_json())["manifests"]) == {"lock.toml", "target", "alias~/one"}
    new_alias = replace(alias, source_id="alias/two")
    with_both = _catalog(data, extra=(alias, new_alias, schema, replace(irrelevant, data=HEADER)))
    assert lock.verify(with_both) == ()
    assert lock.resolve(with_both).profile is with_both.get(PROFILE)
    replacement = _catalog(data, extra=(new_alias, schema))
    _assert_mismatch(
        lock, replacement, "/manifests/alias~0~1one", "alias~/one", "no longer contributes"
    )
    update = lock.update(replacement)
    assert isinstance(update, LockUpdate)
    assert update.lock.verify(replacement) == ()
    changes = {
        (change.pointer, change.kind): (change.before, change.after) for change in update.changes
    }
    assert len(changes) == 16
    assert changes[("/manifests/alias~0~1one/source_id", "removed")] == ("alias~/one", None)
    assert changes[("/manifests/alias~1two/source_id", "added")] == (None, "alias/two")
    assert changes[("/manifests/alias~1two/manifest_id", "added")] == (None, "demo/lock")
    assert changes[("/manifests/alias~1two/entry_point", "added")] == (None, None)
    assert update.changes == tuple(
        sorted(update.changes, key=lambda change: (change.pointer, change.kind))
    )


def test_installed_manifest_version_and_root_are_informational(tmp_path, monkeypatch):
    package_name = "test_lock_catalog_package"
    monkeypatch.setitem(sys.modules, package_name, ModuleType(package_name))

    def installed(root, version, *, data=MANIFEST, dist="demo-dist"):
        package = tmp_path / root / package_name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "lock.toml").write_bytes(data)
        monkeypatch.syspath_prepend(str(package.parent))
        monkeypatch.delitem(sys.modules, package_name)
        module = ModuleType("test_lock_factory")
        module.make = lambda: PackageCatalogSource(package_name)
        monkeypatch.setitem(sys.modules, module.__name__, module)
        point = entry_point(module.__name__ + ":make", dist=(dist, version))
        return Catalog.discover(entry_points=lambda: [point])

    old = installed("old", "0.1.1")
    views = _fetch(old, _store(tmp_path / "store"))
    overlay = _overlay()
    lock = CatalogLock.create(old, PROFILE, aliases=[ALIAS], overlay=overlay, resources=views)
    text = lock.to_json()
    old_key = "installed:demo-dist:official:demo/lock"
    entry = json.loads(text)["manifests"][old_key]
    assert entry == {
        "source_id": old_key,
        "distribution": "demo-dist",
        "entry_point": "official",
        "manifest_id": "demo/lock",
        "manifest_path": "lock.toml",
        "distribution_version": "0.1.1",
        "manifest_revision": "1",
        "sha256": sha256(MANIFEST).hexdigest(),
    }
    assert str(tmp_path) not in text
    assert lock.verify(installed("moved", "0.1.1"), overlay=overlay) == ()
    current = installed("updated", "0.1.2")
    escaped_key = old_key.replace("~", "~0").replace("/", "~1")
    expected = (
        LockChange(f"/manifests/{escaped_key}/distribution_version", "changed", "0.1.1", "0.1.2"),
    )
    assert lock.verify(current, overlay=overlay) == expected
    update = lock.update(current, overlay=overlay, resources=views)
    assert update.changes == expected
    assert update.lock.to_json() == text.replace('"0.1.1"', '"0.1.2"')
    assert lock.to_json() == text
    _assert_mismatch(
        lock,
        installed("changed", "0.1.2", data=MANIFEST + b"\n"),
        f"/manifests/{escaped_key}/sha256",
        old_key,
        overlay=overlay,
    )
    _assert_mismatch(
        lock,
        installed("renamed", "0.1.2", dist="renamed"),
        "/profile/manifest",
        old_key,
        "installed:renamed:official:demo/lock",
        overlay=overlay,
    )


def test_installed_wire_identity_fields_are_validated():
    key = "installed:demo-dist:official:demo/lock"
    pointer = "/manifests/installed:demo-dist:official:demo~1lock"
    doc = json.loads(_fixture_text())
    entry = doc["manifests"].pop("lock.toml")
    doc["profile"]["manifest"] = key
    doc["manifests"][key] = entry
    entry.update(
        source_id=key,
        distribution="demo-dist",
        entry_point="official",
        manifest_id="demo/lock",
        manifest_path="sub/lock.toml",
    )
    assert CatalogLock.from_json(json.dumps(doc)).to_json().endswith("\n")
    for field, value in (
        ("source_id", None),
        ("source_id", "other"),
        ("entry_point", "moved"),
        ("distribution", "other"),
        ("manifest_id", "demo/other"),
    ):
        with pytest.raises(CatalogLockError) as caught:
            CatalogLock.from_json(_modified(json.dumps(doc), ("manifests", key, field), value))
        assert caught.value.pointer in {pointer, pointer + "/" + field}
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(
            _modified(json.dumps(doc), ("manifests", key, "manifest_id"), "a/../b")
        )
    assert caught.value.pointer == pointer + "/manifest_id"


def test_update_rerecords_only_the_selected_items(selection):
    catalog, _, views = selection
    lock = CatalogLock.create(
        catalog, PROFILE, aliases=[ALIAS], overlay=_overlay(), resources=views
    )
    unchanged = lock.update(catalog, overlay=_overlay(), resources=views)
    assert unchanged.lock == lock and unchanged.changes == ()
    with pytest.raises(FrozenInstanceError):
        unchanged.changes = ()
    for overlay, resources, message in [
        (None, views, "keeps the locked selection"),
        (_overlay(name="other"), views, "keeps the locked selection"),
        (_overlay(), views[1:], f"needs the current resolution of the resource {DIRECT_ID}"),
    ]:
        with pytest.raises(ValueError, match=message):
            lock.update(catalog, overlay=overlay, resources=resources)
    bare = CatalogLock.create(catalog, PROFILE)
    with pytest.raises(ValueError, match=r"use CatalogLock\.create"):
        bare.update(catalog, overlay=_overlay())
    with pytest.raises(ValueError, match=f"the resource {DIRECT_ID} is not locked"):
        bare.update(catalog, resources=views[:1])
    with pytest.raises(KeyError, match="schema/legacy"):
        lock.update(
            _catalog(MANIFEST.replace(ALIAS_TABLE, b"")), overlay=_overlay(), resources=views
        )
    new = _catalog(MANIFEST + b"# changed")
    changed = lock.update(new, overlay=_overlay(action="another"), resources=views)
    assert changed.changes == (
        LockChange(
            "/manifests/lock.toml/sha256",
            "changed",
            sha256(MANIFEST).hexdigest(),
            sha256(MANIFEST + b"# changed").hexdigest(),
        ),
        LockChange(
            "/overlay/sha256", "changed", _overlay().sha256, _overlay(action="another").sha256
        ),
    )
    assert changed.lock.verify(new, overlay=_overlay(action="another")) == ()
    assert lock.to_json() == _fixture_text()


def test_update_rejects_the_same_overlay_id_on_another_base(selection):
    catalog, _, _ = selection
    lock = CatalogLock.create(catalog, PROFILE, overlay=_overlay())
    text = lock.to_json()
    with pytest.raises(CatalogConflict, match="targets"):
        lock.update(catalog, overlay=_overlay(base=PROFILE[:-1] + "2"))
    assert lock.to_json() == text


def test_offline_resolution_repeats_and_propagates_cache_errors(selection, tmp_path):
    catalog, store, views = selection
    overlay = _overlay()
    lock = CatalogLock.create(catalog, PROFILE, aliases=[ALIAS], overlay=overlay, resources=views)
    current = _catalog()
    transport = FakeTransport({})
    offline = _policy(current, store, transport)
    with offline.policy.compilation(root_read=False):
        closure = offline.policy._closure_state.get()
        first = lock.resolve(current, overlay=overlay, policy=offline)
        assert offline.policy._closure_state.get() is closure
        assert not closure.resources
    second = lock.resolve(current, overlay=overlay, policy=offline)
    assert first == second
    assert first.profile is current.get(PROFILE)
    assert first.overlay.overlay_sha256 == overlay.sha256
    assert isinstance(first.aliases, MappingProxyType)
    assert first.aliases == {ALIAS: CatalogId.parse(SCHEMA)}
    with pytest.raises(TypeError):
        first.aliases[ALIAS] = CatalogId.parse(SCHEMA)
    assert [(view.record_id, view.read_bytes(), view.digest) for view in first.resources] == [
        (CatalogId.parse(ARCHIVE_ID), MEMBER, MEMBER_SHA256),
        (CatalogId.parse(DIRECT_ID), DIRECT, DIRECT_SHA256),
    ]
    assert transport.requests == []
    with pytest.raises(ValueError, match=r"the lock holds 2 resource\(s\)"):
        lock.resolve(current, overlay=overlay)
    with pytest.raises(ValueError, match=r"policy\.catalog is not the catalog being resolved"):
        lock.resolve(current, overlay=overlay, policy=_policy(catalog, store, transport))
    with pytest.raises(TypeError, match="policy"):
        lock.resolve(current, overlay=overlay, policy=object())
    empty = _policy(current, _store(tmp_path / "empty"), transport, fetch_mode=FetchMode.ON_DEMAND)
    with pytest.raises(ResourceUnavailable, match="not in the verified cache"):
        lock.resolve(current, overlay=overlay, policy=empty)
    assert transport.requests == []
    bare = CatalogLock.create(catalog, PROFILE)
    assert bare.resolve(current, policy=_policy(catalog, store, transport)).resources == ()
    with pytest.raises(FrozenInstanceError):
        first.profile = second.profile


def test_offline_member_digest_comes_from_verified_member_not_lock_metadata(tmp_path):
    catalog = _catalog(MANIFEST.replace(f'entry_sha256 = "{MEMBER_SHA256}"\n'.encode(), b""))
    store = _store(tmp_path / "store")
    _, member = _fetch(catalog, store)
    lock = CatalogLock.create(catalog, PROFILE, resources=[member])
    text = _modified(lock.to_json(), ("resources", ARCHIVE_ID, "member_sha256"), OTHER_SHA256)
    tampered = CatalogLock.from_json(text)
    assert tampered.verify(catalog) == ()
    policy = _policy(catalog, store, FakeTransport({}))
    with pytest.raises(CatalogLockError) as caught:
        tampered.resolve(catalog, policy=policy)
    assert caught.value.pointer == ARCHIVE_POINTER + "/member_sha256"
    assert (
        caught.value.message
        == f"the resource {ARCHIVE_ID} resolves to the member digest {MEMBER_SHA256}, the lock records {OTHER_SHA256}"
    )
    assert lock.resolve(catalog, policy=policy).resources[0].read_bytes() == MEMBER


def test_offline_member_resolution_propagates_read_errors(selection):
    catalog, store, (_, member) = selection
    lock = CatalogLock.create(catalog, PROFILE, resources=[member])
    denial = ResourcePolicyError("test refuses the cached URL")

    class DenyingPolicy(BothOverrides):
        def authorize(self, source, *, base, purpose):
            raise denial

    policy = CatalogResourcePolicy(catalog, DenyingPolicy(), store=store)
    with pytest.raises(ResourcePolicyError) as caught:
        lock.resolve(catalog, policy=policy)
    assert caught.value is denial

    store.cache._object_path(ARCHIVE_SHA256).write_bytes(b"corrupt")
    policy = _policy(catalog, store, FakeTransport({}))
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        lock.resolve(catalog, policy=policy)


def test_resource_path_and_origins_are_handled_by_source_kind(tmp_path, selection):
    catalog, store, (direct, _) = selection
    lock = CatalogLock.create(catalog, PROFILE, resources=[direct])
    redirected = FakeTransport(
        {
            ROOT: response(ROOT, b"", status=302, headers={"Location": FINAL}),
            FINAL: response(FINAL, DIRECT),
        }
    )
    new_view = catalog.fetch([DIRECT_ID], store, _policy(catalog, store, redirected), refresh=True)
    change = LockChange(
        DIRECT_POINTER + "/origins", "changed", f'[["{ROOT}","{ROOT}"]]', f'[["{ROOT}","{FINAL}"]]'
    )
    assert lock.verify(catalog, resources=new_view) == (change,)
    assert lock.update(catalog, resources=new_view).changes == (change,)
    assert lock.verify(catalog) == ()
    local = _catalog(
        MANIFEST.replace(f'url = "{ROOT}"'.encode(), b'path = "direct.xsd"'),
        base_directory=str(tmp_path),
    )
    (tmp_path / "direct.xsd").write_bytes(DIRECT)
    local_view = local.fetch([DIRECT_ID], store, _policy(local, store, FakeTransport({})))
    local_lock = CatalogLock.create(local, PROFILE, resources=local_view)
    entry = json.loads(local_lock.to_json())["resources"][DIRECT_ID]
    assert (entry["path"], entry["url"], entry["origins"]) == ("direct.xsd", None, [])
    assert str(tmp_path) not in local_lock.to_json()
    underlying = CustomPolicy(DIRECT)
    local_policy = CatalogResourcePolicy(local, underlying, store=store)
    resolved = local_lock.resolve(local, policy=local_policy)
    assert resolved.resources[0].read_bytes() == DIRECT
    assert underlying.reads == [(str((tmp_path / "direct.xsd").resolve()), None, "schema")]
    other_path = _catalog(MANIFEST.replace(f'url = "{ROOT}"'.encode(), b'path = "other.xsd"'))
    _assert_mismatch(local_lock, other_path, DIRECT_POINTER + "/path", "direct.xsd", "other.xsd")


def test_missing_resource_record_reports_its_id(selection):
    catalog, _, (_, member) = selection
    lock = CatalogLock.create(catalog, PROFILE, resources=[member])
    start = MANIFEST.index(b"[resources.archive]")
    end = MANIFEST.index(b"[formats.locked]")
    current = _catalog(MANIFEST[:start] + MANIFEST[end:])
    _assert_mismatch(lock, current, ARCHIVE_POINTER, ARCHIVE_ID, "not in the catalog")


def test_manifest_of_a_locked_resource_contributes_even_without_aliases(tmp_path):
    start = MANIFEST.index(b"[resources.archive]")
    end = MANIFEST.index(b"[formats.locked]")
    base = MANIFEST[:start] + MANIFEST[end:]
    resource = ManifestOffer(
        HEADER + MANIFEST[start:end],
        "installed:data-dist:archive:demo/lock",
        distribution="data-dist",
        entry_point="archive",
        manifest_path="resources.toml",
    )
    catalog = _catalog(base, extra=(resource,))
    _, member = _fetch(catalog, _store(tmp_path / "store"))
    lock = CatalogLock.create(catalog, PROFILE, resources=[member])
    assert set(json.loads(lock.to_json())["manifests"]) == {"lock.toml", resource.source_id}
    assert CatalogLock.from_json(lock.to_json()).verify(catalog) == ()
    renamed = replace(
        resource,
        source_id="installed:renamed-dist:archive:demo/lock",
        distribution="renamed-dist",
    )
    _assert_mismatch(
        lock,
        _catalog(base, extra=(renamed,)),
        _escaped("manifests", resource.source_id),
        resource.source_id,
        "no longer contributes",
    )


def test_package_resource_locks_declared_path_and_explicit_identity(tmp_path, monkeypatch):
    anchor = "test_lock_resources_package"
    package = tmp_path / anchor
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "lock.toml").write_bytes(
        MANIFEST.replace(f'url = "{ROOT}"'.encode(), b'path = "local.xsd"')
    )
    (package / "local.xsd").write_bytes(DIRECT)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setitem(sys.modules, anchor, ModuleType(anchor))
    monkeypatch.delitem(sys.modules, anchor)
    catalog = Catalog.load([PackageCatalogSource(anchor)])
    store = _store(tmp_path / "store")
    policy = CatalogResourcePolicy(catalog, CustomPolicy(), store=store)
    views = catalog.fetch([DIRECT_ID], store, policy)
    lock = CatalogLock.create(catalog, PROFILE, resources=views)
    doc = json.loads(lock.to_json())
    identity = f"package:{anchor}:lock.toml"
    assert doc["manifests"][identity]["source_id"] == identity
    assert doc["manifests"][identity]["manifest_id"] == "demo/lock"
    assert doc["manifests"][identity]["manifest_path"] == "lock.toml"
    locked = doc["resources"][DIRECT_ID]
    assert (locked["path"], locked["url"], locked["origins"]) == ("local.xsd", None, [])
    assert f"package:{anchor}:local.xsd" not in lock.to_json()
    assert lock.resolve(catalog, policy=policy).resources[0].read_bytes() == DIRECT


# -- formula selections -----------------------------------------------------------

SKINNED = "catalog:demo/formula/skinned@1"
SKIN_EDGE_ONE = "catalog:demo/transform/skinned-to-html@1"
SKIN_EDGE_TWO = "catalog:demo/transform/skinned-html-to-out@1"
SKIN_WHOLE = "catalog:demo/transform/skinned-whole@1"
SKIN_XSL = b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform"/>\n'
SKIN_CSS = b"body { color: black }\n"
OTHER_SKIN = b"/* the other route only */\n"
SKIN_STYLE_ID = "catalog:demo/resource/skinned-style@1"
SKIN_CSS_ID = "catalog:demo/resource/skinned-css@1"
OTHER_SKIN_ID = "catalog:demo/resource/other-skin@1"
SKIN_SERVED = {
    "https://example.invalid/skinned-style.xsl": SKIN_XSL,
    "https://example.invalid/skinned-css.css": SKIN_CSS,
    "https://example.invalid/other-skin.xsl": OTHER_SKIN,
}
# A formula whose route stylesheets no formula resource or data requirement
# names: each atomic transform owns the resource it pins in its settings.
SKINNED_MANIFEST = (
    'catalog_version = 1\nmanifest_id = "demo/skinned"\n'
    'namespace = "demo"\nmanifest_revision = "1"\n'
    + f"""
[resources.skinned-style]
revision = "1"
url = "https://example.invalid/skinned-style.xsl"
sha256 = "{sha256(SKIN_XSL).hexdigest()}"
media_type = "application/xslt+xml"

[resources.skinned-css]
revision = "1"
url = "https://example.invalid/skinned-css.css"
sha256 = "{sha256(SKIN_CSS).hexdigest()}"
media_type = "text/css"

[resources.other-skin]
revision = "1"
url = "https://example.invalid/other-skin.xsl"
sha256 = "{sha256(OTHER_SKIN).hexdigest()}"
media_type = "application/xslt+xml"

[formats.skinned-xml]
revision = "1"
representation = "xdm-document"

[formats.skinned-html]
revision = "1"
representation = "xdm-document"
media_type = "text/html"

[formats.skinned-out]
revision = "1"
representation = "xdm-document"

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[transforms.skinned-to-html]
revision = "1"
input = "format/skinned-xml@1"
output = "format/skinned-html@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ stylesheet = "resource/skinned-style@1" }}

[transforms.skinned-html-to-out]
revision = "1"
input = "format/skinned-html@1"
output = "format/skinned-out@1"
provider = "provider/demo@1"
capability = "render"
settings = {{ stylesheet = "resource/skinned-css@1" }}

[transforms.skinned-whole]
revision = "1"
input = "format/skinned-xml@1"
output = "format/skinned-out@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ stylesheet = "resource/other-skin@1" }}

[formulas.skinned]
revision = "1"
input = "format/skinned-xml@1"
output = "format/skinned-out@1"
"""
)


def test_a_selected_formula_lock_records_the_resources_transform_settings_name(tmp_path):
    catalog = _catalog(SKINNED_MANIFEST.encode(), source_id="skinned.toml")
    selected = CatalogLock.create(catalog, SKINNED, transforms=(SKIN_EDGE_ONE, SKIN_EDGE_TWO))
    document = json.loads(selected.to_json())
    assert document["lock_version"] == 1
    assert document["records"]["formula"] == SKINNED
    assert document["records"]["transforms"] == [SKIN_EDGE_ONE, SKIN_EDGE_TWO]
    assert "implementation" not in document["records"]
    assert list(document["resources"]) == sorted([SKIN_CSS_ID, SKIN_STYLE_ID])
    assert document["records"]["resource_refs"] == {}
    assert CatalogLock.from_json(selected.to_json()).verify(catalog) == ()
    # Another route reaches only its own transform's stylesheet.
    whole = json.loads(CatalogLock.create(catalog, SKINNED, transforms=(SKIN_WHOLE,)).to_json())
    assert list(whole["resources"]) == [OTHER_SKIN_ID]
    # A lock written without a settings resource no longer matches the selection.
    incomplete = CatalogLock.from_json(
        _modified(selected.to_json(), ("resources", SKIN_CSS_ID), _DELETE)
    )
    with pytest.raises(CatalogLockError) as caught:
        incomplete.verify(catalog)
    assert caught.value.pointer == "/resources"
    assert f"now requires the resource {SKIN_CSS_ID}" in caught.value.message
    # Offline resolution reads exactly the locked selection from the cache.
    store = _store(tmp_path / "store")
    transport = FakeTransport({url: response(url, data) for url, data in SKIN_SERVED.items()})
    policy = _policy(catalog, store, transport)
    catalog.fetch([OTHER_SKIN_ID, SKIN_CSS_ID, SKIN_STYLE_ID], store, policy)
    requested = list(transport.requests)
    assert sorted(requested) == sorted(SKIN_SERVED)
    resolved = selected.resolve(catalog, policy=policy)
    assert [str(item.id) for item in resolved.transforms] == [SKIN_EDGE_ONE, SKIN_EDGE_TWO]
    assert [(str(view.record_id), view.read_bytes()) for view in resolved.resources] == [
        (SKIN_CSS_ID, SKIN_CSS),
        (SKIN_STYLE_ID, SKIN_XSL),
    ]
    assert transport.requests == requested


PACK_FORMULA = "catalog:demo/formula/pack@1"
PACK_STEP = "catalog:demo/transform/pack-step@1"
PACK_RESOURCE = "catalog:demo/resource/pack-archive@1"
PACK_RESOURCE_POINTER = "/resources/catalog:demo~1resource~1pack-archive@1"


def _pack_manifest(*, with_member_digest: bool = False) -> bytes:
    entry_digest = f'entry_sha256 = "{MEMBER_SHA256}"\n' if with_member_digest else ""
    return (
        'catalog_version = 1\nmanifest_id = "demo/pack"\n'
        'namespace = "demo"\nmanifest_revision = "1"\n'
        f"""
[resources.pack-archive]
revision = "1"
url = "{TYPES}"
sha256 = "{ARCHIVE_SHA256}"
media_type = "application/zip"
archive_entry = "member.xsd"
{entry_digest}
[formats.pack-in]
revision = "1"
representation = "xdm-document"

[formats.pack-out]
revision = "1"
representation = "xdm-document"

[providers.pack]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert"]

[transforms.pack-step]
revision = "1"
input = "format/pack-in@1"
output = "format/pack-out@1"
provider = "provider/pack@1"
capability = "convert"

[formulas.pack]
revision = "1"
input = "format/pack-in@1"
output = "format/pack-out@1"
resources = {{ archive = "resource/pack-archive@1" }}
"""
    ).encode()


def test_unpinned_archive_lock_without_views_round_trips_and_resolves(tmp_path):
    catalog = _catalog(_pack_manifest(), source_id="pack.toml")
    store = _store(tmp_path / "store")
    transport = FakeTransport({TYPES: response(TYPES, ARCHIVE)})
    policy = _policy(catalog, store, transport)
    views = catalog.fetch([PACK_RESOURCE], store, policy)
    requested = list(transport.requests)

    lock = CatalogLock.create(catalog, PACK_FORMULA, transforms=(PACK_STEP,))
    document = json.loads(lock.to_json())
    assert document["lock_version"] == 1
    assert document["records"]["formula"] == PACK_FORMULA
    assert document["records"]["transforms"] == [PACK_STEP]
    locked_resource = document["resources"][PACK_RESOURCE]
    assert locked_resource["archive_entry"] == "member.xsd"
    assert locked_resource["member_sha256"] is None
    assert locked_resource["sha256"] == ARCHIVE_SHA256

    for payload in (lock.to_json(), lock.to_json().encode(), bytearray(lock.to_json().encode())):
        assert CatalogLock.from_json(payload).to_json() == lock.to_json()
    assert lock.verify(catalog) == ()
    assert CatalogLock.from_json(lock.to_json()).verify(catalog) == ()

    view_changes = lock.verify(catalog, resources=views)
    assert all(
        change.pointer != PACK_RESOURCE_POINTER + "/member_sha256" for change in view_changes
    )

    for candidate in (lock, CatalogLock.from_json(lock.to_json())):
        resolved = candidate.resolve(catalog, policy=policy)
        assert [view.read_bytes() for view in resolved.resources] == [MEMBER]
        assert [view.digest for view in resolved.resources] == [MEMBER_SHA256]
        assert [view.source_digest for view in resolved.resources] == [ARCHIVE_SHA256]
    assert transport.requests == requested

    # Locks that do pin the member digest keep their exact serialized shape.
    pinned_lock = CatalogLock.create(
        catalog, PACK_FORMULA, transforms=(PACK_STEP,), resources=views
    )
    assert (
        json.loads(pinned_lock.to_json())["resources"][PACK_RESOURCE]["member_sha256"]
        == MEMBER_SHA256
    )
    assert CatalogLock.from_json(pinned_lock.to_json()).to_json() == pinned_lock.to_json()
    assert pinned_lock.verify(catalog, resources=views) == ()
    assert pinned_lock.resolve(catalog, policy=policy).resources[0].read_bytes() == MEMBER

    # An existing archive lock's wire member_sha256 may be null without failing read.
    null_member_text = _modified(_fixture_text(), ("resources", ARCHIVE_ID, "member_sha256"), None)
    assert (
        CatalogLock.from_json(null_member_text).to_json()
        == CatalogLock.from_json(null_member_text).to_json()
    )
    assert (
        json.loads(CatalogLock.from_json(null_member_text).to_json())["resources"][ARCHIVE_ID][
            "member_sha256"
        ]
        is None
    )


def test_unpinned_archive_lock_rejects_added_pin_or_tampered_digest(tmp_path):
    catalog = _catalog(_pack_manifest(), source_id="pack.toml")
    store = _store(tmp_path / "store")
    transport = FakeTransport({TYPES: response(TYPES, ARCHIVE)})
    policy = _policy(catalog, store, transport)
    views = catalog.fetch([PACK_RESOURCE], store, policy)
    lock = CatalogLock.create(catalog, PACK_FORMULA, transforms=(PACK_STEP,))

    pinned_catalog = _catalog(_pack_manifest(with_member_digest=True), source_id="pack.toml")
    for candidate in (lock, CatalogLock.from_json(lock.to_json())):
        with pytest.raises(CatalogLockError) as caught:
            candidate.verify(pinned_catalog)
        assert caught.value.pointer == PACK_RESOURCE_POINTER + "/member_sha256"

    tampered = CatalogLock.from_json(
        _modified(lock.to_json(), ("resources", PACK_RESOURCE, "member_sha256"), OTHER_SHA256)
    )
    assert tampered.to_json() != lock.to_json()
    with pytest.raises(CatalogLockError) as caught_view:
        tampered.verify(catalog, resources=views)
    assert caught_view.value.pointer == PACK_RESOURCE_POINTER + "/member_sha256"
    with pytest.raises(CatalogLockError) as caught_resolve:
        tampered.resolve(catalog, policy=policy)
    assert caught_resolve.value.pointer == PACK_RESOURCE_POINTER + "/member_sha256"


# -- version-1 route locks -----------------------------------------------------

ROUTE_FORMULA = "catalog:demo/formula/route@1"
ROUTE_EDGE_ONE = "catalog:demo/transform/one@1"
ROUTE_EDGE_TWO = "catalog:demo/transform/two@1"
ROUTE_DATA_ID = "catalog:demo/resource/route-data@1"
UNUSED_ID = "catalog:demo/resource/unused@1"
ROUTE_MANIFEST = (
    HEADER
    + b"""
[resources.route-data]
revision = "1"
url = "https://example.invalid/route-data"
sha256 = "1111111111111111111111111111111111111111111111111111111111111111"
media_type = "text/plain"

[resources.unused]
revision = "1"
url = "https://example.invalid/unused"
sha256 = "2222222222222222222222222222222222222222222222222222222222222222"
media_type = "text/plain"

[formats.route-in]
revision = "1"
representation = "xdm-document"

[formats.route-mid]
revision = "1"
representation = "xdm-document"

[formats.route-out]
revision = "1"
representation = "xdm-document"

[providers.route]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert"]

[transforms.one]
revision = "1"
input = "format/route-in@1"
output = "format/route-mid@1"
provider = "provider/route@1"
capability = "convert"

[transforms.two]
revision = "1"
input = "format/route-mid@1"
output = "format/route-out@1"
provider = "provider/route@1"
capability = "convert"
guarantees = ["keeps-values"]

[formulas.route]
revision = "1"
input = "format/route-in@1"
output = "format/route-out@1"
guarantees = ["keeps-values"]

[formulas.route.resources]
data = "resource/route-data@1"
"""
)


def _resource_view(catalog, identity):
    record = catalog.get(identity)
    assert isinstance(record, ResourceRecord)
    view = object.__new__(ResolvedResource)
    for field in ResolvedResource.__dataclass_fields__:
        value = {
            "record_id": record.id,
            "source": record.url if record.url is not None else record.path,
            "digest": record.entry_sha256 or record.sha256,
            "source_digest": record.sha256,
            "archive_entry": record.archive_entry,
            "provenance": record.provenance,
            "base_directory": None,
            "package": None if record.provenance is None else record.provenance.package,
            "origins": (),
            "_read": lambda: b"",
            "_archive": None,
            "_retrieved_url": None,
        }[field]
        object.__setattr__(view, field, value)
    return view


def _escaped(*parts):
    return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def test_v1_lock_pins_manifest_id_and_discovered_transforms(tmp_path):
    catalog = _catalog(ROUTE_MANIFEST)
    views = (_resource_view(catalog, ROUTE_DATA_ID),)
    lock = CatalogLock.create(
        catalog,
        ROUTE_FORMULA,
        transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO),
        resources=views,
    )
    data = json.loads(lock.to_json())
    assert data["lock_version"] == 1
    assert data["records"]["formula"] == ROUTE_FORMULA
    assert data["records"]["transforms"] == [ROUTE_EDGE_ONE, ROUTE_EDGE_TWO]
    assert "implementation" not in data["records"]
    assert all("manifest_id" in item for item in data["manifests"].values())
    assert lock.version == 1
    assert CatalogLock.from_json(lock.to_json()) == lock
    assert lock.verify(catalog, resources=views) == ()
    update = lock.update(catalog, resources=views)
    assert update.lock == lock and update.changes == ()
    changed_catalog = _catalog(
        ROUTE_MANIFEST.replace(b"[formats.route-in]", b"# note\n[formats.route-in]", 1)
    )
    changed = lock.update(changed_catalog, resources=views)
    assert [change.pointer for change in changed.changes] == ["/manifests/lock.toml/sha256"]
    assert changed.lock.verify(changed_catalog, resources=views) == ()
    with pytest.raises(CatalogLockError):
        lock.verify(changed_catalog, resources=views)
    assert (
        lock.to_json()
        == json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True) + "\n"
    )


def test_lock_transport_selection_validates_shared_inputs(tmp_path):
    from pyxsd.catalog.errors import CatalogError

    manifest = ROUTE_MANIFEST.replace(
        b'capability = "convert"\n\n[transforms.two]',
        b'capability = "convert"\nmodes = [{ transport = "in-process" }, { transport = "cli" }]\n\n[transforms.two]',
    )
    catalog = _catalog(manifest)
    selected = (ROUTE_EDGE_ONE, ROUTE_EDGE_TWO)
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(),
        store=_store(tmp_path / "policy-store"),
        fetch_mode=FetchMode.OFFLINE,
    )
    with pytest.raises(TypeError, match="trusted must be a bool"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            trusted="yes",  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="policy must be a CatalogResourcePolicy"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            policy=object(),  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="store must be a VerifiedResourceStore"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            store=object(),
        )
    with pytest.raises(TypeError, match="providers must provide"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            providers=object(),
        )
    with pytest.raises(TypeError, match="pass policy or resource_policy"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            policy=policy,
            resource_policy=policy,
        )
    other = _catalog(manifest)
    other_policy = CatalogResourcePolicy(
        other,
        RemoteResourcePolicy(),
        store=_store(tmp_path / "other-store"),
        fetch_mode=FetchMode.OFFLINE,
    )
    with pytest.raises(ValueError, match=r"policy\.catalog is not the catalog"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            resource_policy=other_policy,
        )

    class BrokenProviders:
        def _execution_snapshot(self, *args, **kwargs):
            raise CatalogError("provider probe failed")

    lock = CatalogLock.create(
        catalog,
        ROUTE_FORMULA,
        transforms=selected,
        providers=BrokenProviders(),
        policy=policy,
    )
    assert json.loads(lock.to_json())["records"]["transports"] == {
        ROUTE_EDGE_ONE: "in-process",
        ROUTE_EDGE_TWO: "in-process",
    }
    stored = CatalogLock.create(
        catalog,
        ROUTE_FORMULA,
        transforms=selected,
        resource_policy=policy,
    )
    assert stored.verify(catalog) == ()


def test_route_lock_records_selected_transports_and_validates_changes():
    outside = ManifestOffer(
        HEADER
        + b"""
[transforms.outside]
revision = "1"
input = "format/route-in@1"
output = "format/route-out@1"
provider = "provider/route@1"
capability = "convert"
""",
        "outside.toml",
    )
    catalog = _catalog(ROUTE_MANIFEST, extra=(outside,))
    selected = (ROUTE_EDGE_ONE, ROUTE_EDGE_TWO)
    lock = CatalogLock.create(
        catalog,
        ROUTE_FORMULA,
        transforms=selected,
        transports={ROUTE_EDGE_ONE: "in-process", ROUTE_EDGE_TWO: "in-process"},
    )
    document = json.loads(lock.to_json())
    assert document["records"]["transports"] == {
        ROUTE_EDGE_ONE: "in-process",
        ROUTE_EDGE_TWO: "in-process",
    }
    # Explicit transport selections validate their shape and route membership.
    with pytest.raises(TypeError, match="transports must be a mapping"):
        CatalogLock.create(catalog, ROUTE_FORMULA, transforms=selected, transports=[])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="outside the selected route"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            transports={
                ROUTE_EDGE_ONE: "in-process",
                ROUTE_EDGE_TWO: "in-process",
                "catalog:demo/transform/outside@1": "in-process",
            },
        )
    with pytest.raises(TypeError, match="transport values must be strings"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            transports={ROUTE_EDGE_ONE: "in-process", ROUTE_EDGE_TWO: 1},  # type: ignore[dict-item]
        )
    with pytest.raises(ValueError, match="missing"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=selected,
            transports={ROUTE_EDGE_ONE: "in-process"},
        )
    with pytest.raises(CatalogDefinitionError, match="profile lock records no route transports"):
        CatalogLock.create(_catalog(), PROFILE, transports={ROUTE_EDGE_ONE: "in-process"})
    # A removed declared mode fails verification at its transport pointer.
    removed_mode = _catalog(
        ROUTE_MANIFEST.replace(
            b'capability = "convert"\n\n[transforms.two]',
            b'capability = "convert"\nmodes = [{ transport = "cli" }]\n\n[transforms.two]',
        )
    )
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(removed_mode)
    assert caught.value.pointer == _escaped("records", "transports", ROUTE_EDGE_ONE)


def test_lock_transport_field_validation():
    lock = CatalogLock.create(
        _catalog(ROUTE_MANIFEST), ROUTE_FORMULA, transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO)
    )
    document = lock.to_json()
    invalid = _modified(document, ("records", "transports", ROUTE_EDGE_ONE), "smtp")
    with pytest.raises(CatalogLockError, match="transport must be one of") as caught:
        CatalogLock.from_json(invalid)
    assert caught.value.pointer == _escaped("records", "transports", ROUTE_EDGE_ONE)
    missing = _modified(document, ("records", "transports", ROUTE_EDGE_ONE), _DELETE)
    with pytest.raises(CatalogLockError, match="does not record a transport") as caught:
        CatalogLock.from_json(missing)
    assert caught.value.pointer == "/records/transports"
    outside = "catalog:demo/transform/outside@1"
    extra = _modified(
        document,
        ("records", "transports", outside),
        "in-process",
    )
    with pytest.raises(CatalogLockError, match="not a selected transform") as caught:
        CatalogLock.from_json(extra)
    assert caught.value.pointer == _escaped("records", "transports", outside)
    profile = json.loads(_fixture_text())
    profile["records"]["transports"] = {ROUTE_EDGE_ONE: "in-process"}
    with pytest.raises(CatalogLockError, match="profile lock records no formula") as caught:
        CatalogLock.from_json(json.dumps(profile))
    assert caught.value.pointer == "/records"


def test_old_lock_versions_and_old_dev_shapes_are_rejected():
    for version in (0, 2, 3, 4):
        document = _fixture_text().replace('"lock_version": 1', f'"lock_version": {version}')
        with pytest.raises(CatalogLockError, match="unsupported lock version"):
            CatalogLock.from_json(document)
    for missing in ("records",):
        doc = json.loads(_fixture_text())
        del doc[missing]
        with pytest.raises(CatalogLockError, match="missing lock key"):
            CatalogLock.from_json(json.dumps(doc))


def test_route_lock_rejects_an_edge_without_required_preservation():
    first_edge = b"[transforms.one]\n"
    second_edge = b"[transforms.two]\n"
    formula = b"[formulas.route]\n"
    preserves = b'preserves = ["lexical-values"]\n'
    text = ROUTE_MANIFEST.replace(first_edge, first_edge + preserves)
    text = text.replace(second_edge, second_edge + preserves)
    text = text.replace(formula, formula + preserves)
    selected = (ROUTE_EDGE_ONE, ROUTE_EDGE_TWO)
    catalog = _catalog(text)
    lock = CatalogLock.create(catalog, ROUTE_FORMULA, transforms=selected)
    lock.verify(catalog)

    normalizing = _catalog(text.replace(first_edge + preserves, first_edge))
    message = f"transform {ROUTE_EDGE_ONE} does not preserve lexical-values"
    with pytest.raises(CatalogDefinitionError) as caught:
        CatalogLock.create(normalizing, ROUTE_FORMULA, transforms=selected)
    assert caught.value.message == message
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(normalizing)
    assert caught.value.pointer == "/records/transforms"
    assert caught.value.message == message


def test_route_lock_fails_closed_on_missing_or_changed_transforms():
    catalog = _catalog(ROUTE_MANIFEST)
    lock = CatalogLock.create(catalog, ROUTE_FORMULA, transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO))
    # Missing edge: removing the transform record from the catalog fails at its slot.
    start = ROUTE_MANIFEST.index(b"[transforms.one]")
    end = ROUTE_MANIFEST.index(b"[transforms.two]")
    missing = _catalog(ROUTE_MANIFEST[:start] + ROUTE_MANIFEST[end:])
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(missing)
    assert caught.value.pointer == "/records/transforms/0"
    assert "not in the catalog" in caught.value.message
    # Changed edge ports: the exact sequence no longer connects the formula.
    broken = _catalog(
        ROUTE_MANIFEST.replace(
            b'input = "format/route-mid@1"\noutput = "format/route-out@1"',
            b'input = "format/route-out@1"\noutput = "format/route-mid@1"',
        )
    )
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(broken)
    assert caught.value.pointer == "/records/transforms"
    assert "does not connect" in caught.value.message
    # Changed edge guarantee: the exact sequence no longer satisfies the formula.
    unguaranteed = _catalog(
        ROUTE_MANIFEST.replace(
            b'guarantees = ["keeps-values"]\n\n[formulas.route]', b"\n[formulas.route]"
        )
    )
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(unguaranteed)
    assert caught.value.pointer == "/records/transforms"
    assert "required formula guarantees" in caught.value.message
    # Reordered or retyped transforms in the lock itself are rejected.
    reordered = _modified(
        lock.to_json(),
        ("records", "transforms"),
        [ROUTE_EDGE_TWO, ROUTE_EDGE_ONE],
    )
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(reordered).verify(catalog)
    assert caught.value.pointer == "/records/transforms"
    retyped = _modified(lock.to_json(), ("records", "transforms", 0), ROUTE_FORMULA)
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(retyped)
    assert caught.value.pointer == "/records/transforms/0"
    duplicate = _modified(
        lock.to_json(),
        ("records", "transforms"),
        [ROUTE_EDGE_ONE, ROUTE_EDGE_ONE],
    )
    with pytest.raises(CatalogLockError, match="repeats") as caught:
        CatalogLock.from_json(duplicate)
    assert caught.value.pointer == "/records/transforms/1"
    # A new alternative edge in another manifest is never selected by verification.
    extra = ManifestOffer(
        (
            b'catalog_version = 1\nmanifest_id = "demo/extra"\n'
            b'namespace = "demo"\nmanifest_revision = "1"\n\n'
            b'[transforms.extra]\nrevision = "1"\n'
            b'input = "format/route-in@1"\noutput = "format/route-out@1"\n'
            b'provider = "provider/route@1"\ncapability = "convert"\n'
            b'guarantees = ["keeps-values"]\n'
        ),
        "extra.toml",
    )
    assert lock.verify(_catalog(ROUTE_MANIFEST, extra=(extra,))) == ()


def test_route_lock_fails_closed_on_missing_manifest_evidence():
    catalog = _catalog(ROUTE_MANIFEST)
    lock = CatalogLock.create(catalog, ROUTE_FORMULA, transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO))
    tampered = _modified(lock.to_json(), ("manifests",), {})
    unlisted = CatalogLock.from_json(tampered)
    with pytest.raises(CatalogLockError) as caught:
        unlisted.verify(catalog)
    assert caught.value.pointer == "/manifests"
    assert "contributes to this selection but is not locked" in caught.value.message
    changed_manifest = _catalog(
        ROUTE_MANIFEST.replace(b'manifest_id = "demo/lock"', b'manifest_id = "demo/moved"')
    )
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(changed_manifest)
    assert caught.value.pointer == "/manifests/lock.toml/manifest_id"
    assert "changed" in caught.value.message


def test_local_override_provenance_is_locked_and_removal_fails_closed():
    # Replace transform/one with a local exact-ID alternative from another manifest.
    alternative = (
        b'catalog_version = 1\nmanifest_id = "demo/override"\n'
        b'namespace = "demo"\nmanifest_revision = "1"\n\n'
        b'[transforms.one]\nrevision = "1"\n'
        b'input = "format/route-in@1"\noutput = "format/route-mid@1"\n'
        b'provider = "provider/route@1"\ncapability = "convert"\n'
        b'description = "local replacement"\n'
    )
    base_source = _Source((ManifestOffer(ROUTE_MANIFEST, "base.toml"),))
    override_source = _Source(
        (ManifestOffer(alternative, "override.toml"),), overrides=(ROUTE_EDGE_ONE,)
    )
    catalog = Catalog.load([base_source, override_source])
    assert catalog.overrides == {ROUTE_EDGE_ONE: "override.toml"}
    lock = CatalogLock.create(catalog, ROUTE_FORMULA, transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO))
    document = json.loads(lock.to_json())
    assert document["manifests"]["override.toml"]["manifest_id"] == "demo/override"
    assert document["manifests"]["base.toml"]["manifest_id"] == "demo/lock"
    assert lock.verify(catalog) == ()
    base_only = Catalog.load([base_source])
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(base_only)
    assert caught.value.pointer == "/manifests/override.toml"
    assert "no longer contributes" in caught.value.message
    with pytest.raises(CatalogLockError):
        lock.verify(base_only)
    # A different catalog instance that never loaded the local source is unaffected.
    assert Catalog.load([base_source]).overrides == {}


def test_route_lock_rejects_malformed_selection_shapes():
    catalog = _catalog(ROUTE_MANIFEST)
    lock = CatalogLock.create(catalog, ROUTE_FORMULA, transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO))
    # A formula lock records no overlay.
    overlay = _modified(
        lock.to_json(),
        ("overlay",),
        {
            "overlay_id": "extra",
            "base_profile_id": PROFILE,
            "sha256": _overlay().sha256,
        },
    )
    with pytest.raises(CatalogLockError, match="no overlay") as caught:
        CatalogLock.from_json(overlay)
    assert caught.value.pointer == "/overlay"
    # A lock must select a profile or a formula.
    empty = json.loads(_fixture_text())
    empty["profile"] = None
    empty["overlay"] = None
    with pytest.raises(CatalogLockError, match="profile or a formula") as caught:
        CatalogLock.from_json(json.dumps(empty))
    assert caught.value.pointer == "/records/formula"
    # A formula lock needs at least one selected transform.
    no_route = _modified(lock.to_json(), ("records", "transforms"), [])
    with pytest.raises(CatalogLockError, match="selected transforms") as caught:
        CatalogLock.from_json(no_route)
    assert caught.value.pointer == "/records/transforms"
    # A profile lock records no formula or route data.
    with_formula = _modified(_fixture_text(), ("records", "formula"), ROUTE_FORMULA)
    with pytest.raises(CatalogLockError, match="profile lock records no formula") as caught:
        CatalogLock.from_json(with_formula)
    assert caught.value.pointer == "/records/formula"
    with_refs = _modified(
        _fixture_text(),
        ("records", "resource_refs"),
        {"data": ROUTE_DATA_ID},
    )
    with pytest.raises(CatalogLockError, match="profile lock records no formula") as caught:
        CatalogLock.from_json(with_refs)
    assert caught.value.pointer == "/records"
    with_transforms = _modified(_fixture_text(), ("records", "transforms"), [ROUTE_EDGE_ONE])
    with pytest.raises(
        CatalogLockError, match="profile lock records no route transforms"
    ) as caught:
        CatalogLock.from_json(with_transforms)
    assert caught.value.pointer == "/records/transforms"
    # Wire lists, IDs, and pointers.
    for path, value, pointer in (
        (("records",), [], "/records"),
        (("records", "formula"), 1, "/records/formula"),
        (("records", "transforms"), "one", "/records/transforms"),
        (("records", "transforms", 0), ROUTE_FORMULA, "/records/transforms/0"),
        (("records", "dependencies"), "one", "/records/dependencies"),
        (("records", "dependencies", 0), 1, "/records/dependencies/0"),
        (("records", "resource_refs"), [], "/records/resource_refs"),
        (("records", "resource_refs", "data"), 1, "/records/resource_refs/data"),
    ):
        with pytest.raises(CatalogLockError) as caught:
            CatalogLock.from_json(_modified(lock.to_json(), path, value))
        assert caught.value.pointer == pointer
    duplicate = _modified(
        lock.to_json(),
        ("records", "dependencies"),
        [
            ROUTE_EDGE_ONE,
            ROUTE_EDGE_ONE,
        ],
    )
    with pytest.raises(CatalogLockError, match="repeats") as caught:
        CatalogLock.from_json(duplicate)
    assert caught.value.pointer == "/records/dependencies/1"


def test_route_lock_create_validates_transform_arguments():
    catalog = _catalog(ROUTE_MANIFEST)
    for transforms in (ROUTE_EDGE_ONE, 1, {}, b"x", bytearray(b"x")):
        with pytest.raises(TypeError, match="transforms"):
            CatalogLock.create(catalog, ROUTE_FORMULA, transforms=transforms)
    with pytest.raises(CatalogDefinitionError, match="selected route transforms"):
        CatalogLock.create(catalog, ROUTE_FORMULA)
    with pytest.raises(CatalogDefinitionError, match="profile lock records no route transforms"):
        CatalogLock.create(_catalog(), PROFILE, transforms=(ROUTE_EDGE_ONE,))
    with pytest.raises(CatalogConflict, match="targets"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO),
            overlay=_overlay(),
        )
    with pytest.raises(CatalogDefinitionError, match="transform records"):
        CatalogLock.create(catalog, ROUTE_FORMULA, transforms=(ROUTE_FORMULA,))
    with pytest.raises(TypeError, match="route transforms"):
        CatalogLock.create(catalog, ROUTE_FORMULA, transforms=(object(),))
    # A copied transform record is not the catalog's own record.
    with pytest.raises(KeyError):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=(replace(catalog.get(ROUTE_EDGE_ONE)), ROUTE_EDGE_TWO),
        )
    # A profile selector accepts no formula transforms.
    with pytest.raises(CatalogDefinitionError, match="profile lock records no route transforms"):
        CatalogLock._record_selection(
            _catalog(),
            select_lock(_catalog(), PROFILE),
            (),
            None,
            (),
            transforms=(ROUTE_EDGE_ONE,),
        )


def test_route_lock_resource_refs_and_pins_fail_closed():
    catalog = _catalog(ROUTE_MANIFEST)
    lock = CatalogLock.create(catalog, ROUTE_FORMULA, transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO))
    document = json.loads(lock.to_json())
    assert document["records"]["resource_refs"] == {"data": ROUTE_DATA_ID}
    assert ROUTE_DATA_ID in document["resources"]
    assert UNUSED_ID not in document["resources"]
    # Missing, renamed, and extra named resource references.
    removed_ref = _modified(lock.to_json(), ("records", "resource_refs", "data"), _DELETE)
    with pytest.raises(CatalogLockError, match="does not record the formula resource") as caught:
        CatalogLock.from_json(removed_ref).verify(catalog)
    assert caught.value.pointer == "/records/resource_refs/data"
    changed_ref = _modified(lock.to_json(), ("records", "resource_refs", "data"), DIRECT_ID)
    with pytest.raises(CatalogLockError, match="now resolves to") as caught:
        CatalogLock.from_json(changed_ref).verify(catalog)
    assert caught.value.pointer == "/records/resource_refs/data"
    extra_ref = _modified(
        lock.to_json(),
        ("records", "resource_refs"),
        {"data": ROUTE_DATA_ID, "other": ROUTE_DATA_ID},
    )
    with pytest.raises(CatalogLockError, match="no longer names") as caught:
        CatalogLock.from_json(extra_ref).verify(catalog)
    assert caught.value.pointer == "/records/resource_refs/other"
    # Changed or missing resource records and pins.
    changed_pin = _modified(lock.to_json(), ("resources", ROUTE_DATA_ID, "sha256"), OTHER_SHA256)
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(changed_pin).verify(catalog)
    assert caught.value.pointer == _escaped("resources", ROUTE_DATA_ID, "sha256")
    removed_resource = _modified(lock.to_json(), ("resources", ROUTE_DATA_ID), _DELETE)
    with pytest.raises(CatalogLockError, match="now requires the resource") as caught:
        CatalogLock.from_json(removed_resource).verify(catalog)
    assert caught.value.pointer == "/resources"
    extra_resource = json.loads(lock.to_json())
    extra_resource["resources"][UNUSED_ID] = {
        "archive_entry": None,
        "member_sha256": None,
        "origins": [],
        "path": None,
        "sha256": "2" * 64,
        "url": "https://example.invalid/unused",
    }
    with pytest.raises(CatalogLockError, match="no longer contributes") as caught:
        CatalogLock.from_json(json.dumps(extra_resource)).verify(catalog)
    assert caught.value.pointer == _escaped("resources", UNUSED_ID)
    # Missing locked record, dependency, formula, and transform.
    extra_dependency = _modified(
        lock.to_json(),
        ("records", "dependencies"),
        [*document["records"]["dependencies"], UNUSED_ID],
    )
    with pytest.raises(CatalogLockError, match="no longer contributes") as caught:
        CatalogLock.from_json(extra_dependency).verify(catalog)
    assert caught.value.pointer == _escaped(
        "records",
        "dependencies",
        sorted([*document["records"]["dependencies"], UNUSED_ID]).index(UNUSED_ID),
    )
    removed_dependency = _modified(
        lock.to_json(),
        ("records", "dependencies"),
        document["records"]["dependencies"][1:],
    )
    with pytest.raises(CatalogLockError, match="now depends on the record") as caught:
        CatalogLock.from_json(removed_dependency).verify(catalog)
    assert caught.value.pointer == "/records/dependencies"
    missing_record = _modified(
        lock.to_json(),
        ("records", "dependencies"),
        [*document["records"]["dependencies"], DIRECT_ID],
    )
    with pytest.raises(CatalogLockError, match="not in the catalog") as caught:
        CatalogLock.from_json(missing_record).verify(catalog)
    assert caught.value.pointer == _escaped(
        "records",
        "dependencies",
        sorted([*document["records"]["dependencies"], DIRECT_ID]).index(DIRECT_ID),
    )
    missing_formula = _modified(lock.to_json(), ("records", "formula"), ROUTE_FORMULA[:-1] + "9")
    with pytest.raises(CatalogLockError, match="not in the catalog") as caught:
        CatalogLock.from_json(missing_formula).verify(catalog)
    assert caught.value.pointer == "/records/formula"
    # A view from another verification, extra resource, or non-resource is rejected.
    view = _resource_view(catalog, ROUTE_DATA_ID)
    conflicting = object.__new__(ResolvedResource)
    for field in ResolvedResource.__dataclass_fields__:
        object.__setattr__(
            conflicting,
            field,
            OTHER_SHA256 if field == "source_digest" else getattr(view, field),
        )
    with pytest.raises(CatalogConflict, match=OTHER_SHA256):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO),
            resources=(conflicting,),
        )
    unused_view = _resource_view(catalog, UNUSED_ID)
    with pytest.raises(ValueError, match="not part of the locked formula selection"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO),
            resources=(unused_view,),
        )
    format_view = object.__new__(ResolvedResource)
    format_record = catalog.get("catalog:demo/format/route-in@1")
    for field in ResolvedResource.__dataclass_fields__:
        value = {
            "record_id": format_record.id,
            "source": "https://example.invalid/route-in",
            "digest": "0" * 64,
            "source_digest": "0" * 64,
            "archive_entry": None,
            "provenance": format_record.provenance,
            "base_directory": None,
            "package": None,
            "origins": (),
            "_read": lambda: b"",
            "_archive": None,
            "_retrieved_url": None,
        }[field]
        object.__setattr__(format_view, field, value)
    with pytest.raises(CatalogDefinitionError, match="requires a resource record"):
        CatalogLock.create(
            catalog,
            ROUTE_FORMULA,
            transforms=(ROUTE_EDGE_ONE, ROUTE_EDGE_TWO),
            resources=(format_view,),
        )


LOOP_FORMULA = "catalog:demo/formula/loop@1"
LOOP_TRANSFORM = "catalog:demo/transform/loop@1"
CYCLE_FORMULA = "catalog:demo/formula/cycle@1"
CYCLE_X_Y = "catalog:demo/transform/x-y@1"
CYCLE_Y_X = "catalog:demo/transform/y-x@1"
CYCLE_X_Z = "catalog:demo/transform/x-z@1"
CYCLE_MANIFEST = (
    HEADER
    + b"""
[formats.x]
revision = "1"
representation = "xdm-document"

[formats.y]
revision = "1"
representation = "xdm-document"

[formats.z]
revision = "1"
representation = "xdm-document"

[providers.route]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert"]

[transforms.loop]
revision = "1"
input = "format/x@1"
output = "format/x@1"
provider = "provider/route@1"
capability = "convert"

[transforms.x-y]
revision = "1"
input = "format/x@1"
output = "format/y@1"
provider = "provider/route@1"
capability = "convert"

[transforms.y-x]
revision = "1"
input = "format/y@1"
output = "format/x@1"
provider = "provider/route@1"
capability = "convert"

[transforms.x-z]
revision = "1"
input = "format/x@1"
output = "format/z@1"
provider = "provider/route@1"
capability = "convert"

[formulas.loop]
revision = "1"
input = "format/x@1"
output = "format/x@1"

[formulas.cycle]
revision = "1"
input = "format/x@1"
output = "format/z@1"
"""
)


def test_route_validation_rejects_duplicate_and_cyclic_transforms():
    catalog = _catalog(CYCLE_MANIFEST)
    loop_formula = resolve_formula(catalog, LOOP_FORMULA)
    with pytest.raises(CatalogDefinitionError, match="repeats transform"):
        CatalogLock.create(catalog, LOOP_FORMULA, transforms=(LOOP_TRANSFORM, LOOP_TRANSFORM))
    with pytest.raises(CatalogDefinitionError, match="revisits format"):
        CatalogLock.create(catalog, LOOP_FORMULA, transforms=(LOOP_TRANSFORM,))
    with pytest.raises(CatalogDefinitionError, match="repeats transform"):
        formula_closure(loop_formula, transforms=(LOOP_TRANSFORM, LOOP_TRANSFORM))
    with pytest.raises(CatalogDefinitionError, match="revisits format"):
        formula_closure(loop_formula, transforms=(LOOP_TRANSFORM,))
    cycle_formula = resolve_formula(catalog, CYCLE_FORMULA)
    cyclic = (CYCLE_X_Y, CYCLE_Y_X, CYCLE_X_Z)
    with pytest.raises(CatalogDefinitionError, match="revisits format"):
        CatalogLock.create(catalog, CYCLE_FORMULA, transforms=cyclic)
    with pytest.raises(CatalogDefinitionError, match="revisits format"):
        formula_closure(cycle_formula, transforms=cyclic)
    # A valid simple route round-trips through from_json and rejects cyclic updates.
    valid = CatalogLock.create(catalog, CYCLE_FORMULA, transforms=(CYCLE_X_Z,))
    assert CatalogLock.from_json(valid.to_json()).verify(catalog) == ()
    cyclic_document = json.loads(valid.to_json())
    cyclic_document["records"]["transforms"] = list(cyclic)
    cyclic_document["records"]["transports"] = {str(identity): "in-process" for identity in cyclic}
    cyclic_lock = CatalogLock.from_json(json.dumps(cyclic_document))
    with pytest.raises(CatalogDefinitionError, match="revisits format"):
        cyclic_lock.update(catalog)
    loop_document = json.loads(valid.to_json())
    loop_document["records"]["formula"] = LOOP_FORMULA
    loop_document["records"]["transforms"] = [LOOP_TRANSFORM]
    loop_document["records"]["transports"] = {str(LOOP_TRANSFORM): "in-process"}
    loop_lock = CatalogLock.from_json(json.dumps(loop_document))
    with pytest.raises(CatalogDefinitionError, match="revisits format"):
        loop_lock.update(catalog)
