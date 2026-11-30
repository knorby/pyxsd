"""Native SVRL, JSON, and generic validation projections.

Every serializer reads the immutable native report directly.  Active patterns,
fired rules, and outcomes are never inferred from a path string, reparsed from
instance text, or reordered beyond the SVRL grouping that the standard
requires: each native active-set record is an empty root child followed by its
fired rules and their outcomes as root-level siblings, in production order.
A record belongs to its active set through the pattern ordinal it carries and
its document URI, never through the optional authored ``id``: several
identifier-less containers on one document therefore keep their own rules and
outcomes, and no identifier is invented for them.  Outcomes pair with a fired
rule through the runtime's immutable ``firing_id``, not through list position,
so identifier-less group rules that fire at one node stay distinct.

The serializer emits the 2025 SVRL shape.  Ordinary patterns become
``svrl:active-pattern`` and independent groups become ``svrl:active-group``;
each carries the grammar-defined ``@id``, ``@name`` (the authored title),
``@role``, and ``@documents`` (the lexical ``@documents`` query source, never
the loaded instance URI).  A fired rule carries its real outer context
document location in ``@document``, its compiled ``@visit-each`` expression
text, and its resolved rule flag/role.  XSD 1.0 rejects the common
``file:///path`` anyURI form because its authority is empty, so a local file
URI is represented by the same already-percent-encoded path with only that
empty authority removed (``file:/path``); the native model and JSON keep the
exact URI, and a malformed file URI is omitted rather than renamed.  A failed
assertion or successful report carries its dynamic severity, its token-list
flags, and its rich text.  The root carries the schema's
``schematronEdition`` and the resolved phase identity; the caller's
``#ANY``/``#ALL``/``#DEFAULT`` selector is never serialized as a phase name.

SVRL uses a fixed ``svrl`` prefix unless a schema namespace already claims it.
Element and attribute names in location paths use Clark notation, while foreign
rich-text markup receives deterministic ``nsN`` prefixes that avoid every
declared prefix.  JSON and generic issues encode explicit fields and spans; no
serializer writes an object ``repr``, a generator comment, or a library
marker.  A constructed temporary-tree node never contributes a synthetic path,
document URI, or byte span: JSON states that explicitly and SVRL simply omits
what the grammar cannot carry.  A foreign parsed document's node keeps its own
real URI but gains no path or span it does not own as a validated instance.

Standard SVRL cannot represent every native detail.  A diagnostic's ``role``
is emitted on ``svrl:diagnostic-reference`` for a 2025-edition schema, the
only one whose grammar permits it; for any other schema it is omitted, so a
report built from 2016 constructs stays valid 2016 SVRL.  Diagnostic language
moves to the nested ``svrl:text``; property ``role``/``scheme`` remain on
``svrl:property-reference``.  A firing identity, role on an outcome attached
to no active slot, and other native-only values remain in the native model
and JSON.

Malformed reports and rich content that cannot be represented losslessly raise
:class:`SchematronSerializationError` before invalid SVRL is returned.  The
2025 grammar admits zero active sets only in its error-only form, which normal
validation never produces; a normal report with no active pattern or group
therefore raises instead of emitting an unrepresentable document.

:func:`schematron_error_to_svrl` is the explicit path for a caught native
error: it emits a grammar-valid root-level ``svrl:error`` from the error's
typed document/location/code fields.  Normal validation still raises, and no
caught error is ever converted into a successful report or an instance
verdict.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import cast
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import XML_NS, namespace_of
from pyxsd.relaxng.uris import normalize_uri_reference
from pyxsd.schematron.errors import (
    SchematronCompileError,
    SchematronError,
    SchematronEvaluationError,
)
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
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xdm.values import XdmItem
from pyxsd.xsd_data_types import NCName

__all__ = [
    "SVRL_NS",
    "SchematronSerializationError",
    "schematron_error_to_svrl",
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
    active pattern or group, records for an undeclared active set, outcomes
    without their firing rule, ambiguous firings that carry no native identity,
    a phase value that is not an ``xsd:NMTOKEN``, a malformed flag token list,
    a subject outside every instance document, or message parts that the SVRL
    grammar cannot represent.  It also rejects characters forbidden by XML 1.0.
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
    documents = _instance_documents(report)
    for outcome in report.outcomes:
        details = _outcome_fields(outcome, documents)
        _require_subject_node(outcome.primary_subject, documents)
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


def _instance_documents(report: SchematronReport) -> frozenset[XdmDocument]:
    """Return the documents whose nodes may carry a real instance location.

    A runtime report records every owned instance document.  A hand-built
    report predates that field, so its primary document is the safe fallback;
    a synthetic or foreign tree is never added implicitly.
    """
    if report.documents:
        return frozenset(report.documents)
    return frozenset((report.instance.document,))


def _outcome_fields(
    outcome: SchematronOutcome, documents: frozenset[XdmDocument]
) -> dict[str, object]:
    """Return the explicit, JSON-safe fields of one outcome."""
    return {
        "kind": outcome.kind,
        "firing_id": outcome.firing_id,
        "test": outcome.test,
        "pattern_id": outcome.pattern_id,
        "pattern_ordinal": outcome.pattern_ordinal,
        "rule_id": outcome.rule_id,
        "check_id": outcome.check_id,
        "document_uri": outcome.context.owner_document_uri,
        "context": node_location_path(outcome.context),
        "origin": _location_payload(outcome.origin),
        "message": _message_payload(outcome.message, documents),
        "subjects": [_subject_payload(node, documents) for node in outcome.subjects],
        "visited": _visited_payload(outcome, documents),
        "diagnostics": [_diagnostic_payload(item, documents) for item in outcome.diagnostics],
        "properties": [_property_payload(item, documents) for item in outcome.properties],
        "flags": list(outcome.flags),
        "language": outcome.language,
        "role": outcome.role,
        "severity": outcome.severity,
        "see": outcome.see,
        "fpi": outcome.fpi,
        "icon": outcome.icon,
    }


#: The maximum number of ``phase/@from`` roots JSON describes per record.
#: The native record keeps every root for traversal; the projection is bounded.
_ROOTS_PREVIEW_LIMIT = 20


def _roots_payload(roots: tuple[XdmNode, ...] | None) -> list[dict[str, object]] | None:
    """Return bounded ``phase/@from`` root metadata for JSON.

    ``None`` keeps the distinction between "no ``from`` applied" and an empty
    selection.  At most :data:`_ROOTS_PREVIEW_LIMIT` roots are described; the
    caller also reports the real count and whether the preview is truncated.
    """
    if roots is None:
        return None
    payload: list[dict[str, object]] = []
    for node in roots[:_ROOTS_PREVIEW_LIMIT]:
        span = node.source_span()
        payload.append(
            {
                "path": node_location_path(node),
                "document_uri": node.owner_document_uri,
                "span": None if span is None else {"start": span.start, "end": span.end},
            }
        )
    return payload


def _visited_payload(
    outcome: SchematronOutcome, documents: frozenset[XdmDocument]
) -> dict[str, object] | None:
    """Return one ``visit-each`` item with only its own real location.

    A node owned by a validated instance document keeps its path, document URI,
    and span.  A constructed temporary tree, foreign ``doc()`` tree, or atomic
    item keeps its native identity but no instance location; ``instance_node``
    records that distinction explicitly.
    """
    if outcome.visited is None and outcome.visited_ordinal is None:
        return None
    return _visited_item_payload(outcome.visited, outcome.visited_ordinal, documents)


def _visited_item_payload(
    item: XdmItem | None, ordinal: int | None, documents: frozenset[XdmDocument]
) -> dict[str, object]:
    """Return one native visited item's bounded, explicit fields."""
    payload: dict[str, object] = {
        "ordinal": ordinal,
        "path": None,
        "document_uri": None,
        "span": None,
        "instance_node": False,
        "value": None,
    }
    if isinstance(item, XdmNode):
        if item.document in documents:
            span = item.source_span()
            payload.update(
                {
                    "path": node_location_path(item),
                    "document_uri": item.owner_document_uri,
                    "span": None if span is None else {"start": span.start, "end": span.end},
                    "instance_node": True,
                }
            )
        else:
            # A foreign parsed tree is not a validated instance document, so
            # it gets no path or span; its own document URI is still real and
            # must not be replaced by the primary document's URI.
            payload["document_uri"] = item.owner_document_uri
        return payload
    if item is not None:
        value = getattr(item, "string_value", None)
        if isinstance(value, str):
            payload["value"] = value
    return payload


