"""Native TOML manifests, validation precedence, and exact catalog locations."""

import json
import sys
import tomllib
import tracemalloc
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import MappingProxyType

import pytest

from pyxsd.catalog import (
    CatalogCompatibilityError,
    CatalogDefinitionError,
    CatalogId,
    CatalogIdentityError,
    FormatRecord,
    Manifest,
    ManifestReader,
    PackageLocator,
    ProfileRecord,
    ProviderRecord,
    ResourceCache,
    ResourceRecord,
    SchemaRecord,
    TransformRecord,
    VerifiedResourceStore,
)
from pyxsd.catalog.manifest import _read_manifest_stream
from pyxsd.pipeline.errors import Remediation
from pyxsd.schemaless.errors import TomlLimitError, TomlParseError
from pyxsd.schemaless.toml_values import TomlLimits

SOURCE_ID = "fixtures/catalog.toml"
ENVELOPE = (
    'catalog_version = 1\nmanifest_id = "demo/manifest"\n'
    'namespace = "demo"\nmanifest_revision = "r1"\n'
)
RESOURCE = f'sha256 = "{"0" * 64}"\nmedia_type = "text/xml"\n'
PROVIDER = (
    'revision = "1"\nkind = "python"\ndistribution = "demo"\n'
    'entry_point = "demo:provider"\ncapabilities = ["convert"]\n'
)


def read(source, **kwargs):
    return ManifestReader.read(source.encode("utf-8"), source_id=SOURCE_ID, **kwargs)


def test_v1_requires_clean_manifest_id():
    with pytest.raises(CatalogDefinitionError, match="manifest_id"):
        read('catalog_version = 1\nnamespace = "acme"\nmanifest_revision = "1"\n')


@pytest.mark.parametrize("version", [0, 2, 3, 4])
def test_every_other_catalog_version_is_rejected(version):
    with pytest.raises(CatalogCompatibilityError, match="supported version is 1"):
        read(f"catalog_version = {version}\n")


@pytest.mark.parametrize(
    "manifest_id",
    [
        "",
        "   ",
        "/absolute",
        "folder\\file",
        "folder\x00file",
        ".",
        "..",
        "./manifest",
        "folder/./manifest",
        "folder/../manifest",
        "folder//manifest",
        "folder/",
    ],
)
def test_manifest_id_rejects_non_package_relative_or_unclean_paths(manifest_id):
    source = (
        f"catalog_version = 1\nmanifest_id = {json.dumps(manifest_id)}\n"
        'namespace = "acme"\nmanifest_revision = "1"\n'
    )
    with pytest.raises(CatalogDefinitionError, match="package-relative POSIX") as caught:
        read(source)
    assert caught.value.pointer == "/manifest_id"


def test_manifest_id_must_be_a_string():
    source = 'catalog_version = 1\nmanifest_id = 2\nnamespace = "acme"\nmanifest_revision = "1"\n'
    with pytest.raises(CatalogDefinitionError, match=r"manifest_id.*string") as caught:
        read(source)
    assert caught.value.pointer == "/manifest_id"


def test_manifest_id_is_logical_evidence_separate_from_location():
    manifest = read(
        'catalog_version = 1\nmanifest_id = "family/schema"\n'
        'namespace = "acme"\nmanifest_revision = "1"\n',
        package=PackageLocator("acme_pkg", "family/manifests"),
        manifest_path="family/manifests/schema.toml",
    )
    assert manifest.manifest_id == manifest.provenance.manifest_id == "family/schema"
    assert manifest.provenance.manifest_path == "family/manifests/schema.toml"


# Every absolute spelling a host could resolve: POSIX, Windows drive, UNC,
# drive-relative, and rooted without a drive.
ABSOLUTE_PATHS = (
    "/outside/package/schema.xsd",
    "C:\\outside\\schema.xsd",
    "\\\\server\\share\\schema.xsd",
    "C:drive-relative.xsd",
    "\\rooted-without-drive.xsd",
)


def resource_with_path(path):
    # A TOML literal string keeps every backslash as written.
    return '[resources.host]\nrevision = "1"\n' + f"path = '{path}'\n" + RESOURCE


