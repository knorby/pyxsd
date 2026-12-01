"""Schema-less XSLT command-line entry point."""

import argparse
import codecs
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from pyxsd.exceptions import PyXSDError
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt.expression_host import expand_parameter_name
from pyxsd.xslt.processor import XsltInvocationError, XsltProcessor
from pyxsd.xslt.results import serialization_parameters
from pyxsd.xslt.serialization.serializer import Serializer

__all__ = ["main"]

_METHODS = ("xml", "xhtml", "html", "text", "json", "adaptive")
_YES_NO = ("yes", "no")


class _ArgumentError(ValueError):
    """One command-line option is malformed or inconsistent."""


def main(argv: Sequence[str]) -> int:
    """Run a stylesheet and write its principal result as bytes.

    An omitted source leaves the processor's source absent. Explicit ``-``
    reads XML from stdin until EOF. Return 0 on success or help, 2 for
    argument errors, and 3 for transformation or I/O errors.
    """
    parser = argparse.ArgumentParser(prog="pyxsd xslt", description="Run an XSLT stylesheet.")
    parser.add_argument("stylesheet", type=Path, metavar="STYLESHEET")
    parser.add_argument("input", nargs="?", metavar="INPUT", help="XML source path, or - for stdin")
    parser.add_argument("-o", type=Path, metavar="PATH", help="Write the principal result to PATH")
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
        namespaces = (
            _stylesheet_namespaces(args.stylesheet)
            if _needs_namespaces((*runtime_entries, *static_entries))
            else {}
        )
        runtime_parameters = _expand_parameters(runtime_entries, namespaces, "--param")
        static_parameters = _expand_parameters(static_entries, namespaces, "--static-param")
        _reject_cross_channel_duplicates(runtime_parameters, static_parameters)

        stylesheet = XsltProcessor().compile(
            args.stylesheet, static_parameters=static_parameters or None
        )
        invocation: dict[str, Any] = {
            "parameters": runtime_parameters or None,
            "initial_template": args.initial_template,
            "initial_mode": args.initial_mode,
            "output_uri": args.output_uri,
        }
        if args.input is None:
            result = stylesheet.transform(**invocation)
        else:
            result = stylesheet.transform(_source_input(args), **invocation)

        for message in result.messages:
            print(message.text, file=sys.stderr)
        for warning in result.warnings:
            print(warning, file=sys.stderr)

        overrides = _serialization_overrides(args)
        # Overrides come from the existing result view; defaults reuse the
        # stylesheet delivery's already-populated string.
        entry = result.principal_entry
        serialized = (
            result.serialize(None, parameters=overrides)
            if overrides
            else cast(str, entry.serialized)
        )
        principal = Serializer.encode(
            serialized, serialization_parameters(entry, overrides or None)
        )
        if args.o is None:
            # Finish the binary write here so I/O errors reach the CLI boundary.
            with open(sys.stdout.fileno(), "wb", closefd=False) as stdout:
                stdout.write(principal)
        else:
            args.o.write_bytes(principal)
    except _ArgumentError as error:
        return _argument_error(parser, error)
    except (OSError, PyXSDError, XsltInvocationError, LookupError) as error:
        # Expat can raise LookupError directly for an unknown XML encoding.
        for message in getattr(error, "messages", ()):
            print(message.text, file=sys.stderr)
        for warning in getattr(error, "warnings", ()):
            print(warning, file=sys.stderr)
        print(f"pyxsd xslt: {error}", file=sys.stderr)
        return 3
    return 0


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


def _stylesheet_namespaces(path: Path) -> Mapping[str, str]:
    """Read the principal stylesheet's in-scope namespaces without compiling it."""
    return XdmDocument.parse(path).root_element.in_scope_namespaces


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
    if args.base_uri is not None:
        if not args.base_uri:
            raise _ArgumentError("--base-uri must not be empty")
        if args.input is None:
            raise _ArgumentError("--base-uri requires INPUT")
    if args.output_uri is not None and not urlsplit(args.output_uri).scheme:
        raise _ArgumentError("--output-uri must be an absolute URI")
    if args.encoding is not None:
        try:
            codecs.lookup(args.encoding)
        except LookupError:
            raise _ArgumentError(f"unknown --encoding {args.encoding!r}") from None


def _source_input(args: argparse.Namespace) -> object:
    """Return the source argument, honoring an explicit source base URI."""
    if args.input == "-":
        data = sys.stdin.buffer.read()
        if args.base_uri is None:
            return data
        return XdmDocument.parse(data, base_uri=args.base_uri)
    path = Path(args.input)
    if args.base_uri is None:
        return path
    return XdmDocument.parse(path, base_uri=args.base_uri)


def _serialization_overrides(args: argparse.Namespace) -> dict[str, str]:
    """Collect only the serialization options the caller supplied."""
    candidates = (
        ("method", args.method),
        ("encoding", args.encoding),
        ("indent", args.indent),
        ("omit-xml-declaration", args.omit_xml_declaration),
    )
    return {name: value for name, value in candidates if value is not None}
