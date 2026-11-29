"""Native SVRL, JSON, and generic validation projections.

Every serializer reads the immutable native report directly.  Active patterns,
fired rules, and outcomes are never inferred from a path string, reparsed from
instance text, or reordered beyond the SVRL grouping that the standard
requires: one ``svrl:active-pattern`` per native active-pattern record, with
that record's fired rules and their outcomes following in production order.

SVRL uses a fixed ``svrl`` prefix unless a schema namespace already claims it.
Element and attribute names in location paths use Clark notation, while foreign
rich-text markup receives deterministic ``nsN`` prefixes that avoid every
declared prefix.  JSON and generic issues encode explicit fields and spans; no
serializer writes an object ``repr``, a generator comment, or a library marker.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from xml.sax.saxutils import escape

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import XML_NS, namespace_of
from pyxsd.schematron.ir import SCHEMATRON_NS
from pyxsd.schematron.model import (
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
    "serialize_json",
    "serialize_svrl",
    "validation_report",
]

#: The ISO Schematron Validation Report Language namespace.
SVRL_NS = "http://purl.oclc.org/dsdl/svrl"

_SVRL_PREFIX = "svrl"
_INDENT = "  "
_FAILED_ASSERT = "failed_assert"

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
                "document_uri": pattern.document_uri,
                "origin": _location_payload(pattern.origin),
            }
            for pattern in report.active_patterns
        ],
        "fired_rules": [
            {
                "pattern_id": rule.pattern_id,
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


@dataclass
class _Group:
    """One active-pattern key's fired rules and outcomes in native order."""

    fired: list[FiredRule] = field(default_factory=list)
    outcomes: list[SchematronOutcome] = field(default_factory=list)


def serialize_svrl(report: SchematronReport) -> str:
    """Serialize *report* as an ISO SVRL document."""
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

    groups = _groups(report)
    for active in report.active_patterns:
        group = groups.pop((active.pattern_id, active.document_uri), None)
        _emit_active_pattern(
            active.pattern_id,
            active.document_uri,
            group,
            lines,
            uri_prefix,
        )

    # A manually assembled report may carry records without an active-pattern
    # record.  Emit a trailing active pattern rather than dropping a finding.
    for (pattern_id, document_uri), group in groups.items():
        _emit_active_pattern(pattern_id, document_uri, group, lines, uri_prefix)

    lines.append(f"</{_SVRL_PREFIX}:schematron-output>")
    return "\n".join(lines) + "\n"


def _selected_phase(phase: str | None) -> str | None:
    """Return the SVRL ``phase`` value, omitting ``#`` selector tokens."""
    if phase is None or phase.startswith("#"):
        return None
    return phase


def _emit_active_pattern(
    pattern_id: str | None,
    document_uri: str | None,
    group: _Group | None,
    lines: list[str],
    uri_prefix: dict[str, str],
) -> None:
    """Emit one active pattern and the records that belong to it."""
    attributes = _attributes(("id", pattern_id), ("documents", document_uri))
    if group is None:
        lines.append(f"{_INDENT}<{_SVRL_PREFIX}:active-pattern{attributes}/>")
        return
    lines.append(f"{_INDENT}<{_SVRL_PREFIX}:active-pattern{attributes}>")
    _emit_group(group, lines, uri_prefix, _INDENT * 2)
    lines.append(f"{_INDENT}</{_SVRL_PREFIX}:active-pattern>")


def _groups(report: SchematronReport) -> dict[tuple[str | None, str | None], _Group]:
    """Group native records by the active pattern that owns them."""
    groups: dict[tuple[str | None, str | None], _Group] = {}
    for rule in report.fired_rules:
        groups.setdefault((rule.pattern_id, rule.document_uri), _Group()).fired.append(rule)
    for outcome in report.outcomes:
        groups.setdefault((outcome.pattern_id, outcome.document_uri), _Group()).outcomes.append(
            outcome
        )
    return groups


def _emit_group(
    group: _Group,
    lines: list[str],
    uri_prefix: dict[str, str],
    indent: str,
) -> None:
    """Emit one group's fired rules and then their outcomes in native order."""
    by_fire: dict[tuple[int, str | None], list[SchematronOutcome]] = {}
    for outcome in group.outcomes:
        by_fire.setdefault((id(outcome.context), outcome.rule_id), []).append(outcome)
    for rule in group.fired:
        lines.append(
            f"{indent}<{_SVRL_PREFIX}:fired-rule"
            f"{_attributes(('context', node_location_path(rule.context)), ('id', rule.rule_id), ('document', rule.document_uri))}/>"
        )
        for outcome in by_fire.pop((id(rule.context), rule.rule_id), []):
            _emit_outcome(outcome, lines, uri_prefix, indent)
    for outcomes in by_fire.values():
        for outcome in outcomes:
            _emit_outcome(outcome, lines, uri_prefix, indent)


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
    lines.append(
        f"{indent}{_INDENT}{_text_element(outcome.message, _text_attributes(outcome), uri_prefix)}"
    )
    for diagnostic in outcome.diagnostics:
        lines.append(
            f"{indent}{_INDENT}<{_SVRL_PREFIX}:diagnostic-reference"
            f"{_attributes(('diagnostic', diagnostic.id), ('xml:lang', diagnostic.language), ('role', diagnostic.role))}>"
            f"{_text_element(diagnostic.message, '', uri_prefix)}"
            f"</{_SVRL_PREFIX}:diagnostic-reference>"
        )
    for property_value in outcome.properties:
        lines.append(
            f"{indent}{_INDENT}<{_SVRL_PREFIX}:property-reference"
            f"{_attributes(('property', property_value.id), ('scheme', property_value.scheme), ('xml:lang', property_value.language), ('role', property_value.role))}>"
            f"{_text_element(property_value.message, '', uri_prefix)}"
            f"</{_SVRL_PREFIX}:property-reference>"
        )
    lines.append(f"{indent}</{_SVRL_PREFIX}:{tag}>")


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
    """Escape one attribute value; only double quotes delimit attributes."""
    return escape(value, {'"': "&quot;"})


def _text(value: str) -> str:
    """Escape one text node."""
    return escape(value)