@pytest.mark.parametrize("path", ABSOLUTE_PATHS)
def test_package_backed_manifests_reject_absolute_resource_paths(path):
    with pytest.raises(CatalogDefinitionError, match="package-relative") as caught:
        read(
            ENVELOPE + resource_with_path(path),
            package=PackageLocator("acme_catalog", "family/manifests"),
            manifest_path="family/manifests/schema.toml",
        )
    assert caught.value.pointer == "/resources/host/path"
    assert caught.value.path == ("path",)
    assert type(caught.value.__cause__) is CatalogDefinitionError
    assert caught.value.__cause__.path == ("path",)
    # The same manifest read as a local file keeps its host path.
    local = read(ENVELOPE + resource_with_path(path), base_directory="/elsewhere")
    assert local.records[CatalogId.parse("catalog:demo/resource/host@1")].path == path
    # A package-relative path stays package-backed.
    packaged = read(
        ENVELOPE + resource_with_path("assets/schema.xsd"),
        package=PackageLocator("acme_catalog", "family/manifests"),
    )
    assert packaged.records[CatalogId.parse("catalog:demo/resource/host@1")].path == (
        "assets/schema.xsd"
    )


def test_local_manifest_resource_reads_its_absolute_host_path(tmp_path):
    content = b"<xs:schema xmlns:xs='http://www.w3.org/2001/XMLSchema'/>"
    target = tmp_path / "schema.xsd"
    target.write_bytes(content)
    source = (
        f'[resources.host]\nrevision = "1"\npath = "{target}"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\nmedia_type = "application/xml"\n'
    )
    manifest = read(ENVELOPE + source, base_directory=str(tmp_path / "manifests"))
    record = manifest.records[CatalogId.parse("catalog:demo/resource/host@1")]
    view = VerifiedResourceStore(ResourceCache(tmp_path / "cache")).read_local(
        record, provenance=manifest.provenance
    )
    assert view.source == str(target)
    assert view.base_directory is None and view.package is None
    assert view.read_bytes() == content


def test_complete_manifest_retains_native_values_and_shared_evidence():
    source = (Path(__file__).parent / "fixtures" / "complete.toml").read_bytes()
    manifest = ManifestReader.read(
        source,
        source_id=SOURCE_ID,
        base_directory="inputs",
        supported_extensions=["vendor.required"],
    )
    assert isinstance(manifest, Manifest)
    assert not hasattr(manifest, "__dict__")
    assert (manifest.manifest_id, manifest.namespace, manifest.manifest_revision) == (
        "example/demo",
        "example.demo",
        "2026-12-06",
    )
    with pytest.raises(FrozenInstanceError):
        manifest.namespace = "other"
    assert tuple(map(str, manifest.records)) == (
        "catalog:example.demo/schema/example@2",
        "catalog:example.demo/resource/archive@1",
        "catalog:example.demo/format/package@3",
        "catalog:example.demo/profile/demo@4",
        "catalog:example.demo/provider/example@6",
        "catalog:example.demo/transform/convert@4",
    )
    schema, resource, format_, profile, provider, transform = manifest.records.values()
    assert isinstance(schema, SchemaRecord)
    assert schema.resource.to_id() == resource.id
    assert schema.engine_settings == {
        "active": True,
        "passes": 2,
        "cutoff": 0.75,
        "stages": ("parse", {"strict": False}),
    }
    assert schema.engine_settings["active"] is True
    assert type(schema.engine_settings["passes"]) is int
    assert type(schema.engine_settings["cutoff"]) is float
    assert isinstance(resource, ResourceRecord)
    assert resource.archive_entry == "schemas/example.xsd"
    assert resource.entry_sha256 == "b" * 64
    assert isinstance(format_, FormatRecord)
    assert format_.package_members == ("schemas/example.xsd", "content/data.xml")
    assert format_.importer.to_id() == format_.exporter.to_id() == transform.id
    assert format_.suggested_schemas[0].to_id() == schema.id
    assert tuple(ref.name for ref in format_.resource_bag) == ("archive", "content")
    assert isinstance(profile, ProfileRecord)
    check, group = profile.actions[0].values["actions"]
    assert (check.id, check.values["required"]) == ("check", True)
    assert group.values["actions"][0].values["require"] == ("check",)
    assert isinstance(provider, ProviderRecord)
    assert provider.settings["enabled"] is True
    assert provider.requirements[1]["incompatible_with"] == "convert before 2"
    assert provider.remediation == Remediation(
        "Provide the optional adapter",
        adapter_id="example",
        capabilities=["convert"],
        configuration_keys=["engine"],
        documentation_links=["https://example.invalid/help"],
        alternatives=["other"],
    )
    assert isinstance(transform, TransformRecord)
    assert transform.provider.to_id() == provider.id
    assert list(manifest.aliases) == ["schema/example"]
    assert str(manifest.aliases["schema/example"]) == "schema/example@2"
    assert manifest.aliases["schema/example"].to_id() == schema.id
    assert manifest.required_extensions == ("vendor.required",)
    assert manifest.extension_data["vendor.optional"]["published"] == datetime(
        2026, 12, 6, 12, 30, tzinfo=UTC
    )
    provenance = manifest.provenance
    assert provenance.sha256 == sha256(source).hexdigest()
    assert (provenance.source_id, provenance.base_directory) == (SOURCE_ID, "inputs")
    assert provenance.manifest_revision == manifest.manifest_revision
    assert provenance.manifest_id == manifest.manifest_id
    assert provenance.distribution is provenance.distribution_version is None
    for key, record in manifest.records.items():
        assert key == record.id
        assert record.provenance is provenance
        assert record.extension_data is manifest.extension_data
    extra = manifest.extension_data["vendor.optional"]["extra"]
    assert isinstance(extra, tuple)
    for mapping, key in (
        (manifest.records, schema.id),
        (manifest.aliases, "schema/example"),
        (manifest.extension_data, "vendor.optional"),
        (manifest.extension_data["vendor.optional"], "published"),
        (extra[0], "count"),
        (schema.engine_settings["stages"][1], "strict"),
    ):
        assert type(mapping) is MappingProxyType
        with pytest.raises(TypeError):
            mapping[key] = "replace"


