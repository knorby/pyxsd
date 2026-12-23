"""Resolve one formula with every implementation that names it."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import cast

from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.catalog.extension_resolution import (
    _SCHEMA_BINDING,
    ResolvedExtensions,
    _action_schema,
    _candidate_identifiers,
    _policy,
    _resolve_selection,
    _scoped_exclude,
    _workflow,
)
from pyxsd.catalog.extensions import _profile_actions
from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef
from pyxsd.catalog.overlays import ExtensionScope, ResolvedProfile
from pyxsd.catalog.records import (
    ActionSpec,
    CatalogRecord,
    FormulaRecord,
    ImplementationRecord,
    ProfileRecord,
    RequirementRecord,
    ResourceRecord,
    SchemaRecord,
    TransformRecord,
)
from pyxsd.catalog.registry import Catalog
from pyxsd.extension_policy import _OFF, _PolicyInput

__all__ = ["FormulaClosure", "ResolvedFormula", "formula_closure", "resolve_formula"]

_FormulaSelection = str | CatalogRef | CatalogId | FormulaRecord
# The one ``requires`` key that names a record, by requirement kind.
_TARGET_KEYS: Mapping[str, str] = {"bundle": "formula", "resource": "resource"}


@dataclass(frozen=True, slots=True, init=False)
class ResolvedFormula:
    """A formula with the profile, content, requirements, and implementations it names.

    ``profile`` is the formula's profile or ``None``. ``resources`` maps the
    formula's resource names to resource records in name order.
    ``requirements`` maps canonical IDs to the formula's shared requirements
    and the requirements its implementations declare directly on their modes,
    in canonical ID order. It is declared content, never a probe result.
    ``implementations`` holds every implementation that names the formula,
    sorted by canonical ID whatever the manifest order. Nothing is expanded
    into a processing plan. Obtain this value through
    :func:`resolve_formula`; direct construction raises :exc:`TypeError`.
    """

    formula: FormulaRecord
    profile: ProfileRecord | None
    resources: Mapping[str, ResourceRecord]
    requirements: Mapping[str, RequirementRecord]
    implementations: tuple[ImplementationRecord, ...]
    _nodes: Mapping[CatalogId, _Node] = field(repr=False, compare=False)
    _catalog: Catalog = field(repr=False, compare=False)

    def __init__(self) -> None:
        raise TypeError("obtain a ResolvedFormula through resolve_formula()")


def _target(catalog: Catalog, ref: CatalogRef) -> CatalogRecord:
    """Return the record a typed reference names, following an alias once.

    A reference is checked against its declared kind when its record is
    built, and an alias must share its key's kind, so the named record always
    has the kind the reference spells.
    """
    if ref.revision is None:
        return catalog.resolve(f"catalog:{ref.namespace}/{ref.kind.value}/{ref.name}")
    return catalog.get(ref)


def _formula(catalog: Catalog, ref: CatalogRef) -> FormulaRecord:
    return cast(FormulaRecord, _target(catalog, ref))


def _requirement(catalog: Catalog, ref: CatalogRef) -> RequirementRecord:
    return cast(RequirementRecord, _target(catalog, ref))


def _target_record(catalog: Catalog, requirement: RequirementRecord) -> CatalogRecord:
    """Return the formula or resource a data requirement names."""
    key = _TARGET_KEYS[requirement.kind]
    ref = CatalogRef.parse(
        cast(str, requirement.requires[key]), default_namespace=requirement.namespace
    )
    return _target(catalog, ref)


def _ports(catalog: Catalog, formula: FormulaRecord) -> tuple[CatalogId, CatalogId]:
    """Return the input and output format IDs of a formula."""
    return _target(catalog, formula.input).id, _target(catalog, formula.output).id


def _step_ports(catalog: Catalog, step: CatalogRecord) -> tuple[CatalogId, CatalogId]:
    """Return a step's ports: those of its transform, or of its formula."""
    if isinstance(step, TransformRecord):
        return _target(catalog, step.input).id, _target(catalog, step.output).id
    nested = cast(ImplementationRecord, step)
    return _ports(catalog, _formula(catalog, nested.formula))


