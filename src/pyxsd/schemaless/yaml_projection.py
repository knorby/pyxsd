"""Policies for explicitly projecting native YAML into JSON values."""

from __future__ import annotations

import base64
import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from pyxsd.locations import DataLocation
from pyxsd.schemaless.data_pointers import escape_pointer_segment
from pyxsd.schemaless.errors import YamlLimitError, YamlProjectionError
from pyxsd.schemaless.json_values import NativeJsonValue, _AliasExpansion
from pyxsd.schemaless.yaml_values import NativeYamlValue
from pyxsd.schemaless.yaml_xdm import _iso8601, _scalar_key_text

__all__ = ["YamlJsonProjection"]

_DEFAULT_ALIAS_EXPANSION_VALUES = 10_000


@dataclass(frozen=True, slots=True)
class YamlJsonProjection:
    """Choose how to encode YAML values that have no native JSON equivalent.

    Each policy defaults to ``"reject"``:

    - ``binary="base64"`` encodes ``!!binary`` bytes as a standard base64
      ASCII string with no line breaks.
    - ``temporals="iso8601"`` encodes dates and date-times as ISO 8601 strings,
      keeping clocks, fractions, and numeric offsets; UTC is spelled ``Z`` and
      local values gain no offset.
    - ``non_finite="string"`` encodes non-finite floats as ``"NaN"``,
      ``"Infinity"``, or ``"-Infinity"``.
    - ``scalar_keys="string"`` encodes non-string mapping keys with one
      canonical text form: strings unchanged, booleans as ``true`` or
      ``false``, null as ``null``, integers in base 10, finite floats with
      Python's shortest round-trip spelling, non-finite floats as ``NaN``,
      ``Infinity``, or ``-Infinity``, bytes as standard base64, and dates and
      date-times as ISO 8601. An encoding collision with another key in the
      same mapping is rejected.

    :raises ValueError: A policy field has an unsupported value.
    """

    binary: Literal["reject", "base64"] = "reject"
    temporals: Literal["reject", "iso8601"] = "reject"
    non_finite: Literal["reject", "string"] = "reject"
    scalar_keys: Literal["reject", "string"] = "reject"

    def __post_init__(self) -> None:
        if self.binary not in ("reject", "base64"):
            raise ValueError("binary must be 'reject' or 'base64'")
        if self.temporals not in ("reject", "iso8601"):
            raise ValueError("temporals must be 'reject' or 'iso8601'")
        if self.non_finite not in ("reject", "string"):
            raise ValueError("non_finite must be 'reject' or 'string'")
        if self.scalar_keys not in ("reject", "string"):
            raise ValueError("scalar_keys must be 'reject' or 'string'")


def _join_pointer(pointer: str, token: str) -> str:
    return f"{pointer}/{escape_pointer_segment(token)}"


def _project_key(
    key: object,
    *,
    source: str,
    policy: YamlJsonProjection,
    mapping_pointer: str,
    target: dict[str, NativeJsonValue],
) -> str:
    """Return one JSON object key or raise a located projection diagnostic."""
    if isinstance(key, str):
        encoded = str.__str__(key)
        if encoded in target:
            raise YamlProjectionError(
                f"cannot project YAML into JSON: the mapping key {encoded!r} collides "
                "with another key after string conversion",
                location=DataLocation(source, _join_pointer(mapping_pointer, encoded)),
            )
        return encoded
    try:
        token = _scalar_key_text(key)
    except TypeError:
        raise YamlProjectionError(
            "cannot project YAML into JSON: a complex or unsupported mapping key of "
            f"type {type(key).__name__} at the mapping is not supported",
            location=DataLocation(source, mapping_pointer),
        ) from None
    child_pointer = _join_pointer(mapping_pointer, token)
    if policy.scalar_keys == "reject":
        raise YamlProjectionError(
            "cannot project YAML into JSON: a non-string mapping key of type "
            f'{type(key).__name__} requires scalar_keys="string"',
            location=DataLocation(source, child_pointer),
        )
    if token in target:
        raise YamlProjectionError(
            f"cannot project YAML into JSON: the mapping key {token!r} collides "
            "with another key after string conversion",
            location=DataLocation(source, child_pointer),
        )
    return token


