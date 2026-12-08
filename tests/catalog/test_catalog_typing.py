import subprocess
import sys
from pathlib import Path
from time import monotonic

ROOT = Path(__file__).resolve().parents[2]

VALID = """\
from collections import UserList
from collections.abc import Mapping
from typing import assert_type

from pyxsd.catalog import (
    ActionSpec, ActionValue, CatalogRef, FileCatalogSource, FormatRecord, NativeScalar,
    NativeValue, ProfileRecord, ProviderRecord, ResourceRecord, SchemaRecord, TransformRecord,
)

resource = ResourceRecord("demo", "file", "1", path="file.xml", sha256="a" * 64,
                          media_type="text/xml", extension_data={"demo": {"items": [1]}})
assert_type(resource.extension_data, Mapping[str, Mapping[str, NativeValue]])
source = FileCatalogSource("catalogs", overrides=["catalog:demo/schema/root@1"])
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
transform = TransformRecord("demo", "load", "1", input="format/doc", output="format/doc",
                            provider="provider/renderer", capability="render",
                            required_bindings=["document"], settings={"stages": [["load"]]})
assert_type(transform.provider, CatalogRef)
provider = ProviderRecord("demo", "renderer", "1", kind="python", distribution="renderer",
                          entry_point="renderer:render", capabilities=["render"],
                          requirements=[{"kind": "python", "distribution": "renderer"}],
                          settings={"flags": [True]})
assert_type(provider.requirements, tuple[Mapping[str, NativeScalar], ...])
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
