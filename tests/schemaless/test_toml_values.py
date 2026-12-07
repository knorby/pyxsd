"""Behavior of strict native TOML values, ownership, and structural budgets."""

import io
import math
import tomllib
import tracemalloc
from collections import UserDict
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import IntEnum
from types import MappingProxyType

import pytest

import pyxsd.schemaless as schemaless
import pyxsd.schemaless.toml_values as toml_values_module
from pyxsd.exceptions import PyXSDError
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.schemaless import (
    NativeTomlValue,
    TomlLimitError,
    TomlLimits,
    TomlParseError,
)
from pyxsd.schemaless.toml_values import copy_toml_data, decode_toml


class _Chunks:
    """A bytes stream yielding fixed chunks and recording requested sizes.

    Like a real stream it never returns more than it was asked for: a chunk
    longer than the request is handed over piecemeal, and a shorter one is
    returned as is. The stream ends with one empty chunk. Reading again after
    it fails the test instead of letting a broken reader spin forever.
    """

    def __init__(self, chunks, name=None):
        self._chunks = [*chunks, b""]
        self.name = name
        self.sizes = []

    @property
    def remaining(self):
        """Data chunks not yet fully consumed, not counting the end-of-input."""
        return max(len(self._chunks) - 1, 0)

    def read(self, size=-1):
        assert self._chunks, "read past the end of the stream"
        self.sizes.append(size)
        first = self._chunks[0]
        if not isinstance(first, bytes) or size < 0 or len(first) <= size:
            return self._chunks.pop(0)
        self._chunks[0] = first[size:]
        return first[:size]


class _TextChunks:
    """A text stream yielding fixed chunks, with the same end-of-input guard."""

    def __init__(self, chunks):
        self._chunks = [*chunks, ""]
        self.sizes = []

    def read(self, size=-1):
        assert self._chunks, "read past the end of the stream"
        self.sizes.append(size)
        first = self._chunks[0]
        if first == "" or size < 0 or len(first) <= size:
            return self._chunks.pop(0)
        self._chunks[0] = first[size:]
        return first[:size]


class _Unreadable:
    read = 1


class _WholeChunks:
    """A stream that returns each chunk whole, whatever the request."""

    def __init__(self, chunks, end=""):
        self._chunks = [*chunks, end]

    def read(self, size=-1):
        assert self._chunks, "read past the end of the stream"
        return self._chunks.pop(0)


class _BytesIO(io.BytesIO):
    """A real bytes stream that fails the test if the reader reads past EOF."""

    def __init__(self, data):
        super().__init__(data)
        self.ended = False

    def read(self, size=-1):
        assert not self.ended, "read past the end of the stream"
        chunk = super().read(size)
        self.ended = chunk == b""
        return chunk


class _TextIO(io.StringIO):
    """A real text stream that fails the test if the reader reads past EOF."""

    def __init__(self, text):
        super().__init__(text)
        self.ended = False

    def read(self, size=-1):
        assert not self.ended, "read past the end of the stream"
        chunk = super().read(size)
        self.ended = chunk == ""
        return chunk


class _Offset(tzinfo):
    """A zone with a fixed offset, including offsets ``timezone`` refuses.

    ``offset`` is writable, so a test can change what the zone reports after a
    value that uses it has been copied.
    """

    def __init__(self, offset):
        self.offset = offset

    def utcoffset(self, dt):
        return self.offset


class _AmbiguousZone(tzinfo):
    """A zone whose offset depends on the fold of an ambiguous local time."""

    def utcoffset(self, dt):
        return timedelta(hours=1) if dt is not None and dt.fold else timedelta(hours=2)


class _RaisingZone(tzinfo):
    """A host zone whose offset lookup fails the way a broken zone can."""

    def __init__(self, error):
        self.error = error

    def utcoffset(self, dt):
        raise self.error


class _Kind(IntEnum):
    FIRST = 1


class _Text(str):
    pass


class _Real(float):
    pass


class _Stamp(datetime):
    pass


class _Day(date):
    pass


class _Clock(time):
    pass


class _ExpandingInt(int):
    """An int subclass whose conversion would report an out-of-range integer."""

    def __int__(self):
        return 2**63


class _SmugglingText(str):
    """A str subclass whose conversion would produce a surrogate code point."""

    def __str__(self):
        return "\ud800"


class _LyingText(str):
    """A text source that misreports its length and claims to be pure ASCII."""

    def __len__(self):
        return 1

    def isascii(self):
        return True

    def encode(self, encoding="utf-8", errors="strict"):
        return b""


class _TouchyText(str):
    """A text source whose overridable methods must never be consulted."""

    def __len__(self):
        raise AssertionError("the subclass __len__ ran")

    def isascii(self):
        raise AssertionError("the subclass isascii ran")

    def encode(self, encoding="utf-8", errors="strict"):
        raise AssertionError("the subclass encode ran")


class _LyingBytes(bytes):
    """A bytes subclass that misreports its length as ``reported``."""

    reported = 1

    def __len__(self):
        return self.reported


class _EmptyLookingBytes(_LyingBytes):
    """A bytes subclass that claims to be empty."""

    reported = 0


class _InflatingBytes(bytes):
    """A binary source whose ``__bytes__`` returns content it does not hold."""

    def __bytes__(self):
        return b"evil = 1" + b"#" + b"y" * 125


class _EmptyingBytes(bytes):
    """A binary source whose ``__bytes__`` claims to be empty."""

    def __bytes__(self):
        return b""


class _ShrinkingBytes(bytes):
    """A binary source whose ``__bytes__`` reports far fewer bytes."""

    def __bytes__(self):
        return b"x = 1"


class _HauntedBytes(bytes):
    """An empty binary source whose ``__bytes__`` returns content."""

    def __bytes__(self):
        return b"\nz = 3"


def _refuse(name):
    """Return a method that fails the test if a timedelta override runs."""

    def method(self, *args):
        raise AssertionError(f"the timedelta subclass {name} ran")

    return method


class _LyingDelta(timedelta):
    """A timedelta subclass whose overrides make every offset check pass."""

    def __mod__(self, other):
        return timedelta(0)

    def __ge__(self, other):
        return False

    def __le__(self, other):
        return False

    def __eq__(self, other):
        return True

    def __hash__(self):
        return 0


class _TouchyDelta(timedelta):
    """A timedelta subclass whose overrides must never be consulted."""

    __add__ = _refuse("__add__")
    __radd__ = _refuse("__radd__")
    __pos__ = _refuse("__pos__")
    __mod__ = _refuse("__mod__")
    __rmod__ = _refuse("__rmod__")
    __ge__ = _refuse("__ge__")
    __gt__ = _refuse("__gt__")
    __le__ = _refuse("__le__")
    __lt__ = _refuse("__lt__")
    __abs__ = _refuse("__abs__")
    total_seconds = _refuse("total_seconds")


def _delta_of(kind, offset):
    """Return *offset* as an instance of the timedelta subclass *kind*."""
    return kind(days=offset.days, seconds=offset.seconds, microseconds=offset.microseconds)


_BUDGET = 8
_TRIVIAL_ALLOCATION = 64 * 1024


def _single_bytes(raw):
    return _Chunks(raw[index : index + 1] for index in range(len(raw)))


