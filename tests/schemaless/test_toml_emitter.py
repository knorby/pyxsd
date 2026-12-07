"""Deterministic native TOML spelling and semantic round trips."""

import math
import sys
import tomllib
from collections import UserDict
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from enum import IntEnum
from typing import cast

import pytest

from pyxsd.schemaless import NativeTomlValue, TomlParseError
from pyxsd.schemaless.toml_values import decode_toml, encode_toml


def test_toml_output_is_sorted_and_semantically_round_trips():
    value: dict[str, NativeTomlValue] = {
        "z": [1, True, {"a/b": "x"}],
        "a key": {"empty": {}, "items": []},
        "published": datetime(1979, 5, 27, 7, 32, tzinfo=UTC),
        "negative_zero": -0.0,
    }
    first = encode_toml(value)
    assert first == encode_toml(value) == encode_toml(dict(reversed(value.items())))
    assert first == (
        '"a key" = {empty = {}, items = []}\n'
        "negative_zero = -0.0\n"
        "published = 1979-05-27T07:32:00Z\n"
        'z = [1, true, {"a/b" = "x"}]\n'
    )
    assert decode_toml(first) == value
    decoded = tomllib.loads(first)
    assert decoded == value
    assert decoded["z"][1] is True
    assert math.copysign(1.0, decoded["negative_zero"]) == -1.0


def test_empty_root_has_no_newline():
    text = encode_toml({})
    assert text == ""
    assert tomllib.loads(text) == {}


def test_keys_are_sorted_by_code_point_and_quoted_only_when_needed():
    value: dict[str, NativeTomlValue] = {
        "雪": 8,
        "a.b": 6,
        "a-B_9": 5,
        "42": 3,
        "A": 4,
        'a"\\\t\x7f': 7,
        "": 1,
        "\x01": 2,
    }
    text = encode_toml(value)
    assert text == (
        '"" = 1\n'
        '"\\u0001" = 2\n'
        "42 = 3\n"
        "A = 4\n"
        '"a\\"\\\\\\t\\u007F" = 7\n'
        "a-B_9 = 5\n"
        '"a.b" = 6\n'
        '"雪" = 8\n'
    )
    assert tomllib.loads(text) == value


def test_basic_strings_escape_all_toml_controls_and_keep_unicode():
    controls = "\0\x01\x02\x03\x04\x05\x06\x07\b\t\n\v\f\r"
    controls += "\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f\x7f"
    value = {"text": controls + '"\\ café 雪 🍉\u0085\u2028\ufeff'}
    text = encode_toml(value)
    assert text == (
        r'text = "\u0000\u0001\u0002\u0003\u0004\u0005\u0006\u0007\b\t\n\u000B\f\r'
        r"\u000E\u000F\u0010\u0011\u0012\u0013\u0014\u0015\u0016\u0017\u0018\u0019"
        r"\u001A\u001B\u001C\u001D\u001E\u001F\u007F\"\\ café 雪 🍉"
        '\u0085\u2028\ufeff"\n'
    )
    assert tomllib.loads(text) == value


def test_nested_inline_tables_and_mixed_arrays_keep_order_and_scalar_kinds():
    value: dict[str, NativeTomlValue] = {
        "table": {"z": [], "a": {"b": 2**63 - 1, "a": -(2**63)}},
        "array": [["", False], [], [{"z": 2, "a": 3}], {}],
    }
    text = encode_toml(value)
    assert text == (
        'array = [["", false], [], [{a = 3, z = 2}], {}]\n'
        "table = {a = {a = -9223372036854775808, b = 9223372036854775807}, z = []}\n"
    )
    decoded = tomllib.loads(text)
    assert decoded == value
    assert decoded["array"][0][1] is False
    assert type(decoded["table"]["a"]["a"]) is int


@pytest.mark.parametrize(
    ("value", "token"),
    [
        (0.0, "0.0"),
        (-0.0, "-0.0"),
        (1.0, "1.0"),
        (42.0, "42.0"),
        (1.25, "1.25"),
        (-0.125, "-0.125"),
        (0.01, "0.01"),
        (0.0001, "1e-4"),
        (1e3, "1e3"),
        (-1e16, "-1e16"),
        (1.23e20, "123e18"),
        (1.23e-7, "123e-9"),
        (1.0000000000000002, "1.0000000000000002"),
        (math.ulp(0.0), "5e-324"),
        (sys.float_info.max, "17976931348623157e292"),
    ],
)
def test_finite_float_round_trips_with_shortest_toml_float_spelling(value, token):
    text = encode_toml({"f": value})
    assert text == f"f = {token}\n"
    decoded = tomllib.loads(text)["f"]
    assert type(decoded) is float
    assert decoded.hex() == value.hex()


def test_nonfinite_values_use_toml_spellings():
    text = encode_toml({"values": [math.nan, -math.nan, math.inf, -math.inf]})
    assert text == "values = [nan, nan, inf, -inf]\n"
    first, second, positive, negative = tomllib.loads(text)["values"]
    assert math.isnan(first)
    assert math.isnan(second)
    assert positive == math.inf
    assert negative == -math.inf


