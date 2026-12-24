"""Resolve catalog behavior against host authorization before loading Python."""

from __future__ import annotations

import importlib.metadata
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from importlib.machinery import PathFinder
from pathlib import Path
from typing import TYPE_CHECKING, TypeAlias, cast

from pyxsd._extension_selection import ExtensionSelector
from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.catalog.extensions import (
    ExtensionCollection,
    _profile_actions,
    _rule_receiver,
    methods_for_target,
)
from pyxsd.catalog.ids import CatalogId, CatalogRef
from pyxsd.catalog.overlays import ExtensionScope, ResolvedProfile
from pyxsd.catalog.records import (
    ActionSpec,
    CatalogRecord,
    FormatRecord,
    FormulaRecord,
    ImplementationRecord,
    ManifestProvenance,
    ProfileRecord,
    ResourceRecord,
    SchemaRecord,
)
from pyxsd.catalog.resources import ResolvedResource
from pyxsd.exceptions import PyXSDError
from pyxsd.extension_policy import (
    _DEFAULT,
    _OFF,
    ExtensionPolicy,
    _constrain,
    _member_identifiers,
    _PolicyInput,
)
from pyxsd.extensions import Extensions
from pyxsd.operations import ExtensionInventory, OperationSpec, _class_dict, _mro
from pyxsd.schemaless.nodes import _declared_descriptors

if TYPE_CHECKING:
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.settings import ExtensionGrant

__all__ = ["ExtensionDecision", "ResolvedExtensions", "VerifiedGrammar"]

_GROUP = "pyxsd.bindings"
_SCHEMA_BINDING = {"xsd": "xsd", "rng": "rng", "rnc": "rng", "json-schema": "json"}
_NATIVE_BINDINGS = frozenset(("json", "toml", "yaml"))
_BINDINGS = _NATIVE_BINDINGS | {"xsd", "rng", "xml"}
_FACTORY = Callable[[], Extensions] | importlib.metadata.EntryPoint
_Target = SchemaRecord | FormatRecord
_ExtensionRef: TypeAlias = "str | CatalogId | CatalogRef | ExtensionScope | VerifiedGrammar"
_MemberIds: TypeAlias = tuple[tuple[str, ...], ...]
_OperationRefs: TypeAlias = tuple[tuple[str, OperationSpec], ...]


@dataclass(frozen=True, slots=True, init=False)
class VerifiedGrammar:
    """Identify already captured grammar bytes without reopening their source.

    *resource* is the pinned catalog resource view for *content*. The digest
    is checked at construction and the bytes are not retained. Catalog
    selection can use this evidence only when it identifies one schema.

    :raises TypeError: An input is not a resource view or bytes, respectively.
    :raises ValueError: *content* differs from the pinned digest.
    """

    resource: ResolvedResource

    def __init__(self, resource: ResolvedResource, content: bytes) -> None:
        if not isinstance(resource, ResolvedResource) or not isinstance(content, bytes):
            raise TypeError("verified grammar requires a ResolvedResource and captured bytes")
        if sha256(content).hexdigest() != resource.digest:
            raise ValueError("captured grammar does not match the resource digest")
        object.__setattr__(self, "resource", resource)


@dataclass(frozen=True, slots=True)
class _PrivateLayer:
    keys: tuple[str, ...] = ()
    operations: _OperationRefs = ()
    rules: _MemberIds = ()


def _private_layer(private: Extensions, *, describe_operations: bool) -> _PrivateLayer:
    origins = tuple(f"{name}@{revision}" for name, revision in private._origins)
    rules = tuple(rule.spec for rule in private._rules())
    keys = tuple(dict.fromkeys((*origins, *(rule.qualified_id.split("#", 1)[0] for rule in rules))))
    return _PrivateLayer(
        keys,
        tuple((origins[op.registration], op) for op in private.describe().operations)
        if describe_operations
        else (),
        tuple(
            _member_identifiers(
                "rule", rule.local_id, _rule_receiver(rule), rule.qualified_id.split("#", 1)[0]
            )
            for rule in rules
        ),
    )


@dataclass(frozen=True, slots=True)
class ExtensionDecision:
    """Report a catalog claim and its status before execution.

    ``authorized`` and ``effective`` identify suppliers admitted by the host
    checks for this selection. No status proves a factory's actual inventory
    or that a selector matches a concrete schema or document. Unselected or
    disabled suppliers are not probed. ``blocked`` distinguishes an
    unavailable selection from an unselected claim.
    """

    collection: ExtensionCollection
    selected: bool
    authorized: bool
    effective: bool
    blocked: bool
    reason: str
    remediation: str | None = None

    @property
    def advertised(self) -> bool:
        """Return whether this claim was present in a manifest."""
        return True


