"""Clean-worker pipeline operations rebuild and verify plans from captured bytes."""

import hashlib
import importlib.metadata
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("anyio")

import anyio
from tests.providers.provider_fakes import Point, entry_point
from tests.test_pipeline_cli import install_catalog, simple_catalog

from pydantic import ValidationError
from pyxsd.formats.xhtml import inspect_xhtml_package
from pyxsd.mcp.captures import CaptureFile, InputCapture, InputPolicyError
from pyxsd.mcp.config import Limits
from pyxsd.mcp.contracts import FileRef
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.pipeline_contracts import PipelineConfig
from pyxsd.mcp.pipeline_worker import (
    _build_scene,
    _CapturePolicy,
    _ScopedDirectory,
    _to_fault,
    _write_output,
    execute_pipeline,
)
from pyxsd.mcp.worker_protocol import PipelineOperation
from pyxsd.mcp.workers import WorkerPool, capture_to_wire
from pyxsd.pipeline.documents import DocumentProvenance
from pyxsd.pipeline.values import FormatRef, SourceRef
from pyxsd.resource_policy import ResourcePolicyError

XSD_BYTES = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="invoice">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="amount" type="xs:positiveInteger" maxOccurs="unbounded"/>
      </xs:sequence>
      <xs:attribute name="version" type="xs:integer" use="required"/>
    </xs:complexType>
  </xs:element>
</xs:schema>"""
XSLT_BYTES = (
    b'<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
    b'<xsl:template match="/"><html xmlns="http://www.w3.org/1999/xhtml">invoice</html>'
    b"</xsl:template></xsl:stylesheet>"
)
VALID = b'<invoice version="1"><amount>2</amount></invoice>'
INVALID_AMOUNT = b'<invoice version="1"><amount>0</amount></invoice>'
XSD_NS = "http://www.w3.org/2001/XMLSchema"
MODEL_PI = f'<?xml-model href="hint.xsd" schematypens="{XSD_NS}"?>'.encode()
GROUP_PI_A = f'<?xml-model href="a.xsd" schematypens="{XSD_NS}" group="g1"?>'.encode()
GROUP_PI_B = f'<?xml-model href="b.xsd" schematypens="{XSD_NS}" group="g2"?>'.encode()
STYLESHEET_PI = b'<?xml-stylesheet href="view.xsl" type="text/xsl"?>'

UBL_ID = "catalog:demo/format/ubl@1"
XHTML_ID = "catalog:demo/format/xhtml@1"
PDF_ID = "catalog:demo/format/pdf@1"
PROFILE_ID = "catalog:demo/profile/invoice@1"
TO_XHTML_ID = "catalog:demo/transform/to-xhtml@1"
TO_PDF_ID = "catalog:demo/transform/to-pdf-via-main@1"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest(*, xsd=XSD_BYTES, xsl=XSLT_BYTES, include_xhtml=True, extra=""):
    transform = ""
    if include_xhtml:
        transform = """
[transforms.to-xhtml]
revision = "1"
input = "format/ubl@1"
output = "format/xhtml@1"
provider = "catalog:pyxsd/provider/xslt@1"
capability = "transform.xslt"
settings = { stylesheet = "resource/view@1" }
"""
    return (
        f"""
catalog_version = 1
manifest_id = "mcp/test_pipeline_worker/1"
namespace = "demo"
manifest_revision = "1"

[formats.ubl]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["invoice"]

[formats.xhtml]
revision = "1"
representation = "xdm-document"
media_type = "application/xhtml+xml"

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[providers.main]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-main"
capabilities = ["convert"]

[resources.schema]
revision = "1"
path = "invoice.xsd"
media_type = "application/xml"
sha256 = "{sha(xsd)}"

[resources.view]
revision = "1"
path = "view.xsl"
media_type = "application/xslt+xml"
sha256 = "{sha(xsl)}"

[schemas.invoice]
revision = "1"
language = "xsd"
resource = "resource/schema@1"

[profiles.invoice]
revision = "1"
source_format = "format/ubl@1"
actions = [{{id = "check-invoice", kind = "validate", schema = "schema/invoice@1"}}]

[transforms.to-pdf-via-main]
revision = "1"
input = "format/ubl@1"
output = "format/pdf@1"
provider = "provider/main@1"
capability = "convert"
"""
        + transform
        + extra
    ).encode()


def make_scene(tmp_path, *, name="capture", document=VALID, files=None, drop=()):
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    contents = {
        "catalog.toml": manifest(),
        "invoice.xml": document,
        "invoice.xsd": XSD_BYTES,
        "view.xsl": XSLT_BYTES,
        "hint.xsd": XSD_BYTES,
    }
    if files:
        contents.update(files)
    for key in drop:
        contents.pop(key, None)
    entries = []
    for rel, data in sorted(contents.items()):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        entries.append(CaptureFile(rel, sha(data), len(data)))
    capture = InputCapture("workspace", 1, root, tuple(entries))
    return SimpleNamespace(capture=capture, root=root, contents=contents)


def make_config(scene, *, document="invoice.xml", digest=None, **fields):
    return PipelineConfig(
        document=FileRef(path=document),
        document_digest=digest or sha(scene.contents[document]),
        catalog_manifests=(FileRef(path="catalog.toml"),),
        **fields,
    )


def make_operation(scene, config, action, **fields):
    return PipelineOperation(
        request_id=f"req-{action}",
        capture=capture_to_wire(scene.capture),
        config=config,
        action=action,
        **fields,
    )


def run_operations(operations, *, limits=None):
    async def scenario():
        pool = WorkerPool(limits or Limits(enforced=True, workers=1))
        replies = []
        try:
            for operation in operations:
                replies.append(await pool.run(operation, deadline=time.monotonic() + 60))
            return replies
        finally:
            await pool.aclose()

    return anyio.run(scenario)


def run_ok(operation, **kwargs):
    (reply,) = run_operations([operation], **kwargs)
    assert reply.status == "ok", reply.fault
    assert isinstance(reply.result, dict)
    return reply.result


def direct(operation, *, limits=None):
    return execute_pipeline(operation, limits or Limits())


@pytest.mark.parametrize("trusted", [False, True])
def test_workspace_xslt_capability_does_not_bind_the_builtin(tmp_path, trusted):
    manifest_bytes = manifest().replace(
        b'provider = "catalog:pyxsd/provider/xslt@1"', b'provider = "provider/copied-xslt@1"'
    )
    scene = make_scene(
        tmp_path,
        files={
            "catalog.toml": manifest_bytes
            + b"""
