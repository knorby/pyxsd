"""Convert documents through Pandoc's JSON or schema-validated XML AST."""

from __future__ import annotations

import os
import re
import shutil
from _thread import LockType
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, ClassVar, cast

from pyxsd import Base64Binary, PyXSDError, XmlParserPolicy
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError, CapabilityUnavailable, Remediation
from pyxsd.pipeline.values import DocumentProvenance, FormatRef
from pyxsd.providers import ProviderProbe
from pyxsd.providers.local import LocalInvocation, LocalProcessError, ProcessLimits, run_local
from pyxsd.relaxng import compile as compile_relaxng
from pyxsd.schemaless import (
    JsonLimitError,
    JsonLimits,
    JsonParseError,
    encode_json,
    from_json,
    xdm_to_native,
)
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm import NodeKind, XdmAtomic, XdmDocument, XdmNode, as_xdm, element_from_xdm
from pyxsd.xslt import SerializationParameters, XsltSerializationError, encode_xdm

if TYPE_CHECKING:
    from pyxsd.catalog import ResolvedResource, TransformRecord
    from pyxsd.locations import IssueLocation
    from pyxsd.pipeline.adapters import AdapterContext, TransformAdapter, TransformInput
    from pyxsd.pipeline.providers import ProviderExecutionContext
    from pyxsd.providers import ProviderContext
    from pyxsd.relaxng import RelaxNGSchema
    from pyxsd.resource_policy import ResourcePolicy
    from pyxsd.schemaless import NativeJsonValue
    from pyxsd.xdm import XdmSequence

__all__ = [
    "PANDOC_AST_FORMAT",
    "PANDOC_XML_AST_FORMAT",
    "PandocExportAdapter",
    "PandocImportAdapter",
    "PandocLimits",
    "PandocProvider",
    "provider",
]

PANDOC_AST_FORMAT = FormatRef("application/vnd.pandoc.ast+json", representation="xdm-map")
PANDOC_XML_AST_FORMAT = FormatRef(
    "application/vnd.pandoc.ast+xml",
    catalog_id="catalog:pyxsd.official/format/pandoc-ast@2",
    representation="xdm-document",
)
_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XML_SCHEMA_ID = "catalog:pyxsd.official/resource/pandoc-xml-validation-rnc@1"
_XML_SCHEMA_DIGEST = "c235e604439803494bcac5c0a5c236ab87496fe28d49fe21d8670174369cc08b"
_CAPABILITIES = frozenset({"transform.pandoc"})
_ADAPTER_ID = "pyxsd-catalog-pandoc"
_SETTING_KEYS = frozenset({"from", "to", "standalone", "extensions", "limits"})
_FORMAT_TOKEN = re.compile(r"[a-z][a-z0-9_]*", re.ASCII)
_EXTENSION_TOKEN = re.compile(r"[+-][a-z][a-z0-9_]*", re.ASCII)
_VERSION_LINE = re.compile(r"pandoc ((?:0|[1-9][0-9]*)(?:\.[0-9]+)*)(?:[ \t].*)?")
_XML_API_VERSION = re.compile(r"(?:0|[1-9][0-9]*)(?:,(?:0|[1-9][0-9]*))*")
_INSTALL = "https://pandoc.org/installing.html"


@dataclass(frozen=True, slots=True)
class PandocLimits:
    """Independent byte and wall-time limits for one Pandoc conversion.

    :raises TypeError: A byte limit is not an integer, or time is not numeric.
    :raises ValueError: A limit is non-positive or time is not finite.
    """

    max_stdin_bytes: int = 16 * 1024 * 1024
    max_stdout_bytes: int = 64 * 1024 * 1024
    max_stderr_bytes: int = 1024 * 1024
    max_time_seconds: float = 30.0

    def __post_init__(self) -> None:
        if type(self.max_stdin_bytes) is not int:
            raise TypeError("max_stdin_bytes must be a positive integer")
        if self.max_stdin_bytes <= 0:
            raise ValueError("max_stdin_bytes must be a positive integer")
        self._process_limits()

    def _process_limits(self) -> ProcessLimits:
        return ProcessLimits(self.max_time_seconds, self.max_stdout_bytes, self.max_stderr_bytes)


