"""Defensive worker-boundary branches use explicit, deterministic fault injection."""

import base64
import io
import sys
import time
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_workers import make_snapshot, parse_operation

from pyxsd import __version__
from pyxsd.exceptions import PyXSDError
from pyxsd.mcp import worker_main, workers
from pyxsd.mcp.config import Limits
from pyxsd.mcp.contracts import FileRef, SchemaRef, ToolFault
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.runtimes.local import LocalRuntime
from pyxsd.mcp.transforms import XsltTransformSpec
from pyxsd.mcp.worker_protocol import (
    CaptureMessage,
    Operation,
    WorkerConfig,
    WorkerReply,
    XsltPreviewMessage,
    XsltPreviewOperation,
    decode_operation,
    encode_frame,
    reply_frame_budget,
)


class ReceiveStream:
    def __init__(self, *chunks, error=None):
        self.chunks = list(chunks)
        self.error = error

    async def receive(self, max_bytes):
        if self.chunks:
            return self.chunks.pop(0)
        if self.error is not None:
            raise self.error
        raise anyio.EndOfStream


class FakeProcess:
    def __init__(self, *, returncode=None, wait_timeout=False, missing=False):
        self.returncode = returncode
        self.wait_timeout = wait_timeout
        self.missing = missing
        self.stdin = SimpleNamespace(aclose=self._close_stream)
        self.stdout = object()
        self.closed = False
        self.killed = False

    async def _close_stream(self):
        pass

    async def wait(self):
        if self.wait_timeout and not self.killed:
            raise TimeoutError
        self.returncode = 0
        return 0

    def terminate(self):
        if self.missing:
            raise ProcessLookupError
        self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = 0

    async def aclose(self):
        self.closed = True


def config(**kwargs):
    return WorkerConfig(
        role="clean", limits=Limits(enforced=True, **kwargs), processor_version=__version__
    )


def base_operation(snapshot, role="clean"):
    return Operation(
        request_id="base",
        role=role,
        capture=workers.capture_to_wire(snapshot),
    )


def test_frame_reader_bounds_trailing_bytes_eof_and_snapshot_roundtrip(tmp_path):
    snapshot = make_snapshot(tmp_path)
    assert workers.capture_from_wire(workers.capture_to_wire(snapshot)).files == snapshot.files

    async def scenario():
        assert await workers._receive_frame(ReceiveStream(b"{", b"}\n"), 3) == b"{}\n"
        with pytest.raises(ToolError, match="ipc_limit"):
            await workers._receive_frame(ReceiveStream(b"12345"), 4)
        with pytest.raises(ToolError, match="ipc_protocol"):
            await workers._receive_frame(ReceiveStream(b"{}\n\n"), 4)
        with pytest.raises(ToolError, match="worker_died"):
            await workers._receive_frame(ReceiveStream(error=anyio.EndOfStream()), 4)

    anyio.run(scenario)


def test_worker_exchange_rejects_missing_and_broken_streams():
    async def scenario():
        process = SimpleNamespace(stdin=None, stdout=object())
        with pytest.raises(ToolError, match="worker_died"):
            await workers._Worker(process, Limits(enforced=True))._exchange(
                config(), request_id="bootstrap", role="clean"
            )

        class Sending:
            async def send(self, frame):
                raise anyio.BrokenResourceError

        process = SimpleNamespace(stdin=Sending(), stdout=object())
        with pytest.raises(ToolError, match="worker_died"):
            await workers._Worker(process, Limits(enforced=True))._exchange(
                config(), request_id="bootstrap", role="clean"
            )

    anyio.run(scenario)


def test_request_defaults_apply_only_when_limits_are_enforced():
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.contracts import FileRef, SchemaRef
    from pyxsd.mcp.worker_main import _with_request_defaults
    from pyxsd.mcp.worker_protocol import (
        BatchParseOperation,
        CaptureMessage,
        DescribeOperation,
        ParseOperation,
    )

    capture = CaptureMessage(root="/unused", files=())
    schema_ref = SchemaRef(source=FileRef(path="schema.xsd"))
    parse = ParseOperation(
        request_id="parse",
        capture=capture,
        schema_ref=schema_ref,
        document=FileRef(path="document.xml"),
    )
    batch = BatchParseOperation(request_id="batch", capture=capture, items=())
    describe = DescribeOperation(request_id="describe", capture=capture, schema_ref=schema_ref)
    enabled = Limits(enforced=True, page_items=7, batch_issue_items=3)
    disabled = Limits()

    assert _with_request_defaults(parse, enabled).issue_limit == 7
    assert _with_request_defaults(batch, enabled).issue_limit == 3
    assert _with_request_defaults(describe, enabled).limit == 7
    assert _with_request_defaults(parse, disabled).issue_limit is None
    assert _with_request_defaults(batch, disabled).issue_limit is None
    assert _with_request_defaults(describe, disabled).limit is None


@pytest.mark.parametrize(
    ("page_items", "batch_issue_items", "issue_limit"),
    [(50, 100, None), (5, 10, None), (50, 100, 100)],
)
def test_batch_issue_limit_uses_its_independent_budget(page_items, batch_issue_items, issue_limit):
    from pyxsd.mcp.worker_protocol import BatchParseOperation, CaptureMessage

    operation = BatchParseOperation(
        request_id="batch",
        capture=CaptureMessage(root="/unused", files=()),
        items=(),
        issue_limit=issue_limit,
    )
    limits = Limits(enforced=True, page_items=page_items, batch_issue_items=batch_issue_items)
    cache = SimpleNamespace(limits=limits)
    assert worker_main._execute(operation, cache, "test") == {"items": []}


