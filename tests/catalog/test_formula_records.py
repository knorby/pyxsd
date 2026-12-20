"""Versioned formula, implementation, and requirement records and lock selection."""

from __future__ import annotations

import builtins
import importlib.metadata
import json
import re
import sys
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from itertools import permutations
from pathlib import Path
from types import ModuleType

import pytest
from tests.catalog.test_lock import ALIAS as V1_ALIAS
from tests.catalog.test_lock import PROFILE as V1_PROFILE
from tests.catalog.test_lock import _catalog as v1_catalog
from tests.catalog.test_lock import _fetch as v1_fetch
from tests.catalog.test_lock import _fixture_text as v1_fixture_text
from tests.catalog.test_lock import _overlay as v1_overlay
from tests.catalog.test_lock import _store as v1_store
from tests.catalog.test_lock import _view_with as v1_view_with
from tests.test_remote_policy import FINAL, ROOT, FakeTransport, Resolver, response
from tests.test_remote_policy import _no_real_network as _no_real_network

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
    CatalogResourcePolicy,
    CatalogSettings,
    FetchMode,
    FileCatalogSource,
    FormulaRecord,
    ImplementationMode,
    ImplementationRecord,
    LockChange,
    LockedResolution,
    LockUpdate,
    ManifestOffer,
    ManifestReader,
    PackageCatalogSource,
    RequirementRecord,
    ResolvedFormula,
    ResourceCache,
    ResourceUnavailable,
    VerifiedResourceStore,
    resolve_formula,
)
from pyxsd.catalog.formulas import _closure, formula_closure
from pyxsd.remote import RemoteResourcePolicy

FIXTURES = Path(__file__).parent / "fixtures" / "formulas"
BASE = (FIXTURES / "base.toml").read_text(encoding="utf-8")
CONTRIBUTOR_A = (FIXTURES / "contributor-a.toml").read_text(encoding="utf-8")
CONTRIBUTOR_B = (FIXTURES / "contributor-b.toml").read_text(encoding="utf-8")
FORMULA_START = BASE.index("[requirements.bar-data]")
IMPLEMENTATION_START = BASE.index("[implementations.bar-to-foo-direct]")
HEAD = BASE[:FORMULA_START]
FORMULA_TABLE = BASE[FORMULA_START:IMPLEMENTATION_START]
IMPLEMENTATION_TABLE = BASE[IMPLEMENTATION_START:]
SOURCES = ("base.toml", "contributor-a.toml", "contributor-b.toml")
# Manifest bodies in this module are wrapped on load; whole manifests are not.
ENVELOPE = 'catalog_version = 2\nnamespace = "demo"\nmanifest_revision = "1"\n\n'
TEXTS = (BASE, CONTRIBUTOR_A, CONTRIBUTOR_B)
V1_ROOT_KEYS = {
    "catalog_version",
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
}
V2_ROOT_KEYS = V1_ROOT_KEYS | {"formulas", "implementations", "requirements"}


def ref(kind, name, revision="1"):
    return f"catalog:demo/{kind}/{name}@{revision}"


def relative(text):
    return CatalogRef.parse(text, default_namespace="demo")


def pointer(parent, key):
    return f"{parent}/{str(key).replace('~', '~0').replace('/', '~1')}"


FORMULA = ref("formula", "bar-to-foo")
DIRECT = ref("implementation", "bar-to-foo-direct")
EXTERNAL = ref("implementation", "bar-to-foo-external")
STYLED = ref("implementation", "bar-to-foo-styled")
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
BAR_DATA = ref("requirement", "bar-data")
DIRECT_PYTHON = ref("requirement", "direct-python")
DIRECT_CLI = ref("requirement", "direct-cli")
A_DATA = ref("requirement", "a-data")
A_RUNNER = ref("requirement", "a-runner")
B_DATA = ref("requirement", "b-data")
B_ENGINE = ref("requirement", "b-engine")
T_DIRECT = ref("transform", "bar-to-foo-direct")
T_A1 = ref("transform", "a-bar-to-html")
T_A2 = ref("transform", "a-html-to-foo")
T_B = ref("transform", "b-bar-to-foo")
ALL_REQUIREMENTS = [
    A_DATA,
    A_RUNNER,
    B_DATA,
    B_ENGINE,
    BAR_DATA,
    DIRECT_CLI,
    DIRECT_PYTHON,
]
FULL_RECORDS = sorted(
    [
        BAR,
        FOO,
        FOO_HTML,
        PROFILE,
        PROVIDER,
        BAR_SCHEMA,
        *ALL_REQUIREMENTS,
        DIRECT,
        EXTERNAL,
        STYLED,
        T_DIRECT,
        T_A1,
        T_A2,
        T_B,
    ]
)
FULL_RESOURCES = [A_TEMPLATE, B_CONFIG, BAR_XSD, STYLESHEET]
DIRECT_RECORDS = sorted(
    [BAR, FOO, PROFILE, PROVIDER, BAR_SCHEMA, BAR_DATA, DIRECT_CLI, DIRECT_PYTHON, T_DIRECT]
)
DIRECT_RESOURCES = [BAR_XSD, STYLESHEET]

# A second formula whose single implementation renders an XHTML package. A
# parent implementation reuses it by reference instead of restating its policy.
FOO_HTML_FORMAT = (
    '[formats.foo-html]\nrevision = "1"\nrepresentation = "xdm-document"\n'
    'media_type = "text/html"\n'
)
RENDERER_MANIFEST = """
[requirements.renderer-python]
revision = "1"
layer = "python"
kind = "extra"
requires = { distribution = "demo-tools", extra = "render" }
setup = { summary = "Add the demo-tools render extra." }

[transforms.render-html]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "render"

[formulas.foo-html-to-foo]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"
guarantees = ["keeps-layout"]

[implementations.foo-html-renderer]
revision = "1"
formula = "formula/foo-html-to-foo@1"
steps = ["transform/render-html@1"]
guarantees = ["keeps-layout"]
modes = [
  { transport = "in-process", requirements = ["requirement/renderer-python@1"] },
]
"""
RENDERER_FORMULA = ref("formula", "foo-html-to-foo")
RENDERER = ref("implementation", "foo-html-renderer")
RENDERER_REQUIREMENT = ref("requirement", "renderer-python")
T_RENDER = ref("transform", "render-html")
COMPOSED = ref("implementation", "bar-to-foo-composed")
T_SPLIT = ref("transform", "split-foo")
COMPOSED_STEPS = 'steps = ["transform/split-foo@1", "implementation/foo-html-renderer@1"]'
PARENT = (
    FOO_HTML_FORMAT
    + f"""
[transforms.split-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "render"
required_bindings = ["bar"]

[implementations.bar-to-foo-composed]
revision = "1"
formula = "formula/bar-to-foo@1"
{COMPOSED_STEPS}
guarantees = ["keeps-bar-ids", "keeps-values"]
"""
)
PARENT_IMPLEMENTATION = PARENT[PARENT.index("[implementations.") :]
PARENT_OWN = """
[requirements.parent-own]
revision = "1"
layer = "python"
kind = "extra"
requires = { distribution = "demo-tools", extra = "composed" }
setup = { summary = "s" }
"""
# top: bar-xml -> mid -> (loop-a); loop-a: mid -> foo-html -> (loop-b);
# loop-b nests loop-a again. Every chain except the cycle is port-valid, so the
# cycle is the only defect.
LOOPING = """
[formats.mid]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.mid+xml"

[transforms.to-mid]
revision = "1"
input = "format/bar-xml@1"
output = "format/mid@1"
provider = "provider/demo@1"
capability = "convert"

[transforms.mid-to-html]
revision = "1"
input = "format/mid@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.mid-to-foo]
revision = "1"
input = "format/mid@1"
output = "format/foo@1"

[formulas.html-to-foo]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"

[implementations.loop-a]
revision = "1"
formula = "formula/mid-to-foo@1"
steps = ["transform/mid-to-html@1", "implementation/loop-b@1"]

[implementations.loop-b]
revision = "1"
formula = "formula/html-to-foo@1"
steps = ["implementation/loop-a@1"]

[implementations.bar-to-foo-looping]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["transform/to-mid@1", "implementation/loop-a@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]
"""
LOOP_A = ref("implementation", "loop-a")
LOOP_B = ref("implementation", "loop-b")
LOOPING_IMPL = ref("implementation", "bar-to-foo-looping")
UNRELATED = """
[formats.other]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.other+xml"

[requirements.other-python]
revision = "1"
layer = "python"
kind = "distribution"
requires = { distribution = "demo-other" }
setup = { summary = "Install demo-other." }

[transforms.other]
revision = "1"
input = "format/other@1"
output = "format/other@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.other-formula]
revision = "1"
input = "format/other@1"
output = "format/other@1"

[implementations.other-implementation]
revision = "1"
formula = "formula/other-formula@1"
steps = ["transform/other@1"]
modes = [{ transport = "cli", requirements = ["requirement/other-python@1"] }]
"""
EXTRA_FORMATS = (
    '[formats.mid]\nrevision = "1"\nrepresentation = "xdm-document"\n'
    'media_type = "application/vnd.demo.mid+xml"\n'
    '[formats.other-mid]\nrevision = "1"\nrepresentation = "xdm-document"\n'
    'media_type = "application/vnd.demo.mid+xml"\n'
    '[formats.other-xml]\nrevision = "1"\nrepresentation = "xdm-document"\n'
    'media_type = "application/xml"\n'
    # The same media type as foo, but not the formula's declared output.
    '[formats.foo-alt]\nrevision = "1"\nrepresentation = "xdm-document"\n'
    'media_type = "application/vnd.demo.foo+xml"\n'
)
REMOTE_CSS = b"body { color: black }\n"
REMOTE_ID = ref("resource", "remote-style")
REMOTE_FORMULA = ref("formula", "bar-to-foo-remote")
REMOTE = f"""
[resources.remote-style]
revision = "1"
url = "{ROOT}"
sha256 = "{sha256(REMOTE_CSS).hexdigest()}"
media_type = "text/css"

[formulas.bar-to-foo-remote]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
required_bindings = ["bar"]

[formulas.bar-to-foo-remote.resources]
style = "resource/remote-style@1"

[implementations.bar-to-foo-remote]
revision = "1"
formula = "formula/bar-to-foo-remote@1"
steps = ["transform/bar-to-foo-direct@1"]
"""

# A formula whose stylesheets are declared only by transform settings: no
# formula resource or data requirement names them. The direct implementation
# styles its own step and nests an implementation whose step names a CSS
# resource; the other implementation names a different stylesheet.
DIRECT_STYLE = b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform"/>\n'
NESTED_STYLE = b"body { color: black }\n"
ALTERNATIVE_STYLE = b"/* the other implementation only */\n"
DIRECT_STYLE_ID = ref("resource", "direct-style")
NESTED_STYLE_ID = ref("resource", "nested-style")
ALTERNATIVE_STYLE_ID = ref("resource", "alternative-style")
SKINNED = ref("formula", "skinned")
SKINNED_FORMULA = ref("formula", "skinned-html-to-foo")
SKINNED_DIRECT = ref("implementation", "skinned-direct")
SKINNED_NESTED = ref("implementation", "skinned-nested")
SKINNED_ALTERNATIVE = ref("implementation", "skinned-alternative")
T_SKINNED_NESTED = ref("transform", "skinned-html-to-foo")
T_SKINNED_ALTERNATIVE = ref("transform", "skinned-alternative")
SKINS = f"""
[resources.direct-style]
revision = "1"
url = "https://example.invalid/direct-style.xsl"
sha256 = "{sha256(DIRECT_STYLE).hexdigest()}"
media_type = "application/xslt+xml"

[resources.nested-style]
revision = "1"
url = "https://example.invalid/nested-style.css"
sha256 = "{sha256(NESTED_STYLE).hexdigest()}"
media_type = "text/css"

[resources.alternative-style]
revision = "1"
url = "https://example.invalid/alternative-style.xsl"
sha256 = "{sha256(ALTERNATIVE_STYLE).hexdigest()}"
media_type = "application/xslt+xml"

[formats.skinned-html]
revision = "1"
representation = "xdm-document"
media_type = "text/html"

[transforms.skinned-direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/skinned-html@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ stylesheet = "catalog:demo/resource/direct-style@1" }}

[transforms.skinned-html-to-foo]
revision = "1"
input = "format/skinned-html@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "render"
settings = {{ styles = "resource/nested-style@1", title = "Skinned" }}

[transforms.skinned-alternative]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ stylesheet = "resource/alternative-style@1" }}

[formulas.skinned-html-to-foo]
revision = "1"
input = "format/skinned-html@1"
output = "format/foo@1"

[formulas.skinned]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"

[implementations.skinned-nested]
revision = "1"
formula = "formula/skinned-html-to-foo@1"
steps = ["transform/skinned-html-to-foo@1"]

[implementations.skinned-direct]
revision = "1"
formula = "formula/skinned@1"
steps = ["transform/skinned-direct@1", "implementation/skinned-nested@1"]

[implementations.skinned-alternative]
revision = "1"
formula = "formula/skinned@1"
steps = ["transform/skinned-alternative@1"]
"""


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
    """Wrap a manifest body in the version-2 envelope; a whole manifest passes through."""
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


