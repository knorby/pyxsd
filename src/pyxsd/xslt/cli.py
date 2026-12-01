"""XSLT command-line entry point with optional schema validation."""

import argparse
import codecs
import math
import os
import re
import secrets
import shutil
import signal
import stat
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, fields, replace
from io import BufferedReader
from pathlib import Path
from tempfile import SpooledTemporaryFile
from types import FrameType, SimpleNamespace
from typing import IO, Any, cast
from unicodedata import normalize
from urllib.parse import SplitResult, unquote, urlsplit
from urllib.request import url2pathname

from pyxsd.exceptions import PyXSDError, ValidationError
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError, ResourcePurpose
from pyxsd.resource_refs import require_local_reference, resolve_reference
from pyxsd.schema import Schema
from pyxsd.validation import ValidationReport
from pyxsd.xdm import XdmArray
from pyxsd.xdm.document import CaptureSource, element_from_xdm
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt.errors import XsltDynamicError
from pyxsd.xslt.expression_host import expand_parameter_name
from pyxsd.xslt.processor import XsltInvocationError, XsltProcessor
from pyxsd.xslt.results import ResultShapeError, TransformationResult
from pyxsd.xslt.runtime.frames import ExecutionBudget, ExecutionLimits

__all__ = ["main"]

_METHODS = ("xml", "xhtml", "html", "text", "json", "adaptive")
_SCHEMA_FORMATS = ("xsd", "relax-ng")
_YES_NO = ("yes", "no")
_RESULT_BASE = "https://pyxsd.invalid/"
_PRINCIPAL_ID = "urn:pyxsd:cli:principal"
_INVALID_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*%\x00-\x1f\x7f]')
_DEVICE_NAME = re.compile(r"(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", re.IGNORECASE)
_LIMIT_HELP = {
    "max_frames": "live execution frames (recursion depth)",
    "max_steps": "scheduler steps (instruction budget)",
    "max_documents": "runtime documents",
    "max_output_nodes": "result nodes",
    "max_output_bytes": "encoded bytes across result delivery and writes",
    "max_resource_bytes": "runtime input bytes and bytes per stylesheet module",
    "max_annotations": "runtime type annotations",
}


class _ArgumentError(ValueError):
    """One command-line option is malformed or inconsistent."""


class _InvalidDocument(Exception):
    """A completed source or target validation verdict is invalid."""

    def __init__(self, stage: str, report: ValidationReport) -> None:
        super().__init__(f"the {stage} document is not valid")
        self.stage = stage
        self.report = report