@pytest.mark.parametrize(
    ("value", "token"),
    [
        (date(1, 2, 3), "0001-02-03"),
        (time(4, 5, 6), "04:05:06"),
        (time(4, 5, 6, 1), "04:05:06.000001"),
        (datetime(2024, 2, 29, 4, 5, 6), "2024-02-29T04:05:06"),
        (datetime(2024, 2, 29, 4, 5, 6, 123456), "2024-02-29T04:05:06.123456"),
        (datetime(2024, 2, 29, tzinfo=timezone(timedelta(0), "GMT")), "2024-02-29T00:00:00Z"),
        (
            datetime(2024, 2, 29, tzinfo=timezone(timedelta(minutes=1439))),
            "2024-02-29T00:00:00+23:59",
        ),
        (
            datetime(2024, 2, 29, 4, 5, 6, 1, tzinfo=timezone(timedelta(minutes=-1439))),
            "2024-02-29T04:05:06.000001-23:59",
        ),
    ],
)
def test_temporal_tokens_keep_kind_precision_and_offset(value, token):
    text = encode_toml({"when": value})
    assert text == f"when = {token}\n"
    decoded = tomllib.loads(text)["when"]
    assert type(decoded) is type(value)
    assert decoded == value
    if isinstance(value, datetime):
        assert decoded.utcoffset() == value.utcoffset()


class _Offset(tzinfo):
    def __init__(self, offset: timedelta | None, *, fold: int = 0) -> None:
        self.offset = offset
        self.fold = fold

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        assert dt is not None and dt.fold == self.fold
        return self.offset


def test_host_containers_and_offset_are_normalized_before_emission():
    offset = _Offset(timedelta(hours=5, minutes=45), fold=1)
    value = UserDict(
        {"nested": UserDict({"items": (datetime(2024, 1, 1, tzinfo=offset, fold=1),)})}
    )
    text = encode_toml(cast("Mapping[str, NativeTomlValue]", value))
    assert text == "nested = {items = [2024-01-01T00:00:00+05:45]}\n"
    assert tomllib.loads(text) == {
        "nested": {"items": [datetime(2024, 1, 1, tzinfo=timezone(timedelta(hours=5, minutes=45)))]}
    }


class _HostObject:
    def __repr__(self):
        pytest.fail("encoding called an unsupported object's repr")


class _HostKey(str):
    def __repr__(self):
        pytest.fail("encoding called a host key's repr")


class _HostInt(IntEnum):
    MEMBER = 1


def test_repr_sentinels_fail_if_emission_asks_for_them():
    # The rejection tests below prove the emitter never asks; this proves the
    # sentinels would still fail the test loudly if that changed.
    with pytest.raises(pytest.fail.Exception, match="unsupported object's repr"):
        repr(_HostObject())
    with pytest.raises(pytest.fail.Exception, match="host key's repr"):
        repr(_HostKey("bad"))


@pytest.mark.parametrize(
    ("value", "pointer", "message"),
    [
        ([], "", "must be a table"),
        ({"outer": {_HostObject(): 1}}, "/outer", "key must be a string"),
        ({"outer": {_HostKey("bad"): 1}}, "/outer", "key must be an exact str"),
        ({"outer": {"\ud800": 1}}, "/outer", "not valid UTF-8"),
        ({"outer": ["\udfff"]}, "/outer/0", "not valid UTF-8"),
        ({"a/b~c": [2**63]}, "/a~1b~0c/0", "outside the signed 64-bit range"),
        ({"outer": [_HostObject()]}, "/outer/0", "unsupported native TOML value"),
        ({"outer": [_HostInt.MEMBER]}, "/outer/0", "subclass of a native TOML scalar"),
        ({"outer": [time(1, tzinfo=UTC)]}, "/outer/0", "TOML has no offset time"),
        (
            {"outer": [datetime(2000, 1, 1, tzinfo=_Offset(None))]},
            "/outer/0",
            "no numeric UTC offset",
        ),
        (
            {"outer": [datetime(2000, 1, 1, tzinfo=_Offset(timedelta(seconds=1)))]},
            "/outer/0",
            "sub-minute UTC offset",
        ),
        (
            {"outer": [datetime(2000, 1, 1, tzinfo=_Offset(timedelta(hours=-24)))]},
            "/outer/0",
            "beyond the TOML range",
        ),
    ],
    ids=[
        "non-table-root",
        "non-string-key",
        "key-subclass",
        "surrogate-key",
        "surrogate-string",
        "large-int",
        "host-object",
        "int-enum",
        "offset-time",
        "missing-offset",
        "sub-minute-offset",
        "out-of-range-offset",
    ],
)
def test_emitter_rejects_invalid_host_data_with_exact_pointer(value, pointer, message):
    with pytest.raises(TomlParseError, match=message) as caught:
        encode_toml(value)
    assert f"pointer {pointer!r}" in str(caught.value)


def test_emitter_rejects_a_cycle_but_copies_shared_acyclic_arrays():
    shared: list[NativeTomlValue] = []
    value: dict[str, NativeTomlValue] = {"outer": [shared, shared]}
    text = encode_toml(value)
    assert text == "outer = [[], []]\n"
    assert tomllib.loads(text) == value

    shared.append(value["outer"])
    with pytest.raises(TomlParseError, match=r"cycle.*pointer '/outer'"):
        encode_toml(value)