def changed_catalog(settings=None, **changes):
    """The fixture catalogs with the named manifests replaced by new text."""
    texts = {name: changes.get(name, text) for name, text in zip(SOURCES, TEXTS, strict=True)}
    return build(*((source(name), text) for name, text in texts.items()), settings=settings)


def read(text):
    return ManifestReader.read(
        text.encode("utf-8"), source_id="formulas.toml", base_directory=str(FIXTURES)
    )


def changed(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new)


def with_formula(table):
    return HEAD + table + IMPLEMENTATION_TABLE


def with_implementation(table):
    return BASE[:IMPLEMENTATION_START] + table


def with_requirement(table):
    start = BASE.index("[requirements.bar-data]")
    end = BASE.index("[requirements.direct-python]")
    return BASE[:start] + table + BASE[end:]


def requirement(layer, kind, requires, setup='setup = { summary = "s" }'):
    return (
        '[requirements.bar-data]\nrevision = "1"\n'
        f'layer = "{layer}"\nkind = "{kind}"\nrequires = {{ {requires} }}\n{setup}\n'
    )


def chain(name, ports, *, bindings=(), modes=""):
    """An implementation of bar-to-foo whose transforms follow ``ports``."""
    transforms = "".join(
        f'[transforms.{name}-{index}]\nrevision = "1"\ninput = "format/{in_port}@1"\n'
        f'output = "format/{out_port}@1"\nprovider = "provider/demo@1"\n'
        f'capability = "convert"\nrequired_bindings = [{", ".join(map(repr, bindings))}]\n'
        for index, (in_port, out_port) in enumerate(ports)
    )
    steps = ", ".join(f'"transform/{name}-{index}@1"' for index in range(len(ports)))
    return (
        f'{transforms}[implementations.{name}]\nrevision = "1"\n'
        f'formula = "formula/bar-to-foo@1"\nsteps = [{steps}]\n'
        f'guarantees = ["keeps-bar-ids", "keeps-values"]\n{modes}'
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


def store_at(path):
    return VerifiedResourceStore(ResourceCache(path))


def policy_for(catalog, store, transport=None):
    remote = RemoteResourcePolicy(transport=transport or FakeTransport({}), resolver=Resolver())
    return CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.OFFLINE)


def modified(text, path, value):
    """Return the lock document with one JSON pointer changed or removed."""
    document = json.loads(text)
    node = document
    for key in path[:-1]:
        node = node[key]
    if value is ...:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return json.dumps(document)


# -- manifest versions and record parsing ------------------------------------------


def test_v2_manifest_reads_every_new_table_with_shared_evidence():
    manifest = read(BASE)
    assert tuple(map(str, manifest.records)) == (
        BAR_XSD,
        STYLESHEET,
        BAR,
        FOO,
        ref("schema", "bar-schema"),
        PROFILE,
        PROVIDER,
        T_DIRECT,
        BAR_DATA,
        DIRECT_PYTHON,
        DIRECT_CLI,
        FORMULA,
        DIRECT,
    )
    formula = manifest.records[CatalogId.parse(FORMULA)]
    cli = manifest.records[CatalogId.parse(DIRECT_CLI)]
    assert isinstance(formula, FormulaRecord)
    assert isinstance(manifest.records[CatalogId.parse(DIRECT)], ImplementationRecord)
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


@pytest.mark.parametrize("table", ["formulas", "implementations", "requirements"])
def test_v1_manifest_rejects_v2_tables_like_any_unknown_table(table):
    envelope = 'catalog_version = 1\nnamespace = "demo"\nmanifest_revision = "1"\n'
    with pytest.raises(CatalogDefinitionError) as caught:
        read(envelope + f'[{table}.x]\nrevision = "1"\n')
    error = caught.value
    assert error.pointer == f"/{table}"
    prefix, expected = str(error).split("; expected keys: ")
    assert prefix == f"unknown key {table!r}"
    assert set(expected.split(", ")) == V1_ROOT_KEYS


def test_v2_keeps_every_v1_table_and_lists_the_v2_tables_as_root_keys():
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
    assert set(str(error).split("; expected keys: ")[1].split(", ")) == V2_ROOT_KEYS


@pytest.mark.parametrize("name", ["formula", "implementation", "requirement"])
def test_new_kinds_parse_and_print(name):
    assert CatalogKind(name).plural == f"{name}s"
    identity = CatalogId.parse(ref(name, "bar-to-foo"))
    assert identity.kind is CatalogKind(name)
    assert str(identity) == ref(name, "bar-to-foo")
    reference = CatalogRef.parse(f"{name}/bar-to-foo@2", default_namespace="demo")
    assert reference.relative
    assert str(reference.to_id()) == ref(name, "bar-to-foo", "2")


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
        FORMULA_TABLE.replace(
            'requirements = ["requirement/bar-data@1"]', 'requirements = ["format/foo@1"]'
        ),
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
        "required_bindings, guarantees, requirements",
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


# Errors inside one mode carry a path relative to that mode, as action errors
# are relative to their action; the manifest pointer still names the mode.
IMPLEMENTATION_ERRORS = [
    (
        IMPLEMENTATION_TABLE.replace(
            'formula = "formula/bar-to-foo@1"', 'formula = "format/foo@1"'
        ),
        "/formula",
        ("formula",),
        "formula must refer to a formula record",
    ),
    (
        IMPLEMENTATION_TABLE.replace(
            'steps = ["transform/bar-to-foo-direct@1"]', 'steps = ["format/foo@1"]'
        ),
        "/steps/0",
        ("steps", 0),
        "steps must refer to a transform or implementation record",
    ),
    (
        IMPLEMENTATION_TABLE.replace('steps = ["transform/bar-to-foo-direct@1"]', "steps = []"),
        "/steps",
        ("steps",),
        "steps must name at least one transform or implementation",
    ),
    (
        IMPLEMENTATION_TABLE.replace(
            '{ transport = "cli", requirements = ["requirement/direct-cli@1"] },',
            '{ transport = "cli", requirements = ["requirement/direct-cli@1"] }, '
            '{ transport = "in-process" },',
        ),
        "/modes/2",
        ("modes", 2),
        "modes contains duplicate transport 'in-process'",
    ),
    (
        IMPLEMENTATION_TABLE.replace(
            '{ transport = "in-process",', '{ transport = "carrier-pigeon",'
        ),
        "/modes/0/transport",
        ("transport",),
        "transport must be one of in-process, cli, runner, http",
    ),
    (
        IMPLEMENTATION_TABLE.replace('{ transport = "cli", ', "{ "),
        "/modes/1/transport",
        ("transport",),
        "'transport' is required",
    ),
    (
        IMPLEMENTATION_TABLE.replace('{ transport = "cli", ', "{ transport = 1, "),
        "/modes/1/transport",
        (),
        "transport must be a string",
    ),
    (
        IMPLEMENTATION_TABLE.replace(
            '{ transport = "cli", ', '{ transport = "cli", command = "demo-direct run", '
        ),
        "/modes/1/command",
        (),
        "unknown key 'command'; expected keys: transport, requirements",
    ),
    (
        IMPLEMENTATION_TABLE.replace('"requirement/direct-cli@1"', '"format/foo@1"'),
        "/modes/1/requirements/0",
        ("requirements", 0),
        "requirements must refer to a requirement record",
    ),
    (
        IMPLEMENTATION_TABLE.replace('"requirement/direct-cli@1"', '"requirement/@1"'),
        "/modes/1/requirements/0",
        ("requirements", 0),
        "invalid name",
    ),
    (
        IMPLEMENTATION_TABLE.replace(
            'requirements = ["requirement/direct-cli@1"] }', "requirements = 1 }"
        ),
        "/modes/1/requirements",
        (),
        "expected an array",
    ),
    (
        IMPLEMENTATION_TABLE.replace('"requirement/direct-cli@1"', "1"),
        "/modes/1/requirements/0",
        ("requirements", 0),
        "requirements[0] must be a string",
    ),
    (
        IMPLEMENTATION_TABLE.replace(
            '  { transport = "in-process",', '  "cli",\n  { transport = "in-process",'
        ),
        "/modes/0",
        (),
        "expected a table",
    ),
    (
        IMPLEMENTATION_TABLE[: IMPLEMENTATION_TABLE.index("modes = [")] + "modes = 1\n",
        "/modes",
        (),
        "expected an array",
    ),
    (
        IMPLEMENTATION_TABLE.replace(
            'guarantees = ["keeps-bar-ids", "keeps-values"]\n', "guarantees = 1\n"
        ),
        "/guarantees",
        ("guarantees",),
        "guarantees must be an array",
    ),
    (
        IMPLEMENTATION_TABLE.replace(
            'description = "One direct conversion through the demo provider."\n',
            'description = "One direct conversion through the demo provider."\nunexpected = "value"\n',
        ),
        "/unexpected",
        (),
        "expected keys: revision, description, formula, steps, guarantees, modes",
    ),
]


@pytest.mark.parametrize(("table", "suffix", "path", "message"), IMPLEMENTATION_ERRORS)
def test_implementation_record_errors_point_to_the_field(table, suffix, path, message):
    with pytest.raises(CatalogDefinitionError) as caught:
        read(with_implementation(table))
    error = caught.value
    assert error.pointer == "/implementations/bar-to-foo-direct" + suffix
    assert error.path == path
    assert message in str(error)


REQUIREMENT_ERRORS = [
    (
        requirement("runtime", "resource", 'resource = "resource/bar-xsd@1"'),
        ("layer",),
        "layer must be one of data, python, non-python",
    ),
    (
        requirement("data", "executable", 'executable = "x"'),
        ("kind",),
        "kind must be one of bundle, resource for the data layer",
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
        requirement("data", "resource", 'formula = "formula/bar-to-foo@1"'),
        ("requires", "formula"),
        "unknown requires field 'formula' for kind resource; expected keys: resource",
    ),
    (
        requirement("data", "resource", ""),
        ("requires", "resource"),
        "resource requirements must specify 'resource'",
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
        requirement("data", "resource", 'resource = "format/foo@1"'),
        ("requires", "resource"),
        "requires must refer to a resource record",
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
        requirement("data", "resource", 'resource = "resource/bar-xsd@1"', setup="setup = {}"),
        ("setup", "summary"),
        "setup must specify 'summary'",
    ),
    (
        requirement(
            "data", "resource", 'resource = "resource/bar-xsd@1"', setup='setup = { summary = " " }'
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
        '[requirements.bar-data]\nrevision = "1"\nlayer = "data"\nkind = "resource"\n'
        'setup = { summary = "s" }\n',
        ("requires",),
        "'requires' is required",
    ),
    (
        '[requirements.bar-data]\nrevision = "1"\nlayer = "data"\nkind = "resource"\n'
        'requires = { resource = "resource/bar-xsd@1" }\n',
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
    ("resource", "data", 'resource = "resource/bar-xsd@1"', {"resource": "resource/bar-xsd@1"}),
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
    # The service scheme defaults to http and an explicit scheme is kept.
    schemes = [
        manifest.records[CatalogId.parse(ref("requirement", f"kind-{index}"))].requires["scheme"]
        for index in (7, 8)
    ]
    assert schemes == ["http", "https"]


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
            kind="resource",
            requires=Repeated("resource", "resource/a@1", "resource/b@1"),
            setup={"summary": "s"},
        ),
        lambda: RequirementRecord(
            "demo",
            "dup",
            "1",
            layer="data",
            kind="resource",
            requires={"resource": "resource/a@1"},
            setup=Repeated("summary", "s", "t"),
        ),
        lambda: RequirementRecord(
            "demo",
            "dup",
            "1",
            layer="data",
            kind="resource",
            requires={"resource": "resource/a@1"},
            setup={"summary": "s", "channels": Repeated("apt", "a", "b")},
        ),
    ],
    ids=["resources", "requires", "setup", "channels"],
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
            kind="resource",
            requires={"resource": object()},
            setup={"summary": "s"},
        ),
        lambda: RequirementRecord(
            "demo",
            "x",
            "1",
            layer="data",
            kind="resource",
            requires={"resource": "resource/a@1"},
            setup={"summary": ["x", object()]},
        ),
    ],
    ids=["guarantees", "resources", "requires", "setup"],
)
def test_records_reject_non_native_values_with_type_errors(make):
    with pytest.raises(TypeError, match="native TOML values"):
        make()