[providers.copied-xslt]
revision = "1"
kind = "python"
distribution = "pyxsd"
entry_point = "pyxsd.pipeline.xslt:XsltProvider"
capabilities = ["transform.xslt"]
"""
        },
    )
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID)
    result = execute_pipeline(make_operation(scene, config, "routes"), Limits(), trusted=trusted)
    assert result["routes"]["available"] == []
    (candidate,) = result["routes"]["blocked"]
    assert candidate["steps"][0]["transform_id"] == TO_XHTML_ID


def scoped(tmp_path, name="scoped"):
    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def test_real_worker_profile_compile_and_run_use_schema_source(tmp_path, monkeypatch):
    from pyxsd.catalog.registry import Catalog

    schema_text = (
        b'[schemas.invoice]\nrevision = "1"\nlanguage = "xsd"\nresource = "resource/schema@1"'
    )
    updated = manifest().replace(
        schema_text,
        schema_text + b'\nbinding = { preset = "lax" }',
    )
    assert updated != manifest()
    scene = make_scene(tmp_path, files={"catalog.toml": updated})
    events = []
    original = Catalog.schema_source

    class Spy:
        def __init__(self, inner, event):
            self._inner, self._event = inner, event

        def compile(self, *args, **kwargs):
            self._event["compile"] = {"args": args, "kwargs": kwargs}
            return self._inner.compile(*args, **kwargs)

    def spy(self, ref, **kwargs):
        event = {"ref": str(ref), "kwargs": dict(kwargs)}
        inner = original(self, ref, **kwargs)
        event["binding"] = inner.binding.preset
        event["closure"] = [str(record.id) for record in inner.closure]
        events.append(event)
        return Spy(inner, event)

    monkeypatch.setattr(Catalog, "schema_source", spy)
    compiled = direct(make_operation(scene, make_config(scene, profile=PROFILE_ID), "compile"))
    assert "check-invoice" in {node["id"] for node in compiled["plan"]["nodes"]}
    event = events[-1]
    assert event["ref"] == "catalog:demo/schema/invoice@1"
    assert event["binding"] == "lax"
    assert event["closure"] == ["catalog:demo/resource/schema@1"]
    assert event["kwargs"].get("cache_root") is None
    assert event["kwargs"].get("remote_policy") is None
    assert event["kwargs"]["resource_policy"].store.cache.root == scene.root / ".pyxsd-cache"
    assert event["compile"]["kwargs"]["allow_network"] is False
    assert event["compile"]["kwargs"]["engine_settings"] == {}

    events.clear()
    out_dir = scoped(tmp_path)
    ran = direct(
        make_operation(
            scene,
            make_config(scene, source_format=UBL_ID, profile=PROFILE_ID),
            "run",
            transform_ids=(TO_XHTML_ID,),
            outputs=("result.xml",),
            output_directory=str(out_dir),
        )
    )
    assert ran["outputs"][0]["name"] == "result.xml"
    assert events
    assert events[-1]["ref"] == "catalog:demo/schema/invoice@1"
    assert events[-1]["compile"]["kwargs"]["allow_network"] is False


def test_real_worker_inspect_routes_and_compile(tmp_path):
    scene = make_scene(tmp_path, document=MODEL_PI + VALID)
    inspect_op = make_operation(scene, make_config(scene), "inspect")
    declared_op = make_operation(scene, make_config(scene, source_format=UBL_ID), "inspect")
    routes_op = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
        "routes",
    )
    compile_profile_op = make_operation(scene, make_config(scene, profile=PROFILE_ID), "compile")
    compile_assoc_op = make_operation(scene, make_config(scene, hints="document"), "compile")
    replies = run_operations(
        [inspect_op, declared_op, routes_op, compile_profile_op, compile_assoc_op]
    )
    for reply in replies:
        assert reply.status == "ok", reply.fault
        assert reply.role == "clean"
    inspection = replies[0].result["inspection"]
    assert inspection["source"]["source_id"] == "invoice.xml"
    assert any(c["record_id"] == UBL_ID for c in inspection["candidates"])
    assert inspection["associations"]["total_associations"] == 1
    assert replies[1].result["inspection"]["selected"] is not None
    routes = replies[2].result["routes"]
    assert len(routes["available"]) == 1
    route = routes["available"][0]
    assert route["id"].startswith("route-")
    assert [s["transform_id"] for s in route["steps"]] == [TO_XHTML_ID]
    profile_nodes = {n["id"] for n in replies[3].result["plan"]["nodes"]}
    assert "check-invoice" in profile_nodes
    assoc_nodes = {n["id"] for n in replies[4].result["plan"]["nodes"]}
    assert "association-0001" in assoc_nodes
    # Read-only actions create no catalog cache and no document outputs.
    assert not (scene.root / ".pyxsd-cache").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["capture"]


def test_worker_applies_override_only_to_workspace_and_inspects_without_loading_provider(
    tmp_path, monkeypatch
):
    install_catalog(monkeypatch, simple_catalog("ubl"), include_core=True)
    catalog_points = importlib.metadata.entry_points

    def forbidden():
        pytest.fail("inspection must not load a provider")

    provider = Point(entry_point("demo-main", f"{__name__}:forbidden"), forbidden)
    monkeypatch.setattr(
        "pyxsd.providers.registry.importlib.metadata.entry_points",
        lambda *, group: (provider,) if group == "pyxsd.providers" else catalog_points(group=group),
    )
    scene = make_scene(tmp_path)
    override = make_config(scene, catalog_overrides=(UBL_ID,))
    selected = direct(make_operation(scene, override, "inspect"))["inspection"]
    assert any(item["record_id"] == UBL_ID for item in selected["candidates"])
    assert provider.load.arguments == []

    no_override = make_operation(scene, make_config(scene), "inspect")
    with pytest.raises(ToolError, match="competing definitions"):
        direct(no_override)


def test_worker_catalog_policy_keeps_diagnostic_retention_budgets(tmp_path):
    from pyxsd.mcp.pipeline_worker import _build_scene

    scene = make_scene(tmp_path)
    operation = make_operation(scene, make_config(scene), "inspect")
    built = _build_scene(
        operation,
        Limits(enforced=True, collected_issues=1, message_bytes=8),
    )
    report = built.catalog_policy.new_report()
    report.add_error("first diagnostic message", code="first")
    report.add_error("second diagnostic message", code="second")
    # The granted wrapper carries the capture policy's report budgets, so
    # details are retained only up to the configured limits while counts stay
    # complete.
    assert report.error_count == 2
    assert len(report) == 1
    assert report.suppressed_count == 1
    assert report.issues[0].message == "first..."


def test_real_worker_run_route_writes_only_scoped_output(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    routes = run_ok(
        make_operation(
            scene,
            make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
            "routes",
        )
    )["routes"]
    route_id = routes["available"][0]["id"]
    result = run_ok(
        make_operation(
            scene,
            make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
            "run",
            route_id=route_id,
            outputs=("result.xml",),
            output_directory=str(out_dir),
        )
    )
    assert result["action"] == "run"
    assert result["result"]["validity"] == "not_evaluated"
    assert result["result"]["provenance"]["route_id"] == route_id
    (ref,) = result["outputs"]
    data = (out_dir / "result.xml").read_bytes()
    assert b"<html" in data and b"invoice" in data
    assert ref == {
        "name": "result.xml",
        "media_type": "application/xhtml+xml",
        "size": len(data),
        "digest": sha(data),
    }
    assert [p.name for p in out_dir.iterdir()] == ["result.xml"]
    assert not (scene.root / ".pyxsd-cache").exists()


def test_real_worker_run_exact_transform_chain(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    result = run_ok(
        make_operation(
            scene,
            make_config(scene, source_format=UBL_ID),
            "run",
            transform_ids=(TO_XHTML_ID,),
            outputs=("chain.xml",),
            output_directory=str(out_dir),
        )
    )
    assert result["outputs"][0]["name"] == "chain.xml"
    assert b"invoice" in (out_dir / "chain.xml").read_bytes()

    unknown = run_operations(
        [
            make_operation(
                scene,
                make_config(scene, source_format=UBL_ID),
                "run",
                transform_ids=("catalog:demo/transform/absent@1",),
                outputs=("bad.xml",),
                output_directory=str(out_dir),
            )
        ]
    )[0]
    assert unknown.fault.code == "transform-chain-invalid"
    assert unknown.fault.details["error"]["code"] == "transform-chain-invalid"
    assert not (out_dir / "bad.xml").exists()


def test_real_worker_run_output_mismatch_precheck(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    (reply,) = run_operations(
        [
            make_operation(
                scene,
                make_config(scene, source_format=UBL_ID, target_format=PDF_ID),
                "run",
                transform_ids=(TO_XHTML_ID,),
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        ]
    )
    assert reply.fault.code == "output-mismatch"
    assert reply.fault.details["error"]["remediation"]["summary"]
    assert list(out_dir.iterdir()) == []


def test_real_worker_blocked_provider_stays_blocked(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    routes_reply, run_reply = run_operations(
        [
            make_operation(
                scene,
                make_config(scene, source_format=UBL_ID, target_format=PDF_ID),
                "routes",
            ),
            make_operation(
                scene,
                make_config(scene, source_format=UBL_ID),
                "run",
                transform_ids=(TO_PDF_ID,),
                outputs=("result.pdf",),
                output_directory=str(out_dir),
            ),
        ]
    )
    routes = routes_reply.result["routes"]
    assert routes["available"] == []
    (blocked,) = routes["blocked"]
    assert blocked["steps"][0]["transform_id"] == TO_PDF_ID
    assert blocked["remediation"]
    assert run_reply.fault.code == "route-blocked"
    assert run_reply.fault.details["error"]["remediation"]["summary"]
    assert list(out_dir.iterdir()) == []


def test_real_worker_invalid_run_writes_no_output(tmp_path):
    scene = make_scene(tmp_path, document=INVALID_AMOUNT)
    out_dir = scoped(tmp_path)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, profile=PROFILE_ID)
    routes = run_ok(make_operation(scene, config, "routes"))["routes"]
    route_id = routes["available"][0]["id"]
    result = run_ok(
        make_operation(
            scene,
            config,
            "run",
            route_id=route_id,
            outputs=("result.xml",),
            output_directory=str(out_dir),
        )
    )
    assert result["result"]["validity"] == "invalid"
    assert result["outputs"] == []
    assert list(out_dir.iterdir()) == []


def test_real_worker_source_digest_mismatch_fails_before_execution(tmp_path):
    scene = make_scene(tmp_path, document=MODEL_PI + VALID)
    out_dir = scoped(tmp_path)
    (reply,) = run_operations(
        [
            make_operation(
                scene,
                make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, digest=sha(VALID)),
                "run",
                route_id="route-" + "0" * 64,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        ]
    )
    assert reply.fault.code == "source_changed"
    assert list(out_dir.iterdir()) == []


def test_real_worker_output_symlink_escape_is_rejected(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    outside = tmp_path / "outside.xml"
    outside.write_bytes(b"sentinel")
    (out_dir / "result.xml").symlink_to(outside)
    (reply,) = run_operations(
        [
            make_operation(
                scene,
                make_config(scene, source_format=UBL_ID),
                "run",
                transform_ids=(TO_XHTML_ID,),
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        ]
    )
    assert reply.fault.code == "invalid_argument"
    assert outside.read_bytes() == b"sentinel"
    assert (out_dir / "result.xml").is_symlink()


def test_real_worker_scoped_directory_symlink_is_rejected(tmp_path):
    scene = make_scene(tmp_path)
    real_dir = scoped(tmp_path, "real-scoped")
    link_dir = tmp_path / "link-scoped"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    (reply,) = run_operations(
        [
            make_operation(
                scene,
                make_config(scene, source_format=UBL_ID),
                "run",
                transform_ids=(TO_XHTML_ID,),
                outputs=("result.xml",),
                output_directory=str(link_dir),
            )
        ]
    )
    assert reply.fault.code == "invalid_argument"
    assert list(real_dir.iterdir()) == []


def test_real_worker_oversized_reply_faults_ipc_limit(tmp_path):
    scene = make_scene(tmp_path, document=MODEL_PI + VALID)
    operation = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
        "routes",
    )
    (reply,) = run_operations(
        [operation],
        limits=Limits(
            enforced=True, workers=1, output_bytes=512, message_bytes=64, result_bytes=256
        ),
    )
    assert reply.status == "error"
    assert reply.fault.code == "ipc_limit"


def test_real_worker_oversized_request_faults_ipc_limit(tmp_path):
    scene = make_scene(tmp_path)
    operation = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
        "routes",
    )

    async def scenario():
        pool = WorkerPool(Limits(enforced=True, workers=1, request_bytes=256))
        try:
            with pytest.raises(ToolError) as raised:
                await pool.run(operation, deadline=time.monotonic() + 10)
            assert raised.value.fault.code == "ipc_limit"
        finally:
            await pool.aclose()

    anyio.run(scenario)


def _baseline_route_id(tmp_path, *, document=VALID, files=None, **config_fields):
    scene = make_scene(tmp_path, document=document, files=files)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, **config_fields)
    result = direct(make_operation(scene, config, "routes"))
    return scene, result["routes"]["available"][0]["id"]


def _run_expect_unknown(tmp_path, scene, route_id, out_name, **config_fields):
    out_dir = scoped(tmp_path, out_name)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, **config_fields)
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                config,
                "run",
                route_id=route_id,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        )
    assert raised.value.fault.code == "route-unknown"
    error = raised.value.fault.details["error"]
    assert error["code"] == "route-unknown"
    assert error["remediation"]["summary"]
    assert list(out_dir.iterdir()) == []


def test_route_mismatch_after_base_change(tmp_path):
    scene, route_id = _baseline_route_id(tmp_path / "base")
    _run_expect_unknown(
        tmp_path / "base2",
        scene,
        route_id,
        "scoped",
        document_base_uri="https://example.test/other/invoice.xml",
    )


def test_route_mismatch_after_pi_change(tmp_path):
    _scene, route_id = _baseline_route_id(tmp_path / "pi")
    changed = make_scene(tmp_path / "pi2", document=STYLESHEET_PI + VALID)
    out_dir = scoped(tmp_path / "pi2", "scoped")
    config = make_config(changed, source_format=UBL_ID, target_format=XHTML_ID)
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                changed,
                config,
                "run",
                route_id=route_id,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        )
    assert raised.value.fault.code == "route-unknown"
    assert list(out_dir.iterdir()) == []


def test_route_mismatch_after_profile_and_hints_change(tmp_path):
    scene, route_id = _baseline_route_id(tmp_path / "prof", document=MODEL_PI + VALID)
    _run_expect_unknown(tmp_path / "prof2", scene, route_id, "scoped-a", profile=PROFILE_ID)
    _run_expect_unknown(tmp_path / "prof3", scene, route_id, "scoped-b", hints="document")


def test_route_mismatch_after_catalog_change(tmp_path):
    _scene, route_id = _baseline_route_id(tmp_path / "cat")
    changed = make_scene(tmp_path / "cat2", files={"catalog.toml": manifest(include_xhtml=False)})
    out_dir = scoped(tmp_path / "cat2", "scoped")
    config = make_config(changed, source_format=UBL_ID, target_format=XHTML_ID)
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                changed,
                config,
                "run",
                route_id=route_id,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        )
    assert raised.value.fault.code == "route-unknown"
    assert list(out_dir.iterdir()) == []


def test_route_mismatch_after_group_and_resolved_digest_change(tmp_path):
    doc = GROUP_PI_A + GROUP_PI_B + VALID
    files = {"a.xsd": XSD_BYTES, "b.xsd": XSD_BYTES + b"<!-- b -->\n"}
    scene, route_id = _baseline_route_id(
        tmp_path / "grp", document=doc, files=files, hints="document", group="g1"
    )
    _run_expect_unknown(
        tmp_path / "grp2", scene, route_id, "scoped-a", hints="document", group="g2"
    )
    changed = make_scene(
        tmp_path / "grp3",
        document=doc,
        files={"a.xsd": XSD_BYTES + b"<!-- changed -->\n", "b.xsd": files["b.xsd"]},
    )
    out_dir = scoped(tmp_path / "grp3", "scoped")
    config = make_config(
        changed,
        source_format=UBL_ID,
        target_format=XHTML_ID,
        hints="document",
        group="g1",
    )
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                changed,
                config,
                "run",
                route_id=route_id,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        )
    assert raised.value.fault.code == "route-unknown"


def test_real_worker_route_mismatch_after_base_change(tmp_path):
    scene, route_id = _baseline_route_id(tmp_path)
    out_dir = scoped(tmp_path, "scoped-real")
    (reply,) = run_operations(
        [
            make_operation(
                scene,
                make_config(
                    scene,
                    source_format=UBL_ID,
                    target_format=XHTML_ID,
                    document_base_uri="https://example.test/other/invoice.xml",
                ),
                "run",
                route_id=route_id,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        ]
    )
    assert reply.fault.code == "route-unknown"
    assert reply.fault.details["error"]["remediation"]["summary"]
    assert list(out_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("document", "files", "code"),
    [
        (
            f'<?xml-model href="missing.xsd" schematypens="{XSD_NS}"?>'.encode() + VALID,
            {},
            "association-resource-denied",
        ),
        (
            f'<?xml-model href="#types" schematypens="{XSD_NS}"?>'.encode() + VALID,
            {},
            "association-resource-unavailable",
        ),
        (
            b'<?xml-model href="hint.xsd" schematypens="urn:example:unknown"?>' + VALID,
            {},
            "association-language-unsupported",
        ),
        (
            b'<?xml-model href="unknown.xsd"?>' + VALID,
            {"unknown.xsd": b"<thing/>"},
            "association-language-ambiguous",
        ),
        (
            b'<?xml-model href="bad.xsd"?>' + VALID,
            {"bad.xsd": b"not xml at all"},
            "association-root-evidence-unavailable",
        ),
        (
            f'<?xml-model href="catalog:demo/resource/view@1" schematypens="{XSD_NS}"?>'.encode()
            + VALID,
            {},
            "association-href-unsupported-scheme",
        ),
    ],
)
def test_d5_association_codes_preserved_with_evidence(tmp_path, document, files, code):
    scene = make_scene(tmp_path, document=document, files=files)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, hints="document")
    with pytest.raises(ToolError) as raised:
        direct(make_operation(scene, config, "routes"))
    fault = raised.value.fault
    assert fault.code == code
    error = fault.details["error"]
    assert error["code"] == code
    assert error["remediation"]["summary"]
    assert error["association"] is not None
    assert error["report"] is not None


def test_d5_association_limit_code_preserved(tmp_path):
    document = b'<?xml-model href="hint.xsd"?>' * 1030 + VALID
    scene = make_scene(tmp_path, document=document)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, hints="document")
    with pytest.raises(ToolError) as raised:
        direct(make_operation(scene, config, "routes"))
    fault = raised.value.fault
    assert fault.code == "association-limit"
    error = fault.details["error"]
    assert error["budget"] == "max_candidate_pis"
    assert error["configured"] == 1024
    assert error["observed"] > 1024


def test_policy_denial_for_uncaptured_association_resource(tmp_path):
    document = f'<?xml-model href="secret.xsd" schematypens="{XSD_NS}"?>'.encode() + VALID
    scene = make_scene(tmp_path, document=document)
    (outside := tmp_path / "secret.xsd").write_bytes(XSD_BYTES)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, hints="document")
    with pytest.raises(ToolError) as raised:
        direct(make_operation(scene, config, "routes"))
    assert raised.value.fault.code == "association-resource-denied"
    assert raised.value.fault.details["error"]["remediation"]["summary"]
    assert outside.read_bytes() == XSD_BYTES


def test_direct_inspect_binary_fallback_and_malformed(tmp_path):
    binary_scene = make_scene(tmp_path / "bin", document=b"%PDF-1.7 fake")
    result = direct(
        make_operation(
            binary_scene,
            make_config(binary_scene, source_format=PDF_ID),
            "inspect",
        )
    )
    assert result["inspection"]["selected"]["candidate"]["format"]["catalog_id"] == PDF_ID

    plain_scene = make_scene(tmp_path / "plain", document=b"plain bytes")
    result = direct(make_operation(plain_scene, make_config(plain_scene), "inspect"))
    assert result["inspection"]["source"]["sha256"] == sha(b"plain bytes")

    declared_scene = make_scene(tmp_path / "decl", document=b"plain bytes")
    result = direct(
        make_operation(
            declared_scene,
            make_config(declared_scene, source_format=UBL_ID),
            "inspect",
        )
    )
    assert result["inspection"]["selected"]["candidate"]["format"]["catalog_id"] == UBL_ID

    broken_scene = make_scene(tmp_path / "broken", document=b"<invoice")
    with pytest.raises(ToolError) as raised:
        direct(make_operation(broken_scene, make_config(broken_scene), "inspect"))
    assert raised.value.fault.code == "invalid_xml"


def test_direct_source_selection_errors(tmp_path):
    ambiguous_extra = """
