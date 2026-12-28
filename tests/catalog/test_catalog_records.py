import sys
from dataclasses import FrozenInstanceError, fields, replace
from datetime import UTC, date, datetime, time
from types import MappingProxyType
from urllib.parse import SplitResult

import pytest

import pyxsd.catalog as catalog
import pyxsd.catalog.records as catalog_records
from pyxsd.catalog import (
    ActionSpec,
    CatalogDefinitionError,
    CatalogId,
    CatalogIdentityError,
    CatalogKind,
    CatalogRecord,
    CatalogRef,
    FormatRecord,
    FormulaRecord,
    ManifestProvenance,
    ManifestReader,
    PackageLocator,
    ProfileRecord,
    ProviderRecord,
    RequirementRecord,
    ResourceRecord,
    SchemaRecord,
    TransformMode,
    TransformRecord,
    validate_archive_entry,
)
from pyxsd.pipeline.errors import Remediation

DIGEST = "0" * 64
KINDS = (
    "resource",
    "schema",
    "format",
    "profile",
    "transform",
    "provider",
    "formula",
    "requirement",
)
IDENTITY = ("example.local", "record", "1")


@pytest.mark.parametrize(
    ("record_type", "allowed"),
    [
        (
            ResourceRecord,
            [
                "description",
                "sha256",
                "media_type",
                "url",
                "path",
                "archive_entry",
                "entry_sha256",
                "license",
                "role",
                "byte_size",
            ],
        ),
        (
            SchemaRecord,
            [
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
            ],
        ),
        (
            FormatRecord,
            [
                "description",
                "representation",
                "media_type",
                "extensions",
                "root_namespaces",
                "root_local_names",
                "package_members",
                "importer",
                "exporter",
                "suggested_schemas",
                "resource_bag",
            ],
        ),
        (
            ProfileRecord,
            ["description", "source_format", "actions", "bindings", "outputs", "metadata"],
        ),
        (
            TransformRecord,
            [
                "description",
                "input",
                "output",
                "provider",
                "capability",
                "fidelity",
                "loss",
                "cost",
                "required_bindings",
                "settings",
                "resources",
                "guarantees",
                "preserves",
                "modes",
            ],
        ),
        (
            ProviderRecord,
            [
                "description",
                "kind",
                "distribution",
                "entry_point",
                "capabilities",
                "requirements",
                "settings",
                "remediation",
            ],
        ),
        (
            FormulaRecord,
            [
                "description",
                "input",
                "output",
                "profile",
                "resources",
                "required_bindings",
                "guarantees",
                "preserves",
                "requirements",
            ],
        ),
        (RequirementRecord, ["description", "layer", "kind", "requires", "setup"]),
    ],
)
def test_manifest_record_keys_include_only_record_constructor_fields(record_type, allowed):
    from pyxsd.catalog.manifest import _record_fields

    assert list(_record_fields(record_type)) == allowed


@pytest.mark.parametrize(
    ("kind", "changes", "error", "path"),
    [
        ("resource", {"namespace": "x/y"}, CatalogIdentityError, ("namespace",)),
        ("resource", {"name": 1}, CatalogIdentityError, ("name",)),
        ("resource", {"url": None}, CatalogDefinitionError, ()),
        ("resource", {"sha256": "bad"}, CatalogDefinitionError, ("sha256",)),
        ("schema", {"namespaces": ["urn:x", False]}, CatalogDefinitionError, ("namespaces", 1)),
        ("schema", {"namespaces": ["urn:x", " "]}, CatalogDefinitionError, ("namespaces", 1)),
        (
            "schema",
            {"suggested_for": ["format/x", "schema/y"]},
            CatalogDefinitionError,
            ("suggested_for", 1),
        ),
        (
            "format",
            {"package_members": ["a", "x//y"]},
            CatalogDefinitionError,
            ("package_members", 1),
        ),
        (
            "provider",
            {"requirements": [{"kind": "python", "distribution": 1}]},
            CatalogDefinitionError,
            ("requirements", 0, "distribution"),
        ),
        (
            "provider",
            {"requirements": [{"kind": "python"}]},
            CatalogDefinitionError,
            ("requirements", 0, "distribution"),
        ),
        ("formula", {"profile": "format/doc"}, CatalogDefinitionError, ("profile",)),
        (
            "formula",
            {"resources": {"css": "format/doc"}},
            CatalogDefinitionError,
            ("resources", "css"),
        ),
        ("formula", {"requirements": ["format/doc"]}, CatalogDefinitionError, ("requirements", 0)),
        (
            "transform",
            {"resources": {"css": "format/doc"}},
            CatalogDefinitionError,
            ("resources", "css"),
        ),
        (
            "transform",
            {"modes": [TransformMode("cli"), TransformMode("cli")]},
            CatalogDefinitionError,
            ("modes", 1),
        ),
        (
            "requirement",
            {"layer": "runtime"},
            CatalogDefinitionError,
            ("layer",),
        ),
        (
            "requirement",
            {"kind": "executable"},
            CatalogDefinitionError,
            ("kind",),
        ),
        (
            "requirement",
            {"requires": {"distribution": "example", "command": "run"}},
            CatalogDefinitionError,
            ("requires", "command"),
        ),
        (
            "requirement",
            {"setup": {"install": "example"}},
            CatalogDefinitionError,
            ("setup", "install"),
        ),
    ],
)
def test_constructor_errors_carry_relative_paths_and_no_manifest_pointer(
    baselines, kind, changes, error, path
):
    with pytest.raises(error) as caught:
        replace(baselines[kind], **changes)
    assert caught.value.path == path
    assert caught.value.pointer is None


def test_identity_error_accepts_independent_path_and_pointer():
    error = CatalogIdentityError(
        "invalid revision", pointer="/schemas/x/revision", path=("revision",)
    )
    assert error.path == ("revision",)
    assert error.pointer == "/schemas/x/revision"
    assert error.message == str(error) == "invalid revision"


def test_action_unknown_field_lists_expected_keys_and_has_operand_path():
    with pytest.raises(CatalogDefinitionError) as caught:
        ActionSpec("check", "validate", {"scheam": "schema/example"})
    assert str(caught.value) == (
        "unknown validate action field 'scheam'; expected keys: id, kind, schema, select, required, options"
    )
    assert caught.value.path == ("scheam",)
    assert caught.value.pointer is None