def test_implementation_modes_are_frozen_and_reject_bad_types():
    mode = ImplementationMode("cli", ["catalog:demo/requirement/direct-cli@1"])
    assert mode.requirements == (CatalogRef.parse("catalog:demo/requirement/direct-cli@1"),)
    with pytest.raises(FrozenInstanceError):
        mode.transport = "http"
    with pytest.raises(CatalogDefinitionError, match="transport") as caught:
        ImplementationMode(1, ())
    assert caught.value.path == ("transport",)
    with pytest.raises(TypeError, match="requirements"):
        ImplementationMode("cli", [object()])
    with pytest.raises(CatalogDefinitionError, match="requirements must be an array"):
        ImplementationMode("cli", "requirement/x@1")
    with pytest.raises(CatalogDefinitionError, match="default_namespace") as caught:
        ImplementationMode("cli", ["requirement/direct-cli@1"])
    assert caught.value.path == ("requirements", 0)
    assert caught.value.pointer is None
    with pytest.raises(CatalogDefinitionError, match="requirement record") as caught:
        ImplementationMode("cli", ["catalog:demo/format/foo@1"])
    assert caught.value.path == ("requirements", 0)


# -- resolve_formula ---------------------------------------------------------------


def test_formula_resolves_two_independent_contributions():
    sources = [FileCatalogSource(FIXTURES / name) for name in SOURCES]
    results = []
    for order in permutations(sources):
        catalog = Catalog.load(list(order))
        resolved = resolve_formula(catalog, CatalogRef.parse(FORMULA))
        results.append(resolved)
        assert isinstance(resolved, ResolvedFormula)
        assert resolved.formula is catalog.get(FORMULA)
        assert resolved.profile is catalog.get(PROFILE)
        # Canonical order, not manifest order: contributor A adds "styled" and
        # contributor B adds "external".
        assert [str(item.id) for item in resolved.implementations] == [DIRECT, EXTERNAL, STYLED]
        assert all(item is catalog.get(item.id) for item in resolved.implementations)
        assert list(resolved.resources) == ["stylesheet"]
        assert resolved.resources["stylesheet"] is catalog.get(STYLESHEET)
        assert list(resolved.requirements) == ALL_REQUIREMENTS
        assert all(item is catalog.get(item.id) for item in resolved.requirements.values())
        formula = resolved.formula
        assert (formula.input, formula.output, formula.profile) == (
            relative("format/bar-xml@1"),
            relative("format/foo@1"),
            relative("profile/bar-profile@1"),
        )
        assert dict(formula.resources) == {"stylesheet": relative("resource/stylesheet@1")}
        assert formula.requirements == (relative("requirement/bar-data@1"),)
        assert formula.required_bindings == ("bar",)
        assert formula.guarantees == ("keeps-bar-ids", "keeps-values")
        direct, external, styled = resolved.implementations
        assert direct.steps == (relative("transform/bar-to-foo-direct@1"),)
        assert external.steps == (relative("transform/b-bar-to-foo@1"),)
        assert styled.steps == (
            relative("transform/a-bar-to-html@1"),
            relative("transform/a-html-to-foo@1"),
        )
        assert direct.modes == (
            ImplementationMode("in-process", [relative("requirement/direct-python@1")]),
            ImplementationMode("cli", [relative("requirement/direct-cli@1")]),
        )
        assert styled.modes == (
            ImplementationMode(
                "runner", [relative("requirement/a-runner@1"), relative("requirement/a-data@1")]
            ),
        )
        # Port types are the declared record kinds, not media types.
        assert formula.input.kind is formula.output.kind is CatalogKind.FORMAT
        assert formula.profile.kind is CatalogKind.PROFILE
        assert {item.kind for item in formula.resources.values()} == {CatalogKind.RESOURCE}
        assert all(
            item.id.kind is CatalogKind.REQUIREMENT for item in resolved.requirements.values()
        )
        for item in resolved.implementations:
            assert item.formula.kind is CatalogKind.FORMULA
            assert item.formula.to_id() == formula.id
            assert {step.kind for step in item.steps} <= {
                CatalogKind.TRANSFORM,
                CatalogKind.IMPLEMENTATION,
            }
            assert all(
                mode.transport in ("in-process", "cli", "runner", "http") for mode in item.modes
            )
    assert all(result == results[0] for result in results)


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


@pytest.mark.parametrize(
    ("name", "old", "new", "label", "path"),
    [
        (
            "base.toml",
            'formula = "formula/bar-to-foo@1"',
            'formula = "formula/missing@1"',
            "formula",
            ("formula",),
        ),
        (
            "base.toml",
            'steps = ["transform/bar-to-foo-direct@1"]',
            'steps = ["implementation/missing@1"]',
            "steps[0]",
            ("steps", 0),
        ),
        (
            "base.toml",
            'profile = "profile/bar-profile@1"',
            'profile = "profile/missing@1"',
            "profile",
            ("profile",),
        ),
        (
            "base.toml",
            '[formulas.bar-to-foo.resources]\nstylesheet = "resource/stylesheet@1"',
            '[formulas.bar-to-foo.resources]\nstylesheet = "resource/missing@1"',
            "resources[stylesheet]",
            ("resources", "stylesheet"),
        ),
        (
            "base.toml",
            'requirements = ["requirement/bar-data@1"]',
            'requirements = ["requirement/missing@1"]',
            "requirements[0]",
            ("requirements", 0),
        ),
        (
            "base.toml",
            '"requirement/direct-cli@1"',
            '"requirement/missing@1"',
            "modes[1].requirements[0]",
            ("modes", 1, "requirements", 0),
        ),
        (
            "base.toml",
            'requires = { resource = "resource/bar-xsd@1" }',
            'requires = { resource = "resource/missing@1" }',
            "requires[resource]",
            ("requires", "resource"),
        ),
        (
            "contributor-a.toml",
            'formula = "formula/bar-to-foo@1"',
            'formula = "formula/missing@1"',
            "formula",
            ("formula",),
        ),
    ],
)
def test_dangling_references_fail_the_catalog_build(name, old, new, label, path):
    with pytest.raises(CatalogDefinitionError) as caught:
        changed_catalog(**{name: changed(TEXTS[SOURCES.index(name)], old, new)})
    error = caught.value
    assert error.pointer is None
    assert error.path == path
    written = new.split('"')[1]
    message = str(error)
    assert label in message
    assert source(name) in message
    assert repr(written) in message
    assert f"catalog:demo/{written}" in message


@pytest.mark.parametrize("spelling", ["formula/bar-to-foo", "catalog:demo/formula/bar-to-foo"])
def test_an_implementation_formula_resolves_through_a_manifest_alias(spelling):
    aliased = changed(CONTRIBUTOR_B, 'formula = "formula/bar-to-foo@1"', f'formula = "{spelling}"')
    aliased += '\n[aliases]\n"formula/bar-to-foo" = "formula/bar-to-foo@1"\n'
    catalog = build((source("base.toml"), BASE), (source("contributor-b.toml"), aliased))
    resolved = resolve_formula(catalog, FORMULA)
    assert [str(item.id) for item in resolved.implementations] == [DIRECT, EXTERNAL]
    assert str(resolved.implementations[1].formula) == spelling
    assert resolved.implementations[1].formula.revision is None


def test_nested_implementation_cycles_are_rejected():
    base = (source("base.toml"), BASE)
    self_cycle = PARENT.replace(COMPOSED_STEPS, 'steps = ["implementation/bar-to-foo-composed@1"]')
    pair = RENDERER_MANIFEST.replace(
        'steps = ["transform/render-html@1"]',
        'steps = ["transform/render-html@1", "implementation/bar-to-foo-composed@1"]',
    )
    cases = [
        (
            build(base, (source("parent.toml"), self_cycle)),
            f"implementation {COMPOSED} nests a cycle: {COMPOSED} -> {COMPOSED}",
            ("steps", 0),
        ),
        (
            build(base, (source("renderer.toml"), pair), (source("parent.toml"), PARENT)),
            f"implementation {COMPOSED} nests a cycle: {COMPOSED} -> {RENDERER} -> {COMPOSED}",
            ("steps", 1),
        ),
        (
            build(base, (source("looping.toml"), FOO_HTML_FORMAT + LOOPING)),
            f"implementation {LOOPING_IMPL} nests a cycle: {LOOP_A} -> {LOOP_B} -> {LOOP_A}",
            ("steps", 1),
        ),
    ]
    for catalog, message, path in cases:
        with pytest.raises(CatalogDefinitionError, match="nests a cycle") as caught:
            resolve_formula(catalog, FORMULA)
        assert str(caught.value) == message
        assert (caught.value.pointer, caught.value.path) == (None, path)
    # A cycle is a property of the implementation graph: reaching it from the
    # nested formula's own implementations reports the same defect.
    looping = build(base, (source("looping.toml"), FOO_HTML_FORMAT + LOOPING))
    with pytest.raises(CatalogDefinitionError, match="nests a cycle") as caught:
        resolve_formula(looping, ref("formula", "mid-to-foo"))
    assert (
        str(caught.value)
        == f"implementation {LOOP_A} nests a cycle: {LOOP_A} -> {LOOP_B} -> {LOOP_A}"
    )
    assert caught.value.path == ("steps", 1)


def test_nested_implementation_composes_without_expansion():
    catalog = build(
        (source("base.toml"), BASE),
        (source("renderer.toml"), RENDERER_MANIFEST),
        (source("parent.toml"), PARENT),
    )
    resolved = resolve_formula(catalog, FORMULA)
    assert [str(item.id) for item in resolved.implementations] == [COMPOSED, DIRECT]
    # Only the formula's shared requirements and directly declared mode
    # requirements are reported; the nested implementation keeps its own.
    assert list(resolved.requirements) == [BAR_DATA, DIRECT_CLI, DIRECT_PYTHON]
    assert resolved.implementations[0].modes == ()
    assert resolved.implementations[0].steps[1].kind is CatalogKind.IMPLEMENTATION
    nested = resolve_formula(catalog, RENDERER_FORMULA)
    assert [str(item.id) for item in nested.implementations] == [RENDERER]
    assert list(nested.requirements) == [RENDERER_REQUIREMENT]
    assert nested.profile is None
    # Two parents may reuse one authored implementation.
    second = PARENT_IMPLEMENTATION.replace("bar-to-foo-composed", "bar-to-foo-composed-again")
    shared = build(
        (source("base.toml"), BASE),
        (source("renderer.toml"), RENDERER_MANIFEST),
        (source("parents.toml"), PARENT + "\n" + second),
    )
    resolved = resolve_formula(shared, FORMULA)
    assert [str(item.id) for item in resolved.implementations] == [
        ref("implementation", "bar-to-foo-composed-again"),
        COMPOSED,
        DIRECT,
    ]


def test_nested_modes_and_requirements_must_not_be_duplicated():
    def composed(modes):
        parent = PARENT + (f"modes = [{modes}]\n" if modes else "") + PARENT_OWN
        return build(
            (source("base.toml"), BASE),
            (source("renderer.toml"), RENDERER_MANIFEST),
            (source("parent.toml"), parent),
        )

    own = ref("requirement", "parent-own")
    # A distinct transport with the parent's own requirement is a valid composition.
    resolved = resolve_formula(
        composed('{ transport = "cli", requirements = ["requirement/parent-own@1"] }'), FORMULA
    )
    assert list(resolved.requirements) == [BAR_DATA, DIRECT_CLI, DIRECT_PYTHON, own]
    # The renderer already declares in-process; the parent must not repeat it.
    with pytest.raises(CatalogDefinitionError, match="duplicates the transport") as caught:
        resolve_formula(
            composed('{ transport = "in-process", requirements = ["requirement/parent-own@1"] }'),
            FORMULA,
        )
    assert str(caught.value) == (
        f"implementation {COMPOSED} mode 'in-process' duplicates the transport of its "
        f"nested implementation {RENDERER}"
    )
    assert (caught.value.pointer, caught.value.path) == (None, ("modes", 0))
    # The renderer already requires its Python extra for that transport.
    with pytest.raises(CatalogDefinitionError, match="duplicates the requirement") as caught:
        resolve_formula(
            composed('{ transport = "cli", requirements = ["requirement/renderer-python@1"] }'),
            FORMULA,
        )
    assert str(caught.value) == (
        f"implementation {COMPOSED} mode 'cli' duplicates the requirement {RENDERER_REQUIREMENT} "
        f"of its nested implementation {RENDERER}"
    )
    assert (caught.value.pointer, caught.value.path) == (None, ("modes", 0, "requirements", 0))


