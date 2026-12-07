"""A native TOML document: owned storage, RFC 6901 reads, and XDM views.

A :class:`TomlDocument` owns one root table of the native TOML data model. It
is deliberately not an XML :class:`~pyxsd.document.Document` and not a
:class:`~pyxsd.schemaless.JsonDocument`: tables stay mappings, arrays stay
lists, and every scalar keeps its TOML kind until a view asks for another
form. No schema evaluates it, so it has no validation report.

The document owns a private copy of its table. :meth:`~TomlDocument.value_at`
and :meth:`~TomlDocument.to_data` return independent containers, so a caller
cannot change authoritative storage through a read.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pyxsd.schemaless.data_pointers import pointer_syntax, resolve_pointer
from pyxsd.schemaless.toml_values import (
    NativeTomlValue,
    TomlLimits,
    _source_name,
    _TomlSource,
    copy_toml_data,
    decode_toml,
    encode_toml,
)
from pyxsd.schemaless.toml_xdm import toml_to_xdm
from pyxsd.schemaless.types import TypePolicy
from pyxsd.xdm.values import XdmSequence


class _TomlPointerError(TypeError, ValueError):
    """An RFC 6901 pointer that cannot address a value in a TOML document.

    ``code`` is the TOML diagnostic code: ``invalid-toml-pointer`` for a pointer
    that is not a string or is not RFC 6901 syntax, and ``unknown-toml-pointer``
    for one that addresses no present table member or array member, including a
    non-canonical or out-of-range index and a step through a scalar. The message
    names TOML; the shared pointer mechanics' own text stays on the cause.

    The class derives from both ``TypeError`` and ``ValueError`` because those
    mechanics raise ``TypeError`` for a pointer that is not a string and
    ``ValueError`` for every other failure. A caller written against either
    exception therefore keeps working.
    """

    code: str

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class TomlDocument:
    """One native TOML root table with pointer, data, TOML, and XDM views.

    ``source`` is the recorded input name: a stream's string ``name``, or
    ``"<memory>"`` for anonymous text, bytes, streams, and host data. ``types``
    is the document's scalar policy; the default is
    :meth:`~pyxsd.schemaless.types.TypePolicy.native`.
    """

    _value: dict[str, NativeTomlValue]
    _types: TypePolicy
    source: str

    def __init__(
        self,
        value: Mapping[str, object],
        *,
        source: str = "<memory>",
        limits: TomlLimits | None = None,
        types: TypePolicy | None = None,
    ) -> None:
        """Build a document from host data copied into owned native storage.

        The root and every nested table must be a mapping with string keys,
        and a list or tuple becomes an array. Scalars keep their TOML kinds;
        values outside the model are rejected rather than converted. Later
        changes to *value* cannot affect the document. Only ``max_depth`` and
        ``max_values`` of *limits* apply, because host data has no input bytes.

        :raises TomlParseError: A value is outside the native TOML model. The
            message names the RFC 6901 pointer of the offending value.
        :raises TomlLimitError: The data exceeds ``max_depth`` or
            ``max_values``.
        """
        self._value = copy_toml_data(value, limits)
        self.source = source
        self._types = TypePolicy.native() if types is None else types

    @classmethod
    def _from_owned(
        cls, value: dict[str, NativeTomlValue], *, source: str, types: TypePolicy | None
    ) -> TomlDocument:
        """Wrap a table the caller has already copied and validated."""
        document = cls.__new__(cls)
        document._value = value
        document.source = source
        document._types = TypePolicy.native() if types is None else types
        return document

    @property
    def types(self) -> TypePolicy:
        """The document's scalar policy.

        The default is :meth:`~pyxsd.schemaless.types.TypePolicy.native`,
        which keeps every native TOML kind.
        """
        return self._types

    def value_at(self, pointer: str, typed: bool = False) -> Any:
        """Return the value addressed by an RFC 6901 pointer.

        The empty pointer addresses the root table. ``~0`` and ``~1`` escape
        ``~`` and ``/`` in a reference token, and an array member is addressed
        by its zero-based index. A scalar is immutable and returned as stored;
        a table or array is copied, so the caller cannot change authoritative
        storage through the read.

        ``typed=True`` selects the typed view, which under the default
        :meth:`native <pyxsd.schemaless.types.TypePolicy.native>` policy is
        this same native copy.

        A pointer failure is an instance of both ``TypeError`` and
        ``ValueError`` and carries its code as ``code``.

        :raises TypeError: *pointer* is not a string. The code is
            ``invalid-toml-pointer``.
        :raises ValueError: *pointer* is not RFC 6901 syntax
            (``invalid-toml-pointer``) or addresses no present value
            (``unknown-toml-pointer``), such as a leading-zero or append
            index, an index past the end, or a step through a scalar.
        """
        selected = self._select(pointer)
        if isinstance(selected, (dict, list)):
            return _copy_member(selected)
        return selected

    def to_data(self) -> dict[str, NativeTomlValue]:
        """Return an independent copy of the native root table.

        Tables are dictionaries, arrays are lists, and every scalar keeps its
        TOML kind: an offset date-time is aware with a fixed numeric UTC
        offset, and a local date-time, a date, or a time is naive.
        """
        return copy_toml_data(self._value)

    def to_toml(self) -> str:
        """Return deterministic TOML 1.0 text for the root table.

        Keys are sorted by Unicode code point, a nested table or array is
        written inline, and an empty table yields an empty string. The text is
        a semantic spelling, not a round trip of the source formatting:
        ``from_toml(document.to_toml()).to_data()`` equals
        ``document.to_data()``.
        """
        return encode_toml(self._value)

    def to_xdm(self) -> XdmSequence:
        """Return the root table as a one-item XDM 3.1 sequence.

        The item is an :class:`~pyxsd.xdm.values.XdmMap` with ``xs:string``
        keys, never an XML document or node. TOML has no null, so no value is
        the empty sequence. A nested table becomes a map and an array becomes
        an :class:`~pyxsd.xdm.values.XdmArray` whose members keep their
        nesting. A scalar becomes an atomic item of its exact TOML kind:
        ``xs:string``, ``xs:integer``, ``xs:double`` including ``NaN`` and the
        infinities, ``xs:boolean``, ``xs:dateTime``, ``xs:date``, or
        ``xs:time``.

        A date-time carries an offset exactly when the native value does.
        ``xs:dateTime`` admits offsets only within ±14:00, so a date-time
        whose TOML offset lies beyond that is the same instant in UTC.
        """
        return toml_to_xdm(self._value)

    def _select(self, pointer: str) -> NativeTomlValue:
        """Return the stored value at *pointer*, as a TOML diagnostic on failure."""
        try:
            selected: NativeTomlValue = resolve_pointer(self._value, pointer)
        except TypeError as exc:
            raise _TomlPointerError(
                _toml_pointer_message(exc), code="invalid-toml-pointer"
            ) from exc
        except ValueError as exc:
            reason = pointer_syntax(pointer)
            code = "invalid-toml-pointer" if reason else "unknown-toml-pointer"
            raise _TomlPointerError(_toml_pointer_message(exc), code=code) from exc
        return selected


def _toml_pointer_message(error: Exception) -> str:
    """Re-word one shared pointer failure as a TOML diagnostic.

    The shared RFC 6901 mechanics keep their JSON wording so JSON diagnostics
    stay stable. A TOML document's public message names TOML instead, and the
    original text stays reachable as the exception's cause.
    """
    return str(error).replace("JSON Pointer", "TOML pointer")


def _copy_member(value: dict[str, NativeTomlValue] | list[NativeTomlValue]) -> NativeTomlValue:
    """Return an independent copy of one owned table or array.

    Ownership is the only copier of native TOML data, and it copies a root
    table, so the member travels under a temporary key.
    """
    return copy_toml_data({"": value})[""]


def from_toml(
    source: _TomlSource, *, limits: TomlLimits | None = None, types: TypePolicy | None = None
) -> TomlDocument:
    """Decode TOML text, bytes, or a stream into a new native TOML document.

    *source* is the document itself and is never treated as a path: text is
    TOML, bytes must be strict UTF-8, and a stream is read once. Integers
    become :class:`int` within the signed 64-bit TOML range, floats are
    binary64 :class:`float` values including ``nan`` and the infinities, and
    temporal values keep their native kinds and offset presence.

    The document's :attr:`~TomlDocument.source` and its errors are named for
    the source: a stream with a string ``name`` keeps it, and every other
    source is ``"<memory>"``.

    *types* is the document's scalar policy; the default is
    :meth:`~pyxsd.schemaless.types.TypePolicy.native`, which preserves every
    native TOML kind.

    :raises TomlParseError: The text is malformed, has a duplicate key or an
        integer outside the signed 64-bit range, or is not UTF-8.
    :raises TomlLimitError: The input exceeds a byte, depth, or value budget,
        or is too deeply nested for the host parser.
    """
    source_name = _source_name(source)
    return TomlDocument._from_owned(decode_toml(source, limits), source=source_name, types=types)


def from_toml_data(
    value: Mapping[str, object],
    *,
    limits: TomlLimits | None = None,
    types: TypePolicy | None = None,
) -> TomlDocument:
    """Copy host data into a new native TOML document.

    The root must be a table and the data follows the same rules as
    :class:`TomlDocument`: every container is copied, and a value outside the
    native model or an exceeded structural budget raises the documented error.
    The document's :attr:`~TomlDocument.source` is ``"<memory>"``.

    *types* is the document's scalar policy; the default is
    :meth:`~pyxsd.schemaless.types.TypePolicy.native`.

    :raises TomlParseError: A value is outside the native TOML model.
    :raises TomlLimitError: The data exceeds ``max_depth`` or ``max_values``.
    """
    return TomlDocument(value, limits=limits, types=types)


__all__ = ["TomlDocument", "from_toml", "from_toml_data"]
