"""Offline tests for the example families' shared source spine (no network).

The legacy self-contained families under ``examples/`` carry their own copy of
the pinned-source installer; these tests run against every copy so they cannot
drift. Synthetic specs mirror the two manifest section kinds; each legacy
family's real ``sources.toml`` is checked for shape without being installed.
The verified catalog families select canonical records instead.
"""

import hashlib
import io
import json
import tomllib
import zipfile
from importlib import import_module
from pathlib import Path

import pytest

FAMILIES = ["opendrive"]

# Each family pins exactly its own manifest sections; guard against an
# extraction bug or a copy-paste dragging another family's sources in.
EXPECTED_SECTIONS = {
    "opendrive": {"opendrive-schema", "opendrive-data"},
}


def _sources(family: str):
    return import_module(f"examples.{family}.common.sources")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_installers_are_byte_identical():
    """The four self-contained copies are one text; the family comes from its path."""
    root = Path(__file__).resolve().parents[1]
    texts = {
        family: (root / "examples" / family / "common" / "sources.py").read_text()
        for family in FAMILIES
    }
    reference = texts["opendrive"]
    for family, text in texts.items():
        assert text == reference, f"{family} installer drifted"


@pytest.fixture
def served(monkeypatch, request):
    """Serve local bytes at synthetic URLs by patching the family downloader."""
    try:
        family = request.node.callspec.params["family"]
    except (AttributeError, KeyError):
        pytest.fail("the served fixture requires @pytest.mark.parametrize('family', ...)")
    sources_module = _sources(family)
    table: dict[str, bytes] = {}

    def fake_download(url: str) -> bytes:
        if url not in table:
            raise sources_module.SourceVerificationError(f"not served: {url}")
        return table[url]

    monkeypatch.setattr(sources_module, "_download", fake_download)

    def add(name: str, data: bytes) -> str:
        url = f"https://synthetic.test/{name}"
        table.setdefault(url, data)
        return url

    return add


def _file_spec(url: str, name: str, digest: str, **overrides) -> dict:
    spec = {
        "name": f"synthetic-{name}",
        "kind": "files",
        "destination": "synthetic",
        "entry": name,
        "files": [{"path": name, "url": url, "sha256": digest}],
    }
    spec.update(overrides)
    return spec


@pytest.mark.parametrize("family", FAMILIES)
def test_manifest_sections_are_well_formed(family):
    specs = _sources(family).manifest()
    assert set(specs) == EXPECTED_SECTIONS[family], family
    for name, spec in specs.items():
        assert spec["kind"] in ("archive", "files"), (family, name)
        assert spec["destination"] and spec["entry"] and spec["license"] and spec["role"], (
            family,
            name,
        )
        if spec["kind"] == "files":
            assert spec["files"], name
            for file_spec in spec["files"]:
                assert not Path(file_spec["path"]).is_absolute(), (family, name)
                assert ".." not in Path(file_spec["path"]).parts, (family, name)
                assert len(file_spec["sha256"]) == 64, (family, name)
        else:
            assert len(spec["sha256"]) == 64, (family, name)
            assert spec["url"].startswith("https://"), (family, name)


@pytest.mark.parametrize("family", FAMILIES)
def test_install_files_section_verifies_and_reuses_without_network(family, tmp_path, served):
    sources = _sources(family)
    url = served("doc.xml", b"<doc/>")
    spec = _file_spec(url, "doc.xml", _sha(b"<doc/>"))
    target = sources.install(spec, cache_root=tmp_path)
    assert (target / "doc.xml").read_bytes() == b"<doc/>"
    marker = json.loads((target / f".{spec['name']}.verified.json").read_text())
    assert marker["files"] == {"doc.xml": _sha(b"<doc/>")}

    # The valid cache verifies without any download: a spec whose URL was
    # never served still succeeds because the network is never touched.
    unseeded = dict(spec)
    unseeded["files"] = [dict(spec["files"][0], url="https://synthetic.test/never-served")]
    assert sources.install(unseeded, cache_root=tmp_path) == target


@pytest.mark.parametrize("family", FAMILIES)
def test_install_rejects_digest_mismatch(family, tmp_path, served):
    sources = _sources(family)
    url = served("doc.xml", b"<doc/>")
    spec = _file_spec(url, "doc.xml", "0" * 64)
    with pytest.raises(sources.SourceVerificationError, match="digest mismatch"):
        sources.install(spec, cache_root=tmp_path)


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _archive_spec(url: str, digest: str, name: str = "synthetic-archive") -> dict:
    return {
        "name": name,
        "kind": "archive",
        "destination": name,
        "entry": "README.md",
        "url": url,
        "sha256": digest,
    }


