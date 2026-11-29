"""Native SVRL, JSON, and generic validation projections.

Every serializer reads the immutable native report directly.  Active patterns,
fired rules, and outcomes are never inferred from a path string, reparsed from
instance text, or reordered beyond the SVRL grouping that the standard
requires: each native active-pattern record is an empty root child followed by
its fired rules and their outcomes as root-level siblings, in production order.
A record belongs to an active pattern through the pattern ordinal it carries
and its document URI, never through the optional authored ``id``: several
identifier-less patterns on one document therefore keep their own rules and
outcomes, and no identifier is invented for them.

SVRL uses a fixed ``svrl`` prefix unless a schema namespace already claims it.
Element and attribute names in location paths use Clark notation, while foreign
rich-text markup receives deterministic ``nsN`` prefixes that avoid every
declared prefix.  JSON and generic issues encode explicit fields and spans; no
serializer writes an object ``repr``, a generator comment, or a library marker.

Standard SVRL cannot represent every native detail.  A diagnostic's ``role`` is
therefore omitted from ``svrl:diagnostic-reference`` (the grammar permits only
``@diagnostic``) while remaining in the native model and JSON.  Diagnostic
language moves to the nested ``svrl:text``; property ``role``/``scheme`` remain
on ``svrl:property-reference`` and its language moves to the nested text.

Malformed reports and rich content that cannot be represented losslessly raise
:class:`SchematronSerializationError` before invalid SVRL is returned.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import cast
from xml.sax.saxutils import escape

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import XML_NS, namespace_of
from pyxsd.schematron.ir import SCHEMATRON_NS
from pyxsd.schematron.model import (
    ActivePattern,
    DiagnosticMessage,
    FiredRule,
    MessagePart,
    PropertyMessage,
    SchematronMessage,
    SchematronOutcome,
    SchematronReport,
    _node_issue_location,
    node_location_path,
)
from pyxsd.validation import ValidationReport
from pyxsd.xdm.nodes import XdmNode

__all__ = [
    "SVRL_NS",
    "SchematronSerializationError",
    "serialize_json",
    "serialize_svrl",
    "validation_report",
]

#: The ISO Schematron Validation Report Language namespace.
SVRL_NS = "http://purl.oclc.org/dsdl/svrl"

_SVRL_PREFIX = "svrl"
_INDENT = "  "
_FAILED_ASSERT = "failed_assert"


class SchematronSerializationError(ValueError):
    """One native report or rich-text value has no lossless standard SVRL form.

    The serializer raises this before returning output for a report with no
    active pattern, records for an undeclared active pattern, outcomes without
    their firing rule, or message parts that the SVRL grammar cannot represent.
    It also rejects characters forbidden by XML 1.0.
    """


#: Authored ISO message elements that SVRL represents in its own namespace.
_SVRL_MESSAGE_ELEMENTS = {
    f"{{{SCHEMATRON_NS}}}emph": "emph",
    f"{{{SCHEMATRON_NS}}}span": "span",
    f"{{{SCHEMATRON_NS}}}dir": "dir",
    f"{{{SVRL_NS}}}emph": "emph",
    f"{{{SVRL_NS}}}span": "span",
    f"{{{SVRL_NS}}}dir": "dir",
}

#: The message elements whose ISO ``value`` attribute is SVRL's ``dir``.
_SVRL_DIRECTION_ELEMENTS = {
    f"{{{SCHEMATRON_NS}}}dir",
    f"{{{SVRL_NS}}}dir",
}


# -- generic validation projection -------------------------------------------


def validation_report(report: SchematronReport) -> ValidationReport:
    """Project *report* to one :class:`~pyxsd.validation.ValidationReport`."""
    projected = ValidationReport()
    for outcome in report.outcomes:
        details = _outcome_fields(outcome)
        details["phase"] = report.phase
        add = projected.add_error if outcome.kind == _FAILED_ASSERT else projected.add_warning
        add(
            _issue_message(outcome),
            code=(
                "schematron-failed-assert"
                if outcome.kind == _FAILED_ASSERT
                else "schematron-successful-report"
            ),
            element=outcome.primary_subject.local_name,
            location=_node_issue_location(outcome.primary_subject),
            location_precision="exact",
            details=details,
        )
    return projected


def _issue_message(outcome: SchematronOutcome) -> str:
    """Return the message text, or the compiled test when it is empty."""
    message = outcome.message
    text = "" if message is None else message.text
    return text or outcome.test


# -- explicit field payloads --------------------------------------------------


def _outcome_fields(outcome: SchematronOutcome) -> dict[str, object]:
    """Return the explicit, JSON-safe fields of one outcome."""
    return {
        "kind": outcome.kind,
        "test": outcome.test,
        "pattern_id": outcome.pattern_id,
        "pattern_ordinal": outcome.pattern_ordinal,
        "rule_id": outcome.rule_id,
        "check_id": outcome.check_id,
        "document_uri": outcome.document_uri,
        "context": node_location_path(outcome.context),
        "origin": _location_payload(outcome.origin),
        "message": _message_payload(outcome.message),
        "subjects": [_subject_payload(node) for node in outcome.subjects],
        "diagnostics": [_diagnostic_payload(item) for item in outcome.diagnostics],
        "properties": [_property_payload(item) for item in outcome.properties],
        "flags": list(outcome.flags),
        "language": outcome.language,
        "role": outcome.role,
        "severity": outcome.severity,
        "see": outcome.see,
        "fpi": outcome.fpi,
        "icon": outcome.icon,
    }


def _message_payload(message: SchematronMessage | None) -> dict[str, object] | None:
    """Return one message as explicit text and part fields."""
    if message is None:
        return None
    return {
        "text": message.text,
        "parts": [_part_payload(part) for part in message.parts],
    }


def _part_payload(part: MessagePart) -> dict[str, object]:
    """Return one message part without object identity or Python syntax."""
    return {
        "text": part.text,
        "name": part.name,
        "attributes": [{"name": name, "value": value} for name, value in part.attributes],
        "nodes": [
            {
                "path": node_location_path(node),
                "document_uri": node.owner_document_uri,
            }
            for node in part.nodes
        ],
        "children": [_part_payload(child) for child in part.children],
    }


def _subject_payload(node: XdmNode) -> dict[str, object]:
    """Return one subject's path, document identity, and byte span."""
    span = node.source_span()
    return {
        "path": node_location_path(node),
        "document_uri": node.owner_document_uri,
        "span": None if span is None else {"start": span.start, "end": span.end},
    }


