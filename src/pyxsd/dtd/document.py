"""Results of lexical XML processing with a DTD."""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import cached_property
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal

from .._lexical.xml_writer import serialize_lexical
from ..document import Document
from ..locations import ParseProvenance
from ..schemaless.tree import SchemalessElement
from ..xdm.errors import XdmInputError
from .limits import _DTDReport
from .model import DeclarationSet, DoctypeInfo, DTDAttributeValue
from .projection import project_lexical_root
from .resources import DTDInput

if TYPE_CHECKING:
    from ..extension_views import XmlView
    from ..operations import ExtensionInventory
    from ..schemaless.document import SchemalessDocument
    from ..xdm.nodes import XdmDocument
    from .schema import DTDSchema

__all__ = ["DTDDocument"]


class _LexicalDTDNode(SchemalessElement):
    __slots__ = ()
    _keep_non_element_tags = True


class DTDDocument(Document):
    """A lexical XML tree and the assessment of its effective declarations."""

    root: SchemalessElement

    def __init__(
        self,
        grammar: DTDSchema | None,
        root: SchemalessElement,
        source: DTDInput,
        report: _DTDReport,
        declarations: DeclarationSet,
        doctype: DoctypeInfo | None,
        provenance: ParseProvenance,
        attribute_values: tuple[DTDAttributeValue, ...],
    ) -> None:
        super().__init__(None, root, source, report, provenance=provenance)  # type: ignore[arg-type]
        self.grammar = grammar
        from .schema import DTDSchema

        self.mode: Literal["application-selected", "document-declared"] = (
            "document-declared" if grammar is None else "application-selected"
        )
        self.exclusions = DTDSchema.exclusions
        report.metadata.update(
            dtd_mode=self.mode, dtd_exclusions=self.exclusions, dtd_id_scope="document"
        )
        self._effective_declarations = declarations
        self.doctype = doctype
        self.attribute_values = attribute_values
        self._dtd_report = report

    @property
    def report(self) -> _DTDReport:
        """The report for this assessment, including DTD scope metadata."""
        return self._dtd_report

    @property
    def declarations(self) -> DeclarationSet:
        """The ordered and effective declarations for this document."""
        return self._effective_declarations

    @cached_property
    def schemaless(self) -> SchemalessDocument:
        """Project effective XML to expanded names, preserving the lexical tree.

        :raises CapabilityUnavailable: Namespace rules prevent projection.
        """
        return project_lexical_root(self.root)

    def to_xdm(self) -> XdmDocument:
        """Return the XDM projection of the effective XML."""
        if self.root.revision.dirty:
            raise XdmInputError("the lexical DTD tree changed; parse again for a coherent XDM view")
        return self.schemaless.to_xdm()

    def xpath(self, expr: str, *, namespaces: dict[str, str] | None = None) -> Any:
        return self.schemaless.xpath(expr, namespaces=namespaces)

    def find(self, path: str, *, namespaces: dict[str, str] | None = None) -> Any:
        return self.schemaless.find(path, namespaces=namespaces)

    def findall(self, path: str, *, namespaces: dict[str, str] | None = None) -> list[Any]:
        return self.schemaless.findall(path, namespaces=namespaces)

    def querySelector(
        self, selector: str, *, namespaces: Mapping[str | None, str] | None = None
    ) -> Any | None:
        return self.schemaless.querySelector(selector, namespaces=namespaces)

    def querySelectorAll(
        self, selector: str, *, namespaces: Mapping[str | None, str] | None = None
    ) -> list[Any]:
        return self.schemaless.querySelectorAll(selector, namespaces=namespaces)

    def view_at(self, address: str) -> XmlView:
        return self.schemaless.view_at(address)

    def methods_at(self, address: str) -> ExtensionInventory:
        return self.schemaless.methods_at(address)

    def to_string(self) -> str:
        """Serialize the lexical root without introducing formatting whitespace."""
        return serialize_lexical(self.root)

    def write(self, dest: str | Path | os.PathLike[str] | IO[str]) -> None:
        """Write the lexical root as UTF-8 or to a caller-owned text stream."""
        content = self.to_string()
        if isinstance(dest, (str, os.PathLike)):
            Path(dest).write_text(content, encoding="utf-8")
        else:
            dest.write(content)
            dest.flush()
