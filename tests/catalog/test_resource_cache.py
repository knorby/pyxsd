import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, fields, replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import gettempdir

import pytest

from pyxsd.catalog import (
    CatalogDefinitionError,
    CatalogSettings,
    ManifestProvenance,
    PackageLocator,
    ResolvedResource,
    ResourceCache,
    ResourceLimits,
    ResourceOrigin,
    ResourceRecord,
    ResourceVerificationError,
    VerifiedResourceStore,
    cache,
    resolve_cache_root,
)
from pyxsd.resource_policy import ResourceData, ResourcePolicyError

CONTENT = b"verified content"
DIGEST = sha256(CONTENT).hexdigest()
URL = "https://example.invalid/schema.xsd"
DATA = ResourceData(URL, CONTENT)


def record(**changes):
    return replace(
        ResourceRecord("example.demo", "demo", "1", url=URL, sha256=DIGEST, media_type="text/xml"),
        **changes,
    )


def evidence(source_id="file:catalog.toml", **changes):
    return ManifestProvenance(
        source_id,
        sha256=DIGEST,
        manifest_revision="1",
        manifest_id="demo/cache",
        **changes,
    )


def allow(record, origins):
    assert origins and all(origin.chain[0] == record.url for origin in origins)


def forbidden(*args, **kwargs):
    pytest.fail("a host file was opened")


@pytest.fixture
def store(tmp_path):
    return VerifiedResourceStore(ResourceCache(tmp_path / "cache"))


def object_path(store):
    return store.cache.root / "objects" / "sha256" / DIGEST


def metadata_path(store):
    return store.cache.root / "metadata" / f"{DIGEST}.json"


def test_cache_and_store_contains_report_object_presence(store):
    assert store.cache.contains(DIGEST) is False
    assert store.contains(record()) is False
    store.put(record(), DATA)
    assert store.cache.contains(DIGEST) is True
    assert store.contains(record()) is True
    with pytest.raises(CatalogDefinitionError, match="digest"):
        store.cache.contains("not-a-digest")
    with pytest.raises(TypeError):
        store.cache.contains(1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="record"):
        store.contains(None)  # type: ignore[arg-type]


def test_local_path_resolves_inside_anchor_without_opening_file(tmp_path, store):
    path = tmp_path / "actual.xsd"
    (tmp_path / "link.xsd").symlink_to(path)
    local = record(url=None, path="link.xsd")
    origin = evidence(base_directory=str(tmp_path))
    assert store.local_path(local, provenance=origin) == str(path)
    assert store.read_local(local, provenance=origin, content=CONTENT).read_bytes() == CONTENT
    with pytest.raises(TypeError, match="content"):
        store.read_local(local, provenance=origin, content=bytearray(CONTENT))
    absolute = record(url=None, path=str(path))
    assert store.local_path(absolute) == str(path)
    with pytest.raises(ValueError, match="local_path requires a file-backed record"):
        store.local_path(record())


def test_relative_file_source_is_the_resolved_absolute_path(tmp_path, store):
    target = tmp_path / "nested" / "schema.xsd"
    target.parent.mkdir()
    target.write_bytes(CONTENT)
    local = record(url=None, path="nested/schema.xsd")
    provenance = evidence(base_directory=str(tmp_path))
    for view in (
        store.read_local(local, provenance=provenance),
        store.read_local(local, provenance=provenance, content=CONTENT),
    ):
        assert view.source == str(target)
        assert view.base_directory == str(tmp_path)
        assert view.package is None
        assert view.digest == DIGEST
        assert view.record_id == local.id
        assert view.read_bytes() == CONTENT


def test_absolute_file_source_has_no_local_anchors(tmp_path, store):
    target = tmp_path / "schema.xsd"
    target.write_bytes(CONTENT)
    absolute = record(url=None, path=str(target))
    view = store.read_local(absolute, provenance=evidence(base_directory=str(tmp_path)))
    assert view.source == str(target)
    assert view.base_directory is None
    assert view.package is None


PACKAGE = PackageLocator("_pyxsd_absolute_anchor", "data")

# Every absolute spelling a host could resolve: POSIX, Windows drive, UNC,
# drive-relative, and rooted without a drive.
ABSOLUTE_PATHS = (
    str(Path("/outside") / "schema.xsd"),
    "C:\\outside\\schema.xsd",
    "\\\\server\\share\\schema.xsd",
    "C:drive-relative.xsd",
    "\\rooted-without-drive.xsd",
)