@dataclass(frozen=True, slots=True)
class ResolvedExtensions:
    """Immutable evidence and effective policy for one catalog selection.

    ``collections`` contains approved, effective claims in composition order;
    ``claims`` also includes inactive and blocked claims. ``inventory`` is a
    data-only projection of the effective claims. ``owners`` lists the
    profile and applicable implementation revisions in policy order;
    ``implementations`` preserves the full alternative path.
    Workflow selections identify the validating ``action`` and any
    ``overlay_sha256``. Direct selections have no owners or action. This
    value is descriptive; it cannot authorize execution in another catalog.
    """

    target: CatalogId
    binding: str | None
    policy: ExtensionPolicy
    collections: tuple[ExtensionCollection, ...]
    claims: tuple[ExtensionDecision, ...]
    inventory: ExtensionInventory
    owners: tuple[CatalogId, ...] = ()
    action: str | None = None
    overlay_sha256: str | None = None
    implementations: tuple[CatalogId, ...] = ()


def _policy(value: _PolicyInput) -> ExtensionPolicy:
    if value is None:
        return _DEFAULT
    if value == "off":
        return _OFF
    if isinstance(value, ExtensionPolicy):
        return value
    raise TypeError("extension_policy must be an ExtensionPolicy, 'off', or None")


def _verified_target(catalog: Catalog, view: ResolvedResource) -> SchemaRecord:
    matches = []
    for record in catalog.records.values():
        if isinstance(record, SchemaRecord) and _matches_resource(
            cast(ResourceRecord, catalog.resolve(record.resource)), view
        ):
            matches.append(record)
    if len(matches) != 1:
        candidates = ", ".join(str(record.id) for record in matches)
        raise CatalogDefinitionError(
            f"verified grammar identity requires one exact schema; candidates: {candidates or 'none'}. "
            "Select a versioned schema explicitly."
        )
    return matches[0]


def _matches_resource(resource: ResourceRecord, view: ResolvedResource) -> bool:
    return (
        view.record_id == resource.id
        and view.provenance == resource.provenance
        and view.source_digest == resource.sha256
        and view.archive_entry == resource.archive_entry
        and view.digest == (resource.entry_sha256 or resource.sha256)
    )


def _validation_action(
    actions: Mapping[str, ActionSpec], *, action: str | None, binding: str | None = None
) -> ActionSpec:
    if action is not None:
        matched = actions.get(action)
        if matched is None:
            raise CatalogDefinitionError(f"unknown extension action {action!r}")
    else:
        candidates = [
            item
            for item in actions.values()
            if item.kind == "bind"
            and binding is not None
            and binding in (item.id, item.values.get("name"))
        ]
        if len(candidates) != 1:
            raise CatalogDefinitionError(f"unknown or ambiguous extension binding {binding!r}")
        matched = candidates[0]
    if matched.kind == "bind":
        source = actions.get(cast(str, matched.values["from"]))
        if source is None or source.kind != "validate":
            raise CatalogDefinitionError(f"binding {matched.id!r} has no validate source")
        return source
    if matched.kind != "validate":
        raise CatalogDefinitionError(f"action {matched.id!r} does not support extension selection")
    return matched


def _action_schema(catalog: Catalog, profile: ProfileRecord, action: ActionSpec) -> SchemaRecord:
    ref = CatalogRef.parse(cast(str, action.values["schema"]), default_namespace=profile.namespace)
    return cast(SchemaRecord, catalog.resolve(ref))


def _workflow_owners(
    catalog: Catalog, profile: ProfileRecord, implementations: tuple[CatalogId, ...]
) -> tuple[CatalogRecord, ...]:
    owners: list[CatalogRecord] = [profile]
    parent: ImplementationRecord | None = None
    active_profile: CatalogId | None = None
    seen: set[CatalogId] = set()
    for identity in implementations:
        record = catalog.get(identity)
        if (
            identity in seen
            or not isinstance(record, ImplementationRecord)
            or (
                parent is not None
                and record.id not in {catalog.resolve(step).id for step in parent.steps}
            )
        ):
            raise CatalogDefinitionError(f"{identity} is outside the selected implementation path")
        seen.add(identity)
        formula = cast(FormulaRecord, catalog.resolve(record.formula))
        if formula.profile is not None:
            active_profile = catalog.resolve(formula.profile).id
            owners = [profile]
        if active_profile == profile.id:
            owners.append(record)
        parent = record
    if implementations and active_profile != profile.id:
        raise CatalogDefinitionError(f"selected implementation does not use profile {profile.id}")
    return tuple(owners)


