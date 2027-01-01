"""Authorize and read secondary XInclude resources."""

import re
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from hashlib import sha256
from typing import BinaryIO, Literal, Protocol
from urllib.parse import quote, urljoin, urlsplit

from pyxsd.xinclude._model import Version, XIncludeAbort, XIncludeError, _Budget

_INVALID_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_URI_SAFE = ":/?[]@!$&'()*+,;=%"


class ResourceUnavailable(OSError):
    """An authorized reader could not provide this resource."""


@dataclass(frozen=True, slots=True)
class ResourceRequest:
    """Authored and resolved reference, with optional negotiation fields."""

    href: str
    uri: str
    base_uri: str | None
    purpose: Literal["xinclude-resource"] = "xinclude-resource"
    accept: str | None = None
    accept_language: str | None = None


@dataclass(frozen=True, slots=True)
class AuthorizedResource:
    """One reader grant, separating logical location from retrieval identity."""

    uri: str
    identity: str
    mapping: str | None = None
    expected_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class ResourceStream:
    """An opened binary stream and optional transport metadata."""

    stream: BinaryIO
    media_type: str | None = None
    charset: str | None = None
    external_encoding: str | None = None


class Reader(Protocol):
    """Host authority for one occurrence's resolved resource request."""

    def authorize(self, request: ResourceRequest) -> AuthorizedResource:
        """Return a fresh grant or raise :class:`ResourceUnavailable`."""
        ...

    def open(self, grant: AuthorizedResource) -> AbstractContextManager[ResourceStream]:
        """Open only the granted representation, owned by this context."""
        ...


@dataclass(frozen=True, slots=True)
class _Resource:
    uri: str
    identity: str
    content: bytes
    mapping: str | None = None
    media_type: str | None = None
    charset: str | None = None
    external_encoding: str | None = None


def _request(
    href: str,
    base: str | None,
    version: Version,
    *,
    accept: str | None = None,
    accept_language: str | None = None,
) -> ResourceRequest:
    for label, value in (("Accept", accept), ("Accept-Language", accept_language)):
        if value is not None and any(not 0x20 <= ord(char) <= 0x7E for char in value):
            raise XIncludeError("invalid-negotiation", f"{label} contains invalid characters")
    if "#" in href:
        raise XIncludeError("href-fragment", "XInclude href cannot contain a fragment")
    if _INVALID_ESCAPE.search(href):
        raise XIncludeError("invalid-uri", "Invalid percent escape in XInclude href")
    if any(ord(char) < 0x20 or char == "\x7f" for char in href):
        raise XIncludeError("invalid-uri", "Control character in XInclude href")
    # Both editions escape characters outside URI syntax. Version-specific
    # dispatch for an absent or empty href is handled before dereferencing.
    escaped = quote(href, safe=_URI_SAFE, encoding="utf-8", errors="strict")
    try:
        # urljoin treats some same-scheme absolute references as relative.
        # Validate an explicit scheme without borrowing the base's authority.
        uri = escaped if urlsplit(escaped).scheme else urljoin(base or "", escaped)
        parts = urlsplit(uri)
        if parts.scheme in ("https", "http") and not parts.hostname:
            raise ValueError("missing host")
        if parts.netloc:
            _ = parts.port
    except ValueError as exc:
        raise XIncludeError("invalid-uri", "Invalid XInclude resource URI") from exc
    if not parts.scheme:
        raise ResourceUnavailable("relative XInclude href needs an absolute base URI")
    return ResourceRequest(href, uri, base, accept=accept, accept_language=accept_language)


def _acquire(
    request: ResourceRequest,
    *,
    resources: Mapping[str, bytes],
    reader: Reader | None,
    budget: _Budget,
) -> _Resource:
    if request.uri in resources:
        content = resources[request.uri]
        if not isinstance(content, bytes):
            raise TypeError("supplied resources must contain bytes")
        budget.consume("max_input_bytes", len(content))
        return _Resource(request.uri, request.uri, content)
    if reader is None:
        raise ResourceUnavailable("XInclude resource was not supplied")
    try:
        grant = reader.authorize(request)
        budget.consume("max_reads", 1)
        with reader.open(grant) as opened:
            chunks: list[bytes] = []
            digest = sha256() if grant.expected_sha256 is not None else None
            while chunk := opened.stream.read(64 * 1024):
                budget.consume("max_input_bytes", len(chunk))
                budget.charge(1)
                if digest is not None:
                    digest.update(chunk)
                chunks.append(chunk)
            if digest is not None and digest.hexdigest() != grant.expected_sha256:
                raise XIncludeAbort("integrity-mismatch", "XInclude resource verification failed")
            return _Resource(
                grant.uri,
                grant.identity,
                b"".join(chunks),
                grant.mapping,
                opened.media_type,
                opened.charset,
                opened.external_encoding,
            )
    except (FileNotFoundError, PermissionError, ConnectionError, TimeoutError) as exc:
        raise ResourceUnavailable("XInclude resource could not be read") from exc
