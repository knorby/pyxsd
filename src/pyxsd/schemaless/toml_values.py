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
recursion limit. Host data goes through the same walk: containers are copied
into exact built-in ones and only exact built-in scalars are stored, so no
overridable method runs between validation and storage. Anything outside the
model, including a subclass of a scalar kind, is rejected rather than
converted.
"""

from __future__ import annotations

import math
import re
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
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
_SCALAR_TYPES = (str, bool, int, float, datetime, date, time)
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_BASIC_ESCAPES = str.maketrans(
    {code: f"\\u{code:04X}" for code in (*range(32), 127)}
    | {
        ord("\b"): r"\b",
        ord("\t"): r"\t",
        ord("\n"): r"\n",
        ord("\f"): r"\f",
        ord("\r"): r"\r",
        ord('"'): r"\"",
        ord("\\"): r"\\",
    }
)
_EmitToken: TypeAlias = str | tuple[NativeTomlValue]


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
    source: str | bytes | bytearray | memoryview | IO[str] | IO[bytes],
    limits: TomlLimits | None = None,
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
    ``max_bytes`` set, an in-memory binary buffer is measured before it is
    copied, and in-memory text is first checked by its character count, so text
    with more characters than the budget is rejected before encoding; any
    remaining non-ASCII text is then encoded to confirm its exact UTF-8 weight
    within a four-times-the-budget bound. A stream is only ever asked for what
    can reveal an over-long input: ``max_bytes + 1`` bytes, or for a text
    stream the characters that cannot overflow plus one more.
    """
    return _decode_toml(source, limits, _source_name(source))


def _decode_toml(
    source: _TomlSource, limits: TomlLimits | None, source_name: str
) -> dict[str, NativeTomlValue]:
    """Decode using the source name already recorded by the caller."""
    budgets = limits or TomlLimits()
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
    lists or tuples become lists. Scalars are exactly strings, booleans,
    signed 64-bit integers, floats, dates, naive times, and naive or offset
    datetimes whose UTC offset is a whole number of minutes from -23:59 to
    +23:59; an instance of a subclass of one of these kinds is rejected rather
    than converted, because a subclass can override the conversion that a
    later check would never see. Every container is copied. An offset
    datetime is stored with a fixed-offset :class:`datetime.timezone` holding
    the offset that was validated, so a host zone that changes afterwards
    cannot alter the copy, and its zone name is not kept.

    ``None``, ``Decimal``, bytes, sets, aware times, keys or strings holding
    surrogate code points, a container that is its own ancestor, and every
    other host object raise :class:`~pyxsd.schemaless.errors.TomlParseError`.
    The message names the exact RFC 6901 pointer of the offending value, of
    the table that holds an offending key, or of the repeated ancestor. A root
    that is not a table is rejected the same way, at the empty pointer. Only
    ``max_depth`` and ``max_values`` apply: host data has no input bytes for
    ``max_bytes``.

    A shared container reachable by two separate paths is copied once per
    path. Only a container that is its own ancestor is a cycle.
    """
    return _TableOwner(limits or TomlLimits(), _MEMORY).table(value)


def encode_toml(value: Mapping[str, NativeTomlValue]) -> str:
    """Emit deterministic TOML 1.0 for a native root table.

    Root keys are sorted by Unicode code point, and nested tables and arrays
    are written inline. A nonempty document ends with one newline. A key is
    bare only for TOML's unambiguous ASCII letters, digits, ``_``, and ``-``;
    every other key is a quoted basic string. Strings and keys escape controls,
    quotes, and backslashes, while other Unicode text is written as itself.

    A finite float keeps its binary64 value with the shortest round-trip
    spelling that has a decimal point or exponent: the fixed and exponential
    forms are compared and the shorter wins, with the fixed form kept on a tie.
    Negative zero keeps its sign, and non-finite floats are ``nan``, ``inf``,
    and ``-inf``. A date-time, date, or time is ISO 8601, and UTC is written
    with the canonical ``Z``.

    The result is a semantic spelling, not the source formatting: comments,
    whitespace, key spelling, table layout, and original numeric spelling are
    not kept. NaN never compares equal to itself, so a semantic round-trip
    comparison must treat every NaN as equal and compare zero signs
    explicitly. Emission applies no size or depth budget. Values are checked
    and copied first as in :func:`copy_toml_data`; data outside the native
    model raises :class:`~pyxsd.schemaless.errors.TomlParseError`.
    """
    table = copy_toml_data(value)
    if not table:
        return ""

    parts: list[str] = []
    # Keep one iterator per open container so emission, like ownership,
    # does not depend on the interpreter's recursion limit.
    stack = [_assignment_tokens(table, "\n")]
    while stack:
        token = next(stack[-1], None)
        if token is None:
            stack.pop()
        elif isinstance(token, str):
            parts.append(token)
        else:
            (child,) = token
            if isinstance(child, dict):
                stack.append(_inline_table_tokens(child))
            elif isinstance(child, list):
                stack.append(_array_tokens(child))
            else:
                parts.append(_encode_scalar(child))
    parts.append("\n")
    return "".join(parts)


def _assignment_tokens(table: dict[str, NativeTomlValue], separator: str) -> Iterator[_EmitToken]:
    prefix = ""
    for key in sorted(table):
        yield f"{prefix}{_encode_key(key)} = "
        yield (table[key],)
        prefix = separator


def _inline_table_tokens(table: dict[str, NativeTomlValue]) -> Iterator[_EmitToken]:
    yield "{"
    yield from _assignment_tokens(table, ", ")
    yield "}"


def _array_tokens(array: list[NativeTomlValue]) -> Iterator[_EmitToken]:
    yield "["
    separator = ""
    for child in array:
        yield separator
        yield (child,)
        separator = ", "
    yield "]"


def _encode_key(key: str) -> str:
    """Write a bare key only in TOML's unambiguous ASCII subset."""
    return key if _BARE_KEY.fullmatch(key) else _encode_string(key)


