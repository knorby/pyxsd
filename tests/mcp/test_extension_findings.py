"""MCP additive extension validation, retained findings, explanation and query identity."""

from __future__ import annotations

import base64
import importlib.metadata
import json
import sys
import tomllib
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.catalog.test_extension_inventory import collection_entry, envelope_toml
from tests.mcp.test_server import connected, create_workspace, structured

from pydantic import ValidationError
from pyxsd import Extensions, validation_rule
from pyxsd.mcp.config import Limits
from pyxsd.mcp.contracts import ExplainIssueRequest, ValidateDocumentRequest
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.responses import render_result
from pyxsd.validation import IssueSeverity, ValidationIssue

XML_TARGET = "catalog:demo/schema/shapes@1"
RNG_TARGET = "catalog:demo/schema/rng@1"
JSON_SCHEMA_TARGET = "catalog:demo/schema/data@1"
JSON_FORMAT_TARGET = "catalog:demo/format/data@1"
STRICT_TARGET = "catalog:demo/schema/strict@1"
SHAPES_KEY = "demo:shapes@1"
GHOST_KEY = "demo:ghost@1"
RNG_KEY = "demo:rng@1"
STRICT_KEY = "demo:strict@1"
DATA_KEY = "demo:data@1"
PACKAGE = "t18_ext_fixture"
SPEC_LINK = "https://www.w3.org/TR/2008/REC-SVGTiny12-20081222/struct.html#UseElement"
GUIDANCE = "Break the local reference cycle by removing or redirecting one xlink:href."
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"

FACTORY_CALLS: list[str] = []
RULE_CALLS: list[str] = []

XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="drawing">
    <xs:complexType>
      <xs:sequence><xs:any minOccurs="0" maxOccurs="unbounded" processContents="skip"/></xs:sequence>
      <xs:anyAttribute processContents="skip"/>
    </xs:complexType>
  </xs:element>
</xs:schema>"""
DEFS_XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:attributeGroup name="commonAttrs"><xs:attribute name="id" type="xs:string"/></xs:attributeGroup>
</xs:schema>"""
STRICT_XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="drawing"><xs:complexType>
    <xs:attribute name="r1" type="xs:string" use="required"/>
    <xs:attribute name="r2" type="xs:string" use="required"/>
    <xs:attribute name="r3" type="xs:string" use="required"/>
    <xs:attribute name="r4" type="xs:string" use="required"/>
    <xs:attribute name="warn" type="xs:string"/>
  </xs:complexType></xs:element>
</xs:schema>"""
RNG_BYTES = b"""<element name="drawing" xmlns="http://relaxng.org/ns/structure/1.0">
  <zeroOrMore><element name="g"><zeroOrMore><element name="use"><attribute name="href"><text/></attribute></element></zeroOrMore></element></zeroOrMore>
</element>"""
JSON_SCHEMA = (
    b'{"type": "object", "required": ["items"], "properties": {"items": {"type": "array"}}}'
)
VIEW_XSLT = (
    '<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
    '<xsl:template match="/"><html xmlns="http://www.w3.org/1999/xhtml">'
    "<body>rendered</body></html></xsl:template></xsl:stylesheet>"
).encode("ascii")

CYCLE_XML = (
    '<drawing xmlns:xlink="http://www.w3.org/1999/xlink">'
    '<g id="a"><use xlink:href="#b"/></g><g id="b"><use xlink:href="#a"/></g></drawing>'
)
ACYCLE_XML = (
    '<drawing xmlns:xlink="http://www.w3.org/1999/xlink">'
    '<g id="a"><use xlink:href="#c"/></g><g id="b"><use xlink:href="#a"/></g></drawing>'
)


def _root_attr(doc, name: str):
    try:
        base = doc.view_at("/drawing").location
    except KeyError:
        return None
    location = replace(base, attribute=name)
    lookup = doc.locate(location)
    return location if lookup.status == "attribute" and lookup.bound == "1" else None


def _use_pair(doc):
    locs = []
    for path in ("/drawing/g[1]/use[1]", "/drawing/g[2]/use[1]"):
        try:
            location = replace(doc.view_at(path).location, attribute=XLINK_HREF)
        except KeyError:
            return None
        lookup = doc.locate(location)
        if lookup.status != "attribute":
            return None
        locs.append((location, str(lookup.bound)))
    return locs


class GhostRules:
    @validation_rule("never")
    def never(self):
        RULE_CALLS.append("ghost")
        return [ValidationIssue(IssueSeverity.ERROR, "never", "Should not run")]


def shapes():
    FACTORY_CALLS.append("shapes")
    extensions = Extensions(collection="demo:shapes", revision="1")

    @extensions.for_document
    @validation_rule("circular-use")
    def circular_use(doc):
        RULE_CALLS.append("circular-use")
        pair = _use_pair(doc)
        if pair is None or [value for _loc, value in pair] != ["#b", "#a"]:
            return []
        first, second = pair[0][0], pair[1][0]
        common = {
            "link": SPEC_LINK,
            "guidance": GUIDANCE,
            "chain": ["#a", "#b", "#a"],
            "expected": "acyclic local use references",
            "observed": "#a -> #b -> #a",
        }
        return [
            ValidationIssue(
                IssueSeverity.ERROR,
                "circular-use",
                "Local use reference cycle from #a",
                location=second,
                related_locations=(first,),
                details=dict(common),
            ),
            ValidationIssue(
                IssueSeverity.ERROR,
                "circular-use",
                "Local use reference cycle closes at first reference",
                location=first,
                related_locations=(second,),
                details=dict(common),
            ),
        ]

    @extensions.for_document
    @validation_rule("warn-note", requires="lexical")
    def warn_note(doc):
        RULE_CALLS.append("warn-note")
        location = _root_attr(doc, "warn")
        if location is None:
            return []
        return [
            ValidationIssue(
                IssueSeverity.WARNING,
                "drawing-advisory",
                "Advisory drawing note",
                location=location,
                details={
                    "guidance": "Review the advisory attribute.",
                    "link": "https://example.test/warn",
                },
            )
        ]

    @extensions.for_document
    @validation_rule("many-notes", requires="lexical")
    def many_notes(doc):
        RULE_CALLS.append("many-notes")
        location = _root_attr(doc, "many")
        if location is None:
            return []
        return [
            ValidationIssue(
                IssueSeverity.WARNING,
                "many-note",
                f"note {index}",
                location=location,
                details={
                    "guidance": f"guidance {index}",
                    "link": f"https://example.test/n/{index}",
                },
            )
            for index in range(105)
        ]

    extensions.for_occurrence("/drawing/ghost", mixin=GhostRules)
    return extensions


def ghost():
    FACTORY_CALLS.append("ghost")
    extensions = Extensions(collection="demo:ghost", revision="1")
    extensions.for_occurrence("/drawing/ghost", mixin=GhostRules)
    return extensions


class NativeItem:
    @validation_rule("flagged", requires="lexical")
    def flagged(self):
        RULE_CALLS.append("native-flagged")
        return [
            ValidationIssue(
                IssueSeverity.ERROR,
                "native-item-flag",
                "Native item is flagged",
                details={
                    "guidance": "Inspect items/0.",
                    "link": "https://example.test/native#items",
                },
            )
        ]


def native_data():
    FACTORY_CALLS.append("data")
    extensions = Extensions(collection="demo:data", revision="1")
    extensions.for_pointer("/items/0", mixin=NativeItem)
    return extensions


def rng_shapes():
    FACTORY_CALLS.append("rng")
    extensions = Extensions(collection="demo:rng", revision="1")

    @extensions.for_document
    @validation_rule("rng-use-note")
    def rng_use_note(doc):
        RULE_CALLS.append("rng-use-note")
        try:
            location = doc.view_at("/drawing/g[1]/use[1]").location
        except KeyError:
            return []
        return [
            ValidationIssue(
                IssueSeverity.ERROR,
                "rng-use-check",
                "First RNG use needs review",
                location=location,
                details={
                    "guidance": "Check first use href.",
                    "link": "https://example.test/rng#use",
                },
            )
        ]

    return extensions


def strict_rules():
    FACTORY_CALLS.append("strict")
    extensions = Extensions(collection="demo:strict", revision="1")

    @extensions.for_document
    @validation_rule("strict-warn", requires="lexical")
    def strict_warn(doc):
        RULE_CALLS.append("strict-warn")
        try:
            location = doc.view_at("/drawing").location
        except KeyError:
            return []
        return [
            ValidationIssue(
                IssueSeverity.WARNING,
                "strict-note",
                f"strict warning {index}",
                location=location,
                details={
                    "guidance": f"strict guidance {index}",
                    "link": f"https://example.test/strict/{index}",
                },
            )
            for index in range(3)
        ]

    return extensions


def _inventory(builder) -> dict:
    return tomllib.loads(builder.describe().to_manifest())


def _manifest(
    inventory_shapes, inventory_ghost, inventory_data, inventory_rng, inventory_strict
) -> str:
    entries = [
        collection_entry(
            name="shapes",
            revision="1",
            target=XML_TARGET,
            binding="xsd",
            supplier="t18-extension-fixture",
            entry_point="shapes",
            inventory=inventory_shapes,
        ),
        collection_entry(
            name="ghost",
            revision="1",
            target=XML_TARGET,
            binding="xsd",
            supplier="t18-extension-fixture",
            entry_point="ghost",
            inventory=inventory_ghost,
        ),
        collection_entry(
            name="data",
            revision="1",
            target=JSON_SCHEMA_TARGET,
            binding="json",
            supplier="t18-extension-fixture",
            entry_point="data",
            inventory=inventory_data,
        ),
        collection_entry(
            name="rng",
            revision="1",
            target=RNG_TARGET,
            binding="rng",
            supplier="t18-extension-fixture",
            entry_point="rng",
            inventory=inventory_rng,
        ),
        collection_entry(
            name="strict",
            revision="1",
            target=STRICT_TARGET,
            binding="xsd",
            supplier="t18-extension-fixture",
            entry_point="strict",
            inventory=inventory_strict,
        ),
    ]
    return (
        envelope_toml(
            payload={
                "collections": entries,
                "defaults": [
                    {"target": XML_TARGET, "keys": [SHAPES_KEY]},
                    {"target": JSON_SCHEMA_TARGET, "keys": [DATA_KEY]},
                    {"target": RNG_TARGET, "keys": [RNG_KEY]},
                    {"target": STRICT_TARGET, "keys": [STRICT_KEY]},
                ],
                "selections": [
                    {
                        "owner": "profile/check@1",
                        "action": "check-shapes",
                        "policy": {
                            "collections": [SHAPES_KEY],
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

[resources.strict]
revision = "1"
path = "strict.xsd"
sha256 = "{sha256(STRICT_XSD).hexdigest()}"
media_type = "application/xml"

[schemas.strict]
revision = "1"
language = "xsd"
resource = "resource/strict@1"

[resources.rng]
revision = "1"
path = "drawing.rng"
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

[resources.unsupported]
revision = "1"
path = "schematron.sch"
sha256 = "{sha256(b"<schema/>").hexdigest()}"
media_type = "application/xml"

[schemas.shapes]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"

[schemas.rng]
revision = "1"
language = "rng"
resource = "resource/rng@1"

[schemas.data]
revision = "1"
language = "json-schema"
resource = "resource/json-schema@1"

[schemas.unsupported]
revision = "1"
language = "schematron"
resource = "resource/unsupported@1"

[formats.data]
revision = "1"
representation = "xdm-map"
media_type = "application/json"

[formats.drawing]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["drawing"]

[formats.xhtml]
revision = "1"
representation = "xdm-document"
media_type = "application/xhtml+xml"

[providers.xslt]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "pyxsd.pipeline.xslt:XsltProvider"
capabilities = ["transform.xslt"]

[transforms.to-xhtml]
revision = "1"
input = "format/drawing@1"
output = "format/xhtml@1"
provider = "provider/xslt@1"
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

[implementations.to-xhtml]
revision = "1"
formula = "formula/render@1"
steps = ["transform/to-xhtml@1"]
modes = [{{ transport = "in-process" }}]
"""
    )