def _peak_bytes_rejecting(source, max_bytes=_BUDGET):
    """Decode an over-budget *source* under tracemalloc.

    Returns the peak the call itself allocated, so a test can show that an
    over-budget input is rejected without first copying or encoding it.
    ``reset_peak`` starts the peak at the allocations already traced, so the
    baseline is subtracted; tracing that was already running is left running.
    """
    limits = TomlLimits(max_bytes=max_bytes)
    tracing = tracemalloc.is_tracing()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        with pytest.raises(TomlLimitError, match=f"max_bytes={max_bytes}"):
            decode_toml(source, limits=limits)
        return tracemalloc.get_traced_memory()[1] - baseline
    finally:
        if not tracing:
            tracemalloc.stop()


# --- Public surface -----------------------------------------------------------


def test_toml_names_are_exported_from_the_package_once():
    exported = set(schemaless.__all__)
    assert {"NativeTomlValue", "TomlLimitError", "TomlLimits", "TomlParseError"} <= exported
    assert schemaless.__all__.count("TomlLimits") == 1
    assert schemaless.TomlLimits is toml_values_module.TomlLimits
    assert schemaless.TomlParseError is toml_values_module.TomlParseError
    assert NativeTomlValue is toml_values_module.NativeTomlValue


def test_toml_error_types_have_expected_hierarchy():
    assert issubclass(TomlParseError, PyXSDError)
    assert issubclass(TomlLimitError, ResourcePolicyError)
    assert not issubclass(TomlLimitError, TomlParseError)
    error = TomlParseError("malformed")
    assert (error.source, error.line, error.column) == ("<memory>", None, None)


