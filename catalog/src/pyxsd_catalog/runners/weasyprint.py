"""Prepared-interpreter runner rendering an XHTML package to PDF.

Executed as ``python -m pyxsd_catalog.runners.weasyprint`` with one
protocol-v1 request on stdin and one reply on stdout. The request names the
primary member and the logical base and carries the verified primary bytes
with their digest and every bag member; the runner rebuilds that one logical
package and renders it. The runner touches no file and no network: resource
requests resolve only against the bag built from the request's supplied
resources, and every other request is denied. WeasyPrint is imported lazily;
importing this module never imports the renderer.
"""

from __future__ import annotations

import io
import re
import sys
from base64 import b64decode, b64encode
from binascii import Error as BinasciiError
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from urllib.parse import quote, unquote, urlsplit

from pyxsd.pipeline.errors import ResourceUriError
from pyxsd.pipeline.resources import PipelineResource, ResourceBag
from pyxsd.pipeline.values import SourceRef
from pyxsd.resource_policy import policy_compilation
from pyxsd_catalog.adapters._pdf import PDF_MAGIC, strip_generator_marker
from pyxsd_catalog.adapters.weasyprint import PolicyUrlFetcher, _load_renderer, _StopRendering
from pyxsd_catalog.runners._protocol import (
    ProtocolError,
    error_reply,
    read_request,
    write_reply,
)

__all__ = ["CAPABILITY", "main", "probe", "render"]

CAPABILITY = "render.xhtml.pdf"
_URL_CONTROL = re.compile(r"[\x00-\x20\x7f\\]")


def _decode(value: object) -> bytes:
    if not isinstance(value, str):
        raise ProtocolError("invalid-request")
    try:
        return b64decode(value, validate=True)
    except (BinasciiError, ValueError) as exc:
        raise ProtocolError("invalid-request") from exc


def _text(payload: Mapping[str, object], name: str) -> str:
    """Return the nonblank string field *name* of ``payload``'s input."""
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise ProtocolError("invalid-request")
    return value


def _check_base_uri(base_uri: str, document_uri: str) -> None:
    """Require *base_uri* to be the canonical absolute URI of *document_uri*.

    This mirrors package inspection's logical base contract: an HTTP(S) or
    file URI at the same member path, without credentials, query, fragment,
    or non-canonical path spelling.

    :raises ProtocolError: The base does not identify the primary member.
    """
    if _URL_CONTROL.search(base_uri):
        raise ProtocolError("invalid-request")
    try:
        parts = urlsplit(base_uri)
        _ = parts.port
    except ValueError as exc:
        raise ProtocolError("invalid-request") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https", "file"}:
        raise ProtocolError("invalid-request")
    if scheme == "file":
        if parts.netloc != "":
            raise ProtocolError("invalid-request")
    elif parts.hostname is None or parts.username is not None:
        raise ProtocolError("invalid-request")
    if "?" in base_uri or "#" in base_uri or not parts.path.startswith("/"):
        raise ProtocolError("invalid-request")
    try:
        member = unquote(parts.path[1:], errors="strict")
    except UnicodeDecodeError as exc:
        raise ProtocolError("invalid-request") from exc
    if member != document_uri or parts.path != "/" + quote(member):
        raise ProtocolError("invalid-request")


def _resources(raw: object, base_uri: str) -> ResourceBag:
    if not isinstance(raw, list):
        raise ProtocolError("invalid-request")
    source = SourceRef(base_uri)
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

    The request's ``input`` object carries ``document_uri`` (the primary
    member path), ``base_uri`` (the logical base), base64 ``xhtml`` primary
    bytes with their ``sha256`` digest, and a ``resources`` list of
    ``{uri, media_type, data}`` entries whose ``data`` is base64. The primary
    member must be among them with the same bytes. Only those resources
    resolve during rendering.

    :raises ProtocolError: ``invalid-request`` for a malformed request whose
        fields, digest, or primary member do not agree,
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
    document_uri = _text(payload, "document_uri")
    base_uri = _text(payload, "base_uri")
    _check_base_uri(base_uri, document_uri)
    xhtml = _decode(payload.get("xhtml"))
    digest = sha256(xhtml).hexdigest()
    if payload.get("sha256") != digest:
        raise ProtocolError("invalid-request")
    bag = _resources(payload.get("resources", []), base_uri)
    try:
        primary = bag.get(document_uri)
    except (KeyError, ResourceUriError) as exc:
        raise ProtocolError("invalid-request") from exc
    if primary.sha256 != digest:
        raise ProtocolError("invalid-request")
    try:
        # WeasyPrint prints a banner to stdout when its native libraries are
        # missing; keep stdout reserved for the protocol reply.
        with redirect_stdout(io.StringIO()):
            html_factory, response_factory = _load_renderer()
    except Exception as exc:
        raise ProtocolError("renderer-unavailable") from exc
    fetcher = PolicyUrlFetcher(resource_bag=bag, base_uri=base_uri)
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
            ).write_pdf(finisher=strip_generator_marker)
    except _StopRendering as exc:
        raise ProtocolError("conversion-failed") from exc.__cause__ or exc
    except Exception as exc:
        raise ProtocolError("conversion-failed") from exc
    if fetch_failure is not None:
        raise ProtocolError("conversion-failed") from fetch_failure[1]
    if not isinstance(pdf, bytes) or not pdf.startswith(PDF_MAGIC):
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
