"""Immutable processing plan graphs and their Python builder."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from enum import StrEnum, auto
from graphlib import CycleError, TopologicalSorter
from types import MappingProxyType, NoneType
from typing import ClassVar, TypeAlias, cast

from pyxsd.pipeline.errors import PlanDefinitionError

__all__ = [
    "BindNode",
    "CapabilityFallbackNode",
    "GateNode",
    "GroupMode",
    "GroupNode",
    "ImportNode",
    "PlanBuilder",
    "PlanNode",
    "ProcessingPlan",
    "SelectNode",
    "SinkNode",
    "TransformNode",
    "ValidateNode",
]

_INPUT = "input"
_MISSING = object()


def _check_name(value: object, field: str) -> None:
    if not isinstance(value, str) or not value:
        raise TypeError(f"{field} must be a non-empty string")


def _copy_names(
    node_id: str, field: str, values: Sequence[str], *, allow_empty: bool = False
) -> tuple[str, ...]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
        raise TypeError(f"{node_id!r}: {field} must be a sequence of non-empty strings")
    names = tuple(values)
    for name in names:
        _check_name(name, f"{node_id!r}: {field} entry")
    if not allow_empty and not names:
        raise PlanDefinitionError(f"{node_id!r}: {field} cannot be empty")
    return names


class GroupMode(StrEnum):
    """How a group combines the validity of its ordered children."""

    ALL = auto()
    ANY = auto()
    FIRST_VALID = auto()


@dataclass(frozen=True, slots=True)
class _Node:
    id: str
    kind: ClassVar[str]

    def __post_init__(self) -> None:
        _check_name(self.id, "id")
        if self.id == _INPUT:
            raise PlanDefinitionError("'input' is reserved for the original document")


def _upstream(source: str) -> tuple[str, ...]:
    return () if source == _INPUT else (source,)


@dataclass(frozen=True, slots=True)
class _SourceNode(_Node):
    source: str

    def __post_init__(self) -> None:
        _Node.__post_init__(self)
        _check_name(self.source, f"{self.id!r}: source")

    @property
    def dependencies(self) -> tuple[str, ...]:
        """Upstream node IDs in execution order."""
        return _upstream(self.source)


@dataclass(frozen=True, slots=True)
class _AdapterNode(_SourceNode):
    adapter: object


@dataclass(frozen=True, slots=True)
class SelectNode(_SourceNode):
    """Select occurrences from the original or a transformed document."""

    selector: object
    kind: ClassVar[str] = "select"


@dataclass(frozen=True, slots=True)
class ImportNode(_AdapterNode):
    """Import the occurrences produced by a selection."""

    kind: ClassVar[str] = "import"


@dataclass(frozen=True, slots=True)
class ValidateNode(_AdapterNode):
    """Validate a document, occurrences, or an earlier validation's view."""

    kind: ClassVar[str] = "validate"


@dataclass(frozen=True, slots=True)
class BindNode(_AdapterNode):
    """Bind the native document or view produced by a validation."""

    kind: ClassVar[str] = "bind"


@dataclass(frozen=True, slots=True)
class TransformNode(_AdapterNode):
    """Transform a document after evaluating its gates in order."""

    gates: tuple[str, ...] = ()
    kind: ClassVar[str] = "transform"

    def __post_init__(self) -> None:
        _SourceNode.__post_init__(self)
        object.__setattr__(
            self, "gates", _copy_names(self.id, "gates", self.gates, allow_empty=True)
        )

    @property
    def dependencies(self) -> tuple[str, ...]:
        """Gate IDs followed by the source node ID, if any."""
        return self.gates + _upstream(self.source)


@dataclass(frozen=True, slots=True)
class GateNode(_Node):
    """Gate a continuation on a validation action or group."""

    action: str
    kind: ClassVar[str] = "gate"

    def __post_init__(self) -> None:
        _Node.__post_init__(self)
        _check_name(self.action, f"{self.id!r}: action")

    @property
    def dependencies(self) -> tuple[str, ...]:
        """The action or group evaluated by this gate."""
        return _upstream(self.action)


@dataclass(frozen=True, slots=True)
class GroupNode(_Node):
    """Combine validity from an ordered, non-empty sequence of owned children."""

    mode: GroupMode
    children: tuple[str, ...]
    kind: ClassVar[str] = "group"

    def __post_init__(self) -> None:
        _Node.__post_init__(self)
        if not isinstance(self.mode, GroupMode):
            raise TypeError(f"{self.id!r}: mode must be a GroupMode")
        object.__setattr__(self, "children", _copy_names(self.id, "children", self.children))

    @property
    def dependencies(self) -> tuple[str, ...]:
        """Owned children in their declared order."""
        return self.children