@dataclass(frozen=True, slots=True)
class _Node:
    """One implementation and its resolved outgoing references."""

    implementation: ImplementationRecord
    formula: FormulaRecord
    steps: tuple[CatalogRecord, ...]
    mode_requirements: tuple[tuple[RequirementRecord, ...], ...]

    def nested(self) -> Iterator[tuple[int, ImplementationRecord]]:
        for index, step in enumerate(self.steps):
            if isinstance(step, ImplementationRecord):
                yield index, step


def _node(catalog: Catalog, implementation: ImplementationRecord) -> _Node:
    return _Node(
        implementation,
        _formula(catalog, implementation.formula),
        tuple(_target(catalog, ref) for ref in implementation.steps),
        tuple(
            tuple(_requirement(catalog, ref) for ref in mode.requirements)
            for mode in implementation.modes
        ),
    )


def _walk(catalog: Catalog, roots: tuple[ImplementationRecord, ...]) -> dict[CatalogId, _Node]:
    """Resolve each node once, returning children before parents."""
    finished: dict[CatalogId, _Node] = {}
    for root in roots:
        if root.id in finished:
            continue
        first = _node(catalog, root)
        stack: list[tuple[_Node, Iterator[tuple[int, ImplementationRecord]], int | None]] = [
            (first, first.nested(), None)
        ]
        active = {root.id: 0}
        while stack:
            node, edges, entry = stack[-1]
            edge = next(edges, None)
            if edge is None:
                identity = node.implementation.id
                finished[identity] = node
                del active[identity]
                stack.pop()
                continue
            index, child = edge
            if child.id in finished:
                continue
            top_step = index if entry is None else entry
            if child.id in active:
                cycle = [str(frame[0].implementation.id) for frame in stack[active[child.id] :]]
                cycle.append(str(child.id))
                raise CatalogDefinitionError(
                    f"implementation {root.id} nests a cycle: {' -> '.join(cycle)}",
                    path=("steps", top_step),
                )
            nested = _node(catalog, child)
            active[child.id] = len(stack)
            stack.append((nested, nested.nested(), top_step))
    return finished


def _check_chain(catalog: Catalog, node: _Node) -> None:
    """Require a connected chain whose ports and guarantees match its formula."""
    implementation, formula = node.implementation, node.formula
    source, target = _ports(catalog, formula)
    current = source
    for index, step in enumerate(node.steps):
        step_source, step_target = _step_ports(catalog, step)
        if step_source != current:
            carries = (
                f"formula {formula.id} declares input {source}"
                if index == 0
                else f"step {index - 1} produces {current}"
            )
            raise CatalogDefinitionError(
                f"implementation {implementation.id} step {index} takes {step_source}, "
                f"but {carries}",
                path=("steps", index),
            )
        current = step_target
    if current != target:
        raise CatalogDefinitionError(
            f"implementation {implementation.id} produces {current}, but formula "
            f"{formula.id} declares output {target}",
            path=("steps",),
        )
    missing = [name for name in formula.guarantees if name not in implementation.guarantees]
    if missing:
        raise CatalogDefinitionError(
            f"implementation {implementation.id} does not guarantee {', '.join(missing)}, "
            f"required by formula {formula.id}",
            path=("guarantees",),
        )


