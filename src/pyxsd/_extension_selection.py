"""Immutable extension registrations and binding-independent selection rules."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from pyxsd.exceptions import PyXSDError

if TYPE_CHECKING:
    from pyxsd.extension_validation import _Rule

_BINDINGS = ("xsd", "rng", "xml", "json", "toml", "yaml")
_SELECTOR_BINDINGS = {
    "for_type": ("xsd",),
    "for_namespace": ("xsd",),
    "for_kind": ("xsd",),
    "where": ("xsd",),
    "for_path": ("xsd",),
    "for_element": ("rng", "xml"),
    "for_route": ("rng",),
    "for_node": ("xml",),
    "for_occurrence": ("xsd", "rng", "xml"),
    "for_pointer": ("json", "toml", "yaml"),
    "for_schema": ("json",),
}


@dataclass(frozen=True, slots=True)
class ExtensionSelector:
    """A selector's authoring method, raw arguments, receiver and obligation.

    ``kind`` names the register method. ``arguments`` preserves its selector
    arguments in signature order, including defaults, and ``required``
    records whether the owning binding must find a match. ``receiver`` is
    ``"direct"`` or ``"view"``; a RELAX NG element's optional view fallback
    is in its selector arguments.
    """

    kind: str
    arguments: tuple[object, ...]
    required: bool
    receiver: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "arguments", tuple(self.arguments))

    @property
    def bindings(self) -> tuple[str, ...]:
        """Binding keys supporting this selector kind."""
        return _SELECTOR_BINDINGS[self.kind]

    def _label(self) -> str:
        # Do not stringify executable predicates, which can include object
        # addresses or run code via a user-defined repr.
        if self.kind == "where" or (self.kind == "for_node" and self.arguments[0] is None):
            return f"{self.kind}(predicate)"
        arguments = ", ".join(repr(argument) for argument in self.arguments)
        return f"{self.kind}({arguments})"


class ExtensionRegistration(NamedTuple):
    """One registered ``mixin`` class and its ``selector``.

    Its position in a snapshot gives its registration order. ``matcher``
    is internal XSD declaration resolution data; use ``selector`` to
    inspect the registration.
    """

    matcher: Callable[[Any], bool] | str | None
    mixin: type
    selector: ExtensionSelector


@dataclass(frozen=True, slots=True, eq=False)
class ExtensionSnapshot:
    """The immutable, binding-specific selection made by :meth:`~pyxsd.Extensions.snapshot`.

    ``binding`` is the binding key; ``registrations`` is a tuple in original
    registration order (later matches have higher precedence). Each record
    exposes its ``mixin`` class and ``selector`` with ``kind``, ``arguments``,
    ``receiver`` (``"direct"`` or ``"view"``), ``bindings`` and ``required``.
    Taking a snapshot neither resolves targets nor calls a selector
    predicate. The selection retains the original class and callable objects.
    """

    binding: str
    registrations: tuple[ExtensionRegistration, ...]
    _rules: tuple[_Rule, ...] = field(default=(), kw_only=True, repr=False)
    _origins: tuple[tuple[str, str], ...] = field(default=(), kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if self.binding not in _BINDINGS:
            raise ValueError(f"{self.binding!r} extension snapshot: unknown binding")
        object.__setattr__(self, "registrations", tuple(self.registrations))
        for registration in self.registrations:
            selector = registration.selector
            if self.binding not in selector.bindings:
                raise PyXSDError(
                    _diagnostic(self.binding, "snapshot", selector._label(), "unsupported selector")
                )


def _diagnostic(binding: str, phase: str, selector: str, reason: str) -> str:
    return f"{binding} {phase} extension {selector}: {reason}"


def _winning_mixins(matches: Iterable[ExtensionRegistration]) -> tuple[type, ...]:
    """Deduplicate already precedence-ordered matches by class identity."""
    return tuple({id(match.mixin): match.mixin for match in matches}.values())


def _element_name(name: str) -> None:
    from pyxsd.schemaless.tree import _XmlPath

    message = f"rng/xml register extension for_element: invalid expanded element name {name!r}"
    if not isinstance(name, str):
        raise TypeError(message)
    try:
        path = _XmlPath.parse(f"/{name}")
    except ValueError as exc:
        raise ValueError(message) from exc
    if path.steps != ((name, None),):
        raise ValueError(message)


def _element_path(path: str, binding: str, selector: str) -> None:
    from pyxsd.schemaless.tree import _XmlPath

    message = _diagnostic(binding, "register", selector, f"invalid XML element path {path!r}")
    if not isinstance(path, str):
        raise TypeError(message)
    try:
        parsed = _XmlPath.parse(path)
    except ValueError as exc:
        raise ValueError(message) from exc
    if parsed.attribute is not None:
        raise ValueError(f"{message}: attributes are not elements")


def _pointer(pointer: str, binding: str, selector: str) -> None:
    from pyxsd.schemaless.data_pointers import pointer_syntax

    if not isinstance(pointer, str):
        raise TypeError(_diagnostic(binding, "register", selector, "pointer must be a string"))
    if reason := pointer_syntax(pointer):
        raise ValueError(
            _diagnostic(binding, "register", selector, f"pointer {pointer!r} {reason}")
        )
