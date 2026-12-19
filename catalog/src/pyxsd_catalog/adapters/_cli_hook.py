"""In-process hook staged for the confined WeasyPrint CLI transport.

The CLI transport copies this module into its temporary workspace, writes a
``sitecustomize`` module beside it, and puts that directory first on the
child's ``PYTHONPATH``. Inside the WeasyPrint CLI Python process the hook

* serves packaged member URLs from the staged workspace: a file URL below the
  staged workspace and an HTTP(S) URL at the logical package origin both map
  to their member file below the package root, while any other file URL is
  refused instead of read from the host filesystem;
* removes the renderer's ``/Producer`` generator marker from the PDF before
  it is written, keeping the document's title and subject.

A generated ``sitecustomize`` exits the child when installation fails, so the
CLI can never fall back to its own resolver or metadata writer. Each PDF the
patched renderer produces is recorded with the per-run activation token and
its SHA-256 digest. The parent transport requires that exact token and the
digest of the returned ``output.pdf`` before accepting any output, so a CLI
wrapper that skips ``PYTHONPATH``/``sitecustomize`` (for example isolated
Python), renders in an unpatched child process, or writes a different PDF
after a hooked preview fails closed instead of returning an unpatched PDF.
"""

from __future__ import annotations

import mimetypes
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

__all__ = ["PackageUrlDenied", "configure", "install", "resolve"]


class PackageUrlDenied(OSError):
    """A URL that addresses the package but names no staged member."""


@dataclass(frozen=True, slots=True)
class _Staged:
    workspace: Path
    origin: tuple[str, str | None, int | None] | None
    members: frozenset[str]
    activation: tuple[str, str] | None = None


_state: _Staged | None = None


def _origin(parts: Any) -> tuple[str, str | None, int | None]:
    """Return the origin key package inspection compares, with default ports."""
    port = parts.port
    if port is None:
        port = {"https": 443, "http": 80}.get(parts.scheme.lower())
    return parts.scheme.lower(), parts.hostname, port


def _authority(parts: Any, default_port: int | None) -> tuple[str | None, int | None]:
    """Return the host and effective port of *parts* for authority matching."""
    port = parts.port
    if port is None:
        port = default_port
    return parts.hostname, port


def _produced_pdf(result: Any, target: Any) -> bytes | None:
    """Return the PDF bytes a patched renderer produced, when observable."""
    if isinstance(result, bytes):
        return result
    if not isinstance(target, (str, os.PathLike)):
        return None
    try:
        return Path(target).read_bytes()
    except OSError:
        return None


def _record_activation(pdf: bytes) -> None:
    """Append the activation token and digest of one hooked PDF to the marker."""
    state = _state
    if state is None or state.activation is None:
        return
    marker, token = state.activation
    with Path(marker).open("a", encoding="utf-8") as stream:
        stream.write(f"{token}\n{sha256(pdf).hexdigest()}\n")


def configure(
    *,
    workspace: str,
    base_uri: str,
    members: Iterable[str],
    activation: tuple[str, str] | None = None,
) -> None:
    """Point the hook at the staged workspace and the logical package base.

    ``activation`` optionally carries ``(marker_path, token)``; each PDF the
    patched renderer produces appends the token and the PDF digest there so
    the parent can verify both that the hook ran and which PDF it produced.
    """
    global _state
    base = urlsplit(base_uri)
    origin = None if base.scheme.lower() == "file" else _origin(base)
    _state = _Staged(Path(workspace).resolve(), origin, frozenset(members), activation)


def _member_path(path: str) -> str | None:
    """Map an absolute URL path onto a relative member path, or ``None``."""
    segments: list[str] = []
    for raw in path.split("/"):
        try:
            step = unquote(raw, errors="strict")
        except UnicodeDecodeError:
            return None
        if "/" in step or "\\" in step or "\x00" in step:
            return None
        if step == "..":
            if not segments:
                return None
            segments.pop()
        elif step not in ("", "."):
            segments.append(step)
    return "/".join(segments)