def _message_payload(
    message: SchematronMessage | None, documents: frozenset[XdmDocument]
) -> dict[str, object] | None:
    """Return one message as explicit text and part fields."""
    if message is None:
        return None
    return {
        "text": message.text,
        "parts": [_part_payload(part, documents) for part in message.parts],
    }


def _part_payload(part: MessagePart, documents: frozenset[XdmDocument]) -> dict[str, object]:
    """Return one message part without object identity or Python syntax."""
    return {
        "text": part.text,
        "name": part.name,
        "attributes": [{"name": name, "value": value} for name, value in part.attributes],
        "nodes": [_part_node_payload(node, documents) for node in part.nodes],
        "children": [_part_payload(child, documents) for child in part.children],
    }


def _part_node_payload(node: XdmNode, documents: frozenset[XdmDocument]) -> dict[str, object]:
    """Return one selected message node with only the location it really owns.

    Only a node owned by a validated instance document may report a path,
    instance location, or span.  A node from ``analyze-string``/``fn:match``,
    ``parse-xml``, an element constructor, or any other constructed tree keeps
    its selected position but states ``instance_node: False``.  A foreign
    parsed document's node owns its real document URI, so that URI is kept even
    though the node is not a validated instance and has no instance path or
    span; a constructed temporary tree has no URI and reports ``None``.
    """
    if node.document not in documents:
        return {
            "path": None,
            "document_uri": node.owner_document_uri,
            "span": None,
            "instance_node": False,
        }
    span = node.source_span()
    return {
        "path": node_location_path(node),
        "document_uri": node.owner_document_uri,
        "span": None if span is None else {"start": span.start, "end": span.end},
        "instance_node": True,
    }