@pytest.mark.parametrize("path", ABSOLUTE_PATHS)
def test_package_backed_provenance_never_anchors_a_host_path(tmp_path, store, monkeypatch, path):
    # The record itself refuses an absolute path under package-backed evidence ...
    with pytest.raises(CatalogDefinitionError, match="package-relative") as caught:
        record(url=None, path=path, provenance=evidence(package=PACKAGE))
    assert caught.value.path == ("path",)
    assert record(
        url=None, path="assets/schema.xsd", provenance=evidence(package=PACKAGE)
    ).path == ("assets/schema.xsd")
    # ... and the store refuses to resolve one even when a caller supplies that
    # evidence for a record that was built without any, before opening a file.
    host = record(url=None, path=path)
    package_evidence = evidence(package=PACKAGE)
    monkeypatch.setattr(Path, "open", forbidden)
    with pytest.raises(CatalogDefinitionError, match="package-relative") as caught:
        store.read_local(host, provenance=package_evidence)
    assert caught.value.path == ("path",)
    with pytest.raises(CatalogDefinitionError, match="package-relative"):
        store.local_path(host, provenance=package_evidence)
    with pytest.raises(CatalogDefinitionError, match="package-relative"):
        store.read_local(host, provenance=package_evidence, content=CONTENT)


def test_package_backed_relative_path_stays_inside_the_package(tmp_path, store, monkeypatch):
    anchor = PACKAGE.anchor
    package = tmp_path / anchor
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "data").mkdir()
    (package / "data" / "schema.xsd").write_bytes(CONTENT)
    (tmp_path / "schema.xsd").write_bytes(b"host decoy")
    monkeypatch.syspath_prepend(str(tmp_path))
    local = record(url=None, path="schema.xsd", provenance=evidence(package=PACKAGE))
    view = store.read_local(local, provenance=local.provenance)
    assert view.source == f"package:{anchor}:data/schema.xsd"
    assert view.package == PACKAGE
    # Package reads go through importlib.resources, never a host path.
    assert view.read_bytes() == CONTENT


def test_package_source_identity_uses_the_locator(tmp_path, store, monkeypatch):
    anchor = "_pyxsd_catalog_source_package"
    package = tmp_path / anchor
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "schema.xsd").write_bytes(CONTENT)
    (package / "data").mkdir()
    (package / "data" / "schema.xsd").write_bytes(CONTENT)
    monkeypatch.syspath_prepend(str(tmp_path))
    local = record(url=None, path="schema.xsd")
    for directory, expected in (
        ("", f"package:{anchor}:schema.xsd"),
        ("data", f"package:{anchor}:data/schema.xsd"),
    ):
        locator = PackageLocator(anchor, directory)
        view = store.read_local(local, provenance=evidence(package=locator))
        assert view.source == expected
        assert view.package == locator
        assert view.base_directory is None
        assert view.read_bytes() == CONTENT


def test_file_view_reports_package_identity_for_supplied_bytes(tmp_path, store):
    anchor = "_pyxsd_file_view_package"
    package = tmp_path / anchor
    package.mkdir()
    (package / "__init__.py").touch()
    local = record(url=None, path="schema.xsd")
    locator = PackageLocator(anchor, "data")
    view = store._file_view(local, "data/schema.xsd", evidence(package=locator), content=CONTENT)
    assert view.source == f"package:{anchor}:data/schema.xsd"
    assert view.package == locator
    assert view.base_directory is None
    assert view.read_bytes() == CONTENT


def test_final_url_selects_the_stored_origin_chain(store):
    hop = "https://example.invalid/hop.xsd"
    final = "https://example.invalid/final.xsd"
    stored = store.put(record(), ResourceData(final, CONTENT), redirect_chain=(hop,))
    assert stored.final_url == final
    hit = store.cached(record(), authorize=allow)
    assert hit is not None
    assert hit.origins[0].chain == (URL, hop, final)
    assert hit.final_url == final


def test_final_url_is_none_for_file_and_package_sources(tmp_path, store):
    target = tmp_path / "schema.xsd"
    target.write_bytes(CONTENT)
    local = store.read_local(record(url=None, path=str(target)))
    package = PackageLocator("_pyxsd_final_url_package")
    packaged = store.read_local(
        record(url=None, path="schema.xsd"),
        provenance=evidence(package=package),
        content=CONTENT,
    )
    assert local.final_url is None
    assert packaged.final_url is None