GRANTS = {
    SHAPES_KEY: f"{PACKAGE}.bindings:shapes",
    GHOST_KEY: f"{PACKAGE}.bindings:ghost",
    DATA_KEY: f"{PACKAGE}.bindings:data",
    RNG_KEY: f"{PACKAGE}.bindings:rng",
    STRICT_KEY: f"{PACKAGE}.bindings:strict",
}


@pytest.fixture
def installed_catalog(tmp_path, monkeypatch):
    canonical = "tests.mcp.test_extension_findings"
    if __name__ != canonical and canonical not in sys.modules:
        sys.modules[canonical] = sys.modules[__name__]
    FACTORY_CALLS.clear()
    RULE_CALLS.clear()
    package = tmp_path / PACKAGE
    package.mkdir()
    (package / "__init__.py").touch()
    marker = package / "imported"
    (package / "bindings.py").write_text(
        "from pathlib import Path\n"
        f"from {canonical} import ghost, native_data as data, rng_shapes as rng, shapes, strict_rules as strict\n"
        "Path(__file__).with_name('imported').touch()\n",
        encoding="ascii",
    )
    (package / "catalog.toml").write_text(
        _manifest(
            _inventory(shapes()),
            _inventory(ghost()),
            _inventory(native_data()),
            _inventory(rng_shapes()),
            _inventory(strict_rules()),
        ),
        encoding="utf-8",
    )
    (package / "shapes.xsd").write_bytes(XSD)
    (package / "drawing.rng").write_bytes(RNG_BYTES)
    (package / "strict.xsd").write_bytes(STRICT_XSD)
    (package / "data.schema.json").write_bytes(JSON_SCHEMA)
    (package / "view.xsl").write_bytes(VIEW_XSLT)
    (package / "schematron.sch").write_bytes(b"<schema/>")
    info = tmp_path / f"{PACKAGE}-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: t18-extension-fixture\nVersion: 1.0\n", encoding="ascii")
    (info / "entry_points.txt").write_text(
        f"[pyxsd.catalog]\nfixture = {PACKAGE}\n"
        f"[pyxsd.bindings]\nshapes = {PACKAGE}.bindings:shapes\n"
        f"ghost = {PACKAGE}.bindings:ghost\n"
        f"data = {PACKAGE}.bindings:data\n"
        f"rng = {PACKAGE}.bindings:rng\n"
        f"strict = {PACKAGE}.bindings:strict\n",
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
                "drawing.rng",
                "strict.xsd",
                "data.schema.json",
                "view.xsl",
                "schematron.sch",
            )
        ),
        encoding="ascii",
    )
    dist = importlib.metadata.Distribution.at(info)
    points = list(dist.entry_points)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda *, group: tuple(point for point in points if point.group == group),
    )
    FACTORY_CALLS.clear()
    try:
        yield package, marker
    finally:
        for name in list(sys.modules):
            if name == PACKAGE or name.startswith(PACKAGE + "."):
                sys.modules.pop(name, None)
        FACTORY_CALLS.clear()
        RULE_CALLS.clear()


class InProcessValidation:
    """Run validation frames in-process through the real frame codec."""

    def __init__(self, limits):
        self.limits = limits
        self.calls = []

    async def run_validation(self, request, *, deadline):
        del deadline
        self.calls.append(request)
        from pyxsd.mcp.execution_main import decode_execution_request
        from pyxsd.mcp.services.operations import execute_validation_request
        from pyxsd.mcp.worker_protocol import encode_frame

        frame = encode_frame(request, max_bytes=request.limits.request_bytes)
        validated = decode_execution_request(frame, max_bytes=request.limits.request_bytes)
        return execute_validation_request(validated)


def _install_validation(services):
    runtime = InProcessValidation(services.inputs.limits)
    services.exploration.trusted_execution = runtime
    return runtime


async def _put(client, workspace, files: dict[str, str]):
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


def _artifact_ref_dict(ref):
    return {
        "id": ref["id"],
        "path": ref["path"],
        "media_type": ref["media_type"],
        "size": ref["size"],
        "digest": ref["digest"],
        "created_at": ref["created_at"],
        "kind": ref["kind"],
    }


def test_report_success_still_explains_cycle(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path / "main",
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            runtime = _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {"drawing.svg": CYCLE_XML, "shapes.xsd": XSD.decode("ascii")},
            )
            first = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                    "page": {"limit": 1},
                },
            )
            data1 = first["data"]
            base_valid = data1["base_valid"]
            effective_valid = data1["effective_valid"]
            rules_valid = data1["rules_valid"]
            assert base_valid and effective_valid and not rules_valid
            assert data1["valid"] is True
            assert data1["report"] is None
            assert data1["extension"]["outcome"] == "violations"
            assert first["page"]["returned"] == 1 and first["page"]["truncated"] is True
            assert first["page"]["next_cursor"] is not None
            detail_ref = data1["extension"]["report"]
            assert detail_ref["kind"] == "report"
            assert detail_ref in first["artifacts"]

            second = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                    "page": {"limit": 1, "cursor": first["page"]["next_cursor"]},
                },
            )
            assert second["page"]["returned"] == 1 and second["page"]["truncated"] is False
            assert second["page"]["next_cursor"] is None
            item2 = second["data"]["extension"]["issues"][0]
            index2 = second["data"]["extension"]["offset"] + 0
            assert item2["location"]["attribute"] == XLINK_HREF
            assert item2["related_locations"][0]["attribute"] == XLINK_HREF
            assert len(second["artifacts"]) == 1

            # Cursors bind the target, selection and policy.
            stale = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "enforce",
                    "page": {"limit": 1, "cursor": first["page"]["next_cursor"]},
                },
            )
            assert stale["code"] == "invalid_cursor"

            factory_calls = list(FACTORY_CALLS)
            rule_calls = list(RULE_CALLS)
            trusted_calls = len(runtime.calls)
            released = await client.call_tool(
                "pyxsd_manage_workspace", {"action": "release", "workspace_id": workspace}
            )
            assert released.is_error is False

            explained = await _ok(
                client,
                "pyxsd_explain_issue",
                {
                    "code": item2["code"],
                    "report": detail_ref,
                    "issue_index": index2,
                },
            )
            edata = explained["data"]
            assert edata["known"] is True
            assert edata["guidance"] == GUIDANCE
            assert edata["link"] == SPEC_LINK
            assert edata["issue"]["details"]["guidance"] == GUIDANCE
            assert edata["issue"]["details"]["link"] == SPEC_LINK
            assert edata["issue"]["details"]["chain"] == ["#a", "#b", "#a"]
            assert edata["issue"]["location_precision"] == "exact"
            assert edata["locations"][0] == edata["issue"]["location"]
            assert edata["locations"][1:] == edata["related_locations"]
            primary = edata["issue"]["location"]
            related = edata["related_locations"][0]
            assert primary["path"] != related["path"]

            # Page 1 issue is retained in the same full report artifact.
            explained_first = await _ok(
                client,
                "pyxsd_explain_issue",
                {"code": "circular-use", "report": detail_ref, "issue_index": 0},
            )
            assert explained_first["data"]["issue"]["message"] != item2["message"]

            # Supplier factory, rules and trusted runner never re-execute on explanation.
            assert factory_calls == FACTORY_CALLS
            assert rule_calls == RULE_CALLS
            assert len(runtime.calls) == trusted_calls

            # Locate both precise original occurrences through pyxsd_query_document.
            fresh = await create_workspace(client)
            await _put(
                client,
                fresh,
                {"drawing.svg": CYCLE_XML, "shapes.xsd": XSD.decode("ascii")},
            )
            for location in (primary, related):
                expected_value = "#b" if location["path"][1]["index"] == 1 else "#a"
                found = await _ok(
                    client,
                    "pyxsd_query_document",
                    {
                        "workspace_id": fresh,
                        "document": {"path": "drawing.svg"},
                        "schema_ref": {"source": {"path": "shapes.xsd"}},
                        "location": location,
                    },
                )
                assert found["page"]["total"] == 1 and len(found["data"]["results"]) == 1
                assert found["data"]["location_status"] == "attribute"
                node = found["data"]["results"][0]
                assert node["attribute"] == {"name": XLINK_HREF, "value": expected_value}
                assert node["location"]["path"] == location["path"]
                element_subtree = await _ok(
                    client,
                    "pyxsd_query_document",
                    {
                        "workspace_id": fresh,
                        "document": {"path": "drawing.svg"},
                        "schema_ref": {"source": {"path": "shapes.xsd"}},
                        "location": {**location, "attribute": None},
                        "result": "subtree",
                    },
                )
                sub = element_subtree["data"]["results"][0]
                assert element_subtree["data"]["location_status"] == "bound"
                assert sub["source_faithful"] is True
                raw = base64.b64decode(sub["data"]).decode("utf-8")
                assert "use" in raw and f"{expected_value}" in raw

            missing = await _ok(
                client,
                "pyxsd_query_document",
                {
                    "workspace_id": fresh,
                    "document": {"path": "drawing.svg"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                    "location": {
                        "path": [{"name": "drawing", "index": 1}, {"name": "absent", "index": 1}],
                        "source": primary["source"],
                    },
                },
            )
            assert missing["data"]["results"] == []
            assert missing["data"]["location_status"] == "missing"
            assert missing["page"]["total"] == 0

            both = await _fault(
                client,
                "pyxsd_query_document",
                {
                    "workspace_id": fresh,
                    "document": {"path": "drawing.svg"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                    "xpath": "/drawing",
                    "location": location,
                },
            )
            assert both["code"] == "invalid_argument"
            neither = await _fault(
                client,
                "pyxsd_query_document",
                {
                    "workspace_id": fresh,
                    "document": {"path": "drawing.svg"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                },
            )
            assert neither["code"] == "invalid_argument"
            foreign_source = await _ok(
                client,
                "pyxsd_query_document",
                {
                    "workspace_id": fresh,
                    "document": {"path": "drawing.svg"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                    "location": {**location, "source": "/workspace/other.xml"},
                },
            )
            assert foreign_source["data"]["location_status"] == "missing"
            empty_path = await _ok(
                client,
                "pyxsd_query_document",
                {
                    "workspace_id": fresh,
                    "document": {"path": "drawing.svg"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                    "location": {"path": [], "source": primary["source"]},
                },
            )
            assert empty_path["data"]["location_status"] == "bound"
            assert empty_path["data"]["results"][0]["location"]["path"] == [
                {"name": "drawing", "index": 1}
            ]

    anyio.run(scenario)


def test_plain_validation_keeps_clean_path_and_never_loads_supplier(tmp_path, installed_catalog):
    _package, marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            runtime = _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {"drawing.svg": CYCLE_XML, "shapes.xsd": XSD.decode("ascii")},
            )
            result = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                },
            )
            assert result["data"]["valid"] is True
            assert result["data"]["report"] is None
            assert "extension" not in result["data"]
            assert result["artifacts"] == []
            assert result["page"] is None
            assert runtime.calls == []
            assert FACTORY_CALLS == [] and RULE_CALLS == []
            assert not marker.exists()

            capabilities = (await _ok(client, "pyxsd_capabilities", {}))["data"]
            assert capabilities["extensions"]["validation"]["catalog_target"] is True
            assert capabilities["extensions"]["validation"]["schematron_inside"] is False
            discovery = result["data"].get("discovery")
            assert discovery is None  # service envelope carries provenance; tool adds discovery

    anyio.run(scenario)


def test_schema_ref_extended_modes_and_policy_floor(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path / "schema-ref",
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {"drawing.svg": CYCLE_XML, "shapes.xsd": XSD.decode("ascii")},
            )
            common = {
                "workspace_id": workspace,
                "document": {"path": "drawing.svg"},
                "schema_ref": {"source": {"path": "shapes.xsd"}},
            }
            reported = await _ok(
                client,
                "pyxsd_validate_document",
                {**common, "extension_validation": "report"},
            )
            assert reported["data"]["base_valid"] is True
            assert reported["data"]["rules_valid"] is False
            assert reported["data"]["effective_valid"] is True
            assert reported["data"]["report"] is None
            assert reported["data"]["extension"]["offset"] == 0
            assert len(reported["data"]["extension"]["issues"]) == 2

            enforced = await _ok(
                client,
                "pyxsd_validate_document",
                {**common, "extension_validation": "enforce"},
            )
            assert enforced["data"]["base_valid"] is True
            assert enforced["data"]["effective_valid"] is False
            assert enforced["data"]["rules_valid"] is False

            # Narrowing fields select extensions on a matched schema_ref.
            by_collections = await _ok(
                client,
                "pyxsd_validate_document",
                {**common, "collections": [SHAPES_KEY]},
            )
            assert by_collections["data"]["extension"]["policy"]["collections"] == [SHAPES_KEY]

            # Both target and schema_ref are rejected cleanly.
            both = await _fault(
                client,
                "pyxsd_validate_document",
                {**common, "target": XML_TARGET},
            )
            assert both["code"] == "invalid_argument"
            neither_target = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "extension_validation": "report",
                },
            )
            assert neither_target["code"] == "invalid_argument"

            # schema_ref that matches no catalog schema fails invalid_argument.
            await _put(client, workspace, {"other.xsd": XSD.decode("ascii") + "\n<!--x-->"})
            unmatched = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "schema_ref": {"source": {"path": "other.xsd"}},
                    "extension_validation": "report",
                },
            )
            assert unmatched["code"] == "invalid_argument"

        async with connected(
            tmp_path / "floor",
            execution_backend="trusted-local",
            extension_grants=GRANTS,
            extension_validation="enforce",
        ) as (client, _services):
            _install_validation(_services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {"drawing.svg": CYCLE_XML, "shapes.xsd": XSD.decode("ascii")},
            )
            relaxed = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                },
            )
            assert relaxed["code"] == "invalid_argument"
            # Host enforce floor runs without request narrowing.
            ran = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                },
            )
            assert ran["data"]["effective_valid"] is False

    anyio.run(scenario)