_LIMIT_NAMES = frozenset(field.name for field in fields(PandocLimits))


def _error(message: str) -> AdapterExecutionError:
    return AdapterExecutionError(message, adapter_id=_ADAPTER_ID, reason="conversion")


def _unavailable(message: str, *, xml_ast: bool = False) -> CapabilityUnavailable:
    installation = (
        "Pandoc 3.8 or later with the xml reader and writer" if xml_ast else "Pandoc 3 or later"
    )
    return CapabilityUnavailable(
        "capability-unavailable",
        message,
        capabilities=("transform.pandoc",),
        adapter_id=_ADAPTER_ID,
        remediation=Remediation(
            f"Install {installation} and put it on PATH or configure paths['pandoc'].",
            adapter_id=_ADAPTER_ID,
            capabilities=("transform.pandoc",),
            configuration_keys=("pandoc",),
            documentation_links=(_INSTALL,),
        ),
    )


def _executable(paths: Mapping[str, str], environment: Mapping[str, str]) -> str:
    if os.name != "posix":
        raise _unavailable("The bounded Pandoc CLI transport requires POSIX.")
    configured = paths.get("pandoc")
    if configured is None:
        found = shutil.which("pandoc", path=environment.get("PATH"))
    else:
        if not Path(configured).is_absolute():
            raise _unavailable("Configure paths['pandoc'] as an absolute executable path.")
        found = shutil.which(configured)
    if found is None:
        raise _unavailable("Install Pandoc 3 or later; no Pandoc executable was found.")
    return os.path.abspath(found)


def _run(executable: str, argv: tuple[str, ...], stdin: bytes, limits: ProcessLimits) -> bytes:
    try:
        with TemporaryDirectory(prefix="pandoc-") as directory:
            result = run_local(
                LocalInvocation(
                    executable,
                    argv,
                    Path(directory),
                    {},
                    "pandoc-sandbox" if argv[0] == "--sandbox" else "pandoc-probe",
                ),
                input=stdin,
                limits=limits,
            )
    except (LocalProcessError, OSError) as error:
        raise _error(f"Pandoc {argv[0]} failed: {error}") from error
    if result.returncode:
        diagnostic = result.stderr[:512].decode("utf-8", errors="replace").strip()
        raise _error(f"Pandoc {argv[0]} exited with status {result.returncode}: {diagnostic}")
    return result.stdout


@dataclass(frozen=True, slots=True)
class _Observed:
    version: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]


def _observe(executable: str, timeout: float) -> _Observed:
    # Reserve time for process polling and cleanup before the registry's deadline.
    deadline = monotonic() + min(3.0, timeout - 0.15)

    def inspect(option: str) -> str:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise _error("Pandoc probe exceeded its time budget.")
        stdout = _run(executable, (option,), b"", ProcessLimits(remaining, 65536, 65536))
        try:
            return stdout.decode("utf-8")
        except UnicodeError as error:
            raise _error(f"Pandoc {option} did not emit UTF-8.") from error

    version_line = inspect("--version").partition("\n")[0].rstrip("\r")
    match = _VERSION_LINE.fullmatch(version_line)
    if match is None:
        raise _error("Pandoc --version did not report a recognizable version.")
    version = match[1]
    if version.partition(".")[0] in {"0", "1", "2"}:
        raise _error("Pandoc 3 or later is required.")
    inputs = tuple(inspect("--list-input-formats").split())
    outputs = tuple(inspect("--list-output-formats").split())
    if not inputs or not outputs:
        raise _error("Pandoc did not report input and output formats.")
    return _Observed(version, inputs, outputs)