def test_read_local_rejects_an_escaping_relative_path_at_the_call(store, tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    outside = tmp_path / "outside.xsd"
    outside.write_bytes(CONTENT)
    (base / "schema.xsd").symlink_to(outside)
    local = record(url=None, path="schema.xsd")
    with pytest.raises(CatalogDefinitionError, match="escapes") as exc:
        store.read_local(local, provenance=evidence(base_directory=str(base)))
    assert exc.value.path == ("path",)


def test_refresh_replaces_only_origins_for_requested_url(store):
    alternate = "https://example.invalid/alternate.xsd"
    unrelated = "https://other.invalid/schema.xsd"
    store.put(record(url=unrelated), ResourceData(unrelated, CONTENT))
    store.put(record(), DATA)
    combined = store.put(record(), ResourceData(alternate, CONTENT))
    assert {origin.chain for origin in combined.origins} == {(URL, URL), (URL, alternate)}
    refreshed = store.put(record(), ResourceData(alternate, CONTENT), refresh=True)
    assert tuple(origin.chain for origin in refreshed.origins) == ((URL, alternate),)
    retained = store.cached(record(url=unrelated), authorize=allow)
    assert tuple(origin.chain for origin in retained.origins) == ((unrelated, unrelated),)


def test_refresh_discards_derived_members_while_ordinary_cache_reads_fail_closed(store):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("schema.xsd", CONTENT)
    archive = stream.getvalue()
    pinned = record(archive_entry="schema.xsd", sha256=sha256(archive).hexdigest())
    data = ResourceData(URL, archive)
    view = store.put(pinned, data)
    member = store.cache._member_path(view.source_digest, view.digest)
    member.write_bytes(b"tampered")
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        store.cached(pinned, authorize=allow)
    store.put(pinned, data, refresh=True)
    restored = store.cached(pinned, authorize=allow)
    assert restored.read_bytes() == member.read_bytes() == CONTENT


def test_limit_defaults_and_storage_types():
    limits = ResourceLimits(expansion_ratio=100, fetch_timeout=60)
    assert tuple(getattr(ResourceLimits(), field.name) for field in fields(limits)) == (
        67_108_864,
        67_108_864,
        20_000,
        536_870_912,
        100.0,
        20_000,
        60.0,
    )
    assert type(limits.expansion_ratio) is type(limits.fetch_timeout) is float
    assert not hasattr(limits, "__dict__")
    with pytest.raises(FrozenInstanceError):
        limits.source_bytes = 4


@pytest.mark.parametrize("value", [None, b"", bytearray(), set(), lambda: 0, object(), [None]])
def test_non_native_limit_errors_precede_field_rules(value):
    with pytest.raises(TypeError, match="fetch_timeout"):
        ResourceLimits(source_bytes=0, fetch_timeout=value)
    with pytest.raises(TypeError, match="member_bytes"):
        ResourceLimits(member_bytes=value, fetch_timeout=None)


@pytest.mark.parametrize("value", ["1", 1.0, True, 0, -1, [], {}])
def test_integer_limit_rejects_native_wrong_values(value):
    with pytest.raises(
        CatalogDefinitionError, match="max_entries must be a positive integer"
    ) as exc:
        ResourceLimits(max_entries=value, expansion_ratio=0)
    assert exc.value.path == ("max_entries",)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("expansion_ratio", "a", "must be a number"),
        ("fetch_timeout", True, "must be a number"),
        ("expansion_ratio", 0.99, "must be a finite number of at least 1"),
        ("expansion_ratio", float("nan"), "must be a finite number of at least 1"),
        ("fetch_timeout", 0, "must be a positive finite number"),
        ("fetch_timeout", float("inf"), "must be a positive finite number"),
        ("fetch_timeout", 10**400, "must be a positive finite number"),
    ],
)
def test_numeric_limit_rules(field, value, message):
    with pytest.raises(CatalogDefinitionError, match=f"{field} {message}") as exc:
        ResourceLimits(**{field: value})
    assert exc.value.path == (field,)


def test_cache_root_validation_and_layout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cache = ResourceCache("relative")
    assert cache.root == tmp_path / "relative"
    assert "relative" in repr(cache)
    assert not hasattr(cache, "__dict__")
    with pytest.raises(FrozenInstanceError):
        cache.root = tmp_path
    for directory in ("objects/sha256", "members", "metadata", "locks"):
        assert (cache.root / directory).is_dir()
    for value in (b"path", 12):
        with pytest.raises(TypeError):
            ResourceCache(value)
    with pytest.raises(CatalogDefinitionError, match="cache root must be nonblank text") as exc:
        ResourceCache(" ")
    assert exc.value.path == ("root",)
    (tmp_path / "file").touch()
    with pytest.raises(OSError):
        ResourceCache(tmp_path / "file")