@pytest.mark.parametrize("buffer", [bytes, bytearray, memoryview])
def test_empty_manifest_and_supported_input_buffers(buffer):
    source = ENVELOPE.encode("utf-8")
    manifest = ManifestReader.read(buffer(source), source_id=SOURCE_ID)
    assert manifest.provenance.sha256 == sha256(source).hexdigest()
    assert manifest.provenance.base_directory is None
    assert manifest.manifest_id == manifest.provenance.manifest_id == "demo/manifest"
    assert manifest.aliases == manifest.extension_data == manifest.records == {}
    assert manifest.required_extensions == ()


def test_manifest_cannot_be_constructed_directly():
    provenance = read(ENVELOPE).provenance
    with pytest.raises(TypeError):
        Manifest("demo", "r1", provenance, {}, (), {"vendor": {"values": [1]}}, {})
    with pytest.raises(TypeError, match=r"ManifestReader\.read"):
        Manifest()


def test_noncontiguous_manifest_view_retains_logical_bytes():
    source = ENVELOPE.encode("utf-8")
    storage = bytearray(2 * len(source))
    storage[::2] = source
    manifest = ManifestReader.read(memoryview(storage)[::2], source_id=SOURCE_ID)
    assert manifest.namespace == "demo"
    assert manifest.provenance.sha256 == sha256(source).hexdigest()


def test_text_is_not_a_manifest_source():
    with pytest.raises(TypeError, match="bytes"):
        ManifestReader.read(ENVELOPE, source_id=SOURCE_ID)


@pytest.mark.parametrize("version", ["3", "0", "1.0", "true", '"2"'])
@pytest.mark.parametrize("later_error", ["", "mystery = 1\n"])
def test_unsupported_version_has_precedence(version, later_error):
    with pytest.raises(CatalogCompatibilityError) as caught:
        read(later_error + ENVELOPE.replace("= 1", f"= {version}", 1))
    message = str(caught.value)
    assert "supported" in message and "1" in message
    assert ({"true": "True", '"2"': "2"}.get(version, version)) in message
    assert message.endswith("at /catalog_version")
    assert not hasattr(caught.value, "pointer")
    assert not hasattr(caught.value, "path")


@pytest.mark.parametrize("later_error", ["", "aliases = 1\n"])
def test_unsupported_extension_has_precedence(later_error):
    with pytest.raises(CatalogCompatibilityError) as caught:
        read(
            ENVELOPE + later_error + 'required_extensions = ["vendor.ok", "vendor.bad"]',
            supported_extensions=("vendor.ok",),
        )
    assert "vendor.bad" in str(caught.value)
    assert str(caught.value).endswith("at /required_extensions/1")


@pytest.mark.parametrize(
    "supported",
    [
        "vendor.required.extra",
        b"vendor.required",
        bytearray(b"vendor.required"),
        ["vendor.required", 1],
    ],
)
def test_supported_extensions_rejects_text_buffers_and_non_string_members(supported):
    with pytest.raises(TypeError, match="supported_extensions"):
        read(ENVELOPE + 'required_extensions = ["vendor.required"]', supported_extensions=supported)


def test_supported_extensions_match_only_whole_names():
    with pytest.raises(
        CatalogCompatibilityError, match=r"vendor\.required.*at /required_extensions/0"
    ):
        read(
            ENVELOPE + 'required_extensions = ["vendor.required"]',
            supported_extensions=["vendor.required.extra"],
        )


