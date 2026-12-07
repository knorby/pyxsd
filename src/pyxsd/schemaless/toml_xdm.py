"""Native TOML values as XDM 3.1 maps, arrays, and atomics.

A TOML document is a root table, so conversion yields one
:class:`~pyxsd.xdm.values.XdmMap` item with ``xs:string`` keys. A nested table
becomes a map and an array becomes an :class:`~pyxsd.xdm.values.XdmArray`
whose members are XDM sequences, so nesting is never flattened. TOML has no
null: the native conversion always produces one item per value.

Strings, integers, floats, and booleans become atomics of their exact TOML
kind: ``xs:string``, ``xs:integer``, ``xs:double`` including ``NaN`` and the
infinities, and ``xs:boolean``. Date-times, dates, and times stay native until
conversion. The native value then supplies an ISO 8601 lexical form, which the
existing built-in scalar adapters parse into ``xs:dateTime``, ``xs:date``, and
``xs:time`` atomics, so an offset is present exactly when the native value has
one. :func:`~pyxsd.xdm.values.as_xdm` is neither changed nor asked to convert a
temporal kind.

The walk is iterative, so a deeply nested table converts without regard to the
interpreter's recursion limit.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from datetime import date, datetime, time, timedelta
from typing import TypeAlias, TypeVar

from pyxsd.schemaless.data_pointers import escape_pointer_segment
from pyxsd.schemaless.errors import TomlParseError
from pyxsd.schemaless.toml_values import NativeTomlValue, _encode_temporal
from pyxsd.schemaless.types import TypePolicy
from pyxsd.xdm.values import XdmArray, XdmAtomic, XdmMap, XdmSequence, as_xdm

#: One native TOML scalar, as passed to the internal converter hook.
_TomlScalar: TypeAlias = str | int | float | bool | datetime | date | time

#: The internal scalar hook's result contract: an XDM value (or host value
#: convertible by :func:`~pyxsd.xdm.values.as_xdm`), or ``None`` for the native
#: atomic. The hook is not a public typing surface and may supply an empty
#: sequence; that sequence does not represent a native TOML value.
_ScalarConverter = Callable[[str, _TomlScalar], object]
_T = TypeVar("_T")

# The existing built-in scalar adapters own the temporal lexical forms.
_DATE_TIME = TypePolicy.resolve("xs:dateTime")
_DATE = TypePolicy.resolve("xs:date")
_TIME = TypePolicy.resolve("xs:time")

_XSD_OFFSET_LIMIT = timedelta(hours=14)
_DAY = 86_400_000_000  # microseconds
_MICROSECOND = timedelta(microseconds=1)
# ``xs:dateTime`` has year 0000 and years of more than four digits; the native
# datetime has neither. Counting from 0000-12-31 as day 0, these are the only
# two days a TOML offset, which is at most ±23:59, can reach beyond its range.
_BEYOND_DATETIME = {0: "0000-12-31", date.max.toordinal() + 1: "10000-01-01"}


def toml_to_xdm(value: NativeTomlValue, converter: _ScalarConverter | None = None) -> XdmSequence:
    """Convert one native TOML root table to a one-item XDM sequence.

    The table becomes one :class:`~pyxsd.xdm.values.XdmMap` item whose keys are
    ``xs:string`` atomics in host iteration order; TOML tables have no semantic
    order. A nested table becomes a map and an array becomes an
    :class:`~pyxsd.xdm.values.XdmArray` whose members are XDM sequences, so
    nesting is never flattened. By default each scalar becomes one atomic
    item of its exact TOML kind, without an empty sequence for null.

    A date-time is ``xs:dateTime`` and carries an offset exactly when the
    native value does. ``xs:dateTime`` admits offsets only within ±14:00, so a
    date-time whose TOML offset lies beyond that is the same instant in UTC.

    ``converter(pointer, value)`` is an internal scalar hook: it receives each
    scalar's RFC 6901 pointer and native value, and may return a replacement
    XDM value (including an empty sequence), a host value that
    :func:`~pyxsd.xdm.values.as_xdm` accepts, or ``None`` to keep the native
    atomic. Table keys are never passed to it.

    :raises TypeError: *value* is not a table, a table key is not a string, or
        a value is not a native TOML value.
    :raises TomlParseError: A container is its own ancestor.
    """
    if not isinstance(value, dict):
        raise TypeError(f"a TOML document must be a root table, not {type(value).__name__}")

    def scalar(pointer: str, member: _TomlScalar) -> XdmSequence:
        # Reject values outside the native model before invoking the hook.
        native = _native_atomic(member)
        if converter is not None:
            converted = converter(pointer, member)
            if converted is not None:
                return as_xdm(converted)
        return (native,)

    return _fold_toml(
        value,
        "" if converter is not None else None,
        scalar=scalar,
        table=lambda members: (
            XdmMap((XdmAtomic.string(key), member) for key, member in members.items()),
        ),
        array=lambda members: (XdmArray(members),),
    )


def _fold_toml(
    value: NativeTomlValue,
    pointer: str | None,
    *,
    scalar: Callable[[str, _TomlScalar], _T],
    table: Callable[[dict[str, _T]], _T],
    array: Callable[[list[_T]], _T],
) -> _T:
    """Build a view bottom-up, keeping only pointer segments on the open path.

    A ``None`` pointer skips tracking entirely for a native-only view.
    """
    stack: list[
        tuple[Iterator[tuple[str | int, NativeTomlValue]], dict[str, _T] | list[_T], str | int, int]
    ] = []
    active: set[int] = set()
    segments = None if pointer is None else [pointer]
    key: str | int = ""  # The selected value has no parent in the view.

    def store(member: _T, at: str | int, target: dict[str, _T] | list[_T]) -> None:
        if isinstance(target, dict):
            target[str(at)] = member
        else:
            target.append(member)

    while True:
        if isinstance(value, (dict, list)):
            identity = id(value)
            if identity in active:
                raise TomlParseError("the TOML value contains a cyclic container")
            active.add(identity)
            target: dict[str, _T] | list[_T] = {} if isinstance(value, dict) else []
            stack.append((_members(value), target, key, identity))
        else:
            member = scalar("" if segments is None else "/".join(segments), value)
            if not stack:
                return member
            store(member, key, stack[-1][1])
            if segments is not None:
                segments.pop()

        while True:
            children, target, parent_key, identity = stack[-1]
            child = next(children, None)
            if child is not None:
                key, value = child
                if segments is not None:
                    segments.append(escape_pointer_segment(str(key)))
                break

            member = table(target) if isinstance(target, dict) else array(target)
            stack.pop()
            active.remove(identity)
            if not stack:
                return member
            store(member, parent_key, stack[-1][1])
            if segments is not None:
                segments.pop()


def _members(
    container: dict[str, NativeTomlValue] | list[NativeTomlValue],
) -> Iterator[tuple[str | int, NativeTomlValue]]:
    """Yield each member with its table key or numeric array index."""
    if isinstance(container, dict):
        for key, child in container.items():
            if not isinstance(key, str):
                raise TypeError(f"a TOML table key must be a string, not {type(key).__name__}")
            yield key, child
    else:
        yield from enumerate(container)


def _native_atomic(value: _TomlScalar) -> XdmAtomic:
    """Return one native TOML scalar as an atomic item of its exact kind."""
    if isinstance(value, str):
        return XdmAtomic.string(value)
    if isinstance(value, bool):
        return XdmAtomic.boolean(value)
    if isinstance(value, int):
        return XdmAtomic.integer(value)
    if isinstance(value, float):
        return XdmAtomic.double(value)
    # A datetime is a date, so the more specific kind is asked for first.
    if isinstance(value, datetime):
        adapter = _DATE_TIME
    elif isinstance(value, date):
        adapter = _DATE
    elif isinstance(value, time):
        adapter = _TIME
    else:
        raise TypeError(f"{type(value).__name__} is not a native TOML scalar")
    return adapter.to_xdm(adapter.parse(_scalar_text(value)))


def _scalar_text(value: _TomlScalar) -> str:
    """Return the XSD-compatible lexical text of one native TOML scalar.

    A string is itself, an integer is base 10, and a boolean is ``true`` or
    ``false``. A finite float uses its shortest round-trip spelling, and the
    others are ``NaN``, ``INF``, and ``-INF``. Temporal values are ISO 8601:
    UTC is ``Z``, another offset keeps its ``+HH:MM`` form, and a local value
    has no offset.

    ``xs:dateTime`` carries an offset only within ±14:00. A date-time whose
    TOML offset lies beyond that is the same instant in UTC: it keeps an
    offset and its value, in a form XSD admits.

    Typed reads, profiles, and an XML projection all read this one spelling:
    :meth:`TomlDocument.to_xml <pyxsd.schemaless.TomlDocument.to_xml>` writes
    it for a scalar that no rule ``type`` formats.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "INF" if value > 0 else "-INF"
        return repr(value)
    if isinstance(value, datetime):
        return _datetime_text(value)
    return _encode_temporal(value)