def main(argv: Sequence[str]) -> int:
    """Run a stylesheet and write its principal result as bytes.

    An omitted source leaves the processor's source absent. Explicit ``-``
    reads XML from stdin until EOF. Source and target schemas are optional.
    Return 0 on success or help, 1 for a completed invalid source or target
    validation verdict, 2 for argument errors, and 3 for transformation,
    schema, or I/O errors.
    """
    parser = argparse.ArgumentParser(prog="pyxsd xslt", description="Run an XSLT stylesheet.")
    parser.add_argument("stylesheet", type=Path, metavar="STYLESHEET")
    parser.add_argument("input", nargs="?", metavar="INPUT", help="XML source path, or - for stdin")
    parser.add_argument("-o", type=Path, metavar="PATH", help="Write the principal result to PATH")
    parser.add_argument(
        "--result-dir", type=Path, metavar="DIR", help="Write secondary results in DIR"
    )
    parser.add_argument("--overwrite", action="store_true", help="Replace existing output files")
    parser.add_argument(
        "--allow-network", action="store_true", help="Allow bounded HTTPS retrieval"
    )
    parser.add_argument(
        "--wall-time", type=_positive_seconds, metavar="SECONDS", help="Wall time limit"
    )
    for name, meaning in _LIMIT_HELP.items():
        parser.add_argument(
            "--" + name.replace("_", "-"),
            type=_positive_integer,
            metavar="N",
            default=getattr(ExecutionLimits(), name),
            help=f"Maximum {meaning}",
        )
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Pass a stylesheet parameter; repeatable",
    )
    parser.add_argument(
        "--static-param",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Pass a static stylesheet parameter; repeatable",
    )
    parser.add_argument("--initial-template", metavar="NAME", help="Invoke a named template")
    parser.add_argument("--initial-mode", metavar="NAME", help="Apply templates in this mode")
    parser.add_argument("--output-uri", metavar="URI", help="Absolute base output URI")
    parser.add_argument("--base-uri", metavar="URI", help="Base URI for the source document")
    parser.add_argument(
        "--source-schema", type=Path, metavar="PATH", help="Validate INPUT against this schema"
    )
    parser.add_argument(
        "--source-schema-format",
        choices=_SCHEMA_FORMATS,
        metavar="FORMAT",
        help="Source schema language: xsd or relax-ng (default: xsd)",
    )
    parser.add_argument(
        "--target-schema",
        type=Path,
        metavar="PATH",
        help="Validate the principal result against this schema",
    )
    parser.add_argument(
        "--target-schema-format",
        choices=_SCHEMA_FORMATS,
        metavar="FORMAT",
        help="Target schema language: xsd or relax-ng (default: xsd)",
    )
    parser.add_argument("--method", choices=_METHODS, help="Principal serialization method")
    parser.add_argument("--encoding", metavar="NAME", help="Principal output encoding")
    parser.add_argument("--indent", choices=_YES_NO, help="Indent serialized markup")
    parser.add_argument(
        "--omit-xml-declaration",
        choices=_YES_NO,
        help="Omit the XML declaration from serialized markup",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return cast(int, error.code)  # argparse uses integer statuses for help and usage errors.

    try:
        runtime_entries = _parameter_entries(args.param, "--param")
        static_entries = _parameter_entries(args.static_param, "--static-param")
        _validate_options(args)
    except _ArgumentError as error:
        return _argument_error(parser, error)

    try:
        with _wall_clock(args.wall_time):
            _run(args, runtime_entries, static_entries)
    except _ArgumentError as error:
        return _argument_error(parser, error)
    except _InvalidDocument as error:
        print(
            f"pyxsd xslt: {error.stage} document is not valid against the "
            f"{error.stage} schema: {error.report.error_count} error(s)",
            file=sys.stderr,
        )
        print(str(error.report), file=sys.stderr)
        return 1
    except (OSError, PyXSDError, XsltInvocationError, LookupError, ValueError) as error:
        # URL parsing can raise ValueError and Expat can raise LookupError.
        for message in getattr(error, "messages", ()):
            print(message.text, file=sys.stderr)
        for warning in getattr(error, "warnings", ()):
            print(warning, file=sys.stderr)
        print(f"pyxsd xslt: {error}", file=sys.stderr)
        return 3
    return 0


def _positive_integer(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def _positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a positive finite number of seconds")
    return seconds


def _wall_timeout(_signum: int, _frame: FrameType | None) -> None:
    raise TimeoutError("wall time limit exceeded (--wall-time)")


@contextmanager
def _wall_clock(seconds: float | None) -> Iterator[None]:
    if seconds is None:
        yield
        return
    if not hasattr(signal, "setitimer"):
        raise ResourcePolicyError("--wall-time requires a platform with interval timers")
    try:
        handler = signal.signal(signal.SIGALRM, _wall_timeout)
    except ValueError as error:
        raise ResourcePolicyError("--wall-time requires the main thread") from error
    try:
        try:
            previous = signal.setitimer(signal.ITIMER_REAL, max(seconds, 1e-6))
        except OverflowError as error:
            raise _ArgumentError("--wall-time exceeds the platform timer range") from error
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, *previous)
    finally:
        signal.signal(signal.SIGALRM, handler)


class _CliResources(RemoteResourcePolicy):
    """Keep local XSLT reads and opt-in HTTPS reads on the processor policy seams."""

    def __init__(self, *, allow_network: bool, byte_limit: int | None) -> None:
        limits = RemoteLimits()
        if byte_limit is not None:
            limits = replace(limits, response_bytes=min(byte_limit, limits.response_bytes))
        super().__init__(allow_local_remote=True, limits=limits)
        self.allow_network = allow_network
        self.byte_limit = byte_limit

    def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
        reference = resolve_reference(source, base=base)
        parts = urlsplit(reference)
        # File URIs reach this policy from the XSLT document resolver, which
        # supplies no base. Schema directives still use the schema policy.
        if base is None and parts.scheme == "file" and purpose in ("instance", "text"):
            if parts.netloc or parts.query or not parts.path.startswith("/"):
                raise ResourcePolicyError(f"not a canonical local resource URI: {reference!r}")
            return self._read_local(url2pathname(parts.path), source_id=reference)
        if not self.allow_network:
            require_local_reference(reference, purpose=purpose)
        # The HTTPS transport's schema policy reserves "instance" for a
        # different API. XSLT parses these admitted bytes with its XDM reader.
        return super().read(source, base=base, purpose="text" if purpose == "instance" else purpose)

    def _read_local(self, path: str, *, source_id: str | None = None) -> ResourceData:
        identity = path if source_id is None else source_id
        try:
            captured = CaptureSource.from_input(path, max_bytes=self.byte_limit)
        except ResourcePolicyError as error:
            raise ResourcePolicyError(
                f"{identity!r} exceeds --max-resource-bytes "
                f"(max_resource_bytes={self.byte_limit}): {error}"
            ) from error
        return ResourceData(identity, captured.data)


def _run(
    args: argparse.Namespace,
    runtime_entries: Sequence[tuple[str, str]],
    static_entries: Sequence[tuple[str, str]],
) -> None:
    limits = ExecutionLimits(
        **{field.name: getattr(args, field.name) for field in fields(ExecutionLimits)}
    )
    budget = ExecutionBudget(limits)
    resources = _CliResources(
        allow_network=args.allow_network, byte_limit=limits.max_resource_bytes
    )
    outputs = _CliOutputs(args)
    processor = XsltProcessor(
        resource_policy=resources,
        remote_resource_policy=resources if args.allow_network else None,
        output_policy=outputs,
    )
    with resources.compilation(root_read=False):
        namespaces = (
            _stylesheet_namespaces(args.stylesheet, resources)
            if _needs_namespaces((*runtime_entries, *static_entries))
            else {}
        )
        runtime_parameters = _expand_parameters(runtime_entries, namespaces, "--param")
        static_parameters = _expand_parameters(static_entries, namespaces, "--static-param")
        _reject_cross_channel_duplicates(runtime_parameters, static_parameters)
        stylesheet = processor.compile(args.stylesheet, static_parameters=static_parameters or None)
        source_schema = (
            _compile_schema(args.source_schema, args.source_schema_format or "xsd", resources)
            if args.source_schema is not None
            else None
        )
        target_schema = (
            _compile_schema(args.target_schema, args.target_schema_format or "xsd", resources)
            if args.target_schema is not None
            else None
        )
        outputs.authorize(outputs.base_uri or _PRINCIPAL_ID, principal=True)
        invocation: dict[str, Any] = {
            "parameters": runtime_parameters or None,
            "initial_template": args.initial_template,
            "initial_mode": args.initial_mode,
            "output_uri": outputs.base_uri,
            "_budget": budget,
        }
        if target_schema is not None:
            # Target validation needs each result tree even when the declared
            # serialization method (for example json) does not deliver one.
            invocation["delivery"] = "document"
        source = (
            None
            if args.input is None
            else _source_input(args, resources, budget, capture_path=source_schema is not None)
        )
        if source is not None and source_schema is not None:
            _validate_source(source_schema, source)
        try:
            if source is None:
                result = stylesheet.transform(**invocation)
            else:
                result = stylesheet.transform(source.value, **invocation)
        except XsltDynamicError as error:
            if target_schema is not None and error.code == "XTDE0450":
                raise ResultShapeError(
                    "a transformation result is not a document tree; "
                    "target validation requires XML documents"
                ) from error
            raise

    for message in result.messages:
        print(message.text, file=sys.stderr)
    for warning in result.warnings:
        print(warning, file=sys.stderr)

    if target_schema is not None:
        _validate_target(result, target_schema)
    outputs.write(result, _serialization_overrides(args))


def _compile_schema(
    path: Path, schema_format: str, resources: _CliResources
) -> Schema | RelaxNGSchema:
    """Compile one explicitly selected source or target schema."""
    schema: Schema | RelaxNGSchema
    if schema_format == "xsd":
        schema = Schema.compile(path, resource_policy=resources)
    else:
        schema = RelaxNGSchema.compile(path, resource_policy=resources)
    try:
        schema.require_valid()
    except ValidationError as error:
        print(str(error.report), file=sys.stderr)
        raise
    return schema


def _validate_source(schema: Schema | RelaxNGSchema, source: "_SourceInput") -> None:
    """Validate the exact admitted source tree before the stylesheet executes."""
    admitted = source.value
    if not isinstance(admitted, XdmDocument):
        raise ResourcePolicyError("source validation requires the admitted XDM capture")
    element = element_from_xdm(admitted.root_element, schema.namespace_context)
    document = schema._bind_result_tree(element, capture=False)
    if not document.is_valid:
        raise _InvalidDocument("source", document.report)


def _validate_target(result: TransformationResult, schema: Schema | RelaxNGSchema) -> None:
    """Validate a fresh result-tree view without reserializing the candidate."""
    # Document delivery flattens arrays; the serialized result still has
    # the original array shape, which is not an XML validation candidate.
    if any(isinstance(item, XdmArray) for item in result.principal):
        raise ResultShapeError(
            "the principal result is not a document tree; target validation requires XML documents"
        )
    try:
        result._to_document(schema, uri=None, capture=False)
    except ValidationError as error:
        raise _InvalidDocument("target", error.report) from error


def _unsafe_uri(uri: str) -> ResourcePolicyError:
    return ResourcePolicyError(f"unsafe secondary result URI or reference: {uri!r}")


def _split_result_uri(uri: str) -> SplitResult:
    # urlsplit silently removes some controls; inspect the original first.
    if uri != uri.strip() or re.search(r"[\x00-\x1f\x7f?#]", uri) or _INVALID_PERCENT.search(uri):
        raise _unsafe_uri(uri)
    try:
        return urlsplit(uri)
    except ValueError as error:
        raise _unsafe_uri(uri) from error


def _path_components(path: str, uri: str) -> tuple[str, ...]:
    components: list[str] = []
    for encoded in path.split("/"):
        try:
            name = unquote(encoded, encoding="utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise _unsafe_uri(uri) from error
        if (
            not name
            or name != name.strip()
            or name.endswith(".")
            or _UNSAFE_NAME.search(name)
            or _DEVICE_NAME.fullmatch(name.partition(".")[0])
        ):
            # '%' after one decode is unfit for mapping even when followed
            # by an incomplete second escape. Windows device names are unsafe
            # even with a suffix, and trailing dots can alias other names.
            raise _unsafe_uri(uri)
        try:
            os.fsencode(name)
        except UnicodeEncodeError as error:
            raise _unsafe_uri(uri) from error
        components.append(name)
    return tuple(components)


def _relative_destination(uri: str, base_uri: str) -> Path:
    """Map a resolved absolute URI to a relative local destination."""
    parts = _split_result_uri(uri)
    base = urlsplit(base_uri)
    base_directory = base.path.rpartition("/")[0] + "/"
    if (parts.scheme, parts.netloc) == (base.scheme, base.netloc) and parts.path.startswith(
        base_directory
    ):
        return Path(*_path_components(parts.path[len(base_directory) :], uri))
    if parts.scheme in ("http", "https") and parts.netloc and parts.path.startswith("/"):
        return Path(*_path_components(parts.path[1:], uri))
    raise _unsafe_uri(uri)


def _explicit_path(path: Path) -> Path:
    """Resolve the operator's parent path without following the destination itself."""
    absolute = Path(os.path.abspath(path))
    return Path(os.path.realpath(absolute.parent)) / absolute.name


def _check_destination(path: Path, *, overwrite: bool, create_parents: bool) -> None:
    if create_parents and not hasattr(os, "O_NOFOLLOW"):
        raise ResourcePolicyError("--result-dir requires safe directory operations")
    directory = path.parent
    for parent in reversed(path.parents):
        try:
            mode = parent.lstat().st_mode
        except FileNotFoundError:
            if not create_parents:
                raise ResourcePolicyError(
                    f"output destination {path} has no directory {parent}"
                ) from None
            directory = parent.parent
            break
        if stat.S_ISLNK(mode):
            raise ResourcePolicyError(f"output destination {path} crosses a symlink: {parent}")
        if not stat.S_ISDIR(mode):
            raise ResourcePolicyError(
                f"output destination {path} has a non-directory parent: {parent}"
            )
    if not os.access(directory, os.W_OK | os.X_OK):
        raise ResourcePolicyError(f"output destination {path} is not writable in {directory}")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mode):
        raise ResourcePolicyError(f"output destination {path} is a symlink")
    if not stat.S_ISREG(mode):
        raise ResourcePolicyError(f"output destination {path} is not a regular file")
    if not overwrite:
        raise ResourcePolicyError(f"output destination {path} exists; use --overwrite")


def _path_key(path: Path) -> tuple[str, ...]:
    return tuple(normalize("NFC", normalize("NFC", part).casefold()) for part in path.parts)


def _check_collisions(paths: Sequence[Path]) -> None:
    files: set[tuple[str, ...]] = set()
    directories: dict[tuple[str, ...], Path] = {}
    for path in paths:
        key = _path_key(path)
        if key in files or key in directories:
            raise ResourcePolicyError(f"output destination collision at {path}")
        files.add(key)
        for parent in path.parents:
            parent_key = _path_key(parent)
            if parent_key in files or directories.setdefault(parent_key, parent) != parent:
                raise ResourcePolicyError(f"output destination collision at {parent}")


@contextmanager
def _open_parent(path: Path, *, create: bool) -> Iterator[int | None]:
    """Pin each directory and refuse symlink substitutions while descending."""
    if not hasattr(os, "O_NOFOLLOW"):
        # Only the caller's explicit principal path can reach this fallback.
        yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parent.parts[1:]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(component, dir_fd=fd)
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _publish(data: IO[bytes], path: Path, *, overwrite: bool, create_parents: bool) -> None:
    with _open_parent(path, create=create_parents) as directory:
        # Publish by inode replacement, so overwriting a hard link never writes
        # into another name for its old inode. A no-overwrite publish cannot
        # replace a destination created since preflight.
        temporary_name = ".pyxsd-" + secrets.token_hex(16)
        temporary = path.with_name(temporary_name) if directory is None else temporary_name
        target = path if directory is None else path.name
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                shutil.copyfileobj(data, stream)
            if overwrite:
                os.replace(temporary, target, src_dir_fd=directory, dst_dir_fd=directory)
            else:
                os.link(
                    temporary,
                    target,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                    follow_symlinks=directory is None,
                )
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)