def _diagnostic_payload(diagnostic: DiagnosticMessage) -> dict[str, object]:
    """Return one resolved diagnostic's identifier, message, and metadata."""
    return {
        "id": diagnostic.id,
        "message": _message_payload(diagnostic.message),
        "language": diagnostic.language,
        "role": diagnostic.role,
        "origin": _location_payload(diagnostic.origin),
    }


def _property_payload(property_value: PropertyMessage) -> dict[str, object]:
    """Return one resolved property's identifier, message, and metadata."""
    return {
        "id": property_value.id,
        "message": _message_payload(property_value.message),
        "language": property_value.language,
        "role": property_value.role,
        "scheme": property_value.scheme,
        "origin": _location_payload(property_value.origin),
    }


def _location_payload(location: IssueLocation | None) -> dict[str, object] | None:
    """Return an explicit schema-occurrence address, never a dataclass repr."""
    if location is None:
        return None
    return {
        "source": location.source,
        "path": [{"name": step.name, "index": step.index} for step in location.path],
        "attribute": location.attribute,
    }


# -- JSON ---------------------------------------------------------------------


def serialize_json(report: SchematronReport) -> str:
    """Serialize *report* as deterministic JSON with explicit field names."""
    payload: dict[str, object] = {
        "schema": {
            "query_binding": report.schema.query_binding,
            "xslt_version": report.schema.xslt_version,
            "default_phase": report.schema.default_phase,
            "title": report.schema.title,
            "schema_version": report.schema.schema_version,
            "namespaces": [
                {"prefix": prefix, "uri": uri}
                for prefix, uri in sorted(report.schema.namespaces.items())
            ],
        },
        "phase": report.phase,
        "document": {
            "document_uri": report.instance.owner_document_uri,
            "source": report.instance.document.source_name,
            "path": node_location_path(report.instance),
        },
        "valid": report.is_valid,
        "active_patterns": [
            {
                "pattern_id": pattern.pattern_id,
                "pattern_ordinal": pattern.pattern_ordinal,
                "document_uri": pattern.document_uri,
                "origin": _location_payload(pattern.origin),
            }
            for pattern in report.active_patterns
        ],
        "fired_rules": [
            {
                "pattern_id": rule.pattern_id,
                "pattern_ordinal": rule.pattern_ordinal,
                "rule_id": rule.rule_id,
                "document_uri": rule.document_uri,
                "context": node_location_path(rule.context),
                "origin": _location_payload(rule.origin),
            }
            for rule in report.fired_rules
        ],
        "outcomes": [_outcome_fields(outcome) for outcome in report.outcomes],
    }
    return json.dumps(payload, ensure_ascii=True, allow_nan=False)


