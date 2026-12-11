"""Clause 8.4 modes, context paths, and action assignments.

:class:`InterpretationBuilder` implements the ISO/IEC 19757-4 clause 8.4
construction (with the Corrigendum 1 restatement) over a
:class:`~pyxsd.nvdl.sections.SectionSet` and a simple-syntax script:

- The root element section is processed in the script's start mode; a
  child element section's mode is fixed by ``applies`` on its parent
  section's assigned action -- the first authored ``context`` whose path
  expression matches the child's parent path selects that context's
  ``useMode``, and the action's own ``useMode`` applies otherwise.
  Simplify has already defaulted missing values from the ancestor mode,
  so defaulted and explicit spellings of the same mode agree here.
- A namespace rule matches a section's namespace URI when every
  occurrence of its ``wildCard`` character in the ``ns`` pattern is
  replaced by an arbitrary (possibly empty) string; an empty/absent
  wildcard requires exact equality.  ``anyNamespace`` rules apply only
  when no sibling namespace rule matches, separately for the
  ``elements`` and ``attributes`` match classes.  Per Corrigendum 1
  §8.4 bullet 3, an attribute section's mode is likewise fixed by
  ``applies`` on its owner section's assigned action, evaluated at the
  attribute path (the local-name chain from the owner section root down
  to the owner element), and its actions are then selected by the
  attribute section's own namespace in that mode — never by the owner
  element's name or selecting mode.
- Every action of the matching rule yields a distinct interpretation
  branch, exactly as clause 8.4 constructs all interpretations; the
  union over branches preserves each validate action as a separate
  required duty.  Actions are never deduplicated, even when two actions
  reference the same schema.  Correctness checks in simplify guarantee
  at most one result action (``attach``, ``attachPlaceholder``, or
  ``unwrap``) among a matching rule's actions, and the builder rejects
  hand-built scripts that violate that bound.

Source action IDs are structural and stable:
``{mode}/rule{n}/{kind}-{m}`` with one-based rule and action positions
within the simple script, so the two validates of one rule are
``validate-1`` and ``validate-2``.  An assignment ID joins the section
ID, the selecting mode, and the source action ID.  Interpretations are
enumerated deterministically (sections in document order, actions in
rule order) and counted against ``max_interpretations`` as they grow.

The clause 8.4 transition functions (namespace matching, context-path
matching, and ``applies``) are private to this module; callers consume
the frozen :class:`InterpretationSet` assignments.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast

from pyxsd.locations import IssueLocation
from pyxsd.nvdl.errors import NvdlLimitError, NvdlScriptError
from pyxsd.nvdl.model import (
    ContextPath,
    NvdlLimits,
    SimpleAction,
    SimpleMode,
    SimpleNvdlScript,
)
from pyxsd.nvdl.sections import AttributeSection, ElementSection, SectionSet
from pyxsd.xdm.nodes import NodeKind, XdmNode

__all__ = [
    "ActionAssignment",
    "Interpretation",
    "InterpretationBuilder",
    "InterpretationSet",
]

_RESULT_KINDS = frozenset({"attach", "attachPlaceholder", "unwrap"})
_ACTION_KINDS = frozenset({"validate", "attach", "attachPlaceholder", "unwrap"})


@dataclass(frozen=True, slots=True)
class ActionAssignment:
    """One action assigned to one section under one mode.

    ``assignment_id`` joins the section, mode, and source action path.
    ``action_id`` identifies the source action in the simple script and
    is shared by every section that action is assigned to.  ``action``
    is the original :class:`~pyxsd.nvdl.model.SimpleAction` value, so
    its schema reference, messages, options, contexts, and source
    location survive unchanged.
    """

    assignment_id: str
    section_id: str
    section_kind: str
    mode: str
    action_id: str
    action: SimpleAction

    @property
    def kind(self) -> str:
        """The assigned action's kind (``validate`` or a result kind)."""
        return self.action.kind

    @property
    def is_result(self) -> bool:
        """Whether this assignment is a result action."""
        return self.action.kind in _RESULT_KINDS

    @property
    def is_validate(self) -> bool:
        """Whether this assignment is a validate (no-result) action."""
        return self.action.kind == "validate"