class _CliOutputs:
    def __init__(self, args: argparse.Namespace) -> None:
        self.principal = None if args.o is None else _explicit_path(args.o)
        self.root = None if args.result_dir is None else _explicit_path(args.result_dir)
        self.base_uri: str | None = args.output_uri
        if self.root is not None:
            if self.base_uri is None:
                self.base_uri = _RESULT_BASE
            parts = _split_result_uri(self.base_uri)
            if not parts.netloc and not parts.path.startswith("/"):
                raise _unsafe_uri(self.base_uri)
        self.overwrite: bool = args.overwrite

    def _authorize_secondary_reference(self, href: str) -> None:
        if self.root is None:
            return
        parts = _split_result_uri(href)
        if parts.scheme in ("http", "https") and parts.netloc and parts.path.startswith("/"):
            _path_components(parts.path[1:], href)
        elif not parts.scheme and not parts.netloc and not parts.path.startswith("/"):
            _path_components(parts.path, href)
        else:
            raise _unsafe_uri(href)

    def _secondary_path(self, uri: str) -> Path:
        root = cast(Path, self.root)
        return root / _relative_destination(uri, cast(str, self.base_uri))

    def authorize(self, uri: str, *, principal: bool) -> None:
        if principal:
            if self.principal is not None:
                _check_destination(self.principal, overwrite=self.overwrite, create_parents=False)
        elif self.root is not None:
            _check_destination(
                self._secondary_path(uri), overwrite=self.overwrite, create_parents=True
            )

    def write(self, result: TransformationResult, overrides: Mapping[str, str]) -> None:
        if result.principal_entry.output_uri is None:
            # The write seam requires an absolute identity. Don't introduce a
            # stylesheet-visible base when neither URI option set one.
            result = replace(
                result, principal_entry=replace(result.principal_entry, output_uri=_PRINCIPAL_ID)
            )
        principal_uri = cast(str, result.principal_entry.output_uri)
        self.authorize(principal_uri, principal=True)
        destinations: list[tuple[str | None, Path | None]] = [(None, self.principal)]
        for secondary_uri in result.secondary:
            self.authorize(secondary_uri, principal=False)
            if self.root is None:
                print(f"pyxsd xslt: secondary result retained: {secondary_uri}", file=sys.stderr)
            else:
                destinations.append((secondary_uri, self._secondary_path(secondary_uri)))
        _check_collisions([path for _, path in destinations if path is not None])

        # Complete all serialization and budget checks before publishing any
        # output. Spill large results to anonymous temporary storage.
        with ExitStack() as stack:
            staged: list[tuple[IO[bytes], Path | None, bool]] = []
            for uri, path in destinations:
                spool = stack.enter_context(SpooledTemporaryFile(max_size=1024 * 1024))
                result.write(spool, uri, parameters=overrides if uri is None else None)
                spool.seek(0)
                staged.append((spool, path, uri is not None))
            for data, path, secondary in staged:
                if path is None:
                    with open(sys.stdout.fileno(), "wb", closefd=False) as stdout:
                        shutil.copyfileobj(data, stdout)
                else:
                    _publish(data, path, overwrite=self.overwrite, create_parents=secondary)