@dataclass(frozen=True, slots=True)
class CapabilityFallbackNode(_Node):
    """Try ordered alternatives for the declared error codes and capabilities."""

    alternatives: tuple[str, ...]
    codes: tuple[str, ...]
    capabilities: tuple[str, ...]
    kind: ClassVar[str] = "capability_fallback"

    def __post_init__(self) -> None:
        _Node.__post_init__(self)
        for name in ("alternatives", "codes", "capabilities"):
            object.__setattr__(self, name, _copy_names(self.id, name, getattr(self, name)))

    @property
    def dependencies(self) -> tuple[str, ...]:
        """Owned alternatives in their declared order."""
        return self.alternatives


@dataclass(frozen=True, slots=True)
class SinkNode(_AdapterNode):
    """Send a document or binding to a non-empty caller destination key."""

    destination: str
    kind: ClassVar[str] = "sink"

    def __post_init__(self) -> None:
        _SourceNode.__post_init__(self)
        if not isinstance(self.destination, str) or not self.destination:
            raise PlanDefinitionError(f"{self.id!r}: destination must be a non-empty string")


PlanNode: TypeAlias = (
    SelectNode
    | ImportNode
    | ValidateNode
    | BindNode
    | TransformNode
    | GateNode
    | GroupNode
    | CapabilityFallbackNode
    | SinkNode
)

# An absent upstream node represents the special "input" port.
_PORTS: dict[type[_Node], dict[str, tuple[type, ...]]] = {
    SelectNode: {"source": (NoneType, TransformNode)},
    ImportNode: {"source": (SelectNode,)},
    ValidateNode: {"source": (NoneType, TransformNode, SelectNode, ImportNode, ValidateNode)},
    BindNode: {"source": (ValidateNode,)},
    TransformNode: {"gates": (GateNode,), "source": (NoneType, TransformNode)},
    GateNode: {"action": (ValidateNode, GroupNode)},
    GroupNode: {"children": (ValidateNode, GroupNode)},
    CapabilityFallbackNode: {"alternatives": (ValidateNode, GroupNode)},
    SinkNode: {"source": (NoneType, TransformNode, BindNode)},
}


def _check_node_table(nodes: Mapping[str, PlanNode]) -> None:
    seen: set[str] = set()
    for key, node in nodes.items():
        if type(node) not in _PORTS:
            raise TypeError(f"{key!r}: expected a processing plan node")
        if node.id in seen:
            raise PlanDefinitionError(f"{node.id!r}: duplicate node ID")
        seen.add(node.id)
    for key, node in nodes.items():
        _check_name(key, "node table key")
        if key != node.id:
            raise PlanDefinitionError(f"node table key {key!r} does not match node ID {node.id!r}")


def _check_ports(
    nodes: Mapping[str, PlanNode], terminal: str, gate_targets: Mapping[str, str]
) -> None:
    if not isinstance(terminal, str):
        raise TypeError("terminal must be a string")
    if terminal not in nodes:
        raise PlanDefinitionError(f"terminal {terminal!r}: unknown node ID")

    references = []
    for node in nodes.values():
        for port, allowed in _PORTS[type(node)].items():
            value = getattr(node, port)
            for reference in (value,) if isinstance(value, str) else value:
                references.append((node.id, port, reference, allowed))
    for gate, target in gate_targets.items():
        references.append((gate, "transform", target, (TransformNode,)))

    for node_id, port, reference, _ in references:
        if reference != _INPUT and reference not in nodes:
            raise PlanDefinitionError(f"{node_id!r}: {port} references unknown node {reference!r}")
    for node_id, port, reference, allowed in references:
        if not isinstance(nodes.get(reference), allowed):
            raise PlanDefinitionError(f"{node_id!r}: {port} port cannot reference {reference!r}")


def _members_and_owners(nodes: Mapping[str, PlanNode]) -> Iterator[tuple[str, str]]:
    for node in nodes.values():
        if isinstance(node, (GroupNode, CapabilityFallbackNode)):
            for member in node.dependencies:
                yield member, node.id


def _is_inside(node_id: str, owner: str, owners: Mapping[str, str]) -> bool:
    visited: set[str] = set()
    while node_id != owner:
        if node_id in visited or node_id not in owners:
            return False
        visited.add(node_id)
        node_id = owners[node_id]
    return True


def _check_ownership(nodes: Mapping[str, PlanNode], terminal: str) -> None:
    owners: dict[str, str] = {}
    for member, group in _members_and_owners(nodes):
        previous = owners.setdefault(member, group)
        if previous != group:
            raise PlanDefinitionError(
                f"{member!r}: ambiguous group membership in {previous!r} and {group!r}"
            )
    for node in nodes.values():
        for dependency in node.dependencies:
            owner = owners.get(dependency)
            if owner is not None and not _is_inside(node.id, owner, owners):
                raise PlanDefinitionError(
                    f"{node.id!r}: references {dependency!r} outside its group {owner!r}"
                )
    if terminal in owners:
        raise PlanDefinitionError(
            f"terminal {terminal!r} is referenced outside its group {owners[terminal]!r}"
        )


