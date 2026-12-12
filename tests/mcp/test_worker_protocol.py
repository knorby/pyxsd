"""The process boundary accepts bounded JSON, never Python object transport."""

import importlib
from typing import Literal

import pytest

pytest.importorskip("pydantic")

from pyxsd.mcp.contracts import ToolFault, WireModel
from pyxsd.mcp.errors import ToolError


class Command(WireModel):
    role: Literal["clean"]
    owner: str
    request: str
    count: int


def test_round_trip_checks_role_identity_and_exact_byte_budget():
    worker_protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    command = Command(role="clean", owner="owner", request="request", count=1)
    frame = worker_protocol.encode_frame(command, max_bytes=256)
    assert frame.endswith(b"\n")
    assert (
        worker_protocol.decode_frame(
            frame, Command, max_bytes=len(frame), expected={"owner": "owner", "request": "request"}
        )
        == command
    )
    with pytest.raises(ToolError, match="ipc_limit"):
        worker_protocol.encode_frame(command, max_bytes=len(frame) - 1)
    with pytest.raises(ToolError, match="ipc_limit"):
        worker_protocol.decode_frame(frame, Command, max_bytes=len(frame) - 1, expected={})
    for expected in ({"owner": "other"}, {"request": "other"}, {"missing": "value"}):
        with pytest.raises(ToolError, match="ipc_protocol"):
            worker_protocol.decode_frame(frame, Command, max_bytes=256, expected=expected)
    for extra_line in (frame + b"\n", b"\n" + frame):
        with pytest.raises(ToolError, match="ipc_protocol"):
            worker_protocol.decode_frame(extra_line, Command, max_bytes=256, expected={})


@pytest.mark.parametrize(
    "frame",
    [
        b"",
        b"{}",
        b"{}\n{}\n",
        b"not json\n",
        b"\xff\n",
        b"[]\n",
        b'{"role":"clean","role":"clean"}\n',
        b'{"value":NaN}\n',
        b'{"value":Infinity}\n',
        b'{"role":"execution","owner":"o","request":"r","count":1}\n',
        b'{"role":"clean","owner":"o","request":"r","count":true}\n',
        b'{"role":"clean","owner":"o","request":"r","count":1,"source":"evil"}\n',
        b"[" * 2000 + b"]" * 2000 + b"\n",
    ],
)
def test_malformed_coercible_and_unknown_commands_fail_without_payload_disclosure(frame):
    worker_protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    with pytest.raises(ToolError, match="ipc_protocol") as error:
        worker_protocol.decode_frame(frame, Command, max_bytes=8192, expected={})
    assert "evil" not in str(error.value)


def test_utf8_count_and_fault_are_lossless():
    worker_protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    fault = ToolFault(code="invalid_xml", message="\u00e9" * 20)
    frame = worker_protocol.encode_frame(fault, max_bytes=256)
    assert (
        worker_protocol.decode_frame(frame, ToolFault, max_bytes=len(frame), expected={}) == fault
    )
    assert b"\xc3\xa9" in frame


@pytest.mark.parametrize("budget", [0, -1, True, 1.5])
def test_invalid_budgets_are_rejected(budget):
    worker_protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    with pytest.raises(ToolError, match="invalid_argument"):
        worker_protocol.encode_frame(ToolFault(code="x", message="x"), max_bytes=budget)
    with pytest.raises(ToolError, match="invalid_argument"):
        worker_protocol.decode_frame(b"{}\n", Command, max_bytes=budget, expected={})


def test_non_models_and_unencodable_values_are_not_transported():
    worker_protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    with pytest.raises(ToolError, match="ipc_protocol"):
        worker_protocol.encode_frame(object(), max_bytes=256)
    for value in ("\ud800", float("nan")):
        fault = ToolFault(code="x", message="x")
        fault.details["value"] = value
        with pytest.raises(ToolError, match="ipc_protocol"):
            worker_protocol.encode_frame(fault, max_bytes=256)


def test_xslt_operation_is_clean_only_and_strict():
    protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    frame = (
        b'{"kind":"xslt-preview","role":"clean","request_id":"xslt",'
        b'"capture":{"root":"/private","files":[]},'
        b'"transform":{"kind":"xslt","stylesheet":{"path":"main.xsl"}}}\n'
    )
    operation = protocol.decode_operation(frame, max_bytes=len(frame), role="clean")
    assert operation.kind == "xslt-preview"
    assert operation.document is operation.source_schema is operation.target_schema is None
    with pytest.raises(ToolError, match="ipc_protocol"):
        protocol.decode_operation(
            frame.replace(b'"clean"', b'"execution"'), max_bytes=None, role="execution"
        )
    with pytest.raises(ToolError, match="ipc_protocol"):
        protocol.decode_operation(
            frame.replace(b'"stylesheet"', b'"extensions":{},"stylesheet"'),
            max_bytes=None,
            role="clean",
        )