def test_warnings_only_truncated_and_no_match_no_violation_outcomes(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            workspace = await create_workspace(client)
            warn_xml = ACYCLE_XML.replace("<drawing ", '<drawing warn="1" ', 1)
            many_xml = ACYCLE_XML.replace("<drawing ", '<drawing many="1" ', 1)
            await _put(
                client,
                workspace,
                {"doc.svg": warn_xml, "many.svg": many_xml, "acyc.svg": ACYCLE_XML},
            )

            warned = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "doc.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "enforce",
                },
            )
            wd = warned["data"]
            assert (
                wd["base_valid"] is True
                and wd["rules_valid"] is True
                and wd["effective_valid"] is True
            )
            assert wd["report"] is None
            assert wd["extension"]["outcome"] == "warnings"
            assert wd["extension"]["counts"] == {"error": 0, "warning": 1}
            assert wd["extension"]["report"] is not None

            released_warn = await _ok(
                client,
                "pyxsd_explain_issue",
                {
                    "code": "drawing-advisory",
                    "report": wd["extension"]["report"],
                    "issue_index": 0,
                },
            )
            assert released_warn["data"]["issue"]["severity"] == "warning"
            assert released_warn["data"]["guidance"] == "Review the advisory attribute."

            # Truncated rule findings: 105 emitted, 100 retained, 5 suppressed.
            paged = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "many.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                    "page": {"limit": 40},
                },
            )
            ext1 = paged["data"]["extension"]
            assert ext1["truncated"] is True and ext1["suppressed_count"] == 5
            assert ext1["diagnostics_complete"] is False
            assert ext1["finding_count"] == 100
            paged2 = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "many.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                    "page": {"limit": 40, "cursor": paged["page"]["next_cursor"]},
                },
            )
            paged3 = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "many.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                    "page": {"limit": 40, "cursor": paged2["page"]["next_cursor"]},
                },
            )
            ext3 = paged3["data"]["extension"]
            last_local = len(ext3["issues"]) - 1
            issue_index = ext3["offset"] + last_local
            assert issue_index == 99

            await client.call_tool(
                "pyxsd_manage_workspace", {"action": "release", "workspace_id": workspace}
            )
            explained = await _ok(
                client,
                "pyxsd_explain_issue",
                {"code": "many-note", "report": ext1["report"], "issue_index": issue_index},
            )
            assert explained["data"]["issue"]["message"] == "note 99"
            assert explained["data"]["guidance"] == "guidance 99"
            assert explained["data"]["link"] == "https://example.test/n/99"

            # Explain edge errors: out-of-range index and mismatched code.
            out_of_range = await _fault(
                client,
                "pyxsd_explain_issue",
                {"code": "many-note", "report": ext1["report"], "issue_index": 100},
            )
            assert out_of_range["code"] == "not_found"
            mismatch = await _fault(
                client,
                "pyxsd_explain_issue",
                {"code": "circular-use", "report": ext1["report"], "issue_index": 0},
            )
            assert mismatch["code"] == "invalid_argument"

            # Fresh workspace for no-matches and no-violations and disabled execution checks.
            ws2 = await create_workspace(client)
            await _put(client, ws2, {"acyc.svg": ACYCLE_XML, "warn.svg": warn_xml})
            ghosted = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": ws2,
                    "document": {"path": "acyc.svg"},
                    "target": XML_TARGET,
                    "collections": [GHOST_KEY],
                    "extension_validation": "report",
                },
            )
            gd = ghosted["data"]
            assert gd["extension"]["outcome"] == "no-matches"
            assert gd["extension"]["matched_count"] == 0
            assert gd["rules_valid"] is True and gd["effective_valid"] is True
            assert gd["report"] is None and gd["extension"]["report"] is None
            assert ghosted["artifacts"] == []
            assert "ghost" not in RULE_CALLS

            clean = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": ws2,
                    "document": {"path": "acyc.svg"},
                    "target": XML_TARGET,
                },
            )
            cd = clean["data"]
            assert cd["extension"]["outcome"] == "no-violations"
            assert cd["extension"]["matched_count"] > 0
            assert cd["extension"]["violation_count"] == 0
            assert cd["extension"]["reason"] != gd["extension"]["reason"]

            # Envelope result spill keeps the report artifact reference.
            envelope = await services.exploration.validate_document(
                ValidateDocumentRequest(
                    workspace_id=ws2,
                    document={"path": "warn.svg"},
                    target=XML_TARGET,
                )
            )
            assert envelope.data["extension"]["report"] is not None
            ext_block = envelope.data["extension"]
            big_data = {
                **envelope.data,
                "extension": {**ext_block, "issues": ext_block["issues"] * 50},
            }
            envelope = envelope.model_copy(update={"data": big_data})
            original_limits = services.outputs.limits
            services.outputs.limits = Limits(
                enforced=True, result_bytes=3000, output_bytes=10_000_000
            )
            try:
                rendered = await render_result(envelope, services.outputs)
            finally:
                services.outputs.limits = original_limits
            refs = rendered["structuredContent"]["artifacts"]
            assert any(ref["kind"] == "result" for ref in refs)
            # Even after envelope spill, the retained rule report reference explains issues.
            orig_issue = services.exploration._issue

            async def traced_issue(req):
                try:
                    return await orig_issue(req)
                except Exception as e:
                    tb = e.__traceback__
                    while tb.tb_next is not None:
                        tb = tb.tb_next
                    locs = tb.tb_frame.f_locals
                    print(
                        "ISSUE LOCALS:",
                        {k: (v if k != "data" else len(v)) for k, v in locs.items()},
                        "report=",
                        locs.get("report"),
                    )
                    raise

            services.exploration._issue = traced_issue
            after_spill = await _ok(
                client,
                "pyxsd_explain_issue",
                {
                    "code": "drawing-advisory",
                    "report": envelope.data["extension"]["report"],
                    "issue_index": 0,
                },
            )
            assert after_spill["data"]["guidance"] == "Review the advisory attribute."

    anyio.run(scenario)


def test_disabled_execution_and_disabled_policy_and_incomplete_cases(tmp_path, installed_catalog):
    _package, marker = installed_catalog

    async def scenario():
        # Execution disabled: rule-enabled extended run faults without supplier import;
        # extension_validation='off' stays on the clean path and reports disabled stage.
        async with connected(
            tmp_path / "disabled",
            execution_backend="disabled",
            extension_grants=GRANTS,
        ) as (client, _services):
            workspace = await create_workspace(client)
            await _put(
                client, workspace, {"drawing.svg": CYCLE_XML, "shapes.xsd": XSD.decode("ascii")}
            )
            off = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                    "extension_validation": "off",
                },
            )
            assert off["data"]["extension"]["status"] == "disabled"
            assert off["data"]["extension"]["outcome"] == "disabled"
            assert off["data"]["rules_valid"] is None
            assert off["data"]["effective_valid"] is True
            assert off["data"]["report"] is None and off["artifacts"] == []
            assert FACTORY_CALLS == []

            unavailable = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                },
            )
            assert unavailable["code"] == "execution_unavailable"
            assert unavailable["details"]["status"] == "unavailable"
            assert FACTORY_CALLS == [] and not marker.exists()

            native_off_unavailable = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": JSON_SCHEMA_TARGET,
                    "extension_validation": "off",
                },
            )
            assert native_off_unavailable["code"] == "execution_unavailable"

        async with connected(
            tmp_path / "incomplete",
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {
                    "drawing.svg": ACYCLE_XML,
                    "unknown.xml": "<unknown/>",
                    "shapes.xsd": XSD.decode("ascii"),
                },
            )
            mandatory = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                    "rule_ids": ["demo:shapes@1#never"],
                },
            )
            md = mandatory["data"]
            assert (
                md["base_valid"] is True
                and md["rules_valid"] is None
                and md["effective_valid"] is None
            )
            assert md["extension"]["required_incomplete"] is True
            assert md["extension"]["operational_gate_failure"] is True
            assert md["extension"]["outcome"] == "unavailable"
            unavail_issue = md["extension"]["issues"][0]
            assert unavail_issue["code"] == "extension-rule-unavailable"
            assert unavail_issue["details"]["status"] == "unavailable"
            explained = await _ok(
                client,
                "pyxsd_explain_issue",
                {
                    "code": "extension-rule-unavailable",
                    "report": md["extension"]["report"],
                    "issue_index": 0,
                },
            )
            assert explained["data"]["known"] is True
            assert explained["data"]["actions"]

            # Base-invalid document blocks typed rules: optional incomplete, base report + rule report both retained.
            blocked = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "unknown.xml"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                    "extension_validation": "report",
                },
            )
            bd = blocked["data"]
            assert (
                bd["base_valid"] is False
                and bd["valid"] is False
                and bd["effective_valid"] is False
            )
            assert bd["report"] is not None and bd["binding_available"] is False
            assert bd["extension"]["status"] == "incomplete"
            assert bd["extension"]["required_incomplete"] is False
            assert bd["extension"]["outcome"] == "incomplete"
            assert bd["extension"]["rules_valid"] is None
            kinds = [ref["kind"] for ref in blocked["artifacts"]]
            assert kinds == ["report", "report"]
            blocked_rule = next(
                issue
                for issue in bd["extension"]["issues"]
                if issue["code"] == "extension-rule-blocked"
            )
            assert blocked_rule["location"] is None
            blocked_index = bd["extension"]["issues"].index(blocked_rule)
            explained_blocked = await _ok(
                client,
                "pyxsd_explain_issue",
                {
                    "code": "extension-rule-blocked",
                    "report": bd["extension"]["report"],
                    "issue_index": blocked_index,
                },
            )
            assert explained_blocked["data"]["locations"] == []

            # Malformed XML on extended path faults like clean validation and imports no supplier.
            await _put(client, workspace, {"broken.xml": "<drawing>"})
            malformed = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "broken.xml"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                    "extension_validation": "report",
                },
            )
            assert malformed["code"] == "invalid_xml"
            missing_doc = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "absent.xml"},
                    "target": XML_TARGET,
                },
            )
            assert missing_doc["code"] == "not_found"

    anyio.run(scenario)


