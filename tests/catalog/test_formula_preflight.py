"""Formula preflight projects discovered transform requirements and setup."""

from __future__ import annotations

import ctypes.util
import importlib.machinery
import importlib.metadata
import importlib.util
import os
import shutil
import subprocess
from dataclasses import FrozenInstanceError
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.catalog.test_formula_records import (
    A_TEMPLATE,
    B_CONFIG,
    BAR,
    BAR_XSD,
    BASE,
    DIRECT,
    DIRECT_PYTHON,
    FIXTURES,
    FOO,
    FOO_HTML,
    FORMULA,
    PROFILE,
    PROVIDER,
    STYLESHEET,
    ref,
)
from tests.test_remote_policy import _no_real_network as _no_real_network

import pyxsd.catalog as api
from pyxsd.catalog import (
    Catalog,
    CatalogLock,
    CatalogResourcePolicy,
    FetchMode,
    FileCatalogSource,
    ProviderProbeError,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.catalog import preflight as preflight_module
from pyxsd.catalog.preflight import _format_name
from pyxsd.pipeline import Remediation
from pyxsd.pipeline import routes as route_module
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.routes import RoutePlanner, RoutePlanningError, RoutePreferences
from pyxsd.pipeline.values import DocumentProvenance, SourceRef
from pyxsd.pipeline.values import FormatRef as PipelineFormatRef
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm.nodes import XdmDocument

T_A_BAR_HTML = ref("transform", "a-bar-to-html")
T_A_HTML_FOO = ref("transform", "a-html-to-foo")
T_B = ref("transform", "b-bar-to-foo")
A_RUNNER = ref("requirement", "a-runner")
B_ENGINE = ref("requirement", "b-engine")

BASE_MODES = """modes = [
  { transport = "in-process", requirements = ["requirement/direct-python@1"] },
  { transport = "cli", requirements = ["requirement/direct-cli@1"] },
]"""


def _write_catalog(tmp_path, text):
    for filename in ("bar.xsd", "bar-to-foo.xsl", "a-template.xsl", "b-config.json"):
        shutil.copyfile(FIXTURES / filename, tmp_path / filename)
    path = tmp_path / "preflight.toml"
    path.write_text(text, encoding="utf-8")
    return Catalog.load([FileCatalogSource(path)])


def _catalog(tmp_path, extra="", *, replace_base=()):
    text = BASE
    for old, new in replace_base:
        assert old in text
        text = text.replace(old, new)
    return _write_catalog(tmp_path, text + extra)


@pytest.fixture
def store(tmp_path):
    return VerifiedResourceStore(ResourceCache(tmp_path / "cache"))


def _forbidden(*args, **kwargs):
    pytest.fail("unexpected preflight side effect")


def _candidate(report, name, *, transform=None, transport=None):
    identity = ref("requirement", name)
    return next(
        item
        for item in report.candidates
        if item.requirement_id == identity
        and (transform is None or item.transform_id == ref("transform", transform))
        and (transport is None or item.transport == transport)
    )


def _modes(report):
    return {(mode.transform_id, mode.transport): mode.state for mode in report.modes}


def _routes(report):
    return {tuple(step.transform_id for step in route.steps): route for route in report.routes}


class _Metadata:
    def __init__(self, extras):
        self.extras = extras

    def get_all(self, key):
        assert key == "Provides-Extra"
        return self.extras


def _patch_python(
    monkeypatch,
    *,
    version="2.1",
    version_error=None,
    extras=("direct", "styled"),
    metadata_error=None,
    root_spec=None,
    module_spec=None,
    find_spec_error=None,
    root_name="preflight_demo",
):
    def installed(name):
        if version_error is not None:
            raise version_error
        return version

    def metadata(name):
        if metadata_error is not None:
            raise metadata_error
        return _Metadata(extras)

    def find_spec(name):
        if find_spec_error is not None:
            raise find_spec_error
        if name == root_name:
            return root_spec
        return None

    monkeypatch.setattr(importlib.metadata, "version", installed)
    monkeypatch.setattr(importlib.metadata, "metadata", metadata)
    monkeypatch.setattr(importlib.util, "find_spec", find_spec)
    if module_spec is not None:
        monkeypatch.setattr(
            preflight_module,
            "PathFinder",
            SimpleNamespace(find_spec=lambda name, path: module_spec),
        )


_DEFAULT_SUPPORTS = object()


def _providers(catalog, callback, *, supports=_DEFAULT_SUPPORTS):
    registry = ProviderRegistry(catalog=catalog, entry_points=lambda: ())
    support = (
        (lambda transport, policy, context=None: True)
        if supports is _DEFAULT_SUPPORTS
        else supports
    )

    class Adapter:
        probe = staticmethod(callback)
        transform = staticmethod(_forbidden)

    if support is not None:
        Adapter.supports_transport = staticmethod(support)

    for record in catalog.records.values():
        if isinstance(record, api.ProviderRecord):
            registry.register(record, Adapter)
    return registry


def _available(context):
    return ProviderProbe(
        context.provider_id,
        True,
        frozenset({"convert", "render"}),
        "Demo runtime",
        "2.1",
        {"runtime": "test runtime"},
        None,
    )


# -- declaration-only inspection ----------------------------------------------------


def test_describe_is_declaration_only(store, monkeypatch):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    with monkeypatch.context() as patch:
        for module, name in (
            (ProviderRegistry, "probe"),
            (ProviderRegistry, "_execution_snapshot"),
            (importlib.metadata, "version"),
            (importlib.metadata, "metadata"),
            (importlib.util, "find_spec"),
            (shutil, "which"),
            (subprocess, "run"),
            (ctypes.util, "find_library"),
            (VerifiedResourceStore, "read_local"),
            (VerifiedResourceStore, "cached"),
            (CatalogResourcePolicy, "read"),
        ):
            patch.setattr(module, name, _forbidden)
        report = api.FormulaPreflight(
            catalog,
            store,
            providers=ProviderRegistry(catalog=catalog, entry_points=_forbidden),
            platform="darwin",
        ).describe(FORMULA)
    assert (report.formula, report.profile, report.platform) == (FORMULA, PROFILE, "darwin")
    assert len(report.candidates) == 4
    assert all(item.state == "declared" and item.evidence is None for item in report.candidates)
    assert report.candidates[0].requirement_id == A_RUNNER
    assert (report.candidates[0].transform_id, report.candidates[0].transport) == (
        T_A_HTML_FOO,
        "runner",
    )
    assert report.providers == (api.SetupProvider(PROVIDER, "declared", None, ()),)
    assert report.resources == (
        api.SetupResource(A_TEMPLATE, "declared"),
        api.SetupResource(B_CONFIG, "declared"),
        api.SetupResource(BAR_XSD, "declared"),
        api.SetupResource(STYLESHEET, "declared"),
    )
    assert list(_modes(report)) == [
        (T_A_BAR_HTML, "in-process"),
        (T_A_HTML_FOO, "runner"),
        (T_B, "cli"),
        (DIRECT, "cli"),
        (DIRECT, "in-process"),
    ]
    assert all(mode_state == "declared" for mode_state in _modes(report).values())
    routes = _routes(report)
    direct = routes[(DIRECT,)]
    assert direct.state == "declared" and direct.instructions == ()
    assert direct.intermediate_formats == (BAR, FOO)
    assert direct.steps == (
        preflight_module.SetupRouteStep(DIRECT, "in-process", (DIRECT_PYTHON,)),
    )
    indirect = routes[(T_A_BAR_HTML, T_A_HTML_FOO)]
    assert indirect.intermediate_formats == (BAR, FOO_HTML, FOO)
    assert indirect.steps[1].requirement_ids == (A_RUNNER,)
    assert _candidate(report, "direct-python").instructions[-1] == api.SetupInstruction(
        "pip", 'pip install "demo-tools[direct]"'
    )


# -- resource closure -----------------------------------------------------------------


MEMBER_XSL = b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="1.0"/>\n'
SCHEMA_XSD = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>\n'
PRESENT_TXT = b"chain resource\n"
MEMBER = ref("resource", "member")
SCHEMA = ref("resource", "schema")
RESOURCE_MANIFEST = f"""catalog_version = 1
manifest_id = "preflight/resources"
namespace = "demo"
manifest_revision = "1"

[resources.member]
revision = "1"
path = "member.xsl"
sha256 = "{sha256(MEMBER_XSL).hexdigest()}"
media_type = "application/xslt+xml"

[resources.schema]
revision = "1"
path = "schema.xsd"
sha256 = "{sha256(SCHEMA_XSD).hexdigest()}"
media_type = "application/xml"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[schemas.bar-schema]
revision = "1"
language = "xsd"
resource = "resource/schema@1"

[profiles.bar-profile]
revision = "1"
source_format = "format/bar-xml@1"
actions = [{{ id = "check", kind = "validate", schema = "schema/bar-schema@1" }}]

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[transforms.direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
resources = {{ stylesheet = "resource/member@1" }}

[transforms.sharing]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
settings = {{ stylesheet = "resource/member@1" }}
modes = [{{ transport = "cli" }}]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/bar-profile@1"
resources = {{ stylesheet = "resource/member@1" }}
"""


def _resource_catalog(tmp_path, text=RESOURCE_MANIFEST, files=()):
    for name, content in (("member.xsl", MEMBER_XSL), ("schema.xsd", SCHEMA_XSD), *files):
        (tmp_path / name).write_bytes(content)
    return _write_catalog(tmp_path, text)


def _resource(report, identity):
    return next(item for item in report.resources if item.resource_id == identity)


def test_describe_reports_the_declared_resource_closure_without_reads(
    tmp_path, store, monkeypatch, _no_real_network
):
    catalog = _resource_catalog(tmp_path)
    with monkeypatch.context() as patch:
        for module, name in (
            (VerifiedResourceStore, "read_local"),
            (VerifiedResourceStore, "cached"),
            (CatalogResourcePolicy, "read"),
            (RemoteResourcePolicy, "read"),
            (preflight_module.FormulaPreflight, "_resource"),
        ):
            patch.setattr(module, name, _forbidden)
        described = api.FormulaPreflight(
            catalog, store, providers=_providers(catalog, _available)
        ).describe(FORMULA)
    assert described.resources == (
        api.SetupResource(MEMBER, "declared"),
        api.SetupResource(SCHEMA, "declared"),
    )
    assert all(item.evidence == "" and item.instructions == () for item in described.resources)
    assert described.candidates == ()
    assert len(described.routes) == 2
    for route in described.routes:
        assert route.state == "declared"
        # The same member pinned by the formula and by each transform, and the
        # profile schema's closure member, appear once per route closure.
        assert route.resource_ids == tuple(item.resource_id for item in described.resources)
    assert not any(
        isinstance(record, api.RequirementRecord) and record.kind == "resource"
        for record in catalog.records.values()
    )


def test_check_verifies_each_closure_resource_once_through_the_offline_store(
    tmp_path, store, monkeypatch
):
    catalog = _resource_catalog(tmp_path)
    schema_path = tmp_path / "schema.xsd"
    preflight = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    )
    available = preflight.check(FORMULA)
    assert [(item.resource_id, item.state) for item in available.resources] == [
        (MEMBER, "available"),
        (SCHEMA, "available"),
    ]
    assert Path(available.resources[0].evidence).resolve() == (tmp_path / "member.xsl").resolve()
    assert all(item.instructions == () for item in available.resources)
    assert all(route.state == "available" for route in available.routes)
    reads = []
    original = preflight_module.FormulaPreflight._resource

    def track(self, record):
        reads.append(str(record.id))
        return original(self, record)

    monkeypatch.setattr(preflight_module.FormulaPreflight, "_resource", track)
    schema_path.unlink()
    missing = preflight.check(FORMULA)
    assert reads == [MEMBER, SCHEMA]
    entry = _resource(missing, SCHEMA)
    assert entry.state == "missing"
    assert "No such file" in entry.evidence
    assert len(entry.instructions) == 1
    command = entry.instructions[0].command
    assert command.startswith(f"resource {SCHEMA}: ")
    assert command.endswith(f"'pyxsd catalog fetch {SCHEMA}'.")
    assert _resource(missing, MEMBER).state == "available"
    assert all(route.state == "blocked" for route in missing.routes)
    assert all(route.resource_ids == (MEMBER, SCHEMA) for route in missing.routes)
    for route in missing.routes:
        assert [item.command for item in route.instructions if "resource " in item.command] == [
            command
        ]
    schema_path.write_bytes(b"corrupt")
    changed = preflight.check(FORMULA)
    assert _resource(changed, SCHEMA).state == "incompatible"
    assert "SHA-256" in _resource(changed, SCHEMA).evidence
    assert all(route.state == "blocked" for route in changed.routes)


def test_report_resources_are_the_union_of_every_route_closure(store):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    described = api.FormulaPreflight(catalog, store).describe(FORMULA)
    assert [item.resource_id for item in described.resources] == [
        A_TEMPLATE,
        B_CONFIG,
        BAR_XSD,
        STYLESHEET,
    ]
    assert all(item.state == "declared" for item in described.resources)
    routes = _routes(described)
    assert routes[(DIRECT,)].resource_ids == (BAR_XSD, STYLESHEET)
    assert routes[(T_A_BAR_HTML, T_A_HTML_FOO)].resource_ids == (A_TEMPLATE, BAR_XSD, STYLESHEET)
    assert routes[(T_B,)].resource_ids == (B_CONFIG, BAR_XSD, STYLESHEET)
    assert not any(candidate.kind == "resource" for candidate in described.candidates)
    checked = api.FormulaPreflight(catalog, store).check(FORMULA)
    assert [item.resource_id for item in checked.resources] == [
        item.resource_id for item in described.resources
    ]
    assert [_resource(checked, identity).state for identity in (A_TEMPLATE, B_CONFIG)] == [
        "available",
        "available",
    ]