def _format_token(value: object) -> str:
    if not isinstance(value, str) or not _FORMAT_TOKEN.fullmatch(value):
        raise _error("Pandoc requires explicit built-in 'from' and 'to' format names.")
    return value


@dataclass(frozen=True, slots=True)
class _Conversion:
    reader: str
    writer: str
    extensions: str
    standalone: bool
    limits: PandocLimits
    xml_ast: bool

    @classmethod
    def from_record(cls, record: TransformRecord, budgets: Mapping[str, int]) -> _Conversion:
        settings = record.settings
        endpoints = (settings.get("from"), settings.get("to"))
        xml_ast = "xml" in endpoints
        unknown = settings.keys() - (_SETTING_KEYS | {"schema"} if xml_ast else _SETTING_KEYS)
        if unknown:
            raise _error(f"Unsupported Pandoc settings: {', '.join(sorted(unknown))}.")
        reader, writer = map(_format_token, endpoints)
        if xml_ast and "json" in endpoints:
            raise _error("A Pandoc transform cannot combine 'xml' and 'json' AST endpoints.")
        if xml_ast and reader == writer:
            raise _error("A Pandoc XML AST transform requires exactly one 'xml' endpoint.")
        if writer in {"pdf", "chunkedhtml"}:
            raise _error(f"Pandoc writer {writer!r} is not supported by the sandboxed CLI.")
        standalone = settings.get("standalone", False)
        if type(standalone) is not bool:
            raise _error("Pandoc 'standalone' must be a boolean.")
        extensions = settings.get("extensions", ())
        if not isinstance(extensions, tuple) or any(
            not isinstance(token, str) or not _EXTENSION_TOKEN.fullmatch(token)
            for token in extensions
        ):
            raise _error("Pandoc extensions must be a list of +name or -name tokens.")
        raw_limits = settings.get("limits", {})
        if not isinstance(raw_limits, Mapping) or raw_limits.keys() - _LIMIT_NAMES:
            raise _error("Pandoc 'limits' must contain only PandocLimits fields.")
        try:
            # Catalog settings hold frozen native data. PandocLimits validates the types.
            limits = PandocLimits(**cast("dict[str, int]", dict(raw_limits)))
            caps = {
                name: min(value, getattr(limits, name))
                for name, value in budgets.items()
                if name in _LIMIT_NAMES
            }
            limits = replace(limits, **caps)
        except (TypeError, ValueError) as error:
            raise _error(f"Invalid Pandoc limits: {error}") from error
        return cls(
            reader,
            writer,
            "".join(cast("tuple[str, ...]", extensions)),
            standalone,
            limits,
            xml_ast,
        )

    def run(self, executable: str, stdin: bytes, *, source: str = "") -> tuple[bytes, str]:
        if len(stdin) > self.limits.max_stdin_bytes:
            raise _error(f"Pandoc stdin exceeded its {self.limits.max_stdin_bytes}-byte limit.")
        try:
            observed = _observe(executable, 3.0)
        except AdapterExecutionError as error:
            raise _unavailable(source + str(error), xml_ast=self.xml_ast) from error
        if self.xml_ast:
            major, minor = (observed.version + ".0").split(".")[:2]
            if major == "3" and re.fullmatch(r"0*[0-7]", minor):
                raise _unavailable(source + "Pandoc 3.8 or later is required.", xml_ast=True)
            if "xml" not in observed.inputs:
                raise _unavailable(source + "Pandoc does not provide reader 'xml'.", xml_ast=True)
            if "xml" not in observed.outputs:
                raise _unavailable(source + "Pandoc does not provide writer 'xml'.", xml_ast=True)
        if self.reader not in observed.inputs:
            raise _unavailable(source + f"Pandoc does not provide reader {self.reader!r}.")
        if self.writer not in observed.outputs:
            raise _unavailable(source + f"Pandoc does not provide writer {self.writer!r}.")
        reader, writer = self.reader, self.writer
        if writer == "json" or (self.xml_ast and writer == "xml"):
            reader += self.extensions
        else:
            writer += self.extensions
        argv: tuple[str, ...] = ("--sandbox", f"--from={reader}", f"--to={writer}", "-o", "-")
        if self.standalone or (self.xml_ast and writer == "xml"):
            argv += ("--standalone",)
        return _run(executable, argv, stdin, self.limits._process_limits()), observed.version