def test_native_catalog_target_validation_and_explanation(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {
                    "data.json": '{"items": [{"n": 1}]}',
                    "bad-schema.json": '{"other": 1}',
                    "broken.json": "{not-json",
                    "no-vocab.json": '{"items": []}',
                },
            )
            reported = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "data.json"},
                    "target": JSON_SCHEMA_TARGET,
                    "extension_validation": "report",
                },
            )
            rd = reported["data"]
            assert (
                rd["base_valid"] is True
                and rd["rules_valid"] is False
                and rd["effective_valid"] is True
            )
            assert rd["report"] is None
            issue = rd["extension"]["issues"][0]
            assert issue["location"]["pointer"] == "/items/0"

            enforced = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "data.json"},
                    "target": JSON_SCHEMA_TARGET,
                    "extension_validation": "enforce",
                },
            )
            assert enforced["data"]["effective_valid"] is False

            await client.call_tool(
                "pyxsd_manage_workspace", {"action": "release", "workspace_id": workspace}
            )
            explained = await _ok(
                client,
                "pyxsd_explain_issue",
                {"code": "native-item-flag", "report": rd["extension"]["report"], "issue_index": 0},
            )
            assert explained["data"]["guidance"] == "Inspect items/0."
            assert explained["data"]["issue"]["location"]["pointer"] == "/items/0"
            assert explained["data"]["query"]["pointer"] == "/items/0"

            ws2 = await create_workspace(client)
            await _put(
                client,
                ws2,
                {
                    "bad-schema.json": '{"other": 1}',
                    "broken.json": "{not-json",
                    "format-only.json": '{"items": []}',
                },
            )
            base_invalid = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": ws2,
                    "document": {"path": "bad-schema.json"},
                    "target": JSON_SCHEMA_TARGET,
                },
            )
            bid = base_invalid["data"]
            assert (
                bid["base_valid"] is False
                and bid["valid"] is False
                and bid["effective_valid"] is False
            )
            assert bid["report"] is not None
            assert (
                len(base_invalid["artifacts"]) == 1
            )  # base report only; pointer rule matched nothing
            assert bid["extension"]["report"] is None and bid["extension"]["finding_count"] == 0

            broken = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": ws2,
                    "document": {"path": "broken.json"},
                    "target": JSON_SCHEMA_TARGET,
                },
            )
            assert broken["code"] in ("invalid_argument", "invalid_json")

            format_only = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": ws2,
                    "document": {"path": "format-only.json"},
                    "target": JSON_FORMAT_TARGET,
                },
            )
            assert format_only["data"]["base_valid"] is None
            assert format_only["data"]["extension"]["outcome"] == "no-matches"

            # Non-native, non-schema catalog target rejected with invalid_argument.
            bad_target = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": ws2,
                    "document": {"path": "format-only.json"},
                    "target": "catalog:demo/resource/shapes@1",
                },
            )
            assert bad_target["code"] == "invalid_argument"

    anyio.run(scenario)


def test_catalog_target_xml_without_workspace_schema_and_rng(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {
                    "drawing.svg": CYCLE_XML,
                    "rng-doc.xml": '<drawing><g><use href="#x"/></g></drawing>',
                    "drawing.rng": RNG_BYTES.decode("ascii"),
                },
            )
            # Only the drawing is in the workspace; schema and include live in the installed package.
            extended = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                },
            )
            assert extended["data"]["base_valid"] is True
            assert extended["data"]["rules_valid"] is False
            assert extended["data"]["extension"]["finding_count"] == 2

            rng_extended = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "rng-doc.xml"},
                    "target": RNG_TARGET,
                    "extension_validation": "report",
                },
            )
            rgd = rng_extended["data"]
            assert rgd["base_valid"] is True and rgd["rules_valid"] is False
            assert rgd["extension"]["issues"][0]["code"] == "rng-use-check"

            # schema_ref with format='relax-ng' matched to catalog RNG schema by digest.
            rng_ref = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "rng-doc.xml"},
                    "schema_ref": {"source": {"path": "drawing.rng"}, "format": "relax-ng"},
                    "extension_validation": "report",
                },
            )
            assert rng_ref["data"]["rules_valid"] is False
            assert rng_ref["data"]["extension"]["issues"][0]["code"] == "rng-use-check"

            # Location lookup on RELAX NG parse via query_document.
            loc = rgd["extension"]["issues"][0]["location"]
            found = await _ok(
                client,
                "pyxsd_query_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "rng-doc.xml"},
                    "schema_ref": {"source": {"path": "drawing.rng"}, "format": "relax-ng"},
                    "location": loc,
                },
            )
            assert len(found["data"]["results"]) == 1
            assert found["data"]["location_status"] in ("bound", "unbound")
            assert found["data"]["results"][0]["location"]["path"][-1]["name"] == "use"

            # Unsupported schema language target (Schematron record) is not XML/native extension target.
            unsupported = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": "catalog:demo/schema/unsupported@1",
                },
            )
            assert unsupported["code"] == "invalid_argument"

    anyio.run(scenario)


def test_batch_extended_counts_statuses_detail_refs_and_faults(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {
                    "cycle.svg": CYCLE_XML,
                    "ok.svg": ACYCLE_XML,
                    "data.json": '{"items": [1]}',
                    "other.xsd": "<xs:schema xmlns:xs='http://www.w3.org/2001/XMLSchema'/>",
                    "doc-other.xml": "<drawing/>",
                },
            )
            batch = await _ok(
                client,
                "pyxsd_validate_documents",
                {
                    "workspace_id": workspace,
                    "extension_validation": "report",
                    "documents": [
                        {"document": {"path": "cycle.svg"}, "target": XML_TARGET},
                        {"document": {"path": "ok.svg"}, "target": XML_TARGET},
                        {"document": {"path": "data.json"}, "target": JSON_SCHEMA_TARGET},
                        {"document": {"path": "missing.svg"}, "target": XML_TARGET},
                        {
                            "document": {"path": "doc-other.xml"},
                            "schema_ref": {"source": {"path": "other.xsd"}},
                        },
                    ],
                },
            )
            results = batch["data"]["results"]
            assert len(results) == 5
            assert batch["data"]["summary"]["total"] == 5
            m0, m1, m2, m3, m4 = results
            assert m0["valid"] is True and m0["base_valid"] is True and m0["rules_valid"] is False
            assert m0["effective_valid"] is True and m0["report"] is None and m0["fault"] is None
            assert m0["counts"] == {"error": 0, "warning": 0}
            assert m0["extension"]["status"] == "complete"
            assert m0["detail_ref"] == m0["extension"]["report"]
            assert m0["detail_ref"]["kind"] == "report"
            assert m0["extension"]["counts"] == {"error": 2, "warning": 0}

            assert m1["rules_valid"] is True and m1["detail_ref"] is None
            assert m1["extension"]["outcome"] == "no-violations"

            assert m2["base_valid"] is True and m2["rules_valid"] is False
            assert m2["detail_ref"] is not None

            assert m3["fault"] is not None and m3["valid"] is None and m3["detail_ref"] is None
            assert m4["fault"] is not None and m4["fault"]["code"] == "invalid_argument"
            assert m4["valid"] is None

            await client.call_tool(
                "pyxsd_manage_workspace", {"action": "release", "workspace_id": workspace}
            )
            explained = await _ok(
                client,
                "pyxsd_explain_issue",
                {
                    "code": m0["extension"]["issues"][0]["code"],
                    "report": m0["detail_ref"],
                    "issue_index": 0,
                },
            )
            assert explained["data"]["guidance"] == GUIDANCE

            # Batch target shared across items; item without matching target policy gets own fault.
            shared = await _ok(
                client,
                "pyxsd_validate_documents",
                {
                    "workspace_id": await create_workspace(client),
                    "target": XML_TARGET,
                    "documents": [{"document": {"path": "nope.svg"}}],
                },
            )
            assert shared["data"]["results"][0]["fault"] is not None
            assert shared["data"]["results"][0]["fault"]["code"] == "not_found"

            # Validate item target mutual exclusion model check.
            with pytest.raises(ValidationError):
                from pyxsd.mcp.contracts import BatchValidationItem

                BatchValidationItem(
                    document={"path": "a"},
                    target=XML_TARGET,
                    schema_ref={"source": {"path": "s.xsd"}},
                )

    anyio.run(scenario)


def test_provenance_and_protocol_integrity_on_join(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            inner = _install_validation(services)

            async def validate_once():
                workspace = await create_workspace(client)
                await _put(
                    client,
                    workspace,
                    {"drawing.svg": CYCLE_XML, "shapes.xsd": XSD.decode("ascii")},
                )
                return await client.call_tool(
                    "pyxsd_validate_document",
                    {
                        "workspace_id": workspace,
                        "document": {"path": "drawing.svg"},
                        "schema_ref": {"source": {"path": "shapes.xsd"}},
                        "extension_validation": "report",
                    },
                )

            class Mutated:
                def __init__(self, mode):
                    self.mode = mode

                async def run_validation(self, request, *, deadline):
                    raw = await inner.run_validation(request, deadline=deadline)
                    if self.mode == "malformed":
                        return {"items": "bad"}
                    if self.mode == "count":
                        return {"items": []}
                    import copy

                    clone = copy.deepcopy(raw)
                    first = clone["items"][0]
                    if self.mode == "generation":
                        first["provenance"]["generation"] = -99
                    elif self.mode == "doc-digest":
                        first["provenance"]["document"]["digest"] = "0" * 64
                    elif self.mode == "schema-sha":
                        first["provenance"]["schema_sha256"] = "0" * 64
                    elif self.mode == "fingerprint":
                        first["provenance"]["schema_fingerprint"] = "0" * 64
                    elif self.mode == "workspace":
                        first["provenance"]["workspace_id"] = "other-workspace"
                    elif self.mode == "base_valid":
                        first["base_valid"] = False
                    return clone

            for mode in ("malformed", "count"):
                services.exploration.trusted_execution = Mutated(mode)
                result = await validate_once()
                assert result.is_error is True
                assert structured(result)["data"]["fault"]["code"] == "ipc_protocol"

            for mode in (
                "generation",
                "doc-digest",
                "schema-sha",
                "fingerprint",
                "workspace",
                "base_valid",
            ):
                services.exploration.trusted_execution = Mutated(mode)
                result = await validate_once()
                assert result.is_error is True
                assert structured(result)["data"]["fault"]["code"] == "stale_evidence"

    anyio.run(scenario)


def test_pipeline_results_retain_rule_diagnostics_and_stage_summary(tmp_path, installed_catalog):
    from tests.mcp.test_pipeline_execution import _InProcessCleanPool, _InProcessTrusted

    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants={SHAPES_KEY: GRANTS[SHAPES_KEY]},
        ) as (client, services):
            from pyxsd.mcp.pipeline_worker import execute_pipeline

            class BothPool(_InProcessCleanPool):
                async def run(self, operation, *, deadline):
                    if operation.action == "routes":
                        execute_pipeline(operation, self.limits, trusted=True)
                    return await super().run(operation, deadline=deadline)

            clean = BothPool(services.pipeline.limits)
            services.pipeline.pool = clean
            services.pipeline.trusted_execution = _InProcessTrusted(services.pipeline.limits)
            workspace = await create_workspace(client)
            await _put(client, workspace, {"drawing.xml": CYCLE_XML})

            common = {
                "workspace_id": workspace,
                "document": {"path": "drawing.xml"},
                "source_format": "catalog:demo/format/drawing@1",
                "target_format": "catalog:demo/format/xhtml@1",
                "profile": "catalog:demo/profile/check@1",
            }
            listed = await _ok(client, "pyxsd_pipeline_routes", common)
            routes = listed["data"]["routes"]
            blocked = routes["blocked"][0]
            ran = await _ok(
                client,
                "pyxsd_pipeline_run",
                {**common, "route_id": blocked["id"], "outputs": ["out.xhtml"]},
            )
            result = ran["data"]["result"]
            rule_issues = []
            stages = []
            for action in result["actions"]:
                for issue in action["report"]["issues"]:
                    if issue["code"] == "circular-use":
                        rule_issues.append(issue)
                for stage in action.get("validations", ()):
                    if stage is not None:
                        stages.append(stage)
            assert rule_issues, json.dumps(result, default=str)[:2000]
            assert stages
            sample = rule_issues[0]
            assert sample["details"]["guidance"] == GUIDANCE
            assert sample["details"]["link"] == SPEC_LINK
            assert sample["location_precision"] == "exact"
            assert sample["related_locations"]
            assert any(
                stage["base_valid"] is True
                and stage["rules_valid"] is False
                and stage["effective_valid"] is True
                and stage["status"] == "complete"
                for stage in stages
            )
            assert result["report"]["issues"] is not None

    anyio.run(scenario)


