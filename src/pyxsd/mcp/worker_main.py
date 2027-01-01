"""Isolated clean-worker entry point; stdout carries only bounded JSON frames."""

import argparse
import base64
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from typing import BinaryIO, Literal, NoReturn, Protocol, cast
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import url2pathname
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException
from elementpath.exceptions import ElementPathError

from pydantic import JsonValue
from pyxsd import parse as parse_document
from pyxsd.binding import ParseModes
from pyxsd.document import Document
from pyxsd.exceptions import PyXSDError, ValidationError
from pyxsd.introspection import (
    describe_component,
    describe_schema,
    find_components,
    related_components,
)
from pyxsd.locations import IssueLocation
from pyxsd.namespaces import NamespaceContext
from pyxsd.relaxng import RelaxNGElement, RelaxNGLimitError, RelaxNGSchema
from pyxsd.relaxng.datatypes import DatatypeRegistrationError, UnsupportedDatatypeError
from pyxsd.relaxng.introspection import (
    RelaxNGComponentDescription,
)
from pyxsd.relaxng.introspection import (
    describe_component as relaxng_describe_component,
)
from pyxsd.relaxng.introspection import (
    describe_schema as relaxng_describe_schema,
)
from pyxsd.relaxng.introspection import (
    find_components as relaxng_find_components,
)
from pyxsd.relaxng.introspection import (
    related_components as relaxng_related_components,
)
from pyxsd.relaxng.resources import ResourceDependency
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.resource_refs import classify_resource
from pyxsd.schema_base import SchemaBase
from pyxsd.schema_context import last_components, remember_components
from pyxsd.schematron import (
    SchematronCompileError,
    SchematronCompileLimits,
    SchematronEvaluationError,
    SchematronLimitError,
    SchematronOutcome,
    SchematronReport,
    SchematronSerializationError,
    SchematronValidationLimits,
)
from pyxsd.schematron import compile as compile_schematron
from pyxsd.schematron.model import node_location_path
from pyxsd.source_spans import SourceIndex
from pyxsd.validation import ValidationReport
from pyxsd.xdm import XdmArray, XdmFunction, XdmMap, XdmSequence
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy, XmlTreeLimitError
from pyxsd.xslt import ExecutionLimits, ResultEntry, XsltInvocationError, XsltProcessor
from pyxsd.xslt.errors import (
    ERROR_NAMESPACE,
    IMPLEMENTATION_BUDGET_CODE,
    XsltDynamicError,
    XsltError,
)
from pyxsd.xslt.results import ResultShapeError, TransformationResult
from pyxsd.xslt.runtime.builder import build_result_tree
from pyxsd.xslt.serialization import Serializer

from .cache import (
    CompiledSchema,
    CompileRequest,
    SchemaCache,
    _closure_policy,
    require_complete_schema,
    require_xsd_schema,
)
from .captures import CaptureDependency, InputCapture, InputPolicyError, InputResourcePolicy
from .config import Limits
from .contracts import BatchValidationItem, SchemaRef, ToolFault
from .encoding import encode_value
from .errors import ToolError
from .redaction import redact_xslt_diagnostic, redact_xslt_json
from .safe_io import validate_paths
from .schematron import (
    SchematronCounts,
    SchematronFinding,
    SchematronValidationOutcome,
)
from .structural import compare_elements
from .worker_protocol import (
    BatchParseOperation,
    ComparisonOperation,
    DescribeOperation,
    DiscoverOperation,
    DocumentJsonSchemaOperation,
    ExportDataOperation,
    ExportOperation,
    FindOperation,
    ImportDataOperation,
    ModelOperation,
    Operation,
    ParseOperation,
    PipelineOperation,
    QueryOperation,
    RecordsOperation,
    SchematronValidateOperation,
    StructuralDiffOperation,
    WorkerConfig,
    WorkerReply,
    XIncludeOperation,
    XsltPreviewMessage,
    XsltPreviewOperation,
    XsltPreviewResult,
    XsltSerialization,
    XsltSerializedResult,
    decode_frame,
    decode_operation,
    encode_frame,
    reply_frame_budget,
)
from .workers import capture_from_wire

_EXTERNAL_XPATH = re.compile(
    r"(?:^|[^\w.-])(?:[A-Za-z_][\w.-]*:)?"
    r"(?:doc|document|collection|uri-collection|json-doc|unparsed-text|unparsed-text-lines)\s*\("
)
_PARSER_POSITION = re.compile(r"line (\d+), column (\d+)")
_RELAXNG_COMPONENT_KINDS = frozenset(
    {"grammar", "define", "pattern", "name-class", "datatype", "route", "resource"}
)
_XSLT_CAPTURE_ORIGIN = "https://capture.invalid/"
_MALFORMED_CANDIDATE = "Candidate is not well-formed XML"


class _XsltMessageLike(Protocol):
    @property
    def text(self) -> str: ...

    @property
    def terminate(self) -> bool: ...


def _xslt_uri(path: str) -> str:
    return _XSLT_CAPTURE_ORIGIN + quote(path)


class _XsltResources(InputResourcePolicy):
    """Resolve virtual URIs exclusively to declared capture entries."""

    def __init__(
        self, operation: XsltPreviewOperation, capture: InputCapture, limits: Limits
    ) -> None:
        super().__init__(capture, limits)
        declared = (operation.transform.stylesheet, *operation.transform.resources)
        self._uris = {_xslt_uri(ref.path): ref.path for ref in declared}
        if not set(self._uris.values()).issubset(item.path for item in capture.files):
            raise ToolError("not_found", "Declared stylesheet resource not found")

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        uri = urljoin(base or "", source)
        path = self._uris.get(uri)
        if path is None:
            raise ResourcePolicyError("Resource is not declared in the stylesheet capture")
        data = super().read(path, base=None, purpose="instance" if purpose == "text" else purpose)
        if purpose != "text":
            self.parse(data, NamespaceContext())
        return ResourceData(uri, data.content)


class _SchematronResources(InputResourcePolicy):
    """Admit only the schema, instance, and declared Schematron resources."""

    def __init__(
        self, operation: SchematronValidateOperation, capture: InputCapture, limits: Limits
    ) -> None:
        super().__init__(capture, limits)
        declared = (
            operation.schema.path,
            operation.document.path,
            *(ref.path for ref in operation.resources),
        )
        try:
            validate_paths(declared, limits)
        except ToolError as error:
            raise InputPolicyError(error.fault.code, "Invalid Schematron input paths") from error
        present = {item.path for item in capture.files}
        if not set(declared).issubset(present):
            raise ToolError("not_found", "Declared Schematron input not found")
        self._declared = frozenset(declared)

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        if source.startswith("file:"):
            parts = urlsplit(source)
            if parts.netloc or parts.query or parts.fragment:
                raise ResourcePolicyError("Schematron file URL is not a capture path")
            source = url2pathname(parts.path)
        if classify_resource(source).kind == "remote":
            raise ResourcePolicyError("Remote Schematron resources are denied")
        path = self._path(source, base)
        if path not in self._declared:
            raise ResourcePolicyError("Resource is not declared in the Schematron capture")
        return super().read(path, base=None, purpose=purpose)


def _schematron_uri(path: str) -> str:
    return "/workspace/" + path


def _schematron_text(text: str, maximum: int | None) -> str:
    redacted = redact_xslt_diagnostic(text)
    if maximum is None:
        return redacted
    return redacted.encode("utf-8")[:maximum].decode("utf-8", errors="ignore")


def _schematron_optional(text: str | None, maximum: int | None) -> str | None:
    return None if text is None else _schematron_text(text, maximum)


def _schematron_finding(outcome: SchematronOutcome, limits: Limits) -> SchematronFinding:
    """Redact and bound one native outcome preview before it crosses the IPC."""
    message = outcome.message
    return SchematronFinding(
        kind=outcome.kind,
        test=_schematron_text(outcome.test, limits.message_bytes),
        message=_schematron_text("" if message is None else message.text, limits.message_bytes),
        context=_schematron_text(node_location_path(outcome.context), limits.path_bytes) or "/",
        pattern_id=_schematron_optional(outcome.pattern_id, limits.message_bytes),
        rule_id=_schematron_optional(outcome.rule_id, limits.message_bytes),
        check_id=_schematron_optional(outcome.check_id, limits.message_bytes),
        document_uri=_schematron_optional(outcome.document_uri, limits.message_bytes),
        flags=tuple(_schematron_text(flag, limits.message_bytes) for flag in outcome.flags),
        severity=_schematron_optional(outcome.severity, limits.message_bytes),
    )