def resolve(url: str) -> Path | None:
    """Return the staged file for *url*, or ``None`` to use the CLI fetcher.

    A ``file`` URL below the staged workspace with no authority or a
    root-relative local ``file`` path names a member from the package root.
    A ``file`` URL whose authority is the package's own logical authority
    (the form a scheme-relative package reference takes under the staged file
    base) also names a member; any other authority is cross-origin and
    refused. An HTTP(S) URL at the logical package origin names a member from
    the package root, ignoring any query as package inspection does. Any
    other URL is left to the default fetcher.

    :raises PackageUrlDenied: The hook is not configured, a file URL names a
        cross-origin authority or no staged member, or an HTTP(S) URL at the
        package origin names no staged member.
    """
    state = _state
    if state is None:
        raise PackageUrlDenied(f"packaged URLs are not configured: {url!r}")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme == "file":
        if parts.netloc:
            if state.origin is None:
                raise PackageUrlDenied(f"refused cross-origin file URL: {url!r}")
            try:
                authority = _authority(parts, state.origin[2])
            except ValueError as exc:
                raise PackageUrlDenied(f"refused malformed packaged URL: {url!r}") from exc
            if authority != state.origin[1:]:
                raise PackageUrlDenied(f"refused cross-origin file URL: {url!r}")
            relative = _member_path(parts.path)
            if relative in state.members:
                return state.workspace / relative
            raise PackageUrlDenied(f"refused packaged URL outside the staged members: {url!r}")
        path = unquote(parts.path)
        prefix = str(state.workspace) + "/"
        relative = path[len(prefix) :] if path.startswith(prefix) else _member_path(parts.path)
        if relative in state.members:
            return state.workspace / relative
        raise PackageUrlDenied(f"refused packaged URL outside the staged members: {url!r}")
    if scheme in ("http", "https") and state.origin is not None:
        try:
            origin = _origin(parts)
        except ValueError as exc:
            raise PackageUrlDenied(f"refused malformed packaged URL: {url!r}") from exc
        if origin == state.origin:
            relative = _member_path(parts.path)
            if relative in state.members:
                return state.workspace / relative
            raise PackageUrlDenied(f"refused packaged URL outside the staged members: {url!r}")
    return None


def _patch(urls: Any, html: Any) -> None:
    """Install member resolution and metadata hygiene on WeasyPrint modules."""
    original_fetch = urls.URLFetcher.fetch

    def fetch(self: Any, url: str, headers: Mapping[str, str] | None = None) -> Any:
        target = resolve(url)
        if target is None:
            return original_fetch(self, url, headers=headers)
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return urls.URLFetcherResponse(
            target.as_uri(), target.read_bytes(), {"Content-Type": media_type}
        )

    urls.URLFetcher.fetch = fetch
    original_write_pdf = html.HTML.write_pdf

    def write_pdf(
        self: Any,
        target: Any = None,
        zoom: float = 1,
        finisher: Callable[[object, object], None] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        def finish(document: object, pdf: object) -> None:
            info = getattr(pdf, "info", None)
            if info is not None:
                info.pop("Producer", None)
            if finisher is not None:
                finisher(document, pdf)

        result = original_write_pdf(self, target, zoom, finish, *args, **kwargs)
        # Record only PDFs this patched process actually produced; the parent
        # ties the returned output.pdf to one recorded digest.
        pdf = _produced_pdf(result, target)
        if pdf is not None:
            _record_activation(pdf)
        return result

    html.HTML.write_pdf = write_pdf


def install() -> None:
    """Install packaged URL resolution and metadata hygiene into WeasyPrint.

    :raises ImportError: WeasyPrint is not importable in this interpreter.
    """
    from importlib import import_module

    _patch(import_module("weasyprint.urls"), import_module("weasyprint"))
