"""Declarative XSD schema sources resolved from verified catalog resources."""

from __future__ import annotations

import importlib
import importlib.resources
import zipfile
from dataclasses import FrozenInstanceError
from hashlib import sha256
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from tests.test_remote_policy import FakeTransport, Resolver, response

from pyxsd import Extensions, ParseModes, Schema
from pyxsd.catalog import (
    Catalog,
    CatalogDefinitionError,
    CatalogRef,
    FileCatalogSource,
    ManifestReader,
    PackageCatalogSource,
    ResourceCache,
    ResourceLimits,
    ResourceUnavailable,
    ResourceVerificationError,
    SchemaAcquisition,
    SchemaBinding,
    SchemaRecord,
    SchemaResolver,
    SchemaSource,
    VerifiedResourceStore,
)
from pyxsd.extension_policy import ExtensionPolicy
from pyxsd.remote import RemoteResourcePolicy

ENTRY_RESOURCE = "catalog:demo/resource/entry@1"
IMPORTED_RESOURCE = "catalog:demo/resource/imported@1"
SCHEMA_ID = "catalog:demo/schema/embedded@1"
ORIGIN = "https://a.example"
ROOT_URL = f"{ORIGIN}/schema/entry.xsd"

HEADER = (
    'catalog_version = 1\nmanifest_id = "demo/schema"\n'
    'namespace = "demo"\nmanifest_revision = "1"\n'
)

ENTRY_XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:t="urn:imported" targetNamespace="urn:entry">
  <xs:import namespace="urn:imported" schemaLocation="imported.xsd"/>
  <xs:element name="root" type="t:Text"/>
