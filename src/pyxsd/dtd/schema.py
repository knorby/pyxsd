"""Compile an external DTD into a reusable grammar."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock
from types import MappingProxyType
from typing import ClassVar

from ..resource_policy import ResourceData, ResourcePolicy
from ..validation import ValidationReport, require_valid_report
from ..xml_policy import XmlLimits, XmlParserPolicy
from .automata import ContentAutomaton
from .document import DTDDocument
from .grammar import validate_declarations
from .limits import DTDLimits, _Budget
from .model import DeclarationSet
from .reader import DTDReader
from .resources import DTDInput, DTDResolver

__all__ = ["DTDSchema"]

_EXCLUSIONS = ("proper-group-pe-nesting",)


@dataclass(frozen=True, slots=True)
class DTDSchema:
    """A reusable grammar whose names and declaration order are lexical.

    The read-only declaration indexes use the first effective declaration.
    The ``report`` describes semantic grammar findings; use
    :meth:`require_valid` to reject those findings.
    """

    exclusions: ClassVar[tuple[str, ...]] = _EXCLUSIONS
    declarations: DeclarationSet
    report: ValidationReport
    _reader: DTDReader = field(repr=False)
    _automata: MappingProxyType[str, ContentAutomaton] = field(repr=False)
    _root_identity: str = field(repr=False)
    _stream_root: ResourceData | None = field(repr=False)
    _guard: Lock = field(default_factory=Lock, repr=False, compare=False)

    @classmethod
    def compile(
        cls,
        source: DTDInput,
        *,
        resource_policy: ResourcePolicy | None = None,
        uri_resolver: DTDResolver | None = None,
        limits: DTDLimits | None = None,
    ) -> DTDSchema:
        """Compile the selected external subset and its parameter entities.

        :raises pyxsd.dtd.errors.DTDSyntaxError: The grammar is malformed.
        :raises pyxsd.dtd.errors.DTDIncompleteError: Required declarations are unavailable.
        """
        reader = DTDReader(resource_policy, uri_resolver=uri_resolver, limits=limits)
        result = reader.read_external(source)
        automata: dict[str, ContentAutomaton] = {}
        declarations = validate_declarations(
            result.declarations.events,
            report=result.report,
            budget=_Budget(reader.limits, "grammar"),
            automata=automata,
            dependencies=result.dependencies,
        )
        return cls(
            declarations,
            result.report,
            reader,
            MappingProxyType(automata),
            result.dependencies[0].canonical_uri,
            result._stream_root,
        )

    @property
    def elements(self):
        """Element declarations indexed by lexical name."""
        return self.declarations.elements

    @property
    def attributes(self):
        """Attribute declarations indexed by lexical element and attribute names."""
        return self.declarations.attributes

    @property
    def entities(self):
        """Entity declarations indexed by entity kind and name."""
        return self.declarations.entities

    @property
    def notations(self):
        """Notation declarations indexed by name."""
        return self.declarations.notations

    @property
    def dependencies(self):
        """Ordered authorized external-subset and parameter-entity reads."""
        return self.declarations.dependencies

    def require_valid(self) -> None:
        """Raise :class:`~pyxsd.exceptions.ValidationError` on grammar errors."""
        require_valid_report(self.report)

    def parse(
        self,
        source: DTDInput,
        *,
        root: str | None = None,
        allow_external_subset_override: bool = False,
        resource_policy: ResourcePolicy | None = None,
        uri_resolver: DTDResolver | None = None,
        limits: DTDLimits | None = None,
        xml_policy: XmlParserPolicy | None = None,
        xml_limits: XmlLimits | None = None,
    ) -> DTDDocument:
        """Assess an XML document against this selected grammar.

        Supply the lexical *root* name when the document has no DOCTYPE.
        An authored external identifier must resolve to this grammar unless
        the explicit override is enabled. Each parse gets a fresh overlay.
        The same schema cannot be parsed concurrently or reentrantly.
        """
        from .instance import parse_instance

        self.require_valid()
        if not self._guard.acquire(blocking=False):
            raise RuntimeError("this DTDSchema is already parsing a document")
        try:
            return parse_instance(
                self,
                source,
                root=root,
                allow_external_subset_override=allow_external_subset_override,
                resource_policy=resource_policy,
                uri_resolver=uri_resolver,
                limits=limits,
                xml_policy=xml_policy,
                xml_limits=xml_limits,
            )
        finally:
            self._guard.release()