def test_deep_dotted_extension_table_freezes_with_raised_depth_budget():
    levels = sys.getrecursionlimit() + 10
    # Split the path across a table header and a key: tomllib also limits the
    # number of parts in any one dotted spelling on some Python patch releases.
    header_levels = levels // 2
    header = ".".join(["extensions", "vendor", *(["node"] * header_levels)])
    key = ".".join([*(["node"] * (levels - header_levels)), "value"])
    manifest = read(
        ENVELOPE + f'[{header}]\n{key} = ["leaf"]', limits=TomlLimits(max_depth=levels + 5)
    )
    table = manifest.extension_data["vendor"]
    for _ in range(levels):
        assert type(table) is MappingProxyType
        table = table["node"]
    assert type(table) is MappingProxyType
    assert table["value"] == ("leaf",)
    with pytest.raises(TypeError):
        table["value"] = ()


@pytest.mark.parametrize(
    ("source", "error", "pointer", "message"),
    [
        ('"a~/b" = 1', CatalogDefinitionError, "/catalog_version", "required"),
        ('catalog_version = 1\n"a~/b" = 1', CatalogDefinitionError, "/a~0~1b", "a~/b"),
        (
            "catalog_version = 1\nmanifest_revision = false",
            CatalogDefinitionError,
            "/namespace",
            "required",
        ),
        (
            "catalog_version = 1\nnamespace = false",
            CatalogDefinitionError,
            "/manifest_revision",
            "required",
        ),
        (
            ENVELOPE.replace('"demo"', '["demo"]') + "required_extensions = 1",
            CatalogIdentityError,
            "/namespace",
            "string",
        ),
        (ENVELOPE.replace('"demo"', '"a b"'), CatalogIdentityError, "/namespace", "namespace"),
        (
            ENVELOPE.replace('"r1"', "1") + "required_extensions = 1",
            CatalogIdentityError,
            "/manifest_revision",
            "string",
        ),
        (ENVELOPE.replace('"r1"', '"a/b"'), CatalogIdentityError, "/manifest_revision", "revision"),
        (
            ENVELOPE + 'required_extensions = "vendor"\nextensions = 1',
            CatalogDefinitionError,
            "/required_extensions",
            "array",
        ),
        (
            ENVELOPE + "required_extensions = {}",
            CatalogDefinitionError,
            "/required_extensions",
            "array",
        ),
        (
            ENVELOPE + 'required_extensions = [""]',
            CatalogDefinitionError,
            "/required_extensions/0",
            "extension",
        ),
        (
            ENVELOPE + "required_extensions = [false]",
            CatalogDefinitionError,
            "/required_extensions/0",
            "extension",
        ),
        (
            ENVELOPE + 'required_extensions = ["vendor/x"]',
            CatalogDefinitionError,
            "/required_extensions/0",
            "extension",
        ),
        (ENVELOPE + "aliases = 1\nextensions = 1", CatalogDefinitionError, "/extensions", "table"),
        (
            ENVELOPE + '[extensions."bad/~"]',
            CatalogDefinitionError,
            "/extensions/bad~1~0",
            "namespace",
        ),
        (
            ENVELOPE + 'extensions = {"vendor.example" = true}',
            CatalogDefinitionError,
            "/extensions/vendor.example",
            "table",
        ),
        (ENVELOPE + "providers = 1\naliases = 1", CatalogDefinitionError, "/aliases", "table"),
        (ENVELOPE + "providers = 1\nresources = 1", CatalogDefinitionError, "/providers", "table"),
        (ENVELOPE + "schemas.z = 1\nschemas.a = 1", CatalogDefinitionError, "/schemas/z", "table"),
    ],
)
def test_envelope_errors_follow_validation_order(source, error, pointer, message):
    with pytest.raises(error, match=message) as caught:
        read(source)
    assert caught.value.pointer == pointer


