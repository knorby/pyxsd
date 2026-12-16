"""Abstract-rule and abstract-pattern expansion over the resolved source model.

Expansion consumes one resource-closed :class:`~pyxsd.schematron.ir.SourceSchema`
and returns another whose active content no longer contains abstract pattern or
rule definitions, ``rules`` definition containers, ``is-a`` instances, or
internal ``extends`` placeholders.  Only immutable
:class:`~pyxsd.schematron.ir.SourceElement` wrappers are rewritten: the
admitted XDM tree is never mutated, no XML is reparsed, and the resolved
resource tuple is forwarded unchanged.

A ``rules`` container is a definition namespace shared by every pattern and
group in the schema, including definitions that came from an imported library.
A container's own abstract rules are resolved before that shared namespace, so
an in-container definition can shadow a container definition.  Duplicate
definitions in the shared namespace fail with both source origins.

Patterns and 2025 ``group`` containers share the abstract-definition namespace:
an abstract definition and its concrete ``is-a`` instance must be the same kind,
and the expanded result keeps the concrete element's name so later stages can
retain the independent-rule-group distinction.

Parameters are lexical.  An abstract pattern may declare ``param`` elements:
one without ``value`` is required at ``is-a`` expansion, and one with ``value``
supplies a default.  A concrete value overrides a default, while a concrete
``param`` without a value takes the matching default.  Defaults are resolved
once per concrete expansion.  A ``param`` supplies the replacement for
``$name`` occurrences in the query attributes defined by ISO/IEC 19757-3:
pattern and group ``documents``, rule ``context``, ``subject``, and
``visit-each``, assert/report ``test`` and ``subject``, let ``value``,
value-of ``select``, and name ``path``.  Text content is not a query attribute
and is left alone.  One left-to-right pass
replaces whole parameter names, so ``$p`` never alters ``$p2`` or a qualified
``$p:local`` reference, and a replacement value is not scanned again.

Clause 5.4.11's statement that parameter names and counts correspond between
abstract and concrete patterns is ambiguous.  This project treats an omitted
parameter that has a default as taking that default; only a declaration without
a default is required, and a concrete pattern may therefore omit defaulted
parameters.  Unknown and duplicate concrete names still fail.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import NoReturn, cast

from elementpath.helpers import is_ncname

from pyxsd.locations import IssueLocation
from pyxsd.schematron.errors import SchematronCompileError
from pyxsd.schematron.ir import (
    ASSERT_NAME,
    EXTENDS_NAME,
    GROUP_NAME,
    LET_NAME,
    NAME_NAME,
    P_NAME,
    PARAM_NAME,
    PATTERN_NAME,
    REPORT_NAME,
    RULE_NAME,
    RULES_NAME,
    SCHEMATRON_NS,
    TITLE_NAME,
    VALUE_OF_NAME,
    SourceElement,
    SourceSchema,
)
from pyxsd.schematron.limits import SchematronBudgetCounter, SchematronCompileLimits, _stage_counter

__all__ = ["expand_abstract"]

#: A lexical XML name.  Hyphens, dots, and underscores continue a name.
_NCNAME = r"(?:[^\W\d]|_)[\w.\-]*"

#: One variable reference: an NCName, optionally qualified by a prefix.
_PARAMETER_REFERENCE = re.compile(rf"\$(?P<name>{_NCNAME}(?::{_NCNAME})?)")

#: A complete parameter name, which is an NCName and never qualified.
_PARAMETER_NAME = re.compile(_NCNAME)

#: The attribute values that carry query expressions on each element.
_QUERY_ATTRIBUTES: dict[str, tuple[str, ...]] = {
    PATTERN_NAME: ("documents",),
    GROUP_NAME: ("documents",),
    RULE_NAME: ("context", "subject", "visit-each"),
    ASSERT_NAME: ("test", "subject"),
    REPORT_NAME: ("test", "subject"),
    LET_NAME: ("value",),
    VALUE_OF_NAME: ("select",),
    NAME_NAME: ("path",),
}


def expand_abstract(
    schema: SourceSchema,
    *,
    limits: SchematronCompileLimits | None = None,
    counter: SchematronBudgetCounter | None = None,
) -> SourceSchema:
    """Expand abstract rules and abstract patterns in *schema*.

    ``schema`` is the resolved source model returned by
    :func:`~pyxsd.schematron.resources.resolve_resources`; callers that pass an
    unresolved tree remain responsible for include and external-extends
    closure.  The result has no abstract ``pattern``, ``group``, or ``rule``
    definitions, no ``rules`` definition container, no pattern or group
    ``@is-a`` instance, and no internal ``rule/@extends`` placeholder.
    Abstract-rule children are spliced where the extension appeared, keeping
    their exact XDM node and source origin, while the concrete rule keeps its
    own origin.  A ``rules`` container definition is available to every pattern
    and group; a container-local definition of the same identifier takes
    precedence.  A concrete pattern or group is a copy of its same-kind
    abstract definition with the instance ``id`` and ``documents`` taking
    precedence and parameters substituted in every query attribute.

    A parameter declaration without ``value`` is required; one with ``value``
    supplies a default.  A concrete value overrides a default, and a concrete
    ``param`` without a value takes the default.  Defaults are resolved once
    per concrete expansion.

    ``limits.max_expanded_elements`` counts each element produced by abstract
    pattern instantiation and each element spliced by an internal extends.
    Exhausting the budget raises
    :class:`~pyxsd.schematron.errors.SchematronLimitError`; a missing or
    non-abstract reference, a missing parameter, a duplicate parameter, an
    unknown parameter when the abstract definition declares an explicit
    parameter interface (a legacy definition with no declarations validates
    supplied parameters and ignores the unreferenced ones), a duplicate
    definition or identifier, and a true expansion cycle raise
    :class:`~pyxsd.schematron.errors.SchematronCompileError` with the
    responsible occurrence.  A duplicate definition message names both source
    origins.

    ``counter`` shares one compile-stage counter with the resource resolution
    that produced ``schema``, so ``max_expanded_elements`` then also covers the
    elements that resolution spliced and bounds both stages together.  Supply
    either ``limits`` or ``counter``, never both.

    ``resources`` is forwarded unchanged: expansion neither reads nor reparses
    a source.
    """
    return _Expander(_stage_counter(limits, counter, "compile")).expand(schema)


class _Expander:
    """One expansion pass over a resolved schema."""

    def __init__(self, counter: SchematronBudgetCounter) -> None:
        self._counter = counter
        self._patterns: dict[str, SourceElement] = {}
        self._rule_indexes: dict[int, dict[str, SourceElement]] = {}
        self._shared_rules: dict[str, SourceElement] = {}
        self._ids: dict[str, SourceElement] = {}
        self._validated_rules: set[tuple[int, int]] = set()
        self._dead_definitions: list[SourceElement] = []

    def expand(self, schema: SourceSchema) -> SourceSchema:
        """Index definitions, then expand every schema-level pattern."""
        self._index_definitions(schema.root)
        children: list[SourceElement] = []
        for child in schema.root.children:
            name = _name(child)
            if name == RULES_NAME:
                continue
            if name not in (PATTERN_NAME, GROUP_NAME):
                children.append(child)
                continue
            expanded = self._expand_pattern(child)
            if expanded is not None:
                children.append(expanded)
        return SourceSchema(
            root=replace(schema.root, children=tuple(children)),
            resources=schema.resources,
            xml_ids=tuple(
                (identifier, id(wrapper.element), wrapper.origin)
                for identifier, wrapper in self._ids.items()
            ),
            dead_definitions=tuple(self._dead_definitions),
        )

    def _index_definitions(self, root: SourceElement) -> None:
        """Index every definition before any expansion or reference check."""
        patterns: list[SourceElement] = []
        containers: list[SourceElement] = []
        for child in root.children:
            name = _name(child)
            if name in (PATTERN_NAME, GROUP_NAME):
                patterns.append(child)
                if _is_abstract(child):
                    self._dead_definitions.append(child)
                self._index_pattern(child)
            elif name == RULES_NAME:
                containers.append(child)
                self._dead_definitions.append(child)
                self._index_rules_container(child)
        for pattern in patterns:
            index = self._rule_index(pattern)
            self._rule_indexes[id(pattern)] = index
            abstract_pattern = _is_abstract(pattern)
            for rule in pattern.children:
                if _name(rule) != RULE_NAME:
                    continue
                if _is_abstract(rule) and not abstract_pattern:
                    # A pattern-local abstract rule that no concrete rule
                    # extends would otherwise disappear unvalidated.
                    self._dead_definitions.append(rule)
                self._validate_extends(rule, index)
        for container in containers:
            for rule in container.children:
                if _name(rule) == RULE_NAME:
                    self._validate_extends(rule, {})

    def _index_pattern(self, pattern: SourceElement) -> None:
        """Validate one pattern or group's identifier and abstract declaration."""
        kind = _local_name(_name(pattern))
        identifier = pattern.attribute("id")
        abstract = _is_abstract(pattern)
        is_a = pattern.attribute("is-a")
        if abstract and is_a is not None:
            raise SchematronCompileError(
                f"an abstract {kind} cannot also use is-a",
                location=pattern.origin,
            )
        if abstract and not identifier:
            raise SchematronCompileError(
                f"an abstract {kind} requires a non-empty id",
                location=pattern.origin,
            )
        if identifier is not None:
            self._register_id(pattern, "pattern")
            self._patterns[identifier] = pattern
        if abstract:
            # Declarations are validated even when the pattern is never used.
            _declared_parameters(pattern)

    def _index_rules_container(self, container: SourceElement) -> None:
        """Index one schema-level ``rules`` container and its definitions."""
        self._register_id(container, "rules container")
        definitions = 0
        for child in container.children:
            name = _name(child)
            if name in (TITLE_NAME, P_NAME):
                continue
            if name != RULE_NAME:
                if child.element.namespace_uri == SCHEMATRON_NS:
                    raise SchematronCompileError(
                        "a rules container may contain only abstract rule elements; "
                        f"found sch:{_local(child)}",
                        location=child.origin,
                    )
                # Foreign children are documentation/extension content and are
                # not definitions; they remain outside the shared namespace.
                continue
            if not _is_abstract(child):
                raise SchematronCompileError(
                    "a rules container may contain only abstract rules",
                    location=child.origin,
                )
            if child.attribute("context") is not None:
                raise SchematronCompileError(
                    "an abstract rule cannot have a context attribute",
                    location=child.origin,
                )
            identifier = child.attribute("id")
            if not identifier:
                raise SchematronCompileError(
                    "an abstract rule requires a non-empty id",
                    location=child.origin,
                )
            self._register_id(child, "abstract rule")
            definitions += 1
            self._shared_rules[identifier] = child
        if not definitions:
            raise SchematronCompileError(
                "a rules container requires at least one abstract rule",
                location=container.origin,
            )

    def _rule_index(self, pattern: SourceElement) -> dict[str, SourceElement]:
        """Index one pattern's rules and reject ambiguous definitions."""
        index: dict[str, SourceElement] = {}
        for child in pattern.children:
            if _name(child) != RULE_NAME:
                continue
            abstract = _is_abstract(child)
            identifier = child.attribute("id")
            if abstract and not identifier:
                raise SchematronCompileError(
                    "an abstract rule requires a non-empty id",
                    location=child.origin,
                )
            if abstract and child.attribute("context") is not None:
                raise SchematronCompileError(
                    "an abstract rule cannot have a context attribute",
                    location=child.origin,
                )
            if identifier is not None:
                previous = index.get(identifier)
                if previous is not None:
                    kind = "abstract rule" if abstract else "rule"
                    _duplicate(f"{kind} id", identifier, previous, child)
                if not abstract:
                    # A pattern-local abstract rule is a lexical definition and
                    # may shadow a container definition; a concrete rule id is
                    # a global XML ID and must not collide with any definition.
                    self._register_id(child, "rule")
                else:
                    _require_ncname(identifier, child, "abstract rule id")
                index[identifier] = child
        return index

    def _register_id(self, wrapper: SourceElement, kind: str) -> None:
        """Validate and globally register one definition's XML ID."""
        identifier = wrapper.attribute("id")
        if identifier is None:
            return
        _require_ncname(identifier, wrapper, f"{kind} id")
        previous = self._ids.get(identifier)
        if previous is not None:
            _duplicate(f"{kind} id", identifier, previous, wrapper)
        self._ids[identifier] = wrapper

    def _validate_extends(
        self,
        rule: SourceElement,
        index: dict[str, SourceElement],
        active: tuple[str, ...] = (),
    ) -> None:
        """Validate every internal extends even in an unused definition."""
        key = (id(index), id(rule))
        if key in self._validated_rules:
            return
        for child in rule.children:
            if _name(child) != EXTENDS_NAME:
                continue
            target_id, target, scope = self._extends_target(child, index, active)
            self._validate_extends(target, scope, (*active, target_id))
        self._validated_rules.add(key)

    def _extends_target(
        self,
        extends: SourceElement,
        index: dict[str, SourceElement],
        active: tuple[str, ...],
    ) -> tuple[str, SourceElement, dict[str, SourceElement]]:
        """Resolve one internal extends to an abstract rule in scope."""
        target_id = extends.attribute("rule")
        if not target_id:
            raise SchematronCompileError(
                "an internal extends requires a non-empty rule reference",
                location=extends.origin,
            )
        _require_ncname(target_id, extends, "extends rule reference")
        target = index.get(target_id)
        scope = index
        if target is None:
            target = self._shared_rules.get(target_id)
            scope = self._shared_rules
        if target is None:
            raise SchematronCompileError(
                f"no abstract rule with id {target_id!r} was found in this "
                "pattern or in a rules container",
                location=extends.origin,
            )
        if not _is_abstract(target):
            raise SchematronCompileError(
                f"the rule {target_id!r} is not abstract",
                location=extends.origin,
            )
        if target_id in active:
            raise SchematronCompileError(
                f"an abstract rule expansion cycle was detected for {target_id!r}",
                location=extends.origin,
            )
        return target_id, target, scope

    def _expand_pattern(self, pattern: SourceElement) -> SourceElement | None:
        """Return the concrete replacement for a pattern or group, or drop a definition."""
        kind = _local_name(_name(pattern))
        if _is_abstract(pattern):
            return None
        is_a = pattern.attribute("is-a")
        if is_a is None:
            return self._expand_concrete_pattern(pattern)
        if not is_a:
            raise SchematronCompileError(
                f"a {kind} requires a non-empty is-a reference",
                location=pattern.origin,
            )
        definition = self._patterns.get(is_a)
        if definition is None:
            raise SchematronCompileError(
                f"no abstract {kind} with id {is_a!r} was found",
                location=pattern.origin,
            )
        definition_kind = _local_name(_name(definition))
        if kind != definition_kind:
            raise SchematronCompileError(
                f"a concrete {kind} is-a reference must name an abstract of the "
                f"same kind; {is_a!r} is a {definition_kind}",
                location=pattern.origin,
            )
        if not _is_abstract(definition):
            raise SchematronCompileError(
                f"the {kind} {is_a!r} is not abstract",
                location=pattern.origin,
            )
        return self._instantiate(pattern, definition)

    def _expand_concrete_pattern(self, pattern: SourceElement) -> SourceElement:
        """Remove abstract rules and expand extends in a concrete pattern or group."""
        index = self._rule_indexes[id(pattern)]
        children: list[SourceElement] = []
        for child in pattern.children:
            if _name(child) != RULE_NAME:
                children.append(child)
                continue
            if _is_abstract(child):
                continue
            children.append(
                self._expand_rule(
                    child,
                    index,
                    {},
                    charge_rule=False,
                    charge_children=False,
                )
            )
        return replace(pattern, children=tuple(children))

    def _instantiate(self, pattern: SourceElement, definition: SourceElement) -> SourceElement:
        """Copy one abstract pattern and substitute the instance parameters."""
        params = self._parameters(pattern, definition)
        index = self._rule_indexes[id(definition)]
        self._counter.consume("max_expanded_elements")
        children: list[SourceElement] = []
        for child in definition.children:
            name = _name(child)
            if name == PARAM_NAME:
                # A declaration supplies the macro interface; it is consumed by
                # the expansion and is not content of the concrete pattern.
                continue
            if name == RULE_NAME:
                if _is_abstract(child):
                    continue
                children.append(
                    self._expand_rule(
                        child,
                        index,
                        params,
                        charge_rule=True,
                        charge_children=True,
                    )
                )
            else:
                children.append(self._copy_tree(child, params, charge=True))

        overrides = dict(definition.attribute_overrides)
        overrides.update(_substituted_attributes(definition, params))
        overrides.pop("abstract", None)
        removed = set(definition.removed_attributes)
        removed.add("abstract")
        identifier = pattern.attribute("id")
        if identifier:
            overrides["id"] = identifier
            removed.discard("id")
        else:
            overrides.pop("id", None)
            removed.add("id")
        documents = pattern.attribute("documents")
        if documents is not None:
            overrides["documents"] = _substitute(documents, params)

        return replace(
            definition,
            children=tuple(children),
            origin=pattern.origin,
            attribute_overrides=overrides,
            removed_attributes=frozenset(removed),
        )

    def _parameters(self, pattern: SourceElement, definition: SourceElement) -> dict[str, str]:
        """Resolve the concrete values used by one abstract-pattern expansion.

        A declared ``param`` without ``value`` is required; a declared one with
        ``value`` supplies a default.  A concrete value overrides a default,
        and a concrete ``param`` without ``value`` takes the default.  When an
        abstract pattern declares no parameters, the lexical interface uses
        ``$name`` references. Supplied parameters that are referenced require
        a non-empty value; unreferenced parameters are ignored after validation
        of their declarations.
        """
        declared = _declared_parameters(definition)
        supplied, wrappers = _supplied_parameters(pattern)
        if not declared:
            references = _referenced_parameters(definition)
            legacy_values: dict[str, str] = {}
            for name, wrapper in wrappers.items():
                if name not in references:
                    continue
                value = supplied[name]
                if value is None:
                    raise SchematronCompileError(
                        f"the parameter {name!r} requires a non-empty value",
                        location=wrapper.origin,
                    )
                legacy_values[name] = value
            return legacy_values

        for name, wrapper in wrappers.items():
            if name not in declared:
                raise SchematronCompileError(
                    f"unknown parameter {name!r} for abstract pattern "
                    f"{definition.attribute('id')!r}",
                    location=wrapper.origin,
                )
        values: dict[str, str] = {}
        for name, (default, declaration) in declared.items():
            if name in wrappers:
                value = supplied[name]
                wrapper = wrappers[name]
                if value is not None:
                    values[name] = value
                    continue
                if default is not None:
                    values[name] = default
                    continue
                raise SchematronCompileError(
                    f"the parameter {name!r} requires a value; its declaration "
                    f"at {_describe_origin(declaration.origin)} has no default",
                    location=wrapper.origin,
                )
            if default is not None:
                values[name] = default
                continue
            raise SchematronCompileError(
                f"the abstract pattern {definition.attribute('id')!r} requires a "
                f"value for parameter {name!r}, declared at "
                f"{_describe_origin(declaration.origin)}",
                location=pattern.origin,
            )
        return values

    def _expand_rule(
        self,
        rule: SourceElement,
        index: dict[str, SourceElement],
        params: dict[str, str],
        active: tuple[str, ...] = (),
        *,
        charge_rule: bool,
        charge_children: bool,
    ) -> SourceElement:
        """Expand one rule's internal extends and substitute its attributes.

        ``charge_rule`` charges the rule wrapper itself for an instantiated
        abstract pattern.  ``charge_children`` charges every produced child
        and every extends-spliced descendant.  A normal concrete rule charges
        neither for itself or its authored children, but an extends body is
        always charged as it is produced.
        """
        if charge_rule:
            self._counter.consume("max_expanded_elements")
        children: list[SourceElement] = []
        for child in rule.children:
            if _name(child) != EXTENDS_NAME:
                children.append(self._copy_tree(child, params, charge=charge_children))
                continue
            target_id, target, scope = self._extends_target(child, index, active)
            body = self._expand_rule(
                target,
                scope,
                params,
                (*active, target_id),
                charge_rule=False,
                charge_children=True,
            )
            children.extend(body.children)
        return replace(
            rule,
            children=tuple(children),
            attribute_overrides=_substituted_attributes(rule, params),
        )

    def _copy_tree(
        self, wrapper: SourceElement, params: dict[str, str], *, charge: bool
    ) -> SourceElement:
        """Copy one wrapper tree, charging each produced element before it."""
        if charge:
            self._counter.consume("max_expanded_elements")
        return replace(
            wrapper,
            children=tuple(
                self._copy_tree(child, params, charge=charge) for child in wrapper.children
            ),
            attribute_overrides=_substituted_attributes(wrapper, params),
        )