@pytest.mark.parametrize("name", ["max_bytes", "max_depth", "max_values"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_toml_limits_must_be_positive_integers(name, value):
    with pytest.raises(ValueError, match=f"{name} must be a positive integer or None"):
        TomlLimits(**{name: value})


def test_toml_limits_are_frozen_slotted_and_default_to_unbounded():
    limits = TomlLimits()
    assert (limits.max_bytes, limits.max_depth, limits.max_values) == (None, None, None)
    assert limits == TomlLimits()
    assert not hasattr(limits, "__dict__")
    assert TomlLimits(max_depth=3) == TomlLimits(max_depth=3)
    with pytest.raises(AttributeError):
        limits.max_bytes = 1


# --- Native scalars decoded from TOML text ------------------------------------


def test_decode_preserves_every_toml_scalar_kind():
    doc = decode_toml(
        "s = 'x'\ni = 42\nf = 1.25\nb = true\n"
        "offset = 1979-05-27T07:32:00Z\n"
        "local = 1979-05-27T07:32:00\n"
        "day = 1979-05-27\nclock = 07:32:00\n"
    )
    assert type(doc["i"]) is int
    assert type(doc["f"]) is float
    assert type(doc["b"]) is bool
    assert doc["offset"].tzinfo is not None
    assert doc["local"].tzinfo is None
    assert type(doc["day"]) is date
    assert type(doc["clock"]) is time


def test_decoded_scalars_keep_their_values_and_exact_builtin_types():
    doc = decode_toml(
        's = "caf\u00e9 \U0001f600"\ni = -42\nf = 1.25\nb = false\n'
        "offset = 1979-05-27T07:32:00.5+05:30\n"
        "local = 1979-05-27T07:32:00\n"
        "day = 1979-05-27\nclock = 07:32:00.25\n"
    )
    assert type(doc) is dict
    assert type(doc["s"]) is str
    assert doc["s"] == "caf\u00e9 \U0001f600"
    assert (doc["i"], doc["f"], doc["b"]) == (-42, 1.25, False)
    assert doc["offset"] == datetime(
        1979, 5, 27, 7, 32, 0, 500000, tzinfo=timezone(timedelta(hours=5, minutes=30))
    )
    assert doc["local"] == datetime(1979, 5, 27, 7, 32)
    assert doc["day"] == date(1979, 5, 27)
    assert doc["clock"] == time(7, 32, 0, 250000)


def test_decoded_tables_arrays_and_floats_match_the_native_model():
    text = (
        "point = {x = 1, y = [2, [3, {z = 4}]]}\n"
        "empty = []\nblank = {}\n"
        "nan = nan\nplus = +inf\nminus = -inf\nnegative_nan = -nan\n"
        "overflow = 1e400\nnegative_zero = -0.0\n"
        "hex = 0x7FFFFFFFFFFFFFFF\noctal = 0o755\nbinary = 0b1010\n"
        "[server]\nhost = 'local'\nports = [8000, 8001]\n"
        "[server.auth]\nroles = ['a', 'b']\n"
    )
    doc = decode_toml(text)
    parsed = tomllib.loads(text)

    def without_nan(table):
        return {key: value for key, value in table.items() if "nan" not in key}

    assert without_nan(doc) == without_nan(parsed)
    assert type(doc["server"]["ports"]) is list
    assert doc["point"]["y"][1][1] == {"z": 4}
    assert type(doc["point"]["y"][1][1]) is dict
    assert doc["hex"] == 2**63 - 1
    assert math.isnan(doc["nan"]) and math.isnan(doc["negative_nan"])
    assert (doc["plus"], doc["minus"], doc["overflow"]) == (math.inf, -math.inf, math.inf)
    assert math.copysign(1.0, doc["negative_zero"]) == -1.0


def test_empty_and_comment_only_documents_are_empty_tables():
    assert decode_toml("") == {}
    assert decode_toml("# only a comment\n") == {}
    assert decode_toml("\n\n") == {}
    assert decode_toml("# comment\r\na = 1\r\n") == {"a": 1}


def test_decode_accepts_the_signed_64_bit_boundaries_and_rejects_beyond_them():
    limits = {"max": 2**63 - 1, "min": -(2**63)}
    assert decode_toml("max = 9223372036854775807\nmin = -9223372036854775808") == limits
    for source in (
        "max = 9223372036854775808",
        "min = -9223372036854775809",
        "hex = 0x8000000000000000",
        "deep = {list = [0, 9223372036854775808]}",
    ):
        with pytest.raises(TomlParseError, match="signed 64-bit range") as caught:
            decode_toml(source)
        assert caught.value.source == "<memory>"


def test_out_of_range_integer_names_its_pointer_and_source():
    with pytest.raises(TomlParseError, match=r"pointer '/deep/list/1'"):
        decode_toml("ok = 1\ndeep = {list = [0, 9223372036854775808]}")
    with pytest.raises(TomlParseError, match=r"big.toml: .*pointer '/n'") as caught:
        decode_toml(_Chunks([b"n = 9223372036854775808"], name="big.toml"))
    assert caught.value.source == "big.toml"


def test_integer_beyond_the_interpreter_conversion_limit_is_a_parse_error():
    with pytest.raises(TomlParseError):
        decode_toml("x = " + "9" * 5000)


# --- Ownership of host data ---------------------------------------------------


def test_host_data_is_root_table_owned():
    source = {"a": [1, {"b": 2}]}
    copied = copy_toml_data(source)
    source["a"][1]["b"] = 9
    assert copied == {"a": [1, {"b": 2}]}


def test_host_data_is_copied_to_exact_builtin_containers_in_key_order():
    nested = UserDict({"b": 2})
    source = UserDict({"z": MappingProxyType({"a": (nested,)}), "a": 1})
    copied = copy_toml_data(source)
    assert list(copied) == ["z", "a"]
    assert copied == {"z": {"a": [{"b": 2}]}, "a": 1}
    assert type(copied) is dict
    assert type(copied["z"]) is dict
    assert type(copied["z"]["a"]) is list
    assert type(copied["z"]["a"][0]) is dict


_SCALAR_SUBCLASSES = [
    _Text("x"),
    _Kind.FIRST,
    _Real(1.5),
    _Stamp(1979, 5, 27, 7, 32),
    _Day(1979, 5, 27),
    _Clock(7, 32),
    _ExpandingInt(1),
    _SmugglingText("x"),
]


@pytest.mark.parametrize("value", _SCALAR_SUBCLASSES, ids=lambda value: type(value).__name__)
def test_scalar_subclasses_are_rejected_rather_than_converted(value):
    with pytest.raises(TomlParseError, match="subclass of a native TOML scalar") as caught:
        copy_toml_data({"a": {"b": [value]}})
    message = str(caught.value)
    assert "pointer '/a/b/0'" in message
    assert type(value).__name__ in message


def test_hostile_scalar_subclasses_cannot_store_an_unvalidated_value():
    # The premise: each override would change the value a later conversion saw.
    assert int(_ExpandingInt(1)) == 2**63
    assert str(_SmugglingText("x")) == "\ud800"
    # The range check must not be bypassed by a conversion that runs later.
    with pytest.raises(TomlParseError):
        copy_toml_data({"x": _ExpandingInt(1)})
    with pytest.raises(TomlParseError):
        copy_toml_data({"x": _ExpandingInt(2**63 - 1)})
    # The UTF-8 check must not be bypassed by a conversion that runs later.
    with pytest.raises(TomlParseError):
        copy_toml_data({"x": _SmugglingText("x")})
    assert copy_toml_data({"ok": [1, 2**63 - 1, "x"]}) == {"ok": [1, 2**63 - 1, "x"]}


def test_bool_stays_a_bool_and_a_datetime_keeps_its_time():
    copied = copy_toml_data(
        {"b": True, "i": 1, "dt": datetime(1979, 5, 27, 7, 32), "d": date(1979, 5, 27)}
    )
    assert [type(copied[name]) for name in ("b", "i", "dt", "d")] == [bool, int, datetime, date]
    assert copied["b"] is True
    assert copied["i"] == 1
    assert copied["dt"] == datetime(1979, 5, 27, 7, 32)
    assert copied["d"] == date(1979, 5, 27)


def test_host_integers_accept_the_signed_64_bit_boundaries():
    assert copy_toml_data({"max": 2**63 - 1, "min": -(2**63)}) == {
        "max": 2**63 - 1,
        "min": -(2**63),
    }


@pytest.mark.parametrize(
    ("source", "pointer"),
    [
        ({"x": 2**63}, "/x"),
        ({"x": -(2**63) - 1}, "/x"),
        ({"a": [{"b": [2**63]}]}, "/a/0/b/0"),
    ],
)
def test_host_integers_beyond_the_range_name_their_pointer(source, pointer):
    with pytest.raises(TomlParseError, match="signed 64-bit range") as caught:
        copy_toml_data(source)
    assert f"pointer {pointer!r}" in str(caught.value)


def test_host_floats_keep_non_finite_values_and_negative_zero():
    copied = copy_toml_data({"x": [math.nan, math.inf, -math.inf, -0.0, 1.5]})
    assert [type(value) for value in copied["x"]] == [float] * 5
    assert math.isnan(copied["x"][0])
    assert copied["x"][1:3] == [math.inf, -math.inf]
    assert math.copysign(1.0, copied["x"][3]) == -1.0


def test_host_temporal_values_keep_their_offset_and_the_local_forms_stay_local():
    zone = timezone(timedelta(hours=5, minutes=30))
    edge = _Offset(timedelta(hours=-23, minutes=-59))
    source = {
        "utc": datetime(1979, 5, 27, 7, 32, tzinfo=UTC),
        "zone": datetime(1979, 5, 27, 7, 32, tzinfo=zone),
        "edge": datetime(1979, 5, 27, 7, 32, tzinfo=edge),
        "local": datetime(1979, 5, 27, 7, 32),
        "day": date(1979, 5, 27),
        "clock": time(7, 32, 0, 250000),
    }
    copied = copy_toml_data(source)
    assert copied == source
    assert copied["utc"].utcoffset() == timedelta(0)
    assert copied["zone"].utcoffset() == timedelta(hours=5, minutes=30)
    assert copied["edge"].utcoffset() == -timedelta(hours=23, minutes=59)
    assert copied["local"].tzinfo is None
    assert copied["clock"].tzinfo is None
    for name in ("utc", "zone", "edge"):
        assert type(copied[name].tzinfo) is timezone
    assert copied["utc"].tzinfo == UTC


def test_a_copied_offset_is_a_snapshot_the_host_zone_cannot_change():
    expected = timedelta(hours=5, minutes=30)
    zone = _Offset(expected)
    copied = copy_toml_data({"at": datetime(1979, 5, 27, 7, 32, tzinfo=zone)})
    stored = copied["at"]
    assert stored == datetime(1979, 5, 27, 7, 32, tzinfo=timezone(expected))
    assert type(stored.tzinfo) is timezone
    assert type(stored.tzinfo.utcoffset(None)) is timedelta
    assert stored.tzinfo is not zone
    # A different offset, one TOML cannot express, and no offset at all.
    for later in (timedelta(hours=9), expected + timedelta(seconds=15), None):
        zone.offset = later
        assert stored.utcoffset() == expected
        assert stored.tzinfo.utcoffset(None) == expected


def test_a_decoded_offset_is_a_fixed_offset_zone():
    for text, expected in (
        ("at = 1979-05-27T07:32:00Z", UTC),
        ("at = 1979-05-27T07:32:00.5+05:30", timezone(timedelta(hours=5, minutes=30))),
        ("at = 1979-05-27T07:32:00-23:59", timezone(-timedelta(hours=23, minutes=59))),
    ):
        stored = decode_toml(text)["at"]
        assert type(stored.tzinfo) is timezone
        assert type(stored.tzinfo.utcoffset(None)) is timedelta
        assert stored.tzinfo == expected
    assert decode_toml("at = 1979-05-27T07:32:00")["at"].tzinfo is None


_UNREPRESENTABLE_OFFSETS = [
    (timedelta(seconds=15), "sub-minute UTC offset"),
    (-timedelta(microseconds=1), "sub-minute UTC offset"),
    (timedelta(hours=5, minutes=30, seconds=15), "sub-minute UTC offset"),
    (timedelta(hours=24), "beyond the TOML range"),
    (-timedelta(hours=24), "beyond the TOML range"),
]


@pytest.mark.parametrize("kind", [_LyingDelta, _TouchyDelta], ids=lambda k: k.__name__)
@pytest.mark.parametrize(("offset", "reason"), _UNREPRESENTABLE_OFFSETS)
def test_a_timedelta_subclass_cannot_bypass_the_offset_checks(kind, offset, reason):
    value = datetime(1979, 5, 27, 7, 32, tzinfo=_Offset(_delta_of(kind, offset)))
    with pytest.raises(TomlParseError, match=reason) as caught:
        copy_toml_data({"at": value})
    assert "pointer '/at'" in str(caught.value)


def test_a_lying_timedelta_subclass_really_does_defeat_the_plain_checks():
    # The premise of the test above: on its own, such an offset passes.
    lying = _LyingDelta(0)
    assert lying == timedelta(days=1)
    assert hash(lying) == 0
    for offset, _ in _UNREPRESENTABLE_OFFSETS:
        host = _delta_of(_LyingDelta, offset)
        assert host % timedelta(minutes=1) == timedelta(0)
        assert not host >= timedelta(hours=24) and not host <= -timedelta(hours=24)


def test_timedelta_guard_sentinels_fail_if_consulted():
    # Every refusing override delegates to the same helper; prove it refuses.
    with pytest.raises(AssertionError, match="__add__"):
        _TouchyDelta.__add__(_TouchyDelta(), timedelta(0))


def test_a_valid_offset_from_a_timedelta_subclass_is_stored_as_an_exact_timedelta():
    expected = timedelta(hours=5, minutes=30)
    for kind in (_LyingDelta, _TouchyDelta):
        host = _delta_of(kind, expected)
        value = datetime(1979, 5, 27, 7, 32, tzinfo=_Offset(host))
        stored = copy_toml_data({"at": value})["at"]
        assert type(stored.tzinfo) is timezone
        # An exact built-in offset, not the host's object with its own state.
        assert type(stored.tzinfo.utcoffset(None)) is timedelta
        assert stored.tzinfo.utcoffset(None) is not host
        assert stored.utcoffset() == expected
        assert stored == datetime(1979, 5, 27, 7, 32, tzinfo=timezone(expected))


def test_host_offset_keeps_the_fold_choice_of_an_ambiguous_local_time():
    zone = _AmbiguousZone()
    early = datetime(2026, 10, 25, 2, 30, tzinfo=zone)
    late = early.replace(fold=1)
    copied = copy_toml_data({"early": early, "late": late})
    assert copied["early"].utcoffset() == timedelta(hours=2)
    assert copied["late"].utcoffset() == timedelta(hours=1)


@pytest.mark.parametrize(
    "error",
    [ValueError("bad zone"), OverflowError("offset overflow"), TypeError("not numeric")],
    ids=lambda error: type(error).__name__,
)
def test_a_host_offset_failure_becomes_a_toml_parse_error_at_the_exact_pointer(error):
    value = datetime(1979, 5, 27, 7, 32, tzinfo=_RaisingZone(error))
    with pytest.raises(TomlParseError, match="UTC offset could not be determined") as caught:
        copy_toml_data({"rows": [value]})
    assert "pointer '/rows/0'" in str(caught.value)
    assert caught.value.__cause__ is error


def test_a_host_offset_failure_does_not_swallow_unrelated_exceptions():
    error = RuntimeError("broken zone")
    value = datetime(1979, 5, 27, 7, 32, tzinfo=_RaisingZone(error))
    with pytest.raises(RuntimeError, match="broken zone"):
        copy_toml_data({"at": value})


def test_aware_times_are_rejected_at_their_pointer():
    with pytest.raises(TomlParseError, match="offset time") as caught:
        copy_toml_data({"x": {"y": [time(7, 32, tzinfo=UTC)]}})
    assert "pointer '/x/y/0'" in str(caught.value)


@pytest.mark.parametrize(
    "offset",
    [
        timedelta(hours=5, minutes=30, seconds=15),
        timedelta(hours=5, minutes=30, microseconds=1),
        -timedelta(hours=5, minutes=30, seconds=15),
    ],
)
def test_sub_minute_offsets_are_rejected(offset):
    value = datetime(1979, 5, 27, 7, 32, tzinfo=_Offset(offset))
    with pytest.raises(TomlParseError, match="sub-minute UTC offset") as caught:
        copy_toml_data({"at": value})
    assert "pointer '/at'" in str(caught.value)


@pytest.mark.parametrize("offset", [timedelta(hours=24), -timedelta(hours=24), timedelta(days=2)])
def test_offsets_beyond_the_toml_range_are_rejected(offset):
    value = datetime(1979, 5, 27, 7, 32, tzinfo=_Offset(offset))
    with pytest.raises(TomlParseError, match="beyond the TOML range") as caught:
        copy_toml_data({"at": value})
    assert "pointer '/at'" in str(caught.value)


@pytest.mark.parametrize("offset", [None, 0, "01:00"])
def test_an_aware_datetime_without_a_numeric_offset_is_rejected(offset):
    value = datetime(1979, 5, 27, 7, 32, tzinfo=_Offset(offset))
    with pytest.raises(TomlParseError, match="no numeric UTC offset") as caught:
        copy_toml_data({"at": value})
    assert "pointer '/at'" in str(caught.value)


@pytest.mark.parametrize(
    "value",
    [None, Decimal("1"), b"bytes", {1, 2}, frozenset({1}), complex(1, 2), object(), range(3)],
)
def test_unsupported_host_values_are_rejected_at_their_pointer(value):
    for source, pointer in ({"x": value}, "/x"), ({"x": {"y": [value]}}, "/x/y/0"):
        with pytest.raises(TomlParseError, match="unsupported native TOML value") as caught:
            copy_toml_data(source)
        message = str(caught.value)
        assert f"pointer {pointer!r}" in message
        assert type(value).__name__ in message


@pytest.mark.parametrize("value", [[], [1], ("a",), "text", 1, None, True, 1.5])
def test_the_root_must_be_a_table(value):
    with pytest.raises(TomlParseError, match="must be a table") as caught:
        copy_toml_data(value)
    message = str(caught.value)
    assert type(value).__name__ in message
    assert "at pointer ''" in message


@pytest.mark.parametrize(
    ("value", "type_name", "table"),
    [
        ({1: "x"}, "int", "''"),
        ({True: "x"}, "bool", "''"),
        ({None: "x"}, "NoneType", "''"),
        ({(1, 2): "x"}, "tuple", "''"),
        ({"a": {2: "x"}}, "int", "'/a'"),
        ({"a": [{3: "x"}]}, "int", "'/a/0'"),
        ({"a/b": {"~": {4: "x"}}}, "int", "'/a~1b/~0'"),
    ],
)
def test_non_string_keys_are_rejected_with_their_type_and_table(value, type_name, table):
    with pytest.raises(TomlParseError, match="key must be a string") as caught:
        copy_toml_data(value)
    message = str(caught.value)
    assert type_name in message
    assert f"in the table at pointer {table}" in message


def test_a_string_subclass_key_is_rejected_with_its_table_pointer():
    with pytest.raises(
        TomlParseError, match="must be an exact str, not a _Text subclass"
    ) as caught:
        copy_toml_data({"a": [{"b": 1, _Text("c"): 2}]})
    assert "in the table at pointer '/a/0'" in str(caught.value)


def test_surrogate_strings_and_keys_are_rejected_and_non_ascii_text_is_kept():
    assert copy_toml_data({"x": "caf\u00e9 \U0001f600"}) == {"x": "caf\u00e9 \U0001f600"}
    with pytest.raises(TomlParseError, match="not valid UTF-8") as caught:
        copy_toml_data({"x": {"y": ["\ud800"]}})
    assert "pointer '/x/y/0'" in str(caught.value)
    with pytest.raises(TomlParseError, match="not valid UTF-8") as caught:
        copy_toml_data({"ok": 1, "a": {"\udfff": 1}})
    assert "pointer '/a'" in str(caught.value)
    with pytest.raises(TomlParseError, match="not valid UTF-8") as caught:
        copy_toml_data({"\ud800": 1})
    assert "pointer ''" in str(caught.value)


def test_a_container_that_contains_itself_is_rejected_at_its_own_pointer():
    table = {}
    table["self"] = table
    array = []
    array.append(array)
    # The budget turns a lost cycle check into a prompt limit error, not a hang.
    limits = TomlLimits(max_values=25)
    for source, repeated in ((table, ""), ({"x": table}, "/x"), ({"x": array}, "/x")):
        with pytest.raises(TomlParseError, match="is its own ancestor") as caught:
            copy_toml_data(source, limits=limits)
        assert f"pointer {repeated!r}" in str(caught.value)


def test_a_cycle_back_to_a_deeper_ancestor_names_that_ancestor():
    limits = TomlLimits(max_values=25)
    inner = {}
    inner["back"] = inner
    with pytest.raises(TomlParseError, match="is its own ancestor") as caught:
        copy_toml_data({"outer": {"a/b": {"~key": inner}}}, limits=limits)
    assert "pointer '/outer/a~1b/~0key'" in str(caught.value)

    array = []
    array.append([[array]])
    with pytest.raises(TomlParseError, match="is its own ancestor") as caught:
        copy_toml_data({"items": array}, limits=limits)
    assert "pointer '/items'" in str(caught.value)

    back = {}
    back["root"] = back
    with pytest.raises(TomlParseError, match="is its own ancestor") as caught:
        copy_toml_data({"anything": [[back]]}, limits=limits)
    assert "pointer '/anything/0/0'" in str(caught.value)


def test_a_cycle_through_a_tuple_is_detected():
    array = []
    array.append((array,))
    with pytest.raises(TomlParseError, match="is its own ancestor") as caught:
        copy_toml_data({"x": array}, limits=TomlLimits(max_values=25))
    assert "pointer '/x'" in str(caught.value)


def test_shared_acyclic_containers_are_copied_independently():
    shared = [1]
    table = {"left": shared, "right": shared}
    copied = copy_toml_data(table)
    assert copied == {"left": [1], "right": [1]}
    assert copied["left"] is not copied["right"]
    shared.append(2)
    assert copied == {"left": [1], "right": [1]}


# --- Structural budgets -------------------------------------------------------


def test_structural_budgets_are_deterministic():
    with pytest.raises(TomlLimitError, match="max_values=2"):
        decode_toml("a = 1\nb = 2\nc = 3\n", limits=TomlLimits(max_values=2))
    with pytest.raises(TomlLimitError, match="max_depth=1"):
        decode_toml("[a.b]\nc = 1\n", limits=TomlLimits(max_depth=1))
    with pytest.raises(TomlLimitError, match="max_bytes=4"):
        decode_toml("a = 1", limits=TomlLimits(max_bytes=4))


def test_limits_may_be_passed_positionally():
    with pytest.raises(TomlLimitError, match="max_values=1"):
        decode_toml("a = 1", TomlLimits(max_values=1))
    assert decode_toml("a = 1", TomlLimits(max_values=2)) == {"a": 1}
    assert copy_toml_data({"a": 1}, TomlLimits(max_values=2)) == {"a": 1}


def test_depth_budget_counts_the_root_table_at_depth_one():
    assert decode_toml("a = 1", limits=TomlLimits(max_depth=2)) == {"a": 1}
    assert decode_toml("[a]\nb = 1", limits=TomlLimits(max_depth=3)) == {"a": {"b": 1}}
    assert decode_toml("a = [1]", limits=TomlLimits(max_depth=3)) == {"a": [1]}
    with pytest.raises(TomlLimitError, match=r"max_depth=1.*pointer '/a'"):
        decode_toml("a = 1", limits=TomlLimits(max_depth=1))
    with pytest.raises(TomlLimitError, match=r"max_depth=2.*pointer '/a/0'"):
        decode_toml("a = [1]", limits=TomlLimits(max_depth=2))
    with pytest.raises(TomlLimitError, match=r"max_depth=2.*pointer '/a/b'"):
        decode_toml("[a]\nb = 1\n", limits=TomlLimits(max_depth=2))


def test_value_budget_counts_every_value_but_not_keys():
    assert decode_toml("", limits=TomlLimits(max_values=1)) == {}
    assert decode_toml("a = 1", limits=TomlLimits(max_values=2)) == {"a": 1}
    assert decode_toml("a = [1, 2]", limits=TomlLimits(max_values=4)) == {"a": [1, 2]}
    assert decode_toml("a = {}", limits=TomlLimits(max_values=2)) == {"a": {}}
    with pytest.raises(TomlLimitError, match=r"max_values=1.*pointer '/a'"):
        decode_toml("a = 1", limits=TomlLimits(max_values=1))
    with pytest.raises(TomlLimitError, match=r"max_values=3.*pointer '/a/1'"):
        decode_toml("a = [1, 2]", limits=TomlLimits(max_values=3))


def test_budgets_report_the_first_offence_in_document_order():
    with pytest.raises(TomlLimitError, match=r"max_values=2.*pointer '/a'"):
        decode_toml("z = 1\na = 2\nm = 3\n", limits=TomlLimits(max_values=2))
    with pytest.raises(TomlLimitError, match=r"max_values=4.*pointer '/a/1/0'"):
        decode_toml("a = [1, [2]]\nb = 3\n", limits=TomlLimits(max_values=4))
    with pytest.raises(TomlLimitError, match=r"max_depth=3.*pointer '/a/b/c'"):
        decode_toml("[a.b.c]\nd = 1\n[z.y.x.w]\nv = 1\n", limits=TomlLimits(max_depth=3))
    with pytest.raises(TomlLimitError, match=r"max_depth=3.*pointer '/a/0/0'"):
        decode_toml("a = [[1]]\nb = [[1]]", limits=TomlLimits(max_depth=3))


def test_host_data_obeys_the_depth_and_value_budgets_but_has_no_bytes():
    assert copy_toml_data({"a": [1]}, limits=TomlLimits(max_depth=3, max_values=3)) == {"a": [1]}
    assert copy_toml_data({"a": 1}, limits=TomlLimits(max_bytes=1)) == {"a": 1}
    assert copy_toml_data({}, limits=TomlLimits(max_values=1)) == {}
    with pytest.raises(TomlLimitError, match=r"max_depth=2.*pointer '/a/0'"):
        copy_toml_data({"a": [1]}, limits=TomlLimits(max_depth=2))
    with pytest.raises(TomlLimitError, match=r"max_values=2.*pointer '/b'"):
        copy_toml_data({"a": 1, "b": 2}, limits=TomlLimits(max_values=2))


def test_parser_supported_nesting_is_cut_at_the_configured_depth():
    depth = 40
    text = "x = " + "[" * depth + "1" + "]" * depth
    assert decode_toml(text) == tomllib.loads(text)
    for smaller in (8, 1):
        with pytest.raises(TomlLimitError, match=f"max_depth={smaller}") as caught:
            decode_toml(text, limits=TomlLimits(max_depth=smaller))
        assert "pointer '/x" in str(caught.value)
    with pytest.raises(TomlLimitError, match="max_values=12"):
        decode_toml(text, limits=TomlLimits(max_values=12))


def test_host_parser_recursion_limit_becomes_a_toml_limit_error(monkeypatch):
    def exhaust_stack(text):
        raise RecursionError("maximum recursion depth exceeded while parsing TOML")

    monkeypatch.setattr(tomllib, "loads", exhaust_stack)
    with pytest.raises(TomlLimitError) as caught:
        decode_toml("a = 1")
    assert isinstance(caught.value.__cause__, RecursionError)


def test_a_parser_value_error_that_is_not_a_decode_error_is_still_a_parse_error(monkeypatch):
    failure = ValueError("Exceeds the limit for integer string conversion")

    def fail(text):
        raise failure

    monkeypatch.setattr(tomllib, "loads", fail)
    with pytest.raises(TomlParseError) as caught:
        decode_toml("a = 1")
    assert caught.value.__cause__ is failure
    assert (caught.value.line, caught.value.column) == (None, None)


# --- Malformed text, duplicates, and positions ---------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "x = ",
        "x\n",
        "= 1",
        "x = 1 y = 2",
        "x = tru",
        "x = [1,",
        "x = {a = 1",
        "x = 007",
        "[a.b\n",
        "x = 'unterminated",
        'x = "unterminated',
        'x = "\\q"',
        'x = "\\uD800"',
        "x = 1988-02-30",
        "x = 1\n[]",
        "x = ,",
        "x = 1979-05-27T07:32:00+24:00",
        "# comment with a control \x07 character",
        "x = 07:60:00",
        "x = 1\rx = 2",
    ],
)
def test_malformed_toml_is_a_parse_error(source):
    with pytest.raises(TomlParseError) as caught:
        decode_toml(source)
    assert isinstance(caught.value.__cause__, ValueError)