def test_unknown_root_key_lists_every_accepted_key():
    with pytest.raises(CatalogDefinitionError) as caught:
        read(ENVELOPE + 'unexpected = "value"')
    assert caught.value.pointer == "/unexpected"
    prefix, expected = str(caught.value).split("; expected keys: ")
    assert "'unexpected'" in prefix
    assert set(expected.split(", ")) == {
        "catalog_version",
        "manifest_id",
        "namespace",
        "manifest_revision",
        "aliases",
        "required_extensions",
        "extensions",
        "resources",
        "schemas",
        "formats",
        "profiles",
        "transforms",
        "providers",
        "formulas",
        "requirements",
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("catalog:demo/schema/example@1", '"schema/example@1"'),
        ("catalog:demo/schema/example", '"schema/example@1"'),
        ("schema/example@1", '"schema/example@1"'),
        ("unknown/example", '"schema/example@1"'),
        ("schema/a~b", '"schema/example@1"'),
        ("schema/example", "1"),
        ("schema/example", '"schema/example"'),
        ("schema/example", '"schema/"'),
        ("schema/example", '"format/example@1"'),
        ("schema/example", '"catalog:other/schema/example@1"'),
    ],
)
def test_invalid_alias_points_to_its_escaped_key(key, value):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(ENVELOPE + f'\n[aliases]\n"{key}" = {value}\n')
    assert caught.value.pointer == "/aliases/" + key.replace("~", "~0").replace("/", "~1")
    assert "alias" in str(caught.value)


def test_alias_can_target_absent_record_by_canonical_spelling():
    manifest = read(ENVELOPE + '[aliases]\n"schema/example" = "catalog:demo/schema/elsewhere@1"')
    assert not manifest.records
    assert manifest.aliases["schema/example"].to_id() == CatalogId.parse(
        "catalog:demo/schema/elsewhere@1"
    )


@pytest.mark.parametrize(
    ("source", "error", "pointer", "message"),
    [
        ('[resources."a/~b"]\nrevision = "1"', CatalogIdentityError, "/resources/a~1~0b", "name"),
        ("[schemas.x]", CatalogDefinitionError, "/schemas/x/revision", "required"),
        ("[schemas.x]\nrevision = false", CatalogIdentityError, "/schemas/x/revision", "string"),
        ('[schemas.x]\nrevision = "x/y"', CatalogIdentityError, "/schemas/x/revision", "revision"),
        (
            '[formats.x]\nrevision = "1"',
            CatalogDefinitionError,
            "/formats/x/representation",
            "required",
        ),
        (
            '[profiles.demo]\nrevision = "1"\nsource_format = "format/doc"',
            CatalogDefinitionError,
            "/profiles/demo/actions",
            "required",
        ),
        (
            "[providers.p]\n" + PROVIDER + 'remediation = ""',
            CatalogDefinitionError,
            "/providers/p/remediation",
            "table",
        ),
        (
            "[providers.p]\n" + PROVIDER + "remediation = {}",
            CatalogDefinitionError,
            "/providers/p/remediation",
            "summary",
        ),
        (
            "[providers.p]\n" + PROVIDER + 'remediation = { summary = " " }',
            CatalogDefinitionError,
            "/providers/p/remediation/summary",
            "nonblank",
        ),
        (
            "[providers.p]\n" + PROVIDER + "remediation = { summary = 1 }",
            CatalogDefinitionError,
            "/providers/p/remediation/summary",
            "string",
        ),
        (
            "[providers.p]\n" + PROVIDER + 'remediation = { summary = "fix", adapter_id = "" }',
            CatalogDefinitionError,
            "/providers/p/remediation/adapter_id",
            "nonblank",
        ),
        (
            "[providers.p]\n" + PROVIDER + 'remediation = { summary = "fix", alternatives = "x" }',
            CatalogDefinitionError,
            "/providers/p/remediation/alternatives",
            "array",
        ),
        (
            "[providers.p]\n"
            + PROVIDER
            + 'remediation = { summary = "fix", alternatives = ["x", " "] }',
            CatalogDefinitionError,
            "/providers/p/remediation/alternatives/1",
            "nonblank",
        ),
        (
            "[providers.p]\n" + PROVIDER + 'remediation = { summary = "fix", "x/~" = 0 }',
            CatalogDefinitionError,
            "/providers/p/remediation/x~1~0",
            "expected keys",
        ),
        (
            '[formats.x]\nrevision = "1"\nrepresentation = "resource-package"\npackage_members = ["same", "same"]',
            CatalogDefinitionError,
            "/formats/x/package_members/1",
            "duplicate",
        ),
    ],
)
def test_record_header_and_special_field_errors(source, error, pointer, message):
    with pytest.raises(error, match=message) as caught:
        read(ENVELOPE + source)
    assert caught.value.pointer == pointer


