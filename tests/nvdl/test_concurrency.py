"""NVDL execution ownership: same-program overlap, partial evidence, dispatch.

A compiled program owns a non-reentrant run guard bound at the candidate
validator boundary.  Overlapping execution of one program (same or separate
plans) is rejected deterministically with ``NvdlConcurrencyError`` surfaced
as ``PipelineExecutionError.cause``, preserving D2 partial evidence.
Separate programs run independently, concurrent dispatch performs no
adapter or schema work, and sequential nested execution never
false-triggers: a nested child program has its own guard while the parent
candidate's guard is held.  Worker threads synchronize on barriers/events
with timeouts and abort them on failure so regressions fail fast instead
of hanging; no test sleeps.
"""

from __future__ import annotations

import io
import threading
from pathlib import Path

import pytest

import pyxsd.nvdl as nvdl
from pyxsd.exceptions import PyXSDError
from pyxsd.nvdl.adapters import (
    CandidateAdapterRegistry,
    NestedNvdlCandidateAdapter,
    PredefinedSchemaAdapter,
    RelaxNgCandidateAdapter,
    SchematronCandidateAdapter,
    XsdCandidateAdapter,
)
from pyxsd.nvdl.compiler import CandidateValidator
from pyxsd.pipeline import (
    ActionStatus,
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    SourceRef,
    Validity,
)
from pyxsd.pipeline.adapters import AdapterContext, AdapterInput
from pyxsd.xdm.nodes import XdmDocument

NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
XSD_ROOT_ITEM = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root"><xs:complexType>'
    '<xs:sequence><xs:element name="item" type="xs:string"/></xs:sequence>'
    "</xs:complexType></xs:element></xs:schema>"
)

