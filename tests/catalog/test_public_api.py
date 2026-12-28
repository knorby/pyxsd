"""Pin the supported catalog and provider facades and their public contracts."""

from __future__ import annotations

import builtins
import importlib
import importlib.metadata
import importlib.resources
import inspect
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import get_type_hints

import pytest
from tests.test_remote_policy import (
    ROOT as REMOTE_ROOT,
)
from tests.test_remote_policy import (
    FakeTransport,
    Resolver,
    response,
)
from tests.test_remote_policy import (
    _no_real_network as _no_real_network,
)

import pyxsd.catalog as catalog
import pyxsd.providers as providers
from pyxsd.catalog import (
    Catalog,
    CatalogId,
    CatalogKind,
    CatalogLock,
    CatalogResourcePolicy,
    FetchMode,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.remote import RemoteResourcePolicy

ROOT = Path(__file__).resolve().parents[2]

PUBLIC_EXPORTS = frozenset(
    {
        "ActionSpec",
        "ActionValue",
        "AddAction",
        "ArchiveEntry",
        "BundleCodecUnavailable",
        "BundleError",
        "BundleIndex",
        "BundleLicense",
        "BundleReport",
        "BundleResource",
        "Catalog",
        "CatalogCompatibilityError",
        "CatalogConflict",
        "CatalogDefinitionError",
        "CatalogError",
        "CatalogId",
        "CatalogIdentityError",
        "CatalogKind",
        "CatalogLayer",
        "CatalogLock",
        "CatalogLockError",
        "CatalogRecord",
        "CatalogRef",
        "CatalogResolution",
        "ResolutionStep",
        "CatalogResourcePolicy",
        "CatalogSettings",
        "CatalogSource",
        "CollectionDefault",
        "CollectionSelection",
        "ExtensionClaim",
        "ExtensionCollection",
        "ExtensionDecision",
        "ExtensionGrant",
        "ExtensionIndex",
        "ExtensionScope",
        "FetchMode",
        "FileCatalogSource",
        "FormatRecord",
        "FormulaPreflight",
        "FormulaRecord",
        "LayeredSettings",
        "LockChange",
        "LockUpdate",
        "LockedResolution",
        "Manifest",
        "ManifestOffer",
        "ManifestProvenance",
        "ManifestReader",
        "ManifestStream",
        "NativeScalar",
        "NativeValue",
        "PackageCatalogSource",
        "PackageLocator",
        "ProfileOverlay",
        "ProfileRecord",
        "ProviderProbeError",
        "ProviderRecord",
        "ProviderRegistryError",
        "ReleaseAsset",
        "ReleaseIndex",
        "RemoveAction",
        "ReplaceAction",
        "RequirementRecord",
        "ResolvedArchive",
        "ResolvedExtensions",
        "ResolvedFormula",
        "ResolvedProfile",
        "ResolvedResource",
        "ResourceCache",
        "ResourceFetcher",
        "ResourceLimits",
        "ResourceOrigin",
        "ResourceRecord",
        "ResourceUnavailable",
        "ResourceVerificationError",
        "SchemaAcquisition",
        "SchemaBinding",
        "SchemaRecord",
        "SchemaResolver",
        "SchemaSource",
        "SettingsOverride",
        "SetupCandidate",
        "SetupInstruction",
        "SetupMode",
        "SetupProvider",
        "SetupReport",
        "SetupResource",
        "SetupRoute",
        "SetupRouteStep",
        "TransformMode",
        "TransformRecord",
        "UnsupportedCatalogEntry",
        "VerifiedGrammar",
        "VerifiedResourceStore",
        "XmlCatalog",
        "XmlCatalogLimits",
        "XmlCatalogResolver",
        "build_bundle",
        "core_catalog_source",
        "import_bundle",
        "install_bundle",
        "load_release_index",
        "release_url",
        "resolve_cache_root",
        "resolve_formula",
        "validate_archive_entry",
    }
)

PROVIDER_EXPORTS = frozenset(
    {
        "ConfinementProfile",
        "ProviderAdapter",
        "ProviderContext",
        "ProviderEntry",
        "ProviderProbe",
        "ProviderProbeError",
        "ProviderRegistry",
        "ProviderRegistryError",
        "confine_local",
    }
)

SECTION_2_CATALOG = frozenset(
    {
        "Catalog",
        "CatalogSource",
        "FileCatalogSource",
        "PackageCatalogSource",
        "CatalogId",
        "CatalogRef",
        "CatalogKind",
        "ResourceRecord",
        "SchemaRecord",
        "FormatRecord",
        "ProfileRecord",
        "TransformRecord",
        "ProviderRecord",
        "ActionSpec",
        "CatalogSettings",
        "FetchMode",
        "ProfileOverlay",
        "VerifiedResourceStore",
        "ResourceCache",
        "ResolvedResource",
        "ResolvedArchive",
        "CatalogResourcePolicy",
        "CatalogLock",
        "XmlCatalog",
        "XmlCatalogResolver",
    }
)

SECTION_2_PROVIDERS = frozenset(
    {"ProviderAdapter", "ProviderProbe", "ProviderRegistry", "ProviderContext"}
)

TYPE_ALIASES = frozenset({"ActionValue", "NativeScalar", "NativeValue"})

SUPPORTED_CORE_FACADES = {
    "pyxsd": {
        "Base64Binary",
        "Document",
        "PyXSDError",
        "XSD_NS",
        "XmlParserPolicy",
    },
    "pyxsd.providers": {
        "ProviderContext",
        "ProviderProbe",
    },
    "pyxsd.schemaless": {
        "JsonLimitError",
        "JsonLimits",
        "JsonParseError",
        "NativeJsonValue",
        "encode_json",
        "from_json",
        "xdm_to_native",
    },
    "pyxsd.xdm": {
        "NodeKind",
        "XdmAtomic",
        "XdmDocument",
        "XdmNode",
        "XdmSequence",
        "as_xdm",
    },
    "pyxsd.xslt": {
        "SerializationParameters",
        "XsltSerializationError",
        "encode_xdm",
        "serialize_xdm",
    },
    "pyxsd.resource_policy": {
        "MEMORY_SOURCE",
        "ResourceKind",
        "ResourcePolicy",
        "ResourcePolicyError",
        "ResourceRef",
        "classify_resource",
        "policy_compilation",
    },
    "pyxsd.source_spans": {
        "SourceIndex",
        "SourceSpan",
    },
}

CORE_TYPE_ALIASES = frozenset({"NativeJsonValue", "ResourceKind", "XdmSequence"})

FORBIDDEN_OPTIONAL_IMPORTS = (
    "weasyprint",
    "reportlab",
    "pandoc",
    "pydantic",
    "pyarrow",
    "mcp",
    "jsonschema",
)

FORBIDDEN_EXPORT_FRAGMENTS = ("execute", "route", "plan", "compile")

PROFILE = "catalog:demo/profile/offline@1"
ALIAS = "catalog:demo/schema/legacy"
SCHEMA = "catalog:demo/schema/direct@1"
RESOURCE = "catalog:demo/resource/direct@1"
XSD = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>\n'
HEADER = (
    b'catalog_version = 1\nmanifest_id = "demo/manifest"\n'
    b'namespace = "demo"\nmanifest_revision = "1"\n'
)
MANIFEST = (
    HEADER
    + f"""
[resources.direct]
revision = "1"
url = "{REMOTE_ROOT}"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "text/xml"

[schemas.direct]
revision = "1"
language = "xsd"
resource = "resource/direct@1"

[formats.offline]
revision = "1"
representation = "xdm-document"

[profiles.offline]
revision = "1"
source_format = "format/offline@1"
actions = [
  {{ id = "check", kind = "validate", schema = "schema/direct@1" }},
]

[aliases]
"schema/legacy" = "schema/direct@1"
""".encode()
)

OFFLINE_SCRIPT = """
import importlib.metadata
import json
import sys
from hashlib import sha256
from pathlib import Path

from tests.test_remote_policy import FakeTransport, Resolver

from pyxsd.catalog import (
    Catalog,
    CatalogId,
    CatalogLock,
    CatalogResourcePolicy,
    FetchMode,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.remote import RemoteResourcePolicy

manifest, cache_dir, lock_path, profile, alias, resource = sys.argv[1:]


def deny_entry_points(*args, **kwargs):
    raise AssertionError("offline resolution enumerated entry points")


importlib.metadata.entry_points = deny_entry_points
assert "pyxsd.providers" not in sys.modules, sorted(
    name for name in sys.modules if name.startswith("pyxsd.providers")
)
lock = CatalogLock.from_json(Path(lock_path).read_text(encoding="utf-8"))
runs = []
for _ in range(2):
    current = Catalog.load([FileCatalogSource(Path(manifest))])
    store = VerifiedResourceStore(ResourceCache(Path(cache_dir)))
    transport = FakeTransport({})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())
    policy = CatalogResourcePolicy(
        current, remote, store=store, fetch_mode=FetchMode.OFFLINE
    )
    assert lock.verify(current) == ()
    resolved = lock.resolve(current, policy=policy)
    rebuilt = CatalogLock.create(
        current, profile, aliases=[alias], resources=resolved.resources
    )
    runs.append(
        {
            "lock": rebuilt.to_json(),
            "ids": [str(view.record_id) for view in resolved.resources],
            "aliases": {key: str(value) for key, value in resolved.aliases.items()},
            "endpoint": str(CatalogId.parse(resource)),
            "profile_record": resolved.profile is current.get(profile),
            "overlay": resolved.overlay is None,
            "bytes": [sha256(view.read_bytes()).hexdigest() for view in resolved.resources],
            "requests": list(transport.requests),
        }
    )
assert "pyxsd.providers" not in sys.modules
print(json.dumps(runs))
"""


def _assert_summary(member) -> None:
    docstring = inspect.cleandoc(member.__doc__ or "")
    assert docstring, member
    summary = docstring.splitlines()[0]
    assert summary.endswith(".") and not re.search(r"[.!?]\s", summary), member


def _assert_rst_publishes(objects) -> None:
    from docutils.core import publish_doctree
    from docutils.nodes import literal, system_message
    from docutils.parsers.rst import roles

    with pytest.MonkeyPatch.context() as patch:
        for role in ("attr", "class", "data", "exc", "func", "meth", "mod"):
            patch.setitem(roles._roles, role, roles.GenericRole(role, literal))
        for obj in objects:
            warnings = StringIO()
            tree = publish_doctree(
                inspect.getdoc(obj),
                settings_overrides={
                    "warning_stream": warnings,
                    "report_level": 1,
                    "halt_level": 5,
                },
            )
            assert not list(tree.findall(system_message)), (obj, warnings.getvalue())


def test_facade_exports_are_exact():
    assert catalog.__all__ == sorted(catalog.__all__)
    assert providers.__all__ == sorted(providers.__all__)
    assert len(catalog.__all__) == len(set(catalog.__all__))
    assert len(providers.__all__) == len(set(providers.__all__))
    assert set(catalog.__all__) == PUBLIC_EXPORTS
    assert set(providers.__all__) == PROVIDER_EXPORTS


def test_section_2_names_are_exported():
    assert SECTION_2_CATALOG <= PUBLIC_EXPORTS
    assert SECTION_2_PROVIDERS <= PROVIDER_EXPORTS
    assert len(SECTION_2_CATALOG) == 25
    assert len(SECTION_2_PROVIDERS) == 4


@pytest.mark.parametrize("name", sorted(PUBLIC_EXPORTS - TYPE_ALIASES))
def test_catalog_exported_objects_resolve(name):
    member = getattr(catalog, name)
    assert inspect.isclass(member) or inspect.isfunction(member), name
    assert member.__module__.startswith("pyxsd.catalog"), name
    get_type_hints(member)


@pytest.mark.parametrize("module_name", sorted(SUPPORTED_CORE_FACADES))
def test_supported_core_facades_export_required_names(module_name):
    module = importlib.import_module(module_name)
    expected = SUPPORTED_CORE_FACADES[module_name]
    assert expected <= set(getattr(module, "__all__", ())), module_name
    for name in sorted(expected):
        assert getattr(module, name) is not None, (module_name, name)


def _supported_core_facade_members():
    for module_name, names in sorted(SUPPORTED_CORE_FACADES.items()):
        module = importlib.import_module(module_name)
        for name in sorted(names - CORE_TYPE_ALIASES):
            yield name, getattr(module, name)


def test_supported_core_facade_objects_have_public_docs_and_type_hints():
    for name, member in _supported_core_facade_members():
        if inspect.isclass(member) or inspect.isfunction(member):
            _assert_summary(member)
            # These pre-existing exports reference TYPE_CHECKING-only
            # helpers in historic annotations; the mypy check below covers
            # the supported facade import surface.
            if name not in {"Document", "from_json"}:
                get_type_hints(member)
        elif name == "XSD_NS":
            assert isinstance(member, str)


def test_supported_core_facade_docstrings_publish_as_rst():
    pytest.importorskip("docutils", reason="docstrings are checked where docs are installed")
    _assert_rst_publishes(
        member
        for _, member in _supported_core_facade_members()
        if inspect.isclass(member) or inspect.isfunction(member)
    )


def test_supported_core_facade_imports_type_check(tmp_path):
    script = tmp_path / "supported_core_imports.py"
    script.write_text(
        "from typing import Literal, assert_type\n"
        "from pyxsd import Base64Binary, Document, PyXSDError, XSD_NS, XmlParserPolicy\n"
        "from pyxsd.providers import ProviderContext, ProviderProbe\n"
        "from pyxsd.resource_policy import (\n"
        "    MEMORY_SOURCE, ResourceKind, ResourcePolicyError, ResourceRef,\n"
        "    classify_resource, policy_compilation,\n"
        ")\n"
        "from pyxsd.schemaless import (\n"
        "    JsonLimits, NativeJsonValue, encode_json, from_json, xdm_to_native,\n"
        ")\n"
        "from pyxsd.xdm import (\n"
        "    NodeKind, XdmAtomic, XdmDocument, XdmNode, XdmSequence, as_xdm,\n"
        ")\n"
        "from pyxsd.xslt import SerializationParameters, encode_xdm\n"
        "assert_type(XSD_NS, str)\n"
        "assert_type(MEMORY_SOURCE, str)\n"
        "assert_type(classify_resource('local'), ResourceRef)\n"
        "assert_type(encode_json({'value': 1}), str)\n"
        "assert_type(xdm_to_native(as_xdm(1)), NativeJsonValue)\n"
        "assert_type(NodeKind.ELEMENT, Literal[NodeKind.ELEMENT])\n"
        "assert_type(as_xdm(1), XdmSequence)\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--config-file",
            str(ROOT / "pyproject.toml"),
            "--strict",
            "--follow-imports=silent",
            "--cache-dir",
            str(tmp_path / "mypy-cache"),
            "--no-pretty",
            str(script),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.parametrize("name", sorted(PROVIDER_EXPORTS))
def test_provider_exported_objects_resolve(name):
    member = getattr(providers, name)
    assert inspect.isclass(member) or inspect.isfunction(member), name
    assert (
        member.__module__.startswith("pyxsd.providers")
        or member.__module__ == "pyxsd.catalog.errors"
    ), name
    get_type_hints(member)


def test_public_docstrings_have_summaries():
    _assert_summary(catalog)
    _assert_summary(providers)
    for name in sorted(PUBLIC_EXPORTS - TYPE_ALIASES):
        _assert_summary(getattr(catalog, name))
    for name in sorted(PROVIDER_EXPORTS):
        _assert_summary(getattr(providers, name))


def test_public_docstrings_publish_as_rst():
    pytest.importorskip("docutils", reason="docstrings are checked where docs are installed")
    objects = [catalog, providers]
    objects.extend(getattr(catalog, name) for name in sorted(PUBLIC_EXPORTS - TYPE_ALIASES))
    objects.extend(getattr(providers, name) for name in sorted(PROVIDER_EXPORTS))
    _assert_rst_publishes(objects)


def test_bare_imports_have_no_implicit_side_effects(monkeypatch):
    fired = []

    def sentinel(label):
        def deny(*args, **kwargs):
            fired.append(label)
            raise AssertionError(f"a facade import performed {label}")

        return deny

    monkeypatch.setattr(importlib.metadata, "entry_points", sentinel("entry-point enumeration"))
    monkeypatch.setattr(importlib.resources, "files", sentinel("package resource scan"))
    monkeypatch.setattr(socket, "socket", sentinel("socket creation"))
    monkeypatch.setattr(socket, "create_connection", sentinel("network connection"))
    monkeypatch.setattr(subprocess, "Popen", sentinel("process creation"))
    monkeypatch.setattr(os, "system", sentinel("os.system"))
    monkeypatch.setattr(os, "scandir", sentinel("directory scan"))
    monkeypatch.setattr(pathlib.Path, "home", sentinel("home directory scan"))
    monkeypatch.setattr(pathlib.Path, "cwd", sentinel("working directory scan"))

    real_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        root = name.partition(".")[0]
        if root in FORBIDDEN_OPTIONAL_IMPORTS:
            fired.append(f"optional import {name}")
            raise AssertionError(f"a facade import loaded the optional dependency {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    importlib.reload(catalog)
    importlib.reload(providers)
    assert fired == []


def test_facades_publish_no_execution_or_route_stubs():
    names = set(catalog.__all__) | set(providers.__all__)
    allowed = {"ResourceFetcher", "CatalogResolution", "SetupRoute", "SetupRouteStep"}
    assert not {
        name
        for name in names
        if name not in allowed
        and any(fragment in name.lower() for fragment in FORBIDDEN_EXPORT_FRAGMENTS)
    }


def test_public_facades_repeat_offline_resolution_and_lock(tmp_path, _no_real_network):
    provider_modules = frozenset(name for name in sys.modules if name.startswith("pyxsd.providers"))
    manifest = tmp_path / "catalog.toml"
    manifest.write_bytes(MANIFEST)
    cache_dir = tmp_path / "cache"
    transport = FakeTransport({REMOTE_ROOT: response(REMOTE_ROOT, XSD)})
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver())

    first = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(cache_dir))
    policy = CatalogResourcePolicy(first, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)
    views = first.fetch([RESOURCE], store, policy)
    assert transport.requests == [REMOTE_ROOT]
    transport.requests.clear()
    lock = CatalogLock.create(first, PROFILE, aliases=[ALIAS], resources=views)
    assert [str(view.record_id) for view in views] == [RESOURCE]

    lock_path = tmp_path / "lock.json"
    lock_path.write_text(lock.to_json(), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            OFFLINE_SCRIPT,
            str(manifest),
            str(cache_dir),
            str(lock_path),
            PROFILE,
            ALIAS,
            RESOURCE,
        ],
        cwd=ROOT,
        env=dict(
            os.environ,
            PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "src"))),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    runs = json.loads(result.stdout)
    assert len(runs) == 2
    assert runs[0] == runs[1]
    for run in runs:
        assert run["lock"] == lock.to_json()
        assert run["ids"] == [RESOURCE]
        assert run["aliases"] == {ALIAS: SCHEMA}
        assert run["endpoint"] == RESOURCE
        assert run["profile_record"] is True
        assert run["overlay"] is True
        assert run["bytes"] == [sha256(XSD).hexdigest()]
        assert run["requests"] == []
    assert transport.requests == []
    assert (
        frozenset(name for name in sys.modules if name.startswith("pyxsd.providers"))
        == provider_modules
    )
    assert CatalogId.parse(RESOURCE).kind is CatalogKind.RESOURCE
