"""Tests for the large-schema conformance corpus fetcher.

The corpus itself is downloaded on demand into a gitignored cache; these
tests cover the manifest's shape, the in-repo (``local``) entries, and the
cache directory's gitignore status, all without network access.
"""

from tests.conformance.fetch import SCHEMAS, cache_dir, entry_point


def test_manifest_entries_are_well_formed():
    for _name, entry in SCHEMAS.items():
        assert set(entry) >= {"url", "kind", "entry"}
        assert entry["kind"] in ("zip", "local", "xsd-closure")
        assert entry["entry"].endswith(".xsd")
        if entry["kind"] != "local":
            assert entry["url"].startswith("https://")
        else:
            assert entry["url"] is None


def test_manifest_covers_the_planned_corpora():
    assert set(SCHEMAS) >= {
        "fhir-single",
        "cda-r2",
        "ooxml-wml",
        "ooxml-sml",
        "musicxml",
    }


def test_local_entries_resolve_to_existing_files():
    for name in ("ooxml-wml", "ooxml-sml"):
        assert entry_point(name).is_file(), name


def test_musicxml_schema_offline_resolves_both_imported_namespaces():
    from io import BytesIO

    import pytest
    from benchmarks import musicxml_schema

    from pyxsd import ParseModes, Schema

    path = entry_point("musicxml")
    if not musicxml_schema.is_ready(path.parent):
        pytest.skip(musicxml_schema.SETUP_HINT)
    schema = Schema.compile(path, mode=ParseModes.NAMESPACED)
    assert not schema.parse(BytesIO(musicxml_schema.INSTANCE)).report.has_errors
    invalid = musicxml_schema.INSTANCE.replace(b' xlink:href="#example"', b"")
    assert schema.parse(BytesIO(invalid)).report.has_errors


def test_zip_entry_points_live_under_the_cache_dir():
    for name, entry in SCHEMAS.items():
        if entry["kind"] == "zip":
            assert entry_point(name).is_relative_to(cache_dir()), name


def test_cache_dir_is_gitignored():
    import subprocess

    # Create the directory first: the .gitignore pattern carries a
    # trailing slash (directories only), which git will not match
    # against a path that does not exist yet.
    cache_dir().mkdir(parents=True, exist_ok=True)
    result = subprocess.run(["git", "check-ignore", str(cache_dir())], capture_output=True)
    assert result.returncode == 0, f"cache dir not ignored: {cache_dir()}"


def test_entry_point_rejects_unknown_names():
    import pytest

    with pytest.raises(KeyError):
        entry_point("not-a-benchmark")


def test_interrupted_extraction_leaves_no_trusted_cache(tmp_path, monkeypatch):
    import zipfile

    import pytest
    from tests.conformance import fetch as fetch_mod

    archive = tmp_path / "bench.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("bench/entry.xsd", "<xs:schema/>")
        zipped.writestr("bench/extra.xsd", "<xs:schema/>")

    def partial_then_die(self, path=None, members=None, pwd=None):
        # Extract the first member, then simulate an interruption
        # (disk full, Ctrl-C) partway through the archive.
        self.extract(self.namelist()[0], path=path, pwd=pwd)
        raise KeyboardInterrupt

    monkeypatch.setattr(zipfile.ZipFile, "extractall", partial_then_die)
    target = tmp_path / "bench"
    with pytest.raises(KeyboardInterrupt):
        fetch_mod._extract(archive, target)
    # The final directory must not exist: the skip-if-present logic
    # must never trust a partially extracted corpus, and the staging
    # directory must not linger either.
    assert not target.exists()
    assert not target.with_name("bench.tmp").exists()


def test_musicxml_fetch_verifies_and_localizes_independent_schema_closure(tmp_path, monkeypatch):
    from hashlib import sha256

    from benchmarks import musicxml_schema
    from tests.conformance import fetch as fetch_mod

    cache = tmp_path / "cache"
    calls = []
    original = {
        "musicxml.xsd": b'"http://www.musicxml.org/xsd/xml.xsd" "http://www.musicxml.org/xsd/xlink.xsd"',
        "xml.xsd": b"<xml/>",
        "xlink.xsd": b"<xlink/>",
    }
    digest = {name: sha256(data).hexdigest() for name, data in original.items()}
    localized = b'"xml.xsd" "xlink.xsd"'
    monkeypatch.setattr(musicxml_schema, "UPSTREAM_DIGESTS", digest)
    monkeypatch.setattr(musicxml_schema, "LOCAL_ENTRY_DIGEST", sha256(localized).hexdigest())
    monkeypatch.setattr(fetch_mod, "cache_dir", lambda: cache)

    def download(url, destination):
        name = url.rsplit("/", 1)[-1]
        calls.append(name)
        destination.write_bytes(original[name])

    monkeypatch.setattr(fetch_mod, "_download", download)
    entry = cache / "musicxml" / "schema" / "musicxml.xsd"
    assert entry_point("musicxml") == entry and not calls
    assert fetch_mod.fetch("musicxml") == [entry]
    assert entry.read_bytes() == localized
    assert fetch_mod.fetch("musicxml") == [entry]
    assert calls == list(original)
    (entry.parent / "xml.xsd").unlink()
    assert fetch_mod.fetch("musicxml") == [entry]
    assert calls == list(original) * 2

    import pytest

    original["xlink.xsd"] = b"corrupted"
    with pytest.raises(ValueError, match=r"xlink\.xsd.*SHA-256"):
        fetch_mod.fetch("musicxml", force=True)
    assert musicxml_schema.is_ready(entry.parent)


def test_fetch_ensures_local_entries_and_rejects_missing(monkeypatch):
    import pytest
    from tests.conformance import fetch as fetch_mod

    assert fetch_mod.fetch("ooxml-wml") == [
        fetch_mod.REPO_ROOT / "examples" / "docx" / "schemas" / "wml.xsd"
    ]
    missing = dict(fetch_mod.SCHEMAS["ooxml-wml"], entry="missing.xsd", kind="local")
    monkeypatch.setattr(fetch_mod, "SCHEMAS", {**fetch_mod.SCHEMAS, "missing": missing})
    with pytest.raises(FileNotFoundError, match="benchmark schema missing"):
        fetch_mod.fetch("missing")


def test_fetch_downloads_zip_entry_with_stubbed_transport(tmp_path, monkeypatch):
    from tests.conformance import fetch as fetch_mod

    cache = tmp_path / "cache"
    monkeypatch.setattr(fetch_mod, "cache_dir", lambda: cache)
    entry = dict(fetch_mod.SCHEMAS["fhir-single"], entry="entry.xsd")
    monkeypatch.setattr(fetch_mod, "SCHEMAS", {**fetch_mod.SCHEMAS, "fhir-single": entry})
    calls = []

    def fake_download(url, dest):
        calls.append(("download", url))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"stub zip")

    def fake_extract(archive, target):
        calls.append(("extract", archive.name))
        target.mkdir(parents=True)
        (target / "entry.xsd").write_text("<xs:schema/>", encoding="utf-8")

    monkeypatch.setattr(fetch_mod, "_download", fake_download)
    monkeypatch.setattr(fetch_mod, "_extract", fake_extract)
    target = cache / "fhir-single" / "entry.xsd"
    assert fetch_mod.fetch("fhir-single") == [target]
    assert calls == [("download", entry["url"]), ("extract", "fhir-single.zip")]
    calls.clear()
    assert fetch_mod.fetch("fhir-single") == [target]
    assert calls == []
