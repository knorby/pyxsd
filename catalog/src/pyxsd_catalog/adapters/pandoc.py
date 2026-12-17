"""Convert between source documents and Pandoc's JSON AST over its sandboxed CLI."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING, ClassVar, cast

from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline.errors import AdapterExecutionError, CapabilityUnavailable, Remediation
from pyxsd.pipeline.values import FormatRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.providers.local import LocalInvocation, LocalProcessError, ProcessLimits, run_local
from pyxsd.schemaless import JsonLimits, from_json
from pyxsd.schemaless.errors import JsonLimitError, JsonParseError
from pyxsd.schemaless.json_values import encode_json
from pyxsd.schemaless.json_xdm import xdm_to_native
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm import XdmAtomic, as_xdm
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xml_policy import XmlParserPolicy
from pyxsd.xsd_data_types import Base64Binary
from pyxsd.xslt.errors import XsltSerializationError
from pyxsd.xslt.serialization.parameters import SerializationParameters
from pyxsd.xslt.serialization.serializer import Serializer

if TYPE_CHECKING:
    from pyxsd.catalog.records import TransformRecord
    from pyxsd.catalog.resources import ResolvedResource
    from pyxsd.pipeline.adapters import AdapterContext, TransformAdapter, TransformInput
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.providers import ProviderExecutionContext
    from pyxsd.providers.base import ProviderContext
    from pyxsd.resource_policy import ResourcePolicy
    from pyxsd.schemaless.json_values import NativeJsonValue
    from pyxsd.xdm import XdmSequence

__all__ = [
    "PANDOC_AST_FORMAT",
    "PandocExportAdapter",
    "PandocImportAdapter",
    "PandocLimits",
    "PandocProvider",
    "provider",
]

PANDOC_AST_FORMAT = FormatRef("application/vnd.pandoc.ast+json", representation="xdm-map")
_CAPABILITIES = frozenset({"transform.pandoc"})
_ADAPTER_ID = "pyxsd-catalog-pandoc"
_SETTING_KEYS = frozenset({"from", "to", "standalone", "extensions", "limits"})
_FORMAT_TOKEN = re.compile(r"[a-z][a-z0-9_]*", re.ASCII)
_EXTENSION_TOKEN = re.compile(r"[+-][a-z][a-z0-9_]*", re.ASCII)
_VERSION_LINE = re.compile(r"pandoc ((?:0|[1-9][0-9]*)(?:\.[0-9]+)*)(?:[ \t].*)?")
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


def _unavailable(message: str) -> CapabilityUnavailable:
    return CapabilityUnavailable(
        "capability-unavailable",
        message,
        capabilities=("transform.pandoc",),
        adapter_id=_ADAPTER_ID,
        remediation=Remediation(
            "Install Pandoc 3 or later and put it on PATH or configure paths['pandoc'].",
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

    @classmethod
    def from_record(cls, record: TransformRecord, budgets: Mapping[str, int]) -> _Conversion:
        settings = record.settings
        unknown = settings.keys() - _SETTING_KEYS
        if unknown:
            raise _error(f"Unsupported Pandoc settings: {', '.join(sorted(unknown))}.")
        reader = _format_token(settings.get("from"))
        writer = _format_token(settings.get("to"))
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
        return cls(reader, writer, "".join(cast("tuple[str, ...]", extensions)), standalone, limits)

    def run(self, executable: str, stdin: bytes) -> bytes:
        if len(stdin) > self.limits.max_stdin_bytes:
            raise _error(f"Pandoc stdin exceeded its {self.limits.max_stdin_bytes}-byte limit.")
        try:
            observed = _observe(executable, 3.0)
        except AdapterExecutionError as error:
            raise _unavailable(str(error)) from error
        if self.reader not in observed.inputs:
            raise _unavailable(f"Pandoc does not provide reader {self.reader!r}.")
        if self.writer not in observed.outputs:
            raise _unavailable(f"Pandoc does not provide writer {self.writer!r}.")
        reader, writer = self.reader, self.writer
        if writer == "json":
            reader += self.extensions
        else:
            writer += self.extensions
        argv: tuple[str, ...] = ("--sandbox", f"--from={reader}", f"--to={writer}", "-o", "-")
        if self.standalone:
            argv += ("--standalone",)
        return _run(executable, argv, stdin, self.limits._process_limits())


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
                return Serializer.encode(Serializer.serialize(xdm, parameters), parameters)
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


@dataclass(frozen=True, slots=True)
class PandocImportAdapter:
    """Derive an XDM map from the sandboxed CLI's strict JSON AST output."""

    _executable: str
    _conversion: _Conversion
    _target: FormatRef
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Import a source payload and record the observed AST API version.

        :raises AdapterExecutionError: The payload, CLI output, or AST is unusable.
        :raises CapabilityUnavailable: The CLI no longer offers the reader or writer.
        """
        try:
            stdin = _source_bytes(input.document.xdm)
        except (UnicodeError, XsltSerializationError) as error:
            raise _error("Pandoc could not encode the source document.") from error
        stdout = self._conversion.run(self._executable, stdin)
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
    """Serialize an XDM map as native JSON and derive a text, XML, or binary result."""

    _executable: str
    _conversion: _Conversion
    _target: FormatRef
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Export an AST to the caller's target representation.

        An ``xdm-document`` target requires well-formed XML without entity
        declarations or external DTD references. XHTML requires an ``html``
        root in the XHTML namespace.

        :raises AdapterExecutionError: The input is not an encodable AST, the
            CLI fails, or the output does not meet the target's requirements.
        :raises CapabilityUnavailable: The CLI no longer offers the reader or writer.
        """
        document = input.document
        if document.format.media_type != PANDOC_AST_FORMAT.media_type:
            raise _error("Pandoc export requires a Pandoc AST input format.")
        try:
            ast = xdm_to_native(document.xdm)
            _ast_version(ast, document.format.version)
            stdin = encode_json(ast).encode("utf-8")
        except (ValueError, JsonParseError) as error:
            raise _error(f"Pandoc AST input is not encodable as JSON: {error}") from error
        stdout = self._conversion.run(self._executable, stdin)
        xdm = self._output_xdm(stdout)
        return document.replace_xdm(xdm, action_id=context.action_id, format=self._target)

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
            or target.media_type == PANDOC_AST_FORMAT.media_type
            or target.representation not in {None, "binary", "xdm-sequence", "xdm-document"}
        ):
            raise _error("Pandoc export requires an explicit text, XHTML, or binary target.")
        executable = _executable(context.paths, context.environment)
        return PandocExportAdapter(executable, conversion, target)


provider = PandocProvider