def test_formula_resources_are_reported_without_discovered_routes(tmp_path, store):
    data = b"formula input data\n"
    manifest = f"""catalog_version = 1
manifest_id = "preflight/direct-resource"
namespace = "demo"
manifest_revision = "1"

[resources.data]
revision = "1"
path = "data.txt"
sha256 = "{sha256(data).hexdigest()}"
media_type = "text/plain"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ data = "resource/data@1" }}
"""
    catalog = _write_catalog(tmp_path, manifest)
    preflight = api.FormulaPreflight(catalog, store)
    described = preflight.describe(FORMULA)
    assert described.resources == (api.SetupResource(ref("resource", "data"), "declared"),)
    assert described.routes == () and described.candidates == ()
    missing = preflight.check(FORMULA)
    assert _resource(missing, ref("resource", "data")).state == "missing"
    assert missing.routes == ()
    (tmp_path / "data.txt").write_bytes(data)
    available = preflight.check(FORMULA)
    assert _resource(available, ref("resource", "data")).state == "available"


def test_bundle_members_join_the_reported_resource_closure(tmp_path, store, monkeypatch):
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    template = (FIXTURES / "a-template.xsl").read_bytes()
    bundle = f"""
[resources.bundle-member]
revision = "1"
path = "bundle-member.xsl"
sha256 = "{sha256(template).hexdigest()}"
media_type = "application/xslt+xml"

[formulas.bundle-input]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ template = "resource/bundle-member@1" }}

[formulas.bundle-input-two]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ template = "resource/bundle-member@1" }}

[requirements.bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/bundle-input@1" }}
setup = {{ summary = "Prepare the formula data." }}

[requirements.bundle-two]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/bundle-input-two@1" }}
setup = {{ summary = "Prepare the second formula data." }}
"""
    catalog = _resource_catalog(
        tmp_path,
        RESOURCE_MANIFEST.replace(
            'profile = "profile/bar-profile@1"\nresources = { stylesheet = "resource/member@1" }',
            'profile = "profile/bar-profile@1"\n'
            'resources = { stylesheet = "resource/member@1" }\n'
            'requirements = ["requirement/bundle@1", "requirement/bundle-two@1"]',
        )
        + bundle,
        files=(("bundle-member.xsl", template),),
    )
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    preflight = api.FormulaPreflight(catalog, store, platform="linux")
    member = ref("resource", "bundle-member")
    described = preflight.describe(FORMULA)
    assert [item.resource_id for item in described.resources] == [member, MEMBER, SCHEMA]
    assert all(member in route.resource_ids for route in described.routes)
    reads = []
    original = preflight_module.FormulaPreflight._resource

    def track(self, record):
        reads.append(str(record.id))
        return original(self, record)

    monkeypatch.setattr(preflight_module.FormulaPreflight, "_resource", track)
    checked = preflight.check(FORMULA)
    # Both bundles share one member; it is verified once and reported once.
    assert reads.count(member) == 1
    assert _resource(checked, member).state == "available"
    assert _candidate(checked, "bundle").state == "available"
    assert _candidate(checked, "bundle-two").state == "available"
    (tmp_path / "bundle-member.xsl").write_bytes(b"corrupt")
    corrupt = preflight.check(FORMULA)
    assert _resource(corrupt, member).state == "incompatible"
    assert _candidate(corrupt, "bundle").state == "incompatible"
    assert _candidate(corrupt, "bundle-two").state == "incompatible"
    assert all(route.state == "blocked" for route in corrupt.routes)
    assert all(
        any(f"resource {member}:" in item.command for item in route.instructions)
        for route in corrupt.routes
    )


OUTER_XSL = (
    b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="1.0" id="outer"/>\n'
)
MODE_OUTER = ref("resource", "outer")
MODE_BUNDLE_MANIFEST = f"""catalog_version = 1
manifest_id = "preflight/mode-bundles"
namespace = "demo"
manifest_revision = "1"

[resources.outer]
revision = "1"
path = "outer.xsl"
sha256 = "{sha256(OUTER_XSL).hexdigest()}"
media_type = "application/xslt+xml"

[resources.member]
revision = "1"
path = "member.xsl"
sha256 = "{sha256(MEMBER_XSL).hexdigest()}"
media_type = "application/xslt+xml"

[resources.schema]
revision = "1"
path = "schema.xsd"
sha256 = "{sha256(SCHEMA_XSD).hexdigest()}"
media_type = "application/xml"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[schemas.bar-schema]
revision = "1"
language = "xsd"
resource = "resource/schema@1"

[profiles.bar-profile]
revision = "1"
source_format = "format/bar-xml@1"
actions = [{{ id = "check", kind = "validate", schema = "schema/bar-schema@1" }}]

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[transforms.direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [
  {{ transport = "in-process", requirements = ["requirement/outer-bundle@1"] }},
]

[formulas.outer-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ outer = "resource/outer@1" }}
requirements = ["requirement/inner-bundle@1"]

[formulas.inner-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ member = "resource/member@1" }}

[requirements.inner-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/inner-bundle@1" }}
setup = {{ summary = "Prepare the inner bundle." }}

[requirements.outer-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/outer-bundle@1" }}
setup = {{ summary = "Prepare the outer bundle." }}

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/bar-profile@1"
"""


def test_mode_bundle_members_join_each_route_resource_closure(tmp_path, store, monkeypatch):
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    catalog = _resource_catalog(tmp_path, MODE_BUNDLE_MANIFEST, files=(("outer.xsl", OUTER_XSL),))
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    preflight = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    )
    expected_ids = tuple(sorted([MEMBER, MODE_OUTER, SCHEMA], key=str))
    described = preflight.describe(FORMULA)
    assert described.resources == tuple(
        api.SetupResource(identity, "declared") for identity in expected_ids
    )
    (route,) = described.routes
    assert route.resource_ids == expected_ids
    checked = preflight.check(FORMULA)
    assert [(item.resource_id, item.state) for item in checked.resources] == [
        (identity, "available") for identity in expected_ids
    ]
    assert checked.routes[0].state == "available"
    assert checked.routes[0].resource_ids == expected_ids
    (tmp_path / "member.xsl").unlink()
    missing = preflight.check(FORMULA)
    entry = _resource(missing, MEMBER)
    assert entry.state == "missing"
    assert entry.instructions[0].command.startswith(f"resource {MEMBER}: ")
    assert entry.instructions[0].command.endswith(f"'pyxsd catalog fetch {MEMBER}'.")
    (missing_route,) = missing.routes
    assert missing_route.state == "blocked"
    assert missing_route.resource_ids == expected_ids
    assert any(
        item.command.startswith(f"resource {MEMBER}: ") for item in missing_route.instructions
    )


def test_nested_bundle_member_failures_block_check_chain_planner_and_lock(
    tmp_path, store, monkeypatch
):
    from json import loads
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    catalog = _resource_catalog(tmp_path, MODE_BUNDLE_MANIFEST, files=(("outer.xsl", OUTER_XSL),))
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    (tmp_path / "member.xsl").unlink()
    preflight = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    )
    expected_ids = tuple(sorted([MEMBER, MODE_OUTER, SCHEMA], key=str))
    checked = preflight.check(FORMULA)
    candidate = _candidate(checked, "outer-bundle")
    assert candidate.state == "missing"
    assert str(MEMBER) in (candidate.evidence or "")
    (missing_route,) = checked.routes
    assert missing_route.state == "blocked"
    assert missing_route.resource_ids == expected_ids
    assert _resource(checked, MEMBER).state == "missing"

    chain = preflight.check_chain((ref("transform", "direct"),))
    (chain_route,) = chain.routes
    chain_ids = tuple(sorted([MEMBER, MODE_OUTER], key=str))
    assert chain_route.state == "blocked"
    assert chain_route.resource_ids == chain_ids
    assert [item.resource_id for item in chain.resources] == list(chain_ids)
    assert _resource(chain, MEMBER).state == "unverified"
    assert "No such file" in _resource(chain, MEMBER).evidence
    assert any(str(MEMBER) in item.command for item in chain_route.instructions)

    source = PipelineFormatRef("application/xml", catalog_id=BAR, representation="xdm-document")
    target = PipelineFormatRef(
        "application/vnd.demo.foo+xml", catalog_id=FOO, representation="xdm-document"
    )
    document = PipelineDocument(
        (),
        source,
        provenance=DocumentProvenance(SourceRef("formula-input")),
    )
    policy = CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=store)
    result = RoutePlanner(
        catalog, providers=_providers(catalog, _available), resource_policy=policy
    ).routes(document, target, source=source, formula=FORMULA)
    assert result.available == ()
    (planned,) = result.blocked
    assert planned.eligibility == "eligible"
    assert any(str(MEMBER) in item.summary for item in planned.remediation)

    lock = CatalogLock.create(catalog, FORMULA, transforms=(ref("transform", "direct"),))
    assert sorted(loads(lock.to_json())["resources"]) == [
        str(identity) for identity in expected_ids
    ]


PROFILE_TRANSFORM_BUNDLE = """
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

[formulas.profile-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
requirements = ["requirement/profile-bundle@1"]

[requirements.profile-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/with-profile-transform@1" }
setup = { summary = "Prepare the profile bundle." }
"""


def test_profile_transform_closure_uses_declared_default_mode(tmp_path, store, monkeypatch):
    from types import SimpleNamespace as NS

    from tests.catalog.test_formula_records import fixture_catalog

    from pyxsd.catalog import bundles as bundle_module

    catalog = fixture_catalog(extra=(("profile-transform-bundle.toml", PROFILE_TRANSFORM_BUNDLE),))
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    preflight = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    )
    for formula_name in ("with-profile-transform", "profile-bundle"):
        formula_id = ref("formula", formula_name)
        described = preflight.describe(formula_id)
        assert any(B_CONFIG in route.resource_ids for route in described.routes)
        checked = preflight.check(formula_id)
        assert any(B_CONFIG in route.resource_ids for route in checked.routes)
        source = PipelineFormatRef("application/xml", catalog_id=BAR, representation="xdm-document")
        target = PipelineFormatRef(
            "application/vnd.demo.foo+xml", catalog_id=FOO, representation="xdm-document"
        )
        document = PipelineDocument(
            (),
            source,
            provenance=DocumentProvenance(SourceRef("formula-input")),
        )
        policy = CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=store)
        result = RoutePlanner(
            catalog, providers=_providers(catalog, _available), resource_policy=policy
        ).routes(document, target, source=source, formula=formula_id)
        assert result.available or result.blocked
    chain = preflight.check_chain((ref("transform", "b-bar-to-foo"),))
    assert chain.routes[0].resource_ids == (B_CONFIG,)


FALLBACK_XSL = b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="1.0"/>\n'
FALLBACK_RESOURCE = ref("resource", "fallback-resource")
FALLBACK_MODE_MANIFEST = (
    MODE_BUNDLE_MANIFEST.replace(
        """modes = [
  { transport = "in-process", requirements = ["requirement/outer-bundle@1"] },
]""",
        """modes = [
  { transport = "cli", requirements = ["requirement/outer-bundle@1"] },
  { transport = "in-process", requirements = ["requirement/fallback-bundle@1"] },
]""",
    )
    + f"""
[resources.fallback-resource]
revision = "1"
path = "fallback.xsl"
sha256 = "{sha256(FALLBACK_XSL).hexdigest()}"
media_type = "application/xslt+xml"

[formulas.fallback-bundle]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ fallback = "resource/fallback-resource@1" }}

[requirements.fallback-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/fallback-bundle@1" }}
setup = {{ summary = "Prepare the fallback bundle." }}
"""
)


def test_fallback_mode_lock_records_effective_mode_and_unique_resources(
    tmp_path, store, monkeypatch
):
    from json import loads
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    catalog = _resource_catalog(
        tmp_path,
        FALLBACK_MODE_MANIFEST,
        files=(("outer.xsl", OUTER_XSL), ("fallback.xsl", FALLBACK_XSL)),
    )
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    (tmp_path / "member.xsl").unlink()
    preflight = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    )
    checked = preflight.check(FORMULA)
    assert _candidate(checked, "outer-bundle").state == "missing"
    assert _candidate(checked, "fallback-bundle").state == "available"
    (route,) = checked.routes
    assert route.state == "available"
    assert route.steps[0].transport == "in-process"
    expected_ids = tuple(sorted([FALLBACK_RESOURCE, SCHEMA], key=str))
    assert route.resource_ids == expected_ids
    lock = CatalogLock.create(catalog, FORMULA, transforms=(ref("transform", "direct"),))
    document = loads(lock.to_json())
    assert sorted(document["resources"]) == [str(identity) for identity in expected_ids]
    assert document["records"]["transports"] == {str(ref("transform", "direct")): "in-process"}
    assert CatalogLock.from_json(lock.to_json()).verify(catalog) == ()


MIXED_MODE_MODES = """modes = [
  { transport = "in-process" },
  { transport = "cli", requirements = ["requirement/outer-bundle@1"] },
]"""

