"""Ordered full-to-simple NVDL compilation (ISO/IEC 19757-4 clause 6.4).

:func:`simplify_script` applies the clause 6.4 transformation rules in
their normative order, one named pass per rule, over a mutable working
tree converted from the immutable full-syntax values:

6.4.2 annotations, 6.4.3 whitespace, 6.4.4 message attributes, 6.4.5
``mustSupport`` defaults, 6.4.6 ``schemaType`` propagation, 6.4.7 implicit
mode wrapping, 6.4.8 nested-mode lifting, 6.4.9 match splitting and
wildcard defaults, 6.4.10 bottom-up mode inclusion, 6.4.11 competition
checks, 6.4.12 default rules, 6.4.13 ``allow``/``reject`` lowering, and
6.4.14 inherited ``useMode`` values.

Generated mode names are deterministic (``#implicit``, ``#mode-1``, ...)
and never collide with authored names.  Duplicate or undefined modes,
mode-extension cycles, duplicate ``anyNamespace`` matches, and competing
``namespace`` rules raise :class:`~pyxsd.nvdl.NvdlScriptError`;
``max_modes`` exhaustion raises :class:`~pyxsd.nvdl.NvdlLimitError`.
Traversal, inclusion, lifting, and the competition relation are iterative
with explicit accounting, so deeply nested scripts cannot exhaust the
Python call stack.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from xml.etree import ElementTree as ET

from pyxsd.locations import IssueLocation
from pyxsd.nvdl.constants import PREDEFINED_ALLOW_NAME, PREDEFINED_REJECT_NAME
from pyxsd.nvdl.errors import NvdlLimitError, NvdlScriptError
from pyxsd.nvdl.model import (
    ContextPath,
    ForeignAnnotations,
    FullAction,
    FullMode,
    FullNvdlScript,
    FullRule,
    NvdlLimits,
    SchemaReference,
    SimpleAction,
    SimpleContext,
    SimpleMessage,
    SimpleMode,
    SimpleNvdlScript,
    SimpleOption,
    SimpleRule,
    SimpleTrigger,
)

__all__ = ["simplify_script"]

_RULE_KINDS = frozenset({"namespace", "anyNamespace"})
_ACTION_KINDS = frozenset(
    {"validate", "allow", "reject", "attach", "attachPlaceholder", "unwrap", "cancelNestedActions"}
)
_IMPLICIT_NAME = "#implicit"


@dataclass
class _Trigger:
    ns: str
    name_list: tuple[str, ...]
    location: IssueLocation | None


@dataclass
class _Message:
    text: str
    language: str | None
    space: str | None
    base_uri: str | None
    foreign: dict[str, str]
    from_attribute: bool
    location: IssueLocation | None


@dataclass
class _Option:
    name: str
    arg: str | None
    must_support: bool | None
    location: IssueLocation | None


@dataclass
class _Context:
    path: ContextPath
    use_mode: str | None
    nested: _Mode | None
    location: IssueLocation | None


@dataclass
class _Action:
    kind: str
    schema: SchemaReference | None
    messages: list[_Message]
    options: list[_Option]
    use_mode: str | None
    nested: _Mode | None
    contexts: list[_Context]
    location: IssueLocation | None


@dataclass
class _Rule:
    kind: str
    namespace_uri: str | None
    wild_card: str | None
    match: tuple[str, ...] | None
    actions: list[_Action]
    location: IssueLocation | None


@dataclass
class _Mode:
    name: str | None
    included: list[_Mode]
    rules: list[_Rule]
    location: IssueLocation | None


@dataclass
class _Script:
    schema_type: str | None
    start_mode: str | None
    triggers: list[_Trigger]
    rules: list[_Rule]
    modes: list[_Mode]
    location: IssueLocation | None
    base_uri: str | None
    source: str | None


class _ModeAllocator:
    """Deterministic generated mode names with ``max_modes`` accounting."""

    def __init__(self, limits: NvdlLimits) -> None:
        self._limits = limits
        self._used: set[str] = set()
        self._count = 0
        self._counter = 0

    def _charge(self, location: IssueLocation | None) -> None:
        self._count += 1
        if self._count > self._limits.max_modes:
            raise NvdlLimitError(
                "simplify",
                "max_modes",
                self._limits.max_modes,
                self._count,
                location=location,
            )

    def register(self, name: str | None, location: IssueLocation | None) -> None:
        """Register one authored top-level mode name."""
        if name is None:
            raise NvdlScriptError(
                "a top-level mode needs a name", code="nvdl-invalid-script", location=location
            )
        if name in self._used:
            raise NvdlScriptError(
                f"duplicate mode name {name!r}", code="nvdl-duplicate-mode", location=location
            )
        self._used.add(name)
        self._charge(location)

    def implicit(self, location: IssueLocation | None) -> str:
        """Allocate the implicit-mode name. No authored mode name can equal it:
        authored names are NCNames and the allocator only runs when the
        script has no top-level modes."""
        self._used.add(_IMPLICIT_NAME)
        self._charge(location)
        return _IMPLICIT_NAME

    def generated(self, location: IssueLocation | None) -> str:
        """Allocate the next ``#mode-N`` name, skipping authored collisions."""
        while True:
            self._counter += 1
            candidate = f"#mode-{self._counter}"
            if candidate not in self._used:
                break
        self._used.add(candidate)
        self._charge(location)
        return candidate


