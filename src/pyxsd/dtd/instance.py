"""Lexical parsing and per-document DTD declaration composition."""

from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import IO, TYPE_CHECKING
from xml.etree import ElementTree as ET
from xml.parsers import expat

from ..locations import ConstraintInfo, IssueLocation, ParseProvenance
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
from .grammar import _valid_attribute_value, validate_declarations
from .limits import DTDLimits, _Budget, new_dtd_report
from .model import (
    AttributeDeclaration,
    DeclarationSet,
    DoctypeInfo,
    DTDAttributeValue,
    DTDDependency,
    DTDReference,
)
from .raw_attributes import read_raw_attributes
from .reader import DTDReader, _ReaderRun, _text_declaration
from .resources import DTDInput, DTDResolver, canonical_uri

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


def parse_instance(
    grammar: DTDSchema | None,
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
    if grammar is not None:
        if resource_policy is None:
            resource_policy = grammar._reader.resource_policy
        if uri_resolver is None:
            uri_resolver = grammar._reader.uri_resolver
        if limits is None:
            limits = grammar._reader.limits
    reader = DTDReader(resource_policy, uri_resolver=uri_resolver, limits=limits)
    reader.require_support()
    budget = _Budget(reader.limits, "instance")
    parser_policy = xml_policy if xml_policy is not None else XmlParserPolicy.default()
    state = _ReaderRun(reader, budget, forbid_entities=parser_policy.forbid_entities)
    tree_limits = xml_limits if xml_limits is not None else XmlLimits()
    with policy_compilation(reader.resource_policy, root_read=is_root_read_source(source)):
        data, is_text = _read_instance(source, state, tree_limits)
        instance = _Instance(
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


class _Instance:
    def __init__(
        self,
        grammar: DTDSchema | None,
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
        self.standalone = False
        self.is_text = is_text
        self.encoding = "utf-16" if data.content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
        self.literals: dict[ET.Element, dict[str, str]] = {}
        self.doctype: DoctypeInfo | None = None
        self.depth = 0
        self.elements = 0
        self.tree = ET.TreeBuilder(insert_comments=True, insert_pis=True)
        self.open_elements: list[tuple[ET.Element, int]] = []
        self.character_markup: set[ET.Element] = set()
        self.nonempty: set[ET.Element] = set()
        parser = expat.ParserCreate(encoding="UTF-8" if is_text else None)
        self.parser = parser
        parser.SetBase(data.source_id)
        parser.specified_attributes = True
        self.parameter = state.configure(parser, data, 0, subset="internal")
        parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_ALWAYS)
        # Expat requires enabling this before parsing starts. All actual
        # resource selection is deferred to the gated external callback.
        parser.UseForeignDTD(grammar is not None)
        parser.StartDoctypeDeclHandler = self.start_doctype
        parser.ExternalEntityRefHandler = self.external
        parser.XmlDeclHandler = self.xml_declaration
        parser.StartElementHandler = self.start
        parser.EndElementHandler = self.end
        parser.CharacterDataHandler = self.text
        parser.StartCdataSectionHandler = self.cdata
        parser.CommentHandler = self.tree.comment
        parser.ProcessingInstructionHandler = lambda name, text: self.tree.pi(
            state.names.restore(name), text
        )

    def xml_declaration(self, version: str | None, encoding: str | None, standalone: int) -> None:
        self.standalone = standalone == 1
        if encoding and not self.is_text:
            self.encoding = encoding
            if self.data.content.startswith(b"\xef\xbb\xbf") and encoding.lower() != "utf-8":
                raise DTDSyntaxError("XML declaration conflicts with UTF-8 byte order mark")
        if version == "1.1":
            raise CapabilityUnavailable(
                "dtd-xml-1-1-unsupported", f"DTD processing does not support XML {version}"
            )

    def start_doctype(
        self, name: str, system: str | None, public: str | None, internal: int
    ) -> None:
        if self.policy.forbid_dtd:
            raise ResourcePolicyError("XML DOCTYPE declarations are forbidden")
        location = IssueLocation(self.data.source_id, ())
        name = self.state.names.restore(name)
        self.doctype = DoctypeInfo(name, system, public, bool(internal), location)
        if self.expected_root is not None and self.expected_root != name:
            raise DTDInputError(
                f"Selected root {self.expected_root!r} disagrees with DOCTYPE {name!r}",
                code="dtd-doctype-root-conflict",
                location=location,
            )
        self.expected_root = name
        if system is not None and self.grammar is not None:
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
            assert system is not None
            return self.general_entity(self.parser, 1, context, base, system, public)
        # External PEs and the external subset both have null Expat contexts.
        # Only a PE callback points at the '%' introducing its reference.
        offset = self.parser.CurrentByteIndex
        if self.data.content.startswith((b"%", b"\x00%"), offset):
            return self.parameter(context, base, system, public)
        if self.grammar is None:
            assert system is not None and self.doctype is not None
            resources = self.state.resources
            target = resources.mapping(public, system, self.data.source_id) or system
            reference = DTDReference("external-subset", system, public, base, self.doctype.location)
            data = resources.read(target, reference)
            return self.state.parse(self.parser.ExternalEntityParserCreate(context), data, 0)
        if self.expected_root is None:
            raise DTDInputError("A root is required without a DOCTYPE", code="dtd-root-required")
        return self.selected_subset(context)

    def general_entity(
        self,
        parent: expat.XMLParserType,
        depth: int,
        context: str,
        base: str | None,
        system: str,
        public: str | None,
    ) -> int:
        budget = self.state.budget
        budget.observe("max_entity_depth", depth)
        budget.consume("max_entity_expansions")
        declaring_source = base or self.data.source_id
        location = IssueLocation(declaring_source, ())
        data = self.state.resources.read_general(system, public, declaring_source, location)
        identity = canonical_uri(data.source_id)
        active = self.state.active
        if identity in active:
            raise DTDIncompleteError(
                f"External general entity cycle at {data.source_id}",
                code="dtd-resource-cycle",
                location=location,
            )
        child = parent.ExternalEntityParserCreate(context)
        child.SetBase(data.source_id)
        child.XmlDeclHandler = _text_declaration
        child.ExternalEntityRefHandler = partial(self.general_entity, child, depth + 1)
        active.add(identity)
        try:
            return child.Parse(self.state.names.prepare(data.content), True)
        except expat.ExpatError as exc:
            raise DTDSyntaxError(
                f"{data.source_id}:{exc.lineno}:{exc.offset + 1}: {exc}",
                location=IssueLocation(data.source_id, ()),
            ) from exc
        finally:
            active.remove(identity)

    def selected_subset(self, context: str | None) -> int:
        assert self.grammar is not None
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
        restore = self.state.names.restore
        node = self.tree.start(
            restore(name), {restore(key): value for key, value in attributes.items()}
        )
        self.open_elements.append((node, self.parser.CurrentByteIndex))
        if (
            self.standalone
            and attributes
            and self.data.content.startswith((b"<", b"\0<"), self.parser.CurrentByteIndex)
        ):
            self.literals[node] = {
                a.name: a.value
                for a in read_raw_attributes(
                    self.data.content,
                    self.parser.CurrentByteIndex,
                    encoding=self.encoding,
                    max_bytes=self.reader.limits.max_expanded_bytes,
                )
            }

    def end(self, name: str) -> None:
        element, start = self.open_elements.pop()
        # A reference to an empty entity leaves no text or child callback.
        # The gap between the two tags still records the reference.
        if not len(element) and not element.text:
            end = self.parser.CurrentByteIndex
            if self.data.content[start:end].rstrip(b"\0").endswith(b";"):
                self.nonempty.add(element)
        self.tree.end(self.state.names.restore(name))
        self.depth -= 1

    def cdata(self) -> None:
        self.character_markup.add(self.open_elements[-1][0])

    def text(self, value: str) -> None:
        self.state.budget.consume("max_expanded_characters", len(value))
        offset = self.parser.CurrentByteIndex
        if self.data.content.startswith(b"&", offset):
            reference = re.compile(rb"&([^;]+);").match(self.data.content, offset)
            if reference and (
                reference[1].startswith(b"#")
                or reference[1].decode("utf-8", "replace") in self.state.character_references
            ):
                self.character_markup.add(self.open_elements[-1][0])
        self.tree.data(value)

    def parse(self, source: DTDInput) -> DTDDocument:
        try:
            self.parser.Parse(self.state.names.prepare(self.data.content), True)
        except expat.ExpatError as exc:
            raise DTDSyntaxError(
                f"{self.data.source_id}:{exc.lineno}:{exc.offset + 1}: {exc}",
                location=IssueLocation(self.data.source_id, ()),
            ) from exc
        tree = self.tree.close()
        if self.grammar is None and self.doctype is None:
            raise DTDInputError("a DOCTYPE is required", code="dtd-doctype-required")
        provenance = ParseProvenance(tree, self.data.source_id)
        location = provenance.source_location(tree)
        report = new_dtd_report(self.reader.limits)
        report.metadata["dtd_external_subset_override"] = self.overridden
        self.state.check_nesting(report)
        dependencies = tuple(self.state.resources.dependencies)
        automata: Mapping[str, ContentAutomaton]
        if self.grammar is None or (self.doctype is not None and self.doctype.has_internal_subset):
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
            automata = self.grammar._automata
            declarations = DeclarationSet(self.grammar.declarations.events, dependencies)
        if tree.tag != self.expected_root:
            report.add_error(
                f"Expected root {self.expected_root!r}, found {tree.tag!r}",
                code="dtd-root-mismatch",
                location=location,
            )
        _validate_content(
            tree,
            provenance,
            declarations,
            automata,
            report,
            self.state.budget,
            standalone=self.standalone,
            character_markup=self.character_markup,
            nonempty=self.nonempty,
        )
        attributes = _apply_attributes(
            tree,
            provenance,
            declarations,
            report,
            self.state.budget,
            literals=self.literals if self.standalone else None,
        )
        _check_identity(attributes, declarations, report, self.state.budget)
        root = _LexicalDTDNode.from_etree(tree, source=location, base_uri=self.data.source_id)
        pending = [(tree, root)]
        while pending:
            original, bound = pending.pop()
            provenance.bind(original, bound)
            pending.extend(zip(original, bound._children_, strict=True))
        return DTDDocument(
            self.grammar, root, source, report, declarations, self.doctype, provenance, attributes
        )


def _validate_content(
    tree: ET.Element,
    provenance: ParseProvenance,
    declarations: DeclarationSet,
    automata: Mapping[str, ContentAutomaton],
    report: ValidationReport,
    budget: _Budget,
    *,
    standalone: bool = False,
    character_markup: set[ET.Element] | frozenset[ET.Element] = frozenset(),
    nonempty: set[ET.Element] | frozenset[ET.Element] = frozenset(),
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
        if (
            standalone
            and declaration.source.external_markup
            and kind not in {"empty", "mixed", "any"}
            and any(chunk and re.search(r"[ \t\r\n]", chunk) for chunk in text)
        ):
            report.add_error(
                "Whitespace depends on an external element declaration",
                code="dtd-standalone-whitespace",
                location=location,
            )
        invalid_text = (
            bool(len(element)) or any(text) or element in nonempty or element in character_markup
            if kind == "empty"
            else kind not in {"mixed", "any"}
            and (
                element in character_markup
                or any(chunk and chunk.strip(" \t\r\n") for chunk in text)
            )
        )
        if invalid_text or not automaton.accepts(child_names, budget=budget):
            report.add_error(
                f"Content of {name!r} does not match its declaration",
                code="dtd-element-content",
                location=location,
            )


def _related_attribute(declaration: AttributeDeclaration) -> tuple[IssueLocation, ...]:
    location = declaration.source.location
    return (location,) if location is not None else ()


def _check_attribute(attribute: DTDAttributeValue, report: ValidationReport) -> None:
    name, value = attribute.name, attribute.value
    declaration = attribute.declaration
    details: dict[str, object] = {"dtd_attribute_origin": attribute.origin}
    if declaration is None:
        report.add_error(
            f"Undeclared attribute {name!r}",
            code="dtd-undeclared-attribute",
            location=attribute.location,
            details=details,
        )
        return
    related = _related_attribute(declaration)
    if not _valid_attribute_value(declaration, value):
        report.add_error(
            f"Value of {name!r} is not valid for {declaration.type}",
            code="dtd-attribute-value",
            location=attribute.location,
            details=details,
            constraint=ConstraintInfo(
                declaration.type, declaration.values or declaration.type, value
            ),
            related_locations=related,
        )
    if declaration.default_kind == "fixed" and value != declaration.default:
        report.add_error(
            f"Value of {name!r} differs from its fixed declaration",
            code="dtd-attribute-fixed",
            location=attribute.location,
            details=details,
            constraint=ConstraintInfo("fixed", declaration.default, value),
            related_locations=related,
        )


_PREDEFINED = {"lt": "<", "gt": ">", "amp": "&", "apos": "'", "quot": '"'}


def _cdata_value(literal: str, declarations: DeclarationSet, budget: _Budget) -> str:
    """Apply XML 3.3.3 before tokenized space folding, including nested entities."""
    chunks: list[str] = []
    pending = [iter(re.finditer(r"[^&]+|&([^;]+);", literal))]
    while pending:
        match = next(pending[-1], None)
        if match is None:
            pending.pop()
            continue
        token = match[1]
        if token is None:
            text = re.sub(r"[\t\r\n]", " ", match[0].replace("\r\n", "\n"))
        elif token.startswith("#x"):
            text = chr(int(token[2:], 16))
        elif token.startswith("#"):
            text = chr(int(token[1:]))
        elif token in _PREDEFINED:
            text = _PREDEFINED[token]
        else:
            budget.consume("max_entity_expansions")
            budget.observe("max_entity_depth", len(pending))
            value = declarations.entities["general", token].value
            assert value is not None
            pending.append(iter(re.finditer(r"[^&]+|&([^;]+);", value)))
            continue
        budget.consume("max_validation_steps", len(text))
        chunks.append(text)
    return "".join(chunks)


def _apply_attributes(
    root: ET.Element,
    provenance: ParseProvenance,
    declarations: DeclarationSet,
    report: ValidationReport,
    budget: _Budget,
    *,
    literals: dict[ET.Element, dict[str, str]] | None = None,
) -> tuple[DTDAttributeValue, ...]:
    by_element: dict[str, list[AttributeDeclaration]] = defaultdict(list)
    for declaration in declarations.attributes.values():
        by_element[declaration.element].append(declaration)
    attributes: list[DTDAttributeValue] = []
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        location = provenance.source_location(element)
        assert location is not None
        for name, value in element.attrib.items():
            budget.consume("max_validation_steps")
            attribute = DTDAttributeValue(
                name,
                value,
                "specified",
                replace(location, attribute=name),
                declarations.attributes.get((element.tag, name)),
            )
            _check_attribute(attribute, report)
            declared = attribute.declaration
            if (
                literals is not None
                and declared is not None
                and declared.type != "CDATA"
                and declared.source.external_markup
            ):
                if element not in literals:
                    raise DTDIncompleteError(
                        "Missing standalone attribute literal in entity markup"
                    )
                if _cdata_value(literals[element][name], declarations, budget) != value:
                    report.add_error(
                        f"Normalization of {name!r} depends on an external declaration",
                        code="dtd-standalone-normalization",
                        location=attribute.location,
                        related_locations=_related_attribute(declared),
                    )
            attributes.append(attribute)
        for declaration in by_element.get(element.tag, ()):
            budget.consume("max_validation_steps")
            name = declaration.name
            if name in element.attrib:
                continue
            if declaration.default_kind == "required":
                report.add_error(
                    f"Missing required attribute {name!r}",
                    code="dtd-attribute-required",
                    location=location,
                    related_locations=_related_attribute(declaration),
                )
            default = declaration.default
            if default is not None:
                if literals is not None and declaration.source.external_markup:
                    report.add_error(
                        f"Default for {name!r} depends on an external declaration",
                        code="dtd-standalone-default",
                        location=location,
                        related_locations=_related_attribute(declaration),
                    )
                budget.consume("max_expanded_characters", len(default))
                attribute = DTDAttributeValue(
                    name, default, "default", replace(location, attribute=name), declaration
                )
                _check_attribute(attribute, report)
                attributes.append(attribute)
                element.set(name, default)
    return tuple(attributes)


def _check_identity(
    attributes: tuple[DTDAttributeValue, ...],
    declarations: DeclarationSet,
    report: ValidationReport,
    budget: _Budget,
) -> None:
    identifiers: dict[str, IssueLocation] = {}
    references: list[DTDAttributeValue] = []
    for attribute in attributes:
        budget.consume("max_validation_steps")
        declaration = attribute.declaration
        if declaration is None or declaration.type not in {
            "ID",
            "IDREF",
            "IDREFS",
            "ENTITY",
            "ENTITIES",
        }:
            continue
        value = attribute.value
        if not _valid_attribute_value(declaration, value):
            continue
        if declaration.type == "ID":
            previous = identifiers.setdefault(value, attribute.location)
            if previous is not attribute.location:
                report.add_error(
                    f"Duplicate ID {value!r}",
                    code="dtd-id-duplicate",
                    location=attribute.location,
                    constraint=ConstraintInfo("ID", "unique ID", value),
                    related_locations=(previous, *_related_attribute(declaration)),
                    details={"dtd_attribute_origin": attribute.origin},
                )
        else:
            references.append(attribute)
    for attribute in references:
        declaration = attribute.declaration
        assert declaration is not None
        is_entity = declaration.type in {"ENTITY", "ENTITIES"}
        for value in attribute.value.split(" "):
            budget.consume("max_validation_steps")
            if is_entity:
                entity = declarations.entities.get(("general", value))
                if entity is not None and entity.form == "unparsed":
                    continue
                code, expected = "dtd-unparsed-entity", "unparsed entity"
            else:
                if value in identifiers:
                    continue
                code, expected = "dtd-idref-unresolved", "existing ID"
            report.add_error(
                f"{value!r} does not name an {expected}",
                code=code,
                location=attribute.location,
                constraint=ConstraintInfo(declaration.type, expected, value),
                related_locations=_related_attribute(declaration),
                details={"dtd_attribute_origin": attribute.origin},
            )
