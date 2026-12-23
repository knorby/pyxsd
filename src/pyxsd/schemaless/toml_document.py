"""A native TOML document: RFC 6901 reads, XDM views, and XML and JSON projection.

A :class:`TomlDocument` owns one root table of the native TOML data model. It
is deliberately not an XML :class:`~pyxsd.document.Document` and not a
:class:`~pyxsd.schemaless.JsonDocument`: tables stay mappings, arrays stay
lists, and every scalar keeps its TOML kind until a view asks for another
form. No schema evaluates it, so it has no validation report. An explicit
:class:`~pyxsd.schemaless.XmlMapping` projects the table into a separate XML
document. A :class:`~pyxsd.schemaless.TomlJsonProjection` controls the
encodings used to build a separate JSON document.

The document owns a private copy of its table. :meth:`~TomlDocument.value_at`
and :meth:`~TomlDocument.to_data` return independent containers, so a caller
cannot change authoritative storage through a read.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import IO, TYPE_CHECKING, Any

from pyxsd.extension_policy import _PolicyInput, _resolve_policy
from pyxsd.extension_validation import _attach_validation, _ValidationOwner
from pyxsd.extension_views import (
    _attach_native_extensions,
    _native_methods_at,
    _native_view_at,
    _snapshot_native_extensions,
)
from pyxsd.locations import DataLocation
from pyxsd.schemaless.data_pointers import _pointer_message, pointer_syntax, resolve_pointer
from pyxsd.schemaless.errors import ScalarTypeError
from pyxsd.schemaless.json_document import JsonDocument
from pyxsd.schemaless.toml_projection import TomlJsonProjection, _project_json
from pyxsd.schemaless.toml_values import (
    NativeTomlValue,
    TomlLimits,
    _decode_toml,
    _source_name,
    copy_toml_data,
    encode_toml,
)
from pyxsd.schemaless.toml_xdm import _fold_toml, _scalar_text, _TomlScalar, toml_to_xdm
from pyxsd.schemaless.types import _PARSE_ERRORS, ScalarAdapter, TypePolicy, TypeRef
from pyxsd.validation import ValidationReport
from pyxsd.xdm.values import XdmAtomic, XdmSequence
from pyxsd.xsd_data_types import qname_context

if TYPE_CHECKING:
    from pyxsd.extension_views import NativeView, _NativeViewSelection
    from pyxsd.extensions import Extensions
    from pyxsd.operations import ExtensionInventory
    from pyxsd.schemaless.document import SchemalessDocument
    from pyxsd.schemaless.mapping import XmlMapping, _ScalarLexical
    from pyxsd.schemaless.nodes import NodeMapping
    from pyxsd.schemaless.profile import DocumentProfile, ProfileLimits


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


class TomlDocument(_ValidationOwner):
    """One native TOML root table with pointer, data, TOML, and XDM views.

    ``source`` is the recorded input name: a stream's string ``name``, or
    ``"<memory>"`` for anonymous text, bytes, streams, and host data. ``types``
    is the document's scalar policy; the default is
    :meth:`~pyxsd.schemaless.types.TypePolicy.native`.
    """

    _value: dict[str, NativeTomlValue]
    _native_extensions: _NativeViewSelection | None = None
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
        """The document's current immutable scalar policy.

        The default is :meth:`~pyxsd.schemaless.types.TypePolicy.native`,
        which keeps every native TOML kind. :meth:`pin_type` replaces the
        policy only in this document.
        """
        return self._types

    def value_at(self, pointer: str, typed: bool = False) -> Any:
        """Return the value addressed by an RFC 6901 pointer.

        The empty pointer addresses the root table. ``~0`` and ``~1`` escape
        ``~`` and ``/`` in a reference token, and an array member is addressed
        by its zero-based index. A scalar is immutable and returned as stored;
        a table or array is copied, so the caller cannot change authoritative
        storage through the read.

        With ``typed=True``, explicit pins take precedence over conservative
        inference of string leaves. All other values keep their native kinds.
        Table keys are never interpreted.

        A pointer failure is an instance of both ``TypeError`` and
        ``ValueError`` and carries its code as ``code``.

        :raises TypeError: *pointer* is not a string. The code is
            ``invalid-toml-pointer``.
        :raises ValueError: *pointer* is not RFC 6901 syntax
            (``invalid-toml-pointer``) or addresses no present value
            (``unknown-toml-pointer``), such as a leading-zero or append
            index, an index past the end, or a step through a scalar.
        :raises ScalarTypeError: A selected scalar rejects its pinned type.
            The error names the exact failing pointer.
        """
        selected = self._select(pointer)
        if typed and self._has_scalar_policy():

            def table(members: dict[str, Any]) -> Any:
                return members

            def array(members: list[Any]) -> Any:
                return members

            return _fold_toml(
                selected,
                pointer,
                scalar=self._typed_leaf,
                table=table,
                array=array,
            )
        if isinstance(selected, (dict, list)):
            return _copy_member(selected)
        return selected

    def view_at(self, pointer: str) -> NativeView:
        """Return the read-only view for an exact RFC 6901 pointer.

        Invalid or unresolved pointers raise the same errors as :meth:`value_at`.
        """
        return _native_view_at(self, pointer)

    def methods_at(self, pointer: str) -> ExtensionInventory:
        """Describe winning view members and operations without executing them.

        Pointer lookup and errors are the same as for :meth:`view_at`.
        """
        return _native_methods_at(self, pointer)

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
        comments, whitespace, key spelling, and table layout are not
        preserved. ``from_toml(document.to_toml()).to_data()`` reads back every
        value and native kind; NaN does not compare equal to itself, so compare
        NaN values explicitly and keep the sign of zero. Emission applies no
        size or depth budget.
        """
        return encode_toml(self._value)

    def to_xdm(self) -> XdmSequence:
        """Return the root table as a one-item XDM 3.1 sequence.

        The item is an :class:`~pyxsd.xdm.values.XdmMap` with ``xs:string``
        keys, never an XML document or node. TOML has no null, so no value is
        the empty sequence. A nested table becomes a map and an array becomes
        an :class:`~pyxsd.xdm.values.XdmArray` whose members keep their
        nesting. Pins take precedence over conservative inference of string
        leaves. Any scalar without an adapter becomes an atomic item of its
        exact TOML kind:
        ``xs:string``, ``xs:integer``, ``xs:double`` including ``NaN`` and the
        infinities, ``xs:boolean``, ``xs:dateTime``, ``xs:date``, or
        ``xs:time``.

        A native date-time carries an offset exactly when the stored value
        does. ``xs:dateTime`` admits offsets only within ±14:00, so a
        date-time whose TOML offset lies beyond that is the same instant in
        UTC in XDM and the lexical input to scalar adapters.

        :raises ScalarTypeError: A scalar rejects its pinned type. The error
            names the exact failing pointer.
        """
        converter = self._convert_scalar if self._has_scalar_policy() else None
        return toml_to_xdm(self._value, converter)

    def to_xml(
        self, mapping: XmlMapping, *, node_mapping: NodeMapping | None = None
    ) -> SchemalessDocument:
        """Project this native table into a fresh XML document.

        *mapping* names the root element and may rename occurrences by RFC 6901
        pointer with the same rules as
        :meth:`JsonDocument.to_xml <pyxsd.schemaless.JsonDocument.to_xml>`:
        element-first projection turns table keys and array members into
        elements, compact mapping turns scalar properties into attributes, and
        explicit rules are shared with JSON. The root is always one element.
        TOML has no null, so no ``xsi:nil`` is ever written.

        A scalar without a rule ``type`` takes its XSD-compatible lexical
        form. A string is unchanged character data, an integer is base 10, a
        finite float is its shortest round-trip spelling, a non-finite float is
        ``NaN``, ``INF``, or ``-INF``, and a boolean is ``true`` or ``false``.
        A temporal value is ISO 8601 and carries an offset exactly when the
        stored value does, so a local value never acquires one. A date-time
        whose offset lies beyond the ±14:00 that ``xs:dateTime`` admits is the
        same instant in UTC, as in :meth:`to_xdm`. A rule ``type`` parses that
        same text through its scalar adapter.

        The result has no source bytes and its report is current. Invalid
        names, string characters XML 1.0 cannot represent, and unusable rules
        raise :class:`~pyxsd.schemaless.errors.XmlMappingError` instead of
        being repaired. Information the XML shape cannot retain, such as an
        empty table, is a warning on the derived report.

        The source table, its scalar policy, and its TOML spelling never
        change, and an edit to the derived XML does not write back. The
        projected tree starts from a lexical policy: the pins and inference of
        this document's :attr:`types` do not apply to it.

        A mapping compiled with JSON Schema or OpenAPI guidance is evaluated
        against a JSON document, so applying it here raises
        :class:`~pyxsd.schemaless.errors.XmlMappingError` with the code
        ``json-projection-required``. Project this table with
        :meth:`to_json_document` first, then project that JSON document.

        Pass *node_mapping* to add Python mixins to matching projected
        occurrences; descriptor ``type=`` entries become occurrence pins on the
        derived document's policy, just as they do for :func:`parse_xml`.

        :raises TypeError: *mapping* is not an
            :class:`~pyxsd.schemaless.XmlMapping`, or *node_mapping* is not a
            :class:`~pyxsd.schemaless.NodeMapping`.
        :raises XmlMappingError: The mapping carries schema guidance, or an
            occurrence cannot be projected. ``report`` holds the diagnostics
            and nothing is partially projected.
        """
        from pyxsd.schemaless.mapping import XmlMapping, _project_document

        if not isinstance(mapping, XmlMapping):
            raise TypeError("mapping must be an XmlMapping")
        return _project_document(self, mapping, node_mapping=node_mapping)

    def to_json_document(self, projection: TomlJsonProjection | None = None) -> JsonDocument:
        """Project native TOML values into a new JSON document with the same source.

        Tables, arrays, strings, booleans, integers, and finite floats retain
        their values and kinds. A :class:`~pyxsd.schemaless.TomlJsonProjection`
        can opt into string encodings for temporal values and non-finite
        floats; by default those values are rejected. Offset date-times keep
        their numeric offset, including offsets outside the XSD range, and UTC
        uses the canonical ``Z``.

        The result owns its own data and starts with a native JSON scalar
        policy. To validate it against a JSON Schema, pass its data to
        :func:`~pyxsd.schemaless.from_data` with ``json_schema=``. Native TOML
        has no schema shortcut and never evaluates a schema itself.

        :raises TypeError: *projection* is neither ``None`` nor a
            :class:`~pyxsd.schemaless.TomlJsonProjection`.
        :raises TomlProjectionError: The policy rejects a value. The report
            identifies the first rejected value by its exact RFC 6901 pointer.
        """
        if projection is not None and not isinstance(projection, TomlJsonProjection):
            raise TypeError("projection must be a TomlJsonProjection")
        policy = TomlJsonProjection() if projection is None else projection
        value = _project_json(self._value, self.source, policy)
        return JsonDocument._from_owned(value, source=self.source, types=None)

    def _xml_lexical(self) -> _ScalarLexical:
        """Return the XSD-compatible scalar spellings of an XML projection."""
        from pyxsd.schemaless.mapping import _ScalarLexical

        def typed(
            source: str, pointer: str, adapter: ScalarAdapter, value: Any, asserted: bool
        ) -> Any:
            # This document names its own source, and no schema ever asserts a
            # scalar type for TOML, so there is one spelling and no asserted
            # variant.
            return self._adapt_scalar(pointer, value, adapter)

        return _ScalarLexical("TOML", _scalar_text, typed)

    def profile(self, limits: ProfileLimits | None = None) -> DocumentProfile:
        """Return a bounded, immutable profile of the native table.

        Each RFC 6901 address has a ``"value"`` row, and each array has an
        additional ``"array-items"`` row for its members. Scalar candidates
        and current interpretation are evidence, including at a failed pin.
        The profile changes neither native values nor policy and has no
        revision identifier or dirty state.
        """
        from pyxsd.schemaless.profile import _toml_profile

        return _toml_profile(self, limits)

    def test_type(self, pointer: str, type_ref: TypeRef) -> ValidationReport:
        """Test whether the scalar at *pointer* accepts *type_ref*.

        A malformed or absent pointer, a container, an unknown type, or a
        scalar that rejects the type yields one error. Testing never changes
        the document's policy.
        """
        report, _ = self._check_type(pointer, type_ref)
        return report

    def pin_type(self, pointer: str, type_ref: TypeRef) -> ValidationReport:
        """Pin a type to the scalar at *pointer* without rewriting the value.

        A malformed or absent pointer, a container, and an unknown type are
        reported without installing a pin. A scalar that rejects a known
        type is reported and keeps the pin: a later typed read or XDM
        conversion raises :class:`ScalarTypeError` at that pointer.
        """
        report, adapter = self._check_type(pointer, type_ref)
        if adapter is not None:
            self._types = self._types.with_pin(pointer, adapter)
        return report

    def _check_type(
        self, pointer: str, type_ref: TypeRef
    ) -> tuple[ValidationReport, ScalarAdapter | None]:
        report = ValidationReport(diagnostics_complete=True)
        try:
            value = self._select(pointer)
        except _TomlPointerError as exc:
            report.add_error(str(exc), code=exc.code)
            return report, None
        if isinstance(value, (dict, list)):
            report.add_error(
                f"the TOML pointer {pointer!r} addresses a container, not a scalar",
                code="non-scalar-toml-value",
                location=DataLocation(self.source, pointer),
                location_precision="exact",
            )
            return report, None
        try:
            adapter = TypePolicy.resolve(type_ref)
        except ValueError as exc:
            report.add_error(str(exc), code="unknown-scalar-type")
            return report, None
        try:
            self._adapt_scalar(pointer, value, adapter)
        except ScalarTypeError as exc:
            report.add_error(
                str(exc),
                code="scalar-type-invalid",
                location=exc.location,
                location_precision="exact",
            )
        return report, adapter

    def _has_scalar_policy(self) -> bool:
        """Return whether typed reads and XDM must consult the scalar policy."""
        return bool(self._types.pins) or self._types.mode == "infer"

    def _resolution_at(self, pointer: str, value: _TomlScalar) -> tuple[ScalarAdapter | None, str]:
        """Resolve one scalar using explicit pins and shared string inference."""
        return self._types._json_adapter_source(pointer, value)

    def _adapt_scalar(self, pointer: str, value: _TomlScalar, adapter: ScalarAdapter) -> Any:
        try:
            # A TOML value has no in-scope namespace bindings.
            with qname_context({}):
                return adapter.parse(_scalar_text(value))
        except _PARSE_ERRORS as exc:
            raise ScalarTypeError(
                f"the TOML value at pointer {pointer!r} is not valid for the selected "
                f"scalar type: {exc}",
                location=DataLocation(self.source, pointer),
            ) from exc

    def _typed_leaf(self, pointer: str, value: _TomlScalar) -> Any:
        adapter, _ = self._resolution_at(pointer, value)
        return value if adapter is None else self._adapt_scalar(pointer, value, adapter)

    def _convert_scalar(self, pointer: str, value: _TomlScalar) -> XdmAtomic | None:
        adapter, _ = self._resolution_at(pointer, value)
        if adapter is None:
            return None
        return adapter.to_xdm(self._adapt_scalar(pointer, value, adapter))

    def _select(self, pointer: str) -> NativeTomlValue:
        """Return the stored value at *pointer*, as a TOML diagnostic on failure."""
        try:
            selected: NativeTomlValue = resolve_pointer(self._value, pointer)
        except TypeError as exc:
            raise _TomlPointerError(
                _pointer_message(exc, pointer, "TOML"), code="invalid-toml-pointer"
            ) from exc
        except ValueError as exc:
            reason = pointer_syntax(pointer)
            code = "invalid-toml-pointer" if reason else "unknown-toml-pointer"
            raise _TomlPointerError(_pointer_message(exc, pointer, "TOML"), code=code) from exc
        return selected