def _check_modes(
    node: _Node, transports: dict[str, CatalogId], requirements: dict[CatalogId, CatalogId]
) -> None:
    """Keep a parent from restating the modes or requirements of what it nests."""
    implementation = node.implementation
    for mode_index, (mode, mode_requirements) in enumerate(
        zip(implementation.modes, node.mode_requirements, strict=True)
    ):
        declared = transports.get(mode.transport)
        if declared is not None:
            raise CatalogDefinitionError(
                f"implementation {implementation.id} mode {mode.transport!r} duplicates the "
                f"transport of its nested implementation {declared}",
                path=("modes", mode_index),
            )
        for index, requirement in enumerate(mode_requirements):
            duplicated = requirements.get(requirement.id)
            if duplicated is not None:
                raise CatalogDefinitionError(
                    f"implementation {implementation.id} mode {mode.transport!r} duplicates the "
                    f"requirement {requirement.id} of its nested implementation {duplicated}",
                    path=("modes", mode_index, "requirements", index),
                )
    transports.update((mode.transport, implementation.id) for mode in implementation.modes)
    requirements.update(
        (requirement.id, implementation.id)
        for mode in node.mode_requirements
        for requirement in mode
    )


def _profile(catalog: Catalog, formula: FormulaRecord) -> ProfileRecord | None:
    if formula.profile is None:
        return None
    return cast(ProfileRecord, _target(catalog, formula.profile))


def _validate_nodes(catalog: Catalog, nodes: Mapping[CatalogId, _Node]) -> None:
    """Validate each chain using the bindings and modes already summarized by its children."""
    bindings: dict[CatalogId, dict[str, int]] = {}
    transports: dict[CatalogId, dict[str, CatalogId]] = {}
    requirements: dict[CatalogId, dict[CatalogId, CatalogId]] = {}
    supplies: dict[CatalogId, set[str]] = {}
    for identity, node in nodes.items():
        _check_chain(catalog, node)
        formula = node.formula
        if formula.id not in supplies:
            profile = _profile(catalog, formula)
            supplies[formula.id] = set(formula.required_bindings)
            if profile is not None:
                supplies[formula.id].update(profile.bindings)
        needed: dict[str, int] = {}
        for index, step in enumerate(node.steps):
            names = (
                step.required_bindings if isinstance(step, TransformRecord) else bindings[step.id]
            )
            for name in names:
                needed.setdefault(name, index)
        for name, index in needed.items():
            if name not in supplies[formula.id]:
                raise CatalogDefinitionError(
                    f"implementation {identity} step {index} requires the binding {name!r}, "
                    f"which formula {formula.id} neither requires nor supplies through its profile",
                    path=("steps", index),
                )
        bindings[identity] = needed
        nested_transports: dict[str, CatalogId] = {}
        nested_requirements: dict[CatalogId, CatalogId] = {}
        for _, child in node.nested():
            for transport, owner in transports[child.id].items():
                nested_transports.setdefault(transport, owner)
            for requirement, owner in requirements[child.id].items():
                nested_requirements.setdefault(requirement, owner)
        _check_modes(node, nested_transports, nested_requirements)
        transports[identity] = nested_transports
        requirements[identity] = nested_requirements


def _implementations(catalog: Catalog, formula: CatalogId) -> tuple[ImplementationRecord, ...]:
    """Return every implementation that names ``formula``, in canonical ID order."""
    implementations = [
        record
        for record in catalog.records.values()
        if isinstance(record, ImplementationRecord)
        and _formula(catalog, record.formula).id == formula
    ]
    return tuple(sorted(implementations, key=lambda record: str(record.id)))


def _selected(catalog: Catalog, formula: _FormulaSelection) -> FormulaRecord:
    """Return the catalog's own formula record that a selection names."""
    if isinstance(formula, FormulaRecord):
        if catalog.get(formula.id) is not formula:
            raise KeyError(str(formula.id))
        return formula
    record = catalog.resolve(formula)
    if not isinstance(record, FormulaRecord):
        raise CatalogDefinitionError(
            f"resolve_formula requires a formula record; {record.id} is a {record.id.kind.value}"
        )
    return record


def _named_resources(catalog: Catalog, formula: FormulaRecord) -> dict[str, ResourceRecord]:
    return {
        name: cast(ResourceRecord, _target(catalog, ref))
        for name, ref in sorted(formula.resources.items())
    }