def test_resolve_cache_root_precedence_and_no_creation(tmp_path, monkeypatch):
    default = (Path(gettempdir()) / "pyxsd-pipeline-cache").absolute()
    configured = tmp_path / "configured"
    override = tmp_path / "override"
    assert (
        resolve_cache_root(CatalogSettings(cache_root=str(configured)), str(override)) == override
    )
    assert resolve_cache_root(CatalogSettings(cache_root=str(configured))) == configured
    assert resolve_cache_root(CatalogSettings()) == default
    assert resolve_cache_root(None) == default
    assert not configured.exists() and not override.exists()
    monkeypatch.chdir(tmp_path)
    assert resolve_cache_root(None, "relative") == tmp_path / "relative"
    assert not (tmp_path / "relative").exists()


def test_store_rejects_invalid_arguments(store):
    class OtherCache(ResourceCache):
        pass

    class OtherLimits(ResourceLimits):
        pass

    class OtherData(ResourceData):
        pass

    with pytest.raises(TypeError, match="cache"):
        VerifiedResourceStore(OtherCache(store.cache.root))
    with pytest.raises(TypeError, match="limits"):
        VerifiedResourceStore(store.cache, OtherLimits())
    assert not hasattr(store, "__dict__")
    with pytest.raises(FrozenInstanceError):
        store.limits = ResourceLimits()
    with pytest.raises(TypeError, match="record"):
        store.read_local(None)
    with pytest.raises(TypeError, match="provenance"):
        store.cached(record(), provenance="file", authorize=allow)
    with pytest.raises(ValueError, match=r"read_local.*path"):
        store.read_local(record())
    local = record(url=None, path="schema.xsd")
    with pytest.raises(ValueError, match=r"cached.*url"):
        store.cached(local, authorize=allow)
    with pytest.raises(ValueError, match=r"put.*url"):
        store.put(local, DATA)
    with pytest.raises(TypeError, match="authorize"):
        store.cached(record())
    with pytest.raises(TypeError, match="authorize"):
        store.cached(record(), authorize=None)
    for data in (None, OtherData(URL, CONTENT), ResourceData(URL, bytearray(CONTENT))):
        with pytest.raises(TypeError):
            store.put(record(), data)


def test_same_content_under_distinct_urls_requires_origin_evidence(store):
    seen = []

    def authorize(record, origins):
        seen.append((record, origins))

    first, second, unrecorded = (
        record(),
        record(url="https://other.invalid/"),
        record(url="https://absent.invalid/"),
    )
    assert store.cached(first, authorize=authorize) is None
    provenance = evidence("source-a", base_directory="/base")
    origin_a = ResourceOrigin((URL, "https://hop.invalid/", DATA.source_id), "source-a")
    origin_z = ResourceOrigin((URL, URL), "source-z")
    origin_none = ResourceOrigin((URL, URL), None)
    origin_other = ResourceOrigin((second.url, URL), None)
    source = store.put(first, DATA, provenance=provenance, redirect_chain=("https://hop.invalid/",))
    assert (source.base_directory, source.package, source.provenance) == (None, None, provenance)
    store.put(first, DATA, provenance=evidence("source-z"))
    store.put(first, DATA)
    store.put(first, DATA)
    store.put(second, DATA)
    assert list(object_path(store).parent.iterdir()) == [object_path(store)]
    assert store.cached(first, authorize=authorize).digest == DIGEST
    assert store.cached(second, authorize=authorize).read_bytes() == CONTENT
    assert store.cached(unrecorded, authorize=authorize) is None
    assert seen == [
        (first, (origin_none, origin_a, origin_z)),
        (second, (origin_other,)),
        (second, (origin_other,)),
    ]
    raw = metadata_path(store).read_text(encoding="utf-8")
    payload = {
        "entries": {},
        "format": 1,
        "origins": [
            {"chain": list(origin.chain), "source_id": origin.source_id}
            for origin in (origin_none, origin_other, origin_a, origin_z)
        ],
    }
    assert json.loads(raw) == payload
    assert list(json.loads(raw)) == ["entries", "format", "origins"]


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        b"{",
        b"\xff",
        b'{"format":2}',
        b'{"format":true}',
        b"[]",
        b'{"format":1,"origins":{},"entries":{}}',
        b'{"format":1,"origins":[42],"entries":{}}',
        b'{"format":1,"origins":[{"chain":[],"source_id":null}],"entries":{}}',
        b'{"format":1,"origins":[{"chain":["https://example.invalid"],"source_id":12}],"entries":{}}',
        b'{"format":1,"origins":[{"chain":["http://example.invalid"],"source_id":null}],"entries":{}}',
        b'{"format":1,"origins":[],"entries":{"schema.xsd":12}}',
    ],
)
def test_missing_or_bad_metadata_is_not_repaired_by_reads(store, metadata):
    store.put(record(), DATA)
    path = metadata_path(store)
    if metadata is None:
        path.unlink()
    else:
        path.write_bytes(metadata)

    def unexpected(*args):
        pytest.fail("authorization must not see invalid evidence")

    assert store.cached(record(), authorize=unexpected) is None
    if metadata is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == metadata
    assert store.put(record(), DATA).read_bytes() == CONTENT
    assert store.cached(record(), authorize=allow).read_bytes() == CONTENT