def _encode_string(value: str) -> str:
    """Write one quoted basic string, escaping controls, quotes, and ``\\``."""
    return '"' + value.translate(_BASIC_ESCAPES) + '"'


def _encode_scalar(value: str | bool | int | float | datetime | date | time) -> str:
    if isinstance(value, str):
        return _encode_string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _encode_float(value)
    return _encode_temporal(value)


def _encode_temporal(value: date | datetime | time) -> str:
    """Write ISO 8601 text, spelling UTC as the canonical ``Z``."""
    text = value.isoformat()
    if text.endswith("+00:00"):
        return text[:-6] + "Z"
    return text


def _encode_float(value: float) -> str:
    """Write the shorter of the fixed and exponential TOML float spellings.

    Both zero spellings keep float identity and sign, and the non-finite
    values use TOML's lowercase ``nan``, ``inf``, and ``-inf``. Among finite
    spellings that round-trip, the fixed form wins a length tie.
    """
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "-inf" if value < 0 else "inf"
    if value == 0.0:
        return str(value)  # Both zero spellings retain float identity and sign.

    # Python supplies the shortest round-trip significand. TOML also allows a
    # whole-number significand with an exponent (123e18 rather than 1.23e20).
    sign, digits, exponent = Decimal(str(value)).as_tuple()
    all_digits = "".join(map(str, digits))
    coefficient = all_digits.rstrip("0")
    scale = int(exponent) + len(all_digits) - len(coefficient)
    point = len(coefficient) + scale
    if point <= 0:
        fixed = "0." + "0" * -point + coefficient
    elif scale >= 0:
        fixed = coefficient + "0" * scale + ".0"
    else:
        fixed = coefficient[:point] + "." + coefficient[point:]
    exponential = f"{coefficient}e{scale}"
    prefix = "-" if sign else ""
    return prefix + min(fixed, exponential, key=len)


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
    """Materialize *source* as decoded text under the byte budget.

    A binary in-memory source is measured and decoded from one memoryview. The
    exact ``bytes(view)`` copy is deliberate: it is the buffer that was
    measured, so a ``bytes`` subclass's ``__bytes__`` cannot substitute other
    content, and it detaches the decoded text from a mutable ``bytearray``. It
    costs one input-sized buffer after the budget check, never a second copy
    of the decoded document.
    """
    if isinstance(source, str):
        return _checked_text(source, limits.max_bytes, source_name)
    if isinstance(source, (bytes, bytearray, memoryview)):
        # The size and the content come from one view of the buffer, so a
        # subclass cannot report a small size and then supply other bytes
        # through ``__bytes__``.
        with memoryview(source) as view:
            _check_byte_budget(view.nbytes, limits.max_bytes)
            return _decode_utf8(bytes(view), source_name)
    read = getattr(source, "read", None)
    if read is None or not callable(read):
        raise TypeError(
            "TOML source must be str, bytes, bytearray, memoryview, or a readable stream, "
            f"not {type(source).__name__}"
        )
    return _read_stream(read, limits.max_bytes, source_name)


