"""Read original XML 1.0 DTD declaration events through Expat."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import Literal
from xml.parsers import expat
from xml.parsers.expat import model

from ..locations import IssueLocation
from ..pipeline.errors import CapabilityUnavailable
from ..resource_policy import (
    MEMORY_SOURCE,
    ResourceData,
    ResourcePolicy,
    ResourcePolicyError,
    is_root_read_source,
    policy_compilation,
    source_identifier,
)
from ..resource_refs import resolve_reference
from ..validation import ValidationReport
from .errors import DTDIncompleteError, DTDSyntaxError
from .limits import DTDLimits, _Budget, new_dtd_report
from .model import (
    AttributeDeclaration,
    ContentKind,
    ContentModel,
    ContentOccurrence,
    DeclarationSet,
    DefaultKind,
    DTDDeclaration,
    DTDDependency,
    DTDReference,
    DTDSource,
    ElementDeclaration,
    EntityDeclaration,
    EntityForm,
    EntityKind,
    NotationDeclaration,
)
from .names import _Names
from .resources import DTDInput, DTDResolver, _DTDResources, canonical_uri

__all__ = ["DTDReadResult", "DTDReader"]

_KINDS: dict[int, ContentKind] = {
    model.XML_CTYPE_EMPTY: "empty",
    model.XML_CTYPE_ANY: "any",
    model.XML_CTYPE_MIXED: "mixed",
    model.XML_CTYPE_NAME: "name",
    model.XML_CTYPE_SEQ: "sequence",
    model.XML_CTYPE_CHOICE: "choice",
}
_OCCURRENCES: dict[int, ContentOccurrence] = {
    model.XML_CQUANT_NONE: "one",
    model.XML_CQUANT_OPT: "optional",
    model.XML_CQUANT_REP: "zero-or-more",
    model.XML_CQUANT_PLUS: "one-or-more",
}
_Particle = tuple[int, int, str | None, tuple["_Particle", ...]]


@cache
def _has_dtd_support() -> bool:
    if "XML_DTD" not in dict(expat.features):
        return False
    parser = expat.ParserCreate()
    declarations: list[str] = []
    parser.ElementDeclHandler = lambda name, _: declarations.append(name)
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_ALWAYS)
    parser.UseForeignDTD(True)

    def external(
        context: str | None, _base: str | None, _system_id: str | None, _public_id: str | None
    ) -> int:
        child = parser.ExternalEntityParserCreate(context)
        return child.Parse(b"<!ENTITY % decl '<!ELEMENT probe EMPTY>'>%decl;", True)

    parser.ExternalEntityRefHandler = external
    try:
        parser.Parse(b"<probe/>", True)
    except expat.ExpatError:
        return False
    return declarations == ["probe"]


@dataclass(frozen=True, slots=True)
class DTDReadResult:
    """The declarations, dependency edges and findings from a complete read."""

    declarations: DeclarationSet
    dependencies: tuple[DTDDependency, ...]
    report: ValidationReport
    _stream_root: ResourceData | None = field(default=None, repr=False)


class DTDReader:
    """Read an external subset without parsing an instance document.

    The resolver may select alternate identifiers but never grants permission
    to read them. Without a policy, reads are local files and caller streams.
    A failed read or incomplete declaration stream produces no partial result.
    """

    def __init__(
        self,
        resource_policy: ResourcePolicy | None = None,
        *,
        uri_resolver: DTDResolver | None = None,
        limits: DTDLimits | None = None,
    ) -> None:
        self.resource_policy = resource_policy
        self.uri_resolver = uri_resolver
        self.limits = limits if limits is not None else DTDLimits()

    def resolve_authored(
        self, public_id: str | None, system_id: str | None, *, base_uri: str | None
    ) -> str | None:
        """Return the authored subset's mapped canonical identity, without reading it."""
        base = base_uri or MEMORY_SOURCE
        resources = _DTDResources(
            self.resource_policy, self.uri_resolver, _Budget(self.limits, "grammar")
        )
        target = resources.mapping(public_id, system_id, base) or system_id
        if target is None:
            return None
        return canonical_uri(resolve_reference(target, base=base, resolve_symlinks=False))

    def require_support(self) -> None:
        """Reject an Expat build without working DTD callbacks."""
        if not _has_dtd_support():
            raise CapabilityUnavailable(
                "dtd-expat-unavailable",
                "The Python Expat runtime cannot read DTD declarations",
            )

    def read_external(self, source: DTDInput, *, base_uri: str | None = None) -> DTDReadResult:
        """Read *source* and its external parameter-entity closure.

        :raises DTDSyntaxError: A resource contains malformed DTD markup.
        :raises DTDIncompleteError: A required resource or declaration was unavailable.
        """
        self.require_support()
        state = _ReaderRun(self, _Budget(self.limits, "grammar"))
        return state.read(source, base_uri)