def resolve_formula(catalog: Catalog, formula: _FormulaSelection) -> ResolvedFormula:
    """Resolve one formula and check every chain that claims to satisfy it.

    ``formula`` is a canonical reference as text, a :class:`CatalogRef`, a
    :class:`CatalogId`, or the catalog's own :class:`FormulaRecord`. The
    result names records only: it reads no resource, imports no provider, and
    probes no installed tool. References follow a manifest or configured
    alias once. Each implementation must form a connected chain from the
    formula's input to its output and declare every formula guarantee, and
    each binding a step needs must be one the owning formula requires or
    its profile supplies. Parent formulas must also supply bindings needed
    by their nested steps. A parent may nest another implementation by
    reference, but may not restate a transport or mode requirement at any
    depth, and nested references may not form a cycle. Data requirement
    targets must resolve. Nothing is expanded into a processing plan.

    :raises TypeError: ``catalog`` is not a :class:`Catalog` or ``formula``
        has an unsupported type.
    :raises CatalogIdentityError: ``formula`` is relative or malformed.
    :raises KeyError: ``formula`` names no catalog record, or is a copy of
        one.
    :raises CatalogDefinitionError: The selection is not a formula, or a
        chain, binding, guarantee, mode, or nested reference of the formula
        is invalid.
    """
    if not isinstance(catalog, Catalog):
        raise TypeError("catalog must be a Catalog")
    record = _selected(catalog, formula)
    profile = _profile(catalog, record)
    _ports(catalog, record)
    resources = _named_resources(catalog, record)
    implementations = _implementations(catalog, record.id)
    nodes = _walk(catalog, implementations)
    _validate_nodes(catalog, nodes)
    requirements = {
        str(item.id): item
        for item in (
            *(_requirement(catalog, ref) for ref in record.requirements),
            *(
                requirement
                for implementation in implementations
                for mode in nodes[implementation.id].mode_requirements
                for requirement in mode
            ),
        )
    }
    reached = dict(requirements)
    formulas = {record.id}
    for node in nodes.values():
        if node.formula.id not in formulas:
            formulas.add(node.formula.id)
            _named_resources(catalog, node.formula)
            for ref in node.formula.requirements:
                requirement = _requirement(catalog, ref)
                reached[str(requirement.id)] = requirement
        for mode in node.mode_requirements:
            reached.update((str(requirement.id), requirement) for requirement in mode)
    for requirement in reached.values():
        if requirement.kind in _TARGET_KEYS:
            _target_record(catalog, requirement)
    result = object.__new__(ResolvedFormula)
    object.__setattr__(result, "formula", record)
    object.__setattr__(result, "profile", profile)
    object.__setattr__(result, "resources", MappingProxyType(resources))
    object.__setattr__(result, "requirements", MappingProxyType(dict(sorted(requirements.items()))))
    object.__setattr__(result, "implementations", implementations)
    object.__setattr__(result, "_nodes", MappingProxyType(nodes))
    object.__setattr__(result, "_catalog", catalog)
    return result


def _profile_dependencies(catalog: Catalog, profile: ProfileRecord) -> Iterator[CatalogRecord]:
    yield _target(catalog, profile.source_format)
    pending = list(reversed(profile.actions))
    while pending:
        action = pending.pop()
        if action.kind == "group":
            pending.extend(reversed(cast(tuple[ActionSpec, ...], action.values["actions"])))
        elif action.kind in ("validate", "transform"):
            key = "schema" if action.kind == "validate" else "transform"
            expected = CatalogKind(key)
            ref = CatalogRef.parse(cast(str, action.values[key]), profile.namespace)
            if ref.kind is not expected:
                raise CatalogDefinitionError(
                    f"profile {profile.id} action {action.id!r} needs a {key}"
                )
            yield _target(catalog, ref)


