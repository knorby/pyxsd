"""Bounded, opt-in HTTPS retrieval for remote XML resources.

:meth:`RemoteTransport.fetch` is only the transport seam: it performs exactly
one HTTP request and returns a redirect response, headers included, so the
caller's policy authorizes the next hop before asking for it.
:class:`RemoteResourcePolicy` is that policy. It is never selected implicitly:
remote access is disabled unless an application explicitly passes a policy to
:func:`pyxsd.compile` or :func:`pyxsd.parse`. Selecting the policy authorizes
its remote root schema; same-origin dependencies need no further entry, while
cross-origin dependencies require :attr:`RemoteResourcePolicy.allowed_origins`
and instance-driven hints require
:attr:`RemoteResourcePolicy.allow_remote_hints`.

Address and origin policy stay with the policy, not the transport. The policy
resolves a hostname before calling :meth:`fetch`, and the transport then
resolves it again for the connection, so a name can be rebound between the two
lookups (DNS rebinding). The transport does not expose the connected peer
address, so this policy must not be described as a complete SSRF sandbox; it is
one defense among others and denies loopback, private, link-local, and other
non-global addresses by default.

A policy instance owns one retrieval closure: unique canonical URLs, redirect
hops, per-resource bytes, and total closure bytes are accounted on it. There is
no persistent cache; repeated reads are fetched and charged again.
"""

from __future__ import annotations

import http.client
import io
import ipaddress
import math
import posixpath
import re
import socket
import ssl
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic
from typing import Any, Literal, Protocol, cast
from urllib.parse import urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree as ET

from pyxsd.exceptions import PyXSDError
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicyError,
    ResourcePurpose,
    validate_purpose,
)
from pyxsd.resource_refs import classify_resource, resolve_reference
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

#: The largest single response read; the body is read incrementally so the
#: total request deadline is checked between reads.
_READ_CHUNK = 64 * 1024


def _remediation(summary: str, configuration_keys: tuple[str, ...]) -> Any:
    from importlib import import_module

    remediation = import_module("pyxsd.pipeline.errors").Remediation
    return remediation(summary, configuration_keys=configuration_keys)


class RemoteTransportError(PyXSDError):
    """A bounded remote fetch failed; no response is available.

    Optional ``remediation`` must be an exact :class:`~pyxsd.pipeline.Remediation`
    or this constructor raises :exc:`TypeError`.
    """

    def __init__(self, message: str, *, remediation: Any = None) -> None:
        super().__init__(message)
        if remediation is not None:
            from importlib import import_module

            remediation_type = import_module("pyxsd.pipeline.errors").Remediation
            if type(remediation) is not remediation_type:
                raise TypeError("remediation must be a Remediation or None")
        self.remediation = remediation


class _SourceBudgetExceeded(RemoteTransportError):
    """A retrieval consumed its whole ``source_bytes`` budget."""


@dataclass(frozen=True)
class RemoteLimits:
    """Finite budgets for remote retrieval and the XML it admits.

    ``response_bytes`` bounds one downloaded resource and ``closure_bytes``
    bounds all resources fetched for one compilation. ``resources`` and
    ``depth`` bound the dependency closure, ``redirects`` bounds the hops the
    caller may authorize, and the three timeouts configure connecting, each
    socket read, and the total request. ``xml_depth`` and ``xml_elements`` are
    structural limits for the strict parser that consumes a downloaded
    resource.
    """

    response_bytes: int = 16 * 1024 * 1024
    closure_bytes: int = 128 * 1024 * 1024
    resources: int = 128
    depth: int = 16
    redirects: int = 5
    connect_timeout: float = 10.0
    read_timeout: float = 30.0
    request_seconds: float = 30.0
    xml_depth: int = 256
    xml_elements: int = 250_000

    def __post_init__(self) -> None:
        for name, value in (
            ("response_bytes", self.response_bytes),
            ("closure_bytes", self.closure_bytes),
            ("resources", self.resources),
            ("depth", self.depth),
            ("redirects", self.redirects),
            ("xml_depth", self.xml_depth),
            ("xml_elements", self.xml_elements),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.response_bytes > self.closure_bytes:
            raise ValueError("response_bytes must not exceed closure_bytes")
        for name, timeout in (
            ("connect_timeout", self.connect_timeout),
            ("read_timeout", self.read_timeout),
            ("request_seconds", self.request_seconds),
        ):
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout)
                or timeout <= 0
            ):
                raise ValueError(f"{name} must be a positive finite number of seconds")


class _Headers(Mapping[str, str]):
    """A case-insensitive, first-value-wins view of one response's headers."""

    __slots__ = ("_fields",)

    def __init__(self, fields: Iterable[tuple[str, str]]) -> None:
        self._fields = tuple(fields)

    def __getitem__(self, name: str) -> str:
        folded = name.lower()
        for field, value in self._fields:
            if field.lower() == folded:
                return value
        raise KeyError(name)

    def __iter__(self) -> Iterator[str]:
        return (field for field, _ in self._fields)

    def __len__(self) -> int:
        return len(self._fields)

    def _normalized(self) -> tuple[tuple[str, str], ...]:
        return tuple((field.lower(), value) for field, value in self._fields)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Headers):
            return self._normalized() == other._normalized()
        if isinstance(other, Mapping):
            return self._normalized() == tuple(
                (str(name).lower(), value) for name, value in other.items()
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._normalized())


