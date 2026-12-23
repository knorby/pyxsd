"""Native YAML documents and streams with owned data and RFC 6901 reads.

A :class:`YamlDocument` owns one safe native YAML value parsed from a single
document. It is deliberately not an XML :class:`~pyxsd.document.Document`, a
:class:`~pyxsd.schemaless.JsonDocument`, or a
:class:`~pyxsd.schemaless.TomlDocument`: values keep their YAML 1.1 kinds,
and no schema evaluates the document, so its :attr:`report` is only a
:class:`YamlDocumentReport` recording source evidence. Explicit
:meth:`YamlDocument.to_xdm` conversion produces XDM maps, arrays, atomics, and
sequences, and :meth:`YamlDocument.to_json_document` projects the value into a
separate :class:`~pyxsd.schemaless.JsonDocument` under a
:class:`~pyxsd.schemaless.YamlJsonProjection` policy.

:func:`from_yaml_stream` parses a multi-document stream into an immutable
:class:`YamlStream` carrying each document, its source report, and a
:class:`~pyxsd.source_spans.SourceIndex`-shaped record of its exact UTF-8
source slice. PyYAML is imported lazily only by these decoding functions.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Any, overload

from pyxsd.extension_policy import _OFF, ExtensionPolicy, _PolicyInput, _resolve_policy
from pyxsd.extension_validation import _attach_validation, _ValidationOwner
from pyxsd.extension_views import (
    _attach_native_extensions,
    _native_methods_at,
    _native_view_at,
    _snapshot_native_extensions,
)
from pyxsd.schemaless.data_pointers import _pointer_message, pointer_syntax, resolve_pointer
from pyxsd.schemaless.json_document import JsonDocument
from pyxsd.schemaless.json_values import _copy_alias_data
from pyxsd.schemaless.yaml_projection import YamlJsonProjection, _project_json
from pyxsd.schemaless.yaml_values import (
    NativeYamlValue,
    YamlLimits,
    _decode_yaml_documents,
    _YamlSourceIndex,
)
from pyxsd.schemaless.yaml_xdm import yaml_to_xdm
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.values import XdmSequence

if TYPE_CHECKING:
    from pyxsd.extension_views import NativeView, _NativeViewSelection
    from pyxsd.extensions import Extensions
    from pyxsd.operations import ExtensionInventory

_YamlSource = str | bytes | bytearray | memoryview | IO[str] | IO[bytes]


@dataclass(frozen=True, slots=True)
class YamlDocumentReport:
    """Source report for one document in a YAML stream.

    ``index`` is the zero-based position of the document in its stream,
    ``source`` is the recorded input name, and ``line`` and ``column`` are the
    one-based position of the document's root node when known. YAML documents
    have no schema validation report, so this report records only source
    evidence.
    """

    index: int
    source: str
    line: int | None
    column: int | None


class _YamlPointerError(TypeError, ValueError):
    """An RFC 6901 pointer that cannot address a value in a YAML document.

    ``code`` is the YAML diagnostic code: ``invalid-yaml-pointer`` for a
    pointer that is not a string or is not RFC 6901 syntax, and
    ``unknown-yaml-pointer`` for one that addresses no present value. The
    message names YAML; the shared pointer mechanics' wording stays on the
    cause. The class derives from both ``TypeError`` and ``ValueError`` because
    the shared mechanics raise the former for a non-string pointer and the
    latter for every other lookup failure.
    """

    code: str

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class YamlDocument(_ValidationOwner):
    """One owned safe native YAML value with source and data views.

    ``source`` is the recorded input name (``"<memory>"`` for anonymous text,
    bytes, streams, and host data), ``index`` is the zero-based document
    position in its stream, and ``report`` is its
    :class:`YamlDocumentReport`.
    """

    __slots__ = (
        "_max_projection_values",
        "_native_extensions",
        "_report",
        "_value",
        "index",
        "source",
    )

    _value: NativeYamlValue
    _max_projection_values: int | None
    _native_extensions: _NativeViewSelection | None
    source: str
    index: int
    _report: YamlDocumentReport

    @classmethod
    def _from_owned(
        cls,
        value: NativeYamlValue,
        *,
        source: str,
        index: int,
        report: YamlDocumentReport,
        max_projection_values: int | None = None,
        selection: _NativeViewSelection | None = None,
        extension_policy: ExtensionPolicy = _OFF,
    ) -> YamlDocument:
        document = cls.__new__(cls)
        document._value = value
        document._max_projection_values = max_projection_values
        document.source = source
        document.index = index
        document._report = report
        _attach_native_extensions(document, selection)
        _attach_validation(
            document, None if selection is None else selection.snapshot, extension_policy
        )
        return document

    @property
    def report(self) -> YamlDocumentReport:
        """The document's source report, not a validation report."""
        return self._report

    def to_data(self) -> NativeYamlValue:
        """Return an independent deep copy of the native YAML value.

        Mappings become dictionaries, sequences become lists, and scalars keep
        their YAML 1.1 kinds: booleans, integers, binary64 floats including
        non-finite values, strings, ``!!binary`` bytes, dates, and date-times.
        Shared alias containers are copied once and keep sharing within the
        returned value, so an acyclic alias graph never expands exponentially;
        later changes to the copy never affect this document.
        """
        return _copy_alias_data(self._value)

    def value_at(self, pointer: str) -> Any:
        """Return the value addressed by an RFC 6901 pointer.

        The empty pointer addresses the root. ``~0`` and ``~1`` escape ``~``
        and ``/`` in a reference token, and a sequence member is addressed by
        its canonical zero-based index. Mapping keys are matched by their
        native scalar value; only exact string keys can be addressed by a
        pointer token, so non-string scalar keys are never stringified.
        Containers are copied independently and shared alias containers keep
        sharing within one returned copy.

        A pointer failure is an instance of both ``TypeError`` and
        ``ValueError`` and carries its code as ``code``.

        :raises TypeError: *pointer* is not a string. The code is
            ``invalid-yaml-pointer``.
        :raises ValueError: *pointer* is not RFC 6901 syntax
            (``invalid-yaml-pointer``) or addresses no present value
            (``unknown-yaml-pointer``).
        """
        selected = self._select(pointer)
        if isinstance(selected, (dict, list)):
            return _copy_alias_data(selected)
        return selected

    def view_at(self, pointer: str) -> NativeView:
        """Return the read-only view for an exact pointer within this stream member.

        Invalid or unresolved pointers raise the same errors as :meth:`value_at`.
        """
        return _native_view_at(self, pointer, document_index=self.report.index)

    def methods_at(self, pointer: str) -> ExtensionInventory:
        """Describe winning view members and operations without executing them.

        Pointer lookup and errors are the same as for :meth:`view_at`.
        """
        return _native_methods_at(self, pointer)

    def _select(self, pointer: str) -> NativeYamlValue:
        """Resolve an exact pointer without copying or expanding aliases."""
        try:
            selected: NativeYamlValue = resolve_pointer(self._value, pointer)
        except TypeError as exc:
            raise _YamlPointerError(
                _pointer_message(exc, pointer, "YAML"), code="invalid-yaml-pointer"
            ) from exc
        except ValueError as exc:
            code = "invalid-yaml-pointer" if pointer_syntax(pointer) else "unknown-yaml-pointer"
            raise _YamlPointerError(_pointer_message(exc, pointer, "YAML"), code=code) from exc
        return selected

    def to_xdm(self) -> XdmSequence:
        """Return this document's native value as an XDM 3.1 sequence.

        ``None`` becomes the empty sequence, a scalar becomes one atomic item
        of its exact YAML 1.1 kind, sequences become
        :class:`~pyxsd.xdm.values.XdmArray` items, and scalar-key mappings
        become :class:`~pyxsd.xdm.values.XdmMap` items with atomic keys.
        Booleans are ``xs:boolean``, integers ``xs:integer``, binary64
        non-finite floats and finite floats ``xs:double``, strings
        ``xs:string``, ``!!binary`` bytes ``xs:base64Binary``, dates
        ``xs:date``, and timestamps ``xs:dateTime`` with an offset exactly
        when the native value has one. A date-time offset beyond the XSD
        ``±14:00`` range is converted to the same instant in UTC.

        Shared acyclic containers are converted once and the immutable XDM
        items are shared between their addresses. Sets, complex mapping keys,
        null mapping keys, and native values outside the supported scalar
        kinds raise :exc:`TypeError` naming the RFC 6901 pointer of the
        mapping or sequence being visited. Complex keys and sets parsed from
        YAML text are rejected earlier by :func:`from_yaml` with structured
        source marks. A cyclic container raises
        :class:`~pyxsd.schemaless.errors.YamlParseError`.
        """
        return yaml_to_xdm(self._value)

    def to_json_document(self, projection: YamlJsonProjection | None = None) -> JsonDocument:
        """Project native YAML values into a new JSON document with the same source.

        JSON-compatible strings, booleans, integers, finite floats, arrays,
        mappings with string keys, and null retain their values and kinds.
        :class:`~pyxsd.schemaless.YamlJsonProjection` selects explicit string
        encodings for binary values, temporals, non-finite floats, and
        non-string scalar keys; by default every one of those kinds is
        rejected. Sets, complex keys, unknown native kinds, and cycles are
        always rejected.

        The result owns its projected data, starts with a native JSON scalar
        policy, and is the only route from YAML to JSON Schema: pass its data
        to :func:`~pyxsd.schemaless.from_data` with ``json_schema=``. The
        source documents' projection value budget, configured as
        ``YamlLimits.max_projection_values`` at parse time, counts every
        projected value as expanded, including each address of a shared
        container. Native reads preserve alias sharing within each copy.
        When JSON, XDM, XML, or a typed read with pointer pins expands
        aliases, it uses the same budget, or a default of 10,000 values
        if no explicit budget was configured.

        :raises TypeError: *projection* is neither ``None`` nor a
            :class:`~pyxsd.schemaless.YamlJsonProjection`.
        :raises YamlProjectionError: The policy rejects a value. The report
            identifies the first rejected value by its exact ``DataLocation``;
            complex mapping keys at the mapping location without inventing a
            pointer.
        :raises ~pyxsd.schemaless.errors.YamlLimitError: The projection exceeds
            the document's ``max_projection_values`` budget.
        """
        if projection is not None and not isinstance(projection, YamlJsonProjection):
            raise TypeError("projection must be a YamlJsonProjection")
        policy = YamlJsonProjection() if projection is None else projection
        value, alias_expansion = _project_json(
            self._value,
            self.source,
            policy,
            max_values=self._max_projection_values,
        )
        return JsonDocument._from_owned(
            value, source=self.source, types=None, alias_expansion=alias_expansion
        )


