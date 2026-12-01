"""Schema-less XSLT command-line entry point."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from pyxsd.exceptions import PyXSDError
from pyxsd.xslt.processor import XsltInvocationError, XsltProcessor
from pyxsd.xslt.results import serialization_parameters
from pyxsd.xslt.serialization.serializer import Serializer

__all__ = ["main"]


def main(argv: Sequence[str]) -> int:
    """Run a stylesheet and write its principal result as bytes.

    An omitted source leaves the processor's source absent. Explicit ``-``
    reads XML from redirected stdin. Return 0 on success or help, 2 for
    argument errors, and 3 for transformation or I/O errors.
    """
    parser = argparse.ArgumentParser(prog="pyxsd xslt", description="Run an XSLT stylesheet.")
    parser.add_argument("stylesheet", type=Path, metavar="STYLESHEET")
    parser.add_argument("input", nargs="?", metavar="INPUT", help="XML source path, or - for stdin")
    parser.add_argument("-o", type=Path, metavar="PATH", help="Write the principal result to PATH")
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return cast(int, error.code)  # argparse uses integer statuses for help and usage errors.

    try:
        stylesheet = XsltProcessor().compile(args.stylesheet)
        if args.input is None:
            result = stylesheet.transform()
        elif args.input == "-":
            if sys.stdin.isatty():
                raise PyXSDError("supply XML through stdin when INPUT is -")
            result = stylesheet.transform(sys.stdin.buffer.read())
        else:
            result = stylesheet.transform(Path(args.input))

        for message in result.messages:
            print(message.text, file=sys.stderr)
        for warning in result.warnings:
            print(warning, file=sys.stderr)

        # Default stylesheet delivery populates the principal serialized view.
        entry = result.principal_entry
        principal = Serializer.encode(
            cast(str, entry.serialized), serialization_parameters(entry, None)
        )
        if args.o is None:
            # Finish the binary write here so I/O errors reach the CLI boundary.
            with open(sys.stdout.fileno(), "wb", closefd=False) as stdout:
                stdout.write(principal)
        else:
            args.o.write_bytes(principal)
    except (OSError, PyXSDError, XsltInvocationError, LookupError) as error:
        # Expat can raise LookupError directly for an unknown XML encoding.
        print(f"pyxsd xslt: {error}", file=sys.stderr)
        return 3
    return 0
