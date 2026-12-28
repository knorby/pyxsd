import subprocess
import sys
from pathlib import Path
from time import monotonic

ROOT = Path(__file__).resolve().parents[2]

VALID = """\
from collections import UserList
from collections.abc import Mapping
from typing import Literal, assert_type

from pyxsd.catalog import (
    ActionSpec, ActionValue, BundleReport, Catalog, CatalogId, CatalogRef,
    CatalogResourcePolicy, FileCatalogSource, FormatRecord,
    FormulaPreflight, FormulaRecord, NativeScalar, NativeValue, PackageCatalogSource, ProfileRecord,
    ProviderRecord, ReleaseAsset, ReleaseIndex, RequirementRecord, ResolvedFormula,
    ResourceRecord, SchemaRecord, SetupCandidate,
    SetupInstruction, SetupMode, SetupProvider, SetupReport, SetupResource, SetupRoute,
    SetupRouteStep, TransformMode, TransformRecord,
    VerifiedResourceStore, core_catalog_source, install_bundle, load_release_index, release_url,
)

resource = ResourceRecord("demo", "file", "1", path="file.xml", sha256="a" * 64,
                          media_type="text/xml", extension_data={"demo": {"items": [1]}})
assert_type(resource.extension_data, Mapping[str, Mapping[str, NativeValue]])
source = FileCatalogSource("catalogs", overrides=["catalog:demo/schema/root@1"])
assert_type(core_catalog_source(), PackageCatalogSource)
assert_type(source.path, str)
assert_type(source.overrides, tuple[str, ...])
schema = SchemaRecord("demo", "schema", "1", language="xsd", resource="resource/file@1",
                      engine_settings={"items": [{"depth": [1]}]}, namespaces=UserList(["urn:x"]),
                      suggested_for=["format/doc"])
assert_type(schema.resource, CatalogRef)
assert_type(schema.namespaces, tuple[str, ...])
assert_type(schema.engine_settings, Mapping[str, NativeValue])
format_record = FormatRecord("demo", "doc", "1", representation="xdm-document",
                             resource_bag=["resource/file"], suggested_schemas=["schema/schema"],
                             importer="transform/load", extensions=["xml"])
assert_type(format_record.resource_bag, tuple[CatalogRef, ...])
check = ActionSpec("check", "gate", {"require": ["a"]})
group = ActionSpec("group", "group", {"actions": (check,), "capability_fallback": {"names": ["x"]}})
assert_type(group.values, Mapping[str, ActionValue])
profile = ProfileRecord("demo", "main", "1", source_format="format/doc", actions=[group],
                        bindings=["document"], metadata={"limit": 1})
assert_type(profile.actions, tuple[ActionSpec, ...])
assert_type(profile.metadata, Mapping[str, NativeScalar])
mode = TransformMode("cli", ["catalog:demo/requirement/engine@1"])
assert_type(mode.transport, Literal["in-process", "cli", "runner", "http"])
assert_type(mode.requirements, tuple[CatalogRef, ...])
transform = TransformRecord("demo", "load", "1", input="format/doc", output="format/doc",
                            provider="provider/renderer", capability="render",
                            required_bindings=["document"], settings={"stages": [["load"]]},
                            resources={"stylesheet": "resource/css"},
                            guarantees=["lossless"], modes=[mode])
assert_type(transform.provider, CatalogRef)
assert_type(transform.resources, Mapping[str, CatalogRef])
assert_type(transform.guarantees, tuple[str, ...])
assert_type(transform.modes, tuple[TransformMode, ...])
provider = ProviderRecord("demo", "renderer", "1", kind="python", distribution="renderer",
                          entry_point="renderer:render", capabilities=["render"],
                          requirements=[{"kind": "python", "distribution": "renderer"}],
                          settings={"flags": [True]})
assert_type(provider.requirements, tuple[Mapping[str, NativeScalar], ...])
formula = FormulaRecord("demo", "to-foo", "1", input="format/doc", output="format/html",
                        profile="profile/doc", resources={"stylesheet": "resource/css"},
                        required_bindings=["model"], guarantees=["lossless"],
                        requirements=["requirement/engine"])
assert_type(formula.profile, CatalogRef | None)
assert_type(formula.resources, Mapping[str, CatalogRef])
assert_type(formula.requirements, tuple[CatalogRef, ...])
requirement = RequirementRecord("demo", "engine", "1", layer="python", kind="extra",
                                requires={"distribution": "demo", "extra": "render"},
                                setup={"summary": "Install", "channels": {"apt": "apt install"}})
assert_type(requirement.requires, Mapping[str, NativeValue])
assert_type(requirement.setup, Mapping[str, NativeValue])
asset = ReleaseAsset("demo.tar.zst", "a" * 64, 42)
assert_type(asset.name, str)
assert_type(asset.sha256, str)
assert_type(asset.size, int)
index = ReleaseIndex(1, "v1", "https://example.invalid/releases",
                     {"catalog:demo/formula/to-foo@1": asset})
assert_type(index.version, int)
assert_type(index.assets, Mapping[str, ReleaseAsset])
assert_type(load_release_index(formula), ReleaseIndex | None)
assert_type(release_url(index, "catalog:demo/formula/to-foo@1"), str)
assert_type(release_url(index, CatalogId.parse("catalog:demo/formula/to-foo@1")), str)

def reports(catalog: Catalog, store: VerifiedResourceStore) -> None:
    preflight = FormulaPreflight(catalog, store, platform="linux", search_paths=("/tools",))
    report = preflight.describe(formula)
    assert_type(report, SetupReport)
    assert_type(report.candidates, tuple[SetupCandidate, ...])
    assert_type(report.providers, tuple[SetupProvider, ...])
    assert_type(report.modes, tuple[SetupMode, ...])
    assert_type(report.resources, tuple[SetupResource, ...])
    assert_type(report.resources[0].resource_id, str)
    assert_type(report.resources[0].state,
                Literal["declared", "available", "missing", "incompatible", "unverified"])
    assert_type(report.resources[0].evidence, str)
    assert_type(report.resources[0].instructions, tuple[SetupInstruction, ...])
    assert_type(report.candidates[0].instructions, tuple[SetupInstruction, ...])
    assert_type(report.providers[0].state,
                Literal["declared", "available", "missing", "incompatible", "unverified"])
    assert_type(report.modes[0].state, Literal["declared", "available", "blocked"])
    step = SetupRouteStep("demo:transform/x@1", "in-process", ("demo:requirement/x@1",))
    route = SetupRoute("route-1", "available", (step,), ("format/a@1",), ())
    assert_type(route.id, str)
    assert_type(route.state, Literal["declared", "available", "blocked", "ineligible"])
    assert_type(route.steps, tuple[SetupRouteStep, ...])
    assert_type(route.intermediate_formats, tuple[str, ...])
    assert_type(route.instructions, tuple[SetupInstruction, ...])
    assert_type(route.resource_ids, tuple[str, ...])
    assert_type(preflight.check(formula), SetupReport)
    assert_type(report.routes, tuple[SetupRoute, ...])

def install(catalog: Catalog, store: VerifiedResourceStore,
            policy: CatalogResourcePolicy, resolved: ResolvedFormula) -> None:
    assert_type(
        install_bundle(resolved, catalog=catalog, store=store, policy=policy), BundleReport
    )
"""