def _argument_error(parser: argparse.ArgumentParser, error: _ArgumentError) -> int:
    """Report one option failure with argparse's usage shape and status 2."""
    parser.print_usage(sys.stderr)
    print(f"{parser.prog}: error: {error}", file=sys.stderr)
    return 2


def _parameter_entries(values: Sequence[str], option: str) -> list[tuple[str, str]]:
    """Split repeated ``NAME=VALUE`` options without evaluating values."""
    entries: list[tuple[str, str]] = []
    for value in values:
        name, separator, parameter_value = value.partition("=")
        if not separator:
            raise _ArgumentError(f"{option} expects a parameter NAME=VALUE, got {value!r}")
        if not name:
            raise _ArgumentError(f"{option} requires a non-empty parameter name")
        entries.append((name, parameter_value))
    return entries


def _needs_namespaces(entries: Sequence[tuple[str, str]]) -> bool:
    """Whether any parameter uses a lexical prefix that needs the stylesheet."""
    return any(not name.startswith(("Q{", "{")) and ":" in name for name, _ in entries)


def _stylesheet_namespaces(path: Path, resources: _CliResources) -> Mapping[str, str]:
    """Read the principal stylesheet's in-scope namespaces without compiling it."""
    data = resources.read(os.fspath(path), base=None, purpose="schema")
    return XdmDocument.parse(
        data.content, source_name=data.source_id
    ).root_element.in_scope_namespaces