[formats.ublclone]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["invoice"]
"""
    ambiguous_scene = make_scene(
        tmp_path / "amb", files={"catalog.toml": manifest(extra=ambiguous_extra)}
    )
    config = make_config(ambiguous_scene, target_format=XHTML_ID)
    with pytest.raises(ToolError) as raised:
        direct(make_operation(ambiguous_scene, config, "routes"))
    assert raised.value.fault.code == "ambiguous-format"
    assert raised.value.fault.details["inspection"]["candidates"]

    other_scene = make_scene(tmp_path / "other", document=b"plain bytes")
    config = make_config(other_scene, target_format=XHTML_ID)
    with pytest.raises(ToolError) as raised:
        direct(make_operation(other_scene, config, "routes"))
    assert raised.value.fault.code == "format-not-detected"


def test_direct_missing_and_changed_inputs(tmp_path):
    scene = make_scene(tmp_path / "miss")
    config = make_config(scene, document="invoice.xml")
    object.__setattr__(config, "document", FileRef(path="absent.xml"))
    # Rebuild through validation so the missing reference is a clean not_found.
    config = PipelineConfig(
        document=FileRef(path="absent.xml"),
        document_digest=sha(VALID),
    )
    with pytest.raises(ToolError) as raised:
        direct(make_operation(scene, config, "inspect"))
    assert raised.value.fault.code == "not_found"

    config = PipelineConfig(
        document=FileRef(path="invoice.xml"),
        document_digest=sha(VALID),
        catalog_manifests=(FileRef(path="absent.toml"),),
    )
    with pytest.raises(ToolError) as raised:
        direct(make_operation(scene, config, "inspect"))
    assert raised.value.fault.code == "not_found"
    assert raised.value.fault.details["path"] == "absent.toml"

    tampered = make_scene(tmp_path / "tamper")
    (tampered.root / "catalog.toml").write_bytes(manifest(include_xhtml=False))
    with pytest.raises(ToolError) as raised:
        direct(make_operation(tampered, make_config(tampered), "inspect"))
    assert raised.value.fault.code == "source_changed"


def test_direct_capture_policy_error_mapping(tmp_path):
    scene = make_scene(tmp_path)
    capture = InputCapture(
        "workspace",
        1,
        scene.root,
        (*scene.capture.files, CaptureFile("../evil.xml", "a" * 64, 1)),
    )
    operation = make_operation(scene, make_config(scene), "inspect")
    operation = operation.model_copy(update={"capture": capture_to_wire(capture)})
    with pytest.raises(ToolError) as raised:
        direct(operation)
    assert raised.value.fault.code == "invalid_argument"
    assert raised.value.fault.details["code"] == "invalid_path"


def test_direct_compile_profile_with_additive_hints(tmp_path):
    scene = make_scene(tmp_path, document=MODEL_PI + VALID)
    config = make_config(scene, profile=PROFILE_ID, hints="additive")
    result = direct(make_operation(scene, config, "compile"))
    nodes = {n["id"] for n in result["plan"]["nodes"]}
    assert {"check-invoice", "association-0001"} <= nodes

    missing = make_config(scene, profile="catalog:demo/profile/absent@1")
    with pytest.raises(ToolError) as raised:
        direct(make_operation(scene, missing, "compile"))
    assert raised.value.fault.code == "invalid_argument"


def test_direct_forged_operation_is_revalidated(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    operation = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID),
        "run",
        transform_ids=(TO_XHTML_ID,),
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    forged = operation.model_copy(update={"outputs": ("../evil.xml",)})
    with pytest.raises(ValidationError):
        direct(forged)
    assert list(out_dir.iterdir()) == []


def test_capture_policy_maps_capture_relative_uris(tmp_path):
    scene = make_scene(
        tmp_path,
        files={
            "sub/doc.xml": VALID,
            "sub/hint.xsd": XSD_BYTES,
            "invoice.xml": VALID,
        },
    )
    policy = _CapturePolicy(scene.capture, Limits())
    data = policy.read("hint.xsd", base="https://example.test/sub/doc.xml", purpose="schema-hint")
    assert data.content == XSD_BYTES
    data = policy.read(str(scene.root / "sub" / "hint.xsd"), base=None, purpose="schema-hint")
    assert data.content == XSD_BYTES
    file_uri = (scene.root / "sub" / "hint.xsd").as_uri()
    data = policy.read(file_uri, base=None, purpose="schema-hint")
    assert data.content == XSD_BYTES
    data = policy.read("hint.xsd", base="/workspace/invoice.xml", purpose="schema-hint")
    assert data.content == XSD_BYTES
    with pytest.raises(InputPolicyError):
        policy.read("nope.xsd", base="https://example.test/sub/doc.xml", purpose="schema-hint")
    with pytest.raises(InputPolicyError):
        policy.read("/etc/passwd", base=None, purpose="schema-hint")


def test_to_fault_preserves_policy_and_generic_codes():
    policy_fault = _to_fault(InputPolicyError("quota_exceeded", "too much"), Limits())
    assert policy_fault.fault.code == "quota_exceeded"
    assert policy_fault.fault.details == {"code": "quota_exceeded"}
    missing = _to_fault(FileNotFoundError("gone.xml"), Limits())
    assert missing.fault.code == "not_found"
    denied = _to_fault(ResourcePolicyError("denied here"), Limits())
    assert denied.fault.code == "resource_denied"
    assert denied.fault.details["error"]["error_type"] == "ResourcePolicyError"
    generic = _to_fault(ValueError("broken pipeline value"), Limits())
    assert generic.fault.code == "operational-error"
    assert generic.fault.details["error"]["message"]
    truncated = _to_fault(
        InputPolicyError("quota_exceeded", "x" * 500),
        Limits(enforced=True, message_bytes=10),
    )
    assert len(truncated.fault.message.encode()) <= 10 + len("quota_exceeded: ")


def test_write_output_direct_shapes(tmp_path):
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
    from pyxsd.xdm import as_xdm

    out_dir = scoped(tmp_path)
    with _ScopedDirectory(str(out_dir)) as directory:
        binary_doc = PipelineDocument(
            as_xdm(b"%PDF-bytes"),
            FormatRef("application/pdf", representation="binary"),
            provenance=DocumentProvenance(SourceRef("in.xml", None, sha(VALID))),
        )
        ref = _write_output(binary_doc, "result.pdf", directory, Limits())
        assert (out_dir / "result.pdf").read_bytes() == b"%PDF-bytes"
        assert ref.media_type == "application/pdf"
        assert ref.digest == sha(b"%PDF-bytes")

        with pytest.raises(ToolError) as raised:
            _write_output(binary_doc, "../evil.pdf", directory, Limits())
        assert raised.value.fault.code == "invalid_argument"

        with pytest.raises(ToolError) as raised:
            _write_output(binary_doc, "result.pdf", directory, Limits())
        assert raised.value.fault.code == "invalid_argument"

        odd_doc = PipelineDocument(
            as_xdm(b"x"),
            FormatRef("text/plain", representation="xdm-map"),
            provenance=DocumentProvenance(SourceRef("in.xml", None, sha(VALID))),
        )
        with pytest.raises(ToolError) as raised:
            _write_output(odd_doc, "odd.txt", directory, Limits())
        assert raised.value.fault.code == "output-representation-unsupported"

        tiny = Limits(enforced=True, output_bytes=4, message_bytes=64)
        with pytest.raises(ToolError) as raised:
            _write_output(binary_doc, "tiny.pdf", directory, tiny)
        assert raised.value.fault.code == "limit_exceeded"
        assert not (out_dir / "tiny.pdf").exists()

        from pyxsd.xdm.nodes import XdmDocument

        xml_doc = PipelineDocument(
            (XdmDocument.parse(b'<html xmlns="http://www.w3.org/1999/xhtml">ok</html>'),),
            FormatRef("application/xhtml+xml", representation="xdm-document"),
            provenance=DocumentProvenance(SourceRef("in.xml", None, sha(VALID))),
        )
        xml_ref = _write_output(xml_doc, "view.xml", directory, Limits())
        assert xml_ref.media_type == "application/xhtml+xml"
        assert b"ok" in (out_dir / "view.xml").read_bytes()


def test_scoped_directory_rejects_missing_and_file_paths(tmp_path):
    with pytest.raises(ToolError) as raised:
        _ScopedDirectory(str(tmp_path / "missing"))
    assert raised.value.fault.code == "invalid_argument"
    file_path = tmp_path / "file"
    file_path.write_bytes(b"x")
    with pytest.raises(ToolError):
        _ScopedDirectory(str(file_path))


def test_direct_run_success_paths(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    routes = direct(
        make_operation(
            scene,
            make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
            "routes",
        )
    )["routes"]
    route_id = routes["available"][0]["id"]
    by_route = direct(
        make_operation(
            scene,
            make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
            "run",
            route_id=route_id,
            outputs=("route.xml",),
            output_directory=str(out_dir),
        )
    )
    assert by_route["outputs"][0]["name"] == "route.xml"
    by_chain = direct(
        make_operation(
            scene,
            make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
            "run",
            transform_ids=(TO_XHTML_ID,),
            outputs=("chain.xml",),
            output_directory=str(out_dir),
        )
    )
    assert by_chain["outputs"][0]["digest"] == by_route["outputs"][0]["digest"]
    assert sorted(p.name for p in out_dir.iterdir()) == ["chain.xml", "route.xml"]


def test_direct_run_invalid_validity_writes_nothing(tmp_path):
    scene = make_scene(tmp_path, document=INVALID_AMOUNT)
    out_dir = scoped(tmp_path)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, profile=PROFILE_ID)
    routes = direct(make_operation(scene, config, "routes"))["routes"]
    result = direct(
        make_operation(
            scene,
            config,
            "run",
            route_id=routes["available"][0]["id"],
            outputs=("result.xml",),
            output_directory=str(out_dir),
        )
    )
    assert result["result"]["validity"] == "invalid"
    assert result["outputs"] == []
    assert list(out_dir.iterdir()) == []


def test_direct_chain_precheck_mismatch_and_unknown(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    mismatch = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID, target_format=PDF_ID),
        "run",
        transform_ids=(TO_XHTML_ID,),
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        direct(mismatch)
    assert raised.value.fault.code == "output-mismatch"
    unknown = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID, target_format=XHTML_ID),
        "run",
        transform_ids=("catalog:demo/transform/absent@1",),
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        direct(unknown)
    assert raised.value.fault.code == "transform-chain-invalid"
    assert list(out_dir.iterdir()) == []


def test_direct_chain_without_target_skips_precheck(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    result = direct(
        make_operation(
            scene,
            make_config(scene, source_format=UBL_ID),
            "run",
            transform_ids=(TO_XHTML_ID,),
            outputs=("chain.xml",),
            output_directory=str(out_dir),
        )
    )
    assert result["outputs"][0]["name"] == "chain.xml"


def test_direct_routes_selects_unambiguous_source(tmp_path):
    scene = make_scene(tmp_path)
    result = direct(make_operation(scene, make_config(scene, target_format=XHTML_ID), "routes"))
    assert result["routes"]["available"][0]["steps"][0]["transform_id"] == TO_XHTML_ID


def test_direct_missing_format_and_digest_mismatch(tmp_path):
    scene = make_scene(tmp_path)
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                make_config(scene, source_format="catalog:demo/format/absent@1"),
                "inspect",
            )
        )
    assert raised.value.fault.code == "invalid_argument"
    with pytest.raises(ToolError) as raised:
        direct(make_operation(scene, make_config(scene, digest=sha(b"other")), "inspect"))
    assert raised.value.fault.code == "source_changed"


def test_direct_compile_rejects_absolute_catalog_resource_path(tmp_path, monkeypatch):
    outside = tmp_path / "outside.xsd"
    outside.write_bytes(XSD_BYTES)
    evil = manifest().replace(b'path = "invoice.xsd"', f'path = "{outside}"'.encode())
    assert evil != manifest()
    scene = make_scene(tmp_path / "scene", files={"catalog.toml": evil})
    opened = []
    real_open = Path.open

    def spy(self, *args, **kwargs):
        if str(self) == str(outside):
            opened.append(str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    config = make_config(scene, profile=PROFILE_ID)
    with pytest.raises(ToolError) as raised:
        direct(make_operation(scene, config, "compile"))
    fault = raised.value.fault
    assert fault.code == "invalid_argument"
    assert "relative to the manifest" in fault.message
    assert fault.details == {
        "code": "catalog-path-absolute",
        "record": "catalog:demo/resource/schema@1",
    }
    assert opened == []

    # The relative-path control compiles normally.
    monkeypatch.undo()
    good = make_scene(tmp_path / "good")
    result = direct(make_operation(good, make_config(good, profile=PROFILE_ID), "compile"))
    assert {n["id"] for n in result["plan"]["nodes"]} == {"check-invoice"}


def test_direct_compile_profile_only(tmp_path):
    scene = make_scene(tmp_path)
    result = direct(make_operation(scene, make_config(scene, profile=PROFILE_ID), "compile"))
    assert {n["id"] for n in result["plan"]["nodes"]} == {"check-invoice"}


def test_scoped_directory_rejects_empty_dot_and_relative(tmp_path):
    for bad in ("", ".", "..", "relative/scoped", "/tmp/../evil"):
        with pytest.raises(ToolError) as raised:
            _ScopedDirectory(bad)
        assert raised.value.fault.code == "invalid_argument"


def test_forged_empty_output_directory_is_revalidated(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    operation = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID),
        "run",
        transform_ids=(TO_XHTML_ID,),
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    forged = operation.model_copy(update={"output_directory": ""})
    with pytest.raises(ValidationError):
        direct(forged)
    assert list(out_dir.iterdir()) == []


def test_write_output_never_delegates_to_pathname_sink(tmp_path, monkeypatch):
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.sinks import BinaryFileSink, XmlFileSink
    from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
    from pyxsd.xdm import as_xdm
    from pyxsd.xdm.nodes import XdmDocument

    def forbidden(self, *args, **kwargs):
        raise AssertionError("pathname sink reopen used")

    monkeypatch.setattr(XmlFileSink, "write", forbidden)
    monkeypatch.setattr(BinaryFileSink, "write", forbidden)
    out_dir = scoped(tmp_path)
    provenance = DocumentProvenance(SourceRef("in.xml", None, sha(VALID)))
    xml_doc = PipelineDocument(
        (XdmDocument.parse(b'<html xmlns="http://www.w3.org/1999/xhtml">ok</html>'),),
        FormatRef("application/xhtml+xml", representation="xdm-document"),
        provenance=provenance,
    )
    with _ScopedDirectory(str(out_dir)) as directory:
        xml_ref = _write_output(xml_doc, "view.xml", directory, Limits())
        binary_doc = PipelineDocument(
            as_xdm(b"%PDF-bytes"),
            FormatRef("application/pdf", representation="binary"),
            provenance=provenance,
        )
        binary_ref = _write_output(binary_doc, "view.pdf", directory, Limits())
    assert xml_ref.digest == sha((out_dir / "view.xml").read_bytes())
    assert binary_ref.digest == sha(b"%PDF-bytes")
    assert (out_dir / "view.pdf").read_bytes() == b"%PDF-bytes"


def test_write_output_rejects_bad_shapes_without_creating(tmp_path):
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.errors import AdapterExecutionError
    from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
    from pyxsd.xdm import as_xdm
    from pyxsd.xdm.nodes import XdmDocument
    from pyxsd.xdm.values import XdmAtomic

    def binary(lexical):
        return XdmAtomic(lexical, "{http://www.w3.org/2001/XMLSchema}base64Binary")

    provenance = DocumentProvenance(SourceRef("in.xml", None, sha(VALID)))
    binary_fmt = FormatRef("application/pdf", representation="binary")
    xml_fmt = FormatRef("application/xhtml+xml", representation="xdm-document")
    binary_cases = [
        (),
        (binary("AA=="), binary("AA==")),
        (XdmDocument.parse(b"<root/>"),),
        (XdmAtomic.string("AA=="),),
        (binary("not base64"),),
        (binary("AB=="),),
        (binary(" \n\t"),),
    ]
    parsed = XdmDocument.parse(b"<root><child>text</child></root>")
    xml_cases = [
        PipelineDocument(
            (parsed.root_element.children[0].children[0],), xml_fmt, provenance=provenance
        ),
        PipelineDocument(as_xdm(b"data"), xml_fmt, provenance=provenance),
    ]
    from pyxsd.xslt.runtime.builder import ResultBuilder

    for roots in (0, 2):
        builder = ResultBuilder.temporary()
        for _ in range(roots):
            builder.element("root")
            builder.end_element()
        xml_cases.append(PipelineDocument((builder.root,), xml_fmt, provenance=provenance))
    out_dir = scoped(tmp_path)
    with _ScopedDirectory(str(out_dir)) as directory:
        for index, items in enumerate(binary_cases):
            document = PipelineDocument(items, binary_fmt, provenance=provenance)
            with pytest.raises(AdapterExecutionError) as caught:
                _write_output(document, f"bad-{index}.pdf", directory, Limits())
            assert caught.value.reason == "shape"
            assert not (out_dir / f"bad-{index}.pdf").exists()
        for index, document in enumerate(xml_cases):
            with pytest.raises(AdapterExecutionError) as caught:
                _write_output(document, f"bad-{index}.xml", directory, Limits())
            assert caught.value.reason == "shape"
            assert not (out_dir / f"bad-{index}.xml").exists()
        element_doc = PipelineDocument((parsed.root_element,), xml_fmt, provenance=provenance)
        ref = _write_output(element_doc, "element.xml", directory, Limits())
        assert b"<root>" in (out_dir / "element.xml").read_bytes()
        assert ref.size > 0


def test_allow_document_catalogs_flip_mismatches_route(tmp_path):
    document = b'<?oasis-xml-catalog catalog="doc-catalog.xml"?>' + MODEL_PI + VALID
    catalog_file = (
        b'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
        b'<uri name="/workspace/hint.xsd" uri="mapped.xsd"/></catalog>'
    )
    files = {
        "doc-catalog.xml": catalog_file,
        "mapped.xsd": XSD_BYTES + b"<!-- mapped -->\n",
    }
    scene = make_scene(tmp_path, document=document, files=files)
    allowed = make_config(
        scene,
        source_format=UBL_ID,
        target_format=XHTML_ID,
        hints="document",
        allow_document_catalogs=True,
    )
    denied = make_config(
        scene,
        source_format=UBL_ID,
        target_format=XHTML_ID,
        hints="document",
        allow_document_catalogs=False,
    )
    allowed_id = direct(make_operation(scene, allowed, "routes"))["routes"]["available"][0]["id"]
    denied_id = direct(make_operation(scene, denied, "routes"))["routes"]["available"][0]["id"]
    assert allowed_id != denied_id
    out_dir = scoped(tmp_path)
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                denied,
                "run",
                route_id=allowed_id,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        )
    assert raised.value.fault.code == "route-unknown"
    assert raised.value.fault.details["error"]["remediation"]["summary"]
    assert list(out_dir.iterdir()) == []


def test_direct_enforced_limits_surface_bounds(tmp_path):
    scene = make_scene(tmp_path, document=MODEL_PI + VALID)
    limits = Limits(enforced=True, message_bytes=8192, page_items=50)
    result = direct(make_operation(scene, make_config(scene), "inspect"), limits=limits)
    assert result["inspection"]["source"]["source_id"] == "invoice.xml"
    result = direct(make_operation(scene, make_config(scene), "inspect"))
    assert result["inspection"]["associations"]["total_associations"] == 1


# ---------------------------------------------------------------------------
# Raw XHTML resource-package intake
# ---------------------------------------------------------------------------

XHTML_PACKAGE_ID = "catalog:demo/format/xhtml-package@1"
DATA_PACKAGE_ID = "catalog:demo/format/data-package@1"
PACKAGE_XHTML = b"""<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Guide</title>
<link rel="stylesheet" type="text/css" href="styles/site.css"/>
</head><body><article><p>Guide</p><img src="assets/images/figure.svg" alt=""/></article></body></html>"""
STYLESHEET_LINK = b'<link rel="stylesheet" type="text/css" href="styles/site.css"/>'
ALTERNATE_LINK = b'<link rel="alternate stylesheet" type="text/css" href="styles/print.css"/>'
SITE_CSS = (
    b"@page { size: 8cm 8cm; }\narticle { background-image: url('../assets/images/figure.svg'); }\n"
)
PRINT_CSS = b"@page { margin: 4mm; }\n"
FIGURE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><rect width="8" height="8"/></svg>'
)
PACKAGE_MEMBERS = ("guide.xhtml", "styles/site.css", "assets/images/figure.svg")
PACKAGE_FORMAT = FormatRef(
    "application/vnd.pyxsd.xhtml-package",
    catalog_id=XHTML_PACKAGE_ID,
    representation="resource-package",
)


def package_manifest(members, *, extra=""):
    declared = ", ".join(f'"{member}"' for member in members)
    return (
        '\ncatalog_version = 1\nmanifest_id = "mcp/test_pipeline_worker/2"\n'
        'namespace = "demo"\n'
        'manifest_revision = "1"\n\n'
        "[formats.xhtml-package]\n"
        'revision = "1"\n'
        'representation = "resource-package"\n'
        'media_type = "application/vnd.pyxsd.xhtml-package"\n'
        f"package_members = [{declared}]\n" + extra
    ).encode()


def package_scene(
    tmp_path,
    *,
    name="capture",
    document="docs/guide.xhtml",
    xhtml=PACKAGE_XHTML,
    members=PACKAGE_MEMBERS,
    files=None,
    extra="",
    source_format=XHTML_PACKAGE_ID,
    **config_fields,
):
    """A capture holding one raw package beside the workspace catalog.

    The document sits in ``docs/`` so its members are nested below that
    directory. A ``None`` file content leaves the member absent.
    """
    contents = {
        "catalog.toml": package_manifest(members, extra=extra),
        document: xhtml,
        "docs/styles/site.css": SITE_CSS,
        "docs/assets/images/figure.svg": FIGURE_SVG,
    }
    contents.update(files or {})
    contents = {path: data for path, data in contents.items() if data is not None}
    scene = make_scene(
        tmp_path,
        name=name,
        files=contents,
        drop=("invoice.xml", "invoice.xsd", "view.xsl", "hint.xsd"),
    )
    config = make_config(scene, document=document, source_format=source_format, **config_fields)
    return scene, config


def build_package(tmp_path, **kwargs):
    """Build the worker scene for one captured package."""
    scene, config = package_scene(tmp_path, **kwargs)
    built = _build_scene(make_operation(scene, config, "inspect"), Limits(enforced=True, workers=1))
    return built, scene, config


def package_members_of(scene):
    return {member.uri: member.read_bytes() for member in scene.document.resources.resources}


def test_xhtml_package_intake_composes_one_coherent_package(tmp_path):
    built, _scene, _config = build_package(tmp_path)
    assert built.intake_error is None
    package = built.document
    # The retained tree and the primary bytes agree, and the primary member
    # is the fixed serialization rather than the raw captured file.
    inspection = inspect_xhtml_package(package)
    assert inspection.member_path == "guide.xhtml"
    assert inspection.primary_bytes.startswith(b"\xef\xbb\xbf<!DOCTYPE html>")
    assert inspection.primary_bytes != PACKAGE_XHTML
    assert package_members_of(built) == {
        "guide.xhtml": inspection.primary_bytes,
        "styles/site.css": SITE_CSS,
        "assets/images/figure.svg": FIGURE_SVG,
    }
    assert package.format == PACKAGE_FORMAT
    # The logical base is the reserved default under the declared member; the
    # workspace pseudo-path survives only as the parent provenance.
    source = package.provenance.source
    assert source.base_uri == "https://pyxsd.invalid/guide.xhtml"
    assert source.source_id == "https://pyxsd.invalid/guide.xhtml"
    assert source.sha256 == sha(inspection.primary_bytes)
    (parent,) = package.provenance.parents
    assert parent.source == SourceRef(
        "docs/guide.xhtml", "/workspace/docs/guide.xhtml", sha(PACKAGE_XHTML)
    )
    assert parent.parents == ()


def test_xhtml_package_intake_preserves_an_explicit_absolute_base(tmp_path):
    built, _scene, _config = build_package(
        tmp_path, document_base_uri="https://docs.example/guide.xhtml"
    )
    assert built.intake_error is None
    assert inspect_xhtml_package(built.document).base_uri == "https://docs.example/guide.xhtml"
    # An explicit default port is an absolute base that stays the package's.
    built, _scene, _config = build_package(
        tmp_path, name="explicit-port", document_base_uri="https://docs.example:443/guide.xhtml"
    )
    assert built.intake_error is None
    assert inspect_xhtml_package(built.document).base_uri == "https://docs.example:443/guide.xhtml"
    # A base that is not absolute is never the package's logical base.
    built, _scene, _config = build_package(
        tmp_path, name="relative", document_base_uri="/workspace/docs/guide.xhtml"
    )
    assert built.intake_error is None
    assert inspect_xhtml_package(built.document).base_uri == "https://pyxsd.invalid/guide.xhtml"


def test_xhtml_package_intake_defers_a_malformed_explicit_base_port(tmp_path):
    # A malformed explicit base must still reach composition, whose located
    # error is deferred to execution instead of failing scene construction.
    external = (
        b'<link rel="stylesheet" type="text/css" href="https://other.example/styles/site.css"/>'
    )
    built, _scene, _config = build_package(
        tmp_path,
        xhtml=PACKAGE_XHTML.replace(STYLESHEET_LINK, STYLESHEET_LINK + b"\n" + external),
        document_base_uri="https://docs.example:bad/guide.xhtml",
    )
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert "XHTML package for document 'docs/guide.xhtml' could not be composed" in str(error)
    assert "invalid document base URI" in str(error)
    assert error.fault.details["member_path"] == "guide.xhtml"


@pytest.mark.parametrize("location", ["base", "stylesheet"])
def test_xhtml_package_intake_defers_malformed_ipv6(tmp_path, location):
    if location == "base":
        invalid_uri = "https://[broken/guide.xhtml"
        xhtml = PACKAGE_XHTML
        options = {"document_base_uri": invalid_uri}
    else:
        invalid_uri = "https://[broken/styles/site.css"
        xhtml = PACKAGE_XHTML.replace(b'href="styles/site.css"', f'href="{invalid_uri}"'.encode())
        options = {}
    built, scene, config = build_package(
        tmp_path,
        xhtml=xhtml,
        extra='\n[formats.pdf]\nrevision = "1"\nrepresentation = "binary"\nmedia_type = "application/pdf"\n',
        target_format=PDF_ID,
        **options,
    )
    assert package_members_of(built)["guide.xhtml"] == xhtml
    for action in ("inspect", "routes"):
        assert direct(make_operation(scene, config, action))["action"] == action
    output = scoped(tmp_path)
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                config,
                "run",
                route_id="route-" + "a" * 64,
                outputs=("guide.pdf",),
                output_directory=str(output),
            )
        )
    fault = raised.value.fault
    assert fault.code == "invalid_package"
    assert fault.details["document"] == "docs/guide.xhtml"
    assert fault.details["member_path"] == "guide.xhtml"
    assert fault.details["base_uri" if location == "base" else "stylesheet"] == invalid_uri
    assert list(output.iterdir()) == []


def test_xhtml_package_intake_rejects_an_explicit_base_for_another_member(tmp_path):
    built, _scene, _config = build_package(
        tmp_path, document_base_uri="https://docs.example/docs/guide.xhtml"
    )
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert "could not be composed" in str(error)
    assert "supply an absolute URI for the member" in str(error)
    assert error.fault.details["member_path"] == "guide.xhtml"


NO_STYLESHEET_LINK = PACKAGE_XHTML.replace(STYLESHEET_LINK, b"")


@pytest.mark.parametrize(
    ("xhtml", "files", "fragment", "captured", "stylesheets"),
    [
        (
            PACKAGE_XHTML,
            {"docs/styles/site.css": None},
            "links stylesheet 'styles/site.css' but no captured package member "
            "has that path; add the stylesheet beside the document and declare it "
            "in the format's package_members",
            ["guide.xhtml", "assets/images/figure.svg"],
            ["styles/site.css"],
        ),
        (
            NO_STYLESHEET_LINK,
            {},
            "links no stylesheet; link the package stylesheet from the document head",
            list(PACKAGE_MEMBERS),
            [],
        ),
        (
            b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Guide</p></body></html>',
            {},
            "links no stylesheet; link the package stylesheet from the document head",
            list(PACKAGE_MEMBERS),
            [],
        ),
    ],
    ids=["absent-stylesheet", "no-stylesheet-link", "no-head"],
)
def test_xhtml_package_intake_defers_a_missing_stylesheet_error_to_the_run(
    tmp_path, xhtml, files, fragment, captured, stylesheets
):
    built, scene, config = build_package(tmp_path, xhtml=xhtml, files=files, target_format=PDF_ID)
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert f"document 'docs/guide.xhtml' {fragment}" in str(error)
    assert error.fault.details == {
        "document": "docs/guide.xhtml",
        "format": XHTML_PACKAGE_ID,
        "members": captured,
        "stylesheets": stylesheets,
    }
    # The incomplete package keeps its raw tree for inspection and route
    # listing; nothing is guessed or composed.
    assert package_members_of(built)["guide.xhtml"] == xhtml
    assert direct(make_operation(scene, config, "inspect"))["action"] == "inspect"
    # Executing it fails with the located error and writes nothing.
    output = scoped(tmp_path)
    run = make_operation(
        scene,
        config,
        "run",
        route_id="route-" + "a" * 64,
        outputs=("guide.pdf",),
        output_directory=str(output),
    )
    with pytest.raises(ToolError) as raised:
        direct(run)
    assert raised.value.fault.code == "invalid_package"
    assert raised.value.fault.message == error.fault.message
    assert list(output.iterdir()) == []


def test_xhtml_package_intake_reports_ambiguous_linked_stylesheets(tmp_path):
    xhtml = PACKAGE_XHTML.replace(
        STYLESHEET_LINK,
        b'<link rel="stylesheet" type="text/css" href="styles/print.css"/>\n' + STYLESHEET_LINK,
    )
    built, _scene, _config = build_package(
        tmp_path,
        xhtml=xhtml,
        files={"docs/styles/print.css": PRINT_CSS},
        members=("guide.xhtml", "styles/site.css", "styles/print.css", "assets/images/figure.svg"),
    )
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert (
        "document 'docs/guide.xhtml' links 2 package stylesheets: 'styles/print.css', "
        "'styles/site.css'; link exactly one stylesheet"
    ) in str(error)
    assert error.fault.details["stylesheets"] == ["styles/print.css", "styles/site.css"]


def test_xhtml_package_intake_keeps_an_alternate_stylesheet_as_an_asset(tmp_path):
    built, _scene, _config = build_package(
        tmp_path,
        xhtml=PACKAGE_XHTML.replace(STYLESHEET_LINK, ALTERNATE_LINK + b"\n" + STYLESHEET_LINK),
        files={"docs/styles/print.css": PRINT_CSS},
        members=("guide.xhtml", "styles/site.css", "styles/print.css", "assets/images/figure.svg"),
    )
    assert built.intake_error is None
    inspection = inspect_xhtml_package(built.document)
    assert [(reference.href, reference.member_path) for reference in inspection.references] == [
        ("styles/print.css", "styles/print.css"),
        ("styles/site.css", "styles/site.css"),
        ("assets/images/figure.svg", "assets/images/figure.svg"),
        ("../assets/images/figure.svg", "assets/images/figure.svg"),
    ]
    assert b'rel="alternate stylesheet"' in inspection.primary_bytes
    assert package_members_of(built)["styles/print.css"] == PRINT_CSS


def test_xhtml_package_intake_never_adopts_an_external_stylesheet(tmp_path):
    # A cross-origin stylesheet link is preserved as a document reference,
    # never treated as a captured member.
    external = b'<link rel="stylesheet" type="text/css" href="https://styles.example/site.css"/>'
    built, _scene, _config = build_package(
        tmp_path, xhtml=PACKAGE_XHTML.replace(STYLESHEET_LINK, STYLESHEET_LINK + b"\n" + external)
    )
    assert built.intake_error is None
    assert (
        b'href="https://styles.example/site.css"'
        in inspect_xhtml_package(built.document).primary_bytes
    )


def test_xhtml_package_intake_resolves_a_query_stylesheet_by_path(tmp_path):
    # Package inspection matches members by path, ignoring the query, so a
    # query-bearing link names the captured stylesheet.
    query = PACKAGE_XHTML.replace(b'href="styles/site.css"', b'href="styles/site.css?v=2"')
    built, _scene, _config = build_package(tmp_path, xhtml=query)
    assert built.intake_error is None
    assert b'href="styles/site.css?v=2"' in inspect_xhtml_package(built.document).primary_bytes


@pytest.mark.parametrize(
    ("href", "canonical_path"),
    [
        ("STYLES/stra%C3%9Fe.css", "styles/strasse.css"),
        ("styles/%EF%BD%93ite.css", "styles/site.css"),
    ],
    ids=["casefold", "compatibility"],
)
def test_xhtml_package_intake_uses_the_canonical_stylesheet(tmp_path, href, canonical_path):
    # Two names for the same captured member still select exactly one stylesheet.
    link = f'<link rel="stylesheet" href="{href}"/>'.encode()
    xml = PACKAGE_XHTML.replace(STYLESHEET_LINK, link).replace(
        b"</head>", f'<link rel="stylesheet" href="{href}?v=2"/></head>'.encode()
    )
    built, _, _ = build_package(
        tmp_path,
        xhtml=xml,
        members=("guide.xhtml", canonical_path, "assets/images/figure.svg"),
        files={f"docs/{canonical_path}": SITE_CSS},
    )
    assert built.intake_error is None
    snapshot = inspect_xhtml_package(built.document)
    assert list(package_members_of(built)) == [
        "guide.xhtml",
        canonical_path,
        "assets/images/figure.svg",
    ]
    assert snapshot.primary_bytes.count(b'rel="stylesheet"') == 1
    assert f'href="{href}"'.encode() in snapshot.primary_bytes


@pytest.mark.parametrize("href", [b"%EF%BC%8Fstyles/site.css", b"styles/%ff.css"])
def test_xhtml_package_intake_does_not_match_an_unsafe_stylesheet(tmp_path, href):
    xml = PACKAGE_XHTML.replace(b"styles/site.css", href)
    built, _, _ = build_package(tmp_path, xhtml=xml)
    assert built.intake_error.fault.code == "invalid_package"
    assert "no captured package member" in str(built.intake_error)


def test_xhtml_package_intake_matches_persistent_head_stylesheet_by_link(tmp_path):
    # A shared href on an alternate link or an unrelated rel="alternate"
    # element must not hide the persistent head stylesheet.
    shared_alternate = PACKAGE_XHTML.replace(
        STYLESHEET_LINK,
        b'<link rel="alternate" type="text/css" href="styles/site.css"/>\n' + STYLESHEET_LINK,
    )
    built, _scene, _config = build_package(tmp_path, xhtml=shared_alternate)
    assert built.intake_error is None
    primary = inspect_xhtml_package(built.document).primary_bytes
    assert primary.count(b'href="styles/site.css"') == 2
    anchor = b'<a rel="alternate" href="styles/site.css">alt</a>'
    built, _scene, _config = build_package(
        tmp_path,
        name="anchor",
        xhtml=PACKAGE_XHTML.replace(b"</article>", anchor + b"</article>"),
    )
    assert built.intake_error is None
    assert inspect_xhtml_package(built.document).primary_bytes.count(b'href="styles/site.css"') == 2


def test_xhtml_package_intake_ignores_stylesheet_links_outside_head(tmp_path):
    # Composition only matches direct head children, so a body stylesheet
    # link is not the package stylesheet.
    body_link = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Guide</title></head>'
        b"<body>" + STYLESHEET_LINK + b"<p>Guide</p></body></html>"
    )
    built, _scene, _config = build_package(tmp_path, xhtml=body_link)
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert "links no stylesheet; link the package stylesheet from the document head" in str(error)


def test_xhtml_package_intake_accepts_repeated_links_to_one_stylesheet(tmp_path):
    link = b'<link rel="stylesheet" type="text/css" href="styles/site.css"/>'
    built, _scene, _config = build_package(
        tmp_path, xhtml=PACKAGE_XHTML.replace(b"</head>", link + b"</head>")
    )
    assert built.intake_error is None
    primary = inspect_xhtml_package(built.document).primary_bytes
    assert primary.count(b'href="styles/site.css"') == 1


def test_xhtml_package_intake_rejects_a_malformed_stylesheet_origin(tmp_path):
    malformed = PACKAGE_XHTML.replace(
        b'href="styles/site.css"', b'href="https://pyxsd.invalid:bad/styles/site.css"'
    )
    built, _scene, _config = build_package(tmp_path, xhtml=malformed)
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert (
        "links stylesheet 'https://pyxsd.invalid:bad/styles/site.css' "
        "but no captured package member has that path"
    ) in str(error)


def test_xhtml_package_intake_does_not_adopt_the_primary_as_its_stylesheet(tmp_path):
    linked_primary = PACKAGE_XHTML.replace(b'href="styles/site.css"', b'href="guide.xhtml"')
    built, _scene, _config = build_package(tmp_path, xhtml=linked_primary)
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert "links stylesheet 'guide.xhtml' but no captured package member has that path" in str(
        error
    )


def test_xhtml_package_format_with_non_xhtml_root_is_not_normalized(tmp_path):
    # The declared format contract matches, but the tree is not XHTML, so the
    # package keeps its raw tree and bytes.
    raw = b"<data><item>1</item></data>"
    built, _scene, _config = build_package(tmp_path, xhtml=raw, members=("guide.xhtml",))
    assert built.intake_error is None
    assert package_members_of(built) == {"guide.xhtml": raw}
    assert built.document.provenance == DocumentProvenance(
        SourceRef("docs/guide.xhtml", "/workspace/docs/guide.xhtml", sha(raw))
    )


def test_xhtml_package_intake_requires_a_declared_primary_member(tmp_path):
    built, _scene, _config = build_package(tmp_path, members=("styles/site.css",))
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert (
        "document 'docs/guide.xhtml' is not a declared member of its package format; "
        "declare 'guide.xhtml' in package_members"
    ) in str(error)


def test_xhtml_package_intake_skips_members_the_capture_lacks(tmp_path):
    built, _scene, _config = build_package(tmp_path, members=(*PACKAGE_MEMBERS, "assets/logo.svg"))
    assert built.intake_error is None
    assert list(package_members_of(built)) == list(PACKAGE_MEMBERS)


def test_xhtml_package_intake_reports_why_composition_failed(tmp_path):
    # The persistent stylesheet is valid, but another head stylesheet escapes
    # the package root, which composition refuses.
    unsafe = b'<link rel="stylesheet" type="text/css" href="../../outside.css"/>'
    built, _scene, _config = build_package(
        tmp_path, xhtml=PACKAGE_XHTML.replace(b"</head>", unsafe + b"</head>")
    )
    error = built.intake_error
    assert error is not None and error.fault.code == "invalid_package"
    assert "XHTML package for document 'docs/guide.xhtml' could not be composed" in str(error)
    assert "escapes the package root" in str(error)


def test_non_xhtml_resource_package_keeps_its_raw_tree_and_members(tmp_path):
    extra = (
        "[formats.data-package]\n"
        'revision = "1"\n'
        'representation = "xdm-document"\n'
        'media_type = "application/xml"\n'
        'root_local_names = ["data"]\n'
        'package_members = ["style.css"]\n'
    )
    raw = b"<data><item>1</item></data>"
    for base in (None, "https://docs.example/input.xml"):
        built, _scene, _config = build_package(
            tmp_path,
            name="capture" if base is None else "explicit",
            document="input.xml",
            xhtml=raw,
            members=("style.css",),
            files={
                "style.css": b"body { color: teal }",
                "docs/styles/site.css": None,
                "docs/assets/images/figure.svg": None,
            },
            extra=extra,
            source_format=DATA_PACKAGE_ID,
            document_base_uri=base,
        )
        assert built.intake_error is None
        document = built.document
        assert document.provenance == DocumentProvenance(
            SourceRef("input.xml", base or "/workspace/input.xml", sha(raw))
        )
        assert package_members_of(built) == {"style.css": b"body { color: teal }"}
        assert document.xdm[0].root_element.string_value == "1"


@pytest.mark.parametrize(
    ("media_type", "representation"),
    [
        ("text/html", "resource-package"),
        ("application/vnd.pyxsd.xhtml-package", "xdm-document"),
    ],
    ids=["other-media-type", "other-representation"],
)
def test_non_xhtml_package_format_with_xhtml_primary_is_not_normalized(
    tmp_path, media_type, representation
):
    # Only the declared XHTML-package format contract is normalized: another
    # resource-package format keeps its XHTML primary bytes and provenance.
    extra = (
        "[formats.article-package]\n"
        'revision = "1"\n'
        f'representation = "{representation}"\n'
        f'media_type = "{media_type}"\n'
        'package_members = ["guide.xhtml", "styles/site.css"]\n'
    )
    built, _scene, _config = build_package(
        tmp_path,
        members=("guide.xhtml", "styles/site.css"),
        extra=extra,
        source_format="catalog:demo/format/article-package@1",
    )
    assert built.intake_error is None
    assert package_members_of(built) == {
        "guide.xhtml": PACKAGE_XHTML,
        "styles/site.css": SITE_CSS,
    }
    assert built.document.provenance == DocumentProvenance(
        SourceRef("docs/guide.xhtml", "/workspace/docs/guide.xhtml", sha(PACKAGE_XHTML))
    )
    assert built.document.format == FormatRef(
        media_type,
        catalog_id="catalog:demo/format/article-package@1",
        representation=representation,
    )


def test_real_worker_blocked_chain_reports_core_setup(tmp_path, monkeypatch):
    base = manifest()
    old = (
        b'[transforms.to-xhtml]\nrevision = "1"\ninput = "format/ubl@1"\n'
        b'output = "format/xhtml@1"\nprovider = "catalog:pyxsd/provider/xslt@1"\n'
        b'capability = "transform.xslt"\nsettings = { stylesheet = "resource/view@1" }'
    )
    new = (
        old + b'\nmodes = [{ transport = "in-process", '
        b'requirements = ["requirement/missing-service@1"] }]'
    )
    extra = """