@dataclass(frozen=True, slots=True)
class YamlStream(Sequence[YamlDocument]):
    """An immutable sequence of YAML documents with reports and source indexes.

    ``documents``, ``reports``, and ``source_indexes`` are parallel tuples:
    each document's report is also its :attr:`YamlDocument.report`, and its
    source index records the exact UTF-8 source slice of that document.
    """

    documents: tuple[YamlDocument, ...] = ()
    reports: tuple[YamlDocumentReport, ...] = ()
    source_indexes: tuple[SourceIndex, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "documents", tuple(self.documents))
        object.__setattr__(self, "reports", tuple(self.reports))
        object.__setattr__(self, "source_indexes", tuple(self.source_indexes))

    def __len__(self) -> int:
        return len(self.documents)

    @overload
    def __getitem__(self, index: int) -> YamlDocument: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[YamlDocument, ...]: ...

    def __getitem__(self, index: int | slice) -> Any:
        return self.documents[index]


def from_yaml(
    source: _YamlSource,
    *,
    limits: YamlLimits | None = None,
    extensions: Extensions | None = None,
    extension_policy: _PolicyInput = None,
) -> YamlDocument:
    """Decode exactly one YAML document from text, bytes, or a stream.

    *source* is the YAML input itself and is never treated as a path: text is
    UTF-8 YAML, binary buffers are strict UTF-8 (a leading byte order mark is
    removed), and a stream is read once. PyYAML is imported lazily; if it is
    missing, :class:`~pyxsd.pipeline.errors.CapabilityUnavailable` names the
    ``pyxsd[yaml]`` extra.

    YAML 1.1 scalar behavior follows PyYAML's ``SafeLoader``: ``yes``/``no``
    and ``on``/``off`` are booleans, leading-zero integers are octal,
    sexagesimal numbers are accepted, ``.nan`` and the infinities are
    binary64 floats, timestamps become :class:`date` or :class:`datetime`,
    and ``!!binary`` becomes :class:`bytes`. Only safe standard tags are
    accepted; duplicate mapping keys, sets, complex mapping keys, unknown
    tags, recursive aliases, and exceeded :class:`YamlLimits` budgets raise
    :class:`~pyxsd.schemaless.errors.YamlParseError` or
    :class:`~pyxsd.schemaless.errors.YamlLimitError`.

    *extensions* freezes the YAML selection before reading input and binds
    mixins to exact pointers on :meth:`YamlDocument.view_at`. An absent required
    pointer raises :class:`~pyxsd.PyXSDError` at load.
    *extension_policy* applies independently to published operations and
    additive rules. The YAML source report remains unchanged.

    :raises YamlParseError: The input is malformed, has zero or more than one
        document, or contains a duplicate key, unsupported tag, complex key,
        recursive alias, or invalid scalar value.
    :raises YamlLimitError: A byte, alias, depth, node, mapping-entry, or
        scalar-byte budget is exceeded, or the host parser runs out of
        recursion depth.
    """
    policy = _resolve_policy(extension_policy, registered=extensions is not None)
    selection = _snapshot_native_extensions(extensions, "yaml")
    source_name, decoded = _decode_yaml_documents(source, limits=limits, single=True)
    only = decoded[0]
    report = YamlDocumentReport(index=0, source=source_name, line=only.line, column=only.column)
    max_projection_values = None if limits is None else limits.max_projection_values
    return YamlDocument._from_owned(
        only.value,
        source=source_name,
        index=0,
        report=report,
        max_projection_values=max_projection_values,
        selection=selection,
        extension_policy=policy,
    )