@pytest.mark.parametrize(
    "source",
    [
        "a = 1\na = 2",
        "[a]\n[a]",
        "a = {b = 1, b = 2}",
        "[a]\nb = 1\n[a.b]\nc = 2",
        "a.b = 1\na.b.c = 2",
        "a = 1\n[a]",
        "[[a]]\n[a]",
    ],
)
def test_duplicate_keys_and_redefined_tables_are_parse_errors(source):
    with pytest.raises(TomlParseError) as caught:
        decode_toml(source)
    assert isinstance(caught.value.__cause__, tomllib.TOMLDecodeError)


def test_a_byte_order_mark_is_not_stripped():
    for source in (b"\xef\xbb\xbfa = 1", "\ufeffa = 1", _BytesIO(b"\xef\xbb\xbfa = 1")):
        with pytest.raises(TomlParseError):
            decode_toml(source)


def test_parse_errors_retain_the_source_name_and_the_parser_cause():
    with pytest.raises(TomlParseError) as caught:
        decode_toml(_Chunks([b"a = 1\nb = "], name="config.toml"))
    error = caught.value
    assert error.source == "config.toml"
    assert str(error).startswith("config.toml: ")
    assert isinstance(error.__cause__, tomllib.TOMLDecodeError)


def test_anonymous_sources_report_the_memory_source_without_a_name_prefix():
    anonymous = (
        "a = ",
        b"a = ",
        bytearray(b"a = "),
        memoryview(b"a = "),
        _BytesIO(b"a = "),
        _TextIO("a = "),
        _Chunks([b"a = "], name=None),
    )
    for source in anonymous:
        with pytest.raises(TomlParseError) as caught:
            decode_toml(source)
        assert caught.value.source == "<memory>"
        assert not str(caught.value).startswith("<memory>")