def _transform_resources(
    catalog: Catalog, record: TransformRecord, named: Mapping[str, ResourceRecord]
) -> dict[str, ResourceRecord]:
    """Return the resources a transform's settings name, over its named inputs.

    ``named`` holds the resources an enclosing formula already pins by name.
    Only typed catalog resource references are passed to providers: the
    ``stylesheet`` setting, and any string setting that names a resource
    record. Other settings are left to the provider. Nothing is read.

    :raises CatalogDefinitionError: A resource setting names a record of
        another kind, or disagrees with a pinned input of the same name.
    """
    resources = dict(named)
    for name, value in record.settings.items():
        if not isinstance(value, str):
            continue
        # Only typed catalog resource references are passed to providers.
        if name != "stylesheet" and not (
            value.startswith("resource/")
            or (value.startswith("catalog:") and "/resource/" in value)
        ):
            continue
        ref = CatalogRef.parse(value, record.namespace)
        target = _target(catalog, ref)
        if not isinstance(target, ResourceRecord):
            raise CatalogDefinitionError(f"{record.id} setting {name!r} must name a resource")
        if name in named and named[name].id != target.id:
            raise CatalogDefinitionError(
                f"{record.id} setting {target.id} conflicts with formula input "
                f"{name!r} pinned to {named[name].id}"
            )
        resources[name] = target
    return resources


def _dependencies(
    catalog: Catalog, record: CatalogRecord, nodes: Mapping[CatalogId, _Node]
) -> Iterator[CatalogRecord]:
    if isinstance(record, FormulaRecord):
        refs = (record.input, record.output, *record.resources.values(), *record.requirements)
        if record.profile is not None:
            refs += (record.profile,)
        yield from (_target(catalog, ref) for ref in refs)
    elif isinstance(record, ImplementationRecord):
        node = nodes[record.id]
        yield node.formula
        yield from node.steps
        for mode in node.mode_requirements:
            yield from mode
    elif isinstance(record, TransformRecord):
        yield from (_target(catalog, ref) for ref in (record.input, record.output, record.provider))
        # A setting may pin a resource that no formula or requirement names.
        # The named inputs of an execution are not known here, so settings
        # only declare what they reach; execution checks them for conflicts.
        yield from _transform_resources(catalog, record, {}).values()
    elif isinstance(record, ProfileRecord):
        yield from _profile_dependencies(catalog, record)
    elif isinstance(record, SchemaRecord):
        yield _target(catalog, record.resource)
    elif isinstance(record, RequirementRecord) and record.kind in _TARGET_KEYS:
        yield _target_record(catalog, record)


@dataclass(frozen=True, slots=True)
class _Closure:
    """The records and content resources a formula selection depends on."""

    records: tuple[CatalogRecord, ...]
    resources: tuple[ResourceRecord, ...]
    steps: Mapping[str, tuple[str, ...]]
    selections: tuple[CatalogRecord, ...]
    extensions: tuple[ResolvedExtensions, ...]


def _canonical_profile(
    profile: ProfileRecord | ResolvedProfile,
) -> tuple[ProfileRecord, CatalogId | ResolvedProfile]:
    record = profile.profile if isinstance(profile, ResolvedProfile) else profile
    if isinstance(profile, ResolvedProfile) and not (
        profile.overlay_id in ("pipeline", "route") and profile.actions == record.actions
    ):
        return record, profile
    return record, record.id


