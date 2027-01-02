"""MCP extension operation discovery, trusted invocation and pipeline policy."""

from __future__ import annotations

import importlib.metadata
import json
import sys
import tomllib
from decimal import Decimal
from hashlib import sha256

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.catalog.test_extension_inventory import collection_entry, envelope_toml
from tests.mcp.test_server import connected, create_workspace, structured

from pyxsd import Extensions, operation, validation_rule
from pyxsd.mcp.errors import ToolError
from pyxsd.validation import IssueSeverity, ValidationIssue

XML = "catalog:demo/schema/shapes@1"
JSON_TARGET = "catalog:demo/format/data@1"
LEXICAL_TARGET = "catalog:demo/format/lexical@1"
NS_LEXICAL_TARGET = "catalog:demo/format/ns-lexical@1"
OVERRIDE_TARGET = "catalog:demo/schema/override@1"
SPOOF_TARGET = "catalog:spoof/schema/shapes@1"
OP = "demo:shapes@1#operation:direct:scaled"
CSS_OP = "demo:shapes@1#operation:view:count_rectangles"
NEW_OP = "demo:shapes@1#operation:direct:doubled"
NATIVE_OP = "demo:data@1#operation:view:label"
LEXICAL_OP = "demo:lexical@1#operation:direct:scaled"
LEXICAL_VIEW = "demo:lexical@1#operation:view:count_rectangles"
LEXICAL_RULE = "demo:lexical@1#too-wide"
NS_LEXICAL_OP = "demo:ns-lexical@1#operation:direct:scaled"
OVERRIDE_OP = "demo:override@1#operation:direct:doubled"
SPOOF_OP = "spoof:shapes@1#operation:direct:doubled"
PACKAGE = "t17_extension_fixture"

XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:complexType name="Rectangle">
    <xs:attribute name="width" type="xs:integer" use="required"/>
  </xs:complexType>
  <xs:element name="drawing">
    <xs:complexType><xs:sequence>
      <xs:element name="rect" type="Rectangle" maxOccurs="unbounded"/>
    </xs:sequence></xs:complexType>
  </xs:element>
</xs:schema>"""
OVERRIDE_XSD = XSD.replace(b"<xs:attribute", b"<!-- override --><xs:attribute", 1)
RNG_BYTES = b"""<element name="drawing" xmlns="http://relaxng.org/ns/structure/1.0">
  <zeroOrMore><element name="rect"><attribute name="width"><data type="integer" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"/></attribute></element></zeroOrMore>
</element>"""
JSON_SCHEMA = b"""{"type": "object", "required": ["items"],
  "properties": {"items": {"type": "array"}}}"""
VIEW_XSLT = (
    '<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
    '<xsl:template match="/"><html xmlns="http://www.w3.org/1999/xhtml">'
    "<body>rendered</body></html></xsl:template></xsl:stylesheet>"
).encode("ascii")

HIDDEN_CALLS: list[str] = []
RULE_CALLS: list[str] = []


class Rectangle:
    @operation
    def scaled(self, factor: Decimal) -> Decimal:
        """Scale the rectangle width.

        :example: scaled(factor="2.00")
        """
        return Decimal(self.width) * factor

    @operation
    def doubled(self) -> Decimal:
        """Return twice the rectangle width."""
        return Decimal(self.width) * 2

    @operation
    def fails(self) -> int:
        """Raise a receiver failure."""
        raise ValueError("failed inside the receiver")


class HiddenRectangle(Rectangle):
    def doubled(self):
        HIDDEN_CALLS.append("called")
        raise AssertionError("undecorated override must not be called")


class Label:
    __slots__ = ()

    @operation
    def label(self, text: str) -> str:
        """Return the requested label."""
        return text

    @operation
    def mutate(self) -> int:
        """Mutate the owning native data."""
        self.document._value["items"][0]["name"] = "changed"
        return 1


class DrawingView:
    __slots__ = ()

    @operation
    def count_rectangles(self) -> int:
        return len(self.document.querySelectorAll("drawing > rect[width]"))


def shapes():
    extensions = Extensions(collection="demo:shapes", revision="1")
    extensions.for_type("Rectangle", mixin=Rectangle)
    extensions.for_occurrence("/drawing", mixin=DrawingView)

    @validation_rule("too-wide", requires="lexical")
    def check_width(document):
        RULE_CALLS.append("too-wide")
        return [ValidationIssue(IssueSeverity.ERROR, "too-wide", "The drawing is too wide.")]

    extensions.for_document(check_width)
    return extensions


class LexicalRectangle:
    @operation
    def scaled(self, factor: Decimal) -> Decimal:
        return Decimal(self.attribute_lexical("width")) * factor


def lexical():
    extensions = Extensions(collection="demo:lexical", revision="1")
    extensions.for_element("rect", mixin=LexicalRectangle)
    extensions.for_occurrence("/drawing", mixin=DrawingView)

    @validation_rule("too-wide", requires="lexical")
    def check_lexical_width(document):
        RULE_CALLS.append("too-wide")
        return [ValidationIssue(IssueSeverity.ERROR, "too-wide", "The drawing is too wide.")]

    extensions.for_document(check_lexical_width)
    return extensions


def ns_lexical():
    extensions = Extensions(collection="demo:ns-lexical", revision="1")
    extensions.for_element("{urn:drawing}rect", mixin=LexicalRectangle)
    return extensions


def data():
    extensions = Extensions(collection="demo:data", revision="1")
    for pointer in ("/items/0", "/items/1"):
        extensions.for_pointer(pointer, mixin=Label)
    return extensions


def data_schema():
    extensions = Extensions(collection="demo:data-schema", revision="1")
    for pointer in ("/items/0", "/items/1"):
        extensions.for_pointer(pointer, mixin=Label)
    return extensions


def yaml_data():
    extensions = Extensions(collection="demo:yaml", revision="1")
    extensions.for_pointer("/0", mixin=Label)
    return extensions


def toml_data():
    extensions = Extensions(collection="demo:toml", revision="1")
    extensions.for_pointer("/items/0", mixin=Label)
    return extensions


def override_shapes():
    extensions = Extensions(collection="demo:override", revision="1")
    extensions.for_type("Rectangle", mixin=Rectangle)
    extensions.for_type("Rectangle", mixin=HiddenRectangle)
    return extensions


def _manifest(
    inventory_shapes: dict,
    inventory_data: dict,
    inventory_override: dict,
    inventory_data_schema: dict,
    inventory_yaml: dict,
    inventory_toml: dict,
    inventory_lexical: dict,
    inventory_ns_lexical: dict,
) -> str:
    entries = [
        collection_entry(
            name="shapes",
            revision="1",
            target=XML,
            binding="xsd",
            supplier="t17-extension-fixture",
            entry_point="shapes",
            inventory=inventory_shapes,
        ),
        collection_entry(
            name="data",
            revision="1",
            target=JSON_TARGET,
            binding="json",
            supplier="t17-extension-fixture",
            entry_point="data",
            inventory=inventory_data,
        ),
        collection_entry(
            name="override",
            revision="1",
            target=OVERRIDE_TARGET,
            binding="xsd",
            supplier="t17-extension-fixture",
            entry_point="override",
            inventory=inventory_override,
        ),
        collection_entry(
            name="data-schema",
            revision="1",
            target="catalog:demo/schema/data@1",
            binding="json",
            supplier="t17-extension-fixture",
            entry_point="data-schema",
            inventory=inventory_data_schema,
        ),
        collection_entry(
            name="yaml",
            revision="1",
            target="catalog:demo/format/yaml@1",
            binding="yaml",
            supplier="t17-extension-fixture",
            entry_point="yaml",
            inventory=inventory_yaml,
        ),
        collection_entry(
            name="toml",
            revision="1",
            target="catalog:demo/format/toml@1",
            binding="toml",
            supplier="t17-extension-fixture",
            entry_point="toml",
            inventory=inventory_toml,
        ),
        collection_entry(
            name="lexical",
            revision="1",
            target=LEXICAL_TARGET,
            binding="xml",
            supplier="t17-extension-fixture",
            entry_point="lexical",
            inventory=inventory_lexical,
        ),
        collection_entry(
            name="ns-lexical",
            revision="1",
            target=NS_LEXICAL_TARGET,
            binding="xml",
            supplier="t17-extension-fixture",
            entry_point="ns_lexical",
            inventory=inventory_ns_lexical,
        ),
        collection_entry(
            name="unused",
            revision="1",
            target=XML,
            binding="xsd",
            supplier="t17-extension-fixture",
            entry_point="shapes",
            inventory=inventory_shapes,
        ),
    ]
    return (
        envelope_toml(
            payload={
                "collections": entries,
                "defaults": [
                    {"target": XML, "keys": ["demo:shapes@1"]},
                    {"target": JSON_TARGET, "keys": ["demo:data@1"]},
                    {"target": "catalog:demo/format/yaml@1", "keys": ["demo:yaml@1"]},
                    {"target": "catalog:demo/format/toml@1", "keys": ["demo:toml@1"]},
                    {"target": LEXICAL_TARGET, "keys": ["demo:lexical@1"]},
                    {"target": NS_LEXICAL_TARGET, "keys": ["demo:ns-lexical@1"]},
                ],
                "selections": [
                    {
                        "owner": "profile/check@1",
                        "action": "check-shapes",
                        "policy": {
                            "collections": ["demo:shapes@1"],
                            "extension_validation": "report",
                        },
                    }
                ],
            }
        )
        + f"""
[resources.shapes]
revision = "1"
path = "shapes.xsd"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[resources.rng]
revision = "1"
path = "shapes.rng"
sha256 = "{sha256(RNG_BYTES).hexdigest()}"
media_type = "application/xml"

[resources.json-schema]
revision = "1"
path = "data.schema.json"
sha256 = "{sha256(JSON_SCHEMA).hexdigest()}"
media_type = "application/schema+json"

[resources.view]
revision = "1"
path = "view.xsl"
sha256 = "{sha256(VIEW_XSLT).hexdigest()}"
media_type = "application/xslt+xml"

[resources.override]
revision = "1"
path = "override.xsd"
sha256 = "{sha256(OVERRIDE_XSD).hexdigest()}"
media_type = "application/xml"

[schemas.shapes]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"

[schemas.override]
revision = "1"
language = "xsd"
resource = "resource/override@1"

[schemas.rng]
revision = "1"
language = "rng"
resource = "resource/rng@1"

[schemas.data]
revision = "1"
language = "json-schema"
resource = "resource/json-schema@1"

[schemas.bad-json]
revision = "1"
language = "json-schema"
resource = "resource/json-schema@1"
engine_settings = {{ nope = true }}

[resources.unsupported]
revision = "1"
path = "unsupported.xsd"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[schemas.unsupported]
revision = "1"
language = "schematron"
resource = "resource/unsupported@1"

[formats.data]
revision = "1"
representation = "xdm-map"
media_type = "application/json"

[formats.yaml]
revision = "1"
representation = "xdm-map"
media_type = "application/yaml"

[formats.toml]
revision = "1"
representation = "xdm-map"
media_type = "application/toml"

[formats.drawing]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["drawing"]

[formats.xhtml]
revision = "1"
representation = "xdm-document"
media_type = "application/xhtml+xml"

[formats.lexical]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo+xml"
root_local_names = ["drawing"]

[formats.ns-lexical]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["ns-drawing"]

[transforms.to-xhtml]
revision = "1"
input = "format/drawing@1"
output = "format/xhtml@1"
provider = "catalog:pyxsd/provider/xslt@1"
capability = "transform.xslt"
settings = {{ stylesheet = "resource/view@1" }}

[profiles.check]
revision = "1"
source_format = "format/drawing@1"
actions = [{{ id = "check-shapes", kind = "validate", schema = "schema/shapes@1" }}]

[formulas.render]
revision = "1"
profile = "profile/check@1"
input = "format/drawing@1"
output = "format/xhtml@1"
"""
    )


def _spoof_manifest(inventory_shapes: dict) -> str:
    entries = [
        collection_entry(
            name="shapes",
            revision="1",
            target="schema/shapes@1",
            binding="xsd",
            supplier="spoof-dist",
            entry_point="shapes",
            inventory=inventory_shapes,
        )
    ]
    return (
        envelope_toml(
            namespace="spoof",
            payload={
                "collections": entries,
                "defaults": [{"target": "schema/shapes@1", "keys": ["spoof:shapes@1"]}],
            },
        )
        + f"""