@dataclass(frozen=True, slots=True)
class Interpretation:
    """One complete clause 8.4 interpretation branch.

    ``assignments`` holds exactly one assignment per element and
    attribute section, in document order (element sections first, then
    attribute sections).  ``element_modes`` maps each element section ID
    to the mode in which its rule was selected and is read-only.
    """

    interpretation_id: str
    assignments: tuple[ActionAssignment, ...]
    element_modes: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "element_modes", MappingProxyType(dict(self.element_modes)))

    def for_section(self, section_id: str) -> tuple[ActionAssignment, ...]:
        """This branch's assignment for *section_id*, or an empty tuple."""
        return tuple(a for a in self.assignments if a.section_id == section_id)

    def mode_for(self, section_id: str) -> str | None:
        """The mode an element section was processed in, when known.

        Attribute sections have no entry here; their mode is the
        ``mode`` of their assignment.
        """
        return self.element_modes.get(section_id)

    def result_for(self, section_id: str) -> ActionAssignment | None:
        """The result assignment for *section_id* in this branch, if any."""
        for assignment in self.assignments:
            if assignment.section_id == section_id and assignment.is_result:
                return assignment
        return None


@dataclass(frozen=True, slots=True)
class InterpretationSet:
    """Every interpretation of one document, in deterministic order."""

    interpretations: tuple[Interpretation, ...]

    def __len__(self) -> int:
        return len(self.interpretations)

    def __iter__(self) -> Iterator[Interpretation]:
        return iter(self.interpretations)

    def for_section(self, section_id: str) -> tuple[ActionAssignment, ...]:
        """Every distinct duty assigned to *section_id* across branches.

        Assignments are deduplicated by assignment ID, preserving the
        order in which interpretations first assign them, so a section
        governed by two validate actions reports both duties.
        """
        duties: list[ActionAssignment] = []
        seen: set[str] = set()
        for interpretation in self.interpretations:
            for assignment in interpretation.for_section(section_id):
                if assignment.assignment_id not in seen:
                    seen.add(assignment.assignment_id)
                    duties.append(assignment)
        return tuple(duties)


