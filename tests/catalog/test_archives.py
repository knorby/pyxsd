import io
import json
import os
import stat
import struct
import sys
import zipfile
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from pathlib import Path, PureWindowsPath

import pytest

from pyxsd.catalog import (
    ArchiveEntry,
    CatalogDefinitionError,
    ManifestProvenance,
    PackageLocator,
    ResolvedArchive,
    ResourceCache,
    ResourceLimits,
    ResourceRecord,
    ResourceVerificationError,
    VerifiedResourceStore,
    resources,
)
from pyxsd.resource_policy import ResourceData, ResourcePolicyError

URL = "https://example.invalid/schema.zip"
FIRST = "schema/main.xsd"
SECOND = "schema/include.xsd"
UNICODE = "schema/caf\u00e9.xsd"
MAIN = b'<xs:include schemaLocation="include.xsd"/>'
INCLUDED = b"<schema/>"


def zip_bytes(entries, compression=zipfile.ZIP_STORED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


def zip_record(content, entry=FIRST, **fields):
    return replace(
        ResourceRecord(
            "example.demo",
            "zip",
            "1",
            media_type="application/zip",
            sha256=sha256(content).hexdigest(),
            url=URL,
            archive_entry=entry,
        ),
        **fields,
    )


def allow(record, origins):
    assert origins[0].chain[0] == record.url


@pytest.fixture
def store(tmp_path):
    return VerifiedResourceStore(ResourceCache(tmp_path / "cache"))


def test_cached_member_views_capture_digests_and_expose_sorted_read_only_entries(store):
    archive_bytes = zip_bytes(
        [(FIRST, MAIN), ("schema/", b""), (UNICODE, b"other"), (SECOND, INCLUDED)]
    )
    record = zip_record(archive_bytes)
    resource = store.put(record, ResourceData(URL, archive_bytes))
    archive = resource.archive
    assert archive is not None
    assert archive.entry_names == (UNICODE, SECOND, FIRST)
    assert tuple(archive.entries) == archive.entry_names
    assert archive.source == URL and archive.digest == record.sha256
    assert archive.record_id == record.id and archive.provenance is None
    assert resource.record_id == record.id and resource.archive_entry == FIRST
    assert resource.digest == sha256(MAIN).hexdigest() and resource.source_digest == record.sha256
    assert resource.read_bytes() == MAIN
    entry = archive.entries[FIRST]
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as source:
        info = source.getinfo(FIRST)
    assert entry == ArchiveEntry(FIRST, len(MAIN), info.CRC, info.date_time)
    with pytest.raises(FrozenInstanceError):
        entry.size = 0
    with pytest.raises(FrozenInstanceError):
        archive.entry_names = ()
    with pytest.raises(TypeError):
        archive.entries["unexpected"] = entry
    with pytest.raises(TypeError):
        ResolvedArchive()
    with pytest.raises(KeyError) as exc:
        archive.read_member("schema/")
    assert exc.value.args == ("schema/",)
    browsed = archive.read_member(SECOND)
    assert browsed.record_id is None and browsed.archive is archive
    assert browsed.origins == resource.origins and browsed.read_bytes() == INCLUDED
    assert browsed.source == resource.source
    assert browsed.base_directory == resource.base_directory
    assert browsed.package == resource.package
    other = archive.read_member(UNICODE)
    assert other.archive_entry == UNICODE and other.read_bytes() == b"other"
    metadata = json.loads((store.cache.root / "metadata" / f"{record.sha256}.json").read_bytes())
    assert metadata["entries"] == {
        FIRST: sha256(MAIN).hexdigest(),
        SECOND: sha256(INCLUDED).hexdigest(),
        UNICODE: sha256(b"other").hexdigest(),
    }
    assert store.cached(record, authorize=allow) == resource


def test_cached_member_rechecks_file_digest_without_repairing_it(store):
    content = zip_bytes([(FIRST, MAIN)])
    record = zip_record(content)
    member = store.put(record, ResourceData(URL, content))
    path = store.cache.root / "members" / record.sha256 / member.digest
    assert path.read_bytes() == MAIN
    path.write_bytes(b"tampered")
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        member.read_bytes()
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        store.cached(record, authorize=allow).read_bytes()
    assert path.read_bytes() == b"tampered"


def test_metadata_cannot_substitute_another_members_digest(store):
    content = zip_bytes([(FIRST, MAIN), (SECOND, INCLUDED)])
    record = zip_record(content)
    member = store.put(record, ResourceData(URL, content))
    secondary = member.archive.read_member(SECOND)
    path = store.cache.root / "metadata" / f"{record.sha256}.json"
    data = json.loads(path.read_bytes())
    data["entries"][FIRST] = secondary.digest
    path.write_text(json.dumps(data), encoding="utf-8")
    found = store.cached(record, authorize=allow)
    assert found.digest == member.digest and found.read_bytes() == MAIN


def test_member_digest_mismatch_leaves_verified_source_and_origin(store):
    content = zip_bytes([(FIRST, MAIN)])
    record = zip_record(content, entry_sha256="0" * 64)
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        store.put(record, ResourceData(URL, content))
    base = replace(record, archive_entry=None, entry_sha256=None)
    source = store.cached(base, authorize=allow)
    assert source.read_bytes() == content and source.archive is None
    entries = json.loads((store.cache.root / "metadata" / f"{record.sha256}.json").read_bytes())
    assert entries["entries"] == {}
    pinned = replace(record, entry_sha256=sha256(MAIN).hexdigest())
    assert store.cached(pinned, authorize=allow).read_bytes() == MAIN
    assert store.put(pinned, ResourceData(URL, content)).digest == pinned.entry_sha256


def test_missing_member_and_missing_archive_errors(store, tmp_path):
    content = zip_bytes([("schema/", b""), (SECOND, INCLUDED)])
    record = zip_record(content)
    assert store.cached(record, authorize=allow) is None
    with pytest.raises(ResourceVerificationError, match=FIRST):
        store.put(record, ResourceData(URL, content))
    with pytest.raises(ResourceVerificationError, match="no ZIP file entry 'schema'"):
        store.cached(replace(record, archive_entry="schema"), authorize=allow)
    with pytest.raises(FileNotFoundError):
        store.read_local(replace(record, url=None, path=str(tmp_path / "missing.zip")))


@pytest.mark.parametrize(
    "name", ["/absolute", "../parent", "schema\\child", "schema/./child", "nul\0name"]
)
def test_archive_rejects_unsafe_entry_names(store, name):
    placeholder = name.replace("\0", "X")
    content = zip_bytes([(FIRST, MAIN), (placeholder, b"ignored")])
    content = content.replace(placeholder.encode(), name.encode())
    with pytest.raises(ResourceVerificationError, match="entry") as exc:
        store.put(zip_record(content), ResourceData(URL, content))
    assert isinstance(exc.value.__cause__, CatalogDefinitionError)
    assert repr(name) in str(exc.value)


def test_archive_rejects_duplicate_names(store):
    with pytest.warns(UserWarning, match="Duplicate name"):
        content = zip_bytes([(FIRST, MAIN), (FIRST, INCLUDED)])
    with pytest.raises(ResourceVerificationError, match=f"duplicate.*{FIRST}"):
        store.put(zip_record(content), ResourceData(URL, content))


@pytest.mark.parametrize("mode", [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR])
def test_archive_rejects_non_regular_unix_modes(store, mode):
    entry = zipfile.ZipInfo(SECOND)
    entry.create_system = 3
    entry.external_attr = (mode | 0o755) << 16
    content = zip_bytes([(FIRST, MAIN), (entry, INCLUDED)])
    with pytest.raises(ResourceVerificationError, match=SECOND):
        store.put(zip_record(content), ResourceData(URL, content))


@pytest.mark.parametrize(
    ("field_offset", "value", "message"),
    [(8, 1, "encrypted"), (10, 0xFF, "compression")],
)
def test_archive_rejects_unreadable_entry_before_selection(store, field_offset, value, message):
    content = bytearray(zip_bytes([(FIRST, MAIN), (SECOND, INCLUDED)]))
    central = content.rindex(b"PK\x01\x02")
    struct.pack_into("<H", content, central + field_offset, value)
    archive = bytes(content)
    with pytest.raises(ResourceVerificationError, match=message) as exc:
        store.put(zip_record(archive), ResourceData(URL, archive))
    assert SECOND in str(exc.value)


def test_invalid_zip_is_only_an_error_when_a_member_is_requested(store):
    content = b"these bytes are not a ZIP"
    assert store.put(zip_record(content, None), ResourceData(URL, content)).archive is None
    with pytest.raises(ResourceVerificationError, match="ZIP") as exc:
        store.cached(zip_record(content), authorize=allow)
    assert isinstance(exc.value.__cause__, zipfile.BadZipFile)


def test_member_read_wraps_zip_crc_failure(store):
    content = zip_bytes([(FIRST, MAIN)]).replace(MAIN, b"x" * len(MAIN))
    with pytest.raises(ResourceVerificationError, match="ZIP") as exc:
        store.put(zip_record(content), ResourceData(URL, content))
    assert isinstance(exc.value.__cause__, zipfile.BadZipFile)


def test_selecting_one_member_does_not_read_its_siblings(store):
    content = zip_bytes([(FIRST, MAIN), (SECOND, INCLUDED)]).replace(INCLUDED, b"x" * len(INCLUDED))
    member = store.put(zip_record(content), ResourceData(URL, content))
    assert member.read_bytes() == MAIN
    with pytest.raises(ResourceVerificationError, match="Bad CRC"):
        member.archive.read_member(SECOND)


def test_member_read_wraps_unavailable_decompressor(store, monkeypatch):
    content = zip_bytes([(FIRST, MAIN)], compression=zipfile.ZIP_DEFLATED)
    error = NotImplementedError("decoder unavailable")

    def unavailable(*args):
        raise error

    monkeypatch.setattr(zipfile, "_get_decompressor", unavailable)
    with pytest.raises(ResourceVerificationError, match="ZIP") as exc:
        store.put(zip_record(content), ResourceData(URL, content))
    assert exc.value.__cause__ is error


@pytest.mark.parametrize(
    ("field", "limit"),
    [
        ("member_bytes", len(MAIN) - 1),
        ("total_bytes", len(MAIN)),
        ("max_entries", 2),
        ("expansion_ratio", 1.0),
    ],
)
def test_archive_index_checks_declared_limits(store, field, limit):
    limited = VerifiedResourceStore(store.cache, ResourceLimits(**{field: limit}))
    content = zip_bytes(
        [(FIRST, MAIN), ("schema/", b""), (SECOND, b"x" * 2048)], zipfile.ZIP_DEFLATED
    )
    with pytest.raises(ResourceVerificationError, match=rf"ResourceLimits\.{field}=") as exc:
        limited.put(zip_record(content), ResourceData(URL, content))
    assert exc.value.remediation.configuration_keys == (field,)
    assert str(zip_record(content).id) in str(exc.value)
    assert str(limit) in str(exc.value)


def test_archive_materialization_is_scoped_and_strips_executable_mode(store):
    entry = zipfile.ZipInfo(FIRST)
    entry.create_system = 3
    entry.external_attr = (stat.S_IFREG | 0o755) << 16
    content = zip_bytes([(entry, MAIN), ("empty/", b""), (SECOND, INCLUDED)])
    selected = store.put(zip_record(content), ResourceData(URL, content))
    archive = selected.archive
    with selected.materialize() as selection:
        assert selection.name == "main.xsd" and selection.read_bytes() == MAIN
        with pytest.raises(ValueError, match="consumer failed"), archive.materialize() as root:
            assert (root / FIRST).read_bytes() == MAIN
            assert (root / FIRST).parent.joinpath("include.xsd").read_bytes() == INCLUDED
            assert stat.S_IMODE((root / FIRST).stat().st_mode) == 0o644
            assert not (root / "empty").exists()
            raise ValueError("consumer failed")
        assert selection.exists() and not root.exists()
    assert not selection.exists()


def test_archive_materialization_rejects_file_directory_conflicts(store):
    content = zip_bytes([("schema", b"file"), (FIRST, MAIN)])
    archive = store.put(zip_record(content), ResourceData(URL, content)).archive
    with pytest.raises(ResourceVerificationError, match="conflicts"), archive.materialize():
        pytest.fail("materialized conflicting file and directory")


@pytest.mark.parametrize("name", ["D:/root.xsd", "schema.xsd:stream", "aux.xsd", "schema. "])
def test_archive_materialization_rejects_paths_that_windows_would_reinterpret(name):
    root = PureWindowsPath("C:/materialized")
    with pytest.raises(ResourceVerificationError, match="cannot be materialized safely"):
        resources._materialized_path(root, name)
    assert resources._materialized_path(root, FIRST) == root / FIRST


def test_materialized_file_limit_is_checked_before_extraction(store, monkeypatch):
    limited = VerifiedResourceStore(store.cache, ResourceLimits(max_materialized_files=1))
    content = zip_bytes([(FIRST, MAIN), (SECOND, INCLUDED)])
    archive = limited.put(zip_record(content), ResourceData(URL, content)).archive
    original = Path.open

    def trap(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            pytest.fail("write before checking the number of files")
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", trap)
    with (
        pytest.raises(ResourceVerificationError, match="max_materialized_files") as exc,
        archive.materialize(),
    ):
        pytest.fail("materialized above the limit")
    assert exc.value.remediation.configuration_keys == ("max_materialized_files",)


def test_extraction_opens_every_entry_for_exclusive_write(store, monkeypatch):
    content = zip_bytes([(FIRST, MAIN), (SECOND, INCLUDED)])
    archive = store.put(zip_record(content), ResourceData(URL, content)).archive
    original = Path.open
    opened = []

    def record(path, mode="r", *args, **kwargs):
        if "x" in mode:
            opened.append((path.name, mode))
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", record)
    with archive.materialize() as root:
        assert (root / FIRST).read_bytes() == MAIN
        assert (root / SECOND).read_bytes() == INCLUDED
    assert [name for name, _ in opened] == [SECOND.rsplit("/", 1)[-1], FIRST.rsplit("/", 1)[-1]]
    assert all(mode == "xb" for _, mode in opened)


@pytest.mark.parametrize("field", ["member_bytes", "total_bytes"])
def test_extraction_bounds_actual_bytes(store, monkeypatch, field):
    content = zip_bytes([(FIRST, b"one"), (SECOND, b"two")])
    limited = VerifiedResourceStore(store.cache, ResourceLimits(member_bytes=4, total_bytes=7))
    archive = limited.put(zip_record(content), ResourceData(URL, content)).archive
    original = zipfile.ZipExtFile.read

    def overrun(stream, n=-1):
        assert n == 5
        actual = original(stream, n)
        return actual + (b"xx" if field == "member_bytes" else b"x")

    monkeypatch.setattr(zipfile.ZipExtFile, "read", overrun)
    with pytest.raises(ResourceVerificationError, match=field) as exc, archive.materialize():
        pytest.fail("materialized over budget")
    assert exc.value.remediation.configuration_keys == (field,)


def test_local_archive_reverifies_source_and_never_populates_cache(store, tmp_path):
    content = zip_bytes([(FIRST, MAIN), (UNICODE, INCLUDED)])
    path = tmp_path / "archive.zip"
    path.write_bytes(content)
    record = zip_record(content, url=None, path=str(path), entry_sha256=sha256(MAIN).hexdigest())
    selected = store.read_local(record)
    assert selected.read_bytes() == MAIN
    assert selected.archive.read_member(UNICODE).read_bytes() == INCLUDED
    path.write_bytes(b"corrupt")
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        selected.read_bytes()
    with pytest.raises(ResourceVerificationError, match="SHA-256"), selected.archive.materialize():
        pytest.fail("materialized a corrupt source")
    for directory in ("objects/sha256", "metadata", "members"):
        assert not list((store.cache.root / directory).iterdir())


def test_package_paths_use_traversables_from_a_zip_import(store, tmp_path, monkeypatch):
    anchor = "_pyxsd_test_zip_resources"
    source = tmp_path / "package.zip"
    content = zip_bytes([(FIRST, MAIN), (SECOND, INCLUDED)])
    source.write_bytes(
        zip_bytes(
            [
                (f"{anchor}/__init__.py", b""),
                (f"{anchor}/data/archive.zip", content),
                (f"{anchor}/archive.zip", content),
            ]
        )
    )
    monkeypatch.syspath_prepend(os.fspath(source))
    try:
        for package, expected_source in (
            (PackageLocator(anchor, "data"), f"package:{anchor}:data/archive.zip"),
            (PackageLocator(anchor), f"package:{anchor}:archive.zip"),
        ):
            provenance = ManifestProvenance(
                "zip-package",
                sha256="0" * 64,
                manifest_revision="1",
                manifest_id="demo/archive",
                package=package,
            )
            record = zip_record(content, url=None, path="archive.zip")
            selected = store.read_local(record, provenance=provenance)
            assert selected.package == package and selected.base_directory is None
            assert selected.source == expected_source
            member = selected.archive.read_member(SECOND)
            assert member.source == selected.source
            assert member.package == selected.package
            assert member.base_directory == selected.base_directory
            assert member.read_bytes() == INCLUDED
            with pytest.raises(FileNotFoundError):
                store.read_local(replace(record, path="absent.zip"), provenance=provenance)
            limited = VerifiedResourceStore(
                store.cache, ResourceLimits(source_bytes=len(content) - 1)
            )
            with pytest.raises(ResourceVerificationError, match="source_bytes"):
                limited.read_local(record, provenance=provenance)
    finally:
        sys.modules.pop(anchor, None)
    assert not list((store.cache.root / "members").iterdir())


@pytest.mark.parametrize(
    ("name", "error", "message"),
    [
        ("absent.zip", FileNotFoundError, "is not a file"),
        pytest.param(
            "linked.zip",
            CatalogDefinitionError,
            "must not follow a symlink",
            marks=pytest.mark.skipif(sys.version_info < (3, 13), reason="ZIP symlink detection"),
        ),
        pytest.param(
            "dangling.zip",
            CatalogDefinitionError,
            "must not follow a symlink",
            marks=pytest.mark.skipif(sys.version_info < (3, 13), reason="ZIP symlink detection"),
        ),
    ],
)
def test_zip_package_resource_distinguishes_missing_members_and_symlinks(
    store, tmp_path, monkeypatch, name, error, message
):
    anchor = "_pyxsd_test_zip_links"
    source = tmp_path / "package.zip"
    content = zip_bytes([(FIRST, MAIN)])
    with zipfile.ZipFile(source, "w") as package:
        package.writestr(f"{anchor}/__init__.py", b"")
        package.writestr(f"{anchor}/archive.zip", content)
        for link, target in (("linked.zip", "archive.zip"), ("dangling.zip", "absent.zip")):
            entry = zipfile.ZipInfo(f"{anchor}/{link}")
            entry.create_system = 3
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            package.writestr(entry, target)
    monkeypatch.syspath_prepend(str(source))
    provenance = ManifestProvenance(
        "zip-package",
        sha256="0" * 64,
        manifest_revision="1",
        manifest_id="demo/archive",
        package=PackageLocator(anchor),
    )
    try:
        with pytest.raises(error, match=message):
            store.read_local(zip_record(content, url=None, path=name), provenance=provenance)
    finally:
        sys.modules.pop(anchor, None)


def test_cached_archive_member_reauthorizes_member_and_materialize(store):
    content = zip_bytes([(FIRST, MAIN), (SECOND, INCLUDED)])
    record = zip_record(content)
    store.put(record, ResourceData(URL, content))
    state = {"allow": True}
    error = ResourcePolicyError("revoked")

    def authorize(record, origins):
        assert origins[0].chain[0] == record.url
        if not state["allow"]:
            raise error

    view = store.cached(record, authorize=authorize)
    assert view is not None
    archive = view.archive
    assert archive is not None
    assert view.read_bytes() == MAIN
    member = archive.read_member(SECOND)
    assert member.read_bytes() == INCLUDED
    state["allow"] = False
    with pytest.raises(ResourcePolicyError) as caught:
        archive.read_member(SECOND)
    assert caught.value is error
    with pytest.raises(ResourcePolicyError) as caught, member.materialize():
        pytest.fail("materialized a revoked member")
    assert caught.value is error
    with pytest.raises(ResourcePolicyError) as caught:
        view.read_bytes()
    assert caught.value is error
    with pytest.raises(ResourcePolicyError) as caught, archive.materialize():
        pytest.fail("materialized a revoked archive")
    assert caught.value is error
