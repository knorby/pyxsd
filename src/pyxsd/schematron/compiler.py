"""Semantic compilation of an expanded Schematron source schema.

Compilation consumes the immutable, resource-closed, abstract-expanded
:class:`~pyxsd.schematron.ir.SourceSchema` from the earlier stages and returns
an immutable :class:`~pyxsd.schematron.ir.CompiledSchema`.  It performs every
static check the native validator must not repeat: identifiers and references,
namespace-prefix declarations, lexical variable visibility, query-binding and
edition gates, structural checks and selected query attributes on unused
abstract definitions, and explicit rejection of what this processor does not
implement: XQuery and XPath-only query bindings, unsupported XSLT declarations,
and edition values other than the defined 2025 token.  XML IDs from definitions
that expansion removed still join the same registry as retained ones.

Every query is compiled once through the internal
:class:`~pyxsd.xslt.expression_host.XsltExpressionHost`.  Rule contexts are
compiled as XSLT match patterns; every other query is a hosted expression.
Under XSLT 2.0/3.0, ``sch:let/@as`` compiles to a hosted sequence type and
top-level ``sch:param`` defaults compile as schema-scope expressions. Check
``flag``/``role``/``severity`` values compile to literal, variable, or
attribute value template forms, and XSLT 3.0 message text compiles to hosted
text value templates. Top-level foreign XSLT declarations become one in-memory
library module, so
keys, stylesheet functions, global variables and parameters, decimal formats,
accumulators, imported schemas, and templates behave as they do in a
stylesheet, subject to the selected query binding's XSLT profile.

A compile failure is not an instance verdict.  :class:`SchematronCompileError`
carries the responsible source occurrence, and host static errors are wrapped
with that occurrence and retained as the cause.  A resource policy's refusal
of a module the host library imports is not an XSLT failure: it keeps its own
:class:`~pyxsd.resource_policy.ResourcePolicyError` category, as a refused
``sch:include`` does.  An exhausted ``max_expressions`` budget raises
:class:`SchematronLimitError` with the ``compile`` stage.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import NoReturn, cast
from xml.etree import ElementTree as ET

from elementpath.helpers import is_ncname

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import NamespaceContext
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    ResourcePolicyError,
    ResourcePurpose,
)
from pyxsd.schematron.errors import SchematronCompileError
from pyxsd.schematron.ir import (
    ACTIVE_NAME,
    ASSERT_NAME,
    DIAGNOSTIC_NAME,
    DIAGNOSTICS_NAME,
    DIR_NAME,
    EMPH_NAME,
    EXTENDS_NAME,
    GROUP_NAME,
    INCLUDE_NAME,
    LET_NAME,
    NAME_NAME,
    NS_NAME,
    P_NAME,
    PARAM_NAME,
    PATTERN_NAME,
    PHASE_NAME,
    PROPERTIES_NAME,
    PROPERTY_NAME,
    REPORT_NAME,
    RULE_NAME,
    RULES_NAME,
    SCHEMATRON_NS,
    SPAN_NAME,
    TITLE_NAME,
    VALUE_OF_NAME,
    CheckKind,
    CompiledCheck,
    CompiledDiagnostic,
    CompiledLet,
    CompiledMarkup,
    CompiledMessagePart,
    CompiledMetadata,
    CompiledName,
    CompiledParameter,
    CompiledPattern,
    CompiledPhase,
    CompiledProperty,
    CompiledRule,
    CompiledSchema,
    CompiledTemplateText,
    CompiledText,
    CompiledValueOf,
    PatternKind,
    SourceElement,
    SourceSchema,
)
from pyxsd.schematron.limits import SchematronBudgetCounter, SchematronCompileLimits, _stage_counter
from pyxsd.schematron.resources import _require_validation_root
from pyxsd.xdm.nodes import NodeKind, XdmNode
from pyxsd.xslt.compiler.context import XSLT_NS
from pyxsd.xslt.errors import XsltStaticError
from pyxsd.xslt.expression_host import (
    HostedExpression,
    HostedPattern,
    HostedSequenceType,
    HostedTextValueTemplate,
    HostScope,
    HostVariable,
    LanguageVersion,
    XsltExpressionHost,
)

__all__ = ["compile_expanded"]

#: Supported query bindings and the XSLT language profile each selects.
_SUPPORTED_BINDINGS: Mapping[str, LanguageVersion] = {
    "xslt": "1.0",
    "xslt2": "2.0",
    "xslt3": "3.0",
}

#: Reserved binding names this core recognizes but does not implement.  They
#: fail as unsupported; any other unrecognized name fails as unknown.  Neither
#: falls back to XPath or XSLT.
_KNOWN_UNSUPPORTED_BINDINGS = frozenset(
    {"xpath", "xpath2", "xpath3", "xquery", "xquery3", "xquery30", "xquery31", "stx", "exslt"}
)

#: Prefixes the expression host supplies itself or that XML reserves.
_RESERVED_PREFIXES = frozenset({"xml", "xmlns", "xsl", "xs", "fn"})

#: Host-supplied prefixes a schema may redeclare only for the host's own URI:
#: the declaration then names the same namespace the host would supply, as
#: upstream EN 16931 rules do for ``xs``. Any other URI would shadow the host.
_HOST_PREFIX_URIS = {
    "xs": "http://www.w3.org/2001/XMLSchema",
    "fn": "http://www.w3.org/2005/xpath-functions",
}


def compile_expanded(
    schema: SourceSchema,
    *,
    query_binding: str | None = None,
    resource_policy: ResourcePolicy | None = None,
    limits: SchematronCompileLimits | None = None,
    counter: SchematronBudgetCounter | None = None,
) -> CompiledSchema:
    """Compile one expanded Schematron source model.

    ``schema`` must already be resource-closed and abstract-expanded by
    :func:`~pyxsd.schematron.resources.resolve_resources` and
    :func:`~pyxsd.schematron.expand.expand_abstract`.  Attributes are read
    through :meth:`~pyxsd.schematron.ir.SourceElement.attribute`, so substituted
    abstract-pattern values and consumed attributes apply.

    ``query_binding`` overrides ``schema/@queryBinding`` when given.  The
    effective binding is case-insensitive: ``xslt`` selects XSLT 1.0 and is
    the default, ``xslt2`` selects 2.0, and ``xslt3`` selects 3.0.  Any other
    binding raises :class:`~pyxsd.schematron.errors.SchematronCompileError`;
    there is no fallback.

    Top-level ``xsl:*`` declaration elements are compiled into the host's
    in-memory library module.  The set is the declarations supported by the
    XSLT host: keys, functions, variables, parameters, decimal formats,
    accumulators, imported schemas, templates where a hosted function can reach
    them, and the declarations that compose the library.  A construct or
    profile the XSLT engine does not implement, or an unreachable declaration,
    fails with the host's static error.  ``resource_policy`` authorizes the
    modules those declarations import or include: a refused module read raises
    :class:`~pyxsd.resource_policy.ResourcePolicyError` unchanged, while any
    other static failure of the declarations raises
    :class:`~pyxsd.schematron.errors.SchematronCompileError`.

    ``limits.max_expressions`` counts every compiled rule context and
    ``visit-each`` expression, pattern or group ``documents`` query, variable
    value, schema-parameter default, sequence type, check test and subject,
    message ``value-of``/``name`` path, XSLT 3.0 text value template, and
    dynamic ``flag``/``role``/``severity`` (including a pattern or group role)
    attribute value template.  The listed expression attributes in unused
    abstract definitions are compiled by a validation-only pass and charged
    too; their ``let/@as`` sequence types, abstract ``sch:param/@value``
    fragments, and dynamic metadata attribute value templates are not compiled
    until the definition is used.  A limit failure raises
    :class:`~pyxsd.schematron.errors.SchematronLimitError`.

    ``counter`` is the compile-stage counter the preceding resolution and
    expansion stages already charged.  It observes the same ``limits`` value,
    so a pipeline passes one counter through every stage.  Supply either
    ``limits`` or ``counter``, never both.

    The result is immutable and holds no per-instance state.  A validation
    opens a fresh session on :attr:`CompiledSchema.host`.

    ``schema`` must have a ``sch:schema`` root.  A ``sch:library`` source is
    admitted for inclusion but is not a standalone validation schema, so it
    raises :class:`~pyxsd.schematron.errors.SchematronCompileError` with the
    library's occurrence.
    """
    _require_validation_root(schema.root)
    counter = _stage_counter(limits, counter, "compile")
    return _Compiler(schema, query_binding, resource_policy, counter).compile()


class _Compiler:
    """One semantic compilation pass over one expanded source model."""

    def __init__(
        self,
        schema: SourceSchema,
        query_binding: str | None,
        resource_policy: ResourcePolicy | None,
        counter: SchematronBudgetCounter,
    ) -> None:
        self._root = schema.root
        self._requested_binding = query_binding
        self._resource_policy = resource_policy
        self._counter = counter
        self._binding = "xslt"
        self._version: LanguageVersion = "1.0"
        self._edition: str | None = None
        self._namespaces: dict[str, str] = {}
        self._declarations: list[XdmNode] = []
        self._phases: dict[str, SourceElement] = {}
        self._active: dict[str, tuple[str, ...]] = {}
        self._patterns: list[SourceElement] = []
        self._pattern_ids: dict[str, SourceElement] = {}
        self._pattern_order: list[str] = []
        self._checks: list[SourceElement] = []
        self._diagnostic_wrappers: dict[str, SourceElement] = {}
        self._property_wrappers: dict[str, SourceElement] = {}
        self._has_diagnostics = False
        self._has_properties = False
        self._ids: dict[str, int] = {}
        self._expanded_ids: dict[str, tuple[int, IssueLocation | None]] = {
            identifier: (identity, origin) for identifier, identity, origin in schema.xml_ids
        }
        self._dead_definitions = schema.dead_definitions
        self._check_references: dict[int, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        self._parameter_wrappers: dict[str, SourceElement] = {}
        self._all_let_names: set[str] = set()
        self._host: XsltExpressionHost | None = None
        self._global_variables: dict[str, HostVariable] = {}
        self._conflicted_variables: set[str] = set()

    def compile(self) -> CompiledSchema:
        """Validate the source, build the host, and compile every definition."""
        self._binding, self._version = self._resolve_binding()
        self._edition = self._validate_edition()
        self._validate_source()
        self._host = self._compile_host()
        self._validate_dead_queries()
        return self._build_schema()

    # -- static validation ----------------------------------------------------

    def _resolve_binding(self) -> tuple[str, LanguageVersion]:
        """Resolve the effective query binding and its XSLT profile."""
        declared = (
            self._requested_binding
            if self._requested_binding is not None
            else self._root.attribute("queryBinding")
        )
        if declared is None:
            return "xslt", "1.0"
        normalized = declared.strip().lower()
        if not normalized:
            _fail("the queryBinding attribute must not be empty", self._root)
        version = _SUPPORTED_BINDINGS.get(normalized)
        if version is not None:
            return normalized, version
        if normalized in _KNOWN_UNSUPPORTED_BINDINGS:
            _fail(
                f"the query binding {normalized!r} is known but is not supported "
                "by this compiler core",
                self._root,
            )
        _fail(f"unknown query binding {normalized!r}", self._root)

    def _validate_edition(self) -> str | None:
        """Accept the defined 2025 edition value and reject every other one.

        The returned value is normalized by stripping surrounding whitespace,
        so a padded authored value and its canonical spelling compile to the
        same metadata.
        """
        edition = self._root.attribute("schematronEdition")
        if edition is None:
            return None
        normalized = edition.strip()
        if normalized != "2025":
            _fail(
                f"unsupported Schematron edition {edition!r}; the only defined "
                "schematronEdition value is '2025'",
                self._root,
            )
        return normalized

    def _validate_source(self) -> None:
        """Validate the complete source tree before any expression compiles."""
        self._validate_id(self._root)
        diagnostics_seen = False
        properties_seen = False
        for child in self._root.children:
            name = _name(child)
            if child.element.namespace_uri == XSLT_NS:
                self._declarations.append(child.element)
                continue
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            if name in (TITLE_NAME, P_NAME):
                self._validate_id(child)
            elif name == NS_NAME:
                self._validate_namespace(child)
            elif name == LET_NAME:
                self._validate_let(child)
                self._hoist_let(child)
            elif name == PHASE_NAME:
                self._validate_phase(child)
            elif name in (PATTERN_NAME, GROUP_NAME):
                self._validate_pattern(child)
                if name == PATTERN_NAME:
                    self._collect_global_variables(child)
            elif name == DIAGNOSTICS_NAME:
                if diagnostics_seen:
                    _fail(
                        "a schema may contain only one sch:diagnostics section; the "
                        "2025 in-place composition model splices an imported library's "
                        "section beside this schema's own (or another library's), and "
                        "the grammar permits exactly one section",
                        child,
                    )
                diagnostics_seen = True
                self._has_diagnostics = True
                self._validate_diagnostics(child)
            elif name == PROPERTIES_NAME:
                if properties_seen:
                    _fail(
                        "a schema may contain only one sch:properties section; the "
                        "2025 in-place composition model splices an imported library's "
                        "section beside this schema's own (or another library's), and "
                        "the grammar permits exactly one section",
                        child,
                    )
                properties_seen = True
                self._has_properties = True
                self._validate_properties(child)
            elif name == RULES_NAME:
                _fail("an unresolved sch:rules container remained in the expanded schema", child)
            elif name == PARAM_NAME:
                self._validate_parameter(child)
            elif name == INCLUDE_NAME:
                _fail("an unresolved sch:include remained in the expanded schema", child)
            elif name == EXTENDS_NAME:
                _fail("an unresolved sch:extends remained in the expanded schema", child)
            else:
                _fail(f"unknown Schematron element sch:{_local(child)} at schema level", child)

        if not self._patterns:
            _fail("a Schematron schema requires at least one pattern", self._root)
        self._validate_dead_structure()
        self._validate_references()

    def _validate_dead_structure(self) -> None:
        """Validate the structure of definitions that no instance uses.

        An abstract pattern, a ``rules`` container, and an unused pattern-local
        abstract rule are removed by expansion.  Their identifiers, elements,
        messages, and check identifiers are still schema content, so they are
        validated even when the schema never instantiates them.
        """
        for definition in self._dead_definitions:
            name = _name(definition)
            if name in (PATTERN_NAME, GROUP_NAME):
                self._validate_pattern(definition, dead=True)
            elif name == RULES_NAME:
                self._validate_rules_container(definition)
            else:
                # Pattern-local abstract rules are the only other kind the
                # expander collects and removes.
                self._validate_rule(definition, dead=True, global_id=False)

    def _validate_dead_queries(self) -> None:
        """Compile the listed expression attributes in removed definitions.

        The pass compiles the listed expression attributes: pattern
        ``documents``, rule ``context``/``subject``/``visit-each``, let
        ``value``, check ``test``/``subject``, and message parts.  It does not
        compile ``let/@as`` sequence types, an abstract ``param/@value``
        fragment, or dynamic ``flag``/``role``/``severity`` attribute value
        templates; a used definition is compiled in full by the regular pass,
        which remains authoritative.

        The query scope of a definition that is never instantiated cannot be
        known exactly: its concrete position, and so its visible phase and
        pattern variables, do not exist.  Every declared variable name is
        therefore visible for this pass.  That over-approves visibility, so an
        undeclared ``$name`` in a dead definition is not reported; the compiled
        attributes still receive their normal syntax, prefix, function, and
        operator errors.
        """
        if not self._dead_definitions:
            return
        visible = frozenset(
            self._all_let_names | _referenced_variable_names(self._dead_definitions)
        )
        for definition in self._dead_definitions:
            stack = [definition]
            while stack:
                wrapper = stack.pop()
                if wrapper.element.namespace_uri != SCHEMATRON_NS:
                    continue
                name = _name(wrapper)
                if name in (PATTERN_NAME, GROUP_NAME):
                    if wrapper.attribute("documents") is not None:
                        self._expression(wrapper, "documents", visible, "unused pattern documents")
                elif name == RULE_NAME:
                    if wrapper.attribute("context") is not None:
                        self._pattern(wrapper, "context", visible, "unused rule context")
                    if wrapper.attribute("subject") is not None:
                        self._expression(wrapper, "subject", visible, "unused rule subject")
                    if wrapper.attribute("visit-each") is not None:
                        self._expression(wrapper, "visit-each", visible, "unused rule visit-each")
                elif name == LET_NAME:
                    if wrapper.attribute("value") is not None:
                        self._expression(wrapper, "value", visible, "unused let value")
                elif name in (ASSERT_NAME, REPORT_NAME):
                    self._expression(wrapper, "test", visible, "unused check test")
                    if wrapper.attribute("subject") is not None:
                        self._expression(wrapper, "subject", visible, "unused check subject")
                    # Compiles value-of, name, and any XSLT 3.0 text value
                    # templates; its result is discarded.
                    self._compile_message(wrapper, visible)
                    continue
                stack.extend(wrapper.children)

    def _hoist_let(self, wrapper: SourceElement) -> None:
        """Hoist one ``let`` to a host global with its lexical context.

        The variable carries its declaration-site namespaces, ``as``
        type, and base URI, so its ``select`` resolves in the library
        exactly as it would lexically at the declaration site (including
        references to other hoisted lets). A name declared with any
        conflicting context is not hoisted: it remains usable only
        lexically, exactly as without hoisting.
        """
        name = wrapper.attribute("name")
        value = wrapper.attribute("value")
        if name is None or value is None or name in self._conflicted_variables:
            return
        variable = HostVariable(
            name,
            value,
            namespaces=dict(wrapper.element.in_scope_namespaces),
            as_type=wrapper.attribute("as"),
            base_uri=wrapper.base_uri,
        )
        existing = self._global_variables.get(name)
        if existing is not None and existing != variable:
            del self._global_variables[name]
            self._conflicted_variables.add(name)
            return
        self._global_variables[name] = variable

    def _hoistable_variables(self) -> dict[str, HostVariable]:
        """Prune hoisted lets whose selects need non-hoisted variables.

        A hoisted ``xsl:variable`` select may reference only other
        hoisted lets: schema parameters and lexical lets stay available
        to hosted expressions through their scopes, but they are not
        library globals, so a let that references one cannot move into
        the library (it would fail there with an undeclared variable).
        Pruning is a fixpoint over textual ``$name`` references; a
        reference inside a string literal can only over-prune, never
        hoist a variable into a scope where it cannot resolve.
        """
        keep = dict(self._global_variables)
        if any(variable.as_type is not None for variable in keep.values()):
            # An invalid ``as`` type must fail at its declaration during
            # lexical compilation, not inside the synthesized library
            # variable (whose location would point at the library), so
            # uncompilable types are pruned back to lexical handling.
            checker = XsltExpressionHost.compile(
                version=self._version, base_uri=self._root.base_uri
            )
            for name, variable in list(keep.items()):
                if variable.as_type is None:
                    continue
                try:
                    checker.sequence_type(
                        variable.as_type,
                        scope=HostScope(namespaces=variable.namespaces, base_uri=variable.base_uri),
                    )
                except Exception:
                    del keep[name]
        changed = True
        while changed:
            changed = False
            for name, variable in list(keep.items()):
                references = set(re.findall(r"\$([A-Za-z_][\w.\-]*(?::[^\s$]+)?)", variable.select))
                if any(":" in reference or reference not in keep for reference in references):
                    del keep[name]
                    changed = True
        return keep

    def _collect_global_variables(self, pattern: SourceElement) -> None:
        """Hoist ``let`` variables of a rule-less pattern to host globals.

        A pattern without rules exists only to declare variables (the
        KoSIT ``variable-pattern`` idiom). Embedded top-level XSLT
        functions reference those lets as globals, so the host library
        receives them as ``xsl:variable`` declarations.
        """
        if any(_name(child) == RULE_NAME for child in pattern.children):
            return
        for child in pattern.children:
            if _name(child) != LET_NAME:
                continue
            self._hoist_let(child)

    def _validate_namespace(self, wrapper: SourceElement) -> None:
        """Validate one ``sch:ns`` declaration and add its binding."""
        prefix = wrapper.attribute("prefix")
        if prefix is None:
            _fail("a namespace declaration requires a prefix", wrapper)
        _require_ncname(prefix, wrapper, "namespace prefix")
        uri = wrapper.attribute("uri")
        if uri is None:
            _fail("a namespace declaration requires a uri", wrapper)
        if prefix in _RESERVED_PREFIXES and _HOST_PREFIX_URIS.get(prefix) != uri:
            _fail(f"the namespace prefix {prefix!r} is reserved", wrapper)
        if prefix in self._namespaces:
            _fail(f"duplicate namespace prefix {prefix!r}", wrapper)
        self._namespaces[prefix] = uri

    def _validate_id(self, wrapper: SourceElement, *, definition: bool = False) -> None:
        """Validate and register an ``id`` when the element carries one.

        A leaf copied by abstract expansion keeps one XDM node and may appear
        in several concrete rules, so the same identifier on that same node is
        not a duplicate.  A phase, pattern, diagnostic, or property is a named
        definition whose occurrence must be unique even when resource
        resolution reused one XDM node for repeated include splices.
        """
        value = wrapper.attribute("id")
        if value is None:
            return
        _require_ncname(value, wrapper, "id")
        identity = id(wrapper.element)
        previous = self._ids.get(value)
        if previous is not None and (definition or previous != identity):
            _fail(f"duplicate id {value!r}", wrapper)
        # Expansion registered a definition that no longer survives, such as
        # an abstract pattern, rules container, or abstract rule. XML IDs are
        # global even when expansion removed their declaration. An is-a
        # instance reuses its definition's XDM element but carries the
        # instance's own occurrence, so equal occurrences identify the same
        # declaration across the wrapper rewrite.
        expanded = self._expanded_ids.get(value)
        if (
            expanded is not None
            and expanded[0] != identity
            and (expanded[1] is None or expanded[1] != wrapper.origin)
        ):
            _fail(f"duplicate id {value!r}", wrapper)
        self._ids[value] = identity

    def _validate_let(self, wrapper: SourceElement) -> None:
        """Validate one variable declaration and record its name."""
        name = wrapper.attribute("name")
        if name is None:
            _fail("a let requires a non-empty name", wrapper)
        _require_ncname(name, wrapper, "let name")
        if wrapper.attribute("as") is not None and self._version == "1.0":
            _fail(
                "sch:let/@as typed variables require the xslt2 or xslt3 query binding",
                wrapper,
            )
        value = wrapper.attribute("value")
        content = wrapper.children
        has_text = any(
            node.kind is NodeKind.TEXT and node.string_value.strip()
            for node in wrapper.element.children
        )
        if value is not None and (content or has_text):
            _fail("a let with a value attribute must not also have element content", wrapper)
        if value is None and not content and not has_text:
            _fail("a let requires a value attribute or foreign element content", wrapper)
        for child in content:
            if child.element.namespace_uri == SCHEMATRON_NS:
                _fail(
                    "a let's element content must be foreign; "
                    "it may not contain Schematron elements",
                    child,
                )
        self._all_let_names.add(name)

    def _validate_parameter(self, wrapper: SourceElement) -> None:
        """Validate one schema-level external parameter declaration.

        A schema parameter has an unqualified NCName and a required ``@value``
        query fragment.  The pinned 2025 grammar defines no ``@as`` on a
        schema parameter, so one is rejected instead of silently ignored.
        Names are unique across the resolved schema and library closure because
        every parameter is one schema-global variable.
        """
        name = wrapper.attribute("name")
        if name is None:
            _fail("a schema parameter requires a non-empty name", wrapper)
        _require_ncname(name, wrapper, "parameter name")
        if wrapper.attribute("as") is not None:
            _fail("a schema-level sch:param does not accept an as attribute", wrapper)
        if wrapper.attribute("value") is None:
            _fail(f"the schema parameter {name!r} requires a value", wrapper)
        if name in self._parameter_wrappers:
            _fail(f"duplicate schema parameter name {name!r}", wrapper)
        self._parameter_wrappers[name] = wrapper
        self._all_let_names.add(name)

    def _validate_phase(self, wrapper: SourceElement) -> None:
        """Validate one phase, its identifiers, and its active references."""
        identifier = wrapper.attribute("id")
        if identifier is None:
            _fail("a phase requires a non-empty id", wrapper)
        _require_ncname(identifier, wrapper, "phase id")
        self._validate_id(wrapper, definition=True)
        active: list[str] = []
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name == LET_NAME:
                self._validate_let(child)
            elif name == ACTIVE_NAME:
                reference = child.attribute("pattern")
                if reference is None:
                    _fail("an active element requires a pattern reference", child)
                _require_ncname(reference, child, "active pattern reference")
                active.append(reference)
            elif name in (TITLE_NAME, P_NAME):
                self._validate_id(child)
            elif name == GROUP_NAME:
                _fail("a sch:group element is not allowed in a phase", child)
            elif name == RULES_NAME:
                _fail(
                    "a sch:rules container is only allowed at the schema or library level",
                    child,
                )
            elif name == INCLUDE_NAME:
                _fail("an unresolved sch:include remained in a phase", child)
            else:
                _fail(f"unknown Schematron element sch:{_local(child)} in a phase", child)
        self._phases[identifier] = wrapper
        self._active[identifier] = tuple(active)

    def _validate_pattern(self, wrapper: SourceElement, *, dead: bool = False) -> None:
        """Validate one pattern or group after abstract expansion.

        ``dead`` validates an abstract definition that no concrete instance
        uses.  Its ``abstract`` flag is expected, its ``param`` declarations are
        its interface, and it is not added to the active pattern list or the
        pattern-id table that phase references and the validator consult.
        """
        kind = "group" if _name(wrapper) == GROUP_NAME else "pattern"
        identifier = wrapper.attribute("id")
        if identifier is not None:
            self._validate_id(wrapper, definition=True)
            if not dead:
                self._pattern_ids[identifier] = wrapper
                self._pattern_order.append(identifier)
        abstract = wrapper.attribute("abstract") == "true"
        if abstract and not dead:
            _fail(f"an abstract {kind} remained in the expanded schema", wrapper)
        if wrapper.attribute("is-a") is not None:
            _fail(f"an unresolved {kind} is-a reference remained in the expanded schema", wrapper)
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name == LET_NAME:
                self._validate_let(child)
            elif name == RULE_NAME:
                # A pattern-local abstract rule identifier is a project lexical
                # scope, not a global XML ID, so it may repeat across patterns.
                self._validate_rule(
                    child,
                    dead=dead,
                    global_id=child.attribute("abstract") != "true",
                )
            elif name in (TITLE_NAME, P_NAME):
                self._validate_id(child)
            elif name == PARAM_NAME:
                if not dead:
                    _fail(f"a concrete {kind} may not contain sch:param", child)
                self._validate_abstract_parameter(child)
            elif name == GROUP_NAME:
                _fail("a sch:group element is not allowed inside a pattern or group", child)
            elif name == RULES_NAME:
                _fail(
                    "a sch:rules container is only allowed at the schema or library level",
                    child,
                )
            elif name == INCLUDE_NAME:
                _fail(f"an unresolved sch:include remained in a {kind}", child)
            elif name == EXTENDS_NAME:
                _fail(f"an unresolved sch:extends remained in a {kind}", child)
            else:
                _fail(f"unknown Schematron element sch:{_local(child)} in a {kind}", child)
        if not dead:
            self._patterns.append(wrapper)

    def _validate_abstract_parameter(self, wrapper: SourceElement) -> None:
        """Record an abstract definition's parameter name for its queries.

        The parameter is textual substitution, not a compiled variable.  The
        validation-only pass does not compile this ``@value`` fragment, but the
        expression attributes it does compile must still see the declared name,
        so ``$name`` is not reported as unbound.
        """
        # Expansion's ``_declared_parameters`` already rejected a missing or
        # malformed name, so this records the interface it validated.
        name = cast(str, wrapper.attribute("name"))
        _require_ncname(name, wrapper, "parameter name")
        self._all_let_names.add(name)

    def _validate_rule(
        self, wrapper: SourceElement, *, dead: bool = False, global_id: bool = True
    ) -> None:
        """Validate one concrete rule and its checks.

        ``dead`` validates an abstract rule definition, or a rule retained
        inside an unused abstract pattern.  Such a rule may be abstract and has
        no ``@context`` when it is; an internal ``sch:extends`` is its normal
        content rather than an unresolved placeholder.  ``global_id`` is false
        for a pattern-local abstract rule, whose identifier is a deliberate
        lexical scope rather than a global XML ID.
        """
        identifier = wrapper.attribute("id")
        if identifier is not None:
            if global_id:
                self._validate_id(wrapper)
            else:
                _require_ncname(identifier, wrapper, "abstract rule id")
        abstract = wrapper.attribute("abstract") == "true"
        if abstract and not dead:
            _fail("an abstract rule remained in the expanded schema", wrapper)
        if wrapper.attribute("context") is None and not (dead and abstract):
            _fail("a rule requires a context expression", wrapper)
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name == LET_NAME:
                self._validate_let(child)
            elif name in (ASSERT_NAME, REPORT_NAME):
                self._validate_check(child)
            elif name in (TITLE_NAME, P_NAME):
                self._validate_id(child)
            elif name == EXTENDS_NAME:
                if not dead:
                    _fail("an unresolved sch:extends remained in a rule", child)
            elif name == INCLUDE_NAME:
                _fail("an unresolved sch:include remained in a rule", child)
            else:
                _fail(f"unknown Schematron element sch:{_local(child)} in a rule", child)

    def _validate_rules_container(self, wrapper: SourceElement) -> None:
        """Validate an unused ``rules`` container and its abstract rules.

        Expansion already rejected every child that is not a title, paragraph,
        or abstract rule, so this pass handles the children it retained: the
        documentation identifiers and the definitions' own structure and
        queries.
        """
        self._validate_id(wrapper, definition=True)
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name in (TITLE_NAME, P_NAME):
                self._validate_id(child)
            else:
                # Expansion rejected every other Schematron child.
                self._validate_rule(child, dead=True)

    def _validate_check(self, wrapper: SourceElement) -> None:
        """Validate one assertion or report before its queries compile."""
        kind = "assert" if _name(wrapper) == ASSERT_NAME else "report"
        if wrapper.attribute("test") is None:
            _fail(f"an {kind} requires a test expression", wrapper)
        if wrapper.attribute("id") is not None:
            self._validate_id(wrapper)
        self._validate_message(wrapper, allow_name=True, label=kind)
        self._checks.append(wrapper)

    def _validate_message(self, wrapper: SourceElement, *, allow_name: bool, label: str) -> None:
        """Validate the element structure of one message."""
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                # Foreign content is copied literally: its descendants are not
                # Schematron message parts and carry no compiled queries.
                continue
            name = _name(child)
            if name == VALUE_OF_NAME:
                if child.attribute("select") is None:
                    _fail("a value-of element requires a select attribute", child)
                self._require_empty_content(child, "value-of")
            elif name == NAME_NAME:
                if not allow_name:
                    _fail(f"a name element is not allowed in a {label} message", child)
                self._require_empty_content(child, "name")
            elif name in (EMPH_NAME, DIR_NAME, SPAN_NAME):
                self._validate_message(child, allow_name=allow_name, label=label)
            else:
                _fail(
                    f"unknown Schematron element sch:{_local(child)} in a {label} message",
                    child,
                )

    def _require_empty_content(self, wrapper: SourceElement, label: str) -> None:
        """Reject element or non-whitespace text content in an empty element.

        ``value-of`` and ``name`` are foreign-empty in the grammar.  Whitespace
        strings are allowed everywhere, and comments and processing
        instructions carry no message content.
        """
        for node in wrapper.element.children:
            if node.kind is NodeKind.ELEMENT:
                _fail(f"a {label} element must be empty; it contains an element", wrapper)
            if node.kind is NodeKind.TEXT and node.string_value.strip():
                _fail(f"a {label} element must be empty; it contains text", wrapper)

    def _validate_diagnostics(self, wrapper: SourceElement) -> None:
        """Validate every diagnostic; messages compile once for the schema."""
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name == DIAGNOSTIC_NAME:
                identifier = child.attribute("id")
                if identifier is None:
                    _fail("a diagnostic requires a non-empty id", child)
                _require_ncname(identifier, child, "diagnostic id")
                self._validate_id(child, definition=True)
                self._validate_message(child, allow_name=False, label="diagnostic")
                self._diagnostic_wrappers[identifier] = child
            elif name == INCLUDE_NAME:
                _fail("an unresolved sch:include remained in a diagnostics section", child)
            else:
                _fail(
                    f"unknown Schematron element sch:{_local(child)} in a diagnostics section",
                    child,
                )

    def _validate_properties(self, wrapper: SourceElement) -> None:
        """Validate every property; messages compile once for the schema."""
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name == PROPERTY_NAME:
                identifier = child.attribute("id")
                if identifier is None:
                    _fail("a property requires a non-empty id", child)
                _require_ncname(identifier, child, "property id")
                self._validate_id(child, definition=True)
                self._validate_message(child, allow_name=True, label="property")
                self._property_wrappers[identifier] = child
            elif name == INCLUDE_NAME:
                _fail("an unresolved sch:include remained in a properties section", child)
            else:
                _fail(
                    f"unknown Schematron element sch:{_local(child)} in a properties section",
                    child,
                )

    def _validate_references(self) -> None:
        """Resolve phase, default-phase, diagnostic, and property references."""
        for phase, active in self._active.items():
            for reference in active:
                if reference not in self._pattern_ids:
                    _fail(
                        f"the active phase reference {reference!r} does not name a "
                        "pattern or group",
                        self._phases[phase],
                    )
        default_phase = self._root.attribute("defaultPhase")
        if default_phase is not None:
            _require_ncname(default_phase, self._root, "defaultPhase")
            if default_phase not in self._phases:
                _fail(
                    f"the defaultPhase reference {default_phase!r} does not name a phase",
                    self._root,
                )
        for check in self._checks:
            diagnostic_ids = self._idrefs(check, "diagnostics")
            property_ids = self._idrefs(check, "properties")
            if diagnostic_ids and not self._has_diagnostics:
                _fail(
                    f"the diagnostic reference {diagnostic_ids[0]!r} has no declarations",
                    check,
                )
            for reference in diagnostic_ids:
                if reference not in self._diagnostic_wrappers:
                    _fail(
                        f"the diagnostic reference {reference!r} does not name a diagnostic",
                        check,
                    )
            if property_ids and not self._has_properties:
                _fail(
                    f"the property reference {property_ids[0]!r} has no declarations",
                    check,
                )
            for reference in property_ids:
                if reference not in self._property_wrappers:
                    _fail(
                        f"the property reference {reference!r} does not name a property",
                        check,
                    )
            self._check_references[id(check.element)] = (diagnostic_ids, property_ids)

    def _idrefs(self, wrapper: SourceElement, attribute: str) -> tuple[str, ...]:
        """Parse and validate one whitespace-separated identifier list."""
        value = wrapper.attribute(attribute)
        if value is None:
            return ()
        references = tuple(value.split())
        if not references:
            _fail(f"the {attribute} attribute requires at least one identifier", wrapper)
        for reference in references:
            _require_ncname(reference, wrapper, f"{attribute} reference")
        return references

    # -- host and expression compilation --------------------------------------

    def _compile_host(self) -> XsltExpressionHost:
        """Compile the top-level XSLT declarations into the host library.

        A static failure of the declarations themselves is a
        :class:`SchematronCompileError` carrying the declaration's occurrence.
        A resource policy's refusal of a module those declarations import or
        include keeps its own :class:`~pyxsd.resource_policy.ResourcePolicyError`
        category: the policy refused the read, and the schema's XSLT did not
        fail. The denial is re-raised outside the handler so its own cause and
        context survive instead of looping back through the XSLT error it
        already caused.
        """
        # The module loader reads the policy through a recorder so a refusal
        # the policy itself raised stays distinguishable from the loader's own
        # unusable-reference errors, which share the exception type.
        policy = None if self._resource_policy is None else _HostPolicy(self._resource_policy)
        variables = self._hoistable_variables()
        try:
            return XsltExpressionHost.compile(
                tuple(self._declarations),
                version=self._version,
                base_uri=self._root.base_uri,
                resource_policy=None if policy is None else cast(ResourcePolicy, policy),
                namespaces=self._namespaces,
                variables=tuple(variables.values()) or None,
            )
        except XsltStaticError as error:
            denial = _refusal(policy, error.cause)
            if denial is None:
                raise SchematronCompileError(
                    f"invalid top-level XSLT declaration: {error}",
                    location=error.location,
                ) from error
        raise denial

    def _expression(
        self,
        wrapper: SourceElement,
        attribute: str,
        visible: frozenset[str],
        label: str,
    ) -> HostedExpression:
        """Compile one query attribute as a hosted expression."""
        assert self._host is not None
        source = cast(str, wrapper.attribute(attribute))
        self._counter.consume("max_expressions")
        try:
            return self._host.expression(
                source,
                scope=HostScope(
                    namespaces=self._namespaces,
                    variable_names=visible,
                    base_uri=wrapper.base_uri,
                ),
            )
        except XsltStaticError as error:
            raise SchematronCompileError(
                f"invalid {label} expression {source!r}: {error}",
                location=wrapper.origin,
            ) from error

    def _pattern(
        self,
        wrapper: SourceElement,
        attribute: str,
        visible: frozenset[str],
        label: str,
    ) -> HostedPattern:
        """Compile one query attribute as an XSLT match pattern."""
        assert self._host is not None
        source = cast(str, wrapper.attribute(attribute))
        self._counter.consume("max_expressions")
        try:
            return self._host.pattern(
                source,
                scope=HostScope(
                    namespaces=self._namespaces,
                    variable_names=visible,
                    base_uri=wrapper.base_uri,
                ),
            )
        except XsltStaticError as error:
            raise SchematronCompileError(
                f"invalid {label} pattern {source!r}: {error}",
                location=wrapper.origin,
            ) from error

    def _sequence_type(
        self,
        wrapper: SourceElement,
        source: str,
        visible: frozenset[str],
        label: str,
    ) -> HostedSequenceType:
        """Compile one ``let/@as`` sequence type with its declaration location."""
        assert self._host is not None
        try:
            return self._host.sequence_type(
                source,
                scope=HostScope(
                    namespaces=self._namespaces,
                    variable_names=visible,
                    base_uri=wrapper.base_uri,
                ),
                location=wrapper.origin,
            )
        except XsltStaticError as error:
            raise SchematronCompileError(
                f"invalid {label} sequence type {source!r}: {error}",
                location=wrapper.origin,
            ) from error

    def _metadata(
        self,
        wrapper: SourceElement,
        attribute: str,
        visible: frozenset[str],
        label: str,
    ) -> CompiledMetadata | None:
        """Compile one check metadata attribute into literal or hosted form."""
        source = wrapper.attribute(attribute)
        if source is None:
            return None
        trimmed = source.strip()
        if _is_variable_reference(trimmed):
            # An exact $QName reference uses the same hosted AVT conversion as
            # any other dynamic value, so both forms share sequence, array,
            # node, and error-code semantics.
            source = f"{{{trimmed}}}"
        elif "{" not in source and "}" not in source:
            return CompiledMetadata(literal=source)
        assert self._host is not None
        self._counter.consume("max_expressions")
        try:
            template = self._host.attribute_value_template(
                source,
                scope=HostScope(
                    namespaces=self._namespaces,
                    variable_names=visible,
                    base_uri=wrapper.base_uri,
                ),
            )
        except XsltStaticError as error:
            raise SchematronCompileError(
                f"invalid {label} attribute value template {source!r}: {error}",
                location=wrapper.origin,
            ) from error
        return CompiledMetadata(literal=None, template=template)

    def _text_template(
        self,
        wrapper: SourceElement,
        text: str,
        origin: IssueLocation | None,
        visible: frozenset[str],
    ) -> HostedTextValueTemplate:
        """Compile one XSLT 3.0 message text value template."""
        assert self._host is not None
        self._counter.consume("max_expressions")
        try:
            return self._host.text_value_template(
                text,
                scope=HostScope(
                    namespaces=self._namespaces,
                    variable_names=visible,
                    base_uri=wrapper.base_uri,
                ),
                expand_text=True,
            )
        except XsltStaticError as error:
            raise SchematronCompileError(
                f"invalid text value template {text!r}: {error}",
                location=origin,
            ) from error

    # -- compiled model -------------------------------------------------------

    def _schema_title(self) -> str | None:
        """Return the authored schema root's title, never an imported one.

        Resource resolution does not splice an imported library's or extends
        target's ``sch:title`` into this root, so the first title here is the
        schema's own.
        """
        for child in self._root.children:
            if _name(child) == TITLE_NAME:
                return child.element.string_value
        return None

    def _build_schema(self) -> CompiledSchema:
        """Compile every definition in lexical schema order.

        External parameters compile before root lets, and every schema
        expression sees their names: parameters are schema-global variables.
        A parameter's default sees only earlier parameters, so lexical order
        decides which defaults may reference another parameter.
        """
        parameters = self._compile_parameters()
        parameter_type = self._compile_parameter_type(bool(parameters))
        diagnostics = self._compile_diagnostics()
        properties = self._compile_properties()
        root_lets: list[CompiledLet] = []
        phases: dict[str, CompiledPhase] = {}
        patterns: list[CompiledPattern] = []
        schema_names: set[str] = set(parameters)
        phase_names: set[str] = set()
        pattern_names: set[str] = set()
        # A phase @when/@from is a dynamically evaluated schema-global query,
        # so it sees every schema-level root variable, including one declared
        # after the phase.  Root variable values still evaluate lexically, in
        # schema order, at the original instance root.
        root_scope = set(schema_names)
        root_let_children = [
            child
            for child in self._root.children
            if child.element.namespace_uri == SCHEMATRON_NS and _name(child) == LET_NAME
        ]
        for child in root_let_children:
            name = cast(str, child.attribute("name"))
            if name in root_scope:
                _fail(f"duplicate variable name {name!r} in this lexical scope", child)
            root_scope.add(name)
        phase_scope = frozenset(root_scope)
        for child in self._root.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name == LET_NAME:
                compiled = self._compile_let(child, frozenset(schema_names))
                root_lets.append(compiled)
                schema_names.add(compiled.name)
            elif name == PHASE_NAME:
                phase = self._compile_phase(child, schema_names, phase_scope)
                phases[phase.id] = phase
                phase_names.update(let.name for let in phase.lets)
            elif name in (PATTERN_NAME, GROUP_NAME):
                patterns.append(
                    self._compile_pattern(child, schema_names, phase_names, pattern_names)
                )
        return CompiledSchema(
            query_binding=self._binding,
            xslt_version=self._version,
            default_phase=self._root.attribute("defaultPhase"),
            title=self._schema_title(),
            schema_version=self._root.attribute("schemaVersion"),
            schematronEdition=self._edition,
            phases=phases,
            patterns=tuple(patterns),
            root_lets=tuple(root_lets),
            namespaces=self._namespaces,
            host=cast(XsltExpressionHost, self._host),
            diagnostics=diagnostics,
            properties=properties,
            parameters=parameters,
            parameter_type=parameter_type,
        )

    def _compile_parameter_type(self, needed: bool) -> HostedSequenceType | None:
        """Compile the one sequence type every parameter override converts through."""
        if not needed:
            return None
        assert self._host is not None
        self._counter.consume("max_expressions")
        return self._host.sequence_type(
            "item()*",
            scope=HostScope(namespaces=self._namespaces, base_uri=self._root.base_uri),
        )

    def _compile_parameters(self) -> dict[str, CompiledParameter]:
        """Compile each schema parameter default in lexical declaration order."""
        parameters: dict[str, CompiledParameter] = {}
        visible: set[str] = set()
        for name, wrapper in self._parameter_wrappers.items():
            value = self._expression(wrapper, "value", frozenset(visible), f"parameter {name!r}")
            parameters[name] = CompiledParameter(
                name=name,
                value=value,
                origin=wrapper.origin,
            )
            visible.add(name)
        return parameters

    def _compile_diagnostics(self) -> dict[str, CompiledDiagnostic]:
        """Compile every reusable diagnostic message once."""
        visible = frozenset(self._all_let_names)
        return {
            identifier: CompiledDiagnostic(
                id=identifier,
                message=self._compile_message(wrapper, visible),
                origin=wrapper.origin,
                language=wrapper.language,
                role=self._metadata(wrapper, "role", visible, "diagnostic role"),
            )
            for identifier, wrapper in self._diagnostic_wrappers.items()
        }

    def _compile_properties(self) -> dict[str, CompiledProperty]:
        """Compile every reusable property message once."""
        visible = frozenset(self._all_let_names)
        return {
            identifier: CompiledProperty(
                id=identifier,
                message=self._compile_message(wrapper, visible),
                origin=wrapper.origin,
                language=wrapper.language,
                role=self._metadata(wrapper, "role", visible, "property role"),
                scheme=wrapper.attribute("scheme"),
            )
            for identifier, wrapper in self._property_wrappers.items()
        }

    def _compile_phase(
        self,
        wrapper: SourceElement,
        schema_names: set[str],
        phase_scope: frozenset[str],
    ) -> CompiledPhase:
        """Compile one phase's conditions, lexical variables, and active table.

        ``@when`` and ``@from`` see every schema parameter and schema-level
        root variable, including a root variable declared later, because they
        evaluate dynamically at the original instance root after every root
        variable binds.  Phase, pattern, and rule variables are not visible.
        Phase variables themselves keep the lexical schema scope: a phase let
        sees the parameters and root variables declared before that phase, plus
        earlier phase variables.
        """
        identifier = cast(str, wrapper.attribute("id"))
        visible = frozenset(schema_names)
        when = None
        if wrapper.attribute("when") is not None:
            when = self._expression(wrapper, "when", phase_scope, f"phase {identifier!r} when")
        from_ = None
        if wrapper.attribute("from") is not None:
            from_ = self._expression(wrapper, "from", phase_scope, f"phase {identifier!r} from")
        lets: list[CompiledLet] = []
        phase_names = set(visible)
        for child in wrapper.children:
            if child.element.namespace_uri == SCHEMATRON_NS and _name(child) == LET_NAME:
                compiled = self._compile_let(child, frozenset(phase_names))
                lets.append(compiled)
                phase_names.add(compiled.name)
        active = set(self._active[identifier])
        patterns = tuple(pattern_id for pattern_id in self._pattern_order if pattern_id in active)
        return CompiledPhase(
            id=identifier,
            patterns=patterns,
            lets=tuple(lets),
            origin=wrapper.origin,
            when=when,
            from_=from_,
        )

    def _compile_pattern(
        self,
        wrapper: SourceElement,
        schema_names: set[str],
        phase_names: set[str],
        pattern_names: set[str],
    ) -> CompiledPattern:
        """Compile one pattern or group, its global variables, and its rules."""
        kind: PatternKind = "group" if _name(wrapper) == GROUP_NAME else "pattern"
        visible = set(schema_names) | set(phase_names) | set(pattern_names)
        lets: list[CompiledLet] = []
        rules: list[CompiledRule] = []
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name == LET_NAME:
                compiled = self._compile_let(child, frozenset(visible))
                lets.append(compiled)
                visible.add(compiled.name)
                pattern_names.add(compiled.name)
            elif name == RULE_NAME:
                rules.append(self._compile_rule(child, frozenset(visible)))
        documents = None
        if wrapper.attribute("documents") is not None:
            documents = self._expression(
                wrapper, "documents", frozenset(visible), "pattern documents"
            )
        title = None
        for child in wrapper.children:
            if child.element.namespace_uri == SCHEMATRON_NS and _name(child) == TITLE_NAME:
                title = child.element.string_value
                break
        role = self._metadata(wrapper, "role", frozenset(visible), f"{kind} role")
        return CompiledPattern(
            id=wrapper.attribute("id"),
            documents=documents,
            lets=tuple(lets),
            rules=tuple(rules),
            origin=wrapper.origin,
            kind=kind,
            title=title,
            role=role,
            documents_source=None if documents is None else documents.source,
        )

    def _compile_rule(self, wrapper: SourceElement, global_visible: frozenset[str]) -> CompiledRule:
        """Compile one rule's context, lexical variables, and checks."""
        context = self._pattern(wrapper, "context", global_visible, "rule context")
        visible = set(global_visible)
        lexical: set[str] = set()
        lets: list[CompiledLet] = []
        checks: list[CompiledCheck] = []
        for child in wrapper.children:
            if child.element.namespace_uri != SCHEMATRON_NS:
                continue
            name = _name(child)
            if name == LET_NAME:
                compiled = self._compile_let(
                    child, frozenset(visible), duplicates=frozenset(lexical)
                )
                lets.append(compiled)
                visible.add(compiled.name)
                lexical.add(compiled.name)
            elif name in (ASSERT_NAME, REPORT_NAME):
                checks.append(self._compile_check(child, frozenset(visible)))
        subject = None
        if wrapper.attribute("subject") is not None:
            subject = self._expression(wrapper, "subject", frozenset(visible), "rule subject")
        visit_each = None
        if wrapper.attribute("visit-each") is not None:
            visit_each = self._expression(
                wrapper, "visit-each", frozenset(visible), "rule visit-each"
            )
        return CompiledRule(
            id=wrapper.attribute("id"),
            context=context,
            subject=subject,
            lets=tuple(lets),
            checks=tuple(checks),
            origin=wrapper.origin,
            role=self._metadata(wrapper, "role", frozenset(visible), "rule role"),
            flag=self._metadata(wrapper, "flag", frozenset(visible), "rule flag"),
            visit_each=visit_each,
        )

    def _compile_check(self, wrapper: SourceElement, visible: frozenset[str]) -> CompiledCheck:
        """Compile one assertion or report and its message tree."""
        kind: CheckKind = "assert" if _name(wrapper) == ASSERT_NAME else "report"
        test = self._expression(wrapper, "test", visible, f"{kind} test")
        subject = None
        if wrapper.attribute("subject") is not None:
            subject = self._expression(wrapper, "subject", visible, f"{kind} subject")
        diagnostic_ids, property_ids = self._check_references[id(wrapper.element)]
        return CompiledCheck(
            kind=kind,
            test=test,
            id=wrapper.attribute("id"),
            subject=subject,
            message=self._compile_message(wrapper, visible),
            diagnostic_ids=diagnostic_ids,
            property_ids=property_ids,
            origin=wrapper.origin,
            language=wrapper.language,
            role=self._metadata(wrapper, "role", visible, f"{kind} role"),
            flag=self._metadata(wrapper, "flag", visible, f"{kind} flag"),
            severity=self._metadata(wrapper, "severity", visible, f"{kind} severity"),
            see=wrapper.attribute("see"),
            fpi=wrapper.attribute("fpi"),
            icon=wrapper.attribute("icon"),
        )

    def _compile_let(
        self,
        wrapper: SourceElement,
        visible: frozenset[str],
        *,
        duplicates: frozenset[str] | None = None,
    ) -> CompiledLet:
        """Compile one variable declaration in its lexical scope.

        ``duplicates`` names the declarations of the same lexical scope, so a
        rule variable may shadow an outer schema, phase, or pattern variable
        while two declarations of one rule still conflict.  When it is
        ``None``, every visible name is a duplicate, which keeps duplicate
        schema, phase, and pattern declarations a compile error.
        """
        name = cast(str, wrapper.attribute("name"))
        if name in (visible if duplicates is None else duplicates):
            _fail(f"duplicate variable name {name!r} in this lexical scope", wrapper)
        value = None
        content: tuple[SourceElement, ...] = ()
        as_type = None
        if wrapper.attribute("value") is not None:
            value = self._expression(wrapper, "value", visible, f"let {name!r}")
        else:
            content = tuple(wrapper.children)
        as_source = wrapper.attribute("as")
        if as_source is not None:
            as_type = self._sequence_type(wrapper, as_source, visible, f"let {name!r}")
        return CompiledLet(
            name=name,
            value=value,
            content=content,
            origin=wrapper.origin,
            as_type=as_type,
            content_parent=wrapper.element if value is None else None,
        )

    def _compile_message(
        self,
        wrapper: SourceElement,
        visible: frozenset[str],
        *,
        literal: bool = False,
    ) -> tuple[CompiledMessagePart, ...]:
        """Compile a message's text and element structure into parts.

        A ``literal`` subtree is foreign markup: it and its descendants are
        copied as markup, so a same-named element inside it is never treated
        as a compiled ``value-of`` or ``name``.  The native message model has
        no comment or processing-instruction part, so a literal comment or
        processing instruction is rejected at its containing message element
        instead of being dropped.
        """
        wrappers = {id(child.element): child for child in wrapper.children}
        parts: list[CompiledMessagePart] = []
        for node in wrapper.element.children:
            if node.kind is NodeKind.TEXT:
                text = node.string_value
                if self._version == "3.0" and ("{" in text or "}" in text):
                    origin = node.source_location() or wrapper.origin
                    parts.append(
                        CompiledTemplateText(
                            template=self._text_template(wrapper, text, origin, visible),
                            origin=origin,
                        )
                    )
                else:
                    parts.append(CompiledText(text))
                continue
            if node.kind is NodeKind.COMMENT:
                _fail(
                    "a comment in Schematron message content cannot be preserved; "
                    "remove it or move it outside the message",
                    wrapper,
                )
            if node.kind is NodeKind.PROCESSING_INSTRUCTION:
                _fail(
                    "a processing instruction in Schematron message content cannot be "
                    "preserved; remove it or move it outside the message",
                    wrapper,
                )
            child = wrappers[id(node)]
            if literal or child.element.namespace_uri != SCHEMATRON_NS:
                parts.append(
                    CompiledMarkup(
                        name=cast(str, node.name),
                        attributes=_attributes(child),
                        children=self._compile_message(child, visible, literal=True),
                        origin=child.origin,
                    )
                )
                continue
            name = _name(child)
            if name == VALUE_OF_NAME:
                parts.append(
                    CompiledValueOf(
                        select=self._expression(child, "select", visible, "value-of"),
                        origin=child.origin,
                    )
                )
            elif name == NAME_NAME:
                path = None
                if child.attribute("path") is not None:
                    path = self._expression(child, "path", visible, "name path")
                parts.append(CompiledName(path=path, origin=child.origin))
            else:
                parts.append(
                    CompiledMarkup(
                        name=name,
                        attributes=_attributes(child),
                        children=self._compile_message(child, visible),
                        origin=child.origin,
                    )
                )
        return tuple(parts)