def test_guarantee_coverage_requires_every_formula_guarantee_and_allows_more():
    catalog = fixture_catalog()
    resolved = resolve_formula(catalog, FORMULA)
    assert set(resolved.implementations[2].guarantees) > set(resolved.formula.guarantees)
    partial = changed(
        CONTRIBUTOR_A,
        'guarantees = ["keeps-bar-ids", "keeps-values", "keeps-layout"]',
        'guarantees = ["keeps-layout"]',
    )
    with pytest.raises(CatalogDefinitionError, match="does not guarantee") as caught:
        resolve_formula(build((source("base.toml"), BASE), (source("a.toml"), partial)), FORMULA)
    assert str(caught.value) == (
        f"implementation {STYLED} does not guarantee keeps-bar-ids, keeps-values, "
        f"required by formula {FORMULA}"
    )
    assert (caught.value.pointer, caught.value.path) == (None, ("guarantees",))
    # A formula without guarantees accepts an implementation without them.
    remote = build((source("base.toml"), BASE), (source("remote.toml"), REMOTE))
    assert resolve_formula(remote, REMOTE_FORMULA).implementations[0].guarantees == ()


@pytest.mark.parametrize(
    ("ports", "message", "path"),
    [
        (
            [("other-xml", "foo")],
            f"step 0 takes catalog:demo/format/other-xml@1, but formula {FORMULA} declares "
            f"input {BAR}",
            ("steps", 0),
        ),
        (
            [("bar-xml", "foo-alt")],
            f"produces catalog:demo/format/foo-alt@1, but formula {FORMULA} declares output {FOO}",
            ("steps",),
        ),
        (
            [("bar-xml", "mid"), ("other-mid", "foo")],
            "step 1 takes catalog:demo/format/other-mid@1, but step 0 produces "
            "catalog:demo/format/mid@1",
            ("steps", 1),
        ),
        (
            [("other-xml", "mid"), ("mid", "foo")],
            f"step 0 takes catalog:demo/format/other-xml@1, but formula {FORMULA} declares "
            f"input {BAR}",
            ("steps", 0),
        ),
        (
            [("bar-xml", "mid"), ("mid", "foo-alt")],
            f"produces catalog:demo/format/foo-alt@1, but formula {FORMULA} declares output {FOO}",
            ("steps",),
        ),
    ],
    ids=["single-input", "single-output", "interior", "chain-input", "chain-output"],
)
def test_chain_ports_must_match_the_formula(ports, message, path):
    # foo-alt shares the media type of foo, so only the declared format record
    # makes the output eligible.
    catalog = build(
        (source("base.toml"), BASE),
        (source("extra.toml"), EXTRA_FORMATS + chain("candidate", ports)),
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        resolve_formula(catalog, FORMULA)
    assert str(caught.value) == f"implementation {ref('implementation', 'candidate')} {message}"
    assert (caught.value.pointer, caught.value.path) == (None, path)


def test_a_nested_step_is_checked_through_its_formula_ports():
    # The direct implementation has the formula's own ports, so it cannot sit
    # after a step that already produced foo-html.
    parent = PARENT.replace(
        "implementation/foo-html-renderer@1", "implementation/bar-to-foo-direct@1"
    )
    catalog = build((source("base.toml"), BASE), (source("parent.toml"), parent))
    with pytest.raises(CatalogDefinitionError) as caught:
        resolve_formula(catalog, FORMULA)
    assert str(caught.value) == (
        f"implementation {COMPOSED} step 1 takes {BAR}, but step 0 produces {FOO_HTML}"
    )
    assert (caught.value.pointer, caught.value.path) == (None, ("steps", 1))


# "bar-to-foo-diamond" nests "diamond-shared-a" and "diamond-shared";
# "diamond-shared-a" nests "diamond-shared" again, so one implementation is
# reachable by two paths and must still be visited once.
DIAMOND = """
[transforms.copy-bar]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"

[transforms.copy-foo]
revision = "1"
input = "format/foo@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.foo-to-foo]
revision = "1"
input = "format/foo@1"
output = "format/foo@1"

[formulas.bar-xml-to-foo-copy]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"

[implementations.diamond-shared]
revision = "1"
formula = "formula/foo-to-foo@1"
steps = ["transform/copy-foo@1"]

[implementations.diamond-shared-a]
revision = "1"
formula = "formula/bar-xml-to-foo-copy@1"
steps = ["transform/copy-bar@1", "implementation/diamond-shared@1"]

[implementations.bar-to-foo-diamond]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["implementation/diamond-shared-a@1", "implementation/diamond-shared@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]
"""
DIAMOND_IMPL = ref("implementation", "bar-to-foo-diamond")
SHARED = ref("implementation", "diamond-shared")
SHARED_A = ref("implementation", "diamond-shared-a")
# A bundle requirement names the formula whose release bundle carries data.
BUNDLED = changed(
    BASE,
    '[requirements.bar-data]\nrevision = "1"\nlayer = "data"\nkind = "resource"\nrequires = { resource = "resource/bar-xsd@1" }',
    '[requirements.bar-data]\nrevision = "1"\nlayer = "data"\nkind = "bundle"\nrequires = { formula = "formula/other-formula@1" }',
)


def test_an_implementation_reached_by_two_paths_is_visited_once():
    catalog = build((source("base.toml"), BASE), (source("diamond.toml"), DIAMOND))
    resolved = resolve_formula(catalog, FORMULA)
    # Implementations are sorted by canonical ID, so select the diamond by
    # identity rather than by a position that contradicts that order.
    diamond = next(
        item for item in resolved.implementations if item.id == CatalogId.parse(DIAMOND_IMPL)
    )
    assert diamond.id == CatalogId.parse(DIAMOND_IMPL)
    closure = _closure(catalog, resolved, diamond)
    identities = [str(record.id) for record in closure.records]
    assert identities.count(SHARED) == 1 and identities.count(SHARED_A) == 1
    # The lock of that implementation lists each nested record once.
    document = json.loads(
        CatalogLock.create(catalog, FORMULA, implementation=DIAMOND_IMPL).to_json()
    )
    assert document["records"].count(SHARED) == 1


def test_an_implementation_lock_records_what_it_nests():
    catalog = build(
        (source("base.toml"), BASE),
        (source("renderer.toml"), RENDERER_MANIFEST),
        (source("parent.toml"), PARENT),
    )
    document = json.loads(CatalogLock.create(catalog, FORMULA, implementation=COMPOSED).to_json())
    assert document["records"] == sorted(
        [
            BAR,
            FOO,
            FOO_HTML,
            PROFILE,
            PROVIDER,
            BAR_SCHEMA,
            BAR_DATA,
            RENDERER_FORMULA,
            RENDERER,
            RENDERER_REQUIREMENT,
            T_SPLIT,
            T_RENDER,
        ]
    )
    assert document["implementation"] == COMPOSED
    assert CatalogLock.from_json(json.dumps(document)).verify(catalog) == ()


def test_a_bundle_requirement_brings_its_formula_into_the_lock():
    target = UNRELATED.replace(
        "[implementations.other-implementation]",
        'requirements = ["requirement/other-python@1"]\n\n'
        '[formulas.other-formula.resources]\nconfig = "resource/b-config@1"\n\n'
        "[implementations.other-implementation]",
    )
    texts = [("unrelated.toml", target)]
    texts[0:0] = [
        (source(name), BUNDLED if name == "base.toml" else text)
        for name, text in zip(SOURCES, TEXTS, strict=True)
    ]
    bundled = build(*texts)
    lock = CatalogLock.create(bundled, FORMULA, implementation=DIRECT)
    document = json.loads(lock.to_json())
    assert {ref("formula", "other-formula"), ref("requirement", "other-python")} <= set(
        document["records"]
    )
    assert ref("implementation", "other-implementation") not in document["records"]
    assert set(document["resources"]) == {BAR_XSD, STYLESHEET, B_CONFIG}
    assert CatalogLock.from_json(lock.to_json()).verify(bundled) == ()
    # The formula a bundle names is a reference: it must exist like any other.
    with pytest.raises(CatalogDefinitionError, match="is not defined"):
        build((source("base.toml"), BUNDLED), (source("a.toml"), CONTRIBUTOR_A))


def test_a_selected_closure_carries_the_resources_transform_settings_name():
    catalog = build((source("base.toml"), BASE), ("skins.toml", SKINS))
    resolved = resolve_formula(catalog, SKINNED)
    closure = formula_closure(resolved, SKINNED_DIRECT, catalog=catalog)
    resources = {str(item.id) for item in closure.resources}
    assert resources == {DIRECT_STYLE_ID, NESTED_STYLE_ID}
    records = {str(item.id) for item in closure.records}
    assert {SKINNED_FORMULA, SKINNED_NESTED, T_SKINNED_NESTED} <= records
    # Nothing of the other implementation is reachable from this selection.
    assert (records | resources).isdisjoint(
        {SKINNED_ALTERNATIVE, T_SKINNED_ALTERNATIVE, ALTERNATIVE_STYLE_ID}
    )
    # Without a selection, every implementation of the formula is in scope.
    full = formula_closure(resolved)
    assert [str(item.id) for item in full.resources] == sorted(
        [ALTERNATIVE_STYLE_ID, DIRECT_STYLE_ID, NESTED_STYLE_ID]
    )
    assert {T_SKINNED_ALTERNATIVE, SKINNED_ALTERNATIVE} <= {str(item.id) for item in full.records}
    # A nested implementation selected on its own reaches only its own stylesheet.
    nested = formula_closure(resolved, SKINNED_NESTED)
    assert [str(item.id) for item in nested.resources] == [NESTED_STYLE_ID]
    # A setting that names another record kind fails the closure, as it fails execution.
    broken = changed(
        SKINS,
        'settings = { stylesheet = "catalog:demo/resource/direct-style@1" }',
        'settings = { stylesheet = "format/foo@1" }',
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        formula_closure(
            resolve_formula(build((source("base.toml"), BASE), ("skins.toml", broken)), SKINNED),
            SKINNED_DIRECT,
        )
    assert str(caught.value) == (
        f"{ref('transform', 'skinned-direct')} setting 'stylesheet' must name a resource"
    )
    assert (caught.value.pointer, caught.value.path) == (None, ())


def test_step_bindings_must_be_supplied_by_the_formula():
    base = (source("base.toml"), BASE)
    # The ports and guarantees are exact, but nothing supplies the binding.
    bound = EXTRA_FORMATS + chain("bound", [("bar-xml", "foo")], bindings=["unbound"])
    with pytest.raises(CatalogDefinitionError) as caught:
        resolve_formula(build(base, (source("extra.toml"), bound)), FORMULA)
    assert str(caught.value) == (
        f"implementation {ref('implementation', 'bound')} step 0 requires the binding 'unbound', "
        f"which formula {FORMULA} neither requires nor supplies through its profile"
    )
    assert (caught.value.pointer, caught.value.path) == (None, ("steps", 0))
    # The formula's profile supplies "bar", so the same chain is valid with it.
    supplied = EXTRA_FORMATS + chain("supplied", [("bar-xml", "foo")], bindings=["bar"])
    resolved = resolve_formula(build(base, (source("extra.toml"), supplied)), FORMULA)
    assert resolved.implementations[-1].id == CatalogId.parse(ref("implementation", "supplied"))
    # Without a profile, the formula's own required bindings supply steps.
    remote = build(base, (source("remote.toml"), REMOTE))
    assert resolve_formula(remote, REMOTE_FORMULA).profile is None
    # A nested implementation's step runs inside the outer formula's context.
    nested = RENDERER_MANIFEST.replace(
        'capability = "render"\n\n[formulas.foo-html-to-foo]',
        'capability = "render"\nrequired_bindings = ["unbound"]\n\n[formulas.foo-html-to-foo]',
    ).replace(
        'output = "format/foo@1"\nguarantees = ["keeps-layout"]',
        'output = "format/foo@1"\nrequired_bindings = ["unbound"]\nguarantees = ["keeps-layout"]',
    )
    renderer_ok = build(
        base,
        (source("renderer.toml"), nested),
        (source("parent.toml"), PARENT),
    )
    assert resolve_formula(renderer_ok, RENDERER_FORMULA).profile is None
    with pytest.raises(CatalogDefinitionError) as caught:
        resolve_formula(renderer_ok, FORMULA)
    assert str(caught.value) == (
        f"implementation {COMPOSED} step 1 requires the binding 'unbound', which formula "
        f"{FORMULA} neither requires nor supplies through its profile"
    )
    assert (caught.value.pointer, caught.value.path) == (None, ("steps", 1))


ALIASES = """
[aliases]
"format/bar-xml" = "format/bar-xml@1"
"format/foo" = "format/foo@1"
"profile/bar-profile" = "profile/bar-profile@1"
"resource/stylesheet" = "resource/stylesheet@1"
"resource/bar-xsd" = "resource/bar-xsd@1"
"requirement/bar-data" = "requirement/bar-data@1"
"requirement/direct-python" = "requirement/direct-python@1"
"formula/bar-to-foo" = "formula/bar-to-foo@1"
"transform/bar-to-foo-direct" = "transform/bar-to-foo-direct@1"
"""


def shape(catalog, resolved):
    """Describe a resolution by canonical ID, independent of reference spelling."""

    def canonical(ref):
        if ref.revision is not None:
            return str(ref.to_id())
        return catalog.aliases[f"catalog:{ref.namespace}/{ref.kind.value}/{ref.name}"]

    return (
        str(resolved.formula.id),
        None if resolved.profile is None else str(resolved.profile.id),
        {name: str(item.id) for name, item in resolved.resources.items()},
        [str(item.id) for item in resolved.requirements.values()],
        [
            (
                str(item.id),
                [canonical(step) for step in item.steps],
                [
                    (mode.transport, [canonical(ref) for ref in mode.requirements])
                    for mode in item.modes
                ],
            )
            for item in resolved.implementations
        ],
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            'foo document."\ninput = "format/bar-xml@1"',
            'foo document."\ninput = "format/bar-xml"',
        ),
        ('output = "format/foo@1"\nprofile', 'output = "format/foo"\nprofile'),
        ('profile = "profile/bar-profile@1"', 'profile = "profile/bar-profile"'),
        (
            '[formulas.bar-to-foo.resources]\nstylesheet = "resource/stylesheet@1"',
            '[formulas.bar-to-foo.resources]\nstylesheet = "resource/stylesheet"',
        ),
        (
            'requirements = ["requirement/bar-data@1"]',
            'requirements = ["requirement/bar-data"]',
        ),
        (
            'requires = { resource = "resource/bar-xsd@1" }',
            'requires = { resource = "resource/bar-xsd" }',
        ),
        ('formula = "formula/bar-to-foo@1"', 'formula = "formula/bar-to-foo"'),
        (
            'steps = ["transform/bar-to-foo-direct@1"]',
            'steps = ["transform/bar-to-foo-direct"]',
        ),
        ('"requirement/direct-python@1"', '"requirement/direct-python"'),
    ],
    ids=[
        "input",
        "output",
        "profile",
        "resource",
        "requirement",
        "data-resource",
        "formula",
        "step",
        "mode-requirement",
    ],
)
def test_every_typed_reference_follows_a_manifest_alias(old, new):
    plain = build((source("base.toml"), BASE))
    expected = shape(plain, resolve_formula(plain, FORMULA))
    # Without the alias, the unversioned reference names no record at all.
    with pytest.raises(CatalogDefinitionError, match="is not defined"):
        build((source("base.toml"), changed(BASE, old, new)))
    aliased = build((source("base.toml"), changed(BASE, old, new) + ALIASES))
    assert shape(aliased, resolve_formula(aliased, FORMULA)) == expected