def test_batch_issue_limit_enforces_its_independent_budget():
    from pyxsd.mcp.worker_protocol import BatchParseOperation, CaptureMessage

    operation = BatchParseOperation(
        request_id="batch",
        capture=CaptureMessage(root="/unused", files=()),
        items=(),
        issue_limit=101,
    )
    limits = Limits(enforced=True, page_items=200, batch_issue_items=100)
    cache = SimpleNamespace(limits=limits)
    with pytest.raises(ToolError, match="Page limit exceeds the operator budget"):
        worker_main._execute(operation, cache, "test")


def test_worker_start_rejects_invalid_ready_and_scrubs_environment(monkeypatch):
    captured = {}

    async def open_process(command, **kwargs):
        captured.update(kwargs)
        return FakeProcess()

    async def exchange(self, message, *, request_id, role):
        return WorkerReply(
            request_id=request_id,
            role=role,
            status="error",
            fault=ToolFault(code="denied", message="denied"),
        )

    closed = []

    async def close(self, *, graceful):
        closed.append(graceful)

    monkeypatch.setattr(anyio, "open_process", open_process)
    monkeypatch.setattr(workers._Worker, "_exchange", exchange)
    monkeypatch.setattr(workers._Worker, "close", close)
    monkeypatch.setenv("SECRET_TOKEN", "do-not-forward")
    monkeypatch.setenv("COVERAGE_RUN", "true")
    monkeypatch.setenv("COVERAGE_FILE", ".coverage-test")

    async def scenario():
        with pytest.raises(ToolError, match="worker_startup"):
            await workers._Worker.start(Limits(enforced=True), role="clean")

    anyio.run(scenario)
    assert closed == [False]
    assert "SECRET_TOKEN" not in captured["env"]
    assert captured["env"]["COVERAGE_RUN"] == "true"
    assert captured["env"]["COVERAGE_FILE"].endswith("/.coverage-test")


def test_worker_close_escalates_and_tolerates_missing_process():
    async def scenario():
        process = FakeProcess(wait_timeout=True)
        await workers._Worker(process, Limits(enforced=True)).close(graceful=True)
        assert process.killed and process.closed
        missing = FakeProcess(missing=True)
        await workers._Worker(missing, Limits(enforced=True)).close(graceful=False)
        assert missing.closed

    anyio.run(scenario)


def test_pool_validation_stale_replacement_routing_and_close(tmp_path):
    snapshot = make_snapshot(tmp_path)
    pool = workers.WorkerPool(Limits(enforced=True))
    operation = parse_operation(workers, snapshot)
    base = base_operation(snapshot)
    assert pool._lane(base) in pool._lanes

    async def scenario():
        for invalid in (float("nan"), True, "later"):
            with pytest.raises(ToolError, match="invalid_argument"):
                await pool.run(operation, deadline=invalid)
        with pytest.raises(ToolError, match="invalid_argument"):
            await pool.run(base_operation(snapshot, "execution"), deadline=1)

        class Old:
            def __init__(self):
                self.process = SimpleNamespace(returncode=1)
                self.closed = False

            async def close(self, *, graceful):
                self.closed = True

        lane = pool._lane(operation)
        old = Old()
        lane.worker = old
        replacement = object()

        async def start(limits, *, role):
            return replacement

        original = workers._Worker.start
        workers._Worker.start = start
        try:
            assert await pool._ensure(lane, operation) is replacement
        finally:
            workers._Worker.start = original
        assert old.closed and lane.worker is replacement
        lane.worker = None

        closed_during_route = workers.WorkerPool(Limits(enforced=True))
        original_lane = closed_during_route._lane

        def close_while_routing(op):
            closed_during_route._closed = True
            return original_lane(op)

        closed_during_route._lane = close_while_routing
        with pytest.raises(ToolError, match="worker_closed"):
            await closed_during_route.run(operation, deadline=time.monotonic() + 10)
        assert closed_during_route.inflight == 0

        async with LocalRuntime(Limits(enforced=True)) as runtime:
            assert runtime.inflight == 0
        await runtime.aclose()

    anyio.run(scenario)


def test_timeout_while_queued_and_unrelated_retire_do_not_touch_a_worker(tmp_path):
    snapshot = make_snapshot(tmp_path)
    pool = workers.WorkerPool(Limits(enforced=True))
    operation = parse_operation(workers, snapshot)

    class Closing:
        def __init__(self):
            self.closed = False

        async def close(self, *, graceful):
            self.closed = True

    async def scenario():
        lane = pool._lane(operation)

        async def expect_timeout():
            with pytest.raises(ToolError, match="deadline_exceeded"):
                await pool.run(operation, deadline=time.monotonic() + 0.01)

        async with lane.lock, anyio.create_task_group() as tasks:
            tasks.start_soon(expect_timeout)
        assert pool.inflight == 0
        closing = Closing()
        await pool._retire(lane, closing, graceful=False)
        assert closing.closed
        await pool.aclose()

    anyio.run(scenario)


def test_discover_maps_worker_faults(tmp_path, monkeypatch):
    snapshot = make_snapshot(tmp_path)
    pool = workers.WorkerPool(Limits(enforced=True))

    async def failed(operation, *, deadline):
        return WorkerReply(
            request_id=operation.request_id,
            role="clean",
            status="error",
            fault=ToolFault(code="bad", message="failure", retryable=True, details={"code": 1}),
        )

    monkeypatch.setattr(pool, "run", failed)

    async def scenario():
        with pytest.raises(ToolError, match="bad") as raised:
            await pool.discover(snapshot, (FileRef(path="document.xml"),))
        assert raised.value.fault.retryable is True
        assert raised.value.fault.details == {"code": 1}

        async def malformed(operation, *, deadline):
            return WorkerReply(
                request_id=operation.request_id, role="clean", status="ok", result=[]
            )

        monkeypatch.setattr(pool, "run", malformed)
        with pytest.raises(ToolError, match="ipc_protocol"):
            await pool.discover(snapshot, (FileRef(path="document.xml"),))

    anyio.run(scenario)