# ---------------------------------------------------------------------------
# Focused unit checks for frame models, runtime, store helpers and DTO coverage.
# ---------------------------------------------------------------------------


def test_validation_frame_models_runtime_and_main(tmp_path, monkeypatch):
    from pyxsd.mcp import execution_main as main_module
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import ExtensionGrantSpec, ExtensionPolicyConfig
    from pyxsd.mcp.execution import (
        ExtensionValidationItem,
        ExtensionValidationItemResult,
        ExtensionValidationRequest,
        ExtensionValidationResult,
        TrustedLocalExecution,
    )
    from pyxsd.mcp.worker_protocol import CaptureMessage, WorkerReply, encode_frame

    limits = Limits()
    capture = CaptureMessage(root=str(tmp_path), files=())
    policy = ExtensionPolicyConfig()
    item = ExtensionValidationItem(
        document={"path": "a.xml"}, target=XML_TARGET, extension_policy=policy
    )
    request = ExtensionValidationRequest(
        request_id="execution",
        capture=capture,
        limits=limits,
        workspace_id="ws",
        generation=0,
        items=(item,),
    )

    with pytest.raises(ValidationError):
        ExtensionValidationRequest(
            request_id="execution",
            capture=capture,
            limits=limits,
            workspace_id="ws",
            generation=0,
            items=(),
        )
    with pytest.raises(ValidationError):
        ExtensionValidationItem(
            document={"path": "../escape.xml"},
            target=XML_TARGET,
            extension_policy=policy,
        )
    with pytest.raises(ValidationError):
        ExtensionValidationItem(
            document={"path": "ok.xml"},
            schema_ref={"source": {"path": "../escape.xsd"}},
            target=XML_TARGET,
            extension_policy=policy,
        )
    with pytest.raises(ValidationError):
        ExtensionValidationRequest(
            request_id="execution",
            capture=capture,
            limits=limits,
            workspace_id="ws",
            generation=0,
            items=(item,),
            catalog_manifests=({"path": "../bad.toml"},),
            extension_grants=(
                ExtensionGrantSpec(collection=SHAPES_KEY, entry_point=f"{PACKAGE}.bindings:shapes"),
                ExtensionGrantSpec(collection=SHAPES_KEY, entry_point=f"{PACKAGE}.bindings:shapes"),
            ),
        )

    ok_item_result = ExtensionValidationItemResult(
        target=XML_TARGET,
        document={"path": "a.xml"},
        base_valid=True,
        rules_valid=True,
        effective_valid=True,
        status="complete",
        report={"issues": [], "counts": {"error": 0, "warning": 0}},
    )
    ExtensionValidationResult(items=(ok_item_result,))
    fault_item = ExtensionValidationItemResult(
        target=XML_TARGET,
        document={"path": "a.xml"},
        fault={"code": "not_found", "message": "missing"},
    )
    ExtensionValidationResult(items=(fault_item,))
    with pytest.raises(ValidationError):
        ExtensionValidationItemResult(
            target=XML_TARGET,
            document={"path": "a.xml"},
            status="complete",
            report={"issues": []},
            fault={"code": "not_found", "message": "both"},
        )
    with pytest.raises(ValidationError):
        ExtensionValidationItemResult(
            target=XML_TARGET,
            document={"path": "a.xml"},
            status="complete",
            report=None,
        )
    with pytest.raises(ValidationError):
        ExtensionValidationItemResult(
            target=XML_TARGET,
            document={"path": "a.xml"},
            fault={"code": "x", "message": "m"},
            base_valid=True,
        )

    runtime = TrustedLocalExecution(tmp_path / "trusted", Limits())

    async def scenario():
        valid_payload = ExtensionValidationResult(items=(ok_item_result,)).model_dump(mode="json")

        async def good_spawn(frame, *, deadline, cwd):
            decoded = main_module.decode_execution_request(frame, max_bytes=None)
            assert isinstance(decoded, ExtensionValidationRequest)
            reply = WorkerReply(
                request_id="execution", role="execution", status="ok", result=valid_payload
            )
            return encode_frame(reply, max_bytes=None), 0

        monkeypatch.setattr(runtime, "_spawn", good_spawn)
        result = await runtime.run_validation(request, deadline=None)
        assert result["items"][0]["target"] == XML_TARGET

        bad_id = request.model_copy(update={"request_id": "caller-chosen"})
        with pytest.raises(ToolError) as bad_exc:
            frame = encode_frame(bad_id, max_bytes=None)
            main_module.decode_execution_request(frame, max_bytes=None)
        assert bad_exc.value.fault.code == "ipc_protocol"

        for payload, code in ((None, 1), ({"items": "nope"}, 0), ("scalar", 0)):

            async def bad_spawn(frame, *, deadline, cwd, _p=payload, _c=code):
                if _p is None:
                    return b"", _c
                reply = WorkerReply(
                    request_id="execution", role="execution", status="ok", result=_p
                )
                return encode_frame(reply, max_bytes=None), _c

            monkeypatch.setattr(runtime, "_spawn", bad_spawn)
            with pytest.raises(ToolError) as raised:
                await runtime.run_validation(request, deadline=None)
            assert raised.value.fault.code == "ipc_protocol"

        async def error_spawn(frame, *, deadline, cwd):
            reply = WorkerReply(
                request_id="execution",
                role="execution",
                status="error",
                fault={"code": "invalid_argument", "message": "rejected"},
            )
            return encode_frame(reply, max_bytes=None), 1

        monkeypatch.setattr(runtime, "_spawn", error_spawn)
        with pytest.raises(ToolError) as raised:
            await runtime.run_validation(request, deadline=None)
        assert raised.value.fault.code == "invalid_argument"

        # execution_main.main dispatches the extension-validation kind.
        calls = []
        monkeypatch.setattr(
            main_module,
            "execute_validation_request",
            lambda req: calls.append(req) or valid_payload,
        )
        frame = encode_frame(request, max_bytes=None)
        stdout_buffer = BytesIO()
        monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(frame)))
        monkeypatch.setattr("sys.stdout", SimpleNamespace(buffer=stdout_buffer))
        assert main_module.main([]) == 0
        reply = json.loads(stdout_buffer.getvalue())
        assert reply["result"] == valid_payload and calls

    anyio.run(scenario)

    # Real disposable subprocess: frame round-trips and fails closed on unknown catalog target.
    real = TrustedLocalExecution(tmp_path / "real-trusted", Limits())

    async def real_subprocess():
        result = await real.run_validation(request, deadline=None)
        assert len(result["items"]) == 1
        assert result["items"][0]["fault"] is not None

    anyio.run(real_subprocess)


def test_output_store_json_and_read_ref_and_explain_unit_edges(tmp_path):
    from pyxsd.mcp.config import Limits, Settings
    from pyxsd.mcp.contracts import ArtifactRef
    from pyxsd.mcp.output_store import OutputStore
    from pyxsd.mcp.services.exploration import ExplorationService
    from pyxsd.mcp.storage import Storage

    async def scenario():
        storage = Storage(tmp_path / "state", persist=False)
        limits = Limits()
        outputs = OutputStore(storage, limits)
        try:
            ref = await outputs.put_json(
                {"issues": [{"code": "a"}, {"code": "b"}]},
                name="report.json",
                kind="report",
            )
            aref = ArtifactRef(
                id=ref.id,
                path=str(ref.path),
                media_type=ref.media_type,
                size=ref.size,
                digest=ref.digest,
                created_at=ref.created_at,
                kind=ref.kind,
            )
            data = await outputs.read_ref(aref, chunk_bytes=7)
            assert json.loads(data)["issues"][1]["code"] == "b"
            data_full = await outputs.read_ref(aref)
            assert data_full == data
            empty = await outputs.put_bytes(
                b"", name="empty.json", media_type="application/json", kind="report"
            )
            earef = ArtifactRef(
                id=empty.id,
                path=str(empty.path),
                media_type=empty.media_type,
                size=empty.size,
                digest=empty.digest,
                created_at=empty.created_at,
                kind=empty.kind,
            )
            assert await outputs.read_ref(earef) == b""
            bad_digest = aref.model_copy(update={"digest": "0" * 64})
            with pytest.raises(ToolError) as mismatch:
                await outputs.read_ref(bad_digest)
            assert mismatch.value.fault.code == "not_found"
            with pytest.raises(ToolError) as bad_json:
                await outputs.put_json({"bad": float("nan")}, name="bad.json", kind="report")
            assert bad_json.value.fault.code == "invalid_argument"

            service = ExplorationService(None, None, outputs=None)  # type: ignore[arg-type]
            with pytest.raises(ToolError):
                await service.explain_issue(
                    ExplainIssueRequest(code="a", report=aref, issue_index=0)
                )
            service.outputs = outputs
            with pytest.raises(ToolError) as missing_issue:
                await service.explain_issue(
                    ExplainIssueRequest(code="a", report=aref, issue_index=99)
                )
            assert missing_issue.value.fault.code == "not_found"
        finally:
            outputs.close()
            storage.close()

    anyio.run(scenario)
    assert Settings


def test_rule_stage_summaries_slots():
    from pyxsd.extension_policy import ExtensionPolicy
    from pyxsd.extension_validation import ExtensionValidation
    from pyxsd.mcp.pipeline_worker import _rule_stage_summary, stage_slot_summaries
    from pyxsd.validation import ValidationReport

    policy = ExtensionPolicy(extension_validation="enforce")
    validation = ExtensionValidation(
        base_valid=True,
        base_report=None,
        report=ValidationReport(),
        policy=policy,
        _status="complete",
    )
    summary = _rule_stage_summary(validation)
    assert summary["status"] == "complete" and summary["policy_mode"] == "enforce"
    assert summary["diagnostics_complete"] is None
    assert stage_slot_summaries((None, validation)) == [None, summary]
    assert stage_slot_summaries(()) == []


def test_extension_evidence_pure_mapping_arms():
    from pyxsd.mcp.services.exploration import _stage_explanation

    # stale / non-complete status with no unavailable codes.
    outcome, reason, remediation = _stage_explanation(
        status="stale",
        required_incomplete=True,
        has_unavailable=False,
        violation_count=0,
        finding_count=0,
        matched_count=0,
        policy_mode="enforce",
    )
    assert outcome == "incomplete" and reason and remediation
    # mandatory incomplete without unavailable code also maps to incomplete.
    outcome2, _r2, _m2 = _stage_explanation(
        status="incomplete",
        required_incomplete=True,
        has_unavailable=False,
        violation_count=0,
        finding_count=1,
        matched_count=1,
        policy_mode="report",
    )
    assert outcome2 == "incomplete"
    # enforce violations remediation vs report violations remediation.
    for mode in ("enforce", "report"):
        outcome3, _r3, m3 = _stage_explanation(
            status="complete",
            required_incomplete=False,
            has_unavailable=False,
            violation_count=1,
            finding_count=1,
            matched_count=1,
            policy_mode=mode,
        )
        assert outcome3 == "violations" and m3


# ---------------------------------------------------------------------------
# Patch branch coverage and direct worker/coordinator contract tests.
# ---------------------------------------------------------------------------


BAD_XSD = (
    b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
    b'<xs:element name="r"/><xs:element name="r"/></xs:schema>'
)


def _capture_for(tmp_path, files: dict[str, bytes]):
    from pyxsd.mcp.captures import CaptureFile, InputCapture

    for rel, content in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    entries = tuple(
        CaptureFile(rel, sha256(content).hexdigest(), len(content))
        for rel, content in sorted(files.items())
    )
    return InputCapture("source", 7, tmp_path, entries)


def _capture_wire(capture):
    from pyxsd.mcp.worker_protocol import CaptureFileMessage, CaptureMessage

    return CaptureMessage(
        root=str(capture.root),
        files=tuple(
            CaptureFileMessage(path=item.path, digest=item.digest, size=item.size)
            for item in capture.files
        ),
    )


