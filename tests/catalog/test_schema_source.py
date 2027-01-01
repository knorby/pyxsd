"""Declarative XSD schema sources resolved from verified catalog resources."""

from __future__ import annotations

import importlib
import importlib.resources
import tomllib
import zipfile
from dataclasses import FrozenInstanceError, fields, replace
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from uuid import uuid4

import pytest
from tests.test_remote_policy import FakeTransport, Resolver, response

from pyxsd import Extensions, ParseModes, Schema, operation
from pyxsd.catalog import (
    Catalog,
    CatalogDefinitionError,
    CatalogRef,
    CatalogSettings,
    ExtensionGrant,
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
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.schemaless.toml_values import encode_toml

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
    media_type: str = "application/xml",
    extra: str = "",
) -> str:
    location = f"url = {url!r}" if url is not None else f"path = {path!r}"
    size = f"byte_size = {byte_size}\n" if byte_size is not None else ""
    return (
        f"[resources.{name}]\nrevision = {revision!r}\n{location}\n"
        f"sha256 = {sha or sha256(content).hexdigest()!r}\n"
        f"media_type = {media_type!r}\n{size}{extra}\n"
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


def test_resolver_validation_and_local_base_uri_compile(tmp_path, monkeypatch):
    catalog_xml = b'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog"/>'
    valid = (
        HEADER
        + resource_block("entry", path="assets/entry.xsd", content=SIMPLE_XSD)
        + resource_block("catalog", path="assets/catalog.xml", content=catalog_xml)
        + schema_block(
            closure='["resource/entry@1", "resource/catalog@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            'base_uri = "https://schemas.example/catalog.xml" }',
        )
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
        {"assets/entry.xsd": SIMPLE_XSD, "assets/catalog.xml": catalog_xml},
    )
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    assert source.resolver == record.resolver
    schema = source.compile()
    assert not schema.parse(StringIO("<root>ok</root>")).report.has_errors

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
    for language in ("schematron", "nvdl", "json-schema"):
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


RNG_MAIN = b"""<grammar xmlns="http://relaxng.org/ns/structure/1.0">
  <include href="parts/one.rng"/>
  <start><element name="root"><ref name="leaf"/></element></start>
</grammar>
"""
RNG_ONE = b"""<grammar xmlns="http://relaxng.org/ns/structure/1.0">
  <include href="leaf.rng"/>
  <define name="from-one"><text/></define>
</grammar>
"""
RNG_LEAF = b"""<grammar xmlns="http://relaxng.org/ns/structure/1.0">
  <define name="leaf"><text/></define>
</grammar>
"""
RNC_MAIN = b'include "part.rnc"\nstart = element root { part }\n'
RNC_PART = b"part = text\n"
EXT_KEY = "demo:svg@1"
CACHE_SCHEMA_ID = "catalog:demo/schema/cached@1"
OASIS_CATALOG_NS = "urn:oasis:names:tc:entity:xmlns:xml:catalog"
OASIS_ENTRY_XSD = ENTRY_XSD.replace(b"imported.xsd", b"https://lookup.invalid/types.xsd")
OASIS_IMPORTED_URL = f"{ORIGIN}/schema/imported.xsd"
OASIS_CATALOG_URL = f"{ORIGIN}/schema/catalog.xml"
OASIS_CHILD_URL = f"{ORIGIN}/schema/child.xml"


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _rect_builder(*, extra: bool = False, value: int = 42) -> Extensions:
    extensions = Extensions(collection="demo:svg", revision="1")

    class RectMixin:
        @operation
        def area(self) -> int:
            return value

        if extra:

            @operation
            def perimeter(self) -> int:
                return 16

    extensions.for_type("Rect", mixin=RectMixin)
    return extensions


XSD_RECT = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:vc="http://www.w3.org/2007/XMLSchema-versioning">
  <xs:complexType name="Rect"/>
  <xs:element name="root" type="Rect"/>
  <xs:element name="only11" type="xs:string" vc:minVersion="1.1"/>
