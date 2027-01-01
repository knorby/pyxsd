"""Results of lexical XML processing with a DTD."""

from __future__ import annotations

import os
from pathlib import Path
from typing import IO, TYPE_CHECKING, Literal

from .._lexical.xml_writer import serialize_lexical
from ..document import Document
from ..locations import ParseProvenance
from ..schemaless.tree import SchemalessElement
from .limits import _DTDReport
from .model import DeclarationSet, DoctypeInfo, DTDAttributeValue
from .resources import DTDInput

if TYPE_CHECKING:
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
        grammar: DTDSchema,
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
        self.mode: Literal["application-selected", "document-declared"] = "application-selected"
        self.exclusions = grammar.exclusions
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
