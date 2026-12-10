"""Offline runner for the pinned Jing NVDL corpus (D4 Task 9).

``load_cases`` parses the vendored catalog locally and extracts every
script, instance, and embedded resource as the exact source byte slice
from the catalog file (no re-serialization, no network).
``CorpusResourcePolicy`` serves those bytes in memory and parses strictly.
``run_case`` compiles correct scripts through the public NVDL API, expects
incorrect scripts to raise ``NvdlScriptError``, and runs every instance
through an ordinary D2 plan, keeping script, validity, and operational
outcomes distinct.

The optional differential (``run_jing_case``) writes one case to a
temporary directory and invokes an explicit Jing executable with argument
arrays only: ``[exe, script]`` classifies the script (exit 0 loads,
exit 1 is rejected, anything else is operational) and
``[exe, script, instance]`` classifies each instance the same way, which
mirrors the exit codes of Jing's ``Driver``.
"""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pyxsd.nvdl as nvdl
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.nvdl.errors import NvdlScriptError
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    SourceRef,
    Validity,
)
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

__all__ = [
    "CorpusResourcePolicy",
    "JingCase",
    "JingInstance",
    "JingOutcome",
    "compare_outcomes",
    "configured_jing_executable",
    "load_cases",
    "run_case",
    "run_jing_case",
]

ScriptOutcome = Literal["correct", "script-error", "operational"]
InstanceOutcome = Literal["valid", "invalid", "operational"]


@dataclass(frozen=True, slots=True)
class JingInstance:
    """One valid/invalid instance expectation from the catalog."""

    name: str
    expected: str
    xml: bytes


@dataclass(frozen=True, slots=True)
class JingCase:
    """One catalog test case: a script, its named resources, its instances."""

    index: int
    name: str
    script_expected: str
    script: bytes
    resources: tuple[tuple[str, bytes], ...]
    instances: tuple[JingInstance, ...]


@dataclass(frozen=True, slots=True)
class JingOutcome:
    """Script, validity, and operational outcomes kept separate."""

    case_name: str
    script_outcome: str
    instance_outcomes: tuple[str, ...]
    detail: str = ""


@dataclass(slots=True)
class _ElementRecord:
    tag: str
    start: int
    tag_end: int
    end: int
    end_tag_start: int | None
    self_closing: bool


def _tag_end(data: bytes, start: int) -> int:
    """Return the index of the ``>`` closing the tag that starts at ``start``."""
    quote: int | None = None
    index = start
    while index < len(data):
        byte = data[index]
        if quote is not None:
            if byte == quote:
                quote = None
        elif byte in (34, 39):
            quote = byte
        elif byte == 62:
            return index
        index += 1
    raise ValueError("unterminated tag")


def _element_records(data: bytes) -> list[_ElementRecord]:
    """Record byte ranges for every element, in document order."""
    records: list[_ElementRecord] = []
    stack: list[_ElementRecord] = []
    parser = expat.ParserCreate()

    def on_start(name: str, attrs: dict) -> None:
        start = parser.CurrentByteIndex
        tag_end = _tag_end(data, start)
        record = _ElementRecord(name, start, tag_end, -1, None, data[tag_end - 1 : tag_end] == b"/")
        records.append(record)
        stack.append(record)

    def on_end(name: str) -> None:
        record = stack.pop()
        if record.self_closing:
            record.end = record.tag_end + 1
        else:
            record.end_tag_start = parser.CurrentByteIndex
            record.end = data.index(b">", record.end_tag_start) + 1

    parser.StartElementHandler = on_start
    parser.EndElementHandler = on_end
    parser.Parse(data, True)
    return records