def test_references_follow_a_configured_alias():
    latest = "catalog:demo/formula/bar-to-foo"
    external = changed(CONTRIBUTOR_B, 'formula = "formula/bar-to-foo@1"', f'formula = "{latest}"')
    settings = CatalogSettings(aliases={latest: FORMULA})
    catalog = build((source("base.toml"), BASE), (source("b.toml"), external), settings=settings)
    resolved = resolve_formula(catalog, latest)
    assert [str(item.id) for item in resolved.implementations] == [DIRECT, EXTERNAL]
    assert resolved.implementations[1].formula.revision is None
    # An alias may only ever name a record of its own kind and namespace.
    with pytest.raises(CatalogDefinitionError, match="must share the key's kind"):
        CatalogSettings(aliases={latest: BAR})


def test_resolve_formula_does_not_probe_or_import_any_installed_provider(monkeypatch):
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
    assert [str(item.id) for item in resolved.implementations] == [DIRECT, EXTERNAL, STYLED]
    assert fired == []
    assert frozenset(name for name in sys.modules if name.startswith("pyxsd.providers")) == before
    assert PROVIDER not in {
        str(record.id) for record in (*resolved.implementations, *resolved.requirements.values())
    }


def test_duplicate_implementation_ids_across_manifests_conflict():
    clash = changed(
        CONTRIBUTOR_B,
        "[implementations.bar-to-foo-external]",
        "[implementations.bar-to-foo-styled]",
    )
    texts = dict(zip(SOURCES, (BASE, CONTRIBUTOR_A, clash), strict=True))
    for order in permutations(SOURCES):
        with pytest.raises(CatalogConflict, match="competing definitions") as caught:
            build(*((source(name), texts[name]) for name in order))
        message = str(caught.value)
        assert message.startswith(f"{STYLED} has competing definitions in ")
        assert source("contributor-a.toml") in message
        assert source("contributor-b.toml") in message
        assert source("base.toml") not in message


def test_a_package_source_may_supply_a_contributor_implementation(tmp_path, monkeypatch):
    members = (*SOURCES, "bar.xsd", "bar-to-foo.xsl", "a-template.xsl", "b-config.json")
    files = {name: (FIXTURES / name).read_bytes() for name in members}
    anchor = install_package(tmp_path, "demo_formula_catalog", files, monkeypatch)
    package = PackageCatalogSource(anchor)
    resolved = resolve_formula(Catalog.load([package]), FORMULA)
    assert [str(item.id) for item in resolved.implementations] == [DIRECT, EXTERNAL, STYLED]
    # A package may supply what an explicit catalog leaves out, in either order.
    explicit = Offers((source("base.toml"), BASE), (source("contributor-a.toml"), CONTRIBUTOR_A))
    rest = Offers((source("contributor-b.toml"), CONTRIBUTOR_B))
    for sources in ([explicit, rest], [rest, explicit]):
        catalog = Catalog.load(sources)
        assert [str(item.id) for item in resolve_formula(catalog, FORMULA).implementations] == [
            DIRECT,
            EXTERNAL,
            STYLED,
        ]
    # The same record twice is a conflict; catalog order is never override policy.
    base = Offers((source("base.toml"), BASE))
    contributor = Offers((source("contributor-a.toml"), CONTRIBUTOR_A))
    for sources, name in (
        ([base, package], "base.toml"),
        ([package, base], "base.toml"),
        ([contributor, package], "contributor-a.toml"),
        ([package, contributor], "contributor-a.toml"),
    ):
        with pytest.raises(CatalogConflict, match="competing definitions") as caught:
            Catalog.load(sources)
        message = str(caught.value)
        assert " has competing definitions in " in message
        assert source(name) in message
        assert f"package:{anchor}:{name}" in message


# -- locks -------------------------------------------------------------------------


def test_v1_locks_are_unchanged_by_formula_contributions(tmp_path):
    formulas = ManifestOffer(BASE.encode("utf-8"), "formulas.toml", base_directory=str(FIXTURES))
    plain = v1_catalog()
    extended = v1_catalog(extra=(formulas,))
    store = v1_store(tmp_path / "store")
    views = v1_fetch(plain, store)
    text = v1_fixture_text()
    before = CatalogLock.create(
        plain, V1_PROFILE, aliases=[V1_ALIAS], overlay=v1_overlay(), resources=views
    )
    after = CatalogLock.create(
        extended, V1_PROFILE, aliases=[V1_ALIAS], overlay=v1_overlay(), resources=views
    )
    # A version-1 lock written before formula records existed reads and re-emits.
    assert before.to_json() == after.to_json() == text
    for lock in (before, CatalogLock.from_json(text), CatalogLock.from_json(text.encode())):
        assert json.loads(lock.to_json())["lock_version"] == 1
        assert lock.verify(extended, overlay=v1_overlay()) == ()
        assert lock.update(extended, overlay=v1_overlay(), resources=views).changes == ()
        assert lock.to_json() == text
    resolved = CatalogLock.from_json(text).resolve(
        extended, overlay=v1_overlay(), policy=policy_for(extended, store)
    )
    assert resolved.profile is extended.get(V1_PROFILE)
    assert resolved.formula is None and resolved.implementation is None
    assert {str(view.record_id) for view in resolved.resources} == {
        str(view.record_id) for view in views
    }


BAR_XSD_SHA = sha256((FIXTURES / "bar.xsd").read_bytes()).hexdigest()
OTHER_SHA = "0" * 64


def test_formula_lock_records_the_full_declared_closure(tmp_path):
    catalog = fixture_catalog()
    lock = CatalogLock.create(catalog, FORMULA)
    text = lock.to_json()
    document = json.loads(text)
    assert document["lock_version"] == 2 and document["plane"] == "pyxsd.catalog"
    assert (document["profile"], document["overlay"], document["implementation"]) == (
        None,
        None,
        None,
    )
    assert document["formula"] == FORMULA
    assert document["resource_refs"] == {"stylesheet": STYLESHEET}
    assert document["records"] == FULL_RECORDS
    assert list(document["resources"]) == FULL_RESOURCES
    assert document["resources"][BAR_XSD] == {
        "archive_entry": None,
        "member_sha256": None,
        "origins": [],
        "path": "bar.xsd",
        "sha256": BAR_XSD_SHA,
        "url": None,
    }
    assert set(document["manifests"]) == {source(name) for name in SOURCES}
    assert document["aliases"] == {}
    # Canonical JSON: sorted keys, two-space indent, final newline.
    assert json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n" == text
    for form in (text, text.encode(), bytearray(text.encode())):
        assert CatalogLock.from_json(form).to_json() == text
    assert CatalogLock.from_json(text) == lock
    assert hash(CatalogLock.from_json(text)) == hash(lock)
    assert CatalogLock.create(catalog, catalog.get(FORMULA), implementation=None) == lock
    assert lock != CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    with pytest.raises(FrozenInstanceError):
        lock._text = ""
    assert lock.verify(catalog) == ()
    # Locks record identities and digests, never tool state or setup guidance.
    for forbidden in (
        sys.executable,
        sys.version,
        "demo-direct",
        "demo-b",
        "demo_tools",
        "brew install",
        "uv add",
        "not-installed",
        "demo:provider",
        "requires",
        "setup",
    ):
        assert forbidden not in text, forbidden


def test_implementation_lock_excludes_unreachable_content():
    catalog = fixture_catalog()
    lock = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    document = json.loads(lock.to_json())
    assert document["lock_version"] == 2
    assert (document["formula"], document["implementation"]) == (FORMULA, DIRECT)
    assert document["records"] == DIRECT_RECORDS
    assert list(document["resources"]) == DIRECT_RESOURCES
    assert set(document["manifests"]) == {source("base.toml")}
    assert lock.verify(catalog) == ()
    for formula, implementation in (
        (CatalogRef.parse(FORMULA), CatalogRef.parse(DIRECT)),
        (FORMULA, catalog.get(DIRECT)),
        (CatalogId.parse(FORMULA), CatalogId.parse(DIRECT)),
    ):
        assert CatalogLock.create(catalog, formula, implementation=implementation) == lock
    styled = CatalogLock.create(catalog, FORMULA, implementation=STYLED)
    styled_document = json.loads(styled.to_json())
    assert list(styled_document["resources"]) == [A_TEMPLATE, BAR_XSD, STYLESHEET]
    assert set(styled_document["manifests"]) == {source("base.toml"), source("contributor-a.toml")}
    assert EXTERNAL not in styled_document["records"] and STYLED not in styled_document["records"]