def simplify_script(
    script: FullNvdlScript, *, limits: NvdlLimits | None = None
) -> SimpleNvdlScript:
    """Simplify a full-syntax NVDL script into simple-syntax semantics.

    Applies the ISO/IEC 19757-4:2006 clause 6.4 transformations in order
    (see the module documentation) and returns the immutable
    :class:`SimpleNvdlScript` consumed by dispatch.  ``limits`` defaults to
    :class:`~pyxsd.nvdl.NvdlLimits` defaults; ``max_modes`` bounds the
    authored, implicit, and lifted simple modes.

    :raises NvdlScriptError: When the script is structurally inconsistent,
        references an undefined mode, defines a mode twice, extends modes
        cyclically, duplicates an ``anyNamespace`` match in one mode, or
        holds competing ``namespace`` rules.
    :raises NvdlLimitError: When simplification exceeds ``max_modes``.
    """
    effective = NvdlLimits() if limits is None else limits
    working = _convert(script)
    _remove_annotations(working)
    _normalize_whitespace(working)
    _message_attributes_to_children(working)
    _default_must_support(working)
    _propagate_schema_type(working)
    allocator = _ModeAllocator(effective)
    _wrap_implicit_mode(working, allocator)
    _lift_nested_modes(working, allocator)
    _split_matches(working)
    _flatten_modes(working)
    _check_competition(working)
    _apply_default_rules(working)
    _lower_allow_reject(working)
    _default_use_modes(working)
    return _build_simple(working)


# -- conversion ---------------------------------------------------------------------


def _child_modes(mode: FullMode) -> list[FullMode]:
    """Mode subtrees directly contained in *mode*, in document order."""
    children = list(mode.included_modes)
    for rule in mode.rules:
        for action in rule.actions:
            if action.nested_mode is not None:
                children.append(action.nested_mode)
            for context in action.contexts:
                if context.nested_mode is not None:
                    children.append(context.nested_mode)
    return children


def _convert_action(action: FullAction, converted: dict[int, _Mode]) -> _Action:
    if action.kind not in _ACTION_KINDS:
        raise NvdlScriptError(
            f"unknown action kind {action.kind!r}",
            code="nvdl-invalid-script",
            location=action.location,
        )
    if action.kind == "validate" and action.schema is None:
        raise NvdlScriptError(
            "a validate action needs a schema",
            code="nvdl-invalid-script",
            location=action.location,
        )
    messages = [
        _Message(
            text=message.text,
            language=message.language,
            space=message.space,
            base_uri=message.base_uri,
            foreign=dict(message.foreign_attributes),
            from_attribute=(
                message.location is not None and message.location.attribute == "message"
            ),
            location=message.location,
        )
        for message in action.messages
    ]
    options = [
        _Option(
            name=option.name,
            arg=option.arg,
            must_support=option.must_support,
            location=option.location,
        )
        for option in action.options
    ]
    contexts = [
        _Context(
            path=context.path,
            use_mode=context.use_mode,
            nested=(
                converted[id(context.nested_mode)] if context.nested_mode is not None else None
            ),
            location=context.location,
        )
        for context in action.contexts
    ]
    return _Action(
        kind=action.kind,
        schema=action.schema,
        messages=messages,
        options=options,
        use_mode=action.use_mode,
        nested=converted[id(action.nested_mode)] if action.nested_mode is not None else None,
        contexts=contexts,
        location=action.location,
    )