# -- SVRL ---------------------------------------------------------------------


#: The native identity of one active pattern over one document: the pattern's
#: position in the compiled schema's pattern order and the document's URI.
_PatternKey = tuple[int | None, str | None]


@dataclass
class _Group:
    """One active-pattern key's fired rules and outcomes in native order."""

    fired: list[FiredRule] = field(default_factory=list)
    outcomes: list[SchematronOutcome] = field(default_factory=list)


@dataclass(frozen=True)
class _Firing:
    """One fired rule and the outcomes produced at that firing."""

    rule: FiredRule
    outcomes: tuple[SchematronOutcome, ...]


def serialize_svrl(report: SchematronReport) -> str:
    """Serialize *report* as an ISO SVRL document."""
    planned = _plan(report)
    uri_prefix, bindings = _namespace_bindings(report)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    root_attributes = "".join(f' xmlns:{prefix}="{_attribute(uri)}"' for prefix, uri in bindings)
    root_attributes += _attributes(
        ("title", report.schema.title),
        ("schemaVersion", report.schema.schema_version),
        ("phase", _selected_phase(report.phase)),
    )
    lines.append(f"<{_SVRL_PREFIX}:schematron-output{root_attributes}>")

    for prefix, uri in sorted(report.schema.namespaces.items()):
        lines.append(
            f"{_INDENT}<{_SVRL_PREFIX}:ns-prefix-in-attribute-values"
            f' prefix="{_attribute(prefix)}" uri="{_attribute(uri)}"/>'
        )

    for active, firings in planned:
        lines.append(
            f"{_INDENT}<{_SVRL_PREFIX}:active-pattern"
            f"{_attributes(('id', active.pattern_id), ('documents', active.document_uri))}/>"
        )
        for firing in firings:
            lines.append(
                f"{_INDENT}<{_SVRL_PREFIX}:fired-rule"
                f"{_attributes(('context', node_location_path(firing.rule.context)), ('id', firing.rule.rule_id), ('document', firing.rule.document_uri))}/>"
            )
            for outcome in firing.outcomes:
                _emit_outcome(outcome, lines, uri_prefix, _INDENT)

    lines.append(f"</{_SVRL_PREFIX}:schematron-output>")
    return "\n".join(lines) + "\n"


def _plan(
    report: SchematronReport,
) -> tuple[tuple[ActivePattern, tuple[_Firing, ...]], ...]:
    """Validate the native report shape and plan the standard SVRL hierarchy."""
    if not report.active_patterns:
        raise SchematronSerializationError(
            "standard SVRL requires at least one active-pattern record"
        )
    groups = _groups(report)
    planned: list[tuple[ActivePattern, tuple[_Firing, ...]]] = []
    seen: set[_PatternKey] = set()
    for active in report.active_patterns:
        key = (active.pattern_ordinal, active.document_uri)
        if key in seen:
            raise SchematronSerializationError(
                "active-pattern records are indistinguishable: two share the pattern "
                f"ordinal {active.pattern_ordinal!r} over document {active.document_uri!r}"
            )
        seen.add(key)
        planned.append((active, _plan_group(groups.pop(key, None))))
    if groups:
        keys = ", ".join(repr(key) for key in groups)
        raise SchematronSerializationError(
            f"the report contains records for active pattern(s) {keys} that it does not declare"
        )
    for _, firings in planned:
        for firing in firings:
            for outcome in firing.outcomes:
                _validate_outcome(outcome)
    return tuple(planned)