def _validation_frame(capture, items, *, host=None, grants=None, manifests=(), grant=None):
    from pyxsd.mcp.config import Limits

    if grants is None:
        from pyxsd.mcp.contracts import ExtensionGrantSpec

        grants = (
            ExtensionGrantSpec(collection=SHAPES_KEY, entry_point=f"{PACKAGE}.bindings:shapes"),
        )
    from pyxsd.mcp.execution import ExtensionValidationRequest

    return ExtensionValidationRequest(
        request_id="execution",
        capture=_capture_wire(capture),
        limits=Limits(),
        workspace_id="unit-ws",
        generation=capture.generation,
        items=tuple(items),
        host_extension_policy=host,
        extension_grants=tuple(grants),
        catalog_manifests=tuple(manifests),
        catalog_grant=grant,
    )


def test_direct_worker_fault_arms_and_off_and_catalog_policies(tmp_path, installed_catalog):
    from pyxsd.catalog.errors import CatalogDefinitionError, CatalogError
    from pyxsd.exceptions import PyXSDError
    from pyxsd.mcp.captures import InputPolicyError
    from pyxsd.mcp.contracts import ExtensionPolicyConfig
    from pyxsd.mcp.execution import ExtensionValidationItem
    from pyxsd.mcp.services.operations import (
        _validation_fault,
        _WorkspaceCatalogPolicy,
        execute_validation_request,
    )

    # Pure fault mapper behavior per exception category.
    cases = [
        (ToolError("not_found", "gone"), "not_found"),
        (CatalogError("catalog broken"), "invalid_argument"),
        (CatalogDefinitionError("cannot activate extension x"), "extension_blocked"),
        (InputPolicyError("source_changed", "changed"), "source_changed"),
        (FileNotFoundError("missing"), "not_found"),
        (PyXSDError("native parse"), "invalid_argument"),
        (ValueError("bad val"), "invalid_argument"),
        (RuntimeError("surprise"), "operational-error"),
    ]
    for exc, expected_code in cases:
        fault = _validation_fault(exc, 4096)
        assert fault["code"] == expected_code and fault["message"]

    # _WorkspaceCatalogPolicy routes by /workspace/ prefix and data source_id.
    capture = _capture_for(tmp_path / "cap", {"drawing.xml": CYCLE_XML.encode("utf-8")})
    from pyxsd.mcp.captures import InputResourcePolicy
    from pyxsd.mcp.config import Limits

    input_policy = InputResourcePolicy(capture, Limits())
    seen_calls = []

    class FakeCatalogPolicy:
        def read(self, source, *, base, purpose):
            seen_calls.append(("read-cat", source))
            return SimpleNamespace(source_id="catalog-source", content=b"<r/>")

        def parse(self, data, context):
            seen_calls.append(("parse-cat", data.source_id))
            return "parsed-cat"

    composite = _WorkspaceCatalogPolicy(input_policy, FakeCatalogPolicy())
    captured_data = composite.read("/workspace/drawing.xml", base=None, purpose="instance")
    assert captured_data.source_id == "/workspace/drawing.xml"
    from pyxsd.namespaces import NamespaceContext

    ctx = NamespaceContext()
    composite.parse(captured_data, ctx)
    cat_data = composite.read("defs.xsd", base="catalog-source", purpose="schema")
    assert cat_data.source_id == "catalog-source"
    assert composite.parse(cat_data, ctx) == "parsed-cat"
    assert seen_calls == [
        ("read-cat", "defs.xsd"),
        ("parse-cat", "catalog-source"),
    ]

    # Worker off-policy branch without schema_ref uses catalog stream and no builder.
    item_off = ExtensionValidationItem(
        document={"path": "drawing.xml"},
        target=XML_TARGET,
        extension_policy=ExtensionPolicyConfig(extension_validation="off"),
    )
    raw_off = execute_validation_request(_validation_frame(capture, [item_off]))
    r_off = raw_off["items"][0]
    assert r_off["fault"] is None
    assert r_off["status"] == "disabled" and r_off["rules_valid"] is None
    assert r_off["base_valid"] is True and r_off["effective_valid"] is True

    # Worker schema_ref off branch (builder None with explicit schema_ref).
    capture2 = _capture_for(
        tmp_path / "cap2",
        {"drawing.xml": CYCLE_XML.encode("utf-8"), "shapes.xsd": XSD},
    )
    item_off_ref = ExtensionValidationItem(
        document={"path": "drawing.xml"},
        target=XML_TARGET,
        schema_ref={"source": {"path": "shapes.xsd"}},
        extension_policy=ExtensionPolicyConfig(extension_validation="off"),
    )
    raw_off_ref = execute_validation_request(_validation_frame(capture2, [item_off_ref]))
    assert raw_off_ref["items"][0]["status"] == "disabled"
    assert raw_off_ref["items"][0]["report"]["counts"] == {"error": 0, "warning": 0}

    # Worker policy narrowing against host floor raises per-item invalid_argument on widening.
    item_enforce = ExtensionValidationItem(
        document={"path": "drawing.xml"},
        target=XML_TARGET,
        extension_policy=ExtensionPolicyConfig(extension_validation="report"),
    )
    host_off = ExtensionPolicyConfig(extension_validation="off")
    raw_blocked = execute_validation_request(
        _validation_frame(capture, [item_enforce], host=host_off)
    )
    assert raw_blocked["items"][0]["fault"]["code"] == "invalid_argument"

    # Worker rejects non-schema/format record and missing document entry directly.
    item_res = ExtensionValidationItem(
        document={"path": "drawing.xml"},
        target="catalog:demo/resource/shapes@1",
        extension_policy=ExtensionPolicyConfig(),
    )
    raw_res = execute_validation_request(_validation_frame(capture, [item_res]))
    assert raw_res["items"][0]["fault"]["code"] == "invalid_argument"
    item_missing = ExtensionValidationItem(
        document={"path": "not-in-manifest.xml"},
        target=XML_TARGET,
        extension_policy=ExtensionPolicyConfig(),
    )
    raw_missing = execute_validation_request(_validation_frame(capture, [item_missing]))
    assert raw_missing["items"][0]["fault"]["code"] == "not_found"

    # Trusted parse malformed XML with verified manifest digest produces invalid_xml item fault.
    bad_xml = b"<drawing>"
    capture3 = _capture_for(tmp_path / "cap3", {"bad.xml": bad_xml, "shapes.xsd": XSD})
    item_bad_xml = ExtensionValidationItem(
        document={"path": "bad.xml"},
        target=XML_TARGET,
        schema_ref={"source": {"path": "shapes.xsd"}},
        extension_policy=ExtensionPolicyConfig(extension_validation="report"),
    )
    raw_bad = execute_validation_request(_validation_frame(capture3, [item_bad_xml]))
    assert raw_bad["items"][0]["fault"]["code"] == "invalid_xml"

    # Worker catalog_manifests loop with captured workspace manifest bytes.
    manifest_text = envelope_toml(namespace="wsdemo", payload={"collections": []}).encode("utf-8")
    capture4 = _capture_for(
        tmp_path / "cap4",
        {
            "drawing.xml": CYCLE_XML.encode("utf-8"),
            "shapes.xsd": XSD,
            "workspace.toml": manifest_text,
        },
    )
    item_manifest = ExtensionValidationItem(
        document={"path": "drawing.xml"},
        target=XML_TARGET,
        schema_ref={"source": {"path": "shapes.xsd"}},
        extension_policy=ExtensionPolicyConfig(
            collections=(SHAPES_KEY,), extension_validation="report"
        ),
    )
    raw_manifest = execute_validation_request(
        _validation_frame(
            capture4,
            [item_manifest],
            manifests=({"path": "workspace.toml"},),
        )
    )
    assert raw_manifest["items"][0]["fault"] is None, raw_manifest["items"][0]
    assert raw_manifest["items"][0]["rules_valid"] is False, raw_manifest["items"][0]


def test_direct_worker_invalid_catalog_schema_and_supplier_faults(
    tmp_path, installed_catalog, monkeypatch
):
    from pyxsd.mcp.contracts import ExtensionPolicyConfig
    from pyxsd.mcp.execution import ExtensionValidationItem

    # Install an additional broken catalog schema record in a workspace manifest.
    # Use direct monkeypatch of build_catalog_with_grants for isolated worker checks.
    from pyxsd.mcp.services.operations import execute_validation_request

    capture = _capture_for(tmp_path / "wcap", {"drawing.xml": CYCLE_XML.encode("utf-8")})
    item = ExtensionValidationItem(
        document={"path": "drawing.xml"},
        target=XML_TARGET,
        extension_policy=ExtensionPolicyConfig(extension_validation="report"),
    )
    from pyxsd.catalog.registry import Catalog

    orig_ext_for = Catalog.extensions_for

    def raising_extensions(self, *args, **kwargs):
        raise RuntimeError("supplier factory exploded")

    monkeypatch.setattr(Catalog, "extensions_for", raising_extensions)
    raw_err = execute_validation_request(_validation_frame(capture, [item]))
    assert raw_err["items"][0]["fault"]["code"] == "operational-error"

    from pyxsd.catalog.errors import CatalogDefinitionError

    def blocked_extensions(self, *args, **kwargs):
        raise CatalogDefinitionError("collection is blocked by host policy")

    monkeypatch.setattr(Catalog, "extensions_for", blocked_extensions)
    raw_block = execute_validation_request(_validation_frame(capture, [item]))
    assert raw_block["items"][0]["fault"]["code"] == "extension_blocked"

    monkeypatch.setattr(Catalog, "extensions_for", orig_ext_for)
    from pyxsd.schema import Schema

    class FakeReportSchema:
        report = SimpleNamespace(has_errors=True)

    monkeypatch.setattr(Schema, "compile", classmethod(lambda cls, *a, **k: FakeReportSchema()))
    raw_schema_err = execute_validation_request(_validation_frame(capture, [item]))
    assert raw_schema_err["items"][0]["fault"]["code"] == "invalid_schema"


def test_invalid_catalog_target_xml_record_end_to_end(tmp_path, installed_catalog):
    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            # Nonexistent target and non-schema record cover resolve branches.
            workspace = await create_workspace(client)
            await _put(client, workspace, {"drawing.svg": CYCLE_XML})
            absent = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": "catalog:demo/schema/absent@1",
                },
            )
            assert absent["code"] == "invalid_argument"

            # Off policy on XML target without workspace grammar goes to trusted worker off.
            off_target = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "off",
                },
            )
            assert off_target["data"]["extension"]["status"] == "disabled"
            assert off_target["data"]["extension"]["outcome"] == "disabled"
            assert off_target["data"]["rules_valid"] is None
            assert off_target["data"]["report"] is None

            # RNG target with grammar NOT in workspace exercises catalog RNG stream compile.
            rng_only = await _put(
                client, workspace, {"only-rng.xml": '<drawing><g><use href="#z"/></g></drawing>'}
            )
            assert rng_only
            rng_stream = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "only-rng.xml"},
                    "target": RNG_TARGET,
                    "extension_validation": "report",
                },
            )
            assert rng_stream["data"]["rules_valid"] is False
            assert rng_stream["data"]["extension"]["issues"][0]["code"] == "rng-use-check"

    anyio.run(scenario)