def _profile_extensions(
    catalog: Catalog,
    profile: ProfileRecord | ResolvedProfile,
    extension_policy: _PolicyInput,
    path: tuple[CatalogId, ...] = (),
) -> tuple[ResolvedExtensions, ...]:
    """Resolve each validation action once, targeting workflow-wide choices by grammar."""
    record, ref = _canonical_profile(profile)
    owners = (record.id, *path)
    declared = any(catalog.extension_index.selections_for(owner) for owner in owners)
    host = catalog.settings.extension_policy
    if not declared and extension_policy is None and host is None:
        return ()

    request = extension_policy if extension_policy is not None else host
    raw = _policy(request)
    keys = () if raw.collections == "defaults" else raw.collections
    requested = {*keys, *raw.operation_ids, *raw.rule_ids}
    unmatched = requested.copy()
    selections = []
    actions = [
        action for action in _profile_actions(record.actions).values() if action.kind == "validate"
    ]
    resolved_actions = []
    for action in actions:
        target = _action_schema(catalog, record, action)
        binding = _SCHEMA_BINDING.get(target.language)
        candidates = tuple(
            collection
            for collection in catalog.extension_index.collections.values()
            if collection.target == target.id and collection.binding == binding
        )
        available = _candidate_identifiers(candidates)
        matches = requested & available
        unmatched -= matches
        resolved_actions.append((action, target, binding, candidates, available, matches))
    if unmatched:
        raise CatalogDefinitionError(
            f"extension selection has no matching validation action for {', '.join(sorted(unmatched))}"
        )
    if declared and not actions:
        raise CatalogDefinitionError(
            f"extension selection for {record.id} has no validation action"
        )
    for action, target, binding, candidates, available, matches in resolved_actions:
        scope = ExtensionScope(ref, action.id, path)
        policy = request
        declared_restrictions = False
        if requested:
            if matches:
                policy = replace(
                    raw,
                    collections=raw.collections
                    if raw.collections == "defaults"
                    else tuple(key for key in keys if key in matches),
                    operation_ids=tuple(name for name in raw.operation_ids if name in matches),
                    rule_ids=tuple(name for name in raw.rule_ids if name in matches),
                )
            elif declared and _workflow(catalog, scope)[-1]:
                policy = replace(raw, collections=(), operation_ids=(), rule_ids=())
                declared_restrictions = True
            else:
                continue
        if not declared and (policy is None or not candidates):
            continue
        # An explicit choice of defaults opts in for unconfigured actions.
        if (
            policy is not None
            and policy != "off"
            and policy.collections == "defaults"
            and (not declared or not _workflow(catalog, scope)[-1])
        ):
            defaults = catalog.extension_index.defaults_for(target.id)
            if defaults:
                policy = replace(
                    policy, collections=tuple(key for key in defaults if key in available)
                )
        if declared_restrictions:
            result = _resolve_selection(catalog, scope, policy, None, declared_restrictions=True)[0]
        else:
            result = catalog.extension_selection(scope, extension_policy=policy)
        excluded = _scoped_exclude(result.policy.exclude, candidates)
        result = replace(result, policy=replace(result.policy, exclude=excluded))
        if binding is not None and (result.collections or excluded):
            selections.append(result)
    return tuple(selections)


def _formula_extensions(
    catalog: Catalog,
    resolved: ResolvedFormula,
    root: ImplementationRecord | None,
    extension_policy: _PolicyInput,
    *,
    profile: ResolvedProfile | None = None,
) -> tuple[ResolvedExtensions, ...]:
    """Preserve a root alternative and each nested path to its effective profile."""
    if root is None:
        return (
            ()
            if resolved.profile is None
            else _profile_extensions(catalog, resolved.profile, extension_policy)
        )
    if (
        not catalog.extension_index.selections
        and extension_policy is None
        and catalog.settings.extension_policy is None
    ):
        return ()

    selections: list[ResolvedExtensions] = []
    seen: set[tuple[object, ...]] = set()
    invocations: dict[tuple[CatalogId, ...], dict[str, ResolvedExtensions]] = {}

    def add_rows(rows: tuple[ResolvedExtensions, ...]) -> None:
        for row in rows:
            scope = (row.target, row.action, row.owners, row.implementations)
            if scope not in seen:
                seen.add(scope)
                selections.append(row)

    def select(
        active: ProfileRecord | None, path: tuple[CatalogId, ...], invocation: tuple[CatalogId, ...]
    ) -> None:
        if active is None:
            if any(catalog.extension_index.selections_for(owner) for owner in path):
                raise CatalogDefinitionError(f"extension selection for {path[-1]} needs a profile")
            if profile is not None:
                add_rows(_profile_extensions(catalog, profile, extension_policy))
            elif _policy(extension_policy) != _OFF and extension_policy is not None:
                raise CatalogDefinitionError("extension selection needs a validation profile")
            return
        scoped = profile if profile is not None and profile.base_id == active.id else active
        rows = _profile_extensions(catalog, scoped, extension_policy, path)
        by_action = {cast(str, row.action): row for row in rows}
        previous = invocations.setdefault(invocation, {})
        if any(
            (row.target, row.policy, row.collections)
            != (
                previous[action].target,
                previous[action].policy,
                previous[action].collections,
            )
            for action, row in by_action.items()
            if action in previous
        ):
            raise CatalogDefinitionError(
                f"incompatible extension selections share validation actions in {active.id}"
            )
        previous.update(by_action)
        add_rows(rows)

    pending: list[
        tuple[CatalogId, tuple[CatalogId, ...], tuple[CatalogId, ...], ProfileRecord | None]
    ] = [(root.id, (), (), None)]
    while pending:
        identity, parents, invocation, active = pending.pop()
        path = (*parents, identity)
        node = resolved._nodes[identity]
        declared = _profile(catalog, node.formula)
        if declared is not None:
            if active is not None:
                select(active, parents, invocation)
            invocation = path
            active = declared
        children = tuple(child.id for _, child in node.nested())
        if not children:
            select(active, path, invocation)
        pending.extend((child, path, invocation, active) for child in reversed(children))
    return tuple(selections)