def _selected_phase(phase: str | None) -> str | None:
    """Return the SVRL ``phase`` value, omitting ``#`` selector tokens."""
    if phase is None or phase.startswith("#"):
        return None
    return phase


def _groups(report: SchematronReport) -> dict[_PatternKey, _Group]:
    """Group native records by the active pattern that owns them.

    The key is the producing pattern's ordinal with the document URI. The
    authored ``id`` is not part of it: it is optional, so two patterns without
    one would otherwise share a group and the first would consume every record.
    """
    groups: dict[_PatternKey, _Group] = {}
    for rule in report.fired_rules:
        groups.setdefault((rule.pattern_ordinal, rule.document_uri), _Group()).fired.append(rule)
    for outcome in report.outcomes:
        key = (outcome.pattern_ordinal, outcome.document_uri)
        groups.setdefault(key, _Group()).outcomes.append(outcome)
    return groups


def _plan_group(group: _Group | None) -> tuple[_Firing, ...]:
    """Pair a group's outcomes with their fired rules, or raise."""
    if group is None:
        return ()
    by_fire: dict[tuple[int, str | None], list[SchematronOutcome]] = {}
    for outcome in group.outcomes:
        by_fire.setdefault((id(outcome.context), outcome.rule_id), []).append(outcome)
    planned = [
        _Firing(rule, tuple(by_fire.pop((id(rule.context), rule.rule_id), ())))
        for rule in group.fired
    ]
    if by_fire:
        orphan = next(iter(by_fire.values()))[0]
        raise SchematronSerializationError(
            f"outcome {orphan.check_id!r} for pattern {orphan.pattern_id!r} "
            "has no matching fired rule"
        )
    return tuple(planned)


def _validate_outcome(outcome: SchematronOutcome) -> None:
    """Preflight every rich-text message attached to one outcome."""
    _validate_message(outcome.message)
    for diagnostic in outcome.diagnostics:
        _validate_message(diagnostic.message)
    for property_value in outcome.properties:
        _validate_message(property_value.message)


def _validate_message(message: SchematronMessage | None) -> None:
    """Preflight a message tree for standard SVRL representability."""
    if message is None:
        return
    for part in message.parts:
        _validate_part(part)


def _validate_part(part: MessagePart, *, inside_foreign: bool = False) -> None:
    """Reject a message part that the SVRL rich-text grammar cannot represent."""
    if part.name is None:
        if part.attributes or part.children:
            raise SchematronSerializationError(
                "a literal message part cannot carry attributes or children"
            )
        return
    if namespace_of(part.name) == SVRL_NS and part.name not in _SVRL_MESSAGE_ELEMENTS:
        raise SchematronSerializationError(
            f"message element {part.name!r} uses the SVRL namespace but is not "
            "a supported rich-text element"
        )
    if part.name in _SVRL_MESSAGE_ELEMENTS:
        if inside_foreign:
            raise SchematronSerializationError(
                f"SVRL {_SVRL_MESSAGE_ELEMENTS[part.name]} cannot be nested inside foreign markup"
            )
        _validate_svrl_element(part)
        return
    for child in part.children:
        _validate_part(child, inside_foreign=True)


def _validate_svrl_element(part: MessagePart) -> None:
    """Enforce the text-only content and attribute grammar of emph/span/dir."""
    local = _SVRL_MESSAGE_ELEMENTS[cast(str, part.name)]
    direction = local == "dir"
    rendered: list[str] = []
    for name, _ in part.attributes:
        if direction and name == "value":
            rendered.append("dir")
        elif namespace_of(name) is not None:
            raise SchematronSerializationError(
                f"SVRL {local} attribute {name!r} must be unqualified"
            )
        else:
            rendered.append(name)
    if len(rendered) != len(set(rendered)):
        raise SchematronSerializationError(f"SVRL {local} has a duplicate attribute")
    allowed = {"class", "dir"} if direction else {"class"}
    if not set(rendered) <= allowed:
        extra = sorted(set(rendered) - allowed)[0]
        raise SchematronSerializationError(f"SVRL {local} does not permit the {extra!r} attribute")
    if local == "span" and "class" not in rendered:
        raise SchematronSerializationError("SVRL span requires a class attribute")
    for child in part.children:
        if child.name is not None:
            raise SchematronSerializationError(
                f"SVRL {local} content is text-only; nested element "
                f"{child.name!r} cannot be represented"
            )
        _validate_part(child)