ONE_DUTY_SCRIPT = (
    f'<rules xmlns="{NS}" startMode="m"><mode name="m">'
    f'<anyNamespace match="elements"><validate useMode="m"><schema>{XSD_ROOT_ITEM}</schema></validate></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)
TWO_DUTY_SCRIPT = (
    f'<rules xmlns="{NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements">'
    f'<validate useMode="m"><schema>{XSD_ROOT_ITEM}</schema></validate>'
    f'<validate useMode="m"><schema>{XSD_ROOT_ITEM}</schema></validate>'
    "</anyNamespace>"
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)
THREE_DUTY_SCRIPT = (
    f'<rules xmlns="{NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements">'
    f'<validate useMode="m"><schema>{XSD_ROOT_ITEM}</schema></validate>'
    f'<validate useMode="m"><schema>{XSD_ROOT_ITEM}</schema></validate>'
    '<reject message="third duty refuses"/>'
    "</anyNamespace>"
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def compile_text(text: str, **kwargs):
    return nvdl.compile(io.BytesIO(text.encode()), **kwargs)


def registry_with(xsd_adapter) -> CandidateAdapterRegistry:
    return CandidateAdapterRegistry(
        [
            PredefinedSchemaAdapter(),
            xsd_adapter,
            RelaxNgCandidateAdapter(),
            SchematronCandidateAdapter(),
            NestedNvdlCandidateAdapter(),
        ]
    )


def node_id(candidate) -> str:
    return f"nvdl/{candidate.candidate_id}"


def run_worker(fn, name: str):
    box: dict[str, object] = {}

    def target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # surfaced by assertions in the main thread
            box["error"] = exc

    thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()
    return thread, box


def finish_worker(thread, box):
    thread.join(timeout=10)
    assert not thread.is_alive(), "worker thread did not finish"
    assert "error" not in box, f"worker failed: {box.get('error')!r}"
    return box["result"]


# -- adapters ----------------------------------------------------------------------


class GatedXsdAdapter(XsdCandidateAdapter):
    """Blocks the owning worker inside its first real validation."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls: list[tuple[str, str]] = []
        self._gated = False

    def validate(self, candidate, context):
        thread_name = threading.current_thread().name
        self.calls.append((thread_name, candidate.candidate_id))
        if thread_name == "nvdl-owner" and not self._gated:
            self._gated = True
            self.entered.set()
            if not self.release.wait(timeout=10):
                raise AssertionError("gated validation was never released")
        return super().validate(candidate, context)


class BarrierXsdAdapter(XsdCandidateAdapter):
    """Rendezvouses concurrent validations, proving overlap is real."""

    def __init__(self) -> None:
        self.barrier = threading.Barrier(2)
        self._lock = threading.Lock()
        self.active = 0
        self.maximum = 0

    def validate(self, candidate, context):
        with self._lock:
            self.active += 1
            self.maximum = max(self.maximum, self.active)
        try:
            self.barrier.wait(timeout=10)
            return super().validate(candidate, context)
        except BaseException:
            self.barrier.abort()
            raise
        finally:
            with self._lock:
                self.active -= 1


class CountingXsdAdapter(XsdCandidateAdapter):
    def __init__(self) -> None:
        self.compile_calls: list = []
        self.validate_calls: list = []

    def compile(self, schema, context):
        self.compile_calls.append(schema)
        return super().compile(schema, context)

    def validate(self, candidate, context):
        self.validate_calls.append(candidate)
        return super().validate(candidate, context)


class FlakyXsdAdapter(XsdCandidateAdapter):
    """Fails exactly one numbered validation with a recorded instance."""

    def __init__(self, fail_on_call: int) -> None:
        self.fail_on_call = fail_on_call
        self.enabled = True
        self.calls: list[str] = []
        self.raised: RuntimeError | None = None

    def validate(self, candidate, context):
        self.calls.append(candidate.candidate_id)
        if self.enabled and len(self.calls) == self.fail_on_call:
            self.raised = RuntimeError("xsd validate boom")
            raise self.raised
        return super().validate(candidate, context)


# -- error surface -----------------------------------------------------------------


def test_concurrency_error_surface():
    from pyxsd.nvdl.errors import NvdlConcurrencyError, NvdlScriptError

    assert "NvdlConcurrencyError" in nvdl.__all__
    assert nvdl.NvdlConcurrencyError is NvdlConcurrencyError
    error = NvdlConcurrencyError("program busy", program_identity="program-1")
    assert isinstance(error, PyXSDError)
    assert not isinstance(error, NvdlScriptError)
    assert str(error) == "program busy"
    assert error.program_identity == "program-1"


# -- same-program overlapping execution --------------------------------------------


def test_overlapping_same_program_execution_is_rejected_at_candidate_boundary():
    adapter = GatedXsdAdapter()
    program = compile_text(TWO_DUTY_SCRIPT, adapters=registry_with(adapter))
    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    assert len(dispatch.candidates) == 2
    plan = program.compile_plan(document, dispatch=dispatch)
    first_id, second_id = (node_id(c) for c in dispatch.candidates)

    start = threading.Barrier(2)

    def owner_body():
        try:
            start.wait(timeout=10)
            return Pipeline().run(plan, document)
        except BaseException:
            adapter.release.set()  # abort the gate so nobody hangs
            start.abort()
            raise

    thread, box = run_worker(owner_body, "nvdl-owner")
    try:
        start.wait(timeout=10)
        assert adapter.entered.wait(timeout=10), "owner never reached validation"

        with pytest.raises(PipelineExecutionError) as caught:
            Pipeline().run(plan, document)

        error = caught.value
        assert type(error.cause) is nvdl.NvdlConcurrencyError
        assert error.cause.program_identity == program.identity
        assert error.action_id == first_id
        # Rejection happened at the candidate boundary: the concrete
        # adapter saw only the owning worker's in-flight validation.
        assert [name for name, _cid in adapter.calls] == ["nvdl-owner"]

        partial = error.partial_result
        assert partial.original_document is document
        assert partial.final_document is document
        failed = partial.actions[first_id]
        assert failed.status is ActionStatus.FAILED
        assert failed.validity is Validity.NOT_EVALUATED
        assert failed.cause is error.cause
        assert failed.native_reports == ()
        assert failed.views == ()
        assert failed.report.issues == ()
        assert first_id in partial.execution_order
        assert second_id not in partial.actions
        assert second_id not in partial.execution_order
        assert second_id not in partial.native_reports
    finally:
        adapter.release.set()

    result = finish_worker(thread, box)
    assert result.validity is Validity.VALID

    # The guard was released by both the owner and the rejected attempt:
    # the same plan runs cleanly afterwards.
    again = Pipeline().run(plan, document)
    assert again.validity is Validity.VALID


def test_separate_programs_run_concurrently_without_sharing_a_guard():
    adapter = BarrierXsdAdapter()
    registry = registry_with(adapter)
    first_program = compile_text(TWO_DUTY_SCRIPT, adapters=registry)
    second_program = compile_text(TWO_DUTY_SCRIPT, adapters=registry)
    assert first_program is not second_program

    first_document = pipeline_document("<root><item>x</item></root>")
    second_document = pipeline_document("<root><item>y</item></root>")
    first_plan = first_program.compile_plan(first_document)
    second_plan = second_program.compile_plan(second_document)

    def run(plan, document):
        try:
            return Pipeline().run(plan, document)
        except BaseException:
            adapter.barrier.abort()
            raise

    first_thread, first_box = run_worker(lambda: run(first_plan, first_document), "nvdl-first")
    second_thread, second_box = run_worker(lambda: run(second_plan, second_document), "nvdl-second")
    first_result = finish_worker(first_thread, first_box)
    second_result = finish_worker(second_thread, second_box)
    assert first_result.validity is Validity.VALID
    assert second_result.validity is Validity.VALID
    # Both validations really were inside the adapter at the same time:
    # a global/loader-wide guard would have deadlocked the barrier.
    assert adapter.maximum == 2


def test_direct_candidate_validator_without_guard_defaults_and_releases():
    program = compile_text(ONE_DUTY_SCRIPT)
    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    plan = program.compile_plan(document, dispatch=dispatch)
    node = plan.nodes[node_id(dispatch.candidates[0])]
    original = node.adapter
    assert isinstance(original, CandidateValidator)

    # Public-shape construction without an explicit guard remains valid and
    # enforces the exact-document binding before any guard acquisition.
    direct = CandidateValidator(
        original.candidate,
        original.compiled,
        original.adapter,
        document=original.document,
        config_digest=original.config_digest,
        loader=original.loader,
        limits=original.limits,
    )
    outcome = direct.validate(
        AdapterInput(document), AdapterContext(node_id(dispatch.candidates[0]))
    )
    assert outcome.validity is Validity.VALID

    other = pipeline_document("<root><item>z</item></root>")
    with pytest.raises(Exception, match="different original document"):
        direct.validate(AdapterInput(other), AdapterContext(node_id(dispatch.candidates[0])))


# -- operational-failure partial evidence and guard cleanup ------------------------


def test_operational_failure_preserves_exact_d2_partial_evidence():
    adapter = FlakyXsdAdapter(fail_on_call=2)
    program = compile_text(THREE_DUTY_SCRIPT, adapters=registry_with(adapter))
    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    assert len(dispatch.candidates) == 3
    plan = program.compile_plan(document, dispatch=dispatch)
    first_id, second_id, third_id = (node_id(c) for c in dispatch.candidates)

    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(plan, document)

    error = caught.value
    assert error.cause is adapter.raised
    assert error.action_id == second_id
    partial = error.partial_result
    assert partial.original_document is document
    assert partial.final_document is document

    completed = partial.actions[first_id]
    assert completed.status is ActionStatus.EXECUTED
    assert completed.validity is Validity.VALID
    assert len(completed.native_reports) == 1
    assert completed.native_reports[0] is not None
    assert len(completed.views) == 1
    assert completed.views[0] is not None
    assert partial.native_reports[first_id] == completed.native_reports

    failed = partial.actions[second_id]
    assert failed.status is ActionStatus.FAILED
    assert failed.validity is Validity.NOT_EVALUATED
    assert failed.cause is adapter.raised
    assert failed.native_reports == ()
    assert failed.report.issues == ()

    assert third_id not in partial.actions
    assert third_id not in partial.execution_order
    assert third_id not in partial.native_reports
    assert partial.execution_order == (first_id, second_id)

    # Guard cleanup on the failure path: disabling the fault lets the
    # identical plan run to completion (the third duty rejects normally).
    adapter.enabled = False
    rerun = Pipeline().run(plan, document)
    assert rerun.validity is Validity.INVALID
    assert rerun.actions[first_id].status is ActionStatus.EXECUTED


# -- concurrent dispatch -------------------------------------------------------------


def test_concurrent_dispatch_is_independent_equal_and_does_no_adapter_work():
    counting = CountingXsdAdapter()
    program = compile_text(ONE_DUTY_SCRIPT, adapters=registry_with(counting))
    assert len(counting.compile_calls) == 1
    assert counting.validate_calls == []

    document = pipeline_document("<root><item>x</item></root>")
    barrier = threading.Barrier(3)

    def dispatch_body():
        try:
            barrier.wait(timeout=10)
            return program.dispatch(document)
        except BaseException:
            barrier.abort()
            raise

    first_thread, first_box = run_worker(dispatch_body, "nvdl-dispatch-1")
    second_thread, second_box = run_worker(dispatch_body, "nvdl-dispatch-2")
    barrier.wait(timeout=10)
    first = finish_worker(first_thread, first_box)
    second = finish_worker(second_thread, second_box)

    assert first is not second
    assert first.identity == second.identity
    assert first.program_identity == second.program_identity == program.identity
    assert first.document is document and second.document is document
    assert [c.candidate_id for c in first.candidates] == [c.candidate_id for c in second.candidates]
    assert first.candidates[0] is not second.candidates[0]
    assert [s.section_id for s in first.sections.elements] == [
        s.section_id for s in second.sections.elements
    ]
    # Dispatch performed zero adapter-validation and zero schema-parse work:
    # compile calls are unchanged from program compilation and no candidate
    # was validated.
    assert len(counting.compile_calls) == 1
    assert counting.validate_calls == []


# -- nested execution: no false trigger, no merged child partial evidence ----------

SHARED_XSD = (
    f'<xs:schema xmlns:xs="{XSD_NS}">'
    '<xs:element name="outer"><xs:complexType><xs:sequence>'
    '<xs:element name="inner" minOccurs="0"/>'
    '<xs:element name="tail" type="xs:string" minOccurs="0"/>'
    "</xs:sequence></xs:complexType></xs:element>"
    '<xs:element name="inner"><xs:complexType><xs:sequence>'
    '<xs:element name="part" type="xs:string" minOccurs="0" maxOccurs="unbounded"/>'
    "</xs:sequence></xs:complexType></xs:element>"
    '<xs:element name="part" type="xs:string"/>'
    '<xs:element name="tail" type="xs:string"/>'
    "</xs:schema>"
)
CHILD_SCRIPT = (
    f'<rules xmlns="{NS}" startMode="c"><trigger ns="" nameList="part"/>'
    '<mode name="c"><anyNamespace match="elements">'
    '<validate schema="shared.xsd" useMode="c2"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace></mode>'
    '<mode name="c2"><anyNamespace match="elements">'
    '<validate schema="shared.xsd" useMode="c2"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace></mode></rules>'
)
PARENT_SCRIPT = (
    f'<rules xmlns="{NS}" startMode="m"><trigger ns="" nameList="inner tail"/>'
    '<mode name="m"><anyNamespace match="elements">'
    '<validate schema="shared.xsd" useMode="inner"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace></mode>'
    '<mode name="inner"><anyNamespace match="elements">'
    '<validate schema="child.nvdl" useMode="inner"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace></mode></rules>'
)


class RecordingXsdAdapter(XsdCandidateAdapter):
    def __init__(self, fail_on_call: int | None = None) -> None:
        self.fail_on_call = fail_on_call
        self.calls: list[tuple[str, str]] = []
        self.raised: RuntimeError | None = None

    def validate(self, candidate, context):
        self.calls.append((candidate.candidate_id, candidate.root.local_name))
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            self.raised = RuntimeError("child part boom")
            raise self.raised
        return super().validate(candidate, context)


def nested_program(tmp_path: Path, adapter):
    (tmp_path / "shared.xsd").write_text(SHARED_XSD, encoding="utf-8")
    (tmp_path / "child.nvdl").write_text(CHILD_SCRIPT, encoding="utf-8")
    parent = tmp_path / "parent.nvdl"
    parent.write_text(PARENT_SCRIPT, encoding="utf-8")
    program = nvdl.compile(str(parent), adapters=registry_with(adapter))
    document = pipeline_document(
        "<outer><inner><part>a</part><part>b</part></inner><tail>t</tail></outer>"
    )
    dispatch = program.dispatch(document)
    assert [c.root.local_name for c in dispatch.candidates] == ["outer", "inner", "tail"]
    return program, document, dispatch


def test_sequential_nested_execution_does_not_false_trigger_guard(tmp_path):
    adapter = RecordingXsdAdapter()
    program, document, dispatch = nested_program(tmp_path, adapter)
    result = Pipeline().run(program.compile_plan(document, dispatch=dispatch), document)
    assert result.validity is Validity.VALID
    # Outer duty, child duties, then the trailing nested duty all ran
    # sequentially while each parent candidate held only its own guard.
    assert [root for _cid, root in adapter.calls] == [
        "outer",
        "inner",
        "part",
        "part",
        "tail",
    ]


def test_nested_operational_failure_keeps_outer_evidence_without_merging_child(tmp_path):
    # XSD call order: outer(1), child inner(2), child part a(3), child
    # part b(4, fails).  The child's own partial result (its completed
    # inner/part-a duties and the failed part-b duty) belongs to the child
    # dispatch and must not be merged into the parent's native evidence.
    adapter = RecordingXsdAdapter(fail_on_call=4)
    program, document, dispatch = nested_program(tmp_path, adapter)
    plan = program.compile_plan(document, dispatch=dispatch)
    outer_id, nested_id, tail_id = (node_id(c) for c in dispatch.candidates)

    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(plan, document)

    error = caught.value
    # The original child cause is preserved unwrapped by the nested adapter.
    assert error.cause is adapter.raised
    assert type(error.cause) is RuntimeError
    assert not isinstance(error.cause, nvdl.NvdlConcurrencyError)
    assert error.action_id == nested_id

    partial = error.partial_result
    assert partial.original_document is document
    assert partial.final_document is document

    completed = partial.actions[outer_id]
    assert completed.status is ActionStatus.EXECUTED
    assert completed.validity is Validity.VALID
    assert len(completed.native_reports) == 1
    assert completed.native_reports[0] is not None

    failed = partial.actions[nested_id]
    assert failed.status is ActionStatus.FAILED
    assert failed.validity is Validity.NOT_EVALUATED
    assert failed.cause is adapter.raised
    # No fabricated report for the failed nested action.
    assert failed.native_reports == ()
    assert failed.views == ()
    assert failed.report.issues == ()
    assert partial.native_reports[nested_id] == ()

    assert tail_id not in partial.actions
    assert tail_id not in partial.execution_order

    # Child partial identities existed (inner, part a, part b) but none of
    # them were merged or relabeled into parent evidence.
    child_ids = [cid for cid, _root in adapter.calls[1:]]
    assert len(child_ids) == 3
    parent_keys = set(partial.actions) | set(partial.execution_order) | set(partial.native_reports)
    for child_id in child_ids:
        assert f"nvdl/{child_id}" not in parent_keys