def _source_bytes(xdm: XdmSequence) -> bytes:
    if len(xdm) == 1:
        (item,) = xdm
        if isinstance(item, XdmAtomic):
            if isinstance(item.value, Base64Binary):
                return item.value.to_bytes()
            if isinstance(item.value, str):
                return item.value.encode("utf-8")
        if isinstance(item, XdmNode):
            if item.kind is NodeKind.TEXT:
                return item.string_value.encode("utf-8")
            if item.kind in {NodeKind.ELEMENT, NodeKind.DOCUMENT}:
                parameters = SerializationParameters(method="xml", omit_xml_declaration=True)
                return encode_xdm(xdm, parameters)
    raise _error("Pandoc import requires one text, binary, or XML document item.")


def _ast_version(ast: NativeJsonValue, expected: str | None) -> str:
    if not isinstance(ast, dict):
        raise _error("Pandoc AST must be a JSON object.")
    parts = ast.get("pandoc-api-version")
    if (
        not isinstance(parts, list)
        or not parts
        or any(type(part) is not int or part < 0 for part in parts)
    ):
        raise _error("Pandoc AST requires a non-empty integer 'pandoc-api-version' array.")
    if not isinstance(ast.get("meta"), dict) or not isinstance(ast.get("blocks"), list):
        raise _error("Pandoc AST requires a 'meta' object and a 'blocks' array.")
    version = ".".join(map(str, parts))
    if expected is not None and version != expected:
        raise _error(f"Pandoc AST API version {version} does not match {expected}.")
    return version


def _xml_location(tree: XdmDocument, location: IssueLocation) -> str:
    index = tree.source_index
    path = "".join(f"/{step.name}[{step.index}]" for step in location.path)
    if location.attribute is not None:
        path += f"/@{location.attribute}"
    span = index.span(location.path)
    return f"{index.source}{path}" if span is None else f"{index.source}{path} (byte {span.start})"


@dataclass(frozen=True, slots=True)
class _XmlAst:
    grammar: RelaxNGSchema
    _lock: LockType = field(default_factory=Lock, compare=False, repr=False)

    @classmethod
    def prepare(cls, resource: ResolvedResource) -> _XmlAst:
        try:
            grammar = compile_relaxng(BytesIO(resource.read_bytes()), syntax="compact")
            grammar.require_valid()
        except (PyXSDError, OSError) as error:
            raise _error(
                f"{_XML_SCHEMA_ID}: could not load Pandoc XML AST schema: {error}"
            ) from error
        return cls(grammar)

    def validate(self, tree: XdmDocument, expected: str | None) -> tuple[str, str]:
        roots = tuple(node for node in tree.children if node.kind is NodeKind.ELEMENT)
        if len(roots) != 1 or any(
            node.kind is NodeKind.TEXT and node.string_value.strip(" \t\r\n")
            for node in tree.children
        ):
            raise _error(
                f"{tree.source_index.source}: Pandoc XML AST requires one XML root and no outside text."
            )
        (root,) = roots
        location = root.source_location()
        assert location is not None
        if root.name != "Pandoc":
            raise _error(
                f"{_xml_location(tree, location)}: XML AST requires an unnamespaced Pandoc root."
            )
        try:
            element = element_from_xdm(root)
            with self._lock:
                validated = self.grammar.parse(element, typed=False)
        except (PyXSDError, RecursionError) as error:
            raise _error(
                f"{_xml_location(tree, location)}: could not validate Pandoc XML AST: {error}"
            ) from error
        if not validated.is_valid:
            issue = validated.report.issues[0]
            where = _xml_location(tree, issue.location or location)
            raise _error(
                f"{where}: Pandoc XML AST violates schema {_XML_SCHEMA_ID}: {issue.format()}"
            )
        api_version = element.attrib["api-version"]
        version = api_version.replace(",", ".")
        location = replace(location, attribute="api-version")
        if not _XML_API_VERSION.fullmatch(api_version):
            raise _error(
                f"{_xml_location(tree, location)}: Pandoc XML AST has an invalid api-version."
            )
        if expected is not None and version != expected:
            raise _error(
                f"{_xml_location(tree, location)}: Pandoc AST API version {version} does not match {expected}."
            )
        return api_version, version