def _check_cycles_and_reachability(nodes: Mapping[str, PlanNode], terminal: str) -> None:
    graph = {node.id: node.dependencies for node in nodes.values()}
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        cycle = " -> ".join(map(repr, error.args[1]))
        raise PlanDefinitionError(f"cycle in processing plan: {cycle}") from None

    pending = [terminal]
    reachable: set[str] = set()
    while pending:
        node_id = pending.pop()
        if node_id not in reachable:
            reachable.add(node_id)
            pending.extend(graph[node_id])
    unreachable = nodes.keys() - reachable
    if unreachable:
        names = ", ".join(map(repr, sorted(unreachable)))
        raise PlanDefinitionError(f"{names}: unreachable from terminal {terminal!r}")


def _component_identity(node: PlanNode, component: object) -> tuple[str, str | None]:
    adapter_id = getattr(component, "adapter_id", None)
    if not isinstance(adapter_id, str) or not adapter_id:
        raise PlanDefinitionError(f"{node.id!r}: adapter_id must be a non-empty string")
    config_digest = getattr(component, "config_digest", _MISSING)
    if config_digest is _MISSING:
        return adapter_id, None
    if not isinstance(config_digest, str):
        raise PlanDefinitionError(f"{node.id!r}: config_digest must be a string when present")
    return adapter_id, config_digest


def _plan_identity(nodes: Mapping[str, PlanNode], terminal: str) -> str:
    records = []
    for _, node in sorted(nodes.items()):
        record: dict[str, object] = {"kind": node.kind}
        for node_field in fields(node):
            name = node_field.name
            value = getattr(node, name)
            if name in ("adapter", "selector"):
                value = _component_identity(node, value)
            elif name in ("codes", "capabilities", "gates"):
                value = sorted(value)
            record[name] = value
        records.append(record)
    payload = json.dumps(
        {"nodes": records, "terminal": terminal}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True, init=False)
class ProcessingPlan:
    """A checked, immutable graph of processing nodes with one terminal.

    The node table is a read-only snapshot. The identity is a SHA-256 digest
    of the plan structure and the components' declared identities at
    construction. Adapters and selectors themselves are retained by reference.

    :raises PlanDefinitionError: The graph or a component identity is invalid.
    """

    nodes: Mapping[str, PlanNode]
    terminal: str
    identity: str = field(init=False)

    def __init__(self, nodes: Mapping[str, PlanNode], terminal: str) -> None:
        self._freeze(dict(nodes), terminal, {})

    @classmethod
    def _with_authored_gates(
        cls, nodes: dict[str, PlanNode], terminal: str, gate_targets: Mapping[str, str]
    ) -> ProcessingPlan:
        plan = cls.__new__(cls)
        plan._freeze(nodes, terminal, gate_targets)
        return plan

    def _freeze(
        self, nodes: dict[str, PlanNode], terminal: str, gate_targets: Mapping[str, str]
    ) -> None:
        _check_node_table(nodes)
        _check_ports(nodes, terminal, gate_targets)
        for gate, target in gate_targets.items():
            transform = cast(TransformNode, nodes[target])
            nodes[target] = replace(transform, gates=(*transform.gates, gate))
        _check_ownership(nodes, terminal)
        _check_cycles_and_reachability(nodes, terminal)
        object.__setattr__(self, "nodes", MappingProxyType(nodes))
        object.__setattr__(self, "terminal", terminal)
        object.__setattr__(self, "identity", _plan_identity(nodes, terminal))


def _group_matches_source(group: GroupNode, source: str, nodes: Mapping[str, PlanNode]) -> bool:
    pending = list(group.children)
    seen: set[str] = set()
    found_validation = False
    # Resolution precedes graph checks; invalid references and cycles must
    # still reach those checks.
    while pending:
        child_id = pending.pop()
        if child_id in seen:
            continue
        seen.add(child_id)
        child = nodes.get(child_id)
        if isinstance(child, GroupNode):
            pending.extend(child.children)
        elif isinstance(child, ValidateNode) and child.source == source:
            found_validation = True
        else:
            return False
    return found_validation


def _auto_actions(source: str, nodes: Mapping[str, PlanNode], owned: set[str]) -> list[str]:
    actions = []
    for node in nodes.values():
        if node.id in owned:
            continue
        if (isinstance(node, ValidateNode) and node.source == source) or (
            isinstance(node, GroupNode) and _group_matches_source(node, source, nodes)
        ):
            actions.append(node.id)
    return sorted(actions)


def _add_node(nodes: dict[str, PlanNode], node: PlanNode) -> None:
    if node.id in nodes:
        raise PlanDefinitionError(f"{node.id!r}: duplicate node ID")
    nodes[node.id] = node