def _extension_requirements(
    catalog: Catalog, selections: tuple[ResolvedExtensions, ...]
) -> tuple[RequirementRecord, ...]:
    identities = dict.fromkeys(
        identity
        for row in selections
        for collection in row.collections
        for identity in collection.requirements
    )
    return tuple(cast(RequirementRecord, catalog.get(identity)) for identity in identities)


def _closure_extensions(
    catalog: Catalog,
    resolved: ResolvedFormula,
    scope: tuple[ImplementationRecord, ...],
    extension_policy: _PolicyInput,
) -> tuple[ResolvedExtensions, ...]:
    return tuple(
        row
        for root in scope or (None,)
        for row in _formula_extensions(catalog, resolved, root, extension_policy)
    )


def _extension_dependencies(
    catalog: Catalog, rows: tuple[ResolvedExtensions, ...]
) -> tuple[CatalogRecord, ...]:
    pending: list[CatalogRecord] = [
        *(catalog.get(identity) for row in rows for identity in (row.owners[0], row.target)),
        *_extension_requirements(catalog, rows),
    ]
    records: dict[CatalogId, CatalogRecord] = {}
    while pending:
        record = pending.pop()
        if record.id not in records:
            records[record.id] = record
            pending.extend(_dependencies(catalog, record, {}))
    return tuple(records.values())


def _closure(
    catalog: Catalog,
    resolved: ResolvedFormula,
    implementation: ImplementationRecord | None = None,
    *,
    extension_policy: _PolicyInput = None,
    extensions: tuple[ResolvedExtensions, ...] | None = None,
) -> _Closure:
    """Collect the records and content an execution of the selection depends on.

    A selected implementation makes only it and what it nests reachable;
    without one, every implementation of the formula is. Records are the
    formula's ports and profile, the in-scope implementations with their
    steps, nested formulas, and declared requirements. Follow profile
    actions and bundle requirements to their declared dependencies; a
    bundle target does not select its implementations. Resources are the
    content those records name: formula resources, data requirements,
    profile schemas, and the resources a step's transform settings pin.
    Nothing is read or probed.
    """
    selections: tuple[CatalogRecord, ...] = (
        (resolved.formula,) if implementation is None else (resolved.formula, implementation)
    )
    scope = resolved.implementations if implementation is None else (implementation,)
    if extensions is None:
        extensions = _closure_extensions(catalog, resolved, scope, extension_policy)
    pending: list[CatalogRecord] = [
        resolved.formula,
        *scope,
        *_extension_requirements(catalog, extensions),
    ]
    seen: set[CatalogId] = set()
    records: list[CatalogRecord] = []
    resources: list[ResourceRecord] = []
    steps: dict[str, tuple[str, ...]] = {}
    while pending:
        record = pending.pop()
        if record.id in seen:
            continue
        seen.add(record.id)
        pending.extend(_dependencies(catalog, record, resolved._nodes))
        if isinstance(record, ResourceRecord):
            resources.append(record)
            continue
        if isinstance(record, ImplementationRecord):
            steps[str(record.id)] = tuple(str(step.id) for step in resolved._nodes[record.id].steps)
        if record is not resolved.formula and record is not implementation:
            records.append(record)
    return _Closure(
        tuple(sorted(records, key=lambda record: str(record.id))),
        tuple(sorted(resources, key=lambda record: str(record.id))),
        MappingProxyType(steps),
        selections,
        extensions,
    )