def test_batch_clean_base_off_and_mixed_members_and_errors(tmp_path, installed_catalog):
    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            runtime = _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {
                    "cycle.svg": CYCLE_XML,
                    "ok.svg": ACYCLE_XML,
                    "shapes.xsd": XSD.decode("ascii"),
                    "bad.json": '{"other": 1}',
                    "broken-native.json": "{bad",
                    "format-only.json": '{"items": []}',
                },
            )
            # Batch with workspace grammar: clean batch base combines with trusted rules.
            batch = await _ok(
                client,
                "pyxsd_validate_documents",
                {
                    "workspace_id": workspace,
                    "extension_validation": "report",
                    "documents": [
                        {"document": {"path": "cycle.svg"}, "target": XML_TARGET},
                        {"document": {"path": "bad.json"}, "target": JSON_SCHEMA_TARGET},
                        {"document": {"path": "missing-with-schema.svg"}, "target": XML_TARGET},
                        {"document": {"path": "broken-native.json"}, "target": JSON_SCHEMA_TARGET},
                        {"document": {"path": "format-only.json"}, "target": JSON_FORMAT_TARGET},
                        {"document": {"path": "ok.svg"}},
                    ],
                },
            )
            rows = batch["data"]["results"]
            r_cycle, r_bad_native, r_missing, r_broken_native, r_fmt, r_no_target = rows
            assert r_cycle["rules_valid"] is False and r_cycle["counts"]["error"] == 0
            assert r_cycle["provenance"]["schema_fingerprint"]
            assert (
                r_bad_native["base_valid"] is False and r_bad_native["report"]["kind"] == "report"
            )
            assert r_missing["fault"]["code"] == "not_found"
            assert r_broken_native["fault"] is not None
            assert r_fmt["extension"]["outcome"] == "no-matches" and r_fmt["counts"] is None
            assert r_no_target["fault"]["code"] == "invalid_argument"
            assert batch["data"]["summary"]["invalid"] == 1
            assert batch["data"]["summary"]["failed"] == 3

            # Extended batch with extension_validation='off' runs local disabled per member.
            off_batch = await _ok(
                client,
                "pyxsd_validate_documents",
                {
                    "workspace_id": workspace,
                    "extension_validation": "off",
                    "documents": [
                        {"document": {"path": "cycle.svg"}, "target": XML_TARGET},
                        {"document": {"path": "format-only.json"}, "target": JSON_FORMAT_TARGET},
                    ],
                },
            )
            off_rows = off_batch["data"]["results"]
            assert off_rows[0]["extension"]["status"] == "disabled"
            assert off_rows[0]["extension"]["report"] is None
            assert off_rows[1]["extension"]["status"] == "disabled"
            before_only_off_calls = len(runtime.calls)
            only_off = await _ok(
                client,
                "pyxsd_validate_documents",
                {
                    "workspace_id": workspace,
                    "extension_validation": "off",
                    "documents": [{"document": {"path": "cycle.svg"}, "target": XML_TARGET}],
                },
            )
            assert only_off["data"]["results"][0]["extension"]["status"] == "disabled"
            assert len(runtime.calls) == before_only_off_calls
            assert FACTORY_CALLS.count("shapes") >= 1

            # Clean batch wrong item count is rejected as ipc_protocol.
            orig_run = services.exploration.pool.run

            async def wrong_count_pool(op, *, deadline):
                reply = await orig_run(op, deadline=deadline)
                if getattr(op, "kind", None) == "parse-batch":
                    return reply.model_copy(update={"result": {"items": []}})
                return reply

            services.exploration.pool.run = wrong_count_pool
            bad_count = await _fault(
                client,
                "pyxsd_validate_documents",
                {
                    "workspace_id": workspace,
                    "extension_validation": "report",
                    "documents": [{"document": {"path": "cycle.svg"}, "target": XML_TARGET}],
                },
            )
            assert bad_count["code"] == "ipc_protocol"

            # Batch with missing workspace catalog manifest faults before execution.
            missing_manifest = await _fault(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "cycle.svg"},
                    "target": XML_TARGET,
                    "catalog_manifests": [{"path": "absent-manifest.toml"}],
                },
            )
            assert missing_manifest["code"] == "not_found"

            # Batch target + item schema_ref model validator.
            with pytest.raises(ValidationError):
                from pyxsd.mcp.contracts import ValidateDocumentsRequest

                ValidateDocumentsRequest(
                    workspace_id=workspace,
                    target=XML_TARGET,
                    documents=(
                        {
                            "document": {"path": "a.svg"},
                            "schema_ref": {"source": {"path": "shapes.xsd"}},
                        },
                    ),
                )

    anyio.run(scenario)


def test_workspace_manifest_capture_and_output_store_none(tmp_path, installed_catalog):
    from pyxsd.mcp.contracts import FileRef

    manifest_toml = envelope_toml(payload={"collections": []})

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {
                    "drawing.svg": CYCLE_XML,
                    "workspace-catalog.toml": manifest_toml,
                },
            )
            # catalog_manifests included in single refs and captured manifest path.
            with_manifest = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                    "catalog_manifests": [{"path": "workspace-catalog.toml"}],
                },
            )
            assert with_manifest["data"]["extension"]["finding_count"] == 2

            # outputs=None keeps findings inline with no stored rule artifact.
            services.exploration.outputs = None
            no_store = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "drawing.svg"},
                    "target": XML_TARGET,
                    "extension_validation": "report",
                },
            )
            assert no_store["data"]["extension"]["report"] is None
            assert len(no_store["data"]["extension"]["issues"]) == 2
            assert no_store["artifacts"] == []

            # Base-invalid with outputs=None writes no base artifact.
            await _put(
                client, workspace, {"unknown.xml": "<unknown/>", "shapes.xsd": XSD.decode("ascii")}
            )
            no_store_invalid = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "unknown.xml"},
                    "schema_ref": {"source": {"path": "shapes.xsd"}},
                    "extension_validation": "report",
                },
            )
            assert no_store_invalid["artifacts"] == []
            assert no_store_invalid["data"]["report"] is not None

            # Bare _validation_catalog error branches (need real pool limits).
            from pyxsd.mcp.services.exploration import ExplorationService

            bare = ExplorationService(services.inputs, services.pool, outputs=services.outputs)
            capture = _capture_for(
                tmp_path / "bare-cap",
                {"m.toml": manifest_toml.encode("utf-8")},
            )
            ok_catalog = bare._validation_catalog(capture, (FileRef(path="m.toml"),))
            assert ok_catalog is not None
            with pytest.raises(ToolError) as miss_exc:
                bare._validation_catalog(capture, (FileRef(path="absent.toml"),))
            assert miss_exc.value.fault.code == "not_found"
            with pytest.raises(ToolError) as esc_exc:
                bare._validation_catalog(capture, (FileRef(path="../escape.toml"),))
            assert esc_exc.value.fault.code == "invalid_path"

            import pyxsd.mcp.services.exploration as exp_module

            orig_builder = exp_module.build_catalog_with_grants

            def boom(*args, **kwargs):
                raise RuntimeError("catalog exploded")

            exp_module.build_catalog_with_grants = boom
            try:
                with pytest.raises(ToolError) as cat_exc:
                    bare._validation_catalog(capture, ())
                assert cat_exc.value.fault.code == "operational-error"
            finally:
                exp_module.build_catalog_with_grants = orig_builder

            # Bare service helpers without settings/pipeline.
            assert bare._host_policy() is not None
            assert bare._grant_specs() == ()
            assert bare._backend() == "disabled"
            bare.trusted_execution = object()
            assert bare._backend() == "trusted-local"
            bare.trusted_execution = None
            async with bare._validation_grant(None) as grant:
                assert grant is None
            # Runner None with trusted-local backend raises execution_unavailable.
            settings_obj = services.settings
            bare.settings = settings_obj
            bare.trusted_execution = None
            with pytest.raises(ToolError) as unavail_exc:
                await bare._run_trusted_items(
                    (), capture, settings_obj.extension_policy(), None, (), None
                )
            assert unavail_exc.value.fault.code == "execution_unavailable"

    anyio.run(scenario)


def test_misc_model_and_dto_branch_completions(tmp_path):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import (
        BatchValidationItem,
        ExtensionPolicyConfig,
        OccurrenceLocation,
        ValidateDocumentsRequest,
    )
    from pyxsd.mcp.execution import ExtensionValidationItem, ExtensionValidationRequest
    from pyxsd.mcp.worker_protocol import CaptureMessage, QueryOperation

    # namespace_schemas loop in ExtensionValidationItem validator.
    item_ns = ExtensionValidationItem(
        document={"path": "a.xml"},
        target=XML_TARGET,
        schema_ref={
            "source": {"path": "s.xsd"},
            "options": {"namespace_schemas": {"urn:x": {"path": "ns.xsd"}}},
        },
        extension_policy=ExtensionPolicyConfig(),
    )
    assert item_ns.schema_ref.options.namespace_schemas["urn:x"].path == "ns.xsd"
    with pytest.raises(ValidationError):
        ExtensionValidationItem(
            document={"path": "a.xml"},
            target=XML_TARGET,
            schema_ref={
                "source": {"path": "s.xsd"},
                "options": {"namespace_schemas": {"urn:x": {"path": "../ns.xsd"}}},
            },
            extension_policy=ExtensionPolicyConfig(),
        )

    # Duplicate grants only (no manifest path failure).
    grant = {"collection": SHAPES_KEY, "entry_point": f"{PACKAGE}.bindings:shapes"}
    with pytest.raises(ValidationError):
        ExtensionValidationRequest(
            request_id="execution",
            capture=CaptureMessage(root=str(tmp_path), files=()),
            limits=Limits(),
            workspace_id="ws",
            generation=0,
            items=(
                {
                    "document": {"path": "a.xml"},
                    "target": XML_TARGET,
                    "extension_policy": {},
                },
            ),
            extension_grants=(grant, grant),
        )

    with pytest.raises(ValidationError):
        ValidateDocumentsRequest(
            workspace_id="ws",
            target=XML_TARGET,
            documents=(
                BatchValidationItem(
                    document={"path": "a.xml"},
                    schema_ref={"source": {"path": "s.xsd"}},
                ),
            ),
        )
    assert BatchValidationItem(document={"path": "a.xml"}).target is None

    with pytest.raises(ValidationError):
        QueryOperation(
            request_id="q1",
            capture=CaptureMessage(root=str(tmp_path), files=()),
            schema_ref={"source": {"path": "s.xsd"}},
            document={"path": "d.xml"},
        )
    loc = OccurrenceLocation(path=({"name": "drawing", "index": 1},), source="/workspace/d.xml")
    QueryOperation(
        request_id="q2",
        capture=CaptureMessage(root=str(tmp_path), files=()),
        schema_ref={"source": {"path": "s.xsd"}},
        document={"path": "d.xml"},
        location=loc,
    )

    # OutputStore read_ref argument guards and _rule_explanation_fields synthetic arms.
    from pyxsd.mcp.output_store import OutputStore
    from pyxsd.mcp.services.exploration import _extension_view, _rule_explanation_fields
    from pyxsd.mcp.storage import Storage

    async def store_checks():
        storage = Storage(tmp_path / "st", persist=False)
        outputs = OutputStore(storage, Limits())
        try:
            with pytest.raises(ToolError):
                await outputs.read_ref("not-a-ref")  # type: ignore[arg-type]
            from pyxsd.mcp.contracts import ArtifactRef

            ref = ArtifactRef(
                id="0" * 32,
                path="x/y",
                media_type="application/json",
                size=1,
                digest="0" * 64,
                created_at=0.0,
                kind="report",
            )
            with pytest.raises(ToolError):
                await outputs.read_ref(ref, chunk_bytes=0)
            with pytest.raises(ToolError):
                await outputs.read_ref(ref, chunk_bytes=-2)
        finally:
            outputs.close()
            storage.close()

    anyio.run(store_checks)

    synthetic_issue = {
        "code": "x",
        "message": None,
        "location": {"pointer": "/a"},
        "details": {"guidance": 123, "link": 45},
    }
    fields = _rule_explanation_fields(synthetic_issue, 3, ["fallback action"])
    assert fields["guidance"] is None and fields["link"] is None
    assert fields["summary"] == "" and fields["actions"] == ["fallback action"]
    assert fields["query"] == {"pointer": "/a"} and fields["locations"] == [{"pointer": "/a"}]

    from pyxsd.mcp.execution import ExtensionValidationItemResult

    stale_item = ExtensionValidationItemResult(
        target=XML_TARGET,
        document={"path": "d"},
        status="stale",
        report={
            "issues": [],
            "counts": {"error": 0, "warning": 0},
            "suppressed_count": 0,
            "diagnostics_complete": False,
        },
        policy={"operations": "auto"},
    )
    view = _extension_view(stale_item, offset=0, issues=[], report_ref=None)
    assert view["operational_gate_failure"] is True and view["truncated"] is True
    assert view["policy"] == {"operations": "auto"}


