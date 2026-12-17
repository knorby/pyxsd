"""Native YAML documents and streams with owned data and RFC 6901 reads.

A :class:`YamlDocument` owns one safe native YAML value parsed from a single
document. It is deliberately not an XML :class:`~pyxsd.document.Document`, a
:class:`~pyxsd.schemaless.JsonDocument`, or a
:class:`~pyxsd.schemaless.TomlDocument`: values keep their YAML 1.1 kinds,
and no schema evaluates the document, so its :attr:`report` is only a
:class:`YamlDocumentReport` recording source evidence.

:func:`from_yaml_stream` parses a multi-document stream into an immutable
:class:`YamlStream` carrying each document, its source report, and a
:class:`~pyxsd.source_spans.SourceIndex`-shaped record of its exact UTF-8
source slice. PyYAML is imported lazily only by these decoding functions.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO, Any, overload

from pyxsd.schemaless.yaml_values import (
    NativeYamlValue,
    YamlLimits,
    _copy_yaml_data,
    _decode_yaml_documents,
    _YamlSourceIndex,
)
from pyxsd.source_spans import SourceIndex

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


class YamlDocument:
    """One owned safe native YAML value with source and data views.

    ``source`` is the recorded input name (``"<memory>"`` for anonymous text,
    bytes, streams, and host data), ``index`` is the zero-based document
    position in its stream, and ``report`` is its
    :class:`YamlDocumentReport`.
    """

    __slots__ = ("_report", "_value", "index", "source")

    _value: NativeYamlValue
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
    ) -> YamlDocument:
        document = cls.__new__(cls)
        document._value = value
        document.source = source
        document.index = index
        document._report = report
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
        return _copy_yaml_data(self._value)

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
        from pyxsd.schemaless.data_pointers import pointer_syntax, resolve_pointer

        try:
            selected = resolve_pointer(self._value, pointer)
        except TypeError as exc:
            raise _YamlPointerError(
                _yaml_pointer_message(exc, pointer), code="invalid-yaml-pointer"
            ) from exc
        except ValueError as exc:
            code = "invalid-yaml-pointer" if pointer_syntax(pointer) else "unknown-yaml-pointer"
            raise _YamlPointerError(_yaml_pointer_message(exc, pointer), code=code) from exc
        if isinstance(selected, (dict, list)):
            return _copy_yaml_data(selected)
        return selected


def _yaml_pointer_message(error: Exception, pointer: str) -> str:
    """Re-word one shared pointer failure as a YAML diagnostic."""
    message = str(error)
    if message.startswith(("the JSON Pointer ", "a JSON Pointer ")):
        return message.replace("JSON Pointer", "YAML pointer", 1)
    return f"the YAML pointer {pointer!r}: {message}"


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


def from_yaml(source: _YamlSource, *, limits: YamlLimits | None = None) -> YamlDocument:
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

    :raises YamlParseError: The input is malformed, has zero or more than one
        document, or contains a duplicate key, unsupported tag, complex key,
        recursive alias, or invalid scalar value.
    :raises YamlLimitError: A byte, alias, depth, node, mapping-entry, or
        scalar-byte budget is exceeded, or the host parser runs out of
        recursion depth.
    """
    source_name, decoded = _decode_yaml_documents(source, limits=limits, single=True)
    only = decoded[0]
    report = YamlDocumentReport(index=0, source=source_name, line=only.line, column=only.column)
    return YamlDocument._from_owned(only.value, source=source_name, index=0, report=report)


def from_yaml_stream(source: _YamlSource, *, limits: YamlLimits | None = None) -> YamlStream:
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

    :raises YamlParseError: The input is malformed or contains a duplicate
        key, unsupported tag, complex key, recursive alias, or invalid scalar.
    :raises YamlLimitError: A byte, document, alias, depth, node,
        mapping-entry, or scalar-byte budget is exceeded, or the host parser
        runs out of recursion depth.
    """
    source_name, decoded = _decode_yaml_documents(source, limits=limits, single=False)
    documents: list[YamlDocument] = []
    reports: list[YamlDocumentReport] = []
    source_indexes: list[SourceIndex] = []
    for index, item in enumerate(decoded):
        report = YamlDocumentReport(
            index=index, source=source_name, line=item.line, column=item.column
        )
        documents.append(
            YamlDocument._from_owned(item.value, source=source_name, index=index, report=report)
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