</xs:schema>
"""


def _extension_entry(builder: Extensions, key: str = EXT_KEY, target: str = "schema/embedded@1"):
    name, revision = key.split("@")
    return {
        "name": name.split(":")[1],
        "revision": revision,
        "target": target,
        "binding": "xsd",
        "supplier": "demo-dist",
        "implementation_revision": "1",
        "entry_point": "shapes",
        "inventory": tomllib.loads(builder.describe().to_manifest()),
    }


def _write_declared_catalog(
    directory: Path,
    *,
    schema_name: str = "embedded",
    revision: str = "1",
    builder: Extensions | None = None,
    declare: bool = True,
    grant_factory=None,
    extra_manifest: str = "",
) -> tuple[Catalog, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    builder = builder or _rect_builder()
    (directory / "assets").mkdir(exist_ok=True)
    (directory / "assets" / "entry.xsd").write_bytes(XSD_RECT)
    payload = {
        "collections": [_extension_entry(builder, target=f"schema/{schema_name}@{revision}")],
        "defaults": [
            {
                "target": f"schema/{schema_name}@{revision}",
                "keys": [EXT_KEY],
            }
        ],
    }
    body = (
        HEADER
        + encode_toml({"extensions": {"pyxsd.bindings.v1": payload}})
        + resource_block("entry", path="assets/entry.xsd", content=XSD_RECT)
        + f"[schemas.{schema_name}]\nrevision = {revision!r}\n"
        + 'language = "xsd"\nresource = "resource/entry@1"\n'
    )
    if declare:
        body += 'extensions = "declared"\n'
    body += extra_manifest
    manifest = directory / "catalog.toml"
    manifest.write_text(body, encoding="utf-8")
    source = FileCatalogSource(manifest)
    catalog = Catalog.load([source])
    if grant_factory is None:
        return catalog, directory
    grant = ExtensionGrant(catalog, EXT_KEY, factory=grant_factory)
    return Catalog.load([source], extension_grants=(grant,)), directory


def test_archive_relative_rng_includes_compile_offline(tmp_path):
    archive_url = f"{ORIGIN}/archives/rng.zip"
    members = {
        "pkg/main.rng": RNG_MAIN,
        "pkg/parts/one.rng": RNG_ONE,
        "pkg/parts/leaf.rng": RNG_LEAF,
    }
    archive_bytes = _zip_bytes(members)
    manifest = (
        HEADER
        + resource_block(
            "archive",
            url=archive_url,
            content=archive_bytes,
            media_type="application/zip",
            extra='archive_entry = "pkg/main.rng"\n',
        )
        + '[schemas.embedded]\nrevision = "1"\nlanguage = "rng"\n'
        + 'resource = "resource/archive@1"\n'
        + 'acquisition = { origins = ["https://a.example"], max_response_bytes = 1048576 }\n'
    )
    path = tmp_path / "catalog.toml"
    path.write_text(manifest, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(path)])
    transport = FakeTransport({archive_url: response(archive_url, archive_bytes)})
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    views = source.fetch()
    assert [str(view.record_id) for view in views] == ["catalog:demo/resource/archive@1"]
    schema = source.compile()
    assert isinstance(schema, RelaxNGSchema)
    assert not schema.report.has_errors, [issue.message for issue in schema.report.issues]
    assert schema.parse(StringIO("<root>hello</root>")).is_valid
    assert not schema.parse(StringIO("<other/>")).is_valid
    dependency_names = {
        item.canonical_id.split("#", 1)[0].rsplit("/", 1)[-1] for item in schema.dependencies
    }
    assert {"main.rng", "one.rng", "leaf.rng"} <= dependency_names
    assert transport.requests == [archive_url]


def test_package_rnc_includes_compile_without_working_directory(tmp_path, monkeypatch):
    manifest = (
        HEADER
        + resource_block("entry", path="assets/entry.rnc", content=RNC_MAIN)
        + resource_block("part", path="assets/part.rnc", content=RNC_PART)
        + '[schemas.embedded]\nrevision = "1"\nlanguage = "rnc"\n'
        + 'resource = "resource/entry@1"\n'
        + 'closure = ["resource/entry@1", "resource/part@1"]\n'
    ).encode()
    catalog, _ = package_catalog(
        tmp_path,
        monkeypatch,
        manifest,
        {"assets/entry.rnc": RNC_MAIN, "assets/part.rnc": RNC_PART},
        zipped=True,
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    schema = source.compile()
    assert isinstance(schema, RelaxNGSchema)
    assert not schema.report.has_errors, [issue.message for issue in schema.report.issues]
    assert schema.parse(StringIO("<root>hello</root>")).is_valid
    assert not schema.parse(StringIO("<other/>")).is_valid


def test_oasis_resolver_uses_resource_url_base_and_child_catalog(tmp_path):
    root_catalog = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}"><nextCatalog catalog="child.xml"/></catalog>'
    ).encode()
    child_catalog = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}">'
        '<uri name="https://lookup.invalid/types.xsd" uri="imported.xsd"/>'
        "</catalog>"
    ).encode()
    manifest = (
        HEADER
        + resource_block("entry", url=ROOT_URL, content=OASIS_ENTRY_XSD)
        + resource_block("catalog", url=OASIS_CATALOG_URL, content=root_catalog)
        + resource_block("child", url=OASIS_CHILD_URL, content=child_catalog)
        + resource_block("imported", url=OASIS_IMPORTED_URL, content=IMPORTED_XSD)
        + schema_block(
            closure=(
                '["resource/entry@1", "resource/catalog@1", "resource/child@1", '
                '"resource/imported@1"]'
            ),
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1" }',
            acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }',
        )
    )
    path = tmp_path / "catalog.toml"
    path.write_text(manifest, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(path)])
    responses = {
        url: response(url, content)
        for url, content in (
            (ROOT_URL, OASIS_ENTRY_XSD),
            (OASIS_CATALOG_URL, root_catalog),
            (OASIS_CHILD_URL, child_catalog),
            (OASIS_IMPORTED_URL, IMPORTED_XSD),
        )
    }
    transport = FakeTransport(responses)
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    source.fetch()
    requested = list(transport.requests)
    schema = source.compile()
    assert transport.requests == requested
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert schema.parse(StringIO(INVALID_XML)).report.has_errors


def test_dtd_verified_closure_limits_and_resolver(tmp_path):
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.dtd.errors import DTDLimitError
    from pyxsd.dtd.schema import DTDSchema
    from pyxsd.relaxng import RelaxNGLimits
    from pyxsd.remote import RemoteLimits

    files = {
        "entry": b'<!ENTITY % part SYSTEM "https://lookup.invalid/part">%part;',
        "part": b'<!ENTITY % leaf SYSTEM "leaf.dtd">%leaf;',
        "leaf": b"<!ELEMENT r EMPTY>",
        "map": (
            f'<catalog xmlns="{OASIS_CATALOG_NS}">'
            f'<system systemId="https://lookup.invalid/part" uri="{(tmp_path / "part.dtd").as_uri()}"/>'
            "</catalog>"
        ).encode(),
    }
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        HEADER
        + "".join(
            resource_block(
                name,
                path=f"{name}.dtd",
                content=data,
                media_type="application/xml" if name == "map" else "application/xml-dtd",
            )
            for name, data in files.items()
        )
        + schema_block(
            closure='["resource/entry@1","resource/part@1","resource/leaf@1","resource/map@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/map@1", base_uri = "https://a.example/catalog.xml" }',
        ).replace('language = "xsd"', 'language = "dtd"')
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    assert source.record.language == "dtd"
    assert len(source.closure) == 4
    with pytest.raises(CatalogDefinitionError, match="binding"):
        replace(source.record, binding=SchemaBinding())
    with pytest.raises(CatalogDefinitionError, match="extensions"):
        replace(source.record, extensions="declared")
    for options in (
        {"extensions": Extensions()},
        {"extensions": "declared"},
        {"extension_policy": ExtensionPolicy()},
        {"relaxng_limits": RelaxNGLimits()},
        {"engine_settings": {"max_entity_depth": 99}},
    ):
        with pytest.raises(CatalogDefinitionError, match="dtd"):
            source.compile(**options)
    for name, data in files.items():
        (tmp_path / f"{name}.dtd").write_bytes(data)
    schema = source.compile()
    assert isinstance(schema, DTDSchema)
    assert [edge.purpose for edge in schema.dependencies] == ["schema"] * 3
    assert not schema.parse(BytesIO(b"<r/>"), root="r").report.has_errors
    assert source.compile() is schema
    tight = catalog.schema_source(
        SCHEMA_ID,
        cache_root=tmp_path / "cache",
        remote_policy=RemoteResourcePolicy(limits=RemoteLimits(depth=1)),
    )
    with pytest.raises(DTDLimitError, match="max_entity_depth"):
        tight.compile()
    tiny = catalog.schema_source(
        SCHEMA_ID,
        cache_root=tmp_path / "cache",
        remote_policy=RemoteResourcePolicy(limits=RemoteLimits(response_bytes=8, closure_bytes=8)),
    )
    with pytest.raises(DTDLimitError, match="max_expanded_bytes"):
        tiny.compile()
    host = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(limits=RemoteLimits(depth=1)),
        store=VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
    )
    with pytest.raises(DTDLimitError, match="max_entity_depth"):
        catalog.schema_source(SCHEMA_ID, resource_policy=host).compile()
    (tmp_path / "leaf.dtd").write_bytes(b"<!ELEMENT r ANY>")
    with pytest.raises(ResourceVerificationError):
        source.compile(fresh=True)
    (tmp_path / "entry.dtd").write_bytes(b"<!ELEMENT r ANY>")
    with pytest.raises(ResourceVerificationError):
        schema.parse(BytesIO(b"<r/>"), root="r")


def test_oasis_resolver_local_catalog_uses_declared_base_uri(tmp_path):
    catalog_xml = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}">'
        '<uri name="https://lookup.invalid/types.xsd" uri="imported.xsd"/>'
        "</catalog>"
    ).encode()
    directory = tmp_path / "local"
    directory.mkdir()
    (directory / "entry.xsd").write_bytes(OASIS_ENTRY_XSD)
    (directory / "catalog.xml").write_bytes(catalog_xml)
    manifest = directory / "catalog.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=OASIS_ENTRY_XSD)
        + resource_block("catalog", path="catalog.xml", content=catalog_xml)
        + resource_block("imported", url=OASIS_IMPORTED_URL, content=IMPORTED_XSD)
        + schema_block(
            closure='["resource/entry@1", "resource/catalog@1", "resource/imported@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            'base_uri = "https://a.example/schema/catalog.xml" }',
            acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }',
        ),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({OASIS_IMPORTED_URL: response(OASIS_IMPORTED_URL, IMPORTED_XSD)})
    host = RemoteResourcePolicy(
        transport=transport,
        resolver=Resolver(),
        allowed_origins=[ORIGIN],
        allow_local_remote=True,
    )
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    source.fetch()
    assert transport.requests == [OASIS_IMPORTED_URL]
    schema = source.compile()
    assert transport.requests == [OASIS_IMPORTED_URL]
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors


def test_oasis_resolver_validation_and_offline_failures_are_closed(tmp_path):
    catalog_xml = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}">'
        '<uri name="https://lookup.invalid/types.xsd" uri="https://unknown.invalid/types.xsd"/>'
        "</catalog>"
    ).encode()

    missing_base = tmp_path / "missing-base"
    missing_base.mkdir()
    (missing_base / "entry.xsd").write_bytes(OASIS_ENTRY_XSD)
    (missing_base / "catalog.xml").write_bytes(catalog_xml)
    manifest = missing_base / "catalog.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=OASIS_ENTRY_XSD)
        + resource_block("catalog", path="catalog.xml", content=catalog_xml)
        + schema_block(
            closure='["resource/entry@1", "resource/catalog@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1" }',
        ),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache-missing-base")
    with pytest.raises(CatalogDefinitionError, match="base_uri"):
        source.compile()

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "entry.xsd").write_bytes(OASIS_ENTRY_XSD)
    (outside / "catalog.xml").write_bytes(catalog_xml)
    outside_manifest = outside / "catalog.toml"
    outside_manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=OASIS_ENTRY_XSD)
        + resource_block("catalog", path="catalog.xml", content=catalog_xml)
        + schema_block(
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            'base_uri = "https://a.example/schema/catalog.xml" }'
        ),
        encoding="utf-8",
    )
    outside_catalog = Catalog.load([FileCatalogSource(outside_manifest)])
    outside_source = outside_catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache-outside")
    with pytest.raises(CatalogDefinitionError, match=r"closure|declared"):
        outside_source.compile()

    remote_base_uri = (
        HEADER
        + resource_block("entry", url=ROOT_URL, content=OASIS_ENTRY_XSD)
        + resource_block("catalog", url=OASIS_CATALOG_URL, content=catalog_xml)
        + schema_block(
            closure='["resource/entry@1", "resource/catalog@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            'base_uri = "https://a.example/schema/other.xml" }',
        )
    )
    remote_path = tmp_path / "remote-base-uri.toml"
    remote_path.write_text(remote_base_uri, encoding="utf-8")
    remote_catalog = Catalog.load([FileCatalogSource(remote_path)])
    remote_source = remote_catalog.schema_source(
        SCHEMA_ID, cache_root=tmp_path / "cache-remote-base-uri"
    )
    with pytest.raises(CatalogDefinitionError, match="base_uri"):
        remote_source.compile()

    offline = tmp_path / "offline"
    offline.mkdir()
    (offline / "entry.xsd").write_bytes(OASIS_ENTRY_XSD)
    (offline / "catalog.xml").write_bytes(catalog_xml)
    offline_manifest = offline / "catalog.toml"
    offline_manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=OASIS_ENTRY_XSD)
        + resource_block("catalog", path="catalog.xml", content=catalog_xml)
        + schema_block(
            closure='["resource/entry@1", "resource/catalog@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            'base_uri = "https://a.example/schema/catalog.xml" }',
        ),
        encoding="utf-8",
    )
    offline_catalog = Catalog.load([FileCatalogSource(offline_manifest)])
    offline_transport = FakeTransport({})
    offline_host = RemoteResourcePolicy(
        transport=offline_transport, resolver=Resolver(), allowed_origins=[ORIGIN]
    )
    offline_source = offline_catalog.schema_source(
        SCHEMA_ID, cache_root=tmp_path / "cache-offline", remote_policy=offline_host
    )
    with pytest.raises(ResourceUnavailable):
        offline_source.compile()
    assert offline_transport.requests == []


def test_declared_extensions_compile_only_when_explicitly_requested(tmp_path):
    factory_calls: list[str] = []

    def factory() -> Extensions:
        factory_calls.append("factory")
        return _rect_builder()

    catalog, _ = _write_declared_catalog(tmp_path / "declared", grant_factory=factory)
    cache = tmp_path / "cache-declared"
    source = catalog.schema_source(SCHEMA_ID, cache_root=cache)
    assert source.extensions == "declared"
    assert factory_calls == []

    grammar_only = source.compile()
    assert factory_calls == []
    assert not grammar_only.parse(StringIO("<root/>")).methods_at("/root").operations

    declared = source.compile(extensions="declared")
    assert factory_calls == ["factory"]
    declared_doc = declared.parse(StringIO("<root/>"))
    assert declared_doc.root.area() == 42
    assert source.compile(extensions="declared") is declared
    assert factory_calls == ["factory"]

    disabled = source.compile(extensions="declared", extension_policy="off")
    assert disabled is not declared
    assert factory_calls == ["factory"]
    assert not disabled.parse(StringIO("<root/>")).methods_at("/root").operations

    explicit_policy = source.compile(extension_policy=ExtensionPolicy())
    assert explicit_policy is not grammar_only
    assert factory_calls == ["factory"]

    declared_with_policy = source.compile(extensions="declared", extension_policy=ExtensionPolicy())
    assert declared_with_policy.parse(StringIO("<root/>")).root.area() == 42
    assert factory_calls == ["factory", "factory"]


def test_declared_extensions_require_grant_without_inspection_import(tmp_path):
    catalog, _ = _write_declared_catalog(tmp_path / "ungranted")
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache-ungranted")
    selection = catalog.extension_selection(SCHEMA_ID)
    assert selection.claims[0].blocked and not selection.claims[0].effective
    schema = source.compile(extensions="declared")
    assert not schema.parse(StringIO("<root/>")).methods_at("/root").operations
    with pytest.raises(CatalogDefinitionError, match=r"blocked|grant"):
        source.compile(
            extensions="declared", extension_policy=ExtensionPolicy(collections=(EXT_KEY,))
        )


def test_declared_extension_selection_requires_schema_declaration(tmp_path):
    catalog, _ = _write_declared_catalog(tmp_path / "undeclared", declare=False)
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache-undeclared")
    grammar_only = source.compile()
    assert not grammar_only.parse(StringIO("<root/>")).methods_at("/root").operations
    with pytest.raises(CatalogDefinitionError, match=r"declare|declared"):
        source.compile(extensions="declared")


def _cache_catalog(
    tmp_path: Path,
    name: str,
    *,
    resolver_base: str = "https://a.example/schema/catalog.xml",
    extra_extension: bool = False,
    engine_settings: str = "",
    binding: str = "",
    revision: str = "1",
) -> tuple[Catalog, Path]:
    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "assets").mkdir(exist_ok=True)
    (directory / "assets" / "entry.xsd").write_bytes(XSD_RECT)
    catalog_xml = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}">'
        '<uri name="https://lookup.invalid/types.xsd" uri="catalog:demo/resource/entry@1"/>'
        "</catalog>"
    ).encode()
    (directory / "assets" / "catalog.xml").write_bytes(catalog_xml)
    schema_text = (
        f'[schemas.cached]\nrevision = {revision!r}\nlanguage = "xsd"\n'
        'resource = "resource/entry@1"\n'
        'closure = ["resource/entry@1", "resource/catalog@1"]\n'
        f'resolver = {{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
        f"base_uri = {resolver_base!r} }}\n"
        'extensions = "declared"\n'
    )
    if engine_settings:
        schema_text += f"engine_settings = {engine_settings}\n"
    if binding:
        schema_text += f"binding = {binding}\n"
    builder = _rect_builder(extra=extra_extension)
    payload = {
        "collections": [_extension_entry(builder, target=f"schema/cached@{revision}")],
        "defaults": [{"target": f"schema/cached@{revision}", "keys": [EXT_KEY]}],
    }
    manifest = (
        HEADER
        + encode_toml({"extensions": {"pyxsd.bindings.v1": payload}})
        + resource_block("entry", path="assets/entry.xsd", content=XSD_RECT)
        + resource_block("catalog", path="assets/catalog.xml", content=catalog_xml)
        + schema_text
    )
    path = directory / "catalog.toml"
    path.write_text(manifest, encoding="utf-8")
    source = FileCatalogSource(path)
    base_catalog = Catalog.load([source])
    grant = ExtensionGrant(
        base_catalog, EXT_KEY, factory=lambda: _rect_builder(extra=extra_extension)
    )
    catalog = Catalog.load([source], extension_grants=(grant,))
    return catalog, directory


def _clone_catalog(catalog: Catalog, *, records: dict | None = None, **overrides) -> Catalog:
    clone = object.__new__(Catalog)
    for field in fields(Catalog):
        if field.name == "records" and records is not None:
            value = MappingProxyType(records)
        else:
            value = overrides.get(field.name, getattr(catalog, field.name))
        object.__setattr__(clone, field.name, value)
    return clone


def _clone_with_schema(catalog: Catalog, **changes) -> Catalog:
    schema = catalog.get(CACHE_SCHEMA_ID)
    assert isinstance(schema, SchemaRecord)
    updated = replace(schema, **changes)
    records = dict(catalog.records)
    records[updated.id] = updated
    return _clone_catalog(catalog, records=records)


def _clone_with_extra_closure(catalog: Catalog) -> Catalog:
    schema = catalog.get(CACHE_SCHEMA_ID)
    assert isinstance(schema, SchemaRecord)
    entry = catalog.get("catalog:demo/resource/entry@1")
    extra = replace(entry, name="extra")
    updated = replace(
        schema,
        closure=(*schema.closure, CatalogRef.parse("catalog:demo/resource/extra@1")),
    )
    records = dict(catalog.records)
    records[extra.id] = extra
    records[updated.id] = updated
    return _clone_catalog(catalog, records=records)


@pytest.fixture
def schema_sources(tmp_path):
    shared_cache = tmp_path / "shared-cache"
    base_catalog, directory = _cache_catalog(tmp_path, "base")
    other_resolver_catalog = _clone_with_schema(
        base_catalog,
        resolver=SchemaResolver(
            "oasis-xml-catalog",
            resource="resource/catalog@1",
            base_uri="https://b.example/schema/catalog.xml",
        ),
    )
    other_extension_catalog = Catalog.load(
        [FileCatalogSource(directory / "catalog.toml")],
        extension_grants=(
            ExtensionGrant(base_catalog, EXT_KEY, factory=lambda: _rect_builder(value=7)),
        ),
    )
    return SimpleNamespace(
        base=base_catalog.schema_source(CACHE_SCHEMA_ID, cache_root=shared_cache),
        base_catalog=base_catalog,
        other_resolver=other_resolver_catalog.schema_source(
            CACHE_SCHEMA_ID, cache_root=shared_cache
        ),
        other_extension=other_extension_catalog.schema_source(
            CACHE_SCHEMA_ID, cache_root=shared_cache
        ),
    )


def test_compile_cache_key_includes_resolver_and_extension_identity(schema_sources):
    base = schema_sources.base.compile()
    assert schema_sources.other_resolver.record.provenance == schema_sources.base.record.provenance
    assert schema_sources.other_extension.record.provenance == schema_sources.base.record.provenance
    assert schema_sources.base.compile() is base
    assert schema_sources.base.compile(fresh=True) is not base
    assert schema_sources.other_resolver.compile() is not base
    assert schema_sources.base.compile(extensions="declared") is not base
    assert schema_sources.base.compile(extension_policy="off") is not base


def test_compile_cache_key_separates_each_identity_component(schema_sources, tmp_path):
    base_source = schema_sources.base
    base = base_source.compile()
    other_cache = schema_sources.base_catalog.schema_source(
        CACHE_SCHEMA_ID, cache_root=tmp_path / "other-cache"
    )
    assert other_cache.compile() is not base
    assert base_source.compile(allow_network=True) is not base

    engine_catalog = _clone_with_schema(
        schema_sources.base_catalog, engine_settings={"xsd_version": "1.0"}
    )
    engine_source = engine_catalog.schema_source(
        CACHE_SCHEMA_ID, cache_root=base_source._cache_root
    )
    assert engine_source.record.provenance == base_source.record.provenance
    engine_schema = engine_source.compile()
    assert engine_schema is not base
    assert not base.parse(StringIO("<only11>x</only11>")).report.has_errors
    assert engine_schema.parse(StringIO("<only11>x</only11>")).report.has_errors

    binding_catalog = _clone_with_schema(
        schema_sources.base_catalog,
        binding=SchemaBinding("lax", {"facets": "off"}),
    )
    binding_source = binding_catalog.schema_source(
        CACHE_SCHEMA_ID, cache_root=base_source._cache_root
    )
    assert binding_source.record.provenance == base_source.record.provenance
    assert binding_source.compile() is not base

    revision_catalog = _clone_with_schema(schema_sources.base_catalog, revision="2")
    revision_source = revision_catalog.schema_source(
        "catalog:demo/schema/cached@2", cache_root=base_source._cache_root
    )
    assert revision_source.record.provenance == base_source.record.provenance
    assert revision_source.compile() is not base

    closure_catalog = _clone_with_extra_closure(schema_sources.base_catalog)
    closure_source = closure_catalog.schema_source(
        CACHE_SCHEMA_ID, cache_root=base_source._cache_root
    )
    assert closure_source.record.provenance == base_source.record.provenance
    assert closure_source.compile() is not base

    declared = base_source.compile(extensions="declared")
    assert schema_sources.other_extension.compile(extensions="declared") is not declared
    restricted_catalog = _clone_catalog(
        schema_sources.base_catalog,
        settings=CatalogSettings(extension_policy=ExtensionPolicy(collections=())),
    )
    restricted_source = restricted_catalog.schema_source(
        CACHE_SCHEMA_ID, cache_root=base_source._cache_root
    )
    assert restricted_source.record.provenance == base_source.record.provenance
    restricted_schema = restricted_source.compile(extensions="declared")
    assert restricted_schema is not declared
    assert not restricted_schema.parse(StringIO("<root/>")).methods_at("/root").operations
    assert base_source.compile(extensions="declared") is declared
    off = base_source.compile(extension_policy="off")
    assert base_source.compile(extension_policy="off") is off
    assert base_source.compile(extension_policy=ExtensionPolicy()) is not base


def test_oasis_resolver_local_child_catalog_and_catalog_id_target(tmp_path):
    directory = tmp_path / "local-child"
    directory.mkdir()
    (directory / "entry.xsd").write_bytes(OASIS_ENTRY_XSD)
    (directory / "imported.xsd").write_bytes(IMPORTED_XSD)
    root_catalog = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}"><nextCatalog catalog="child.xml"/></catalog>'
    ).encode()
    child_catalog = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}">'
        '<uri name="https://lookup.invalid/types.xsd" '
        'uri="catalog:demo/resource/imported@1"/>'
        "</catalog>"
    ).encode()
    (directory / "catalog.xml").write_bytes(root_catalog)
    (directory / "child.xml").write_bytes(child_catalog)
    manifest = directory / "catalog.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=OASIS_ENTRY_XSD)
        + resource_block("imported", path="imported.xsd", content=IMPORTED_XSD)
        + resource_block("catalog", path="catalog.xml", content=root_catalog)
        + resource_block("child", path="child.xml", content=child_catalog)
        + schema_block(
            closure=(
                '["resource/entry@1", "resource/catalog@1", "resource/child@1", '
                '"resource/imported@1"]'
            ),
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            f"base_uri = {(directory / 'catalog.xml').as_uri()!r} }}",
        ),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert schema.parse(StringIO(INVALID_XML)).report.has_errors

    relative_manifest = directory / "relative.toml"
    relative_catalog = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}">'
        '<uri name="https://lookup.invalid/types.xsd" uri="imported.xsd"/>'
        "</catalog>"
    ).encode()
    (directory / "relative-catalog.xml").write_bytes(relative_catalog)
    relative_manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=OASIS_ENTRY_XSD)
        + resource_block("imported", path="imported.xsd", content=IMPORTED_XSD)
        + resource_block("catalog", path="relative-catalog.xml", content=relative_catalog)
        + schema_block(
            closure='["resource/entry@1", "resource/catalog@1", "resource/imported@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            f"base_uri = {(directory / 'relative-catalog.xml').as_uri()!r} }}",
        ),
        encoding="utf-8",
    )
    relative = Catalog.load([FileCatalogSource(relative_manifest)])
    relative_source = relative.schema_source(SCHEMA_ID, cache_root=tmp_path / "relative-cache")
    relative_schema = relative_source.compile()
    assert not relative_schema.parse(StringIO(VALID_XML)).report.has_errors
    assert relative_schema.parse(StringIO(INVALID_XML)).report.has_errors


def test_oasis_resolver_missing_child_catalog_fails_closed(tmp_path):
    directory = tmp_path / "missing-child"
    directory.mkdir()
    root_catalog = (
        f'<catalog xmlns="{OASIS_CATALOG_NS}"><nextCatalog catalog="child.xml"/></catalog>'
    ).encode()
    (directory / "entry.xsd").write_bytes(OASIS_ENTRY_XSD)
    (directory / "catalog.xml").write_bytes(root_catalog)
    manifest = directory / "catalog.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=OASIS_ENTRY_XSD)
        + resource_block("catalog", path="catalog.xml", content=root_catalog)
        + schema_block(
            closure='["resource/entry@1", "resource/catalog@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            f"base_uri = {(directory / 'catalog.xml').as_uri()!r} }}",
        ),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(CatalogDefinitionError, match=r"not available|understandable"):
        source.compile()


@pytest.mark.parametrize("base_uri", ["relative.xml", "https://[::1/catalog.xml"])
def test_oasis_local_resolver_base_uri_must_be_absolute(tmp_path, base_uri):
    directory = tmp_path / f"invalid-base-{len(base_uri)}"
    directory.mkdir()
    catalog_xml = f'<catalog xmlns="{OASIS_CATALOG_NS}"/>'.encode()
    (directory / "entry.xsd").write_bytes(SIMPLE_XSD)
    (directory / "catalog.xml").write_bytes(catalog_xml)
    manifest = directory / "catalog.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=SIMPLE_XSD)
        + resource_block("catalog", path="catalog.xml", content=catalog_xml)
        + schema_block(
            closure='["resource/entry@1", "resource/catalog@1"]',
            resolver='{ kind = "oasis-xml-catalog", resource = "resource/catalog@1", '
            f"base_uri = {base_uri!r} }}",
        ),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(CatalogDefinitionError, match="absolute"):
        source.compile()


def test_compile_cache_key_separates_extension_suppliers(tmp_path):
    def factory(area: int):
        def build() -> Extensions:
            extensions = Extensions(collection="demo:svg", revision="1")

            class RectMixin:
                @operation
                def area(self) -> int:
                    return area

            extensions.for_type("Rect", mixin=RectMixin)
            return extensions

        return build

    first_factory = factory(42)
    second_factory = factory(7)
    directory = tmp_path / "same-catalog"
    first_catalog, _ = _write_declared_catalog(
        directory, builder=first_factory(), grant_factory=first_factory
    )
    second_catalog, _ = _write_declared_catalog(
        directory, builder=second_factory(), grant_factory=second_factory
    )
    cache = tmp_path / "shared-supplier-cache"
    first = first_catalog.schema_source(SCHEMA_ID, cache_root=cache)
    second = second_catalog.schema_source(SCHEMA_ID, cache_root=cache)
    first_schema = first.compile(extensions="declared")
    second_schema = second.compile(extensions="declared")
    assert first_schema is not second_schema
    assert first_schema.parse(StringIO("<root/>")).root.area() == 42
    assert second_schema.parse(StringIO("<root/>")).root.area() == 7


def _patch_default_source_limit(monkeypatch, limit: int) -> None:
    from pyxsd.catalog import schema_source as schema_source_module

    real = ResourceLimits

    def small_limits(*args, **kwargs):
        if not args:
            kwargs.setdefault("source_bytes", limit)
        return real(*args, **kwargs)

    monkeypatch.setattr(schema_source_module, "ResourceLimits", small_limits)


def test_local_parse_capacity_end_to_end_for_declared_local_asset(tmp_path, monkeypatch):
    _patch_default_source_limit(monkeypatch, 512)
    content = SIMPLE_XSD.replace(b"</xs:schema>", b"<!--" + b"x" * 700 + b"--></xs:schema>")
    assert len(content) > 512
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=content, byte_size=len(content))
        + schema_block(),
        encoding="utf-8",
    )
    (tmp_path / "entry.xsd").write_bytes(content)
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    schema = source.compile()
    assert not schema.parse(StringIO("<root>ok</root>")).report.has_errors


def test_mixed_remote_local_capacity_end_to_end_for_declared_local_asset(tmp_path, monkeypatch):
    _patch_default_source_limit(monkeypatch, 512)
    local_content = SIMPLE_XSD.replace(b"</xs:schema>", b"<!--" + b"x" * 700 + b"--></xs:schema>")
    assert len(local_content) > len(SIMPLE_XSD)
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        HEADER
        + resource_block(
            "entry",
            path="entry.xsd",
            content=local_content,
            byte_size=len(local_content),
        )
        + resource_block("remote", url=ROOT_URL, content=SIMPLE_XSD)
        + schema_block(
            closure='["resource/entry@1", "resource/remote@1"]',
            acquisition=(
                f'{{ origins = ["https://a.example"], max_response_bytes = {len(SIMPLE_XSD)} }}'
            ),
        ),
        encoding="utf-8",
    )
    (tmp_path / "entry.xsd").write_bytes(local_content)
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    host = RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", remote_policy=host)
    source.fetch()
    assert transport.requests == [ROOT_URL]
    schema = source.compile()
    assert not schema.parse(StringIO("<root>ok</root>")).report.has_errors


@pytest.mark.parametrize(
    ("language", "settings", "match"),
    [
        ("xsd", '{ xsd_version = "2.0" }', "xsd_version"),
        ("xsd", "{ xsd_version = 1 }", "option"),
        ("xsd", "{ unknown = true }", "option"),
        ("rng", '{ xsd_version = "1.0" }', "unsupported"),
    ],
)
def test_engine_settings_validate_per_language(tmp_path, language, settings, match):
    directory = tmp_path / f"settings-{language}-{len(settings)}"
    directory.mkdir()
    (directory / "entry.xsd").write_bytes(ENTRY_XSD)
    manifest = directory / "catalog.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=ENTRY_XSD)
        + f'[schemas.embedded]\nrevision = "1"\nlanguage = {language!r}\n'
        + 'resource = "resource/entry@1"\n'
        + f"engine_settings = {settings}\n",
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    with pytest.raises(CatalogDefinitionError, match=match) as caught:
        source.compile()
    assert caught.value.path is not None
    assert caught.value.path[0] == "engine_settings"


def test_compile_does_not_create_cache_root_offline(tmp_path, monkeypatch, embedded_catalog):
    catalog, _ = embedded_catalog
    cache = tmp_path / "local-compile-cache"
    source = catalog.schema_source(SCHEMA_ID, cache_root=cache)
    schema = source.compile()
    assert not schema.parse(StringIO(VALID_XML)).report.has_errors
    assert not cache.exists()

    missing_manifest = tmp_path / "missing-remote.toml"
    missing_manifest.write_bytes(
        (
            HEADER + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD) + schema_block()
        ).encode()
    )
    missing_catalog = Catalog.load([FileCatalogSource(missing_manifest)])
    missing_cache = tmp_path / "missing-compile-cache"
    missing_source = missing_catalog.schema_source(SCHEMA_ID, cache_root=missing_cache)
    with pytest.raises(ResourceUnavailable):
        missing_source.compile()
    assert not missing_cache.exists()


def test_relaxng_limits_compile_parse_and_cache_key(tmp_path):
    from pyxsd.relaxng import RelaxNGLimitError, RelaxNGLimits

    rng = b"""<element name="root" xmlns="http://relaxng.org/ns/structure/1.0">
  <zeroOrMore><element name="item">
    <attribute name="id"><data type="integer" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"/></attribute>
    <element name="value"><data type="integer" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"/></element>
  </element></zeroOrMore>
