"""OASIS XML Catalogs 1.1 URI and system identifier resolution.

The resolver maps a resource reference to a candidate location before any
resource is read. Catalogs are supplied by the caller; this module never
retrieves, opens or touches the documents a catalog names.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from io import BytesIO
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

from pyxsd.catalog.errors import CatalogDefinitionError, UnsupportedCatalogEntry
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

__all__ = ["CatalogResolution", "XmlCatalog", "XmlCatalogLimits", "XmlCatalogResolver"]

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
}

#: Catalog-namespace entries that are recognised and deliberately inert.
_INERT = {"public": "uri", "delegatePublic": "catalog"}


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


@dataclass(frozen=True, slots=True)
class _Entry:
    """One catalog entry in document order."""

    kind: str
    match: str
    target: str


class _Family(NamedTuple):
    """The four entry kinds one resolver call considers."""

    exact: str
    rewrite: str
    suffix: str
    delegate: str


_URI = _Family("uri", "rewriteURI", "uriSuffix", "delegateURI")
_SYSTEM = _Family("system", "rewriteSystem", "systemSuffix", "delegateSystem")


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


def _local_name(element: ET.Element) -> str | None:
    """The local name of a catalog-namespace element, else ``None``."""
    tag = element.tag
    if tag.startswith(_PREFIX):
        return tag[len(_PREFIX) :]
    return None


def _required(element: ET.Element, local: str, attribute: str) -> str:
    """Return a required non-empty attribute value.

    :raises CatalogDefinitionError: The attribute is missing or empty.
    """
    value = element.get(attribute)
    if value is None or value == "":
        raise CatalogDefinitionError(f"catalog element {local} requires the {attribute} attribute")
    return value


def _checked_reference(element: ET.Element, local: str, attribute: str, value: str) -> None:
    """Check that a URI-reference attribute can be parsed.

    :raises CatalogDefinitionError: The value is not a valid URI reference.
    """
    try:
        _escaped_reference(value)
    except ValueError:
        raise CatalogDefinitionError(
            f"catalog element {local} has an invalid {attribute}: {value!r}"
        ) from None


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
        _escaped_reference(value)
    except ValueError:
        raise CatalogDefinitionError(
            f"catalog xml:base is not a valid URI reference: {value!r}"
        ) from None
    result = urljoin(parent_base, value)
    if not _absolute(result):
        raise CatalogDefinitionError(
            f"catalog {uri} requires an absolute base URI but xml:base {value!r} "
            f"resolves to {result!r}"
        )
    return result


def _entry(element: ET.Element, local: str, uri: str, parent_base: str) -> _Entry:
    """Build one supported entry whose replacements are already absolute.

    :raises CatalogDefinitionError: A relative reference does not resolve to an
        absolute URI against the base URI in effect.
    """
    base = _element_base(parent_base, element, uri)
    if local == "nextCatalog":
        match = ""
        attribute = "catalog"
    else:
        match_attribute, attribute = _MATCH_ATTRIBUTES[local]
        match = _required(element, local, match_attribute)
    target = _required(element, local, attribute)
    _checked_reference(element, local, attribute, target)
    resolved = urljoin(base, target)
    if not _absolute(resolved):
        raise CatalogDefinitionError(
            f"catalog {uri} requires an absolute {attribute} but {target!r} "
            f"resolves to {resolved!r}"
        )
    return _Entry(local, _escape(match), resolved)


def _collect(element: ET.Element, uri: str, parent_base: str, entries: list[_Entry]) -> None:
    """Append the entries of *element*'s subtree in document order.

    :raises CatalogDefinitionError: An entry is malformed or an element in the
        catalog namespace is not recognized.
    """
    base = _element_base(parent_base, element, uri)
    for child in element:
        local = _local_name(child)
        if local is None:
            continue
        if local == "group":
            _collect(child, uri, base, entries)
        elif local in _INERT:
            _element_base(parent_base, child, uri)
            attribute = _INERT[local]
            value = child.get(attribute)
            if value is not None and value != "":
                _checked_reference(child, local, attribute, value)
        elif local in _MATCH_ATTRIBUTES or local == "nextCatalog":
            entries.append(_entry(child, local, uri, base))
        else:
            raise CatalogDefinitionError(f"catalog element {local} is not recognized")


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


def _match(
    entries: tuple[_Entry, ...], escaped_lookup: str, raw_reference: str, family: _Family
) -> _Entry | None:
    """Select one entry for the escaped lookup in the section 7.1.2/7.2.2 order.

    :raises UnsupportedCatalogEntry: A delegate entry matches *raw_reference*.
    """
    for entry in entries:
        if entry.kind == family.exact and entry.match == escaped_lookup:
            return entry
    for kind, matches in (
        (family.rewrite, escaped_lookup.startswith),
        (family.suffix, escaped_lookup.endswith),
    ):
        best = _longest(entries, kind, matches)
        if best is not None:
            return best
    delegate = _longest(entries, family.delegate, escaped_lookup.startswith)
    if delegate is not None:
        raise UnsupportedCatalogEntry(
            f"catalog entry {delegate.kind} matches {raw_reference} and is not supported"
        )
    return None


def _default_xml_limits() -> XmlLimits:
    return XmlLimits(max_bytes=4_194_304, max_depth=64, max_elements=50_000)


@dataclass(frozen=True, slots=True)
class XmlCatalogLimits:
    """Budgets for parsing and walking one catalog chain.

    :param max_depth: The maximum number of ``nextCatalog`` hops below the
        root document; the root itself is depth zero.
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
class CatalogResolution:
    """A resolved location and the catalog documents that produced it.

    ``catalogs`` is the ancestry path of the consulted documents, root first
    and the matching document last.

    :raises TypeError: ``location`` is blank, or ``catalogs`` is not a tuple
        of strings.
    """

    location: str
    catalogs: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.location, str) or not self.location.strip():
            raise TypeError("location must be a non-empty string")
        if not isinstance(self.catalogs, tuple) or not all(
            isinstance(uri, str) for uri in self.catalogs
        ):
            raise TypeError("catalogs must be a tuple of strings")