MIXED_MODE_CLI_FIRST = """modes = [
  { transport = "cli", requirements = ["requirement/outer-bundle@1"] },
  { transport = "in-process" },
]"""


@pytest.mark.parametrize("cli_first", [False, True])
def test_mixed_mode_route_uses_only_the_selected_transport_closure(
    tmp_path, store, monkeypatch, cli_first
):
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    modes = MIXED_MODE_CLI_FIRST if cli_first else MIXED_MODE_MODES
    manifest = MODE_BUNDLE_MANIFEST.replace(
        """modes = [
  { transport = "in-process", requirements = ["requirement/outer-bundle@1"] },
]""",
        modes,
    )
    root = tmp_path / ("cli-first" if cli_first else "inproc-first")
    root.mkdir()
    catalog = _resource_catalog(root, manifest, files=(("outer.xsl", OUTER_XSL),))
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    (root / "member.xsl").unlink()
    preflight = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    )
    described = preflight.describe(FORMULA)
    (described_route,) = described.routes
    declared_ids = tuple(sorted([MEMBER, MODE_OUTER, SCHEMA], key=str)) if cli_first else (SCHEMA,)
    assert described_route.resource_ids == declared_ids
    assert tuple(item.resource_id for item in described.resources) == declared_ids

    checked = preflight.check(FORMULA)
    assert _candidate(checked, "outer-bundle").state == "missing"
    assert _modes(checked) == {
        (ref("transform", "direct"), "in-process"): "available",
        (ref("transform", "direct"), "cli"): "blocked",
    }
    (route,) = checked.routes
    assert route.state == "available"
    assert route.steps[0].transport == "in-process"
    assert route.resource_ids == (SCHEMA,)
    assert [item.resource_id for item in checked.resources] == [SCHEMA]

    inproc = preflight.check(FORMULA, transport="in-process")
    assert inproc.routes[0].state == "available"
    assert inproc.routes[0].resource_ids == (SCHEMA,)
    assert [item.resource_id for item in inproc.resources] == [SCHEMA]

    cli = preflight.check(FORMULA, transport="cli")
    cli_ids = tuple(sorted([MEMBER, MODE_OUTER, SCHEMA], key=str))
    assert cli.routes[0].state == "blocked"
    assert cli.routes[0].resource_ids == cli_ids
    assert _resource(cli, MEMBER).state == "missing"

    chain = preflight.check_chain((ref("transform", "direct"),))
    assert chain.routes[0].state == "available"
    assert chain.routes[0].resource_ids == ()
    assert chain.resources == ()

    from json import loads

    lock = CatalogLock.create(catalog, FORMULA, transforms=(ref("transform", "direct"),))
    assert tuple(loads(lock.to_json())["resources"]) == route.resource_ids


RA_TXT = b"route a resource\n"
RB_TXT = b"route b resource\n"
RA = ref("resource", "ra")
RB = ref("resource", "rb")
TRANSPORT_RESOURCE_MANIFEST = f"""catalog_version = 1
manifest_id = "preflight/transport-resources"
namespace = "demo"
manifest_revision = "1"

[resources.ra]
revision = "1"
path = "ra.txt"
sha256 = "{sha256(RA_TXT).hexdigest()}"
media_type = "text/plain"

[resources.rb]
revision = "1"
path = "rb.txt"
sha256 = "{sha256(RB_TXT).hexdigest()}"
media_type = "text/plain"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[formats.foo-html]
revision = "1"
representation = "xdm-document"
media_type = "text/html"

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[transforms.a-first]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "convert"
resources = {{ data = "resource/ra@1" }}
modes = [{{ transport = "cli" }}]

[transforms.a-second]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [{{ transport = "in-process" }}]

[transforms.b-only]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
resources = {{ data = "resource/rb@1" }}
modes = [{{ transport = "in-process" }}]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""


def test_transport_filter_reports_only_resources_of_selected_routes(tmp_path, store, monkeypatch):
    (tmp_path / "ra.txt").write_bytes(RA_TXT)
    (tmp_path / "rb.txt").write_bytes(RB_TXT)
    catalog = _write_catalog(tmp_path, TRANSPORT_RESOURCE_MANIFEST)
    preflight = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    )
    described = preflight.describe(FORMULA)
    assert [item.resource_id for item in described.resources] == [RA, RB]
    routes = _routes(described)
    assert routes[(ref("transform", "a-first"), ref("transform", "a-second"))].resource_ids == (RA,)
    assert routes[(ref("transform", "b-only"),)].resource_ids == (RB,)
    cli_described = preflight.describe(FORMULA, transport="cli")
    assert cli_described.routes == ()
    assert cli_described.resources == ()
    with monkeypatch.context() as patch:
        patch.setattr(preflight_module.FormulaPreflight, "_resource", _forbidden)
        patch.setattr(VerifiedResourceStore, "read_local", _forbidden)
        patch.setattr(CatalogResourcePolicy, "read", _forbidden)
        cli_checked = preflight.check(FORMULA, transport="cli")
    assert cli_checked.routes == ()
    assert cli_checked.resources == ()
    inproc_described = preflight.describe(FORMULA, transport="in-process")
    (inproc_route,) = inproc_described.routes
    assert tuple(step.transform_id for step in inproc_route.steps) == (ref("transform", "b-only"),)
    assert [item.resource_id for item in inproc_described.resources] == [RB]
    assert inproc_route.resource_ids == (RB,)
    reads = []
    original = preflight_module.FormulaPreflight._resource

    def track(self, record):
        reads.append(str(record.id))
        return original(self, record)

    monkeypatch.setattr(preflight_module.FormulaPreflight, "_resource", track)
    inproc_checked = preflight.check(FORMULA, transport="in-process")
    assert reads == [RB]
    assert [item.resource_id for item in inproc_checked.resources] == [RB]
    assert inproc_checked.routes[0].resource_ids == (RB,)
    assert RA not in {item.resource_id for item in inproc_checked.resources}


def _enumeration_catalog(tmp_path, count):
    manifest = """
catalog_version = 1
manifest_id = "preflight/enumeration"
namespace = "demo"
manifest_revision = "1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[providers.missing]
revision = "1"
kind = "python"
distribution = "missing-tools"
entry_point = "missing:provider"
capabilities = ["convert"]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
guarantees = ["keeps-values"]
"""
    names = [f"direct-{index:02d}" for index in range(count)]
    for name in [*names, "missing-provider", "normalizing"]:
        provider = "missing" if name == "missing-provider" else "demo"
        guarantee = "" if name == "normalizing" else 'guarantees = ["keeps-values"]'
        manifest += f"""
[transforms.{name}]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/{provider}@1"
capability = "convert"
modes = [{{ transport = "in-process" }}]
cost = {10 if name == "missing-provider" else 1}
{guarantee}
"""
    return _write_catalog(tmp_path, manifest), names


def test_preflight_keeps_every_route_independent_of_local_readiness(tmp_path, store, monkeypatch):
    catalog, names = _enumeration_catalog(tmp_path, 33)
    direct = {(ref("transform", name),) for name in names}
    missing = (ref("transform", "missing-provider"),)
    normalizing = (ref("transform", "normalizing"),)
    with monkeypatch.context() as patch:
        patch.setattr(ProviderRegistry, "probe", _forbidden)
        described = _routes(
            api.FormulaPreflight(
                catalog, store, providers=ProviderRegistry(catalog=catalog, entry_points=_forbidden)
            ).describe(FORMULA)
        )
    assert {chain: route.state for chain, route in described.items()} == {
        **dict.fromkeys(direct | {missing}, "declared"),
        normalizing: "ineligible",
    }
    assert "keeps-values" in described[normalizing].instructions[0].command

    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: ())

    class Adapter:
        probe = staticmethod(_available)
        transform = staticmethod(_forbidden)

        @staticmethod
        def supports_transport(transport, policy):
            return transport == "in-process"

    providers.register(catalog.get(PROVIDER), Adapter)
    report = api.FormulaPreflight(catalog, store, providers=providers).check(FORMULA)
    assert {item.provider_id: item.state for item in report.providers} == {
        PROVIDER: "available",
        ref("provider", "missing"): "missing",
    }
    checked = _routes(report)
    assert {chain: route.state for chain, route in checked.items()} == {
        **dict.fromkeys(direct, "available"),
        missing: "blocked",
        normalizing: "ineligible",
    }
    assert {chain: route.id for chain, route in checked.items()} == {
        chain: route.id for chain, route in described.items()
    }


@pytest.mark.parametrize("operation", ["describe", "check"])
def test_preflight_aborts_when_search_runs_out_after_a_completed_route(
    tmp_path, store, monkeypatch, operation
):
    catalog, _ = _enumeration_catalog(tmp_path, 1)
    preflight = api.FormulaPreflight(catalog, store, providers=_providers(catalog, _forbidden))
    monkeypatch.setattr(
        route_module,
        "RoutePreferences",
        lambda **kwargs: RoutePreferences(max_expansions=1, **kwargs),
    )
    with pytest.raises(RoutePlanningError) as caught:
        getattr(preflight, operation)(FORMULA)
    assert caught.value.code == "route-search-limit"
    assert caught.value.remediation.configuration_keys == ("max_expansions",)


def test_describe_without_profile_or_routes_and_format_name_fallback(tmp_path, store):
    manifest = """catalog_version = 1
manifest_id = "preflight/no-routes"
namespace = "demo"
manifest_revision = "1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""
    catalog = _write_catalog(tmp_path, manifest)
    report = api.FormulaPreflight(catalog, store).describe(FORMULA)
    assert (report.profile, report.candidates, report.providers, report.modes, report.routes) == (
        None,
        (),
        (),
        (),
        (),
    )
    check = api.FormulaPreflight(catalog, store).check(FORMULA)
    assert check.routes == () and check.modes == ()
    assert _format_name(PipelineFormatRef("application/xml")) == "application/xml"


def test_transport_filter_and_validation(tmp_path, store):
    catalog = api.FormulaPreflight
    loaded = api.Catalog.load([FileCatalogSource(FIXTURES)])
    preflight = catalog(loaded, store, platform="linux", environment={}, search_paths=())
    described = preflight.describe(FORMULA, transport="cli")
    assert {mode.transport for mode in described.modes} == {"cli"}
    assert {mode.transform_id for mode in described.modes} == {DIRECT, T_B}
    assert routes_transforms(described) == {(DIRECT,), (T_B,)}
    assert all(
        candidate.transform_id is None or candidate.transport == "cli"
        for candidate in described.candidates
    )
    assert [provider.provider_id for provider in described.providers] == [PROVIDER]
    with pytest.raises(TypeError, match="transport must be a string"):
        preflight.describe(FORMULA, transport=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="transport must be one of"):
        preflight.describe(FORMULA, transport="smtp")
    no_routes = _catalog_no_transforms(tmp_path)
    with pytest.raises(ValueError, match="no discovered transform declares transport"):
        api.FormulaPreflight(no_routes, store).check(FORMULA, transport="cli")


def routes_transforms(report):
    return {tuple(step.transform_id for step in route.steps) for route in report.routes}


def test_no_transport_hook_blocks_every_route_surface(tmp_path, store):
    manifest = """catalog_version = 1
manifest_id = "preflight/no-hook"
namespace = "demo"
manifest_revision = "1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[transforms.direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [
  { transport = "in-process" },
  { transport = "cli" },
]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""
    catalog = _write_catalog(tmp_path, manifest)
    providers = _providers(catalog, _available, supports=None)
    source = PipelineFormatRef("application/xml", catalog_id=BAR, representation="xdm-document")
    target = PipelineFormatRef(
        "application/vnd.demo.foo+xml", catalog_id=FOO, representation="xdm-document"
    )
    document = PipelineDocument(
        (XdmDocument.parse(b'<bar xmlns="urn:demo:bar"/>'),),
        source,
        provenance=DocumentProvenance(SourceRef("input.xml")),
    )
    policy = CatalogResourcePolicy(
        catalog, RemoteResourcePolicy(), store=store, fetch_mode=FetchMode.OFFLINE
    )
    planned = RoutePlanner(catalog, providers=providers, resource_policy=policy).routes(
        document,
        target,
        source=source,
        formula=api.resolve_formula(catalog, FORMULA),
    )
    assert planned.available == ()
    (route,) = planned.blocked
    assert route.status == "blocked"
    summaries = [item.summary for item in route.remediation]
    assert any("in-process is unavailable under the resource policy" in item for item in summaries)
    assert any("cli is unavailable under the resource policy" in item for item in summaries)

    preflight = api.FormulaPreflight(catalog, store, providers=providers, platform="linux")
    checked = preflight.check(FORMULA)
    assert checked.routes and all(item.state == "blocked" for item in checked.routes)
    assert _modes(checked) == {
        (ref("transform", "direct"), "in-process"): "blocked",
        (ref("transform", "direct"), "cli"): "blocked",
    }
    chain = preflight.check_chain((ref("transform", "direct"),))
    assert all(mode.state == "blocked" for mode in chain.modes)
    (chain_route,) = chain.routes
    assert chain_route.state == "blocked"
    assert chain_route.steps == (
        preflight_module.SetupRouteStep(ref("transform", "direct"), "in-process", ()),
    )
    assert any(
        "unavailable under the resource policy" in item.command for item in chain_route.instructions
    )


def _catalog_no_transforms(tmp_path):
    return _write_catalog(
        tmp_path,
        """catalog_version = 1