def _project_scalar(
    member: object,
    *,
    source: str,
    pointer: str,
    policy: YamlJsonProjection,
) -> tuple[NativeJsonValue, int]:
    """Project one native scalar to JSON and return it with its value count."""
    if member is None:
        return None, 1
    if isinstance(member, str):
        return str.__str__(member), 1
    if isinstance(member, bool):
        return bool(member), 1
    if isinstance(member, int):
        return int(member), 1
    if isinstance(member, float):
        if math.isfinite(member):
            return float(member), 1
        if policy.non_finite == "string":
            if math.isnan(member):
                return "NaN", 1
            return ("Infinity" if member > 0 else "-Infinity"), 1
        raise YamlProjectionError(
            'cannot project YAML into JSON: a non-finite float requires non_finite="string"',
            location=DataLocation(source, pointer),
        )
    if isinstance(member, bytes):
        if policy.binary == "base64":
            return base64.b64encode(member).decode("ascii"), 1
        raise YamlProjectionError(
            'cannot project YAML into JSON: a YAML binary value requires binary="base64"',
            location=DataLocation(source, pointer),
        )
    if isinstance(member, (datetime, date)):
        if policy.temporals == "iso8601":
            return _iso8601(member), 1
        raise YamlProjectionError(
            'cannot project YAML into JSON: a temporal value requires temporals="iso8601"',
            location=DataLocation(source, pointer),
        )
    if isinstance(member, (set, frozenset)):
        raise YamlProjectionError(
            "cannot project YAML into JSON: YAML sets are not supported",
            location=DataLocation(source, pointer),
        )
    raise YamlProjectionError(
        f"cannot project YAML into JSON: {type(member).__name__} is not a supported "
        "native YAML value",
        location=DataLocation(source, pointer),
    )


def _store_member(
    frame: list[Any],
    member: NativeJsonValue,
    count: int,
) -> None:
    """Store one projected value and add its expanded value count."""
    if frame[2] == "dict":
        frame[1][frame[3]] = member
    else:
        frame[1].append(member)
    frame[5] += count


def _check_projection_count(count: int, max_values: int | None) -> None:
    if max_values is not None and count > max_values:
        raise YamlLimitError(f"the YAML JSON projection exceeds max_projection_values={max_values}")


def _project_json(
    value: NativeYamlValue,
    source: str,
    policy: YamlJsonProjection,
    *,
    max_values: int | None = None,
) -> tuple[NativeJsonValue, _AliasExpansion | None]:
    """Build owned JSON storage in native document order.

    Shared acyclic YAML containers project once and the resulting mutable
    containers are shared in the owned value, avoiding exponential work for an
    alias graph. The output value count used by ``max_projection_values``
    counts every value as expanded, including each address of a shared
    container. Counts saturate just past the budget; exact larger counts are
    unnecessary and grow with the depth of the alias graph.
    """
    segments = [""]
    stack: list[list[Any]] = []
    active: set[int] = set()
    memo: dict[int, tuple[NativeJsonValue, int]] = {}
    has_shared_containers = False
    expansion_limit = _DEFAULT_ALIAS_EXPANSION_VALUES if max_values is None else max_values
    current: object = value

    while True:
        if isinstance(current, (dict, list)):
            identity = id(current)
            if identity in active:
                pointer = "/".join(segments)
                raise YamlProjectionError(
                    "cannot project YAML into JSON: the value contains a cyclic "
                    f"container at pointer {pointer!r}",
                    location=DataLocation(source, pointer),
                )
            if identity in memo:
                has_shared_containers = True
                member, count = memo[identity]
                _store_member(stack[-1], member, count)
                segments.pop()
            else:
                active.add(identity)
                if isinstance(current, dict):
                    stack.append([iter(current.items()), {}, "dict", None, identity, 1])
                else:
                    stack.append([enumerate(current), [], "list", None, identity, 1])
        else:
            pointer = "/".join(segments)
            member, count = _project_scalar(current, source=source, pointer=pointer, policy=policy)
            if not stack:
                _check_projection_count(count, max_values)
                return member, None
            _store_member(stack[-1], member, count)
            segments.pop()

        while True:
            frame = stack[-1]
            children, target, kind, _pending, identity, _count = frame
            child = next(children, None)
            if child is not None:
                if kind == "dict":
                    child_key, current = child
                    pointer = "/".join(segments)
                    encoded = _project_key(
                        child_key,
                        source=source,
                        policy=policy,
                        mapping_pointer=pointer,
                        target=target,
                    )
                    frame[3] = encoded
                    segments.append(escape_pointer_segment(encoded))
                else:
                    index, current = child
                    segments.append(str(index))
                break
            member = target
            count = min(frame[5], expansion_limit + 1)
            memo[identity] = (member, count)
            active.remove(identity)
            stack.pop()
            if not stack:
                _check_projection_count(count, max_values)
                if not has_shared_containers:
                    return member, None
                return member, _AliasExpansion(
                    expansion_limit, {id(projected): size for projected, size in memo.values()}
                )
            _store_member(stack[-1], member, count)
            segments.pop()
