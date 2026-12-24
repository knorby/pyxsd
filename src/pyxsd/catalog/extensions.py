"""Data-only catalog extension collections and reproducible inventory TOML."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from types import MappingProxyType
from typing import Any, Literal, cast

from pyxsd._extension_selection import _SELECTOR_BINDINGS, ExtensionSelector
from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    CatalogIdentityError,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef, _token
from pyxsd.catalog.records import (
    ActionSpec,
    CatalogRecord,
    FormatRecord,
    ManifestProvenance,
    ProfileRecord,
    SchemaRecord,
)
from pyxsd.extension_policy import ExtensionPolicy, _id_component, _member_identifiers
from pyxsd.extension_validation import ExtensionRule
from pyxsd.operations import (
    ExtensionInventory,
    ExtensionMember,
    OperationParameter,
    OperationSpec,
    OperationType,
    _operation_id,
)
from pyxsd.schemaless.toml_values import encode_toml

__all__ = [
    "BINDINGS_NAMESPACE",
    "CollectionDefault",
    "CollectionSelection",
    "ExtensionClaim",
    "ExtensionCollection",
    "ExtensionIndex",
    "ManifestBindings",
    "build_extension_index",
    "parse_bindings_namespace",
]

BINDINGS_NAMESPACE = "pyxsd.bindings.v1"

_BINDING_KEYS = ("xsd", "rng", "xml", "json", "toml", "yaml")
_SCHEMA_BINDINGS: Mapping[str, tuple[str, ...]] = {
    "xsd": ("xsd",),
    "rng": ("rng", "rnc"),
    "xml": ("xsd", "rng", "rnc"),
    "json": ("json-schema",),
}
_FORMAT_BINDINGS = frozenset(("xml", "json", "toml", "yaml"))
_TYPE_KINDS = frozenset(
    ("str", "bool", "int", "float", "decimal", "null", "list", "tuple", "record", "lexical")
)
_MEMBER_KINDS = ("method", "property", "attribute")
_RULE_RECEIVERS = ("direct", "view")
_NAMESPACE_PTR = "/extensions/" + BINDINGS_NAMESPACE


@dataclass(frozen=True, slots=True)
class ExtensionCollection:
    """A versioned, data-only collection of extension declarations on one target.

    ``key`` is ``namespace:name@revision`` (not a :class:`CatalogId`) and
    ``origin`` is ``namespace:name``. ``target`` is the resolved canonical
    schema or format record ID, ``requirements`` are resolved setup
    requirement IDs in declared order, and ``inventory`` is static inspection
    metadata: no supplier Python was imported to produce it. Once indexed on a
    catalog, ``inventory`` rules carry this collection's origin and revision
    so ``inventory_sha256`` and projected methods agree. ``entry_point``
    optionally names an entry in the ``pyxsd.bindings`` group for authorized
    factories; resolving or loading a factory is not performed here.
    """

    namespace: str
    name: str
    revision: str
    target: CatalogId
    binding: str
    supplier: str
    implementation_revision: str
    requirements: tuple[CatalogId, ...]
    inventory: ExtensionInventory
    provenance: ManifestProvenance
    entry_point: str | None = None

    @property
    def key(self) -> str:
        """Return the revision-qualified collection key ``namespace:name@revision``."""
        return f"{self.namespace}:{self.name}@{self.revision}"

    @property
    def origin(self) -> str:
        """Return the unversioned collection origin ``namespace:name``."""
        return f"{self.namespace}:{self.name}"

    @property
    def inventory_sha256(self) -> str:
        """Return the SHA-256 hex digest of the deterministic inventory TOML."""
        return sha256(self.inventory.to_manifest().encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class CollectionDefault:
    """Ordered default collection keys appointed by the owning target manifest.

    ``keys`` preserves its declared precedence order and is never sorted.
    """

    target: CatalogId
    keys: tuple[str, ...]
    provenance: ManifestProvenance


@dataclass(frozen=True, slots=True)
class CollectionSelection:
    """A manifest selection and policy for one owner action or named binding.

    Exactly one of ``action`` or ``binding`` is non-``None``. ``owner`` is a
    profile or implementation canonical record ID, and ``policy`` uses
    resolved collection keys in ``policy.collections`` when not ``"defaults"``.

    Rows are keyed by the declared ``action`` or ``binding`` text: an ``action``
    naming a bind action ID and a ``binding`` naming its port are separate
    entries that can resolve to the same validate action. Workflow resolution
    must normalize by the resolved validate action ID and reject conflicting
    policy choices rather than treating those rows as interchangeable. For
    ``implementation`` owners, action/binding existence and policy-collection
    target pairing are not checked against profile actions at index build;
    workflow resolution must validate action/alternative scope and
    compatibility before compiling or locking.
    """

    owner: CatalogId
    action: str | None
    binding: str | None
    policy: ExtensionPolicy
    provenance: ManifestProvenance


@dataclass(frozen=True, slots=True)
class ExtensionClaim:
    """One collection's advertised claim and metadata availability for a target.

    ``status`` is ``"selected"`` (enabled by the query policy), ``"unselected"``
    (not selected by defaults or the policy collection list), or ``"excluded"``
    (excluded by ``extension_policy.exclude``). ``operations_enabled`` and
    ``validation_enabled`` report policy availability only; host grants and
    supplier execution are resolved separately and never probed here.
    """

    collection: str
    target: CatalogId
    binding: str
    supplier: str
    implementation_revision: str
    default: bool
    selected: bool
    status: str
    reason: str
    operations_enabled: bool
    validation_enabled: bool
    requirements: tuple[CatalogId, ...]
    source_id: str
    provenance: ManifestProvenance


@dataclass(frozen=True, slots=True)
class ExtensionIndex:
    """Immutable index of extension collections, target defaults, and selections.

    ``collections`` maps ``namespace:name@revision`` keys to resolved
    :class:`ExtensionCollection` values. ``defaults`` is ordered by canonical
    target ID and ``selections`` by ``(owner, action, binding)`` for determinism;
    precedence lists inside entries keep their declared order.
    """

    collections: Mapping[str, ExtensionCollection]
    defaults: tuple[CollectionDefault, ...]
    selections: tuple[CollectionSelection, ...]

    def defaults_for(self, target: CatalogId | str) -> tuple[str, ...]:
        """Return the ordered default collection keys declared for *target*.

        *target* is a :class:`CatalogId` or canonical ID string. Returns an
        empty tuple both when no defaults entry is declared and when one is
        declared with empty ``keys``; use :meth:`has_defaults` to distinguish.
        """
        key = str(target)
        for entry in self.defaults:
            if str(entry.target) == key:
                return entry.keys
        return ()

    def has_defaults(self, target: CatalogId | str) -> bool:
        """Return whether a ``defaults`` entry is declared for *target*.

        Returns ``True`` even when that entry explicitly declares ``keys = []``.
        """
        key = str(target)
        return any(str(entry.target) == key for entry in self.defaults)

    def selections_for(self, owner: CatalogId | str) -> tuple[CollectionSelection, ...]:
        """Return the declared selections for owner *owner* in canonical order."""
        key = str(owner)
        return tuple(s for s in self.selections if str(s.owner) == key)


@dataclass(frozen=True, slots=True)
class ManifestBindings:
    """Manifest-local parsed ``pyxsd.bindings.v1`` contract before index resolution."""

    namespace: str
    provenance: ManifestProvenance
    collections: tuple[_CollectionDraft, ...]
    defaults: tuple[_DefaultDraft, ...]
    selections: tuple[_SelectionDraft, ...]


@dataclass(frozen=True, slots=True)
class _CollectionDraft:
    name: str
    revision: str
    target: str
    binding: str
    supplier: str
    implementation_revision: str
    entry_point: str | None
    requirements: tuple[str, ...]
    inventory: ExtensionInventory
    scope: _Scope


@dataclass(frozen=True, slots=True)
class _DefaultDraft:
    target: str
    keys: tuple[str, ...]
    scope: _Scope


@dataclass(frozen=True, slots=True)
class _SelectionDraft:
    owner: str
    action: str | None
    binding: str | None
    policy: ExtensionPolicy
    scope: _Scope


# ---------------------------------------------------------------------------
# Small TOML validation helpers with RFC 6901 pointers and relative paths


def _pointer(parent: str, *parts: object) -> str:
    return parent + "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


class _Scope:
    __slots__ = ("path", "pointer")

    def __init__(self, pointer: str, path: tuple[str | int, ...] = ()) -> None:
        self.pointer = pointer
        self.path = path

    def child(self, part: str | int) -> _Scope:
        return _Scope(_pointer(self.pointer, part), (*self.path, part))

    def error(self, message: str) -> CatalogDefinitionError:
        return CatalogDefinitionError(message, pointer=self.pointer, path=self.path)


def _table(value: object, scope: _Scope) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise scope.error("expected a table")
    return value


def _array(value: object, scope: _Scope) -> Sequence[object]:
    if not isinstance(value, (list, tuple)):
        raise scope.error("expected an array")
    return value


def _text(value: object, scope: _Scope, label: str) -> str:
    if not isinstance(value, str):
        raise scope.error(f"{label} must be a string")
    return str.__str__(value)


def _nonblank(value: object, scope: _Scope, label: str) -> str:
    text = _text(value, scope, label)
    if not text.strip():
        raise scope.error(f"{label} must be a nonblank string")
    return text


def _token_text(value: object, scope: _Scope, label: str) -> str:
    text = _text(value, scope, label)
    try:
        return _token(text, label, error=CatalogDefinitionError)
    except CatalogDefinitionError as exc:
        raise scope.error(exc.message) from exc


def _reject_keys(table: Mapping[str, object], allowed: Iterable[str], scope: _Scope) -> None:
    expected = tuple(allowed)
    for key in table:
        if key not in expected:
            raise scope.child(key).error(
                f"unknown key {key!r}; expected keys: {', '.join(expected)}"
            )


def _required(table: Mapping[str, object], key: str, scope: _Scope) -> object:
    if key not in table:
        raise scope.child(key).error(f"{key!r} is required")
    return table[key]


def _optional_bool(table: Mapping[str, object], key: str, scope: _Scope, default: bool) -> bool:
    if key not in table:
        return default
    value = table[key]
    if type(value) is not bool:
        raise scope.child(key).error(f"{key!r} must be a boolean")
    return bool(value)


def _nonblank_strings(value: object, scope: _Scope, label: str) -> tuple[str, ...]:
    arr = _array(value, scope)
    return tuple(_nonblank(item, scope.child(i), label) for i, item in enumerate(arr))


def _optional_nonblank_strings(
    table: Mapping[str, object], key: str, scope: _Scope
) -> tuple[str, ...]:
    if key not in table:
        return ()
    return _nonblank_strings(table[key], scope.child(key), key)


def _optional_strings(table: Mapping[str, object], key: str, scope: _Scope) -> tuple[str, ...]:
    if key not in table:
        return ()
    arr = _array(table[key], scope.child(key))
    return tuple(_text(item, scope.child(key).child(i), key) for i, item in enumerate(arr))


def _is_null_tag(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    if len(value) != 1:
        return False
    if "type" not in value:
        return False
    return value["type"] == "null"


# ---------------------------------------------------------------------------
# Inventory descriptor serialization and parsing


def _type_to_table(contract: OperationType) -> dict[str, Any]:
    table: dict[str, Any] = {"kind": contract.kind}
    if contract.nullable:
        table["nullable"] = True
    if contract.items:
        table["items"] = [_type_to_table(item) for item in contract.items]
    if contract.fields:
        fields: list[dict[str, Any]] = []
        for name, subtype, required in contract.fields:
            field_table: dict[str, Any] = {"name": name, "type": _type_to_table(subtype)}
            if not required:
                field_table["required"] = False
            fields.append(field_table)
        table["fields"] = fields
    return table


def _field_from_table(value: object, scope: _Scope) -> tuple[str, OperationType, bool]:
    table = _table(value, scope)
    _reject_keys(table, ("name", "type", "required"), scope)
    name = _nonblank(_required(table, "name", scope), scope.child("name"), "field name")
    subtype = _type_from_table(_required(table, "type", scope), scope.child("type"))
    required = _optional_bool(table, "required", scope, True)
    return name, subtype, required


def _type_from_table(value: object, scope: _Scope) -> OperationType:
    table = _table(value, scope)
    _reject_keys(table, ("kind", "nullable", "items", "fields"), scope)
    kind = _text(_required(table, "kind", scope), scope.child("kind"), "kind")
    if kind not in _TYPE_KINDS:
        raise scope.child("kind").error(f"unsupported operation type kind {kind!r}")
    nullable = _optional_bool(table, "nullable", scope, False)
    items: tuple[OperationType, ...] = ()
    if "items" in table:
        raw_items = _array(table["items"], scope.child("items"))
        items = tuple(
            _type_from_table(item, scope.child("items").child(i))
            for i, item in enumerate(raw_items)
        )
    fields: tuple[tuple[str, OperationType, bool], ...] = ()
    if "fields" in table:
        raw_fields = _array(table["fields"], scope.child("fields"))
        fields = tuple(
            _field_from_table(item, scope.child("fields").child(i))
            for i, item in enumerate(raw_fields)
        )
    if fields and kind != "record":
        raise scope.child("fields").error("operation type fields require kind 'record'")
    if kind == "record":
        seen_field_names: set[str] = set()
        for field_index, (field_name, _, _) in enumerate(fields):
            if field_name in seen_field_names:
                raise (
                    scope.child("fields")
                    .child(field_index)
                    .child("name")
                    .error(f"duplicate record field name {field_name!r}")
                )
            seen_field_names.add(field_name)
    if items and kind not in ("list", "tuple"):
        raise scope.child("items").error("operation type items require kind 'list' or 'tuple'")
    if kind == "list" and len(items) != 1:
        raise scope.child("items").error("list operation type requires exactly one item type")
    return OperationType(kind, nullable, items, fields)


def _arg_to_toml(value: object) -> Any:
    if value is None:
        return {"type": "null"}
    return value


def _selector_to_table(selector: ExtensionSelector) -> dict[str, Any]:
    table: dict[str, Any] = {
        "kind": selector.kind,
        "arguments": [_arg_to_toml(arg) for arg in selector.arguments],
    }
    if selector.required:
        table["required"] = True
    if selector.receiver != "direct":
        table["receiver"] = selector.receiver
    return table


def _selector_from_table(value: object, scope: _Scope) -> ExtensionSelector:
    table = _table(value, scope)
    _reject_keys(table, ("kind", "arguments", "required", "receiver"), scope)
    kind = _text(_required(table, "kind", scope), scope.child("kind"), "selector kind")
    if kind not in _SELECTOR_BINDINGS:
        raise scope.child("kind").error(f"unknown extension selector kind {kind!r}")
    arguments: list[object] = []
    if "arguments" in table:
        raw_args = _array(table["arguments"], scope.child("arguments"))
        for i, item in enumerate(raw_args):
            item_scope = scope.child("arguments").child(i)
            if _is_null_tag(item):
                arguments.append(None)
            elif isinstance(item, (str, int, float, bool)):
                arguments.append(item)
            else:
                raise item_scope.error("selector argument must be a scalar or tagged null value")
    required = _optional_bool(table, "required", scope, False)
    receiver = "direct"
    if "receiver" in table:
        receiver = _text(table["receiver"], scope.child("receiver"), "receiver")
    if receiver not in _RULE_RECEIVERS:
        raise scope.child("receiver").error("selector receiver must be 'direct' or 'view'")
    return ExtensionSelector(kind, tuple(arguments), required, receiver)


def _json_to_toml(value: Any) -> Any:
    if value is None:
        return {"type": "null"}
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("operation default must be a finite JSON value")
        return value
    if isinstance(value, (list, tuple)):
        return [_json_to_toml(item) for item in value]
    result = {str(key): _json_to_toml(item) for key, item in value.items()}
    if "type" in result:
        return {"type": "value", "value": result}
    return result


def _toml_to_json(value: object, scope: _Scope) -> Any:
    if _is_null_tag(value):
        return None
    if isinstance(value, Mapping):
        if value.get("type") == "value" and set(value) == {"type", "value"}:
            return _toml_to_json(value["value"], scope.child("value"))
        return {str(k): _toml_to_json(v, scope.child(str(k))) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_toml_to_json(item, scope.child(i)) for i, item in enumerate(value)]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise scope.error("operation default must be a finite JSON value")
        return value
    if isinstance(value, (str, bool, int)):
        return value
    raise scope.error("operation default must be a JSON-compatible TOML value")


def _param_to_table(parameter: OperationParameter) -> dict[str, Any]:
    table: dict[str, Any] = {
        "name": parameter.name,
        "contract": _type_to_table(parameter.contract),
    }
    if parameter.default_json is not None:
        table["default"] = _json_to_toml(json.loads(parameter.default_json))
    return table


def _param_from_table(value: object, scope: _Scope) -> OperationParameter:
    table = _table(value, scope)
    _reject_keys(table, ("name", "contract", "default"), scope)
    name = _nonblank(_required(table, "name", scope), scope.child("name"), "parameter name")
    contract = _type_from_table(_required(table, "contract", scope), scope.child("contract"))
    default_json = None
    if "default" in table:
        decoded = _toml_to_json(table["default"], scope.child("default"))
        default_json = json.dumps(decoded, ensure_ascii=True, allow_nan=False)
    return OperationParameter(name, contract, default_json)


def _registration_from_table(table: Mapping[str, object], count: int, scope: _Scope) -> int:
    raw = _required(table, "registration", scope)
    reg_scope = scope.child("registration")
    if type(raw) is not int:
        raise reg_scope.error("registration must be an integer")
    index = int(raw)
    if index < 0:
        raise reg_scope.error("registration must be non-negative")
    if index >= count:
        raise reg_scope.error(f"registration {index} is outside the selectors table (size {count})")
    return index


def _inventory_to_table(inventory: ExtensionInventory) -> dict[str, Any]:
    table: dict[str, Any] = {}
    if inventory.members:
        table["members"] = [
            {
                "name": member.name,
                "kind": member.kind,
                "declaration": member.declaration,
                "registration": member.registration,
            }
            for member in inventory.members
        ]
    if inventory.operations:
        operations: list[dict[str, Any]] = []
        for spec in inventory.operations:
            op_table: dict[str, Any] = {
                "name": spec.name,
                "declaration": spec.declaration,
                "registration": spec.registration,
                "result": _type_to_table(spec.result),
            }
            if spec.documentation:
                op_table["documentation"] = spec.documentation
            if spec.examples:
                op_table["examples"] = list(spec.examples)
            if spec.parameters:
                op_table["parameters"] = [_param_to_table(p) for p in spec.parameters]
            operations.append(op_table)
        table["operations"] = operations
    if inventory.selectors:
        table["selectors"] = [_selector_to_table(s) for s in inventory.selectors]
    if inventory.rules:
        rules: list[dict[str, Any]] = []
        for rule in inventory.rules:
            rule_table: dict[str, Any] = {
                "local_id": rule.local_id,
                "collection": rule.collection,
                "revision": rule.revision,
            }
            if rule.requires != "typed":
                rule_table["requires"] = rule.requires
            if rule.selector is not None:
                rule_table["selector"] = _selector_to_table(rule.selector)
            rules.append(rule_table)
        table["rules"] = rules
    if inventory.prerequisites:
        table["prerequisites"] = list(inventory.prerequisites)
    return table


def _encode_inventory_toml(inventory: ExtensionInventory) -> str:
    return encode_toml(_inventory_to_table(inventory))


def _member_from_table(
    value: object, selectors: tuple[ExtensionSelector, ...], scope: _Scope
) -> ExtensionMember:
    table = _table(value, scope)
    _reject_keys(table, ("name", "kind", "declaration", "registration"), scope)
    name = _nonblank(_required(table, "name", scope), scope.child("name"), "member name")
    kind = _text(_required(table, "kind", scope), scope.child("kind"), "member kind")
    if kind not in _MEMBER_KINDS:
        raise scope.child("kind").error(f"member kind must be one of {', '.join(_MEMBER_KINDS)}")
    declaration = _nonblank(
        _required(table, "declaration", scope), scope.child("declaration"), "member declaration"
    )
    registration = _registration_from_table(table, len(selectors), scope)
    return ExtensionMember(name, declaration, kind, registration, selectors[registration])


def _operation_from_table(
    value: object, selectors: tuple[ExtensionSelector, ...], scope: _Scope
) -> OperationSpec:
    table = _table(value, scope)
    _reject_keys(
        table,
        (
            "name",
            "declaration",
            "registration",
            "documentation",
            "examples",
            "parameters",
            "result",
        ),
        scope,
    )
    name = _nonblank(_required(table, "name", scope), scope.child("name"), "operation name")
    declaration = _nonblank(
        _required(table, "declaration", scope), scope.child("declaration"), "operation declaration"
    )
    registration = _registration_from_table(table, len(selectors), scope)
    documentation = ""
    if "documentation" in table:
        documentation = _text(table["documentation"], scope.child("documentation"), "documentation")
    examples = _optional_strings(table, "examples", scope)
    parameters: tuple[OperationParameter, ...] = ()
    if "parameters" in table:
        raw_params = _array(table["parameters"], scope.child("parameters"))
        parsed_params = [
            _param_from_table(item, scope.child("parameters").child(i))
            for i, item in enumerate(raw_params)
        ]
        seen: set[str] = set()
        for i, parameter in enumerate(parsed_params):
            if parameter.name in seen:
                raise (
                    scope.child("parameters")
                    .child(i)
                    .child("name")
                    .error(f"duplicate parameter name {parameter.name!r}")
                )
            seen.add(parameter.name)
        parameters = tuple(parsed_params)
    result = _type_from_table(_required(table, "result", scope), scope.child("result"))
    return OperationSpec(
        name,
        declaration,
        registration,
        selectors[registration],
        documentation,
        examples,
        parameters,
        result,
    )


def _rule_from_table(value: object, scope: _Scope) -> ExtensionRule:
    table = _table(value, scope)
    _reject_keys(table, ("local_id", "collection", "revision", "requires", "selector"), scope)
    texts: dict[str, str] = {}
    for key in ("local_id", "collection", "revision"):
        text = _text(_required(table, key, scope), scope.child(key), key)
        try:
            _id_component(text)
        except ValueError as exc:
            raise scope.child(key).error(str(exc)) from exc
        texts[key] = text
    requires = "typed"
    if "requires" in table:
        requires = _text(table["requires"], scope.child("requires"), "requires")
    if requires not in ("typed", "lexical"):
        raise scope.child("requires").error("rule requires must be 'typed' or 'lexical'")
    selector = None
    if "selector" in table:
        selector = _selector_from_table(table["selector"], scope.child("selector"))
    return ExtensionRule(
        texts["local_id"],
        texts["collection"],
        texts["revision"],
        cast(Literal["typed", "lexical"], requires),
        selector,
    )


def _inventory_from_table(value: object, scope: _Scope) -> ExtensionInventory:
    table = _table(value, scope)
    _reject_keys(table, ("members", "operations", "selectors", "rules", "prerequisites"), scope)
    selectors: tuple[ExtensionSelector, ...] = ()
    if "selectors" in table:
        raw_selectors = _array(table["selectors"], scope.child("selectors"))
        selectors = tuple(
            _selector_from_table(item, scope.child("selectors").child(i))
            for i, item in enumerate(raw_selectors)
        )
    members: tuple[ExtensionMember, ...] = ()
    if "members" in table:
        raw_members = _array(table["members"], scope.child("members"))
        members = tuple(
            _member_from_table(item, selectors, scope.child("members").child(i))
            for i, item in enumerate(raw_members)
        )
    operations: tuple[OperationSpec, ...] = ()
    if "operations" in table:
        raw_operations = _array(table["operations"], scope.child("operations"))
        operations = tuple(
            _operation_from_table(item, selectors, scope.child("operations").child(i))
            for i, item in enumerate(raw_operations)
        )
    rules: tuple[ExtensionRule, ...] = ()
    if "rules" in table:
        raw_rules = _array(table["rules"], scope.child("rules"))
        parsed_rules = [
            _rule_from_table(item, scope.child("rules").child(i))
            for i, item in enumerate(raw_rules)
        ]
        seen_rule_keys: list[tuple[str, ExtensionSelector | None]] = []
        for rule_index, rule in enumerate(parsed_rules):
            rule_key = (rule.local_id, rule.selector)
            if rule_key in seen_rule_keys:
                raise (
                    scope.child("rules")
                    .child(rule_index)
                    .child("local_id")
                    .error(
                        f"duplicate rule local_id {rule.local_id!r} for the same selector in collection inventory"
                    )
                )
            seen_rule_keys.append(rule_key)
        rules = tuple(parsed_rules)
    prerequisites = _optional_strings(table, "prerequisites", scope)
    for i, item in enumerate(prerequisites):
        if item not in ("typed", "lexical"):
            raise (
                scope.child("prerequisites")
                .child(i)
                .error("prerequisite must be 'typed' or 'lexical'")
            )
    return ExtensionInventory(members, operations, selectors, rules, prerequisites)


# ---------------------------------------------------------------------------
# Manifest-level namespace parser (called once per source manifest)


def parse_bindings_namespace(
    value: object, *, namespace: str, provenance: ManifestProvenance
) -> ManifestBindings:
    """Parse one ``[extensions."pyxsd.bindings.v1"]`` table without index resolution.

    ``value`` is the native TOML table of that namespace, ``namespace`` is the
    declaring manifest namespace, and ``provenance`` is its manifest evidence.
    References and cross-manifest identities are resolved later by
    :func:`build_extension_index`; field types, descriptor shapes and policy
    contracts are validated here with exact manifest pointers.
    """
    root_scope = _Scope(_NAMESPACE_PTR)
    table = _table(value, root_scope)
    _reject_keys(table, ("collections", "defaults", "selections"), root_scope)

    collections: list[_CollectionDraft] = []
    if "collections" in table:
        raw_cols = _array(table["collections"], root_scope.child("collections"))
        for i, item in enumerate(raw_cols):
            scope = root_scope.child("collections").child(i)
            col_table = _table(item, scope)
            _reject_keys(
                col_table,
                (
                    "name",
                    "revision",
                    "target",
                    "binding",
                    "supplier",
                    "implementation_revision",
                    "inventory",
                    "entry_point",
                    "requirements",
                ),
                scope,
            )
            name = _token_text(_required(col_table, "name", scope), scope.child("name"), "name")
            revision = _token_text(
                _required(col_table, "revision", scope), scope.child("revision"), "revision"
            )
            target = _nonblank(
                _required(col_table, "target", scope), scope.child("target"), "target"
            )
            binding = _text(
                _required(col_table, "binding", scope), scope.child("binding"), "binding"
            )
            if binding not in _BINDING_KEYS:
                raise scope.child("binding").error(
                    f"binding must be one of {', '.join(_BINDING_KEYS)}"
                )
            supplier = _nonblank(
                _required(col_table, "supplier", scope), scope.child("supplier"), "supplier"
            )
            impl_rev = _nonblank(
                _required(col_table, "implementation_revision", scope),
                scope.child("implementation_revision"),
                "implementation_revision",
            )
            entry_point: str | None = None
            if "entry_point" in col_table:
                entry_point = _nonblank(
                    col_table["entry_point"], scope.child("entry_point"), "entry_point"
                )
            requirements = _optional_nonblank_strings(col_table, "requirements", scope)
            inventory = _inventory_from_table(
                _required(col_table, "inventory", scope), scope.child("inventory")
            )
            collections.append(
                _CollectionDraft(
                    name,
                    revision,
                    target,
                    binding,
                    supplier,
                    impl_rev,
                    entry_point,
                    requirements,
                    inventory,
                    scope,
                )
            )

    defaults: list[_DefaultDraft] = []
    if "defaults" in table:
        raw_defaults = _array(table["defaults"], root_scope.child("defaults"))
        for i, item in enumerate(raw_defaults):
            scope = root_scope.child("defaults").child(i)
            def_table = _table(item, scope)
            _reject_keys(def_table, ("target", "keys"), scope)
            target = _nonblank(
                _required(def_table, "target", scope), scope.child("target"), "target"
            )
            keys = _nonblank_strings(
                _required(def_table, "keys", scope), scope.child("keys"), "collection key"
            )
            defaults.append(_DefaultDraft(target, keys, scope))

    selections: list[_SelectionDraft] = []
    if "selections" in table:
        raw_sels = _array(table["selections"], root_scope.child("selections"))
        for i, item in enumerate(raw_sels):
            scope = root_scope.child("selections").child(i)
            sel_table = _table(item, scope)
            _reject_keys(sel_table, ("owner", "action", "binding", "policy"), scope)
            owner = _nonblank(_required(sel_table, "owner", scope), scope.child("owner"), "owner")
            sel_action: str | None = None
            if "action" in sel_table:
                sel_action = _nonblank(sel_table["action"], scope.child("action"), "action")
            sel_binding: str | None = None
            if "binding" in sel_table:
                sel_binding = _nonblank(sel_table["binding"], scope.child("binding"), "binding")
            if sel_action is None:
                if sel_binding is None:
                    raise scope.child("action").error(
                        "selection requires exactly one of 'action' or 'binding'"
                    )
            elif sel_binding is not None:
                raise scope.child("action").error("selection cannot combine 'action' and 'binding'")
            policy = _policy_from_table(
                _required(sel_table, "policy", scope), scope.child("policy")
            )
            selections.append(_SelectionDraft(owner, sel_action, sel_binding, policy, scope))

    return ManifestBindings(
        namespace, provenance, tuple(collections), tuple(defaults), tuple(selections)
    )


def _policy_from_table(value: object, scope: _Scope) -> ExtensionPolicy:
    table = _table(value, scope)
    _reject_keys(
        table,
        (
            "operations",
            "extension_validation",
            "collections",
            "operation_ids",
            "rule_ids",
            "exclude",
        ),
        scope,
    )
    operations = "auto"
    if "operations" in table:
        operations = _text(table["operations"], scope.child("operations"), "operations")
    if operations not in ("off", "auto", "selected"):
        raise scope.child("operations").error("operations must be 'off', 'auto', or 'selected'")
    validation = "report"
    if "extension_validation" in table:
        validation = _text(
            table["extension_validation"],
            scope.child("extension_validation"),
            "extension_validation",
        )
    if validation not in ("off", "report", "enforce"):
        raise scope.child("extension_validation").error(
            "extension_validation must be 'off', 'report', or 'enforce'"
        )
    collections: Literal["defaults"] | tuple[str, ...] = "defaults"
    if "collections" in table:
        collections = _nonblank_strings(
            table["collections"], scope.child("collections"), "collection key"
        )
    operation_ids = _optional_nonblank_strings(table, "operation_ids", scope)
    rule_ids = _optional_nonblank_strings(table, "rule_ids", scope)
    exclude = _optional_nonblank_strings(table, "exclude", scope)
    try:
        return ExtensionPolicy(
            cast(Literal["off", "auto", "selected"], operations),
            cast(Literal["off", "report", "enforce"], validation),
            collections,
            operation_ids=operation_ids,
            rule_ids=rule_ids,
            exclude=exclude,
        )
    except (TypeError, ValueError) as exc:
        raise scope.error(str(exc)) from exc


# ---------------------------------------------------------------------------
# Index-time reference resolution and verification


def _resolve_ref(
    text: str,
    namespace: str,
    selected: Mapping[str, CatalogRecord],
    aliases: Mapping[str, str],
    kinds: tuple[CatalogKind, ...],
    scope: _Scope,
    label: str,
) -> CatalogId:
    try:
        ref = CatalogRef.parse(text, default_namespace=namespace)
    except CatalogIdentityError as exc:
        raise scope.error(f"invalid {label} {text!r}: {exc.message}") from exc
    if ref.kind not in kinds:
        expected = ", ".join(kind.value for kind in kinds)
        raise scope.error(f"{label} {text!r} must have kind {expected}, not {ref.kind.value}")
    if ref.revision is not None:
        cid = ref.to_id()
        if str(cid) not in selected:
            raise scope.error(f"{label} {cid} is not defined in the finished catalog")
        return cid
    alias_key = f"catalog:{ref.namespace}/{ref.kind.value}/{ref.name}"
    if alias_key not in aliases:
        raise scope.error(f"unversioned {label} {text!r} names no catalog alias {alias_key}")
    target_text = aliases[alias_key]
    if target_text not in selected:
        raise scope.error(f"{label} alias {alias_key} target {target_text} is not defined")
    return CatalogId.parse(target_text)


def _check_ownership(
    cid: CatalogId,
    namespace: str,
    provenance: ManifestProvenance,
    overrides: Mapping[str, str],
    scope: _Scope,
    label: str,
) -> None:
    if cid.namespace != namespace:
        raise scope.error(
            f"{label} {cid} belongs to namespace {cid.namespace!r}, "
            f"not declaring namespace {namespace!r}"
        )
    key = str(cid)
    if key in overrides:
        winner = overrides[key]
        if winner != provenance.source_id:
            raise scope.error(
                f"{label} {key} is overridden by {winner} and is not the effective "
                f"record of declaring source {provenance.source_id}"
            )


def _check_language(binding: str, record: CatalogRecord, scope: _Scope) -> None:
    if isinstance(record, SchemaRecord):
        allowed = _SCHEMA_BINDINGS.get(binding, ())
        if record.language not in allowed:
            raise scope.error(
                f"binding {binding!r} is not compatible with schema language {record.language!r}"
            )
    else:
        if binding not in _FORMAT_BINDINGS:
            raise scope.error(
                f"binding {binding!r} is not compatible with a schemaless format target"
            )


def _collection_key(value: object, default_namespace: str, scope: _Scope) -> str:
    text = _nonblank(value, scope, "collection key")
    base, at, revision = text.partition("@")
    if not at:
        raise scope.error(f"collection key {text!r} must include '@revision'")
    if "@" in revision:
        raise scope.error(f"collection key {text!r} must include exactly one '@'")
    namespace, colon, name = base.partition(":")
    if colon:
        ns = _token_text(namespace, scope, "collection namespace")
        local = _token_text(name, scope, "collection name")
    else:
        ns = default_namespace
        local = _token_text(namespace, scope, "collection name")
    rev = _token_text(revision, scope, "collection revision")
    return f"{ns}:{local}@{rev}"


def _draft_sort_key(item: tuple[ManifestBindings, Any]) -> tuple[str, str]:
    return item[0].provenance.source_id, item[1].scope.pointer


def build_extension_index(
    bindings: Sequence[ManifestBindings],
    *,
    selected: Mapping[str, CatalogRecord],
    aliases: Mapping[str, str],
    overrides: Mapping[str, str],
) -> ExtensionIndex:
    """Resolve manifest binding contracts against the finished catalog index.

    ``bindings`` are the parsed namespace contracts of manifests that
    recognize ``pyxsd.bindings.v1``. ``selected`` maps canonical ID strings to
    effective selected records, ``aliases`` maps alias names to canonical
    target strings, and ``overrides`` maps overridden IDs to winning source
    IDs. Returns an immutable :class:`ExtensionIndex`; no Python is imported
    from any supplier.
    """
    col_pairs = sorted(((b, d) for b in bindings for d in b.collections), key=_draft_sort_key)
    collections: dict[str, ExtensionCollection] = {}
    col_sources: dict[str, str] = {}
    for b, col_draft in col_pairs:
        key = f"{b.namespace}:{col_draft.name}@{col_draft.revision}"
        if key in collections:
            sources = sorted({col_sources[key], b.provenance.source_id})
            raise col_draft.scope.child("name").error(
                f"duplicate extension collection {key!r} in {', '.join(sources)}"
            )
        target_id = _resolve_ref(
            col_draft.target,
            b.namespace,
            selected,
            aliases,
            (CatalogKind.SCHEMA, CatalogKind.FORMAT),
            col_draft.scope.child("target"),
            "collection target",
        )
        target_record = selected[str(target_id)]
        _check_language(col_draft.binding, target_record, col_draft.scope.child("binding"))
        for i, selector in enumerate(col_draft.inventory.selectors):
            if col_draft.binding not in selector.bindings:
                raise (
                    col_draft.scope.child("inventory")
                    .child("selectors")
                    .child(i)
                    .child("kind")
                    .error(
                        f"selector {selector.kind!r} does not support collection binding {col_draft.binding!r}"
                    )
                )
        rule_origin = f"{b.namespace}:{col_draft.name}"
        normalized_rules: list[ExtensionRule] = []
        for rule_index, rule in enumerate(col_draft.inventory.rules):
            if rule.selector is not None and col_draft.binding not in rule.selector.bindings:
                raise (
                    col_draft.scope.child("inventory")
                    .child("rules")
                    .child(rule_index)
                    .child("selector")
                    .child("kind")
                    .error(
                        f"rule selector {rule.selector.kind!r} does not support "
                        f"collection binding {col_draft.binding!r}"
                    )
                )
            normalized_rules.append(
                replace(rule, collection=rule_origin, revision=col_draft.revision)
            )
        requirements = tuple(
            _resolve_ref(
                req,
                b.namespace,
                selected,
                aliases,
                (CatalogKind.REQUIREMENT,),
                col_draft.scope.child("requirements").child(i),
                "collection requirement",
            )
            for i, req in enumerate(col_draft.requirements)
        )
        collections[key] = ExtensionCollection(
            namespace=b.namespace,
            name=col_draft.name,
            revision=col_draft.revision,
            target=target_id,
            binding=col_draft.binding,
            supplier=col_draft.supplier,
            implementation_revision=col_draft.implementation_revision,
            requirements=requirements,
            inventory=replace(col_draft.inventory, rules=tuple(normalized_rules)),
            provenance=b.provenance,
            entry_point=col_draft.entry_point,
        )
        col_sources[key] = b.provenance.source_id

    def_pairs = sorted(((b, d) for b in bindings for d in b.defaults), key=_draft_sort_key)
    defaults_by_target: dict[str, CollectionDefault] = {}
    default_sources: dict[str, str] = {}
    for b, def_draft in def_pairs:
        target_id = _resolve_ref(
            def_draft.target,
            b.namespace,
            selected,
            aliases,
            (CatalogKind.SCHEMA, CatalogKind.FORMAT),
            def_draft.scope.child("target"),
            "default target",
        )
        _check_ownership(
            target_id,
            b.namespace,
            b.provenance,
            overrides,
            def_draft.scope.child("target"),
            "default target",
        )
        tid_text = str(target_id)
        if tid_text in defaults_by_target:
            raise def_draft.scope.child("target").error(
                f"ambiguous defaults for target {tid_text} declared by "
                f"{default_sources[tid_text]} and {b.provenance.source_id}"
            )
        normalized_keys: list[str] = []
        seen_keys: set[str] = set()
        for i, raw_key in enumerate(def_draft.keys):
            item_scope = def_draft.scope.child("keys").child(i)
            key = _collection_key(raw_key, b.namespace, item_scope)
            if key in seen_keys:
                raise item_scope.error(f"duplicate default collection key {key!r}")
            if key not in collections:
                raise item_scope.error(f"default names unknown collection {key!r}")
            if collections[key].target != target_id:
                raise item_scope.error(
                    f"default collection {key} targets {collections[key].target}, not {tid_text}"
                )
            seen_keys.add(key)
            normalized_keys.append(key)
        defaults_by_target[tid_text] = CollectionDefault(
            target=target_id, keys=tuple(normalized_keys), provenance=b.provenance
        )
        default_sources[tid_text] = b.provenance.source_id

    sel_pairs = sorted(((b, d) for b in bindings for d in b.selections), key=_draft_sort_key)
    selections: list[CollectionSelection] = []
    seen_selections: set[tuple[str, str, str]] = set()
    for b, sel_draft in sel_pairs:
        owner_id = _resolve_ref(
            sel_draft.owner,
            b.namespace,
            selected,
            aliases,
            (CatalogKind.PROFILE, CatalogKind.IMPLEMENTATION),
            sel_draft.scope.child("owner"),
            "selection owner",
        )
        _check_ownership(
            owner_id,
            b.namespace,
            b.provenance,
            overrides,
            sel_draft.scope.child("owner"),
            "selection owner",
        )
        policy = sel_draft.policy
        policy_keys: tuple[str, ...] | None = None
        if policy.collections != "defaults":
            normalized_cols: list[str] = []
            for i, raw_key in enumerate(policy.collections):
                item_scope = sel_draft.scope.child("policy").child("collections").child(i)
                key = _collection_key(raw_key, b.namespace, item_scope)
                if key not in collections:
                    raise item_scope.error(f"selection policy names unknown collection {key!r}")
                normalized_cols.append(key)
            try:
                policy = replace(policy, collections=tuple(normalized_cols))
            except ValueError as exc:
                raise sel_draft.scope.child("policy").child("collections").error(str(exc)) from exc
            policy_keys = tuple(normalized_cols)

        owner_record = selected[str(owner_id)]
        if isinstance(owner_record, ProfileRecord):
            _check_profile_selection(
                sel_draft,
                owner_record,
                policy_keys,
                collections,
                selected,
                aliases,
            )

        action_key = sel_draft.action if sel_draft.action is not None else ""
        binding_key = sel_draft.binding if sel_draft.binding is not None else ""
        identity = (str(owner_id), action_key, binding_key)
        if identity in seen_selections:
            field = "action" if sel_draft.action is not None else "binding"
            raise sel_draft.scope.child(field).error(
                f"duplicate extension selection for {owner_id} {identity[1] or identity[2]!r}"
            )
        seen_selections.add(identity)
        selections.append(
            CollectionSelection(
                owner=owner_id,
                action=sel_draft.action,
                binding=sel_draft.binding,
                policy=policy,
                provenance=b.provenance,
            )
        )

    selections.sort(key=_selection_index_key)
    sorted_collections = {key: collections[key] for key in sorted(collections)}
    defaults = tuple(defaults_by_target[key] for key in sorted(defaults_by_target))
    return ExtensionIndex(MappingProxyType(sorted_collections), defaults, tuple(selections))


def _selection_index_key(selection: CollectionSelection) -> tuple[str, str, str]:
    action = selection.action if selection.action is not None else ""
    binding = selection.binding if selection.binding is not None else ""
    return str(selection.owner), action, binding


def _profile_actions(actions: Sequence[ActionSpec]) -> dict[str, ActionSpec]:
    by_id: dict[str, ActionSpec] = {}
    stack: list[ActionSpec] = list(actions)
    while stack:
        action = stack.pop()
        by_id[action.id] = action
        children = action.values.get("actions")
        if isinstance(children, tuple):
            stack.extend(cast(Sequence[ActionSpec], children))
    return by_id


def _check_profile_selection(
    draft: _SelectionDraft,
    profile: ProfileRecord,
    policy_keys: tuple[str, ...] | None,
    collections: Mapping[str, ExtensionCollection],
    selected: Mapping[str, CatalogRecord],
    aliases: Mapping[str, str],
) -> None:
    actions = _profile_actions(profile.actions)
    if draft.action is not None:
        field_scope = draft.scope.child("action")
        if draft.action not in actions:
            raise field_scope.error(f"unknown action {draft.action!r} in profile {profile.id}")
        action = actions[draft.action]
    else:
        field_scope = draft.scope.child("binding")
        matched: ActionSpec | None = None
        for candidate in actions.values():
            if candidate.kind != "bind":
                continue
            if candidate.values.get("name") == draft.binding or candidate.id == draft.binding:
                matched = candidate
                break
        if matched is None:
            raise field_scope.error(f"unknown binding {draft.binding!r} in profile {profile.id}")
        action = matched

    if action.kind == "validate":
        schema_text = str(action.values["schema"])
    elif action.kind == "bind":
        from_id = str(action.values["from"])
        if from_id not in actions:
            raise field_scope.error(
                f"bind action {action.id!r} names unknown source action {from_id!r}"
            )
        source_action = actions[from_id]
        if source_action.kind != "validate":
            raise field_scope.error(
                f"bind action {action.id!r} source {from_id!r} is not a validate action"
            )
        schema_text = str(source_action.values["schema"])
    else:
        raise field_scope.error(
            f"action kind {action.kind!r} does not support extension selections"
        )

    action_target = _resolve_ref(
        schema_text,
        profile.namespace,
        selected,
        aliases,
        (CatalogKind.SCHEMA,),
        field_scope,
        "selection action schema",
    )
    if policy_keys is not None:
        for i, key in enumerate(policy_keys):
            if collections[key].target != action_target:
                raise (
                    draft.scope.child("policy")
                    .child("collections")
                    .child(i)
                    .error(
                        f"selection collection {key} target {collections[key].target} "
                        f"does not match action target {action_target}"
                    )
                )


# ---------------------------------------------------------------------------
# methods_for projection


def _in_any(needles: tuple[str, ...], haystack: tuple[str, ...]) -> bool:
    return any(needle in haystack for needle in needles)


def _rule_receiver(rule: ExtensionRule) -> str:
    if rule.selector is None:
        return "document"
    return rule.selector.receiver


def _rule_selected(rule: ExtensionRule, key: str, policy: ExtensionPolicy) -> bool:
    if policy.extension_validation == "off":
        return False
    identifiers = _member_identifiers("rule", rule.local_id, _rule_receiver(rule), key)
    return not _in_any(identifiers, policy.exclude)


def _member_kept(member: ExtensionMember, key: str, policy: ExtensionPolicy) -> bool:
    identifiers = _member_identifiers(member.kind, member.name, member.selector.receiver, key)
    return not _in_any(identifiers, policy.exclude)


def _collection_status(
    key: str, is_default: bool, has_declared_defaults: bool, policy: ExtensionPolicy
) -> tuple[bool, str, str]:
    if key in policy.exclude:
        return False, "excluded", "collection excluded by policy"
    if policy.collections == "defaults":
        if is_default or not has_declared_defaults:
            return True, "selected", "default collection"
        return False, "unselected", "collection is not a target default"
    if key in policy.collections:
        return True, "selected", "collection selected by policy"
    return False, "unselected", "collection not listed in policy collections"


def methods_for_target(
    index: ExtensionIndex,
    target: SchemaRecord | FormatRecord,
    policy: ExtensionPolicy,
) -> ExtensionInventory:
    """Project catalog claims and policy availability for *target* into an inventory."""
    target_id = target.id
    default_keys = index.defaults_for(target_id)
    default_set = set(default_keys)
    has_declared_defaults = index.has_defaults(target_id)
    candidates = [c for c in index.collections.values() if c.target == target_id]
    by_key = {c.key: c for c in candidates}

    claims: list[ExtensionClaim] = []
    selected_map: dict[str, bool] = {}
    for c in sorted(candidates, key=lambda item: item.key):
        is_default = c.key in default_set
        selected, status, reason = _collection_status(
            c.key, is_default, has_declared_defaults, policy
        )
        selected_map[c.key] = selected
        claims.append(
            ExtensionClaim(
                collection=c.key,
                target=target_id,
                binding=c.binding,
                supplier=c.supplier,
                implementation_revision=c.implementation_revision,
                default=is_default,
                selected=selected,
                status=status,
                reason=reason,
                operations_enabled=selected and policy.operations != "off",
                validation_enabled=selected and policy.extension_validation != "off",
                requirements=c.requirements,
                source_id=c.provenance.source_id,
                provenance=c.provenance,
            )
        )

    ordered: list[ExtensionCollection] = []
    if policy.collections != "defaults":
        candidate_order: Iterable[str] = policy.collections
    elif has_declared_defaults:
        candidate_order = default_keys
    else:
        candidate_order = sorted(c.key for c in candidates)
    for key in candidate_order:
        if selected_map.get(key, False):
            ordered.append(by_key[key])

    selectors: list[ExtensionSelector] = []
    members: list[ExtensionMember] = []
    operations: list[OperationSpec] = []
    rules: list[ExtensionRule] = []
    selector_collections: list[str] = []
    for collection in ordered:
        offset = len(selectors)
        selectors.extend(collection.inventory.selectors)
        selector_collections.extend([collection.key] * len(collection.inventory.selectors))
        for op in collection.inventory.operations:
            if policy.allows_operation(
                op.name, collection=collection.key, receiver=op.selector.receiver
            ):
                position = op.registration + offset
                operations.append(
                    replace(
                        op,
                        registration=position,
                        selector=selectors[position],
                        operation_id=_operation_id(collection.key, op),
                    )
                )
        for rule in collection.inventory.rules:
            if _rule_selected(rule, collection.key, policy):
                rules.append(rule)
        for member in collection.inventory.members:
            if _member_kept(member, collection.key, policy):
                position = member.registration + offset
                members.append(replace(member, registration=position, selector=selectors[position]))

    rule_tuple = tuple(rules)
    prerequisites = tuple(dict.fromkeys(rule.requires for rule in rule_tuple))
    return ExtensionInventory(
        tuple(members),
        tuple(operations),
        tuple(selectors),
        rule_tuple,
        prerequisites,
        claims=tuple(claims),
        selector_collections=tuple(selector_collections),
    )