def _text_declaration(version: str | None, encoding: str | None, standalone: int) -> None:
    if version == "1.1":
        raise DTDSyntaxError("An XML 1.0 document cannot include an XML 1.1 entity")


class _ReaderRun:
    def __init__(
        self, reader: DTDReader, budget: _Budget, *, forbid_entities: bool = False
    ) -> None:
        self.budget = budget
        self.resources = _DTDResources(reader.resource_policy, reader.uri_resolver, budget)
        self.events: list[DTDDeclaration] = []
        self.active: set[str] = set()
        self.forbid_entities = forbid_entities
        self.split_declaration: IssueLocation | None = None
        self.parameters: dict[str, str] = {}
        self.character_references: set[str] = set()
        self.undeclared: dict[str, IssueLocation] = {}
        self.names = _Names()

    def check_nesting(self, report: ValidationReport) -> None:
        for name, location in self.undeclared.items():
            report.add_error(
                f"Undeclared entity {name!r}", code="dtd-undeclared-entity", location=location
            )
        if self.split_declaration is not None:
            report.add_error(
                "A declaration crosses a parameter entity boundary",
                code="dtd-declaration-pe-nesting",
                location=self.split_declaration,
            )

    def read(self, source: DTDInput, base_uri: str | None) -> DTDReadResult:
        parent = expat.ParserCreate()
        parent.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_ALWAYS)
        parent.UseForeignDTD(True)
        stream_root: ResourceData | None = None

        def external(
            context: str | None, _base: str | None, _system_id: str | None, _public_id: str | None
        ) -> int:
            nonlocal stream_root
            reference = DTDReference(
                "external-subset", source_identifier(source), base_uri=base_uri
            )
            data = self.resources.read(source, reference)
            if not is_root_read_source(source):
                stream_root = data
            return self.parse(parent.ExternalEntityParserCreate(context), data, 0)

        parent.ExternalEntityRefHandler = external
        with policy_compilation(self.resources.policy, root_read=is_root_read_source(source)):
            parent.Parse(b"<dtd-reader/>", True)
        dependencies = tuple(self.resources.dependencies)
        report = new_dtd_report(self.budget.limits)
        report.phase = "schema"
        self.check_nesting(report)
        return DTDReadResult(
            DeclarationSet(tuple(self.events), dependencies), dependencies, report, stream_root
        )

    def parse(self, parser: expat.XMLParserType, data: ResourceData, depth: int) -> int:
        name = data.source_id
        identity = canonical_uri(name)
        if identity in self.active:
            raise DTDIncompleteError(f"DTD resource cycle at {name}", code="dtd-resource-cycle")
        self.active.add(identity)
        try:
            parser.SetBase(name)
            parser.XmlDeclHandler = _text_declaration
            self.configure(parser, data, depth)
            return parser.Parse(self.names.prepare(data.content), True)
        except expat.ExpatError as exc:
            if exc.code == expat.errors.codes[expat.errors.XML_ERROR_INCOMPLETE_PE] and re.compile(
                rb"%[^;]+;\s*%"
            ).match(data.content, parser.ErrorByteIndex):
                self.split_declaration = IssueLocation(name, ())
                return 1
            raise DTDSyntaxError(
                f"{name}:{exc.lineno}:{exc.offset + 1}: {exc}",
                location=IssueLocation(name, ()),
            ) from exc
        finally:
            self.active.remove(identity)

    def configure(
        self,
        parser: expat.XMLParserType,
        data: ResourceData,
        depth: int,
        *,
        subset: Literal["internal", "external"] = "external",
    ) -> Callable[[str | None, str | None, str | None, str | None], int]:
        name = data.source_id
        last_offset = last_column = 0

        def origin() -> DTDSource:
            nonlocal last_offset, last_column
            self.budget.consume("max_declarations")
            offset = parser.CurrentByteIndex
            column = parser.CurrentColumnNumber + 1
            if self.names.original:
                # Name aliases preserve byte offsets but can change the
                # number of code points. Count each original span once.
                span = data.content[last_offset:offset]
                newline = max(span.rfind(b"\r"), span.rfind(b"\n"))
                column = (
                    (last_column if newline < 0 else 0)
                    + len(span[newline + 1 :].decode("utf-8", "replace"))
                    + 1
                )
                last_offset, last_column = offset, column - 1
            return DTDSource(
                canonical_uri(name),
                subset,
                IssueLocation(name, ()),
                parser.CurrentByteIndex,
                parser.CurrentLineNumber,
                column,
                subset == "internal"
                and data.content.startswith((b"%", b"\0%"), parser.CurrentByteIndex),
            )

        def external(
            context: str | None, base: str | None, system_id: str | None, public_id: str | None
        ) -> int:
            assert system_id is not None
            self.budget.observe("max_entity_depth", depth + 1)
            self.budget.consume("max_entity_expansions")
            reference = DTDReference(
                "parameter", system_id, public_id, base, IssueLocation(name, ())
            )
            target = self.resources.mapping(public_id, system_id, base or name) or system_id
            data = self.resources.read(target, reference)
            return self.parse(parser.ExternalEntityParserCreate(context), data, depth + 1)

        def skipped(entity_name: str, _parameter: int) -> None:
            if not _parameter:
                self.undeclared[entity_name] = IssueLocation(name, ())
                return
            raise DTDIncompleteError(
                f"Required entity {entity_name!r} was skipped",
                location=IssueLocation(name, ()),
            )

        def check_close() -> None:
            # Expat emits the model at its final particle. A PE supplying
            # the closing '>' alone can escape XML_ERROR_INCOMPLETE_PE.
            closing = re.compile(rb"(?:\)[*+?]?|EMPTY|ANY)?\s*%([^;]+);").match(
                data.content, parser.CurrentByteIndex
            )
            if closing:
                value = self.parameters.get(closing[1].decode("utf-8", "replace"), "")
                if ">" in value and "<" not in value:
                    self.split_declaration = IssueLocation(name, ())

        def conditional(token: str) -> None:
            if token == "[" and data.content.startswith(b"%", parser.CurrentByteIndex):
                self.split_declaration = IssueLocation(name, ())

        def element(element_name: str, particle: _Particle) -> None:
            source = origin()
            check_close()
            self.events.append(
                ElementDeclaration(
                    self.names.restore(element_name), self.content_model(particle), source
                )
            )

        def attribute(
            element_name: str, attr_name: str, attr_type: str, default: str | None, required: int
        ) -> None:
            check_close()
            values: tuple[str, ...] = ()
            if "(" in attr_type:
                prefix, _, options = attr_type.partition("(")
                attr_type = prefix.strip() or "ENUMERATION"
                values = tuple(map(self.names.restore, options[:-1].split("|")))
            kind: DefaultKind
            if default is None:
                kind = "required" if required else "implied"
            else:
                kind = "fixed" if required else "default"
                self.budget.consume("max_expanded_characters", len(default))
            self.events.append(
                AttributeDeclaration(
                    self.names.restore(element_name),
                    self.names.restore(attr_name),
                    attr_type,
                    kind,
                    origin(),
                    values,
                    default,
                )
            )

        def entity(
            entity_name: str,
            parameter: int,
            value: str | None,
            _base: str | None,
            system_id: str | None,
            public_id: str | None,
            notation: str | None,
        ) -> None:
            if self.forbid_entities:
                raise ResourcePolicyError("XML entity declarations are forbidden")
            kind: EntityKind = "parameter" if parameter else "general"
            entity_name = self.names.restore(entity_name)
            if notation is not None:
                notation = self.names.restore(notation)
            form: EntityForm
            if value is not None:
                form = "internal"
                value = self.names.replacement_text(value)
                if parameter:
                    self.parameters.setdefault(entity_name, value)
                elif "&#" in value:
                    self.character_references.add(entity_name)
                self.budget.consume("max_expanded_characters", len(value))
            else:
                form = "external-parsed" if notation is None else "unparsed"
            self.events.append(
                EntityDeclaration(
                    entity_name, kind, form, origin(), value, system_id, public_id, notation
                )
            )

        def notation(
            notation_name: str, _base: str | None, system_id: str | None, public_id: str | None
        ) -> None:
            self.events.append(
                NotationDeclaration(
                    self.names.restore(notation_name), origin(), system_id, public_id
                )
            )

        parser.ExternalEntityRefHandler = external
        if subset == "external":
            parser.DefaultHandlerExpand = conditional
        parser.SkippedEntityHandler = skipped
        parser.ElementDeclHandler = element
        parser.AttlistDeclHandler = attribute
        parser.EntityDeclHandler = entity
        parser.NotationDeclHandler = notation
        return external

    def content_model(self, particle: _Particle) -> ContentModel:
        stack = [(particle, 1, False)]
        results: list[ContentModel] = []
        while stack:
            node, depth, ready = stack.pop()
            kind, occurrence, name, children = node
            if not ready:
                self.budget.consume("max_content_model_nodes")
                self.budget.observe("max_content_model_depth", depth)
                stack.append((node, depth, True))
                stack.extend((child, depth + 1, False) for child in reversed(children))
                continue
            built: tuple[ContentModel, ...] = ()
            if children:
                built = tuple(results[-len(children) :])
                del results[-len(children) :]
            results.append(
                ContentModel(
                    _KINDS[kind],
                    _OCCURRENCES[occurrence],
                    self.names.restore(name) if name is not None else None,
                    built,
                )
            )
        return results[0]