def test_authorization_runs_before_cache_bytes_are_opened(store, monkeypatch):
    archived = record(archive_entry="file")
    store.put(record(), DATA)
    original = Path.open

    def trap(path, *args, **kwargs):
        assert path != object_path(store), "cache object opened before authorization"
        return original(path, *args, **kwargs)

    error = ResourcePolicyError("denied")
    seen = []

    def deny(record, origins):
        seen.append((record, origins))
        raise error

    monkeypatch.setattr(Path, "open", trap)
    with pytest.raises(ResourcePolicyError) as exc:
        store.cached(archived, authorize=deny)
    assert exc.value is error
    assert seen == [(archived, (ResourceOrigin((URL, URL), None),))]
    assert store.cached(record(), authorize=allow).digest == DIGEST


def test_corrupt_objects_fail_on_reads_and_put_without_refresh(store):
    resolved = store.put(record(), DATA)
    assert resolved.archive is None
    path = object_path(store)
    path.write_bytes(b"tampered")
    for candidate in (resolved, store.cached(record(), authorize=allow)):
        with pytest.raises(ResourceVerificationError, match="SHA-256"):
            candidate.read_bytes()
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        store.put(record(), DATA)
    assert path.read_bytes() == b"tampered"
    assert store.put(record(), DATA, refresh=True).read_bytes() == CONTENT
    assert resolved.read_bytes() == CONTENT


def test_put_checks_size_limit_size_pin_and_sha_before_publication(store):
    limited = VerifiedResourceStore(store.cache, ResourceLimits(source_bytes=len(CONTENT) - 1))
    with pytest.raises(ResourceVerificationError, match=f"{len(CONTENT)} bytes") as exc:
        limited.put(record(byte_size=0, sha256="0" * 64), DATA)
    remediation = exc.value.remediation
    assert str(record().id) in str(exc.value)
    assert remediation.configuration_keys == ("source_bytes",)
    assert remediation.summary == str(exc.value)
    with pytest.raises(ResourceVerificationError, match="byte_size"):
        store.put(record(byte_size=0, sha256="0" * 64), DATA)
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        store.put(record(sha256="0" * 64), DATA)
    assert not list(object_path(store).parent.iterdir())
    assert not list(metadata_path(store).parent.iterdir())
    assert store.put(record(byte_size=len(CONTENT)), DATA).read_bytes() == CONTENT
    with pytest.raises(ResourceVerificationError, match="byte_size"):
        store.cached(record(byte_size=0), authorize=allow).read_bytes()


@pytest.mark.parametrize("chain", ["url", b"url", bytearray(b"url"), ("url", 0)])
def test_redirect_chain_rejects_wrong_types(store, chain):
    with pytest.raises(TypeError, match="redirect_chain"):
        store.put(record(), DATA, redirect_chain=chain)


@pytest.mark.parametrize(
    ("final", "chain", "path"),
    [
        (URL, (URL, "http://example.invalid/"), ("redirect_chain", 1)),
        ("https://user@example.invalid", (), ("source_id",)),
    ],
)
def test_redirect_urls_use_catalog_https_rule(store, final, chain, path):
    with pytest.raises(CatalogDefinitionError, match="valid absolute HTTPS URL") as exc:
        store.put(record(), ResourceData(final, CONTENT), redirect_chain=chain)
    assert exc.value.path == path
    assert isinstance(exc.value.__cause__, CatalogDefinitionError)
    assert object_path(store).read_bytes() == CONTENT
    assert store.cached(record(), authorize=allow) is None


def test_put_checks_existing_object_before_retrieval_evidence(store):
    store.put(record(), DATA)
    object_path(store).write_bytes(b"tampered")
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        store.put(record(), DATA, redirect_chain=("http://example.invalid/",))
    assert object_path(store).read_bytes() == b"tampered"