def _emit_outcome(
    outcome: SchematronOutcome,
    lines: list[str],
    uri_prefix: dict[str, str],
    indent: str,
) -> None:
    """Emit one failed assertion or successful report and its references."""
    tag = "failed-assert" if outcome.kind == _FAILED_ASSERT else "successful-report"
    attributes = _attributes(
        ("test", outcome.test),
        ("location", node_location_path(outcome.primary_subject)),
        ("id", outcome.check_id),
        ("role", outcome.role),
        ("flag", " ".join(outcome.flags) if outcome.flags else None),
    )
    lines.append(f"{indent}<{_SVRL_PREFIX}:{tag}{attributes}>")
    for diagnostic in outcome.diagnostics:
        lines.append(
            f"{indent}{_INDENT}<{_SVRL_PREFIX}:diagnostic-reference"
            f"{_attributes(('diagnostic', diagnostic.id))}>"
            f"{_text_element(diagnostic.message, _language(diagnostic.language), uri_prefix)}"
            f"</{_SVRL_PREFIX}:diagnostic-reference>"
        )
    for property_value in outcome.properties:
        lines.append(
            f"{indent}{_INDENT}<{_SVRL_PREFIX}:property-reference"
            f"{_attributes(('property', property_value.id), ('role', property_value.role), ('scheme', property_value.scheme))}>"
            f"{_text_element(property_value.message, _language(property_value.language), uri_prefix)}"
            f"</{_SVRL_PREFIX}:property-reference>"
        )
    lines.append(
        f"{indent}{_INDENT}{_text_element(outcome.message, _text_attributes(outcome), uri_prefix)}"
    )
    lines.append(f"{indent}</{_SVRL_PREFIX}:{tag}>")


def _language(language: str | None) -> str:
    """Render the ``xml:lang`` attribute for a nested SVRL text element."""
    return _attributes(("xml:lang", language))


def _text_attributes(outcome: SchematronOutcome) -> str:
    """Return the ``svrl:text`` attributes for one check."""
    return _attributes(
        ("xml:lang", outcome.language),
        ("see", outcome.see),
        ("fpi", outcome.fpi),
        ("icon", outcome.icon),
    )


def _text_element(
    message: SchematronMessage | None,
    attributes: str,
    uri_prefix: dict[str, str],
) -> str:
    """Render one required ``svrl:text`` element, empty or rich."""
    parts = () if message is None else message.parts
    inline = _render_parts(parts, uri_prefix)
    if inline:
        return f"<{_SVRL_PREFIX}:text{attributes}>{inline}</{_SVRL_PREFIX}:text>"
    return f"<{_SVRL_PREFIX}:text{attributes}/>"


def _render_parts(parts: tuple[MessagePart, ...], uri_prefix: dict[str, str]) -> str:
    """Render native message parts as SVRL rich text without reparsing."""
    chunks: list[str] = []
    for part in parts:
        if part.name is None:
            chunks.append(_text(part.text))
            continue
        name = _element_name(part.name, uri_prefix)
        attributes = _part_attributes(part, uri_prefix)
        if part.children:
            rendered = _render_parts(part.children, uri_prefix)
            chunks.append(f"<{name}{attributes}>{rendered}</{name}>")
        else:
            chunks.append(f"<{name}{attributes}/>")
    return "".join(chunks)


def _element_name(name: str, uri_prefix: dict[str, str]) -> str:
    """Render one authored message element name with its SVRL mapping."""
    if name in _SVRL_MESSAGE_ELEMENTS:
        return f"{_SVRL_PREFIX}:{_SVRL_MESSAGE_ELEMENTS[name]}"
    return _qualified_name(name, uri_prefix)