def _decode_failure(text):
    """Return the genuine ``TOMLDecodeError`` the parser raises for *text*."""
    with pytest.raises(tomllib.TOMLDecodeError) as caught:
        tomllib.loads(text)
    return caught.value


def test_parse_error_keeps_the_position_the_parser_exposes(monkeypatch):
    # Set the attributes an exposing interpreter provides; constructing the
    # error directly is deprecated where those attributes exist.
    failure = _decode_failure("a = 1\nb = ")
    failure.lineno, failure.colno = 3, 7

    def fail(text):
        raise failure

    monkeypatch.setattr(tomllib, "loads", fail)
    with pytest.raises(TomlParseError) as caught:
        decode_toml("a = 1")
    assert (caught.value.line, caught.value.column) == (3, 7)


def test_real_parser_positions_are_absent_or_a_pair_of_positive_integers():
    for source in ("a = 1\nb = ", "[a]\n[a]", b"x = [1,"):
        with pytest.raises(TomlParseError) as caught:
            decode_toml(source)
        line, column = caught.value.line, caught.value.column
        assert (line, column) == (None, None) or (
            isinstance(line, int) and isinstance(column, int) and line >= 1 and column >= 1
        )


# --- Strict UTF-8 -------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"s = '\xff'",
        b"a = \x80",
        b"\xc3",
        b"s = '\xc3\xa9\xff'",
        b"s = '\xc0\xaf'",
        b"s = '\xed\xa0\x80'",
        b"s = '\xf4\x90\x80\x80'",
    ],
)
def test_invalid_utf8_is_a_parse_error(raw):
    for source in (raw, bytearray(raw), memoryview(raw), _Chunks([raw[:2], raw[2:]])):
        with pytest.raises(TomlParseError, match="valid UTF-8") as caught:
            decode_toml(source)
        assert isinstance(caught.value.__cause__, UnicodeDecodeError)