def _expand_parameters(
    entries: Sequence[tuple[str, str]],
    namespaces: Mapping[str, str],
    option: str,
) -> dict[str, str]:
    """Expand and de-duplicate one parameter channel's names."""
    parameters: dict[str, str] = {}
    for name, value in entries:
        try:
            expanded = expand_parameter_name(name, namespaces)
        except (TypeError, ValueError) as error:
            raise _ArgumentError(f"{option}: {error}") from error
        if expanded in parameters:
            raise _ArgumentError(f"duplicate parameter name {expanded!r} in {option}")
        parameters[expanded] = value
    return parameters


def _reject_cross_channel_duplicates(runtime: Mapping[str, str], static: Mapping[str, str]) -> None:
    """Keep the runtime and static parameter channels disjoint by name."""
    duplicates = runtime.keys() & static.keys()
    if duplicates:
        names = ", ".join(sorted(duplicates))
        raise _ArgumentError("duplicate parameter name across --param and --static-param: " + names)


def _validate_options(args: argparse.Namespace) -> None:
    """Reject malformed or conflicting options before compiling anything."""
    if args.initial_template is not None and args.initial_mode is not None:
        raise _ArgumentError("--initial-template and --initial-mode are mutually exclusive")
    if args.initial_mode is not None and args.input is None:
        raise _ArgumentError("--initial-mode requires INPUT")
    if args.source_schema is not None and args.input is None:
        raise _ArgumentError("--source-schema requires INPUT")
    if args.source_schema is None and args.source_schema_format is not None:
        raise _ArgumentError("--source-schema-format requires --source-schema")
    if args.target_schema is None and args.target_schema_format is not None:
        raise _ArgumentError("--target-schema-format requires --target-schema")
    if args.base_uri is not None:
        if not args.base_uri:
            raise _ArgumentError("--base-uri must not be empty")
        if args.input is None:
            raise _ArgumentError("--base-uri requires INPUT")
    if args.output_uri is not None:
        try:
            absolute = bool(urlsplit(args.output_uri).scheme)
        except ValueError:
            absolute = False
        if not absolute:
            raise _ArgumentError("--output-uri must be an absolute URI")
    if args.encoding is not None:
        try:
            codecs.lookup(args.encoding)
        except LookupError:
            raise _ArgumentError(f"unknown --encoding {args.encoding!r}") from None