def test_protocol_outcome_validation_and_unknown_operation(tmp_path):
    with pytest.raises(ValueError, match="successful"):
        WorkerReply(
            request_id="x",
            role="clean",
            status="ok",
            fault=ToolFault(code="x", message="x"),
        )
    with pytest.raises(ValueError, match="one fault"):
        WorkerReply(request_id="x", role="clean", status="error")
    with pytest.raises(ToolError, match="ipc_protocol"):
        decode_operation(b'{"role":"clean","kind":"unknown"}\n', max_bytes=100, role="clean")
    snapshot = make_snapshot(tmp_path)
    cache = __import__("pyxsd.mcp.cache", fromlist=["SchemaCache"]).SchemaCache(
        Limits(enforced=True)
    )
    with pytest.raises(ToolError, match="invalid_operation"):
        worker_main._execute(base_operation(snapshot), cache, __version__)
    cache.close()


def test_worker_main_bounded_reads_and_execution_role():
    with pytest.raises(ToolError, match="ipc_limit"):
        worker_main._read_frame(io.BytesIO(b"12345"), 4)
    assert worker_main._read_frame(io.BytesIO(b"{}\n"), 4) == b"{}\n"
    assert worker_main.main(["--role", "execution"]) == 2


def test_worker_main_bootstrap_failure_restores_components(monkeypatch):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"")))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=io.BytesIO()))
    assert worker_main.main(["--role", "clean"]) == 1


@pytest.mark.parametrize(
    "exception,code,fatal",
    [
        (ToolError("denied", "denied"), "denied", False),
        (PyXSDError("malformed"), "invalid_xml", False),
        (RuntimeError("secret details"), "worker_internal", True),
    ],
)
def test_worker_main_exception_replies(monkeypatch, tmp_path, exception, code, fatal):
    snapshot = make_snapshot(tmp_path)
    operation = parse_operation(workers, snapshot)
    incoming = encode_frame(config(), max_bytes=2 * 2**20) + encode_frame(
        operation, max_bytes=2 * 2**20
    )
    outgoing = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(incoming)))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=outgoing))

    def fail(*args):
        raise exception

    monkeypatch.setattr(worker_main, "_execute", fail)
    assert worker_main.main(["--role", "clean"]) == (1 if fatal else 0)
    lines = outgoing.getvalue().splitlines()
    assert len(lines) == 2
    assert code.encode() in lines[-1]
    assert operation.request_id.encode() in lines[-1]
    if code == "worker_internal":
        assert b"secret details" not in lines[-1]


def test_worker_main_bounds_an_oversized_fault_without_losing_its_code(monkeypatch, tmp_path):
    snapshot = make_snapshot(tmp_path)
    operation = parse_operation(workers, snapshot)
    incoming = encode_frame(config(output_bytes=512), max_bytes=2 * 2**20) + encode_frame(
        operation, max_bytes=2 * 2**20
    )
    outgoing = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(incoming)))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=outgoing))

    def fail(*args):
        raise ToolError("denied", "denied", details={"payload": "x" * 5000})

    monkeypatch.setattr(worker_main, "_execute", fail)
    assert worker_main.main(["--role", "clean"]) == 0
    lines = outgoing.getvalue().splitlines()
    assert len(lines) == 2
    assert len(lines[-1]) <= 512
    reply = WorkerReply.model_validate_json(lines[-1])
    assert reply.fault is not None
    assert reply.fault.code == "denied"
    assert reply.fault.retryable is False
    assert reply.fault.details == {"details_truncated": True}


def test_worker_main_rejects_invalid_request_byte_budgets():
    import argparse

    for value in ("0", "-1", "abc", "1.5"):
        with pytest.raises(argparse.ArgumentTypeError):
            worker_main._byte_budget(value)


def test_reply_fault_preserves_unexpected_reply_errors(monkeypatch):
    def fail(*args, **kwargs):
        raise ToolError("denied", "unexpected")

    monkeypatch.setattr(worker_main, "_reply", fail)
    fault = ToolError("original", "original").fault
    with pytest.raises(ToolError, match="denied"):
        worker_main._reply_fault(
            io.BytesIO(),
            None,
            role="clean",
            fault=fault,
            operations=0,
            max_bytes=64,
        )


def test_reply_fault_reduces_details_then_message(monkeypatch):
    calls = []

    def fail_five(*args, **kwargs):
        fault = kwargs["fault"]
        calls.append((fault.message, dict(fault.details)))
        if len(calls) <= 4:
            raise ToolError("ipc_limit", "too large")

    monkeypatch.setattr(worker_main, "_reply", fail_five)
    fault = ToolError("denied", "abcd", details={"payload": "secret"}).fault
    worker_main._reply_fault(
        io.BytesIO(),
        None,
        role="clean",
        fault=fault,
        operations=0,
        max_bytes=64,
    )
    assert calls == [
        ("abcd", {"payload": "secret"}),
        ("abcd", {"details_truncated": True}),
        ("ab", {"details_truncated": True}),
        ("a", {"details_truncated": True}),
        ("a", {}),
    ]


def test_reply_fault_reraises_when_no_bounded_reply_fits(monkeypatch):
    def always_too_large(*args, **kwargs):
        raise ToolError("ipc_limit", "too large")

    monkeypatch.setattr(worker_main, "_reply", always_too_large)
    fault = ToolError("denied", "x", details={"payload": "secret"}).fault
    with pytest.raises(ToolError, match="ipc_limit"):
        worker_main._reply_fault(
            io.BytesIO(),
            None,
            role="clean",
            fault=fault,
            operations=0,
            max_bytes=1,
        )


