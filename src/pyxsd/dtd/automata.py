"""Deterministic position automata for lexical DTD element models."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .limits import DTDLimits, _Budget
from .model import ContentModel


class _AmbiguousContent(ValueError):
    """Two positions consume the same name at the same state."""


@dataclass(frozen=True, slots=True)
class ContentAutomaton:
    """A precompiled matcher over lexical child element names."""

    _transitions: tuple[Mapping[str, int], ...]
    _accepting: frozenset[int]
    _repeated_names: frozenset[str] | None = None

    @classmethod
    def compile(
        cls,
        model: ContentModel,
        declared_elements: frozenset[str] = frozenset(),
        *,
        budget: _Budget | None = None,
    ) -> ContentAutomaton:
        """Compile a model, rejecting coincident transitions for one name."""
        work = budget if budget is not None else _Budget(DTDLimits(), "grammar")
        if model.kind == "empty":
            return cls((MappingProxyType({}),), frozenset({0}))
        if model.kind == "any":
            return cls((), frozenset(), declared_elements)
        if model.kind == "mixed":
            work.consume("max_validation_steps", len(model.children))
            names = frozenset(child.name for child in model.children if child.name is not None)
            if len(names) != len(model.children):
                raise _AmbiguousContent("A mixed content name occurs more than once")
            return cls((), frozenset(), names)
        return _PositionBuilder(work).compile(model)

    def accepts(self, child_names: Iterable[str], *, budget: _Budget) -> bool:
        """Check child element order and cardinality, charging each visited child."""
        state = 0
        for name in child_names:
            budget.consume("max_validation_steps")
            if self._repeated_names is not None:
                if name not in self._repeated_names:
                    return False
                continue
            next_state = self._transitions[state].get(name)
            if next_state is None:
                return False
            state = next_state
        return self._repeated_names is not None or state in self._accepting


@dataclass(slots=True)
class _Positions:
    first: set[int]
    last: set[int]
    nullable: bool


class _PositionBuilder:
    def __init__(self, budget: _Budget) -> None:
        self.budget = budget
        self.names = [""]
        self.follow: list[set[int]] = [set()]

    def _connect(self, previous: set[int], following: set[int]) -> None:
        self.budget.consume("max_validation_steps", len(previous) * len(following))
        for position in previous:
            self.follow[position].update(following)

    def _particle(self, model: ContentModel, parts: list[_Positions]) -> _Positions:
        if model.kind == "name":
            assert model.name is not None
            index = len(self.names)
            self.names.append(model.name)
            self.follow.append(set())
            result = _Positions({index}, {index}, False)
        elif model.kind == "choice":
            result = _Positions(set(), set(), False)
            for part in parts:
                self.budget.consume("max_validation_steps", len(part.first) + len(part.last))
                result.first.update(part.first)
                result.last.update(part.last)
                result.nullable |= part.nullable
        else:
            result = parts[0]
            for part in parts[1:]:
                self._connect(result.last, part.first)
                if result.nullable:
                    self.budget.consume("max_validation_steps", len(part.first))
                    result.first.update(part.first)
                if part.nullable:
                    self.budget.consume("max_validation_steps", len(part.last))
                    result.last.update(part.last)
                else:
                    result.last = part.last
                result.nullable &= part.nullable
        if model.occurrence in ("zero-or-more", "one-or-more"):
            self._connect(result.last, result.first)
        if model.occurrence in ("optional", "zero-or-more"):
            result.nullable = True
        return result

    def compile(self, model: ContentModel) -> ContentAutomaton:
        stack = [(model, 1, False)]
        compiled: list[_Positions] = []
        while stack:
            particle, depth, ready = stack.pop()
            if not ready:
                self.budget.consume("max_validation_steps")
                self.budget.observe("max_content_model_depth", depth)
                stack.append((particle, depth, True))
                stack.extend((child, depth + 1, False) for child in reversed(particle.children))
                continue
            count = len(particle.children)
            parts = compiled[-count:] if count else []
            if count:
                del compiled[-count:]
            compiled.append(self._particle(particle, parts))
        root = compiled[0]
        self.follow[0] = root.first
        transitions: list[Mapping[str, int]] = []
        for positions in self.follow:
            table: dict[str, int] = {}
            for position in positions:
                self.budget.consume("max_validation_steps")
                name = self.names[position]
                if name in table:
                    raise _AmbiguousContent(f"More than one position matches {name!r}")
                table[name] = position
            transitions.append(MappingProxyType(table))
        if root.nullable:
            root.last.add(0)
        return ContentAutomaton(tuple(transitions), frozenset(root.last))
