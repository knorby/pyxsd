"""Iterative document-local ID indexing."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Generic, Literal, TypeVar, cast

from pyxsd.xlink._links import _reference, _validate_names
from pyxsd.xlink._vocabulary import XML_ID

if TYPE_CHECKING:
    from pyxsd.nodes import XMLNode

_Node = TypeVar("_Node", bound="XMLNode")
_Target = TypeVar("_Target")


@dataclass(frozen=True, slots=True)
class Resolution(Generic[_Target]):
    """A local lookup outcome with a target only when exactly one matched."""

    kind: Literal["absent", "malformed", "external", "unresolved", "resolved", "ambiguous"]
    fragment: str | None
    target: _Target | None


def _walk(root: _Node | None) -> Iterator[tuple[int, int | None, _Node]]:
    from pyxsd.extension_views import _children

    if root is None:
        return
    stack: list[tuple[int | None, _Node]] = [(None, root)]
    ordinal = 0
    while stack:
        parent, node = stack.pop()
        ordinal += 1
        yield ordinal, parent, node
        children = [cast(_Node, child) for child in _children(node) if child is not None]
        stack.extend((ordinal, child) for child in reversed(children))


def _validate_ids(ids: tuple[str, ...] | Callable[[_Node], Iterable[str]]) -> None:
    if isinstance(ids, tuple):
        _validate_names(ids, "ids")
    elif not callable(ids):
        raise TypeError("ids must be a tuple of names or a callable")


def _ids_for(
    node: _Node, ids: tuple[str, ...] | Callable[[_Node], Iterable[str]]
) -> tuple[str, ...]:
    from pyxsd.extension_views import lexical_attribute

    values: Iterable[str]
    if isinstance(ids, tuple):
        values = (value for name in ids if (value := lexical_attribute(node, name)) is not None)
    else:
        values = ids(node)
        if isinstance(values, str):
            raise TypeError("ID selector must return an iterable of strings, not a string")
    unique: dict[str, None] = {}
    for value in values:
        if not isinstance(value, str):
            raise TypeError("IDs must be strings")
        if value.strip():
            unique[value] = None
    return tuple(unique)


def _add_targets(buckets: dict[str, list[_Target]], ids: Iterable[str], target: _Target) -> None:
    for identifier in ids:
        buckets.setdefault(identifier, []).append(target)


def _resolve(href: str | None, buckets: Mapping[str, Sequence[_Target]]) -> Resolution[_Target]:
    kind, fragment = _reference(href)
    if kind != "local":
        return Resolution(kind, None, None)
    candidates = buckets.get(fragment, ())
    if not candidates:
        return Resolution("unresolved", fragment, None)
    if len(candidates) != 1:
        return Resolution("ambiguous", fragment, None)
    return Resolution("resolved", fragment, candidates[0])


class LocalIndex(Generic[_Node]):
    """A reusable snapshot of ID occurrences in one XML tree.

    By default, select the expanded name of ``xml:id``. An explicit tuple
    replaces the default; a selector may instead supply ID strings using
    application or schema evidence. Blank IDs are ignored and others match
    exactly. Aliases at the same occurrence do not create duplicate matches.
    The index retains bound target elements; rebuild it after editing.

    :raises TypeError: The ID selection or its results have the wrong type.
    :raises ValueError: The tuple of names is empty or contains a blank name.
    :raises ~pyxsd.PyXSDError: Lexical evidence for a named attribute is unavailable.
    """

    __slots__ = ("_buckets",)

    def __init__(
        self,
        root: _Node | None,
        *,
        ids: tuple[str, ...] | Callable[[_Node], Iterable[str]] = (XML_ID,),
    ) -> None:
        _validate_ids(ids)
        self._buckets: dict[str, list[_Node]] = {}
        for _, _, node in _walk(root):
            _add_targets(self._buckets, _ids_for(node, ids), node)

    def resolve(self, href: str | None) -> Resolution[_Node]:
        """Look up a literal fragment, returning a bound target only if unique.

        External and malformed spellings have no lookup target. No resource
        is opened, even when the reference could be interpreted as a URI.
        """
        return _resolve(href, self._buckets)