def test_existing_cache_object_read_is_limited(store):
    store.put(record(), DATA)
    object_path(store).write_bytes(CONTENT * 2)
    limited = VerifiedResourceStore(store.cache, ResourceLimits(source_bytes=len(CONTENT)))
    with pytest.raises(ResourceVerificationError, match=r"ResourceLimits\.source_bytes"):
        limited.put(record(), DATA)
    assert object_path(store).read_bytes() == CONTENT * 2


def test_final_url_must_be_text(store):
    with pytest.raises(TypeError, match="source_id"):
        store.put(record(), ResourceData(None, CONTENT))


@pytest.mark.parametrize(
    ("chain", "source_id", "error"),
    [
        ([URL], None, TypeError),
        ((12,), None, TypeError),
        ((), None, ValueError),
        ((URL,), 12, TypeError),
    ],
)
def test_resource_origin_requires_a_nonempty_immutable_url_chain(chain, source_id, error):
    with pytest.raises(error):
        ResourceOrigin(chain, source_id)
    origin = ResourceOrigin((URL,), None)
    assert not hasattr(origin, "__dict__")
    with pytest.raises(FrozenInstanceError):
        origin.chain = ()


def test_scoped_direct_materialization(store):
    resource = store.put(record(), DATA)
    assert resource.record_id == record().id
    assert (resource.source, resource.digest, resource.source_digest) == (URL, DIGEST, DIGEST)
    assert resource.archive_entry is resource.archive is None
    assert "_read" not in repr(resource)
    with pytest.raises(TypeError):
        ResolvedResource()
    with pytest.raises(FrozenInstanceError):
        resource.digest = "wrong"
    with resource.materialize() as first:
        assert first.name == "schema.xsd" and first.read_bytes() == CONTENT
        other = store.put(record(url="https://other.invalid/"), DATA)
        with pytest.raises(RuntimeError, match="close"), other.materialize() as second:
            assert second.name == "resource" and second.read_bytes() == CONTENT
            raise RuntimeError("close")
        assert not second.parent.exists() and first.exists()
    assert not first.parent.exists()
    with pytest.raises(FileNotFoundError):
        first.read_bytes()


def test_local_absolute_and_anchored_paths_are_reverified(store, tmp_path):
    path = tmp_path / "nested" / "schema.xsd"
    path.parent.mkdir()
    path.write_bytes(CONTENT)
    provenance = evidence(base_directory=str(tmp_path))
    absolute = store.read_local(record(url=None, path=str(path)))
    relative = store.read_local(
        record(url=None, path="nested/schema.xsd", byte_size=len(CONTENT)), provenance=provenance
    )
    assert absolute.read_bytes() == relative.read_bytes() == CONTENT
    assert relative.base_directory == str(tmp_path) and relative.package is None
    assert relative.origins == absolute.origins == ()
    assert relative.provenance is provenance
    with relative.materialize() as materialized:
        assert materialized.name == "schema.xsd" and materialized.read_bytes() == CONTENT
    assert not materialized.exists()
    path.write_bytes(b"x")
    with pytest.raises(ResourceVerificationError, match="byte_size"):
        relative.read_bytes()
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        absolute.read_bytes()
    assert not list(object_path(store).parent.iterdir())


def test_relative_paths_require_a_base_and_reject_symlink_escape(store, tmp_path, monkeypatch):
    base = tmp_path / "base"
    base.mkdir()
    outside = tmp_path / "outside.xsd"
    outside.write_bytes(CONTENT)
    target = base / "schema.xsd"
    target.symlink_to(outside)
    local = record(url=None, path="schema.xsd")
    for provenance in (None, evidence()):
        with pytest.raises(CatalogDefinitionError, match="requires a manifest base") as exc:
            store.read_local(local, provenance=provenance).read_bytes()
        assert exc.value.path == ("path",)

    def trap(*args, **kwargs):
        pytest.fail("escaped path was opened")

    monkeypatch.setattr(Path, "open", trap)
    with pytest.raises(CatalogDefinitionError, match="escapes") as exc:
        store.read_local(local, provenance=evidence(base_directory=str(base))).read_bytes()
    assert exc.value.path == ("path",)


def test_local_limit_checked_before_opening(store, tmp_path, monkeypatch):
    path = tmp_path / "source.xsd"
    path.write_bytes(CONTENT)
    limited = VerifiedResourceStore(store.cache, ResourceLimits(source_bytes=len(CONTENT) - 1))

    def trap(*args, **kwargs):
        pytest.fail("oversized local source was opened")

    monkeypatch.setattr(Path, "open", trap)
    with pytest.raises(ResourceVerificationError, match=r"ResourceLimits\.source_bytes") as exc:
        limited.read_local(record(url=None, path=str(path))).read_bytes()
    assert exc.value.remediation.configuration_keys == ("source_bytes",)