def _datetime_text(value: datetime) -> str:
    """Return the ``xs:dateTime`` text of one native date-time."""
    offset = value.utcoffset()
    if offset is None or -_XSD_OFFSET_LIMIT <= offset <= _XSD_OFFSET_LIMIT:
        return _encode_temporal(value)
    return _utc_text(value, offset)


def _utc_text(value: datetime, offset: timedelta) -> str:
    """Return the instant of *value* in UTC as ``xs:dateTime`` text.

    The instant is counted in microseconds from 0000-12-31 rather than
    converted with ``astimezone``, which fails at both ends of the
    :class:`datetime` range.
    """
    local = value.replace(tzinfo=None)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    instant = local.toordinal() * _DAY + (local - midnight) // _MICROSECOND
    day, clock = divmod(instant - offset // _MICROSECOND, _DAY)
    hour, rest = divmod(clock, 3_600_000_000)
    minute, rest = divmod(rest, 60_000_000)
    second, microsecond = divmod(rest, 1_000_000)
    fraction = f".{microsecond:06d}" if microsecond else ""
    date_text = _BEYOND_DATETIME.get(day) or date.fromordinal(day).isoformat()
    return f"{date_text}T{hour:02d}:{minute:02d}:{second:02d}{fraction}Z"


__all__ = ["toml_to_xdm"]