@pytest.mark.parametrize("family", FAMILIES)
def test_install_archive_section(family, tmp_path, served):
    sources = _sources(family)
    archive = _zip_bytes({"a/x.xsd": b"<xs:schema/>", "README.md": b"readme"})
    spec = _archive_spec(served("bundle.zip", archive), _sha(archive))
    target = sources.install(spec, cache_root=tmp_path)
    assert (target / "a" / "x.xsd").read_bytes() == b"<xs:schema/>"

    tampered = _zip_bytes({"a/x.xsd": b"<evil/>", "README.md": b"readme"})
    bad = _archive_spec(served("bundle2.zip", tampered), _sha(archive), name="synthetic-other")
    with pytest.raises(sources.SourceVerificationError, match="digest mismatch"):
        sources.install(bad, cache_root=tmp_path)


@pytest.mark.parametrize("family", FAMILIES)
def test_install_rejects_zip_slip(family, tmp_path, served):
    sources = _sources(family)
    archive = _zip_bytes({"../escape.txt": b"nope", "README.md": b"readme"})
    spec = _archive_spec(served("slip.zip", archive), _sha(archive))
    with pytest.raises(sources.SourceVerificationError, match="unsafe archive member"):
        sources.install(spec, cache_root=tmp_path)


@pytest.mark.parametrize("family", FAMILIES)
def test_corrupt_cache_demands_force(family, tmp_path, served):
    sources = _sources(family)
    url = served("doc.xml", b"<doc/>")
    spec = _file_spec(url, "doc.xml", _sha(b"<doc/>"))
    target = sources.install(spec, cache_root=tmp_path)
    (target / "doc.xml").write_bytes(b"<tampered/>")
    with pytest.raises(sources.SourceVerificationError, match="--force"):
        sources.install(spec, cache_root=tmp_path)
    sources.install(spec, cache_root=tmp_path, force=True)
    assert (target / "doc.xml").read_bytes() == b"<doc/>"


@pytest.mark.parametrize("family", FAMILIES)
def test_localize_rewrites_absolute_imports_and_keeps_pristine(family, tmp_path):
    sources = _sources(family)
    root = tmp_path / "tree"
    (root / "citygml" / "2.0").mkdir(parents=True)
    (root / "gml" / "3.1.1" / "base").mkdir(parents=True)
    (root / "gml" / "3.1.1" / "base" / "gml.xsd").write_text("<xs:schema/>", encoding="utf-8")
    base = root / "citygml" / "2.0" / "cityGMLBase.xsd"
    original = (
        '<xs:schema schemaLocation="http://schemas.opengis.net/gml/3.1.1/base/gml.xsd" '
        'and="http://example.org/keep-me.xsd"/>'
    )
    base.write_text(original, encoding="utf-8")

    changed = sources.localize(root)
    assert changed == [base]
    rewritten = base.read_text(encoding="utf-8")
    assert 'schemaLocation="../../gml/3.1.1/base/gml.xsd"' in rewritten
    # Unknown hosts stay untouched rather than being rewritten blindly.
    assert 'and="http://example.org/keep-me.xsd"' in rewritten
    pristine = root / ".pristine" / "citygml" / "2.0" / "cityGMLBase.xsd"
    assert pristine.read_text(encoding="utf-8") == original
    # Localization is idempotent: the URL is gone, nothing new changes.
    assert sources.localize(root) == []


@pytest.mark.parametrize("family", FAMILIES)
def test_localize_honors_extra_map_for_sibling_rewrites(family, tmp_path):
    sources = _sources(family)
    root = tmp_path / "tree"
    root.mkdir()
    schema = root / "score.xsd"
    schema.write_text(
        '<xs:schema schemaLocation="http://www.musicxml.org/xsd/xml.xsd"/>', encoding="utf-8"
    )
    (root / "xml.xsd").write_text("<xs:schema/>", encoding="utf-8")
    changed = sources.localize(root, {"http://www.musicxml.org/xsd/xml.xsd": "xml.xsd"})
    assert changed == [schema]
    assert 'schemaLocation="xml.xsd"' in schema.read_text(encoding="utf-8")


@pytest.mark.parametrize("family", FAMILIES)
def test_require_cache_and_resolve_sample_hint_at_setup(family, monkeypatch, tmp_path):
    sources = _sources(family)
    # Point the family at an empty cache: the real .cache may be installed
    # on a developer machine, and these paths must still guide setup.
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    section = next(iter(sources.manifest()))
    with pytest.raises(FileNotFoundError, match="download_sources"):
        sources.require_cache(section)
    with pytest.raises(ValueError):
        sources.resolve_sample(section, "../../examples/xrechnung/sources.toml")
    with pytest.raises(FileNotFoundError):
        sources.resolve_sample(section, "missing.xml")