@dataclass(frozen=True)
class RemoteResponse:
    """One HTTP response, bounded and exactly as received.

    ``headers`` keeps HTTP field-name case-insensitivity, so a redirect's
    ``Location`` is found however the server cased it.
    """

    url: str
    status: int
    headers: Mapping[str, str]
    content: bytes


def _deadline_error(url: str, request_seconds: float) -> RemoteTransportError:
    return RemoteTransportError(
        f"the request to '{url}' exceeded request_seconds={request_seconds}"
    )


class _DeadlineSocket:
    """A socket proxy that re-arms the request deadline before every read.

    ``http.client`` reads status lines, header lines, chunk framing, and body
    data through a buffered file object. Capping a high-level ``readline`` or
    ``read1`` call is not enough: one call may issue many underlying reads.
    The proxy recomputes the remaining request time before every
    ``recv_into`` and ``sendall`` and installs ``min(read_timeout, remaining)``
    on the real socket, so every low-level read is bounded by both limits.
    """

    def __init__(
        self,
        sock: socket.socket,
        *,
        clock: Callable[[], float],
        deadline: float,
        read_timeout: float,
        url: str,
        request_seconds: float,
    ) -> None:
        self._sock = sock
        self._clock = clock
        self._deadline = deadline
        self._read_timeout = read_timeout
        self._url = url
        self._request_seconds = request_seconds

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)

    def _next_timeout(self) -> float:
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            raise _deadline_error(self._url, self._request_seconds)
        return min(self._read_timeout, remaining)

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        self._sock.settimeout(self._next_timeout())
        return self._sock.recv_into(buffer, nbytes, flags)

    def sendall(self, data: Any, flags: int = 0) -> None:
        self._sock.settimeout(self._next_timeout())
        self._sock.sendall(data, flags)

    def makefile(
        self,
        mode: Literal["rb"] = "rb",
        buffering: int | None = None,
    ) -> io.BufferedReader:
        raw = socket.SocketIO(cast(socket.socket, self), mode)
        # ``socket.makefile`` counts every file object so that ``socket.close``
        # defers the real close until the last file is closed; ``SocketIO.close``
        # performs the matching decrement through ``_decref_socketios``.
        raw_socket = cast(Any, self._sock)
        raw_socket._io_refs += 1
        return io.BufferedReader(raw)


class RemoteTransport(Protocol):
    """The retrieval seam a remote resource policy calls one hop at a time."""

    def fetch(self, url: str, *, limits: RemoteLimits) -> RemoteResponse:
        """Perform one HTTPS request without following a redirect."""
        ...


