"""Immutable Schematron source model over grounded XDM nodes.

The source model wraps the XDM tree instead of copying or rewriting it.  Each
:class:`SourceElement` retains the exact XDM element, its effective base URI,
its in-scope ``xml:lang``, its in-scope namespace bindings, its element
children, and its original source occurrence.  Later stages splice wrappers
and adjust their provenance; they never mutate the underlying XDM tree.

All collections are immutable: children and resources are tuples and
namespace bindings are exposed through a read-only mapping.  Expansion stages
overlay effective attribute values on the immutable XDM element instead of
rewriting it, so one admitted tree can supply several expanded views.

The compiled half of this module is the compiler's output.  It holds only
immutable definitions and handles owned by one
:class:`~pyxsd.xslt.expression_host.XsltExpressionHost`; evaluation state
belongs to a later validation session.  Every query, including message
``value-of`` and ``name`` paths, is compiled once, so a validator never
recompiles a schema expression.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import clark
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xslt.expression_host import (
    HostedAttributeValueTemplate,
    HostedExpression,
    HostedPattern,
    HostedSequenceType,
    HostedTextValueTemplate,
    LanguageVersion,
    XsltExpressionHost,
)

__all__ = [
    "ACTIVE_NAME",
    "ASSERT_NAME",
    "DIAGNOSTICS_NAME",
    "DIAGNOSTIC_NAME",
    "DIR_NAME",
    "EMPH_NAME",
    "EXTENDS_NAME",
    "GROUP_NAME",
    "INCLUDE_NAME",
    "LET_NAME",
    "LIBRARY_NAME",
    "NAME_NAME",
    "NS_NAME",
    "PARAM_NAME",
    "PATTERN_NAME",
    "PHASE_NAME",
    "PROPERTIES_NAME",
    "PROPERTY_NAME",
    "P_NAME",
    "REPORT_NAME",
    "RULES_NAME",
    "RULE_NAME",
    "SCHEMATRON_NS",
    "SCHEMA_NAME",
    "SPAN_NAME",
    "TITLE_NAME",
    "VALUE_OF_NAME",
    "CheckKind",
    "CompiledCheck",
    "CompiledDiagnostic",
    "CompiledLet",
    "CompiledMarkup",
    "CompiledMessagePart",
    "CompiledMetadata",
    "CompiledName",
    "CompiledParameter",
    "CompiledPattern",
    "CompiledPhase",
    "CompiledProperty",
    "CompiledRule",
    "CompiledSchema",
    "CompiledTemplateText",
    "CompiledText",
    "CompiledValueOf",
    "PatternKind",
    "SourceElement",
    "SourceSchema",
]

#: The ISO Schematron namespace shared by the supported editions.
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"

#: The accepted document root.
SCHEMA_NAME = clark(SCHEMATRON_NS, "schema")

#: The external-resource reference that splices a referenced element in place.
INCLUDE_NAME = clark(SCHEMATRON_NS, "include")

#: The rule extension that splices referenced rule contents without its wrapper.
EXTENDS_NAME = clark(SCHEMATRON_NS, "extends")

#: The rule element whose contents an external ``extends`` imports.
RULE_NAME = clark(SCHEMATRON_NS, "rule")

#: The pattern element that groups related rules.
PATTERN_NAME = clark(SCHEMATRON_NS, "pattern")

#: The parameter element that supplies an abstract-pattern value.
PARAM_NAME = clark(SCHEMATRON_NS, "param")

#: The assertion element whose test must hold.
ASSERT_NAME = clark(SCHEMATRON_NS, "assert")

#: The assertion element whose test records a finding when it holds.
REPORT_NAME = clark(SCHEMATRON_NS, "report")

#: The variable declaration element.
LET_NAME = clark(SCHEMATRON_NS, "let")

#: The message element that inserts an expression value.
VALUE_OF_NAME = clark(SCHEMATRON_NS, "value-of")

#: The message element that inserts a selected node name.
NAME_NAME = clark(SCHEMATRON_NS, "name")

#: The ISO/IEC 19757-3:2025 library root, admitted as a source of definitions
#: but never as a standalone validation schema.
LIBRARY_NAME = clark(SCHEMATRON_NS, "library")

#: The phase element that groups active patterns.
PHASE_NAME = clark(SCHEMATRON_NS, "phase")

#: The phase child that activates one pattern.
ACTIVE_NAME = clark(SCHEMATRON_NS, "active")

#: The diagnostics container.
DIAGNOSTICS_NAME = clark(SCHEMATRON_NS, "diagnostics")

#: One reusable diagnostic message.
DIAGNOSTIC_NAME = clark(SCHEMATRON_NS, "diagnostic")

#: The properties container.
PROPERTIES_NAME = clark(SCHEMATRON_NS, "properties")

#: One reusable property message.
PROPERTY_NAME = clark(SCHEMATRON_NS, "property")

#: The namespace-prefix declaration.
NS_NAME = clark(SCHEMATRON_NS, "ns")

#: The documentation title element.
TITLE_NAME = clark(SCHEMATRON_NS, "title")

#: The documentation paragraph element.
P_NAME = clark(SCHEMATRON_NS, "p")

#: The 2025 group container.
GROUP_NAME = clark(SCHEMATRON_NS, "group")

#: The 2025 abstract-rule container.
RULES_NAME = clark(SCHEMATRON_NS, "rules")

#: The emphasis message element.
EMPH_NAME = clark(SCHEMATRON_NS, "emph")

#: The direction message element.
DIR_NAME = clark(SCHEMATRON_NS, "dir")

#: The span message element.
SPAN_NAME = clark(SCHEMATRON_NS, "span")


@dataclass(frozen=True, slots=True)
class SourceElement:
    """One source element with its effective context and exact origin.

    ``element`` is the grounded XDM element this wrapper describes.
    ``base_uri`` is that element's XDM base URI after every in-scope
    ``xml:base`` is applied.  ``language`` is the nearest in-scope
    ``xml:lang`` value, or ``None`` when no language applies.  ``namespaces``
    holds the element's in-scope bindings, including ``xml``.  ``children``
    contains only element children, in document order, as wrappers; other
    child nodes remain reachable through ``element``.  ``origin`` is the exact
    source occurrence of the original XDM element and is independent of any
    later base-URI or language fixup.

    Include resolution keeps ``base_uri`` from the resource that supplied the
    element, so references written inside it still resolve against their own
    document.  A contents-only splice gives an imported declaration's children
    that declaration's language.  A fragment include keeps the included
    element's effective source language, including one inherited from its
    source ancestors, rather than the inclusion point's; an explicit value
    (including an empty reset) always wins.  ``origin`` always names the
    original occurrence.

    ``attribute_overrides`` carries effective attribute values that later
    stages produce without rewriting the XDM element, such as a substituted
    query expression, and ``removed_attributes`` names authored attributes an
    expansion consumed.  Read attributes through :meth:`attribute` so neither
    an overlay nor a removal is bypassed; the underlying element remains the
    admitted source.
    """

    element: XdmNode
    base_uri: str | None
    language: str | None
    namespaces: Mapping[str, str]
    children: tuple[SourceElement, ...]
    origin: IssueLocation | None
    attribute_overrides: Mapping[str, str] = field(default_factory=dict)
    removed_attributes: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "namespaces", MappingProxyType(dict(self.namespaces)))
        object.__setattr__(self, "children", tuple(self.children))
        object.__setattr__(
            self, "attribute_overrides", MappingProxyType(dict(self.attribute_overrides))
        )
        object.__setattr__(self, "removed_attributes", frozenset(self.removed_attributes))

    def attribute(self, name: str) -> str | None:
        """Return the effective attribute value, preferring an override.

        ``name`` is the expanded name an XDM attribute lookup accepts.  A
        removed attribute is ``None``, as is one the element never carried; an
        explicitly empty value is ``""``.
        """
        if name in self.attribute_overrides:
            return self.attribute_overrides[name]
        if name in self.removed_attributes:
            return None
        attribute = self.element.attribute(name)
        return None if attribute is None else attribute.string_value


@dataclass(frozen=True, slots=True)
class SourceSchema:
    """One admitted schema source and the resources that supplied it.

    ``root`` is the wrapped document element.  ``resources`` retains each
    admitted XDM document, including its original bytes through
    :attr:`~pyxsd.xdm.nodes.XdmDocument.source_index`, so later stages can
    resolve and report against the same revision without reparsing.

    ``xml_ids`` is the XML-ID registry expansion observed, including
    identifiers that exist only on abstract definitions it then removed.  Each
    entry pairs the identifier with the identity of its XDM element and its
    source occurrence, so compilation can reject a duplicate without treating a
    node both stages saw as two definitions.  ``dead_definitions`` retains the
    abstract patterns, ``rules`` containers, and unused pattern-local abstract
    rules that expansion removed, so compilation can still validate their
    structure and queries instead of accepting a malformed definition merely
    because it was never instantiated.
    """

    root: SourceElement
    resources: tuple[XdmDocument, ...]
    xml_ids: tuple[tuple[str, int, IssueLocation | None], ...] = ()
    dead_definitions: tuple[SourceElement, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "resources", tuple(self.resources))
        object.__setattr__(self, "xml_ids", tuple(self.xml_ids))
        object.__setattr__(self, "dead_definitions", tuple(self.dead_definitions))


@dataclass(frozen=True, slots=True)
class CompiledLet:
    """One lexical variable declaration compiled into the expression host.

    ``value`` is the compiled query of a ``let/@value`` declaration.
    ``content`` holds the foreign element wrappers of a declaration whose
    value is element content, in which case ``value`` is ``None``.  Exactly
    one of the two is present.  ``name`` is the unprefixed variable name and
    ``origin`` is the declaration element's exact source occurrence.
    ``as_type`` is the hosted sequence type an XSLT 2.0/3.0 ``let/@as``
    declares; a validation coerces the evaluated value with it before binding
    the variable.  It is ``None`` for an untyped declaration.
    ``content_parent`` is the ``let`` element whose children supply a content
    value, including text-only content that ``content`` (element wrappers)
    cannot represent.
    """

    name: str
    value: HostedExpression | None
    content: tuple[SourceElement, ...]
    origin: IssueLocation | None
    as_type: HostedSequenceType | None = None
    content_parent: XdmNode | None = None


@dataclass(frozen=True, slots=True)
class CompiledParameter:
    """One schema-level external parameter and its compiled default.

    ``name`` is the unqualified NCName the authored ``sch:param/@name``
    declares.  ``value`` is the compiled ``@value`` query fragment, evaluated
    at the validation's primary instance root after every earlier parameter.
    ``origin`` is the declaration's exact source occurrence, so a default or
    coercion failure carries the declaration that caused it.
    """

    name: str
    value: HostedExpression
    origin: IssueLocation | None


@dataclass(frozen=True, slots=True)
class CompiledText:
    """Literal text inside a check, diagnostic, or property message."""

    text: str


@dataclass(frozen=True, slots=True)
class CompiledTemplateText:
    """Message text compiled as one XSLT 3.0 text value template.

    The implementation-defined 2025 option expands message text under the
    ``xslt3`` binding.  The handle evaluates at the rule context with the
    rule's variables and retains the text node's source occurrence.
    """

    template: HostedTextValueTemplate
    origin: IssueLocation | None


@dataclass(frozen=True, slots=True)
class CompiledMetadata:
    """One dynamic ``@flag``, ``@role``, or ``@severity`` value.

    ``literal`` carries a value that is neither a variable reference nor an
    attribute value template.  ``template`` carries every dynamic form,
    including an authored exact ``$name`` reference compiled as the equivalent
    ``{$name}`` attribute value template.  A validation resolves the member to
    one string at the context the owning pattern, group, rule, check,
    diagnostic, or property declares.
    """

    literal: str | None
    template: HostedAttributeValueTemplate | None = None


@dataclass(frozen=True, slots=True)
class CompiledValueOf:
    """A message ``value-of`` whose selection is compiled once."""

    select: HostedExpression
    origin: IssueLocation | None


@dataclass(frozen=True, slots=True)
class CompiledName:
    """A message ``name`` with its optional, compiled path query."""

    path: HostedExpression | None
    origin: IssueLocation | None


@dataclass(frozen=True, slots=True)
class CompiledMarkup:
    """One message element, such as ``emph``, ``dir``, or foreign markup.

    ``name`` is an expanded name and ``attributes`` carries expanded
    attribute names in document order.  The part tree preserves the authored
    message structure for native outcomes and SVRL without reparsing.
    """

    name: str
    attributes: tuple[tuple[str, str], ...]
    children: tuple[CompiledMessagePart, ...]
    origin: IssueLocation | None


CompiledMessagePart = (
    CompiledText | CompiledTemplateText | CompiledValueOf | CompiledName | CompiledMarkup
)

#: The two outcome-producing check kinds.
CheckKind = Literal["assert", "report"]


@dataclass(frozen=True, slots=True)
class CompiledCheck:
    """One compiled ``assert`` or ``report``.

    ``test`` is evaluated in the rule context; ``subject`` optionally narrows
    the reported nodes.  ``message`` is the compiled part tree, and
    ``diagnostic_ids``/``property_ids`` name reusable messages on
    :class:`CompiledSchema`.  ``kind`` distinguishes a failed assertion from
    a successful report.  ``role``, ``flag``, and ``severity`` retain their
    compiled forms: a literal string, a direct variable reference, or an
    attribute value template, each resolved at the rule context.
    """

    kind: CheckKind
    test: HostedExpression
    id: str | None
    subject: HostedExpression | None
    message: tuple[CompiledMessagePart, ...]
    diagnostic_ids: tuple[str, ...]
    property_ids: tuple[str, ...]
    origin: IssueLocation | None
    language: str | None
    role: CompiledMetadata | None
    flag: CompiledMetadata | None
    severity: CompiledMetadata | None
    see: str | None
    fpi: str | None
    icon: str | None


@dataclass(frozen=True, slots=True)
class CompiledRule:
    """One concrete rule with its lexical variables and checks.

    ``context`` is an XSLT match pattern.  ``lets`` are scoped to the rule and
    are evaluated at the matched context node in lexical order before any
    check.  ``subject`` is the rule-level subject path, when authored.
    ``visit_each`` is the compiled 2025 ``@visit-each`` expression.  A
    validation evaluates it once at the outer matched context, after the rule's
    lets, and evaluates every check once for each returned item with that item
    as the assertion focus.  ``None`` keeps the classic behavior of evaluating
    checks directly at the matched context.
    """

    id: str | None
    context: HostedPattern
    subject: HostedExpression | None
    lets: tuple[CompiledLet, ...]
    checks: tuple[CompiledCheck, ...]
    origin: IssueLocation | None
    role: CompiledMetadata | None
    flag: CompiledMetadata | None
    visit_each: HostedExpression | None = None


#: The two rule containers in native schema order: an ordinary pattern and an
#: ISO/IEC 19757-3:2025 independent rule group.
PatternKind = Literal["pattern", "group"]


@dataclass(frozen=True, slots=True)
class CompiledPattern:
    """One concrete pattern or group in lexical schema order.

    ``documents`` is the compiled subordinate-document query evaluated at the
    original instance root.  ``lets`` are container-level variables; they are
    global in the 2016-compatible core and therefore visible to later
    containers as well as to every rule of this container.  A validator
    evaluates them at the instance root in schema order.

    ``kind`` is ``"pattern"`` for an ordinary pattern and ``"group"`` for a
    2025 independent rule group.  An ordinary pattern keeps per-pattern
    first-rule-wins matching at a node; every matching rule of a group fires
    independently.  The default keeps the pre-group constructor call shape.

    ``title`` is the container's first direct ``sch:title`` string value,
    including an explicitly empty one, or ``None`` when it has no title.
    ``role`` is the compiled ``@role`` metadata: a literal, a direct variable
    reference, or an attribute value template resolved once at the supplied
    original instance root with the container's variables, then reported on
    every active-set record for that container.  ``documents_source`` is the
    lexical ``@documents`` query source when the container declares one, even
    when that query selects no documents; it is not the loaded document URI.
    The three are metadata for the 2025 ``svrl:active-pattern`` and
    ``svrl:active-group`` attributes; they never affect rule matching.
    """

    id: str | None
    documents: HostedExpression | None
    lets: tuple[CompiledLet, ...]
    rules: tuple[CompiledRule, ...]
    origin: IssueLocation | None
    kind: PatternKind = "pattern"
    title: str | None = None
    role: CompiledMetadata | None = None
    documents_source: str | None = None


@dataclass(frozen=True, slots=True)
class CompiledPhase:
    """One declared phase.

    ``patterns`` holds the active pattern identifiers in lexical pattern
    order, regardless of the order of the authored ``active`` references.
    ``lets`` are evaluated at the instance root after schema-level variables
    and before pattern variables whenever this phase is selected.

    ``when`` is the compiled 2025 ``@when`` condition, evaluated as an
    effective boolean value at the original primary instance root with every
    schema parameter and schema-level root variable.  A validation consults it
    only when selecting a phase dynamically (``#ANY``); an explicitly named
    phase and a ``#DEFAULT`` resolving to a declared ``defaultPhase`` never
    evaluate it.  A phase without ``when`` is not a ``#ANY`` candidate at all;
    when no declared ``when`` is true, every pattern is active.

    ``from_`` is the compiled 2025 ``@from`` root selection, evaluated once at
    the supplied original instance root with the same parameters and
    variables.  It bounds the original document's candidate roots without
    restricting XPath navigation from inside rules, and it never applies to
    documents admitted through ``pattern/@documents``.  A validation uses it
    only when the phase was selected by name or by ``#DEFAULT`` through
    ``defaultPhase``.  ``origin`` is the phase element's occurrence, which
    locates a static or dynamic failure in either expression.
    """

    id: str
    patterns: tuple[str, ...]
    lets: tuple[CompiledLet, ...]
    origin: IssueLocation | None
    when: HostedExpression | None = None
    from_: HostedExpression | None = None


@dataclass(frozen=True, slots=True)
class CompiledDiagnostic:
    """One reusable diagnostic message, compiled once."""

    id: str
    message: tuple[CompiledMessagePart, ...]
    origin: IssueLocation | None
    language: str | None
    role: CompiledMetadata | None


@dataclass(frozen=True, slots=True)
class CompiledProperty:
    """One reusable property message, compiled once."""

    id: str
    message: tuple[CompiledMessagePart, ...]
    origin: IssueLocation | None
    language: str | None
    role: CompiledMetadata | None
    scheme: str | None


@dataclass(frozen=True, slots=True)
class CompiledSchema:
    """One immutable compiled Schematron schema.

    The value is safe to share: it holds no per-instance state, and every
    handle belongs to ``host``.  A validation opens a fresh session on that
    host and evaluates the stored definitions.

    ``query_binding`` is the effective binding name in lower case (``xslt``
    when the schema omits one) and ``xslt_version`` is the host's selected
    language profile.  ``default_phase`` is the authored ``defaultPhase`` or
    ``None``.  ``title`` is the authored schema root's first ``sch:title``
    string value, including an explicitly empty value, or ``None`` when the
    schema has no title.  An imported library's or extends target's title is
    prose about that resource and is never substituted.  ``schema_version`` is the authored ``schemaVersion`` attribute,
    including an explicitly empty value, or ``None`` when it is absent.
    ``schematronEdition`` is the normalized ``schematronEdition`` attribute
    (surrounding whitespace stripped), or ``None`` when it is absent; the only
    accepted value is ``"2025"``.
    ``root_lets`` are schema-level variables; pattern-level variables remain
    on their patterns.  A validator evaluates schema parameters, then root
    lets, then the selected phase's lets, then every pattern's lets in lexical
    order, before matching rules.  ``parameters`` holds the schema-level
    external parameter declarations in lexical order; a validation supplies
    optional session-local overrides for them.  ``parameter_type`` is the
    cached hosted ``item()*`` sequence type those overrides are converted
    through; it is compiled once with the schema.
    """

    query_binding: str
    xslt_version: LanguageVersion
    default_phase: str | None
    title: str | None
    schema_version: str | None
    schematronEdition: str | None
    phases: Mapping[str, CompiledPhase]
    patterns: tuple[CompiledPattern, ...]
    root_lets: tuple[CompiledLet, ...]
    namespaces: Mapping[str, str]
    host: XsltExpressionHost = field(repr=False, compare=False)
    diagnostics: Mapping[str, CompiledDiagnostic]
    properties: Mapping[str, CompiledProperty]
    parameters: Mapping[str, CompiledParameter] = field(default_factory=dict)
    parameter_type: HostedSequenceType | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "phases", MappingProxyType(dict(self.phases)))
        object.__setattr__(self, "patterns", tuple(self.patterns))
        object.__setattr__(self, "root_lets", tuple(self.root_lets))
        object.__setattr__(self, "namespaces", MappingProxyType(dict(self.namespaces)))
        object.__setattr__(self, "diagnostics", MappingProxyType(dict(self.diagnostics)))
        object.__setattr__(self, "properties", MappingProxyType(dict(self.properties)))
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))