[requirements.missing-service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "PYXSD_TEST_MISSING_SERVICE" }
setup = { summary = "Configure the missing service." }
"""
    custom = manifest(extra=extra).replace(old, new)
    assert custom != base
    monkeypatch.delenv("PYXSD_TEST_MISSING_SERVICE", raising=False)
    scene = make_scene(tmp_path, files={"catalog.toml": custom})
    out_dir = scoped(tmp_path)
    operation = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID),
        "run",
        transform_ids=(TO_XHTML_ID,),
        outputs=("chain.xml",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        direct(operation)
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert setup["formula"] == f"transform-chain:{TO_XHTML_ID}"
    assert setup["providers"][0]["state"] == "available"
    assert setup["modes"][0]["state"] == "blocked"
    assert setup["modes"][0]["requirement_ids"] == ["catalog:demo/requirement/missing-service@1"]
    assert setup["candidates"][0]["requirement_id"] == (
        "catalog:demo/requirement/missing-service@1"
    )
    assert setup["candidates"][0]["state"] == "missing"
    assert setup["candidates"][0]["transform_id"] == TO_XHTML_ID
    assert setup["candidates"][0]["transport"] == "in-process"
    assert any(
        "Configure the missing service." in item["command"]
        for item in setup["routes"][0]["instructions"]
    )
    assert setup["routes"][0]["steps"][0]["transform_id"] == TO_XHTML_ID
    assert list(out_dir.iterdir()) == []


def test_real_worker_blocked_provider_chain_reports_route_setup(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    operation = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID),
        "run",
        transform_ids=(TO_PDF_ID,),
        outputs=("result.pdf",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        direct(operation)
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert setup["formula"] == f"transform-chain:{TO_PDF_ID}"
    assert setup["providers"][0]["provider_id"] == "catalog:demo/provider/main@1"
    assert setup["providers"][0]["state"] == "missing"
    assert setup["routes"][0]["state"] == "blocked"
    assert list(out_dir.iterdir()) == []


def test_route_setup_alignment_uses_candidate_remediation_for_unmatched_chains():
    from types import SimpleNamespace

    from pyxsd.catalog.preflight import SetupReport
    from pyxsd.mcp.pipeline_worker import _align_setup_routes
    from pyxsd.pipeline.routes import RouteSet

    def candidate(route_id, status, remediation=(), *, eligibility="eligible", structural=()):
        step = SimpleNamespace(
            transform_id=TO_XHTML_ID,
            requirement_ids=(),
            input_format=SimpleNamespace(catalog_id=UBL_ID, media_type="application/xml"),
            output_format=SimpleNamespace(catalog_id=XHTML_ID, media_type="application/xhtml+xml"),
        )
        return SimpleNamespace(
            id=route_id,
            status=status,
            steps=(step,),
            step_transports=("in-process",),
            remediation=remediation,
            eligibility=eligibility,
            structural_remediation=structural,
        )

    report = SetupReport("catalog:demo/formula/test@1", None, "linux", (), (), (), ())
    aligned = _align_setup_routes(
        report,
        RouteSet(
            (candidate("route-available", "available"),),
            (
                candidate("route-blocked", "blocked", (SimpleNamespace(summary="Fix it."),)),
                candidate(
                    "route-ineligible",
                    "blocked",
                    (SimpleNamespace(summary="Normalizes values."),),
                    eligibility="ineligible",
                    structural=(SimpleNamespace(summary="Normalizes values."),),
                ),
            ),
            0,
            0,
        ),
    )
    by_id = {route.id: route for route in aligned.routes}
    assert by_id["route-available"].state == "available"
    assert by_id["route-available"].instructions == ()
    assert by_id["route-blocked"].state == "blocked"
    assert [item.command for item in by_id["route-blocked"].instructions] == ["Fix it."]
    assert by_id["route-ineligible"].state == "ineligible"
    assert [item.command for item in by_id["route-ineligible"].instructions] == [
        "Normalizes values."
    ]

    from pyxsd.catalog.preflight import SetupResource, SetupRoute, SetupRouteStep

    base_step = SetupRouteStep(TO_XHTML_ID, "in-process", ())
    matched = SetupReport(
        "catalog:demo/formula/test@1",
        None,
        "linux",
        (),
        (),
        (),
        (
            SetupRoute(
                "route-available",
                "available",
                (base_step,),
                (),
                (),
                ("catalog:demo/resource/view@1",),
            ),
        ),
        (SetupResource("catalog:demo/resource/view@1", "available"),),
    )
    aligned_matched = _align_setup_routes(
        matched, RouteSet((candidate("route-available", "available"),), (), 0, 0)
    )
    (matched_route,) = aligned_matched.routes
    assert matched_route.resource_ids == ("catalog:demo/resource/view@1",)


def test_candidate_extension_gate_checks_formula_extensions(monkeypatch):
    from types import SimpleNamespace

    from pyxsd.mcp.pipeline_worker import _candidate_has_extensions

    scene = SimpleNamespace(
        catalog=object(),
        operation=SimpleNamespace(config=SimpleNamespace(extension_policy=None)),
        pipeline=SimpleNamespace(
            _contexts={
                "route-a": SimpleNamespace(formula=object(), profile=None),
            }
        ),
    )
    candidate = SimpleNamespace(id="route-a")
    seen = []

    def formula_extensions(catalog, formula, policy, *, profile=None):
        seen.append((catalog, formula, policy, profile))
        return (object(),)

    monkeypatch.setattr("pyxsd.catalog.formulas._formula_extensions", formula_extensions)
    assert _candidate_has_extensions(scene, candidate, ()) is True
    assert len(seen) == 1
    monkeypatch.setattr("pyxsd.catalog.formulas._formula_extensions", lambda *a, **k: ())
    assert _candidate_has_extensions(scene, candidate, ()) is False
    assert _candidate_has_extensions(scene, SimpleNamespace(id="other"), ()) is False
    assert _candidate_has_extensions(scene, SimpleNamespace(id="other"), (object(),)) is True


def test_direct_run_formula_with_transform_ids_and_extension_profile_rows(tmp_path, monkeypatch):
    from pyxsd.mcp import pipeline_worker

    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    formula_config = make_config(
        scene, source_format=UBL_ID, formula="catalog:demo/formula/absent@1"
    )
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                formula_config,
                "run",
                transform_ids=(TO_XHTML_ID,),
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        )
    assert raised.value.fault.code == "formula-selection-invalid"

    profile_config = make_config(scene, source_format=UBL_ID, profile=PROFILE_ID)
    operation = make_operation(
        scene,
        profile_config,
        "run",
        transform_ids=(TO_XHTML_ID,),
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    monkeypatch.setattr(
        pipeline_worker, "_profile_extension_rows", lambda scene, config: (object(),)
    )
    with pytest.raises(ToolError) as raised:
        pipeline_worker.execute_pipeline(operation, Limits())
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    assert fault.details["requires_trusted"] is True
    assert fault.details["setup"]["formula"] == f"transform-chain:{TO_XHTML_ID}"
    with pytest.raises(ToolError) as raised:
        pipeline_worker.execute_pipeline(operation, Limits(), trusted=True)
    assert raised.value.fault.code == "invalid_argument"
    assert "cannot be combined with transform_ids" in raised.value.fault.message


def test_real_worker_blocked_multi_step_chain_reports_setup(tmp_path, monkeypatch):
    requirement = """