def test_unencodable_text_is_a_parse_error():
    for source in ("s = '\ud800'", _TextIO("s = '\ud800'"), _TextChunks(["s = ", "'\udfff'"])):
        with pytest.raises(TomlParseError, match="valid UTF-8") as caught:
            decode_toml(source)
        assert isinstance(caught.value.__cause__, UnicodeEncodeError)


def test_every_source_form_decodes_the_same_table():
    text = 'a = 1\ns = "\u00e9"\n'
    raw = text.encode("utf-8")
    expected = {"a": 1, "s": "\u00e9"}
    split = raw.index(b"\xc3") + 1
    sources = (
        text,
        raw,
        bytearray(raw),
        memoryview(raw),
        _BytesIO(raw),
        _TextIO(text),
        _Chunks([raw[:split], raw[split:]]),
        _TextChunks([text[:4], text[4:]]),
    )
    for source in sources:
        assert decode_toml(source) == expected


def test_decode_rejects_non_source_objects():
    for source in (42, ["not", "a", "source"], _Unreadable()):
        with pytest.raises(TypeError, match="TOML source"):
            decode_toml(source)


def test_mixed_stream_chunk_types_are_rejected():
    with pytest.raises(TomlParseError, match="mixes text and bytes"):
        decode_toml(_Chunks([b"a = ", "1"]))
    with pytest.raises(TomlParseError, match="mixes text and bytes"):
        decode_toml(_Chunks(["a = ", b"1"]))