class InterpretationBuilder:
    """Evaluate clause 8.4 modes and action assignments for one script.

    ``limits`` bounds the number of interpretations constructed through
    ``max_interpretations``.  The builder keeps no per-document state,
    so one instance may build many section sets.
    """

    __slots__ = ("_limits", "_script")

    def __init__(self, script: SimpleNvdlScript, limits: NvdlLimits) -> None:
        self._script = script
        self._limits = limits

    def _charge(self, count: int, location: IssueLocation | None) -> None:
        """Raise once the interpretation count crosses the budget.

        Charged as each partial is constructed, so ``observed`` is the
        first count past the configured limit (``limit + 1``) and at most
        ``limit + 1`` new partials are ever materialised for one section.
        """
        if count > self._limits.max_interpretations:
            raise NvdlLimitError(
                "interpretations",
                "max_interpretations",
                self._limits.max_interpretations,
                count,
                location=location,
            )

    def build(self, sections: SectionSet) -> InterpretationSet:
        """Construct every interpretation of *sections*.

        Element sections are assigned in document order: the root
        section uses the start mode, and each child section's mode comes
        from ``applies`` on its parent section's branch assignment.
        Attribute sections follow: per Corrigendum 1 §8.4 bullet 3 each
        branch's mode comes from ``applies`` on the owner section's
        assigned action at the attribute path, then actions are selected
        by the attribute section's own namespace in that mode.  Each
        matching action forks a new partial interpretation, charged
        against ``max_interpretations`` as it is constructed.

        :raises NvdlScriptError: When a mode name is undefined, no rule
            in the selecting mode matches a section, a matching rule
            carries more than one result action, or a matching action
            has a kind outside the simple-syntax action set.
        :raises NvdlLimitError: When the interpretations exceed
            ``limits.max_interpretations``.
        """
        modes = self._script.modes
        cache: dict[tuple[str, str], re.Pattern[str]] = {}
        # Partial branches: (assignments, element modes, element assignments).
        partials: list[
            tuple[
                tuple[ActionAssignment, ...],
                dict[str, str],
                dict[str, ActionAssignment],
            ]
        ] = [((), {}, {})]
        sections_by_id = {s.section_id: s for s in sections.elements}

        for section in sections.elements:
            expanded: list[
                tuple[
                    tuple[ActionAssignment, ...],
                    dict[str, str],
                    dict[str, ActionAssignment],
                ]
            ] = []
            for assignments, element_modes, assigned in partials:
                if section.parent_section_id is None:
                    mode_name = self._script.start_mode
                    mode = _require_mode(modes, mode_name, self._script.location)
                else:
                    parent = sections_by_id[section.parent_section_id]
                    parent_assignment = assigned[parent.section_id]
                    path = _section_path(section, parent)
                    mode_name = _applies(parent_assignment.action, path, modes)
                    mode = modes[mode_name]
                matched = _matching_actions(
                    mode_name,
                    mode,
                    "elements",
                    section.namespace_uri,
                    section.root.source_location(),
                    cache,
                )
                for action_id, action in matched:
                    assignment = _assignment(
                        section.section_id, "element", mode_name, action_id, action
                    )
                    expanded.append(
                        (
                            (*assignments, assignment),
                            {**element_modes, section.section_id: mode_name},
                            {**assigned, section.section_id: assignment},
                        )
                    )
                    self._charge(len(expanded), section.root.source_location())
            partials = expanded

        for attribute_section in sections.attributes:
            expanded = []
            for assignments, element_modes, assigned in partials:
                owner_section = sections_by_id[attribute_section.element_section_id]
                owner_assignment = assigned[owner_section.section_id]
                path = _attribute_path(attribute_section, owner_section)
                mode_name = _applies(owner_assignment.action, path, modes)
                matched = _matching_actions(
                    mode_name,
                    modes[mode_name],
                    "attributes",
                    attribute_section.namespace_uri,
                    attribute_section.owner.source_location(),
                    cache,
                )
                for action_id, action in matched:
                    assignment = _assignment(
                        attribute_section.section_id,
                        "attribute",
                        mode_name,
                        action_id,
                        action,
                    )
                    expanded.append(
                        (
                            (*assignments, assignment),
                            element_modes,
                            assigned,
                        )
                    )
                    self._charge(len(expanded), attribute_section.owner.source_location())
            partials = expanded

        return InterpretationSet(
            tuple(
                Interpretation(f"interpretation-{index}", assignments, element_modes)
                for index, (assignments, element_modes, _assigned) in enumerate(partials)
            )
        )


def _assignment(
    section_id: str, section_kind: str, mode: str, action_id: str, action: SimpleAction
) -> ActionAssignment:
    """Build one assignment with its mode/section/source-path identity."""
    return ActionAssignment(
        assignment_id=f"{section_id}|{mode}|{action_id}",
        section_id=section_id,
        section_kind=section_kind,
        mode=mode,
        action_id=action_id,
        action=action,
    )


def _require_mode(
    modes: Mapping[str, SimpleMode], name: str, location: IssueLocation | None
) -> SimpleMode:
    """Return the named mode, rejecting undefined mode names."""
    mode = modes.get(name)
    if mode is None:
        raise NvdlScriptError(
            f"mode {name!r} is not defined",
            code="nvdl-undefined-mode",
            location=location,
        )
    return mode


def _namespace_matches(
    pattern: str,
    wild_card: str | None,
    uri: str,
    cache: dict[tuple[str, str], re.Pattern[str]],
) -> bool:
    """Clause 8.2 ``match``: substitute the wildcard char with any string."""
    if not wild_card:
        return pattern == uri
    key = (pattern, wild_card)
    regex = cache.get(key)
    if regex is None:
        regex = re.compile(
            ".*".join(re.escape(part) for part in pattern.split(wild_card)),
            re.DOTALL,
        )
        cache[key] = regex
    return regex.fullmatch(uri) is not None


