"""ID evidence usable by all XPointer schemes."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode

_XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
_XML_SPACE = re.compile(r"[ \t\r\n]+")


@dataclass(frozen=True, slots=True)
class IdEvidence:
    """An ID assigned to a particular element occurrence in one snapshot."""

    value: str
    element: XdmNode
    source: Literal["xml-id", "dtd", "schema", "external"]
    declared_at: XdmNode | None = None


class _IdIndex:
    def __init__(
        self, document: XdmDocument, ids: Iterable[IdEvidence], charge: Callable[[int], None]
    ) -> None:
        self._document = document
        self._charge = charge
        self._entries: dict[str, list[IdEvidence]] = {}
        self._indexed = False
        for entry in ids:
            charge(len(entry.value) + 1)
            if (
                entry.element.document is not document
                or entry.element.kind is not NodeKind.ELEMENT
                or (entry.declared_at is not None and entry.declared_at.document is not document)
            ):
                raise ValueError("ID evidence belongs to a different snapshot or is not an element")
            if entry.source != "external":
                raise ValueError("caller-supplied ID evidence must be external")
            self._add(entry)

    def _add(self, entry: IdEvidence) -> None:
        self._entries.setdefault(entry.value, []).append(entry)

    def _scan(self) -> None:
        stack = [iter(self._document.children)]
        while stack:
            node = next(stack[-1], None)
            if node is None:
                stack.pop()
                continue
            self._charge(1)
            if node.kind is not NodeKind.ELEMENT:
                continue
            stack.append(iter(node.children))
            for attribute in node.attributes:
                self._charge(1)
                if attribute.name == _XML_ID:
                    self._record(attribute, node, "xml-id")
                elif attribute.annotation.id_kind == "ID":
                    source: Literal["dtd", "schema"] = (
                        "dtd" if attribute.annotation.validity == "not-validated" else "schema"
                    )
                    self._record(attribute, node, source)
            if node.annotation.id_kind == "ID" and node.parent is not self._document:
                assert node.parent is not None
                self._record(node, node.parent, "schema")
        for entries in self._entries.values():
            self._charge(len(entries) * len(entries).bit_length())
            entries.sort(key=lambda entry: entry.element.document_order)
        self._indexed = True

    def _record(
        self, declaring: XdmNode, element: XdmNode, source: Literal["xml-id", "dtd", "schema"]
    ) -> None:
        self._charge(1)
        value = declaring.string_value
        self._charge(len(value))
        self._add(IdEvidence(_XML_SPACE.sub(" ", value).strip(" "), element, source, declaring))

    def matching(self, value: str) -> tuple[IdEvidence, ...]:
        if not self._indexed:
            self._scan()
        entries = self._entries.get(value, ())
        self._charge(len(entries))
        return tuple(entries)