def _workflow(
    catalog: Catalog,
    scope: ExtensionScope,
) -> tuple[SchemaRecord, str, tuple[CatalogId, ...], tuple[ExtensionPolicy, ...]]:
    profile_ref = scope.profile
    overlay = profile_ref if isinstance(profile_ref, ResolvedProfile) else None
    base = catalog.get(
        profile_ref.base_id if isinstance(profile_ref, ResolvedProfile) else profile_ref
    )
    if not isinstance(base, ProfileRecord):
        raise CatalogDefinitionError(f"{base.id} is not an extension selection profile")
    if overlay is not None and overlay.provenance != base.provenance:
        raise CatalogDefinitionError(f"overlay {overlay.overlay_id!r} has stale profile provenance")
    profile = overlay.profile if overlay is not None else base
    actions = _profile_actions(profile.actions)
    base_actions = _profile_actions(base.actions)
    action = _validation_action(
        actions, action=scope.action if scope.action in actions else None, binding=scope.action
    )
    target = _action_schema(catalog, profile, action)
    owners = _workflow_owners(catalog, base, scope.implementations)
    layers = []
    for owner in owners:
        by_action: dict[str, ExtensionPolicy] = {}
        for row in catalog.extension_index.selections_for(owner.id):
            if not _same_owner(catalog, row.provenance, owner):
                raise CatalogDefinitionError(
                    f"extension selection for {owner.id} is not from its owner"
                )
            actual = _validation_action(actions, action=row.action, binding=row.binding)
            schema = _action_schema(catalog, profile, actual)
            if overlay is not None:
                original = _validation_action(base_actions, action=row.action, binding=row.binding)
                if actual != original:
                    raise CatalogDefinitionError(
                        f"overlay changes the extension selection scope of action {original.id!r}"
                    )
            _check_collections(
                catalog, row.policy.collections, schema, _SCHEMA_BINDING.get(schema.language)
            )
            previous = by_action.setdefault(actual.id, row.policy)
            if previous != row.policy:
                raise CatalogDefinitionError(
                    f"conflicting extension policies for action {actual.id!r}"
                )
        if action.id in by_action:
            layers.append(by_action[action.id])
    return target, action.id, tuple(owner.id for owner in owners), tuple(layers)


def _same_owner(catalog: Catalog, declaration: ManifestProvenance, record: CatalogRecord) -> bool:
    """Compare source ownership; the extension index already checks namespace and overrides."""
    return (
        catalog._manifest_sources[declaration]
        == catalog._manifest_sources[cast(ManifestProvenance, record.provenance)]
    )


def _binding(
    target: _Target, candidates: Sequence[ExtensionCollection], requested: str | None
) -> str | None:
    if isinstance(target, SchemaRecord):
        native = _SCHEMA_BINDING.get(target.language)
        compatible = {native, "xml"} if native in ("xsd", "rng") else {native}
        if requested is not None and requested not in compatible:
            raise CatalogDefinitionError(
                f"binding {requested!r} is incompatible with target {target.id}"
            )
        return requested if requested is not None else native
    if requested is not None:
        if requested not in _BINDINGS - {"xsd", "rng"}:
            raise CatalogDefinitionError(
                f"binding {requested!r} is incompatible with format {target.id}"
            )
        return requested
    bindings = {collection.binding for collection in candidates}
    if len(bindings) > 1:
        raise CatalogDefinitionError(
            f"format {target.id} has multiple extension bindings; specify binding"
        )
    return next(iter(bindings), None)


def _check_collections(
    catalog: Catalog,
    keys: str | tuple[str, ...],
    target: _Target,
    binding: str | None,
    *,
    private: tuple[str, ...] = (),
) -> None:
    if keys == "defaults":
        return
    for key in keys:
        if key in private:
            continue
        collection = catalog.extension_index.collections.get(key)
        if collection is None:
            raise CatalogDefinitionError(f"unknown extension collection {key!r}")
        if collection.target != target.id or collection.binding != binding:
            raise CatalogDefinitionError(
                f"extension collection {key!r} is incompatible with target {target.id} and binding {binding!r}"
            )


def _source_reason(
    catalog: Catalog,
    collection: ExtensionCollection,
    target: _Target,
    resource: ResourceRecord | None,
) -> str | None:
    grant = catalog._extension_grants.get(collection.key)
    if grant is None:
        return "no matching host grant for the collection source"
    if grant.target != target or grant.resource != resource:
        return "effective target or grammar provenance differs from the grant"
    if grant.collection != collection:
        return "collection source, implementation, or inventory differs from the grant"
    if grant.factory is None:
        if collection.provenance not in catalog._installed_manifests:
            return "collection was not declared by an installed source"
        if not collection.entry_point or collection.supplier != collection.provenance.distribution:
            return "collection does not name an entry from its supplying distribution"
    return None