def _require_subject_node(node: XdmNode, documents: frozenset[XdmDocument]) -> None:
    """Reject a subject with no real instance-document location.

    A parentless node cannot be addressed by :func:`node_location_path`; a
    constructed temporary tree and an unowned document-without-URI have no
    instance location either.  A foreign ``doc()`` node is real and keeps its
    own URI.  The serializer raises a typed error instead of leaking an
    ``AttributeError`` or fabricating a location.
    """
    if node.kind is not NodeKind.DOCUMENT and node.parent is None:
        raise SchematronSerializationError(
            "a subject node has no parent and cannot have an instance location"
        )
    if node.document in documents or node.owner_document_uri is not None:
        return
    raise SchematronSerializationError(
        "a subject node is not owned by a validated instance document and has no "
        "document URI; no path or span is fabricated"
    )


def _subject_payload(node: XdmNode, documents: frozenset[XdmDocument]) -> dict[str, object]:
    """Return one subject's path, document identity, and byte span."""
    _require_subject_node(node, documents)
    span = node.source_span()
    return {
        "path": node_location_path(node),
        "document_uri": node.owner_document_uri,
        "span": None if span is None else {"start": span.start, "end": span.end},
    }


def _diagnostic_payload(
    diagnostic: DiagnosticMessage, documents: frozenset[XdmDocument]
) -> dict[str, object]:
    """Return one resolved diagnostic's identifier, message, and metadata."""
    return {
        "id": diagnostic.id,
        "message": _message_payload(diagnostic.message, documents),
        "language": diagnostic.language,
        "role": diagnostic.role,
        "origin": _location_payload(diagnostic.origin),
    }


