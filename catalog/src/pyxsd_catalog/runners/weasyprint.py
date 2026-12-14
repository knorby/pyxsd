"""Prepared-interpreter runner rendering an XHTML package to PDF.

Executed as ``python -m pyxsd_catalog.runners.weasyprint`` with one
protocol-v1 request on stdin and one reply on stdout. The runner touches
no file and no network: resource requests resolve only against the bag
built from the request's supplied resources, and every other request is
denied. WeasyPrint is imported lazily; importing this module never imports
the renderer.
"""

from __future__ import annotations

import io
import sys
from base64 import b64decode, b64encode
from binascii import Error as BinasciiError
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from importlib.metadata import PackageNotFoundError, version

from pyxsd.pipeline.errors import ResourceUriError
from pyxsd.pipeline.resources import PipelineResource, ResourceBag
from pyxsd.pipeline.values import SourceRef
from pyxsd.resource_policy import policy_compilation
from pyxsd_catalog.adapters.weasyprint import PolicyUrlFetcher, _load_renderer, _StopRendering
from pyxsd_catalog.runners._protocol import (
    ProtocolError,
    error_reply,
    read_request,
    write_reply,
)

__all__ = ["CAPABILITY", "main", "probe", "render"]

CAPABILITY = "render.xhtml.pdf"
_BASE_URI = "https://pyxsd.invalid/invoice.xhtml"


def _decode(value: object) -> bytes:
    if not isinstance(value, str):
        raise ProtocolError("invalid-request")
    try:
        return b64decode(value, validate=True)
    except (BinasciiError, ValueError) as exc:
        raise ProtocolError("invalid-request") from exc


def _resources(raw: object) -> ResourceBag:
    if not isinstance(raw, list):
        raise ProtocolError("invalid-request")
    source = SourceRef(_BASE_URI)
    members: list[PipelineResource] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ProtocolError("invalid-request")
        uri = item.get("uri")
        media_type = item.get("media_type")
        if not isinstance(uri, str) or (media_type is not None and not isinstance(media_type, str)):
            raise ProtocolError("invalid-request")
        try:
            members.append(
                PipelineResource.from_bytes(
                    uri, _decode(item.get("data")), media_type=media_type, origin=source
                )
            )
        except ResourceUriError as exc:
            raise ProtocolError("invalid-request") from exc
    try:
        return ResourceBag(members)
    except ResourceUriError as exc:
        raise ProtocolError("invalid-request") from exc


def render(request: Mapping[str, object]) -> bytes:
    """Render one XHTML package request to PDF bytes.

    The request's ``input`` object carries base64 ``xhtml`` bytes and a
    ``resources`` list of ``{uri, media_type, data}`` entries whose ``data``
    is base64. Only those resources resolve during rendering.

    :raises ProtocolError: ``invalid-request`` for a malformed request,
        ``protocol-mismatch`` for another capability,
        ``renderer-unavailable`` when WeasyPrint cannot be loaded, and
        ``conversion-failed`` when rendering or a denied fetch fails.
    """
    if not isinstance(request, Mapping):
        raise ProtocolError("invalid-request")
    if request.get("capability") != CAPABILITY:
        raise ProtocolError("protocol-mismatch")
    payload = request.get("input")
    if not isinstance(payload, Mapping):
        raise ProtocolError("invalid-request")
    xhtml = _decode(payload.get("xhtml"))
    bag = _resources(payload.get("resources", []))
    try:
        # WeasyPrint prints a banner to stdout when its native libraries
        # are missing; keep stdout reserved for the protocol reply.
        with redirect_stdout(io.StringIO()):
            html_factory, response_factory = _load_renderer()
    except Exception as exc:
        raise ProtocolError("renderer-unavailable") from exc
    fetcher = PolicyUrlFetcher(resource_bag=bag, base_uri=_BASE_URI)
    fetch_failure: tuple[str, Exception] | None = None

    def fetch_url(url: str) -> object:
        nonlocal fetch_failure
        if fetch_failure is not None:
            raise _StopRendering
        try:
            response = fetcher.fetch(url)
            if response_factory is None:
                return dict(response)
            return response_factory(
                response["redirected_url"],
                response["string"],
                {"Content-Type": response["mime_type"]},
            )
        except Exception as exc:
            fetch_failure = (url, exc)
            raise _StopRendering from exc

    try:
        with (
            redirect_stdout(io.StringIO()),
            policy_compilation(fetcher.policy, root_read=False),
        ):
            pdf = html_factory(
                string=xhtml, base_url=fetcher.base_url, url_fetcher=fetch_url
            ).write_pdf()
    except _StopRendering as exc:
        raise ProtocolError("conversion-failed") from exc.__cause__ or exc
    except Exception as exc:
        raise ProtocolError("conversion-failed") from exc
    if fetch_failure is not None:
        raise ProtocolError("conversion-failed") from fetch_failure[1]
    if not isinstance(pdf, bytes) or not pdf:
        raise ProtocolError("conversion-failed")
    return pdf


def probe() -> dict:
    """Report runner readiness without converting a document."""
    try:
        with redirect_stdout(io.StringIO()):
            _load_renderer()
    except Exception:
        return {"protocol": 1, "capability": CAPABILITY, "ready": False}
    result: dict[str, object] = {"protocol": 1, "capability": CAPABILITY, "ready": True}
    try:
        observed = version("weasyprint")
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