def _checked_text(text: str, max_bytes: int | None, source_name: str) -> str:
    """Validate in-memory text and charge its UTF-8 length to the byte budget.

    A character weighs at least one byte, so text with more characters than
    the budget is rejected before anything is encoded. Otherwise the exact
    built-in text is taken first, so no subclass method runs afterwards. ASCII
    text is then settled by its length alone; only other text is encoded,
    which both rejects surrogate code points and gives the exact weight. That
    encoding is bounded by four times the budget, because no character weighs
    more than four UTF-8 bytes and the text already fit by character count.
    """
    _check_byte_budget(str.__len__(text), max_bytes)
    if type(text) is not str:
        text = str.__str__(text)
    if text.isascii():
        return text
    _check_byte_budget(len(_utf8(text, source_name)), max_bytes)
    return text


def _request_size(cap: int | None, total: int, text_mode: bool | None) -> int:
    """Return how much to ask a stream for next under an optional byte cap.

    ``total`` never reaches ``cap``, because the budget check raises as soon
    as it does.
    """
    if cap is None:
        return _STREAM_CHUNK
    remaining = cap - total
    if text_mode is False:
        return min(_STREAM_CHUNK, remaining)
    # Text, or a stream that has not shown which kind it is. One character
    # can weigh four bytes, so ask for what cannot overflow plus the single
    # character that may.
    return min(_STREAM_CHUNK, (remaining - 1) // 4 + 1)


def _read_stream(read: Any, max_bytes: int | None, source_name: str) -> str:
    """Read a stream once without asking for more than can reveal an overflow."""
    cap: int | None = None if max_bytes is None else max_bytes + 1
    text_parts: list[str] = []
    byte_parts = bytearray()
    text_mode: bool | None = None
    total = 0
    while True:
        chunk = read(_request_size(cap, total, text_mode))
        if isinstance(chunk, str):
            # Keep only the exact built-in text; no subclass method runs below.
            chunk = str.__str__(chunk)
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
            # The chunk's own buffer decides the content, the charge, and
            # whether this is the end of the input.
            with memoryview(chunk) as view:
                data = bytes(view)
            if not data:
                break
            if text_mode is True:
                raise _parse_error(
                    source_name, "the TOML source stream mixes text and bytes chunks"
                )
            text_mode = False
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
                f"a TOML document must be a table (mapping), not {type(value).__name__}, "
                "at pointer ''",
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
            if type(key) is not str:
                raise _parse_error(self._source, self._bad_key(key, pointer))
            self._check_utf8(key, f"a TOML key of the table at pointer {pointer!r}")
            yield pointer + "/" + escape_pointer_segment(key), key, child

    def _bad_key(self, key: Any, pointer: str) -> str:
        """Say why a table key cannot be stored, naming the table's pointer."""
        if isinstance(key, str):
            return (
                f"a TOML key must be an exact str, not a {type(key).__name__} subclass, "
                f"in the table at pointer {pointer!r}"
            )
        return (
            f"a TOML key must be a string, not {type(key).__name__}, "
            f"in the table at pointer {pointer!r}"
        )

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
        """Return the owned copy of one already-counted value.

        Dispatch is on the exact type, so the value that is checked is the
        value that is stored. A conversion such as ``int(value)`` would let a
        subclass override return something the checks never saw.
        """
        kind = type(value)
        if kind is str:
            self._check_utf8(value, f"the TOML string at pointer {pointer!r}")
            return value
        if kind is bool:
            return value
        if kind is int:
            if not _INT64_MIN <= value <= _INT64_MAX:
                raise _parse_error(
                    self._source,
                    f"the TOML integer at pointer {pointer!r} is outside the signed 64-bit range",
                )
            return value
        if kind is float:
            return value
        if kind is datetime:
            return self._datetime(value, pointer)
        if kind is date:
            return value
        if kind is time:
            if value.tzinfo is not None:
                raise _parse_error(
                    self._source,
                    f"the TOML time at pointer {pointer!r} has a UTC offset; "
                    "TOML has no offset time",
                )
            return value
        if isinstance(value, _SCALAR_TYPES):
            raise _parse_error(
                self._source,
                f"unsupported native TOML value at pointer {pointer!r}: {kind.__name__} "
                "is a subclass of a native TOML scalar; pass an exact built-in value",
            )
        if isinstance(value, Mapping):
            return {}
        if isinstance(value, (list, tuple)):
            return []
        raise _parse_error(
            self._source,
            f"unsupported native TOML value at pointer {pointer!r}: {kind.__name__}",
        )

    def _datetime(self, value: datetime, pointer: str) -> datetime:
        """Return an owned datetime that carries a fixed snapshot of its offset.

        The host zone is not kept: it stays mutable and could later report a
        different offset, or one TOML cannot express. Only the offset that was
        validated is stored, as an exact built-in :class:`datetime.timedelta`.
        """
        tz = value.tzinfo
        if tz is None:
            return value
        # Ask the zone directly: datetime.utcoffset() raises instead of
        # returning an offset of 24 hours or more.
        try:
            offset = tz.utcoffset(value)
        except (ValueError, OverflowError, TypeError) as exc:
            raise _parse_error(
                self._source,
                f"the TOML date-time at pointer {pointer!r} is aware but its UTC offset "
                f"could not be determined: {exc}",
            ) from exc
        if not isinstance(offset, timedelta):
            raise _parse_error(
                self._source,
                f"the TOML date-time at pointer {pointer!r} is aware but has no numeric UTC offset",
            )
        # Keep only the exact built-in offset. A timedelta subclass can
        # override the remainder and the comparisons the checks below rely
        # on, and would otherwise stay reachable from the stored zone. The
        # base method is called directly: ``offset + timedelta(0)`` would run
        # a subclass's own ``__add__`` or ``__radd__`` first.
        offset = timedelta.__add__(offset, timedelta(0))
        if offset % _MINUTE:
            raise _parse_error(
                self._source,
                f"the TOML date-time at pointer {pointer!r} has a sub-minute UTC offset {offset}",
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
            timezone(offset),
        )

    def _check_utf8(self, text: str, what: str) -> None:
        """Reject surrogate code points, which cannot be emitted as UTF-8 TOML."""
        if text.isascii():
            return
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _parse_error(self._source, f"{what} is not valid UTF-8: {exc}") from exc


__all__ = [
    "NativeTomlValue",
    "TomlLimits",
    "copy_toml_data",
    "decode_toml",
    "encode_toml",
]