@dataclass(frozen=True, slots=True)
class FormulaClosure:
    """The records and content resources one formula selection depends on.

    ``records`` excludes the formula itself and a selected implementation;
    ``resources`` holds every content resource record the selection reaches,
    each sorted by canonical ID. Nothing is read or probed.
    """

    records: tuple[CatalogRecord, ...]
    resources: tuple[ResourceRecord, ...]


def _selected_implementation(
    catalog: Catalog,
    resolved: ResolvedFormula,
    implementation: str | CatalogRef | CatalogId | ImplementationRecord | None,
) -> ImplementationRecord | None:
    """Resolve an implementation selection inside one resolved formula."""
    if implementation is None:
        return None
    if isinstance(implementation, ImplementationRecord):
        record = catalog.get(implementation.id)
        if record is not implementation:
            raise ValueError(f"implementation {implementation.id} is not the catalog's record")
        chosen = implementation
    elif isinstance(implementation, (str, CatalogRef, CatalogId)):
        resolved_record = catalog.resolve(implementation)
        if not isinstance(resolved_record, ImplementationRecord):
            raise ValueError(
                f"implementation selection {implementation} is not an implementation record"
            )
        chosen = resolved_record
    else:
        raise TypeError(
            "implementation must be a string, CatalogRef, CatalogId, ImplementationRecord or None"
        )
    if chosen.id not in resolved._nodes:
        raise ValueError(f"implementation {chosen.id} is outside formula {resolved.formula.id}")
    return chosen


def formula_closure(
    formula: ResolvedFormula,
    implementation: str | CatalogRef | CatalogId | ImplementationRecord | None = None,
    *,
    catalog: Catalog | None = None,
    extension_policy: _PolicyInput = None,
) -> FormulaClosure:
    """Return the declared records and content resources of a formula selection.

    Without an implementation, the closure spans every implementation of the
    formula. With one, only that implementation and what it nests are in
    scope. The optional ``catalog`` must be a :class:`Catalog`; by default
    the catalog that resolved ``formula`` is used.
    ``extension_policy`` narrows or selects the catalog extension behavior
    for each validation action. Only effective collections contribute setup
    and content dependencies.

    :raises TypeError: ``formula`` is not a :class:`ResolvedFormula`,
        ``implementation`` has an unsupported type, or no catalog is
        available.
    :raises CatalogIdentityError: ``implementation`` is relative or malformed.
    :raises KeyError: ``implementation`` names no catalog record.
    :raises ValueError: ``implementation`` is a copy of a catalog record, is
        not an implementation record, or lies outside the formula.
    """
    if not isinstance(formula, ResolvedFormula):
        raise TypeError("formula must be a ResolvedFormula")
    if catalog is None:
        catalog = getattr(formula, "_catalog", None)
    if catalog is None:
        raise TypeError("formula_closure requires a catalog; pass one or resolve the formula first")
    if not isinstance(catalog, Catalog):
        raise TypeError("catalog must be a Catalog")
    chosen = _selected_implementation(catalog, formula, implementation)
    closure = _closure(catalog, formula, chosen, extension_policy=extension_policy)
    return FormulaClosure(closure.records, closure.resources)