def _copy_member(value: dict[str, NativeTomlValue] | list[NativeTomlValue]) -> NativeTomlValue:
    """Return an independent copy of one owned table or array.

    Ownership is the only copier of native TOML data, and it copies a root
    table, so the member travels under a temporary key.
    """
    return copy_toml_data({"": value})[""]


def from_toml(
    source: str | bytes | bytearray | memoryview | IO[str] | IO[bytes],
    *,
    limits: TomlLimits | None = None,
    types: TypePolicy | None = None,
    extensions: Extensions | None = None,
    extension_policy: _PolicyInput = None,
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

    *extensions* freezes the TOML selection before reading input and binds
    mixins to exact pointers on :meth:`TomlDocument.view_at`. An absent required
    pointer raises :class:`~pyxsd.PyXSDError` at load.
    *extension_policy* controls published operations and additive validation.
    A TOML document has no base schema verdict.

    :raises TomlParseError: The text is malformed, has a duplicate key or an
        integer outside the signed 64-bit range, or is not UTF-8.
    :raises TomlLimitError: The input exceeds a byte, depth, or value budget,
        or is too deeply nested for the host parser.
    """
    policy = _resolve_policy(extension_policy, registered=extensions is not None)
    selection = _snapshot_native_extensions(extensions, "toml")
    source_name = _source_name(source)
    value = _decode_toml(source, limits, source_name)
    document = TomlDocument._from_owned(value, source=source_name, types=types)
    _attach_native_extensions(document, selection)
    _attach_validation(
        document,
        None if selection is None else selection.snapshot,
        policy,
    )
    return document


def from_toml_data(
    value: Mapping[str, object],
    *,
    limits: TomlLimits | None = None,
    types: TypePolicy | None = None,
    extensions: Extensions | None = None,
    extension_policy: _PolicyInput = None,
) -> TomlDocument:
    """Copy host data into a new native TOML document.

    The root must be a table and the data follows the same rules as
    :class:`TomlDocument`: every container is copied, and a value outside the
    native model or an exceeded structural budget raises the documented error.
    The document's :attr:`~TomlDocument.source` is ``"<memory>"``.

    *types* is the document's scalar policy; the default is
    :meth:`~pyxsd.schemaless.types.TypePolicy.native`. See :func:`from_toml`
    for the pointer view option.

    :raises TomlParseError: A value is outside the native TOML model.
    :raises TomlLimitError: The data exceeds ``max_depth`` or ``max_values``.
    """
    policy = _resolve_policy(extension_policy, registered=extensions is not None)
    selection = _snapshot_native_extensions(extensions, "toml")
    document = TomlDocument(value, limits=limits, types=types)
    _attach_native_extensions(document, selection)
    _attach_validation(
        document,
        None if selection is None else selection.snapshot,
        policy,
    )
    return document


__all__ = ["TomlDocument", "from_toml", "from_toml_data"]
