"""Native TOML values as XDM 3.1 maps, arrays, and atomics.

A TOML document is a root table, so conversion yields one
:class:`~pyxsd.xdm.values.XdmMap` item with ``xs:string`` keys. A nested table
becomes a map and an array becomes an :class:`~pyxsd.xdm.values.XdmArray`
whose members are XDM sequences, so nesting is never flattened. TOML has no
null: no value is ever the empty sequence.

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
from typing import TypeAlias

from pyxsd.schemaless.data_pointers import escape_pointer_segment
from pyxsd.schemaless.errors import TomlParseError
from pyxsd.schemaless.toml_values import NativeTomlValue, _encode_temporal
from pyxsd.schemaless.types import TypePolicy
from pyxsd.xdm.values import XdmArray, XdmAtomic, XdmMap, XdmSequence, as_xdm

#: One native TOML scalar, as passed to the internal converter hook.
_TomlScalar: TypeAlias = str | int | float | bool | datetime | date | time

#: The internal scalar hook's result contract: an XDM value (or host value
#: convertible by :func:`~pyxsd.xdm.values.as_xdm`), or ``None`` for the native
#: atomic. The hook is not a public typing surface.
_ScalarConverter = Callable[[str, _TomlScalar], object]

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
    nesting is never flattened. Each scalar becomes one atomic item of its
    exact TOML kind, and no member is ever the empty sequence because TOML has
    no null.

    A date-time is ``xs:dateTime`` and carries an offset exactly when the
    native value does. ``xs:dateTime`` admits offsets only within ±14:00, so a
    date-time whose TOML offset lies beyond that is the same instant in UTC.

    ``converter(pointer, value)`` is an internal scalar hook: it receives each
    scalar's RFC 6901 pointer and native value, and may return a replacement
    XDM value, or a host value that :func:`~pyxsd.xdm.values.as_xdm` accepts,
    or ``None`` to keep the native atomic. Table keys are never passed to it.

    :raises TypeError: *value* is not a table, a table key is not a string, or
        a value is not a native TOML value.
    :raises TomlParseError: A container is its own ancestor.
    """
    if not isinstance(value, dict):
        raise TypeError(f"a TOML document must be a root table, not {type(value).__name__}")
    # The identity of every container on the open path. A container that is
    # its own ancestor would otherwise be walked forever.
    active = {id(value)}
    stack = [_Frame(value, "", None)]
    while True:
        frame = stack[-1]
        child = next(frame.members, None)
        if child is None:
            stack.pop()
            active.discard(frame.identity)
            item = (
                XdmMap(zip(frame.keys, frame.sequences, strict=True))
                if frame.table
                else XdmArray(frame.sequences)
            )
            if not stack:
                return (item,)
            stack[-1].attach(frame.key, (item,))
            continue
        pointer, key, member = child
        if isinstance(member, (dict, list)):
            if id(member) in active:
                raise TomlParseError("the TOML value contains a cyclic container")
            active.add(id(member))
            stack.append(_Frame(member, pointer, key))
        else:
            frame.attach(key, _scalar_sequence(pointer, member, converter))


def _scalar_sequence(
    pointer: str, member: _TomlScalar, converter: _ScalarConverter | None
) -> XdmSequence:
    """Return a scalar's sequence: the hook's replacement, or its native atomic.

    The native atomic is built first, so a value outside the model is rejected
    before the hook runs.
    """
    native = _native_atomic(member)
    if converter is None:
        return (native,)
    converted = converter(pointer, member)
    return (native,) if converted is None else as_xdm(converted)


class _Frame:
    """One open container: the members still to visit and the results so far."""

    __slots__ = ("identity", "key", "keys", "members", "sequences", "table")

    def __init__(
        self,
        container: dict[str, NativeTomlValue] | list[NativeTomlValue],
        pointer: str,
        key: str | None,
    ) -> None:
        """Open *container*, which sits at *pointer*.

        *key* is its key in a parent table, or ``None`` when it is the root or
        an array member.
        """
        self.identity = id(container)
        self.key = key
        self.table = isinstance(container, dict)
        self.members = _members(container, pointer)
        self.keys: list[XdmAtomic] = []
        self.sequences: list[XdmSequence] = []

    def attach(self, key: str | None, sequence: XdmSequence) -> None:
        """Store one finished member below *key*, its table key or ``None``."""
        self.sequences.append(sequence)
        if key is not None:
            self.keys.append(XdmAtomic.string(key))


def _members(
    container: dict[str, NativeTomlValue] | list[NativeTomlValue], pointer: str
) -> Iterator[tuple[str, str | None, NativeTomlValue]]:
    """Yield each member's RFC 6901 pointer, its table key, and its value.

    The key is ``None`` for an array member.
    """
    if isinstance(container, dict):
        for key, child in container.items():
            if not isinstance(key, str):
                raise TypeError(f"a TOML table key must be a string, not {type(key).__name__}")
            yield f"{pointer}/{escape_pointer_segment(key)}", key, child
    else:
        for index, child in enumerate(container):
            yield f"{pointer}/{index}", None, child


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