def _convert_rule(rule: FullRule, converted: dict[int, _Mode]) -> _Rule:
    if rule.kind not in _RULE_KINDS:
        raise NvdlScriptError(
            f"unknown rule kind {rule.kind!r}",
            code="nvdl-invalid-script",
            location=rule.location,
        )
    namespace_uri: str | None = None
    if rule.kind == "namespace":
        namespace_uri = rule.namespace_uri if rule.namespace_uri is not None else ""
    return _Rule(
        kind=rule.kind,
        namespace_uri=namespace_uri,
        wild_card=rule.wild_card,
        match=rule.match,
        actions=[_convert_action(action, converted) for action in rule.actions],
        location=rule.location,
    )


def _convert(script: FullNvdlScript) -> _Script:
    """Build the mutable working tree, converting mode subtrees bottom-up."""
    nested_roots: list[FullMode] = []
    for rule in script.rules:
        for action in rule.actions:
            if action.nested_mode is not None:
                nested_roots.append(action.nested_mode)
            for context in action.contexts:
                if context.nested_mode is not None:
                    nested_roots.append(context.nested_mode)
    order: list[FullMode] = []
    stack = [*reversed(script.modes), *reversed(nested_roots)]
    while stack:
        mode = stack.pop()
        order.append(mode)
        stack.extend(reversed(_child_modes(mode)))
    converted: dict[int, _Mode] = {}
    for mode in reversed(order):
        converted[id(mode)] = _Mode(
            name=mode.name,
            included=[converted[id(child)] for child in mode.included_modes],
            rules=[_convert_rule(rule, converted) for rule in mode.rules],
            location=mode.location,
        )
    return _Script(
        schema_type=script.schema_type,
        start_mode=script.start_mode,
        triggers=[
            _Trigger(ns=trigger.ns, name_list=trigger.name_list, location=trigger.location)
            for trigger in script.triggers
        ],
        rules=[_convert_rule(rule, converted) for rule in script.rules],
        modes=[converted[id(mode)] for mode in script.modes],
        location=script.location,
        base_uri=script.base_uri,
        source=script.source,
    )


def _iter_modes(script: _Script) -> Iterator[_Mode]:
    """Yield every working mode exactly once, in no particular order."""
    stack: list[_Mode] = list(script.modes)
    for rule in script.rules:
        for action in rule.actions:
            if action.nested is not None:
                stack.append(action.nested)
            for context in action.contexts:
                if context.nested is not None:
                    stack.append(context.nested)
    while stack:
        mode = stack.pop()
        yield mode
        stack.extend(mode.included)
        for rule in mode.rules:
            for action in rule.actions:
                if action.nested is not None:
                    stack.append(action.nested)
                for context in action.contexts:
                    if context.nested is not None:
                        stack.append(context.nested)


def _iter_rules(script: _Script) -> Iterator[_Rule]:
    yield from script.rules
    for mode in _iter_modes(script):
        yield from mode.rules


def _iter_actions(script: _Script) -> Iterator[_Action]:
    for rule in _iter_rules(script):
        yield from rule.actions


def _iter_contexts(script: _Script) -> Iterator[_Context]:
    for action in _iter_actions(script):
        yield from action.contexts


# -- clause 6.4.2 annotations --------------------------------------------------------


def _remove_annotations(script: _Script) -> None:
    """Remove annotations, preserving schema payloads and message language.

    Structural annotations never enter the working tree; this pass clears
    the schema-reference annotations (foreign attributes on ``<schema>``)
    and every qualified message attribute except ``xml:lang``, while
    keeping schema text/element payloads byte-for-byte.
    """
    for action in _iter_actions(script):
        if action.schema is not None:
            action.schema = _without_annotations(action.schema)
        for message in action.messages:
            message.foreign = {}
            message.space = None
            message.base_uri = None


