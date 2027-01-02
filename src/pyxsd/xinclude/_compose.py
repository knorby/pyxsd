"""Expand explicit inclusion instructions into a new XDM snapshot."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TypeAlias

from pyxsd.locations import IssueLocation, PathStep
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xinclude._fixup import _context_attributes, _copied_attributes, _serialize
from pyxsd.xinclude._inspect import (
    _FALLBACK,
    _INCLUDE,
    _XML,
    _attr,
    _capture,
    _markup_issues,
    _Snapshot,
)
from pyxsd.xinclude._model import (
    Composition,
    IncludeAttempt,
    IncludeSite,
    Source,
    Version,
    XIncludeAbort,
    XIncludeError,
    XIncludeLimits,
    XmlSource,
    _Budget,
    _Contribution,
)
from pyxsd.xinclude._resources import Reader, ResourceUnavailable, _acquire, _request, _Resource
from pyxsd.xinclude._text import _decode_text, _parse_mode, _TextSelection
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy
from pyxsd.xpointer import PointerProfile, Selection, XPointerLimitError
from pyxsd.xpointer._framework import _select

_Chain = tuple[IssueLocation, ...]


@dataclass(slots=True)
class _Frame:
    node: XdmNode
    path: tuple[PathStep, ...] = ()
    counts: Counter[str] = field(default_factory=Counter)


class _Build:
    def __init__(self, snapshot: _Snapshot) -> None:
        source = snapshot.document
        self.document = XdmDocument(
            source_name=source.source_name,
            source_index=SourceIndex._unindexed(source.source_name),
            document_uri=source.document_uri,
            base_uri=source.base_uri,
        )
        self.root = _Frame(self.document)
        self.origins: dict[XdmNode, _Contribution] = {}
        self.next_id = 1

    def copy(
        self,
        source: XdmNode,
        parent: _Frame,
        chain: _Chain,
        budget: _Budget,
        origins: Mapping[XdmNode, _Contribution],
    ) -> _Frame:
        path = parent.path
        if source.kind == NodeKind.ELEMENT:
            assert source.name is not None
            parent.counts[source.name] += 1
            path = (*path, PathStep(source.name, parent.counts[source.name]))
        budget.consume("max_nodes", 1)
        budget.charge(1 + len(path))
        node = XdmNode(
            source.kind,
            document=self.document,
            node_id=self.next_id,
            source_name=self.document.source_name,
            source_index=self.document._source_index,
            parent=parent.node,
            name=source.name,
            value=source._value,
            target=source.target,
            annotations=source.annotations,
            base_uri=source.base_uri,
            document_uri=self.document.document_uri,
            in_scope_namespaces=source.in_scope_namespaces,
            namespace_declarations=source.namespace_declarations,
            path=path,
            prefix=source.prefix,
            namespace_uri=source.namespace_uri,
        )
        self.next_id += 1
        self.origins[node] = origins.get(source, _Contribution(source, chain))
        if source.kind == NodeKind.ATTRIBUTE:
            parent.node._append_attribute(node)
        elif source.kind == NodeKind.NAMESPACE:
            parent.node._append_namespace_node(node)
        else:
            parent.node._append_child(node)
        return _Frame(node, path)

    def coalesce_text(self, budget: _Budget) -> None:
        pending: list[XdmNode] = [self.document]
        while pending:
            parent = pending.pop()
            children = parent._children
            compact = []
            index = 0
            while index < len(children):
                node = children[index]
                index += 1
                budget.charge(1)
                compact.append(node)
                if node.kind != NodeKind.TEXT:
                    pending.append(node)
                    continue
                if index == len(children) or children[index].kind != NodeKind.TEXT:
                    continue
                origin = self.origins[node]
                chunks = [node._value]
                segments = list(origin.segments or ((len(node._value), origin),))
                budget.charge(len(node._value) + len(segments))
                while index < len(children) and children[index].kind == NodeKind.TEXT:
                    sibling = children[index]
                    index += 1
                    item = self.origins.pop(sibling)
                    chunks.append(sibling._value)
                    additions = item.segments or ((len(sibling._value), item),)
                    budget.charge(1 + len(sibling._value) + len(additions))
                    segments.extend(additions)
                node._value = "".join(chunks)
                self.origins[node] = replace(origin, segments=tuple(segments))
            parent._children = compact

    def finish(self, budget: _Budget) -> None:
        elements = [node for node in self.document.children if node.kind == NodeKind.ELEMENT]
        if len(elements) != 1 or any(node.kind == NodeKind.TEXT for node in self.document.children):
            raise XIncludeError(
                "invalid-result-root", "XInclude must produce exactly one document element"
            )
        self.document._root_element = elements[0]
        self.coalesce_text(budget)
        self.document._finalize_document_order()

    def append_text(
        self,
        source: XdmNode,
        parent: _Frame,
        selection: _TextSelection,
        chain: _Chain,
        budget: _Budget,
    ) -> None:
        if not selection.text:
            return
        budget.consume("max_nodes", 1)
        node = XdmNode(
            NodeKind.TEXT,
            document=self.document,
            node_id=self.next_id,
            source_name=self.document.source_name,
            source_index=self.document._source_index,
            parent=parent.node,
            value=selection.text,
            base_uri=parent.node.base_uri,
            document_uri=self.document.document_uri,
        )
        self.next_id += 1
        self.origins[node] = _Contribution(
            source, chain, (selection.uri, selection.start, selection.end)
        )
        parent.node._append_child(node)

    def set_attribute(
        self,
        node: XdmNode,
        name: str,
        value: str | None,
        prefix: str,
        origin: _Contribution,
        budget: _Budget,
    ) -> None:
        old = node.attribute(name)
        if old is not None:
            node._attributes.remove(old)
            del self.origins[old]
        if value is None:
            return
        uri = name[1:].partition("}")[0] if name.startswith("{") else None
        if uri is None:
            prefix = ""
        elif node.in_scope_namespaces.get(prefix) != uri:
            bindings = dict(node.in_scope_namespaces)
            number = 1
            while not prefix or prefix in bindings:
                budget.charge(1)
                prefix = f"ns{number}"
                number += 1
            bindings[prefix] = uri
            node._in_scope_namespaces = MappingProxyType(bindings)
            budget.consume("max_nodes", 1)
            namespace = XdmNode(
                NodeKind.NAMESPACE,
                document=self.document,
                node_id=self.next_id,
                source_name=self.document.source_name,
                source_index=self.document._source_index,
                parent=node,
                name=prefix,
                prefix=prefix,
                value=uri,
            )
            self.next_id += 1
            self.origins[namespace] = origin
            node._append_namespace_node(namespace)
        budget.consume("max_nodes", 1)
        budget.charge(len(value) + len(name))
        attribute = XdmNode(
            NodeKind.ATTRIBUTE,
            document=self.document,
            node_id=self.next_id,
            source_name=self.document.source_name,
            source_index=self.document._source_index,
            parent=node,
            name=name,
            value=value,
            prefix=prefix,
            namespace_uri=uri,
            base_uri=node.base_uri,
            document_uri=self.document.document_uri,
            path=node._path,
            in_scope_namespaces=node.in_scope_namespaces,
        )
        self.next_id += 1
        self.origins[attribute] = origin
        node._append_attribute(attribute)

    def fixup(
        self,
        nodes: list[XdmNode],
        author: XdmNode,
        chain: _Chain,
        budget: _Budget,
        *,
        copy_attributes: bool,
    ) -> None:
        for result in nodes:
            if result.kind != NodeKind.ELEMENT:
                continue
            contribution = self.origins[result]
            for name, value, reason in _context_attributes(result, contribution.source, budget):
                self.set_attribute(
                    result,
                    name,
                    value,
                    "xml",
                    replace(contribution, generated=reason),
                    budget,
                )
            if copy_attributes:
                for name, source in _copied_attributes(author):
                    self.set_attribute(
                        result,
                        name,
                        source.string_value,
                        source.prefix,
                        _Contribution(source, chain),
                        budget,
                    )
                directive = author.attribute("set-xml-id")
                if directive is not None:
                    self.set_attribute(
                        result,
                        _XML + "id",
                        directive.string_value or None,
                        "xml",
                        _Contribution(directive, chain),
                        budget,
                    )


_Work: TypeAlias = Iterator["_Work"]


class _Composer:
    def __init__(
        self,
        version: Version,
        resources: Mapping[str, bytes],
        reader: Reader | None,
        profile: PointerProfile,
        xml_policy: XmlParserPolicy | None,
        xml_limits: XmlLimits | None,
        budget: _Budget,
    ) -> None:
        self.version = version
        self.resources = resources
        self.reader = reader
        self.profile = profile
        self.xml_policy = xml_policy
        self.xml_limits = xml_limits
        self.budget = budget
        self.trace: list[IncludeAttempt] = []
        self.pending: list[int] = []
        self.active: set[tuple[str | XdmDocument, str | None]] = set()
        self.sites: set[tuple[str | XdmDocument, tuple[PathStep, ...]]] = set()

    def walk(
        self,
        nodes: tuple[XdmNode, ...],
        snapshot: _Snapshot,
        build: _Build,
        parent: _Frame,
        chain: _Chain,
        origins: Mapping[XdmNode, _Contribution] | None = None,
    ) -> Iterator[_Work]:
        for node in nodes:
            if origins is None:
                if node.name == _INCLUDE:
                    yield self.include(node, snapshot, build, parent, chain)
                    continue
                if node.name == _FALLBACK:
                    raise XIncludeError(
                        "misplaced-fallback",
                        "XInclude fallback must be inside include",
                        node.source_location(),
                    )
            frame = build.copy(node, parent, chain, self.budget, origins or {})
            if node.kind == NodeKind.ELEMENT:
                for owned in (*node.attributes, *node.namespace_nodes):
                    build.copy(owned, frame, chain, self.budget, origins or {})
                yield self.walk(node.children, snapshot, build, frame, chain, origins)

    def select(self, document: XdmDocument, pointer: str | None) -> Selection:
        if pointer is None:
            return Selection(document.children, "selected")
        try:
            return _select(
                document,
                pointer,
                profile=self.profile,
                limits=self.budget.limits.pointer,
                charge_shared=self.budget.charge,
            )
        except XPointerLimitError as exc:
            raise XIncludeAbort(
                "xpointer-limit",
                str(exc),
                budget=exc.budget,
                configured=exc.configured,
                observed=exc.observed,
            ) from exc

    def include(
        self,
        node: XdmNode,
        snapshot: _Snapshot,
        build: _Build,
        parent: _Frame,
        chain: _Chain,
    ) -> Iterator[_Work]:
        location = node.source_location()
        assert location is not None
        fallbacks = [child for child in node.children if child.name == _FALLBACK]
        href = _attr(node, "href")
        issues = _markup_issues(node, self.version, href, len(fallbacks))
        ancestor: XdmNode | None = node
        language = None
        while ancestor is not None and language is None:
            self.budget.charge(1)
            language = _attr(ancestor, _XML + "lang")
            ancestor = ancestor.parent
        site = IncludeSite(
            location,
            node.base_uri,
            language or None,
            href,
            _attr(node, "parse"),
            _attr(node, "xpointer"),
            _attr(node, "fragid"),
            _attr(node, "set-xml-id"),
            bool(fallbacks),
            (),
            issues,
        )
        index = len(self.trace)
        chain = (*chain, location)
        self.trace.append(IncludeAttempt(site, chain, "included"))
        self.pending.append(index)
        self.budget.consume("max_attempts", 1)
        self.budget.check("max_depth", len(chain))
        fatal = next((issue for issue in issues if issue != "ignored-1.1-attributes"), None)
        if fatal:
            raise XIncludeError(fatal, f"Invalid XInclude markup: {fatal}")
        reason = None
        request = None
        try:
            request = _request(
                href or "",
                node.base_uri,
                self.version,
                accept=_attr(node, "accept"),
                accept_language=_attr(node, "accept-language"),
            )
        except ResourceUnavailable:
            if href:
                reason = "resource-unavailable"
        mode = None
        try:
            mode = _parse_mode(self.version, site.parse)
        except ResourceUnavailable as exc:
            reason = str(exc)
        fragid = site.fragid if self.version == "1.1" else None
        pointer = site.xpointer
        if mode == "text" and (
            pointer is not None or (self.version == "1.1" and site.set_xml_id is not None)
        ):
            raise XIncludeError(
                "invalid-text-selector", "xpointer and set-xml-id are not allowed on text"
            )
        if mode == "xml" and fragid is not None:
            if pointer is not None and pointer != fragid:
                self.trace[index] = replace(self.trace[index], warnings=("selector-conflict",))
            if pointer is None:
                pointer = fragid
        if href is None and pointer is None and fragid is None:
            raise XIncludeError("missing-href", "XInclude requires href or a selector")
        source_identity = snapshot.identity or snapshot.document
        source_key = (source_identity, location.path)
        if source_key in self.sites:
            raise XIncludeError("inclusion-loop", "XInclude revisits an active instruction")
        self.sites.add(source_key)
        resource = None
        if href and reason is None:
            assert request is not None
            try:
                self.trace[index] = replace(self.trace[index], resource_uri=request.uri)
                resource = _acquire(
                    request,
                    resources=self.resources,
                    reader=self.reader,
                    budget=self.budget,
                )
                self.trace[index] = replace(
                    self.trace[index],
                    resource_uri=resource.uri,
                    resource_identity=resource.identity,
                )
            except ResourceUnavailable:
                reason = "resource-unavailable"
        if reason is None and mode == "text":
            if resource is None:
                if snapshot.content is None:
                    reason = "original-bytes-unavailable"
                else:
                    resource = _Resource(
                        snapshot.identity or "", snapshot.identity or "", snapshot.content
                    )
            if resource is not None:
                try:
                    selection_text = _decode_text(
                        resource,
                        version=self.version,
                        encoding=_attr(node, "encoding"),
                        fragid=fragid,
                        budget=self.budget,
                    )
                except ResourceUnavailable as exc:
                    reason = str(exc)
                else:
                    self.trace[index] = replace(self.trace[index], warnings=selection_text.warnings)
                    build.append_text(node, parent, selection_text, chain, self.budget)
        elif reason is None:
            identity = resource.identity if resource is not None else source_identity
            acquired = resource is not None and identity != source_identity
            if not acquired and pointer is None:
                raise XIncludeError(
                    "inclusion-loop", "XInclude cannot include its own whole document"
                )
            key = (identity, pointer)
            if key in self.active:
                raise XIncludeError(
                    "inclusion-loop", "XInclude revisits an active resource and pointer"
                )
            self.active.add(key)
            selected_snapshot = snapshot
            selected_document = snapshot.document
            origins = None
            if acquired:
                assert resource is not None
                captured = _capture(
                    Source(resource.content, uri=resource.uri),
                    xml_policy=self.xml_policy,
                    xml_limits=self.xml_limits,
                    budget=self.budget,
                    acquired=True,
                )
                selected_snapshot = replace(captured, identity=resource.identity)
                temporary = _Build(selected_snapshot)
                yield self.walk(
                    selected_snapshot.document.children,
                    selected_snapshot,
                    temporary,
                    temporary.root,
                    chain,
                )
                temporary.finish(self.budget)
                selected_document = temporary.document
                origins = temporary.origins
            selection = self.select(selected_document, pointer)
            self.trace[index] = replace(self.trace[index], parts=selection.parts)
            if selection.status == "selected":
                start = len(parent.node._children)
                for selected in selection.nodes:
                    if selected.kind in (NodeKind.ATTRIBUTE, NodeKind.NAMESPACE):
                        raise XIncludeError(
                            "invalid-selected-node",
                            "XInclude cannot insert an attribute or namespace node",
                        )
                    selected_nodes = (
                        selected.children if selected.kind == NodeKind.DOCUMENT else (selected,)
                    )
                    yield self.walk(
                        selected_nodes, selected_snapshot, build, parent, chain, origins
                    )
                build.fixup(
                    parent.node._children[start:],
                    node,
                    chain,
                    self.budget,
                    copy_attributes=self.version == "1.1",
                )
            else:
                reason = "invalid-pointer" if selection.status == "invalid" else "pointer-no-target"
            self.active.remove(key)
        if reason is not None:
            if not fallbacks:
                raise XIncludeError(reason, f"XInclude {reason} and no fallback was supplied")
            self.trace[index] = replace(self.trace[index], outcome="fallback", reason=reason)
            start = len(parent.node._children)
            yield self.walk(fallbacks[0].children, snapshot, build, parent, chain)
            build.fixup(
                parent.node._children[start:],
                node,
                chain,
                self.budget,
                copy_attributes=False,
            )
        self.sites.remove(source_key)
        self.pending.pop()

    def run(self, snapshot: _Snapshot) -> Composition:
        build = _Build(snapshot)
        stack = [iter(self.walk(snapshot.document.children, snapshot, build, build.root, ()))]
        try:
            while stack:
                work = next(stack[-1], None)
                if work is None:
                    stack.pop()
                else:
                    stack.append(iter(work))
            build.finish(self.budget)
            serialized = _serialize(build.document, self.budget)
        except XIncludeError as exc:
            if self.pending:
                exc.site = exc.site or self.trace[self.pending[-1]].site.location
                for index in self.pending:
                    self.trace[index] = replace(
                        self.trace[index],
                        outcome="aborted" if isinstance(exc, XIncludeAbort) else "fatal",
                        reason=exc.code,
                    )
            exc.trace = tuple(self.trace)
            raise
        return Composition(build.document, tuple(self.trace), build.origins, serialized)


def compose(
    source: XmlSource,
    *,
    version: Version,
    resources: Mapping[str, bytes] | None = None,
    reader: Reader | None = None,
    profile: PointerProfile = "xpath",
    xml_policy: XmlParserPolicy | None = None,
    xml_limits: XmlLimits | None = None,
    limits: XIncludeLimits | None = None,
) -> Composition:
    """Compose supplied XML using only explicitly available resources.

    Resource errors may activate fallback; fatal errors and host limits
    raise :class:`XIncludeError` and :class:`XIncludeAbort` respectively.
    """
    if version not in ("1.0", "1.1"):
        raise ValueError(f"unknown XInclude version: {version!r}")
    if profile not in ("standard", "xpath"):
        raise ValueError(f"unknown pointer profile: {profile!r}")
    budget = _Budget(limits)
    snapshot = _capture(source, xml_policy=xml_policy, xml_limits=xml_limits, budget=budget)
    return _Composer(version, resources or {}, reader, profile, xml_policy, xml_limits, budget).run(
        snapshot
    )
