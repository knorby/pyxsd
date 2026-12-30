"""Benchmarks distinguish supported policy skips from unexpected failures."""

from contextlib import contextmanager

import pytest

pytest.importorskip("pydantic")

from benchmarks import mcp_workflows as benchmark
from benchmarks import musicxml_schema

from pyxsd.mcp.captures import InputPolicyError
from pyxsd.mcp.config import Limits


@contextmanager
def _musicxml_tree(root, schema_text="<xs:schema/>"):
    work = root / "musicxml"
    schemas = work / "schema"
    schemas.mkdir(parents=True)
    (schemas / "musicxml.xsd").write_text(schema_text, encoding="utf-8")
    (work / "instance.xml").write_text("<score>ok</score>", encoding="utf-8")
    yield work, "schema/musicxml.xsd"


def test_musicxml_unexpected_failure_is_not_a_successful_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(benchmark, "_musicxml_workdir", lambda: _musicxml_tree(tmp_path))

    def fail(*args):
        raise RuntimeError("benchmark harness broke")

    monkeypatch.setattr(benchmark, "_run", fail)
    with pytest.raises(RuntimeError, match="benchmark harness broke"):
        benchmark._musicxml_metrics(Limits(enforced=True))


def test_musicxml_policy_denial_is_an_explicit_unbenchmarked_result(tmp_path, monkeypatch):
    monkeypatch.setattr(benchmark, "_musicxml_workdir", lambda: _musicxml_tree(tmp_path))

    def deny(*args):
        raise InputPolicyError("dangerous_xml", "DTD is forbidden")

    monkeypatch.setattr(benchmark, "_run", deny)
    result = benchmark._musicxml_metrics(Limits(enforced=True))
    assert result["available"] is True
    assert result["benchmarked"] is False
    assert "dangerous_xml" in result["reason"]


def test_musicxml_missing_cache_points_to_existing_downloader(tmp_path, monkeypatch):
    monkeypatch.setattr(musicxml_schema, "CACHE", tmp_path / "empty-cache")
    result = benchmark._musicxml_metrics(Limits(enforced=True))
    assert result["available"] is False
    assert "tests.conformance.fetch musicxml" in result["reason"]


def test_musicxml_cached_schema_is_benchmarked_without_unrelated_files(tmp_path, monkeypatch):
    schema_text = (
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="score" type="xs:string"/></xs:schema>'
    )

    @contextmanager
    def with_unrelated():
        with _musicxml_tree(tmp_path, schema_text) as (work, schema_name):
            (work / "unrelated.txt").write_text("not an input", encoding="utf-8")
            yield work, schema_name

    monkeypatch.setattr(benchmark, "_musicxml_workdir", with_unrelated)
    result = benchmark._musicxml_metrics(Limits(enforced=True))
    assert result["available"] is True
    assert result["files"] == 2
    assert (result["cold_compiles"], result["warm_compiles"]) == (1, 0)


def test_musicxml_workdir_uses_verified_materialization(tmp_path, monkeypatch):
    from hashlib import sha256

    (tmp_path / "musicxml.xsd").write_bytes(b"<xs:schema/>")
    digest = sha256(b"<xs:schema/>").hexdigest()
    monkeypatch.setattr(musicxml_schema, "CACHE", tmp_path)
    monkeypatch.setattr(musicxml_schema, "UPSTREAM_DIGESTS", {"musicxml.xsd": digest})
    monkeypatch.setattr(musicxml_schema, "LOCAL_ENTRY_DIGEST", digest)
    with benchmark._musicxml_workdir() as (root, schema_name):
        assert root != tmp_path
        assert (root / "instance.xml").read_bytes() == musicxml_schema.INSTANCE
        assert (root / schema_name).read_bytes() == b"<xs:schema/>"
        assert schema_name == "schema/musicxml.xsd"
    assert not root.exists()