def from_yaml_stream(
    source: _YamlSource,
    *,
    limits: YamlLimits | None = None,
    extensions: Extensions | None = None,
    extension_policy: _PolicyInput = None,
) -> YamlStream:
    """Decode every document in a YAML stream from text, bytes, or a stream.

    The input may contain zero or more documents separated by YAML document
    markers. An empty input returns an empty :class:`YamlStream`. Each
    document has its own :class:`YamlDocumentReport` carrying its zero-based
    index, source name, and root source position, and each parallel
    :class:`~pyxsd.source_spans.SourceIndex`-shaped record describes that
    document's exact UTF-8 source slice.

    The same lazy PyYAML import, safe standard tags, source marks, alias
    preservation, and native value model apply as for :func:`from_yaml`.
    ``max_documents`` bounds the number of documents; structural budgets are
    shared across the whole input.

    *extensions* is frozen once before reading input and applied separately
    to each member. Required pointers must exist in every member.
    *extension_policy* is shared by the stream's independent rule evaluations.

    :raises YamlParseError: The input is malformed or contains a duplicate
        key, unsupported tag, complex key, recursive alias, or invalid scalar.
    :raises YamlLimitError: A byte, document, alias, depth, node,
        mapping-entry, or scalar-byte budget is exceeded, or the host parser
        runs out of recursion depth.
    """
    policy = _resolve_policy(extension_policy, registered=extensions is not None)
    selection = _snapshot_native_extensions(extensions, "yaml")
    source_name, decoded = _decode_yaml_documents(source, limits=limits, single=False)
    documents: list[YamlDocument] = []
    reports: list[YamlDocumentReport] = []
    source_indexes: list[SourceIndex] = []
    max_projection_values = None if limits is None else limits.max_projection_values
    for index, item in enumerate(decoded):
        report = YamlDocumentReport(
            index=index, source=source_name, line=item.line, column=item.column
        )
        documents.append(
            YamlDocument._from_owned(
                item.value,
                source=source_name,
                index=index,
                report=report,
                max_projection_values=max_projection_values,
                selection=selection,
                extension_policy=policy,
            )
        )
        reports.append(report)
        source_indexes.append(_YamlSourceIndex(source_name, item.content))
    return YamlStream(tuple(documents), tuple(reports), tuple(source_indexes))


__all__ = [
    "YamlDocument",
    "YamlDocumentReport",
    "YamlStream",
    "from_yaml",
    "from_yaml_stream",
]