def test_unsupported_stream_chunk_is_rejected():
    with pytest.raises(TomlParseError, match="unsupported chunk type: NoneType"):
        decode_toml(_Chunks([b"a = ", None]))
    assert decode_toml(_Chunks([b"a = 1"])) == {"a": 1}


# --- Byte budget --------------------------------------------------------------


def test_byte_budget_accepts_an_exact_boundary_for_every_buffer_form():
    for source in (
        "a = 1",
        b"a = 1",
        bytearray(b"a = 1"),
        memoryview(b"a = 1"),
        _Chunks([b"a = 1"]),
    ):
        assert decode_toml(source, limits=TomlLimits(max_bytes=5)) == {"a": 1}
    for source in (bytearray(b"a = 1"), memoryview(b"a = 1")):
        with pytest.raises(TomlLimitError, match="max_bytes=4"):
            decode_toml(source, limits=TomlLimits(max_bytes=4))


def test_byte_budget_counts_utf8_bytes_for_text():
    text = 's = "\u00e9"'
    assert len(text) == 7 and len(text.encode("utf-8")) == 8
    assert decode_toml(text, limits=TomlLimits(max_bytes=8)) == {"s": "\u00e9"}
    for source in (text, _TextIO(text), _TextChunks(["s = ", '"\u00e9"'])):
        with pytest.raises(TomlLimitError, match="max_bytes=7"):
            decode_toml(source, limits=TomlLimits(max_bytes=7))


def test_byte_budget_is_checked_before_bytes_are_decoded_or_parsed():
    for source in (b"\xff\xff\xff\xff\xff", _Chunks([b"\xff\xff\xff\xff\xff"])):
        with pytest.raises(TomlLimitError, match="max_bytes=4"):
            decode_toml(source, limits=TomlLimits(max_bytes=4))


def test_byte_budget_never_reads_more_than_one_byte_past_the_limit():
    raw = b"a = 1\n# trailing"
    stream = _single_bytes(raw)
    with pytest.raises(TomlLimitError, match="max_bytes=4"):
        decode_toml(stream, limits=TomlLimits(max_bytes=4))
    # The first request is text-safe because the stream's kind is unknown;
    # afterwards a byte stream is asked for exactly what remains.
    assert stream.sizes == [2, 4, 3, 2, 1]
    assert stream.remaining == len(raw) - 5


def test_a_stream_exactly_at_the_limit_is_probed_once_for_end_of_input():
    stream = _Chunks([b"a = 1"])
    assert decode_toml(stream, limits=TomlLimits(max_bytes=5)) == {"a": 1}
    assert stream.sizes == [2, 4, 1]


def test_unlimited_streams_are_read_in_equal_chunks():
    stream = _Chunks([b"a = ", b"1"])
    assert decode_toml(stream) == {"a": 1}
    assert len(set(stream.sizes)) == 1 and stream.sizes[0] >= len(b"a = 1")
    assert decode_toml(_TextChunks(["a = ", "1"])) == {"a": 1}


def test_text_over_the_byte_budget_is_rejected_before_it_is_encoded():
    # A character is at least one byte, so the character count alone settles
    # both of these without encoding megabytes first.
    for text in ("a = 1 #" + "x" * (2 << 20), "\u00e9" * (2 << 20)):
        assert _peak_bytes_rejecting(text) < _TRIVIAL_ALLOCATION


def test_buffers_over_the_byte_budget_are_rejected_before_they_are_copied():
    raw = bytes(2 << 20)
    for source in (bytearray(raw), memoryview(raw)):
        assert _peak_bytes_rejecting(source) < _TRIVIAL_ALLOCATION


def _assert_allocation_ceiling_with_a_baseline():
    # A traced allocation held across the measurement is baseline, not cost.
    # Before the baseline was subtracted, this 256 KiB object alone exceeded
    # the ceiling even though the rejected input is never copied.
    tracing = tracemalloc.is_tracing()
    if tracing:
        tracemalloc.stop()
    tracemalloc.start()
    try:
        held = bytearray(_TRIVIAL_ALLOCATION * 4)
        assert _peak_bytes_rejecting("a = 1 #" + "x" * (2 << 20)) < _TRIVIAL_ALLOCATION
        assert held
    finally:
        tracemalloc.stop()
        if tracing:
            tracemalloc.start()


def test_allocation_ceiling_excludes_tracing_that_was_already_running():
    _assert_allocation_ceiling_with_a_baseline()


def test_allocation_ceiling_restores_tracing_that_was_already_running():
    tracemalloc.start()
    try:
        _assert_allocation_ceiling_with_a_baseline()
        assert tracemalloc.is_tracing()
    finally:
        tracemalloc.stop()


@contextmanager
def _preserving_tracing():
    """Trace the block and leave ambient tracing exactly as it was found."""
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        yield
    finally:
        if not tracing:
            tracemalloc.stop()


def _binary_parse_peak(source):
    # This is the aggregate parse peak for a mutable binary source. The exact
    # built-in bytes copy is measured separately below, because the parser's
    # own allocations are part of this figure.
    with _preserving_tracing():
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        assert decode_toml(source) == {"a": 1}
        peak = tracemalloc.get_traced_memory()[1] - baseline
    return peak, len(source)


def test_a_mutable_binary_source_parse_peak_stays_within_input_scale():
    raw = b"a = 1\n# " + b"x" * (256 * 1024)
    peak, size = _binary_parse_peak(bytearray(raw))
    assert size < peak < 5 * size


def test_mutable_binary_parse_peak_works_under_existing_tracing():
    raw = b"a = 1\n# " + b"x" * (256 * 1024)
    with _preserving_tracing():
        peak, size = _binary_parse_peak(bytearray(raw))
        assert tracemalloc.is_tracing()
    assert size < peak < 5 * size


def test_preserving_tracing_context_starts_and_stops_only_its_own_tracer(monkeypatch):
    calls = []
    monkeypatch.setattr(tracemalloc, "is_tracing", lambda: False)
    monkeypatch.setattr(tracemalloc, "start", lambda: calls.append("start"))
    monkeypatch.setattr(tracemalloc, "stop", lambda: calls.append("stop"))
    with _preserving_tracing():
        assert calls == ["start"]
    assert calls == ["start", "stop"]

    calls.clear()
    monkeypatch.setattr(tracemalloc, "is_tracing", lambda: True)
    with _preserving_tracing():
        assert calls == []
    assert calls == []


def _assert_exact_bytes_copy(monkeypatch):
    # A passing max_bytes accepts the exact built-in buffer. The capture hook
    # stops before tomllib, so this peak covers source materialization only:
    # the checked bytes(view) copy plus the decoded text. The aggregate parse
    # peak is measured separately below. The caller owns tracing.
    raw = b"a = 1\n# " + b"x" * (256 * 1024)
    limits = TomlLimits(max_bytes=len(raw))
    tracemalloc.reset_peak()
    read_baseline = tracemalloc.get_traced_memory()[0]
    readings = []

    def capture(text):
        readings.append((len(text), tracemalloc.get_traced_memory()[1] - read_baseline))
        return {"text_bytes": len(text)}

    with monkeypatch.context() as patched:
        patched.setattr(toml_values_module.tomllib, "loads", capture)
        assert decode_toml(raw, limits=limits) == {"text_bytes": len(raw)}

    text_bytes, materialized_peak = readings[0]
    assert text_bytes == len(raw)
    copy_cost = materialized_peak - text_bytes
    assert len(raw) <= copy_cost < 2 * len(raw), (
        len(raw),
        read_baseline,
        materialized_peak,
        text_bytes,
    )

    tracemalloc.reset_peak()
    parse_baseline = tracemalloc.get_traced_memory()[0]
    assert decode_toml(raw, limits=limits) == {"a": 1}
    parse_peak = tracemalloc.get_traced_memory()[1] - parse_baseline
    assert 2 * len(raw) <= parse_peak < 5 * len(raw), (
        len(raw),
        parse_baseline,
        parse_peak,
    )