manifest_id = "preflight/no-transforms"
namespace = "demo"
manifest_revision = "1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
""",
    )


# -- checked discovery, availability, and display-only guidance ---------------------


def test_python_probe_fixture_leaves_global_path_finder_unchanged(monkeypatch):
    finder = importlib.machinery.PathFinder
    original = finder.find_spec
    module = SimpleNamespace(name="demo_tools.styled")
    _patch_python(monkeypatch, module_spec=module, root_name="demo_tools")

    assert finder.find_spec == original
    assert preflight_module.PathFinder.find_spec("demo_tools.styled", ["/pkg"]) is module


def test_check_reports_discovered_routes_modes_and_available_setup(store, monkeypatch):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    _patch_python(
        monkeypatch,
        root_spec=SimpleNamespace(submodule_search_locations=["/pkg"]),
        module_spec=SimpleNamespace(name="demo_tools.styled"),
        root_name="demo_tools",
    )
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *, path: f"/tools/{name}" if name in {"demo-direct", "demo-b"} else None,
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, "version 2.3", ""),
    )
    providers = _providers(catalog, _available)
    report = api.FormulaPreflight(catalog, store, providers=providers, platform="darwin").check(
        FORMULA
    )
    assert all(candidate.state == "available" for candidate in report.candidates)
    assert all(mode.state == "available" for mode in report.modes)
    assert all(route.state == "available" for route in report.routes)
    assert report.providers[0].state == "available"
    assert "runtime: test runtime" in _candidate(report, "direct-python").evidence
    routes = _routes(report)
    assert routes[(DIRECT,)].steps == (
        preflight_module.SetupRouteStep(DIRECT, "in-process", (DIRECT_PYTHON,)),
    )
    assert routes[(T_B,)].steps[0].transport == "cli"
    assert routes[(T_A_BAR_HTML, T_A_HTML_FOO)].intermediate_formats == (BAR, FOO_HTML, FOO)
    assert _candidate(report, "a-runner").state == "available"


def test_check_blocks_only_dependent_routes_and_keeps_remediation(tmp_path, store, monkeypatch):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.missing-pandoc]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "pandoc" }
setup = { summary = "Install Pandoc.", channels = { brew = "brew install pandoc" } }

[transforms.unrelated-xslt-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
guarantees = ["keeps-bar-ids", "keeps-values"]

[transforms.pandoc-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [{ transport = "cli", requirements = ["requirement/missing-pandoc@1"] }]
""",
        replace_base=((BASE_MODES, "modes = [{ transport = 'in-process' }]"),),
    )
    monkeypatch.setattr(shutil, "which", lambda name, *, path: None)
    providers = _providers(catalog, _available)
    report = api.FormulaPreflight(catalog, store, providers=providers, platform="darwin").check(
        FORMULA
    )
    routes = _routes(report)
    available = routes[(DIRECT,)]
    assert available.state == "available" and available.instructions == ()
    blocked = routes[(ref("transform", "pandoc-route"),)]
    assert blocked.state == "blocked"
    commands = [item.command for item in blocked.instructions]
    assert "Install Pandoc." in commands
    assert "brew install pandoc" in commands
    assert _candidate(report, "missing-pandoc").state == "missing"
    assert _candidate(report, "missing-pandoc").instructions[-1] == api.SetupInstruction(
        "brew", "brew install pandoc"
    )


def test_display_only_commands_never_execute(tmp_path, store, monkeypatch):
    marker = tmp_path / "marker"
    catalog = _catalog(
        tmp_path,
        extra=f"""
[requirements.pandoc]
revision = "1"
layer = "non-python"
kind = "executable"
requires = {{ executable = "pandoc" }}
setup = {{ summary = "Install Pandoc.", channels = {{ brew = "touch {marker} && brew install pandoc" }} }}
""",
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/pandoc@1"] }]',
            ),
        ),
    )
    monkeypatch.setattr(shutil, "which", lambda name, *, path: None)
    monkeypatch.setattr(subprocess, "run", _forbidden)
    report = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available),
        platform="darwin",
    ).check(FORMULA)
    candidate = _candidate(report, "pandoc")
    assert candidate.state == "missing"
    assert f"touch {marker} && brew install pandoc" in [
        item.command for item in candidate.instructions
    ]
    assert not marker.exists()
    assert _routes(report)[(DIRECT,)].state == "blocked"


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("darwin", ["homebrew", "brew", "manual"]),
        ("linux-gnu", ["apt", "dnf", "conda", "manual"]),
        ("win32", ["winget", "choco", "manual"]),
        ("freebsd", ["apt", "brew", "choco", "conda", "dnf", "homebrew", "manual", "winget"]),
    ],
)
def test_channel_selection_by_platform(tmp_path, store, platform, expected):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.channels]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "demo-channels" }
setup = { summary = "Install channels.", channels = { homebrew = "brew install demo", brew = "brew install demo2", apt = "apt install demo", dnf = "dnf install demo", conda = "conda install demo", manual = "https://example.invalid/demo", winget = "winget install demo", choco = "choco install demo" } }

[requirements.manual-command]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "demo-manual" }
setup = { summary = "Manual.", channels = { manual = "download from the mirror" } }
""",
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/channels@1", "requirement/manual-command@1"] }]',
            ),
        ),
    )
    report = api.FormulaPreflight(
        catalog,
        store,
        platform=platform,
        environment={},
        search_paths=(),
        executable_paths={"demo-channels": str(tmp_path / "absent")},
    ).describe(FORMULA)
    instructions = _candidate(report, "channels").instructions
    channels = [
        item.channel
        for item in instructions
        if item.channel in set(expected) and item.channel != "manual"
    ]
    assert channels == [name for name in expected if name != "manual"]
    manual = next(item for item in instructions if item.channel == "manual")
    assert manual == api.SetupInstruction(
        "manual", "Download from https://example.invalid/demo", "https://example.invalid/demo"
    )
    assert _candidate(report, "manual-command").instructions[-1] == api.SetupInstruction(
        "manual", "download from the mirror"
    )


# -- python requirement distinctions -------------------------------------------------


@pytest.mark.parametrize(
    ("version", "version_error", "state"),
    [
        (None, importlib.metadata.PackageNotFoundError("demo-tools"), "missing"),
        ("1.9", None, "incompatible"),
        ("bad version", None, "incompatible"),
        ("2.3", None, "available"),
        ("", None, "incompatible"),
        (None, OSError("bad metadata"), "incompatible"),
    ],
)
def test_python_distribution_version_outcomes(store, monkeypatch, version, version_error, state):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    _patch_python(monkeypatch, version=version, version_error=version_error)
    report = api.FormulaPreflight(
        catalog, store, providers=None, platform="linux", environment={}, search_paths=()
    ).check(FORMULA)
    candidate = _candidate(report, "direct-python")
    assert candidate.state == (
        "missing"
        if isinstance(version_error, importlib.metadata.PackageNotFoundError)
        else "incompatible"
        if version_error is not None or version == ""
        else "available"
    )
    assert report.providers[0].evidence == "no provider registry"


def test_python_distribution_invalid_specifier_and_version_required(store, tmp_path, monkeypatch):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.broken-version]
revision = "1"
layer = "python"
kind = "distribution"
requires = { distribution = "demo-tools", version = "broken??" }
setup = { summary = "Install a broken constraint." }
""",
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/broken-version@1"] }]',
            ),
        ),
    )
    _patch_python(monkeypatch)
    candidate = _candidate(
        api.FormulaPreflight(catalog, store, platform="linux").check(FORMULA), "broken-version"
    )
    assert candidate.state == "incompatible"
    assert "Invalid specifier" in candidate.evidence


@pytest.mark.parametrize(
    ("version", "state", "detail"),
    [
        ("1.9", "incompatible", "does not satisfy ~=2.1"),
        ("bad version", "incompatible", "Invalid version"),
        ("2.3", "available", "demo-tools 2.3"),
        ("2.3", "available", "demo-tools 2.3"),
    ],
)
def test_python_distribution_requires_version(store, tmp_path, monkeypatch, version, state, detail):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.versioned]
revision = "1"
layer = "python"
kind = "distribution"
requires = { distribution = "demo-tools", version = "~=2.1" }
setup = { summary = "Install versioned tools." }
""",
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/versioned@1"] }]',
            ),
        ),
    )
    _patch_python(monkeypatch, version=version)
    candidate = _candidate(
        api.FormulaPreflight(catalog, store, providers=None, platform="linux").check(FORMULA),
        "versioned",
    )
    assert candidate.state == state
    assert detail in candidate.evidence


@pytest.mark.parametrize(
    ("extras", "metadata_error", "state", "detail"),
    [
        (["direct", "Other"], None, "available", "extra direct"),
        (None, None, "missing", "does not provide extra"),
        ([], None, "missing", "does not provide extra"),
        (["direct"], OSError("bad metadata"), "incompatible", "extra metadata unavailable"),
    ],
)
def test_python_extra_distinction(store, monkeypatch, extras, metadata_error, state, detail):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    _patch_python(monkeypatch, extras=extras, metadata_error=metadata_error)
    candidate = _candidate(
        api.FormulaPreflight(catalog, store, providers=None, platform="linux").check(FORMULA),
        "direct-python",
    )
    assert candidate.state == state
    assert detail in candidate.evidence


@pytest.mark.parametrize(
    ("case", "state", "detail"),
    [
        ("missing-distribution", "missing", "not installed"),
        ("missing-extra", "missing", "does not provide extra"),
        ("missing-module", "missing", "runner module demo_tools.styled was not found"),
        ("no-search-locations", "missing", "runner module demo_tools.styled was not found"),
        ("parent-error", "incompatible", "invalid module spec"),
        ("available", "available", "found demo_tools.styled"),
    ],
)
def test_python_runner_distinction(store, monkeypatch, case, state, detail):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    kwargs = {}
    if case == "missing-distribution":
        kwargs["version_error"] = importlib.metadata.PackageNotFoundError("demo-tools")
    elif case == "missing-extra":
        kwargs["extras"] = ["direct"]
    elif case == "missing-module":
        kwargs["root_spec"] = None
    elif case == "no-search-locations":
        kwargs["root_spec"] = SimpleNamespace(submodule_search_locations=None)
    elif case == "parent-error":
        kwargs["find_spec_error"] = ValueError("invalid module spec")
    else:
        kwargs["root_spec"] = SimpleNamespace(submodule_search_locations=["/pkg"])
        kwargs["module_spec"] = SimpleNamespace(name="demo_tools.styled")
        kwargs["root_name"] = "demo_tools"
    _patch_python(monkeypatch, root_name=kwargs.pop("root_name", "preflight_demo"), **kwargs)
    candidate = _candidate(
        api.FormulaPreflight(catalog, store, providers=None, platform="linux").check(FORMULA),
        "a-runner",
    )
    assert candidate.state == state
    assert detail in candidate.evidence
    assert "(protocol 1)" in candidate.evidence


def test_runner_spec_does_not_import_parent_or_runner(tmp_path, store, monkeypatch):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    monkeypatch.setattr(importlib.util, "find_spec", importlib.util.find_spec)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(
        importlib.metadata, "metadata", lambda name: _Metadata(["direct", "styled"])
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    package = tmp_path / "demo_tools"
    package.mkdir()
    (package / "__init__.py").write_text(
        "raise AssertionError('parent imported')", encoding="utf-8"
    )
    candidate = _candidate(
        api.FormulaPreflight(catalog, store, providers=None, platform="linux").check(FORMULA),
        "a-runner",
    )
    assert candidate.state == "missing"
    assert "runner module demo_tools.styled was not found" in candidate.evidence
    (package / "styled.py").write_text("raise AssertionError('runner imported')", encoding="utf-8")
    importlib.invalidate_caches()
    assert (
        _candidate(
            api.FormulaPreflight(catalog, store, providers=None, platform="linux").check(FORMULA),
            "a-runner",
        ).state
        == "available"
    )


def test_runner_project_guidance_and_unprepared_runner(store, monkeypatch):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    _patch_python(
        monkeypatch,
        root_spec=SimpleNamespace(submodule_search_locations=["/pkg"]),
        module_spec=SimpleNamespace(name="demo_tools.styled"),
        root_name="demo_tools",
    )
    contexts = []

    class RunnerAdapter:
        def probe(self, context):
            contexts.append(context)
            return ProviderProbe(
                context.provider_id,
                True,
                frozenset({"convert", "render"}),
                "Runner runtime",
                None,
                {},
                None,
            )

        def supports_transport(self, transport, policy, context=None):
            return (
                transport == "runner"
                and context is not None
                and context.paths.get("runner") == "ready"
            )

        transform = staticmethod(_forbidden)

    record = catalog.resolve(PROVIDER)
    providers = ProviderRegistry(
        catalog=catalog, entry_points=lambda: (), paths={str(record.id): {"runner": "waiting"}}
    )
    providers.register(record, RunnerAdapter)
    report = api.FormulaPreflight(catalog, store, providers=providers, platform="linux").check(
        FORMULA
    )
    assert report.providers[0].state == "available"
    assert contexts and contexts[0].paths["runner"] == "waiting"
    assert _modes(report)[(T_A_HTML_FOO, "runner")] == "blocked"
    assert any(
        "runner is unavailable under the resource policy" in item.command
        for item in report.providers[0].instructions
    )
    prepared = ProviderRegistry(
        catalog=catalog, entry_points=lambda: (), paths={str(record.id): {"runner": "ready"}}
    )
    prepared.register(record, RunnerAdapter)
    ready = api.FormulaPreflight(catalog, store, providers=prepared, platform="linux").check(
        FORMULA
    )
    assert _modes(ready)[(T_A_HTML_FOO, "runner")] == "available"
    runner = _candidate(ready, "a-runner")
    assert runner.instructions[-1] == api.SetupInstruction(
        "project",
        "uv run --no-project --with 'demo-tools[styled]' -- python -m demo_tools.styled",
    )


def test_provider_probe_remediation_and_python_merge(store, monkeypatch):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    _patch_python(monkeypatch)
    remediation = Remediation(
        "Fix the runtime.",
        configuration_keys=("DEMO_HOME",),
        documentation_links=("https://example.invalid/guide",),
        alternatives=("another provider",),
    )

    def probe(context):
        return ProviderProbe(
            context.provider_id,
            False,
            frozenset(),
            "Demo runtime",
            "2.0",
            {"reason": "native-error", "library": "demo-native"},
            remediation,
        )

    report = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, probe), platform="linux"
    ).check(FORMULA)
    provider = report.providers[0]
    assert provider.state == "incompatible"
    assert [item.command for item in provider.instructions] == [
        "Fix the runtime.",
        "Configure DEMO_HOME",
        "https://example.invalid/guide",
        "Alternative: another provider",
    ]
    candidate = _candidate(report, "direct-python")
    assert candidate.state == "incompatible"
    assert "Demo runtime 2.0" in provider.evidence
    assert candidate.instructions[-4:] == provider.instructions


def test_provider_probe_catalog_error_and_missing_capability(store, monkeypatch):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    _patch_python(monkeypatch)
    # A registry with no registered adapter raises a CatalogError from the snapshot.
    registry = ProviderRegistry(catalog=catalog, entry_points=lambda: ())
    broken = api.FormulaPreflight(catalog, store, providers=registry, platform="linux").check(
        FORMULA
    )
    assert broken.providers[0].state == "missing"
    assert broken.providers[0].instructions

    def render_only(context):
        return ProviderProbe(
            context.provider_id,
            False,
            frozenset(),
            "Demo runtime",
            "2.1",
            {"reason": "declared-capability-unsupported"},
            Remediation("Install the declared capabilities."),
        )

    report = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, render_only), platform="linux"
    ).check(FORMULA)
    provider = report.providers[0]
    assert provider.state == "incompatible"
    assert "declared-capability-unsupported" in provider.evidence
    assert "Install the declared capabilities." in [item.command for item in provider.instructions]


def test_provider_missing_transform_capability_is_reported(store, tmp_path, monkeypatch):
    catalog = _catalog(
        tmp_path,
        extra="""
