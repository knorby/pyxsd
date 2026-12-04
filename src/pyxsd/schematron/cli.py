"""Dedicated ``pyxsd schematron`` validation command.

The command compiles one ISO Schematron schema through the native
:func:`pyxsd.schematron.compile` facade, validates the instance with the
native :meth:`~pyxsd.schematron.SchematronSchema.validate` runtime, and emits
the native :meth:`~pyxsd.schematron.SchematronReport.to_svrl` or
:meth:`~pyxsd.schematron.SchematronReport.to_json` projection.  It is an
adapter only: validity, outcome order, phases, parameters, and report shape
all come from the native objects.

A valid completed validation returns 0 and an invalid completed validation
returns 1; both write the successful report to stdout or the requested output
path.  Argument errors return 2, and compile, evaluation, policy, resource
limit, serialization, or output failures return 3 with a diagnostic on stderr
and no report bytes.  An operational failure is never converted into SVRL.

Local includes, imported XSLT modules, and subordinate documents are read
through the native default policies, which reach local files only.  A network
reference is therefore a policy denial, never a fallback read.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import cast

from pyxsd.exceptions import PyXSDError
from pyxsd.schematron.model import SchematronReport
from pyxsd.schematron.schema import compile as compile_schematron

__all__ = ["main"]

_REPORT_FORMATS = ("svrl", "json")


class _ArgumentError(ValueError):
    """One command-line value has the wrong shape."""


def main(argv: Sequence[str]) -> int:
    """Validate one instance and write its native report.

    ``argv`` is the argument list after the ``schematron`` command word.
    ``--schema`` and the ``instance`` positional identify local rule and
    instance files.  ``--report`` defaults to SVRL; ``json`` selects the
    deterministic native JSON projection.  Repeated ``--param NAME=VALUE``
    values bind declared schema parameters as literal strings.  ``-o`` writes
    the report bytes to a path instead of stdout.

    Return 0 for a valid completed validation, 1 for an invalid one, 2 for
    argument errors, and 3 for a compile, evaluation, policy, resource-limit,
    serialization, or output failure.
    """
    parser = argparse.ArgumentParser(
        prog="pyxsd schematron",
        description="Validate one XML instance against a Schematron schema.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--schema", required=True, type=Path, metavar="RULES", help="Schematron schema to compile"
    )
    parser.add_argument("instance", type=Path, metavar="INSTANCE", help="XML instance to validate")
    parser.add_argument("--phase", metavar="PHASE", help="Select a declared phase")
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Bind a declared schema parameter as a literal string; repeatable",
    )
    parser.add_argument(
        "--report",
        choices=_REPORT_FORMATS,
        default="svrl",
        metavar="svrl|json",
        help="Report projection (default: svrl)",
    )
    parser.add_argument("-o", type=Path, metavar="PATH", help="Write the report to PATH")
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return cast(int, error.code)  # argparse uses integer statuses for help and usage errors.

    try:
        parameters = _parameter_entries(args.param)
    except _ArgumentError as error:
        parser.print_usage(sys.stderr)
        print(f"{parser.prog}: error: {error}", file=sys.stderr)
        return 2

    try:
        schema = compile_schematron(args.schema)
        report = schema.validate(args.instance, phase=args.phase, parameters=parameters)
        data = _report_bytes(report, args.report)
        if args.o is None:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        else:
            _publish(args.o, data)
    except (OSError, PyXSDError, ValueError) as error:
        print(f"pyxsd schematron: {error}", file=sys.stderr)
        return 3
    return 0 if report.is_valid else 1


def _parameter_entries(values: Sequence[str]) -> Mapping[str, str]:
    """Split repeated ``NAME=VALUE`` options into literal string values."""
    parameters: dict[str, str] = {}
    for value in values:
        name, separator, parameter_value = value.partition("=")
        if not separator:
            raise _ArgumentError(f"--param expects a parameter NAME=VALUE, got {value!r}")
        if not name:
            raise _ArgumentError("--param requires a non-empty parameter name")
        parameters[name] = parameter_value
    return parameters


def _report_bytes(report: SchematronReport, projection: str) -> bytes:
    """Encode the requested native report projection as UTF-8 bytes."""
    text = report.to_svrl() if projection == "svrl" else report.to_json()
    return text.encode("utf-8")


def _publish(path: Path, data: bytes) -> None:
    """Publish *data* at *path* by inode replacement, never partially.

    The temporary file is created beside the destination so ``os.replace`` is
    atomic on one filesystem.  An existing destination is replaced, matching
    the command's plain ``-o`` path convention.  Any failure removes the
    temporary file and leaves the destination as it was.
    """
    temporary = path.with_name(f".pyxsd-schematron-{secrets.token_hex(16)}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)