def test_schematron_operation_is_clean_only_strict_and_bounded():
    protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    limits_module = importlib.import_module("pyxsd.mcp.config")
    frame = (
        b'{"kind":"schematron-validate","role":"clean","request_id":"schematron",'
        b'"capture":{"root":"/private","files":[]},'
        b'"schema":{"path":"rules.sch"},"document":{"path":"document.xml"},'
        b'"resources":[{"path":"library.sch"}],"phase":"#ANY",'
        b'"parameters":{"wanted":"chosen","count":3},'
        b'"projection":"native-json"}\n'
    )
    operation = protocol.decode_operation(frame, max_bytes=len(frame), role="clean")
    assert isinstance(operation, protocol.SchematronValidateOperation)
    assert operation.schema.path == "rules.sch"
    assert operation.document.path == "document.xml"
    assert operation.resources[0].path == "library.sch"
    assert operation.phase == "#ANY"
    assert operation.parameters == {"wanted": "chosen", "count": 3}
    assert operation.projection == "native-json"
    with pytest.raises(ToolError, match="ipc_protocol"):
        protocol.decode_operation(
            frame.replace(b'"clean"', b'"execution"'), max_bytes=None, role="execution"
        )
    with pytest.raises(ToolError, match="ipc_protocol"):
        protocol.decode_operation(
            frame.replace(b'"document":', b'"stylesheet_parameters":{},"document":'),
            max_bytes=None,
            role="clean",
        )
    with pytest.raises(ToolError, match="ipc_protocol"):
        protocol.decode_operation(
            frame.replace(b'"native-json"', b'"bogus"'), max_bytes=None, role="clean"
        )
    limits = limits_module.Limits(
        enforced=True,
        output_bytes=512,
        message_bytes=64,
        result_bytes=1024,
        page_items=50,
        path_bytes=4096,
    )
    assert protocol.reply_frame_budget(limits, operation) == (4 * 512 + 6 * 1024 + 4096)


def test_xslt_preview_encode_bytes_are_unchanged_by_pipeline_union():
    protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.transforms import XsltTransformSpec

    operation = protocol.XsltPreviewOperation(
        request_id="xslt",
        capture=protocol.CaptureMessage(root="/private", files=()),
        transform=XsltTransformSpec(stylesheet=FileRef(path="main.xsl")),
    )
    assert protocol.encode_frame(operation, max_bytes=None) == (
        b'{"request_id":"xslt","role":"clean","capture":{"root":"/private","files":[]},'
        b'"kind":"xslt-preview","document":null,"source_schema":null,"target_schema":null,'
        b'"transform":{"kind":"xslt","stylesheet":{"path":"main.xsl"},"resources":[],'
        b'"parameters":{},"static_parameters":{},"initial_template":null,"initial_mode":null,'
        b'"output_uri":null,"method":null,"encoding":null,"indent":null,'
        b'"omit_xml_declaration":null}}\n'
    )


def test_pipeline_operation_decodes_through_clean_union_only():
    protocol = importlib.import_module("pyxsd.mcp.worker_protocol")
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.pipeline_contracts import PipelineConfig

    operation = protocol.PipelineOperation(
        request_id="pipeline",
        capture=protocol.CaptureMessage(root="/private", files=()),
        config=PipelineConfig(
            document=FileRef(path="invoice.xml"),
            document_digest="a" * 64,
            catalog_manifests=(FileRef(path="catalog.toml"),),
            target_format="catalog:demo/format/xhtml@1",
        ),
        action="routes",
    )
    frame = protocol.encode_frame(operation, max_bytes=None)
    decoded = protocol.decode_operation(frame, max_bytes=len(frame), role="clean")
    assert isinstance(decoded, protocol.PipelineOperation)
    assert decoded.kind == "pipeline"
    assert decoded.role == "clean"
    with pytest.raises(ToolError, match="ipc_protocol"):
        protocol.decode_operation(
            frame.replace(b'"clean"', b'"execution"'), max_bytes=None, role="execution"
        )
    reply_limits = importlib.import_module("pyxsd.mcp.config").Limits(
        enforced=True, output_bytes=4096
    )
    assert protocol.reply_frame_budget(reply_limits, operation) == 4096
