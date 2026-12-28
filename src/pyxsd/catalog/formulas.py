"""Resolve one formula's goal and route-wide constraints."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from pyxsd.catalog.errors import CatalogDefinitionError, CatalogError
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
    ProfileRecord,
    ProviderRecord,
    RequirementRecord,
    ResourceRecord,
    SchemaRecord,
    TransformMode,
    TransformRecord,
)
from pyxsd.catalog.registry import Catalog, _schema_resources
from pyxsd.extension_policy import _OFF, _PolicyInput

if TYPE_CHECKING:
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.resources import VerifiedResourceStore
    from pyxsd.providers.registry import ProviderRegistry

__all__ = ["FormulaClosure", "ResolvedFormula", "formula_closure", "resolve_formula"]

_FormulaSelection = str | CatalogRef | CatalogId | FormulaRecord
# The one ``requires`` key that names a record: a bundle composes a formula.
# Content resources are never reached through a requirement.
_TARGET_KEYS: Mapping[str, str] = {"bundle": "formula"}


@dataclass(frozen=True, slots=True, init=False)
class ResolvedFormula:
    """A formula with the profile, content, and requirements it names.

    ``profile`` is the formula's profile or ``None``. ``resources`` maps the
    formula's resource names to resource records in name order.
    ``requirements`` maps canonical IDs to the formula's shared requirements
    in canonical ID order. It is declared content, never a probe result.
    Nothing is expanded into a processing plan or route. Obtain this value
    through :func:`resolve_formula`; direct construction raises
    :exc:`TypeError`.
    """

    formula: FormulaRecord
    profile: ProfileRecord | None
    resources: Mapping[str, ResourceRecord]
    requirements: Mapping[str, RequirementRecord]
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


def _requirement(catalog: Catalog, ref: CatalogRef) -> RequirementRecord:
    return cast(RequirementRecord, _target(catalog, ref))


def _target_record(catalog: Catalog, requirement: RequirementRecord) -> CatalogRecord:
    """Return the formula a bundle requirement names."""
    ref = CatalogRef.parse(
        cast(str, requirement.requires[_TARGET_KEYS[requirement.kind]]),
        default_namespace=requirement.namespace,
    )
    return _target(catalog, ref)


def _ports(catalog: Catalog, formula: FormulaRecord) -> tuple[CatalogId, CatalogId]:
    """Return the input and output format IDs of a formula."""
    return _target(catalog, formula.input).id, _target(catalog, formula.output).id


def _profile(catalog: Catalog, formula: FormulaRecord) -> ProfileRecord | None:
    if formula.profile is None:
        return None
    return cast(ProfileRecord, _target(catalog, formula.profile))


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
    """Resolve one formula's ports, profile, resources, and requirements.

    ``formula`` is a canonical reference as text, a :class:`CatalogRef`, a
    :class:`CatalogId`, or the catalog's own :class:`FormulaRecord`. The
    result names records only: it reads no resource, imports no provider, and
    probes no installed tool. References follow a manifest or configured
    alias once. Bundle requirement targets must resolve. Nothing is expanded
    into a route or processing plan.

    :raises TypeError: ``catalog`` is not a :class:`Catalog` or ``formula``
        has an unsupported type.
    :raises CatalogIdentityError: ``formula`` is relative or malformed.
    :raises KeyError: ``formula`` names no catalog record, or is a copy of
        one.
    :raises CatalogDefinitionError: The selection is not a formula, or a
        port, resource, or bundle reference of the formula is invalid.
    """
    if not isinstance(catalog, Catalog):
        raise TypeError("catalog must be a Catalog")
    record = _selected(catalog, formula)
    profile = _profile(catalog, record)
    _ports(catalog, record)
    resources = _named_resources(catalog, record)
    requirements = {
        str(item.id): item for item in (_requirement(catalog, ref) for ref in record.requirements)
    }
    for requirement in requirements.values():
        if requirement.kind in _TARGET_KEYS:
            _target_record(catalog, requirement)
    result = object.__new__(ResolvedFormula)
    object.__setattr__(result, "formula", record)
    object.__setattr__(result, "profile", profile)
    object.__setattr__(result, "resources", MappingProxyType(resources))
    object.__setattr__(result, "requirements", MappingProxyType(dict(sorted(requirements.items()))))
    object.__setattr__(result, "_catalog", catalog)
    return result


_TransformSelection = str | CatalogRef | CatalogId | TransformRecord


def _route_transform(catalog: Catalog, selection: object) -> TransformRecord:
    """Resolve one selected route transform from the catalog."""
    if isinstance(selection, TransformRecord):
        if catalog.get(selection.id) is not selection:
            raise KeyError(str(selection.id))
        return selection
    if isinstance(selection, CatalogRef):
        record = _target(catalog, selection)
    elif isinstance(selection, (str, CatalogId)):
        record = catalog.get(selection)
    else:
        raise TypeError("route transforms must be transform records, references, or canonical IDs")
    if not isinstance(record, TransformRecord):
        raise CatalogDefinitionError(
            f"route transforms must be transform records; {record.id} is a {record.id.kind.value}"
        )
    return record


def _route_guarantee_errors(
    formula: FormulaRecord, transforms: Sequence[TransformRecord]
) -> tuple[str, ...]:
    """Report missing historical facts and missing preservation declarations."""
    supplied = {name for transform in transforms for name in transform.guarantees}
    missing = sorted(set(formula.guarantees) - supplied)
    errors = []
    if missing:
        errors.append("route does not provide required formula guarantees: " + ", ".join(missing))
    required = set(formula.preserves)
    for transform in transforms:
        for name in sorted(required.difference(transform.preserves)):
            errors.append(f"transform {transform.id} does not preserve {name}")
    return tuple(errors)


def _route_transforms(
    catalog: Catalog, formula: FormulaRecord, transforms: Iterable[object]
) -> tuple[TransformRecord, ...]:
    """Resolve and validate one exact ordered route for ``formula``.

    Every transform must exist in ``catalog`` as a transform record, the
    edges must form a simple cycle-free path from the formula's input format
    to its output format in order, and the route must satisfy every formula
    guarantee and preservation requirement. Repeated transform IDs and
    revisited formats fail closed. The sequence is never rediscovered or
    widened to another route.

    :raises TypeError: ``transforms`` is a text buffer or mapping, or an item
        has an unsupported type.
    :raises KeyError: A selected transform record is absent or is a copy.
    :raises CatalogIdentityError: A reference is malformed.
    :raises CatalogDefinitionError: An edge has the wrong kind, is out of
        order, repeats a transform or format, does not connect the formula
        ports, or violates a guarantee or preservation requirement.
    """
    if isinstance(transforms, (str, bytes, bytearray, Mapping)):
        raise TypeError("transforms must be an iterable of transform selections")
    try:
        items = tuple(transforms)
    except TypeError as exc:
        raise TypeError("transforms must be an iterable of transform selections") from exc
    selected = tuple(_route_transform(catalog, item) for item in items)
    seen_transforms: set[CatalogId] = set()
    for record in selected:
        if record.id in seen_transforms:
            raise CatalogDefinitionError(f"route repeats transform {record.id}")
        seen_transforms.add(record.id)
    current, target = _ports(catalog, formula)
    visited = {current}
    for record in selected:
        input_format = _target(catalog, record.input).id
        output_format = _target(catalog, record.output).id
        if input_format != current:
            raise CatalogDefinitionError(
                f"transform {record.id} input format {input_format} does not connect to {current}"
            )
        if output_format in visited:
            raise CatalogDefinitionError(
                f"route revisits format {output_format} after transform {record.id}"
            )
        visited.add(output_format)
        current = output_format
    if selected and current != target:
        raise CatalogDefinitionError(
            f"route transforms end at {current}, not at formula output {target}"
        )
    if selected:
        errors = _route_guarantee_errors(formula, selected)
        if errors:
            raise CatalogDefinitionError("; ".join(errors))
    return selected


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


def _profile_resources(catalog: Catalog, profile: ProfileRecord) -> tuple[ResourceRecord, ...]:
    """Return the closure resources of every schema a profile validates with.

    Resources appear in profile action order and, within one schema, in the
    schema's declared closure order. Nothing is read.
    """
    resources: list[ResourceRecord] = []
    for record in _profile_dependencies(catalog, profile):
        if isinstance(record, SchemaRecord):
            resources.extend(_schema_resources(catalog, record))
    return tuple(resources)


def _transform_resources(
    catalog: Catalog, record: TransformRecord, named: Mapping[str, ResourceRecord]
) -> dict[str, ResourceRecord]:
    """Return the resources a transform declares, over its named inputs.

    ``named`` holds the resources an enclosing formula already pins by name.
    Declared ``resources`` entries are resolved first, then only typed catalog
    resource references in settings: the ``stylesheet`` setting, and any
    string setting that names a resource record. Other settings are left to
    the provider. Nothing is read. A transform resource or setting may name
    the same resource as a pinned input, but rebinding that name to another
    resource, or a setting that disagrees with a declared transform resource,
    is a definition error.

    :raises CatalogDefinitionError: A resource setting or declaration names a
        record of another kind, or two sources disagree about one name.
    """
    resources = dict(named)
    declared: dict[str, ResourceRecord] = {}
    for name, ref in record.resources.items():
        target = cast(ResourceRecord, _target(catalog, ref))
        if name in named and named[name].id != target.id:
            raise CatalogDefinitionError(
                f"{record.id} resource {target.id} conflicts with formula input "
                f"{name!r} pinned to {named[name].id}"
            )
        resources[name] = target
        declared[name] = target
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
        setting_target = _target(catalog, ref)
        if not isinstance(setting_target, ResourceRecord):
            raise CatalogDefinitionError(f"{record.id} setting {name!r} must name a resource")
        if name in named and named[name].id != setting_target.id:
            raise CatalogDefinitionError(
                f"{record.id} setting {setting_target.id} conflicts with formula input "
                f"{name!r} pinned to {named[name].id}"
            )
        pinned = declared.get(name)
        if pinned is not None and pinned.id != setting_target.id:
            raise CatalogDefinitionError(
                f"{record.id} setting {setting_target.id} conflicts with transform resource "
                f"{name!r} pinned to {pinned.id}"
            )
        resources[name] = setting_target
    return resources


def _selected_mode(record: TransformRecord, transport: str) -> TransformMode:
    for mode in record.modes:
        if mode.transport == transport:
            return mode
    raise CatalogDefinitionError(f"transform {record.id} has no {transport!r} transport mode")


def _select_mode(
    record: TransformRecord,
    available: Callable[[TransformMode], bool],
    *,
    transport: str | None = None,
) -> TransformMode:
    """Select one declared mode in declaration order.

    A requested ``transport`` selects that exact declared mode. Otherwise the
    first available declared mode is selected, falling back to the first
    declared mode when none is available.
    """
    if transport is not None:
        return _selected_mode(record, transport)
    for mode in record.modes:
        if available(mode):
            return mode
    return record.modes[0]


def _dependencies(
    catalog: Catalog, record: CatalogRecord, *, transport: str | None = None
) -> Iterator[CatalogRecord]:
    if isinstance(record, FormulaRecord):
        refs = (record.input, record.output, *record.resources.values(), *record.requirements)
        if record.profile is not None:
            refs += (record.profile,)
        yield from (_target(catalog, ref) for ref in refs)
    elif isinstance(record, TransformRecord):
        refs = (record.input, record.output, record.provider, *record.resources.values())
        yield from (_target(catalog, ref) for ref in refs)
        modes = (record.modes[0],) if transport is None else (_selected_mode(record, transport),)
        for mode in modes:
            yield from (_target(catalog, ref) for ref in mode.requirements)
        # A setting may pin a resource that no formula or requirement names.
        # The named inputs of an execution are not known here, so settings
        # only declare what they reach; execution checks them for conflicts.
        yield from _transform_resources(catalog, record, {}).values()
    elif isinstance(record, ProfileRecord):
        yield from _profile_dependencies(catalog, record)
    elif isinstance(record, SchemaRecord):
        yield from _schema_resources(catalog, record)
    elif isinstance(record, RequirementRecord) and record.kind in _TARGET_KEYS:
        yield _target_record(catalog, record)


@dataclass(frozen=True, slots=True)
class _Closure:
    """The records and content resources a formula selection depends on."""

    records: tuple[CatalogRecord, ...]
    resources: tuple[ResourceRecord, ...]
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
) -> tuple[ResolvedExtensions, ...]:
    """Resolve each validation action once, targeting workflow-wide choices by grammar."""
    record, ref = _canonical_profile(profile)
    declared = bool(catalog.extension_index.selections_for(record.id))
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
    for action, target, binding, candidates, available, matches in resolved_actions:
        scope = ExtensionScope(ref, action.id)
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
    extension_policy: _PolicyInput,
    *,
    profile: ProfileRecord | ResolvedProfile | None = None,
) -> tuple[ResolvedExtensions, ...]:
    """Resolve the formula profile's extension selections when it declares one.

    ``profile`` supplies a caller-overridden or effective profile. It replaces
    the declared profile only when both identify the same base profile; a
    formula without a declared profile borrows the caller profile, while an
    active selection without any profile is invalid.
    """
    if resolved.profile is None:
        if profile is not None:
            return _profile_extensions(catalog, profile, extension_policy)
        if extension_policy is not None and _policy(extension_policy) != _OFF:
            raise CatalogDefinitionError("extension selection needs a validation profile")
        return ()
    declared = resolved.profile
    if isinstance(profile, ResolvedProfile):
        if profile.base_id == declared.id:
            return _profile_extensions(catalog, profile, extension_policy)
    elif profile is not None and profile.id == declared.id:
        return _profile_extensions(catalog, profile, extension_policy)
    return _profile_extensions(catalog, declared, extension_policy)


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
    extension_policy: _PolicyInput,
) -> tuple[ResolvedExtensions, ...]:
    return _formula_extensions(catalog, resolved, extension_policy)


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
            pending.extend(_dependencies(catalog, record))
    return tuple(records.values())


def _collect_closure(
    catalog: Catalog,
    pending: list[CatalogRecord],
    *,
    transports: Mapping[CatalogId, str] | None,
) -> tuple[tuple[CatalogRecord, ...], tuple[ResourceRecord, ...]]:
    """Traverse records through the closure, following only selected modes."""
    seen: set[CatalogId] = set()
    records: list[CatalogRecord] = []
    resources: list[ResourceRecord] = []
    while pending:
        record = pending.pop()
        if record.id in seen:
            continue
        seen.add(record.id)
        transport = None
        if isinstance(record, TransformRecord) and transports is not None:
            transport = transports.get(record.id)
        pending.extend(_dependencies(catalog, record, transport=transport))
        if isinstance(record, ResourceRecord):
            resources.append(record)
            continue
        records.append(record)
    return (
        tuple(sorted(records, key=lambda record: str(record.id))),
        tuple(sorted(resources, key=lambda record: str(record.id))),
    )


def _closure(
    catalog: Catalog,
    resolved: ResolvedFormula,
    *,
    extension_policy: _PolicyInput = None,
    extensions: tuple[ResolvedExtensions, ...] | None = None,
    transforms: tuple[TransformRecord, ...] = (),
    transports: Mapping[CatalogId, str] | None = None,
) -> _Closure:
    """Collect the records and content a formula selection depends on.

    Records are the formula's ports and profile, its named resources, its
    declared requirements, and the selected route transforms. Follow profile
    actions and bundle requirements to their declared dependencies. Resources
    are the content those records name: formula resources, the resources of
    bundled formulas, every declared closure member of the profile schemas,
    extension dependencies, and the resources a selected transform declares or
    its settings pins. ``transports`` selects one transport mode for each
    named route-step transform; any other reached transform, such as a
    profile-action transform, uses its first declared mode. An unselected
    mode's requirements are never reached. Unselected transforms are never
    reached. Nothing is read or probed or routed.
    """
    selections: tuple[CatalogRecord, ...] = (resolved.formula,)
    if extensions is None:
        extensions = _closure_extensions(catalog, resolved, extension_policy)
    pending: list[CatalogRecord] = [
        resolved.formula,
        *transforms,
        *_extension_requirements(catalog, extensions),
    ]
    records, resources = _collect_closure(catalog, pending, transports=transports)
    return _Closure(
        tuple(record for record in records if record.id != resolved.formula.id),
        resources,
        selections,
        extensions,
    )


def _transform_closure(
    catalog: Catalog,
    transforms: Sequence[TransformRecord],
    *,
    transports: Mapping[CatalogId, str] | None = None,
) -> _Closure:
    """Collect the records and resources of an exact transform route.

    The route's transforms and every dependency of their selected transport
    mode join the closure; unselected modes are never reached. Nothing is
    read or probed.
    """
    records, resources = _collect_closure(catalog, list(transforms), transports=transports)
    return _Closure(records, resources, (), ())


def _formula_resources(
    catalog: Catalog,
    resolved: ResolvedFormula,
    extensions: tuple[ResolvedExtensions, ...] = (),
) -> dict[CatalogId, ResourceRecord]:
    """Return the content resources a formula selection needs on every route.

    The closure is the formula's named resources, every declared closure
    member of its profile's schemas, the resources reached through the
    formulas its bundle requirements name, the dependencies of ``extensions``,
    and the resources a profile transform declares. Unselected route
    transforms are not included. Nothing is read; the same records join a
    lock of the selection.
    """
    closure = _closure(catalog, resolved, extensions=extensions)
    return {record.id: record for record in closure.resources}


@dataclass(frozen=True, slots=True)
class FormulaClosure:
    """The records and content resources one formula selection depends on.

    ``records`` excludes the formula itself; ``resources`` holds every content
    resource record the selection reaches, each sorted by canonical ID.
    Nothing is read or probed.
    """

    records: tuple[CatalogRecord, ...]
    resources: tuple[ResourceRecord, ...]


def _validate_transports(value: object) -> Mapping[Any, str] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError("transports must be a mapping or None")
    return cast(Mapping[Any, str], value)


def _select_route_transports(
    catalog: Catalog,
    resolved: ResolvedFormula | None,
    selected: Sequence[TransformRecord],
    *,
    transports: object = None,
    providers: ProviderRegistry | None = None,
    policy: CatalogResourcePolicy | None = None,
    store: VerifiedResourceStore | None = None,
    trusted: bool = True,
) -> dict[CatalogId, str]:
    """Select one declared transport mode for each exact route transform.

    An explicit ``transports`` mapping must key every route transform and
    name one of its declared modes. Otherwise the first locally available
    declared mode is selected with the same requirement inspection, provider
    transport support, trusted-local restriction, and policy/store used by
    route planning and runtime preparation. Without a supplied policy or
    store, requirement inspection uses an isolated offline store.
    """
    mapped = _validate_transports(transports)
    if type(trusted) is not bool:
        raise TypeError("trusted must be a bool")
    from pyxsd.catalog.policy import CatalogResourcePolicy as _Policy
    from pyxsd.catalog.resources import VerifiedResourceStore as _Store

    if policy is not None and not isinstance(policy, _Policy):
        raise TypeError("policy must be a CatalogResourcePolicy or None")
    if store is not None and type(store) is not _Store:
        raise TypeError("store must be a VerifiedResourceStore or None")
    if providers is not None and not callable(getattr(providers, "_execution_snapshot", None)):
        raise TypeError("providers must provide _execution_snapshot")
    if mapped is not None:
        selected_by_id = {record.id: record for record in selected}
        chosen: dict[CatalogId, str] = {}
        for key, value in mapped.items():
            record = _route_transform(catalog, key)
            if record.id not in selected_by_id:
                raise ValueError(
                    f"transport selection names transform {record.id} outside the selected route"
                )
            if not isinstance(value, str):
                raise TypeError("transport values must be strings")
            _selected_mode(record, value)
            chosen[record.id] = value
        missing = sorted(str(identity) for identity in selected_by_id if identity not in chosen)
        if missing:
            raise ValueError(
                f"transports must select a mode for every route transform; missing {missing[0]}"
            )
        return chosen
    if not selected:
        return {}
    if all(len(record.modes) == 1 for record in selected):
        return {record.id: record.modes[0].transport for record in selected}
    from pyxsd.catalog.cache import ResourceCache
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.remote import RemoteResourcePolicy

    temporary: TemporaryDirectory[str] | None = None
    if policy is not None:
        if policy.catalog is not catalog:
            raise ValueError("policy.catalog is not the catalog being selected")
        effective_policy = policy
    elif store is not None:
        effective_policy = _Policy(
            catalog,
            RemoteResourcePolicy(),
            store=store,
            fetch_mode=FetchMode.OFFLINE,
        )
    else:
        temporary = TemporaryDirectory(prefix="pyxsd-route-transports-")
        effective_policy = _Policy(
            catalog,
            RemoteResourcePolicy(),
            store=_Store(ResourceCache(temporary.name)),
            fetch_mode=FetchMode.OFFLINE,
        )
    try:
        from pyxsd.pipeline._formula_setup import _RouteInspection, _select_transport

        inspection = _RouteInspection(effective_policy)
        owner = None if resolved is None else resolved.formula.id
        chosen_modes: dict[CatalogId, str] = {}
        for record in selected:
            if providers is None:
                snapshot: Any = ()
            else:
                provider = cast(ProviderRecord, _target(catalog, record.provider))
                try:
                    probe, context, adapter = providers._execution_snapshot(
                        provider, record.capability
                    )
                except CatalogError:
                    snapshot = ()
                else:
                    snapshot = ((probe, context, adapter),) if adapter is not None else ()
            transport, _failures, _needs = _select_transport(
                record,
                snapshot,
                inspection,
                owner=owner if owner is not None else record.id,
                trusted=trusted,
            )
            chosen_modes[record.id] = transport
        return chosen_modes
    finally:
        if temporary is not None:
            temporary.cleanup()


def formula_closure(
    formula: ResolvedFormula,
    *,
    catalog: Catalog | None = None,
    extension_policy: _PolicyInput = None,
    transforms: Iterable[object] = (),
    transports: Mapping[Any, str] | None = None,
) -> FormulaClosure:
    """Return the declared records and content resources of a formula selection.

    The optional ``catalog`` must be a :class:`Catalog`; by default the
    catalog that resolved ``formula`` is used. ``extension_policy`` narrows or
    selects the catalog extension behavior for each validation action. Only
    effective collections contribute setup and content dependencies.
    ``transforms`` is the exact ordered route selected for the formula; only
    its edges and their dependencies join the closure. ``transports`` selects
    one declared mode for each route transform; unmapped non-step transforms
    such as profile actions use their declared default mode.

    :raises TypeError: ``formula`` is not a :class:`ResolvedFormula`, no
        catalog is available or it is not a :class:`Catalog`,
        ``transforms`` is not an iterable of transform selections, or
        ``transports`` is not a mapping or None.
    :raises CatalogDefinitionError: The selected transform sequence does not
        connect the formula ports or violates a guarantee or preservation requirement.
    """
    if not isinstance(formula, ResolvedFormula):
        raise TypeError("formula must be a ResolvedFormula")
    mapped = _validate_transports(transports)
    if catalog is None:
        catalog = getattr(formula, "_catalog", None)
    if catalog is None:
        raise TypeError("formula_closure requires a catalog; pass one or resolve the formula first")
    if not isinstance(catalog, Catalog):
        raise TypeError("catalog must be a Catalog")
    selected = _route_transforms(catalog, formula.formula, transforms)
    selected_transports = None
    if mapped is not None:
        selected_transports = _select_route_transports(
            catalog, formula, selected, transports=mapped
        )
    closure = _closure(
        catalog,
        formula,
        extension_policy=extension_policy,
        transforms=selected,
        transports=selected_transports,
    )
    return FormulaClosure(closure.records, closure.resources)