def _without_annotations(reference: SchemaReference) -> SchemaReference:
    return replace(reference, annotations=ForeignAnnotations())


# -- clause 6.4.3 whitespace -----------------------------------------------------------


def _normalize_whitespace(script: _Script) -> None:
    """Strip leading/trailing whitespace from the listed attribute values."""
    if script.start_mode is not None:
        script.start_mode = script.start_mode.strip()
    if script.schema_type is not None:
        script.schema_type = script.schema_type.strip()
    for mode in _iter_modes(script):
        if mode.name is not None:
            mode.name = mode.name.strip()
    for rule in _iter_rules(script):
        if rule.match is not None:
            rule.match = tuple(token.strip() for token in rule.match)
    for action in _iter_actions(script):
        if action.use_mode is not None:
            action.use_mode = action.use_mode.strip()
        if action.schema is not None and action.schema.schema_type is not None:
            action.schema = replace(action.schema, schema_type=action.schema.schema_type.strip())
    for context in _iter_contexts(script):
        if context.use_mode is not None:
            context.use_mode = context.use_mode.strip()


# -- clause 6.4.4 message attribute ------------------------------------------------------


def _message_attributes_to_children(script: _Script) -> None:
    """Turn message attributes into message children.

    The parser already orders an attribute message before element messages;
    this pass clears the attribute origin marker so every message is a
    child for the remaining passes.
    """
    for action in _iter_actions(script):
        for message in action.messages:
            message.from_attribute = False


# -- clause 6.4.5 mustSupport ----------------------------------------------------------------


def _default_must_support(script: _Script) -> None:
    for action in _iter_actions(script):
        for option in action.options:
            if option.must_support is None:
                option.must_support = False


# -- clause 6.4.6 schemaType --------------------------------------------------------------------


def _propagate_schema_type(script: _Script) -> None:
    """Copy the top-level schemaType onto referenced-schema validates only."""
    top = script.schema_type
    if top is not None:
        for action in _iter_actions(script):
            schema = action.schema
            if schema is not None and schema.kind == "reference" and schema.schema_type is None:
                action.schema = replace(schema, schema_type=top)
    script.schema_type = None


# -- clause 6.4.7 implicit mode ----------------------------------------------------------------------


def _wrap_implicit_mode(script: _Script, allocator: _ModeAllocator) -> None:
    for mode in script.modes:
        allocator.register(mode.name, mode.location)
    if script.modes:
        if script.rules:
            raise NvdlScriptError(
                "a script cannot mix top-level rules and modes",
                code="nvdl-invalid-script",
                location=script.location,
            )
        if script.start_mode is None:
            raise NvdlScriptError(
                "top-level modes require a start mode",
                code="nvdl-invalid-script",
                location=script.location,
            )
        return
    name = allocator.implicit(script.location)
    script.modes.append(_Mode(name=name, included=[], rules=script.rules, location=script.location))
    script.rules = []
    script.start_mode = name


# -- clause 6.4.8 nested mode lifting ---------------------------------------------------------------------


def _lift_nested_modes(script: _Script, allocator: _ModeAllocator) -> None:
    """Lift action/context child modes to top level, outside-in.

    Iterative preorder: included subtrees are visited before the containing
    mode's own rules, and a lifted mode's subtree is visited before the
    next sibling nested mode, so generated names follow document order.
    """
    # Frames: ("mode", mode, None), ("rules", mode, None), ("lift", owner, nested).
    stack: list[tuple[str, _Mode | _Action | _Context, _Mode | None]] = [
        ("mode", mode, None) for mode in reversed(script.modes)
    ]
    while stack:
        kind, owner, nested = stack.pop()
        if kind == "mode":
            mode = owner
            assert isinstance(mode, _Mode)
            stack.append(("rules", mode, None))
            for child in reversed(mode.included):
                stack.append(("mode", child, None))
        elif kind == "rules":
            mode = owner
            assert isinstance(mode, _Mode)
            found: list[tuple[_Action | _Context, _Mode]] = []
            for rule in mode.rules:
                for action in rule.actions:
                    if action.nested is not None:
                        found.append((action, action.nested))
                    for context in action.contexts:
                        if context.nested is not None:
                            found.append((context, context.nested))
            for found_owner, found_nested in reversed(found):
                stack.append(("lift", found_owner, found_nested))
        else:
            assert nested is not None
            assert isinstance(owner, _Action | _Context)
            name = allocator.generated(nested.location)
            owner.use_mode = name
            owner.nested = None
            lifted = _Mode(
                name=name, included=nested.included, rules=nested.rules, location=nested.location
            )
            script.modes.append(lifted)
            stack.append(("mode", lifted, None))


