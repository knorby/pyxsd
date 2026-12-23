"""Discovery and checked invocation of published operations on bound documents."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import FunctionType
from typing import TYPE_CHECKING, TypeAlias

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
from pyxsd.operations import ExtensionInventory, OperationSpec, _inventory, _operation_function
from pyxsd.relaxng.schema import RelaxNGSchema
from pyxsd.schema import Schema
from pyxsd.schemaless.json_document import JsonDocument
from pyxsd.schemaless.toml_document import TomlDocument
from pyxsd.schemaless.yaml_document import YamlDocument
from pyxsd.validation import _bounded_message
from pyxsd.xdm.errors import XdmInputError

if TYPE_CHECKING:
    from pyxsd._extension_selection import ExtensionSnapshot
    from pyxsd.extension_policy import ExtensionPolicy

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
    """An attributed item failure, without a live exception or traceback."""

    code: str
    message: str


@dataclass(frozen=True, slots=True)
class OperationItem:
    """The checked wire result or failure for one exact bound occurrence.

    A ``None`` value with no error is a successful null result.
    """

    location: IssueLocation
    revision: str
    value: object = None
    error: OperationFailure | None = None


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
    operations = []
    for operation in inventory.operations:
        collection, revision = origins[operation.registration]
        identity = (
            f"{collection}@{revision}#operation:{operation.selector.receiver}:{operation.name}"
        )
        operations.append(replace(operation, operation_id=identity))
    return replace(inventory, operations=tuple(operations))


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
    """
    if isinstance(target, (Document, JsonDocument, TomlDocument, YamlDocument)):
        snapshot = _snapshot(target)
        if selection is None:
            policy = getattr(target, "_extension_policy", _DEFAULT)
        else:
            inventories = tuple(map(_at, _views(target, selection)))
            if snapshot is None or not inventories:
                return ExtensionInventory((), (), ())
            rules = tuple(dict.fromkeys(rule for inv in inventories for rule in inv.rules))
            operations = tuple(dict.fromkeys(op for inv in inventories for op in inv.operations))
            return _identified(
                ExtensionInventory(
                    tuple(dict.fromkeys(member for inv in inventories for member in inv.members)),
                    operations,
                    inventories[0].selectors,
                    rules,
                    tuple(dict.fromkeys(rule.requires for rule in rules)),
                ),
                snapshot._origins,
            )
    else:
        if selection is not None:
            raise TypeError("operation selection requires a bound document")
        if isinstance(target, ExtensionInventory):
            return target
        if isinstance(target, Extensions):
            return _identified(target.describe(), target._origins)
        if not isinstance(target, (Schema, RelaxNGSchema)):
            raise TypeError(
                "expected a bound document, compiled schema, registry, or extension inventory"
            )
        snapshot, policy = target.extension_snapshot, target._extension_policy
    return ExtensionInventory((), (), ()) if snapshot is None else _declared(snapshot, policy)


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
    position, with no fallback to a lower-priority declaration.

    :raises ValueError: For an unavailable ID, invalid selection or cardinality.
    :raises TypeError: For invalid document, selection or named arguments.
    :raises ~pyxsd.PyXSDError: For stale or changed binding evidence.
    """
    if not isinstance(document, (Document, JsonDocument, TomlDocument, YamlDocument)):
        raise TypeError("operation calls require a bound document")
    if type(operation_id) is not str:
        raise TypeError("operation ID must be a string")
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

    items = []
    for call in calls:
        items.append(call.invoke() if isinstance(call, _Call) else call)
        if not current():
            raise PyXSDError("operation changed the bound document; revalidate before reusing it")
    return OperationBatch(operation_id, tuple(items), total, True)