class _HostPolicy:
    """The compile policy as the host library's module loader sees it.

    The loader answers every failed module read with one XSLT static error,
    and it raises the same ``ResourcePolicyError`` type itself for a reference
    no policy could authorize, such as an empty ``href`` or a relative one with
    no base URI. Recording the exceptions the wrapped policy raised lets the
    compiler return exactly those as resource denials and keep every other
    module failure a schema compile error. The compiler presents the recorder
    as the policy it wraps, so reading and parsing stay the wrapped policy's.
    """

    __slots__ = ("_policy", "refused")

    def __init__(self, policy: ResourcePolicy) -> None:
        self._policy = policy
        #: Every refusal the wrapped policy raised, in raise order.
        self.refused: list[ResourcePolicyError] = []

    def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
        try:
            return self._policy.read(source, base=base, purpose=purpose)
        except ResourcePolicyError as error:
            self.refused.append(error)
            raise

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        """Parse admitted bytes with the wrapped policy's trusted parser.

        The host library hands an ``xsl:import-schema`` document to this
        method when the policy has one. Delegating keeps the parser posture,
        including its depth and element limits, that already governed the root
        schema; a policy without a parser never reaches this wrapper, because
        the root document was parsed through it first.
        """
        return self._policy.parse(data, context)


def _refusal(policy: _HostPolicy | None, error: BaseException | None) -> ResourcePolicyError | None:
    """The refusal the policy itself raised behind *error*, if there is one."""
    if policy is None or error is None:
        return None
    return next((refusal for refusal in policy.refused if refusal is error), None)