def test_local_growing_source_is_bounded_after_stat(store, tmp_path, monkeypatch):
    path = tmp_path / "source.xsd"
    path.write_bytes(b"x")
    limited = VerifiedResourceStore(store.cache, ResourceLimits(source_bytes=1))
    original = Path.open

    def grow(path, mode, *args, **kwargs):
        with original(path, "wb") as stream:
            stream.write(CONTENT)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", grow)
    with pytest.raises(ResourceVerificationError, match="has 2 bytes") as exc:
        limited.read_local(record(url=None, path=str(path))).read_bytes()
    assert exc.value.remediation.configuration_keys == ("source_bytes",)


def test_threaded_writers_keep_one_object_and_all_origins(store):
    barrier = threading.Barrier(6, timeout=10)

    def worker(index):
        try:
            barrier.wait()
            return store.put(record(), DATA, provenance=evidence(f"thread-{index}")).read_bytes()
        except BaseException:
            barrier.abort()
            raise

    with ThreadPoolExecutor(max_workers=barrier.parties) as executor:
        assert list(executor.map(worker, range(barrier.parties))) == [CONTENT] * barrier.parties
    assert list(object_path(store).parent.iterdir()) == [object_path(store)]
    assert list(metadata_path(store).parent.iterdir()) == [metadata_path(store)]
    assert not list((store.cache.root / "locks").iterdir())
    assert len(store.cached(record(), authorize=allow).origins) == barrier.parties


def test_parent_and_child_publish_concurrently(store, tmp_path, monkeypatch):
    script = """
import os
import sys
import time
from hashlib import sha256
from pathlib import Path
from pyxsd.catalog import ResourceCache, ResourceRecord, VerifiedResourceStore
from pyxsd.resource_policy import ResourceData

root, url, text, ready, release = sys.argv[1:]
content = text.encode("ascii")
store = VerifiedResourceStore(ResourceCache(root))
record = ResourceRecord("example.demo", "child", "1", url=url,
                        sha256=sha256(content).hexdigest(), media_type="text/xml")
replace = os.replace

def coordinated_replace(source, destination):
    if destination.name == record.sha256:
        Path(ready).touch()
        deadline = time.monotonic() + 10
        while not Path(release).exists():
            assert time.monotonic() < deadline, "parent did not stage an object"
            time.sleep(0.01)
    return replace(source, destination)

os.replace = coordinated_replace
assert store.put(record, ResourceData(url, content)).read_bytes() == content
"""
    child_url = "https://child.invalid/schema.xsd"
    ready, release = tmp_path / "child-ready", tmp_path / "child-release"
    original_replace = os.replace
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            str(store.cache.root),
            child_url,
            CONTENT.decode("ascii"),
            str(ready),
            str(release),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:

        def coordinated_replace(source, destination):
            if destination == object_path(store):
                deadline = time.monotonic() + 10
                while not ready.exists():
                    assert child.poll() is None, child.stderr.read()
                    assert time.monotonic() < deadline, "child did not stage an object"
                    time.sleep(0.01)
                release.touch()
            return original_replace(source, destination)

        monkeypatch.setattr(cache.os, "replace", coordinated_replace)
        try:
            assert store.put(record(), DATA).read_bytes() == CONTENT
            _, stderr = child.communicate(timeout=15)
            assert child.returncode == 0, stderr
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()
    assert list(object_path(store).parent.iterdir()) == [object_path(store)]
    assert list(metadata_path(store).parent.iterdir()) == [metadata_path(store)]
    assert not list((store.cache.root / "locks").iterdir())
    assert store.cached(record(url=child_url), authorize=allow).read_bytes() == CONTENT


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("fault", ["create", "write", "file-sync", "readback", "replace"])
def test_atomic_publication_fault_preserves_destination(store, monkeypatch, existing, fault):
    if existing:
        store.put(record(), DATA)
    path = object_path(store)
    failure = OSError(fault)
    if fault == "create":

        def fail_create(**kwargs):
            raise failure

        monkeypatch.setattr(cache, "NamedTemporaryFile", fail_create)
    elif fault == "write":
        original = cache.NamedTemporaryFile

        class BrokenWriter:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *exc):
                return self.stream.__exit__(*exc)

            @property
            def name(self):
                return self.stream.name

            def write(self, data):
                self.stream.write(data[:1])
                raise failure

        monkeypatch.setattr(cache, "NamedTemporaryFile", lambda **kw: BrokenWriter(original(**kw)))
    elif fault == "readback":
        monkeypatch.setattr(cache, "_file_digest", lambda path: "0" * 64)
    else:

        def fail(*args):
            raise failure

        monkeypatch.setattr(cache.os, {"file-sync": "fsync", "replace": "replace"}[fault], fail)

    with pytest.raises(ResourceVerificationError if fault == "readback" else OSError) as exc:
        store.put(record(), DATA, refresh=True)
    if fault != "readback":
        assert exc.value is failure
    assert list(path.parent.iterdir()) == ([path] if existing else [])
    if existing:
        assert path.read_bytes() == CONTENT