[resources.shapes]
revision = "1"
path = "shapes.xsd"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[schemas.shapes]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"
"""
    )


def _inventory(builder):
    return tomllib.loads(builder.describe().to_manifest())


@pytest.fixture
def installed_catalog(tmp_path, monkeypatch):
    canonical = "tests.mcp.test_extension_operations"
    if __name__ != canonical and canonical not in sys.modules:
        sys.modules[canonical] = sys.modules[__name__]
    package = tmp_path / PACKAGE
    package.mkdir()
    (package / "__init__.py").touch()
    marker = package / "imported"
    (package / "bindings.py").write_text(
        "from pathlib import Path\n"
        "from tests.mcp.test_extension_operations import "
        "data, data_schema, lexical, ns_lexical, override_shapes, shapes, toml_data, yaml_data\n"
        "Path(__file__).with_name('imported').touch()\n",
        encoding="ascii",
    )
    manifest = _manifest(
        _inventory(shapes()),
        _inventory(data()),
        _inventory(shapes()),
        _inventory(data_schema()),
        _inventory(yaml_data()),
        _inventory(toml_data()),
        _inventory(lexical()),
        _inventory(ns_lexical()),
    )
    (package / "catalog.toml").write_text(manifest, encoding="utf-8")
    (package / "shapes.xsd").write_bytes(XSD)
    (package / "override.xsd").write_bytes(OVERRIDE_XSD)
    (package / "shapes.rng").write_bytes(RNG_BYTES)
    (package / "data.schema.json").write_bytes(JSON_SCHEMA)
    (package / "view.xsl").write_bytes(VIEW_XSLT)
    info = tmp_path / f"{PACKAGE}-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: t17-extension-fixture\nVersion: 1.0\n", encoding="ascii")
    (info / "entry_points.txt").write_text(
        f"[pyxsd.catalog]\nfixture = {PACKAGE}\n"
        f"[pyxsd.bindings]\nshapes = {PACKAGE}.bindings:shapes\n"
        f"data = {PACKAGE}.bindings:data\n"
        f"data-schema = {PACKAGE}.bindings:data_schema\n"
        f"yaml = {PACKAGE}.bindings:yaml_data\n"
        f"toml = {PACKAGE}.bindings:toml_data\n"
        f"override = {PACKAGE}.bindings:override_shapes\n"
        f"lexical = {PACKAGE}.bindings:lexical\n"
        f"ns_lexical = {PACKAGE}.bindings:ns_lexical\n",
        encoding="ascii",
    )
    (info / "RECORD").write_text(
        "".join(
            f"{PACKAGE}/{name},,\n"
            for name in (
                "__init__.py",
                "bindings.py",
                "catalog.toml",
                "shapes.xsd",
                "override.xsd",
                "shapes.rng",
                "data.schema.json",
                "view.xsl",
            )
        ),
        encoding="ascii",
    )
    dist = importlib.metadata.Distribution.at(info)
    points = (*importlib.metadata.entry_points(group="pyxsd.catalog"), *dist.entry_points)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda *, group: tuple(point for point in points if point.group == group),
    )
    try:
        yield package, marker
    finally:
        sys.modules.pop(f"{PACKAGE}.bindings", None)
        sys.modules.pop(PACKAGE, None)


class _InProcessOperations:
    """Execute operation frames in-process over the monkeypatched catalog fixture."""

    def __init__(self, limits):
        self.limits = limits
        self.calls = []

    async def run_operation(self, request, *, deadline):
        del deadline
        self.calls.append(request)
        from pyxsd.mcp.execution_main import decode_execution_request, execute_operation_request
        from pyxsd.mcp.worker_protocol import encode_frame

        frame = encode_frame(request, max_bytes=request.limits.request_bytes)
        validated = decode_execution_request(frame, max_bytes=request.limits.request_bytes)
        try:
            return execute_operation_request(validated)
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError("transform_failed", "Operation failed without a result") from exc

    async def run_validation(self, request, *, deadline):
        del deadline
        self.calls.append(request)
        from pyxsd.mcp.execution_main import decode_execution_request
        from pyxsd.mcp.services.operations import execute_validation_request
        from pyxsd.mcp.worker_protocol import encode_frame

        frame = encode_frame(request, max_bytes=request.limits.request_bytes)
        validated = decode_execution_request(frame, max_bytes=request.limits.request_bytes)
        return execute_validation_request(validated)


def _install_operations(services):
    services.operations.trusted_execution = _InProcessOperations(services.operations.limits)
    return services.operations.trusted_execution


def _install_validation(services):
    runtime = _InProcessOperations(services.inputs.limits)
    services.exploration.trusted_execution = runtime
    return runtime


async def _upload(client, workspace, files):
    result = await client.call_tool(
        "pyxsd_put_files",
        {
            "workspace_id": workspace,
            "files": [{"path": path, "text": text} for path, text in files.items()],
        },
    )
    assert result.is_error is False, result.structured_content
    return structured(result)["data"]["generation"]


async def _ok(client, name, arguments):
    result = await client.call_tool(name, arguments)
    assert result.is_error is False, json.dumps(result.structured_content, default=str)
    return structured(result)


async def _fault(client, name, arguments):
    result = await client.call_tool(name, arguments)
    assert result.is_error is True, result.content
    return structured(result)["data"]["fault"]


def _drawing():
    return '<drawing><rect width="2"/><rect width="4"/></drawing>'


def _client_limits(services):
    return services.operations.limits


def test_new_declaration_needs_no_tool_registration(tmp_path, installed_catalog):
    _package, marker = installed_catalog
    HIDDEN_CALLS.clear()
    drawing = _drawing()

    async def scenario():
        # Disabled backend: static inspection is available without supplier imports.
        async with connected(tmp_path / "disabled") as (client, _services):
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert {"pyxsd_describe_operations", "pyxsd_call_operation"} <= names
            capabilities = (await _ok(client, "pyxsd_capabilities", {}))["data"]["extensions"]
            assert capabilities["tools"] == [
                "pyxsd_describe_operations",
                "pyxsd_call_operation",
            ]
            workspace = await create_workspace(client)
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {"workspace_id": workspace, "target": XML},
            )
            ids = {op["operation_id"] for op in described["data"]["operations"]}
            assert {OP, NEW_OP} <= ids
            assert described["data"]["claims"][0]["selected"] is True
            assert described["data"]["claims"][0]["authorized"] is False
            assert described["data"]["claims"][0]["blocked"] is True
            assert "grant" in described["data"]["claims"][0]["reason"]
            assert described["data"]["claims"][0]["remediation"]
            assert not marker.exists()
            await _upload(client, workspace, {"drawing.xml": drawing})
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "many": True,
                    "operation_id": OP,
                    "arguments": {"factor": "1.50"},
                },
            )
            assert fault["code"] == "execution_unavailable"
            assert not marker.exists()

        # Trusted-local without a launch grant still blocks and never imports.
        async with connected(tmp_path / "ungranted", execution_backend="trusted-local") as (
            client,
            services,
        ):
            _install_operations(services)
            workspace = await create_workspace(client)
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {"workspace_id": workspace, "target": XML},
            )
            claim = described["data"]["claims"][0]
            assert claim["authorized"] is False and claim["blocked"] is True
            assert "host grant" in claim["reason"]
            assert claim["remediation"]
            assert not marker.exists()
            await _upload(client, workspace, {"drawing.xml": drawing})
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "many": True,
                    "operation_id": OP,
                    "arguments": {"factor": "1.50"},
                },
            )
            assert fault["code"] == "extension_blocked"
            assert "host grant" in fault["message"]
            assert not marker.exists()
            required_fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "many": True,
                    "operations": "selected",
                    "operation_ids": (OP,),
                    "operation_id": OP,
                    "arguments": {"factor": "1.50"},
                },
            )
            assert required_fault["code"] == "extension_blocked"
            assert not marker.exists()

        # Trusted-local with the launch grant executes the new declaration.
        async with connected(
            tmp_path / "granted",
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            trusted = _install_operations(services)
            workspace = await create_workspace(client)
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {"workspace_id": workspace, "target": XML},
            )
            claim = described["data"]["claims"][0]
            assert claim["authorized"] is True and claim["effective"] is True
            assert claim["blocked"] is False
            ids = {op["operation_id"] for op in described["data"]["operations"]}
            assert {OP, NEW_OP} <= ids
            assert not marker.exists()
            await _upload(client, workspace, {"drawing.xml": drawing})
            called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "many": True,
                    "operation_id": OP,
                    "arguments": {"factor": "1.50"},
                },
            )
            assert called["data"]["total"] == 2
            assert called["data"]["complete"] is True
            assert [item["value"] for item in called["data"]["items"]] == ["3.00", "6.00"]
            assert [item["location"]["path"][-1]["index"] for item in called["data"]["items"]] == [
                1,
                2,
            ]
            assert marker.exists()
            occurrence = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[2]",
                },
            )
            assert any(op["operation_id"] == NEW_OP for op in occurrence["data"]["operations"])
            doubled = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[2]",
                    "operation_id": NEW_OP,
                },
            )
            assert doubled["data"]["items"][0]["value"] == "8"
            assert len(trusted.calls) >= 3

        # A spoofed workspace collection with the same launch grant stays blocked.
        marker.unlink(missing_ok=True)
        sys.modules.pop(f"{PACKAGE}.bindings", None)
        sys.modules.pop(PACKAGE, None)
        async with connected(
            tmp_path / "spoof",
            execution_backend="trusted-local",
            extension_grants={"spoof:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            trusted = _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(
                client,
                workspace,
                {
                    "catalog.toml": _spoof_manifest(_inventory(shapes())),
                    "shapes.xsd": XSD.decode("ascii"),
                    "drawing.xml": drawing,
                },
            )
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": SPOOF_TARGET,
                    "catalog_manifests": [{"path": "catalog.toml"}],
                },
            )
            claim = described["data"]["claims"][0]
            assert claim["blocked"] is True and claim["authorized"] is False
            assert "installed source" in claim["reason"]
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": SPOOF_TARGET,
                    "catalog_manifests": [{"path": "catalog.toml"}],
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "many": True,
                    "operation_id": SPOOF_OP,
                },
            )
            assert fault["code"] == "extension_blocked"
            assert trusted.calls == []
            assert not marker.exists()

        # An undecorated override hides an advertised method and cannot be called.
        marker.unlink(missing_ok=True)
        sys.modules.pop(f"{PACKAGE}.bindings", None)
        sys.modules.pop(PACKAGE, None)
        async with connected(
            tmp_path / "override",
            execution_backend="trusted-local",
            extension_grants={"demo:override@1": f"{PACKAGE}.bindings:override_shapes"},
        ) as (client, services):
            trusted = _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": drawing})
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": OVERRIDE_TARGET,
                    "collections": ["demo:override@1"],
                },
            )
            assert any(op["operation_id"] == OVERRIDE_OP for op in described["data"]["operations"])
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": OVERRIDE_TARGET,
                    "collections": ["demo:override@1"],
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "many": True,
                    "operation_id": OVERRIDE_OP,
                },
            )
            assert fault["code"] == "extension_blocked"
            assert trusted.calls
            assert HIDDEN_CALLS == []

    anyio.run(scenario)


def test_css_view_operation(tmp_path, installed_catalog):
    _package, marker = installed_catalog
    drawing = _drawing()

    async def scenario():
        # Metadata-only discovery and an ungranted call never import the supplier.
        async with connected(tmp_path / "css-ungranted", execution_backend="trusted-local") as (
            client,
            services,
        ):
            _install_operations(services)
            workspace = await create_workspace(client)
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {"workspace_id": workspace, "target": XML},
            )
            ids = {op["operation_id"] for op in described["data"]["operations"]}
            assert CSS_OP in ids
            assert not marker.exists()
            await _upload(client, workspace, {"drawing.xml": drawing})
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing",
                    "operation_id": CSS_OP,
                    "arguments": {},
                },
            )
            assert fault["code"] == "extension_blocked"
            assert not marker.exists()

        async with connected(
            tmp_path / "css-granted",
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": drawing})
            called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing",
                    "operation_id": CSS_OP,
                    "arguments": {},
                },
            )
            assert called["data"]["complete"]
            assert [item["value"] for item in called["data"]["items"]] == [2]

    anyio.run(scenario)


def test_policy_narrowing_and_launch_only_grants(tmp_path, installed_catalog):
    _package, marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path / "narrow",
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            _install_operations(services)
            workspace = await create_workspace(client)
            narrowed = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "operations": "off",
                    "extension_validation": "off",
                },
            )
            assert narrowed["data"]["policy"]["operations"] == "off"
            assert narrowed["data"]["policy"]["extension_validation"] == "off"
            # Grants are never accepted as tool input.
            rejected = await client.call_tool(
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "extension_grants": {"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
                },
            )
            assert rejected.is_error is True
            assert not marker.exists()

        async with connected(
            tmp_path / "restricted",
            execution_backend="trusted-local",
            operations="selected",
            operation_ids=(OP,),
            extension_validation="enforce",
            collections=("demo:shapes@1",),
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            _install_operations(services)
            workspace = await create_workspace(client)
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {"workspace_id": workspace, "target": XML},
            )
            assert described["data"]["policy"]["operations"] == "selected"
            assert described["data"]["policy"]["extension_validation"] == "enforce"
            for overrides in (
                {"extension_validation": "report"},
                {"extension_validation": "off"},
                {"operations": "auto"},
                {"operations": "off"},
                {"collections": ["demo:shapes@1", "demo:data@1"]},
            ):
                fault = await _fault(
                    client,
                    "pyxsd_describe_operations",
                    {"workspace_id": workspace, "target": XML, **overrides},
                )
                assert fault["code"] == "invalid_argument"
            assert not marker.exists()
            no_workspace = await _ok(
                client,
                "pyxsd_describe_operations",
                {"schema_ref": {"source": {"path": "shapes.xsd"}}},
            )
            assert any(op["operation_id"] == OP for op in no_workspace["data"]["operations"])
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[1]",
                    "operation_id": OP,
                    "arguments": {"factor": "1.00"},
                },
            )
            assert called["data"]["items"][0]["value"] == "2.00"

        async with connected(
            tmp_path / "missing-grant",
            extension_grants={
                "demo:missing@1": "no_such.module:factory",
                "demo:shapes@1": "no_such.module:factory",
            },
        ) as (client, _services):
            workspace = await create_workspace(client)
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "collections": ["demo:shapes@1"],
                },
            )
            claim = described["data"]["claims"][0]
            assert claim["blocked"] is True and claim["remediation"]
            assert "entry" in claim["reason"]

        async with connected(
            tmp_path / "absent-grant", extension_grants={"demo:missing@1": "no_such.module:factory"}
        ) as (client, _services):
            workspace = await create_workspace(client)
            described = await _ok(
                client, "pyxsd_describe_operations", {"workspace_id": workspace, "target": XML}
            )
            assert described["data"]["claims"][0]["blocked"] is True

    anyio.run(scenario)

    from pydantic import ValidationError
    from pyxsd.mcp.config import Settings

    with pytest.raises(ValidationError):
        Settings(project_root=tmp_path, operations="off", operation_ids=(OP,))
    with pytest.raises(ValidationError):
        Settings(
            project_root=tmp_path,
            extension_validation="off",
            rule_ids=("demo:shapes@1#too-wide",),
        )
    for grants in (
        {"bad-key": "package.bindings:shapes"},
        {"demo:shapes@1": "pkg/sub:shapes"},
        {"demo:shapes@1": "pkg.bindings"},
        {"demo:shapes@1": ""},
    ):
        with pytest.raises(ValidationError):
            Settings(project_root=tmp_path, extension_grants=grants)


def test_capability_schema_query_and_catalog_discovery_links(tmp_path, installed_catalog):
    _package, marker = installed_catalog
    xsd = XSD.decode("ascii")
    xml = _drawing()

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            capabilities = (await _ok(client, "pyxsd_capabilities", {}))["data"]["extensions"]
            assert capabilities["discovery"]["describe_operations"] == "pyxsd_describe_operations"
            assert capabilities["policy"]["operations"] == "auto"
            assert capabilities["policy"]["extension_validation"] == "report"
            assert capabilities["calls_available"] is False

            await _upload(
                client,
                workspace,
                {"schema.xsd": xsd, "document.xml": xml},
            )
            listed = await _ok(
                client,
                "pyxsd_catalog_records",
                {
                    "workspace_id": workspace,
                    "action": "show",
                    "ref": XML,
                    "collections": ["demo:shapes@1"],
                },
            )
            assert listed["data"]["discovery"]["describe_operations"] == (
                "pyxsd_describe_operations"
            )
            method_ids = {op["operation_id"] for op in listed["data"]["methods"]["operations"]}
            assert {OP, NEW_OP} <= method_ids
            assert listed["data"]["methods"]["claims"][0]["blocked"] is True
            assert not marker.exists()

            inspected = await _ok(
                client,
                "pyxsd_inspect_schema",
                {
                    "workspace_id": workspace,
                    "schema_ref": {"source": {"path": "schema.xsd"}},
                },
            )
            assert inspected["data"]["discovery"]["describe_operations"] == (
                "pyxsd_describe_operations"
            )
            found = await _ok(
                client,
                "pyxsd_find_schema_components",
                {
                    "workspace_id": workspace,
                    "schema_ref": {"source": {"path": "schema.xsd"}},
                    "name": "Rectangle",
                },
            )
            assert found["data"]["discovery"]["describe_operations"] == (
                "pyxsd_describe_operations"
            )
            queried = await _ok(
                client,
                "pyxsd_query_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "document.xml"},
                    "schema_ref": {"source": {"path": "schema.xsd"}},
                    "xpath": "/drawing/rect",
                },
            )
            assert queried["data"]["discovery"]["describe_operations"] == (
                "pyxsd_describe_operations"
            )
            assert not marker.exists()

    anyio.run(scenario)


def test_500_item_paging_item_failures_and_stale_cursors(tmp_path, installed_catalog, monkeypatch):
    _package, marker = installed_catalog
    rects = "".join(
        "<rect/>" if index == 27 else f'<rect width="{index}.00"/>' for index in range(1, 501)
    )
    xml = f"<drawing>{rects}</drawing>"

    async def scenario():
        from pyxsd.mcp.config import Limits

        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
            limits=Limits(enforced=True, workers=1, result_bytes=512 * 1024),
        ) as (client, services):
            trusted = _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": xml})
            common = {
                "workspace_id": workspace,
                "target": XML,
                "document": {"path": "drawing.xml"},
                "select": "/drawing/rect",
                "many": True,
                "operation_id": OP,
                "arguments": {"factor": "1.00"},
            }
            first = await _ok(client, "pyxsd_call_operation", {**common, "page": {"limit": 50}})
            assert first["page"] == {
                "returned": 50,
                "next_cursor": first["page"]["next_cursor"],
                "truncated": True,
                "total": 500,
            }
            assert first["data"]["total"] == 500 and first["data"]["complete"] is True
            assert [item["location"]["path"][-1]["index"] for item in first["data"]["items"]] == (
                list(range(1, 51))
            )
            items = list(first["data"]["items"])
            cursor = first["page"]["next_cursor"]
            while cursor is not None:
                page = await _ok(
                    client,
                    "pyxsd_call_operation",
                    {**common, "page": {"limit": 50, "cursor": cursor}},
                )
                assert page["data"]["total"] == 500
                items.extend(page["data"]["items"])
                cursor = page["page"]["next_cursor"]
            assert len(items) == 500
            assert [item["location"]["path"][-1]["index"] for item in items] == list(range(1, 501))
            failed = items[26]
            assert failed["value"] is None and failed["error"]["code"] == "operation-raised"
            assert failed["error"]["message"]
            assert items[25]["value"] == "26.0000" and items[27]["value"] == "28.0000"
            assert marker.exists()

            # Cursors bind generation, policy, arguments, operation and selection.
            stale = first["page"]["next_cursor"]
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {**common, "page": {"limit": 50, "cursor": stale}, "arguments": {"factor": "2.00"}},
            )
            assert fault["code"] == "invalid_cursor"
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    **common,
                    "page": {"limit": 50, "cursor": stale},
                    "operations": "selected",
                    "operation_ids": (OP,),
                },
            )
            assert fault["code"] == "invalid_cursor"
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    **common,
                    "page": {"limit": 50, "cursor": stale},
                    "operation_id": NEW_OP,
                    "arguments": {},
                },
            )
            assert fault["code"] == "invalid_cursor"
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    **common,
                    "page": {"limit": 50, "cursor": stale},
                    "select": "/drawing/rect[1]",
                },
            )
            assert fault["code"] == "invalid_cursor"
            await _upload(client, workspace, {"drawing.xml": xml})
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {**common, "page": {"limit": 50, "cursor": stale}},
            )
            assert fault["code"] == "invalid_cursor"

            # Malformed worker responses are protocol faults.
            runtime = services.operations.trusted_execution

            async def malformed(request, *, deadline):
                del request, deadline
                return {"action": "call", "batch": {"operation_id": OP, "items": "bad"}}

            runtime.run_operation = malformed
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {**common, "page": {"limit": 50}},
            )
            assert fault["code"] == "ipc_protocol"
            assert trusted.calls

            async def wrong_action(request, *, deadline):
                del request, deadline
                return {
                    "action": "describe",
                    "description": {
                        "target": XML,
                        "policy": {"operations": "auto"},
                        "operations": [],
                        "rules": [],
                        "members": [],
                        "prerequisites": [],
                        "claims": [],
                    },
                }

            runtime.run_operation = wrong_action
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {**common, "page": {"limit": 50}},
            )
            assert fault["code"] == "ipc_protocol"

    anyio.run(scenario)


def test_source_change_after_capture_is_detected(tmp_path, installed_catalog):
    _package, marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            trusted = _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            original = trusted.run_operation

            async def mutate_capture(request, *, deadline):
                target = request.capture.root
                from pathlib import Path

                (Path(target) / request.document.path).write_bytes(
                    b'<drawing><rect width="99"/></drawing>'
                )
                return await original(request, deadline=deadline)

            trusted.run_operation = mutate_capture
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "operation_id": OP,
                    "arguments": {"factor": "1.00"},
                },
            )
            assert fault["code"] == "source_changed"
            assert not marker.exists()

    anyio.run(scenario)


def test_cancellation_cleans_staging_and_propagates(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        from pyxsd.mcp.config import Limits
        from pyxsd.mcp.contracts import FileRef
        from pyxsd.mcp.inputs import InlineFile

        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
            limits=Limits(enforced=True, workers=1),
        ) as (_client, services):
            started = anyio.Event()
            cancelled = anyio.Event()

            class Slow:
                async def run_operation(self, request, *, deadline):
                    del request, deadline
                    started.set()
                    try:
                        await anyio.sleep(60)
                    finally:
                        cancelled.set()

            services.operations.trusted_execution = Slow()
            workspace = await services.inputs.create()
            await services.inputs.put_files(
                workspace.id,
                (InlineFile(path="drawing.xml", text=_drawing()),),
            )
            events = []
            services.operations.audit = services.operations.audit.__class__(
                metrics=lambda event: events.append(event)
            )
            from pyxsd.mcp.services.operations import CallOperationRequest

            request = CallOperationRequest(
                workspace_id=workspace.id,
                target=XML,
                document=FileRef(path="drawing.xml"),
                select="/drawing/rect",
                many=True,
                operation_id=OP,
                arguments={"factor": "1.00"},
            )
            with anyio.move_on_after(0.1) as scope:
                await services.operations.call_operation(request)
            assert scope.cancelled_caught
            assert started.is_set() and cancelled.is_set()
            assert list(services.pipeline.grant_root.iterdir()) == []
            assert any(event["operation"] == "call_operation" for event in events)
            assert any(event["status"] == "error" for event in events)

    anyio.run(scenario)


def test_native_pointer_describe_call_and_schema_targets(tmp_path, installed_catalog):
    _package, marker = installed_catalog
    native = '{"items": [{"name": "A"}, {"name": "B"}]}'
    yaml = "- name: A\n- name: B\n"
    toml = "[[items]]\nname = 'A'\n"

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants={
                "demo:data@1": f"{PACKAGE}.bindings:data",
                "demo:data-schema@1": f"{PACKAGE}.bindings:data_schema",
                "demo:yaml@1": f"{PACKAGE}.bindings:yaml_data",
                "demo:toml@1": f"{PACKAGE}.bindings:toml_data",
                "demo:shapes@1": f"{PACKAGE}.bindings:shapes",
            },
        ) as (client, services):
            _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(
                client,
                workspace,
                {
                    "data.json": native,
                    "data.yaml": yaml,
                    "data.toml": toml,
                    "drawing.xml": _drawing(),
                },
            )
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": JSON_TARGET,
                    "document": {"path": "data.json"},
                    "pointers": ["/items/1"],
                },
            )
            assert any(op["operation_id"] == NATIVE_OP for op in described["data"]["operations"])
            called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": JSON_TARGET,
                    "document": {"path": "data.json"},
                    "pointers": ["/items/1", "/items/0"],
                    "many": True,
                    "operation_id": NATIVE_OP,
                    "arguments": {"text": "chosen"},
                },
            )
            assert [item["value"] for item in called["data"]["items"]] == ["chosen", "chosen"]
            assert [item["location"]["pointer"] for item in called["data"]["items"]] == [
                "/items/1",
                "/items/0",
            ]
            # A JSON Schema catalog target uses the same native pointer path.
            schema_called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": "catalog:demo/schema/data@1",
                    "document": {"path": "data.json"},
                    "pointers": ["/items/0"],
                    "collections": ["demo:data-schema@1"],
                    "operation_id": "demo:data-schema@1#operation:view:label",
                    "arguments": {"text": "schema"},
                },
            )
            assert schema_called["data"]["items"][0]["value"] == "schema"
            plain_schema = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": "catalog:demo/schema/data@1",
                    "document": {"path": "data.json"},
                    "pointers": ["/items/0"],
                    "operations": "off",
                    "extension_validation": "off",
                },
            )
            assert plain_schema["data"]["operations"] == []
            yaml_called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": "catalog:demo/format/yaml@1",
                    "document": {"path": "data.yaml"},
                    "pointers": ["/0"],
                    "operations": "auto",
                    "operation_id": "demo:yaml@1#operation:view:label",
                    "arguments": {"text": "yaml"},
                },
            )
            assert yaml_called["data"]["items"][0]["value"] == "yaml"
            toml_called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": "catalog:demo/format/toml@1",
                    "document": {"path": "data.toml"},
                    "pointers": ["/items/0"],
                    "operation_id": "demo:toml@1#operation:view:label",
                    "arguments": {"text": "toml"},
                },
            )
            assert toml_called["data"]["items"][0]["value"] == "toml"
            for bad_target, bad_document, extra in (
                (XML, "drawing.xml", {"pointers": ["/drawing"]}),
                (JSON_TARGET, "data.json", {"select": "/items/0"}),
            ):
                fault = await _fault(
                    client,
                    "pyxsd_describe_operations",
                    {
                        "workspace_id": workspace,
                        "target": bad_target,
                        "document": {"path": bad_document},
                        **extra,
                    },
                )
                assert fault["code"] == "invalid_argument"
            unknown = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": JSON_TARGET,
                    "document": {"path": "data.json"},
                    "pointers": ["/items/0"],
                    "operation_id": "demo:data@1#operation:view:absent",
                },
            )
            assert unknown["code"] == "invalid_argument"
            unsupported = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": "catalog:demo/schema/unsupported@1",
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing",
                },
            )
            assert unsupported["code"] == "invalid_argument"
            # Format targets with disabled policy still describe plain parsed
            # data and never import a supplier.
            marker.unlink(missing_ok=True)
            sys.modules.pop(f"{PACKAGE}.bindings", None)
            sys.modules.pop(PACKAGE, None)
            for target, path in (
                ("catalog:demo/format/yaml@1", "data.yaml"),
                ("catalog:demo/format/toml@1", "data.toml"),
                ("catalog:demo/format/data@1", "data.json"),
            ):
                empty = await _ok(
                    client,
                    "pyxsd_describe_operations",
                    {
                        "workspace_id": workspace,
                        "target": target,
                        "document": {"path": path},
                        "operations": "off",
                        "extension_validation": "off",
                    },
                )
                assert empty["data"]["operations"] == []
            assert not marker.exists()
            # schema_ref resolves one unique catalog schema by resource path.
            via_schema = await _ok(
                client,
                "pyxsd_describe_operations",
                {"schema_ref": {"source": {"path": "shapes.xsd"}}},
            )
            assert any(op["operation_id"] == OP for op in via_schema["data"]["operations"])
            ambiguous = await _fault(
                client,
                "pyxsd_describe_operations",
                {"schema_ref": {"source": {"path": "missing.xsd"}}},
            )
            assert ambiguous["code"] == "invalid_argument"

    anyio.run(scenario)


def test_mcp_xml_format_describe_call_and_validate(tmp_path, installed_catalog, monkeypatch):
    from pyxsd.catalog.registry import Catalog

    package, marker = installed_catalog

    def unexpected_schema_source(self, ref, **kwargs):
        raise AssertionError(f"unexpected schema acquisition: {ref}")

    monkeypatch.setattr(Catalog, "schema_source", unexpected_schema_source)
    namespaced = '<ns-drawing xmlns="urn:drawing"><rect width="3"/><rect width="5"/></ns-drawing>'
    grants = {
        "demo:lexical@1": f"{PACKAGE}.bindings:lexical",
        "demo:ns-lexical@1": f"{PACKAGE}.bindings:ns_lexical",
    }

    async def scenario():
        async with connected(
            tmp_path / "xml-success",
            execution_backend="trusted-local",
            extension_grants=grants,
        ) as (client, services):
            _install_operations(services)
            _install_validation(services)
            static = await _ok(
                client,
                "pyxsd_describe_operations",
                {"target": LEXICAL_TARGET},
            )
            static_ids = {op["operation_id"] for op in static["data"]["operations"]}
            assert {LEXICAL_OP, LEXICAL_VIEW} <= static_ids
            assert not marker.exists()

            workspace = await create_workspace(client)
            await _upload(
                client,
                workspace,
                {"drawing.xml": _drawing(), "namespaced.xml": namespaced},
            )
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[1]",
                },
            )
            assert LEXICAL_OP in {op["operation_id"] for op in described["data"]["operations"]}
            assert marker.exists()

            single = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[2]",
                    "operation_id": LEXICAL_OP,
                    "arguments": {"factor": "2.50"},
                },
            )
            assert [item["value"] for item in single["data"]["items"]] == ["10.00"]
            assert single["data"]["items"][0]["location"]["path"] == [
                {"name": "drawing", "index": 1},
                {"name": "rect", "index": 2},
            ]

            many = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "many": True,
                    "operation_id": LEXICAL_OP,
                    "arguments": {"factor": "2.00"},
                },
            )
            assert [item["value"] for item in many["data"]["items"]] == ["4.00", "8.00"]
            assert [item["location"]["path"] for item in many["data"]["items"]] == [
                [{"name": "drawing", "index": 1}, {"name": "rect", "index": 1}],
                [{"name": "drawing", "index": 1}, {"name": "rect", "index": 2}],
            ]

            ns_called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": NS_LEXICAL_TARGET,
                    "document": {"path": "namespaced.xml"},
                    "select": "/{urn:drawing}ns-drawing/{urn:drawing}rect",
                    "many": True,
                    "operation_id": NS_LEXICAL_OP,
                    "arguments": {"factor": "2.00"},
                },
            )
            assert [item["value"] for item in ns_called["data"]["items"]] == ["6.00", "10.00"]
            assert [item["location"]["path"] for item in ns_called["data"]["items"]] == [
                [
                    {"name": "{urn:drawing}ns-drawing", "index": 1},
                    {"name": "{urn:drawing}rect", "index": 1},
                ],
                [
                    {"name": "{urn:drawing}ns-drawing", "index": 1},
                    {"name": "{urn:drawing}rect", "index": 2},
                ],
            ]

            validated = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "target": LEXICAL_TARGET,
                    "extension_validation": "report",
                },
            )
            data = validated["data"]
            assert data["base_valid"] is None and data["report"] is None
            assert data["valid"] is None and data["rules_valid"] is False
            assert data["extension"]["outcome"] == "violations"
            assert [issue["code"] for issue in data["extension"]["issues"]] == ["too-wide"]

    anyio.run(scenario)
    assert package.is_dir()


def test_mcp_xml_format_requires_grant_and_rechecks_policy(tmp_path, installed_catalog):
    from pyxsd.mcp.contracts import ExtensionPolicyConfig
    from pyxsd.mcp.services.operations import (
        execute_operation_request,
        execute_validation_request,
    )

    _package, marker = installed_catalog
    grants = {"demo:lexical@1": f"{PACKAGE}.bindings:lexical"}

    def reset_supplier():
        marker.unlink(missing_ok=True)
        sys.modules.pop(f"{PACKAGE}.bindings", None)
        sys.modules.pop(PACKAGE, None)

    async def scenario():
        async with connected(
            tmp_path / "xml-ungranted",
            execution_backend="trusted-local",
        ) as (client, services):
            operation_runtime = _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            fault = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[1]",
                    "operation_id": LEXICAL_OP,
                    "arguments": {"factor": "2.00"},
                },
            )
            assert fault["code"] == "extension_blocked"
            assert operation_runtime.calls == [] and not marker.exists()

        async with connected(
            tmp_path / "xml-policy",
            execution_backend="trusted-local",
            extension_grants=grants,
        ) as (client, services):
            operation_runtime = _install_operations(services)
            validation_runtime = _install_validation(services)
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            narrowing = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[1]",
                    "operation_id": LEXICAL_OP,
                    "arguments": {"factor": "2.00"},
                    "operations": "off",
                    "extension_validation": "off",
                },
            )
            assert narrowing["code"] == "invalid_argument"
            assert operation_runtime.calls == [] and not marker.exists()

            disabled = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing",
                    "operations": "off",
                    "extension_validation": "off",
                },
            )
            assert disabled["data"]["operations"] == [] and not marker.exists()

            off_validation = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "target": LEXICAL_TARGET,
                    "operations": "off",
                    "extension_validation": "off",
                },
            )
            assert off_validation["data"]["base_valid"] is None
            assert off_validation["data"]["rules_valid"] is None
            assert off_validation["data"]["extension"]["outcome"] == "disabled"
            assert not marker.exists()

            called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[1]",
                    "operation_id": LEXICAL_OP,
                    "arguments": {"factor": "2.00"},
                },
            )
            assert called["data"]["items"][0]["value"] == "4.00"
            reset_supplier()
            frame = operation_runtime.calls[-1]
            forged = frame.model_copy(
                update={
                    "catalog_grant": None,
                    "extension_policy": ExtensionPolicyConfig(
                        operations="off", extension_validation="off"
                    ),
                }
            )
            with pytest.raises(ToolError) as raised:
                execute_operation_request(forged)
            assert raised.value.fault.code == "invalid_argument"
            assert not marker.exists()

            await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "target": LEXICAL_TARGET,
                    "extension_validation": "report",
                },
            )
            validation_frame = validation_runtime.calls[-1]
            forged_validation = validation_frame.model_copy(
                update={
                    "catalog_grant": None,
                    "host_extension_policy": ExtensionPolicyConfig(extension_validation="off"),
                }
            )
            raw = execute_validation_request(forged_validation)
            item_fault = raw["items"][0]["fault"]
            assert item_fault["code"] == "invalid_argument"
            assert "prohibits extension validation" in item_fault["message"]

    anyio.run(scenario)


def test_mcp_xml_format_parse_failures_and_limits(tmp_path, installed_catalog):
    from pyxsd.mcp.config import Limits

    _package, marker = installed_catalog
    RULE_CALLS.clear()
    grants = {"demo:lexical@1": f"{PACKAGE}.bindings:lexical"}

    async def scenario():
        async with connected(
            tmp_path / "xml-malformed",
            execution_backend="trusted-local",
            extension_grants=grants,
        ) as (client, services):
            _install_operations(services)
            _install_validation(services)
            workspace = await create_workspace(client)
            await _upload(
                client,
                workspace,
                {"not-xml.xml": "rect: 3\n", "truncated.xml": "<drawing>\n"},
            )
            for path in ("not-xml.xml", "truncated.xml"):
                described = await _fault(
                    client,
                    "pyxsd_describe_operations",
                    {
                        "workspace_id": workspace,
                        "target": LEXICAL_TARGET,
                        "document": {"path": path},
                        "select": "/drawing",
                        "operations": "off",
                        "extension_validation": "off",
                    },
                )
                assert described["code"] == "invalid_xml", described
                assert "base_valid" not in described and "report" not in described
            assert RULE_CALLS == [] and not marker.exists()

            called = await _fault(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "not-xml.xml"},
                    "select": "/drawing",
                    "operation_id": LEXICAL_VIEW,
                },
            )
            assert called["code"] == "invalid_xml"
            validated = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "not-xml.xml"},
                    "target": LEXICAL_TARGET,
                    "extension_validation": "report",
                },
            )
            assert validated["code"] == "invalid_xml"
            assert RULE_CALLS == []

        limit_cases = (
            ("bytes", {"xml_file_bytes": len(_drawing().encode()) - 1}, _drawing()),
            (
                "depth",
                {"xml_depth": 2},
                '<drawing><group><rect width="2"/></group></drawing>',
            ),
            ("elements", {"xml_elements": 2}, _drawing()),
        )
        for name, fields, content in limit_cases:
            async with connected(
                tmp_path / f"xml-limit-{name}",
                execution_backend="trusted-local",
            ) as (client, services):
                _install_operations(services)
                workspace = await create_workspace(client)
                await _upload(client, workspace, {"drawing.xml": content})
                services.operations.limits = Limits(enforced=True, **fields)
                fault = await _fault(
                    client,
                    "pyxsd_describe_operations",
                    {
                        "workspace_id": workspace,
                        "target": LEXICAL_TARGET,
                        "document": {"path": "drawing.xml"},
                        "select": "/drawing",
                        "operations": "off",
                        "extension_validation": "off",
                    },
                )
                assert fault["code"] == "limit_exceeded", (name, fault)
                assert "base_valid" not in fault and "report" not in fault

    anyio.run(scenario)


def test_mcp_xml_format_uses_capture_bytes_only(tmp_path, installed_catalog, monkeypatch):
    from pyxsd.xdm.document import CaptureSource

    _package, marker = installed_catalog
    seen_sources = []
    original_from_input = CaptureSource.from_input

    def memory_only(cls, source, **kwargs):
        assert isinstance(source, bytes), f"unexpected path/stream reopening: {source!r}"
        seen_sources.append(source)
        return original_from_input(source, **kwargs)

    monkeypatch.setattr(CaptureSource, "from_input", classmethod(memory_only))
    grants = {"demo:lexical@1": f"{PACKAGE}.bindings:lexical"}

    async def scenario():
        async with connected(
            tmp_path / "xml-capture-only",
            execution_backend="trusted-local",
            extension_grants=grants,
        ) as (client, services):
            _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(
                client,
                workspace,
                {
                    "drawing.xml": _drawing(),
                    "wrong-ns.xml": '<drawing xmlns="urn:other"><rect width="2"/></drawing>',
                },
            )
            called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[1]",
                    "operation_id": LEXICAL_OP,
                    "arguments": {"factor": "3.00"},
                },
            )
            assert called["data"]["items"][0]["value"] == "6.00"
            assert seen_sources and all(isinstance(item, bytes) for item in seen_sources)
            assert marker.exists()

            pointer_fault = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": LEXICAL_TARGET,
                    "document": {"path": "drawing.xml"},
                    "pointers": ["/drawing"],
                },
            )
            assert pointer_fault["code"] == "invalid_argument"
            assert "use select" in pointer_fault["message"]

            for path, select in (
                ("wrong-ns.xml", "/drawing/rect"),
                ("drawing.xml", "/missing"),
            ):
                fault = await _fault(
                    client,
                    "pyxsd_call_operation",
                    {
                        "workspace_id": workspace,
                        "target": LEXICAL_TARGET,
                        "document": {"path": path},
                        "select": select,
                        "operation_id": LEXICAL_OP,
                        "arguments": {"factor": "1"},
                    },
                )
                assert fault["code"] == "invalid_argument"
                assert "matched 0" in fault["message"]

    anyio.run(scenario)


def test_mcp_xml_format_unknown_internal_binding(monkeypatch):
    from types import SimpleNamespace

    from pyxsd import ExtensionPolicy, operations_cli
    from pyxsd.catalog.errors import CatalogDefinitionError
    from pyxsd.mcp.services import operations as operation_services

    monkeypatch.setattr(operations_cli, "_binding_for", lambda *args, **kwargs: "unknown")
    monkeypatch.setattr(operation_services, "_load_extensions", lambda *args, **kwargs: None)
    capture_policy = SimpleNamespace(
        read=lambda *args, **kwargs: SimpleNamespace(content=b"<drawing/>")
    )
    with pytest.raises(CatalogDefinitionError, match="unsupported reader"):
        operation_services._load_capture_document(
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(id=LEXICAL_TARGET),
            ExtensionPolicy(),
            capture_policy,
            "drawing.xml",
        )


def _direct_capture(root, files):
    from pyxsd.mcp.captures import CaptureFile, InputCapture
    from pyxsd.mcp.workers import capture_to_wire

    root.mkdir(parents=True, exist_ok=True)
    entries = []
    for path, content in sorted(files.items()):
        data = content.encode("utf-8") if isinstance(content, str) else content
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        entries.append(CaptureFile(path, sha256(data).hexdigest(), len(data)))
    return capture_to_wire(InputCapture("workspace", 1, root, tuple(entries)))


def test_operation_worker_edges_recheck_selection_and_source(tmp_path, installed_catalog):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import (
        ExtensionGrantSpec,
        ExtensionPolicyConfig,
        FileRef,
    )
    from pyxsd.mcp.errors import ToolError
    from pyxsd.mcp.execution import ExtensionOperationRequest
    from pyxsd.mcp.services.operations import execute_operation_request

    _package, marker = installed_catalog
    simple_manifest = f"""