def _attributes(wrapper: SourceElement) -> tuple[tuple[str, str], ...]:
    """Return one element's effective attributes as expanded-name/value pairs.

    Names follow the admitted element's document order, then any override-only
    name an expansion introduced.  Values always come from
    :meth:`SourceElement.attribute`, so substitutions apply and a removed
    attribute is omitted rather than read from the underlying XDM node.
    """
    names: list[str] = []
    seen: set[str] = set()
    for attribute in wrapper.element.attributes:
        name = cast(str, attribute.name)
        names.append(name)
        seen.add(name)
    for name in wrapper.attribute_overrides:
        if name not in seen:
            names.append(name)
            seen.add(name)
    values: list[tuple[str, str]] = []
    for name in names:
        value = wrapper.attribute(name)
        if value is not None:
            values.append((name, value))
    return tuple(values)


def _name(wrapper: SourceElement) -> str:
    """Return one wrapper's expanded element name."""
    return cast(str, wrapper.element.name)


def _local(wrapper: SourceElement) -> str:
    """Return one wrapper's local element name for diagnostics."""
    return cast(str, wrapper.element.local_name)


#: One lexical variable reference in a dead definition's query or message text.
_DEAD_VARIABLE_REFERENCE = re.compile(r"\$([^\W\d][\w.\-]*(?::[\w.\-]+)?)")


