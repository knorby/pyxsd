"""Version-1 formula, transform, and requirement record contracts."""

from __future__ import annotations

import builtins
import importlib
import importlib.metadata
import json
import re
import sys
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import FrozenInstanceError, fields, replace
from pathlib import Path
from types import ModuleType

import pytest

from pyxsd.catalog import (
    Catalog,
    CatalogConflict,
    CatalogDefinitionError,
    CatalogId,
    CatalogIdentityError,
    CatalogKind,
    CatalogLock,
    CatalogLockError,
    CatalogRef,
    CatalogSettings,
    ExtensionGrant,
    FormulaPreflight,
    FormulaRecord,
    ManifestOffer,
    ManifestReader,
    PackageCatalogSource,
    RequirementRecord,
    ResolvedFormula,
    ResourceCache,
    TransformMode,
    TransformRecord,
    VerifiedResourceStore,
    build_bundle,
    resolve_formula,
)
from pyxsd.catalog.formulas import (
    _closure,
    _extension_dependencies,
    _formula_extensions,
    formula_closure,
)

FIXTURES = Path(__file__).parent / "fixtures" / "formulas"
BASE = (FIXTURES / "base.toml").read_text(encoding="utf-8")
CONTRIBUTOR_A = (FIXTURES / "contributor-a.toml").read_text(encoding="utf-8")
CONTRIBUTOR_B = (FIXTURES / "contributor-b.toml").read_text(encoding="utf-8")
SOURCES = ("base.toml", "contributor-a.toml", "contributor-b.toml")
TEXTS = (BASE, CONTRIBUTOR_A, CONTRIBUTOR_B)
# Manifest bodies in this module are wrapped on load; whole manifests are not.
ENVELOPE = (
    'catalog_version = 1\nmanifest_id = "demo/envelope"\n'
    'namespace = "demo"\nmanifest_revision = "1"\n\n'
)
ROOT_KEYS = {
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


def ref(kind, name, revision="1"):
    return f"catalog:demo/{kind}/{name}@{revision}"


def relative(text):
    return CatalogRef.parse(text, default_namespace="demo")


def pointer(parent, key):
    return f"{parent}/{str(key).replace('~', '~0').replace('/', '~1')}"


FORMULA = ref("formula", "bar-to-foo")
DIRECT = ref("transform", "bar-to-foo-direct")
DIRECT_CLI = ref("requirement", "direct-cli")
DIRECT_PYTHON = ref("requirement", "direct-python")
PROFILE = ref("profile", "bar-profile")
BAR = ref("format", "bar-xml")
FOO = ref("format", "foo")
FOO_HTML = ref("format", "foo-html")
PROVIDER = ref("provider", "demo")
BAR_SCHEMA = ref("schema", "bar-schema")
BAR_XSD = ref("resource", "bar-xsd")
STYLESHEET = ref("resource", "stylesheet")
A_TEMPLATE = ref("resource", "a-template")
B_CONFIG = ref("resource", "b-config")
A_RUNNER = ref("requirement", "a-runner")
B_ENGINE = ref("requirement", "b-engine")
T_A2 = ref("transform", "a-html-to-foo")
T_B = ref("transform", "b-bar-to-foo")


class Offers:
    """A catalog source holding exact manifest text snapshots of the fixtures."""

    overrides: tuple[str, ...] = ()

    def __init__(self, *manifests: tuple[str, str]) -> None:
        self._offers = tuple(
            ManifestOffer(text.encode("utf-8"), source_id, base_directory=str(FIXTURES))
            for source_id, text in manifests
        )

    def manifests(self):
        return iter(self._offers)


class Repeated(Mapping):
    """A mapping that yields one key twice, which a dict cannot express."""

    def __init__(self, key, first, second):
        self.key, self.first, self.second = key, first, second

    def __iter__(self) -> Iterator[str]:
        return iter((self.key, self.key))

    def __len__(self):
        return 2

    def __getitem__(self, key):
        if key != self.key:
            raise KeyError(key)
        return self.first


def source(name):
    return str(FIXTURES / name)


def manifest(text):
    """Wrap a manifest body in the version-1 envelope; a whole manifest passes through."""
    return text if re.search(r"(?m)^catalog_version\s*=", text) else ENVELOPE + text


def build(*manifests, settings=None):
    """Load ``(source_id, text)`` manifest pairs that share the fixture directory."""
    return Catalog.load(
        [Offers(*((source_id, manifest(text)) for source_id, text in manifests))],
        settings=settings,
    )


def fixture_catalog(extra=(), settings=None):
    """The three fixture manifests, optionally with further ``(source, text)`` pairs."""
    texts = dict(zip(SOURCES, TEXTS, strict=True))
    return build(
        *((source(name), text) for name, text in texts.items()),
        *extra,
        settings=settings,
    )


def read(text):
    return ManifestReader.read(
        text.encode("utf-8"), source_id="formulas.toml", base_directory=str(FIXTURES)
    )


def changed(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new)


def with_transform(table):
    start = BASE.index("[transforms.bar-to-foo-direct]")
    end = BASE.index("[requirements.direct-python]")
    return BASE[:start] + table + "\n" + BASE[end:]


def with_formula(table):
    return BASE[: BASE.index("[formulas.bar-to-foo]")] + table


def with_requirement(table):
    start = BASE.index("[requirements.direct-python]")
    return BASE[:start] + table + "\n" + BASE[start:]


def requirement(layer, kind, requires, setup='setup = { summary = "s" }'):
    return (
        '[requirements.bar-data]\nrevision = "1"\n'
        f'layer = "{layer}"\nkind = "{kind}"\nrequires = {{ {requires} }}\n{setup}\n'
    )


def install_package(root, name, files, monkeypatch):
    package = root / name
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    for member, data in files.items():
        (package / member).write_bytes(data)
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setitem(sys.modules, name, ModuleType(name))
    monkeypatch.delitem(sys.modules, name)
    return name


# -- manifest versions and record parsing ------------------------------------------


def test_v1_manifest_reads_every_record_table_with_shared_evidence():
    manifest = read(BASE)
    assert tuple(map(str, manifest.records)) == (
        BAR_XSD,
        STYLESHEET,
        BAR,
        FOO,
        BAR_SCHEMA,
        PROFILE,
        PROVIDER,
        DIRECT,
        DIRECT_PYTHON,
        DIRECT_CLI,
        FORMULA,
    )
    formula = manifest.records[CatalogId.parse(FORMULA)]
    transform = manifest.records[CatalogId.parse(DIRECT)]
    cli = manifest.records[CatalogId.parse(DIRECT_CLI)]
    assert isinstance(formula, FormulaRecord)
    assert isinstance(transform, TransformRecord)
    assert isinstance(cli, RequirementRecord)
    assert (cli.layer, cli.kind) == ("non-python", "executable")
    assert cli.requires == {"executable": "demo-direct", "version": ">=2"}
    assert cli.setup["package"] == "demo-direct"
    assert cli.setup["channels"] == {
        "homebrew": "brew install demo-direct",
        "apt": "apt-get install demo-direct",
        "manual": "https://example.invalid/demo-direct",
    }
    for record in manifest.records.values():
        assert record.provenance is manifest.provenance
        assert record.extension_data is manifest.extension_data
    for mapping in (formula.resources, cli.requires, cli.setup, cli.setup["channels"]):
        assert isinstance(mapping, Mapping) and not isinstance(mapping, dict)
        with pytest.raises(TypeError):
            mapping["added"] = "entry"


def test_v1_manifest_still_reads_unchanged():
    complete = (Path(__file__).parent / "fixtures" / "complete.toml").read_bytes()
    manifest = ManifestReader.read(
        complete, source_id="fixtures/catalog.toml", supported_extensions=["vendor.required"]
    )
    assert tuple(map(str, manifest.records)) == (
        "catalog:example.demo/schema/example@2",
        "catalog:example.demo/resource/archive@1",
        "catalog:example.demo/format/package@3",
        "catalog:example.demo/profile/demo@4",
        "catalog:example.demo/provider/example@6",
        "catalog:example.demo/transform/convert@4",
    )
    assert {record.id.kind for record in manifest.records.values()} == {
        CatalogKind.SCHEMA,
        CatalogKind.RESOURCE,
        CatalogKind.FORMAT,
        CatalogKind.PROFILE,
        CatalogKind.PROVIDER,
        CatalogKind.TRANSFORM,
    }
    transform = manifest.records[CatalogId.parse("catalog:example.demo/transform/convert@4")]
    assert transform.modes == (TransformMode("in-process"),)


def test_v1_lists_every_implemented_record_table_as_a_root_key():
    manifest = read(BASE)
    assert {record.id.kind for record in manifest.records.values()} >= {
        CatalogKind.RESOURCE,
        CatalogKind.SCHEMA,
        CatalogKind.FORMAT,
        CatalogKind.PROVIDER,
        CatalogKind.REQUIREMENT,
    }
    with pytest.raises(CatalogDefinitionError) as caught:
        read('unexpected = "value"\n' + BASE)
    error = caught.value
    assert error.pointer == "/unexpected"
    assert set(str(error).split("; expected keys: ")[1].split(", ")) == ROOT_KEYS


def test_unknown_root_key_implementations_is_rejected():
    source_text = BASE + (
        '\n[implementations.compat]\nrevision = "1"\n'
        'formula = "formula/bar-to-foo@1"\nsteps = ["transform/bar-to-foo-direct@1"]\n'
    )
    with pytest.raises(
        CatalogDefinitionError, match=r"unknown root key.*implementations"
    ) as caught:
        read(source_text)
    assert caught.value.pointer == "/implementations"
    assert "implementations" not in root_keys_from_message(str(caught.value))


def root_keys_from_message(message):
    return set(message.split("; expected keys: ")[1].split(", "))


@pytest.mark.parametrize("name", ["formula", "requirement"])
def test_formula_and_requirement_kinds_parse_and_print(name):
    assert CatalogKind(name).plural == f"{name}s"
    identity = CatalogId.parse(ref(name, "bar-to-foo"))
    assert identity.kind is CatalogKind(name)
    assert str(identity) == ref(name, "bar-to-foo")
    reference = CatalogRef.parse(f"{name}/bar-to-foo@2", default_namespace="demo")
    assert reference.relative
    assert str(reference.to_id()) == ref(name, "bar-to-foo", "2")


# -- transform records ---------------------------------------------------------------

TRANSFORM_TABLE = """
[transforms.render]
revision = "1"
description = "Atomic transform record."
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
resources = { stylesheet = "resource/stylesheet@1" }
guarantees = ["preserves-lexical-values"]
modes = [
  { transport = "in-process", requirements = ["requirement/direct-python@1"] },
  { transport = "cli", requirements = ["requirement/direct-cli@1"] },
]
"""


def test_transform_owns_modes_resources_and_guarantees():
    manifest = read(ENVELOPE + TRANSFORM_TABLE)
    record = manifest.records[CatalogId.parse(ref("transform", "render"))]
    assert isinstance(record, TransformRecord)
    assert record.modes == (
        TransformMode("in-process", [relative("requirement/direct-python@1")]),
        TransformMode("cli", [relative("requirement/direct-cli@1")]),
    )
    assert record.resources == {"stylesheet": relative("resource/stylesheet@1")}
    assert record.guarantees == ("preserves-lexical-values",)
    without_modes = TRANSFORM_TABLE.replace(
        "modes = [\n"
        '  { transport = "in-process", requirements = ["requirement/direct-python@1"] },\n'
        '  { transport = "cli", requirements = ["requirement/direct-cli@1"] },\n'
        "]\n",
        "",
    )
    default = read(ENVELOPE + without_modes).records[CatalogId.parse(ref("transform", "render"))]
    assert isinstance(default, TransformRecord)
    assert default.modes == (TransformMode("in-process"),)
    empty = read(ENVELOPE + without_modes + "modes = []\n").records[
        CatalogId.parse(ref("transform", "render"))
    ]
    assert isinstance(empty, TransformRecord)
    assert empty.modes == (TransformMode("in-process"),)


TRANSFORM_ERRORS = [
    (
        TRANSFORM_TABLE.replace('input = "format/bar-xml@1"\n', ""),
        "/input",
        ("input",),
        "'input' is required",
    ),
    (
        TRANSFORM_TABLE.replace('input = "format/bar-xml@1"', 'input = "schema/bar-schema@1"'),
        "/input",
        ("input",),
        "input must refer to a format record",
    ),
    (
        TRANSFORM_TABLE.replace('provider = "provider/demo@1"', 'provider = "format/foo@1"'),
        "/provider",
        ("provider",),
        "provider must refer to a provider record",
    ),
    (
        TRANSFORM_TABLE.replace('stylesheet = "resource/stylesheet@1"', "stylesheet = 1"),
        "/resources/stylesheet",
        ("resources", "stylesheet"),
        "resources.stylesheet must be CatalogRef or string",
    ),
    (
        TRANSFORM_TABLE.replace(
            'stylesheet = "resource/stylesheet@1"', 'stylesheet = "format/foo@1"'
        ),
        "/resources/stylesheet",
        ("resources", "stylesheet"),
        "resources must refer to a resource record",
    ),
    (
        TRANSFORM_TABLE.replace(
            'stylesheet = "resource/stylesheet@1"', '"" = "resource/stylesheet@1"'
        ),
        "/resources/",
        ("resources", ""),
        "resources name must be a nonblank string",
    ),
    (
        TRANSFORM_TABLE.replace(
            'guarantees = ["preserves-lexical-values"]', 'guarantees = ["ok", " "]'
        ),
        "/guarantees/1",
        ("guarantees", 1),
        "guarantees must be a nonblank string",
    ),
    (
        TRANSFORM_TABLE.replace('guarantees = ["preserves-lexical-values"]', "guarantees = [1]"),
        "/guarantees/0",
        ("guarantees", 0),
        "guarantees must be string",
    ),
    (
        TRANSFORM_TABLE.replace(
            '{ transport = "cli", requirements = ["requirement/direct-cli@1"] },',
            '{ transport = "cli", requirements = ["requirement/direct-cli@1"] }, '
            '{ transport = "in-process" },',
        ),
        "/modes/2",
        ("modes", 2),
        "modes contains duplicate transport 'in-process'",
    ),
    (
        TRANSFORM_TABLE.replace('{ transport = "in-process",', '{ transport = "carrier-pigeon",'),
        "/modes/0/transport",
        ("transport",),
        "transport must be one of in-process, cli, runner, http",
    ),
    (
        TRANSFORM_TABLE.replace('{ transport = "cli", ', "{ "),
        "/modes/1/transport",
        ("transport",),
        "'transport' is required",
    ),
    (
        TRANSFORM_TABLE.replace('{ transport = "cli", ', "{ transport = 1, "),
        "/modes/1/transport",
        (),
        "transport must be a string",
    ),
    (
        TRANSFORM_TABLE.replace(
            '{ transport = "cli", ', '{ transport = "cli", command = "demo run", '
        ),
        "/modes/1/command",
        (),
        "unknown key 'command'; expected keys: transport, requirements",
    ),
    (
        TRANSFORM_TABLE.replace('"requirement/direct-cli@1"', '"format/foo@1"'),
        "/modes/1/requirements/0",
        ("requirements", 0),
        "requirements must refer to a requirement record",
    ),
    (
        TRANSFORM_TABLE.replace('"requirement/direct-cli@1"', '"requirement/@1"'),
        "/modes/1/requirements/0",
        ("requirements", 0),
        "invalid name",
    ),
    (
        TRANSFORM_TABLE.replace(
            'requirements = ["requirement/direct-cli@1"] }', "requirements = 1 }"
        ),
        "/modes/1/requirements",
        (),
        "expected an array",
    ),
    (
        TRANSFORM_TABLE.replace('"requirement/direct-cli@1"', "1"),
        "/modes/1/requirements/0",
        ("requirements", 0),
        "requirements[0] must be a string",
    ),
    (
        TRANSFORM_TABLE.replace(
            '  { transport = "in-process",', '  "cli",\n  { transport = "in-process",'
        ),
        "/modes/0",
        (),
        "expected a table",
    ),
    (
        TRANSFORM_TABLE[: TRANSFORM_TABLE.index("modes = [")] + "modes = 1\n",
        "/modes",
        (),
        "expected an array",
    ),
    (
        TRANSFORM_TABLE.replace(
            'description = "Atomic transform record."\n',
            'description = "Atomic transform record."\nunexpected = "value"\n',
        ),
        "/unexpected",
        (),
        "expected keys: revision, description, input, output, provider, capability, fidelity, "
        "loss, cost, required_bindings, settings, resources, guarantees, preserves, modes",
    ),
]


@pytest.mark.parametrize(("table", "suffix", "path", "message"), TRANSFORM_ERRORS)
def test_transform_record_errors_point_to_the_field(table, suffix, path, message):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(ENVELOPE + table)
    error = caught.value
    assert error.pointer == "/transforms/render" + suffix
    assert error.path == path
    assert message in str(error)


def test_transform_manifest_modes_default_without_key_and_do_not_invent_cli():
    transform = TransformRecord(
        "demo",
        "render",
        "1",
        input="format/bar-xml@1",
        output="format/foo@1",
        provider="provider/demo@1",
        capability="convert",
    )
    assert transform.modes == (TransformMode("in-process"),)
    with pytest.raises(FrozenInstanceError):
        transform.modes = ()
    mode = TransformMode("cli", ["catalog:demo/requirement/direct-cli@1"])
    assert mode.requirements == (relative("requirement/direct-cli@1"),)
    with pytest.raises(FrozenInstanceError):
        mode.transport = "http"
    with pytest.raises(CatalogDefinitionError, match="transport") as caught:
        TransformMode(1, ())
    assert caught.value.path == ("transport",)
    with pytest.raises(TypeError, match="requirements"):
        TransformMode("cli", [object()])
    with pytest.raises(CatalogDefinitionError, match="requirements must be an array"):
        TransformMode("cli", "requirement/x@1")
    with pytest.raises(CatalogDefinitionError, match="default_namespace") as caught:
        TransformMode("cli", ["requirement/direct-cli@1"])
    assert caught.value.path == ("requirements", 0)
    assert caught.value.pointer is None
    with pytest.raises(CatalogDefinitionError, match="requirement record") as caught:
        TransformMode("cli", ["catalog:demo/format/foo@1"])
    assert caught.value.path == ("requirements", 0)


# -- formula records ----------------------------------------------------------------


FORMULA_TABLE = BASE[BASE.index("[formulas.bar-to-foo]") :]


@pytest.mark.parametrize(
    ("table", "record_id"),
    [(TRANSFORM_TABLE, ref("transform", "render")), (FORMULA_TABLE, FORMULA)],
)
@pytest.mark.parametrize(
    ("value", "expected", "suffix"),
    [
        ('["lexical-values"]', ("lexical-values",), None),
        ('["z", "a", "z"]', ("z", "a", "z"), None),
        ('"lexical-values"', None, "/preserves"),
        ('[" "]', None, "/preserves/0"),
        ("[1]", None, "/preserves/0"),
    ],
)
def test_preserves_parses_like_guarantees(table, record_id, value, expected, suffix):
    header, body = table.strip().split("\n", 1)
    text = f"{ENVELOPE}\n{header}\npreserves = {value}\n{body}\n"
    if suffix is None:
        record = read(text).records[CatalogId.parse(record_id)]
        assert record.preserves == expected
    else:
        with pytest.raises(CatalogDefinitionError) as caught:
            read(text)
        assert caught.value.pointer == "/" + header[1:-1].replace(".", "/") + suffix
        assert "unknown" not in caught.value.message


FORMULA_ERRORS = [
    (
        FORMULA_TABLE.replace('input = "format/bar-xml@1"\n', ""),
        "/input",
        ("input",),
        "'input' is required",
    ),
    (
        FORMULA_TABLE.replace('input = "format/bar-xml@1"', 'input = "schema/bar-schema@1"'),
        "/input",
        ("input",),
        "input must refer to a format record",
    ),
    (
        FORMULA_TABLE.replace('output = "format/foo@1"', 'output = "profile/bar-profile@1"'),
        "/output",
        ("output",),
        "output must refer to a format record",
    ),
    (
        FORMULA_TABLE.replace('profile = "profile/bar-profile@1"', 'profile = "format/foo@1"'),
        "/profile",
        ("profile",),
        "profile must refer to a profile record",
    ),
    (
        FORMULA_TABLE.replace('profile = "profile/bar-profile@1"', 'profile = "profile/@1"'),
        "/profile",
        ("profile",),
        "profile: invalid name",
    ),
    (
        FORMULA_TABLE.replace('stylesheet = "resource/stylesheet@1"', "stylesheet = 1"),
        "/resources/stylesheet",
        ("resources", "stylesheet"),
        "resources.stylesheet must be CatalogRef or string",
    ),
    (
        FORMULA_TABLE.replace(
            'stylesheet = "resource/stylesheet@1"', 'stylesheet = "format/foo@1"'
        ),
        "/resources/stylesheet",
        ("resources", "stylesheet"),
        "resources must refer to a resource record",
    ),
    (
        FORMULA_TABLE.replace('stylesheet = "resource/stylesheet@1"', '"" = "resource/bar-xsd@1"'),
        "/resources/",
        ("resources", ""),
        "resources name must be a nonblank string",
    ),
    (
        FORMULA_TABLE.replace(
            'guarantees = ["keeps-bar-ids", "keeps-values"]', 'guarantees = ["ok", " "]'
        ),
        "/guarantees/1",
        ("guarantees", 1),
        "guarantees must be a nonblank string",
    ),
    (
        FORMULA_TABLE.replace('required_bindings = ["bar"]', "required_bindings = [1]"),
        "/required_bindings/0",
        ("required_bindings", 0),
        "required_bindings must be string",
    ),
    (
        FORMULA_TABLE.replace("requirements = []", 'requirements = ["format/foo@1"]'),
        "/requirements/0",
        ("requirements", 0),
        "requirements must refer to a requirement record",
    ),
    (
        FORMULA_TABLE.replace(
            "[formulas.bar-to-foo.resources]",
            'unexpected = "value"\n\n[formulas.bar-to-foo.resources]',
        ),
        "/unexpected",
        (),
        "expected keys: revision, description, input, output, profile, resources, "
        "required_bindings, guarantees, preserves, requirements",
    ),
]


@pytest.mark.parametrize(("table", "suffix", "path", "message"), FORMULA_ERRORS)
def test_formula_record_errors_point_to_the_field(table, suffix, path, message):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(with_formula(table))
    error = caught.value
    assert error.pointer == "/formulas/bar-to-foo" + suffix
    assert error.path == path
    assert message in str(error)


def test_formula_is_goals_and_constraints_only():
    formula = FormulaRecord(
        "demo",
        "goals",
        "1",
        input="format/bar-xml@1",
        output="format/foo@1",
        profile="profile/bar-profile@1",
        resources={"stylesheet": "resource/stylesheet@1"},
        required_bindings=["bar"],
        guarantees=["keeps-bar-ids", "keeps-values"],
        requirements=["requirement/direct-python@1"],
    )
    assert formula.input.kind is CatalogKind.FORMAT
    assert formula.output.kind is CatalogKind.FORMAT
    assert formula.profile is not None and formula.profile.kind is CatalogKind.PROFILE
    assert formula.resources["stylesheet"].kind is CatalogKind.RESOURCE
    assert formula.requirements[0].kind is CatalogKind.REQUIREMENT
    assert {item.name for item in fields(FormulaRecord)} == {
        "namespace",
        "name",
        "revision",
        "description",
        "provenance",
        "extension_data",
        "input",
        "output",
        "profile",
        "resources",
        "required_bindings",
        "guarantees",
        "preserves",
        "requirements",
    }
    assert not hasattr(formula, "implementation")
    assert not hasattr(formula, "steps")
    legacy = FORMULA_TABLE.replace(
        '[formulas.bar-to-foo]\nrevision = "1"\n',
        '[formulas.bar-to-foo]\nrevision = "1"\nimplementation = "implementation/old@1"\n',
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        read(with_formula(legacy))
    assert caught.value.pointer == "/formulas/bar-to-foo/implementation"
    assert "expected keys" in str(caught.value)


def test_formula_resources_copy_their_input_and_keep_declaration_order():
    formula = FormulaRecord(
        "demo",
        "ordered",
        "1",
        input="format/bar-xml@1",
        output="format/foo@1",
        resources={"zeta": "resource/bar-xsd@1", "alpha": "catalog:demo/resource/stylesheet@1"},
    )
    assert list(formula.resources) == ["zeta", "alpha"]
    assert formula.resources["alpha"] == CatalogRef.parse("catalog:demo/resource/stylesheet@1")
    assert formula.resources["zeta"].namespace == "demo"
    with pytest.raises(TypeError):
        formula.resources["alpha"] = None
    with pytest.raises(FrozenInstanceError):
        formula.input = None


# -- requirement records --------------------------------------------------------------

REQUIREMENT_ERRORS = [
    (
        requirement("runtime", "resource", 'resource = "resource/bar-xsd@1"'),
        ("layer",),
        "layer must be one of data, python, non-python",
    ),
    (
        requirement("data", "executable", 'executable = "x"'),
        ("kind",),
        "kind must be one of bundle for the data layer",
    ),
    (
        requirement("python", "bundle", 'formula = "formula/bar-to-foo@1"'),
        ("kind",),
        "kind must be one of extra, distribution, runner for the python layer",
    ),
    (
        requirement("non-python", "extra", 'distribution = "demo-tools", extra = "direct"'),
        ("kind",),
        "kind must be one of executable, native-library, service for the non-python layer",
    ),
    (
        requirement("data", "bundle", 'resource = "resource/bar-xsd@1"'),
        ("requires", "resource"),
        "unknown requires field 'resource' for kind bundle; expected keys: formula",
    ),
    (
        requirement("data", "bundle", 'distribution = "demo-tools"'),
        ("requires", "distribution"),
        "unknown requires field 'distribution' for kind bundle; expected keys: formula",
    ),
    (
        requirement("python", "distribution", 'distribution = "demo-tools", name = "demo"'),
        ("requires", "name"),
        "unknown requires field 'name' for kind distribution; expected keys: distribution, version",
    ),
    (
        requirement("python", "runner", 'distribution = "demo-tools", extra = "x", module = "m"'),
        ("requires", "protocol"),
        "runner requirements must specify 'protocol'",
    ),
    (
        requirement("data", "bundle", 'formula = "resource/bar-xsd@1"'),
        ("requires", "formula"),
        "requires must refer to a formula record",
    ),
    (
        requirement("python", "extra", 'distribution = "demo-tools", extra = " "'),
        ("requires", "extra"),
        "requires.extra must be a nonblank string",
    ),
    (
        requirement("non-python", "native-library", 'library = ["pango"]'),
        ("requires", "library"),
        "requires.library must be a nonblank string",
    ),
    (
        requirement(
            "non-python", "service", 'configuration_key = "engine_url", endpoint = "https://x"'
        ),
        ("requires", "endpoint"),
        "unknown requires field 'endpoint' for kind service; "
        "expected keys: configuration_key, scheme",
    ),
    (
        requirement(
            "non-python",
            "executable",
            'executable = "demo-direct"',
            setup='setup = { summary = "s", install = "apt-get install demo-direct" }',
        ),
        ("setup", "install"),
        "unknown setup field 'install'; expected keys: summary, extra, package, project, uvx, "
        "channels",
    ),
    (
        requirement("data", "bundle", 'formula = "formula/bar-to-foo@1"', setup="setup = {}"),
        ("setup", "summary"),
        "setup must specify 'summary'",
    ),
    (
        requirement(
            "data", "bundle", 'formula = "formula/bar-to-foo@1"', setup='setup = { summary = " " }'
        ),
        ("setup", "summary"),
        "setup.summary must be a nonblank string",
    ),
    (
        requirement(
            "python",
            "extra",
            'distribution = "demo-tools", extra = "direct"',
            setup='setup = { summary = "s", extra = ["demo-tools[direct]"] }',
        ),
        ("setup", "extra"),
        "setup.extra must be a nonblank string",
    ),
    (
        requirement(
            "non-python",
            "executable",
            'executable = "demo-direct"',
            setup='setup = { summary = "s", channels = "brew install demo-direct" }',
        ),
        ("setup", "channels"),
        "setup.channels must be a table of channel guidance",
    ),
    (
        requirement(
            "non-python",
            "executable",
            'executable = "demo-direct"',
            setup='setup = { summary = "s", channels = { apt = " " } }',
        ),
        ("setup", "channels", "apt"),
        "setup.channels.apt must be a nonblank string",
    ),
    (
        requirement(
            "non-python",
            "executable",
            'executable = "demo-direct"',
            setup='setup = { summary = "s", channels = { "" = "apt-get install x" } }',
        ),
        ("setup", "channels", ""),
        "channels name must be a nonblank string",
    ),
    (
        '[requirements.bar-data]\nrevision = "1"\nlayer = "data"\nkind = "bundle"\n'
        'setup = { summary = "s" }\n',
        ("requires",),
        "'requires' is required",
    ),
    (
        '[requirements.bar-data]\nrevision = "1"\nlayer = "data"\nkind = "bundle"\n'
        'requires = { formula = "formula/bar-to-foo@1" }\n',
        ("setup",),
        "'setup' is required",
    ),
]


@pytest.mark.parametrize(("table", "path", "message"), REQUIREMENT_ERRORS)
def test_requirement_record_errors_point_to_the_field(table, path, message):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(with_requirement(table))
    error = caught.value
    assert error.pointer == "/requirements/bar-data" + "".join(pointer("", part) for part in path)
    assert error.path == path
    assert message in str(error)


REQUIREMENT_KINDS = [
    ("bundle", "data", 'formula = "formula/bar-to-foo@1"', {"formula": "formula/bar-to-foo@1"}),
    (
        "extra",
        "python",
        'distribution = "demo-tools", extra = "direct"',
        {"distribution": "demo-tools", "extra": "direct"},
    ),
    (
        "distribution",
        "python",
        'distribution = "demo-tools", version = ">=2"',
        {"distribution": "demo-tools", "version": ">=2"},
    ),
    (
        "runner",
        "python",
        'distribution = "demo-tools", extra = "styled", module = "demo_tools.styled", protocol = "1"',
        {
            "distribution": "demo-tools",
            "extra": "styled",
            "module": "demo_tools.styled",
            "protocol": "1",
        },
    ),
    ("executable", "non-python", 'executable = "demo-direct"', {"executable": "demo-direct"}),
    ("native-library", "non-python", 'library = "pango-1.0"', {"library": "pango-1.0"}),
    (
        "service",
        "non-python",
        'configuration_key = "engine_url"',
        {"configuration_key": "engine_url", "scheme": "http"},
    ),
    (
        "service",
        "non-python",
        'configuration_key = "engine_url", scheme = "https"',
        {"configuration_key": "engine_url", "scheme": "https"},
    ),
]


def test_every_requirement_kind_accepts_exactly_its_keys():
    text = BASE
    for index, (kind, layer, requires, _) in enumerate(REQUIREMENT_KINDS):
        text += (
            f'\n[requirements.kind-{index}]\nrevision = "1"\nlayer = "{layer}"\n'
            f'kind = "{kind}"\nrequires = {{ {requires} }}\nsetup = {{ summary = "s" }}\n'
        )
    manifest = read(text)
    for index, (kind, layer, _, expected) in enumerate(REQUIREMENT_KINDS):
        record = manifest.records[CatalogId.parse(ref("requirement", f"kind-{index}"))]
        assert isinstance(record, RequirementRecord)
        assert (record.layer, record.kind) == (layer, kind)
        assert dict(record.requires) == expected
        assert record.setup == {"summary": "s"}
    schemes = [
        manifest.records[CatalogId.parse(ref("requirement", f"kind-{index}"))].requires["scheme"]
        for index in (6, 7)
    ]
    assert schemes == ["http", "https"]
    assert not any(
        isinstance(record, RequirementRecord) and record.layer == "data" and record.kind != "bundle"
        for record in manifest.records.values()
    )


@pytest.mark.parametrize(
    "requires",
    [
        'executable = "demo", command = "demo --convert in.xml out.xml"',
        'executable = "demo", argv = ["demo", "--convert"]',
        'executable = "demo", args = "--convert"',
        'executable = "demo", shell = "sh -c demo"',
        'executable = "demo", install = "brew install demo"',
        'executable = "demo", script = "run.sh"',
        'executable = "demo", url = "https://example.invalid/demo"',
        'executable = "demo", endpoint = "https://example.invalid/demo"',
    ],
)
def test_requirement_rejects_runnable_and_endpoint_fields(requires):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(with_requirement(requirement("non-python", "executable", requires)))
    assert "unknown requires field" in str(caught.value)
    assert "expected keys: executable, version" in str(caught.value)


def test_resource_requirements_leave_the_version_1_grammar():
    obsolete = with_requirement(
        '[requirements.bar-data]\nrevision = "1"\nlayer = "data"\nkind = "resource"\n'
        'requires = { resource = "resource/bar-xsd@1" }\nsetup = { summary = "Fetch it." }\n'
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        read(obsolete)
    error = caught.value
    assert error.pointer == "/requirements/bar-data/kind"
    assert error.path == ("kind",)
    assert "kind must be one of bundle for the data layer" in str(error)
    assert "formula's or transform's resources" in str(error)
    with pytest.raises(CatalogDefinitionError, match="kind must be one of bundle") as built:
        RequirementRecord(
            "demo",
            "obsolete",
            "1",
            layer="data",
            kind="resource",
            requires={"resource": "resource/bar-xsd@1"},
            setup={"summary": "Fetch it."},
        )
    assert built.value.path == ("kind",) and built.value.pointer is None


@pytest.mark.parametrize(
    "make",
    [
        lambda: FormulaRecord(
            "demo",
            "dup",
            "1",
            input="format/a@1",
            output="format/b@1",
            resources=Repeated("stylesheet", "resource/a@1", "resource/b@1"),
        ),
        lambda: RequirementRecord(
            "demo",
            "dup",
            "1",
            layer="data",
            kind="bundle",
            requires=Repeated("formula", "formula/a@1", "formula/b@1"),
            setup={"summary": "s"},
        ),
        lambda: RequirementRecord(
            "demo",
            "dup",
            "1",
            layer="data",
            kind="bundle",
            requires={"formula": "formula/a@1"},
            setup=Repeated("summary", "s", "t"),
        ),
        lambda: RequirementRecord(
            "demo",
            "dup",
            "1",
            layer="data",
            kind="bundle",
            requires={"formula": "formula/a@1"},
            setup={"summary": "s", "channels": Repeated("apt", "a", "b")},
        ),
        lambda: TransformRecord(
            "demo",
            "dup",
            "1",
            input="format/a@1",
            output="format/b@1",
            provider="provider/p@1",
            capability="convert",
            resources=Repeated("stylesheet", "resource/a@1", "resource/b@1"),
        ),
    ],
    ids=["resources", "requires", "setup", "channels", "transform-resources"],
)
def test_named_mappings_reject_a_repeated_name(make):
    with pytest.raises(CatalogDefinitionError, match="duplicate") as caught:
        make()
    assert caught.value.pointer is None
    assert "name" in str(caught.value)


@pytest.mark.parametrize(
    "make",
    [
        lambda: FormulaRecord(
            "demo", "x", "1", input="format/a@1", output="format/b@1", guarantees=[object()]
        ),
        lambda: FormulaRecord(
            "demo", "x", "1", input="format/a@1", output="format/b@1", resources={"a": object()}
        ),
        lambda: RequirementRecord(
            "demo",
            "x",
            "1",
            layer="data",
            kind="bundle",
            requires={"formula": "formula/a@1"},
            setup={"summary": ["x", object()]},
        ),
    ],
    ids=["guarantees", "resources", "setup"],
)
def test_records_reject_non_native_values_with_type_errors(make):
    with pytest.raises(TypeError, match="native TOML values"):
        make()


# -- resolve_formula and formula closure ----------------------------------------------


def test_formula_resolves_goal_profile_resources_and_requirements():
    catalog = fixture_catalog()
    resolved = resolve_formula(catalog, CatalogRef.parse(FORMULA))
    assert isinstance(resolved, ResolvedFormula)
    assert resolved.formula is catalog.get(FORMULA)
    assert resolved.profile is catalog.get(PROFILE)
    assert list(resolved.resources) == ["stylesheet"]
    assert resolved.resources["stylesheet"] is catalog.get(STYLESHEET)
    assert resolved.requirements == {}
    formula = resolved.formula
    assert (formula.input, formula.output, formula.profile) == (
        relative("format/bar-xml@1"),
        relative("format/foo@1"),
        relative("profile/bar-profile@1"),
    )
    assert dict(formula.resources) == {"stylesheet": relative("resource/stylesheet@1")}
    assert formula.requirements == ()
    assert formula.required_bindings == ("bar",)
    assert formula.guarantees == ("keeps-bar-ids", "keeps-values")
    assert formula.input.kind is formula.output.kind is CatalogKind.FORMAT
    assert formula.profile.kind is CatalogKind.PROFILE
    assert {item.kind for item in formula.resources.values()} == {CatalogKind.RESOURCE}
    assert not hasattr(resolved, "implementations")
    transforms = [
        str(item.id) for item in catalog.records.values() if isinstance(item, TransformRecord)
    ]
    assert transforms == sorted([DIRECT, ref("transform", "a-bar-to-html"), T_A2, T_B])


def test_resolve_formula_accepts_selection_forms_and_rejects_misuse():
    catalog = fixture_catalog()
    expected = resolve_formula(catalog, FORMULA)
    selections = (
        FORMULA,
        CatalogRef.parse(FORMULA),
        CatalogId.parse(FORMULA),
        catalog.get(FORMULA),
    )
    for selection in selections:
        assert resolve_formula(catalog, selection) == expected
    with pytest.raises(TypeError, match="catalog"):
        resolve_formula(object(), FORMULA)
    with pytest.raises(TypeError, match="ref"):
        resolve_formula(catalog, 1)
    with pytest.raises(CatalogIdentityError, match="default_namespace"):
        resolve_formula(catalog, "formula/bar-to-foo@1")
    with pytest.raises(CatalogIdentityError, match="must be absolute"):
        resolve_formula(
            catalog, CatalogRef("demo", CatalogKind.FORMULA, "bar-to-foo", None, relative=True)
        )
    with pytest.raises(KeyError, match="bar-to-foo@2"):
        resolve_formula(catalog, FORMULA[:-1] + "2")
    with pytest.raises(KeyError, match=FORMULA):
        resolve_formula(catalog, replace(catalog.get(FORMULA)))
    with pytest.raises(CatalogDefinitionError, match="requires a formula record") as caught:
        resolve_formula(catalog, DIRECT)
    assert (caught.value.pointer, caught.value.path) == (None, ())
    with pytest.raises(FrozenInstanceError):
        expected.formula = None
    assert not hasattr(expected, "__dict__")
    for mapping in (expected.resources, expected.requirements):
        assert not isinstance(mapping, dict)
        with pytest.raises(TypeError):
            mapping["added"] = None
    with pytest.raises(TypeError, match="ResolvedFormula"):
        ResolvedFormula()


def test_resolve_formula_follows_a_configured_alias():
    latest = "catalog:demo/formula/latest"
    catalog = fixture_catalog(settings=CatalogSettings(aliases={latest: FORMULA}))
    assert resolve_formula(catalog, latest) == resolve_formula(catalog, FORMULA)
    missing = fixture_catalog(settings=CatalogSettings(aliases={latest: FORMULA[:-1] + "9"}))
    with pytest.raises(CatalogDefinitionError, match="names no record"):
        resolve_formula(missing, latest)


def test_resolve_formula_does_not_probe_or_import_installed_providers(monkeypatch):
    catalog = fixture_catalog()
    fired: list[str] = []

    def deny(label):
        def guarded(*args, **kwargs):
            fired.append(label)
            raise AssertionError(f"resolve_formula performed {label}")

        return guarded

    monkeypatch.setattr(importlib.metadata, "entry_points", deny("entry-point enumeration"))
    monkeypatch.setattr(importlib, "import_module", deny("a module import"))
    real_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.startswith("pyxsd.providers"):
            fired.append(f"import {name}")
            raise AssertionError(f"resolve_formula imported {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    before = frozenset(name for name in sys.modules if name.startswith("pyxsd.providers"))
    resolved = resolve_formula(catalog, FORMULA)
    assert resolved.requirements == {}
    assert fired == []
    assert frozenset(name for name in sys.modules if name.startswith("pyxsd.providers")) == before
    assert PROVIDER not in {str(record.id) for record in resolved.requirements.values()}


def test_formula_closure_reaches_profile_transform_records():
    catalog = fixture_catalog(
        extra=(
            (
                "profile-transform.toml",
                """
[formulas.with-profile-transform]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/bar-profile-transform@1"

[profiles.bar-profile-transform]
revision = "1"
source_format = "format/bar-xml@1"
actions = [
  { id = "run", kind = "transform", transform = "transform/b-bar-to-foo@1" },
]
""",
            ),
        )
    )
    resolved = resolve_formula(catalog, ref("formula", "with-profile-transform"))
    assert resolved.profile is not None
    closure = _closure(catalog, resolved)
    record_ids = {str(record.id) for record in closure.records}
    assert closure.selections == (resolved.formula,)
    assert {
        str(record.id) for record in closure.records if record.id.kind is CatalogKind.FORMAT
    } == {
        BAR,
        FOO,
    }
    assert B_CONFIG in {str(record.id) for record in closure.resources}
    assert T_B in record_ids
    assert str(catalog.get(B_ENGINE).id) in record_ids
    assert not hasattr(closure, "steps")
    public = formula_closure(resolved, catalog=catalog)
    assert public.records == closure.records
    assert public.resources == closure.resources


def test_closure_defaults_unmapped_transforms_and_rejects_unknown_selected_transport():
    catalog = fixture_catalog()
    resolved = resolve_formula(catalog, FORMULA)
    record = catalog.get(DIRECT)
    assert isinstance(record, TransformRecord)
    default = _closure(catalog, resolved, transforms=(record,))
    unmapped = _closure(catalog, resolved, transforms=(record,), transports={})
    assert unmapped.records == default.records
    assert unmapped.resources == default.resources
    with pytest.raises(CatalogDefinitionError, match="has no 'http' transport mode"):
        _closure(catalog, resolved, transforms=(record,), transports={record.id: "http"})


def test_formula_closure_catalog_argument_validation():
    resolved = resolve_formula(fixture_catalog(), FORMULA)
    assert len(formula_closure(resolved).resources) == 2
    detached = object.__new__(ResolvedFormula)
    object.__setattr__(detached, "formula", resolved.formula)
    object.__setattr__(detached, "profile", resolved.profile)
    object.__setattr__(detached, "resources", resolved.resources)
    object.__setattr__(detached, "requirements", resolved.requirements)
    object.__setattr__(detached, "_catalog", None)
    with pytest.raises(TypeError, match="requires a catalog"):
        formula_closure(detached)
    with pytest.raises(TypeError, match="ResolvedFormula"):
        formula_closure(object())
    with pytest.raises(TypeError, match="catalog must be a Catalog"):
        formula_closure(resolved, catalog=object())


def test_bundle_requirement_targets_resolve_and_join_the_closure():
    bundled = (
        BASE.replace("requirements = []", 'requirements = ["requirement/bundle@1"]')
        + """
[formulas.composed]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = { template = "resource/stylesheet@1" }

[requirements.bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/composed@1" }
setup = { summary = "Compose the foo data." }
"""
    )
    catalog = build((source("base.toml"), bundled))
    resolved = resolve_formula(catalog, FORMULA)
    assert list(resolved.requirements) == [ref("requirement", "bundle")]
    assert [str(record.id) for record in formula_closure(resolved).resources] == sorted(
        [BAR_XSD, STYLESHEET]
    )
    with pytest.raises(CatalogDefinitionError, match="is not defined"):
        build(
            (
                source("base.toml"),
                bundled.replace('formula = "formula/composed@1"', 'formula = "formula/missing@1"'),
            )
        )


def test_formula_preflight_reports_setup_and_the_resource_closure(tmp_path):
    catalog = fixture_catalog()
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    preflight = FormulaPreflight(catalog, store, platform="linux", environment={}, search_paths=())
    described = preflight.describe(FORMULA)
    assert described.formula == FORMULA
    assert described.profile == PROFILE
    assert described.candidates[0].requirement_id == A_RUNNER
    assert described.candidates[0].transform_id is not None
    assert all(candidate.state == "declared" for candidate in described.candidates)
    assert [item.resource_id for item in described.resources] == [
        A_TEMPLATE,
        B_CONFIG,
        BAR_XSD,
        STYLESHEET,
    ]
    assert all(item.state == "declared" for item in described.resources)
    assert [(mode.transform_id, mode.transport) for mode in described.modes] == [
        (ref("transform", "a-bar-to-html"), "in-process"),
        (ref("transform", "a-html-to-foo"), "runner"),
        (ref("transform", "b-bar-to-foo"), "cli"),
        (DIRECT, "cli"),
        (DIRECT, "in-process"),
    ]
    assert [provider.state for provider in described.providers] == ["declared"]
    assert len(described.routes) == 3
    checked = preflight.check(FORMULA)
    assert checked.candidates[0].requirement_id == A_RUNNER
    assert checked.candidates[0].state in {"available", "missing", "incompatible", "unverified"}
    assert [provider.provider_id for provider in checked.providers] == [PROVIDER]
    assert len(checked.routes) == 3
    assert [item.resource_id for item in checked.resources] == [
        item.resource_id for item in described.resources
    ]


@pytest.mark.parametrize(
    ("fragment", "expected_path", "expected_label"),
    [
        pytest.param(
            """
[transforms.missing-resource]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
resources = { stylesheet = "resource/missing@1" }
""",
            ("resources", "stylesheet"),
            "resources[stylesheet]",
            id="transform-resources",
        ),
        pytest.param(
            """
[transforms.missing-mode-requirement]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [
  { transport = "cli", requirements = ["requirement/missing@1"] },
]
""",
            ("modes", 0, "requirements", 0),
            "modes[0].requirements[0]",
            id="transform-mode-requirements",
        ),
        pytest.param(
            """
[formulas.missing-resource]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = { stylesheet = "resource/missing@1" }
""",
            ("resources", "stylesheet"),
            "resources[stylesheet]",
            id="formula-resources",
        ),
        pytest.param(
            """
[formulas.missing-requirement]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
requirements = ["requirement/missing@1"]
""",
            ("requirements", 0),
            "requirements[0]",
            id="formula-requirements",
        ),
    ],
)
def test_undefined_transform_and_formula_references_fail_catalog_build(
    fragment, expected_path, expected_label
):
    with pytest.raises(CatalogDefinitionError) as caught:
        build((source("base.toml"), BASE), ("broken.toml", fragment))
    error = caught.value
    assert error.pointer is None
    assert error.path == expected_path
    assert expected_label in str(error)
    assert "is not defined" in str(error)


@pytest.mark.parametrize(
    ("fragment", "alias_line", "expected_path", "expected_label", "record_id", "field"),
    [
        pytest.param(
            """
[transforms.alias-resource]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
resources = { stylesheet = "resource/alias-style" }
""",
            '"resource/alias-style" = "resource/stylesheet@1"',
            ("resources", "stylesheet"),
            "resources[stylesheet]",
            ref("transform", "alias-resource"),
            "resources",
            id="transform-resource-alias",
        ),
        pytest.param(
            """
[transforms.alias-mode]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [
  { transport = "cli", requirements = ["requirement/alias-cli"] },
]
""",
            '"requirement/alias-cli" = "requirement/direct-cli@1"',
            ("modes", 0, "requirements", 0),
            "modes[0].requirements[0]",
            ref("transform", "alias-mode"),
            "modes",
            id="transform-mode-requirement-alias",
        ),
    ],
)
def test_transform_references_follow_manifest_aliases_and_fail_without_them(
    fragment, alias_line, expected_path, expected_label, record_id, field
):
    with pytest.raises(CatalogDefinitionError) as caught:
        build((source("base.toml"), BASE), ("alias.toml", fragment))
    error = caught.value
    assert error.pointer is None
    assert error.path == expected_path
    assert expected_label in str(error)
    aliases = f"\n[aliases]\n{alias_line}\n"
    catalog = build((source("base.toml"), BASE), ("alias.toml", fragment + aliases))
    record = catalog.get(record_id)
    assert isinstance(record, TransformRecord)
    if field == "resources":
        assert record.resources["stylesheet"].revision is None
        assert str(record.resources["stylesheet"]) == "resource/alias-style"
    else:
        (mode,) = record.modes
        assert mode.requirements[0].revision is None
        assert str(mode.requirements[0]) == "requirement/alias-cli"


def test_duplicate_formula_and_transform_ids_across_manifests_conflict():
    for order in ((0, 1), (1, 0)):
        manifests = [(source("first.toml"), BASE), (source("second.toml"), BASE)]
        with pytest.raises(CatalogConflict, match="competing definitions") as caught:
            build(*(manifests[i] for i in order))
        assert "has competing definitions in" in str(caught.value)


def test_a_package_source_may_supply_a_formula_and_transform(tmp_path, monkeypatch):
    members = (*SOURCES, "bar.xsd", "bar-to-foo.xsl", "a-template.xsl", "b-config.json")
    files = {name: (FIXTURES / name).read_bytes() for name in members}
    anchor = install_package(tmp_path, "demo_formula_catalog", files, monkeypatch)
    package = PackageCatalogSource(anchor)
    manifest = Catalog.load([package])
    resolved = resolve_formula(manifest, FORMULA)
    assert resolved.formula is manifest.get(FORMULA)
    assert {str(record.id) for record in manifest.records.values()} >= {
        DIRECT,
        T_A2,
        T_B,
        FORMULA,
        PROFILE,
    }


def test_formula_without_profile_or_requirements_resolves_and_closes(tmp_path):
    fragment = """
[formulas.without-constraints]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""
    with_extra = """
[formulas.with-extra-requirement]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
requirements = ["requirement/direct-python@1"]
"""
    catalog = fixture_catalog(extra=(("without-profile.toml", fragment + with_extra),))
    bare = resolve_formula(catalog, ref("formula", "without-constraints"))
    assert bare.profile is None and bare.requirements == {}
    closure = formula_closure(bare)
    assert closure.resources == ()
    assert {str(record.id) for record in closure.records} == {BAR, FOO}
    extra = resolve_formula(catalog, ref("formula", "with-extra-requirement"))
    assert extra.profile is None and list(extra.requirements) == [DIRECT_PYTHON]
    assert _formula_extensions(catalog, extra, None) == ()
    assert build_bundle(
        bare,
        VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
        tmp_path / "bare.tar.zst",
        catalog=catalog,
    ).formula == str(bare.formula.id)


def test_formula_extension_requirements_and_execution_chain_scope(tmp_path):
    from pyxsd import Extensions, operation, validation_rule
    from pyxsd.schemaless.toml_values import encode_toml

    def build_extension():
        extension = Extensions(collection="demo:svg", revision="1")

        @extension.for_type("Rect")
        class DirectMixin:
            @operation
            def area(self) -> int:
                """Return area."""
                return 12

        @validation_rule("shape", requires="lexical")
        def shape(document):
            return ()

        extension.for_document(shape)
        return extension

    base = """
[resources.r]
revision = "1"
path = "schema.xsd"
sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
media_type = "text/xml"

[schemas.s]
revision = "1"
language = "xsd"
resource = "resource/r@1"

[formats.data]
revision = "1"
representation = "xdm-map"

[profiles.p]
revision = "1"
source_format = "format/data@1"
actions = [{ id = "check", kind = "validate", schema = "schema/s@1" }]

[formulas.f]
revision = "1"
input = "format/data@1"
output = "format/data@1"
profile = "profile/p@1"
requirements = ["requirement/req1@1"]

[requirements.req1]
revision = "1"
layer = "python"
kind = "extra"
requires = { distribution = "demo-tools", extra = "x" }
setup = { summary = "Install extra" }
"""
    inventory = tomllib.loads(build_extension().describe().to_manifest())
    entry = {
        "name": "svg",
        "revision": "1",
        "target": "schema/s@1",
        "binding": "xsd",
        "supplier": "demo-dist",
        "implementation_revision": "1",
        "requirements": ["requirement/req1@1"],
        "inventory": inventory,
    }
    payload = {
        "collections": [entry],
        "selections": [
            {
                "owner": "profile/p@1",
                "action": "check",
                "policy": {"collections": ["demo:svg@1"]},
            }
        ],
    }
    text = (
        encode_toml(
            {
                "catalog_version": 1,
                "manifest_id": "demo/extension",
                "namespace": "demo",
                "manifest_revision": "1",
                "extensions": {"pyxsd.bindings.v1": payload},
            }
        )
        + "\n"
        + base
    )

    class Source:
        overrides: tuple[str, ...] = ()

        def manifests(self):
            return [ManifestOffer(text.encode("utf-8"), "extension.toml")]

    claims = Catalog.load([Source()])
    grant = ExtensionGrant(claims, "demo:svg@1", factory=build_extension)
    catalog = Catalog.load([Source()], extension_grants=(grant,))
    resolved = resolve_formula(catalog, ref("formula", "f"))
    rows = _formula_extensions(catalog, resolved, None)
    assert len(rows) == 1
    dependencies = _extension_dependencies(catalog, rows)
    assert ref("requirement", "req1") in {str(record.id) for record in dependencies}
    preflight = FormulaPreflight(
        catalog,
        VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
        environment={},
        search_paths=(),
    )
    report = preflight.describe(ref("formula", "f"))
    assert [candidate.requirement_id for candidate in report.candidates] == [
        ref("requirement", "req1")
    ]
    assert [
        candidate.requirement_id for candidate in preflight.check(ref("formula", "f")).candidates
    ] == [ref("requirement", "req1")]
    lock = CatalogLock.create(catalog, ref("profile", "p"))
    assert json.loads(lock.to_json())["extensions"]
    assert lock.update(catalog).changes == ()


def test_formula_lock_records_and_verifies_without_an_implementation_chain():
    catalog = fixture_catalog()
    lock = CatalogLock.create(catalog, FORMULA, transforms=(DIRECT,))
    document = json.loads(lock.to_json())
    assert document["lock_version"] == 1
    assert document["records"]["formula"] == FORMULA
    assert document["records"]["transforms"] == [DIRECT]
    assert "implementation" not in document["records"] and "steps" not in document
    assert document["records"]["resource_refs"] == {"stylesheet": STYLESHEET}
    assert all("manifest_id" in item for item in document["manifests"].values())
    assert CatalogLock.from_json(lock.to_json()) == lock
    assert lock.verify(catalog) == ()
    assert CatalogLock.create(catalog, catalog.get(FORMULA), transforms=(DIRECT,)) == lock
    minimal = build(
        (
            "bare.toml",
            """
[formats.a]
revision = "1"
representation = "xdm-document"

[formats.b]
revision = "1"
representation = "xdm-document"

[providers.a]
revision = "1"
kind = "python"
distribution = "demo"
entry_point = "demo:a"
capabilities = ["convert"]

[transforms.a-b]
revision = "1"
input = "format/a@1"
output = "format/b@1"
provider = "provider/a@1"
capability = "convert"

[formulas.bare]
revision = "1"
input = "format/a@1"
output = "format/b@1"
""",
        )
    )
    bare = CatalogLock.create(
        minimal, ref("formula", "bare"), transforms=(ref("transform", "a-b"),)
    )
    assert bare.update(minimal).changes == ()
    tampered = json.loads(lock.to_json())
    tampered["records"]["dependencies"].insert(0, FORMULA)
    with pytest.raises(CatalogLockError, match="must not repeat") as caught:
        CatalogLock.from_json(json.dumps(tampered))
    assert caught.value.pointer == "/records/dependencies/0"
    profile_lock = CatalogLock.create(catalog, PROFILE)
    assert profile_lock.verify(catalog) == ()
    assert profile_lock.resolve(catalog).profile is catalog.get(PROFILE)