def _part_attributes(part: MessagePart, uri_prefix: dict[str, str]) -> str:
    """Render one message element's authored attributes."""
    direction = part.name in _SVRL_DIRECTION_ELEMENTS
    pairs: list[tuple[str, str]] = []
    for name, value in part.attributes:
        rendered = "dir" if direction and name == "value" else _qualified_name(name, uri_prefix)
        pairs.append((rendered, value))
    return "".join(f' {name}="{_attribute(value)}"' for name, value in pairs)


def _qualified_name(name: str, uri_prefix: dict[str, str]) -> str:
    """Render one expanded name with a deterministic declared prefix."""
    if not name.startswith("{"):
        return name
    uri, _, local = name[1:].partition("}")
    return f"{uri_prefix[uri]}:{local}"


def _namespace_bindings(
    report: SchematronReport,
) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Return the URI-to-prefix table and root namespace bindings."""
    declared: dict[str, str] = {_SVRL_PREFIX: SVRL_NS}
    schema_bindings: list[tuple[str, str]] = []
    for prefix, uri in sorted(report.schema.namespaces.items()):
        if prefix == _SVRL_PREFIX:
            continue
        declared[prefix] = uri
        if not uri:
            continue
        schema_bindings.append((prefix, uri))

    needed: set[str] = set()
    for outcome in report.outcomes:
        _collect_namespaces(outcome.message, needed)
        for diagnostic in outcome.diagnostics:
            _collect_namespaces(diagnostic.message, needed)
        for property_value in outcome.properties:
            _collect_namespaces(property_value.message, needed)

    uri_prefix: dict[str, str] = {"xml": XML_NS, _SVRL_PREFIX: SVRL_NS}
    for prefix, uri in schema_bindings:
        uri_prefix.setdefault(uri, prefix)

    synthetic: list[tuple[str, str]] = []
    index = 0
    for uri in sorted(needed - {XML_NS, SVRL_NS}):
        if uri in uri_prefix:
            continue
        while f"ns{index}" in declared:
            index += 1
        prefix = f"ns{index}"
        declared[prefix] = uri
        uri_prefix[uri] = prefix
        synthetic.append((prefix, uri))
        index += 1

    bindings = [(_SVRL_PREFIX, SVRL_NS), *schema_bindings, *synthetic]
    return uri_prefix, bindings


def _collect_namespaces(message: SchematronMessage | None, needed: set[str]) -> None:
    """Collect every namespace that rich-text markup must declare."""
    if message is None:
        return
    for part in message.parts:
        _collect_part_namespaces(part, needed)


def _collect_part_namespaces(part: MessagePart, needed: set[str]) -> None:
    """Collect namespaces from one part and its descendants."""
    if part.name is not None and part.name not in _SVRL_MESSAGE_ELEMENTS:
        uri = namespace_of(part.name)
        if uri is not None:
            needed.add(uri)
    for name, _ in part.attributes:
        uri = namespace_of(name)
        if uri is not None:
            needed.add(uri)
    for child in part.children:
        _collect_part_namespaces(child, needed)


# -- rendering helpers --------------------------------------------------------


def _attributes(*pairs: tuple[str, str | None]) -> str:
    """Render present attributes in the given order, escaping each value."""
    return "".join(f' {name}="{_attribute(value)}"' for name, value in pairs if value is not None)


def _attribute(value: str) -> str:
    """Escape one attribute value and preserve XML whitespace exactly."""
    _check_xml_characters(value)
    escaped = escape(value, {'"': "&quot;"})
    return escaped.replace("\t", "&#9;").replace("\n", "&#10;").replace("\r", "&#13;")


def _text(value: str) -> str:
    """Escape one text node; a literal carriage return would be normalized."""
    _check_xml_characters(value)
    return escape(value).replace("\r", "&#13;")


def _check_xml_characters(value: str) -> None:
    """Reject characters the XML 1.0 Char production forbids."""
    for character in value:
        code = ord(character)
        if (
            code in (0x09, 0x0A, 0x0D)
            or 0x20 <= code <= 0xD7FF
            or 0xE000 <= code <= 0xFFFD
            or 0x10000 <= code <= 0x10FFFF
        ):
            continue
        raise SchematronSerializationError(f"character U+{code:04X} is not permitted by XML 1.0")