# -- clause 6.4.9 match splitting ----------------------------------------------------------------------------


def _copy_action(action: _Action) -> _Action:
    return _Action(
        kind=action.kind,
        schema=action.schema,
        messages=list(action.messages),
        options=list(action.options),
        use_mode=action.use_mode,
        nested=action.nested,
        contexts=[
            _Context(path=c.path, use_mode=c.use_mode, nested=c.nested, location=c.location)
            for c in action.contexts
        ],
        location=action.location,
    )


def _copy_rule(rule: _Rule) -> _Rule:
    return _Rule(
        kind=rule.kind,
        namespace_uri=rule.namespace_uri,
        wild_card=rule.wild_card,
        match=rule.match,
        actions=[_copy_action(action) for action in rule.actions],
        location=rule.location,
    )


def _split_matches(script: _Script) -> None:
    for mode in _iter_modes(script):
        split: list[_Rule] = []
        for rule in mode.rules:
            tokens = rule.match if rule.match else ("elements",)
            if set(tokens) == {"elements", "attributes"}:
                first = _copy_rule(rule)
                first.match = ("elements",)
                second = _copy_rule(rule)
                second.match = ("attributes",)
                split.extend((first, second))
            else:
                rule.match = (tokens[0],)
                split.append(rule)
        mode.rules = split
        for rule in mode.rules:
            if rule.kind == "namespace" and rule.wild_card is None:
                rule.wild_card = "*"


# -- clause 6.4.10 mode inclusion ---------------------------------------------------------------------------------


def _is_cancel(rule: _Rule) -> bool:
    return any(action.kind == "cancelNestedActions" for action in rule.actions)


def _rule_key(rule: _Rule) -> tuple:
    if rule.kind == "anyNamespace":
        return ("anyNamespace", rule.match)
    return ("namespace", rule.match, rule.namespace_uri, rule.wild_card)


def _is_reference(mode: _Mode) -> bool:
    """A named, empty included mode names the top-level mode it includes."""
    return mode.name is not None and not mode.included and not mode.rules


def _combine(parent: _Mode, child_results: list[list[_Rule]]) -> list[_Rule]:
    """Splice child results into *parent*, applying cancel and override rules.

    A child rule is overridden only by rules the parent already has when
    the child is spliced: the parent's own rules plus survivors of earlier
    siblings.  Duplicates inside one child survive splicing and are left
    for the clause 6.4.11 competition check.
    """
    seen = {_rule_key(rule) for rule in parent.rules}
    combined: list[_Rule] = []
    for child_rules in child_results:
        survivors: list[_Rule] = []
        for rule in child_rules:
            if _is_cancel(rule):
                continue
            if _rule_key(rule) in seen:
                continue
            survivors.append(rule)
        combined.extend(survivors)
        seen.update(_rule_key(rule) for rule in survivors)
    combined.extend(parent.rules)
    return combined


def _flatten_tree(root: _Mode, resolve: Callable[[_Mode], list[_Rule]]) -> list[_Rule]:
    """Flatten *root*'s included tree bottom-up, iteratively."""
    # Frames: [mode, next_child_index, child_results].
    stack: list[list] = [[root, 0, []]]
    while stack:
        frame = stack[-1]
        mode: _Mode = frame[0]
        index: int = frame[1]
        results: list[list[_Rule]] = frame[2]
        if index < len(mode.included):
            frame[1] = index + 1
            child = mode.included[index]
            if _is_reference(child):
                results.append(resolve(child))
            else:
                stack.append([child, 0, []])
        else:
            combined = _combine(mode, results)
            stack.pop()
            if stack:
                stack[-1][2].append(combined)
            else:
                return combined
    raise AssertionError("unreachable")  # pragma: no cover


