"""Discover published Python operations and check their wire contracts."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import FunctionType
from typing import TYPE_CHECKING, TypeVar, cast

from pyxsd._extension_selection import (
    ExtensionRegistration,
    ExtensionSelector,
    _winning_mixins,
)
from pyxsd._operation_types import (
    LexicalValue,
    OperationType,
    _AnnotationReader,
    _class_dict,
    _convert,
    _function_annotations,
)

if TYPE_CHECKING:
    from pyxsd.catalog.extensions import ExtensionClaim
    from pyxsd.extension_validation import ExtensionRule

__all__ = [
    "ExtensionInventory",
    "ExtensionMember",
    "LexicalValue",
    "OperationParameter",
    "OperationSpec",
    "OperationType",
    "operation",
]

_Function = TypeVar("_Function", bound=Callable[..., object])
_OPERATION = "__pyxsd_operation__"
_POSITIONAL = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
_NAMED = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def operation(function: _Function) -> _Function:
    """Mark a plain synchronous function for publication and return it unchanged.

    Decorate a public instance method on a registered mixin, or register
    a decorated free function with :meth:`pyxsd.Extensions.register_operation`.
    The first positional parameter receives the bound object. The remaining
    parameters must accept named arguments and have supported annotations;
    the result requires an annotation as well. See :class:`OperationType`.
    :meth:`pyxsd.Extensions.describe` checks the winning declarations. An
    undecorated override revokes publication at that target.

    :raises TypeError: If *function* is not a plain synchronous function.
    """
    if (
        type(function) is not FunctionType
        or inspect.iscoroutinefunction(function)
        or inspect.isgeneratorfunction(function)
        or inspect.isasyncgenfunction(function)
    ):
        raise TypeError("@operation requires a plain synchronous function")
    setattr(function, _OPERATION, True)
    return function


@dataclass(frozen=True, slots=True)
class OperationParameter:
    """One named input and its wire-encoded default.

    ``contract`` describes the input. ``default_json`` is ``None`` for a
    required input. A nullable input
    with an explicit null default instead has ``default_json == "null"``.
    """

    name: str
    contract: OperationType
    default_json: str | None

    @property
    def required(self) -> bool:
        """Whether callers must supply this argument."""
        return self.default_json is None

    @property
    def default(self) -> object:
        """Return a fresh wire value, or ``None`` for a required parameter."""
        return None if self.default_json is None else json.loads(self.default_json)


@dataclass(frozen=True, slots=True)
class ExtensionMember:
    """A winning public Python member within one selector group.

    ``declaration`` is a descriptive Python qualified name. ``kind`` is
    ``"method"``, ``"property"`` or ``"attribute"``. ``registration``
    is the zero-based position in the inventory's ``selectors`` tuple.
    """

    name: str
    declaration: str
    kind: str
    registration: int
    selector: ExtensionSelector


@dataclass(frozen=True, slots=True)
class OperationSpec:
    """A published declaration and its normalized input and result contracts.

    ``name`` is the local member name, ``declaration`` a descriptive Python
    qualified name, and ``registration`` a position in the inventory. The
    ``selector`` gives binding and receiver access. ``documentation`` is
    the cleaned docstring, with ``:example:`` field lines in ``examples``.
    The receiver is not part of ``parameters``. A specification is
    metadata; it does not authorize execution or prove a concrete match.
    ``operation_id`` is supplied by catalog target inspection and the shared
    operation service when collection provenance is available. It is not part
    of the inventory manifest.
    """

    name: str
    declaration: str
    registration: int
    selector: ExtensionSelector
    documentation: str
    examples: tuple[str, ...]
    parameters: tuple[OperationParameter, ...]
    result: OperationType
    operation_id: str | None = field(default=None, kw_only=True, compare=False)

    def validate_arguments(self, arguments: Mapping[str, object]) -> dict[str, object]:
        """Decode named wire *arguments* into Python keyword arguments.

        Optional arguments omitted by the caller are left to the function's
        defaults. Arrays for fixed tuples become tuples and decimal strings
        become exact :class:`decimal.Decimal` values.

        :raises TypeError: For unknown, missing or invalid arguments.
        """
        if not isinstance(arguments, Mapping):
            raise TypeError("operation arguments must be a mapping")
        supplied = dict(arguments)
        result = {}
        for parameter in self.parameters:
            name = parameter.name
            if name in supplied:
                result[name] = _convert(
                    parameter.contract, supplied.pop(name), f"argument {name!r}", wire_input=True
                )
            elif parameter.required:
                raise TypeError(f"missing operation argument {name!r}")
        if supplied:
            raise TypeError("unexpected operation argument names")
        return result

    def validate_result(self, value: object) -> object:
        """Validate a Python result and return the corresponding wire value.

        :raises TypeError: If *value* violates the result contract.
        """
        return _convert(self.result, value, "result", wire_input=False)


@dataclass(frozen=True, slots=True)
class ExtensionInventory:
    """A data-only inventory of extension members and published operations.

    ``selectors`` preserves registration order and access metadata without
    exposing executable predicates. A builder inventory groups winners by
    identical selection criteria. A document inventory resolves winners
    separately on the actual direct and view receivers, identified by
    ``member.selector.receiver``. ``rules`` and ``prerequisites`` are empty
    for an operation-only registry. ``claims`` carries optional catalog
    availability metadata attached by catalog inspection; it is excluded
    from equality and :meth:`to_manifest` serialization. ``selector_collections``,
    when present, gives the revisioned collection key for each entry in
    ``selectors``. Use it to look up a claim by key: ``claims`` also lists
    unselected collections and is not indexed by registration.
    """

    members: tuple[ExtensionMember, ...]
    operations: tuple[OperationSpec, ...]
    selectors: tuple[ExtensionSelector, ...]
    rules: tuple[ExtensionRule, ...] = ()
    prerequisites: tuple[str, ...] = ()
    claims: tuple[ExtensionClaim, ...] = field(default=(), compare=False)
    selector_collections: tuple[str, ...] = field(default=(), kw_only=True, compare=False)

    def to_manifest(self) -> str:
        """Return a deterministic native TOML fragment of this inventory.

        The fragment is a table of ``members``, ``operations``, ``selectors``,
        ``rules``, and ``prerequisites`` key assignments for a catalog
        ``pyxsd.bindings.v1`` collection ``inventory`` table. Absent optional
        fields are omitted and explicit null defaults are tagged values.
        Serialization is data-only and imports no supplier Python.
        """
        from pyxsd.catalog.extensions import _encode_inventory_toml

        return _encode_inventory_toml(self)


def _operation_id(collection_key: str, spec: OperationSpec) -> str:
    return f"{collection_key}#operation:{spec.selector.receiver}:{spec.name}"


def _is_operation(member: object) -> bool:
    return type(member) is FunctionType and member.__dict__.get(_OPERATION) is True


def _operation_function(receiver: object, specification: OperationSpec) -> FunctionType:
    """Retrieve the declared winner without evaluating any descriptor."""
    name = specification.name
    winner = next(
        _class_dict(owner)[name] for owner in _mro(type(receiver)) if name in _class_dict(owner)
    )
    return cast(FunctionType, winner)


def _operation_spec(member: ExtensionMember, function: FunctionType) -> OperationSpec:
    try:
        positional, *parameters = _operation_parameters(function)
        if positional.kind not in _POSITIONAL or positional.default is not inspect.Parameter.empty:
            raise TypeError("the receiver must be the first positional parameter without a default")
        annotations = _function_annotations(function)
        reader = _AnnotationReader(function.__globals__)
        inputs = []
        for parameter in parameters:
            if parameter.kind not in _NAMED:
                raise TypeError("operation parameters must accept named arguments")
            contract = reader.read(annotations.get(parameter.name, inspect.Parameter.empty))
            default = None
            if parameter.default is not inspect.Parameter.empty:
                value = _convert(
                    contract, parameter.default, f"default for {parameter.name!r}", wire_input=False
                )
                default = json.dumps(value, ensure_ascii=True, allow_nan=False)
            inputs.append(OperationParameter(parameter.name, contract, default))
        result = reader.read(annotations.get("return", inspect.Parameter.empty))
    except (TypeError, ValueError, RecursionError) as exc:
        raise TypeError(f"operation {member.declaration}: {exc}") from exc

    docs, examples = [], []
    for line in inspect.cleandoc(function.__doc__ or "").splitlines():
        if line.startswith(":example:"):
            examples.append(line.removeprefix(":example:").strip())
        else:
            docs.append(line)
    return OperationSpec(
        member.name,
        member.declaration,
        member.registration,
        member.selector,
        "\n".join(docs).strip(),
        tuple(examples),
        tuple(inputs),
        result,
    )


def _operation_parameters(function: FunctionType) -> tuple[inspect.Parameter, ...]:
    # Read the actual signature without invoking deferred annotations or
    # following a user-supplied __wrapped__ or __signature__.
    clone = FunctionType(
        function.__code__,
        function.__globals__,
        function.__name__,
        function.__defaults__,
        function.__closure__,
    )
    clone.__kwdefaults__ = function.__kwdefaults__
    return tuple(inspect.signature(clone).parameters.values())


def _mro(mixin: type) -> tuple[type, ...]:
    return type.__dict__["__mro__"].__get__(mixin)


def _merged_mro(mixins: tuple[type, ...]) -> list[type]:
    # A disposable class would run metaclass and __init_subclass__ hooks.
    # Merge the existing MROs by identity using Python's C3 ordering.
    pending = [[*map(id, _mro(mixin))] for mixin in mixins]
    owners = {id(cls): cls for mixin in mixins for cls in _mro(mixin)}
    pending.append([*map(id, mixins)])
    result = []
    while pending:
        tails = {base for order in pending for base in order[1:]}
        for order in pending:
            head = order[0]
            if head not in tails:
                break
        else:
            raise TypeError("extension selectors have an inconsistent mixin MRO")
        result.append(owners[head])
        pending = [
            remaining
            for order in pending
            if (remaining := order[1:] if order[0] == head else order)
        ]
    return result


def _inventory(entries: tuple[ExtensionRegistration, ...]) -> ExtensionInventory:
    groups: dict[tuple[object, ...], list[int]] = {}
    for index, entry in enumerate(entries):
        selector = entry.selector
        key = tuple(id(arg) if callable(arg) else arg for arg in selector.arguments)
        groups.setdefault((selector.kind, selector.receiver, key), []).append(index)
    surfaces = (
        (_merged_mro(_winning_mixins(entries[index] for index in reversed(indices))), indices)
        for indices in groups.values()
    )
    return _member_inventory(entries, surfaces)


def _member_inventory(
    entries: tuple[ExtensionRegistration, ...],
    surfaces: Iterable[tuple[Iterable[type], Iterable[int]]],
) -> ExtensionInventory:
    selectors = tuple(
        replace(
            entry.selector,
            arguments=tuple(
                "predicate" if callable(arg) else arg for arg in entry.selector.arguments
            ),
        )
        for entry in entries
    )
    members, operations = [], []
    for owners, indices in surfaces:
        indices = tuple(indices)
        registrations: dict[int, int] = {}
        for index in indices:
            for owner in _mro(entries[index].mixin):
                registrations[id(owner)] = index
        for index in indices:
            registrations[id(entries[index].mixin)] = index

        seen = set()
        for owner in owners:
            namespace = _class_dict(owner)
            for name, value in sorted(namespace.items()):
                if name.startswith("_") or name in seen:
                    continue
                seen.add(name)
                registration = registrations.get(id(owner))
                if registration is None:
                    continue
                if type(value) is FunctionType:
                    kind = "method"
                    declaration = f"{value.__module__}.{value.__qualname__}"
                else:
                    kind = "property" if issubclass(type(value), property) else "attribute"
                    qualified = type.__dict__["__qualname__"].__get__(owner)
                    declaration = f"{namespace.get('__module__')}.{qualified}.{name}"
                member = ExtensionMember(
                    name, declaration, kind, registration, selectors[registration]
                )
                members.append(member)
                if type(value) is FunctionType and _is_operation(value):
                    operations.append(_operation_spec(member, value))
    return ExtensionInventory(tuple(members), tuple(operations), selectors)