@pytest.fixture
def baselines():
    return {
        "resource": ResourceRecord(
            *IDENTITY,
            url="https://example.invalid/file.zip",
            sha256=DIGEST,
            media_type=" Application/ZIP ",
            archive_entry="app/readme.txt",
            entry_sha256="a" * 64,
            license="CC0",
            role="fixture",
            byte_size=0,
        ),
        "schema": SchemaRecord(
            *IDENTITY,
            language="xsd",
            resource="resource/file@1",
            namespaces=["urn:doc"],
            engine_settings={"strict": True},
            suggested_for=["format/doc"],
        ),
        "format": FormatRecord(
            *IDENTITY,
            representation="xdm-document",
            media_type=" Application/XML ",
            extensions=[".XML", "XSD"],
            root_namespaces=["urn:doc"],
            root_local_names=["doc"],
            package_members=["payload/doc.xml"],
            importer="transform/import@1",
            exporter="transform/export",
            suggested_schemas=["schema/doc"],
            resource_bag=["resource/svg"],
        ),
        "profile": ProfileRecord(
            *IDENTITY,
            source_format="format/doc",
            actions=[
                ActionSpec(
                    "group",
                    "group",
                    {"actions": (ActionSpec("check", "validate", {"schema": "s"}),)},
                )
            ],
            bindings=["model"],
            outputs=["receipt"],
            metadata={"active": True},
        ),
        "transform": TransformRecord(
            *IDENTITY,
            input="format/doc",
            output="format/html",
            provider="provider/renderer",
            capability="render-html",
            fidelity="rendering",
            loss="layout only",
            cost=1.5,
            required_bindings=["model"],
            settings={"indent": 2},
            resources={"stylesheet": "resource/css"},
            guarantees=["preserves-lexical-values"],
            modes=[TransformMode("cli", ["catalog:example.local/requirement/record@1"])],
        ),
        "provider": ProviderRecord(
            *IDENTITY,
            kind="python",
            distribution="example",
            entry_point="example:provide",
            capabilities=["render"],
            requirements=[
                {"kind": "python", "distribution": "example"},
                {
                    "kind": "executable",
                    "name": "example",
                    "version": ">=2",
                    "incompatible_with": "render before 2",
                },
            ],
            remediation=Remediation("Install example"),
            settings={"backend": "example"},
        ),
        "formula": FormulaRecord(
            *IDENTITY,
            input="format/doc",
            output="format/html",
            profile="profile/doc",
            resources={"stylesheet": "resource/css"},
            required_bindings=["model"],
            guarantees=["lossless"],
            requirements=["requirement/engine"],
        ),
        "requirement": RequirementRecord(
            *IDENTITY,
            layer="python",
            kind="extra",
            requires={"distribution": "example", "extra": "render"},
            setup={"summary": "Install example", "channels": {"homebrew": "brew install example"}},
        ),
    }


@pytest.mark.parametrize("kind", KINDS)
def test_record_identity_protocol_and_frozen_fields(baselines, kind):
    record = baselines[kind]
    assert isinstance(record, CatalogRecord)
    assert (record.namespace, record.name, record.id.revision) == IDENTITY
    assert record.id == CatalogId.parse(f"catalog:example.local/{kind}/record@1")
    assert record.id.kind is CatalogKind(kind)
    assert record.provenance is None and record.description == ""
    assert record.extension_data == {}
    assert not hasattr(record, "__dict__")
    with pytest.raises(FrozenInstanceError, match="revision"):
        record.revision = "2"
    with pytest.raises(TypeError, match="positional"):
        type(record)(*IDENTITY, "another positional argument")
    assert replace(record, revision="2").id.revision == "2"


def test_protocol_needs_only_four_read_only_members():
    class MinimalRecord:
        id = CatalogId.parse("catalog:other/schema/s@1")
        description = ""
        provenance = None
        extension_data = MappingProxyType({})

    assert isinstance(MinimalRecord(), CatalogRecord)
    assert not isinstance(object(), CatalogRecord)


def test_resource_normalizes_media_type_and_preserves_metadata(baselines):
    record = baselines["resource"]
    assert record.media_type == "application/zip"
    assert record.sha256 == DIGEST
    assert record.archive_entry == "app/readme.txt"
    assert record.entry_sha256 == "a" * 64
    assert (record.license, record.role, record.byte_size) == ("CC0", "fixture", 0)
    assert record.url == "https://example.invalid/file.zip" and record.path is None


@pytest.mark.parametrize("path", ["/root/file", "relative/file", "./from-here"])
def test_resource_accepts_local_paths(path):
    record = ResourceRecord(*IDENTITY, path=path, sha256=DIGEST, media_type="text/plain")
    assert record.path == path and record.url is None
    assert record.archive_entry is None and record.entry_sha256 is None
    assert record.byte_size is None and record.role is None and record.license is None


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid?q=x",
        "https://[::1]:443/file",
        "https://[::1]/",
        "https://[2001:db8::1]:8443/x",
        "HTTPS://localhost:0/",
        "https://foo_bar.example.:65535/%2f?q=%20",
        "https://[::ffff:192.0.2.1]/",
    ],
)
def test_resource_accepts_https_host_and_query(baselines, url):
    assert replace(baselines["resource"], url=url).url == url


@pytest.mark.parametrize(
    ("host", "valid"),
    [
        ("[abc]", False),
        ("[1:2:3]", False),
        ("[]", False),
        ("[::1%25en0]", False),
        ("[::1]", True),
        ("example.invalid", True),
    ],
)
def test_resource_validates_bracketed_host_without_urlsplit_validation(
    baselines, monkeypatch, host, valid
):
    url = f"https://{host}/"

    def split_without_validation(value):
        assert value == url
        return SplitResult("https", host, "/", "", "")

    monkeypatch.setattr(catalog_records, "urlsplit", split_without_validation)
    if valid:
        assert replace(baselines["resource"], url=url).url == url
    else:
        with pytest.raises(CatalogDefinitionError, match=r"\burl\b"):
            replace(baselines["resource"], url=url)


def test_resource_checks_a_port_lexically_without_an_integer_digit_limit(baselines):
    zeros = "0" * 5_000
    accepted = f"https://example.invalid:{zeros}65535/"
    assert replace(baselines["resource"], url=accepted).url == accepted
    with pytest.raises(CatalogDefinitionError, match=r"\burl\b"):
        replace(baselines["resource"], url=f"https://example.invalid:{zeros}65536/")
    with pytest.raises(CatalogDefinitionError, match=r"\burl\b"):
        replace(baselines["resource"], url=f"https://example.invalid:{zeros}700000/")


