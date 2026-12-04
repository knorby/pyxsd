"""Projected Pydantic contracts run only in leased clean schema workers."""

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_exploration import harness, upload

from pyxsd.mcp.contracts import FileRef, SchemaRef
from pyxsd.mcp.errors import ToolError

XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
<xs:element name="order"><xs:complexType><xs:sequence>
<xs:element name="amount" type="xs:decimal"/>
<xs:element name="count" type="xs:integer"/>
<xs:element name="optional" type="xs:string" minOccurs="0" nillable="true"/>
</xs:sequence><xs:attribute name="id" type="xs:string" use="required"/>
</xs:complexType></xs:element></xs:schema>"""


@pytest.mark.parametrize("backend", ["disabled", "trusted-local"])
def test_xslt_capabilities_and_sourceless_preview_wire_schema(tmp_path, backend):
    from tests.mcp.test_server import connected, structured

    async def scenario():
        async with connected(tmp_path, enabled_groups={"execution"}, execution_backend=backend) as (
            client,
            _services,
        ):
            caps = structured(await client.call_tool("pyxsd_capabilities", {}))["data"]
            assert caps["execution_backend"] == backend
            xslt = caps["xslt"]
            assert xslt["experimental"] is True
            assert xslt["profiles"] == ["xslt-1.0", "xslt-2.0", "xslt-3.0"]
            assert xslt["execution_role"] == "clean"
            assert xslt["python_extensions"] is False
            tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
            preview = tools["pyxsd_preview_transform"]
            assert set(preview["required"]) == {"workspace_id", "transform"}
            assert set(preview["properties"]["transform"]["discriminator"]["mapping"]) == {
                "python",
                "pipeline",
                "xslt",
            }
            reply = await client.call_tool(
                "pyxsd_preview_transform",
                {
                    "workspace_id": "workspace",
                    "transform": {
                        "kind": "xslt",
                        "stylesheet": {"path": "main.xsl"},
                        "resources": [{"path": "lib/dependency.xsl"}],
                        "initial_template": "start",
                    },
                },
            )
            assert reply.is_error is True
            assert structured(reply)["data"]["fault"]["code"] == "not_found"

    anyio.run(scenario)


@pytest.mark.parametrize(
    "recipe,changes,location,reason",
    [
        ("xslt", {"unexpected": True}, ["xslt", "unexpected"], "Extra inputs"),
        ("xslt", {"method": "yaml"}, ["xslt", "method"], "Input should be"),
        (
            "xslt",
            {"encoding": "not-a-codec"},
            ["xslt", "encoding"],
            "Unsupported XSLT serialization encoding",
        ),
        ("python", {"unexpected": True}, ["python", "unexpected"], "Extra inputs"),
        ("python", {"method": "xml"}, ["python", "method"], "Extra inputs"),
        ("python", {"encoding": "UTF-8"}, ["python", "encoding"], "Extra inputs"),
        ("python", {"source": 42}, ["python", "source"], "valid string"),
        ("pipeline", {"unexpected": True}, ["pipeline", "unexpected"], "Extra inputs"),
        ("pipeline", {"method": "xml"}, ["pipeline", "method"], "Extra inputs"),
        ("pipeline", {"encoding": "UTF-8"}, ["pipeline", "encoding"], "Extra inputs"),
        (
            "pipeline",
            {"steps": [{"name": "step", "checkpoint": "yes"}]},
            ["pipeline", "steps", 0, "checkpoint"],
            "valid boolean",
        ),
    ],
)
def test_preview_transform_returns_structured_recipe_fault(
    tmp_path, caplog, recipe, changes, location, reason
):
    from tests.mcp.test_server import connected, structured

    fields = {
        "xslt": {"stylesheet": {"path": "main.xsl"}},
        "python": {"source": "pass"},
        "pipeline": {"steps": [{"name": "step"}]},
    }

    async def scenario():
        async with connected(tmp_path, enabled_groups={"execution"}) as (client, _services):
            reply = await client.call_tool(
                "pyxsd_preview_transform",
                {
                    "workspace_id": "workspace",
                    "document": {"path": "input.xml"},
                    "source_schema": {"source": {"path": "input.xsd"}},
                    "transform": {"kind": recipe, **fields[recipe], **changes},
                },
            )
            assert reply.is_error is True
            assert not any(record.exc_info for record in caplog.records), caplog.text
            fault = structured(reply)["data"]["fault"]
            assert fault["code"] == "invalid_transform"
            assert fault["details"]["location"] == location
            assert reason in fault["details"]["reason"]

    anyio.run(scenario)


@pytest.mark.parametrize(
    "transform",
    [{"kind": "python", "source": "pass"}, {"kind": "pipeline", "steps": [{"name": "step"}]}],
)
@pytest.mark.parametrize("field", ["document", "source_schema"])
@pytest.mark.parametrize("null", [False, True])
def test_preview_transform_returns_structured_missing_source_fault(
    tmp_path, caplog, transform, field, null
):
    from tests.mcp.test_server import connected, structured

    arguments = {
        "workspace_id": "workspace",
        "document": {"path": "input.xml"},
        "source_schema": {"source": {"path": "input.xsd"}},
        "transform": transform,
    }
    del arguments[field]
    if null:
        arguments[field] = None

    async def scenario():
        async with connected(tmp_path, enabled_groups={"execution"}) as (client, _services):
            reply = await client.call_tool("pyxsd_preview_transform", arguments)
            assert reply.is_error is True
            assert not any(record.exc_info for record in caplog.records), caplog.text
            fault = structured(reply)["data"]["fault"]
            assert fault["code"] == "invalid_argument"
            assert field in fault["message"]

    anyio.run(scenario)


def test_inspect_and_validate_exact_projected_contract(tmp_path):
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService, ValidateDataRequest

    async def scenario():
        async with harness(tmp_path) as (_, inputs, pool, workspace):
            service = ModelService(inputs, pool)
            await upload(inputs, workspace, {"schema.xsd": XSD})
            request = InspectModelRequest(
                workspace_id=workspace,
                schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                element="order",
            )
            inspected = await service.inspect_model(request)
            contract = inspected.data["json_schema"]
            assert "@id" in contract["properties"]
            assert "amount" in contract["required"]
            assert inspected.data["validation_scope"] == "projected-data"
            assert len(inspected.provenance["schema_fingerprint"]) == 64
            huge = 10**100 + 7
            validated = await service.validate_data(
                ValidateDataRequest(
                    **request.model_dump(),
                    data={
                        "@id": "one",
                        "amount": "1.2300",
                        "count": huge,
                    },
                ),
            )
            assert validated.data["valid"] is True
            assert validated.data["value"]["amount"] == "1.2300"
            assert validated.data["value"]["count"] == str(huge)
            assert "optional" not in validated.data["value"]
            nil = await service.validate_data(
                ValidateDataRequest(
                    **request.model_dump(),
                    data={
                        "@id": "one",
                        "amount": "1",
                        "count": 1,
                        "optional": None,
                    },
                ),
            )
            assert nil.data["value"]["optional"] is None
            bad = await service.validate_data(
                ValidateDataRequest(**request.model_dump(), data={"count": "wrong"}),
            )
            assert bad.data["valid"] is False
            assert bad.data["errors"]
            assert bad.data["validation_scope"] == "projected-data"
            assert "XML" in bad.warnings[0]

    anyio.run(scenario)


def test_recursive_shape_is_explicitly_unsupported(tmp_path):
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService

    async def scenario():
        async with harness(tmp_path) as (_, inputs, pool, workspace):
            await upload(
                inputs,
                workspace,
                {
                    "schema.xsd": '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
                    '<xs:complexType name="Node"><xs:sequence>'
                    '<xs:element name="child" type="Node" minOccurs="0"/>'
                    '</xs:sequence></xs:complexType><xs:element name="root" type="Node"/>'
                    "</xs:schema>"
                },
            )
            with pytest.raises(ToolError, match="unsupported_projection"):
                await ModelService(inputs, pool).inspect_model(
                    InspectModelRequest(
                        workspace_id=workspace,
                        schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                        element="root",
                    ),
                )

    anyio.run(scenario)


@pytest.mark.parametrize(
    "shape",
    [
        '<xs:complexType mixed="true"><xs:sequence><xs:element name="child" type="xs:string"/></xs:sequence></xs:complexType>',
        "<xs:complexType><xs:sequence><xs:any/></xs:sequence></xs:complexType>",
    ],
)
def test_unsupported_shapes_are_explicit(tmp_path, shape):
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService

    async def scenario():
        async with harness(tmp_path) as (_, inputs, pool, workspace):
            await upload(
                inputs,
                workspace,
                {
                    "schema.xsd": '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
                    f'<xs:element name="root">{shape}</xs:element></xs:schema>'
                },
            )
            with pytest.raises(ToolError, match="unsupported_projection"):
                await ModelService(inputs, pool).inspect_model(
                    InspectModelRequest(
                        workspace_id=workspace,
                        schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                        element="root",
                    ),
                )

    anyio.run(scenario)


def test_model_tools_are_available_in_mcp_only_install_and_can_be_disabled(tmp_path):
    from tests.mcp.test_server import connected, create_workspace, structured

    async def scenario():
        async with connected(tmp_path / "enabled") as (client, _services):
            workspace = await create_workspace(client)
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [{"path": "schema.xsd", "text": XSD}],
                },
            )
            request = {
                "workspace_id": workspace,
                "schema_ref": {"source": {"path": "schema.xsd"}},
                "element": "order",
            }
            inspected = await client.call_tool("pyxsd_inspect_model", request)
            assert not inspected.is_error
            assert structured(inspected)["data"]["validation_scope"] == "projected-data"
            validated = await client.call_tool(
                "pyxsd_validate_data",
                {
                    **request,
                    "data": {"@id": "one", "amount": "1.25", "count": 4},
                },
            )
            assert structured(validated)["data"]["valid"] is True
        async with connected(tmp_path / "disabled", pydantic=False) as (client, _services):
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "pyxsd_inspect_model" not in names
            assert "pyxsd_validate_data" not in names

    anyio.run(scenario)


def test_projected_models_reuse_and_expire_with_parent_cache(tmp_path):
    import gc
    import weakref

    from tests.mcp.test_cache import request

    from pyxsd import __version__
    from pyxsd.mcp.cache import SchemaCache
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.services.models import execute_model
    from pyxsd.mcp.worker_protocol import ModelOperation
    from pyxsd.mcp.workers import capture_to_wire

    req = request(tmp_path, files={"root.xsd": XSD})
    cache = SchemaCache(Limits(enforced=True))
    operation = ModelOperation(
        request_id="models",
        capture=capture_to_wire(req.capture),
        schema_ref=req.schema_ref,
        element="order",
        action="inspect",
    )
    execute_model(operation, cache, __version__)
    with cache.acquire(req) as schema:
        model = schema._mcp_projected_models.model_for(element="order")
        parent_ref, model_ref = weakref.ref(schema), weakref.ref(model)
    execute_model(operation, cache, __version__)
    with cache.acquire(req) as schema:
        assert schema._mcp_projected_models.model_for(element="order") is model
    assert cache.info().misses == 1
    del schema, model
    cache.close()
    gc.collect()
    assert parent_ref() is None
    assert model_ref() is None


def test_local_declaration_selection_and_bounded_error_details(tmp_path):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService, ValidateDataRequest

    async def scenario():
        async with harness(tmp_path, Limits(enforced=True, collected_issues=1)) as (
            _,
            inputs,
            pool,
            workspace,
        ):
            await upload(inputs, workspace, {"schema.xsd": XSD})
            service = ModelService(inputs, pool)
            selected = InspectModelRequest(
                workspace_id=workspace,
                schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                element="order",
                path=("amount",),
            )
            good = await service.validate_data(
                ValidateDataRequest(**selected.model_dump(), data="2.500")
            )
            assert good.data["value"] == "2.500"
            root = selected.model_copy(update={"path": ()})
            bad = await service.validate_data(
                ValidateDataRequest(
                    **root.model_dump(),
                    data={
                        "@id": 1,
                        "amount": "bad",
                        "count": "bad",
                    },
                ),
            )
            assert len(bad.data["errors"]) == 1
            assert bad.data["error_count"] >= 3
            assert bad.data["suppressed_count"] == bad.data["error_count"] - 1
            missing = selected.model_copy(update={"element": "absent"})
            with pytest.raises(ToolError, match="unsupported_projection"):
                await service.inspect_model(missing)

    anyio.run(scenario)


AMBIGUOUS_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
  xmlns:a="urn:a" xmlns:b="urn:b">
  <xs:import namespace="urn:b" schemaLocation="b.xsd"/>
  <xs:element name="ingredient" type="xs:string"/>
</xs:schema>"""
AMBIGUOUS_B = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
  targetNamespace="urn:b">
  <xs:element name="ingredient" type="xs:string"/>