class HttpClientTransport:
    """The stdlib HTTPS transport used when a policy opts into remote access.

    Each call creates a fresh default TLS context (certificate and hostname
    verification enabled), connects with at most ``connect_timeout``, then
    reads the response through a deadline-aware socket proxy. Every low-level
    socket read, including the status line, each header line, chunk framing,
    and body data, re-arms the timeout to the smaller of ``read_timeout`` and
    the time left before ``request_seconds``. The deadline therefore covers
    connecting, the response headers, and all body reads, so a server that
    drips bytes cannot hold the request open indefinitely.
    ``Content-Length`` is never trusted; a response whose streamed bytes exceed
    the budget is rejected. The response and connection are closed on every
    outcome.

    Failures that leave no usable response raise :class:`RemoteTransportError`:
    a non-HTTPS URL, a missing host or invalid port, an oversized response, a
    malformed HTTP response, or an expired ``request_seconds`` deadline. DNS,
    TLS, and socket failures (including a read timeout shorter than the
    remaining deadline) propagate as the original :class:`OSError` subclass.
    Either way the connection is already closed when the exception escapes.
    """

    def __init__(self, *, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock

    def fetch(self, url: str, *, limits: RemoteLimits) -> RemoteResponse:
        host, port, target = _request_target(url)
        deadline = self._clock() + limits.request_seconds
        remaining = self._remaining(url, limits, deadline)
        connection = http.client.HTTPSConnection(
            host,
            port,
            timeout=min(limits.connect_timeout, remaining),
            context=ssl.create_default_context(),
        )
        response: http.client.HTTPResponse | None = None
        try:
            connection.connect()
            raw_sock = cast(socket.socket, connection.sock)
            connection.sock = cast(
                socket.socket,
                _DeadlineSocket(
                    raw_sock,
                    clock=self._clock,
                    deadline=deadline,
                    read_timeout=limits.read_timeout,
                    url=url,
                    request_seconds=limits.request_seconds,
                ),
            )
            self._remaining(url, limits, deadline)
            connection.request("GET", target)
            response = connection.getresponse()
            chunks: list[bytes] = []
            total = 0
            while True:
                self._remaining(url, limits, deadline)
                chunk = response.read1(min(_READ_CHUNK, limits.response_bytes + 1 - total))
                if not chunk:
                    self._remaining(url, limits, deadline)
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > limits.response_bytes:
                    raise RemoteTransportError(
                        f"the response from '{url}' exceeds response_bytes={limits.response_bytes}",
                        remediation=_remediation(
                            "The downloaded response exceeded the per-response byte budget.",
                            ("response_bytes",),
                        ),
                    )
            return RemoteResponse(
                url=url,
                status=response.status,
                headers=_Headers(response.getheaders()),
                content=b"".join(chunks),
            )
        except http.client.HTTPException as exc:
            raise RemoteTransportError(f"malformed HTTP response from '{url}': {exc}") from exc
        except TimeoutError as exc:
            if self._clock() >= deadline:
                raise _deadline_error(url, limits.request_seconds) from exc
            raise
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                connection.close()

    def _remaining(self, url: str, limits: RemoteLimits, deadline: float) -> float:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise _deadline_error(url, limits.request_seconds)
        return remaining


def _request_target(url: str) -> tuple[str, int, str]:
    """Split a URL into connection coordinates and an HTTP request target."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise RemoteTransportError(
            f"the remote URL '{url}' is not https; only https retrieval is supported"
        )
    if not parsed.hostname:
        raise RemoteTransportError(f"the remote URL '{url}' has no host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise RemoteTransportError(f"the remote URL '{url}' has an invalid port") from exc
    if port == 0:
        raise RemoteTransportError(f"the remote URL '{url}' has an invalid port")
    return (
        parsed.hostname,
        443 if port is None else port,
        urlunsplit(("", "", parsed.path or "/", parsed.query, "")),
    )


#: Resolve a hostname and port to the addresses a connection could use.
AddressResolver = Callable[[str, int], Sequence[str]]

#: An HTTPS origin: (scheme, lowercase host, effective port).
_Origin = tuple[str, str, int]


def _system_addresses(host: str, port: int) -> Sequence[str]:
    """The system resolver's addresses for *host*, with no caching."""
    addresses: list[str] = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        sockaddr = cast(tuple[str, int], info[4])
        addresses.append(sockaddr[0])
    return addresses


def _url_parts(url: str) -> tuple[str, str, int, str, str]:
    """Split an HTTPS URL into (scheme, host, effective port, path, query)."""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise ResourcePolicyError(
            f"the remote URL '{url}' is not https; only https retrieval is supported"
        )
    host = parsed.hostname
    if not host:
        raise ResourcePolicyError(f"the remote URL '{url}' has no host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ResourcePolicyError(f"the remote URL '{url}' has an invalid port") from exc
    if port == 0:
        raise ResourcePolicyError(f"the remote URL '{url}' has an invalid port")
    return scheme, host, 443 if port is None else port, parsed.path or "/", parsed.query


#: Percent-encoded unreserved characters are equivalent to their literal form
#: (RFC 3986 §6.2.2.2); everything else keeps an uppercase hex escape.
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def _normalize_percent(text: str) -> str:
    """Canonicalize percent escapes for URL identity."""

    def replace(match: re.Match[str]) -> str:
        character = chr(int(match.group(1), 16))
        if character in _UNRESERVED:
            return character
        return f"%{match.group(1).upper()}"

    return _PERCENT.sub(replace, text)


def _normalize_path(path: str) -> str:
    """Remove dot segments without losing a final slash.

    ``_url_parts`` always supplies an absolute, non-empty path, so the only
    shape ``posixpath.normpath`` drops is a trailing slash.
    """
    normalized = posixpath.normpath(path)
    if path.endswith("/") and not normalized.endswith("/"):
        normalized = f"{normalized}/"
    return normalized


def _canonical_url(url: str) -> str:
    """Canonicalize *url* for identity before dedupe and fetch.

    Lowercases the scheme/host, drops the default port and fragment, decodes
    percent-encoded unreserved characters (uppercasing other escapes), and
    removes path dot segments, so spelling aliases cannot inflate the
    resource count.
    """
    scheme, host, port, path, query = _url_parts(url)
    display = f"[{host}]" if ":" in host else host
    netloc = display if port == 443 else f"{display}:{port}"
    normalized_path = _normalize_path(_normalize_percent(path))
    return urlunsplit((scheme, netloc, normalized_path, _normalize_percent(query), ""))


def _origin(url: str) -> _Origin:
    """The HTTPS origin of *url*."""
    scheme, host, port, _, _ = _url_parts(url)
    return scheme, host, port


def _allowed_origin(origin: str) -> _Origin:
    """Parse one ``allowed_origins`` entry, rejecting anything but a bare origin."""
    parsed = urlsplit(origin)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"allowed_origins entry {origin!r} is not an https origin")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"allowed_origins entry {origin!r} must not include user information")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"allowed_origins entry {origin!r} has an invalid port") from exc
    if port == 0:
        raise ValueError(f"allowed_origins entry {origin!r} has an invalid port")
    return "https", parsed.hostname.lower(), 443 if port is None else port