def _flatten_modes(script: _Script) -> None:
    tops: dict[str, _Mode] = {}
    for mode in script.modes:
        assert mode.name is not None
        tops[mode.name] = mode
    memo: dict[str, list[_Rule]] = {}
    resolving: set[str] = set()

    def template(name: str, location: IssueLocation | None) -> list[_Rule]:
        if name in resolving:
            raise NvdlScriptError(
                f"mode {name!r} cyclically includes itself",
                code="nvdl-mode-cycle",
                location=location,
            )
        cached = memo.get(name)
        if cached is not None:
            return cached
        resolving.add(name)
        try:
            flattened = _flatten_tree(tops[name], resolve)
        finally:
            resolving.discard(name)
        memo[name] = flattened
        return flattened

    def resolve(child: _Mode) -> list[_Rule]:
        assert child.name is not None
        if child.name not in tops:
            raise NvdlScriptError(
                f"included mode {child.name!r} is not defined",
                code="nvdl-undefined-mode",
                location=child.location,
            )
        return [_copy_rule(rule) for rule in template(child.name, child.location)]

    for mode in script.modes:
        assert mode.name is not None
        flattened = template(mode.name, mode.location)
        mode.rules = [rule for rule in flattened if not _is_cancel(rule)]
        mode.included = []


# -- clause 6.4.11 competition ---------------------------------------------------------------------------------------


def _pairs_compete(ns1: str, w1: str, ns2: str, w2: str) -> bool:
    """The clause 6.4.11 recursive competition relation, iteratively.

    Explicit-stack DFS with a visited set: each push strictly shortens at
    least one namespace string, and memoised pairs bound the work.
    """
    stack: list[tuple[str, str]] = [(ns1, ns2)]
    seen: set[tuple[str, str]] = set()
    while stack:
        a, b = stack.pop()
        if (a, b) in seen:
            continue
        seen.add((a, b))
        if a == "" and b == "":  # case 1
            return True
        if (a == "" and b == w2) or (b == "" and a == w1):  # case 2
            return True
        if a and b and a[0] == b[0] and a[0] != w1 and a[0] != w2:  # case 3
            stack.append((a[1:], b[1:]))
        if w1 != "" and a.startswith(w1) and b:  # case 4
            stack.append((a, b[1:]))
        if w2 != "" and b.startswith(w2) and a:  # case 5
            stack.append((a[1:], b))
    return False


def _check_competition(script: _Script) -> None:
    for mode in script.modes:
        seen_any: set[tuple[str, ...] | None] = set()
        for rule in mode.rules:
            if rule.kind != "anyNamespace":
                continue
            if rule.match in seen_any:
                raise NvdlScriptError(
                    "duplicate anyNamespace rule for the same match in one mode",
                    code="nvdl-duplicate-any-namespace",
                    location=rule.location,
                )
            seen_any.add(rule.match)
        namespace_rules = [rule for rule in mode.rules if rule.kind == "namespace"]
        for index, first in enumerate(namespace_rules):
            for second in namespace_rules[index + 1 :]:
                if first.match != second.match:
                    continue
                assert first.namespace_uri is not None and second.namespace_uri is not None
                assert first.wild_card is not None and second.wild_card is not None
                if _pairs_compete(
                    first.namespace_uri, first.wild_card, second.namespace_uri, second.wild_card
                ):
                    raise NvdlScriptError(
                        "competing namespace rules in one mode",
                        code="nvdl-competing-rules",
                        location=second.location,
                    )


# -- clause 6.4.12 default anyNamespace ---------------------------------------------------------------------------------


def _default_rule(kind: str, match: str, location: IssueLocation | None) -> _Rule:
    return _Rule(
        kind="anyNamespace",
        namespace_uri=None,
        wild_card=None,
        match=(match,),
        actions=[
            _Action(
                kind=kind,
                schema=None,
                messages=[],
                options=[],
                use_mode=None,
                nested=None,
                contexts=[],
                location=location,
            )
        ],
        location=location,
    )