</xs:schema>
"""
IMPORTED_XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
    targetNamespace="urn:imported">
  <xs:simpleType name="Text">
    <xs:restriction base="xs:string"/>
  </xs:simpleType>
</xs:schema>
"""
SIMPLE_XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="root" type="xs:string"/>
</xs:schema>
"""
VALID_XML = "<root xmlns='urn:entry'>hello</root>"
INVALID_XML = "<root xmlns='urn:entry'><unexpected/></root>"


def resource_block(
    name: str,
    *,
    path: str | None = None,
    url: str | None = None,
    content: bytes,
    revision: str = "1",
    sha: str | None = None,
    byte_size: int | None = None,
    extra: str = "",
) -> str:
    location = f"url = {url!r}" if url is not None else f"path = {path!r}"
    size = f"byte_size = {byte_size}\n" if byte_size is not None else ""
    return (
        f"[resources.{name}]\nrevision = {revision!r}\n{location}\n"
        f"sha256 = {sha or sha256(content).hexdigest()!r}\n"
        f'media_type = "application/xml"\n{size}{extra}\n'
    )


def schema_block(name: str = "embedded", **fields: str) -> str:
    lines = [
        f"[schemas.{name}]",
        'revision = "1"',
        'language = "xsd"',
        'resource = "resource/entry@1"',
    ]
    lines.extend(f"{key} = {value}" for key, value in fields.items())
    return "\n".join(lines) + "\n"


def embedded_files() -> dict[str, bytes]:
    return {
        "assets/entry.xsd": ENTRY_XSD,
        "assets/imported.xsd": IMPORTED_XSD,
    }


def embedded_manifest(
    *,
    extra_resources: str = "",
    extra_schema: str = "",
) -> bytes:
    body = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=ENTRY_XSD)
        + resource_block("imported", path="assets/imported.xsd", content=IMPORTED_XSD)
        + extra_resources
        + schema_block(closure='["resource/entry@1", "resource/imported@1"]')
        + extra_schema
    )
    return body.encode("utf-8")


def write_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest: bytes,
    files: dict[str, bytes] | None = None,
    *,
    zipped: bool = False,
) -> str:
    anchor = f"_xsd_pkg_{uuid4().hex}"
    contents = {"__init__.py": b"", "core.toml": manifest}
    contents.update(files or {})
    if zipped:
        archive = tmp_path / f"{anchor}.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            for name, data in contents.items():
                bundle.writestr(f"{anchor}/{name}", data)
        monkeypatch.syspath_prepend(str(archive))
    else:
        package = tmp_path / anchor
        package.mkdir()
        for name, data in contents.items():
            target = package / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    return anchor


def package_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest: bytes,
    files: dict[str, bytes] | None = None,
    *,
    zipped: bool = False,
) -> tuple[Catalog, str]:
    anchor = write_package(tmp_path, monkeypatch, manifest, files, zipped=zipped)
    return Catalog.load([PackageCatalogSource(anchor)]), anchor


@pytest.fixture
def embedded_catalog(tmp_path, monkeypatch):
    return package_catalog(tmp_path, monkeypatch, embedded_manifest(), embedded_files())


def test_embedded_xsd_fetches_and_compiles_offline(tmp_path, monkeypatch, embedded_catalog):
    catalog, anchor = embedded_catalog
    cache = tmp_path / "cache"
    source = catalog.schema_source(SCHEMA_ID, cache_root=cache)
    assert not cache.exists()
    assert source.record is catalog.get(SCHEMA_ID)
    assert source.schema is source.record
    assert [record.id for record in source.closure] == [
        catalog.resolve(ENTRY_RESOURCE).id,
        catalog.resolve(IMPORTED_RESOURCE).id,
    ]
    assert source.binding is not None and source.binding.preset == "namespaced"
    assert source.acquisition is None and source.resolver is None
    views = source.fetch()
    assert [view.record_id for view in views] == [
        catalog.resolve(ENTRY_RESOURCE).id,
        catalog.resolve(IMPORTED_RESOURCE).id,
    ]
    assert [view.source for view in views] == [
        f"package:{anchor}:assets/entry.xsd",
        f"package:{anchor}:assets/imported.xsd",
    ]
    schema = source.compile()
    assert isinstance(schema, Schema)
    assert schema.mode == ParseModes.NAMESPACED
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert schema.parse(StringIO(INVALID_XML)).report.has_errors


def test_zip_imported_package_compiles_without_working_directory(tmp_path, monkeypatch):
    catalog, _ = package_catalog(
        tmp_path, monkeypatch, embedded_manifest(), embedded_files(), zipped=True
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert schema.parse(StringIO(INVALID_XML)).report.has_errors


def test_manifest_relative_local_closure_ignores_working_directory(tmp_path, monkeypatch):
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    (schemas / "entry.xsd").write_bytes(ENTRY_XSD)
    (schemas / "imported.xsd").write_bytes(IMPORTED_XSD)
    manifest = schemas / "catalog.toml"
    manifest.write_bytes(
        HEADER.encode()
        + resource_block("entry", path="entry.xsd", content=ENTRY_XSD).encode()
        + resource_block("imported", path="imported.xsd", content=IMPORTED_XSD).encode()
        + schema_block(closure='["resource/entry@1", "resource/imported@1"]').encode()
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors


def test_closure_defaults_to_entry_and_rejects_duplicates_and_missing_entry(
    tmp_path,
):
    record = SchemaRecord(
        "demo",
        "embedded",
        "1",
        language="xsd",
        resource="resource/entry@1",
    )
    assert record.closure == (record.resource,)

    resources = resource_block("entry", path="entry.xsd", content=ENTRY_XSD)
    cases = [
        (
            schema_block(closure='["resource/entry@1", "resource/entry@1"]'),
            "/schemas/embedded/closure/1",
            "duplicate",
        ),
        (
            schema_block(closure="[]"),
            "/schemas/embedded/closure",
            "entry resource",
        ),
        (
            schema_block(closure='["resource/other@1"]'),
            "/schemas/embedded/closure",
            "entry resource",
        ),
        (
            schema_block(closure='["format/other@1"]'),
            "/schemas/embedded/closure/0",
            "resource record",
        ),
        (
            schema_block(closure='["resource/entry@1", 1]'),
            "/schemas/embedded/closure/1",
            "CatalogRef|resource",
        ),
    ]
    for index, (schema_text, pointer, message) in enumerate(cases):
        with pytest.raises(CatalogDefinitionError, match=message) as caught:
            ManifestReader.read(
                (HEADER + resources + schema_text).encode(),
                source_id=f"closure-{index}.toml",
            )
        assert caught.value.pointer == pointer

    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER + resources + schema_block(closure='["resource/entry@1", "resource/missing@1"]')
        ).encode()
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([FileCatalogSource(manifest)])
    assert caught.value.path == ("closure", 1)


def test_binding_selection_validation_and_compile_mode(tmp_path, monkeypatch):
    manifest = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=ENTRY_XSD)
        + resource_block("imported", path="assets/imported.xsd", content=IMPORTED_XSD)
        + schema_block(
            closure='["resource/entry@1", "resource/imported@1"]',
            binding='{ preset = "lax", facets = "off", namespaces = "strict" }',
        )
    ).encode()
    catalog, _ = package_catalog(tmp_path, monkeypatch, manifest, embedded_files())
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    binding = source.binding
    assert isinstance(binding, SchemaBinding)
    assert binding.preset == "lax"
    assert binding.overrides == {"facets": "off", "namespaces": "strict"}
    expected = ParseModes.LAX.replace(facets="off", namespaces="strict")
    assert binding.to_policy() == expected
    schema = source.compile()
    assert schema.mode == expected

    resources = resource_block("entry", path="entry.xsd", content=ENTRY_XSD)
    bad_cases = [
        (
            schema_block(binding='{ preset = "unknown" }'),
            "/schemas/embedded/binding/preset",
        ),
        (
            schema_block(binding='{ preset = "strict", bogus = "x" }'),
            "/schemas/embedded/binding/bogus",
        ),
        (
            schema_block(binding='{ preset = "strict", namespaces = "bad" }'),
            "/schemas/embedded/binding/namespaces",
        ),
        (schema_block(binding='"strict"'), "/schemas/embedded/binding"),
        (
            '[schemas.embedded]\nrevision = "1"\nlanguage = "rng"\n'
            'resource = "resource/entry@1"\nbinding = { preset = "strict" }\n',
            "/schemas/embedded/binding",
        ),
    ]
    for schema_text, pointer in bad_cases:
        with pytest.raises(CatalogDefinitionError) as caught:
            ManifestReader.read(
                (HEADER + resources + schema_text).encode(),
                source_id="bad-schema.toml",
            )
        assert caught.value.pointer == pointer

    for value, pointer, expected in (
        ('"declared"', None, "declared"),
        ('"other"', "/schemas/embedded/extensions", None),
        ("1", "/schemas/embedded/extensions", None),
    ):
        data = (HEADER + resources + schema_block(extensions=value)).encode()
        if pointer is None:
            parsed = ManifestReader.read(data, source_id="extensions.toml")
            record = next(
                item for item in parsed.records.values() if isinstance(item, SchemaRecord)
            )
            assert record.extensions == expected
            continue
        with pytest.raises(CatalogDefinitionError) as caught:
            ManifestReader.read(data, source_id="bad-extensions.toml")
        assert caught.value.pointer == pointer

    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaBinding("bad")
    assert caught.value.path == ("preset",)
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaBinding("strict", {"unknown": "off"})
    assert caught.value.path == ("overrides", "unknown")
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaBinding("strict", {"facets": "bad"})
    assert caught.value.path == ("overrides", "facets")
    with pytest.raises(CatalogDefinitionError, match="preset"):
        SchemaBinding(1)
    assert SchemaBinding().to_policy() == ParseModes.NAMESPACED


@pytest.mark.parametrize(
    ("preset", "expected"),
    [
        ("strict", ParseModes.STRICT),
        ("lax", ParseModes.LAX),
        ("namespaced", ParseModes.NAMESPACED),
        ("lax-namespaced", ParseModes.LAX_NAMESPACED),
    ],
)
def test_binding_supports_all_presets_and_override_fields(preset, expected):
    assert SchemaBinding(preset).to_policy() == expected
    overrides = {
        "invalid_value": "raw",
        "unresolved_type": "generic",
        "undeclared_content": "generic",
        "whitespace": "compat",
        "namespaces": "legacy",
        "facets": "off",
    }
    policy = SchemaBinding(preset, overrides).to_policy()
    assert policy == expected.replace(**overrides)
    assert (
        policy.invalid_value,
        policy.unresolved_type,
        policy.undeclared_content,
        policy.whitespace,
        policy.namespaces,
        policy.facets,
    ) == ("raw", "generic", "generic", "compat", "legacy", "off")


def test_acquisition_validation_reports_exact_pointers():
    resources = resource_block("entry", path="entry.xsd", content=ENTRY_XSD)
    bad_cases = [
        (
            '{ origins = ["http://a.example"], max_response_bytes = 10 }',
            "/schemas/embedded/acquisition/origins/0",
        ),
        (
            '{ origins = ["https://user@a.example"], max_response_bytes = 10 }',
            "/schemas/embedded/acquisition/origins/0",
        ),
        (
            '{ origins = ["https://a.example/path"], max_response_bytes = 10 }',
            "/schemas/embedded/acquisition/origins/0",
        ),
        (
            '{ origins = ["https://a.example/%zz"], max_response_bytes = 10 }',
            "/schemas/embedded/acquisition/origins/0",
        ),
        (
            '{ origins = ["https://a.example:0"], max_response_bytes = 10 }',
            "/schemas/embedded/acquisition/origins/0",
        ),
        (
            '{ origins = ["https://[::1"], max_response_bytes = 10 }',
            "/schemas/embedded/acquisition/origins/0",
        ),
        (
            '{ origins = ["https://a.example", "https://a.example"], max_response_bytes = 10 }',
            "/schemas/embedded/acquisition/origins/1",
        ),
        (
            '{ origins = "https://a.example", max_response_bytes = 10 }',
            "/schemas/embedded/acquisition/origins",
        ),
        (
            '{ origins = ["https://a.example"], max_response_bytes = 0 }',
            "/schemas/embedded/acquisition/max_response_bytes",
        ),
        (
            '{ origins = ["https://a.example"], max_response_bytes = true }',
            "/schemas/embedded/acquisition/max_response_bytes",
        ),
        (
            '{ origins = ["https://a.example"], max_response_bytes = 10, extra = 1 }',
            "/schemas/embedded/acquisition/extra",
        ),
        ('"bad"', "/schemas/embedded/acquisition"),
    ]
    for value, pointer in bad_cases:
        with pytest.raises(CatalogDefinitionError) as caught:
            ManifestReader.read(
                (HEADER + resources + schema_block(acquisition=value)).encode(),
                source_id="acquisition.toml",
            )
        assert caught.value.pointer == pointer

    acquisition = SchemaAcquisition(("HTTPS://A.EXAMPLE:443/",), 1024)
    assert acquisition.origins == ("https://a.example",)
    assert acquisition.max_response_bytes == 1024
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaAcquisition(("ftp://a.example",))
    assert caught.value.path == ("origins", 0)
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaAcquisition(max_response_bytes=0)
    assert caught.value.path == ("max_response_bytes",)
    with pytest.raises(CatalogDefinitionError, match="origins"):
        SchemaAcquisition("https://a.example")


def test_acquisition_rejects_invalid_ipv6_origin(monkeypatch):
    from urllib.parse import SplitResult

    import pyxsd.catalog.records as catalog_records

    def split_without_validation(value):
        assert value == "https://[1:2:3]"
        return SplitResult("https", "[1:2:3]", "", "", "")

    monkeypatch.setattr(catalog_records, "urlsplit", split_without_validation)
    with pytest.raises(CatalogDefinitionError, match="origins") as caught:
        SchemaAcquisition(("https://[1:2:3]",))
    assert caught.value.path == ("origins", 0)


def test_resolver_validation_and_deferred_compile_error(tmp_path, monkeypatch):
    valid = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=ENTRY_XSD)
        + resource_block(
            "catalog",
            url="https://schemas.example/catalog.xml",
            content=b"<catalog/>",
        )
        + schema_block(resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1" }')
    ).encode()
    parsed = ManifestReader.read(valid, source_id="resolver.toml")
    record = next(item for item in parsed.records.values() if isinstance(item, SchemaRecord))
    assert isinstance(record.resolver, SchemaResolver)
    assert record.resolver.kind == "oasis-xml-catalog"
    assert record.resolver.resource is not None
    assert record.resolver.resource.name == "catalog"

    base_resources = resource_block("entry", path="entry.xsd", content=ENTRY_XSD)
    bad_cases = [
        (
            '{ kind = "unknown", resource = "resource/entry@1" }',
            "/schemas/embedded/resolver/kind",
        ),
        (
            '{ kind = "oasis-xml-catalog" }',
            "/schemas/embedded/resolver/resource",
        ),
        (
            '{ kind = "oasis-xml-catalog", resource = "format/entry@1" }',
            "/schemas/embedded/resolver/resource",
        ),
        (
            '{ kind = "oasis-xml-catalog", resource = "resource/entry@1", extra = 1 }',
            "/schemas/embedded/resolver/extra",
        ),
        (
            '{ kind = "oasis-xml-catalog", resource = "resource/entry@1", base_uri = " " }',
            "/schemas/embedded/resolver/base_uri",
        ),
        ('"bad"', "/schemas/embedded/resolver"),
    ]
    for value, pointer in bad_cases:
        with pytest.raises(CatalogDefinitionError) as caught:
            ManifestReader.read(
                (HEADER + base_resources + schema_block(resolver=value)).encode(),
                source_id="bad-resolver.toml",
            )
        assert caught.value.pointer == pointer

    catalog, _ = package_catalog(
        tmp_path,
        monkeypatch,
        valid,
        {"assets/entry.xsd": ENTRY_XSD, "catalog.xml": b"<catalog/>"},
    )
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(CatalogDefinitionError, match=r"resolver|oasis"):
        source.compile()

    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaResolver("other", resource="resource/entry@1")
    assert caught.value.path == ("kind",)
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaResolver("oasis-xml-catalog")
    assert caught.value.path == ("resource",)
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaResolver("oasis-xml-catalog", resource=" ")
    assert caught.value.path == ("resource",)
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaResolver(
            "oasis-xml-catalog", resource=CatalogRef.parse("catalog:demo/format/entry@1")
        )
    assert caught.value.path == ("resource",)


def test_resolver_reference_must_resolve(tmp_path):
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", path="entry.xsd", content=ENTRY_XSD)
            + schema_block(
                resolver='{ kind = "oasis-xml-catalog", resource = "resource/missing@1" }'
            )
        ).encode()
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([FileCatalogSource(manifest)])
    assert caught.value.path == ("resolver", "resource")


def test_unsupported_direct_compile_languages(tmp_path):
    for language in ("rng", "rnc", "schematron", "nvdl", "json-schema"):
        manifest = tmp_path / f"{language}.toml"
        manifest.write_bytes(
            (
                HEADER
                + resource_block("entry", path="entry.xsd", content=ENTRY_XSD)
                + f'[schemas.embedded]\nrevision = "1"\nlanguage = {language!r}\n'
                + 'resource = "resource/entry@1"\n'
            ).encode()
        )
        catalog = Catalog.load([FileCatalogSource(manifest)])
        source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
        with pytest.raises(CatalogDefinitionError, match=r"language|supported"):
            source.compile()


def test_compile_rejects_deferred_declared_extensions(tmp_path, monkeypatch):
    manifest = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=ENTRY_XSD)
        + resource_block("imported", path="assets/imported.xsd", content=IMPORTED_XSD)
        + schema_block(
            closure='["resource/entry@1", "resource/imported@1"]',
            extensions='"declared"',
        )
    ).encode()
    catalog, _ = package_catalog(tmp_path, monkeypatch, manifest, embedded_files())
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    grammar_only = source.compile()
    assert not grammar_only.parse(StringIO(VALID_XML)).report.has_errors
    with pytest.raises(CatalogDefinitionError, match="declared"):
        source.compile(extensions="declared")


def test_wrong_digest_and_size_fail_closed(tmp_path, monkeypatch):
    files = embedded_files()
    bad_manifest = embedded_manifest().replace(
        sha256(ENTRY_XSD).hexdigest().encode(), ("0" * 64).encode(), 1
    )
    catalog, _ = package_catalog(tmp_path, monkeypatch, bad_manifest, files)
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "digest-cache")
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        source.fetch()
    with pytest.raises(ResourceVerificationError, match="SHA-256"):
        source.compile()

    manifest = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=ENTRY_XSD, byte_size=1)
        + resource_block("imported", path="assets/imported.xsd", content=IMPORTED_XSD)
        + schema_block(closure='["resource/entry@1", "resource/imported@1"]')
    ).encode()
    catalog, _ = package_catalog(tmp_path, monkeypatch, manifest, files)
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "size-cache")
    with pytest.raises(ResourceVerificationError, match="byte_size"):
        source.fetch()
    with pytest.raises(ResourceVerificationError, match="byte_size"):
        source.compile()


def test_path_escape_and_undeclared_relative_dependencies_fail_closed(tmp_path, monkeypatch):
    manifest = tmp_path / "escape.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", path="../outside.xsd", content=ENTRY_XSD)
            + schema_block()
        ).encode()
    )
    with pytest.raises(CatalogDefinitionError, match="path") as caught:
        Catalog.load([FileCatalogSource(manifest)])
    assert caught.value.pointer == "/resources/entry/path"

    for target in (b"../outside.xsd", b"/outside.xsd"):
        escape_xsd = ENTRY_XSD.replace(b"imported.xsd", target)
        escape_manifest = (
            HEADER + resource_block("entry", path="entry.xsd", content=escape_xsd) + schema_block()
        ).encode()
        catalog, _ = package_catalog(
            tmp_path, monkeypatch, escape_manifest, {"entry.xsd": escape_xsd}
        )
        source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
        with pytest.raises(CatalogDefinitionError, match=r"escape|declared"):
            source.compile()

    undeclared_manifest = (
        HEADER + resource_block("entry", path="entry.xsd", content=ENTRY_XSD) + schema_block()
    ).encode()
    catalog, _ = package_catalog(
        tmp_path,
        monkeypatch,
        undeclared_manifest,
        {"entry.xsd": ENTRY_XSD},
    )
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache2")
    with pytest.raises(CatalogDefinitionError, match=r"closure|declared"):
        source.compile()


def test_local_relative_dependency_must_be_declared_in_closure(tmp_path, monkeypatch):
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    (schemas / "entry.xsd").write_bytes(ENTRY_XSD)
    manifest = schemas / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER + resource_block("entry", path="entry.xsd", content=ENTRY_XSD) + schema_block()
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(CatalogDefinitionError, match=r"closure|declared"):
        source.compile()


def test_local_relative_parent_escape_is_rejected(tmp_path):
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    outside = ENTRY_XSD.replace(b"imported.xsd", b"../outside.xsd")
    (schemas / "entry.xsd").write_bytes(outside)
    manifest = schemas / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER + resource_block("entry", path="entry.xsd", content=outside) + schema_block()
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(CatalogDefinitionError, match=r"closure|declared|escape"):
        source.compile()


def test_catalog_id_import_outside_closure_is_rejected(tmp_path, monkeypatch):
    catalog_id_xsd = ENTRY_XSD.replace(
        b'schemaLocation="imported.xsd"',
        b'schemaLocation="catalog:demo/resource/imported@1"',
    )
    files = {
        "assets/entry.xsd": catalog_id_xsd,
        "assets/imported.xsd": IMPORTED_XSD,
    }
    manifest = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=catalog_id_xsd)
        + resource_block("imported", path="assets/imported.xsd", content=IMPORTED_XSD)
        + schema_block()
    ).encode()
    catalog, _ = package_catalog(tmp_path, monkeypatch, manifest, files)
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(CatalogDefinitionError, match=r"closure|declared"):
        source.compile()

    manifest_with_closure = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=catalog_id_xsd)
        + resource_block("imported", path="assets/imported.xsd", content=IMPORTED_XSD)
        + schema_block(closure='["resource/entry@1", "resource/imported@1"]')
    ).encode()
    catalog, _ = package_catalog(tmp_path, monkeypatch, manifest_with_closure, files)
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache2")
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors


def test_remote_relative_import_compiles_offline_from_cached_closure(tmp_path):
    imported_url = f"{ORIGIN}/schema/imported.xsd"
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", url=ROOT_URL, content=ENTRY_XSD)
            + resource_block("imported", url=imported_url, content=IMPORTED_XSD)
            + schema_block(
                closure='["resource/entry@1", "resource/imported@1"]',
                acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }',
            )
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport(
        {
            ROOT_URL: response(ROOT_URL, ENTRY_XSD),
            imported_url: response(imported_url, IMPORTED_XSD),
        }
    )
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    views = source.fetch()
    assert [str(view.record_id) for view in views] == [ENTRY_RESOURCE, IMPORTED_RESOURCE]
    assert transport.requests == [ROOT_URL, imported_url]
    schema = source.compile()
    assert transport.requests == [ROOT_URL, imported_url]
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert schema.parse(StringIO(INVALID_XML)).report.has_errors


def test_remote_relative_dependency_must_be_declared_in_closure(tmp_path):
    imported_url = f"{ORIGIN}/schema/imported.xsd"
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", url=ROOT_URL, content=ENTRY_XSD)
            + resource_block("imported", url=imported_url, content=IMPORTED_XSD)
            + schema_block(
                acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }'
            )
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, ENTRY_XSD)})
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    source.fetch()
    with pytest.raises(CatalogDefinitionError, match=r"closure|declared"):
        source.compile()


def test_closure_local_url_lookup_prefers_closure_record(tmp_path):
    imported_url = f"{ORIGIN}/schema/imported.xsd"
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", url=ROOT_URL, content=ENTRY_XSD)
            + resource_block("aaa", url=imported_url, content=IMPORTED_XSD)
            + resource_block("imported", url=imported_url, content=IMPORTED_XSD)
            + schema_block(
                closure='["resource/entry@1", "resource/imported@1"]',
                acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }',
            )
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport(
        {
            ROOT_URL: response(ROOT_URL, ENTRY_XSD),
            imported_url: response(imported_url, IMPORTED_XSD),
        }
    )
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    source.fetch()
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert transport.requests == [ROOT_URL, imported_url]


def test_remote_unknown_relative_dependency_is_unavailable_offline(tmp_path):
    missing_xsd = ENTRY_XSD.replace(b"imported.xsd", b"missing.xsd")
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", url=ROOT_URL, content=missing_xsd)
            + schema_block(
                acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }'
            )
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, missing_xsd)})
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    source.fetch()
    with pytest.raises(ResourceUnavailable):
        source.compile()
    assert transport.requests == [ROOT_URL]


def test_remote_without_host_policy_uses_declared_limits_and_ipv6_origin(tmp_path):
    url = "https://[::1]:8443/schema.xsd"
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", url=url, content=SIMPLE_XSD)
            + schema_block(
                acquisition='{ origins = ["https://[::1]:8443"], max_response_bytes = 2048 }'
            )
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(ResourceUnavailable) as caught:
        source.compile()
    assert caught.value.remediation is not None
    assert "Catalog.fetch" in caught.value.remediation.summary


@pytest.mark.parametrize(
    ("acquisition", "keys"),
    [
        (None, ("acquisition",)),
        ('{ origins = ["https://a.example"] }', ("acquisition.max_response_bytes",)),
        ("{ max_response_bytes = 1024 }", ("acquisition.origins",)),
        ("{}", ("acquisition.origins", "acquisition.max_response_bytes")),
    ],
)
def test_remote_closure_requires_complete_acquisition_declaration(tmp_path, acquisition, keys):
    schema_text = schema_block() if acquisition is None else schema_block(acquisition=acquisition)
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (HEADER + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD) + schema_text).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(ResourceUnavailable) as caught:
        source.fetch()
    assert caught.value.remediation is not None
    assert caught.value.remediation.configuration_keys == keys


def test_mixed_remote_and_package_closure_keeps_local_capacity(tmp_path, monkeypatch):
    padding = b"<!--" + b"x" * 512 + b"-->"
    entry_xsd = ENTRY_XSD.replace(b"</xs:schema>", padding + b"</xs:schema>")
    imported_xsd = IMPORTED_XSD.replace(b"</xs:schema>", padding + b"</xs:schema>")
    max_response = len(SIMPLE_XSD)
    manifest = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=entry_xsd)
        + resource_block("imported", path="assets/imported.xsd", content=imported_xsd)
        + resource_block("remote", url=ROOT_URL, content=SIMPLE_XSD)
        + schema_block(
            closure='["resource/entry@1", "resource/imported@1", "resource/remote@1"]',
            acquisition=f'{{ origins = ["https://a.example"], max_response_bytes = {max_response} }}',
        )
    ).encode()
    files = {
        "assets/entry.xsd": entry_xsd,
        "assets/imported.xsd": imported_xsd,
    }
    catalog, _ = package_catalog(tmp_path, monkeypatch, manifest, files)
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    views = source.fetch()
    assert [str(view.record_id) for view in views] == [
        ENTRY_RESOURCE,
        IMPORTED_RESOURCE,
        "catalog:demo/resource/remote@1",
    ]
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert transport.requests == [ROOT_URL]


def test_mixed_remote_and_local_closure_keeps_local_capacity(tmp_path):
    padding = b"<!--" + b"x" * 512 + b"-->"
    entry_xsd = ENTRY_XSD.replace(b"</xs:schema>", padding + b"</xs:schema>")
    imported_xsd = IMPORTED_XSD.replace(b"</xs:schema>", padding + b"</xs:schema>")
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    (schemas / "entry.xsd").write_bytes(entry_xsd)
    (schemas / "imported.xsd").write_bytes(imported_xsd)
    max_response = len(SIMPLE_XSD)
    manifest = schemas / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", path="entry.xsd", content=entry_xsd)
            + resource_block("imported", path="imported.xsd", content=imported_xsd)
            + resource_block("remote", url=ROOT_URL, content=SIMPLE_XSD)
            + schema_block(
                closure='["resource/entry@1", "resource/imported@1", "resource/remote@1"]',
                acquisition=f'{{ origins = ["https://a.example"], max_response_bytes = {max_response} }}',
            )
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    source.fetch()
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert transport.requests == [ROOT_URL]


def test_schema_source_direct_construction_is_rejected():
    with pytest.raises(TypeError, match=r"Catalog\.schema_source"):
        SchemaSource()


def test_missing_offline_remote_bytes_never_use_network(tmp_path):
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD)
            + schema_block(
                namespaces='["urn:demo"]',
                acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }',
            )
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    with pytest.raises(ResourceUnavailable) as caught:
        source.compile()
    assert transport.requests == []
    assert caught.value.remediation is not None
    assert "Catalog.fetch" in caught.value.remediation.summary

    views = source.fetch()
    assert [str(view.record_id) for view in views] == [ENTRY_RESOURCE]
    assert transport.requests == [ROOT_URL]
    schema = source.compile()
    assert transport.requests == [ROOT_URL]
    assert not schema.parse(StringIO("<root>ok</root>")).report.has_errors

    fresh_transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    fresh_host = RemoteResourcePolicy(
        transport=fresh_transport, resolver=Resolver(), allowed_origins=[ORIGIN]
    )
    fresh_source = catalog.schema_source(
        SCHEMA_ID, cache_root=tmp_path / "fresh-cache", remote_policy=fresh_host
    )
    fresh_schema = fresh_source.compile(allow_network=True)
    assert fresh_transport.requests == [ROOT_URL]
    assert not fresh_schema.parse(StringIO("<root>ok</root>")).report.has_errors


def test_offline_compile_uses_cached_remote_bytes_without_acquisition(tmp_path):
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(
        (
            HEADER
            + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD)
            + schema_block(namespaces='["urn:demo"]')
        ).encode()
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    cache = tmp_path / "cache"
    store = VerifiedResourceStore(ResourceCache(cache), ResourceLimits())
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    catalog.fetch([ENTRY_RESOURCE], store, host)
    assert transport.requests == [ROOT_URL]

    source = catalog.schema_source(SCHEMA_ID, cache_root=cache)
    schema = source.compile()
    assert transport.requests == [ROOT_URL]
    assert not schema.parse(StringIO("<root>ok</root>")).report.has_errors

    hosted_source = catalog.schema_source(SCHEMA_ID, cache_root=cache, remote_policy=host)
    hosted_schema = hosted_source.compile()
    assert transport.requests == [ROOT_URL]
    assert not hosted_schema.parse(StringIO("<root>ok</root>")).report.has_errors

    missing_transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    missing_host = RemoteResourcePolicy(
        transport=missing_transport, resolver=Resolver(), allowed_origins=[ORIGIN]
    )
    missing_source = catalog.schema_source(
        SCHEMA_ID,
        cache_root=tmp_path / "empty-cache",
        remote_policy=missing_host,
    )
    with pytest.raises(ResourceUnavailable):
        missing_source.compile()
    assert missing_transport.requests == []


def test_remote_origin_restrictions_and_host_intersection(tmp_path):
    def build(catalog_path: Path, acquisition: str | None, url: str = ROOT_URL) -> Catalog:
        schema_text = (
            schema_block() if acquisition is None else schema_block(acquisition=acquisition)
        )
        catalog_path.write_bytes(
            (HEADER + resource_block("entry", url=url, content=SIMPLE_XSD) + schema_text).encode()
        )
        return Catalog.load([FileCatalogSource(catalog_path)])

    catalog = build(
        tmp_path / "wrong-origin.toml",
        '{ origins = ["https://b.example"], max_response_bytes = 1024 }',
    )
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    host = RemoteResourcePolicy(
        transport=transport, resolver=Resolver(), allowed_origins=["https://b.example"]
    )
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "c1", remote_policy=host)
    with pytest.raises(CatalogDefinitionError, match=r"origin|acquisition"):
        source.fetch()
    assert transport.requests == []

    catalog = build(
        tmp_path / "intersection.toml",
        '{ origins = ["https://a.example"], max_response_bytes = 1024 }',
    )
    host = RemoteResourcePolicy(
        transport=transport, resolver=Resolver(), allowed_origins=["https://b.example"]
    )
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "c2", remote_policy=host)
    with pytest.raises(CatalogDefinitionError, match=r"origin|policy"):
        source.fetch()
    assert transport.requests == []

    catalog = build(
        tmp_path / "empty-host.toml",
        '{ origins = ["https://a.example"], max_response_bytes = 1024 }',
    )
    empty_transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    empty_host = RemoteResourcePolicy(transport=empty_transport, resolver=Resolver())
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "c2b", remote_policy=empty_host)
    with pytest.raises(CatalogDefinitionError, match=r"origin|policy"):
        source.fetch()
    assert empty_transport.requests == []

    catalog = build(tmp_path / "missing-acquisition.toml", None)
    empty_transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    host = RemoteResourcePolicy(
        transport=empty_transport, resolver=Resolver(), allowed_origins=[ORIGIN]
    )
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "c3", remote_policy=host)
    with pytest.raises(ResourceUnavailable) as caught:
        source.fetch()
    assert caught.value.remediation is not None
    assert "acquisition" in caught.value.remediation.configuration_keys
    assert empty_transport.requests == []
    with pytest.raises(ResourceUnavailable, match="acquisition"):
        source.compile(allow_network=True)
    assert empty_transport.requests == []


def test_inspection_is_immutable_and_side_effect_free(tmp_path, monkeypatch, embedded_catalog):
    catalog, _ = embedded_catalog
    cache = tmp_path / "inspection-cache"

    def deny_files(*args, **kwargs):
        raise AssertionError("inspection consulted package resources")

    monkeypatch.setattr(importlib.resources, "files", deny_files)
    source = catalog.schema_source(SCHEMA_ID, cache_root=cache)
    assert source.record.id.kind.value == "schema"
    assert source.schema is source.record
    assert [str(record.id) for record in source.closure] == [
        ENTRY_RESOURCE,
        IMPORTED_RESOURCE,
    ]
    assert source.binding == SchemaBinding()
    assert source.acquisition is None and source.resolver is None
    assert source.extensions is None
    assert not cache.exists()
    with pytest.raises(FrozenInstanceError):
        source._record = source.record  # type: ignore[misc]
    with pytest.raises((FrozenInstanceError, AttributeError, TypeError)):
        source.record = source.record  # type: ignore[misc]


def test_schema_source_rejects_invalid_references_and_arguments(embedded_catalog, tmp_path):
    catalog, _ = embedded_catalog
    with pytest.raises(CatalogDefinitionError, match="schema"):
        catalog.schema_source(ENTRY_RESOURCE)
    with pytest.raises(KeyError):
        catalog.schema_source("catalog:demo/schema/missing@1")
    for kwargs in (
        {"cache_root": 1},
        {"remote_policy": object()},
    ):
        with pytest.raises(TypeError):
            catalog.schema_source(SCHEMA_ID, **kwargs)
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(TypeError, match="refresh"):
        source.fetch(refresh=1)
    with pytest.raises(TypeError, match="allow_network"):
        source.compile(allow_network=1)
    with pytest.raises(TypeError, match="fresh"):
        source.compile(fresh=1)
    with pytest.raises(TypeError, match="extensions"):
        source.compile(extensions=object())
    with pytest.raises(TypeError, match="extensions"):
        source.compile(extensions="inline")
    for policy in (object(), "bad"):
        with pytest.raises(TypeError, match="extension_policy"):
            source.compile(extension_policy=policy)


def test_public_extension_builder_compiles_grammar_and_policy(embedded_catalog, tmp_path):
    catalog, _ = embedded_catalog
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    builder = Extensions()
    schema = source.compile(extensions=builder, extension_policy="off")
    assert isinstance(schema, Schema)
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    extension_source = source.compile(extension_policy=ExtensionPolicy())
    assert not extension_source.parse(StringIO(VALID_XML)).report.has_errors


def test_schema_fields_unknown_and_direct_constructor_validation():
    manifest = (HEADER + resource_block("entry", path="entry.xsd", content=ENTRY_XSD)).encode()
    with pytest.raises(CatalogDefinitionError) as caught:
        ManifestReader.read(
            manifest + schema_block(archive='"https://example.invalid/a.zip"').encode(),
            source_id="unknown-schema-field.toml",
        )
    assert caught.value.pointer == "/schemas/embedded/archive"
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaRecord(
            "demo",
            "s",
            "1",
            language="xsd",
            resource="resource/entry@1",
            closure=[],
        )
    assert caught.value.path == ("closure",)
    with pytest.raises(CatalogDefinitionError) as caught:
        SchemaRecord(
            "demo",
            "s",
            "1",
            language="rng",
            resource="resource/entry@1",
            binding=SchemaBinding("strict"),
        )
    assert caught.value.path == ("binding",)
    assert caught.value.pointer is None
    with pytest.raises(CatalogDefinitionError, match="binding"):
        SchemaRecord(
            "demo",
            "s",
            "1",
            language="xsd",
            resource="resource/entry@1",
            binding={},
        )