</xs:schema>"""


NAMESPACED_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
  targetNamespace="urn:oii:core">
  <xs:element name="ingredient"><xs:complexType><xs:sequence>
  <xs:element name="name" type="xs:string"/>
  </xs:sequence></xs:complexType></xs:element>
</xs:schema>"""


def test_inspect_model_accepts_bare_local_name(tmp_path):
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService

    async def scenario():
        async with harness(tmp_path) as (_, inputs, pool, workspace):
            service = ModelService(inputs, pool)
            await upload(inputs, workspace, {"schema.xsd": NAMESPACED_XSD})
            clark = await service.inspect_model(
                InspectModelRequest(
                    workspace_id=workspace,
                    schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                    element="{urn:oii:core}ingredient",
                )
            )
            bare = await service.inspect_model(
                InspectModelRequest(
                    workspace_id=workspace,
                    schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                    element="ingredient",
                )
            )
            assert bare.data == clark.data

    anyio.run(scenario)


def test_inspect_model_accepts_root_id_form(tmp_path):
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService

    async def scenario():
        async with harness(tmp_path) as (_, inputs, pool, workspace):
            service = ModelService(inputs, pool)
            await upload(inputs, workspace, {"schema.xsd": NAMESPACED_XSD})
            clark = await service.inspect_model(
                InspectModelRequest(
                    workspace_id=workspace,
                    schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                    element="{urn:oii:core}ingredient",
                )
            )
            by_id = await service.inspect_model(
                InspectModelRequest(
                    workspace_id=workspace,
                    schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                    element="element:{urn:oii:core}ingredient",
                )
            )
            assert by_id.data == clark.data

    anyio.run(scenario)