def _declared_parameters(
    definition: SourceElement,
) -> dict[str, tuple[str | None, SourceElement]]:
    """Return the declared macro parameters of one abstract pattern.

    A declaration without ``value`` is required; one with ``value`` supplies
    a default.  Names are unqualified XML names and are distinct within the
    pattern.
    """
    declarations: dict[str, tuple[str | None, SourceElement]] = {}
    for child in definition.children:
        if _name(child) != PARAM_NAME:
            continue
        name = _parameter_name(child)
        if name in declarations:
            _duplicate("parameter", name, declarations[name][1], child)
        value = child.attribute("value")
        if value is not None and not value.strip():
            raise SchematronCompileError(
                f"the parameter {name!r} requires a non-empty value",
                location=child.origin,
            )
        declarations[name] = (value, child)
    return declarations


def _supplied_parameters(
    pattern: SourceElement,
) -> tuple[dict[str, str | None], dict[str, SourceElement]]:
    """Return one concrete pattern's supplied parameter values and wrappers.

    An absent ``value`` remains ``None`` so the caller can apply a declared
    default or report the missing value.  Values that are present must be
    non-empty, and names are distinct within the concrete pattern.
    """
    values: dict[str, str | None] = {}
    wrappers: dict[str, SourceElement] = {}
    for child in pattern.children:
        if _name(child) != PARAM_NAME:
            continue
        name = _parameter_name(child)
        if name in values:
            _duplicate("parameter", name, wrappers[name], child)
        value = child.attribute("value")
        if value is not None and not value.strip():
            raise SchematronCompileError(
                f"the parameter {name!r} requires a non-empty value",
                location=child.origin,
            )
        values[name] = value
        wrappers[name] = child
    return values, wrappers