@pytest.mark.parametrize("family", ["bpmn", "citygml", "musicxml", "opendrive"])
def test_render_helpers_escape_and_wrap(family):
    render = import_module(f"examples.{family}.common.render")
    assert render.esc('<a href="x">&amp;</a>') == "&lt;a href=&quot;x&quot;&gt;&amp;amp;&lt;/a&gt;"
    assert render.num(1.0) == "1"
    assert render.num(-0.0001) == "0"
    assert render.num(2.567) == "2.57"
    out = render.svg("<rect/>", width=800, height=600)
    assert out.startswith('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600"')
    assert out.endswith('viewBox="0 0 800 600"><rect/></svg>')


def test_xrechnung_render_module_exposes_esc_only():
    render = import_module("examples.xrechnung.common.render")
    assert not hasattr(render, "num") and not hasattr(render, "svg")


def test_force_reinstall_repairs_a_mangled_pristine_copy(tmp_path, monkeypatch):
    """A --force reinstall must not keep stale .pristine bytes from a prior one."""
    sources = import_module("examples.opendrive.common.sources")
    payload = (
        b'<xs:schema schemaLocation="http://www.musicxml.org/xsd/xml.xsd">\r\n</xs:schema>\r\n'
    )
    companion = b"<xs:schema/>\r\n"
    spec = {
        "destination": "set",
        "kind": "files",
        "entry": "entry.xsd",
        "localize": True,
        "rewrite": {"http://www.musicxml.org/xsd/xml.xsd": "xml.xsd"},
        "files": [
            {
                "url": "https://example.invalid/entry.xsd",
                "path": "entry.xsd",
                "sha256": _sha(payload),
            },
            {
                "url": "https://example.invalid/xml.xsd",
                "path": "xml.xsd",
                "sha256": _sha(companion),
            },
        ],
    }
    served = {
        "https://example.invalid/entry.xsd": payload,
        "https://example.invalid/xml.xsd": companion,
    }
    monkeypatch.setattr(sources, "_download", served.__getitem__)
    sources.install(spec, cache_root=tmp_path, force=True)
    pristine = tmp_path / "set" / ".pristine" / "entry.xsd"
    assert pristine.read_bytes() == payload
    pristine.write_text("mangled", encoding="utf-8")
    with pytest.raises(sources.SourceVerificationError, match="corrupt cache"):
        sources.install(spec, cache_root=tmp_path)
    sources.install(spec, cache_root=tmp_path, force=True)
    sources.install(spec, cache_root=tmp_path)
    assert pristine.read_bytes() == payload


MUSICXML_RESOURCE = "catalog:pyxsd.official/resource/musicxml-4.0-xsd@4.0"


def test_musicxml_selects_only_the_verified_catalog_schema():
    root = Path(__file__).resolve().parents[1]
    selection = tomllib.loads(
        (root / "examples" / "musicxml" / "sources.toml").read_text(encoding="utf-8")
    )
    assert selection == {"musicxml-schema": {"resource": MUSICXML_RESOURCE}}
    sources = import_module("examples.musicxml.common.sources")
    assert sources.SOURCE_IDS == {"musicxml-schema": MUSICXML_RESOURCE}
    for name in (
        "resource",
        "materialize",
        "samples",
        "resolve_sample",
        "fetch_sources",
        "cache_root",
        "SETUP_HINT",
        "SETTINGS",
        "CACHE_ROOT",
    ):
        assert hasattr(sources, name), name
    assert sources.CACHE_ROOT is None
    assert "examples/musicxml/download_sources.py" in sources.SETUP_HINT
    assert MUSICXML_RESOURCE in sources.SETUP_HINT