INVALID = """\
from pyxsd.catalog import SchemaRecord

SchemaRecord("demo", "schema", "1", language="xsd", resource=5)
"""


def test_mypy_accepts_constructor_inputs_and_preserves_frozen_field_types(tmp_path):
    cache = tmp_path / "mypy-cache"
    valid = tmp_path / "valid.py"
    invalid = tmp_path / "invalid.py"
    valid.write_text(VALID, encoding="utf-8")
    invalid.write_text(INVALID, encoding="utf-8")
    command = [
        sys.executable,
        "-m",
        "mypy",
        "--config-file",
        str(ROOT / "pyproject.toml"),
        "--strict",
        "--follow-imports=silent",
        "--cache-dir",
        str(cache),
        "--no-pretty",
    ]
    deadline = monotonic() + 60
    checked = subprocess.run(
        [*command, str(valid)], cwd=ROOT, capture_output=True, text=True, timeout=60, check=False
    )
    rejected = subprocess.run(
        [*command, str(invalid)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=max(0.01, deadline - monotonic()),
        check=False,
    )
    assert rejected.returncode == 1, rejected.stdout + rejected.stderr
    assert 'Argument "resource" to "SchemaRecord"' in rejected.stdout
    assert "[arg-type]" in rejected.stdout
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert "Success: no issues found" in checked.stdout
