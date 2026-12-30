"""The finalized ``pyxsd.schemaless`` package surface and its cold import."""

import os
import subprocess
import sys

import pytest

DESIGNED_PUBLIC_NAMES = frozenset(
    {
        "DocumentProfile",
        "JsonDocument",
        "JsonLimitError",
        "JsonLimits",
        "JsonParseError",
        "JsonSchemaError",
        "MappingRule",
        "NativeJsonValue",
        "NativeLocation",
        "NativeTomlValue",
        "NativeView",
        "NativeYamlValue",
        "NodeMapping",
        "PathProfile",
        "ProfileLimits",
        "ScalarAdapter",
        "ScalarTypeError",
        "SchemalessDocument",
        "SchemalessElement",
        "SchemalessParseError",
        "SchemalessRevision",
        "TomlDocument",
        "TomlJsonProjection",
        "TomlLimitError",
        "TomlLimits",
        "TomlParseError",
        "TomlProjectionError",
        "TypeCandidate",
        "TypePolicy",
        "XmlMapping",
        "XmlMappingError",
        "YamlDocument",
        "YamlDocumentReport",
        "YamlJsonProjection",
        "YamlLimitError",
        "YamlLimits",
        "YamlParseError",
        "YamlProjectionError",
        "YamlStream",
        "attribute",
        "child",
        "children",
        "encode_json",
        "from_data",
        "from_json",
        "from_toml",
        "from_toml_data",
        "from_yaml",
        "from_yaml_stream",
        "parse_xml",
        "text",
        "xdm_to_native",
    }
)

INTERNAL_NAMES = frozenset(
    {
        "_project_json",
        "SchemaGuidance",
        "SchemaOccurrence",
        "compile_openapi_mapping",
        "copy_native_data",
        "copy_toml_data",
        "decode_json",
        "decode_toml",
        "encode_toml",
        "escape_pointer_segment",
        "json_to_xdm",
        "resolve_pointer",
        "toml_to_xdm",
    }
)

COLD_IMPORT_SCRIPT = """
import io
import sys

import pyxsd.schemaless as s

assert "jsonschema" not in sys.modules
assert "referencing" not in sys.modules
assert "yaml" not in sys.modules
assert {
    "parse_xml",
    "from_json",
    "from_data",
    "from_toml",
    "from_toml_data",
    "from_yaml",
    "from_yaml_stream",
    "YamlDocument",
    "YamlStream",
    "YamlLimits",
    "YamlDocumentReport",
    "YamlJsonProjection",
    "NativeYamlValue",
    "TypePolicy",
    "XmlMapping",
} <= set(s.__all__)
document = s.from_json('{"n": 1.5}')
assert document.to_json() == '{"n": 1.5}'
toml = s.from_toml("n = 1.5")
assert toml.to_toml() == "n = 1.5\\n"
assert toml.to_json_document(s.TomlJsonProjection()).to_data() == {"n": 1.5}
assert "jsonschema" not in sys.modules
assert "referencing" not in sys.modules
xml = s.parse_xml(io.StringIO("<r><x>1</x></r>"))
assert xml.to_string() == "<r><x>1</x></r>"
"""


@pytest.fixture(autouse=True)
def _hide_installed_optional_modules(monkeypatch):
    """Make in-process import assertions independent of test collection.

    Other test modules import ``jsonschema`` and ``yaml`` for their own
    fixtures, so a session that has already collected them keeps them in
    ``sys.modules``. ``test_cold_import_in_a_fresh_interpreter`` and the YAML
    dependency blocker prove the real guarantee; this fixture only removes the
    collection-order accident and restores the modules afterwards.
    """
    for name in [
        module for module in sys.modules if module.partition(".")[0] in {"jsonschema", "yaml"}
    ]:
        monkeypatch.delitem(sys.modules, name)


def test_public_schemaless_exports_and_cold_import():
    import pyxsd.schemaless as s

    assert {
        "parse_xml",
        "from_json",
        "from_data",
        "from_toml",
        "from_toml_data",
        "from_yaml",
        "from_yaml_stream",
        "YamlDocument",
        "YamlStream",
        "YamlLimits",
        "TypePolicy",
        "XmlMapping",
    } <= set(s.__all__)
    assert "jsonschema" not in sys.modules  # use a subprocess for reliable cold import
    assert "yaml" not in sys.modules


def test_every_designed_public_name_is_exported_exactly_once():
    import pyxsd.schemaless as s

    assert set(s.__all__) == DESIGNED_PUBLIC_NAMES
    assert len(s.__all__) == len(set(s.__all__))
    for name in DESIGNED_PUBLIC_NAMES:
        assert getattr(s, name) is not None


def test_guidance_and_projection_machinery_stays_private():
    import pyxsd.schemaless as s

    for name in INTERNAL_NAMES:
        assert name not in s.__all__
        assert not hasattr(s, name)
    assert not any(name.startswith("_") for name in s.__all__)


def test_internal_toml_emitter_is_named_only_in_its_module_surface():
    import pyxsd.schemaless as s
    from pyxsd.schemaless import toml_values

    assert set(toml_values.__all__) == {
        "NativeTomlValue",
        "TomlLimits",
        "copy_toml_data",
        "decode_toml",
        "encode_toml",
    }
    assert "encode_toml" not in s.__all__
    assert not hasattr(s, "encode_toml")


def test_cold_import_in_a_fresh_interpreter():
    result = subprocess.run(
        [sys.executable, "-c", COLD_IMPORT_SCRIPT],
        env={**os.environ, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