def test_inspect_model_ambiguous_bare_name_lists_candidates(tmp_path):
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService

    async def scenario():
        async with harness(tmp_path) as (_, inputs, pool, workspace):
            service = ModelService(inputs, pool)
            await upload(
                inputs,
                workspace,
                {"schema.xsd": AMBIGUOUS_XSD, "b.xsd": AMBIGUOUS_B},
            )
            request = InspectModelRequest(
                workspace_id=workspace,
                schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                element="ingredient",
            )
            with pytest.raises(ToolError) as exc:
                await service.inspect_model(request)
            assert exc.value.fault.code == "invalid_argument"
            assert sorted(exc.value.fault.details["candidates"]) == [
                "element:ingredient",
                "element:{urn:b}ingredient",
            ]

    anyio.run(scenario)


MIXED_NAMESPACED_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
  targetNamespace="urn:test" elementFormDefault="qualified">
  <xs:element name="root"><xs:complexType mixed="true"><xs:sequence>
    <xs:element name="line" type="xs:string" maxOccurs="unbounded"/>
  </xs:sequence></xs:complexType></xs:element>
</xs:schema>"""


def test_unsupported_projection_fault_lists_verified_candidates(tmp_path):
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService

    async def scenario():
        async with harness(tmp_path) as (_, inputs, pool, workspace):
            await upload(inputs, workspace, {"schema.xsd": MIXED_NAMESPACED_XSD})
            with pytest.raises(ToolError) as exc:
                await ModelService(inputs, pool).inspect_model(
                    InspectModelRequest(
                        workspace_id=workspace,
                        schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                        element="{urn:test}root",
                    ),
                )
            assert exc.value.fault.code == "unsupported_projection"
            assert exc.value.fault.details["element"] == "{urn:test}root"
            assert exc.value.fault.details["path"] == []
            assert exc.value.fault.details["projection_candidates"] == [
                {
                    "element": "{urn:test}root",
                    "path": ["{urn:test}line"],
                    "repeated": True,
                }
            ]
            assert exc.value.fault.details["searched_declarations"] == 1
            assert exc.value.fault.details["search_truncated"] is False

    anyio.run(scenario)


def test_oversized_projection_candidates_preserve_the_fault(tmp_path):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService

    long_name = "line" + "x" * 2000
    schema = MIXED_NAMESPACED_XSD.replace('name="line"', f'name="{long_name}"')

    async def scenario():
        async with harness(tmp_path, Limits(enforced=True, workers=1, output_bytes=1024)) as (
            _,
            inputs,
            pool,
            workspace,
        ):
            await upload(inputs, workspace, {"schema.xsd": schema})
            with pytest.raises(ToolError) as exc:
                await ModelService(inputs, pool).inspect_model(
                    InspectModelRequest(
                        workspace_id=workspace,
                        schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                        element="{urn:test}root",
                    ),
                )
            assert exc.value.fault.code == "unsupported_projection"
            assert exc.value.fault.details["details_truncated"] is True
            assert "projection_candidates" not in exc.value.fault.details
            assert len(exc.value.fault.message.encode("utf-8")) <= 4096

    anyio.run(scenario)


def test_default_disabled_limits_preserve_large_projection_candidates(tmp_path):
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.services.models import InspectModelRequest, ModelService

    long_name = "line" + "x" * 2000
    schema = MIXED_NAMESPACED_XSD.replace('name="line"', f'name="{long_name}"')

    async def scenario():
        async with harness(tmp_path, Limits()) as (_, inputs, pool, workspace):
            await upload(inputs, workspace, {"schema.xsd": schema})
            with pytest.raises(ToolError) as exc:
                await ModelService(inputs, pool).inspect_model(
                    InspectModelRequest(
                        workspace_id=workspace,
                        schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                        element="{urn:test}root",
                    ),
                )
            details = exc.value.fault.details
            assert exc.value.fault.code == "unsupported_projection"
            assert "details_truncated" not in details
            assert details["projection_candidates"] == [
                {
                    "element": "{urn:test}root",
                    "path": [f"{{urn:test}}{long_name}"],
                    "repeated": True,
                }
            ]

    anyio.run(scenario)


def test_schematron_result_contracts_encode_as_explicit_json():
    import json

    from pyxsd.mcp.contracts import ArtifactRef, ToolFault
    from pyxsd.mcp.encoding import encode_value
    from pyxsd.mcp.schematron import (
        SchematronCounts,
        SchematronDocumentResult,
        SchematronDocumentsResult,
        SchematronReportProjection,
        SchematronValidationOutcome,
    )

    artifact = ArtifactRef(
        id="a" * 32,
        path="artifacts/report.svrl",
        media_type="application/xml",
        size=1,
        digest="0" * 64,
        created_at=0.0,
        kind="svrl",
    )
    result = SchematronDocumentsResult(
        items=(
            SchematronDocumentResult(
                document=FileRef(path="one.xml"),
                outcome=SchematronValidationOutcome(
                    valid=True,
                    phase=None,
                    counts=SchematronCounts(outcomes=0, failed_assertions=0, successful_reports=0),
                ),
                report=SchematronReportProjection(projection="svrl", svrl=artifact),
            ),
            SchematronDocumentResult(
                document=FileRef(path="two.xml"),
                fault=ToolFault(
                    code="invalid_schema",
                    message="compile failed",
                    details={"stage": "compile"},
                ),
            ),
        )
    )
    encoded = encode_value(result)
    assert encoded == json.loads(result.model_dump_json())
    assert encoded["items"][1]["fault"]["details"] == {"stage": "compile"}
    assert encoded["items"][0]["outcome"]["valid"] is True


def test_pydantic_input_validation_stays_a_validation_verdict(tmp_path):
    from pyxsd.mcp.services.models import ModelService, ValidateDataRequest

    async def scenario():
        async with harness(tmp_path) as (_, inputs, pool, workspace):
            await upload(inputs, workspace, {"schema.xsd": XSD})
            result = await ModelService(inputs, pool).validate_data(
                ValidateDataRequest(
                    workspace_id=workspace,
                    schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
                    element="order",
                    data={"count": "wrong"},
                ),
            )
            assert result.data["valid"] is False
            assert "projection_candidates" not in result.data

    anyio.run(scenario)