def test_unrelated_contribution_does_not_stale_either_lock():
    catalog = fixture_catalog()
    full = CatalogLock.create(catalog, FORMULA)
    direct = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    # Another formula with its own implementation and requirement.
    other_formula = fixture_catalog(extra=(("unrelated.toml", UNRELATED),))
    # Another implementation of the same formula, which only a full lock covers.
    same_formula = fixture_catalog(
        extra=(
            (
                "new-contributor.toml",
                EXTRA_FORMATS
                + chain("added", [("bar-xml", "foo")], modes='modes = [{ transport = "cli" }]\n'),
            ),
        )
    )
    for extended in (other_formula, same_formula):
        assert direct.verify(extended) == ()
        assert (
            CatalogLock.create(extended, FORMULA, implementation=DIRECT).to_json()
            == direct.to_json()
        )
    assert full.verify(other_formula) == ()
    assert CatalogLock.create(other_formula, FORMULA).to_json() == full.to_json()
    # A full lock covers every published implementation, so a new one is a change.
    added = ref("implementation", "added")
    assert_stale(
        full,
        same_formula,
        "/records",
        added,
        "which the lock does not record",
    )


def assert_stale(lock, catalog, pointer, *parts):
    """The lock fails verification and offline resolution at one pointer."""
    text = lock.to_json()
    with pytest.raises(CatalogLockError) as caught:
        lock.verify(catalog)
    error = caught.value
    assert error.pointer == pointer
    for part in parts:
        assert part in error.message
    with pytest.raises(CatalogLockError) as resolved:
        lock.resolve(catalog)
    assert (resolved.value.pointer, resolved.value.message) == (error.pointer, error.message)
    assert lock.to_json() == text


RENAMED = {
    name: changed(text, '"formula/bar-to-foo@1"', '"formula/renamed@1"')
    for name, text in zip(SOURCES, TEXTS, strict=True)
}
RENAMED["base.toml"] = changed(
    RENAMED["base.toml"], "[formulas.bar-to-foo.resources]", "[formulas.renamed.resources]"
)
RENAMED["base.toml"] = changed(RENAMED["base.toml"], "[formulas.bar-to-foo]", "[formulas.renamed]")


def test_a_locked_formula_or_implementation_that_left_is_stale():
    catalog = fixture_catalog()
    assert_stale(
        CatalogLock.create(catalog, FORMULA),
        changed_catalog(**RENAMED),
        "/formula",
        FORMULA,
        "is not in the catalog",
    )
    moved = changed(
        BASE, "[implementations.bar-to-foo-direct]", "[implementations.bar-to-foo-moved]"
    )
    assert_stale(
        CatalogLock.create(catalog, FORMULA, implementation=DIRECT),
        changed_catalog(**{"base.toml": moved}),
        "/implementation",
        DIRECT,
        "is not in the catalog",
    )


def test_an_implementation_of_another_formula_is_stale():
    catalog = fixture_catalog()
    lock = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    copy = (
        '[formulas.bar-to-foo-copy]\nrevision = "1"\ninput = "format/bar-xml@1"\n'
        'output = "format/foo@1"\nprofile = "profile/bar-profile@1"\n'
        'required_bindings = ["bar"]\nguarantees = ["keeps-bar-ids", "keeps-values"]\n'
    )
    reassigned = changed(
        with_implementation(
            IMPLEMENTATION_TABLE.replace(
                'formula = "formula/bar-to-foo@1"', 'formula = "formula/bar-to-foo-copy@1"'
            )
        ),
        "[requirements.bar-data]",
        copy + "[requirements.bar-data]",
    )
    current = changed_catalog(**{"base.toml": reassigned})
    assert resolve_formula(current, FORMULA).implementations[0].id == CatalogId.parse(EXTERNAL)
    assert_stale(
        lock, current, "/implementation", DIRECT, "does not implement the formula", FORMULA
    )


def test_a_formula_that_no_longer_names_a_locked_resource_is_stale():
    catalog = fixture_catalog()
    lock = CatalogLock.create(catalog, FORMULA)
    without = changed(
        BASE,
        '[formulas.bar-to-foo.resources]\nstylesheet = "resource/stylesheet@1"\n',
        "",
    )
    bare = changed_catalog(**{"base.toml": without})
    assert resolve_formula(bare, FORMULA).resources == {}
    assert_stale(
        lock,
        changed_catalog(**{"base.toml": without}),
        "/resource_refs/stylesheet",
        "no longer names the resource 'stylesheet'",
    )


def test_locked_records_and_named_resources_are_verified():
    catalog = fixture_catalog()
    lock = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    start = BASE.index("[requirements.direct-cli]")
    without_cli = (BASE[:start] + BASE[BASE.index("[formulas.bar-to-foo]") :]).replace(
        '"requirement/direct-cli@1"', '"requirement/direct-python@1"'
    )
    assert_stale(
        lock,
        changed_catalog(**{"base.toml": without_cli}),
        pointer("/records", DIRECT_RECORDS.index(DIRECT_CLI)),
        DIRECT_CLI,
        "is not in the catalog",
    )
    assert_stale(
        lock,
        changed_catalog(
            **{"base.toml": changed(BASE, f'sha256 = "{BAR_XSD_SHA}"', f'sha256 = "{OTHER_SHA}"')}
        ),
        pointer(pointer("/resources", BAR_XSD), "sha256"),
        BAR_XSD,
    )
    assert_stale(
        lock,
        changed_catalog(
            **{
                "base.toml": changed(
                    BASE,
                    '[formulas.bar-to-foo.resources]\nstylesheet = "resource/stylesheet@1"',
                    '[formulas.bar-to-foo.resources]\nstylesheet = "resource/bar-xsd@1"',
                )
            }
        ),
        "/resource_refs/stylesheet",
        "stylesheet",
        BAR_XSD,
    )


def test_the_locked_closure_follows_the_current_aliases():
    # An operator alias changes what a selection depends on without changing
    # one byte of a contributing manifest, so verification recomputes it.
    aliased = changed(BASE, '"requirement/direct-cli@1"', '"requirement/cli"')
    aliased = changed(
        aliased,
        'requires = { resource = "resource/bar-xsd@1" }',
        'requires = { resource = "resource/schema" }',
    )
    aliased += (
        "\n[aliases]\n"
        '"requirement/cli" = "requirement/direct-cli@1"\n'
        '"resource/schema" = "resource/b-config@1"\n'
    )
    extra = CONTRIBUTOR_A.replace(
        "[requirements.a-data]",
        '[requirements.styled-only]\nrevision = "1"\nlayer = "python"\nkind = "extra"\n'
        'requires = { distribution = "demo-tools", extra = "styled" }\n'
        'setup = { summary = "s" }\n\n[requirements.a-data]',
    )
    texts = {"base.toml": aliased, "contributor-a.toml": extra}
    catalog = changed_catalog(**texts)
    lock = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    assert lock.verify(catalog) == ()
    cli = "catalog:demo/requirement/cli"
    schema = "catalog:demo/resource/schema"
    styled = ref("requirement", "styled-only")
    cases = [
        (
            {cli: styled},
            "/records",
            styled,
            "now depends on the record",
            "which the lock does not record",
        ),
        (
            {cli: DIRECT_PYTHON},
            pointer("/records", DIRECT_RECORDS.index(DIRECT_CLI)),
            DIRECT_CLI,
            "the locked record",
            "no longer contributes to this selection",
        ),
        (
            {schema: A_TEMPLATE},
            "/resources",
            A_TEMPLATE,
            "now requires the resource",
            "which the lock does not record",
        ),
        (
            {schema: STYLESHEET},
            pointer("/resources", B_CONFIG),
            B_CONFIG,
            "the locked resource",
            "no longer contributes to this selection",
        ),
    ]
    for aliases, expected, identity, *parts in cases:
        extended = changed_catalog(settings=CatalogSettings(aliases=aliases), **texts)
        assert_stale(lock, extended, expected, identity, *parts)
    moved = changed_catalog(settings=CatalogSettings(aliases={cli: styled}), **texts)
    gained = json.loads(CatalogLock.create(moved, FORMULA, implementation=DIRECT).to_json())
    assert (gained["lock_version"], gained["formula"], gained["implementation"]) == (
        2,
        FORMULA,
        DIRECT,
    )
    assert styled in gained["records"] and DIRECT_CLI not in gained["records"]


def test_locked_manifests_are_verified_in_both_directions():
    catalog = fixture_catalog()
    lock = CatalogLock.create(catalog, FORMULA)
    commented = changed_catalog(**{"contributor-b.toml": CONTRIBUTOR_B + "# edited\n"})
    assert_stale(
        lock, commented, pointer(pointer("/manifests", source("contributor-b.toml")), "sha256")
    )
    revised = changed_catalog(
        **{
            "contributor-a.toml": changed(
                CONTRIBUTOR_A, 'manifest_revision = "3"', 'manifest_revision = "4"'
            )
        }
    )
    assert_stale(
        lock,
        revised,
        pointer(pointer("/manifests", source("contributor-a.toml")), "manifest_revision"),
        "3",
        "4",
    )
    # Version 2 cannot name the formula's manifest, so a contributing manifest
    # that the document omits is a mismatch rather than an unchecked gap.
    key = source("contributor-a.toml")
    incomplete = CatalogLock.from_json(modified(lock.to_json(), ("manifests", key), ...))
    with pytest.raises(CatalogLockError) as caught:
        incomplete.verify(catalog)
    assert caught.value.pointer == "/manifests"
    assert key in caught.value.message and "is not locked" in caught.value.message


