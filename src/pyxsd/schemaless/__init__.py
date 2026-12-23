"""Schemaless XML, native JSON, and native TOML with explicit XML and JSON projection.

The native TOML value model, its budgets, and its documents share the same
package. Optional JSON Schema and OpenAPI guidance loads only when requested,
so the native XML, native JSON, native TOML, and explicit mapping paths have
no optional import.
"""

from pyxsd.extension_views import NativeLocation, NativeView
from pyxsd.schemaless.document import SchemalessDocument
from pyxsd.schemaless.errors import (
    JsonLimitError,
    JsonParseError,
    JsonSchemaError,
    ScalarTypeError,
    SchemalessParseError,
    TomlLimitError,
    TomlParseError,
    TomlProjectionError,
    XmlMappingError,
    YamlLimitError,
    YamlParseError,
    YamlProjectionError,
)
from pyxsd.schemaless.json_document import JsonDocument, from_data, from_json
from pyxsd.schemaless.json_values import JsonLimits, NativeJsonValue, encode_json
from pyxsd.schemaless.json_xdm import xdm_to_native
from pyxsd.schemaless.mapping import MappingRule, XmlMapping
from pyxsd.schemaless.nodes import NodeMapping, attribute, child, children, text
from pyxsd.schemaless.parser import parse_xml
from pyxsd.schemaless.profile import DocumentProfile, PathProfile, ProfileLimits, TypeCandidate
from pyxsd.schemaless.toml_document import TomlDocument, from_toml, from_toml_data
from pyxsd.schemaless.toml_projection import TomlJsonProjection
from pyxsd.schemaless.toml_values import NativeTomlValue, TomlLimits
from pyxsd.schemaless.tree import SchemalessElement, SchemalessRevision
from pyxsd.schemaless.types import ScalarAdapter, TypePolicy
from pyxsd.schemaless.yaml_document import (
    YamlDocument,
    YamlDocumentReport,
    YamlStream,
    from_yaml,
    from_yaml_stream,
)
from pyxsd.schemaless.yaml_projection import YamlJsonProjection
from pyxsd.schemaless.yaml_values import NativeYamlValue, YamlLimits

__all__ = [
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
]