def load_cases(path: Path) -> tuple[JingCase, ...]:
    """Load every catalog case with byte-exact scripts, resources, and instances."""
    data = path.read_bytes()
    root = ET.fromstring(data)
    if root.tag != "testSuite":
        raise ValueError(f"expected a testSuite catalog, found {root.tag!r}")
    records = _element_records(data)
    record_of = {id(element): record for element, record in zip(root.iter(), records, strict=True)}

    def byte_slice(element: ET.Element) -> bytes:
        record = record_of[id(element)]
        return data[record.start : record.end]

    def single_child(element: ET.Element, what: str) -> ET.Element:
        children = list(element)
        if len(children) != 1:
            raise ValueError(f"{what} must have exactly one child element")
        return children[0]

    cases: list[JingCase] = []
    for index, test_case in enumerate(root):
        if test_case.tag != "testCase":
            raise ValueError(f"expected a testCase, found {test_case.tag!r}")
        case_name = f"case-{index:02d}"
        wrappers = [child for child in test_case if child.tag in ("correct", "incorrect")]
        if len(wrappers) != 1:
            raise ValueError(f"{case_name}: expected exactly one script wrapper")
        wrapper = wrappers[0]
        script = byte_slice(single_child(wrapper, f"{case_name} script"))
        resources: list[tuple[str, bytes]] = []
        seen: set[str] = set()
        instances: list[JingInstance] = []
        for child in test_case:
            if child.tag == "resource":
                name = child.get("name")
                if name is None:
                    raise ValueError(f"{case_name}: resource requires a name")
                if name in seen:
                    raise ValueError(f"{case_name}: duplicate resource name {name!r}")
                seen.add(name)
                children = list(child)
                if children:
                    content = byte_slice(single_child(child, f"{case_name} resource {name}"))
                else:
                    record = record_of[id(child)]
                    content = (
                        data[record.tag_end + 1 : record.end_tag_start]
                        if not record.self_closing
                        else b""
                    )
                resources.append((name, content))
            elif child is wrapper:
                continue
            elif child.tag in ("valid", "invalid"):
                instances.append(
                    JingInstance(
                        name=f"{case_name}/{child.tag}/{len(instances)}",
                        expected=child.tag,
                        xml=byte_slice(single_child(child, f"{case_name} instance")),
                    )
                )
            else:
                raise ValueError(f"{case_name}: unknown catalog child {child.tag!r}")
        cases.append(
            JingCase(
                index=index,
                name=case_name,
                script_expected=wrapper.tag,
                script=script,
                resources=tuple(resources),
                instances=tuple(instances),
            )
        )
    return tuple(cases)


class CorpusResourcePolicy:
    """In-memory, local-only policy serving one case's named resources."""

    def __init__(self, resources: dict[str, bytes]) -> None:
        self._resources = dict(resources)
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        """Return the named resource by exact name or by basename; never fetch."""
        self.reads.append((source, base, purpose))
        for key in (source, source.rsplit("/", 1)[-1]):
            if key in self._resources:
                return ResourceData(f"nvdl-corpus/{key.rsplit('/', 1)[-1]}", self._resources[key])
        raise ResourcePolicyError(f"unknown local corpus resource {source!r}")

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        """Parse strictly with fixed local limits, recording namespace evidence."""
        return parse_with_namespaces(
            io.BytesIO(data.content),
            context,
            policy=XmlParserPolicy.strict(),
            limits=XmlLimits(max_bytes=1_000_000, max_depth=64, max_elements=100_000),
        )