def _xml_result(
    document: PipelineDocument,
    xdm: XdmSequence,
    context: AdapterContext,
    target: FormatRef,
    api_version: str,
    executable_version: str,
) -> PipelineDocument:
    return PipelineDocument(
        xdm,
        target,
        resources=document.resources,
        provenance=DocumentProvenance(
            document.provenance.source,
            parents=(document.provenance,),
            action_id=context.action_id,
            details={
                "pandoc-version": executable_version,
                "pandoc-api-version": api_version,
                "schema": _XML_SCHEMA_ID,
                "schema-sha256": _XML_SCHEMA_DIGEST,
            },
        ),
    )


@dataclass(frozen=True, slots=True)
class PandocImportAdapter:
    """Derive an XDM map or validated XML document through the sandboxed CLI."""

    _executable: str
    _conversion: _Conversion
    _target: FormatRef
    _xml: _XmlAst | None = None
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Import a source payload and record the observed AST API version.

        The XML route writes a standalone document and validates it against
        the pinned RELAX NG grammar before returning it.

        :raises AdapterExecutionError: The payload, CLI output, or AST is unusable.
        :raises CapabilityUnavailable: The CLI no longer offers the reader or writer.
        """
        try:
            stdin = _source_bytes(input.document.xdm)
        except (UnicodeError, XsltSerializationError) as error:
            raise _error("Pandoc could not encode the source document.") from error
        if self._xml is not None:
            source = f"{input.document.provenance.source.source_id}: "
            stdout, observed = self._conversion.run(self._executable, stdin, source=source)
            name = "<Pandoc output>"
            try:
                index = SourceIndex(name, stdout, policy=XmlParserPolicy.protected())
                tree = XdmDocument.parse(stdout, source_index=index)
            except (PyXSDError, LookupError, ValueError) as error:
                raise _error(f"{name}: Pandoc AST output is not usable XML: {error}") from error
            api_version, version = self._xml.validate(tree, self._target.version)
            return _xml_result(
                input.document,
                (tree,),
                context,
                replace(self._target, version=version),
                api_version,
                observed,
            )
        stdout, _ = self._conversion.run(self._executable, stdin)
        try:
            ast = from_json(
                stdout, limits=JsonLimits(max_bytes=self._conversion.limits.max_stdout_bytes)
            )
        except (JsonParseError, JsonLimitError) as error:
            raise _error(f"Pandoc AST output is not strict JSON: {error}") from error
        version = _ast_version(ast.value_at(""), self._target.version)
        return input.document.replace_xdm(
            ast.to_xdm(), action_id=context.action_id, format=replace(self._target, version=version)
        )


@dataclass(frozen=True, slots=True)
class PandocExportAdapter:
    """Export a JSON AST map or a validated XML AST through the sandboxed CLI."""

    _executable: str
    _conversion: _Conversion
    _target: FormatRef
    _xml: _XmlAst | None = None
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Export an AST to the caller's target representation.

        An ``xdm-document`` target requires well-formed XML without entity
        declarations or external DTD references. XHTML requires an ``html``
        root in the XHTML namespace. The XML AST route validates its input
        against the pinned RELAX NG grammar before writing binary DOCX.

        :raises AdapterExecutionError: The input is not an encodable AST, the
            CLI fails, or the output does not meet the target's requirements.
        :raises CapabilityUnavailable: The CLI no longer offers the reader or writer.
        """
        document = input.document
        if self._xml is not None:
            return self._export_xml(document, context, self._xml)
        if document.format.media_type != PANDOC_AST_FORMAT.media_type:
            raise _error("Pandoc export requires a Pandoc AST input format.")
        try:
            ast = xdm_to_native(document.xdm)
            _ast_version(ast, document.format.version)
            stdin = encode_json(ast).encode("utf-8")
        except (ValueError, JsonParseError) as error:
            raise _error(f"Pandoc AST input is not encodable as JSON: {error}") from error
        stdout, _ = self._conversion.run(self._executable, stdin)
        xdm = self._output_xdm(stdout)
        return document.replace_xdm(xdm, action_id=context.action_id, format=self._target)

    def _export_xml(
        self,
        document: PipelineDocument,
        context: AdapterContext,
        xml: _XmlAst,
    ) -> PipelineDocument:
        source = f"{document.provenance.source.source_id}: "
        if document.format.media_type != PANDOC_XML_AST_FORMAT.media_type:
            raise _error(source + "Pandoc export requires a Pandoc XML AST input format.")
        if len(document.xdm) != 1 or not isinstance(document.xdm[0], XdmDocument):
            raise _error(source + "Pandoc XML AST requires one XDM document.")
        tree = document.xdm[0]
        api_version, _ = xml.validate(tree, document.format.version)
        try:
            stdin = _source_bytes(document.xdm)
        except (UnicodeError, XsltSerializationError) as error:
            raise _error(source + "Pandoc could not encode the XML AST.") from error
        stdout, observed = self._conversion.run(self._executable, stdin, source=source)
        return _xml_result(
            document, self._output_xdm(stdout), context, self._target, api_version, observed
        )

    def _output_xdm(self, stdout: bytes) -> XdmSequence:
        if self._target.representation == "xdm-document":
            try:
                index = SourceIndex("<Pandoc output>", stdout, policy=XmlParserPolicy.protected())
                tree = XdmDocument.parse(stdout, source_index=index)
            except (PyXSDError, LookupError, ValueError) as error:
                raise _error(f"Pandoc document output is not usable XML: {error}") from error
            media_type = self._target.media_type.split(";", 1)[0].strip()
            if (
                media_type == "application/xhtml+xml"
                and tree.root_element.name != "{http://www.w3.org/1999/xhtml}html"
            ):
                raise _error("Pandoc XHTML document output requires an XHTML html root.")
            return (tree,)
        try:
            payload = stdout if self._target.representation == "binary" else stdout.decode("utf-8")
        except UnicodeError as error:
            raise _error("Pandoc text output is not UTF-8.") from error
        return as_xdm(payload)


