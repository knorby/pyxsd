"""Ordered structural edits to a catalog profile and their digest."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TypeAlias

from pyxsd.catalog.errors import (
    CatalogConflict,
    CatalogDefinitionError,
    CatalogIdentityError,
    _invalid_type,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind, _token
from pyxsd.catalog.records import (
    ActionSpec,
    ActionValue,
    ManifestProvenance,
    ProfileRecord,
    _ArgumentTypes,
    _ArrayOf,
    _is_array,
    _prefix_path,
)
from pyxsd.schemaless.toml_values import NativeTomlValue, encode_toml

__all__ = [
    "AddAction",
    "ExtensionScope",
    "OverlayOperation",
    "ProfileOverlay",
    "RemoveAction",
    "ReplaceAction",
    "ResolvedProfile",
]


def _identity_token(value: object, field: str) -> str:
    with _prefix_path(field):
        return _token(value, field)


@dataclass(frozen=True, slots=True)
class AddAction:
    """Insert an action beside one top-level anchor, or append without one.

    :raises CatalogDefinitionError: The action is a native value rather than
        an :class:`ActionSpec`, or both anchors are set.
    :raises CatalogIdentityError: An anchor does not follow identity token
        grammar.
    :raises TypeError: An argument has an unsupported Python type.
    """

    action: ActionSpec
    before: str | None = None
    after: str | None = None

    def __post_init__(self) -> None:
        check = _ArgumentTypes()
        check.check("action", self.action, ActionSpec, ("action",))
        if self.before is not None:
            check.check("before", self.before, None, ("before",))
        if self.after is not None:
            check.check("after", self.after, None, ("after",))
        check.finish()

        if self.before is not None:
            object.__setattr__(self, "before", _identity_token(self.before, "before"))
        if self.after is not None:
            object.__setattr__(self, "after", _identity_token(self.after, "after"))
        if self.before is not None and self.after is not None:
            raise CatalogDefinitionError("an add operation cannot set both before and after")


@dataclass(frozen=True, slots=True)
class RemoveAction:
    """Remove the top-level action identified by ``action_id``.

    :raises CatalogIdentityError: ``action_id`` does not follow identity token
        grammar.
    :raises TypeError: ``action_id`` has an unsupported Python type.
    """

    action_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "action_id", _identity_token(self.action_id, "action_id"))


@dataclass(frozen=True, slots=True)
class ReplaceAction:
    """Replace a top-level action in place, keeping its ID.

    :raises CatalogIdentityError: ``action_id`` does not follow identity token
        grammar.
    :raises CatalogDefinitionError: The action is a native value rather than
        an :class:`ActionSpec`, or its ID differs from ``action_id``.
    :raises TypeError: An argument has an unsupported Python type.
    """

    action_id: str
    action: ActionSpec

    def __post_init__(self) -> None:
        check = _ArgumentTypes()
        check.check("action_id", self.action_id, None, ("action_id",))
        check.check("action", self.action, ActionSpec, ("action",))
        action_id = _identity_token(self.action_id, "action_id")
        check.finish()
        if self.action.id != action_id:
            raise CatalogDefinitionError("a replacement action must keep the target action ID")
        object.__setattr__(self, "action_id", action_id)


#: An explicit structural edit to a profile's top-level action list.
OverlayOperation: TypeAlias = AddAction | RemoveAction | ReplaceAction
_OPERATIONS = _ArrayOf((AddAction, RemoveAction, ReplaceAction))


def _profile_id(value: object) -> CatalogId:
    with _prefix_path("base_id"):
        if isinstance(value, CatalogId):
            base_id = value
        else:
            if not isinstance(value, str):
                _invalid_type(value, "base_id", "a CatalogId or a string", CatalogIdentityError)
            base_id = CatalogId.parse(value)
        if base_id.kind is not CatalogKind.PROFILE:
            raise CatalogDefinitionError("base_id must identify a profile")
    return base_id


@dataclass(frozen=True, slots=True, init=False)
class ProfileOverlay:
    """A named sequence of edits to one explicitly versioned profile.

    ``base_id`` accepts a :class:`CatalogId` or its canonical absolute
    spelling. ``operations`` is copied to a tuple, in order, and may be
    empty. ``overlay_id`` is an identity token used in provenance and errors.

    :raises CatalogIdentityError: The base ID or overlay ID is malformed.
    :raises CatalogDefinitionError: The base ID names another kind or the
        operations are not a sequence of overlay operations.
    :raises TypeError: An argument has an unsupported Python type.
    """

    base_id: CatalogId
    operations: tuple[OverlayOperation, ...]
    overlay_id: str

    def __init__(
        self, base_id: CatalogId | str, operations: Sequence[OverlayOperation], *, overlay_id: str
    ) -> None:
        check = _ArgumentTypes()
        if not isinstance(base_id, CatalogId):
            check.check("base_id", base_id, None, ("base_id",))
        snapshot = tuple(operations) if _is_array(operations) else operations
        check.check("operations", snapshot, _OPERATIONS, ("operations",))
        check.check("overlay_id", overlay_id, None, ("overlay_id",))
        identity = _profile_id(base_id)
        check.finish()
        name = _identity_token(overlay_id, "overlay_id")
        object.__setattr__(self, "base_id", identity)
        object.__setattr__(self, "operations", snapshot)
        object.__setattr__(self, "overlay_id", name)

    def canonical_bytes(self) -> bytes:
        """Serialize the base ID and ordered operations as deterministic UTF-8 TOML.

        The overlay name is excluded. Action values keep their native TOML
        kinds, including temporal values and signed zero. Encoding applies
        no size or depth budget.

        :raises TomlParseError: An action value is outside the native TOML model.
        """
        operations: list[NativeTomlValue] = []
        for operation in self.operations:
            data: dict[str, NativeTomlValue]
            if isinstance(operation, AddAction):
                data = {"kind": "add", "action": _toml_action(operation.action)}
                if operation.before is not None:
                    data["before"] = operation.before
                if operation.after is not None:
                    data["after"] = operation.after
            elif isinstance(operation, RemoveAction):
                data = {"kind": "remove", "action_id": operation.action_id}
            else:
                data = {
                    "kind": "replace",
                    "action_id": operation.action_id,
                    "action": _toml_action(operation.action),
                }
            operations.append(data)
        return encode_toml({"base_profile_id": str(self.base_id), "operations": operations}).encode(
            "utf-8"
        )

    @property
    def sha256(self) -> str:
        """Return the lowercase SHA-256 digest of :meth:`canonical_bytes`."""
        return hashlib.sha256(self.canonical_bytes()).hexdigest()

    def apply(self, profile: ProfileRecord) -> ResolvedProfile:
        """Apply edits in order and return an immutable view of the rebuilt profile.

        Anchors and targets match top-level IDs in the working action list
        at the time of each edit. The input profile is never changed.

        :raises TypeError: ``profile`` is not a :class:`ProfileRecord`.
        :raises CatalogConflict: The profile has the wrong ID, an operation
            conflicts with the working action list, or the final profile
            violates the record's validation rules.
        """
        if not isinstance(profile, ProfileRecord):
            raise TypeError("apply() requires a ProfileRecord")
        label = f"overlay {self.overlay_id!r}"
        if profile.id != self.base_id:
            raise CatalogConflict(f"{label} targets {self.base_id}, got {profile.id}")

        working = list(profile.actions)
        for index, operation in enumerate(self.operations):
            positions = {action.id: position for position, action in enumerate(working)}
            context = f"{label} operation {index}"
            if isinstance(operation, AddAction):
                _apply_add(operation, context, positions, working)
            elif isinstance(operation, RemoveAction):
                if operation.action_id not in positions:
                    raise CatalogConflict(
                        f"{context} (remove) removes unknown action ID {operation.action_id!r}"
                    )
                del working[positions[operation.action_id]]
            else:
                if operation.action_id not in positions:
                    raise CatalogConflict(
                        f"{context} (replace) replaces unknown action ID {operation.action_id!r}"
                    )
                working[positions[operation.action_id]] = operation.action

        try:
            rebuilt = replace(profile, actions=tuple(working))
        except CatalogDefinitionError as error:
            raise CatalogConflict(
                f"{label} produces an invalid profile: {error.message}"
            ) from error
        return _new_resolved_profile(rebuilt, self.overlay_id, self.sha256)


def _apply_add(
    operation: AddAction, context: str, positions: dict[str, int], working: list[ActionSpec]
) -> None:
    action = operation.action
    if action.id in positions:
        raise CatalogConflict(f"{context} (add) adds duplicate action ID {action.id!r}")
    anchor = operation.before if operation.before is not None else operation.after
    if anchor is None:
        working.append(action)
        return
    if anchor not in positions:
        raise CatalogConflict(f"{context} (add) anchors on unknown action ID {anchor!r}")
    position = positions[anchor]
    working.insert(position if operation.after is None else position + 1, action)


def _toml_action(action: ActionSpec) -> NativeTomlValue:
    # Fill containers from a work list so lowering uses no recursion budget,
    # just like the TOML encoder.
    pending: list[Callable[[], None]] = []

    def convert(value: ActionSpec | ActionValue | Mapping[str, ActionValue]) -> NativeTomlValue:
        if isinstance(value, ActionSpec):
            return {"id": value.id, "kind": value.kind, "values": convert(value.values)}
        if isinstance(value, Mapping):
            table: dict[str, NativeTomlValue] = {}
            pending.append(
                lambda: table.update((key, convert(item)) for key, item in value.items())
            )
            return table
        if isinstance(value, tuple):
            array: list[NativeTomlValue] = []
            pending.append(lambda: array.extend(convert(item) for item in value))
            return array
        return value

    result = convert(action)
    while pending:
        pending.pop()()
    return result


@dataclass(frozen=True, slots=True)
class ExtensionScope:
    """Identify one validation action in a profile invocation.

    ``profile`` is the canonical profile ID or an overlay applied to that
    profile. ``action`` names a validate action, a bind action, or a unique
    binding port. A bind resolves back to its validate action. ``implementations``
    optionally lists the chosen implementation and its nested steps from
    outermost to innermost; sibling alternatives are resolved separately.
    """

    profile: CatalogId | ResolvedProfile
    action: str
    implementations: tuple[CatalogId, ...] = ()


@dataclass(frozen=True, slots=True, init=False)
class ResolvedProfile:
    """A rebuilt profile with the overlay name, digest, and base provenance.

    ``base_id``, ``actions`` and ``provenance`` match the corresponding
    fields on ``profile``. Obtain this view through :meth:`ProfileOverlay.apply`;
    direct construction raises :exc:`TypeError`.
    """

    profile: ProfileRecord
    base_id: CatalogId
    actions: tuple[ActionSpec, ...]
    overlay_id: str
    overlay_sha256: str
    provenance: ManifestProvenance | None

    def __init__(self) -> None:
        raise TypeError("obtain a ResolvedProfile through ProfileOverlay.apply()")


def _new_resolved_profile(
    profile: ProfileRecord, overlay_id: str, overlay_sha256: str
) -> ResolvedProfile:
    result = object.__new__(ResolvedProfile)
    object.__setattr__(result, "profile", profile)
    object.__setattr__(result, "base_id", profile.id)
    object.__setattr__(result, "actions", profile.actions)
    object.__setattr__(result, "overlay_id", overlay_id)
    object.__setattr__(result, "overlay_sha256", overlay_sha256)
    object.__setattr__(result, "provenance", profile.provenance)
    return result