def _pipeline_document(xml: bytes) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml)),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def run_case(case: JingCase) -> JingOutcome:
    """Compile the script and run every instance through the public D4 API."""
    policy = CorpusResourcePolicy(dict(case.resources))
    try:
        program = nvdl.compile(io.BytesIO(case.script), resource_policy=policy)
    except NvdlScriptError as exc:
        return JingOutcome(case.name, "script-error", (), f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        return JingOutcome(case.name, "operational", (), f"{type(exc).__name__}: {exc}")
    outcomes: list[str] = []
    details: list[str] = []
    for instance in case.instances:
        try:
            document = _pipeline_document(instance.xml)
            result = Pipeline().run(program.compile_plan(document), document)
            outcomes.append("valid" if result.validity is Validity.VALID else "invalid")
        except Exception as exc:
            outcomes.append("operational")
            details.append(f"{instance.name}: {type(exc).__name__}: {exc}")
    return JingOutcome(case.name, "correct", tuple(outcomes), "; ".join(details))


def configured_jing_executable() -> Path | None:
    """Return the explicit ``PYXSD_JING`` executable path, when set."""
    value = os.environ.get("PYXSD_JING")
    return Path(value) if value else None


def _invoke(argv: list[str], timeout: float) -> tuple[int | None, str]:
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return completed.returncode, completed.stderr


def _operational_detail(code: int | None, stderr: str) -> str:
    return f"exit {code}: {stderr.strip()}" if code is not None else stderr


def _jing_script_verdict(executable: Path, script_path: Path, timeout: float) -> tuple[str, str]:
    code, stderr = _invoke([str(executable), str(script_path)], timeout)
    if code == 0:
        return "correct", ""
    if code == 1:
        return "script-error", stderr.strip()
    return "operational", _operational_detail(code, stderr)


def _jing_instance_verdict(
    executable: Path, script_path: Path, instance: JingInstance, timeout: float
) -> tuple[str, str]:
    try:
        ET.fromstring(instance.xml)
    except ET.ParseError as exc:
        return "operational", f"malformed instance: {exc}"
    instance_path = script_path.parent / f"instance-{instance.name.rsplit('/', 1)[-1]}.xml"
    instance_path.write_bytes(instance.xml)
    code, stderr = _invoke([str(executable), str(script_path), str(instance_path)], timeout)
    if code == 0:
        return "valid", ""
    if code == 1:
        return "invalid", ""
    return "operational", _operational_detail(code, stderr)


def run_jing_case(executable: Path, case: JingCase, *, timeout: float = 30.0) -> JingOutcome:
    """Run one case through an explicit Jing executable using local files only."""
    with tempfile.TemporaryDirectory(prefix="pyxsd-jing-") as temporary:
        base = Path(temporary)
        for name, content in case.resources:
            (base / name).write_bytes(content)
        script_path = base / "script.nvdl"
        script_path.write_bytes(case.script)
        script_outcome, detail = _jing_script_verdict(executable, script_path, timeout)
        if script_outcome != "correct":
            return JingOutcome(case.name, script_outcome, (), detail)
        outcomes: list[str] = []
        details: list[str] = []
        for instance in case.instances:
            verdict, verdict_detail = _jing_instance_verdict(
                executable, script_path, instance, timeout
            )
            outcomes.append(verdict)
            if verdict == "operational":
                details.append(f"{instance.name}: {verdict_detail}")
        return JingOutcome(case.name, "correct", tuple(outcomes), "; ".join(details))


def compare_outcomes(offline: JingOutcome, jing: JingOutcome) -> tuple[str, ...]:
    """Describe every disagreement between offline and Jing outcomes."""
    mismatches: list[str] = []
    if offline.case_name != jing.case_name:
        mismatches.append(f"case {offline.case_name!r} != {jing.case_name!r}")
    if offline.script_outcome != jing.script_outcome:
        mismatches.append(
            f"{offline.case_name}: script outcome {jing.script_outcome!r}"
            f" != offline {offline.script_outcome!r}"
        )
    if len(offline.instance_outcomes) != len(jing.instance_outcomes):
        mismatches.append(
            f"{offline.case_name}: instance count {len(jing.instance_outcomes)}"
            f" != offline {len(offline.instance_outcomes)}"
        )
    for position, (expected, actual) in enumerate(
        zip(offline.instance_outcomes, jing.instance_outcomes, strict=False)
    ):
        if expected != actual:
            mismatches.append(
                f"{offline.case_name}: instance {position} outcome {actual!r}"
                f" != offline {expected!r}"
            )
    return tuple(mismatches)
