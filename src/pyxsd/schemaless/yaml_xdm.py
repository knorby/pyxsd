"""Native YAML values as XDM 3.1 sequences, maps, arrays, and atomics.

YAML null is the empty sequence, sequences become
:class:`~pyxsd.xdm.values.XdmArray` items, and mappings become
:class:`~pyxsd.xdm.values.XdmMap` items whose keys are exact atomic values of
the scalar YAML kinds: booleans, integers, binary64 doubles, strings,
``!!binary`` bytes, dates, and date-times. Boolean, integer, and float keys
stay distinct XDM types.

Every scalar keeps its YAML 1.1 kind: booleans are ``xs:boolean``, integers are
``xs:integer``, binary64 floats including non-finite values are ``xs:double``,
strings are ``xs:string``, ``!!binary`` bytes are ``xs:base64Binary``, dates
are ``xs:date``, and timestamps are ``xs:dateTime``. Timestamp conversion reuses
the D1 temporal adapters; a date-time offset beyond the XSD ``±14:00`` range is
converted to the same instant in UTC.

The walk is iterative. Shared acyclic containers are converted once and the
immutable XDM containers are shared between their addresses, so an alias graph
is never expanded exponentially. Sets, complex mapping keys, null mapping keys,
and native values outside the supported scalar kinds are rejected explicitly
with the RFC 6901 pointer of the supported mapping or sequence being visited.
Parsed YAML sets, complex mapping keys, and unknown tags fail earlier during
parsing with structured source marks.
"""

from __future__ import annotations

import base64
import math
from datetime import date, datetime, timedelta
from typing import Any

from pyxsd.schemaless.data_pointers import escape_pointer_segment
from pyxsd.schemaless.errors import YamlParseError
from pyxsd.schemaless.types import TypePolicy
from pyxsd.schemaless.yaml_values import NativeYamlValue
from pyxsd.xdm.values import XdmArray, XdmAtomic, XdmMap, XdmSequence

__all__ = ["yaml_to_xdm"]

_DATE_TIME = TypePolicy.resolve("xs:dateTime")
_DATE = TypePolicy.resolve("xs:date")
_BASE64 = TypePolicy.resolve("xs:base64Binary")

_XSD_OFFSET_LIMIT = timedelta(hours=14)
_DAY = 86_400_000_000  # microseconds
_MICROSECOND = timedelta(microseconds=1)
# ``xs:dateTime`` has year 0000 and years of more than four digits; the native
# datetime has neither. Counting from 0000-12-31 as day 0, these are the only
# two days a YAML offset, which is at most ±23:59, can reach beyond its range.
_BEYOND_DATETIME = {0: "0000-12-31", date.max.toordinal() + 1: "10000-01-01"}

_COMPLEX_KEY_TYPES = (tuple, frozenset, dict, list, set)


def _iso8601(value: date | datetime) -> str:
    """Write ISO 8601 text, spelling UTC as the canonical ``Z``."""
    text = value.isoformat()
    if text.endswith("+00:00"):
        return text[:-6] + "Z"
    return text


def _datetime_text(value: datetime) -> str:
    """Return the ``xs:dateTime`` text of one native date-time."""
    offset = value.utcoffset()
    if offset is None or -_XSD_OFFSET_LIMIT <= offset <= _XSD_OFFSET_LIMIT:
        return _iso8601(value)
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


def _scalar_key_text(key: object) -> str:
    """Return the canonical text of one supported YAML scalar key.

    Strings are unchanged, booleans are ``true`` or ``false``, null is
    ``null``, integers are base 10, finite floats use Python's shortest
    round-trip spelling, non-finite floats are ``NaN``, ``Infinity``, or
    ``-Infinity``, bytes use standard base64, dates and date-times are ISO
    8601, and UTC date-times use the canonical ``Z``. Unsupported key kinds
    raise :exc:`TypeError`.
    """
    if isinstance(key, str):
        return str.__str__(key)
    if key is None:
        return "null"
    if isinstance(key, bool):
        return "true" if key else "false"
    if isinstance(key, int):
        return str(int(key))
    if isinstance(key, float):
        if math.isnan(key):
            return "NaN"
        if math.isinf(key):
            return "Infinity" if key > 0 else "-Infinity"
        return repr(float(key))
    if isinstance(key, bytes):
        return base64.b64encode(key).decode("ascii")
    if isinstance(key, datetime):
        return _iso8601(key)
    if isinstance(key, date):
        return key.isoformat()
    raise TypeError(f"{type(key).__name__} is not a supported YAML scalar key")


