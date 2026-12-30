"""Immutable processing plan graphs and their Python builder."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from enum import StrEnum, auto
from graphlib import CycleError, TopologicalSorter
from types import MappingProxyType, NoneType
from typing import TYPE_CHECKING, ClassVar, NamedTuple, TypeAlias, cast

from pyxsd.pipeline.errors import PlanDefinitionError

if TYPE_CHECKING:
    from pyxsd.catalog.extension_resolution import ResolvedExtensions
    from pyxsd.catalog.overlays import ResolvedProfile
    from pyxsd.catalog.registry import Catalog
    from pyxsd.extension_policy import _PolicyInput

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


def _name(value: object, field: str, error: type[Exception] = TypeError) -> str:
    if isinstance(value, str):
        # Read the base string rather than a subclass's display spelling.
        name = value if type(value) is str else str.__str__(value)
        if name:
            return name
    raise error(f"{field} must be a non-empty string")


def _name_label(value: object) -> str:
    """Format an ID for diagnostics without validating it."""
    return repr(str.__str__(value) if isinstance(value, str) else value)


def _node_id(value: str) -> str:
    node_id = _name(value, "id")
    if node_id == _INPUT:
        raise PlanDefinitionError("'input' is reserved for the original document")
    return node_id


def _copy_names(
    node_id: str, field: str, values: Sequence[str], *, allow_empty: bool = False
) -> tuple[str, ...]:
    label = f"{_name_label(node_id)}: {field}"
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
        raise TypeError(f"{label} must be a sequence of non-empty strings")
    names = tuple(_name(name, f"{label} entry") for name in values)
    if not allow_empty and not names:
        raise PlanDefinitionError(f"{label} cannot be empty")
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
        object.__setattr__(self, "id", _node_id(self.id))


def _upstream(source: str) -> tuple[str, ...]:
    return () if source == _INPUT else (source,)


@dataclass(frozen=True, slots=True)
class _SourceNode(_Node):
    source: str

    def __post_init__(self) -> None:
        _Node.__post_init__(self)
        object.__setattr__(self, "source", _name(self.source, f"{self.id!r}: source"))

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
    """Bind the native document or view produced by a validation.

    NVDL post-action plans can also record validity gates for the binding.
    """

    gates: tuple[str, ...] = field(default=(), kw_only=True, repr=False)
    kind: ClassVar[str] = "bind"

    def __post_init__(self) -> None:
        _SourceNode.__post_init__(self)
        object.__setattr__(
            self, "gates", _copy_names(self.id, "gates", self.gates, allow_empty=True)
        )

    @property
    def dependencies(self) -> tuple[str, ...]:
        """The validation source followed by any validity gate IDs."""
        return (*_upstream(self.source), *self.gates)


@dataclass(frozen=True, slots=True)
class TransformNode(_AdapterNode):
    """Transform a document with optional gates and named binding and view inputs.

    Binding and view names are their producing node IDs. Gates, bindings,
    and views are unordered inputs to the transform.
    """

    gates: tuple[str, ...] = ()
    bindings: tuple[str, ...] = ()
    views: tuple[str, ...] = ()
    kind: ClassVar[str] = "transform"

    def __post_init__(self) -> None:
        _SourceNode.__post_init__(self)
        object.__setattr__(
            self, "gates", _copy_names(self.id, "gates", self.gates, allow_empty=True)
        )
        for port in ("bindings", "views"):
            names = _copy_names(self.id, port, getattr(self, port), allow_empty=True)
            if len(names) != len(set(names)):
                raise PlanDefinitionError(f"{self.id!r}: {port} contains a duplicate node ID")
            object.__setattr__(self, port, names)

    @property
    def dependencies(self) -> tuple[str, ...]:
        """Gate, binding, and view IDs, followed by the source node ID, if any."""
        return self.gates + self.bindings + self.views + _upstream(self.source)


@dataclass(frozen=True, slots=True)
class GateNode(_Node):
    """Gate a continuation on a validation action or group."""

    action: str
    kind: ClassVar[str] = "gate"

    def __post_init__(self) -> None:
        _Node.__post_init__(self)
        object.__setattr__(self, "action", _name(self.action, f"{self.id!r}: action"))

    @property
    def dependencies(self) -> tuple[str, ...]:
        """The action or group evaluated by this gate."""
        return _upstream(self.action)


@dataclass(frozen=True, slots=True, init=False)
class GroupNode(_Node):
    """Combine validity from an ordered, non-empty sequence of owned children."""

    mode: GroupMode
    children: tuple[str, ...]
    # Owned graph dependencies that do not take part in the group's verdict.
    _post_actions: tuple[str, ...] = field(repr=False)
    kind: ClassVar[str] = "group"

    def __init__(
        self,
        id: str,
        mode: GroupMode,
        children: Sequence[str],
        *,
        _post_actions: Sequence[str] = (),
    ) -> None:
        node_id = _node_id(id)
        if not isinstance(mode, GroupMode):
            raise TypeError(f"{node_id!r}: mode must be a GroupMode")
        object.__setattr__(self, "id", node_id)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "children", _copy_names(node_id, "children", children))
        object.__setattr__(
            self,
            "_post_actions",
            _copy_names(node_id, "post-actions", _post_actions, allow_empty=True),
        )

    @property
    def dependencies(self) -> tuple[str, ...]:
        """Owned children followed by post-actions, in their declared order."""
        return self.children + self._post_actions


@dataclass(frozen=True, slots=True, init=False)
class CapabilityFallbackNode(_Node):
    """Try ordered alternatives for the declared error codes and capabilities."""

    alternatives: tuple[str, ...]
    codes: tuple[str, ...]
    capabilities: tuple[str, ...]
    kind: ClassVar[str] = "capability_fallback"

    def __init__(
        self,
        id: str,
        alternatives: Sequence[str],
        codes: Sequence[str],
        capabilities: Sequence[str],
    ) -> None:
        node_id = _node_id(id)
        object.__setattr__(self, "id", node_id)
        for name, values in (
            ("alternatives", alternatives),
            ("codes", codes),
            ("capabilities", capabilities),
        ):
            object.__setattr__(self, name, _copy_names(node_id, name, values))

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
        object.__setattr__(
            self,
            "destination",
            _name(self.destination, f"{self.id!r}: destination", PlanDefinitionError),
        )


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
    BindNode: {"source": (ValidateNode,), "gates": (GateNode,)},
    TransformNode: {
        "gates": (GateNode,),
        "bindings": (BindNode,),
        "views": (ValidateNode,),
        "source": (NoneType, TransformNode),
    },
    GateNode: {"action": (ValidateNode, GroupNode)},
    GroupNode: {
        "children": (ValidateNode, GroupNode, BindNode),
        "_post_actions": (BindNode, GateNode, TransformNode),
    },
    CapabilityFallbackNode: {"alternatives": (ValidateNode, GroupNode)},
    SinkNode: {"source": (NoneType, TransformNode, BindNode)},
}


def _normalize_node_table(nodes: Mapping[str, PlanNode]) -> dict[str, PlanNode]:
    entries = list(nodes.items())
    invalid_keys = [_name_label(key) for key, node in entries if type(node) not in _PORTS]
    if invalid_keys:
        raise TypeError(f"{min(invalid_keys)}: expected a processing plan node")

    # Check duplicate node IDs before validating or normalizing mapping keys.
    entries.sort(key=lambda entry: entry[1].id)
    seen: set[str] = set()
    for _, node in entries:
        if node.id in seen:
            raise PlanDefinitionError(f"{node.id!r}: duplicate node ID")
        seen.add(node.id)
    normalized = {}
    for raw_key, node in entries:
        key = _name(raw_key, "node table key")
        if key != node.id:
            raise PlanDefinitionError(f"node table key {key!r} does not match node ID {node.id!r}")
        normalized[key] = node
    return normalized


def _check_ports(
    nodes: Mapping[str, PlanNode], terminal: str, gate_targets: Mapping[str, str]
) -> None:
    if terminal not in nodes:
        raise PlanDefinitionError(f"terminal {terminal!r}: unknown node ID")

    references = []
    for node in nodes.values():
        for port, allowed in _PORTS[type(node)].items():
            value = getattr(node, port)
            for reference in (value,) if isinstance(value, str) else value:
                references.append((node.id, port, reference, allowed))
    for gate, target in sorted(gate_targets.items()):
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


def _check_destinations(nodes: Mapping[str, PlanNode]) -> None:
    seen: dict[str, str] = {}
    for node in nodes.values():
        if isinstance(node, SinkNode):
            previous = seen.setdefault(node.destination, node.id)
            if previous != node.id:
                raise PlanDefinitionError(
                    f"sinks {previous!r} and {node.id!r} share destination key {node.destination!r}"
                )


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


def _dependency_closure(graph: Mapping[str, tuple[str, ...]], roots: Iterable[str]) -> set[str]:
    pending = list(roots)
    reachable: set[str] = set()
    while pending:
        node_id = pending.pop()
        if node_id not in reachable:
            reachable.add(node_id)
            pending.extend(graph[node_id])
    return reachable


def _check_short_circuit_order(
    nodes: Mapping[str, PlanNode], graph: Mapping[str, tuple[str, ...]]
) -> None:
    for node in nodes.values():
        if isinstance(node, GroupNode) and node.mode is GroupMode.FIRST_VALID:
            positions = {child: index for index, child in enumerate(node.children)}
            for index, child in enumerate(node.children):
                siblings = _dependency_closure(graph, graph[child]) & positions.keys()
                for sibling in sorted(siblings, key=positions.__getitem__):
                    if positions[sibling] >= index:
                        raise PlanDefinitionError(
                            f"{child!r} depends on later sibling {sibling!r} "
                            f"in first_valid group {node.id!r}"
                        )
        elif isinstance(node, CapabilityFallbackNode):
            alternatives = set(node.alternatives)
            for alternative in node.alternatives:
                siblings = _dependency_closure(graph, graph[alternative]) & alternatives
                if siblings:
                    raise PlanDefinitionError(
                        f"{alternative!r} depends on alternative {min(siblings)!r} "
                        f"in capability fallback {node.id!r}"
                    )


def _check_graph(nodes: Mapping[str, PlanNode], terminal: str) -> None:
    graph = {node.id: node.dependencies for node in nodes.values()}
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        cycle = " -> ".join(map(repr, error.args[1]))
        raise PlanDefinitionError(f"cycle in processing plan: {cycle}") from None

    _check_short_circuit_order(nodes, graph)
    roots = [terminal, *(node.id for node in nodes.values() if isinstance(node, SinkNode))]
    unreachable = nodes.keys() - _dependency_closure(graph, roots)
    if unreachable:
        names = ", ".join(map(repr, sorted(unreachable)))
        raise PlanDefinitionError(f"{names}: unreachable from terminal {terminal!r}")


def _component_identity(node: PlanNode, component: object) -> tuple[str, str | None]:
    adapter_id = _name(
        getattr(component, "adapter_id", None), f"{node.id!r}: adapter_id", PlanDefinitionError
    )
    config_digest = getattr(component, "config_digest", None)
    if config_digest is None:
        return adapter_id, None
    if not isinstance(config_digest, str):
        raise PlanDefinitionError(f"{node.id!r}: config_digest must be a string when present")
    return adapter_id, str.__str__(config_digest)


# The digest payload is a JSON object with "nodes" and "terminal". Nodes are
# sorted by ID. Each record contains its kind and dataclass fields, with an
# adapter or selector represented by [adapter_id, config_digest] (null for an
# unconfigured component). Sort object keys, codes, capabilities, and transform inputs;
# preserve child and alternative order. Use compact, non-ASCII-escaping JSON encoded
# as UTF-8 with surrogatepass, so astral code points and surrogate spellings
# remain distinct in the bytes fed to SHA-256.
def _plan_identity(nodes: Mapping[str, PlanNode], terminal: str) -> str:
    records = []
    for node in nodes.values():
        record: dict[str, object] = {"kind": node.kind}
        for node_field in fields(node):
            name = node_field.name
            value = getattr(node, name)
            if name in ("adapter", "selector"):
                value = _component_identity(node, value)
            elif name == "_post_actions" or (name == "gates" and isinstance(node, BindNode)):
                if not value:
                    continue  # Preserve identities of plans without these declarations.
            elif name in ("gates", "bindings", "views"):
                value = sorted(set(value))
            elif name in ("codes", "capabilities"):
                value = sorted(value)
            record[name] = value
        records.append(record)
    payload = json.dumps(
        {"nodes": records, "terminal": terminal},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8", errors="surrogatepass")).hexdigest()


class _CompiledExtensionSelection(NamedTuple):
    profile: ResolvedProfile
    policy: _PolicyInput
    rows: tuple[ResolvedExtensions, ...]
    evidence: str


@dataclass(frozen=True, slots=True, init=False)
class ProcessingPlan:
    """A checked, immutable graph of processing nodes with one terminal.

    The node table is a read-only snapshot in ascending node-ID order. The
    terminal and all sinks are execution roots. The identity is a SHA-256
    digest of the plan structure, adapter kinds, and configuration digests
    at construction. It does not distinguish compiled schemas. Adapters and
    selectors themselves are retained by reference.

    Execution follows the canonical structure: dependencies run first,
    independent nodes run in ascending node-ID order, and gates are evaluated
    in ascending gate-ID order.

    :raises ~pyxsd.pipeline.errors.PlanDefinitionError: The graph or a component identity is invalid.
    """

    nodes: Mapping[str, PlanNode]
    terminal: str
    identity: str = field(init=False)
    _extension_selection: _CompiledExtensionSelection | None = field(
        init=False, repr=False, default=None, compare=False
    )

    def __init__(self, nodes: Mapping[str, PlanNode], terminal: str) -> None:
        self._freeze(_normalize_node_table(nodes), terminal, {})

    def _with_extension_selection(
        self,
        catalog: Catalog,
        profile: ResolvedProfile,
        policy: _PolicyInput,
        rows: tuple[ResolvedExtensions, ...],
    ) -> ProcessingPlan:
        from pyxsd.catalog.lock import _extension_text

        evidence = _extension_text(catalog, rows)
        return self._with_selection(
            _CompiledExtensionSelection(profile, policy, tuple(rows), evidence)
        )

    def _with_selection(self, selection: _CompiledExtensionSelection) -> ProcessingPlan:
        plan = type(self).__new__(type(self))
        object.__setattr__(plan, "nodes", self.nodes)
        object.__setattr__(plan, "terminal", self.terminal)
        object.__setattr__(plan, "_extension_selection", selection)
        identity = (
            hashlib.sha256(f"{self.identity}\n{selection.evidence}".encode()).hexdigest()
            if selection.evidence
            else self.identity
        )
        object.__setattr__(plan, "identity", identity)
        return plan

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
        if not isinstance(terminal, str):
            raise TypeError("terminal must be a string")
        terminal = str.__str__(terminal)
        nodes = dict(sorted(nodes.items()))
        _check_ports(nodes, terminal, gate_targets)
        _check_destinations(nodes)
        for gate, target in gate_targets.items():
            transform = cast(TransformNode, nodes[target])
            nodes[target] = replace(transform, gates=(*transform.gates, gate))
        _check_ownership(nodes, terminal)
        _check_graph(nodes, terminal)
        object.__setattr__(self, "nodes", MappingProxyType(nodes))
        object.__setattr__(self, "terminal", terminal)
        object.__setattr__(self, "identity", _plan_identity(nodes, terminal))
        object.__setattr__(self, "_extension_selection", None)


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
        elif isinstance(child, BindNode):
            pending.append(child.source)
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
        self,
        id: str,
        *,
        using: object,
        source: str,
        require_valid: bool | str = True,
        bindings: Sequence[str] = (),
        views: Sequence[str] = (),
    ) -> PlanBuilder:
        """Transform a document with the given adapter.

        ``True`` derives gates from unowned validations and groups with the
        same source. ``False`` disables derived gates. A string names one
        validation or group. ``bindings`` names bind nodes; ``views`` names
        ungrouped validation nodes. The executor evaluates these inputs
        before deciding the gates, so bindings remain inspectable even if
        a gate blocks the transform. An INVALID binding consumed by a
        gated transform also blocks it.
        """
        if isinstance(require_valid, str):
            require_valid = _name(require_valid, f"{_name_label(id)}: require_valid")
        elif not isinstance(require_valid, bool) and require_valid is not None:
            raise TypeError(f"{_name_label(id)}: require_valid must be a bool or str")
        if require_valid is None or require_valid == "auto":
            raise PlanDefinitionError(
                f"{_name_label(id)}: require_valid must be True, False, or a node ID"
            )
        node = TransformNode(
            id,
            source,
            using,
            bindings=_copy_names(id, "bindings", bindings, allow_empty=True),
            views=_copy_names(id, "views", views, allow_empty=True),
        )
        self._add(node)
        self._require_valid[node.id] = require_valid
        return self

    def gate(self, id: str, *, action: str, transform: str) -> PlanBuilder:
        """Append an explicit validation gate to a transform."""
        target = _name(transform, f"{_name_label(id)}: transform")
        node = GateNode(id, action)
        self._add(node)
        self._gate_targets[node.id] = target
        return self

    def all(self, id: str, *, children: Sequence[str]) -> PlanBuilder:
        """Group validations or groups, requiring all children to be valid."""
        # Builder methods check sequences first; direct constructors check IDs first.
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
        """Resolve gates and freeze a graph reachable from ``terminal`` and its sinks.

        :raises ~pyxsd.pipeline.errors.PlanDefinitionError: A node reference, connection, or other
            plan definition is invalid.
        """
        nodes = dict(self._nodes)
        owned = {member for member, _ in _members_and_owners(self._nodes)}
        for transform_id, policy in sorted(self._require_valid.items()):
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