catalog_version = 1
manifest_id = "mcp/test_extension_operations/1"
namespace = "worker"
manifest_revision = "1"

[resources.s]
revision = "1"
path = "shapes.xsd"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[schemas.s]
revision = "1"
language = "xsd"
resource = "resource/s@1"
"""
    remote_manifest = f"""
catalog_version = 1
manifest_id = "mcp/test_extension_operations/2"
namespace = "remote"
manifest_revision = "1"

[resources.s]
revision = "1"
url = "https://example.test/missing.xsd"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[schemas.s]
revision = "1"
language = "xsd"
resource = "resource/s@1"
"""
    root = tmp_path / "direct"
    capture = _direct_capture(
        root,
        {
            "catalog.toml": simple_manifest,
            "remote.toml": remote_manifest,
            "shapes.xsd": XSD,
            "drawing.xml": _drawing(),
            "data.json": '{"items": [{"name": "A"}]}',
        },
    )

    def request(**fields):
        values = {
            "request_id": "execution",
            "capture": capture,
            "limits": Limits(),
            "action": "describe",
            "target": "catalog:worker/schema/s@1",
            "document": FileRef(path="drawing.xml"),
            "catalog_manifests": (FileRef(path="catalog.toml"),),
        }
        values.update(fields)
        return ExtensionOperationRequest(**values)

    result = execute_operation_request(request(select="/drawing/rect"))
    assert result["action"] == "describe"
    assert result["description"]["operations"] == []

    def fails(fields, code):
        with pytest.raises(ToolError) as raised:
            execute_operation_request(request(**fields))
        assert raised.value.fault.code == code
        return raised.value

    fails(
        {
            "action": "call",
            "select": "/drawing/rect",
            "operation_id": "catalog:worker/schema/s@1#operation:direct:absent",
        },
        "invalid_argument",
    )
    fails({"target": "catalog:demo/profile/check@1", "select": "/drawing/rect"}, "invalid_argument")
    fails({"pointers": ("/drawing",)}, "invalid_argument")
    fails(
        {
            "target": JSON_TARGET,
            "document": FileRef(path="data.json"),
            "select": "/items/0",
        },
        "invalid_argument",
    )
    fails(
        {
            "target": "catalog:remote/schema/s@1",
            "catalog_manifests": (FileRef(path="remote.toml"),),
            "select": "/drawing/rect",
        },
        "resource_denied",
    )
    fails(
        {
            "target": "catalog:demo/schema/bad-json@1",
            "document": FileRef(path="data.json"),
            "pointers": ("/items/0",),
        },
        "invalid_argument",
    )

    # Installed catalog targets recheck grants and operation selection in the
    # execution process; no grant leaves an optional default blocked.
    installed = request(
        target=XML,
        catalog_manifests=(),
        action="call",
        select="/drawing/rect",
        many=True,
        operation_id=OP,
        arguments={"factor": "1.00"},
    )
    with pytest.raises(ToolError) as raised:
        execute_operation_request(installed)
    assert raised.value.fault.code == "extension_blocked"

    required = installed.model_copy(
        update={
            "extension_policy": ExtensionPolicyConfig(
                operations="selected",
                collections=("demo:shapes@1",),
                operation_ids=(OP,),
            )
        }
    )
    with pytest.raises(ToolError) as raised:
        execute_operation_request(required)
    assert raised.value.fault.code == "extension_blocked"

    granted = installed.model_copy(
        update={
            "extension_grants": (
                ExtensionGrantSpec(
                    collection="demo:shapes@1",
                    entry_point=f"{PACKAGE}.bindings:shapes",
                ),
            )
        }
    )
    missing_argument = granted.model_copy(
        update={"arguments": {}, "many": False, "select": "/drawing/rect[1]"}
    )
    with pytest.raises(ToolError) as raised:
        execute_operation_request(missing_argument)
    assert raised.value.fault.code == "invalid_argument"

    mutating = ExtensionOperationRequest(
        request_id="execution",
        capture=capture,
        limits=Limits(),
        action="call",
        target=JSON_TARGET,
        document=FileRef(path="data.json"),
        pointers=("/items/0",),
        operation_id="demo:data@1#operation:view:mutate",
        extension_grants=(
            ExtensionGrantSpec(
                collection="demo:data@1",
                entry_point=f"{PACKAGE}.bindings:data",
            ),
        ),
    )
    with pytest.raises(ToolError) as raised:
        execute_operation_request(mutating)
    assert raised.value.fault.code == "stale_evidence"
    assert marker.exists()


def test_request_validation_and_pagination_edges(tmp_path, installed_catalog):
    _package, marker = installed_catalog

    async def scenario():
        from pyxsd.mcp.config import Limits

        async with connected(
            tmp_path,
            limits=Limits(enforced=True, page_items=2, result_bytes=512 * 1024),
        ) as (client, _services):
            workspace = await create_workspace(client)
            await _upload(
                client,
                workspace,
                {
                    "abs.toml": """catalog_version = 1
