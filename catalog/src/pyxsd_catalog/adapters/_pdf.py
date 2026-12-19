"""PDF output hygiene shared by the WeasyPrint catalog transports."""

from __future__ import annotations

PDF_MAGIC = b"%PDF"


def strip_generator_marker(_document: object, pdf: object) -> None:
    """Remove the renderer's generator marker from a pydyf PDF in flight.

    Pass this as ``HTML.write_pdf(finisher=...)`` so the serialized bytes
    carry no generator notice while the document's own title and subject stay
    intact. A PDF object without an ``info`` dictionary is left alone.
    """
    info = getattr(pdf, "info", None)
    if info is not None:
        info.pop("Producer", None)