def _parameter_name(wrapper: SourceElement) -> str:
    """Return a valid unqualified parameter name or raise at the declaration.

    Surrounding whitespace is not part of the name: parameter references
    tokenize as NCNames, so padded declarations (as in the upstream
    EN 16931 rules) name the same parameter as their trimmed form.
    """
    name = wrapper.attribute("name")
    if name is not None:
        name = name.strip()
    if not name or _PARAMETER_NAME.fullmatch(name) is None:
        raise SchematronCompileError(
            "a parameter name must be an unqualified non-empty name",
            location=wrapper.origin,
        )
    return name


def _duplicate(
    kind: str,
    identifier: str,
    first: SourceElement,
    second: SourceElement,
) -> NoReturn:
    """Raise a duplicate-definition failure naming both source origins."""
    raise SchematronCompileError(
        f"duplicate {kind} {identifier!r}; first defined at "
        f"{_describe_origin(first.origin)}, again at {_describe_origin(second.origin)}",
        location=second.origin,
    )


def _describe_origin(origin: IssueLocation | None) -> str:
    """Render one definition's source and element path for a message."""
    if origin is None:
        raise SchematronCompileError("a Schematron definition has no source origin for diagnostics")
    steps = "/".join(f"{_local_name(step.name)}[{step.index}]" for step in origin.path)
    return f"{cast(str, origin.source)} ({steps})"