def test_query_location_unbindable_and_non_dict_explanation(tmp_path):
    from pyxsd.mcp.services.exploration import _rule_explanation_fields

    fields = _rule_explanation_fields({"code": "x"}, 0, ["act"])
    assert fields["query"] == {"location": None} and fields["summary"] == ""

    async def scenario():
        async with connected(tmp_path) as (client, _services):
            workspace = await create_workspace(client)
            await _put(client, workspace, {"s.xsd": XSD.decode("ascii"), "u.xml": "<unknown/>"})
            fault = await _fault(
                client,
                "pyxsd_query_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "u.xml"},
                    "schema_ref": {"source": {"path": "s.xsd"}},
                    "location": {"path": [{"name": "unknown", "index": 1}]},
                },
            )
            assert fault["code"] == "unbindable"

    anyio.run(scenario)


def test_batch_off_faulted_clean_items_return_typed_faults(tmp_path, installed_catalog):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            runtime = _install_validation(services)
            workspace = await create_workspace(client)
            await _put(
                client,
                workspace,
                {
                    "ok.svg": ACYCLE_XML,
                    "bad.xml": "<drawing>",
                    "shapes.xsd": XSD.decode("ascii"),
                },
            )
            before_calls = len(runtime.calls)
            batch = await _ok(
                client,
                "pyxsd_validate_documents",
                {
                    "workspace_id": workspace,
                    "extension_validation": "off",
                    "documents": [
                        {"document": {"path": "missing.svg"}, "target": XML_TARGET},
                        {"document": {"path": "bad.xml"}, "target": XML_TARGET},
                        {"document": {"path": "ok.svg"}, "target": XML_TARGET},
                    ],
                },
            )
            rows = batch["data"]["results"]
            assert len(rows) == 3
            assert rows[0]["fault"]["code"] == "not_found"
            assert rows[0]["valid"] is None and rows[0]["extension"] is None
            assert rows[1]["fault"]["code"] == "invalid_xml"
            assert rows[1]["valid"] is None and rows[1]["extension"] is None
            assert rows[2]["extension"]["status"] == "disabled"
            assert rows[2]["valid"] is True and rows[2]["fault"] is None
            assert len(runtime.calls) == before_calls

    anyio.run(scenario)


def test_extended_base_invalid_retains_full_base_report_and_all_indexes(
    tmp_path, installed_catalog
):
    _package, _marker = installed_catalog

    async def scenario():
        async with connected(
            tmp_path,
            execution_backend="trusted-local",
            extension_grants=GRANTS,
        ) as (client, services):
            _install_validation(services)
            for mode in ("report", "off"):
                workspace = await create_workspace(client)
                await _put(
                    client,
                    workspace,
                    {"multi.xml": '<drawing warn="1"/>', "strict.xsd": STRICT_XSD.decode("ascii")},
                )
                first = await _ok(
                    client,
                    "pyxsd_validate_document",
                    {
                        "workspace_id": workspace,
                        "document": {"path": "multi.xml"},
                        "target": STRICT_TARGET,
                        "extension_validation": mode,
                        "page": {"limit": 1},
                    },
                )
                data1 = first["data"]
                assert data1["base_valid"] is False and data1["valid"] is False
                assert data1["report"]["counts"]["error"] == 4
                assert len(data1["report"]["issues"]) == 4
                rule_art = data1["extension"]["report"]
                base_artifacts = [
                    ref
                    for ref in first["artifacts"]
                    if rule_art is None or ref["id"] != rule_art["id"]
                ]
                assert len(base_artifacts) == 1
                base_ref = base_artifacts[0]
                expected_issues = data1["report"]["issues"]

                if mode == "report":
                    assert data1["extension"]["finding_count"] == 3
                    assert first["page"]["truncated"] is True
                    second = await _ok(
                        client,
                        "pyxsd_validate_document",
                        {
                            "workspace_id": workspace,
                            "document": {"path": "multi.xml"},
                            "target": STRICT_TARGET,
                            "extension_validation": mode,
                            "page": {"limit": 1, "cursor": first["page"]["next_cursor"]},
                        },
                    )
                    assert len(second["data"]["report"]["issues"]) == 4
                    page2_base = next(
                        ref
                        for ref in second["artifacts"]
                        if ref["id"] != second["data"]["extension"]["report"]["id"]
                    )
                    assert page2_base["digest"] == base_ref["digest"]

                from pyxsd.mcp.contracts import ArtifactRef

                raw_base = await services.outputs.read_ref(ArtifactRef(**base_ref))
                stored = json.loads(raw_base)
                assert len(stored["issues"]) == 4
                assert stored["counts"]["error"] == 4
                assert stored["issues"] == expected_issues

                await client.call_tool(
                    "pyxsd_manage_workspace",
                    {"action": "release", "workspace_id": workspace},
                )
                for issue_index, expected_issue in enumerate(expected_issues):
                    explained = await _ok(
                        client,
                        "pyxsd_explain_issue",
                        {
                            "code": expected_issue["code"],
                            "report": base_ref,
                            "issue_index": issue_index,
                        },
                    )
                    assert explained["data"]["issue"]["code"] == expected_issue["code"]
                    assert explained["data"]["issue"]["location"] == expected_issue["location"]

    anyio.run(scenario)


def test_read_ref_rejects_forged_zero_byte_and_wrong_size(tmp_path):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import ArtifactRef
    from pyxsd.mcp.output_store import OutputStore
    from pyxsd.mcp.storage import Storage

    async def scenario():
        storage = Storage(tmp_path / "st", persist=False)
        outputs = OutputStore(storage, Limits())
        try:
            forged_zero = ArtifactRef(
                id="f" * 32,
                path="nonexistent/empty.json",
                media_type="application/json",
                size=0,
                digest=sha256(b"").hexdigest(),
                created_at=0.0,
                kind="report",
            )
            with pytest.raises(ToolError) as forged_exc:
                await outputs.read_ref(forged_zero)
            assert forged_exc.value.fault.code == "not_found"

            real = await outputs.put_json({"ok": 1}, name="report.json", kind="report")
            aref = ArtifactRef(
                id=real.id,
                path=str(real.path),
                media_type=real.media_type,
                size=real.size,
                digest=real.digest,
                created_at=real.created_at,
                kind=real.kind,
            )
            wrong_size = aref.model_copy(update={"size": aref.size + 1})
            with pytest.raises(ToolError) as size_exc:
                await outputs.read_ref(wrong_size)
            assert size_exc.value.fault.code == "not_found"
        finally:
            outputs.close()
            storage.close()

    anyio.run(scenario)


def test_real_trusted_subprocess_happy_path_end_to_end(tmp_path, monkeypatch):
    """Real python -I TrustedLocalExecution and clean workers with temp venv package."""
    import sys
    import venv
    from pathlib import Path

    import pydantic
    import pyxsd
    from pyxsd.mcp.execution import TrustedLocalExecution

    venv_dir = tmp_path / "runner-venv"
    venv.EnvBuilder(with_pip=False, system_site_packages=False, symlinks=True).create(venv_dir)
    venv_python = venv_dir / "bin" / "python"
    site = next(p for p in (venv_dir / "lib").glob("python*/site-packages"))

    pyxsd_dir = str(Path(pyxsd.__file__).resolve().parents[1])
    deps_dir = str(Path(pydantic.__file__).resolve().parents[1])
    pth_lines = list(dict.fromkeys((pyxsd_dir, deps_dir)))
    (site / "t18_sub_deps.pth").write_text("\n".join(pth_lines) + "\n", encoding="ascii")

    pkg = site / "t18_sub_real"
    pkg.mkdir()
    schema_bytes = (
        b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        b'<xs:element name="root"><xs:complexType><xs:sequence>'
        b'<xs:element name="item" type="xs:string" minOccurs="0" maxOccurs="unbounded"/>'
        b"</xs:sequence></xs:complexType></xs:element></xs:schema>"
    )
    (pkg / "schema.xsd").write_bytes(schema_bytes)

    child_init = (
        "from pathlib import Path\n"
        "from pyxsd import Extensions, validation_rule\n"
        "from pyxsd.validation import IssueSeverity, ValidationIssue\n"
        "def build():\n"
        "    log = Path(__file__).with_name('factory-ran.log')\n"
        "    log.write_text(log.read_text() + 'factory\\n' if log.exists() else 'factory\\n')\n"
        "    ext = Extensions(collection='sub:rules', revision='1')\n"
        "    @validation_rule('needs-review', requires='lexical')\n"
        "    def rule(doc):\n"
        "        with Path(__file__).with_name('rule-ran.log').open('a', encoding='ascii') as fh:\n"
        "            fh.write('rule\\n')\n"
        "        return [ValidationIssue(IssueSeverity.ERROR, 'sub-review', 'Needs review', details={'guidance': 'Inspect child finding.', 'link': 'https://example.test/sub#rule'})]\n"
        "    ext.for_document(rule)\n"
        "    return ext\n"
    )
    (pkg / "__init__.py").write_text(child_init, encoding="ascii")

    inv_ext = Extensions(collection="sub:rules", revision="1")

    @validation_rule("needs-review", requires="lexical")
    def inv_rule(doc):
        return []

    inv_ext.for_document(inv_rule)
    inventory = tomllib.loads(inv_ext.describe().to_manifest())

    entry = collection_entry(
        name="rules",
        revision="1",
        target="catalog:sub/schema/root@1",
        binding="xsd",
        supplier="t18-sub-real-dist",
        entry_point="build",
        inventory=inventory,
    )
    manifest_toml = (
        envelope_toml(
            namespace="sub",
            payload={
                "collections": [entry],
                "defaults": [{"target": "catalog:sub/schema/root@1", "keys": ["sub:rules@1"]}],
            },
        )
        + f"""
[resources.root]
revision = "1"
path = "schema.xsd"
sha256 = "{sha256(schema_bytes).hexdigest()}"
media_type = "application/xml"

[schemas.root]
revision = "1"
language = "xsd"
resource = "resource/root@1"
"""
    )
    (pkg / "catalog.toml").write_text(manifest_toml, encoding="utf-8")

    dist_info = site / "t18_sub_real-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Name: t18-sub-real-dist\nVersion: 1.0\n", encoding="ascii")
    (dist_info / "entry_points.txt").write_text(
        "[pyxsd.catalog]\nsub = t18_sub_real\n[pyxsd.bindings]\nbuild = t18_sub_real:build\n",
        encoding="ascii",
    )
    (dist_info / "RECORD").write_text(
        "".join(
            f"t18_sub_real/{name},,\n" for name in ("__init__.py", "catalog.toml", "schema.xsd")
        ),
        encoding="ascii",
    )

    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(sys, "executable", str(venv_python))
    assert not (pkg / "factory-ran.log").exists()
    assert not (pkg / "rule-ran.log").exists()

    async def scenario():
        async with connected(
            tmp_path / "server-state",
            execution_backend="trusted-local",
            extension_grants={"sub:rules@1": "t18_sub_real:build"},
        ) as (client, services):
            assert isinstance(services.exploration.trusted_execution, TrustedLocalExecution)
            workspace = await create_workspace(client)
            await _put(client, workspace, {"doc.xml": "<root/>"})
            validated = await _ok(
                client,
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "doc.xml"},
                    "target": "catalog:sub/schema/root@1",
                    "extension_validation": "report",
                },
            )
            vd = validated["data"]
            assert (
                vd["base_valid"] is True
                and vd["rules_valid"] is False
                and vd["effective_valid"] is True
            )
            assert vd["report"] is None
            assert vd["extension"]["finding_count"] == 1
            assert vd["extension"]["issues"][0]["code"] == "sub-review"
            ref = vd["extension"]["report"]
            assert ref["kind"] == "report"

            await client.call_tool(
                "pyxsd_manage_workspace",
                {"action": "release", "workspace_id": workspace},
            )
            explained = await _ok(
                client,
                "pyxsd_explain_issue",
                {"code": "sub-review", "report": ref, "issue_index": 0},
            )
            assert explained["data"]["guidance"] == "Inspect child finding."
            assert explained["data"]["link"] == "https://example.test/sub#rule"

    anyio.run(scenario)

    factory_log = (pkg / "factory-ran.log").read_text(encoding="ascii").splitlines()
    rule_log = (pkg / "rule-ran.log").read_text(encoding="ascii").splitlines()
    assert factory_log and all(line == "factory" for line in factory_log)
    assert rule_log and all(line == "rule" for line in rule_log)