manifest_id = "mcp/test_extension_operations/3"
namespace = "evil"
manifest_revision = "1"

[resources.s]
revision = "1"
path = "/absolute/s.xsd"
sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
media_type = "application/xml"

[schemas.s]
revision = "1"
language = "xsd"
resource = "resource/s@1"
""",
                    "bad.toml": "catalog_version = ",
                },
            )
            for arguments in (
                {},
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "schema_ref": {"source": {"path": "x.xsd"}},
                },
                {"workspace_id": workspace, "target": XML, "select": "/drawing"},
                {"target": XML, "catalog_manifests": [{"path": "catalog.toml"}]},
                {"target": XML, "document": {"path": "d.xml"}},
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "d.xml"},
                    "select": "/drawing",
                    "pointers": ["/a"],
                },
                {"workspace_id": workspace, "target": "catalog:demo/profile/check@1"},
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "collections": ["demo:data@1"],
                },
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "operation_ids": ["bad id"],
                },
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "operations": "off",
                    "operation_ids": [OP],
                },
                {
                    "workspace_id": workspace,
                    "target": "catalog:evil/schema/s@1",
                    "catalog_manifests": [{"path": "abs.toml"}],
                },
            ):
                fault = await _fault(client, "pyxsd_describe_operations", arguments)
                assert fault["code"] == "invalid_argument"
            malformed = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "catalog_manifests": [{"path": "bad.toml"}],
                },
            )
            assert malformed["code"] in ("invalid_argument", "operational-error")
            missing_manifest = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "catalog_manifests": [{"path": "missing.toml"}],
                },
            )
            assert missing_manifest["code"] == "not_found"
            defaults = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "collections": "defaults",
                },
            )
            assert defaults["data"]["operations"]
            catalog_bad = await _fault(
                client,
                "pyxsd_catalog_records",
                {
                    "workspace_id": workspace,
                    "action": "show",
                    "ref": XML,
                    "collections": ["demo:data@1"],
                },
            )
            assert catalog_bad["code"] == "invalid_argument"
            catalog_list = await _ok(
                client,
                "pyxsd_catalog_records",
                {"workspace_id": workspace, "action": "list"},
            )
            assert catalog_list["data"]["extensions"]
            for tool, bad_args in (
                (
                    "pyxsd_pipeline_inspect",
                    {
                        "workspace_id": "w",
                        "document": {"path": "d.xml"},
                        "hints": "document",
                        "operations": "off",
                    },
                ),
                (
                    "pyxsd_pipeline_compile",
                    {
                        "workspace_id": "w",
                        "document": {"path": "d.xml"},
                        "hints": "additive",
                        "operations": "off",
                    },
                ),
                (
                    "pyxsd_pipeline_run",
                    {
                        "workspace_id": "w",
                        "document": {"path": "d.xml"},
                        "transform_ids": ["catalog:demo/transform/to-xhtml@1"],
                        "outputs": ["out.xml"],
                        "operations": "off",
                    },
                ),
            ):
                policy_fault = await _fault(client, tool, bad_args)
                assert policy_fault["code"] == "invalid_argument"
            missing_document = await client.call_tool(
                "pyxsd_call_operation",
                {"workspace_id": workspace, "target": XML, "operation_id": OP},
            )
            assert missing_document.is_error is True
            for arguments in (
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "d.xml"},
                    "operation_id": OP,
                },
                {
                    "target": XML,
                    "document": {"path": "d.xml"},
                    "select": "/drawing/rect",
                    "operation_id": OP,
                },
            ):
                fault = await _fault(client, "pyxsd_call_operation", arguments)
                assert fault["code"] == "invalid_argument"
            pages = []
            cursor = None
            while True:
                page = await _ok(
                    client,
                    "pyxsd_describe_operations",
                    {
                        "workspace_id": workspace,
                        "target": XML,
                        "page": {"limit": 1, **({"cursor": cursor} if cursor else {})},
                    },
                )
                pages.append(page["data"]["operations"])
                cursor = page["page"]["next_cursor"]
                if cursor is None:
                    break
            assert len(pages) == 4
            assert sum(len(page) for page in pages) == 4
            bad = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "operations": "off",
                    "page": {"cursor": cursor or "invalid"},
                },
            )
            assert bad["code"] == "invalid_cursor"
            too_big = await _fault(
                client,
                "pyxsd_describe_operations",
                {"workspace_id": workspace, "target": XML, "page": {"limit": 9999}},
            )
            assert too_big["code"] == "invalid_argument"
            blocked = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "collections": ["demo:shapes@1"],
                },
            )
            claim = blocked["data"]["claims"][0]
            assert claim["blocked"] is True and claim["authorized"] is False
            assert claim["remediation"]
            unknown = await _fault(
                client,
                "pyxsd_describe_operations",
                {"workspace_id": workspace, "target": "catalog:demo/schema/absent@1"},
            )
            assert unknown["code"] == "invalid_argument"
            not_schema = await _fault(
                client,
                "pyxsd_describe_operations",
                {"workspace_id": workspace, "target": "catalog:demo/format/missing@1"},
            )
            assert not_schema["code"] == "invalid_argument"
            assert not marker.exists()

    anyio.run(scenario)


def test_trusted_local_operation_frame_and_malformed_replies(tmp_path, monkeypatch):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.errors import ToolError
    from pyxsd.mcp.execution import (
        ExtensionOperationRequest,
        TrustedLocalExecution,
    )
    from pyxsd.mcp.worker_protocol import CaptureMessage, WorkerReply, encode_frame

    runtime = TrustedLocalExecution(tmp_path / "trusted", Limits())
    request = ExtensionOperationRequest(
        request_id="execution",
        capture=CaptureMessage(root=str(tmp_path), files=()),
        limits=Limits(),
        action="describe",
        target=XML,
        document=FileRef(path="drawing.xml"),
    )
    valid = {
        "action": "describe",
        "description": {
            "target": XML,
            "policy": {"operations": "auto"},
            "operations": [],
            "rules": [],
            "members": [],
            "prerequisites": [],
            "claims": [],
        },
    }

    async def scenario():
        seen = []

        async def good(frame, *, deadline, cwd):
            del deadline, cwd
            seen.append(frame)
            reply = WorkerReply(request_id="execution", role="execution", status="ok", result=valid)
            return encode_frame(reply, max_bytes=None), 0

        runtime._spawn = good
        result = await runtime.run_operation(request, deadline=None)
        assert result["action"] == "describe"
        assert seen
        from pyxsd.mcp.execution_main import decode_execution_request

        decoded = decode_execution_request(seen[0], max_bytes=None)
        assert isinstance(decoded, ExtensionOperationRequest)

        async def reply(payload, returncode=0):
            async def spawn(frame, *, deadline, cwd):
                del frame, deadline, cwd
                if payload is None:
                    return b"", returncode
                message = WorkerReply(
                    request_id="execution", role="execution", status="ok", result=payload
                )
                return encode_frame(message, max_bytes=None), returncode

            runtime._spawn = spawn
            with pytest.raises(ToolError) as raised:
                await runtime.run_operation(request, deadline=None)
            assert raised.value.fault.code == "ipc_protocol"

        await reply(None)
        await reply(["not", "an", "object"])
        await reply({"action": "describe"})
        await reply(valid, returncode=1)

        from io import BytesIO
        from types import SimpleNamespace

        import pyxsd.mcp.execution_main as main_module

        calls = []
        monkeypatch.setattr(
            main_module,
            "execute_operation_request",
            lambda req: calls.append(req) or {"via": "operation"},
        )
        frame = encode_frame(request, max_bytes=None)
        stdout_buffer = BytesIO()
        monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(frame)))
        monkeypatch.setattr("sys.stdout", SimpleNamespace(buffer=stdout_buffer))
        assert main_module.main([]) == 0
        reply_payload = json.loads(stdout_buffer.getvalue())
        assert reply_payload["result"] == {"via": "operation"}
        assert calls

    anyio.run(scenario)

    from pydantic import ValidationError
    from pyxsd.mcp.contracts import ExtensionGrantSpec
    from pyxsd.mcp.execution import (
        OperationBatchMessage,
        OperationExecutionResult,
        OperationItemMessage,
    )
    from pyxsd.mcp.pipeline_contracts import PipelineConfig

    with pytest.raises(ValidationError):
        OperationItemMessage(
            location={},
            revision="1",
            value=1,
            error={"code": "failed", "message": "bad"},
        )
    with pytest.raises(ValidationError):
        OperationBatchMessage(operation_id=OP, items=(), total=1, complete=True)
    with pytest.raises(ValidationError):
        OperationExecutionResult(action="call")
    with pytest.raises(ValidationError):
        PipelineConfig(
            document=FileRef(path="d.xml"),
            document_digest="a" * 64,
            extension_grants=(
                ExtensionGrantSpec(
                    collection="demo:shapes@1",
                    entry_point=f"{PACKAGE}.bindings:shapes",
                ),
                ExtensionGrantSpec(
                    collection="demo:shapes@1",
                    entry_point=f"{PACKAGE}.bindings:shapes",
                ),
            ),
        )

    for bad in (
        {"action": "call", "target": XML, "document": {"path": "d.xml"}},
        {
            "action": "call",
            "target": XML,
            "document": {"path": "d.xml"},
            "operation_id": OP,
        },
        {
            "action": "describe",
            "target": XML,
            "document": {"path": "d.xml"},
            "operation_id": OP,
        },
        {
            "action": "describe",
            "target": XML,
            "document": {"path": "d.xml"},
            "arguments": {"x": 1},
        },
        {
            "action": "describe",
            "target": XML,
            "document": {"path": "d.xml"},
            "many": True,
        },
        {
            "action": "describe",
            "target": XML,
            "document": {"path": "d.xml"},
            "extension_grants": (
                {
                    "collection": "demo:shapes@1",
                    "entry_point": f"{PACKAGE}.bindings:shapes",
                },
                {
                    "collection": "demo:shapes@1",
                    "entry_point": f"{PACKAGE}.bindings:shapes",
                },
            ),
        },
        {
            "action": "describe",
            "target": XML,
            "document": {"path": "d.xml"},
            "select": "/a",
            "pointers": ("/b",),
        },
    ):
        with pytest.raises(ValidationError):
            ExtensionOperationRequest(
                request_id="execution",
                capture=CaptureMessage(root=str(tmp_path), files=()),
                limits=Limits(),
                **bad,
            )


def test_launch_policy_flags_and_trust_extension_parsing(tmp_path, monkeypatch):
    from pyxsd.mcp import __main__ as entrypoint
    from pyxsd.mcp.config import Settings

    seen = []
    monkeypatch.setattr("pyxsd.mcp.server.run", seen.append)
    assert (
        entrypoint.main(
            [
                "--state-dir",
                str(tmp_path / "state"),
                "--trust-extension",
                f"demo:shapes@1={PACKAGE}.bindings:shapes",
                "--operations",
                "selected",
                "--include-operation",
                OP,
                "--extension-validation",
                "report",
                "--collection",
                "demo:shapes@1",
                "--include-rule",
                "demo:shapes@1#other-rule",
                "--exclude-rule",
                "demo:shapes@1#too-wide",
            ]
        )
        == 0
    )
    settings = seen[-1]
    assert settings.extension_grants == {"demo:shapes@1": f"{PACKAGE}.bindings:shapes"}
    policy = settings.extension_policy()
    assert policy.operations == "selected"
    assert policy.operation_ids == (OP,)
    assert policy.collections == ("demo:shapes@1",)
    assert policy.rule_ids == ("demo:shapes@1#other-rule",)
    assert policy.exclude == ("demo:shapes@1#too-wide",)
    for bad in (
        ["--trust-extension", "broken"],
        ["--trust-extension", "demo:shapes@1=a:b=c"],
        ["--trust-extension", "demo:shapes@1=bad"],
        ["--trust-extension", "demo:shapes@1=bad/module:x"],
        [
            "--trust-extension",
            f"demo:shapes@1={PACKAGE}.bindings:shapes",
            "--trust-extension",
            f"demo:shapes@1={PACKAGE}.bindings:shapes",
        ],
        ["--operations", "off", "--include-operation", OP],
    ):
        with pytest.raises(SystemExit):
            entrypoint.main(["--state-dir", str(tmp_path / "bad"), *bad])
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(project_root=tmp_path, extension_validation="off", rule_ids=("r",))


def test_pipeline_policy_locks_and_grants_clean_vs_trusted(tmp_path, installed_catalog):
    from tests.mcp.test_pipeline_execution import _InProcessCleanPool, _InProcessTrusted

    _package, marker = installed_catalog
    RULE_CALLS.clear()
    drawing = "catalog:demo/format/drawing@1"
    xhtml = "catalog:demo/format/xhtml@1"
    profile = "catalog:demo/profile/check@1"

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            from pyxsd.mcp.pipeline_worker import execute_pipeline

            class BothPool(_InProcessCleanPool):
                def __init__(self, limits):
                    super().__init__(limits)
                    self.trusted_route_results = []

                async def run(self, operation, *, deadline):
                    if operation.action == "routes":
                        self.trusted_route_results.append(
                            execute_pipeline(operation, self.limits, trusted=True)
                        )
                    return await super().run(operation, deadline=deadline)

            clean = BothPool(services.pipeline.limits)
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.pool = clean
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            common = {
                "workspace_id": workspace,
                "document": {"path": "drawing.xml"},
                "source_format": drawing,
                "target_format": xhtml,
                "profile": profile,
            }
            listed = await _ok(client, "pyxsd_pipeline_routes", common)
            routes = listed["data"]["routes"]
            assert routes["available"] == []
            assert len(routes["blocked"]) == 1
            blocked = routes["blocked"][0]
            assert any("trusted-local" in item["summary"] for item in blocked["remediation"])
            assert not marker.exists()
            assert RULE_CALLS == []

            compile_fault = await _fault(
                client,
                "pyxsd_pipeline_compile",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "profile": profile,
                },
            )
            assert compile_fault["code"] == "route-blocked"
            assert not marker.exists()
            assert RULE_CALLS == []

            ran = await _ok(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": blocked["id"], "outputs": ["result.xhtml"]},
            )
            assert ran["artifacts"]
            assert marker.exists()
            assert RULE_CALLS
            assert any(step["route_id"] == blocked["id"] for step in trusted.calls)

            # Selected extension behavior is recorded in a version 1 lock and
            # verified with the same policy.
            locked = await _ok(
                client,
                "pyxsd_catalog_lock",
                {
                    "workspace_id": workspace,
                    "action": "create",
                    "profile": profile,
                    "extension_validation": "enforce",
                },
            )
            assert "extensions" in json.loads(locked["data"]["lock_json"])
            verified = await _ok(
                client,
                "pyxsd_catalog_lock",
                {
                    "workspace_id": workspace,
                    "action": "verify",
                    "lock_json": locked["data"]["lock_json"],
                    "extension_validation": "enforce",
                },
            )
            assert verified["data"]["changes"] == []
            stale = await _fault(
                client,
                "pyxsd_catalog_lock",
                {
                    "workspace_id": workspace,
                    "action": "verify",
                    "lock_json": locked["data"]["lock_json"],
                },
            )
            assert stale["code"] == "lock-stale"
            updated = await _ok(
                client,
                "pyxsd_catalog_lock",
                {
                    "workspace_id": workspace,
                    "action": "update",
                    "lock_json": locked["data"]["lock_json"],
                    "refs": ["catalog:demo/resource/shapes@1"],
                    "extension_validation": "enforce",
                },
            )
            assert "extensions" in json.loads(updated["data"]["lock_json"])

            # Trusted route description does not hide clean execution gating;
            # extension selection remains visible to a trusted worker too.
            assert clean.trusted_route_results
            assert any(result["routes"]["available"] for result in clean.trusted_route_results)

            # Formula routes with extension selections are also described and
            # gated in the clean worker before trusted execution.
            formula_listed = await _ok(
                client,
                "pyxsd_pipeline_routes",
                {
                    **common,
                    "formula": "catalog:demo/formula/render@1",
                },
            )
            formula_routes = formula_listed["data"]["routes"]
            assert formula_routes["available"] == []
            formula_blocked = formula_routes["blocked"][0]
            assert any(
                "trusted-local" in item["summary"] for item in formula_blocked["remediation"]
            )
            formula_run = await _ok(
                client,
                "pyxsd_pipeline_run",
                {
                    **common,
                    "formula": "catalog:demo/formula/render@1",
                    "route_id": formula_blocked["id"],
                    "outputs": ["formula.xhtml"],
                },
            )
            assert formula_run["artifacts"]

            # A bad explicit collection fails in the clean worker profile
            # resolution without crashing route listing, compile, or transform runs.
            unknown = {"collections": ["demo:missing@1"]}
            bad_routes = await _ok(
                client,
                "pyxsd_pipeline_routes",
                {**common, **unknown},
            )
            assert bad_routes["data"]["routes"]
            bad_compile = await _fault(
                client,
                "pyxsd_pipeline_compile",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "profile": profile,
                    **unknown,
                },
            )
            assert bad_compile["code"] in ("invalid_argument", "route-blocked")
            bad_chain = await _fault(
                client,
                "pyxsd_pipeline_run",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "profile": profile,
                    "transform_ids": ["catalog:demo/transform/to-xhtml@1"],
                    "outputs": ["bad.xhtml"],
                    **unknown,
                },
            )
            assert bad_chain["code"] in ("invalid_argument", "plan-invalid", "route-blocked")

    anyio.run(scenario)

    async def disabled_scenario():
        async with connected(
            tmp_path / "clean-chain",
            execution_backend="disabled",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            services.pipeline.pool = _InProcessCleanPool(services.pipeline.limits)
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            fault = await _fault(
                client,
                "pyxsd_pipeline_run",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "profile": profile,
                    "transform_ids": ["catalog:demo/transform/to-xhtml@1"],
                    "outputs": ["out.xhtml"],
                },
            )
            assert fault["code"] == "route-blocked"

    anyio.run(disabled_scenario)


def test_cli_and_mcp_operation_results_match(tmp_path, installed_catalog, capsys):
    _package, marker = installed_catalog
    drawing = tmp_path / "drawing.xml"
    drawing.write_text(_drawing(), encoding="utf-8")
    from pyxsd.__main__ import main

    def cli(*args):
        try:
            status = main(list(args))
        except SystemExit as error:
            status = error.code
        output = capsys.readouterr()
        assert (status or 0) == 0, output.err
        return json.loads(output.out)

    expected_description = cli(
        "operations",
        "describe",
        "--target",
        XML,
        "--installed-catalogs",
        "--collection",
        "demo:shapes@1",
        "--trust-extension",
        f"demo:shapes@1={PACKAGE}.bindings:shapes",
        "--json",
    )
    expected_call = cli(
        "operations",
        "call",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--select",
        "/drawing/rect",
        "--many",
        "--operation",
        OP,
        "--arg",
        "factor=1.50",
        "--trust-extension",
        f"demo:shapes@1={PACKAGE}.bindings:shapes",
        "--json",
    )

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants={
                "demo:shapes@1": f"{PACKAGE}.bindings:shapes",
                "demo:data@1": f"{PACKAGE}.bindings:data",
            },
        ) as (client, services):
            _install_operations(services)
            workspace = await create_workspace(client)
            described = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "collections": ["demo:shapes@1"],
                },
            )
            assert described["data"] == expected_description
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "target": XML,
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect",
                    "many": True,
                    "operation_id": OP,
                    "arguments": {"factor": "1.50"},
                },
            )
            assert called["data"] == expected_call
            assert marker.exists()

    anyio.run(scenario)


def test_schema_ref_verified_digest_capture_and_call(tmp_path, installed_catalog):
    _package, marker = installed_catalog
    rng_id = "catalog:demo/schema/rng@1"

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            _install_operations(services)
            workspace = await create_workspace(client)
            await _upload(
                client,
                workspace,
                {
                    "copy/entry.xsd": XSD.decode("ascii"),
                    "copy/shapes.rng": RNG_BYTES.decode("ascii"),
                    "drawing.xml": _drawing(),
                },
            )
            # Without a captured schema_ref file, an exact catalog resource path
            # still identifies the metadata target.
            by_path = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                },
            )
            assert by_path["data"]["target"] == XML
            absent = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "schema_ref": {"source": {"path": "absent.xsd"}},
                },
            )
            assert absent["code"] == "invalid_argument"
            await _upload(client, workspace, {"shapes.xsd": XSD.decode("ascii") + "\n"})
            # schema_ref resolves a captured catalog schema by verified digest,
            # not by a coincidentally matching filename.
            via_copy = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "schema_ref": {"source": {"path": "copy/entry.xsd"}},
                },
            )
            assert via_copy["data"]["target"] == XML
            assert any(op["operation_id"] == OP for op in via_copy["data"]["operations"])

            spoofed_name = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                },
            )
            assert spoofed_name["code"] == "invalid_argument"

            wrong_language = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "schema_ref": {"source": {"path": "copy/shapes.rng"}},
                },
            )
            assert wrong_language["code"] == "invalid_argument"
            rng = await _ok(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "schema_ref": {
                        "source": {"path": "copy/shapes.rng"},
                        "format": "relax-ng",
                    },
                },
            )
            assert rng["data"]["target"] == rng_id

            called = await _ok(
                client,
                "pyxsd_call_operation",
                {
                    "workspace_id": workspace,
                    "schema_ref": {"source": {"path": "copy/entry.xsd"}},
                    "document": {"path": "drawing.xml"},
                    "select": "/drawing/rect[1]",
                    "operation_id": OP,
                    "arguments": {"factor": "1.50"},
                },
            )
            assert called["data"]["items"][0]["value"] == "3.00"

            # Two catalog schema records sharing the verified grammar digest
            # make schema_ref ambiguous; remediation names the candidates.
            extra = (
                'catalog_version = 1\nmanifest_id = "mcp/test_extension_operations/4"\nnamespace = "extra"\nmanifest_revision = "1"\n'
                "[resources.s]\n"
                'revision = "1"\npath = "copy/entry.xsd"\n'
                f'sha256 = "{sha256(XSD).hexdigest()}"\n'
                'media_type = "application/xml"\n'
                "[schemas.s]\n"
                'revision = "1"\nlanguage = "xsd"\nresource = "resource/s@1"\n'
            )
            await _upload(client, workspace, {"extra.toml": extra})
            ambiguous = await _fault(
                client,
                "pyxsd_describe_operations",
                {
                    "workspace_id": workspace,
                    "catalog_manifests": [{"path": "extra.toml"}],
                    "schema_ref": {"source": {"path": "copy/entry.xsd"}},
                },
            )
            assert ambiguous["code"] == "invalid_argument"
            candidates = ambiguous["details"]["candidates"]
            assert XML in candidates and "catalog:extra/schema/s@1" in candidates

    anyio.run(scenario)
    assert marker.exists()


def test_operation_capture_receives_schema_ref(tmp_path, installed_catalog):
    from contextlib import asynccontextmanager

    from pyxsd.mcp.contracts import SchemaRef
    from pyxsd.mcp.inputs import InlineFile
    from pyxsd.mcp.services.operations import DescribeOperationsRequest

    _package, _marker = installed_catalog

    async def scenario():
        async with connected(tmp_path) as (_client, services):
            seen = []
            original = services.inputs.operation_capture

            @asynccontextmanager
            async def recording(workspace_id, refs):
                seen.append(tuple(refs))
                async with original(workspace_id, refs) as capture:
                    yield capture

            services.inputs.operation_capture = recording
            workspace = await services.inputs.create()
            await services.inputs.put_files(
                workspace.id,
                (InlineFile(path="local.xsd", text=XSD.decode("ascii")),),
            )
            request = DescribeOperationsRequest(
                workspace_id=workspace.id,
                schema_ref={"source": {"path": "local.xsd"}},
            )
            envelope = await services.operations.describe_operations(request)
            assert envelope.data is not None
            assert envelope.provenance["workspace_id"] == workspace.id
            assert seen and any(
                isinstance(ref, SchemaRef) and ref.source.path == "local.xsd" for ref in seen[0]
            )

    anyio.run(scenario)


def test_pipeline_policy_narrowing_gates_on_inspect_compile_and_transforms(
    tmp_path, installed_catalog
):
    from tests.mcp.test_pipeline_execution import _InProcessCleanPool, _InProcessTrusted

    _package, marker = installed_catalog
    drawing = "catalog:demo/format/drawing@1"
    xhtml = "catalog:demo/format/xhtml@1"
    profile = "catalog:demo/profile/check@1"
    chain = ["catalog:demo/transform/to-xhtml@1"]

    async def scenario():
        async with connected(
            tmp_path / "disabled",
            execution_backend="disabled",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            services.pipeline.pool = _InProcessCleanPool(services.pipeline.limits)
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            fault = await _fault(
                client,
                "pyxsd_pipeline_compile",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "profile": profile,
                    "extension_validation": "report",
                },
            )
            assert fault["code"] == "route-blocked"
            assert not marker.exists()

            hints_fault = await _fault(
                client,
                "pyxsd_pipeline_inspect",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "operations": "off",
                    "hints": "additive",
                },
            )
            assert hints_fault["code"] == "invalid_argument"
            inspected = await _ok(
                client,
                "pyxsd_pipeline_inspect",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "operations": "off",
                },
            )
            assert inspected["data"]["inspection"] is not None

            compile_hints = await _fault(
                client,
                "pyxsd_pipeline_compile",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "profile": profile,
                    "operations": "off",
                    "hints": "additive",
                },
            )
            assert compile_hints["code"] == "invalid_argument"
            run_chain = await _fault(
                client,
                "pyxsd_pipeline_run",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "source_format": drawing,
                    "target_format": xhtml,
                    "transform_ids": chain,
                    "operations": "off",
                    "outputs": ["out.xhtml"],
                },
            )
            assert run_chain["code"] == "invalid_argument"
            assert not marker.exists()

        async with connected(
            tmp_path / "floor",
            operations="off",
            extension_validation="off",
        ) as (client, _services):
            workspace = await create_workspace(client)
            widened = await _fault(
                client,
                "pyxsd_catalog_records",
                {"workspace_id": workspace, "action": "list", "operations": "auto"},
            )
            assert widened["code"] == "invalid_argument"
            listed = await _ok(
                client,
                "pyxsd_catalog_records",
                {"workspace_id": workspace, "action": "list", "operations": "off"},
            )
            assert "extensions" in listed["data"]
            assert listed["data"]["discovery"]["describe_operations"] == (
                "pyxsd_describe_operations"
            )

        async with connected(
            tmp_path / "trusted",
            execution_backend="trusted-local",
            extension_grants={"demo:shapes@1": f"{PACKAGE}.bindings:shapes"},
        ) as (client, services):
            services.pipeline.pool = _InProcessCleanPool(services.pipeline.limits)
            trusted = _InProcessTrusted(services.pipeline.limits)
            services.pipeline.trusted_execution = trusted
            workspace = await create_workspace(client)
            await _upload(client, workspace, {"drawing.xml": _drawing()})
            # A profile with extension rows cannot silently run an exact
            # transform chain: clean blocks first, then trusted fails closed.
            fault = await _fault(
                client,
                "pyxsd_pipeline_run",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "source_format": drawing,
                    "target_format": xhtml,
                    "profile": profile,
                    "transform_ids": chain,
                    "outputs": ["out.xhtml"],
                },
            )
            assert fault["code"] == "invalid_argument"
            assert len(trusted.calls) == 1

    anyio.run(scenario)


def test_operation_main_dispatches_extension_operation(tmp_path, monkeypatch):
    import json
    from io import BytesIO
    from types import SimpleNamespace

    import pyxsd.mcp.execution_main as main_module
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.execution import ExtensionOperationRequest
    from pyxsd.mcp.worker_protocol import CaptureMessage, encode_frame

    request = ExtensionOperationRequest(
        request_id="execution",
        capture=CaptureMessage(root=str(tmp_path), files=()),
        limits=Limits(),
        action="describe",
        target=XML,
        document=FileRef(path="d.xml"),
    )
    frame = encode_frame(request, max_bytes=None)
    decoded = main_module.decode_execution_request(frame, max_bytes=None)
    assert isinstance(decoded, ExtensionOperationRequest) and decoded == request

    bad_id = encode_frame(
        request.model_copy(update={"request_id": "caller-chosen"}), max_bytes=None
    )
    with pytest.raises(ToolError) as raised:
        main_module.decode_execution_request(bad_id, max_bytes=None)
    assert raised.value.fault.code == "ipc_protocol"

    calls = []
    monkeypatch.setattr(
        main_module,
        "execute_operation_request",
        lambda item: calls.append(item) or {"action": "describe"},
    )
    out = BytesIO()
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(frame)))
    monkeypatch.setattr("sys.stdout", SimpleNamespace(buffer=out))
    assert main_module.main([]) == 0
    reply = json.loads(out.getvalue())
    assert reply["status"] == "ok"
    assert reply["result"] == {"action": "describe"}
    assert calls == [request]


class _MCPPathSchemaSourceSpy:
    def __init__(self, inner, events):
        self._inner = inner
        self._events = events

    def compile(self, *args, **kwargs):
        self._events[-1]["compile"] = {"args": args, "kwargs": kwargs}
        return self._inner.compile(*args, **kwargs)


def test_worker_schema_consumption_uses_schema_source(tmp_path, monkeypatch):
    from pyxsd.catalog.registry import Catalog
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import ExtensionPolicyConfig, FileRef
    from pyxsd.mcp.execution import (
        ExtensionOperationRequest,
        ExtensionValidationItem,
        ExtensionValidationRequest,
    )
    from pyxsd.mcp.services.operations import (
        execute_operation_request,
        execute_validation_request,
    )

    manifest = f"""