[requirements.configured-service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "PYXSD_TEST_CONFIGURED_SERVICE" }
setup = { summary = "Configured service." }
"""
    extra_transform = """

[transforms.xhtml-to-pdf]
revision = "1"
input = "format/xhtml@1"
output = "format/pdf@1"
provider = "provider/main@1"
capability = "convert"
"""
    old = (
        b'[transforms.to-xhtml]\nrevision = "1"\ninput = "format/ubl@1"\n'
        b'output = "format/xhtml@1"\nprovider = "catalog:pyxsd/provider/xslt@1"\n'
        b'capability = "transform.xslt"\nsettings = { stylesheet = "resource/view@1" }'
    )
    new = (
        old + b'\nmodes = [{ transport = "in-process", '
        b'requirements = ["requirement/configured-service@1"] }]'
    )
    custom = (manifest(extra=requirement + extra_transform)).replace(old, new)
    monkeypatch.setenv("PYXSD_TEST_CONFIGURED_SERVICE", "yes")
    scene = make_scene(tmp_path, files={"catalog.toml": custom})
    out_dir = scoped(tmp_path)
    operation = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID, target_format=PDF_ID),
        "run",
        transform_ids=(TO_XHTML_ID, "catalog:demo/transform/xhtml-to-pdf@1"),
        outputs=("result.pdf",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        direct(operation)
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert [mode["state"] for mode in setup["modes"]] == ["available", "blocked"]
    assert setup["routes"][0]["intermediate_formats"] == [UBL_ID, XHTML_ID, PDF_ID]
    assert setup["routes"][0]["steps"][1]["transform_id"] == (
        "catalog:demo/transform/xhtml-to-pdf@1"
    )
    assert list(out_dir.iterdir()) == []


def test_direct_route_clean_extension_gate_and_trusted_run(tmp_path, monkeypatch):
    from pyxsd.mcp import pipeline_worker

    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID)
    routes = direct(make_operation(scene, config, "routes"))["routes"]
    route_id = routes["available"][0]["id"]
    operation = make_operation(
        scene,
        config,
        "run",
        route_id=route_id,
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    monkeypatch.setattr(pipeline_worker, "_candidate_has_extensions", lambda *args: True)
    with pytest.raises(ToolError) as raised:
        direct(operation)
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    assert fault.details["requires_trusted"] is True
    setup = fault.details["setup"]
    assert setup["formula"] == route_id
    assert setup["routes"][0]["id"] == route_id
    assert setup["routes"][0]["state"] == "blocked"
    assert setup["routes"][0]["steps"] == [
        {"transform_id": TO_XHTML_ID, "transport": "in-process", "requirement_ids": []}
    ]
    assert any(
        "Extension behavior requires trusted-local execution" in item["command"]
        for item in setup["routes"][0]["instructions"]
    )
    assert list(out_dir.iterdir()) == []

    monkeypatch.setattr(pipeline_worker, "_candidate_has_extensions", lambda *args: False)
    result = pipeline_worker.execute_pipeline(operation, Limits(), trusted=True)
    assert result["outputs"][0]["name"] == "result.xml"
    assert (out_dir / "result.xml").is_file()


def test_trusted_worker_rechecks_route_identity_and_requirements(tmp_path):
    from pyxsd.mcp.pipeline_worker import execute_pipeline

    scene, route_id = _baseline_route_id(tmp_path / "base")
    out_dir = scoped(tmp_path / "base", "trusted-identity")
    identity_operation = make_operation(
        scene,
        make_config(
            scene,
            source_format=UBL_ID,
            target_format=XHTML_ID,
            document_base_uri="https://example.test/other/invoice.xml",
        ),
        "run",
        route_id=route_id,
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        execute_pipeline(identity_operation, Limits(), trusted=True)
    assert raised.value.fault.code == "route-unknown"
    assert list(out_dir.iterdir()) == []

    old = (
        b'[transforms.to-xhtml]\nrevision = "1"\ninput = "format/ubl@1"\n'
        b'output = "format/xhtml@1"\nprovider = "catalog:pyxsd/provider/xslt@1"\n'
        b'capability = "transform.xslt"\nsettings = { stylesheet = "resource/view@1" }'
    )
    new = (
        old + b'\nmodes = [{ transport = "in-process", '
        b'requirements = ["requirement/missing-service@1"] }]'
    )
    extra = """
