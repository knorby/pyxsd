"""Real clean-worker subprocesses preserve verdicts and lifecycle bounds."""

import hashlib
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio

from pyxsd.mcp.captures import CaptureFile, InputCapture
from pyxsd.mcp.config import Limits
from pyxsd.mcp.contracts import FileRef, SchemaRef
from pyxsd.mcp.errors import ToolError

XSD = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="root"><xs:complexType><xs:sequence><xs:element name="item" type="xs:int" minOccurs="0" maxOccurs="unbounded"/></xs:sequence></xs:complexType></xs:element></xs:schema>'


def test_xslt_pool_dispatch_uses_only_the_clean_role(tmp_path):
    from pyxsd.mcp import worker_protocol, workers
    from pyxsd.mcp.transforms import XsltTransformSpec

    async def scenario():
        pool = workers.WorkerPool(Limits())
        operation = worker_protocol.XsltPreviewOperation(
            request_id="xslt",
            capture=workers.capture_to_wire(InputCapture("workspace", 1, tmp_path, ())),
            transform=XsltTransformSpec(stylesheet=FileRef(path="missing.xsl")),
        )
        try:
            reply = await pool.run(operation, deadline=None)
            assert reply.role == "clean"
            assert reply.fault.code == "not_found"
            with pytest.raises(ToolError, match="Unsupported clean-worker operation"):
                await pool.run(operation.model_copy(update={"role": "execution"}), deadline=None)
        finally:
            await pool.aclose()

    anyio.run(scenario)


def make_snapshot(tmp_path: Path, *, large: bool = False):
    files = {"schema.xsd": XSD, "document.xml": b"<root><item>3</item></root>"}
    if large:
        files["large.xml"] = b"<root>" + b"<item>4</item>" * 200_000 + b"</root>"
    manifest = []
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
        manifest.append(CaptureFile(name, hashlib.sha256(content).hexdigest(), len(content)))
    return InputCapture("workspace", 1, tmp_path, tuple(manifest))


def parse_operation(workers, snapshot, request_id="request", document="document.xml"):
    return workers.ParseOperation(
        request_id=request_id,
        capture=workers.capture_to_wire(snapshot),
        schema_ref=SchemaRef(source=FileRef(path="schema.xsd")),
        document=FileRef(path=document),
        hints=(),
    )


def worker_pid(pool, operation):
    lane = pool._lane(operation)
    assert lane.worker is not None
    return lane.worker.process.pid


def test_real_worker_parses_discovers_and_recycles(tmp_path):
    from pyxsd.mcp import workers

    snapshot = make_snapshot(tmp_path)

    async def scenario():
        pool = workers.WorkerPool(Limits(enforced=True, workers=1, worker_operations=2))
        operation = parse_operation(workers, snapshot)
        try:
            first = await pool.run(operation, deadline=time.monotonic() + 10)
            assert first.status == "ok"
            assert first.result["root_present"] is True
            assert first.result["report"]["counts"] == {"error": 0, "warning": 0}
            pid = worker_pid(pool, operation)
            second = await pool.run(
                parse_operation(workers, snapshot, "second"), deadline=time.monotonic() + 10
            )
            assert second.operations == 2
            assert pool._lane(operation).worker is None
            await pool.run(
                parse_operation(workers, snapshot, "third"), deadline=time.monotonic() + 10
            )
            assert worker_pid(pool, operation) != pid
            dependencies = await pool.discover(
                snapshot, (SchemaRef(source=FileRef(path="schema.xsd")),)
            )
            assert [(item.path, item.digest is not None) for item in dependencies] == [
                ("schema.xsd", True)
            ]
        finally:
            await pool.aclose()
        with pytest.raises(ToolError, match="worker_closed"):
            await pool.run(operation, deadline=time.monotonic() + 1)

    anyio.run(scenario)


def test_worker_death_is_retryable_and_never_a_false_verdict(tmp_path):
    from pyxsd.mcp import workers

    snapshot = make_snapshot(tmp_path)

    async def scenario():
        pool = workers.WorkerPool(Limits(enforced=True, workers=1))
        operation = parse_operation(workers, snapshot)
        try:
            await pool.run(operation, deadline=time.monotonic() + 10)
            pid = worker_pid(pool, operation)
            os.kill(pid, signal.SIGKILL)
            with pytest.raises(ToolError, match="worker_died") as raised:
                await pool.run(operation, deadline=time.monotonic() + 2)
            assert raised.value.fault.retryable is True
            assert raised.value.fault.details.get("report") is None
            recovered = await pool.run(operation, deadline=time.monotonic() + 10)
            assert recovered.status == "ok"
            assert worker_pid(pool, operation) != pid
        finally:
            await pool.aclose()

    anyio.run(scenario)