def test_schema_normalizes_reference_values_and_sequences(baselines):
    record = baselines["schema"]
    assert record.namespaces == ("urn:doc",)
    assert record.engine_settings == {"strict": True}
    assert record.suggested_for == (
        CatalogRef.parse("format/doc", default_namespace=record.namespace),
    )
    resource = CatalogRef.parse("catalog:remote/resource/file@1")
    assert replace(record, resource=resource, closure=None).resource is resource
    assert record.resource == CatalogRef.parse(
        "resource/file@1", default_namespace=record.namespace
    )


def test_format_normalizes_selectors_and_resolves_reference_kinds(baselines):
    record = baselines["format"]
    assert record.media_type == "application/xml"
    assert record.extensions == ("xml", "xsd")
    assert record.root_namespaces == ("urn:doc",) and record.root_local_names == ("doc",)
    assert record.package_members == ("payload/doc.xml",)
    for ref, kind in [
        (record.importer, CatalogKind.TRANSFORM),
        (record.exporter, CatalogKind.TRANSFORM),
        (record.suggested_schemas[0], CatalogKind.SCHEMA),
        (record.resource_bag[0], CatalogKind.RESOURCE),
    ]:
        assert ref.namespace == record.namespace and ref.kind is kind
    minimal = FormatRecord(*IDENTITY, representation="binary")
    assert minimal.media_type is None and minimal.importer is None and minimal.exporter is None
    assert minimal.extensions == minimal.suggested_schemas == minimal.resource_bag == ()


def test_format_resource_bag_defaults_to_empty_and_preserves_input_order():
    record = FormatRecord(*IDENTITY, representation="resource-package")
    assert record.resource_bag == ()
    references = ["resource/z-last@2", "catalog:shared/resource/logo@1", "resource/a-first"]
    with_bag = replace(record, resource_bag=references)
    references.reverse()
    assert with_bag.resource_bag == (
        CatalogRef.parse("resource/z-last@2", default_namespace=record.namespace),
        CatalogRef.parse("catalog:shared/resource/logo@1"),
        CatalogRef.parse("resource/a-first", default_namespace=record.namespace),
    )


def test_format_rejects_a_repeated_package_member_at_construction():
    with pytest.raises(CatalogDefinitionError) as caught:
        FormatRecord(
            *IDENTITY,
            representation="resource-package",
            package_members=["payload/doc.xml", "other.xml", "payload/doc.xml"],
        )
    assert caught.value.path == ("package_members", 2)
    assert "payload/doc.xml" in caught.value.message and "duplicate" in caught.value.message
    assert caught.value.pointer is None


def test_profile_freezes_actions_and_allows_empty_profile(baselines):
    record = baselines["profile"]
    assert isinstance(record.actions, tuple)
    assert record.actions[0].values["actions"][0].id == "check"
    assert record.source_format.kind is CatalogKind.FORMAT
    assert record.bindings == ("model",) and record.outputs == ("receipt",)
    assert record.metadata == {"active": True}
    assert replace(record, actions=[]).actions == ()


def test_transform_preserves_labels_and_normalizes_references(baselines):
    record = baselines["transform"]
    assert (record.capability, record.fidelity, record.loss, record.cost) == (
        "render-html",
        "rendering",
        "layout only",
        1.5,
    )
    assert (record.input.kind, record.output.kind, record.provider.kind) == (
        CatalogKind.FORMAT,
        CatalogKind.FORMAT,
        CatalogKind.PROVIDER,
    )
    assert record.required_bindings == ("model",)
    assert record.settings == {"indent": 2}
    assert record.resources == {
        "stylesheet": CatalogRef.parse("catalog:example.local/resource/css")
    }
    assert record.guarantees == ("preserves-lexical-values",)
    assert record.modes == (
        TransformMode("cli", [CatalogRef.parse("catalog:example.local/requirement/record@1")]),
    )
    assert replace(record, cost=2).cost == 2
    assert replace(record, cost=None, fidelity=None, loss=None).loss is None
    assert replace(record, modes=[]).modes == (TransformMode("in-process"),)
    minimal = TransformRecord(
        *IDENTITY,
        input="format/doc",
        output="format/html",
        provider="provider/renderer",
        capability="render-html",
    )
    assert minimal.modes == (TransformMode("in-process"),)
    assert minimal.resources == {} and minimal.guarantees == ()
    with pytest.raises(FrozenInstanceError, match="requirements"):
        minimal.modes[0].requirements = ()
    with pytest.raises(TypeError, match="item assignment"):
        record.resources["stylesheet"] = None


def test_implementation_records_do_not_exist():
    assert not hasattr(catalog, "ImplementationRecord")
    assert not hasattr(catalog, "ImplementationMode")
    assert "ImplementationRecord" not in catalog.__all__
    assert "ImplementationMode" not in catalog.__all__
    assert not hasattr(CatalogKind, "IMPLEMENTATION")
    source = (
        'catalog_version = 1\nmanifest_id = "demo/impl"\n'
        'namespace = "demo"\nmanifest_revision = "1"\n\n'
        '[implementations.legacy]\nrevision = "1"\n'
        'formula = "formula/convert@1"\nsteps = ["transform/a@1"]\n'
    )
    with pytest.raises(
        CatalogDefinitionError, match=r"unknown root key.*implementations"
    ) as caught:
        ManifestReader.read(source.encode(), source_id="demo.toml")
    assert caught.value.pointer == "/implementations"
    assert "implementations" not in str(caught.value).split("; expected keys: ")[1].split(", ")