[requirements.missing-service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "PYXSD_TEST_MISSING_SERVICE" }
setup = { summary = "Configure the missing service." }
"""
    changed_manifest = manifest(extra=extra).replace(old, new)
    changed = make_scene(tmp_path / "changed", files={"catalog.toml": changed_manifest})
    changed_routes = direct(
        make_operation(
            changed,
            make_config(changed, source_format=UBL_ID, target_format=XHTML_ID),
            "routes",
        )
    )["routes"]
    assert changed_routes["blocked"][0]["id"] == route_id
    out_dir = scoped(tmp_path / "changed", "trusted-requirements")
    requirement_operation = make_operation(
        changed,
        make_config(changed, source_format=UBL_ID, target_format=XHTML_ID),
        "run",
        route_id=route_id,
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        execute_pipeline(requirement_operation, Limits(), trusted=True)
    assert raised.value.fault.code == "route-blocked"
    assert raised.value.fault.details["setup"]["formula"] == route_id
    (setup_route,) = raised.value.fault.details["setup"]["routes"]
    assert setup_route["id"] == route_id
    assert setup_route["state"] == "blocked"
    assert setup_route["steps"][0]["transform_id"] == TO_XHTML_ID
    assert setup_route["steps"][0]["transport"] == "in-process"
    assert setup_route["instructions"]
    assert list(out_dir.iterdir()) == []


def test_real_worker_blocked_route_id_uses_selected_candidate_setup(tmp_path):
    scene = make_scene(tmp_path)
    out_dir = scoped(tmp_path, "missing-provider")
    config = make_config(scene, source_format=UBL_ID, target_format=PDF_ID)
    routes = direct(make_operation(scene, config, "routes"))["routes"]
    (blocked,) = routes["blocked"]
    route_id = blocked["id"]
    operation = make_operation(
        scene,
        config,
        "run",
        route_id=route_id,
        outputs=("result.pdf",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        direct(operation)
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert setup["formula"] == route_id
    (setup_route,) = setup["routes"]
    assert setup_route["id"] == route_id
    assert setup_route["state"] == "blocked"
    assert setup_route["steps"] == [
        {"transform_id": TO_PDF_ID, "transport": "in-process", "requirement_ids": []}
    ]
    assert setup_route["intermediate_formats"] == [UBL_ID, PDF_ID]
    assert setup_route["instructions"]
    assert setup["providers"][0]["provider_id"] == "catalog:demo/provider/main@1"
    assert setup["providers"][0]["state"] == "missing"
    assert setup["modes"] == [
        {
            "transform_id": TO_PDF_ID,
            "transport": "in-process",
            "state": "blocked",
            "requirement_ids": [],
        }
    ]
    assert list(out_dir.iterdir()) == []


def test_real_worker_blocked_route_id_reports_missing_mode_requirement(tmp_path):
    old = (
        b'[transforms.to-xhtml]\nrevision = "1"\ninput = "format/ubl@1"\n'
        b'output = "format/xhtml@1"\nprovider = "catalog:pyxsd/provider/xslt@1"\n'
        b'capability = "transform.xslt"\nsettings = { stylesheet = "resource/view@1" }'
    )
    new = (
        old + b'\nmodes = [{ transport = "in-process", '
        b'requirements = ["requirement/missing-service@1"] }]'
    )
    extra = """