def test_worker_main_oversized_operation_and_schema_error_mapping(monkeypatch, tmp_path):
    small = config(request_bytes=1024)
    incoming = encode_frame(small, max_bytes=2 * 2**20) + b"x" * 1025
    outgoing = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(incoming)))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=outgoing))
    assert worker_main.main(["--role", "clean"]) == 0
    assert b"ipc_limit" in outgoing.getvalue()

    snapshot = make_snapshot(tmp_path)
    operation = __import__(
        "pyxsd.mcp.worker_protocol", fromlist=["DiscoverOperation"]
    ).DiscoverOperation(
        request_id="discover",
        capture=workers.capture_to_wire(snapshot),
        refs=(SchemaRef(source=FileRef(path="schema.xsd")), FileRef(path="document.xml")),
    )
    incoming = encode_frame(config(), max_bytes=2 * 2**20) + encode_frame(
        operation, max_bytes=2 * 2**20
    )
    outgoing = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(incoming)))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=outgoing))

    def fail(*args):
        raise PyXSDError("bad schema")

    monkeypatch.setattr(worker_main, "_execute", fail)
    assert worker_main.main(["--role", "clean"]) == 0
    assert b"invalid_schema" in outgoing.getvalue()


def test_worker_rejects_page_limit_above_operator_budget(tmp_path):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = make_snapshot(tmp_path)
    operation = parse_operation(workers, snapshot).model_copy(update={"issue_limit": 51})
    cache = SchemaCache(Limits(enforced=True, page_items=50))
    with pytest.raises(ToolError, match="invalid_argument"):
        worker_main._execute(operation, cache, __version__)
    cache.close()


def test_discovery_ignores_non_schema_references(tmp_path):
    from pyxsd.mcp.cache import SchemaCache
    from pyxsd.mcp.worker_protocol import DiscoverOperation

    snapshot = make_snapshot(tmp_path)
    operation = DiscoverOperation(
        request_id="files",
        capture=workers.capture_to_wire(snapshot),
        refs=(FileRef(path="document.xml"),),
    )
    cache = SchemaCache(Limits(enforced=True))
    assert worker_main._execute(operation, cache, __version__) == {"dependencies": []}
    cache.close()


INCOMPLETE = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
<xs:include schemaLocation="inc.xsd"/>
<xs:element name="root"><xs:complexType><xs:sequence>
<xs:element name="item" type="xs:int"/>
</xs:sequence></xs:complexType></xs:element>
</xs:schema>"""

UNKNOWN_TYPE = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
<xs:element name="root" type="xs:nonexistent"/>
</xs:schema>"""

DOC = "<root><item>3</item></root>"


def snapshot_with(tmp_path, schema: str):
    import hashlib

    from pyxsd.mcp.captures import CaptureFile, InputCapture

    content = schema.encode()
    document = DOC.encode()
    (tmp_path / "schema.xsd").write_bytes(content)
    (tmp_path / "document.xml").write_bytes(document)
    return InputCapture(
        "workspace",
        1,
        tmp_path,
        (
            CaptureFile("schema.xsd", hashlib.sha256(content).hexdigest(), len(content)),
            CaptureFile("document.xml", hashlib.sha256(document).hexdigest(), len(document)),
        ),
    )


def test_parse_fails_closed_on_incomplete_schema_closure(tmp_path):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = snapshot_with(tmp_path, INCOMPLETE)
    cache = SchemaCache(Limits(enforced=True))
    operation = parse_operation(workers, snapshot)
    with pytest.raises(ToolError) as raised:
        worker_main._execute(operation, cache, __version__)
    assert raised.value.fault.code == "schema_incomplete"
    assert raised.value.fault.details["missing"] == ["inc.xsd"]
    with pytest.raises(ToolError) as cached:
        worker_main._execute(operation, cache, __version__)
    assert cached.value.fault.code == "schema_incomplete"
    cache.close()


def test_parse_fails_closed_on_schema_report_errors(tmp_path):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = snapshot_with(tmp_path, UNKNOWN_TYPE)
    cache = SchemaCache(Limits(enforced=True))
    operation = parse_operation(workers, snapshot)
    with pytest.raises(ToolError) as raised:
        worker_main._execute(operation, cache, __version__)
    assert raised.value.fault.code == "invalid_schema"
    assert raised.value.fault.details["errors"] >= 1
    cache.close()


def test_introspection_may_inspect_incomplete_schema(tmp_path):
    from pyxsd.mcp.cache import SchemaCache
    from pyxsd.mcp.worker_protocol import DescribeOperation

    snapshot = snapshot_with(tmp_path, INCOMPLETE)
    cache = SchemaCache(Limits(enforced=True))
    result = worker_main._execute(
        DescribeOperation(
            request_id="describe",
            capture=workers.capture_to_wire(snapshot),
            schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
        ),
        cache,
        __version__,
    )
    assert result["roots"] == ["element:root"]
    cache.close()


SOURCE_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:t="urn:t"
    targetNamespace="urn:t" elementFormDefault="qualified">
  <xs:complexType name="Item" mixed="true">
    <xs:sequence><xs:element name="v" type="xs:string" minOccurs="0"/></xs:sequence>
    <xs:attribute name="id" type="xs:string"/>
  </xs:complexType>
  <xs:element name="root"><xs:complexType><xs:sequence>
    <xs:element name="item" type="t:Item" minOccurs="0" maxOccurs="unbounded"/>
  </xs:sequence></xs:complexType></xs:element>
</xs:schema>"""

SOURCE_DOC = b"""<?xml version="1.0"?>
<T:root   xmlns:T="urn:t">
  <T:item
      id="a"><!-- first --><T:v><![CDATA[x<y]]></T:v>tail one</T:item>
  <T:item id="b"><T:v>2</T:v>tail two</T:item>
</T:root>
"""
FIRST_ITEM = b'<T:item\n      id="a"><!-- first --><T:v><![CDATA[x<y]]></T:v>tail one</T:item>'
SECOND_ITEM = b'<T:item id="b"><T:v>2</T:v>tail two</T:item>'

PLAIN_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="r" type="xs:string"/>
</xs:schema>"""