class _Closure:
    """Budgets and trust state for one in-flight compilation.

    ``root_pending`` is true only when the compilation's main schema is an
    explicit path or URL; an anonymous stream has no root read, so every
    memory-base dependency stays a dependency.
    """

    __slots__ = ("closure_bytes", "depths", "redirects", "resources", "root_origin", "root_pending")

    def __init__(self, *, root_pending: bool) -> None:
        self.root_pending = root_pending
        self.resources: set[str] = set()
        self.closure_bytes = 0
        self.redirects = 0
        self.depths: dict[str, int] = {}
        self.root_origin: _Origin | None = None

    def reset(self) -> None:
        self.resources = set()
        self.closure_bytes = 0
        self.redirects = 0
        self.depths = {}
        self.root_origin = None

    def with_root_origin(self, root_origin: _Origin | None) -> _Closure:
        """Return a read-only view of this closure at an earlier root origin.

        Rechecking an issued chain must judge it against the trust state that
        was in effect when it was admitted, not the root origin admission later
        installed. The returned view shares the live budgets and depths, which
        a non-admitting recheck only reads.
        """
        clone = _Closure(root_pending=self.root_pending)
        clone.resources = self.resources
        clone.closure_bytes = self.closure_bytes
        clone.redirects = self.redirects
        clone.depths = self.depths
        clone.root_origin = root_origin
        return clone

    def claim_root(self) -> bool:
        """Consume the one root read this closure allows, if any."""
        if not self.root_pending:
            return False
        self.root_pending = False
        return True


def _pivot_error(base: str, reference: str) -> ResourcePolicyError:
    return ResourcePolicyError(
        f"the remote document '{base}' cannot pivot to the local resource '{reference}'"
    )


@dataclass(frozen=True, slots=True)
class _AuthorizedReference:
    target: str
    closure: _Closure
    is_root: bool
    depth: int | None = None


@dataclass(slots=True)
class _AuthorizationCall:
    defer_admission: bool
    reference: _AuthorizedReference | None = None
    prior_origin: _Origin | None = None


@dataclass(frozen=True, slots=True)
class _Replay:
    """The admission position a cached-view recheck must reproduce."""

    closure: _Closure
    is_root: bool
    depth: int


_Admission = tuple[_Closure, bool, _Origin | None, int]


@dataclass(slots=True)
class _RetrievalBudget:
    deadline: float | None
    remaining_bytes: int | None


