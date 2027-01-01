"""Lexical parsing and per-document DTD declaration composition."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import IO, TYPE_CHECKING
from xml.etree import ElementTree as ET
from xml.parsers import expat

from ..locations import IssueLocation, ParseProvenance
from ..pipeline.errors import CapabilityUnavailable
from ..resource_policy import (
    MEMORY_SOURCE,
    ResourceData,
    ResourcePolicy,
    ResourcePolicyError,
    classify_resource,
    is_root_read_source,
    policy_compilation,
    read_resource,
)
from ..resource_refs import require_local_reference, resolve_reference
from ..validation import ValidationReport
from ..xml_policy import XmlLimits, XmlParserPolicy, XmlTreeLimitError
from .automata import ContentAutomaton
from .document import DTDDocument, _LexicalDTDNode
from .errors import DTDIncompleteError, DTDInputError, DTDSyntaxError
from .grammar import validate_declarations
from .limits import DTDLimits, _Budget, new_dtd_report
from .model import DeclarationSet, DoctypeInfo, DTDDependency
from .reader import DTDReader, _ReaderRun
from .resources import DTDInput, DTDResolver

if TYPE_CHECKING:
    from .schema import DTDSchema


def _read_instance(
    source: DTDInput, state: _ReaderRun, limits: XmlLimits
) -> tuple[ResourceData, bool]:
    if isinstance(source, (str, os.PathLike)):
        if state.resources.policy is not None:
            data = read_resource(source, state.resources.policy, purpose="instance")
            state.budget.consume("max_expanded_bytes", len(data.content))
            _xml_limit("max_bytes", limits.max_bytes, len(data.content))
            return data, False
        path = require_local_reference(resolve_reference(source, base=None), purpose="instance")
        with Path(path).open("rb") as stream:
            content, _ = _capture_stream(stream, state.budget, limits)
        return ResourceData(path, content), False
    name = getattr(source, "name", None)
    identity = resolve_reference(name, base=None) if isinstance(name, str) else MEMORY_SOURCE
    content, is_text = _capture_stream(source, state.budget, limits)
    return ResourceData(identity, content), is_text


def _capture_stream(
    source: IO[str] | IO[bytes], budget: _Budget, limits: XmlLimits
) -> tuple[bytes, bool]:
    # Text streams are already decoded. The UTF-8 parser override ensures an
    # encoding declaration in the text cannot reinterpret the captured bytes.
    chunks: list[bytes] = []
    size = 0
    is_text = False
    while chunk := source.read(64 * 1024):
        is_text = isinstance(chunk, str)
        encoded = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
        size += len(encoded)
        _xml_limit("max_bytes", limits.max_bytes, size)
        budget.consume("max_expanded_bytes", len(encoded))
        chunks.append(encoded)
    return b"".join(chunks), is_text


def _xml_limit(name: str, limit: int | None, observed: int) -> None:
    if limit is not None and observed > limit:
        raise XmlTreeLimitError(f"the XML input exceeds {name}={limit}")


def _closure_key(
    dependencies: list[DTDDependency] | tuple[DTDDependency, ...],
) -> list[tuple[str, str]]:
    return [(edge.canonical_uri, edge.sha256) for edge in dependencies]


def parse_selected(
    grammar: DTDSchema,
    source: DTDInput,
    *,
    root: str | None,
    allow_external_subset_override: bool,
    resource_policy: ResourcePolicy | None,
    uri_resolver: DTDResolver | None,
    limits: DTDLimits | None,
    xml_policy: XmlParserPolicy | None,
    xml_limits: XmlLimits | None,
) -> DTDDocument:
    reader = DTDReader(
        resource_policy if resource_policy is not None else grammar._reader.resource_policy,
        uri_resolver=uri_resolver if uri_resolver is not None else grammar._reader.uri_resolver,
        limits=limits if limits is not None else grammar._reader.limits,
    )
    budget = _Budget(reader.limits, "instance")
    parser_policy = xml_policy if xml_policy is not None else XmlParserPolicy.default()
    state = _ReaderRun(reader, budget, forbid_entities=parser_policy.forbid_entities)
    tree_limits = xml_limits if xml_limits is not None else XmlLimits()
    with policy_compilation(reader.resource_policy, root_read=is_root_read_source(source)):
        data, is_text = _read_instance(source, state, tree_limits)
        instance = _SelectedInstance(
            grammar,
            reader,
            state,
            data,
            is_text,
            root,
            allow_external_subset_override,
            parser_policy,
            tree_limits,
        )
        return instance.parse(source)


class _SelectedInstance:
    def __init__(
        self,
        grammar: DTDSchema,
        reader: DTDReader,
        state: _ReaderRun,
        data: ResourceData,
        is_text: bool,
        root: str | None,
        allow_override: bool,
        policy: XmlParserPolicy,
        limits: XmlLimits,
    ) -> None:
        self.grammar = grammar
        self.reader = reader
        self.state = state
        self.data = data
        self.policy = policy
        self.limits = limits
        self.expected_root = root
        self.allow_override = allow_override
        self.overridden = False
        self.doctype: DoctypeInfo | None = None
        self.depth = 0
        self.elements = 0
        self.tree = ET.TreeBuilder(insert_comments=True, insert_pis=True)
        parser = expat.ParserCreate(encoding="UTF-8" if is_text else None)
        self.parser = parser
        parser.SetBase(data.source_id)
        self.parameter = state.configure(parser, data.source_id, 0, subset="internal")
        parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_ALWAYS)
        # Expat requires enabling this before parsing starts. All actual
        # resource selection is deferred to the gated external callback.
        parser.UseForeignDTD(True)
        parser.StartDoctypeDeclHandler = self.start_doctype
        parser.ExternalEntityRefHandler = self.external
        parser.XmlDeclHandler = self.xml_declaration
        parser.StartElementHandler = self.start
        parser.EndElementHandler = self.end
        parser.CharacterDataHandler = self.text
        parser.CommentHandler = self.tree.comment
        parser.ProcessingInstructionHandler = self.tree.pi

    def xml_declaration(self, version: str, _encoding: str | None, _standalone: int) -> None:
        if version != "1.0":
            raise CapabilityUnavailable(
                "dtd-xml-1-1-unsupported", f"DTD processing does not support XML {version}"
            )

    def start_doctype(
        self, name: str, system: str | None, public: str | None, internal: int
    ) -> None:
        if self.policy.forbid_dtd:
            raise ResourcePolicyError("XML DOCTYPE declarations are forbidden")
        location = IssueLocation(self.data.source_id, ())
        self.doctype = DoctypeInfo(name, system, public, bool(internal), location)
        if self.expected_root is not None and self.expected_root != name:
            raise DTDInputError(
                f"Selected root {self.expected_root!r} disagrees with DOCTYPE {name!r}",
                code="dtd-doctype-root-conflict",
                location=location,
            )
        self.expected_root = name
        if system is not None:
            authored = self.authored_identity(public, system)
            self.overridden = authored != self.grammar._root_identity
            if self.overridden and not self.allow_override:
                raise DTDInputError(
                    "The authored external subset differs from the selected DTD",
                    code="dtd-external-subset-conflict",
                    location=location,
                )

    def authored_identity(self, public: str | None, system: str) -> str | None:
        reference = classify_resource(system)
        if (
            self.data.source_id == MEMORY_SOURCE
            and reference.kind == "local"
            and not Path(system).is_absolute()
        ):
            # There is no base for an anonymous stream's relative SYSTEM ID.
            return self.reader.resolve_authored(public, None, base_uri=MEMORY_SOURCE)
        return self.reader.resolve_authored(public, system, base_uri=self.data.source_id)

    def external(
        self, context: str | None, base: str | None, system: str | None, public: str | None
    ) -> int:
        if self.policy.forbid_dtd:
            raise ResourcePolicyError("XML DTD processing is forbidden")
        if self.policy.forbid_external:
            raise ResourcePolicyError("XML external references are forbidden")
        if context is not None:
            raise DTDIncompleteError("External parsed general entities are unavailable")
        # External PEs and the external subset both have null Expat contexts.
        # Only a PE callback points at the '%' introducing its reference.
        offset = self.parser.CurrentByteIndex
        if self.data.content.startswith((b"%", b"\x00%"), offset):
            return self.parameter(context, base, system, public)
        if self.expected_root is None:
            raise DTDInputError("A root is required without a DOCTYPE", code="dtd-root-required")
        return self.selected_subset(context)

    def selected_subset(self, context: str | None) -> int:
        resources = self.state.resources
        root_dependency = self.grammar.dependencies[0]
        start = len(resources.dependencies)
        if self.grammar._stream_root is None:
            data = resources.read(root_dependency.source_id, root_dependency.reference)
        else:
            data = self.grammar._stream_root
            self.state.budget.consume("max_expanded_bytes", len(data.content))
            resources.dependencies.append(root_dependency)
        if _closure_key(resources.dependencies[start:]) != _closure_key((root_dependency,)):
            raise DTDIncompleteError("The selected DTD resource changed since compilation")
        child = self.parser.ExternalEntityParserCreate(context)
        result = self.state.parse(child, data, 0)
        if _closure_key(resources.dependencies[start:]) != _closure_key(self.grammar.dependencies):
            raise DTDIncompleteError("The selected DTD closure changed since compilation")
        return result

    def start(self, name: str, attributes: dict[str, str]) -> None:
        self.depth += 1
        self.elements += 1
        _xml_limit("max_depth", self.limits.max_depth, self.depth)
        _xml_limit("max_elements", self.limits.max_elements, self.elements)
        self.state.budget.consume("max_validation_steps")
        self.state.budget.consume(
            "max_expanded_characters", sum(len(value) for value in attributes.values())
        )
        self.tree.start(name, attributes)

    def end(self, name: str) -> None:
        self.tree.end(name)
        self.depth -= 1

    def text(self, value: str) -> None:
        self.state.budget.consume("max_expanded_characters", len(value))
        self.tree.data(value)

    def parse(self, source: DTDInput) -> DTDDocument:
        try:
            self.parser.Parse(self.data.content, True)
        except expat.ExpatError as exc:
            raise DTDSyntaxError(
                f"{self.data.source_id}:{exc.lineno}:{exc.offset + 1}: {exc}",
                location=IssueLocation(self.data.source_id, ()),
            ) from exc
        tree = self.tree.close()
        provenance = ParseProvenance(tree, self.data.source_id)
        location = provenance.source_location(tree)
        root = _LexicalDTDNode.from_etree(tree, source=location, base_uri=self.data.source_id)
        pending = [(tree, root)]
        while pending:
            original, bound = pending.pop()
            provenance.bind(original, bound)
            pending.extend(zip(original, bound._children_, strict=True))
        report = new_dtd_report(self.reader.limits)
        report.metadata = {
            "dtd_mode": "application-selected",
            "dtd_external_subset_override": self.overridden,
        }
        dependencies = tuple(self.state.resources.dependencies)
        automata: Mapping[str, ContentAutomaton] = self.grammar._automata
        if self.doctype is not None and self.doctype.has_internal_subset:
            composed: dict[str, ContentAutomaton] = {}
            declarations = validate_declarations(
                tuple(self.state.events),
                report=report,
                budget=self.state.budget,
                dependencies=dependencies,
                automata=composed,
            )
            automata = composed
        else:
            declarations = DeclarationSet(self.grammar.declarations.events, dependencies)
        if tree.tag != self.expected_root:
            report.add_error(
                f"Expected root {self.expected_root!r}, found {tree.tag!r}",
                code="dtd-root-mismatch",
                location=location,
            )
        self.validate_content(tree, provenance, declarations, automata, report)
        return DTDDocument(
            self.grammar, root, source, report, declarations, self.doctype, provenance
        )

    def validate_content(
        self,
        tree: ET.Element,
        provenance: ParseProvenance,
        declarations: DeclarationSet,
        automata: Mapping[str, ContentAutomaton],
        report: ValidationReport,
    ) -> None:
        for element in tree.iter():
            if not isinstance(element.tag, str):
                continue
            name = element.tag
            location = provenance.source_location(element)
            declaration = declarations.elements.get(name)
            if declaration is None:
                report.add_error(
                    f"Undeclared element {name!r}", code="dtd-undeclared-element", location=location
                )
                continue
            automaton = automata.get(name)
            if automaton is None:
                continue  # The grammar diagnostic already describes the invalid model.
            kind = declaration.content.kind
            child_names = (child.tag for child in element if isinstance(child.tag, str))
            text = (element.text, *(child.tail for child in element))
            invalid_text = (
                bool(len(element)) or any(text)
                if kind == "empty"
                else kind not in {"mixed", "any"}
                and any(chunk and chunk.strip(" \t\r\n") for chunk in text)
            )
            if invalid_text or not automaton.accepts(child_names, budget=self.state.budget):
                report.add_error(
                    f"Content of {name!r} does not match its declaration",
                    code="dtd-element-content",
                    location=location,
                )