class PandocProvider:
    """Discover Pandoc 3+ and offer its sandboxed CLI on POSIX systems.

    Binary paths and PATH overrides come from provider configuration. The
    subprocess inherits no environment variables or document resource paths.
    """

    def probe(self, context: ProviderContext) -> ProviderProbe:
        """Observe the executable version and supported reader and writer tokens."""
        try:
            executable = _executable(context.paths, context.environment)
            observed = _observe(executable, context.probe_timeout)
        except (CapabilityUnavailable, AdapterExecutionError) as error:
            return ProviderProbe(
                context.provider_id,
                False,
                frozenset(),
                None,
                None,
                {"error": str(error)},
                _unavailable(str(error)).remediation,
            )
        return ProviderProbe(
            context.provider_id,
            True,
            _CAPABILITIES,
            "pandoc",
            observed.version,
            {
                "input_formats": "\n".join(observed.inputs),
                "output_formats": "\n".join(observed.outputs),
            },
            None,
        )

    def supports_transport(
        self, transport: str, policy: ResourcePolicy | None, context: ProviderContext | None = None
    ) -> bool:
        """Return whether an explicit CLI mode has an executable, without starting it."""
        if transport != "cli":
            return False
        try:
            _executable(context.paths, context.environment) if context else _executable({}, {})
        except CapabilityUnavailable:
            return False
        return True

    def transform(
        self,
        record: TransformRecord,
        *,
        resources: Mapping[str, ResolvedResource],
        context: ProviderExecutionContext,
    ) -> TransformAdapter:
        """Prepare an import or export using only the record's allowlisted settings.

        XML AST transforms require the verified Pandoc validation grammar
        in the ``schema`` resource slot.

        :raises CapabilityUnavailable: Transport is not explicitly ``cli``
            or the configured executable cannot be found.
        :raises AdapterExecutionError: Settings, budgets, or output format
            do not describe a supported AST import or export.
        """
        if context.transport != "cli":
            raise _unavailable("Pandoc requires the explicit 'cli' transport.")
        conversion = _Conversion.from_record(record, context.budgets)
        target = context.output_format
        if target is not None and target.media_type.split(";", 1)[0].strip() == "application/pdf":
            raise _error("Pandoc PDF output is not available in the sandboxed CLI.")
        if conversion.xml_ast:
            return self._xml_transform(record, resources, context, conversion, target)
        if conversion.writer == "json" and conversion.reader != "json":
            target = PANDOC_AST_FORMAT if target is None else target
            if (
                target.media_type != PANDOC_AST_FORMAT.media_type
                or target.representation != PANDOC_AST_FORMAT.representation
            ):
                raise _error("Pandoc import requires a Pandoc AST XDM map target.")
            executable = _executable(context.paths, context.environment)
            return PandocImportAdapter(executable, conversion, target)
        if conversion.reader != "json" or conversion.writer == "json":
            raise _error("A Pandoc transform requires exactly one 'json' endpoint.")
        if (
            target is None
            or target.media_type in {PANDOC_AST_FORMAT.media_type, PANDOC_XML_AST_FORMAT.media_type}
            or target.representation not in {None, "binary", "xdm-sequence", "xdm-document"}
        ):
            raise _error("Pandoc export requires an explicit text, XHTML, or binary target.")
        executable = _executable(context.paths, context.environment)
        return PandocExportAdapter(executable, conversion, target)

    def _xml_transform(
        self,
        record: TransformRecord,
        resources: Mapping[str, ResolvedResource],
        context: ProviderExecutionContext,
        conversion: _Conversion,
        target: FormatRef | None,
    ) -> TransformAdapter:
        importing = conversion.writer == "xml"
        if importing:
            target = PANDOC_XML_AST_FORMAT if target is None else target
            if (
                target.media_type != PANDOC_XML_AST_FORMAT.media_type
                or target.representation != PANDOC_XML_AST_FORMAT.representation
            ):
                raise _error("Pandoc XML import requires a Pandoc AST XDM document target.")
        elif (
            target is None
            or target.representation != "binary"
            or target.media_type != _DOCX_MEDIA_TYPE
            or conversion.writer != "docx"
        ):
            raise _error("Pandoc XML export requires an explicit binary DOCX target.")
        resource = resources.get("schema")
        if (
            record.settings.get("schema")
            not in (_XML_SCHEMA_ID, "resource/pandoc-xml-validation-rnc@1")
            or resource is None
            or str(resource.record_id) != _XML_SCHEMA_ID
            or resource.digest != _XML_SCHEMA_DIGEST
        ):
            raise _error(f"Pandoc XML AST requires the verified schema {_XML_SCHEMA_ID}.")
        xml = _XmlAst.prepare(resource)
        executable = _executable(context.paths, context.environment)
        if importing:
            return PandocImportAdapter(executable, conversion, target, xml)
        return PandocExportAdapter(executable, conversion, target, xml)


provider = PandocProvider
