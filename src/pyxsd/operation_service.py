"""Discovery and checked invocation of published operations on bound documents."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import chain
from types import FunctionType
from typing import TYPE_CHECKING, TypeAlias

from pyxsd._lexical import LexicalElement
from pyxsd.document import Document
from pyxsd.exceptions import PyXSDError
from pyxsd.extension_policy import _DEFAULT
from pyxsd.extension_validation import _extension_inventory, _selected
from pyxsd.extension_views import (
    NativeView,
    XmlView,
    _address,
    _element_selection,
    _elements,
    _native_inventory_at,
    _new_view,
    _view_at,
    _xml_inventory_at,
)
from pyxsd.extensions import Extensions
from pyxsd.locations import IssueLocation
from pyxsd.operations import (
    ExtensionInventory,
    ExtensionMember,
    OperationSpec,
    _inventory,
    _operation_function,
    _operation_id,
)
from pyxsd.relaxng.schema import RelaxNGSchema
from pyxsd.schema import Schema
from pyxsd.schemaless.json_document import JsonDocument
from pyxsd.schemaless.toml_document import TomlDocument
from pyxsd.schemaless.yaml_document import YamlDocument
from pyxsd.validation import _bounded_message
from pyxsd.xdm.errors import XdmInputError

if TYPE_CHECKING:
    from pyxsd._extension_selection import ExtensionSelector, ExtensionSnapshot
    from pyxsd.extension_policy import ExtensionPolicy
    from pyxsd.extension_validation import ExtensionRule

__all__ = [
    "OperationBatch",
    "OperationFailure",
    "OperationItem",
    "call_operation",
    "describe_operations",
]

_Document: TypeAlias = Document | JsonDocument | TomlDocument | YamlDocument
_Selection: TypeAlias = str | XmlView | NativeView | Sequence[str | NativeView]


@dataclass(frozen=True, slots=True)
class OperationFailure:
    """An attributed item failure, without a live exception or traceback.

    ``code`` must be nonempty and both fields must be strings.
    """

    code: str
    message: str

    def __post_init__(self) -> None:
        _require_nonempty(self.code, "code")
        if type(self.message) is not str:
            raise TypeError("message must be a string")


@dataclass(frozen=True, slots=True)
class OperationItem:
    """The checked wire result or failure for one exact bound occurrence.

    A ``None`` value with no error is a successful null result. An errored
    item has no value; ``revision`` must be a nonempty string.
    """

    location: IssueLocation
    revision: str
    value: object = None
    error: OperationFailure | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.location, IssueLocation):
            raise TypeError("location must be an IssueLocation")
        _require_nonempty(self.revision, "revision")
        if self.error is not None:
            if type(self.error) is not OperationFailure:
                raise TypeError("error must be an OperationFailure or None")
            if self.value is not None:
                raise ValueError("an operation item cannot have both a value and an error")


def _require_nonempty(value: str, name: str) -> None:
    if type(value) is not str:
        raise TypeError(f"{name} must be a string")
    if not value:
        raise ValueError(f"{name} must not be empty")


@dataclass(frozen=True, slots=True)
class OperationBatch:
    """The ordered outcome of one operation over a single bound document.

    ``total`` counts all selected occurrences, including failed items.
    ``complete`` means the selection was fully enumerated and each result
    is present; it does not imply every item succeeded.
    """

    operation_id: str
    items: tuple[OperationItem, ...]
    total: int
    complete: bool


def _snapshot(document: _Document) -> ExtensionSnapshot | None:
    selection = (
        document._xml_extensions if isinstance(document, Document) else document._native_extensions
    )
    return None if selection is None else selection.snapshot


def _views(document: _Document, selection: _Selection) -> tuple[XmlView | NativeView, ...]:
    if isinstance(document, Document):
        if isinstance(selection, XmlView):
            if selection._document is not document:
                raise ValueError("foreign XML receiver")
            XmlView._check_current(selection)
            return (_view_at(document, _address(selection._location.path)),)
        if not isinstance(selection, str):
            raise TypeError("XML selection must be an element path or XML view")
        path = _element_selection(selection)
        return tuple(
            _new_view(document, node, address) for node, address in _elements(document, path)
        )

    pointers = (selection,) if isinstance(selection, (str, NativeView)) else selection
    if not isinstance(pointers, Sequence):
        raise TypeError("native selection must be a pointer, view, or ordered sequence of them")
    views = []
    for pointer in pointers:
        if isinstance(pointer, str):
            views.append(document.view_at(pointer))
        elif isinstance(pointer, NativeView):
            if pointer.document is not document:
                raise ValueError("foreign native receiver")
            # Resolve the class and location on the owner, even for a
            # caller-constructed view.
            views.append(document.view_at(pointer.pointer))
        else:
            raise TypeError("native selection must contain only pointers or native views")
    return tuple(views)


def _identified(
    inventory: ExtensionInventory, origins: Sequence[tuple[str, str]]
) -> ExtensionInventory:
    collections = tuple(f"{collection}@{revision}" for collection, revision in origins)
    operations = tuple(
        replace(spec, operation_id=_operation_id(collections[spec.registration], spec))
        for spec in inventory.operations
    )
    return replace(inventory, operations=operations, selector_collections=collections)


def _declared(snapshot: ExtensionSnapshot, policy: ExtensionPolicy) -> ExtensionInventory:
    raw = _inventory(snapshot.registrations)
    # A declared direct RELAX NG operation can have a separate view identity.
    fallbacks = tuple(
        replace(op, selector=replace(op.selector, receiver="view"))
        for op in raw.operations
        if snapshot.binding == "rng"
        and op.selector.kind == "for_element"
        and op.selector.arguments[1] == "view"
    )
    selected = _extension_inventory(
        replace(raw, operations=(*raw.operations, *fallbacks)),
        snapshot,
        policy,
        range(len(raw.selectors)),
    )
    rules = (
        *selected.rules,
        *(
            rule.spec
            for rule in snapshot._rules
            if rule.registration is None
            and policy.extension_validation != "off"
            and _selected(rule.spec, policy)
        ),
    )
    return _identified(
        replace(
            selected,
            rules=rules,
            prerequisites=tuple(dict.fromkeys(rule.requires for rule in rules)),
        ),
        snapshot._origins,
    )


def _at(view: XmlView | NativeView) -> ExtensionInventory:
    return _xml_inventory_at(view) if isinstance(view, XmlView) else _native_inventory_at(view)


def _merge_selected(inventories: Iterable[ExtensionInventory]) -> ExtensionInventory:
    """Reindex the access forms of registrations seen across the selection."""
    positions: dict[tuple[int, ExtensionSelector], int] = {}
    collections: list[str] = []
    members: dict[ExtensionMember, None] = {}
    operations: dict[OperationSpec, None] = {}
    rules: dict[ExtensionRule, None] = {}
    for inventory in inventories:
        indices = []
        for index, selector in enumerate(inventory.selectors):
            key = (index, selector)
            if key not in positions:
                positions[key] = len(positions)
                collections.append(inventory.selector_collections[index])
            indices.append(positions[key])
        for member in inventory.members:
            members[replace(member, registration=indices[member.registration])] = None
        for operation in inventory.operations:
            operations[replace(operation, registration=indices[operation.registration])] = None
        rules.update(dict.fromkeys(inventory.rules))
    return ExtensionInventory(
        tuple(members),
        tuple(operations),
        tuple(selector for _, selector in positions),
        tuple(rules),
        tuple(dict.fromkeys(rule.requires for rule in rules)),
        selector_collections=tuple(collections),
    )


def describe_operations(
    target: _Document | Schema | RelaxNGSchema | Extensions | ExtensionInventory,
    *,
    selection: _Selection | None = None,
) -> ExtensionInventory:
    """Describe published metadata without calling methods or loading suppliers.

    Pass an existing catalog inventory, a registry, a compiled schema or a
    bound document. Only a document accepts *selection*. As in
    :func:`call_operation`, XML paths use expanded names and native
    selections use ordered pointers or held views. A selected description
    combines the actual receiver winners in selection order, omitting
    duplicates. Without an occurrence selection the inventory describes
    declarations; that alone does not prove a match on a concrete receiver.

    :raises ValueError: If a supplied inventory advertises operations without
        collection provenance. Pass its owning registry or use catalog
        target inspection to obtain qualified IDs.
    """
    if isinstance(target, (Document, JsonDocument, TomlDocument, YamlDocument)):
        snapshot = _snapshot(target)
        if selection is None:
            policy = getattr(target, "_extension_policy", _DEFAULT)
        else:
            views = _views(target, selection)
            if snapshot is None:
                return ExtensionInventory((), (), ())
            return _merge_selected(_identified(_at(view), snapshot._origins) for view in views)
    else:
        if selection is not None:
            raise TypeError("operation selection requires a bound document")
        if isinstance(target, ExtensionInventory):
            if any(spec.operation_id is None for spec in target.operations):
                raise ValueError("published operation inventory lacks collection provenance")
            return target
        if isinstance(target, Extensions):
            return _identified(target.describe(), target._origins)
        if not isinstance(target, (Schema, RelaxNGSchema)):
            raise TypeError(
                "expected a bound document, compiled schema, registry, or extension inventory"
            )
        snapshot, policy = target.extension_snapshot, target._extension_policy
    return ExtensionInventory((), (), ()) if snapshot is None else _declared(snapshot, policy)


def _native_state(root: object) -> tuple[dict[int, tuple[int, ...]], list[object]]:
    """Record native container edges once, keeping identities alive across the call."""
    stack = [root]
    signature: dict[int, tuple[int, ...]] = {}
    originals = []
    while stack:
        item = stack.pop()
        identity = id(item)
        if identity in signature:
            continue
        originals.append(item)
        if isinstance(item, dict):
            children = tuple(chain.from_iterable(item.items()))
        elif isinstance(item, list):
            children = tuple(item)
        else:
            children = ()
        signature[identity] = tuple(map(id, children))
        stack.extend(children)
    return signature, originals


def _container_freshness(document: _Document) -> Callable[[], bool] | None:
    if isinstance(document, Document):
        # XSD already compares its structural snapshot through the normal check.
        if isinstance(document.root, LexicalElement):
            return Document._extension_freshness(document)
        return None
    baseline = _native_state(document._value)
    return lambda: baseline[0] == _native_state(document._value)[0]


@dataclass(frozen=True, slots=True)
class _Call:
    location: IssueLocation
    revision: str
    spec: OperationSpec
    function: FunctionType
    receiver: object
    arguments: dict[str, object]

    def invoke(self) -> OperationItem:
        try:
            value = self.function(self.receiver, **self.arguments)
        except Exception as exc:
            return self.failure("operation-raised", exc)
        try:
            checked = self.spec.validate_result(value)
        except TypeError as exc:
            return self.failure("operation-result", exc)
        return OperationItem(self.location, self.revision, checked)

    def failure(self, code: str, error: Exception) -> OperationItem:
        name = type(error).__name__
        try:
            message = f"{name}: {error}"
        except Exception:
            message = name
        message = message.encode("utf-8", errors="backslashreplace").decode("utf-8")
        return OperationItem(
            self.location,
            self.revision,
            error=OperationFailure(code, _bounded_message(message, 1024)),
        )


def call_operation(
    document: _Document,
    operation_id: str,
    arguments: Mapping[str, object],
    *,
    selection: _Selection,
    many: bool = False,
) -> OperationBatch:
    """Invoke the published ID on exact occurrences of an already bound document.

    Use ``collection@revision#operation:receiver:name`` from the inventory.
    XML paths use Clark names and same-name sibling indices as in
    ``view_at``; native pointers use RFC 6901 and keep the supplied order
    and the owning YAML stream member index. One mode requires exactly one
    match; many mode includes zero. A held view must belong to the document.

    The service uses the policy carried by the owning binding. It checks all
    named arguments before calling any winner and uses the declared result
    contract for lossless wire conversion. Published implementations are
    trusted Python read operations. Receiver failures occupy their original
    position, with no fallback to a lower-priority declaration. Detected
    document edits invalidate the batch; trusted Python writes are not rolled back.

    :raises ValueError: For an unavailable ID, invalid selection or cardinality.
    :raises TypeError: For invalid document, selection or named arguments.
    :raises ~pyxsd.PyXSDError: For stale or changed binding evidence.
    """
    if not isinstance(document, (Document, JsonDocument, TomlDocument, YamlDocument)):
        raise TypeError("operation calls require a bound document")
    if type(operation_id) is not str:
        raise TypeError("operation ID must be a string")
    if type(many) is not bool:
        raise TypeError("many must be a bool")
    snapshot = _snapshot(document)
    if snapshot is None:
        raise ValueError(f"no published operation {operation_id!r} in this binding")
    if isinstance(document, Document) and document._xdm_capture is not None:
        try:
            Document.to_xdm(document)
        except XdmInputError as exc:
            raise PyXSDError("stale operation evidence; revalidate the document") from exc
    current = document._extension_freshness()
    if not current() or not document.validation.current:
        raise PyXSDError("stale operation evidence; revalidate the document")

    policy = getattr(document, "_extension_policy", _DEFAULT)
    declared = _declared(snapshot, policy)
    spec = next((op for op in declared.operations if op.operation_id == operation_id), None)
    if spec is None:
        raise ValueError(f"no published operation {operation_id!r} in this binding")
    revision = snapshot._origins[spec.registration][1]
    views = _views(document, selection)
    total = len(views)
    if not many and total != 1:
        raise ValueError(f"operation selection requires exactly one occurrence; matched {total}")

    calls: list[_Call | OperationItem] = []
    for view in views:
        location = view._location
        runtime = _identified(_at(view), snapshot._origins)
        actual = next((op for op in runtime.operations if op.operation_id == operation_id), None)
        if actual is None:
            error = OperationFailure(
                "operation-unavailable", "operation is not published on this receiver"
            )
            calls.append(OperationItem(location, revision, error=error))
            continue
        receiver = (
            view._node
            if isinstance(view, XmlView) and actual.selector.receiver == "direct"
            else view
        )
        calls.append(
            _Call(
                location,
                revision,
                actual,
                _operation_function(receiver, actual),
                receiver,
                actual.validate_arguments(arguments),
            )
        )
    if not any(isinstance(call, _Call) for call in calls):
        spec.validate_arguments(arguments)

    containers_current = _container_freshness(document)
    items = []
    for call in calls:
        items.append(call.invoke() if isinstance(call, _Call) else call)
        if not current():
            raise PyXSDError("operation changed the bound document; revalidate before reusing it")
    if containers_current is not None and not containers_current():
        raise PyXSDError("operation changed the bound document; revalidate before reusing it")
    return OperationBatch(operation_id, tuple(items), total, True)
