"""Strict, dependency-free native TOML values for schemaless documents.

Native TOML is the TOML data model. A document is a root table, every table is
a mapping with string keys, arrays are lists, and scalars keep their TOML
kinds: strings, booleans, signed 64-bit integers, binary64 floats (including
``nan`` and the infinities), offset and local datetimes, local dates, and local
times. No temporal value passes through text before its native interpretation,
and TOML has no null.

Parsing uses the standard library's ``tomllib`` and then walks the parsed
table iteratively into owned storage, so the byte, depth, and value budgets
are deterministic in document order and never depend on the interpreter's
recursion limit. Host data goes through the same walk: it is copied into exact
built-in containers and scalars, and anything outside the model is rejected
rather than coerced.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import IO, Any, NamedTuple, TypeAlias

from pyxsd.schemaless.data_pointers import escape_pointer_segment
from pyxsd.schemaless.errors import TomlLimitError, TomlParseError

#: A value in the native TOML data model.
#:
#: A document is always a :class:`dict` root table; the other kinds appear only
#: inside it. ``datetime`` holds both offset and local date-times, told apart
#: by ``tzinfo``. TOML has no null.
NativeTomlValue: TypeAlias = (
    dict[str, "NativeTomlValue"]
    | list["NativeTomlValue"]
    | str
    | int
    | float
    | bool
    | datetime
    | date
    | time
)

_TomlSource: TypeAlias = str | bytes | bytearray | memoryview | IO[str] | IO[bytes]

_STREAM_CHUNK = 65536
_MEMORY = "<memory>"
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_MINUTE = timedelta(minutes=1)
_OFFSET_LIMIT = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class TomlLimits:
    """Optional budgets for one native TOML input.

    Every bound is inclusive and positive: ``max_bytes`` counts the source
    bytes before UTF-8 decoding (a text source or text stream is counted as
    UTF-8), ``max_depth`` counts nesting with the root table at depth one, and
    ``max_values`` counts every value (tables, arrays, and scalars) but not
    key names. ``None`` leaves a budget unset.
    """

    max_bytes: int | None = None
    max_depth: int | None = None
    max_values: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_bytes", "max_depth", "max_values"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value <= 0
            ):
                raise ValueError(f"{name} must be a positive integer or None")


def decode_toml(
    source: _TomlSource, limits: TomlLimits | None = None
) -> dict[str, NativeTomlValue]:
    """Decode TOML text, UTF-8 bytes, or a readable stream into a native table.

    The root is always a table. Integers become :class:`int` within the signed
    64-bit TOML range, floats are binary64 :class:`float` values, and temporal
    values keep their native kinds and offset presence. ``tomllib`` owns TOML
    syntax and duplicate-key rejection; bytes must be strict UTF-8, so a byte
    order mark is not removed. Malformed text, invalid UTF-8, and out-of-range
    integers raise :class:`~pyxsd.schemaless.errors.TomlParseError`: it is
    named for a stream's ``name`` and keeps the parser error as its cause. An
    exceeded byte, depth, or value budget, or input too deeply nested for the
    host parser, raises :class:`~pyxsd.schemaless.errors.TomlLimitError`. With
    ``max_bytes`` set, a stream is never asked for more than ``max_bytes + 1``
    bytes, or the same number of characters for a text stream, so one unit
    past the limit is all that is needed to detect an over-long input.
    """
    budgets = limits or TomlLimits()
    source_name = _source_name(source)
    text = _read_source(source, budgets, source_name)
    try:
        parsed = tomllib.loads(text)
    except RecursionError as exc:
        raise TomlLimitError("the TOML input exceeds the host parser recursion limit") from exc
    except ValueError as exc:
        # TOMLDecodeError is a ValueError. An integer past the interpreter's
        # digit-conversion limit surfaces as a plain ValueError instead.
        raise _parse_error(
            source_name,
            str(exc),
            line=getattr(exc, "lineno", None),
            column=getattr(exc, "colno", None),
        ) from exc
    return _TableOwner(budgets, source_name).table(parsed)


def copy_toml_data(
    value: Mapping[str, object], limits: TomlLimits | None = None
) -> dict[str, NativeTomlValue]:
    """Copy host data into a new native TOML root table under optional budgets.

    The root and every nested table must be a mapping with string keys, and
    lists or tuples become lists. Scalars are strings, booleans, signed 64-bit
    integers, floats, dates, naive times, and naive or offset datetimes whose
    UTC offset is a whole number of minutes from -23:59 to +23:59. A datetime
    keeps its own ``tzinfo`` and fold. Every container is copied and every
    scalar is rebuilt as its exact built-in kind, so later changes to *value*
    cannot affect the result and no host subclass survives the copy.

    ``None``, ``Decimal``, bytes, sets, aware times, keys or strings holding
    surrogate code points, a container that is its own ancestor, and every
    other host object raise :class:`~pyxsd.schemaless.errors.TomlParseError`.
    The message names the exact pointer of the offending value, or of the
    table that holds an offending key, or of the repeated ancestor. A root
    that is not a table is rejected the same way. Only ``max_depth`` and
    ``max_values`` apply: host data has no input bytes for ``max_bytes``.

    A shared container reachable by two separate paths is copied once per
    path. Only a container that is its own ancestor is a cycle.
    """
    return _TableOwner(limits or TomlLimits(), _MEMORY).table(value)


def _source_name(source: object) -> str:
    """Name a TOML source without treating TOML text as a path."""
    name = getattr(source, "name", None)
    return name if isinstance(name, str) else _MEMORY


def _parse_error(
    source: str, message: str, *, line: int | None = None, column: int | None = None
) -> TomlParseError:
    """Build a parse error for *source*, prefixing a real source name."""
    if source != _MEMORY:
        message = f"{source}: {message}"
    return TomlParseError(message, source=source, line=line, column=column)


def _read_source(source: _TomlSource, limits: TomlLimits, source_name: str) -> str:
    """Materialize *source* as decoded text under the byte budget."""
    if isinstance(source, str):
        _check_byte_budget(len(_utf8(source, source_name)), limits.max_bytes)
        return source
    if isinstance(source, (bytes, bytearray, memoryview)):
        raw = bytes(source)
        _check_byte_budget(len(raw), limits.max_bytes)
        return _decode_utf8(raw, source_name)
    read = getattr(source, "read", None)
    if read is None or not callable(read):
        raise TypeError(
            "TOML source must be str, bytes, bytearray, memoryview, or a readable stream, "
            f"not {type(source).__name__}"
        )
    return _read_stream(read, limits.max_bytes, source_name)


def _read_stream(read: Any, max_bytes: int | None, source_name: str) -> str:
    """Read a stream once, requesting at most ``max_bytes + 1`` units."""
    cap: int | None = None if max_bytes is None else max_bytes + 1
    text_parts: list[str] = []
    byte_parts = bytearray()
    text_mode: bool | None = None
    total = 0
    while True:
        # The budget check below raises as soon as ``total`` reaches ``cap``.
        chunk = read(_STREAM_CHUNK if cap is None else min(_STREAM_CHUNK, cap - total))
        if isinstance(chunk, str):
            if chunk == "":
                break
            if text_mode is False:
                raise _parse_error(
                    source_name, "the TOML source stream mixes text and bytes chunks"
                )
            text_mode = True
            total += len(_utf8(chunk, source_name))
            _check_byte_budget(total, max_bytes)
            text_parts.append(chunk)
        elif isinstance(chunk, (bytes, bytearray, memoryview)):
            if len(chunk) == 0:
                break
            if text_mode is True:
                raise _parse_error(
                    source_name, "the TOML source stream mixes text and bytes chunks"
                )
            text_mode = False
            data = bytes(chunk)
            total += len(data)
            _check_byte_budget(total, max_bytes)
            byte_parts.extend(data)
        else:
            raise _parse_error(
                source_name,
                "the TOML source stream returned an unsupported chunk type: "
                f"{type(chunk).__name__}",
            )
    if text_mode:
        return "".join(text_parts)
    return _decode_utf8(bytes(byte_parts), source_name)


def _check_byte_budget(size: int, max_bytes: int | None) -> None:
    if max_bytes is not None and size > max_bytes:
        raise TomlLimitError(f"the TOML input exceeds max_bytes={max_bytes}")


def _utf8(text: str, source_name: str) -> bytes:
    """Encode text for byte accounting, rejecting surrogate code points."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _parse_error(source_name, f"the TOML source is not valid UTF-8: {exc}") from exc