def source_snapshot(tmp_path, *, document=SOURCE_DOC, schema=SOURCE_XSD):
    """Manifest two files exactly as captured, without text-mode decoding."""
    import hashlib

    from pyxsd.mcp.captures import CaptureFile, InputCapture

    manifest = []
    for name, content in (
        ("schema.xsd", schema.encode()),
        ("document.xml", document),
    ):
        (tmp_path / name).write_bytes(content)
        manifest.append(CaptureFile(name, hashlib.sha256(content).hexdigest(), len(content)))
    return InputCapture("workspace", 1, tmp_path, tuple(manifest))


def query_operation(snapshot, **updates):
    arguments = {
        "request_id": "query",
        "capture": workers.capture_to_wire(snapshot),
        "schema_ref": SchemaRef(source=FileRef(path="schema.xsd")),
        "document": FileRef(path="document.xml"),
        "xpath": "/t:root/t:item",
        "namespaces": {"t": "urn:t"},
        "result": "subtree",
    }
    arguments.update(updates)
    return workers.QueryOperation(**arguments)


def test_query_subtree_slices_exact_source_bytes_with_one_index(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = source_snapshot(tmp_path)
    cache = SchemaCache(Limits(enforced=True))
    built: list[bytes] = []
    original = worker_main.SourceIndex

    def counting(source, content, **kwargs):
        built.append(content)
        return original(source, content, **kwargs)

    monkeypatch.setattr(worker_main, "SourceIndex", counting)
    try:
        result = worker_main._execute(query_operation(snapshot), cache, __version__)
    finally:
        cache.close()

    assert built == [SOURCE_DOC]
    first, second = result["results"]
    for item, expected in ((first, FIRST_ITEM), (second, SECOND_ITEM)):
        assert item["encoding"] == "base64"
        assert item["source_faithful"] is True
        assert item["fault"] is None
        assert "subtree" not in item
        decoded = base64.b64decode(item["data"])
        assert decoded == expected
        assert item["byte_length"] == len(expected)
        start = SOURCE_DOC.index(expected)
        assert item["span"] == {"start": start, "end": start + len(expected)}
        assert b"<?xml" not in decoded
        assert b"ns0:" not in decoded
    assert base64.b64decode(second["data"]).endswith(b"</T:item>")
    assert b"tail two" in base64.b64decode(second["data"])


def test_query_subtree_reports_source_unavailable_without_provenance(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = source_snapshot(tmp_path)
    cache = SchemaCache(Limits(enforced=True))
    original = worker_main._parse

    def provenance_free(operation, current, processor_version):
        document = original(operation, current, processor_version)
        document._provenance = None
        return document

    monkeypatch.setattr(worker_main, "_parse", provenance_free)
    try:
        result = worker_main._execute(query_operation(snapshot), cache, __version__)
    finally:
        cache.close()

    item = result["results"][0]
    assert item["encoding"] == "base64"
    assert item["data"] is None
    assert item["byte_length"] is None
    assert item["span"] is None
    assert item["source_faithful"] is False
    assert item["fault"]["code"] == "source_unavailable"


def test_query_subtree_reports_a_missing_span_as_source_unavailable(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = source_snapshot(tmp_path)
    cache = SchemaCache(Limits(enforced=True))

    def mismatched(operation, current):
        return worker_main.SourceIndex("other.xml", b'<T:root xmlns:T="urn:t"/>')

    monkeypatch.setattr(worker_main, "_source_index", mismatched)
    try:
        result = worker_main._execute(query_operation(snapshot), cache, __version__)
    finally:
        cache.close()

    item = result["results"][0]
    assert item["location"]["path"][-1]["index"] == 1
    assert item["data"] is None
    assert item["source_faithful"] is False
    assert item["fault"]["code"] == "source_unavailable"


def test_query_subtree_source_change_is_a_typed_fault(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = source_snapshot(tmp_path)
    cache = SchemaCache(Limits(enforced=True))
    original = worker_main._parse

    def mutate(operation, current, processor_version):
        document = original(operation, current, processor_version)
        (tmp_path / "document.xml").write_bytes(b'<T:root xmlns:T="urn:t"/>\n')
        return document

    monkeypatch.setattr(worker_main, "_parse", mutate)
    try:
        with pytest.raises(ToolError) as raised:
            worker_main._execute(query_operation(snapshot), cache, __version__)
    finally:
        cache.close()
    assert raised.value.fault.code == "source_changed"
    assert not raised.value.fault.message.startswith("source_changed:")


def test_query_subtree_index_applies_the_strict_parser_policy(tmp_path):
    from pyxsd.mcp.cache import SchemaCache
    from pyxsd.resource_policy import ResourcePolicyError

    doctype = b"<!DOCTYPE r [<!ELEMENT r (#PCDATA)>]><r>x</r>"
    snapshot = source_snapshot(tmp_path, document=doctype, schema=PLAIN_XSD)
    cache = SchemaCache(Limits(enforced=True))
    try:
        with pytest.raises(ResourcePolicyError, match="DOCTYPE"):
            worker_main._source_index(query_operation(snapshot, xpath="/r"), cache)
    finally:
        cache.close()


def test_query_subtree_empty_page_and_summary_skip_the_source_index(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = source_snapshot(tmp_path)
    cache = SchemaCache(Limits(enforced=True))

    def unexpected(operation, current):
        raise AssertionError("no source index is needed without a selected node")

    monkeypatch.setattr(worker_main, "_source_index", unexpected)
    try:
        empty = worker_main._execute(
            query_operation(snapshot, xpath="/t:root/t:missing"), cache, __version__
        )
        summary = worker_main._execute(
            query_operation(snapshot, xpath="/t:root/t:item", result="summary"),
            cache,
            __version__,
        )
    finally:
        cache.close()

    assert empty["results"] == []
    item = summary["results"][0]
    assert "source_faithful" not in item
    assert "text" in item
    assert "data" not in item


def test_xslt_reply_frame_budget_covers_bounded_sidecars(tmp_path):
    limits = Limits(
        enforced=True,
        output_bytes=512,
        message_bytes=64,
        result_bytes=24 * 2**10,
        page_items=50,
        path_bytes=4096,
    )
    operation = XsltPreviewOperation(
        request_id="frame",
        capture=CaptureMessage(root=str(tmp_path), files=()),
        transform=XsltTransformSpec(stylesheet=FileRef(path="main.xsl")),
    )
    budget = reply_frame_budget(limits, operation)
    assert budget == (10 * 512 + 6 * 64 + 24 * (24 * 2**10) + 50 * (6 * 4096 + 512) + 4096)
    assert budget > 10 * 512 + 6 * 64 + 4096
    snapshot = make_snapshot(tmp_path)
    assert reply_frame_budget(limits, base_operation(snapshot)) == 512


def test_xslt_message_redaction_covers_paths_and_secret_assignments():
    message = (
        "open /Users/alice/private.txt ../Users/alice/private.txt "
        "./Users/alice/private.txt docs-/Users/alice/private.txt "
        "file:/Users/alice/private.xml C:/Users/alice/data.xml "
        "C:\\Users\\alice\\data.xml "
        "path:/Users/alice/x access_token=abc123 password: hunter2 "
        "client_secret=client-value refresh_token=refresh-value\n"
        'Authorization: Digest username="u", realm="r", nonce="n", '
        'uri="/Users/alice/x", response="abc"\n'
        "AUTHORIZATION: Bearer secret-token\n"
        "Authorization: Negotiate negotiated-token\n"
        "/Volumes/private /Applications/Secret.app /usr/local/private "
        "https://example.invalid/Users/alice "
        "https://example.com/home/index.html "
        "https://example.com/docs/var/1.2 "
        "https://host//Users/alice "
        "https://xn--r8jz45g.example/Users/alice "
        "https://example.test/a/b"
    )
    redacted = worker_main._bound_messages(
        [XsltPreviewMessage(text=message, terminate=False)], Limits()
    )
    assert redacted[0].text == (
        "open [redacted] ..[redacted] .[redacted] docs-[redacted] "
        "[redacted] [redacted] [redacted] path:[redacted] access_token=[redacted] "
        "password: [redacted] client_secret=[redacted] refresh_token=[redacted]\n"
        "Authorization: [redacted]\n"
        "AUTHORIZATION: [redacted]\n"
        "Authorization: [redacted]\n"
        "[redacted] [redacted] [redacted] "
        "https://example.invalid/Users/alice "
        "https://example.com/home/index.html "
        "https://example.com/docs/var/1.2 "
        "https://host//Users/alice "
        "https://xn--r8jz45g.example/Users/alice "
        "https://example.test/a/b"
    )


def test_xslt_sidecar_bounds_shrink_or_fail_within_the_reply_budget():
    limits = Limits(enforced=True, result_bytes=200, page_items=50, message_bytes=64)
    report = {
        "source": None,
        "target": {
            "counts": {"error": 20, "warning": 0},
            "suppressed_count": 0,
            "issues": [{"message": "x" * 40, "phase": "instance"} for _ in range(20)],
        },
    }
    worker_main._bound_validation_report(report, limits)
    assert len(report["target"]["issues"]) < 20
    assert report["target"]["suppressed_count"] == 20 - len(report["target"]["issues"])

    structural = {
        "available": True,
        "identity": "positional-expanded-name",
        "changes": [
            {
                "path": [{"name": "item", "index": index}],
                "kind": "changed",
                "before_digest": "a" * 64,
                "after_digest": "b" * 64,
            }
            for index in range(20)
        ],
        "total": 20,
        "truncated": False,
    }
    worker_main._bound_structural(structural, limits)
    assert structural["total"] == 20
    assert len(structural["changes"]) < 20
    assert structural["truncated"] is True

    messages = [XsltPreviewMessage(text="m" * 64, terminate=False) for _ in range(20)]
    with pytest.raises(ToolError, match="ipc_limit"):
        worker_main._bound_messages(messages, limits)
    small = Limits(enforced=True, result_bytes=2048, page_items=50, message_bytes=64)
    assert len(worker_main._bound_messages(messages[:4], small)) == 4

    tiny = Limits(enforced=True, result_bytes=1)
    with pytest.raises(ToolError, match="ipc_limit"):
        worker_main._bound_validation_report({"source": None, "target": None}, tiny)
    with pytest.raises(ToolError, match="ipc_limit"):
        worker_main._bound_validation_report(
            {"source": {"issues": []}, "target": {"issues": None}}, tiny
        )
    with pytest.raises(ToolError, match="ipc_limit"):
        worker_main._bound_structural(
            {"available": True, "changes": [], "total": 0, "truncated": False}, tiny
        )


SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"
SCHEMATRON_RULES = f"""<schema xmlns="{SCHEMATRON_NS}">
  <pattern id="p"><rule context="/root"><assert id="a" test="count(item) > 0">needs item</assert></rule></pattern>
</schema>""".encode()
SCHEMATRON_DOCUMENT = b"<root/>"
SCHEMATRON_REMOTE = f"""<schema xmlns="{SCHEMATRON_NS}">
  <include href="https://example.test/rules.sch"/>
</schema>""".encode()


def schematron_snapshot(tmp_path, files):
    from pyxsd.mcp.captures import CaptureFile, InputCapture

    manifest = []
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
        manifest.append(
            CaptureFile(name, __import__("hashlib").sha256(content).hexdigest(), len(content))
        )
    return InputCapture("workspace", 1, tmp_path, tuple(manifest))


def schematron_operation(snapshot, **changes):
    from pyxsd.mcp.worker_protocol import SchematronValidateOperation

    values = {
        "request_id": "schematron",
        "capture": workers.capture_to_wire(snapshot),
        "schema": FileRef(path="rules.sch"),
        "document": FileRef(path="document.xml"),
    }
    values.update(changes)
    return SchematronValidateOperation(**values)


def test_schematron_worker_success_is_native_and_exact(tmp_path):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = schematron_snapshot(
        tmp_path, {"rules.sch": SCHEMATRON_RULES, "document.xml": SCHEMATRON_DOCUMENT}
    )
    cache = SchemaCache(Limits(enforced=True))
    try:
        result = worker_main._execute_schematron(schematron_operation(snapshot), cache)
    finally:
        cache.close()

    assert result["outcome"]["valid"] is False
    assert result["outcome"]["counts"]["failed_assertions"] == 1
    svrl = base64.b64decode(result["svrl"])
    assert b"svrl:failed-assert" in svrl
    assert result["native_json"] is not None
    assert b'"valid": false' in base64.b64decode(result["native_json"])


def test_schematron_worker_faults_are_typed_and_redacted(tmp_path):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = schematron_snapshot(
        tmp_path,
        {
            "bad.sch": b"<schema",
            "rules.sch": SCHEMATRON_RULES,
            "remote.sch": SCHEMATRON_REMOTE,
            "document.xml": SCHEMATRON_DOCUMENT,
        },
    )
    cache = SchemaCache(Limits(enforced=True))
    try:
        cases = [
            (
                schematron_operation(snapshot, schema=FileRef(path="bad.sch")),
                "schematron_compile_error",
            ),
            (schematron_operation(snapshot, phase="missing"), "schematron_evaluation_error"),
            (schematron_operation(snapshot, schema=FileRef(path="remote.sch")), "resource_denied"),
        ]
        for operation, code in cases:
            with pytest.raises(ToolError) as raised:
                worker_main._execute_schematron(operation, cache)
            assert raised.value.fault.code == code
            assert "example.test" not in raised.value.fault.message
            assert "/Users" not in raised.value.fault.message
        with pytest.raises(ToolError) as missing:
            worker_main._execute_schematron(
                schematron_operation(snapshot, schema=FileRef(path="absent.sch")), cache
            )
        assert missing.value.fault.code == "not_found"
        assert "absent.sch" not in missing.value.fault.message
    finally:
        cache.close()


def test_schematron_worker_report_budget_and_output_faults(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache
    from pyxsd.schematron import SchematronSerializationError

    snapshot = schematron_snapshot(
        tmp_path, {"rules.sch": SCHEMATRON_RULES, "document.xml": b"<root><item/></root>"}
    )
    limits = Limits(enforced=True, output_bytes=16)
    cache = SchemaCache(limits)
    try:
        with pytest.raises(ToolError) as raised:
            worker_main._execute_schematron(schematron_operation(snapshot), cache)
        assert raised.value.fault.code == "limit_exceeded"
        assert raised.value.fault.details["budget"] == "output_bytes"

        class FakeReport:
            def to_svrl(self):
                raise SchematronSerializationError("/Users/alice/secret.report")

            to_json = mock.Mock(side_effect=AssertionError("native JSON must not be serialized"))

        class FakeSchema:
            def validate(self, *args, **kwargs):
                return FakeReport()

        monkeypatch.setattr(worker_main, "compile_schematron", lambda *args, **kwargs: FakeSchema())
        with pytest.raises(ToolError) as output:
            worker_main._execute_schematron(schematron_operation(snapshot), cache)
        assert output.value.fault.code == "schematron_output_error"
        assert "/Users" not in output.value.fault.message
        FakeReport.to_json.assert_not_called()

        class JsonReport:
            def to_svrl(self):
                return "<svrl/>"

            def to_json(self):
                raise SchematronSerializationError("/Users/alice/secret.json")

        class JsonSchema:
            def validate(self, *args, **kwargs):
                return JsonReport()

        monkeypatch.setattr(worker_main, "compile_schematron", lambda *args, **kwargs: JsonSchema())
        with pytest.raises(ToolError) as json_output:
            worker_main._execute_schematron(
                schematron_operation(snapshot, projection="native-json"), cache
            )
        assert json_output.value.fault.code == "schematron_output_error"
    finally:
        cache.close()


def test_schematron_policy_rejects_undeclared_host_and_remote_reads(tmp_path):
    from pyxsd.resource_policy import ResourcePolicyError

    snapshot = schematron_snapshot(
        tmp_path,
        {
            "rules.sch": SCHEMATRON_RULES,
            "document.xml": SCHEMATRON_DOCUMENT,
            "extra.sch": SCHEMATRON_RULES,
        },
    )
    policy = worker_main._SchematronResources(
        schematron_operation(snapshot), snapshot, Limits(enforced=True)
    )
    with pytest.raises(ResourcePolicyError):
        policy.read("/workspace/extra.sch", base=None, purpose="schema")
    with pytest.raises(ResourcePolicyError):
        policy.read("https://example.test/rules.sch", base=None, purpose="schema")
    with pytest.raises(ResourcePolicyError):
        policy.read("/Users/alice/rules.sch", base=None, purpose="schema")
    assert (
        policy.read("/workspace/rules.sch", base=None, purpose="schema").content == SCHEMATRON_RULES
    )


def test_schematron_fault_mapping_redacts_compile_locations():
    from pyxsd.schematron import SchematronCompileError, SchematronLimitError

    with pytest.raises(ToolError) as compile_fault:
        worker_main._raise_schematron_fault(
            SchematronCompileError("/Users/alice/private/rules.sch: bad"), "compile"
        )
    assert compile_fault.value.fault.code == "schematron_compile_error"
    assert "/Users" not in compile_fault.value.fault.message

    with pytest.raises(ToolError) as limit_fault:
        worker_main._raise_schematron_fault(
            SchematronLimitError("compile", "max_resources", 1, 2), "compile"
        )
    assert limit_fault.value.fault.code == "limit_exceeded"
    assert limit_fault.value.fault.details == {
        "stage": "compile",
        "budget": "max_resources",
        "configured": 1,
        "observed": 2,
    }


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("schema_limit", "limit_exceeded"),
        ("xml_limit", "limit_exceeded"),
        ("source_changed", "source_changed"),
        ("path_collision", "path_collision"),
        ("invalid_path", "invalid_argument"),
        ("unsafe_path", "invalid_argument"),
        ("dangerous_xml", "invalid_xml"),
        ("quota_exceeded", "quota_exceeded"),
        ("other", "resource_denied"),
    ],
)
def test_schematron_input_policy_faults_map_to_typed_codes(code, expected):
    from pyxsd.mcp.captures import InputPolicyError

    with pytest.raises(ToolError) as raised:
        worker_main._raise_schematron_fault(InputPolicyError(code, "denied"), "validate")
    assert raised.value.fault.code == expected


def test_schematron_fault_fallbacks_and_stageless_evaluation():
    from pyxsd.mcp.captures import InputPolicyError
    from pyxsd.schematron import SchematronEvaluationError

    wrapped = SchematronEvaluationError(
        "wrapped", cause=InputPolicyError("path_collision", "collision"), stage="documents"
    )
    with pytest.raises(ToolError) as collision:
        worker_main._raise_schematron_fault(wrapped, "validate")
    assert collision.value.fault.code == "path_collision"

    with pytest.raises(ToolError) as compile_phase:
        worker_main._raise_schematron_fault(PyXSDError("opaque"), "compile")
    assert compile_phase.value.fault.code == "schematron_compile_error"

    with pytest.raises(ToolError) as validate_phase:
        worker_main._raise_schematron_fault(PyXSDError("opaque"), "validate")
    assert validate_phase.value.fault.code == "invalid_xml"

    with pytest.raises(ToolError) as output_phase:
        worker_main._raise_schematron_fault(ValueError("opaque"), "output")
    assert output_phase.value.fault.code == "schematron_output_error"

    stageless = SchematronEvaluationError("opaque")
    with pytest.raises(ToolError) as evaluation:
        worker_main._raise_schematron_fault(stageless, "validate")
    assert evaluation.value.fault.code == "schematron_evaluation_error"
    assert evaluation.value.fault.details == {}


def test_schematron_policy_duplicate_and_file_url_branches(tmp_path):
    from pyxsd.mcp.captures import InputPolicyError
    from pyxsd.resource_policy import ResourcePolicyError

    snapshot = schematron_snapshot(
        tmp_path,
        {"rules.sch": SCHEMATRON_RULES, "document.xml": SCHEMATRON_DOCUMENT},
    )
    duplicate = schematron_operation(snapshot, resources=(FileRef(path="rules.sch"),))
    with pytest.raises(InputPolicyError) as collision:
        worker_main._SchematronResources(duplicate, snapshot, Limits(enforced=True))
    assert collision.value.code == "path_collision"

    policy = worker_main._SchematronResources(
        schematron_operation(snapshot), snapshot, Limits(enforced=True)
    )
    for source in (
        "file://host/workspace/rules.sch",
        "file:///workspace/rules.sch?query",
        "file:///workspace/rules.sch#fragment",
    ):
        with pytest.raises(ResourcePolicyError):
            policy.read(source, base=None, purpose="schema")


def test_schematron_outcome_bounds_findings_by_count_and_budget():
    from types import SimpleNamespace

    outcome = SimpleNamespace(
        kind="failed_assert",
        test="true()",
        message=SimpleNamespace(text="m"),
        context=SimpleNamespace(),
        pattern_id=None,
        rule_id=None,
        check_id=None,
        document_uri=None,
        flags=(),
        severity=None,
    )

    def fake_path(node):
        return "/root[1]"

    report = SimpleNamespace(
        outcomes=(outcome, outcome),
        failed_assertions=(outcome, outcome),
        successful_reports=(),
        is_valid=False,
        phase=None,
        resolved_phase=None,
    )
    original = worker_main.node_location_path
    worker_main.node_location_path = fake_path
    try:
        counted = worker_main._schematron_outcome(report, Limits(enforced=True, page_items=1))
        assert counted.findings_truncated is True
        assert len(counted.findings) == 1
        bounded = worker_main._schematron_outcome(report, Limits(enforced=True, result_bytes=16))
        assert bounded.findings_truncated is True
        assert bounded.findings == ()
    finally:
        worker_main.node_location_path = original


def test_schematron_native_json_output_limit_is_checked(tmp_path, monkeypatch):
    from pyxsd.mcp.cache import SchemaCache

    snapshot = schematron_snapshot(
        tmp_path, {"rules.sch": SCHEMATRON_RULES, "document.xml": SCHEMATRON_DOCUMENT}
    )

    class FakeReport:
        def to_svrl(self):
            return "x" * 10

        def to_json(self):
            return "y" * 20

    class FakeSchema:
        def validate(self, *args, **kwargs):
            return FakeReport()

    monkeypatch.setattr(worker_main, "compile_schematron", lambda *args, **kwargs: FakeSchema())
    cache = SchemaCache(Limits(enforced=True, output_bytes=15))
    try:
        with pytest.raises(ToolError) as raised:
            worker_main._execute_schematron(schematron_operation(snapshot), cache)
    finally:
        cache.close()
    assert raised.value.fault.code == "limit_exceeded"
    assert raised.value.fault.details["projection"] == "native-json"