def _property_payload(
    property_value: PropertyMessage, documents: frozenset[XdmDocument]
) -> dict[str, object]:
    """Return one resolved property's identifier, message, and metadata."""
    return {
        "id": property_value.id,
        "message": _message_payload(property_value.message, documents),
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
    documents = _instance_documents(report)
    payload: dict[str, object] = {
        "schema": {
            "query_binding": report.schema.query_binding,
            "xslt_version": report.schema.xslt_version,
            "default_phase": report.schema.default_phase,
            "title": report.schema.title,
            "schema_version": report.schema.schema_version,
            "schematron_edition": report.schema.schematronEdition,
            "namespaces": [
                {"prefix": prefix, "uri": uri}
                for prefix, uri in sorted(report.schema.namespaces.items())
            ],
        },
        "phase": report.phase,
        "resolved_phase": report.resolved_phase,
        "document": {
            "document_uri": report.instance.owner_document_uri,
            "source": report.instance.document.source_name,
            "path": node_location_path(report.instance),
        },
        "valid": report.is_valid,
        "documents": [
            {"document_uri": document.document_uri, "source": document.source_name}
            for document in report.documents
        ],
        "active_patterns": [
            {
                "pattern_id": pattern.pattern_id,
                "pattern_ordinal": pattern.pattern_ordinal,
                "kind": pattern.kind,
                "title": pattern.title,
                "role": pattern.role,
                "documents_source": pattern.documents_source,
                "document_uri": pattern.document_uri,
                "roots": _roots_payload(pattern.roots),
                "roots_count": None if pattern.roots is None else len(pattern.roots),
                "roots_truncated": (
                    pattern.roots is not None and len(pattern.roots) > _ROOTS_PREVIEW_LIMIT
                ),
                "origin": _location_payload(pattern.origin),
            }
            for pattern in report.active_patterns
        ],
        "fired_rules": [
            {
                "pattern_id": rule.pattern_id,
                "pattern_ordinal": rule.pattern_ordinal,
                "rule_id": rule.rule_id,
                "firing_id": rule.firing_id,
                "document_uri": rule.context.owner_document_uri,
                "context": node_location_path(rule.context),
                "visit_each_source": rule.visit_each_source,
                "visited_count": rule.visited_count,
                "visited_preview": [
                    _visited_item_payload(item, ordinal, documents)
                    for ordinal, item in enumerate(rule.visited_preview)
                ],
                "visited_truncated": (
                    rule.visited_count is not None
                    and rule.visited_count > len(rule.visited_preview)
                ),
                "flag": list(rule.flag),
                "role": rule.role,
                "origin": _location_payload(rule.origin),
            }
            for rule in report.fired_rules
        ],
        "outcomes": [_outcome_fields(outcome, documents) for outcome in report.outcomes],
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
    """Serialize *report* as an ISO 2025 SVRL document.

    A report from a schema that neither declares the 2025 edition nor uses a
    2025 construct is also valid against the 2016 SVRL grammar.
    """
    documents = _instance_documents(report)
    planned = _plan(report, documents)
    uri_prefix, bindings = _namespace_bindings(report)
    edition_2025 = report.schema.schematronEdition == "2025"
    lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    root_attributes = "".join(f' xmlns:{prefix}="{_attribute(uri)}"' for prefix, uri in bindings)
    root_attributes += _attributes(
        ("title", report.schema.title),
        ("schemaVersion", report.schema.schema_version),
        ("schematronEdition", report.schema.schematronEdition),
        ("phase", _resolved_phase(report)),
    )
    lines.append(f"<{_SVRL_PREFIX}:schematron-output{root_attributes}>")

    for prefix, uri in sorted(report.schema.namespaces.items()):
        lines.append(
            f"{_INDENT}<{_SVRL_PREFIX}:ns-prefix-in-attribute-values"
            f' prefix="{_attribute(prefix)}" uri="{_attribute(uri)}"/>'
        )

    for active, firings in planned:
        tag = "active-group" if active.kind == "group" else "active-pattern"
        lines.append(
            f"{_INDENT}<{_SVRL_PREFIX}:{tag}"
            f"{_attributes(('id', active.pattern_id), ('name', active.title), ('role', active.role), ('documents', active.documents_source))}/>"
        )
        for firing in firings:
            lines.append(
                f"{_INDENT}<{_SVRL_PREFIX}:fired-rule"
                f"{_attributes(('context', node_location_path(firing.rule.context)), ('id', firing.rule.rule_id), ('visit-each', firing.rule.visit_each_source), ('role', firing.rule.role), ('flag', _flags(firing.rule.flag)), ('document', _document_attribute(firing.rule.context.owner_document_uri)))}/>"
            )
            for outcome in firing.outcomes:
                _emit_outcome(
                    outcome, lines, uri_prefix, _INDENT, documents, edition_2025=edition_2025
                )

    lines.append(f"</{_SVRL_PREFIX}:schematron-output>")
    return "\n".join(lines) + "\n"


def _plan(
    report: SchematronReport,
    documents: frozenset[XdmDocument],
) -> tuple[tuple[ActivePattern, tuple[_Firing, ...]], ...]:
    """Validate the native report shape and plan the standard SVRL hierarchy."""
    if not report.active_patterns:
        raise SchematronSerializationError(
            "the 2025 SVRL grammar requires at least one active-pattern or "
            "active-group in a normal report; the error-only root form is reserved "
            "for explicit error serialization"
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
                _validate_outcome(outcome, documents)
    return tuple(planned)


def _resolved_phase(report: SchematronReport) -> str | None:
    """Return the resolved phase identity, never a caller selector token.

    ``@phase`` is an ``xsd:NMTOKEN`` and an authored phase identifier is an
    ``xsd:ID`` (an NCName).  The XSD lexical check is XML NameChar-aware, so a
    value Python's word-character class would accept, such as ``p²``, is
    rejected before any output is returned; combining marks and connector
    punctuation that XML permits remain valid.  ``#ALL``/``#DEFAULT`` and an
    unresolved ``#ANY`` reach here as ``None`` and stay omitted.
    """
    phase = report.resolved_phase
    if phase is None:
        return None
    try:
        normalized: str | None = str(NCName(phase))
    except TypeError:
        normalized = None
    if normalized != phase:
        raise SchematronSerializationError(
            f"the resolved phase {phase!r} is not an xsd:NMTOKEN (an authored phase "
            "id is an xsd:NCName); a caller selector such as #ANY or #ALL cannot "
            "be serialized as @phase"
        )
    return phase


def _flags(flags: tuple[str, ...]) -> str | None:
    """Render a 2025 token-list flag attribute and reject malformed tokens."""
    if not flags:
        return None
    for token in flags:
        if not token or any(character.isspace() for character in token):
            raise SchematronSerializationError(
                f"the flag token {token!r} is not one XML Schema token; the SVRL "
                "flag attribute is a whitespace-separated token list"
            )
    return " ".join(flags)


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


def _firing_key(record: FiredRule | SchematronOutcome) -> tuple[object, ...]:
    """Return the native identity that pairs an outcome with its firing.

    The runtime assigns ``firing_id`` per firing.  A hand-built record without
    one falls back to the legacy outer-context and rule-id pair, which is
    unambiguous only when it occurs once in the group.
    """
    if record.firing_id is not None:
        return ("firing", record.firing_id)
    return ("legacy", id(record.context), record.rule_id)


def _plan_group(group: _Group | None) -> tuple[_Firing, ...]:
    """Pair a group's outcomes with their fired rules, or raise."""
    if group is None:
        return ()
    keys = [_firing_key(rule) for rule in group.fired]
    if len(set(keys)) != len(keys):
        duplicate = next(key for key in keys if keys.count(key) > 1)
        if duplicate[0] == "legacy":
            raise SchematronSerializationError(
                "two firings share one context and rule id but carry no firing "
                "identity; identifier-less group rules cannot be paired by order"
            )
        raise SchematronSerializationError(
            f"two fired rules share the firing identity {duplicate[1]!r}"
        )
    by_fire: dict[tuple[object, ...], list[SchematronOutcome]] = {}
    for outcome in group.outcomes:
        by_fire.setdefault(_firing_key(outcome), []).append(outcome)
    planned = [_Firing(rule, tuple(by_fire.pop(_firing_key(rule), ()))) for rule in group.fired]
    if by_fire:
        orphan = next(iter(by_fire.values()))[0]
        raise SchematronSerializationError(
            f"outcome {orphan.check_id!r} for pattern {orphan.pattern_id!r} "
            "has no matching fired rule"
        )
    return tuple(planned)


def _validate_outcome(outcome: SchematronOutcome, documents: frozenset[XdmDocument]) -> None:
    """Preflight every rich-text message and subject attached to one outcome."""
    _validate_message(outcome.message)
    for diagnostic in outcome.diagnostics:
        _validate_message(diagnostic.message)
    for property_value in outcome.properties:
        _validate_message(property_value.message)
    for subject in outcome.subjects:
        _require_subject_node(subject, documents)
    if not outcome.subjects:
        _require_subject_node(outcome.context, documents)
    _flags(outcome.flags)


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
    documents: frozenset[XdmDocument],
    *,
    edition_2025: bool,
) -> None:
    """Emit one failed assertion or successful report and its references."""
    tag = "failed-assert" if outcome.kind == _FAILED_ASSERT else "successful-report"
    _require_subject_node(outcome.primary_subject, documents)
    attributes = _attributes(
        ("test", outcome.test),
        ("location", node_location_path(outcome.primary_subject)),
        ("id", outcome.check_id),
        ("role", outcome.role),
        ("flag", _flags(outcome.flags)),
        ("severity", outcome.severity),
    )
    lines.append(f"{indent}<{_SVRL_PREFIX}:{tag}{attributes}>")
    for diagnostic in outcome.diagnostics:
        # The 2016 grammar has no role here: emitting it for any other schema
        # would make a report built from 2016 constructs invalid 2016 SVRL.
        role = diagnostic.role if edition_2025 else None
        lines.append(
            f"{indent}{_INDENT}<{_SVRL_PREFIX}:diagnostic-reference"
            f"{_attributes(('diagnostic', diagnostic.id), ('role', role))}>"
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


# -- explicit error serialization --------------------------------------------


def schematron_error_to_svrl(error: SchematronError) -> str:
    """Serialize one caught native error as a grammar-valid ``svrl:error``.

    This is the only API that turns an operational failure into SVRL; normal
    validation never catches an error into a report.  The result has the
    error-only root form the 2025 grammar allows: one root-level
    ``svrl:schematron-output`` with one ``svrl:error`` child.  Its required
    ``@document`` and ``@location`` come from the error's typed fields, never
    from its rendered message:

    - a compile error uses its schema occurrence's source as the document and
      that occurrence's element path as the location;
    - an evaluation error uses its owning instance document location and
      instance location;
    - a limit error, or any error without an occurrence, uses empty values,
      which the grammar permits only as the genuinely unknown address.

    ``@code`` is the preserved XSLT/XPath code when one exists.  The rendered
    message is escaped character content of the ``svrl:error`` element, not a
    ``svrl:text`` child (the 2025 grammar does not admit one there), and it is
    never reparsed.
    """
    if not isinstance(error, SchematronError):
        raise TypeError("schematron_error_to_svrl requires a SchematronError")
    document, location, code = _error_address(error)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    lines.append(f'<{_SVRL_PREFIX}:schematron-output xmlns:{_SVRL_PREFIX}="{SVRL_NS}">')
    attributes = _attributes(
        ("document", document),
        ("location", location),
        ("code", code),
    )
    text = str(error)
    if text:
        lines.append(
            f"{_INDENT}<{_SVRL_PREFIX}:error{attributes}>{_text(text)}</{_SVRL_PREFIX}:error>"
        )
    else:
        lines.append(f"{_INDENT}<{_SVRL_PREFIX}:error{attributes}/>")
    lines.append(f"</{_SVRL_PREFIX}:schematron-output>")
    return "\n".join(lines) + "\n"


def _error_address(error: SchematronError) -> tuple[str, str, str | None]:
    """Return the typed document, location, and code fields of one error."""
    if isinstance(error, SchematronEvaluationError):
        return (
            _required_document_text(error.document_uri),
            _location_text(error.location),
            error.code,
        )
    if isinstance(error, SchematronCompileError):
        location = error.location
        if location is None:
            return "", "", None
        return _required_document_text(location.source), _location_text(location), None
    return "", "", None


def _anyuri(value: str) -> str | None:
    """Return the normalized value when it is a legal XSD 1.0 anyURI."""
    try:
        return normalize_uri_reference(value)
    except TypeError:
        return None


def _document_attribute(uri: str | None) -> str | None:
    """Return an optional ``@document`` value in its representable form.

    The 2025 grammar types ``@document`` as ``xsd:anyURI``.  XSD 1.0 rejects a
    reference with an empty ``//`` authority, which includes the common
    ``file:///path`` form.  A local file URI is therefore represented by the
    same already-percent-encoded path with only that empty authority removed
    (``file:/tmp/a%20b.xml``), so a space stays ``%20`` rather than becoming
    ``%2520``.  The candidate is accepted only when it is a legal anyURI; a
    malformed file URI is omitted rather than rewritten into another identity.
    Non-file references are returned unchanged when legal and are never
    renamed to filesystem paths.  The native model and JSON keep the exact URI.
    """
    if uri is None:
        return None
    normalized = _anyuri(uri)
    if normalized is not None:
        return normalized
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme == "file" and not parts.netloc and parts.path:
        return _anyuri(f"file:{parts.path}")
    return None


def _required_document_text(uri: str | None) -> str:
    """Return a required ``svrl:error/@document`` value.

    The optional form's representable value is used when one exists.  Any
    other unrepresentable value falls back to the empty anyURI the grammar
    permits.  No path or identity is invented for a document that has none.
    """
    if uri is None:
        return ""
    return _document_attribute(uri) or ""


def _location_text(location: IssueLocation | None) -> str:
    """Render one structured occurrence as a path, or ``""`` when unknown."""
    if location is None:
        return ""
    path = "/".join(f"{step.name}[{step.index}]" for step in location.path)
    rendered = f"/{path}" if path else "/"
    return rendered if location.attribute is None else f"{rendered}/@{location.attribute}"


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