def _decode_utf8(raw: bytes, source_name: str) -> str:
    """Decode source bytes as strict UTF-8, keeping any byte order mark."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _parse_error(source_name, f"the TOML source is not valid UTF-8: {exc}") from exc


class _Frame(NamedTuple):
    """One copied container whose later members are still to be visited."""

    source: Any
    target: dict[str, NativeTomlValue] | list[NativeTomlValue]
    depth: int
    items: Iterator[tuple[str, Any, Any]]


class _TableOwner:
    """Copy one table in document order into owned storage under budgets."""

    __slots__ = ("_max_depth", "_max_values", "_source", "count")

    def __init__(self, limits: TomlLimits, source: str) -> None:
        self._max_depth = limits.max_depth
        self._max_values = limits.max_values
        self._source = source
        self.count = 0

    def table(self, value: object) -> dict[str, NativeTomlValue]:
        """Return an owned copy of *value*, which must be a table."""
        if not isinstance(value, Mapping):
            raise _parse_error(
                self._source,
                f"a TOML document must be a table (mapping), not {type(value).__name__}",
            )
        root: dict[str, NativeTomlValue] = {}
        # The root table is the first value, at depth one.
        root_depth = 1
        self._accept(root_depth, "")
        # Identity -> pointer of every container on the active copy path.
        active = {id(value): ""}
        stack = [_Frame(value, root, root_depth, self._items(value, ""))]
        while stack:
            source, target, depth, items = stack[-1]
            try:
                pointer, key, child = next(items)
            except StopIteration:
                stack.pop()
                del active[id(source)]
                continue
            self._accept(depth + 1, pointer)
            copied = self._value(child, pointer)
            if isinstance(target, list):
                target.append(copied)
            else:
                target[key] = copied
            if isinstance(copied, (dict, list)):
                ancestor = active.get(id(child))
                if ancestor is not None:
                    raise _parse_error(
                        self._source,
                        "the TOML value contains a cycle: the container at pointer "
                        f"{ancestor!r} is its own ancestor",
                    )
                active[id(child)] = pointer
                stack.append(_Frame(child, copied, depth + 1, self._items(child, pointer)))
        return root

    def _items(self, container: Any, pointer: str) -> Iterator[tuple[str, Any, Any]]:
        """Yield each member's pointer, its key or index, and its value."""
        table = isinstance(container, Mapping)
        for key, child in container.items() if table else enumerate(container):
            if not table:
                yield f"{pointer}/{key}", key, child
                continue
            if not isinstance(key, str):
                raise _parse_error(
                    self._source, f"a TOML key must be a string, not {type(key).__name__}"
                )
            self._check_utf8(key, f"a TOML key of the table at pointer {pointer!r}")
            yield pointer + "/" + escape_pointer_segment(key), key, child

    def _accept(self, depth: int, pointer: str) -> None:
        """Charge one value at *depth* against the value and depth budgets."""
        self.count += 1
        if self._max_values is not None and self.count > self._max_values:
            raise TomlLimitError(
                f"the TOML input exceeds max_values={self._max_values} at pointer {pointer!r}"
            )
        if self._max_depth is not None and depth > self._max_depth:
            raise TomlLimitError(
                f"the TOML input exceeds max_depth={self._max_depth} at pointer {pointer!r}"
            )

    def _value(self, value: Any, pointer: str) -> NativeTomlValue:
        """Return the owned copy of one already-counted value."""
        if isinstance(value, str):
            self._check_utf8(value, f"the TOML string at pointer {pointer!r}")
            return str(value)
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            if not _INT64_MIN <= value <= _INT64_MAX:
                raise _parse_error(
                    self._source,
                    f"the TOML integer at pointer {pointer!r} is outside the signed 64-bit range",
                )
            return int(value)
        if isinstance(value, float):
            return float(value)
        if isinstance(value, datetime):
            return self._datetime(value, pointer)
        if isinstance(value, date):
            return date(value.year, value.month, value.day)
        if isinstance(value, time):
            if value.tzinfo is not None:
                raise _parse_error(
                    self._source,
                    f"the TOML time at pointer {pointer!r} has a UTC offset; "
                    "TOML has no offset time",
                )
            return time(value.hour, value.minute, value.second, value.microsecond, fold=value.fold)
        if isinstance(value, Mapping):
            return {}
        if isinstance(value, (list, tuple)):
            return []
        raise _parse_error(
            self._source,
            f"unsupported native TOML value at pointer {pointer!r}: {type(value).__name__}",
        )

    def _datetime(self, value: datetime, pointer: str) -> datetime:
        """Return an owned datetime whose offset TOML can express."""
        tz = value.tzinfo
        if tz is not None:
            # Ask the zone directly: datetime.utcoffset() raises instead of
            # returning an offset of 24 hours or more.
            offset = tz.utcoffset(value)
            if not isinstance(offset, timedelta):
                raise _parse_error(
                    self._source,
                    f"the TOML date-time at pointer {pointer!r} is aware "
                    "but has no numeric UTC offset",
                )
            if offset % _MINUTE:
                raise _parse_error(
                    self._source,
                    f"the TOML date-time at pointer {pointer!r} has "
                    f"a sub-minute UTC offset {offset}",
                )
            if offset >= _OFFSET_LIMIT or offset <= -_OFFSET_LIMIT:
                raise _parse_error(
                    self._source,
                    f"the TOML date-time at pointer {pointer!r} has a UTC offset {offset} "
                    "beyond the TOML range of -23:59 to +23:59",
                )
        return datetime(
            value.year,
            value.month,
            value.day,
            value.hour,
            value.minute,
            value.second,
            value.microsecond,
            tz,
            fold=value.fold,
        )

    def _check_utf8(self, text: str, what: str) -> None:
        """Reject surrogate code points, which cannot be emitted as UTF-8 TOML."""
        if text.isascii():
            return
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _parse_error(self._source, f"{what} is not valid UTF-8: {exc}") from exc


__all__ = ["NativeTomlValue", "TomlLimits", "copy_toml_data", "decode_toml"]