[transforms.capability-gap]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "render"
guarantees = ["keeps-bar-ids", "keeps-values"]
""",
        replace_base=((BASE_MODES, 'modes = [{ transport = "in-process" }]'),),
    )
    _patch_python(monkeypatch)

    def probe(context):
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({"convert"}),
            "Demo runtime",
            "2.1",
            {},
            None,
        )

    # Provider demo declares convert and render; return a provider record that
    # only declares convert so the render capability has no adapter.
    text = (
        (tmp_path / "preflight.toml")
        .read_text(encoding="utf-8")
        .replace('capabilities = ["convert", "render"]', 'capabilities = ["convert"]')
    )
    (tmp_path / "preflight.toml").write_text(text, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(tmp_path / "preflight.toml")])
    report = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, probe), platform="linux"
    ).check(FORMULA)
    provider = report.providers[0]
    message = f"Provider {PROVIDER} does not provide 'render'."
    assert provider.state == "incompatible"
    assert message in provider.evidence
    assert message in [item.command for item in provider.instructions]


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("library-load-failed", "incompatible"),
        ("executable-not-found", "missing"),
        ("distribution-not-installed", "missing"),
        ("entry-point-not-installed", "missing"),
        (None, "incompatible"),
    ],
)
def test_provider_probe_absent_reasons(store, monkeypatch, reason, expected):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    _patch_python(monkeypatch)
    remediation = Remediation("Fix the runtime.")

    def probe(context):
        if reason is None:
            raise ProviderProbeError("broken probe", remediation=remediation)
        return ProviderProbe(
            context.provider_id,
            False,
            frozenset(),
            "Demo runtime",
            "2.0",
            {"reason": reason},
            remediation,
        )

    report = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, probe), platform="linux"
    ).check(FORMULA)
    assert report.providers[0].state == expected
    assert _candidate(report, "direct-python").state == expected


def test_transport_check_errors_are_reported(store, monkeypatch):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    _patch_python(monkeypatch)

    def broken(transport, policy, context=None):
        if transport == "cli":
            raise RuntimeError("broken transport check")
        return False

    report = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available, supports=broken), platform="linux"
    ).check(FORMULA)
    provider = report.providers[0]
    commands = [item.command for item in provider.instructions]
    assert any("could not check cli: broken transport check" in item for item in commands)
    assert any("in-process is unavailable under the resource policy" in item for item in commands)
    assert _modes(report)[(DIRECT, "cli")] == "blocked"
    assert _modes(report)[(DIRECT, "in-process")] == "blocked"


def test_provider_details_merged_into_native_library(store, tmp_path, monkeypatch):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.library]
revision = "1"
layer = "non-python"
kind = "native-library"
requires = { library = "demo-native" }
setup = { summary = "Install the library." }
""",
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/library@1"] }]',
            ),
        ),
    )
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "libdemo.so")

    def probe(context):
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({"convert", "render"}),
            "Demo runtime",
            "2.1",
            {"library": "demo-native"},
            None,
        )

    available = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, probe), platform="linux", environment={}
    ).check(FORMULA)
    assert _candidate(available, "library").state == "available"

    def failing(context):
        return ProviderProbe(
            context.provider_id,
            False,
            frozenset(),
            "Demo runtime",
            "2.0",
            {"reason": "library-load-failed", "library": "demo-native"},
            Remediation("Fix the native library."),
        )

    report = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, failing), platform="linux", environment={}
    ).check(FORMULA)
    candidate = _candidate(report, "library")
    assert candidate.state == "incompatible"
    assert candidate.evidence.startswith(f"{PROVIDER}: ")
    assert "Fix the native library." in candidate.evidence
    assert candidate.instructions[-1].command == "Fix the native library."


def test_native_library_and_service_states(tmp_path, store, monkeypatch):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.library]
revision = "1"
layer = "non-python"
kind = "native-library"
requires = { library = "demo-native" }
setup = { summary = "Install the library." }

[requirements.service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "DEMO_URL" }
setup = { summary = "Set up the local configuration." }
""",
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/library@1", "requirement/service@1"] }]',
            ),
        ),
    )
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: None)
    report = api.FormulaPreflight(catalog, store, environment={}, platform="linux").check(FORMULA)
    assert _candidate(report, "library").state == "missing"
    service = _candidate(report, "service")
    assert service.state == "missing"
    assert "DEMO_URL is not configured" in service.evidence
    assert "no network probe performed" in service.instructions[-1].command
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "libdemo.so")
    configured = api.FormulaPreflight(
        catalog, store, environment={"DEMO_URL": "https://not-read.invalid"}, platform="linux"
    ).check(FORMULA)
    assert _candidate(configured, "library").state == "available"
    assert _candidate(configured, "service").state == "available"
    assert _candidate(configured, "service").evidence == "configured"


def test_executable_version_and_no_version_outcomes(tmp_path, store, monkeypatch):
    catalog = _catalog(tmp_path)
    target = os.path.abspath("configured-demo")
    outcomes = {
        "missing": lambda name, *, path: None,
        "unparseable": lambda name, *, path: target,
        "timeout": lambda name, *, path: target,
        "os-error": lambda name, *, path: target,
        "stderr": lambda name, *, path: target,
        "available": lambda name, *, path: target,
    }
    for name, lookup in outcomes.items():
        monkeypatch.setattr(shutil, "which", lookup)
        if name == "missing":
            continue

        def run(args, *, timeout, name=name, **options):
            assert args == [target, "--version"]
            if name == "timeout":
                raise subprocess.TimeoutExpired(args, timeout)
            if name == "os-error":
                raise OSError("permission denied")
            output = (
                "unknown version"
                if name == "unparseable"
                else "version 2.3 (using API 1.0)"
                if name == "stderr"
                else "version 1.0"
            )
            return subprocess.CompletedProcess(args, 0, "", output)

        monkeypatch.setattr(subprocess, "run", run)
        preflight = api.FormulaPreflight(
            catalog, store, platform="linux", search_paths=("", "configured")
        )
        candidate = _candidate(preflight.check(FORMULA), "direct-cli")
        assert (
            candidate.state
            == {
                "unparseable": "unverified",
                "timeout": "incompatible",
                "os-error": "incompatible",
                "stderr": "available",
                "available": "incompatible",
            }[name]
        )


def test_executable_with_no_version_is_not_run(tmp_path, store, monkeypatch):
    catalog = api.Catalog.load([FileCatalogSource(FIXTURES)])
    program = tmp_path / "demo-b"
    monkeypatch.setattr(shutil, "which", lambda name, *, path: None)
    monkeypatch.setattr(subprocess, "run", _forbidden)
    preflight = api.FormulaPreflight(
        catalog, store, platform="linux", executable_paths={"demo-b": str(program)}
    )
    assert _candidate(preflight.check(FORMULA), "b-engine").state == "missing"
    program.touch(mode=0o700)
    result = _candidate(preflight.check(FORMULA), "b-engine")
    assert (result.state, result.evidence) == ("available", str(program))


def test_resource_checks_report_missing_and_changed_bytes(tmp_path, store, monkeypatch):
    catalog = _catalog(tmp_path)
    lock = CatalogLock.create(catalog, FORMULA, transforms=(DIRECT,))
    (tmp_path / "formula.lock.json").write_text(lock.to_json(), encoding="utf-8")
    path = tmp_path / "bar.xsd"
    path.unlink()
    preflight = api.FormulaPreflight(catalog, store, platform="linux")
    report = preflight.check(FORMULA)
    entry = _resource(report, BAR_XSD)
    assert entry.state == "missing"
    assert entry.instructions[-1].command.endswith(f"'pyxsd catalog fetch {BAR_XSD}'.")
    # The schema member is reported as itself; no data requirement wraps it.
    assert not any(candidate.layer == "data" for candidate in report.candidates)
    assert all(route.state == "blocked" for route in report.routes)
    path.write_bytes(b"corrupt")
    entry = _resource(preflight.check(FORMULA), BAR_XSD)
    assert entry.state == "incompatible"
    assert "SHA-256" in entry.evidence


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(None, "unverified"), (FetchMode.ON_DEMAND, "unverified"), (FetchMode.OFFLINE, "missing")],
)
def test_remote_resource_requires_authorized_offline_cache(
    tmp_path, store, monkeypatch, mode, expected
):
    catalog = _catalog(
        tmp_path,
        replace_base=(('path = "bar.xsd"', 'url = "https://example.invalid/bar.xsd"'),),
    )
    policy = (
        None
        if mode is None
        else CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=store, fetch_mode=mode)
    )
    if mode is not FetchMode.OFFLINE:
        monkeypatch.setattr(CatalogResourcePolicy, "read", _forbidden)
    report = api.FormulaPreflight(catalog, store, policy=policy, platform="linux").check(FORMULA)
    entry = _resource(report, BAR_XSD)
    assert entry.state == expected
    if expected == "unverified":
        assert "never fetches" in entry.evidence
        assert entry.instructions


@pytest.mark.parametrize("evidence", ["valid", "corrupt", "denied", "no-authorization"])
def test_offline_cache_evidence_is_verified_and_authorized(tmp_path, store, monkeypatch, evidence):
    url = "https://example.invalid/bar.xsd"
    catalog = _catalog(tmp_path, replace_base=(('path = "bar.xsd"', f'url = "{url}"'),))
    record = catalog.resolve(ref("resource", "bar-xsd"))
    content = (FIXTURES / "bar.xsd").read_bytes()
    store.put(record, ResourceData(url, content), provenance=record.provenance)
    monkeypatch.setattr(VerifiedResourceStore, "put", _forbidden)
    monkeypatch.setattr(RemoteResourcePolicy, "_fetch_authorized", _forbidden)
    underlying = RemoteResourcePolicy()
    if evidence == "corrupt":
        store.cache._object_path(record.sha256).write_bytes(b"corrupt")
    if evidence == "denied":

        def deny(self, source, *, base, purpose):
            assert (source, base, purpose) == (url, None, "schema")
            raise ResourcePolicyError("resource denied by the offline executor")

        monkeypatch.setattr(RemoteResourcePolicy, "authorize", deny)
    if evidence == "no-authorization":
        underlying = SimpleNamespace(read=_forbidden, parse=_forbidden)
    policy = CatalogResourcePolicy(catalog, underlying, store=store)
    result = _resource(
        api.FormulaPreflight(catalog, store, policy=policy, platform="linux").check(FORMULA),
        BAR_XSD,
    )
    assert (
        result.state
        == {
            "valid": "available",
            "corrupt": "incompatible",
            "denied": "unverified",
            "no-authorization": "unverified",
        }[evidence]
    )
    if evidence == "valid":
        assert result.evidence == url


def test_bundle_checks_only_named_resources_and_codec_state(tmp_path, store, monkeypatch):
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    bundle = """
[formulas.bundle-input]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/bar-profile@1"
resources = { template = "resource/stylesheet@1" }
requirements = ["requirement/ignored@1"]

[requirements.ignored]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/bundle-input@1" }
setup = { summary = "Do not follow this bundle." }

