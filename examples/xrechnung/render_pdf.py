"""Render a UBL invoice as a PDF report through the catalog ReportLab adapter.

The PDF renderer is provided by the ``pyxsd-catalog[xrechnung]`` extra, not
by a core dependency. This module stays importable without that extra: the
adapter is imported lazily inside :func:`render_pdf`, which delegates the
rendering to
:func:`pyxsd_catalog.adapters.xrechnung_reportlab.render_pdf_bytes` and
writes the returned bytes to the destination. ``render_html.py`` stays
dependency-free.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pyxsd import Document

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from examples.xrechnung.render_html import (
    DEFAULT_SAMPLE,
    default_output,
    default_sample,
    load_invoice,
)


def render_pdf(document: Document, dest: Path) -> Path:
    """Render *document* as a PDF report and return the written path."""
    from pyxsd_catalog.adapters.xrechnung_reportlab import render_pdf_bytes

    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(render_pdf_bytes(document))
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a UBL invoice as a PDF report.")
    parser.add_argument(
        "invoice",
        nargs="?",
        type=Path,
        help=f"UBL XML file (default: the pinned {DEFAULT_SAMPLE})",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=default_output("invoice.pdf"),
        help="output path (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    document = load_invoice(args.invoice or default_sample())
    if document.report.has_errors:
        print(
            f"warning: {document.report.error_count} schema error(s); rendering anyway",
            file=sys.stderr,
        )
    print(f"wrote {render_pdf(document, args.out)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