def test_transform_modes_require_explicit_transports_and_reject_wrong_kind_requirements():
    mode = TransformMode("runner", ["catalog:demo/requirement/engine@1"])
    assert mode.requirements == (CatalogRef.parse("catalog:demo/requirement/engine@1"),)
    with pytest.raises(CatalogDefinitionError, match="transport") as caught:
        TransformMode("stdout", ())
    assert caught.value.path == ("transport",)
    with pytest.raises(TypeError, match="requirements"):
        TransformMode("cli", [object()])
    with pytest.raises(CatalogDefinitionError, match="default_namespace") as caught:
        TransformMode("cli", ["requirement/engine@1"])
    assert caught.value.path == ("requirements", 0)
    with pytest.raises(CatalogDefinitionError, match="requirement record") as caught:
        TransformMode("cli", ["catalog:demo/format/doc@1"])
    assert caught.value.path == ("requirements", 0)
    with pytest.raises(CatalogDefinitionError, match="duplicate transport 'cli'") as caught:
        TransformRecord(
            *IDENTITY,
            input="format/doc",
            output="format/html",
            provider="provider/renderer",
            capability="render-html",
            modes=[TransformMode("cli"), TransformMode("cli")],
        )
    assert caught.value.path == ("modes", 1)
    with pytest.raises(
        CatalogDefinitionError, match="resources must refer to a resource record"
    ) as caught:
        TransformRecord(
            *IDENTITY,
            input="format/doc",
            output="format/html",
            provider="provider/renderer",
            capability="render-html",
            resources={"stylesheet": "format/doc"},
        )
    assert caught.value.path == ("resources", "stylesheet")


def test_provider_validates_open_kind_and_keeps_remediation_and_requirements(baselines):
    record = baselines["provider"]
    assert record.kind == "python" and type(record.kind) is str
    assert record.id.kind is CatalogKind.PROVIDER
    assert replace(record, kind="remote-renderer").kind == "remote-renderer"
    assert record.distribution == "example" and record.entry_point == "example:provide"
    assert record.capabilities == ("render",)
    assert replace(record, remediation=None).remediation is None
    assert record.remediation.summary == "Install example"
    assert isinstance(record.requirements, tuple)
    assert record.requirements[0] == {"kind": "python", "distribution": "example"}
    assert record.requirements[1]["version"] == ">=2"
    with pytest.raises(TypeError, match="item assignment"):
        record.requirements[0]["kind"] = "executable"


def test_provider_settings_field_order():
    field_names = [item.name for item in fields(ProviderRecord)]
    settings_index = field_names.index("settings")
    assert field_names[settings_index - 1 : settings_index + 2] == [
        "requirements",
        "settings",
        "remediation",
    ]


def test_provider_settings_default_is_an_owned_empty_mapping():
    provider_args = {
        "kind": "python",
        "distribution": "example",
        "entry_point": "example:provide",
        "capabilities": ["render"],
    }
    first = ProviderRecord(*IDENTITY, **provider_args)
    second = ProviderRecord(*IDENTITY, **provider_args)

    assert isinstance(first.settings, MappingProxyType)
    assert first.settings == second.settings == {}
    assert first.settings is not second.settings
    with pytest.raises(TypeError, match="item assignment"):
        first.settings["engine"] = "example"


def test_provider_settings_owns_and_freezes_nested_tables_and_arrays(baselines):
    flags = ["one", "two"]
    stage = {"flags": flags}
    source = {"stages": [stage]}
    record = replace(baselines["provider"], settings=source)

    flags.append("three")
    stage["enabled"] = False
    source["stages"].clear()

    assert isinstance(record.settings, MappingProxyType)
    assert isinstance(record.settings["stages"][0], MappingProxyType)
    assert record.settings == {"stages": ({"flags": ("one", "two")},)}


@pytest.mark.parametrize(
    ("settings", "error"),
    [
        (["not a table"], CatalogDefinitionError),
        ({"stages": [b"non-native"]}, TypeError),
    ],
)
def test_provider_checks_settings_type_before_requirement_combinations(baselines, settings, error):
    provider = baselines["provider"]
    requirements = [{"kind": "python", "distribution": "example", "version": "<2"}]
    with pytest.raises(CatalogDefinitionError, match=r"version.*incompatible_with"):
        replace(provider, requirements=requirements)
    with pytest.raises(error, match=r"\bsettings\b"):
        replace(provider, settings=settings)
    with pytest.raises(error, match=r"\bsettings\b"):
        replace(provider, requirements=requirements, settings=settings)