catalog_version = 1
manifest_id = "mcp/test_extension_operations/schema-source"
namespace = "worker"
manifest_revision = "1"

[resources.s]
revision = "1"
path = "shapes.xsd"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[schemas.s]
revision = "1"
language = "xsd"
resource = "resource/s@1"
binding = {{ preset = "lax" }}
"""
    root = tmp_path / "schema-source-capture"
    capture = _direct_capture(
        root,
        {
            "catalog.toml": manifest,
            "shapes.xsd": XSD,
            "drawing.xml": _drawing(),
        },
    )
    events = []
    original = Catalog.schema_source

    def spy(self, ref, **kwargs):
        event = {"ref": str(ref), "kwargs": dict(kwargs)}
        inner = original(self, ref, **kwargs)
        event["binding"] = inner.binding.preset
        events.append(event)
        return _MCPPathSchemaSourceSpy(inner, events)

    monkeypatch.setattr(Catalog, "schema_source", spy)
    target = "catalog:worker/schema/s@1"
    operation = ExtensionOperationRequest(
        request_id="execution",
        capture=capture,
        limits=Limits(),
        action="describe",
        target=target,
        document=FileRef(path="drawing.xml"),
        catalog_manifests=(FileRef(path="catalog.toml"),),
    )
    result = execute_operation_request(operation)
    assert result["action"] == "describe"
    operation_event = events[-1]
    assert operation_event["ref"] == target
    assert operation_event["kwargs"]["cache_root"] is None
    assert operation_event["kwargs"]["remote_policy"] is None
    assert operation_event["kwargs"]["resource_policy"].store.cache.root == root / ".pyxsd-cache"
    assert operation_event["binding"] == "lax"
    operation_compile = operation_event["compile"]["kwargs"]
    assert operation_compile["allow_network"] is False
    assert operation_compile["extensions"] is not None
    assert operation_compile["extension_policy"] == operation_compile["extensions"].extension_policy
    assert operation_compile["relaxng_limits"] is not None

    events.clear()
    validation = ExtensionValidationRequest(
        request_id="validation",
        capture=capture,
        limits=Limits(),
        workspace_id="workspace",
        generation=0,
        items=(
            ExtensionValidationItem(
                document=FileRef(path="drawing.xml"),
                target=target,
                extension_policy=ExtensionPolicyConfig(extension_validation="report"),
            ),
        ),
        catalog_manifests=(FileRef(path="catalog.toml"),),
    )
    raw = execute_validation_request(validation)
    assert raw["items"][0]["fault"] is None, raw
    validation_event = events[-1]
    assert validation_event["ref"] == target
    assert validation_event["kwargs"]["cache_root"] is None
    assert validation_event["kwargs"]["remote_policy"] is None
    assert validation_event["kwargs"]["resource_policy"].store.cache.root == root / ".pyxsd-cache"
    assert validation_event["binding"] == "lax"
    validation_compile = validation_event["compile"]["kwargs"]
    assert validation_compile["allow_network"] is False
    assert validation_compile["extensions"] is not None
    assert validation_compile["extension_policy"].extension_validation == "report"
    assert validation_compile["relaxng_limits"] is not None


def _extension_validation_item(
    tmp_path, target, *, limits=None, grant=None, manifest_extra="", files=None, resources=""
):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import ExtensionPolicyConfig, FileRef
    from pyxsd.mcp.execution import ExtensionValidationItem, ExtensionValidationRequest
    from pyxsd.mcp.services.operations import execute_validation_request
    from pyxsd.mcp.worker_protocol import CatalogCacheGrant

    manifest = (
        """