@dataclass(frozen=True)
class _SourceInput:
    """The transform argument and the optional lazy source path."""

    value: object
    path: Path | None = None


def _source_input(
    args: argparse.Namespace,
    resources: _CliResources,
    budget: ExecutionBudget,
    *,
    capture_path: bool = False,
) -> _SourceInput:
    """Return the source argument, honoring an explicit source base URI.

    ``capture_path`` makes a plain path source one admitted byte capture so
    source validation and execution consume the same revision.
    """
    if args.input == "-":
        # read(size) on a buffered tty can consume the Ctrl-D EOF internally
        # and then wait for more input. Read each available chunk exactly once.
        stdin = SimpleNamespace(read=cast(BufferedReader, sys.stdin.buffer).read1)
        captured = CaptureSource.from_input(stdin, _charge_input=budget.charge_resource_bytes)
        return _SourceInput(XdmDocument.parse(captured.data, base_uri=args.base_uri))
    path = Path(args.input)
    if args.base_uri is None and not capture_path:
        return _SourceInput(path, path=path)
    # Resolve the caller's path once. The local file-URI policy reads that
    # resolved path without resolving the original symlink again.
    document_uri = path.resolve().as_uri()
    data = resources.read(document_uri, base=None, purpose="instance")
    budget.charge_resource_bytes(len(data.content))
    return _SourceInput(
        XdmDocument.parse(
            data.content,
            source_name=os.fspath(path),
            document_uri=document_uri,
            base_uri=args.base_uri,
        )
    )


def _serialization_overrides(args: argparse.Namespace) -> dict[str, str]:
    """Collect only the serialization options the caller supplied."""
    candidates = (
        ("method", args.method),
        ("encoding", args.encoding),
        ("indent", args.indent),
        ("omit-xml-declaration", args.omit_xml_declaration),
    )
    return {name: value for name, value in candidates if value is not None}