@pytest.mark.parametrize(
    ("kind", "field", "value", "error", "message"),
    [
        ("resource", "path", "file", CatalogDefinitionError, "exactly one"),
        ("resource", "url", None, CatalogDefinitionError, "exactly one"),
        ("resource", "url", "http://example.invalid/a", CatalogDefinitionError, "url"),
        ("resource", "url", "https:///a", CatalogDefinitionError, "url"),
        ("resource", "url", "https://user@example.invalid/a", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid/a#fragment", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid/a#", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid/a b", CatalogDefinitionError, "url"),
        ("resource", "url", "https://exa mple.invalid/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://%/file", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid/%zz", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid/?q=%2", CatalogDefinitionError, "url"),
        ("resource", "url", "https://ex..ample.invalid/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid../", CatalogDefinitionError, "url"),
        ("resource", "url", "https://m\u00fcnchen.invalid/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid:/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid:65536/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://[::1%25en0]/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://[abc]/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://[1:2:3]/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://[]/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://[::1]suffix/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://[v1.future]/", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid/a\x1fb", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid\\other/a", CatalogDefinitionError, "url"),
        ("resource", "url", "https://[::1/file", CatalogDefinitionError, "url"),
        ("resource", "url", "https://example.invalid:other/a", CatalogDefinitionError, "url"),
        ("resource", "url", 12, CatalogDefinitionError, "url"),
        ("resource", "sha256", "A" * 64, CatalogDefinitionError, "sha256"),
        ("resource", "sha256", "0" * 63, CatalogDefinitionError, "sha256"),
        ("resource", "sha256", None, TypeError, "sha256"),
        ("resource", "entry_sha256", "x", CatalogDefinitionError, "entry_sha256"),
        ("resource", "archive_entry", None, CatalogDefinitionError, "entry_sha256"),
        ("resource", "archive_entry", "folder/../doc.xml", CatalogDefinitionError, "archive_entry"),
        ("resource", "media_type", "text/", CatalogDefinitionError, "media_type"),
        (
            "resource",
            "media_type",
            "text/plain; charset=UTF-8",
            CatalogDefinitionError,
            "media_type",
        ),
        ("resource", "media_type", "text/\N{KELVIN SIGN}", CatalogDefinitionError, "media_type"),
        ("resource", "byte_size", -1, CatalogDefinitionError, "byte_size"),
        ("resource", "byte_size", True, CatalogDefinitionError, "byte_size"),
        ("resource", "byte_size", 1.0, CatalogDefinitionError, "byte_size"),
        ("resource", "license", 1, CatalogDefinitionError, "license"),
        ("resource", "license", " \t", CatalogDefinitionError, "license"),
        ("resource", "role", " \t", CatalogDefinitionError, "role"),
        ("resource", "role", b"fixture", TypeError, "role"),
        ("schema", "language", "xml", CatalogDefinitionError, "language"),
        ("schema", "language", ["xsd"], CatalogDefinitionError, "language"),
        ("schema", "resource", "format/doc", CatalogDefinitionError, "resource"),
        ("schema", "resource", "invalid", CatalogDefinitionError, "resource"),
        ("schema", "resource", None, TypeError, "resource"),
        ("schema", "namespaces", [""], CatalogDefinitionError, "namespaces"),
        ("schema", "namespaces", "urn:doc", CatalogDefinitionError, "namespaces"),
        ("schema", "engine_settings", [], CatalogDefinitionError, "engine_settings"),
        ("schema", "engine_settings", {"missing": None}, TypeError, "engine_settings"),
        ("schema", "engine_settings", {"callback": str}, TypeError, "engine_settings"),
        ("schema", "engine_settings", {"set": {1}}, TypeError, "engine_settings"),
        ("schema", "engine_settings", {9: "value"}, TypeError, "engine_settings"),
        ("schema", "suggested_for", ["provider/doc"], CatalogDefinitionError, "suggested_for"),
        ("format", "representation", "document", CatalogDefinitionError, "representation"),
        ("format", "extensions", ["..xml"], CatalogDefinitionError, "extensions"),
        ("format", "extensions", ["bad suffix"], CatalogDefinitionError, "extensions"),
        ("format", "root_namespaces", [""], CatalogDefinitionError, "root_namespaces"),
        ("format", "root_local_names", [""], CatalogDefinitionError, "root_local_names"),
        ("format", "package_members", ["x//a"], CatalogDefinitionError, "package_members"),
        ("format", "importer", "resource/doc", CatalogDefinitionError, "importer"),
        ("format", "exporter", "schema/doc", CatalogDefinitionError, "exporter"),
        (
            "format",
            "suggested_schemas",
            ["format/doc"],
            CatalogDefinitionError,
            "suggested_schemas",
        ),
        ("format", "resource_bag", ["format/doc"], CatalogDefinitionError, "resource_bag"),
        ("profile", "source_format", "transform/doc", CatalogDefinitionError, "source_format"),
        ("profile", "actions", ["check"], CatalogDefinitionError, "actions"),
        ("profile", "actions", [None], TypeError, "actions"),
        ("profile", "bindings", [""], CatalogDefinitionError, "bindings"),
        ("profile", "outputs", [""], CatalogDefinitionError, "outputs"),
        ("profile", "metadata", {"extra": []}, CatalogDefinitionError, "metadata"),
        ("profile", "metadata", {"extra": b"x"}, TypeError, "metadata"),
        ("transform", "input", "resource/file", CatalogDefinitionError, "input"),
        ("transform", "output", "provider/render", CatalogDefinitionError, "output"),
        ("transform", "provider", "format/doc", CatalogDefinitionError, "provider"),
        ("transform", "capability", "", CatalogDefinitionError, "capability"),
        ("transform", "fidelity", False, CatalogDefinitionError, "fidelity"),
        ("transform", "fidelity", " \t", CatalogDefinitionError, "fidelity"),
        ("transform", "loss", 0, CatalogDefinitionError, "loss"),
        ("transform", "loss", " \t", CatalogDefinitionError, "loss"),
        ("transform", "capability", " \t", CatalogDefinitionError, "capability"),
        ("transform", "cost", -0.5, CatalogDefinitionError, "cost"),
        ("transform", "cost", float("nan"), CatalogDefinitionError, "cost"),
        ("transform", "cost", True, CatalogDefinitionError, "cost"),
        ("transform", "cost", "0", CatalogDefinitionError, "cost"),
        ("transform", "required_bindings", [""], CatalogDefinitionError, "required_bindings"),
        ("transform", "settings", [2], CatalogDefinitionError, "settings"),
        ("transform", "resources", [], CatalogDefinitionError, "resources"),
        ("transform", "guarantees", [1], CatalogDefinitionError, "guarantees"),
        ("transform", "modes", "cli", CatalogDefinitionError, "modes"),
        ("transform", "modes", [object()], TypeError, "modes"),
        ("provider", "kind", "Python", CatalogDefinitionError, "kind"),
        ("provider", "kind", CatalogKind.PROVIDER, TypeError, "kind"),
        ("provider", "distribution", [], CatalogDefinitionError, "distribution"),
        ("provider", "distribution", " \t", CatalogDefinitionError, "distribution"),
        ("provider", "entry_point", {}, CatalogDefinitionError, "entry_point"),
        ("provider", "entry_point", " \t", CatalogDefinitionError, "entry_point"),
        ("provider", "capabilities", [], CatalogDefinitionError, "capabilities"),
        ("provider", "capabilities", [""], CatalogDefinitionError, "capabilities"),
        ("provider", "capabilities", ["render", "render"], CatalogDefinitionError, "capabilities"),
        ("provider", "requirements", ["python"], CatalogDefinitionError, "requirements"),
        ("provider", "requirements", [{}], CatalogDefinitionError, "requirements.*kind"),
        (
            "provider",
            "requirements",
            [{"kind": "other"}],
            CatalogDefinitionError,
            "requirements.*kind",
        ),
        ("provider", "requirements", [{"kind": "python"}], CatalogDefinitionError, "distribution"),
        ("provider", "requirements", [{"kind": "executable"}], CatalogDefinitionError, "name"),
        (
            "provider",
            "requirements",
            [{"kind": "python", "distribution": "x", "name": "y"}],
            CatalogDefinitionError,
            "name",
        ),
        (
            "provider",
            "requirements",
            [{"kind": "python", "distribution": "x", "install": True}],
            CatalogDefinitionError,
            "install",
        ),
        (
            "provider",
            "requirements",
            [{"kind": "python", "distribution": "x", "version": "<2"}],
            CatalogDefinitionError,
            "incompatible_with",
        ),
        (
            "provider",
            "requirements",
            [{"kind": "executable", "name": "x", "incompatible_with": ""}],
            CatalogDefinitionError,
            "incompatible_with",
        ),
        (
            "provider",
            "requirements",
            [{"kind": "python", "distribution": b"x"}],
            TypeError,
            "distribution",
        ),
        ("provider", "remediation", {"summary": "install"}, CatalogDefinitionError, "remediation"),
        ("provider", "remediation", object(), TypeError, "remediation"),
        (
            "provider",
            "remediation",
            Remediation(" \t"),
            CatalogDefinitionError,
            r"remediation\.summary",
        ),
        ("provider", "settings", None, TypeError, "settings"),
        ("schema", "namespace", 42, CatalogIdentityError, "namespace"),
        ("schema", "name", ".", CatalogIdentityError, "name"),
        ("schema", "revision", 1, CatalogIdentityError, "revision"),
        ("formula", "profile", 1, CatalogDefinitionError, "profile"),
        ("formula", "guarantees", [1], CatalogDefinitionError, "guarantees"),
        ("formula", "resources", {"css": 1}, CatalogDefinitionError, "resources"),
        ("requirement", "requires", [], CatalogDefinitionError, "requires"),
        ("requirement", "setup", None, TypeError, "setup"),
        ("schema", "description", 1, CatalogDefinitionError, "description"),
        ("schema", "provenance", {"source_id": "reader"}, CatalogDefinitionError, "provenance"),
        (
            "schema",
            "extension_data",
            {"plugins": "value"},
            CatalogDefinitionError,
            "extension_data",
        ),
    ],
)
def test_record_rejects_one_invalid_field(baselines, kind, field, value, error, message):
    with pytest.raises(error, match=message):
        replace(baselines[kind], **{field: value})


@pytest.mark.parametrize(
    ("kind", "changes", "error", "message"),
    [
        ("resource", {"archive_entry": None, "entry_sha256": b"x"}, TypeError, "entry_sha256"),
        (
            "resource",
            {"archive_entry": None, "entry_sha256": 3},
            CatalogDefinitionError,
            r"entry_sha256.*string",
        ),
        ("resource", {"path": "file", "sha256": "bad"}, CatalogDefinitionError, "sha256"),
        ("resource", {"path": "file", "url": object()}, TypeError, "url"),
        ("resource", {"path": "file", "byte_size": True}, CatalogDefinitionError, "byte_size"),
        ("schema", {"namespace": 3, "resource": b"x"}, TypeError, "resource"),
        (
            "schema",
            {"language": "unsupported", "namespaces": [42]},
            CatalogDefinitionError,
            "namespaces",
        ),
        ("schema", {"namespace": "has space", "name": 3}, CatalogIdentityError, r"name.*string"),
        ("schema", {"namespace": 3, "name": 4}, CatalogIdentityError, r"namespace.*string"),
        (
            "format",
            {"representation": "unsupported", "resource_bag": ["resource/ok", b"x"]},
            TypeError,
            "resource_bag",
        ),
        (
            "format",
            {"representation": "unsupported", "media_type": 42},
            CatalogDefinitionError,
            "media_type",
        ),
        ("profile", {"source_format": "invalid", "actions": [{}, b"x"]}, TypeError, "actions"),
        (
            "profile",
            {"source_format": "invalid", "metadata": {"bad": []}},
            CatalogDefinitionError,
            "metadata",
        ),
        ("transform", {"input": "invalid", "cost": True}, CatalogDefinitionError, "cost"),
        (
            "transform",
            {"input": "invalid", "required_bindings": [object()]},
            TypeError,
            "required_bindings",
        ),
        (
            "provider",
            {"kind": "Invalid", "requirements": [{"kind": "python", "version": b"x"}]},
            TypeError,
            "version",
        ),
        ("provider", {"kind": "Invalid", "remediation": {}}, CatalogDefinitionError, "remediation"),
    ],
)
def test_record_checks_all_types_before_value_and_dependency_rules(
    baselines, kind, changes, error, message
):
    with pytest.raises(error, match=message):
        replace(baselines[kind], **changes)


@pytest.mark.parametrize(
    ("value", "error", "message"),
    [(b"x", TypeError, "base_directory"), (3, CatalogDefinitionError, r"base_directory.*string")],
)
def test_provenance_checks_base_type_before_exclusivity(value, error, message):
    source = ManifestProvenance(
        "reader",
        sha256=DIGEST,
        manifest_revision="1",
        manifest_id="example/manifest",
        package=PackageLocator("example"),
    )
    with pytest.raises(error, match=message):
        replace(source, base_directory=value)


def test_package_locator_checks_types_before_values():
    with pytest.raises(TypeError, match="directory"):
        PackageLocator("not/module", directory=b"x")


def test_action_checks_all_types_before_kind_or_required_fields():
    with pytest.raises(TypeError, match="other"):
        ActionSpec("step", "invalid", {"required": 3, "other": {"bad": None}})
    with pytest.raises(CatalogDefinitionError, match="required"):
        ActionSpec("step", "invalid", {"required": 3})


@pytest.mark.parametrize(
    ("requirement", "error", "message"),
    [
        ({"kind": "python", "version": 3}, CatalogDefinitionError, "version"),
        ({"kind": "python", "version": b"x"}, TypeError, "version"),
        (
            {"kind": "python", "distribution": "x", "version": "<2", "incompatible_with": " \t"},
            CatalogDefinitionError,
            "incompatible_with",
        ),
        (
            {
                "kind": "executable",
                "name": "x",
                "version": " \t",
                "incompatible_with": "capability",
            },
            CatalogDefinitionError,
            "version",
        ),
        ({"kind": "executable", "name": " \t"}, CatalogDefinitionError, "name"),
    ],
)
def test_requirement_checks_types_and_nonblank_text_before_combinations(
    baselines, requirement, error, message
):
    with pytest.raises(error, match=message):
        replace(baselines["provider"], requirements=[requirement])


def test_wrong_kind_requirement_key_still_checks_native_values(baselines):
    requirement = {"kind": "python", "distribution": "demo", "name": {"value": b"not TOML"}}
    with pytest.raises(TypeError, match=r"requirements\.name\.value.*native TOML"):
        replace(baselines["provider"], requirements=[requirement])


def test_description_still_preserves_blank_text(baselines):
    assert replace(baselines["provider"], description=" \t").description == " \t"


def test_action_requires_nonblank_text_fields():
    with pytest.raises(CatalogDefinitionError, match="destination"):
        ActionSpec("write", "sink", {"input": "source", "destination": " \t"})


def test_tuple_fields_accept_other_sequences(baselines):
    from collections import UserList

    record = replace(baselines["format"], resource_bag=UserList(["resource/a@1", "resource/b"]))
    assert tuple(str(ref) for ref in record.resource_bag) == ("resource/a@1", "resource/b")


@pytest.mark.parametrize("path", ["", "../file", "some/../file", "some\\..\\file", "a\x00b", 2])
def test_local_resource_rejects_invalid_path(path):
    baseline = ResourceRecord(*IDENTITY, path="valid", sha256=DIGEST, media_type="text/plain")
    with pytest.raises(CatalogDefinitionError, match="path"):
        replace(baseline, path=path)


@pytest.mark.parametrize(
    "value", ["", "/path", "folder\\path", "foo\x00bar", "./x", "bad/../file", "a//b", "a/b/", 5]
)
def test_archive_names_must_be_canonical(value):
    with pytest.raises(CatalogDefinitionError, match="archive_entry"):
        validate_archive_entry(value)


def test_archive_entry_preserves_exact_spelling():
    assert validate_archive_entry("app/a.b-c_d") == "app/a.b-c_d"
    with pytest.raises(TypeError, match="archive_entry"):
        validate_archive_entry(b"app/temp")


def test_extensions_deep_copy_arrays_tables_and_all_native_scalar_kinds(baselines):
    scalars = [
        "config",
        1,
        0.25,
        True,
        datetime(2026, 12, 6, tzinfo=UTC),
        date(2026, 12, 6),
        time(12, 30),
    ]
    nested = {"plugins": {"values": [scalars, {"active": True}]}}
    record = replace(baselines["schema"], extension_data=nested)
    frozen = record.extension_data
    assert isinstance(frozen, MappingProxyType)
    assert isinstance(frozen["plugins"], MappingProxyType)
    assert frozen["plugins"]["values"] == (tuple(scalars), {"active": True})
    assert [type(value) for value in frozen["plugins"]["values"][0]] == [
        str,
        int,
        float,
        bool,
        datetime,
        date,
        time,
    ]
    nested["plugins"]["values"][1]["active"] = False
    scalars.clear()
    assert frozen["plugins"]["values"][1]["active"] is True
    assert frozen["plugins"]["values"][0][0] == "config"
    with pytest.raises(TypeError, match="item assignment"):
        frozen["plugins"]["new"] = 1


def test_shared_native_containers_are_copied_but_cycles_are_rejected(baselines):
    shared = {"enabled": True}
    schema = baselines["schema"]
    settings = replace(schema, engine_settings={"shared": [shared, shared]}).engine_settings
    assert settings["shared"] == ({"enabled": True}, {"enabled": True})
    shared["enabled"] = False
    assert settings["shared"] == ({"enabled": True}, {"enabled": True})
    shared["self"] = [shared]
    with pytest.raises(TypeError, match=r"engine_settings.*cycle"):
        replace(schema, engine_settings={"shared": shared})


def test_deep_native_record_table_is_validated_and_frozen_without_python_recursion(baselines):
    levels = sys.getrecursionlimit() + 10
    leaf = {"value": "before"}
    table = leaf
    for _ in range(levels):
        table = {"node": [table]}
    record = replace(baselines["schema"], engine_settings=table)
    leaf["value"] = "after"
    frozen = record.engine_settings
    for _ in range(levels):
        assert type(frozen) is MappingProxyType
        array = frozen["node"]
        assert type(array) is tuple
        (frozen,) = array
    assert type(frozen) is MappingProxyType
    assert frozen["value"] == "before"


def test_provenance_accepts_package_or_base_and_owns_information(baselines):
    package = PackageLocator("example.resources", "data/xml")
    assert (package.anchor, package.directory) == ("example.resources", "data/xml")
    assert PackageLocator("example").directory == ""
    source = ManifestProvenance(
        "reader",
        sha256=DIGEST,
        manifest_revision="2026-12-06",
        manifest_id="project/catalog",
        package=package,
        distribution="project",
        distribution_version="0.2026",
        entry_point="catalog",
        manifest_path="catalog.toml",
    )
    record = replace(baselines["schema"], provenance=source)
    assert record.provenance is source and record.id.revision == "1"
    assert (
        source.manifest_id,
        source.distribution,
        source.distribution_version,
        source.entry_point,
        source.manifest_path,
    ) == (
        "project/catalog",
        "project",
        "0.2026",
        "catalog",
        "catalog.toml",
    )
    local = replace(source, package=None, base_directory="/catalog")
    assert local.base_directory == "/catalog" and local.package is None
    assert hash(source) == hash(replace(source))
    assert not hasattr(source, "__dict__") and not hasattr(package, "__dict__")
    with pytest.raises(FrozenInstanceError, match="source_id"):
        source.source_id = "other"
    with pytest.raises(FrozenInstanceError, match="directory"):
        package.directory = "other"


@pytest.mark.parametrize(
    ("field", "value", "error", "message"),
    [
        ("source_id", "", CatalogDefinitionError, "source_id"),
        ("sha256", "no", CatalogDefinitionError, "sha256"),
        ("manifest_revision", "no/1", CatalogDefinitionError, "manifest_revision"),
        ("manifest_revision", False, CatalogDefinitionError, "manifest_revision"),
        ("manifest_id", "", CatalogDefinitionError, "manifest_id"),
        ("manifest_id", "a/../b", CatalogDefinitionError, "manifest_id"),
        ("manifest_id", 2, CatalogDefinitionError, "manifest_id"),
        ("base_directory", 1, CatalogDefinitionError, "base_directory"),
        ("package", {"anchor": "example"}, CatalogDefinitionError, "package"),
        ("package", PackageLocator("example"), CatalogDefinitionError, "base_directory.*package"),
        ("distribution_version", b"2026", TypeError, "distribution_version"),
    ],
)
def test_provenance_rejects_invalid_field(field, value, error, message):
    baseline = ManifestProvenance(
        "reader",
        sha256=DIGEST,
        manifest_revision="1",
        manifest_id="example/manifest",
        base_directory="/a",
    )
    with pytest.raises(error, match=message):
        replace(baseline, **{field: value})


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("anchor", "module/data", CatalogDefinitionError),
        ("anchor", "mod..sub", CatalogDefinitionError),
        ("anchor", [], CatalogDefinitionError),
        ("directory", "/app", CatalogDefinitionError),
        ("directory", "a/../b", CatalogDefinitionError),
        ("directory", "a\\b", CatalogDefinitionError),
        ("directory", "a\x00b", CatalogDefinitionError),
        ("directory", None, TypeError),
    ],
)
def test_package_locator_rejects_invalid_field(field, value, error):
    with pytest.raises(error, match=field):
        replace(PackageLocator("example.modules"), **{field: value})


