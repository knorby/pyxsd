"""Policies for explicitly projecting native TOML into JSON values."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal

from pyxsd.locations import DataLocation
from pyxsd.schemaless.errors import TomlProjectionError
from pyxsd.schemaless.json_values import NativeJsonValue
from pyxsd.schemaless.toml_values import NativeTomlValue, _encode_temporal
from pyxsd.schemaless.toml_xdm import _fold_toml, _TomlScalar

__all__ = ["TomlJsonProjection"]


@dataclass(frozen=True, slots=True)
class TomlJsonProjection:
    """Choose how to encode TOML values that have no native JSON equivalent.

    Each policy defaults to ``"reject"``. ``offset_datetimes="rfc3339"``
    keeps the numeric offset, using ``Z`` for UTC. ``local_temporals="iso8601"``
    encodes local date-times, dates, and times without adding an offset.
    ``non_finite="string"`` encodes non-finite floats as ``"NaN"``,
    ``"Infinity"``, or ``"-Infinity"``.

    :raises ValueError: A policy field has an unsupported value.
    """

    offset_datetimes: Literal["reject", "rfc3339"] = "reject"
    local_temporals: Literal["reject", "iso8601"] = "reject"
    non_finite: Literal["reject", "string"] = "reject"

    def __post_init__(self) -> None:
        if self.offset_datetimes not in ("reject", "rfc3339"):
            raise ValueError("offset_datetimes must be 'reject' or 'rfc3339'")
        if self.local_temporals not in ("reject", "iso8601"):
            raise ValueError("local_temporals must be 'reject' or 'iso8601'")
        if self.non_finite not in ("reject", "string"):
            raise ValueError("non_finite must be 'reject' or 'string'")


def _project_json(
    value: NativeTomlValue, source: str, policy: TomlJsonProjection
) -> NativeJsonValue:
    """Build owned JSON storage in native document order."""

    def scalar(pointer: str, member: _TomlScalar) -> NativeJsonValue:
        if isinstance(member, (date, time)):
            if isinstance(member, datetime) and member.tzinfo is not None:
                if policy.offset_datetimes == "rfc3339":
                    return _encode_temporal(member)
                remedy = 'an offset date-time requires offset_datetimes="rfc3339"'
            elif policy.local_temporals == "iso8601":
                return member.isoformat()
            else:
                remedy = 'a local temporal value requires local_temporals="iso8601"'
        elif isinstance(member, float) and not math.isfinite(member):
            if policy.non_finite == "string":
                if math.isnan(member):
                    return "NaN"
                return "Infinity" if member > 0 else "-Infinity"
            remedy = 'a non-finite float requires non_finite="string"'
        else:
            return member
        raise TomlProjectionError(
            f"cannot project TOML into JSON: {remedy}",
            location=DataLocation(source, pointer),
        )

    def table(members: dict[str, NativeJsonValue]) -> NativeJsonValue:
        return members

    def array(members: list[NativeJsonValue]) -> NativeJsonValue:
        return members

    return _fold_toml(
        value,
        "",
        scalar=scalar,
        table=table,
        array=array,
    )