def _matching_actions(
    mode_name: str,
    mode: SimpleMode,
    match_kind: str,
    namespace_uri: str,
    location: IssueLocation | None,
    cache: dict[tuple[str, str], re.Pattern[str]],
) -> list[tuple[str, SimpleAction]]:
    """Actions of the rule(s) clause 8.2 selects for one section namespace.

    Namespace rules win over ``anyNamespace`` rules for the same match
    kind; ``anyNamespace`` applies only when no namespace rule matches.
    """
    selected = [
        (rule_index, rule)
        for rule_index, rule in enumerate(mode.rules)
        if rule.kind == "namespace"
        and rule.match == match_kind
        and _namespace_matches(rule.namespace_uri or "", rule.wild_card, namespace_uri, cache)
    ]
    if not selected:
        selected = [
            (rule_index, rule)
            for rule_index, rule in enumerate(mode.rules)
            if rule.kind == "anyNamespace" and rule.match == match_kind
        ]
    matched: list[tuple[str, SimpleAction]] = []
    for rule_index, rule in selected:
        for action_index, action in enumerate(rule.actions):
            action_id = f"{mode_name}/rule{rule_index + 1}/{action.kind}-{action_index + 1}"
            matched.append((action_id, action))
    if not matched:
        raise NvdlScriptError(
            f"no {match_kind} rule in mode {mode_name!r} matches namespace {namespace_uri!r}",
            code="nvdl-no-matching-rule",
            location=location,
        )
    results = 0
    for _action_id, action in matched:
        if action.kind not in _ACTION_KINDS:
            raise NvdlScriptError(
                f"unknown action kind {action.kind!r}",
                code="nvdl-invalid-script",
                location=action.location,
            )
        if action.kind in _RESULT_KINDS:
            results += 1
            if results > 1:
                raise NvdlScriptError(
                    "a section may have at most one applicable result action",
                    code="nvdl-multiple-result-actions",
                    location=action.location,
                )
    return matched


def _matches_context_path(path_expression: ContextPath, path: tuple[str, ...]) -> bool:
    """Clause 8.2 ``matchPathExp`` over one parent-section path."""
    for alternative in path_expression.alternatives:
        if alternative.rooted:
            if alternative.names == path:
                return True
        elif (
            len(alternative.names) <= len(path)
            and alternative.names == path[-len(alternative.names) :]
        ):
            return True
    return False


def _applies(action: SimpleAction, path: tuple[str, ...], modes: Mapping[str, SimpleMode]) -> str:
    """Clause 8.2 ``applies``: the mode a child section inherits from *action*.

    The first authored context matching *path* supplies the mode; when
    no context matches, the action's own ``useMode`` governs.
    """
    for context in action.contexts:
        if _matches_context_path(context.path, path):
            _require_mode(modes, context.use_mode, context.location)
            return context.use_mode
    _require_mode(modes, action.use_mode, action.location)
    return action.use_mode


def _section_path(section: ElementSection, parent: ElementSection) -> tuple[str, ...]:
    """Clause 8.2 ``path(s)`` for an element section: local names from
    the parent section root down to the child root's parent element,
    inclusive."""
    return _path_to(parent, cast(XdmNode, section.root.parent))


def _attribute_path(
    attribute_section: AttributeSection, owner_section: ElementSection
) -> tuple[str, ...]:
    """Clause 8.2 ``path(a)`` as generalised by Corrigendum 1: local
    names from the owner section root down to the owner element,
    inclusive (the parent element of the attribute slot node)."""
    return _path_to(owner_section, attribute_section.owner)


def _path_to(section: ElementSection, terminal: XdmNode) -> tuple[str, ...]:
    """The local-name chain from *section*'s root down to *terminal*."""
    chain = [
        node for node in (*reversed(terminal.ancestors), terminal) if node.kind is NodeKind.ELEMENT
    ]
    start = chain.index(section.root)
    return tuple(cast(str, node.local_name) for node in chain[start:])