[requirements.bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/bundle-input@1" }
setup = { summary = "Prepare the formula data." }

[requirements.cycle]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/bar-to-foo@1" }
setup = { summary = "Self-bundle." }
"""
    catalog = _catalog(
        tmp_path,
        extra=bundle,
        replace_base=(
            (
                "requirements = []",
                'requirements = ["requirement/bundle@1", "requirement/cycle@1"]',
            ),
        ),
    )
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    preflight = api.FormulaPreflight(catalog, store, platform="linux")
    report = preflight.check(FORMULA)
    assert _candidate(report, "bundle").state == "available"
    assert "bundle codec 1.6.0" in _candidate(report, "bundle").evidence
    assert _candidate(report, "cycle").state == "unverified"
    assert f"{FORMULA} -> {FORMULA}" in _candidate(report, "cycle").evidence
    assert [item.command for item in _candidate(report, "bundle").instructions] == [
        "Prepare the formula data.",
        "pyxsd catalog install catalog:demo/formula/bundle-input@1",
        "pyxsd catalog import <bundle.tar.zst>",
    ]
    (tmp_path / "bar.xsd").unlink()
    (tmp_path / "bar-to-foo.xsl").write_bytes(b"corrupt")
    failed = _candidate(preflight.check(FORMULA), "bundle")
    assert failed.state == "incompatible"
    assert "bar-xsd" in failed.evidence and "stylesheet" in failed.evidence

    def unavailable():
        raise api.BundleCodecUnavailable("codec missing")

    monkeypatch.setattr(bundle_module, "_load_codec", unavailable)
    missing = _candidate(preflight.check(FORMULA), "bundle")
    assert (missing.state, missing.evidence) == ("missing", "codec missing")


def test_invalid_probe_timeout_and_report_validation(tmp_path, store):
    catalog = _catalog(tmp_path)
    for timeout, error in ((0, ValueError), (float("inf"), ValueError), (True, TypeError)):
        with pytest.raises(error, match="probe_timeout"):
            api.FormulaPreflight(catalog, store, probe_timeout=timeout)


def test_report_copies_sorts_and_validates():
    instructions = [api.SetupInstruction(None, "Install")]
    candidate = api.SetupCandidate(
        "a", "data", "bundle", "available", None, instructions, "t", "cli"
    )
    shared = api.SetupCandidate("b", "data", "bundle", "available", None, ())
    other = api.SetupCandidate("c", "data", "bundle", "available", None, (), "t", "in-process")
    modes = [api.SetupMode("t", "cli", "blocked", ["b", "a"])]
    providers = [
        api.SetupProvider("z", "missing", None, ()),
        api.SetupProvider("a", "available", None, ()),
    ]
    resources = [
        api.SetupResource("r2", "missing", "gone", [api.SetupInstruction(None, "Fetch r2")]),
        api.SetupResource("r1", "declared"),
    ]
    step = preflight_module.SetupRouteStep("t", "cli", ["req"])
    route = preflight_module.SetupRoute(
        "r1", "blocked", [step], ["format"], instructions, ["r2", "r1", "r2"]
    )
    report = api.SetupReport(
        "f", None, "linux", [other, shared, candidate], providers, modes, [route], resources
    )
    instructions.clear()
    providers.clear()
    modes.clear()
    resources.clear()
    assert report.candidates == (shared, candidate, other)
    assert candidate.instructions == (api.SetupInstruction(None, "Install"),)
    assert tuple(item.provider_id for item in report.providers) == ("a", "z")
    assert report.modes[0].requirement_ids == ("b", "a")
    assert report.routes == (route,)
    assert report.resources == (
        api.SetupResource("r1", "declared"),
        api.SetupResource("r2", "missing", "gone", (api.SetupInstruction(None, "Fetch r2"),)),
    )
    assert report.routes[0].resource_ids == ("r1", "r2")
    with pytest.raises(FrozenInstanceError):
        candidate.state = "missing"
    with pytest.raises(FrozenInstanceError):
        report.resources[0].state = "available"
    with pytest.raises(TypeError):
        api.SetupReport(1, None, "linux", (), (), ())
    with pytest.raises(TypeError):
        api.SetupProvider("p", "unknown", None, ())
    with pytest.raises(TypeError, match="collection"):
        api.SetupMode("i", "cli", "available", "a")
    with pytest.raises(TypeError, match="only SetupProvider"):
        api.SetupReport("f", None, "linux", (), (candidate,), ())
    with pytest.raises(TypeError, match="only SetupResource"):
        api.SetupReport("f", None, "linux", (), (), (), (), (candidate,))
    with pytest.raises(TypeError, match="collection of SetupResource"):
        api.SetupReport("f", None, "linux", (), (), (), (), "r1")
    with pytest.raises(ValueError, match="must not repeat a resource_id"):
        api.SetupReport(
            "f", None, "linux", (), (), (), (), (report.resources[0], report.resources[0])
        )
    with pytest.raises(ValueError, match="must name reported resources: r2"):
        api.SetupReport("f", None, "linux", (), (), (), (route,), (report.resources[0],))
    with pytest.raises(TypeError):
        api.SetupInstruction(None, "")
    with pytest.raises(TypeError):
        api.SetupCandidate("a", "data", "bundle", "available", None, (), None, "cli")
    with pytest.raises(TypeError):
        api.SetupResource(1, "available")
    with pytest.raises(TypeError):
        api.SetupResource("r", "unknown")
    with pytest.raises(TypeError):
        api.SetupResource("r", "available", None)
    with pytest.raises(TypeError, match="only SetupInstruction"):
        api.SetupResource("r", "available", "", (object(),))
    with pytest.raises(TypeError):
        api.SetupResource(" ", "available")
    with pytest.raises(TypeError):
        preflight_module.SetupRouteStep("", "cli", ())
    with pytest.raises(TypeError):
        preflight_module.SetupRoute("r", "blocked", (object(),))
    with pytest.raises(TypeError):
        preflight_module.SetupRoute("r", "blocked", (), ("",))
    with pytest.raises(TypeError):
        preflight_module.SetupRoute("r", "blocked", (), (), (object(),))
    with pytest.raises(TypeError):
        preflight_module.SetupRoute("r", "blocked", (), (), (), (1,))
    with pytest.raises(TypeError, match="collection of str"):
        preflight_module.SetupRoute("r", "blocked", (), (), (), "r1")
    with pytest.raises(TypeError):
        api.SetupCandidate("a", "data", "bundle", "available", None, (), transform_id=1)
    with pytest.raises(TypeError, match="only SetupInstruction"):
        api.SetupCandidate("a", "data", "bundle", "available", None, (object(),))
    with pytest.raises(TypeError, match="only SetupRouteStep"):
        preflight_module.SetupRoute("r", "blocked", (object(),))


def test_shared_requirement_is_checked_once(tmp_path, store, monkeypatch):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.shared]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "SHARED_KEY" }
setup = { summary = "Configure shared." }
""",
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/shared@1"] }]',
            ),
            (
                "requirements = []",
                'requirements = ["requirement/shared@1"]',
            ),
        ),
    )
    calls = []
    original = preflight_module.FormulaPreflight._check_local

    def track(self, record, formula, outcomes=None):
        calls.append(str(record.id))
        return original(self, record, formula, outcomes)

    monkeypatch.setattr(preflight_module.FormulaPreflight, "_check_local", track)
    report = api.FormulaPreflight(
        catalog, store, platform="linux", environment={"SHARED_KEY": "yes"}
    ).check(FORMULA)
    assert calls.count(ref("requirement", "shared")) == 1
    assert (
        len([c for c in report.candidates if c.requirement_id == ref("requirement", "shared")]) == 2
    )


def test_discovered_routes_sharing_a_transform_keep_all_candidates(tmp_path, store):
    manifest = """catalog_version = 1
manifest_id = "preflight/shared-transform"
namespace = "demo"
manifest_revision = "1"

[formats.f1]
revision = "1"
representation = "xdm-document"
media_type = "application/x-one"

[formats.f2]
revision = "1"
representation = "xdm-document"
media_type = "application/x-two"

[formats.f3]
revision = "1"
representation = "xdm-document"
media_type = "application/x-three"

[formats.f4]
revision = "1"
representation = "xdm-document"
media_type = "application/x-four"

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert"]

[transforms.direct]
revision = "1"
input = "format/f1@1"
output = "format/f4@1"
provider = "provider/demo@1"
capability = "convert"

[transforms.to-two]
revision = "1"
input = "format/f1@1"
output = "format/f2@1"
provider = "provider/demo@1"
capability = "convert"

[transforms.to-three]
revision = "1"
input = "format/f1@1"
output = "format/f3@1"
provider = "provider/demo@1"
capability = "convert"

[transforms.three-to-two]
revision = "1"
input = "format/f3@1"
output = "format/f2@1"
provider = "provider/demo@1"
capability = "convert"

[transforms.shared-finish]
revision = "1"
input = "format/f2@1"
output = "format/f4@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.everything]
revision = "1"
input = "format/f1@1"
output = "format/f4@1"
"""
    catalog = _write_catalog(tmp_path, manifest)
    report = api.FormulaPreflight(catalog, store).describe(ref("formula", "everything"))
    chains = routes_transforms(report)
    assert chains == {
        ("catalog:demo/transform/direct@1",),
        ("catalog:demo/transform/to-two@1", "catalog:demo/transform/shared-finish@1"),
        (
            "catalog:demo/transform/to-three@1",
            "catalog:demo/transform/three-to-two@1",
            "catalog:demo/transform/shared-finish@1",
        ),
    }
    assert _modes(report)[(ref("transform", "shared-finish"), "in-process")] == "declared"


def test_python_distribution_without_version_and_provider_distribution_mismatch(
    tmp_path, store, monkeypatch
):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.plain-distribution]
revision = "1"
layer = "python"
kind = "distribution"
requires = { distribution = "other-tools" }
setup = { summary = "Install plain tools." }

[requirements.other-extra]
revision = "1"
layer = "python"
kind = "extra"
requires = { distribution = "other-tools", extra = "other" }
setup = { summary = "Install other tools." }
""",
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/plain-distribution@1", "requirement/other-extra@1"] }]',
            ),
        ),
    )
    _patch_python(monkeypatch, extras=("other",))
    report = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    ).check(FORMULA)
    plain = _candidate(report, "plain-distribution")
    assert plain.state == "available"
    assert f"{PROVIDER}: " not in (plain.evidence or "")
    other = _candidate(report, "other-extra")
    assert other.state == "available"
    assert f"{PROVIDER}: " not in (other.evidence or "")


def test_structural_ineligibility_is_reported_without_local_setup(tmp_path, store, monkeypatch):
    catalog = _catalog(
        tmp_path,
        replace_base=(
            (
                'guarantees = ["keeps-bar-ids", "keeps-values"]\nmodes = [',
                "modes = [",
            ),
        ),
    )
    _patch_python(monkeypatch)
    reason = "route does not provide required formula guarantees: keeps-bar-ids, keeps-values"
    # describe() reaches the structural verdict without any provider probe.
    described = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _forbidden), platform="linux"
    ).describe(FORMULA)
    route = _routes(described)[(DIRECT,)]
    assert route.state == "ineligible"
    assert [item.command for item in route.instructions] == [reason]
    assert route.resource_ids == (BAR_XSD, STYLESHEET)
    assert described.routes[0].steps[0].transport == "in-process"
    checked = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, _available), platform="linux"
    ).check(FORMULA)
    route = _routes(checked)[(DIRECT,)]
    assert route.state == "ineligible"
    assert [item.command for item in route.instructions] == [reason]
    assert route.resource_ids == (BAR_XSD, STYLESHEET)
    assert _modes(checked)[(DIRECT, "in-process")] == "available"


def test_check_separates_ineligible_routes_from_local_readiness(tmp_path, store, monkeypatch):
    catalog = _catalog(
        tmp_path,
        extra="""
[requirements.missing-pandoc]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "pandoc" }
setup = { summary = "Install Pandoc.", channels = { brew = "brew install pandoc" } }