ACTION_VALUES = [
    ("validate", {"select": "/", "schema": "s", "required": True, "options": {"list": [1]}}),
    ("import", {"importer": "adapter", "input": "inline", "select": "/", "options": {}}),
    ("bind", {"from": "action", "adapter": "a", "select": "//item", "name": "item"}),
    (
        "transform",
        {
            "transform": "t",
            "input": "bound",
            "output": "rendered",
            "settings": {},
            "require_valid": "check",
        },
    ),
    ("gate", {"require": ["a", "b"]}),
    ("group", {"mode": "parallel", "actions": (), "capability_fallback": {"name": "alt"}}),
    ("sink", {"input": "payload", "destination": "final", "overwrite": False}),
]


@pytest.mark.parametrize(("kind", "values"), ACTION_VALUES)
def test_action_preserves_order_and_accepts_per_kind_fields(kind, values):
    action = ActionSpec("step", kind, values)
    assert (action.id, action.kind) == ("step", kind)
    assert tuple(action.values) == tuple(values)
    assert isinstance(action.values, MappingProxyType)
    assert not hasattr(action, "__dict__")
    with pytest.raises(FrozenInstanceError, match="kind"):
        action.kind = "sink"
    if kind == "gate":
        assert action.values["require"] == ("a", "b")
    elif kind == "group":
        assert action.values["actions"] == ()
    elif kind == "validate":
        assert action.values["options"] == {"list": (1,)}