def _installed_module(point: importlib.metadata.EntryPoint) -> bool:
    """Check every Python package/module on the entry's import path before import."""
    dist = cast(importlib.metadata.Distribution, point.dist)
    # Standard installed wheels have an inventory rooted at the installation
    # directory. Editable projects can use an explicitly supplied factory.
    root = Path(str(dist.locate_file(""))).resolve()
    owned = {Path(file.locate()).resolve() for file in dist.files or ()}
    paths = None
    name = ""
    for part in point.module.split("."):
        name = f"{name}.{part}" if name else part
        loaded = sys.modules.get(name)
        spec = PathFinder.find_spec(name, paths) if loaded is None else vars(loaded).get("__spec__")
        if spec is None or spec.origin is None:
            return False
        origin = Path(spec.origin).resolve()
        if not origin.is_relative_to(root) or origin not in owned:
            return False
        paths = spec.submodule_search_locations if loaded is None else vars(loaded).get("__path__")
        if name != point.module and paths is None:
            return False
    return True


def _load_installed(point: importlib.metadata.EntryPoint) -> Callable[[], Extensions]:
    parts = point.module.split(".")
    for depth in range(len(parts)):
        if depth:
            importlib.import_module(".".join(parts[:depth]))
        # A package initializer can change its children's import path.
        if not _installed_module(point):
            raise ValueError("binding entry would import Python outside the approved installation")
    return cast(Callable[[], Extensions], point.load())


def _supplier(
    collection: ExtensionCollection,
    grant: ExtensionGrant,
    points: Iterable[importlib.metadata.EntryPoint],
) -> tuple[_FACTORY | None, str | None]:
    if grant.factory is not None:
        return grant.factory, None
    matches = [
        point for point in points if point.group == _GROUP and point.name == collection.entry_point
    ]
    if len(matches) != 1:
        return None, "missing or duplicate installed binding entry name"
    point = matches[0]
    provenance = collection.provenance
    if (
        getattr(point.dist, "name", None) != provenance.distribution
        or getattr(point.dist, "version", None) != provenance.distribution_version
        or point.value != grant.entry_point_value
    ):
        return None, "installed binding distribution, build, or entry differs from the grant"
    if not _installed_module(point):
        return None, "binding entry would import Python outside the approved installation"
    return point, None


def _rule_identifiers(collection: ExtensionCollection) -> Iterable[tuple[str, ...]]:
    return (
        _member_identifiers("rule", rule.local_id, _rule_receiver(rule), collection.key)
        for rule in collection.inventory.rules
    )


def _candidate_identifiers(candidates: Sequence[ExtensionCollection]) -> set[str]:
    identifiers = {candidate.key for candidate in candidates}
    for candidate in candidates:
        for operation in candidate.inventory.operations:
            identifiers.update(_op_identifiers(candidate.key, operation))
        for spellings in _rule_identifiers(candidate):
            identifiers.update(spellings)
    return identifiers


def _scoped_exclude(
    values: Iterable[str], candidates: Sequence[ExtensionCollection]
) -> tuple[str, ...]:
    identifiers = _candidate_identifiers(candidates)
    keys = {candidate.key for candidate in candidates}
    return tuple(
        value
        for value in values
        if value in identifiers
        or any(value.startswith(f"{key}#") for key in keys)
        or any(identifier.startswith(f"{value}#") for identifier in identifiers)
    )


def _op_identifiers(key: str, operation: OperationSpec) -> tuple[str, ...]:
    return _member_identifiers("operation", operation.name, operation.selector.receiver, key)


def _includes(
    requested: tuple[str, ...],
    identifiers: tuple[tuple[tuple[str, ...], tuple[object, ...]], ...],
    *,
    kind: str,
    exact: int,
    exclude: tuple[str, ...],
) -> tuple[str, ...]:
    included: dict[str, None] = {}
    for identifier in requested:
        matches = {
            (spellings, selector) for spellings, selector in identifiers if identifier in spellings
        }
        if len(matches) != 1:
            issue = "unknown" if not matches else "ambiguous"
            raise CatalogDefinitionError(
                f"{issue} {kind} {identifier!r}; select one collection and matching selector"
            )
        ((spellings, _),) = matches
        resolved = spellings[exact]
        if any(value in exclude for value in (*spellings, resolved.partition("#")[0])):
            raise ValueError(f"included extension {resolved!r} cannot be excluded")
        included[resolved] = None
    return tuple(included)