@pytest.mark.parametrize(
    "relative",
    [
        "examples/musicxml/common/sources.py",
        "examples/musicxml/download_sources.py",
        "examples/musicxml/common/schemas.py",
    ],
)
def test_musicxml_family_has_no_legacy_cache_or_downloader_code(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (
        ".cache/",
        '".cache"',
        "urllib",
        "zipfile",
        "verified.json",
        "require_cache",
        "cache_path",
        "_download",
        "hashlib",
        "MIRROR_PREFIXES",
    ):
        assert forbidden not in text, (relative, forbidden)


BPMN_SCHEMA_COMMIT = "ee4826e5e76c2348a1510ef46a2f4ccd3b080e48"
BPMN_JS_COMMIT = "e7b7435ed60f662b3d80caaefe5dccba5d3a4c75"
BPMN_EXAMPLES_COMMIT = "e6a99f5c6741599476859c65c6c05a17e2186ae5"
BPMN_RESOURCE = "catalog:pyxsd.official/resource/"
BPMN_SCHEMA_SELECTION = {
    "bpmn-schema": {
        "entry": "BPMN20.xsd",
        "files": [
            ("BPMN20.xsd", f"{BPMN_RESOURCE}bpmn-2.0-bpmn20-xsd@{BPMN_SCHEMA_COMMIT}"),
            ("BPMNDI.xsd", f"{BPMN_RESOURCE}bpmn-2.0-bpmndi-xsd@{BPMN_SCHEMA_COMMIT}"),
            ("DC.xsd", f"{BPMN_RESOURCE}bpmn-2.0-dc-xsd@{BPMN_SCHEMA_COMMIT}"),
            ("DI.xsd", f"{BPMN_RESOURCE}bpmn-2.0-di-xsd@{BPMN_SCHEMA_COMMIT}"),
            ("Semantic.xsd", f"{BPMN_RESOURCE}bpmn-2.0-semantic-xsd@{BPMN_SCHEMA_COMMIT}"),
        ],
    },
    "bpmn-data": {
        "entry": "starter.bpmn",
        "files": [
            (
                "nested-subprocesses.bpmn",
                f"{BPMN_RESOURCE}bpmn-js-nested-subprocesses-bpmn@{BPMN_JS_COMMIT}",
            ),
            (
                "sequence-flows.bpmn",
                f"{BPMN_RESOURCE}bpmn-js-sequence-flows-bpmn@{BPMN_JS_COMMIT}",
            ),
            ("simple.bpmn", f"{BPMN_RESOURCE}bpmn-js-simple-bpmn@{BPMN_JS_COMMIT}"),
            (
                "starter.bpmn",
                f"{BPMN_RESOURCE}bpmn-js-examples-starter-bpmn@{BPMN_EXAMPLES_COMMIT}",
            ),
        ],
    },
}


def test_bpmn_selects_only_verified_catalog_resources():
    root = Path(__file__).resolve().parents[1]
    selection = tomllib.loads(
        (root / "examples" / "bpmn" / "sources.toml").read_text(encoding="utf-8")
    )
    assert selection == {
        name: {
            "entry": expected["entry"],
            "files": [{"path": path, "resource": resource} for path, resource in expected["files"]],
        }
        for name, expected in BPMN_SCHEMA_SELECTION.items()
    }
    sources = import_module("examples.bpmn.common.sources")
    assert {
        name: expected["entry"] for name, expected in BPMN_SCHEMA_SELECTION.items()
    } == sources.SECTION_ENTRIES
    assert {
        name: tuple(expected["files"]) for name, expected in BPMN_SCHEMA_SELECTION.items()
    } == sources.SECTION_FILES
    assert {
        name: tuple(resource for _, resource in expected["files"])
        for name, expected in BPMN_SCHEMA_SELECTION.items()
    } == sources.SOURCE_IDS
    for name in (
        "resource",
        "materialize",
        "samples",
        "resolve_sample",
        "fetch_sources",
        "cache_root",
        "SETUP_HINT",
        "SETTINGS",
        "CACHE_ROOT",
    ):
        assert hasattr(sources, name), name
    assert sources.CACHE_ROOT is None
    assert "examples/bpmn/download_sources.py" in sources.SETUP_HINT
    assert "--only bpmn-schema --only bpmn-data" in sources.SETUP_HINT
    for expected in BPMN_SCHEMA_SELECTION.values():
        for _, resource in expected["files"]:
            assert resource in sources.SETUP_HINT


@pytest.mark.parametrize(
    "relative",
    [
        "examples/bpmn/common/sources.py",
        "examples/bpmn/download_sources.py",
        "examples/bpmn/common/schemas.py",
    ],
)
def test_bpmn_family_has_no_legacy_cache_or_downloader_code(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (
        ".cache/",
        '".cache"',
        "urllib",
        "zipfile",
        "verified.json",
        "require_cache",
        "cache_path",
        "_download",
        "hashlib",
        "MIRROR_PREFIXES",
    ):
        assert forbidden not in text, (relative, forbidden)


@pytest.mark.parametrize(
    "relative",
    [
        "examples/bpmn/server.py",
        "examples/bpmn/render_svg.py",
        "examples/bpmn/common/render.py",
    ],
)
def test_bpmn_family_has_no_stale_cache_paths(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (".cache/", '".cache"'):
        assert forbidden not in text, (relative, forbidden)


CITYGML_ARCHIVE_REVISION = "2012-03-09"
CITYGML_GML_REVISION = "2026-11-03"
CITYGML_RESOURCE = "catalog:pyxsd.official/resource/"
CITYGML_SAMPLE_PATHS = (
    "citygml/examples/2.0/building/Building_LOD0-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_LOD1-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_LOD1-LocalEngineeringCRS.gml",
    "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_LOD3-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_LOD4-EPSG25832.gml",
    "citygml/examples/2.0/building/Building_and_garage_LOD2-EPSG25832.gml",
)


def test_citygml_selects_only_verified_catalog_resources():
    root = Path(__file__).resolve().parents[1]
    selection = tomllib.loads(
        (root / "examples" / "citygml" / "sources.toml").read_text(encoding="utf-8")
    )
    assert set(selection) == {"citygml-schema", "citygml-samples"}
    for spec in selection.values():
        assert set(spec) == {"entry", "files"}
        assert spec["files"]
        for item in spec["files"]:
            assert set(item) == {"path", "resource"}
            assert item["path"].isascii()
            assert not Path(item["path"]).is_absolute()
            assert ".." not in Path(item["path"]).parts
            assert item["resource"].startswith(CITYGML_RESOURCE)
    assert selection["citygml-schema"]["entry"] == "citygml/building/2.0/building.xsd"
    assert selection["citygml-samples"]["entry"] == (
        "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml"
    )
    schema_files = {item["path"]: item["resource"] for item in selection["citygml-schema"]["files"]}
    assert len(schema_files) == 54
    assert len(set(schema_files.values())) == 54
    assert "gml/3.1.1/base/gml.xsd" in schema_files
    assert "1999/xlink.xsd" in schema_files
    assert "election/external/xAL.xsd" in schema_files
    for path, resource in schema_files.items():
        revision = CITYGML_ARCHIVE_REVISION if path.startswith("citygml/") else CITYGML_GML_REVISION
        assert resource.startswith(CITYGML_RESOURCE)
        assert resource.endswith(f"@{revision}")
    sample_files = {
        item["path"]: item["resource"] for item in selection["citygml-samples"]["files"]
    }
    assert tuple(sample_files) == CITYGML_SAMPLE_PATHS
    for resource in sample_files.values():
        assert resource.startswith(CITYGML_RESOURCE)
        assert resource.endswith(f"@{CITYGML_ARCHIVE_REVISION}")

    sources = import_module("examples.citygml.common.sources")
    assert {name: spec["entry"] for name, spec in selection.items()} == sources.SECTION_ENTRIES
    assert {
        name: tuple((item["path"], item["resource"]) for item in spec["files"])
        for name, spec in selection.items()
    } == sources.SECTION_FILES
    assert {
        name: tuple(item["resource"] for item in spec["files"]) for name, spec in selection.items()
    } == sources.SOURCE_IDS
    for name in (
        "resource",
        "materialize",
        "samples",
        "resolve_sample",
        "fetch_sources",
        "cache_root",
        "SETUP_HINT",
        "SETTINGS",
        "CACHE_ROOT",
    ):
        assert hasattr(sources, name), name
    assert sources.CACHE_ROOT is None
    assert "examples/citygml/download_sources.py" in sources.SETUP_HINT
    assert "--only citygml-schema --only citygml-samples" in sources.SETUP_HINT


@pytest.mark.parametrize(
    "relative",
    [
        "examples/citygml/common/sources.py",
        "examples/citygml/download_sources.py",
        "examples/citygml/common/schemas.py",
    ],
)
def test_citygml_family_has_no_legacy_cache_or_downloader_code(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (
        ".cache/",
        '".cache"',
        "urllib",
        "zipfile",
        "verified.json",
        "require_cache",
        "cache_path",
        "_download",
        "hashlib",
        "MIRROR_PREFIXES",
    ):
        assert forbidden not in text, (relative, forbidden)


@pytest.mark.parametrize(
    "relative",
    [
        "examples/citygml/server.py",
        "examples/citygml/plan_svg.py",
        "examples/citygml/plot_city3d.py",
        "examples/citygml/common/render.py",
    ],
)
def test_citygml_family_has_no_stale_cache_paths(relative):
    path = Path(__file__).resolve().parents[1] / relative
    text = path.read_text(encoding="utf-8")
    for forbidden in (".cache/", '".cache"', "citygml-schemas"):
        assert forbidden not in text, (relative, forbidden)