@pytest.mark.parametrize(
    ("kind", "required"),
    [
        ("validate", "schema"),
        ("import", "importer"),
        ("bind", "from"),
        ("transform", "transform"),
        ("gate", "require"),
        ("group", "actions"),
        ("sink", "input"),
        ("sink", "destination"),
    ],
)
def test_each_action_requires_its_own_fields(kind, required):
    values = dict(dict(ACTION_VALUES)[kind])
    del values[required]
    with pytest.raises(CatalogDefinitionError, match=required):
        ActionSpec("step", kind, values)


@pytest.mark.parametrize(
    ("kind", "key", "value", "error"),
    [
        ("validate", "unknown", True, CatalogDefinitionError),
        ("validate", "schema", False, CatalogDefinitionError),
        ("validate", "required", 1, CatalogDefinitionError),
        ("import", "select", ["x"], CatalogDefinitionError),
        ("bind", "name", None, TypeError),
        ("transform", "settings", [], CatalogDefinitionError),
        ("transform", "require_valid", 1, CatalogDefinitionError),
        (
            "group",
            "capability_fallback",
            {"nested": (ActionSpec("n", "gate", {"require": []}),)},
            CatalogDefinitionError,
        ),
        ("group", "actions", "gate", CatalogDefinitionError),
        ("group", "actions", [{}], CatalogDefinitionError),
        ("group", "actions", (object(),), TypeError),
        ("gate", "require", [True], CatalogDefinitionError),
        ("gate", "require", "action", CatalogDefinitionError),
        ("sink", "overwrite", b"yes", TypeError),
        ("sink", "destination", ActionSpec("n", "gate", {"require": []}), CatalogDefinitionError),
    ],
)
def test_action_rejects_one_invalid_value(kind, key, value, error):
    values = {**dict(ACTION_VALUES)[kind], key: value}
    with pytest.raises(error, match=key):
        ActionSpec("step", kind, values)