[requirements.missing-service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "PYXSD_TEST_MISSING_SERVICE" }
setup = { summary = "Configure the missing service." }
"""
    custom = manifest(extra=extra).replace(old, new)
    scene = make_scene(tmp_path, files={"catalog.toml": custom})
    out_dir = scoped(tmp_path, "missing-mode")
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID)
    routes = direct(make_operation(scene, config, "routes"))["routes"]
    (blocked,) = routes["blocked"]
    route_id = blocked["id"]
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                config,
                "run",
                route_id=route_id,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        )
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert setup["formula"] == route_id
    (setup_route,) = setup["routes"]
    assert setup_route["state"] == "blocked"
    assert setup_route["steps"][0]["transform_id"] == TO_XHTML_ID
    assert setup_route["steps"][0]["transport"] == "in-process"
    assert setup_route["steps"][0]["requirement_ids"] == [
        "catalog:demo/requirement/missing-service@1"
    ]
    commands = [item["command"] for item in setup_route["instructions"]]
    assert any("Configure the missing service." in command for command in commands)
    assert setup["candidates"][0]["state"] == "missing"
    assert list(out_dir.iterdir()) == []


def test_real_worker_clean_rejects_external_chain_modes_with_setup(tmp_path):
    old = (
        b'[transforms.to-xhtml]\nrevision = "1"\ninput = "format/ubl@1"\n'
        b'output = "format/xhtml@1"\nprovider = "catalog:pyxsd/provider/xslt@1"\n'
        b'capability = "transform.xslt"\nsettings = { stylesheet = "resource/view@1" }'
    )
    new = old + b'\nmodes = [{ transport = "cli" }, { transport = "runner" }]'
    scene = make_scene(tmp_path, files={"catalog.toml": manifest().replace(old, new)})
    out_dir = scoped(tmp_path, "external-modes")
    operation = make_operation(
        scene,
        make_config(scene, source_format=UBL_ID),
        "run",
        transform_ids=(TO_XHTML_ID,),
        outputs=("result.xml",),
        output_directory=str(out_dir),
    )
    with pytest.raises(ToolError) as raised:
        direct(operation)
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert {
        (mode["transform_id"], mode["transport"]): mode["state"] for mode in setup["modes"]
    } == {
        (TO_XHTML_ID, "cli"): "blocked",
        (TO_XHTML_ID, "runner"): "blocked",
    }
    (setup_route,) = setup["routes"]
    assert setup_route["state"] == "blocked"
    assert setup_route["steps"][0]["transform_id"] == TO_XHTML_ID
    assert setup_route["steps"][0]["transport"] == "cli"
    commands = [item["command"] for item in setup_route["instructions"]]
    assert any("cli is unavailable under the resource policy" in command for command in commands)
    assert any("runner is unavailable under the resource policy" in command for command in commands)
    assert list(out_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("document", "hints", "reason"),
    [
        (STYLESHEET_PI + VALID, "inspect", "disabled"),
        (b'<?xml-stylesheet href="#frag" type="text/xsl"?>' + VALID, "document", "fragment-only"),
    ],
)
def test_real_worker_blocked_synthetic_route_reports_route_setup(tmp_path, document, hints, reason):
    scene = make_scene(tmp_path, document=document)
    config = make_config(scene, source_format=UBL_ID, target_format=XHTML_ID, hints=hints)
    routes = direct(make_operation(scene, config, "routes"))["routes"]
    blocked = [
        item
        for item in routes["blocked"]
        if item["steps"] and item["steps"][0]["transform_id"].endswith("association-0001@1")
    ]
    assert blocked
    route_id = blocked[0]["id"]
    out_dir = scoped(tmp_path, "synthetic")
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                config,
                "run",
                route_id=route_id,
                outputs=("result.xml",),
                output_directory=str(out_dir),
            )
        )
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert setup["formula"] == route_id
    assert setup["candidates"] == [] and setup["providers"] == []
    (setup_route,) = setup["routes"]
    assert setup_route["id"] == route_id
    assert setup_route["state"] == "blocked"
    assert setup_route["steps"][0]["transform_id"].endswith("association-0001@1")
    assert setup_route["steps"][0]["transport"] == "in-process"
    assert setup_route["intermediate_formats"]
    assert any(reason in item["command"].lower() for item in setup_route["instructions"])
    assert setup["modes"][0]["state"] == "blocked"
    assert list(out_dir.iterdir()) == []


def test_worker_setup_failure_never_masks_route_blocked(tmp_path, monkeypatch):
    from pyxsd.catalog.preflight import FormulaPreflight

    def broken(self, *args, **kwargs):
        raise RuntimeError("setup construction failed")

    monkeypatch.setattr(FormulaPreflight, "check_chain", broken)
    scene = make_scene(tmp_path)
    config = make_config(scene, source_format=UBL_ID, target_format=PDF_ID)
    routes = direct(make_operation(scene, config, "routes"))["routes"]
    (blocked,) = routes["blocked"]
    out_dir = scoped(tmp_path, "fallback-route")
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                config,
                "run",
                route_id=blocked["id"],
                outputs=("result.pdf",),
                output_directory=str(out_dir),
            )
        )
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert setup["formula"] == blocked["id"]
    (setup_route,) = setup["routes"]
    assert setup_route["id"] == blocked["id"]
    assert setup_route["state"] == "blocked"
    assert setup_route["steps"][0]["transform_id"] == TO_PDF_ID
    assert setup_route["instructions"]
    assert list(out_dir.iterdir()) == []

    chain_out = scoped(tmp_path, "fallback-chain")
    with pytest.raises(ToolError) as raised:
        direct(
            make_operation(
                scene,
                make_config(scene, source_format=UBL_ID),
                "run",
                transform_ids=(TO_PDF_ID,),
                outputs=("result.pdf",),
                output_directory=str(chain_out),
            )
        )
    fault = raised.value.fault
    assert fault.code == "route-blocked"
    setup = fault.details["setup"]
    assert setup["formula"] == f"transform-chain:{TO_PDF_ID}"
    (setup_route,) = setup["routes"]
    assert setup_route["id"] == setup["formula"]
    assert setup_route["state"] == "blocked"
    assert setup_route["steps"] == []
    assert setup_route["instructions"]
    assert list(chain_out.iterdir()) == []
