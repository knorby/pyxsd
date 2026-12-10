"""Internal temporary-XDM construction for NVDL candidates.

:class:`CandidateXdmFactory` wraps the existing XSLT
``ResultBuilder.temporary()`` construction machinery behind NVDL-internal
operations.  It is not a second tree model: every element, attribute, text,
and namespace node it creates is an ordinary
:class:`~pyxsd.xdm.nodes.XdmNode` in one temporary document, built with the
builder's element/attribute/text/finalize operations and with namespace
scopes supplied through the builder's namespace handling.

The factory additionally records, for every node it creates, the tuple of
original node IDs the node was copied from (empty for synthesized nodes),
the section the node belongs to, and its originating
``(section_id, action_id)`` pair.  The document node and namespace nodes
the builder synthesizes carry no origin.  Adjacent text appended through the
builder merges into one node, whose source tuple therefore grows by
concatenation, matching clause 7.5's text-merging rule.  Namespace
snapshots handed to :meth:`CandidateXdmFactory.open_element` may include
the implicit ``xml`` binding; it is stripped before construction because
the builder always supplies the implicit binding itself, which preserves
every other in-scope binding for QName-valued content.

Builder failures (which carry XSLT dynamic-error types) are translated to
:class:`~pyxsd.nvdl.NvdlScriptError` with code
``nvdl-candidate-construction`` so XSLT result-tree errors never surface
as public NVDL values.  A factory builds exactly one candidate root and
must be finalized once its element stack is empty; it holds no state
between candidates.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import MappingProxyType

from pyxsd.exceptions import PyXSDError
from pyxsd.nvdl.errors import NvdlScriptError
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xslt.runtime.builder import ResultBuilder

__all__ = ["CandidateXdmFactory"]


class CandidateXdmFactory:
    """Build one temporary candidate document with source provenance."""

    __slots__ = (
        "_builder",
        "_finalized",
        "_node_sections",
        "_origin_map",
        "_root",
        "_source_map",
        "_stack",
    )

    def __init__(self) -> None:
        self._builder = ResultBuilder.temporary()
        self._stack: list[XdmNode] = []
        self._root: XdmNode | None = None
        self._finalized = False
        self._source_map: dict[int, tuple[int, ...]] = {self._builder.root.node_id: ()}
        self._node_sections: dict[int, str] = {}
        self._origin_map: dict[int, tuple[str, str]] = {}

    @property
    def root_element(self) -> XdmNode | None:
        """The candidate root element opened so far, when one exists."""
        return self._root

    @property
    def source_map(self) -> Mapping[int, tuple[int, ...]]:
        """A read-only snapshot of candidate node ID to original node IDs."""
        return MappingProxyType(dict(self._source_map))

    @property
    def node_sections(self) -> Mapping[int, str]:
        """A read-only snapshot of candidate node ID to its section ID."""
        return MappingProxyType(dict(self._node_sections))

    @property
    def origin_map(self) -> Mapping[int, tuple[str, str]]:
        """A read-only snapshot of candidate node ID to originating section/action.

        Only element, text, and attribute nodes carry origins; the
        document node and builder-synthesized namespace nodes do not.
        """
        return MappingProxyType(dict(self._origin_map))

    def _ensure_active(self) -> None:
        if self._finalized:
            raise NvdlScriptError(
                "candidate construction is already finalized",
                code="nvdl-candidate-construction",
            )

    @contextmanager
    def _construction(self) -> Iterator[None]:
        try:
            yield
        except PyXSDError as error:
            raise NvdlScriptError(
                str(error),
                code="nvdl-candidate-construction",
            ) from None

    def _record(
        self, node: XdmNode, source_ids: tuple[int, ...], origin: tuple[str, str] | None
    ) -> None:
        self._source_map[node.node_id] = tuple(source_ids)
        if origin is not None:
            self._node_sections[node.node_id] = origin[0]
            self._origin_map[node.node_id] = origin

    def open_element(
        self,
        name: str,
        *,
        namespaces: Mapping[str, str] = MappingProxyType({}),
        prefix: str = "",
        source_ids: tuple[int, ...] = (),
        origin: tuple[str, str] | None = None,
    ) -> XdmNode:
        """Open one element under the current parent and return it.

        ``namespaces`` is the element's in-scope binding snapshot; an
        ``xml`` entry is dropped because the construction machinery
        supplies that implicit binding itself.  ``prefix`` is the
        element's lexical prefix, preserved when supplied.
        """
        self._ensure_active()
        if not self._stack and self._root is not None:
            raise NvdlScriptError(
                "candidate already has a single candidate root",
                code="nvdl-candidate-construction",
            )
        scope = {
            bound_prefix: uri for bound_prefix, uri in namespaces.items() if bound_prefix != "xml"
        }
        with self._construction():
            node = self._builder.element(
                name,
                namespaces=scope,
                prefix=prefix or None,
                force_prefix=bool(prefix),
                inherit_namespaces=False,
            )
        self._stack.append(node)
        if self._root is None:
            self._root = node
        self._record(node, source_ids, origin)
        for namespace_node in node.namespace_nodes:
            self._record(namespace_node, (), None)
        return node

    def close_element(self) -> XdmNode:
        """Close the innermost open element and return it."""
        self._ensure_active()
        if not self._stack:
            raise NvdlScriptError(
                "no candidate element construction is open",
                code="nvdl-candidate-construction",
            )
        with self._construction():
            node = self._builder.end_element()
        self._stack.pop()
        return node

    def add_attribute(
        self,
        name: str,
        value: str,
        *,
        prefix: str = "",
        source_ids: tuple[int, ...] = (),
        origin: tuple[str, str] | None = None,
    ) -> XdmNode:
        """Add one attribute to the innermost open element."""
        self._ensure_active()
        if not self._stack:
            raise NvdlScriptError(
                "an attribute requires an open candidate element",
                code="nvdl-candidate-construction",
            )
        with self._construction():
            node = self._builder.attribute(name, value, prefix=prefix)
        self._record(node, source_ids, origin)
        return node

    def add_text(
        self,
        value: str,
        *,
        source_ids: tuple[int, ...] = (),
        origin: tuple[str, str] | None = None,
    ) -> XdmNode | None:
        """Append text to the innermost open element.

        Adjacent text merges into the previous text node (clause 7.5), in
        which case that node's source tuple is extended and it keeps the
        first text's origin.  Empty text creates no node and returns
        ``None``.
        """
        self._ensure_active()
        if not self._stack:
            raise NvdlScriptError(
                "text requires an open candidate element",
                code="nvdl-candidate-construction",
            )
        with self._construction():
            node = self._builder.text(value)
        if node is None:
            return None
        if node.node_id in self._source_map:
            self._source_map[node.node_id] = self._source_map[node.node_id] + tuple(source_ids)
        else:
            self._record(node, source_ids, origin)
        return node

    def finalize(self) -> XdmDocument:
        """Finalize the candidate document and return its document node."""
        self._ensure_active()
        if self._stack:
            raise NvdlScriptError(
                "candidate element construction is unclosed",
                code="nvdl-candidate-construction",
            )
        with self._construction():
            document = self._builder.to_tree()
        self._finalized = True
        return document