@pytest.mark.parametrize("nested_group", [False, True], ids=["group", "nested-group"])
@pytest.mark.parametrize(
    ("use_action", "error"),
    [
        pytest.param(True, TypeError, id="non-native"),
        pytest.param(False, CatalogDefinitionError, id="native"),
    ],
)
def test_group_classifies_malformed_child_tables(use_action, error, nested_group):
    step = ActionSpec("step", "gate", {"require": []})
    values = {"actions": ({"nested": step if use_action else "text"},)}
    with pytest.raises(error, match=r"values\.actions"):
        if nested_group:
            # Nested actions are constructed before the outer group receives them.
            ActionSpec("outer", "group", {"actions": (ActionSpec("inner", "group", values),)})
        else:
            ActionSpec("g", "group", values)


def test_group_prioritizes_non_native_actions_over_other_field_errors():
    step = ActionSpec("step", "gate", {"require": []})
    with pytest.raises(TypeError, match=r"values\.actions\.nested"):
        ActionSpec(
            "g",
            "group",
            {"mode": False, "actions": ({"nested": {"deeper": [step]}},)},
        )


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("id", "", CatalogDefinitionError),
        ("id", 7, CatalogDefinitionError),
        ("kind", "explode", CatalogDefinitionError),
        ("kind", 2, CatalogDefinitionError),
        ("values", [], CatalogDefinitionError),
        ("values", {1: "x"}, TypeError),
    ],
)
def test_action_rejects_invalid_outer_fields(field, value, error):
    action = ActionSpec("step", "validate", {"schema": "s"})
    with pytest.raises(error, match=field):
        replace(action, **{field: value})


def test_action_keeps_actions_and_accepts_both_require_valid_forms():
    values = {"transform": "t", "require_valid": True}
    child = ActionSpec("child", "transform", values)
    values["require_valid"] = False
    assert child.values["require_valid"] is True
    assert ActionSpec("g", "group", {"actions": (child,)}).values["actions"][0] is child


def test_profile_rejects_duplicate_id_across_nested_groups(baselines):
    record = baselines["profile"]
    another = ActionSpec(
        "other-group",
        "group",
        {
            "actions": (
                ActionSpec(
                    "deeper", "group", {"actions": (ActionSpec("check", "gate", {"require": []}),)}
                ),
            )
        },
    )
    with pytest.raises(CatalogDefinitionError, match=r"actions.*duplicate.*check"):
        replace(record, actions=(*record.actions, another))