def _apply_default_rules(script: _Script) -> None:
    for mode in script.modes:
        matches = {
            rule.match[0] for rule in mode.rules if rule.kind == "anyNamespace" and rule.match
        }
        if "elements" not in matches:
            mode.rules.append(_default_rule("reject", "elements", mode.location))
        if "attributes" not in matches:
            mode.rules.append(_default_rule("attach", "attributes", mode.location))


# -- clause 6.4.13 allow and reject -----------------------------------------------------------------------------------------


def _predefined_schema(name: str, location: IssueLocation | None) -> SchemaReference:
    return SchemaReference(element=ET.Element(name), inline_name=name, location=location)


def _lower_allow_reject(script: _Script) -> None:
    for mode in script.modes:
        for rule in mode.rules:
            for action in rule.actions:
                if action.kind == "allow":
                    action.kind = "validate"
                    action.schema = _predefined_schema(PREDEFINED_ALLOW_NAME, action.location)
                elif action.kind == "reject":
                    action.kind = "validate"
                    action.schema = _predefined_schema(PREDEFINED_REJECT_NAME, action.location)


# -- clause 6.4.14 useMode ------------------------------------------------------------------------------------------------------


def _default_use_modes(script: _Script) -> None:
    for mode in script.modes:
        assert mode.name is not None
        for rule in mode.rules:
            for action in rule.actions:
                if action.use_mode is None:
                    action.use_mode = mode.name
                for context in action.contexts:
                    if context.use_mode is None:
                        context.use_mode = mode.name


# -- simple model --------------------------------------------------------------------------------------------


def _build_simple(script: _Script) -> SimpleNvdlScript:
    names = {mode.name for mode in script.modes}
    if script.start_mode not in names:
        raise NvdlScriptError(
            f"start mode {script.start_mode!r} is not defined",
            code="nvdl-undefined-mode",
            location=script.location,
        )
    modes: dict[str, SimpleMode] = {}
    for mode in script.modes:
        assert mode.name is not None
        rules: list[SimpleRule] = []
        for rule in mode.rules:
            actions: list[SimpleAction] = []
            for action in rule.actions:
                if action.use_mode not in names:
                    raise NvdlScriptError(
                        f"useMode {action.use_mode!r} is not defined",
                        code="nvdl-undefined-mode",
                        location=action.location,
                    )
                contexts: list[SimpleContext] = []
                for context in action.contexts:
                    if context.use_mode not in names:
                        raise NvdlScriptError(
                            f"useMode {context.use_mode!r} is not defined",
                            code="nvdl-undefined-mode",
                            location=context.location,
                        )
                    contexts.append(
                        SimpleContext(
                            path=context.path,
                            use_mode=context.use_mode or "",
                            location=context.location,
                        )
                    )
                actions.append(
                    SimpleAction(
                        kind=action.kind,
                        use_mode=action.use_mode or "",
                        schema=action.schema,
                        messages=tuple(
                            SimpleMessage(
                                text=message.text,
                                language=message.language,
                                location=message.location,
                            )
                            for message in action.messages
                        ),
                        options=tuple(
                            SimpleOption(
                                name=option.name,
                                arg=option.arg,
                                must_support=bool(option.must_support),
                                location=option.location,
                            )
                            for option in action.options
                        ),
                        contexts=tuple(contexts),
                        location=action.location,
                    )
                )
            assert rule.match
            rules.append(
                SimpleRule(
                    kind=rule.kind,
                    match=rule.match[0],
                    namespace_uri=rule.namespace_uri,
                    wild_card=rule.wild_card,
                    actions=tuple(actions),
                    location=rule.location,
                )
            )
        modes[mode.name] = SimpleMode(name=mode.name, rules=tuple(rules), location=mode.location)
    return SimpleNvdlScript(
        start_mode=script.start_mode or "",
        modes=modes,
        triggers=tuple(
            SimpleTrigger(ns=t.ns, name_list=t.name_list, location=t.location)
            for t in script.triggers
        ),
        location=script.location,
        base_uri=script.base_uri,
        source=script.source,
    )