@pytest.mark.parametrize("key", ["namespace", "provenance", "extension_data", "name", "a/b~"])
def test_unknown_record_keys_report_the_allowed_fields(key):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(ENVELOPE + f'[schemas.x]\nrevision = "1"\n"{key}" = 1')
    assert caught.value.pointer == "/schemas/x/" + key.replace("~", "~0").replace("/", "~1")
    prefix, expected = str(caught.value).split("; expected keys: ")
    assert repr(key) in prefix
    assert set(expected.split(", ")) == {
        "revision",
        "description",
        "language",
        "resource",
        "namespaces",
        "engine_settings",
        "suggested_for",
        "closure",
        "binding",
        "acquisition",
        "resolver",
        "extensions",
    }


@pytest.mark.parametrize(
    ("actions", "suffix", "message"),
    [
        ("false", "/actions", "array"),
        ("[false]", "/actions/0", "table"),
        ('[{ kind = "gate" }]', "/actions/0/id", "required"),
        ('[{ id = "x" }]', "/actions/0/kind", "required"),
        ('[{ id = 1, kind = "gate" }]', "/actions/0/id", "string"),
        ('[{ id = "x", kind = 1 }]', "/actions/0/kind", "string"),
        ('[{ id = "x", kind = "group", actions = 1 }]', "/actions/0/actions", "array"),
        ('[{ id = "x", kind = "group" }]', "/actions/0/actions", "requires"),
        (
            '[{ id = "x", kind = "validate", scheam = "x" }]',
            "/actions/0/scheam",
            "expected keys: id, kind, schema, select, required, options",
        ),
        (
            '[{ id = "x", kind = "validate", schema = "schema/x", importer = false }]',
            "/actions/0/importer",
            "expected keys: id, kind, schema, select, required, options",
        ),
        ('[{ id = "x", kind = "gate", require = ["x", false] }]', "/actions/0/require/1", "string"),
        (
            '[{ id = "x", kind = "gate", require = [] }, { id = "y", kind = "gate", require = [] }, { id = "z", kind = "gate", require = [] }, { id = "x", kind = "gate", require = [] }]',
            "/actions/3",
            "duplicate action ID",
        ),
        (
            '[{ id = "g", kind = "group", actions = [{ id = "x", kind = "gate", require = [] }, { id = "x", kind = "gate", require = [] }] }]',
            "/actions/0/actions/1",
            "duplicate action ID",
        ),
        (
            '[{ id = "x", kind = "gate", require = [] }, { id = "y", kind = "gate", require = [] }, { id = "z", kind = "gate", require = [] }, { id = "g", kind = "group", actions = [{ id = "a", kind = "gate", require = [] }, { id = "b", kind = "unknown" }] }]',
            "/actions/3/actions/1/kind",
            "unknown action kind",
        ),
    ],
)
def test_action_error_points_to_the_specific_action_or_operand(actions, suffix, message):
    with pytest.raises(CatalogDefinitionError, match=message) as caught:
        read(
            ENVELOPE
            + f'[profiles.demo]\nrevision = "1"\nsource_format = "format/x"\nactions = {actions}'
        )
    assert caught.value.pointer == "/profiles/demo" + suffix


@pytest.mark.parametrize(
    ("source", "record_pointer", "path"),
    [
        ('[resources.example]\nrevision = "1"\n' + RESOURCE, "/resources/example", ()),
        (
            '[resources.example]\nrevision = "1"\npath = "x"\nmedia_type = "text/xml"\nsha256 = "x"',
            "/resources/example",
            ("sha256",),
        ),
        (
            '[schemas.x]\nrevision = "1"\nlanguage = "xsd"\nresource = "resource/x"\nnamespaces = ["urn:demo", ""]',
            "/schemas/x",
            ("namespaces", 1),
        ),
        (
            "[providers.p]\n"
            + PROVIDER
            + 'requirements = [{kind = "python", distribution = "x"}, {kind = "executable", name = "tool", incompatible_with = false}]',
            "/providers/p",
            ("requirements", 1, "incompatible_with"),
        ),
        (
            "[providers.p]\n"
            + PROVIDER
            + 'requirements = [{kind = "python", distribution = "x"}, {name = "tool"}]',
            "/providers/p",
            ("requirements", 1, "kind"),
        ),
        (
            "[providers.p]\n"
            + PROVIDER
            + 'requirements = [{kind = "python", distribution = "x", "x/~" = "bad"}]',
            "/providers/p",
            ("requirements", 0, "x/~"),
        ),
        (
            "[providers.p]\n"
            + PROVIDER
            + 'requirements = [{kind = "python", distribution = "x", version = "2"}]',
            "/providers/p",
            ("requirements", 0, "incompatible_with"),
        ),
    ],
)
def test_reader_preserves_constructor_error_and_appends_its_path(source, record_pointer, path):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(ENVELOPE + source)
    error = caught.value
    assert error.pointer == record_pointer + "".join(
        "/" + str(part).replace("~", "~0").replace("/", "~1") for part in path
    )
    assert error.path == path
    assert type(error.__cause__) is CatalogDefinitionError
    assert error.__cause__.path == path and error.__cause__.pointer is None
    assert str(error.__cause__) == str(error)