def _rule_includes(
    requested: tuple[str, ...],
    identifiers: tuple[tuple[str, ...], ...],
    *,
    exclude: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Resolve rule includes to one identity per logical rule and required selections.

    One logical rule (``names[1]`` = ``collection@revision#local_id``) may have
    several selector variants. Bare and receiver-specific spellings matching
    variants of one logical rule are one selection; matching distinct logical
    rule identities (for example across collections) remains ambiguous. Only
    variants matching the request contribute required receiver selections.
    """
    resolved_ids: dict[str, None] = {}
    required: dict[str, None] = {}
    for identifier in requested:
        matched = [names for names in identifiers if identifier in names]
        identities = {names[1] for names in matched}
        if not identities:
            raise CatalogDefinitionError(
                f"unknown rule {identifier!r}; select one collection and matching rule"
            )
        if len(identities) != 1:
            choices = ", ".join(sorted(identities))
            raise CatalogDefinitionError(
                f"ambiguous rule {identifier!r}; select one rule identity from {choices}"
            )
        (resolved,) = identities
        if (
            resolved in exclude
            or resolved.partition("#")[0] in exclude
            or any(value in exclude for names in matched for value in names)
        ):
            raise ValueError(f"included extension {resolved!r} cannot be excluded")
        resolved_ids[resolved] = None
        for names in matched:
            required[names[-1]] = None
    return tuple(resolved_ids), tuple(required)


def _expand(
    policy: ExtensionPolicy,
    candidates: Sequence[ExtensionCollection],
    defaults: tuple[str, ...],
    private: _PrivateLayer = _PrivateLayer(),
) -> ExtensionPolicy:
    operation_refs = (
        *((c.key, op) for c in candidates for op in c.inventory.operations),
        *private.operations,
    )
    rule_names = (
        *(ids for c in candidates for ids in _rule_identifiers(c)),
        *private.rules,
    )
    operations = _includes(
        policy.operation_ids,
        tuple(
            (_op_identifiers(key, op), _selector_key(op.selector, op.name))
            for key, op in operation_refs
        ),
        kind="published operation",
        exact=-1,
        exclude=policy.exclude,
    )
    rules, rule_selections = _rule_includes(policy.rule_ids, rule_names, exclude=policy.exclude)
    keys = defaults if policy.collections == "defaults" else policy.collections
    if policy.collections != "defaults" and set(keys).intersection(policy.exclude):
        raise ValueError("an explicitly selected collection cannot be excluded")
    keys = tuple(
        dict.fromkeys(
            (*keys, *(identifier.split("#", 1)[0] for identifier in (*operations, *rules)))
        )
    )
    return replace(
        policy,
        collections=keys,
        operation_ids=operations,
        rule_ids=rules,
        _required_operations=operations,
        _required_rule_selections=rule_selections,
    )


def _selected_policy(
    catalog: Catalog,
    target: _Target,
    binding: str | None,
    candidates: tuple[ExtensionCollection, ...],
    defaults: tuple[str, ...],
    request: ExtensionPolicy | None,
    layers: tuple[ExtensionPolicy, ...],
    *,
    workflow: bool,
    private: _PrivateLayer,
    declared_restrictions: bool = False,
) -> tuple[ExtensionPolicy, frozenset[str], frozenset[str]]:
    if workflow and not layers and request is None:
        return _OFF, frozenset(), frozenset()
    if binding is None and layers:
        raise CatalogDefinitionError(f"target {target.id} does not support extension selections")

    effective = None
    required: set[str] = set()
    named: set[str] = set()
    if workflow and not layers:
        defaults = ()
    for layer in layers:
        _check_collections(catalog, layer.collections, target, binding)
        expanded = _expand(layer, candidates, defaults)
        effective = expanded if effective is None else _constrain(expanded, effective)
        defaults = cast(tuple[str, ...], effective.collections)
        required.update(defaults)
        named.update(_named_collections(layer, expanded))
        protected_rules = (
            _enabled_rules(effective, candidates)
            if effective.extension_validation == "enforce"
            else effective._required_rule_selections
        )
        effective = replace(
            effective,
            _required_rule_selections=protected_rules,
        )

    host = catalog.settings.extension_policy
    host_scoped: ExtensionPolicy | None = None
    host_keys: tuple[str, ...] | None = None
    if host is not None:
        compatible = {candidate.key for candidate in candidates}
        if host.collections != "defaults":
            host_keys = tuple(key for key in host.collections if key in compatible)
            host_scoped = replace(host, collections=host_keys)
        else:
            host_scoped = host
        identifiers = _candidate_identifiers(candidates)
        kept_operations = tuple(value for value in host.operation_ids if value in identifiers)
        kept_rules = tuple(value for value in host.rule_ids if value in identifiers)
        kept_exclude = _scoped_exclude(host.exclude, candidates)
        if (
            kept_operations != host.operation_ids
            or kept_rules != host.rule_ids
            or kept_exclude != host.exclude
        ):
            host_scoped = replace(
                host_scoped,
                operation_ids=kept_operations,
                rule_ids=kept_rules,
                exclude=kept_exclude,
            )
    if declared_restrictions:
        assert effective is not None
        assert request is not None
        layer_collections = cast(tuple[str, ...], effective.collections)
        defaults = layer_collections
        raw = replace(
            request,
            collections=layer_collections,
            operation_ids=(),
            rule_ids=(),
        )
    else:
        raw = request if request is not None else (host_scoped or _DEFAULT)
    if request is None and effective is not None and not declared_restrictions:
        policy = effective
    else:
        _check_collections(catalog, raw.collections, target, binding, private=private.keys)
        policy = _expand(raw, candidates, defaults, private)
        named.update(_named_collections(raw, policy))
    if effective is not None:
        policy = _constrain(policy, effective)
    if host is not None:
        assert host_scoped is not None
        _check_collections(catalog, host_scoped.collections, target, binding)
        host_floor = _expand(host_scoped, candidates, defaults)
        if host.collections == "defaults":
            host_floor = replace(host_floor, collections="defaults")
        elif declared_restrictions and not host_keys:
            host_floor = replace(host_floor, collections=policy.collections)
        policy = _constrain(policy, host_floor)
    policy = replace(
        policy,
        operation_ids=tuple(dict.fromkeys((*policy.operation_ids, *policy._required_operations))),
    )
    return policy, frozenset(required | named), frozenset(named)


def _named_collections(raw: ExtensionPolicy, expanded: ExtensionPolicy) -> set[str]:
    keys = () if raw.collections == "defaults" else raw.collections
    return {
        *keys,
        *(
            identifier.split("#", 1)[0]
            for identifier in (*expanded.operation_ids, *expanded.rule_ids)
        ),
    }


def _enabled_rules(
    policy: ExtensionPolicy, candidates: Sequence[ExtensionCollection]
) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            spellings[-1]
            for collection in candidates
            if policy._allows_collection(collection.key)
            for spellings in _rule_identifiers(collection)
            if not set(spellings).intersection(policy.exclude)
        )
    )


def _collection_active(collection: ExtensionCollection, policy: ExtensionPolicy) -> bool:
    if policy.operations == "auto" and collection.inventory.members:
        return True
    if any(
        policy.allows_operation(op.name, collection=collection.key, receiver=op.selector.receiver)
        for op in collection.inventory.operations
    ):
        return True
    return policy.extension_validation != "off" and bool(_enabled_rules(policy, (collection,)))


def _selector_key(selector: ExtensionSelector, name: str) -> tuple[object, ...]:
    return selector.kind, selector.receiver, selector.arguments, name


def _operation_winners(
    layers: Iterable[tuple[str, ExtensionInventory]],
) -> dict[tuple[object, ...], tuple[str, OperationSpec] | None]:
    winners: dict[tuple[object, ...], tuple[str, OperationSpec] | None] = {}
    for key, inventory in layers:
        operations = {
            (operation.registration, operation.name): operation
            for operation in inventory.operations
        }
        for member in inventory.members:
            op = operations.get((member.registration, member.name))
            winners[_selector_key(member.selector, member.name)] = None if op is None else (key, op)
    return winners


def _required_operations(
    policy: ExtensionPolicy,
    selected: Sequence[ExtensionCollection],
) -> tuple[tuple[str, OperationSpec], ...]:
    return tuple(
        (collection.key, op)
        for collection in selected
        for op in collection.inventory.operations
        if _op_identifiers(collection.key, op)[-1] in policy.operation_ids
    )


def _check_winners(
    required: Iterable[tuple[str, OperationSpec]],
    winners: Mapping[tuple[object, ...], tuple[str, OperationSpec] | None],
    *,
    private: frozenset[str] = frozenset(),
) -> dict[str, tuple[str, ...]]:
    replacements: dict[str, list[str]] = {}
    for key, operation in required:
        identifier = _op_identifiers(key, operation)[-1]
        winner = winners.get(_selector_key(operation.selector, operation.name))
        if winner is None:
            raise CatalogDefinitionError(f"required operation {identifier!r} is hidden")
        origin, spec = winner
        if origin != key and origin not in private:
            raise CatalogDefinitionError(f"required operation {identifier!r} is hidden by {origin}")
        original_contract = tuple(
            (p.name, p.contract, p.required, p.default) for p in operation.parameters
        )
        winner_contract = tuple(
            (p.name, p.contract, p.required, p.default) for p in spec.parameters
        )
        if winner_contract != original_contract or spec.result != operation.result:
            raise CatalogDefinitionError(
                f"required operation {identifier!r} has an incompatible winner"
            )
        replacements.setdefault(identifier, []).append(_op_identifiers(origin, spec)[-1])
    return {name: tuple(winners) for name, winners in replacements.items()}


def _resolve_selection(
    catalog: Catalog,
    ref: _ExtensionRef,
    request: _PolicyInput,
    binding: str | None,
    private: _PrivateLayer = _PrivateLayer(),
    *,
    declared_restrictions: bool = False,
) -> tuple[ResolvedExtensions, dict[str, _FACTORY]]:
    owners: tuple[CatalogId, ...] = ()
    action = None
    overlay_digest = None
    layers: tuple[ExtensionPolicy, ...] = ()
    target: _Target
    if isinstance(ref, ExtensionScope):
        target, action, owners, layers = _workflow(catalog, ref)
        target, resource = catalog._extension_target(target.id)
        if isinstance(ref.profile, ResolvedProfile):
            overlay_digest = ref.profile.overlay_sha256
        if (
            binding is not None
            and isinstance(target, SchemaRecord)
            and binding != _SCHEMA_BINDING.get(target.language)
        ):
            raise CatalogDefinitionError("workflow validation requires its native binding")
    else:
        target, resource = catalog._extension_target(
            _verified_target(catalog, ref.resource).id if isinstance(ref, VerifiedGrammar) else ref
        )
    advertised = tuple(
        c for c in catalog.extension_index.collections.values() if c.target == target.id
    )
    if any(collection.key in private.keys for collection in advertised):
        raise CatalogDefinitionError(
            "private registrations cannot reuse a catalog collection identity"
        )
    binding = _binding(target, advertised, binding)
    candidates = tuple(c for c in advertised if c.binding == binding)
    defaults = next(
        (default for default in catalog.extension_index.defaults if default.target == target.id),
        None,
    )
    keys = (
        ()
        if defaults is None
        else tuple(key for key in defaults.keys if key in {c.key for c in candidates})
    )
    raw = _policy(request) if request is not None else None
    try:
        policy, required, named = _selected_policy(
            catalog,
            target,
            binding,
            candidates,
            keys,
            raw,
            layers,
            workflow=action is not None,
            private=private,
            declared_restrictions=declared_restrictions,
        )
    except ValueError as exc:
        raise CatalogDefinitionError(str(exc)) from exc

    decisions: dict[str, ExtensionDecision] = {
        c.key: ExtensionDecision(
            c,
            False,
            False,
            False,
            False,
            "binding is incompatible" if c.binding != binding else "not selected",
        )
        for c in advertised
    }
    points: tuple[importlib.metadata.EntryPoint, ...] | None = None
    factories: dict[str, _FACTORY] = {}
    effective = []
    if policy.operations != "off" or policy.extension_validation != "off":
        for key in cast(tuple[str, ...], policy.collections):
            if key in private.keys:
                continue
            collection = catalog.extension_index.collections[key]
            if key in policy.exclude:
                decisions[key] = replace(decisions[key], reason="excluded by policy")
                continue
            if not _collection_active(collection, policy):
                decisions[key] = replace(
                    decisions[key], selected=True, reason="no enabled operations or checks"
                )
                continue
            reason = _source_reason(catalog, collection, target, resource)
            if (
                reason is None
                and defaults is not None
                and key in keys
                and key not in named
                and not _same_owner(catalog, defaults.provenance, target)
            ):
                reason = "default declaration is not from the target owner"
            if reason is None:
                grant = catalog._extension_grants[key]
                if grant.factory is None and points is None:
                    points = tuple(importlib.metadata.entry_points(group=_GROUP))
                factory, reason = _supplier(collection, grant, points or ())
                if factory is not None:
                    factories[key] = factory
                    effective.append(collection)
            if reason is not None:
                remediation = "Verify the target and supplier, then configure an exact host grant."
                if key in required or (
                    policy.extension_validation == "enforce"
                    and _enabled_rules(policy, (collection,))
                ):
                    raise CatalogDefinitionError(
                        f"extension {key!r} blocked: {reason}. {remediation}"
                    )
                decisions[key] = ExtensionDecision(
                    collection, True, False, False, True, reason, remediation
                )
            else:
                decisions[key] = ExtensionDecision(
                    collection, True, True, True, False, "authorized"
                )
    else:
        decisions = {
            key: replace(decision, reason="extensions disabled by policy")
            for key, decision in decisions.items()
        }
    resolved_keys = tuple(
        key
        for key in cast(tuple[str, ...], policy.collections)
        if key in factories or key in private.keys
    )
    protected_rules = policy._required_rule_selections
    if policy.extension_validation == "enforce":
        protected_rules = tuple(
            dict.fromkeys((*protected_rules, *_enabled_rules(policy, effective)))
        )
    resolved_policy = replace(
        policy, collections=resolved_keys, _required_rule_selections=protected_rules
    )
    expected = _required_operations(resolved_policy, effective)
    winners = _operation_winners((c.key, c.inventory) for c in effective)
    _check_winners(expected, winners)
    inventory = methods_for_target(catalog.extension_index, target, resolved_policy)
    offsets: dict[str, int] = {}
    offset = 0
    for collection in effective:
        offsets[collection.key] = offset
        offset += len(collection.inventory.selectors)
    inventory = replace(
        inventory,
        operations=tuple(
            op
            for op in inventory.operations
            if (winner := winners.get(_selector_key(op.selector, op.name))) is not None
            and offsets[winner[0]] + winner[1].registration == op.registration
        ),
    )
    return ResolvedExtensions(
        target=target.id,
        binding=binding,
        policy=resolved_policy,
        collections=tuple(effective),
        claims=tuple(decisions.values()),
        inventory=inventory,
        owners=owners,
        action=action,
        overlay_sha256=overlay_digest,
        implementations=tuple(ref.implementations) if isinstance(ref, ExtensionScope) else (),
    ), factories


def _registrations(collection: ExtensionCollection, supplier: _FACTORY) -> Extensions:
    try:
        factory = (
            _load_installed(supplier)
            if isinstance(supplier, importlib.metadata.EntryPoint)
            else supplier
        )
        extensions = factory()
        if type(extensions) is not Extensions:
            raise TypeError("factory must return an Extensions builder")
        for entry in extensions._entries:
            if any(callable(arg) for arg in entry.selector.arguments):
                raise ValueError("automatic extension selector uses an executable predicate")
            if any("__pyxsd_validate__" in _class_dict(base) for base in _mro(entry.mixin)):
                raise ValueError("automatic extension supplies a legacy validation hook")
            if any(
                descriptor._adapter is not None
                for descriptor, _ in _declared_descriptors(entry.mixin).values()
            ):
                raise ValueError("automatic extension supplies a descriptor type pin")
        snapshot = extensions.snapshot(collection.binding)
        expected_origin = (collection.origin, collection.revision)
        if any(origin != expected_origin for origin in snapshot._origins):
            raise ValueError("factory registrations use foreign collection provenance")
        actual = extensions.describe()
        if (
            any(rule.qualified_id != f"{collection.key}#{rule.local_id}" for rule in actual.rules)
            or actual.to_manifest() != collection.inventory.to_manifest()
        ):
            raise ValueError("factory inventory differs from the approved inventory")
    except Exception as exc:
        raise CatalogDefinitionError(
            f"cannot activate extension {collection.key!r}: {exc}"
        ) from exc
    return extensions


def _materialize_selection(
    catalog: Catalog,
    ref: _ExtensionRef,
    policy: _PolicyInput,
    private: Extensions | None,
    binding: str | None,
) -> Extensions:
    if private is not None and not isinstance(private, Extensions):
        raise TypeError("extensions must be an Extensions builder or None")
    raw = _policy(policy)
    try:
        layer = (
            _PrivateLayer()
            if private is None
            else _private_layer(private, describe_operations=bool(raw.operation_ids))
        )
    except (ValueError, PyXSDError) as exc:
        raise CatalogDefinitionError(str(exc)) from exc
    resolved, factories = _resolve_selection(catalog, ref, policy, binding, layer)
    effective = resolved.policy
    selected = Extensions()
    for collection in resolved.collections:
        selected.include(_registrations(collection, factories[collection.key]))
    if private is not None:
        try:
            selected.include(private)
            if resolved.binding is not None:
                selected.snapshot(resolved.binding)
        except (ValueError, PyXSDError) as exc:
            raise CatalogDefinitionError(str(exc)) from exc
        host = catalog.settings.extension_policy
        private_keys = (
            layer.keys
            if host is None or host.collections == "defaults"
            else tuple(key for key in layer.keys if key in host.collections)
        )
        effective = replace(
            effective,
            collections=tuple(
                dict.fromkeys((*cast(tuple[str, ...], effective.collections), *private_keys))
            ),
        )
        expected = _required_operations(effective, resolved.collections)
        if expected:
            actual = selected.describe()
            winners = {
                _selector_key(op.selector, op.name): (
                    "@".join(selected._origins[op.registration]),
                    op,
                )
                for op in actual.operations
            }
            replacements = _check_winners(expected, winners, private=frozenset(private_keys))
            operations = tuple(
                dict.fromkeys(
                    winner
                    for key in effective.operation_ids
                    for winner in replacements.get(key, (key,))
                )
            )
            effective = replace(
                effective, operation_ids=operations, _required_operations=operations
            )
        try:
            if private.extension_policy is not None:
                effective = _constrain(effective, private.extension_policy)
            if effective.operation_ids:
                selected._check_operation_includes(effective)
        except ValueError as exc:
            raise CatalogDefinitionError(str(exc)) from exc
    result = Extensions(extension_policy=effective)
    result.include(selected)
    return result