def test_lock_selection_rules_are_enforced_by_the_library(tmp_path):
    catalog = fixture_catalog(extra=(("unrelated.toml", UNRELATED),))
    other = ref("implementation", "other-implementation")
    with pytest.raises(ValueError) as caught:
        CatalogLock.create(catalog, PROFILE, implementation=DIRECT)
    assert str(caught.value) == (
        f"an implementation selector requires a formula selection; {PROFILE} is a profile"
    )
    with pytest.raises(ValueError) as caught:
        CatalogLock.create(catalog, FORMULA, implementation=other)
    assert (
        str(caught.value) == f"the implementation {other} does not implement the formula {FORMULA}"
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        CatalogLock.create(catalog, FORMULA, implementation=BAR)
    assert str(caught.value) == f"CatalogLock requires an implementation record; {BAR} is a format"
    with pytest.raises(KeyError, match="implementation/missing"):
        CatalogLock.create(catalog, FORMULA, implementation=ref("implementation", "missing"))
    with pytest.raises(TypeError, match="ref"):
        CatalogLock.create(catalog, FORMULA, implementation=1)
    with pytest.raises(CatalogDefinitionError) as caught:
        CatalogLock.create(catalog, BAR)
    assert (
        str(caught.value) == f"CatalogLock requires a profile or formula record; {BAR} is a format"
    )
    with pytest.raises(TypeError, match="ref"):
        CatalogLock.create(catalog, 1, implementation=None)
    with pytest.raises(CatalogConflict) as caught:
        CatalogLock.create(catalog, FORMULA, overlay=v1_overlay())
    assert str(caught.value) == (
        f"the overlay 'locked-extra' targets {v1_overlay().base_id}, got {FORMULA}"
    )
    store = store_at(tmp_path / "store")
    policy = policy_for(catalog, store)
    view = catalog.fetch([B_CONFIG], store, policy)[0]
    with pytest.raises(ValueError) as caught:
        CatalogLock.create(catalog, FORMULA, implementation=DIRECT, resources=[view])
    assert str(caught.value) == (
        f"the resource {B_CONFIG} is not part of the locked formula selection"
    )
    with pytest.raises(ValueError, match="given twice"):
        CatalogLock.create(catalog, FORMULA, resources=[view, view])
    with pytest.raises(ValueError, match="has no catalog record"):
        CatalogLock.create(catalog, FORMULA, resources=[v1_view_with(view, record_id=None)])
    with pytest.raises(CatalogDefinitionError, match="requires a resource record"):
        CatalogLock.create(
            catalog, FORMULA, resources=[v1_view_with(view, record_id=CatalogId.parse(BAR))]
        )
    # Views of closure resources refine nothing for local files and are accepted.
    views = catalog.fetch(FULL_RESOURCES, store, policy)
    assert CatalogLock.create(catalog, FORMULA, resources=views) == CatalogLock.create(
        catalog, FORMULA
    )
    assert CatalogLock.create(catalog, FORMULA, resources=reversed(views)) == CatalogLock.create(
        catalog, FORMULA
    )


def test_a_locked_alias_to_the_formula_is_verified():
    aliased = BASE + '\n[aliases]\n"formula/bar-to-foo" = "formula/bar-to-foo@1"\n'
    catalog = changed_catalog(**{"base.toml": aliased})
    key = "catalog:demo/formula/bar-to-foo"
    lock = CatalogLock.create(catalog, FORMULA, aliases=[key])
    assert json.loads(lock.to_json())["aliases"] == {key: FORMULA}
    assert lock.verify(catalog) == ()
    retargeted = changed_catalog(
        settings=CatalogSettings(aliases={key: FORMULA[:-1] + "2"}),
        **{"base.toml": aliased},
    )
    assert_stale(lock, retargeted, pointer("/aliases", key), key, FORMULA)


def test_v2_lock_wire_fields_are_validated():
    text = CatalogLock.create(fixture_catalog(), FORMULA).to_json()
    document = json.loads(text)
    first = document["records"][0]
    cases = [
        (("lock_version",), 1, "/formula"),
        (("lock_version",), 3, "/lock_version"),
        (("lock_version",), True, "/lock_version"),
        (("lock_version",), 2.0, "/lock_version"),
        (("plane",), "other.plane", "/plane"),
        (("formula",), ..., "/formula"),
        (("formula",), None, "/formula"),
        (("formula",), PROFILE, "/formula"),
        (("formula",), "formula/bar-to-foo@1", "/formula"),
        (("formula",), "catalog:demo/formula/bar-to-foo@2", None),
        (("implementation",), ..., "/implementation"),
        (("implementation",), STYLESHEET, "/implementation"),
        (("implementation",), "implementation/bar-to-foo-direct", "/implementation"),
        (("profile",), {"id": PROFILE, "manifest": "base.toml"}, "/profile"),
        (
            ("overlay",),
            {"overlay_id": "x", "base_profile_id": PROFILE, "sha256": "0" * 64},
            "/overlay",
        ),
        (("records",), "catalog:demo/format/foo@1", "/records"),
        (("records", 0), "relative", "/records/0"),
        (("records", 0), FORMULA, "/records/0"),
        (("records",), [first, first], "/records/1"),
        (("records",), [first, DIRECT], None),
        (("resource_refs",), [], "/resource_refs"),
        (("resource_refs", "stylesheet"), PROFILE, "/resource_refs/stylesheet"),
        (("resource_refs", ""), STYLESHEET, "/resource_refs/"),
        (("resource_refs", "unused"), STYLESHEET, None),
        (("steps",), ..., "/steps"),
        (("steps",), [], "/steps"),
        (("steps",), {T_DIRECT: [T_DIRECT]}, pointer("/steps", T_DIRECT)),
        (("steps", DIRECT), T_DIRECT, pointer("/steps", DIRECT)),
        (("steps", DIRECT), [], pointer("/steps", DIRECT)),
        (("steps", DIRECT, 0), PROFILE, pointer("/steps", DIRECT) + "/0"),
        (("unknown",), None, "/unknown"),
    ]
    for path, value, expected in cases:
        changed_text = modified(text, path, value)
        if expected is None:
            # Well formed on the wire; only verification consults the catalog.
            assert CatalogLock.from_json(changed_text)
            continue
        with pytest.raises(CatalogLockError) as caught:
            CatalogLock.from_json(changed_text)
        assert caught.value.pointer == expected, (path, caught.value.pointer)
        assert caught.value.message
    # Round trips: an unsorted array or object is re-emitted canonically.
    shuffled = modified(
        modified(text, ("records",), list(reversed(document["records"]))),
        ("resource_refs",),
        {"stylesheet": STYLESHEET},
    )
    assert CatalogLock.from_json(shuffled).to_json() == text


def test_a_tampered_selector_no_longer_matches_the_locked_records():
    catalog = fixture_catalog()
    implementation = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    for value in (None, EXTERNAL):
        tampered = CatalogLock.from_json(
            modified(implementation.to_json(), ("implementation",), value)
        )
        with pytest.raises(CatalogLockError) as caught:
            tampered.verify(catalog)
        assert caught.value.pointer == "/records"
        assert "which the lock does not record" in caught.value.message


def test_v2_lock_update_preserves_the_selection_and_its_version(tmp_path):
    catalog = fixture_catalog()
    store = store_at(tmp_path / "store")
    views = catalog.fetch(FULL_RESOURCES, store, policy_for(catalog, store))
    full = CatalogLock.create(catalog, FORMULA)
    direct = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    text = full.to_json()
    with pytest.raises(ValueError, match="keeps the locked selection"):
        full.update(catalog, overlay=v1_overlay())
    with pytest.raises(ValueError, match="needs the current resolution of the resource"):
        full.update(catalog)
    with pytest.raises(ValueError, match="is not locked"):
        direct.update(catalog, resources=views)
    direct_views = [view for view in views if str(view.record_id) in DIRECT_RESOURCES]
    kept = direct.update(catalog, resources=direct_views)
    assert kept.lock == direct and kept.changes == ()
    unchanged = full.update(catalog, resources=views)
    assert isinstance(unchanged, LockUpdate)
    assert unchanged.lock == full and unchanged.changes == ()
    with pytest.raises(FrozenInstanceError):
        unchanged.changes = ()
    # A contributor edit reaches the full lock only.
    key = source("contributor-a.toml")
    edited = CONTRIBUTOR_A + "# edited\n"
    moved = changed_catalog(**{"contributor-a.toml": edited})
    at = pointer(pointer("/manifests", key), "sha256")
    with pytest.raises(CatalogLockError) as caught:
        full.verify(moved)
    assert caught.value.pointer == at
    update = full.update(moved, resources=views)
    assert update.changes == (
        LockChange(
            at,
            "changed",
            sha256(CONTRIBUTOR_A.encode()).hexdigest(),
            sha256(edited.encode()).hexdigest(),
        ),
    )
    assert update.lock.verify(moved) == ()
    updated = json.loads(update.lock.to_json())
    assert (updated["lock_version"], updated["formula"], updated["implementation"]) == (
        2,
        FORMULA,
        None,
    )
    assert full.to_json() == text
    # The same edit is unrelated to the implementation lock.
    assert direct.verify(moved) == ()
    kept = direct.update(moved, resources=direct_views)
    assert kept.lock == direct and kept.changes == ()
    with pytest.raises(TypeError, match="catalog"):
        full.update(object())
    with pytest.raises(TypeError, match="overlay"):
        full.update(catalog, overlay=1)


def test_v2_lock_resolve_reads_only_locked_resources_offline(tmp_path):
    catalog = fixture_catalog()
    store = store_at(tmp_path / "store")
    policy = policy_for(catalog, store)
    full = CatalogLock.create(catalog, FORMULA)
    direct = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    with pytest.raises(ValueError, match=r"the lock holds 4 resource\(s\)"):
        full.resolve(catalog)
    with pytest.raises(ValueError, match=r"the lock holds 2 resource\(s\)"):
        direct.resolve(catalog)
    resolved = full.resolve(catalog, policy=policy)
    assert isinstance(resolved, LockedResolution)
    assert resolved.profile is None and resolved.overlay is None
    assert resolved.formula == resolve_formula(catalog, FORMULA)
    assert resolved.implementation is None
    assert [str(view.record_id) for view in resolved.resources] == FULL_RESOURCES
    for view in resolved.resources:
        assert sha256(view.read_bytes()).hexdigest() == catalog.get(view.record_id).sha256
    assert resolved.aliases == {}
    selected = direct.resolve(catalog, policy=policy)
    assert selected.implementation is catalog.get(DIRECT)
    assert [str(view.record_id) for view in selected.resources] == DIRECT_RESOURCES
    with pytest.raises(ValueError, match=r"policy\.catalog is not the catalog"):
        direct.resolve(catalog, policy=policy_for(fixture_catalog(), store))
    with pytest.raises(TypeError, match="policy"):
        direct.resolve(catalog, policy=object())
    with pytest.raises(FrozenInstanceError):
        resolved.formula = None
    with pytest.raises(TypeError, match="LockedResolution"):
        LockedResolution()
    with pytest.raises(TypeError, match="LockUpdate"):
        LockUpdate()


def test_lock_records_resource_views_and_remote_origins(tmp_path):
    catalog = build((source("base.toml"), BASE), (source("remote.toml"), REMOTE))
    lock = CatalogLock.create(catalog, REMOTE_FORMULA)
    text = lock.to_json()
    document = json.loads(text)
    at = pointer("/resources", REMOTE_ID)
    assert document["resources"][REMOTE_ID] == {
        "archive_entry": None,
        "member_sha256": None,
        "origins": [],
        "path": None,
        "sha256": sha256(REMOTE_CSS).hexdigest(),
        "url": ROOT,
    }
    assert document["records"] == sorted(
        [BAR, FOO, PROVIDER, T_DIRECT, ref("implementation", "bar-to-foo-remote")]
    )
    assert document["resource_refs"] == {"style": REMOTE_ID}
    # The implementation's transform names the base stylesheet in its settings.
    assert list(document["resources"]) == [REMOTE_ID, STYLESHEET]
    with pytest.raises(ResourceUnavailable, match="not in the verified cache"):
        lock.resolve(catalog, policy=policy_for(catalog, store_at(tmp_path / "empty")))
    store = store_at(tmp_path / "store")
    redirected = FakeTransport(
        {
            ROOT: response(ROOT, b"", status=302, headers={"Location": FINAL}),
            FINAL: response(FINAL, REMOTE_CSS),
        }
    )
    on_demand = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(transport=redirected, resolver=Resolver()),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
    )
    view, stylesheet = catalog.fetch([REMOTE_ID, STYLESHEET], store, on_demand)
    change = LockChange(f"{at}/origins", "changed", "[]", f'[["{ROOT}","{FINAL}"]]')
    assert lock.verify(catalog, resources=[view]) == (change,)
    updated = lock.update(catalog, resources=[view, stylesheet])
    assert updated.changes == (change,)
    assert json.loads(updated.lock.to_json())["resources"][REMOTE_ID]["origins"] == [[ROOT, FINAL]]
    assert lock.to_json() == text
    offline = policy_for(catalog, store)
    first = lock.resolve(catalog, policy=offline)
    assert [(str(item.record_id), item.read_bytes()) for item in first.resources] == [
        (REMOTE_ID, REMOTE_CSS),
        (STYLESHEET, (FIXTURES / "bar-to-foo.xsl").read_bytes()),
    ]
    assert lock.resolve(catalog, policy=offline) == first
    assert redirected.requests == [ROOT, FINAL]
    with pytest.raises(CatalogConflict, match="verified against"):
        CatalogLock.create(
            catalog, REMOTE_FORMULA, resources=[v1_view_with(view, source_digest=OTHER_SHA)]
        )
    with pytest.raises(CatalogDefinitionError, match="requires a resource record"):
        CatalogLock.create(
            catalog,
            REMOTE_FORMULA,
            resources=[v1_view_with(view, record_id=CatalogId.parse(BAR))],
        )
    foreign = catalog.fetch([BAR_XSD], store, offline)[0]
    with pytest.raises(ValueError, match="is not part of"):
        CatalogLock.create(catalog, REMOTE_FORMULA, resources=[foreign])
    with pytest.raises(KeyError, match="resource/bar-xsd"):
        lock.verify(catalog, resources=[foreign])
    with pytest.raises(ValueError, match="is not locked"):
        lock.update(catalog, resources=[view, stylesheet, foreign])


@pytest.mark.parametrize("edited_source", ["formula.toml", "implementation.toml"])
def test_v2_review_lock_pins_split_selection_manifests(edited_source):
    start = FORMULA_TABLE.index("[formulas.bar-to-foo]")
    texts = {
        "base.toml": HEAD + FORMULA_TABLE[:start],
        "formula.toml": FORMULA_TABLE[start:],
        "implementation.toml": IMPLEMENTATION_TABLE,
    }
    if edited_source == "implementation.toml":
        texts["base.toml"] += texts.pop("formula.toml")
    catalog = build(*texts.items())
    lock = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    assert lock.verify(catalog) == ()
    assert set(json.loads(lock.to_json())["manifests"]) == set(texts)
    target = (
        "Turns a validated bar document into a foo document."
        if edited_source == "formula.toml"
        else "One direct conversion through the demo provider."
    )
    texts[edited_source] = changed(texts[edited_source], target, "Edited selection.")
    assert_stale(
        CatalogLock.from_json(lock.to_json()),
        build(*texts.items()),
        pointer(pointer("/manifests", edited_source), "sha256"),
        edited_source,
    )