catalog_version = 1
manifest_id = "mcp/test_extension_operations/validation"
namespace = "worker"
manifest_revision = "1"
"""
        + resources
        + manifest_extra
    )
    content = {
        "catalog.toml": manifest,
        "drawing.xml": _drawing(),
    }
    content.update(files or {})
    capture = _direct_capture(tmp_path / "validation-capture", content)
    request = ExtensionValidationRequest(
        request_id="validation",
        capture=capture,
        limits=limits or Limits(),
        workspace_id="workspace",
        generation=0,
        items=(
            ExtensionValidationItem(
                document=FileRef(path="drawing.xml"),
                target=target,
                extension_policy=ExtensionPolicyConfig(extension_validation="report"),
            ),
        ),
        catalog_manifests=(FileRef(path="catalog.toml"),),
        catalog_grant=CatalogCacheGrant(root=str(grant[0]), entries=grant[1]) if grant else None,
    )
    return execute_validation_request(request)["items"][0]


def test_catalog_relaxng_target_honors_mcp_compile_and_parse_budgets(tmp_path):
    from pyxsd.mcp.config import Limits

    resources = f"""
[resources.rng]
revision = "1"
path = "shapes.rng"
sha256 = "{sha256(RNG_BYTES).hexdigest()}"
media_type = "application/xml"