def _require_ncname(value: str, wrapper: SourceElement, label: str) -> None:
    """Reject a value that is not an XML NCName."""
    if not is_ncname(value):
        raise SchematronCompileError(
            f"the {label} {value!r} is not a valid NCName",
            location=wrapper.origin,
        )


def _local_name(name: str) -> str:
    """Return the local part of an expanded name for diagnostics."""
    return name.rsplit("}", 1)[-1]


def _substituted_attributes(wrapper: SourceElement, params: dict[str, str]) -> dict[str, str]:
    """Return the effective attribute overrides for one expanded wrapper."""
    overrides = dict(wrapper.attribute_overrides)
    for name in _QUERY_ATTRIBUTES.get(_name(wrapper), ()):
        value = wrapper.attribute(name)
        if value is None:
            continue
        substituted = _substitute(value, params)
        if substituted != value:
            overrides[name] = substituted
    return overrides


def _substitute(text: str, params: dict[str, str]) -> str:
    """Replace whole ``$name`` occurrences in *text* in one pass."""
    if not params:
        return text
    return _PARAMETER_REFERENCE.sub(
        lambda match: params.get(match.group("name"), match.group(0)),
        text,
    )


def _referenced_parameters(definition: SourceElement) -> frozenset[str]:
    """Return every whole parameter reference in one abstract definition."""
    names: set[str] = set()
    stack = [definition]
    while stack:
        wrapper = stack.pop()
        for name in _QUERY_ATTRIBUTES.get(_name(wrapper), ()):
            value = wrapper.attribute(name)
            if value is not None:
                names.update(match.group("name") for match in _PARAMETER_REFERENCE.finditer(value))
        stack.extend(wrapper.children)
    return frozenset(names)


def _is_abstract(wrapper: SourceElement) -> bool:
    """Whether this wrapper declares itself abstract."""
    return wrapper.attribute("abstract") == "true"


def _name(wrapper: SourceElement) -> str:
    """The expanded element name of one wrapper."""
    return cast(str, wrapper.element.name)


def _local(wrapper: SourceElement) -> str:
    """The local element name of one wrapper, for diagnostics."""
    return cast(str, wrapper.element.local_name)