def test_v2_review_closure_follows_nested_formula_content():
    renderer = RENDERER_MANIFEST.replace(
        'guarantees = ["keeps-layout"]\n\n[implementations.',
        'guarantees = ["keeps-layout"]\nrequirements = ["requirement/renderer-shared@1"]\n'
        '\n[formulas.foo-html-to-foo.resources]\nasset = "resource/a-template@1"\n\n[implementations.',
    )
    renderer += PARENT_OWN.replace("parent-own", "renderer-shared")
    catalog = build(
        (source("base.toml"), BASE),
        (source("contributor-a.toml"), CONTRIBUTOR_A),
        ("renderer.toml", renderer),
        ("parent.toml", PARENT.removeprefix(FOO_HTML_FORMAT)),
    )
    lock = CatalogLock.create(catalog, FORMULA, implementation=COMPOSED)
    doc = json.loads(lock.to_json())
    assert set(doc["resources"]) == {A_TEMPLATE, BAR_XSD, STYLESHEET}
    assert ref("requirement", "renderer-shared") in doc["records"]
    assert B_DATA not in doc["records"]
    assert CatalogLock.from_json(lock.to_json()).verify(catalog) == ()


def test_v2_review_closure_includes_profile_validation_and_transform_dependencies():
    base = BASE.replace(
        'requirements = ["requirement/bar-data@1"]',
        "requirements = []",
    ).replace(
        '{ id = "check-bar", kind = "validate", schema = "schema/bar-schema@1" },\n'
        '  { id = "bind-bar", kind = "bind", from = "check-bar", name = "bar" },',
        '{ id = "validation", kind = "group", actions = ['
        '{ id = "check-bar", kind = "validate", schema = "schema/bar-schema@1" }, '
        '{ id = "bind-bar", kind = "bind", from = "check-bar", name = "bar" }] },',
    )
    catalog = changed_catalog(**{"base.toml": base})
    lock = CatalogLock.create(catalog, FORMULA, implementation=STYLED)
    doc = json.loads(lock.to_json())
    assert BAR_XSD in doc["resources"]
    assert {PROVIDER, FOO_HTML, ref("schema", "bar-schema")} <= set(doc["records"])
    assert CatalogLock.from_json(lock.to_json()).verify(catalog) == ()


def test_v2_review_closure_follows_profile_transform_references():
    profile_tail = '  { id = "bind-bar", kind = "bind", from = "check-bar", name = "bar" },'
    base = changed(
        BASE,
        profile_tail,
        profile_tail
        + '\n  { id = "convert-bar", kind = "transform", transform = "transform/b-bar-to-foo@1" },',
    )
    catalog = changed_catalog(**{"base.toml": base})
    lock = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    doc = json.loads(lock.to_json())
    assert T_B in doc["records"] and EXTERNAL not in doc["records"]
    assert CatalogLock.from_json(lock.to_json()).verify(catalog) == ()
    invalid = changed(base, 'transform = "transform/b-bar-to-foo@1"', 'transform = "format/foo@1"')
    with pytest.raises(CatalogDefinitionError, match="action 'convert-bar' needs a transform"):
        CatalogLock.create(
            changed_catalog(**{"base.toml": invalid}), FORMULA, implementation=DIRECT
        )


def test_v2_review_bundle_targets_lock_declared_content_without_reinserting_selection():
    base = BUNDLED.replace(
        'formula = "formula/other-formula@1"', 'formula = "formula/bar-to-foo@1"'
    )
    catalog = build(("base.toml", base))
    lock = CatalogLock.create(catalog, FORMULA)
    assert FORMULA not in json.loads(lock.to_json())["records"]
    assert CatalogLock.from_json(lock.to_json()).verify(catalog) == ()


def test_v2_review_deleted_resource_refs_stale_the_lock():
    catalog = fixture_catalog()
    lock = CatalogLock.create(catalog, FORMULA, implementation=DIRECT)
    with pytest.raises(CatalogLockError) as caught:
        CatalogLock.from_json(modified(lock.to_json(), ("resource_refs",), ...))
    assert caught.value.pointer == "/resource_refs"
    tampered = CatalogLock.from_json(modified(lock.to_json(), ("resource_refs",), {}))
    assert_stale(tampered, catalog, "/resource_refs/stylesheet", "stylesheet")
    added = CatalogLock.from_json(modified(lock.to_json(), ("resource_refs", "extra"), STYLESHEET))
    assert_stale(added, catalog, "/resource_refs/extra", "no longer names the resource 'extra'")


def test_v2_review_swapping_configured_step_aliases_stales_same_record_set():
    extra = chain("ordered", [("bar-xml", "bar-xml"), ("bar-xml", "bar-xml"), ("bar-xml", "foo")])
    extra = extra.replace(
        '"transform/ordered-0@1", "transform/ordered-1@1"', '"transform/first", "transform/second"'
    )
    aliases = [ref("transform", name).removesuffix("@1") for name in ("first", "second")]
    targets = [ref("transform", name) for name in ("ordered-0", "ordered-1")]

    def catalog(order):
        return build(
            ("base.toml", BASE),
            ("ordered.toml", extra),
            settings=CatalogSettings(aliases=dict(zip(aliases, order, strict=True))),
        )

    before, after = catalog(targets), catalog(reversed(targets))
    implementation = ref("implementation", "ordered")
    lock = CatalogLock.from_json(
        CatalogLock.create(before, FORMULA, implementation=implementation).to_json()
    )
    assert lock.verify(before) == ()
    reordered = CatalogLock.create(after, FORMULA, implementation=implementation)
    assert json.loads(lock.to_json())["records"] == json.loads(reordered.to_json())["records"]
    doc = json.loads(lock.to_json())
    assert doc["steps"] == {implementation: [*targets, ref("transform", "ordered-2")]}
    assert_stale(lock, after, "/steps", "resolved step order")
    tampered = CatalogLock.from_json(modified(lock.to_json(), ("steps",), {}))
    assert_stale(tampered, before, "/steps", "resolved step order")


def test_v2_review_nested_bindings_are_checked_against_own_formula():
    renderer = RENDERER_MANIFEST.replace(
        'capability = "render"', 'capability = "render"\nrequired_bindings = ["bar"]'
    )
    catalog = build(("base.toml", BASE), ("parent.toml", PARENT), ("renderer.toml", renderer))
    for selected in (RENDERER_FORMULA, FORMULA):
        with pytest.raises(CatalogDefinitionError, match="requires the binding 'bar'") as caught:
            resolve_formula(catalog, selected)
        assert RENDERER_FORMULA in str(caught.value)
        assert caught.value.path == ("steps", 0)


@pytest.mark.parametrize(
    ("mode", "diagnostic"),
    [
        ('{ transport = "in-process" }', "duplicates the transport"),
        (
            '{ transport = "cli", requirements = ["requirement/renderer-python@1"] }',
            "duplicates the requirement",
        ),
    ],
)
def test_v2_review_grandchild_mode_and_requirement_duplicates(mode, diagnostic):
    wrapper = """
[implementations.wrapped-renderer]
revision = "1"
formula = "formula/foo-html-to-foo@1"
steps = ["implementation/foo-html-renderer@1"]
guarantees = ["keeps-layout"]
"""
    parent = PARENT.replace(
        "implementation/foo-html-renderer@1", "implementation/wrapped-renderer@1"
    )
    catalog = build(
        ("base.toml", BASE),
        ("parent.toml", parent + f"modes = [{mode}]\n"),
        ("renderer.toml", RENDERER_MANIFEST + wrapper),
    )
    with pytest.raises(CatalogDefinitionError, match=diagnostic) as caught:
        resolve_formula(catalog, FORMULA)
    assert RENDERER in str(caught.value)


def test_v2_review_data_requirement_checks_configured_resource_target():
    base = BASE.replace(
        'requires = { resource = "resource/bar-xsd@1" }',
        'requires = { resource = "resource/schema-data" }',
    )
    missing = ref("resource", "missing")
    catalog = build(
        ("base.toml", base),
        settings=CatalogSettings(aliases={"catalog:demo/resource/schema-data": missing}),
    )
    with pytest.raises(CatalogDefinitionError, match="resource/missing") as caught:
        resolve_formula(catalog, FORMULA)
    assert "CatalogSettings.aliases" in caught.value.message


def test_v2_review_update_drops_former_resource_and_supports_empty_closure(tmp_path):
    alias = "catalog:demo/resource/stylesheet"
    settings = CatalogSettings(aliases={alias: STYLESHEET})
    before = build(("base.toml", BASE), settings=settings)
    lock = CatalogLock.create(before, FORMULA, implementation=DIRECT, aliases=[alias])
    store = store_at(tmp_path / "store")
    named = 'stylesheet = "resource/stylesheet@1"\n'
    # A stylesheet the selected transform still names in its settings stays locked.
    unnamed = build(("base.toml", BASE.replace(named, "")), settings=settings)
    views = unnamed.fetch([BAR_XSD, STYLESHEET], store, policy_for(unnamed, store))
    kept = lock.update(unnamed, resources=views).lock
    document = json.loads(kept.to_json())
    assert set(document["resources"]) == {BAR_XSD, STYLESHEET}
    assert (document["aliases"], document["resource_refs"]) == ({alias: STYLESHEET}, {})
    assert kept.verify(unnamed) == ()
    # Once nothing names it, update drops the resource and its alias.
    smaller = BASE.replace(named, "").replace(
        'settings = { stylesheet = "resource/stylesheet@1" }\n', ""
    )
    after = build(("base.toml", smaller))
    view = after.fetch([BAR_XSD], store, policy_for(after, store))[0]
    updated = lock.update(after, resources=(view,)).lock
    assert set(json.loads(updated.to_json())["resources"]) == {BAR_XSD}
    assert json.loads(updated.to_json())["aliases"] == {}
    assert updated.verify(after) == ()
    empty = build(("base.toml", BASE), ("extra.toml", UNRELATED))
    formula = ref("formula", "other-formula")
    empty_lock = CatalogLock.create(empty, formula)
    assert json.loads(empty_lock.to_json())["resources"] == {}
    assert empty_lock.update(empty).lock == empty_lock


def test_v2_review_shared_step_references_are_resolved_once(monkeypatch):
    second = DIAMOND[DIAMOND.index("[implementations.bar-to-foo-diamond]") :].replace(
        "bar-to-foo-diamond",
        "bar-to-foo-diamond-second",
    )
    catalog = build(("base.toml", BASE), ("diamond.toml", DIAMOND + second))
    hits = Counter()
    get = Catalog.get

    def count_step(self, ref):
        if isinstance(ref, CatalogRef) and ref.kind is CatalogKind.TRANSFORM:
            hits[ref.name] += 1
        return get(self, ref)

    monkeypatch.setattr(Catalog, "get", count_step)
    resolve_formula(catalog, FORMULA)
    assert hits["copy-foo"] == 1


@pytest.mark.parametrize("kind", ["formula", "implementation", "requirement"])
@pytest.mark.parametrize("side", ["key", "target"])
@pytest.mark.parametrize("surface", ["lock", "manifest"])
def test_v2_review_v1_aliases_keep_old_kind_errors(kind, side, surface):
    key = f"{kind if side == 'key' else 'profile'}/alias"
    target = f"{kind}/record@1"
    body = f'\n[aliases]\n"{key}" = "{target}"\n'
    if surface == "manifest":
        with pytest.raises(CatalogDefinitionError, match=f"invalid kind at position 0: '{kind}'"):
            read(ENVELOPE.replace("version = 2", "version = 1") + body)
    else:
        legacy = json.loads(v1_fixture_text())
        legacy["aliases"] = {f"catalog:demo/{key}": f"catalog:demo/{target}"}
        with pytest.raises(CatalogLockError, match=f"invalid kind at position 13: '{kind}'"):
            CatalogLock.from_json(json.dumps(legacy))


def test_v2_review_aliases_to_new_kinds_round_trip():
    base = BASE + ALIASES + '"implementation/direct" = "implementation/bar-to-foo-direct@1"\n'
    catalog = build(("base.toml", base))
    aliases = {
        "catalog:demo/formula/bar-to-foo": FORMULA,
        "catalog:demo/implementation/direct": DIRECT,
        "catalog:demo/requirement/direct-python": DIRECT_PYTHON,
    }
    lock = CatalogLock.create(catalog, FORMULA, implementation=DIRECT, aliases=tuple(aliases))
    assert json.loads(lock.to_json())["aliases"] == aliases
    assert CatalogLock.from_json(lock.to_json()).verify(catalog) == ()
    with pytest.raises(CatalogLockError, match="invalid kind at position 13: 'formula'"):
        CatalogLock.create(catalog, PROFILE, aliases=tuple(aliases))