[schemas.rng]
revision = "1"
language = "rng"
resource = "resource/rng@1"

"""
    files = {"shapes.rng": RNG_BYTES}
    target = "catalog:worker/schema/rng@1"

    compile_item = _extension_validation_item(
        tmp_path / "compile",
        target,
        limits=Limits(enforced=True, workers=1, relaxng_pattern_nodes=1),
        resources=resources,
        files=files,
    )
    compile_fault = compile_item["fault"]
    assert compile_fault["code"] == "limit_exceeded"
    assert compile_fault["details"]["stage"] == "compile"
    assert compile_fault["details"]["budget"] == "max_pattern_nodes"

    parse_item = _extension_validation_item(
        tmp_path / "parse",
        target,
        limits=Limits(enforced=True, workers=1, relaxng_derivative_states=1),
        resources=resources,
        files=files,
    )
    parse_fault = parse_item["fault"]
    assert parse_fault["code"] == "limit_exceeded"
    assert parse_fault["details"]["stage"] == "validate"
    assert parse_fault["details"]["budget"] == "max_derivative_states"


def test_catalog_remote_schema_validation_uses_grant_cache_entries(tmp_path):
    import json as _json

    from pyxsd.mcp.worker_protocol import CatalogCacheEntry, CatalogCacheOrigin

    url = "https://example.test/remote.xsd"
    digest = sha256(XSD).hexdigest()
    resources = f"""