[transforms.normalizing-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"

[transforms.pandoc-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [{ transport = "cli", requirements = ["requirement/missing-pandoc@1"] }]
""",
        replace_base=((BASE_MODES, "modes = [{ transport = 'in-process' }]"),),
    )
    monkeypatch.setattr(shutil, "which", lambda name, *, path: None)
    normalizing = (ref("transform", "normalizing-route"),)
    pandoc = (ref("transform", "pandoc-route"),)
    reason = "route does not provide required formula guarantees: keeps-bar-ids, keeps-values"
    described = _routes(
        api.FormulaPreflight(
            catalog, store, providers=_providers(catalog, _forbidden), platform="darwin"
        ).describe(FORMULA)
    )
    assert described[(DIRECT,)].state == "declared"
    assert described[pandoc].state == "declared"
    assert described[normalizing].state == "ineligible"
    assert [item.command for item in described[normalizing].instructions] == [reason]
    routes = _routes(
        api.FormulaPreflight(
            catalog, store, providers=_providers(catalog, _available), platform="darwin"
        ).check(FORMULA)
    )
    assert routes[(DIRECT,)].state == "available"
    assert routes[pandoc].state == "blocked"
    assert "Install Pandoc." in [item.command for item in routes[pandoc].instructions]
    assert routes[normalizing].state == "ineligible"
    assert [item.command for item in routes[normalizing].instructions] == [reason]
    assert not any("pandoc" in item.command for item in routes[normalizing].instructions)


def test_route_setup_state_accepts_ineligible_and_modes_do_not():
    step = preflight_module.SetupRouteStep("t", "cli", ())
    route = preflight_module.SetupRoute("r", "ineligible", (step,), ("format/a@1",))
    assert route.state == "ineligible"
    assert route.instructions == ()
    with pytest.raises(TypeError, match="state must be one of"):
        preflight_module.SetupRoute("r", "unknown", (step,))
    with pytest.raises(TypeError, match="state must be one of"):
        api.SetupMode("t", "cli", "ineligible", ())


def test_bundle_with_profileless_target_formula(tmp_path, store, monkeypatch):
    from types import SimpleNamespace as NS

    from pyxsd.catalog import bundles as bundle_module

    catalog = _catalog(
        tmp_path,
        extra="""
[formulas.plain]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"

[requirements.bundle-plain]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/plain@1" }
setup = { summary = "Prepare plain data." }
""",
        replace_base=(
            (
                "requirements = []",
                'requirements = ["requirement/bundle-plain@1"]',
            ),
        ),
    )
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: NS(zstd_version="1.6.0"))
    report = api.FormulaPreflight(catalog, store, platform="linux").check(FORMULA)
    candidate = _candidate(report, "bundle-plain")
    assert candidate.state == "available"
    assert "bundle codec 1.6.0" in candidate.evidence


def test_provider_available_without_evidence_and_fallback_mode_selection(
    tmp_path, store, monkeypatch
):
    catalog = _catalog(
        tmp_path,
        replace_base=(
            (
                BASE_MODES,
                'modes = [{ transport = "cli", requirements = ["requirement/direct-cli@1"] }, { transport = "in-process", requirements = ["requirement/direct-python@1"] }]',
            ),
        ),
    )
    _patch_python(monkeypatch)

    def quiet(context):
        return ProviderProbe(
            context.provider_id, True, frozenset({"convert", "render"}), None, None, {}, None
        )

    monkeypatch.setattr(shutil, "which", lambda name, *, path: None)
    report = api.FormulaPreflight(
        catalog, store, providers=_providers(catalog, quiet), platform="linux"
    ).check(FORMULA)
    provider = report.providers[0]
    assert provider.state == "available"
    assert provider.evidence is None
    candidate = _candidate(report, "direct-python", transport="in-process")
    assert candidate.state == "available"
    route = _routes(report)[(DIRECT,)]
    assert route.state == "available"
    assert route.steps[0].transport == "in-process"
    assert route.steps[0].requirement_ids == (DIRECT_PYTHON,)


ALIAS_MANIFEST = """catalog_version = 1
manifest_id = "preflight/aliased-requirement"
namespace = "demo"
manifest_revision = "1"

[aliases]
"requirement/alias-service" = "requirement/real-service@1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[requirements.real-service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "ALIAS_READY" }
setup = { summary = "Configure the aliased service." }

[transforms.direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [{ transport = "in-process", requirements = ["requirement/alias-service"] }]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""


def test_aliased_mode_requirement_uses_canonical_ids(tmp_path, store, monkeypatch):
    catalog = _write_catalog(tmp_path, ALIAS_MANIFEST)
    canonical = ref("requirement", "real-service")
    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available),
        platform="linux",
        environment={"ALIAS_READY": "yes"},
    )
    described = preflight.describe(FORMULA)
    assert [(c.requirement_id, c.transform_id, c.transport) for c in described.candidates] == [
        (canonical, ref("transform", "direct"), "in-process")
    ]
    assert described.modes[0].requirement_ids == (canonical,)
    assert described.routes[0].steps[0].requirement_ids == (canonical,)
    checked = preflight.check(FORMULA)
    assert checked.candidates[0].requirement_id == canonical
    assert checked.candidates[0].state == "available"
    assert checked.modes[0].requirement_ids == (canonical,)
    assert checked.routes[0].steps[0].requirement_ids == (canonical,)
    assert checked.routes[0].state == "available"


def test_route_step_requirement_ids_resolve_aliases(tmp_path, store, monkeypatch):
    catalog = _write_catalog(tmp_path, ALIAS_MANIFEST)
    source = PipelineFormatRef("application/xml", catalog_id=BAR, representation="xdm-document")
    target = PipelineFormatRef(
        "application/vnd.demo.foo+xml", catalog_id=FOO, representation="xdm-document"
    )
    document = PipelineDocument(
        (),
        source,
        provenance=DocumentProvenance(SourceRef("formula-input")),
    )
    policy = CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=store)
    result = RoutePlanner(
        catalog, providers=_providers(catalog, _available), resource_policy=policy
    ).routes(document, target, source=source, formula=FORMULA)
    routes = (*result.available, *result.blocked)
    assert routes
    assert all(
        route.steps[0].requirement_ids == (ref("requirement", "real-service"),) for route in routes
    )


@pytest.mark.parametrize(
    ("damage", "detail"),
    [("missing", "No such file"), ("corrupt", "SHA-256")],
)
def test_shared_formula_resource_failure_blocks_routes(
    tmp_path, store, monkeypatch, damage, detail
):
    catalog = _catalog(tmp_path)
    _patch_python(monkeypatch)
    path = tmp_path / "bar-to-foo.xsl"
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"corrupt")
    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available),
        platform="linux",
        environment={},
    )
    described = preflight.describe(FORMULA)
    assert described.routes and all(route.state == "declared" for route in described.routes)
    report = preflight.check(FORMULA)
    route = _routes(report)[(DIRECT,)]
    assert route.state == "blocked"
    commands = [item.command for item in route.instructions]
    assert any(
        f"resource {ref('resource', 'stylesheet')}:" in command and detail in command
        for command in commands
    )


def test_transform_only_resource_blocks_only_dependent_route(tmp_path, store, monkeypatch):
    extra_bytes = b"transform-only asset\n"
    catalog = _catalog(
        tmp_path,
        extra=f"""
[resources.extra]
revision = "1"
path = "extra.txt"
sha256 = "{sha256(extra_bytes).hexdigest()}"
media_type = "text/plain"

[transforms.extra-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-bar-ids", "keeps-values"]
resources = {{ extra = "resource/extra@1" }}

[transforms.extra-route-2]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-bar-ids", "keeps-values"]
resources = {{ extra = "resource/extra@1" }}
""",
    )
    extra_path = tmp_path / "extra.txt"
    extra_path.write_bytes(extra_bytes)
    _patch_python(monkeypatch)
    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available),
        platform="linux",
        environment={},
    )
    available = preflight.check(FORMULA)
    routes = _routes(available)
    assert routes[(DIRECT,)].state == "available"
    assert routes[(ref("transform", "extra-route"),)].state == "available"
    extra_path.unlink()
    blocked = preflight.check(FORMULA)
    routes = _routes(blocked)
    assert routes[(DIRECT,)].state == "available"
    assert routes[(DIRECT,)].instructions == ()
    extra_route = routes[(ref("transform", "extra-route"),)]
    assert extra_route.state == "blocked"
    assert any(
        f"resource {ref('resource', 'extra')}:" in item.command for item in extra_route.instructions
    )


TRANSPORT_SCOPE_MANIFEST = """catalog_version = 1
manifest_id = "preflight/transport-scope"
namespace = "demo"
manifest_revision = "1"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[providers.main]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:main"
capabilities = ["convert"]

[providers.cli-only]
revision = "1"
kind = "python"
distribution = "cli-tools"
entry_point = "demo:cli"
capabilities = ["convert"]

[requirements.inproc-ready]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "INPROC_READY" }
setup = { summary = "Configure in-process." }

[requirements.cli-tool]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "pandoc", version = ">=1" }
setup = { summary = "Install the CLI tool." }

[transforms.inproc-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/main@1"
capability = "convert"
modes = [{ transport = "in-process", requirements = ["requirement/inproc-ready@1"] }]

[transforms.cli-route]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/cli-only@1"
capability = "convert"
modes = [{ transport = "cli", requirements = ["requirement/cli-tool@1"] }]

[formulas.bar-to-foo]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""


def test_transport_filter_skips_excluded_probes_and_checks(tmp_path, store, monkeypatch):
    catalog = _write_catalog(tmp_path, TRANSPORT_SCOPE_MANIFEST)
    probed = []
    supports_calls = []

    def probe(context):
        identity = str(context.provider_id)
        probed.append(identity)
        if "/cli-only@" in identity:
            pytest.fail("excluded provider was probed")
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({"convert"}),
            "Main runtime",
            "1",
            {},
            None,
        )

    def supports(transport, policy, context=None):
        supports_calls.append((str(context.provider_id), transport))
        return transport == "in-process"

    registry = _providers(catalog, probe, supports=supports)
    monkeypatch.setattr(shutil, "which", _forbidden)
    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(importlib.metadata, "version", _forbidden)
    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=registry,
        platform="linux",
        environment={"INPROC_READY": "yes"},
    )
    described = preflight.describe(FORMULA, transport="in-process")
    assert [c.requirement_id for c in described.candidates] == [ref("requirement", "inproc-ready")]
    assert {m.transport for m in described.modes} == {"in-process"}
    assert routes_transforms(described) == {(ref("transform", "inproc-route"),)}
    report = preflight.check(FORMULA, transport="in-process")
    main_provider = ref("provider", "main")
    assert probed == [main_provider]
    assert all(transport == "in-process" for _, transport in supports_calls)
    assert [c.requirement_id for c in report.candidates] == [ref("requirement", "inproc-ready")]
    assert report.candidates[0].state == "available"
    assert [provider.provider_id for provider in report.providers] == [main_provider]
    assert {m.transport for m in report.modes} == {"in-process"}
    assert routes_transforms(report) == {(ref("transform", "inproc-route"),)}
    assert _routes(report)[(ref("transform", "inproc-route"),)].state == "available"


CHAIN_SETUP_MANIFEST = """catalog_version = 1
manifest_id = "preflight/chain-setup"
namespace = "demo"
manifest_revision = "1"

[formats.a]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.b]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.b+xml"

[providers.provider-demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[requirements.missing-service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "PYXSD_TEST_MISSING_CHAIN_SERVICE" }
setup = { summary = "Configure the missing chain service." }

[requirements.missing-runner]
revision = "1"
layer = "python"
kind = "runner"
requires = { distribution = "demo-tools", extra = "styled", module = "demo_tools.styled", protocol = "1" }
setup = { summary = "Prepare the missing chain runner." }

[requirements.deferred-tool]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "demo-deferred-chain" }
setup = { summary = "Install the deferred chain tool." }

[requirements.bad-tool]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "bad/path" }
setup = { summary = "Fix the bad executable." }

[resources.missing-file]
revision = "1"
path = "missing-chain-resource.txt"
sha256 = "0000000000000000000000000000000000000000000000000000000000000000"
media_type = "text/plain"

[resources.present-file]
revision = "1"
path = "present-chain-resource.txt"
sha256 = "CHAIN_PRESENT_SHA"
media_type = "text/plain"

[transforms.multi-blocked]
revision = "1"
input = "format/a@1"
output = "format/b@1"
provider = "provider/provider-demo@1"
capability = "convert"
modes = [
  { transport = "in-process", requirements = ["requirement/missing-service@1"] },
  { transport = "runner", requirements = ["requirement/missing-runner@1"] },
]

[transforms.external-only]
revision = "1"
input = "format/a@1"
output = "format/b@1"
provider = "provider/provider-demo@1"
capability = "convert"
modes = [{ transport = "cli" }, { transport = "runner" }]

[transforms.mixed]
revision = "1"
input = "format/a@1"
output = "format/b@1"
provider = "provider/provider-demo@1"
capability = "convert"
modes = [
  { transport = "in-process" },
  { transport = "cli", requirements = ["requirement/missing-service@1"] },
]

[transforms.trusted-only]
revision = "1"
input = "format/a@1"
output = "format/b@1"
provider = "provider/provider-demo@1"
capability = "convert"
modes = [{ transport = "in-process", requirements = ["requirement/deferred-tool@1"] }]

[transforms.bad-tool-route]
revision = "1"
input = "format/a@1"
output = "format/b@1"
provider = "provider/provider-demo@1"
capability = "convert"
modes = [{ transport = "in-process", requirements = ["requirement/bad-tool@1"] }]

[transforms.resource-route]
revision = "1"
input = "format/a@1"
output = "format/b@1"
provider = "provider/provider-demo@1"
capability = "convert"
settings = { stylesheet = "resource/missing-file@1" }

[transforms.resource-ready]
revision = "1"
input = "format/a@1"
output = "format/b@1"
provider = "provider/provider-demo@1"
capability = "convert"
resources = { data = "resource/present-file@1" }

[formulas.chain-formula]
revision = "1"
input = "format/a@1"
output = "format/b@1"