def test_duplicate_provider_entry_points_point_to_the_later_provider():
    with pytest.raises(CatalogDefinitionError) as caught:
        read(ENVELOPE + "[providers.z]\n" + PROVIDER + "[providers.a]\n" + PROVIDER)
    assert caught.value.pointer == "/providers/a/entry_point"
    assert "catalog:demo/provider/z@1" in str(caught.value)
    assert "catalog:demo/provider/a@1" in str(caught.value)


@pytest.mark.parametrize(
    ("kind", "key", "expected"),
    [
        ('kind = "python", ', "unexpected", "kind, distribution, version, incompatible_with"),
        ('kind = "python", ', "name", "kind, distribution, version, incompatible_with"),
        ("", "unexpected", "kind, distribution, name, version, incompatible_with"),
    ],
)
def test_unknown_requirement_key_lists_expected_keys(kind, key, expected):
    requirement = f'requirements = [{{ {kind}distribution = "x", {key} = "y" }}]'
    with pytest.raises(CatalogDefinitionError) as caught:
        read(ENVELOPE + "[providers.p]\n" + PROVIDER + requirement)
    assert caught.value.pointer == f"/providers/p/requirements/0/{key}"
    assert str(caught.value).endswith(f"expected keys: {expected}")


@pytest.mark.parametrize(
    ("requirement", "key", "expected"),
    [
        (
            'kind = "python", distribution = "demo", name = false',
            "name",
            "kind, distribution, version, incompatible_with",
        ),
        (
            'kind = "executable", name = "demo", distribution = false',
            "distribution",
            "kind, name, version, incompatible_with",
        ),
        (
            'kind = "python", distribution = false, name = ["demo"]',
            "name",
            "kind, distribution, version, incompatible_with",
        ),
    ],
)
def test_requirements_check_kind_specific_keys_before_types(requirement, key, expected):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(ENVELOPE + "[providers.p]\n" + PROVIDER + f"requirements = [{{{requirement}}}]")
    assert caught.value.pointer == f"/providers/p/requirements/0/{key}"
    assert str(caught.value) == f"unknown requirements field {key!r}; expected keys: {expected}"


@pytest.mark.parametrize(
    "text",
    [
        "broken = }",
        "[schemas.x]\n[schemas.x]",
        '[aliases]\n"schema/x" = "schema/x@1"\n"schema/x" = "schema/x@2"',
    ],
)
def test_native_parse_errors_keep_source_name_and_parser_cause(text):
    with pytest.raises(TomlParseError) as caught:
        read(ENVELOPE + text)
    assert caught.value.source == SOURCE_ID
    assert str(caught.value).startswith(f"{SOURCE_ID}:")
    assert isinstance(caught.value.__cause__, tomllib.TOMLDecodeError)


@pytest.mark.parametrize(
    ("text", "limits", "budget"),
    [
        ("#" + "x" * 4_194_304, None, "max_bytes=4194304"),
        ("extensions = { vendor = { v = " + "[" * 64 + "0" + "]" * 64 + "}}", None, "max_depth=64"),
        ("extensions = { vendor = { v = [" + "0," * 100_000 + "]}}", None, "max_values=100000"),
        ("", TomlLimits(max_bytes=8), "max_bytes=8"),
        ("extensions = { vendor = {} }", TomlLimits(max_depth=2), "max_depth=2"),
        ("", TomlLimits(max_values=3), "max_values=3"),
        ("#" + "x" * 4_194_304, TomlLimits(max_depth=10), "max_bytes=4194304"),
    ],
)
def test_native_limit_errors_enforce_defaults_and_caller_overrides(text, limits, budget):
    with pytest.raises(TomlLimitError, match=budget):
        read(ENVELOPE + text, limits=limits)