@pytest.mark.parametrize("fault", ["open", "sync"])
def test_optional_directory_sync_errors_do_not_prevent_publication(store, monkeypatch, fault):
    original_open = os.open
    original_fsync = os.fsync
    directory_descriptors = set()

    def open_directory(path, flags, *args):
        if Path(path) in (object_path(store).parent, metadata_path(store).parent):
            if fault == "open":
                raise OSError("cannot open directory")
            fd = original_open(path, flags, *args)
            directory_descriptors.add(fd)
            return fd
        return original_open(path, flags, *args)

    def sync_directory(fd):
        if fd in directory_descriptors:
            directory_descriptors.remove(fd)
            raise OSError("cannot sync directory")
        original_fsync(fd)

    monkeypatch.setattr(cache.os, "open", open_directory)
    monkeypatch.setattr(cache.os, "fsync", sync_directory)
    assert store.put(record(), DATA).read_bytes() == CONTENT
    assert store.cached(record(), authorize=allow).read_bytes() == CONTENT


def test_cached_direct_view_reauthorizes_before_each_read_and_materialize(store):
    store.put(record(), DATA)
    state = {"allow": True}
    calls = []
    error = ResourcePolicyError("revoked")

    def authorize(record, origins):
        calls.append((record, origins))
        if not state["allow"]:
            raise error

    view = store.cached(record(), authorize=authorize)
    assert view is not None
    assert view.read_bytes() == CONTENT
    assert view.read_bytes() == CONTENT
    assert len(calls) == 3
    state["allow"] = False
    with pytest.raises(ResourcePolicyError) as caught:
        view.read_bytes()
    assert caught.value is error
    with pytest.raises(ResourcePolicyError) as caught, view.materialize():
        pytest.fail("materialized revoked bytes")
    assert caught.value is error
    assert len(calls) == 5


def test_put_retains_an_authorizer_for_later_reads(store):
    state = {"allow": True}
    calls = []
    error = ResourcePolicyError("revoked")

    def authorize(record, origins):
        calls.append((record, origins))
        if not state["allow"]:
            raise error

    view = store.put(record(), DATA, authorize=authorize)
    assert view.read_bytes() == CONTENT
    assert len(calls) == 1
    state["allow"] = False
    with pytest.raises(ResourcePolicyError) as caught:
        view.read_bytes()
    assert caught.value is error
    with pytest.raises(TypeError, match="authorize"):
        store.put(record(), DATA, authorize=object())


def test_abandoned_lock_is_removed_and_live_lock_times_out(store, monkeypatch):
    lock = store.cache.root / "locks" / f"{DIGEST}.lock"
    lock.touch()
    then = time.time() - 61
    os.utime(lock, (then, then))
    assert store.put(record(), DATA).read_bytes() == CONTENT
    assert not lock.exists()
    lock.touch()
    ticks = iter((0.0, 1.0, 5.0))
    monkeypatch.setattr(cache, "_monotonic", lambda: next(ticks))
    with pytest.raises(TimeoutError, match=r"\b5\.0\b") as exc:
        store.put(record(), DATA)
    assert str(lock) in str(exc.value) and lock.exists()


def test_metadata_write_failure_releases_lock_and_keeps_old_evidence(store, monkeypatch):
    store.put(record(), DATA)
    previous = metadata_path(store).read_bytes()
    original = os.replace

    def fail_metadata(source, destination):
        if destination == metadata_path(store):
            raise OSError("metadata write failed")
        original(source, destination)

    monkeypatch.setattr(cache.os, "replace", fail_metadata)
    with pytest.raises(OSError, match="metadata write failed"):
        store.put(record(), DATA, provenance=evidence())
    assert metadata_path(store).read_bytes() == previous
    assert list(metadata_path(store).parent.iterdir()) == [metadata_path(store)]
    assert not list((store.cache.root / "locks").iterdir())