def _scalar_atomic(value: object, pointer: str) -> XdmAtomic:
    """Convert one native YAML scalar to an atomic of its exact kind."""
    if isinstance(value, str):
        return XdmAtomic.string(str.__str__(value))
    if isinstance(value, bool):
        return XdmAtomic.boolean(value)
    if isinstance(value, int):
        return XdmAtomic.integer(value)
    if isinstance(value, float):
        return XdmAtomic.double(value)
    if isinstance(value, bytes):
        encoded = base64.b64encode(value).decode("ascii")
        return _BASE64.to_xdm(_BASE64.parse(encoded))
    if isinstance(value, datetime):
        return _DATE_TIME.to_xdm(_DATE_TIME.parse(_datetime_text(value)))
    if isinstance(value, date):
        return _DATE.to_xdm(_DATE.parse(value.isoformat()))
    raise TypeError(f"{type(value).__name__} is not a native YAML value at pointer {pointer!r}")


def _key_atomic(key: object, mapping_pointer: str) -> tuple[XdmAtomic, str]:
    """Convert one YAML mapping key and return its atomic and pointer token."""
    if key is None:
        raise TypeError(
            f"a null YAML mapping key cannot be an XDM map key at pointer {mapping_pointer!r}"
        )
    try:
        token = _scalar_key_text(key)
    except TypeError as exc:
        kind = "complex" if isinstance(key, _COMPLEX_KEY_TYPES) else "unsupported"
        raise TypeError(
            f"{kind} YAML mapping key of type {type(key).__name__} at pointer "
            f"{mapping_pointer!r} is not supported; mapping keys must be scalar values"
        ) from exc
    return _scalar_atomic(key, mapping_pointer), token


def _store_member(frame: list[Any], member: XdmSequence) -> None:
    """Store one converted member in its parent mapping or array frame."""
    if frame[2] == "dict":
        frame[1].append((frame[3], member))
    else:
        frame[1].append(member)


def yaml_to_xdm(value: NativeYamlValue) -> XdmSequence:
    """Convert one native YAML value to an XDM 3.1 sequence.

    ``None`` becomes the empty sequence ``()`` and a scalar becomes one atomic
    item of its exact YAML kind. Sequences become
    :class:`~pyxsd.xdm.values.XdmArray` items whose members are XDM sequences,
    so nested arrays and null members keep their nesting. Mappings become
    :class:`~pyxsd.xdm.values.XdmMap` items with atomic scalar keys in host
    iteration order; null keys are rejected because XDM has no null atomic.

    Shared acyclic containers convert once and the resulting immutable XDM
    items are shared by every address. Directly constructed values outside the
    safe native model raise :exc:`TypeError` naming the RFC 6901 pointer of the
    supported mapping or sequence being visited; sets are rejected as sets,
    complex keys as complex keys, and null keys as unsupported XDM map keys. A
    cyclic container raises :class:`~pyxsd.schemaless.errors.YamlParseError`.
    """
    segments = [""]
    stack: list[list[Any]] = []
    active: set[int] = set()
    memo: dict[int, XdmSequence] = {}
    current: Any = value
    member: XdmSequence

    while True:
        if isinstance(current, (dict, list)):
            identity = id(current)
            if identity in active:
                pointer = "/".join(segments)
                raise YamlParseError(
                    f"the YAML value contains a cyclic container at pointer {pointer!r}"
                )
            if identity in memo:
                _store_member(stack[-1], memo[identity])
                segments.pop()
            else:
                active.add(identity)
                if isinstance(current, dict):
                    stack.append([iter(current.items()), [], "dict", None, identity])
                else:
                    stack.append([enumerate(current), [], "list", None, identity])
        else:
            pointer = "/".join(segments)
            if current is None:
                member = ()
            elif isinstance(current, (set, frozenset)):
                raise TypeError(f"YAML sets at pointer {pointer!r} are not supported")
            else:
                member = (_scalar_atomic(current, pointer),)
            if not stack:
                return member
            _store_member(stack[-1], member)
            segments.pop()

        while True:
            frame = stack[-1]
            children, target, kind, _pending, identity = frame
            child = next(children, None)
            if child is not None:
                if kind == "dict":
                    child_key, current = child
                    pointer = "/".join(segments)
                    key_atomic, token = _key_atomic(child_key, pointer)
                    frame[3] = key_atomic
                    segments.append(escape_pointer_segment(token))
                else:
                    index, current = child
                    segments.append(str(index))
                break
            member = (XdmMap(target),) if kind == "dict" else (XdmArray(target),)
            memo[identity] = member
            active.remove(identity)
            stack.pop()
            if not stack:
                return member
            _store_member(stack[-1], member)
            segments.pop()