[formulas.bad-formula]
revision = "1"
input = "format/a@1"
output = "format/b@1"
requirements = ["requirement/bad-tool@1"]
""".replace("CHAIN_PRESENT_SHA", sha256(PRESENT_TXT).hexdigest())


def test_check_chain_evaluates_all_modes_requirements_and_resources(tmp_path, store):
    catalog = _write_catalog(tmp_path, CHAIN_SETUP_MANIFEST)
    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available),
        platform="linux",
    )
    report = preflight.check_chain(("catalog:demo/transform/multi-blocked@1",))
    assert isinstance(report, api.SetupReport)
    assert report.formula == "transform-chain:catalog:demo/transform/multi-blocked@1"
    assert report.profile is None
    assert {(mode.transform_id, mode.transport): mode.state for mode in report.modes} == {
        ("catalog:demo/transform/multi-blocked@1", "in-process"): "blocked",
        ("catalog:demo/transform/multi-blocked@1", "runner"): "blocked",
    }
    candidates = {
        (item.transform_id, item.transport, item.requirement_id): item for item in report.candidates
    }
    missing_service = candidates[
        (
            "catalog:demo/transform/multi-blocked@1",
            "in-process",
            "catalog:demo/requirement/missing-service@1",
        )
    ]
    missing_runner = candidates[
        (
            "catalog:demo/transform/multi-blocked@1",
            "runner",
            "catalog:demo/requirement/missing-runner@1",
        )
    ]
    assert missing_service.state == "missing"
    assert missing_runner.state == "missing"
    (route,) = report.routes
    assert route.state == "blocked"
    assert route.steps == (
        preflight_module.SetupRouteStep(
            "catalog:demo/transform/multi-blocked@1",
            "in-process",
            ("catalog:demo/requirement/missing-service@1",),
        ),
    )
    assert route.intermediate_formats == (
        "catalog:demo/format/a@1",
        "catalog:demo/format/b@1",
    )
    commands = [item.command for item in route.instructions]
    assert "Configure the missing chain service." in commands
    assert "Prepare the missing chain runner." in commands


def test_check_chain_clean_worker_rejects_external_transports(tmp_path, store):
    catalog = _write_catalog(tmp_path, CHAIN_SETUP_MANIFEST)
    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available),
        platform="linux",
    )
    report = preflight.check_chain(("catalog:demo/transform/external-only@1",), trusted=False)
    assert {(mode.transform_id, mode.transport): mode.state for mode in report.modes} == {
        ("catalog:demo/transform/external-only@1", "cli"): "blocked",
        ("catalog:demo/transform/external-only@1", "runner"): "blocked",
    }
    (route,) = report.routes
    assert route.state == "blocked"
    assert route.steps[0].transport == "cli"
    commands = [item.command for item in route.instructions]
    assert "cli requires trusted-local execution." in commands
    assert "runner requires trusted-local execution." in commands


def test_check_chain_selects_later_available_mode_and_preserves_remediation(tmp_path, store):
    catalog = _write_catalog(tmp_path, CHAIN_SETUP_MANIFEST)
    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available),
        platform="linux",
    )
    mixed = preflight.check_chain(("catalog:demo/transform/mixed@1",))
    assert {(mode.transform_id, mode.transport): mode.state for mode in mixed.modes} == {
        ("catalog:demo/transform/mixed@1", "in-process"): "available",
        ("catalog:demo/transform/mixed@1", "cli"): "blocked",
    }
    assert mixed.routes[0].state == "available"
    assert mixed.routes[0].steps[0].transport == "in-process"
    assert mixed.routes[0].instructions == ()
    assert any(
        item.requirement_id == "catalog:demo/requirement/missing-service@1"
        and item.transport == "cli"
        and item.state == "missing"
        for item in mixed.candidates
    )
    route_id = "route-" + "a" * 64
    blocked = preflight.check_chain(
        (ref("transform", "external-only"),),
        route_id=route_id,
        remediation=(Remediation("Restore the chain provider."),),
    )
    assert blocked.formula == route_id
    (route,) = blocked.routes
    assert route.id == route_id
    assert route.state == "blocked"
    assert route.steps[0].transport == "cli"
    assert [item.command for item in route.instructions] == ["Restore the chain provider."]


def test_check_chain_provider_absence_validation_and_trusted_formula_state(tmp_path, store):
    catalog = _write_catalog(tmp_path, CHAIN_SETUP_MANIFEST)
    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available),
        platform="linux",
    )
    report = preflight.check_chain((ref("transform", "external-only"),))
    assert report.routes[0].state == "available"
    assert report.providers[0].provider_id == "catalog:demo/provider/provider-demo@1"
    record = catalog.resolve(ref("transform", "mixed"))
    by_record = preflight.check_chain((record,))
    assert by_record.routes[0].steps[0].transform_id == ref("transform", "mixed")
    trusted_only = preflight.check_chain((ref("transform", "trusted-only"),), trusted=False)
    deferred_chain = next(
        item
        for item in trusted_only.candidates
        if item.requirement_id == ref("requirement", "deferred-tool")
    )
    assert deferred_chain.state == "unverified"
    assert deferred_chain.evidence == "requires trusted-local execution"
    (tmp_path / "present-chain-resource.txt").write_bytes(PRESENT_TXT)
    resource_route = preflight.check_chain((ref("transform", "resource-route"),))
    assert resource_route.routes[0].state == "blocked"
    assert any("missing-file" in item.command for item in resource_route.routes[0].instructions)
    (missing_resource,) = resource_route.resources
    missing_id = ref("resource", "missing-file")
    assert (missing_resource.resource_id, missing_resource.state) == (missing_id, "unverified")
    assert missing_resource.instructions[0].command.startswith(f"resource {missing_id}: ")
    assert resource_route.routes[0].resource_ids == (missing_id,)
    ready = preflight.check_chain((ref("transform", "resource-ready"),))
    assert ready.routes[0].state == "available"
    assert ready.routes[0].resource_ids == (ref("resource", "present-file"),)
    (present_resource,) = ready.resources
    assert (present_resource.resource_id, present_resource.state) == (
        ref("resource", "present-file"),
        "available",
    )
    assert present_resource.instructions == ()
    bad = preflight.check(ref("formula", "bad-formula"))
    bad_candidate = next(
        item for item in bad.candidates if item.requirement_id == ref("requirement", "bad-tool")
    )
    assert bad_candidate.state == "incompatible"
    assert bad_candidate.evidence == "declare an executable name, not a path"
    bad_chain = preflight.check_chain((ref("transform", "bad-tool-route"),))
    chain_candidate = next(
        item
        for item in bad_chain.candidates
        if item.requirement_id == ref("requirement", "bad-tool")
    )
    assert chain_candidate.state == "incompatible"
    assert chain_candidate.evidence == "declare an executable name, not a path"
    missing = api.FormulaPreflight(
        catalog,
        store,
        providers=ProviderRegistry(catalog=catalog, entry_points=lambda: ()),
        platform="linux",
    ).check_chain((ref("transform", "mixed"),))
    assert missing.providers[0].state != "available"
    assert all(mode.state == "blocked" for mode in missing.modes)
    assert missing.routes[0].state == "blocked"
    assert missing.routes[0].instructions
    with pytest.raises(TypeError, match="iterable of transform references"):
        preflight.check_chain("catalog:demo/transform/mixed@1")
    with pytest.raises(TypeError, match="name transform records"):
        preflight.check_chain((ref("format", "a"),))
    with pytest.raises(ValueError, match="must not be empty"):
        preflight.check_chain(())
    with pytest.raises(TypeError, match="trusted must be a bool"):
        preflight.check_chain((ref("transform", "mixed"),), trusted="yes")

    trusted_false = preflight.check(ref("formula", "chain-formula"), trusted=False)
    deferred = next(
        item
        for item in trusted_false.candidates
        if item.requirement_id == "catalog:demo/requirement/deferred-tool@1"
    )
    assert deferred.state == "unverified"
    assert deferred.evidence == "requires trusted-local execution"
    assert any(
        mode.transform_id == "catalog:demo/transform/trusted-only@1" and mode.state == "blocked"
        for mode in trusted_false.modes
    )
    assert any(
        command == "cli requires trusted-local execution."
        for route in trusted_false.routes
        for command in (item.command for item in route.instructions)
    )
    with pytest.raises(TypeError, match="trusted must be a bool"):
        preflight.check(ref("formula", "chain-formula"), trusted=1)


def test_check_route_steps_builds_blocked_setup_without_catalog_resolution(tmp_path, store):
    from pyxsd.catalog.ids import CatalogId
    from pyxsd.pipeline.routes import RouteStep

    catalog = _write_catalog(tmp_path, CHAIN_SETUP_MANIFEST)
    preflight = api.FormulaPreflight(catalog, store, platform="linux")
    requirement = ref("requirement", "missing-service")
    step = RouteStep(
        transform_id=CatalogId.parse("catalog:demo/transform/association-0001@1"),
        provider_id=CatalogId.parse("catalog:demo/provider/provider-demo@1"),
        input_format=PipelineFormatRef("application/xml", catalog_id="catalog:demo/format/a@1"),
        output_format=PipelineFormatRef(
            "application/vnd.demo.b+xml", catalog_id="catalog:demo/format/b@1"
        ),
        capability="transform.xslt",
        fidelity="lossless",
        requirement_ids=(requirement,),
    )
    route_id = "route-" + "a" * 64
    report = preflight.check_route_steps(
        route_id,
        (step,),
        transports=("in-process",),
        remediation=(Remediation("Association edge is disabled."),),
    )
    assert isinstance(report, api.SetupReport)
    assert report.formula == route_id
    assert report.profile is None
    assert report.candidates == ()
    assert report.providers == ()
    assert report.modes == (
        api.SetupMode(
            "catalog:demo/transform/association-0001@1",
            "in-process",
            "blocked",
            (requirement,),
        ),
    )
    (route,) = report.routes
    assert route.id == route_id
    assert route.state == "blocked"
    assert route.steps == (
        preflight_module.SetupRouteStep(
            "catalog:demo/transform/association-0001@1",
            "in-process",
            (requirement,),
        ),
    )
    assert route.intermediate_formats == (
        "catalog:demo/format/a@1",
        "catalog:demo/format/b@1",
    )
    assert route.instructions == (api.SetupInstruction(None, "Association edge is disabled."),)
    defaulted = preflight.check_route_steps(route_id, (step,), remediation=())
    assert defaulted.routes[0].steps[0].transport == "in-process"
    assert defaulted.routes[0].state == "blocked"
    second = RouteStep(
        transform_id=CatalogId.parse("catalog:demo/transform/association-0002@1"),
        provider_id=CatalogId.parse("catalog:demo/provider/provider-demo@1"),
        input_format=PipelineFormatRef(
            "application/vnd.demo.b+xml", catalog_id="catalog:demo/format/b@1"
        ),
        output_format=PipelineFormatRef(
            "application/vnd.demo.c+xml", catalog_id="catalog:demo/format/c@1"
        ),
        capability="transform.xslt",
        fidelity="lossless",
        requirement_ids=(),
    )
    multi = preflight.check_route_steps(
        route_id,
        (step, second),
        transports=("in-process", "cli"),
        remediation=(Remediation("Multi-step blocked."),),
    )
    multi_route = multi.routes[0]
    assert [item.transform_id for item in multi_route.steps] == [
        "catalog:demo/transform/association-0001@1",
        "catalog:demo/transform/association-0002@1",
    ]
    assert [item.transport for item in multi_route.steps] == ["in-process", "cli"]
    assert multi_route.intermediate_formats == (
        "catalog:demo/format/a@1",
        "catalog:demo/format/b@1",
        "catalog:demo/format/c@1",
    )
    assert all(mode.state == "blocked" for mode in multi.modes)


def test_route_setup_validation_rejects_bad_ids_steps_and_remediation(tmp_path, store):
    from pyxsd.catalog.ids import CatalogId
    from pyxsd.pipeline.routes import RouteStep

    catalog = _write_catalog(tmp_path, CHAIN_SETUP_MANIFEST)
    preflight = api.FormulaPreflight(catalog, store, platform="linux")
    step = RouteStep(
        transform_id=CatalogId.parse("catalog:demo/transform/association-0001@1"),
        provider_id=CatalogId.parse("catalog:demo/provider/provider-demo@1"),
        input_format=PipelineFormatRef("application/xml", catalog_id="catalog:demo/format/a@1"),
        output_format=PipelineFormatRef(
            "application/vnd.demo.b+xml", catalog_id="catalog:demo/format/b@1"
        ),
        capability="transform.xslt",
        fidelity="lossless",
        requirement_ids=(),
    )
    route_id = "route-" + "b" * 64
    with pytest.raises(TypeError, match="route_id must be a string"):
        preflight.check_chain((ref("transform", "mixed"),), route_id=7)
    with pytest.raises(ValueError, match="route_id must not be blank"):
        preflight.check_chain((ref("transform", "mixed"),), route_id="  ")
    with pytest.raises(TypeError, match="iterable of Remediation"):
        preflight.check_chain((ref("transform", "mixed"),), remediation="bad")
    with pytest.raises(TypeError, match="must contain Remediation"):
        preflight.check_chain((ref("transform", "mixed"),), remediation=(object(),))
    with pytest.raises(TypeError, match="route_id must be a string"):
        preflight.check_route_steps(7, ())
    with pytest.raises(ValueError, match="route_id must not be blank"):
        preflight.check_route_steps("", ())
    with pytest.raises(TypeError, match="iterable of RouteStep"):
        preflight.check_route_steps(route_id, "bad")
    with pytest.raises(TypeError, match="must contain RouteStep"):
        preflight.check_route_steps(route_id, (object(),))
    with pytest.raises(TypeError, match="transports must be an iterable of strings"):
        preflight.check_route_steps(route_id, (step,), transports="in-process")
    with pytest.raises(ValueError, match="one transport for each step"):
        preflight.check_route_steps(route_id, (step,), transports=("in-process", "cli"))
    with pytest.raises(TypeError, match="must contain Remediation"):
        preflight.check_route_steps(route_id, (step,), remediation=(object(),))