def _referenced_variable_names(definitions: tuple[SourceElement, ...]) -> set[str]:
    """Return every ``$name`` a removed definition mentions, however scoped.

    A dead definition has no instance position, so its real lexical scope
    cannot be known.  Treating every name it mentions as visible keeps the
    validation-only query pass from inventing a binding error while still
    compiling syntax, prefixes, functions, operators, and arity of the
    expression attributes it covers.
    """
    names: set[str] = set()
    stack = list(definitions)
    while stack:
        wrapper = stack.pop()
        for attribute in wrapper.element.attributes:
            names.update(
                match.group(1)
                for match in _DEAD_VARIABLE_REFERENCE.finditer(attribute.string_value)
            )
        for node in wrapper.element.children:
            if node.kind is NodeKind.TEXT:
                names.update(
                    match.group(1) for match in _DEAD_VARIABLE_REFERENCE.finditer(node.string_value)
                )
        stack.extend(wrapper.children)
    return names


def _is_variable_reference(source: str) -> bool:
    """Whether *source* is exactly one lexical XPath variable reference."""
    if not source.startswith("$"):
        return False
    name = source[1:]
    prefix, separator, local = name.partition(":")
    if separator:
        return bool(prefix) and is_ncname(prefix) and bool(local) and is_ncname(local)
    return bool(name) and is_ncname(name)


def _require_ncname(value: str, wrapper: SourceElement, label: str) -> None:
    """Reject a value that is not an XML NCName."""
    if not is_ncname(value):
        _fail(f"the {label} {value!r} is not a valid NCName", wrapper)


def _fail(message: str, wrapper: SourceElement) -> NoReturn:
    """Raise a compile error carrying the wrapper's source occurrence."""
    raise SchematronCompileError(message, location=wrapper.origin)
