"""Prepared-interpreter runner rendering XRechnung facts to PDF.

Executed as ``python -m pyxsd_catalog.runners.reportlab`` with one
protocol-v1 request on stdin and one reply on stdout. The runner touches
no file and no network; it renders the request's JSON-safe ``facts``
object through the same layout code as the in-process adapter. ReportLab
is imported lazily by that adapter; importing this module never imports
the renderer.
"""

from __future__ import annotations

import sys
from base64 import b64encode
from collections.abc import Mapping, Sequence
from importlib.metadata import PackageNotFoundError, version

from pyxsd_catalog.adapters.xrechnung_reportlab import _load_reportlab, render_facts_pdf_bytes
from pyxsd_catalog.runners._protocol import (
    ProtocolError,
    error_reply,
    read_request,
    write_reply,
)

__all__ = ["CAPABILITY", "main", "probe", "render"]

CAPABILITY = "render.xrechnung.pdf"


def render(request: Mapping[str, object]) -> bytes:
    """Render one facts request to PDF bytes.

    The request's ``input`` object carries ``facts``: the same JSON-safe
    mapping the in-process adapter builds from a bound invoice document.

    :raises ProtocolError: ``invalid-request`` for a malformed request,
        ``protocol-mismatch`` for another capability,
        ``renderer-unavailable`` when ReportLab cannot be loaded, and
        ``conversion-failed`` when rendering fails.
    """
    if not isinstance(request, Mapping):
        raise ProtocolError("invalid-request")
    if request.get("capability") != CAPABILITY:
        raise ProtocolError("protocol-mismatch")
    payload = request.get("input")
    if not isinstance(payload, Mapping):
        raise ProtocolError("invalid-request")
    facts = payload.get("facts")
    if not isinstance(facts, Mapping):
        raise ProtocolError("invalid-request")
    try:
        return render_facts_pdf_bytes(facts)
    except ProtocolError:
        raise
    except (ImportError, OSError) as exc:
        raise ProtocolError("renderer-unavailable") from exc
    except Exception as exc:
        raise ProtocolError("conversion-failed") from exc


def probe() -> dict:
    """Report runner readiness without converting a document."""
    try:
        _load_reportlab()
    except Exception:
        return {"protocol": 1, "capability": CAPABILITY, "ready": False}
    result: dict[str, object] = {"protocol": 1, "capability": CAPABILITY, "ready": True}
    try:
        observed = version("reportlab")
    except PackageNotFoundError:
        observed = None
    if isinstance(observed, str) and observed.strip():
        result["version"] = observed
    return result


def _emit(reply: Mapping[str, object]) -> bool:
    try:
        write_reply(sys.stdout.buffer, reply)
    except Exception:
        return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """Run one probe or one conversion; 2 when no reply can be written."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--probe" in arguments:
        return 0 if _emit(probe()) else 2
    if arguments:
        return 0 if _emit(error_reply("invalid-request", "invalid-request")) else 2
    try:
        request: Mapping[str, object] = read_request(sys.stdin.buffer)
        pdf = render(request)
    except ProtocolError as exc:
        code = str(exc) or "invalid-request"
        return 0 if _emit(error_reply(code, code)) else 2
    except Exception:
        return 0 if _emit(error_reply("conversion-failed", "conversion-failed")) else 2
    reply = {
        "protocol": 1,
        "ok": True,
        "output": {"pdf": b64encode(pdf).decode("ascii")},
    }
    return 0 if _emit(reply) else 2


if __name__ == "__main__":  # pragma: no cover - subprocess entry point
    raise SystemExit(main())