[resources.remote]
revision = "1"
url = "{url}"
sha256 = "{digest}"
media_type = "application/xml"

[schemas.remote]
revision = "1"
language = "xsd"
resource = "resource/remote@1"
acquisition = {{ origins = ["https://example.test"], max_response_bytes = 10 }}
"""
    target = "catalog:worker/schema/remote@1"
    root = tmp_path / "grant"
    (root / "objects" / "sha256").mkdir(parents=True)
    (root / "metadata").mkdir(parents=True)
    (root / "objects" / "sha256" / digest).write_bytes(XSD)
    (root / "metadata" / f"{digest}.json").write_text(
        _json.dumps(
            {
                "format": 1,
                "origins": [{"chain": [url, url], "source_id": "catalog.toml"}],
                "entries": {},
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    origin = CatalogCacheOrigin(chain=(url, url), source_id="catalog.toml")
    entry = CatalogCacheEntry(
        record_id="catalog:worker/resource/remote@1",
        source_digest=digest,
        origins=(origin,),
        staged=f"objects/sha256/{digest}",
    )
    matched = _extension_validation_item(
        tmp_path / "matched",
        target,
        grant=(root, (entry,)),
        resources=resources,
    )
    assert matched["fault"] is None, matched
    assert matched["base_valid"] is True

    missing = _extension_validation_item(
        tmp_path / "missing",
        target,
        grant=(root, ()),
        resources=resources,
    )
    assert missing["fault"] is not None
    assert missing["fault"]["code"] == "resource-denied"
    assert "pyxsd_catalog_fetch" in missing["fault"]["message"]


def test_catalog_archive_schema_provenance_uses_entry_digest(tmp_path):
    import io
    import zipfile

    from pyxsd.catalog import (
        Catalog,
        CatalogResourcePolicy,
        FileCatalogSource,
        ResourceCache,
        ResourceLimits,
        VerifiedResourceStore,
    )
    from pyxsd.mcp.services.operations import _resolved_grammar_digest
    from pyxsd.remote import RemoteResourcePolicy

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("dir/main.xsd", XSD)
    archive_bytes = archive.getvalue()
    main_digest = sha256(XSD).hexdigest()
    archive_digest = sha256(archive_bytes).hexdigest()
    resources = f"""
[resources.archive]
revision = "1"
path = "schema.zip"
sha256 = "{archive_digest}"
media_type = "application/zip"
archive_entry = "dir/main.xsd"

[schemas.archive]
revision = "1"
language = "xsd"
resource = "resource/archive@1"

[formats.plain]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
"""
    item = _extension_validation_item(
        tmp_path / "archive",
        "catalog:worker/schema/archive@1",
        resources=resources,
        files={"schema.zip": archive_bytes},
    )
    assert item["fault"] is None, item
    assert item["base_valid"] is True
    assert item["provenance"]["schema_sha256"] == main_digest
    assert item["provenance"]["schema_sha256"] != archive_digest

    manifest = (
        'catalog_version = 1\nmanifest_id = "mcp/archive-digest"\n'
        'namespace = "worker"\nmanifest_revision = "1"\n' + resources
    )
    path = tmp_path / "archive-catalog.toml"
    path.write_text(manifest, encoding="utf-8")
    (tmp_path / "schema.zip").write_bytes(archive_bytes)
    catalog = Catalog.load([FileCatalogSource(path)])
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(),
        store=VerifiedResourceStore(ResourceCache(tmp_path / "digest-cache"), ResourceLimits()),
    )
    record = catalog.resolve("catalog:worker/schema/archive@1")
    assert _resolved_grammar_digest(policy, record) == main_digest
    format_record = catalog.resolve("catalog:worker/format/plain@1")
    assert (
        _resolved_grammar_digest(policy, format_record)
        == sha256(str(format_record.id).encode("utf-8")).hexdigest()
    )


def test_exploration_archive_schema_without_entry_pin_verifies_member_digest(tmp_path):
    import io
    import zipfile

    from tests.test_remote_policy import FakeTransport, Resolver, response

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("dir/main.xsd", XSD)
    archive_bytes = archive.getvalue()
    archive_digest = sha256(archive_bytes).hexdigest()
    url = "https://example.test/schema.zip"
    manifest = f"""
catalog_version = 1
manifest_id = "mcp/test_extension_operations/archive-exploration"
namespace = "remote"
manifest_revision = "1"

[resources.archive]
revision = "1"
url = "{url}"
media_type = "application/zip"
sha256 = "{archive_digest}"
archive_entry = "dir/main.xsd"

[schemas.archive]
revision = "1"
language = "xsd"
resource = "resource/archive@1"
"""

    async def scenario():
        async with connected(tmp_path / "server", execution_backend="trusted-local") as (
            client,
            services,
        ):
            workspace = await create_workspace(client)
            await _upload(
                client,
                workspace,
                {"remote.toml": manifest, "drawing.xml": _drawing()},
            )
            transport = FakeTransport({url: response(url, archive_bytes)})
            services.pipeline.remote_transport = transport
            services.pipeline.remote_resolver = Resolver()
            fetched = await _ok(
                client,
                "pyxsd_catalog_fetch",
                {
                    "workspace_id": workspace,
                    "catalog_manifests": [{"path": "remote.toml"}],
                    "refs": ["catalog:remote/resource/archive@1"],
                    "allow_network": True,
                },
            )
            assert fetched["data"]["fetched"][0]["sha256"] == archive_digest
            validated = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.xml"},
                    "target": "catalog:remote/schema/archive@1",
                    "catalog_manifests": [{"path": "remote.toml"}],
                    "extension_validation": "report",
                },
            )
            assert validated["data"]["base_valid"] is True
            assert transport.requests == [url]

    anyio.run(scenario)


def test_exploration_catalog_resource_policy_without_pipeline(tmp_path):
    from types import SimpleNamespace

    from pyxsd.catalog import Catalog, FileCatalogSource
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.mcp.services.exploration import ExplorationService

    manifest = tmp_path / "empty-catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "mcp/empty"\n'
        'namespace = "worker"\nmanifest_revision = "1"\n',
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    service = object.__new__(ExplorationService)
    service.pipeline = None
    policy = service._catalog_resource_policy(SimpleNamespace(root=tmp_path), catalog)
    assert policy.store.cache.root == tmp_path / ".pyxsd-cache"
    assert policy.fetch_mode is FetchMode.OFFLINE
    assert not (tmp_path / ".pyxsd-cache").exists()