</element>"""
    manifest = tmp_path / "rng-limits.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.rng", content=rng)
        + '[schemas.embedded]\nrevision = "1"\nlanguage = "rng"\n'
        + 'resource = "resource/entry@1"\n',
        encoding="utf-8",
    )
    (tmp_path / "entry.rng").write_bytes(rng)
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    document = (
        '<root><item id="1"><value>1</value></item><item id="2"><value>2</value></item></root>'
    )
    unlimited = source.compile()
    assert unlimited.parse(StringIO(document)).is_valid

    limits = RelaxNGLimits(max_derivative_states=1)
    limited = source.compile(relaxng_limits=limits)
    assert limited is not unlimited
    assert source.compile(relaxng_limits=limits) is limited
    with pytest.raises(RelaxNGLimitError) as caught:
        limited.parse(StringIO(document))
    assert caught.value.budget == "max_derivative_states"
    assert caught.value.stage == "validate"

    wider = source.compile(relaxng_limits=RelaxNGLimits(max_derivative_states=100))
    assert wider is not limited
    assert wider.parse(StringIO(document)).is_valid
    assert source.compile(relaxng_limits=limits, fresh=True) is not limited
    with pytest.raises(RelaxNGLimitError) as compile_error:
        source.compile(relaxng_limits=RelaxNGLimits(max_pattern_nodes=1))
    assert compile_error.value.stage == "compile"
    assert compile_error.value.budget == "max_pattern_nodes"
    with pytest.raises(TypeError, match="relaxng_limits"):
        source.compile(relaxng_limits=object())  # type: ignore[arg-type]


def test_compile_engine_settings_override_and_validation(tmp_path):
    directory = tmp_path / "engine-override"
    directory.mkdir()
    (directory / "entry.xsd").write_bytes(XSD_RECT)
    manifest = directory / "catalog.toml"
    manifest.write_text(
        HEADER + resource_block("entry", path="entry.xsd", content=XSD_RECT) + schema_block(),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    source = catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache")
    from pyxsd.relaxng import RelaxNGLimits

    default = source.compile()
    assert source.compile(relaxng_limits=RelaxNGLimits(max_pattern_nodes=1)) is default
    override = source.compile(engine_settings={"xsd_version": "1.0"})
    assert override is not default
    assert source.compile(engine_settings={"xsd_version": "1.0"}) is override
    assert not default.parse(StringIO("<only11>x</only11>")).report.has_errors
    assert override.parse(StringIO("<only11>x</only11>")).report.has_errors
    with pytest.raises(CatalogDefinitionError, match="xsd_version"):
        source.compile(engine_settings={"xsd_version": "9.0"})
    with pytest.raises(TypeError, match="engine_settings"):
        source.compile(engine_settings=[])  # type: ignore[arg-type]


def test_host_resource_policy_validation_and_compile_uses_host_store(tmp_path, embedded_catalog):
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.settings import FetchMode

    class InertPolicy:
        def read(self, source, *, base, purpose):
            raise AssertionError("unexpected read")

        def parse(self, data, context):
            raise AssertionError("unexpected parse")

    catalog, _ = embedded_catalog
    store = VerifiedResourceStore(ResourceCache(tmp_path / "host-store"), ResourceLimits())
    host = CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=store)
    with pytest.raises(TypeError, match="resource_policy"):
        catalog.schema_source(SCHEMA_ID, resource_policy=object())
    with pytest.raises(ValueError, match="same catalog"):
        _clone_catalog(catalog).schema_source(SCHEMA_ID, resource_policy=host)
    with pytest.raises(ValueError, match="combined"):
        catalog.schema_source(SCHEMA_ID, cache_root=tmp_path / "cache", resource_policy=host)
    with pytest.raises(ValueError, match="combined"):
        catalog.schema_source(SCHEMA_ID, remote_policy=RemoteResourcePolicy(), resource_policy=host)
    with pytest.raises(TypeError, match="RemoteResourcePolicy"):
        catalog.schema_source(
            SCHEMA_ID,
            resource_policy=CatalogResourcePolicy(
                catalog,
                InertPolicy(),
                store=VerifiedResourceStore(
                    ResourceCache(tmp_path / "inert-store"), ResourceLimits()
                ),
            ),
        )

    source = catalog.schema_source(SCHEMA_ID, resource_policy=host)
    assert source._cache_root == store.cache.root
    first = source.compile()
    second = source.compile()
    assert first is not second
    assert not first.parse(StringIO(VALID_XML)).report.has_errors
    views = source.fetch()
    assert [str(view.record_id) for view in views] == [
        ENTRY_RESOURCE,
        IMPORTED_RESOURCE,
    ]
    assert host.store is store

    tiny = VerifiedResourceStore(
        ResourceCache(tmp_path / "tiny-store"), ResourceLimits(source_bytes=10)
    )
    tiny_source = catalog.schema_source(
        SCHEMA_ID,
        resource_policy=CatalogResourcePolicy(
            catalog, RemoteResourcePolicy(), store=tiny, fetch_mode=FetchMode.OFFLINE
        ),
    )
    with pytest.raises(ResourceVerificationError):
        tiny_source.compile()


def test_host_resource_policy_intersects_declared_response_limit(tmp_path):
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.remote import RemoteLimits
    from pyxsd.resource_policy import ResourcePolicyError

    manifest = tmp_path / "declared-limit.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD)
        + schema_block(acquisition='{ origins = ["https://a.example"], max_response_bytes = 10 }'),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    assert len(SIMPLE_XSD) > 10

    def build(host_limit: int, transport: FakeTransport) -> SchemaSource:
        host = CatalogResourcePolicy(
            catalog,
            RemoteResourcePolicy(
                transport=transport,
                resolver=Resolver(),
                allowed_origins=[ORIGIN],
                limits=RemoteLimits(response_bytes=host_limit),
            ),
            store=VerifiedResourceStore(
                ResourceCache(tmp_path / f"store-{host_limit}"), ResourceLimits()
            ),
            fetch_mode=FetchMode.ON_DEMAND,
        )
        return catalog.schema_source(SCHEMA_ID, resource_policy=host)

    larger = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    source = build(1048576, larger)
    with pytest.raises(ResourcePolicyError, match="response_bytes=10"):
        source.fetch()
    assert larger.requests == [ROOT_URL]
    with pytest.raises(ResourcePolicyError, match="response_bytes=10"):
        source.compile(allow_network=True)
    assert larger.requests == [ROOT_URL, ROOT_URL]

    smaller = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    narrow = build(5, smaller)
    with pytest.raises(ResourcePolicyError, match="response_bytes=5"):
        narrow.fetch()
    assert smaller.requests == [ROOT_URL]


def test_local_only_compilation_preserves_host_parser_policy_and_cache_key(
    tmp_path, embedded_catalog
):
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.remote import RemoteLimits
    from pyxsd.resource_policy import ResourcePolicyError

    catalog, _ = embedded_catalog
    cache = tmp_path / "local-policy-cache"
    shallow = RemoteResourcePolicy(limits=RemoteLimits(xml_depth=1))
    source = catalog.schema_source(SCHEMA_ID, cache_root=cache, remote_policy=shallow)
    with pytest.raises(ResourcePolicyError, match="max_depth=1"):
        source.compile()

    host_policy = CatalogResourcePolicy(
        catalog,
        shallow,
        store=VerifiedResourceStore(ResourceCache(tmp_path / "local-host-store"), ResourceLimits()),
        fetch_mode=FetchMode.OFFLINE,
    )
    host_source = catalog.schema_source(SCHEMA_ID, resource_policy=host_policy)
    with pytest.raises(ResourcePolicyError, match="max_depth=1"):
        host_source.compile()

    first_host = RemoteResourcePolicy(limits=RemoteLimits(xml_depth=64))
    second_host = RemoteResourcePolicy(limits=RemoteLimits(xml_depth=65))
    first = catalog.schema_source(SCHEMA_ID, cache_root=cache, remote_policy=first_host)
    second = catalog.schema_source(SCHEMA_ID, cache_root=cache, remote_policy=second_host)
    first_schema = first.compile()
    second_schema = second.compile()
    assert first_schema is not second_schema
    assert first.compile() is first_schema
    assert second.compile() is second_schema

    tight_host = RemoteResourcePolicy(limits=RemoteLimits(response_bytes=1))
    tight = catalog.schema_source(SCHEMA_ID, cache_root=cache, remote_policy=tight_host)
    assert not tight.compile().parse(StringIO(VALID_XML)).report.has_errors

    capacity = ResourceLimits().source_bytes
    wide_host = RemoteResourcePolicy(
        limits=RemoteLimits(response_bytes=capacity, closure_bytes=RemoteLimits().closure_bytes)
    )
    wide = catalog.schema_source(SCHEMA_ID, cache_root=cache, remote_policy=wide_host)
    assert not wide.compile().parse(StringIO(VALID_XML)).report.has_errors


def test_host_resource_policy_origin_intersection_and_custom_authorizer(tmp_path, embedded_catalog):
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.settings import FetchMode

    manifest = tmp_path / "narrowed-host.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD)
        + schema_block(
            acquisition='{ origins = ["https://a.example"], max_response_bytes = 1024 }'
        ),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "narrow-store"), ResourceLimits())
    narrowed_host = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(allowed_origins=["https://b.example"]),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    source = catalog.schema_source(SCHEMA_ID, resource_policy=narrowed_host)
    with pytest.raises(CatalogDefinitionError, match="narrowed away") as caught:
        source.compile()
    assert caught.value.path == ("acquisition", "origins")

    class CustomHost(RemoteResourcePolicy):
        def _chain_authorizer(self, source, *, base, purpose):
            return lambda chains: None

    local_catalog, _ = embedded_catalog
    local_host = CatalogResourcePolicy(
        local_catalog,
        CustomHost(),
        store=VerifiedResourceStore(ResourceCache(tmp_path / "custom-store"), ResourceLimits()),
        fetch_mode=FetchMode.OFFLINE,
    )
    local_source = local_catalog.schema_source(SCHEMA_ID, resource_policy=local_host)
    assert not local_source.compile().parse(StringIO(VALID_XML)).report.has_errors


def test_host_resource_policy_cached_remote_and_declared_origins(tmp_path):
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.settings import FetchMode

    cache = tmp_path / "shared-cache"
    store = VerifiedResourceStore(ResourceCache(cache), ResourceLimits())
    manifest = tmp_path / "remote.toml"
    manifest.write_text(
        HEADER
        + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD)
        + schema_block(
            acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }'
        ),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({ROOT_URL: response(ROOT_URL, SIMPLE_XSD)})
    seed = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver(), allowed_origins=[ORIGIN]),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
    )
    catalog.fetch([ENTRY_RESOURCE], store, seed)
    assert transport.requests == [ROOT_URL]

    host = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(allowed_origins=[ORIGIN]),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    source = catalog.schema_source(SCHEMA_ID, resource_policy=host)
    schema = source.compile()
    assert not schema.parse(StringIO("<root>ok</root>")).report.has_errors
    views = source.fetch()
    assert [str(view.record_id) for view in views] == [ENTRY_RESOURCE]
    assert transport.requests == [ROOT_URL]

    grant_only_manifest = tmp_path / "grant-only.toml"
    grant_only_manifest.write_text(
        HEADER + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD) + schema_block()
    )
    grant_only = Catalog.load([FileCatalogSource(grant_only_manifest)])
    grant_host = CatalogResourcePolicy(
        grant_only,
        RemoteResourcePolicy(),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    grant_source = grant_only.schema_source(SCHEMA_ID, resource_policy=grant_host)
    grant_schema = grant_source.compile()
    assert not grant_schema.parse(StringIO("<root>ok</root>")).report.has_errors
    assert [str(view.record_id) for view in grant_source.fetch()] == [ENTRY_RESOURCE]
    assert transport.requests == [ROOT_URL]

    class CustomHost(RemoteResourcePolicy):
        def _chain_authorizer(self, source, *, base, purpose):
            return lambda chains: None

    custom_host = CatalogResourcePolicy(
        catalog,
        CustomHost(),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    custom_source = catalog.schema_source(SCHEMA_ID, resource_policy=custom_host)
    assert not custom_source.compile().parse(StringIO("<root>ok</root>")).report.has_errors

    wrong_manifest = tmp_path / "wrong-origin.toml"
    wrong_manifest.write_text(
        HEADER
        + resource_block("entry", url=ROOT_URL, content=SIMPLE_XSD)
        + schema_block(
            acquisition='{ origins = ["https://b.example"], max_response_bytes = 1048576 }'
        )
    )
    wrong = Catalog.load([FileCatalogSource(wrong_manifest)])
    wrong_host = CatalogResourcePolicy(
        wrong,
        RemoteResourcePolicy(allowed_origins=[ORIGIN]),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    wrong_source = wrong.schema_source(SCHEMA_ID, resource_policy=wrong_host)
    with pytest.raises(CatalogDefinitionError, match=r"origin|acquisition") as caught:
        wrong_source.compile()
    assert caught.value.path == ("acquisition", "origins")
    with pytest.raises(CatalogDefinitionError, match=r"origin|acquisition"):
        wrong_source.fetch()

    local_manifest = tmp_path / "local-acquisition.toml"
    local_manifest.write_text(
        HEADER
        + resource_block("entry", path="entry.xsd", content=SIMPLE_XSD)
        + schema_block(
            acquisition='{ origins = ["https://a.example"], max_response_bytes = 1048576 }'
        )
    )
    (tmp_path / "entry.xsd").write_bytes(SIMPLE_XSD)
    local = Catalog.load([FileCatalogSource(local_manifest)])
    local_host = CatalogResourcePolicy(
        local,
        RemoteResourcePolicy(),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    local_source = local.schema_source(SCHEMA_ID, resource_policy=local_host)
    assert not local_source.compile().parse(StringIO("<root>ok</root>")).report.has_errors


def test_schema_closure_alias_duplicates_fail_at_catalog_load(tmp_path):
    resources = resource_block("entry", path="entry.xsd", content=SIMPLE_XSD)
    alias_table = '[aliases]\n"resource/entry" = "resource/entry@1"\n'
    for index, alias_ref in enumerate(("resource/entry", "catalog:demo/resource/entry")):
        manifest = tmp_path / f"alias-duplicate-{index}.toml"
        manifest.write_text(
            HEADER
            + resources
            + schema_block(closure=f'["resource/entry@1", "{alias_ref}"]')
            + alias_table,
            encoding="utf-8",
        )
        (tmp_path / "entry.xsd").write_bytes(SIMPLE_XSD)
        with pytest.raises(CatalogDefinitionError, match="duplicate") as caught:
            Catalog.load([FileCatalogSource(manifest)])
        assert caught.value.path == ("closure", 1)

    missing = tmp_path / "alias-missing-entry.toml"
    missing.write_text(
        HEADER
        + resources
        + resource_block("other", path="other.xsd", content=SIMPLE_XSD)
        + schema_block(closure='["resource/other@1"]')
        + alias_table,
        encoding="utf-8",
    )
    (tmp_path / "other.xsd").write_bytes(SIMPLE_XSD)
    # Entry alias resolves to entry@1, absent from the closure at catalog load.
    missing_text = missing.read_text(encoding="utf-8").replace(
        'resource = "resource/entry@1"', 'resource = "resource/entry"', 1
    )
    missing.write_text(missing_text, encoding="utf-8")
    with pytest.raises(CatalogDefinitionError, match="entry resource") as caught:
        Catalog.load([FileCatalogSource(missing)])
    assert caught.value.path == ("closure",)


def test_schema_aliased_entry_resource_resolves_through_catalog(tmp_path):
    entry = resource_block("entry", path="entry.xsd", content=ENTRY_XSD)
    imported = resource_block("imported", path="imported.xsd", content=IMPORTED_XSD)
    alias_table = '[aliases]\n"resource/entry" = "resource/entry@1"\n'
    for index, alias_ref in enumerate(("resource/entry", "catalog:demo/resource/entry")):
        directory = tmp_path / f"alias-entry-{index}"
        directory.mkdir()
        (directory / "entry.xsd").write_bytes(ENTRY_XSD)
        (directory / "imported.xsd").write_bytes(IMPORTED_XSD)
        manifest = directory / "catalog.toml"
        manifest.write_text(
            HEADER
            + entry
            + imported
            + schema_block(
                closure='["resource/entry@1", "resource/imported@1"]',
            ).replace('resource = "resource/entry@1"', f"resource = {alias_ref!r}", 1)
            + alias_table,
            encoding="utf-8",
        )
        # schema_block defaults resource to entry@1; replace only the schema resource line.
        catalog = Catalog.load([FileCatalogSource(manifest)])
        source = catalog.schema_source(SCHEMA_ID, cache_root=directory / "cache")
        assert [str(record.id) for record in source.closure] == [
            ENTRY_RESOURCE,
            IMPORTED_RESOURCE,
        ]
        schema = source.compile()
        assert not schema.parse(StringIO(VALID_XML)).report.has_errors
        assert schema.parse(StringIO(INVALID_XML)).report.has_errors


def test_schema_aliased_resolver_resource_resolves_through_catalog(tmp_path):
    catalog_xml = b'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog"/>'
    alias_table = '[aliases]\n"resource/catalog" = "resource/catalog@1"\n'
    for index, alias_ref in enumerate(("resource/catalog", "catalog:demo/resource/catalog")):
        directory = tmp_path / f"alias-resolver-{index}"
        directory.mkdir()
        (directory / "entry.xsd").write_bytes(SIMPLE_XSD)
        (directory / "catalog.xml").write_bytes(catalog_xml)
        manifest = directory / "catalog.toml"
        manifest.write_text(
            HEADER
            + resource_block("entry", path="entry.xsd", content=SIMPLE_XSD)
            + resource_block("catalog", path="catalog.xml", content=catalog_xml)
            + schema_block(
                closure='["resource/entry@1", "resource/catalog@1"]',
                resolver=(
                    f'{{ kind = "oasis-xml-catalog", resource = "{alias_ref}", '
                    'base_uri = "https://schemas.example/catalog.xml" }'
                ),
            )
            + alias_table,
            encoding="utf-8",
        )
        catalog = Catalog.load([FileCatalogSource(manifest)])
        source = catalog.schema_source(SCHEMA_ID, cache_root=directory / "cache")
        schema = source.compile()
        assert not schema.parse(StringIO("<root>ok</root>")).report.has_errors
        if index == 0:
            with pytest.raises(TypeError, match="CatalogRef"):
                catalog._resolve_ref("resource/catalog")  # type: ignore[arg-type]