def _schematron_findings_budget(limits: Limits) -> int | None:
    if limits.result_bytes is None:
        return None
    # Leave room for the report artifact references and provenance inside one
    # response, which carries both structured content and a text mirror.
    return max(0, limits.result_bytes // 4)


def _schematron_outcome(report: SchematronReport, limits: Limits) -> SchematronValidationOutcome:
    findings: list[SchematronFinding] = []
    truncated = False
    budget = _schematron_findings_budget(limits)
    used = 2
    for outcome in report.outcomes:
        if limits.page_items is not None and len(findings) >= limits.page_items:
            truncated = True
            break
        finding = _schematron_finding(outcome, limits)
        size = _json_size(finding.model_dump(mode="json")) + 1
        if budget is not None and used + size > budget:
            truncated = True
            break
        findings.append(finding)
        used += size
    return SchematronValidationOutcome(
        valid=report.is_valid,
        phase=report.phase,
        resolved_phase=report.resolved_phase,
        counts=SchematronCounts(
            outcomes=len(report.outcomes),
            failed_assertions=len(report.failed_assertions),
            successful_reports=len(report.successful_reports),
        ),
        findings=tuple(findings),
        findings_truncated=truncated,
    )


def _schematron_max_outcomes(limits: Limits) -> int | None:
    """Derive a conservative retained-outcome count from existing budgets.

    One outcome carries a compiled test, message text, context path, optional
    document URI, identifiers, and flags.  Four ``message_bytes`` slots plus
    512 bytes of structural overhead is a conservative per-outcome allowance;
    the operator's ``collected_issues`` cap remains an independent ceiling.
    """
    candidates: list[int] = []
    if limits.collected_issues is not None:
        candidates.append(limits.collected_issues)
    if limits.output_bytes is not None:
        per_outcome = 512 + 4 * (limits.message_bytes or 0)
        candidates.append(limits.output_bytes // per_outcome)
    if not candidates:
        return None
    return max(0, min(candidates))


def _schematron_validation_limits(limits: Limits) -> SchematronValidationLimits:
    """Map the operation budgets onto native Schematron work budgets.

    ``max_sequence_items`` uses the configured XML element budget: every
    native ``visit-each`` or schema-parameter sequence is bounded by the same
    document-size posture.  ``execution.max_output_bytes`` uses the operation's
    output byte budget.  MCP has no configured native step/frame/document
    count, so those execution fields retain their native defaults or ``None``
    and the operation deadline remains the wall-clock bound.
    """
    return SchematronValidationLimits(
        max_outcomes=_schematron_max_outcomes(limits),
        max_sequence_items=limits.xml_elements,
        execution=ExecutionLimits(max_output_bytes=limits.output_bytes),
    )


def _check_schematron_report(name: str, content: bytes, limits: Limits) -> None:
    maximum = limits.output_bytes
    if maximum is None:
        return
    if len(content) > maximum:
        raise ToolError(
            "limit_exceeded",
            "Schematron report exceeds the output budget",
            details={
                "budget": "output_bytes",
                "configured": maximum,
                "observed": len(content),
                "projection": name,
            },
        )


def _raise_schematron_fault(error: BaseException, phase: str) -> NoReturn:
    """Map native failure classes to redacted operational faults, never verdicts."""
    cause = error
    nested = getattr(cause, "cause", None)
    while isinstance(nested, BaseException):
        cause = nested
        nested = getattr(cause, "cause", None)
    if isinstance(cause, InputPolicyError):
        if cause.code in ("schema_limit", "xml_limit"):
            raise ToolError(
                "limit_exceeded",
                "Schematron input limit exceeded",
                details={"code": cause.code},
            ) from error
        if cause.code == "source_changed":
            raise ToolError(
                "source_changed", "Schematron input changed during capture", retryable=True
            ) from error
        if cause.code == "path_collision":
            raise ToolError(
                "path_collision", "Schematron input paths collide", details={"code": cause.code}
            ) from error
        if cause.code in ("invalid_path", "unsafe_path"):
            raise ToolError("invalid_argument", "Schematron input path is not admitted") from error
        if cause.code == "dangerous_xml":
            raise ToolError("invalid_xml", "Schematron XML is not admitted") from error
        if cause.code == "quota_exceeded":
            raise ToolError("quota_exceeded", "Schematron input byte budget exceeded") from error
        raise ToolError("resource_denied", "Schematron input policy denied a resource") from error
    if isinstance(cause, ResourcePolicyError):
        raise ToolError("resource_denied", "Schematron resource access denied") from error
    if isinstance(error, SchematronLimitError):
        raise ToolError(
            "limit_exceeded",
            "Schematron work limit exceeded",
            details={
                "stage": error.stage,
                "budget": error.budget,
                "configured": error.configured,
                "observed": error.observed,
            },
        ) from error
    if isinstance(error, SchematronCompileError):
        raise ToolError(
            "schematron_compile_error",
            "Schematron schema could not be compiled",
            details={"stage": "compile"},
        ) from error
    if isinstance(error, SchematronEvaluationError):
        details: dict[str, JsonValue] = {}
        if error.stage is not None:
            details["stage"] = error.stage
        raise ToolError(
            "schematron_evaluation_error", "Schematron evaluation failed", details=details
        ) from error
    if isinstance(error, SchematronSerializationError):
        raise ToolError(
            "schematron_output_error",
            "Schematron report could not be serialized",
            details={"stage": "output"},
        ) from error
    if phase == "compile":
        raise ToolError(
            "schematron_compile_error",
            "Schematron schema could not be compiled",
            details={"stage": "compile"},
        ) from error
    if phase == "output":
        raise ToolError(
            "schematron_output_error",
            "Schematron report could not be serialized",
            details={"stage": "output"},
        ) from error
    raise ToolError(
        "invalid_xml", "Schematron instance XML could not be read", details={"stage": phase}
    ) from error


def _execute_schematron(
    operation: SchematronValidateOperation, cache: SchemaCache
) -> dict[str, JsonValue]:
    """Compile once, validate once, and project only the native report."""
    capture = capture_from_wire(operation.capture)
    phase = "compile"
    try:
        resources = _SchematronResources(operation, capture, cache.limits)
        schema = compile_schematron(
            _schematron_uri(operation.schema.path),
            resource_policy=resources,
            limits=SchematronCompileLimits(max_resources=cache.limits.schema_closure_files),
        )
        phase = "validate"
        report = schema.validate(
            _schematron_uri(operation.document.path),
            phase=operation.phase,
            parameters=dict(operation.parameters),
            resource_policy=resources,
            limits=_schematron_validation_limits(cache.limits),
        )
        phase = "output"
        # Native validation has no report-byte budget; retained outcome
        # count/sequence/execution work is bounded above.  Serialize and check
        # one projection at a time so a report that already exceeds
        # output_bytes never triggers native JSON serialization.  A single
        # oversized native message can still allocate before these checks;
        # that residual native-contract boundary is documented, not claimed
        # as absolute pre-allocation safety.
        svrl = report.to_svrl().encode("utf-8")
        _check_schematron_report("svrl", svrl, cache.limits)
        svrl_data = base64.b64encode(svrl).decode("ascii")
        del svrl
        native_json_data: str | None = None
        if operation.projection == "native-json":
            native_json = report.to_json().encode("utf-8")
            _check_schematron_report("native-json", native_json, cache.limits)
            native_json_data = base64.b64encode(native_json).decode("ascii")
            del native_json
        return {
            "outcome": _schematron_outcome(report, cache.limits).model_dump(mode="json"),
            "svrl": svrl_data,
            "native_json": native_json_data,
        }
    except ToolError:
        raise
    except (
        InputPolicyError,
        ResourcePolicyError,
        SchematronLimitError,
        SchematronCompileError,
        SchematronEvaluationError,
        SchematronSerializationError,
        PyXSDError,
        ET.ParseError,
        ValueError,
        TypeError,
        LookupError,
    ) as error:
        _raise_schematron_fault(error, phase)


def _xslt_serialized(entry: ResultEntry) -> XsltSerializedResult:
    text, params = entry.serialized, entry.effective_serialization
    assert text is not None and params is not None  # Native stylesheet delivery.
    return XsltSerializedResult(
        text=text,
        data=base64.b64encode(Serializer.encode(text, params)).decode("ascii"),
        serialization=XsltSerialization(
            method=params.method,
            encoding=params.encoding,
            indent=params.indent,
            omit_xml_declaration=params.omit_xml_declaration,
            byte_order_mark=params.byte_order_mark,
        ),
    )


def _raise_xslt_fault(error: BaseException, phase: str) -> NoReturn:
    """Keep only safe engine diagnostics; never relay authored values or paths."""
    cause = error
    while isinstance(cause, XsltError) and cause.cause is not None:
        cause = cause.cause
    if isinstance(cause, InputPolicyError):
        fault = _operational_fault(cause, "resource_denied", None)
        raise ToolError(
            fault.code, "XSLT capture resource rejected", details={"code": cause.code}
        ) from error
    if isinstance(cause, ResourcePolicyError):
        raise ToolError("resource_denied", "XSLT resource access denied") from error
    if isinstance(error, XsltInvocationError):
        raise ToolError("invalid_argument", "Invalid XSLT invocation") from error
    if isinstance(error, XsltError):
        phase = error.phase or phase
        code = (error.expanded_code or "").removeprefix(f"{{{ERROR_NAMESPACE}}}")
        if code == IMPLEMENTATION_BUDGET_CODE:
            raise ToolError(
                "limit_exceeded",
                "XSLT execution limit exceeded",
                details={"phase": phase, "code": code},
            ) from error
        details: dict[str, JsonValue] = {"phase": phase}
        if re.fullmatch(r"[A-Z]{4}[0-9]{4}", code):
            details["code"] = code
        raise ToolError(f"xslt_{phase}_error", "XSLT failed", details=details) from error
    raise ToolError(f"xslt_{phase}_error", "XSLT failed", details={"phase": phase}) from error


def _xslt_source(
    operation: XsltPreviewOperation, capture: InputCapture, cache: SchemaCache, version: str
) -> tuple[tuple[XdmDocument, ...], ET.Element | None, dict[str, JsonValue] | None]:
    if operation.document is None:
        return (), None, None
    path = operation.document.path
    policy = InputResourcePolicy(capture, cache.limits)
    try:
        data = policy.read(path, base=None, purpose="instance")
        root = policy.parse(data, NamespaceContext())
        uri = _xslt_uri(path)
        source = XdmDocument.parse(data.content, document_uri=uri, source_name=uri)
    except (FileNotFoundError, PyXSDError, ET.ParseError) as error:
        if isinstance(error, InputPolicyError):
            _raise_xslt_fault(error, "source")
        raise ToolError("invalid_xml", "XSLT source XML could not be read") from error
    if operation.source_schema is not None:
        with _xslt_schema(operation, operation.source_schema, cache, version, "source") as schema:
            document = _schema_parse(schema, data.source_id)
        if not document.is_valid:
            raise ToolError("invalid_source", "XSLT source document failed schema validation")
        return (source,), root, _xslt_report(document.report, cache.limits)
    return (source,), root, None


@contextmanager
def _xslt_schema(
    operation: XsltPreviewOperation,
    ref: SchemaRef,
    cache: SchemaCache,
    version: str,
    stage: Literal["source", "target"],
) -> Iterator[CompiledSchema]:
    """Lease a complete schema and keep authored paths out of operational faults."""
    with ExitStack() as stack:
        try:
            schema = stack.enter_context(cache.acquire(_for_schema(operation, ref, version)))
            require_complete_schema(schema)
            yield schema
        except ToolError as error:
            raise ToolError(error.fault.code, f"XSLT {stage} schema rejected") from error
        except ResultShapeError:
            raise
        except PyXSDError as error:
            fault = _operational_fault(error, "invalid_schema", None)
            raise ToolError(fault.code, f"XSLT {stage} schema rejected") from error


def _xslt_report(report: ValidationReport, limits: Limits) -> dict[str, JsonValue]:
    data = cast(dict[str, JsonValue], redact_xslt_json(cast(JsonValue, report.to_dict())))
    issues = cast(list[JsonValue], data["issues"])
    retained = issues[: limits.page_items]
    data["issues"] = retained
    dropped = len(issues) - len(retained)
    data["suppressed_count"] = report.suppressed_count + dropped
    if dropped and isinstance(data.get("diagnostics_complete"), bool):
        data["diagnostics_complete"] = False
    return data


def _json_size(value: JsonValue) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )


def _bound_validation_report(report: dict[str, JsonValue], limits: Limits) -> None:
    """Keep source/target reports inside the bounded IPC sidecar budget."""
    budget = limits.result_bytes
    if budget is None or _json_size(report) <= budget:
        return
    while True:
        shrank = False
        for stage in ("source", "target"):
            section = report.get(stage)
            if not isinstance(section, dict):
                continue
            issues = section.get("issues")
            if not isinstance(issues, list) or not issues:
                continue
            keep = len(issues) // 2
            dropped = len(issues) - keep
            section["suppressed_count"] = cast(int, section.get("suppressed_count", 0)) + dropped
            section["issues"] = issues[:keep]
            if isinstance(section.get("diagnostics_complete"), bool):
                section["diagnostics_complete"] = False
            shrank = True
        if not shrank:
            break
        if _json_size(report) <= budget:
            return
    raise ToolError("ipc_limit", "XSLT validation report exceeds the reply budget")


def _bound_structural(
    structural: dict[str, JsonValue] | None, limits: Limits
) -> dict[str, JsonValue] | None:
    """Keep a structural diff inside the bounded IPC sidecar budget."""
    budget = limits.result_bytes
    if structural is None or budget is None or _json_size(structural) <= budget:
        return structural
    changes = structural.get("changes")
    while isinstance(changes, list) and changes:
        keep = len(changes) // 2
        structural["changes"] = changes[:keep]
        structural["truncated"] = True
        if _json_size(structural) <= budget:
            return structural
        changes = structural["changes"]
    raise ToolError("ipc_limit", "XSLT structural diff exceeds the reply budget")


def _bound_messages(
    messages: Iterable[_XsltMessageLike], limits: Limits
) -> list[XsltPreviewMessage]:
    """Redact, then bound native messages inside one bounded reply sidecar."""
    retained: list[XsltPreviewMessage] = []
    for message in messages:
        text = redact_xslt_diagnostic(message.text)
        if limits.message_bytes is not None:
            text = text.encode("utf-8")[: limits.message_bytes].decode("utf-8", errors="ignore")
        retained.append(XsltPreviewMessage(text=text, terminate=message.terminate))
    budget = limits.result_bytes
    if (
        budget is not None
        and _json_size([message.model_dump(mode="json") for message in retained]) > budget
    ):
        raise ToolError("ipc_limit", "XSLT messages exceed the reply budget")
    return retained


def _check_xslt_secondaries(entries: Mapping[str, ResultEntry], limits: Limits) -> None:
    """Apply the existing result-count and path budgets to logical result URIs."""
    if limits.page_items is not None and len(entries) > limits.page_items:
        raise ToolError(
            "limit_exceeded",
            "XSLT result count exceeds its budget",
            details={
                "budget": "page_items",
                "configured": limits.page_items,
                "observed": len(entries),
            },
        )
    if limits.path_bytes is not None:
        for uri in entries:
            size = len(uri.encode("utf-8"))
            if size > limits.path_bytes:
                raise ToolError(
                    "limit_exceeded",
                    "XSLT result URI exceeds its budget",
                    details={
                        "budget": "path_bytes",
                        "configured": limits.path_bytes,
                        "observed": size,
                    },
                )


def _check_xslt_principal(sequence: XdmSequence) -> None:
    # Native document delivery can flatten arrays; a raw function item is never XML.
    if any(isinstance(item, (XdmArray, XdmMap, XdmFunction)) for item in sequence):
        raise ResultShapeError("Target schema validation requires a document result")


def _xslt_target(
    result: TransformationResult,
    operation: XsltPreviewOperation,
    ref: SchemaRef,
    cache: SchemaCache,
    version: str,
) -> tuple[bool, dict[str, JsonValue]]:
    entry = result.principal_entry
    try:
        _ = result.principal_tree
    except ResultShapeError:
        # JSON/adaptive stylesheet delivery may omit the document view. Build
        # it only after serialization so it cannot change the native bytes.
        try:
            tree = build_result_tree(entry.raw, output_uri=entry.output_uri)
        except XsltDynamicError as error:
            raise ResultShapeError("Target schema validation requires a document result") from error
        result = replace(result, principal_entry=replace(entry, tree=tree))
    with _xslt_schema(operation, ref, cache, version, "target") as schema:
        try:
            document = result._to_document(schema, uri=None, capture=False)
        except ValidationError as error:
            return False, _xslt_report(error.report, cache.limits)
        return True, _xslt_report(document.report, cache.limits)


def _xslt_candidate_xml(
    principal: XsltSerializedResult,
) -> tuple[bool | None, ET.Element | None, str | None]:
    if principal.serialization.method not in {"xml", "xhtml"}:
        return None, None, "Candidate serialization is not XML"
    try:
        # Inspect the serialized markup, which can differ from the raw XDM
        # tree. A DOCTYPE identifier is inert here: never load external
        # subsets or expand entities. Only the native output budget applies.
        root = DefusedET.fromstring(
            principal.text, forbid_dtd=False, forbid_entities=True, forbid_external=True
        )
        return True, root, None
    except DefusedXmlException:
        return None, None, "Candidate XML cannot be inspected safely"
    except ET.ParseError:
        return False, None, _MALFORMED_CANDIDATE


def _execute_xslt(
    operation: XsltPreviewOperation, cache: SchemaCache, version: str
) -> dict[str, JsonValue]:
    capture = capture_from_wire(operation.capture)
    spec = operation.transform
    source, source_root, source_report = _xslt_source(operation, capture, cache, version)
    phase = "static"
    try:
        resources = _XsltResources(operation, capture, cache.limits)
        stylesheet = XsltProcessor(
            resource_policy=resources, remote_resource_policy=resources
        ).compile(_xslt_uri(spec.stylesheet.path), static_parameters=spec.static_parameters)
        phase = "dynamic"
        overrides = {
            key.replace("_", "-"): value
            for key, value in spec.model_dump(
                include={"method", "encoding", "indent", "omit_xml_declaration"}, exclude_none=True
            ).items()
        }
        result = stylesheet.transform(
            *source,
            parameters=spec.parameters,
            initial_template=spec.initial_template,
            initial_mode=spec.initial_mode,
            output_uri=spec.output_uri,
            principal_serialization=overrides,
            limits=ExecutionLimits(max_output_bytes=cache.limits.output_bytes),
            _check_principal=_check_xslt_principal if operation.target_schema is not None else None,
        )
        _check_xslt_secondaries(result.secondary, cache.limits)
        valid, target_report = (
            (None, None)
            if operation.target_schema is None
            else _xslt_target(result, operation, operation.target_schema, cache, version)
        )
        principal = _xslt_serialized(result.principal_entry)
        well_formed, candidate_root, reason = _xslt_candidate_xml(principal)
        report: dict[str, JsonValue] = {"source": source_report, "target": target_report}
        if well_formed is False:
            report["fault"] = ToolFault(
                code="invalid_xml", message=_MALFORMED_CANDIDATE
            ).model_dump(mode="json")
        _bound_validation_report(report, cache.limits)
        structural: dict[str, JsonValue] | None = None
        if source_root is not None:
            structural = (
                {"available": False, "reason": reason}
                if candidate_root is None
                else compare_elements(source_root, candidate_root, limit=cache.limits.page_items)
            )
        structural = _bound_structural(structural, cache.limits)
        return cast(
            dict[str, JsonValue],
            XsltPreviewResult(
                principal=principal,
                secondary={uri: _xslt_serialized(entry) for uri, entry in result.secondary.items()},
                messages=_bound_messages(result.messages, cache.limits),
                valid=valid,
                well_formed=well_formed,
                report=report,
                structural_diff=structural,
            ).model_dump(mode="json"),
        )
    except ResultShapeError as error:
        raise ToolError(
            "xslt_validation_error",
            "Target schema validation requires a document result",
            details={"phase": "validation", "code": "result_shape"},
        ) from error
    except (PyXSDError, ValueError, ET.ParseError, LookupError) as error:
        _raise_xslt_fault(error, phase)


def _read_frame(stream: BinaryIO, max_bytes: int | None) -> bytes:
    """Bound allocation before JSON decoding; excess input terminates the channel."""
    frame = stream.readline() if max_bytes is None else stream.readline(max_bytes + 1)
    if max_bytes is not None and len(frame) > max_bytes:
        raise ToolError("ipc_limit", "Worker input exceeds its byte limit")
    return frame


def _for_schema(
    operation: Operation, schema_ref: SchemaRef, processor_version: str
) -> CompileRequest:
    return CompileRequest(
        capture=capture_from_wire(operation.capture),
        schema_ref=schema_ref,
        hints=getattr(operation, "hints", ()),
        processor_version=processor_version,
    )


def _schema_parse(schema: CompiledSchema, path: str) -> Document:
    """Parse one instance through the schema's public, language-native method.

    MCP validation and queries need only the lexical tree and the verdict.
    RELAX NG therefore parses with ``typed=False``: evidence and pattern
    capture are never computed, while names, attributes, text, and source
    occurrences stay available. XSD parsing keeps its existing semantics.
    """
    if isinstance(schema, RelaxNGSchema):
        return schema.parse(path, typed=False)
    return schema.parse(path)


def _instance_read_error(
    operation: ParseOperation | QueryOperation | BatchParseOperation,
    path: str,
    cache: SchemaCache,
) -> BaseException | None:
    """Re-read only the instance to classify a hinted parse failure.

    ``pyxsd.parse`` reads the instance before it resolves and compiles the
    instance's schema hint, but reports both stages as ``PyXSDError``. When
    that combined call fails, this preflight parse runs only when needed: if
    the instance itself is unreadable or malformed, the failure is an instance
    outcome; otherwise the hint's schema stage owns it.
    """
    policy = InputResourcePolicy(capture_from_wire(operation.capture), cache.limits)
    try:
        data = policy.read(path, base=None, purpose="instance")
        policy.parse(data, NamespaceContext())
    except (FileNotFoundError, InputPolicyError, PyXSDError, ET.ParseError) as exc:
        return exc
    return None


def _parse_without_schema(
    operation: ParseOperation | QueryOperation | BatchParseOperation,
    document_path: str,
    cache: SchemaCache,
) -> Document:
    """Parse an instance through its own schema-location hint.

    Schema discovery/compilation failures are schema-acquisition outcomes;
    only an independent instance read/parse failure proves an instance error.
    """
    policy = InputResourcePolicy(capture_from_wire(operation.capture), cache.limits)
    path = "/workspace/" + document_path
    try:
        document = parse_document(
            path,
            mode=ParseModes.LAX_NAMESPACED,
            resource_policy=policy,
        )
    except (FileNotFoundError, InputPolicyError, PyXSDError, ET.ParseError) as exc:
        instance_error = _instance_read_error(operation, path, cache)
        if instance_error is not None:
            code = "not_found" if _missing_file(instance_error) else "invalid_xml"
            _raise_operational(instance_error, code, cache.limits.message_bytes)
        code = "not_found" if _missing_file(exc) else "invalid_schema"
        _raise_operational(exc, code, cache.limits.message_bytes)
    require_complete_schema(cast(CompiledSchema, document.schema))
    return document


def _parse(
    operation: ParseOperation | QueryOperation, cache: SchemaCache, processor_version: str
) -> Document:
    if operation.schema_ref is None:
        return _parse_without_schema(operation, operation.document.path, cache)
    request = _for_schema(operation, operation.schema_ref, processor_version)
    with ExitStack() as stack:
        try:
            schema = stack.enter_context(cache.acquire(request))
            require_complete_schema(schema)
        except (InputPolicyError, PyXSDError) as exc:
            _raise_operational(exc, "invalid_schema", cache.limits.message_bytes)
        return _schema_parse(schema, "/workspace/" + operation.document.path)


def _page(total: int, offset: int, returned: int) -> dict[str, JsonValue]:
    return {
        "returned": returned,
        "truncated": offset + returned < total,
        "total": total,
    }


def _report(document: Document, operation: ParseOperation) -> dict[str, JsonValue]:
    data = cast(dict[str, JsonValue], document.report.to_dict())
    issues = cast(list[JsonValue], data["issues"])
    if operation.full_report:
        return {
            "report": data,
            "page": _page(len(issues), 0, len(issues)),
            "root_present": document.root is not None,
        }
    end = None if operation.issue_limit is None else operation.issue_offset + operation.issue_limit
    page_issues = issues[operation.issue_offset : end]
    data["issues"] = page_issues
    page = _page(len(issues), operation.issue_offset, len(page_issues))
    counts = cast(dict[str, JsonValue], data["counts"])
    page["total"] = int(cast(int, counts["error"])) + int(cast(int, counts["warning"]))
    return {
        "report": data,
        "page": page,
        "root_present": document.root is not None,
    }


def _missing_file(exc: BaseException) -> bool:
    """Whether a parser error wraps a vanished instance file, not bad XML."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, FileNotFoundError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _parse_batch(
    operation: BatchParseOperation, cache: SchemaCache, processor_version: str
) -> dict[str, JsonValue]:
    if (
        cache.limits.corpus_max_files is not None
        and len(operation.items) > cache.limits.corpus_max_files
    ):
        raise ToolError("invalid_argument", "Batch exceeds the operator file budget")
    items: list[dict[str, JsonValue] | None] = [None] * len(operation.items)
    groups: dict[str, list[int]] = {}
    present = {file.path for file in operation.capture.files}
    for index, current in enumerate(operation.items):
        required = [(current.document.path, "document")]
        if current.schema_ref is not None:
            required.append((current.schema_ref.source.path, "schema"))
            required.extend(
                (file.path, "schema")
                for file in current.schema_ref.options.namespace_schemas.values()
            )
        absent = [(path, role) for path, role in required if path not in present]
        if absent:
            missing = sorted({path for path, _role in absent})
            path, role = absent[0]
            items[index] = _batch_fault(
                current,
                "not_found",
                "Required input is missing: " + path,
                cache,
                details={"role": role, "path": path, "missing": [str(path) for path in missing]},
            )
            continue
        key = (
            "hint"
            if current.schema_ref is None
            else json.dumps(current.schema_ref.model_dump(mode="json"), sort_keys=True)
        )
        groups.setdefault(key, []).append(index)
    for indexes in groups.values():
        schema_ref = operation.items[indexes[0]].schema_ref
        document: Document
        if schema_ref is None:
            for index in indexes:
                current = operation.items[index]
                try:
                    document = _parse_without_schema(operation, current.document.path, cache)
                except ToolError as exc:
                    items[index] = _batch_fault(
                        current,
                        exc.fault.code,
                        exc.fault.message,
                        cache,
                        details=exc.fault.details or None,
                    )
                    continue
                items[index] = _batch_outcome(current, document)
            continue
        request = _for_schema(operation, schema_ref, processor_version)
        with ExitStack() as stack:
            try:
                schema = stack.enter_context(cache.acquire(request))
                require_complete_schema(schema)
            except ToolError as exc:
                for index in indexes:
                    current = operation.items[index]
                    items[index] = _batch_fault(current, exc.fault.code, exc.fault.message, cache)
                continue
            except (InputPolicyError, PyXSDError) as exc:
                fault = _operational_fault(exc, "invalid_schema", cache.limits.message_bytes)
                for index in indexes:
                    items[index] = _batch_fault(
                        operation.items[index],
                        fault.code,
                        fault.message,
                        cache,
                        details=fault.details or None,
                    )
                continue
            for index in indexes:
                current = operation.items[index]
                try:
                    document = _schema_parse(schema, "/workspace/" + current.document.path)
                except (FileNotFoundError, InputPolicyError, PyXSDError) as exc:
                    code = "not_found" if _missing_file(exc) else "invalid_xml"
                    fault = _operational_fault(exc, code, cache.limits.message_bytes)
                    items[index] = _batch_fault(
                        current, fault.code, fault.message, cache, details=fault.details or None
                    )
                    continue
                items[index] = _batch_outcome(current, document)
    return {"items": cast(list[JsonValue], items)}


def _batch_fault(
    item: BatchValidationItem,
    code: str,
    message: str,
    cache: SchemaCache,
    *,
    details: dict[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    fault: dict[str, JsonValue] = {
        "code": code,
        "message": message[: cache.limits.message_bytes],
    }
    if details is not None:
        fault["details"] = details
    return {
        "document": {"path": item.document.path},
        "valid": None,
        "counts": None,
        "report": None,
        "fault": fault,
    }


def _batch_outcome(item: BatchValidationItem, document: Document) -> dict[str, JsonValue]:
    counts = cast(
        dict[str, JsonValue], cast(dict[str, JsonValue], document.report.to_dict())["counts"]
    )
    invalid = int(cast(int, counts["error"])) > 0
    return {
        "document": {"path": item.document.path},
        "valid": not invalid,
        "counts": counts,
        "report": cast(dict[str, JsonValue], document.report.to_dict()) if invalid else None,
        "fault": None,
    }


def _error_code_counts(report: dict[str, object]) -> dict[str, int]:
    issues = report.get("issues", [])
    if not isinstance(issues, list):
        return {}
    counts: Counter[str] = Counter()
    for issue in issues:
        if isinstance(issue, dict) and issue.get("severity") == "error":
            code = issue.get("code")
            if isinstance(code, str):
                counts[code] += 1
    return dict(sorted(counts.items()))


def _probe_summary(report: dict[str, object]) -> dict[str, JsonValue]:
    counts = report.get("counts")
    error_count = 0
    warning_count = 0
    if isinstance(counts, dict):
        error_count = int(cast(int, counts.get("error", 0)))
        warning_count = int(cast(int, counts.get("warning", 0)))
    return {
        "error_count": error_count,
        "warning_count": warning_count,
        "codes": cast(JsonValue, _error_code_counts(report)),
    }


def _has_prefixed_unknown_head(report: dict[str, object]) -> bool:
    issues = report.get("issues", [])
    if not isinstance(issues, list):
        return False
    for issue in issues:
        if not isinstance(issue, dict) or issue.get("code") != "unknown-substitution-head":
            continue
        details = issue.get("details")
        if isinstance(details, dict) and details.get("prefixed") is True:
            return True
    return False


def _bounded_probe_message(message: str, cache: SchemaCache) -> str:
    limits = getattr(cache, "limits", None)
    maximum = getattr(limits, "message_bytes", None)
    if maximum is None or len(message.encode("utf-8")) <= maximum:
        return message
    return message.encode("utf-8")[:maximum].decode("utf-8", errors="ignore")


def _namespace_probe(
    operation: DescribeOperation,
    cache: SchemaCache,
    processor_version: str,
    current_report: dict[str, object],
) -> dict[str, JsonValue]:
    """Compile the same schema with strict namespaces and compare measured evidence."""
    if operation.schema_ref.options.namespaces != "legacy":
        return {}
    if not _has_prefixed_unknown_head(current_report):
        return {}
    strict_options = operation.schema_ref.options.model_copy(update={"namespaces": "strict"})
    strict_ref = operation.schema_ref.model_copy(update={"options": strict_options})
    request = _for_schema(operation, strict_ref, processor_version)
    alternative: dict[str, object]
    try:
        with cache.acquire(request) as schema:
            alternative = schema.report.to_dict()
    except ToolError as exc:
        return {
            "status": "error",
            "fault": {
                "code": exc.fault.code,
                "message": _bounded_probe_message(exc.fault.message, cache),
                "details": cast(JsonValue, exc.fault.details),
            },
        }
    except PyXSDError as exc:
        return {
            "status": "error",
            "fault": {
                "code": "invalid_schema",
                "message": _bounded_probe_message(str(exc), cache),
                "details": {},
            },
        }
    current_summary = _probe_summary(current_report)
    alternative_summary = _probe_summary(alternative)
    current_codes = cast(dict[str, int], current_summary["codes"])
    alternative_codes = cast(dict[str, int], alternative_summary["codes"])
    introduced = sorted(set(alternative_codes) - set(current_codes))
    resolved = sorted(set(current_codes) - set(alternative_codes))
    probe: dict[str, JsonValue] = {
        "status": "ok",
        "current": current_summary,
        "alternative": alternative_summary,
        "introduced_codes": cast(JsonValue, introduced),
        "resolved_codes": cast(JsonValue, resolved),
    }
    head_code = "unknown-substitution-head"
    measured_improvement = (
        current_codes.get(head_code, 0) > alternative_codes.get(head_code, 0)
        and int(cast(int, alternative_summary["error_count"]))
        < int(cast(int, current_summary["error_count"]))
        and not introduced
    )
    if measured_improvement:
        probe["recommendation"] = {
            "schema_ref": encode_value(strict_ref),
            "explanation": (
                "Strict namespaces resolved the prefixed substitution head without "
                "introducing another issue code."
            ),
        }
    return probe


def _relaxng_origin_order(origin: object) -> tuple[str, str, tuple[tuple[str, int], ...], str]:
    """Order authored origins deterministically without object identity."""
    location = getattr(origin, "location", None)
    if location is None:
        return (getattr(origin, "source_id", ""), "", (), "")
    return (
        getattr(origin, "source_id", ""),
        location.source or "",
        tuple((step.name, step.index) for step in location.path),
        location.attribute or "",
    )


def _relaxng_component_json(component: RelaxNGComponentDescription) -> dict[str, JsonValue]:
    """Expose only RELAX NG component fields, never XSD declaration stand-ins."""
    return {
        "id": component.id,
        "kind": component.kind,
        "name": component.name,
        "namespace": component.namespace,
        "location": encode_value(component.location),
        "origins": [
            {
                "source_id": origin.source_id,
                "location": encode_value(origin.location),
            }
            for origin in sorted(component.origins, key=_relaxng_origin_order)
        ],
        "owner_id": component.owner_id,
        "pattern_kind": component.pattern_kind,
        "name_class": component.name_class,
        "datatype_library": component.datatype_library,
        "datatype_name": component.datatype_name,
        "datatype_parameters": [[name, value] for name, value in component.datatype_parameters],
        "synthetic": component.synthetic,
    }


def _relaxng_dependency_json(dependency: ResourceDependency) -> dict[str, JsonValue]:
    """Summarize one canonical resource without inventing file sizes."""
    return {
        "path": dependency.canonical_id,
        "digest": dependency.content_sha256,
        "purpose": dependency.purpose,
        "references": len(dependency.references),
    }


def _relaxng_start_ids(schema: RelaxNGSchema) -> list[str]:
    """Return stable start-route IDs; an invalid grammar has no routes."""
    return [] if schema.report.has_errors else list(schema.projection.roots)


def _describe_relaxng(operation: DescribeOperation, schema: RelaxNGSchema) -> dict[str, JsonValue]:
    """Describe starts, patterns, datatypes, routes, and dependencies truthfully."""
    description = relaxng_describe_schema(schema)
    if operation.view in ("compact", "full"):
        try:
            stub = schema.stub(
                compact=operation.view == "compact",
                component_ids=operation.component_ids or None,
                depth=operation.depth,
            )
        except KeyError as exc:
            raise ToolError("not_found", "Schema component not found") from exc
        return {"view": operation.view, "stub": stub}
    starts = _relaxng_start_ids(schema)
    by_id = {component.id: component for component in description.components}
    entry_source = "/workspace/" + operation.schema_ref.source.path
    entry_starts = [
        route_id
        for route_id in starts
        if (component := by_id.get(route_id)) is not None
        and component.location is not None
        and component.location.source == entry_source
    ]
    result: dict[str, JsonValue] = {
        "view": operation.view,
        "starts": cast(JsonValue, starts),
        "entry_starts": cast(JsonValue, entry_starts),
        "start_patterns": cast(JsonValue, list(description.start_ids)),
        "counts": cast(
            JsonValue,
            dict(sorted(Counter(item.kind for item in description.components).items())),
        ),
        "dependencies": cast(
            JsonValue,
            [_relaxng_dependency_json(item) for item in description.dependencies],
        ),
    }
    if operation.view == "constraints" or operation.component_ids:
        selected_ids = operation.component_ids or tuple(starts)
        try:
            selected = [relaxng_describe_component(schema, item) for item in selected_ids]
        except KeyError as exc:
            raise ToolError("not_found", "Schema component not found") from exc
        page = selected[
            operation.offset : None
            if operation.limit is None
            else operation.offset + operation.limit
        ]
        result["components"] = cast(JsonValue, [_relaxng_component_json(item) for item in page])
        result["page"] = _page(len(selected), operation.offset, len(page))
    return result


def _find_relaxng(operation: FindOperation, schema: RelaxNGSchema) -> dict[str, JsonValue]:
    """Search the compiled RELAX NG inventory with XSD-compatible paging."""
    try:
        if operation.component_id is not None:
            seed = relaxng_describe_component(schema, operation.component_id)
            found = (
                seed,
                *relaxng_related_components(
                    schema,
                    operation.component_id,
                    direction=operation.direction,
                    depth=operation.depth,
                ),
            )
        else:
            found = relaxng_find_components(
                schema,
                text=operation.text,
                kind=operation.component_kind,
                namespace=operation.namespace,
            )
    except KeyError as exc:
        raise ToolError("not_found", "Schema component not found") from exc
    if operation.name is not None:
        if "{" in operation.name:
            found = tuple(item for item in found if item.name == operation.name)
        else:
            found = tuple(
                item
                for item in found
                if item.name == operation.name
                or (item.name is not None and item.name.endswith("}" + operation.name))
            )
    page = found[
        operation.offset : None if operation.limit is None else operation.offset + operation.limit
    ]
    return {
        "components": cast(JsonValue, [_relaxng_component_json(item) for item in page]),
        "page": _page(len(found), operation.offset, len(page)),
    }


def _describe(
    operation: DescribeOperation, cache: SchemaCache, processor_version: str
) -> dict[str, JsonValue]:
    request = _for_schema(operation, operation.schema_ref, processor_version)
    if operation.view == "diagnostics":
        with cache.acquire(request) as schema:
            current_report = schema.report.to_dict()
        probe = _namespace_probe(operation, cache, processor_version, current_report)
        recommendation = probe.pop("recommendation", None)
        recommendations: list[dict[str, JsonValue]] = []
        if isinstance(recommendation, dict):
            recommendations.append(recommendation)
        return {
            "view": "diagnostics",
            "report": encode_value(current_report),
            "recommendations": cast(JsonValue, recommendations),
            "namespace_probe": cast(JsonValue, probe if probe else None),
        }
    with cache.acquire(request) as schema:
        if isinstance(schema, RelaxNGSchema):
            return _describe_relaxng(operation, schema)
        xsd_schema = require_xsd_schema(schema)
        description = describe_schema(xsd_schema)
        selected_ids = operation.component_ids or description.roots
        try:
            selected = [describe_component(xsd_schema, item) for item in selected_ids]
        except KeyError as exc:
            raise ToolError("not_found", "Schema component not found") from exc
        if operation.view in ("compact", "full"):
            return {
                "view": operation.view,
                "stub": xsd_schema.stub(
                    compact=operation.view == "compact",
                    component_ids=selected_ids,
                    depth=operation.depth,
                ),
            }
        counts = cast(
            dict[str, JsonValue],
            dict(sorted(Counter(item.kind for item in description.components).items())),
        )
        entry_source = "/workspace/" + operation.schema_ref.source.path
        entry_roots = [
            root
            for root in description.roots
            if (loc := describe_component(xsd_schema, root).location) is not None
            and loc.source == entry_source
        ]
        result: dict[str, JsonValue] = {
            "view": operation.view,
            "target_namespace": description.target_namespace,
            "roots": list(description.roots),
            "entry_roots": [str(root) for root in entry_roots],
            "counts": counts,
        }
        if operation.view == "constraints" or operation.component_ids:
            page = selected[
                operation.offset : None
                if operation.limit is None
                else operation.offset + operation.limit
            ]
            result["components"] = encode_value(page)
            result["page"] = _page(len(selected), operation.offset, len(page))
        return result


def _find(
    operation: FindOperation, cache: SchemaCache, processor_version: str
) -> dict[str, JsonValue]:
    if operation.schema_ref.format == "relax-ng":
        if (
            operation.component_kind is not None
            and operation.component_kind not in _RELAXNG_COMPONENT_KINDS
        ):
            raise ToolError(
                "invalid_argument",
                "Unknown RELAX NG component kind; expected one of: "
                + ", ".join(sorted(_RELAXNG_COMPONENT_KINDS)),
            )
    else:
        from pyxsd.introspection import COMPONENT_KINDS

        if operation.component_kind is not None and operation.component_kind not in COMPONENT_KINDS:
            raise ToolError(
                "invalid_argument",
                "Unknown component kind; expected one of: " + ", ".join(sorted(COMPONENT_KINDS)),
            )
    request = _for_schema(operation, operation.schema_ref, processor_version)
    with cache.acquire(request) as schema:
        if isinstance(schema, RelaxNGSchema):
            return _find_relaxng(operation, schema)
        xsd_schema = require_xsd_schema(schema)
        try:
            if operation.component_id is not None:
                seed = describe_component(xsd_schema, operation.component_id)
                found = (
                    seed,
                    *related_components(
                        xsd_schema,
                        operation.component_id,
                        direction=operation.direction,
                        depth=operation.depth,
                    ),
                )
            else:
                found = find_components(
                    xsd_schema,
                    text=operation.text,
                    kind=operation.component_kind,
                    namespace=operation.namespace,
                )
        except KeyError as exc:
            raise ToolError("not_found", "Schema component not found") from exc
        if operation.name is not None:
            # Clark notation matches exactly; a bare name matches the local
            # name across namespaces.
            if "{" in operation.name:
                found = tuple(item for item in found if item.name == operation.name)
            else:
                found = tuple(
                    item
                    for item in found
                    if item.name == operation.name
                    or (item.name is not None and item.name.endswith("}" + operation.name))
                )
        page = found[
            operation.offset : None
            if operation.limit is None
            else operation.offset + operation.limit
        ]
        return {
            "components": encode_value(page),
            "page": _page(len(found), operation.offset, len(page)),
        }


_SOURCE_UNAVAILABLE = "The occurrence has no addressable original source bytes"


def _structural_node(node: object) -> bool:
    """Whether a query result is a document node rather than a scalar value.

    XSD binds generated :class:`~pyxsd.schema_base.SchemaBase` instances;
    RELAX NG keeps its lexical :class:`~pyxsd.relaxng.tree.RelaxNGElement`
    tree, including any generated projection subclasses. Both are structural
    nodes with source occurrences; neither requires the other's schema model.
    """
    return isinstance(node, (SchemaBase, RelaxNGElement))


def _node_text(node: SchemaBase | RelaxNGElement) -> object:
    """Return the node's lexical element text or its bound XSD value pieces.

    RELAX NG exposes leading character data through lexical access, never
    through a typed alternative. XSD keeps its existing list of bound values.
    """
    if isinstance(node, RelaxNGElement):
        return node.text_value()
    return getattr(node, "_value_", None)


def _node_location(document: Document, node: SchemaBase | RelaxNGElement) -> IssueLocation | None:
    """Return the node's exact source occurrence under its own schema model."""
    if isinstance(node, RelaxNGElement):
        return node.source_location
    provenance = document._provenance
    return provenance.bound_location(node) if provenance is not None else None


def _source_index(operation: QueryOperation, cache: SchemaCache) -> SourceIndex:
    """Index the operation document's captured bytes once, under the MCP budget."""
    policy = InputResourcePolicy(capture_from_wire(operation.capture), cache.limits)
    try:
        data = policy.read("/workspace/" + operation.document.path, base=None, purpose="instance")
    except InputPolicyError as exc:
        raise ToolError(exc.code, str(exc).partition(": ")[2] or str(exc)) from exc
    limits = cache.limits
    return SourceIndex(
        data.source_id,
        data.content,
        policy=XmlParserPolicy.strict(),
        limits=XmlLimits(
            max_bytes=limits.xml_file_bytes,
            max_depth=limits.xml_depth,
            max_elements=limits.xml_elements,
        ),
    )


def _node_summary(
    document: Document, node: SchemaBase | RelaxNGElement, index: SourceIndex | None
) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {"name": getattr(node, "_name_", None)}
    location = _node_location(document, node)
    result["location"] = encode_value(location)
    if index is None:
        result["text"] = encode_value(_node_text(node))
        return result
    span = None if location is None else index.span(location.path)
    result["encoding"] = "base64"
    if location is None or span is None:
        result["data"] = None
        result["byte_length"] = None
        result["span"] = None
        result["source_faithful"] = False
        result["fault"] = {"code": "source_unavailable", "message": _SOURCE_UNAVAILABLE}
        return result
    chunk = cast(bytes, index.extract(location.path))
    result["data"] = base64.b64encode(chunk).decode("ascii")
    result["byte_length"] = len(chunk)
    result["span"] = {"start": span.start, "end": span.end}
    result["source_faithful"] = True
    result["fault"] = None
    return result


def _query_location(
    operation: QueryOperation, document: Document, cache: SchemaCache
) -> dict[str, JsonValue]:
    """Locate one exact occurrence address without XPath string construction."""
    from pyxsd.locations import IssueLocation, PathStep

    location = operation.location
    assert location is not None
    root_loc = _node_location(document, document.root) if document.root is not None else None
    source = location.source if location.source is not None else getattr(root_loc, "source", None)
    steps = tuple(PathStep(step.name, step.index) for step in location.path) or tuple(
        getattr(root_loc, "path", ())
    )
    target = IssueLocation(source=source, path=steps, attribute=location.attribute)
    lookup = document.locate(target)
    index = _source_index(operation, cache) if operation.result == "subtree" else None
    if location.attribute is None:
        if lookup.status == "bound":
            items = [_node_summary(document, lookup.bound, index)]
            status = "bound"
        else:
            items = []
            status = lookup.status
    elif lookup.status == "attribute":
        items = [
            {
                "name": next((step.name for step in reversed(steps)), None),
                "location": encode_value(target),
                "attribute": {
                    "name": location.attribute,
                    "value": encode_value(lookup.bound),
                },
            }
        ]
        status = "attribute"
    else:
        items = []
        status = "missing"
    end = None if operation.limit is None else operation.offset + operation.limit
    page_items = items[operation.offset : end]
    return {
        "results": cast(JsonValue, page_items),
        "page": _page(len(items), operation.offset, len(page_items)),
        "location_status": status,
    }


def _query(
    operation: QueryOperation, cache: SchemaCache, processor_version: str
) -> dict[str, JsonValue]:
    if operation.xpath is not None and _EXTERNAL_XPATH.search(operation.xpath):
        raise ToolError("invalid_query", "External-resource XPath functions are disabled")
    document = _parse(operation, cache, processor_version)
    if document.root is None:
        raise ToolError("unbindable", "The document has no usable bound root")
    if operation.location is not None:
        return _query_location(operation, document, cache)
    assert operation.xpath is not None
    try:
        value = document.xpath(operation.xpath, namespaces=operation.namespaces)
    except (ElementPathError, ValueError, TypeError) as exc:
        raise ToolError("invalid_query", "XPath or namespace mapping is invalid") from exc
    if isinstance(value, list):
        page = value[
            operation.offset : None
            if operation.limit is None
            else operation.offset + operation.limit
        ]
        results: JsonValue
        if all(_structural_node(item) for item in page):
            index = (
                _source_index(operation, cache) if operation.result == "subtree" and page else None
            )
            results = [
                _node_summary(document, cast(SchemaBase | RelaxNGElement, item), index)
                for item in page
            ]
        else:
            results = encode_value(page)
        return {"results": results, "page": _page(len(value), operation.offset, len(page))}
    return {"results": encode_value(value)}


def _with_request_defaults(operation: Operation, limits: Limits) -> Operation:
    """Restore request defaults when enforcement is enabled; stay unlimited otherwise."""
    updates: dict[str, int | None] = {}
    if isinstance(operation, ParseOperation) and operation.issue_limit is None:
        updates["issue_limit"] = limits.page_items
    elif isinstance(operation, BatchParseOperation) and operation.issue_limit is None:
        updates["issue_limit"] = limits.batch_issue_items
    elif (
        isinstance(
            operation,
            (DescribeOperation, FindOperation, QueryOperation, StructuralDiffOperation),
        )
        and operation.limit is None
    ):
        updates["limit"] = limits.page_items
    elif isinstance(operation, ImportDataOperation) and operation.issue_limit is None:
        updates["issue_limit"] = limits.page_items
    return operation.model_copy(update=updates) if updates else operation


def _execute(
    operation: Operation, cache: SchemaCache, processor_version: str
) -> dict[str, JsonValue]:
    operation = _with_request_defaults(operation, cache.limits)
    if isinstance(operation, SchematronValidateOperation):
        return _execute_schematron(operation, cache)
    if isinstance(operation, XsltPreviewOperation):
        return _execute_xslt(operation, cache, processor_version)
    if isinstance(operation, PipelineOperation):
        from .pipeline_worker import execute_pipeline

        return execute_pipeline(operation, cache.limits)
    if isinstance(operation, RecordsOperation):
        from .services.records import execute_records

        return execute_records(operation, cache, processor_version)
    if isinstance(operation, ExportOperation):
        from .services.records import execute_export

        return execute_export(operation, cache, processor_version)
    if isinstance(operation, ComparisonOperation):
        from .services.comparison import execute_comparison

        return execute_comparison(operation, cache, processor_version)
    if isinstance(operation, XIncludeOperation):
        from .xinclude import execute_xinclude

        return execute_xinclude(operation, cache, processor_version)
    if isinstance(operation, ModelOperation):
        from .services.models import execute_model

        return execute_model(operation, cache, processor_version)
    if isinstance(operation, ExportDataOperation):
        from .services.conversion import execute_export_data

        return execute_export_data(operation, cache, processor_version)
    if isinstance(operation, ImportDataOperation):
        from .services.conversion import execute_import_data

        return execute_import_data(operation, cache, processor_version)
    if isinstance(operation, DocumentJsonSchemaOperation):
        from .services.conversion import execute_document_json_schema

        return execute_document_json_schema(operation, cache, processor_version)
    limit = getattr(operation, "issue_limit", getattr(operation, "limit", 1))
    maximum = (
        cache.limits.batch_issue_items
        if isinstance(operation, BatchParseOperation)
        else cache.limits.page_items
    )
    if maximum is not None and limit is not None and limit > maximum:
        raise ToolError("invalid_argument", "Page limit exceeds the operator budget")
    if isinstance(operation, ParseOperation):
        return _report(_parse(operation, cache, processor_version), operation)
    if isinstance(operation, BatchParseOperation):
        return _parse_batch(operation, cache, processor_version)
    if isinstance(operation, DescribeOperation):
        return _describe(operation, cache, processor_version)
    if isinstance(operation, FindOperation):
        return _find(operation, cache, processor_version)
    if isinstance(operation, QueryOperation):
        return _query(operation, cache, processor_version)
    if isinstance(operation, StructuralDiffOperation):
        from .structural import compare

        return compare(operation, cache.limits)
    if isinstance(operation, DiscoverOperation):
        capture = capture_from_wire(operation.capture)
        dependencies: dict[str, CaptureDependency] = {}
        for ref in operation.refs:
            if not isinstance(ref, SchemaRef):
                continue
            request = CompileRequest(
                capture=capture,
                schema_ref=ref,
                hints=(),
                processor_version=processor_version,
            )
            with cache.acquire(request) as schema:
                policy = _closure_policy(schema)
                for item in policy.dependencies:
                    dependencies[item.path] = item
        return {
            "dependencies": [
                {"path": item.path, "digest": item.digest, "size": item.size}
                for _, item in sorted(dependencies.items())
            ]
        }
    raise ToolError("invalid_operation", "Worker operation is not supported")


def _reply_fault(
    stream: BinaryIO,
    operation: Operation | None,
    *,
    role: Literal["clean", "execution"],
    fault: ToolFault,
    operations: int,
    max_bytes: int | None,
) -> None:
    """Preserve a fault's code while fitting its reply inside the IPC budget."""
    message = fault.message
    details: dict[str, JsonValue] = fault.details
    reduced_details = False
    while True:
        bounded = fault.model_copy(update={"message": message, "details": details})
        try:
            _reply(
                stream,
                operation,
                role=role,
                status="error",
                fault=bounded,
                operations=operations,
                max_bytes=max_bytes,
            )
        except ToolError as exc:
            if exc.fault.code != "ipc_limit":
                raise
            if fault.details and not reduced_details:
                details = {"details_truncated": True}
                reduced_details = True
            elif len(message) > 1:
                message = message[: max(1, len(message) // 2)]
            elif details:
                details = {}
            else:
                raise
        else:
            return


def _reply(
    stream: BinaryIO,
    operation: Operation | None,
    *,
    role: Literal["clean", "execution"],
    status: Literal["ok", "error"],
    result: JsonValue = None,
    fault: ToolFault | None = None,
    operations: int,
    max_bytes: int | None,
    request_id: str = "unknown",
) -> None:
    message = WorkerReply(
        request_id=request_id if operation is None else operation.request_id,
        role=role,
        status=status,
        result=result,
        fault=fault,
        operations=operations,
    )
    stream.write(encode_frame(message, max_bytes=max_bytes))
    stream.flush()


def _parser_details(exc: BaseException) -> dict[str, JsonValue]:
    match = _PARSER_POSITION.search(str(exc))
    return {} if match is None else {"line": int(match[1]), "column": int(match[2])}


def _policy_message(exc: InputPolicyError) -> str:
    """Strip the policy code prefix; the code is carried separately."""
    return str(exc).partition(": ")[2] or str(exc)


def _raise_operational(exc: BaseException, default_code: str, max_bytes: int | None) -> NoReturn:
    """Raise the typed fault for an operational parser/resource failure."""
    fault = _operational_fault(exc, default_code, max_bytes)
    raise ToolError(
        fault.code,
        fault.message,
        retryable=fault.retryable,
        details=fault.details,
    ) from exc


def _operational_fault(exc: BaseException, default_code: str, max_bytes: int | None) -> ToolFault:
    """Classify a parser-level failure without inventing a document verdict.

    RELAX NG budget exhaustion and unsupported datatype capabilities are
    operational outcomes. Resource-policy budgets and changed or invalid
    capture paths are operational too. None of them may become
    ``invalid_xml``/``invalid_schema``, which would turn an unknown verdict
    into a semantic one.
    """
    if isinstance(exc, RelaxNGLimitError):
        return ToolFault(
            code="limit_exceeded",
            message=str(exc)[:max_bytes],
            details={
                "stage": exc.stage,
                "budget": exc.budget,
                "configured": exc.configured,
                "observed": exc.observed,
            },
        )
    if isinstance(exc, (UnsupportedDatatypeError, DatatypeRegistrationError)):
        return ToolFault(
            code="unsupported_capability",
            message=str(exc)[:max_bytes],
            details={},
        )
    if isinstance(exc, XmlTreeLimitError):
        return ToolFault(
            code="limit_exceeded",
            message=str(exc)[:max_bytes],
            details={"code": "xml_limit"},
        )
    if isinstance(exc, InputPolicyError):
        message = _policy_message(exc)[:max_bytes]
        if exc.code in ("schema_limit", "xml_limit"):
            return ToolFault(
                code="limit_exceeded",
                message=message,
                details={"code": exc.code},
            )
        if exc.code == "source_changed":
            return ToolFault(
                code="not_found" if default_code == "not_found" else "source_changed",
                message=message,
                details={"code": exc.code},
            )
        if exc.code == "invalid_path":
            return ToolFault(
                code="invalid_argument",
                message=message,
                details={"code": exc.code},
            )
    return ToolFault(
        code=default_code,
        message=str(exc)[:max_bytes],
        details=_parser_details(exc),
    )


def _byte_budget(value: str) -> int | None:
    if value == "unlimited":
        return None
    if not value.isdecimal() or int(value) <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer or 'unlimited'")
    return int(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--role", required=True, choices=("clean", "execution"))
    parser.add_argument("--request-bytes", type=_byte_budget, default=None)
    arguments = parser.parse_args(argv)
    if arguments.role != "clean":
        return 2
    previous = last_components()
    cache = None
    operations = 0
    try:
        try:
            config = decode_frame(
                _read_frame(sys.stdin.buffer, arguments.request_bytes),
                WorkerConfig,
                max_bytes=arguments.request_bytes,
                expected={"request_id": "bootstrap", "role": arguments.role},
            )
            cache = SchemaCache(config.limits)
            _reply(
                sys.stdout.buffer,
                None,
                role=arguments.role,
                status="ok",
                result={"ready": True},
                operations=0,
                max_bytes=config.limits.output_bytes,
                request_id="bootstrap",
            )
        except BaseException:
            return 1
        while True:
            operation = None
            reply_bytes = config.limits.output_bytes
            fatal = False
            try:
                frame = _read_frame(sys.stdin.buffer, config.limits.request_bytes)
                if not frame:
                    return 0
                operation = decode_operation(
                    frame, max_bytes=config.limits.request_bytes, role=arguments.role
                )
                reply_bytes = reply_frame_budget(config.limits, operation)
                result = _execute(operation, cache, config.processor_version)
                operations += 1
                _reply(
                    sys.stdout.buffer,
                    operation,
                    role=arguments.role,
                    status="ok",
                    result=result,
                    operations=operations,
                    max_bytes=reply_bytes,
                )
            except ToolError as exc:
                operations += 1
                _reply_fault(
                    sys.stdout.buffer,
                    operation,
                    role=arguments.role,
                    fault=exc.fault,
                    operations=operations,
                    max_bytes=reply_bytes,
                )
            except (InputPolicyError, PyXSDError) as exc:
                operations += 1
                if isinstance(operation, (ParseOperation, QueryOperation)):
                    code = "not_found" if _missing_file(exc) else "invalid_xml"
                else:
                    code = "invalid_schema"
                _reply_fault(
                    sys.stdout.buffer,
                    operation,
                    role=arguments.role,
                    fault=_operational_fault(exc, code, config.limits.message_bytes),
                    operations=operations,
                    max_bytes=reply_bytes,
                )
            except Exception:
                operations += 1
                fatal = True
                _reply_fault(
                    sys.stdout.buffer,
                    operation,
                    role=arguments.role,
                    fault=ToolFault(
                        code="worker_internal",
                        message="Worker operation failed without a verdict",
                        retryable=True,
                    ),
                    operations=operations,
                    max_bytes=reply_bytes,
                )
            if fatal:
                return 1
    finally:
        if cache is not None:
            cache.close()
        remember_components(previous)


if __name__ == "__main__":
    raise SystemExit(main())