@dataclass(frozen=True, slots=True, init=False, eq=False)
class XmlCatalogResolver:
    """Resolve identifiers through one OASIS XML Catalogs 1.1 document chain.

    The supported entries are ``catalog``, ``group``, ``uri``, ``uriSuffix``,
    ``rewriteURI``, ``system``, ``systemSuffix``, ``rewriteSystem`` and
    ``nextCatalog``. ``public`` and ``delegatePublic`` entries and the
    ``prefer`` setting are recognized but have no effect here: public
    identifier resolution is outside this subset. A lookup that matches
    ``delegateURI`` or ``delegateSystem`` raises
    :class:`~pyxsd.catalog.UnsupportedCatalogEntry` rather than being skipped.

    Identifiers and the catalog strings compared with them receive the
    lexical escaping of OASIS section 6.3 only; they are then compared by code
    point, so the case of a host and an explicit default port are significant.
    Only replacement values are made absolute, against the base URI in effect.
    A relative reference that cannot be made absolute — for example against a
    ``urn:`` document URI — raises
    :class:`~pyxsd.catalog.CatalogDefinitionError` naming the document and the
    value; an absolute replacement stays legal for such a document.

    This resolver reads only the documents the caller supplies and never
    fetches, opens a socket or touches a file. Documents are parsed per call,
    so one resolver is read-only and safe to share. A ``nextCatalog`` document
    that is missing, unreadable or not an understandable catalog raises
    :class:`~pyxsd.catalog.CatalogDefinitionError` instead of being ignored,
    with the retrieval or parse error as its ``__cause__``. That deliberately
    deviates from OASIS section 8 so that a broken catalog chain cannot
    silently fall back to the original reference.

    This class implements the subset above; it makes no claim to resolve every
    entry type of the standard.

    :param root: The root catalog URI, or an already parsed document.
    :param documents: Catalog documents by absolute URI.
    :param loader: A callable returning the document for an absolute URI.
    :param limits: Walk and parse budgets.
    :raises TypeError: An argument has the wrong type.
    :raises CatalogDefinitionError: A document URI is relative, or a string
        root has no document source.
    """

    _root_uri: str
    _root: XmlCatalog | None
    _documents: Mapping[str, bytes | bytearray | memoryview]
    _loader: Callable[[str], bytes | bytearray | memoryview] | None
    _limits: XmlCatalogLimits

    def __init__(
        self,
        root: str | XmlCatalog,
        *,
        documents: Mapping[str, bytes | bytearray | memoryview] | None = None,
        loader: Callable[[str], bytes | bytearray | memoryview] | None = None,
        limits: XmlCatalogLimits | None = None,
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
        for key in stored:
            if not _absolute(key):
                raise CatalogDefinitionError(f"catalog document URI must be absolute: {key!r}")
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

    def resolve_uri(self, uri: str) -> str | None:
        """Resolve a URI reference to a candidate location, or ``None``.

        :param uri: The absolute or relative URI reference to resolve.
        :raises TypeError: *uri* is not a string.
        :raises UnsupportedCatalogEntry: A delegate entry matches *uri*.
        :raises CatalogDefinitionError: A consulted catalog is malformed, a
            cycle or a budget is detected, or a ``nextCatalog`` document is
            unavailable.
        """
        resolution = self.locate_uri(uri)
        return None if resolution is None else resolution.location

    def resolve_system(self, system: str) -> str | None:
        """Resolve a system identifier to a candidate location, or ``None``.

        :param system: The system identifier to resolve.
        :raises TypeError: *system* is not a string.
        :raises UnsupportedCatalogEntry: A delegate entry matches *system*.
        :raises CatalogDefinitionError: A consulted catalog is malformed, a
            cycle or a budget is detected, or a ``nextCatalog`` document is
            unavailable.
        """
        resolution = self.locate_system(system)
        return None if resolution is None else resolution.location

    def locate_uri(self, uri: str) -> CatalogResolution | None:
        """Resolve a URI reference with its catalog provenance.

        :param uri: The absolute or relative URI reference to resolve.
        :raises TypeError: *uri* is not a string.
        :raises UnsupportedCatalogEntry: A delegate entry matches *uri*.
        :raises CatalogDefinitionError: A consulted catalog is malformed, a
            cycle or a budget is detected, or a ``nextCatalog`` document is
            unavailable.
        """
        if not isinstance(uri, str):
            raise TypeError("uri must be a string")
        return self._locate(uri, _URI)

    def locate_system(self, system: str) -> CatalogResolution | None:
        """Resolve a system identifier with its catalog provenance.

        :param system: The system identifier to resolve.
        :raises TypeError: *system* is not a string.
        :raises UnsupportedCatalogEntry: A delegate entry matches *system*.
        :raises CatalogDefinitionError: A consulted catalog is malformed, a
            cycle or a budget is detected, or a ``nextCatalog`` document is
            unavailable.
        """
        if not isinstance(system, str):
            raise TypeError("system must be a string")
        return self._locate(system, _SYSTEM)

    def _locate(self, raw_reference: str, family: _Family) -> CatalogResolution | None:
        try:
            escaped_lookup = _escaped_reference(raw_reference, reject_userinfo=False)
        except ValueError:
            return None
        catalog = self._root
        if catalog is None:
            try:
                catalog = self._load(self._root_uri)
            except (KeyError, OSError) as exc:
                raise CatalogDefinitionError(
                    f"catalog document {self._root_uri} is not available "
                    "from the configured documents"
                ) from exc
        return self._walk(
            self._root_uri,
            catalog,
            escaped_lookup,
            raw_reference,
            family,
            depth=0,
            path=(),
            loaded=[self._root_uri],
        )

    def _read(self, uri: str) -> bytes | bytearray | memoryview:
        if self._loader is not None:
            return self._loader(uri)
        return self._documents[uri]

    def _load(self, uri: str) -> XmlCatalog:
        return XmlCatalog.parse(self._read(uri), uri=uri, limits=self._limits.xml_limits)

    def _walk(
        self,
        uri: str,
        catalog: XmlCatalog,
        escaped_lookup: str,
        raw_reference: str,
        family: _Family,
        *,
        depth: int,
        path: tuple[str, ...],
        loaded: list[str],
    ) -> CatalogResolution | None:
        path = (*path, uri)
        entry = _match(catalog._entries, escaped_lookup, raw_reference, family)
        if entry is not None:
            location = entry.target
            if entry.kind == family.rewrite:
                location += escaped_lookup[len(entry.match) :]
            return CatalogResolution(location, path)
        for next_catalog in catalog._entries:
            if next_catalog.kind != "nextCatalog":
                continue
            target = next_catalog.target
            if target in path:
                repeated = path[path.index(target) :]
                raise CatalogDefinitionError(
                    "catalog nextCatalog cycle: " + " -> ".join((*repeated, target))
                )
            if depth + 1 > self._limits.max_depth:
                raise CatalogDefinitionError(
                    f"catalog nextCatalog depth exceeds max_depth={self._limits.max_depth}"
                )
            if len(loaded) + 1 > self._limits.max_catalogs:
                raise CatalogDefinitionError(
                    f"catalog resolution exceeds max_catalogs={self._limits.max_catalogs}"
                )
            loaded.append(target)
            try:
                document = self._load(target)
            except (KeyError, OSError) as exc:
                raise CatalogDefinitionError(
                    f"nextCatalog {target} is not available from the configured documents"
                ) from exc
            except (CatalogDefinitionError, ET.ParseError) as exc:
                raise CatalogDefinitionError(
                    f"nextCatalog {target} is not an understandable catalog: {exc}"
                ) from exc
            resolution = self._walk(
                target,
                document,
                escaped_lookup,
                raw_reference,
                family,
                depth=depth + 1,
                path=path,
                loaded=loaded,
            )
            if resolution is not None:
                return resolution
        return None
