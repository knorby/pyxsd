"""Independent controls for published operations and additive validation."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, TypeAlias

if TYPE_CHECKING:
    from pyxsd.extensions import Extensions

__all__ = ["ExtensionPolicy"]


def _ids(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        raise TypeError("extension IDs must be an iterable of strings, not a string")
    ids = tuple(values)
    if any(
        not isinstance(value, str) or not value or any(map(str.isspace, value)) for value in ids
    ):
        raise ValueError("extension IDs must be nonempty strings without whitespace")
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate extension ID")
    return ids


def _id_component(value: str) -> None:
    _ids((value,))
    if "@" in value or "#" in value:
        raise ValueError("'@' and '#' are reserved delimiters in extension IDs")


def _member_identifiers(
    kind: str, name: str, receiver: str | None, collection: str | None
) -> tuple[str, ...]:
    local = (name,) if receiver is None else (name, f"{kind}:{receiver}:{name}")
    if collection is None:
        return local
    return tuple(identifier for item in local for identifier in (item, f"{collection}#{item}"))


@dataclass(frozen=True, slots=True)
class ExtensionPolicy:
    """Select published operations and additive checks independently.

    ``operations`` controls external calls, leaving explicitly bound Python
    methods callable. ``extension_validation`` selects whether rules are
    disabled, reported separately or enforced by the combined gate.
    ``collections`` is ``"defaults"`` or an ordered iterable of collection IDs.
    ``rule_ids`` adds mandatory evaluations to the default rules. A bare
    name must identify a single rule; otherwise use ``collection@revision#rule``.
    One logical rule declared on several selectors is one rule identity for
    bare and collection-qualified includes; required evaluation is incomplete
    only when none of its selected variants has a proven occurrence.
    ``exclude`` cannot remove an explicitly included rule. ``operation_ids``
    includes named operations in ``auto`` or supplies the exact list in
    ``selected``.
    An explicit Python registry is already authorized by its caller.
    """

    operations: Literal["off", "auto", "selected"] = "auto"
    extension_validation: Literal["off", "report", "enforce"] = "report"
    collections: Literal["defaults"] | tuple[str, ...] = "defaults"
    operation_ids: tuple[str, ...] = field(default=(), kw_only=True)
    rule_ids: tuple[str, ...] = field(default=(), kw_only=True)
    exclude: tuple[str, ...] = field(default=(), kw_only=True)
    _required_operations: tuple[str, ...] = field(default=(), kw_only=True, repr=False)
    _required_rule_selections: tuple[str, ...] = field(default=(), kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if self.operations not in ("off", "auto", "selected"):
            raise ValueError("operations must be 'off', 'auto', or 'selected'")
        if self.extension_validation not in ("off", "report", "enforce"):
            raise ValueError("extension_validation must be 'off', 'report', or 'enforce'")
        if self.collections != "defaults":
            object.__setattr__(self, "collections", _ids(self.collections))
        operation_ids, rule_ids, exclude = map(
            _ids, (self.operation_ids, self.rule_ids, self.exclude)
        )
        if set(exclude).intersection((*operation_ids, *rule_ids)):
            raise ValueError("an explicitly selected extension ID cannot be excluded")
        if self.operations == "off" and operation_ids:
            raise ValueError("operation IDs conflict with operations='off'")
        if self.extension_validation == "off" and rule_ids:
            raise ValueError("rule IDs conflict with extension_validation='off'")
        object.__setattr__(self, "operation_ids", operation_ids)
        object.__setattr__(self, "rule_ids", rule_ids)
        object.__setattr__(self, "exclude", exclude)

    def allows_operation(
        self,
        operation_id: str,
        *,
        collection: str | None = None,
        receiver: str | None = None,
        default: bool = True,
    ) -> bool:
        """Whether a published *operation_id* is enabled by this policy.

        If supplied, *collection* is its revision-qualified collection key;
        operation includes and exclusions may name either ``operation`` or
        ``collection@revision#operation``. When *receiver* is supplied,
        ``operation:receiver:name`` and its collection-qualified form also
        match. Set *default* to false for an
        operation offered only by explicit inclusion. Bound registry
        operations are defaults.
        This does not establish host authorization or a matching receiver.
        """
        identifiers = _member_identifiers("operation", operation_id, receiver, collection)
        return (
            self.operations != "off"
            and (collection is None or self._allows_collection(collection))
            and not any(identifier in self.exclude for identifier in identifiers)
            and (
                (self.operations == "auto" and default)
                or any(identifier in self.operation_ids for identifier in identifiers)
            )
        )

    def _allows_collection(self, key: str) -> bool:
        return key not in self.exclude and (
            self.collections == "defaults" or key in self.collections
        )


_PolicyInput: TypeAlias = ExtensionPolicy | Literal["off"] | None
_OFF = ExtensionPolicy("off", "off")
_DEFAULT = ExtensionPolicy()


def _resolve_policy(policy: _PolicyInput, *, builder: Extensions | None) -> ExtensionPolicy:
    floor = getattr(builder, "extension_policy", None)
    if policy is None:
        effective = floor if floor is not None else (_OFF if builder is None else _DEFAULT)
    elif policy == "off":
        effective = _OFF
    elif isinstance(policy, ExtensionPolicy):
        effective = policy
    else:
        raise TypeError("extension_policy must be an ExtensionPolicy, 'off', or None")

    if floor is not None and policy is not None:
        effective = _constrain(effective, floor)
    if effective.operation_ids:
        if builder is None:
            raise ValueError("unknown operation includes without an extension registry")
        builder._check_operation_includes(effective)
    return effective


def _constrain(policy: ExtensionPolicy, floor: ExtensionPolicy) -> ExtensionPolicy:
    if floor.operations == "off" and policy.operations != "off":
        raise ValueError("builder policy prohibits published operations")
    if floor.operations == "selected" and (
        policy.operations == "auto" or set(policy.operation_ids) - set(floor.operation_ids)
    ):
        raise ValueError("caller operations exceed the builder's selection")
    if floor.extension_validation == "off" and policy.extension_validation != "off":
        raise ValueError("builder policy prohibits extension validation")
    if floor.extension_validation == "enforce" and policy.extension_validation != "enforce":
        raise ValueError("caller cannot relax the builder's enforcement")
    collections = policy.collections
    if collections == "defaults":
        collections = floor.collections
    elif floor.collections != "defaults" and set(collections) - set(floor.collections):
        raise ValueError("caller collections exceed the builder's selection")
    effective = replace(
        policy,
        collections=collections,
        rule_ids=tuple(dict.fromkeys((*floor.rule_ids, *policy.rule_ids))),
        exclude=tuple(dict.fromkeys((*floor.exclude, *policy.exclude))),
        _required_operations=tuple(
            dict.fromkeys((*floor._required_operations, *policy._required_operations))
        ),
        _required_rule_selections=tuple(
            dict.fromkeys((*floor._required_rule_selections, *policy._required_rule_selections))
        ),
    )
    for identifier in effective._required_operations:
        collection, _, member = identifier.partition("#")
        _, receiver, local = member.split(":", 2)
        if not effective.allows_operation(local, collection=collection, receiver=receiver):
            raise ValueError(f"caller cannot remove required operation {identifier!r}")
    for identifier in effective._required_rule_selections:
        collection, _, member = identifier.partition("#")
        _, receiver, local = member.split(":", 2)
        if (
            effective.extension_validation == "off"
            or not effective._allows_collection(collection)
            or any(
                alias in effective.exclude
                for alias in _member_identifiers("rule", local, receiver, collection)
            )
        ):
            raise ValueError(f"caller cannot remove required rule {identifier!r}")
    for identifier in effective.rule_ids:
        collection, separator, local = identifier.rpartition("#")
        if (
            effective.extension_validation == "off"
            or (separator and not effective._allows_collection(collection))
            or identifier in effective.exclude
            or local in effective.exclude
        ):
            raise ValueError(f"caller cannot remove required rule {identifier!r}")
    return effective