class RemoteResourcePolicy:
    """Opt-in HTTPS schema loading with per-compilation budgets and trust rules.

    Selecting the policy authorizes the application's remote root schema.
    Dependencies of an admitted remote document may reference the same origin
    as the root or the requesting document; anything else must appear in
    ``allowed_origins``. An instance ``xsi:schemaLocation`` /
    ``xsi:noNamespaceSchemaLocation`` that names a remote schema needs
    ``allow_remote_hints=True`` as well. A local schema (or anonymous stream)
    may reference a remote dependency only with ``allow_local_remote=True``.

    Every remote read is HTTPS, address-checked, and budgeted: one response's
    bytes never exceed ``limits.response_bytes``, the whole closure never
    exceeds ``limits.closure_bytes``, ``limits.resources`` unique URLs, and
    ``limits.depth`` dependency levels. Redirects are followed one request at
    a time, with the scheme, origin, and addresses revalidated before each new
    request, up to ``limits.redirects`` hops. **Every downloaded body counts**
    toward ``closure_bytes``, including redirect and error responses, and
    ``limits.redirects`` is a closure-wide total across all resources (not a
    per-resource cap).

    The main schema of an explicit :func:`pyxsd.compile` is the only root read.
    An anonymous stream has no root read, so every memory-base dependency is
    still a local-to-remote dependency and needs ``allow_local_remote=True``;
    a stream's document-authored remote reference can never authorize an
    arbitrary origin as a root or reset the closure budgets. :meth:`compilation`
    gives each in-flight compile its own closure state (a context variable), so
    one policy instance can serve concurrent compiles without sharing origins
    or budgets. Direct ``read`` calls outside a compilation share one fallback
    closure and each explicit root read resets it.

    Pivots are denied: a remote document may never resolve to a local path or
    a ``file:``/other non-HTTPS URL, remote instance documents are refused, and
    a remote schema never loads a Python overlay (a ``<memory>`` schema has no
    local directory for a module-name overlay either).

    ``parse`` always uses :meth:`XmlParserPolicy.strict` and the policy's XML
    limits (``response_bytes`` for bytes, ``xml_depth`` and ``xml_elements``
    for structure), so a downloaded document declaring a DTD or entity is
    denied. There is no persistent cache and no external-entity handler.

    Once this policy is selected, transport and resolver failures abort the
    compile even for a document-authored ``xs:include``/``xs:import``; only the
    no-policy path keeps the offline advisory missing-resource behavior.

    ``resolver`` is consulted before every request. The transport resolves the
    hostname again for the connection, so this preconnection check cannot
    claim DNS-rebinding immunity (see the module docstring).

    ``limits`` defaults to a fresh :class:`RemoteLimits`; ``transport``
    defaults to :class:`HttpClientTransport`; ``resolver`` defaults to the
    system resolver.
    """

    limits: RemoteLimits
    allowed_origins: frozenset[_Origin]
    allow_remote_hints: bool
    allow_local_remote: bool
    allow_private_addresses: bool
    _closure_state: ContextVar[_Closure | None]
    _standalone: _Closure

    def __init__(
        self,
        *,
        allowed_origins: Iterable[str] = (),
        allow_remote_hints: bool = False,
        allow_local_remote: bool = False,
        allow_private_addresses: bool = False,
        limits: RemoteLimits | None = None,
        transport: RemoteTransport | None = None,
        resolver: AddressResolver | None = None,
    ) -> None:
        self.limits = RemoteLimits() if limits is None else limits
        self.allowed_origins = frozenset(_allowed_origin(origin) for origin in allowed_origins)
        self.allow_remote_hints = allow_remote_hints
        self.allow_local_remote = allow_local_remote
        self.allow_private_addresses = allow_private_addresses
        self._transport: RemoteTransport = HttpClientTransport() if transport is None else transport
        self._resolver: AddressResolver = _system_addresses if resolver is None else resolver
        self._closure_state: ContextVar[_Closure | None] = ContextVar(
            f"pyxsd_remote_closure_{id(self)}", default=None
        )
        self._authorization_call: ContextVar[_AuthorizationCall | None] = ContextVar(
            f"pyxsd_remote_authorization_{id(self)}", default=None
        )
        self._budget: ContextVar[_RetrievalBudget | None] = ContextVar(
            f"pyxsd_remote_budget_{id(self)}", default=None
        )
        self._replay_authorization: ContextVar[_Replay | None] = ContextVar(
            f"pyxsd_remote_replay_{id(self)}", default=None
        )
        self._standalone = _Closure(root_pending=True)
        # Private capability marker: ``pyxsd.schema`` discovers the
        # per-compilation scope by this name, so a third-party policy can use
        # "compilation" for anything else. Resolved through the instance at the
        # end of __init__ so a subclass override still wins.
        self._pyxsd_compilation_scope = self.compilation

    @contextmanager
    def compilation(self, *, root_read: bool = True) -> Iterator[None]:
        """Isolate the closure state of one in-flight compilation.

        ``root_read`` is true when the compilation's main schema is an explicit
        path or URL (so the first schema read is the authorized root) and false
        for an anonymous stream, whose dependencies must still authorize
        local-to-remote loading. Each entered scope has its own resources,
        bytes, redirects, depths, and root origin, so concurrent compiles on
        one policy do not share or reset each other's budgets.

        :func:`pyxsd.compile` calls this automatically for this policy.
        """
        token = self._closure_state.set(_Closure(root_pending=root_read))
        try:
            yield
        finally:
            self._closure_state.reset(token)

    @contextmanager
    def _standalone_reads(self) -> Iterator[None]:
        """Keep explicit bulk reads independent of any surrounding compilation."""
        token = self._closure_state.set(None)
        try:
            yield
        finally:
            self._closure_state.reset(token)

    def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
        """Read a local resource or an authorized remote schema."""
        reference = self._authorize_reference(source, base, purpose, resolve_symlinks=True)
        if reference.depth is None:
            return self._read_local(reference.target)
        final, content, _ = self._fetch(
            reference.target, depth=reference.depth, closure=reference.closure
        )
        self._finish_read(final, reference.depth, reference.closure, reference.is_root)
        return ResourceData(final, content)

    def authorize(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> str:
        """Authorize a reference and return the first canonical URL or lexical absolute path.

        Check purpose, scheme, origin, local/remote pivots, and remote closure
        depth and membership. This may reset or claim the closure root and
        admits a remote reference to that closure. It opens no socket, performs
        no DNS lookup, and reads no file. Redirects and addresses are checked
        separately by a live read.

        :raises ValueError: The purpose is unknown or the URL cannot be parsed.
        :raises TypeError: The reference or base is not a text path.
        :raises pyxsd.ResourcePolicyError: A reference or closure limit is refused.
        """
        reference = self._authorize_reference(source, base, purpose, resolve_symlinks=False)
        if reference.depth is None:
            return reference.target
        call = self._authorization_call.get()
        if call is not None:
            call.reference = reference
            call.prior_origin = reference.closure.root_origin
        if call is None or not call.defer_admission:
            self._record_resource(reference.target, reference.depth, reference.closure)
            self._finish_read(
                reference.target, reference.depth, reference.closure, reference.is_root
            )
        return reference.target

    def _start_read(self, base: str | None, purpose: ResourcePurpose) -> tuple[_Closure, bool]:
        replay = self._replay_authorization.get()
        if replay is not None:
            return replay.closure, replay.is_root
        active = self._closure_state.get()
        closure = self._standalone if active is None else active
        if active is None:
            # Direct calls outside a compilation: each explicit root read starts
            # a fresh fallback closure, preserving single-read behavior.
            is_root = base is None and purpose != "instance"
            if is_root:
                closure.reset()
        else:
            is_root = purpose != "instance" and base is None and closure.claim_root()
        return closure, is_root

    def _authorize_reference(
        self, source: str, base: str | None, purpose: ResourcePurpose, *, resolve_symlinks: bool
    ) -> _AuthorizedReference:
        checked = validate_purpose(purpose)
        closure, is_root = self._start_read(base, checked)
        reference = resolve_reference(source, base=base, resolve_symlinks=resolve_symlinks)
        classified = classify_resource(reference)
        if (
            base is not None
            and classified.kind != "remote"
            and classify_resource(base).kind == "remote"
        ):
            raise _pivot_error(base, classified.value)
        if classified.kind == "remote":
            canonical, depth = self._authorize_remote(
                classified.value, base=base, purpose=checked, is_root=is_root, closure=closure
            )
            return _AuthorizedReference(canonical, closure, is_root, depth)
        return _AuthorizedReference(classified.value, closure, is_root)

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        """Parse admitted bytes with the strict defused profile and XML limits."""
        return parse_with_namespaces(
            io.BytesIO(data.content),
            context,
            policy=XmlParserPolicy.strict(),
            limits=XmlLimits(
                max_bytes=self.limits.response_bytes,
                max_depth=self.limits.xml_depth,
                max_elements=self.limits.xml_elements,
            ),
        )

    def _read_local(self, reference: str) -> ResourceData:
        path = Path(reference)
        return ResourceData(str(path), path.read_bytes())

    def _authorize_remote(
        self,
        url: str,
        *,
        base: str | None,
        purpose: ResourcePurpose,
        is_root: bool,
        closure: _Closure,
    ) -> tuple[str, int]:
        canonical = _canonical_url(url)
        origin = _origin(canonical)
        if purpose == "instance":
            raise ResourcePolicyError(
                f"the remote instance '{canonical}' is not supported; "
                "remote loading is limited to schemas"
            )
        if purpose == "schema-hint" and not self.allow_remote_hints:
            raise ResourcePolicyError(
                f"the instance schema hint '{canonical}' is remote; "
                "set allow_remote_hints=True to permit instance-driven remote schemas"
            )
        depth = 0
        if not is_root:
            if base is None:
                # A memory-base dependency is passed to policies without a
                # directory (``base=None``); it is local-to-remote like any
                # other anonymous dependency and never a root.
                if not self.allow_local_remote:
                    raise ResourcePolicyError(
                        f"the remote dependency '{canonical}' was referenced by an "
                        "anonymous resource; set allow_local_remote=True to permit "
                        "local-to-remote loading"
                    )
            else:
                base_ref = classify_resource(base)
                if base_ref.kind == "remote":
                    parent = _canonical_url(base_ref.value)
                    replay = self._replay_authorization.get()
                    depth = (
                        replay.depth if replay is not None else self._child_depth(parent, closure)
                    )
                    parent_origin = _origin(parent)
                    if not (
                        origin == parent_origin
                        or (closure.root_origin is not None and origin == closure.root_origin)
                        or origin in self.allowed_origins
                    ):
                        raise ResourcePolicyError(
                            f"the remote dependency '{canonical}' is cross-origin; "
                            "add its origin to allowed_origins",
                            remediation=_remediation(
                                "The remote retrieval requires an explicitly authorized "
                                "cross-origin target.",
                                ("allowed_origins",),
                            ),
                        )
                elif not self.allow_local_remote:
                    raise ResourcePolicyError(
                        f"the remote dependency '{canonical}' was referenced by a local "
                        "resource; set allow_local_remote=True to permit local-to-remote loading"
                    )
        self._check_depth(depth)
        return canonical, depth

    @staticmethod
    def _child_depth(parent: str, closure: _Closure) -> int:
        return closure.depths.get(parent, 0) + 1

    @staticmethod
    def _finish_read(final_url: str, depth: int, closure: _Closure, is_root: bool) -> None:
        if is_root or closure.root_origin is None:
            closure.root_origin = _origin(final_url)
        closure.depths.setdefault(final_url, depth)

    def _call_authorize(
        self, source: str, base: str | None, purpose: ResourcePurpose, *, defer_admission: bool
    ) -> tuple[str, _Closure, bool, int, _Origin | None]:
        call = _AuthorizationCall(defer_admission)
        token = self._authorization_call.set(call)
        try:
            target = self.authorize(source, base=base, purpose=purpose)
        finally:
            self._authorization_call.reset(token)
        reference = call.reference
        if reference is not None:
            assert reference.depth is not None
            return target, reference.closure, reference.is_root, reference.depth, call.prior_origin

        # A policy may supply its own authorization without using the base
        # implementation. Establish the closure position of the authorized URL.
        closure, is_root = self._start_read(base, purpose)
        depth = 0
        replay = self._replay_authorization.get()
        if replay is not None:
            depth = replay.depth
        elif base is not None and classify_resource(base).kind == "remote":
            depth = self._child_depth(_canonical_url(base), closure)
        return target, closure, is_root, depth, closure.root_origin

    def _authorize_chains(
        self,
        source: str,
        *,
        base: str | None,
        purpose: ResourcePurpose,
        chains: tuple[tuple[str, ...], ...],
    ) -> _Admission:
        target, closure, is_root, depth, prior_origin = self._call_authorize(
            source, base, purpose, defer_admission=True
        )
        final = self._check_chains(target, closure, chains, depth)
        self._record_resource(final, depth, closure)
        self._finish_read(final, depth, closure, is_root)
        return closure, is_root, prior_origin, depth

    def _reauthorize_chains(
        self,
        source: str,
        *,
        base: str | None,
        purpose: ResourcePurpose,
        chains: tuple[tuple[str, ...], ...],
        admission: _Admission,
    ) -> None:
        """Re-run a cached view's authorization without admitting it again.

        The policy's current state is consulted through the same ``authorize``
        path as issuance, while *admission* reproduces the original closure
        position, root origin, and depth. No resource, redirect, byte, or depth
        budget is consumed, so repeated reads of one view stay within the budget
        it already paid.
        """
        closure, is_root, root_origin, recorded_depth = admission
        token = self._replay_authorization.set(
            _Replay(closure.with_root_origin(root_origin), is_root, recorded_depth)
        )
        try:
            target, checked, _, depth, _ = self._call_authorize(
                source, base, purpose, defer_admission=True
            )
        finally:
            self._replay_authorization.reset(token)
        self._check_chains(target, checked, chains, depth)

    def _check_chains(
        self,
        target: str,
        closure: _Closure,
        chains: tuple[tuple[str, ...], ...],
        depth: int,
    ) -> str:
        selected, *other_chains = chains
        final = self._authorize_chain(target, selected, closure, debit_redirects=False)
        for chain in other_chains:
            self._authorize_chain(target, chain, closure, debit_redirects=False)
        self._check_depth(depth)
        return final

    def _chain_authorizer(
        self, source: str, *, base: str | None, purpose: ResourcePurpose
    ) -> _ChainAuthorizer:
        return _ChainAuthorizer(self, source, base=base, purpose=purpose)

    def _fetch_authorized(
        self,
        source: str,
        *,
        base: str | None,
        purpose: ResourcePurpose,
        chain: tuple[str, ...] = (),
        authorizer: _ChainAuthorizer | None = None,
    ) -> tuple[str, bytes, tuple[str, ...]]:
        target, closure, is_root, depth, prior_origin = self._call_authorize(
            source, base, purpose, defer_admission=False
        )
        if authorizer is not None:
            authorizer.seed((closure, is_root, prior_origin, depth))
        # Admission records the logical root; redirect rules use the origin
        # that was in effect before the read until a final response succeeds.
        admitted_origin = closure.root_origin
        closure.root_origin = prior_origin
        try:
            current = (
                self._authorize_chain(target, chain, closure, debit_redirects=True)
                if chain
                else target
            )
            final, content, later = self._fetch(current, depth=depth, closure=closure)
        finally:
            closure.root_origin = admitted_origin
        self._finish_read(final, depth, closure, is_root or prior_origin is None)
        # The final identity already has its own place after the intermediate hops.
        return final, content, (target, *chain[1:], *later[:-1], final)

    def _authorize_chain(
        self, target: str, chain: tuple[str, ...], closure: _Closure, *, debit_redirects: bool
    ) -> str:
        first = _canonical_url(chain[0])
        if first != target:
            raise ResourcePolicyError(
                f"the recorded resource '{first}' does not match the authorized URL '{target}'"
            )
        current = first
        for url in chain[1:]:
            next_url = _canonical_url(url)
            if debit_redirects:
                self._debit_redirect(current, closure)
            self._check_redirect(current, next_url, closure)
            current = next_url
        return current

    @contextmanager
    def _retrieval_budget(
        self, *, deadline: float | None, source_bytes: int | None
    ) -> Iterator[None]:
        """Clamp transport limits per hop; DNS is outside the transport timer."""
        token = self._budget.set(_RetrievalBudget(deadline, source_bytes))
        try:
            yield
        finally:
            self._budget.reset(token)

    def _hop_limits(self, url: str, budget: _RetrievalBudget) -> RemoteLimits:
        limits = self.limits
        if budget.deadline is not None:
            remaining = budget.deadline - monotonic()
            if remaining <= 0:
                raise RemoteTransportError(f"the retrieval of '{url}' exhausted its deadline")
            limits = replace(
                limits,
                connect_timeout=min(limits.connect_timeout, remaining),
                read_timeout=min(limits.read_timeout, remaining),
                request_seconds=min(limits.request_seconds, remaining),
            )
        if budget.remaining_bytes is not None:
            if budget.remaining_bytes <= 0:
                raise _SourceBudgetExceeded(f"the retrieval of '{url}' exhausted source_bytes")
            limits = replace(
                limits, response_bytes=min(limits.response_bytes, budget.remaining_bytes)
            )
        return limits

    def _fetch(
        self, url: str, *, depth: int, closure: _Closure
    ) -> tuple[str, bytes, tuple[str, ...]]:
        """Fetch one resource, authorizing and revalidating each redirect hop.

        Redirect and error bodies are downloaded bytes and therefore count
        toward ``closure_bytes``; redirect hops are counted on the closure, not
        per resource.
        """
        current = url
        later: list[str] = []
        budget = self._budget.get()
        while True:
            self._admit(current, depth, closure=closure)
            limits = self.limits if budget is None else self._hop_limits(current, budget)
            response = self._transport.fetch(current, limits=limits)
            size = len(response.content)
            if budget is not None and budget.remaining_bytes is not None:
                clamped = limits.response_bytes < self.limits.response_bytes
                if clamped and size > limits.response_bytes:
                    raise _SourceBudgetExceeded(
                        f"the response from '{current}' exceeds the remaining "
                        f"source_bytes={limits.response_bytes}"
                    )
            if size > self.limits.response_bytes:
                raise ResourcePolicyError(
                    f"the response from '{current}' exceeds "
                    f"response_bytes={self.limits.response_bytes}",
                    remediation=_remediation(
                        "The downloaded response exceeded the per-response byte budget.",
                        ("response_bytes",),
                    ),
                )
            if budget is not None and budget.remaining_bytes is not None:
                budget.remaining_bytes -= size
            closure.closure_bytes += size
            if closure.closure_bytes > self.limits.closure_bytes:
                raise ResourcePolicyError(
                    f"the remote schema closure exceeds closure_bytes={self.limits.closure_bytes}"
                )
            status = response.status
            if 300 <= status < 400:
                location = response.headers.get("Location")
                if not location:
                    raise ResourcePolicyError(
                        f"the redirect response from '{current}' has no Location header"
                    )
                target = _canonical_url(urljoin(current, location))
                self._debit_redirect(current, closure)
                self._check_redirect(current, target, closure)
                current = target
                later.append(current)
                continue
            if not 200 <= status < 300:
                raise ResourcePolicyError(
                    f"the remote resource '{current}' returned status {status}"
                )
            return current, response.content, tuple(later)

    def _debit_redirect(self, current: str, closure: _Closure) -> None:
        closure.redirects += 1
        if closure.redirects > self.limits.redirects:
            raise ResourcePolicyError(
                f"the redirect from '{current}' exceeds redirects={self.limits.redirects}"
            )

    def _check_redirect(self, current: str, target: str, closure: _Closure) -> None:
        target_origin = _origin(target)
        if (
            target_origin != _origin(current)
            and target_origin not in self.allowed_origins
            and target_origin != closure.root_origin
        ):
            raise ResourcePolicyError(
                f"the redirect to '{target}' is cross-origin; add its origin to allowed_origins",
                remediation=_remediation(
                    "The remote retrieval requires an explicitly authorized cross-origin target.",
                    ("allowed_origins",),
                ),
            )

    def _admit(self, url: str, depth: int, *, closure: _Closure) -> None:
        """Check address, depth, and resource-count budgets before a fetch."""
        self._check_depth(depth)
        self._check_addresses(url)
        self._record_resource(url, depth, closure)

    def _check_depth(self, depth: int) -> None:
        if depth > self.limits.depth:
            raise ResourcePolicyError(
                f"the remote schema dependency depth exceeds depth={self.limits.depth}"
            )

    def _record_resource(self, url: str, depth: int, closure: _Closure) -> None:
        if url not in closure.resources:
            if len(closure.resources) >= self.limits.resources:
                raise ResourcePolicyError(
                    f"the remote schema closure exceeds resources={self.limits.resources}"
                )
            closure.resources.add(url)
        closure.depths.setdefault(url, depth)

    def _check_addresses(self, url: str) -> None:
        _, host, port, _, _ = _url_parts(url)
        try:
            addresses = self._resolver(host, port)
        except OSError as exc:
            raise ResourcePolicyError(
                f"the remote host '{host}' could not be resolved: {exc}"
            ) from exc
        if not addresses:
            raise ResourcePolicyError(f"the remote host '{host}' resolved to no addresses")
        if self.allow_private_addresses:
            return
        for address in addresses:
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError as exc:
                raise ResourcePolicyError(
                    f"the remote host '{host}' resolved to an invalid address '{address}'"
                ) from exc
            if not parsed.is_global:
                raise ResourcePolicyError(
                    f"the remote host '{host}' resolves to the non-public address "
                    f"'{address}'; set allow_private_addresses=True only for trusted hosts"
                )


class _ChainAuthorizer:
    """Re-runnable authorization for one cached view's selected chains.

    The first call admits the chains through the policy, as an ordinary cached
    hit does. Later calls re-run the same decision against the policy's current
    state without admitting again, so a view cannot outlive a revocation and a
    second read cannot spend budget twice.
    """

    __slots__ = ("admission", "base", "policy", "purpose", "source")

    def __init__(
        self,
        policy: RemoteResourcePolicy,
        source: str,
        *,
        base: str | None,
        purpose: ResourcePurpose,
    ) -> None:
        self.policy = policy
        self.source = source
        self.base = base
        self.purpose = purpose
        self.admission: _Admission | None = None

    def seed(self, admission: _Admission) -> None:
        """Record admission performed by a retrieval that issued this view."""
        self.admission = admission

    def __call__(self, chains: tuple[tuple[str, ...], ...]) -> None:
        if self.admission is None:
            self.admission = self.policy._authorize_chains(
                self.source, base=self.base, purpose=self.purpose, chains=chains
            )
        else:
            self.policy._reauthorize_chains(
                self.source,
                base=self.base,
                purpose=self.purpose,
                chains=chains,
                admission=self.admission,
            )


__all__ = [
    "AddressResolver",
    "HttpClientTransport",
    "RemoteLimits",
    "RemoteResourcePolicy",
    "RemoteResponse",
    "RemoteTransport",
    "RemoteTransportError",
]