class PlanBuilder:
    """Declare a plan in Python and check it before running any operation.

    Builder methods return this builder for chaining. References may point
    forward to later declarations. Duplicate authored IDs are rejected
    immediately, and each build returns a separate immutable snapshot.
    """

    def __init__(self) -> None:
        self._nodes: dict[str, PlanNode] = {}
        self._require_valid: dict[str, bool | str] = {}
        self._gate_targets: dict[str, str] = {}

    def _add(self, node: PlanNode) -> PlanBuilder:
        _add_node(self._nodes, node)
        return self

    def select(self, id: str, *, source: str, selector: object) -> PlanBuilder:
        """Select occurrences from a document with a compiled selector."""
        return self._add(SelectNode(id, source, selector))

    def import_occurrences(self, id: str, *, source: str, using: object) -> PlanBuilder:
        """Import occurrences from a selection node with the given adapter."""
        return self._add(ImportNode(id, source, using))

    def validate(self, id: str, *, using: object, source: str) -> PlanBuilder:
        """Validate the source with the given adapter."""
        return self._add(ValidateNode(id, source, using))

    def bind(self, id: str, *, using: object, source: str) -> PlanBuilder:
        """Bind a validation result with the given adapter."""
        return self._add(BindNode(id, source, using))

    def transform(
        self, id: str, *, using: object, source: str, require_valid: bool | str = True
    ) -> PlanBuilder:
        """Transform a document with the given adapter.

        ``True`` derives gates from unowned validations and groups with the
        same source. ``False`` disables derived gates. A string names one
        validation or group. Derived gates precede any explicitly authored
        gates, which are preserved in declaration order.
        """
        if require_valid is None or (isinstance(require_valid, str) and require_valid == "auto"):
            raise PlanDefinitionError(f"{id!r}: require_valid must be True, False, or a node ID")
        if isinstance(require_valid, str):
            _check_name(require_valid, f"{id!r}: require_valid")
        elif not isinstance(require_valid, bool):
            raise TypeError(f"{id!r}: require_valid must be a bool or str")
        self._add(TransformNode(id, source, using))
        self._require_valid[id] = require_valid
        return self

    def gate(self, id: str, *, action: str, transform: str) -> PlanBuilder:
        """Append an explicit validation gate to a transform."""
        _check_name(transform, f"{id!r}: transform")
        self._add(GateNode(id, action))
        self._gate_targets[id] = transform
        return self

    def all(self, id: str, *, children: Sequence[str]) -> PlanBuilder:
        """Group validations or groups, requiring all children to be valid."""
        return self._add(GroupNode(id, GroupMode.ALL, _copy_names(id, "children", children)))

    def any(self, id: str, *, children: Sequence[str]) -> PlanBuilder:
        """Group validations or groups, requiring any child to be valid."""
        return self._add(GroupNode(id, GroupMode.ANY, _copy_names(id, "children", children)))

    def first_valid(self, id: str, *, children: Sequence[str]) -> PlanBuilder:
        """Group validations or groups in the order to try them."""
        return self._add(
            GroupNode(id, GroupMode.FIRST_VALID, _copy_names(id, "children", children))
        )

    def capability_fallback(
        self,
        id: str,
        *,
        alternatives: Sequence[str],
        codes: Sequence[str],
        capabilities: Sequence[str],
    ) -> PlanBuilder:
        """Try alternatives in order for the declared codes and capabilities."""
        return self._add(
            CapabilityFallbackNode(
                id,
                _copy_names(id, "alternatives", alternatives),
                _copy_names(id, "codes", codes),
                _copy_names(id, "capabilities", capabilities),
            )
        )

    def sink(self, id: str, *, source: str, using: object, destination: str) -> PlanBuilder:
        """Deliver the source to the caller's destination key with the given adapter."""
        return self._add(SinkNode(id, source, using, destination))

    def build(self, terminal: str) -> ProcessingPlan:
        """Resolve gates and freeze a graph reachable from ``terminal``.

        :raises PlanDefinitionError: A node reference, connection, or other
            plan definition is invalid.
        """
        nodes = dict(self._nodes)
        owned = {member for member, _ in _members_and_owners(self._nodes)}
        for transform_id, policy in self._require_valid.items():
            transform = cast(TransformNode, self._nodes[transform_id])
            if isinstance(policy, str):
                actions = [policy]
            elif policy:
                actions = _auto_actions(transform.source, self._nodes, owned)
            else:
                continue
            gates = []
            for action in actions:
                gate = GateNode(f"{transform_id}.gate.{action}", action)
                _add_node(nodes, gate)
                gates.append(gate.id)
            nodes[transform_id] = replace(transform, gates=tuple(gates))
        return ProcessingPlan._with_authored_gates(nodes, terminal, self._gate_targets)