def test_deadline_and_cancellation_terminate_work_and_allow_recovery(tmp_path):
    from pyxsd.mcp import workers

    snapshot = make_snapshot(tmp_path, large=True)

    async def scenario():
        pool = workers.WorkerPool(Limits(enforced=True, workers=1))
        small = parse_operation(workers, snapshot)
        large = parse_operation(workers, snapshot, "large", "large.xml")
        try:
            await pool.run(small, deadline=time.monotonic() + 10)
            lane = pool._lane(small)
            first_worker = lane.worker
            with pytest.raises(ToolError, match="deadline_exceeded"):
                await pool.run(large, deadline=time.monotonic() + 0.01)
            assert first_worker.process.returncode is not None
            assert lane.worker is None
            with anyio.CancelScope() as scope:

                async def cancel_inflight():
                    await anyio.sleep(0.01)
                    scope.cancel()

                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(cancel_inflight)
                    await pool.run(large, deadline=time.monotonic() + 30)
            assert scope.cancelled_caught
            recovered = await pool.run(small, deadline=time.monotonic() + 10)
            assert recovered.status == "ok"
            second_worker = lane.worker
            assert second_worker is not None
            assert second_worker.process.pid != first_worker.process.pid
        finally:
            await pool.aclose()

    anyio.run(scenario)


def test_queue_capacity_and_cancellation_release_slots(tmp_path):
    from pyxsd.mcp import workers

    snapshot = make_snapshot(tmp_path, large=True)

    async def scenario():
        pool = workers.WorkerPool(Limits(enforced=True, workers=1, worker_queue=1))
        first = parse_operation(workers, snapshot, "first", "large.xml")
        second = parse_operation(workers, snapshot, "second")

        async def occupy(operation):
            await pool.run(operation, deadline=time.monotonic() + 30)

        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(occupy, first)
                await anyio.wait_all_tasks_blocked()
                tasks.start_soon(occupy, second)
                await anyio.wait_all_tasks_blocked()
                with pytest.raises(ToolError, match="queue_overflow") as raised:
                    await pool.run(
                        parse_operation(workers, snapshot, "overflow"),
                        deadline=time.monotonic() + 1,
                    )
                assert raised.value.fault.retryable is True
                tasks.cancel_scope.cancel()
        assert pool.inflight == 0
        recovered = await pool.run(second, deadline=time.monotonic() + 10)
        assert recovered.status == "ok"
        await pool.aclose()

    anyio.run(scenario)


def test_repeated_parses_have_a_bounded_process_memory_plateau(tmp_path):
    from pyxsd.mcp import workers

    snapshot = make_snapshot(tmp_path)

    def rss_kib(pid):
        status = Path(f"/proc/{pid}/status")
        if status.exists():
            for line in status.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
        return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)]).strip())

    async def scenario():
        pool = workers.WorkerPool(Limits(enforced=True, workers=1, worker_operations=1000))
        operation = parse_operation(workers, snapshot)
        try:
            for _ in range(10):
                await pool.run(operation, deadline=time.monotonic() + 10)
            before = rss_kib(worker_pid(pool, operation))
            for _ in range(100):
                await pool.run(operation, deadline=time.monotonic() + 10)
            after = rss_kib(worker_pid(pool, operation))
            print(f"worker RSS after warmup={before} KiB after 100 parses={after} KiB")
            assert after <= before + 128 * 1024
        finally:
            await pool.aclose()

    anyio.run(scenario)


def test_default_disabled_limits_run_without_slots_or_deadline(tmp_path):
    from pyxsd.mcp import workers

    snapshot = make_snapshot(tmp_path)

    async def scenario():
        async with workers.WorkerPool(Limits()) as pool:
            assert pool._slots is None
            reply = await pool.run(parse_operation(workers, snapshot), deadline=None)
            assert reply.status == "ok"
            assert pool._dynamic

    anyio.run(scenario)


def test_schematron_pool_dispatch_is_clean_only(tmp_path):
    from pyxsd.mcp import worker_protocol, workers

    async def scenario():
        pool = workers.WorkerPool(Limits())
        operation = worker_protocol.SchematronValidateOperation(
            request_id="schematron",
            capture=workers.capture_to_wire(InputCapture("workspace", 1, tmp_path, ())),
            schema=FileRef(path="rules.sch"),
            document=FileRef(path="document.xml"),
        )
        try:
            reply = await pool.run(operation, deadline=None)
            assert reply.role == "clean"
            assert reply.fault is not None
            assert reply.fault.code == "not_found"
            with pytest.raises(ToolError, match="Unsupported clean-worker operation"):
                await pool.run(operation.model_copy(update={"role": "execution"}), deadline=None)
        finally:
            await pool.aclose()

    anyio.run(scenario)
