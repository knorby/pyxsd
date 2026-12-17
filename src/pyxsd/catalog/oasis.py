"""OASIS XML Catalogs 1.1 URI and external identifier resolution.

The resolver maps a resource reference to a candidate location before any
resource is read. Catalogs are supplied by the caller; this module never
retrieves, opens or touches the documents a catalog names.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from io import BytesIO
from string import ascii_letters, digits
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree as ET

from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

__all__ = [
    "CatalogResolution",
    "ResolutionStep",
    "XmlCatalog",
    "XmlCatalogLimits",
    "XmlCatalogResolver",
]

_NAMESPACE = "urn:oasis:names:tc:entity:xmlns:xml:catalog"
_PREFIX = f"{{{_NAMESPACE}}}"
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"

#: Every non-ASCII character plus the excluded US-ASCII characters of OASIS
#: XML Catalogs 1.1 section 6.3, Table 1. The number sign, percent sign and
#: square brackets stay unescaped.
_EXCLUDED = frozenset(
    (*range(0x20), 0x20, 0x22, 0x3C, 0x3E, 0x5C, 0x5E, 0x60, 0x7B, 0x7C, 0x7D, 0x7F)
)

#: The match and replacement attributes of every supported mapping entry.
_MATCH_ATTRIBUTES = {
    "uri": ("name", "uri"),
    "system": ("systemId", "uri"),
    "rewriteURI": ("uriStartString", "rewritePrefix"),
    "rewriteSystem": ("systemIdStartString", "rewritePrefix"),
    "uriSuffix": ("uriSuffix", "uri"),
    "systemSuffix": ("systemIdSuffix", "uri"),
    "delegateURI": ("uriStartString", "catalog"),
    "delegateSystem": ("systemIdStartString", "catalog"),
    "public": ("publicId", "uri"),
    "delegatePublic": ("publicIdStartString", "catalog"),
}

_XML_SPACE = " \t\r\n"
_PUBLIC_SPACE = re.compile(r"[ \t\r\n]+")
_PUBLIC_URN_PREFIX = "urn:publicid:"
_PUBLIC_URN_CHARS = str.maketrans({"+": " ", ":": "//", ";": "::"})
_PUBLIC_URN_ESCAPES = {
    "2B": "+",
    "3A": ":",
    "2F": "/",
    "3B": ";",
    "27": "'",
    "3F": "?",
    "23": "#",
    "25": "%",
}
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")
_INVALID_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_UNRESERVED = frozenset(ascii_letters + digits + "-._~")
_DEFAULT_PORTS = {"http": "80", "https": "443"}
_LOCAL_LOCATION = re.compile(r"file:|/|[a-z]:(?:/|\\|%5c)|(?:\\|%5c){2}", re.IGNORECASE)
_CatalogIdentity = tuple[str, str, str, str | None]


def _escape(value: str) -> str:
    """Escape *value* for the section 6.3 lexical comparison.

    Every non-ASCII character and every excluded US-ASCII character becomes
    the uppercase hexadecimal form of its UTF-8 bytes. Case, ports and percent
    escapes stay as written, so two spellings that differ only in those
    compare as different strings.
    """
    escaped: list[str] = []
    for character in value:
        code = ord(character)
        if code > 0x7F or code in _EXCLUDED:
            escaped.extend(f"%{byte:02X}" for byte in character.encode("utf-8"))
        else:
            escaped.append(character)
    return "".join(escaped)


def _escaped_reference(value: str, *, reject_userinfo: bool = True) -> str:
    """Return the escaped form of a URI reference after checking it.

    A catalog URI-reference attribute must not carry user information; that is
    a local policy applied to the document at parse time. A lookup passed to
    the resolver is compared exactly as written, so it is parsed without that
    check.

    :raises ValueError: *value* is not a parseable URI reference, or
        *reject_userinfo* is set and it carries user information.
    """
    escaped = _escape(value)
    try:
        parts = urlsplit(escaped)
    except ValueError as exc:
        raise ValueError(value) from exc
    if reject_userinfo and (parts.username is not None or parts.password is not None):
        raise ValueError(value)
    return escaped


def _absolute(value: str) -> bool:
    """Whether *value* is a parseable absolute URI reference."""
    try:
        return bool(urlsplit(value).scheme)
    except ValueError:
        return False


def _public_normalize(value: str) -> str:
    return _PUBLIC_SPACE.sub(" ", value).strip(" ")


def _public_urn(value: str) -> bool:
    return value[: len(_PUBLIC_URN_PREFIX)].lower() == _PUBLIC_URN_PREFIX


def _unwrap_public(value: str) -> str:
    """Decode publicid URN separators before decoding literal characters."""
    body = value[len(_PUBLIC_URN_PREFIX) :].translate(_PUBLIC_URN_CHARS)
    return _PERCENT.sub(lambda match: _PUBLIC_URN_ESCAPES.get(match[1].upper(), match[0]), body)


def _public_lookup(value: str) -> str:
    value = _public_normalize(value)
    if _public_urn(value):
        return _public_normalize(_unwrap_public(value))
    return value


def _identity_percent(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        character = chr(int(match[1], 16))
        if character in _UNRESERVED:
            return character
        return match[0].upper()

    return _PERCENT.sub(replace, value)


def _identity_path(path: str) -> str:
    """Remove dot segments from absolute paths, retaining empty segments."""
    if not path.startswith("/"):
        return path
    segments: list[str] = []
    for segment in path[1:].split("/"):
        if segment == "..":
            if segments:
                segments.pop()
        elif segment != ".":
            segments.append(segment)
    if path.endswith(("/.", "/..")):
        segments.append("")
    return "/" + "/".join(segments)


def _catalog_identity(uri: str) -> _CatalogIdentity:
    """Canonicalize a document URI for traversal checks, without accessing it."""
    reference = _escape(uri).partition("#")[0]
    parts = urlsplit(reference)
    userinfo, at, authority = _identity_percent(parts.netloc).rpartition("@")
    host, _, port = authority.rpartition(":")
    if port.lstrip("0") == _DEFAULT_PORTS.get(parts.scheme):
        authority = host
    authority = authority.lower()
    if parts.scheme == "file" and authority == "localhost":
        authority = ""
    path = _identity_path(_identity_percent(parts.path))
    if not path and parts.scheme in _DEFAULT_PORTS:
        path = "/"
    query = _identity_percent(parts.query) if "?" in reference else None
    return parts.scheme, userinfo + at + authority, path, query


def _identity_uri(identity: _CatalogIdentity) -> str:
    scheme, authority, path, query = identity
    uri = urlunsplit((scheme, authority, path, "", ""))
    return uri if query is None else f"{uri}?{query}"


def _chain(identities: tuple[_CatalogIdentity, ...]) -> str:
    return " -> ".join(map(_identity_uri, identities))


@dataclass(frozen=True, slots=True)
class _Entry:
    """One catalog entry in document order."""

    kind: str
    match: str
    target: str
    prefer: str | None


class _Family(NamedTuple):
    """Entry kinds considered for one kind of identifier."""

    exact: str
    delegate: str
    rewrite_suffix: tuple[str, str] | None = None


_URI = _Family("uri", "delegateURI", ("rewriteURI", "uriSuffix"))
_SYSTEM = _Family("system", "delegateSystem", ("rewriteSystem", "systemSuffix"))
_PUBLIC = _Family("public", "delegatePublic")


def _new_catalog(uri: str, entries: tuple[_Entry, ...]) -> XmlCatalog:
    catalog = object.__new__(XmlCatalog)
    object.__setattr__(catalog, "uri", uri)
    object.__setattr__(catalog, "_entries", entries)
    return catalog


@dataclass(frozen=True, slots=True, init=False, eq=False)
class XmlCatalog:
    """One parsed OASIS XML Catalogs 1.1 document.

    Obtain an instance from :meth:`parse`. Direct construction is refused so
    that no catalog bypasses validation.

    :raises TypeError: The class is constructed directly.
    """

    uri: str
    _entries: tuple[_Entry, ...]

    def __init__(self) -> None:
        raise TypeError("obtain an XmlCatalog through XmlCatalog.parse()")

    @classmethod
    def parse(
        cls,
        data: bytes | bytearray | memoryview,
        *,
        uri: str,
        limits: XmlLimits | None = None,
    ) -> XmlCatalog:
        """Parse one catalog document without retrieving anything.

        *uri* is the document's own absolute URI and the initial base for the
        relative references it contains. The document is parsed with the
        strict XML policy, so a DOCTYPE, an entity declaration, an external
        reference or a structural limit violation raises instead of being
        ignored.

        :param data: The document bytes.
        :param uri: The absolute URI naming the document.
        :param limits: Optional structural parse budgets.
        :raises TypeError: *data* is not a byte buffer, *uri* is not a
            non-empty string, or *limits* is not an
            :class:`~pyxsd.xml_policy.XmlLimits`.
        :raises CatalogDefinitionError: *uri* is relative, the document is not
            a supported catalog, or a relative reference does not resolve to an
            absolute URI. A non-hierarchical document URI such as a ``urn:``
            name cannot resolve a relative reference; an absolute replacement
            stays legal for such a document.
        :raises xml.etree.ElementTree.ParseError: The document is not
            well-formed XML.
        :raises ResourcePolicyError: The strict parser policy or a parse
            budget rejects the document.
        """
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("catalog source must be bytes, bytearray, or memoryview")
        if not isinstance(uri, str) or not uri.strip():
            raise TypeError("uri must be a non-empty string")
        if not _absolute(uri):
            raise CatalogDefinitionError(f"catalog document URI must be absolute: {uri!r}")
        if limits is not None and type(limits) is not XmlLimits:
            raise TypeError("limits must be an XmlLimits or None")
        with memoryview(data) as view:
            if (
                limits is not None
                and limits.max_bytes is not None
                and view.nbytes > limits.max_bytes
            ):
                raise ResourcePolicyError(f"the XML input exceeds max_bytes={limits.max_bytes}")
            source = data if type(data) is bytes else bytes(view)
        root = parse_with_namespaces(
            BytesIO(source),
            NamespaceContext(),
            policy=XmlParserPolicy.strict(),
            limits=limits,
        )
        if root.tag != f"{_PREFIX}catalog":
            raise CatalogDefinitionError(f"catalog document root must be {_PREFIX}catalog")
        entries: list[_Entry] = []
        _collect(root, uri, uri, entries)
        return _new_catalog(uri, tuple(entries))


def _children(element: ET.Element) -> Iterator[ET.Element]:
    """Yield catalog children, skipping foreign elements and their subtrees."""
    local = element.tag.removeprefix(_PREFIX)
    if (element.text or "").strip(_XML_SPACE):
        raise CatalogDefinitionError(f"catalog element {local} cannot contain text")
    for child in element:
        if (child.tail or "").strip(_XML_SPACE):
            raise CatalogDefinitionError(f"catalog element {local} cannot contain text")
        if not child.tag.startswith("{") or child.tag.startswith(_PREFIX):
            yield child


def _check_attributes(element: ET.Element, local: str, *allowed: str) -> None:
    for attribute in element.attrib:
        if attribute in ("id", _XML_BASE, *allowed):
            continue
        if not attribute.startswith("{") or attribute.startswith(_PREFIX):
            raise CatalogDefinitionError(
                f"catalog element {local} has unknown attribute {attribute}"
            )


def _check_preference(value: str) -> None:
    if value not in ("system", "public"):
        raise CatalogDefinitionError(f"catalog prefer must be 'system' or 'public', got {value!r}")


def _required(element: ET.Element, local: str, attribute: str) -> str:
    """Return a required non-empty attribute value.

    :raises CatalogDefinitionError: The attribute is missing or empty.
    """
    value = element.get(attribute)
    if value is None or value == "":
        raise CatalogDefinitionError(f"catalog element {local} requires the {attribute} attribute")
    return value


def _join_reference(base: str, value: str) -> str:
    """Validate a catalog URI reference and resolve it without changing its spelling."""
    escaped = _escaped_reference(value)
    if _INVALID_PERCENT.search(escaped):
        raise ValueError(value)
    # Accessing the port checks its syntax and range.
    _ = urlsplit(escaped).port
    return urljoin(base, value)


def _element_base(parent_base: str, element: ET.Element, uri: str) -> str:
    """The base URI in effect for *element* and its children.

    A document identified by a non-hierarchical URI (``urn:``, ``mailto:``,
    ``tag:``) cannot resolve a relative ``xml:base``; that raises instead of
    silently keeping a relative base.

    :raises CatalogDefinitionError: ``xml:base`` is not a valid URI reference,
        or it does not resolve to an absolute URI against *parent_base*.
    """
    value = element.get(_XML_BASE)
    if value is None:
        return parent_base
    try:
        result = _join_reference(parent_base, value)
    except ValueError:
        raise CatalogDefinitionError(
            f"catalog {_identity_uri(_catalog_identity(uri))} "
            f"xml:base is not a valid URI reference: {value!r}"
        ) from None
    if not _absolute(result):
        raise CatalogDefinitionError(
            f"catalog {_identity_uri(_catalog_identity(uri))} requires an absolute base URI "
            f"but xml:base {value!r} resolves to {result!r}"
        )
    return result


def _entry(element: ET.Element, local: str, uri: str, base: str, prefer: str | None) -> _Entry:
    """Build one supported entry with an absolute target."""
    if local == "nextCatalog":
        match = ""
        attribute = "catalog"
        _check_attributes(element, local, attribute)
    else:
        match_attribute, attribute = _MATCH_ATTRIBUTES[local]
        _check_attributes(element, local, match_attribute, attribute)
        match = _required(element, local, match_attribute)
        if local in ("public", "delegatePublic"):
            match = _public_normalize(match)
            if not match:
                raise CatalogDefinitionError(
                    f"catalog element {local} requires a nonblank {match_attribute}"
                )
        else:
            match = _escape(match)
    target = _required(element, local, attribute)
    try:
        resolved = _join_reference(base, target)
    except ValueError:
        raise CatalogDefinitionError(
            f"catalog element {local} has an invalid {attribute}: {target!r}"
        ) from None
    if not _absolute(resolved):
        raise CatalogDefinitionError(
            f"catalog {uri} requires an absolute {attribute} but {target!r} "
            f"resolves to {resolved!r}"
        )
    for child in _children(element):
        raise CatalogDefinitionError(f"catalog element {local} cannot contain {child.tag}")
    return _Entry(local, match, resolved, prefer)


def _collect(root: ET.Element, uri: str, parent_base: str, entries: list[_Entry]) -> None:
    """Append the entries of *element*'s subtree in document order.

    :raises CatalogDefinitionError: An entry is malformed or an element in the
        catalog namespace is not recognized.
    """
    pending: list[tuple[ET.Element, str, str | None]] = [(root, parent_base, None)]
    while pending:
        element, inherited_base, prefer = pending.pop()
        base = _element_base(inherited_base, element, uri)
        local = element.tag.removeprefix(_PREFIX)
        if element is root or element.tag == f"{_PREFIX}group":
            _check_attributes(element, local, "prefer")
            declared = element.get("prefer")
            if declared is not None:
                _check_preference(declared)
                prefer = declared
            pending.extend((child, base, prefer) for child in reversed(list(_children(element))))
        elif element.tag.startswith(_PREFIX) and (
            local in _MATCH_ATTRIBUTES or local == "nextCatalog"
        ):
            entries.append(_entry(element, local, uri, base, prefer))
        else:
            raise CatalogDefinitionError(f"catalog element {element.tag} is not recognized")


def _longest(
    entries: tuple[_Entry, ...], kind: str, matches: Callable[[str], bool]
) -> _Entry | None:
    """The first entry of *kind* with the longest matching string."""
    best: _Entry | None = None
    for entry in entries:
        if entry.kind != kind or not matches(entry.match):
            continue
        if best is None or len(entry.match) > len(best.match):
            best = entry
    return best


def _match(entries: tuple[_Entry, ...], lookup: str, family: _Family) -> tuple[_Entry, str] | None:
    """Find a direct match in the section 7.1.2/7.2.2 order."""
    for entry in entries:
        if entry.kind == family.exact and entry.match == lookup:
            return entry, entry.target
    if family.rewrite_suffix is not None:
        rewrite, suffix = family.rewrite_suffix
        best = _longest(entries, rewrite, lookup.startswith)
        if best is not None:
            return best, best.target + lookup[len(best.match) :]
        best = _longest(entries, suffix, lookup.endswith)
        if best is not None:
            return best, best.target
    return None


def _default_xml_limits() -> XmlLimits:
    return XmlLimits(max_bytes=4_194_304, max_depth=64, max_elements=50_000)


@dataclass(frozen=True, slots=True)
class XmlCatalogLimits:
    """Budgets for parsing and walking one catalog chain.

    :param max_depth: The maximum number of delegation and ``nextCatalog``
        hops below the root document; the root itself is depth zero.
    :param max_catalogs: The maximum number of catalog documents loaded by one
        resolution call, counting a repeated document each time.
    :param xml_limits: Structural budgets applied to every parsed document.
    :raises TypeError: A count is not an ``int`` or *xml_limits* is not an
        :class:`~pyxsd.xml_policy.XmlLimits`.
    :raises CatalogDefinitionError: A count is below one; ``path`` names it.
    """

    max_depth: int = 8
    max_catalogs: int = 32
    xml_limits: XmlLimits = field(default_factory=_default_xml_limits)

    def __post_init__(self) -> None:
        for name, value in (("max_depth", self.max_depth), ("max_catalogs", self.max_catalogs)):
            if type(value) is not int:
                raise TypeError(f"{name} must be an int")
            if value < 1:
                raise CatalogDefinitionError(f"{name} must be at least 1", path=(name,))
        if type(self.xml_limits) is not XmlLimits:
            raise TypeError("xml_limits must be an XmlLimits")


@dataclass(frozen=True, slots=True)
class ResolutionStep:
    """An entry followed on the successful resolution path.

    ``kind`` is the entry's XML local name. ``catalog`` identifies the
    containing document; ``match`` is the normalized entry key, prefix or
    suffix (empty for ``nextCatalog``). ``target`` is the resolved destination,
    including any rewritten remainder. File URIs and absolute filesystem paths
    are shown as ``file:<local>`` in resolver-produced steps.
    """

    kind: str
    catalog: str
    match: str
    target: str


def _portable_location(value: str) -> str:
    return "file:<local>" if _LOCAL_LOCATION.match(value) else value


def _step(entry: _Entry, catalog: str, target: str) -> ResolutionStep:
    return ResolutionStep(
        entry.kind,
        _portable_location(catalog),
        _portable_location(entry.match),
        _portable_location(target),
    )


@dataclass(frozen=True, slots=True)
class CatalogResolution:
    """A resolved location and the catalog documents that produced it.

    ``catalogs`` retains the document URIs as used for lookup, root first
    and the matching document last. ``steps`` lists the entries on that
    path in order, excluding unsuccessful branches. Evidence does not affect
    equality or hashing, which use ``location`` and ``catalogs``.

    :raises TypeError: ``location`` is blank, or ``catalogs`` is not a tuple
        of strings, or ``steps`` is not a tuple of :class:`ResolutionStep`.
    """

    location: str
    catalogs: tuple[str, ...]
    steps: tuple[ResolutionStep, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.location, str) or not self.location.strip():
            raise TypeError("location must be a non-empty string")
        if not isinstance(self.catalogs, tuple) or not all(
            isinstance(uri, str) for uri in self.catalogs
        ):
            raise TypeError("catalogs must be a tuple of strings")
        if not isinstance(self.steps, tuple) or not all(
            isinstance(step, ResolutionStep) for step in self.steps
        ):
            raise TypeError("steps must be a tuple of ResolutionStep")


@dataclass(frozen=True, slots=True, init=False, eq=False)
class XmlCatalogResolver:
    """Resolve identifiers through one OASIS XML Catalogs 1.1 document chain.

    URI references and system identifiers receive the lexical escaping of
    OASIS section 6.3; their host case and explicit ports are significant.
    Public identifiers use whitespace normalization, and ``urn:publicid:``
    lookups are unwrapped before matching.
    Only replacement values are made absolute, against the base URI in effect.
    A relative reference that cannot be made absolute — for example against a
    ``urn:`` document URI — raises
    :class:`~pyxsd.catalog.CatalogDefinitionError` naming the document and the
    value; an absolute replacement stays legal for such a document.

    This resolver reads only the documents the caller supplies and never
    fetches, opens a socket or touches a file. Documents are parsed per call,
    so one resolver is read-only and safe to share. A delegate or
    ``nextCatalog`` document that is missing, unreadable or malformed raises
    :class:`~pyxsd.catalog.CatalogDefinitionError` instead of being ignored,
    with the retrieval or parse error as its ``__cause__``. That deliberately
    deviates from OASIS section 8 so that a broken catalog chain cannot
    silently fall back to the original reference.

    :param root: The root catalog URI, or an already parsed document.
    :param documents: Catalog documents by absolute URI.
    :param loader: A callable returning the document for an absolute URI.
    :param limits: Walk and parse budgets.
    :param prefer: Default for each document that does not specify ``prefer``:
        ``"public"`` allows public fallback when a system identifier is
        supplied, and ``"system"`` suppresses it. Catalog and group settings
        override this default for their entries.
    :raises TypeError: An argument has the wrong type.
    :raises CatalogDefinitionError: A document URI is relative, two keys in
        *documents* identify the same catalog, a string root has no document
        source, or *prefer* is invalid.
    """

    _root_uri: str
    _root: XmlCatalog | None
    _documents: Mapping[str, bytes | bytearray | memoryview]
    _loader: Callable[[str], bytes | bytearray | memoryview] | None
    _limits: XmlCatalogLimits
    _prefer: str

    def __init__(
        self,
        root: str | XmlCatalog,
        *,
        documents: Mapping[str, bytes | bytearray | memoryview] | None = None,
        loader: Callable[[str], bytes | bytearray | memoryview] | None = None,
        limits: XmlCatalogLimits | None = None,
        prefer: str = "public",
    ) -> None:
        if type(root) is str:
            root_uri = root
            root_catalog = None
        elif type(root) is XmlCatalog:
            root_uri = root.uri
            root_catalog = root
        else:
            raise TypeError("root must be a catalog URI or an XmlCatalog")
        stored: dict[str, bytes | bytearray | memoryview] = {}
        if documents is not None:
            if not isinstance(documents, Mapping):
                raise TypeError(
                    "documents must be a mapping of catalog URIs to bytes, bytearray, or memoryview"
                )
            for key, value in documents.items():
                if not isinstance(key, str):
                    raise TypeError("documents keys must be strings")
                if not isinstance(value, (bytes, bytearray, memoryview)):
                    raise TypeError(
                        "documents must be a mapping of catalog URIs to bytes, "
                        "bytearray, or memoryview"
                    )
                stored[key] = value
        if loader is not None and not callable(loader):
            raise TypeError("loader must be callable or None")
        if documents is not None and loader is not None:
            raise TypeError("at most one of documents and loader may be given")
        if limits is not None and type(limits) is not XmlCatalogLimits:
            raise TypeError("limits must be an XmlCatalogLimits or None")
        _check_preference(prefer)
        identities: dict[_CatalogIdentity, str] = {}
        for key in stored:
            if not _absolute(key):
                raise CatalogDefinitionError(f"catalog document URI must be absolute: {key!r}")
            identity = _catalog_identity(key)
            if identity in identities:
                raise CatalogDefinitionError(
                    f"duplicate catalog {_identity_uri(identity)}: {identities[identity]!r} "
                    f"and {key!r} both identify it"
                )
            identities[identity] = key
        if not _absolute(root_uri):
            raise CatalogDefinitionError(f"catalog document URI must be absolute: {root_uri!r}")
        if root_catalog is None and documents is None and loader is None:
            raise CatalogDefinitionError(
                f"catalog document {root_uri} is not available from the configured documents"
            )
        object.__setattr__(self, "_root_uri", root_uri)
        object.__setattr__(self, "_root", root_catalog)
        object.__setattr__(self, "_documents", stored)
        object.__setattr__(self, "_loader", loader)
        object.__setattr__(self, "_limits", XmlCatalogLimits() if limits is None else limits)
        object.__setattr__(self, "_prefer", prefer)

    def resolve_uri(self, uri: str) -> str | None:
        """Resolve a URI reference to a candidate location, or ``None``.

        :param uri: The absolute or relative URI reference to resolve.
        :raises TypeError: *uri* is not a string.
        :raises CatalogDefinitionError: A consulted catalog is malformed or
            unavailable, or a traversal cycle or budget is detected.
        """
        resolution = self.locate_uri(uri)
        return None if resolution is None else resolution.location

    def resolve_system(self, system: str, *, public_id: str | None = None) -> str | None:
        """Resolve a system identifier to a candidate location, or ``None``.

        :param system: The system identifier to resolve.
        :param public_id: Optional public part of the same external identifier.
            It can match if system resolution does not and the applicable
            catalog preference allows it.
        :raises TypeError: *system* or the supplied *public_id* is not a string.
        :raises CatalogDefinitionError: A consulted catalog is malformed or
            unavailable, a traversal cycle or budget is detected, or a public
            identifier disagrees with the public identifier URN in *system*.
        """
        resolution = self.locate_system(system, public_id=public_id)
        return None if resolution is None else resolution.location

    def resolve_public(self, public_id: str) -> str | None:
        """Resolve a public identifier to a candidate location, or ``None``.

        :param public_id: A public identifier or its ``urn:publicid:`` form.
        :raises TypeError: *public_id* is not a string.
        :raises CatalogDefinitionError: A consulted catalog is malformed or
            unavailable, or a traversal cycle or budget is detected.
        """
        resolution = self.locate_public(public_id)
        return None if resolution is None else resolution.location

    def locate_uri(self, uri: str) -> CatalogResolution | None:
        """Resolve a URI reference with its catalog provenance.

        :param uri: The absolute or relative URI reference to resolve.
        :raises TypeError: *uri* is not a string.
        :raises CatalogDefinitionError: A consulted catalog is malformed or
            unavailable, or a traversal cycle or budget is detected.
        """
        if not isinstance(uri, str):
            raise TypeError("uri must be a string")
        if _public_urn(uri):
            return self.locate_public(uri)
        try:
            lookup = _escaped_reference(uri, reject_userinfo=False)
        except ValueError:
            return None
        return self._locate(((_URI, lookup),))

    def locate_system(
        self, system: str, *, public_id: str | None = None
    ) -> CatalogResolution | None:
        """Resolve a system identifier with its catalog provenance.

        :param system: The system identifier to resolve.
        :param public_id: Optional public part of the same external identifier;
            see :meth:`resolve_system`.
        :raises TypeError: *system* or the supplied *public_id* is not a string.
        :raises CatalogDefinitionError: A consulted catalog is malformed or
            unavailable, a traversal cycle or budget is detected, or a public
            identifier disagrees with the public identifier URN in *system*.
        """
        if not isinstance(system, str):
            raise TypeError("system must be a string")
        public = None if public_id is None else self._normalize_public(public_id)
        if _public_urn(system):
            unwrapped = _public_lookup(system)
            if public is not None and public != unwrapped:
                raise CatalogDefinitionError(
                    "system URN disagrees with the supplied public identifier"
                )
            return self._locate(((_PUBLIC, unwrapped),))
        try:
            lookup = _escaped_reference(system, reject_userinfo=False)
        except ValueError:
            if public is None:
                return None
            return self._locate(((_PUBLIC, public),), public_fallback=True)
        if public is None:
            return self._locate(((_SYSTEM, lookup),))
        return self._locate(((_SYSTEM, lookup), (_PUBLIC, public)), public_fallback=True)

    def locate_public(self, public_id: str) -> CatalogResolution | None:
        """Resolve a public identifier with its catalog provenance.

        :param public_id: A public identifier or its ``urn:publicid:`` form.
        :raises TypeError: *public_id* is not a string.
        :raises CatalogDefinitionError: A consulted catalog is malformed or
            unavailable, or a traversal cycle or budget is detected.
        """
        return self._locate(((_PUBLIC, self._normalize_public(public_id)),))

    @staticmethod
    def _normalize_public(public_id: str) -> str:
        if not isinstance(public_id, str):
            raise TypeError("public_id must be a string")
        return _public_lookup(public_id)

    def _read(self, uri: str) -> bytes | bytearray | memoryview:
        if self._loader is not None:
            return self._loader(uri)
        return self._documents[uri]

    def _load(self, uri: str) -> XmlCatalog:
        return XmlCatalog.parse(self._read(uri), uri=uri, limits=self._limits.xml_limits)

    def _load_root(self) -> XmlCatalog:
        if self._root is not None:
            return self._root
        try:
            return self._load(self._root_uri)
        except (KeyError, OSError) as exc:
            raise CatalogDefinitionError(
                f"catalog document {self._root_uri} is not available from the configured documents"
            ) from exc

    def _load_child(self, target: str, kind: str) -> XmlCatalog:
        try:
            return self._load(target)
        except (KeyError, OSError) as exc:
            raise CatalogDefinitionError(
                f"{kind} {target} is not available from the configured documents"
            ) from exc
        except (CatalogDefinitionError, ET.ParseError) as exc:
            raise CatalogDefinitionError(
                f"{kind} {target} is not an understandable catalog: {exc}"
            ) from exc

    def _locate(
        self, lookups: tuple[tuple[_Family, str], ...], *, public_fallback: bool = False
    ) -> CatalogResolution | None:
        pending: list[tuple[_Entry | None, tuple[_Entry, ...], tuple[_CatalogIdentity, ...]]] = [
            (None, (), ())
        ]
        loaded = 0
        while pending:
            hop, route, ancestors = pending.pop()
            if hop is None:
                uri, via = self._root_uri, None
            else:
                uri, via = hop.target, hop.kind
                route = (*route, hop)
            identity = _catalog_identity(uri)
            identities = (*ancestors, identity)
            if identity in ancestors:
                repeated = identities[ancestors.index(identity) :]
                raise CatalogDefinitionError(f"catalog {via} cycle: {_chain(repeated)}")
            if len(route) > self._limits.max_depth:
                raise CatalogDefinitionError(
                    f"catalog {via} depth exceeds max_depth={self._limits.max_depth}: "
                    f"{_chain(identities)}"
                )
            if loaded >= self._limits.max_catalogs:
                raise CatalogDefinitionError(
                    f"catalog resolution exceeds max_catalogs={self._limits.max_catalogs}: "
                    f"{_chain(identities)}"
                )
            loaded += 1
            catalog = self._load_root() if via is None else self._load_child(uri, via)
            for family, lookup in lookups:
                entries = catalog._entries
                if family is _PUBLIC and public_fallback:
                    entries = tuple(
                        entry for entry in entries if (entry.prefer or self._prefer) == "public"
                    )
                match = _match(entries, lookup, family)
                if match is not None:
                    entry, location = match
                    path = (self._root_uri, *(hop.target for hop in route))
                    steps = tuple(
                        _step(hop, source, hop.target)
                        for source, hop in zip(path[:-1], route, strict=True)
                    )
                    return CatalogResolution(location, path, (*steps, _step(entry, uri, location)))
                following = [
                    entry
                    for entry in entries
                    if entry.kind == family.delegate and lookup.startswith(entry.match)
                ]
                if following:
                    following.sort(key=lambda entry: len(entry.match), reverse=True)
                    # Delegation replaces the current list and drops the other identifier.
                    pending.clear()
                    lookups = ((family, lookup),)
                    public_fallback = False
                    break
            else:
                following = [entry for entry in catalog._entries if entry.kind == "nextCatalog"]
            pending.extend((entry, route, identities) for entry in reversed(following))
        return None