def test_caller_limit_can_raise_a_default_budget():
    source = ENVELOPE + "#" + "x" * 4_194_304
    manifest = read(source, limits=TomlLimits(max_bytes=len(source)))
    assert manifest.provenance.sha256 == sha256(source.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("buffer", [bytearray, memoryview], ids=["bytearray", "memoryview"])
@pytest.mark.parametrize("limits", [None, TomlLimits(max_bytes=65_536)], ids=["default", "caller"])
def test_oversized_mutable_buffers_fail_before_snapshot(buffer, limits):
    payload = b"#" + b"x" * (2 * 4_194_304 - 1)
    with pytest.raises(TomlLimitError) as baseline:
        ManifestReader.read(payload, source_id=SOURCE_ID, limits=limits)
    source = bytearray(payload)
    if buffer is memoryview:
        source = memoryview(source).cast("I")
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        current, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        with pytest.raises(TomlLimitError) as caught:
            ManifestReader.read(source, source_id=SOURCE_ID, limits=limits)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not was_tracing:
            tracemalloc.stop()
    assert type(caught.value) is type(baseline.value)
    assert str(caught.value) == str(baseline.value)
    cap = limits.max_bytes if limits else 4_194_304
    assert peak - current < cap + 256 * 1024


@pytest.mark.parametrize(
    ("kwargs", "path"),
    [
        ({"source_id": " "}, ("source_id",)),
        ({"source_id": SOURCE_ID, "base_directory": ""}, ("base_directory",)),
        (
            {"source_id": SOURCE_ID, "base_directory": ".", "package": PackageLocator("demo_pkg")},
            (),
        ),
    ],
)
def test_invalid_provenance_keeps_its_path_and_has_no_manifest_pointer(kwargs, path):
    with pytest.raises(CatalogDefinitionError) as caught:
        ManifestReader.read(ENVELOPE.encode(), **kwargs)
    assert caught.value.pointer is None
    assert caught.value.path == path
    assert caught.value.__cause__ is None


def test_reader_rejects_a_limits_value_before_reading_its_fields():
    with pytest.raises(TypeError, match="limits"):
        ManifestReader.read(ENVELOPE.encode(), source_id=SOURCE_ID, limits=object())
    with pytest.raises(TypeError, match="limits"):
        _read_manifest_stream(lambda: BytesIO(ENVELOPE.encode()), source_id=SOURCE_ID, limits="x")


class CountingStream(BytesIO):
    """A binary stream that records how much was read and honors short reads."""

    def __init__(self, data, chunk=None):
        super().__init__(data)
        self.total = 0
        self.chunk = chunk
        self.requests = []

    def read(self, size=-1):
        self.requests.append(size)
        if self.chunk is not None:
            size = self.chunk if size < 0 else min(size, self.chunk)
        data = super().read(size)
        self.total += len(data)
        return data


def test_stream_reader_hashes_exactly_the_accepted_bytes_and_closes():
    payload = (ENVELOPE + '[resources.a]\nrevision = "1"\npath = "a"\n' + RESOURCE).encode()
    stream = CountingStream(payload, chunk=5)
    manifest = _read_manifest_stream(lambda: stream, source_id=SOURCE_ID)
    assert manifest.provenance.sha256 == sha256(payload).hexdigest()
    assert stream.total == len(payload)
    assert stream.closed


def test_stream_reader_reads_no_more_than_one_byte_over_the_caller_budget():
    payload = b"#" * 200
    stream = CountingStream(payload, chunk=7)
    with pytest.raises(TomlLimitError) as stream_error:
        _read_manifest_stream(lambda: stream, source_id=SOURCE_ID, limits=TomlLimits(max_bytes=32))
    with pytest.raises(TomlLimitError) as bytes_error:
        ManifestReader.read(payload, source_id=SOURCE_ID, limits=TomlLimits(max_bytes=32))
    assert str(stream_error.value) == str(bytes_error.value)
    assert stream.total == 33
    assert stream.requests == [33, 26, 19, 12, 5]
    assert stream.closed


def test_stream_reader_default_budget_matches_the_bytes_path():
    payload = b"#" + b"x" * 4_194_304
    stream = CountingStream(payload)
    with pytest.raises(TomlLimitError) as stream_error:
        _read_manifest_stream(lambda: stream, source_id=SOURCE_ID)
    with pytest.raises(TomlLimitError) as bytes_error:
        ManifestReader.read(payload, source_id=SOURCE_ID)
    assert str(stream_error.value) == str(bytes_error.value)
    assert stream.total == 4_194_305


def test_stream_reader_accepts_an_empty_stream():
    stream = CountingStream(b"")
    with pytest.raises(CatalogDefinitionError, match="catalog_version"):
        _read_manifest_stream(lambda: stream, source_id=SOURCE_ID)
    assert stream.closed


def test_non_native_provenance_type_error_is_not_wrapped():
    with pytest.raises(TypeError, match="base_directory") as caught:
        read(ENVELOPE, base_directory=Path("inputs"))
    assert caught.value.__cause__ is None
