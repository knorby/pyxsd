"""Recognize strict XHTML and compose renderer-independent resource packages."""

from __future__ import annotations

import posixpath
import re
from bisect import bisect_right
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import chain
from typing import cast
from unicodedata import normalize
from urllib.parse import SplitResult, quote, unquote, urldefrag, urljoin, urlsplit

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation, SourceTextSpan
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.pipeline.errors import ResourceUriError
from pyxsd.pipeline.resources import PipelineResource, ResourceBag
from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xml_policy import XmlParserPolicy
from pyxsd.xslt import SerializationParameters, XsltSerializationError, encode_xdm
from pyxsd.xslt.runtime.builder import ResultBuilder

__all__ = [
    "XHTML_PACKAGE_FORMAT",
    "XhtmlInspection",
    "XhtmlPackageError",
    "XhtmlPackageInspection",
    "XhtmlReference",
    "compose_xhtml",
    "inspect_xhtml",
    "inspect_xhtml_package",
]

XHTML_PACKAGE_FORMAT = FormatRef(
    "application/vnd.pyxsd.xhtml-package", representation="resource-package"
)
"""The catalog-independent runtime format for an XHTML resource bag."""

_XHTML = "{http://www.w3.org/1999/xhtml}"
_SVG = "{http://www.w3.org/2000/svg}"
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_PACKAGE_ORIGIN = "https://pyxsd.invalid/"
_SERIALIZATION = SerializationParameters(
    method="xhtml",
    html_version="5.0",
    omit_xml_declaration=True,
    encoding="UTF-8",
    byte_order_mark=True,
    # Keep the caller's metadata in both the XDM and the serialized snapshot.
    include_content_type=False,
)
_ASSET_ATTRIBUTES = {
    **{
        _XHTML + name: ("src",)
        for name in ("audio", "embed", "iframe", "img", "script", "source", "track")
    },
    _XHTML + "video": ("src", "poster"),
    _XHTML + "object": ("data",),
    _XHTML + "input": ("src",),
    _XHTML + "link": ("href",),
    _SVG + "image": ("href", _XLINK_HREF),
    _SVG + "use": ("href", _XLINK_HREF),
}
_URL_CONTROL = re.compile(r"[\x00-\x20\x7f\\]")
# Match comments and strings before URLs so examples inside them are inert.
# This scanner intentionally covers literal URLs, not the CSS escape grammar.
_CSS_TOKEN = re.compile(
    r"""/\*.*?(?:\*/|$)|"""
    r"""(?:(?<![\w-])(?P<import>@import\s+))?"""
    r"""(?:(?<![\w-])url\(\s*(?:"(?P<double>[^"\\]*)"|'(?P<single>[^'\\]*)'"""
    r"""|(?P<bare>[^()\s'"\\]+))\s*\)"""
    r"""|(?P<quoted>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'))""",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class XhtmlReference:
    """A literal stylesheet or asset reference and its available location.

    Package inspection adds the owning member, resolved URI, and target member
    path when resolved inside the bag. A non-member URI is evidence only.
    """

    href: str
    kind: str
    location: IssueLocation | None
    owner_member: str | None = None
    resolved_uri: str | None = None
    member_path: str | None = None


@dataclass(frozen=True, slots=True)
class XhtmlInspection:
    """Recognized root, optional head and title, metadata and literal references.

    Root, head and metadata are the original XDM occurrences. Reference and
    title locations use XDM source addresses where available.
    """

    root: XdmNode
    head: XdmNode | None
    title: str | None
    title_location: IssueLocation | None
    metadata: tuple[XdmNode, ...]
    stylesheet_links: tuple[XhtmlReference, ...]
    references: tuple[XhtmlReference, ...]


@dataclass(frozen=True, slots=True)
class XhtmlPackageInspection:
    """Verified primary bytes, logical base, resources, and resolved references."""

    primary_bytes: bytes
    member_path: str
    base_uri: str
    resources: ResourceBag
    references: tuple[XhtmlReference, ...]


class XhtmlPackageError(PyXSDError):
    """An XHTML shape, member, reference, or snapshot error with remediation.

    ``member_path`` identifies the affected member when known. ``reference``
    and ``location`` retain the offending occurrence when available.
    """

    def __init__(
        self,
        message: str,
        *,
        member_path: str | None = None,
        reference: XhtmlReference | None = None,
        location: IssueLocation | None = None,
    ) -> None:
        self.member_path = member_path
        self.reference = reference
        self.location = reference.location if reference is not None else location
        context = f"{member_path!r}: " if member_path is not None else ""
        super().__init__(context + message)


def _root(document: PipelineDocument) -> XdmNode:
    items = document.xdm
    node = items[0] if len(items) == 1 else None
    if isinstance(node, XdmDocument):
        elements = [child for child in node.children if child.kind is NodeKind.ELEMENT]
        node = elements[0] if len(elements) == 1 else None
    if isinstance(node, XdmNode) and node.kind is NodeKind.ELEMENT and node.name == _XHTML + "html":
        return node
    location = IssueLocation(document.provenance.source.source_id, ())
    if isinstance(node, XdmNode):
        location = node.source_location() or location
    raise XhtmlPackageError("supply a strict XHTML tree with one html root", location=location)


def _link_rel_tokens(node: XdmNode) -> list[str]:
    rel = node.attribute("rel")
    return [] if rel is None else rel.string_value.lower().split()


def _markup_references(root: XdmNode) -> Iterator[tuple[XdmNode, XhtmlReference]]:
    for node in root.descendants:
        for name in _ASSET_ATTRIBUTES.get(node.name or "", ()):
            attribute = node.attribute(name)
            if attribute is None:
                continue
            kind = (
                "stylesheet"
                if node.name == _XHTML + "link" and "stylesheet" in _link_rel_tokens(node)
                else "asset"
            )
            yield node, XhtmlReference(attribute.string_value, kind, attribute.source_location())


def inspect_xhtml(document: PipelineDocument) -> XhtmlInspection:
    """Inspect a single XHTML ``html`` root without fetching references.

    Reports the first direct ``head`` and ``title``, its direct ``meta``
    elements, and literal stylesheet and asset attributes in document order.
    Recognition is not XHTML conformance validation and does not recover HTML.

    :raises XhtmlPackageError: If the input is not a single XHTML tree.
    """
    root = _root(document)
    head = next((node for node in root.children if node.name == _XHTML + "head"), None)
    children = () if head is None else head.children
    title = next((node for node in children if node.name == _XHTML + "title"), None)
    metadata = tuple(node for node in children if node.name == _XHTML + "meta")
    references = tuple(reference for _, reference in _markup_references(root))
    return XhtmlInspection(
        root,
        head,
        None if title is None else title.string_value,
        None if title is None else title.source_location(),
        metadata,
        tuple(reference for reference in references if reference.kind == "stylesheet"),
        references,
    )


def _parts(uri: str) -> SplitResult:
    if _URL_CONTROL.search(uri):
        raise ValueError("URI contains whitespace, controls, or a backslash")
    parts = urlsplit(uri)
    # Accessing the parsed port validates authorities that urlsplit accepts.
    _ = parts.port
    return parts


def _base_member(base_uri: str) -> str:
    parts = _parts(base_uri)
    if parts.scheme not in {"https", "http", "file"}:
        raise ValueError("expected an absolute HTTP(S) or file URI")
    if (parts.scheme == "file") != (parts.netloc == ""):
        raise ValueError("expected an HTTP(S) authority or an unqualified file URI")
    if parts.netloc and parts.hostname is None:
        raise ValueError("expected a host in the HTTP(S) authority")
    if parts.username is not None or "?" in base_uri or "#" in base_uri:
        raise ValueError("credentials, queries and fragments are not part of a document base")
    uri = unquote(parts.path.removeprefix("/"), errors="strict")
    if not parts.path.startswith("/") or parts.path != "/" + quote(uri):
        raise ValueError("expected a canonical absolute member path")
    return uri


def _origin(parts: SplitResult) -> tuple[str, str | None, int | None]:
    port = parts.port
    if port is None:
        port = {"https": 443, "http": 80}.get(parts.scheme)
    return parts.scheme, parts.hostname, port


def _local_path(path: str, owner: str) -> str:
    segments = [] if path.startswith("/") else owner.split("/")[:-1]
    for raw_step in path.removeprefix("/").split("/"):
        step = unquote(raw_step, errors="strict")
        if "/" in step or "\\" in step:
            raise ValueError("encoded path separator")
        if step == "..":
            if not segments:
                raise ValueError("reference escapes the package root")
            segments.pop()
        elif step != ".":
            segments.append(step)
    member = "/".join(segments)
    if step in (".", ".."):
        member += "/"
    return member


def _resolve_reference(reference: XhtmlReference, response_uri: str, owner: str) -> XhtmlReference:
    try:
        href = reference.href.strip()
        raw = _parts(href)
        target = href if raw.scheme else urljoin(response_uri, href)
        parts = _parts(target)
        member = None
        response = urlsplit(response_uri)
        if _origin(parts) == _origin(response):
            owner_path = unquote(response.path.removeprefix("/"), errors="strict")
            if raw.path:
                member = _local_path(raw.path, owner_path)
            elif raw.scheme or raw.netloc:
                member = ""
            else:
                member = owner_path
            target = parts._replace(path="/" + quote(member)).geturl()
        return replace(reference, owner_member=owner, resolved_uri=target, member_path=member)
    except ValueError as exc:
        raise XhtmlPackageError(
            f"unsafe reference {reference.href!r}: {exc}; correct it and recompose",
            member_path=owner,
            reference=replace(reference, owner_member=owner),
        ) from exc


def _encode(tree: XdmNode, member: str) -> bytes:
    try:
        return encode_xdm((tree,), _SERIALIZATION)
    except XsltSerializationError as exc:
        raise XhtmlPackageError(
            f"cannot serialize strict XHTML: {exc}; correct the tree and recompose",
            member_path=member,
        ) from exc


def _parse_snapshot(content: bytes, member: str, base: str) -> XdmDocument:
    try:
        return XdmDocument.parse(
            content,
            source_name=member,
            document_uri=base,
            _xml_policy=XmlParserPolicy.protected(),
        )
    except PyXSDError as exc:
        raise XhtmlPackageError(
            f"cannot retain strict XHTML: {exc}; correct the tree and recompose",
            member_path=member,
        ) from exc


def _member_key(member: str) -> str:
    # ResourceBag's public collision and lookup rules use this spelling.
    return normalize("NFKC", member).casefold()


def _matching_links(
    head: XdmNode, base: str, member: str, stylesheet: PipelineResource, resources: ResourceBag
) -> list[XdmNode]:
    matches = []
    for node, reference in _markup_references(head):
        if (
            node.parent is head
            and reference.kind == "stylesheet"
            and "alternate" not in _link_rel_tokens(node)
        ):
            resolved = _resolve_reference(reference, base, member)
            if _find_member(resources, resolved.member_path) is stylesheet:
                matches.append(node)
    return matches


def _open_copy(builder: ResultBuilder, node: XdmNode) -> None:
    builder.element(
        node.name or "",
        namespaces=node.in_scope_namespaces,
        prefix=node.prefix,
        force_prefix=True,
        inherit_namespaces=False,
    )
    for attribute in node.attributes:
        builder.attribute(attribute.name or "", attribute.string_value, prefix=attribute.prefix)


def _copy_with_stylesheet(
    root: XdmNode, head: XdmNode, matches: list[XdmNode], href: str, base: str
) -> XdmDocument:
    builder = ResultBuilder.document(document_uri=base, base_uri=base)
    top_level = root.parent.children if isinstance(root.parent, XdmDocument) else (root,)
    duplicates = set(matches[1:])
    for sibling in top_level:
        if sibling is not root:
            builder.copy(sibling)
            continue
        _open_copy(builder, root)
        for child in root.children:
            if child is not head:
                builder.copy(child)
                continue
            _open_copy(builder, head)
            for entry in head.children:
                if entry not in duplicates:
                    builder.copy(entry)
            if not matches:
                builder.element(_XHTML + "link", attributes=(("rel", "stylesheet"), ("href", href)))
                builder.end_element()
            builder.end_element()
        builder.end_element()
    return builder.to_tree()


def _admit_members(
    member: str, base: str, stylesheet: PipelineResource, assets: Iterable[PipelineResource]
) -> ResourceBag:
    candidate = member
    members: list[PipelineResource] = []
    try:
        members.append(PipelineResource.from_bytes(member, b"", origin=SourceRef(base)))
        for resource in chain((stylesheet,), assets):
            if type(resource) is not PipelineResource:
                raise XhtmlPackageError(
                    "supply every stylesheet and asset as a readable PipelineResource",
                    member_path=member,
                )
            members.append(resource)
        return ResourceBag(members)
    except ResourceUriError as exc:
        seen: set[str] = set()
        for resource in members:
            key = _member_key(resource.uri)
            if key in seen:
                candidate = resource.uri
                break
            seen.add(key)
        raise XhtmlPackageError(
            f"{exc}; supply distinct safe member paths", member_path=candidate
        ) from exc


def _find_member(resources: ResourceBag, member: str | None) -> PipelineResource | None:
    if member is not None:
        try:
            return resources.get(member)
        except (KeyError, ResourceUriError):
            pass
    return None


def _reject_markup_base(root: XdmNode, member: str) -> None:
    for node in root.descendants:
        if (node.name or "").lower() == _XHTML + "base":
            raise XhtmlPackageError(
                "remove the XHTML base element; the caller-selected logical base is authoritative",
                member_path=member,
                location=node.source_location() or IssueLocation(member, ()),
            )


def compose_xhtml(
    document: PipelineDocument,
    *,
    document_uri: str,
    stylesheet: PipelineResource,
    assets: Iterable[PipelineResource] = (),
    base_uri: str | None = None,
    output_format: FormatRef = XHTML_PACKAGE_FORMAT,
    action_id: str | None = None,
) -> PipelineDocument:
    """Clone XHTML and package its primary bytes, stylesheet and supplied assets.

    ``document_uri`` is a relative member path. The logical base is its URI at
    ``https://pyxsd.invalid/`` unless an absolute HTTP(S) or file URI with the
    same path is supplied. This logical base is authoritative: XHTML ``base``
    elements are rejected. A direct ``head`` is required. The first matching
    non-alternate stylesheet link is retained and its duplicates are removed.
    If none matches, a relative stylesheet link is appended. Alternate
    stylesheets and links to other resources are preserved. The input's
    provenance becomes a parent of the new source; its previous resource bag
    is not an input to composition.

    :raises XhtmlPackageError: If the tree, member paths, base or resources
        cannot form a strict XHTML snapshot.
    :raises TypeError: If pipeline value arguments have invalid types.
    :raises ValueError: If the pipeline action ID is blank.
    """
    inspection = inspect_xhtml(document)
    root, head = inspection.root, inspection.head
    _reject_markup_base(root, document_uri)
    if head is None:
        raise XhtmlPackageError(
            "supply an XHTML tree with a direct head element",
            member_path=document_uri,
            location=root.source_location(),
        )
    try:
        if base_uri is None:
            base_uri = _PACKAGE_ORIGIN + quote(document_uri)
        if _base_member(base_uri) != document_uri:
            raise ValueError("base path does not identify the requested member")
    except ValueError as exc:
        raise XhtmlPackageError(
            f"invalid document base URI: {exc}; supply an absolute URI for the member",
            member_path=document_uri,
        ) from exc

    resources = _admit_members(document_uri, base_uri, stylesheet, assets)
    matches = _matching_links(head, base_uri, document_uri, stylesheet, resources)
    href = quote(posixpath.relpath(stylesheet.uri, posixpath.dirname(document_uri) or "."))
    clone = _copy_with_stylesheet(root, head, matches, href, base_uri)
    serialized = _encode(clone, document_uri)
    snapshot = _parse_snapshot(serialized, document_uri, base_uri)
    # XML parsing normalizes lexical details such as newlines in comments.
    # Keep source spans tied to the same bytes that inspection will verify.
    content = _encode(snapshot, document_uri)
    if content != serialized:
        snapshot = _parse_snapshot(content, document_uri, base_uri)
    source = SourceRef(base_uri, base_uri, sha256(content).hexdigest())
    primary = PipelineResource.from_bytes(
        document_uri, content, media_type="application/xhtml+xml", origin=source
    )
    return PipelineDocument(
        (snapshot,),
        output_format,
        provenance=DocumentProvenance(source, parents=(document.provenance,), action_id=action_id),
        resources=resources.replace(primary),
    )


def _css_references(resource: PipelineResource) -> Iterator[XhtmlReference]:
    try:
        css = resource.read_bytes().decode("utf-8-sig")
    except UnicodeError as exc:
        raise XhtmlPackageError(
            "cannot inspect stylesheet text; supply a UTF-8 stylesheet",
            member_path=resource.uri,
        ) from exc
    line_starts = [0, *(match.end() for match in re.finditer("\n", css))]
    for token in _CSS_TOKEN.finditer(css):
        importing = token["import"] is not None
        href = next(
            (token[name] for name in ("double", "single", "bare") if token[name] is not None),
            None,
        )
        if href is None and importing and token["quoted"] is not None:
            href = token["quoted"][1:-1]
        if href is None:
            continue
        start, end = token.span()
        line = bisect_right(line_starts, start)
        end_line = bisect_right(line_starts, end)
        span = SourceTextSpan(
            start,
            end,
            line,
            start - line_starts[line - 1] + 1,
            end_line,
            end - line_starts[end_line - 1] + 1,
        )
        yield XhtmlReference(
            href, "stylesheet" if importing else "asset", IssueLocation(resource.uri, (), span=span)
        )


def inspect_xhtml_package(document: PipelineDocument) -> XhtmlPackageInspection:
    """Verify the retained tree and bytes and inspect literal package references.

    The source base URI (or source ID when no base is recorded) identifies the
    primary member. Direct XHTML asset attributes and literal ``url()`` and
    ``@import`` references in linked UTF-8 CSS resolve against their owning
    response URLs. This is not a full CSS parser or renderer dependency scan.
    External references are evidence; this operation never fetches them.

    :raises XhtmlPackageError: If the tree and primary bytes do not agree, the
        package source or URI is unsafe, a reserved-origin member is missing,
        the tree contains an XHTML ``base`` element, or an admitted stylesheet
        cannot be decoded.
    """
    inspection = inspect_xhtml(document)
    source = document.provenance.source
    base = source.base_uri or source.source_id
    resources = document.resources
    if resources is None:
        raise XhtmlPackageError("no resource bag; recompose the XHTML package")
    member = None
    try:
        member = _base_member(base)
        primary = resources.get(member)
    except (ValueError, ResourceUriError, KeyError) as exc:
        raise XhtmlPackageError(
            "cannot locate the primary member; recompose the XHTML package",
            member_path=member,
        ) from exc
    _reject_markup_base(inspection.root, member)
    content = primary.read_bytes()
    if content != _encode(document.tree, member):
        raise XhtmlPackageError(
            "primary bytes disagree with the retained tree; recompose the XHTML package",
            member_path=member,
            location=inspection.root.source_location(),
        )

    references: list[XhtmlReference] = []
    pending = deque((member, base, reference) for reference in inspection.references)
    stylesheets: set[str] = set()
    while pending:
        owner, response_uri, reference = pending.popleft()
        resolved = _resolve_reference(reference, response_uri, owner)
        target_uri = cast(str, resolved.resolved_uri)
        target = resolved.member_path
        asset = _find_member(resources, target)
        if asset is None:
            if urlsplit(target_uri).hostname == "pyxsd.invalid":
                raise XhtmlPackageError(
                    f"missing package reference {resolved.href!r}; supply the referenced resource",
                    member_path=target,
                    reference=resolved,
                )
            resolved = replace(resolved, member_path=None)
        else:
            resolved = replace(resolved, member_path=asset.uri)
            css_response = urldefrag(target_uri).url
            if resolved.kind == "stylesheet" and css_response not in stylesheets:
                stylesheets.add(css_response)
                pending.extend((asset.uri, css_response, item) for item in _css_references(asset))
        references.append(resolved)
    return XhtmlPackageInspection(content, member, base, resources, tuple(references))