def test_exact_bytes_source_pays_one_checked_copy_before_parsing(monkeypatch):
    with _preserving_tracing():
        _assert_exact_bytes_copy(monkeypatch)


def test_exact_bytes_copy_measurement_leaves_ambient_tracing_running(monkeypatch):
    with _preserving_tracing():
        held = bytearray(1024)
        assert tracemalloc.get_object_traceback(held) is not None
        _assert_exact_bytes_copy(monkeypatch)
        assert tracemalloc.is_tracing()
        # A stop/start cycle would discard the object's trace history.
        assert tracemalloc.get_object_traceback(held) is not None


def test_the_byte_budget_decides_before_in_memory_text_is_validated():
    over_budget = "\u00e9" * _BUDGET + "\ud800"
    with pytest.raises(TomlLimitError, match=f"max_bytes={_BUDGET}"):
        decode_toml(over_budget, limits=TomlLimits(max_bytes=_BUDGET))
    with pytest.raises(TomlParseError, match="valid UTF-8"):
        decode_toml(over_budget, limits=TomlLimits(max_bytes=4 * _BUDGET))


def test_a_source_subclass_cannot_misreport_its_size():
    lying = _LyingText("x")
    assert (len(lying), lying.isascii(), lying.encode()) == (1, True, b"")
    for source in (_LyingText("x = 1" + " " * 32), _LyingBytes(b"x = 1" + b" " * 32)):
        with pytest.raises(TomlLimitError, match=f"max_bytes={_BUDGET}"):
            decode_toml(source, limits=TomlLimits(max_bytes=_BUDGET))
        assert decode_toml(source) == {"x": 1}


def test_no_method_of_a_text_source_subclass_is_consulted():
    sentinel = _TouchyText("x")
    for probe in (lambda: len(sentinel), sentinel.isascii, sentinel.encode):
        with pytest.raises(AssertionError):
            probe()
    text = _TouchyText('s = "\u00e9"')
    assert decode_toml(text, limits=TomlLimits(max_bytes=8)) == {"s": "\u00e9"}
    assert decode_toml(text) == {"s": "\u00e9"}
    with pytest.raises(TomlLimitError, match="max_bytes=7"):
        decode_toml(text, limits=TomlLimits(max_bytes=7))
    # A stream may hand out a subclass chunk; it is taken whole, never measured.
    assert decode_toml(_WholeChunks(["s = ", _TouchyText('"caf\u00e9"')])) == {"s": "caf\u00e9"}


def test_a_stream_chunk_subclass_cannot_fake_the_end_of_the_stream():
    # A chunk claiming to be empty must not end the document early.
    assert decode_toml(_Chunks([_EmptyLookingBytes(b"x = 1"), b"\ny = 2"])) == {"x": 1, "y": 2}


def test_a_binary_source_is_decoded_from_its_checked_buffer():
    # Five bytes are checked; ``__bytes__`` would hand over 134 other bytes.
    source = _InflatingBytes(b"a = 1")
    assert (memoryview(source).nbytes, len(bytes(source))) == (5, 134)
    assert decode_toml(source, limits=TomlLimits(max_bytes=_BUDGET)) == {"a": 1}
    assert decode_toml(source) == {"a": 1}


def test_a_binary_source_is_capped_by_its_buffer_size():
    source = _ShrinkingBytes(b"x = 1" + b" " * 15)
    assert (memoryview(source).nbytes, len(bytes(source))) == (20, 5)
    with pytest.raises(TomlLimitError, match=f"max_bytes={_BUDGET}"):
        decode_toml(source, limits=TomlLimits(max_bytes=_BUDGET))
    assert decode_toml(source, limits=TomlLimits(max_bytes=20)) == {"x": 1}


def test_a_binary_stream_chunk_is_read_from_its_buffer():
    assert bytes(_HauntedBytes(b"")) == b"\nz = 3"
    inflated = _WholeChunks([_InflatingBytes(b"a = 1")], end=b"")
    assert decode_toml(inflated, limits=TomlLimits(max_bytes=_BUDGET)) == {"a": 1}
    # An empty-backed chunk must not contribute content either.
    haunted = _WholeChunks([b"x = 1", _HauntedBytes(b"")], end=b"")
    assert decode_toml(haunted) == {"x": 1}


def test_a_binary_stream_chunk_cannot_signal_a_false_end_of_input():
    assert bytes(_EmptyingBytes(b"x = 1")) == b""
    stream = _WholeChunks([_EmptyingBytes(b"x = 1"), b"\ny = 2"], end=b"")
    assert decode_toml(stream) == {"x": 1, "y": 2}
    # A genuinely empty chunk still ends the stream.
    assert decode_toml(_WholeChunks([b"x = 1", b""], end=b"")) == {"x": 1}


def test_a_binary_stream_chunk_is_charged_for_its_buffer_size():
    stream = _WholeChunks([_ShrinkingBytes(b"x = 1" + b" " * 15)], end=b"")
    with pytest.raises(TomlLimitError, match=f"max_bytes={_BUDGET}"):
        decode_toml(stream, limits=TomlLimits(max_bytes=_BUDGET))


def test_a_text_stream_exactly_at_the_limit_is_still_probed_for_one_more_character():
    assert decode_toml(_TextIO("a = 1"), limits=TomlLimits(max_bytes=5)) == {"a": 1}
    with pytest.raises(TomlLimitError, match="max_bytes=5"):
        decode_toml(_TextIO("a = 1x"), limits=TomlLimits(max_bytes=5))


def test_a_text_stream_is_consumed_only_up_to_the_character_that_overflows():
    cases = (
        ('s = "' + "\U0001f600" * 12, 10),
        ("\U0001f600" * 12, 4),
        ("\u00e9" * 12, 7),
        ("a = 1" + "b" * 12, 9),
    )
    for text, cap in cases:
        stream = _TextIO(text)
        with pytest.raises(TomlLimitError, match=f"max_bytes={cap}"):
            decode_toml(stream, limits=TomlLimits(max_bytes=cap))
        consumed = text[: len(text) - len(stream.read())]
        consumed_bytes = len(consumed.encode("utf-8"))
        # At most one character past the budget: the one that proves overflow.
        assert cap < consumed_bytes <= cap + 4
        assert len(consumed[:-1].encode("utf-8")) <= cap


def test_text_stream_requests_cannot_overflow_by_more_than_one_character():
    stream = _TextChunks(["s = ", '"\U0001f600\U0001f600\U0001f600"'])
    with pytest.raises(TomlLimitError, match="max_bytes=10"):
        decode_toml(stream, limits=TomlLimits(max_bytes=10))
    assert stream.sizes == [3, 2, 2, 1]
